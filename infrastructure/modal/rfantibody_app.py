"""Modal app for RFantibody (self-contained; no cross-module imports).

Deploy:
    modal deploy infrastructure/modal/rfantibody_app.py

See ``bindcraft_app.py`` for the rationale on why every per-tool app file is
self-contained instead of importing shared helpers from a sibling module.

GPU: A100-40GB. Max session: 23 hours.
Greenfield on Modal — was not configured on RunPod.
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

_TOOL = "rfantibody"
# See bindcraft_app.py for rationale on string-relative paths.
_DOCKERFILE = f"docker/{_TOOL}/Dockerfile.modal"
_RUN_PIPELINE_LOCAL = f"docker/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/run_pipeline.py"
_GPU = "A100-40GB"
_MAX_SESSION_S = 82800
_PYTHON = "python3"

# Raw run artifacts get their OWN Volume, never a weights or cache volume: those
# exist to make cold starts cheap and have no eviction path, so parking GB-scale
# run output in one bloats the very thing it is for.
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"
# Must match _RAW_ARCHIVE_PATH in docker/rfantibody/run_pipeline.py — that script
# runs as a subprocess and cannot mount a Volume, so it tars its work dir to this
# fixed path and this wrapper moves it onto the Volume.
_RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"

raw_volume = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _build_run_env(payload: dict) -> dict[str, str]:
    # ``tier`` and ``input_pdb_url`` support smoke/mini_pilot modes —
    # see docs/SMOKE-TEST-SPEC.md.
    env: dict[str, str] = {
        "JOB_PAYLOAD": json.dumps({
            # Required by the ToolPayload contract validated in run_pipeline.py.
            "job_id": "" if payload.get("job_id") is None else str(payload.get("job_id")),
            "job_spec": payload.get("job_spec") or {},
            "input_presigned_url": payload.get("input_presigned_url") or "",
            "job_token": payload.get("job_token") or "",
            "upload_urls_endpoint": payload.get("upload_urls_endpoint") or "",
            "tier": payload.get("tier") or "",
            "input_pdb_url": payload.get("input_pdb_url") or "",
        }),
        "WEBHOOK_URL": "" if payload.get("webhook_url") is None else str(payload.get("webhook_url")),
        "JOB_ID": "" if payload.get("job_id") is None else str(payload.get("job_id")),
        "JOB_TOKEN": "" if payload.get("job_token") is None else str(payload.get("job_token")),
        "JOB_TIER": str(payload.get("job_tier") or "pilot"),
        "SESSION_INDEX": str(0 if payload.get("session_index") is None else payload.get("session_index")),
        "TOTAL_BUDGET_HOURS": str(payload.get("total_budget_hours", 4) or 4),
        "RESUME_STATE_PATH": str(payload.get("resume_state_path", "") or ""),
        "PROVIDER_JOB_ID": "" if payload.get("provider_job_id") is None else str(payload.get("provider_job_id")),
    }
    session_deadline = payload.get("session_deadline_unix")
    if session_deadline:
        env["SESSION_DEADLINE_UNIX"] = str(int(session_deadline))
    return env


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

    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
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
    print(f"[run_tool] loaded smoke_results.json: status={loaded.get('status')}", flush=True)
    return loaded


image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    # certifi floor: 2026.10.23 removes the emSign Root CA - C1 and ECC C3 roots.
    .run_commands('uv pip install --no-cache --python /opt/rfantibody/.venv/bin/python "certifi==2026.10.23"')
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
    # Bake the PD-L1 smoke fixture into the image. Must use add_local_file
    # (not a COPY in the Dockerfile) because modal.Image.from_dockerfile uses
    # the Dockerfile's directory as the build context, so repo-root paths
    # aren't visible to COPY. See docs/SMOKE-TEST-SPEC.md.
    .add_local_file(
        "backend/tests/fixtures/target_pdl1.pdb",
        "/opt/smoke_target.pdb",
        copy=True,
    )
    .add_local_file(
        "backend/pdb_utils/pipeline_normalize.py",
        "/opt/pipeline_normalize.py",
        copy=True,
    )
    # Vendored sync from tools-hub/contracts/ — see contracts/__init__.py header.
    .add_local_dir("./contracts", "/opt/contracts", copy=True)
)

app = modal.App(f"ranomics-{_TOOL}-prod")


def _park_raw_archive(job_id: str, session_index: int = 0) -> dict:
    """Move run_pipeline.py's raw work-dir tar onto the raw Volume.

    run_pipeline.py tars its ENTIRE work dir to _RAW_ARCHIVE_PATH in its finally,
    before the rmtree — see archive_raw_outputs() there for why the container must
    not be the thing that decides which fields were worth keeping.

    The tar rides a Volume rather than the return dict or Storage because the
    alternatives are dead ends, not because a Volume is elegant:
      - gpu/modal_client.py rejects a non-dict return outright, and webhooks/
        modal.py nulls a non-dict result.
      - a big inline b64 in the returned dict flows into the tool_jobs.result
        JSONB column; that UPDATE already threw once on oversized inline b64 and
        left jobs stuck "running" (tools-hub shared/jobs.py exists for that).
      - Supabase Storage caps objects at 20 MB and its MIME allowlist has no
        gzip/tar.
    Naming the object after the job id means nothing new travels through the DB.
    The keys returned here are top level, and _interpret_pipeline_return ignores
    unknown top-level keys, so this needs zero client changes.

    Best-effort: never raises. Capture must not fail a run that already produced
    real science.
    """
    info: dict = {}
    try:
        if not os.path.isfile(_RAW_ARCHIVE_PATH):
            # Not necessarily an error: a hard timeout or OOM-kill of the
            # subprocess never reaches the finally that writes the tar.
            print(f"[raw] no archive at {_RAW_ARCHIVE_PATH}", flush=True)
            return info

        os.makedirs(_RAW_MOUNT, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")[:64]
        if not safe:
            safe = f"unknown_{int(time.time())}"
        try:
            session = int(session_index or 0)
        except (TypeError, ValueError):
            session = 0
        fname = f"{safe}.tgz" if session == 0 else f"{safe}_s{session}.tgz"
        dest = os.path.join(_RAW_MOUNT, fname)
        mount_real = os.path.realpath(_RAW_MOUNT)
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {fname!r}")
        size = os.path.getsize(_RAW_ARCHIVE_PATH)
        shutil.move(_RAW_ARCHIVE_PATH, dest)
        # Hand the caller the pointer before committing: if the commit races, the
        # location is still worth reporting.
        info["raw_tgz_volume"] = _RAW_VOLUME
        info["raw_tgz_volume_path"] = dest
        try:
            raw_volume.commit()
        except Exception as exc:
            info["raw_error"] = f"volume commit failed: {exc}"
            print(f"[raw] volume commit failed: {exc}", flush=True)
        print(f"[raw] parked {size / 1e6:.1f} MB at {dest} (volume {_RAW_VOLUME})",
              flush=True)
    except Exception as exc:
        info["raw_error"] = f"{type(exc).__name__}: {exc}"
        print(f"[raw] failed to park archive (non-fatal): {exc}", flush=True)
    return info


@app.function(image=image, gpu=_GPU, timeout=_MAX_SESSION_S,
              volumes={_RAW_MOUNT: raw_volume})
def run_tool(payload: dict) -> dict:
    """Run one RFantibody session.

    Subprocess output streams live to Modal logs for debugging.
    """
    t0 = time.monotonic()
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = [_PYTHON, "-u", _RUN_PIPELINE_REMOTE]

    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
          f"WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))}", flush=True)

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

    timeout_s = max(60, _MAX_SESSION_S - 120)
    rc = 1
    timed_out = False
    raw_info: dict = {}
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
        raw_info = _park_raw_archive(job_id, payload.get("session_index", 0))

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

    webhook_outcome: dict | None = None
    try:
        with open("/tmp/webhook_outcome.json") as fh:
            webhook_outcome = json.load(fh)
        print(f"[run_tool] webhook_outcome: {webhook_outcome}", flush=True)
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[run_tool] failed to read webhook_outcome.json: {exc}", flush=True)

    return {
        "exit_code": rc,
        "timed_out": timed_out,
        "runtime_seconds": elapsed_s,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": job_id,
        "smoke_result": smoke_result,
        "webhook_outcome": webhook_outcome,
        **raw_info,
    }
