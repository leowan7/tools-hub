"""Transactional email helper for the Ranomics tools-hub.

Wave 2 (iterative binder design platform). Long-running pilot jobs
(BindCraft 30 to 45 min, PXDesign 8 to 25 min) cannot be UX'd as a tab
holds open — the run finishes when it finishes, and the user gets an
email with a link to the results page.

Provider: Resend (https://resend.com). Single-call HTTP API, generous
free tier (3000/mo), no SMTP fiddling. Other providers (Postmark, SES,
SendGrid) wire in by changing this file's ``_send`` function only —
the rest of the app calls ``send_job_complete_email`` and does not
care.

Environment
-----------
    RESEND_API_KEY    — Resend API key. If unset the helper logs the
                        intended email and returns False; the rest of
                        the app continues. Lets local dev run without
                        outbound email.
    EMAIL_FROM        — From address. Defaults to "Ranomics
                        Tools <noreply@tools.ranomics.com>". The domain
                        must be verified in Resend.
    PUBLIC_BASE_URL   — Base URL prepended to job-detail links inside
                        the email. Defaults to "https://tools.ranomics.com".

Usage
-----
    from shared.email import send_job_complete_email
    send_job_complete_email(user_email="leo@ranomics.com", job=job)
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any, Optional

import requests

from shared import metric_glossary as _metric_glossary
from shared.run_notices import run_notices, stopped_for_balance
from shared.tool_meta import preset_label
from shared.wallet import MIN_TOPUP_USD

logger = logging.getLogger(__name__)

DEFAULT_FROM = "Ranomics Tools <noreply@tools.ranomics.com>"
DEFAULT_BASE_URL = "https://tools.ranomics.com"
RESEND_ENDPOINT = "https://api.resend.com/emails"

_TAG_SAFE = re.compile(r"[A-Za-z0-9_-]{1,256}")


def _resend_tags(log_tag: str) -> list:
    """Resend ``tags`` read off a log tag shaped ``"<kind> user=<id> ..."``.

    webhooks/resend.py reads ``kind`` and ``user_id`` back off each delivery
    event. A word outside Resend's tag alphabet is left out, not sent.
    """
    words = (log_tag or "").split()
    tags = []
    if words and _TAG_SAFE.fullmatch(words[0]):
        tags.append({"name": "kind", "value": words[0]})
    user = next((w[len("user="):] for w in words if w.startswith("user=")), "")
    if _TAG_SAFE.fullmatch(user):
        tags.append({"name": "user_id", "value": user})
    return tags


class RecipientRejected(Exception):
    """Resend refused the "to" address itself (HTTP 422 naming the to field)."""


def send_job_complete_email(*, user_email: str, job) -> bool:  # noqa: ANN001
    """Send the "your job is ready" email for ``job``.

    ``job`` is a :class:`shared.jobs.ToolJob`. Returns True on confirmed
    send; False on missing config or send failure (the caller should not
    treat this as a hard error — the email is best-effort).
    """
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    base_url = os.environ.get("PUBLIC_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    from_addr = os.environ.get("EMAIL_FROM", DEFAULT_FROM)

    job_url = f"{base_url}/jobs/{job.id}"
    tone = _result_tone(job)
    tool = _tool_label(job.tool)
    subject = (
        f"Your {tool} run stopped: your wallet balance reached $0"
        if stopped_for_balance(job)
        else f"Your {tool} run is done"
    )

    ctx = _job_complete_template_context(
        job=job, base_url=base_url, job_url=job_url, tone=tone, tool=tool,
    )
    try:
        html_body = _render_template("job_complete.html", **ctx)
        text_body = _render_template("job_complete.txt", **ctx)
    except Exception:
        logger.warning(
            "job_complete template render failed for job %s; "
            "falling back to inline body",
            getattr(job, "id", "?"),
            exc_info=True,
        )
        html_body = _render_html(job=job, job_url=job_url, tone=tone)
        text_body = _render_text(job=job, job_url=job_url, tone=tone)

    if not api_key:
        logger.info(
            "EMAIL (no RESEND_API_KEY, skipping send): to=%s subject=%r url=%s",
            user_email,
            subject,
            job_url,
        )
        return False

    try:
        response = requests.post(
            RESEND_ENDPOINT,
            json={
                "from": from_addr,
                "to": [user_email],
                "subject": subject,
                "html": html_body,
                "text": text_body,
                "tags": _resend_tags(
                    f"job_complete user={getattr(job, 'user_id', '')}"
                ),
            },
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=10,
        )
    except Exception:
        logger.warning(
            "Resend POST failed for job %s", getattr(job, "id", "?"),
            exc_info=True,
        )
        return False

    if response.status_code >= 300:
        logger.warning(
            "Resend non-2xx for job %s: HTTP %d body=%s",
            getattr(job, "id", "?"),
            response.status_code,
            response.text[:200],
        )
        return False

    logger.info(
        "Email sent for job %s to %s (resend id=%s)",
        getattr(job, "id", "?"),
        user_email,
        (response.json() or {}).get("id"),
    )
    return True


# ---------------------------------------------------------------------------
# Body rendering
# ---------------------------------------------------------------------------


def _is_structureless(result: dict) -> bool:
    """True for a single-structure payload that carried no structure.

    The exact condition ``_is_empty_result`` classifies these jobs on, kept
    in one place so the classifier, the headline and the summary cannot
    drift apart. Presence-keyed, not truthiness-keyed: a payload with no
    ``pdb_b64`` at all is an unrecognised shape, not an empty structure.
    """
    return "pdb_b64" in result and not result.get("pdb_b64")


def _empty_noun(job) -> str:  # noqa: ANN001
    """What an "empty" run failed to produce, for the headline.

    All three headline tables interpolate this — the live template context
    below plus the ``_render_html``/``_render_text`` fallbacks. A run
    stopped for balance (``stopped_for_balance``) is the exception: the
    subject and the live headline say it stopped, and the fallbacks do not.

    The branches below are the same ones ``_result_summary`` takes for
    tone "empty" after its ``stopped_for_balance`` return, in the same
    order, so for a run not stopped for balance the headline and the
    summary under it name the same missing thing — a fold tool has no
    candidates to have produced none of, and neither does ProteinMPNN.
    A stopped run's summary says it stopped, so under a fallback headline
    the two differ.
    test_headline_and_summary_name_the_same_thing walks both functions
    over one payload list and fails if they diverge.

    "candidates" stays the default: every candidate-producing tool lands
    there, and the wording is pinned for them by TestEmptyToneRendering.
    """
    from shared.jobs import is_candidate_array  # noqa: PLC0415

    result = job.result if isinstance(job.result, dict) else {}
    if not result:
        return "no output"
    if is_candidate_array(result.get("sequences")):
        return "no sequences"
    if _is_structureless(result):
        return "no structure"
    return "no candidates"


def _job_complete_template_context(
    *, job, base_url: str, job_url: str, tone: str, tool: str,  # noqa: ANN001
) -> dict:
    """Build the variable dict for ``templates/email/job_complete.{html,txt}``.

    Extracts top-candidate score plus an interpretation from the
    score-legends table (C7) via ``score_legends.email_caption`` — one line
    about the metric, plus that metric's caveat when THIS job's target names
    more than one chain — and resolves the natural next-step tool
    via the C3 SOURCE_TOOLS / DESTINATION_TOOLS mapping in shared.refold.
    Robust against partial result payloads: every optional field falls
    back to "" so the templates render cleanly with no missing-data
    warning text.
    """
    headline = {
        "success":   f"Your {tool} run is ready",
        "preflight": f"Your {tool} pre-flight passed",
        "empty":     f"Your {tool} run finished with {_empty_noun(job)}",
        "failed":    f"Your {tool} run failed",
    }[tone]
    if stopped_for_balance(job):
        headline = f"Your {tool} run stopped: your wallet balance reached $0"
    (top_score_label, top_score_value, top_score_caption, top_pdb_key,
     top_score_verdict, top_position) = _top_candidate_summary(
        job=job, tone=tone,
    )
    next_step_url, next_step_label = _next_step_for_job(
        job=job, base_url=base_url, tone=tone,
    )
    # The next-step copy reads "validate the top design"; with no top design
    # named above (test_a_recovered_run_gets_no_next_step_line) it is dropped.
    if not (top_score_label and top_score_value):
        next_step_url, next_step_label = "", ""
    return {
        "base_url":          base_url,
        "tool_label":        tool,
        "headline":          headline,
        "summary":           _result_summary(job, tone=tone),
        "cost_line":         _cost_breakdown_line(job, tone=tone),
        "run_notices":       run_notices(job),
        "topup_url":         f"{base_url}/account/wallet/topup" if stopped_for_balance(job) else "",
        "job_id":            getattr(job, "id", ""),
        "job_preset":        preset_label(getattr(job, "preset", "")),
        "job_created":       (getattr(job, "created_at", "") or "")[:19],
        "job_url":           job_url,
        "tone":              tone,
        "top_score_label":   top_score_label,
        "top_score_value":   top_score_value,
        "top_score_caption": top_score_caption,
        "top_score_verdict": top_score_verdict,
        "top_pdb_key":       top_pdb_key,
        "top_position":      top_position,
        "next_step_url":     next_step_url,
        "next_step_label":   next_step_label,
    }


def _top_candidate_summary(
    *, job, tone: str,  # noqa: ANN001
) -> tuple[str, str, str, str, str, str]:
    """Pull (label, value, caption, pdb_key, judgement, position) for the
    design this mail should LEAD with.

    Returns six empty strings when the job has no candidate scores to
    surface (sequence-design tools, structure-prediction tools, failed
    runs). The caption comes from shared.score_legends; when no legend
    is registered for the chosen column the caption falls back to "".

    THE DESIGN IS DERIVED, NOT ``candidates[0]``. A container ranks on its
    ranking key, not on its bar, so the record it stores first can be one the
    tool itself drops. esmfold2-design job 2b917b54 stores a design at pI 11.95
    and ipTM 0.9556, which its own ``filter_status`` marks ``drop``, ahead of a
    pI 5.67 design at 0.9354 marked ``strict_pass`` — and this mail sent the
    reject's number under "0.75 or more is a credible designed interface". (The
    repo describes that design's sequence as a poly-leucine bundle in four other
    places, ``score_legends.py`` and ``meta.py`` among them; no sequence
    survives capture, so nothing here evidences it. The pI and the drop are in
    ``example/result.json``.)

    NAME THE SURFACE, NEVER NUMBER IT. This is THE COMPLETION EMAIL. The
    argument for the rule is not rehearsed here, because the rule is what
    survived three drafts of it: #248's own message gives two different totals
    in two paragraphs, so there is no ordinal for this class that a reader can
    check. A name needs no arithmetic, which is the whole point.

    It is the one that can reach a customer who never opened the site: the
    webhook path ``webhooks/modal.py`` -> ``complete_job`` -> here fires when
    the run finishes, where the results page and /jobs/compare wait to be
    opened. Note the caveat block below, which turns on the OPPOSITE fact —
    ``complete_job``'s other callers finalize long-STORED results (the inline
    poll in ``blueprints/jobs``, ``timeout_stuck_job``,
    ``scripts/finalize_stuck_job.py``, and ``reconcile_campaign_children`` in
    ``shared/compute_campaigns``), so "pushed" is true of the webhook caller and
    not of every caller.
    ``shared.jobs.headline_candidate`` is the chooser #248 (313b764) added for
    the compare page; its predicate is deliberately not re-derived here, because
    ``shared.ranking`` and it decide the same question and may not disagree.

    AND THE JUDGEMENT TRAVELS WITH THE NUMBER. Choosing better is not enough on
    a run where NOTHING clears the bar: ``headline_candidate`` then falls back
    to a design that fell short, and a legend saying what a good value means is
    read beside it as a claim that this is one. The fifth element is
    ``score_legends.verdict_text`` — THE single renderer, whose "below" branch
    also carries the ``unusable`` and ``unmeasured`` clauses that a hand-join of
    ``verdict.shortfalls`` drops. It is a SEPARATE return value and not appended
    to the caption on purpose, and the reason is ONE test, not the ceilings:
    ``test_the_caption_is_the_legend_and_nothing_invented`` asserts
    ``caption == legend["explanation"]`` as string equality, which appending
    would break. The ``_SLOT_LIMIT``/``_CAVEAT_LIMIT`` ceilings beside it would
    NOT catch it — they measure ``SCORE_LEGENDS`` and ``email_caption`` directly
    and never see this function's return value. Nothing bounds the length of the
    judgement line; ``gate_bar_text`` is short today and no test says so.

    ``candidate_records``, not ``result["candidates"]``: it unwraps the legacy
    ``result["output"]`` nesting, so a wrapped row is read and judged instead of
    rendering nothing, and it reads the ``designs[]`` shape — but see the
    :func:`shared.jobs.supports_headline_claim` call above it, which is what
    keeps that second half from turning this block on for tools whose
    ``designs[]`` is not a ranked list.
    """
    if tone != "success":
        return ("", "", "", "", "", "")
    result = getattr(job, "result", None) or {}
    if not isinstance(result, dict):
        return ("", "", "", "", "", "")

    from shared import score_legends  # noqa: PLC0415
    from shared.jobs import (  # noqa: PLC0415
        candidate_records,
        headline_candidate,
        supports_headline_claim,
    )

    tool_slug = getattr(job, "tool", "") or ""
    # THE RESULT FIRST, the stored preset only as a fallback — the order
    # blueprints/jobs.jobs_compare and templates/tools/esmfold2_design_results
    # resolve it in. A job's stored preset can be the default string while the
    # result records what the run actually did, and for a tool whose bar is
    # keyed on (tool, mode) the wrong answer here is no bar at all.
    #
    # THIS IS THE SECOND SPELLING OF ONE RULE AND SHOULD NOT SURVIVE.
    # ``score_legends.resolve_mode(tool, result, preset)`` says this plus a
    # guard (shared/score_legends.py::resolve_mode). Switching this line to it
    # is not a no-op — see the next paragraph — so it is left as a follow-up.
    #
    # The two are NOT identical and the difference is why theirs is the one to
    # keep: resolve_mode is guarded on MODE_GATE_COLUMNS, so for a tool with no
    # mode-scoped bar it hands back the preset untouched and never reads the
    # result at all. ``result_mode`` is tool-blind — it reads ``is_antibody``
    # off any dict — so this line can hand a non-moded tool a mode it never
    # had. Inert HERE, because the only consumers are gate_columns/judge/
    # verdict_text and those ignore the preset for a GATE_COLUMNS tool (probed
    # across six preset values on pxdesign, all six judged identically). Inert
    # is not correct, and a later consumer that used the value as a cohort key
    # would inherit the bug.
    mode = score_legends.result_mode(result) or getattr(job, "preset", None)

    # A "TOP DESIGN" CLAIM NEEDS SOMETHING THAT RANKED THE LIST.
    # :func:`shared.jobs.supports_headline_claim` is that rule: it refuses a
    # result whose ``candidates`` is not a per-candidate array (the
    # ``designs[]`` shapes are submission order, not a ranking) and a result
    # the recovery writer flagged ``backfilled``. No callout is sent for
    # either. ``test_a_recovered_run_gets_no_email_callout`` holds the flag
    # arm here; ``test_the_gate_reads_an_array_not_merely_a_present_key``
    # holds the shape arm. Both in tests/test_job_complete_email_headline.py.
    if not supports_headline_claim(result, tool_slug, mode):
        return ("", "", "", "", "", "")

    records = candidate_records(result)
    top, verdict = headline_candidate(records, tool_slug, preset=mode)
    if not isinstance(top, dict):
        return ("", "", "", "", "", "")

    scores = top.get("scores")
    if not isinstance(scores, dict) or not scores:
        # Some adapters inline the score at the candidate root instead of
        # under .scores. Fall back to a small allowlist of known keys.
        flat = {
            k: top.get(k)
            for k in ("iptm", "ipTM", "plddt", "pLDDT", "ptm", "i_pae")
            if isinstance(top.get(k), (int, float))
        }
        scores = flat or {}
    if not scores:
        return ("", "", "", "", "", "")

    # The caption underneath quotes the 80/90 band, so the number beside
    # it has to be on that scale. This mailed "pLDDT 0.830" directly above
    # "Above 80 is confidently folded".
    scores = {
        k: (_metric_glossary.plddt_on_100(v)
            if k in _metric_glossary.PLDDT_COLUMNS else v)
        for k, v in scores.items()
    }

    legends = score_legends.score_legends_for(tool_slug)

    # Prefer columns with a registered legend so the caption is
    # meaningful. Then fall back to the first numeric score we see.
    chosen_col = None
    for col in scores:
        if col in legends and isinstance(scores.get(col), (int, float)):
            chosen_col = col
            break
    if chosen_col is None:
        for col, val in scores.items():
            if isinstance(val, (int, float)):
                chosen_col = col
                break
    if chosen_col is None:
        return ("", "", "", "", "", "")

    value = scores[chosen_col]
    if isinstance(value, float):
        value_str = f"{value:.3f}"
    else:
        value_str = str(value)
    caption = ""
    legend = legends.get(chosen_col)
    if isinstance(legend, dict):
        # ``email_caption``, not ``legend["explanation"]`` and not
        # ``legend_text``. A legend's optional ``caveat`` says what an OLD
        # STORED result may hold, and THIS MAIL IS SENT ABOUT STORED RESULTS:
        # shared/jobs.complete_job is called by timeout_stuck_job (recovering
        # a result out of Storage), by the inline poll in
        # blueprints/jobs.job_status, and by scripts/finalize_stuck_job.py —
        # each of them arbitrarily long after the run. An earlier comment here
        # asserted the opposite ("its number always comes from the container
        # running now"), and all three paths were then driven with the
        # transport captured: each mailed a pre-deploy BoltzGen score
        # described as "the binder-to-target interface", uncaveated.
        #
        # ``email_caption`` appends the caveat when the caveat's own
        # antecedent holds for THIS job — for BoltzGen's, that the target names
        # more than one chain; for RFdiffusion's, that the job was created
        # before the container fix shipped. Both are conditions the legend
        # cannot evaluate, because a legend is keyed on ``(tool, column)`` and
        # never sees a job, and both are ones this function CAN, because it
        # holds the job. The date matters as much as the chain count: without
        # it every future RFdiffusion customer is mailed a note about a defect
        # their run does not have. The chain
        # comes from ``job.inputs`` (the value the run was SUBMITTED with),
        # not from a target row, which is editable and is overridden per
        # launch (templates/targets/launch.html: "Overrides the target default
        # for these runs only"). The date is ``job.created_at``, the same value
        # this mail already prints as "submitted ..." a few lines below.
        from shared.score_legends import email_caption  # noqa: PLC0415

        inputs = getattr(job, "inputs", None)
        target_chain = inputs.get("target_chain") if isinstance(inputs, dict) else None
        caption = email_caption(
            legend, target_chain, getattr(job, "created_at", None),
        )
    pdb_key = top.get("pdb_key") or ""
    if not isinstance(pdb_key, str):
        pdb_key = str(pdb_key)
    # SAY SO WHEN THIS IS NOT THE FIRST DESIGN LISTED. Deriving the headline
    # means this mail can lead with a design the results page does not, and it
    # said nothing about that. ``headline_candidate``'s docstring puts the
    # disclosure on the caller -- "the caller is expected to say which row it
    # picked when the two differ" -- and /jobs/compare does it.
    #
    # NO NUMBER, DELIBERATELY, and two earlier drafts of this block carried
    # one. The results table numbers its rows from the stored ``rank`` field
    # (components/candidate_table.html renders
    # ``cand.get('rank', loop.index)`` for a single run), and that field is
    # 0-based on this tool -- so a mail saying "design 2 of 2" sends the
    # customer to a page whose two rows are labelled 0 and 1. A positional
    # count is no better: it is right for the list and wrong for the page.
    # The tool's own results page already solved this by NAMING the fact
    # instead (templates/tools/esmfold2_design_results.html: "not the top row
    # below"), and this mail says the same thing in its own words. A name
    # needs no arithmetic and no per-tool base.
    #
    # Identity, matching blueprints/jobs.py, which computes the same offset for
    # /jobs/compare. Equality would give the same answer everywhere reachable
    # here -- ``headline_candidate`` returns the FIRST record satisfying its
    # predicate, so an earlier record equal to the pick would have been the
    # pick -- and no test distinguishes them. Identity is used because the
    # sibling does, not because a case is known.
    #
    # Falsy covers both position 0 (the pick IS first -- nothing to disclose,
    # the condition /jobs/compare gates its own line on) and None, which is
    # unreachable because ``headline_candidate`` returns an element of
    # ``records``.
    position = next((i for i, rec in enumerate(records) if rec is top), None)
    position_note = "not the first design listed" if position else ""

    # ``verdict_text``, not a hand-join of ``verdict.shortfalls``. That exact
    # shortcut is the one templates/jobs_compare.html records as its own
    # history — "hand-built two of the sentences, which is how the 'below' case
    # came to print its shortfall and swallow its ``unusable`` half" — and the
    # renderer's docstring says it is the ONLY one for the same reason. It
    # returns "" when there is no bar to name, including for a moded tool whose
    # mode did not resolve, so nothing renders rather than a bare "Meets".
    judgement = score_legends.verdict_text(tool_slug, verdict, preset=mode)
    if judgement and verdict.verdict == "below":
        # ``headline_candidate`` hands back a "below" record only as a
        # FALLBACK, after no record passed its predicate (see the loop in
        # shared/jobs.py under "NOT SHOWN TO FALL SHORT"). So on this mail —
        # which shows one design and no table — that verdict is the whole
        # run's answer, and saying only "pI 11.95, above 6" would read as one
        # design's problem. Same reading /jobs/compare prints.
        judgement = f"Nothing in this run clears the bar — {judgement}"
    return (str(chosen_col), value_str, caption, pdb_key, judgement,
            position_note)


def _next_step_for_job(
    *, job, base_url: str, tone: str,  # noqa: ANN001
) -> tuple[str, str]:
    """Resolve the natural next-step tool for a binder-design job.

    Uses the C3 SOURCE_TOOLS / DESTINATION_TOOLS mapping in
    shared.refold: tools that produce binder sequences AND a score of their
    own get ColabFold as the no-MSA orthogonal validator, while rfd4, which
    produces no score, gets Boltz-2 to cofold against its target. Returns
    ("", "") when no handoff applies (failed/empty result, or a tool not in
    SOURCE_TOOLS).
    """
    if tone != "success":
        return ("", "")
    try:
        from shared.refold import SOURCE_TOOLS  # noqa: PLC0415
    except Exception:
        return ("", "")
    tool_slug = getattr(job, "tool", "") or ""
    if tool_slug not in SOURCE_TOOLS:
        return ("", "")
    # rfd4 produces no score of its own (tools/rfd4/run_pipeline.py's
    # ``_upload_design`` streams no number), so the next step it needs is a
    # cofold against its target, not a standalone single-sequence fold. Every
    # other source tool here already ranks its own candidates -- AF2 for
    # rfdiffusion, bindcraft and pxdesign, refolding RMSD/ipTM/pLDDT for
    # boltzgen (tools/boltzgen/__init__.py:7-8) -- so for them the ColabFold
    # form is a second opinion on a number that already exists.
    dest_slug = "boltz2" if tool_slug == "rfd4" else "colabfold"
    # _label_for_tool is defined further down in the wallet-senders block;
    # it delegates to ``_tool_label``, whose map holds both destinations
    # reachable here ("colabfold" and "boltz2") and falls through to the raw
    # slug for anything it does not. Forward reference is fine since this
    # function is only invoked at email-send time.
    return f"{base_url}/tools/{dest_slug}", _label_for_tool(dest_slug)


def _tool_label(slug: str) -> str:
    """Map a slug back to a human label without depending on the registry.

    The job-complete email might be sent from a worker that hasn't
    imported the tool adapter modules; keep this self-contained.
    """
    # Every registered slug, copied from tools.base.all_adapters() at
    # edit time rather than imported -- the docstring above explains why
    # the runtime import is avoided. It previously held five entries, one
    # of which ("proteinmpnn") is not a slug any tool uses, so it covered
    # FOUR real slugs and the other TEN emailed customers their raw slug:
    # "Your mpnn run is done", "Your esmfold2-design run finished with no
    # candidates". (An earlier version of this comment said nine.)
    # test_every_registered_slug_gets_a_label pins the coverage.
    labels = {
        "af2": "AlphaFold2",
        "bindcraft": "BindCraft",
        "boltz2": "Boltz-2",
        "boltzgen": "BoltzGen",
        "colabfold": "ColabFold",
        "esmfold": "ESMFold",
        "esmfold2-design": "ESMFold2 design",
        "iggm": "IgGM",
        "mpnn": "ProteinMPNN",
        "opendde": "OpenDDE co-folding",
        "proteina": "Proteina-Complexa",
        "pxdesign": "PXDesign",
        # Written ahead of rfd4's registration, which landed at step 7A of
        # docs/scoping/RFD4-PROTEINA-SCOPE-2026-10-30.md; the coverage guard
        # reaches this key now and cost nothing while it did not -- the guard
        # checks that every registered slug HAS a label, not that every label
        # has a slug. This is the map a worker reads with no registry
        # imported, which is exactly the path that emailed raw slugs before.
        "rfd4": "RFD4-Proteina",
        "germinal": "Germinal",
        "rfantibody": "RFantibody",
        "rfdiffusion": "RFdiffusion",
    }
    return labels.get(slug, slug)


def _render_html(*, job, job_url: str, tone: str) -> str:  # noqa: ANN001
    """Plain HTML — no template engine to keep this email worker-portable."""
    summary = _result_summary(job, tone=tone)
    cost_line = _cost_breakdown_line(job, tone=tone)
    tool = _tool_label(job.tool)
    headline = {
        "success":   f"Your {tool} run is ready",
        "preflight": f"Your {tool} pre-flight passed",
        "empty":     f"Your {tool} run finished — {_empty_noun(job)}",
        "failed":    f"Your {tool} run failed",
    }[tone]
    # Two DIFFERENT conditions, deliberately. The colour is a did-this-go-well
    # signal and a passed pre-flight did go well, so it is green; the label
    # says what the link shows, and a validate run has no results to view.
    # Both halves pinned by test_inline_html_renders_preflight_headline_and_cta
    # (tests/test_proteina_validate_email.py): narrowing the colour or widening
    # the label each fails it on its own.
    cta_bg = "#1f9d55" if tone in ("success", "preflight") else "#525252"
    cta_label = "View results" if tone == "success" else "View job details"
    cta = (
        '<a href="' + job_url + '" '
        f'style="display:inline-block;padding:12px 22px;background:{cta_bg};'
        'color:#fff;text-decoration:none;border-radius:6px;font-weight:600;">'
        f"{cta_label}"
        "</a>"
    )
    cost_block = (
        f'<p style="font-size:13px;color:#666;margin:8px 0 0 0;">{cost_line}</p>'
        if cost_line else ""
    )
    return f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
                color:#1a1a1a;max-width:560px;margin:0 auto;padding:24px;">
      <h2 style="margin-top:0;">{headline}</h2>
      <p>{summary}</p>
      {cost_block}
      <p style="margin:24px 0;">{cta}</p>
      <hr style="border:none;border-top:1px solid #e5e5e5;margin:24px 0;">
      <p style="font-size:13px;color:#666;">
        Job <code>{job.id}</code> · preset <code>{job.preset}</code> ·
        submitted {(job.created_at or '')[:19]}
      </p>
      <p style="font-size:12px;color:#999;">
        Ranomics Tools — <a href="https://tools.ranomics.com" style="color:#999;">tools.ranomics.com</a>
      </p>
    </div>
    """.strip()


