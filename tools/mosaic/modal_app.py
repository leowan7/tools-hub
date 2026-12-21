"""Modal app for Mosaic differentiable binder design (``ranomics-mosaic-internal``).

100% MIT stack (code and weights):
- ``escalante-bio/mosaic`` (MIT)
- Boltz-2 structure predictor via ``jfold`` (MIT code + MIT weights, reusing
  the existing ``boltz2-weights`` Modal Volume at ``/root/.boltz``)
- SolubleMPNN (``soluble_v_48_020``, MIT code + MIT weights, bundled in-tree
  with ``escalante-bio/mosaic``)
- Zero PyRosetta, zero non-commercial weights.

Initial staging uses ``ranomics-mosaic-internal``. Promote the app name to
``ranomics-mosaic-prod`` and add ``mosaic`` to
``.github/workflows/deploy-modal.yml`` only after explicit review and staging
verification.

Direct invocation (staging):
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal run tools/mosaic/modal_app.py::check
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal run tools/mosaic/modal_app.py::run_tool --payload '{...}'

Deploy (requires explicit approval):
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 modal deploy tools/mosaic/modal_app.py

Self-contained rationale: Modal deploys only the single file passed to
``modal deploy`` plus modules it can auto-detect, so ``modal_app.py`` never
imports ``tools.*`` or ``shared.*`` and mounts ``run_pipeline.py`` via
``add_local_file``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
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
_PYTHON = "python3"

# Existing Boltz-2 weights Volume (see tools/boltz2/modal_app.py). Mounted at
# /root/.boltz so Boltz2(cache_path=Path("/root/.boltz/boltz2_conf.ckpt"))
# reuses the existing boltz2_conf.ckpt without duplicating ~7.4 GiB of weights.
# MOSAIC_CACHE_DIR points inside /root/.boltz/mosaic_cache so the one-time
# jfold safetensors conversion of boltz2_conf.ckpt persists across cold starts.
_WEIGHTS_VOLUME = "boltz2-weights"
_WEIGHTS_MOUNT = "/root/.boltz"
_BOLTZ2_CKPT_PATH = "/root/.boltz/boltz2_conf.ckpt"
_MOSAIC_CACHE_DIR = "/root/.boltz/mosaic_cache"

# Dedicated raw archive Volume — never share the weights cache Volume for run
# outputs so raw artifacts can be inspected or reaped independently.
_RAW_VOLUME = "ranomics-mosaic-raw"
_RAW_MOUNT = "/raw"
_RAW_ARCHIVE = "/tmp/raw_archive.tgz"


def _sanitize_job_id(job_id: str) -> str:
    """Keep job_id path-safe so it can never escape the /raw mount."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(job_id or "")).strip("._") or "unknown"


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for ``run_pipeline.py``."""
    return {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": payload.get("job_spec", {}),
                "input_presigned_url": payload.get("input_presigned_url", ""),
                "counter_target_presigned_url": payload.get(
                    "counter_target_presigned_url", ""
                ),
                "upload_urls_endpoint": payload.get("upload_urls_endpoint", ""),
                "job_token": payload.get("job_token", ""),
                "tier": payload.get("tier", ""),
            }
        ),
        "WEBHOOK_URL": str(payload.get("webhook_url", "")),
        "JOB_ID": str(payload.get("job_id", "")),
        "JOB_TOKEN": str(payload.get("job_token", "")),
        "JOB_TIER": str(payload.get("job_tier", payload.get("tier", "standalone"))),
        "BOLTZ2_CKPT_PATH": _BOLTZ2_CKPT_PATH,
        "MOSAIC_CACHE_DIR": _MOSAIC_CACHE_DIR,
    }


def _merged_environment(payload: dict) -> dict[str, str]:
    """Merge run-specific env vars into the container's existing environment."""
    merged = dict(os.environ)
    merged.update(_build_run_env(payload))
    return merged


