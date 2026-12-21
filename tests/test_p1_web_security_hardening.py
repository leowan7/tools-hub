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


def test_start_session_clears_stale_keys_and_isolates_account_switch(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app
    from blueprints.auth import _client_ip, _start_session

    app = create_app()
    app.config["TESTING"] = True
    monkeypatch.setattr("shared.events.log_event", lambda *a, **kw: None)

    # 1. Anonymous -> signed-in preserves anon analytics & Scout continuity.
    with app.test_request_context("/login", method="POST"):
        from flask import session

        session["_csrf_token"] = "stale-csrf"
        session["anon_session_id"] = "anon-123"
        session["scout_anon_id"] = "anon:scout456"
        session["extra_secret"] = "should-be-wiped"

        _start_session("  UserA@Lab.ORG  ", "uid-a")

        assert session["user_email"] == "usera@lab.org"
        assert session["user_id"] == "uid-a"
        assert "_csrf_token" not in session
        assert "extra_secret" not in session
        assert session["anon_session_id"] == "anon-123"
        assert session["scout_anon_id"] == "anon:scout456"

        # 2. Same-account re-login preserves anon continuity while rotating CSRF.
        session["_csrf_token"] = "csrf-a"
        _start_session("usera@lab.org", "uid-a")
        assert "_csrf_token" not in session
        assert session["scout_anon_id"] == "anon:scout456"

        # 3. Switching to Account B without logout MUST clear Account A's
        #    anon_session_id and scout_anon_id so Account B cannot read A's Scout jobs.
        session["_platform_api_csrf"] = "stale-api-csrf"
        _start_session("  UserB@Lab.ORG  ", None)

        assert session["user_email"] == "userb@lab.org"
        assert "user_id" not in session
        assert "_platform_api_csrf" not in session
        assert "anon_session_id" not in session
        assert "scout_anon_id" not in session

    # _client_ip rejects malformed non-IP proxy strings cleanly.
    monkeypatch.setattr("shared.metrics._client_ip", lambda: "not-an-ip; drop table")
    with app.test_request_context("/login"):
        assert _client_ip() is None
    monkeypatch.setattr("shared.metrics._client_ip", lambda: "203.0.113.9")
    with app.test_request_context("/login"):
        assert _client_ip() == "203.0.113.9"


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
    assert res.failure_code == "auth_error"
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
        ("fec0::1", True),                   # Deprecated IPv6 site-local (RFC 3879)
        ("2606:2800:220:1:248:1893:25c8:1946%eth0", True),  # Scoped IPv6
        ("93.184.216.34", False),            # Public global IPv4
        ("1.1.1.1", False),                  # Public global IPv4
        ("2606:2800:220:1:248:1893:25c8:1946", False),      # Public global IPv6
    ],
)
def test_webhook_ip_guard_blocks_ipv6_transitions_and_non_global(addr, expected_unsafe):
    from shared import webhooks as wh

    assert wh._is_private_or_special_ip(addr) is expected_unsafe


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://example.com:99999/hook",
        "https://example.com:abc/hook",
        "https://example.com:8443/hook",
        "https://evil.example\\.trusted.example/hook",
        "https://@example.com/hook",
        "https://[2606:2800::1%25eth0]/hook",
        "https://./hook",
    ],
)
def test_webhook_validator_rejects_malformed_ports_and_backslashes_before_dns(
    monkeypatch, bad_url
):
    from shared import webhooks as wh

    dns_hits = []
    monkeypatch.setattr(wh.socket, "getaddrinfo", lambda *a, **kw: dns_hits.append(a))
    with pytest.raises(wh.UnsafeWebhookURLError) as exc_info:
        wh.validate_webhook_url_safe(bad_url)
    assert "LocationParseError" not in str(exc_info.value)
    assert not dns_hits


def test_webhook_validator_does_not_leak_resolved_internal_ip(monkeypatch):
    import socket as _socket
    from shared import webhooks as wh

    monkeypatch.setattr(
        wh.socket,
        "getaddrinfo",
        lambda host, port, **_kw: [(_socket.AF_INET, 0, 0, "", ("10.99.88.77", 0))],
    )
    with pytest.raises(wh.UnsafeWebhookURLError) as exc_info:
        wh.validate_webhook_url_safe("https://internal.railway.internal/hook")
    assert "10.99.88.77" not in str(exc_info.value)
    assert "private or special-use IP" in str(exc_info.value)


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


