"""Regression tests for PR 2A web security, SSRF, Scout, and frontend fixes."""

from __future__ import annotations

import io
import json
import pathlib
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Auth & session security (H-14, M-3, M-9)
# ---------------------------------------------------------------------------


def test_start_session_clears_stale_keys_and_preserves_anon_continuity(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app
    from blueprints.auth import _start_session

    app = create_app()
    app.config["TESTING"] = True
    monkeypatch.setattr("shared.events.log_event", lambda *a, **kw: None)

    with app.test_request_context("/login", method="POST"):
        from flask import session

        session["user_id"] = "old-user-id"
        session["user_email"] = "old@example.com"
        session["_csrf_token"] = "stale-csrf"
        session["_platform_api_csrf"] = "stale-api-csrf"
        session["anon_session_id"] = "anon-123"
        session["scout_anon_id"] = "anon:scout456"
        session["extra_secret"] = "should-be-wiped"

        _start_session("  NewUser@Lab.ORG  ", None)

        assert session["user_email"] == "newuser@lab.org"
        assert "user_id" not in session
        assert "_csrf_token" not in session
        assert "_platform_api_csrf" not in session
        assert "extra_secret" not in session
        assert session["anon_session_id"] == "anon-123"
        assert session["scout_anon_id"] == "anon:scout456"


def test_signup_rejects_missing_password_confirmation(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    called = []
    monkeypatch.setattr("shared.auth.register_user", lambda *a, **kw: called.append(True))

    resp = app.test_client().post(
        "/signup",
        data={
            "email": "scientist@lab.org",
            "password": "StrongPassword123!",
            "password2": "",
            "terms_accepted": "on",
        },
    )
    assert resp.status_code == 200
    assert b"Passwords do not match." in resp.data
    assert not called


def test_timing_secret_never_uses_static_dev_fallback(monkeypatch):
    monkeypatch.delenv("SESSION_SECRET_KEY", raising=False)
    from shared import auth as auth_mod

    secret = auth_mod._timing_secret()
    assert secret
    assert secret != "dev-only-insecure-key"
    tok = auth_mod.issue_signup_token()
    assert auth_mod.consume_signup_token(tok) is not None
    rtok = auth_mod.issue_reset_token()
    assert auth_mod.consume_reset_token(rtok) is not None


def test_auth_errors_do_not_reflect_raw_upstream_exceptions(monkeypatch):
    from shared import auth as auth_mod

    class _BoomAuth:
        def sign_in_with_password(self, _creds):
            raise RuntimeError("pg-secret-host-10.0.0.99 timeout")

        def set_session(self, _a, _r):
            return None

        def update_user(self, _payload):
            raise RuntimeError("internal-gotrue-stacktrace-xyz")

    class _BoomAdmin:
        def create_user(self, _payload):
            raise RuntimeError("internal-supabase-secret-leak")

    class _BoomClient:
        auth = SimpleNamespace(
            sign_in_with_password=_BoomAuth().sign_in_with_password,
            set_session=_BoomAuth().set_session,
            update_user=_BoomAuth().update_user,
            admin=_BoomAdmin(),
        )

    monkeypatch.setattr(auth_mod, "get_supabase_client", lambda: _BoomClient())
    monkeypatch.setattr("shared.credits.get_service_client", lambda: _BoomClient())

    ok, msg, _uid = auth_mod.verify_login("u@lab.org", "pw12345678")
    assert not ok
    assert "10.0.0.99" not in msg

    tok = auth_mod.issue_signup_token()
    res = auth_mod.register_user(
        auth_mod.SignupContext(
            email="u@lab.org", password="StrongPassword123!", honeypot="", token=tok
        )
    )
    assert not res.success
    assert "internal-supabase-secret-leak" not in res.error_message

    ok_u, msg_u = auth_mod.update_password("at", "rt", "StrongPassword123!")
    assert not ok_u
    assert "internal-gotrue-stacktrace-xyz" not in msg_u


# ---------------------------------------------------------------------------
# 2. Outbound webhook SSRF, IP pinning, and bounded reads (H-11, M-2)
# ---------------------------------------------------------------------------


def test_webhook_verify_signature_handles_non_ascii():
    from shared import webhooks as wh

    ts = int(__import__("time").time())
    assert wh.verify_signature(f"t={ts},v1=tést-non-ascii", b"{}", "secret") is False


@pytest.mark.parametrize(
    "addr,expected_unsafe",
    [
        ("64:ff9b::1.1.1.1", True),          # NAT64 well-known
        ("64:ff9b:1::10.0.0.1", True),       # NAT64 local
        ("2002:0a00:0001::1", True),         # 6to4 -> 10.0.0.1
        ("2002:7f00:0001::1", True),         # 6to4 -> 127.0.0.1
        ("2001:0000:4136:e378:8000:63bf:3fff:fdd2", True),  # Teredo
        ("203.0.113.5", True),               # RFC 5737 TEST-NET (not global)
        ("100.64.1.2", True),                # CGNAT
        ("::ffff:100.64.1.2", True),         # IPv4-mapped CGNAT
        ("93.184.216.34", False),            # Public global IPv4
        ("1.1.1.1", False),                  # Public global IPv4
    ],
)
def test_webhook_ip_guard_blocks_ipv6_transitions_and_non_global(addr, expected_unsafe):
    from shared import webhooks as wh

    assert wh._is_private_or_special_ip(addr) is expected_unsafe


def test_webhook_session_rejects_http_and_ignores_env_proxies():
    from shared import webhooks as wh

    assert wh._session.trust_env is False
    with pytest.raises(wh.UnsafeWebhookURLError, match="https"):
        wh._session.post("http://example.com/hook", data=b"{}")


def test_pinned_ip_adapter_pins_peer_ip_and_closes_pool(monkeypatch):
    import socket as _socket
    import requests
    from shared import webhooks as wh

    monkeypatch.setattr(
        wh.socket,
        "getaddrinfo",
        lambda host, port, **_kw: [(_socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))],
    )

    pool_calls = []
    pool_closed = []

    class _FakeRawResp:
        status = 200
        reason = "OK"
        headers = {"Content-Type": "text/plain"}
        _original_response = None

        def release_conn(self):
            return None

        def close(self):
            return None

    class _FakePool:
        def __init__(self, **kw):
            pool_calls.append(("init", kw))

        def urlopen(self, method, path_url, **kw):
            pool_calls.append(("urlopen", method, path_url, kw))
            return _FakeRawResp()

        def close(self):
            pool_closed.append(True)

    monkeypatch.setattr(wh.urllib3, "HTTPSConnectionPool", _FakePool)
    adapter = wh._PinnedIPHTTPSAdapter()
    req = requests.Request("POST", "https://hooks.customer.example/cb?a=1", data=b"{}").prepare()
    resp = adapter.send(req, stream=True, timeout=(2.0, 5.0))
    assert resp.status_code == 200

    init_kw = pool_calls[0][1]
    assert init_kw["host"] == "93.184.216.34"
    assert init_kw["port"] == 443
    assert init_kw["assert_hostname"] == "hooks.customer.example"
    assert init_kw["server_hostname"] == "hooks.customer.example"

    _tag, method, path_url, u_kw = pool_calls[1]
    assert method == "POST"
    assert path_url == "/cb?a=1"
    assert u_kw["headers"]["Host"] == "hooks.customer.example"
    assert u_kw["retries"] is False
    assert u_kw["redirect"] is False
    assert u_kw["preload_content"] is False
    assert u_kw["decode_content"] is False
    assert u_kw["assert_same_host"] is False

    resp.close()
    assert pool_closed == [True]


def test_dispatch_once_blocks_connect_time_dns_rebind_terminally(monkeypatch):
    from shared import webhooks as wh

    monkeypatch.setattr(wh, "_resolve_signing_secret", lambda **_kw: "whsec_test")
    monkeypatch.setattr(wh, "validate_webhook_url_safe", lambda _u: None)
    monkeypatch.setattr(
        wh._session,
        "post",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            wh.UnsafeWebhookURLError("webhook_url host resolves to a private IP (127.0.0.1)")
        ),
    )
    updates = []
    monkeypatch.setattr(wh, "_update_delivery", lambda **kw: updates.append(kw))

    wh._dispatch_once(
        delivery_id="d-rebind",
        target_url="https://rebind.example/hook",
        payload={"event_type": "test"},
        prior_attempts=1,
    )
    assert len(updates) == 1
    assert updates[0]["delivered_at"] is not None
    assert "rebind blocked" in updates[0]["last_error"]
    assert "next_retry_at" not in updates[0]


