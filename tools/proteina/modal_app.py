"""Modal app for Proteina-Complexa binder design (``ranomics-proteina-prod``).

Deploy:
    modal deploy tools/proteina/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves this
function via ``modal.Function.from_name("ranomics-proteina-prod", "run_tool")``
and calls ``.spawn(payload)``. The function writes the payload to env vars and
runs ``run_pipeline.py`` as a subprocess (self-contained atomic pattern,
identical to boltz2 / iggm), which resolves the target (a curated benchmark
task baked into the config, or a caller-uploaded PDB/SDF from the presigned
GET URL), runs one seeded ``proteinfoundation.generate`` search shard plus the
reward filter, uploads per-design PDBs via presigned PUT URLs, emits heartbeats,
and writes ``/tmp/smoke_results.json``. The wrapper returns that file inline via
``smoke_result``.

One CONTAINER == one search SHARD. The campaign engine
(``shared/compute_campaigns.py``) fans ``num_designs`` out across many of these
containers, each with a distinct ``++seed`` (generate.py: ``seed = cfg.seed +
job_id`` makes them independent), and the hub pools their candidates into one
globally ranked table (``compute_campaigns.aggregate_campaign_candidates``).
That is a RANK and nothing else — it applies no diversity or clustering step,
which this line claimed until 2026-09-10. This app never runs multi-GPU /
multi-shard itself.

GPU: A100-80GB (AF2 + RF3 co-resident with the flow-matching generator is
heavy; 40GB risks OOM). ``_MAX_SESSION_S = 7200`` (2 h) physically caps a
runaway shard: with the A100-80GB rate + markup that ceiling is ~$12.58, which
is why the per-shard wallet hold ($15) can never under-hold.

Volumes (seeded once by ``tools/proteina/seed_volumes.py`` before the flag
flips; a paying job never pays the cold pull):

- ``proteina-weights``  -> ``/opt/proteina/ckpts``   : the 3 model variants'
  checkpoints (complexa{,_ligand,_ame}.ckpt + _ae siblings). The configs resolve
  them via the RELATIVE key ``ckpt_path: ./ckpts``, so the mount point and the
  ``complexa design`` cwd (=/opt/proteina, set in run_pipeline) are load-bearing.
  (NVIDIA Open Model License, HF mirror ``nvidia/NV-Proteina-Complexa-*``).
- ``proteina-rewards``  -> ``/opt/proteina/rewards``  : the reward stack
  weight artifacts (AF2 params, the RF3 checkpoint, ESM2). No sequence/structure
  reference DBs are needed — Foldseek / MMseqs2 run all-vs-all self-comparison
  over the generated designs, and their binaries live in the image, not here.
  The Dockerfile ``ENV RF3_CKPT_PATH`` / ``AF2_DIR`` point into this mount.

RF3 kill-switch: ``PROTEINA_RF3`` (default ``on`` from the Dockerfile ENV) is
inherited by the subprocess through ``os.environ``. Flip it off (redeploy with
``--build-arg`` or a Modal env override) only to disable the RF3 reward channel;
``run_pipeline`` then hard-blocks the ligand / motif variants (no AF2 ligand
fallback) before any GPU spend. Per Leo, RF3 stays on; this is the degraded-path
guard, not a normal branch.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

import modal

_TOOL = "proteina"
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/proteina/run_pipeline.py"
_GPU = "A100-80GB"
# 2 h ceiling — the physical cap on a single search shard. The subprocess gets
# this minus a small margin so it is killed (and the shard billed at its held
# maximum, never above) before Modal reaps the whole container.
_MAX_SESSION_S = 7200

# Volume mount points. The weights mount must be /opt/proteina/ckpts because the
# configs locate the generator checkpoint via the RELATIVE key `ckpt_path: ./ckpts`
# (resolved against the `complexa design` cwd=/opt/proteina). The reward stack is
# located by absolute env vars (RF3_CKPT_PATH / AF2_DIR / ESM_DIR) under the
# rewards mount. Kept in lockstep with the Dockerfile ENV.
_WEIGHTS_MOUNT = "/opt/proteina/ckpts"
_REWARDS_MOUNT = "/opt/proteina/rewards"

# Raw shard-output capture. run_pipeline.py tars its COMPLETE ./inference tree to
# _RAW_ARCHIVE_PATH on every exit path; this wrapper parks it on a Volume under
# the job id. The job id is a name both sides already know, so the tar itself
# never travels through the return dict (and therefore never through the
# tool_jobs.result JSONB column, where an inline blob has already broken an
# UPDATE and stranded jobs in "running").
_RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"

# Custom-target staging. Both live in the image's WRITABLE layer, not on a
# Volume, so they vanish on a cold start but persist across warm reuse — which
# means a prior job's target PDB stays on disk and its record stays in the
# registry Hydra composes on every run. Cleared at container start so each
# shard sees only what it registered itself.
_HUB_TARGET_DIR = "/opt/proteina/hub_targets"
_TARGETS_DICT = "/opt/proteina/configs/targets/targets_dict.yaml"
_HUB_SOURCE = "tools_hub_upload"


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for run_pipeline.py (identical
    contract to boltz2 / iggm; proteina also needs upload_urls_endpoint for
    per-design streaming and input_presigned_url for a custom target)."""
    return {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": payload.get("job_spec") or {},
                "input_presigned_url": payload.get("input_presigned_url") or "",
                "upload_urls_endpoint": payload.get("upload_urls_endpoint") or "",
                "job_token": payload.get("job_token") or "",
                "tier": payload.get("tier") or "",
            }
        ),
        "WEBHOOK_URL": str(payload.get("webhook_url") or ""),
        "JOB_ID": str(payload.get("job_id") or ""),
        "JOB_TOKEN": str(payload.get("job_token") or ""),
        "JOB_TIER": str(payload.get("job_tier") or payload.get("tier") or "protein_binder"),
    }


