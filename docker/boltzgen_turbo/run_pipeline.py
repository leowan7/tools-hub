"""Standalone pipeline script for BoltzGen on RunPod GPU Pods (and Modal).

Reads job configuration from the JOB_PAYLOAD environment variable,
runs BoltzGen protein binder design, uploads results via presigned URLs,
POSTs results to the Kendrew webhook, then exits.

Environment variables:
    JOB_PAYLOAD     JSON string with job_spec, upload endpoint, and webhook config
    WEBHOOK_URL     URL to POST results to (Kendrew backend)
    JOB_ID          Kendrew job UUID (for webhook identification)
    JOB_TOKEN       Job-specific auth token for requesting upload URLs on-demand
    RUNPOD_POD_ID   RunPod pod ID (so backend can terminate after completion)

Pipeline stages:
  1. Download target structure from presigned URL
  2. Convert to CIF and re-index residues (BoltzGen requires CIF with chains at index 1)
  3. Write BoltzGen YAML design spec to disk
  4. Run `boltzgen run spec.yaml` via subprocess
  5. Parse output metrics CSV for ranked candidates
  6. Upload passing CIFs + metrics CSV
  7. POST results to webhook

Smoke/mini_pilot path (see docs/SMOKE-TEST-SPEC.md):
  When JOB_PAYLOAD contains tier="smoke" or "mini_pilot", we bypass the
  webhook/upload path entirely. The baked /opt/smoke_target.pdb fixture is
  used as the target and results are written to /tmp/smoke_results.json.
"""

import base64
import csv
import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import urlparse, urlunparse

# pipeline_normalize.py is mounted alongside this script at /opt by
# infrastructure/modal/boltzgen_app.py. Adding /opt to sys.path makes the
# bare module name importable.
sys.path.insert(0, "/opt")

import requests
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("boltzgen_pipeline")

# ---------------------------------------------------------------------------
# Filtering thresholds for BoltzGen output
# ---------------------------------------------------------------------------
# WHAT THIS PIPELINE CAN AND CANNOT MEASURE. BoltzGen runs exactly one refold,
# and it folds the DESIGN ALONE — not the complex. That is visible in every
# `designfolding-*` column of aggregate_metrics_analyze.csv: on a 100-design
# 2EJN run `designfolding-bb_rmsd_target` is EMPTY, `designfolding-*_iptm` is
# 0.0 in all seven numeric variants, and `designfolding-min_interaction_pae` is
# 100000.25 — the "no interaction present" sentinel. There is no target in that
# fold, so there is nothing to have an interface with.
#
# So: PLDDT and RMSD below are measured on that refold and are real. There is
# NO co-folded binder:target ipTM anywhere in the audited run's 215 columns,
# and this pipeline never computes one. What the CSV calls `iptm` / `design_iptm` /
# `design_to_target_iptm` is the generator's own confidence head reading its
# own output with the target structure supplied to it — which is why the target
# comes back at 0.5-0.9 A backbone RMSD, far better than any blind fold.
IPTM_THRESHOLD = 0.70
PLDDT_THRESHOLD = 80.0
RMSD_THRESHOLD = 2.0  # refolding RMSD in angstroms

# IPTM_THRESHOLD IS NOT A GATE LEG, AND MUST NOT BECOME ONE AGAIN. 0.70 is the
# Boltz-2 / AF2-multimer CO-FOLD bar (tools-hub tools/boltz2 STRICT_IPTM). It
# was being applied to the in-run confidence above, and those are different
# measurements with different distributions. That is the objection, and it
# stands on the SCALE alone — 0.70 is calibrated on a fold that contains the
# target, and the audited refold does not contain one.
#
# THE REACH EVIDENCE IS REAL BUT MUST BE SCOPED TO ITS PROTOCOLS:
#
#   The audited n100 replicate, THIS column (design_to_target_iptm)
#       ->  0.084-0.583, 0/100 >= 0.70.
#   Same campaign's designs, re-scored by an independent Boltz-2 cofold
#   (boltzgen-workspace/feld1/13_boltz_cofold.py, 29 rows), read on
#   `binder_to_target`, the per-chain-pair column that step exists to read
#       ->  0.166-0.806, 1/29 >= 0.70. A different distribution entirely.
#
#   DO NOT quote the familiar "460 self-hosted designs, max 0.650" here. That
#   is BoltzGen's BARE `iptm`, averaged over every chain pair, so on the Fel
#   d 1 homodimer it carries the target's own A:B crystal interface;
#   aglyco-fc-vhh/modal_design.py records it as reading "~2x high" and
#   13_boltz_cofold.py records that the binder-interface column was dropped
#   inside the container for all 460 and is unrecoverable. On the audited
#   n100 the two sit side by side: bare `iptm` 0.450-0.649 against
#   design_to_target_iptm 0.084-0.583. Quoting the contaminated one to
#   justify this change would reproduce the exact error it exists to fix.
#   The cofold's complex-wide `cofold_iptm` (0.263-0.852) is wrong for the
#   same reason.
#
# DO NOT restate that as "the number can never reach 0.70". It is false on
# two other populations, and a reviewer who finds either one concludes the
# premise collapsed:
#
#   * peptide-anything, SAME self-hosted pipeline: max 0.777, 16/36 >= 0.70
#     (boltzgen-workspace/mdm2-peptide). See the PLDDT_KEYS note — BoltzGen
#     defaults `designfolding_metrics` to false on that protocol and this
#     container never overrides it, so no `designfolding-*` column is emitted
#     there at all.
#   * the HOSTED Boltz API (api.boltz.bio): max 0.983, and 42.5% over 0.70 on
#     the matched 3AVE/miniprotein subset (12,500 designs; the all-hosted
#     figure is 60.3%). A different SERVICE, aggregated retrospectively from
#     campaign manifests by feld1/12_engine_evidence.py, not a designed
#     control. Whether its `iptm` is even the same quantity as ours is an
#     OPEN question — 11_engine_audit.py says so in as many words — which is
#     the reason to keep the populations apart, not a claim that we know
#     they differ.
#
# Those are separate populations. Pooling them argues either side convincingly
# and neither correctly.
#
# The label therefore uses the two legs this run actually measures. ipTM is
# still parsed, reported and ranked on — upstream ranks on it too
# (analyze_utils.get_best_folding_sample) — it just no longer decides pass.
#
# ponytail: the honest ceiling is that we have no calibrated bar for the in-run
# number, because nothing here pairs it against a cofold on the SAME designs.
# The remedy already ships one click away rather than in this container:
# boltzgen is in shared/refold.SOURCE_TOOLS, so the results page can send a
# shortlist to the real Boltz-2 cofold, which IS calibrated against 0.70. To
# gate on ipTM in here instead, first collect that paired data and calibrate.


def label_filter_status(scores: dict) -> str:
    """Return "pass"/"below threshold" for one design's score dict.

    ONE definition, because there are two gates. ``filter_and_rank`` labels the
    pilot path and the smoke/mini_pilot path labels inline; they were separate
    copies of the same expression, so the ipTM leg had to be removed twice or
    not at all. Both now call this.

    A missing score fails closed: an absent leg is an unmeasured leg, and this
    label is what the UI turns into "advance to validation" or not.
    """
    plddt = scores.get("pLDDT")
    rmsd = scores.get("refolding_rmsd")
    is_pass = (
        plddt is not None
        and rmsd is not None
        and plddt >= PLDDT_THRESHOLD
        and rmsd <= RMSD_THRESHOLD
    )
    return "pass" if is_pass else "below threshold"

# BoltzGen weight cache (baked into Docker image)
BOLTZGEN_CACHE = os.environ.get("HF_HOME", "/opt/boltzgen_cache")

# ---------------------------------------------------------------------------
# Smoke/mini_pilot constants — see docs/SMOKE-TEST-SPEC.md
# ---------------------------------------------------------------------------
SMOKE_RESULTS_PATH = "/tmp/smoke_results.json"
SMOKE_TARGET_PDB = "/opt/smoke_target.pdb"  # baked into the Docker image
SMOKE_TARGET_CHAIN = "A"
# Reasonable PD-1 binding interface residues on PD-L1 chain A (PD-1 contact
# face of the IgV sheet). The baked PDB uses author numbering 18..132.
# These hotspots are now specified in ORIGINAL author numbering — the
# build_yaml_spec hotspot remap (Bug 9 fix) converts them to the post-
# reindex 1..N coordinate space using the renumber_map produced by
# ensure_cif. Equivalents (for cross-reference with prior versions of this
# file): author 54 -> 37, 56 -> 39, 115 -> 98, 123 -> 106.
SMOKE_HOTSPOTS = [54, 56, 115, 123]

# ---------------------------------------------------------------------------
# Raw output capture — see archive_work_dir()
# ---------------------------------------------------------------------------
# Fixed handoff path, mirroring /tmp/smoke_results.json and
# /tmp/webhook_outcome.json: this script runs as a subprocess and cannot mount
# the Modal Volume itself, so it drops the archive here and
# infrastructure/modal/boltzgen_app.py::_ship_raw_archive moves it onto the
# volume after we exit. Must be OUTSIDE any work_dir we archive.
RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"


# ---------------------------------------------------------------------------
# Tier presets (mirrors backend/pipelines/boltzgen.py::smoke_preset /
# mini_pilot_preset). Kept in sync manually because this script ships inside
# the Docker image and can't import from the backend package.
# ---------------------------------------------------------------------------
def _smoke_params() -> dict:
    """Smoke tier: 1 design, 1 budget, short binder. Proves pipeline runs."""
    return {
        "num_designs": 1,
        "budget": 1,
        "protocol": "protein-anything",
        "binder_length": {"min": 30, "max": 40},
    }


def _mini_pilot_params() -> dict:
    """Mini-pilot tier: 2 designs, budget 2, real scores."""
    return {
        "num_designs": 2,
        "budget": 2,
        "protocol": "protein-anything",
        "binder_length": {"min": 50, "max": 70},
    }


# ===========================================================================
# Startup diagnostics
# ===========================================================================

def startup_check() -> dict:
    """Log environment and dependency status at startup.

    Crashes if CUDA is not available or BoltzGen is not installed.
    """
    checks = {}

    # PyTorch and CUDA
    try:
        import torch
        checks["torch"] = torch.__version__
        checks["cuda_available"] = torch.cuda.is_available()
        if torch.cuda.is_available():
            checks["gpu"] = torch.cuda.get_device_name(0)
            checks["cuda_version"] = torch.version.cuda
        else:
            logger.error("CUDA is not available. BoltzGen requires a GPU.")
            sys.exit(1)
    except ImportError:
        logger.error("PyTorch is not installed.")
        sys.exit(1)

    # BoltzGen CLI
    try:
        result = subprocess.run(
            ["boltzgen", "--version"],
            capture_output=True, text=True, timeout=30,
        )
        checks["boltzgen"] = result.stdout.strip() or "installed (no version string)"
    except FileNotFoundError:
        logger.error("boltzgen CLI not found on PATH.")
        sys.exit(1)
    except Exception as exc:
        checks["boltzgen_error"] = str(exc)

    # Kernel packages (cuequivariance / trifast)
    for pkg in ("cuequivariance", "cuequivariance_ops_torch", "trifast"):
        try:
            mod = __import__(pkg)
            checks[pkg] = getattr(mod, "__version__", "installed")
        except Exception as exc:
            checks[pkg] = f"unavailable ({type(exc).__name__}: {exc})"

    # Weight cache
    checks["cache_dir"] = BOLTZGEN_CACHE
    checks["cache_exists"] = os.path.isdir(BOLTZGEN_CACHE)
    if os.path.isdir(BOLTZGEN_CACHE):
        cache_files = list(Path(BOLTZGEN_CACHE).rglob("*"))
        checks["cache_file_count"] = len(cache_files)

    logger.info("Startup diagnostics: %s", json.dumps(checks, indent=2))
    return checks


# ===========================================================================
# Smoke/mini_pilot — Layer 2 preflight + result serialization
# ===========================================================================

_URL_TOKEN_RE = re.compile(r"(/webhooks/modal/[^/\s]+/)([^/?#\s]+)")


def _redact_text(text: str) -> str:
    """Strip presigned query strings, Bearer tokens, and webhook tokens from error text."""
    cleaned = _URL_TOKEN_RE.sub(r"\1***", str(text or ""))
    cleaned = re.sub(r"(?i)\bBearer\s+\S+", "Bearer <redacted>", cleaned)
    return re.sub(r"(https?://[^\s?]+)\?[^\s\"']+", r"\1?<redacted>", cleaned)


