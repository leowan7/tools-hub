"""Per-tool PDB preflight: runs the GPU-side normalizer in dry-run mode
and decides whether the upload is fit to ship to Modal.

The four binder-design tools (rfantibody, rfdiffusion, bindcraft, boltzgen)
all expect an antigen target plus (for 3 of 4) hotspot residues for the
model to build a CDR around. The vendored ``pipeline_normalize`` already
strips waters, hetatm, hydrogens, alt conformations, NMR ensembles, and
modified residues — silently, so by itself it's invisible to the user.
This module surfaces the cleanup as a user-facing verdict, plus runs
additional structural checks not done by the normalizer:

  - VerdictKind.READY:            ✓ Ready to run.
  - VerdictKind.READY_WITH_FALLBACK:
                                  ✓ Ready, but a cleaner AlphaFold target
                                  exists for the same UniProt — or we
                                  noticed a softness (size warn, internal
                                  gap) the user might want to know about.
  - VerdictKind.NEEDS_FIX:        ✗ Can't run. Specific reason + suggested
                                  next action, optionally including an
                                  AlphaFold swap.

Per-tool rules (size caps, gap thresholds, hotspot policy) live in
``pdb_preflight_rules.TOOL_RULES`` — one dataclass per tool. The
evaluator reads from there rather than hardcoding magic numbers.

A hard gate fires only on NEEDS_FIX. tools-hub's ``tool_submit`` releases
the wallet hold and re-renders the form with this verdict above the Run
button. See templates/components/preflight_panel.html for the UI shape.
"""
from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from shared.pipeline_normalize import (
    PipelineNormalizationReport,
    normalize_for_bindcraft,
    normalize_for_boltzgen,
    normalize_for_germinal,
    normalize_for_proteina,
    normalize_for_pxdesign,
    normalize_for_rfantibody,
    normalize_for_rfd4,
    normalize_for_rfdiffusion,
)
from shared.pdb_inspect import split_hotspot
from shared.pdb_preflight_rules import (
    BINDER_DESIGN_TOOLS,
    # Unused inside this module: re-exported so callers can keep importing the
    # rule set from shared.pdb_preflight rather than reaching past it into
    # shared.pdb_preflight_rules. tests/test_pdb_preflight.py imports it here.
    HOTSPOTS_REQUIRED,  # noqa: F401
    TOOL_RULES,
    ToolRules,
    largest_target_aa_within_ceiling,
    max_designs_within_ceiling,
    runtime_estimate_min,
)
from shared.uniprot_lookup import extract_uniprot_map

logger = logging.getLogger(__name__)


# Back-compat re-export. Old call sites + tests import MIN_TARGET_RESIDUES
# from this module; it's now derived from TOOL_RULES (lowest min across
# binder tools). Per-tool checks use rules.min_target_aa directly.
MIN_TARGET_RESIDUES: int = min(r.min_target_aa for r in TOOL_RULES.values())


class VerdictKind(str, Enum):
    READY = "ready"
    READY_WITH_FALLBACK = "ready_with_fallback"
    NEEDS_FIX = "needs_fix"


@dataclass
class CleanupSummary:
    """What pipeline_normalize did to the upload, in user-readable form.

    ``items`` is the bulleted list rendered under "Cleanup applied:" in
    the preflight panel. Empty when the input was already clean.
    """
    items: list = field(default_factory=list)
    altloc_records_collapsed: int = 0
    residues_dropped: int = 0
    chains_dropped: list = field(default_factory=list)
    residues_kept_on_target_chain: int = 0


@dataclass
class InputRemap:
    """Numbering the run changes between the upload and what the model sees.

    ``notes`` are plain-language lines about the structure as a whole (e.g. a
    chain renumbered 1..N). ``hotspots`` pairs each residue reference the user
    typed with what that reference resolves to:
    ``{"typed": "241", "means": "A118", "why": "..."}``. The direction of the
    translation differs per tool — a renumbering tool turns the user's author
    number into a new index, while boltz2 turns the user's 1-based sequence
    position back into an author number — so ``means`` is worded by the caller
    and the panel prints it without interpreting it.

    Empty for a tool that preserves the upload's numbering and takes
    chain-qualified hotspots — there is nothing to disclose in that case.
    Populated only from facts derivable from the upload itself, so the panel
    can print it before the user pays.
    """
    notes: list = field(default_factory=list)
    hotspots: list = field(default_factory=list)

    @property
    def any(self) -> bool:
        return bool(self.notes or self.hotspots)


@dataclass
class AlphaFoldSuggestion:
    """One-click "use the AlphaFold model instead" offer."""
    uniprot_accession: str
    # We only ship the accession; the actual model fetch happens later
    # in the /tools/<slug>/fetch-alphafold endpoint so that an offer with
    # no follow-through doesn't cost an AlphaFold-DB round trip.

    @property
    def display_id(self) -> str:
        return f"AF-{self.uniprot_accession}"


@dataclass
class GapInfo:
    """One contiguous run of missing residues inside the target chain.

    ``start`` and ``end`` are inclusive endpoints of the MISSING range in
    original PDB numbering (e.g. surviving 49, 50, 60, 61 → start=51,
    end=59, length=9). ``nearest_hotspot_distance`` is the minimum
    sequence distance from any gap endpoint to any user-picked hotspot
    residue, or ``math.inf`` when no hotspots are picked.
    """
    start: int
    end: int
    length: int
    nearest_hotspot_distance: float


@dataclass
class GapAnalysis:
    """Summary of internal-gap detection on the target chain."""
    gaps: list = field(default_factory=list)        # list[GapInfo]
    longest_gap: int = 0
    causes_hard_fail: bool = False                  # True ↔ verdict went NEEDS_FIX
    warn_message: Optional[str] = None              # human prose for the panel
    hard_fail_message: Optional[str] = None         # human prose for NEEDS_FIX


@dataclass
class CounterTargetSummary:
    """Validated counter-target structure metadata (Mosaic contrastive mode)."""
    chain: str
    residue_count: int
    hotspots_surviving: list = field(default_factory=list)
    source_label: Optional[str] = None


@dataclass
class SizeEnvelopeStatus:
    """Per-tool size check result for the target chain (+ combined budget).

    ``residue_count`` is the post-cleanup residue count on the target
    chain. ``runtime_estimate_min`` is None when the caller didn't pass
    ``num_designs`` (so we don't surface a misleading estimate).
    """
    residue_count: int
    hard_cap_target_aa: int
    soft_warn_target_aa: int
    hard_cap_combined_aa: int
    # The size limit that actually binds, when the runtime ceiling bites before
    # the memory cap above. boltzgen refuses a 154 aa target while its
    # ``hard_cap_target_aa`` is 600, and both panels printed the 600 in their
    # header, so the refusal and a cap six times larger than the size it
    # refused appeared on one screen. None when the memory cap IS the binding
    # limit: no ceiling declared, no design count to solve at, the ceiling
    # solves above the cap, it solves to 0 because the fixed term alone already
    # overruns at any size, or a LARGER limit is what refused this target -- the
    # memory cap or the combined budget -- in which case the header has to keep
    # naming the figure that refusal quotes. The panels then print
    # ``hard_cap_target_aa`` as before. Set from ``largest_target_aa_within_ceiling`` at the count the
    # container runs, so it moves with the count the way the refusal does.
    runtime_cap_target_aa: Optional[int] = None
    binder_max_aa: Optional[int] = None
    combined_aa: Optional[int] = None
    over_soft_warn: bool = False
    over_hard_cap: bool = False
    over_combined_cap: bool = False
    # The estimate overruns the wall-clock the container is killed at
    # (``SizeEnvelope.runtime_ceiling_s``). A refusal, like the two caps above,
    # and the successor to the ``over_runtime_cap`` retired by the
    # tier-collapse PR -- but keyed on a timeout read out of the pipeline that
    # actually runs, not on a policy view of how long a job may take.
    over_runtime_ceiling: bool = False
    runtime_estimate_min: Optional[float] = None
    runtime_basis: Optional[str] = None             # e.g. "100 designs"
    # WHAT ``residue_count`` COUNTED. "selection" when a chain/residue contig
    # narrowed it, "chains" when the whole named chain(s) were counted because
    # no contig was declared. Surfaced because the two can differ by a factor
    # of several, and a refusal the user cannot reconcile with what they typed
    # is a refusal they will work around by hand-trimming their PDB.
    size_basis: str = "chains"
    selection_label: Optional[str] = None           # e.g. "A236-300,B236-300"
    contrastive_max_complex_aa: Optional[int] = None
    contrastive_hard_cap_complex_aa: Optional[int] = None
    contrastive_total_aa: Optional[int] = None
    contrastive_hard_cap_total_aa: Optional[int] = None
    # NOTE: runtime_hard_cap_min + over_runtime_cap were retired by the
    # tier-collapse PR. Wall-clock is no longer a preflight block; long
    # campaigns are a legitimate user choice. The estimate above stays
    # as advisory copy in the panel.
    gpu: Optional[str] = None
    warn_message: Optional[str] = None              # human prose for the panel
    hard_fail_message: Optional[str] = None         # human prose for NEEDS_FIX


@dataclass
class PreflightVerdict:
    """The full verdict shown in the preflight panel + used as the gate."""
    kind: VerdictKind
    tool_slug: str
    target_chain: str
    cleanup: CleanupSummary
    hotspot_status: dict           # {"surviving": [...], "dropped": [...]}
    reason: Optional[str] = None
    suggested_fix: Optional[str] = None
    alphafold: Optional[AlphaFoldSuggestion] = None
    nearest_clean_residues: list = field(default_factory=list)
    gap_analysis: Optional[GapAnalysis] = None
    size_envelope: Optional[SizeEnvelopeStatus] = None
    remap: Optional[InputRemap] = None
    counter_target: Optional[CounterTargetSummary] = None

    @property
    def ok(self) -> bool:
        return self.kind is not VerdictKind.NEEDS_FIX


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

# MUST stay in lockstep with TOOL_RULES: BINDER_DESIGN_TOOLS is derived from
# TOOL_RULES.keys(), and preflight_for_tool indexes this dict AFTER its
# membership check but OUTSIDE the try — so a tool present there and missing
# here raises KeyError out of a function documented never to raise, 500ing the
# preflight endpoint and silently disabling the submit-time size gate.
_PREVIEW_FN = {
    "rfantibody":   normalize_for_rfantibody,
    "rfdiffusion":  normalize_for_rfdiffusion,
    "bindcraft":    normalize_for_bindcraft,
    "boltzgen":     normalize_for_boltzgen,
    "pxdesign":     normalize_for_pxdesign,
    "proteina":     normalize_for_proteina,
    "rfd4":         normalize_for_rfd4,
    "germinal":     normalize_for_germinal,
}


# Tools that get a server-side hard-gate preflight at submit. The binder
# design tools (incl. pxdesign) run the normalizer dry-run + structural
# gate via preflight_for_tool. boltz2 and mosaic take dedicated evaluators
# (boltz2: 1-based sequence positions; mosaic: native PDB/mmCIF author
# numbering, residue-identity hotspots, single-model + standard-AA/MSE check,
# and optional counter-target validation), so neither belongs in
# BINDER_DESIGN_TOOLS / _PREVIEW_FN.
PREFLIGHT_TOOLS: frozenset[str] = BINDER_DESIGN_TOOLS | frozenset({"boltz2", "mosaic"})


# ---------------------------------------------------------------------------
# Boltz-2 structural preflight
#
# Boltz-2 cofolds an antigen chain + binder sequences on A100-40GB. Its
# semantics differ from the binder-design tools in three ways that make
# the shared gate wrong for it:
#   - hotspots are 1-indexed SEQUENCE positions into the named antigen
#     chain (run_pipeline.hotspot_contacts does ag_res[p-1]), not original
#     PDB author numbering;
#   - hotspots are optional;
#   - only the named antigen chain is folded (run_pipeline.chain_seq reads
#     a single chain), so there is no contig builder / gap assertion.
# So boltz2 runs its own checks below rather than preflight_for_tool's.
# ---------------------------------------------------------------------------

# Boltz-2 cofold size envelope, applied to the TOTAL complex (antigen +
# the longest binder), since pair-representation memory scales with the
# whole token count, not the antigen alone. Anchors: standard open-source
# Boltz handles ~1600 tokens on 24GB VRAM (LMI4Boltz, bioRxiv 2025); on
# our A100-40GB that headroom covers ~1800 residues with margin. AF3-class
# models reach ~4352 tokens on 40GB only with host-memory spill, which the
# Modal boltz CLI does not enable, so 1800 stays conservative. The biggest
# realistic complex is well under this: the largest binder-design targets
# in the literature run ~600 to 700 aa (RFdiffusion/BindCraft: transferrin
# receptor, HER2 ECD, hemagglutinin) plus a binder up to 400 aa.
BOLTZ2_COMPLEX_HARD_CAP_AA = 1800
BOLTZ2_GPU = "A100-40GB"


def _ca_resnums_ordered(pdb_bytes: bytes) -> dict:
    """Per-chain author residue numbers bearing a CA atom, in file order.

    Mirrors run_pipeline.chain_seq exactly (ATOM ... CA lines, unique
    resnum per chain, first occurrence wins), so position ``i`` of a chain's
    list is the residue boltz2's 1-based hotspot position ``i + 1`` lands on.
    """
    seen: dict = {}
    order: dict = {}
    for raw in pdb_bytes.split(b"\n"):
        if not raw.startswith(b"ATOM"):
            continue
        if len(raw) < 26:
            continue
        try:
            line = raw.decode("ascii", errors="replace")
        except Exception:  # noqa: BLE001 - defensive
            continue
        if line[12:16].strip() != "CA":
            continue
        chain = line[21]
        try:
            resnum = int(line[22:26])
        except ValueError:
            continue
        if resnum in seen.setdefault(chain, set()):
            continue
        seen[chain].add(resnum)
        order.setdefault(chain, []).append(resnum)
    return order


