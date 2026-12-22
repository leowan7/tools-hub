"""Modal app for Boltz-2 cofold validation (``ranomics-boltz2-prod``).

Deploy:
    modal deploy tools/boltz2/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves
this function via ``modal.Function.from_name("ranomics-boltz2-prod",
"run_tool")`` and calls ``.spawn(payload)``. The function body writes
the payload to env vars and runs ``run_pipeline.py`` as a subprocess,
which folds each binder against the antigen, uploads per-design PDBs via
presigned PUT URLs requested from the hub, emits heartbeats with the
per-design ``new_candidate`` for the live status page, and writes a
final summary to ``/tmp/smoke_results.json``. The wrapper reads that file
and returns it inline via ``smoke_result`` so the hub can poll the
FunctionCall return value rather than wait on the webhook — identical
shape to the other atomic tools (MPNN, AF2, ColabFold, ESMFold).

Self-contained rationale: Modal deploys only the single file you pass to
``modal deploy`` plus modules it can auto-detect. The Kendrew apps had
portability bugs with sibling-module imports, so the same self-contained
pattern applies here.

GPU: A100-40GB. A single-sequence design measured ~69 s on this SKU, and
the first of a run ~13 s more — provenance and caveats in the runtime
note in ``tools/boltz2/__init__.py``. The "~15 s kernel plus a ~30 s cold
weight load" split those figures replace is not a per-design cost: that
run gave every design its own ``boltz predict`` process, so each one paid
start-up and a model load, and designs 2 and 3 took 68.5 s and 69.5 s.
Those are whole-process times, so they cannot test either term alone.
``standalone`` no longer folds that way — ``run_pipeline.py::main``
chunks designs into one process each ``FOLD_CHUNK``, which pays the
~60-70 s of start-up once a chunk instead of once a design. So ~69 s is
now a ceiling, and the rate under chunking has not been measured in
prod; see the batching note in ``tools/boltz2/__init__.py``.
The ``msa_server`` preset adds an MSA fetch from the public ColabFold
MMseqs2 endpoint and measures ~214 s/design aggregate, ~3x standalone.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from typing import Any

import modal

_TOOL = "boltz2"
# Paths resolved relative to the repo root at ``modal deploy`` time.
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/run_pipeline.py"
_GPU = "A100-40GB"
# 60 min ceiling. The "soft 10-binder limit" this comment used to lean on
# does not exist. The enforced ceilings live in ``tools/boltz2/__init__.py``
# and are both applied in its ``validate``: ``MAX_BINDERS = 50``, and
# ``MAX_BINDERS_BY_PRESET["msa_server"] = 16``, sized against THIS constant.
# ``tools/boltz2/meta.py`` advertises that pair to users.
#
# EXTRAPOLATING the PER-DESIGN rates, the two presets landed on opposite
# sides of this ceiling. standalone (81.9 s first design including model
# load, ~69 s marginal): 81.9 + 49 * 69 = ~3463 s, ~4% UNDER. msa_server
# (~214 s/design aggregate, measured 2026-09-21): 50 * 214 = ~10700 s,
# ~3x OVER — it crosses 3600 s at the 17th binder, so a 50-binder
# msa_server run CANNOT finish inside this timeout, which is why that
# preset is capped at 16 (~3424 s) rather than 50. Both are extrapolations
# from three folds at 242-246 aa, not measured 50-binder runs, and longer
# binders push both higher.
#
# CHUNKING HAS SINCE HAPPENED, on standalone only, so that preset's ~4% is
# historical: ``run_pipeline.py``'s ``FOLD_CHUNK`` pays start-up once per
# chunk, which extrapolates 50 standalone binders to ~1000-1525 s and ~58-72%
# under this ceiling. That is an extrapolation from 3- and 5-record probes,
# not a 50-binder run — see the batching note in ``tools/boltz2/__init__.py``
# for what was and was not measured. msa_server is NOT chunked, so its ~3x
# overrun and the cap of 16 stand exactly as above.
#
# Deliberately NOT raised here. An overrun is survivable: each design is
# PUT to its own presigned URL as it is collected, by
# ``tools/boltz2/run_pipeline.py::upload_pdb`` called from inside the
# per-design loop in ``tools/boltz2/run_pipeline.py::main``, so a timeout
# loses the tail of the batch rather than the run. On standalone that tail
# now rounds up to a chunk, since a design is collected only after its
# chunk's process exits — a smaller absolute risk on a run that is ~3x
# shorter, but a coarser one. Raising this ceiling or lifting the
# msa_server cap back to 50 still both belong with a real large-batch
# measurement, which does not exist yet.
_MAX_SESSION_S = 3600
_PYTHON = "python3"
# Where ``run_pipeline.py`` tars its complete work tree at teardown, and where
# this wrapper parks it. The archive gets its OWN Volume, never the weights
# cache: a weights volume exists to make cold starts cheap and has no eviction
# path, so parking GB-scale run output in it bloats the very thing it is for
# and leaves no way to reap raw without touching weights.
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"
_RAW_VOLUME = "ranomics-boltz2-raw"
_RAW_MOUNT = "/raw"


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for ``run_pipeline.py``.

    Mirrors the MPNN/AF2 env-var contract so ``run_pipeline.py`` stays
    provider-agnostic. Unlike MPNN, Boltz-2 also needs
    ``upload_urls_endpoint`` because each per-design PDB is uploaded
    individually as the fold completes — partial-results streaming.
    """
    env: dict[str, str] = {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": payload.get("job_spec") or {},
                "input_presigned_url": payload.get("input_presigned_url") or "",
                "upload_urls_endpoint": payload.get("upload_urls_endpoint") or "",
                "job_token": payload.get("job_token") or "",
                "tier": payload.get("tier") or "",
            }
        ),
        "WEBHOOK_URL": "" if payload.get("webhook_url") is None else str(payload.get("webhook_url")),
        "JOB_ID": "" if payload.get("job_id") is None else str(payload.get("job_id")),
        "JOB_TOKEN": "" if payload.get("job_token") is None else str(payload.get("job_token")),
        "JOB_TIER": str(payload.get("job_tier") or "standalone"),
    }
    return env


