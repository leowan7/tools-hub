"""Pins for the removal of the retired Workspace product.

The wallet is the only money path. A run row that still carries the old
``inputs._workspace`` key must settle exactly like one that does not, a tool
form must render and submit with no workspace inputs, a signed-in page must
carry no workspace count, and the old public URLs must still redirect.
"""

from __future__ import annotations

import importlib.util
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import template_rendered

pytestmark = pytest.mark.usefixtures("isolate_supabase")

_VALID_FASTA = (
    ">ubiquitin\n"
    "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
)


@pytest.fixture
def flask_app(monkeypatch):
    monkeypatch.setenv("FLAG_TOOL_COLABFOLD", "on")
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")

    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    return app


def _login(client, email="user@example.com"):
    with client.session_transaction() as sess:
        sess["user_email"] = email


def _patched_user(monkeypatch):
    monkeypatch.setattr(
        "blueprints.tools.load_user_context",
        lambda: SimpleNamespace(
            user_id="u-test-1", tier="free", balance=100,
            email="user@example.com",
        ),
    )


def test_the_workspace_modules_are_gone():
    assert importlib.util.find_spec("shared.workspaces") is None
    assert importlib.util.find_spec("billing.tiers") is None


# ---------------------------------------------------------------------------
# Job completion: the wallet settle is the only charge.
# ---------------------------------------------------------------------------


def _complete(monkeypatch, *, inputs, terminal_status, error=None, result=None):
    """Drive the real ``complete_job`` and return the wallet calls it made."""
    from shared import jobs as jobs_mod
    from shared import wallet as wallet_mod

    row = {
        "id": "job-1",
        "user_id": "u-1",
        "tool": "esmfold",
        "preset": "standard",
        "status": "running",
        "job_token": "t" * 64,
        "inputs": inputs,
    }

    def _cas(job_id, payload, *, allowed_current):
        if row["status"] not in allowed_current:
            return False
        row.update(payload)
        return True

    monkeypatch.setattr(jobs_mod, "_cas_update", _cas)
    monkeypatch.setattr(
        jobs_mod, "get_job", lambda jid, **kw: jobs_mod.ToolJob.from_row(row)
    )
    monkeypatch.setattr(jobs_mod, "_send_completion_email", lambda job: None)

    calls: list[tuple] = []
    monkeypatch.setattr(
        wallet_mod,
        "release_hold",
        lambda *a, **kw: calls.append(("release_hold", a, kw)) or True,
    )
    monkeypatch.setattr(
        wallet_mod,
        "settle_hold",
        lambda *a, **kw: calls.append(("settle_hold", a, kw)) or True,
    )

    jobs_mod.complete_job(
        "job-1",
        terminal_status=terminal_status,
        result=result,
        error=error,
        gpu_seconds_used=120,
    )
    return calls


_WALLET = {"_wallet": {"hold_tx_id": "tx-hold"}, "sequence": "MKT"}
_LEGACY = {**_WALLET, "_workspace": {"target_pdb_id": "1ABC", "workspace_id": "ws-1"}}


def test_a_completed_paid_job_settles_the_wallet_hold_once(monkeypatch):
    calls = _complete(monkeypatch, inputs=dict(_WALLET), terminal_status="succeeded",
                      result={"candidates": [{"rank": 1}]})
    assert [c[0] for c in calls] == ["settle_hold"], calls
    _, args, kwargs = calls[0]
    assert args == ("tx-hold",)
    assert kwargs["gpu_seconds"] == 120.0
    assert kwargs["params"] == {"sequence": "MKT"}


def test_a_refunded_job_releases_the_wallet_hold(monkeypatch):
    calls = _complete(
        monkeypatch,
        inputs=dict(_WALLET),
        terminal_status="failed",
        error={"bucket": "infra", "detail": "container crashed"},
    )
    assert [c[0] for c in calls] == ["release_hold"], calls
    assert calls[0][1] == ("tx-hold",)