def _preflight_boltz2(
    pdb_bytes: bytes, *, target_chain: str, hotspots: list,
    binder_max_aa: Optional[int] = None,
) -> PreflightVerdict:
    """Structural preflight for the Boltz-2 cofold tool. Never raises.

    ``binder_max_aa`` is the longest binder sequence to be folded against
    the antigen; the size cap is on the combined complex. When it is None
    (e.g. an AJAX preflight fired before binders are entered) the cap falls
    back to the antigen alone.
    """
    antigen_chain = (target_chain or "A").strip() or "A"
    ordered = _ca_resnums_ordered(pdb_bytes)
    counts = {c: len(v) for c, v in ordered.items()}

    def _verdict(kind: VerdictKind, **kw) -> PreflightVerdict:
        base = dict(
            tool_slug="boltz2",
            target_chain=antigen_chain,
            cleanup=CleanupSummary(),
            hotspot_status={"surviving": [], "dropped": []},
        )
        base.update(kw)
        return PreflightVerdict(kind=kind, **base)

    n_antigen = counts.get(antigen_chain, 0)
    if n_antigen == 0:
        present = sorted(counts.keys())
        if present:
            fix = (
                f"This PDB has protein chain(s) {', '.join(present)}. "
                f"Type one of those as the antigen chain."
            )
        else:
            fix = (
                "Confirm the upload is a protein structure (ATOM records "
                "with CA atoms), not a ligand-only file."
            )
        return _verdict(
            VerdictKind.NEEDS_FIX,
            reason=(
                f"Antigen chain {antigen_chain!r} has no protein residues "
                f"in this PDB."
            ),
            suggested_fix=fix,
        )

    binder_aa = binder_max_aa if (binder_max_aa and binder_max_aa > 0) else 0
    total_aa = n_antigen + binder_aa
    if total_aa > BOLTZ2_COMPLEX_HARD_CAP_AA:
        if binder_aa:
            reason = (
                f"The antigen (chain {antigen_chain}, {n_antigen} residues) "
                f"plus the largest binder ({binder_aa} residues) is "
                f"{total_aa} residues, above the {BOLTZ2_COMPLEX_HARD_CAP_AA}"
                f"-residue Boltz-2 cofold envelope on {BOLTZ2_GPU}. The "
                f"complex would likely run out of GPU memory."
            )
        else:
            reason = (
                f"Antigen chain {antigen_chain} has {n_antigen} residues, "
                f"above the {BOLTZ2_COMPLEX_HARD_CAP_AA}-residue Boltz-2 "
                f"cofold envelope on {BOLTZ2_GPU}. The complex would likely "
                f"run out of GPU memory."
            )
        return _verdict(
            VerdictKind.NEEDS_FIX,
            reason=reason,
            suggested_fix=(
                f"Trim chain {antigen_chain} to the epitope domain you want "
                f"to fold against, or fold a smaller antigen."
            ),
        )

    # Multi-chain antigen. run_pipeline.chain_seq folds ONLY the named
    # chain, so any other protein chain in the upload is silently dropped.
    # Flag it upfront (the boltz2 form has no preflight panel and a
    # successful submit redirects, so a hard block is the only point we
    # can surface this before the run). Tiny incidental chains (< 2 res)
    # are ignored so a stray crystallographic fragment does not block.
    other_chains = sorted(
        c for c, n in counts.items() if c != antigen_chain and n >= 2
    )
    if other_chains:
        listed = sorted({antigen_chain, *other_chains})
        return _verdict(
            VerdictKind.NEEDS_FIX,
            reason=(
                f"This antigen PDB has protein chains {', '.join(listed)}. "
                f"Boltz-2 folds only the single antigen chain you name "
                f"(chain {antigen_chain}); chain(s) "
                f"{', '.join(other_chains)} would be dropped."
            ),
            suggested_fix=(
                f"Upload a PDB containing just chain {antigen_chain}, or set "
                f"the antigen chain to the one you want. Binder sequences go "
                f"in the Binder sequences field, not the antigen PDB."
            ),
        )

    surviving: list = []
    out_of_range: list = []
    for h in hotspots or []:
        try:
            n = int(h)
        except (TypeError, ValueError):
            out_of_range.append(h)
            continue
        if 1 <= n <= n_antigen:
            surviving.append(n)
        else:
            out_of_range.append(n)
    if out_of_range:
        return _verdict(
            VerdictKind.NEEDS_FIX,
            hotspot_status={"surviving": surviving, "dropped": out_of_range},
            reason=(
                f"Hotspot position(s) {out_of_range} are outside antigen "
                f"chain {antigen_chain}, which has {n_antigen} residues."
            ),
            suggested_fix=(
                f"Boltz-2 hotspots are sequence positions counted from 1, "
                f"so use values between 1 and {n_antigen}."
            ),
        )

    # A boltz2 hotspot is a 1-based position into the antigen chain's CA
    # order, NOT an author residue number, so "241" reaches the model as
    # whatever residue sits 241st. Name the residue each typed position
    # actually lands on — but only where that differs from what was typed.
    # A chain numbered 1..N with nothing missing is the common case and every
    # line there reads "you typed 12 -> A12", which is how a panel teaches
    # people to skip it on the files where it does differ. Those get one line
    # saying the two scales coincide instead, which is still the reassurance a
    # user who typed an author number came for. That test is whole-chain, not
    # per-hotspot: a chain that starts at 1 but has a gap coincides only up to
    # the gap, so suppressing rows hotspot-by-hotspot would print the
    # reassurance on a file whose later positions really do shift. Enforced by
    # tests/test_input_remap_visible.py
    # ::test_boltz2_still_names_every_position_when_the_chain_has_a_gap.
    remap = InputRemap()
    author = ordered.get(antigen_chain, [])
    coincides = author == list(range(1, len(author) + 1))
    if coincides:
        if surviving:
            remap.notes.append(
                f"Boltz-2 reads a hotspot as a position counted from 1 along "
                f"chain {antigen_chain}, not as a residue number. On this "
                f"file the two are the same, so "
                f"{', '.join(str(n) for n in surviving)} reach the model as "
                f"the residues you numbered."
            )
    else:
        for n in surviving:
            remap.hotspots.append({
                "typed": str(n),
                "means": f"{antigen_chain}{author[n - 1]}",
                "why": (
                    f"Boltz-2 hotspots are positions counted from 1 along "
                    f"chain {antigen_chain}, not residue numbers from your "
                    f"file"
                ),
            })
        if author:
            remap.notes.append(
                f"Chain {antigen_chain} is numbered {author[0]}-{author[-1]} "
                f"in your file but has {len(author)} residues, so its "
                f"positions (1-{len(author)}) and its residue numbers are "
                f"different scales."
            )
    return _verdict(
        VerdictKind.READY,
        hotspot_status={"surviving": surviving, "dropped": []},
        remap=remap,
    )


# ---------------------------------------------------------------------------
# Mosaic structural preflight
#
# Mosaic (escalante-bio/mosaic + Boltz-2 + SolubleMPNN) parses both PDB and
# mmCIF natively without silent renumbering or MODRES remapping, requires a
# single-model file and standard amino acids (+ MSE), verifies hotspots by
# author residue number (with optional insertion code and residue identity),
# and supports an optional counter-target structure in contrastive mode.
# Caps below are provisional (untested) until Rung 2 to 3 staging measures
# peak VRAM on cloud GPU.
# ---------------------------------------------------------------------------

MOSAIC_MIN_TARGET_AA = 15
MOSAIC_TARGET_SOFT_WARN_AA = 350
MOSAIC_TARGET_HARD_CAP_AA = 500
MOSAIC_COMBINED_HARD_CAP_AA = 600
MOSAIC_CONTRASTIVE_COMPLEX_CAP_AA = 450
MOSAIC_CONTRASTIVE_TOTAL_CAP_AA = 800


def _mosaic_extract_residues_from_bytes(data: bytes, chain_id: str):
    """Parse PDB or mmCIF bytes using Mosaic's exact pure-Python extractor."""
    from tools.mosaic import run_pipeline as _mrp  # noqa: PLC0415

    text = data.decode("utf-8", errors="replace")
    is_cif = "_atom_site." in text or any(
        line.lstrip().lower().startswith("data_") for line in text.splitlines()[:40]
    )
    residues = (
        _mrp._extract_residues_from_cif(text, chain_id)
        if is_cif
        else _mrp._extract_residues_from_pdb(text, chain_id)
    )
    if not residues:
        raise ValueError(
            f"Chain {chain_id!r} was not found or contains no polymer CA residues."
        )
    return residues


def _mosaic_check_one_structure(
    data: bytes,
    *,
    chain_id: str,
    raw_hotspots,
    label: str,
) -> tuple[Optional[list], Optional[list], Optional[str], Optional[str]]:
    """Validate one structure (target or counter-target) for Mosaic.

    Returns ``(residues, resolved_hotspots, reason, suggested_fix)``.
    """
    from tools.mosaic import run_pipeline as _mrp  # noqa: PLC0415

    try:
        clean_chain = _mrp._validate_chain_id(chain_id, f"{label} chain")
    except ValueError as exc:
        return (
            None,
            None,
            str(exc),
            f"Enter a single {label.lower()} chain ID (1 to 4 letters or digits, such as A).",
        )

    try:
        residues = _mosaic_extract_residues_from_bytes(data, clean_chain)
    except ValueError as exc:
        msg = str(exc)
        if "model" in msg.lower():
            fix = "Export a single structural model (for example model 1) and upload it again."
        else:
            fix = (
                f"Check that your {label.lower()} structure contains polymer "
                f"chain {clean_chain!r} in valid PDB or mmCIF format."
            )
        return None, None, f"{label} structure error: {msg}", fix

    if len(residues) < MOSAIC_MIN_TARGET_AA:
        return (
            None,
            None,
            (
                f"{label} chain {clean_chain} has only {len(residues)} polymer "
                f"residue(s), below the {MOSAIC_MIN_TARGET_AA}-residue minimum."
            ),
            f"Upload a {label.lower()} chain with at least {MOSAIC_MIN_TARGET_AA} residues.",
        )

    bad_modres = [
        f"{r.resname_3} {r.author_resseq}{r.icode}"
        for r in residues
        if r.resname_1 == "X"
    ]
    if bad_modres:
        shown = ", ".join(bad_modres[:6])
        suffix = f" (and {len(bad_modres) - 6} more)" if len(bad_modres) > 6 else ""
        return (
            None,
            None,
            (
                f"{label} chain {clean_chain} contains non-standard polymer "
                f"residue(s): {shown}{suffix}. Mosaic supports the 20 standard "
                "amino acids plus selenomethionine (MSE)."
            ),
            (
                "Mutate or strip modified residues (such as SEP, TPO, PTR, "
                "CME, or CSO) to their standard parent amino acids before uploading."
            ),
        )

    try:
        specs = _mrp.parse_hotspot_specs(raw_hotspots)
        resolved = _mrp.resolve_and_verify_hotspots(specs, clean_chain, residues)
    except ValueError as exc:
        return (
            None,
            None,
            f"{label} hotspot error: {exc}",
            (
                "Use author-numbered residue IDs present on the named chain "
                "(for example 54, A54, A:54, 52A, or A:L54), or leave hotspots blank."
            ),
        )

    return residues, resolved, None, None


