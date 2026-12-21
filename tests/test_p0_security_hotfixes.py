"""Regression tests for P0/P1 security, billing, Scout, and cron hotfixes."""

from __future__ import annotations

import base64
import json
import pathlib
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Wallet fail-closed guard + concurrent creation + non-finite validation
# ---------------------------------------------------------------------------


def test_create_wallet_recovers_from_concurrent_insert(monkeypatch):
    from shared import wallet

    existing_row = {
        "user_id": "u-race",
        "balance_usd": "0.0000",
        "auto_reload_enabled": False,
    }

    class _Table:
        def insert(self, _payload):
            return self

        def execute(self):
            raise RuntimeError("duplicate key value violates unique constraint")

    class _Client:
        def table(self, _name):
            return _Table()

    welcome_calls = []
    fake_client = _Client()
    monkeypatch.setattr(wallet, "get_service_client", lambda: fake_client)
    monkeypatch.setattr(wallet, "_wallet", lambda _uid: existing_row)
    monkeypatch.setattr(
        wallet,
        "_send_email_safe",
        lambda *a, **kw: welcome_calls.append((a, kw)),
    )

    row = wallet._create_wallet(fake_client, "u-race")
    assert row == existing_row
    assert welcome_calls == []


def test_requires_wallet_fails_closed_when_service_client_present(monkeypatch):
    from flask import Flask
    from shared import wallet_guard

    app = Flask(__name__)
    app.secret_key = "test-secret"

    @app.route("/run", methods=["POST"])
    @wallet_guard.requires_wallet(tool_slug="mpnn")
    def run():
        return "SHOULD NOT RUN", 200

    monkeypatch.setattr("shared.credits.get_service_client", lambda: object())
    monkeypatch.setattr(
        wallet_guard,
        "get_or_create_wallet",
        lambda _uid: (_ for _ in ()).throw(RuntimeError("supabase down")),
    )

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-1"
    resp = client.post("/run")
    assert resp.status_code == 503


@pytest.mark.parametrize(
    "bad_value",
    [True, False, "NaN", "Infinity", "-Infinity", float("nan"), float("inf"), "1e30"],
)
def test_checkout_coerce_amount_rejects_non_finite_and_bool(bad_value):
    from billing.checkout import _coerce_amount

    assert _coerce_amount(bad_value) is None