def _write_smoke_failure(
    bucket: str,
    check: str,
    detail: str,
    runtime_seconds: int | None = None,
) -> None:
    """Write a structured preflight/compute failure to SMOKE_RESULTS_PATH.

    See docs/SMOKE-TEST-SPEC.md Layer 2 — the orchestrator reads this file
    after the subprocess exits to classify the failure.
    """
    payload: dict = {
        "status": "FAILED",
        "error": {"bucket": bucket, "check": check, "detail": _redact_text(detail)[:2000]},
        "provider_job_id": os.environ.get("JOB_ID", ""),
    }
    if runtime_seconds is not None:
        payload["runtime_seconds"] = int(runtime_seconds)
        payload["gpu_seconds"] = int(runtime_seconds)
    try:
        with open(SMOKE_RESULTS_PATH, "w") as fh:
            json.dump(payload, fh)
    except OSError as exc:
        logger.error("Failed to write %s: %s", SMOKE_RESULTS_PATH, exc)


def preflight(payload: dict) -> None:
    """Fail-fast checks before any compute. <= 60 s on GPU.

    On any failure writes a structured error to SMOKE_RESULTS_PATH and
    calls sys.exit(1). See docs/SMOKE-TEST-SPEC.md section "Layer 2".
    """
    logger.info("=== Preflight ===")

    tier = payload.get("tier", "")
    if tier not in ("smoke", "mini_pilot"):
        # Legacy webhook mode — preflight is a no-op; main() handles it.
        return

    # 1. Required payload keys.
    if "job_spec" not in payload:
        _write_smoke_failure("preflight", "payload", "missing key: job_spec")
        sys.exit(1)

    # 2. Target PDB (baked fixture).
    if not os.path.isfile(SMOKE_TARGET_PDB):
        _write_smoke_failure(
            "preflight", "target_pdb",
            f"baked smoke target not found at {SMOKE_TARGET_PDB}",
        )
        sys.exit(1)

    # 3. GPU available.
    try:
        import torch
        if not torch.cuda.is_available():
            _write_smoke_failure(
                "preflight", "gpu",
                "torch.cuda.is_available() is False",
            )
            sys.exit(1)
        logger.info("GPU: %s", torch.cuda.get_device_name(0))
    except Exception as exc:
        _write_smoke_failure("preflight", "torch_import", str(exc))
        sys.exit(1)

    # 4. gemmi import (required for CIF re-indexing).
    try:
        import gemmi  # noqa: F401
    except Exception as exc:
        _write_smoke_failure("preflight", "gemmi_import", str(exc))
        sys.exit(1)

    # 5. boltzgen CLI responds.
    try:
        result = subprocess.run(
            ["boltzgen", "--help"],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            _write_smoke_failure(
                "preflight", "boltzgen --help",
                f"exit={result.returncode} stderr={result.stderr[-500:]}",
            )
            sys.exit(1)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        _write_smoke_failure("preflight", "boltzgen_cli", str(exc))
        sys.exit(1)

    # 6. Weight cache present.
    if not os.path.isdir(BOLTZGEN_CACHE):
        _write_smoke_failure(
            "preflight", "boltzgen_cache",
            f"cache dir missing: {BOLTZGEN_CACHE}",
        )
        sys.exit(1)

    # 7. /tmp/smoke_results.json writable.
    try:
        with open(SMOKE_RESULTS_PATH, "w") as fh:
            fh.write("{}")
    except OSError as exc:
        logger.error("Preflight: /tmp not writable: %s", exc)
        sys.exit(1)

    logger.info("Preflight: OK (tier=%s)", tier)


def _encode_pdb(path: str) -> str:
    """Return base64 of file bytes, per SMOKE-TEST-SPEC.md Layer 3."""
    return base64.b64encode(Path(path).read_bytes()).decode()


def _pdb_from_cif(cif_path: str, pdb_path: str) -> None:
    """Convert a CIF to PDB using gemmi (BoltzGen emits CIF)."""
    import gemmi
    structure = gemmi.read_structure(cif_path)
    structure.setup_entities()
    structure.write_pdb(pdb_path)


def _ensure_pdb_output(design_file: str, work_dir: str, rank: int) -> str:
    """Return a PDB path for a BoltzGen design output (convert if needed)."""
    if design_file.endswith(".pdb"):
        return design_file
    pdb_path = os.path.join(work_dir, f"design_{rank:03d}.pdb")
    _pdb_from_cif(design_file, pdb_path)
    return pdb_path


def _stub_scores(rank: int) -> dict:
    """Deterministic plausible scores for smoke when real metrics absent."""
    return {
        "ipTM": round(0.45 + 0.01 * rank, 4),
        "pLDDT": round(70.0 + rank, 2),
        "refolding_rmsd": round(2.5 - 0.1 * rank, 2),
        "filter_status": "stub (smoke)",
    }


def _build_smoke_job_spec(tier: str, overrides: dict | None = None) -> dict:
    """Build a job_spec dict for smoke/mini_pilot runs.

    ``overrides`` is the caller's ``job_spec`` from the payload.
    """
    if tier == "smoke":
        parameters = _smoke_params()
    elif tier == "mini_pilot":
        parameters = _mini_pilot_params()
    else:
        raise ValueError(f"Unknown tier: {tier}")

    # The smoke tier used to ignore the payload's job_spec entirely and
    # hardcode the single-chain PD-L1 fixture, which made the multi-chain
    # path untestable at the cheapest tier — the only one that returns
    # results inline. target_chain / hotspot_residues / binder_length are
    # honoured when supplied; omit them and this is the historical smoke.
    overrides = overrides or {}
    target_chain = overrides.get("target_chain") or SMOKE_TARGET_CHAIN
    hotspots = overrides.get("hotspot_residues")
    if hotspots is None:
        hotspots = SMOKE_HOTSPOTS
    caller_params = overrides.get("parameters") or {}
    if caller_params.get("binder_length"):
        parameters = {**parameters,
                      "binder_length": caller_params["binder_length"]}
    # Forward any caller-supplied design/turbo controls so smoke/mini_pilot
    # runs can override fast_mode, use_kernels, diffusion_batch_size, etc.
    for key in _CONTROL_KEYS:
        if caller_params.get(key) is not None:
            parameters = {**parameters, key: caller_params[key]}

    return {
        "tool": "boltzgen",
        "target_chain": target_chain,
        "hotspot_residues": list(hotspots),
        "parameters": parameters,
    }


def _run_boltzgen_streaming(cmd: list[str], timeout: int, cwd: str | None = None) -> int:
    """Run `boltzgen run` with live stdout/stderr streaming.

    The existing run_command() captures output which (a) buffers megabytes
    in memory for long runs and (b) hides progress. Smoke/mini_pilot uses
    this streaming variant so we can watch BoltzGen initialise in Modal's
    live logs.
    """
    logger.info("Running (streaming): %s", " ".join(cmd))
    start = time.time()
    proc = subprocess.Popen(
        cmd, cwd=cwd,
        stdout=sys.stdout, stderr=sys.stderr,
        bufsize=1,
    )
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=30)
        raise
    elapsed = time.time() - start
    logger.info("boltzgen exit=%d (%.1fs)", rc, elapsed)
    return rc


def run_smoke_tier(
    tier: str,
    work_dir: str,
    job_spec_override: dict | None = None,
    input_url: str = "",
) -> dict:
    """Execute the BoltzGen smoke/mini_pilot pipeline.

    Returns a dict shaped per SMOKE-TEST-SPEC.md Layer 3 "output shape".

    ``job_spec_override`` and ``input_url`` come from the payload. Supplying
    both is what makes a multi-chain target testable at this tier: the baked
    fixture is PD-L1 chain A, a single chain, so without a caller-supplied
    structure there is nothing here with two protomers to design against.
    Omit both and the run is the historical single-chain smoke.
    """
    start = time.time()
    job_spec = _build_smoke_job_spec(tier, job_spec_override)
    params = job_spec["parameters"]
    num_designs = int(params["num_designs"])
    budget = int(params["budget"])
    protocol = params["protocol"]

    # ---- Stage 1: resolve target + re-index to CIF ----
    # A caller-supplied URL wins; otherwise the baked single-chain fixture.
    if input_url:
        _ext = ".cif" if urlparse(input_url).path.lower().endswith((".cif", ".mmcif")) else ".pdb"
        target_input = os.path.join(work_dir, f"target_input{_ext}")
        download_input(input_url, target_input)
        logger.info("Smoke target from payload URL: %s", _redact_url(input_url))
    else:
        target_input = os.path.join(work_dir, "target_input.pdb")
        shutil.copy(SMOKE_TARGET_PDB, target_input)
        logger.info("Smoke target from baked fixture: %s", SMOKE_TARGET_PDB)

    try:
        target_chain = job_spec.get("target_chain", "A")
        target_cif, renumber_map = ensure_cif(
            target_input, work_dir, target_chain=target_chain,
        )
    except Exception as exc:
        logger.exception("CIF conversion failed")
        return {
            "status": "FAILED",
            "error": {"bucket": "preflight", "check": "cif_prep",
                      "detail": str(exc)},
            "tier": tier,
            "gpu_seconds": int(time.time() - start),
        }

    # ---- Stage 2: build YAML spec ----
    yaml_spec = build_yaml_spec(job_spec, target_cif, renumber_map=renumber_map)
    spec_path = write_yaml_spec(yaml_spec, target_cif, work_dir)

    # ---- Stage 3: run BoltzGen (streamed) ----
    output_dir = os.path.join(work_dir, "output")
    os.makedirs(output_dir, exist_ok=True)

    cmd = boltzgen_command(
        spec_path, output_dir, protocol, num_designs, budget,
        controls=_design_controls(job_spec),
    )

    # Smoke timeout: 20 min. Mini-pilot: 30 min. Budget in GPU-minutes is 30
    # and 20 respectively per the agent brief, keep runs well inside that.
    timeout_s = 1200 if tier == "smoke" else 1800
    try:
        rc = _run_boltzgen_streaming(cmd, timeout=timeout_s, cwd=work_dir)
    except subprocess.TimeoutExpired:
        return {
            "status": "FAILED",
            "error": {"bucket": "tool-invocation", "check": "boltzgen_timeout",
                      "detail": f"boltzgen run exceeded {timeout_s}s"},
            "tier": tier,
            "gpu_seconds": int(time.time() - start),
        }

    if rc != 0:
        return {
            "status": "FAILED",
            "error": {"bucket": "tool-invocation", "check": "boltzgen_exit",
                      "detail": f"boltzgen run exited {rc}"},
            "tier": tier,
            "gpu_seconds": int(time.time() - start),
        }

    # ---- Stage 4: locate design files ----
    # Log output tree for debugging, independent of whether the metrics CSV
    # shows up where we expect.
    for root, _dirs, files in os.walk(output_dir):
        rel = os.path.relpath(root, output_dir)
        for fname in files:
            logger.info("Output: %s/%s", rel, fname)

    design_files = find_design_files(output_dir, budget)
    if not design_files:
        # Fall back to searching the whole output tree for any *.cif/*.pdb
        design_files = []
        for root, _dirs, files in os.walk(output_dir):
            for fname in files:
                if fname.endswith((".cif", ".pdb")) and "target" not in fname.lower():
                    design_files.append(os.path.join(root, fname))
        design_files.sort()

    if not design_files:
        return {
            "status": "FAILED",
            "error": {"bucket": "output-parse", "check": "design_files",
                      "detail": "no .cif/.pdb produced by boltzgen run"},
            "tier": tier,
            "gpu_seconds": int(time.time() - start),
        }

    # ---- Stage 5: parse metrics (best-effort for smoke, required for mini_pilot) ----
    metrics_csv = find_metrics_csv(output_dir)
    design_scores_by_name: dict[str, dict] = {}
    if metrics_csv:
        logger.info("Metrics CSV: %s", metrics_csv)
        try:
            for entry in parse_metrics_csv(metrics_csv):
                design_scores_by_name[entry["design_name"]] = entry["scores"]
        except Exception as exc:
            logger.warning("metrics CSV parse failed: %s", exc)
    else:
        logger.warning("No metrics CSV found in BoltzGen output tree")

    # ---- Stage 6: build candidate list ----
    # Rank by ipTM desc where we have real scores; preserve file order otherwise.
    scored = []
    for design_file in design_files:
        name = Path(design_file).stem
        scores = design_scores_by_name.get(name, {})
        # fuzzy match
        if not scores:
            for key, val in design_scores_by_name.items():
                if name in key or key in name:
                    scores = val
                    break
        scored.append({"design_file": design_file, "name": name, "scores": scores})

    if any("ipTM" in s["scores"] for s in scored):
        scored.sort(key=lambda x: x["scores"].get("ipTM", 0.0), reverse=True)

    scored = scored[:num_designs]

    candidates = []
    for rank_idx, s in enumerate(scored):
        rank = rank_idx + 1
        try:
            pdb_path = _ensure_pdb_output(s["design_file"], work_dir, rank)
        except Exception as exc:
            return {
                "status": "FAILED",
                "error": {"bucket": "output-parse", "check": "cif_to_pdb",
                          "detail": f"{s['design_file']}: {exc}"},
                "tier": tier,
                "gpu_seconds": int(time.time() - start),
            }
        scores = dict(s["scores"]) if s["scores"] else {}
        # Mini-pilot requires real float scores. For smoke, stub if absent.
        if not scores:
            if tier == "mini_pilot":
                return {
                    "status": "FAILED",
                    "error": {"bucket": "output-parse", "check": "missing_scores",
                              "detail": f"no metrics for design {s['name']}"},
                    "tier": tier,
                    "gpu_seconds": int(time.time() - start),
                }
            scores = _stub_scores(rank)
        # Stamp filter_status so the UI shows pass or below threshold
        # instead of a blank dash. Mirrors filter_and_rank which the pilot
        # path runs but the smoke path bypasses — via the shared
        # label_filter_status, so the two cannot drift again. Stub scores
        # already carry filter_status="stub (smoke)" so we only stamp when
        # absent.
        if "filter_status" not in scores:
            scores["filter_status"] = label_filter_status(scores)
        candidates.append({
            "rank": rank,
            "pdb_key": f"design_{rank:03d}.pdb",
            "pdb_content_b64": _encode_pdb(pdb_path),
            "scores": scores,
        })

    if len(candidates) < num_designs:
        return {
            "status": "FAILED",
            "error": {"bucket": "output-parse", "check": "candidate_count",
                      "detail": f"got {len(candidates)}, expected {num_designs}"},
            "tier": tier,
            "gpu_seconds": int(time.time() - start),
        }

    return {
        "status": "COMPLETED",
        "output": {"candidates": candidates},
        "tier": tier,
        "gpu_seconds": int(time.time() - start),
    }


