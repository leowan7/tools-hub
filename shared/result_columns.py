"""Per-tool result columns + primary sort key for the merged campaign
results table.

The campaign results page (``templates/runs/detail.html``) pools candidates
from every sub-job into ONE table, so it needs the tool's column set and a
single ranking key up front — the per-tool ``*_results.html`` partials each
hard-code their own ``{% set columns %}`` line, which only works when the whole
table is one job. This module is the shared source of truth for the seven
fan-out (campaign-capable) tools; keep it in sync with the matching
``templates/tools/<tool>_results.html`` column lists.

``direction`` is the sense of the PRIMARY metric only: ``"desc"`` = higher is
better (ipTM, reward, contacts), ``"asc"`` = lower is better (interface pAE).
It drives the global merge order; the per-column display formatting still lives
in the ``candidate_table`` macro.
"""

from __future__ import annotations

from typing import Optional

# Column sets mirror templates/tools/<tool>_results.html. Only the seven tools
# in shared.compute_campaigns.SUPPORTED_TOOLS reach the campaign results page.
_TOOL_RESULT_COLUMNS: dict[str, list[str]] = {
    "rfdiffusion": ["ipTM", "pLDDT", "i_pAE", "against_bar"],
    "bindcraft": ["ipTM", "pLDDT", "RMSD", "shape_complementarity", "surface_hydrophobicity"],
    "boltzgen": ["ipTM", "pLDDT", "refolding_rmsd", "against_bar"],
    "pxdesign": ["ipTM", "pLDDT", "pAE", "against_bar"],
    "rfantibody": ["ipAE", "pLDDT", "pAE", "against_bar"],
    # NO ``cluster_id`` HERE, and it is not an omission. It was listed until
    # 2026-09-10, and templates/components/candidate_table.html prints a null
    # as an em dash in its ``{% if raw is none %}`` branch — NOT the later
    # ``{% if fval is none %}`` branch, which is for a non-null unparseable
    # value — so the column was a header over nothing.
    #
    # 17,024 of 17,024 candidates carry ``"cluster_id": null`` in the
    # container's own smoke_result.json, across four length-sweep driver runs.
    # Those went straight from shard_driver.py to Modal and were never
    # RENDERED — what is measured is the value, not the em dash; an earlier
    # draft of this comment asserted a rendering that did not happen.
    #
    # Jobs stored in the production database were NOT read (that needs
    # credentials), but nothing could have written one into them either: the
    # only ingest is ``_pick(row, ("cluster_id",))`` against a column name that
    # appears in neither reward-CSV header this repo pins (no captured CSV is
    # committed anywhere, so "no upstream CSV has it" is more than the evidence
    # carries), and webhooks/modal.py only range-clamps what the container
    # sent. The precise form is "no code ORIGINATES a value": writes of the key
    # do exist — a coercion, and several name-only column declarations — so
    # "every occurrence is a read" would be wrong.
    #
    # See the note on ``_SCORE_COLUMNS["cluster_id"]`` in
    # tools/proteina/run_pipeline.py for where upstream's cluster ids actually
    # live and why they never arrive. A column header is a claim that the
    # number exists; this one had no source.
    "proteina": [
        "total_reward", "af2_iptm", "af2_plddt",
        "rf3_score", "binder_scrmsd",
    ],
    "iggm": ["epitope_contacts"],
    # germinal delivers the Chai-1 cofold's own confidence, under the canonical
    # names tools/germinal/run_pipeline.py::_METRIC_RENAMES maps germinal's
    # ``external_*`` keys onto (external_iptm -> iptm, external_plddt -> plddt,
    # external_pae -> pae, external_ptm -> ptm). All four survive
    # webhooks/modal.py::_sanitize_candidate's allowlist, so recovered rows
    # (shared/job_recovery.py::_candidate_from_partial) and final results
    # populate all three declared columns (ipTM, pLDDT, pAE). The mid-run live
    # streaming table in templates/job_detail.html hardcodes i_pAE and shows a
    # dash there for germinal until final results load.
    #
    # DELIBERATELY ABSENT, by the cluster_id rule above (a column header is a
    # claim the number exists) and scale integrity:
    #   pdockq2, ipsae -- germinal computes neither on the chai cofold backend
    #     this image pins. run_structure_prediction leaves ipsae None and
    #     chai's branch never sets it, so both are None on EVERY row.
    #   i_pae -- upstream germinal computes ``external_i_pae`` as
    #     ``pDockQ2_out["ifpae_norm"].mean()``, a [0, 1] higher-is-better
    #     normalized score, NOT an Angstrom PAE. Showing it under the hub's
    #     lower-is-better Angstrom i_pAE header would invert interpretation;
    #     whole-complex Angstrom ``pAE`` (``external_pae``, gated at < 7.5 in
    #     filter/final/vhh_hosted.yaml) is shown instead.
    #   interface_shape_comp, cdr3_hotspot_contacts, sc_rmsd -- real, measured,
    #     and in the final candidates list, but not allowlisted by the webhook,
    #     so a streaming row would show an em dash and then fill in at the end.
    #     Add them WITH the allowlist entry, not before it.
    "germinal": ["ipTM", "pLDDT", "pAE"],
    "mosaic": ["ipTM", "pLDDT", "i_pae"],
    # NO ``rfd4`` KEY, for the ``cluster_id`` reason above: a column header is a
    # claim the number exists. tools/rfd4/run_pipeline.py::_upload_design writes
    # ``{"rank", "name", "pdb_key"}`` plus, when the binder chain is
    # identifiable, ``sequence`` -- no numbers at all -- so every metric column
    # rfd4 could be given would render an em dash on every row. The scoring leg
    # that supplies one is a separate boltz2 job, spawned from this page's
    # second-opinion fold (rfd4 is in shared/refold.py::SOURCE_TOOLS).
    # Those cofold scores DO now reach the rfd4 table, as of 2026-11-11, but
    # not through this dict: templates/components/candidate_table.html draws a
    # conditional ipTM column from the ``refold_scores`` map
    # (shared/refold_scores.py), which exists only once the customer has folded
    # a design and is per-row rather than per-tool. An entry here would claim
    # the number for every rfd4 row of every run, which is what this key's
    # absence is still saying. rfd4 also has
    # no entry in _TOOL_PRIMARY_METRIC below and none in
    # shared/compute_campaigns.py::SUPPORTED_TOOLS, so nothing asks this table
    # for an rfd4 ranking either. ``columns_for`` returns [] for an unknown
    # slug, which is the right answer here; templates/tools/rfd4_results.html
    # carries the same note and asks this table for nothing, passing its own
    # ``[]`` on the ordinary path. NOT on the recovered one: there it passes
    # ``recovered_columns(recovered)`` (shared/jobs.py::recovered_columns),
    # which is keyed on which of six score names appear in the rows it is
    # given and not on the slug, so what an rfd4 recovery renders is decided
    # by the rebuilt rows and not here.
}