def _merged_environment(payload: dict) -> dict[str, str]:
    merged = dict(os.environ)
    merged.update(_build_run_env(payload))
    return merged


def _start_beat(env: dict) -> None:
    """POST a ``starting`` heartbeat to the hub as the GPU function begins.

    The hub stamps ``started_at`` on a job's first heartbeat
    (webhooks/modal.py::_handle_heartbeat), and a cancel bills from
    ``started_at`` once a heartbeat has arrived (shared/jobs.py::cancel_job).
    A failed POST is printed and the run goes on.
    """
    import urllib.parse
    import urllib.request

    url, job_id = env.get("WEBHOOK_URL", ""), env.get("JOB_ID", "")
    if not (url and job_id):
        return
    body = {"job_id": job_id, "stage": "starting"}
    if env.get("SEED_NAME"):
        body.update(seed=env["SEED_NAME"], job_token=env.get("JOB_TOKEN", ""))
    try:
        beat_url = urllib.parse.urlunparse(
            urllib.parse.urlparse(url)._replace(
                path="/webhooks/heartbeat", params="", query="", fragment=""
            )
        )
        req = urllib.request.Request(
            beat_url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as exc:  # noqa: BLE001
        print(f"[start_beat] heartbeat failed: {type(exc).__name__}", flush=True)


def _redact_webhook_url(url: str) -> str:
    import urllib.parse

    raw_url = str(url or "").strip()
    if not raw_url:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw_url)
        segs = [s for s in (parts.path or "").split("/") if s]
        if len(segs) >= 2:
            segs[-1] = "***"
            path = "/" + "/".join(segs)
        else:
            path = parts.path
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    except Exception:  # noqa: BLE001
        return "<redacted>"


