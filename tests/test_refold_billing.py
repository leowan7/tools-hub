"""A refold is billed like a form-submitted run of the same tool.

``_spawn_refold_job`` used to create the job with no ``inputs._wallet``, so
shared/jobs.py::_settle_wallet_hold_for_completed_job returned early and a
finished refold charged nothing.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from shared.wallet import PreflightResult

pytestmark = pytest.mark.usefixtures("isolate_supabase")


def _preflight(allow=True, balance="5"):
    return PreflightResult(
        allow=allow, reason="ok" if allow else "insufficient_balance",
        estimated_cost_usd=Decimal("0.2"), balance_usd=Decimal(balance),
        deficit_usd=Decimal("0"), hard_cap_usd=Decimal("10"),
    )


@pytest.fixture
def spawn(monkeypatch):
    """Run ``_spawn_refold_job`` against a faked wallet, DB and Modal."""
    import blueprints.jobs as J
    import shared.wallet_guard as wg

    rec = {"created": [], "released": [], "submitted": 0}
    monkeypatch.setattr(wg, "estimated_cost_for_tool", lambda *a: Decimal("0.2"))
    monkeypatch.setattr(wg, "cushioned_hold_usd", lambda *a: Decimal("0.3"))
    monkeypatch.setattr(wg, "wallet_preflight", lambda *a: _preflight())
    monkeypatch.setattr(wg, "open_live_run", lambda *a: "anchor-1")
    monkeypatch.setattr(wg, "wallet_reserve_hold", lambda *a: "hold-1")
    monkeypatch.setattr(J, "presigned_input_url", lambda *a, **k: "https://signed")
    monkeypatch.setattr(J, "url_for", lambda *a, **k: "http://hook")
    monkeypatch.setattr(J, "set_modal_call", lambda *a: True)
    monkeypatch.setattr(J, "mark_failed", lambda *a, **k: True)
    monkeypatch.setattr(
        J, "wallet_release_hold",
        lambda hold, reason=None: rec["released"].append(hold) or True,
    )
    monkeypatch.setattr(J, "create_job", lambda **k: rec["created"].append(k)
                        or SimpleNamespace(id="new-1", job_token="tok"))

    def submit(*a, **k):
        rec["submitted"] += 1
        if rec.get("modal_down"):
            raise RuntimeError("modal down")
        return {"function_call_id": "fc-1"}

    monkeypatch.setattr(J, "current_app", SimpleNamespace(
        modal_client=SimpleNamespace(submit=submit)))

    def run(dest_tool):
        from tools import base as tool_base
        import app  # noqa: F401  registers the adapters
        src = SimpleNamespace(
            id="src-12345678", tool="rfdiffusion", target_id=None,
            inputs={"_pdb_storage_path": "u/x.pdb", "target_chain": "A"},
        )
        seq = SimpleNamespace(fasta_header="d1", sequence="ACDEFGHIK", rank=1)
        return J._spawn_refold_job(
            "u-1", tool_base.get(dest_tool),
            dest_tool, seq, src, "validation-of-src",
        )

    rec["run"] = run
    return rec


def test_a_boltz2_refold_opens_a_live_anchor(spawn):
    assert spawn["run"]("boltz2") == "new-1"
    wallet = spawn["created"][0]["inputs"]["_wallet"]
    assert wallet["hold_tx_id"] == "anchor-1"
    assert wallet["live"] is True
    assert wallet["tool_slug"] == "boltz2"


def test_an_esmfold_refold_takes_a_cushioned_hold(spawn):
    assert spawn["run"]("esmfold") == "new-1"
    wallet = spawn["created"][0]["inputs"]["_wallet"]
    assert wallet["hold_tx_id"] == "hold-1"
    assert "live" not in wallet


def test_a_refused_wallet_spawns_nothing(spawn, monkeypatch):
    import shared.wallet_guard as wg
    monkeypatch.setattr(wg, "wallet_preflight",
                        lambda *a: _preflight(allow=False, balance="0"))
    assert spawn["run"]("boltz2") is None
    assert spawn["created"] == [] and spawn["submitted"] == 0


def test_a_failed_submit_refunds_the_hold(spawn):
    spawn["modal_down"] = True
    assert spawn["run"]("boltz2") is None
    assert spawn["released"] == ["anchor-1"]


def test_a_refold_that_fails_on_our_side_is_refunded(monkeypatch):
    """The settle path closes a failed live refold at $0."""
    import shared.jobs as jobs
    import shared.wallet as wallet

    calls = []
    monkeypatch.setattr(wallet, "settle_live_run",
                        lambda *a, **k: calls.append((a, k)) or {})
    job = SimpleNamespace(
        id="j", tool="boltz2", status="failed", failure_class="tool_error",
        gpu_seconds_used=90, result=None, error={"bucket": "pipeline"},
        inputs={"_wallet": {"hold_tx_id": "anchor-1", "live": True,
                            "tool_slug": "boltz2"}},
    )
    jobs._settle_wallet_hold_for_completed_job(job)
    assert len(calls) == 1
    assert calls[0][0][0] == "anchor-1"
    assert calls[0][1]["refund"] is True


def test_the_refold_button_asks_before_it_spawns(monkeypatch):
    """A POST without ``confirm=1`` renders the confirmation and spawns nothing."""
    import blueprints.jobs as J
    from app import create_app

    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    flask_app = create_app()
    flask_app.config["TESTING"] = True
    client = flask_app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-1"
        sess["user_email"] = "u@example.com"

    src = SimpleNamespace(
        id="src-12345678", tool="rfdiffusion", status="succeeded",
        target_id=None, inputs={"_pdb_storage_path": "u/x.pdb"},
        result={"candidates": [{"rank": 1, "pdb_key": "designs/d1.pdb",
                                "sequence": "ACDEFGHIK"}]},
    )
    spawned = []
    monkeypatch.setattr(J, "load_user_context",
                        lambda: SimpleNamespace(user_id="u-1"))
    monkeypatch.setattr(J, "get_job", lambda *a, **k: src)
    monkeypatch.setattr(J, "tool_enabled", lambda *a: True)
    monkeypatch.setattr(J, "_spawn_refold_job",
                        lambda *a, **k: spawned.append(a) or "new-1")
    monkeypatch.setattr("shared.wallet_guard.refold_gate", lambda *a: None)
    monkeypatch.setattr("shared.wallet.get_or_create_wallet",
                        lambda _u: {"balance_usd": "4.50"})

    resp = client.post("/jobs/src-12345678/refold",
                       data={"dest_tool": "boltz2", "n": "5"})
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Re-fold 1 design with Boltz-2?" in body
    assert 'name="confirm" value="1"' in body
    assert spawned == []

    resp = client.post("/jobs/src-12345678/refold",
                       data={"dest_tool": "boltz2", "n": "5", "confirm": "1"})
    assert resp.status_code == 302
    assert len(spawned) == 1

    # Every fold's hold refused after confirming: the top-up page, not a
    # silent redirect.
    tried = []
    monkeypatch.setattr(J, "_spawn_refold_job",
                        lambda *a, **k: tried.append(a) and None)
    # Passes before the spawn loop, refuses once it has run.
    monkeypatch.setattr("shared.wallet_guard.refold_gate",
                        lambda *a: ("TOP UP", 402) if tried else None)
    resp = client.post("/jobs/src-12345678/refold",
                       data={"dest_tool": "esmfold", "n": "5", "confirm": "1"})
    assert resp.status_code == 402


def test_a_still_running_campaign_is_told_the_list_can_change(monkeypatch):
    """The confirmed POST picks the top designs again
    (blueprints/campaigns.py::compute_campaign_refold), so the page says so
    only while more designs can still arrive."""
    import blueprints.campaigns as C
    import shared.compute_campaigns as cc
    from app import create_app

    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    flask_app = create_app()
    flask_app.config["TESTING"] = True
    client = flask_app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-1"
        sess["user_email"] = "u@example.com"

    campaign = SimpleNamespace(id="camp-1234", tool="rfdiffusion",
                               status="running", target_storage_path=None)
    monkeypatch.setattr(C, "load_user_context",
                        lambda: SimpleNamespace(user_id="u-1"))
    monkeypatch.setattr(cc, "get_campaign", lambda *a, **k: campaign)
    monkeypatch.setattr(cc, "aggregate_campaign_candidates", lambda *a, **k: {
        "candidates": [{"rank": 1, "pdb_key": "designs/d1.pdb",
                        "sequence": "ACDEFGHIK", "_source_job_id": "j-1"}]})
    monkeypatch.setattr("shared.jobs.get_job",
                        lambda *a, **k: SimpleNamespace(id="j-1"))
    monkeypatch.setattr("shared.feature_flags.tool_enabled", lambda *a: True)
    monkeypatch.setattr("shared.wallet_guard.refold_gate", lambda *a: None)
    monkeypatch.setattr("shared.wallet.get_or_create_wallet",
                        lambda _u: {"balance_usd": "4.50"})

    sentence = "This run is still producing designs."
    post = lambda: client.post(  # noqa: E731
        "/campaigns/camp-1234/refold", data={"dest_tool": "esmfold", "n": "5"},
    ).get_data(as_text=True)
    assert sentence in post()
    campaign.status = "completed"
    body = post()
    assert "Re-fold 1 design with" in body
    assert sentence not in body
