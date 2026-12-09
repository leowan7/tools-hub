"""Phase 1 of the binder campaign: one design run, then a Boltz-2 cofold.

The tests docs/scoping/BINDER-CAMPAIGN-SCOPE-2026-12-07.md section 4 lists for
this phase. Each one pins a decision rather than an implementation detail:

* the summed start gate refuses with 402 and spawns nothing (D2);
* step 1 failing, being cancelled or being refunded spawns no step 2 (3.2);
* no money figure of ANY kind reaches either new template (D7b);
* each designer's sentence is the live ``when_to_use`` string, and rfd4's
  "no score" sentence is not on the screen (D7a);
* the designer list offers only tools that can actually reach step 2.
"""
from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_no_prerun_numbers import _MONEY, _visible

pytestmark = pytest.mark.usefixtures("isolate_supabase")

_ROOT = Path(__file__).resolve().parent.parent


def _wallet(balance="0.50", frozen=False):
    """The shape ``templates/wallet/topup.html`` renders: it reads the
    auto-reload columns as well as the balance."""
    return {
        "user_id": "u-1", "balance_usd": balance, "wallet_frozen": frozen,
        "auto_reload_enabled": False, "auto_reload_threshold_usd": "10.0000",
        "auto_reload_amount_usd": "50.0000",
        "auto_reload_monthly_cap_usd": "1000.0000",
        "spent_today_usd": "0.0000", "spent_30d_usd": "0.0000",
        "stripe_customer_id": None,
    }


def _job(status="succeeded", n=5, result=None, inputs=None):
    base = {"_chain_cofold_n": n} if n else {}
    base.update(inputs or {})
    return SimpleNamespace(
        id="src-12345678", user_id="u-1", tool="rfd4", status=status,
        target_id=None,
        # Two designs that carry a sequence unless the test says otherwise:
        # the hook prices and spawns off the run's own foldable designs, so a
        # resultless job would make every hook test pass for that reason.
        result=_RESULT if result is None else result,
        inputs=base,
    )


# --- the designer lists -------------------------------------------------


def test_the_lists_only_hold_tools_that_can_reach_step_two(all_tools_app):
    """Every listed designer passes every clause of ``chain_capable``.

    The clause that matters most is the refold source set: a designer whose
    rows carry no designed sequence would run, bill, deliver designs and then
    fold nothing at all.
    """
    from scout.handoff import VALID_HANDOFF_TOOLS
    from shared import chains
    from shared.design_quality import designs_its_own_chain
    from shared.refold import can_refold

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        shapes = chains.campaign_shapes()
    listed = [d["slug"] for s in shapes for d in s["designers"]]
    assert listed, "every designer was filtered out"
    for slug in listed:
        assert slug in VALID_HANDOFF_TOOLS
        assert can_refold(slug, "boltz2")
        assert designs_its_own_chain(slug)


def test_the_nanobody_arm_is_listed_and_empty(all_tools_app):
    """The nanobody question is asked and answered with "not yet".

    Neither nanobody designer can reach step 2: rfantibody's rows carry no
    designed sequence, and nothing in this repository says which of its stored
    chains is the nanobody. Phase 1 says so on the page instead of offering a
    designer whose scoring step would silently do nothing.
    """
    from shared import chains

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        shapes = {s["shape"]: s for s in chains.campaign_shapes()}
    assert "nanobody" in shapes
    assert shapes["nanobody"]["designers"] == []
    assert shapes["mini-protein"]["designers"]


def test_rfd4_is_a_scout_handoff_target():
    """D1's one-line addition. ``tests/test_scout_handoff_prefill.py`` locks
    the field names; this locks the membership the campaign needs."""
    from scout.handoff import VALID_HANDOFF_TOOLS

    assert "rfd4" in VALID_HANDOFF_TOOLS


# --- the designer sentences (D7a) ---------------------------------------


def test_each_sentence_is_the_tools_own_live_copy(all_tools_app):
    from shared import chains
    from shared.tool_meta import meta_for

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        shapes = chains.campaign_shapes()
    seen = 0
    for shape in shapes:
        for d in shape["designers"]:
            about = getattr(meta_for(d["slug"]), "about", None) or {}
            bullets = [str(b).strip() for b in about.get("when_to_use") or ()]
            assert d["sentence"] in bullets, d["slug"]
            seen += 1
    assert seen, "no designer sentence was checked"