def _merged_environment(payload: dict) -> dict[str, str]:
    """Merge run-specific env vars into the container's existing env."""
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


def _clear_stale_tmp() -> None:
    for path in (
        "/tmp/smoke_results.json",
        _RAW_ARCHIVE,
        "/tmp/webhook_outcome.json",
        "/tmp/preflight_failure.json",
    ):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"[run_tool] could not remove stale {path}: {exc}", flush=True)


def _kill_process_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        if hasattr(os, "killpg"):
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


def _run_pipeline_with_timeout(
    cmd: list[str], env: dict[str, str], timeout_s: int, grace_s: int = 15,
) -> tuple[int, bool]:
    import sys

    if hasattr(os, "setsid"):
        proc = subprocess.Popen(
            cmd, env=env, stdout=sys.stdout, stderr=sys.stderr, start_new_session=True,
        )
    else:
        proc = subprocess.Popen(cmd, env=env, stdout=sys.stdout, stderr=sys.stderr)
    try:
        return proc.wait(timeout=timeout_s), False
    except subprocess.TimeoutExpired:
        print(f"[run_tool] subprocess timed out after {timeout_s}s; terminating pg", flush=True)
        _kill_process_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        return 124, True
    except BaseException:
        _kill_process_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        raise


def _load_and_verify_smoke_result(expected_job_id: str) -> dict | None:
    try:
        with open("/tmp/smoke_results.json") as fh:
            smoke_result = json.load(fh)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[run_tool] failed to read smoke_results.json: {exc}", flush=True)
        return None
    if not isinstance(smoke_result, dict):
        return None
    exp_id = str(expected_job_id or "").strip()
    got_id = str(
        smoke_result.get("provider_job_id") or smoke_result.get("job_id") or ""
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
        f"[run_tool] loaded smoke_results.json: "
        f"status={smoke_result.get('status')} "
        f"completed={smoke_result.get('designs_completed')}/"
        f"{smoke_result.get('designs_total')}",
        flush=True,
    )
    return smoke_result


