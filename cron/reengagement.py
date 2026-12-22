"""Balance reminder: re-engagement email for idle users with a balance (C6).

Sweep design
------------
Find users that match all of these conditions:

  * Most recent ``tool_jobs`` row is older than 14 days, or they have never
    run a job and signed up more than 14 days ago.
  * ``user_wallets.balance_usd`` is greater than zero and ``wallet_frozen`` is
    not True.
  * Not an internal Ranomics/staff account (filtered via
    ``cron.daily_digest._is_internal``).
  * No re-engagement email has been sent in the last 30 days
    (stamped in ``auth.users.user_metadata.reengagement_email_sent_at``).
  * Not unsubscribed (``user_metadata.email_preferences.marketing_email``
    is not False; set by ``/email/unsubscribe``).

For each qualifying user, pick two GPU tools they have NOT yet run and
send one templated email linking each to the public preview at
``/tools/<slug>``. Every link carries a UTM trio so the funnel report
can attribute the return click.

CLI entry::

    flask reengagement:send

No-ops cleanly when the sweep finds nobody (e.g. brand new project, or
the sweep has already covered everyone within the cooldown window).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)


# Cooldown between re-engagement sends for the same user. Same number on
# both sides of the gate: we filter out rows whose stamp is younger than
# this, and we re-stamp every successful send.
REENGAGEMENT_COOLDOWN_DAYS: int = 30

# How long a user must have been silent before they qualify.
INACTIVITY_DAYS: int = 14

# How many candidate tools to surface in one email. Two keeps the body
# scannable on mobile without padding it with marginal suggestions.
SUGGESTIONS_PER_EMAIL: int = 2

# UTM constants. Match the cross-domain analytics convention used by the
# tools-hub funnel reporter (utm_source=email, utm_medium=reengagement,
# utm_campaign=14d).
UTM_SOURCE: str = "email"
UTM_MEDIUM: str = "reengagement"
UTM_CAMPAIGN: str = "14d"

# Chunk size for PostgREST `.in_("user_id", ...)` filters (~3.7 KB per query).
_IN_CHUNK: int = 100
_WALLET_PAGE: int = 500
_MAX_PAGES: int = 200


def _parse_ts(val) -> Optional[datetime]:  # noqa: ANN001
    """Parse a datetime or ISO-8601 string into a UTC-aware datetime."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return (
            val.astimezone(timezone.utc)
            if val.tzinfo is not None
            else val.replace(tzinfo=timezone.utc)
        )
    text = str(val).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (
        dt.astimezone(timezone.utc)
        if dt.tzinfo is not None
        else dt.replace(tzinfo=timezone.utc)
    )

@dataclass
class Candidate:
    """One user that qualifies for the sweep, with their suggested tools."""

    user_id: str
    email: str
    user_metadata: dict = field(default_factory=dict)
    balance_usd: float = 0.0
    last_job_at: str = ""
    tools_tried: set[str] = field(default_factory=set)
    suggestions: list[dict] = field(default_factory=list)