def _preflight_mosaic(
    pdb_bytes: bytes,
    *,
    target_chain: str,
    hotspots,
    binder_max_aa: Optional[int] = None,
    preset: Optional[str] = None,
    counter_pdb_bytes: Optional[bytes] = None,
    counter_target_chain: Optional[str] = None,
    counter_hotspots=None,
    counter_source_label: Optional[str] = None,
) -> PreflightVerdict:
    """Dedicated structural preflight for Mosaic (Mode A and Mode B). Never raises."""
    chain = (target_chain or "A").strip() or "A"
    is_contrastive = (preset or "").strip() == "contrastive" or counter_pdb_bytes is not None

    def _verdict(kind: VerdictKind, **kw) -> PreflightVerdict:
        base = dict(
            tool_slug="mosaic",
            target_chain=chain,
            cleanup=CleanupSummary(),
            hotspot_status={"surviving": [], "dropped": []},
        )
        base.update(kw)
        return PreflightVerdict(kind=kind, **base)

    if len(chain.replace(",", " ").split()) > 1:
        return _verdict(
            VerdictKind.NEEDS_FIX,
            reason=(
                f"Mosaic optimizes against one target chain per structure, "
                f"not multiple chains ({chain!r})."
            ),
            suggested_fix="Enter a single target chain ID (for example A).",
        )

    residues, resolved, reason, fix = _mosaic_check_one_structure(
        pdb_bytes, chain_id=chain, raw_hotspots=hotspots, label="Target"
    )
    if reason is not None or residues is None or resolved is None:
        return _verdict(VerdictKind.NEEDS_FIX, reason=reason, suggested_fix=fix)

    n_target = len(residues)
    binder_aa = int(binder_max_aa) if (binder_max_aa and int(binder_max_aa) > 0) else 65
    combined_aa = n_target + binder_aa

    surviving = [
        f"{h.chain}:{h.resname_1}{h.author_resseq}{h.icode}" for h in resolved
    ]
    cleanup = CleanupSummary(
        residues_kept_on_target_chain=n_target,
    )

    if n_target > MOSAIC_TARGET_HARD_CAP_AA:
        size = SizeEnvelopeStatus(
            residue_count=n_target,
            soft_warn_target_aa=MOSAIC_TARGET_SOFT_WARN_AA,
            hard_cap_target_aa=MOSAIC_TARGET_HARD_CAP_AA,
            hard_cap_combined_aa=MOSAIC_COMBINED_HARD_CAP_AA,
            binder_max_aa=binder_aa,
            combined_aa=combined_aa,
            over_hard_cap=True,
        )
        return _verdict(
            VerdictKind.NEEDS_FIX,
            cleanup=cleanup,
            hotspot_status={"surviving": surviving, "dropped": []},
            size_envelope=size,
            reason=(
                f"Target chain {chain} has {n_target} residues, above the "
                f"{MOSAIC_TARGET_HARD_CAP_AA}-residue Mosaic envelope on cloud GPU."
            ),
            suggested_fix=(
                f"Trim chain {chain} to the domain containing your epitope "
                f"({MOSAIC_TARGET_HARD_CAP_AA} residues or fewer) and upload again."
            ),
        )

    if combined_aa > MOSAIC_COMBINED_HARD_CAP_AA:
        size = SizeEnvelopeStatus(
            residue_count=n_target,
            soft_warn_target_aa=MOSAIC_TARGET_SOFT_WARN_AA,
            hard_cap_target_aa=MOSAIC_TARGET_HARD_CAP_AA,
            hard_cap_combined_aa=MOSAIC_COMBINED_HARD_CAP_AA,
            binder_max_aa=binder_aa,
            combined_aa=combined_aa,
            over_combined_cap=True,
        )
        return _verdict(
            VerdictKind.NEEDS_FIX,
            cleanup=cleanup,
            hotspot_status={"surviving": surviving, "dropped": []},
            size_envelope=size,
            reason=(
                f"Target chain {chain} ({n_target} residues) plus maximum binder "
                f"length ({binder_aa} residues) totals {combined_aa} residues, "
                f"above the {MOSAIC_COMBINED_HARD_CAP_AA}-residue Mosaic complex "
                "envelope on cloud GPU."
            ),
            suggested_fix=(
                "Trim the target chain to the epitope domain or shorten the "
                "maximum binder length."
            ),
        )

    warn_msg: Optional[str] = None
    over_soft = n_target > MOSAIC_TARGET_SOFT_WARN_AA
    if over_soft:
        warn_msg = (
            f"Target chain {chain} has {n_target} residues. Trimming to the "
            "epitope domain reduces GPU memory pressure and speeds up optimization."
        )

    counter_target: Optional[CounterTargetSummary] = None
    contrastive_envelope_fields: dict = {}
    if is_contrastive and counter_pdb_bytes is not None:
        c_chain = (counter_target_chain or "A").strip() or "A"
        c_res, c_resolved, c_reason, c_fix = _mosaic_check_one_structure(
            counter_pdb_bytes,
            chain_id=c_chain,
            raw_hotspots=counter_hotspots,
            label="Counter-target",
        )
        if c_reason is not None or c_res is None or c_resolved is None:
            return _verdict(
                VerdictKind.NEEDS_FIX,
                cleanup=cleanup,
                hotspot_status={"surviving": surviving, "dropped": []},
                reason=c_reason,
                suggested_fix=c_fix,
            )
        n_counter = len(c_res)
        c_surviving = [
            f"{h.chain}:{h.resname_1}{h.author_resseq}{h.icode}"
            for h in c_resolved
        ]
        counter_target = CounterTargetSummary(
            chain=c_chain,
            residue_count=n_counter,
            hotspots_surviving=c_surviving,
            source_label=(counter_source_label or "").strip() or None,
        )
        max_complex = max(n_target, n_counter) + binder_aa
        total_dual = n_target + n_counter + 2 * binder_aa
        contrastive_envelope_fields = {
            "contrastive_max_complex_aa": max_complex,
            "contrastive_hard_cap_complex_aa": MOSAIC_CONTRASTIVE_COMPLEX_CAP_AA,
            "contrastive_total_aa": total_dual,
            "contrastive_hard_cap_total_aa": MOSAIC_CONTRASTIVE_TOTAL_CAP_AA,
        }
        if (
            max_complex > MOSAIC_CONTRASTIVE_COMPLEX_CAP_AA
            or total_dual > MOSAIC_CONTRASTIVE_TOTAL_CAP_AA
        ):
            size = SizeEnvelopeStatus(
                residue_count=n_target,
                soft_warn_target_aa=MOSAIC_TARGET_SOFT_WARN_AA,
                hard_cap_target_aa=MOSAIC_TARGET_HARD_CAP_AA,
                hard_cap_combined_aa=MOSAIC_COMBINED_HARD_CAP_AA,
                binder_max_aa=binder_aa,
                combined_aa=combined_aa,
                over_combined_cap=True,
                **contrastive_envelope_fields,
            )
            return _verdict(
                VerdictKind.NEEDS_FIX,
                cleanup=cleanup,
                hotspot_status={"surviving": surviving, "dropped": []},
                size_envelope=size,
                counter_target=counter_target,
                reason=(
                    f"Contrastive mode evaluates both target ({n_target} aa) and "
                    f"counter-target ({n_counter} aa) with the binder ({binder_aa} aa) "
                    "in each optimization step, exceeding the provisional cloud GPU "
                    f"envelope (max single complex {MOSAIC_CONTRASTIVE_COMPLEX_CAP_AA} aa, "
                    f"combined dual total {MOSAIC_CONTRASTIVE_TOTAL_CAP_AA} aa)."
                ),
                suggested_fix=(
                    "Trim both structures to their homologous binding domains or "
                    "reduce maximum binder length."
                ),
            )

    size = SizeEnvelopeStatus(
        residue_count=n_target,
        soft_warn_target_aa=MOSAIC_TARGET_SOFT_WARN_AA,
        hard_cap_target_aa=MOSAIC_TARGET_HARD_CAP_AA,
        hard_cap_combined_aa=MOSAIC_COMBINED_HARD_CAP_AA,
        binder_max_aa=binder_aa,
        combined_aa=combined_aa,
        over_soft_warn=over_soft,
        warn_message=warn_msg,
        **contrastive_envelope_fields,
    )
    return _verdict(
        VerdictKind.READY,
        cleanup=cleanup,
        hotspot_status={"surviving": surviving, "dropped": []},
        size_envelope=size,
        counter_target=counter_target,
    )


