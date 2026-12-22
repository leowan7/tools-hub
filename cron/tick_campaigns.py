"""Compute-campaign driver tick (authoritative backstop).

The campaign driver is normally advanced inline as each sub-job reaches a
terminal state (the hook in ``shared/jobs.complete_job`` / ``cancel_job``).
This cron is the backstop: it re-drives every in-flight campaign so that a
lost inline drive, a modal-submit-failed chunk, or a campaign that stalled
between waves still makes progress and eventually finalizes. Because
``drive_campaign`` is idempotent (DB uniqueness + CAS launch), running the
tick concurrently with the inline hook is safe.

CLI entry point::

    flask campaigns:tick

Scheduled separately via Railway cron, every 5 minutes (read from Railway on
2026-10-05; the schedule is outside the repo, see
docs/design/LIVE-CHARGING-2026-10-01.md, "§7 item 10: the cron").
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Campaign states the driver still has work to do on. Includes
# ``paused_insufficient_funds`` so the tick re-drives a starved campaign and
# resumes it the moment a top-up restores the balance (nothing else triggers a
# paused campaign — no in-flight child completes to fire the inline hook).
_ACTIVE_STATES = ("funded", "running", "completing", "paused_insufficient_funds")

# Round-robin fairness (plan section 6a): when ONE user runs several campaigns at
# once, they share a single wallet balance and the per-user in-flight cap. Driving
# them in a fixed order lets the first campaign grab the shared balance every tick
# and starve the others. So we interleave a user's campaigns, letting each launch
# at most _ROUND_ROBIN_DISPATCH_CAP chunks per round, cycling until a full round
# launches nothing (all paused / at capacity / finalized). A lone campaign is
# driven at full concurrency as before. _MAX_ROUNDS bounds the tick; the per-user
# in-flight cap (GLOBAL_USER_INFLIGHT_CAP, enforced inside drive_campaign) binds
# first in practice.
_ROUND_ROBIN_DISPATCH_CAP = 4
_MAX_ROUNDS = 16

# Pagination bounds for active compute_campaigns lookup (strictly below
# PostgREST max_rows = 1000 so a full page is never itself a silent clamp).
_POSTGREST_MAX_ROWS = 1000
_CAMPAIGN_PAGE_SIZE = 500
_MAX_CAMPAIGN_PAGES = 200
assert _CAMPAIGN_PAGE_SIZE < _POSTGREST_MAX_ROWS


# Wall-clock budget for one collect pass. A poll is bounded at
# gpu/modal_client.py::_MODAL_CALL_TIMEOUT_SEC, so the pass ends at most one
# poll after this.
_COLLECT_BUDGET_S = 120


def collect_finished_jobs(*, modal_client=None, max_poll: int = 64) -> int:  # noqa: ANN001
    """Poll up to ``max_poll`` unfinished single jobs, oldest first, and
    settle the ones Modal has finished. Returns how many polls wrote to a row.

    A tool that returns its result inline is otherwise collected only by
    ``blueprints/jobs.py::job_status``, which runs when the job page is open.
    This applies the same branches (``blueprints/jobs.py::settle_from_poll``)
    with ``inline_only=True``. A ``running`` poll is skipped, so a queued row
    stays ``pending`` for cron/sweep_stuck_jobs.py's 30-minute pending arm.
    Campaign children are left to
    ``shared/compute_campaigns.py::reconcile_campaign_children``.
    """
    import time  # noqa: PLC0415

    from blueprints.jobs import settle_from_poll  # noqa: PLC0415
    from shared.credits import get_service_client  # noqa: PLC0415
    from shared.jobs import ToolJob  # noqa: PLC0415

    client = get_service_client()
    if client is None:
        return 0
    # ponytail: oldest first with a cap, so more than max_poll unfinished
    # single jobs would starve the newest; raise the cap if that is ever seen.
    rows = (
        client.table("tool_jobs")
        .select("*")
        .in_("status", ["pending", "running"])
        .is_("campaign_id", "null")
        .order("created_at")
        .limit(max_poll)
        .execute()
        .data
        or []
    )
    if modal_client is None:
        from gpu.modal_client import ModalClient  # noqa: PLC0415

        modal_client = ModalClient()
    deadline = time.monotonic() + _COLLECT_BUDGET_S
    collected = 0
    for row in rows:
        if time.monotonic() > deadline:
            break
        try:
            job = ToolJob.from_row(row)
            if not job.modal_function_call_id:
                continue
            poll = modal_client.poll(job.modal_function_call_id)
            if not isinstance(poll, dict) or poll.get("status") == "running":
                continue
            if settle_from_poll(job, poll, inline_only=True):
                collected += 1
        except Exception:
            logger.warning(
                "collect_finished_jobs: job %s raised", row.get("id"), exc_info=True,
            )
    return collected


def tick_campaigns() -> dict:
    """Re-drive every in-flight campaign once, fair across a user's campaigns.

    Returns a summary dict suitable for logging::

        {"driven": N, "errors": [...]}

    ``driven`` counts distinct campaigns processed this tick (not drive calls,
    since round-robin drives a campaign across several rounds).
    """
    from shared.credits import get_service_client  # noqa: PLC0415
    from shared.compute_campaigns import (  # noqa: PLC0415
        drive_campaign,
        reconcile_campaign_children,
    )

    summary: dict = {"driven": 0, "errors": []}
    client = get_service_client()
    if client is None:
        summary["errors"].append("no service client")
        return summary

    # Before the meter, so a run that has finished is settled and not debited
    # for the time it sat uncollected.
    try:
        summary["collected"] = collect_finished_jobs()
    except Exception:
        logger.warning("tick_campaigns: collect failed", exc_info=True)
        summary["errors"].append("collect failed")

    try:
        from shared.jobs import meter_live_runs  # noqa: PLC0415

        summary["live_meter"] = meter_live_runs()
        summary["errors"].extend(
            f"live meter: {err}" for err in summary["live_meter"]["errors"]
        )
    except Exception:
        logger.warning("tick_campaigns: live meter failed", exc_info=True)
        summary["errors"].append("live meter failed")

    # Returns at once unless ABANDONED_CART_EMAIL_ENABLED is on.
    try:
        from cron.abandoned_cart import send_abandoned_cart  # noqa: PLC0415

        summary["abandoned_cart"] = send_abandoned_cart()
        if summary["abandoned_cart"]["errors"]:
            summary["errors"].append(
                f"abandoned cart: {summary['abandoned_cart']['errors']} errors"
            )
    except Exception:
        logger.warning("tick_campaigns: abandoned cart failed", exc_info=True)
        summary["errors"].append("abandoned cart failed")

    rows: list[dict] = []
    try:
        start = 0
        for _ in range(_MAX_CAMPAIGN_PAGES):
            batch = (
                client.table("compute_campaigns")
                .select("id,user_id")
                .in_("status", list(_ACTIVE_STATES))
                .order("id")
                .range(start, start + _CAMPAIGN_PAGE_SIZE - 1)
                .execute()
                .data
                or []
            )
            rows.extend(batch)
            if len(batch) < _CAMPAIGN_PAGE_SIZE:
                break
            start += _CAMPAIGN_PAGE_SIZE
        else:
            logger.warning(
                "tick_campaigns: active-campaign query exceeded %d pages",
                _MAX_CAMPAIGN_PAGES,
            )
            summary["errors"].append(
                f"active-campaign query exceeded {_MAX_CAMPAIGN_PAGES} pages"
            )
    except Exception:
        logger.warning("tick_campaigns: active-campaign query failed", exc_info=True)
        summary["errors"].append("active-campaign query failed")
        return summary

    # Group active campaigns by owner: a user's concurrent campaigns share the
    # round-robin over their common wallet; users are independent of each other.
    # Deduplicate across offset pages in case concurrent inserts shift a
    # boundary row onto the next page.
    by_user: dict = {}
    seen_campaigns: set[str] = set()
    for row in rows:
        campaign_id = row.get("id")
        if not campaign_id:
            continue
        cid = str(campaign_id)
        if cid in seen_campaigns:
            continue
        seen_campaigns.add(cid)
        by_user.setdefault(row.get("user_id"), []).append(cid)

    # Terminalise finished in-flight children FIRST. Atomic-pattern campaign
    # tools (proteina / iggm) return their result inline and post no terminal
    # webhook, so a completed shard would otherwise hang until the 6-hour
    # stuck-job sweeper. Reconciling here settles it and frees its slot before
    # this tick decides what to dispatch. Best-effort per campaign.
    reconciled = 0
    for campaign_ids in by_user.values():
        for campaign_id in campaign_ids:
            try:
                reconciled += reconcile_campaign_children(campaign_id)
            except Exception as exc:
                logger.warning(
                    "tick_campaigns: reconcile raised for %s",
                    campaign_id, exc_info=True,
                )
                summary["errors"].append(f"reconcile:{campaign_id}:{exc}")
    summary["reconciled"] = reconciled

    driven_ids: set = set()

    def _drive(campaign_id: str, max_dispatch=None) -> int:
        driven_ids.add(campaign_id)
        try:
            return drive_campaign(campaign_id, max_dispatch=max_dispatch) or 0
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "tick_campaigns: drive raised for %s", campaign_id, exc_info=True
            )
            summary["errors"].append(f"{campaign_id}:{exc}")
            return 0

    for campaign_ids in by_user.values():
        if len(campaign_ids) == 1:
            _drive(campaign_ids[0])
            continue
        for _ in range(_MAX_ROUNDS):
            launched = 0
            for campaign_id in campaign_ids:
                launched += _drive(campaign_id, max_dispatch=_ROUND_ROBIN_DISPATCH_CAP)
            if launched == 0:
                break

    # Housekeeping over paused campaigns: 14-day TTL auto-finalize + durable
    # pause-email retry (a Resend drop at pause time is re-sent here).
    try:
        from shared.compute_campaigns import sweep_paused_campaigns  # noqa: PLC0415
        sweep = sweep_paused_campaigns()
        summary["finalized"] = sweep.get("finalized", 0)
        summary["renotified"] = sweep.get("renotified", 0)
    except Exception as exc:
        logger.warning("tick_campaigns: paused sweep failed", exc_info=True)
        summary["errors"].append(f"paused_sweep:{exc}")

    summary["driven"] = len(driven_ids)
    return summary