def test_pinned_ip_adapter_dual_stack_ipv4_first_failover_and_trailing_dot(monkeypatch):
    import socket as _socket
    import requests
    import urllib3
    from shared import webhooks as wh

    # Resolver returns AAAA before multiple A records (standard glibc RFC 6724 order).
    monkeypatch.setattr(
        wh.socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (_socket.AF_INET6, 0, 0, "", ("2606:2800:220:1:248:1893:25c8:1946", 0, 0, 0)),
            (_socket.AF_INET, 0, 0, "", ("93.184.216.34", 0)),
            (_socket.AF_INET, 0, 0, "", ("93.184.216.35", 0)),
        ],
    )

    attempted_hosts = []
    closed_hosts = []
    seen_tls = []
    seen_headers = []

    class _FakeRawResp:
        status = 200
        reason = "OK"
        headers = {"Content-Type": "text/plain"}
        _original_response = None

        def release_conn(self): return None
        def close(self): return None

    class _FailFirstPool:
        def __init__(self, **kw):
            self.host = kw["host"]
            attempted_hosts.append(self.host)
            seen_tls.append((kw["assert_hostname"], kw["server_hostname"]))

        def urlopen(self, method, path_url, **kw):
            seen_headers.append(dict(kw["headers"]))
            if self.host == "93.184.216.34":
                raise urllib3.exceptions.NewConnectionError(self, "connect failed")
            return _FakeRawResp()

        def close(self):
            closed_hosts.append(self.host)

    monkeypatch.setattr(wh.urllib3, "HTTPSConnectionPool", _FailFirstPool)
    adapter = wh._PinnedIPHTTPSAdapter()
    req = requests.Request(
        "POST",
        "https://hooks.customer.example./cb",
        headers={"host": "spoof.example"},
        data=b"{}",
    ).prepare()
    resp = adapter.send(req, stream=True, timeout=urllib3.Timeout(connect=1.0, read=2.0))
    assert resp.status_code == 200
    # IPv4 tried first, failed over to second validated IPv4, failed pool closed.
    assert attempted_hosts == ["93.184.216.34", "93.184.216.35"]
    assert closed_hosts == ["93.184.216.34"]
    # Trailing dot stripped for TLS hostname verification & SNI.
    assert seen_tls[0] == ("hooks.customer.example", "hooks.customer.example")
    # Case-variant Host header deduplicated to canonical Host.
    assert [k for k in seen_headers[0] if k.lower() == "host"] == ["Host"]
    assert seen_headers[0]["Host"] == "hooks.customer.example."
    resp.close()
    assert closed_hosts == ["93.184.216.34", "93.184.216.35"]

    # SSLError and ReadTimeoutError must NEVER fail over to the next IP.
    for exc_cls in (urllib3.exceptions.SSLError, urllib3.exceptions.ReadTimeoutError):
        attempted_hosts.clear()

        class _NoFailoverPool:
            def __init__(self, **kw):
                self.host = kw["host"]
                attempted_hosts.append(self.host)

            def urlopen(self, method, path_url, **kw):
                if exc_cls is urllib3.exceptions.ReadTimeoutError:
                    raise exc_cls(self, path_url, "read timed out")
                raise exc_cls("cert mismatch")

            def close(self): return None

        monkeypatch.setattr(wh.urllib3, "HTTPSConnectionPool", _NoFailoverPool)
        with pytest.raises((requests.exceptions.SSLError, requests.exceptions.ReadTimeout)):
            adapter.send(req, stream=True)
        assert attempted_hosts == ["93.184.216.34"]

    # When all validated IPs fail with NewConnectionError, translate to
    # requests.exceptions.ConnectionError (not ConnectTimeout).
    class _AlwaysRefusedPool:
        def __init__(self, **kw): pass
        def urlopen(self, method, path_url, **kw):
            raise urllib3.exceptions.NewConnectionError(self, "connection refused")
        def close(self): return None

    monkeypatch.setattr(wh.urllib3, "HTTPSConnectionPool", _AlwaysRefusedPool)
    with pytest.raises(requests.exceptions.ConnectionError) as exc_info:
        adapter.send(req, stream=True)
    assert not isinstance(exc_info.value, requests.exceptions.ConnectTimeout)