def _render_text(*, job, job_url: str, tone: str) -> str:  # noqa: ANN001
    summary = _result_summary(job, tone=tone)
    cost_line = _cost_breakdown_line(job, tone=tone)
    tool = _tool_label(job.tool)
    headline = {
        "success":   f"Your {tool} run is ready.",
        "preflight": f"Your {tool} pre-flight passed.",
        "empty":     f"Your {tool} run finished — {_empty_noun(job)}.",
        "failed":    f"Your {tool} run failed.",
    }[tone]
    link_label = "View results" if tone == "success" else "View job details"
    cost_block = f"{cost_line}\n\n" if cost_line else ""
    return (
        f"{headline}\n\n"
        f"{summary}\n\n"
        f"{cost_block}"
        f"{link_label}: {job_url}\n\n"
        f"Job {job.id} · preset {job.preset} · "
        f"submitted {(job.created_at or '')[:19]}\n\n"
        "Ranomics Tools — tools.ranomics.com"
    )


def _cost_breakdown_line(job, *, tone: str) -> str:  # noqa: ANN001
    """One-line cost summary for the completion email. Empty if no wallet ctx.

    Returns strings like ``"You were charged $0.52 (300 GPU-sec on
    A100-80GB)."`` -- 300 s at the A100-80GB rate through WALLET_MARKUP is
    $0.5243. The run's pre-run estimate is not printed.
    The "charged" figure is capped at the per-tool hard cap so absorbed
    variance does not surface here — the user only sees what their wallet
    actually paid.
    """
    if tone == "failed":
        # _result_summary already says "wallet was not charged" when
        # applicable; suppress to avoid contradiction.
        return ""
    wallet_ctx = (job.inputs or {}).get("_wallet") or {}
    if not isinstance(wallet_ctx, dict):
        return ""
    if not wallet_ctx.get("hold_tx_id"):
        return ""
    gpu_seconds = job.gpu_seconds_used or 0
    if gpu_seconds <= 0:
        return ""
    try:
        from shared.wallet import compute_charge_usd  # noqa: PLC0415
        from shared.wallet_estimates import (  # noqa: PLC0415
            compute_hard_cap,
            gpu_class_for_job,
        )
    except Exception:
        return ""
    # Must resolve EXACTLY as the settle path does (shared/jobs.py
    # _settle_wallet_hold_for_completed_job), including the job.result probe:
    # this recomputation is the figure printed whenever the ledger read below
    # finds no settled hold, so any divergence prints a "charged $X" the wallet
    # never took.
    reported = wallet_ctx.get("gpu_class")
    if isinstance(job.result, dict):
        candidate = job.result.get("gpu_class") or job.result.get("gpu_sku")
        if isinstance(candidate, str) and candidate:
            reported = candidate
    gpu_class = gpu_class_for_job(job.tool, reported)
    params = {
        k: v
        for k, v in (job.inputs or {}).items()
        if isinstance(k, str) and not k.startswith("_")
    }
    actual = compute_charge_usd(gpu_seconds, gpu_class)
    try:
        hard_cap = compute_hard_cap(job.tool, params)
        if actual > hard_cap:
            actual = hard_cap
    except Exception:
        pass
    # Once settled, the ledger net is what the wallet took; it differs from the
    # recomputation above when settle_hold absorbed an overrun the balance could
    # not cover (supabase/migrations/0020_wallet_corrections.sql, absorbed_variance).
    try:
        from shared.wallet import job_spend_by_hold  # noqa: PLC0415

        hold = str(wallet_ctx["hold_tx_id"])
        ledger = job_spend_by_hold(job.user_id, [hold]).get(hold)
        if ledger and ledger.get("settled"):
            actual = ledger["usd"]
    except Exception:
        pass
    from shared.run_notices import to_cents  # noqa: PLC0415

    return (
        f"You were charged ${to_cents(actual)} "
        f"({int(gpu_seconds)} GPU-sec on {gpu_class or 'GPU'})."
    )


