"""Feature-flag helper for tool visibility.

Stream C (Wave-2 launch prep). Every GPU tool lands behind a
``FLAG_TOOL_<NAME>=off`` env var so the route + form + submission plumbing
can ship in one commit and the operator flips the flag AFTER running the
first real end-to-end job in production. This prevents users from
encountering a half-wired tool between "merge" and "validated in prod".

Usage
-----
    from shared.feature_flags import tool_enabled

    if not tool_enabled("bindcraft"):
        abort(404)

Naming convention
-----------------
    tool="bindcraft"        → reads FLAG_TOOL_BINDCRAFT
    tool="rfantibody"       → reads FLAG_TOOL_RFANTIBODY
    tool="proteinmpnn"      → reads FLAG_TOOL_PROTEINMPNN
    tool="af2-ig"           → reads FLAG_TOOL_AF2_IG  (hyphen becomes underscore)

Acceptable "on" values: ``on``, ``true``, ``1``, ``yes`` (case-insensitive).
The value ``staff`` is a third state: visible to ``shared.auth.STAFF_EMAILS``
and to nobody else, so a tool can be run end to end through the real web path
before any customer can see it. Anything else — including missing — means off.
Fail-closed by design: a typo in the var value defaults the tool to hidden,
which is the safe direction for pre-validation state.
"""

from __future__ import annotations

import os

_ON_VALUES = frozenset({"on", "true", "1", "yes"})
# The staff-only state. Deliberately NOT in _ON_VALUES: a tool set to this is
# off for every public visitor, and ``tool_enabled`` branches on it before the
# membership test below.
_STAFF_VALUE = "staff"


def flag_name(tool: str) -> str:
    """Return the env var name for a given tool slug."""
    return "FLAG_TOOL_" + tool.upper().replace("-", "_")


def wechat_pay_enabled() -> bool:
    """Return True only when ``WECHAT_PAY_ENABLED`` is ``1`` or ``true``."""
    value = os.environ.get("WECHAT_PAY_ENABLED", "").strip().lower()
    return value in {"1", "true"}


def alipay_enabled() -> bool:
    """Return True only when ``ALIPAY_ENABLED`` is ``1`` or ``true``."""
    value = os.environ.get("ALIPAY_ENABLED", "").strip().lower()
    return value in {"1", "true"}


def abandoned_cart_email_enabled() -> bool:
    """Return True only when ``ABANDONED_CART_EMAIL_ENABLED`` is ``1`` or ``true``."""
    value = os.environ.get("ABANDONED_CART_EMAIL_ENABLED", "").strip().lower()
    return value in {"1", "true"}


def example_pages_enabled() -> bool:
    """Return True only when ``EXAMPLE_PAGES_ENABLED`` is ``1`` or ``true``."""
    value = os.environ.get("EXAMPLE_PAGES_ENABLED", "").strip().lower()
    return value in {"1", "true"}


def tool_enabled(tool: str) -> bool:
    """Return True if the tool's flag env var admits the current viewer.

    Three states, not two:

    ===========  ===================================================
    unset / junk hidden from everyone (fail-closed, as before)
    ``staff``    visible to ``shared.auth.STAFF_EMAILS`` only
    an on-value  visible to everyone (``on``/``true``/``1``/``yes``)
    ===========  ===================================================

    ``staff`` exists because a new GPU tool has to be run against a real
    target on real hardware before it is worth showing to a customer, and
    before this value the only two options were "nobody, including us" and
    "every visitor". The substitute was a hand-run canary script outside
    the web path (``tools/proteina/_design_canary.py``), which exercises
    the container but none of the form, preflight, wallet, streaming or
    results code a customer meets first.

    Off the request path there is no viewer to be staff, so ``staff``
    reads as off: ``has_request_context()`` is False in a worker, in a
    cron and in a unit test that has not pushed a context, and
    ``flask.session`` raises there rather than returning empty. Reading it
    as off is the fail-closed direction and it keeps every caller that
    runs outside a request (``cron/``, ``scripts/``) honest about what a
    staff-gated tool is: not launched.
    """
    value = os.environ.get(flag_name(tool), "").strip().lower()
    if value == _STAFF_VALUE:
        return _viewer_is_staff()
    return value in _ON_VALUES


def _viewer_is_staff() -> bool:
    """True when the current request's signed-in email is Ranomics staff."""
    from flask import has_request_context, session  # noqa: PLC0415

    if not has_request_context():
        return False
    from shared.auth import is_staff_email  # noqa: PLC0415

    return is_staff_email(session.get("user_email", ""))