def _park_raw_archive(job_id: str) -> dict[str, str]:
    raw_info: dict[str, str] = {}
    try:
        if os.path.isfile(_RAW_ARCHIVE):
            os.makedirs(_RAW_MOUNT, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")[:64]
            if not safe:
                safe = f"unknown_{int(time.time())}"
            dest = os.path.join(_RAW_MOUNT, f"{safe}.tgz")
            mount_real = os.path.realpath(_RAW_MOUNT)
            if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
                raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {safe!r}")
            shutil.move(_RAW_ARCHIVE, dest)
            try:
                raw.commit()
            except Exception as exc:
                print(f"[run_tool] raw.commit() raised: {exc}", flush=True)
            raw_info = {
                "raw_tgz_volume": _RAW_VOLUME,
                "raw_tgz_volume_path": dest,
            }
            print(
                f"[run_tool] raw tree parked at {dest} (volume {_RAW_VOLUME}, "
                f"{os.path.getsize(dest) / 1e6:.1f} MB)",
                flush=True,
            )
        else:
            print(f"[run_tool] no {_RAW_ARCHIVE} to park", flush=True)
    except Exception as exc:
        print(f"[run_tool] raw capture failed (non-fatal): {exc}", flush=True)
    return raw_info


# Boltz-2's model cache, ~7.4 GiB. boltz 2.2.1's ``download_boltz2`` fetches
# ~5.7 GiB (boltz2_conf.ckpt 2.1 GiB, boltz2_aff.ckpt 1.9 GiB, mols.tar
# 1.7 GiB) and unpacks mols.tar into mols/, another 1.7 GiB in 45,227 files
# that the top-level listing shows as a 311.9 KiB dir. Checked 2026-09-23
# with ``modal volume ls boltz2-weights`` (add ``mols`` to size the dir).
# Scratch apps this repo does not track also mount this Volume, so re-list
# before trusting these figures.
#
# The cache has been populated since 2026-05-29 (the three files' dates), so as
# of 2026-09-23 prod cold starts download none of it. ``download_boltz2`` skips
# each step whose output is already in its cache dir, and that dir is this
# Volume: ``tools/boltz2/run_pipeline.py::run_boltz`` passes no ``--cache`` and
# nothing in this repo or the base image sets ``$BOLTZ_CACHE``, so boltz's
# ``get_cache_path`` falls back to ``~/.boltz``. That is ``/root/.boltz``, as
# neither ``tools/boltz2/Dockerfile.modal`` nor its base image sets USER or
# ``$HOME``, and ``run_tool`` mounts this Volume there. If the Volume is ever
# emptied, the next cold start fetches the ~5.7 GiB and unpacks mols/ again:
# untimed, and not in the ``_MAX_SESSION_S`` arithmetic above.
weights = modal.Volume.from_name("boltz2-weights", create_if_missing=True)

# Raw run artefacts, keyed by job id. Deterministic naming means nothing new has
# to travel through the DB: the caller already knows the job id, and top-level
# return keys are ignored by the hub's ``_interpret_pipeline_return``, so this
# needs zero client changes.
raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)

image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

app = modal.App("ranomics-boltz2-prod")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={"/root/.boltz": weights, _RAW_MOUNT: raw},
)
def run_tool(payload: Any) -> dict:
    """Run one Boltz-2 session.

    Subprocess stdout/stderr stream live to Modal's function logs so
    failures are visible via ``modal app logs ranomics-boltz2-prod``
    without fetching the FunctionCall return.

    ``payload`` is annotated ``Any`` for the same reason MPNN's is —
    Modal CLI dict annotation introspection is finicky.
    """
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = [_PYTHON, "-u", _RUN_PIPELINE_REMOTE]

    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))}",
        flush=True,
    )

    _clear_stale_tmp()

    timeout_s = max(60, _MAX_SESSION_S - 30)
    t0 = time.time()
    rc = 1
    timed_out = False
    raw_info: dict[str, str] = {}
    job_id = str(payload.get("job_id") or "")
    try:
        rc, timed_out = _run_pipeline_with_timeout(cmd, env, timeout_s)
    finally:
        raw_info = _park_raw_archive(job_id)
        try:
            weights.commit()
        except Exception as exc:
            print(f"[run_tool] weights.commit() raised: {exc}", flush=True)

    elapsed_s = int(time.time() - t0)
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
        smoke_result = _load_and_verify_smoke_result(job_id)

    return {
        "exit_code": rc,
        "timed_out": timed_out,
        "runtime_seconds": elapsed_s,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": job_id,
        "smoke_result": smoke_result,
        **raw_info,
    }