def test_post_once_caps_streaming_error_body_and_closes_response(monkeypatch):
    from shared import webhooks as wh

    state = {"chunks_yielded": 0, "closed": False}

    class _HugeResp:
        status_code = 500
        encoding = "utf-8"

        def iter_content(self, chunk_size=1024):
            for _ in range(1000):  # ~1 MB if unbounded
                state["chunks_yielded"] += 1
                yield b"A" * chunk_size

        def close(self):
            state["closed"] = True

    monkeypatch.setattr(wh._session, "post", lambda *_a, **_kw: _HugeResp())
    ok, msg = wh._post_once("https://example.com/hook", b"{}", "sig")
    assert ok is False
    assert msg.startswith("http 500: ")
    assert len(msg) <= len("http 500: ") + 200
    assert state["chunks_yielded"] <= 5
    assert state["closed"] is True


# ---------------------------------------------------------------------------
# 3. AlphaFold & RCSB redirect/SSRF/size guards (M-6)
# ---------------------------------------------------------------------------


def test_alphafold_fetch_blocks_disallowed_pdb_url_and_cross_host_redirects(monkeypatch):
    from shared import pdb_intake

    calls = []

    def _fake_get_bad_pdb_url(url, **kw):
        calls.append(url)
        return SimpleNamespace(
            status_code=200,
            content=json.dumps([{"pdbUrl": "https://evil.example/secret.pdb"}]).encode(),
        )

    monkeypatch.setattr("requests.get", _fake_get_bad_pdb_url)
    assert pdb_intake._fetch_alphafold_bytes("P04637") is None
    assert len(calls) == 1  # Never hit evil.example

    # Cross-host redirect on hop 1 must be refused.
    calls.clear()

    def _fake_get_redirect(url, **kw):
        calls.append(url)
        return SimpleNamespace(
            status_code=302,
            headers={"Location": "https://169.254.169.254/latest/meta-data/"},
        )

    monkeypatch.setattr("requests.get", _fake_get_redirect)
    assert pdb_intake._fetch_alphafold_bytes("P04637") is None
    assert len(calls) == 1


