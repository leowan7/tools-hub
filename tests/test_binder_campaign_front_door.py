"""The binder campaign's entry points and its usage count.

A campaign needs a Scout handoff, so every entry point opens Epitope Scout
rather than the bare ``/binder-campaign`` screen.
"""
from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import Flask

from tests.test_daily_digest import RECENT, _payload, _tables

pytestmark = pytest.mark.usefixtures("isolate_supabase")


def _href(page: str, element_id: str) -> str:
    """The first href at or inside the element carrying ``element_id``."""
    at = page.index(f'id="{element_id}"')
    start = page.rindex("<", 0, at)
    return re.search(r'href="([^"]+)"', page[start:]).group(1)


def _scout_url(flask_app) -> str:
    with flask_app.test_request_context():
        from flask import url_for
        return url_for("scout.index")


@pytest.fixture
def site(all_tools_app):
    flask_app, _slugs = all_tools_app
    return flask_app, flask_app.test_client()


def _assert_opens_scout(site, page, element_id):
    flask_app, client = site
    href = _href(page, element_id)
    assert href == _scout_url(flask_app)
    assert client.get(href).status_code == 200


def test_the_homepage_row_opens_scout(site):
    page = site[1].get("/").get_data(as_text=True)
    assert "choose Run a binder" in page
    _assert_opens_scout(site, page, "home-campaign-row")


def test_the_catalog_sentence_opens_scout(site):
    page = site[1].get("/tools").get_data(as_text=True)
    assert "start a binder campaign from your" in page
    _assert_opens_scout(site, page, "catalog-campaign-link")


@pytest.mark.parametrize("shape", ["mini-protein", "nanobody", "unsure"])
def test_the_chooser_offers_a_campaign_where_one_can_run(site, shape):
    page = site[1].get(
        f"/tools?have=target-structure&shape={shape}").get_data(as_text=True)
    _assert_opens_scout(site, page, "chooser-campaign")


@pytest.mark.parametrize("query", [
    "",                                         # nothing answered
    "?have=target-structure",                   # shape not answered yet
    "?have=target-structure&shape=scfv",        # no campaign designer
    "?have=target-structure&shape=peptide",
    "?have=target-sequence&shape=nanobody",     # Scout needs a structure
    "?have=nothing",
    # The chooser withholds both mini-protein campaign designers for a
    # glycosylated target, so it must not offer the campaign that runs them.
    "?have=target-structure&shape=mini-protein&chemistry=glycan",
])
def test_the_chooser_withholds_the_campaign_elsewhere(site, query):
    page = site[1].get("/tools" + query).get_data(as_text=True)
    assert 'id="chooser-campaign"' not in page


def test_the_offer_follows_the_campaigns_own_designer_lists(monkeypatch):
    import shared.chains as chains
    from shared.tool_chooser import offers_campaign

    monkeypatch.setattr(chains, "campaign_shapes", lambda: [
        {"shape": "mini-protein", "designers": []},
        {"shape": "nanobody", "designers": [{"slug": "x"}]},
    ])
    assert offers_campaign("target-structure", "nanobody", ["x"])
    assert offers_campaign("target-structure", "unsure", ["x", "y"])
    assert not offers_campaign("target-structure", "mini-protein", ["x"])
    assert not offers_campaign("target-structure", "nanobody", ["y"])
    assert not offers_campaign("target-structure", "nanobody")


def test_the_bare_campaign_screen_points_a_stranger_at_scout(site):
    flask_app, client = site
    page = client.get("/binder-campaign").get_data(as_text=True)
    with flask_app.test_request_context():
        from flask import url_for
        scout = url_for("scout.feasibility_page")
    assert f'href="{scout}"' in page
    assert client.get(scout).status_code == 200


# --- the usage count ------------------------------------------------------


