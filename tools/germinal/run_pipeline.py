"""Container-side wrapper for Germinal (epitope-targeted antibody design).

Runs inside ``ranomics-germinal-prod``, spawned as a subprocess by
tools/germinal/modal_app.py. Responsibilities, in order:

  1. parse the job payload out of the environment
  2. download the target structure the hub already normalised
  3. write germinal's Hydra target config and install the hosted config group
  4. launch ``run_germinal.py`` and keep heartbeats flowing while it runs
  5. stream every ACCEPTED design to Supabase as it lands, not at the end
  6. tar the whole work tree, including the rejected trajectories
  7. write /tmp/smoke_results.json for the wrapper to return

Streaming is the part that must not be got wrong. Germinal can run for hours
and accept its designs minutes apart; a run that uploads at the end loses
everything if the session hits its ceiling, and the
streaming-makes-bare-failure-paths-lose-designs memory records that a failure
path which writes no candidates key loses designs that were already delivered.
Every failure path here therefore reports what has already been shipped.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import requests

# The hub's own PDB cleanup, shipped into this image as a Modal layer beside
# this file (tools/germinal/modal_app.py::_NORMALIZE_LOCAL). IMPORTED, never
# re-implemented: shared/pdb_preflight.py runs this exact function to tell the
# customer "your A241 becomes residue 118" BEFORE they pay, and a second copy of
# its residue-survival filter would be a second answer to that question. The
# module is standalone by design -- its own docstring says it exists to be
# mounted into a Modal image alongside a run_pipeline.py -- so it drags nothing
# from shared/ with it.
try:  # container: /opt/germinal-pipeline/pipeline_normalize.py, beside this file
    from pipeline_normalize import normalize_for_germinal
except ImportError:  # repo checkout, i.e. under pytest
    from shared.pipeline_normalize import normalize_for_germinal

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("germinal")

SMOKE_RESULTS_PATH = "/tmp/smoke_results.json"
# Must match _RAW_ARCHIVE in modal_app.py — the subprocess cannot mount a Volume.
RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"
GERMINAL_ROOT = Path(os.environ.get("GERMINAL_ROOT", "/opt/germinal"))
CONFIGS_SRC = Path(os.environ.get("GERMINAL_CONFIGS_DIR", "/opt/germinal_configs"))
# The hosted config group's name. One name across run/, filter/initial and
# filter/final so the four Hydra overrides read as one choice.
HOSTED = "vhh_hosted"
WORK_DIR = Path("/tmp/germinal_work")
KEEPALIVE_INTERVAL_S = 60

# Reported to the hub but never shown as a measurement: FreeBindCraft returns
# these as constants chosen to pass BindCraft's filters, not as numbers it
# measured. Kept in step with SYNTHETIC_INTERFACE_KEYS in
# germinal_pyrosetta_shim.py, but NOT spelled identically to it: germinal's
# build_filter_metrics renames exactly one key on its way out of the scorer,
# ``interface_interface_hbonds`` -> ``interface_hbonds``
# (filter_utils.py:401-403 at the pinned commit), so this set carries the
# renamed spelling and the shim's carries the scorer's.
# tests/test_germinal_pyrosetta_shim.py::TestWrapperAndShimAgreeOnSyntheticKeys
# pins the two sets AND that single rename; a reader who takes this for plain
# set equality will find the one-element difference and think it a defect.
SYNTHETIC_METRIC_COLUMNS = frozenset({
    "binder_score",
    "interface_packstat",
    "interface_dG",
    "interface_dG_SASA_ratio",
    "interface_hbonds",
    "interface_hbond_percentage",
    "interface_delta_unsat_hbonds",
    "interface_delta_unsat_hbonds_percentage",
})

# Non-measured upstream placeholder columns that originate outside the
# FreeBindCraft shim (kept separate from SYNTHETIC_METRIC_COLUMNS so
# tests/test_germinal_pyrosetta_shim.py::TestWrapperAndShimAgreeOnSyntheticKeys
# stays pinned to the shim's exact interface key set):
#   - lm_ll: -100 sentinel stamped by germinal/filters/filter_utils.py:293-305
#     when ablm_model is "none".
#   - external_chain_ptm: hardcoded placeholder [1] in
#     germinal/filters/chai.py:191 ("#placeholder values for chai").
NON_MEASURED_UPSTREAM_COLUMNS = frozenset({
    "lm_ll",
    "external_chain_ptm",
})


# ===========================================================================
# Result + failure reporting
# ===========================================================================


def _write_result(payload: dict[str, Any]) -> None:
    try:
        with open(SMOKE_RESULTS_PATH, "w") as fh:
            json.dump(payload, fh, indent=2, default=str)
    except OSError as exc:
        logger.error("Could not write %s: %s", SMOKE_RESULTS_PATH, exc)


def _fail(
    bucket: str,
    check: str,
    detail: str,
    runtime_seconds: int | None = None,
    delivered: list[dict] | None = None,
) -> None:
    """Write a FAILED result and exit 1.

    ``delivered`` is not optional decoration. Germinal streams designs for
    hours before anything can fail, and a FAILED payload with no candidates key
    reads downstream as "nothing was produced" -- which refunds a run whose
    designs the customer already has, or hides designs they paid for. Every
    caller that can have shipped something passes what it shipped.
    """
    logger.error("pipeline FAILED at %s/%s: %s", bucket, check, detail)
    payload: dict[str, Any] = {
        "status": "FAILED",
        "error": {"bucket": bucket, "check": check, "detail": detail},
        "tier": os.environ.get("JOB_TIER", ""),
        "provider_job_id": os.environ.get("JOB_ID", ""),
    }
    if runtime_seconds is not None:
        payload["runtime_seconds"] = runtime_seconds
    if delivered:
        payload["candidates"] = delivered
        payload["designs_completed"] = len(delivered)
    _write_result(payload)
    sys.exit(1)


def _ship_raw(work_dir: Path, dest: str | None = None) -> None:
    """Tar the COMPLETE work tree before the container dies.

    Unconditional, best-effort, never raises. For this tool the tree is the only
    place the REJECTED trajectories and ``failure_counts.csv`` survive, and
    "why did I get no designs" is the question a zero-accept run provokes --
    which, on this tool, is a normal outcome rather than a fault.
    """
    dst: str | None = None
    try:
        if dest is None:
            dest = RAW_ARCHIVE_PATH
        src = os.path.abspath(str(work_dir))
        if not os.path.isdir(src):
            logger.warning("[raw] no work dir to archive: %s", src)
            return
        dst = os.path.abspath(dest)
        # The tar must never be written inside the tree it archives.
        if dst == src or dst.startswith(src + os.sep):
            logger.warning(
                "[raw] refusing to archive: dest %s is inside %s", dst, src)
            return
        with tarfile.open(dst, "w:gz") as tf:
            tf.add(src, arcname=os.path.basename(src.rstrip(os.sep)) or "work")
        logger.info("[raw] archived %s -> %s (%.1f MB)",
                    src, dst, os.path.getsize(dst) / 1e6)
    except Exception as exc:
        logger.warning("[raw] capture failed (non-fatal): %s: %s",
                       type(exc).__name__, exc)
        try:
            if dst is not None and os.path.exists(dst):
                os.remove(dst)
        except OSError:
            pass


# ===========================================================================
# Heartbeat + upload helpers (the same contract as tools/iggm and tools/rfd4)
# ===========================================================================


def _heartbeat_url(webhook_url: str) -> str:
    parsed = urlparse(webhook_url)
    return urlunparse(parsed._replace(path="/webhooks/heartbeat"))


def send_heartbeat(
    webhook_url: str,
    job_id: str,
    stage: str,
    designs_completed: int = 0,
    designs_total: int = 0,
    new_candidate: dict | None = None,
) -> None:
    if not webhook_url:
        return
    body: dict[str, Any] = {
        "job_id": job_id,
        "stage": stage,
        "designs_completed": int(designs_completed),
        "designs_total": int(designs_total),
    }
    if isinstance(new_candidate, dict):
        body["new_candidate"] = new_candidate
        body["job_token"] = os.environ.get("JOB_TOKEN", "")
    try:
        resp = requests.post(_heartbeat_url(webhook_url), json=body, timeout=10)
        logger.debug("Heartbeat sent: %s (HTTP %d)", stage, resp.status_code)
    except Exception as exc:
        logger.warning("Heartbeat failed (%s): %s", stage, exc)


def request_upload_urls(
    upload_endpoint: str, job_token: str, filenames: list[str]
) -> dict[str, str]:
    resp = requests.post(
        upload_endpoint,
        json={"filenames": filenames},
        headers={"Authorization": f"Bearer {job_token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"upload_urls request failed: HTTP {resp.status_code} {resp.text[:200]}"
        )
    return resp.json()["urls"]


def upload_file(url: str, data: bytes, content_type: str) -> None:
    resp = requests.put(
        url, data=data, headers={"Content-Type": content_type}, timeout=120)
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"upload failed: HTTP {resp.status_code} {resp.text[:200]}")


# ===========================================================================
# Payload + target structure
# ===========================================================================


def parse_payload() -> dict[str, Any]:
    raw = os.environ.get("JOB_PAYLOAD", "").strip()
    if not raw:
        _fail("preflight", "env", "JOB_PAYLOAD env var is empty")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        _fail("preflight", "env", f"JOB_PAYLOAD is not valid JSON: {exc}")
    return {}


def download_target(url: str, dest: Path) -> Path:
    if not url:
        _fail("input", "url", "input_presigned_url missing")
    try:
        with requests.get(url, stream=True, timeout=120) as resp:
            if resp.status_code != 200:
                _fail("input", "download",
                      f"target download failed: HTTP {resp.status_code}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    fh.write(chunk)
    except requests.RequestException as exc:
        _fail("input", "download", f"target download failed: {exc}")
    if dest.stat().st_size == 0:
        _fail("input", "download", "target structure downloaded as 0 bytes")
    logger.info("target downloaded: %s (%d bytes)", dest, dest.stat().st_size)
    return dest


# ===========================================================================
# Chain handling
# ===========================================================================

# Germinal's three shipped targets all put the target in chain A and the binder
# in the next letter, and its hotspot parser strips the chain letter with a
# BLANKET str.replace (utils.idx_from_ranges:238) rather than a prefix strip.
# Relabelling the single target chain to "A" here makes this container match the
# only configuration upstream has ever run, and removes three failure modes at
# once: a target chain of "B" colliding with the default binder chain, a chain
# id that sorts after the binder chain, and a chain letter that also appears
# somewhere else in the hotspot string.
#
# Done in the container rather than in shared/pipeline_normalize.py so the
# preflight preview keeps showing the customer their own chain id. The
# alternative -- relabelling hub-side -- would also work and would put the
# rename in the preview; it was not chosen because it changes the renumber_map
# contract that three other tools share.
TARGET_CHAIN_IN_CONTAINER = "A"
BINDER_CHAIN_IN_CONTAINER = "B"


def relabel_single_chain(pdb_path: Path, to_chain: str = TARGET_CHAIN_IN_CONTAINER) -> str:
    """Rewrite every ATOM/TER chain id in a SINGLE-chain PDB to ``to_chain``.

    Refuses rather than guesses if the file holds more than one chain: silently
    merging two chains into one would make every hotspot position wrong by the
    length of whichever chain sorted first. Called on the output of
    ``clean_target`` below, which runs ``normalize_for_germinal`` with a real
    ``output_path`` and so has already dropped every chain but the requested
    one, so more than one here means that crop did not happen -- never a
    customer input, which the adapter refuses for a multi-chain FIELD
    (tools/germinal/__init__.py) before any money moves.

    Returns the chain id that was replaced, for the log.
    """
    text = pdb_path.read_text(encoding="utf-8", errors="replace")
    seen: set[str] = set()
    for line in text.splitlines():
        if line.startswith(("ATOM  ", "HETATM")) and len(line) > 21:
            seen.add(line[21])
    if len(seen) > 1:
        _fail("input", "chains",
              f"expected a single target chain, found {sorted(seen)}")
    if not seen:
        _fail("input", "chains", "target structure contains no ATOM records")
    original = seen.pop()

    out_lines = []
    for line in text.splitlines():
        if line.startswith(("ATOM  ", "HETATM", "TER")) and len(line) > 21:
            line = line[:21] + to_chain + line[22:]
        out_lines.append(line)
    pdb_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    logger.info("relabelled target chain %s -> %s", original, to_chain)
    return original


# ===========================================================================
# Job spec -> germinal config
# ===========================================================================


def target_chain_of(job_spec: dict[str, Any]) -> str:
    """The chain the epitope sits on, as labelled in the customer's own file.

    Absent key -> "A", matching tools/germinal/__init__.py::validate, which
    defaults the same way for a programmatic caller that omits the field.
    """
    return (str(job_spec.get("target_chain") or "A")).strip() or "A"


def clean_target(raw_path: Path, target_chain: str) -> tuple[Path, dict[int, int]]:
    """Clean and renumber the upload; return the cleaned file and its map.

    Returns ``(cleaned_path, {author_resnum: position})`` for ``target_chain``.

    This is the step that stops the run designing against the wrong residues.
    Germinal reads a hotspot string in TWO coordinate systems: ColabDesign
    parses ``"A37"`` as author chain + author residue number
    (``colabdesign/colabdesign/af/prep.py:295``), while the filter path strips
    the chain letter and treats the number as a 1-BASED POSITION WITHIN THE
    CHAIN (``germinal/utils/utils.py::idx_from_ranges`` into
    ``filter_utils.compute_hotspot_proximity``). Upstream never notices because
    all three shipped targets are numbered 1..N with no gaps. On a customer
    upload numbered from anything else the hallucination aims at one epitope
    and the filters score another, NOTHING RAISES, and the run looks
    successful. Renumbering 1..N collapses the two readings onto each other,
    which is the state upstream's own targets are in. Section 4.2 of
    docs/scoping/GERMINAL-SCOPE-2026-12-16.md is the evidence.

    ``normalize_for_germinal`` also drops every chain but ``target_chain``,
    every water, HETATM, non-standard and broken-backbone residue, and every
    alternate conformation -- which is what makes "author number == position"
    true INSIDE germinal as well, not merely in the hotspot string: a residue
    germinal's own parser would skip would otherwise shift every position
    after it.

    The map returned here is the same object ``shared/pdb_preflight.py::
    _input_remap`` renders in the preflight panel, because it comes out of the
    same function run over the same bytes -- the panel in preview mode
    (``output_path=None``), this with a real path. Equality of the two is
    pinned by tests/test_input_remap_visible.py::
    test_preview_renumber_map_equals_the_written_map. That is what makes the
    panel's "you typed 241, that means A118" disclosure true rather than
    aspirational.

    ONE DOCUMENTED EXCEPTION, pre-dating this tool and not closed by it:
    shared/pipeline_normalize.py records a case where preview and the written
    file disagree -- a MODRES-mapped HETATM sharing a resSeq with a polymer
    residue in the same chain (measured there as preview 102 -> 6, written
    102 -> 3). On such an upload the panel can name a different residue from
    the one this run uses. Closing it is a change to what the container is
    handed, which is why it lives in that module and not here.
    """
    dest = raw_path.with_name("target_clean.pdb")
    try:
        report = normalize_for_germinal(
            str(raw_path), str(dest), target_chain=target_chain)
    except ValueError as exc:
        # The normalizer's own refusals are written for a customer: a named
        # chain that is absent, or a file with no polymer residues at all.
        _fail("input", "structure", str(exc))
    except Exception as exc:  # noqa: BLE001
        _fail("input", "structure",
              f"could not read the target structure: {type(exc).__name__}: {exc}")
    renumber = {
        orig: new for (cid, orig), new in report.renumber_map.items()
        if cid == target_chain
    }
    if not renumber:
        _fail("input", "structure",
              f"no residues survived cleanup on chain {target_chain!r}")
    logger.info("target cleaned: chain %s, %d residues renumbered 1..%d (%s)",
                target_chain, len(renumber), max(renumber.values()),
                "; ".join(report.changes) or "nothing to clean")
    return dest, renumber


def hotspot_string(job_spec: dict[str, Any], renumber: dict[int, int]) -> str:
    """Rewrite the customer's epitope through ``renumber`` and render it.

    The hub's adapter (tools/germinal/__init__.py::validate) strips the chain
    prefix and emits bare ints in the customer's OWN numbering -- the numbering
    of the file they uploaded and the numbering the preflight panel echoed back
    to them. ``renumber`` is what turns those into the cleaned file's 1..N
    positions; germinal's dialect is then "<chain><position>" joined by commas.

    A hotspot whose author number is not in the map FAILS HERE, before a
    trajectory starts. It is either absent from the structure or was dropped by
    cleanup, and upstream's own out-of-range path raises inside
    ``find_nearby_residues_from_pdb`` OUTSIDE the enclosing ``try``
    (``filter_utils.py:722-734``), i.e. after the GPU time is already spent.
    """
    raw = job_spec.get("hotspot_residues") or []
    if isinstance(raw, (str, int)):
        raw = [raw]
    authored: list[int] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        # Tolerate a prefixed value in case a caller ever sends one; the hub's
        # own adapter does not, but accepting it costs one regex.
        match = re.fullmatch(r"[A-Za-z]?(\d+)", text)
        if not match:
            _fail("input", "hotspots", f"unparseable hotspot {text!r}")
        authored.append(int(match.group(1)))
    if not authored:
        _fail("input", "hotspots",
              "germinal requires at least one hotspot; none were supplied")
    missing = sorted({a for a in authored if a not in renumber})
    if missing:
        present = sorted(renumber)
        _fail("input", "hotspots",
              f"hotspot residue(s) {missing} are not in the target chain after "
              f"cleanup. The chain carries residues {present[0]}-{present[-1]} "
              f"({len(present)} of them); a residue inside that range can still "
              f"be missing if the structure has a gap there, or if it was "
              f"dropped as a water, a ligand, an incomplete backbone, or a "
              f"modified residue type this pipeline does not convert to its "
              f"standard parent.")
    positions = sorted({renumber[a] for a in authored})
    logger.info("hotspots: %s (author) -> %s (position)",
                sorted(set(authored)), positions)
    return ",".join(f"{TARGET_CHAIN_IN_CONTAINER}{p}" for p in positions)


def parse_bounded_int(job_spec: dict[str, Any], key: str, default: int,
                      low: int, high: int) -> int:
    """Clamp rather than trust. The adapter validates the same bounds, but the
    container is the thing that spends the GPU time, so it does not assume the
    hub in front of it is the one it was tested with."""
    try:
        value = int(job_spec.get(key, default))
    except (TypeError, ValueError):
        logger.warning("%s=%r is not an integer; using %d",
                       key, job_spec.get(key), default)
        return default
    if value < low or value > high:
        clamped = max(low, min(high, value))
        logger.warning("%s=%d is outside [%d, %d]; clamped to %d",
                       key, value, low, high, clamped)
        return clamped
    return value


def install_hosted_configs() -> None:
    """Copy the hosted config group into germinal's own configs/ tree.

    Hydra resolves groups relative to run_germinal.py's config_path, so the
    hosted run/filter files have to live under /opt/germinal/configs/ for
    ``run=vhh_hosted`` to resolve. Copied at runtime rather than baked so a
    filter-threshold change ships as a Modal layer, not an image rebuild.
    """
    if not CONFIGS_SRC.is_dir():
        _fail("preflight", "configs", f"hosted configs missing at {CONFIGS_SRC}")
    copied = 0
    for src in CONFIGS_SRC.rglob("*.yaml"):
        dest = GERMINAL_ROOT / "configs" / src.relative_to(CONFIGS_SRC)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        copied += 1
        logger.info("installed config %s", dest.relative_to(GERMINAL_ROOT))
    if copied == 0:
        _fail("preflight", "configs", f"no .yaml files under {CONFIGS_SRC}")


TARGET_NAME_IN_CONTAINER = "hosted_target"


def clear_cached_starting_complexes(germinal_root: Path | None = None) -> int:
    """Remove any cached ``hosted_target_*.pdb`` starting complexes on disk.

    Upstream ``germinal/utils/config.py:155-173`` constructs
    ``<pdb_dir>/<target_name>_<cdr_str>_<type>.pdb`` and SKIPS
    ``create_starting_structure`` whenever that path already exists. Because
    ``write_target_config`` uses the fixed ``TARGET_NAME_IN_CONTAINER`` and
    Modal reuses warm containers across invocations, leaving that file in
    ``/opt/germinal/pdbs/`` would make a second job silently design against
    the first job's target structure. Shipped templates such as ``nb.pdb``
    are never touched.
    """
    root = germinal_root if germinal_root is not None else GERMINAL_ROOT
    pdb_dir = root / "pdbs"
    if not pdb_dir.is_dir():
        return 0
    removed = 0
    prefix = f"{TARGET_NAME_IN_CONTAINER}_"
    for path in pdb_dir.glob(f"{prefix}*.pdb"):
        if path.is_file():
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("could not remove cached starting complex %s: %s", path, exc)
    return removed


def reset_work_dir(work_dir: Path | None = None) -> Path:
    """Recreate an empty ``work_dir`` so warm containers never leak prior runs.

    Without clearing ``WORK_DIR`` before each run, ``_ship_raw`` would archive
    a previous job's ``results/`` directory from the same warm Modal container.
    """
    target = work_dir if work_dir is not None else WORK_DIR
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    return target


def write_target_config(pdb_path: Path, hotspots: str) -> None:
    """Write configs/target/hosted.yaml for this job.

    ``hotspot_residue`` (singular) is deliberately omitted: it is the chai-1
    distance constraint, upstream's own comment says it can be deleted, and
    choosing one on the customer's behalf would steer the cofold toward a single
    residue of the epitope they picked rather than the epitope.
    """
    dest = GERMINAL_ROOT / "configs" / "target" / "hosted.yaml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Double-quoted scalars; the path and chain ids are container-controlled, and
    # the hotspot string is digits, commas and one letter by construction above.
    dest.write_text(
        "# @package target\n"
        "# Written per job by tools/germinal/run_pipeline.py. Not checked in.\n"
        f'target_name: "{TARGET_NAME_IN_CONTAINER}"\n'
        f'target_pdb_path: "{pdb_path}"\n'
        f'target_chain: "{TARGET_CHAIN_IN_CONTAINER}"\n'
        f'binder_chain: "{BINDER_CHAIN_IN_CONTAINER}"\n'
        f'target_hotspots: "{hotspots}"\n',
        encoding="utf-8",
    )
    logger.info("target config written: hotspots=%s", hotspots)


def germinal_command(experiment: str, max_trajectories: int,
                     max_passing: int) -> list[str]:
    """Hydra overrides for one hosted run.

    ``project_dir`` and ``results_dir`` are overridden so the whole work tree
    lands under WORK_DIR, which is what _ship_raw tars and what the sweeper
    watches. Upstream defaults them to "." and "results", i.e. inside
    /opt/germinal, which would mix run output into the image's own tree.
    """
    return [
        "python3", "-u", "run_germinal.py",
        f"run={HOSTED}",
        "target=hosted",
        f"filter/initial={HOSTED}",
        f"filter/final={HOSTED}",
        f"project_dir={WORK_DIR}",
        "results_dir=results",
        f"experiment_name={experiment}",
        f"max_trajectories={max_trajectories}",
        f"max_passing_designs={max_passing}",
    ]


# ===========================================================================
# Streaming accepted designs
# ===========================================================================


def accepted_dir(experiment: str) -> Path:
    """Where germinal writes accepted designs.

    ``RunLayout.create`` builds <project_dir>/<results_dir>/<experiment_name>/
    <run_config> and then accepted/structures/ under it
    (germinal/utils/config.py:132 and germinal/utils/io.py:126). ``run_config``
    is "" in the hosted run config, so it contributes an empty component.
    """
    return WORK_DIR / "results" / experiment / "accepted"


def _read_metrics(csv_path: Path) -> dict[str, dict[str, str]]:
    """Map design_name -> its row from accepted/designs.csv.

    Best-effort: the CSV is appended to by the run while this reads it, so a
    truncated final line is expected rather than exceptional, and a design whose
    row has not landed yet is uploaded with no metrics instead of being held
    back. Holding it back is the worse failure -- the structure is the thing the
    customer paid for.
    """
    rows: dict[str, dict[str, str]] = {}
    if not csv_path.is_file():
        return rows
    try:
        with open(csv_path, newline="", encoding="utf-8", errors="replace") as fh:
            for row in csv.DictReader(fh):
                name = (row.get("design_name") or row.get("name") or "").strip()
                if name:
                    rows[name] = row
    except (OSError, csv.Error) as exc:
        logger.warning("could not read %s: %s", csv_path, exc)
    return rows


def _as_number(value: str) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_csv_value(raw: Any) -> tuple[bool, Any]:
    """Return ``(keep, value)`` for a CSV cell.

    Blank cells and non-finite numbers (``NaN``/``Inf``) are dropped so they
    neither store empty strings under metric keys nor fail Postgres ``jsonb``
    serialization (and keep ``backfill_delivered_metrics`` idempotent).
    """
    if raw is None:
        return False, None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return False, None
        try:
            num = float(text)
        except ValueError:
            return True, raw
        if not math.isfinite(num):
            return False, None
        return True, num
    if isinstance(raw, bool):
        return True, raw
    if isinstance(raw, (int, float)):
        return (True, float(raw)) if math.isfinite(raw) else (False, None)
    return True, raw


# germinal's own CSV column names -> the canonical names the hub treats as
# first-class. webhooks/modal.py::_sanitize_candidate is a STRICT ALLOWLIST: it
# rebuilds each streamed candidate from named keys and silently drops everything
# else, so a metric sent under germinal's internal name reaches the live view
# as nothing at all.
#
# NOTE ON AF2 TRAJECTORY COLUMNS: Upstream ``germinal/utils/io.py:42-52``
# unpacks ``TRAJECTORY_METRICS_TO_SAVE`` (``plddt``, ``ptm``, ``i_ptm``,
# ``i_pae``, ``pae``, ...) directly into ``accepted/designs.csv`` alongside
# Chai-1's ``external_*`` columns. In ColabDesign
# (``colabdesign/colabdesign/af/loss.py:77,81,280``), trajectory ``pae`` and
# ``i_pae`` are divided by 31.0 onto [0, 1] (not Angstroms). Prefixing those
# five trajectory keys guarantees they never collide with Chai-1's
# ``external_*`` targets regardless of CSV column order or blank cells, and
# never leak [0, 1] trajectory ``i_pae`` into the hub's Angstrom ``i_pae``
# allowlist slot.
#
# NOTE ON CHAI-1 PAE: ``external_pae`` is mapped to ``pae`` (whole-complex mean
# PAE in Angstroms from germinal/filters/chai.py:183, lower-is-better, matching
# the ``external_pae < 7.5`` gate in germinal_configs/filter/final/vhh_hosted.yaml).
# ``external_i_pae`` is DELIBERATELY NOT mapped to ``i_pae``: upstream
# germinal/filters/filter_utils.py:211 sets it from pDockQ.py:191,218
# ``ifpae_norm = mean(1 / (1 + (pae / 10)^2))``, which is a [0, 1]
# higher-is-better normalized score rather than an Angstrom PAE.
#
# ``trajectory_sequence`` -> ``sequence`` exposes the AbMPNN-designed binder
# sequence where shared/design_quality.py, shared/exports.py, shared/refold.py,
# and templates/components/candidate_table.html look for it (the webhook
# allowlist still strips ``sequence`` mid-run; it ships in smoke_results.json).
#
# The germinal-specific metrics (interface_shape_comp, cdr3_hotspot_contacts,
# sc_rmsd and the rest) are NOT renamed and do not survive the streaming path.
# They travel in the final smoke_results.json candidates list, which
# gpu/modal_client.py returns whole.
_METRIC_RENAMES = {
    "plddt": "trajectory_plddt",
    "ptm": "trajectory_ptm",
    "i_ptm": "trajectory_iptm",
    "pae": "trajectory_pae",
    "i_pae": "trajectory_i_pae",
    "external_iptm": "iptm",
    "external_plddt": "plddt",
    "external_pae": "pae",
    "external_ptm": "ptm",
    "trajectory_sequence": "sequence",
}


def build_candidate(pdb_file: Path, metrics_row: dict[str, str],
                    storage_name: str, rank: int) -> dict[str, Any]:
    """Shape one accepted design for the hub's candidates list.

    ``rank`` is REQUIRED, not cosmetic: _sanitize_candidate does
    ``int(cand.get("rank"))`` and returns None on a TypeError, so a candidate
    with no rank is dropped entirely and the design never appears while the run
    streams. During mid-run streaming, ``rank`` is 1-based arrival order; once
    ``run_germinal.py`` finishes, :func:`rank_delivered_candidates` re-sorts
    ``delivered`` by descending Chai-1 ``iptm`` and renumbers ``rank`` 1..N
    before writing ``smoke_results.json``.

    SYNTHETIC_METRIC_COLUMNS and NON_MEASURED_UPSTREAM_COLUMNS are dropped here
    rather than hidden at render time. They are hardcoded constants or
    sentinels, not measurements, and dropping them at the boundary is the only
    place that prevents them from leaking into CSV exports or future panels.
    """
    candidate: dict[str, Any] = {
        "rank": int(rank),
        "name": pdb_file.stem,
        "pdb_key": storage_name,
        "filename": storage_name,
    }
    for key, raw in (metrics_row or {}).items():
        clean = (key or "").strip()
        if (
            not clean
            or clean in SYNTHETIC_METRIC_COLUMNS
            or clean in NON_MEASURED_UPSTREAM_COLUMNS
        ):
            continue
        keep, parsed = _parse_csv_value(raw)
        if not keep:
            continue
        candidate[_METRIC_RENAMES.get(clean, clean)] = parsed
    return candidate


def backfill_delivered_metrics(experiment: str, delivered: list[dict]) -> int:
    """Backfill metrics/sequence into already-streamed candidates from CSV.

    Upstream ``germinal/utils/io.py:549-555`` writes the accepted PDB before
    appending its row to ``accepted/designs.csv``. If the 60 s watcher sweeps
    in that window, the structure streams immediately (which is right for
    durability) with an empty metrics dict, and ``seen`` prevents re-sweeping
    it. Running this pass after ``run_germinal.py`` exits ensures the final
    ``smoke_results.json`` carries full metrics and ``sequence`` for every
    delivered design.
    """
    if not delivered:
        return 0
    metrics = _read_metrics(accepted_dir(experiment) / "designs.csv")
    if not metrics:
        return 0
    updated = 0
    for cand in delivered:
        name = str(cand.get("name") or "").strip()
        row = metrics.get(name)
        if not row:
            continue
        storage_name = str(cand.get("filename") or cand.get("pdb_key") or f"{name}.pdb")
        rebuilt = build_candidate(
            Path(storage_name), row, storage_name, rank=int(cand.get("rank", 1))
        )
        changed = False
        for key, val in rebuilt.items():
            if key in ("rank", "name", "pdb_key", "filename"):
                continue
            if cand.get(key) != val:
                cand[key] = val
                changed = True
        if changed:
            updated += 1
    return updated


def _finite_metric(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def rank_delivered_candidates(delivered: list[dict]) -> None:
    """Sort ``delivered`` in place by descending Chai-1 ipTM and re-rank 1..N.

    The hub's headline chooser (shared/jobs.py::headline_candidate), results
    table Top badge, share card, and second-opinion refold
    (shared/refold.py::extract_top_n_sequences) all treat ``candidates[0]`` as
    the container's top-ranked design. ``sweep_designs`` appends designs in
    filesystem discovery order while Germinal runs, so sorting here after
    ``backfill_delivered_metrics`` aligns the final stored order with
    ``shared/result_columns.py::primary_metric_for`` for ``germinal``
    (``ipTM``, descending).
    """
    if not delivered:
        return

    def _sort_key(cand: dict) -> tuple:
        iptm = _finite_metric(cand.get("iptm"))
        plddt = _finite_metric(cand.get("plddt"))
        pae = _finite_metric(cand.get("pae"))
        return (
            0 if iptm is not None else 1,
            -(iptm if iptm is not None else 0.0),
            0 if plddt is not None else 1,
            -(plddt if plddt is not None else 0.0),
            0 if pae is not None else 1,
            pae if pae is not None else 0.0,
            str(cand.get("name") or ""),
        )

    delivered.sort(key=_sort_key)
    for idx, cand in enumerate(delivered, start=1):
        cand["rank"] = idx


# Serialises the two callers of the sweep. main() stops the watcher with a 10 s
# join and then sweeps once more itself, but a watcher blocked in upload_file
# outlives that join -- upload_file allows 120 s -- and _sweep_designs_unlocked
# adds to ``seen`` only AFTER the upload returns. Without this both threads can
# claim the same *.pdb: uploaded twice, appended to ``delivered`` twice, and
# ranked twice from independent reads of len(delivered).
_SWEEP_LOCK = threading.Lock()


def sweep_designs(*args, **kwargs) -> int:
    """Locked entry point. Signature is _sweep_designs_unlocked's, below."""
    with _SWEEP_LOCK:
        return _sweep_designs_unlocked(*args, **kwargs)


