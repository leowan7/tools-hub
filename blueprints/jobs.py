"""Job lifecycle + export routes (blueprint refactor, Commit 3).

List / compare / detail / status / refold / cancel / share and the CSV /
FASTA / ZIP / PDB / AF2 export + download routes at /jobs/* and
/api/jobs/*. Lifted verbatim from ``create_app()``; only
``@flask_app.route`` -> ``@jobs_bp.route`` and the factory-local
``modal_client`` singleton -> ``current_app.modal_client`` (the factory
stashes it on the app). The two jobs-only helpers _share_allowed /
_top_score_for_share move in at module level.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from shared import metric_glossary as _metric_glossary
from shared import pdb_bfactors as _pdb_bfactors
from shared import result_columns as _result_columns
from shared.auth import login_required
from shared.credits import load_user_context
from shared.feature_flags import tool_enabled
from shared.idempotency import idempotent
from shared import score_legends
from shared.jobs import (
    cancel_job,
    candidate_records,
    complete_job,
    create_job,
    get_job,
    headline_candidate,
    list_campaign_labels_for_user,
    supports_headline_claim,
    list_jobs_paginated,
    mark_failed,
    mark_running,
    set_modal_call,
    timeout_stuck_job,
)
from shared.pdb_intake import job_preflight_for_display
from shared.run_notices import kept_designs, run_notices, stopped_for_balance
from shared.scale_up import quote as scale_up_quote
from shared.storage import (
    StorageError,
    download_output,
    output_exists,
    presigned_input_url,
)
from shared.refold_scores import cofold_scores_for_source
from shared.tools_catalog import designs_against_a_target
from shared.wallet import release_hold as wallet_release_hold
from shared.wallet_guard import place_run_hold
from tools import base as tool_base

logger = logging.getLogger(__name__)

jobs_bp = Blueprint("jobs", __name__)


# The `?handoff=` reasons /jobs/<id> renders a banner for (register item A91).
# Whitelisted so an unknown or crafted value renders nothing at all rather than
# an empty alert.
#
# PUBLIC AND MODULE-LEVEL SO THE BANNER SUITE CAN IMPORT IT, the same reason
# blueprints/targets.py::HANDOFF_REASONS and
# blueprints/campaigns.py::LAB_HANDOFF_REASONS are, and the note beside the
# first of those records what a hand-written copy of these keys in a test file
# cost: it couples to nothing, so a sixth reason added to a route renders the
# shared macro's `{% else %}` arm -- "your request could not be submitted" --
# for an unrelated cause with the whole suite green.
#
# A THIRD LITERAL TUPLE AND NOT A LIFTED ONE. blueprints/campaigns.py states
# beside its own copy that the duplication is deliberate -- the five KEYS are
# common to the arms while the CAUSE SETS behind them are not -- and declines to
# license merging the banner suites. That reasoning covers this arm as well, so
# it gets its own tuple and its own suite (tests/test_job_handoff_banners.py,
# which asserts set equality against this name in both directions) rather than
# an import from either of the other two.
JOB_HANDOFF_REASONS = ("none", "noname", "rejected", "unverified", "failed")


def _share_allowed(user_metadata) -> bool:  # noqa: ANN001
    """Return True when ``user_metadata.allow_share`` is explicitly True.

    Default is False — the D4 share endpoint never emits a URL for an
    account that has not actively turned share-out on. Used by
    ``/jobs/<id>/share`` to gate the JSON response.
    """
    if not isinstance(user_metadata, dict):
        return False
    value = user_metadata.get("allow_share")
    return isinstance(value, bool) and value is True


# The pLDDT spellings IN PREFERENCE ORDER, canonical first.
#
# ORDERED ON PURPOSE: ``metric_glossary.PLDDT_COLUMNS`` is a FROZENSET, and
# iterating a set to choose a quoted number is the same class of defect this
# whole function exists to fix -- the old code let dict order pick the metric
# and quoted an isoelectric point. A set would pick whichever
# spelling Python happened to hash first on a record carrying two.
#
# Held to PLDDT_COLUMNS as a SET by
# tests/test_esmfold2_reject_surfaces.py::test_the_plddt_preference_is_complete,
# so a tenth spelling added there cannot silently become unreachable here.
_PLDDT_PREFERENCE = (
    "pLDDT", "plddt", "mean_pLDDT", "mean_plddt", "plddt_mean",
    "complex_pLDDT", "complex_plddt", "complex_iplddt", "iplddt", "af2_plddt",
)


def _share_headline_metric(tool: str, preset, record) -> tuple[str, float] | None:
    """WHICH number the share text may quote, chosen DETERMINISTICALLY.

    ``(column, displayed value)``, or None when this tool has no column worth
    quoting.

    THE ORIGINAL RULE WAS "THE FIRST NUMERIC KEY IN ``scores``", AND IT QUOTED
    AN ISOELECTRIC POINT. ``tool_jobs.result`` is a ``jsonb`` column
    (supabase/migrations/0005_tool_jobs.sql:33) and Postgres normalises jsonb
    object keys by (length, bytewise), so the stored order is NOT the order
    ``tools/esmfold2_design/run_pipeline.py`` writes. For job 2b917b54's score
    keys that puts ``pI`` -- two characters -- first, every time, so main
    publishes "One design at pI 5.669." for that job TODAY: a solubility
    property, lower-is-better, announced as a score. (5.669, not the 11.955
    the same job quoted before #266 -- that PR fixed WHICH design is read, so
    a different design's pI is now first. Each number is true of its own
    moment; only this branch changes WHICH KEY is read at all.) Dict order is
    not a choice of metric; it is the absence of one.

    THE BAR COMES FIRST, AND A REVIEW OF THE FIRST REPAIR IS WHY. That version
    preferred the tool's registered ranking metric, which produced three
    defects at once. The reading this feeds is emitted ONLY when the run's bar
    was met (:func:`_top_score_for_share` returns None otherwise), so any
    number printed there is read as one that bar passed:

    * boltzgen quoted ``ipTM 0.410`` beside "meeting our quality bar", and
      ipTM is DELIBERATELY not a leg of boltzgen's bar (see GATE_COLUMNS:
      BoltzGen refolds the design alone, so its ipTM is not the cofold
      quantity 0.70 describes). A number excluded from the bar, stamped as
      clearing it.
    * rfantibody quoted ``ipAE``, which is LOWER-is-better, so the worse of
      two passing designs printed the bigger figure.
    * proteina quoted ``total_reward -0.183``, negative in real data and
      carrying no ``score_legends`` entry -- the map this chain consults for a
      direction and a band. (``metric_glossary`` DOES describe it and the
      tool's own results table renders it; an earlier draft said "no legend
      anywhere on the site", which is false. The point is that the CHAIN has
      no direction for it.) That REPLACED a readable ``af2_iptm 0.891``, i.e.
      the repair was worse than the bug for that tool.

    So: a leg of THIS RUN'S bar whose legend reads higher_is_better -- ONLY
    such a leg, with no fallback to a lower-is-better one. Every gating tool
    has at least one, and it is the only choice that keeps the number and the
    bar that licensed printing it about the same thing.

    Then, when no bar applies: the tool's ranking metric, but only if its
    REGISTERED DIRECTION is ``desc`` and it carries a ``score_legends`` entry
    -- the site must be able to explain a number it quotes. That admits bindcraft's ipTM and iggm's
    epitope_contacts and refuses proteina's total_reward.

    Then model confidence, over ``_PLDDT_PREFERENCE``. This arm is what gives
    proteina ``af2_plddt 88.5``, bounded and higher-is-better, instead of
    silence.

    Then NOTHING, for a tool with no bar, no ranking metric and no pLDDT.
    esmfold2-design in scFv mode used to land there, and no longer does: that
    mode has a bar as of 2026-09-14 (score_legends.MODE_GATE_COLUMNS), so the
    first arm above fires and quotes the CDR distogram proxy -- the first leg
    of that bar in reading order, and higher_is_better. It is a different
    QUANTITY from the ipTM a minibinder run quotes; both are legs of the bar
    the run was actually judged against, which is what this chain promises.
    The asymmetry that used to be here -- a number for one mode and silence
    for the other -- was the cost of a column whose legend could not be
    written per-mode, and the column split removed the cause.

    EVERY ARM FALLS THROUGH ON AN ABSENT VALUE, not just on an unset key. The
    first repair guarded the later arms on ``if not key``, so a tool whose
    registered metric was simply missing from the record short-circuited the
    whole chain and quoted nothing.

    ``normalize_candidate`` runs first because a root-level metric under
    another name -- iggm stores ``n_epitope_contacts`` for the declared
    ``epitope_contacts`` -- otherwise resolves to None here while the tool's
    own results table shows it.

    pLDDT is rescaled by ``plddt_on_100`` for the same reason it always was:
    the text is read with no page around it to give the scale.
    """
    record = _result_columns.normalize_candidate(record, tool)

    def _reading(col):
        # score_legends.raw_metric, NOT result_columns.candidate_metric, and
        # the difference is load-bearing. candidate_metric checks `scores`
        # then the root for ONE literal key; raw_metric resolves the SAME
        # aliases ``judge`` does, over those same two places. A boltz2 record
        # keyed `iptm` at the root judges "meets" through the alias and
        # resolved to None under candidate_metric, so the text went silent
        # about a design that clears the bar -- a table and a verdict
        # disagreeing about which cell they read, which is the exact defect
        # raw_metric was added for.
        #
        # AND THERE IS NO FALLBACK TO candidate_metric, because one stood here
        # and could not fire: every column appears in its own
        # ``_COLUMN_ALIASES`` entry (shared/score_legends.py::raw_metric iterates
        # ``_COLUMN_ALIASES.get(column, (column,))``, and a sweep of the whole
        # map found no column missing from its own tuple), so raw_metric
        # returning None means candidate_metric reads the same two places for
        # the same key and also finds nothing.
        value = score_legends.raw_metric(record, col)
        # A BOOL IS NOT A SCORE, and ``isinstance(True, int)`` is True, so the
        # numeric check below would have quoted "ipTM 1.000" for a stored
        # ``true``.
        if value is None or isinstance(value, bool):
            return None
        # AN INT STAYS AN INT. ``plddt_on_100`` hands back the ORIGINAL object
        # rather than its own float copy precisely so callers can format the
        # two differently (shared/metric_glossary.py::plddt_on_100 names this
        # caller's og:title as the reason), and a blanket ``float()`` here
        # undid that one line later: a stored int 88 printed "pLDDT 88.000"
        # where the results page prints "88". Coerce only what is not already
        # numeric, so a stored numeric string still reads.
        if not isinstance(value, (int, float)):
            try:
                value = float(value)
            except (TypeError, ValueError):
                return None
        # NaN AND INFINITY FORMAT AS WORDS. Probed through this route before
        # the guard: a stored NaN produced "ipTM nan" and an infinity
        # "ipTM inf", in text a person pastes somewhere. This
        # pipeline does produce NaN -- tools/esmfold2_design writes
        # ``float("nan")`` for the CDR proxy on every non-antibody design and
        # carries a ``_finite`` helper to strip it -- so the shape is real
        # even though the storage round-trip usually removes it.
        if not math.isfinite(value):
            return None
        if col in _metric_glossary.PLDDT_COLUMNS:
            value = _metric_glossary.plddt_on_100(value)
            if value is None or not math.isfinite(value):
                return None
        return (col, value)

    def _higher_is_better(col):
        legend = score_legends.get_legend(tool, col) or {}
        return legend.get("direction") == "higher_is_better"

    for col in score_legends.gate_columns(tool, preset):
        if _higher_is_better(col):
            chosen = _reading(col)
            if chosen is not None:
                return chosen

    key, direction = _result_columns.primary_metric_for(tool, preset)
    if key and direction == "desc" and score_legends.get_legend(tool, key):
        chosen = _reading(key)
        if chosen is not None:
            return chosen

    for col in _PLDDT_PREFERENCE:
        chosen = _reading(col)
        if chosen is not None:
            return chosen
    return None


def _top_score_for_share(job) -> str | None:  # noqa: ANN001
    """The reading the og:title may quote for a finished job, or None.

    RETURNS A BARE READING -- ``"ipTM 0.935"`` -- and never a sentence.
    ``_share_title`` composes the wording and states why it carries no ranking
    word; this function decides WHICH number may be read out and WHETHER any
    may be. The name still says "score" only because other files reference it.

    Returns None when the job has no candidate scores to surface (a failed
    run, a sequence-design tool, a job without a result yet), and ALSO
    whenever a bar applied to the run and this design was not SHOWN to meet
    it -- which covers a design that fell short AND one never measured
    against it. The caller composes ``og_title`` without the trailing
    score clause when this returns None.

    THE PICK IS DERIVED, NOT ``candidates[0]``. The stored order is the
    container's ranking key and not its bar: esmfold2-design job 2b917b54
    stores a pI 11.95 poly-Leu/Arg scaffold at ipTM 0.9556 ahead of a pI 5.67
    design at 0.9354 that clears the bar, so a blind read named the REJECT.
    Not its ipTM, which is what an earlier draft of this paragraph implied --
    the number quoted was chosen separately and was ``pI 11.955``; see
    :func:`_share_headline_metric`. Same mechanism the compare page uses
    (``shared.jobs.headline_candidate``), and the mode comes off the RESULT
    first with the stored preset only as a fallback
    (``score_legends.resolve_mode``).

    NOT AN AUTO-PUBLISHED CARD, stated because an earlier draft of this
    paragraph called it one. The string is a field of the ``/jobs/<id>/share``
    JSON and that route is ``@login_required``; ``templates/job_detail.html``
    defines no ``og_title`` block, so it is never rendered as a meta tag. It
    reaches the public only when the owner pastes it -- still a claim made in
    their name, which is why the rule below is strict. ``_share_title`` states
    the same reach at more length.

    AND WHEN NOTHING QUALIFIES, THERE IS NO NUMBER. A page can print a
    shortfall beside a figure; an og:title is read with no page around it and
    has nowhere to put one, so a design the bar rejects gets no clause rather
    than an unqualified boast. THIS IS WIDER THAN ONE TOOL and
    the widening is intended: any run of any gating tool whose every design
    fell short now shares a bare title where it used to publish the least-bad
    number. A tool that declares no bar is unaffected -- its records are
    ``unjudged``, which is not ``below`` -- and so is a run with one design
    that clears. Both halves are driven through this route by
    tests/test_esmfold2_reject_surfaces.py.

    ``candidate_records`` rather than ``result["candidates"]``: the
    designs-only pipelines (boltz2, af2, colabfold, esmfold, iggm, opendde and
    esmfold2-design's legacy rows) persist under ``designs``, and the old read
    saw nothing there, so every one of those jobs silently produced no clause.
    The legacy ``result["output"]`` wrapper is NOT part of that --
    ``ToolJob.from_row`` normalises it away (``_normalize_result_shape``,
    called from that classmethod -- cited by NAME because this file has
    already moved that line twice) before a job
    ever reaches this function, so both reads are flat by the time they get
    here.

    THAT WIDENING WAS NOT A PURE FIX, AND THIS DOCSTRING CLAIMED IT WAS.
    Reaching the ``designs`` shapes also reached shapes that are NOT ranked.
    An af2 ``batch`` result is one record per independently submitted sequence
    in submission order, so the widened read quoted "Top score plddt 55.000"
    -- the sequence the customer pasted first -- in a run whose other design
    scored 0.91. Probed through this route, not
    reasoned about. :func:`shared.jobs.supports_headline_claim` is the gate
    that restores the old answer for the unordered shapes while keeping the
    fix for the ``candidates`` array the container really does rank; see it
    for why the test is the SHAPE alone, and why a bar does not substitute for
    an order.
    """
    if getattr(job, "status", None) != "succeeded":
        return None
    result = getattr(job, "result", None)
    records = candidate_records(result)
    if not records:
        return None
    tool = getattr(job, "tool", None) or ""
    mode = score_legends.resolve_mode(
        tool, result, getattr(job, "preset", None)
    )
    # Before picking a design, ask whether this result can support a claim
    # about its "top" one at all. An unordered shape cannot, whatever its bar.
    if not supports_headline_claim(result, tool, mode):
        return None
    top, verdict = headline_candidate(records, tool, preset=mode)
    if top is None:
        return None
    # WHETHER A BAR APPLIED IS A PROPERTY OF THE RUN, NOT OF THE RECORD, and
    # the first repair got this wrong. It branched on the PICK'S VERDICT to
    # decide how strongly to word the claim, under a comment asserting that a
    # non-"meets" pick means no bar applied. It does not.
    # ``headline_candidate`` returns the first record not shown to fall short
    # and does not re-rank (shared/jobs.py::headline_candidate), so a REJECTED record 0
    # followed by an UNMEASURED record 1 yields "unjudged" with the bar very
    # much applied. Probed on pxdesign: rank0 ipTM 0.99 rejected on pLDDT,
    # rank1 ipTM 0.80 unmeasured, and it quoted ``ipTM 0.800`` -- a figure
    # from a design the run's own results page shows below one it dropped.
    #
    # So the bar decides whether there is a reading at all: when a bar applied
    # and this design was not SHOWN to meet it, there is nothing to quote. An
    # unmeasured design cannot be presented as clearing a bar, and quoting it
    # anyway puts a figure in the text while the bar may have dropped
    # something above it.
    # A FABRICATED RECORD IS NEVER QUOTED, whatever its bar. The smoke tier
    # invents deterministic scores when no model output exists, and ``judge``
    # marks that ``unusable`` -- but only AFTER an early return for a tool
    # with no gate columns, so a bindcraft/proteina/iggm stub comes back a
    # plain "unjudged" with an EMPTY unusable and sails past the bar guard
    # below. Probed: a bindcraft record carrying ``filter_status`` "stub
    # (smoke)" and ipTM 0.99 quoted ``ipTM 0.990``. The same stub on
    # pxdesign is caught, which is what made this look covered.
    #
    # PRE-EXISTING, not introduced here -- the old first-numeric-key rule
    # quoted the invented number too -- but this function is now where the
    # decision lives, and shared/exports.py already refuses to hand these
    # numbers over unmarked (``export_key``'s "stub (smoke)" provenance).
    if score_legends.is_fabricated(top):
        return None
    # ONE GUARD, NOT TWO. A separate ``verdict == "below" or verdict.unusable``
    # test stood above this and is gone because it could not change an
    # outcome: ``judge`` returns "below", or a non-empty ``unusable``, ONLY
    # when ``gate_columns`` is non-empty -- the same call ``bar_applied``
    # makes with the same mode -- so every record it caught is one this
    # already refuses. Probed across six tool/preset shapes: nothing fires the
    # old guard while ``bar_applied`` is False. Its comment described the dead
    # half as load-bearing.
    bar_applied = bool(score_legends.gate_columns(tool, mode))
    if bar_applied and verdict.verdict != "meets":
        return None
    chosen = _share_headline_metric(tool, mode, top)
    if chosen is None:
        return None
    col, val = chosen
    # A BARE READING, NOT A SENTENCE. `_share_title` owns the wording and
    # states why it carries no ranking word (#266); this function owns WHICH
    # number may be read out. Splitting them is what keeps the superlative
    # question and the metric question from being answered in one place by
    # one person's guess.
    #
    # THE GLOSSARY NAME, NOT THE STORAGE KEY. This string goes into an
    # og:title -- a compose box on someone else's site -- and the same
    # column's header on our own results table is the glossary label
    # (the ``th[data-col]`` header in templates/components/candidate_table.html,
    # which prints ``g.get('label', col)``). Printing the raw key
    # here made the two disagree: "CDR_iPTM_proxy 0.799" on the card against
    # "CDR distogram proxy" in the table. score_legends.label_and_unit is the
    # same splitter the bar sentences use, so a unit lands after the number
    # rather than stranded ahead of it.
    #
    # THREE COLUMNS MOVE, not one. Enumerated over every tool in
    # GATE_COLUMNS, MODE_GATE_COLUMNS, result_columns._TOOL_PRIMARY_METRIC
    # and _TOOL_RESULT_COLUMNS, against each arm of the chain above:
    # CDR_iPTM_proxy -> "CDR distogram proxy" (esmfold2-design scfv),
    # epitope_contacts -> "Epitope contacts" (iggm, the primary-metric arm)
    # and n_hotspot_contacts -> "Hotspot hits" (boltz2, reached only when its
    # ipTM and pLDDT are both unreadable). Every other reachable column is
    # ipTM or pLDDT, whose labels ARE their keys. The enumeration is pinned by
    # test_the_share_chain_can_reach_exactly_three_renamed_columns, and the
    # rendering by test_the_share_card_quotes_the_cdr_proxy_by_name, both in
    # tests/test_esmfold2_design_scfv_iptm_leg.py.
    #
    # The PRECISION stays .3f rather than the glossary format score_legends
    # ._reading uses: that would take pLDDT from 84.600 to 84.6 on every
    # boltzgen and rfantibody card, which is a different change and needs its
    # own reason.
    #
    # A GATE LEG COARSER THAN .3f IN THE GLOSSARY CAN THEREFORE PRINT BELOW
    # THE BAR the guard above says it met, because score_legends.shown_value
    # judges at the glossary precision. ipTM and CDR_iPTM_proxy are ".3f" and
    # cannot. pLDDT (".1f") can and does: on boltzgen and rfantibody a raw
    # 79.950 is judged at 80.0, so the verdict reads "Meets pLDDT 80" while
    # this line publishes "pLDDT 79.950". Measured by driving judge() with a
    # complete passing record for each tool; 79.940 is judged below, so the
    # window runs from 79.950 to the bar. Fixing it is the same deferred
    # change: this line reading format_value.
    #
    # ONLY TWO COARSE LEGS ARE EVEN REACHABLE HERE, which an earlier draft of
    # this paragraph got wrong by counting all seven coarse legs and offering
    # "pI 5.995 under a 6.0 bar" as the example. The loop above quotes a gate
    # leg only when _higher_is_better(col), so pI, ipAE, pAE, i_pAE and
    # refolding_rmsd -- every lower-is-better leg -- are skipped and can never
    # be the quoted column at all. Enumerated over GATE_COLUMNS and
    # MODE_GATE_COLUMNS: the legs this arm can quote are ipTM,
    # CDR_iPTM_proxy, pLDDT and n_hotspot_contacts, and of those only pLDDT
    # (boltz2, boltzgen, pxdesign, rfantibody, rfdiffusion) and
    # n_hotspot_contacts (".0f", boltz2, and only when ipTM and pLDDT are both
    # unreadable) are coarser than this line. epitope_contacts (".0f") is also
    # coarse and reachable, but through the primary-metric arm on iggm, which
    # declares no bar -- so it carries no "met the bar" claim to contradict.
    # Pinned by test_no_lower_is_better_leg_can_be_the_quoted_column.
    name, unit = score_legends.label_and_unit(col)
    shown = f"{val:.3f}" if isinstance(val, float) else f"{val}"
    return f"{name} {shown}{unit}"


def _parse_ts(value):  # noqa: ANN001
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _fmt_duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def design_progress(job) -> dict | None:  # noqa: ANN001
    """``{"done": M, "total": N}`` from the heartbeat, or ``None``.

    ``None`` for every case a caller must not render a bar for: a terminal
    job, a job whose ``inputs._progress`` is absent or not a dict, and one
    whose ``designs_total`` is missing, unparseable or not positive. A
    designer that writes no heartbeat therefore gets no bar rather than an
    empty one or a "0/0" (pinned by
    tests/test_binder_campaign.py::test_a_designer_that_writes_no_progress_gets_no_bar).
    ``done`` is clamped into ``[0, total]`` because the heartbeat and the
    terminal write race on the last design.

    Shared by the jobs table and the campaign page so one heartbeat shape is
    read in one place.
    """
    inputs = getattr(job, "inputs", None)
    prog = inputs.get("_progress") if isinstance(inputs, dict) else None
    if getattr(job, "status", None) not in ("pending", "running"):
        return None
    if not isinstance(prog, dict):
        return None
    try:
        total = int(prog.get("designs_total"))
        done = int(prog.get("designs_completed") or 0)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    return {"done": max(0, min(done, total)), "total": total}


def job_runtime(job, now: datetime) -> str | None:  # noqa: ANN001
    """How long the job has been running, formatted, or ``None``.

    ``now - started_at`` while running and ``completed_at - started_at`` once
    terminal; ``None`` for a pending job, a missing timestamp or a completion
    that precedes its start. Shared by the jobs table and the campaign page.
    """
    status = getattr(job, "status", None)
    started = _parse_ts(getattr(job, "started_at", None))
    end = now if status == "running" else _parse_ts(getattr(job, "completed_at", None))
    if started and end and status != "pending" and end >= started:
        return _fmt_duration((end - started).total_seconds())
    return None


def _jobs_table_cells(jobs, user_id: str, now: datetime) -> dict:  # noqa: ANN001
    """``{job.id: {runtime, spend, spend_note, progress}}`` for the jobs table.

    ``None`` renders as a dash, so a row whose fields cannot be read shows
    dashes and stays in the table.
    ``runtime`` is ``now - started_at`` while running and
    ``completed_at - started_at`` once terminal. ``spend`` is the ledger's
    net for the job's ``inputs._wallet.hold_tx_id``
    (``shared.wallet.job_spend_by_hold``). ``progress`` is set only for a
    pending or running job whose heartbeat ``inputs._progress`` carries a
    positive ``designs_total``.
    """
    from shared.compute_campaigns import display_cost_usd, display_record_usd  # noqa: PLC0415
    from shared.jobs import _REFUNDED_FAILURE_CLASSES  # noqa: PLC0415
    from shared.wallet import job_spend_by_hold  # noqa: PLC0415

    def _inputs(job):  # noqa: ANN001, ANN202
        inputs = getattr(job, "inputs", None)
        return inputs if isinstance(inputs, dict) else {}

    def _hold_id(job):  # noqa: ANN001, ANN202
        wallet = _inputs(job).get("_wallet")
        hold = wallet.get("hold_tx_id") if isinstance(wallet, dict) else None
        return str(hold) if isinstance(hold, (str, int)) and hold else None

    holds = [h for h in map(_hold_id, jobs) if h]
    spend = job_spend_by_hold(user_id, holds) if holds else {}
    cells = {}
    for job in jobs:
        runtime = job_runtime(job, now)

        spend_text = spend_note = None
        ledger = spend.get(_hold_id(job)) if _hold_id(job) else None
        if ledger is not None:
            usd = max(ledger["usd"], 0)
            wallet = _inputs(job).get("_wallet")
            live = isinstance(wallet, dict) and wallet.get("live") is True
            # Settled, or taken so far by a live run: rendered as the wallet
            # page renders a ledger row (templates/wallet/transactions.html,
            # display_record_usd). Reserved: round up, as the unsettled line
            # on the failed-run page does.
            spend_text = (
                display_record_usd(usd) if ledger["settled"] or live
                else "$" + display_cost_usd(usd)
            )
            if not ledger["settled"]:
                spend_note = "so far" if live else "reserved"
            elif (getattr(job, "failure_class", None) in _REFUNDED_FAILURE_CLASSES
                  and usd == 0):
                # A released hold nets zero. A refunded class that still nets
                # above zero means a charge stood before the release, which
                # returns nothing once the hold has a child
                # (supabase/migrations/0018_wallet_rpcs.sql, release_hold), so
                # the figure is a charge and gets no note.
                spend_note = "not charged"

        progress = design_progress(job)

        cells[getattr(job, "id", None)] = {
            "runtime": runtime,
            "spend": spend_text,
            "spend_note": spend_note,
            "progress": progress,
        }
    return cells


_JOBS_FILTER_ARGS = ("campaign", "tool", "status", "from", "to", "q")


def _jobs_filters(args) -> tuple[dict, dict]:  # noqa: ANN001
    """``(echo, query_kwargs)`` for the /jobs filters in ``args``.

    ``echo`` holds the non-empty raw values, for the form and the pager links.
    ``query_kwargs`` are :func:`list_jobs_paginated` keywords. ``from`` and
    ``to`` are ``YYYY-MM-DD`` days in UTC, both inclusive; an unparseable day
    or an unknown status is dropped rather than refused.
    """
    from shared.jobs import VALID_STATUSES  # noqa: PLC0415

    echo = {k: v.strip() for k in _JOBS_FILTER_ARGS
            if (v := args.get(k)) is not None and v.strip()}
    kwargs: dict = {}
    # C4 — ``?campaign=__uncategorized__`` selects the rows where
    # campaign_label IS NULL. Missing means "all rows".
    campaign = echo.get("campaign")
    if campaign is not None:
        kwargs["campaign_label"] = "" if campaign == "__uncategorized__" else campaign
    if echo.get("tool"):
        kwargs["tool"] = echo["tool"]
    if echo.get("status") in VALID_STATUSES:
        kwargs["status"] = echo["status"]
    else:
        echo.pop("status", None)
    for key, kwarg, shift in (("from", "created_from", 0), ("to", "created_before", 1)):
        try:
            day = datetime.strptime(echo.get(key, ""), "%Y-%m-%d").date()
            day += timedelta(days=shift)  # 9999-12-31 + 1 raises OverflowError
        except (ValueError, OverflowError):
            echo.pop(key, None)
            continue
        kwargs[kwarg] = day.isoformat() + "T00:00:00+00:00"
    if echo.get("q"):
        kwargs["q"] = echo["q"]
    return echo, kwargs


@jobs_bp.route("/jobs", methods=["GET"])
@login_required
def jobs_list():
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    page_size = 25
    filters, filter_kwargs = _jobs_filters(request.args)
    raw_campaign = filters.get("campaign")
    jobs, total = list_jobs_paginated(
        ctx.user_id,
        page=page,
        page_size=page_size,
        **filter_kwargs,
    )
    total_pages = max(1, (total + page_size - 1) // page_size)
    if page > total_pages:
        return redirect(url_for("jobs.jobs_list", page=total_pages, **filters))
    # Group rows by campaign_label for the per-campaign h3 headers.
    # Uncategorized rows sort last. Preserves the newest-first order
    # within each group since list_jobs_paginated already ordered by
    # created_at DESC.
    groups: dict[str, list] = {}
    for j in jobs:
        key = j.campaign_label or "__uncategorized__"
        groups.setdefault(key, []).append(j)
    campaign_groups = []
    for key in sorted(
        (k for k in groups if k != "__uncategorized__"),
        key=str.lower,
    ):
        campaign_groups.append({"label": key, "jobs": groups[key]})
    if "__uncategorized__" in groups:
        campaign_groups.append({
            "label": None, "jobs": groups["__uncategorized__"]
        })
    all_campaign_labels = list_campaign_labels_for_user(ctx.user_id)
    return render_template(
        "jobs_list.html",
        jobs=jobs,
        cells=_jobs_table_cells(jobs, ctx.user_id, datetime.now(timezone.utc)),
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
        campaign_groups=campaign_groups,
        all_campaign_labels=all_campaign_labels,
        selected_campaign=raw_campaign,
        filters=filters,
        tool_choices=sorted(
            ((a.slug, a.label) for a in tool_base.all_adapters()),
            key=lambda t: t[1].lower(),
        ),
        status_choices=("pending", "running", "succeeded", "failed",
                        "timeout", "cancelled"),
    )


_HISTORY_CSV_MAX_ROWS = 2000


@jobs_bp.route("/jobs/export.csv", methods=["GET"])
@login_required
def jobs_history_csv():
    """The /jobs list, with the same filters, as CSV.

    One row per run, newest first, up to ``_HISTORY_CSV_MAX_ROWS``. No money
    column: cost stays on screen (Leo, 2026-11-16).
    """
    from shared.jobs import candidate_records  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    _, filter_kwargs = _jobs_filters(request.args)
    page_size = 100
    rows: list = []
    page = 1
    first_total = None
    while len(rows) < _HISTORY_CSV_MAX_ROWS:
        try:
            batch, total = list_jobs_paginated(
                ctx.user_id, page=page, page_size=page_size,
                raise_errors=True, **filter_kwargs,
            )
        except Exception:  # noqa: BLE001 - a failed read
            batch, total = None, 0
        if batch is None or (not batch and rows):
            # A failed read, or a later page that came back empty: a file
            # cut short here would pass for the whole history.
            return Response("Could not read every run. Try again.", status=503,
                            mimetype="text/plain")
        if first_total is None:
            first_total = total
        rows.extend(batch)
        if not batch or page * page_size >= total:
            break
        page += 1
    rows = rows[:_HISTORY_CSV_MAX_ROWS]

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["submitted_utc", "completed_utc", "job_id", "tool",
                     "preset", "status", "group", "designs", "url"])
    for job in rows:
        succeeded = job.status == "succeeded"
        writer.writerow([_csv_text(v) for v in (
            job.created_at or "",
            job.completed_at or "",
            job.id,
            job.tool or "",
            job.preset or "",
            job.status or "",
            job.campaign_label or "",
            len(candidate_records(job.result)) if succeeded else "",
            url_for("jobs.job_detail", job_id=job.id, _external=True),
        )])
    if (first_total or 0) > len(rows):
        writer.writerow([f"# truncated: the newest {len(rows)} of {first_total} "
                         "runs. Narrow the filters to export the rest."])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="run-history.csv"'},
    )


def _csv_text(value):  # noqa: ANN001, ANN202
    """Neutralize spreadsheet formula leaders via the canonical CSV helper."""
    from shared.exports import _csv_safe_cell  # noqa: PLC0415

    return _csv_safe_cell(value)


@jobs_bp.route("/jobs/compare", methods=["GET"])
@login_required
def jobs_compare():
    """Wave 3B cross-run compare: render selected jobs side-by-side.

    Accepts ``ids=a,b,c`` or repeated ``ids=a&ids=b``. Owner-scoped.
    """
    # local import avoids cycle
    from shared.jobs import (
        candidate_records,
        headline_candidate,
        list_jobs_by_ids,
    )
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    raw = request.args.getlist("ids")
    if len(raw) == 1 and "," in raw[0]:
        raw = [x.strip() for x in raw[0].split(",") if x.strip()]
    raw = [x for x in raw if x]
    if len(raw) < 2:
        return redirect(url_for("jobs.jobs_list"))
    # Bumped from 6 to 10 so a C3 "Re-fold top 10" lands cleanly in
    # a single comparison view.
    jobs = list_jobs_by_ids(ctx.user_id, raw[:10])
    columns = []
    for j in jobs:
        adapter = tool_base.get(j.tool)
        # THE HEADLINE IS DERIVED HERE, not taken as candidates[0]. A compare
        # screen exists to rank, so it is the worst page on the site to lead
        # with a design the tool's own bar rejects -- and the stored order is
        # the container's ranking key, which is not its bar. See
        # shared.jobs.headline_candidate.
        #
        # The mode comes off the RESULT first and the stored preset only as a
        # fallback, which is the order templates/tools/esmfold2_design_results
        # resolves it in. Reading job.preset alone reads the other way round
        # from every other surface: the stored preset can be the default
        # string while the result records what the run actually did.
        #
        # THIS EXPRESSION WAS WRITTEN INLINE HERE FIRST and is now
        # score_legends.resolve_mode, which every surface in this class calls.
        # Same answer for every tool -- the added guard only stops a tool-blind
        # is_antibody read reaching a tool that is not moded, and `mode` here
        # equalled `j.preset` for those anyway.
        #
        # NO ``supports_headline_claim`` HERE, unlike _top_score_for_share
        # above and shared/email.py::_top_candidate_summary. That gate refuses
        # a result whose order nothing produced, because those two surfaces
        # make a SINGULAR claim and publish the pick alone. This page makes no
        # superlative claim about ``top`` -- the row is labelled "Design", the
        # star says "the design this run leads with", and the runner-up is
        # printed with its own numbers in the same panel -- and gating here
        # would empty the shared-metrics table for EVERY column and blame a
        # schema difference that does not exist. The reasoning, the
        # measurement and the condition that would reverse it are in
        # tests/test_jobs_compare_headline.py::TestARecoveredColumnIsNotGated.
        records = candidate_records(j.result)
        mode = score_legends.resolve_mode(j.tool or "", j.result, j.preset)
        top, top_verdict = headline_candidate(records, j.tool, preset=mode)
        # Its POSITION in the stored order, so the page can say "row 7 of 12"
        # rather than a bare "not rank 1" pointing at a row the 3-row table
        # above does not show. Identity, not equality: two designs can carry
        # equal dicts.
        top_index = next(
            (i for i, r in enumerate(records) if r is top), None
        )
        columns.append({
            "job": j,
            "tool_label": adapter.label if adapter else j.tool,
            # candidate_records, not result["candidates"]: it reads the
            # designs[] shape too and unwraps the legacy result["output"]
            # nesting, so the template and the headline above cannot end up
            # describing two different lists.
            "candidates": records,
            "mode": mode,
            "top": top,
            "top_index": top_index,
            "top_verdict": top_verdict,
            # Heading only: "Top candidates" over a list nothing ranked is the
            # superlative TestARecoveredColumnIsNotGated leaves to this key.
            "ranked": supports_headline_claim(j.result, j.tool, mode),
        })
    return render_template("jobs_compare.html", columns=columns)

@jobs_bp.route("/jobs/<job_id>", methods=["GET"])
@login_required
def job_detail(job_id: str):
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404
    # The reason a failed lab handoff carries, read from the query string.
    # Whitelisted so an unknown or crafted value renders nothing at all rather
    # than an empty alert -- the wording both sibling routes use. It does NOT
    # stop a hand-pasted WHITELISTED value from rendering the full banner; that
    # is true of all three pages and is what this suite's per-reason render
    # tests drive.
    handoff = (request.args.get("handoff") or "").strip()
    if handoff not in JOB_HANDOFF_REASONS:
        handoff = ""
    adapter = tool_base.get(job.tool)
    preset_obj = adapter.preset_for(job.preset) if adapter else None

    # Phase 4 cross-tool handoff: only offer the buttons when the
    # source job staged a reusable PDB (has _pdb_storage_path) and
    # finished successfully. Skip the current tool — "send to self"
    # is what Clone is for. Skip any adapter whose input contract is
    # not PDB-based — e.g. D2 AF2, which takes FASTA. The generic
    # ``from_job`` flow only ports a PDB reuse token + chain +
    # hotspots; offering AF2 as a handoff target would drop the user
    # on a form that cannot consume the handoff (Codex P2).
    #
    # esmfold2-design joined this set 2026-11-13 on Leo's ruling, for the
    # same reason rather than a different one: it designs binders against a
    # target, so it is in TARGET_DESIGN_CATEGORY and the band predicate below
    # keeps it -- but it names its target as a sequence, not a structure.
    # Its form offers only a built-in preset or a pasted sequence
    # (templates/tools/esmfold2_design_form.html, the target_mode
    # radio pair over target_name/target_sequence), and its validate reads
    # only those three TARGET fields
    # (tools/esmfold2_design/__init__.py:133-154; its other reads are all
    # non-target ones).
    # Neither mentions target_chain, hotspot_residues or the pdb_source token
    # that blueprints/tools.py::tool_form writes for a ``from_job``
    # request, so the handoff landed on a form that silently dropped all
    # three.
    NON_PDB_INPUT_TOOLS = frozenset({"af2", "esmfold2-design"})
    send_target_tools: list[dict] = []
    if (
        job.status == "succeeded"
        and (job.inputs or {}).get("_pdb_storage_path")
    ):
        for other in tool_base.all_adapters():
            if other.slug == job.tool:
                continue
            if other.slug in NON_PDB_INPUT_TOOLS:
                continue
            # APPLICABILITY, added 2026-11-11 on Leo's ruling. The handoff
            # ports a target structure plus its chain and hotspots, so the
            # only tools it can usefully land on are the ones that DESIGN
            # against a target. Every adapter used to be offered, which put
            # the five tools that consume a finished design rather than a
            # target -- colabfold, esmfold, boltz2, opendde, mpnn -- in this
            # list as well, where they duplicated the second-opinion fold
            # panel that sits directly above on the same page
            # (shared/refold.py::DESTINATION_TOOLS is three of those five).
            # The predicate reads the catalog band, not a list kept here;
            # see shared/tools_catalog.py::designs_against_a_target.
            if not designs_against_a_target(other.slug):
                continue
            if not tool_enabled(other.slug):
                continue
            send_target_tools.append({
                "slug": other.slug,
                "label": other.label,
                "url": url_for(
                    "tools.tool_form", tool=other.slug, from_job=job.id
                ),
            })

    # D4 — share button gating. Only resolve user_metadata for the
    # terminal-success branch where the share button could render;
    # the admin.list_users round-trip is wasted on pending/running.
    share_allowed = False
    if job.status == "succeeded":
        from shared.jobs import resolve_user_email_and_meta  # noqa: PLC0415
        _email, user_meta = resolve_user_email_and_meta(ctx.user_id)
        share_allowed = _share_allowed(user_meta)

    # D5 — per-design cofold scores, carried back onto a source job's own
    # table. Only rfd4 consumes them today: it is the one enabled tool whose
    # designs arrive with no number of their own, so its score comes entirely
    # from the Boltz-2 refolds the customer spawns below.
    #
    # ``succeeded`` only, because that is the only source state a refold can
    # exist for: ``job_refold`` below refuses a source job in any other
    # status. ``ctx.user_id`` is both the viewer and the owner here -- this
    # route is @login_required and ``get_job`` above 404s a job this user does
    # not own, so there is no shared-viewer id to confuse it with, and the
    # scores cannot reach a page belonging to anyone else.
    refold_scores = (
        cofold_scores_for_source(ctx.user_id, job.id)
        if job.tool == "rfd4" and job.status == "succeeded"
        else {}
    )

    # The measured surface figure is NOT computed here. It is fetched on
    # request, one design at a time, by ``job_candidate_surface`` below -- see
    # shared/design_quality.py for the measurements that ruled out both a
    # column and a page-load figure. A page nobody expands pays nothing.

    return render_template(
        "job_detail.html",
        job=job,
        tool_label=adapter.label if adapter else job.tool,
        tool_results_partial=(
            adapter.results_partial
            if adapter and adapter.results_partial
            else "tools/_default_results.html"
        ),
        is_long_running=bool(preset_obj and preset_obj.long_running),
        user_email=session.get("user_email") or "",
        send_target_tools=send_target_tools,
        share_allowed=share_allowed,
        handoff=handoff,
        scale_up=scale_up_quote(ctx.user_id, job),
        failure_money=_failure_money(ctx.user_id, job),
        # The /jobs Spend cell for this one row, so the two cannot differ.
        cost_cell=_jobs_table_cells([job], ctx.user_id, datetime.now(timezone.utc)).get(job.id, {}),
        preflight=job_preflight_for_display(job.inputs),
        run_notices=run_notices(job),
        stopped_for_balance=stopped_for_balance(job),
        kept_designs=kept_designs(job),
        refold_scores=refold_scores,
    )


def _failure_money(user_id: str, job) -> "str | None":  # noqa: ANN001
    """The refund sentence for a failed or timed-out job, read from the ledger.

    None when the job did not fail, carried no wallet hold, or the ledger
    lookup (``shared.wallet.job_spend_by_hold``) returned nothing usable, so
    the page says nothing about money rather than guessing.
    """
    if getattr(job, "status", None) not in ("failed", "timeout"):
        return None
    wallet = (getattr(job, "inputs", None) or {}).get("_wallet")
    hold = wallet.get("hold_tx_id") if isinstance(wallet, dict) else None
    if not hold:
        return None
    from shared.compute_campaigns import display_cost_usd, display_record_usd as _usd  # noqa: PLC0415
    from shared.wallet import job_spend_by_hold  # noqa: PLC0415

    ledger = job_spend_by_hold(user_id, [str(hold)]).get(str(hold))
    if ledger is None:
        return None

    live = wallet.get("live") is True
    usd = max(ledger["usd"], 0)
    held = (ledger.get("taken") if live else ledger.get("held")) or 0
    if not ledger["settled"]:
        if live:
            return f"{_usd(usd)} has been taken for this run so far; it has not been settled yet."
        return f"${display_cost_usd(usd)} is still on hold for this run and has not been settled yet."
    pot = f"{_usd(held)} taken while this run went" if live else f"{_usd(held)} hold"
    if usd == 0:
        if held > 0:
            return f"The {pot} was returned to your wallet in full. You were not charged for this run."
        return "You were not charged for this run."
    if _usd(held) != _usd(usd) and held > usd:
        return (f"You were charged {_usd(usd)} for the GPU time this run used. "
                f"The rest of the {pot} was returned to your wallet.")
    return f"You were charged {_usd(usd)} for the GPU time this run used."


def _scale_up_target_id(user_id: str, job) -> "str | None":  # noqa: ANN001
    """A target made from ``job``'s staged PDB, or None to fall back to an upload."""
    from io import BytesIO  # noqa: PLC0415

    from werkzeug.datastructures import FileStorage  # noqa: PLC0415

    from shared.pdb_intake import resolve_target_upload  # noqa: PLC0415
    from shared.storage import download_input  # noqa: PLC0415
    from shared.targets import create_target, find_target_by_sha256  # noqa: PLC0415

    inputs = job.inputs or {}
    path = inputs.get("_pdb_storage_path")
    if not path:
        return None
    try:
        data = download_input(path)
    except StorageError:
        return None
    raw_name = str(inputs.get("_pdb_filename") or "target")
    if str(path).lower().endswith((".cif", ".mmcif")) or b"_atom_site." in data[:4096]:
        filename = raw_name if raw_name.lower().endswith((".cif", ".mmcif")) else (
            raw_name.rsplit(".", 1)[0] + ".cif"
        )
    else:
        filename = raw_name.rsplit(".", 1)[0] + ".pdb"
    chain = str(inputs.get("target_chain") or "").strip()
    upload, _err = resolve_target_upload(
        FileStorage(stream=BytesIO(data), filename=filename), target_chain=chain,
    )
    if upload is None:
        return None
    existing = find_target_by_sha256(user_id, upload.sha256)
    if existing is not None:
        return existing.id
    try:
        target = create_target(
            user_id=user_id, upload=upload, target_chain=chain or None,
            source="scale_up",
        )
    except StorageError:
        return None
    return target.id if target is not None else None


@jobs_bp.route("/jobs/<job_id>/scale-up", methods=["POST"])
@login_required
def job_scale_up(job_id: str):
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404
    offer = scale_up_quote(ctx.user_id, job)
    if offer is None:
        return redirect(url_for("jobs.job_detail", job_id=job.id))

    from shared.events import EVENTS, emit, log_event  # noqa: PLC0415
    props = {
        "tool": offer.tool,
        "count": offer.count,
        "route": offer.route,
        "source_job_id": job.id,
    }
    emit(EVENTS.SCALE_UP_CLICK, user_id=ctx.user_id, properties=props)
    log_event(
        event_type=EVENTS.SCALE_UP_CLICK,
        user_id=ctx.user_id,
        path=request.path,
        props=props,
    )

    if offer.route == "resample":
        # Fold -> MPNN. The form prefills from the predicted structure; the
        # PDB itself is staged at submit time from the resample token.
        return redirect(url_for(
            "tools.tool_form", tool=offer.tool, resample_from=job.id,
        ))
    if offer.route == "clone":
        return redirect(url_for(
            "tools.tool_form", tool=job.tool, clone_from=job.id,
        ))
    if offer.route == "single":
        return redirect(url_for(
            "tools.tool_form", tool=job.tool, clone_from=job.id,
            scale_to=offer.count,
        ))
    return redirect(url_for(
        "campaigns.compute_campaign_new",
        target_id=_scale_up_target_id(ctx.user_id, job),
        source_job=job.id,
    ))

def _progress_one_count(progress) -> dict:
    """A copy of a heartbeat ``_progress`` with the design count taken out of
    ``stage``.

    The stage string is written by the tool container, outside this repo for
    BindCraft, and QA 2026-10-01 F-16 saw it carry the count on the live page
    ("Running BindCraft - 0/2 designs") beside the page's own
    ``designs_completed`` of ``designs_total``: two counts that could
    disagree. An ``N/M`` is
    removed when ``M`` equals ``designs_total``, with a trailing "design(s)"
    and the separator before it. Without a positive ``designs_total`` the
    page prints no ``M`` and the stage is left as written.
    """
    if not isinstance(progress, dict):
        return {}
    out = dict(progress)
    stage = out.get("stage")
    try:
        total = int(out.get("designs_total"))
    except (TypeError, ValueError):
        total = 0
    if isinstance(stage, str) and total > 0:
        out["stage"] = re.sub(
            rf"\s*[-\u2013\u2014:,]?\s*\(?\b\d+\s*/\s*{total}\b\)?(?:\s+designs?\b)?",
            "",
            stage,
        ).strip(" -\u2013\u2014:,")
    return out


def _persist_timeout_gpu_seconds(
    job_id: str,
    *,
    current_gpu_seconds: object,
    poll_gpu_seconds: object,
) -> None:
    """Best-effort monotonic persist of timeout-reported GPU seconds before settlement."""
    from shared.jobs import persist_timeout_gpu_seconds  # noqa: PLC0415

    persist_timeout_gpu_seconds(
        job_id,
        current_gpu_seconds=current_gpu_seconds,
        poll_gpu_seconds=poll_gpu_seconds,
    )


def settle_from_poll(job, poll: dict, *, inline_only: bool = False) -> bool:
    """Apply one Modal poll to a pending or running job.

    Returns True when a branch wrote to the row, so the caller re-reads it.
    Callers: ``job_status`` below (the open job page) and
    ``cron/tick_campaigns.py::collect_finished_jobs`` (every tick, for a run
    nobody is watching).

    ``inline_only`` skips a ``failed`` poll that carries no ``error_bucket``,
    the same rule and for the same reason as
    ``shared/compute_campaigns.py::reconcile_campaign_children``: a pipeline
    that reports through the terminal webhook reads ``failed`` here with no
    inline payload (gpu/modal_client.py::_interpret_pipeline_return, the
    ``smoke_result`` missing branch).
    """
    if poll["status"] == "succeeded":
        complete_job(
            job.id,
            terminal_status="succeeded",
            result=poll["result"] or {},
            gpu_seconds_used=poll.get("gpu_seconds_used"),
        )
        return True
    elif poll["status"] == "failed" and (poll.get("error_bucket") or not inline_only):
        complete_job(
            job.id,
            terminal_status="failed",
            # The pipeline's own bucket when it reported one. It decides
            # the failure_class and so whether the wallet hold is settled
            # or released (shared/jobs.py::classify_terminal_state ->
            # _BILLED_FAILURE_CLASSES / _REFUNDED_FAILURE_CLASSES), and
            # a tool that returns its terminal payload inline as
            # smoke_result rather than through /webhooks/modal can reach
            # the classifier only through this function. "pipeline" stays
            # the fallback for a failed poll carrying no payload at all
            # (webhook-delivery failure, nonzero exit with no
            # smoke_result) -- gpu/modal_client.py::_interpret_pipeline_return.
            error={
                "bucket": poll.get("error_bucket") or "pipeline",
                "detail": poll.get("error") or "",
            },
            gpu_seconds_used=poll.get("gpu_seconds_used"),
        )
        return True
    elif poll["status"] == "timeout":
        # Modal recorded a container timeout for this FunctionCall, so it
        # will never return: terminal, and nothing is gained by waiting for
        # the 6h stuck-job sweeper to say the same thing.
        #
        # Routed through timeout_stuck_job rather than
        # complete_job(terminal_status="timeout") so it keeps the sweeper's
        # recovery gate: a run that finished every design and uploaded its
        # outputs before the container clock ran out is finalised as
        # SUCCEEDED off Storage + the heartbeat snapshot
        # (shared/job_recovery.py::recover_stuck_job_result), not refunded
        # with its results discarded. Only when nothing is recoverable does
        # it mark_timeout + keep + settle, which releases the hold in
        # full when the run delivered nothing
        # (status="timeout" with no kept designs ->
        # failure_class="no_progress_timeout" ->
        # shared/jobs.py::_REFUNDED_FAILURE_CLASSES) and charges the GPU
        # when it did (-> "timeout_with_delivery", which is in
        # shared/jobs.py::_BILLED_FAILURE_CLASSES).
        #
        # probe_modal=False: we just polled Modal above and got a terminal
        # container timeout, so recovery's own Modal probe would re-raise
        # the same error and reach the same "unknown" verdict -- while
        # spending a SECOND bounded 90 s call in this request. Two stacked
        # hops is 180 s, past gunicorn's 120 s worker watchdog
        # (gunicorn.conf.py::timeout). Pinned by
        # tests/test_modal_function_timeout.py.
        _persist_timeout_gpu_seconds(
            job.id,
            current_gpu_seconds=getattr(job, "gpu_seconds_used", None),
            poll_gpu_seconds=poll.get("gpu_seconds_used"),
        )
        timeout_stuck_job(job.id, probe_modal=False)
        return True
    elif poll["status"] == "running" and job.status == "pending":
        mark_running(job.id)
        return True
    # poll["status"] == "error" is deliberately NOT terminalised: it is the
    # bucket for an unreachable or wedged Modal API call (including our own
    # ModalCallTimeout), which says nothing about whether the GPU run
    # stopped. Terminalising here would refund and close a job still
    # burning GPU. The next poll, the terminal webhook, or the stuck-job
    # sweeper resolves it.
    return False


@jobs_bp.route("/jobs/<job_id>/status.json", methods=["GET"])
@login_required
def job_status(job_id: str):
    ctx = load_user_context()
    if ctx is None:
        return jsonify({"error": "unauthenticated"}), 401
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return jsonify({"error": "not_found"}), 404

    # If the job still thinks it is pending/running, poll Modal once
    # so terminal transitions are detected even when the webhook
    # callback has not fired (e.g. inline smoke-tier returns).
    if job.status in ("pending", "running") and job.modal_function_call_id:
        poll = current_app.modal_client.poll(job.modal_function_call_id)
        if settle_from_poll(job, poll):
            job = get_job(job_id, user_id=ctx.user_id)

    inputs = job.inputs or {}
    partials = inputs.get("_partial_candidates") or []
    if not isinstance(partials, list):
        partials = []
    # Live count, derived from each partial's own measurements. This used to
    # read the streamed ``filter_status`` and match it against the single
    # string "pass", which undercounted every tool with a different vocabulary
    # ("strict_pass") on top of being a stored verdict.
    #
    # None MEANS "CANNOT SAY YET", AND IT IS NOT THE SAME AS ZERO. A streamed
    # partial is not a finished candidate. The limit is what each CONTAINER
    # chooses to put in its heartbeat, not the webhook schema: boltzgen builds
    # its new_candidate from ipTM, pLDDT and i_pae alone, so the refolding RMSD
    # its bar needs never arrives (the refold runs at the end anyway), and
    # rfantibody sends no global pAE. webhooks/modal._sanitize_candidate does
    # have an ``rmsd`` field; nothing fills it for boltzgen, and
    # _COLUMN_ALIASES does not treat it as a refolding RMSD, because RMSD means
    # a different comparison for bindcraft. Reporting 0 here would assert that
    # nothing met the bar, which is a claim the run has not made; the template
    # omits the clause entirely on None.
    #
    # ``bar_is_answerable`` rather than "some partial is not unjudged": the
    # second predicate shipped once and was wrong for exactly these two tools,
    # because one partial short on a leg that DOES stream flips the set out of
    # all-unjudged and pins the counter at a 0 it can never leave.
    rows = [c for c in partials if isinstance(c, dict)]
    if not score_legends.tool_has_bar(job.tool):
        # No bar to meet, so this is a delivered count and the template says
        # so. It must NOT be described as meeting a bar: esmfold2-design reads
        # no bar here, and its own worked example turns on a design that folds
        # beautifully and must not be ordered.
        #
        # NO MODE IS PASSED HERE AND THAT IS NOT AN OVERSIGHT. This endpoint
        # is usually polled while the job is still running, when
        # ``job.result`` is None and ``resolve_mode`` has nothing to read.
        # That half is CONTINGENT, not guaranteed -- this endpoint has no
        # terminal-status guard and settles the job in the same request, so a
        # poll can reach here with a result populated. The half that actually
        # settles it is next: the streamed partials
        # carry no pI at all, so the minibinder bar could not be answered even
        # with the mode in hand (``bar_is_answerable`` takes no preset for the
        # same reason). The template branches on ``has_bar`` and prints no
        # line for this count, where a bar tool gets "... meeting the quality
        # bar so far" (templates/job_detail.html renderSummary), so the live
        # line never presents a delivered count AS a count of keepers.
        passed = len(rows)
    elif score_legends.bar_is_answerable(job.tool, rows):
        passed = sum(
            1 for c in rows
            if score_legends.judge(job.tool, c).verdict == "meets"
        )
    else:
        passed = None

    # The live table's quality cell is derived HERE and not in the browser, so
    # there is exactly one implementation of the bar. Shallow copies: the
    # partials belong to job.inputs and this is a read path.
    live = []
    for cand in partials:
        if not isinstance(cand, dict):
            live.append(cand)
            continue
        verdict = score_legends.judge(job.tool, cand)
        row = dict(cand)
        row["bar_verdict"] = verdict.verdict
        row["bar_text"] = score_legends.verdict_text(job.tool, verdict)
        live.append(row)
    return jsonify(
        {
            "id": job.id,
            "status": job.status,
            "tool": job.tool,
            "preset": job.preset,
            "progress": _progress_one_count(inputs.get("_progress")),
            "partial_candidates": live,
            "passed_count": passed,
            # Whether that number is "met the bar" or just "delivered".
            "has_bar": score_legends.tool_has_bar(job.tool),
            "gpu_seconds_used": job.gpu_seconds_used,
            "started_at": getattr(job, "started_at", None),
        }
    )

def _refold_hotspot_ints(raw) -> list:
    """Coerce a source job's ``hotspot_residues`` to ``list[int]``, never raising.

    Boltz-2 hotspots are 1-indexed SEQUENCE positions, so the chain a source
    hotspot named cannot be carried across anyway — the number is all that
    survives the hop, and dropping the prefix here is a conversion, not a loss
    this function is hiding.

    The comment this replaces said "SOURCE_TOOLS all persist hotspot_residues
    as list[int]" and then did ``[int(x) for x in raw]``. That claim is FALSE:
    rfdiffusion, bindcraft, pxdesign and boltzgen are all in SOURCE_TOOLS, all
    four parse their hotspots through ``tools/base.py::parse_hotspot_residues``,
    and that function returns ``["A296", "B264"]`` for any multi-chain target.
    ``int("A296")`` raises ValueError, which here is a 500 on a Refold click.
    Proteina emits BARE ints in ``hotspot_residues`` (its chain-qualified form
    lives in ``hotspot_spec``) and is not in SOURCE_TOOLS either way, so it is
    not what makes this reachable — the four above already are.

    Unparseable entries are dropped rather than raised on: the alternative is
    failing a refold the user asked for over a field boltz2 treats as optional.
    """
    if isinstance(raw, str):
        items = [t for t in raw.replace(";", ",").split(",")]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    elif raw is None:
        items = []
    else:
        items = [raw]

    out: list = []
    for item in items:
        if item is None or not str(item).strip():
            continue
        try:
            out.append(int(item))
            continue
        except (TypeError, ValueError):
            pass
        # Chain-prefixed ("A296"), Mosaic chain/identity ("A:54", "A:L54",
        # "LEU54", "A:LEU54"): extract integer author resnum when unambiguous.
        # Insertion codes like "52A" have no integer Boltz-2 sequence position
        # equivalent and are skipped cleanly.
        m = re.match(
            r"^(?:[A-Za-z0-9]{1,4}:)?(?:[A-Za-z]{1,4})?(-?\d+)$",
            str(item).strip(),
        )
        if m:
            out.append(int(m.group(1)))
    return out


def _spawn_refold_job(user_id, dest_adapter, dest_tool, seq, src, campaign_label,
                      antigen_storage_path=None):
    """Spawn one orthogonal second-opinion fold of ``seq`` (a CandidateSeq from
    completed job ``src``) in ``dest_tool``, returning the new job id or None.

    Shared by the per-job (/jobs/<id>/refold) and campaign
    (/campaigns/<id>/refold) refold paths. Every sequence here came out of an
    already-validated job's result candidates, so inputs are built directly and
    the destination adapter's validate() is bypassed. Boltz-2 cofolds against
    ``src``'s own already-staged antigen (same target, orthogonal predictor).

    The new job inherits ``src.target_id``. Read from the source job rather
    than passed in, because both call sites hand over a ``ToolJob`` and a
    campaign sub-job already carries its campaign's target_id (stamped by
    ``_dispatch_chunk``); there is no path where the caller knows a target the
    source job does not. It is NULL for a refold of an untargeted run, which is
    correct -- there is no target to attribute it to.

    This is what makes a yardstick refold findable: it lands with campaign_id
    NULL, so ``target_id`` is its only link back, and Phase 4's whole premise
    is re-ranking every tool's designs on one predictor's numbers. Without it
    the fan-in cannot see these rows at all.
    """
    if dest_tool == "colabfold":
        inputs = {
            "preset": "standalone",
            "fasta_text": f">{seq.fasta_header}\n{seq.sequence}",
            "num_recycles": 1,
            "use_templates": False,
            "target": f"Refold of {src.tool} job {src.id[:8]}, rank {seq.rank}",
            "_refold_of_job_id": src.id,
            "_campaign_label": campaign_label,
        }
    elif dest_tool == "esmfold":
        inputs = {
            "preset": "standalone",
            "fasta_text": f">{seq.fasta_header}\n{seq.sequence}",
            "target": f"Refold of {src.tool} job {src.id[:8]}, rank {seq.rank}",
            "_refold_of_job_id": src.id,
            "_campaign_label": campaign_label,
        }
    elif dest_tool == "boltz2":
        # Boltz-2 cofold against the SOURCE job's original antigen. Reuses the
        # source's already-staged target PDB rather than re-uploading. The
        # source job has requires_pdb=True (all SOURCE_TOOLS do), so
        # _pdb_storage_path is normally present.
        src_inputs = src.inputs or {}
        staged_path = (src_inputs.get("_pdb_storage_path") or "").strip()
        if not staged_path and antigen_storage_path:
            # Campaign sub-jobs don't persist _pdb_storage_path on their row
            # (create strips underscore-prefixed shared params; the antigen
            # path lives on compute_campaigns.target_storage_path). The campaign
            # refold passes it in so the cofold still targets the right antigen.
            staged_path = str(antigen_storage_path).strip()
        if not staged_path:
            logger.warning(
                "refold->boltz2: source job %s has no _pdb_storage_path",
                src.id,
            )
            return None
        src_chain = str(src_inputs.get("target_chain") or "A").strip() or "A"
        src_fname = str(src_inputs.get("_pdb_filename") or "")
        # Boltz-2's container parser is PDB-column-strict (1-char chain ID).
        # If the source job (e.g. Mosaic) staged raw mmCIF bytes, convert to
        # PDB into a sibling object so Boltz-2 receives valid PDB text.
        if src_fname.lower().endswith((".cif", ".mmcif")) or staged_path.lower().endswith((".cif", ".mmcif")):
            if len(src_chain) != 1:
                logger.warning(
                    "refold->boltz2: skipping job %s with multi-char mmCIF chain %r",
                    src.id, src_chain,
                )
                return None
            try:
                from shared.pdb_inspect import CifConversionError, convert_cif_to_pdb_bytes  # noqa: PLC0415
                from shared.storage import download_input, upload_input  # noqa: PLC0415

                raw_cif = download_input(staged_path)
                converted_pdb = convert_cif_to_pdb_bytes(raw_cif, src_fname or "target.cif")
                staged_path = upload_input(
                    user_id=user_id,
                    job_id=f"refold-{src.id[:8]}-{seq.rank}",
                    filename=(src_fname.rsplit(".", 1)[0] if src_fname else "target") + ".pdb",
                    data=converted_pdb,
                    content_type="chemical/x-pdb",
                )
            except (CifConversionError, StorageError, Exception):
                logger.warning(
                    "refold->boltz2: CIF->PDB conversion failed for source job %s",
                    src.id, exc_info=True,
                )
                return None
        try:
            src_presigned = presigned_input_url(staged_path, expires_seconds=7200)
        except Exception:
            logger.exception(
                "refold->boltz2: presigned_input_url failed for %s",
                staged_path,
            )
            return None
        hotspot_list = _refold_hotspot_ints(
            src_inputs.get("hotspot_residues"))
        inputs = {
            "preset": "standalone",
            "target_chain": src_chain,
            "hotspot_residues": hotspot_list,
            "binder_sequences": [
                {"name": seq.fasta_header, "sequence": seq.sequence},
            ],
            "parameters": {"n_designs_total": 1},
            "target": f"Refold of {src.tool} job {src.id[:8]}, rank {seq.rank}",
            "_refold_of_job_id": src.id,
            "_campaign_label": campaign_label,
            "_pdb_storage_path": staged_path,
            "_input_pdb_url": src_presigned,
            "_input_presigned_url": src_presigned,
        }
    else:
        return None

    # Billed like a form-submitted run of the same tool: the hold or live
    # anchor goes on ``inputs._wallet``, which the completion path settles,
    # meters (live) or refunds (failed on our side).
    wallet_ctx = place_run_hold(user_id, dest_adapter.slug, {
        k: v for k, v in inputs.items() if not k.startswith("_")
    })
    if wallet_ctx is None:
        logger.info(
            "refold: wallet refused rank %s (%s -> %s)",
            seq.rank, src.tool, dest_tool,
        )
        return None
    inputs["_wallet"] = wallet_ctx
    hold_tx_id = wallet_ctx.get("hold_tx_id")

    job = create_job(
        user_id=user_id,
        tool=dest_adapter.slug,
        preset="standalone",
        inputs=inputs,
        campaign_label=campaign_label,
        target_id=src.target_id,
    )
    if job is None:
        logger.warning(
            "refold: create_job failed for rank %s (%s -> %s)",
            seq.rank, src.tool, dest_tool,
        )
        if hold_tx_id:
            wallet_release_hold(hold_tx_id, reason="refold_create_failed")
        return None

    try:
        job_spec = dest_adapter.build_payload(inputs, "")
        webhook_url = url_for(
            "modal_result",
            job_id=job.id,
            job_token=job.job_token,
            _external=True,
        )
        # Boltz-2 needs the antigen presigned URL and the per-design upload
        # endpoint (partial-results streaming). ColabFold/ESMFold ignore both
        # because their FASTA travels inline in job_spec.
        submit_inputs: dict = dict(job_spec)
        if dest_tool == "boltz2":
            submit_inputs["_input_pdb_url"] = inputs.get("_input_presigned_url", "")
            submit_inputs["_input_presigned_url"] = inputs.get("_input_presigned_url", "")
            submit_inputs["_upload_urls_endpoint"] = url_for(
                "upload_urls",
                job_id=job.id,
                job_token=job.job_token,
                _external=True,
            )
        submit_result = current_app.modal_client.submit(
            dest_adapter.slug,
            "standalone",
            inputs=submit_inputs,
            job_id=job.id,
            job_token=job.job_token,
            webhook_url=webhook_url,
        )
        set_modal_call(job.id, submit_result["function_call_id"])
        return job.id
    except Exception:
        logger.exception("refold: modal submit failed for job %s", job.id)
        mark_failed(
            job.id,
            error={"bucket": "modal-submit", "detail": "refold spawn failed"},
        )
        if hold_tx_id:
            wallet_release_hold(hold_tx_id, reason="refold_modal_submit_failed")
        return None


def spawn_refolds_for_job(user_id, src, dest_tool, n, campaign_label=None,
                          antigen_storage_path=None) -> list[str]:
    """Spawn up to ``n`` second-opinion folds of ``src``'s top designs in
    ``dest_tool``; the ids that landed, newest-last, or ``[]``.

    The spawn loop of :func:`job_refold`, lifted out so a caller that has no
    request can run it -- the binder campaign's terminal hook
    (``shared/jobs.py::_spawn_chain_cofold``) calls it when step 1 succeeds.
    It still needs an APP context, because each spawn builds the webhook and
    upload URLs with ``url_for(..., _external=True)`` and submits through
    ``current_app.modal_client``.

    No gate of its own: each fold's ``place_run_hold`` refuses what the wallet
    will not fund, so a drained balance spawns nothing and the caller sees an
    empty list. The route adds ``refold_gate`` on top of that, before the
    first Modal submit.
    """
    from shared.refold import (  # noqa: PLC0415
        MAX_REFOLD_N, can_refold, extract_top_n_sequences,
    )

    if src is None or src.status != "succeeded":
        return []
    if not can_refold(src.tool, dest_tool) or not tool_enabled(dest_tool):
        return []
    dest_adapter = tool_base.get(dest_tool)
    if dest_adapter is None:
        return []
    seqs = extract_top_n_sequences(
        src.result or {}, max(1, min(int(n), MAX_REFOLD_N)), job=src,
    )
    label = campaign_label or f"validation-of-{src.id[:8]}"
    spawned: list[str] = []
    for seq in seqs:
        jid = _spawn_refold_job(
            user_id, dest_adapter, dest_tool, seq, src, label,
            antigen_storage_path=antigen_storage_path,
        )
        if jid is not None:
            spawned.append(jid)
    return spawned


def _refold_confirm_page(user_id, dest_adapter, dest_tool, n, seqs, action,
                         back_url, source_running=False):
    """The page a refold POST shows before it spawns anything; its button
    re-posts the same form with ``confirm=1``. ``source_running`` adds the
    sentence saying the confirmed POST picks the designs again."""
    from shared.wallet import get_or_create_wallet  # noqa: PLC0415
    wallet = get_or_create_wallet(user_id) or {}
    return render_template(
        "refold_confirm.html",
        n_folds=len(seqs),
        design_names=[s.fasta_header for s in seqs],
        dest_label=dest_adapter.label,
        dest_tool=dest_tool,
        n=n,
        balance_usd=wallet.get("balance_usd") or 0,
        action=action,
        back_url=back_url,
        source_running=source_running,
    )


@jobs_bp.route("/jobs/<job_id>/refold", methods=["POST"])
@login_required
@idempotent()
def job_refold(job_id: str):
    """C3 — spawn N orthogonal second-opinion folds on the top N
    designs from a binder-design job and redirect the user to
    /jobs/compare with the new IDs.

    Form fields:
      dest_tool  — "colabfold" or "esmfold"
      n          — number of top designs to refold (clamped to
                   refold.MAX_REFOLD_N, default refold.DEFAULT_REFOLD_N).

    Each spawned job runs in the destination tool's "standalone"
    preset with the candidate's binder sequence as a single-monomer
    FASTA. A POST without ``confirm=1`` only renders the confirmation
    page; each spawned job takes its own wallet hold in
    ``_spawn_refold_job``.
    """
    from shared.refold import (  # noqa: PLC0415
        DEFAULT_REFOLD_N, MAX_REFOLD_N, can_refold,
        extract_top_n_sequences,
    )
    from shared.wallet_guard import refold_gate  # noqa: PLC0415
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    src = get_job(job_id, user_id=ctx.user_id)
    if src is None:
        return render_template("404.html"), 404
    if src.status != "succeeded":
        return redirect(url_for("jobs.job_detail", job_id=job_id))

    dest_tool = (request.form.get("dest_tool") or "").strip()
    try:
        n_raw = int(request.form.get("n") or DEFAULT_REFOLD_N)
    except ValueError:
        n_raw = DEFAULT_REFOLD_N
    n = max(1, min(n_raw, MAX_REFOLD_N))

    if not can_refold(src.tool, dest_tool):
        return redirect(url_for("jobs.job_detail", job_id=job_id))
    if not tool_enabled(dest_tool):
        return redirect(url_for("jobs.job_detail", job_id=job_id))
    dest_adapter = tool_base.get(dest_tool)
    if dest_adapter is None:
        return redirect(url_for("jobs.job_detail", job_id=job_id))

    seqs = extract_top_n_sequences(src.result or {}, n, job=src)
    if not seqs:
        # Source job has no extractable sequences. Bail back to the
        # source detail page; the calling button is only rendered
        # when the candidate table is non-empty, so this should be
        # rare (e.g. partially failed runs that completed early).
        return redirect(url_for("jobs.job_detail", job_id=job_id))

    # Fund the whole chain before it starts. ``_spawn_refold_job`` places
    # each fold's own hold, but boltz2's start minimum is $0, so per fold
    # that admits any positive balance. Without this gate a balance
    # drained by the source run buys structures with no scores: the hole scope
    # section 7C.4 names, closed here rather than by giving boltz2 a non-zero
    # minimum that would refuse standalone folds. This is a START MINIMUM, not
    # worst-case funding; settlement still happens against boltz2's own cap
    # (shared/wallet_estimates.py::compute_hard_cap).
    # ``len(seqs)``, not the requested ``n``: that is how many jobs the loop
    # below actually spawns.
    gate = refold_gate(
        ctx.user_id, dest_tool, len(seqs),
        url_for("jobs.job_detail", job_id=job_id),
    )
    if gate is not None:
        return gate  # a page plus 402; see refold_gate
    if request.form.get("confirm") != "1":
        return _refold_confirm_page(
            ctx.user_id, dest_adapter, dest_tool, n, seqs,
            url_for("jobs.job_refold", job_id=job_id),
            url_for("jobs.job_detail", job_id=job_id),
        )

    # Spawn one job per sequence. The shared campaign_label
    # ``spawn_refolds_for_job`` defaults to lets /jobs/compare and future C4
    # campaign work group them later.
    spawned = spawn_refolds_for_job(ctx.user_id, src, dest_tool, len(seqs))

    if not spawned:
        # Every fold's hold refused: the top-up page, with a 402 so
        # @idempotent does not store it, else back to the job.
        back = url_for("jobs.job_detail", job_id=job_id)
        return refold_gate(ctx.user_id, dest_tool, len(seqs), back) or redirect(back)

    # D3 funnel fire. The refold is a per-batch handoff from the
    # source tool to the destination predictor; ``n`` is the actual
    # number of jobs that landed in Supabase, not the form-requested
    # count (a few candidates may have lacked extractable sequences).
    from shared.events import EVENTS, emit  # noqa: PLC0415
    emit(
        EVENTS.REFOLD_SPAWNED,
        user_id=ctx.user_id,
        properties={
            "source_tool": src.tool,
            "dest_tool": dest_tool,
            "n": len(spawned),
            "source_job_id": src.id,
        },
    )

    return redirect(
        url_for("jobs.jobs_compare", ids=",".join(spawned))
    )

@jobs_bp.route("/jobs/<job_id>/cancel", methods=["POST"])
@login_required
@idempotent()
def job_cancel(job_id: str):
    """User-initiated cancel of a pending/running job.

    A job with a Modal call has it cancelled first. If that cancel fails
    the job is left running (``shared.jobs.cancel_job``;
    tests/test_live_charging.py::test_failed_user_cancel_leaves_the_job_running)
    and the ``code = 404 if ... else 409`` line below answers 409
    ``modal_cancel_failed``. Otherwise the wallet hold is settled and the
    row transitions to status='cancelled'. Safe to call repeatedly — terminal jobs
    return an error_code without mutating state.
    """
    ctx = load_user_context()
    if ctx is None:
        return jsonify({"error": "unauthenticated"}), 401
    job, err = cancel_job(
        job_id, user_id=ctx.user_id, modal_client=current_app.modal_client
    )
    if job is None:
        code = 404 if err == "not_found" else 409
        return jsonify({"error": err or "cancel_failed"}), code
    return jsonify(
        {
            "id": job.id,
            "status": job.status,
        }
    )

def _share_title(tool_label: str, top_score) -> str:  # noqa: ANN001
    """The text the user is offered to paste when they press Share.

    BE PRECISE ABOUT THE REACH, because an earlier version of this
    docstring was not. Nothing renders this today: the page's own handler
    (templates/job_detail.html) reads only `url` from the response and
    copies it to the clipboard, job_detail defines no og_title block, and
    /jobs/<id> is noindex. The route returns it "for the caller to drop
    into a LinkedIn / X compose box" -- so it is a claim composed and
    handed over, not one published.

    What was wrong is still wrong: the Share button is gated on
    `succeeded and share_allowed` (templates/job_detail.html:396) and
    never on there being output, so a run that produced nothing handed
    back "I designed a binder with {tool}" for a user to paste.

    Extracted from the route so it can be tested without a session and a
    database row.

    NO RANKING WORD IN THE CLAUSE, because the number no longer comes from
    a ranking. `_top_score_for_share` feeds this from `headline_candidate`,
    whose contract is "the first record that is neither shown to fall short
    NOR built on a declared placeholder, in the order the pipeline stored
    them" and which states "THIS DOES NOT RE-RANK" (shared/jobs.py::headline_candidate).
    This line read "Top score {top_score}." until #266 landed that change on
    main (359f417) -- defensible while the value was `candidates[0]` off a ranking
    container, false once the pick became bar-first: on job 2b917b54 the
    headline design is ipTM 0.9354 and the run's highest ipTM is 0.9556, so
    the label would have contradicted the number beside it.

    Not fixed here: "designed a binder" is the wrong verb for the folding
    tools and for ProteinMPNN under ANY outcome. That is per-tool copy and
    a product decision. WHICH metric gets formatted is not decided here
    either -- see `_top_score_for_share` and `_share_headline_metric`.
    """
    if top_score is None:
        return f"I ran {tool_label} on tools.ranomics.com"
    return (
        f"I designed a binder with {tool_label} on "
        f"tools.ranomics.com. One design at {top_score}."
    )


@jobs_bp.route("/jobs/<job_id>/share", methods=["POST"])
@login_required
def job_share(job_id: str):
    """D4 share payload for a finished job.

    Returns ``{url, og_title, og_description, og_image}`` for the
    caller to drop into a LinkedIn / X compose box. The URL points
    back at ``/jobs/<id>`` with a ``utm_source=share`` trio so the
    cross-domain analytics report can attribute the inbound click.

    Gated on the per-user opt-in
    ``auth.users.user_metadata.allow_share`` (default False) so a
    share link is never generated for an account that has not
    explicitly enabled the feature.
    """
    from shared.jobs import resolve_user_email_and_meta  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return jsonify({"error": "unauthenticated"}), 401
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return jsonify({"error": "not_found"}), 404
    _email, user_meta = resolve_user_email_and_meta(ctx.user_id)
    if not _share_allowed(user_meta):
        return jsonify({"error": "share_not_enabled"}), 403

    base_url = os.environ.get(
        "PUBLIC_BASE_URL", "https://tools.ranomics.com"
    ).rstrip("/")
    tool_slug = job.tool or ""
    share_url = (
        f"{base_url}/jobs/{job.id}"
        f"?utm_source=share&utm_medium=user-share"
        f"&utm_campaign={tool_slug}"
    )
    adapter = tool_base.get(tool_slug)
    tool_label = adapter.label if adapter else (tool_slug or "tool")
    top_score = _top_score_for_share(job)
    og_title = _share_title(tool_label, top_score)
    og_description = (
        "Ranomics tools-hub runs the same GPU pipelines used in "
        "production protein design."
    )
    og_image = url_for(
        "static", filename="og-image.png", _external=True,
    )
    return jsonify({
        "url":            share_url,
        "og_title":       og_title,
        "og_description": og_description,
        "og_image":       og_image,
    })


# ------------------------------------------------------------------
# Export routes — /jobs/<id>/export.{csv,fasta,zip}
# ------------------------------------------------------------------

def _storage_fetcher(user_id: str, route: str):
    """``fetch_bytes`` for the shared/exports.py serializers: a design's
    stored structure, or None on a StorageError (logged, not raised)."""
    def _fetch(src_job_id: str, filename: str):
        try:
            return download_output(
                user_id=user_id, job_id=src_job_id, filename=filename,
            )
        except StorageError:
            logger.warning(
                "%s: storage miss for %s/%s",
                route, src_job_id, filename, exc_info=True,
            )
            return None
    return _fetch


@jobs_bp.route("/jobs/<job_id>/export.csv", methods=["GET"])
@login_required
def export_csv(job_id: str):
    from flask import Response  # noqa: PLC0415
    from shared.exports import (  # noqa: PLC0415
        candidates_to_csv, sequences_to_csv, target_chain_for_export,
    )
    from shared.jobs import is_candidate_array, page_ordered_records  # noqa: PLC0415
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404
    # page_ordered_records, not a raw ["candidates"] read: the designs-only
    # tools (af2/colabfold/esmfold/boltz2/iggm) persist rows under "designs",
    # and their pages re-sort them, so rank N here is row N on the page.
    candidates = page_ordered_records(job.tool, job.result)
    sequences = (job.result or {}).get("sequences")
    if not candidates and is_candidate_array(sequences):
        body = sequences_to_csv(sequences)      # mpnn
    else:
        # fetch_bytes, so a row that stores no sequence field gets its
        # sequence from the structure here and not just in the FASTA. Same
        # rows, same bytes, same extractor as export_fasta below. Per ROW,
        # not per tool: the 2026-10-01 live check named boltzgen, proteina,
        # rfantibody and iggm as the ones whose CSV column was empty while
        # their FASTA carried records, but no candidate row in any
        # tools/*/example/result.json stores a sequence field, so the set
        # that reads here is wider than those four.
        # target_chain, so a tool that names its uploaded chain gets the two
        # sequence developability columns for the DESIGNED chain only. Returns
        # None for every tool but the allow-listed ones, which is every tool's
        # behaviour before this (shared/exports.py::target_chain_for_export).
        body = candidates_to_csv(
            candidates,
            fetch_bytes=_storage_fetcher(ctx.user_id, "export_csv"),
            default_job_id=job_id,
            target_chain=target_chain_for_export(
                job.tool, job.result or {}, job.inputs or {}),
        )
    return Response(
        body,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=job_{job_id[:8]}_scores.csv"},
    )

@jobs_bp.route("/jobs/<job_id>/export.fasta", methods=["GET"])
@login_required
def export_fasta(job_id: str):
    from flask import Response  # noqa: PLC0415
    from shared.exports import (  # noqa: PLC0415
        candidates_to_fasta, target_chain_for_export,
    )
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404
    result = job.result or {}
    # The tool and the RUN'S MODE, so a design this tool's own bar rejects
    # says so in its own record rather than sitting at rank1 unmarked. Mode
    # off the result first, stored preset as the fallback -- the order every
    # other surface on this tool resolves it in.
    from shared.jobs import page_ordered_records  # noqa: PLC0415
    body = candidates_to_fasta(
        page_ordered_records(job.tool, job.result),
        sequences=result.get("sequences", []),
        tool=job.tool,
        preset=score_legends.resolve_mode(job.tool or "", job.result, job.preset),
        fetch_bytes=_storage_fetcher(ctx.user_id, "export_fasta"),
        default_job_id=job_id,
        # So a two-chain structure's records say which one is the binder,
        # for the tools whose target chain is known (see export_csv above).
        target_chain=target_chain_for_export(
            job.tool, job.result or {}, job.inputs or {}),
    )
    if not body:
        body = "# No sequences found in this job's output.\n"
    return Response(
        body,
        mimetype="text/plain",
        headers={"Content-Disposition": f"attachment; filename=job_{job_id[:8]}.fasta"},
    )

@jobs_bp.route("/api/jobs/<job_id>/pdb/<path:filename>", methods=["GET"])
@login_required
def job_candidate_pdb(job_id: str, filename: str):
    """Serve a candidate PDB by filename — Storage first, inline b64 fallback.

    Two resolution paths, owner-scoped via ``get_job(user_id=...)``:

    1. ``tool-outputs/{user_id}/{job_id}/designs/<filename>`` — bytes
       served from Storage (server-side proxy, not 302, to keep the
       3D viewer's JS fetch on a same-origin URL).
    2. Inline ``tool_jobs.result.candidates[?].pdb_content_b64`` — scan
       candidates for one whose ``pdb_key`` matches and return the
       decoded bytes. An ESMFold single fold's root ``pdb_b64`` is
       read here as ``esmfold.pdb``.

    Returns 404 with a plain-text body when neither resolves. The
    ``Content-Disposition`` header lets ``<a download="...">`` render
    the right filename on save.
    """
    import base64  # noqa: PLC0415
    import posixpath  # noqa: PLC0415
    from flask import Response  # noqa: PLC0415
    from shared.storage import _safe_filename  # noqa: PLC0415
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404

    safe_download_name = _safe_filename(posixpath.basename(filename) or filename)

    # Path 1: tool-outputs Storage.
    try:
        if output_exists(
            user_id=ctx.user_id, job_id=job_id, filename=filename
        ):
            data = download_output(
                user_id=ctx.user_id,
                job_id=job_id,
                filename=filename,
            )
            # Storage is the PRIMARY structure path: for any
            # designs/ key _slim_result_for_persist drops the inline
            # copy, so every modern job resolves here and the
            # template's converted value is never reached.
            # Converting only there left this on the old scale.
            data = _pdb_bfactors.bfactors_on_100_bytes(data)
            resp_mime = (
                "chemical/x-mmcif"
                if safe_download_name.lower().endswith((".cif", ".mmcif"))
                else "chemical/x-pdb"
            )
            return Response(
                data,
                mimetype=resp_mime,
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="{safe_download_name}"'
                    )
                },
            )
    except StorageError:
        logger.warning(
            "Storage resolve failed for %s/%s; falling back to inline.",
            job_id, filename, exc_info=True,
        )

    # Path 2: inline pdb_content_b64 fallback (legacy / boltzgen path).
    # Compare on basename so a pdb_key of "designs/design_0.pdb" matches
    # a request URL of either "designs/design_0.pdb" or "design_0.pdb".
    target_basename = posixpath.basename(filename) or filename
    # page_ordered_records, not candidate_records: an ESMFold single fold
    # keeps its structure at the result root, and only page_ordered_records
    # turns that into the "esmfold.pdb" row the exports name.
    from shared.jobs import page_ordered_records  # noqa: PLC0415
    candidates = page_ordered_records(job.tool, job.result)
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        # job.result is stored as the container sent it
        # (webhooks/modal.py::_handle_result, blueprints/jobs.py::job_status),
        # and the one pass over candidates before persisting,
        # shared/jobs.py::_slim_result_for_persist, type-checks pdb_key
        # instead of coercing it -- so a non-str value arrives here intact
        # and posixpath.basename raises TypeError on it. This loop returns
        # only on a match, so such a row 500s the designs listed after it,
        # not just its own (tests/test_candidate_pdb.py::TestPdbKeyNotAString).
        # The falsy branch is unchanged: str(0) would be a truthy "0".
        raw_key = cand.get("pdb_key")
        cand_basename = posixpath.basename(str(raw_key) if raw_key else "")
        if cand_basename != target_basename:
            continue
        encoded = cand.get("pdb_content_b64")
        if not encoded:
            break
        try:
            data = base64.b64decode(encoded, validate=True)
        except Exception:
            return Response(
                "# Malformed PDB payload.\n",
                mimetype="text/plain",
                status=500,
            )
        # Same route, legacy inline payload.
        data = _pdb_bfactors.bfactors_on_100_bytes(data)
        return Response(
            data,
            mimetype="chemical/x-pdb",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{safe_download_name}"'
                )
            },
        )

    return Response(
        "# Candidate PDB not found.\n",
        mimetype="text/plain",
        status=404,
    )