def test_the_no_score_sentence_is_not_on_the_screen(all_tools_app):
    """rfd4's third ``when_to_use`` bullet is true of the tool alone and false
    inside a campaign, because the campaign's second step IS the score."""
    from shared import chains

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        sentence = chains.designer_sentence("rfd4")
    assert sentence
    assert "no score" not in sentence.lower()


# --- the summed start gate (D2) -----------------------------------------


def test_the_gate_asks_for_both_steps():
    from shared.chains import chain_start_usd
    from shared.wallet_guard import live_start_usd, refold_start_usd

    need = chain_start_usd("rfd4", {}, 5)
    assert need == live_start_usd("rfd4", {}) + refold_start_usd("boltz2", 5)
    # The design step alone is not enough to start a campaign.
    assert need > live_start_usd("rfd4", {})


def test_a_short_balance_refuses_with_402_and_spawns_nothing(all_tools_app,
                                                             monkeypatch):
    """402, not 200: the submit route is ``@idempotent()`` and a 200 refusal
    is stored for the idempotency TTL (shared/wallet_guard.py::refold_gate)."""
    import shared.wallet_guard as wg
    from shared.chains import chain_gate

    flask_app, _slugs = all_tools_app
    monkeypatch.setattr(wg, "get_or_create_wallet", lambda uid: _wallet())
    with flask_app.test_request_context("/binder-campaign"):
        refusal = chain_gate("u-1", "rfd4", {}, 5, "/binder-campaign")
    assert refusal is not None
    page, code = refusal
    assert code == 402
    # The ordinary top-up page, which names the minimum top-up, the balance
    # and the preset amounts and nothing about this run. What it may NOT name
    # is how much the campaign needs or how far short the balance is.
    from shared.chains import chain_start_usd
    need = chain_start_usd("rfd4", {}, 5)
    assert str(need) not in page
    for label in ("Estimated cost", "Held to start", "You need"):
        assert label not in page, label


def test_a_covered_balance_passes_the_gate(all_tools_app, monkeypatch):
    import shared.wallet_guard as wg
    from shared.chains import chain_gate, chain_start_usd

    flask_app, _slugs = all_tools_app
    need = chain_start_usd("rfd4", {}, 5)
    monkeypatch.setattr(wg, "get_or_create_wallet",
                        lambda uid: _wallet(balance=str(need)))
    with flask_app.test_request_context("/binder-campaign"):
        assert chain_gate("u-1", "rfd4", {}, 5, "/binder-campaign") is None


def test_a_frozen_wallet_is_refused_however_full(all_tools_app, monkeypatch):
    import shared.wallet_guard as wg
    from shared.chains import chain_gate

    flask_app, _slugs = all_tools_app
    monkeypatch.setattr(wg, "get_or_create_wallet",
                        lambda uid: _wallet(balance="500.00", frozen=True))
    with flask_app.test_request_context("/binder-campaign"):
        refusal = chain_gate("u-1", "rfd4", {}, 5, "/binder-campaign")
    assert refusal is not None and refusal[1] == 402


def test_the_refold_routes_gate_is_unchanged(all_tools_app, monkeypatch):
    """``refold_gate``'s new arguments default to the behaviour it had: the
    fold's own minimum, and the destination tool as the slug."""
    import shared.wallet_guard as wg

    flask_app, _slugs = all_tools_app
    monkeypatch.setattr(
        wg, "get_or_create_wallet",
        lambda uid: _wallet(balance=str(wg.refold_start_usd("boltz2", 5))))
    with flask_app.test_request_context("/jobs/x"):
        assert wg.refold_gate("u-1", "boltz2", 5, "/jobs/x") is None
        # One cent short of the same figure is refused.
        monkeypatch.setattr(
            wg, "get_or_create_wallet",
            lambda uid: _wallet(balance=str(
                wg.refold_start_usd("boltz2", 5) - Decimal("0.01"))))
        assert wg.refold_gate("u-1", "boltz2", 5, "/jobs/x")[1] == 402