# ===========================================================================
# Helper functions
# ===========================================================================

def send_heartbeat(
    webhook_url: str,
    job_id: str,
    stage: str,
    designs_completed: int = 0,
    designs_total: int = 0,
    new_candidate: dict | None = None,
) -> None:
    """Send a heartbeat to the Kendrew backend.

    new_candidate is an optional per-design candidate dict for live UI
    streaming. tools-hub gates it server-side via JOB_TOKEN and projects
    it to a fixed schema, so a malformed candidate is dropped silently.
    """
    if not webhook_url:
        return
    parsed = urlparse(webhook_url)
    heartbeat_url = urlunparse(
        parsed._replace(path="/webhooks/heartbeat", params="", query="", fragment="")
    )
    body = {
        "job_id": job_id,
        "stage": stage,
        "designs_completed": designs_completed,
        "designs_total": designs_total,
    }
    try:
        if isinstance(new_candidate, dict):
            body["new_candidate"] = new_candidate
            body["job_token"] = os.environ.get("JOB_TOKEN", "")
    except Exception as exc:
        logger.debug("Skipping new_candidate on heartbeat: %s", exc)
    try:
        resp = requests.post(heartbeat_url, json=body, timeout=10)
        logger.debug("Heartbeat sent: %s (HTTP %d)", stage, resp.status_code)
    except Exception as exc:
        logger.warning("Heartbeat failed: %s", exc)


def download_input(url: str, dest_path: str) -> None:
    """Download a file from a presigned GET URL."""
    logger.info("Downloading input structure -> %s", dest_path)
    resp = requests.get(url, timeout=120)
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to download input: HTTP {resp.status_code}")
    Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
    Path(dest_path).write_bytes(resp.content)
    logger.info("Downloaded %d bytes", len(resp.content))


def request_upload_urls(
    upload_endpoint: str, job_token: str, filenames: list[str],
) -> dict[str, str]:
    """Request fresh presigned PUT URLs from the Kendrew backend."""
    resp = requests.post(
        upload_endpoint,
        json={"filenames": filenames},
        headers={"Authorization": f"Bearer {job_token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Failed to get upload URLs: HTTP {resp.status_code} {resp.text[:200]}"
        )
    return resp.json()["urls"]


def upload_output(url: str, file_path: str) -> None:
    """Upload a file to R2/S3 via a presigned PUT URL."""
    data = Path(file_path).read_bytes()
    if file_path.endswith(".csv"):
        content_type = "text/csv"
    elif file_path.endswith(".cif"):
        content_type = "chemical/x-cif"
    else:
        content_type = "chemical/x-pdb"
    resp = requests.put(
        url, data=data, headers={"Content-Type": content_type}, timeout=120,
    )
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"Upload failed for {file_path}: HTTP {resp.status_code}")
    logger.info("Uploaded %s (%d bytes)", file_path, len(data))


def run_command(
    cmd: list[str], timeout: int = 3600, cwd: str | None = None,
) -> str:
    """Run a subprocess command with timeout and logging."""
    logger.info("Running: %s", " ".join(cmd[:8]) + ("..." if len(cmd) > 8 else ""))
    start = time.time()
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
    )
    elapsed = time.time() - start
    combined_output = (result.stdout or "") + (result.stderr or "")

    # Always log last 2000 chars of output
    output_tail = combined_output[-2000:]
    logger.info(
        "Command finished in %.1fs (exit code %d). Output tail:\n%s",
        elapsed, result.returncode, output_tail,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed (exit {result.returncode}): {output_tail}"
        )
    return combined_output


_WEBHOOK_OUTCOME_PATH = "/tmp/webhook_outcome.json"


def _record_webhook_outcome(delivered: bool, detail: str) -> None:
    """Persist webhook delivery status so the Modal wrapper can surface
    it to the consuming web service even when the POST silently fails. Read by run_tool()
    in infrastructure/modal/boltzgen_app.py and merged into the function
    return value, where the web service's poller inspects it."""
    try:
        with open(_WEBHOOK_OUTCOME_PATH, "w") as fh:
            json.dump({"delivered": delivered, "detail": detail}, fh)
    except OSError as exc:
        logger.error("Failed to write webhook outcome file: %s", exc)


_URL_TOKEN_RE = re.compile(r"(/webhooks/modal/[^/\s]+/)([^/?#\s]+)")


def _redact_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlparse(raw)
        path = _URL_TOKEN_RE.sub(r"\1***", parts.path or "")
        return urlunparse((parts.scheme, parts.netloc, path, "", "", ""))
    except Exception:
        return "<redacted-url>"


