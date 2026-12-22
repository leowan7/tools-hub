"""Daily activity digest for tools.ranomics.com.

A single structured email sent to ``STAFF_NOTIFY_EMAIL`` each morning
covering the trailing 24 hours of activity:

  Headline       counts of signups, rejections, runs, active users,
                 people who viewed pricing
  Money          top-ups + auto-reloads, run spend, and who paid
  Who's hot      high-intent users (≥3 runs, pricing view, paywall hit,
                 first-day-active business/academic signups)
  New signups    each new signup with classification + purpose snippet,
                 flagged when the domain or purpose reads commercial
  Tool activity  per-tool run counts + status breakdown
  Rejections     breakdown by reason with sample emails
  Lapsed users   users active 7-14 days ago, silent in last 24h

The digest is intentionally noisier than a per-event ping — Leo reads
this once with coffee, not throughout the day. The "Who's hot" section
is the centerpiece: it surfaces the small number of users who deserve
a manual reach-out.

Leo's own accounts (``_is_internal``) are left out of every count and
list when auth.users can be listed; when it cannot, runs, events and
money include them and ``internal_filter_ok`` is False.

CLI entry point::

    flask digest:send                   # uses DIGEST_WINDOW_HOURS (24)
    flask digest:send --window-hours 168
"""

from __future__ import annotations

import logging
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from flask import render_template

logger = logging.getLogger(__name__)

_LEDGER_PAGE = 500
_MAX_PAGES = 200
_IN_CHUNK = 100
_PAYMENT_KINDS = ("topup", "auto_reload")
_SPEND_KINDS = ("hold", "hold_release", "charge", "run_debit")


def _parse_ts(val: Any) -> Optional[datetime]:
    """Parse a datetime or ISO-8601 string into a UTC-aware datetime.

    GoTrue's Python SDK exposes ``User.created_at`` as a ``datetime`` object,
    whose ``str()`` uses a space separator (``"YYYY-MM-DD HH:MM:SS+00:00"``).
    Comparing that lexically against ``datetime.isoformat()`` (which uses
    ``"T"``) fails on every same-day timestamp because ``' ' < 'T'``.
    """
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

_COMMERCIAL_WORDS = re.compile(
    r"\b(?:drug|antigen|therapeutic|target|company)|药|抗原|治疗|靶|公司",
    re.IGNORECASE,
)


def _is_internal(email: Optional[str]) -> bool:
    """Leo's own accounts: anything @ranomics.com, and leowan7*@gmail.com."""
    e = (email or "").strip().lower()
    return e.endswith("@ranomics.com") or (
        e.startswith("leowan7") and e.endswith("@gmail.com")
    )


CHINA_GROUP = "Chinese providers"
OTHER_GROUP = "Everyone else"
_CHINA_DOMAINS = frozenset({
    "qq.com", "foxmail.com", "163.com", "126.com", "yeah.net", "sina.com",
    "sina.cn", "sohu.com", "aliyun.com", "139.com", "188.com", "21cn.com",
    "tom.com",
})
# Flag levels: a bounce rate over 4% or a complaint rate over 0.1% of sent.
BOUNCE_FLAG = 0.04
COMPLAINT_FLAG = 0.001


def _provider_group(recipient: Optional[str]) -> str:
    domain = (recipient or "").rpartition("@")[2].strip().lower()
    if domain.endswith(".cn") or any(
        domain == d or domain.endswith("." + d) for d in _CHINA_DOMAINS
    ):
        return CHINA_GROUP
    return OTHER_GROUP


def _rate_line(label: str, counts: Dict[str, int]) -> Dict[str, Any]:
    sent = counts.get("sent", 0)
    bounced, complained = counts.get("bounced", 0), counts.get("complained", 0)
    bounce_rate = bounced / sent if sent else None
    complaint_rate = complained / sent if sent else None
    return {
        "label": label,
        "sent": sent,
        "delivered": counts.get("delivered", 0),
        "delayed": counts.get("delivery_delayed", 0),
        "bounced": bounced,
        "complained": complained,
        "bounce_rate": bounce_rate,
        "complaint_rate": complaint_rate,
        # Nothing sent in the window: any bounce or complaint flags.
        "flag": (bounce_rate > BOUNCE_FLAG or complaint_rate > COMPLAINT_FLAG)
        if sent else bool(bounced or complained),
    }