def preflight_for_tool(
    tool_slug: str,
    pdb_bytes: bytes,
    *,
    target_chain: str,
    hotspots: list,
    binder_max_aa: Optional[int] = None,
    num_designs: Optional[int] = None,
    target_segments: Optional[list] = None,
    offer_alphafold: bool = True,
    preset: Optional[str] = None,
    counter_pdb_bytes: Optional[bytes] = None,
    counter_target_chain: Optional[str] = None,
    counter_hotspots=None,
    counter_source_label: Optional[str] = None,
) -> PreflightVerdict:
    """Top-level entry. Returns a PreflightVerdict for the named binder tool.

    ``pdb_bytes`` is the raw upload (post-CIF-conversion if applicable —
    tools-hub does the CIF→PDB conversion at upload time before calling
    this). ``hotspots`` is the user-typed list of integers; empty list is
    valid for boltzgen, required non-empty for the other three.

    ``binder_max_aa`` is the maximum binder length the user picked on the
    form; when provided, the combined-budget cap fires if
    (target_aa + binder_max_aa) exceeds the tool's combined ceiling.
    ``num_designs`` is the requested design count; when provided, the
    panel surfaces a runtime estimate. Both default to None so existing
    callers keep working without payload-shape changes.

    ``target_segments`` is the chain/residue contig the run will design
    against, as ``[(chain, lo, hi), ...]`` with None bounds for a whole chain
    (proteina's validator returns exactly this as ``_target_segments``). When
    given, the SIZE ENVELOPE sizes the selection rather than the whole upload —
    those differ whenever a user uploads a full structure and designs against
    part of it, and sizing the upload refuses runs that would have fitted. None
    means no contig was declared, which is the whole-chain default; the
    envelope then counts the named chains, which over-counts rather than under-
    counts and so can never let an oversized run through. Everything else here
    (gaps, hotspots, min residues, cleanup) still reads the whole named chains,
    because those checks are about the structure's integrity, not its size.

    On any unexpected error (parser blow-up, etc.) returns a NEEDS_FIX
    verdict with the underlying message — never raises.

    ``offer_alphafold=False`` builds no AlphaFold suggestion, so neither the
    swap button nor the prose that points at it appears. /prep passes it: it
    has no submit that reads the swap's reuse token.
    """
    if tool_slug == "boltz2":
        # Dedicated evaluator: sequence-position hotspots, optional
        # hotspots, single antigen chain. binder_max_aa caps the combined
        # complex; num_designs does not apply.
        return _preflight_boltz2(
            pdb_bytes, target_chain=target_chain, hotspots=hotspots,
            binder_max_aa=binder_max_aa,
        )
    if tool_slug == "mosaic":
        return _preflight_mosaic(
            pdb_bytes,
            target_chain=target_chain,
            hotspots=hotspots,
            binder_max_aa=binder_max_aa,
            preset=preset,
            counter_pdb_bytes=counter_pdb_bytes,
            counter_target_chain=counter_target_chain,
            counter_hotspots=counter_hotspots,
            counter_source_label=counter_source_label,
        )
    if tool_slug not in BINDER_DESIGN_TOOLS:
        # Defensive: if a caller asks us to gate a tool not in the list,
        # fall back to a no-op READY. Cheaper than enforcing per-call and
        # keeps the gate composable.
        return PreflightVerdict(
            kind=VerdictKind.READY,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=CleanupSummary(),
            hotspot_status={"surviving": list(hotspots), "dropped": []},
        )

    rules = TOOL_RULES[tool_slug]
    preview = _PREVIEW_FN[tool_slug]
    af_suggestion = (
        _maybe_alphafold(pdb_bytes, target_chain) if offer_alphafold else None
    )
    target_chain = (target_chain or "").strip()

    # ---- multi-chain: model capability AND container capability -------------
    # A multi-chain target is allowed only when BOTH flags say yes. They are
    # different claims and conflating them is what produced this gate:
    #
    #   multi_chain_supported        — can the MODEL do it (upstream truth)
    #   multi_chain_container_ready  — can OUR IMAGE do it (what actually bills)
    #
    # Before the multi-chain work, a refusal came for free from a bug rather
    # than from any flag — multi_chain_supported had no reader anywhere in its
    # history. Every consumer here and in pipeline_normalize compared the whole
    # target_chain string against a one-letter chain id, so "A B" matched no
    # chain, the normalizer dropped them all and raised, and the verdict came
    # back NEEDS_FIX ("Target chain 'A B' isn't in this PDB") — wrong prose,
    # right outcome. That covered the 5 tools registered at the time; proteina
    # was not in BINDER_DESIGN_TOOLS at all and fell through to a no-op READY.
    #
    # Teaching THIS repo's consumers to split on whitespace was correct, but it
    # was only ever half the job: the containers that run the job are built
    # from the sibling repo llm-proteinDesigner, whose
    # backend/pdb_utils/pipeline_normalize.py still does exact-match on the
    # chain (:301) and raises (:383). Verified by executing that module against
    # a clean two-chain PDB — "A" normalizes, "A B" raises ValueError — for
    # rfdiffusion, boltzgen, pxdesign and rfantibody (bindcraft ships from a
    # separate prebuilt image and is gated as unverified). So without this gate
    # a multi-chain target does not get refused, it gets a campaign created, a
    # wallet hold placed, a shard dispatched, and a container that dies. Of the
    # 5 tools this blocks, 4 declare multi_chain_supported=True — the models
    # can do it, our images cannot. Only proteina, whose container lives in
    # this repo and was proven on a live A100, is genuinely ready.
    #
    # This is a STOPGAP. The real fix is to port the multi-chain normalizer to
    # llm-proteinDesigner and rebuild those images; then flip
    # multi_chain_container_ready and this gate opens on its own.
    chain_ids = _chain_tokens(target_chain)
    blocked = _multi_chain_block(rules, chain_ids, tool_slug)
    if blocked is not None:
        reason, fix = blocked
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=CleanupSummary(),
            hotspot_status={"surviving": [], "dropped": list(hotspots)},
            reason=reason,
            suggested_fix=fix,
            alphafold=af_suggestion,
        )

    # Write to a tmp file so pipeline_normalize.normalize_for_*'s
    # BiopythonParser can stream it. Cleanup is best-effort; on Windows
    # we tolerate a tmp leak in the rare case the parser kept the fd.
    tmp_in = tempfile.NamedTemporaryFile(
        prefix="preflight_", suffix=".pdb", delete=False,
    )
    try:
        tmp_in.write(pdb_bytes)
        tmp_in.close()
        try:
            report = preview(tmp_in.name, None, target_chain=target_chain)
        except ValueError as exc:
            # Normalizer raised because target chain absent / no protein.
            # Map to NEEDS_FIX with the underlying message.
            return _verdict_from_normalizer_value_error(
                tool_slug, target_chain, exc, pdb_bytes, af_suggestion,
            )
        except Exception as exc:
            logger.exception("preflight unexpected error tool=%s", tool_slug)
            return PreflightVerdict(
                kind=VerdictKind.NEEDS_FIX,
                tool_slug=tool_slug,
                target_chain=target_chain,
                cleanup=CleanupSummary(),
                hotspot_status={"surviving": [], "dropped": list(hotspots)},
                reason=(
                    f"Couldn't pre-flight your upload "
                    f"({type(exc).__name__}). The file may be malformed."
                ),
                suggested_fix=(
                    "Open the PDB in PyMOL or ChimeraX, save a clean copy, "
                    "and re-upload."
                ),
                alphafold=af_suggestion,
            )
    finally:
        try:
            os.unlink(tmp_in.name)
        except OSError:
            pass

    cleanup = _summarize_cleanup(report)
    # Sum across every named chain — see _chain_tokens(). The size envelope
    # below wants the whole target's residue count, which for a multi-chain
    # target is the total, not any one chain's.
    kept = sum(
        report.residues_kept_per_chain.get(c, 0)
        for c in _chain_tokens(target_chain)
    )

    # ---- min residues (per-tool floor) -------------------------------------
    if kept < rules.min_target_aa:
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=cleanup,
            hotspot_status={"surviving": [], "dropped": list(hotspots)},
            reason=(
                f"After cleanup, chain {target_chain} has only {kept} "
                f"protein residue(s) — the model needs at least "
                f"{rules.min_target_aa} to design against."
            ),
            suggested_fix=(
                f"Confirm chain {target_chain} is the antigen, not a peptide "
                f"or ligand fragment. If your target really is small, the "
                f"peptide / mini-binder presets on other tools may fit better."
            ),
            alphafold=af_suggestion,
        )

    # ---- size envelope (hard cap + combined budget + runtime estimate) -----
    # Sized on the CONTIG'S SELECTION when one was declared, not on the upload.
    # ``kept`` above stays the whole-chain count: the min-residue floor asks
    # "is this a real target at all", which is a question about the file.
    selected_aa, selection_label = _selection_residue_count(
        pdb_bytes, target_chain, target_segments or [],
    )
    size_envelope = _check_size_envelope(
        rules, selected_aa if selected_aa is not None else kept,
        binder_max_aa=binder_max_aa, num_designs=num_designs,
        size_basis="selection" if selected_aa is not None else "chains",
        selection_label=selection_label,
    )
    if (
        size_envelope.over_hard_cap
        or size_envelope.over_combined_cap
        or size_envelope.over_runtime_ceiling
    ):
        fit_aa = _fit_target_aa(rules, size_envelope, num_designs)
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=cleanup,
            hotspot_status={"surviving": [], "dropped": list(hotspots)},
            reason=size_envelope.hard_fail_message,
            # The fix now leads with narrowing the SELECTION, which is the
            # action that actually resolves this and needs no new file — the
            # gate sizes the contig, so typing a smaller range is enough. The
            # AlphaFold half is only offered when there IS a suggestion
            # attached; it used to be printed unconditionally next to
            # ``alphafold=None``, pointing at a control the panel never
            # rendered.
            suggested_fix=(
                (
                    f"Narrow the target region to the part you want to design "
                    f"against — e.g. one domain rather than "
                    f"{size_envelope.selection_label or 'the whole structure'}"
                    + (
                        f" — and keep it at or under {fit_aa} residues."
                        if fit_aa is not None
                        # ``None`` means the count is the lever and the reason
                        # above already names the count that fits; a residue
                        # budget printed here is one this target is already
                        # under.
                        else ", or ask for the design count named above."
                    )
                )
                + (
                    " You can also use the AlphaFold model below and trim that "
                    "to the epitope domain."
                    if af_suggestion else ""
                )
            ),
            alphafold=af_suggestion,
            size_envelope=size_envelope,
        )

    # ---- internal gap analysis --------------------------------------------
    gap_analysis = _check_internal_gaps(
        pdb_bytes, target_chain, hotspots, rules,
    )
    if gap_analysis.causes_hard_fail:
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=cleanup,
            hotspot_status={"surviving": [], "dropped": list(hotspots)},
            reason=gap_analysis.hard_fail_message,
            suggested_fix=(
                f"Use the AlphaFold model below — it's a single-conformation "
                f"structure with no missing residues."
                if af_suggestion
                else (
                    "Find an alternative PDB entry without internal disorder, "
                    "or use the same UniProt's AlphaFold model."
                )
            ),
            alphafold=af_suggestion,
            gap_analysis=gap_analysis,
            size_envelope=size_envelope,
        )

    # ---- hotspot validation ------------------------------------------------
    # Walks raw bytes with the same backbone-completeness rules
    # pipeline_normalize applies, so we don't need a second normalizer
    # invocation. Quick and avoids a second tmp file.
    surviving, dropped_hotspots = _check_hotspots(
        pdb_bytes, target_chain, hotspots,
    )

    if rules.hotspots_required and not hotspots:
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=cleanup,
            hotspot_status={"surviving": [], "dropped": []},
            reason="This tool needs at least one hotspot residue.",
            suggested_fix=(
                "Pick 1-5 residues on the epitope face you want the binder "
                "to contact, then type them comma-separated in the Hotspots "
                "field."
            ),
            alphafold=af_suggestion,
            gap_analysis=gap_analysis,
            size_envelope=size_envelope,
        )

    # A DROPPED HOTSPOT SPLITS INTO TWO CAUSES THAT DESERVE OPPOSITE VERDICTS,
    # and the sentence this branch prints has always named both without ever
    # separating them — "either the number is outside that chain's numbering,
    # or its backbone is incomplete".
    #
    #   ABSENT      the chain the token will be SENT AS has no such residue.
    #               Nothing downstream can resolve it. ``build_payload`` ships
    #               the token verbatim, so the run is already paid for by the
    #               time anything notices: proteina's in-container
    #               ``missing_hotspots`` guard refuses it with the A100 hot,
    #               and boltzgen raises in ``build_yaml_spec`` (llm-proteinDesigner
    #               ``docker/boltzgen/run_pipeline.py``) ("Hotspot
    #               residue(s) ... are not present after structure cleanup").
    #               HARD FAIL FOR EVERY TOOL, ``hotspots_required`` or not:
    #               that flag answers "does this tool need a hotspot at all",
    #               which is a different question from "is the one we were
    #               given usable".
    #
    #   INCOMPLETE  the residue is on the chain, with a CA, and only its
    #               backbone is short of N/CA/C/O. Whether that is fatal is a
    #               PER-TOOL fact — ``rules.hotspot_needs_full_backbone`` — and
    #               it is emphatically not ``hotspots_required``, which was the
    #               first thing this branch reached for.
    #
    #               Executed, not assumed, on a chain whose residue 30 has
    #               N/CA/C and no O. boltzgen and pxdesign run
    #               ``pipeline_normalize`` in-container and its renumber_map
    #               comes back with no ``("A", 30)``, so boltzgen raises at the
    #               line above — refusing them here is right even though
    #               boltzgen is hotspots-OPTIONAL. Run against BOTH copies of
    #               that module, because they are not byte-identical: this
    #               repo's vendored ``shared/pipeline_normalize.py`` and the
    #               sibling's ``backend/pdb_utils/pipeline_normalize.py`` that
    #               the image actually mounts. Same answer from each — one
    #               residue dropped on chain A, no ``("A", 30)`` in the map.
    #               proteina never calls that
    #               module: it selects by CA and matches ``missing_hotspots``
    #               against the result, which returns ``[]`` for ``"A30"``, so
    #               the run is accepted and correctly constrained. Missing O
    #               atoms are routine (terminal residues, disordered loops), so
    #               refusing proteina here refuses ordinary paid work that
    #               trunk ran successfully — and a false refusal on a design
    #               path costs more than the failure it would prevent.
    #
    #   AT-ORIGIN   the residue IS numbered on the chain, and every CA record
    #               for it sits at 0,0,0 — the placeholder for a residue the
    #               structure names but never resolved. Same HARD FAIL as
    #               ABSENT (nothing is designed against the coordinate origin;
    #               such a run completes, scores, and looks successful while
    #               aimed at nothing), and it was filed under ABSENT until the
    #               third bucket existed. That was a lying sentence: it told
    #               the user their number was outside the chain's numbering
    #               about a residue plainly numbered there, and sent them off
    #               to re-pick a number that was never the problem. The verdict
    #               was right and the wording was not, so only the wording
    #               changed.
    #
    # The alternative for the absent case — stripping the dead hotspot and
    # running an open search — is worse than refusing: it silently redesigns
    # the run the user asked for, and an untargeted design still completes and
    # still scores, so nothing downstream would ever reveal it.
    absent_hotspots, incomplete_hotspots, origin_hotspots = (
        _split_dropped_hotspots(pdb_bytes, target_chain, dropped_hotspots)
        if dropped_hotspots else ([], [], [])
    )

    if absent_hotspots or origin_hotspots or (
        incomplete_hotspots and rules.hotspot_needs_full_backbone
    ):
        # One or more user-picked hotspots didn't survive cleanup. Suggest
        # nearby clean residues on the same chain.
        nearest = _nearest_clean_residues(
            pdb_bytes, target_chain, dropped_hotspots, surviving,
        )
        nearest_str = (
            ", ".join(str(r) for r in nearest)
            if nearest
            else "(no clean neighbours found within ±10 of the dropped residues)"
        )
        absent_str = ", ".join(str(h) for h in absent_hotspots)
        incomplete_str = ", ".join(str(h) for h in incomplete_hotspots)
        origin_str = ", ".join(str(h) for h in origin_hotspots)
        # DON'T BLAME THE FILE FOR A NUMBER THAT WAS NEVER IN IT, don't blame
        # the numbering for a backbone that really is broken, and don't blame
        # EITHER for a residue that is numbered and modelled at nothing. Each
        # cause sends the user somewhere different — re-pick the residue vs.
        # repair or replace the structure vs. supply one that resolves the
        # residue at all — so each gets its own sentence. Built as a list and
        # joined rather than as one branch per combination: three causes are
        # seven combinations, and the sentence for a cause must not depend on
        # which other causes happen to be present beside it.
        clauses: list = []
        if absent_hotspots:
            clauses.append(
                f"Hotspot residue(s) {absent_str} can't be used on this "
                f"target: the chain each one names has no residue with that "
                f"number, so it is outside that chain's numbering."
            )
        if origin_hotspots:
            clauses.append(
                f"Hotspot residue(s) {origin_str} can't be used on this "
                f"target: the chain does number them, but every CA they have "
                f"sits at 0,0,0 — the placeholder this file uses for a residue "
                f"it never resolved — so there is no actual position on the "
                f"surface to aim a binder at."
            )
        if incomplete_hotspots:
            # The lead-in differs only because this clause may follow another
            # one; the claim it makes is the same either way.
            clauses.append(
                (
                    f"{incomplete_str} is on its chain but was dropped during "
                    f"cleanup because the backbone is incomplete in this PDB, "
                    f"and {rules.slug} needs a complete N/CA/C/O backbone at "
                    f"every hotspot."
                )
                if clauses
                else (
                    f"Hotspot residue(s) {incomplete_str} were dropped during "
                    f"cleanup because their backbone is incomplete in this "
                    f"PDB. {rules.slug.title()} needs a complete N/CA/C/O "
                    f"backbone at every hotspot."
                )
            )
        reason = " ".join(clauses)
        if len(chain_ids) > 1 and any(
            split_hotspot(h, chain_ids)[0] is None for h in dropped_hotspots
        ):
            # The attribution rule, stated, because it is invisible otherwise
            # and it is the single likeliest reason a multi-chain user is
            # reading this sentence at all.
            reason += (
                f" A hotspot typed without a chain letter is read as chain "
                f"{chain_ids[0]}, the first of the {len(chain_ids)} chains "
                f"you named ({', '.join(chain_ids)})."
            )
        # NAME THE CHAINS THAT WERE ACTUALLY SEARCHED, not every chain in the
        # target. ``_nearest_clean_residues`` looks on the chain each dropped
        # hotspot lands on — its own for a prefixed token, the FIRST named one
        # for a bare number — so listing "A, B" beside a suggestion list drawn
        # from A alone reads as "there is nothing usable on B either", which
        # the search never asked.
        searched = _hotspot_search_chains(dropped_hotspots, chain_ids)
        # "Pick a hotspot that exists" IS THE WRONG INSTRUCTION for a residue
        # that does exist and is merely unresolved — it sends the user back to
        # a number that was never the problem, and any other number they pick
        # in the same unresolved stretch fails identically. The remedy there is
        # a different structure, so the at-origin case names its own.
        fix_parts: list = []
        if absent_hotspots or incomplete_hotspots:
            fix_parts.append(
                "Pick a hotspot that exists, with a clean backbone, on the "
                "chain it names."
            )
        if origin_hotspots:
            fix_parts.append(
                f"Residue(s) {origin_str} are numbered in this file but carry "
                f"no modelled position, so re-picking the number won't help: "
                f"use a structure that resolves them — an AlphaFold model has "
                f"coordinates for every residue — or aim at a residue this "
                f"file does resolve."
            )
        fix_parts.append(
            f"Nearest usable residues on chain(s) "
            f"{', '.join(searched) or target_chain}: {nearest_str}."
        )
        fix = " ".join(fix_parts)
        if len(chain_ids) > 1:
            fix += (
                f" Prefix a hotspot with its chain to place it exactly — "
                f"e.g. {chain_ids[1]}264 for chain {chain_ids[1]}."
            )
        # Only offered when there IS a suggestion attached. It used to be
        # printed unconditionally next to ``alphafold=af_suggestion``, so a
        # target with no UniProt mapping was told to click a control the panel
        # never rendered — the same defect the size branch above already fixed.
        if af_suggestion:
            fix += (
                " Or use the AlphaFold model below — it's single-conformation "
                "and won't have this gap."
            )
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=cleanup,
            hotspot_status={
                "surviving": surviving,
                "dropped": dropped_hotspots,
            },
            reason=reason,
            suggested_fix=fix,
            alphafold=af_suggestion,
            nearest_clean_residues=nearest,
            gap_analysis=gap_analysis,
            size_envelope=size_envelope,
        )

    # ---- decide READY vs READY_WITH_FALLBACK ------------------------------
    # All hard checks passed. Surface AF as a soft suggestion when cleanup
    # actually had to fix something material (altloc collapsed, >5 residues
    # dropped, OR a non-hard-fail gap was detected, OR target is over the
    # soft warn threshold). Pristine inputs get plain READY.
    surfaced_af = bool(
        af_suggestion
        and (
            cleanup.altloc_records_collapsed > 0
            or cleanup.residues_dropped > 5
            or (gap_analysis.warn_message is not None)
            or size_envelope.over_soft_warn
        )
    )
    kind = (
        VerdictKind.READY_WITH_FALLBACK
        if surfaced_af else VerdictKind.READY
    )
    return PreflightVerdict(
        kind=kind,
        tool_slug=tool_slug,
        target_chain=target_chain,
        cleanup=cleanup,
        hotspot_status={"surviving": surviving, "dropped": dropped_hotspots},
        alphafold=af_suggestion if surfaced_af else None,
        gap_analysis=gap_analysis,
        size_envelope=size_envelope,
        remap=_input_remap(
            report, tool_slug=tool_slug, chain_ids=chain_ids,
            hotspots=surviving,
        ),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _chain_tokens(target_chain: str) -> list[str]:
    """The chain ids named by ``target_chain``, in order, de-duplicated.

    ``target_chain`` may name SEVERAL chains, separated by whitespace
    ("A B C") or commas ("A,B,C") — ``shared/pdb_inspect.validate_target_chain``
    has always accepted the whitespace form and 5 of the 6 registered tools
    declare ``multi_chain_supported=True`` (every one but rfantibody). Every
    consumer in this module used to compare the whole string against a
    single-letter chain id, so a multi-token value matched nothing:
    ``residues_kept_per_chain.get()`` returned 0 and preflight hard-failed with
    "chain A B C has only 0 protein residues" on a perfectly good target. Same
    defect class as the one already fixed in ``pdb_inspect.validate_hotspots``
    and ``pipeline_normalize``.

    Note that splitting alone does NOT make a multi-chain run reachable: the
    gate in ``preflight_for_tool`` additionally requires
    ``multi_chain_container_ready``. See that flag in pdb_preflight_rules for
    which images have been verified on GPU.

    The comma form is not hypothetical: the tool adapters canonicalise
    ``target_chain`` to ``"A,B"`` in ``validate()``, and ``blueprints/tools.py``
    feeds that POST-validate value straight into ``preflight_for_tool``. Parsing
    only whitespace here therefore rejected EVERY multi-chain submission with
    "Target chain 'A,B' isn't in this PDB. Found chain(s): A, B." — and
    ``blueprints/tools.py`` blocks submit on ``not verdict.ok``, so the message
    was not merely cosmetic. Both separators parse, everywhere.

    Splitting is behaviour-preserving for a single id (``["A"]``); it changes
    outcomes only for inputs that previously always failed.
    """
    out: list[str] = []
    for tok in (target_chain or "").replace(",", " ").split():
        if tok not in out:
            out.append(tok)
    return out


def _multi_chain_block(
    rules: ToolRules, chain_ids: list, tool_slug: str,
) -> Optional[tuple[str, str]]:
    """``(reason, fix)`` when this tool cannot take these chains, else None.

    Extracted so the submit-time gate and the two campaign money routes cannot
    drift apart on either the RULE or its wording. It was inline in
    :func:`preflight_for_tool` and therefore reachable from exactly one route.
    """
    if len(chain_ids) <= 1:
        return None
    if rules.multi_chain_supported and rules.multi_chain_container_ready:
        return None
    # Say which of the two is missing, because the answer changes what the
    # user should do. An IMAGE limit is temporary ("not yet"); a MODEL
    # limit is permanent. Telling an rfantibody user their "GPU image"
    # is the blocker invites them to wait for a capability that is never
    # coming — rfantibody builds a VHH against one chain by construction.
    if rules.multi_chain_supported:
        reason = (
            f"{rules.slug.title()} can't run a multi-chain target yet — "
            f"{len(chain_ids)} chains were named "
            f"({', '.join(chain_ids)}), and its GPU image still handles "
            f"one target chain at a time."
        )
    else:
        reason = (
            f"{rules.slug.title()} designs against a single target chain, "
            f"but {len(chain_ids)} were named "
            f"({', '.join(chain_ids)})."
        )
    fix = f"Enter one chain — {' or '.join(chain_ids)} — and re-run."
    # Only point at proteina when this deployment actually exposes it.
    # It is flag-gated (compute_campaigns.FLAG_GATED_CAMPAIGN_TOOLS), and
    # recommending a tool the user cannot see is worse than saying
    # nothing. tool_enabled is fail-closed, so any doubt drops the line.
    try:
        from shared.feature_flags import tool_enabled  # noqa: PLC0415
        if tool_slug != "proteina" and tool_enabled("proteina"):
            fix += (
                " To design against several chains at once, use Proteina, "
                "which takes multi-chain targets today."
            )
    except Exception:  # noqa: BLE001 - advisory copy only, never fatal
        logger.debug("proteina flag lookup failed", exc_info=True)
    return reason, fix


def multi_chain_refusal(tool_slug: str, target_chain: str) -> Optional[str]:
    """Capability verdict alone, as a user-facing string, or None when allowed.

    FOR THE CAMPAIGN MONEY ROUTES, and a sibling of :func:`size_only_refusal`
    in every respect — same shape, same fail-open on an unknown tool, same
    reason for existing. ``POST /targets/<id>/launch`` and ``POST /campaigns``
    fund and drive runs without ever calling :func:`preflight_for_tool`; the
    only callers are ``blueprints/tools.py`` (the atomic submit + its AJAX
    panel) and ``shared/pdb_intake`` (the reuse-token path). So the gate that
    decides whether the IMAGE WE RUN can take a multi-chain target guarded the
    one route that spends the least. Executed against a two-chain stored
    target, bindcraft, rfdiffusion, pxdesign AND rfantibody all reached
    create -> fund -> drive; rfantibody is ``multi_chain_supported=False``,
    i.e. the model itself cannot do it, and it launched anyway.

    THIS CHECK ONLY, deliberately. The full preflight also runs a normalizer
    dry-run, a min-residue floor, gap rules and hotspot-survival rules, and
    every one of those needs the structure — which a target-bound launch never
    downloads. Turning them on here would both cost a download per tool per
    launch and newly refuse campaigns that have always been allowed. This one
    is free: it reads ``TOOL_RULES`` and the chain string, nothing else. Same
    line ``DesignTarget.size_error`` already draws for the size cap.

    Returns None for a tool with no rules entry (iggm, mpnn, boltz2's
    sequence-position semantics), matching ``size_only_refusal``: a route must
    not start refusing tools this module has no opinion about.
    """
    rules = TOOL_RULES.get(tool_slug)
    if rules is None:
        return None
    blocked = _multi_chain_block(rules, _chain_tokens(target_chain), tool_slug)
    if blocked is None:
        return None
    reason, fix = blocked
    return f"{reason} {fix}"


def _hotspot_field_tokens(raw) -> list:  # noqa: ANN001
    """One hotspot field of a ``validate()`` dict, as the tokens it carries.

    A PLAIN STRING IS ONE FIELD, NOT A LIST OF CHARACTERS. This used to be a
    bare ``list(raw or [])``, which turns ``"B520"`` into
    ``["B", "5", "2", "0"]`` — four unparseable tokens, so the range gate
    refuses an input the container would have accepted. The container's own
    reader (``tools/proteina/run_pipeline.py``'s ``_hotspot_tokens``) takes a
    string and splits it on commas and whitespace, so the gate has to read the
    same shape the same way or it judges a token the run never sends.

    Unreachable from the sole producer today — proteina's ``_parse_hotspots``
    emits a list — and the old behaviour failed closed rather than open, so
    this is parity work, not a live bug. STRINGS ARE THE ONLY SHAPE THAT
    CHANGES: ``None`` and the falsy empties still give ``[]``, and every other
    value still goes through the same ``list(raw or [])`` it always did, so a
    scalar still raises rather than being shape-guessed into something
    plausible.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        # Same split as the container's ``_hotspot_tokens``.
        return [t for t in re.split(r"[,\s]+", raw.strip()) if t]
    return list(raw or [])


def shipped_hotspots(validated) -> list:  # noqa: ANN001
    """The hotspot tokens a range gate must judge, from a ``validate()`` dict.

    THE GATE MUST JUDGE THE TOKEN THAT SHIPS, and for one adapter that is not
    the one the gate used to read. proteina's ``_parse_hotspots`` emits TWO
    representations of the same input: ``hotspot_spec`` (``["B520"]``, the
    chain-prefixed form upstream string-matches on) and ``hotspot_residues``
    (``[520]``, bare author numbers, kept so the pre-multi-chain range checks
    kept compiling). ``build_payload`` ships both, and the container reads
    ``hotspot_spec`` FIRST — ``tools/proteina/run_pipeline.py``'s hotspot
    parser only falls back to ``hotspot_residues`` when the spec yields no
    tokens.

    The bare list is LOSSY, and every gate that read it inherited the loss:
    ``[520]`` on contig ``A1-40,B500-539`` means "the user typed 520" (which
    ships as ``A520``, is out of range, and must be refused) OR "the user typed
    B520 and the adapter stripped the letter" (which ships as ``B520``, is
    perfectly in range, and must run). Those are opposite verdicts and the bare
    field cannot tell them apart, so judging it either refuses correct
    multi-chain runs or funds broken ones — there is no third option. The spec
    distinguishes them exactly: ``['A520']`` vs ``['B520']``.

    Precedence mirrors the container's, deliberately: the spec wins outright
    when it yields anything, otherwise the bare list. Every other tool emits no
    ``hotspot_spec`` at all and its ``hotspot_residues`` is ALREADY the shipped
    token (``["A5", "B7"]`` from ``tools/base.parse_hotspot_residues``, or bare
    ints on a single-chain target), so this is a no-op for them — never assume
    the key exists.

    ``epitope_pdb_resnums`` is iggm's name for the same field and is appended
    rather than substituted: a tool could in principle carry both, and the two
    campaign money routes have always range-checked their concatenation.
    """
    if not validated:
        return []
    spec = _hotspot_field_tokens(validated.get("hotspot_spec"))
    bare = _hotspot_field_tokens(validated.get("hotspot_residues"))
    epitope = _hotspot_field_tokens(validated.get("epitope_pdb_resnums"))
    return (spec or bare) + epitope


def _maybe_alphafold(pdb_bytes: bytes, target_chain: str) -> Optional[AlphaFoldSuggestion]:
    """Return an AlphaFold suggestion if we can map the target chain to a UniProt."""
    try:
        m = extract_uniprot_map(pdb_bytes)
    except Exception:  # noqa: BLE001 - defensive
        return None
    # DBREF records are per-chain, so map the FIRST named chain; the fallback
    # below still fires for the rest.
    tokens = _chain_tokens(target_chain)
    rec = m.get(tokens[0]) if tokens else None
    if not rec:
        # Fall back to the first mapped chain. The user-typed target_chain
        # may not match the DBREF chain if they typo'd, but we still want
        # the suggestion to surface so the panel can offer the swap.
        if not m:
            return None
        rec = next(iter(m.values()))
    return AlphaFoldSuggestion(uniprot_accession=rec.uniprot_accession)


def _input_remap(
    report: PipelineNormalizationReport,
    *,
    tool_slug: str,
    chain_ids: list,
    hotspots: list,
) -> InputRemap:
    """Name the numbering changes between the upload and what the model sees.

    Two sources, both silent before this function existed:

      - ``report.renumber_map`` — non-empty only for the presets that pass
        ``renumber_residues=True`` (``normalize_for_boltzgen``,
        ``normalize_for_pxdesign``). Those two containers renumber the target
        1..N per chain and rewrite hotspots through the same map, so a user's
        ``A241`` reaches the model as a different number. Read off the
        container that bills, not inferred: llm-proteinDesigner's
        ``docker/boltzgen/run_pipeline.py:1150`` looks each typed hotspot up in
        ``renumber_map``, and :178 records the smoke target's own conversions
        (author 54 -> 37, 56 -> 39, 115 -> 98, 123 -> 106).
      - bare-vs-prefixed hotspot attribution. ``_check_hotspots`` and
        ``tools/base.py::parse_hotspot_residues`` both promote a bare number
        onto the FIRST named chain; on a multi-chain target that picks one
        protomer out of several without saying so.
    """
    remap = InputRemap()
    rmap = dict(report.renumber_map or {})
    for cid in sorted({c for c, _ in rmap}):
        # (new_index, original_number) per residue on this chain, so the
        # endpoints below are read off the map rather than assumed contiguous.
        pairs = sorted(
            (new, orig) for (c, orig), new in rmap.items() if c == cid
        )
        first_new, first_orig = pairs[0]
        last_new, last_orig = pairs[-1]
        remap.notes.append(
            f"Chain {cid} is renumbered from 1 before {tool_slug} sees it: "
            f"your {cid}{first_orig} becomes residue {first_new} and your "
            f"{cid}{last_orig} becomes residue {last_new} "
            f"({len(pairs)} residues)."
        )

    first_chain = chain_ids[0] if chain_ids else None
    for h in hotspots:
        cid, num = split_hotspot(h, chain_ids)
        if num is None:
            continue
        assumed = cid is None and first_chain is not None and len(chain_ids) > 1
        effective_chain = cid if cid is not None else first_chain
        new = rmap.get((effective_chain, num))
        if new is None and not assumed:
            # Nothing changed about this token worth a line.
            continue
        why: list = []
        if assumed:
            why.append(
                f"a hotspot typed without a chain letter is read as chain "
                f"{first_chain}, the first of the chains you named "
                f"({', '.join(chain_ids)})"
            )
        if new is not None:
            why.append("renumbered with the rest of the chain")
        remap.hotspots.append({
            "typed": str(h),
            "means": f"{effective_chain}{num if new is None else new}",
            "why": "; ".join(why),
        })
    return remap


def _summarize_cleanup(report: PipelineNormalizationReport) -> CleanupSummary:
    """Project the normalizer's report into the user-facing bullet list."""
    items: list = []
    if report.altloc_records_collapsed:
        n = report.altloc_records_collapsed
        items.append(
            f"{n} alternate conformation"
            f"{'s' if n != 1 else ''} collapsed"
        )
    total_dropped = sum(report.residues_dropped_per_chain.values())
    if total_dropped:
        items.append(
            f"{total_dropped} residue"
            f"{'s' if total_dropped != 1 else ''} dropped "
            f"(waters / HETATM / incomplete backbone)"
        )
    if report.chains_dropped:
        items.append(
            f"Other chain(s) dropped: {', '.join(report.chains_dropped)}"
        )
    # Inspect changes for the MSE-remap message (the normalizer adds it
    # only when the remap fires).
    for c in report.changes:
        if "modified residue" in c:
            items.append(c)
    return CleanupSummary(
        items=items,
        altloc_records_collapsed=report.altloc_records_collapsed,
        residues_dropped=total_dropped,
        chains_dropped=list(report.chains_dropped),
        residues_kept_on_target_chain=sum(report.residues_kept_per_chain.values()),
    )


