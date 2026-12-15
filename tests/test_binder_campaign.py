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


def test_both_arms_offer_a_designer_and_the_nanobody_arm_is_noted(
        all_tools_app):
    """Both shapes the campaign asks about can be run.

    The nanobody arm reaches step 2 only through
    ``shared/refold.py::designed_sequence_from_structure``, because neither
    of its designers stores a sequence on the design row; its note is what
    tells the customer which designs that step can score.
    """
    from shared import chains

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        shapes = {s["shape"]: s for s in chains.campaign_shapes()}
    assert shapes["mini-protein"]["designers"]
    assert [d["slug"] for d in shapes["nanobody"]["designers"]] == [
        "rfantibody", "boltzgen",
    ]
    assert shapes["nanobody"]["note"]
    assert shapes["mini-protein"]["note"] is None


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


def test_no_campaign_is_offered_while_the_cofold_tool_is_switched_off(
        all_tools_app, monkeypatch):
    """With Boltz-2 flagged off step 2 spawns nothing
    (blueprints/jobs.py::spawn_refolds_for_job), so step 1 must not be
    offered or stamped as a campaign."""
    from shared.chains import campaign_shapes, cofold_request
    from shared.feature_flags import flag_name

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        assert cofold_request({"chain_cofold": "1"}, "rfd4") > 0
        monkeypatch.delenv(flag_name("boltz2"))
        assert cofold_request({"chain_cofold": "1"}, "rfd4") == 0
        assert not any(shape["designers"] for shape in campaign_shapes())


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
    # The nanobody arm's caveat is on the page, not only in the module.
    from markupsafe import escape

    from shared.chains import SHAPE_NOTES
    # Escaped: the note contains an apostrophe, which Jinja renders as an
    # entity, so a raw comparison would pass only while the copy has none.
    assert str(escape(SHAPE_NOTES["nanobody"])) in page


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


# --- the designed sequence read off the design's own structure ----------
#
# The nanobody arm depends on this: rfantibody and boltzgen rows store no
# sequence, so without it the cofold step spawns nothing for them.

_AA3 = {"A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE",
        "G": "GLY", "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU",
        "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG",
        "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR"}

_TARGET_SEQ = "ACDEFGHIKLM"
_BINDER_SEQ = "WYVTSRQPNML"
_LIGHT_SEQ = "GGAGGAGGAVV"


def _pdb(chains: dict[str, str]) -> bytes:
    """PDB bytes with one CA atom per residue, chains in the given order."""
    lines, serial = [], 1
    for cid, seq in chains.items():
        for i, aa in enumerate(seq, start=1):
            lines.append(
                f"ATOM  {serial:>5}  CA  {_AA3[aa]} {cid}{i:>4}"
                f"    {0.0:8.3f}{0.0:8.3f}{float(i):8.3f}"
                f"  1.00  0.00           C"
            )
            serial += 1
    lines.append("END")
    return ("\n".join(lines) + "\n").encode()


@pytest.fixture
def structures(monkeypatch):
    """Patch both Storage reads the fallback can make and record them."""
    import shared.storage as storage

    calls = {"input": [], "output": []}
    store = {"target": _pdb({"T": _TARGET_SEQ})}

    def _download_input(path):
        calls["input"].append(path)
        if path not in store:
            raise storage.StorageError("missing")
        return store[path]

    def _download_output(user_id, job_id, filename):
        calls["output"].append((job_id, filename))
        key = f"{job_id}/{filename}"
        if key not in store:
            raise storage.StorageError("missing")
        return store[key]

    monkeypatch.setattr(storage, "download_input", _download_input)
    monkeypatch.setattr(storage, "download_output", _download_output)
    return SimpleNamespace(calls=calls, store=store)


def _src(tool, candidates, target_path="target"):
    inputs = {"_pdb_storage_path": target_path} if target_path else {}
    return SimpleNamespace(
        id="src-12345678", user_id="u-1", tool=tool, status="succeeded",
        target_id=None, inputs=inputs, result={"candidates": candidates},
    )


