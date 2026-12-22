"""Service-role Supabase client and session user resolution.

This module used to be the customer-facing credits middleware. The USD
wallet (``shared.wallet``) is the money path now, and nothing here
writes the ``credits_ledger`` table.

Public surface
--------------
* ``get_service_client`` — service-role Supabase client, for table
  reads that need to bypass RLS.
* ``UserContext`` + ``load_user_context`` — session-bound user resolution
  (id, email, tier). The customer-facing balance now lives in the wallet
  and is read separately.
* ``get_tier`` — tier-label read used by admin views and
  ``load_user_context``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

from flask import session

from shared.supabase_client import _client_options, get_supabase_client

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Service-role client — used for ledger writes + balance reads. Distinct from
# the anon client auth.py uses. If SUPABASE_SERVICE_ROLE_KEY is absent we
# fall back to the standard client so local dev without a service key still
# boots; production MUST set the service-role key.
# ---------------------------------------------------------------------------


def service_client_available() -> bool:
    """True when ``get_service_client()`` can build a client from the env
    as it stands right now.

    Environment reads only -- it does NOT build a client. ``get_service_client``
    falls back to ``get_supabase_client`` when the service-role key is absent,
    so either key counts.

    Exists so a caller that hands the insert to another thread can decide on
    its OWN thread whether the work is worth detaching. The env read is free;
    the construction behind it is not (a bare ``httpx.Client()`` measured
    253-285 ms on the 2026-09-21 dev box, and it is the bulk of what
    ``create_client`` costs), which is why only this half moves to the caller.

    Agreement with ``get_service_client`` across the credential matrix is
    enforced by ``test_predicate_agrees_with_get_service_client`` in
    tests/test_events_thread_isolation.py.
    """
    if not os.environ.get("SUPABASE_URL", "").strip():
        return False
    return bool(
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        or os.environ.get("SUPABASE_KEY", "").strip()
        or os.environ.get("SUPABASE_ANON_KEY", "").strip()
    )


def get_service_client():
    """Return a Supabase client authenticated with the service-role key.

    Falls back to the anon client if the service-role key is not configured
    so local dev does not crash. In production, this key is mandatory.
    """
    url = os.environ.get("SUPABASE_URL", "").strip()
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not service_key:
        logger.warning(
            "SUPABASE_SERVICE_ROLE_KEY not set — falling back to anon "
            "client. Credits writes will fail under RLS in production."
        )
        return get_supabase_client()
    try:
        from supabase import create_client  # noqa: PLC0415
        return create_client(url, service_key, options=_client_options())
    except Exception:
        logger.warning(
            "Could not create service-role Supabase client.", exc_info=True
        )
        return None


_AUTH_USERS_PAGE = 1000
_MAX_AUTH_USER_PAGES = 1000


def list_all_auth_users(client) -> list:  # noqa: ANN001
    """Every auth.users row. ``admin.list_users()`` with no page argument
    returns only the first page (GoTrue's default page size is 50)."""
    users: list = []
    for page_no in range(1, _MAX_AUTH_USER_PAGES + 1):
        page = client.auth.admin.list_users(page=page_no, per_page=_AUTH_USERS_PAGE)
        rows = getattr(page, "users", None)
        batch = list((page or []) if rows is None else rows)
        if not batch:
            return users
        users.extend(batch)
    raise RuntimeError(
        f"list_all_auth_users pagination exceeded {_MAX_AUTH_USER_PAGES} pages"
    )


# ---------------------------------------------------------------------------
# User context helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserContext:
    """Minimal user context resolved from the Flask session."""

    user_id: str
    email: str
    tier: str


def _resolve_user_id(email: str) -> Optional[str]:
    """Look up the Supabase auth user id for the given email.

    Uses server-side filtered lookup via :func:`shared.auth.find_auth_user_by_email`
    rather than paging all auth users. Returns None if not found or unavailable.
    """
    client = get_service_client()
    if client is None:
        return None
    try:
        from shared.auth import find_auth_user_by_email  # noqa: PLC0415

        user = find_auth_user_by_email(client, email)
        if user is None:
            return None
        uid = getattr(user, "id", None) or (
            user.get("id") if isinstance(user, dict) else None
        )
        return str(uid) if uid else None
    except Exception:
        logger.warning("Could not resolve Supabase user id.", exc_info=True)
    return None


def get_tier(user_id: str) -> str:
    """Return the current tier label for the user ('free' if none)."""
    client = get_service_client()
    if client is None:
        return "free"
    try:
        response = (
            client.table("user_tier")
            .select("tier")
            .eq("user_id", user_id)
            .maybe_single()
            .execute()
        )
        data = getattr(response, "data", None)
        if data and data.get("tier"):
            return str(data["tier"])
    except Exception:
        logger.warning(
            "Could not read user tier for user %s", user_id, exc_info=True
        )
    return "free"


def load_user_context() -> Optional[UserContext]:
    """Resolve the current signed-in user's id, tier, and email.

    Returns None if no user is signed in or if Supabase is misconfigured.
    """
    email = session.get("user_email")
    if not email:
        return None
    # Login route stashes user_id at sign-in time; using it here avoids a
    # paginated admin.list_users() round-trip on every authenticated render.
    user_id = session.get("user_id") or _resolve_user_id(email)
    if not user_id:
        logger.warning(
            "load_user_context: no user_id for %s — context falls back to None.",
            email,
        )
        return None
    return UserContext(
        user_id=user_id,
        email=email,
        tier=get_tier(user_id),
    )
