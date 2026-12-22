"""Supabase-backed authentication helpers for the Ranomics tools hub.

Lifted from epitope-scout/analysis/auth.py and adapted to use the shared
Supabase client factory in shared.supabase_client. The tools hub shares
Epitope Scout's Supabase project (one user base across all Ranomics tools).

Provides:
  - verify_login(email, password)
  - register_user(email, password, *, signup_context)
  - reset_password(email)
  - update_password(access_token, refresh_token, new_password)
  - issue_signup_token() / consume_signup_token()
  - login_required — Flask route decorator

Requires these environment variables:
  SUPABASE_URL         — Supabase project URL
  SUPABASE_KEY         — Supabase publishable/anon key
                         (SUPABASE_ANON_KEY also accepted)
  SESSION_SECRET_KEY   — Flask session signing secret
"""

import logging
import os
import secrets
import time
from dataclasses import dataclass
from functools import wraps
from typing import Optional

from flask import (
    current_app,
    has_app_context,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.exceptions import HTTPException
from werkzeug.routing import RequestRedirect
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from shared.supabase_client import get_supabase_client

# Emails that bypass the public-user gate on /admin/* routes.
STAFF_EMAILS: frozenset[str] = frozenset({"leo@ranomics.com"})


def is_staff_email(email: Optional[str]) -> bool:
    """True when ``email`` matches ``STAFF_EMAILS`` (case-insensitive, trimmed)."""
    if not isinstance(email, str):
        return False
    normalized = email.strip().lower()
    if not normalized:
        return False
    return normalized in {
        e.strip().lower() for e in STAFF_EMAILS if isinstance(e, str) and e.strip()
    }

# Form-submit guards on /signup.
#   MIN_FILL_SECONDS  Floor on time-to-submit. Effectively disabled
#                     (0) because the floor was false-positiving real
#                     prospects whose password manager auto-filled and
#                     submitted in <2s. Honeypot + signed token are
#                     the load-bearing bot defenses; the timing floor
#                     was the cheapest one to lose.
#   MAX_FILL_SECONDS  Reject stale tokens. After this, the form is
#                     re-fetched so the timestamp cannot be replayed.
MIN_FILL_SECONDS: int = 0
MAX_FILL_SECONDS: int = 3600

SIGNUP_TOKEN_SALT: str = "signup-form-render"
RESET_TOKEN_SALT: str = "tools-hub-reset-v1"

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Signup-form timing token (signed with the Flask session secret)
# ---------------------------------------------------------------------------


# Process-stable fallback secret for local dev / offline tests when neither
# SESSION_SECRET_KEY nor current_app.config["SECRET_KEY"] is set. Never use a
# static, guessable string literal.
_PROCESS_FALLBACK_SECRET: str = secrets.token_hex(32)


def _timing_secret() -> str:
    """Return the signing key for signup/reset timing tokens."""
    env_secret = (os.environ.get("SESSION_SECRET_KEY") or "").strip()
    if env_secret:
        return env_secret
    if has_app_context():
        app_secret = current_app.config.get("SECRET_KEY")
        if isinstance(app_secret, bytes):
            decoded = app_secret.decode("latin-1").strip()
            if decoded:
                return decoded
        elif isinstance(app_secret, str) and app_secret.strip():
            return app_secret.strip()
    return _PROCESS_FALLBACK_SECRET


def _signup_serializer() -> URLSafeTimedSerializer:
    """Return a serializer keyed on the Flask session secret.

    Falls back to a process-stable random secret in local dev so the
    helper does not crash without env vars; in production
    SESSION_SECRET_KEY is always set.
    """
    return URLSafeTimedSerializer(_timing_secret(), salt=SIGNUP_TOKEN_SALT)


def issue_signup_token() -> str:
    """Return a fresh signed timestamp for the signup form."""
    return _signup_serializer().dumps({"t": int(time.time())})


def consume_signup_token(token: str) -> Optional[int]:
    """Validate a signup_token and return how long the form was open.

    Returns the elapsed seconds between form render and submit, or
    None if the token is missing, tampered, or older than
    MAX_FILL_SECONDS.
    """
    if not token:
        return None
    try:
        payload = _signup_serializer().loads(
            token, max_age=MAX_FILL_SECONDS
        )
    except SignatureExpired:
        return None
    except BadSignature:
        return None
    issued_at = int(payload.get("t", 0)) if isinstance(payload, dict) else 0
    if not issued_at:
        return None
    return max(0, int(time.time()) - issued_at)


# ---------------------------------------------------------------------------
# Reset-form timing token (mirrors signup pair, distinct salt so a signup
# token cannot be replayed at /forgot-password or vice-versa)
# ---------------------------------------------------------------------------


def _reset_serializer() -> URLSafeTimedSerializer:
    """Return a serializer keyed on the Flask session secret, reset salt."""
    return URLSafeTimedSerializer(_timing_secret(), salt=RESET_TOKEN_SALT)


def issue_reset_token() -> str:
    """Return a fresh signed timestamp for the password-reset form."""
    return _reset_serializer().dumps({"t": int(time.time())})


def consume_reset_token(token: str) -> Optional[int]:
    """Validate a reset_token and return how long the form was open.

    Returns the elapsed seconds between form render and submit, or
    None if the token is missing, tampered, or older than
    MAX_FILL_SECONDS.
    """
    if not token:
        return None
    try:
        payload = _reset_serializer().loads(
            token, max_age=MAX_FILL_SECONDS
        )
    except SignatureExpired:
        return None
    except BadSignature:
        return None
    issued_at = int(payload.get("t", 0)) if isinstance(payload, dict) else 0
    if not issued_at:
        return None
    return max(0, int(time.time()) - issued_at)


# ---------------------------------------------------------------------------
# Signup-attempt context (what /signup hands to register_user)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SignupContext:
    """Inputs gathered from the /signup request, validated as a unit.

    The /signup route assembles this from request.form / request.remote_addr
    and passes it down. register_user runs honeypot / timing / domain
    checks against it before reaching out to Supabase.
    """

    email: str
    password: str
    honeypot: str
    token: str
    ip: Optional[str] = None
    user_agent: Optional[str] = None


@dataclass(frozen=True)
class SignupResult:
    """Outcome of a /signup attempt.

    Exactly one of (user_id) and (rejection_reason, error_message) is
    populated. On reject, /signup also writes a row to
    public.signup_rejections — see _log_rejection in app.py.

    ``rejection_reason`` is set only when the failure should be logged
    to the bot-filter audit table (honeypot/timing/disposable/etc).
    ``failure_code`` is set on EVERY failure — including UX-level
    bounces like existing_account/weak_password/auth_error that don't
    belong in the bot-filter table but still need to land in the
    signup_failed user_event so the funnel is complete.
    """

    success: bool
    user_id: Optional[str] = None
    error_message: str = ""
    rejection_reason: Optional[str] = None
    failure_code: Optional[str] = None
    classification: Optional[str] = None
    signup_quality: Optional[str] = None


# ---------------------------------------------------------------------------
# Reset-attempt context (what /forgot-password hands to process_reset_request)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResetContext:
    """Inputs gathered from the /forgot-password request, validated as a unit.

    Mirrors SignupContext on the reset side. The /forgot-password route
    assembles this from request.form and passes it to
    process_reset_request, which runs the same honeypot / timing /
    domain gauntlet as /signup before any Supabase recovery email is
    sent.
    """

    email: str
    reset_token: str
    honeypot_value: str
    now_unix: int


@dataclass(frozen=True)
class ResetResult:
    """Outcome of a /forgot-password gauntlet pass.

    Every failure path returns the same shape (ok=True,
    should_send_email=False, error_message=None) so the route can
    render an identical success message regardless of which check
    failed. This denies the bot any signal about whether the email was
    valid, disposable, or unregistered.
    """

    ok: bool
    error_message: Optional[str] = None
    should_send_email: bool = False


def process_reset_request(
    ctx: ResetContext,
    supabase_admin_client,
) -> ResetResult:
    """Run the anti-bot gauntlet for a /forgot-password submission.

    Order of checks (each silently drops on fail — no signal to caller):

      1. honeypot       hidden field non-empty
      2. timing         token missing / expired / submitted <2s after render
      3. classify       INVALID or DISPOSABLE email
      4. existence      no auth.users row for this email

    On every fail path returns (ok=True, should_send_email=False) so
    the route renders the same generic success copy a legit user sees.
    Only the all-pass path returns should_send_email=True.

    Args:
        ctx: Form inputs + render-time stamp, see ``ResetContext``.
        supabase_admin_client: Service-role Supabase client used to
            check whether an account exists for the submitted email.
            Passed in (rather than fetched here) so callers can inject
            for tests.

    Returns:
        ResetResult. The route reads ``should_send_email`` to decide
        whether to invoke ``reset_password``; ``ok`` is always True.
    """
    from shared.email_domain import (  # noqa: PLC0415
        EmailClass,
        classify_email,
    )

    drop = ResetResult(ok=True, should_send_email=False, error_message=None)

    # ----- Layer 1: honeypot ------------------------------------------------
    if ctx.honeypot_value:
        return drop

    # ----- Layer 2: timing token --------------------------------------------
    elapsed = consume_reset_token(ctx.reset_token)
    if elapsed is None:
        return drop
    if elapsed < MIN_FILL_SECONDS or elapsed > MAX_FILL_SECONDS:
        return drop

    # ----- Layer 3: classify -------------------------------------------------
    email = (ctx.email or "").strip()
    if not email:
        return drop

    classification = classify_email(email)
    if classification in (EmailClass.INVALID, EmailClass.DISPOSABLE):
        return drop

    # ----- Layer 4: existence -----------------------------------------------
    # Look up the single address via GoTrue's filtered admin endpoint rather
    # than paginating all auth.users on every unauthenticated POST.
    if supabase_admin_client is None:
        return drop
    try:
        user = find_auth_user_by_email(supabase_admin_client, email)
        if user is not None:
            return ResetResult(
                ok=True,
                error_message=None,
                should_send_email=True,
            )
    except Exception:
        logger.warning(
            "process_reset_request: auth user lookup failed",
            exc_info=True,
        )
        return drop

    return drop


def verify_login(email: str, password: str) -> tuple:
    """Attempt to sign in via Supabase Auth.

    Returns:
        Tuple ``(success: bool, error_message: str, user_id: str | None)``.
        On success, error_message is empty and user_id is the Supabase auth
        uid (the caller stashes it in the Flask session so the navbar can
        render the credit balance without re-resolving on every request).
    """
    if not email or not password:
        return False, "Email and password are required.", None

    client = get_supabase_client()
    if client is None:
        return False, "Authentication service is not configured.", None

    try:
        response = client.auth.sign_in_with_password(
            {"email": email.strip(), "password": password}
        )
        if response.user:
            user_id = getattr(response.user, "id", None)
            if user_id is None and isinstance(response.user, dict):
                user_id = response.user.get("id")
            return True, "", user_id
        return False, "Invalid email or password.", None
    except Exception as exc:
        msg = str(exc)
        if (
            "invalid" in msg.lower()
            or "credentials" in msg.lower()
            or "email" in msg.lower()
        ):
            return False, "Invalid email or password.", None
        logger.warning("Supabase login error: %s", exc)
        return False, "Login failed. Please try again.", None


# Keys are the reason codes the Supabase Auth server's checkPasswordStrength
# sends (https://github.com/supabase/auth/blob/master/internal/api/password.go).
# The installed client passes them on as AuthWeakPasswordError.reasons, built by
# handle_exception in the supabase_auth package's helpers module.
_WEAK_PASSWORD_REASONS = {
    "length": "Password is too short. Choose a longer one.",
    "characters": (
        "Password needs a mix of upper and lower case letters, "
        "numbers and symbols."
    ),
    "pwned": (
        "This password has appeared in a known data breach. "
        "Choose a different one."
    ),
}
_WEAK_PASSWORD_FALLBACK = "This password was not accepted. Choose a different one."


def _weak_password_message(exc: Exception) -> Optional[str]:
    """The message to show for a Supabase weak-password rejection, or None
    when *exc* is some other error."""
    from supabase import AuthWeakPasswordError  # noqa: PLC0415

    if not isinstance(exc, AuthWeakPasswordError):
        return None
    reasons = exc.reasons or ()
    parts = [text for code, text in _WEAK_PASSWORD_REASONS.items() if code in reasons]
    return " ".join(parts) or _WEAK_PASSWORD_FALLBACK


def register_user(
    ctx: SignupContext,
    *,
    email_redirect_to: str | None = None,
) -> SignupResult:
    """Run the full signup pipeline: filter → classify → create → profile.

    Order of checks (each maps to a ``signup_rejections.reason`` value
    if it fires):

      1. honeypot       hidden field non-empty
      2. timing         token missing / expired / submitted <2s after render
      3. invalid        malformed email
      4. disposable     domain on disposable blocklist

    On pass, calls Supabase ``client.auth.sign_up`` and (best-effort)
    inserts a ``public.user_profiles`` row carrying the classification.
    The caller is responsible for logging rejected attempts
    to ``signup_rejections`` (kept out of this module so this stays
    importable from worker code that has no DB role).

    Args:
        ctx: Form inputs + request context, see ``SignupContext``.
        email_redirect_to: URL Supabase uses for the confirmation
            link's redirect (otherwise it falls back to the shared
            Scout/tools-hub project's Site URL).

    Returns:
        SignupResult. On reject, ``rejection_reason`` carries the
        machine-readable reason for ``signup_rejections.reason``;
        ``error_message`` carries the human-facing copy for the
        sign-up template.
    """
    from shared.email_domain import (  # noqa: PLC0415
        EmailClass,
        classify_email,
        signup_quality_for,
    )

    # ----- Layer 1: honeypot ------------------------------------------------
    # Bots fill every visible-ish input; a non-empty 'website' field
    # was put there for them. We return a generic message rather than
    # admit we caught the bot.
    if ctx.honeypot:
        return SignupResult(
            success=False,
            error_message="Registration failed. Please try again.",
            rejection_reason="honeypot",
            failure_code="honeypot",
        )

    # ----- Layer 2: timing token --------------------------------------------
    elapsed = consume_signup_token(ctx.token)
    if elapsed is None:
        return SignupResult(
            success=False,
            error_message=(
                "The form timed out. Please re-enter your password "
                "and submit again."
            ),
            rejection_reason="timing",
            failure_code="timing_expired",
        )
    if elapsed < MIN_FILL_SECONDS:
        return SignupResult(
            success=False,
            error_message=(
                "Please reload the page and submit again — the form "
                "was submitted faster than a human can read it."
            ),
            rejection_reason="timing",
            failure_code="timing_fast",
        )

    # ----- Layer 3: classify -------------------------------------------------
    email = (ctx.email or "").strip()
    password = ctx.password or ""

    if not email or not password:
        return SignupResult(
            success=False,
            error_message="Email and password are required.",
            rejection_reason="invalid",
            failure_code="missing_required",
        )

    classification = classify_email(email)

    if classification == EmailClass.INVALID:
        return SignupResult(
            success=False,
            error_message="Please enter a valid email address.",
            rejection_reason="invalid",
            failure_code="invalid_email",
        )

    if classification == EmailClass.DISPOSABLE:
        return SignupResult(
            success=False,
            error_message=(
                "We can't accept signups from temporary email services. "
                "Please use your work, school, or personal email."
            ),
            rejection_reason="disposable",
            failure_code="disposable",
            classification=classification.value,
        )

    # ----- Layer 4: Supabase create_user (service-role) ----------------------
    # Use the service-role admin API instead of anon-client sign_up. This
    # lets us turn off "Allow new users to sign up" in the Supabase
    # dashboard so bots can't hit POST /auth/v1/signup directly with the
    # public anon key — every account creation must come through this
    # Flask route, which means our honeypot / timing / domain
    # filters can't be bypassed. The email_redirect_to argument is
    # accepted but no longer used (admin.create_user does not send a
    # confirmation email).
    from shared.credits import get_service_client  # noqa: PLC0415

    client = get_service_client()
    if client is None:
        return SignupResult(
            success=False,
            error_message="Authentication service is not configured.",
            rejection_reason=None,  # internal misconfig, do not log as rejection
            failure_code="service_misconfigured",
            classification=classification.value,
        )

    _ = email_redirect_to  # consumed by the legacy sign_up path; kept for caller compat

    try:
        response = client.auth.admin.create_user({
            "email": email,
            "password": password,
            "email_confirm": True,
        })
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "already registered" in low or "already exists" in low or "duplicate" in low:
            return SignupResult(
                success=False,
                error_message="An account with this email already exists.",
                rejection_reason=None,
                failure_code="existing_account",
                classification=classification.value,
            )
        weak = _weak_password_message(exc)
        if weak:
            return SignupResult(
                success=False,
                error_message=weak,
                rejection_reason=None,
                failure_code="weak_password",
                classification=classification.value,
            )
        logger.warning("Supabase sign-up error: %s", exc)
        return SignupResult(
            success=False,
            error_message="Registration failed. Please try again.",
            rejection_reason=None,
            failure_code="auth_error",
            classification=classification.value,
        )

    user_id = _created_user_id(response)

    if not user_id:
        return SignupResult(
            success=False,
            error_message="Registration failed. Please try again.",
            rejection_reason=None,
            failure_code="no_user_id",
            classification=classification.value,
        )

    quality = signup_quality_for(classification)

    # Best-effort: profile insert is informational, not load-bearing for
    # the user's ability to sign in. Failures are logged but never
    # propagated to the caller.
    try:
        _insert_user_profile(
            user_id=user_id,
            domain_class=classification.value,
            signup_quality=quality,
            purpose=None,
            ip=ctx.ip,
            user_agent=ctx.user_agent,
        )
    except Exception:
        logger.warning(
            "Failed to insert user_profiles row for %s", email, exc_info=True
        )

    return SignupResult(
        success=True,
        user_id=user_id,
        classification=classification.value,
        signup_quality=quality,
    )


def _created_user_id(response) -> Optional[str]:  # noqa: ANN001
    """The new user's id from a sign_up or create_user response whose
    ``user`` is an object or a dict."""
    user_obj = getattr(response, "user", None) if response else None
    user_id = getattr(user_obj, "id", None)
    if user_id is None and isinstance(user_obj, dict):
        user_id = user_obj.get("id")
    return user_id


_FILTER_PAGE = 1000
_MAX_AUTH_USER_PAGES = 1000


def _has_real_attr(obj, name: str) -> bool:  # noqa: ANN001
    """True when ``obj`` exposes ``name`` without triggering MagicMock auto-creation."""
    from unittest.mock import NonCallableMock  # noqa: PLC0415

    if obj is None:
        return False
    if isinstance(obj, NonCallableMock):
        children = getattr(obj, "_mock_children", None) or {}
        return name in getattr(obj, "__dict__", {}) or name in children
    return hasattr(obj, name)


def _auth_user_to_dict(user) -> Optional[dict]:  # noqa: ANN001
    """Normalize a GoTrue User object or dict to a plain dict."""
    if user is None:
        return None
    if isinstance(user, dict):
        if user.get("id") is None and user.get("email") is None:
            return None
        return user
    uid = getattr(user, "id", None)
    email = getattr(user, "email", None)
    if uid is None and email is None:
        return None
    meta = getattr(user, "user_metadata", None)
    app_meta = getattr(user, "app_metadata", None)
    return {
        "id": uid,
        "email": email,
        "user_metadata": meta if isinstance(meta, dict) else {},
        "app_metadata": app_meta if isinstance(app_meta, dict) else {},
        "banned_until": getattr(user, "banned_until", None),
        "created_at": getattr(user, "created_at", None),
    }


def _is_auth_not_found(exc: Exception) -> bool:
    saw_status = False
    for attr in ("status", "status_code"):
        val = getattr(exc, attr, None)
        if val is not None and not isinstance(val, bool):
            try:
                status_int = int(val)
            except (TypeError, ValueError):
                continue
            saw_status = True
            if status_int == 404:
                return True
    code = getattr(exc, "code", None)
    if code is not None and str(code).strip().lower() in {"404", "user_not_found"}:
        return True
    if saw_status:
        return False
    msg = str(exc).lower()
    return "user not found" in msg or "user_not_found" in msg


def find_auth_user_by_id(client, user_id: str) -> Optional[dict]:  # noqa: ANN001
    """Return the auth user dict for ``user_id`` in O(1) via ``get_user_by_id``.

    Maps 404 / user-not-found responses to ``None`` while letting transient
    transport or server errors propagate. Falls back to ``list_all_auth_users``
    only when a test double does not implement ``get_user_by_id``.
    """
    target_id = str(user_id or "").strip()
    if not target_id or client is None:
        return None

    admin = getattr(getattr(client, "auth", None), "admin", None)
    if _has_real_attr(admin, "get_user_by_id"):
        get_fn = getattr(admin, "get_user_by_id", None)
        if callable(get_fn):
            try:
                resp = get_fn(target_id)
            except Exception as exc:
                if _is_auth_not_found(exc):
                    return None
                raise
            if resp is None:
                return None
            if isinstance(resp, dict):
                user_obj = resp.get("user") if "user" in resp else resp
            elif hasattr(resp, "user"):
                user_obj = resp.user
            else:
                user_obj = resp
            return _auth_user_to_dict(user_obj)

    from shared.credits import list_all_auth_users  # noqa: PLC0415

    for user in list_all_auth_users(client):
        uid = getattr(user, "id", None) or (
            user.get("id") if isinstance(user, dict) else None
        )
        if uid is not None and str(uid) == target_id:
            return _auth_user_to_dict(user)
    return None


def find_auth_user_by_email(client, email: str) -> Optional[dict]:  # noqa: ANN001
    """Return the auth user whose email equals ``email``, or None.

    GoTrue's ``/admin/users?filter=`` narrows server-side (``email LIKE
    %filter% OR full_name ILIKE %filter%`` in supabase/auth
    internal/models/user.go FindUsersInAudience), so this reads only the
    users that match the address rather than every user. The email arm is
    LIKE, not the ILIKE beside it, so that arm is case-sensitive: ``target`` is
    lower-cased below, which is the form GoTrue stores (``strings.ToLower`` on
    signup upstream -- not vendored here, so unverified in this repo).
    ``tests/test_google_signin.py::test_lookup_matches_exactly_and_pages`` pins
    the lower-cased filter this sends. The exact match
    is done here. supabase-py's ``list_users`` does not pass ``filter``, hence the
    client's own ``_request``. Raises on a transport or API error.
    """
    from httpx import QueryParams  # noqa: PLC0415

    target = (email or "").strip().lower()
    if not target:
        return None
    admin = getattr(getattr(client, "auth", None), "admin", None)
    req_fn = getattr(admin, "_request", None) if _has_real_attr(admin, "_request") else None
    if callable(req_fn):
        for page in range(1, _MAX_AUTH_USER_PAGES + 1):
            response = req_fn(
                "GET",
                "admin/users",
                query=QueryParams(filter=target, page=page, per_page=_FILTER_PAGE),
            )
            users = response.json().get("users") or []
            for user in users:
                if (user.get("email") or "").lower() == target:
                    return user
            if len(users) < _FILTER_PAGE:
                return None
        raise RuntimeError(
            f"find_auth_user_by_email pagination exceeded {_MAX_AUTH_USER_PAGES} pages"
        )

    # Fallback when a client double (or future supabase-py release) exposes
    # only the public list_users() interface without private _request.
    from shared.credits import list_all_auth_users  # noqa: PLC0415

    for user in list_all_auth_users(client):
        candidate = getattr(user, "email", None) or (
            user.get("email") if isinstance(user, dict) else None
        )
        if candidate and candidate.lower() == target:
            return _auth_user_to_dict(user)
    return None


def register_google_user(
    email: str,
    *,
    ip: Optional[str],
    user_agent: Optional[str],
) -> SignupResult:
    """Create a password-less account for an email Google has verified.

    Keeps register_user's invalid / disposable refusal. Skips honeypot
    and timing (Leo, 2026-10-06).
    """
    from shared.credits import get_service_client  # noqa: PLC0415
    from shared.email_domain import (  # noqa: PLC0415
        EmailClass,
        classify_email,
        signup_quality_for,
    )

    classification = classify_email(email)
    if classification in (EmailClass.INVALID, EmailClass.DISPOSABLE):
        return SignupResult(
            success=False,
            error_message=(
                "We can't accept signups from temporary email services. "
                "Please use your work, school, or personal email."
                if classification == EmailClass.DISPOSABLE
                else "Please enter a valid email address."
            ),
            rejection_reason=classification.value,
            failure_code=classification.value,
            classification=classification.value,
        )

    client = get_service_client()
    if client is None:
        return SignupResult(
            success=False,
            error_message="Authentication service is not configured.",
            failure_code="service_misconfigured",
            classification=classification.value,
        )
    try:
        # google_linked lets blueprints/auth.py google_callback sign this
        # account in directly next time.
        response = client.auth.admin.create_user(
            {
                "email": email,
                "email_confirm": True,
                "app_metadata": {"google_linked": True},
            }
        )
        user_id = _created_user_id(response)
    except Exception as exc:
        low = str(exc).lower()
        # Same test as register_user. Reached when find_auth_user_by_email
        # missed an existing row, e.g. two first sign-ins racing.
        if "already registered" in low or "already exists" in low or "duplicate" in low:
            return SignupResult(
                success=False,
                error_message=(
                    "An account with this email already exists. Try Continue with "
                    "Google again, or sign in with your password."
                ),
                failure_code="existing_account",
                classification=classification.value,
            )
        logger.warning("Supabase create_user failed for a Google sign-up", exc_info=True)
        user_id = None
    if not user_id:
        return SignupResult(
            success=False,
            error_message="Registration failed. Please try again.",
            failure_code="auth_error",
            classification=classification.value,
        )

    quality = signup_quality_for(classification)
    try:
        _insert_user_profile(
            user_id=user_id,
            domain_class=classification.value,
            signup_quality=quality,
            purpose=None,
            ip=ip,
            user_agent=user_agent,
        )
    except Exception:
        logger.warning("Failed to insert user_profiles row for %s", email, exc_info=True)

    return SignupResult(
        success=True,
        user_id=user_id,
        classification=classification.value,
        signup_quality=quality,
    )


def _insert_user_profile(
    *,
    user_id: str,
    domain_class: str,
    signup_quality: str,
    purpose: Optional[str],
    ip: Optional[str],
    user_agent: Optional[str],
) -> None:
    """Write the one-time profile row for a newly created user.

    Service-role client — bypasses RLS so we can write the row before
    the user has a session.
    """
    from shared.credits import get_service_client  # noqa: PLC0415

    client = get_service_client()
    if client is None:
        return
    row: dict = {
        "user_id": user_id,
        "domain_class": domain_class,
        "signup_quality": signup_quality,
        "purpose": purpose,
        "ip": ip,
        "user_agent": user_agent,
    }
    client.table("user_profiles").upsert(row).execute()


def reset_password(
    email: str,
    *,
    redirect_to: str | None = None,
) -> tuple:
    """Send a password reset email via Supabase Auth.

    Always returns success to the caller to prevent email enumeration.

    Args:
        email: User email address.
        redirect_to: URL Supabase appends the recovery hash fragment to.
            Without this, Supabase falls back to the project's Site URL,
            which on this shared project points at scout.ranomics.com —
            sending tools-hub users to the wrong product.

    Returns:
        Tuple (success: bool, error_message: str).
    """
    if not email:
        return False, "Email is required."

    client = get_supabase_client()
    if client is None:
        return False, "Authentication service is not configured."

    options = {"redirect_to": redirect_to} if redirect_to else None

    try:
        client.auth.reset_password_email(email.strip(), options)
        return True, ""
    except Exception as exc:
        logger.warning("Supabase password reset error: %s", exc)
        return True, ""


def update_password(
    access_token: str,
    refresh_token: str,
    new_password: str,
) -> tuple:
    """Apply a new password using a Supabase recovery session.

    Used by the /reset-password handler after the user clicks the email
    link. The recovery URL hash fragment carries access/refresh tokens for
    a one-time recovery session; we install that session on a fresh client
    and then call update_user.

    Args:
        access_token: From the recovery URL hash fragment.
        refresh_token: From the recovery URL hash fragment.
        new_password: Plaintext new password (Supabase enforces min length).

    Returns:
        Tuple (success: bool, error_message: str).
    """
    if not access_token or not refresh_token:
        return False, "Reset link is invalid or has expired."
    if not new_password:
        return False, "Password is required."

    client = get_supabase_client()
    if client is None:
        return False, "Authentication service is not configured."

    try:
        client.auth.set_session(access_token, refresh_token)
    except Exception as exc:
        logger.warning("Supabase set_session error during reset: %s", exc)
        return False, "Reset link is invalid or has expired."

    try:
        response = client.auth.update_user({"password": new_password})
        if response.user:
            return True, ""
        return False, "Password update failed. Please try again."
    except Exception as exc:
        msg = str(exc)
        weak = _weak_password_message(exc)
        if weak:
            return False, weak
        if "same" in msg.lower() and "password" in msg.lower():
            return False, "New password must differ from your old password."
        logger.warning("Supabase update_user error during reset: %s", exc)
        return False, "Password update failed. Please try again."


def _login_next() -> str:
    """The path login should return the user to after they sign in.

    A POST-only route (POST /tools/<slug>/submit) has no GET handler, so
    returning there after sign-in is a 405. For a non-GET request, walk up
    the path to the nearest prefix that answers GET (the tool form), else "/".
    Login still runs the value through blueprints/auth.py::safe_next.
    """
    path = request.path
    if request.method in ("GET", "HEAD"):
        return path
    adapter = current_app.create_url_adapter(request)
    while path not in ("", "/"):
        try:
            adapter.match(path, method="GET")
            return path
        except RequestRedirect:
            return path
        except HTTPException:
            path = path.rsplit("/", 1)[0]
    return "/"


def login_required(f):
    """Flask route decorator that enforces authentication.

    Redirects unauthenticated requests to /login, preserving the original
    destination in the ``next`` query parameter so the user is returned
    there after a successful login.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("user_email"):
            return redirect(url_for("auth.login", next=_login_next()))
        return f(*args, **kwargs)
    return decorated_function


def require_staff(f):
    """Flask route decorator that restricts a route to Ranomics staff.

    Staff membership is determined by ``STAFF_EMAILS`` (case-insensitive via
    :func:`is_staff_email`). Returns 404 for authenticated non-staff users;
    redirects to /login for unauthenticated requests.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        email = session.get("user_email")
        if not email:
            return redirect(url_for("auth.login", next=_login_next()))
        if not is_staff_email(email):
            # Staff-only routes return 404 rather than 403 so their
            # existence is not revealed to authenticated non-staff users.
            return render_template("404.html"), 404
        return f(*args, **kwargs)
    return decorated_function