@pytest.mark.parametrize(
    ("terminal_status", "extra"),
    [
        ("succeeded", {"result": {"candidates": [{"rank": 1}]}}),
        ("failed", {"error": {"bucket": "infra", "detail": "container crashed"}}),
    ],
)
def test_an_old_row_with_a_workspace_key_settles_like_any_other(
    monkeypatch, terminal_status, extra
):
    plain = _complete(
        monkeypatch, inputs=dict(_WALLET), terminal_status=terminal_status, **extra
    )
    legacy = _complete(
        monkeypatch, inputs=dict(_LEGACY), terminal_status=terminal_status, **extra
    )
    assert plain and legacy == plain


def test_create_job_takes_no_workspace_arguments():
    import inspect

    from shared.jobs import create_job

    params = inspect.signature(create_job).parameters
    assert "workspace_id" not in params and "target_pdb_id" not in params


# ---------------------------------------------------------------------------
# Tool form: no hidden workspace inputs, and a submit ignores stale ones.
# ---------------------------------------------------------------------------


def test_tool_form_renders_no_workspace_inputs(flask_app, monkeypatch):
    _patched_user(monkeypatch)
    client = flask_app.test_client()
    _login(client)
    resp = client.get(
        "/tools/colabfold?workspace_id=ws-abc&target_pdb_id=path/to/x.pdb"
    )
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'name="workspace_id"' not in body
    assert 'name="target_pdb_id"' not in body


@pytest.mark.parametrize(
    "stale_fields",
    [{}, {"workspace_id": "ws-stale", "target_pdb_id": "path/to/x.pdb"}],
    ids=["plain", "stale-workspace-fields"],
)
def test_tool_form_submits_as_a_wallet_run(flask_app, monkeypatch, stale_fields):
    _patched_user(monkeypatch)
    create_job_mock = MagicMock(
        return_value=SimpleNamespace(id="job-x", job_token="t" * 64, status="pending")
    )
    with patch("blueprints.tools.create_job", create_job_mock), patch(
        "gpu.modal_client.ModalClient.submit",
        MagicMock(return_value={"function_call_id": "fc-x"}),
    ), patch("blueprints.tools.set_modal_call"):
        client = flask_app.test_client()
        _login(client)
        resp = client.post(
            "/tools/colabfold/submit",
            data={"preset": "standalone", "fasta_text": _VALID_FASTA, **stale_fields},
            follow_redirects=False,
        )

    assert "/workspaces" not in resp.headers.get("Location", "")
    create_job_mock.assert_called_once()
    kwargs = create_job_mock.call_args.kwargs
    assert "workspace_id" not in kwargs and "target_pdb_id" not in kwargs
    assert "_workspace" not in kwargs["inputs"]
    assert "workspace_id" not in kwargs["inputs"]


# ---------------------------------------------------------------------------
# Signed-in page chrome: no workspace count.
# ---------------------------------------------------------------------------


def test_a_signed_in_page_carries_no_workspace_count(flask_app, monkeypatch):
    monkeypatch.setattr(
        "app.load_user_context",
        lambda: SimpleNamespace(
            user_id="00000000-0000-0000-0000-000000000001",
            tier="free",
            email="user@example.com",
        ),
    )

    contexts: list[dict] = []

    def _record(sender, template, context, **extra):
        contexts.append(context)

    client = flask_app.test_client()
    _login(client)
    with template_rendered.connected_to(_record, flask_app):
        resp = client.get("/pricing")

    assert resp.status_code == 200
    assert contexts, "the page rendered no template"
    assert contexts[0]["ranomics_user_id"] == "00000000-0000-0000-0000-000000000001"
    assert all("active_workspaces_count" not in c for c in contexts)


# ---------------------------------------------------------------------------
# Old public URLs still redirect.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "lands_on"),
    [
        ("get", "/billing/checkout", "/pricing"),
        ("get", "/workspaces", "/account"),
        ("get", "/workspaces/new", "/pricing"),
        ("post", "/workspaces/new", "/pricing"),
        ("get", "/workspaces/ws-123", "/account"),
    ],
)
def test_retired_workspace_urls_still_redirect(flask_app, method, path, lands_on):
    flask_app.config["WTF_CSRF_ENABLED"] = False
    client = flask_app.test_client()
    _login(client)
    resp = getattr(client, method)(path, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(lands_on)
