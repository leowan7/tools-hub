"""Regression tests for PR 2B: billing, wallet, Gunicorn scheduler, storage, and cron reliability."""

from __future__ import annotations

import builtins
import errno
import importlib.util
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module_from_path(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ===========================================================================
# Pillar 1: Stripe HTTP timeouts, webhook validation, Checkout customer reuse
# ===========================================================================


class TestStripeHttpAndWebhookHardening:
    def test_configure_stripe_http_bounds_timeout_and_preserves_pool(self, caplog, monkeypatch):
        import stripe as real_stripe
        from billing.checkout import _configure_stripe_http

        created: list[int] = []

        class _FakeRequestsClient:
            def __init__(self, timeout: int = 80):
                self._timeout = timeout
                created.append(timeout)

        # 1. Modern stripe>=12..15+ top-level stripe.RequestsClient shape (no http_client/_http_client).
        v15_stripe = SimpleNamespace(
            max_network_retries=2,
            RequestsClient=_FakeRequestsClient,
            default_http_client=None,
        )
        _configure_stripe_http(v15_stripe)
        assert v15_stripe.max_network_retries == 1
        first_v15 = v15_stripe.default_http_client
        assert isinstance(first_v15, _FakeRequestsClient) and first_v15._timeout == 15
        # Second call reuses existing 15s client (connection pool preserved).
        _configure_stripe_http(v15_stripe)
        assert v15_stripe.default_http_client is first_v15
        assert created == [15]

        # 2. Legacy stripe.http_client.RequestsClient shape + replacement on wrong timeout.
        legacy_stripe = SimpleNamespace(
            max_network_retries=2,
            http_client=SimpleNamespace(RequestsClient=_FakeRequestsClient),
            default_http_client=_FakeRequestsClient(timeout=80),
        )
        _configure_stripe_http(legacy_stripe)
        assert legacy_stripe.default_http_client._timeout == 15
        assert created == [15, 80, 15]

        # 3. Missing RequestsClient logs a warning rather than silently no-oping.
        bare_stripe = SimpleNamespace(max_network_retries=2, default_http_client=None)
        with caplog.at_level("WARNING", logger="billing.checkout"):
            _configure_stripe_http(bare_stripe)
        assert bare_stripe.default_http_client is None
        assert "Could not locate stripe RequestsClient" in caplog.text

        # 4. Integration with the real installed stripe module (restored cleanly via monkeypatch).
        monkeypatch.setattr(real_stripe, "max_network_retries", real_stripe.max_network_retries)
        monkeypatch.setattr(real_stripe, "default_http_client", real_stripe.default_http_client)
        real_stripe.default_http_client = None
        _configure_stripe_http(real_stripe)
        assert real_stripe.max_network_retries == 1
        assert real_stripe.default_http_client is not None
        assert getattr(real_stripe.default_http_client, "_timeout", None) == 15

    def test_webhook_direct_stripe_calls_route_through_configured_stripe(self, monkeypatch):
        import stripe as real_stripe
        from webhooks import stripe as stripe_webhook

        monkeypatch.setattr(real_stripe, "api_key", real_stripe.api_key)
        monkeypatch.setattr(real_stripe, "max_network_retries", real_stripe.max_network_retries)
        monkeypatch.setattr(real_stripe, "default_http_client", real_stripe.default_http_client)
        monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_bounded")

        mod = stripe_webhook._configured_stripe()
        assert mod is real_stripe
        assert mod.api_key == "sk_test_bounded"
        assert mod.max_network_retries == 1
        assert getattr(mod.default_http_client, "_timeout", None) == 15

        # Verify all 3 direct Stripe webhook call sites invoke _configured_stripe().
        fake_stripe = SimpleNamespace(
            PaymentIntent=SimpleNamespace(
                retrieve=MagicMock(return_value={"id": "pi_1", "payment_method": "pm_1", "metadata": {}})
            ),
            checkout=SimpleNamespace(
                Session=SimpleNamespace(
                    list=MagicMock(return_value={"data": [{"metadata": {"user_id": "u-disp"}}]})
                )
            ),
            Charge=SimpleNamespace(
                retrieve=MagicMock(return_value={"id": "ch_1", "payment_intent": "pi_1", "metadata": {}})
            ),
        )
        with patch.object(
            stripe_webhook, "_configured_stripe", return_value=fake_stripe
        ) as cfg_fn, patch.object(
            stripe_webhook, "get_service_client", return_value=MagicMock()
        ), patch.object(
            stripe_webhook, "freeze_wallet_on_dispute", return_value=True
        ):
            stripe_webhook._persist_payment_method_from_session(
                {"metadata": {"save_pm": "true"}, "customer": "cus_1"},
                "pi_1",
                "u-1",
            )
            assert cfg_fn.call_count == 1

            uid = stripe_webhook._user_id_from_charge({"id": "ch_1", "payment_intent": "pi_1", "metadata": {}})
            assert uid == "u-disp"
            assert cfg_fn.call_count == 2

            res = stripe_webhook._apply_charge_dispute_created(
                {"id": "evt_d1", "data": {"object": {"id": "dp_1", "charge": "ch_1"}}}
            )
            assert res["status"] == "ok" and res["user_id"] == "u-disp"
            # Called once for Charge.retrieve and once inside _user_id_from_charge.
            assert cfg_fn.call_count == 4

    @pytest.mark.parametrize("payment_status", [None, "no_payment_required", "unpaid"])
    def test_checkout_webhook_rejects_non_paid_status(self, payment_status):
        from webhooks import stripe as stripe_webhook

        evt = {
            "id": f"evt_status_{payment_status}",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_1",
                    "payment_status": payment_status,
                    "amount_subtotal": 5000,
                    "amount_total": 5000,
                    "metadata": {
                        "user_id": "00000000-0000-0000-0000-000000000aaa",
                        "kind": "topup",
                        "amount_usd": "50.00",
                    },
                }
            },
        }
        with patch.object(stripe_webhook, "top_up_wallet") as top_up:
            result = stripe_webhook._apply_checkout_session_completed(evt)
        assert result["status"] == "skipped"
        assert result["reason"] == f"payment_status_{payment_status}"
        top_up.assert_not_called()

    @pytest.mark.parametrize("bad_meta", ["NaN", "Infinity", "-Infinity", "not-a-number", None])
    def test_checkout_webhook_prefers_amount_subtotal_over_taxed_total(self, bad_meta):
        from webhooks import stripe as stripe_webhook

        evt = {
            "id": "evt_subtotal_pref",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_sub",
                    "payment_status": "paid",
                    "amount_subtotal": 2500,
                    "amount_total": 2825,  # includes $3.25 Stripe Tax
                    "payment_intent": "pi_sub_1",
                    "metadata": {
                        "user_id": "00000000-0000-0000-0000-000000000aaa",
                        "kind": "topup",
                        **({"amount_usd": bad_meta} if bad_meta is not None else {}),
                    },
                }
            },
        }
        with patch.object(
            stripe_webhook, "top_up_wallet", return_value={"balance_usd": 25.0}
        ) as top_up, patch.object(
            stripe_webhook, "_persist_payment_method_from_session"
        ), patch.object(
            stripe_webhook, "_send_email_safe"
        ), patch(
            "shared.events.emit"
        ):
            result = stripe_webhook._apply_checkout_session_completed(evt)
        assert result["status"] == "ok"
        assert top_up.call_args.kwargs["amount_usd"] == Decimal("25.00")

    def test_checkout_webhook_zero_subtotal_does_not_fall_back_to_total(self):
        from webhooks import stripe as stripe_webhook

        evt = {
            "id": "evt_zero_sub",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_zero",
                    "payment_status": "paid",
                    "amount_subtotal": 0,
                    "amount_total": 500,
                    "metadata": {
                        "user_id": "00000000-0000-0000-0000-000000000aaa",
                        "kind": "topup",
                    },
                }
            },
        }
        with patch.object(stripe_webhook, "top_up_wallet") as top_up:
            result = stripe_webhook._apply_checkout_session_completed(evt)
        assert result == {"status": "skipped", "reason": "non_positive_amount"}
        top_up.assert_not_called()

    def test_checkout_webhook_falls_back_to_amount_total_when_subtotal_missing(self):
        from webhooks import stripe as stripe_webhook

        evt = {
            "id": "evt_total_fallback",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_tot",
                    "payment_status": "paid",
                    "amount_subtotal": None,
                    "amount_total": 2000,
                    "payment_intent": "pi_tot_1",
                    "metadata": {
                        "user_id": "00000000-0000-0000-0000-000000000aaa",
                        "kind": "topup",
                    },
                }
            },
        }
        with patch.object(
            stripe_webhook, "top_up_wallet", return_value={"balance_usd": 20.0}
        ) as top_up, patch.object(
            stripe_webhook, "_persist_payment_method_from_session"
        ), patch.object(
            stripe_webhook, "_send_email_safe"
        ), patch(
            "shared.events.emit"
        ):
            result = stripe_webhook._apply_checkout_session_completed(evt)
        assert result["status"] == "ok"
        assert top_up.call_args.kwargs["amount_usd"] == Decimal("20.00")

    def test_amount_from_minor_handles_overflow_and_huge_values(self):
        from webhooks.stripe import _amount_from_minor

        assert _amount_from_minor(float("inf")) == Decimal("0")
        assert _amount_from_minor(float("nan")) == Decimal("0")
        assert _amount_from_minor("9" * 40) == Decimal("0")