def test_rcsb_fetch_entry_validates_id_and_blocks_cross_host_redirect(monkeypatch):
    from shared import rcsb

    # Invalid PDB IDs must not trigger any network call.
    called = []
    monkeypatch.setattr(rcsb.requests, "get", lambda *a, **kw: called.append(a))
    assert rcsb.fetch_entry("../etc/passwd", 1024) is None
    assert rcsb.fetch_entry("12345", 1024) is None
    assert not called

    # Cross-host redirect refused cleanly.
    class _RedirResp:
        status_code = 302
        headers = {"Location": "https://evilrcsb.org/download/1UBQ.pdb"}
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(rcsb.requests, "get", lambda *a, **kw: _RedirResp())
    assert rcsb.fetch_entry("1UBQ", 1024) is None


# ---------------------------------------------------------------------------
# 4. Scout .cif handoff, filtered user lookup, capacity order, CSV formula guard
# ---------------------------------------------------------------------------


def test_scout_cif_handoff_converts_cif_to_pdb_and_stages(tmp_path, monkeypatch):
    from scout import handoff

    cif_file = tmp_path / "input.cif"
    cif_file.write_text("data_test\n", encoding="utf-8")

    uploaded = {}
    inserted = {}

    class _FakeBucket:
        def upload(self, *, path, file, file_options):
            uploaded["path"] = path
            uploaded["bytes"] = file

    class _FakeTable:
        def insert(self, row):
            inserted["row"] = row
            return self

        def execute(self):
            return SimpleNamespace(data=[inserted["row"]])

    class _FakeClient:
        storage = SimpleNamespace(from_=lambda _b: _FakeBucket())
        def table(self, _name): return _FakeTable()

    monkeypatch.setattr(handoff, "_get_service_client", lambda: _FakeClient())
    monkeypatch.setattr(
        "shared.auth.find_auth_user_by_email",
        lambda _c, _e: SimpleNamespace(id="uid-cif"),
    )
    monkeypatch.setattr(
        "shared.pdb_inspect.convert_cif_to_pdb_bytes",
        lambda data, name: b"ATOM      1  CA  GLY A   1       0.000   0.000   0.000  1.00 50.00           C\nEND\n",
    )

    hid = handoff.create_handoff(
        user_email="scientist@lab.org",
        scout_job_id="11111111-1111-1111-1111-111111111111",
        target_chain="A",
        hotspot_residues=[1],
        pdb_path=cif_file,
    )
    assert hid is not None
    assert uploaded["path"].endswith("/input.pdb")
    assert uploaded["bytes"].startswith(b"ATOM")
    assert inserted["row"]["pdb_filename"] == "input.pdb"