@jobs_bp.route("/api/jobs/<job_id>/surface/<path:filename>", methods=["GET"])
@login_required
def job_candidate_surface(job_id: str, filename: str):
    """The measured surface screen for ONE design, rendered on request.

    THE WHOLE POINT OF THIS ROUTE IS THAT NOBODY PAYS FOR IT UNLESS THEY ASK.
    shared/design_quality.py records the measurements that ruled out the two
    alternatives: a column costs a Storage fetch and a SASA pass per row, and
    the expandable detail block is no cheaper because it is rendered inside the
    per-row loop at page load. Here the cost is one fetch and one pass, once,
    for the design whose row the reader opened.

    Addressed by STRUCTURE NAME, like the 3D viewer and the download link
    beside it (:func:`job_candidate_pdb`), never by row number: the candidate
    table is also drawn for campaigns and targets, where a row's position in
    the table is unrelated to its position in the job that produced it.

    RETURNS AN HTML FRAGMENT, not JSON, so that every user-facing word lives in
    templates/components/design_quality_panel.html with the rest of the copy
    rather than being assembled in JavaScript -- which is also what keeps the
    copy guards in tests/test_design_quality.py able to read it.

    Always 200 for a job the caller owns, including when there is nothing to
    show. "No measurement for this design" is an ANSWER, not an error: the
    panel degrades to saying so rather than to a zero or a stack trace, which
    was a requirement of this work -- at least one real run has no retrievable
    structure. 404 only when the job is not the caller's or does not exist.
    """
    ctx = load_user_context()
    if ctx is None:
        return jsonify({"error": "unauthenticated"}), 401
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return jsonify({"error": "not_found"}), 404

    profile = None
    try:
        from shared.design_quality import (  # noqa: PLC0415
            profile_for_structure_name,
        )
        from shared.jobs import page_ordered_records  # noqa: PLC0415

        profile = profile_for_structure_name(
            page_ordered_records(job.tool, job.result),
            filename,
            tool=job.tool,
            result=job.result if isinstance(job.result, dict) else {},
            inputs=job.inputs if isinstance(job.inputs, dict) else {},
            fetch_bytes=_storage_fetcher(ctx.user_id, "design_surface"),
            job_id=job.id,
        )
    except Exception:  # noqa: BLE001
        # The reader asked for a screening figure, not for a 500 on a page
        # whose real results are already rendered. Logged so a systematic
        # failure is visible rather than every design quietly showing nothing.
        logger.warning(
            "design surface not computed for job %s / %s",
            job.id, filename, exc_info=True,
        )
        profile = None

    return render_template(
        "components/design_quality_panel.html", design_quality=profile,
    )