class TestCheckoutCustomerReuse:
    @staticmethod
    def _fake_stripe(side_effect=None):
        calls: list[dict] = []

        class _Session:
            @staticmethod
            def create(**kwargs):
                calls.append(dict(kwargs))
                if side_effect is not None:
                    res = side_effect(len(calls), kwargs)
                    if isinstance(res, Exception):
                        raise res
                    return res
                return {"id": f"cs_test_{len(calls)}", "url": "https://checkout.stripe.com/pay/cs"}

        fake = SimpleNamespace(
            api_key="sk_test_fake",
            checkout=SimpleNamespace(Session=_Session),
        )
        return fake, calls

    def test_existing_customer_sets_customer_update_and_omits_email_and_creation(
        self, monkeypatch
    ):
        import billing.checkout as checkout

        fake, calls = self._fake_stripe()
        monkeypatch.setattr(checkout, "_stripe_client", lambda: fake)
        sess, err = checkout.create_topup_session(
            "u-1",
            "u@example.com",
            Decimal("25"),
            save_payment_method=True,
            stripe_customer_id="  cus_existing_123  ",
            product_id="prod_1",
            base_url="https://tools.example.com",
        )
        assert err is None and sess is not None
        assert len(calls) == 1
        sent = calls[0]
        assert sent["customer"] == "cus_existing_123"
        assert sent["customer_update"] == {"address": "auto"}
        assert "customer_email" not in sent
        assert "customer_creation" not in sent
        assert sent["payment_intent_data"]["setup_future_usage"] == "off_session"

    @pytest.mark.parametrize("mode", ["message", "code_param", "nested_error"])
    def test_stale_customer_retries_once_without_customer_or_customer_update(
        self, monkeypatch, mode
    ):
        import billing.checkout as checkout

        class InvalidRequestError(Exception):
            pass

        def _make_exc():
            if mode == "message":
                return InvalidRequestError("No such customer: 'cus_stale_99'")
            if mode == "code_param":
                e = InvalidRequestError("missing")
                e.code = "resource_missing"
                e.param = "customer"
                return e
            e = InvalidRequestError("missing nested")
            e.error = SimpleNamespace(code="resource_missing", param="customer")
            return e

        def _effect(attempt, _kwargs):
            if attempt == 1:
                return _make_exc()
            return {"id": "cs_retry_ok", "url": "https://checkout.stripe.com/retry"}

        fake, calls = self._fake_stripe(_effect)
        monkeypatch.setattr(checkout, "_stripe_client", lambda: fake)

        sess, err = checkout.create_topup_session(
            "u-1",
            "u@example.com",
            Decimal("30"),
            save_payment_method=True,
            stripe_customer_id="cus_stale_99",
            product_id="prod_1",
            base_url="https://tools.example.com",
        )
        assert err is None and sess is not None and sess["id"] == "cs_retry_ok"
        assert len(calls) == 2
        assert calls[0]["customer"] == "cus_stale_99"
        assert calls[0]["customer_update"] == {"address": "auto"}
        assert "customer_email" not in calls[0]
        assert "customer_creation" not in calls[0]

        assert "customer" not in calls[1]
        assert "customer_update" not in calls[1]
        assert calls[1]["customer_email"] == "u@example.com"
        assert calls[1]["customer_creation"] == "always"

    def test_stale_customer_retry_without_save_pm_omits_customer_creation(self, monkeypatch):
        import billing.checkout as checkout

        class InvalidRequestError(Exception):
            pass

        def _effect(attempt, _kwargs):
            if attempt == 1:
                return InvalidRequestError("No such customer: 'cus_stale_nosave'")
            return {"id": "cs_retry_nosave", "url": "https://checkout.stripe.com/nosave"}

        fake, calls = self._fake_stripe(_effect)
        monkeypatch.setattr(checkout, "_stripe_client", lambda: fake)
        sess, err = checkout.create_topup_session(
            "u-1",
            "u@example.com",
            Decimal("20"),
            save_payment_method=False,
            stripe_customer_id="cus_stale_nosave",
            product_id="prod_1",
            base_url="https://tools.example.com",
        )
        assert err is None and sess is not None and sess["id"] == "cs_retry_nosave"
        assert len(calls) == 2
        assert "customer" not in calls[1]
        assert "customer_update" not in calls[1]
        assert "customer_creation" not in calls[1]
        assert calls[1]["customer_email"] == "u@example.com"

    def test_stale_customer_retry_failure_returns_error_tuple(self, monkeypatch):
        import billing.checkout as checkout

        class InvalidRequestError(Exception):
            pass

        def _effect(attempt, _kwargs):
            if attempt == 1:
                return InvalidRequestError("No such customer: 'cus_stale'")
            return RuntimeError("network down on retry")

        fake, calls = self._fake_stripe(_effect)
        monkeypatch.setattr(checkout, "_stripe_client", lambda: fake)
        sess, err = checkout.create_topup_session(
            "u-1",
            "u@example.com",
            Decimal("20"),
            stripe_customer_id="cus_stale",
            product_id="prod_1",
            base_url="https://tools.example.com",
        )
        assert sess is None
        assert err == "Could not create the Checkout Session. Try again."
        assert len(calls) == 2

    def test_unrelated_invalid_request_does_not_retry(self, monkeypatch):
        import billing.checkout as checkout

        class InvalidRequestError(Exception):
            pass

        fake, calls = self._fake_stripe(
            lambda _attempt, _kw: InvalidRequestError("Invalid amount")
        )
        monkeypatch.setattr(checkout, "_stripe_client", lambda: fake)
        sess, err = checkout.create_topup_session(
            "u-1",
            "u@example.com",
            Decimal("20"),
            stripe_customer_id="cus_ok",
            product_id="prod_1",
            base_url="https://tools.example.com",
        )
        assert sess is None and err is not None
        assert len(calls) == 1

    def test_wallet_checkout_route_forwards_stripe_customer_id(self, monkeypatch):
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        from app import create_app

        flask_app = create_app()
        flask_app.config["TESTING"] = True
        client = flask_app.test_client()
        ctx = SimpleNamespace(user_id="u-1", tier="free", balance=0, email="u@example.com")
        wallet = {"balance_usd": 0.0, "wallet_frozen": False, "stripe_customer_id": "cus_saved_7"}
        with patch("blueprints.wallet.load_user_context", return_value=ctx), patch(
            "blueprints.wallet.get_or_create_wallet", return_value=wallet
        ), patch(
            "billing.checkout.create_topup_session",
            return_value=({"id": "cs_1", "url": "https://checkout.stripe.com/pay/cs_1"}, None),
        ) as create_sess:
            with client.session_transaction() as sess:
                sess["user_id"] = "u-1"
                sess["user_email"] = "u@example.com"
            resp = client.post("/account/wallet/checkout", data={"amount_usd": "25"})
        assert resp.status_code == 302
        assert create_sess.call_args.kwargs["stripe_customer_id"] == "cus_saved_7"