def post_webhook(
    webhook_url: str, job_id: str, pod_id: str, payload: dict,
) -> None:
    """POST results to the Kendrew backend webhook."""
    if not webhook_url:
        logger.error(
            "post_webhook: empty webhook_url for job %s; cannot deliver result",
            job_id,
        )
        _record_webhook_outcome(False, "empty webhook_url")
        return

    body = {
        "id": job_id,
        "pod_id": pod_id,
        "status": "COMPLETED" if "error" not in payload else "FAILED",
        "output": payload,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    if "error" in payload:
        body["error"] = {
            "category": "Pipeline error",
            "message": payload["error"],
        }

    logger.info("Posting webhook to %s", _redact_url(webhook_url))
    try:
        resp = requests.post(webhook_url, json=body, timeout=30)
        logger.info("Webhook response: %d", resp.status_code)
        resp.raise_for_status()
        _record_webhook_outcome(True, f"http {resp.status_code}")
    except Exception as exc:
        safe_exc = _redact_text(str(exc))
        logger.error("Webhook POST failed: %s: %s", type(exc).__name__, safe_exc)
        _record_webhook_outcome(False, f"{type(exc).__name__}: {safe_exc}")


# ===========================================================================
# CIF conversion and re-indexing
# ===========================================================================

def parse_target_chains(target_chain) -> list:
    """Parse ``job_spec["target_chain"]`` into an ordered chain list.

    Thin wrapper over ``pipeline_normalize.parse_target_chains`` with a
    guaranteed-non-empty result — BoltzGen always needs at least one named
    target chain to build the ``include:`` list from.
    """
    from pipeline_normalize import parse_target_chains as _parse  # noqa: PLC0415

    chains = _parse(target_chain)
    if not chains:
        raise ValueError(
            f"target_chain must name at least one chain; got {target_chain!r}"
        )
    return chains


def ensure_cif(
    input_path: str, work_dir: str, target_chain: str = "A",
) -> tuple[str, dict]:
    """Convert the downloaded PDB into a BoltzGen-ready mmCIF.

    ``target_chain`` names one chain (``"A"``) or several (``"A,B"``).
    BoltzGen's ``include:`` and ``binding_types:`` are both per-chain LISTS
    upstream, so a multi-chain target is a first-class config there — the
    previous single-chain filter here meant a correct multi-chain YAML
    would point at a CIF that no longer contained the second protomer.

    Returns a tuple ``(cif_path, renumber_map)``. The renumber_map is
    ``{(chain_id, original_resnum): new_resnum}``. Callers
    (``build_yaml_spec``) use it to rewrite hotspot indices into the
    cleaned coordinate space. Hotspots MUST arrive unconverted;
    pre-mapping them double-maps and silently aims at wrong residues.

    BoltzGen's mmcif parser is strict: it requires the
    ``_entity_poly_seq`` block to exist and every residue in
    ``_atom_site`` to match by name the entry at the same seq position
    in ``_entity_poly_seq``. We side-step the whole problem by writing a
    minimal CIF from scratch with exactly the blocks BoltzGen reads.

    Pipeline (Bug 9 fix, 2026-04-30):
      1. Sanitize with Biopython (``pipeline_normalize.normalize_for_boltzgen``):
         drop waters, HETATM, hydrogens, altlocs, multi-model, MSE->MET,
         filter to the target chain(s), renumber 1..N per chain. Result is
         a clean polymer-only PDB on disk.
      2. Read that cleaned PDB with gemmi for the custom CIF write below.
      3. Assert every requested chain is in the written CIF — the gemmi
         round-trip is the last place a protomer can vanish unnoticed, and
         a missing one is invisible in every downstream score.

    The resulting CIF contains only standard-20-AA polymer residues with
    contiguous seqids starting at 1 per chain, no altlocs, no hydrogens,
    no ligands, no waters.
    """
    from pipeline_normalize import normalize_for_boltzgen  # noqa: PLC0415

    import gemmi  # noqa: PLC0415
    from gemmi import cif  # noqa: PLC0415

    target_chains = parse_target_chains(target_chain)

    # ---- Stage 1: Biopython sanitize + renumber ----
    cleaned_pdb = os.path.join(work_dir, "cleaned.pdb")
    norm_report = normalize_for_boltzgen(
        input_path, cleaned_pdb, target_chain=target_chains,
    )
    logger.info(
        "Normalize: chains_requested=%s chains_kept=%s chains_dropped=%s "
        "residues_kept=%s residues_dropped=%s changes=%s",
        target_chains,
        norm_report.chains_kept, norm_report.chains_dropped,
        norm_report.residues_kept_per_chain,
        norm_report.residues_dropped_per_chain,
        norm_report.changes,
    )

    STANDARD_AA = frozenset([
        "ALA", "ARG", "ASN", "ASP", "CYS", "GLN", "GLU", "GLY", "HIS", "ILE",
        "LEU", "LYS", "MET", "PHE", "PRO", "SER", "THR", "TRP", "TYR", "VAL",
    ])
    MODRES_MAP = {
        "MSE": ("MET", {"SE": ("SD", "S")}),
        "CME": ("CYS", {}), "CSO": ("CYS", {}), "SEP": ("SER", {}),
        "TPO": ("THR", {}), "PTR": ("TYR", {}), "KCX": ("LYS", {}),
        "HYP": ("PRO", {}), "LLP": ("LYS", {}),
    }

    logger.info("Reading cleaned PDB into gemmi: %s", cleaned_pdb)
    structure = gemmi.read_structure(cleaned_pdb)

    # Defensive setup_entities + cleanup quartet. With a polymer-only input
    # these are largely no-ops, but kept as belt-and-braces.
    try:
        structure.setup_entities()
    except Exception as exc:  # pragma: no cover
        logger.warning("setup_entities() raised %s; continuing", exc)
    structure.remove_alternative_conformations()
    structure.remove_hydrogens()
    try:
        structure.remove_ligands_and_waters()
    except Exception as exc:
        logger.warning(
            "remove_ligands_and_waters() raised %s post-normalize; continuing",
            exc,
        )
    structure.remove_empty_chains()

    # Extract per-chain sequences and atom records.
    # chains_data: { chain_name: [ {resnum, resname, atoms: [...]} ] }
    chains_data: dict[str, list[dict]] = {}
    modres_renames = 0
    dropped_counts: dict[str, int] = {}

    for model in structure:
        for chain in model:
            chain_residues: list[dict] = []
            for residue in chain:
                name = residue.name

                # Rename modified residues.
                atom_rename = {}
                if name in MODRES_MAP:
                    new_name, atom_fixes = MODRES_MAP[name]
                    name = new_name
                    atom_rename = atom_fixes
                    modres_renames += 1

                # Drop anything still non-standard.
                if name not in STANDARD_AA:
                    dropped_counts[residue.name] = dropped_counts.get(residue.name, 0) + 1
                    continue

                atoms: list[tuple[str, str, float, float, float]] = []
                for atom in residue:
                    atom_name = atom.name
                    atom_elem = atom.element.name
                    if atom_name in atom_rename:
                        atom_name, atom_elem = atom_rename[atom_name]
                    # Skip any stray hydrogens that slipped through.
                    if atom_elem == "H":
                        continue
                    atoms.append((
                        atom_name, atom_elem,
                        atom.pos.x, atom.pos.y, atom.pos.z,
                    ))
                if atoms:
                    chain_residues.append({
                        "resname": name,
                        "atoms": atoms,
                    })

            if chain_residues:
                chains_data.setdefault(chain.name, []).extend(chain_residues)

        break  # Only first model

    if not chains_data:
        raise RuntimeError("No standard polymer residues survived cleanup")

    # Re-index residues 1..N per chain.
    for chain_name, residues in chains_data.items():
        for idx, res in enumerate(residues, start=1):
            res["resnum"] = idx

    kept_counts = {c: len(r) for c, r in chains_data.items()}
    logger.info(
        "CIF prep: modres_renames=%d, kept_per_chain=%s, dropped=%s",
        modres_renames, kept_counts, dropped_counts,
    )

    # Build CIF document manually so we control every required block.
    doc = cif.Document()
    block = doc.add_new_block("target")

    # Each chain -> its own entity (entity_id = index+1).
    chain_names = list(chains_data.keys())
    chain_to_entity = {name: str(i + 1) for i, name in enumerate(chain_names)}

    # _entity
    e_loop = block.init_loop("_entity.", ["id", "type"])
    for name in chain_names:
        e_loop.add_row([chain_to_entity[name], "polymer"])

    # _entity_poly
    ep_loop = block.init_loop("_entity_poly.", ["entity_id", "type"])
    for name in chain_names:
        ep_loop.add_row([chain_to_entity[name], "polypeptide(L)"])

    # _entity_poly_seq — one row per residue.
    eps_loop = block.init_loop(
        "_entity_poly_seq.", ["entity_id", "num", "mon_id"],
    )
    for name in chain_names:
        eid = chain_to_entity[name]
        for res in chains_data[name]:
            eps_loop.add_row([eid, str(res["resnum"]), res["resname"]])

    # _struct_asym — subchain ids. Use chain name as asym_id.
    sa_loop = block.init_loop("_struct_asym.", ["id", "entity_id"])
    for name in chain_names:
        sa_loop.add_row([name, chain_to_entity[name]])

    # _atom_site — coords.
    as_loop = block.init_loop("_atom_site.", [
        "group_PDB", "id", "type_symbol", "label_atom_id",
        "label_alt_id", "label_comp_id", "label_asym_id",
        "label_entity_id", "label_seq_id",
        "Cartn_x", "Cartn_y", "Cartn_z",
        "occupancy", "B_iso_or_equiv",
        "auth_asym_id", "auth_seq_id", "auth_comp_id",
        "pdbx_PDB_model_num",
    ])
    atom_id = 0
    for name in chain_names:
        eid = chain_to_entity[name]
        for res in chains_data[name]:
            resnum = str(res["resnum"])
            resname = res["resname"]
            for atom_name, atom_elem, x, y, z in res["atoms"]:
                atom_id += 1
                as_loop.add_row([
                    "ATOM", str(atom_id), atom_elem, atom_name,
                    ".", resname, name,
                    eid, resnum,
                    f"{x:.3f}", f"{y:.3f}", f"{z:.3f}",
                    "1.00", "20.00",
                    name, resnum, resname,
                    "1",
                ])

    cif_path = os.path.join(work_dir, "target.cif")
    doc.write_file(cif_path)
    logger.info(
        "CIF written to %s (%d bytes, %d atoms, %d residues, chains=%s)",
        cif_path, os.path.getsize(cif_path), atom_id,
        sum(kept_counts.values()), chain_names,
    )

    missing_chains = [c for c in target_chains if c not in chains_data]
    if missing_chains:
        raise RuntimeError(
            f"Target chain(s) {missing_chains} are missing from the generated "
            f"CIF {cif_path}. Requested: {target_chains}; present: "
            f"{sorted(chains_data)}"
        )

    return cif_path, dict(norm_report.renumber_map)


# ===========================================================================
# BoltzGen YAML spec generation
# ===========================================================================

def _pick_binder_entity_id(target_chains: list) -> str:
    """First uppercase letter not used by a target chain.

    Preserves the historical value: a single target chain "A" still yields
    "B". Only a target that already claims B moves the binder along.
    """
    taken = {str(c).strip().upper() for c in target_chains}
    for letter in "BCDEFGHIJKLMNOPQRSTUVWXYZA":
        if letter not in taken:
            return letter
    raise ValueError(
        f"No free entity id for the binder; target chains {target_chains} "
        f"claim the whole alphabet"
    )


def build_yaml_spec(
    job_spec: dict, target_cif_path: str,
    renumber_map: dict | None = None,
) -> dict:
    """Build the BoltzGen YAML design spec from the JobSpec.

    Mirrors backend/pipelines/boltzgen.py::generate_config so the container
    is self-sufficient when the backend dispatches a raw JobSpec without a
    pre-built yaml_spec in parameters.

    Produces:
      entities:
        - file:
            path: <target_cif>
            include:
              - chain: {id: <chain>}
            binding_types:           # only when hotspots specified
              - chain: {id: <chain>, binding: "50,51,52"}
        - protein:
            id: B
            sequence: "<min>..<max>"  # binder length range

    Args:
        job_spec: Deserialized JobSpec dict from JOB_PAYLOAD.
        target_cif_path: Path to the re-indexed target CIF inside the container.

    Returns:
        Dict representing the BoltzGen YAML spec (with an ``entities`` list).
    """
    from pipeline_normalize import parse_hotspots  # noqa: PLC0415

    params = job_spec.get("parameters", {})
    target_chains = parse_target_chains(job_spec.get("target_chain", "A"))
    raw_hotspots = list(job_spec.get("hotspot_residues", []) or [])

    # Bare-int hotspots attach to the first target chain (the historical
    # single-chain shape); "A296"/"B264" address a chain explicitly.
    # Unparseable tokens raise rather than being dropped.
    parsed_hotspots = parse_hotspots(raw_hotspots, target_chains)

    # Hotspot remap (Bug 9 fix): user-supplied hotspots refer to original
    # PDB numbering; the CIF stage renumbered residues 1..N per chain. Use
    # the renumber_map produced by ensure_cif to convert. The map is keyed
    # (chain, resnum), so identically-numbered residues on two protomers
    # stay distinct.
    hotspots_by_chain: dict[str, list] = {c: [] for c in target_chains}
    unmapped: list = []
    for chain_id, orig in parsed_hotspots:
        if renumber_map:
            new = renumber_map.get((chain_id, orig))
            if new is None:
                unmapped.append(f"{chain_id}{orig}")
                continue
        else:
            new = orig
        hotspots_by_chain[chain_id].append(new)

    # An unmapped hotspot used to be logged and skipped. With per-chain
    # binding_types that turns one wrong chain key into no binding
    # constraint at all — an untargeted design that still completes, still
    # scores, and still looks like a successful run.
    if unmapped:
        available = {
            c: sorted(r for ch, r in renumber_map if ch == c)[:25]
            for c in target_chains
        }
        raise ValueError(
            f"Hotspot residue(s) {unmapped} are not present after structure "
            f"cleanup, so they cannot be mapped into the renumbered "
            f"coordinate space. Original hotspots: {raw_hotspots}. Target "
            f"chains: {target_chains}. First 25 mappable residues per chain: "
            f"{available}. Refusing to continue — dropping them would run an "
            f"untargeted design that looks like a successful job."
        )
    if raw_hotspots and not any(hotspots_by_chain.values()):
        raise ValueError(
            f"All {len(raw_hotspots)} supplied hotspot(s) resolved to an "
            f"empty per-chain map: {raw_hotspots} -> {hotspots_by_chain}. "
            f"Refusing to run an untargeted design."
        )

    # Binder length range from parameters.
    binder_length = params.get("binder_length", {"min": 50, "max": 100})
    if isinstance(binder_length, dict):
        min_len = binder_length.get("min", 50)
        max_len = binder_length.get("max", 100)
    else:
        min_len, max_len = 50, 100

    # include: and binding_types: are both per-chain LISTS upstream, which
    # is what makes a multi-chain target first-class here. Only chains that
    # actually carry hotspots get a binding_types entry; a chain with none
    # is still included as structure the binder must accommodate.
    file_entity: dict = {
        "file": {
            "path": target_cif_path,
            "include": [{"chain": {"id": c}} for c in target_chains],
        },
    }
    binding_entries = [
        {"chain": {"id": c, "binding": ",".join(
            str(r) for r in sorted(hotspots_by_chain[c])
        )}}
        for c in target_chains if hotspots_by_chain[c]
    ]
    if binding_entries:
        file_entity["file"]["binding_types"] = binding_entries

    # The binder entity id must not collide with a target chain id. It was
    # hardcoded "B", which is correct for the single-chain target "A" but
    # collides head-on with the second protomer of an "A,B" target — two
    # entities claiming id B in one spec.
    binder_id = _pick_binder_entity_id(target_chains)

    binder_entity = {
        "protein": {
            "id": binder_id,
            "sequence": f"{min_len}..{max_len}",
        },
    }

    yaml_spec = {"entities": [file_entity, binder_entity]}
    logger.info(
        "Built YAML spec: target_chains=%s, hotspots(orig=%s, per_chain=%s), "
        "binder_id=%s, binder_length=%d..%d",
        target_chains, raw_hotspots, hotspots_by_chain, binder_id,
        min_len, max_len,
    )
    return yaml_spec


def write_yaml_spec(
    yaml_spec: dict, target_cif_path: str, work_dir: str,
) -> str:
    """Write the BoltzGen YAML design specification to disk.

    Rewrites entity file paths to point to the local target CIF,
    ensuring the spec references the container-local file.

    Args:
        yaml_spec: Dict from job payload with entities and constraints.
        target_cif_path: Path to the re-indexed target CIF inside the container.
        work_dir: Working directory for writing the spec file.

    Returns:
        Path to the written YAML spec file.
    """
    # Rewrite file entity paths to point to the local CIF
    for entity in yaml_spec.get("entities", []):
        if "file" in entity and isinstance(entity["file"], dict):
            entity["file"]["path"] = target_cif_path

    spec_path = os.path.join(work_dir, "spec.yaml")
    with open(spec_path, "w") as fh:
        yaml.dump(yaml_spec, fh, default_flow_style=False)

    logger.info("Wrote BoltzGen YAML spec to %s", spec_path)
    with open(spec_path) as fh:
        logger.info("Spec contents:\n%s", fh.read())

    return spec_path


# ===========================================================================
# Output parsing
# ===========================================================================

def find_metrics_csv(output_dir: str) -> str | None:
    """Locate the BoltzGen metrics CSV in the output directory.

    BoltzGen writes metrics to:
      - intermediate_designs_inverse_folded/aggregate_metrics_analyze.csv
      - intermediate_designs_inverse_folded/per_target_metrics_analyze.csv

    Falls back to searching for any *metrics*.csv in the output tree.

    Returns:
        Path to the best metrics CSV, or None.
    """
    # Primary location
    primary = os.path.join(
        output_dir, "intermediate_designs_inverse_folded",
        "aggregate_metrics_analyze.csv",
    )
    if os.path.isfile(primary):
        return primary

    # Secondary: per-target metrics
    secondary = os.path.join(
        output_dir, "intermediate_designs_inverse_folded",
        "per_target_metrics_analyze.csv",
    )
    if os.path.isfile(secondary):
        return secondary

    # Fallback: search for any metrics CSV
    for root, _dirs, files in os.walk(output_dir):
        for fname in sorted(files):
            if "metrics" in fname.lower() and fname.endswith(".csv"):
                return os.path.join(root, fname)

    return None


# ---------------------------------------------------------------------------
# The invocation
# ---------------------------------------------------------------------------

# The design controls a caller may set, read back out of
# ``job_spec["parameters"]``. The names match the upstream flags and
# ``tools/boltzgen/__init__.py::_CONTROLS``, so nothing translates between
# the form field, the job_spec key and the command line.
_CONTROL_KEYS = (
    "alpha",
    "size_buckets",
    "inverse_fold_num_sequences",
    "step_scale",
    "noise_scale",
    # BoltzGen Turbo optimization controls (all have turbo defaults; overrideable per-job)
    "fast_mode",
    "no_subprocess",
    "use_kernels",
    "diffusion_batch_size",
    "design_sampling_steps",
    "folding_diffusion_samples",
    "folding_sampling_steps",
    "folding_recycling_steps",
)


def _design_controls(job_spec: dict) -> dict:
    """The optional design controls the caller set. ``{}`` on an ordinary submit."""
    params = job_spec.get("parameters") or {}
    return {k: params[k] for k in _CONTROL_KEYS if params.get(k) is not None}


def _parse_bool(val, default: bool) -> bool:
    """Coerce bool/int/string values cleanly so 'false'/'0'/'no' never stay truthy."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off", ""):
        return False
    raise ValueError(f"Cannot coerce {val!r} to bool")


def _normalize_use_kernels(val) -> str:
    """Normalize use_kernels to BoltzGen's CLI enum {'auto', 'true', 'false'}."""
    if val is None:
        return "true"
    if isinstance(val, bool):
        return "true" if val else "false"
    s = str(val).strip().lower()
    if s == "auto":
        return "auto"
    return "true" if _parse_bool(val, True) else "false"


def boltzgen_command(
    spec_path: str,
    output_dir: str,
    protocol: str,
    num_designs: int,
    budget: int,
    controls: dict | None = None,
) -> list[str]:
    """The full ``boltzgen run`` argv for one BoltzGen Turbo design run.

    One builder for both tiers, so the smoke run and the paid run cannot
    drift apart, and so a test can assert on the argv without running
    anything. With ``controls`` empty, this applies the validated BoltzGen
    Turbo defaults: ``--use_kernels true``, ``--no_subprocess``, A100-40GB
    ``--diffusion_batch_size``, ``matmul_precision=high`` on folding/inverse_folding,
    and ``fast_mode=True`` (``design sampling_steps=200``; ``folding`` &
    ``design_folding`` ``diffusion_samples=1, sampling_steps=50, recycling_steps=2``).
    Pass ``fast_mode=False`` in ``controls`` for lossless-only mode (keeps
    kernels, batching, ``--no_subprocess``, and ``matmul_precision=high``).

    ``num_designs`` is how many designs are GENERATED and ``budget`` how many
    survive BoltzGen's own diversity-optimised selection into
    ``final_ranked_designs/final_{budget}_designs/`` -- the directory
    ``find_design_files`` harvests. Upstream says so itself: ``--num_designs``
    is "Number of total designs to generate ... After generating 10,000
    designs we then filter down to --budget many designs in the filter step",
    and ``--budget`` is "How many designs should be in the final diversity
    optimized set" (boltzgen/cli/boltzgen.py in boltzgen 0.3.2). A payload
    that sets ``num_designs`` and omits ``budget`` is therefore billed for the
    whole generated population and handed ``main``'s default instead, which
    is 5 on the pilot tier.

    THERE IS NO SEED, AND ONE CANNOT BE PASSED. boltzgen 0.3.2 has no
    ``--seed`` flag, no seed key in the design-time configs
    (boltzgen/resources/config/design.yaml, inverse_fold.yaml) and no seeding
    call on the design path: the binder length is drawn with
    ``np.random.randint`` on numpy's global RNG
    (boltzgen/data/parse/schema.py:543) and the diffusion noise with plain
    ``torch.randn`` and no generator (boltzgen/model/modules/diffusion.py:555
    for the initial coordinates and :587 for each step's noise; no call in the
    package passes ``generator=``). The one seeding call in the package is
    in the FILTER step, pinned to a constant
    (``random_state: 0`` in boltzgen/resources/config/filtering.yaml, used at
    boltzgen/task/filter/filter.py:309 and :624), so the selection is already
    deterministic given the same candidates and only the generation is not.
    Repeat calls therefore differ, but by luck and unrecorded -- a BoltzGen
    design cannot be reproduced, and this is the parameter a caller looks for
    and will not find. ``--solublempnn_sampling_temperature`` is likewise not
    a flag in 0.3.2: the inverse-fold temperature is a Python default of 0.1
    (boltzgen/model/modules/inverse_fold.py:536) with no config key on the
    design path, so it is listed in the report as unreachable rather than
    forwarded.

    Everything above was read in the published boltzgen 0.3.2 wheel. The
    image installs boltzgen UNPINNED (docker/boltzgen_turbo/Dockerfile.modal),
    so the version actually running is whatever the last image build resolved,
    and this function records it in the job result rather than assuming it (see
    ``boltzgen_version``).
    """
    controls = controls or {}
    # ---- BoltzGen Turbo acceleration defaults (validated on L4/A100) ----
    use_kernels = _normalize_use_kernels(controls.get("use_kernels", "true"))
    no_subprocess = _parse_bool(controls.get("no_subprocess"), True)
    fast_mode = _parse_bool(controls.get("fast_mode"), True)

    n_designs = max(1, int(num_designs))
    if "diffusion_batch_size" in controls:
        diffusion_bs = max(1, min(n_designs, int(controls["diffusion_batch_size"])))
    else:
        # On A100-40GB, batch 20 designs per Pairformer trunk pass for large runs
        # and up to 10 for small runs (vs upstream default 1 for N<100, 10 for N>=100).
        diffusion_bs = min(n_designs, 20) if n_designs >= 20 else min(n_designs, 10)

    cmd = [
        "boltzgen", "run", spec_path,
        "--output", output_dir,
        "--protocol", protocol,
        "--num_designs", str(num_designs),
        "--budget", str(budget),
        "--devices", "1",
        "--use_kernels", use_kernels,
        "--diffusion_batch_size", str(diffusion_bs),
    ]
    if no_subprocess:
        cmd.append("--no_subprocess")

    # Precision overrides (lossless Tensor Core utilization on A100):
    # upstream fold.yaml and inverse_fold.yaml leave matmul_precision=null.
    # Keep inverse_folding at its default precision=32 (only ~4% of runtime,
    # and upstream explicitly disabled bf16-mixed in inverse_fold.yaml).
    design_overrides: list[str] = []
    fold_overrides: list[str] = ["matmul_precision=high"]
    dfold_overrides: list[str] = ["matmul_precision=high"]
    inv_overrides: list[str] = ["matmul_precision=high"]

    # Apply fast_mode defaults when enabled, and always honor explicit per-job overrides.
    if fast_mode or "design_sampling_steps" in controls:
        design_steps = int(controls.get("design_sampling_steps", 200))
        design_overrides.append(f"sampling_steps={design_steps}")
    if fast_mode or "folding_diffusion_samples" in controls:
        fold_samples = int(controls.get("folding_diffusion_samples", 1))
        fold_overrides.append(f"diffusion_samples={fold_samples}")
        dfold_overrides.append(f"diffusion_samples={fold_samples}")
    if fast_mode or "folding_sampling_steps" in controls:
        fold_steps = int(controls.get("folding_sampling_steps", 50))
        fold_overrides.append(f"sampling_steps={fold_steps}")
        dfold_overrides.append(f"sampling_steps={fold_steps}")
    if fast_mode or "folding_recycling_steps" in controls:
        fold_recycles = int(controls.get("folding_recycling_steps", 2))
        fold_overrides.append(f"recycling_steps={fold_recycles}")
        dfold_overrides.append(f"recycling_steps={fold_recycles}")

    if design_overrides:
        cmd.extend(["--config", "design", *design_overrides])
    if inv_overrides:
        cmd.extend(["--config", "inverse_folding", *inv_overrides])
    if fold_overrides:
        cmd.extend(["--config", "folding", *fold_overrides])
    if dfold_overrides:
        cmd.extend(["--config", "design_folding", *dfold_overrides])

    if "alpha" in controls:
        cmd.extend(["--alpha", str(controls["alpha"])])
    if "inverse_fold_num_sequences" in controls:
        cmd.extend([
            "--inverse_fold_num_sequences",
            str(int(controls["inverse_fold_num_sequences"])),
        ])
    for flag in ("step_scale", "noise_scale"):
        if flag in controls:
            cmd.extend([f"--{flag}", str(controls[flag])])
    if "size_buckets" in controls:
        # ``nargs="+"``: one flag, then one token per bucket. Each token is
        # "min-max:count" and was vetted at the hub boundary
        # (tools/boltzgen/__init__.py::_parse_size_buckets).
        cmd.append("--size_buckets")
        cmd.extend(str(controls["size_buckets"]).split())
    return cmd


def boltzgen_version() -> str:
    """What ``boltzgen --version`` reports in THIS container, or why not.

    docker/boltzgen_turbo/Dockerfile.modal installs boltzgen with no version
    constraint, so the model version a run used is not derivable from this
    repository at all and no BoltzGen design is reproducible even in principle. Stamping the
    version into the job result makes it a recorded fact per run instead.
    Best-effort by design: a failure here must never fail a paid run.
    """
    try:
        proc = subprocess.run(
            ["boltzgen", "--version"],
            capture_output=True, text=True, timeout=30,
        )
        return (proc.stdout or proc.stderr or "").strip() or "no version string"
    except Exception as exc:  # pragma: no cover - defensive
        return f"unavailable: {exc}"


def find_design_files(output_dir: str, budget: int) -> list[str]:
    """Locate designed CIF files in the BoltzGen output directory.

    BoltzGen writes ranked designs to:
      final_ranked_designs/final_{budget}_designs/rank{N}_{spec_id}.cif

    There's also an ``intermediate_ranked_{K}_designs`` sibling (K == the
    intermediate trajectory count, e.g. 10, not the budget). We prefer the
    final_{budget}_designs directory because those are the post-refold
    ranked outputs.

    Args:
        output_dir: BoltzGen output directory.
        budget: The --budget value used (determines subdirectory name).

    Returns:
        Sorted list of paths to design structure files (excluding the
        before_refolding/ subdir).
    """
    parent = os.path.join(output_dir, "final_ranked_designs")
    ranked_dir: str | None = None

    # Preferred: final_{budget}_designs
    candidate = os.path.join(parent, f"final_{budget}_designs")
    if os.path.isdir(candidate):
        ranked_dir = candidate

    # Fallback: any final_*_designs (BoltzGen may round/adjust the count)
    if ranked_dir is None and os.path.isdir(parent):
        for d in sorted(os.listdir(parent)):
            if d.startswith("final_") and d.endswith("_designs"):
                candidate = os.path.join(parent, d)
                if os.path.isdir(candidate):
                    ranked_dir = candidate
                    break

    # Fallback: intermediate_ranked_*_designs
    if ranked_dir is None and os.path.isdir(parent):
        for d in sorted(os.listdir(parent)):
            if d.startswith("intermediate_ranked_") and d.endswith("_designs"):
                candidate = os.path.join(parent, d)
                if os.path.isdir(candidate):
                    ranked_dir = candidate
                    break

    # Last resort: parent directory itself
    if ranked_dir is None:
        ranked_dir = parent if os.path.isdir(parent) else output_dir

    design_files = []
    for root, _dirs, files in os.walk(ranked_dir):
        # Skip the pre-refold staging directory — we want the final structures.
        if "before_refolding" in os.path.relpath(root, ranked_dir).split(os.sep):
            continue
        for fname in sorted(files):
            if fname.endswith((".cif", ".pdb")):
                design_files.append(os.path.join(root, fname))

    return sorted(design_files)


def _safe_float(value: str, default: float) -> float:
    """Parse a float from a CSV value, returning default on failure."""
    if not value or not value.strip():
        return default
    try:
        parsed = float(value)
        if parsed != parsed:  # NaN check
            return default
        return parsed
    except (ValueError, TypeError):
        return default


def _first_present(row: dict, keys: list[str]) -> tuple[str | None, str | None]:
    """Return the first (key, value) in ``keys`` that ``row`` has non-empty.

    ``(None, None)`` when none matched. Replaces three copies of the same
    for/if/break, and hands back the KEY so the caller can log which column a
    number actually came from.
    """
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return key, row[key]
    return None, None


def parse_metrics_csv(csv_path: str) -> list[dict]:
    """Parse the BoltzGen metrics CSV into a list of scored designs.

    BoltzGen aggregate_metrics_analyze.csv columns include:
      id, file_name, designed_sequence, ...,
      native_rmsd, native_rmsd_bb, native_rmsd_refolded, native_rmsd_bb_refolded,
      designfolding-bb_rmsd, bb_rmsd, iptm, ptm, design_iptm, complex_plddt, ...

    The CSV carries two families of the same metric names: bare ones, measured
    on the generated complex with the target supplied, and `designfolding-*`
    ones, measured on the refold — which folds the DESIGN ALONE. Both pLDDT and
    RMSD come from the refold family, so the binder is what they describe;
    ipTM has no refold-family value that means anything (the design-alone fold
    has no interface, so all seven of its numeric ipTM columns are 0.0) and comes
    from the bare family, narrowest mask first: design_to_target_iptm, then
    design_iptm, then the complex-wide iptm.

    Multiplies pLDDT by 100 if it looks normalized (BoltzGen emits it in [0,1]).

    Returns:
        List of dicts with design_name and scores.
    """
    # BoltzGen metrics value order of preference for each canonical score key.
    # IMPORTANT: For de novo binder design (no native binder reference) BoltzGen
    # ships the `native_rmsd_*` columns as 0.0, not NaN — so they MUST come
    # AFTER the actual refolding self-RMSD columns or every binder shows
    # RMSD=0.00. The "Refolding RMSD" UI label refers to a structure-vs-
    # refolded-from-sequence comparison, which lives in `designfolding-bb_rmsd`
    # and `bb_rmsd`, not in any `native_rmsd_*`.
    RMSD_KEYS = [
        "designfolding-bb_rmsd", "bb_rmsd",
        "refolding_rmsd",
        "native_rmsd_bb_refolded", "native_rmsd_refolded",
        "native_rmsd_bb", "native_rmsd",
        "rmsd", "RMSD", "design_rmsd", "ca_rmsd",
    ]
    # IMPORTANT: `design_iptm` FIRST. It is the binder-to-target interface;
    # bare `iptm` is the complex-wide value, and the two stop being the same
    # number as soon as the target has more than one chain: bare `iptm` is
    # averaged over EVERY chain pair, so a real crystal dimer's own
    # chain-chain interface is folded into it almost independently of binder
    # quality. (An older note here called it "a max over residues" and put the
    # dimer interface at "~0.9". Do not repeat either: four OTHER pipeline
    # files in this repo say averaged-over-every-pair — bindcraft, rfdiffusion,
    # pxdesign, rfantibody — and measured across the 29 Fel d 1 cofolds the
    # target's own A:B pair spans 0.185-0.930, mean 0.555, a wide range rather
    # than a constant. docs/MULTI-CHAIN-TARGETS.md is corrected to match.) `design_iptm` sat
    # FOURTH here, so `iptm` always won and the per-pair value was never read
    # on any run. Sibling wrappers already carry the warning without the fix:
    # docker/pxdesign/run_pipeline.py calls it "~2x high on a dimeric target",
    # and tools-hub's tools/*/run_pipeline.py comments record it as "lost on
    # 460 BoltzGen designs".
    #
    # Not cosmetic. The parsed value is the RANKING key on both paths, and on
    # the smoke/mini_pilot path it decides which designs SHIP: ``run_smoke_tier``
    # serves both tiers, sorts on it and then truncates
    # (``scored = scored[:num_designs]``, the only such slice in this file), so
    # a design ranked out is not returned at all. ``filter_and_rank`` sorts without
    # truncating, so there it sets order only. Neither sets filter_status any
    # more — see IPTM_THRESHOLD; that leg is gone.
    # Pinned by backend/tests/pdb/test_boltzgen_metrics_csv.py.
    #
    # `design_to_target_iptm` is preferred over `design_iptm` where present.
    # Upstream computes three ipTM variants differing ONLY in the token-pair
    # mask (boltzgen/model/layers/confidence_utils.py::compute_ptms):
    #
    #   iptm                   every pair with asym_id[i] != asym_id[j]
    #   design_iptm            is_chain_design_token (x) is_target_token
    #   design_to_target_iptm  is_design_token       (x) is_target_token
    #
    # On a binder plus a SINGLE-chain target the first two select the same
    # set — every cross-chain pair IS a binder-target pair — which is why
    # this reordering is a no-op on single-chain runs. (IPTM_THRESHOLD is no
    # longer a gate leg either way.) They diverge only once the target has more
    # than one chain. The last two diverge for a different reason: `design_iptm`
    # scores the whole design CHAIN against the target, so a FIXED scaffold
    # residue in the binder is averaged into the interface number, while
    # `design_to_target_iptm` scores only the tokens actually being designed.
    # Identical for the fully de-novo binders this wrapper builds today;
    # correct in advance of partial design. Upstream ranks on it itself
    # (analyze_utils.get_best_folding_sample: 0.8 * design_to_target_iptm +
    # 0.2 * design_ptm). If the column is absent the loop falls through, so
    # the extra key costs nothing where it does not apply.
    IPTM_KEYS = [
        "design_to_target_iptm",
        "design_iptm",
        "iptm", "ipTM", "iPTM", "protein_iptm",
        "interface_ptm", "iptm_score",
    ]
    # IMPORTANT: `designfolding-complex_plddt` FIRST, for the same reason
    # RMSD_KEYS puts `designfolding-bb_rmsd` first — and it was the ONE key in
    # this function that did not follow that rule.
    #
    # The `designfolding-*` fold contains the design and nothing else (see
    # IPTM_THRESHOLD), so ITS "complex" pLDDT is the binder's own pLDDT. That is
    # the quantity PLDDT_THRESHOLD=80 means: the Bennett-style bar is on the
    # binder, not on a system that is 80% target.
    #
    # Bare `complex_plddt` is the whole conditioned complex, so the supplied
    # target dominates it and its range collapses. Measured on a 100-design
    # 2EJN run:
    #
    #   complex_plddt                54.5 - 66.1   ->   0/100 could ever hit 80
    #   designfolding-complex_plddt  44.3 - 87.7   ->  11/100 clear 80
    #
    # So this was the second structurally-unreachable leg of the same gate: not
    # merely a worse number, a number with no overlap with its own threshold.
    # Same failure as proteina reading the AfDesign LOSS column for pLDDT and
    # Scout reading the wrong DSSP tuple index — a real value, wrong quantity,
    # then compared against a bar calibrated for the right one.
    PLDDT_KEYS = [
        "designfolding-complex_plddt", "designfolding-complex_iplddt",
        "complex_plddt", "complex_iplddt",
        "pLDDT", "plddt", "mean_plddt", "binder_plddt", "avg_plddt",
    ]

    results = []
    resolved: dict[str, set] = {}
    with open(csv_path, newline="") as fh:
        reader = csv.DictReader(fh)
        columns = reader.fieldnames or []
        logger.info("Metrics CSV columns (%d): first20=%s", len(columns), columns[:20])

        for row in reader:
            # Design name: use file_name (BoltzGen's canonical key), else id.
            name_raw = (
                row.get("file_name")
                or row.get("design_name")
                or row.get("design")
                or row.get("name")
                or row.get("id")
                or row.get("sample")
                or "unknown"
            )
            design_name = Path(str(name_raw)).stem

            scores: dict = {}

            rmsd_key, rmsd_raw = _first_present(row, RMSD_KEYS)
            if rmsd_key:
                scores["refolding_rmsd"] = _safe_float(rmsd_raw, 99.0)

            iptm_key, iptm_raw = _first_present(row, IPTM_KEYS)
            if iptm_key:
                scores["ipTM"] = _safe_float(iptm_raw, 0.0)

            plddt_key, plddt_raw = _first_present(row, PLDDT_KEYS)
            if plddt_key:
                val = _safe_float(plddt_raw, 0.0)
                # BoltzGen emits complex_plddt in [0,1]; rescale to 0..100.
                if 0.0 <= val <= 1.0:
                    val = val * 100.0
                scores["pLDDT"] = round(val, 2)

            for metric, key in (("refolding_rmsd", rmsd_key),
                                ("ipTM", iptm_key), ("pLDDT", plddt_key)):
                resolved.setdefault(metric, set()).add(key)

            results.append({
                "design_name": design_name,
                "scores": scores,
            })

    # WHICH COLUMN EACH NUMBER CAME FROM, in the run log. Three separate
    # incidents in this codebase — proteina's pLDDT off the AfDesign loss
    # column, Scout's DSSP tuple index, and this file's own ipTM — were all
    # invisible in the logs because only the VALUE was ever recorded, and a
    # wrong-column value looks exactly like a right-column one. It costs a line.
    #
    # A set per metric, not a single key, because the fallback is evaluated per
    # ROW: if a preferred column is blank on some designs the loop falls through
    # to a different one for those rows only, and a table whose ipTM column is
    # two different quantities is worse than one that is uniformly the wrong
    # quantity. More than one entry here means exactly that happened.
    for metric, keys in sorted(resolved.items()):
        names = sorted(k or "<none>" for k in keys)
        if len(names) > 1:
            logger.warning(
                "%s resolved to MORE THAN ONE column across rows (%s) — these "
                "are different quantities in one table", metric, ", ".join(names),
            )
        else:
            logger.info("%s <- column %s", metric, names[0])

    # AND SAY SO WHEN THE FALLBACK PUTS THE GATE BACK OUT OF REACH. The image
    # pip-installs boltzgen UNPINNED, so a build that stops emitting
    # `designfolding-complex_plddt` drops pLDDT onto the whole-complex column
    # the target dominates — 54.5-66.1 on the audited run, against a bar of 80.
    # That is the exact state this file was in, and it would come back silently:
    # the fallback is doing its job, the numbers look like pLDDTs, and every
    # design goes back to "below threshold" with nothing in the log to say why.
    plddt_cols = resolved.get("pLDDT") or set()
    if plddt_cols and not any(
        (c or "").startswith("designfolding-") for c in plddt_cols
    ):
        logger.warning(
            "pLDDT fell back to %s, which covers the whole complex and is "
            "dominated by the supplied target — PLDDT_THRESHOLD=%.0f is "
            "calibrated on the binder's own pLDDT and may be unreachable on "
            "this column. Check whether this BoltzGen build still emits "
            "designfolding-complex_plddt.",
            ", ".join(sorted(c or "<none>" for c in plddt_cols)),
            PLDDT_THRESHOLD,
        )

    logger.info("Parsed %d designs from metrics CSV", len(results))
    return results


def filter_and_rank(designs: list[dict]) -> list[dict]:
    """Label every design with filter_status and rank by ipTM.

    A bad result is still a result: every design from the metrics CSV is
    kept and tagged "pass" or "below threshold" so the UI can show all of
    them. The in silico thresholds drive a label, not a gate. Boltzgen has
    no PAE column so i_pAE is not part of the label decision, and ipTM is
    not either — see IPTM_THRESHOLD for why the 0.70 cofold bar does not
    describe the quantity this run produces.

    Ranking still uses ipTM. It is the only interface-shaped signal in the
    CSV and upstream ranks on it as well; it is just not evidence that a
    design passes.
    """
    pass_count = 0
    for design in designs:
        scores = design["scores"]
        scores["filter_status"] = label_filter_status(scores)
        if scores["filter_status"] == "pass":
            pass_count += 1

    ranked = list(designs)
    ranked.sort(key=lambda x: x["scores"].get("ipTM", 0.0), reverse=True)

    logger.info(
        "Labeling: %d / %d pass (pLDDT>=%.0f, RMSD<=%.1f; ipTM reported and "
        "ranked on, not gated); all designs emitted with filter_status label",
        pass_count, len(designs),
        PLDDT_THRESHOLD, RMSD_THRESHOLD,
    )
    return ranked


def check_ubiquitin_risk(design_files: list[str]) -> list[str]:
    """Check for designs in the 73-76 amino acid range (ubiquitin-like).

    BoltzGen can produce designs that resemble ubiquitin in this length range.
    Returns a list of warning strings for any suspicious designs.
    """
    warnings = []
    for fpath in design_files:
        try:
            import gemmi
            structure = gemmi.read_structure(fpath)
            for model in structure:
                for chain in model:
                    n_res = sum(1 for _ in chain)
                    if 73 <= n_res <= 76:
                        warnings.append(
                            f"{Path(fpath).name} chain {chain.name}: {n_res} residues "
                            f"(ubiquitin-like length — BLAST-check recommended)"
                        )
        except Exception:
            continue
    return warnings


def write_output_metrics_csv(csv_path: str, candidates: list[dict]) -> None:
    """Write a standardized metrics CSV for upload to Kendrew."""
    with open(csv_path, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "rank", "design_name", "ipTM", "pLDDT", "refolding_rmsd",
        ])
        for candidate in candidates:
            scores = candidate["scores"]
            writer.writerow([
                candidate["rank"],
                candidate["design_name"],
                scores.get("ipTM", ""),
                scores.get("pLDDT", ""),
                scores.get("refolding_rmsd", ""),
            ])


