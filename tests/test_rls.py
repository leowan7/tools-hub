"""RLS regression tests for the Ranomics tools-hub Supabase schema.

Stream G (Wave-0 hardening). These tests hit a live Supabase project with
the anon key and assert that Row-Level Security is in force on every
user-scoped table AND every user-scoped view.

They exist because migrations 0001 and 0002 created views that defaulted
to SECURITY DEFINER — the views bypassed RLS on their underlying tables.
Migration 0003 recreated them with security_invoker = true. This test
suite is the tripwire: if anyone ever recreates a view without the
invoker flag, these assertions fail before the change reaches prod.

Environment
-----------
    SUPABASE_URL          — project URL (same one app code uses)
    SUPABASE_ANON_KEY     — anon/publishable key; RLS-gated

The tests skip (do not fail) when either env var is missing, so they are
safe to run in contributor environments that have no Supabase access.

Usage
-----
    pytest tests/test_rls.py -v
"""

from __future__ import annotations

import os

import pytest

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "").strip()

USER_SCOPED_TABLES = (
    "user_tier",
    "credits_ledger",
    "scout_runs",
    "tool_jobs",
    "lab_campaigns",
    "workspaces",
    "user_profiles",
    "user_wallets",
    "wallet_transactions",
    "api_keys",
    "compute_campaigns",
    "design_targets",
)
USER_SCOPED_VIEWS = (
    "credits_balance",
    "scout_run_count_30d",
    "workspaces_active",
    "workspaces_history",
    "wallet_30d_spend",
    "wallet_auto_reload_24h",
    "wallet_auto_reload_month",
    "tool_jobs_p90",
)
DENY_ALL_TABLES = (
    "stripe_events",
    "request_idempotency",
    "scout_handoffs",
    "signup_rejections",
    "user_events",
    "funnel_alerts",
    "webhook_deliveries",
    "email_events",
)


def _assert_anon_blocked(anon_client, relation: str, *, kind: str) -> None:
    """Assert an unauthenticated anon caller cannot read any row from *relation*.

    Two outcomes are acceptable:
      1. Empty list — RLS filtered every row for the anon role.
      2. PostgREST APIError with Postgres code 42501 (insufficient_privilege) —
         table/view SELECT was explicitly revoked from anon (stronger signal,
         used on secret-bearing tables and reporting views after migrations
         0050–0052).
    """
    try:
        from postgrest.exceptions import APIError  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        APIError = Exception  # type: ignore[assignment,misc]

    try:
        response = anon_client.table(relation).select("*").limit(1).execute()
    except APIError as exc:
        code = getattr(exc, "code", None) or (
            exc.args[0].get("code") if exc.args and isinstance(exc.args[0], dict) else None
        )
        assert code == "42501", (
            f"anon hit {kind} public.{relation} and got an unexpected error "
            f"({code}): {exc!r}"
        )
        return

    rows = getattr(response, "data", []) or []
    assert rows == [], (
        f"anon read {len(rows)} row(s) from {kind} public.{relation}; "
        "RLS/security_invoker is off or permissions are too permissive"
    )


@pytest.fixture(scope="module")
def anon_client():
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        pytest.skip("SUPABASE_URL / SUPABASE_ANON_KEY not configured")
    try:
        from supabase import create_client
    except ImportError:
        pytest.skip("supabase package not installed")
    return create_client(SUPABASE_URL, SUPABASE_ANON_KEY)


@pytest.mark.parametrize("table", USER_SCOPED_TABLES)
def test_anon_cannot_read_user_scoped_table(anon_client, table):
    """Unauthenticated anon caller must be blocked from user-scoped tables."""
    _assert_anon_blocked(anon_client, table, kind="table")


@pytest.mark.parametrize("view", USER_SCOPED_VIEWS)
def test_anon_cannot_read_user_scoped_view(anon_client, view):
    """Views over RLS-protected tables must honour RLS or revoke anon SELECT."""
    _assert_anon_blocked(anon_client, view, kind="view")


@pytest.mark.parametrize("table", DENY_ALL_TABLES)
def test_anon_denied_on_deny_all_table(anon_client, table):
    """Tables with RLS on and zero anon policies must block anon reads."""
    _assert_anon_blocked(anon_client, table, kind="deny-all table")