def _handoff_source(campaign) -> Optional[tuple]:  # noqa: ANN001
    """``(label, id)`` of the parent this shortlist was picked on.

    No URL: those pages are owner-scoped, so a staff account cannot open
    them (/jobs and /targets 404 in blueprints/jobs.py::job_detail and
    blueprints/targets.py::target_detail; /campaigns redirects to its own
    runs list in blueprints/campaigns.py::compute_campaign_detail). The staff
    email links the admin page's designs table instead.

    Branches on ``submission_source``, not on whichever id happens to be set.
    The ``lab_campaigns_submission_source_shape`` CHECK requires each source to
    carry ITS OWN parent (a 'target' row must have source_target_id, a
    'campaign' row source_campaign_id, a 'web' row source_job_id) but it does
    NOT forbid the others being non-null, so "whichever id is set" is not a
    well-defined rule at the database level even though the writers in this
    codebase only ever populate one.

    Returns None for an 'api' row, which has no upstream page in this product.
    Every attribute is read through ``getattr``: this function is reached from
    a best-effort email path that must not raise on a partially built row.
    """
    source = str(getattr(campaign, "submission_source", "") or "web")
    if source == "target":
        tid = getattr(campaign, "source_target_id", None)
        return ("Target", tid) if tid else None
    if source == "campaign":
        cid = getattr(campaign, "source_campaign_id", None)
        return ("Run", cid) if cid else None
    if source == "web":
        jid = getattr(campaign, "source_job_id", None)
        return ("Source job", jid) if jid else None
    return None