def test_an_rfantibody_row_folds_the_chain_that_is_not_the_target(
        all_tools_app, structures):
    """The committed rfantibody row shape: rank, pdb_key, scores, no
    sequence (tools/rfantibody/example/result.json)."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb",
         "scores": {"pLDDT": 91.0}},
    ])

    seqs = extract_top_n_sequences(src.result, 5, job=src)

    assert [s.sequence for s in seqs] == [_BINDER_SEQ]
    assert seqs[0].fasta_header == "rank1_d1"
    # The target is read once, not once per design.
    assert structures.calls["input"] == ["target"]


def test_a_boltzgen_row_reads_its_inline_structure_without_a_storage_read(
        all_tools_app, structures):
    """The committed boltzgen row shape: rank, pdb_content_b64, scores, no
    sequence (tools/boltzgen/example/result.json)."""
    import base64

    from shared.refold import extract_top_n_sequences

    inline = base64.b64encode(
        _pdb({"A": _BINDER_SEQ, "T": _TARGET_SEQ}),
    ).decode()
    src = _src("boltzgen", [
        {"rank": 1, "pdb_content_b64": inline, "scores": {"ipTM": 0.65}},
    ])

    seqs = extract_top_n_sequences(src.result, 5, job=src)

    assert [s.sequence for s in seqs] == [_BINDER_SEQ]
    assert structures.calls["output"] == []


def test_a_row_with_no_structure_yields_no_sequence(
        all_tools_app, structures):
    """pxdesign's shape: rank and scores, no sequence and no structure
    (tools/pxdesign/example/result.json). It stays unfixed."""
    from shared.refold import extract_top_n_sequences

    src = _src("pxdesign", [{"rank": 1, "scores": {"ipTM": 0.88}}])

    assert extract_top_n_sequences(src.result, 5, job=src) == []


def test_a_design_whose_target_is_absent_is_not_folded(
        all_tools_app, structures):
    """No chain matches the uploaded target, so nothing identifies the
    binder and the antigen must not be folded by elimination."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"A": _BINDER_SEQ, "B": _LIGHT_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}},
    ])

    assert extract_top_n_sequences(src.result, 5, job=src) == []


def test_a_paired_heavy_and_light_design_is_not_folded(
        all_tools_app, structures):
    """Two chains are left after the target, so no single designed chain
    can be named and a monomer refold of either would not be that design."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ, "L": _LIGHT_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}},
    ])

    assert extract_top_n_sequences(src.result, 5, job=src) == []


def test_a_run_with_no_uploaded_target_reads_no_structures(
        all_tools_app, structures):
    """Without the staged target there is nothing to eliminate, and the
    Boltz-2 cofold would have no antigen either."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}},
    ], target_path=None)

    assert extract_top_n_sequences(src.result, 5, job=src) == []
    assert structures.calls["output"] == []


def test_a_target_that_cannot_be_read_yields_no_sequence(
        all_tools_app, structures):
    """A storage miss on the target is "no sequence", not an exception."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}},
    ], target_path="gone")

    assert extract_top_n_sequences(src.result, 5, job=src) == []


def test_a_row_that_carries_a_sequence_reads_no_structure_at_all(
        all_tools_app, structures):
    """The fallback runs only for a row that has no sequence, so nothing
    changes for rfd4 or rfdiffusion."""
    from shared.refold import extract_top_n_sequences

    src = _src("rfd4", _RESULT["designs"])

    seqs = extract_top_n_sequences(src.result, 5, job=src)

    assert [s.sequence for s in seqs] == ["ACDEFGHIK", "KLMNPQRST"]
    assert structures.calls == {"input": [], "output": []}


def test_the_fallback_is_off_unless_the_caller_passes_the_job(
        all_tools_app, structures):
    """``extract_top_n_sequences`` without a job behaves as it always did."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}},
    ])

    assert extract_top_n_sequences(src.result, 5) == []
    assert structures.calls == {"input": [], "output": []}