def _kill_process_group(proc: subprocess.Popen, sig: int | None) -> None:
    try:
        if hasattr(os, "killpg") and sig is not None:
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _process_group_alive(pgid: int) -> bool:
    if not hasattr(os, "killpg") or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(proc: subprocess.Popen, grace_s: float = 15) -> None:
    _kill_process_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(grace_s))
    try:
        proc.wait(timeout=max(0.05, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        pass
    while _process_group_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is None or _process_group_alive(proc.pid):
        _kill_process_group(proc, getattr(signal, "SIGKILL", None))
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        kill_deadline = time.monotonic() + 5.0
        while _process_group_alive(proc.pid) and time.monotonic() < kill_deadline:
            time.sleep(0.1)


def _wait_with_timeout(
    proc: subprocess.Popen,
    *,
    timeout: float,
    started_at: float | None = None,
    grace_s: float = 15,
) -> tuple[int, bool]:
    remaining = float(timeout)
    if started_at is not None:
        remaining = max(1.0, remaining - max(0.0, time.monotonic() - started_at))
    try:
        return proc.wait(timeout=remaining), False
    except subprocess.TimeoutExpired:
        print(
            f"[run_tool] subprocess timed out after {remaining:.1f}s; terminating pg",
            flush=True,
        )
        _terminate_process_group(proc, grace_s=grace_s)
        return 124, True
    except BaseException:
        _terminate_process_group(proc, grace_s=5)
        raise


def _verify_smoke_result(loaded: Any, expected_job_id: str) -> dict | None:
    if not isinstance(loaded, dict):
        return None
    exp_id = str(expected_job_id or "").strip()
    got_id = str(
        loaded.get("provider_job_id") or loaded.get("job_id") or ""
    ).strip()
    if exp_id and got_id and got_id != exp_id:
        print(
            f"[run_tool] discarding stale smoke_results.json "
            f"(expected job_id={exp_id}, got {got_id})",
            flush=True,
        )
        return {
            "status": "FAILED",
            "provider_job_id": exp_id,
            "error": {
                "bucket": "pipeline",
                "check": "stale_smoke_result",
                "detail": f"stale smoke_results.json from job {got_id}",
            },
        }
    print(
        f"[run_tool] loaded smoke_results.json: status={loaded.get('status')} "
        f"completed={loaded.get('designs_completed')}/"
        f"{loaded.get('designs_total')}",
        flush=True,
    )
    return loaded


# Weight + reward Volumes cache across cold starts. Seeded once before flag-on
# (see tools/proteina/seed_volumes.py); the first prod run then hits the cache
# instead of paying a tens-of-GB cold pull.
weights = modal.Volume.from_name("proteina-weights", create_if_missing=True)
rewards = modal.Volume.from_name("proteina-rewards", create_if_missing=True)
# Raw run artifacts get their OWN Volume, never the weights / rewards caches:
# those exist to make cold starts cheap and have no eviction path, so parking
# GB-scale per-run output in them bloats the very thing they are for and leaves
# no way to reap raw without touching the weights a paying job depends on.
raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)

image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

app = modal.App("ranomics-proteina-prod")


def _clear_hub_targets() -> None:
    """Drop the previous shard's staged target and registry entries.

    Never raises: this is hygiene, and a warm container that could not be
    cleaned must still be able to run. Leaving it dirty is not a correctness
    problem for the REGISTRY — ``custom_target_key`` derives a distinct key per
    job and ``registration_mismatch`` re-reads the record it just wrote — but
    the registry is composed by Hydra on EVERY run, so unbounded growth is a
    slow tax on every shard, and a stale PDB keeps a prior job's bytes readable
    to the next tenant of this container.

    One leftover is not merely untidy: ``hub_targets/incoming.pdb``, the path
    the download streams to. ``run_pipeline``'s ``prepare_custom_target`` clears
    that one itself before staging and refuses the run (``input`` /
    ``stale_staging``) if it cannot, because a leftover there is otherwise
    indistinguishable from this job's own upload and would be archived as it.
    No other leftover this sweep misses has THAT consequence: a stale
    ``<key>.pdb`` or an unpruned registry record cannot be mistaken for this
    job's upload, because nothing downstream reads them as one. They still cost
    what the paragraph above says — Hydra tax on every shard, and, for the
    staged PDB, a prior job's bytes left readable to the next tenant.
    """
    try:
        shutil.rmtree(_HUB_TARGET_DIR, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 — hygiene must not fail the run
        print(f"[run_tool] could not clear {_HUB_TARGET_DIR}: {exc}", flush=True)
    try:
        if not os.path.isfile(_TARGETS_DICT):
            return
        import yaml  # noqa: PLC0415 — PyYAML rides in with OmegaConf, not a hub dep

        with open(_TARGETS_DICT, "r", errors="replace") as fh:
            data = yaml.safe_load(fh) or {}
        if not isinstance(data, dict):
            return
        # Records live one level down, under a top-level `target_dict_cfg:` key.
        # `records` is a REFERENCE into `data`, so popping from it mutates the
        # outer structure — which is what gets dumped back. Dumping the inner
        # mapping instead would strip the wrapper and break Hydra's composition
        # of the curated targets too.
        inner = data.get("target_dict_cfg")
        records = inner if isinstance(inner, dict) else data
        stale = [
            k for k, v in records.items()
            if isinstance(v, dict) and str(v.get("source")) == _HUB_SOURCE
        ]
        if not stale:
            return
        for k in stale:
            records.pop(k, None)
        with open(_TARGETS_DICT, "w") as fh:
            yaml.safe_dump(data, fh, default_flow_style=False, sort_keys=False)
        print(f"[run_tool] cleared {len(stale)} stale uploaded target(s) from the registry", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[run_tool] could not prune the targets registry: {exc}", flush=True)


def _raw_archive_name(job_id: str) -> str:
    """Filesystem-safe stem for the parked tar. The job id is deterministic and
    already known to whoever wants the tree, so nothing extra has to be carried
    back through the result to locate it."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")[:64]
    return cleaned or f"job_{int(time.time())}"


def _park_raw_archive(job_id: str) -> str | None:
    """Move run_pipeline's raw output tar onto the raw Volume. Never raises.

    Capture failing must never fail the run — the runs worth capturing are
    disproportionately the ones that already went wrong — so every problem here
    is printed and swallowed. Returns the Volume path, or None if there was
    nothing to park (e.g. the pipeline was killed before it could tar)."""
    try:
        if not os.path.isfile(_RAW_ARCHIVE_PATH):
            print(f"[run_tool] no raw archive at {_RAW_ARCHIVE_PATH} (nothing captured)", flush=True)
            return None
        size = os.path.getsize(_RAW_ARCHIVE_PATH)
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        stem = _raw_archive_name(job_id)
        dest = os.path.join(_RAW_MOUNT, f"{stem}.tgz")
        mount_real = os.path.realpath(_RAW_MOUNT)
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {stem!r}")
        shutil.move(_RAW_ARCHIVE_PATH, dest)
        try:
            raw.commit()
        except Exception as exc:  # noqa: BLE001 — a commit race must not lose the run
            print(f"[run_tool] raw.commit() raised: {exc}", flush=True)
        print(
            f"[run_tool] raw archive parked: {dest} ({size / 1e6:.1f} MB, volume {_RAW_VOLUME})",
            flush=True,
        )
        return dest
    except Exception as exc:  # noqa: BLE001 — capture is best-effort by design
        print(
            f"[run_tool] raw archive capture failed (non-fatal): {type(exc).__name__}: {exc}",
            flush=True,
        )
        return None


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={_WEIGHTS_MOUNT: weights, _REWARDS_MOUNT: rewards, _RAW_MOUNT: raw},
)
def run_tool(payload: Any) -> dict:
    """Run one Proteina-Complexa search shard. stdout/stderr live-stream to
    Modal's function logs (``modal app logs ranomics-proteina-prod``)."""
    t0 = time.monotonic()
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = ["python3", "-u", _RUN_PIPELINE_REMOTE]
    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"RF3={env.get('PROTEINA_RF3', 'on')} WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))}",
        flush=True,
    )
    for _stale in (
        "/tmp/smoke_results.json",
        _RAW_ARCHIVE_PATH,
        "/tmp/webhook_outcome.json",
        "/tmp/preflight_failure.json",
    ):
        try:
            os.remove(_stale)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"[run_tool] could not remove stale {_stale}: {exc}", flush=True)
    _clear_hub_targets()

    timeout_s = max(60, _MAX_SESSION_S - 120)
    rc = 1
    timed_out = False
    raw_tgz_path: str | None = None
    job_id = str(payload.get("job_id") or "")
    try:
        popen_kwargs: dict[str, Any] = (
            {"start_new_session": True} if hasattr(os, "setsid") else {}
        )
        proc = subprocess.Popen(
            cmd, env=env, stdout=sys.stdout, stderr=sys.stderr, **popen_kwargs,
        )
        rc, timed_out = _wait_with_timeout(
            proc, timeout=timeout_s, started_at=t0, grace_s=15,
        )
    finally:
        raw_tgz_path = _park_raw_archive(job_id)
        for vol, name in ((weights, "weights"), (rewards, "rewards")):
            try:
                vol.commit()
            except Exception as exc:  # pragma: no cover - defensive
                print(f"[run_tool] {name}.commit() raised: {exc}", flush=True)

    elapsed_s = int(time.monotonic() - t0)
    print(f"[run_tool] subprocess exited: {rc} (timed_out={timed_out})", flush=True)

    if timed_out:
        smoke_result: dict | None = {
            "status": "FAILED",
            "runtime_seconds": elapsed_s,
            "provider_job_id": job_id,
            "error": {
                "bucket": "modal_timeout",
                "check": "subprocess_timeout",
                "detail": f"run_pipeline timed out after {timeout_s}s",
            },
        }
    else:
        smoke_result = None
        try:
            with open("/tmp/smoke_results.json") as fh:
                smoke_result = _verify_smoke_result(json.load(fh), job_id)
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[run_tool] failed to read smoke_results.json: {exc}", flush=True)

    out = {
        "exit_code": rc,
        "timed_out": timed_out,
        "runtime_seconds": elapsed_s,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": job_id,
        "smoke_result": smoke_result,
    }
    if raw_tgz_path:
        out["raw_tgz_volume"] = _RAW_VOLUME
        out["raw_tgz_volume_path"] = raw_tgz_path
    return out