# ===========================================================================
# Pillar 2: Wallet settlement replay gating & funnel fail-closed guards
# ===========================================================================


class TestWalletSettlementAndFunnel:
    @pytest.mark.parametrize("rpc_data,expect_hooks", [
        (12345, True),
        ([12345], True),
        (True, True),
        (None, False),
        ([], False),
        ([None], False),
        (False, False),
    ])
    def test_settle_hold_gates_post_settle_hooks_on_rpc_result(self, rpc_data, expect_hooks):
        import shared.wallet as wallet_mod

        fake_client = MagicMock()
        (
            fake_client.table.return_value.select.return_value.eq.return_value
            .maybe_single.return_value.execute.return_value.data
        ) = {"id": "hold-1", "user_id": "u-1", "tool_slug": "mpnn"}
        fake_client.rpc.return_value.execute.return_value.data = rpc_data

        with patch.object(wallet_mod, "get_service_client", return_value=fake_client), patch.object(
            wallet_mod, "_wallet", return_value={"balance_usd": 10.0}
        ), patch.object(wallet_mod, "_post_settle_hooks") as hooks:
            result = wallet_mod.settle_hold("hold-1", 60.0, "t4")

        assert result == {"balance_usd": 10.0}
        assert hooks.called is expect_hooks

    @pytest.mark.parametrize("settled_before,expect_hooks", [(False, True), (True, False)])
    def test_settle_live_run_gates_post_settle_hooks_on_settled_before(
        self, settled_before, expect_hooks
    ):
        import shared.wallet as wallet_mod

        fake_client = MagicMock()
        (
            fake_client.table.return_value.select.return_value.eq.return_value
            .maybe_single.return_value.execute.return_value.data
        ) = {"user_id": "u-1", "tool_slug": "rfdiffusion"}
        rpc_payload = {
            "settled_before": settled_before,
            "final": "5.00",
            "taken": "3.00",
            "charged": "2.00",
            "released": "0.00",
            "absorbed": "0.00",
            "balance_after": "8.00",
        }
        with patch.object(wallet_mod, "get_service_client", return_value=fake_client), patch.object(
            wallet_mod, "_rpc_data", return_value=rpc_payload
        ), patch.object(wallet_mod, "_post_settle_hooks") as hooks:
            out = wallet_mod.settle_live_run("hold-live-1", 60.0, "a100-40gb")

        assert out is not None and out["settled_before"] is settled_before
        assert hooks.called is expect_hooks

    def test_wallet_funnel_db_lookup_failure_fails_closed(self):
        import shared.wallet_funnel as funnel

        assert funnel._is_step_up(funnel._LOOKUP_FAILED, "active_project") is False

        # Missing client -> fail closed
        with patch.object(funnel, "get_service_client", return_value=None):
            assert funnel._last_funnel_tier("u-1") is funnel._LOOKUP_FAILED

        # Query exception -> fail closed and never emit
        bad_client = MagicMock()
        bad_client.table.side_effect = RuntimeError("db down")
        handler = MagicMock()
        with patch.object(funnel, "get_service_client", return_value=bad_client), patch.object(
            funnel, "_wallet_30d_spend_usd", return_value=Decimal("2000")
        ), patch.object(
            funnel, "_resolve_handler", return_value=handler
        ), patch.object(
            funnel, "_record_funnel_alert"
        ) as record:
            assert funnel._maybe_trigger_funnel_alerts("u-1") is None
        handler.assert_not_called()
        record.assert_not_called()

    def test_wallet_funnel_records_before_emitting_and_skips_send_on_write_error(self):
        import shared.wallet_funnel as funnel

        order: list[str] = []

        def _fake_record(user_id, tier, spent):
            order.append("record")
            return True

        def _fake_handler(**_kw):
            order.append("emit")

        with patch.object(funnel, "_wallet_30d_spend_usd", return_value=Decimal("1500")), patch.object(
            funnel, "_last_funnel_tier", return_value=None
        ), patch.object(
            funnel, "_resolve_handler", return_value=_fake_handler
        ), patch.object(
            funnel, "_record_funnel_alert", side_effect=_fake_record
        ):
            assert funnel._maybe_trigger_funnel_alerts("u-1") == "active_project"
        assert order == ["record", "emit"]

        # When recording fails, handler is suppressed.
        handler_fail = MagicMock()
        with patch.object(funnel, "_wallet_30d_spend_usd", return_value=Decimal("1500")), patch.object(
            funnel, "_last_funnel_tier", return_value=None
        ), patch.object(
            funnel, "_resolve_handler", return_value=handler_fail
        ), patch.object(
            funnel, "_record_funnel_alert", return_value=False
        ):
            assert funnel._maybe_trigger_funnel_alerts("u-1") is None
        handler_fail.assert_not_called()

        # Missing handler still does not insert a funnel_alerts row.
        with patch.object(funnel, "_wallet_30d_spend_usd", return_value=Decimal("1500")), patch.object(
            funnel, "_last_funnel_tier", return_value=None
        ), patch.object(
            funnel, "_resolve_handler", return_value=None
        ), patch.object(
            funnel, "_record_funnel_alert"
        ) as rec_missing:
            assert funnel._maybe_trigger_funnel_alerts("u-1") is None
        rec_missing.assert_not_called()