# --- the terminal hook (3.2) --------------------------------------------


@pytest.fixture
def hook(monkeypatch):
    """``_spawn_chain_cofold`` with the spawn loop recorded, not run.

    The funding check and the URL build are stubbed to their passing answers,
    so each test below drives one gate at a time; both have their own test.
    """
    import blueprints.jobs as J
    import flask
    import shared.chains as chains
    import shared.jobs as jobs

    calls = []
    monkeypatch.setattr(
        J, "spawn_refolds_for_job",
        lambda *a, **k: calls.append((a, k)) or ["fold-1"],
    )
    monkeypatch.setattr(chains, "cofold_affordable", lambda uid, n: True)
    monkeypatch.setattr(flask, "url_for", lambda *a, **k: "http://hook")
    return SimpleNamespace(run=jobs._spawn_chain_cofold, calls=calls)


def test_a_succeeded_step_one_spawns_the_cofolds(hook):
    hook.run(_job())
    assert len(hook.calls) == 1
    args, kwargs = hook.calls[0]
    assert args[0] == "u-1"
    assert args[2] == "boltz2"
    assert args[3] == 5  # the stamped count; the spawn re-extracts it
    assert kwargs["campaign_label"].startswith("campaign-of-")


@pytest.mark.parametrize("status", ["cancelled", "failed", "timeout",
                                    "running", "pending"])
def test_a_step_one_that_did_not_succeed_spawns_nothing(hook, status):
    """Including the refunded shapes: ``job_status`` has no terminal guard, so
    the hook reads the row's own state rather than trusting the caller."""
    hook.run(_job(status=status))
    assert hook.calls == []


def test_an_ordinary_run_spawns_nothing(hook):
    """No stamp, no campaign. Nothing but the campaign submit writes it."""
    hook.run(_job(n=0))
    assert hook.calls == []


def test_a_raising_spawn_cannot_break_the_terminal_write(monkeypatch):
    import blueprints.jobs as J
    import shared.jobs as jobs

    def boom(*a, **k):
        raise RuntimeError("modal down")

    monkeypatch.setattr(J, "spawn_refolds_for_job", boom)
    jobs._spawn_chain_cofold(_job())  # must not raise


def test_the_stamp_is_clamped_to_the_refold_cap():
    from shared.chains import cofold_n_for
    from shared.refold import MAX_REFOLD_N

    assert cofold_n_for(_job(n=10_000)) == MAX_REFOLD_N
    assert cofold_n_for(_job(n=0)) == 0
    assert cofold_n_for(SimpleNamespace(inputs="legacy")) == 0


def test_only_a_campaign_tool_can_ask_for_a_cofold(all_tools_app):
    """``cofold_request`` is read off a FORM field, so a crafted submit must
    not be able to attach a cofold to a run whose designs nothing can fold.

    ``pxdesign`` is the case that needs the membership test and not just the
    capability test: it is a refold source, a handoff target and a designer
    with a pilot preset, so every clause of ``chain_capable`` passes, while
    its rows carry no designed sequence.
    """
    from shared.chains import chain_capable, cofold_request

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        assert cofold_request({"chain_cofold": "1"}, "esmfold") == 0
        assert cofold_request({"chain_cofold": "1"}, "iggm") == 0
        assert cofold_request({}, "rfd4") == 0
        assert cofold_request({"chain_cofold": "1"}, "rfd4") > 0
        assert chain_capable("pxdesign"), (
            "pxdesign no longer passes the capability clauses; this test no "
            "longer covers a capable-but-unlisted tool"
        )
        assert cofold_request({"chain_cofold": "1"}, "pxdesign") == 0


# --- the money gate at the spawn ----------------------------------------