# ===========================================================================
# Raw output capture
# ===========================================================================

def archive_work_dir(work_dir: str, dest: str = RAW_ARCHIVE_PATH) -> None:
    """Tar the COMPLETE work dir to ``dest``. Best-effort: never raises.

    A container must not decide which fields are worth keeping. parse_metrics_csv
    below reads 3 numbers (ipTM, pLDDT, refolding RMSD) out of the ~190 columns of
    aggregate_metrics_analyze.csv, and the upload path ships only the designs that
    both scored AND matched a structure file on disk. The intermediate trajectories,
    the per-design npz, the resolved config, the pre-refold poses and every unread
    column die with the container, recoverable only by paying for the GPU again.
    That is how ``design_iptm`` (the real binder->target interface) was lost behind
    ``iptm`` (averaged over every chain pair) on 460 designs across two campaigns.
    Decide LOCALLY, where re-parsing is free.

    This is deliberately NOT gated on candidates, on exit status, or on
    filenames_to_upload. A run that parses to zero candidates uploads nothing today
    and is exactly the run whose tree you need; likewise a crash. Hence the call
    site is the ``finally``, immediately before the rmtree.

    Failure to archive must never break the run: a job that died before writing
    output is when diagnostics matter most, so problems are logged, not raised.
    """
    stage_dir = None
    try:
        if not os.path.isdir(work_dir):
            logger.warning(
                "Raw capture: work dir %s does not exist; nothing to archive",
                work_dir,
            )
            return

        # The tar must never be written inside the tree it archives, or it tars
        # itself. dest defaults to /tmp/raw_archive.tgz and work_dir is a
        # /tmp/boltzgen_*/ mkdtemp, so this cannot trip today — but the guard is
        # cheap and a caller passing a dest under work_dir would otherwise
        # produce a corrupt archive silently.
        work_abs = os.path.abspath(work_dir)
        dest_abs = os.path.abspath(dest)
        if dest_abs == work_abs or dest_abs.startswith(work_abs + os.sep):
            logger.error(
                "Raw capture: refusing to write archive %s inside the tree it "
                "archives (%s)", dest_abs, work_abs,
            )
            return

        # Stage in a FRESH mkdtemp (which cannot be inside an already-existing
        # work_dir) and move into place, so dest is never a half-written tar.
        # Stream to a file rather than io.BytesIO: ~1x peak RSS instead of ~3-4x,
        # which matters on a multi-hundred-MB BoltzGen output tree.
        stage_dir = tempfile.mkdtemp(prefix="rawtar_")
        staged = os.path.join(stage_dir, "raw_archive.tgz")
        with tarfile.open(staged, "w:gz") as tf:
            tf.add(work_abs, arcname=os.path.basename(work_abs.rstrip(os.sep)) or "work")
        shutil.move(staged, dest_abs)
        logger.info(
            "Raw capture: archived %s -> %s (%d bytes)",
            work_abs, dest_abs, os.path.getsize(dest_abs),
        )
    except Exception as exc:  # noqa: BLE001 — capture is best-effort by design
        logger.warning(
            "Raw capture failed (non-fatal): %s: %s", type(exc).__name__, exc,
        )
    finally:
        if stage_dir and os.path.isdir(stage_dir):
            shutil.rmtree(stage_dir, ignore_errors=True)


