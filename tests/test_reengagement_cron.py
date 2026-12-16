"""The idle balance reminder (``cron.reengagement``) and auth user listing."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

# At module level, not inside _cli: modules app imports bind
# get_service_client at their own import (shared/idempotency.py:94), so
# importing app while a test has it patched leaves the fake bound after the
# test. test_cli_tests_leave_no_fake_client_bound checks this.
from app import create_app

pytestmark = pytest.mark.usefixtures("isolate_supabase")

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fake Supabase
# ---------------------------------------------------------------------------


class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters = db, table, []
        self.op, self.payload, self.rng = "select", None, None

    def select(self, *_a, **_k):
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def is_(self, col, val):
        assert val == "null"
        self.filters.append(lambda r: r.get(col) is None)
        return self

    def lte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r[col] <= val)
        return self

    def gt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r[col] > val)
        return self

    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def order(self, *_a, **_k):
        return self

    def range(self, a, b):
        self.rng = (a, b)
        return self

    def execute(self):
        rows = [r for r in self.db.tables[self.table] if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in rows:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in rows])
        if self.table == "wallet_transactions":
            rows.sort(key=lambda r: r["id"])
        if self.rng:
            rows = rows[self.rng[0]:self.rng[1] + 1]
        return SimpleNamespace(data=[dict(r) for r in rows])


class _Db:
    def __init__(self):
        self.tables = {"user_wallets": [], "wallet_transactions": [], "tool_jobs": []}
        self.auth = None

    def table(self, name):
        return _Q(self, name)


# ---------------------------------------------------------------------------
# cron.reengagement: 14-day idle, never-ran users, 30-day cap, pagination
# ---------------------------------------------------------------------------


def _user(uid, created, sent_at=None):
    meta = {"reengagement_email_sent_at": sent_at} if sent_at else {}
    return SimpleNamespace(id=uid, email=f"{uid}@example.com",
                           user_metadata=meta, created_at=created)


class _Admin:
    def __init__(self, users):
        self.users, self.calls = users, []

    def list_users(self, page=None, per_page=None):
        self.calls.append((page, per_page))
        start = (page - 1) * per_page
        return self.users[start:start + per_page]


def _reengagement_db(users, jobs):
    d = _Db()
    for u in users:
        d.tables["user_wallets"].append({"user_id": u.id, "balance_usd": 5})
    d.tables["tool_jobs"] = jobs
    d.auth = SimpleNamespace(admin=_Admin(users))
    return d


def _ago(days):
    return (NOW - timedelta(days=days)).isoformat()


def test_idle_reminder_frequency_cap(monkeypatch):
    from cron import reengagement
    users = [
        _user("idle", _ago(60)),
        _user("recent-send", _ago(60), sent_at=_ago(10)),
        _user("old-send", _ago(60), sent_at=_ago(31)),
        _user("active", _ago(60)),
        _user("never-ran-old", _ago(20)),
        _user("never-ran-new", _ago(3)),
        _user("job-without-timestamp", _ago(60)),
    ]
    jobs = [{"user_id": u, "tool": "mpnn", "created_at": _ago(d)}
            for u, d in [("idle", 15), ("recent-send", 20), ("old-send", 20), ("active", 2)]]
    jobs.append({"user_id": "job-without-timestamp", "tool": "mpnn", "created_at": None})
    d = _reengagement_db(users, jobs)
    monkeypatch.setattr("shared.credits.get_service_client", lambda: d)
    got = {c.user_id for c in reengagement.find_candidates(now=NOW)}
    assert got == {"idle", "old-send", "never-ran-old"}


def test_reengagement_pages_through_all_users(monkeypatch):
    from cron import reengagement
    monkeypatch.setattr("shared.credits._AUTH_USERS_PAGE", 2)
    users = [_user(f"u{i}", _ago(60)) for i in range(5)]
    d = _reengagement_db(users, [])
    monkeypatch.setattr("shared.credits.get_service_client", lambda: d)
    got = {c.user_id for c in reengagement.find_candidates(now=NOW)}
    assert got == {f"u{i}" for i in range(5)}
    assert [p for p, _ in d.auth.admin.calls] == [1, 2, 3, 4]


# ---------------------------------------------------------------------------
# Listing auth users times out: nothing sent, run fails (cron run e72fc157)
# ---------------------------------------------------------------------------


class _TimeoutAdmin(_Admin):
    """Serves page 1, then times out, as the 2026-09-29 reengagement run did."""

    def list_users(self, page=None, per_page=None):
        if page > 1:
            raise httpx.ReadTimeout("timed out")
        return super().list_users(page, per_page)


def _cli(args):
    return create_app().test_cli_runner().invoke(args=args)


@pytest.mark.parametrize("admin_cls", [_Admin, _TimeoutAdmin])
def test_reengagement_list_timeout_sends_nothing_and_fails(monkeypatch, admin_cls):
    sends = []
    monkeypatch.setattr("shared.email.send_reengagement_email",
                        lambda **kw: sends.append(kw) or True)
    monkeypatch.setattr("cron.reengagement._stamp_reengagement", lambda *_: True)
    monkeypatch.setattr("cron.reengagement._suggested_tools_for",
                        lambda *_a, **_k: [{"slug": "mpnn"}])
    d = _reengagement_db([_user("idle", _ago(60))], [])
    d.auth = SimpleNamespace(admin=admin_cls(d.auth.admin.users))
    monkeypatch.setattr("shared.credits.get_service_client", lambda: d)
    result = _cli(["reengagement:send"])
    if admin_cls is _Admin:  # control: the same fake does send when listing works
        assert result.exit_code == 0, result.output
        assert len(sends) == 1
        return
    assert result.exit_code != 0, result.output
    assert "qualified=0 sent=0" in result.output
    assert "errors=1" in result.output
    assert sends == []


def test_cli_tests_leave_no_fake_client_bound():
    """Runs after the _cli tests above; no module keeps a fake this file
    patched in."""
    leaked = sorted(
        name for name, mod in list(sys.modules.items())
        if getattr(getattr(mod, "get_service_client", None), "__module__", None)
        == __name__
    )
    assert leaked == []


def test_gotrue_client_gets_the_bounded_timeout():
    """GoTrue builds its httpx Client with no timeout (httpx default: 5s)."""
    from shared import supabase_client
    from supabase_auth._sync import gotrue_base_api

    c = gotrue_base_api.Client()
    assert c.timeout.read == supabase_client._CLIENT_TIMEOUT_S
    assert gotrue_base_api.Client(timeout=7).timeout == httpx.Timeout(7)