def _source_tools_line(source_tools) -> str:  # noqa: ANN001
    """``"rfdiffusion (4), pxdesign (3)"`` from ``{slug: design_count}``.

    Ordered by count descending, then slug, so the same shortlist always
    renders the same string. Empty when there is nothing to say, which the
    callers below test rather than printing a bare label.
    """
    if not source_tools:
        return ""
    items = [(str(k), int(v)) for k, v in dict(source_tools).items() if v]
    items.sort(key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{slug} ({n})" for slug, n in items)


# Customer vocabulary for the assay a lab_campaigns row records. The keys are
# the three values the assay_type CHECK in migration 0011 accepts, which is
# also shared.campaigns.ASSAY_TYPES.
_ASSAY_CUSTOMER_LABELS = {
    "yeast_display": "yeast display",
    "mammalian_display": "mammalian display",
    "dms": "deep mutational scanning",
}


def _assay_customer_label(assay_type) -> str:  # noqa: ANN001
    """Lower-case, mid-sentence assay name for CUSTOMER copy, or ``""``.

    ``""`` is returned for anything outside ``_ASSAY_CUSTOMER_LABELS``, which
    the caller handles by dropping the adjective: "your scoping request"
    rather than a raw enum or the word None. That branch is unreachable from
    any row the database currently holds -- assay_type is NOT NULL and CHECKed
    to those three values (migration 0011) and every writer validates against
    ASSAY_TYPES before insert -- so it is cover for a future widening of that
    CHECK, not for today's data.

    Deliberately NOT the ``.replace('_', ' ').title()`` transform used for the
    staff Assay rows below: that renders 'dms' as "Dms", and title case is
    wrong for a phrase sitting mid-sentence after the word "your".

    Takes the value rather than the campaign, so the caller can read the
    attribute through ``getattr`` with a default and this helper cannot raise
    on a row that lacks it. That is narrower than the sender being None-safe:
    the sender still calls ``.title()`` on ``budget_band`` unguarded.
    """
    return _ASSAY_CUSTOMER_LABELS.get(str(assay_type or "").strip(), "")


def send_campaign_submitted_emails(
    *, campaign, user_email: str, source_tools=None, dropped: int = 0,  # noqa: ANN001
    truncated: int = 0,
) -> None:
    """Send user confirmation + internal staff notification on campaign submit.

    ``source_tools`` is an optional ``{tool_slug: design_count}`` map over the
    ACCEPTED shortlist. Supplied by the target branch, where the shortlist
    spans tools and the spread is the whole point; omitted by the campaign and
    single-job branches, which have exactly one tool by construction
    (``compute_campaigns.tool`` is NOT NULL) and would only print it back.

    ``dropped`` is how many DISTINCT designs the caller REJECTED before
    creating this campaign; ``truncated`` is how many REFS its per-request cap
    discarded before it looked at them at all. Both messages otherwise report
    the accepted count with nothing to compare it against, so a user who
    starred ten designs reads "7 candidates" as the number they chose, and ops
    reads it as the whole order (register item A-7). Zero for both is the
    overwhelmingly common case and prints nothing.

    THEY ARE TWO ARGUMENTS BECAUSE THEY COUNT DIFFERENT THINGS IN DIFFERENT
    UNITS. ``dropped`` is designs, deduped and decided one at a time by the
    write path; ``truncated`` is refs, because the tail past the cap is never
    parsed into pairs. Summing them would force one sentence to be wrong about
    half of what it counts, and would put a design count and a ref count under
    one noun.

    Earlier rounds justified the split as "opposite remedies" and gave the
    truncated half a retry instruction. That was wrong twice over at the time:
    the shortlist was never cleared, so a second send carried the identical
    refs, and the route is ``@idempotent()`` besides. The instruction is back,
    in one form only -- ``blueprints/lab_projects.py::campaign_detail`` now
    hands the browser the refs THIS request covered and the browser un-stars
    exactly those (register item A89), so what stays starred is the remainder.
    This body carries no list of what the request covers, so its sentence points
    at the page that does rather than standing alone; see the note at the
    ``truncated`` branch.

    WHAT ``dropped`` MAY CLAIM, and why it can be blunt. BOTH ref callers refuse
    the whole submission rather than reporting a shortfall they could not decide
    (a job read that never completed; on the target arm also a campaign id set
    that came back short), so every design counted here was refused by a check
    that ran to completion. That is what makes "rejected", rather than "we could
    not confirm", an honest word for it. This function does not enforce that --
    it is a property of the callers -- so a caller passing ``dropped`` without
    such a gate makes the sentence below false. ALL THREE CALLERS NOW HAVE ONE:
    A91 gave the legacy single-job arm the same shape, refusing the whole
    submission with ``?handoff=unverified`` when its parent ``read_job`` comes
    back UNAVAILABLE, decided above the loop that rejects any individual design.
    Before that it read through ``get_job``, which cannot tell an unreadable row
    from an absent one, so it could not have had the gate and correctly passed
    no ``dropped`` count. ``truncated`` never needed the gate; that arm omitted
    it because it never counted at all, which A91 fixed in the same change.

    WHAT THE COPY MAY CLAIM. Nothing here observes the Storage bucket, so no
    sentence below asserts that any PDB was written:
    ``stage_campaign_candidates`` silently skips a candidate that resolves to
    no bytes, and the caller swallows ``StorageError`` per source job. The
    verified fact is what the ROW names -- ``candidate_refs`` on the two ref
    arms, ``candidate_indices`` on the job arm, deduped at the write path on all
    three -- so the copy says the request "covers" N designs rather than that N
    "were sent". The index check behind that is CONDITIONAL rather than
    universal: every arm skips it when ``candidate_count`` answers ``None``
    (register item A107), which is a second reason "covers" is the strongest
    word available here.

    Best-effort: failures are logged but not raised to the caller.
    """
    from shared.auth import STAFF_EMAILS  # noqa: PLC0415

    base_url  = os.environ.get("PUBLIC_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    from_addr = os.environ.get("EMAIL_FROM", DEFAULT_FROM)
    api_key   = os.environ.get("RESEND_API_KEY", "").strip()

    # THE COUNTS RIDE THIS LINK, for the same reason they ride the redirect's:
    # `campaign_detail` reads them off the query string and has no other source
    # for them, so a link without them reaches a page that shows the design list
    # and says nothing about what did NOT arrive. The `truncated` sentence below
    # sends the reader to this URL, so a bare one would point at a page missing
    # the very fact it was sent to explain.
    #
    # NOT `submitted=1`. That flag is what makes the page hand the browser its
    # covered refs to un-star, and an email opened days later is not a submit:
    # the reader may have re-starred a covered design on purpose since. It also
    # carries the "Scoping request submitted" banner, which is a statement about
    # the last few seconds. Both belong to the redirect and to nothing else.
    campaign_url = f"{base_url}/lab-projects/{campaign.id}"
    _params = []
    if dropped:
        _params.append(f"dropped={int(dropped)}")
    if truncated:
        _params.append(f"truncated={int(truncated)}")
    if _params:
        campaign_url += "?" + "&".join(_params)
    # `&` is a raw ampersand in the plain-text body and an entity in the HREF.
    # An unescaped `&` in an attribute is what an HTML parser resolves against
    # its entity table, and the parameter names here begin with `d` and `t`, so
    # the risk is a client that is stricter than a browser rather than a live
    # break. Only this URL can carry a query, so only this one is escaped.
    campaign_href = campaign_url.replace("&", "&amp;")
    source = _handoff_source(campaign)
    admin_url = f"{base_url}/admin/lab-projects/{campaign.id}"
    tools_line = _source_tools_line(source_tools)

    # Built here rather than inline in the staff table below. An f-string
    # nested inside another f-string's replacement field only parses on Python
    # 3.12+ (PEP 701), and this repo's deployed interpreter is chosen by a
    # nixpkgs pin rather than by runtime.txt, so the version this file runs on
    # is not something the file can assert.
    _td = 'style="color:#666;padding:4px 12px 4px 0;"'
    tools_row = (
        f"<tr><td {_td}>Designs from</td><td>{tools_line}</td></tr>"
        if tools_line else ""
    )
    source_row = ""
    if source:
        source_row = (
            f"<tr><td {_td}>{source[0]}</td>"
            f'<td><a href="{admin_url}#shortlisted-designs">{source[1]}</a></td></tr>'
        )

    # Shortlist size. A 'web' row carries candidate_indices; a 'campaign' or
    # 'target' row leaves that empty and keeps the shortlist in candidate_refs
    # (migration 0037), so reading candidate_indices alone reported "0
    # candidates" on BOTH the customer confirmation and the staff notify for
    # every campaign handoff.
    n_candidates = len(campaign.candidate_indices) or len(
        campaign.candidate_refs or []
    )

    # Built out here, not inline, for the PEP 701 reason given above: an
    # f-string nested in another f-string's replacement field does not parse on
    # every interpreter this can deploy onto.
    _sentences: list = []
    dropped_row = ""
    truncated_row = ""
    if dropped:
        _plural = "s" if dropped != 1 else ""
        # "matched to a DESIGN in the results", not "matched to the results":
        # the write paths reject on four grounds, and one of them is an index
        # past the end of an otherwise-legitimate run of this very parent.
        #
        # NAMES NO PARENT KIND. Both ref callers pass `dropped` -- the target arm
        # against "a design on this target", the campaign arm against "a child of
        # this compute campaign" -- and this function takes no parameter saying
        # which. A branch on `campaign.submission_source` would need a field this
        # module reads only through `getattr` (see _handoff_source), and its
        # else-arm would go stale on the next source added.
        _sentences.append(
            f"{dropped} starred design{_plural} could not be matched to a "
            f"design in the results this shortlist was built from and "
            f"{'were' if dropped != 1 else 'was'} left out. This request covers "
            f"{n_candidates} design{'s' if n_candidates != 1 else ''}."
        )
        dropped_row = (
            f"<tr><td {_td}>Not included</td><td>{dropped} "
            f"starred design{_plural} rejected</td></tr>"
        )
    if truncated:
        _tplural = "s" if truncated != 1 else ""
        _twas = "were" if truncated != 1 else "was"
        # "UP TO", because this number counts REFS and the sentence counts
        # DESIGNS. The tail past the cap is never parsed into (job, index)
        # pairs, so a repeat hiding in it cannot be subtracted and the figure is
        # an upper bound on the designs actually missing. The staff row below
        # keeps the exact unit ("refs"), which is why the two read differently.
        #
        # THE RETRY ADVICE IS ROUTED THROUGH THE CAMPAIGN PAGE, NOT GIVEN HERE.
        # This once said "star them again on the target page and send a second
        # request", and following it created a DUPLICATE PAID REQUEST: nothing
        # cleared the shortlist, the modal serialises it in stored order, so the
        # second POST carried the identical first 500 refs and the designs over
        # the limit were still over it. `campaign_detail` now hands the browser
        # the refs that request COVERED and the browser un-stars exactly those
        # (register item A89), so what is left starred is the remainder -- but
        # that happens in a browser nothing here can hear back from, and the
        # page's safeguard against a silent failure is that it prints the
        # designs the request already covers directly under the advice. This
        # email has no such list, so the instruction must not lead: it is
        # PREFIXED by "check your campaign page for what this request covers",
        # which sends the reader to the surface that does list them before it
        # tells them to do anything. `campaign_url` above carries the counts
        # that page needs to render the same disclosure this sentence makes.
        #
        # AND IT ASSERTS NOTHING ABOUT WHAT THAT PAGE RENDERS. "Check your
        # campaign page for what this request covers" is an instruction; "your
        # campaign page lists the designs" would be a claim about a panel
        # rendered under conditions this module does not evaluate and could only
        # duplicate. The server-side guarantee that makes the instruction sound
        # is narrower and is pinned in tests/test_lab_project_confirmation.py:
        # `_ordered_shortlist` never answers None for a row carrying a non-empty
        # shortlist column, and no caller passes `truncated` for a row that
        # carries an empty one.
        #
        # WHERE THE TWO OVERLAP, they must not drift: both tell the reader that
        # this request covers a fixed set, that the rest must be starred, and
        # that a second request sends them. What the page adds on top is the
        # designs THEMSELVES, listed. It is not the count: the `dropped`
        # sentence above prints `n_candidates` in this same body whenever that
        # branch fires, so the number is on both surfaces. The staff copy keeps
        # the exact ref count, so ops can still pick the rest up.
        #
        # NO DESIGN COUNT IN THIS SENTENCE. The page counts DISTINCT designs and
        # `n_candidates` above is the STORED length; they agree on every row
        # either ref arm writes, because those arms dedupe before persisting.
        # This is NOT a drift protection -- the `dropped` sentence a few lines
        # up already prints `n_candidates` in this same body, so the number is
        # on both surfaces whenever both branches fire. It is here because the
        # sentence has no list to count against: the page states its own count
        # next to its own designs, and a bare figure here would be one more
        # number the reader cannot reconcile.
        _sentences.append(
            f"Up to {truncated} further starred design{_tplural} {_twas} over "
            f"the per-request limit and {_twas} not read. Check your project "
            f"page for what this request covers, then star the rest and send a "
            f"second request; the Ranomics team has the shortfall as well."
        )
        truncated_row = (
            f"<tr><td {_td}>Over the limit</td><td>{truncated} "
            f"starred ref{_tplural} past the per-request cap</td></tr>"
        )
    dropped_note_html = "".join(
        '<p style="color:#8a5a00;background:#fff6e5;border-radius:6px;'
        f'padding:10px 12px;">{s}</p>'
        for s in _sentences
    )
    dropped_note_text = ("\n" + "\n".join(_sentences) + "\n") if _sentences else ""

    # Customer copy names the assay THIS row records. The word was hardcoded
    # to "yeast display", so a mammalian_display or dms submission was
    # confirmed back with an assay the customer did not pick (A93). The
    # trailing space is folded into the local so the unknown case degrades to
    # "your scoping request" without a second branch at the use site, and so
    # neither body needs an f-string nested in another f-string's replacement
    # field (the PEP 701 constraint noted above).
    _assay = _assay_customer_label(getattr(campaign, "assay_type", None))
    assay_phrase = f"{_assay} " if _assay else ""
    # Sentence-initial in the plain-text body, mid-sentence in the HTML, so the
    # capitalised form is built once here. `.capitalize()` is safe on every
    # value of the map because all three labels are already lower case.
    assay_text_lead = (
        f"{assay_phrase.capitalize()}scoping request received"
        if assay_phrase else "Scoping request received"
    )
    # Staff vocabulary, unchanged for all three values the CHECK permits
    # ('yeast_display' -> "Yeast Display", 'dms' -> "Dms"). Read through
    # getattr only so a row with no usable assay_type prints an em dash instead
    # of raising: this used to be `campaign.assay_type.replace(...)` inline, and
    # an AttributeError there fires ABOVE the only try block in this function
    # (which wraps just the HTTP post), so it escaped into the callers' except
    # blocks and lost the customer confirmation as well as this notification.
    # Only assay_type is guarded here; the sibling budget_band.title() calls
    # below are not, so this does not make the function None-safe.
    _assay_staff = str(getattr(campaign, "assay_type", "") or "").replace("_", " ").title()
    assay_staff_label = _assay_staff or "—"

    # User confirmation
    # Subject deliberately carries NO assay: it never claimed one, so there is
    # nothing here to correct. The assay is in the opening paragraph of the
    # HTML body -- the <h2> above that paragraph names none either -- and in
    # the first line of the plain-text one.
    user_subject = f"Scoping request received — {campaign.target_name}"
    user_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
                color:#1a1a1a;max-width:560px;margin:0 auto;padding:24px;">
      <h2 style="margin-top:0;">Scoping request received</h2>
      <p>We've received your {assay_phrase}scoping request for
         <strong>{campaign.target_name}</strong> ({n_candidates}
         candidate{'s' if n_candidates != 1 else ''}).</p>
      {dropped_note_html}
      <p>The Ranomics team will review feasibility against current lab capacity
         and follow up within <strong>2 business days</strong>.</p>
      <p style="margin:24px 0;">
        <a href="{campaign_href}"
           style="display:inline-block;padding:12px 22px;background:#2B9E7E;
                  color:#fff;text-decoration:none;border-radius:6px;font-weight:600;">
          View project
        </a>
      </p>
      <hr style="border:none;border-top:1px solid #e5e5e5;margin:24px 0;">
      <p style="font-size:12px;color:#999;">
        Ranomics Tools — <a href="https://tools.ranomics.com" style="color:#999;">tools.ranomics.com</a>
      </p>
    </div>
    """.strip()
    # The count is in the FIRST LINE, not only in the HTML lead. The shortfall
    # note below it names a figure and compares it against the request size, so
    # a text body that never states the request size left that comparison
    # pointing at nothing (the note previously read "Only the 7 above were
    # sent" in a body with no 7 anywhere above it).
    # The assay is an ADDITION to this half, not a correction: the plain-text
    # body never named one. It is here so the two formats of one email agree.
    user_text = (
        f"{assay_text_lead} for {campaign.target_name} "
        f"({n_candidates} candidate{'s' if n_candidates != 1 else ''}).\n"
        f"{dropped_note_text}\n"
        "The Ranomics team will review and follow up within 2 business days.\n\n"
        f"View project: {campaign_url}\n\n"
        "Ranomics Tools — tools.ranomics.com"
    )

    # Staff notification
    staff_subject = f"New campaign: {campaign.target_name} from {user_email}"
    staff_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
                color:#1a1a1a;max-width:560px;margin:0 auto;padding:24px;">
      <h2 style="margin-top:0;">New scoping request</h2>
      <table style="font-size:14px;border-collapse:collapse;width:100%;">
        <tr><td style="color:#666;padding:4px 12px 4px 0;">Target</td>
            <td><strong>{campaign.target_name}</strong></td></tr>
        <tr><td style="color:#666;padding:4px 12px 4px 0;">From</td>
            <td>{user_email}</td></tr>
        <tr><td style="color:#666;padding:4px 12px 4px 0;">Assay</td>
            <td>{assay_staff_label}</td></tr>
        <tr><td style="color:#666;padding:4px 12px 4px 0;">Candidates</td>
            <td>{n_candidates}</td></tr>
        {dropped_row}
        {truncated_row}
        {tools_row}
        <tr><td style="color:#666;padding:4px 12px 4px 0;">Budget</td>
            <td>{campaign.budget_band.title()}</td></tr>
        {source_row}
      </table>
      <p style="margin:24px 0;">
        <a href="{admin_url}"
           style="display:inline-block;padding:12px 22px;background:#2B9E7E;
                  color:#fff;text-decoration:none;border-radius:6px;font-weight:600;">
          Review in admin
        </a>
      </p>
    </div>
    """.strip()

    staff_text = (
        f"New scoping request\n\n"
        f"Target: {campaign.target_name}\n"
        f"From: {user_email}\n"
        f"Assay: {assay_staff_label}\n"
        f"Candidates: {n_candidates}\n"
        + (f"Not included: {dropped} starred design(s) rejected\n"
           if dropped else "")
        + (f"Over the limit: {truncated} starred ref(s) past the "
           f"per-request cap\n" if truncated else "")
        + (f"Designs from: {tools_line}\n" if tools_line else "")
        + f"Budget: {campaign.budget_band.title()}\n"
        + (f"{source[0]}: {source[1]}\n" if source else "")
        + f"\nReview in admin: {admin_url}\n"
    )

    if not api_key:
        logger.info(
            "EMAIL (no key) campaign_submitted: user=%s target=%s id=%s",
            user_email, campaign.target_name, campaign.id,
        )
        return

    user_tag = f"campaign_submitted user={getattr(campaign, 'user_id', '')}"
    for to_addr, subject, html_body, text_body, log_tag in [
        (user_email, user_subject, user_html, user_text, user_tag),
        (list(STAFF_EMAILS), staff_subject, staff_html, staff_text,
         "campaign_submitted_staff"),
    ]:
        try:
            to_list = to_addr if isinstance(to_addr, list) else [to_addr]
            requests.post(
                RESEND_ENDPOINT,
                json={"from": from_addr, "to": to_list, "subject": subject,
                      "html": html_body, "text": text_body,
                      "tags": _resend_tags(log_tag)},
                headers={"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json"},
                timeout=10,
            )
        except Exception:
            logger.warning("send_campaign_submitted_emails failed", exc_info=True)


def send_campaign_status_email(*, campaign, user_email: str, prev_status: str) -> None:
    """Notify the submitter that their campaign status changed.

    Best-effort: failures are logged but not raised.
    """
    base_url  = os.environ.get("PUBLIC_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    from_addr = os.environ.get("EMAIL_FROM", DEFAULT_FROM)
    api_key   = os.environ.get("RESEND_API_KEY", "").strip()

    campaign_url = f"{base_url}/lab-projects/{campaign.id}"
    status_label = campaign.status.replace("_", " ").title()
    subject      = f"Your lab project has been {status_label.lower()} — {campaign.target_name}"

    note_block = ""
    if campaign.notes_internal:
        note_block = f"<p><strong>Note from Ranomics:</strong> {campaign.notes_internal}</p>"

    html_body = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
                color:#1a1a1a;max-width:560px;margin:0 auto;padding:24px;">
      <h2 style="margin-top:0;">Project update: {status_label}</h2>
      <p>Your scoping request for <strong>{campaign.target_name}</strong>
         has moved to <strong>{status_label}</strong>.</p>
      {note_block}
      <p style="margin:24px 0;">
        <a href="{campaign_url}"
           style="display:inline-block;padding:12px 22px;background:#2B9E7E;
                  color:#fff;text-decoration:none;border-radius:6px;font-weight:600;">
          View project
        </a>
      </p>
      <hr style="border:none;border-top:1px solid #e5e5e5;margin:24px 0;">
      <p style="font-size:12px;color:#999;">
        Ranomics Tools — <a href="https://tools.ranomics.com" style="color:#999;">tools.ranomics.com</a>
      </p>
    </div>
    """.strip()

    if not api_key:
        logger.info(
            "EMAIL (no key) campaign_status: user=%s status=%s id=%s",
            user_email, campaign.status, campaign.id,
        )
        return

    try:
        requests.post(
            RESEND_ENDPOINT,
            json={"from": from_addr, "to": [user_email], "subject": subject,
                  "html": html_body, "text": html_body,
                  "tags": _resend_tags(
                      f"campaign_status user={getattr(campaign, 'user_id', '')}"
                  )},
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            timeout=10,
        )
    except Exception:
        logger.warning("send_campaign_status_email failed", exc_info=True)


def send_workspace_cap_warning(
    *,
    user_email: str,
    workspace,
) -> bool:
    """Notify a customer that their Workspace has crossed 80% of cap.

    Triggered when ``shared.workspaces.charge_for_job`` reports a
    crossed warning threshold. Pre-emptive: warns before the hard 100%
    block so the user can wrap up in-flight design. Legacy Workspace
    holders only (the Workspace product is retired); the forward path is
    now a self-serve campaign funded from the wallet, not an XL upsell.

    Best-effort: returns False on missing config or send failure.
    """
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    base_url = os.environ.get("PUBLIC_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    from_addr = os.environ.get("EMAIL_FROM", DEFAULT_FROM)

    workspace_url = f"{base_url}/workspaces/{workspace.id}"
    target_label = workspace.target_label or workspace.target_pdb_id
    pct_used = workspace.pct_used
    remaining_usd = workspace.remaining_usd
    cap_usd = workspace.modal_cap_usd

    subject = f"Your Workspace is at {pct_used:.0f}% — {target_label}"

    sku_label = (
        "Target Workspace XL"
        if workspace.sku == "workspace_xl"
        else "Target Workspace"
    )
    campaigns_url = f"{base_url}/campaigns/new"
    wallet_cta = f"""
      <p style="margin:18px 0 0 0; font-size:14px;">
        Want to keep designing beyond this target? Run any tool self-serve,
        funded from your wallet, with unlimited design count. A large ask
        becomes a full-size run on any target.
      </p>
      <p style="margin:10px 0 0 0;">
        <a href="{campaigns_url}" style="color:#2B9E7E;">Start a full-size run →</a>
      </p>
    """

    html_body = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
                color:#1a1a1a;max-width:560px;margin:0 auto;padding:24px;">
      <h2 style="margin-top:0;">Workspace at {pct_used:.0f}%</h2>
      <p>Your <strong>{sku_label}</strong> for <strong>{target_label}</strong>
         has used {pct_used:.0f}% of its compute budget. About
         <strong>${remaining_usd:.2f}</strong> of Modal compute remains
         (cap ${cap_usd:.2f}).</p>
      <p>Designs will stop dispatching once the cap is reached — but you
         can keep using anything already finished, and the Workspace stays
         readable until it expires.</p>
      <p style="margin:18px 0;">
        <a href="{workspace_url}"
           style="display:inline-block;padding:12px 22px;background:#2B9E7E;
                  color:#fff;text-decoration:none;border-radius:6px;font-weight:600;">
          Open Workspace
        </a>
      </p>
      {wallet_cta}
      <hr style="border:none;border-top:1px solid #e5e5e5;margin:24px 0;">
      <p style="font-size:12px;color:#999;">
        Ranomics Tools — <a href="https://tools.ranomics.com" style="color:#999;">
        tools.ranomics.com</a>
      </p>
    </div>
    """.strip()

    text_body = (
        f"Your {sku_label} for {target_label} is at {pct_used:.0f}% of "
        f"compute budget (${remaining_usd:.2f} remaining of ${cap_usd:.2f}).\n\n"
        f"Open the Workspace: {workspace_url}\n\n"
        f"Keep designing self-serve, funded from your wallet. "
        f"Start a full-size run: {base_url}/campaigns/new\n\n"
        "Ranomics Tools — tools.ranomics.com"
    )

    return _send_simple(
        api_key=api_key,
        from_addr=from_addr,
        to_email=user_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        log_tag=f"workspace_warn ws={workspace.id}",
    )


def send_daily_digest(
    *,
    to_email: str,
    subject: str,
    html_body: str,
    payload_summary: Optional[dict] = None,
) -> bool:
    """Send the daily activity digest.

    Plain wrapper around the existing Resend helper. The HTML body is
    rendered upstream in ``cron.daily_digest.render_digest_html`` so
    this layer just handles delivery + logging.

    Returns True on confirmed send. Failures are logged but the caller
    does not need to special-case them — the digest is best-effort.
    """
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_addr = os.environ.get("EMAIL_FROM", DEFAULT_FROM)
    # Plain-text version mirrors the headline of the HTML body. Email
    # clients that strip HTML still see the key counts at a glance.
    summary = payload_summary or {}
    text_body = (
        f"{subject}\n\n"
        f"New signups: {summary.get('signups', 0)}\n"
        f"Rejected:    {summary.get('rejections', 0)}\n"
        f"Tool runs:   {summary.get('runs', 0)}\n"
        f"Active users:{summary.get('active_users', 0)}\n\n"
        "Open in a HTML-capable client for the full breakdown."
    )
    return _send_simple(
        api_key=api_key,
        from_addr=from_addr,
        to_email=to_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        log_tag="daily_digest",
    )


def send_reengagement_email(
    *,
    user_email: str,
    candidate,  # noqa: ANN001 — cron.reengagement.Candidate
    base_url: str,
) -> bool:
    """C6 — re-engagement email for a user with credits sitting unused.

    Reads the suggestion list off ``candidate.suggestions`` (built by
    the sweep) and the user's balance off ``candidate.balance_usd``.
    Returns True on confirmed send. Raises ``RecipientRejected`` when Resend
    refuses the address; other failures are logged and return False.
    """
    from cron.reengagement import UTM_CAMPAIGN, _with_utm  # noqa: PLC0415

    subject = "You have credits sitting unused"
    unsub = unsubscribe_url(getattr(candidate, "user_id", ""))
    if not unsub:
        return False
    suggestions = list(getattr(candidate, "suggestions", []) or [])
    context = {
        "unsubscribe_url": unsub,
        "base_url":    base_url,
        "balance_usd": _money(getattr(candidate, "balance_usd", 0) or 0, "down"),
        "never_ran":   not getattr(candidate, "last_job_at", ""),
        "tools_url":   _with_utm(f"{base_url}/tools", campaign=UTM_CAMPAIGN),
        "suggestions": suggestions,
    }
    try:
        html_body = _render_template("reengagement.html", **context)
        text_body = _render_template("reengagement.txt", **context)
    except Exception:
        logger.warning(
            "reengagement template render failed for user %s",
            getattr(candidate, "user_id", "?"), exc_info=True,
        )
        return False
    return _post_resend(
        to_email=user_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        log_tag=f"reengagement user={getattr(candidate, 'user_id', '?')}",
        unsubscribe_link=unsub,
        raise_on_rejected_recipient=True,
    )


def send_abandoned_cart_email(*, candidate, base_url: str) -> bool:  # noqa: ANN001
    """Abandoned-cart email (cron/abandoned_cart.py), English only.

    Returns True on confirmed send. Raises ``RecipientRejected`` when Resend
    refuses the address; other failures are logged and return False.
    """
    from cron.abandoned_cart import with_utm  # noqa: PLC0415
    from shared.feature_flags import wechat_pay_enabled  # noqa: PLC0415

    unsub = unsubscribe_url(candidate.user_id)
    if not unsub:
        return False
    tool, label = candidate.tool, candidate.tool_label
    if tool and label:
        subject = f"Your {label} run is waiting"
        tool_url = with_utm(f"{base_url}/tools/{tool}")
        topup_url = with_utm(f"{base_url}/account/wallet/topup?tool={tool}")
    else:
        subject = "Your Ranomics Tools run is waiting"
        label = ""
        tool_url = with_utm(f"{base_url}/tools")
        topup_url = with_utm(f"{base_url}/account/wallet/topup")
    context = {
        "unsubscribe_url": unsub,
        "base_url": base_url,
        "tool_label": label,
        "tool_url": tool_url,
        "topup_url": topup_url,
        "wechat_pay": wechat_pay_enabled(),
    }
    try:
        html_body = _render_template("abandoned_cart.html", **context)
        text_body = _render_template("abandoned_cart.txt", **context)
    except Exception:
        logger.warning("abandoned_cart template render failed for user %s",
                       candidate.user_id, exc_info=True)
        return False
    return _post_resend(
        to_email=candidate.email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        log_tag=f"abandoned_cart user={candidate.user_id}",
        unsubscribe_link=unsub,
        raise_on_rejected_recipient=True,
    )


def _send_simple(
    *,
    api_key: str,
    from_addr: str,
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str,
    log_tag: str,
) -> bool:
    """Shared Resend POST helper for workspace emails."""
    if not api_key:
        logger.info("EMAIL (no RESEND_API_KEY): %s to=%s subject=%r",
                    log_tag, to_email, subject)
        return False
    try:
        response = requests.post(
            RESEND_ENDPOINT,
            json={
                "from": from_addr,
                "to": [to_email],
                "subject": subject,
                "html": html_body,
                "text": text_body,
                "tags": _resend_tags(log_tag),
            },
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=10,
        )
    except Exception:
        logger.warning("Resend POST failed for %s", log_tag, exc_info=True)
        return False
    if response.status_code >= 300:
        logger.warning(
            "Resend non-2xx for %s: HTTP %d body=%s",
            log_tag, response.status_code, response.text[:200],
        )
        return False
    logger.info("Email sent: %s to=%s (resend id=%s)",
                log_tag, to_email,
                (response.json() or {}).get("id"))
    return True


def _result_tone(job) -> str:  # noqa: ANN001
    """Return ``"success"``, ``"preflight"``, ``"empty"``, or ``"failed"``.

    ``empty`` covers the soft-fail case: the pipeline ran end-to-end but
    produced no usable output (every design rejected by the post-pipeline
    filter, MPNN returned no sequences, etc.). The job row is technically
    ``status="succeeded"`` but the user has nothing to look at.

    ``preflight`` is a run that was never going to produce output: a
    proteina ``validate`` dry-run designs nothing by construction, so it
    lands on the same zero-candidate payload as ``empty`` while meaning the
    opposite. The check runs FIRST for that reason -- both match, and the
    one that describes a passing run has to win.
    """
    if job.status != "succeeded":
        return "failed"
    if _is_preflight_result(job):
        return "preflight"
    if _is_empty_result(job):
        return "empty"
    return "success"


def _is_preflight_result(job) -> bool:  # noqa: ANN001
    """True for a succeeded run of a preset that designs nothing by design.

    Keyed on the job row, not on the result payload: ``preset`` is a NOT
    NULL column (supabase/migrations/0005_tool_jobs.sql:29) read straight
    off the row (shared/jobs.py::ToolJob.from_row), while the payload is
    whatever the container echoed back.

    That is safe because the row's preset is the SAME VALUE that chose the
    container's branch, not an independent label that could drift from it.
    One ``preset.slug`` feeds both: ``blueprints/tools.py::tool_submit``
    writes it to the row via ``create_job(preset=...)`` and hands the same
    slug to ``modal_client.submit``, which stamps it into the payload as
    both ``tier`` and ``job_tier``
    (``gpu/modal_client.py::ModalClient._build_payload``) -- and the
    container derives its own ``preset`` from exactly those
    (``tools/proteina/run_pipeline.py::_run_shard``) before testing it. So a
    row reading ``validate`` ran ``run_validate``, and a row reading anything
    else did not. ``_run_shard`` dispatches to ``run_validate`` and returns
    from that arm, and ``tools/proteina/run_pipeline.py::run_validate``
    writes ``"candidates": []`` on its only success path -- so a succeeded
    validate job is ALWAYS zero-candidate.
    Its problem path writes a FAILED payload and ``sys.exit(1)``s instead of
    reaching that write; either way this helper is never consulted for it,
    because ``_result_tone`` tests ``status != "succeeded"`` first. (How a
    non-zero container exit becomes ``status="failed"`` is the job-runner's
    contract, not traced here.)

    ``tool`` is part of the key even though ``validate`` is today the only
    preset slug of that name across ``tools/*/__init__.py`` (verified by
    enumerating every ``slug="..."`` in that glob, 2026-09-11). The copy
    this gate selects names proteina's three specific checks, so a future
    tool adopting the slug must not inherit it.
    """
    return (
        getattr(job, "tool", "") == "proteina"
        and getattr(job, "preset", "") == "validate"
    )


# Keys that describe how a run went, not what it produced. A payload made
# only of these carries no output by any reading, present or future -- see
# the metadata-only branch in _is_empty_result.
_RUN_METADATA_KEYS = frozenset({
    "status", "tier", "preset", "runtime_seconds", "gpu_seconds",
    "provider_job_id", "job_id", "designs_total", "designs_completed",
    "n_failures", "sample", "step", "cycle",
})


def _is_empty_result(job) -> bool:  # noqa: ANN001
    """True when a succeeded job's result payload contains no useful output.

    Recognised "useful output" shapes:
      * ``sequences`` (sequence-design tools — MPNN, future LigandMPNN)
      * ``candidates`` (composite binder tools — RFantibody, RFdiffusion,
        BoltzGen, BindCraft, PXDesign)
      * ``designs`` (opendde, boltz2, iggm; af2, colabfold and esmfold
        too, in their ``batch`` preset) — added after a review found
        that a zero-design run fell past every branch to the "treated as
        a real success" default below and emailed the customer "0
        candidates returned with real scores and downloadable PDBs"
        under a green View results button
      * ``pdb_b64`` (structure-prediction tools — AF2, ColabFold, ESMFold)

    A tool whose result shape is not recognised is still treated as a
    real success — we'd rather show the user a working page than
    misclassify a future tool's output. That default is pinned by
    test_succeeded_with_unknown_shape_is_success and is deliberate.

    The one carve-out is a payload built ONLY of _RUN_METADATA_KEYS, which
    has no output key of any kind rather than an unfamiliar one.
    """
    from shared.jobs import is_candidate_array  # noqa: PLC0415

    result = job.result or {}
    if not isinstance(result, dict):
        return False
    if not result:
        # {} or None. NOT a shape question, so it belongs above the shape
        # branches: templates/job_detail.html:282 gates the whole results
        # section on `job.result`, so the page renders no results block at
        # all. Calling that a success sent the customer a green "View
        # results" button, "validate the top design", and a summary saying
        # the results are on the job page -- to a page with none.
        return True
    seqs = result.get("sequences")
    if is_candidate_array(seqs):
        return len(seqs) == 0
    cands = result.get("candidates")
    if is_candidate_array(cands):
        return len(cands) == 0
    designs = result.get("designs")
    if is_candidate_array(designs):
        return len(designs) == 0
    # Keyed on PRESENCE, like the three branches above, not on truthiness.
    # The old line here was ``if result.get("pdb_b64"): return False`` --
    # and "pdb_b64" is not in _RUN_METADATA_KEYS, so a truthy payload
    # carrying it reached the same ``return False`` at the bottom either
    # way. The branch decided nothing, which left a blank structure on the
    # success path: "your run is ready" over a green View results, to a
    # page whose viewer and Download PDB are both gated on a truthy
    # pdb_b64 (templates/tools/af2_results.html:130,244) and a download
    # route that answers 404 without one
    # (blueprints/jobs.py::af2_download_pdb).
    # No pipeline writes that payload today -- the three run_pipeline.py
    # files all _fail instead (tools/af2:699, tools/colabfold:763,
    # tools/esmfold:787), and the batch preset writes "designs", caught
    # one branch up -- so this closes the gap "designs" reached production
    # through rather than a live path.
    # A MISSING key stays untouched by design: tools/colabfold/meta.py::EXAMPLE
    # ships a payload with no pdb_b64 at all, and an unrecognised shape keeps
    # the forward-compat default below.
    # TestSucceededFoldWithNoStructure pins both sides.
    if "pdb_b64" in result:
        return _is_structureless(result)
    # Truthy with no recognised shape. The forward-compat default here is
    # DELIBERATE and stays: test_succeeded_with_unknown_shape_is_success
    # pins "unknown shapes default to success -- never empty", so a future
    # tool with real output is never told it produced nothing.
    #
    # But the live defect is not a future tool's shape. It is a payload
    # carrying ONLY run metadata -- {"tier": "pilot",
    # "runtime_seconds": 90}. gpu/modal_client.py::_interpret_pipeline_return
    # builds it from a pipeline return carrying tier/runtime_seconds and no
    # domain keys, either flat or beside an empty "output" dict. (An
    # "output": {} with no wrapper-level tier yields {} instead, which the
    # falsy branch above catches -- both were executed against that
    # function.) tests/test_email_failure_copy.py::TestResultTone::
    # test_an_unreadable_payload_asserts_nothing_about_it pins the
    # classification. The page agrees: job_detail renders its results block
    # for any truthy result and that block reads candidate_records, so it
    # shows "Candidates (0)". Calling that a success sent "your run is
    # ready", a green View results button and "validate the top design"
    # over a page saying it returned none.
    #
    # So: metadata-only is empty, anything carrying an unrecognised KEY is
    # still a success. Narrow on purpose -- it fixes the live path without
    # touching the decision the test above records.
    if set(result) <= _RUN_METADATA_KEYS:
        return True
    return False


def _result_summary(job, *, tone: str) -> str:  # noqa: ANN001
    from shared.jobs import is_candidate_array  # noqa: PLC0415

    if tone == "failed":
        err = job.error or {}
        if isinstance(err, dict):
            detail = err.get("detail") or err.get("message") or "see job page for details"
        else:
            detail = str(err)
        # Failed jobs that consumed no GPU time, or whose failure class is
        # refunded, get their wallet hold released
        # (shared/jobs.py::_settle_wallet_hold_for_completed_job), billing the
        # user nothing. A refunded run can still carry GPU seconds; they
        # debit neither the wallet nor the Workspace cap
        # (shared/jobs.py::_charge_workspace_for_completed_job). Surface that reassurance in
        # the email body for jobs that actually carried a hold; free smoke
        # runs skip the message since no charge was ever possible.
        # ``failure_notice`` makes the decision. It also covers 'timeout'
        # and 'cancelled', which the previous ``job.status == "failed"``
        # gate here excluded: every
        # non-succeeded status takes this tone (see _result_tone), so a
        # refunded timeout used to be told nothing about the money.
        from shared.jobs import failure_notice  # noqa: PLC0415

        notice = failure_notice(job) or {}
        if notice.get("refunded"):
            return (
                f"The run did not complete; your wallet was not charged. "
                f"Detail: {detail}"
            )
        return f"The run did not complete: {detail}"

    if tone == "preflight":
        # Says what the check PROVED and what it did not, and names no
        # remediation levers. Worded to match the page this mail links to --
        # the `job.preset == 'validate'` arm of
        # templates/tools/proteina_results.html. That arm is NOT on this
        # branch: it lands with be8e410 + a7845a1, which at the time of
        # writing are unmerged. Until both are on main the two halves of this
        # defect are fixed independently, and the page still tells a validate
        # operator their search found nothing.
        #
        # Three things stay OUT of this copy on purpose:
        #  * the adapter's "checks your target + config load" (the
        #    ``validate`` Preset in tools/proteina/__init__.py::adapter) --
        #    the target half is false, run_validate reads no target;
        #  * the empty-tone levers (binder length / hotspots / more
        #    designs), false here for the same reasons they were cut from
        #    the page in a7845a1;
        #  * any money claim. The preset LABEL says free (that same
        #    Preset's ``label``) but nothing in this module
        #    enforces that, and _cost_breakdown_line below is this mail's
        #    only voice on cost: it suppresses itself on the failed tone
        #    (its ``tone == "failed"`` arm), whose summary is the one other
        #    branch here that mentions money (``_result_summary``'s
        #    ``no_charge`` arm). This branch adds no second voice, so the
        #    summary and the cost line can never disagree.
        #    (Whether a validate run is in fact free is NOT settled here:
        #    estimated_cost_for_tool has no validate exemption and
        #    wallet_guard skips the hold only at an estimate of <= 0
        #    (shared/wallet_guard.py::requires_wallet, its ``free_run``
        #    arm), so the "No wallet charge" in that Preset's description
        #    is unverified. Deliberately left alone -- a billing question
        #    with its own blast radius, not email copy.)
        return (
            "Pre-flight passed: the design container is ready — the pipeline "
            "package imports, every variant config is present, and a model "
            "checkpoint is mounted. This dry-run designs nothing, so zero "
            "candidates is the expected result here, not a failed search. It "
            "clears the environment, not your target — nothing in this run "
            "inspects the target itself. Re-run with one of the design "
            "variants to produce binders."
        )

    if tone == "empty":
        if stopped_for_balance(job):
            return "The run stopped before any design finished."
        result = job.result or {}
        if not result or not isinstance(result, dict):
            # Nothing to read, so remediation advice would be a guess. The
            # copy below prescribes "binder length, hotspot list, number of
            # designs" -- knobs ProteinMPNN's form does not have (its
            # design parameter is num_seq_per_target) and AF2's does not
            # either. Before the falsy branch in _is_empty_result, {} on
            # those tools took the success path and never reached it.
            return (
                "The run finished but returned no output. See the job "
                "page, or rerun it."
            )
        seqs = result.get("sequences")
        if is_candidate_array(seqs):
            return (
                "The run finished but no sequences were returned. See the job "
                "page for details, or rerun with different parameters."
            )
        # Same carve-out as the two above, for the same reason: the
        # candidates copy prescribes "binder length, hotspot list, number
        # of designs", knobs a fold form does not offer. Shares the
        # predicate with the classifier and the headline, so a future
        # payload carrying BOTH a real pdb_b64 and an empty designs list
        # takes the candidates copy rather than being told there is no
        # structure.
        if _is_structureless(result):
            return (
                "The run finished but no structure was returned. See the job "
                "page for details, or rerun it."
            )
        return (
            "The pipeline finished but produced no passing candidates. This "
            "can happen for difficult targets or when a small design budget "
            "leaves no room to filter — see the job page for the per-design "
            "scores, then try expanding binder length, hotspot list, or "
            "number of designs."
        )

    # tone == "success" — empty-result cases were already handled above.
    result = job.result or {}
    if not isinstance(result, dict):
        return "Run finished — see the job page for results."

    # Sequence-design tools (D1 MPNN, future LigandMPNN): 'sequences[]'.
    seqs = result.get("sequences")
    if is_candidate_array(seqs):
        n = len(seqs)
        return (
            f"{n} sequence{'s' if n != 1 else ''} returned with score and "
            "recovery — see the job page."
        )

    # Structure-prediction tools (D2 AF2, D3 ColabFold, D4 ESMFold):
    # 'pdb_b64' + 'mean_plddt' (and optionally 'iptm'/'ptm').
    if result.get("pdb_b64"):
        # Normalised for the same reason the job page is: esmfold stores
        # this on 0-1, af2 and colabfold on 0-100, and an email reading
        # "mean pLDDT 0.4" is unreadable against the 70/50 thresholds
        # every other surface uses. See metric_glossary.plddt_on_100.
        plddt = _metric_glossary.plddt_on_100(result.get("mean_plddt"))
        if isinstance(plddt, (int, float)):
            return (
                f"Structure prediction complete (mean pLDDT {plddt:.1f}). "
                "PDB and per-residue metrics on the job page."
            )
        return (
            "Structure prediction complete — PDB and metrics on the job page."
        )

    # Composite binder-design tools (RFantibody, BindCraft, BoltzGen,
    # PXDesign, RFdiffusion): 'candidates[]'. candidate_records also covers the
    # designs-only shape (boltz2, iggm), which reaches this fallthrough without
    # a root-level pdb_b64 and would otherwise report "0 candidates returned"
    # in an otherwise-successful completion email.
    from shared.jobs import candidate_records  # noqa: PLC0415
    cands = candidate_records(result)
    n = len(cands)
    if not n:
        # Reached ONLY when _is_empty_result did not recognise the shape:
        # every recognised empty payload takes the "empty" tone above. The
        # old line here said "0 candidates returned with real scores and
        # downloadable PDBs" -- three specific assertions about a payload
        # this branch exists because it could not read.
        #
        # Reached by an unrecognised SHAPE, not by {}: _is_empty_result now
        # returns True for a falsy result, so {} takes the "empty" tone
        # instead (test_an_unreadable_payload_asserts_nothing_about_it).
        # The live route is a truthy payload whose keys this module does
        # not know, which defaults to success on purpose.
        return "Your run finished. The results are on the job page."

    label = f"{n} candidate{'s' if n != 1 else ''} returned with real scores"

    # The count does not imply the download, so the clause AND ITS OWN
    # NUMBER are read off the rows. The page shows an em dash in its 3D
    # and Structure columns unless a row carries pdb_key or
    # pdb_content_b64 (candidate_table.html, has_pdb), so those two keys
    # are what this reads -- and a per-row pdb_b64 is deliberately not a
    # third. That gate ignores it, so honouring it here would promise a
    # file the page does not offer
    # (test_the_page_ignores_a_bare_pdb_b64_row). The page's use_url leg
    # also requires ``not is_example``, which no mail can reach: that is
    # ``job_id == 'example'`` and a mailed job's id is a uuid.
    #
    # Live, not defensive. tools/esmfold2_design/run_pipeline.py appends
    # one row per designed sequence with
    # ``pdb_key, pdb_stored = _save_complex_pdb(...)`` and no ``continue``,
    # and that key is None both when the bucket holds no complex and when
    # the PDB write raises. The second is per-design, so it produces the
    # mixed shape as readily as the empty one, and the file never writes
    # pdb_content_b64 at all. Pinned by
    # test_the_live_esmfold2_design_shape_is_not_promised_a_download and
    # test_the_mails_structure_count_is_what_the_page_will_serve.
    #
    # Not narrowable to pdb_key alone, though six results templates
    # (af2, boltz2, colabfold, esmfold, iggm, opendde) rebuild each row
    # without pdb_content_b64 and so gate on pdb_key only: the shapes
    # that do use the inline leg reach the macro unreshaped.
    #
    # Unread rather than ruled out: the five container-side tools have no
    # run_pipeline.py in this repo, and a committed example fixture is
    # not a stand-in for one.
    n_structures = sum(
        1
        for c in cands
        if isinstance(c, dict)
        and (c.get("pdb_key") or c.get("pdb_content_b64"))
    )

    # "structures", not "PDBs": boltzgen writes .cif for most rows (#252).
    noun = (
        "a downloadable structure" if n_structures == 1
        else "downloadable structures"
    )

    if n_structures == n:
        return f"{label} and {noun}."

    if n_structures:
        # n stays in the sentence because it is what the run produced.
        return f"{label}; {n_structures} with {noun}."

    return f"{label} — see the job page."


# ===========================================================================
# Wallet email senders (Wave 2)
# ===========================================================================
# Real Resend-backed implementations for the 11 user-facing senders that the
# wallet machinery (``shared.wallet``, ``shared.wallet_funnel``, the Stripe
# webhook handler) calls by name. Plus two internal Slack alerters.
#
# All senders accept their typed kwargs plus ``**_extra`` so the wallet code
# can pass extras forward without TypeError. Returns ``True`` on confirmed
# send, ``False`` on missing config or any failure. Best effort: failures are
# logged but never raise to the caller.
# ---------------------------------------------------------------------------

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

import jinja2

_TEMPLATES_ROOT = Path(__file__).resolve().parents[1] / "templates" / "email"
_jinja_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(_TEMPLATES_ROOT)),
    autoescape=jinja2.select_autoescape(["html", "htm", "xml"]),
    trim_blocks=False,
    lstrip_blocks=False,
)


# ---------------------------------------------------------------------------
# Tool label for the wallet senders
# ---------------------------------------------------------------------------


def _label_for_tool(slug: Optional[str]) -> str:
    """Return a human-readable tool label, falling back to the slug.

    Delegates to _tool_label. This used to be a SECOND table, and it
    went stale: it held eleven entries, two of them ("proteinmpnn",
    "alphafold2") slugs no tool uses, and was missing boltz2,
    esmfold2-design, iggm, opendde and proteina -- so a capped OpenDDE
    run mailed "Your opendde run was blocked by the per job spend cap".
    Extending only _tool_label (commit e2649a6) fixed the job-complete
    mail and left these two senders on the stale copy.
    test_every_registered_slug_gets_a_label pins the coverage.
    """
    if not slug:
        return "tool"
    return _tool_label(slug)


# ---------------------------------------------------------------------------
# Money formatting
# ---------------------------------------------------------------------------


_MONEY_DIRECTIONS = ("down", "up", "nearest")


def _money(amount, direction: str = "nearest") -> str:
    """Format any numeric type as a plain dollar amount string.

    ``direction`` picks the rounding, matching the server-side display helpers:
    ``"down"`` for a balance or a cap (``display_balance_usd``), ``"up"`` for a
    cost, a spend or a required top-up (``display_cost_usd``), ``"nearest"``
    (the default) for a figure that is neither, such as a credit granted or a
    fixed advertised amount. Outbound email was the fourth class of money
    surface found in this review and the first outside ``templates/``; if you
    add a figure here, pick its direction deliberately.

    The default is named ``"nearest"`` and not ``"exact"``: it rounds to
    NEAREST, so calling it exact would have made it sound like
    ``display_ledger_usd``, which is a different behaviour entirely.

    Unknown directions RAISE. A template that names a missing helper is a hard
    ``UndefinedError``, so the server side cannot fail silently; a bare string
    compare here would have let ``_money(bal, "DOWN")`` fall through to NEAREST
    and quietly reintroduce the defect this argument exists to remove.

    Returns the integer form when the value is whole (e.g. "5"), else two
    decimals (e.g. "12.50"). Used in template variables so the rendered email
    body says "$5" instead of "$5.00" for the minimum top-up.
    """
    if direction not in _MONEY_DIRECTIONS:
        raise ValueError(
            f"unknown money direction {direction!r}; use one of "
            f"{_MONEY_DIRECTIONS}"
        )
    if amount is None:
        return "0"
    try:
        d = Decimal(str(amount))
    except Exception:
        return str(amount)
    if d == d.to_integral_value():
        return str(int(d))
    if direction == "down":
        # A balance rounds DOWN. `{d:.2f}` rounds to NEAREST, so a wallet
        # holding $24.4950 was told it had "$24.50".
        return str(d.quantize(Decimal("0.01"), rounding=ROUND_FLOOR))
    if direction == "up":
        # A cost or a required top-up rounds UP: never quote less than is
        # actually taken. Matches display_cost_usd.
        return str(d.quantize(Decimal("0.01"), rounding=ROUND_CEILING))
    return f"{d:.2f}"


# ---------------------------------------------------------------------------
# Template rendering
# ---------------------------------------------------------------------------


def _render_template(template_name: str, **context) -> str:
    """Render a Jinja2 template from ``templates/email/`` with ``context``.

    Uses a standalone Jinja2 environment so callers do not need a Flask
    app context (these senders run from worker/cron paths as well as
    request paths).
    """
    template = _jinja_env.get_template(template_name)
    return template.render(**context)


def _html_to_text(html: str) -> str:
    """Strip HTML tags + Jinja comments + collapse whitespace for the text part.

    Quick and deliberately dumb: replaces ``<br>``/``</p>`` with newlines,
    drops every other tag. Email clients that prefer text/plain still get a
    legible message even though the HTML version is the canonical body.
    """
    import re  # noqa: PLC0415

    txt = re.sub(r"\{#.*?#\}", "", html, flags=re.S)
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"(?i)</p>", "\n\n", txt)
    txt = re.sub(r"(?i)</h[1-6]>", "\n\n", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = re.sub(r"&nbsp;", " ", txt)
    txt = re.sub(r"&amp;", "&", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


# ---------------------------------------------------------------------------
# Resend transport
# ---------------------------------------------------------------------------


def _from_address() -> str:
    """Resolve the from-address.

    The plan dispatch prompt referenced ``RESEND_FROM_TRANSACTIONAL``; the
    existing codebase uses ``EMAIL_FROM``. Honour ``RESEND_FROM_TRANSACTIONAL``
    when set, fall back to the existing ``EMAIL_FROM`` so we stay compatible
    with the older senders in this module and the Railway env that is already
    deployed.
    """
    override = os.environ.get("RESEND_FROM_TRANSACTIONAL", "").strip()
    if override:
        return override
    return os.environ.get("EMAIL_FROM", DEFAULT_FROM)


def _support_email() -> str:
    return os.environ.get("SUPPORT_EMAIL", "info@ranomics.com").strip() or (
        "info@ranomics.com"
    )


def _base_url() -> str:
    return os.environ.get("PUBLIC_BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def _resolve_user_email(user_id: str) -> Optional[str]:
    """Look up the auth.users email for ``user_id`` via the service-role client.

    Mirrors ``shared.jobs._resolve_email_for_user`` so the wallet senders
    can be invoked with just a ``user_id`` (which is what the wallet code
    has on hand).
    """
    if not user_id:
        return None
    try:
        from shared.credits import get_service_client  # noqa: PLC0415

        client = get_service_client()
        if client is None:
            return None
        from shared.credits import list_all_auth_users  # noqa: PLC0415

        for user in list_all_auth_users(client):
            uid = getattr(user, "id", None) or (
                user.get("id") if isinstance(user, dict) else None
            )
            if uid == user_id:
                email = getattr(user, "email", None) or (
                    user.get("email") if isinstance(user, dict) else None
                )
                return email
    except Exception:
        logger.warning(
            "wallet email: could not resolve email for user %s",
            user_id, exc_info=True,
        )
    return None


_UNSUBSCRIBE_SALT = "email-unsubscribe"


def _unsubscribe_serializer():  # noqa: ANN202
    from itsdangerous import URLSafeSerializer  # noqa: PLC0415

    secret = os.environ.get("SESSION_SECRET_KEY", "").strip()
    return URLSafeSerializer(secret, salt=_UNSUBSCRIBE_SALT) if secret else None


def unsubscribe_url(user_id: str) -> Optional[str]:
    """Signed, non-expiring ``/email/unsubscribe/<token>`` link for ``user_id``.

    None when SESSION_SECRET_KEY is unset: the marketing senders then refuse
    to send rather than mail without a working unsubscribe link.
    """
    serializer = _unsubscribe_serializer()
    if serializer is None or not user_id:
        logger.warning("unsubscribe_url: SESSION_SECRET_KEY unset or no user id")
        return None
    return f"{_base_url()}/email/unsubscribe/{serializer.dumps(user_id)}"


def read_unsubscribe_token(token: str) -> Optional[str]:
    """The user id signed into ``token``, or None if it does not verify."""
    serializer = _unsubscribe_serializer()
    if serializer is None:
        return None
    try:
        user_id = serializer.loads(token)
    except Exception:
        return None
    return user_id if isinstance(user_id, str) and user_id else None


def _post_resend(
    *,
    to_email: str,
    subject: str,
    html_body: str,
    text_body: Optional[str] = None,
    log_tag: str,
    unsubscribe_link: Optional[str] = None,
    raise_on_rejected_recipient: bool = False,
) -> bool:
    """POST one message to Resend; return True on confirmed send.

    With ``raise_on_rejected_recipient`` a 422 whose message names the ``to``
    field raises ``RecipientRejected`` instead of returning False.

    ``unsubscribe_link`` marks a non-transactional email: it adds the RFC 8058
    List-Unsubscribe headers and an unsubscribe line to the text part (the
    HTML template renders its own footer link).
    """
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_addr = _from_address()
    if not api_key:
        logger.info(
            "EMAIL (no RESEND_API_KEY, skipping): %s to=%s subject=%r",
            log_tag, to_email, subject,
        )
        return False
    payload = {
        "from": from_addr,
        "to": [to_email],
        "subject": subject,
        "html": html_body,
        "text": text_body or _html_to_text(html_body),
        "tags": _resend_tags(log_tag),
    }
    if unsubscribe_link:
        payload["text"] += f"\n\nUnsubscribe: {unsubscribe_link}"
        payload["headers"] = {
            "List-Unsubscribe": f"<{unsubscribe_link}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    try:
        response = requests.post(
            RESEND_ENDPOINT,
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=10,
        )
    except Exception:
        logger.warning("Resend POST failed for %s", log_tag, exc_info=True)
        return False
    if response.status_code >= 300:
        logger.warning(
            "Resend non-2xx for %s: HTTP %d body=%s",
            log_tag, response.status_code, response.text[:200],
        )
        if raise_on_rejected_recipient and response.status_code == 422:
            try:
                message = str((response.json() or {}).get("message", ""))
            except Exception:
                message = ""
            if re.search(r"invalid\W+to\W+field", message, re.IGNORECASE):
                raise RecipientRejected(message)
        return False
    try:
        resend_id = (response.json() or {}).get("id")
    except Exception:
        resend_id = None
    logger.info(
        "Email sent: %s to=%s (resend id=%s)", log_tag, to_email, resend_id
    )
    return True


# ---------------------------------------------------------------------------
# Operator alert: new Platform API submission
# ---------------------------------------------------------------------------

# Operator-alert fan-out runs off the request thread, capped so a burst of
# Platform API submissions (or a stalled Resend) can never pile up unbounded
# threads — the same shed-when-full rule shared.events uses for analytics.
_OPERATOR_ALERT_INFLIGHT = threading.BoundedSemaphore(2)


def notify_operator_new_submission(
    *,
    experiment_id: Optional[str],
    name: Optional[str],
    experiment_type: Optional[str],
    target_name: Optional[str],
    sequence_count: int,
    submitter_user_id: Optional[str],
) -> None:
    """Fire-and-forget operator alert for a new Platform API submission.

    A customer submission via the MCP server / REST API
    (POST /api/v1/experiments) should never sit unseen. Emails
    OPERATOR_ALERT_EMAIL (default leo@ranomics.com) in a daemon thread so the
    API response is never delayed or failed by email latency; bounded by
    ``_post_resend``'s 10s timeout; a no-op without RESEND_API_KEY.
    Best-effort: every failure is swallowed and logged.

    Call only on a genuine create (HTTP 201), not on an idempotent replay —
    the caller is responsible for that distinction.
    """
    operator = (
        os.environ.get("OPERATOR_ALERT_EMAIL", "").strip()
        or "leo@ranomics.com"
    )

    if not _OPERATOR_ALERT_INFLIGHT.acquire(blocking=False):
        # Every slot busy — a Resend stall is in progress. Shed rather than
        # queue: an operator alert is best-effort and must never accumulate
        # work behind a downstream stall.
        logger.warning("operator submission alert shed (inflight full)")
        return

    def _send() -> None:
        try:
            from html import escape  # noqa: PLC0415

            exp = escape(str(experiment_id or "(unknown)"))
            disp_name = escape(str(name or "(unnamed)"))
            etype = escape(str(experiment_type or "unknown"))
            target = escape(str(target_name or "unknown"))
            submitter = escape(str(submitter_user_id or "unknown"))
            subject = f"New Platform API submission: {name or '(unnamed)'}"[:200]
            html_body = (
                "<p>A new experiment was submitted via the Ranomics "
                "Platform API (MCP / REST).</p>"
                "<ul>"
                f"<li><strong>Experiment:</strong> {disp_name} ({exp})</li>"
                f"<li><strong>Type:</strong> {etype}</li>"
                f"<li><strong>Target:</strong> {target}</li>"
                f"<li><strong>Sequences:</strong> {int(sequence_count)}</li>"
                f"<li><strong>Submitter user_id:</strong> {submitter}</li>"
                "</ul>"
                '<p>Review at '
                '<a href="https://tools.ranomics.com/admin/lab-projects">'
                "/admin/lab-projects</a>.</p>"
            )
            _post_resend(
                to_email=operator,
                subject=subject,
                html_body=html_body,
                log_tag="platform_submission_alert",
            )
        except Exception:
            logger.warning(
                "notify_operator_new_submission failed", exc_info=True
            )
        finally:
            _OPERATOR_ALERT_INFLIGHT.release()

    try:
        threading.Thread(
            target=_send, name="platform_submission_alert", daemon=True
        ).start()
    except Exception:
        # Could not start the thread — release the slot so it is not leaked.
        _OPERATOR_ALERT_INFLIGHT.release()
        logger.warning(
            "Could not start platform_submission_alert thread", exc_info=True
        )


# ---------------------------------------------------------------------------
# Wallet email senders. Signatures take typed kwargs plus **_extra so callers
# (the wallet, the Stripe webhook, the funnel module) can pass any forward
# compatible extras without TypeError. Existing call sites use kwargs only,
# so this is fully backward compatible with the stubs they previously called.
# ---------------------------------------------------------------------------


def send_welcome_email(
    *,
    user_id: str,
    **_extra: Any,
) -> bool:
    """Welcome email, no credit.

    Trigger: first time a ``user_wallets`` row is created. Caller dedupes.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info("send_welcome_email: no email for user %s; skipping", user_id)
        return False
    html = _render_template(
        "send_welcome.html",
        base_url=_base_url(),
        min_topup=_money(MIN_TOPUP_USD, "nearest"),
    )
    return _post_resend(
        to_email=email,
        subject="Welcome to Ranomics tools",
        html_body=html,
        log_tag=f"welcome user={user_id}",
    )


def send_signup_credit_expiring_email(
    *,
    user_id: str,
    remaining_usd,
    expires_at,
    **_extra: Any,
) -> bool:
    """One-time reminder that unspent signup credit is about to expire.

    Trigger: ``cron.signup_credit.run``, which claims the send first.
    Raises ``RecipientRejected`` when Resend refuses the address.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_signup_credit_expiring_email: no email for user %s", user_id
        )
        return False
    unsub = unsubscribe_url(user_id)
    if not unsub:
        return False
    credit_usd = _money(remaining_usd, "down")
    expires_on = f"{expires_at:%B} {expires_at.day}, {expires_at.year}"
    html = _render_template(
        "send_signup_credit_expiring.html",
        base_url=_base_url(),
        credit_usd=credit_usd,
        expires_on=expires_on,
        unsubscribe_url=unsub,
    )
    return _post_resend(
        to_email=email,
        subject=f"Your ${credit_usd} free credit expires on {expires_on}",
        html_body=html,
        log_tag=f"signup_credit_expiring user={user_id}",
        unsubscribe_link=unsub,
        raise_on_rejected_recipient=True,
    )


def send_topup_confirmation_email(
    *,
    user_id: str,
    amount_usd,
    new_balance_usd=None,
    **_extra: Any,
) -> bool:
    """Manual top up confirmation.

    Trigger: ``checkout.session.completed`` webhook for ``kind=topup``.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_topup_confirmation_email: no email for user %s", user_id
        )
        return False
    # Credit added and the resulting balance: both balance-like, so DOWN.
    # Overstating either overstates the user's position.
    amt = _money(amount_usd, "down")
    bal = _money(new_balance_usd if new_balance_usd is not None else amount_usd, "down")
    base_url = _base_url()
    subject = f"${amt} added to your Ranomics tools wallet"
    html = _render_template(
        "send_topup_confirmation.html",
        base_url=base_url,
        amount_usd=amt,
        new_balance_usd=bal,
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"topup_confirmation user={user_id}",
    )


def send_auto_reload_charged_email(
    *,
    user_id: str,
    amount_usd,
    new_balance_usd=None,
    **_extra: Any,
) -> bool:
    """Auto reload succeeded confirmation.

    Trigger: ``payment_intent.succeeded`` webhook for ``metadata.kind=auto_reload``.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_auto_reload_charged_email: no email for user %s", user_id
        )
        return False
    # `amt` is what was charged to the CARD, so it rounds UP; `bal` is the
    # resulting balance, so it rounds DOWN. Same line, opposite directions.
    amt = _money(amount_usd, "up")
    bal = _money(new_balance_usd if new_balance_usd is not None else amount_usd, "down")
    base_url = _base_url()
    subject = f"Auto reload added ${amt} to your Ranomics tools wallet"
    html = _render_template(
        "send_auto_reload_charged.html",
        base_url=base_url,
        amount_usd=amt,
        new_balance_usd=bal,
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"auto_reload_charged user={user_id}",
    )


_AUTO_RELOAD_REASON_LABELS = {
    "no_payment_method":    "no saved card on file",
    "no_amount_configured": "auto reload amount not set",
    "card_declined":        "the card was declined",
    "expired_card":         "the saved card is expired",
    "insufficient_funds":   "insufficient funds on the saved card",
}


def send_auto_reload_failed_email(
    *,
    user_id: str,
    reason: str = "",
    **_extra: Any,
) -> bool:
    """Auto reload PaymentIntent declined or no saved card.

    Trigger: ``payment_intent.payment_failed`` with ``kind=auto_reload``, OR
    ``_maybe_auto_reload`` finds no payment method.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_auto_reload_failed_email: no email for user %s", user_id
        )
        return False
    base_url = _base_url()
    reason_label = _AUTO_RELOAD_REASON_LABELS.get(
        reason, reason or "unknown reason"
    )
    subject = (
        "Auto reload could not complete on your Ranomics tools account"
    )
    html = _render_template(
        "send_auto_reload_failed.html",
        base_url=base_url,
        reason=reason_label,
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"auto_reload_failed user={user_id}",
    )


def send_auto_reload_rate_limited_email(
    *,
    user_id: str,
    reason: str = "",
    **_extra: Any,
) -> bool:
    """Auto reload skipped by a safety guard; no charge went out.

    ``reason`` is a lowercase clause spliced into the body, and it also
    switches the body off every mention of the 24h window, because on the
    unreadable-guard path there is no previous reload to wait a day from.

    No production code calls this by name: ``shared.wallet._send_email_safe``
    reaches it with a ``getattr`` on this module, so a search for callers
    finds only the tests, which do call it directly. The one production
    dispatch is in ``_mail_auto_reload_skipped``, and two paths reach that,
    both in ``shared.wallet``: the ``rate_limited`` branch of
    ``auto_reload_if_needed`` omits ``reason`` and gets the 24h wording;
    ``_refuse_auto_reload_unverified`` passes one.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_auto_reload_rate_limited_email: no email for user %s",
            user_id,
        )
        return False
    base_url = _base_url()
    subject = "Auto reload skipped on your Ranomics tools account"
    html = _render_template(
        "send_auto_reload_rate_limited.html",
        base_url=base_url,
        reason=reason,
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"auto_reload_rate_limited user={user_id}",
    )


def send_auto_reload_monthly_cap_email(
    *,
    user_id: str,
    total_usd,
    cap_usd,
    **_extra: Any,
) -> bool:
    """Auto reload paused: monthly cap reached."""
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_auto_reload_monthly_cap_email: no email for user %s",
            user_id,
        )
        return False
    base_url = _base_url()
    subject = "Auto reload paused for this month on your Ranomics tools account"
    html = _render_template(
        "send_auto_reload_monthly_cap.html",
        base_url=base_url,
        total_usd=_money(total_usd, "up"),
        cap_usd=_money(cap_usd, "down"),
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"auto_reload_monthly_cap user={user_id}",
    )


