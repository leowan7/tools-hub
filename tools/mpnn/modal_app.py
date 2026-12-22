"""Modal app for D1 — ProteinMPNN standalone (``ranomics-mpnn-prod``).

Deploy:
    modal deploy tools/mpnn/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves
this function via ``modal.Function.from_name("ranomics-mpnn-prod",
"run_tool")`` and calls ``.spawn(payload)``. The function body writes
the payload to env vars and runs the standalone ``run_pipeline.py``
subprocess, which writes results to ``/tmp/smoke_results.json``. The
wrapper reads that file and returns it inline via ``smoke_result`` so
the hub can poll the FunctionCall return value rather than wait on the
webhook — identical shape to the composite Kendrew apps.

Self-contained rationale: Modal deploys only the single file you pass
to ``modal deploy`` plus modules it can auto-detect. The Kendrew apps
had portability bugs with sibling-module imports, so the same pattern
(fully self-contained) applies here.

GPU: A10G-24GB per ATOMIC-TOOLS.md D1 section — MPNN does not need an
A100 seat.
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

_TOOL = "mpnn"
# Paths resolved relative to the repo root at ``modal deploy`` time.
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/run_pipeline.py"
_GPU = "A10G"
_MAX_SESSION_S = 600  # 10 min per ATOMIC-TOOLS.md D1 timeout.
_PYTHON = "python3"

# Raw run artifacts get their OWN Volume — never a weights/cache volume, which
# has no eviction path and exists to keep cold starts cheap.
#
# A Volume, rather than an upload or an inline return, because all three were
# checked: gpu/modal_client.py rejects a non-dict return; webhooks/modal.py
# NULLs a non-dict result; a big b64 inside the returned dict flows into the
# tool_jobs.result JSONB column and throws on UPDATE, wedging the job in
# "running" (shared/jobs.py already carries the scar tissue for that); and
# Supabase Storage caps objects at 20 MB with no gzip/tar in its MIME
# allowlist. Naming the tar after the job id means nothing new has to travel
# through the DB at all — _interpret_pipeline_return ignores unknown top-level
# keys, so this needs zero client changes.
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"  # written by run_pipeline.py's _archive_raw
raw_volume = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for ``run_pipeline.py``.

    Mirrors the Kendrew app env-var contract so ``run_pipeline.py``
    stays provider-agnostic. The tier determines whether
    ``input_presigned_url`` is used (standalone tier) or ignored in
    favour of the baked smoke target.
    """
    env: dict[str, str] = {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": payload.get("job_spec") or {},
                "input_presigned_url": payload.get("input_presigned_url") or "",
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
        f"[run_tool] loaded smoke_results.json: status={smoke_result.get('status')}",
        flush=True,
    )
    return smoke_result


def _ship_raw(job_id: str) -> dict[str, str]:
    """Park run_pipeline.py's raw archive on the raw Volume. Never raises.

    Returns the two keys that tell the caller where the tar landed, or ``{}``
    if there was nothing to park. Capture must never fail the run: a tool that
    crashed before writing output is exactly when the tree matters most, so
    problems are printed, not raised.
    """
    try:
        if not os.path.isfile(_RAW_ARCHIVE):
            print(
                f"[raw] no archive at {_RAW_ARCHIVE} — pipeline died before its "
                f"finally ran (hard timeout / OOM kill?)",
                flush=True,
            )
            return {}
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")[:64]
        if not name:
            name = f"unknown_{int(time.time())}"
        dest = os.path.join(_RAW_MOUNT, f"{name}.tgz")
        mount_real = os.path.realpath(_RAW_MOUNT)
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {name!r}")
        shutil.move(_RAW_ARCHIVE, dest)
        size = os.path.getsize(dest)
        try:
            raw_volume.commit()
        except Exception as exc:  # noqa: BLE001 — a commit race must not lose the run
            print(f"[raw] volume commit failed (non-fatal): {exc}", flush=True)
        print(
            f"[raw] parked {size / 1e6:.1f} MB at {dest} (volume {_RAW_VOLUME})",
            flush=True,
        )
        return {"raw_tgz_volume": _RAW_VOLUME, "raw_tgz_volume_path": dest}
    except Exception as exc:  # noqa: BLE001 — capture is best-effort by design
        print(f"[raw] capture failed (non-fatal): {type(exc).__name__}: {exc}", flush=True)
        return {}


image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

app = modal.App("ranomics-mpnn-prod")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={_RAW_MOUNT: raw_volume},
)
def run_tool(payload: Any) -> dict:
    """Run one MPNN session (smoke or standalone).

    Subprocess stdout/stderr stream live to Modal's function logs so
    failures are visible via ``modal app logs ranomics-mpnn-prod``
    without fetching the FunctionCall return.

    ``payload`` is annotated ``Any`` rather than ``dict`` because the
    Modal CLI refuses to introspect bare ``dict`` / parameterised
    ``dict[str, ...]`` annotations (``unparseable annotation: dict``).
    The webhook caller in
    ``gpu.modal_client.ModalClient.submit(...).spawn(payload)`` passes
    a dict either way.

    THAT NO LONGER BUYS THE CLI PATH. modal client 1.4.2 rejects ``Any``
    too -- ``Parameter `payload` has unparseable annotation: Any`` -- so
    ``modal run ...::run_tool --payload '{...}'``, which this docstring
    used to advertise, does not work at all. Verified 2026-08-14. To
    drive this function by hand use a local entrypoint, which sidesteps
    CLI annotation parsing entirely:

        modal run tools/mpnn/_canary_fixed_positions.py

    The annotation stays ``Any`` because narrowing it now would only
    trade one CLI rejection for another. The other eight tools carry the
    same stale claim.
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
        raw_info = _ship_raw(job_id)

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