def _clean_resnums_by_chain(
    pdb_bytes: bytes, target_chain: str
) -> dict[str, list[int]]:
    """``{chain_id: sorted resnums}`` for each chain named by ``target_chain``,
    keeping only residues with a complete N/CA/C/O backbone and non-zero
    coordinates.

    Kept per-chain rather than merged because gap detection is only meaningful
    within one chain: concatenating chain A's 1..115 with chain B's 1..115
    would either hide a real gap or invent one at the seam.

    Integer resnum only — insertion codes (icodes, e.g. antibody 100A/100B/100C)
    are folded into the same resnum, which is correct for gap detection
    (icodes are insertions WITHIN a resnum, not numbering gaps).
    """
    wanted = _chain_tokens(target_chain)
    required = {"N", "CA", "C", "O"}
    # chain -> resnum -> set of backbone atoms seen
    bb_present: dict[str, dict[int, set]] = {c: {} for c in wanted}
    for raw in pdb_bytes.split(b"\n"):
        if not (raw.startswith(b"ATOM") or raw.startswith(b"HETATM")):
            continue
        try:
            line = raw.decode("ascii", errors="replace")
        except Exception:
            continue
        if len(line) < 54:
            continue
        chain = line[21] if len(line) > 21 else " "
        if chain not in bb_present:
            continue
        atom_name = line[12:16].strip()
        if atom_name not in required:
            continue
        try:
            resnum = int(line[22:26])
            x = float(line[30:38])
            y = float(line[38:46])
            z = float(line[46:54])
        except ValueError:
            continue
        if all(abs(c) < 1e-6 for c in (x, y, z)):
            continue
        bb_present[chain].setdefault(resnum, set()).add(atom_name)
    return {
        chain: sorted(r for r, atoms in per_res.items() if required.issubset(atoms))
        for chain, per_res in bb_present.items()
    }