def send_low_balance_email(
    *,
    user_id: str,
    balance_usd,
    **_extra: Any,
) -> bool:
    """Balance dropped below low balance threshold.

    Trigger: the ``charge`` debit that takes ``balance_usd`` from $5 or more
    to under $5.
    The caller sends it only on the settle that takes the balance below
    the threshold (shared/wallet.py _post_settle_hooks); there is no time
    throttle.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_low_balance_email: no email for user %s", user_id
        )
        return False
    base_url = _base_url()
    subject = "Your Ranomics tools wallet balance is low"
    html = _render_template(
        "send_low_balance.html",
        base_url=base_url,
        # A61. The message whose ENTIRE purpose is to make the reader act on a
        # balance. A wallet holding $24.4950 was told "$24.50". An earlier pass
        # claimed to have fixed this and changed send_reengagement_email
        # instead, while the guard test named for THIS call site asserted the
        # other one's source text and stayed green.
        balance_usd=_money(balance_usd, "down"),
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"low_balance user={user_id}",
    )


def send_campaign_paused_email(
    *,
    user_id: str,
    campaign_id: str,
    campaign_name: str = "",
    **_extra: Any,
) -> bool:
    """A compute campaign paused because the wallet cannot fund the next chunk.

    Trigger: the campaign driver pauses a campaign into
    ``paused_insufficient_funds`` (fires once per pause event). The user tops up
    to resume; designs already produced stay downloadable meanwhile.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_campaign_paused_email: no email for user %s", user_id
        )
        return False
    base_url = _base_url()
    label = campaign_name.strip() or "Your full-size run"
    subject = f"{label} is paused: add funds to continue"
    html = _render_template(
        "send_campaign_paused.html",
        base_url=base_url,
        campaign_name=label,
        campaign_url=f"{base_url}/campaigns/{campaign_id}",
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"campaign_paused user={user_id} campaign={campaign_id}",
    )