def find_candidates(
    *,
    now: Optional[datetime] = None,
) -> list[Candidate]:
    """Return users matching the sweep criteria.

    Raises when the service client is missing or any read fails, so a
    Supabase outage is never mistaken for "nobody qualifies".
    """
    from cron.daily_digest import _is_internal  # noqa: PLC0415
    from shared.credits import get_service_client, list_all_auth_users  # noqa: PLC0415
    from shared.jobs import _email_pref_enabled  # noqa: PLC0415

    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    inactivity_cutoff = now - timedelta(days=INACTIVITY_DAYS)
    cooldown_cutoff = now - timedelta(days=REENGAGEMENT_COOLDOWN_DAYS)

    client = get_service_client()
    if client is None:
        raise RuntimeError("reengagement: no service client")

    # 1. Wallets with positive balance. Paginated so cohorts past PostgREST's
    #    default response cap are never silently truncated. Frozen wallets are
    #    excluded (users under dispute review should not be nudged to spend).
    rows: list[dict] = []
    funded_user_ids: list[str] = []
    try:
        offset = 0
        for _ in range(_MAX_PAGES):
            page = (
                client.table("user_wallets")
                .select("user_id,balance_usd,wallet_frozen")
                .gt("balance_usd", 0)
                .order("user_id")
                .range(offset, offset + _WALLET_PAGE - 1)
                .execute()
                .data
                or []
            )
            rows.extend(page)
            if len(page) < _WALLET_PAGE:
                break
            offset += _WALLET_PAGE
        else:
            raise RuntimeError("reengagement: user_wallets pagination exceeded safety cap")
        active_rows = [r for r in rows if r.get("wallet_frozen") is not True]
        funded_user_ids = list(
            dict.fromkeys(r["user_id"] for r in active_rows if r.get("user_id"))
        )
    except Exception:
        logger.warning(
            "reengagement: user_wallets query failed", exc_info=True,
        )
        raise
    if not funded_user_ids:
        return []
    balance_by_user = {
        r["user_id"]: float(r.get("balance_usd") or 0)
        for r in active_rows
        if r.get("user_id")
    }

    # 2. Pull every tool_jobs row for those users. We need both the
    #    latest created_at (inactivity gate) and the set of tools they
    #    have already tried (suggestion picker). Chunk user_ids so
    #    PostgREST `.in_()` stays well under URL length limits.
    last_job_at: dict[str, str] = {}
    last_job_dt: dict[str, Optional[datetime]] = {}
    tools_tried: dict[str, set[str]] = {}
    try:
        # Supabase JS/PY clients cap returned rows per request.
        # Page each chunk until we have everything for the funded cohort.
        for i in range(0, len(funded_user_ids), _IN_CHUNK):
            chunk = funded_user_ids[i:i + _IN_CHUNK]
            offset = 0
            for _ in range(_MAX_PAGES):
                batch = (
                    client.table("tool_jobs")
                    .select("user_id,tool,created_at")
                    .in_("user_id", chunk)
                    .order("created_at", desc=True)
                    .order("id", desc=True)
                    .range(offset, offset + _WALLET_PAGE - 1)
                    .execute()
                    .data
                    or []
                )
                if not batch:
                    break
                for j in batch:
                    uid = j.get("user_id")
                    if not uid:
                        continue
                    created = j.get("created_at") or ""
                    created_dt = _parse_ts(created)
                    last_job_at.setdefault(uid, "")
                    last_job_dt.setdefault(uid, None)
                    prev_dt = last_job_dt[uid]
                    if created_dt is not None and (prev_dt is None or created_dt > prev_dt):
                        last_job_dt[uid] = created_dt
                        last_job_at[uid] = created_dt.isoformat()
                    elif prev_dt is None and created and str(created) > last_job_at[uid]:
                        last_job_at[uid] = str(created)
                    tool = j.get("tool") or ""
                    if tool:
                        tools_tried.setdefault(uid, set()).add(tool)
                if len(batch) < _WALLET_PAGE:
                    break
                offset += _WALLET_PAGE
            else:
                raise RuntimeError("reengagement: tool_jobs pagination exceeded safety cap")
    except Exception:
        logger.warning(
            "reengagement: tool_jobs query failed", exc_info=True,
        )
        raise

    inactivity_iso = inactivity_cutoff.isoformat()
    funded = set(funded_user_ids)

    # 3. Resolve emails + user_metadata + signup time, paging through
    #    admin.list_users() (GoTrue returns 50 per page by default). The
    #    30-day cooldown stamp lives in user_metadata. A user who never ran a
    #    job is idle once their account is older than the cutoff.
    cooldown_iso = cooldown_cutoff.isoformat()
    inactive_user_ids: set[str] = set()
    users_by_id: dict[str, dict] = {}
    try:
        for u in list_all_auth_users(client):
            uid = getattr(u, "id", None) or (
                u.get("id") if isinstance(u, dict) else None
            )
            if uid not in funded:
                continue
            if uid in last_job_at:
                dt = last_job_dt.get(uid)
                if dt is not None:
                    if dt >= inactivity_cutoff:
                        continue
                elif not last_job_at[uid] or last_job_at[uid] >= inactivity_iso:
                    continue
            else:
                created = getattr(u, "created_at", None) or (
                    u.get("created_at") if isinstance(u, dict) else None
                )
                created_dt = _parse_ts(created)
                if created_dt is not None:
                    if created_dt >= inactivity_cutoff:
                        continue
                elif not created or str(created) >= inactivity_iso:
                    continue
            inactive_user_ids.add(uid)
            email = getattr(u, "email", None) or (
                u.get("email") if isinstance(u, dict) else None
            )
            meta = getattr(u, "user_metadata", None)
            if meta is None and isinstance(u, dict):
                meta = u.get("user_metadata")
            users_by_id[uid] = {
                "email": email or "",
                "user_metadata": meta if isinstance(meta, dict) else {},
            }
    except Exception:
        logger.warning(
            "reengagement: admin.list_users failed", exc_info=True,
        )
        raise

    # 4. Build the final candidate list. Drop users still in the 30-day
    #    cooldown window from a prior re-engagement send.
    out: list[Candidate] = []
    for uid in inactive_user_ids:
        user_row = users_by_id.get(uid)
        if not user_row or not user_row.get("email"):
            continue
        if _is_internal(user_row["email"]):
            continue
        meta = user_row["user_metadata"]
        last_sent = ""
        if isinstance(meta, dict):
            last_sent = str(meta.get("reengagement_email_sent_at") or "")
        last_sent_dt = _parse_ts(last_sent)
        if last_sent_dt is not None:
            if last_sent_dt > cooldown_cutoff:
                continue
        elif last_sent and last_sent > cooldown_iso:
            continue
        if not _email_pref_enabled(meta, "marketing_email", default=True):
            continue
        out.append(Candidate(
            user_id=uid,
            email=user_row["email"],
            user_metadata=meta if isinstance(meta, dict) else {},
            balance_usd=balance_by_user.get(uid, 0.0),
            last_job_at=last_job_at.get(uid, ""),
            tools_tried=tools_tried.get(uid, set()),
        ))
    return out


