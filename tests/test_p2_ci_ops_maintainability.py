"""Regression tests for PR 4 (P2 CI, ops scripts, scaling, and hardening).

Covers all four PR 4 pillars:
  1. CI workflow hardening (permissions, step-level secrets, Python 3.13) and .railwayignore.
  2. Cron pagination/bounds/filters and ops-script billing/exit-code/lazy-env fixes.
  3. O(1) auth user-by-ID lookup, pagination caps, and case-insensitive is_staff_email.
  4. Google OIDC nonce/exp, prep/scout hotspot caps, Resend type guards, email_domain
     EU uni-* matching, WeChat/Alipay quote integrity, bounded wallet alert cache,
     paginated storage checks, developability scoring guards, Scout .mmcif parity,
     and expanded RLS inventory.
"""

from __future__ import annotations

import base64
import importlib
import io
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, NonCallableMock, patch

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.usefixtures("isolate_supabase")


# ---------------------------------------------------------------------------
# Pillar 1: CI Workflows & .railwayignore
# ---------------------------------------------------------------------------


class TestCIWorkflowsAndRailwayIgnore:
    def test_drift_workflows_have_permissions_and_timeout(self):
        for rel in (
            ".github/workflows/contracts-drift.yml",
            ".github/workflows/vendored-drift.yml",
        ):
            data = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
            assert data.get("permissions") == {"contents": "read"}, rel
            for job_name, job in (data.get("jobs") or {}).items():
                assert job.get("timeout-minutes") == 5, f"{rel}:{job_name}"

    def test_synthetic_smoke_and_client_ip_probe_scope_secrets_to_steps(self):
        smoke = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/synthetic-smoke.yml").read_text(encoding="utf-8")
        )
        for job in (smoke.get("jobs") or {}).values():
            job_env = job.get("env") or {}
            assert "RK_LIVE_KEY" not in job_env
            assert "METRICS_TOKEN" not in job_env

        # Verify exact step-level wiring in synthetic-smoke.yml
        drift_steps = (smoke["jobs"]["deploy-drift"].get("steps") or [])
        for step in drift_steps:
            step_env = step.get("env") or {}
            assert "RK_LIVE_KEY" not in step_env
            assert "METRICS_TOKEN" not in step_env

        smoke_steps = {s["name"]: s for s in (smoke["jobs"]["smoke"].get("steps") or [])}
        assert "RK_LIVE_KEY" in (smoke_steps["Guard - RK_LIVE_KEY is set"].get("env") or {})
        assert "RK_LIVE_KEY" in (smoke_steps["Run Platform API smoke"].get("env") or {})
        assert "METRICS_TOKEN" in (smoke_steps["Check Epitope Scout refusal rate"].get("env") or {})
        for non_secret_step in ("Checkout", "Set up Python 3.13"):
            env = smoke_steps[non_secret_step].get("env") or {}
            assert "RK_LIVE_KEY" not in env
            assert "METRICS_TOKEN" not in env
        assert "METRICS_TOKEN" not in (smoke_steps["Run Platform API smoke"].get("env") or {})
        assert "RK_LIVE_KEY" not in (smoke_steps["Check Epitope Scout refusal rate"].get("env") or {})

        probe = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/client-ip-probe.yml").read_text(encoding="utf-8")
        )
        for job in (probe.get("jobs") or {}).values():
            job_env = job.get("env") or {}
            assert "METRICS_TOKEN" not in job_env
        probe_steps = probe["jobs"]["probe"].get("steps") or []
        assert any("METRICS_TOKEN" in (s.get("env") or {}) for s in probe_steps)

    @pytest.mark.parametrize(
        "rel",
        [
            ".github/workflows/synthetic-smoke.yml",
            ".github/workflows/pip-audit.yml",
            ".github/workflows/uniprot-capability.yml",
        ],
    )
    def test_workflows_pinned_to_python_313(self, rel):
        data = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
        setup_steps = [
            step
            for job in (data.get("jobs") or {}).values()
            for step in (job.get("steps") or [])
            if str(step.get("uses") or "").startswith("actions/setup-python@")
        ]
        assert setup_steps, f"{rel} has no actions/setup-python step"
        for step in setup_steps:
            py_ver = str((step.get("with") or {}).get("python-version") or "")
            assert py_ver == "3.13", f"{rel} step {step.get('name')!r} has python-version={py_ver!r}"

    def test_railwayignore_excludes_dev_junk_but_keeps_tmp_calibration(self):
        lines = [
            ln.strip()
            for ln in (REPO_ROOT / ".railwayignore").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        for expected in (".coverage", "htmlcov/", ".mypy_cache/", ".ruff_cache/", ".vscode/", "*.log"):
            assert expected in lines
        assert "tmp/" not in lines
        assert "tmp" not in lines


# ---------------------------------------------------------------------------
# Pillar 2: Cron & Ops Scripts
# ---------------------------------------------------------------------------


class TestCronAndOpsScripts:
    def test_daily_digest_rejects_invalid_window_hours(self, monkeypatch):
        from cron import daily_digest

        for bad in (True, False, 0, -5, 24 * 366, "abc"):
            with pytest.raises(ValueError):
                daily_digest.build_payload(window_hours=bad)  # type: ignore[arg-type]

        monkeypatch.setenv("DIGEST_WINDOW_HOURS", "0")
        with pytest.raises(ValueError):
            daily_digest.send_digest(window_hours=None)

    def test_daily_digest_paged_rows_caps_runaway_pages_and_deduplicates_drift(self, monkeypatch):
        from cron import daily_digest

        monkeypatch.setattr(daily_digest, "_LEDGER_PAGE", 2)
        monkeypatch.setattr(daily_digest, "_MAX_PAGES", 3)

        class _InfiniteQuery:
            def range(self, a, b):
                return self

            def execute(self):
                return SimpleNamespace(data=[{"id": 1}, {"id": 2}])

        with pytest.raises(RuntimeError, match="exceeded"):
            daily_digest._paged_rows(lambda: _InfiniteQuery(), label="test_infinite")

        # Concurrent insert shifting OFFSET forward duplicates row id=2 across pages:
        # _paged_rows must deduplicate without stalling or looping forever.
        pages = [
            [{"id": "r1"}, {"id": "r2"}],
            [{"id": "r2"}, {"id": "r3"}],
            [{"id": "r4"}],
        ]
        calls: list[tuple[int, int]] = []

        class _ShiftingQuery:
            def __init__(self):
                self._rng = (0, 1)

            def range(self, a, b):
                self._rng = (a, b)
                calls.append((a, b))
                return self

            def execute(self):
                idx = self._rng[0] // 2
                return SimpleNamespace(data=pages[idx] if idx < len(pages) else [])

        monkeypatch.setattr(daily_digest, "_MAX_PAGES", 10)
        got = daily_digest._paged_rows(lambda: _ShiftingQuery(), label="shifting", id_key="id")
        assert [r["id"] for r in got] == ["r1", "r2", "r3", "r4"]
        assert calls == [(0, 1), (2, 3), (4, 5)]

    def test_daily_digest_freezes_window_end_and_orders_append_only_ascending(self, monkeypatch):
        from cron import daily_digest

        recorded: list[tuple[str, list[tuple[str, object]], list[tuple[str, bool]]]] = []

        class _RecorderQ:
            def __init__(self, table_name):
                self._table = table_name
                self._lt: list[tuple[str, object]] = []
                self._orders: list[tuple[str, bool]] = []

            def select(self, *_a, **_k):
                return self

            def gte(self, *_a, **_k):
                return self

            def lt(self, col, val):
                self._lt.append((col, val))
                return self

            def eq(self, *_a, **_k):
                return self

            def in_(self, *_a, **_k):
                return self

            def order(self, col, desc=False):
                self._orders.append((col, desc))
                return self

            def range(self, *_a, **_k):
                return self

            def execute(self):
                recorded.append((self._table, list(self._lt), list(self._orders)))
                return SimpleNamespace(data=[])

        fake_client = SimpleNamespace(table=lambda name: _RecorderQ(name))
        monkeypatch.setattr("shared.credits.get_service_client", lambda: fake_client)
        monkeypatch.setattr("shared.credits.list_all_auth_users", lambda _c: [])
        payload = daily_digest.build_payload(window_hours=24)

        by_table: dict[str, list[tuple[list[tuple[str, object]], list[tuple[str, bool]]]]] = {}
        for tbl, lts, orders in recorded:
            by_table.setdefault(tbl, []).append((lts, orders))

        for tbl in ("signup_rejections", "tool_jobs", "user_events", "wallet_transactions"):
            assert any(
                ("created_at", payload.window_end) in lts
                and orders == [("created_at", False), ("id", False)]
                for lts, orders in by_table.get(tbl, [])
            ), f"{tbl} missing frozen window_end upper bound or ascending (created_at, id) order"

    def test_reengagement_skips_frozen_wallet_and_internal_emails(self, monkeypatch):
        from cron import reengagement

        now = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        old = (now - timedelta(days=30)).isoformat()

        users = [
            SimpleNamespace(id="u-ok", email="researcher@biotech.com", user_metadata={}, created_at=old),
            SimpleNamespace(id="u-frozen", email="frozen@biotech.com", user_metadata={}, created_at=old),
            SimpleNamespace(id="u-staff", email="leo@ranomics.com", user_metadata={}, created_at=old),
            SimpleNamespace(id="u-leo-gmail", email="leowan7test@gmail.com", user_metadata={}, created_at=old),
        ]
        wallets = [
            {"user_id": "u-ok", "balance_usd": 10.0, "wallet_frozen": False},
            {"user_id": "u-frozen", "balance_usd": 10.0, "wallet_frozen": True},
            {"user_id": "u-staff", "balance_usd": 10.0, "wallet_frozen": False},
            {"user_id": "u-leo-gmail", "balance_usd": 10.0, "wallet_frozen": False},
        ]

        class _Q:
            def __init__(self, rows):
                self._rows = rows
                self._rng = None

            def select(self, *_a, **_k):
                return self

            def gt(self, col, val):
                self._rows = [r for r in self._rows if (r.get(col) or 0) > val]
                return self

            def in_(self, col, vals):
                self._rows = [r for r in self._rows if r.get(col) in vals]
                return self

            def order(self, *_a, **_k):
                return self

            def range(self, a, b):
                self._rng = (a, b)
                return self

            def execute(self):
                rows = list(self._rows)
                if self._rng:
                    rows = rows[self._rng[0] : self._rng[1] + 1]
                return SimpleNamespace(data=rows)

        class _Admin:
            def list_users(self, page=1, per_page=50):
                return users if page == 1 else []

        client = SimpleNamespace(
            table=lambda name: _Q(wallets if name == "user_wallets" else []),
            auth=SimpleNamespace(admin=_Admin()),
        )
        monkeypatch.setattr("shared.credits.get_service_client", lambda: client)

        got = {c.user_id for c in reengagement.find_candidates(now=now)}
        assert got == {"u-ok"}

    def test_sweep_stuck_jobs_validates_bounds_and_collects_all_pages(self, monkeypatch):
        from cron import sweep_stuck_jobs

        for bad in (True, False, 0, -1, 60 * 24 * 31):
            with pytest.raises(ValueError):
                sweep_stuck_jobs.sweep_stuck_jobs(pending_age_minutes=bad)  # type: ignore[arg-type]

        for bad in (True, False, 0, -2, 24 * 31):
            with pytest.raises(ValueError):
                sweep_stuck_jobs.sweep_stuck_jobs(running_age_hours=bad)  # type: ignore[arg-type]

        monkeypatch.setattr(sweep_stuck_jobs, "_SWEEP_PAGE", 2)
        all_rows = [{"id": f"j-{i}"} for i in range(5)]

        class _PagedQ:
            def __init__(self):
                self._rng = (0, 1)

            def order(self, *_a, **_k):
                return self

            def range(self, a, b):
                self._rng = (a, b)
                return self

            def execute(self):
                return SimpleNamespace(data=all_rows[self._rng[0] : self._rng[1] + 1])

        collected = sweep_stuck_jobs._paged_sweep_rows(lambda: _PagedQ(), label="test")
        assert [r["id"] for r in collected] == [f"j-{i}" for i in range(5)]

    def test_finalize_stuck_job_passes_gpu_seconds_and_rejects_bad_runtime(self, monkeypatch):
        import scripts.finalize_stuck_job as mod

        fake_job = SimpleNamespace(
            id="job-1",
            user_id="u-1",
            status="running",
            tool="boltzgen",
            inputs={},
            gpu_seconds_used=6000,
        )
        calls = []

        monkeypatch.setattr(mod, "get_job", lambda _jid: fake_job)
        monkeypatch.setattr(mod, "reconstruct", lambda _j: [{"scores": {"refolding_rmsd": 1.0}}])
        monkeypatch.setattr(mod, "run_level_keys", lambda _j, _c: {})

        def _complete(job_id, **kwargs):
            calls.append((job_id, kwargs))
            return SimpleNamespace(id=job_id, status="succeeded", result=kwargs.get("result"))

        monkeypatch.setattr(mod, "complete_job", _complete)

        monkeypatch.setattr(
            sys, "argv", ["finalize_stuck_job.py", "--job-id", "job-1", "--runtime-minutes", "12.5", "--commit"]
        )
        assert mod.main() == 0
        assert len(calls) == 1
        assert calls[0][1]["gpu_seconds_used"] == 750

        # Tiny positive runtime rounds up to 1s (never 0s).
        calls.clear()
        monkeypatch.setattr(
            sys, "argv", ["finalize_stuck_job.py", "--job-id", "job-1", "--runtime-minutes", "0.001", "--commit"]
        )
        assert mod.main() == 0
        assert calls[0][1]["gpu_seconds_used"] == 1

        # Omitted --runtime-minutes preserves heartbeat-persisted job.gpu_seconds_used.
        calls.clear()
        monkeypatch.setattr(sys, "argv", ["finalize_stuck_job.py", "--job-id", "job-1", "--commit"])
        assert mod.main() == 0
        assert calls[0][1]["gpu_seconds_used"] == 6000

        for bad in ("0", "-5", "nan", "inf", "1e307", "1e8", "1440.1"):
            monkeypatch.setattr(
                sys, "argv", ["finalize_stuck_job.py", "--job-id", "job-1", "--runtime-minutes", bad]
            )
            assert mod.main() == 1

    def test_check_refusal_rate_float_env_validates_range_and_finiteness(self, monkeypatch):
        import scripts.check_refusal_rate as mod

        for bad in ("nan", "inf", "-0.1", "1.5", "not-a-float"):
            monkeypatch.setenv("REFUSAL_RATE_THRESHOLD", bad)
            assert mod._float_env("REFUSAL_RATE_THRESHOLD", 0.15, min_value=0.0, max_value=1.0) == 0.15

        monkeypatch.setenv("REFUSAL_RATE_THRESHOLD", "0.25")
        assert mod._float_env("REFUSAL_RATE_THRESHOLD", 0.15, min_value=0.0, max_value=1.0) == 0.25

    def test_smoke_platform_api_imports_without_rk_live_key_and_fails_on_cleanup(self, monkeypatch):
        monkeypatch.delenv("RK_LIVE_KEY", raising=False)
        import scripts.smoke_platform_api as mod

        importlib.reload(mod)
        assert mod.RK_LIVE_KEY == ""
        results = [mod.Step("step1", True, 10, "ok")]
        assert mod._summarise(results, experiment_id="exp-1", cleaned=False, started_clean=True) == 1
        assert mod._summarise(results, experiment_id="exp-1", cleaned=True, started_clean=True) == 0

    def test_backfill_chain_sequences_validates_args_and_returns_nonzero_on_failure(self, monkeypatch):
        import scripts.backfill_chain_sequences as mod

        for bad_args in (
            ["--batch", "0"],
            ["--limit", "-1"],
            ["--min-age-minutes", "-1"],
            ["--pause", "-0.1"],
            ["--pause", "nan"],
            ["--pause", "inf"],
        ):
            with pytest.raises(SystemExit) as exc:
                mod.main(bad_args)
            assert exc.value.code == 2

        class _RowQ:
            def select(self, *_a, **_k):
                return self

            def in_(self, *_a, **_k):
                return self

            def lt(self, *_a, **_k):
                return self

            def eq(self, *_a, **_k):
                return self

            def execute(self):
                return SimpleNamespace(
                    data=[{"id": "j-1", "user_id": "u-1", "tool": "boltzgen", "status": "succeeded"}]
                )

        fake_client = SimpleNamespace(table=lambda _name: _RowQ())
        monkeypatch.setattr(mod, "get_service_client", lambda: fake_client)

        def _failing_backfill(row, *, failed, **_kwargs):
            failed.add(row["id"])
            return 0

        monkeypatch.setattr(mod, "backfill_job", _failing_backfill)
        assert mod.main(["--ids", "j-1", "--pause", "0", "--retries", "0"]) == 1

        monkeypatch.setattr(mod, "backfill_job", lambda _row, **_kwargs: 1)
        assert mod.main(["--ids", "j-1", "--pause", "0", "--retries", "0"]) == 0


# ---------------------------------------------------------------------------
# Pillar 3: Auth Scaling, Pagination Caps & Case-Insensitive Staff Check
# ---------------------------------------------------------------------------


class TestAuthScalingAndStaffCheck:
    def test_is_staff_email_case_insensitive_and_dynamic(self, monkeypatch):
        from shared import auth

        assert auth.is_staff_email("LEO@RANOMICS.COM") is True
        assert auth.is_staff_email("  Leo@Ranomics.com  ") is True
        assert auth.is_staff_email("user@example.com") is False
        assert auth.is_staff_email(None) is False
        assert auth.is_staff_email("") is False

        monkeypatch.setattr(auth, "STAFF_EMAILS", frozenset({"ops@example.com"}))
        assert auth.is_staff_email("OPS@example.com") is True
        assert auth.is_staff_email("leo@ranomics.com") is False

    def test_find_auth_user_by_id_uses_o1_get_user_by_id_and_handles_404(self):
        from shared.auth import find_auth_user_by_id

        calls = []

        class _Admin:
            def get_user_by_id(self, uid):
                calls.append(uid)
                if uid == "u-found":
                    return SimpleNamespace(
                        user=SimpleNamespace(id="u-found", email="a@b.com", user_metadata={"k": "v"})
                    )
                err = RuntimeError("User not found")
                err.status = 404
                raise err

            def list_users(self, **_k):
                raise AssertionError("list_users must not be called when get_user_by_id exists")

        client = SimpleNamespace(auth=SimpleNamespace(admin=_Admin()))
        found = find_auth_user_by_id(client, "u-found")
        assert found["id"] == "u-found"
        assert found["email"] == "a@b.com"
        assert found["user_metadata"] == {"k": "v"}
        assert find_auth_user_by_id(client, "u-missing") is None
        assert calls == ["u-found", "u-missing"]

    def test_find_auth_user_by_id_handles_non_callable_mock_and_propagates_500(self):
        from shared.auth import find_auth_user_by_id

        # NonCallableMock has get_user_by_id only if explicitly configured;
        # fallback to list_all_auth_users works cleanly for list-only test doubles.
        class _ListOnlyAdmin:
            def list_users(self, page=1, per_page=50):
                return [SimpleNamespace(id="u-9", email="nine@ex.com", user_metadata={})] if page == 1 else []

        client = SimpleNamespace(auth=SimpleNamespace(admin=_ListOnlyAdmin()))
        found = find_auth_user_by_id(client, "u-9")
        assert found["email"] == "nine@ex.com"

        # Transient 500/502 error MUST propagate even if message says "not found".
        class _ErrAdmin:
            def get_user_by_id(self, _uid):
                err = RuntimeError("upstream target not found")
                err.status = 502
                raise err

        with pytest.raises(RuntimeError, match="upstream target not found"):
            find_auth_user_by_id(SimpleNamespace(auth=SimpleNamespace(admin=_ErrAdmin())), "u-1")

        # Bare DNS/transport "Host not found" (no 404 status) MUST propagate.
        class _DnsAdmin:
            def get_user_by_id(self, _uid):
                raise RuntimeError("Host not found")

        with pytest.raises(RuntimeError, match="Host not found"):
            find_auth_user_by_id(SimpleNamespace(auth=SimpleNamespace(admin=_DnsAdmin())), "u-1")

        # Non-user dict responses ({}, {"error": "..."}) must normalize to None.
        class _BadDictAdmin:
            def get_user_by_id(self, uid):
                return {} if uid == "empty" else {"error": "unexpected"}

        bad_client = SimpleNamespace(auth=SimpleNamespace(admin=_BadDictAdmin()))
        assert find_auth_user_by_id(bad_client, "empty") is None
        assert find_auth_user_by_id(bad_client, "err") is None

        # NonCallableMock without get_user_by_id does not accidentally trigger MagicMock auto-attr
        mock_admin = NonCallableMock(spec=["list_users"])
        mock_admin.list_users = lambda page=1, per_page=50: (
            [SimpleNamespace(id="u-m", email="m@ex.com", user_metadata={})] if page == 1 else []
        )
        found_mock = find_auth_user_by_id(SimpleNamespace(auth=SimpleNamespace(admin=mock_admin)), "u-m")
        assert found_mock["id"] == "u-m"

    def test_list_all_auth_users_caps_infinite_pages(self, monkeypatch):
        from shared import credits

        monkeypatch.setattr(credits, "_AUTH_USERS_PAGE", 2)
        monkeypatch.setattr(credits, "_MAX_AUTH_USER_PAGES", 3)

        class _LoopAdmin:
            def list_users(self, page=1, per_page=2):
                return [SimpleNamespace(id="a"), SimpleNamespace(id="b")]

        client = SimpleNamespace(auth=SimpleNamespace(admin=_LoopAdmin()))
        with pytest.raises(RuntimeError, match="exceeded"):
            credits.list_all_auth_users(client)


# ---------------------------------------------------------------------------
# Pillar 4: OIDC, Prep, Resend, Email Domain, WeChat, Wallet, Storage,
#           Developability, Scout & RLS Inventory
# ---------------------------------------------------------------------------


def _make_fake_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


class TestPillar4Hardening:
    def test_google_oidc_requires_matching_nonce_and_unexpired_exp(self, monkeypatch):
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id.apps.googleusercontent.com")
        monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret")
        from app import create_app

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()

        # Start flow to populate google_oauth state + nonce
        start_resp = client.get("/auth/google")
        assert start_resp.status_code == 302
        assert "nonce=" in start_resp.headers["Location"]
        with client.session_transaction() as sess:
            oauth = dict(sess["google_oauth"])
            state = oauth["state"]
            nonce = oauth["nonce"]

        # Mismatched nonce is rejected
        bad_nonce_token = _make_fake_jwt({
            "aud": "client-id.apps.googleusercontent.com",
            "iss": "https://accounts.google.com",
            "email": "user@example.com",
            "email_verified": True,
            "nonce": "wrong-nonce",
            "exp": int(time.time()) + 300,
        })
        fake_resp = SimpleNamespace(ok=True, json=lambda: {"id_token": bad_nonce_token})
        with patch("blueprints.auth.requests.post", return_value=fake_resp):
            resp = client.get(f"/auth/google/callback?state={state}&code=abc")
        assert resp.status_code == 200
        assert "Google sign-in did not complete" in resp.get_data(as_text=True)

        # Expired exp is rejected
        with client.session_transaction() as sess:
            sess["google_oauth"] = dict(oauth)
        expired_token = _make_fake_jwt({
            "aud": "client-id.apps.googleusercontent.com",
            "iss": "https://accounts.google.com",
            "email": "user@example.com",
            "email_verified": True,
            "nonce": nonce,
            "exp": int(time.time()) - 120,
        })
        fake_resp_exp = SimpleNamespace(ok=True, json=lambda: {"id_token": expired_token})
        with patch("blueprints.auth.requests.post", return_value=fake_resp_exp):
            resp = client.get(f"/auth/google/callback?state={state}&code=abc")
        assert resp.status_code == 200
        assert "Google sign-in did not complete" in resp.get_data(as_text=True)

    def test_resend_event_row_handles_malformed_types(self):
        from webhooks.resend import event_row

        assert event_row("msg_1", "not-a-dict") is None  # type: ignore[arg-type]
        assert event_row("msg_1", {"type": 123, "data": {}}) is None
        assert event_row("msg_1", {"type": "email.bounced", "data": "bad"}) is None
        row = event_row(
            "msg_2",
            {
                "type": "email.bounced",
                "created_at": 12345,
                "data": {
                    "email_id": "em_1",
                    "to": [123, "a@example.com"],
                    "tags": [{"name": "kind", "value": 999}],
                },
            },
        )
        assert row is not None
        assert row["resend_email_id"] == "em_1"
        assert row["recipient"] is None
        assert row["email_kind"] is None
        assert row["event_at"] is None

        # Unhashable tag name and whitespace-only created_at must not crash or emit blank timestamps.
        row_unhashable = event_row(
            "msg_3",
            {
                "type": "email.bounced",
                "created_at": "   ",
                "data": {
                    "email_id": "em_2",
                    "tags": [
                        {"name": ["kind"], "value": "x"},
                        {"name": "kind", "value": "welcome"},
                    ],
                },
            },
        )
        assert row_unhashable is not None
        assert row_unhashable["email_kind"] == "welcome"
        assert row_unhashable["event_at"] is None

    def test_email_domain_eu_uni_pattern(self):
        from shared.email_domain import EmailClass, classify_email

        assert classify_email("alice@uni-tuebingen.de") == EmailClass.ACADEMIC
        assert classify_email("bob@med.uni-heidelberg.de") == EmailClass.ACADEMIC
        assert classify_email("carol@uni-wien.at") == EmailClass.ACADEMIC
        assert classify_email("sales@uni-biotech.com") == EmailClass.BUSINESS
        assert classify_email("ops@uni.de") == EmailClass.BUSINESS
        assert classify_email("ops@uni-.de") == EmailClass.INVALID

    def test_wechat_quote_validation_rejects_tampered_and_future_quotes(self, monkeypatch):
        from billing import wechat

        fake_stripe = SimpleNamespace(PaymentIntent=MagicMock())
        monkeypatch.setattr(wechat, "_stripe_client", lambda: fake_stripe)
        monkeypatch.setattr(wechat, "usd_cny_rate", lambda: (Decimal("6.6757"), "2026-11-25"))

        valid_quote, err = wechat.make_quote("5")
        assert err is None

        # Non-dict quote
        pi, err = wechat.create_wechat_payment_intent("u-1", "not-a-dict")  # type: ignore[arg-type]
        assert pi is None and err

        # Tampered amount_cny (does not match amount_usd * rate)
        tampered = dict(valid_quote, amount_cny="0.01")
        pi, err = wechat.create_wechat_payment_intent("u-1", tampered)
        assert pi is None and "invalid" in err.lower()

        # Boolean field rejected
        bool_quote = dict(valid_quote, quoted_at=True)
        pi, err = wechat.create_wechat_payment_intent("u-1", bool_quote)
        assert pi is None and "invalid" in err.lower()

        # Future quoted_at beyond 60s skew rejected
        future_quote = dict(valid_quote, quoted_at=int(time.time()) + 3600)
        pi, err = wechat.create_wechat_payment_intent("u-1", future_quote)
        assert pi is None and "invalid" in err.lower()

        # Out-of-band rate rejected
        bad_rate = dict(valid_quote, usd_cny_rate="0.1", amount_cny="0.50")
        pi, err = wechat.create_wechat_payment_intent("u-1", bad_rate)
        assert pi is None and "invalid" in err.lower()

        # Sub-fen CNY precision rejected
        sub_fen = dict(valid_quote, amount_cny="33.385")
        pi, err = wechat.create_wechat_payment_intent("u-1", sub_fen)
        assert pi is None and "invalid" in err.lower()

        # Huge Decimal precision (>28 digits on quantize) returns invalid instead of InvalidOperation
        huge_cny = dict(valid_quote, amount_cny="1e27")
        pi, err = wechat.create_wechat_payment_intent("u-1", huge_cny)
        assert pi is None and "invalid" in err.lower()

        # Huge quoted_at (>10**308) returns invalid instead of OverflowError
        huge_ts = dict(valid_quote, quoted_at="9" * 400)
        pi, err = wechat.create_wechat_payment_intent("u-1", huge_ts)
        assert pi is None and "invalid" in err.lower()

        fake_stripe.PaymentIntent.create.assert_not_called()

        # Trailing zero in amount_cny ("33.380") is accepted and normalized to "33.38" in metadata
        fake_stripe.PaymentIntent.create.return_value = {"id": "pi_norm", "status": "requires_action"}
        trailing_zero = dict(valid_quote, amount_cny="33.380")
        pi, err = wechat.create_wechat_payment_intent("u-1", trailing_zero)
        assert err is None and pi is not None
        call_kwargs = fake_stripe.PaymentIntent.create.call_args.kwargs
        assert call_kwargs["metadata"]["amount_cny"] == "33.38"

    def test_wallet_skip_mail_sent_is_bounded_and_requires_wallet_removed(self, monkeypatch):
        from shared import wallet

        assert not hasattr(wallet, "requires_wallet")
        monkeypatch.setattr(wallet, "_SKIP_MAIL_SENT", {})
        monkeypatch.setattr(wallet, "_SKIP_MAIL_MAX_ENTRIES", 5)
        monkeypatch.setattr(wallet, "_send_email_safe", lambda *_a, **_k: None)

        for i in range(12):
            wallet._mail_auto_reload_skipped(
                f"u-{i}", "rate_limited", "send_auto_reload_rate_limited_email"
            )

        assert len(wallet._SKIP_MAIL_SENT) <= 5
        assert ("u-11", "rate_limited") in wallet._SKIP_MAIL_SENT

    def test_storage_input_and_output_exists_paginate(self, monkeypatch):
        from shared import storage

        monkeypatch.setattr(storage, "_LIST_PAGE", 2)
        monkeypatch.setattr(storage, "_MAX_LIST_PAGES", 5)

        class _Bucket:
            def list(self, path=None, options=None):
                opts = options or {}
                offset = opts.get("offset", 0)
                if offset == 0:
                    return [{"name": "a.pdb"}, {"name": "b.pdb"}]
                if offset == 2:
                    return [{"name": "target.pdb"}]
                return []

        fake_client = SimpleNamespace(storage=SimpleNamespace(from_=lambda _b: _Bucket()))
        monkeypatch.setattr(storage, "get_service_client", lambda: fake_client)

        assert storage.input_exists("u1/j1/target.pdb") is True
        assert storage.output_exists(user_id="u1", job_id="j1", filename="target.pdb") is True
        assert storage.input_exists("u1/j1/missing.pdb") is False

    def test_developability_weights_overlap_glycan_and_non_finite_rsa(self):
        from shared.developability.dimensions.liabilities import find_liabilities
        from shared.developability.score import score_developability

        for bad_weights in (
            {"liabilities": True, "charge": 0.0, "aggregation": 0.0},
            {"liabilities": float("nan"), "charge": 0.5, "aggregation": 0.5},
            {"liabilities": -0.5, "charge": 0.75, "aggregation": 0.75},
            {"liabilities": "0.5", "charge": 0.25, "aggregation": 0.25},
        ):
            with pytest.raises(ValueError):
                score_developability("ACDEFGHIKLMNPQRSTVWY", weights=bad_weights)  # type: ignore[arg-type]

        # Overlapping N-glycosylation sequons: NNST contains NNS (pos 2) and NST (pos 3)
        recs = [r for r in find_liabilities("ANNSTA") if r["type"] == "n_glycosylation"]
        assert [(r["position"], r["motif"]) for r in recs] == [(2, "NNS"), (3, "NST")]

        # Non-finite / bool RSA treated as unknown (exposed=None), not exposed
        for bad_rsa in (float("nan"), float("inf"), True):
            recs_rsa = find_liabilities("ANGA", residue_rsa=[0.1, bad_rsa, 0.1, 0.1])
            ng = [r for r in recs_rsa if r["motif"] == "NG"][0]
            assert ng["exposed"] is None

    def test_scout_mmcif_parity_glycan_pro_exclusion_handoff_origin_and_caps(self, tmp_path, monkeypatch):
        from scout import flags, handoff, routes

        # .mmcif in allowed extensions and viewer format normalization
        assert ".mmcif" in routes.ALLOWED_EXTENSIONS
        assert routes._viewer_format(Path("input.mmcif")) == "cif"
        assert routes._viewer_format(Path("input.cif")) == "cif"
        assert routes._viewer_format(Path("input.pdb")) == "pdb"

        # Filename sanitization strips traversal & control chars
        assert routes._safe_display_filename("../../evil\r\n.pdb") == "evil.pdb"
        assert routes._safe_display_filename("C:\\fakepath\\target.mmcif") == "target.mmcif"

        # Glycan proximity excludes N-P-S/T when PRO is at asn_num + 1
        assert "glycan proximity" not in flags.compute_quality_flags(
            "helix", 0.5, 10.0, 0.8, False, residues_str="ASN10,PRO11,SER12"
        )
        assert "glycan proximity" in flags.compute_quality_flags(
            "helix", 0.5, 10.0, 0.8, False, residues_str="ASN10,ALA11,SER12"
        )
        # Still flags when position +1 is buried / absent from patch
        assert "glycan proximity" in flags.compute_quality_flags(
            "helix", 0.5, 10.0, 0.8, False, residues_str="ASN10,THR12"
        )

        # Dynamic TOOLS_ORIGIN with trailing slash stripped
        monkeypatch.setenv("TOOLS_ORIGIN", "https://staging.ranomics.com///")
        assert (
            handoff.handoff_redirect_url("bindcraft", "h-1")
            == "https://staging.ranomics.com/tools/bindcraft?handoff=h-1"
        )
        assert (
            handoff.campaign_redirect_url("h-1")
            == "https://staging.ranomics.com/binder-campaign?handoff=h-1"
        )

        # _find_input_file finds input.mmcif
        mmcif = tmp_path / "input.mmcif"
        mmcif.write_text("data_test\n")
        assert routes._find_input_file(tmp_path) == mmcif

    def test_scout_handoff_caps_and_deduplicates_hotspots(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        from app import create_app
        from scout import handoff, routes

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()

        job_dir = tmp_path / "job"
        job_dir.mkdir()
        (job_dir / "input.mmcif").write_text("data_test\n")

        with client.session_transaction() as sess:
            sess["user_email"] = "u@example.com"
            sess["user_id"] = "u-1"

        captured = {}

        def _fake_create_handoff(**kwargs):
            captured.update(kwargs)
            return "ho-123"

        monkeypatch.setattr(routes, "_resolve_job_dir", lambda _jid: job_dir)
        monkeypatch.setattr(handoff, "create_handoff", _fake_create_handoff)
        monkeypatch.setattr("shared.events.log_event", lambda **_k: None)

        # > 500 hotspots rejected with too_many_hotspots
        too_many = ",".join(str(i) for i in range(1, 505))
        resp = client.post(
            "/scout/handoff/tool",
            data={
                "tool": "bindcraft",
                "scout_job_id": "job-1",
                "target_chain": "A",
                "hotspot_residues": too_many,
            },
        )
        assert resp.status_code == 302
        assert "handoff_error=too_many_hotspots" in resp.headers["Location"]

        # Duplicate hotspots are deduplicated preserving order
        resp2 = client.post(
            "/scout/handoff/tool",
            data={
                "tool": "bindcraft",
                "scout_job_id": "job-1",
                "target_chain": "A",
                "hotspot_residues": "10, 20, 10, 30, 20",
            },
        )
        assert resp2.status_code == 302
        assert captured["hotspot_residues"] == [10, 20, 30]

    def test_rls_inventory_covers_all_tables_and_views(self):
        from postgrest.exceptions import APIError
        from tests import test_rls

        # Parse every migration in chronological order to compute the live public schema.
        stmt_re = re.compile(
            r"(?i)\b(?P<op>create|drop)\s+"
            r"(?:(?:or\s+replace\s+)?(?:materialized\s+)?(?P<view>view)|(?P<table>table))\s+"
            r"(?:if\s+(?:not\s+)?exists\s+)?"
            r"(?:public\.)?\"?(?P<name>[a-z_][a-z0-9_]*)\"?"
        )
        schema_tables: set[str] = set()
        schema_views: set[str] = set()
        migrations = sorted((REPO_ROOT / "supabase" / "migrations").glob("*.sql"))
        assert migrations, "supabase/migrations/*.sql must exist"
        for mig in migrations:
            sql = re.sub(r"--[^\n]*", "", mig.read_text(encoding="utf-8"))
            sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.S)
            for match in stmt_re.finditer(sql):
                op = match.group("op").lower()
                name = match.group("name").lower()
                target = schema_views if match.group("view") else schema_tables
                if op == "create":
                    target.add(name)
                else:
                    target.discard(name)

        user_tables = set(test_rls.USER_SCOPED_TABLES)
        deny_tables = set(test_rls.DENY_ALL_TABLES)
        views = set(test_rls.USER_SCOPED_VIEWS)
        assert user_tables.isdisjoint(deny_tables)
        assert (user_tables | deny_tables) == schema_tables
        assert views == schema_views

        # Exercise all 4 branches of _assert_anon_blocked offline with mock anon_clients.
        def _client_returning(data):
            q = MagicMock()
            q.select.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=data)
            return SimpleNamespace(table=lambda _rel: q)

        def _client_raising(exc):
            q = MagicMock()
            q.select.return_value.limit.return_value.execute.side_effect = exc
            return SimpleNamespace(table=lambda _rel: q)

        # 1. Empty rows -> pass
        test_rls._assert_anon_blocked(_client_returning([]), "tool_jobs", kind="table")
        # 2. Postgres 42501 insufficient_privilege -> pass
        test_rls._assert_anon_blocked(
            _client_raising(APIError({"code": "42501", "message": "permission denied"})),
            "email_events",
            kind="deny-all table",
        )
        # 3. Non-empty rows -> fail
        with pytest.raises(AssertionError, match="anon read 1 row"):
            test_rls._assert_anon_blocked(_client_returning([{"id": "1"}]), "tool_jobs", kind="table")
        # 4. Non-42501 APIError (e.g. missing relation / schema cache error) -> fail
        with pytest.raises(AssertionError, match="PGRST205"):
            test_rls._assert_anon_blocked(
                _client_raising(APIError({"code": "PGRST205", "message": "not found"})),
                "nonexistent_table",
                kind="table",
            )
