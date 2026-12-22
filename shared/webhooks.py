"""Signed asynchronous webhook delivery for the Platform API.

When a lab_campaigns row transitions, customers with a ``webhook_url``
set on the row receive a signed POST with the new state. Delivery is:

- **Async** — fired from a background daemon thread so the API response
  returns immediately.
- **Signed** — Stripe-style ``X-Ranomics-Signature: t=<ts>,v1=<hmac>``.
- **Idempotent on the receiver side** — payload includes a stable
  ``delivery_id`` (the webhook_deliveries.id), so receivers can dedup
  retries.
- **Persistent** — every attempt writes/updates a ``webhook_deliveries``
  row so an operator can audit failures.
- **Retried** — up to 5 attempts, exponential backoff
  (30s, 2min, 10min, 1h, 6h, then give up and stamp delivered_at).

Scope note
----------
This module ships an in-process thread-based dispatcher. That's fine
for the private alpha (a handful of subscribers, low transition volume).
The longer-term move is a separate cron worker that polls
``webhook_deliveries WHERE delivered_at IS NULL AND next_retry_at <= now()``
— the schema already supports that (and ``next_retry_at`` is indexed),
so the cutover is mechanical when needed.

Security
--------
- ``WEBHOOK_SIGNING_SECRET`` is required for signed delivery. Without
  it the dispatcher logs an error and refuses to fire — failing closed
  is the right move because an unsigned payload is indistinguishable
  from a malicious attacker hitting the receiver's URL.
- The signing scheme follows Stripe's docs so the customer-side
  verification code is well-known and easy to copy.
- Receivers are URL-fetched with a hard 8-second timeout to avoid a
  hung subscriber pinning a worker thread.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import certifi
import requests
import urllib3
from urllib3.exceptions import LocationParseError
from urllib3.util.url import parse_url as _urllib3_parse_url

from shared.credits import get_service_client

logger = logging.getLogger(__name__)

_TABLE = "webhook_deliveries"

# Backoff schedule (seconds). Indexed by attempts count *before* this
# delivery, so the first retry waits 30s after the failure, etc.
# After the schedule is exhausted, the row is stamped delivered_at
# with last_error retained — we don't keep retrying forever.
_BACKOFF_SECONDS = (30, 120, 600, 3600, 21600)
_MAX_ATTEMPTS = len(_BACKOFF_SECONDS) + 1  # 1 initial + 5 retries

_REQUEST_TIMEOUT_SECONDS = 8.0

# DNS lookup cap for validate_webhook_url_safe. The default Linux
# resolver timeout is ~30s, which lets a malicious hostname stall any
# request thread that hits this code path. 2 seconds is generous for
# any legitimate authoritative NS in the relevant geos.
_DNS_LOOKUP_TIMEOUT_SECONDS = float(
    os.environ.get("WEBHOOK_DNS_LOOKUP_TIMEOUT_SECONDS", "2.0")
)

# Concurrency cap on in-flight dispatch threads.
# Each thread sleeps up to 6h between retries, holds an HTTPS
# connection-pool slot, and runs the Supabase service client through
# 5 update calls per delivery. At Railway's RAM ceiling, unbounded
# threads turn a misbehaving subscriber into a service-wide RAM exhaustion
# vector. The semaphore is per-process — if Railway scales to N replicas,
# each replica gets its own pool of _MAX_INFLIGHT.
_MAX_INFLIGHT = int(os.environ.get("WEBHOOK_DISPATCH_MAX_INFLIGHT", "8"))
_dispatch_semaphore = threading.BoundedSemaphore(_MAX_INFLIGHT)

# Hard cap on non-2xx webhook response bytes read for error diagnostics
# so a malicious receiver cannot OOM a worker with a multi-GB response body.
_MAX_ERROR_BODY_BYTES = 4096

_CGNAT_V4 = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


class _RejectHTTPAdapter(requests.adapters.BaseAdapter):
    """Refuse cleartext http:// requests on the webhook delivery session."""

    def send(self, request, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN201
        raise UnsafeWebhookURLError(
            "webhook_url must use https:// (cleartext http is rejected)"
        )

    def close(self) -> None:
        return None


class _PinnedIPHTTPSAdapter(requests.adapters.HTTPAdapter):
    """HTTPS adapter that resolves, SSRF-validates, and pins the peer IP per request.

    Eliminates DNS-rebinding TOCTOU between validation and connect() while
    preserving the original ``Host`` header, TLS SNI (``server_hostname``),
    and certificate hostname verification (``assert_hostname``).
    """

    def send(  # noqa: PLR0913
        self,
        request,
        stream=False,
        timeout=None,
        verify=True,
        cert=None,
        proxies=None,
    ):
        orig_host, pinned_ips = _resolve_and_validate_webhook_url(request.url or "")
        if isinstance(timeout, urllib3.Timeout):
            u3_timeout = timeout
        elif isinstance(timeout, tuple):
            u3_timeout = urllib3.Timeout(connect=timeout[0], read=timeout[1])
        elif timeout is not None:
            u3_timeout = urllib3.Timeout(connect=timeout, read=timeout)
        else:
            u3_timeout = urllib3.Timeout(
                connect=_REQUEST_TIMEOUT_SECONDS,
                read=_REQUEST_TIMEOUT_SECONDS,
            )

        tls_host = orig_host.rstrip(".")
        host_header = f"[{orig_host}]" if ":" in orig_host else orig_host
        hdrs = {
            k: v
            for k, v in (request.headers or {}).items()
            if k.lower() != "host"
        }
        hdrs["Host"] = host_header

        ca_certs = verify if isinstance(verify, str) else certifi.where()

        # Try each validated IP in order (IPv4 preferred ahead of IPv6 for
        # dual-stack hosts on IPv4-only egress), failing over ONLY on
        # pre-transmit connect errors (never on TLS or read-timeout errors).
        for idx, pinned_ip in enumerate(pinned_ips):
            is_last = idx == len(pinned_ips) - 1
            pool = urllib3.HTTPSConnectionPool(
                host=pinned_ip,
                port=443,
                assert_hostname=tls_host,
                server_hostname=tls_host,
                cert_reqs="CERT_REQUIRED",
                ca_certs=ca_certs,
                maxsize=1,
            )
            try:
                raw_resp = pool.urlopen(
                    request.method,
                    request.path_url,
                    body=request.body,
                    headers=hdrs,
                    retries=False,
                    redirect=False,
                    assert_same_host=False,
                    preload_content=False,
                    decode_content=False,
                    timeout=u3_timeout,
                )
                resp = self.build_response(request, raw_resp)
            except UnsafeWebhookURLError:
                pool.close()
                raise
            except urllib3.exceptions.SSLError as exc:
                pool.close()
                raise requests.exceptions.SSLError(exc, request=request) from exc
            except (urllib3.exceptions.NewConnectionError, OSError) as exc:
                pool.close()
                if not is_last:
                    continue
                raise requests.exceptions.ConnectionError(
                    exc, request=request
                ) from exc
            except urllib3.exceptions.ConnectTimeoutError as exc:
                pool.close()
                if not is_last:
                    continue
                raise requests.exceptions.ConnectTimeout(
                    exc, request=request
                ) from exc
            except urllib3.exceptions.ReadTimeoutError as exc:
                pool.close()
                raise requests.exceptions.ReadTimeout(
                    exc, request=request
                ) from exc
            except urllib3.exceptions.TimeoutError as exc:
                pool.close()
                raise requests.exceptions.Timeout(
                    exc, request=request
                ) from exc
            except urllib3.exceptions.HTTPError as exc:
                pool.close()
                raise requests.exceptions.ConnectionError(
                    exc, request=request
                ) from exc
            except Exception:
                pool.close()
                raise

            orig_close = resp.close

            def _close_with_pool(_orig=orig_close, _pool=pool) -> None:
                try:
                    _orig()
                finally:
                    _pool.close()

            resp.close = _close_with_pool  # type: ignore[method-assign]
            return resp

        raise UnsafeWebhookURLError(
            "webhook_url host could not be resolved: no address records"
        )


# Process-wide HTTP session pinned to validated IPs; trust_env=False prevents
# HTTP(S)_PROXY environment variables from bypassing IP pinning.
_session = requests.Session()
_session.trust_env = False
_session.mount("https://", _PinnedIPHTTPSAdapter())
_session.mount("http://", _RejectHTTPAdapter())


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


def _signing_secret() -> Optional[str]:
    """Global env-var fallback signing secret.

    Used only when per-tenant secret resolution (CR-01) returns None —
    typically a pre-CR-01 row whose ``owner_user_id`` is missing from
    the payload, or a tenant that hasn't been backfilled yet. Live use
    of this path beyond the transition window indicates a tenant who
    never minted their first webhook secret.
    """
    return (os.environ.get("WEBHOOK_SIGNING_SECRET") or "").strip() or None


def _resolve_signing_secret(*, owner_user_id: Optional[str]) -> Optional[str]:
    """Pick the HMAC secret to sign a delivery with.

    CR-01: per-tenant secret takes precedence over the global env-var
    fallback. The env-var path exists only for the rollout window — once
    every active tenant has rotated, the global secret can be unset.

    Returns None when both lookups fail; the caller refuses to fire so
    an unsigned payload never reaches a customer endpoint.
    """
    if owner_user_id:
        # Local import keeps shared.webhooks importable in test harnesses
        # that stub shared.api_keys before importing.
        from shared.api_keys import resolve_webhook_secret

        per_tenant = resolve_webhook_secret(user_id=owner_user_id)
        if per_tenant:
            return per_tenant
        logger.warning(
            "webhook: per-tenant secret missing for user %s; falling back "
            "to global WEBHOOK_SIGNING_SECRET (CR-01 transition window)",
            owner_user_id,
        )
    return _signing_secret()


def sign_payload(timestamp: int, body: bytes, secret: str) -> str:
    """Return the ``v1`` HMAC for a webhook payload.

    Stripe scheme: ``HMAC_SHA256(secret, f"{timestamp}.{body}")``,
    hex-encoded.
    """
    signed = f"{timestamp}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()


def format_signature_header(timestamp: int, v1: str) -> str:
    """Format the ``X-Ranomics-Signature`` header value."""
    return f"t={timestamp},v1={v1}"


def verify_signature(
    header_value: str,
    body: bytes,
    secret: str,
    *,
    tolerance_seconds: int = 300,
) -> bool:
    """Constant-time verification of an incoming signature header.

    Provided here so an internal receiver (or a test) can reuse the
    same code path the customer would.
    """
    if not header_value or not secret:
        return False
    parts = {}
    for piece in header_value.split(","):
        if "=" in piece:
            k, _, v = piece.strip().partition("=")
            parts[k.strip()] = v.strip()
    try:
        ts = int(parts.get("t", "0"))
    except (TypeError, ValueError):
        return False
    v1 = parts.get("v1", "")
    if not ts or not v1:
        return False
    if abs(time.time() - ts) > tolerance_seconds:
        return False
    expected = sign_payload(ts, body, secret)
    return hmac.compare_digest(expected.encode("utf-8"), v1.encode("utf-8"))


# ---------------------------------------------------------------------------
# Delivery ledger
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Webhook URL safety (FIX #14 from the validation review).
#
# An attacker-controlled webhook_url can be pointed at:
#   - Cloud metadata endpoints (169.254.169.254 → AWS / 100.100.100.200 → Alibaba)
#   - Railway's internal CIDR (100.64.0.0/10) or other private networks
#   - localhost / loopback (127.0.0.0/8) / link-local / multicast
#   - Cleartext HTTP (signature verification still works on the receiver,
#     but the body is observable on the path)
#
# Each delivery's `last_error` column captures up to 200 chars of the
# response body, so any HTTP 200 from an internal endpoint leaks data
# back to the attacker. We reject these at validation time. Hostname
# resolution happens at dispatch time too because DNS rebinding can flip
# an allowed name to a private IP after the URL is stored.
# ---------------------------------------------------------------------------


def _ip_is_private_or_special(
    ip: "ipaddress.IPv4Address | ipaddress.IPv6Address",
) -> bool:
    # Scoped IPv6 addresses (e.g. %eth0) target link/interface-local scope and
    # must never be accepted even when the base prefix looks global.
    if getattr(ip, "scope_id", None):
        return True
    # Unwrap IPv4-mapped IPv6 (::ffff:a.b.c.d) and judge the embedded IPv4 by the
    # IPv4 rules below, which are the ones that actually describe the
    # destination. Do NOT trust the wrapper's own flags: CPython has drifted
    # across patch releases (3.13.0 reports ::ffff:100.64.1.1 as is_reserved,
    # 3.13.14 does not), and the RFC6598 check below is IPv4-only, so on 3.13.14
    # the mapped form of CGNAT passed the guard entirely. Unwrapping makes the
    # rejection intentional instead of an accident of the interpreter's build.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return _ip_is_private_or_special(mapped)
    sixtofour = getattr(ip, "sixtofour", None)
    if sixtofour is not None and _ip_is_private_or_special(sixtofour):
        return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None:
        server_ip, client_ip = teredo
        if _ip_is_private_or_special(server_ip) or _ip_is_private_or_special(client_ip):
            return True
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            return True
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in _CGNAT_V4:
            return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
        or not ip.is_global
    ):
        return True
    return False


# RFC1918 + RFC6598 (CGNAT, used by Railway) + RFC4291 (IPv6 unique-local /
# link-local) + NAT64 / 6to4 / Teredo + loopback + link-local + multicast +
# non-global special ranges.
def _is_private_or_special_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return True  # Reject anything that isn't a real IP
    return _ip_is_private_or_special(ip)


class UnsafeWebhookURLError(ValueError):
    """Raised when a webhook_url fails the SSRF guard."""


def _resolve_addrinfo_bounded(host: str, timeout: float) -> list:
    """Resolve ``host`` with a hard wall-clock cap, thread-safely.

    ``socket.getaddrinfo`` has no per-call timeout and the only global
    knob (``socket.setdefaulttimeout``) is process-wide, so bounding it
    that way races across concurrent dispatch threads and can corrupt the
    default for unrelated sockets. Instead we run the lookup in a daemon
    worker joined for ``timeout`` seconds. On timeout we raise and let the
    orphaned worker finish on its own (bounded by the OS resolver, and
    only reachable for a deliberately-slow malicious host, which is
    rejected regardless). No process-wide state is touched.
    """
    box: dict = {}

    def _worker() -> None:
        try:
            box["addrinfo"] = socket.getaddrinfo(
                host, None, proto=socket.IPPROTO_TCP
            )
        except Exception as exc:  # noqa: BLE001 — surfaced via box below
            box["error"] = exc

    worker = threading.Thread(
        target=_worker, name="webhook-dns", daemon=True
    )
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise UnsafeWebhookURLError(
            f"webhook_url DNS lookup timed out after {timeout}s"
        )
    exc = box.get("error")
    if isinstance(exc, socket.gaierror):
        logger.warning("webhook_url DNS lookup failed for %s: %s", host, exc)
        raise UnsafeWebhookURLError("webhook_url host could not be resolved")
    if exc is not None:
        logger.warning("webhook_url host resolution failed for %s: %s", host, exc)
        raise UnsafeWebhookURLError("webhook_url host resolution failed")
    return box.get("addrinfo") or []


def _resolve_and_validate_webhook_url(url: str) -> tuple[str, list[str]]:
    """Validate ``url`` and return ``(hostname, ordered_pinned_ips)`` for safe dispatch."""
    if not isinstance(url, str) or not url:
        raise UnsafeWebhookURLError("webhook_url is empty")
    if "\\" in url or any(c <= "\x20" or "\x7f" <= c <= "\x9f" for c in url):
        raise UnsafeWebhookURLError("webhook_url contains disallowed characters")
    try:
        parsed = _urllib3_parse_url(url)
        port = parsed.port
    except (LocationParseError, ValueError) as exc:
        logger.warning("webhook_url failed URL parsing: %s", exc)
        raise UnsafeWebhookURLError("webhook_url is not a valid URL") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise UnsafeWebhookURLError(
            "webhook_url must use https:// (cleartext http is rejected)"
        )
    if parsed.auth is not None or "@" in url.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]:
        raise UnsafeWebhookURLError(
            "webhook_url must not embed credentials"
        )
    # Validate port BEFORE DNS resolution so malformed or non-443 ports fail
    # fast without issuing outbound DNS queries.
    if port is not None and port != 443:
        raise UnsafeWebhookURLError(
            "webhook_url must use the default https port (443)"
        )
    raw_host = (parsed.host or "").strip()
    host = (
        raw_host[1:-1]
        if raw_host.startswith("[") and raw_host.endswith("]")
        else raw_host
    )
    if not host or not host.rstrip(".") or "%" in host:
        raise UnsafeWebhookURLError("webhook_url is missing a valid host")

    # IP-literal vs hostname dispatch. The `try` is narrow — only the
    # `ip_address()` call goes inside — because UnsafeWebhookURLError IS a
    # ValueError; if we wrap the rejection raise in the same try/except,
    # the rejection gets swallowed and execution falls through to the DNS
    # path.
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if _is_private_or_special_ip(host):
            raise UnsafeWebhookURLError(
                "webhook_url targets a private or special-use IP"
            )
        return host, [host]

    # FIX HI-05: socket.getaddrinfo has no per-call timeout argument and
    # inherits the OS resolver's default (often 30s on Linux). A
    # malicious caller can submit a hostname whose authoritative DNS is
    # intentionally slow and stall the request thread for the full
    # default. FIX #15 (cso/REVIEW audit): bound the lookup in a worker
    # thread joined with a timeout, NOT via socket.setdefaulttimeout —
    # that is process-wide, and under concurrent webhook dispatch the
    # save/restore raced and could leave every other socket op in the
    # process (Supabase/Stripe/Modal) stuck with a 2s default.
    addrinfo = _resolve_addrinfo_bounded(host, _DNS_LOOKUP_TIMEOUT_SECONDS)
    if not addrinfo:
        raise UnsafeWebhookURLError(
            "webhook_url host could not be resolved: no address records"
        )
    # Every record must be public. A multi-A / dual-stack response with a
    # single private entry is treated as unsafe (a sometimes-public DNS
    # rebinding attack lands here). Preserve all unique validated IPs with
    # IPv4 ordered before IPv6 so dual-stack hosts work cleanly on IPv4-only
    # container egress while retaining failover across multiple records.
    v4_ips: list[str] = []
    v6_ips: list[str] = []
    seen: set[str] = set()
    for entry in addrinfo:
        addr = entry[4][0]
        if _is_private_or_special_ip(addr):
            logger.warning(
                "webhook_url host %s resolved to private or special-use IP %s",
                host,
                addr,
            )
            raise UnsafeWebhookURLError(
                "webhook_url host resolves to a private or special-use IP"
            )
        if addr in seen:
            continue
        seen.add(addr)
        parsed_ip = ipaddress.ip_address(addr)
        if isinstance(parsed_ip, ipaddress.IPv4Address):
            v4_ips.append(addr)
        else:
            v6_ips.append(addr)
    # Cap candidate connect targets after validating ALL returned records so a
    # hostile DNS server returning dozens of blackholed IPs cannot multiply the
    # connect timeout unboundedly.
    ordered_ips = (v4_ips + v6_ips)[:6]
    if not ordered_ips:
        raise UnsafeWebhookURLError(
            "webhook_url host could not be resolved: no address records"
        )
    return host, ordered_ips