# ===========================================================================
# Main pipeline
# ===========================================================================

def main():
    """Run the BoltzGen pipeline: download -> CIF convert -> design -> parse -> upload -> webhook."""
    startup_check()

    # Read configuration from environment
    job_payload_str = os.environ.get("JOB_PAYLOAD")
    webhook_url = os.environ.get("WEBHOOK_URL", "")
    job_id = os.environ.get("JOB_ID", "unknown")
    job_token = os.environ.get("JOB_TOKEN", "")
    pod_id = os.environ.get("RUNPOD_POD_ID", os.environ.get("POD_ID", "unknown"))

    if not job_payload_str:
        logger.error("JOB_PAYLOAD environment variable not set")
        sys.exit(1)

    job_payload = json.loads(job_payload_str)

    # Validate the payload against the shared contract module mounted at
    # /opt/contracts by the Modal image build. On import or validation
    # failure, write a preflight marker and exit non-zero so the wrapper
    # surfaces a clear contract error rather than a downstream KeyError.
    sys.path.insert(0, "/opt")
    try:
        from contracts.rpc import ToolPayload
        _validated = ToolPayload.model_validate(job_payload)
    except Exception as _e:
        import time as _time
        print(f"[contract] payload validation failed: {_e}", flush=True)
        try:
            with open("/tmp/preflight_failure.json", "w") as _f:
                json.dump({"error": "payload_validation_failed", "detail": str(_e), "ts": _time.time()}, _f)
        except Exception:
            pass
        sys.exit(1)

    # ---- Smoke / mini_pilot tier: bypass webhook+upload, write to
    #      /tmp/smoke_results.json. See docs/SMOKE-TEST-SPEC.md. ----
    tier = job_payload.get("tier", "")
    if tier in ("smoke", "mini_pilot"):
        preflight(job_payload)
        smoke_start = time.time()
        work_dir = tempfile.mkdtemp(prefix="boltzgen_smoke_")
        try:
            result = run_smoke_tier(
                tier, work_dir,
                job_spec_override=job_payload.get("job_spec") or {},
                input_url=(job_payload.get("input_pdb_url") or ""),
            )
            if isinstance(result, dict):
                result.setdefault("provider_job_id", os.environ.get("JOB_ID", ""))
                result.setdefault("runtime_seconds", int(time.time() - smoke_start))
            with open(SMOKE_RESULTS_PATH, "w") as fh:
                json.dump(result, fh)
            logger.info(
                "Smoke tier %s: status=%s gpu_seconds=%s",
                tier, result.get("status"), result.get("gpu_seconds"),
            )
            if result.get("status") != "COMPLETED":
                sys.exit(1)
            return
        except Exception as exc:
            safe_exc = _redact_text(str(exc))
            logger.error(
                "smoke tier crashed: %s\n%s",
                safe_exc,
                _redact_text(traceback.format_exc()),
            )
            _write_smoke_failure(
                "unhandled",
                "run_smoke_tier",
                safe_exc,
                runtime_seconds=int(time.time() - smoke_start),
            )
            sys.exit(1)
        finally:
            # Archive BEFORE the rmtree destroys the tree. Covers the clean
            # return, every FAILED-dict return inside run_smoke_tier, and the
            # sys.exit(1) paths (SystemExit still unwinds through here).
            archive_work_dir(work_dir)
            shutil.rmtree(work_dir, ignore_errors=True)

    # ---- Legacy webhook path ----
    job_spec = job_payload["job_spec"]
    input_url = job_payload["input_presigned_url"]
    upload_endpoint = job_payload.get("upload_urls_endpoint", "")

    # Extract BoltzGen-specific config from job_spec parameters.
    # The backend may (a) pre-build yaml_spec in parameters, or (b) dispatch a
    # raw JobSpec and expect the container to build it from target_chain +
    # hotspot_residues + binder_length. Support both.
    params = job_spec.get("parameters", {})
    yaml_spec = params.get("yaml_spec") or {}
    protocol = params.get("protocol", "protein-anything")
    # Defensive preflight: reject unknown --protocol values before
    # spinning up Boltz-2 so a typo cannot burn ~$0.50+ of GPU time
    # before the CLI fails out. Mirrors the upstream
    # boltzgen run --protocol choices.
    ALLOWED_PROTOCOLS = {
        "protein-anything",
        "peptide-anything",
        "protein-small_molecule",
        "nanobody-anything",
        "antibody-anything",
    }
    if protocol not in ALLOWED_PROTOCOLS:
        logger.error("Unknown protocol %r; must be one of %s", protocol, sorted(ALLOWED_PROTOCOLS))
        post_webhook(webhook_url, job_id, pod_id, {
            "error": f"Unknown protocol '{protocol}'. Allowed: {sorted(ALLOWED_PROTOCOLS)}",
        })
        return
    num_designs = params.get("num_designs", 10000)
    # Pilot tier clamps budget to 5; honour it container-side as well.
    # tier is read from job_payload (line ~1296), not job_spec — the wrapper
    # keys (job_tier/tier) sit at the payload level, not inside job_spec.
    default_budget = 5 if tier == "pilot" else 60
    budget = params.get("budget", default_budget)

    pipeline_start = time.time()
    work_dir = tempfile.mkdtemp(prefix="boltzgen_job_")
    output_dir = os.path.join(work_dir, "output")
    os.makedirs(output_dir, exist_ok=True)

    # Determine input file extension from URL or default to .pdb
    input_ext = ".pdb"
    input_url_path = urlparse(input_url).path.lower()
    if input_url_path.endswith((".cif", ".mmcif")):
        input_ext = ".cif"
    target_input = os.path.join(work_dir, f"target_input{input_ext}")

    try:
        # ----- Stage 1: Download input -----
        send_heartbeat(webhook_url, job_id, "Downloading input", 0, budget)
        download_input(input_url, target_input)

        # ----- Stage 2: Convert to CIF and re-index -----
        send_heartbeat(webhook_url, job_id, "Preparing CIF", 0, budget)
        try:
            target_chain = job_spec.get("target_chain", "A")
            target_cif, renumber_map = ensure_cif(
                target_input, work_dir, target_chain=target_chain,
            )
        except Exception as exc:
            safe_exc = _redact_text(str(exc))
            logger.error("CIF conversion failed: %s", safe_exc)
            elapsed_s = int(time.time() - pipeline_start)
            post_webhook(webhook_url, job_id, pod_id, {
                "error": f"CIF conversion failed: {safe_exc}",
                "runtime_seconds": elapsed_s,
                "runtime_minutes": round(elapsed_s / 60.0, 2),
            })
            return

        # ----- Stage 3: Write YAML spec -----
        # Backend's dispatcher currently sends the raw JobSpec without calling
        # BoltzGenPipeline.generate_config(), so parameters.yaml_spec is often
        # empty. Build it here from target_chain + hotspot_residues in that case.
        if not yaml_spec.get("entities"):
            logger.info(
                "yaml_spec has no entities; constructing from JobSpec "
                "(target_chain=%s, hotspots=%s)",
                job_spec.get("target_chain", "A"),
                job_spec.get("hotspot_residues", []),
            )
            yaml_spec = build_yaml_spec(
                job_spec, target_cif, renumber_map=renumber_map,
            )

        if not yaml_spec.get("entities"):
            logger.error("yaml_spec must contain at least one entity")
            elapsed_s = int(time.time() - pipeline_start)
            post_webhook(webhook_url, job_id, pod_id, {
                "error": "Invalid yaml_spec: no entities defined",
                "runtime_seconds": elapsed_s,
                "runtime_minutes": round(elapsed_s / 60.0, 2),
            })
            return

        spec_path = write_yaml_spec(yaml_spec, target_cif, work_dir)

        # ----- Stage 4: Run BoltzGen -----
        # BoltzGen's generation + refolding runs as a single long subprocess
        # (15-45 min). Without a sidecar heartbeat the backend's
        # STALE_HEARTBEAT_SECONDS (1800s = 30min) cron reaps the job
        # mid-run. Fire a keepalive heartbeat every 5 min.
        send_heartbeat(webhook_url, job_id, "Running BoltzGen", 0, budget)
        logger.info("=== Running BoltzGen design ===")

        cmd = boltzgen_command(
            spec_path, output_dir, protocol, num_designs, budget,
            controls=_design_controls(job_spec),
        )

        # Reserve 30 min for pre/post-processing; rest for BoltzGen
        boltzgen_timeout = max(6600, 7200 - 1800)
        heartbeat_stop = threading.Event()

        def _keepalive() -> None:
            while not heartbeat_stop.wait(300):  # 5 min
                try:
                    send_heartbeat(
                        webhook_url, job_id,
                        "Running BoltzGen", 0, budget,
                    )
                except Exception as exc:  # pragma: no cover - best-effort
                    logger.warning("keepalive heartbeat failed: %s", exc)

        keepalive_thread = threading.Thread(target=_keepalive, daemon=True)
        keepalive_thread.start()
        # A timeout or a nonzero exit leaves whatever BoltzGen already wrote
        # under output_dir on the container's disk. Record the failure and
        # fall through to the parse/upload code below rather than returning,
        # so those designs are uploaded instead of discarded. run_command
        # raises
        # TimeoutExpired for the timeout (it hands timeout= to
        # subprocess.run, :758) and RuntimeError for a nonzero exit (:771).
        early_failure: dict | None = None
        try:
            run_command(cmd, timeout=boltzgen_timeout, cwd=work_dir)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            logger.error("BoltzGen failed: %s", exc)
            early_failure = {"error": f"BoltzGen failed: {exc}"}
        finally:
            heartbeat_stop.set()

        if not early_failure:
            send_heartbeat(webhook_url, job_id, "BoltzGen complete", budget, budget)

        # ----- Log output tree for debugging -----
        for root, dirs, files in os.walk(output_dir):
            rel_root = os.path.relpath(root, output_dir)
            for fname in files:
                logger.info("Output file: %s/%s", rel_root, fname)

        # ----- Stage 5: Parse metrics CSV -----
        logger.info("=== Parsing BoltzGen output ===")
        metrics_csv_path = find_metrics_csv(output_dir)
        if not metrics_csv_path:
            logger.error("No metrics CSV found in BoltzGen output")
            elapsed_s = int(time.time() - pipeline_start)
            fail_payload = dict(early_failure) if early_failure else {
                "error": "BoltzGen produced no metrics CSV",
            }
            fail_payload.setdefault("runtime_seconds", elapsed_s)
            fail_payload.setdefault("runtime_minutes", round(elapsed_s / 60.0, 2))
            post_webhook(webhook_url, job_id, pod_id, fail_payload)
            return

        logger.info("Found metrics CSV: %s", metrics_csv_path)
        all_designs = parse_metrics_csv(metrics_csv_path)

        if not all_designs:
            logger.error("Metrics CSV contained no designs")
            elapsed_s = int(time.time() - pipeline_start)
            fail_payload = dict(early_failure) if early_failure else {
                "error": "BoltzGen metrics CSV was empty",
            }
            fail_payload.setdefault("runtime_seconds", elapsed_s)
            fail_payload.setdefault("runtime_minutes", round(elapsed_s / 60.0, 2))
            post_webhook(webhook_url, job_id, pod_id, fail_payload)
            return

        # ----- Build structure file map. BoltzGen only writes CIFs for its
        # own internally-ranked final_5_designs/, so the per-design loop
        # below silently skips any scored design without a matching file
        # on disk (the tools-hub UI cannot render a candidate without a
        # CIF/PDB).
        design_files = find_design_files(output_dir, budget)

        # Build a lookup from design name stem to file path
        design_file_map = {}
        for fpath in design_files:
            stem = Path(fpath).stem
            design_file_map[stem] = fpath
            # Also map without common prefixes/suffixes for fuzzy matching
            for prefix in ["design_", "ranked_", "sample_"]:
                if stem.startswith(prefix):
                    design_file_map[stem[len(prefix):]] = fpath

        # ----- Label and rank -----
        # filter_and_rank now keeps every scored design and tags it with
        # filter_status. Designs without a structure file on disk are
        # still dropped in the per-design loop below because the tools-hub
        # UI cannot render a candidate without a CIF/PDB; that is a
        # transport constraint, not a quality gate.
        passing = filter_and_rank(all_designs)

        # ----- Prepare upload list -----
        # rank_idx is the index into `passing`, but designs without a matching
        # structure file get skipped — so we can't use rank_idx for the
        # candidate rank or we end up with gaps (e.g. rank=5 for the only
        # surviving candidate). Use a separate counter that only advances
        # when we actually keep a design.
        candidates = []
        filenames_to_upload = []
        emitted_rank = 0

        for design in passing:
            design_name = design["design_name"]

            # Try exact match, then fuzzy match
            design_file = design_file_map.get(design_name)
            if not design_file:
                # Try matching just the numeric suffix
                for key, fpath in design_file_map.items():
                    if design_name in key or key in design_name:
                        design_file = fpath
                        break

            if not design_file:
                logger.warning(
                    "No structure file found for design %s (available: %s), skipping",
                    design_name, list(design_file_map.keys())[:10],
                )
                continue

            emitted_rank += 1
            rank = emitted_rank

            ext = Path(design_file).suffix  # .cif or .pdb
            upload_filename = f"design_{rank:03d}{ext}"
            filenames_to_upload.append(upload_filename)

            # pdb_key MUST share basename with upload_filename so the
            # web service's resolver finds the Storage object at
            # {user}/{job}/designs/<basename>. design_name diverges
            # from upload_filename and would 404 the resolver. The
            # contracts module (/opt/contracts/rpc.py) defines the
            # upload-URL exchange shape consumed by the web service.
            candidates.append({
                "rank": rank,
                "design_name": design_name,
                "pdb_key": f"designs/{upload_filename}",
                "scores": design["scores"],
                "local_file": design_file,
                "upload_filename": upload_filename,
            })

            # Emit per-candidate heartbeat for live UI streaming. boltzgen
            # parses only ipTM / pLDDT / refolding_rmsd from its metrics
            # CSV, so i_pae is null. filter_status comes from the score
            # row (pilot fallback stamps "below threshold"); designs that
            # cleared filter_and_rank default to "pass".
            try:
                scores_d = design.get("scores", {}) or {}
                iptm_v = scores_d.get("ipTM", scores_d.get("iptm"))
                plddt_v = scores_d.get("pLDDT", scores_d.get("plddt"))
                ipae_v = scores_d.get("i_pAE", scores_d.get("ipae"))
                fstatus = scores_d.get("filter_status") or "pass"
                new_cand = {
                    "rank": rank,
                    "pdb_key": upload_filename,
                    "iptm": round(float(iptm_v), 4) if isinstance(iptm_v, (int, float)) else None,
                    "plddt": round(float(plddt_v), 4) if isinstance(plddt_v, (int, float)) else None,
                    "i_pae": round(float(ipae_v), 4) if isinstance(ipae_v, (int, float)) else None,
                    "filter_status": fstatus,
                }
            except Exception as exc:
                logger.debug("Failed to build new_candidate: %s", exc)
                new_cand = None
            if webhook_url and job_id:
                send_heartbeat(
                    webhook_url, job_id, "Ranking candidates",
                    rank, len(passing),
                    new_candidate=new_cand,
                )

        if filenames_to_upload:
            filenames_to_upload.append("metrics.csv")

        # ----- Upload outputs -----
        send_heartbeat(
            webhook_url, job_id, "Uploading results",
            len(candidates), len(candidates),
        )

        upload_urls = {}
        url_exchange_error = None
        if upload_endpoint and job_token and filenames_to_upload:
            try:
                upload_urls = request_upload_urls(
                    upload_endpoint, job_token, filenames_to_upload,
                )
            except RuntimeError as exc:
                logger.error("Failed to get upload URLs: %s", exc)
                url_exchange_error = str(exc)

        failed_uploads = []
        if filenames_to_upload and not upload_urls:
            # The URL exchange yielded nothing, so every `if upload_filename in upload_urls` below is
            # False: nothing uploads, work_dir is rmtree'd in the finally, and the job STILL posts a
            # success webhook. An entire multi-hour GPU run disappears while the UI says COMPLETED.
            # failed_uploads already exists, is already surfaced to tools-hub via result_payload, and
            # already makes _slim_result_for_persist KEEP the inline b64 structures rather than drop
            # them as "already in Storage". Telling it the truth is enough to make the existing
            # machinery behave correctly - the bug was only ever the silence.
            logger.error(
                "Upload URL exchange yielded no URLs (%s); marking all %d artifact(s) as failed "
                "so the run is not reported as a clean success",
                url_exchange_error or "empty response", len(filenames_to_upload),
            )
            failed_uploads.extend(filenames_to_upload)
        for candidate in candidates:
            upload_filename = candidate["upload_filename"]
            local_file = candidate["local_file"]
            if upload_filename in upload_urls and os.path.exists(local_file):
                try:
                    upload_output(upload_urls[upload_filename], local_file)
                except RuntimeError as exc:
                    logger.warning(
                        "Failed to upload %s: %s", upload_filename, exc,
                    )
                    failed_uploads.append(upload_filename)

        # ----- Upload metrics CSV -----
        if candidates:
            output_csv_path = os.path.join(work_dir, "metrics.csv")
            write_output_metrics_csv(output_csv_path, candidates)
            if "metrics.csv" in upload_urls:
                try:
                    upload_output(upload_urls["metrics.csv"], output_csv_path)
                except RuntimeError as exc:
                    logger.warning("Failed to upload metrics CSV: %s", exc)
                    # This exact upload dying silently (HTTP 400, Supabase MIME allowlist) is what
                    # cost axin-apc its refolding-RMSD metrics. Surface it rather than swallow it.
                    failed_uploads.append("metrics.csv")

        elapsed_minutes = (time.time() - pipeline_start) / 60.0
        logger.info(
            "Pipeline complete: %d candidates in %.1f minutes",
            len(candidates), elapsed_minutes,
        )

        # ----- Check for ubiquitin-risk designs -----
        ubi_warnings = check_ubiquitin_risk(
            [c["local_file"] for c in candidates if os.path.exists(c["local_file"])]
        )
        if ubi_warnings:
            logger.warning("Ubiquitin-risk designs detected: %s", ubi_warnings)

        # ----- POST results to webhook -----
        next_steps = (
            "Recommend experimental validation: SPR or BLI binding assay "
            "for top candidates, followed by counter-screen for specificity. "
            "Consider yeast display library construction for affinity maturation "
            "of the best hits."
        )
        if ubi_warnings:
            next_steps += (
                " WARNING: Some designs are in the 73-76 aa range and may "
                "resemble ubiquitin. BLAST-check these candidates before "
                "proceeding: " + "; ".join(ubi_warnings)
            )

        # Build candidates with inline base64 PDBs so the consuming web
        # service's frontend can render the 3D viewer + PDB-download
        # buttons. Without this the candidate table template falls back
        # to the em-dash branch because it keys off cand.pdb_content_b64.
        # Mirrors the smoke/mini_pilot path (line 496) for consistency.
        webhook_candidates: list[dict] = []
        for c in candidates:
            entry = {
                "rank": c["rank"],
                "pdb_key": c["pdb_key"],
                "scores": c["scores"],
            }
            local_file = c.get("local_file")
            if local_file and os.path.exists(local_file):
                try:
                    pdb_path = _ensure_pdb_output(local_file, work_dir, c["rank"])
                    entry["pdb_content_b64"] = _encode_pdb(pdb_path)
                except Exception as exc:
                    logger.warning(
                        "Failed to encode PDB for rank %d (%s): %s",
                        c["rank"], local_file, exc,
                    )
            webhook_candidates.append(entry)

        result_payload = {
            "candidates": webhook_candidates,
            "candidate_count": len(candidates),
            "total_designs": num_designs,
            "boltzgen_scored": len(all_designs),
            "passing_filters": sum(
                1 for c in candidates
                if c.get("scores", {}).get("filter_status") == "pass"
            ),
            "runtime_minutes": round(elapsed_minutes, 1),
            "next_steps": next_steps,
            # Which boltzgen actually ran. The image does not pin it
            # (Dockerfile.modal:45), so without this the model version
            # behind a delivered design is unrecoverable.
            "boltzgen_version": boltzgen_version(),
        }
        if early_failure:
            # BoltzGen died, so the run still reports its failure
            # (post_webhook keys the status off "error", :807) and the
            # designs collected above are in Storage.
            #
            # Uploading them is necessary but not yet sufficient: this repo's
            # API serves a job's designs only once it completed
            # (backend/jobs/router.py:706-707 and :543-544), so a failed
            # run's designs sit in Storage unserved. Serving them is not part
            # of this change.
            #
            # The inline structures are left out because the backend reads a
            # webhook's output only when the run completed (the
            # internal_status gate in
            # backend/webhooks/router.py::runpod_webhook), so on this path
            # they would make a multi-megabyte POST only to be discarded.
            # Pinned by
            # test_a_boltzgen_timeout_still_fails_but_uploads_its_designs.
            result_payload = dict(early_failure)
            elapsed_s = int(time.time() - pipeline_start)
            result_payload["runtime_seconds"] = elapsed_s
            result_payload["runtime_minutes"] = round(elapsed_s / 60.0, 2)
            if candidates:
                result_payload["partial"] = True
                result_payload["candidate_count"] = len(candidates)

        if failed_uploads:
            result_payload["failed_uploads"] = failed_uploads

        post_webhook(webhook_url, job_id, pod_id, result_payload)

    except KeyError as exc:
        logger.error("Missing required key in job payload: %s", exc)
        elapsed_s = int(time.time() - pipeline_start)
        post_webhook(webhook_url, job_id, pod_id, {
            "error": f"Missing required key in job payload: {exc}",
            "runtime_seconds": elapsed_s,
            "runtime_minutes": round(elapsed_s / 60.0, 2),
        })
    except Exception as exc:
        safe_exc = _redact_text(str(exc))
        logger.error(
            "Unhandled pipeline error: %s\n%s",
            safe_exc,
            _redact_text(traceback.format_exc()),
        )
        elapsed_s = int(time.time() - pipeline_start)
        post_webhook(webhook_url, job_id, pod_id, {
            "error": f"Unhandled error: {safe_exc}",
            "runtime_seconds": elapsed_s,
            "runtime_minutes": round(elapsed_s / 60.0, 2),
        })
    finally:
        # Archive BEFORE the rmtree destroys the tree. This finally is the only
        # point every exit path converges on: the CIF-conversion / empty-spec /
        # BoltzGen-failure / no-metrics-CSV / empty-CSV early returns, the
        # zero-candidate "success" that uploads nothing, and both except arms.
        archive_work_dir(work_dir)
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