def _present_resnums_by_chain(
    pdb_bytes: bytes, target_chain: str
) -> dict[str, set]:
    """``{chain_id: {resnum, ...}}`` for residues that EXIST on each named
    chain, backbone completeness set aside.

    THE COMPANION TO :func:`_clean_resnums_by_chain`, AND THE DIFFERENCE
    BETWEEN THEM IS THE POINT. That one requires a complete N/CA/C/O backbone;
    this one requires only a CA with real coordinates. A hotspot that is in the
    first set is usable by everything; one that is in this set but not that one
    exists on the chain and is merely missing a backbone atom; one in neither
    was never in the file at all. Those last two are different failures with
    different fixes, and collapsing them is what let a single missing ``O`` —
    routine on a terminal residue or a disordered loop — refuse a run that
    trunk executed successfully.

    CA-with-coordinates is not an arbitrary floor: it is exactly what
    proteina's container counts as a residue. ``tools/proteina/run_pipeline.py``
    builds its selection from ``pdb_ca_residues`` and matches
    ``missing_hotspots`` against that, so a CA-present hotspot reaches the
    model whatever else its backbone is missing. Executed against a synthetic
    chain whose residue 30 carries N/CA/C and no O: ``missing_hotspots`` on
    ``["A30"]`` returns ``[]``, i.e. the container accepts it.

    EVERY OTHER PARSING RULE IS IDENTICAL TO ITS SIBLING, which is load-bearing
    rather than tidy: the two functions PARTITION one list, so a rule they
    disagreed on would put a residue in neither set for a reason that has
    nothing to do with backbones, and the refusal would then say "the chain has
    no residue with that number" about a residue plainly numbered there. So:
    HETATM accepted (modified residues are still residues), integer resnum only
    (icodes fold into their number), all-zero coordinates rejected as the
    placeholder they are.

    That last rule is a DELIBERATE divergence from the container, which does
    not filter coordinates at all — ``pdb_ca_residues`` takes any CA record —
    so a hotspot on a residue parked at the origin would technically run there.
    It is refused here instead, and it is the one place this function is
    stricter than what it models. Nothing is designed against a placeholder:
    such a run completes, scores, and looks successful while aimed at nothing,
    which is the failure class the absent branch exists to stop.

    That divergence is why :func:`_origin_only_resnums_by_chain` exists beside
    this one. A residue this probe rejects for all-zero coordinates is not the
    same failure as a residue that was never in the file, and the refusal has
    to be able to tell the user which one it hit.
    """
    return _ca_resnums_by_chain(pdb_bytes, target_chain)[0]


def _origin_only_resnums_by_chain(
    pdb_bytes: bytes, target_chain: str
) -> dict[str, set]:
    """``{chain_id: {resnum, ...}}`` for residues NUMBERED on each named chain
    whose CA records all sit at 0,0,0.

    The placeholder convention for a residue a structure names but never
    resolved. :func:`_present_resnums_by_chain` rejects these — correctly, a
    binder aimed at the coordinate origin is aimed at nothing — but rejecting
    them there put them in the same bucket as a number that is not on the
    chain at all, and the refusal then told the user their number was "outside
    that chain's numbering" about a residue plainly numbered there. Same
    verdict, different sentence, and a different fix: re-pick the number vs.
    supply a structure that actually resolves it.

    ORIGIN-ONLY, not origin-anywhere: a residue with several CA records (an
    altloc, or a multi-model file flattened by an earlier step) counts as
    placed if ANY of them has real coordinates, which is exactly the rule its
    sibling applies. So the two sets are disjoint by construction, and a
    residue with no CA at all is in neither — the genuinely absent case.
    """
    return _ca_resnums_by_chain(pdb_bytes, target_chain)[1]


def _ca_resnums_by_chain(
    pdb_bytes: bytes, target_chain: str
) -> tuple[dict[str, set], dict[str, set]]:
    """One parse, two answers: ``(placed, origin_only)`` CA resnums per chain.

    Written as a single scan rather than two so the two probes cannot drift
    apart. They partition the CA-bearing residues of each named chain, and the
    whole point of the split is that a caller can trust "in neither set" to
    mean "no CA record at all".
    """
    wanted = _chain_tokens(target_chain)
    placed: dict[str, set] = {c: set() for c in wanted}
    seen: dict[str, set] = {c: set() for c in wanted}
    for raw in pdb_bytes.split(b"\n"):
        if not (raw.startswith(b"ATOM") or raw.startswith(b"HETATM")):
            continue
        try:
            line = raw.decode("ascii", errors="replace")
        except Exception:
            continue
        if len(line) < 54:
            continue
        chain = line[21]
        if chain not in placed:
            continue
        if line[12:16].strip() != "CA":
            continue
        try:
            resnum = int(line[22:26])
            x = float(line[30:38])
            y = float(line[38:46])
            z = float(line[46:54])
        except ValueError:
            continue
        seen[chain].add(resnum)
        if all(abs(c) < 1e-6 for c in (x, y, z)):
            continue
        placed[chain].add(resnum)
    origin_only = {c: seen[c] - placed[c] for c in wanted}
    return placed, origin_only


def _hotspot_search_chains(dropped: list, chain_ids: list) -> list:
    """The chains :func:`_nearest_clean_residues` actually searched, in order.

    A prefixed hotspot is searched on the chain it names; a bare one on the
    first named chain, because that is where a bare number pasted back would
    land. So the set is a function of the DROPPED TOKENS, not of the target —
    and the refusal used to label its suggestion list with every named chain
    regardless.
    """
    out: list = []
    for h in dropped:
        cid, n = split_hotspot(h, chain_ids)
        if n is None:
            continue
        landed = cid if cid is not None else (chain_ids[0] if chain_ids else "")
        if landed and landed not in out:
            out.append(landed)
    return out


def _split_dropped_hotspots(
    pdb_bytes: bytes, target_chain: str, dropped: list,
) -> tuple[list, list, list]:
    """Partition dropped hotspots into ``(absent, incomplete, at_origin)``.

    ``absent``     — the chain this token will be SENT AS has no such residue
                     (or the token does not parse as one). Nothing downstream
                     can resolve it, so it is a hard fail for every tool.
    ``incomplete`` — the residue is there, with a CA, and only its backbone is
                     short of N/CA/C/O. proteina's container accepts it; trunk
                     shipped it; refusing it is a false refusal.
    ``at_origin``  — the residue is numbered on that chain but every CA record
                     for it sits at 0,0,0, the placeholder for a residue the
                     structure never resolved. HARD FAIL like ``absent``, and
                     it used to BE ``absent``, which is the defect: the number
                     is fine, the coordinates are not, and the two send the
                     user somewhere different.

    Attribution mirrors :func:`_check_hotspots` exactly — bare tokens onto the
    first named chain, prefixed ones onto the chain they name — because these
    two functions are partitioning the SAME list and a disagreement between
    them would file a token under a chain it was never checked against.
    """
    present, origin_only = _ca_resnums_by_chain(pdb_bytes, target_chain)
    names = list(present)
    first = names[0] if names else None
    absent: list = []
    incomplete: list = []
    at_origin: list = []
    for h in dropped:
        cid, n = split_hotspot(h, names)
        if n is None:
            absent.append(h)
            continue
        landed = cid if cid is not None else first
        if n in present.get(landed, ()):
            incomplete.append(h)
        elif n in origin_only.get(landed, ()):
            at_origin.append(h)
        else:
            absent.append(h)
    return absent, incomplete, at_origin


# ``_clean_resnums_on_chain`` used to live here: the union of
# ``_clean_resnums_by_chain`` across every named chain. Its docstring argued
# the union was "the right reduction for the two callers that use it, because
# hotspots arrive with no chain attached" — true when it was written, and the
# reason both callers went on unioning after hotspots learned to name their
# chain. Both now take the per-chain dict and union it themselves only for the
# unprefixed case, so nothing calls this.


def _selection_residue_count(
    pdb_bytes: bytes, target_chain: str, segments: list,
) -> tuple[Optional[int], Optional[str]]:
    """Residues the contig actually SELECTS, and a label for them.

    THE BUG THIS EXISTS TO FIX. The size gate used to count every residue on
    the named chains, i.e. the whole uploaded file. But ``prepare_custom_target``
    stages the file and the CONTIG selects what reaches the model, so the two
    are different numbers whenever a user uploads a full structure and designs
    against part of it — which is the normal case for anything larger than a
    single domain. The gate therefore refused the exact configuration the paid
    canary validated: whole 3S7G uploaded with contig ``A236-300,B236-300``
    runs 130 residues, and was blocked for "415". The only way to get that run
    past the gate was to hand-trim the PDB first, which is work the contig
    exists to make unnecessary.

    ``segments`` is a list of ``(chain_id, lo, hi)``; ``lo``/``hi`` are None for
    a whole-chain segment. Returns ``(count, label)``, or ``(None, None)`` when
    no usable selection was declared — the caller then counts the named chains,
    which is the correct reading of "no contig" (the container derives the full
    observed range) and is also the conservative one, since it can only count
    MORE than the selection.

    Residues are counted with the same backbone-completeness rule the
    normalizer applies, so this is post-cleanup like the count it replaces.
    """
    if not segments:
        return None, None

    wanted_chains: list[str] = []
    parsed: list[tuple[str, Optional[int], Optional[int]]] = []
    for segment in segments:
        try:
            cid, lo, hi = segment
        except (TypeError, ValueError):
            # A malformed segment must not silently shrink the count — that
            # would under-count and let an oversized run through. Give up on
            # the selection entirely and let the caller count whole chains.
            return None, None
        cid = str(cid)
        parsed.append((cid, lo, hi))
        if cid not in wanted_chains:
            wanted_chains.append(cid)

    by_chain = _clean_resnums_by_chain(pdb_bytes, " ".join(wanted_chains))
    total = 0
    for cid, lo, hi in parsed:
        resnums = by_chain.get(cid) or []
        if lo is None or hi is None:
            total += len(resnums)
        else:
            total += sum(1 for r in resnums if lo <= r <= hi)

    label = ",".join(
        cid if lo is None else f"{cid}{lo}-{hi}" for cid, lo, hi in parsed
    )
    return total, label


def _check_hotspots(
    pdb_bytes: bytes, target_chain: str, hotspots: list,
) -> tuple[list, list]:
    """Return ``(surviving_hotspots, dropped_hotspots)`` after cleanup.

    A bare hotspot is attributed to the FIRST named chain; a chain-prefixed
    one (``"B264"``) must survive on THAT chain. Both forms are echoed back in
    the shape they arrived in, because the caller renders ``dropped`` straight
    into the user-facing refusal and ``"B264"`` tells them which protomer to
    re-pick on where ``264`` would not.

    WHY FIRST-CHAIN AND NOT THE UNION. This used to accept a bare number that
    survived on ANY named chain, and that disagreed with the only attribution
    that can actually reach a GPU. ``tools/base.py::parse_hotspot_residues``
    (and proteina's own ``_parse_hotspots``) rewrite a bare ``520`` on target
    ``"A,B"`` as ``"A520"`` before the payload is built — they have no
    structure to consult at ``validate()`` time, so first-chain is the only
    rule they CAN apply, and it is the documented pipeline contract. Judging
    the typed token more permissively than the shipped one is how a target
    whose chains carry different numbering (a Fab H/L, any heterocomplex)
    passed every gate: with chain A at 1..40 and chain B at 500..539, bare
    ``520`` range-checked green against the union, shipped as ``"A520"``, and
    died in the container. The gate has to judge the token the run will send.

    Behaviour-preserving on a single named chain, where the union IS the first
    chain's residue set — which is every job submitted before the multi-chain
    contract existed. It changes outcomes only for a multi-chain target, and
    only in the direction of catching a hotspot that would not have resolved.

    Every token used to go through a bare ``int()``, so the whole
    chain-prefixed contract landed in ``dropped``. For the three tools with
    ``hotspots_required=True`` that produced a NEEDS_FIX blaming an
    incomplete backbone; for boltzgen it produced a READY verdict with the
    hotspots quietly gone.
    """
    if not hotspots:
        return [], []
    by_chain = {
        cid: set(nums)
        for cid, nums in _clean_resnums_by_chain(pdb_bytes, target_chain).items()
    }
    # ``_clean_resnums_by_chain`` seeds its dict from ``_chain_tokens`` and
    # keeps that order, so this is the same "first target chain" the adapters
    # promote onto — both parse the field with the same split-and-dedupe.
    names = list(by_chain)
    first = names[0] if names else None
    surviving: list = []
    dropped: list = []
    for h in hotspots:
        cid, n = split_hotspot(h, names)
        if n is None:
            dropped.append(h)
            continue
        # ``cid or first`` rather than a branch: an unattributed token is
        # attributed here exactly as the adapter attributes it downstream.
        pool = by_chain.get(cid if cid is not None else first, ())
        (surviving if n in pool else dropped).append(n if cid is None else h)
    return surviving, dropped