def send_campaign_finished_email(
    *,
    user_email: str,
    campaign_id: str,
    campaign_name: str,
    final_status: str,
    succeeded: int,
    total: int,
) -> bool:
    """A compute campaign reached a terminal state.

    Trigger: :func:`shared.compute_campaigns._notify_campaign_finished`, called
    by whichever caller won the terminal CAS (the driver's finalize or the
    cron paused sweep). ``final_status`` is one of
    ``completed``, ``completed_with_failures`` or ``failed``. Counts are
    sub-jobs (batches), never designs.
    """
    base_url = _base_url()
    label = campaign_name.strip() or "Your full-size run"
    unfinished = max(total - succeeded, 0)
    if final_status == "completed":
        subject = f"{label} is done"
    elif final_status == "failed":
        subject = f"{label} failed"
    else:
        subject = f"{label} finished: {unfinished} of {total} batches did not finish"
    html = _render_template(
        "send_campaign_finished.html",
        base_url=base_url,
        campaign_name=label,
        campaign_url=f"{base_url}/campaigns/{campaign_id}",
        final_status=final_status,
        succeeded=succeeded,
        unfinished=unfinished,
        total=total,
    )
    return _post_resend(
        to_email=user_email,
        subject=subject,
        html_body=html,
        log_tag=f"campaign_finished campaign={campaign_id} status={final_status}",
    )