# ===========================================================================
# Pillar 3: Fork-safe Gunicorn single-leader APScheduler
# ===========================================================================


class TestForkSafeWebhookScheduler:
    def test_create_app_does_not_start_webhook_scheduler(self, monkeypatch):
        import shared.webhooks as wh

        monkeypatch.setenv("ENABLE_PLATFORM_API", "1")
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "1")
        wh.stop_webhook_sweep_scheduler()

        from app import create_app

        with patch.object(wh, "start_webhook_sweep_scheduler") as start_fn:
            create_app()
        start_fn.assert_not_called()
        assert wh._webhook_scheduler is None

    def test_start_and_stop_webhook_sweep_scheduler(self, monkeypatch):
        import shared.webhooks as wh

        wh.stop_webhook_sweep_scheduler()

        monkeypatch.delenv("ENABLE_PLATFORM_API", raising=False)
        monkeypatch.delenv("WEBHOOK_SWEEP_ENABLED", raising=False)
        assert wh.webhook_sweep_enabled() is False
        assert wh.start_webhook_sweep_scheduler() is False

        monkeypatch.setenv("ENABLE_PLATFORM_API", "1")
        assert wh.webhook_sweep_enabled() is True  # defaults to enabled when API is on

        monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
        assert wh.webhook_sweep_enabled() is False

        monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "1")
        monkeypatch.setenv("WEBHOOK_SWEEP_INTERVAL_SECONDS", "not-a-number")
        assert wh._resolve_sweep_interval_seconds() == 60
        monkeypatch.setenv("WEBHOOK_SWEEP_INTERVAL_SECONDS", "2")
        assert wh._resolve_sweep_interval_seconds() == 10

        fake_sched = MagicMock()
        fake_sched.running = True
        try:
            with patch("apscheduler.schedulers.background.BackgroundScheduler", return_value=fake_sched):
                assert wh.start_webhook_sweep_scheduler() is True
                assert wh.start_webhook_sweep_scheduler() is True  # idempotent
                fake_sched.start.assert_called_once()
                wh.stop_webhook_sweep_scheduler()
                fake_sched.shutdown.assert_called_once_with(wait=False)
            assert wh._webhook_scheduler is None
        finally:
            wh.stop_webhook_sweep_scheduler()

    def test_gunicorn_post_fork_single_leader_sighup_and_windows_guards(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "prom"))
        gconf = _load_module_from_path("gunicorn_conf_test", REPO_ROOT / "gunicorn.conf.py")
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

        server = SimpleNamespace(pid=42424)
        worker = SimpleNamespace(pid=42425)

        # 1. Disabled -> creates no lockfile.
        monkeypatch.delenv("ENABLE_PLATFORM_API", raising=False)
        gconf.post_fork(server, worker)
        assert list(tmp_path.glob("ranomics-webhook-sweep-*.lock")) == []
        assert gconf._SWEEP_LOCK_FILE is None

        # 2. Missing LOCK_EX (Windows _metrics_boot_probe shim) -> graceful no-op.
        monkeypatch.setenv("ENABLE_PLATFORM_API", "1")
        monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "1")
        partial_fcntl = SimpleNamespace(flock=lambda *_a: None)
        with patch.dict(sys.modules, {"fcntl": partial_fcntl}), patch(
            "shared.webhooks.start_webhook_sweep_scheduler"
        ) as start_fn:
            gconf.post_fork(server, worker)
        start_fn.assert_not_called()
        assert gconf._SWEEP_LOCK_FILE is None

        # 3. Real-like per-path flock simulation: track open fd -> lock path,
        # and release the path lock when the file handle is closed.
        real_open = builtins.open
        held_paths: set[str] = set()
        fd_to_path: dict[int, str] = {}

        class _TrackedFile:
            def __init__(self, inner, path_str: str):
                self._inner = inner
                self._path_str = path_str
                fd_to_path[inner.fileno()] = path_str

            def fileno(self) -> int:
                return self._inner.fileno()

            def close(self) -> None:
                fd = self._inner.fileno()
                fd_to_path.pop(fd, None)
                held_paths.discard(self._path_str)
                self._inner.close()

        def _tracked_open(file, *args, **kwargs):
            fh = real_open(file, *args, **kwargs)
            if str(file).endswith(".lock"):
                return _TrackedFile(fh, str(file))
            return fh

        def _fake_flock(fd, _flags):
            p = fd_to_path[fd]
            if p in held_paths:
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
            held_paths.add(p)

        fake_fcntl = SimpleNamespace(flock=_fake_flock, LOCK_EX=2, LOCK_NB=4)

        gconf_reload = None
        try:
            with patch.object(builtins, "open", _tracked_open):
                # 3a. Failed scheduler start closes fd and releases the path lock.
                with patch.dict(sys.modules, {"fcntl": fake_fcntl}), patch(
                    "shared.webhooks.start_webhook_sweep_scheduler", return_value=False
                ):
                    gconf.post_fork(server, worker)
                assert gconf._SWEEP_LOCK_FILE is None
                assert held_paths == set()

                # 3b. Winning worker keeps fd open and starts scheduler.
                with patch.dict(sys.modules, {"fcntl": fake_fcntl}), patch(
                    "shared.webhooks.start_webhook_sweep_scheduler", return_value=True
                ) as start_win:
                    gconf.post_fork(server, worker)
                assert start_win.call_count == 1
                assert gconf._SWEEP_LOCK_FILE is not None
                leader_lock = gconf._sweep_lock_path(server)
                assert leader_lock.exists()

                # 3c. Second worker in same generation loses flock and does NOT start scheduler.
                gconf2 = _load_module_from_path("gunicorn_conf_peer", REPO_ROOT / "gunicorn.conf.py")
                gconf2._SWEEP_LOCK_GEN = gconf._SWEEP_LOCK_GEN
                with patch.dict(sys.modules, {"fcntl": fake_fcntl}), patch(
                    "shared.webhooks.start_webhook_sweep_scheduler", return_value=True
                ) as start_lose:
                    gconf2.post_fork(server, SimpleNamespace(pid=42426))
                start_lose.assert_not_called()
                assert gconf2._SWEEP_LOCK_FILE is None

                # 3d. SIGHUP reload mints a fresh _SWEEP_LOCK_GEN so new generation elects a leader.
                gconf_reload = _load_module_from_path("gunicorn_conf_reload", REPO_ROOT / "gunicorn.conf.py")
                assert gconf_reload._SWEEP_LOCK_GEN != gconf._SWEEP_LOCK_GEN
                with patch.dict(sys.modules, {"fcntl": fake_fcntl}), patch(
                    "shared.webhooks.start_webhook_sweep_scheduler", return_value=True
                ) as start_reload:
                    gconf_reload.post_fork(server, SimpleNamespace(pid=42427))
                assert start_reload.call_count == 1
                assert gconf_reload._SWEEP_LOCK_FILE is not None

                # 3e. Non-leader / master ESRCH worker_exit is a safe no-op.
                with patch("shared.webhooks.stop_webhook_sweep_scheduler") as stop_noop:
                    gconf2.worker_exit(server, worker)
                stop_noop.assert_not_called()

                # 3f. Leader worker_exit stops scheduler and closes fd without unlinking lockfile.
                with patch("shared.webhooks.stop_webhook_sweep_scheduler") as stop_win:
                    gconf.worker_exit(server, worker)
                    gconf_reload.worker_exit(server, worker)
                assert stop_win.call_count == 2
                assert gconf._SWEEP_LOCK_FILE is None
                assert leader_lock.exists()
        finally:
            gconf._close_sweep_lock_file()
            if gconf_reload is not None:
                gconf_reload._close_sweep_lock_file()

        # 3g. on_exit cleans up all generation lockfiles for server.pid only.
        other_master_lock = tmp_path / "ranomics-webhook-sweep-99999-abc123.lock"
        other_master_lock.write_text("", encoding="utf-8")
        gconf.on_exit(server)
        assert list(tmp_path.glob(f"ranomics-webhook-sweep-{server.pid}-*.lock")) == []
        assert other_master_lock.exists()

        # 4. Unexpected OSError opening lockfile never propagates out of post_fork.
        with patch.dict(sys.modules, {"fcntl": fake_fcntl}), patch.object(
            builtins, "open", side_effect=OSError(errno.ENOSPC, "No space left")
        ):
            gconf.post_fork(server, worker)
        assert gconf._SWEEP_LOCK_FILE is None