def _commercial_signals(email: Optional[str], purpose: str) -> List[str]:
    """Why a signup might be a buyer: a company domain, or a purpose word."""
    from shared.email_domain import EmailClass, classify_email  # noqa: PLC0415

    signals = ["company domain"] if classify_email(email) == EmailClass.BUSINESS else []
    for word in _COMMERCIAL_WORDS.finditer(purpose or ""):
        w = word.group(0).lower()
        if w not in signals:
            signals.append(w)
    return signals


def _paged_rows(
    query_factory,
    *,
    label: str,
    id_key: Optional[str] = "id",
) -> List[dict]:
    """Fetch all rows from a PostgREST query factory using bounded pagination.

    Deduplicates by ``id_key`` when rows carry a non-null primary key so a
    concurrent insert shifting OFFSET pages can never double-count a row.
    """
    rows: List[dict] = []
    seen_ids: set = set()
    offset = 0
    for _ in range(_MAX_PAGES):
        page = (
            query_factory()
            .range(offset, offset + _LEDGER_PAGE - 1)
            .execute()
            .data
            or []
        )
        for row in page:
            if id_key is not None and isinstance(row, dict):
                row_id = row.get(id_key)
                if row_id is not None:
                    if row_id in seen_ids:
                        continue
                    seen_ids.add(row_id)
            rows.append(row)
        offset += len(page)
        if len(page) < _LEDGER_PAGE:
            return rows
    raise RuntimeError(f"digest: {label} pagination exceeded {_MAX_PAGES} pages")


def _ledger_rows(
    client,
    kinds,
    since_iso: str,
    until_iso: Optional[str] = None,
) -> List[dict]:
    def _build():
        q = (
            client.table("wallet_transactions")
            .select("id,user_id,kind,amount_usd,created_at")
            .in_("kind", list(kinds))
            .gte("created_at", since_iso)
        )
        if until_iso is not None:
            q = q.lt("created_at", until_iso)
        return q.order("created_at").order("id")

    return _paged_rows(_build, label="wallet_transactions", id_key="id")


# ---------------------------------------------------------------------------
# Aggregation: pull rows for the window, fold into a Payload
# ---------------------------------------------------------------------------


@dataclass
class DigestPayload:
    """Structured input to ``templates/email/daily_digest.html``.

    Keep this serialisable: the digest CLI logs the payload as JSON on
    failure so we can replay locally without re-querying Supabase.
    """

    window_start: str = ""
    window_end: str = ""
    window_hours: int = 24

    # Headline
    signups_total: int = 0
    signups_by_quality: Dict[str, int] = field(default_factory=dict)
    rejections_total: int = 0
    rejections_by_reason: Dict[str, int] = field(default_factory=dict)
    runs_total: int = 0
    runs_by_status: Dict[str, int] = field(default_factory=dict)
    active_users: int = 0
    # Distinct people: user_id when signed in, else session_id.
    pricing_viewers: int = 0
    # binder_campaign_started events in the window, one per campaign design
    # run submitted (blueprints/tools.py::tool_submit). Events, not people.
    campaign_starts: int = 0
    commercial_signups: int = 0
    # Users whose abandoned-cart stamp (cron/abandoned_cart.py) is in the window;
    # a refused address keeps its stamp, so this can exceed emails delivered.
    abandoned_cart_sent: int = 0
    # Abandoned-cart emails Resend reported as sent in the window
    # (public.email_events): distinct emails per event type, then how many of
    # their users topped up / started a run after that email was sent, up to
    # when this digest ran. Events after the digest are counted in no digest.
    # None = the ledger / tool_jobs read failed.
    # cart_events_ok False = email_events unreadable (both email blocks).
    cart_events_ok: bool = True
    cart_events: Dict[str, int] = field(default_factory=dict)
    # Every kind, same cohort rule: one _rate_line dict per kind / provider group.
    deliverability: List[Dict[str, Any]] = field(default_factory=list)
    deliverability_by_provider: List[Dict[str, Any]] = field(default_factory=list)
    cart_topped_up: Optional[int] = 0
    cart_ran_job: Optional[int] = 0
    # False when auth.users could not be listed: internal_ids stays empty,
    # so runs, events and money include internal accounts.
    internal_filter_ok: bool = True

    # Money (public.wallet_transactions). money_ok False = ledger unreadable.
    money_ok: bool = True
    payments_count: int = 0
    payments_users: int = 0
    payments_usd: float = 0.0
    payments_by_kind: Dict[str, int] = field(default_factory=dict)
    spend_usd: float = 0.0
    spend_users: int = 0
    paid_users: List[Dict[str, Any]] = field(default_factory=list)

    # Sections
    hot_users: List[Dict[str, Any]] = field(default_factory=list)
    new_signups: List[Dict[str, Any]] = field(default_factory=list)
    tool_activity: List[Dict[str, Any]] = field(default_factory=list)
    rejections: List[Dict[str, Any]] = field(default_factory=list)
    lapsed_users: List[Dict[str, Any]] = field(default_factory=list)
    # Repeat existing-account hits (forgot-password / cross-device prospects)
    existing_email_watch: List[Dict[str, Any]] = field(default_factory=list)

    # Metadata
    site_base_url: str = "https://tools.ranomics.com"