def send_job_capped_email(
    *,
    user_id: str,
    tool_slug: str = "",
    **_extra: Any,
) -> bool:
    """Submission blocked by per tool hard cap. Names no amount.

    Trigger: ``wallet_preflight`` returns ``job_exceeds_per_tool_cap`` or
    ``job_exceeds_self_serve_ceiling``.
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_job_capped_email: no email for user %s", user_id
        )
        return False
    label = _label_for_tool(tool_slug)
    base_url = _base_url()
    contact_url = (
        "https://ranomics.com/ranomics-contact?service=binder-pilot"
    )
    subject = (
        f"Your {label} run is too large to start"
    )
    html = _render_template(
        "send_job_capped.html",
        base_url=base_url,
        tool_label=label,
        contact_url=contact_url,
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"job_capped user={user_id} tool={tool_slug}",
    )


def send_pilot_intro_email(
    *,
    user_id: str,
    spent_30d_usd,
    **_extra: Any,
) -> bool:
    """Funnel: Binder Pilot intro.

    Trigger: 30 day spend crosses $1,000 (one shot, dedup via funnel_alerts).
    """
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_pilot_intro_email: no email for user %s", user_id
        )
        return False
    base_url = _base_url()
    subject = (
        "You are doing real work on Ranomics tools. "
        "Have you considered testing your binders in our lab?"
    )
    html = _render_template(
        "send_pilot_intro.html",
        base_url=base_url,
        spent_30d_usd=_money(spent_30d_usd, "up"),
        pilot_url="https://ranomics.com/binder-pilot",
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"pilot_intro user={user_id}",
    )


def send_wallet_frozen_email(
    *,
    user_id: str,
    dispute_id: str = "",
    **_extra: Any,
) -> bool:
    """Wallet frozen pending chargeback dispute review."""
    email = _resolve_user_email(user_id)
    if not email:
        logger.info(
            "send_wallet_frozen_email: no email for user %s", user_id
        )
        return False
    base_url = _base_url()
    subject = (
        "Your Ranomics tools wallet has been frozen pending dispute review"
    )
    html = _render_template(
        "send_wallet_frozen.html",
        base_url=base_url,
        dispute_id=dispute_id or "unknown",
        support_email=_support_email(),
    )
    return _post_resend(
        to_email=email,
        subject=subject,
        html_body=html,
        log_tag=f"wallet_frozen user={user_id} dispute={dispute_id}",
    )


# ---------------------------------------------------------------------------
# Internal Slack alerters
# ---------------------------------------------------------------------------
# These do not have HTML templates because they post to Slack via incoming
# webhook URLs. If the relevant env var is unset, the alerter logs the payload
# and returns False without raising.


def _post_slack(
    *,
    webhook_url: str,
    payload: dict,
    log_tag: str,
) -> bool:
    """POST a Slack incoming-webhook payload; return True on confirmed delivery.

    On missing webhook URL, logs and returns False. Never raises.
    """
    if not webhook_url:
        logger.info(
            "SLACK (no webhook URL, skipping): %s payload=%r", log_tag, payload
        )
        return False
    try:
        response = requests.post(
            webhook_url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
    except Exception:
        logger.warning("Slack POST failed for %s", log_tag, exc_info=True)
        return False
    if response.status_code >= 300:
        logger.warning(
            "Slack non-2xx for %s: HTTP %d body=%s",
            log_tag, response.status_code, response.text[:200],
        )
        return False
    logger.info("Slack delivered: %s", log_tag)
    return True


def _sales_slack_webhook() -> str:
    """Resolve the #sales-leads webhook URL.

    Honours both ``SLACK_SALES_WEBHOOK_URL`` (per dispatch prompt) and
    ``WALLET_FUNNEL_ALERT_SLACK_WEBHOOK_URL`` (per the plan's Railway env
    table). Either works; the dispatch-prompt name takes precedence when
    both are set.
    """
    return (
        os.environ.get("SLACK_SALES_WEBHOOK_URL", "").strip()
        or os.environ.get("WALLET_FUNNEL_ALERT_SLACK_WEBHOOK_URL", "").strip()
    )


def _ops_slack_webhook() -> str:
    """Resolve the #ops webhook URL."""
    return os.environ.get("SLACK_OPS_WEBHOOK_URL", "").strip()