# ===========================================================================
# Pillar 4: Storage, Cron pagination & errors, Prune volumes, CLI exit codes
# ===========================================================================


class TestStorageAndCronHardening:
    def test_delete_objects_records_errors_and_continues_batches(self):
        from shared import storage

        errors: list[str] = []
        with patch("shared.credits.get_service_client", return_value=None):
            assert storage.delete_objects("tool-outputs", ["a/1"], errors=errors) == 0
        assert errors == ["tool-outputs:delete:no service client"]

        removed_batches: list[list[str]] = []

        class _FlakyBucket:
            def remove(self, batch):
                if batch[0] == "p0":
                    raise RuntimeError("transient 503")
                removed_batches.append(list(batch))

        fake_client = SimpleNamespace(
            storage=SimpleNamespace(from_=lambda _b: _FlakyBucket())
        )
        batch_errors: list[str] = []
        paths = [f"p{i}" for i in range(storage._DELETE_BATCH + 2)]
        deleted = storage.delete_objects(
            "tool-outputs", paths, client=fake_client, errors=batch_errors
        )
        assert deleted == 2
        assert len(removed_batches) == 1
        assert len(batch_errors) == 1
        assert "transient 503" in batch_errors[0]

    def test_purge_old_and_user_propagate_storage_delete_batch_errors(self):
        from cron import purge_old_storage as mod
        from shared.storage import OUTPUT_BUCKET
        from tests.test_data_retention import U1, _FakeClient, _iso

        client = _FakeClient({OUTPUT_BUCKET: {f"{U1}/j1/a.pdb": _iso(90)}})
        orig_from = client.storage.from_

        def _failing_from(bucket_name):
            b = orig_from(bucket_name)

            def _boom(_paths):
                raise RuntimeError("storage 500")

            b.remove = _boom
            return b

        client.storage.from_ = _failing_from

        old_summary = mod.purge_old_storage(
            dry_run=False, buckets=(OUTPUT_BUCKET,), client=client
        )
        assert old_summary["total_deleted"] == 0
        assert any("storage 500" in e for e in old_summary["errors"])

        user_summary = mod.purge_user_objects(U1, dry_run=False, client=client)
        assert user_summary["buckets"][OUTPUT_BUCKET]["deleted"] == 0
        assert any("storage 500" in e for e in user_summary["errors"])

    def test_purge_user_paginates_lab_campaigns_and_surfaces_overrun(self, monkeypatch):
        from cron import purge_old_storage as mod
        from tests.test_data_retention import U1, _FakeClient

        campaigns = [{"id": f"camp-{i:04d}", "user_id": U1} for i in range(1200)]
        client = _FakeClient({}, campaigns=campaigns)
        ids = mod._campaign_ids_for_user(U1, client)
        assert len(ids) == 1200
        assert ids[0] == "camp-0000" and ids[-1] == "camp-1199"

        # Page budget overrun raises and is surfaced in purge_user_objects summary["errors"].
        monkeypatch.setattr(mod, "_MAX_CAMPAIGN_PAGES", 1)
        monkeypatch.setattr(mod, "_CAMPAIGN_PAGE_SIZE", 10)
        summary = mod.purge_user_objects(U1, dry_run=True, client=client)
        assert any("campaign-lookup" in e and "exceeded 1 pages" in e for e in summary["errors"])

    def test_abandoned_cart_chunks_paginates_and_fails_closed(self, monkeypatch):
        from cron import abandoned_cart as ac

        now = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=2)).isoformat()
        seen_in_sizes: list[tuple[str, int]] = []
        in_flight_ranges: list[tuple[int, int]] = []
        rows_since_orders: list[list[str]] = []

        # Build 125 users: first 9 appear on page 0 of in-flight jobs (500 rows),
        # and u-009 appears EXCLUSIVELY on page 1 (rows 500..504) so dropping
        # page 1 would fail the candidate count assertion directly. u-124 has a
        # topup in chunk 2 to prove chunked topups filtering works past chunk 0.
        user_ids = [f"u-{i:03d}" for i in range(125)]
        events_data = [
            {
                "id": f"ev-{i:03d}",
                "user_id": uid,
                "event_type": "tool_form_open",
                "path": "/tools/mpnn",
                "props": {"tool": "mpnn"},
                "created_at": old,
            }
            for i, uid in enumerate(user_ids)
        ]
        in_flight_rows = [
            {"id": f"job-{i:04d}", "user_id": user_ids[i % 9], "status": "running"}
            for i in range(500)
        ] + [
            {"id": f"job-{500 + i:04d}", "user_id": "u-009", "status": "running"}
            for i in range(5)
        ]
        recent_topup = (now - timedelta(minutes=30)).isoformat()
        topups_rows = [{"id": "tx-124", "user_id": "u-124", "created_at": recent_topup}]

        class _Q:
            def __init__(self, table):
                self.table = table
                self._in: dict[str, list] = {}
                self._eq: dict[str, object] = {}
                self._range = None
                self._orders: list[str] = []

            def select(self, *_a):
                return self

            def gte(self, *_a):
                return self

            @property
            def not_(self):
                return self

            def is_(self, *_a):
                return self

            def eq(self, col, val):
                self._eq[col] = val
                return self

            def like(self, *_a):
                return self

            def in_(self, col, vals):
                vals = list(vals)
                self._in[col] = vals
                if col == "user_id":
                    seen_in_sizes.append((self.table, len(vals)))
                return self

            def order(self, col, **_k):
                self._orders.append(col)
                return self

            def range(self, start, end):
                self._range = (start, end)
                return self

            def execute(self):
                if self.table == "user_events":
                    rows_since_orders.append(list(self._orders))
                    if self._eq.get("event_type") == "page_view":
                        return SimpleNamespace(data=[])
                    rows = list(events_data)
                elif self.table == "user_wallets":
                    chunk = set(self._in.get("user_id", []))
                    rows = [{"user_id": uid, "balance_usd": 0, "wallet_frozen": False} for uid in chunk]
                elif self.table == "tool_jobs" and "status" in self._in:
                    in_flight_ranges.append(self._range)
                    chunk = set(self._in.get("user_id", []))
                    rows = [r for r in in_flight_rows if r["user_id"] in chunk]
                elif self.table == "wallet_transactions":
                    chunk = set(self._in.get("user_id", []))
                    rows = [r for r in topups_rows if r["user_id"] in chunk]
                else:
                    rows = []
                if self._range is not None:
                    start, end = self._range
                    rows = rows[start:end + 1]
                return SimpleNamespace(data=rows)

        fake_client = SimpleNamespace(
            table=lambda name: _Q(name),
            auth=SimpleNamespace(
                admin=SimpleNamespace(
                    get_user_by_id=lambda uid: SimpleNamespace(
                        email=f"{uid}@example.com", user_metadata={}
                    )
                )
            ),
        )

        with patch("shared.credits.get_service_client", return_value=fake_client), patch.object(
            ac, "_live_tool_label", return_value="ProteinMPNN"
        ):
            cands = ac.find_candidates(now=now)

        # 125 users minus 10 in-flight (including page-1-only u-009) minus u-124 (chunk-2 topup) = 114.
        assert len(cands) == 114
        cand_ids = {c.user_id for c in cands}
        assert "u-009" not in cand_ids and "u-124" not in cand_ids
        # Every .in_("user_id", ...) was chunked <= _ID_CHUNK (100).
        assert seen_in_sizes and all(n <= ac._ID_CHUNK for _, n in seen_in_sizes)
        # First chunk of in-flight jobs paged past 500 (ranges (0, 499) and (500, 999)).
        assert (0, 499) in in_flight_ranges and (500, 999) in in_flight_ranges
        # _rows_since tie-breaks with .order("created_at").order("id").
        assert ["created_at", "id"] in rows_since_orders

        # Short-circuit when all users are skipped (frozen wallets -> zero wallet_transactions queries).
        queried_tables: list[str] = []

        class _FrozenQ(_Q):
            def execute(self):
                queried_tables.append(self.table)
                if self.table == "user_wallets":
                    chunk = set(self._in.get("user_id", []))
                    return SimpleNamespace(
                        data=[{"user_id": uid, "balance_usd": 0, "wallet_frozen": True} for uid in chunk]
                    )
                if self.table == "tool_jobs" and "status" in self._in:
                    return SimpleNamespace(data=[])
                return super().execute()

        frozen_client = SimpleNamespace(table=lambda name: _FrozenQ(name), auth=fake_client.auth)
        with patch("shared.credits.get_service_client", return_value=frozen_client):
            assert ac.find_candidates(now=now) == []
        assert "wallet_transactions" not in queried_tables

        # Fail closed on in_flight page-budget overrun.
        monkeypatch.setattr(ac, "_MAX_IN_FLIGHT_PAGES", 1)
        with patch("shared.credits.get_service_client", return_value=fake_client):
            with pytest.raises(RuntimeError, match="in-flight tool_jobs exceeded 1 pages"):
                ac.find_candidates(now=now)

        # Fail closed on _rows_since page-budget overrun.
        monkeypatch.setattr(ac, "_MAX_IN_FLIGHT_PAGES", 200)
        monkeypatch.setattr(ac, "_ROWS_SINCE_PAGE", 50)
        monkeypatch.setattr(ac, "_MAX_ROWS_SINCE_PAGES", 2)
        with patch("shared.credits.get_service_client", return_value=fake_client):
            with pytest.raises(RuntimeError, match="user_events exceeded 2 pages"):
                ac.find_candidates(now=now)

    def test_tick_campaigns_paginates_and_records_subpass_errors(self, monkeypatch):
        from cron import tick_campaigns as tc
        from tests.test_compute_campaigns_driver import _Client

        client = _Client()
        for i in range(12):
            client.store["compute_campaigns"].append(
                {"id": f"camp-{i:03d}", "user_id": f"u-{i:03d}", "status": "running"}
            )
        monkeypatch.setattr(tc, "_CAMPAIGN_PAGE_SIZE", 5)
        monkeypatch.setattr(tc, "_MAX_CAMPAIGN_PAGES", 10)

        driven: list[str] = []
        with patch("shared.credits.get_service_client", return_value=client), patch(
            "shared.jobs.meter_live_runs", return_value={"errors": []}
        ), patch(
            "cron.abandoned_cart.send_abandoned_cart", return_value={"errors": 0}
        ), patch(
            "cron.tick_campaigns.collect_finished_jobs", return_value=0
        ), patch(
            "shared.compute_campaigns.reconcile_campaign_children",
            side_effect=lambda cid: (_ for _ in ()).throw(RuntimeError("rec-boom"))
            if cid == "camp-000" else 0,
        ), patch(
            "shared.compute_campaigns.drive_campaign",
            side_effect=lambda cid, max_dispatch=None: (driven.append(cid), 0)[1],
        ), patch(
            "shared.compute_campaigns.sweep_paused_campaigns",
            side_effect=RuntimeError("paused-boom"),
        ):
            summary = tc.tick_campaigns()

        assert len(driven) == 12
        assert any("reconcile:camp-000:rec-boom" in e for e in summary["errors"])
        assert any("paused_sweep:paused-boom" in e for e in summary["errors"])

        # Page budget overrun records an error while still driving fetched campaigns.
        monkeypatch.setattr(tc, "_MAX_CAMPAIGN_PAGES", 2)
        driven.clear()
        with patch("shared.credits.get_service_client", return_value=client), patch(
            "shared.jobs.meter_live_runs", return_value={"errors": []}
        ), patch(
            "cron.abandoned_cart.send_abandoned_cart", return_value={"errors": 0}
        ), patch(
            "cron.tick_campaigns.collect_finished_jobs", return_value=0
        ), patch(
            "shared.compute_campaigns.reconcile_campaign_children", return_value=0
        ), patch(
            "shared.compute_campaigns.drive_campaign",
            side_effect=lambda cid, max_dispatch=None: (driven.append(cid), 0)[1],
        ), patch(
            "shared.compute_campaigns.sweep_paused_campaigns", return_value={}
        ):
            over = tc.tick_campaigns()
        assert len(driven) == 10
        assert any("exceeded 2 pages" in e for e in over["errors"])

    def test_sweep_stuck_jobs_records_pending_and_running_query_errors(self):
        from cron.sweep_stuck_jobs import sweep_stuck_jobs

        bad_client = MagicMock()
        lt_chain = bad_client.table.return_value.select.return_value.eq.return_value.lt.return_value
        lt_chain.order.return_value.range.return_value.execute.side_effect = RuntimeError(
            "postgrest 502"
        )
        lt_chain.execute.side_effect = RuntimeError("postgrest 502")
        with patch("shared.credits.get_service_client", return_value=bad_client), patch(
            "cron.sweep_stuck_jobs._sweep_stranded_holds"
        ):
            summary = sweep_stuck_jobs()
        assert any("pending_query:postgrest 502" in e for e in summary["errors"])
        assert any("running_query:postgrest 502" in e for e in summary["errors"])