def test_scout_user_resolution_uses_filtered_admin_lookup(monkeypatch):
    from scout import handoff, quota

    seen_queries = []

    def _request(method, path, query):
        seen_queries.append((method, path, dict(query)))
        resp = MagicMock()
        resp.json.return_value = {"users": [{"id": "uid-fast", "email": "fast@lab.org"}]}
        return resp

    def _forbid_list_users(*_a, **_kw):
        raise AssertionError("list_users() must not be called when _request filter is available")

    fake_client = SimpleNamespace(
        auth=SimpleNamespace(
            admin=SimpleNamespace(_request=_request, list_users=_forbid_list_users)
        )
    )
    monkeypatch.setattr(handoff, "_get_service_client", lambda: fake_client)
    monkeypatch.setattr(quota, "_get_service_client", lambda: fake_client)

    assert handoff.resolve_user_id("Fast@Lab.ORG") == "uid-fast"
    assert quota._resolve_user_id("Fast@Lab.ORG") == "uid-fast"
    assert len(seen_queries) == 2
    assert seen_queries[0][2]["filter"] == "fast@lab.org"


def test_scout_fetch_pdb_checks_capacity_before_rcsb_request(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app
    from scout import routes as scout_routes

    app = create_app()
    app.config["TESTING"] = True
    monkeypatch.setattr(
        scout_routes,
        "_anon_capacity_error",
        lambda: ({"error": "busy", "reason": "at_capacity"}, 503),
    )
    rcsb_hits = []
    monkeypatch.setattr("requests.get", lambda *a, **kw: rcsb_hits.append(a))

    resp = app.test_client().post("/scout/fetch-pdb", json={"pdb_id": "1UBQ"})
    assert resp.status_code == 503
    assert not rcsb_hits


def test_exports_csv_neutralizes_formulas_but_preserves_negative_numbers():
    from shared import exports

    cands = [
        {
            "pdb_key": "=CMD|' /C calc'!A0",
            "sequence": "+EVILSEQ",
            "scores": {"ddg": -1.25, "ipTM": 0.91, "note": "@HYPERLINK"},
        }
    ]
    # candidate_table stays raw (used for HTML display).
    _leading, _metrics, raw_rows = exports.candidate_table(cands)
    assert raw_rows[0]["pdb_key"] == "=CMD|' /C calc'!A0"
    assert raw_rows[0]["ddg"] == -1.25

    csv_text = exports.candidates_to_csv(cands)
    assert "'=CMD|" in csv_text
    assert "'+EVILSEQ" in csv_text
    assert "'@HYPERLINK" in csv_text
    assert "-1.25" in csv_text
    assert "'-1.25" not in csv_text

    seq_csv = exports.sequences_to_csv([{"seq": "=SUM(A1:A2)", "score": -2.5, "recovery": 0.8}])
    assert "'=SUM(A1:A2)" in seq_csv
    assert "-2.5" in seq_csv
    assert "'-2.5" not in seq_csv


def test_scout_download_csv_neutralizes_formulas_and_preserves_negative_coords():
    from scout.routes import _sanitize_csv_bytes

    raw = b"chain_id,centroid_x,label\n=,-12.345,+CMD()\nA,3.5, -1e-4\n"
    out = _sanitize_csv_bytes(raw).decode("utf-8")
    assert "'=,-12.345,'+CMD()" in out
    assert "'-12.345" not in out
    assert "' -1e-4" in out


# ---------------------------------------------------------------------------
# 5. Frontend controls, XSS guards, and template fixes (H-19, M-12, M-22)
# ---------------------------------------------------------------------------


def test_candidate_table_macro_scopes_viewer_ids_per_table():
    from tests.test_candidate_table_js_contract import _render

    html_a = _render(job_id="job-A")
    html_b = _render(job_id="job-B")
    assert 'id="viewer-row-job-A-0"' in html_a
    assert 'id="mol-viewer-job-A-0"' in html_a
    assert 'id="cand-surface-body-job-A-0"' in html_a
    assert 'id="viewer-row-job-B-0"' in html_b
    assert 'id="mol-viewer-job-B-0"' in html_b


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_candidate_table_js_idempotent_boot_and_safe_shortlist_modal(tmp_path):
    js_src = (REPO_ROOT / "static" / "js" / "candidate_table.js").read_text(encoding="utf-8")
    harness = tmp_path / "cand_check.cjs"
    harness.write_text(
        """
let domReadyCount = 0;
let pageshowCount = 0;
const store = {
  'shortlist_scope1': JSON.stringify([
    3,
    { j: '<img src=x onerror=alert(1)>', i: 0 },
    { j: 'bad-neg', i: -1 },
    { j: 'bad-str', i: '<script>x</script>' },
    { j: 'bad-bool', i: true }
  ])
};
const createdLis = [];
const fakeList = {
  textContent: 'old',
  appendChild(el) { createdLis.push(el); },
  set innerHTML(_) { throw new Error('innerHTML must not be used on shortlist-review'); }
};
const fakeModal = {
  style: {},
  querySelector(sel) {
    if (sel === '.shortlist-review') return fakeList;
    if (sel === 'input[name="candidate_refs"]') return { value: '' };
    if (sel === 'input[name="candidate_indices"]') return { value: '' };
    if (sel === 'input[name="source_job_id"]') return null;
    if (sel === 'button[type="submit"]') return { disabled: false, title: '' };
    return null;
  }
};
global.window = {
  addEventListener(ev) { if (ev === 'pageshow') pageshowCount++; }
};
global.document = {
  body: { style: {} },
  addEventListener(ev) { if (ev === 'DOMContentLoaded') domReadyCount++; },
  getElementById(id) { return id === 'campaign-modal-scope1' ? fakeModal : null; },
  createElement(tag) { return { tag, textContent: '' }; }
};
global.sessionStorage = {
  getItem(k) { return store[k] || null; },
  setItem(k, v) { store[k] = v; }
};
"""
        + js_src
        + "\n"
        + js_src
        + """
window.openCampaignModal('scope1');
process.stdout.write(JSON.stringify({
  domReadyCount,
  pageshowCount,
  texts: createdLis.map(el => el.textContent)
}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    assert res["domReadyCount"] == 1
    assert res["pageshowCount"] == 1
    assert res["texts"] == ["Candidate 4", "Candidate 1 · sub-job <img src"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_hotspot_picker_js_no_double_click_bind_and_recovers_after_error(tmp_path):
    js_src = (REPO_ROOT / "static" / "js" / "hotspot_picker.js").read_text(encoding="utf-8")
    harness = tmp_path / "hp_check.cjs"
    harness.write_text(
        """
let resizeAdds = 0;
let disposedCount = 0;
let failNextLoad = false;
let stagesCreated = [];

class FakeStage {
  constructor() {
    this.clickHandlers = [];
    this.signals = { clicked: { add: (fn) => this.clickHandlers.push(fn) } };
    stagesCreated.push(this);
  }
  handleResize() {}
  removeComponent() {}
  dispose() { disposedCount++; }
  loadFile() {
    if (failNextLoad) return Promise.reject(new Error('bad pdb'));
    return Promise.resolve({
      addRepresentation: () => ({ setSelection() {}, setVisibility() {} }),
      autoView() {}
    });
  }
}

global.window = {
  addEventListener(ev) { if (ev === 'resize') resizeAdds++; }
};
global.NGL = { Stage: FakeStage };
const viewerEl = { style: {}, innerHTML: '' };
const pdbInput = { addEventListener() {} };
const hotspotInput = { value: '', dispatchEvent() {}, addEventListener() {} };
const chainInput = { value: 'A', addEventListener() {} };
const els = {
  'target_pdb': pdbInput,
  'hotspot_residues': hotspotInput,
  'target_chain': chainInput,
  'hotspot-viewer': viewerEl,
};
global.document = {
  addEventListener() {},
  getElementById(id) { return els[id] || null; }
};
"""
        + js_src
        + """
(async () => {
  const picker = window.initHotspotPicker({
    pdbInputId: 'target_pdb',
    hotspotInputId: 'hotspot_residues',
    chainInputId: 'target_chain',
    viewerId: 'hotspot-viewer'
  });
  // Upload 1 & Upload 2 on same stage -> still exactly 1 click handler.
  picker._loadFile({ name: 'a.pdb' });
  await new Promise(r => setTimeout(r, 10));
  picker._loadFile({ name: 'b.pdb' });
  await new Promise(r => setTimeout(r, 10));
  const afterTwo = stagesCreated[0].clickHandlers.length;

  // Failed upload -> disposes and nulls stage so Upload 3 creates a fresh stage.
  failNextLoad = true;
  picker._loadFile({ name: 'bad.pdb' });
  await new Promise(r => setTimeout(r, 10));
  const stageAfterFail = picker.stage === null;
  const hadErrorMsg = viewerEl.innerHTML.includes('hotspot-viewer-error');

  failNextLoad = false;
  picker._loadFile({ name: 'c.pdb' });
  await new Promise(r => setTimeout(r, 10));
  const clearedErrorMsg = !viewerEl.innerHTML.includes('hotspot-viewer-error');

  process.stdout.write(JSON.stringify({
    afterTwo,
    disposedCount,
    stageAfterFail,
    hadErrorMsg,
    clearedErrorMsg,
    stagesCount: stagesCreated.length,
    recoveredClickHandlers: stagesCreated[1].clickHandlers.length,
    resizeAdds
  }));
})();
""",
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    assert res["afterTwo"] == 1
    assert res["disposedCount"] == 1
    assert res["stageAfterFail"] is True
    assert res["hadErrorMsg"] is True
    assert res["clearedErrorMsg"] is True
    assert res["stagesCount"] == 2
    assert res["recoveredClickHandlers"] == 1
    assert res["resizeAdds"] == 1


def test_base_and_wallet_templates_escape_and_accept_topup_params():
    base_src = (REPO_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    assert "posthog.init({{ posthog_key | tojson }}" in base_src
    assert "gtag('config', {{ ga4_measurement_id | tojson }}" in base_src
    assert "gtag/js?id={{ ga4_measurement_id | urlencode }}" in base_src

    overview_src = (REPO_ROOT / "templates" / "wallet" / "overview.html").read_text(encoding="utf-8")
    assert "request.args.get('topup') == 'success'" in overview_src
    assert "request.args.get('topup') == 'cancelled'" in overview_src

    tx_src = (REPO_ROOT / "templates" / "wallet" / "transactions.html").read_text(encoding="utf-8")
    assert "kind={{ filter_kind | urlencode }}" in tx_src