def test_pinned_ip_adapter_real_urllib3_pool_kwargs():
    import certifi
    import urllib3

    for ip in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
        pool = urllib3.HTTPSConnectionPool(
            host=ip,
            port=443,
            assert_hostname="hooks.customer.example",
            server_hostname="hooks.customer.example",
            cert_reqs="CERT_REQUIRED",
            ca_certs=certifi.where(),
            maxsize=1,
        )
        try:
            assert pool.port == 443
            assert pool.assert_hostname == "hooks.customer.example"
        finally:
            pool.close()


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

    # Malformed port and backslash parser-differential URLs return False/None cleanly.
    assert pdb_intake._is_valid_alphafold_url("https://alphafold.ebi.ac.uk:99999/model.pdb") is False
    assert pdb_intake._is_valid_alphafold_url("https://evil.example\\@alphafold.ebi.ac.uk/x") is False

    monkeypatch.setattr(
        "requests.get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            content=json.dumps([{"pdbUrl": "https://alphafold.ebi.ac.uk:99999/m.pdb"}]).encode(),
        ),
    )
    assert pdb_intake._fetch_alphafold_bytes("P04637") is None


def test_rcsb_fetch_entry_validates_id_and_blocks_cross_host_redirect(monkeypatch):
    from shared import rcsb

    # Parser-differential backslash URLs and malformed ports must be rejected.
    assert rcsb._is_allowed_rcsb_url("https://attacker.example\\.rcsb.org/evil.pdb") is False
    assert rcsb._is_allowed_rcsb_url("https://169.254.169.254\\.rcsb.org/") is False
    assert rcsb._is_allowed_rcsb_url("https://.rcsb.org/download/1UBQ.pdb") is False
    assert rcsb._is_allowed_rcsb_url("https://files.rcsb.org:99999/download/1UBQ.pdb") is False
    assert rcsb._is_allowed_rcsb_url("https://files.rcsb.org/download/1UBQ.pdb") is True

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


