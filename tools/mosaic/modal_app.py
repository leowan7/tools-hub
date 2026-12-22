"""Modal app for Mosaic differentiable binder design (``ranomics-mosaic-internal``).

100% MIT model code and weights (with commercially permissive runtime deps):
- ``escalante-bio/mosaic`` (MIT)
- Boltz-2 structure predictor via ``jfold`` (MIT code + MIT weights, reusing
  the existing ``boltz2-weights`` Modal Volume at ``/root/.boltz`` via offline
  conversion ``hub=False``)
- SolubleMPNN (``soluble_v_48_020``, MIT code + MIT weights, bundled in-tree
  with ``escalante-bio/mosaic``)
- Zero PyRosetta, zero non-commercial weights.

Initial staging uses ``ranomics-mosaic-internal``. Promote the app name to
``ranomics-mosaic-prod`` and add ``mosaic`` to
``.github/workflows/deploy-modal.yml`` only after explicit review and staging
verification.

Direct invocation (staging):
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal run tools/mosaic/modal_app.py::check
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal run tools/mosaic/modal_app.py --payload '{...}'
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal run tools/mosaic/modal_app.py --payload-file job.json

Deploy (requires explicit approval):
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal deploy tools/mosaic/modal_app.py

Self-contained rationale: Modal deploys only the single file passed to
``modal deploy`` plus modules it can auto-detect, so ``modal_app.py`` never
imports ``tools.*`` or ``shared.*`` and mounts ``run_pipeline.py`` via
``add_local_file``.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from typing import Any

import modal

_TOOL = "mosaic"
_DOCKERFILE = f"tools/{_TOOL}/Dockerfile.modal"
_PIPELINE_DIR = "/opt/mosaic-pipeline"
_RUN_PIPELINE_LOCAL = f"tools/{_TOOL}/run_pipeline.py"
_RUN_PIPELINE_REMOTE = f"{_PIPELINE_DIR}/run_pipeline.py"

# A100-80GB: differentiable backpropagation through Boltz-2 trunk + diffusion /
# confidence head, including dual-target contrastive negative design where both
# target and paralog features are evaluated in the same JAX loss step.
_GPU = "A100-80GB"
_MEMORY_MB = 65536
_MAX_SESSION_S = 3600
# Reserve 120 s under the hard Modal timeout for SIGTERM grace, fallback
# tarring, cross-FS staging to /raw, and Volume commit.
_SUBPROCESS_TIMEOUT_S = max(60, _MAX_SESSION_S - 120)
_SIGTERM_GRACE_S = 45
_PYTHON = "python3"

# Existing Boltz-2 weights Volume (see tools/boltz2/modal_app.py). Mounted at
# /root/.boltz so jfold converts /root/.boltz/boltz2_conf.ckpt offline (hub=False)
# without duplicating ~7.4 GiB of weights. MOSAIC_CACHE_DIR points inside
# /root/.boltz/mosaic_cache so the one-time jfold safetensors conversion persists
# across cold starts. ``create_if_missing`` is deliberately omitted: an empty
# Volume cannot supply boltz2_conf.ckpt and should fail loudly rather than
# silently booting against an empty mount.
_WEIGHTS_VOLUME = "boltz2-weights"
_WEIGHTS_MOUNT = "/root/.boltz"
_BOLTZ2_CKPT_PATH = "/root/.boltz/boltz2_conf.ckpt"
_BOLTZ2_CKPT_MIN_BYTES = 100_000_000
_MOSAIC_CACHE_DIR = "/root/.boltz/mosaic_cache"

# Dedicated raw archive Volume — never share the weights cache Volume for run
# outputs so raw artifacts can be inspected or reaped independently.
_RAW_VOLUME = "ranomics-mosaic-raw"
_RAW_MOUNT = "/raw"
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"


def _sanitize_job_id(job_id: str) -> str:
    """Keep job_id path-safe and bounded so it can never escape /raw or hit ENAMETOOLONG."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "")).strip("_-")
    return cleaned[:120].strip("_-") or "unknown"


