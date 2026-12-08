"""Alipay top-up: flag gate, PaymentIntent params, return page ownership, webhook credit-once."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from billing import alipay, wechat
from tests.test_wechat_topup import _FULL_WALLET, _ctx, _login, _succeeded, hook  # noqa: F401

pytestmark = pytest.mark.usefixtures("isolate_supabase")

USER = "u-wechat"
OTHER = "u-other"
STRIPE_REDIRECT = "https://hooks.stripe.com/redirect/authenticate/src_TEST"


def _pi(user_id=USER, status="requires_action", pi_id="pi_ali_1"):
    return {
        "id": pi_id,
        "status": status,
        "currency": "cny",
        "amount": 3338,
        "metadata": {
            "user_id": user_id, "kind": "topup", "channel": "alipay",
            "amount_usd": "5.00", "amount_cny": "33.38",
            "usd_cny_rate": "6.6757", "rate_date": "2026-11-25",
        },
        "next_action": {
            "type": "alipay_handle_redirect",
            "alipay_handle_redirect": {"url": STRIPE_REDIRECT, "return_url": "x"},
        },
    }


class _FakePI:
    def __init__(self):
        self.created: list[dict] = []
        self.store: dict[str, dict] = {}

    def create(self, **kwargs):
        self.created.append(kwargs)
        pi = _pi()
        self.store[pi["id"]] = pi
        return pi

    def retrieve(self, pi_id):
        if pi_id not in self.store:
            raise RuntimeError("No such payment_intent")
        return self.store[pi_id]


@pytest.fixture
def fake_stripe(monkeypatch):
    fake = SimpleNamespace(PaymentIntent=_FakePI())
    monkeypatch.setattr(wechat, "_stripe_client", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _fixed_rate(monkeypatch):
    monkeypatch.setattr(wechat, "usd_cny_rate", lambda: (Decimal("6.6757"), "2026-11-25"))


def test_payment_intent_params(fake_stripe, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://tools.example.com/")
    quote, _ = wechat.make_quote("5")
    pi, err = alipay.create_alipay_payment_intent(USER, quote)
    assert err is None and pi["id"] == "pi_ali_1"
    args = fake_stripe.PaymentIntent.created[0]
    assert args["amount"] == 3338
    assert args["currency"] == "cny"
    assert args["payment_method_types"] == ["alipay"]
    assert args["payment_method_data"] == {"type": "alipay"}
    assert args["confirm"] is True
    assert args["return_url"] == "https://tools.example.com/account/wallet/alipay"
    assert "payment_method_options" not in args
    assert args["metadata"] == {
        "user_id": USER, "kind": "topup", "channel": "alipay",
        "amount_usd": "5.00", "amount_cny": "33.38",
        "usd_cny_rate": "6.6757", "rate_date": "2026-11-25",
    }


@pytest.mark.parametrize("amount", ["1", "abc", "-5", ""])
def test_bad_amount_is_refused_before_stripe(amount):
    quote, err = wechat.make_quote(amount)
    assert quote is None and err


def test_redirect_url_only_takes_https():
    assert alipay.redirect_url(_pi()) == STRIPE_REDIRECT
    bad = _pi()
    bad["next_action"]["alipay_handle_redirect"]["url"] = "javascript:alert(1)"
    assert alipay.redirect_url(bad) is None
    assert alipay.redirect_url({"next_action": None}) is None
    assert alipay.redirect_url(None) is None


# --- routes ------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("ALIPAY_ENABLED", "1")
    monkeypatch.delenv("WECHAT_PAY_ENABLED", raising=False)
    from app import create_app
    flask_app = create_app()
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


@pytest.fixture
def logged_in(client):
    with patch("blueprints.wallet.load_user_context", return_value=_ctx()), patch(
        "blueprints.wallet.get_or_create_wallet", return_value=_FULL_WALLET
    ):
        _login(client)
        yield client


def test_full_flow_quote_then_redirect_to_stripe(logged_in, fake_stripe):
    resp = logged_in.post("/account/wallet/alipay/quote", data={"amount_usd": "5"})
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "33.38" in body and "$5.00" in body
    assert fake_stripe.PaymentIntent.created == []  # nothing charged at quote time

    resp = logged_in.post("/account/wallet/alipay", data={"amount_usd": "5.00", "amount_cny": "33.38"})
    assert resp.status_code == 302 and resp.headers["Location"] == STRIPE_REDIRECT
    assert len(fake_stripe.PaymentIntent.created) == 1


def test_create_without_quote_does_not_charge(logged_in, fake_stripe):
    resp = logged_in.post("/account/wallet/alipay")
    assert resp.status_code == 302 and "topup_error" in resp.headers["Location"]
    assert fake_stripe.PaymentIntent.created == []


def test_wechat_quote_cannot_be_confirmed_as_alipay(logged_in, fake_stripe):
    with logged_in.session_transaction() as sess:
        sess["wechat_quote"] = wechat.make_quote("5")[0]
    resp = logged_in.post("/account/wallet/alipay", data={"amount_usd": "5.00", "amount_cny": "33.38"})
    assert "topup_error" in resp.headers["Location"]
    assert fake_stripe.PaymentIntent.created == []


def test_confirm_of_a_replaced_quote_does_not_charge(logged_in, fake_stripe):
    logged_in.post("/account/wallet/alipay/quote", data={"amount_usd": "5"})
    logged_in.post("/account/wallet/alipay/quote", data={"amount_usd": "100"})  # second tab
    resp = logged_in.post("/account/wallet/alipay", data={"amount_usd": "5.00", "amount_cny": "33.38"})
    assert "topup_error" in resp.headers["Location"]
    assert fake_stripe.PaymentIntent.created == []


def test_frozen_wallet_cannot_quote(client, fake_stripe):
    with patch("blueprints.wallet.load_user_context", return_value=_ctx()), patch(
        "blueprints.wallet.get_or_create_wallet", return_value={"wallet_frozen": True}
    ):
        _login(client)
        resp = client.post("/account/wallet/alipay/quote", data={"amount_usd": "5"})
    assert "wallet_frozen=1" in resp.headers["Location"]


def test_return_strips_stripe_query_before_rendering(logged_in, fake_stripe):
    resp = logged_in.get("/account/wallet/alipay?payment_intent=pi_ali_1&payment_intent_client_secret=pi_ali_1_secret_x")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/account/wallet/alipay")


def test_return_page_uses_session_pi_not_query(logged_in, fake_stripe):
    fake_stripe.PaymentIntent.store["pi_theirs"] = _pi(user_id=OTHER, pi_id="pi_theirs", status="succeeded")
    resp = logged_in.get("/account/wallet/alipay?payment_intent=pi_theirs", follow_redirects=True)
    assert "pi_theirs" not in resp.get_data(as_text=True)
    resp = logged_in.get("/account/wallet/alipay")
    assert resp.status_code == 302 and "topup_error" in resp.headers["Location"]
    with logged_in.session_transaction() as sess:
        sess["alipay_pi"] = "pi_theirs"
    assert logged_in.get("/account/wallet/alipay").status_code == 302
    assert logged_in.get("/account/wallet/alipay/status").status_code == 404


def test_wechat_pi_is_not_an_alipay_pi(logged_in, fake_stripe):
    wx = _pi(pi_id="pi_wx")
    wx["metadata"]["channel"] = "wechat_pay"
    fake_stripe.PaymentIntent.store["pi_wx"] = wx
    with logged_in.session_transaction() as sess:
        sess["alipay_pi"] = "pi_wx"
    assert logged_in.get("/account/wallet/alipay/status").status_code == 404


@pytest.mark.parametrize("status,shown,hidden", [
    ("requires_action", "Return to Alipay", None),
    ("succeeded", "Payment received", "Return to Alipay"),
    ("requires_payment_method", "did not go through", "Return to Alipay"),
])
def test_return_page_states(logged_in, fake_stripe, status, shown, hidden):
    fake_stripe.PaymentIntent.store["pi_ali_1"] = _pi(status=status)
    with logged_in.session_transaction() as sess:
        sess["alipay_pi"] = "pi_ali_1"
    page = logged_in.get("/account/wallet/alipay").get_data(as_text=True)
    assert shown in page
    if hidden:
        assert hidden not in page
    assert logged_in.get("/account/wallet/alipay/status").get_json()["status"] == wechat.payment_state(
        {"status": status}
    )


def test_return_and_status_never_credit(logged_in, fake_stripe):
    fake_stripe.PaymentIntent.store["pi_ali_1"] = _pi(status="succeeded")
    with logged_in.session_transaction() as sess:
        sess["alipay_pi"] = "pi_ali_1"
    with patch("webhooks.stripe.top_up_wallet") as credit, patch("shared.wallet.top_up_wallet") as credit2:
        logged_in.get("/account/wallet/alipay")
        logged_in.get("/account/wallet/alipay/status")
    credit.assert_not_called()
    credit2.assert_not_called()


def test_topup_page_offers_alipay_choice(logged_in):
    page = logged_in.get("/account/wallet/topup").get_data(as_text=True)
    assert 'name="pay_with" value="card" id="pay_with_card" checked' in page
    assert 'name="pay_with" value="alipay" id="pay_with_alipay"' in page
    assert 'formaction="/account/wallet/alipay/quote"' in page
    assert "Continue to Alipay" in page
    assert "WeChat" not in page  # its own flag is off


# --- webhook -------------------------------------------------------------------


def test_webhook_credits_stored_usd_once_on_replay(hook):  # noqa: F811
    post, credits = hook
    obj = _pi(status="succeeded")
    assert post(_succeeded(obj, "evt_ali_1"))["status"] == "ok"
    assert post(_succeeded(obj, "evt_ali_1"))["status"] == "already_processed"
    assert len(credits) == 1
    assert credits[0]["amount_usd"] == Decimal("5.00")
    assert credits[0]["kind"] == "topup"
    assert credits[0]["stripe_payment_intent_id"] == "pi_ali_1"


def test_webhook_skips_alipay_in_wrong_currency(hook):  # noqa: F811
    post, credits = hook
    obj = _pi(status="succeeded")
    obj["currency"] = "cad"
    assert post(_succeeded(obj, "evt_ali_cad"))["status"] == "skipped"
    assert credits == []


def test_webhook_credits_with_flag_off(hook, monkeypatch):  # noqa: F811
    monkeypatch.delenv("ALIPAY_ENABLED", raising=False)
    post, credits = hook
    assert post(_succeeded(_pi(status="succeeded"), "evt_ali_off"))["status"] == "ok"
    assert len(credits) == 1


# --- ALIPAY_ENABLED switch -------------------------------------------------------


@pytest.mark.parametrize("value,on", [
    (None, False), ("", False), ("0", False), ("off", False), ("yes", False),
    ("1", True), ("true", True), (" TRUE ", True),
])
def test_alipay_switch_values(monkeypatch, value, on):
    from shared.feature_flags import alipay_enabled
    if value is None:
        monkeypatch.delenv("ALIPAY_ENABLED", raising=False)
    else:
        monkeypatch.setenv("ALIPAY_ENABLED", value)
    assert alipay_enabled() is on


@pytest.fixture
def logged_in_off(client, monkeypatch):
    monkeypatch.delenv("ALIPAY_ENABLED")
    with patch("blueprints.wallet.load_user_context", return_value=_ctx()), patch(
        "blueprints.wallet.get_or_create_wallet", return_value=_FULL_WALLET
    ):
        _login(client)
        yield client


def test_switch_off_topup_page_has_no_alipay(logged_in_off):
    page = logged_in_off.get("/account/wallet/topup").get_data(as_text=True)
    assert "Continue to checkout" in page
    assert "Alipay" not in page and "/account/wallet/alipay" not in page


def test_wechat_on_alipay_off_shows_wechat_only(logged_in_off, monkeypatch):
    monkeypatch.setenv("WECHAT_PAY_ENABLED", "1")
    page = logged_in_off.get("/account/wallet/topup").get_data(as_text=True)
    assert 'id="pay_with_wechat"' in page
    assert "Alipay" not in page


@pytest.mark.parametrize("method,path", [
    ("post", "/account/wallet/alipay/quote"), ("post", "/account/wallet/alipay"),
    ("get", "/account/wallet/alipay"), ("get", "/account/wallet/alipay/status"),
])
def test_switch_off_alipay_routes_404(logged_in_off, fake_stripe, method, path):
    with logged_in_off.session_transaction() as sess:
        sess["alipay_pi"] = "pi_ali_1"
        sess["alipay_quote"] = wechat.make_quote("5")[0]
    fake_stripe.PaymentIntent.store["pi_ali_1"] = _pi()
    resp = getattr(logged_in_off, method)(path, data={"amount_usd": "5.00", "amount_cny": "33.38"})
    assert resp.status_code == 404
    assert fake_stripe.PaymentIntent.created == []