def _sweep_designs_unlocked(
    experiment: str,
    seen: set[str],
    delivered: list[dict],
    upload_endpoint: str,
    job_token: str,
    webhook_url: str,
    job_id: str,
    designs_total: int,
) -> int:
    """Upload every accepted design not yet seen. Returns how many were new.

    Never raises: a failed upload is logged and the file stays out of ``seen``
    so the next sweep retries it. A sweep that raised would kill a run whose
    remaining trajectories are still worth the GPU time already committed.
    """
    structures = accepted_dir(experiment) / "structures"
    if not structures.is_dir():
        return 0
    metrics = _read_metrics(accepted_dir(experiment) / "designs.csv")
    new = 0
    for pdb_file in sorted(structures.glob("*.pdb")):
        if pdb_file.name in seen:
            continue
        try:
            data = pdb_file.read_bytes()
            if not data:
                # Germinal writes the file then fills it; an empty read means
                # we caught it mid-write. Leave it unseen and retry next sweep.
                continue
            storage_name = pdb_file.name
            if upload_endpoint and job_token:
                urls = request_upload_urls(upload_endpoint, job_token, [storage_name])
                url = urls.get(storage_name)
                if not url:
                    raise RuntimeError(f"no upload URL returned for {storage_name}")
                upload_file(url, data, "chemical/x-pdb")
            candidate = build_candidate(pdb_file, metrics.get(pdb_file.stem, {}),
                                        storage_name, rank=len(delivered) + 1)
            seen.add(pdb_file.name)
            delivered.append(candidate)
            new += 1
            logger.info("streamed accepted design %s (%d so far)",
                        pdb_file.name, len(delivered))
            send_heartbeat(
                webhook_url, job_id, "design_complete",
                designs_completed=len(delivered),
                designs_total=designs_total,
                new_candidate=candidate,
            )
        except Exception as exc:
            logger.warning("could not stream %s (will retry): %s: %s",
                           pdb_file.name, type(exc).__name__, exc)
    return new