@jobs_bp.route("/jobs/<job_id>/af2.pdb", methods=["GET"])
@login_required
def af2_download_pdb(job_id: str):
    """Stream the AF2 predicted structure as a .pdb download.

    D2 atomic tool. Result payload carries ``pdb_b64`` (base64-encoded
    PDB text); decode and return as text/plain for browser-friendly
    Save As. Owner-scoped via the get_job RLS wrapper.
    """
    import base64  # noqa: PLC0415
    from flask import Response  # noqa: PLC0415
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None or job.tool != "af2":
        return render_template("404.html"), 404
    pdb_b64 = (job.result or {}).get("pdb_b64") or ""
    if not pdb_b64:
        return Response(
            "# No PDB in this job's result.\n",
            mimetype="text/plain",
            status=404,
        )
    try:
        pdb_bytes = base64.b64decode(pdb_b64, validate=True)
    except Exception:
        return Response(
            "# Malformed PDB payload.\n",
            mimetype="text/plain",
            status=500,
        )
    # pLDDT lives in the B-factor column and the field reads it on
    # 0-100. Converted on the way out for the same reason the
    # numbers are, and gated whole-file so a structure that is not a
    # fractional confidence is streamed untouched. See
    # shared/pdb_bfactors.
    pdb_bytes = _pdb_bfactors.bfactors_on_100_bytes(pdb_bytes)
    return Response(
        pdb_bytes,
        mimetype="chemical/x-pdb",
        headers={
            "Content-Disposition": (
                f"attachment; filename=af2_{job_id[:8]}.pdb"
            )
        },
    )