class TestPruneRawVolumes:
    def test_tools_list_covers_all_18_raw_volumes(self):
        import ast

        mod = _load_module_from_path("prune_raw_volumes_test", REPO_ROOT / "scripts/prune_raw_volumes.py")

        def _eval_str(node: ast.AST, env: dict[str, str]) -> str | None:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.Name) and node.id in env:
                return env[node.id]
            if isinstance(node, ast.JoinedStr):
                parts: list[str] = []
                for val in node.values:
                    if isinstance(val, ast.FormattedValue):
                        sub = _eval_str(val.value, env)
                    else:
                        sub = _eval_str(val, env)
                    if sub is None:
                        return None
                    parts.append(sub)
                return "".join(parts)
            return None

        # Dynamically evaluate _RAW_VOLUME across every Modal app file so adding
        # a new tool without updating scripts/prune_raw_volumes.py fails CI.
        discovered: set[str] = set()
        modal_files = list((REPO_ROOT / "tools").glob("*/modal_app.py")) + list(
            (REPO_ROOT / "infrastructure" / "modal").glob("*_app.py")
        )
        for path in modal_files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            env: dict[str, str] = {}
            for stmt in tree.body:
                target_name = None
                val_node = None
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    target_name, val_node = stmt.targets[0].id, stmt.value
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    target_name, val_node = stmt.target.id, stmt.value
                if target_name is not None and val_node is not None:
                    val = _eval_str(val_node, env)
                    if val is not None:
                        env[target_name] = val
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "from_name"
                    and node.args
                ):
                    vol_name = _eval_str(node.args[0], env)
                    if vol_name and vol_name.startswith("ranomics-") and vol_name.endswith("-raw"):
                        discovered.add(vol_name[len("ranomics-"):-len("-raw")])

        assert discovered == set(mod.TOOLS), (
            f"scripts/prune_raw_volumes.py TOOLS drifted from Modal apps: "
            f"missing={sorted(discovered - set(mod.TOOLS))} "
            f"extra={sorted(set(mod.TOOLS) - discovered)}"
        )
        assert len(mod.TOOLS) == 18

    @pytest.mark.parametrize("bad_days", [0, -5, 6])
    def test_min_days_floor_enforced_before_modal_import(self, capsys, bad_days):
        mod = _load_module_from_path("prune_raw_volumes_floor", REPO_ROOT / "scripts/prune_raw_volumes.py")
        # Even when modal is blocked from import, --days < MIN_DAYS exits 2 cleanly.
        with patch.dict(sys.modules, {"modal": None}):
            rc = mod.main(["--days", str(bad_days)])
        assert rc == 2
        assert f"at least {mod.MIN_DAYS} days" in capsys.readouterr().err

    def test_lazy_not_found_skips_cleanly_while_real_errors_exit_1_and_never_commits(self):
        mod = _load_module_from_path("prune_raw_volumes_modal", REPO_ROOT / "scripts/prune_raw_volumes.py")

        class _NotFoundError(Exception):
            pass

        old_ts = time.time() - 120 * 86400
        removed: list[str] = []
        committed: list[str] = []

        class _FakeVol:
            def __init__(self, name):
                self.name = name

            def iterdir(self, _path):
                if self.name == "ranomics-uncreated-raw":
                    raise _NotFoundError("volume not found")
                if self.name == "ranomics-broken-raw":
                    raise RuntimeError("modal outage")
                return [SimpleNamespace(path="old.tar.gz", mtime=old_ts, size=1000)]

            def remove_file(self, path):
                if self.name == "ranomics-rmfail-raw":
                    raise RuntimeError("permission denied")
                removed.append(f"{self.name}:{path}")

            def commit(self):
                committed.append(self.name)
                raise RuntimeError("commit is container-only")

        def _from_name(name):
            if name == "ranomics-lookup-err-raw":
                raise ValueError("invalid volume name")
            return _FakeVol(name)

        fake_modal = SimpleNamespace(
            exception=SimpleNamespace(NotFoundError=_NotFoundError),
            Volume=SimpleNamespace(from_name=_from_name),
        )

        with patch.dict(sys.modules, {"modal": fake_modal}):
            # Allowed --days 7 boundary + uncreated volume + healthy delete -> exit 0, never commits.
            rc_ok = mod.main([
                "--days", "7",
                "--apply",
                "--volume", "ranomics-uncreated-raw",
                "--volume", "ranomics-ok-raw",
            ])
            assert rc_ok == 0
            assert removed == ["ranomics-ok-raw:old.tar.gz"]
            assert committed == []

            # Non-NotFoundError on from_name -> exit 1.
            rc_lookup_err = mod.main(["--volume", "ranomics-lookup-err-raw"])
            assert rc_lookup_err == 1

            # Real list error -> exit 1.
            rc_list_err = mod.main(["--volume", "ranomics-broken-raw"])
            assert rc_list_err == 1

            # Real remove error -> exit 1.
            rc_rm_err = mod.main(["--apply", "--volume", "ranomics-rmfail-raw"])
            assert rc_rm_err == 1