def _suggested_tools_for(
    candidate: Candidate, *, base_url: str,
) -> list[dict]:
    """Pick up to ``SUGGESTIONS_PER_EMAIL`` tools the user has not tried.

    Uses ``tool_base.all_adapters()`` filtered through ``tool_enabled``
    so a flag-off tool never appears in the body. Adapter registration
    order is stable across deploys, so the first-N pick gives a
    repeatable suggestion without picking favorites in a hidden way.
    """
    from shared.feature_flags import tool_enabled  # noqa: PLC0415
    from tools import base as tool_base  # noqa: PLC0415

    out: list[dict] = []
    for adapter in tool_base.all_adapters():
        if adapter.slug in candidate.tools_tried:
            continue
        if not tool_enabled(adapter.slug):
            continue
        out.append({
            "slug":  adapter.slug,
            "label": adapter.label,
            "blurb": adapter.blurb,
            "url":   _with_utm(
                f"{base_url}/tools/{adapter.slug}",
                campaign=UTM_CAMPAIGN,
            ),
        })
        if len(out) >= SUGGESTIONS_PER_EMAIL:
            break
    return out


def _with_utm(url: str, *, campaign: str) -> str:
    """Append the standard re-engagement UTM trio to ``url``."""
    sep = "&" if "?" in url else "?"
    return (
        f"{url}{sep}utm_source={UTM_SOURCE}"
        f"&utm_medium={UTM_MEDIUM}"
        f"&utm_campaign={campaign}"
    )


def _stamp_reengagement(user_id: str, when_iso: str) -> bool:
    """Stamp ``user_metadata.reengagement_email_sent_at`` on auth.users.

    Returns True on confirmed update. The caller treats False as a
    best-effort failure: the email already went out, so worst case we
    re-send next sweep.
    """
    from shared.credits import get_service_client  # noqa: PLC0415

    client = get_service_client()
    if client is None:
        return False
    try:
        # Preserve any existing user_metadata fields by reading-merging
        # before update. admin.list_users above already pulled the
        # metadata for the cohort, but we re-read to avoid a stale-write
        # if anything mutated between sweep and stamp.
        current = client.auth.admin.get_user_by_id(user_id)
        user_obj = (
            getattr(current, "user", None) or current
        )
        meta = getattr(user_obj, "user_metadata", None)
        if meta is None and isinstance(user_obj, dict):
            meta = user_obj.get("user_metadata")
        meta = dict(meta) if isinstance(meta, dict) else {}
        meta["reengagement_email_sent_at"] = when_iso
        client.auth.admin.update_user_by_id(
            user_id, {"user_metadata": meta},
        )
        return True
    except Exception:
        logger.warning(
            "reengagement: stamping user %s failed", user_id, exc_info=True,
        )
        return False


def send_reengagement() -> dict:
    """Build the sweep, send each qualifying email, return a summary dict.

    Summary shape::

        {"qualified": N, "sent": M, "skipped_no_suggestions": K,
         "invalid_recipients": R, "errors": L}

    A failed sweep read sends nothing and counts one error; the CLI exits
    non-zero on any error. An address Resend refuses counts under
    ``invalid_recipients``, is not stamped, and is retried next run; two
    or more refusals with no send and no other error count one error.
    """
    from shared.email import RecipientRejected, send_reengagement_email  # noqa: PLC0415

    base_url = os.environ.get(
        "PUBLIC_BASE_URL", "https://tools.ranomics.com"
    ).rstrip("/")
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    summary = {
        "qualified": 0,
        "sent": 0,
        "skipped_no_suggestions": 0,
        "invalid_recipients": 0,
        "errors": 0,
    }
    try:
        candidates = find_candidates(now=now)
    except Exception:
        logger.error("reengagement: sweep failed; nothing sent", exc_info=True)
        summary["errors"] += 1
        return summary
    summary["qualified"] = len(candidates)
    for cand in candidates:
        suggestions = _suggested_tools_for(cand, base_url=base_url)
        if not suggestions:
            summary["skipped_no_suggestions"] += 1
            continue
        cand.suggestions = suggestions
        try:
            ok = send_reengagement_email(
                user_email=cand.email,
                candidate=cand,
                base_url=base_url,
            )
        except RecipientRejected:
            summary["invalid_recipients"] += 1
            continue
        except Exception:
            logger.warning(
                "reengagement: send raised for user %s",
                cand.user_id, exc_info=True,
            )
            summary["errors"] += 1
            continue
        if not ok:
            summary["errors"] += 1
            continue
        # Stamp only on confirmed send to avoid skipping a user whose
        # email actually failed to go out. Count a failed stamp as an error
        # so alerting surfaces repeat-send risk instead of exiting 0 silently.
        if not _stamp_reengagement(cand.user_id, now_iso):
            summary["errors"] += 1
        summary["sent"] += 1
    if (summary["invalid_recipients"] >= 2 and not summary["sent"]
            and not summary["errors"]):
        # Two or more refusals and no success looks like a sender-side fault
        # (e.g. an unverified sending domain). One refusal alone is treated
        # as a bad address, so a single unstamped user cannot fail every run.
        logger.error("reengagement: every attempted send was refused")
        summary["errors"] += 1
    return summary