def test_the_cofolds_are_not_spawned_on_a_balance_that_cannot_fund_them(
        monkeypatch):
    """Each fold's own hold admits any positive balance, because boltz2's
    start minimum is $0, so the hook has to check before it spawns."""
    import shared.chains as chains
    import shared.wallet as wallet
    from shared.wallet_guard import refold_start_usd

    need = refold_start_usd("boltz2", 5)
    monkeypatch.setattr(
        wallet, "get_or_create_wallet",
        lambda uid: _wallet(balance=str(need - Decimal("0.01"))))
    assert chains.cofold_affordable("u-1", 5) is False
    monkeypatch.setattr(
        wallet, "get_or_create_wallet", lambda uid: _wallet(balance=str(need)))
    assert chains.cofold_affordable("u-1", 5) is True
    # Frozen, and unreadable, are both refused however full.
    monkeypatch.setattr(
        wallet, "get_or_create_wallet",
        lambda uid: _wallet(balance="500", frozen=True))
    assert chains.cofold_affordable("u-1", 5) is False
    monkeypatch.setattr(wallet, "get_or_create_wallet", lambda uid: None)
    assert chains.cofold_affordable("u-1", 5) is False


def test_the_gate_prices_the_folds_that_will_spawn(hook, monkeypatch):
    """A run that delivered two designs is priced at two folds, not five.

    Pricing the stamped request would withhold the scoring of a short-yield
    run whose folds the balance does in fact cover, while the Refold button on
    the same run page -- which prices ``len(seqs)`` -- would go through.
    """
    import shared.chains as chains

    asked = []
    monkeypatch.setattr(
        chains, "cofold_affordable",
        lambda uid, n: asked.append(n) or True,
    )
    hook.run(_job(result=_RESULT))  # two designs, both with a sequence
    assert asked == [2]
    assert hook.calls and hook.calls[0][0][3] == 5


def test_a_run_with_no_foldable_design_spawns_nothing(hook):
    hook.run(_job(result={"designs": [{"rank": 1, "pdb_key": "d1.pdb"}]}))
    assert hook.calls == []


def test_an_unfunded_hook_spawns_nothing(hook, monkeypatch):
    import shared.chains as chains

    monkeypatch.setattr(chains, "cofold_affordable", lambda uid, n: False)
    hook.run(_job())
    assert hook.calls == []


def test_the_hook_spawns_nothing_when_it_cannot_build_a_webhook_url(
        hook, monkeypatch):
    """``complete_job`` also runs from the stuck-job sweeper and the live
    meter, which have no request. Creating five boltz2 rows and marking every
    one of them failed on the submit is worse than not starting."""
    import flask

    def no_url(*a, **k):
        raise RuntimeError("Application was not able to create a URL adapter")

    monkeypatch.setattr(flask, "url_for", no_url)
    hook.run(_job())
    assert hook.calls == []


# --- step 1 delivered, step 2 did not run -------------------------------


def _render_run_page(flask_app, monkeypatch, job, scores):
    import blueprints.chains as C

    monkeypatch.setattr(C, "get_job", lambda jid, user_id=None: job)
    monkeypatch.setattr(C, "cofold_scores_for_source", lambda uid, jid: scores)
    monkeypatch.setattr(
        C, "load_user_context", lambda: SimpleNamespace(user_id="u-1"))
    client = flask_app.test_client()
    with client.session_transaction() as sess:
        sess["user_email"] = "a@b.c"
    return client.get(f"/binder-campaign/run/{job.id}")


_RESULT = {"designs": [
    {"rank": 1, "pdb_key": "designs/d1.pdb", "sequence": "ACDEFGHIK"},
    {"rank": 2, "pdb_key": "designs/d2.pdb", "sequence": "KLMNPQRST"},
]}


def test_the_page_lists_step_ones_designs_when_step_two_never_ran(
        all_tools_app, monkeypatch):
    flask_app, _slugs = all_tools_app
    resp = _render_run_page(flask_app, monkeypatch, _job(result=_RESULT), {})
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "rank1_d1" in page and "rank2_d2" in page
    assert "Not folded" in page
    assert "Top up your wallet" in page