def _normalize_payload(payload: Any) -> dict[str, Any]:
    """Accept a dict or JSON-object string payload and return a dict."""
    if isinstance(payload, str):
        parsed = json.loads(payload)
    else:
        parsed = payload
    if not isinstance(parsed, dict):
        raise TypeError(
            f"payload must be a dict or JSON object string, got {type(parsed).__name__}"
        )
    return parsed


_ENVELOPE_KEYS = frozenset(
    {
        "job_spec",
        "input_presigned_url",
        "counter_target_presigned_url",
        "upload_urls_endpoint",
        "webhook_url",
        "job_id",
        "job_token",
        "job_tier",
        "tier",
    }
)


def _build_run_env(payload: dict, work_dir: str = "") -> dict[str, str]:
    """Translate a Modal payload into env vars for ``run_pipeline.py``.

    Supports both hub-style payloads (nested ``job_spec``) and flat staging
    payloads (where design fields live at top level). Normalizes ``None``
    values so JSON ``null`` never becomes the literal string ``"None"``.
    """
    raw_spec = payload.get("job_spec")
    if isinstance(raw_spec, dict):
        job_spec = raw_spec
    elif raw_spec is None:
        job_spec = {k: v for k, v in payload.items() if k not in _ENVELOPE_KEYS}
    else:
        job_spec = raw_spec

    job_tier = payload.get("job_tier") or payload.get("tier") or "standalone"
    env = {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": job_spec,
                "input_presigned_url": payload.get("input_presigned_url") or "",
                "counter_target_presigned_url": (
                    payload.get("counter_target_presigned_url") or ""
                ),
                "upload_urls_endpoint": payload.get("upload_urls_endpoint") or "",
                "job_token": payload.get("job_token") or "",
                "tier": payload.get("tier") or "",
            }
        ),
        "WEBHOOK_URL": str(payload.get("webhook_url") or ""),
        "JOB_ID": str(payload.get("job_id") or ""),
        "JOB_TOKEN": str(payload.get("job_token") or ""),
        "JOB_TIER": str(job_tier),
        "BOLTZ2_CKPT_PATH": _BOLTZ2_CKPT_PATH,
        "MOSAIC_CACHE_DIR": _MOSAIC_CACHE_DIR,
    }
    if work_dir:
        env["MOSAIC_WORK_DIR"] = work_dir
    return env


def _merged_environment(payload: dict, work_dir: str = "") -> dict[str, str]:
    """Merge run-specific env vars into the container's existing environment."""
    merged = dict(os.environ)
    merged.update(_build_run_env(payload, work_dir=work_dir))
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