def _start_beat(env: dict) -> None:
    """POST a ``starting`` heartbeat to the hub if WEBHOOK_URL and JOB_ID are set."""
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
            urllib.parse.urlparse(url)._replace(path="/webhooks/heartbeat")
        )
        req = urllib.request.Request(
            beat_url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as exc:  # noqa: BLE001
        print(f"[start_beat] heartbeat failed: {exc}", flush=True)


weights = modal.Volume.from_name(_WEIGHTS_VOLUME, create_if_missing=True)
raw = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _stash_raw(job_id: str) -> dict[str, str]:
    """Park the pipeline's raw work-tree archive on ``ranomics-mosaic-raw``.

    Best-effort: never raises. Always returns ``raw_tgz_volume`` and
    ``raw_tgz_volume_path`` when the archive exists on disk.
    """
    try:
        if not os.path.isfile(_RAW_ARCHIVE):
            print(
                f"[raw] no archive at {_RAW_ARCHIVE} (pipeline died before tarring?)",
                flush=True,
            )
            return {}
        safe = _sanitize_job_id(job_id)
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        dest = os.path.join(_RAW_MOUNT, f"{safe}.tgz")
        size = os.path.getsize(_RAW_ARCHIVE)
        shutil.move(_RAW_ARCHIVE, dest)
        try:
            raw.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"[raw] raw.commit() raised: {exc}", flush=True)
        print(
            f"[raw] parked {size / 1e6:.1f} MB at {dest} (volume {_RAW_VOLUME})",
            flush=True,
        )
        return {"raw_tgz_volume": _RAW_VOLUME, "raw_tgz_volume_path": dest}
    except Exception as exc:  # noqa: BLE001
        print(f"[raw] stash failed (non-fatal): {type(exc).__name__}: {exc}", flush=True)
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

    Does NOT run any design optimization. Verifies:
    1. JAX sees a CUDA GPU and executes a small matmul on it.
    2. ``/root/.boltz/boltz2_conf.ckpt`` exists and is readable on the shared
       ``boltz2-weights`` Volume.
    3. SolubleMPNN (``soluble_v_48_020``) loads cleanly from ``mosaic``.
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
            report["jax_matmul_check"] = y
    except Exception as exc:  # noqa: BLE001
        errors.append(f"jax_gpu: {type(exc).__name__}: {exc}")

    ckpt = pathlib.Path(_BOLTZ2_CKPT_PATH)
    if ckpt.is_file():
        try:
            with ckpt.open("rb") as fh:
                magic = fh.read(4)
            report["boltz2_ckpt_exists"] = True
            report["boltz2_ckpt_bytes"] = ckpt.stat().st_size
            report["boltz2_ckpt_readable"] = len(magic) == 4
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
    report["jfold_cache_populated"] = (jfold_cache / "boltz2").is_dir()

    try:
        from mosaic.proteinmpnn.mpnn import load_mpnn_sol

        _mpnn = load_mpnn_sol()
        report["soluble_mpnn_loaded"] = _mpnn is not None
    except Exception as exc:  # noqa: BLE001
        report["soluble_mpnn_loaded"] = False
        errors.append(f"soluble_mpnn: {type(exc).__name__}: {exc}")

    if errors:
        report["status"] = "FAILED"
        report["errors"] = errors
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
    ``payload`` is annotated ``Any`` so ``modal run --payload`` works cleanly.
    """
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = [_PYTHON, "-u", _RUN_PIPELINE_REMOTE]

    print(f"[run_tool] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[run_tool] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"WEBHOOK={env.get('WEBHOOK_URL')}",
        flush=True,
    )

    try:
        os.remove("/tmp/smoke_results.json")
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"[run_tool] could not remove stale smoke_results.json: {exc}", flush=True)
    try:
        os.remove(_RAW_ARCHIVE)
    except OSError:
        pass

    raw_info: dict[str, str] = {}
    try:
        result = subprocess.run(
            cmd,
            env=env,
            stdout=sys.stdout,
            stderr=sys.stderr,
            timeout=max(60, _MAX_SESSION_S - 30),
        )
    finally:
        raw_info = _stash_raw(str(payload.get("job_id", "")))
        try:
            weights.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"[run_tool] weights.commit() raised: {exc}", flush=True)

    print(f"[run_tool] subprocess exited: {result.returncode}", flush=True)

    smoke_result: dict | None = None
    try:
        with open("/tmp/smoke_results.json") as fh:
            smoke_result = json.load(fh)
        print(
            f"[run_tool] loaded smoke_results.json: status={smoke_result.get('status')} "
            f"completed={smoke_result.get('designs_completed')}/"
            f"{smoke_result.get('designs_total')}",
            flush=True,
        )
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[run_tool] failed to read smoke_results.json: {exc}", flush=True)

    return {
        "exit_code": result.returncode,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": payload.get("job_id", ""),
        "smoke_result": smoke_result,
        **raw_info,
    }
