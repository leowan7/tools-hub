"""Modal app for RFD4-Proteina de-novo binder generation (``ranomics-rfd4-prod``).

NOT the same model line as ``tools/proteina/`` (NVIDIA Proteina-Complexa):
separate slug, separate image, separate weights Volume.

Deploy:
    modal deploy tools/rfd4/modal_app.py

``rfd4`` is in the deploy matrix in ``.github/workflows/deploy-modal.yml``,
pinned by tests/test_deploy_paths_exclusions.py::
test_deploy_matrix_is_the_twelve_known_apps. That job depends on the
``rfd4-proteina-weights`` Volume existing, because the declaration below
omits ``create_if_missing`` on purpose; ``modal run
tools/rfd4/seed_volumes.py`` is what creates and seeds it. The Volume does
exist -- seeded 2026-10-30 at rung 2, per
docs/scoping/RFD4-PROTEINA-SCOPE-2026-10-30.md sections 5.6 and 11, and
re-confirmed against the live Modal workspace by the hub lead on 2026-11-10.
No test here can check that either way: nothing in this repo reaches the
Modal account. Reachable by no customer while the adapter is out of the
registry and ``FLAG_TOOL_RFD4`` is unset.

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves this
function via ``modal.Function.from_name("ranomics-rfd4-prod", "run_tool")``
and calls ``.spawn(payload)``. The function writes the payload to env vars and
runs ``run_pipeline.py`` as a subprocess (the self-contained atomic pattern of
tools/iggm and tools/boltz2), which builds the condition spec, runs
``rfd4-generate``, uploads each design via a presigned PUT as it lands, emits
heartbeats, and writes ``/tmp/smoke_results.json``. The wrapper returns that
file inline via ``smoke_result``.

GPU: A100-80GB. Measured, not chosen here: scope doc §5.5 (driver, kernel
launch, tmol compiled operators) and §5.8's 8-design run, both on an
A100-SXM4-80GB. ``memory=65536`` and the weights Volume at ``/data`` are the
same two settings §5.8's run used (``docs/scoping/rung4-probe/rung4_app.py``).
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

_TOOL = "rfd4"
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
# Both local files land in ONE remote directory, and that is what puts
# numbering.py on the subprocess's import path: CPython prepends the script's
# own directory to sys.path, so run_pipeline.py's ``import numbering`` resolves
# to the copy beside it. Modal deploys the single file passed to ``modal
# deploy`` plus auto-detected modules, so run_pipeline.py cannot import
# ``shared/`` and numbering.py has to travel with it.
_PIPELINE_DIR = "/opt/rfd4-pipeline"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = f"{_PIPELINE_DIR}/run_pipeline.py"
_NUMBERING_LOCAL = f"tools/{_TOOL}/numbering.py"
_NUMBERING_REMOTE = f"{_PIPELINE_DIR}/numbering.py"
_GPU = "A100-80GB"
# cu13 is the only accelerator variant proven here, and the Dockerfile's ARG has
# no default on purpose (tools/rfd4/Dockerfile.modal:36-49): its install layer
# exits 2 on an unset value, so this build arg is what makes the image buildable
# at all. cu12 resolves a different package set with no BioIR backend.
_ACCELERATOR = "cu13"
# Raw run archives get their OWN Volume, never the weights Volume: a weights
# Volume has no eviction path, so parking GB-scale run output in it bloats the
# one thing cold starts depend on.
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"
# Must match RAW_ARCHIVE_PATH in run_pipeline.py — the subprocess cannot mount a
# Volume, so it tars to this fixed path and the wrapper moves it onto /raw.
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"
# 45 min. §5.8's 8-design run took 217.4 s wall end to end on a 115 aa target
# (§5.8 line 550), binders 58-116 aa, so this is ~12x that measured figure; the headroom is for a target at
# §4.3's hard_cap_combined_aa and for a cold container paging 2.59 GiB of
# checkpoints off the Volume. A ceiling, not a budget: the wallet's own runtime
# ceiling is step 4's and is not set here.
_MAX_SESSION_S = 2700


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for run_pipeline.py (the same
    env-var contract as tools/iggm, including upload_urls_endpoint for
    per-design streaming)."""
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
        "WEBHOOK_URL": "" if payload.get("webhook_url") is None else str(payload.get("webhook_url")),
        "JOB_ID": "" if payload.get("job_id") is None else str(payload.get("job_id")),
        "JOB_TOKEN": "" if payload.get("job_token") is None else str(payload.get("job_token")),
        "JOB_TIER": str(payload.get("job_tier") or payload.get("tier") or "binder_design"),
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