@jobs_bp.route("/jobs/<job_id>/af2_pae.npz", methods=["GET"])
@login_required
def af2_download_pae(job_id: str):
    """Stream the AF2 PAE matrix as a compressed .npz download.

    D2 atomic tool. Result payload carries ``pae_matrix_b64`` which
    is a base64-encoded numpy .npz file (written by run_pipeline.py
    via ``numpy.savez_compressed``). We hand it back as-is — the client
    loads it with ``numpy.load(...)["pae"]``.
    """
    import base64  # noqa: PLC0415
    from flask import Response  # noqa: PLC0415
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None or job.tool != "af2":
        return render_template("404.html"), 404
    pae_b64 = (job.result or {}).get("pae_matrix_b64") or ""
    if not pae_b64:
        return Response(
            "# No PAE matrix in this job's result.\n",
            mimetype="text/plain",
            status=404,
        )
    try:
        pae_bytes = base64.b64decode(pae_b64, validate=True)
    except Exception:
        return Response(
            "# Malformed PAE payload.\n",
            mimetype="text/plain",
            status=500,
        )
    return Response(
        pae_bytes,
        mimetype="application/octet-stream",
        headers={
            "Content-Disposition": (
                f"attachment; filename=af2_{job_id[:8]}_pae.npz"
            )
        },
    )

