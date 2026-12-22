"""Modal app for IgGM antibody / nanobody design (``ranomics-iggm-prod``).

Deploy:
    modal deploy tools/iggm/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves this
function via ``modal.Function.from_name("ranomics-iggm-prod", "run_tool")``
and calls ``.spawn(payload)``. The function writes the payload to env vars
and runs ``run_pipeline.py`` as a subprocess (self-contained atomic pattern,
identical to boltz2), which builds the IgGM FASTA (antigen from the uploaded
PDB), runs ``design.py``, uploads designs via presigned PUT URLs, emits
heartbeats, and writes ``/tmp/smoke_results.json``. The wrapper returns that
file inline via ``smoke_result``.

GPU: A100-40GB. Weights (ESM-PPI-650M-Ab + the per-task design trunk +
IGSO3 buffer) auto-download from Zenodo record 16909543 on first run; the
``iggm-checkpoints`` Volume caches them so only the first prod run pays the
download. If the largest antibody+antigen complex OOMs on 40GB, bump
``_GPU`` and the wallet ``gpu_class`` to A100-80GB together.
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

_TOOL = "iggm"
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/IgGM/run_pipeline.py"
_GPU = "A100-40GB"
# Raw run archives get their OWN Volume, never the checkpoints cache: a weights
# cache exists to make cold starts cheap and has no eviction path, so parking
# GB-scale run output in it bloats the very thing it is for and leaves no way to
# reap raw without touching weights.
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"
# Must match RAW_ARCHIVE_PATH in run_pipeline.py — the subprocess cannot mount a
# Volume, so it tars to this fixed path and the wrapper moves it onto /raw.
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"
# 60 min ceiling — covers a 100-sample affinity-maturation run plus the
# cold Zenodo weight pull on the first run (subsequent runs hit the Volume).
_MAX_SESSION_S = 3600


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for run_pipeline.py (mirrors
    the boltz2 env-var contract; IgGM also needs upload_urls_endpoint for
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
        "JOB_TIER": str(payload.get("job_tier") or payload.get("tier") or "complex_prediction"),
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
        f"[run_tool] loaded smoke_results.json: status={smoke_result.get('status')} "
        f"completed={smoke_result.get('designs_completed')}/"
        f"{smoke_result.get('designs_total')}",
        flush=True,
    )
    return smoke_result


# IgGM checkpoints (Zenodo 16909543) cache here across cold starts. VERIFIED:
# IgGM saves each checkpoint to `{os.getcwd()}/checkpoints/<model>.pth`, and
# run_pipeline runs design.py with cwd=/opt/IgGM, so downloads land in
# /opt/IgGM/checkpoints == this mount and persist after the first prod run.
checkpoints = modal.Volume.from_name("iggm-checkpoints", create_if_missing=True)
raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _stash_raw(job_id: str) -> dict[str, str]:
    """Park the pipeline's raw work-tree archive on the raw Volume.

    Returns the top-level keys the caller merges into its return dict, or ``{}``
    if there was nothing to park. Best-effort: never raises — a run that died
    before writing an archive is exactly when the rest of the result matters.

    A Volume rather than an upload or an inline return, all three checked:
    ``gpu/modal_client.py`` rejects a non-dict return and flows the dict into the
    ``tool_jobs.result`` JSONB column (a big inline b64 already broke that once,
    see ``shared/jobs.py``); ``webhooks/modal.py`` nulls a non-dict result; and
    Supabase Storage caps objects at 20 MB with no gzip/tar in its MIME
    allowlist. A deterministic name means nothing new travels through the DB.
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
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

app = modal.App("ranomics-iggm-prod")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={"/opt/IgGM/checkpoints": checkpoints, _RAW_MOUNT: raw},
)
def run_tool(payload: Any) -> dict:
    """Run one IgGM design/prediction session. stdout/stderr live-stream to
    Modal's function logs (``modal app logs ranomics-iggm-prod``)."""
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = ["python3", "-u", _RUN_PIPELINE_REMOTE]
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
        raw_info = _stash_raw(job_id)
        try:
            checkpoints.commit()
        except Exception as exc:
            print(f"[run_tool] checkpoints.commit() raised: {exc}", flush=True)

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