def test_the_nanobody_arm_offers_the_hubs_own_nanobody_designers(
        all_tools_app):
    """``shared/tool_chooser.py::_FACTS`` is what says which tools make a
    nanobody; this list must not invent a different answer."""
    from shared import chains
    from shared.tool_chooser import _FACTS

    for slug in chains.NANOBODY_DESIGNERS:
        assert "nanobody" in _FACTS[slug].shapes, slug
    assert "pxdesign" not in chains.NANOBODY_DESIGNERS


def test_the_nanobody_note_does_not_claim_a_finished_run(all_tools_app):
    """Copy guard: the arm is new and unexercised in production, so the
    note may describe what the step does and must not report a result."""
    from shared.chains import SHAPE_NOTES

    note = SHAPE_NOTES["nanobody"].lower()
    assert "scores a single-domain binder" in note
    for claimed in ("validated", "proven", "has run", "customers have"):
        assert claimed not in note


# --- the three defects round one found ----------------------------------


def test_a_sequenceless_rows_score_joins_back_to_its_design(
        all_tools_app, structures):
    """The cofolds the fallback spawns must be showable.

    The join key is rank plus the pdb_key stem and never held the sequence,
    but it was BUILT by asking the row for its sequence, so an rfantibody or
    boltzgen row got no key: its folds were spawned, billed, and could never
    be matched back to the design they scored.
    """
    from shared.refold import extract_top_n_sequences
    from shared.refold_scores import design_key

    structures.store["src-12345678/designs/d1.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    row = {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}}
    src = _src("rfantibody", [row])

    spawned = extract_top_n_sequences(src.result, 5, job=src)

    assert [s.fasta_header for s in spawned] == ["rank1_d1"]
    assert design_key(row, 0) == "rank1_d1"


def test_the_boltzgen_nanobody_button_asks_for_a_nanobody(all_tools_app):
    """``tools/boltzgen/__init__.py::validate`` defaults the protocol to
    ``protein-anything`` and the binder length to 50-100 aa, so a campaign
    form that names neither would bill a nanobody customer for
    mini-proteins."""
    from tools.boltzgen import ALLOWED_PROTOCOLS

    from shared.chains import designers_for_shape

    flask_app, _slugs = all_tools_app
    with flask_app.app_context():
        cards = {d["slug"]: d for d in designers_for_shape("nanobody")}

    fields = cards["boltzgen"]["fields"]
    assert fields["protocol"] == "nanobody-anything"
    assert fields["protocol"] in ALLOWED_PROTOCOLS
    assert int(fields["binder_length_min"]) >= 110
    assert int(fields["binder_length_max"]) <= 130


def test_the_shape_fields_reach_the_submitted_form(all_tools_app, monkeypatch):
    """A field that never renders decides nothing."""
    import blueprints.chains as C

    flask_app, _slugs = all_tools_app
    handoff = SimpleNamespace(
        id="h-1", target_chain="A", hotspot_residues=[33, 34],
        storage_path="x.pdb",
    )
    monkeypatch.setattr(C, "get_handoff", lambda *a, **k: handoff)
    monkeypatch.setattr(
        C, "load_user_context", lambda: SimpleNamespace(user_id="u-1"),
    )
    client = flask_app.test_client()
    with client.session_transaction() as sess:
        sess["user_email"] = "a@b.c"
    page = client.get("/binder-campaign?handoff=h-1").get_data(as_text=True)

    assert 'name="protocol" value="nanobody-anything"' in page
    assert 'name="binder_length_min" value="110"' in page


def test_the_structure_fallback_gives_up_instead_of_reading_every_row(
        all_tools_app, structures):
    """A run of a thousand designs whose rows never resolve must not make a
    thousand blocking Storage reads inside one request."""
    from shared.refold import extract_top_n_sequences

    rows = []
    for i in range(1, 51):
        # Every design is the target alone, so no chain is ever left over.
        structures.store[f"src-12345678/designs/d{i}.pdb"] = _pdb(
            {"T": _TARGET_SEQ},
        )
        rows.append({"rank": i, "pdb_key": f"designs/d{i}.pdb", "scores": {}})
    src = _src("rfantibody", rows)

    assert extract_top_n_sequences(src.result, 5, job=src) == []
    # 2n reads, not one per row: the budget is Storage reads, so a row with
    # an inline structure never spends it.
    assert len(structures.calls["output"]) == 10


def test_rows_that_resolve_are_still_found_after_an_early_miss(
        all_tools_app, structures):
    """The bound must not stop a run whose first rows simply fail."""
    from shared.refold import extract_top_n_sequences

    structures.store["src-12345678/designs/d1.pdb"] = _pdb({"T": _TARGET_SEQ})
    structures.store["src-12345678/designs/d2.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    src = _src("rfantibody", [
        {"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}},
        {"rank": 2, "pdb_key": "designs/d2.pdb", "scores": {}},
    ])

    seqs = extract_top_n_sequences(src.result, 5, job=src)

    assert [s.fasta_header for s in seqs] == ["rank2_d2"]


def test_a_bad_leading_design_does_not_cancel_the_whole_scoring_step(
        all_tools_app, structures):
    """Round two: a budget of n attempts meant one unresolvable design
    ahead of good ones left the run with no folds at all and no error."""
    from shared.refold import extract_top_n_sequences

    rows = []
    for i in range(1, 4):
        # The target alone: nothing is left over, so these never resolve.
        structures.store[f"src-12345678/designs/bad{i}.pdb"] = _pdb(
            {"T": _TARGET_SEQ},
        )
        rows.append({"rank": i, "pdb_key": f"designs/bad{i}.pdb", "scores": {}})
    structures.store["src-12345678/designs/good.pdb"] = _pdb(
        {"T": _TARGET_SEQ, "H": _BINDER_SEQ},
    )
    rows.append({"rank": 4, "pdb_key": "designs/good.pdb", "scores": {}})
    src = _src("rfantibody", rows)

    seqs = extract_top_n_sequences(src.result, 2, job=src)

    assert [s.fasta_header for s in seqs] == ["rank4_good"]


# --- the progress line while the campaign is moving ----------------------


def test_the_page_shows_the_design_count_while_the_run_is_going(
        all_tools_app, monkeypatch):
    """The gap Leo found on the first paid run: the page said only "No
    designs have arrived yet" for the whole design half."""
    flask_app, _slugs = all_tools_app
    job = _job(
        status="running",
        result={"designs": []},
        inputs={"_progress": {"designs_total": 8, "designs_completed": 2}},
    )

    page = _render_run_page(flask_app, monkeypatch, job, {}).get_data(as_text=True)

    assert "2/8 designs" in page
    assert "<progress" in page
    assert "The design run is running" in page


def test_a_designer_that_writes_no_progress_gets_no_bar(
        all_tools_app, monkeypatch):
    """A run with no heartbeat yet must read as "running" and not as a stuck
    empty bar.

    Do NOT infer from ``tools/`` which designers have one: the heartbeat is
    written by the webhook handler
    (``webhooks/modal.py::_hb_merge_inputs`` sets ``inputs._progress``), not
    by the tool package, so a designer whose own directory never mentions
    ``designs_total`` still gets a bar. This docstring claimed the opposite
    and the 12-14 rfantibody run disproved it on screen, showing "0/4
    designs". What is still true, and all this test needs, is that the page
    renders before any heartbeat has landed."""
    flask_app, _slugs = all_tools_app
    job = _job(status="running", result={"designs": []})

    resp = _render_run_page(flask_app, monkeypatch, job, {})
    page = resp.get_data(as_text=True)

    assert resp.status_code == 200
    assert "The design run is running" in page
    assert "<progress" not in page
    assert "0/0" not in page
    assert "designs" in page  # the page still rendered its own sections


def test_the_page_counts_the_folds_while_they_run(all_tools_app, monkeypatch):
    from shared.refold_scores import design_key

    flask_app, _slugs = all_tools_app
    keys = [design_key(c, i) for i, c in enumerate(_RESULT["designs"])]
    scores = {
        keys[0]: {"state": "succeeded", "iptm": 0.41, "job_id": "f1"},
        keys[1]: {"state": "running", "iptm": None, "job_id": "f2"},
    }

    page = _render_run_page(
        flask_app, monkeypatch, _job(result=_RESULT), scores,
    ).get_data(as_text=True)

    assert "1 of 2 scoring folds have come back." in page


def test_a_failed_fold_is_still_one_of_the_folds_counted(
        all_tools_app, monkeypatch):
    """Round two: the count was scored plus running, so a fold that failed
    was in neither term and the panel contradicted the table beneath it."""
    from shared.refold_scores import design_key

    flask_app, _slugs = all_tools_app
    keys = [design_key(c, i) for i, c in enumerate(_RESULT["designs"])]
    scores = {
        keys[0]: {"state": "failed", "iptm": None, "job_id": "f1"},
        keys[1]: {"state": "running", "iptm": None, "job_id": "f2"},
    }

    page = _render_run_page(
        flask_app, monkeypatch, _job(result=_RESULT), scores,
    ).get_data(as_text=True)

    assert "1 of 2 scoring folds have come back." in page


def test_the_page_keeps_refreshing_while_the_folds_are_being_started(
        all_tools_app, monkeypatch):
    """Round two: the spawn runs after the terminal write, so a succeeded run
    with no fold row yet had nothing moving -- and that is the state whose own
    panel tells the reader to reload."""
    from datetime import datetime, timedelta, timezone

    flask_app, _slugs = all_tools_app
    now = datetime.now(timezone.utc)
    fresh = _job(result=_RESULT)
    fresh.completed_at = (now - timedelta(seconds=5)).isoformat()
    stale = _job(result=_RESULT)
    stale.completed_at = (now - timedelta(hours=2)).isoformat()

    just_done = _render_run_page(
        flask_app, monkeypatch, fresh, {},
    ).get_data(as_text=True)
    long_done = _render_run_page(
        flask_app, monkeypatch, stale, {},
    ).get_data(as_text=True)

    assert "http-equiv=\"refresh\"" in just_done
    assert "scoring folds are being started" in just_done
    # A campaign whose scoring never started must not refresh for ever.
    assert "http-equiv=\"refresh\"" not in long_done
    assert "Top up your wallet" in long_done


def test_a_finished_campaign_stops_refreshing_itself(all_tools_app, monkeypatch):
    """The refresh is the only moving part added here, so the page that no
    longer has anything to wait for must not declare one."""
    from shared.refold_scores import design_key

    flask_app, _slugs = all_tools_app
    keys = [design_key(c, i) for i, c in enumerate(_RESULT["designs"])]
    scores = {
        k: {"state": "succeeded", "iptm": 0.5, "job_id": f"f{i}"}
        for i, k in enumerate(keys)
    }

    done = _render_run_page(
        flask_app, monkeypatch, _job(result=_RESULT), scores,
    ).get_data(as_text=True)
    moving = _render_run_page(
        flask_app, monkeypatch, _job(status="running", result={"designs": []}), {},
    ).get_data(as_text=True)

    assert "http-equiv=\"refresh\"" not in done
    assert "http-equiv=\"refresh\"" in moving


def test_the_progress_helper_returns_none_for_every_unrenderable_case(all_tools_app):
    """``design_progress`` is the clamp the jobs table used inline. A
    terminal job, a heartbeat that is not a dict and a non-positive total all
    have to come back None, because the template renders a bar for anything
    that is not None."""
    from blueprints.jobs import design_progress

    def j(status, prog):
        return SimpleNamespace(status=status, inputs={"_progress": prog})

    assert design_progress(j("running", {"designs_total": 4, "designs_completed": 9})) == {
        "done": 4, "total": 4,
    }
    assert design_progress(j("running", {"designs_total": 4})) == {"done": 0, "total": 4}
    assert design_progress(j("succeeded", {"designs_total": 4, "designs_completed": 1})) is None
    assert design_progress(j("running", {"designs_total": 0})) is None
    assert design_progress(j("running", {"designs_total": "many"})) is None
    assert design_progress(j("running", "2/8")) is None
    assert design_progress(SimpleNamespace(status="running", inputs=None)) is None