@jobs_bp.route("/jobs/<job_id>/export.zip", methods=["GET"])
@login_required
def export_zip(job_id: str):
    """Bundle every candidate PDB into a ZIP.

    Two resolution paths per candidate, mirroring the per-design
    endpoint:

    1. Inline ``pdb_content_b64`` — decoded and written directly.
    2. ``tool-outputs`` Storage — bytes fetched server-side and
       written. Used when the pipeline POSTed to the upload-URLs
       endpoint rather than emitting b64 in the result row.

    A candidate that references no structure at all is silently
    skipped (rather than failing the whole archive). One that DOES
    reference a structure and still does not resolve is a design this
    page offered and the file would not contain: some of those and the
    archive names them in MISSING.txt, all of them and the download is
    refused rather than served as a 200 carrying nothing.
    """
    from flask import Response  # noqa: PLC0415
    from shared.exports import (  # noqa: PLC0415
        candidates_to_zip, zip_unresolved_message,
    )
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404
    from shared.jobs import page_ordered_records  # noqa: PLC0415
    candidates = page_ordered_records(job.tool, job.result)
    report: dict = {}
    data = candidates_to_zip(
        candidates, _storage_fetcher(ctx.user_id, "export_zip"),
        default_job_id=job_id, report=report,
    )
    # 409 and not 404: the job exists and is the caller's, and its designs
    # exist as records -- only the stored bytes are unreachable. 404 is the
    # one code this must not use, for the reason tests/test_target_export.py::
    # test_an_owned_but_empty_target_exports_an_empty_file_not_a_404 gives:
    # an export answering 404 tells a paying user their own work is gone.
    if report["missing"] and not report["written"]:
        logger.warning(
            "export_zip: all %d structures unresolved for job %s, refusing",
            len(report["missing"]), job_id,
        )
        return Response(
            zip_unresolved_message(report["missing"]),
            mimetype="text/plain",
            status=409,
        )
    # In the filename for the same reason `capped` and `incomplete` already are
    # on the target route: the artifact leaves this process and is opened
    # later, out of the page's context. MISSING.txt names WHICH designs are
    # absent; the filename is what says so before the archive is opened.
    #
    # Spelled `_missing_designs` and not `_partial` because the target route
    # already writes `_incomplete` for a DIFFERENT failure (its aggregate could
    # not read some sub-jobs), and the variable behind that marker is itself
    # named `partial` there -- so `_partial` would have been the repo's own
    # word for the other condition, sitting next to it in one filename.
    missing_designs = "_missing_designs" if report["missing"] else ""
    return Response(
        data,
        mimetype="application/zip",
        headers={
            "Content-Disposition": (
                f"attachment; filename=job_{job_id[:8]}_structures"
                f"{missing_designs}.zip"
            ),
        },
    )