def read_failure_counts(experiment: str, work_dir: Path | None = None) -> dict[str, int]:
    """Why trajectories were rejected, from germinal's own failure_counts.csv.

    This is what turns "0 designs" from an unexplained outcome into an
    answerable one, and a zero-accept run is a NORMAL outcome on this tool
    (upstream reports roughly one passing design per GPU hour), so the reason
    matters as much as the count.

    Upstream ``germinal/utils/io.py:473-493`` writes ``failure_counts.csv`` in
    WIDE format via pandas ``to_csv(..., index=False)``: the header row carries
    failure reason names (e.g. ``Trajectory_logits_pLDDT,Trajectory_Clashes``)
    and the data row carries their counts (e.g. ``1,2``). Parsing with
    ``csv.DictReader`` handles both 1-column and multi-column files; the prior
    2-column ``csv.reader`` loop silently returned ``{}`` on 1-column files and
    misread numeric values as keys on multi-column files.
    """
    base = work_dir if work_dir is not None else WORK_DIR
    path = base / "results" / experiment / "failure_counts.csv"
    counts: dict[str, int] = {}
    if not path.is_file() or path.stat().st_size == 0:
        return counts
    try:
        with open(path, newline="", encoding="utf-8", errors="replace") as fh:
            for row in csv.DictReader(fh):
                for key, raw in row.items():
                    if not key:
                        continue
                    name = key.strip()
                    if not name or raw is None or not str(raw).strip():
                        continue
                    try:
                        val = int(float(str(raw).strip()))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    counts[name] = counts.get(name, 0) + val
    except (OSError, csv.Error) as exc:
        logger.warning("could not read failure counts: %s", exc)
    return counts