def build_payload(window_hours: int = 24) -> DigestPayload:
    """Pull and fold the trailing-``window_hours`` window into a payload.

    Defensive: returns an empty payload if Supabase isn't reachable.
    Each section is independently best-effort so a single failure
    doesn't blank the digest.
    """
    from shared.credits import get_service_client, list_all_auth_users  # noqa: PLC0415

    if (
        isinstance(window_hours, bool)
        or not isinstance(window_hours, int)
        or window_hours < 1
        or window_hours > 24 * 365
    ):
        raise ValueError(
            f"window_hours must be an integer between 1 and {24 * 365}, got {window_hours!r}"
        )

    site_base = os.environ.get(
        "PUBLIC_BASE_URL", "https://tools.ranomics.com"
    ).rstrip("/")

    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=window_hours)
    lapsed_start = end - timedelta(days=14)
    lapsed_end = end - timedelta(days=7)

    payload = DigestPayload(
        window_start=start.isoformat(),
        window_end=end.isoformat(),
        window_hours=window_hours,
        site_base_url=site_base,
    )

    client = get_service_client()
    if client is None:
        logger.warning("digest: no service client; payload will be empty")
        return payload

    window_start_iso = start.isoformat()
    window_end_iso = end.isoformat()

    # --- 1. New profiles (signups in window) -------------------------------
    profile_rows: List[dict] = []
    try:
        profile_rows = _paged_rows(
            lambda: (
                client.table("user_profiles")
                .select("*")
                .gte("created_at", window_start_iso)
                .lt("created_at", window_end_iso)
                .order("created_at")
                .order("user_id")
            ),
            label="user_profiles",
            id_key="user_id",
        )
    except Exception:
        logger.warning("digest: user_profiles query failed", exc_info=True)

    # auth.users for legacy signups (no profile row): include them by
    # listing all users created in the window, then merging. The same
    # listing labels rows by email and finds the internal accounts.
    auth_in_window: dict = {}
    email_lookup: dict = {}
    internal_ids: set = set()
    try:
        for u in list_all_auth_users(client):
            created = (
                getattr(u, "created_at", None)
                or (u.get("created_at") if isinstance(u, dict) else None)
            )
            uid = (
                getattr(u, "id", None)
                or (u.get("id") if isinstance(u, dict) else None)
            )
            email = (
                getattr(u, "email", None)
                or (u.get("email") if isinstance(u, dict) else None)
            )
            if not uid:
                continue
            email_lookup[uid] = email
            meta = getattr(u, "user_metadata", None)
            if meta is None and isinstance(u, dict):
                meta = u.get("user_metadata")
            cart_dt = (
                _parse_ts(meta.get("abandoned_cart_email_sent_at"))
                if isinstance(meta, dict)
                else None
            )
            if cart_dt is not None and not _is_internal(email) and cart_dt >= start:
                payload.abandoned_cart_sent += 1
            created_dt = _parse_ts(created)
            if _is_internal(email):
                internal_ids.add(uid)
            elif created_dt is not None and created_dt >= start:
                auth_in_window[uid] = {
                    "email": email,
                    "created_at": created_dt.isoformat(),
                }
    except Exception:
        payload.internal_filter_ok = False
        logger.warning("digest: auth admin.list_users failed", exc_info=True)

    profile_by_id = {p["user_id"]: p for p in profile_rows}
    signups_by_quality: Counter = Counter()
    new_signups: List[dict] = []
    for uid, info in auth_in_window.items():
        prof = profile_by_id.get(uid, {})
        quality = prof.get("signup_quality") or "legacy"
        signups_by_quality[quality] += 1
        purpose = prof.get("purpose") or ""
        new_signups.append({
            "user_id": uid,
            "email": info["email"] or uid[:8],
            "created_at": info["created_at"][:19],
            "signup_quality": quality,
            "domain_class": prof.get("domain_class") or "",
            "purpose": purpose[:200],
            "commercial": _commercial_signals(info["email"], purpose),
            "url": f"{site_base}/admin/users/{uid}",
        })
    payload.signups_total = sum(signups_by_quality.values())
    payload.signups_by_quality = dict(signups_by_quality)
    payload.commercial_signups = sum(1 for s in new_signups if s["commercial"])
    payload.new_signups = sorted(
        new_signups, key=lambda s: s["created_at"], reverse=True
    )

    # --- 2. Rejections in window ------------------------------------------
    rejection_rows: List[dict] = []
    try:
        rejection_rows = _paged_rows(
            lambda: (
                client.table("signup_rejections")
                .select("id,email,reason,created_at")
                .gte("created_at", window_start_iso)
                .lt("created_at", window_end_iso)
                .order("created_at")
                .order("id")
            ),
            label="signup_rejections",
            id_key="id",
        )
    except Exception:
        logger.warning("digest: signup_rejections query failed", exc_info=True)

    rejection_rows = [r for r in rejection_rows if not _is_internal(r.get("email"))]
    rejection_rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    reason_groups: dict = defaultdict(list)
    for r in rejection_rows:
        reason_groups[r.get("reason") or "unknown"].append(r)
    rejection_section: List[dict] = []
    for reason, entries in sorted(
        reason_groups.items(), key=lambda kv: len(kv[1]), reverse=True
    ):
        rejection_section.append({
            "reason": reason,
            "count": len(entries),
            "samples": [e.get("email") for e in entries[:5]],
        })
    payload.rejections_total = len(rejection_rows)
    payload.rejections_by_reason = {r["reason"]: r["count"] for r in rejection_section}
    payload.rejections = rejection_section

    # --- 2b. Existing-email watch -----------------------------------------
    # Surface emails that hit existing_account during signup in the
    # window. These are prospects who tried to create an account that
    # already exists — usually a forgot-password scenario or a second
    # device. Manual outreach (or a "looks like you already have an
    # account, want a reset link?" follow-up) is high-leverage here.
    existing_watch: List[dict] = []
    try:
        failed_events = _paged_rows(
            lambda: (
                client.table("user_events")
                .select("id,created_at,props,ip,user_agent")
                .gte("created_at", window_start_iso)
                .lt("created_at", window_end_iso)
                .eq("event_type", "signup_failed")
                .order("created_at")
                .order("id")
            ),
            label="signup_failed_events",
            id_key="id",
        )
        per_email: dict = defaultdict(list)
        for e in failed_events:
            props = e.get("props") or {}
            if (props.get("reason") or "") != "existing_account":
                continue
            em = (props.get("email") or "").lower().strip()
            if not em or _is_internal(em):
                continue
            per_email[em].append(e)
        for em, hits in per_email.items():
            hits.sort(key=lambda r: r.get("created_at") or "")
            existing_watch.append({
                "email": em,
                "attempts": len(hits),
                "first_seen": (hits[0].get("created_at") or "")[:19],
                "last_seen": (hits[-1].get("created_at") or "")[:19],
                "ips": sorted({str(h.get("ip")) for h in hits if h.get("ip")})[:3],
            })
        # Surface repeat-offenders first, then anyone who tried at all.
        existing_watch.sort(
            key=lambda r: (r["attempts"], r["last_seen"]), reverse=True
        )
    except Exception:
        logger.warning("digest: existing-email watch query failed", exc_info=True)
    payload.existing_email_watch = existing_watch[:20]

    # --- 3. Tool runs in window -------------------------------------------
    run_rows: List[dict] = []
    runs_ok = True
    try:
        run_rows = _paged_rows(
            lambda: (
                client.table("tool_jobs")
                .select("id,user_id,tool,status,gpu_seconds_used,created_at")
                .gte("created_at", window_start_iso)
                .lt("created_at", window_end_iso)
                .order("created_at")
                .order("id")
            ),
            label="tool_jobs",
            id_key="id",
        )
    except Exception:
        runs_ok = False
        logger.warning("digest: tool_jobs query failed", exc_info=True)
    run_rows = [r for r in run_rows if r.get("user_id") not in internal_ids]

    status_counter: Counter = Counter()
    tool_counter: Counter = Counter()
    tool_status: dict = defaultdict(lambda: defaultdict(int))
    tool_gpu_seconds: dict = defaultdict(int)
    runs_by_user: Counter = Counter()
    for r in run_rows:
        status = (r.get("status") or "unknown")
        tool = (r.get("tool") or "unknown")
        status_counter[status] += 1
        tool_counter[tool] += 1
        tool_status[tool][status] += 1
        if r.get("gpu_seconds_used"):
            tool_gpu_seconds[tool] += int(r.get("gpu_seconds_used") or 0)
        if r.get("user_id"):
            runs_by_user[r["user_id"]] += 1

    payload.runs_total = sum(status_counter.values())
    payload.runs_by_status = dict(status_counter)

    tool_activity = []
    for tool, total in tool_counter.most_common():
        tool_activity.append({
            "tool": tool,
            "runs": total,
            "ok": tool_status[tool].get("succeeded", 0),
            "fail": tool_status[tool].get("failed", 0),
            "timeout": tool_status[tool].get("timeout", 0),
            "running": tool_status[tool].get("running", 0) + tool_status[tool].get("pending", 0),
            "gpu_seconds": tool_gpu_seconds.get(tool, 0),
        })
    payload.tool_activity = tool_activity

    # --- 4. user_events in window (page views, pricing, paywall hits) ------
    event_rows: List[dict] = []
    try:
        event_rows = _paged_rows(
            lambda: (
                client.table("user_events")
                .select("id,user_id,session_id,event_type,path,created_at")
                .gte("created_at", window_start_iso)
                .lt("created_at", window_end_iso)
                .order("created_at")
                .order("id")
            ),
            label="user_events",
            id_key="id",
        )
    except Exception:
        logger.warning("digest: user_events query failed", exc_info=True)

    # A browser session signed in as an internal account at some point in
    # the window is internal for its logged-out events in the window too.
    internal_sessions = {
        e.get("session_id") for e in event_rows
        if e.get("user_id") in internal_ids and e.get("session_id")
    }
    event_rows = [
        e for e in event_rows
        if e.get("user_id") not in internal_ids
        and not (e.get("session_id") and e.get("session_id") in internal_sessions)
    ]

    # A logged-out view on a session that signs in during the window is
    # that user's view, not a second person.
    session_user = {
        e["session_id"]: e["user_id"] for e in event_rows
        if e.get("user_id") and e.get("session_id")
    }
    events_by_user: dict = defaultdict(lambda: defaultdict(int))
    paths_by_user: dict = defaultdict(set)
    pricing_viewers: set = set()
    active_user_ids: set = set()
    for e in event_rows:
        uid = e.get("user_id")
        etype = e.get("event_type") or ""
        if uid:
            active_user_ids.add(uid)
            events_by_user[uid][etype] += 1
            path = e.get("path") or ""
            if path:
                paths_by_user[uid].add(path)
        if etype == "binder_campaign_started":
            payload.campaign_starts += 1
        if etype == "pricing_view":
            sid = e.get("session_id")
            viewer = uid or session_user.get(sid) or (f"session:{sid}" if sid else None)
            if viewer:
                pricing_viewers.add(viewer)
    for uid in runs_by_user:
        active_user_ids.add(uid)
    payload.active_users = len(active_user_ids)
    payload.pricing_viewers = len(pricing_viewers)

    # --- 5. Who's hot ------------------------------------------------------
    # Pull profile data for active users not already loaded (chunked to stay
    # well under PostgREST URL length limits on large cohorts).
    if active_user_ids:
        try:
            uid_list = list(active_user_ids)
            for i in range(0, len(uid_list), _IN_CHUNK):
                chunk = uid_list[i:i + _IN_CHUNK]
                extra_profiles = (
                    client.table("user_profiles")
                    .select("*")
                    .in_("user_id", chunk)
                    .execute()
                    .data
                    or []
                )
                for p in extra_profiles:
                    profile_by_id.setdefault(p["user_id"], p)
        except Exception:
            logger.warning("digest: active-user profile fetch failed", exc_info=True)

    new_signup_ids = set(auth_in_window.keys())
    hot_users: List[dict] = []
    for uid in active_user_ids:
        signals: List[str] = []
        n_runs = runs_by_user.get(uid, 0)
        if n_runs >= 3:
            signals.append(f"{n_runs} runs")
        if events_by_user[uid].get("pricing_view", 0) > 0:
            signals.append("viewed pricing")
        if events_by_user[uid].get("credit_exhausted", 0) > 0:
            signals.append("hit paywall")
        if uid in new_signup_ids and n_runs > 0:
            signals.append("first-day-active")
        if not signals:
            continue
        prof = profile_by_id.get(uid, {})
        tools_touched = sorted({
            p.split("/tools/", 1)[1].split("/")[0]
            for p in paths_by_user.get(uid, set())
            if "/tools/" in p
        })
        hot_users.append({
            "user_id": uid,
            "email": email_lookup.get(uid) or uid[:8],
            "domain_class": prof.get("domain_class") or "",
            "signup_quality": prof.get("signup_quality") or "legacy",
            "signals": signals,
            "tools": tools_touched,
            "runs": n_runs,
            "url": f"{site_base}/admin/users/{uid}",
        })
    hot_users.sort(key=lambda h: (len(h["signals"]), h["runs"]), reverse=True)
    payload.hot_users = hot_users

    # --- 6. Lapsed users ---------------------------------------------------
    # Users with prior activity 7-14d ago, no events or runs in the
    # current window. Useful for re-engagement outreach.
    lapsed_run_rows: List[dict] = []
    lapsed_event_rows: List[dict] = []
    try:
        lapsed_run_rows = _paged_rows(
            lambda: (
                client.table("tool_jobs")
                .select("id,user_id,created_at")
                .gte("created_at", lapsed_start.isoformat())
                .lt("created_at", lapsed_end.isoformat())
                .order("created_at")
                .order("id")
            ),
            label="lapsed_tool_jobs",
            id_key="id",
        )
    except Exception:
        logger.warning("digest: lapsed tool_jobs query failed", exc_info=True)
    try:
        lapsed_event_rows = _paged_rows(
            lambda: (
                client.table("user_events")
                .select("id,user_id,created_at")
                .gte("created_at", lapsed_start.isoformat())
                .lt("created_at", lapsed_end.isoformat())
                .order("created_at")
                .order("id")
            ),
            label="lapsed_user_events",
            id_key="id",
        )
    except Exception:
        logger.warning("digest: lapsed user_events query failed", exc_info=True)

    last_seen: dict = {}
    for r in lapsed_run_rows + lapsed_event_rows:
        uid = r.get("user_id")
        ts = r.get("created_at") or ""
        if uid in internal_ids:
            continue
        if uid and ts > last_seen.get(uid, ""):
            last_seen[uid] = ts
    lapsed_users: List[dict] = []
    for uid, last_ts in last_seen.items():
        if uid in active_user_ids:
            continue  # still active in current window
        lapsed_users.append({
            "user_id": uid,
            "email": email_lookup.get(uid) or uid[:8],
            "last_active": last_ts[:19],
            "url": f"{site_base}/admin/users/{uid}",
        })
    lapsed_users.sort(key=lambda x: x["last_active"], reverse=True)
    payload.lapsed_users = lapsed_users[:20]

    # --- 7. Money ------------------------------------------------------------
    from shared.wallet import net_spend_of_rows  # noqa: PLC0415

    payment_rows: List[dict] = []
    spend_rows: List[dict] = []
    try:
        payment_rows = _ledger_rows(client, _PAYMENT_KINDS, window_start_iso, window_end_iso)
        spend_rows = _ledger_rows(client, _SPEND_KINDS, window_start_iso, window_end_iso)
    except Exception:
        payload.money_ok = False
        logger.warning("digest: wallet_transactions query failed", exc_info=True)

    spend_rows_by_user: dict = defaultdict(list)
    for r in spend_rows:
        if r.get("user_id") not in internal_ids:
            spend_rows_by_user[r.get("user_id")].append(r)
    spend_by_user = {
        uid: net_spend_of_rows(rows) for uid, rows in spend_rows_by_user.items()
    }

    paid_by_user: dict = defaultdict(lambda: {"usd": Decimal("0"), "count": 0})
    payments_by_kind: Counter = Counter()
    for r in payment_rows:
        uid = r.get("user_id")
        if uid in internal_ids:
            continue
        paid_by_user[uid]["usd"] += Decimal(str(r.get("amount_usd") or 0))
        paid_by_user[uid]["count"] += 1
        payments_by_kind[r.get("kind")] += 1

    payload.payments_count = sum(payments_by_kind.values())
    payload.payments_users = len(paid_by_user)
    payload.payments_usd = float(sum((p["usd"] for p in paid_by_user.values()), Decimal("0")))
    payload.payments_by_kind = dict(payments_by_kind)
    payload.spend_usd = float(sum(spend_by_user.values(), Decimal("0")))
    payload.spend_users = sum(1 for v in spend_by_user.values() if v > 0)
    payload.paid_users = sorted(
        (
            {
                "user_id": uid,
                "email": email_lookup.get(uid) or uid[:8],
                "paid_usd": float(p["usd"]),
                "payments": p["count"],
                "spend_usd": float(spend_by_user.get(uid, Decimal("0"))),
                "url": f"{site_base}/admin/users/{uid}",
            }
            for uid, p in paid_by_user.items()
        ),
        key=lambda u: u["paid_usd"],
        reverse=True,
    )

    # --- 8. Email delivery (public.email_events) ---------------------------
    _fold_email_events(payload, client, window_start_iso, internal_ids,
                      payment_rows if payload.money_ok else None,
                      run_rows if runs_ok else None,
                      until_iso=window_end_iso)

    return payload


