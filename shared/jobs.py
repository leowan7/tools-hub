"""Tool-job CRUD helpers backed by ``public.tool_jobs``.

Stream C (Wave-2 launch prep). A single tool_jobs row is the source of
truth for one GPU submission: status, Modal FunctionCall id, inputs,
result, error. The Flask routes, the job-status AJAX endpoint, and the
Modal callback webhook all read and write through this module.

Status transitions
------------------
    pending   -> running | succeeded | failed | timeout
    running   -> succeeded | failed | timeout

``pending`` means the row is inserted but Modal has not been polled yet.
``running`` is set on the first poll that returns "not ready".

Service-role writes bypass RLS (matches shared.credits). Anon reads go
through the self-read policy from migration 0005.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from shared import score_legends
from shared.credits import get_service_client

logger = logging.getLogger(__name__)

_TABLE = "tool_jobs"

VALID_STATUSES = frozenset(
    {"pending", "running", "succeeded", "failed", "timeout", "cancelled"}
)

TERMINAL_STATUSES = frozenset(
    {"succeeded", "failed", "timeout", "cancelled"}
)


def _normalize_result_shape(result: Optional[dict]) -> Optional[dict]:
    """Unwrap the legacy smoke/mini_pilot result wrapper at read time.

    The inline smoke/mini_pilot path returned a `{"status": "COMPLETED",
    "output": {"candidates": [...]}, "tier": ..., "gpu_seconds": ...}`
    dict, and the old `_interpret_pipeline_return` stored it raw as
    `tool_jobs.result`. Every template and helper that reads
    `job.result.get("candidates")` then saw nothing because candidates
    were nested under `result.output.candidates` (or, for the designs-only
    tools, `result.output.designs`). `_interpret_pipeline_return`
    now unwraps for new jobs, but rows persisted before that fix still
    have the wrapped shape. Normalize on read so every consumer (template
    render, PDB resolver, CSV/FASTA export, completion email) sees the
    flat shape regardless of when the row was written.
    """
    if not isinstance(result, dict):
        return result
    # Both per-candidate keys count: the designs-only tools (boltz2, iggm,
    # esmfold2_design) persist under "designs", and keying this check on
    # "candidates" alone left a wrapped designs row unflattened and therefore
    # invisible to every consumer — the exact failure this function exists to
    # prevent.
    if result.get("candidates") or result.get("designs"):
        return result
    nested = result.get("output")
    if not isinstance(nested, dict) or not (
        nested.get("candidates") or nested.get("designs")
    ):
        return result
    merged = dict(nested)
    for key in ("tier", "gpu_seconds", "runtime_seconds", "backfilled"):
        if key in result and key not in merged:
            merged[key] = result[key]
    return merged


def _name_after_file(row: Any) -> Any:
    key = row.get("pdb_key") if isinstance(row, dict) else None
    if not isinstance(key, str) or not key.endswith("_complex.pdb"):
        return row
    name = key.rsplit("/", 1)[-1][: -len("_complex.pdb")]
    if not name or row.get("name") == name:
        return row
    return {**row, "name": name}


def _esmfold2_design_names(tool: str, result: Any) -> Any:
    """Re-derive each esmfold2-design design's ``name`` from its ``pdb_key``.

    Rows written before the fix in run_pipeline.py::_shape_designs and
    modal_app.py::_aggregate carry a name that follows the design's sorted
    POSITION while its pdb_key, sequence and scores follow the design itself
    (job dffc8f2b showed design_1's sequence under "design_0"). The file is
    saved as ``f"{name}_complex.pdb"`` (run_pipeline.py::_save_complex_pdb),
    so its stem is the true name. A row whose name already matches is kept
    as is; a recovered row (``designs/<file>``, no name, from
    shared/job_recovery.py::_candidate_from_partial) gains its file's stem.
    The stored dict is copied, not mutated. All three pinned by
    tests/test_esmfold2_design_name_matches_file.py.

    ponytail: a pre-fix design with no pdb_key keeps its stored name; there
    is nothing left to derive the right one from.
    """
    if tool != "esmfold2-design" or not isinstance(result, dict):
        return result
    fixed = {
        key: [_name_after_file(r) for r in rows]
        for key in ("candidates", "designs")
        if is_candidate_array(rows := result.get(key))
    }
    return {**result, **fixed} if fixed else result


# THE STORED VERDICT IS NOT READ HERE ANY MORE, AND MUST NOT COME BACK.
#
# There was a ``PASS_FILTER_STATUSES`` frozenset on this line, and helpers
# below that resolved a candidate's ``filter_status`` out of storage. Every
# pipeline stamps that word at the end of a run, against thresholds that have
# since moved, and a frozen verdict cannot move with them: 65 BoltzGen
# candidates still say "below threshold" against an ipTM bar that
# llm-proteinDesigner#22 removed because the refold cannot reach it.
#
# The bar is now applied when a page renders, from the measurements plus
# shared.score_legends.GATE_COLUMNS. See the block comment there for the four
# production defects this makes impossible rather than merely fixed, and
# tests/test_derived_verdicts.py for the grep that keeps ``filter_status``
# out of shared/, blueprints/ and templates/. The single carve-out is
# ``shared.score_legends.is_fabricated``, which reads the "stub (smoke)"
# PROVENANCE marker stored in that same field -- a fact about where a number
# came from, not a judgement about the design. The test names that one
# function explicitly rather than matching a pattern, so a second reader
# cannot slip in beside it.


def is_candidate_array(value: object) -> bool:
    """True iff ``value`` is a per-candidate array -- the ONE shape answer.

    ``result["candidates"]``, ``result["designs"]`` and ``result["sequences"]``
    used to be shape-checked by every reader separately, in this module, in
    shared/email.py and in blueprints/admin.py. Spelling the test once per
    reader let them disagree, and the disagreements were SILENT: a shape one
    reader accepted and another rejected cost a wrong count, a wrong headline
    noun or a wrong persisted blob rather than an error. Every reader that
    LOOKS ONE OF THOSE KEYS UP AND ANSWERS ITS SHAPE now calls this, so the
    next shape question is answered here rather than once more. That is
    narrower than "every reader": a function that CONSUMES the array without
    ever asking what shape it is -- iterating it, counting it, indexing it --
    never answered the question, and several do exactly that and are left
    alone. ``test_no_reader_spells_its_own_shape_gate`` in
    tests/test_candidate_array_shape.py derives the answering set from the
    source and fails on a raw ``isinstance`` gate over one of those keys.

    A READER OUTSIDE THAT SET, deliberately: ``shared/exports.py``'s
    ``_dict_candidates`` is handed the array rather than looking it up, and
    keeps its own ``(list, tuple)`` line. Its docstring gives the reason, and
    names this module: importing from here pulls Supabase in through the
    ``shared.credits`` import above, which that module stays free of. So the
    two agree by test rather than by shared code:
    tests/test_malformed_candidate_row_render.py::
    test_the_export_and_render_accessors_agree_by_value asserts
    ``_dict_candidates(x) == display_rows(x)`` for a list AND a tuple, which
    fails if either side's shape answer moves without the other.

    A ``tuple`` counts: Jinja iterates one, so the templates rendered rows the
    ``list``-only readers did not count -- see :func:`display_rows` for the
    divergence that widening removed. Nothing else counts. The array is
    indexed BY POSITION downstream (``shared/storage.py`` stages the starred
    design out of :func:`candidate_records` with the index the user posted),
    which a ``set`` has no stable order to answer and a generator would let
    the first reader consume; ``str`` and ``bytes`` are sequences that would
    iterate into characters.

    SHAPE ONLY, deliberately. Which key to read, whether the result is
    normalised first, and what an EMPTY array means stay with each caller,
    because those are the points where the readers differ ON PURPOSE --
    :func:`candidate_count` records why an empty array must short-circuit the
    key search rather than fall through to the other key.
    """
    return isinstance(value, (list, tuple))


def candidate_records(result: Optional[dict]) -> list:
    """Return a job result's per-candidate list, tolerant of the tool's shape.

    The per-candidate array lives under one of two keys depending on which
    pipeline produced the result:

    * ``result["candidates"]`` — the canonical binder-design shape
      (pxdesign/rfantibody/bindcraft/boltzgen), scores nested under
      ``candidate["scores"]``.
    * ``result["designs"]`` — the cofold/design shape (boltz2,
      esmfold2_design), metrics inline at the candidate root. These rows carry
      no ``candidates`` key, so a reader that only looks at ``candidates``
      silently sees nothing.

    ``candidates`` is preferred when both are present (esmfold2_design emits
    both). The result is normalized for the legacy wrapped shape first, so a
    ``result.output.candidates`` row is read the same as a flat one. A tuple
    is read like a list and copied, so the return is always a ``list`` and
    every row keeps its position. Returns ``[]`` for any other shape.
    """
    result = _normalize_result_shape(result)
    if not isinstance(result, dict):
        return []
    for key in ("candidates", "designs"):
        recs = result.get(key)
        if is_candidate_array(recs):
            # Not a shape test: the shape question was answered above. An
            # already-list array is returned BY REFERENCE, as it always has
            # been, and anything else the predicate accepts is copied so the
            # return type is a list either way.
            return recs if isinstance(recs, list) else list(recs)
    return []


# The raw ``designs`` key each results partial sorts on when it has no stored
# ``candidates`` to show, as (key, descending). Mirrors the ``sort_by_number``
# line in templates/tools/<tool>_results.html; held level with it by
# tests/test_export_page_parity.py, which renders each page and compares.
_DESIGNS_PAGE_SORT: dict[str, tuple[str, bool]] = {
    "af2": ("mean_plddt", True),
    "colabfold": ("mean_plddt", True),
    "esmfold": ("mean_plddt", True),
    "boltz2": ("iptm", True),
    "esmfold2-design": ("iptm", True),
    "iggm": ("n_epitope_contacts", True),
    "opendde": ("rank", False),
}


def _single_fold_record(tool: Optional[str], result: dict) -> list:
    """An ESMFold single-fold result as a one-row list, else ``[]``.

    That result has no ``candidates`` or ``designs`` array: its fields sit at
    the root of the dict tools/esmfold/run_pipeline.py ``_run_single`` writes,
    so without this row its CSV, FASTA and ZIP exports were empty. The row
    takes the fields named below; the structure goes in as
    ``pdb_content_b64``, the inline field the ZIP reads. Absent fields are
    left out rather than written as ``None``.
    """
    if tool != "esmfold" or not (result.get("pdb_b64") or result.get("sequence")):
        return []
    row = {
        "name": "esmfold",
        "pdb_key": "esmfold.pdb" if result.get("pdb_b64") else None,
        "sequence": result.get("sequence"),
        "mean_plddt": result.get("mean_plddt"),
        "ptm": result.get("ptm"),
        "total_length": result.get("total_length"),
        "chain_count": result.get("chain_count"),
        "pdb_content_b64": result.get("pdb_b64"),
    }
    return [{k: v for k, v in row.items() if v is not None}]


def page_ordered_records(tool: Optional[str], result: Optional[dict]) -> list:
    """:func:`candidate_records` in the order the job page lists them.

    Non-empty stored ``candidates`` are shown as stored; otherwise the page
    shows ``designs`` re-sorted (the ``recovered or candidates`` line in each
    partial), so an export numbering the stored list called a different design
    "rank 1" than the page did (QA 2026-09-30 P1-2). An EMPTY ``candidates``
    beside a non-empty ``designs`` is read the page's way too, where
    :func:`candidate_records` would return ``[]``. No row is dropped.
    An ESMFold single-fold result, which has neither array, is read as the
    one row :func:`_single_fold_record` builds.
    """
    from shared.ranking import sort_by_number  # noqa: PLC0415

    normalized = _normalize_result_shape(result)
    if not isinstance(normalized, dict):
        return []
    stored = normalized.get("candidates")
    if is_candidate_array(stored) and len(stored) > 0:
        return list(stored)
    designs = normalized.get("designs")
    if not is_candidate_array(designs):
        return candidate_records(result) or _single_fold_record(tool, normalized)
    spec = _DESIGNS_PAGE_SORT.get(tool or "")
    if spec is None:
        return list(designs)
    return sort_by_number(designs, spec[0], reverse=spec[1])


def candidate_count(result: Optional[dict]) -> Optional[int]:
    """How many per-candidate records a result carries, or ``None`` when the
    shape does not say.

    THE COMPANION TO :func:`candidate_records`, AND THE REASON IT CANNOT ANSWER
    THIS. ``candidate_records`` returns ``[]`` for two unrelated facts: a job
    that really delivered zero designs (``{"candidates": []}``), and a result
    whose shape this module cannot read at all (``{"something_else": [...]}``,
    a NULL result, a non-dict). A caller that range-checks an index against
    ``len(candidate_records(...))`` therefore has to choose which of the two to
    be wrong about, because ``0`` means both.

    Here they are different values: ``0`` is a read count and ``None`` is "not
    stated". Same keys in the same order as ``candidate_records``, over the same
    normalized result, so the two can never disagree about which array they are
    describing.
    """
    result = _normalize_result_shape(result)
    if not isinstance(result, dict):
        return None
    for key in ("candidates", "designs"):
        recs = result.get(key)
        if is_candidate_array(recs):
            return len(recs)
    return None


def display_rows(rows) -> list:
    """The RENDER-layer read of a candidate list: same length, same order,
    every row a Mapping.

    :func:`candidate_records` deliberately does NOT do this, and must not.
    Its list is indexed BY POSITION downstream: ``shared/target_results.py``
    and ``shared/compute_campaigns.py`` stamp each row's ``_source_index``
    from ``enumerate`` over the raw list -- skipping non-Mapping rows but
    still counting them -- and the three ``candidate_records(job.result)``
    call sites in ``blueprints/lab_projects.py`` index straight into it
    through ``shared/storage.py::stage_campaign_candidates`` to stage the
    starred design for the wet lab. Dropping a malformed row there would
    renumber every row after it and ship the lab a DIFFERENT design from
    the one the user starred.

    So this coerces instead of filtering. A non-Mapping row becomes ``{}``,
    which renders as a row of em dashes and leaves every later row on its own
    index. Counts are therefore unchanged -- the malformed row is still shown
    and still counted, which is what keeps the page, the completion email and
    ``_source_index`` describing one list.

    A tuple is read like a list -- here and in every other reader of this
    array: :func:`is_candidate_array` answers that for the readers that route
    through it, and ``shared/exports.py``'s ``_dict_candidates``, which keeps
    its own line instead, is held level with them by test. So the page, the
    completion email and the exports agree on how many rows a tuple holds.
    Narrowing this to ``list`` alone would render the zero-candidate empty
    state over rows that are all perfectly good: a silent wrong answer, and
    worse than the crash it replaces, because the page still returns 200 and
    nothing reports it.
    Widening it here alone would have preserved a divergence rather than
    created one: before this change the partials iterated the raw value, so
    a tuple already rendered rows the email did not count and the download
    did not contain. Routing them all through one reader is what made that
    fixable in one place. Both are pinned by
    tests/test_malformed_candidate_row_render.py::
    test_a_tuple_of_good_rows_is_not_blanked and by
    tests/test_malformed_candidate_row_render.py::
    test_a_tuple_container_is_counted_the_same_everywhere. Anything that is
    not a row sequence -- a dict, a scalar, ``None`` -- still returns ``[]``.

    The other readers of the same array were ``list``-only when this one was
    widened, which is the divergence :func:`is_candidate_array` closed. They
    are not listed here, because a list inside a docstring cannot notice the
    next reader: tests/test_candidate_array_shape.py derives the set from the
    source instead, and fails on a reader that looks one of the keys up and
    still spells its own ``isinstance`` gate. A reader HANDED the array is
    outside that sweep however it gates -- this function is one, and so is
    ``shared/exports.py``'s ``_dict_candidates``, which unlike this one keeps
    its own gate for the import reason :func:`is_candidate_array` records,
    along with the test that holds the two level. The sweep cannot enumerate
    that class, so this is not a claim that those are the only two.

    Hardening, not a report of a live failure: no in-repo producer writes a
    non-dict row. The render layer was simply the only reader with no guard,
    while the aggregators above it already had one.
    """
    if not is_candidate_array(rows):
        return []
    return [r if isinstance(r, Mapping) else {} for r in rows]


def recovered_total(job, rows) -> int:
    """How many designs a recovered run set out to make.

    A result from ``shared/job_recovery.py`` carries no ``designs_total``, and
    ``reconstruct`` there skips any design whose structure is missing from
    Storage, so the rebuilt list's length can undercount the run. The total is
    read from ``job.inputs._progress``, the snapshot ``_completion_signal``
    there reads; with none usable, the rebuilt list's length.
    tests/test_recovered_job_rendering.py::
    test_a_lossy_recovery_shows_the_run_total holds it.
    """
    try:
        total = int(job.inputs["_progress"]["designs_total"])
    except (AttributeError, KeyError, TypeError, ValueError):
        total = 0
    return max(total, len(display_rows(rows)))


def requested_designs(job) -> Optional[int]:
    """The design count a run's form asked for, or ``None``.

    Read from ``job.inputs`` under the tool's form field as
    :func:`shared.compute_campaigns.design_param_key` names it. ``None`` when
    the tool has no such field, or the stored value is not a positive integer.
    """
    from shared.compute_campaigns import design_param_key  # noqa: PLC0415

    key = design_param_key(getattr(job, "tool", None) or "")
    inputs = getattr(job, "inputs", None)
    if not key or not isinstance(inputs, Mapping):
        return None
    try:
        count = int(inputs.get(key))
    except (TypeError, ValueError):
        return None
    return count if count > 0 else None


def recovered_columns(rows) -> list:
    """The score columns a list rebuilt by ``shared/job_recovery.py`` can fill.

    A results partial's own column list (``epitope_contacts``, ``AA``,
    ``chains``...) names end-of-run fields a rebuilt row does not carry, so it
    renders a recovered row as dashes. This is the intersection instead: the
    names ``_candidate_from_partial`` writes into ``scores`` that one of the
    six partials calling this declares as a column, ordered so each tool's
    primary metric comes first (``mean_pLDDT`` for af2/colabfold/esmfold,
    ``ranking_score`` for opendde, ``ipTM`` for boltz2), and returned only
    where some row carries the key.

    NOT every key the rebuild writes: ``complex_plddt`` / ``complex_iplddt``
    are in a kept boltz2 row's scores but no template declares either as a
    column (boltz2 renders the native field under the name ``pLDDT``), and
    proteina's score names are read by a partial that does not call this.
    tests/test_recovered_job_rendering.py::
    test_a_recovered_run_shows_the_scores_it_kept and
    tests/test_streamed_scores_survive_the_gates.py hold the list.
    """
    present = {
        k for r in display_rows(rows)
        if isinstance(r.get("scores"), Mapping) for k in r["scores"]
    }
    return [c for c in ("mean_pLDDT", "ranking_score", "ipTM",
                        "pLDDT", "i_pae", "n_hotspot_contacts")
            if c in present]


def headline_candidate(
    records, tool: str, preset: Optional[str] = None
) -> tuple[Optional[dict], "score_legends.Judgement"]:
    """``(record, Judgement)`` for the design a page should LEAD with.

    The first record that is neither shown to fall short NOR built on a
    declared placeholder, in the order the pipeline stored them. When no
    record qualifies it falls back -- a page with candidates has to show one
    -- preferring a record with real measurements that missed the bar over one
    whose metrics are stand-ins. It hands the fallback's own judgement back
    with it, so the caller renders the shortfall (or the "not usable" note)
    rather than presenting the pick unqualified.

    WHY A STORED ORDER NEEDS THIS AT ALL. ``result["candidates"][0]`` is
    whatever the container ranked first, and a container ranks on its ranking
    key, not on its bar. esmfold2-design job 2b917b54 stores a pI 11.95
    poly-Leu/Arg scaffold at ipTM 0.9556 ahead of a pI 5.67 design at 0.9354
    that clears the bar: read blind, the reject headlines a page, an email or
    a share card. Same argument #216 made for verdicts, applied to a stored
    ORDER -- fixing a pipeline reaches no job that has already run, and
    deriving reaches all of them.

    NOT SHOWN TO FALL SHORT, not "meets": an ``unjudged`` record is eligible.
    Judging unmeasured rows as failures is the mistake ``shared.ranking``
    records sinking 240 recovered pxdesign rows at ipTM 0.99 below 100
    bindcraft rows at 0.70, and it would be worse here, where sinking every
    row means the fallback picks record 0 again with nothing gained.

    BUT ``unusable`` IS SUNK, and the predicate is ``shared.ranking``'s
    verbatim for that reason -- the two decide the same question and may not
    disagree. ABSENT AND BROKEN ARE NOT THE SAME THING: an absent metric is
    the ordinary shape of a rebuilt row, while a declared placeholder (a
    boltzgen refolding RMSD of exactly 0.00, an rfdiffusion 0.0/0.0/99.0, a
    "stub (smoke)" row) is evidence the pipeline could not produce a number at
    all. Both are ``unjudged``, so a predicate of ``!= "below"`` alone floated
    a placeholder row to the headline ahead of a design that genuinely met the
    bar -- silently, because the page prints no shortfall for an unjudged
    pick.

    THIS DOES NOT RE-RANK. Only the headline moves; a table rendered from the
    same list keeps the pipeline's order, and the caller is expected to say
    which row it picked when the two differ. Re-sorting the table on the bar
    is ``shared.ranking``'s job and it reads a different set of rules.

    ``preset`` is the run's MODE for a tool in
    ``score_legends.MODE_GATE_COLUMNS`` and is inert for every other tool; see
    :func:`score_legends.gate_columns`. Resolve it with
    ``score_legends.result_mode(job.result)`` falling back to ``job.preset``.
    """
    rows = [r for r in (records or []) if isinstance(r, dict)]
    if not rows:
        return None, score_legends.Judgement("unjudged", (), ())
    # One judge() per record until the answer is found, which on a tool with
    # no bar is one call and not one per design; a campaign result carries
    # hundreds of records and this runs once per compare column.
    fallback = None
    measured_fallback = None
    for row in rows:
        verdict = score_legends.judge(tool, row, preset=preset)
        if verdict.verdict != "below" and not verdict.unusable:
            return row, verdict
        if fallback is None:
            fallback = (row, verdict)
        if (
            measured_fallback is None
            and verdict.verdict == "below"
            and not verdict.unusable
        ):
            # A CLEANLY MEASURED SHORTFALL BEATS A STAND-IN as the thing to
            # show when nothing qualifies: "pLDDT 72.4, below 80" tells the
            # reader something, "not usable" tells them the pipeline failed.
            #
            # ``not verdict.unusable`` IS LOAD-BEARING, and omitting it was a
            # regression. A record can be BOTH: judge returns "below" with a
            # non-empty ``unusable`` when one leg falls short and a DIFFERENT
            # leg holds a declared placeholder. Such a row matched
            # ``verdict == "below"`` and so displaced a purely-unusable one --
            # and because the page answers "below" first, that row's "not
            # usable" note then rendered nowhere. A confident shortfall
            # sentence replaced an honest disclosure about a design whose
            # other metric was never measured.
            measured_fallback = (row, verdict)
    return measured_fallback or fallback


def supports_headline_claim(
    result: Optional[dict], tool: str, preset: Optional[str] = None
) -> bool:
    """Whether "the top design of this run" means anything for this result.

    THE TEST IS THE SHAPE PLUS ONE FLAG: does the result carry a ``candidates``
    array that a container actually built? That is the canonical binder-design
    shape and the container ORDERS
    it -- see :func:`headline_candidate`, which exists precisely because
    ``candidates[0]`` is "whatever the container ranked first". A ``designs``
    array carries no ordering guarantee at all: for af2 / colabfold / esmfold
    at the ``batch`` tier, and for boltz2, it is one record per INDEPENDENTLY
    SUBMITTED sequence in submission order (``designs_out`` is built by
    ``.append()`` and never sorted -- tools/af2/run_pipeline.py::_run_batch,
    tools/boltz2/run_pipeline.py::main, the latter stamping ``"rank": i``
    straight off the enumeration index). Its head is whichever sequence the
    customer pasted first, and nothing about it is "top".

    A BAR IS NOT A SUBSTITUTE FOR AN ORDER, and a two-armed version of this
    function that also returned True whenever ``tool_has_bar`` held was
    written, probed, and retracted before it shipped.
    :func:`headline_candidate` DOES NOT RE-RANK -- it returns the FIRST record
    not shown to fall short, in stored order -- so on an unranked list a bar
    only narrows WHICH arbitrary record gets crowned. Probed on this tool: an
    esmfold2-design ``designs`` list of d0 (ipTM 0.80, pI 5.0) and d1 (ipTM
    0.95, pI 5.0), both clearing the bar, crowns d0 while 0.95 sits in the
    same run. The first probe of the bar arm missed this only because its
    fixture had a single clearing design. THAT LAST CLAUSE IS WRONG and a
    reviewer disproved it by building the variant: with one clearing design
    the shipped assertion still fails under the bar arm. Two clearing designs
    is the better DEMONSTRATION -- it shows why a bar cannot order an
    unordered list -- not the only fixture that detects it.

    What the shape test costs and what it keeps, checked per shape:
    esmfold2-design writes ``candidates``
    (tools/esmfold2_design/modal_app.py::_aggregate) so modern rows still
    qualify and the pI 11.95 reject is still filtered; its LEGACY
    ``designs``-only rows abstain, which is exactly what
    ``result["candidates"]`` returned for them before any of this; bindcraft
    declares no gate columns yet ships a ranked ``candidates`` array, and
    still qualifies on the shape alone.

    THE READ IS WHAT NEEDS THE GATE, NOT THE BAR. Applying a bar to a read
    that already existed is safe; WIDENING a read is what puts a surface in
    front of shapes it was never written for. This function exists because
    ``_top_score_for_share`` moved from ``result["candidates"]`` to
    :func:`candidate_records` and inherited the ``designs`` shapes along with
    the fix.

    A RECOVERED ROW CARRIES THE CANONICAL SHAPE WITHOUT THE ORDER BEHIND IT,
    which the shape test alone cannot see.
    ``shared/job_recovery.py::recover_stuck_job_result`` writes ``candidates``
    for ANY tool, with no tool branch above it, and
    ``shared/job_recovery.py::reconstruct`` fills that list from the streamed
    ``inputs._partial_candidates`` by ``.append()`` or, failing that, from a
    Storage file listing by ``enumerate`` -- neither is a ranking and neither
    sorts. The row is then stored ``succeeded`` by
    ``shared/jobs.py::timeout_stuck_job``, so it reaches every reader a
    webhook row would. Hence the recovery writer's own ``backfilled`` flag is read
    here; ``test_a_recovered_run_gets_no_score_at_all`` holds it.

    This is WIDER than the shape test it guards, deliberately: it abstains for
    esmfold2-design too, whose native ``candidates`` array IS ranked. A
    recovered one is not, and the flag cannot tell which tool it came from.

    ``tool`` and ``preset`` are accepted and deliberately unused: every caller
    already has them, and an answer drawn from the result alone is a decision
    this docstring records rather than a signature that forecloses it.

    The key is tested in ``candidate_records``' own order over the same
    normalized result, so the two can never disagree about which array they
    are describing -- the same contract :func:`candidate_count` keeps.
    """
    normalized = _normalize_result_shape(result)
    if not isinstance(normalized, dict) or not is_candidate_array(
        normalized.get("candidates")
    ):
        return False
    return not normalized.get("backfilled")


def candidate_meets_bar(
    tool: str, cand: object, preset: Optional[str] = None
) -> bool:
    """True iff ``cand``'s measurements meet every leg of ``tool``'s bar.

    Evidence of meeting the bar, which is not the same as absence of evidence
    against it — an ``unjudged`` record returns False here. Two callers want
    two different questions answered and the asymmetry is deliberate:

    * COUNTING (this function, via :func:`count_candidates_meeting_bar`, and
      the campaign card beneath it). "N designs meet the bar" is a claim, and
      a design whose refold never ran has not been shown to meet anything.
    * ORDERING (``shared.ranking``). There, a record is sunk only on evidence
      that it FAILED, because unjudged is not failed: judging unmeasured rows
      as failures once sank 240 recovered pxdesign rows at ipTM 0.99 below 100
      bindcraft rows at 0.70, handed the target's best design rank 161, and
      pushed 100 rows past the display cap entirely.

    ``tool`` leads the signature because it decides which bar applies at all;
    a record carries no opinion about that any more.

    ``preset`` is the RUN's mode for a tool in
    ``score_legends.MODE_GATE_COLUMNS`` and inert for every other tool. A
    record does not carry one -- a mode is a property of the run, not of the
    design -- so the caller resolves it once per result and hands it down;
    :func:`count_candidates_meeting_bar` is the caller that does.
    """
    return score_legends.judge(tool, cand, preset=preset).verdict == "meets"


def count_candidates_meeting_bar(
    result: Optional[dict], tool: str, preset: Optional[str] = None
) -> int:
    """How many of a job's designs meet ``tool``'s bar. Shape-tolerant across
    the ``candidates[]`` / ``designs[]`` split.

    Two regimes, and which one applies is now a property of the TOOL rather
    than an inference from what one result happened to store:

    * The tool declares gate columns — only designs that meet every leg count.
    * The tool declares none (bindcraft ships only its own accepted designs;
      proteina, iggm and opendde have no gate) — every delivered record counts,
      because each is already a keeper or the tool has no bar to fall short of.

    The regime used to be read off whether any record carried a
    ``filter_status``, which made it depend on which container version ran and
    on whether job recovery had rebuilt the row. bindcraft stamps an
    unconditional ``"pass"`` and rfantibody stamps a real verdict, so the
    docstring that claimed both "omit the field" was false against the
    deployed containers and this regime was firing where it said it did not.

    Keeps the campaign total equal to the sum of what each child's own job
    page shows.

    A MODED TOOL'S REGIME IS RESOLVED FROM THIS RESULT, not from the cohort
    the result is being summed into. ``result`` IS one run, and a mode is a
    property of a run, so ``score_legends.resolve_mode`` can answer here even
    though ``tool_has_bar(tool)`` alone cannot. ``preset`` is only the
    fallback for a result that does not record its own mode; pass the job's or
    the campaign's stored preset.

    So a total over several runs is a sum of per-run counts, each taken
    against its own run's bar. That is what this number already was across
    TOOLS: a target's ``passed_total`` already adds designs judged on
    boltzgen's bar to designs judged on pxdesign's. Those two share an
    identical pLDDT leg and otherwise gate on different columns -- a
    refolding RMSD against an ipTM -- so the sum is already over unlike
    conjunctions.
    Mixing two MODES of one tool is the same operation, not a new one. What it
    is NOT is a single bar resolved for a whole cohort, which is the thing
    ``tool_has_bar``'s docstring refused and still refuses.

    THIS RE-LABELS DELIVERED WORK on esmfold2-design. Before, the tool
    declared no bar and every delivered record counted; a minibinder run now
    counts only designs meeting pI and ipTM, so real job 2b917b54 reports 1
    where it used to report 2. AND IT RE-LABELS scfv WORK TOO as of
    2026-09-14: that mode gained an entry in ``MODE_GATE_COLUMNS``, so an scFv
    run counts only designs meeting the CDR distogram proxy and ipTM where
    every delivered design used to count. Runs stored before the column split
    are reached through the legacy spelling in
    ``score_legends._COLUMN_ALIASES``; without it their designs would all read
    ``unjudged`` and the count would be zero.
    """
    records = candidate_records(result)
    if not records:
        return 0
    mode = score_legends.resolve_mode(tool, result, preset)
    if not score_legends.tool_has_bar(tool, mode):
        return len(records)
    return sum(1 for c in records if candidate_meets_bar(tool, c, mode))


@dataclass(frozen=True)
class ToolJob:
    """Immutable view of a tool_jobs row. Use ``to_dict()`` for templates."""

    id: str
    user_id: str
    tool: str
    preset: str
    status: str
    inputs: dict
    result: Optional[dict]
    error: Optional[dict]
    modal_function_call_id: Optional[str]
    job_token: str
    gpu_seconds_used: Optional[int]
    created_at: Optional[str]
    started_at: Optional[str]
    completed_at: Optional[str]
    campaign_label: Optional[str] = None
    failure_class: Optional[str] = None
    # Compute-campaign sub-job linkage (migration 0034). NULL on ordinary
    # single jobs; set only on sub-jobs created by the campaign driver.
    campaign_id: Optional[str] = None
    chunk_index: Optional[int] = None
    attempt: Optional[int] = None
    # design_targets linkage (migration 0039). Set on campaign sub-jobs (from
    # their campaign) and on standalone runs launched against a target, which
    # is the only way those rows reach the target's combined table at all.
    target_id: Optional[str] = None

    @classmethod
    def from_row(cls, row: dict) -> "ToolJob":
        return cls(
            id=str(row["id"]),
            user_id=str(row["user_id"]),
            tool=row["tool"],
            preset=row["preset"],
            status=row["status"],
            inputs=row.get("inputs") or {},
            result=_esmfold2_design_names(
                row["tool"], _normalize_result_shape(row.get("result"))
            ),
            error=row.get("error"),
            modal_function_call_id=row.get("modal_function_call_id"),
            job_token=row["job_token"],
            gpu_seconds_used=row.get("gpu_seconds_used"),
            created_at=row.get("created_at"),
            started_at=row.get("started_at"),
            completed_at=row.get("completed_at"),
            campaign_label=row.get("campaign_label"),
            failure_class=row.get("failure_class"),
            campaign_id=(str(row["campaign_id"]) if row.get("campaign_id") else None),
            chunk_index=row.get("chunk_index"),
            attempt=row.get("attempt"),
            target_id=(str(row["target_id"]) if row.get("target_id") else None),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tool": self.tool,
            "preset": self.preset,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "gpu_seconds_used": self.gpu_seconds_used,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "campaign_label": self.campaign_label,
            "failure_class": self.failure_class,
            "campaign_id": self.campaign_id,
            "chunk_index": self.chunk_index,
            "attempt": self.attempt,
            "target_id": self.target_id,
        }


# ---------------------------------------------------------------------------
# Failure classifier (drives the wallet settlement branch)
# ---------------------------------------------------------------------------
#
# Maps (status, error bucket, result) -> failure_class enum value, where
# enum values match the CHECK constraint in
# supabase/migrations/0029_tool_jobs_failure_class.sql.
#
# Refund policy by class:
#   succeeded, completed_no_yield, user_cancelled, safety_kill,
#   timeout_with_delivery
#       -> charge actual GPU consumed (settle_hold)
#   infra_crash, tool_error, preflight_miss, no_progress_timeout, unclassified
#       -> full refund (release_hold)
#
# The two timeout classes are one event split by what reached the user
# (Leo 2026-11-04): timeout_with_delivery bills a run that handed over
# real designs, no_progress_timeout refunds one that delivered nothing.
#
# The unclassified bucket is the deliberate judgment-case fallback per
# the tier-collapse spec: ambiguous failures default to refund so the
# user is never billed for a case we cannot confidently attribute.


# Failure classes that bill the user for consumed GPU time.
_BILLED_FAILURE_CLASSES: frozenset[str] = frozenset({
    "succeeded",
    "completed_no_yield",
    "user_cancelled",
    "safety_kill",
    # A timeout that delivered designs. Written only by the second CAS in
    # ``_keep_streamed_designs``, once the designs are actually on the row;
    # ``mark_timeout`` writes ``no_progress_timeout`` first. Needs
    # supabase/migrations/0047_timeout_with_delivery_failure_class.sql
    # applied, or that CAS fails the CHECK and the row stays refunded.
    "timeout_with_delivery",
})

# Failure classes that refund the full hold (no charge to the user).
_REFUNDED_FAILURE_CLASSES: frozenset[str] = frozenset({
    "infra_crash",
    "tool_error",
    "preflight_miss",
    "no_progress_timeout",
    "unclassified",
})

# Error buckets that map to specific failure classes. Anything not in
# this table on a 'failed' row defaults to 'unclassified' (refund).
_ERROR_BUCKET_TO_FAILURE_CLASS: dict[str, str] = {
    # Buckets this repo classifies; the emitter is cited per entry.
    "pipeline":                "tool_error",          # docker run_pipeline crashed (blueprints/jobs.py::job_status)
    # Supabase Storage upload failed. Emitters: blueprints/tools.py::tool_submit
    # (the input), and the all-uploads-failed guard in main() of
    # tools/iggm/run_pipeline.py and tools/opendde/run_pipeline.py, in
    # _run_batch_folds of tools/esmfold/run_pipeline.py, and in _run_batch of
    # tools/af2/run_pipeline.py and tools/colabfold/run_pipeline.py (the outputs).
    "storage":                 "infra_crash",
    # Modal SDK submit raised before the GPU pod started. Three emitters:
    # blueprints/tools.py::tool_submit, blueprints/jobs.py::_spawn_refold_job,
    # shared/compute_campaigns.py::_dispatch_chunk.
    "modal-submit":            "infra_crash",
    "preflight":               "preflight_miss",      # docker-side preflight check failed (ATOMIC-TOOLS.md)
    # Belt-and-suspenders. classify_terminal_state below answers a
    # status="cancelled" row from its own arm without ever reading a bucket,
    # and mark_cancelled is the only writer of this bucket, so reaching this
    # entry needs a `failed` row that carries it.
    "cancelled":               "user_cancelled",
    # Nothing in this repo writes this bucket. It is historical: migration
    # 0029_tool_jobs_failure_class.sql backfilled rows that already carried
    # it, and this entry keeps any such row classifying the same way.
    "overrun_safety_kill":     "safety_kill",
    # Reserved Modal-side buckets (not yet emitted; keep for future webhook payloads):
    "modal_crash":             "infra_crash",
    "modal_oom":               "infra_crash",
    "modal_timeout":           "no_progress_timeout",
}


def classify_terminal_state(
    *,
    status: str,
    error: Optional[dict] = None,
    result: Optional[dict] = None,
) -> Optional[str]:
    """Map a terminal job row to its failure_class enum value.

    Pure function. Returns NULL for non-terminal statuses so callers can
    distinguish "not yet classified" from "explicitly classified".

    The mapping is conservative: any 'failed' row whose error bucket is
    not in the known table classifies as 'unclassified', which routes
    to a full refund. This implements the spec's "judgment cases default
    to refund" policy without surfacing every novel bucket as a billed
    case.
    """
    if status == "succeeded":
        # A succeeded run that produced zero passing designs is
        # technically billable (we ran the GPU as ordered) but is
        # surfaced separately so ops can monitor the yield rate. The
        # zero-yield detection is best-effort because not every tool
        # emits a candidates array.
        candidates = None
        if isinstance(result, dict):
            candidates = result.get("candidates")
        if is_candidate_array(candidates) and len(candidates) == 0:
            return "completed_no_yield"
        return "succeeded"

    if status == "cancelled":
        return "user_cancelled"

    if status == "timeout":
        # Leo 2026-11-04: a timeout that handed the user real designs is
        # billed; one that delivered nothing stays refunded. Split on the
        # delivered candidates, the inverse of the ``completed_no_yield``
        # test above, so this pure function stays the only place a class is
        # decided. ``mark_timeout`` calls it with no result and so writes
        # the refunded class; the billed one is reached from
        # ``_keep_streamed_designs``, which calls this again with the result
        # it just wrote.
        candidates = None
        if isinstance(result, dict):
            candidates = result.get("candidates")
        if is_candidate_array(candidates) and len(candidates) > 0:
            return "timeout_with_delivery"
        return "no_progress_timeout"

    if status == "failed":
        if isinstance(error, dict):
            bucket = error.get("bucket")
            if isinstance(bucket, str):
                mapped = _ERROR_BUCKET_TO_FAILURE_CLASS.get(bucket)
                if mapped:
                    return mapped
        return "unclassified"

    # Non-terminal: leave NULL so the column reflects no decision yet.
    return None


def is_billed_failure_class(failure_class: Optional[str]) -> bool:
    """Return True iff the class bills the user for consumed GPU time.

    NULL (legacy / unclassified) returns False so unfamiliar paths
    default to refund. The caller is expected to pair this with the
    legacy fallback in ``_settle_wallet_hold_for_completed_job`` when
    the column is NULL on a known-good job row.
    """
    if failure_class is None:
        return False
    return failure_class in _BILLED_FAILURE_CLASSES


# Plain-words cause per failure class, for the job page and the completion
# email. Keyed on the enum that ``classify_terminal_state`` writes, so a class
# added there without a line here falls back to the generic sentence below
# rather than rendering the raw enum at the user.
_FAILURE_CLASS_PLAIN_WORDS: dict[str, str] = {
    "tool_error":          "The tool hit an error while running and stopped.",
    "infra_crash":         "The run could not be set up, or lost its machine, "
                           "on our side.",
    # Says what happened and attributes nothing, because the checks that
    # route here sit on BOTH sides of the fault line and this one sentence
    # serves all of them. It used to read "rejected the input", which is
    # false for most: tools/esmfold2_design/run_pipeline.py emits
    # ``preflight:weights`` for a checkpoint broken on OUR Volume,
    # tools/af2/run_pipeline.py and tools/colabfold/run_pipeline.py emit
    # ``preflight:jax-gpu``, tools/mpnn/run_pipeline.py emits
    # ``preflight:module`` -- all ours. But mpnn also emits
    # ``preflight:fixed_positions`` for "chain 'B' is not in the input PDB"
    # (tools/mpnn/run_pipeline.py:301-306), which genuinely IS the
    # customer's input. So this sentence cannot claim either side, and
    # attribution belongs to ``failure_advice``, which keys on the check.
    #
    # These checks do NOT all reach a _FAILURE_RULES row. Measured by
    # routing each tool's real detail string through ``failure_advice``
    # in the shape the POLL path stores (blueprints/jobs.py::job_status: the
    # flattened ``"preflight:weights -- detail"`` under a ``detail``
    # key), which is the only shape these nine tools produce -- they
    # return their terminal payload inline as ``smoke_result`` rather
    # than through /webhooks/modal, as that call site's own comment says:
    #
    #   preflight:weights              -> our_side  (the row lists it;
    #                                     measured in BOTH shapes, since
    #                                     the row now spells its
    #                                     separator as a class)
    #   preflight:jax-gpu "timed out"  -> timeout   (matched on the DETAIL,
    #                                                not the check)
    #   preflight:jax-gpu "(exit N)"   -> generic
    #   preflight:module               -> generic
    #   preflight:fixed_positions "is not in the input PDB"
    #                                  -> chain     (mpnn's own row)
    #   preflight:fixed_positions "appears more than once"
    #                                  -> fixed_positions (mpnn's own row;
    #                                     tools/mpnn/run_pipeline.py:294-299)
    #   preflight:fixed_positions "is not among the designed chains"
    #                                  -> fixed_positions (mpnn's own row;
    #                                     tools/mpnn/run_pipeline.py:310-322)
    #
    # For the generic ones this sentence is the page cause as well as the
    # email one, and all of them carry ``retry_unchanged=True``. The
    # fixed_positions lines are pinned by
    # tests/test_failed_run_page.py::TestSilentStubIsOurSide::test_mpnn_fixed_positions_routing.
    #
    # One of those is wrong advice, pre-existing and NOT fixed here: a
    # jax-gpu timeout -- ours, not theirs -- is told to ask for fewer designs
    # or crop the target. That is the same shape as telling someone to
    # change their seed when the seed cannot matter.
    "preflight_miss":      "A check on the GPU machine stopped the run "
                           "before it began.",
    "no_progress_timeout": "The run hit its time limit before it finished.",
    # Same event as no_progress_timeout, so the same cause sentence: only
    # the money differs, and the money sentence is not from this table --
    # the page reads it off the ledger (blueprints/jobs.py::_failure_money).
    # The designs it kept are named by shared/run_notices.py::kept_line.
    "timeout_with_delivery":
                           "The run hit its time limit before it finished.",
    "unclassified":        "The run stopped for a reason we could not identify.",
    "user_cancelled":      "You cancelled this run.",
    "safety_kill":         "We stopped the run for exceeding its safety limit.",
}


def failure_notice(job) -> Optional[dict]:  # noqa: ANN001
    """Plain-words cause + refund flag for a non-succeeded job. None if N/A.

    Returns ``{"cause": str, "refunded": bool}``. ``refunded`` is True only
    when the job carried a wallet hold AND the routing in
    ``_settle_wallet_hold_for_completed_job`` (below) bills it nothing: its
    class is in ``_REFUNDED_FAILURE_CLASSES``, or no GPU time was consumed
    (a billed class then settles at zero, and a NULL class takes that
    function's legacy refund arm). A NULL class WITH consumed seconds
    settles, so it is not claimed as refunded here. Free-tier runs never
    carried a hold, so they get the cause and no money sentence. Consumers:
    the ``failed`` tone of ``shared/email.py::_result_summary``, and
    ``failure_advice`` below for its fallback cause.
    """
    status = getattr(job, "status", None)
    if status in (None, "succeeded", "pending", "running"):
        return None
    failure_class = getattr(job, "failure_class", None)
    cause = _FAILURE_CLASS_PLAIN_WORDS.get(
        failure_class or "",
        "The run did not finish.",
    )
    wallet_ctx = (getattr(job, "inputs", None) or {}).get("_wallet") or {}
    has_hold = isinstance(wallet_ctx, dict) and bool(wallet_ctx.get("hold_tx_id"))
    gpu_seconds = getattr(job, "gpu_seconds_used", None)
    refunded = has_hold and (
        not gpu_seconds or failure_class in _REFUNDED_FAILURE_CLASSES
    )
    return {"cause": cause, "refunded": refunded}


_GENERIC_FIX = ("Try again with the same settings. If it fails a second time, "
                "contact us with the job ID and we will look at it.")

# A numerical blow-up inside the model (an SVD or eigendecomposition that
# will not converge, a NaN in the loss). The run already reached the GPU, so
# it is not an input-format problem the user can see on the form.
#
# _NUMERICAL_FIX_SEEDED is used when the job stamped a starting seed.
# tools/esmfold2_design/__init__.py:198 and tools/opendde/__init__.py:458 are
# the only two adapters that stamp inputs["seed"], and esmfold2_design passes
# it straight through to the payload (__init__.py:246). It names the seed as
# the thing to vary instead of telling the user to resubmit the identical
# form, which is what _GENERIC_FIX does. It does NOT claim that an identical
# resubmit must fail again: for esmfold2-design it demonstrably need not --
# two byte-identical payloads returned 0 of 6 shared sequences
# (docs/VALIDATION-LOG.md:243). That row names live inference-time dropout
# upstream as the likely mechanism but labels it an unverified hypothesis;
# the 0-of-6 measurement itself is what this relies on, and it is enough to
# say the run is not reproducible even at a fixed seed.
# The cause says WHERE it failed, not that the input is blameless: the fix
# below may ask for a different input, and a panel that exonerates the
# input in one sentence and asks to change it in the next reads as a
# contradiction (found by a code review of this change).
_NUMERICAL_CAUSE = ("The model hit a numerical error part-way through this "
                    "run and stopped. It failed inside the run, after your "
                    "inputs had been read and accepted.")
# Deliberately claims nothing about what the seed does downstream: this
# tool is not reproducible even at a fixed seed (docs/VALIDATION-LOG.md:243,
# two byte-identical payloads shared 0 of 6 sequences), and whether a
# different seed avoids this particular failure is unverified.
_NUMERICAL_FIX_SEEDED = (
    "Change the starting seed and run again. A repeat is not guaranteed to "
    "take the same path, so a fresh run may get past this. If a second "
    "attempt stops the same way, try a different target, or contact us with "
    "the job ID.")
_NUMERICAL_FIX = (
    "Run it again. If it stops the same way a second time, something in the "
    "input may be triggering it: try a cleaned structure or a smaller "
    "target, or contact us with the job ID.")

# (kind, pattern, cause, fix), first match wins. Each pattern is matched
# case-insensitively against the job's stored error text (bucket, check,
# category, detail, message joined). The strings come from the emitters:
# ``_fail(bucket, check, detail)`` in tools/*/run_pipeline.py,
# ``_stringify_error`` in gpu/modal_client.py, the webhook path in
# webhooks/modal.py, and the tool_submit failures in blueprints/tools.py.
# "our_side" is listed first because an input download failing
# (``input:download``) is our storage, not the user's file. It also owns
# the whole ``parser`` bucket and both ``internal`` checks.
#
# Of the ``internal`` bucket -- proteina's own crash reporting -- only
# ``unhandled_exception`` is listed. Its detail text says "This is a bug in
# run_pipeline.py, not a bad request" (tools/proteina/run_pipeline.py's
# catch-all ``_write_result``), so the cause sentence is accurate for it.
# Its sibling ``did_not_complete`` is deliberately NOT listed: that emitter's
# own comment names an OOM-kill or a full /tmp among its causes and refuses
# to assert which, and an OOM-kill follows from how large a target was
# submitted -- so claiming the input was not the cause, and offering an
# identical retry, would be wrong there. It keeps the "generic" cause, which
# claims nothing about the input.
# ``TestSilentStubIsOurSide::test_did_not_complete_makes_no_claim_about_input``
# pins the split.
#
# This alternative is NOT ``^``-anchored, unlike ``parser`` below: the poll
# path drops the ``check`` key and leaves the pair only inside the flattened
# detail (blueprints/jobs.py:944), so an anchored form matched the webhook
# shape alone. The check name is specific enough that no prose can collide
# with it, which is not true of the bare word "parser".
#
# ``parser`` is matched as a whole bucket rather than check by check,
# because every site in it reads output the TOOL produced -- the scores
# JSON, the predicted PDB, the pLDDT array, the sampled FASTA, on disk for
# af2/colabfold/mpnn and in memory for esmfold, whose ``reject_stub`` takes
# a parsed dict (tools/esmfold/run_pipeline.py::reject_stub) -- so what
# each check reports is a fault in our own output rather than a rejected
# input. That is about what the check inspects, not about what can
# influence it: mpnn's near-clone and score-spread guards do depend on how
# many positions the user left free (tools/mpnn/run_pipeline.py:1018-1072).
# An AST walk of tools/*/run_pipeline.py finds
# the sites only in tools/af2, tools/colabfold, tools/esmfold and
# tools/mpnn run_pipeline.py.
#
# The ``parser`` alternative -- and only that one -- is anchored with
# ``^`` rather than ``\b`` because the bucket is the first field
# ``_error_text`` joins, while the word "parser" also occurs in the middle
# of an unrelated detail: mpnn's ``verify:fixed_positions`` text reads
# "residue counts disagree with MPNN's parser for ..." (the ``_fail`` call
# at tools/mpnn/run_pipeline.py:869-872). An unanchored
# prefix would reclassify that failure on a word in its prose;
# ``TestSilentStubIsOurSide::test_the_word_parser_in_a_detail_is_not_a_bucket``
# pins that it does not.
#
# The ``stub`` sites sit inside a function named ``reject_stub`` and reject
# the TOOL's OWN output: a pLDDT
# array that is empty, uniform, outside [0, 100], or carrying any NaN or
# infinity at all -- the guards count entries and do not require the whole
# array to be bad (``any(isnan or isinf)`` in tools/colabfold and
# tools/esmfold run_pipeline.py, a nonzero ``nan_count`` in tools/af2) --
# a pTM/ipTM head that returned exactly zero, an output PDB that will not
# decode or carries no ATOM records, and for mpnn (which has no pLDDT)
# returned sequences that are identical, near-clones, or clustered too
# tightly on score and recovery. colabfold's ``reject_stub`` docstring
# names the NaN case as weights never loaded or a wrong dtype, which is
# ours to fix, not the user's.
#
# Without these alternatives, the details that happen to carry the word NaN
# (or, for an ``internal`` crash, a torch _LinAlgError message) reach the
# "numerical" rule at the end of this table, whose fix text asks the user to
# change an input; their siblings fall through to "generic". Both answers are
# wrong for a fault of ours, and the first is wrong twice over on a tool that
# takes no structure at all (af2, colabfold and esmfold carry
# ``requires_pdb=False``). Listing the buckets here puts all of them on one
# cause, which is the accurate one.
#
# Every UNANCHORED rule below spells the bucket/check separator as a plain
# ``:``, and that is safe on both live write paths. The webhook stores the
# raw ``{bucket, check, detail}`` dict (webhooks/modal.py:154) and
# ``_error_text`` rejoins that pair with a colon before any rule sees it
# (the ``pair`` join in ``_error_text``); the poll path stores no ``check``
# key at all, but its ``detail`` already opens with the flattened
# "bucket:check" (gpu/modal_client.py::_stringify_error ->
# blueprints/jobs.py:945), which an unanchored rule finds just as well.
# ``tests/test_failed_run_page.py::TestSilentStubIsOurSide::test_both_shapes_agree``
# pins that the two shapes classify the same for ``parser``, ``internal``,
# all three ``input`` checks and four of the ``preflight`` ones -- a sample,
# not the whole row: it carries no ``storage`` or ``modal-submit`` case, and
# eight ``preflight`` checks are unsampled.
#
# The ``^parser`` alternative is the one exception and keeps its ``[: ]``
# class, because it is anchored and so can only read the START of the
# flattened string. On the poll shape that start is the bare bucket
# followed by ``_error_text``'s join space -- the colon turns up later,
# inside the detail, out of the anchor's reach. ``[: ]`` is what accepts
# both; ``test_sibling_buckets_are_our_side_too`` fails on every ``parser``
# case without it.
#
# ``preflight`` is matched check by check, NOT as a whole bucket, because
# the bucket is mixed: ``preflight:fixed_positions`` rejects the chain and
# the 1-indexed positions the USER asked to freeze
# (tools/mpnn/run_pipeline.py:277-305), so it has to keep falling through
# to a rule that talks about their input. ``jax-gpu`` (tools/af2 and
# tools/colabfold run_pipeline.py, "JAX/cuDNN cannot init on this pod")
# and ``module`` (tools/mpnn/run_pipeline.py:506, protein_mpnn_utils.py
# missing from the image) are listed because both are faults in the image
# or the pod. ``jax-gpu`` is why this row changed: its timeout detail
# reads "JAX GPU preflight timed out after ...", which the "timeout" rule
# below answered with "crop the target to the domain you want to bind" --
# advice that is wrong twice over on af2 and colabfold, which carry
# ``requires_pdb=False`` and take no structure to crop.
#
# Deliberately still off this row: ``preflight:rf3``
# (tools/proteina/run_pipeline.py:4045) is ours -- an operator kill-switch,
# PROTEINA_RF3=off -- but ``_GENERIC_FIX`` ("try again with the same
# settings") would be false for it, because a resubmit cannot succeed
# while the switch is off. It keeps the "generic" cause until it gets
# advice of its own.
_FAILURE_RULES: tuple[tuple[str, "re.Pattern[str]", str, str], ...] = (
    ("our_side", re.compile(
        r"^parser[: ]|"
        r"\binternal:unhandled_exception\b|"
        r"\binput:(download|url|smoke_fixture)\b|\bpreflight:(env|weights|tmp|torch|cuda|"
        r"binary|transformers|payload|config|upload_urls_endpoint|jax-gpu|module)\b|"
        r"\bmodal-submit\b|\bstorage\b|failed to get upload urls|"
        r"upload failed for|failed to download input|download failed",
        re.I),
     "This run failed on our side, not because of your input.",
     _GENERIC_FIX),
    # Ahead of "timeout": its detail is ColabFold's own log line, which can end
    # "Read timed out." (tools/af2/run_pipeline.py::_msa_server_failure), and
    # the timeout rule would tell the user to crop the target. Pinned by
    # tests/test_msa_server_outage.py::TestAdviceAndBilling.
    ("msa_server", re.compile(r"\btool-invocation:msa_server\b", re.I),
     "The public sequence-search service we use did not respond, so the run "
     "stopped before folding. Your input was fine.",
     "Nothing in your input needs to change. Wait a few hours before you "
     "run it again: a run sent while the service is still down stops the "
     "same way. If it still fails after that, contact us with the job ID."),
    ("timeout", re.compile(r"timeout|timed out|time limit", re.I),
     "The run hit its time limit before it finished.",
     "Ask for fewer designs, or crop the target to the domain you want to "
     "bind, then try again."),
    ("hotspot", re.compile(r"hotspot|epitope residue", re.I),
     "One or more of the hotspot residues could not be found on the target.",
     "Use the residue numbers exactly as they appear in your file, on the "
     "chain you picked. If the file has several chains, name the chain "
     "for each hotspot (for example A45)."),
    # mpnn's fixed_positions refusal (tools/mpnn/run_pipeline.py:301-306);
    # mpnn designs a sequence rather than a binder, so its fix says so.
    ("chain", re.compile(r"chain \S+ is not in the input pdb", re.I),
     "The chain you picked is not in the uploaded structure, or has no "
     "residues in it.",
     "Check which chains your file contains and pick the one you want to "
     "design amino acid sequence for."),
    # mpnn's other two fixed_positions refusals
    # (tools/mpnn/run_pipeline.py:294-299 and 310-322); the labels are the
    # form's (templates/tools/mpnn_form.html:56 and :96).
    ("fixed_positions", re.compile(
        r"chain \S+ appears more than once in fixed_positions", re.I),
     "The same chain is listed more than once in your fixed positions.",
     "List each chain once in Fixed positions, with all of its positions "
     "together."),
    ("fixed_positions", re.compile(
        r"chain \S+ is not among the designed chains", re.I),
     "You fixed positions on a chain that is not in Chains to design.",
     "Fix positions only on chains you are designing, or add that chain to "
     "Chains to design."),
    ("chain", re.compile(
        r"antigen_chain|chain \S+ (produced 0 residues|"
        r"is not present)", re.I),
     "The chain you picked is not in the uploaded structure, or has no "
     "residues in it.",
     "Check which chains your file contains and pick the one you want to "
     "bind."),
    ("size", re.compile(r"antigen_size|over the \d+ aa limit", re.I),
     "The target is larger than this tool accepts.",
     "Crop the target to the domain you want to bind, then try again."),
    ("structure", re.compile(
        r"non-positive determinant|degenerate frame|pdb sanitize failed|"
        r"cif_prep|cif conversion failed", re.I),
     "The tool could not read the geometry of your structure.",
     "Structures with alternate conformations, chain breaks or missing "
     "backbone atoms often cause this. Try a cleaned file with one "
     "conformation per residue, or the AlphaFold model of the target."),
    ("sequence", re.compile(
        r"\binput:(fasta|fasta_empty|fasta_parse|binders|antibody)\b|"
        r"no antibody chains", re.I),
     "The sequence input could not be read.",
     "Check that the sequences are in FASTA format, one record per "
     "sequence, each with its own name, then try again."),
    # Last in the table: these words can also appear inside a message an
    # earlier, more specific rule owns (a degenerate frame is reported as a
    # non-positive determinant, which the "structure" rule reads as a bad
    # input file and answers with input advice).
    ("numerical", re.compile(
        r"linalg|\bsvd\b|ill-conditioned|failed to converge|"
        r"\bcholesky\b|\beigh\b|repeated singular values|"
        r"\bnan\b|\binf\b", re.I),
     _NUMERICAL_CAUSE,
     _NUMERICAL_FIX),
)


def _error_text(job) -> str:  # noqa: ANN001
    """Flatten a stored job error into the one string ``_FAILURE_RULES`` reads.

    The bucket/check pair is rejoined with a colon so that both live write
    paths hand the table the SAME spelling. The webhook stores the raw
    ``{bucket, check, detail}`` dict (webhooks/modal.py:154); the poll path
    has already flattened the pair into ``detail`` and drops the ``check``
    key entirely (gpu/modal_client.py::_stringify_error ->
    blueprints/jobs.py:945). Before this normalisation the webhook shape
    read "input download ..." with a space, so a rule spelling the
    separator as a literal colon could not match it.

    This function is the single point both shapes converge on, and
    ``failure_advice`` below is its only caller, so normalising here is
    what lets every rule in the table spell the separator ``:`` and stay
    correct on either path -- including buckets added later, which is not
    true of a per-bucket character class.
    ``tests/test_failed_run_page.py::TestSilentStubIsOurSide::test_both_shapes_agree``
    pins that the two shapes classify identically.

    A dict carrying no ``check`` keeps its bare bucket and grows no stray
    colon. No in-repo site that builds the error dict as a literal sets a
    ``check`` -- every one of them is ``{"bucket", "detail"}``; to
    re-check, ``git grep -n '"bucket":'`` over blueprints/ and shared/.
    The reuse-preflight failure in ``blueprints/tools.py`` (bucket
    ``preflight``, detail ``reuse_err``) is one, and is a fault in the
    user's re-used file that must NOT reach the ``our_side`` rule.
    ``complete_job`` below hands ``mark_failed`` whatever ``error`` dict
    its own caller passed, so a ``check`` CAN arrive by that route; that
    is the shape this join is for.
    """
    err = getattr(job, "error", None)
    if not isinstance(err, dict):
        return str(err or "")
    pair = ":".join(
        p for p in (str(err.get("bucket") or ""), str(err.get("check") or ""))
        if p
    )
    return " ".join(
        [pair] + [str(err.get(k) or "")
                  for k in ("category", "detail", "message")]
    )


def _has_pinned_seed(job) -> bool:  # noqa: ANN001
    """True iff this job was submitted through a form with a seed field.

    Only ``esmfold2-design`` and ``opendde`` offer the field, and both
    stamp it as an int under ``inputs["seed"]``
    (tools/esmfold2_design/__init__.py:198, tools/opendde/__init__.py:458).
    A blank field is stored as ``0`` rather than left out
    (tools/esmfold2_design/__init__.py::_parse_seed), so this is True for
    every run of those two tools, whether or not the user typed a number --
    which is what the seeded advice wants, since the field is on the form
    either way. A string is accepted too so a hand-written or legacy row
    still reads.
    """
    seed = (getattr(job, "inputs", None) or {}).get("seed")
    if isinstance(seed, bool):
        return False
    if isinstance(seed, int):
        return True
    return isinstance(seed, str) and seed.strip().lstrip("-").isdigit()


def failure_advice(job) -> Optional[dict]:  # noqa: ANN001
    """What went wrong and what to change, for the failed-job panel.

    Returns ``{"kind", "cause", "fix", "retry_unchanged"}`` for a failed or
    timed-out job, else None. ``kind`` is "generic" when no rule in
    ``_FAILURE_RULES`` matches; the cause is then the failure-class sentence
    from ``failure_notice``.

    ``retry_unchanged`` is True only when ``fix`` is one of the two texts
    that actually ask for an identical resubmit (``_GENERIC_FIX``,
    ``_NUMERICAL_FIX``). templates/job_detail.html labels the clone button
    from it, so a run whose advice is "change something" is not offered a
    button reading "Try again with these settings".
    """
    status = getattr(job, "status", None)
    if status not in ("failed", "timeout"):
        return None
    text = _error_text(job)
    if status == "timeout":
        text += " timeout"
    if getattr(job, "failure_class", None) == "infra_crash":
        text += " storage"
    for kind, pattern, cause, fix in _FAILURE_RULES:
        if pattern.search(text):
            break
    else:
        notice = failure_notice(job) or {}
        kind = "generic"
        cause = notice.get("cause", "The run did not finish.")
        fix = _GENERIC_FIX
    if kind == "numerical" and _has_pinned_seed(job):
        fix = _NUMERICAL_FIX_SEEDED
    return {"kind": kind, "cause": cause, "fix": fix,
            "retry_unchanged": fix in (_GENERIC_FIX, _NUMERICAL_FIX)}


def utc_stamp(value) -> str:  # noqa: ANN001
    """A stored timestamp as "23 Sep 2026, 17:13 UTC", or a dash.

    The jobs table and the result header printed ``created_at[:19]``, a
    bare ISO string with no zone, so "2026-09-23T17:13:38" left the
    reader to guess whether it was their own clock. Stored timestamps are
    UTC; naive ones are read as UTC, which is what ``_parse_ts`` in
    blueprints/jobs.py does with the same values.
    """
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str) and value:
        try:
            ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return "—"
    else:
        return "—"
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc)
    return ts.strftime("%d %b %Y, %H:%M UTC")


def generate_job_token() -> str:
    """Return a 64-char hex token used to authenticate the Modal callback."""
    return secrets.token_hex(32)


def create_job(
    *,
    user_id: str,
    tool: str,
    preset: str,
    inputs: dict,
    target_pdb_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    campaign_label: Optional[str] = None,
    campaign_id: Optional[str] = None,
    chunk_index: Optional[int] = None,
    attempt: Optional[int] = None,
    target_id: Optional[str] = None,
) -> Optional[ToolJob]:
    """Insert a new tool_jobs row in pending status. Returns None on failure.

    ``target_pdb_id`` and ``workspace_id`` are optional Workspace-binding
    hints. When set, they are stashed in ``inputs._workspace`` so the
    completion path (``complete_job`` -> ``_charge_workspace_for_completed_job``)
    can deduct the actual Modal cost from the right Workspace cap. Stored
    inside the jsonb column rather than as dedicated columns to avoid a
    schema migration — same pattern as ``inputs._progress`` from heartbeats.

    ``campaign_label`` is the C4 free-form user-typed string that groups
    related submissions on /jobs (e.g. "HER2-binder-v3"). NULL when the
    user left the field blank. Empty/whitespace strings are normalized to
    NULL so the index stays tight.

    ``campaign_id`` / ``chunk_index`` / ``attempt`` are the compute-campaign
    linkage (migration 0034), set only by the campaign driver. Unlike the
    cosmetic ``campaign_label``, ``campaign_id`` is load-bearing (it wires
    the sub-job to its coordinator + admission accounting), so it is NOT
    dropped-and-retried on a schema gap: a campaign simply cannot run until
    0034 is applied, and failing the insert is the correct, loud behaviour.
    """
    client = get_service_client()
    if client is None:
        logger.error("Cannot create job: Supabase service client unavailable.")
        return None
    if target_pdb_id or workspace_id:
        # Copy so we don't mutate the caller's dict.
        inputs = dict(inputs)
        ws_ctx = dict(inputs.get("_workspace") or {})
        if target_pdb_id:
            ws_ctx["target_pdb_id"] = target_pdb_id
        if workspace_id:
            ws_ctx["workspace_id"] = workspace_id
        inputs["_workspace"] = ws_ctx
    # Normalize campaign_label: trim whitespace, cap length, drop empties.
    label: Optional[str] = None
    if isinstance(campaign_label, str):
        stripped = campaign_label.strip()
        if stripped:
            # 80 char cap mirrors the form-field maxlength so server +
            # client agree on the truncation rule.
            label = stripped[:80]
    row = {
        "user_id": user_id,
        "tool": tool,
        "preset": preset,
        "status": "pending",
        "inputs": inputs,
        # Dead column kept at 0 to satisfy NOT NULL on `tool_jobs.credits_cost`
        # (migration 0005). The Preset.credits_cost field was retired with the
        # wallet pivot; pricing lives in shared/wallet_estimates.py now.
        "credits_cost": 0,
        "job_token": generate_job_token(),
    }
    # Only include campaign_label when the user actually set one. The
    # column ships in migration 0022; older databases that have not yet
    # had that migration applied 400 on any row that includes the key.
    # When ``label`` is None the column default (NULL) applies once 0022
    # lands, so skipping the key is semantically identical.
    if label is not None:
        row["campaign_label"] = label
    # Campaign sub-job linkage (migration 0034). Included only for
    # driver-created sub-jobs; single jobs never set these, so their
    # inserts are unaffected until the migration lands. campaign_id is
    # load-bearing and deliberately NOT part of the schema-gap retry below.
    if campaign_id is not None:
        row["campaign_id"] = campaign_id
        if chunk_index is not None:
            row["chunk_index"] = chunk_index
        if attempt is not None:
            row["attempt"] = attempt
    # design_targets linkage (migration 0039). Like campaign_id and unlike
    # campaign_label, this is load-bearing rather than cosmetic: the target's
    # combined table reads tool_jobs by target_id, so a silently dropped
    # target_id would show the user a merged ranking that is missing designs
    # they paid for. It is therefore NOT part of the schema-gap retry below.
    # Unreachable pre-0039 anyway: the same migration creates design_targets,
    # so no target can exist to be referenced.
    if target_id is not None:
        row["target_id"] = target_id
    try:
        response = client.table(_TABLE).insert(row).execute()
        rows = list(getattr(response, "data", None) or [])
        if not rows:
            return None
        return ToolJob.from_row(rows[0])
    except Exception as exc:
        # 0022 schema gap: if the row carries campaign_label but the column
        # is missing in prod, retry without it so labeled submissions still
        # land (just under the "Uncategorized" group on /jobs) until the
        # migration runs. PGRST204 / 42703 are the matching error codes.
        msg = repr(exc)
        # ``"campaign_label" in row``, not ``"label" in row``: this tests dict
        # KEYS, and the key is campaign_label — so the original condition was
        # always False and this retry had never once fired. Pre-existing on
        # main and dormant in practice (0022 is applied, so no error mentions
        # the column), but the comment above advertised a safety net that did
        # not exist. Found by tests/test_target_id_persistence.py.
        if "campaign_label" in msg and "campaign_label" in row:
            logger.warning(
                "tool_jobs.campaign_label missing in prod schema — "
                "retrying insert without it (migration 0022 pending)."
            )
            row.pop("campaign_label", None)
            try:
                response = client.table(_TABLE).insert(row).execute()
                rows = list(getattr(response, "data", None) or [])
                if rows:
                    return ToolJob.from_row(rows[0])
            except Exception:
                logger.error(
                    "Failed to insert tool_jobs row on retry.", exc_info=True,
                )
                return None
        logger.error("Failed to insert tool_jobs row.", exc_info=True)
        return None


def get_job(job_id: str, *, user_id: Optional[str] = None) -> Optional[ToolJob]:
    """Fetch a job by id. Pass ``user_id`` to enforce owner scope."""
    client = get_service_client()
    if client is None:
        return None
    try:
        query = client.table(_TABLE).select("*").eq("id", job_id)
        if user_id is not None:
            query = query.eq("user_id", user_id)
        response = query.single().execute()
    except Exception:
        # single() raises when zero rows — treat as "not found"
        return None
    data = getattr(response, "data", None)
    if not data:
        return None
    return ToolJob.from_row(data)


# Outcomes of :func:`read_job`. Three, because ``get_job``'s ``None`` is two
# unrelated facts wearing one hat, and callers that must act on the difference
# have no way to recover it.
JOB_READ_OK = "ok"
# The read SUCCEEDED and matched no row: the job does not exist, or it exists
# and is not this caller's. One value, because they are one fact to a caller —
# a permanent verdict — and because telling them apart would require reading a
# row the owner scope exists to withhold.
JOB_READ_ABSENT = "absent"
# We did not manage to look. No service client, or the query raised. Says
# NOTHING about whether the job exists.
JOB_READ_UNAVAILABLE = "unavailable"

# Every value ``JobRead.outcome`` may hold, so a typo reaches a raise at
# construction rather than a branch that silently never fires.
JOB_READ_OUTCOMES = (JOB_READ_OK, JOB_READ_ABSENT, JOB_READ_UNAVAILABLE)


@dataclass(frozen=True, eq=False)
class JobRead:
    """A job lookup, plus WHY it came back the way it did.

    The oldest of the three read wrappers -- ``shared.targets.TargetRead`` and
    ``shared.compute_campaigns.CampaignRead`` were both built to this shape --
    and the guards below were added to all three at once, because a
    three-outcome value that any one of them can be collapsed on is the same
    defect three times.

    NO TRUTHINESS OF ANY KIND, and that is enforced rather than asserted. This
    docstring used to claim "no ``__bool__``", which was true and was not the
    property it needed: the default ``__bool__`` made every instance
    unconditionally truthy, so ``if read:`` ran on an UNAVAILABLE read exactly
    as it ran on an OK one. ``__bool__`` now raises. Branch on ``.outcome`` or
    on ``.unavailable``.

    AND NO EQUALITY WITH AN OUTCOME STRING, for the reason
    ``tools/proteina/_canary_scoring.py::Verdict`` already paid for and wrote
    down: ``frozen=True`` GENERATES an ``__eq__``, so ``read == JOB_READ_OK``
    returned False SILENTLY on a read that had succeeded -- a hole exactly the
    size of the one ``__bool__`` closes, and one that reads as a clean negative
    rather than as a mistake. ``eq=False`` above turns the generated one off;
    the one below raises on a string and still compares two reads as values.

    WHAT NEITHER GUARD CAN CATCH, on two axes rather than one.
    (1) ``JOB_READ_OK``, ``TARGET_READ_OK`` and ``CAMPAIGN_READ_OK`` are all the
    string ``"ok"``, so ``JobRead(j, CAMPAIGN_READ_OK)`` is indistinguishable
    from the right constant at every check available here. The ``__eq__`` guard
    does catch the cross-family COMPARISON, which is the half that can be
    caught.
    (2) ``__hash__`` below hashes ``(payload id, outcome)`` and NOT the class,
    so ``hash(JobRead(None, JOB_READ_ABSENT))`` equals
    ``hash(TargetRead(None, TARGET_READ_ABSENT))`` and the CampaignRead one too.
    That is left as it is deliberately: equal hashes are not an equality claim,
    ``__eq__`` returns ``NotImplemented`` for a foreign class and Python then
    falls back to identity, so a set holding two families keeps both members and
    a dict keyed by one never returns the other. Adding the class would buy a
    slightly better bucket spread and nothing else.
    ``tests/test_jobs.py::test_reads_of_different_families_collide_in_hash_only``
    pins both halves of that.
    """

    job: Optional[ToolJob]
    outcome: str

    def __post_init__(self) -> None:
        # OK CARRIES A JOB AND NOTHING ELSE DOES, checkable rather than
        # conventional. :func:`read_job` cannot violate it; the test fakes that
        # stand in for it across the lab-handoff suites can, and this is what
        # tells them so.
        if self.outcome not in JOB_READ_OUTCOMES:
            raise ValueError(f"unknown job read outcome {self.outcome!r}")
        if self.outcome == JOB_READ_OK and self.job is None:
            raise ValueError("JobRead is OK but carries no job")
        if self.outcome != JOB_READ_OK and self.job is not None:
            raise ValueError(
                f"JobRead is {self.outcome} and must carry no job"
            )

    def __bool__(self) -> bool:
        raise TypeError(
            "JobRead has three outcomes and is not a boolean -- compare "
            ".outcome against JOB_READ_OK / _ABSENT / _UNAVAILABLE, or read "
            ".unavailable"
        )

    def __eq__(self, other: Any) -> Any:
        if isinstance(other, str):
            raise TypeError(
                "JobRead is not its outcome string -- write "
                "`read.outcome == JOB_READ_OK`, not `read == ...`"
            )
        if not isinstance(other, JobRead):
            return NotImplemented
        return (self.job, self.outcome) == (other.job, other.outcome)

    def __hash__(self) -> int:
        # THIS IS A NEW CAPABILITY, NOT A PRESERVED ONE, and the comment that
        # said otherwise was wrong about what it replaced. Before ``eq=False``,
        # the generated ``__hash__`` hashed EVERY field, so
        # ``hash(JobRead(None, JOB_READ_ABSENT))`` worked and
        # ``hash(JobRead(job, JOB_READ_OK))`` RAISED -- ``ToolJob`` is frozen
        # and therefore HAS a generated ``__hash__``, but three of its fields
        # are dicts, so calling it raises TypeError. The class was
        # inconsistently hashable; hashing the job's ID instead makes it always
        # hashable, and equal reads necessarily agree on that id and on the
        # outcome.
        #
        # KEPT RATHER THAN SET TO None, and the reason is small: nothing in
        # production puts a read in a set or uses one as a dict key, so the
        # choice is between a value type that is usable in one and a frozen
        # dataclass that raises where its siblings do not. Uniformity across the
        # three read classes is worth more than a restriction nothing asks for.
        return hash((getattr(self.job, "id", None), self.outcome))

    @property
    def unavailable(self) -> bool:
        """True iff the lookup did not complete. NOT "the job is missing"."""
        return self.outcome == JOB_READ_UNAVAILABLE


def read_job(job_id: str, *, user_id: Optional[str] = None) -> JobRead:
    """Fetch a job and report which of the three outcomes occurred.

    Same query and same owner-scope semantics as :func:`get_job`; the whole
    difference is that a failure to read is distinguishable from a row that is
    not there. Use this wherever the two lead to different behaviour — a paid
    intake refusing versus a permanent rejection, a retry versus a verdict.
    ``get_job`` remains the right call everywhere the only question is "do I
    have the job", which is most of this app.

    WHY THIS DOES NOT USE ``.single()``, AND WHY THAT IS THE ENTIRE POINT.
    ``.single()`` RAISES on zero rows, so under it "no such job" and "PostgREST
    timed out" arrive as the same exception and the distinction this function
    exists to make is gone before the ``except`` runs. Reading with
    ``.limit(1)`` makes a completed-but-empty read observable as an empty list,
    so the boundary between "we asked and the answer was no" and "we never got
    an answer" is drawn by whether the call returned at all — not by inspecting
    an error code, which would have to track every transport and PostgREST
    version this deploys against.

    ``get_job`` is deliberately NOT reimplemented on top of this. It is called
    from most blueprints and from the terminal/settle path, its ``.single()``
    chain is what several test fakes model, and a shared implementation would
    buy nothing but the risk of changing all of that at once.
    """
    client = get_service_client()
    if client is None:
        return JobRead(None, JOB_READ_UNAVAILABLE)
    try:
        query = client.table(_TABLE).select("*").eq("id", job_id)
        if user_id is not None:
            query = query.eq("user_id", user_id)
        response = query.limit(1).execute()
    except Exception:
        logger.warning("read_job: lookup failed for %s", job_id, exc_info=True)
        return JobRead(None, JOB_READ_UNAVAILABLE)
    rows = list(getattr(response, "data", None) or [])
    if not rows:
        return JobRead(None, JOB_READ_ABSENT)
    return JobRead(ToolJob.from_row(rows[0]), JOB_READ_OK)


def set_modal_call(job_id: str, function_call_id: str) -> bool:
    """Attach the Modal FunctionCall id to the job and move to pending->pending."""
    return _update(job_id, {"modal_function_call_id": function_call_id})


# Default set of statuses from which a terminal transition is legal. Used
# as the compare-and-swap guard on every ``mark_*`` terminal helper so
# concurrent writers (user cancel vs. Modal webhook vs. inline poll)
# cannot clobber each other's terminal state or double-refund.
_NON_TERMINAL: tuple[str, ...] = ("pending", "running")


def mark_running(
    job_id: str, *, allowed_current: tuple[str, ...] = ("pending",),
) -> bool:
    """Move the row to running with ``started_at`` now, from ``allowed_current``.

    The default is a no-op once the row is past pending.
    """
    return _cas_update(
        job_id,
        {
            "status": "running",
            "started_at": _now_iso(),
        },
        allowed_current=allowed_current,
    )


def mark_succeeded(
    job_id: str,
    *,
    result: dict,
    gpu_seconds_used: Optional[int] = None,
    allowed_current: tuple[str, ...] = _NON_TERMINAL,
) -> bool:
    """CAS-style success transition. Returns True iff the row actually moved.

    Sets ``failure_class`` from :func:`classify_terminal_state` so the
    wallet settle path can route by typed classification rather than
    re-deriving it from the error bucket on every read.
    """
    return _cas_update(
        job_id,
        {
            "status": "succeeded",
            "result": result,
            "gpu_seconds_used": gpu_seconds_used,
            "failure_class": classify_terminal_state(
                status="succeeded", result=result,
            ),
            "completed_at": _now_iso(),
        },
        allowed_current=allowed_current,
    )


def mark_failed(
    job_id: str,
    *,
    error: dict,
    gpu_seconds_used: Optional[int] = None,
    allowed_current: tuple[str, ...] = _NON_TERMINAL,
) -> bool:
    """CAS-style failed transition. Returns True iff the row actually moved.

    Sets ``failure_class`` based on the error bucket. Unknown buckets
    classify as ``unclassified`` which routes to a full refund (the
    deliberate judgment-case fallback from the tier-collapse spec).
    """
    return _cas_update(
        job_id,
        {
            "status": "failed",
            "error": error,
            "gpu_seconds_used": gpu_seconds_used,
            "failure_class": classify_terminal_state(
                status="failed", error=error,
            ),
            "completed_at": _now_iso(),
        },
        allowed_current=allowed_current,
    )


def mark_timeout(
    job_id: str,
    *,
    allowed_current: tuple[str, ...] = _NON_TERMINAL,
) -> bool:
    """CAS-style timeout transition. Returns True iff the row actually moved.

    Writes no ``result``, so ``classify_terminal_state`` sees no delivered
    candidates and this write always lands the refunded class
    ``no_progress_timeout`` (infra-side stall). The designs the run had
    already streamed are attached afterwards by ``_keep_streamed_designs``,
    which re-classifies off the result it wrote and upgrades the class to
    the billed ``timeout_with_delivery`` in a second CAS when there were
    any (tests/test_timeout_keeps_designs.py::
    test_a_timeout_that_kept_designs_is_billed).
    """
    return _cas_update(
        job_id,
        {
            "status": "timeout",
            "failure_class": classify_terminal_state(status="timeout"),
            "completed_at": _now_iso(),
        },
        allowed_current=allowed_current,
    )


def timeout_stuck_job(job_id: str, *, probe_modal: bool = True) -> str:
    """Recover a stuck job if its work survived, else CAS-timeout it.

    Called by the stuck-job sweeper, and by the inline status poll when Modal
    reports a container timeout (blueprints/jobs.py::job_status) -- that caller
    passes ``probe_modal=False`` because it has already polled Modal this
    request. Before discarding a marooned job as a timeout, we check whether
    the work actually completed but its terminal webhook was lost (app restart
    mid-deploy, transient 5xx, Supabase HTTP/2 read-hang).
    ``recover_stuck_job_result`` inspects Modal (inline ``FunctionCall.get``)
    and tool-outputs Storage; when it finds a real result we finalize the job
    as ``succeeded`` through the SAME ``complete_job`` terminal/settle path the
    webhook uses, so billing settles against actual GPU consumed instead of
    full-refunding a run that really executed. Only when nothing is recoverable
    do we time the job out. That is a full refund unless the run had already
    streamed designs to the user AND Modal gave us no reason to think it
    crashed or is still alive, in which case the GPU it consumed is BILLED
    (Leo 2026-11-04; delivery is necessary but not sufficient — the gate
    below withholds the billed class on the ``"failed"``,
    ``"failed_unconfirmed"`` and ``"still_running"`` verdicts, and
    ``classify_terminal_state``'s timeout arm is what reads the delivery).

    Returns one of:

    * ``"recovered"`` — this caller finalized the job as succeeded.
    * ``"timed_out"`` — this caller timed the job out and settled the hold.
    * ``""`` — no-op: the row was already terminal, or a concurrent writer
      (a late webhook, a user cancel, an inline poll) won the CAS. That
      writer owns the wallet settle; we do not touch it.

    Idempotency/race safety rides entirely on the existing terminal-state
    CAS. Both ``complete_job`` and ``mark_timeout`` constrain their UPDATE
    to ``status IN ('pending','running')``, so a webhook that lands between
    our recovery check and our write can never be double-settled: exactly
    one of the racing writers moves the row, the other no-ops.
    """
    job = get_job(job_id)
    if job is None or job.status in TERMINAL_STATUSES:
        # Already terminal (or vanished) — a concurrent writer owns it.
        return ""

    # Recovery gate: finalize as succeeded when the work provably survived.
    from shared.job_recovery import recover_stuck_job_result  # noqa: PLC0415

    verdict: dict = {}
    try:
        recovered = recover_stuck_job_result(
            job, probe_modal=probe_modal, verdict_out=verdict,
        )
    except Exception:
        logger.warning(
            "timeout_stuck_job: recovery probe raised for job %s; "
            "falling back to timeout.",
            job_id, exc_info=True,
        )
        recovered = None

    if recovered is not None:
        # Prefer a runtime carried on the recovered result (Modal poll path);
        # otherwise settle against the row's heartbeat-persisted consumption
        # so we bill actual GPU rather than clobbering it with NULL.
        gpu_seconds_used: Optional[int] = None
        if job.gpu_seconds_used and job.gpu_seconds_used > 0:
            gpu_seconds_used = job.gpu_seconds_used
        fresh = complete_job(
            job_id,
            terminal_status="succeeded",
            result=recovered,
            gpu_seconds_used=gpu_seconds_used,
        )
        if fresh is not None and fresh.status == "succeeded":
            logger.info(
                "timeout_stuck_job: recovered job %s as succeeded "
                "(lost webhook); result finalized through complete_job.",
                job_id,
            )
            return "recovered"
        # complete_job did not land on succeeded — either a concurrent
        # writer won the CAS (fresh is terminal, they own the settle) or the
        # terminal write failed. Do NOT then time it out: if the row is
        # already terminal, mark_timeout would no-op anyway, and if the write
        # genuinely failed a later sweep will retry. Report the no-op.
        logger.warning(
            "timeout_stuck_job: recovery finalize for job %s did not reach "
            "succeeded (status=%s); leaving to the next sweep or the winner.",
            job_id, getattr(fresh, "status", None),
        )
        return ""

    # Not recoverable. Every verdict that reaches here KEEPS the designs the
    # run had already streamed; the verdicts differ only in whether the run
    # is BILLED for them, which is the ``reclassify`` argument.
    #
    # Keeping and billing are separable because they are two writes
    # (shared/jobs.py::_keep_streamed_designs: a ``result`` CAS, then a
    # ``failure_class`` CAS it skips entirely when ``reclassify=False``).
    # The designs are the run's own streamed output, already uploaded to
    # Storage and already listed on the row at ``inputs._partial_candidates``
    # (webhooks/modal.py::_hb_merge_inputs); showing them costs the customer
    # nothing, and withholding them deletes delivered work from the results
    # page, the CSV and the FASTA at once, because all three read ``result``
    # (tests/test_timeout_keeps_designs.py::
    # test_the_page_says_designs_were_kept,
    # ::test_exports_carry_the_kept_designs). A design whose structure is
    # not in Storage is dropped by the rebuild itself, so nothing is
    # invented here (shared/job_recovery.py::reconstruct).
    #
    # THREE verdicts withhold the bill, all for the same reason — the run
    # did not demonstrably finish, so WE do not get to charge for it:
    #
    #   * ``"failed"`` — a nonzero pipeline exit, the "Ground-truth veto" at
    #     shared/job_recovery.py::recover_stuck_job_result step 2.
    #   * ``"failed_unconfirmed"`` — a failed or errored poll Modal could not
    #     pin to an exit code (shared/job_recovery.py::_probe_modal). The
    #     webhook and the inline poll classify the same crash to a refunded
    #     class, so billing here would make the bill depend on which path
    #     noticed the crash; and status="error" also covers our own
    #     ModalCallTimeout on a wedged poll channel
    #     (gpu/modal_client.py::ModalClient.poll), a stall on our side.
    #   * ``"still_running"`` — Modal saying the call had not finished, so the
    #     sweeper is killing a live run on age alone
    #     (cron/sweep_stuck_jobs.py's ``running_cutoff``): our stall, so
    #     not the customer's to pay for.
    #
    # For all three the class ``mark_timeout`` already wrote is left alone,
    # which leaves its refund standing
    # (tests/test_sweep_stuck_recovery.py::
    # TestGenuinelyDeadJobStillTimesOut::
    # test_crashed_pipeline_with_partial_designs_is_not_billed,
    # ::test_an_unconfirmed_modal_failure_is_not_billed,
    # ::test_a_run_modal_still_calls_running_keeps_designs_but_is_not_billed).
    #
    # Any other verdict is a stall with no reported failure, which Leo
    # 2026-11-04 decided is billed for what it delivered. There the keep
    # reclassifies, and it must run BEFORE the settle: the settle routes on
    # the ``failure_class`` of the object handed to it (``job.failure_class``
    # at shared/jobs.py::_settle_wallet_hold_for_completed_job, the ``if
    # job.failure_class is not None`` branch), and a stall that kept nothing
    # settles exactly as it did before
    # (tests/test_timeout_keeps_designs.py::
    # test_a_timeout_that_kept_nothing_is_still_refunded).
    if not mark_timeout(job_id):
        return ""
    fresh = get_job(job_id)
    if fresh is not None:
        fresh = _keep_streamed_designs(
            fresh, status="timeout",
            reclassify=verdict.get("exit_verdict") not in (
                "failed", "failed_unconfirmed", "still_running",
            ),
        )
        _settle_wallet_hold_for_completed_job(fresh)
    return "timed_out"


WALLET_STOP_REASON = "wallet_empty"


def _parse_ts(value) -> Optional[datetime]:  # noqa: ANN001
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def meter_live_runs(*, modal_client=None, now: Optional[datetime] = None) -> dict:  # noqa: ANN001
    """Take what each live run owes so far, and stop a run the balance no
    longer covers.

    Live charging, option (ii) in docs/design/LIVE-CHARGING-2026-10-01.md.
    Called once per ``campaigns:tick`` (cron/tick_campaigns.py), oldest run
    first, campaign children included. A run is metered from
    ``started_at`` only once a heartbeat has written ``inputs._progress``;
    the first heartbeat stamps ``started_at``
    (webhooks/modal.py::_handle_heartbeat). Until then the run is not
    debited and not stopped, so queue and boot are never billed, whether or
    not a status poll has already moved the row to running
    (tests/test_live_charging.py::test_run_before_its_first_heartbeat_is_not_metered).
    ``shared.wallet.live_due_usd`` over the seconds since ``started_at`` is
    what the run owes; ``debit_live_run`` takes
    what it owes less what it has taken, as far as the balance goes. When
    that comes back short, the run is stopped: a run with a Modal call id is
    cancelled first, and when the cancel raises or returns ``ok: False`` the
    job is left running for the next tick. The run is then re-read and
    finished as a succeeded, partial run built by ``job_recovery.reconstruct``.
    """
    from shared.job_recovery import reconstruct, run_level_keys  # noqa: PLC0415
    from shared.wallet import debit_live_run, live_due_usd  # noqa: PLC0415
    from shared.wallet_estimates import gpu_class_for_job  # noqa: PLC0415

    summary: dict = {"debited": 0, "stopped": 0, "cancel_failed": 0, "errors": []}
    client = get_service_client()
    if client is None:
        summary["errors"].append("no service client")
        return summary
    try:
        rows = (
            client.table(_TABLE)
            .select("*")
            .in_("status", list(_NON_TERMINAL))
            .eq("inputs->_wallet->>live", "true")
            .order("created_at")
            .execute()
            .data
            or []
        )
    except Exception:
        logger.warning("live meter: candidate query failed", exc_info=True)
        summary["errors"].append("query failed")
        return summary

    now = now or datetime.now(timezone.utc)
    for row in rows:
        try:
            job = ToolJob.from_row(row)
            ws = (job.inputs or {}).get("_wallet") or {}
            if not isinstance(ws, dict):
                continue
            if ws.get("live") is not True or not ws.get("hold_tx_id"):
                continue
            if "_progress" not in (job.inputs or {}):
                continue
            started = _parse_ts(job.started_at)
            if started is None:
                continue
            elapsed = billed_gpu_seconds(job, (now - started).total_seconds())
            gpu_class = gpu_class_for_job(job.tool, ws.get("gpu_class"))
            params = _tool_params(job)
            debit = debit_live_run(
                ws["hold_tx_id"], job.user_id,
                live_due_usd(job.tool, elapsed, gpu_class, params),
                elapsed, gpu_class,
            )
            if debit is None:
                summary["errors"].append(f"{job.id}:debit failed")
                continue
            if debit["debited"] > 0:
                summary["debited"] += 1
            if debit["settled"] or debit["short"] <= 0:
                continue
            if job.modal_function_call_id:
                if modal_client is None:
                    from gpu.modal_client import ModalClient  # noqa: PLC0415

                    modal_client = ModalClient()
                try:
                    cancelled = modal_client.cancel(job.modal_function_call_id)
                except Exception:
                    logger.warning(
                        "live meter: Modal cancel raised for job %s", job.id,
                        exc_info=True,
                    )
                    cancelled = {"ok": False}
                if isinstance(cancelled, dict) and cancelled.get("ok") is False:
                    logger.warning(
                        "live meter: Modal cancel failed for job %s (%s); "
                        "left running.", job.id, cancelled.get("error"),
                    )
                    summary["cancel_failed"] += 1
                    continue
            job = get_job(job.id) or job
            try:
                candidates = reconstruct(job)
            except Exception:
                logger.warning(
                    "live meter: reconstruct raised for job %s", job.id,
                    exc_info=True,
                )
                candidates = []
            fresh = complete_job(
                job.id,
                terminal_status="succeeded",
                result={
                    "candidates": candidates,
                    "candidate_count": len(candidates),
                    "partial": True,
                    "stop_reason": WALLET_STOP_REASON,
                    **run_level_keys(job, candidates),
                },
                gpu_seconds_used=elapsed,
            )
            if fresh is not None and (fresh.result or {}).get("stop_reason") == WALLET_STOP_REASON:
                summary["stopped"] += 1
        except Exception as exc:
            logger.warning(
                "live meter: raised for job %s", row.get("id"), exc_info=True,
            )
            summary["errors"].append(f"{row.get('id')}:{exc}")
    return summary


def mark_cancelled(
    job_id: str,
    *,
    reason: str = "user_cancelled",
    allowed_current: tuple[str, ...] = _NON_TERMINAL,
) -> bool:
    """CAS-style cancel transition.

    Returns True iff this caller actually flipped the row to 'cancelled'.
    When False, another writer (Modal webhook, inline poll) already wrote
    a terminal status; the caller MUST NOT issue a refund.

    Cancellations classify as ``user_cancelled``, which bills for
    consumed GPU time (no refund of time already used).
    """
    return _cas_update(
        job_id,
        {
            "status": "cancelled",
            "error": {"bucket": "cancelled", "detail": reason},
            "failure_class": classify_terminal_state(status="cancelled"),
            "completed_at": _now_iso(),
        },
        allowed_current=allowed_current,
    )


def cancel_job(
    job_id: str,
    *,
    user_id: str,
    modal_client,  # noqa: ANN001 — avoid circular import of gpu.modal_client
    leave_running_if_cancel_fails: bool = True,
    now: Optional[datetime] = None,
) -> tuple[Optional["ToolJob"], Optional[str]]:
    """Cancel a pending/running job. Owner-scoped; bills consumed GPU.

    Flow:
      1. Owner-scope fetch; reject if missing or already terminal.
      2. Modal FunctionCall cancel. If it raises or returns ``ok: False``
         the row is left as it was and ``(None, "modal_cancel_failed")`` is
         returned. With ``leave_running_if_cancel_fails=False``
         (``shared.compute_campaigns.cancel_campaign``) the job is
         cancelled here anyway, as before live charging.
      3. Mark the job 'cancelled' with failure_class='user_cancelled'.
      4. Settle the wallet hold against the row's ``gpu_seconds_used``.
         ``mid_run_monitor_check`` writes it from each heartbeat and once
         more here, from the seconds since ``started_at`` at the cancel,
         when the first heartbeat has arrived. It does not write on
         every call: it returns early for a missing or non-running
         row and skips a zero value, and the write itself is
         best-effort. If nothing has written it, the cancel takes the
         zero-consumption ``release_hold`` path in
         ``_settle_wallet_hold_for_completed_job``.
      5. If the Modal cancel in step 2 succeeded, attach the designs that
         already finished (``_keep_streamed_designs``). The row stays
         ``cancelled``.

    Returns ``(job, None)`` on success, ``(None, error_message)`` on
    refusal. Safe to call repeatedly — once the row is terminal, the
    second call returns the row unchanged with a descriptive error.
    """
    job = get_job(job_id, user_id=user_id)
    if job is None:
        return None, "not_found"
    if job.status in TERMINAL_STATUSES:
        return None, f"already_{job.status}"

    modal_cancelled = False
    if job.modal_function_call_id:
        try:
            cancelled = modal_client.cancel(job.modal_function_call_id)
        except Exception:
            logger.warning("Modal cancel raised for job %s", job_id, exc_info=True)
            cancelled = {"ok": False}
        modal_cancelled = not (isinstance(cancelled, dict) and cancelled.get("ok") is False)
        if not modal_cancelled:
            if leave_running_if_cancel_fails:
                logger.warning(
                    "Modal cancel failed for job %s (%s); job left running.",
                    job_id, cancelled.get("error"),
                )
                return None, "modal_cancel_failed"
            logger.warning(
                "Modal cancel failed for job %s (%s); cancelling locally.",
                job_id, cancelled.get("error"),
            )

    # Bill up to the cancel, not up to the last heartbeat, which can be a
    # keepalive interval old. Only after the first beat, as meter_live_runs.
    started = _parse_ts(job.started_at)
    if started is not None and "_progress" in (job.inputs or {}):
        now = now or datetime.now(timezone.utc)
        mid_run_monitor_check(job_id, (now - started).total_seconds())

    # Compare-and-swap the terminal transition. If this returns False the
    # Modal webhook (or an inline-poll writer) wrote a terminal status
    # between our SELECT and this UPDATE. Skip the hold release — it is
    # the winner's responsibility (for succeeded/failed/timeout the
    # wallet settle inside complete_job has already run or is about to).
    transitioned = mark_cancelled(job_id, allowed_current=_NON_TERMINAL)
    if not transitioned:
        fresh = get_job(job_id, user_id=user_id)
        current = fresh.status if fresh else "unknown"
        logger.info(
            "cancel_job: CAS lost for job %s; already %s, skipping "
            "hold release.",
            job_id,
            current,
        )
        return None, f"already_{current}"

    # Settle the wallet hold against consumed GPU time. After the
    # tier-collapse migration, _settle_wallet_hold_for_completed_job
    # routes by failure_class: user_cancelled -> settle_hold (bill
    # actual gpu_seconds_used). Cancellations before the first heartbeat
    # have gpu_seconds_used=0 on the row and naturally settle at zero
    # (full refund). Idempotent and a no-op for jobs that never carried
    # a hold (smoke runs, pre-wallet rows).
    fresh = get_job(job_id, user_id=user_id)
    if fresh is not None:
        _settle_wallet_hold_for_completed_job(fresh)
        if modal_cancelled:
            fresh = _keep_streamed_designs(fresh, status="cancelled")
        if fresh.campaign_id:
            _drive_campaign_after_terminal(fresh)
    return fresh, None


def _keep_streamed_designs(
    job: "ToolJob", *, status: str, reclassify: bool = True,
) -> "ToolJob":
    """Attach the designs a run already streamed, and re-classify off them.

    Called by the two paths that end a run before its terminal webhook:
    ``cancel_job`` (``status="cancelled"``) and the timeout writers
    ``timeout_stuck_job`` / ``complete_job`` (``status="timeout"``). Leo
    2026-11-04: a run that times out keeps the designs it already streamed,
    the same way a cancelled one does, and is then billed for them.

    The rebuild is ``meter_live_runs``'s (``job_recovery.reconstruct``).
    Two writes, each its own ``_cas_update`` constrained to ``status``, so a
    row a concurrent writer has already moved elsewhere is left alone:

    1. ``{"result": ...}`` -- the designs. A rebuild that raises or finds
       nothing writes nothing at all
       (tests/test_cancel_keeps_designs.py::test_a_rebuild_with_nothing_or_an_error_still_cancels,
       tests/test_timeout_keeps_designs.py::test_a_rebuild_with_nothing_or_an_error_still_times_out).
    2. ``{"failure_class": ...}`` -- skipped entirely when
       ``reclassify=False``, which is how ``timeout_stuck_job`` keeps the
       designs of a run it may not bill - a confirmed crash, an
       unconfirmed fault, or a call Modal still reported as running
       (see that function's comment); otherwise only when re-running
       ``classify_terminal_state`` over the result just written disagrees
       with the class already on the row. Today that is the timeout split
       and nothing else: for a cancel the classifier returns
       ``"user_cancelled"`` from an unconditional arm whatever the result
       holds, which is the class ``mark_cancelled`` already wrote, so no
       second write is made
       (tests/test_timeout_keeps_designs.py::test_a_cancel_never_reclassifies).

    Split rather than one combined write because ``_cas_update`` fails
    whole (it swallows the exception and returns False, shared/jobs.py::
    _cas_update): until migration 0047 is applied the class value fails the
    CHECK constraint, and a combined write would lose the designs with it.
    Split, the designs land either way and only the bill is forgone.

    The caller settles AFTER this on the timeout paths, because the settle
    routes on the ``failure_class`` of the object it is handed and this
    returns that object. ``cancel_job`` still settles first: its class is
    billed whether or not anything was kept, and the kept ``result`` carries
    no ``gpu_class``/``gpu_sku`` key, which is the only thing the settle
    reads out of ``job.result``
    (tests/test_cancel_keeps_designs.py::test_keeping_designs_does_not_change_the_settle).
    """
    from shared.job_recovery import reconstruct, run_level_keys  # noqa: PLC0415

    try:
        candidates = reconstruct(job)
    except Exception:
        logger.warning(
            "_keep_streamed_designs: reconstruct raised for %s job %s",
            status, job.id, exc_info=True,
        )
        return job
    if not candidates:
        return job
    result = _slim_result_for_persist({
        "candidates": candidates,
        "candidate_count": len(candidates),
        "partial": True,
        **run_level_keys(job, candidates),
    })
    if not _cas_update(job.id, {"result": result}, allowed_current=(status,)):
        return job
    job = replace(job, result=result)

    if not reclassify:
        return job
    reclassified = classify_terminal_state(status=status, result=result)
    if reclassified is None or reclassified == job.failure_class:
        return job
    if not _cas_update(
        job.id, {"failure_class": reclassified}, allowed_current=(status,),
    ):
        logger.warning(
            "_keep_streamed_designs: kept %d designs for %s job %s but could "
            "not write failure_class=%s; leaving %s. Is migration 0047 "
            "applied?",
            len(candidates), status, job.id, reclassified, job.failure_class,
        )
        return job
    return replace(job, failure_class=reclassified)


# ---------------------------------------------------------------------------
# Terminal-state orchestration: prorated refund + email notification
# ---------------------------------------------------------------------------

def _with_chain_sequences(
    result: dict, *, fetch_bytes=None, default_job_id=None,
) -> dict:
    """``result`` with each row's chains stored on it
    (:func:`shared.exports.store_chain_sequences`). From
    :func:`_slim_result_for_persist` there is no ``fetch_bytes``, so only the
    inline ``pdb_content_b64`` it is about to drop is read, and no Storage:
    that runs inside the terminal write, which the webhook request waits on
    (webhooks/modal.py ``_apply_terminal`` calls :func:`complete_job`).
    scripts/backfill_chain_sequences.py calls store_chain_sequences itself,
    a piece of the array at a time, with a Storage fetcher. Same
    top-level array :func:`candidate_records` picks, without its legacy
    ``output`` unwrap. A raise is logged and the result passes through
    unchanged, so the terminal write still happens.

    ponytail: parses every inline structure in the request, a few ms each
    (static/example PDBs, timed by hand; the timing is not recorded), so cost grows with the rows the
    webhook carries inline. Move it after the write if a payload ever makes
    that matter.
    """
    from shared.exports import store_chain_sequences  # noqa: PLC0415

    for key in ("candidates", "designs"):
        recs = result.get(key)
        if not is_candidate_array(recs):
            continue
        try:
            rows, filled = store_chain_sequences(
                recs, fetch_bytes=fetch_bytes, default_job_id=default_job_id)
        except Exception:
            logger.warning("chain sequences not stored", exc_info=True)
            return result
        return {**result, key: rows} if filled else result
    return result


def _slim_result_for_persist(result: Optional[dict]) -> Optional[dict]:
    """Drop redundant inline ``pdb_content_b64`` before persisting a result.

    Composite-tool webhooks inline a base64 PDB per candidate AND upload the
    same structure to tool-outputs Storage. With ~50 designs the result blob
    is multi-MB, so the single PostgREST UPDATE in ``_cas_update`` throws and
    the job never leaves "running" even though the webhook returned 200. Those
    structures resolve from Storage via a ``designs/<file>`` ``pdb_key`` (the
    candidate PDB route + export.zip), so the inline copy is dead weight and is
    dropped. Candidates that are NOT Storage-backed keep their inline copy (the
    only one): smoke/mini_pilot tiers carry a bare-filename ``pdb_key`` with no
    upload, and any design whose upload failed is listed in ``failed_uploads``.
    Returns a shallow copy; the input is never mutated.

    A tuple candidates array is slimmed like a list -- :func:`is_candidate_array`
    is the shape gate -- and comes back as a ``list``, same length and same
    order, because ``slimmed`` is built by ``.append``. That is the shape the
    row would have had anyway: this value is about to be JSON-serialised into
    ``tool_jobs.result``, which has no tuple.
    """
    if not isinstance(result, dict):
        return result
    result = _with_chain_sequences(result)
    candidates = result.get("candidates")
    if not is_candidate_array(candidates) or not candidates:
        return result

    import posixpath  # noqa: PLC0415

    failed = {
        posixpath.basename(str(name))
        for name in (result.get("failed_uploads") or [])
        if name
    }
    slimmed = []
    for cand in candidates:
        pdb_key = cand.get("pdb_key") if isinstance(cand, dict) else None
        if (
            isinstance(pdb_key, str)
            and pdb_key.startswith("designs/")
            and cand.get("pdb_content_b64")
            and posixpath.basename(pdb_key) not in failed
        ):
            cand = {k: v for k, v in cand.items() if k != "pdb_content_b64"}
        slimmed.append(cand)
    out = dict(result)
    out["candidates"] = slimmed
    return out


def complete_job(
    job_id: str,
    *,
    terminal_status: str,
    result: Optional[dict] = None,
    error: Optional[dict] = None,
    gpu_seconds_used: Optional[int] = None,
) -> Optional["ToolJob"]:
    """Move a job to its terminal state and run the post-completion side
    effects: the workspace cap charge, the wallet hold settle, and the
    job-complete email.

    Idempotent — calling this on a job that's already terminal is a
    no-op (returns the existing row). Webhook + AJAX-poll callers can
    both fire without worrying about race conditions.
    """
    if terminal_status not in {"succeeded", "failed", "timeout"}:
        raise ValueError(f"complete_job got non-terminal status {terminal_status!r}")

    job = get_job(job_id)
    if job is None:
        return None
    if job.status in TERMINAL_STATUSES:
        # Already terminal — refund + email already happened (or were
        # explicitly skipped). Don't double up.
        return job

    # Pull gpu_seconds out of the inline result payload if not given.
    # Kendrew pilot pipelines (bindcraft/boltzgen/pxdesign/rfantibody) emit
    # `runtime_minutes` in their webhook payload rather than `gpu_seconds`,
    # so accept either and convert minutes->seconds. Without this fallback,
    # the job_detail.html template renders "Completed in — GPU-seconds." with
    # a literal em-dash because `gpu_seconds_used` ends up NULL in Supabase.
    if gpu_seconds_used is None and isinstance(result, dict):
        for key in ("gpu_seconds", "runtime_seconds"):
            v = result.get(key)
            if isinstance(v, (int, float)) and v > 0:
                gpu_seconds_used = int(v)
                break
        if gpu_seconds_used is None:
            v = result.get("runtime_minutes")
            if isinstance(v, (int, float)) and v > 0:
                gpu_seconds_used = int(v * 60)

    # CAS transition — the update is constrained to rows where status is
    # still non-terminal. If it returns False, a concurrent writer (user
    # cancel, inline poll, heartbeat-driven state machine) beat us to
    # the row and already scheduled its own refund/email side effects.
    # We return the now-terminal row without re-running refund or email.
    if terminal_status == "succeeded":
        transitioned = mark_succeeded(
            job_id,
            result=_slim_result_for_persist(result or {}),
            gpu_seconds_used=gpu_seconds_used,
            allowed_current=_NON_TERMINAL,
        )
    elif terminal_status == "failed":
        transitioned = mark_failed(
            job_id,
            error=error or {"detail": "unspecified failure"},
            gpu_seconds_used=gpu_seconds_used,
            allowed_current=_NON_TERMINAL,
        )
    else:
        transitioned = mark_timeout(job_id, allowed_current=_NON_TERMINAL)

    # Re-fetch the now-terminal row to seed refund + email payload.
    fresh = get_job(job_id)
    if fresh is None:
        return None

    if not transitioned:
        # Lost the CAS race — another writer terminalised this row. Do
        # not double-refund or re-email.
        logger.info(
            "complete_job: CAS lost for job %s (target=%s actual=%s); "
            "skipping refund and email.",
            job_id,
            terminal_status,
            fresh.status,
        )
        return fresh

    _charge_workspace_for_completed_job(fresh)
    if fresh.status == "timeout":
        # Keep what the run streamed BEFORE the settle, for the reason
        # ``timeout_stuck_job`` gives at its own call: the keep picks the
        # timeout's failure_class and the settle routes on it. No non-test
        # caller passes terminal_status="timeout" today -- the inline poll
        # and the sweeper both route through timeout_stuck_job
        # (blueprints/jobs.py::job_status, cron/sweep_stuck_jobs.py) -- so
        # this makes both the keep and the bill a property of the status,
        # not of one writer.
        fresh = _keep_streamed_designs(fresh, status="timeout")
    _settle_wallet_hold_for_completed_job(fresh)
    _spawn_chain_cofold(fresh)
    if fresh.campaign_id:
        # Compute-campaign sub-job: suppress the per-child completion email
        # (the campaign owns its own summary) and re-drive the campaign so
        # the just-freed slot pulls the next chunk. Best-effort — never let
        # the drive hook break the terminal write.
        _drive_campaign_after_terminal(fresh)
    else:
        _send_completion_email(fresh)
    return fresh


def _spawn_chain_cofold(job: "ToolJob") -> None:
    """Step 2 of a binder campaign: cofold a finished design run's top designs.

    A no-op for every job that is not step 1 of a campaign -- the stamp
    ``shared/chains.py::STAMP`` is what marks one, and nothing else writes it.

    IT CHECKS THE TERMINAL STATE ITSELF, and on the ROW rather than on what
    the caller was asked to write: ``job_status`` has no terminal guard, so a
    persist-time write can land on a run that was already cancelled or
    refunded (``shared/design_quality.py``'s note, and the time streamed
    designs were delivered on a refunded run). ``succeeded`` is also the only
    state step 2 could use: the webhook sanitiser strips sequences from
    mid-run heartbeats, so a cancelled or timed-out run has nothing to fold.

    IT RUNS ONCE PER RUN because of where it is called from, not because it
    checks: its call site is past the CAS-lost return above, and
    ``mark_succeeded`` is constrained to a non-terminal row, so a replayed
    webhook or a concurrent poll leaves ``transitioned`` False and returns
    before reaching here.

    Best-effort, like ``_drive_campaign_after_terminal``: every error is
    swallowed, because the design run is finished and billed, and a failure
    here must not corrupt its terminal write. When it spawns nothing the
    customer keeps the designs and the campaign page says the scoring has not
    run, with the Refold button on the run page as the manual route.
    """
    try:
        if job is None or job.status != "succeeded":
            return
        from shared.chains import (  # noqa: PLC0415
            COFOLD_DEST, cofold_affordable, cofold_n_for,
        )

        n = cofold_n_for(job)
        if n <= 0:
            return
        from shared.refold import extract_top_n_sequences  # noqa: PLC0415

        # How many folds will ACTUALLY spawn, not how many the stamp asked
        # for: a run can deliver fewer designs than that, or deliver designs
        # that carry no sequence. ``job_refold`` prices its own gate the same
        # way, on ``len(seqs)`` rather than the requested ``n``, and pricing
        # the request instead would withhold the scoring of a short run whose
        # folds the balance covers. ``spawn_refolds_for_job`` re-extracts the
        # same set, by the same call.
        n_folds = len(extract_top_n_sequences(job.result or {}, n, job=job))
        if n_folds <= 0:
            return
        # The money gate, at the spawn and before any Modal submit. Each
        # fold's own hold admits any positive balance (boltz2's start minimum
        # is $0 on purpose), so without this a design run that drained the
        # wallet would buy five folds that stop at $0 with no score.
        if not cofold_affordable(job.user_id, n_folds):
            logger.info(
                "binder campaign: job %s cofold not funded; nothing spawned",
                job.id,
            )
            return
        from flask import url_for  # noqa: PLC0415
        from blueprints.jobs import spawn_refolds_for_job  # noqa: PLC0415

        # The spawn builds each fold's webhook and upload URLs with
        # ``url_for(..., _external=True)``, which needs a request or a
        # configured SERVER_NAME. ``complete_job`` also runs from the stuck-job
        # sweeper and the live meter, which have an app context only
        # (cron/sweep_stuck_jobs.py, cron/tick_campaigns.py). Asking for one
        # URL first is what keeps that path from creating five boltz2 rows and
        # then marking every one of them failed on the submit: it returns here
        # instead, and the Refold button on the run page is the way through.
        url_for("modal_result", job_id=job.id, job_token="probe",
                _external=True)
        spawned = spawn_refolds_for_job(
            job.user_id, job, COFOLD_DEST, n,
            campaign_label=f"campaign-of-{job.id[:8]}",
        )
        logger.info(
            "binder campaign: job %s spawned %d cofold(s)", job.id, len(spawned),
        )
    except Exception:
        logger.warning(
            "binder campaign cofold hook raised for job %s",
            getattr(job, "id", None), exc_info=True,
        )


def _drive_campaign_after_terminal(job: "ToolJob") -> None:
    """Fire the compute-campaign driver after a sub-job reaches terminal.

    Lazily imported to avoid an import cycle; swallows every error so a
    campaign-side fault can never corrupt the child's terminal write.
    """
    try:
        from shared.compute_campaigns import (  # noqa: PLC0415
            maybe_drive_campaign_for_job,
        )
        maybe_drive_campaign_for_job(job)
    except Exception:
        logger.warning(
            "campaign drive hook raised for job %s", job.id, exc_info=True
        )


def _charge_workspace_for_completed_job(job: "ToolJob") -> None:
    """Deduct actual Modal compute cost from the active Workspace.

    Runs after a job reaches a terminal state with measured GPU time.
    Workspace context (``target_pdb_id``, optional ``gpu_sku``) is read
    from ``inputs._workspace`` — stashed at submission time by
    ``create_job``. Legacy/orphan jobs without that context are skipped;
    the wallet hold settle in ``_settle_wallet_hold_for_completed_job``
    runs independently for both cases.

    On crossing the 80% cap warning threshold, dispatches the
    ``send_workspace_cap_warning`` email best-effort. Email and charge
    are wrapped in try/except so a flaky transactional-email provider
    never aborts terminal-state finalisation.
    """
    if job.status not in ("succeeded", "failed"):
        return
    # Leo 2026-11-10: a refunded run never counts toward the Workspace cap.
    # Same classes _settle_wallet_hold_for_completed_job releases in full
    # (tests/test_workspace_completion.py::TestChargeGating::test_skipped_when_failure_class_refunded).
    if job.failure_class in _REFUNDED_FAILURE_CLASSES:
        return
    if not job.gpu_seconds_used or job.gpu_seconds_used <= 0:
        return

    ws_ctx = (job.inputs or {}).get("_workspace") or {}
    if not isinstance(ws_ctx, dict):
        return
    target_pdb_id = ws_ctx.get("target_pdb_id")
    if not target_pdb_id:
        return  # Pre-Workspace job — never went through workspace_preflight.

    # Resolve GPU SKU: prefer the pipeline's own report (in the result
    # payload), then the value stashed at submission time, else None
    # (charge_for_job falls back to a conservative DEFAULT_USD_PER_SECOND).
    gpu_sku: Optional[str] = None
    if isinstance(job.result, dict):
        candidate = job.result.get("gpu_sku")
        if isinstance(candidate, str) and candidate:
            gpu_sku = candidate
    if not gpu_sku:
        candidate = ws_ctx.get("gpu_sku")
        if isinstance(candidate, str) and candidate:
            gpu_sku = candidate
    # Both sources above are always None in production (no wrapper returns a
    # SKU, nothing stamps one into _workspace), so charge_for_job priced every
    # tool at DEFAULT_USD_PER_SECOND -- the same dead lookup the wallet settle
    # path had. The workspace cap over-delivered H100 compute 2.35x and
    # under-delivered on A10G/A100-40GB. Same fallback, same reason.
    from shared.wallet_estimates import gpu_class_for_job  # noqa: PLC0415

    gpu_sku = gpu_class_for_job(job.tool, gpu_sku)

    try:
        from shared.workspaces import (  # noqa: PLC0415
            charge_for_job,
            crossed_warn_threshold,
            get_active_workspace,
        )
    except Exception:
        logger.warning(
            "Workspace charge skipped for job %s: workspaces module import failed.",
            job.id, exc_info=True,
        )
        return

    # Snapshot the before-state so we can detect a 80% threshold crossing
    # without changing charge_for_job's signature (locked by tests).
    ws_before = get_active_workspace(job.user_id, target_pdb_id)
    if ws_before is None:
        # Workspace expired / refunded / never existed for this target.
        # charge_for_job would no-op too — short-circuit.
        return

    try:
        ws_after = charge_for_job(
            job.user_id,
            target_pdb_id,
            gpu_seconds=job.gpu_seconds_used,
            gpu_sku=gpu_sku,
            tool=job.tool,
            job_id=job.id,
        )
    except Exception:
        logger.warning(
            "charge_for_job raised for job %s; spend not recorded.",
            job.id, exc_info=True,
        )
        return
    if ws_after is None:
        return

    if not crossed_warn_threshold(
        ws_before.modal_spent_usd,
        ws_after.modal_spent_usd,
        ws_after.modal_cap_usd,
    ):
        return

    user_email = _resolve_email_for_user(job.user_id)
    if not user_email:
        return
    try:
        from shared.email import send_workspace_cap_warning  # noqa: PLC0415
        send_workspace_cap_warning(user_email=user_email, workspace=ws_after)
    except Exception:
        logger.warning(
            "Workspace cap-warning email failed for ws=%s job=%s",
            ws_after.id, job.id, exc_info=True,
        )


def _settle_wallet_hold_for_completed_job(job: "ToolJob") -> None:
    """Close out the wallet hold for a job that has reached a terminal state.

    Reads ``inputs._wallet.hold_tx_id`` (stashed at submission time by
    the tools-hub route handler) and routes by ``job.failure_class``:

    * **Billed classes** (succeeded, completed_no_yield, user_cancelled,
      safety_kill, timeout_with_delivery) -> ``settle_hold`` with actual
      GPU consumed. The SQL
      function releases surplus, charges variance up to the parameter
      scaled hard cap, or records absorbed_variance if the wallet has
      no slack to cover the deficit.
    * **user_cancelled with zero gpu_seconds** is a scoped fast path:
      routes to ``release_hold`` (typed reason) instead of
      ``settle_hold(0, ...)`` for the richer audit row. Other BILLED
      classes with zero consumption still settle at zero so a runtime
      free webhook payload cannot silently refund.
    * **Refunded classes** (infra_crash, tool_error, preflight_miss,
      no_progress_timeout, unclassified) -> ``release_hold`` (full
      refund). These are system-side failures that consumed time but
      the user is not billed.
    * **NULL failure_class** (legacy rows pre-0029, or a row that
      reached terminal without going through a mark_* helper) -> fall
      back to the legacy heuristic: refund if gpu_seconds <= 0, else
      settle.

    A live run (``inputs._wallet.live``) takes the same routes through
    ``shared.wallet.settle_live_run``: a refund closes it at $0 and a
    billed class at its metered cost.

    Idempotent. The underlying SQL functions both no-op on a second
    call against the same hold id.
    """
    ws_ctx = (job.inputs or {}).get("_wallet") or {}
    if not isinstance(ws_ctx, dict):
        return
    hold_tx_id = ws_ctx.get("hold_tx_id")
    if not hold_tx_id:
        return

    if job.status not in {"succeeded", "failed", "timeout", "cancelled"}:
        return

    gpu_seconds = max(0.0, float(job.gpu_seconds_used or 0))
    reported: Optional[str] = ws_ctx.get("gpu_class")
    if isinstance(job.result, dict):
        candidate = job.result.get("gpu_class") or job.result.get("gpu_sku")
        if isinstance(candidate, str) and candidate:
            reported = candidate
    # Nothing reports a SKU today, so without this the charge priced at the
    # A100-80GB default for every tool while the quote priced at the spec.
    from shared.wallet_estimates import gpu_class_for_job  # noqa: PLC0415

    gpu_class: Optional[str] = gpu_class_for_job(job.tool, reported)

    # Params used for the parameter-scaled hard cap. Drop the private
    # underscore keys we stashed at submit time so the cap math only
    # sees real tool parameters.
    params = {
        k: v
        for k, v in (job.inputs or {}).items()
        if isinstance(k, str) and not k.startswith("_")
    }

    failure_reason: Optional[str] = None
    if job.status == "failed":
        if isinstance(job.error, dict):
            bucket = job.error.get("bucket")
            detail = job.error.get("detail")
            failure_reason = bucket or detail or "failed"
        else:
            failure_reason = "failed"
    elif job.status == "timeout":
        failure_reason = "timeout"
    elif job.status == "cancelled":
        failure_reason = "cancelled"

    try:
        from shared.wallet import release_hold, settle_hold  # noqa: PLC0415
    except Exception:
        logger.warning(
            "Wallet settle skipped for job %s: shared.wallet import failed.",
            job.id, exc_info=True,
        )
        return

    if ws_ctx.get("live") is True:
        from shared.wallet import settle_live_run  # noqa: PLC0415

        def release_hold(hold_tx_id, reason=None):  # noqa: ANN001, ANN202
            return settle_live_run(
                hold_tx_id, gpu_seconds, gpu_class, params,
                failure_reason=reason, refund=True,
            )

        def settle_hold(hold_tx_id, gpu_seconds, gpu_class, params=None, failure_reason=None):  # noqa: ANN001, ANN202
            return settle_live_run(
                hold_tx_id, gpu_seconds, gpu_class, params, failure_reason,
            )

    # ----- Classifier-driven routing (post-0029 rows) -------------------
    if job.failure_class is not None:
        if job.failure_class in _REFUNDED_FAILURE_CLASSES:
            try:
                release_hold(
                    hold_tx_id,
                    reason=failure_reason or job.failure_class,
                )
            except Exception:
                logger.warning(
                    "release_hold raised for job %s hold=%s class=%s",
                    job.id, hold_tx_id, job.failure_class, exc_info=True,
                )
            return
        if job.failure_class in _BILLED_FAILURE_CLASSES:
            # Zero consumption user cancel: route to release_hold for the
            # richer audit row (typed reason vs settle_hold's notes string).
            # Other BILLED classes (succeeded, completed_no_yield,
            # safety_kill, timeout_with_delivery) with zero gpu_seconds
            # fall through to
            # settle_hold(0, ...) so the row records an authoritative zero
            # settlement instead of a refund. A succeeded webhook payload
            # arriving without runtime fields must not silently refund.
            if job.failure_class == "user_cancelled" and gpu_seconds <= 0:
                try:
                    release_hold(
                        hold_tx_id,
                        reason=failure_reason or job.failure_class,
                    )
                except Exception:
                    logger.warning(
                        "release_hold raised for job %s hold=%s class=%s "
                        "(zero-consumption fast path)",
                        job.id, hold_tx_id, job.failure_class, exc_info=True,
                    )
                return
            try:
                settle_hold(
                    hold_tx_id,
                    gpu_seconds=gpu_seconds,
                    gpu_class=gpu_class,
                    params=params,
                    failure_reason=failure_reason,
                )
            except Exception:
                logger.warning(
                    "settle_hold raised for job %s hold=%s class=%s",
                    job.id, hold_tx_id, job.failure_class, exc_info=True,
                )
            return
        # Unknown class string survived the CHECK constraint somehow.
        # Defensive: log and fall through to legacy heuristic.
        logger.warning(
            "Unknown failure_class=%s on job %s; using legacy settle heuristic.",
            job.failure_class, job.id,
        )

    # ----- Legacy heuristic (pre-0029 rows, NULL failure_class) ---------
    # No real GPU time consumed on a failure path: release the hold
    # without charging. Otherwise true-up against actual GPU.
    if gpu_seconds <= 0 and job.status in {"failed", "timeout", "cancelled"}:
        try:
            release_hold(hold_tx_id, reason=failure_reason or "no_compute")
        except Exception:
            logger.warning(
                "release_hold raised for job %s hold=%s",
                job.id, hold_tx_id, exc_info=True,
            )
        return

    try:
        settle_hold(
            hold_tx_id,
            gpu_seconds=gpu_seconds,
            gpu_class=gpu_class,
            params=params,
            failure_reason=failure_reason,
        )
    except Exception:
        logger.warning(
            "settle_hold raised for job %s hold=%s",
            job.id, hold_tx_id, exc_info=True,
        )


# Upper bound for a single job's persisted GPU seconds (24h). Guards the
# billing column against a malformed/NaN/inf heartbeat value being
# int()-cast into the ledger.
_MAX_GPU_SECONDS = 24 * 60 * 60


def _safe_gpu_seconds_int(value) -> int:  # noqa: ANN001
    """Coerce a heartbeat GPU-seconds value to a bounded, finite int.

    NaN/inf/negative/garbage collapse to 0; anything above the 24h
    ceiling is clamped. Prevents a bad heartbeat from corrupting the
    ``gpu_seconds_used`` billing column or raising on ``int()``.
    """
    import math  # noqa: PLC0415

    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(f) or f <= 0:
        return 0
    return int(min(f, _MAX_GPU_SECONDS))


def _tool_params(job: "ToolJob") -> dict:
    return {
        k: v for k, v in (job.inputs or {}).items()
        if isinstance(k, str) and not k.startswith("_")
    }


_SEED_PREFIX = re.compile(r"^(seed-?\d+)_")


_SEED_NAME = re.compile(r"^seed-?\d+$")

# A seed whose keepalive has been quiet this long is taken to have stopped
# (a dropped webhook post looks the same). The pipeline
# beats every tools/esmfold2_design/run_pipeline.py::KEEPALIVE_INTERVAL_S (60 s).
_SEED_BEAT_STALE_S = 150


def _seed_finished_at(job: "ToolJob") -> dict[str, datetime]:
    """When each seed that has streamed ``batch_size`` designs streamed its last.

    A seed is named by its ``seed{N}_`` design-name prefix
    (tools/esmfold2_design/modal_app.py::run_tool sets it per child), and the
    time of its latest design is ``inputs._seed_last_design_at``, which
    webhooks/modal.py::_hb_merge_inputs stamps.
    """
    inputs = job.inputs or {}
    last = inputs.get("_seed_last_design_at")
    partials = inputs.get("_partial_candidates")
    batch = inputs.get("batch_size")
    if not (isinstance(last, dict) and isinstance(partials, list)
            and isinstance(batch, int) and batch > 0):
        return {}
    counts: dict[str, int] = {}
    for cand in partials:
        m = _SEED_PREFIX.match(str(cand.get("name") or "")) if isinstance(cand, dict) else None
        if m:
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    out = {}
    for seed, ts in last.items():
        at = _parse_ts(ts) if isinstance(ts, str) else None
        if at is not None and counts.get(seed, 0) >= batch:
            out[seed] = at
    return out


def _seed_beat_spans(job: "ToolJob") -> dict[str, tuple[datetime, datetime]]:
    """seed -> (first beat, last beat), from ``inputs._seed_beats``, which
    webhooks/modal.py::_hb_merge_inputs stamps from each child's keepalive."""
    beats = (job.inputs or {}).get("_seed_beats")
    out = {}
    for seed, span in (beats.items() if isinstance(beats, dict) else ()):
        if isinstance(span, list) and len(span) == 2:
            first, last = (_parse_ts(t) if isinstance(t, str) else None for t in span)
            if first is not None and last is not None:
                out[seed] = (first, last)
    return out


def billed_gpu_seconds(job: "ToolJob", wall_seconds: float) -> int:
    """GPU seconds a running job has used after ``wall_seconds`` of wall clock.

    With per-seed beats (``_seed_beat_spans``), each seed counts from its own
    first beat to its last design once its whole batch has streamed, else to
    its last beat once that is ``_SEED_BEAT_STALE_S`` old, else to now; once
    any seed has beaten, a seed with no beat yet counts 0. Without them (single-container tools, and
    pipelines deployed before the seed beat), the clamped wall clock times the
    containers the job runs side by side
    (``shared.wallet_estimates.fanout_containers``), with a finished seed
    counted from ``started_at`` to its last design. The final bill sums each
    seed's runtime (tools/esmfold2_design/modal_app.py::_aggregate).
    """
    # ponytail: a seed that dies counts to now for up to _SEED_BEAT_STALE_S
    # after its last beat, then to its last beat, up to one keepalive interval
    # short of its real end; a finished seed's shutdown after its last design
    # is not counted.
    from shared.wallet_estimates import fanout_containers  # noqa: PLC0415

    wall = _safe_gpu_seconds_int(wall_seconds)
    seeds = int(fanout_containers(job.tool, _tool_params(job)))
    started = _parse_ts(job.started_at)
    if started is None:
        return seeds * wall
    now = started + timedelta(seconds=wall)

    def span(a: datetime, b: datetime) -> float:
        return min(max((min(b, now) - max(a, started)).total_seconds(), 0.0), float(wall))

    finished = _seed_finished_at(job)
    beats = _seed_beat_spans(job)
    if beats:
        total = 0.0
        for seed, (first, last) in list(beats.items())[:seeds]:
            end = finished.get(seed) or (
                last if (now - last).total_seconds() > _SEED_BEAT_STALE_S else now)
            total += span(first, end)
        return int(total)
    done = [span(started, at) for at in finished.values()][:seeds]
    return int(sum(done) + (seeds - len(done)) * wall)


def mid_run_monitor_check(job_id: str, cumulative_gpu_seconds: float) -> None:
    """Persist a running job's heartbeat GPU seconds to the row.

    Non-test callers: ``webhooks/modal.py::_run_mid_run_monitor``, driven
    off the inbound Modal heartbeat, and ``cancel_job``, once at the cancel.
    There is no scheduler and no fixed interval -- between those, the
    cadence is whatever each tool's pipeline emits heartbeats at.

    The ``_cas_update`` call below writes ``billed_gpu_seconds`` of the
    wall-clock ``cumulative_gpu_seconds`` to ``tool_jobs.gpu_seconds_used``,
    which is what a user-initiated cancel
    bills (``cancel_job`` settles the hold off a fresh read of the row).
    The write is CAS-guarded on status IN (pending, running) so a
    terminal webhook landing between the read and the write wins; the
    heartbeat's older snapshot cannot clobber the authoritative
    settle amount (tests/test_cancel_race.py::TestMidRunHeartbeatCasGuard).
    """
    job = get_job(job_id)
    if job is None or job.status not in {"pending", "running"}:
        return
    if not cumulative_gpu_seconds or cumulative_gpu_seconds <= 0:
        return
    try:
        _cas_update(
            job_id,
            {"gpu_seconds_used": billed_gpu_seconds(job, cumulative_gpu_seconds)},
            allowed_current=("pending", "running"),
        )
    except Exception:
        logger.warning(
            "mid_run_monitor_check: gpu_seconds_used persist failed "
            "for job %s",
            job_id, exc_info=True,
        )


def _send_completion_email(job: "ToolJob") -> None:
    """Send the job-done email if we can resolve the user's email address.

    Per-user opt-out (C5): respects
    ``auth.users.user_metadata.email_preferences.job_complete_email``.
    Missing key defaults to True; an explicit ``False`` skips the send.
    """
    if job.status not in {"succeeded", "failed"}:
        return
    user_email, user_meta = resolve_user_email_and_meta(job.user_id)
    if not user_email:
        return
    if not _email_pref_enabled(user_meta, "job_complete_email", default=True):
        logger.info(
            "Skipping job-complete email for job %s: user opt-out",
            job.id,
        )
        return
    try:
        from shared.email import send_job_complete_email  # noqa: PLC0415
        send_job_complete_email(user_email=user_email, job=job)
    except Exception:
        logger.warning(
            "Email notification failed for job %s", job.id, exc_info=True
        )


def _resolve_email_for_user(user_id: str) -> Optional[str]:
    """Look up the auth.users email for the given user id via service-role client."""
    email, _meta = resolve_user_email_and_meta(user_id)
    return email


def resolve_user_email_and_meta(
    user_id: str,
) -> tuple[Optional[str], dict]:
    """Return ``(email, user_metadata)`` for ``user_id`` in one round-trip.

    Used by the completion-email path so the opt-out check does not cost
    a second ``admin.list_users()`` call after the email lookup. Returns
    ``(None, {})`` when the user cannot be found or the service client
    is unavailable.
    """
    client = get_service_client()
    if client is None:
        return None, {}
    try:
        from shared.credits import list_all_auth_users  # noqa: PLC0415

        for u in list_all_auth_users(client):
            uid = getattr(u, "id", None) or (
                u.get("id") if isinstance(u, dict) else None
            )
            if uid != user_id:
                continue
            email = getattr(u, "email", None) or (
                u.get("email") if isinstance(u, dict) else None
            )
            meta = getattr(u, "user_metadata", None)
            if meta is None and isinstance(u, dict):
                meta = u.get("user_metadata")
            return email, meta if isinstance(meta, dict) else {}
    except Exception:
        logger.warning("Could not resolve email for user %s", user_id, exc_info=True)
    return None, {}


def _email_pref_enabled(
    user_metadata: dict, key: str, *, default: bool,
) -> bool:
    """Read ``user_metadata.email_preferences[key]`` as a strict bool.

    Missing key or non-bool value falls back to ``default``. Used by the
    job-complete opt-out gate; the same shape is reused by the C6
    re-engagement sweep.
    """
    if not isinstance(user_metadata, dict):
        return default
    prefs = user_metadata.get("email_preferences")
    if not isinstance(prefs, dict):
        return default
    value = prefs.get(key)
    if isinstance(value, bool):
        return value
    return default


def update_inputs(job_id: str, inputs: dict) -> bool:
    """Overwrite the inputs jsonb for a job. Wave 3 uses this to record
    the staged PDB's filename + storage path after upload/copy so a
    future clone can reuse the same file without re-uploading."""
    return _update(job_id, {"inputs": inputs})


def list_jobs_by_ids(user_id: str, job_ids: list[str]) -> list[ToolJob]:
    """Fetch multiple jobs by id, scoped to ``user_id``. Used by the
    Wave 3B cross-run compare route. Returns rows in the same order as
    the ids list; missing/foreign ids are skipped."""
    client = get_service_client()
    if client is None or not job_ids:
        return []
    try:
        response = (
            client.table(_TABLE)
            .select("*")
            .eq("user_id", user_id)
            .in_("id", job_ids)
            .execute()
        )
        rows = {
            str(r["id"]): ToolJob.from_row(r)
            for r in (getattr(response, "data", None) or [])
        }
        return [rows[j] for j in job_ids if j in rows]
    except Exception:
        logger.warning("Failed to fetch jobs by ids for %s", user_id, exc_info=True)
        return []


def list_jobs_for_user(user_id: str, *, limit: int = 20) -> list[ToolJob]:
    client = get_service_client()
    if client is None:
        return []
    try:
        response = (
            client.table(_TABLE)
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return [
            ToolJob.from_row(r)
            for r in (getattr(response, "data", None) or [])
        ]
    except Exception:
        logger.warning("Failed to list jobs for user %s", user_id, exc_info=True)
        return []


def _job_id_prefix_range(q: str) -> Optional[tuple[str, str]]:
    """The lowest and highest uuid starting with ``q``, or None.

    ``tool_jobs.id`` is a uuid (supabase/migrations/0005_tool_jobs.sql), which
    PostgREST cannot LIKE-match, so a prefix becomes a range. ``q`` is
    padded with ``0`` and ``f`` into the 8-4-4-4-12 layout.
    """
    q = q.strip().lower()
    hex_part = q.replace("-", "")
    if not hex_part or len(hex_part) > 32 or not re.fullmatch(r"[0-9a-f-]+", q):
        return None

    def _uuid(fill: str) -> str:
        h = hex_part.ljust(32, fill)
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"

    return _uuid("0"), _uuid("f")


def list_jobs_paginated(
    user_id: str,
    *,
    page: int = 1,
    page_size: int = 25,
    campaign_label: Optional[str] = None,
    standalone_only: bool = False,
    tool: Optional[str] = None,
    status: Optional[str] = None,
    created_from: Optional[str] = None,
    created_before: Optional[str] = None,
    q: Optional[str] = None,
    raise_errors: bool = False,
) -> tuple[list[ToolJob], int]:
    """Paginated owner-scoped job list. Returns (rows, total_count).

    Uses PostgREST ``range()`` for offset/limit and ``count="exact"`` on
    the select so the template can render page controls without a
    separate count round-trip.

    ``campaign_label`` filters rows to a single campaign. The special
    value ``""`` (empty string) selects only the uncategorized rows
    (``campaign_label IS NULL``); a non-empty string filters by equality.
    Pass ``None`` (default) to skip filtering.

    ``standalone_only`` excludes compute-campaign children (``campaign_id``
    IS NULL), so the unified campaign list can show single runs as
    campaigns-of-one without a campaign's sub-jobs appearing as their own
    cards.

    ``tool`` and ``status`` filter by equality. ``created_from`` and
    ``created_before`` bound ``created_at`` (``>=`` and ``<``) with the ISO
    strings the caller passes. ``q`` matches the campaign label as a
    case-insensitive substring, or, when it is only hex digits and dashes,
    also a job-id prefix (:func:`_job_id_prefix_range`).

    A failed read returns ``([], 0)``, the same as no rows; with
    ``raise_errors`` it raises instead, for a caller that must not mistake
    one for the other.
    """
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    client = get_service_client()
    if client is None:
        if raise_errors:
            raise RuntimeError("no Supabase client")
        return [], 0
    start = (page - 1) * page_size
    end = start + page_size - 1
    try:
        query = (
            client.table(_TABLE)
            .select("*", count="exact")
            .eq("user_id", user_id)
        )
        if campaign_label is not None:
            if campaign_label == "":
                query = query.is_("campaign_label", "null")
            else:
                query = query.eq("campaign_label", campaign_label)
        if standalone_only:
            query = query.is_("campaign_id", "null")
        if tool:
            query = query.eq("tool", tool)
        if status:
            query = query.eq("status", status)
        if created_from:
            query = query.gte("created_at", created_from)
        if created_before:
            query = query.lt("created_at", created_before)
        q = (q or "").replace("*", "").strip()
        if q:
            # LIKE wildcards in the user's text match literally.
            like = "*" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "*"
            id_range = _job_id_prefix_range(q)
            if id_range:
                # Only hex and dashes reach here, so the or= grammar's
                # commas and parentheses cannot appear in the value.
                query = query.or_(
                    f"campaign_label.ilike.{like},"
                    f"and(id.gte.{id_range[0]},id.lte.{id_range[1]})"
                )
            else:
                query = query.ilike("campaign_label", like)
        response = (
            query
            .order("created_at", desc=True)
            .range(start, end)
            .execute()
        )
        rows = [
            ToolJob.from_row(r)
            for r in (getattr(response, "data", None) or [])
        ]
        total = int(getattr(response, "count", None) or 0)
        return rows, total
    except Exception:
        logger.warning(
            "Failed to paginate jobs for user %s (page=%d)",
            user_id,
            page,
            exc_info=True,
        )
        if raise_errors:
            raise
        return [], 0


def list_campaign_labels_for_user(user_id: str) -> list[str]:
    """Return distinct non-null campaign labels for the user, sorted A-Z.

    Powers the campaign filter ``<select>`` on /jobs. Capped at 200
    distinct labels so a runaway batch script cannot blow up the page.
    """
    client = get_service_client()
    if client is None:
        return []
    try:
        response = (
            client.table(_TABLE)
            .select("campaign_label")
            .eq("user_id", user_id)
            .not_.is_("campaign_label", "null")
            .limit(2000)
            .execute()
        )
    except Exception:
        logger.warning(
            "Failed to list campaign labels for user %s",
            user_id,
            exc_info=True,
        )
        return []
    rows = getattr(response, "data", None) or []
    seen: set[str] = set()
    for r in rows:
        label = r.get("campaign_label")
        if isinstance(label, str) and label.strip():
            seen.add(label.strip())
        if len(seen) >= 200:
            break
    return sorted(seen, key=str.lower)


def _update(job_id: str, payload: dict) -> bool:
    """Unconditional update — used only for metadata (modal_function_call_id,
    inputs) where the write is never part of a status race. Terminal
    status transitions MUST go through ``_cas_update`` instead."""
    client = get_service_client()
    if client is None:
        return False
    try:
        client.table(_TABLE).update(payload).eq("id", job_id).execute()
        return True
    except Exception:
        logger.error(
            "Failed to update tool_jobs row %s", job_id, exc_info=True
        )
        return False


def _cas_update(
    job_id: str,
    payload: dict,
    *,
    allowed_current: tuple[str, ...],
) -> bool:
    """Compare-and-swap update constrained by current status.

    Emits ``UPDATE ... WHERE id = :job_id AND status IN :allowed_current``
    and returns True iff the row was actually updated. PostgREST returns
    the updated rows in ``response.data`` (when the default Prefer:
    return=representation is in effect), which we use as the rowcount.

    This is the only safe way to do terminal transitions when more than
    one code path can terminalise the same row — user cancel, Modal
    webhook, inline poll. Whoever loses the race gets ``False`` back
    and MUST NOT issue side effects (refund, email) that the winner
    already owns.
    """
    client = get_service_client()
    if client is None:
        return False
    if not allowed_current:
        # Unconstrained CAS is a bug — refuse to emit a status write
        # without a guard. Use ``_update`` for metadata-only writes.
        raise ValueError("_cas_update requires a non-empty allowed_current")
    try:
        response = (
            client.table(_TABLE)
            .update(payload)
            .eq("id", job_id)
            .in_("status", list(allowed_current))
            .execute()
        )
    except Exception:
        logger.error(
            "CAS update failed for tool_jobs row %s (target payload=%s)",
            job_id,
            {k: payload.get(k) for k in ("status",)},
            exc_info=True,
        )
        return False
    rows = getattr(response, "data", None) or []
    return len(rows) > 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