def test_wallet_checkout_and_auto_reload_reject_nan_and_huge_caps(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    monkeypatch.setattr(
        "blueprints.wallet.get_or_create_wallet",
        lambda uid: {"user_id": uid, "balance_usd": Decimal("10")},
    )
    monkeypatch.setattr("shared.credits.get_service_client", lambda: None)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-wallet"
        sess["user_email"] = "u@lab.org"
        sess["_csrf_token"] = "tok123"

    # Non-finite checkout amount must redirect with error, not 500.
    r1 = client.post(
        "/account/wallet/checkout",
        data={"amount_usd": "NaN", "_csrf": "tok123"},
    )
    assert r1.status_code == 302
    assert "topup_error=" in (r1.headers.get("Location") or "")

    written = []

    class _WTable:
        def update(self, data):
            written.append(data)
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(data=[])

    class _WClient:
        def table(self, _name):
            return _WTable()

    monkeypatch.setattr("shared.credits.get_service_client", lambda: _WClient())
    monkeypatch.setattr(
        "blueprints.wallet.load_user_context",
        lambda: SimpleNamespace(user_id="u-wallet", email="u@lab.org"),
    )

    # Auto-reload with non-finite or over-ceiling cap must clamp to safe bounds.
    r = client.post(
        "/account/wallet/auto-reload",
        data={
            "enabled": "1",
            "threshold_usd": "NaN",
            "amount_usd": "999999",
            "monthly_cap_usd": "999999",
            "_csrf": "tok123",
        },
    )
    assert r.status_code == 302
    assert len(written) == 1
    assert written[0]["auto_reload_threshold_usd"] == 10.0
    assert written[0]["auto_reload_amount_usd"] == 10000.0
    assert written[0]["auto_reload_monthly_cap_usd"] == 50000.0


# ---------------------------------------------------------------------------
# 2. Content-Disposition sanitization in job_candidate_pdb
# ---------------------------------------------------------------------------


def test_job_candidate_pdb_sanitizes_content_disposition(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    evil_name = 'ok.pdb"; filename*=UTF-8\'\'evil.exe'
    pdb_bytes = b"ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00 20.00           C\nEND\n"
    fake_job = SimpleNamespace(
        id="job-1",
        user_id="u-1",
        tool="rfdiffusion",
        status="succeeded",
        result={
            "candidates": [
                {
                    "rank": 1,
                    "pdb_key": f"designs/{evil_name}",
                    "pdb_content_b64": base64.b64encode(pdb_bytes).decode("ascii"),
                }
            ]
        },
    )
    monkeypatch.setattr(
        "blueprints.jobs.load_user_context",
        lambda: SimpleNamespace(user_id="u-1", email="u@lab.org"),
    )
    monkeypatch.setattr("blueprints.jobs.get_job", lambda jid, user_id=None: fake_job)
    monkeypatch.setattr("blueprints.jobs.output_exists", lambda **_kw: False)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-1"
        sess["user_email"] = "u@lab.org"

    resp = client.get(f"/api/jobs/job-1/pdb/{evil_name}")
    assert resp.status_code == 200
    cd = resp.headers.get("Content-Disposition") or ""
    assert "filename*=" not in cd
    assert "; filename" not in cd.split("filename=", 1)[1]
    assert "\r" not in cd and "\n" not in cd


# ---------------------------------------------------------------------------
# 3. Email: no notes_internal leak, HTML escaping, plain-text body
# ---------------------------------------------------------------------------


def test_campaign_status_email_never_leaks_internal_notes_and_escapes_html(monkeypatch):
    from shared import email as email_mod

    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    captured = {}

    def _fake_post(url, json=None, headers=None, timeout=None):
        captured["payload"] = json
        return SimpleNamespace(status_code=200, text="ok", json=lambda: {"id": "e1"})

    monkeypatch.setattr(email_mod.requests, "post", _fake_post)

    campaign = SimpleNamespace(
        id="camp-1",
        user_id="u-1",
        status="completed",
        target_name="<script>alert(1)</script>Target",
        lab_type="spr",
        notes_internal="CONFIDENTIAL MARGIN 65% DO NOT SHARE",
        notes_customer="Batch <img src=x onerror=1> ready",
    )
    email_mod.send_campaign_status_email(
        campaign=campaign,
        user_email="buyer@lab.org",
        prev_status="in_progress",
    )
    payload = captured["payload"]
    assert "CONFIDENTIAL MARGIN" not in payload["html"]
    assert "CONFIDENTIAL MARGIN" not in payload["text"]
    assert "<script>" not in payload["html"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in payload["html"]
    assert "<img src=x" not in payload["html"]
    assert "&lt;img src=x onerror=1&gt;" in payload["html"]
    # Plain-text part must not be raw HTML markup.
    assert "<!doctype" not in payload["text"].lower()
    assert "<div" not in payload["text"].lower()
    assert "Batch <img src=x onerror=1> ready" in payload["text"]


# ---------------------------------------------------------------------------
# 4. /api/track allowlist + props bounds
# ---------------------------------------------------------------------------


def test_api_track_blocks_server_events_and_bounds_props(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    recorded = []
    monkeypatch.setattr(
        "shared.events.log_event",
        lambda *a, **kw: recorded.append((a, kw)),
    )

    client = app.test_client()

    # Disallowed server-only / staff events must be dropped (never logged).
    for forbidden in ("staff_action:refund", "login", "signup_completed", "signup_failed", "arbitrary_event"):
        r = client.post("/api/track", json={"event_type": forbidden, "props": {}})
        assert r.status_code == 204
    assert recorded == []

    # Allowlisted event succeeds with bounded scalar props only.
    big_props = {f"k{i}": "x" * 500 for i in range(25)}
    big_props["nested"] = {"evil": [1, 2, 3]}
    r_ok = client.post(
        "/api/track",
        json={"event_type": "pricing_view", "path": "/" + "a" * 800, "props": big_props},
    )
    assert r_ok.status_code == 204
    assert len(recorded) == 1
    _args, kwargs = recorded[0]
    assert len(kwargs["path"]) == 512
    assert len(kwargs["props"]) <= 16
    assert "nested" not in kwargs["props"]
    assert all(len(v) <= 256 for v in kwargs["props"].values())


# ---------------------------------------------------------------------------
# 5. Webhooks, uploads, CSRF non-ASCII safety, and security headers
# ---------------------------------------------------------------------------


def test_non_ascii_csrf_and_webhook_tokens_return_403_not_500(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    monkeypatch.setenv("CSRF_PROTECT", "1")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    fake_job = SimpleNamespace(
        id="job-tok",
        status="running",
        tool="mpnn",
        user_id="u-1",
        job_token="valid-ascii-token",
    )
    monkeypatch.setattr("webhooks.modal.get_job", lambda _jid: fake_job)
    monkeypatch.setattr("webhooks.uploads.get_job", lambda _jid: fake_job)

    client = app.test_client()

    # Non-ASCII Modal callback token -> 403, not 500.
    r_modal = client.post("/webhooks/modal/job-tok/t\u00e9st", json={"status": "succeeded"})
    assert r_modal.status_code == 403

    # Non-ASCII upload-url token -> 403, not 500.
    r_up = client.post("/api/upload-urls/job-tok/t\u00e9st", json={"files": ["a.pdb"]})
    assert r_up.status_code == 403

    # Non-ASCII CSRF token -> 403, not 500.
    with client.session_transaction() as sess:
        sess["_csrf_token"] = "valid-csrf"
    r_csrf = client.post("/login", data={"email": "a@b.com", "_csrf": "t\u00e9st"})
    assert r_csrf.status_code == 403


def test_upload_urls_refuses_terminal_job(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    done_job = SimpleNamespace(
        id="job-done",
        status="succeeded",
        tool="mpnn",
        user_id="u-1",
        job_token="secret-tok",
    )
    monkeypatch.setattr("webhooks.uploads.get_job", lambda _jid: done_job)

    client = app.test_client()
    r = client.post("/api/upload-urls/job-done/secret-tok", json={"files": ["a.pdb"]})
    assert r.status_code == 409


def test_heartbeat_ignores_terminal_jobs_and_bounds_fields(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    # Terminal job heartbeat must be ignored (no DB writes).
    writes = []
    monkeypatch.setattr(
        "webhooks.modal.get_job",
        lambda _jid: SimpleNamespace(
            id="j-term", status="succeeded", tool="mpnn", user_id="u-1", job_token="tok", inputs={},
        ),
    )
    monkeypatch.setattr(
        "webhooks.modal._append_heartbeat_state",
        lambda *a, **kw: writes.append((a, kw)),
    )
    client = app.test_client()
    r_term = client.post(
        "/webhooks/heartbeat",
        json={"job_id": "j-term", "stage": "hijack", "designs_completed": 1},
    )
    assert r_term.status_code == 200
    assert r_term.get_json() == {"status": "ignored", "reason": "already_terminal"}
    assert writes == []

    # Running job heartbeat must cap stage to 200 chars and clamp counts.
    monkeypatch.setattr(
        "webhooks.modal.get_job",
        lambda _jid: SimpleNamespace(
            id="j-run", status="running", tool="mpnn", user_id="u-1", job_token="tok", inputs={"_progress": {}},
            started_at=None,
        ),
    )
    r_run = client.post(
        "/webhooks/heartbeat",
        json={
            "job_id": "j-run",
            "stage": "S" * 500,
            "designs_completed": -5,
            "designs_total": 99_999_999,
        },
    )
    assert r_run.status_code == 200
    assert len(writes) == 1
    _args, kw = writes[0]
    assert len(kw["stage"]) == 200
    assert kw["designs_completed"] == 0
    assert kw["designs_total"] == 1_000_000


def test_security_headers_and_no_store_on_sensitive_routes(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()

    r = client.get("/health")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert r.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"

    r_reset = client.get("/reset-password")
    assert r_reset.headers.get("Cache-Control") == "no-store"


# ---------------------------------------------------------------------------
# 6. Templates: estimator allowlist + Scout DOM XSS escaping
# ---------------------------------------------------------------------------


def test_wallet_estimate_js_uses_allowlist_and_seq_guard():
    src = (REPO_ROOT / "templates" / "wallet" / "_partials.html").read_text(encoding="utf-8")
    assert "ESTIMATE_KEYS" in src
    assert "reqSeq" in src
    assert "key === 'target_pdb' || key === 'csrf_token'" not in src


def test_scout_feasibility_has_no_dynamic_innerhtml_sinks():
    src = (REPO_ROOT / "templates" / "scout" / "feasibility.html").read_text(encoding="utf-8")
    assert "barsHtml" not in src
    assert "listHtml" not in src
    assert "tr.innerHTML" not in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_scout_render_known_binders_escapes_xss_payloads(tmp_path):
    src = (REPO_ROOT / "templates" / "scout" / "index.html").read_text(encoding="utf-8")
    start = src.index("    function renderKnownBinders(binders, epitopes) {")
    end = src.index("    function showSpinner(", start + 1)
    block = src[start:end]

    script = tmp_path / "xss_check.cjs"
    script.write_text(
        block
        + """
const rows = [];
global.PATCH_COLORS = ['#c33'];
global.document = {
  getElementById(id) {
    if (id === 'known-binders-body') {
      return { innerHTML: '', appendChild(tr) { rows.push(tr.innerHTML); } };
    }
    return { textContent: '', hidden: true };
  },
  createElement() { return { innerHTML: '' }; },
};
renderKnownBinders([{
  pdb_id: '"><img src=x onerror=alert(1)>',
  binder_type: '<script>evil()</script>',
  species: '<svg onload=alert(2)>',
  resolution: 'not-a-number',
  affinity: '<b onmouseover=alert(3)>1nM</b>',
  contact_residues: [10],
  contact_chain: '<img src=y>',
}, {
  pdb_id: '1ABC',
  binder_type: 'Fab',
  species: 'human',
  resolution: 2.1,
  affinity: '5 nM',
  contact_residues: [],
  contact_unresolved: ['<img src=z onerror=alert(4)>'],
  contact_chain: 'A',
}], []);
process.stdout.write(JSON.stringify(rows));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    row_html, row_unresolved_html = json.loads(proc.stdout)
    # None of the injected tags or href breakouts may appear unescaped.
    for html_row in (row_html, row_unresolved_html):
        assert "<script>" not in html_row
        assert "<img " not in html_row
        assert "<svg " not in html_row
        assert "<b " not in html_row
    assert "NaN" not in row_html
    assert "N/A" in row_html
    assert 'href="https://www.rcsb.org/structure/%22%3E%3Cimg' in row_html
    assert "&lt;script&gt;evil()&lt;/script&gt;" in row_html
    assert "&lt;svg onload=alert(2)&gt;" in row_html
    assert "&lt;b onmouseover=alert(3)&gt;1nM&lt;/b&gt;" in row_html
    assert "(chain &lt;img src=y&gt;)" in row_html
    assert "&lt;img src=z onerror=alert(4)&gt;" in row_unresolved_html


# ---------------------------------------------------------------------------
# 7. Scout accessibility hemisphere orientation (-Z regression)
# ---------------------------------------------------------------------------


def test_hemisphere_directions_orient_toward_any_outward_normal():
    from scout.accessibility import _fibonacci_hemisphere

    origin = np.array([0.0, 0.0, 0.0])
    for outward in (
        np.array([0.0, 0.0, 1.0]),
        np.array([0.0, 0.0, -1.0]),
        np.array([1.0, 0.0, 0.0]),
        np.array([-1.0, 2.0, -3.0]),
    ):
        u = outward / np.linalg.norm(outward)
        dirs = _fibonacci_hemisphere(60, origin, u)
        assert dirs.shape == (60, 3)
        norms = np.linalg.norm(dirs, axis=1)
        assert np.allclose(norms, 1.0, atol=1e-6)
        dots = dirs @ u
        assert float(dots.min()) >= -1e-6
        assert float(dots.mean()) > 0.4


def test_score_approach_cone_is_rotation_invariant_for_minus_z():
    from scout.accessibility import score_approach_cone

    class _Atom:
        def __init__(self, xyz):
            self._xyz = np.asarray(xyz, dtype=float)

        def get_vector(self):
            return SimpleNamespace(get_array=lambda: self._xyz)

    class _Res:
        resname = "GLY"
        id = (" ", 1, " ")

        def __init__(self, xyz):
            self._atom = _Atom(xyz)

        def __contains__(self, key):
            return key == "CA"

        def __getitem__(self, key):
            if key == "CA":
                return self._atom
            raise KeyError(key)

        def get_atoms(self):
            return [self._atom]

    # Protein body at z=0, exposed epitope sitting on +Z vs -Z pole.
    body_plus = np.array([[x, y, 0.0] for x in (-6.0, 0.0, 6.0) for y in (-6.0, 0.0, 6.0)])
    patch_plus = [_Res([0.0, 0.0, 10.0])]
    coords_plus = np.vstack([body_plus, [[0.0, 0.0, 10.0]]])

    body_minus = -body_plus
    patch_minus = [_Res([0.0, 0.0, -10.0])]
    coords_minus = np.vstack([body_minus, [[0.0, 0.0, -10.0]]])

    score_plus = score_approach_cone(patch_plus, coords_plus)
    score_minus = score_approach_cone(patch_minus, coords_minus)
    assert score_plus > 0.9
    assert score_minus > 0.9
    assert score_minus == pytest.approx(score_plus, abs=1e-6)


# ---------------------------------------------------------------------------
# 8. Cron fixes: daily_digest datetime bug, purge batch size, reengagement
# ---------------------------------------------------------------------------


def test_daily_digest_includes_same_day_datetime_created_at(monkeypatch):
    import shared.credits
    from cron import daily_digest

    # Real GoTrue User.created_at is a datetime whose str() has a space (' '),
    # which previously sorted BEFORE window_start_iso's 'T' on the SAME UTC date.
    # Freeze clock to noon UTC and place the signup 6 hours after window_start
    # on that same UTC calendar date so lexical str() < isoformat() ALWAYS holds.
    frozen_now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    window_start = frozen_now - timedelta(hours=24)
    same_day_dt = datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)
    assert str(same_day_dt) < window_start.isoformat()

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now if tz is not None else frozen_now.replace(tzinfo=None)

    monkeypatch.setattr(daily_digest, "datetime", _FrozenDatetime)

    class _EmptyQ:
        def select(self, *_a, **_k): return self
        def gte(self, *_a, **_k): return self
        def lt(self, *_a, **_k): return self
        def eq(self, *_a, **_k): return self
        def in_(self, *_a, **_k): return self
        def order(self, *_a, **_k): return self
        def range(self, *_a, **_k): return self
        def execute(self): return SimpleNamespace(data=[])

    class _EmptyClient:
        def table(self, _name): return _EmptyQ()

    user_obj = SimpleNamespace(
        id="u-dt",
        email="scientist@biotech.com",
        created_at=same_day_dt,
        user_metadata={"abandoned_cart_email_sent_at": str(same_day_dt)},
    )
    monkeypatch.setattr(shared.credits, "get_service_client", lambda: _EmptyClient())
    monkeypatch.setattr(shared.credits, "list_all_auth_users", lambda _c: [user_obj])

    payload = daily_digest.build_payload(window_hours=24)
    assert payload.signups_total == 1
    assert payload.new_signups[0]["email"] == "scientist@biotech.com"
    assert payload.abandoned_cart_sent == 1


def test_purge_old_events_batch_size_and_invalid_env(monkeypatch):
    from cron import purge_old_events

    assert purge_old_events._BATCH <= 100
    monkeypatch.setenv("PII_RETENTION_DAYS", "not-a-number")
    monkeypatch.setattr("shared.credits.get_service_client", lambda: None)
    summary = purge_old_events.purge_old_events(dry_run=True)
    assert summary["retention_days"] == 365


def test_reengagement_stamp_failure_counts_error(monkeypatch):
    from cron import reengagement

    cand = reengagement.Candidate(user_id="u1", email="a@lab.org")
    monkeypatch.setattr(reengagement, "find_candidates", lambda now=None: [cand])
    monkeypatch.setattr(
        reengagement,
        "_suggested_tools_for",
        lambda _c, base_url: [{"slug": "mpnn", "url": "u"}],
    )
    monkeypatch.setattr("shared.email.send_reengagement_email", lambda **_kw: True)
    monkeypatch.setattr(reengagement, "_stamp_reengagement", lambda _uid, _when: False)

    summary = reengagement.send_reengagement()
    assert summary["sent"] == 1
    assert summary["errors"] == 1


def test_reengagement_chunks_tool_jobs_in_filter(monkeypatch):
    from cron import reengagement

    in_sizes = []
    monkeypatch.setattr(reengagement, "_IN_CHUNK", 2)

    class _ChunkQ:
        def __init__(self, table):
            self._table = table
            self._rng = None

        def select(self, *_a, **_k): return self
        def gt(self, *_a, **_k): return self
        def order(self, *_a, **_k): return self

        def range(self, a, b):
            self._rng = (a, b)
            return self

        def in_(self, _col, vals):
            in_sizes.append(len(vals))
            return self

        def execute(self):
            if self._table == "user_wallets":
                data = [{"user_id": f"u{i}", "balance_usd": 5} for i in range(5)]
                if self._rng:
                    data = data[self._rng[0]:self._rng[1] + 1]
                return SimpleNamespace(data=data)
            return SimpleNamespace(data=[])

    class _ChunkClient:
        def table(self, name): return _ChunkQ(name)

    monkeypatch.setattr("shared.credits.get_service_client", lambda: _ChunkClient())
    monkeypatch.setattr("shared.credits.list_all_auth_users", lambda _c: [])
    reengagement.find_candidates(now=datetime(2026, 12, 20, tzinfo=timezone.utc))
    assert in_sizes == [2, 2, 1]


# ---------------------------------------------------------------------------
# 9. Deploy hygiene & SQL hardening migration assertions
# ---------------------------------------------------------------------------


def test_procfile_and_railwayignore_and_security_migration():
    import ast
    from cron import indexnow_ping

    procfile = (REPO_ROOT / "Procfile").read_text(encoding="utf-8")
    assert "python -m cron.indexnow_ping" in procfile
    assert "flask --app app:app indexnow:ping" not in procfile

    # Verify indexnow_ping registers the exact same tool adapter set as app.py
    # so standalone `python -m cron.indexnow_ping` covers all tools without
    # booting Flask, shared.metrics, or APScheduler.
    app_tree = ast.parse((REPO_ROOT / "app.py").read_text(encoding="utf-8"))
    app_tool_imports = {
        alias.name
        for node in ast.walk(app_tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name.startswith("tools.") and alias.name.count(".") == 1
    }
    assert set(indexnow_ping._TOOL_ADAPTER_MODULES) == app_tool_imports

    railwayignore = (REPO_ROOT / ".railwayignore").read_text(encoding="utf-8")
    for entry in (".env", "tests/", "docker/", "infrastructure/", "supabase/"):
        assert entry in railwayignore

    sql = (
        REPO_ROOT / "supabase" / "migrations" / "0050_security_hardening.sql"
    ).read_text(encoding="utf-8")
    for fn in ("credit_wallet", "release_hold", "try_hold_for_job", "settle_hold"):
        assert f"REVOKE ALL ON FUNCTION public.{fn}" in sql
    assert "SET search_path = public, pg_temp" in sql
    assert "REVOKE ALL ON TABLE public.tool_jobs FROM PUBLIC, anon, authenticated;" in sql
    assert "REVOKE ALL ON TABLE public.user_profiles FROM PUBLIC, anon, authenticated;" in sql
    assert "REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER" in sql

    sql_51 = (
        REPO_ROOT / "supabase" / "migrations" / "0051_security_hardening_followup.sql"
    ).read_text(encoding="utf-8")
    assert "GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;" in sql_51
    assert "IF v_constraint = 'wallet_transactions_stripe_event_id_key' THEN" in sql_51
    assert "NULLIF(BTRIM(p_stripe_payment_intent_id), '')" in sql_51
    assert "'NaN'::numeric" in sql_51
    assert "'Infinity'::numeric" in sql_51
    assert "REVOKE ALL ON TABLE public.lab_campaigns FROM PUBLIC, anon, authenticated;" in sql_51
    assert "notes_internal" not in sql_51.split("GRANT SELECT (", 1)[1].split(") ON TABLE public.lab_campaigns", 1)[0]
    for view in (
        "wallet_auto_reload_24h",
        "wallet_auto_reload_month",
        "wallet_30d_spend",
        "tool_jobs_p90",
        "workspaces_active",
        "workspaces_history",
        "credits_balance",
        "scout_run_count_30d",
    ):
        assert f"REVOKE ALL ON TABLE public.{view} FROM PUBLIC, anon, authenticated;" in sql_51

    sql_52 = (
        REPO_ROOT / "supabase" / "migrations" / "0052_security_hardening_round2.sql"
    ).read_text(encoding="utf-8")
    assert "DROP POLICY IF EXISTS tool_inputs_insert_own ON storage.objects;" in sql_52
    assert "DROP POLICY IF EXISTS tool_inputs_delete_own ON storage.objects;" in sql_52
    assert "REVOKE ALL ON TABLE public.api_keys FROM PUBLIC, anon, authenticated;" in sql_52
    assert "hashed_token" not in sql_52.split("GRANT SELECT (", 1)[1].split(") ON TABLE public.api_keys", 1)[0]


def test_top_up_wallet_normalizes_empty_payment_intent_to_none(monkeypatch):
    from shared import wallet

    rpc_calls = []

    class _DupQ:
        def select(self, *_a): return self
        def eq(self, *_a): return self
        def limit(self, *_a): return self
        def execute(self): return SimpleNamespace(data=[])

    class _RpcExec:
        def execute(self): return SimpleNamespace(data=1)

    class _Client:
        def table(self, _name): return _DupQ()

        def rpc(self, name, params):
            rpc_calls.append((name, params))
            return _RpcExec()

    monkeypatch.setattr(wallet, "get_service_client", lambda: _Client())
    monkeypatch.setattr(wallet, "_wallet", lambda uid: {"user_id": uid, "balance_usd": Decimal("25")})

    res = wallet.top_up_wallet(
        "u-topup",
        Decimal("25.00"),
        stripe_payment_intent_id="",
        stripe_event_id="evt_123",
    )
    assert res is not None
    assert rpc_calls[0][0] == "credit_wallet"
    assert rpc_calls[0][1]["p_stripe_payment_intent_id"] is None
    assert rpc_calls[0][1]["p_stripe_event_id"] == "evt_123"


def test_api_track_normalizes_empty_and_invalid_ip_to_none(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    recorded = []
    monkeypatch.setattr("shared.events.log_event", lambda *a, **kw: recorded.append(kw))

    client = app.test_client()
    for fake_ip, expected in [("", None), ("not-an-ip", None), ("203.0.113.5", "203.0.113.5")]:
        monkeypatch.setattr("shared.metrics._client_ip", lambda _ip=fake_ip: _ip)
        r = client.post("/api/track", json={"event_type": "page_view", "path": "/pricing"})
        assert r.status_code == 204
        assert recorded[-1]["ip"] == expected


def test_daily_digest_parse_ts_normalizes_non_utc_offset():
    from cron.daily_digest import _parse_ts

    dt = _parse_ts("2026-12-20T14:00:00+02:00")
    assert dt == datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 10. Round 2 adversarial review regressions
# ---------------------------------------------------------------------------


def test_reengagement_find_candidates_accepts_naive_now(monkeypatch):
    from cron import reengagement

    class _Q:
        def __init__(self, table):
            self._table = table
        def select(self, *_a, **_k): return self
        def gt(self, *_a, **_k): return self
        def order(self, *_a, **_k): return self
        def range(self, *_a, **_k): return self
        def in_(self, *_a, **_k): return self
        def execute(self):
            if self._table == "user_wallets":
                return SimpleNamespace(data=[{"user_id": "u-naive", "balance_usd": 10}])
            return SimpleNamespace(data=[{
                "user_id": "u-naive",
                "tool": "mpnn",
                "created_at": "2026-11-01T00:00:00+00:00",
            }])

    class _Client:
        def table(self, name): return _Q(name)

    user = SimpleNamespace(
        id="u-naive",
        email="researcher@lab.org",
        created_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
        user_metadata={"reengagement_email_sent_at": "2026-10-15T00:00:00+00:00"},
    )
    monkeypatch.setattr("shared.credits.get_service_client", lambda: _Client())
    monkeypatch.setattr("shared.credits.list_all_auth_users", lambda _c: [user])
    monkeypatch.setattr("shared.jobs._email_pref_enabled", lambda *_a, **_k: True)

    cands = reengagement.find_candidates(now=datetime(2026, 12, 20, 12, 0, 0))
    assert len(cands) == 1
    assert cands[0].user_id == "u-naive"


def test_requires_wallet_fails_closed_when_env_configured_but_client_returns_none(monkeypatch):
    from flask import Flask
    from shared import wallet_guard

    app = Flask(__name__)
    app.secret_key = "test-secret"
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-test-key")
    monkeypatch.setattr("shared.credits.get_service_client", lambda: None)
    monkeypatch.setattr(wallet_guard, "get_or_create_wallet", lambda _uid: None)
    monkeypatch.setattr(wallet_guard, "estimated_cost_for_tool", lambda _uid, _slug, _params: Decimal("1.00"))

    ran = []

    @app.route("/run", methods=["POST"])
    @wallet_guard.requires_wallet(tool_slug="mpnn")
    def _run():
        ran.append(True)
        return ("ok", 200)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-env-only"
    resp = client.post("/run", data={})
    assert resp.status_code == 503
    assert not ran


def test_modal_webhooks_handle_infinity_non_dict_and_terminal_toctou(monkeypatch):
    from flask import Flask
    from webhooks import modal as modal_webhook
    from webhooks import uploads as uploads_webhook

    assert modal_webhook._safe_int(float("inf")) == 0
    assert modal_webhook._safe_int(float("-inf")) == 0
    assert modal_webhook._safe_int(float("nan")) == 0
    assert modal_webhook._safe_int(True) == 0
    assert modal_webhook._safe_int("42") == 42

    app = Flask(__name__)
    modal_webhook.register_modal_webhooks(app)
    uploads_webhook.register_upload_urls(app)
    client = app.test_client()

    # Non-dict JSON bodies must not 500 on heartbeat or unauthenticated result webhook.
    r_hb = client.post("/webhooks/heartbeat", data='["not-a-dict"]', content_type="application/json")
    assert r_hb.status_code == 200
    assert r_hb.get_json()["reason"] == "invalid_body"

    fake_job = SimpleNamespace(
        id="job-tok",
        status="running",
        job_token="secret-token",
        inputs={},
        started_at=None,
    )
    monkeypatch.setattr(modal_webhook, "get_job", lambda _jid: fake_job)
    r_res = client.post(
        "/webhooks/modal/job-tok/wrong-token",
        data='["not-a-dict"]',
        content_type="application/json",
    )
    assert r_res.status_code == 403

    monkeypatch.setattr(uploads_webhook, "get_job", lambda _jid: fake_job)
    r_up = client.post(
        "/api/upload-urls/job-tok/secret-token",
        data='["not-a-dict"]',
        content_type="application/json",
    )
    assert r_up.status_code == 400

    # Heartbeat TOCTOU: job is pending on initial fetch, becomes cancelled before mark_running re-fetch.
    seq = iter([
        SimpleNamespace(id="job-race", status="pending", job_token="tok", inputs={}, started_at=None),
        SimpleNamespace(id="job-race", status="cancelled", job_token="tok", inputs={}, started_at=None),
    ])
    writes = []
    monkeypatch.setattr(modal_webhook, "get_job", lambda _jid: next(seq))
    monkeypatch.setattr(modal_webhook, "mark_running", lambda *_a, **_k: None)
    monkeypatch.setattr(modal_webhook, "_append_heartbeat_state", lambda **kw: writes.append(kw))
    r_race = client.post("/webhooks/heartbeat", json={"job_id": "job-race", "stage": "late"})
    assert r_race.status_code == 200
    assert r_race.get_json()["reason"] == "already_terminal"
    assert not writes


def test_api_track_drops_non_finite_floats_and_sitemap_uses_public_base_url(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://tools.ranomics.com")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    recorded = []
    monkeypatch.setattr("shared.events.log_event", lambda *a, **kw: recorded.append(kw))

    client = app.test_client()
    r = client.post(
        "/api/track",
        data='{"event_type":"pricing_view","props":{"bad":NaN,"inf":Infinity,"ok":3.5}}',
        content_type="application/json",
    )
    assert r.status_code == 204
    assert recorded[-1]["props"] == {"ok": 3.5}

    sm = client.get("/sitemap.xml", headers={"Host": "evil.example"})
    assert sm.status_code == 200
    xml = sm.get_data(as_text=True)
    assert "evil.example" not in xml
    assert "<loc>https://tools.ranomics.com/</loc>" in xml


def test_account_api_keys_non_ascii_csrf_returns_403_not_500(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    monkeypatch.setenv("ENABLE_PLATFORM_API", "1")
    monkeypatch.setenv("CSRF_PROTECT", "1")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u-api-key"
        sess["user_email"] = "scientist@lab.org"
        sess["_platform_api_csrf"] = "ascii-token-123"
    resp = client.post(
        "/account/api-keys/create",
        data={"_csrf": "tést-non-ascii", "label": "ci"},
    )
    assert resp.status_code == 403


def test_indexnow_ping_isolates_single_adapter_import_failure(monkeypatch):
    import importlib
    from cron import indexnow_ping

    monkeypatch.setenv("FLAG_TOOL_MPNN", "on")
    real_import = importlib.import_module

    def _flaky_import(name, *args, **kwargs):
        if name == "tools.germinal":
            raise ImportError("simulated broken optional dependency")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(indexnow_ping.importlib, "import_module", _flaky_import)
    urls = indexnow_ping._build_url_list("https://tools.ranomics.com")
    assert "https://tools.ranomics.com/tools/mpnn" in urls
    assert "https://tools.ranomics.com/help/tools/mpnn" in urls

    # Blank PUBLIC_BASE_URL falls back cleanly to DEFAULT_HOST instead of relative URLs.
    monkeypatch.setenv("PUBLIC_BASE_URL", "   ")
    captured = {}

    def _fake_submit(url_list, *, host):
        captured["urls"] = url_list
        captured["host"] = host
        return {"status": 0, "submitted": len(url_list), "message": "ok"}

    monkeypatch.setattr("shared.indexnow.submit_urls", _fake_submit)
    res = indexnow_ping.ping_high_value_urls()
    assert res["submitted"] == len(captured["urls"])
    assert captured["host"] == "tools.ranomics.com"
    assert all(u.startswith("https://tools.ranomics.com/") for u in captured["urls"])