def _email_event_rows(
    client,
    since_iso: str,
    until_iso: Optional[str] = None,
) -> List[dict]:
    def _build():
        q = (
            client.table("email_events")
            .select("svix_id,resend_email_id,event_type,recipient,email_kind,user_id,event_at")
            .gte("received_at", since_iso)
        )
        if until_iso is not None:
            q = q.lt("received_at", until_iso)
        return q.order("received_at").order("svix_id")

    return _paged_rows(_build, label="email_events", id_key="svix_id")


def _sent_cohort(rows, keep) -> dict:
    """resend_email_id -> its ``sent`` row, for sent rows ``keep`` accepts."""
    return {r["resend_email_id"]: r for r in rows
            if r.get("event_type") == "sent" and keep(r)}


def _distinct_by_type(rows, cohort) -> Dict[str, int]:
    seen: dict = defaultdict(set)
    for r in rows:
        if r.get("resend_email_id") in cohort:
            seen[r.get("event_type")].add(r["resend_email_id"])
    return {t: len(ids) for t, ids in seen.items()}


def _fold_email_events(payload, client, since_iso, internal_ids,
                       payment_rows, run_rows, *, until_iso=None) -> None:
    """Reads events stored (``received_at``) in ``[since_iso, until_iso)``, so a
    webhook Resend retried late still lands in a digest. Cart cohort = emails
    whose ``sent`` event is among them; their events count up to now."""
    try:
        rows = _email_event_rows(client, since_iso, until_iso=until_iso)
    except Exception:
        payload.cart_events_ok = False
        logger.warning("digest: email_events query failed", exc_info=True)
        return

    def external(r):
        return (r.get("user_id") not in internal_ids
                and not _is_internal(r.get("recipient")))

    # Deliverability, every kind: events received in the window, whenever the
    # email was sent, so a late bounce or complaint lands in the next digest.
    by_kind: dict = defaultdict(lambda: defaultdict(set))
    by_group: dict = defaultdict(lambda: defaultdict(set))
    for r in rows:
        if external(r):
            email_id, type_ = r.get("resend_email_id"), r.get("event_type")
            by_kind[r.get("email_kind") or "untagged"][type_].add(email_id)
            by_group[_provider_group(r.get("recipient"))][type_].add(email_id)

    def _lines(groups, order):
        return [
            _rate_line(label, {t: len(ids) for t, ids in groups[label].items()})
            for label in order if label in groups
        ]

    payload.deliverability = _lines(by_kind, sorted(by_kind))
    payload.deliverability_by_provider = _lines(by_group, (CHINA_GROUP, OTHER_GROUP))

    # Abandoned cart: emails sent in the window, their events up to now.
    cohort = _sent_cohort(rows, external)
    cart = {k: r for k, r in cohort.items() if r.get("email_kind") == "abandoned_cart"}
    counts = _distinct_by_type(rows, cart)
    payload.cart_events = {
        t: counts.get(t, 0)
        for t in ("sent", "delivered", "delivery_delayed", "bounced", "opened", "clicked")
    }
    first_send: dict = {}
    for r in cart.values():
        uid = r.get("user_id")
        ts_dt = _parse_ts(r.get("event_at"))
        if uid and ts_dt is not None and (uid not in first_send or ts_dt < first_send[uid]):
            first_send[uid] = ts_dt

    def _after(rows_):
        if rows_ is None:
            return None
        matched = set()
        for r in rows_:
            uid = r.get("user_id")
            if uid not in first_send:
                continue
            created_dt = _parse_ts(r.get("created_at"))
            if created_dt is not None and created_dt > first_send[uid]:
                matched.add(uid)
        return len(matched)

    payload.cart_topped_up = _after(payment_rows)
    payload.cart_ran_job = _after(run_rows)