def alert_sales_slack(
    *,
    user_id: str,
    spent_30d_usd,
    **_extra: Any,
) -> bool:
    """Internal Slack alert: pilot qualified lead (30 day spend >= $5000)."""
    email = _resolve_user_email(user_id) or "unknown"
    spent = _money(spent_30d_usd, "up")
    text = (
        ":fire: Pilot-qualified lead\n"
        f"User: {email} ({user_id})\n"
        f"30 day spend: ${spent}\n"
        f"Internal link: {_base_url()}/admin/users/{user_id}\n"
        "Outreach window: within 48h"
    )
    return _post_slack(
        webhook_url=_sales_slack_webhook(),
        payload={"text": text},
        log_tag=f"sales_slack user={user_id}",
    )


def alert_sales_slack_high(
    *,
    user_id: str,
    spent_30d_usd,
    **_extra: Any,
) -> bool:
    """Internal Slack alert: high value spend (30 day spend >= $10000)."""
    email = _resolve_user_email(user_id) or "unknown"
    spent = _money(spent_30d_usd, "up")
    text = (
        ":rotating_light: High value spend\n"
        f"User: {email} ({user_id})\n"
        f"30 day spend: ${spent}\n"
        f"Internal link: {_base_url()}/admin/users/{user_id}\n"
        "Outreach window: within 24h"
    )
    return _post_slack(
        webhook_url=_sales_slack_webhook(),
        payload={"text": text},
        log_tag=f"sales_slack_high user={user_id}",
    )


def alert_ops_slack(
    *,
    event: str = "",
    user_id: str = "",
    dispute_id: str = "",
    **_extra: Any,
) -> bool:
    """Internal ops Slack alert (wallet freeze, reconciliation drift, etc.)."""
    parts = [f":warning: ops event: {event or 'unspecified'}"]
    if user_id:
        parts.append(f"user: {user_id}")
    if dispute_id:
        parts.append(f"dispute: {dispute_id}")
    for k, v in (_extra or {}).items():
        parts.append(f"{k}: {v}")
    text = "\n".join(parts)
    return _post_slack(
        webhook_url=_ops_slack_webhook(),
        payload={"text": text},
        log_tag=f"ops_slack event={event} user={user_id}",
    )
