"""Modal app for D4 - ESMFold standalone (``ranomics-esmfold-prod``).

Deploy:
    modal deploy tools/esmfold/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves
this function via ``modal.Function.from_name("ranomics-esmfold-prod",
"run_tool")`` and calls ``.spawn(payload)``. The function body writes
the payload to env vars and runs the standalone ``run_pipeline.py``
subprocess, which writes results to ``/tmp/smoke_results.json``. The
wrapper reads that file and returns it inline via ``smoke_result`` so
the hub can poll the FunctionCall return value rather than wait on the
webhook - identical shape to the D1 MPNN + D3 ColabFold apps.

Self-contained rationale: Modal deploys only the single file you pass
to ``modal deploy`` plus modules it can auto-detect. The Kendrew apps
had portability bugs with sibling-module imports, so the same pattern
(fully self-contained) applies here.

GPU: A100-40GB per ATOMIC-TOOLS.md D4 section - ESMFold-3B needs ~25 GB
at inference for monomers up to 400 aa, so A10G-24GB would OOM. The
A100-40GB gives headroom and matches the PRODUCT-PLAN.md "Credit rates"
SKU row for ESMFold.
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

_TOOL = "esmfold"
# Paths resolved relative to the repo root at ``modal deploy`` time.
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/run_pipeline.py"
_GPU = "A100-40GB"
# Raw run artifacts get their OWN Volume - never a weights/model cache, which
# exists to make cold starts cheap, has no eviction path, and would then be
# impossible to reap without touching weights.
_RAW_VOLUME_NAME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"
# Fixed path run_pipeline.py tars its complete work dir to. It cannot mount a
# Volume itself (it runs as a subprocess), so it drops the archive here and
# this wrapper parks it. Keep in sync with run_pipeline.RAW_ARCHIVE_PATH.
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"
# 60 min ceiling covers the standalone tier (~30 s warm) and the batch
# preset (up to 500 records at ~5 s/seq sequential on a warm A100-40GB,
# leaving headroom for cold weight load + tail-end uploads).
_MAX_SESSION_S = 3600
_PYTHON = "python3"


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for ``run_pipeline.py``.

    Mirrors the Kendrew / MPNN / ColabFold app env-var contract so
    ``run_pipeline.py`` stays provider-agnostic. The tier determines
    whether the inline FASTA is used (standalone tier) or ignored in
    favour of the baked smoke fixture.
    """
    env: dict[str, str] = {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": payload.get("job_spec") or {},
                "input_presigned_url": payload.get("input_presigned_url") or "",
                # Required for the batch preset's partial-results streaming.
                # The standalone tier ignores it (results inline via the
                # function return value). Matches the Boltz-2 contract at
                # tools/boltz2/modal_app.py:_build_run_env.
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
        f"[run_tool] loaded smoke_results.json: status={loaded.get('status')}",
        flush=True,
    )
    return loaded


image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

app = modal.App("ranomics-esmfold-prod")

raw_volume = modal.Volume.from_name(_RAW_VOLUME_NAME, create_if_missing=True)


def _park_raw_archive(job_id: str) -> dict:
    """Move run_pipeline.py's raw archive onto the raw Volume, keyed by job id.

    Why a Volume rather than an upload or an inline return - all three were
    checked, this is the only one that works:
      - ``gpu/modal_client.py`` rejects a non-dict return outright, and
        ``webhooks/modal.py`` nulls one.
      - A big b64 blob inside the returned dict flows into the ``tool_jobs``
        ``result`` JSONB column; ``shared/jobs.py`` exists because inline b64
        already broke that once - the UPDATE throws and the job never leaves
        "running".
      - Supabase Storage caps objects at 20 MB and its MIME allowlist has no
        gzip/tar.
    Keying on the job id means nothing new has to travel through the DB at all:
    ``_interpret_pipeline_return`` ignores unknown top-level keys, so this needs
    zero client changes.

    Best-effort: never raises, and never gates the run's own result.
    """
    try:
        if not os.path.isfile(_RAW_ARCHIVE):
            print(
                f"[run_tool] no raw archive at {_RAW_ARCHIVE} - pipeline died "
                "before it could tar (see logs above)",
                flush=True,
            )
            return {}
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")[:64]
        if not stem:
            # Direct ``modal run`` invocations carry no job_id; still park it.
            stem = f"nojob-{int(time.time())}"
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        dest = os.path.join(_RAW_MOUNT, f"{stem}.tgz")
        mount_real = os.path.realpath(_RAW_MOUNT)
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {stem!r}")
        shutil.move(_RAW_ARCHIVE, dest)
        size = os.path.getsize(dest)
        out = {
            "raw_tgz_volume": _RAW_VOLUME_NAME,
            "raw_tgz_volume_path": dest,
            "raw_tgz_bytes": size,
        }
        try:
            raw_volume.commit()
        except Exception as exc:  # a commit race must not lose the run
            out["raw_error"] = f"volume commit failed: {exc}"
            print(f"[run_tool] raw volume commit failed: {exc}", flush=True)
        print(
            f"[run_tool] raw archive parked at {dest} ({size} bytes) on volume "
            f"{_RAW_VOLUME_NAME}",
            flush=True,
        )
        return out
    except Exception as exc:
        print(f"[run_tool] raw archive capture failed (non-fatal): {exc}", flush=True)
        return {}


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={_RAW_MOUNT: raw_volume},
)
def run_tool(payload: Any) -> dict:
    """Run one ESMFold session (smoke or standalone).

    Subprocess stdout/stderr stream live to Modal's function logs so
    failures are visible via ``modal app logs ranomics-esmfold-prod``
    without fetching the FunctionCall return.

    ``payload`` is annotated ``Any`` rather than ``dict`` because the
    Modal CLI refuses to introspect bare ``dict`` / parameterised
    ``dict[str, ...]`` annotations (``unparseable annotation: dict``)
    when invoking via ``modal run tools/esmfold/modal_app.py::run_tool
    --payload '{...}'``. The webhook caller in
    ``gpu.modal_client.ModalClient.submit(...).spawn(payload)`` passes
    a dict either way; ``Any`` keeps both call paths alive. Lifted from
    the D1 MPNN + D3 ColabFold fixes.
    """
    t0 = time.monotonic()
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = [_PYTHON, "-u", _RUN_PIPELINE_REMOTE]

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

    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))}",
        flush=True,
    )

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
        raw_info = _park_raw_archive(job_id)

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