def _check_internal_gaps(
    pdb_bytes: bytes,
    target_chain: str,
    hotspots: list,
    rules: ToolRules,
) -> GapAnalysis:
    """Find internal (not end-of-chain) numbering gaps and apply tool rules.

    End-of-chain truncation (residues before the first surviving resnum or
    after the last) is NOT counted as an internal gap — crystal structures
    routinely lack disordered N/C-terminal tails and that's not what we
    want to warn about. Only gaps BETWEEN two surviving resnums count.
    """
    by_chain = _clean_resnums_by_chain(pdb_bytes, target_chain)

    # Normalize hotspots to integers for distance math; unparseable entries
    # are silently skipped (handled elsewhere by the hotspot validator).
    # A chain-prefixed hotspot only measures against gaps on ITS chain —
    # "how far is this gap from a hotspot" is meaningless across protomers,
    # and on a homodimer the same resnum exists on both, so a chain-blind
    # minimum would report distance 0 for a gap nowhere near the epitope.
    # Unprefixed hotspots keep measuring against every chain, as before.
    hs_any: list = []
    hs_by_chain: dict = {}
    for h in hotspots or []:
        cid, n = split_hotspot(h, list(by_chain))
        if n is None:
            continue
        if cid is None:
            hs_any.append(n)
        else:
            hs_by_chain.setdefault(cid, []).append(n)
    have_hotspots = bool(hs_any or hs_by_chain)

    # Gaps are found per chain and tagged with the chain that owns them, so a
    # multi-chain target names the offending chain rather than echoing the
    # whole "A B C" field back at the user.
    tagged: list[tuple[str, GapInfo]] = []
    for chain, clean in by_chain.items():
        if len(clean) < 2:
            continue
        relevant = hs_any + hs_by_chain.get(chain, [])
        for prev, curr in zip(clean, clean[1:]):
            if curr <= prev + 1:
                continue
            start = prev + 1
            end = curr - 1
            length = end - start + 1
            if relevant:
                dist = min(
                    min(abs(h - start), abs(h - end)) for h in relevant
                )
                nearest = float(dist)
            else:
                nearest = math.inf
            tagged.append((chain, GapInfo(start, end, length, nearest)))

    if not tagged:
        return GapAnalysis()
    gaps: list = [g for _chain, g in tagged]

    longest = max(g.length for g in gaps)

    # Hard fail decision.
    hard_fail = False
    hard_msg: Optional[str] = None
    if rules.gap.needs_fix_on_any_gap:
        # rfdiffusion-style: any internal gap is a hard fail because the
        # contig builder asserts every residue in the declared range exists.
        chain0, g0 = tagged[0]
        if len(gaps) == 1:
            ranges = f"residues {g0.start}-{g0.end} unresolved"
        else:
            extra = len(gaps) - 1
            ranges = (
                f"residues {g0.start}-{g0.end} unresolved "
                f"(plus {extra} more internal gap{'s' if extra != 1 else ''})"
            )
        hard_msg = (
            f"Chain {chain0} has internal disorder ({ranges}). "
            f"{rules.slug.title()}'s contig builder requires every residue "
            f"in the declared range to exist — it will fail with an assertion "
            f"error mid-run."
        )
        hard_fail = True
    elif rules.gap.needs_fix_length is not None and have_hotspots:
        # Length + near-hotspot rule. Find any gap that triggers BOTH
        # conditions.
        for chain, g in tagged:
            if (
                g.length >= rules.gap.needs_fix_length
                and g.nearest_hotspot_distance <= rules.gap.needs_fix_hotspot_distance
            ):
                hard_msg = (
                    f"Chain {chain} has a {g.length}-residue gap "
                    f"(residues {g.start}-{g.end} unresolved) "
                    f"{_dist_phrase(g.nearest_hotspot_distance)} a hotspot. "
                    f"{rules.slug.title()} is known to fail near gaps like "
                    f"this — typically a degenerate rotation frame mid-run."
                )
                hard_fail = True
                break

    # Warn decision (separate path; can co-exist with hard_fail, but the
    # NEEDS_FIX path takes precedence in the dispatch).
    warn_msg: Optional[str] = None
    if longest >= rules.gap.warn_length and not hard_fail:
        # Find the worst gap (longest). Mention only the longest in
        # the message to keep the panel readable; the full list is in
        # gap_analysis.gaps for callers that want it.
        worst_chain, worst = max(tagged, key=lambda t: t[1].length)
        nearest_phrase = ""
        if have_hotspots and worst.nearest_hotspot_distance != math.inf:
            nearest_phrase = (
                f" — {int(worst.nearest_hotspot_distance)} residues from "
                f"your nearest hotspot"
            )
        warn_msg = (
            f"Chain {worst_chain} has a {worst.length}-residue internal "
            f"gap (residues {worst.start}-{worst.end} unresolved)"
            f"{nearest_phrase}. {rules.slug.title()} may run but design "
            f"quality drops near the seam."
        )

    return GapAnalysis(
        gaps=gaps,
        longest_gap=longest,
        causes_hard_fail=hard_fail,
        warn_message=warn_msg,
        hard_fail_message=hard_msg,
    )


def _dist_phrase(d: float) -> str:
    """Render a sequence-distance number for the gap-near-hotspot message."""
    if d == math.inf:
        return "(no hotspots picked)"
    n = int(d)
    if n == 0:
        return "directly adjacent to"
    if n == 1:
        return "1 residue away from"
    return f"{n} residues away from"


def _check_size_envelope(
    rules: ToolRules,
    target_aa: int,
    *,
    binder_max_aa: Optional[int],
    num_designs: Optional[int],
    size_basis: str = "chains",
    selection_label: Optional[str] = None,
) -> SizeEnvelopeStatus:
    """Evaluate the target residue count against the tool's size envelope."""
    env = rules.size
    combined = (target_aa + binder_max_aa) if binder_max_aa is not None else None
    # "residue"/"residues", and a phrase naming what was counted. A two-chain
    # selection reported as "Target chain has 415 residues" is wrong twice:
    # there is more than one chain, and 415 was the file rather than the run.
    noun = "residue" if target_aa == 1 else "residues"
    counted = (
        f"The region you selected ({selection_label}) has {target_aa} {noun}"
        if size_basis == "selection" and selection_label
        else f"The target chain(s) have {target_aa} {noun}"
    )

    over_hard = target_aa > env.hard_cap_target_aa
    over_combined = (
        combined is not None and combined > env.hard_cap_combined_aa
    )
    over_warn = target_aa > env.soft_warn_target_aa

    # The count the CONTAINER runs, which is the only one runtime depends on.
    # For boltzgen that is the pinned pool rather than the form's ``budget``
    # (see SizeEnvelope.runtime_fixed_designs), and it is why this tool gets an
    # estimate at all now: its form passes no num_designs.
    effective_designs = env.runtime_fixed_designs or num_designs
    runtime_min: Optional[float] = None
    runtime_basis: Optional[str] = None
    if effective_designs is not None and effective_designs > 0:
        runtime_min = runtime_estimate_min(rules, target_aa, effective_designs)
        runtime_basis = (
            f"{effective_designs} design{'s' if effective_designs != 1 else ''}"
        )
    # Does the estimate exceed the wall-clock the container is killed at? A run
    # that does is not a slow run: the kill drops every design it had made and
    # the hold is refunded, so the GPU time is pure loss to Ranomics (see
    # SizeEnvelope.runtime_ceiling_s). Refusing beats billing it.
    over_runtime = bool(
        env.runtime_ceiling_s
        and runtime_min is not None
        and runtime_min * 60.0 > env.runtime_ceiling_s
    )

    warn_msg: Optional[str] = None
    hard_msg: Optional[str] = None
    if over_hard and env.cap_basis != "literature":
        # THE COPY MAY NOT CLAIM MORE THAN THE NUMBER KNOWS. The other branch
        # tells the user the job "would likely run out of memory", which is a
        # fair reading of a cap set from published work plus a clean in-house
        # run near it. proteina's cap is neither: it is set from its own
        # measured scaling curve with headroom above the largest size ever run
        # (415 residues), and that curve puts the 500 cap at ~39% of an
        # A100-80GB. Nothing has been run at the cap and nothing is predicted
        # to fail there, so everything above it is UNMEASURED, not
        # known-to-fail. Asserting a predicted OOM would be the same invented
        # confidence the cap's own comment warns against — and worse in user
        # copy than in a comment, because the user cannot see the reasoning.
        # Keyed on "not literature" so a basis nobody anticipated lands here
        # rather than on the OOM claim.
        hard_msg = (
            f"{counted}, above the {env.hard_cap_target_aa}-residue limit "
            f"currently set for {rules.slug.title()}. That "
            f"limit is a precaution rather than a measured failure point: "
            f"targets this large have not been run here yet, and a run that "
            f"stalls is still billed for the GPU time it uses."
        )
    elif over_hard:
        hard_msg = (
            f"{counted} — {rules.slug.title()}'s GPU envelope tops out around "
            f"{env.hard_cap_target_aa}. The job would likely "
            f"run out of memory partway through."
        )
    elif over_combined:
        hard_msg = (
            f"Target ({target_aa} aa) + max binder ({binder_max_aa} aa) "
            f"= {combined} aa total complex, which exceeds the "
            f"{env.hard_cap_combined_aa}-aa combined budget for "
            f"{rules.slug.title()}. Either pick a smaller target or "
            f"shorten the max binder length."
        )
    elif over_runtime:
        if env.runtime_fixed_designs:
            # No user-facing knob shortens this one: the count is pinned inside
            # the wrapper, so the only lever is target size.
            fits_aa = largest_target_aa_within_ceiling(rules)
            hard_msg = (
                f"{counted}. {rules.slug.title()} runs a fixed batch of "
                f"{env.runtime_fixed_designs} designs, which at this target "
                f"size is estimated to run past the time limit its GPU run is "
                f"stopped at, and a run stopped there returns nothing. "
                f"Targets up to about "
                f"{fits_aa} residues fit. Narrow the region you want to design "
                f"against, or pick a smaller target."
            )
        else:
            fits_n = max_designs_within_ceiling(rules, target_aa)
            hard_msg = (
                f"{counted}, and {runtime_basis} at that size is estimated to "
                f"run past the time limit one {rules.slug.title()} GPU run is "
                f"stopped at, and a run stopped there returns nothing. "
                + (
                    f"Ask for at most {fits_n} design"
                    f"{'s' if fits_n != 1 else ''} against a target this size, "
                    f"or narrow the region you want to design against."
                    if fits_n >= 1
                    else "Narrow the region you want to design against, or "
                    "pick a smaller target."
                )
            )
    elif over_warn and env.cap_basis != "literature":
        # Same rule on the amber branch. For a "measured" cap the soft warn
        # sits exactly where measurement ends, so "has not been measured" is
        # literally what is true above it.
        warn_msg = (
            f"{counted}, above the {env.soft_warn_target_aa}-residue size "
            f"{rules.slug.title()} has actually been run at here. It should "
            f"still work, but this size has not been measured — watch the "
            f"first shard before scaling the run up."
        )
    elif over_warn:
        warn_msg = (
            f"{counted} — that's above the {env.soft_warn_target_aa}-aa "
            f"comfort zone for {rules.slug.title()}. The job should still "
            f"run, but expect longer wall-clock and a higher chance of "
            f"out-of-memory."
        )

    # The cap the header prints. Solved at ``effective_designs`` rather than the
    # form's count for the same reason the estimate is: for a pinned pool the
    # form's number does not reach the container.
    #
    # Suppressed when a LARGER limit is the one that refused. The chain above is
    # ordered ``over_hard`` / ``over_combined`` / ``over_runtime``, so a 520 aa
    # bindcraft target is refused by the 500-residue memory cap even though the
    # ceiling solves to 396 at 4 designs. Printing the 396 beside a refusal that
    # quotes 500 is the same two-caps-on-one-screen contradiction this field
    # exists to remove, inverted -- so the header keeps naming the figure the
    # refusal names, and takes the runtime cap only where the runtime ceiling is
    # what binds. On a READY verdict nothing has fired and the runtime cap is
    # the smaller of the two, which is the one a larger target would hit first.
    runtime_cap_aa: Optional[int] = None
    if env.runtime_ceiling_s and effective_designs and not (
        over_hard or over_combined
    ):
        ceiling_aa = largest_target_aa_within_ceiling(rules, effective_designs)
        if 0 < ceiling_aa < env.hard_cap_target_aa:
            runtime_cap_aa = ceiling_aa

    return SizeEnvelopeStatus(
        residue_count=target_aa,
        hard_cap_target_aa=env.hard_cap_target_aa,
        runtime_cap_target_aa=runtime_cap_aa,
        soft_warn_target_aa=env.soft_warn_target_aa,
        hard_cap_combined_aa=env.hard_cap_combined_aa,
        binder_max_aa=binder_max_aa,
        combined_aa=combined,
        over_soft_warn=(
            over_warn and not over_hard and not over_combined
            and not over_runtime
        ),
        over_runtime_ceiling=over_runtime,
        over_hard_cap=over_hard,
        over_combined_cap=over_combined and not over_hard,
        runtime_estimate_min=runtime_min,
        runtime_basis=runtime_basis,
        gpu=rules.gpu,
        warn_message=warn_msg,
        hard_fail_message=hard_msg,
        size_basis=size_basis,
        selection_label=selection_label,
    )