def validate_webhook_url_safe(url: str) -> None:
    """Validate that ``url`` is safe to POST to from the server.

    Raises :class:`UnsafeWebhookURLError` on:
      - Missing or malformed URL
      - http:// scheme (cleartext)
      - URL contains credentials (user:pass@ form)
      - Host is a private IP, loopback, link-local, multicast, etc.
      - Host resolves to a private/loopback/link-local IP via DNS
      - Non-default port outside the standard set (443 only allowed)

    The check runs at submission time AND immediately before dispatch
    (DNS rebinding defence). Service-internal callers MUST NOT bypass.
    """
    _resolve_and_validate_webhook_url(url)


# ---------------------------------------------------------------------------
# Delivery ledger
# ---------------------------------------------------------------------------


def _enqueue_delivery(
    *,
    delivery_id: str,
    campaign_id: str,
    target_url: str,
    event_type: str,
    payload: dict[str, Any],
) -> Optional[str]:
    """Insert a webhook_deliveries row with a caller-supplied id.

    The id is generated by ``dispatch_webhook`` BEFORE the row insert so
    it can be baked into the signed payload (FIX #4 from validation
    review). Returns the id on success, None on DB failure.
    """
    client = get_service_client()
    if client is None:
        logger.warning("webhook enqueue: service client unavailable")
        return None
    row = {
        "id": delivery_id,
        "campaign_id": campaign_id,
        "target_url": target_url,
        "event_type": event_type,
        "payload": payload,
        "next_retry_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        response = client.table(_TABLE).insert(row).execute()
    except Exception:
        logger.error("webhook enqueue: insert failed", exc_info=True)
        return None
    rows = list(getattr(response, "data", None) or [])
    if not rows:
        return None
    return str(rows[0]["id"])


def _update_delivery(
    *,
    delivery_id: str,
    attempts: int,
    delivered_at: Optional[datetime] = None,
    last_error: Optional[str] = None,
    next_retry_at: Optional[datetime] = None,
) -> None:
    client = get_service_client()
    if client is None:
        return
    patch: dict[str, Any] = {"attempts": attempts}
    if delivered_at is not None:
        patch["delivered_at"] = delivered_at.isoformat()
    if last_error is not None:
        patch["last_error"] = last_error[:2000]
    if next_retry_at is not None:
        patch["next_retry_at"] = next_retry_at.isoformat()
    try:
        client.table(_TABLE).update(patch).eq("id", delivery_id).execute()
    except Exception:
        logger.warning("webhook update failed for %s", delivery_id, exc_info=True)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def _post_once(target_url: str, body: bytes, signature: str) -> tuple[bool, str]:
    headers = {
        "Content-Type": "application/json",
        "X-Ranomics-Signature": signature,
        "User-Agent": "Ranomics-Webhook/1.0",
    }
    try:
        resp = _session.post(
            target_url,
            data=body,
            headers=headers,
            timeout=_REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,  # No 30x to attacker-chosen targets.
            stream=True,
        )
    except UnsafeWebhookURLError:
        # Re-raise SSRF / connect-time DNS rebind rejections so _dispatch_once
        # marks the delivery terminally blocked instead of retrying.
        raise
    except requests.RequestException as exc:
        return (False, f"requests error: {exc}")
    except Exception as exc:
        # FIX ME-02 (fresh-review): a non-requests exception here would
        # bubble out of _dispatch_loop and kill the worker thread, leaving
        # the webhook_deliveries row orphaned with no retry. Catch broadly
        # and convert to a normal failure return so the row records
        # last_error and the dispatch loop schedules the next retry.
        return (False, f"unexpected error: {exc.__class__.__name__}: {exc}")
    try:
        if 200 <= resp.status_code < 300:
            return (True, f"http {resp.status_code}")
        # Capture a short snippet without buffering unbounded response bodies
        # into memory (OOM DoS protection). Decoding can also raise on bogus
        # charsets or malformed bytes; contain those too.
        try:
            iter_fn = getattr(resp, "iter_content", None)
            if callable(iter_fn):
                chunks: list[bytes] = []
                read_bytes = 0
                for chunk in iter_fn(chunk_size=1024):
                    if not chunk:
                        continue
                    remaining = _MAX_ERROR_BODY_BYTES - read_bytes
                    if remaining <= 0:
                        break
                    chunks.append(chunk[:remaining])
                    read_bytes += len(chunks[-1])
                    if read_bytes >= _MAX_ERROR_BODY_BYTES:
                        break
                encoding = getattr(resp, "encoding", None) or "utf-8"
                snippet = b"".join(chunks).decode(encoding, errors="replace")[:200]
            else:
                snippet = (resp.text or "")[:200]
        except Exception:
            snippet = "<response body undecodable>"
        return (False, f"http {resp.status_code}: {snippet}")
    finally:
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _dispatch_once(
    *,
    delivery_id: str,
    target_url: str,
    payload: dict[str, Any],
    prior_attempts: int = 0,
) -> None:
    """Run a SINGLE delivery attempt and reschedule.

    CR-02 (fresh-review): the prior implementation looped in-thread with
    ``time.sleep(wait_seconds)`` between attempts, holding a semaphore
    slot for up to 7.2 hours and losing every retry on a Railway
    redeploy (the in-thread sleep dies with the worker). We now:

      1. Run exactly ONE POST attempt per call.
      2. On success: stamp ``delivered_at``.
      3. On failure with retries left: update ``next_retry_at`` and
         return. The cron sweep picks the row back up when due.
      4. On failure past the schedule: stamp ``delivered_at`` (with
         ``last_error`` retained for the audit trail).

    ``prior_attempts`` is the number of attempts ALREADY recorded on the
    row before this call. The cron sweep passes ``row["attempts"]``; the
    inline first-fire from ``dispatch_webhook`` passes 0.

    CR-01: the signing secret is resolved per-tenant from
    ``payload["owner_user_id"]`` with a fallback to the global env var
    for rows enqueued before the migration. Refusing to fire when both
    lookups fail is intentional — an unsigned payload reaching a
    customer endpoint is indistinguishable from an attacker hitting it.
    """
    owner_user_id = payload.get("owner_user_id") if isinstance(payload, dict) else None
    secret = _resolve_signing_secret(owner_user_id=owner_user_id)
    if not secret:
        logger.error(
            "webhook dispatch refused: no signing secret available "
            "(delivery_id=%s, owner_user_id=%s)",
            delivery_id,
            owner_user_id,
        )
        _update_delivery(
            delivery_id=delivery_id,
            attempts=_MAX_ATTEMPTS,
            delivered_at=datetime.now(timezone.utc),
            last_error=(
                "no signing secret available: per-tenant secret missing "
                "and WEBHOOK_SIGNING_SECRET fallback not configured"
            ),
        )
        return

    # FIX HI-02 (fresh-review): re-validate at every attempt so a
    # DNS-rebinding attacker can't flip the host between the original
    # enqueue and a later retry.
    try:
        validate_webhook_url_safe(target_url)
    except UnsafeWebhookURLError as exc:
        _update_delivery(
            delivery_id=delivery_id,
            attempts=prior_attempts,
            delivered_at=datetime.now(timezone.utc),
            last_error=f"rebind blocked at attempt {prior_attempts}: {exc}",
        )
        return

    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ts = int(time.time())
    sig = format_signature_header(ts, sign_payload(ts, body, secret))
    try:
        ok, message = _post_once(target_url, body, sig)
    except UnsafeWebhookURLError as exc:
        _update_delivery(
            delivery_id=delivery_id,
            attempts=prior_attempts,
            delivered_at=datetime.now(timezone.utc),
            last_error=f"rebind blocked at attempt {prior_attempts}: {exc}",
        )
        return
    attempts = prior_attempts + 1

    if ok:
        _update_delivery(
            delivery_id=delivery_id,
            attempts=attempts,
            delivered_at=datetime.now(timezone.utc),
            last_error=None,
        )
        return

    if prior_attempts < len(_BACKOFF_SECONDS):
        wait_seconds = _BACKOFF_SECONDS[prior_attempts]
        next_at = datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
        _update_delivery(
            delivery_id=delivery_id,
            attempts=attempts,
            last_error=message,
            next_retry_at=next_at,
        )
        return
    # Out of retries. Stamp delivered_at so the queue forgets it.
    _update_delivery(
        delivery_id=delivery_id,
        attempts=attempts,
        delivered_at=datetime.now(timezone.utc),
        last_error=message,
    )


def _bounded_dispatch(
    *,
    delivery_id: str,
    target_url: str,
    payload: dict[str, Any],
    prior_attempts: int = 0,
) -> None:
    """Wrap ``_dispatch_once`` in the concurrency semaphore.

    If the semaphore can't be acquired immediately (too many in-flight
    deliveries), we stamp the row with a near-future ``next_retry_at``
    so the cron sweep picks it up shortly. Unlike the prior single-
    attempt-with-sleeps model, a backpressure event no longer orphans
    the row (CR-02 fresh-review): the sweep is the source of truth for
    "what's still pending."
    """
    if not _dispatch_semaphore.acquire(blocking=False):
        logger.warning(
            "webhook dispatch backpressure: %s queued (cap=%d in-flight)",
            delivery_id,
            _MAX_INFLIGHT,
        )
        _update_delivery(
            delivery_id=delivery_id,
            attempts=prior_attempts,
            last_error=(
                f"backpressure: dispatch capacity ({_MAX_INFLIGHT}) saturated; "
                "queued for cron sweep"
            ),
            next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        )
        return
    try:
        _dispatch_once(
            delivery_id=delivery_id,
            target_url=target_url,
            payload=payload,
            prior_attempts=prior_attempts,
        )
    finally:
        _dispatch_semaphore.release()


# ---------------------------------------------------------------------------
# Cron sweep (CR-02 fresh-review)
# ---------------------------------------------------------------------------


def sweep_due_deliveries(*, limit: int = 50) -> int:
    """Pick up to ``limit`` ready-to-fire deliveries and dispatch each.

    CR-02: a Railway redeploy used to lose every in-thread retry sleep,
    silently orphaning rows. This sweep replaces the in-thread sleep
    model. It runs from an APScheduler tick (or any other cron) and:

      1. Calls the ``claim_due_webhook_deliveries`` RPC to atomically
         lease rows whose ``next_retry_at`` has elapsed. The RPC bumps
         ``next_retry_at`` by a 90s lease so a peer worker (or the next
         tick) won't double-fire if this worker crashes mid-dispatch.
      2. For each leased row, calls ``_bounded_dispatch`` with the
         stored payload. The dispatcher either stamps ``delivered_at``
         on success or writes a new ``next_retry_at`` on failure.
      3. Rows that have already burned through the backoff schedule
         (``attempts >= _MAX_ATTEMPTS``) are stamped ``delivered_at``
         to drop them from the queue.

    Returns the number of rows dispatched on this tick. Caller logs the
    count for operator visibility.
    """
    client = get_service_client()
    if client is None:
        logger.warning("sweep_due_deliveries: service client unavailable")
        return 0
    try:
        response = client.rpc(
            "claim_due_webhook_deliveries",
            {"p_limit": max(1, min(int(limit), 500))},
        ).execute()
    except Exception:
        logger.error("sweep_due_deliveries: RPC failed", exc_info=True)
        return 0

    rows = list(getattr(response, "data", None) or [])
    if not rows:
        return 0

    dispatched = 0
    for row in rows:
        try:
            delivery_id = str(row["id"])
            target_url = row.get("target_url")
            payload = row.get("payload") or {}
            attempts = int(row.get("attempts") or 0)
        except (KeyError, TypeError, ValueError):
            logger.warning("sweep: malformed row, skipping: %r", row)
            continue

        if not target_url:
            # Row has no target — shouldn't happen, but don't loop on it.
            _update_delivery(
                delivery_id=delivery_id,
                attempts=attempts,
                delivered_at=datetime.now(timezone.utc),
                last_error="row has no target_url; dropped from queue",
            )
            continue

        if attempts >= _MAX_ATTEMPTS:
            # Already past the schedule; drop from queue.
            _update_delivery(
                delivery_id=delivery_id,
                attempts=attempts,
                delivered_at=datetime.now(timezone.utc),
                last_error=row.get("last_error") or "max attempts reached",
            )
            continue

        # Dispatch on a daemon thread so a slow subscriber doesn't stall
        # the sweep. The semaphore caps concurrent in-flight dispatches.
        thread = threading.Thread(
            target=_bounded_dispatch,
            kwargs={
                "delivery_id": delivery_id,
                "target_url": target_url,
                "payload": payload,
                "prior_attempts": attempts,
            },
            name=f"webhook-sweep-{delivery_id[:8]}",
            daemon=True,
        )
        thread.start()
        dispatched += 1

    if dispatched:
        logger.info("webhook sweep dispatched %d row(s)", dispatched)
    return dispatched


_webhook_scheduler = None
_webhook_scheduler_lock = threading.Lock()


def webhook_sweep_enabled() -> bool:
    """True when both the Platform API and webhook retry sweep are enabled.

    ``WEBHOOK_SWEEP_ENABLED`` defaults to ``"1"`` whenever
    ``ENABLE_PLATFORM_API="1"`` (with ``WEBHOOK_SWEEP_ENABLED="0"`` acting as
    the kill switch), matching the historical ``app.py`` contract.
    """
    return (
        os.environ.get("ENABLE_PLATFORM_API", "").strip() == "1"
        and os.environ.get("WEBHOOK_SWEEP_ENABLED", "1").strip() == "1"
    )


def _resolve_sweep_interval_seconds() -> int:
    raw = os.environ.get("WEBHOOK_SWEEP_INTERVAL_SECONDS", "").strip()
    try:
        interval = int(raw) if raw else 60
    except (TypeError, ValueError):
        logger.warning(
            "Invalid WEBHOOK_SWEEP_INTERVAL_SECONDS=%r; falling back to 60s.",
            raw,
        )
        interval = 60
    return max(10, interval)  # floor; below 10s risks hammering the DB


def start_webhook_sweep_scheduler() -> bool:
    """Start the in-process webhook retry APScheduler if enabled (idempotent).

    Called after ``os.fork()`` by the single elected gunicorn leader worker
    (``gunicorn.conf.py::post_fork``) rather than inside ``app.py::create_app``
    so preloaded masters, short-lived ``flask`` CLI commands, and unit tests
    never spawn background scheduler threads. Returns ``True`` iff a scheduler
    is running in this process.
    """
    global _webhook_scheduler
    if not webhook_sweep_enabled():
        return False
    with _webhook_scheduler_lock:
        if _webhook_scheduler is not None and getattr(
            _webhook_scheduler, "running", False
        ):
            return True
        try:
            from apscheduler.schedulers.background import (  # noqa: PLC0415
                BackgroundScheduler,
            )

            sweep_interval = _resolve_sweep_interval_seconds()
            scheduler = BackgroundScheduler(
                timezone="UTC",
                daemon=True,
                job_defaults={
                    "coalesce": True,  # drop missed ticks, don't pile up
                    "max_instances": 1,  # one sweep at a time per replica
                },
            )
            scheduler.add_job(
                sweep_due_deliveries,
                trigger="interval",
                seconds=sweep_interval,
                id="webhook-sweep",
                next_run_time=datetime.now(timezone.utc)
                + timedelta(seconds=sweep_interval),
            )
            scheduler.start()
            _webhook_scheduler = scheduler
            logger.info(
                "Webhook sweep started (interval=%ds)",
                sweep_interval,
            )
            return True
        except Exception:
            logger.error(
                "Webhook sweep failed to start; "
                "deliveries that backpressure or fail their first attempt "
                "will not be retried until a manual sweep runs.",
                exc_info=True,
            )
            return False


def stop_webhook_sweep_scheduler() -> None:
    """Stop the in-process webhook retry scheduler without blocking exit."""
    global _webhook_scheduler
    with _webhook_scheduler_lock:
        scheduler = _webhook_scheduler
        _webhook_scheduler = None
    if scheduler is None:
        return
    try:
        scheduler.shutdown(wait=False)
    except Exception:
        logger.warning(
            "Webhook sweep scheduler shutdown failed.", exc_info=True
        )


def dispatch_webhook(
    *,
    campaign_id: str,
    event_type: str,
    payload: dict[str, Any],
    target_url: Optional[str],
    owner_user_id: Optional[str] = None,
) -> Optional[str]:
    """Fire-and-forget a signed webhook.

    Returns the ``delivery_id`` or None when delivery cannot start (no URL,
    no service client, no signing secret, unsafe target). The actual POST
    runs on a daemon thread bounded by a per-process semaphore so a single
    misbehaving subscriber cannot exhaust process RAM.

    The signed body INCLUDES the delivery_id so receivers can dedup
    retries — FIX #4 from the validation review. The id is minted here
    BEFORE row insert so the persisted payload (in webhook_deliveries.
    payload) and the signed bytes both reference the same id.

    CR-01: ``owner_user_id`` is grafted onto the signed payload so the
    receiver can cross-check "is this event really for me?" before
    acting on it, and so the sweep can resolve the per-tenant signing
    secret from the persisted row.
    """
    if not target_url:
        return None
    secret_for_check = _resolve_signing_secret(owner_user_id=owner_user_id)
    if not secret_for_check:
        logger.error(
            "dispatch_webhook refused: no signing secret available "
            "(campaign_id=%s, owner_user_id=%s)",
            campaign_id,
            owner_user_id,
        )
        return None

    # Re-validate at dispatch time. URL was validated when stored, but
    # DNS rebinding can flip a once-safe host to an internal IP after
    # the row was written. Same code path, no bypass.
    try:
        validate_webhook_url_safe(target_url)
    except UnsafeWebhookURLError as exc:
        logger.warning(
            "dispatch_webhook refused: unsafe target_url (campaign=%s): %s",
            campaign_id,
            exc,
        )
        return None

    # Mint id locally so we can bake it into the signed payload before
    # persisting (FIX #4). CR-01: also graft owner_user_id so the sweep
    # can resolve the per-tenant signing secret from the persisted row,
    # and so the receiver can cross-check ownership.
    delivery_id = str(uuid.uuid4())
    signed_payload = {**payload, "delivery_id": delivery_id}
    if owner_user_id:
        signed_payload["owner_user_id"] = owner_user_id

    written = _enqueue_delivery(
        delivery_id=delivery_id,
        campaign_id=campaign_id,
        target_url=target_url,
        event_type=event_type,
        payload=signed_payload,
    )
    if written is None:
        return None

    thread = threading.Thread(
        target=_bounded_dispatch,
        kwargs={
            "delivery_id": delivery_id,
            "target_url": target_url,
            "payload": signed_payload,
        },
        name=f"webhook-dispatch-{delivery_id[:8]}",
        daemon=True,
    )
    thread.start()
    return delivery_id