def _submit(monkeypatch, cofold_n):
    """POST a real submit through ``tool_submit`` with Modal, the wallet and
    the job row faked. af2 stands in for a campaign designer because its form
    needs no staged structure; ``cofold_request`` is the one seam that says
    whether a submit is a campaign, so it is patched to say so."""
    from shared.wallet import PreflightResult, REASON_OK

    monkeypatch.setenv("FLAG_TOOL_AF2", "on")
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    ctx = SimpleNamespace(user_id="u-test", tier="free", balance=100,
                          email="u@example.com")
    monkeypatch.setattr("blueprints.tools.load_user_context", lambda: ctx)
    job = SimpleNamespace(id="job-1", user_id="u-test", tool="af2",
                          preset="standalone", job_token="t" * 64, inputs={})
    pre = PreflightResult(
        allow=True, reason=REASON_OK, estimated_cost_usd=Decimal("2.00"),
        balance_usd=Decimal("50"), deficit_usd=Decimal("0"),
        hard_cap_usd=Decimal("999"))
    events = []
    with patch("blueprints.tools.create_job", return_value=job), \
         patch("blueprints.tools.set_modal_call"), \
         patch("gpu.modal_client.ModalClient.submit",
               return_value={"function_call_id": "fc-1", "gpu_seconds_cap": 600}), \
         patch("shared.wallet_guard.estimated_cost_for_tool",
               return_value=Decimal("2.00")), \
         patch("shared.wallet_guard.get_or_create_wallet",
               return_value={"balance_usd": Decimal("50")}), \
         patch("shared.wallet_guard.wallet_preflight", return_value=pre), \
         patch("shared.wallet_guard.cushioned_hold_usd",
               return_value=Decimal("0.25")), \
         patch("shared.wallet_guard.open_live_run", return_value="anchor-1"), \
         patch("shared.wallet_guard.wallet_reserve_hold", return_value="tx-1"), \
         patch("shared.wallet_guard.wallet_release_hold"), \
         patch("shared.idempotency.get_service_client", return_value=None), \
         patch("shared.chains.cofold_request", return_value=cofold_n), \
         patch("shared.chains.chain_gate", return_value=None), \
         patch("shared.events.log_event",
               side_effect=lambda **kw: events.append(kw)):
        client = flask_app.test_client()
        with client.session_transaction() as sess:
            sess["user_email"] = "u@example.com"
            sess["user_id"] = "u-test"
        fasta = (">a\nMKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQAPILSRVGDGTQDNLSGAEKAVQ"
                 "VKVKALPDAQFEVVHSLAKWKRQTL\n")
        resp = client.post(
            "/tools/af2/submit",
            data={"preset": "standalone", "sequences": fasta, "fasta": fasta},
            content_type="multipart/form-data")
    starts = [e for e in events if e["event_type"] == "binder_campaign_started"]
    return resp, starts


def test_a_submitted_campaign_run_emits_one_start_event(monkeypatch):
    resp, starts = _submit(monkeypatch, cofold_n=5)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/binder-campaign/run/job-1")
    assert len(starts) == 1
    assert starts[0]["user_id"] == "u-test"
    assert starts[0]["props"] == {
        "tool": "af2", "preset": "standalone", "cofold_n": 5, "job_id": "job-1",
    }


def test_an_ordinary_run_emits_no_start_event(monkeypatch):
    resp, starts = _submit(monkeypatch, cofold_n=0)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/jobs/job-1")
    assert starts == []


def test_the_event_type_is_registered():
    from shared.events import USER_EVENT_TYPES
    assert "binder_campaign_started" in USER_EVENT_TYPES


def test_the_digest_counts_campaign_starts(monkeypatch):
    import cron.daily_digest as daily_digest

    tables = _tables()
    start = {"event_type": "binder_campaign_started",
             "path": "/tools/rfd4/submit", "created_at": RECENT}
    tables["user_events"] += [
        {**start, "user_id": "u-a", "session_id": "s-a"},
        {**start, "user_id": "u-a", "session_id": "s-a"},
        {**start, "user_id": "u-b", "session_id": "s-b"},
        # Internal account: left out, like every other count.
        {**start, "user_id": "u-int", "session_id": "s-int"},
    ]
    p = _payload(monkeypatch, tables)
    assert p.campaign_starts == 3
    assert _payload(monkeypatch).campaign_starts == 0

    app = Flask(__name__, template_folder=str(
        Path(daily_digest.__file__).parents[1] / "templates"))
    with app.app_context():
        html = daily_digest.render_digest_html(p)
    row = html[html.index("Binder campaigns started"):]
    assert re.search(r"<td[^>]*>\s*3\s*</td>", row[:300])


# The campaign screen lists rfd4 + rfdiffusion (mini-protein) and rfantibody +
# boltzgen (nanobody) whatever the chooser was told about the target, so where
# the chooser withheld some of those the card names the ones it kept.
@pytest.mark.parametrize("query,named", [
    ("shape=nanobody&chemistry=glycan", "pick BoltzGen there."),
    ("shape=unsure&chemistry=glycan", "pick BoltzGen there."),
    ("shape=mini-protein&chemistry=multi-chain", "pick RFdiffusion there."),
    ("shape=unsure&chemistry=multi-chain", "pick RFdiffusion or BoltzGen there."),
])
def test_the_card_names_the_designers_the_chooser_kept(site, query, named):
    page = site[1].get("/tools?have=target-structure&" + query).get_data(as_text=True)
    card = page[page.index('id="chooser-campaign"'):]
    card = " ".join(card[:card.index("</a>")].split())
    assert "designers that are not in the list" in card
    assert named in card, card


@pytest.mark.parametrize("query", [
    "shape=nanobody", "shape=mini-protein", "shape=unsure",
    "shape=nanobody&chemistry=plain", "shape=unsure&chemistry=plain",
])
def test_the_card_names_no_designer_when_none_was_withheld(site, query):
    page = site[1].get("/tools?have=target-structure&" + query).get_data(as_text=True)
    assert 'id="chooser-campaign"' in page
    assert "designers that are not in the list" not in page