# Primary metric each tool's designs are globally ranked by, and its direction.
# Interface pAE (rfantibody) is lower-is-better; every other headline metric is
# higher-is-better.
_TOOL_PRIMARY_METRIC: dict[str, tuple[str, str]] = {
    "rfdiffusion": ("ipTM", "desc"),
    "bindcraft": ("ipTM", "desc"),
    "boltzgen": ("ipTM", "desc"),
    "pxdesign": ("ipTM", "desc"),
    "rfantibody": ("ipAE", "asc"),
    "proteina": ("total_reward", "desc"),
    "iggm": ("epitope_contacts", "desc"),
    # ipTM descending, as for every other binder tool here. NOT the paper's own
    # ranking: germinal accepts designs as its filters pass them and never
    # ranks them against one another, so the hub picks the ordering and this is
    # the one its other binder pages already use.
    "germinal": ("ipTM", "desc"),
    "mosaic": ("ipTM", "desc"),
}

# Preset-specific primary metric overrides for tools whose ranking metric
# changes by design mode (e.g. Mosaic contrastive mode ranks on selectivity).
_PRESET_PRIMARY_METRIC: dict[tuple[str, str], tuple[str, str]] = {
    ("mosaic", "contrastive"): ("selectivity_iptm_delta", "desc"),
}


# Headline metrics some pipelines emit at the RECORD ROOT rather than under
# ``scores``. Every ranking helper resolves ``scores`` first and then the root
# under the SAME key, so a metric whose root name differs from its display name
# resolves to nothing and orders nothing. The per-tool
# ``templates/tools/<tool>_results.html`` partials do this reshape inline for
# their own single-job table, which is why the campaign path silently lost it.
# Keep this in sync with those partials.
_ROOT_METRIC_ALIASES: dict[str, dict[str, str]] = {
    # iggm persists ``n_epitope_contacts``; its declared primary metric is
    # ``epitope_contacts`` (see _TOOL_PRIMARY_METRIC above).
    "iggm": {"n_epitope_contacts": "epitope_contacts"},
    # germinal emits flat lowercase keys at the record root
    # (tools/germinal/run_pipeline.py::_METRIC_RENAMES), while its declared
    # columns, primary metric, and SCORE_LEGENDS use canonical display casing.
    "germinal": {
        "iptm": "ipTM",
        "plddt": "pLDDT",
        "pae": "pAE",
        "ptm": "pTM",
    },
}


def normalize_candidate(cand: object, tool: str) -> object:
    """Return ``cand`` with any root-level metric lifted into ``scores``.

    A shallow copy is made only when something actually moves, so the common
    case (every tool outside ``_ROOT_METRIC_ALIASES``) is a pass-through. Existing ``scores``
    entries win, so a pipeline that starts emitting the metric properly is not
    overridden by its own legacy root key.
    """
    aliases = _ROOT_METRIC_ALIASES.get(tool)
    if not aliases or not isinstance(cand, dict):
        return cand
    scores = dict(cand.get("scores") or {})
    moved = False
    for root_key, score_key in aliases.items():
        if scores.get(score_key) is None and cand.get(root_key) is not None:
            scores[score_key] = cand[root_key]
            moved = True
    if not moved:
        return cand
    out = dict(cand)
    out["scores"] = scores
    return out


def columns_for(tool: str) -> list[str]:
    """Display columns for a tool's merged campaign table ([] if unknown)."""
    return list(_TOOL_RESULT_COLUMNS.get(tool, []))


def primary_metric_for(
    tool: str, preset: Optional[str] = None,
) -> tuple[Optional[str], str]:
    """``(metric_key, direction)`` the tool's designs rank by.

    Checks preset-specific overrides first when ``preset`` is supplied, then
    falls back to the tool default or ``(None, "desc")``.
    """
    if preset:
        override = _PRESET_PRIMARY_METRIC.get((tool, str(preset).strip()))
        if override is not None:
            return override
    return _TOOL_PRIMARY_METRIC.get(tool, (None, "desc"))


def candidate_metric(cand: object, key: Optional[str]) -> Optional[float]:
    """Numeric value of ``key`` for a candidate, checking ``scores`` then the
    record root (mirrors how the table and filter helpers resolve metrics).
    Returns None when absent or non-numeric so it can sort last."""
    if not isinstance(cand, dict) or not key:
        return None
    scores = cand.get("scores")
    if isinstance(scores, dict) and scores.get(key) is not None:
        val = scores.get(key)
    else:
        val = cand.get(key)
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
