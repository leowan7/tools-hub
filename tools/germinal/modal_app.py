"""Modal app for Germinal epitope-targeted antibody design (``ranomics-germinal-prod``).

Deploy:
    modal deploy tools/germinal/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves this
function via ``modal.Function.from_name("ranomics-germinal-prod", "run_tool")``
and calls ``.spawn(payload)``. The function writes the payload to env vars and
runs ``run_pipeline.py`` as a subprocess (the self-contained atomic pattern of
tools/iggm, tools/boltz2 and tools/rfd4), which builds the Hydra overrides,
runs ``run_germinal.py``, uploads each accepted design via a presigned PUT as it
lands, emits heartbeats, and writes ``/tmp/smoke_results.json``. The wrapper
returns that file inline via ``smoke_result``.

NO WEIGHTS VOLUME, unlike tools/rfd4 and tools/proteina. Everything this image
loads is baked: the AF2-multimer parameters and chai's checkpoints are both
warmed into the image at build time. The parameters are ~5.3 GB, the size
upstream's own documentation gives for alphafold_params_2022-12-06.tar.
Nobody has measured the tar this
Dockerfile pulls; a BindCraft-2 AlphaFold-2 fetch on this account read 5.59 GB on
its Volume on 2026-12-16, which is a different fetch and is recorded in no file
in this repo, so it is a reason to expect ~5.3 GB rather than less, not a figure
for this image. A Volume would buy nothing -- there
is no second consumer and nothing to evict -- and it is one more thing a deploy
can be wrong about.

THIS IMAGE IS A LICENCE FORK of upstream germinal, not upstream. PyRosetta and
IgLM are patched out and the interface scoring is redirected at FreeBindCraft
pinned to its last MIT commit. tools/germinal/Dockerfile.modal carries the
evidence and the build-time assertions; section 3 and 3A of
docs/scoping/GERMINAL-SCOPE-2026-12-16.md carry the reasoning.

GPU: A100-80GB. NOT measured here -- no Germinal run has executed on this
account as of 2026-12-16, and it is NOT upstream's stated requirement either:
upstream's README asks for 40 GB minimum and 60 GB+ for larger runs, and names
an H100 80GB only in what it was tested on. 80 GB is this repo's choice, for
AF2-multimer at VHH+target length plus a cofold in the same process, with no
OOM guard rail anywhere in upstream's code to fall back on. That the figure is
ours and not a measurement is recorded as ``cap_basis="untested"`` in
``shared/pdb_preflight_rules.py``; the validation ladder in the scope
document's section 5 is what turns it into a measurement.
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

_TOOL = "germinal"
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
# One remote directory for the wrapper, so CPython's "script's own directory
# first" rule puts anything beside it on the subprocess's import path. The
# wrapper cannot import ``shared/``: Modal deploys the single file passed to
# ``modal deploy`` plus auto-detected modules, and tools-hub's own packages are
# not in the image.
_PIPELINE_DIR = "/opt/germinal-pipeline"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = f"{_PIPELINE_DIR}/run_pipeline.py"
# The hosted Hydra configs: the filter sets this fork can actually evaluate, and
# the run config that pins chai / no antibody LM / no multi_relax. A Modal layer
# rather than a Dockerfile COPY so a threshold change does not rebuild the image.
_CONFIGS_REMOTE = "/opt/germinal_configs"
# Listed one by one rather than added as a directory. ``add_local_dir`` is
# refused outright by tests/test_deploy_paths_exclusions.py::
# test_modal_app_stays_self_contained, because a directory add CAN pull local
# Python source -- including the tools/**/__init__.py that deploy-modal.yml's
# path exclusion assumes never enters an image. Naming each file is the remedy
# that test prescribes, and there are only four.
# Plain module-level string constants, not a tuple of pairs: the scan above
# resolves each add_local_file argument back to a module constant and reports
# "None" for anything it cannot read statically, which a tuple subscript is.
_CFG_RUN_LOCAL = f"tools/{_TOOL}/germinal_configs/run/vhh_hosted.yaml"
_CFG_RUN_REMOTE = f"{_CONFIGS_REMOTE}/run/vhh_hosted.yaml"
_CFG_INITIAL_LOCAL = f"tools/{_TOOL}/germinal_configs/filter/initial/vhh_hosted.yaml"
_CFG_INITIAL_REMOTE = f"{_CONFIGS_REMOTE}/filter/initial/vhh_hosted.yaml"
_CFG_FINAL_LOCAL = f"tools/{_TOOL}/germinal_configs/filter/final/vhh_hosted.yaml"
_CFG_FINAL_REMOTE = f"{_CONFIGS_REMOTE}/filter/final/vhh_hosted.yaml"
# The hub's own PDB cleanup, mounted BESIDE run_pipeline.py so the wrapper can
# import it. The wrapper calls normalize_for_germinal to crop, clean and
# renumber the upload 1..N and to get the author-number -> position map it
# rewrites the customer's hotspots through. The same function, over the same
# bytes, is what shared/pdb_preflight.py shows the customer before they pay, so
# the two cannot be allowed to be two copies -- which is why this is a mount of
# the live file and not a vendored duplicate under tools/germinal/.
# It is the ONE local file this app mounts from outside tools/germinal/, so
# .github/workflows/deploy-modal.yml lists it as a trigger path; without that a
# change to it would alter this image and redeploy nothing.
_NORMALIZE_LOCAL = "shared/pipeline_normalize.py"
_NORMALIZE_REMOTE = f"{_PIPELINE_DIR}/pipeline_normalize.py"
# MUST equal shared/wallet_estimates.py::TOOL_SPECS["germinal"].gpu_class, or the
# hub quotes one GPU class and bills another. tests/test_gpu_class_drift.py is
# what holds the two together.
_GPU = "A100-80GB"
# Raw run archives get their OWN Volume, never a weights Volume, for the reason
# tools/iggm/modal_app.py::_stash_raw records.
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
_RAW_MOUNT = "/raw"
# Must match RAW_ARCHIVE_PATH in run_pipeline.py — the subprocess cannot mount a
# Volume, so it tars to this fixed path and the wrapper moves it onto /raw.
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"
# 6 hours. DERIVED, and the derivation is the point:
#
#   tools/germinal/__init__.py::_MAX_TRAJECTORIES caps a run at 40 trajectories,
#   and upstream reports ~480 s per trajectory, so a full run is ~5.3 h. The
#   ceiling in shared/pdb_preflight_rules.py (21480 s) is this same budget seen
#   from the other end: it is this number minus the 120 s the subprocess timeout
#   below reserves, so the pipeline is always killed by its own timeout with
#   time left to write a result, never by Modal. tests/test_germinal_adapter.py
#   asserts the cap still fits inside it.
#
# NOT Modal's 24 h maximum, deliberately. Germinal does not checkpoint: a run
# killed at the ceiling loses every trajectory still in flight, and a 24 h
# A100-80GB session is far more marked-up compute than any single job on this
# hub has ever been allowed to reach. Designs already accepted are safe either
# way -- run_pipeline.py streams each one as it lands.
_MAX_SESSION_S = 21600


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for run_pipeline.py (the same
    env-var contract as tools/iggm and tools/rfd4, including
    upload_urls_endpoint for per-design streaming)."""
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
        "JOB_TIER": str(payload.get("job_tier") or payload.get("tier") or "vhh"),
        # Read by the shim when it needs FreeBindCraft's scoring module; the
        # default inside the shim is the same path, so this is belt and braces
        # for a container whose layout ever changes.
        "FREEBINDCRAFT_ROOT": "/opt/freebindcraft",
        "GERMINAL_CONFIGS_DIR": _CONFIGS_REMOTE,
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


raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _stash_raw(job_id: str) -> dict[str, str]:
    """Park the pipeline's raw work-tree archive on the raw Volume.

    Returns the top-level keys the caller merges into its return dict, or ``{}``
    if there was nothing to park. Best-effort: never raises — a run that died
    before writing an archive is exactly when the rest of the result matters.

    Germinal's work tree is the only place the REJECTED trajectories survive,
    and "why did I get no designs" is the question a zero-accept run provokes.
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
            print(f"[raw] raw.commit() raised: {exc}", flush=True)
        print(f"[raw] parked {size / 1e6:.1f} MB at {dest} (volume {_RAW_VOLUME})", flush=True)
        return {"raw_tgz_volume": _RAW_VOLUME, "raw_tgz_volume_path": dest}
    except Exception as exc:
        print(f"[raw] stash failed (non-fatal): {type(exc).__name__}: {exc}", flush=True)
        return {}


image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
    .add_local_file(_NORMALIZE_LOCAL, _NORMALIZE_REMOTE, copy=True)
    .add_local_file(_CFG_RUN_LOCAL, _CFG_RUN_REMOTE, copy=True)
    .add_local_file(_CFG_INITIAL_LOCAL, _CFG_INITIAL_REMOTE, copy=True)
    .add_local_file(_CFG_FINAL_LOCAL, _CFG_FINAL_REMOTE, copy=True)
)

app = modal.App("ranomics-germinal-prod")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={_RAW_MOUNT: raw},
    memory=65536,
)
def run_tool(payload: Any) -> dict:
    """Run one Germinal design session. stdout/stderr live-stream to Modal's
    function logs (``modal app logs ranomics-germinal-prod``)."""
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