# ---------------------------------------------------------------------------
# Rendering + sending
# ---------------------------------------------------------------------------


def render_digest_html(payload: DigestPayload) -> str:
    """Render the digest into HTML for email delivery.

    The cron context has no HTTP request, but Flask's existing
    template context processors (e.g. ``inject_workspace_context``)
    touch ``session``. Push a synthetic request context so those
    fall back cleanly to their "no session" branch.
    """
    from flask import current_app  # noqa: PLC0415

    with current_app.test_request_context("/admin/digest"):
        return render_template("email/daily_digest.html", p=payload)


def send_digest(*, window_hours: Optional[int] = None) -> bool:
    """Build, render, and send the digest. Returns True on confirmed send."""
    from shared.email import send_daily_digest  # noqa: PLC0415

    hours = window_hours
    if hours is None:
        raw_hours = os.environ.get("DIGEST_WINDOW_HOURS", "24").strip()
        try:
            hours = int(raw_hours) if raw_hours else 24
        except ValueError as exc:
            raise ValueError(
                f"DIGEST_WINDOW_HOURS must be an integer between 1 and {24 * 365}, got {raw_hours!r}"
            ) from exc
    if (
        isinstance(hours, bool)
        or not isinstance(hours, int)
        or hours < 1
        or hours > 24 * 365
    ):
        raise ValueError(
            f"window_hours must be an integer between 1 and {24 * 365}, got {hours!r}"
        )

    payload = build_payload(window_hours=hours)
    html = render_digest_html(payload)

    when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    subject = f"tools.ranomics.com — Daily digest — {when}"

    recipient = os.environ.get("STAFF_NOTIFY_EMAIL", "leo@ranomics.com").strip()
    if not recipient:
        logger.warning("digest: STAFF_NOTIFY_EMAIL unset; skipping send")
        return False
    return send_daily_digest(
        to_email=recipient,
        subject=subject,
        html_body=html,
        payload_summary={
            "signups": payload.signups_total,
            "rejections": payload.rejections_total,
            "runs": payload.runs_total,
            "active_users": payload.active_users,
        },
    )