def _fit_target_aa(
    rules: ToolRules,
    env: SizeEnvelopeStatus,
    num_designs: Optional[int],
) -> Optional[int]:
    """The residue figure a size refusal may quote: one that actually RUNS.

    ``None`` means quote NO residue figure: the count is the lever and any
    size sentence is wrong here. See the lever paragraph below.

    The hard cap alone is not. Above the runtime ceiling the binding limit is
    smaller, so a boltzgen 500 aa upload was refused with "Targets up to about
    153 residues fit" in the reason and "keep it at or under 600" in the fix,
    and a user who trimmed to 600 was refused again. Solved at the count the
    estimate was made from, which is the pinned pool where there is one (same
    selection as ``_check_size_envelope``).

    Clamped only when TARGET SIZE is the lever, and when it is NOT the lever
    there is no admissible residue figure to quote at all. For a per-design
    tool whose count can still bring the estimate under the ceiling, the reason
    says "Ask for at most N designs against a target this size" (the
    ``over_runtime`` branch of ``_check_size_envelope``); clamping the residue
    figure contradicted it -- bindcraft at 115 aa / 100 designs asked for "at
    most 25 designs" and then "keep it at or under 46 residues", 40% of a
    target it runs happily at 25 -- and leaving the figure UNclamped was just
    as wrong the other way: bindcraft at 303 aa / 6 designs was told to keep it
    at or under 500 residues, a budget the target is 197 residues under, so a
    user who read the fix line changed nothing and was refused identically.
    Returning ``None`` drops the sentence and leaves the count advice standing
    alone, which is what the campaign route already did.

    The condition is "does the REASON name a count", not "does a count fit".
    ``_check_size_envelope``'s message branches are exclusive and over_hard /
    over_combined win, so a target over both caps gets the hard-cap message,
    which names no count -- skipping the clamp there quoted the bare cap and
    re-opened exactly the trim-then-refused-again failure this exists to
    prevent: bindcraft at 600 aa / 4 designs was told to keep it at or under
    500 residues, which is 340 min against a 240-minute ceiling.

    Shared by ``preflight_for_tool`` and ``size_only_refusal`` because the
    campaign routes quote the same sentence and are where the money goes; the
    clamp lived only in the form route for one commit and the campaign refusal
    was measurably self-contradicting for boltzgen at 700 aa.
    """
    fit_aa = env.hard_cap_target_aa
    if env.combined_aa is not None:
        # The combined budget binds too, and the target cap alone does not
        # respect it: bindcraft at 325 aa with a 300 aa binder was told to
        # narrow to 302 (the target cap's ceiling-clamped value), and 302 + 300
        # is still over the 600 aa combined budget, so the trimmed
        # resubmission was refused AGAIN and quoted 500 the second time --
        # larger than the target they started from. The admissible answer is
        # the room the binder leaves. Applied in every arm, not just
        # ``over_combined_cap``: a figure that breaches the combined budget is
        # wrong to quote whichever flag produced the message.
        room = env.hard_cap_combined_aa - (env.combined_aa - env.residue_count)
        if room > 0:
            fit_aa = min(fit_aa, room)
    if not env.over_runtime_ceiling:
        return fit_aa
    pinned = rules.size.runtime_fixed_designs
    size_is_the_lever = (
        bool(pinned)
        or env.over_hard_cap
        or env.over_combined_cap
        or max_designs_within_ceiling(rules, env.residue_count) < 1
    )
    if not size_is_the_lever:
        return None
    ceiling_aa = largest_target_aa_within_ceiling(rules, pinned or num_designs)
    return min(fit_aa, ceiling_aa) if ceiling_aa > 0 else fit_aa


def size_only_refusal(
    tool_slug: str,
    target_aa: int,
    *,
    binder_max_aa: Optional[int] = None,
    selection_label: Optional[str] = None,
    num_designs: Optional[int] = None,
) -> Optional[str]:
    """Size verdict alone, as a user-facing string, or None when it fits.

    FOR THE CAMPAIGN ROUTES. ``POST /campaigns`` and ``POST /targets/<id>/
    launch`` are where the money actually goes — a proteina campaign is 4
    concurrent shards at ~$12.58 each, and ``/tools/<slug>/submit`` (the only
    caller of ``preflight_for_tool``) refuses anything above one shard, so the
    full preflight has never guarded the expensive path.

    Those routes cannot run the full preflight cheaply or safely: the
    target-bound ones never download the structure, and turning the whole
    gate on there would newly apply the min-residue floor, the gap rules and
    the hotspot rules to campaigns that have always been allowed. This is the
    size check ONLY, sharing the cap and the wording with the full evaluator so
    the two can never disagree about what fits.

    ``target_aa`` is the residue count of what will actually be designed
    against. Callers working from a persisted chain summary should pass an
    UPPER bound (see ``shared.targets.selection_residue_count``): over-counting
    refuses a run that would have fitted, under-counting bills for one that
    does not.
    """
    rules = TOOL_RULES.get(tool_slug)
    if rules is None:
        return None
    status = _check_size_envelope(
        rules, target_aa, binder_max_aa=binder_max_aa, num_designs=num_designs,
        size_basis="selection" if selection_label else "chains",
        selection_label=selection_label,
    )
    if not (
        status.over_hard_cap or status.over_combined_cap
        or status.over_runtime_ceiling
    ):
        return None
    if not (status.over_hard_cap or status.over_combined_cap):
        # A ceiling-only refusal returns on its own: the runtime message
        # already names the action (a design count, or a target size), and
        # appending the residue-cap fix below would advise narrowing to a cap
        # this target is nowhere near.
        #
        # Tested BOTH ways because the flags are independent. Over the cap AND
        # over the ceiling, ``_check_size_envelope``'s elif chain assigns the
        # CAP message (``shared/pdb_preflight.py::_check_size_envelope``, the
        # ``over_hard`` branch), so returning early there would have shipped
        # the cap message with no fix sentence at all -- and for a pinned-pool
        # tool that happens without any caller passing a count.
        return status.hard_fail_message
    fit_aa = _fit_target_aa(rules, status, num_designs)
    if fit_aa is None:
        # Unreachable while the early return above owns the ceiling-only arms
        # (``_fit_target_aa`` returns None only for a ceiling-only refusal), but
        # the two conditions are written apart and a message reading "at most
        # None residues" is worse than no fix sentence.
        return status.hard_fail_message
    fix = (
        f"Narrow the target region to at most {fit_aa} residues, or pick a "
        f"smaller target."
    )
    return f"{status.hard_fail_message} {fix}"


def _nearest_clean_residues(
    pdb_bytes: bytes,
    target_chain: str,
    dropped_hotspots: list,
    surviving_resnums: list,
    *,
    window: int = 10,
    max_suggestions: int = 6,
) -> list:
    """For each dropped hotspot, return up to ``max_suggestions`` resnums
    on the same chain within ±``window`` of any dropped hotspot, ordered
    by sequence distance ascending then resnum ascending.

    A chain-prefixed hotspot really is confined to its own chain here, and
    its suggestions come back prefixed (``"B268"``) so they can be pasted
    straight back into the field. An unprefixed hotspot searches the FIRST
    named chain and returns bare ints, because a bare number the user pastes
    back will itself be attributed to that chain by ``tools/base.py`` — see
    :func:`_check_hotspots`. Suggesting from the union instead offered chain
    B residues in answer to a hotspot that can only ever land on chain A.

    Single-chain targets are unaffected: the first named chain IS the union.
    """
    by_chain = {
        cid: set(nums)
        for cid, nums in _clean_resnums_by_chain(pdb_bytes, target_chain).items()
    }
    names = list(by_chain)
    first_pool: set = set(by_chain.get(names[0], set())) if names else set()
    if not any(by_chain.values()):
        return []

    # chain id (or None for "the first named chain") -> dropped resnums on it
    dropped_by_chain: dict = {}
    for h in dropped_hotspots:
        cid, n = split_hotspot(h, names)
        if n is None:
            continue
        dropped_by_chain.setdefault(cid, []).append(n)
    if not dropped_by_chain:
        return []

    # (chain-or-None, resnum) -> (distance, label)
    candidates: dict = {}
    for cid, dropped_ints in dropped_by_chain.items():
        pool = first_pool if cid is None else by_chain.get(cid, set())
        for r in pool:
            if r in dropped_ints:
                continue
            for d in dropped_ints:
                dist = abs(r - d)
                if dist > window:
                    continue
                key = (cid, r)
                prev = candidates.get(key)
                if prev is None or dist < prev[0]:
                    candidates[key] = (dist, r if cid is None else f"{cid}{r}")

    # A dropped list holding BOTH forms — [20, "A21"] — reaches a residue
    # twice: once unattributed and once via its chain, and the two land under
    # different labels. Suggesting "19, A22, 18, A19, 22" reads as five
    # residues when it is three, in two formats, inside the message the user
    # is reading to recover from a rejection. Prefer the attributed label and
    # drop the bare twin; with a uniform input (which is all any adapter emits,
    # since parse_hotspot_residues normalises the whole field to one shape)
    # nothing here changes.
    # Suppressing a bare suggestion because an attributed one shares its
    # number is only sound when there is ONE chain, where "19" and "A19" name
    # the same residue. On a homodimer they do not: both protomers carry 19,
    # so keying the suppression on the number alone let a single dropped
    # "B21" delete A19, A18 and A22 — the nearest clean neighbours of the
    # bare hotspot 20 — and the user was offered a distance-10 residue as the
    # closest thing available.
    attributed = (
        {r for cid, r in candidates if cid is not None}
        if len(by_chain) == 1 else set()
    )
    ranked = sorted(candidates.items(), key=lambda kv: (kv[1][0], kv[0][1]))

    # Group by the chain the suggestion belongs to, then take from each group
    # in turn. One global top-N starves a protomer: with two dropped hotspots
    # on different chains and a 6-slot budget, whichever chain has the tighter
    # neighbours takes all six, and the user is told nothing at all about the
    # other one — the message names "chain A" residues while their chain B
    # hotspot sits there unaddressed.
    by_group: dict = {}
    for (cid, resnum), (_dist, label) in ranked:
        if cid is None and resnum in attributed:
            continue
        by_group.setdefault(cid, []).append(label)

    out: list = []
    groups = list(by_group.values())
    for slot in range(max(len(g) for g in groups) if groups else 0):
        for group in groups:
            if slot < len(group):
                out.append(group[slot])
                if len(out) >= max_suggestions:
                    return out
    return out


def _verdict_from_normalizer_value_error(
    tool_slug: str, target_chain: str, exc: ValueError,
    pdb_bytes: bytes, af_suggestion: Optional[AlphaFoldSuggestion],
) -> PreflightVerdict:
    """Translate a normalize_for_*'s ValueError into a user-facing NEEDS_FIX."""
    msg = str(exc)
    # Two known cases. Match on substring so we don't re-implement raising.
    if "Target chain" in msg and "not present" in msg:
        # Try to extract the actual chain list from the message tail.
        present: list = []
        try:
            # The message ends "Found chains: ['A', 'B']" — parse loosely.
            tail = msg.split("Found chains:", 1)[1]
            for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
                if f"'{ch}'" in tail:
                    present.append(ch)
        except IndexError:
            pass
        if not present:
            # Fall back: walk the raw bytes for chain ids.
            present = sorted({
                chr(raw[21]) for raw in pdb_bytes.split(b"\n")
                if (raw.startswith(b"ATOM") or raw.startswith(b"HETATM"))
                and len(raw) > 21
            })
        if len(present) == 1:
            fix = f"Did you mean chain {present[0]}? Click below to use it."
        elif present:
            fix = (
                f"This PDB has chain(s) {', '.join(present)} — pick one of "
                f"those in the Target chain field."
            )
        else:
            fix = (
                "Inspect your PDB in PyMOL or ChimeraX to identify the "
                "antigen chain, then type that chain ID in the Target chain field."
            )
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=CleanupSummary(),
            hotspot_status={"surviving": [], "dropped": []},
            reason=(
                f"Target chain {target_chain!r} isn't in this PDB. "
                f"Found chain(s): {', '.join(present) if present else '(none)'}."
            ),
            suggested_fix=fix,
            alphafold=af_suggestion,
        )
    if "no standard polymer residues" in msg:
        return PreflightVerdict(
            kind=VerdictKind.NEEDS_FIX,
            tool_slug=tool_slug,
            target_chain=target_chain,
            cleanup=CleanupSummary(),
            hotspot_status={"surviving": [], "dropped": []},
            reason=(
                "This PDB has no standard protein residues after cleanup — "
                "the file may be all ligands, waters, or non-standard residues."
            ),
            suggested_fix=(
                "Confirm the upload is a protein structure, not a small "
                "molecule or carbohydrate-only file."
            ),
            alphafold=af_suggestion,
        )
    # Unknown ValueError shape — surface its message verbatim.
    return PreflightVerdict(
        kind=VerdictKind.NEEDS_FIX,
        tool_slug=tool_slug,
        target_chain=target_chain,
        cleanup=CleanupSummary(),
        hotspot_status={"surviving": [], "dropped": []},
        reason=msg,
        suggested_fix=(
            "Open the PDB in PyMOL or ChimeraX, save a clean copy with the "
            "antigen chain only, and re-upload."
        ),
        alphafold=af_suggestion,
    )