# The two checkpoints, seeded once by tools/rfd4/seed_volumes.py.
# ``create_if_missing`` is deliberately absent: an empty Volume would let a run
# start and die inside upstream's weight loader, and the seeder is what creates
# this Volume.
weights = modal.Volume.from_name("rfd4-proteina-weights")
raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _stash_raw(job_id: str) -> dict[str, str]:
    """Park the pipeline's raw work-tree archive on the raw Volume.

    Returns the top-level keys the caller merges into its return dict, or ``{}``
    if there was nothing to park. Best-effort: never raises — a run that died
    before writing an archive is exactly when the rest of the result matters.

    A Volume rather than an upload or an inline return, for the reasons
    ``tools/iggm/modal_app.py::_stash_raw`` records: ``gpu/modal_client.py``
    flows the returned dict into the ``tool_jobs.result`` JSONB column, and
    Supabase Storage caps objects at 20 MB with no tar in its MIME allowlist.
    """
    try:
        if not os.path.isfile(_RAW_ARCHIVE):
            print(f"[raw] no archive at {_RAW_ARCHIVE} (pipeline died before tarring?)", flush=True)
            return {}
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")[:64]
        if not safe:
            safe = f"unknown_{int(time.time())}"
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        dest = os.path.join(_RAW_MOUNT, f"{safe}.tgz")
        mount_real = os.path.realpath(_RAW_MOUNT)
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {safe!r}")
        size = os.path.getsize(_RAW_ARCHIVE)
        shutil.move(_RAW_ARCHIVE, dest)
        try:
            raw.commit()
        except Exception as exc:
            # Report the path anyway: a commit race must not lose the pointer.
            print(f"[raw] raw.commit() raised: {exc}", flush=True)
        print(f"[raw] parked {size / 1e6:.1f} MB at {dest} (volume {_RAW_VOLUME})", flush=True)
        return {"raw_tgz_volume": _RAW_VOLUME, "raw_tgz_volume_path": dest}
    except Exception as exc:
        print(f"[raw] stash failed (non-fatal): {type(exc).__name__}: {exc}", flush=True)
        return {}


image = (
    modal.Image.from_dockerfile(
        _DOCKERFILE, add_python=None, build_args={"RFD4_ACCELERATOR": _ACCELERATOR}
    )
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
    .add_local_file(_NUMBERING_LOCAL, _NUMBERING_REMOTE, copy=True)
)

app = modal.App("ranomics-rfd4-prod")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    # /data is where upstream's configs/inference.yaml:39 and :46 resolve the
    # flow and autoencoder checkpoints, via DATA_PATH in the Dockerfile.
    volumes={"/data": weights, _RAW_MOUNT: raw},
    memory=65536,
)
def run_tool(payload: Any) -> dict:
    """Run one RFD4-Proteina binder-generation session. stdout/stderr
    live-stream to Modal's function logs (``modal app logs ranomics-rfd4-prod``)."""
    t0 = time.monotonic()
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = ["python3", "-u", _RUN_PIPELINE_REMOTE]
    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))}",
        flush=True,
    )
    for _stale in (
        "/tmp/smoke_results.json",
        _RAW_ARCHIVE,
        "/tmp/webhook_outcome.json",
        "/tmp/preflight_failure.json",
    ):
        try:
            os.remove(_stale)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"[run_tool] could not remove stale {_stale}: {exc}", flush=True)

    timeout_s = max(60, _MAX_SESSION_S - 120)
    rc = 1
    timed_out = False
    raw_info: dict[str, str] = {}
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
        raw_info = _stash_raw(job_id)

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