def test_the_page_ranks_by_the_cofold_score_and_counts_nothing(
        all_tools_app, monkeypatch):
    from shared.refold_scores import design_key

    flask_app, _slugs = all_tools_app
    keys = [design_key(c, i) for i, c in enumerate(_RESULT["designs"])]
    scores = {
        keys[0]: {"state": "succeeded", "iptm": 0.41, "job_id": "f1"},
        keys[1]: {"state": "succeeded", "iptm": 0.88, "job_id": "f2"},
    }
    resp = _render_run_page(
        flask_app, monkeypatch, _job(result=_RESULT), scores)
    page = resp.get_data(as_text=True)
    assert page.index("0.880") < page.index("0.410"), "not ranked by the score"
    # D4: no pass count, and nothing that reads as a verdict.
    for word in ("passed", "passing", "meets the bar", "failed the"):
        assert word not in page.lower(), word


def test_a_design_with_no_number_is_not_ranked_as_a_zero(
        all_tools_app, monkeypatch):
    from shared.refold_scores import design_key

    flask_app, _slugs = all_tools_app
    keys = [design_key(c, i) for i, c in enumerate(_RESULT["designs"])]
    scores = {keys[1]: {"state": "succeeded", "iptm": 0.5, "job_id": "f2"}}
    resp = _render_run_page(
        flask_app, monkeypatch, _job(result=_RESULT), scores)
    page = resp.get_data(as_text=True)
    assert page.index("rank2_d2") < page.index("rank1_d1")


def test_a_run_that_is_not_a_campaign_is_sent_to_its_own_page(
        all_tools_app, monkeypatch):
    flask_app, _slugs = all_tools_app
    resp = _render_run_page(
        flask_app, monkeypatch, _job(n=0, result=_RESULT), {})
    assert resp.status_code == 302
    assert "/jobs/" in resp.headers["Location"]


# --- no money figure on either new screen (D7b) -------------------------


def _figures(page: str) -> list[str]:
    text = _visible(page)
    return [text[max(0, m.start() - 60):m.end() + 20]
            for m in _MONEY.finditer(text)]


def test_neither_new_template_carries_a_money_figure():
    """Stricter than ``tests/test_no_prerun_numbers_logged_in.py``, which
    allows an estimate-backed figure above a consent checkbox: these two
    screens may carry no figure at all, start minimums included."""
    for rel in ("templates/chains/campaign.html", "templates/chains/run.html"):
        src = (_ROOT / rel).read_text(encoding="utf-8")
        src = re.sub(r"\{#.*?#\}", " ", src, flags=re.DOTALL)
        assert "$" not in src, rel
        assert "_usd" not in src.replace("balance_usd", ""), rel
        for word in ("start minimum", "estimated", "cost to start"):
            assert word not in src.lower(), (rel, word)


def test_the_campaign_screen_renders_for_a_stranger(all_tools_app):
    """D6: public, indexable, and the run buttons become a sign-in link."""
    flask_app, _slugs = all_tools_app
    resp = flask_app.test_client().get("/binder-campaign")
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "noindex" not in page
    assert "Sign in" in page
    assert "/submit" not in page, "a stranger was shown a run button"
    assert not _figures(page)


def test_the_signed_in_screen_posts_to_the_tools_own_submit_route(
        all_tools_app, monkeypatch):
    """There is no second submit path: the button posts the form every tool
    form posts, so validate, the PDB staging, the hold and the Modal submit
    are the ones ``tool_submit`` already runs."""
    import blueprints.chains as C

    flask_app, _slugs = all_tools_app
    handoff = SimpleNamespace(
        id="h-1", target_chain="B", hotspot_residues=[11, 12],
        pdb_filename="input.pdb", scout_job_id="s-1",
    )
    monkeypatch.setattr(C, "get_handoff", lambda hid, user_id=None: handoff)
    monkeypatch.setattr(
        C, "load_user_context", lambda: SimpleNamespace(user_id="u-1"))
    client = flask_app.test_client()
    with client.session_transaction() as sess:
        sess["user_email"] = "a@b.c"
    page = client.get("/binder-campaign?handoff=h-1").get_data(as_text=True)
    assert '/tools/rfd4/submit"' in page
    assert 'name="chain_cofold" value="1"' in page
    assert 'value="handoff:h-1"' in page
    assert 'name="target_chain" value="B"' in page
    assert 'name="hotspot_residues" value="11,12"' in page
    assert not _figures(page)