class TestFlaskCronCliExitCodes:
    @pytest.fixture
    def runner(self, monkeypatch):
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        from app import create_app

        flask_app = create_app()
        return flask_app.test_cli_runner()

    def test_digest_send_exit_code(self, runner):
        with patch("cron.daily_digest.send_digest", return_value=True):
            assert runner.invoke(args=["digest:send"]).exit_code == 0
        with patch("cron.daily_digest.send_digest", return_value=False):
            assert runner.invoke(args=["digest:send"]).exit_code == 1

    def test_jobs_sweep_stuck_exit_code(self, runner):
        ok_summary = {"pending_swept": 0, "running_swept": 0, "recovered": 0, "holds_retried": 0, "errors": []}
        err_summary = {**ok_summary, "errors": ["pending_query:boom"]}
        with patch("cron.sweep_stuck_jobs.sweep_stuck_jobs", return_value=ok_summary):
            assert runner.invoke(args=["jobs:sweep-stuck"]).exit_code == 0
        with patch("cron.sweep_stuck_jobs.sweep_stuck_jobs", return_value=err_summary):
            assert runner.invoke(args=["jobs:sweep-stuck"]).exit_code == 1

    def test_campaigns_tick_exit_code(self, runner):
        ok_summary = {"driven": 0, "errors": [], "live_meter": None}
        err_summary = {"driven": 0, "errors": ["active-campaign query failed"], "live_meter": None}
        with patch("cron.tick_campaigns.tick_campaigns", return_value=ok_summary):
            assert runner.invoke(args=["campaigns:tick"]).exit_code == 0
        with patch("cron.tick_campaigns.tick_campaigns", return_value=err_summary):
            assert runner.invoke(args=["campaigns:tick"]).exit_code == 1

    def test_pii_purge_old_exit_code(self, runner):
        ok_summary = {"cutoff": "2025-01-01", "retention_days": 365, "user_events": 0, "signup_rejections": 0, "errors": []}
        err_summary = {**ok_summary, "errors": ["no service client"]}
        with patch("cron.purge_old_events.purge_old_events", return_value=ok_summary):
            assert runner.invoke(args=["pii:purge-old", "--dry-run"]).exit_code == 0
        with patch("cron.purge_old_events.purge_old_events", return_value=err_summary):
            assert runner.invoke(args=["pii:purge-old", "--dry-run"]).exit_code == 1

    def test_storage_purge_old_and_user_exit_codes(self, runner):
        old_ok = {
            "cutoff": "2026-06-01",
            "retention_days": 30,
            "total_scanned": 0,
            "total_expired": 0,
            "total_deleted": 0,
            "buckets": {},
            "errors": [],
        }
        old_err = {**old_ok, "errors": ["tool-outputs:delete:boom"]}
        with patch("cron.purge_old_storage.purge_old_storage", return_value=old_ok):
            assert runner.invoke(args=["storage:purge-old"]).exit_code == 0
        with patch("cron.purge_old_storage.purge_old_storage", return_value=old_err):
            assert runner.invoke(args=["storage:purge-old"]).exit_code == 1

        user_ok = {
            "user_id": "00000000-0000-0000-0000-000000000001",
            "campaign_ids": [],
            "buckets": {},
            "errors": [],
        }
        user_err = {**user_ok, "errors": ["lab-campaigns:campaign-lookup:boom"]}
        with patch("cron.purge_old_storage.purge_user_objects", return_value=user_ok):
            assert runner.invoke(
                args=["storage:purge-user", "--user-id", "00000000-0000-0000-0000-000000000001"]
            ).exit_code == 0
        with patch("cron.purge_old_storage.purge_user_objects", return_value=user_err):
            assert runner.invoke(
                args=["storage:purge-user", "--user-id", "00000000-0000-0000-0000-000000000001"]
            ).exit_code == 1


def test_dependabot_ignores_modal_version_updates_only():
    import yaml

    cfg = yaml.safe_load((REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    pip_update = next(u for u in cfg["updates"] if u["package-ecosystem"] == "pip")
    modal_rules = [r for r in pip_update.get("ignore", []) if r.get("dependency-name") == "modal"]
    assert len(modal_rules) == 1
    assert set(modal_rules[0]["update-types"]) == {
        "version-update:semver-major",
        "version-update:semver-minor",
        "version-update:semver-patch",
    }
