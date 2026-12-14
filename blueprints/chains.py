"""The binder campaign: two screens over the existing design and refold paths.

Phase 1 of docs/scoping/BINDER-CAMPAIGN-SCOPE-2026-12-07.md. ``shared/chains.py``
holds the lists, the stamp and the summed gate and records why each designer is
on the list; this module is the two pages and nothing else.

* ``GET /binder-campaign`` -- the shape question and the designer list. Each
  designer's button posts to that tool's OWN submit route
  (``blueprints/tools.py::tool_submit``), so there is no second code path that
  validates a form, stages a PDB, places a hold or submits to Modal.
* ``GET /binder-campaign/run/<job_id>`` -- the campaign page: the design run's
  designs, ranked by their Boltz-2 cofold score once step 2 lands.

Public and indexable, like the tool forms (decision D6): a stranger reads the
whole page and the run buttons become a sign-in link. NO MONEY FIGURE appears on
either screen (decision D7b), and neither says anything passed or failed
(``shared/design_quality.py``'s copy rule).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from flask import (
    Blueprint,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from shared.chains import campaign_shapes, cofold_n, cofold_n_for
from shared.credits import load_user_context
from shared.handoffs import get_handoff
from shared.jobs import candidate_records, get_job
from shared.refold_scores import cofold_scores_for_source, design_key

logger = logging.getLogger(__name__)

chains_bp = Blueprint("chains", __name__)


@chains_bp.route("/binder-campaign", methods=["GET"])
def binder_campaign():
    """The shape question and the designer list, with the target from a Scout
    handoff when one is named.

    Anonymous visitors get the same page and the same lists, with a sign-in
    link in place of the run buttons -- a login redirect cannot carry a POST
    back to a page, and the handoff is owner-scoped anyway. The SEO title and
    description are added on that render only, which is the pattern
    ``blueprints/tools.py::tool_form`` uses.
    """
    shapes = campaign_shapes()
    handoff_id = (request.args.get("handoff") or "").strip()

    if not session.get("user_email"):
        return render_template(
            "chains/campaign.html",
            authenticated=False,
            shapes=shapes,
            handoff=None,
            handoff_id=handoff_id,
            cofold_n=cofold_n(),
            page_title=(
                "One-click binder campaign | Design and score binders "
                "against your target | Ranomics"
            ),
            page_description=(
                "Pick the shape of binder you want, pick a designer, and run "
                "a design job that cofolds its own designs against your "
                "target on Boltz-2. Runs on a dedicated GPU through your "
                "browser, with no install."
            ),
        )

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    handoff = None
    if handoff_id:
        handoff = get_handoff(handoff_id, user_id=ctx.user_id)
    return render_template(
        "chains/campaign.html",
        authenticated=True,
        shapes=shapes,
        handoff=handoff,
        handoff_id=handoff_id,
        cofold_n=cofold_n(),
        hotspots=(
            ",".join(str(r) for r in handoff.hotspot_residues)
            if handoff is not None else ""
        ),
    )


def _campaign_rows(user_id: str, job) -> list[dict]:
    """One row per design of ``job``, ranked by the cofold score.

    The score comes from ``shared/refold_scores.py``, which joins the spawned
    Boltz-2 jobs back onto these rows on the FASTA header both sides build from
    the same two fields -- no new column, and the same join the run page uses.

    Order: designs with a measured number first, highest first, then the ones
    whose fold is still running, then the rest, each group keeping the source
    pipeline's own order. A design with no number is never ordered as though it
    scored zero. No count of how many "passed" is computed anywhere here
    (decision D4): a design tool's own confidence number is not the cofold
    quantity, so one bar is the only honest bar on this page.
    """
    scores = cofold_scores_for_source(user_id, job.id)
    rows: list[dict] = []
    for idx, cand in enumerate(candidate_records(job.result)):
        if not isinstance(cand, dict):
            continue
        key = design_key(cand, idx)
        entry = scores.get(key) if key else None
        rows.append({
            "name": key or f"design_{idx + 1}",
            "rank": cand.get("rank", idx + 1),
            "state": (entry or {}).get("state") or "",
            "iptm": (entry or {}).get("iptm"),
            "fold_job_id": (entry or {}).get("job_id") or "",
        })

    def _sort_key(row):
        if row["iptm"] is not None:
            return (0, -float(row["iptm"]))
        if row["state"] == "running":
            return (1, 0)
        return (2, 0)

    return sorted(rows, key=_sort_key)


@chains_bp.route("/binder-campaign/run/<job_id>", methods=["GET"])
def campaign_run(job_id: str):
    """The campaign page for one design run and the cofolds of its designs.

    Not a new status machine: the design run's own status is the campaign's
    first half, and each cofold's status is its own. A run that is not a
    campaign step is sent to its ordinary run page rather than rendered here,
    because every sentence on this page is about a chain.
    """
    if not session.get("user_email"):
        return redirect(url_for("auth.login", next=request.full_path))
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    job = get_job(job_id, user_id=ctx.user_id)
    if job is None:
        return render_template("404.html"), 404
    if cofold_n_for(job) <= 0:
        return redirect(url_for("jobs.job_detail", job_id=job.id))

    from blueprints.jobs import (  # noqa: PLC0415
        _parse_ts, design_progress, job_runtime,
    )

    now = datetime.now(timezone.utc)
    rows = _campaign_rows(ctx.user_id, job)
    designing = job.status in ("pending", "running")
    folding = [r["fold_job_id"] for r in rows if r["state"] == "running" and r["fold_job_id"]]
    # Folds COUNTED BY THE ROWS THAT HAVE ONE, not by scored plus running: a
    # fold that failed, timed out or was cancelled carries a state and no ipTM
    # (shared/refold_scores.py::_STATE_BY_STATUS, and the ipTM is read only for
    # a succeeded fold), so counting the two moving groups dropped it out of
    # both the numerator and the total. Round two found that: five folds with
    # one failed printed "1 of 4" while the table below said one did not
    # finish.
    folds_total = sum(1 for r in rows if r["state"])
    folds_back = sum(1 for r in rows if r["state"] and r["state"] != "running")
    scoring_not_started = (
        job.status == "succeeded"
        and bool(rows)
        and not any(r["state"] for r in rows)
    )
    # The spawn runs AFTER the terminal write (shared/jobs.py::
    # _spawn_chain_cofold returns unless the row already reads succeeded), so
    # between the run finishing and its first fold row there is a window with
    # nothing moving on this page -- and it is the window whose own panel asks
    # the reader to reload. Keep refreshing through it, bounded by the clock so
    # that a campaign whose scoring never started does not refresh for ever.
    completed = _parse_ts(getattr(job, "completed_at", None))
    just_finished = (
        scoring_not_started
        and completed is not None
        and (now - completed).total_seconds() < 180
    )
    return render_template(
        "chains/run.html",
        job=job,
        rows=rows,
        designing=designing,
        # The progress line, from what this route already holds: the
        # heartbeat's design count, the run's elapsed time, and how many
        # cofolds are running or scored. ``design_progress`` returns None for
        # a designer that writes no heartbeat, and the template then shows the
        # status and the elapsed time with no bar.
        progress=design_progress(job),
        runtime=job_runtime(job, now),
        folds_total=folds_total,
        folds_back=folds_back,
        # Reload only while something is still moving, so a finished campaign
        # is a static page (templates/chains/run.html's head_extra block).
        live=designing or bool(folding) or just_finished,
        # Step 2 has not started for a succeeded run with no fold on any row.
        # It is the state decision D2 describes: the designs are delivered and
        # the scoring was not funded, or the spawn could not reach Modal.
        scoring_not_started=scoring_not_started,
        folding_ids=folding,
    )