# ===========================================================================
# Main
# ===========================================================================


def main() -> None:
    started = time.time()
    payload = parse_payload()
    job_spec = payload.get("job_spec", {}) or {}
    job_id = os.environ.get("JOB_ID", "")
    webhook_url = os.environ.get("WEBHOOK_URL", "")
    job_token = payload.get("job_token") or os.environ.get("JOB_TOKEN", "")
    upload_endpoint = payload.get("upload_urls_endpoint", "")

    max_trajectories = parse_bounded_int(job_spec, "max_trajectories", 4, 1, 40)
    max_passing = parse_bounded_int(job_spec, "max_passing_designs", 2, 1, 40)
    # The hub bills per trajectory, not per accepted design: how many designs
    # pass is a property of the target, not of the work done
    # (tools/germinal/__init__.py emits num_designs=max_trajectories). The
    # progress bar therefore counts trajectories bought, not designs hoped for.
    designs_total = max_trajectories
    experiment = re.sub(r"[^A-Za-z0-9_-]", "_", job_id or "germinal") or "germinal"

    send_heartbeat(webhook_url, job_id, "preflight", 0, designs_total)

    reset_work_dir()
    clear_cached_starting_complexes()
    target_pdb = WORK_DIR / "target.pdb"
    download_target(payload.get("input_presigned_url", ""), target_pdb)
    target_chain = target_chain_of(job_spec)
    # Clean + renumber FIRST, then relabel to "A": the crop is what guarantees
    # relabel_single_chain sees one chain, and the map is what the hotspots are
    # rewritten through.
    clean_pdb, renumber = clean_target(target_pdb, target_chain)
    relabel_single_chain(clean_pdb)

    install_hosted_configs()
    write_target_config(clean_pdb, hotspot_string(job_spec, renumber))

    seen: set[str] = set()
    delivered: list[dict] = []
    stop = threading.Event()

    def _watch() -> None:
        """Heartbeat and stream while germinal runs.

        One thread, not a callback: germinal is a subprocess with no hook for
        "a design landed", so the filesystem is the only signal. A daemon thread
        so a hard exit cannot hang on it, and the
        daemon-thread-escapes-in-tests memory is why it is also explicitly
        stopped in the finally below rather than only marked daemon.
        """
        while not stop.wait(KEEPALIVE_INTERVAL_S):
            try:
                sweep_designs(experiment, seen, delivered, upload_endpoint,
                              job_token, webhook_url, job_id, designs_total)
                send_heartbeat(webhook_url, job_id, "running",
                               len(delivered), designs_total)
            except Exception as exc:  # noqa: BLE001
                logger.warning("watch loop error (continuing): %s", exc)

    watcher = threading.Thread(target=_watch, name="germinal-watch", daemon=True)
    watcher.start()

    cmd = germinal_command(experiment, max_trajectories, max_passing)
    logger.info("launching: %s (cwd=%s)", " ".join(cmd), GERMINAL_ROOT)
    returncode = -1
    try:
        # cwd MUST be the repo root: af_params_dir is "" in germinal's config,
        # which resolves the AF2 parameters relative to the PROCESS CWD, and
        # dssp_path is likewise the relative "params/dssp".
        result = subprocess.run(cmd, cwd=str(GERMINAL_ROOT),
                                stdout=sys.stdout, stderr=sys.stderr)
        returncode = result.returncode
    except Exception as exc:  # noqa: BLE001
        stop.set()
        watcher.join(timeout=10)
        sweep_designs(experiment, seen, delivered, upload_endpoint, job_token,
                      webhook_url, job_id, designs_total)
        backfill_delivered_metrics(experiment, delivered)
        rank_delivered_candidates(delivered)
        _ship_raw(WORK_DIR)
        _fail("runtime", "launch", f"could not run germinal: {exc}",
              runtime_seconds=int(time.time() - started), delivered=delivered)
    finally:
        stop.set()
        watcher.join(timeout=10)
        clear_cached_starting_complexes()

    # One last sweep AFTER the process exits: the final design can land between
    # the last periodic sweep and the exit, and the watcher is stopped by then.
    sweep_designs(experiment, seen, delivered, upload_endpoint, job_token,
                  webhook_url, job_id, designs_total)
    backfill_delivered_metrics(experiment, delivered)
    rank_delivered_candidates(delivered)
    _ship_raw(WORK_DIR)

    runtime_seconds = int(time.time() - started)
    failures = read_failure_counts(experiment)

    if returncode != 0:
        _fail("runtime", "germinal",
              f"run_germinal.py exited {returncode}",
              runtime_seconds=runtime_seconds, delivered=delivered)

    # A run that accepted nothing is a SUCCESS, not a failure: the filters did
    # their job and the customer bought the trajectories, not the outcome. The
    # results template says so in its empty state, and renders failure_counts
    # beside it as the count of attempts each filter stopped -- which is the
    # only form the rejected attempts reach a customer in, since the attempts
    # themselves stay in the raw archive on the Volume.
    # "COMPLETED", not "SUCCESS". gpu/modal_client.py::_interpret_pipeline_return
    # branches on this exact string: "COMPLETED" succeeds, "FAILED" fails, and
    # ANY OTHER VALUE falls through to "treat as error so we do not silently
    # succeed on a malformed result". A run that finished and streamed its
    # designs would otherwise be reported to the customer as an error.
    # tools/rfd4/run_pipeline.py:1684 and tools/iggm/run_pipeline.py:966 write
    # the same string.
    _write_result({
        "status": "COMPLETED",
        "tier": os.environ.get("JOB_TIER", ""),
        "provider_job_id": job_id,
        "runtime_seconds": runtime_seconds,
        "designs_completed": len(delivered),
        "designs_total": designs_total,
        "candidates": delivered,
        "trajectories_requested": max_trajectories,
        "failure_counts": failures,
    })
    send_heartbeat(webhook_url, job_id, "complete", len(delivered), designs_total)
    logger.info("done: %d accepted design(s) in %d s", len(delivered), runtime_seconds)


if __name__ == "__main__":
    main()