def test_scout_fetch_pdb_blocks_cross_host_and_backslash_redirects(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    for bad_loc in (
        "https://169.254.169.254/latest/meta-data/",
        "https://attacker.example\\.rcsb.org/1UBQ.pdb",
    ):
        hits = []

        class _RedirResp:
            status_code = 302
            headers = {"Location": bad_loc}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def _fake_get(url, **kw):
            hits.append((url, kw.get("allow_redirects")))
            return _RedirResp()

        monkeypatch.setattr("requests.get", _fake_get)
        resp = app.test_client().post("/scout/fetch-pdb", json={"pdb_id": "1UBQ"})
        assert resp.status_code == 404
        assert all(ar is False for _, ar in hits)
        assert all("files.rcsb.org" in u for u, _ in hits)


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
    from blueprints.jobs import _csv_text
    from shared import exports

    cands = [
        {
            "pdb_key": "=CMD|' /C calc'!A0",
            "sequence": "+EVILSEQ",
            "scores": {
                "ddg": -1.25,
                "ipTM": 0.91,
                "neg_inf": float("-inf"),
                '=HYPERLINK("http://evil","x")': 0.5,
                "note": "@HYPERLINK",
                "vtab": "\x0b=1+1",
                "ff": "\x0c=1+1",
                "bom": "\ufeff=1+1",
                "nbsp": "\u00a0=1+1",
                "nl": "\nfoo",
            },
        }
    ]
    # candidate_table stays raw (used for HTML display).
    _leading, _metrics, raw_rows = exports.candidate_table(cands)
    assert raw_rows[0]["pdb_key"] == "=CMD|' /C calc'!A0"
    assert raw_rows[0]["ddg"] == -1.25

    csv_text = exports.candidates_to_csv(cands)
    header_line = csv_text.splitlines()[0]
    assert "'=HYPERLINK" in header_line
    assert "'=CMD|" in csv_text
    assert "'+EVILSEQ" in csv_text
    assert "'@HYPERLINK" in csv_text
    assert "'-inf" in csv_text
    assert "'\x0b=1+1" in csv_text
    assert "'\x0c=1+1" in csv_text
    assert "'\ufeff=1+1" in csv_text
    assert "'\u00a0=1+1" in csv_text
    assert "'\nfoo" in csv_text
    assert "-1.25" in csv_text
    assert "'-1.25" not in csv_text

    seq_csv = exports.sequences_to_csv(
        [{"seq": "=SUM(A1:A2)", "score": -2.5, "recovery": 0.8, "=BADHDR": 1.0}]
    )
    assert "'=BADHDR" in seq_csv.splitlines()[0]
    assert "'=SUM(A1:A2)" in seq_csv
    assert "-2.5" in seq_csv
    assert "'-2.5" not in seq_csv

    # Consolidated jobs history CSV helper also neutralizes space-prefixed formulas.
    assert _csv_text(" =CMD()") == "' =CMD()"
    assert _csv_text(-3.14) == -3.14


def test_scout_download_csv_neutralizes_formulas_lone_cr_nul_and_routes(
    tmp_path, monkeypatch
):
    from app import create_app
    from scout import routes as scout_routes

    raw = b"chain_id,centroid_x,label\n=,-12.345,+CMD()\nA,3.5, -1e-4\n"
    out = scout_routes._sanitize_csv_bytes(raw).decode("utf-8")
    assert "'=,-12.345,'+CMD()" in out
    assert "'-12.345" not in out
    assert "' -1e-4" in out

    # Lone CR and NUL bytes must NOT trigger a fail-open bypass.
    lone_cr = scout_routes._sanitize_csv_bytes(b"a,b\r=CMD(),-1\r").decode("utf-8")
    assert "'=CMD(),-1" in lone_cr
    nul_in = scout_routes._sanitize_csv_bytes(b"a,b\n=CMD(),ok\x00\n").decode("utf-8")
    assert "'=CMD(),ok" in nul_in

    # Forced csv.Error fallback also neutralizes formulas (never returns raw).
    huge_payload = b"a,b\n=CMD()," + (b"x" * 140000) + b"\n"
    huge_out = scout_routes._sanitize_csv_bytes(huge_payload).decode("utf-8")
    assert "'=CMD()," in huge_out

    # End-to-end HTTP route checks: wire is sanitized, on-disk CSV stays untouched,
    # and Content-Disposition strips unsafe characters from chain suffix.
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    app = create_app()
    app.config["TESTING"] = True

    job_id = "11111111-2222-3333-4444-555555555555"
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    orig_top3 = b"rank,chain_id,note\n1,=,=CMD()\n"
    orig_feas = b"epitope_id,chain_id,note\n1,=,=HYPERLINK()\n"
    (job_dir / "epitopes.csv").write_bytes(orig_top3)
    (job_dir / "feasibility_results.csv").write_bytes(orig_feas)
    monkeypatch.setattr(scout_routes, "_resolve_job_dir", lambda jid: job_dir if jid == job_id else None)

    client = app.test_client()
    r1 = client.get(f"/scout/download/{job_id}")
    assert r1.status_code == 200
    assert b"'=,'=CMD()" in r1.data
    assert (job_dir / "epitopes.csv").read_bytes() == orig_top3

    r2 = client.get(f"/scout/feasibility/download/{job_id}?chain==")
    assert r2.status_code == 200
    assert b"'=,'=HYPERLINK()" in r2.data
    assert (job_dir / "feasibility_results.csv").read_bytes() == orig_feas
    # Chain '=' is stripped from filename suffix -> clean feasibility_<id8>.csv.
    assert 'filename=feasibility_11111111.csv' in r2.headers.get("Content-Disposition", "")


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
let domReadyCbs = [];
let pageshowCount = 0;
const store = {
  'shortlist_scope1':
    '[3,-0,' +
    JSON.stringify([
      { j: '<img src=x onerror=alert(1)>', i: '0' },
      { j: 'bad-neg', i: -1 },
      { j: 'bad-str', i: '<script>x</script>' },
      { j: 'bad-bool', i: true },
      { j: 'bad-ws', i: '   ' },
      { j: 'bad-tab', i: '\\t\\n' },
      { j: 'bad-empty-arr', i: [] },
      { j: 'bad-arr', i: [5] },
      { j: 'bad-hex', i: '0x10' },
      { j: 'bad-sci', i: '1e2' },
      { j: 'bad-unsafe-int', i: 1e21 }
    ]).slice(1)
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
// Two-table DOM sharing data-idx="0" to test scoped viewer-row/mol-viewer lookup.
const viewerRows = {
  'viewer-row-scopeA-0': { style: { display: 'none' } },
  'viewer-row-scopeB-0': { style: { display: 'none' } }
};
const tablesById = {};
const mountedViewers = [];
function makeTableWrap(scope) {
  const listeners = [];
  const tableEl = {
    addEventListener(ev, fn) { if (ev === 'click') listeners.push(fn); },
    querySelectorAll() { return []; },
    querySelector() { return null; }
  };
  const tableId = 'cand-table-' + scope;
  tablesById[tableId] = tableEl;
  return {
    dataset: { scope, candTableId: tableId },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    _click(target) { listeners.forEach(fn => fn({ target })); }
  };
}
const wrapA = makeTableWrap('scopeA');
const wrapB = makeTableWrap('scopeB');

global.requestAnimationFrame = (fn) => fn();
global.window = {
  addEventListener(ev) { if (ev === 'pageshow') pageshowCount++; },
  initMolViewerFromUrl(viewerId, url) { mountedViewers.push([viewerId, url]); }
};
global.document = {
  body: { style: {} },
  addEventListener(ev, fn) { if (ev === 'DOMContentLoaded') domReadyCbs.push(fn); },
  getElementById(id) {
    if (id === 'campaign-modal-scope1') return fakeModal;
    return tablesById[id] || viewerRows[id] || null;
  },
  querySelectorAll(sel) {
    if (sel === '[data-cand-table-id]') return [wrapA, wrapB];
    return [];
  },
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
domReadyCbs.forEach(fn => fn());
const fakeBtnB = {
  dataset: { idx: '0', pdbUrl: '/jobs/b/cand/0.pdb' },
  textContent: 'View 3D',
  closest(sel) { return sel === '.view3d-btn' ? this : null; }
};
wrapB._click(fakeBtnB);
window.openCampaignModal('scope1');
process.stdout.write(JSON.stringify({
  domReadyCount: domReadyCbs.length,
  pageshowCount,
  texts: createdLis.map(el => el.textContent),
  rowADisplay: viewerRows['viewer-row-scopeA-0'].style.display,
  rowBDisplay: viewerRows['viewer-row-scopeB-0'].style.display,
  mountedViewers
}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    assert res["domReadyCount"] == 1
    assert res["pageshowCount"] == 1
    assert res["texts"] == [
        "Candidate 4",
        "Candidate 1",
        "Candidate 1 · sub-job <img src",
    ]
    assert res["rowADisplay"] == "none"
    assert res["rowBDisplay"] == ""
    assert res["mountedViewers"] == [["mol-viewer-scopeB-0", "/jobs/b/cand/0.pdb"]]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_hotspot_picker_js_no_double_click_bind_recovery_and_race_guards(tmp_path):
    js_src = (REPO_ROOT / "static" / "js" / "hotspot_picker.js").read_text(encoding="utf-8")
    harness = tmp_path / "hp_check.cjs"
    harness.write_text(
        """
let resizeAdds = 0;
let disposedCount = 0;
let pendingLoads = [];
let stagesCreated = [];

function makeComp(label) {
  return {
    label,
    addRepresentation: () => ({ setSelection() {}, setVisibility() {} }),
    autoView() {}
  };
}

class FakeStage {
  constructor() {
    this.clickHandlers = [];
    this.removed = [];
    this.signals = { clicked: { add: (fn) => this.clickHandlers.push(fn) } };
    stagesCreated.push(this);
  }
  handleResize() {}
  removeComponent(c) { this.removed.push(c.label); }
  dispose() { disposedCount++; }
  loadFile(file) {
    if (file.defer) {
      return new Promise((resolve, reject) => {
        pendingLoads.push({ name: file.name, resolve: () => resolve(makeComp(file.name)), reject });
      });
    }
    if (file.fail) return Promise.reject(new Error('bad pdb'));
    return Promise.resolve(makeComp(file.name));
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

  // Race A: slow bad upload 1 followed by fast good upload 2 -> stale reject must NOT dispose stage.
  picker._loadFile({ name: 'slow_bad.pdb', defer: true });
  picker._loadFile({ name: 'fast_good.pdb' });
  await new Promise(r => setTimeout(r, 10));
  pendingLoads.shift().reject(new Error('late failure'));
  await new Promise(r => setTimeout(r, 10));
  const raceAStageAlive = picker.stage === stagesCreated[0];
  const raceAComp = picker.component && picker.component.label;
  const raceADisposed = disposedCount;
  const raceANoErr = !viewerEl.innerHTML.includes('hotspot-viewer-error');

  // Race B: slow old upload followed by fast new upload -> stale resolve removed, component stays new.
  picker._loadFile({ name: 'slow_old.pdb', defer: true });
  picker._loadFile({ name: 'fast_new.pdb' });
  await new Promise(r => setTimeout(r, 10));
  pendingLoads.shift().resolve();
  await new Promise(r => setTimeout(r, 10));
  const raceBComp = picker.component && picker.component.label;
  const raceBRemovedSlowOld = stagesCreated[0].removed.includes('slow_old.pdb');

  // Failed upload -> disposes and nulls stage so subsequent upload creates a fresh stage.
  picker._loadFile({ name: 'bad.pdb', fail: true });
  await new Promise(r => setTimeout(r, 10));
  const stageAfterFail = picker.stage === null;
  const hadErrorMsg = viewerEl.innerHTML.includes('hotspot-viewer-error');

  picker._loadFile({ name: 'c.pdb' });
  await new Promise(r => setTimeout(r, 10));
  const clearedErrorMsg = !viewerEl.innerHTML.includes('hotspot-viewer-error');

  process.stdout.write(JSON.stringify({
    afterTwo,
    raceAStageAlive,
    raceAComp,
    raceADisposed,
    raceANoErr,
    raceBComp,
    raceBRemovedSlowOld,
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
    assert res["raceAStageAlive"] is True
    assert res["raceAComp"] == "fast_good.pdb"
    assert res["raceADisposed"] == 0
    assert res["raceANoErr"] is True
    assert res["raceBComp"] == "fast_new.pdb"
    assert res["raceBRemovedSlowOld"] is True
    assert res["disposedCount"] == 1
    assert res["stageAfterFail"] is True
    assert res["hadErrorMsg"] is True
    assert res["clearedErrorMsg"] is True
    assert res["stagesCount"] == 2
    assert res["recoveredClickHandlers"] == 1
    assert res["resizeAdds"] == 1


def test_base_and_wallet_templates_render_escaped_and_accept_topup_params(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WEBHOOK_SWEEP_ENABLED", "0")
    from flask import render_template, session
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True

    # 1. Adversarial analytics keys & user email in base.html must be JSON/URL escaped.
    with app.test_request_context("/"):
        session["user_email"] = "a'</script><script>alert(1)</script>@lab.org"
        html = render_template(
            "base.html",
            posthog_key="</script><script>alert('ph')</script>",
            posthog_host="https://us.i.posthog.com",
            ga4_measurement_id='G-1" onclick="alert(1)</script>',
            ranomics_user_id="uid'</script>",
        )
    assert "<script>alert('ph')</script>" not in html
    assert "<script>alert(1)</script>" not in html
    assert 'onclick="alert(1)' not in html
    assert "gtag/js?id=G-1%22%20onclick" in html

    # 2. wallet/overview.html renders topup=success and topup=cancelled banners.
    wallet_ctx = {
        "balance_usd": 25.0,
        "daily_spend_cap_usd": 100.0,
        "auto_reload_enabled": False,
        "auto_reload_threshold_usd": 10.0,
        "auto_reload_amount_usd": 25.0,
        "auto_reload_monthly_cap_usd": 100.0,
        "wallet_frozen": False,
        "spent_today_usd": 0.0,
        "spent_30d_usd": 0.0,
    }
    with app.test_request_context("/account/wallet?topup=success"):
        ok_html = render_template(
            "wallet/overview.html",
            wallet=wallet_ctx,
            recent_transactions=[],
            user_email="u@lab.org",
        )
    assert "Top up confirmed." in ok_html

    with app.test_request_context("/account/wallet?topup=cancelled"):
        cancel_html = render_template(
            "wallet/overview.html",
            wallet=wallet_ctx,
            recent_transactions=[],
            user_email="u@lab.org",
        )
    assert "Checkout cancelled." in cancel_html

    # 3. wallet/transactions.html URL-encodes filter_kind in pagination links.
    evil_kind = 'charge&page=99" onclick=alert(1)'
    with app.test_request_context("/account/wallet/transactions?page=2"):
        tx_html = render_template(
            "wallet/transactions.html",
            transactions=[
                {
                    "id": "tx-1",
                    "kind": "charge",
                    "amount_usd": -1.0,
                    "balance_after_usd": 24.0,
                    "created_at": "2026-12-21T12:00:00Z",
                }
            ],
            page=2,
            has_prev=True,
            has_next=True,
            total_count=50,
            filter_kind=evil_kind,
            tx_annotations={},
        )
    assert 'onclick=alert(1)' not in tx_html
    assert "kind=charge%26page%3D99%22%20onclick%3Dalert%281%29" in tx_html