def _terminate_process_group(
    proc: subprocess.Popen, grace_s: float = _SIGTERM_GRACE_S,
) -> None:
    _kill_process_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(grace_s))
    try:
        proc.wait(timeout=max(0.05, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        pass
    while _process_group_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is None or _process_group_alive(proc.pid):
        print("[run_tool] SIGTERM grace expired; sending SIGKILL", flush=True)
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
    grace_s: float = _SIGTERM_GRACE_S,
) -> tuple[int, bool]:
    remaining = float(timeout)
    if started_at is not None:
        remaining = max(1.0, remaining - max(0.0, time.monotonic() - started_at))
    try:
        return proc.wait(timeout=remaining), False
    except subprocess.TimeoutExpired:
        print(
            f"[run_tool] subprocess exceeded {remaining:.1f}s; "
            f"sending SIGTERM ({grace_s}s grace for raw archive)",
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


weights = modal.Volume.from_name(_WEIGHTS_VOLUME)
raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _fallback_tar_work_dir(work_dir: str) -> None:
    """Atomically archive ``work_dir`` if the subprocess was hard-killed before tarring."""
    if not work_dir or os.path.isfile(_RAW_ARCHIVE) or not os.path.isdir(work_dir):
        return
    tmp_archive = f"{_RAW_ARCHIVE}.{os.getpid()}.fallback.tmp"
    try:
        if not any(os.scandir(work_dir)):
            return
        with tarfile.open(tmp_archive, "w:gz") as tf:
            tf.add(work_dir, arcname=os.path.basename(work_dir.rstrip(os.sep)) or "work")
        os.replace(tmp_archive, _RAW_ARCHIVE)
        tmp_archive = ""
        print(
            f"[raw] fallback-archived {work_dir} -> {_RAW_ARCHIVE} "
            f"({os.path.getsize(_RAW_ARCHIVE) / 1e6:.2f} MB)",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[raw] fallback tar failed (non-fatal): {exc}", flush=True)
        if tmp_archive:
            try:
                if os.path.exists(tmp_archive):
                    os.remove(tmp_archive)
            except OSError:
                pass


def _stash_raw(job_id: str) -> dict[str, str]:
    """Atomically park the pipeline's raw archive on ``ranomics-mosaic-raw``.

    Copies into a hidden temp file on ``_RAW_MOUNT`` then ``os.replace``s into
    place so an interrupted cross-filesystem copy never leaves a truncated
    ``.tgz`` on the Volume. Appends a UTC timestamp when ``job_id`` is missing
    or when a file already exists at the target path so retries/staging runs
    never overwrite prior raw archives. Best-effort: never raises.
    """
    tmp_dest: str | None = None
    try:
        if not os.path.isfile(_RAW_ARCHIVE):
            print(
                f"[raw] no archive at {_RAW_ARCHIVE} (pipeline died before tarring?)",
                flush=True,
            )
            return {}
        safe = _sanitize_job_id(job_id)
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        mount_real = os.path.realpath(_RAW_MOUNT)
        dest = os.path.join(_RAW_MOUNT, f"{safe}.tgz")
        if safe == "unknown" or os.path.exists(dest):
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            dest = os.path.join(_RAW_MOUNT, f"{safe}_{stamp}_{uuid.uuid4().hex[:8]}.tgz")
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {safe!r}")
        tmp_dest = os.path.join(
            _RAW_MOUNT, f".{os.path.basename(dest)}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
        )
        if os.path.commonpath([mount_real, os.path.realpath(tmp_dest)]) != mount_real:
            raise ValueError(f"temp archive path escapes {_RAW_MOUNT}: {safe!r}")
        size = os.path.getsize(_RAW_ARCHIVE)
        shutil.copy2(_RAW_ARCHIVE, tmp_dest)
        os.replace(tmp_dest, dest)
        tmp_dest = None
        try:
            os.remove(_RAW_ARCHIVE)
        except OSError:
            pass
        try:
            raw.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"[raw] raw.commit() raised: {exc}", flush=True)
        print(
            f"[raw] parked {size / 1e6:.2f} MB at {dest} (volume {_RAW_VOLUME})",
            flush=True,
        )
        return {"raw_tgz_volume": _RAW_VOLUME, "raw_tgz_volume_path": dest}
    except Exception as exc:  # noqa: BLE001
        print(f"[raw] stash failed (non-fatal): {type(exc).__name__}: {exc}", flush=True)
        if tmp_dest is not None:
            try:
                if os.path.exists(tmp_dest):
                    os.remove(tmp_dest)
            except OSError:
                pass
        return {}


image = (
    modal.Image.from_dockerfile(_DOCKERFILE, add_python=None)
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

app = modal.App("ranomics-mosaic-internal")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=300,
    volumes={_WEIGHTS_MOUNT: weights},
    memory=32768,
)
def check() -> dict:
    """Lightweight GPU + JAX CUDA + Boltz-2 weights + SolubleMPNN readiness check.

    Does NOT run any design optimization and does NOT commit the weights Volume.
    Verifies:
    1. JAX sees a CUDA GPU and a 64x64 matmul produces exact finite ``262144.0``.
    2. ``/root/.boltz/boltz2_conf.ckpt`` exists, is a readable ZIP archive
       (``PK`` magic), and meets the minimum size floor on ``boltz2-weights``.
    3. ``MOSAIC_CACHE_DIR`` is writable (probe file unlinked immediately).
    4. ``Boltz2``, ``jfold``, ``gemmi``, ``boltz.main``, and SolubleMPNN
       (``soluble_v_48_020``) import and load cleanly.
    """
    import pathlib

    os.environ["MOSAIC_CACHE_DIR"] = _MOSAIC_CACHE_DIR

    report: dict[str, Any] = {
        "status": "OK",
        "tool": _TOOL,
        "gpu_requested": _GPU,
        "weights_volume": _WEIGHTS_VOLUME,
        "boltz2_ckpt_path": _BOLTZ2_CKPT_PATH,
    }
    errors: list[str] = []

    try:
        import jax
        import jax.numpy as jnp

        devices = jax.devices("gpu")
        if not devices:
            errors.append("jax.devices('gpu') returned empty list")
        else:
            x = jnp.ones((64, 64), dtype=jnp.float32)
            y = float((x @ x).sum().block_until_ready())
            report["jax_version"] = jax.__version__
            report["jax_gpu_devices"] = [
                {
                    "id": d.id,
                    "platform": d.platform,
                    "device_kind": getattr(d, "device_kind", str(d)),
                }
                for d in devices
            ]
            if not math.isfinite(y) or abs(y - 262144.0) > 1e-2:
                errors.append(
                    f"jax_matmul_check expected 262144.0, got {y!r}"
                )
            else:
                report["jax_matmul_check"] = y
    except Exception as exc:  # noqa: BLE001
        errors.append(f"jax_gpu: {type(exc).__name__}: {exc}")

    ckpt = pathlib.Path(_BOLTZ2_CKPT_PATH)
    if ckpt.is_file():
        try:
            size = ckpt.stat().st_size
            with ckpt.open("rb") as fh:
                magic = fh.read(4)
            readable = len(magic) == 4 and magic[:2] == b"PK" and size >= _BOLTZ2_CKPT_MIN_BYTES
            report["boltz2_ckpt_exists"] = True
            report["boltz2_ckpt_bytes"] = size
            report["boltz2_ckpt_readable"] = readable
            if not readable:
                errors.append(
                    f"boltz2_conf.ckpt failed sanity check: size={size} "
                    f"(min {_BOLTZ2_CKPT_MIN_BYTES}), magic={magic!r}"
                )
        except OSError as exc:
            report["boltz2_ckpt_exists"] = True
            report["boltz2_ckpt_readable"] = False
            errors.append(f"boltz2_ckpt_read: {exc}")
    else:
        report["boltz2_ckpt_exists"] = False
        report["boltz2_ckpt_readable"] = False
        errors.append(
            f"boltz2_conf.ckpt not found at {_BOLTZ2_CKPT_PATH} "
            f"(volume {_WEIGHTS_VOLUME})"
        )

    jfold_cache = pathlib.Path(_MOSAIC_CACHE_DIR) / "jfold"
    report["jfold_cache_dir"] = str(jfold_cache)
    # Match jfold/pretrained/__init__.py:141-142 exact cache sentinel file.
    report["jfold_cache_populated"] = (
        jfold_cache / "boltz2" / "jfold" / "model.json"
    ).is_file()

    # Probe cache directory writability cleanly without committing the Volume.
    try:
        os.makedirs(_MOSAIC_CACHE_DIR, exist_ok=True)
        probe = pathlib.Path(_MOSAIC_CACHE_DIR) / f".check_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        report["mosaic_cache_writable"] = True
    except OSError as exc:
        report["mosaic_cache_writable"] = False
        errors.append(f"mosaic_cache_writable: {exc}")

    try:
        import boltz.main  # noqa: F401
        import gemmi  # noqa: F401
        import jfold  # noqa: F401
        from mosaic.models.boltz2 import Boltz2  # noqa: F401
        from mosaic.proteinmpnn.mpnn import load_mpnn_sol

        _mpnn = load_mpnn_sol()
        loaded = _mpnn is not None
        report["soluble_mpnn_loaded"] = loaded
        report["boltz2_converter_imports_ok"] = True
        if not loaded:
            errors.append("soluble_mpnn: load_mpnn_sol() returned None")
    except Exception as exc:  # noqa: BLE001
        report["soluble_mpnn_loaded"] = False
        report["boltz2_converter_imports_ok"] = False
        errors.append(f"imports_or_mpnn: {type(exc).__name__}: {exc}")

    if errors:
        report["status"] = "FAILED"
        report["errors"] = errors
    print(json.dumps(report, indent=2), flush=True)
    return report


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    volumes={_WEIGHTS_MOUNT: weights, _RAW_MOUNT: raw},
    memory=_MEMORY_MB,
)
def run_tool(payload: Any) -> dict:
    """Run one Mosaic binder-design session.

    Subprocess stdout/stderr live-stream to Modal's function logs.
    ``payload`` accepts either a dict (hub dispatch) or a JSON string.
    """
    t0 = time.monotonic()
    payload_dict = _normalize_payload(payload)
    work_dir = tempfile.mkdtemp(prefix="mosaic_")
    env = _merged_environment(payload_dict, work_dir=work_dir)
    _start_beat(env)
    cmd = [_PYTHON, "-u", _RUN_PIPELINE_REMOTE]

    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))} WORK_DIR={work_dir}",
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

    raw_info: dict[str, str] = {}
    returncode = -1
    timed_out = False
    job_id = str(payload_dict.get("job_id") or "")
    try:
        popen_kwargs: dict[str, Any] = (
            {"start_new_session": True} if hasattr(os, "setsid") else {}
        )
        proc = subprocess.Popen(
            cmd, env=env, stdout=sys.stdout, stderr=sys.stderr, **popen_kwargs,
        )
        returncode, timed_out = _wait_with_timeout(
            proc, timeout=_SUBPROCESS_TIMEOUT_S, started_at=t0, grace_s=_SIGTERM_GRACE_S,
        )
    finally:
        # If the pipeline died via OOM/SIGKILL before _ship_raw() ran, tar
        # work_dir directly so partial raw outputs are still preserved.
        _fallback_tar_work_dir(work_dir)
        raw_info = _stash_raw(job_id)
        # Always remove per-run work_dir so warm containers never leak /tmp.
        shutil.rmtree(work_dir, ignore_errors=True)
        try:
            weights.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"[run_tool] weights.commit() raised: {exc}", flush=True)

    elapsed_s = int(time.monotonic() - t0)
    print(
        f"[run_tool] subprocess exited: {returncode} (timed_out={timed_out})",
        flush=True,
    )

    if timed_out:
        smoke_result: dict | None = {
            "status": "FAILED",
            "runtime_seconds": elapsed_s,
            "provider_job_id": job_id,
            "error": {
                "bucket": "modal_timeout",
                "check": "subprocess_timeout",
                "detail": f"run_pipeline timed out after {_SUBPROCESS_TIMEOUT_S}s",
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
        "exit_code": returncode,
        "timed_out": timed_out,
        "runtime_seconds": elapsed_s,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": job_id,
        "smoke_result": smoke_result,
        **raw_info,
    }


@app.local_entrypoint()
def cli(payload: str = "", payload_file: str = "") -> None:
    """Staging CLI entrypoint (compatible with Modal >= 1.4 strict typing).

    Usage:
        modal run tools/mosaic/modal_app.py --payload '{"job_id": "...", ...}'
        modal run tools/mosaic/modal_app.py --payload-file job.json
    """
    if payload_file:
        with open(payload_file, encoding="utf-8") as fh:
            data = _normalize_payload(json.load(fh))
    elif payload:
        data = _normalize_payload(payload)
    else:
        raise ValueError("Pass either --payload '<json>' or --payload-file <path>")
    out = run_tool.remote(data)
    print(json.dumps(out, indent=2, default=str))
