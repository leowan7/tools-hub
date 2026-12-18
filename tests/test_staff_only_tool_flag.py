"""``FLAG_TOOL_<SLUG>=staff`` shows a tool to staff and to nobody else.

Before this value a tool flag was binary, and ``blueprints/tools.py::
_require_tool`` 404s a flag-off slug for everyone — staff included. So the
only way to exercise a new GPU tool through the real web path (form,
preflight, wallet hold, submit, streaming, results) was to make it public
first. The third state closes that gap, and these tests hold the three
behaviours a launch depends on:

* staff see it,
* a signed-in non-staff visitor does not,
* and off the request path it reads as off rather than raising.

The last one is not a nicety. ``tool_enabled`` is called from
``cron/sweep_stuck_jobs.py``'s import graph and from unit tests with no
request context, where ``flask.session`` raises
``RuntimeError: Working outside of request context`` instead of returning
empty — so without the ``has_request_context`` guard this value would turn a
background sweep into a 500 rather than a hidden tool.
"""

from __future__ import annotations

import pytest

from shared.auth import STAFF_EMAILS
from shared.feature_flags import flag_name, tool_enabled

# Any slug works — tool_enabled only derives an env var name from it. Using a
# slug no adapter registers keeps this test independent of the catalog.
_SLUG = "germinal"
_VAR = flag_name(_SLUG)


def test_flag_name_derives_the_env_var_from_the_slug():
    assert _VAR == "FLAG_TOOL_GERMINAL"
    assert flag_name("esmfold2-design") == "FLAG_TOOL_ESMFOLD2_DESIGN"


def test_unset_is_off_for_everyone(monkeypatch):
    monkeypatch.delenv(_VAR, raising=False)
    assert tool_enabled(_SLUG) is False


def test_an_on_value_is_on_without_any_request_context(monkeypatch):
    monkeypatch.setenv(_VAR, "on")
    assert tool_enabled(_SLUG) is True


def test_staff_reads_as_off_outside_a_request(monkeypatch):
    """No viewer means no staff viewer. Must not raise."""
    monkeypatch.setenv(_VAR, "staff")
    assert tool_enabled(_SLUG) is False


@pytest.fixture
def flask_app(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from flask import Flask

    app = Flask(__name__)
    app.secret_key = "test-secret"
    return app


def test_staff_sees_a_staff_gated_tool(monkeypatch, flask_app):
    monkeypatch.setenv(_VAR, "staff")
    staff_email = next(iter(STAFF_EMAILS))
    with flask_app.test_request_context("/"):
        from flask import session

        session["user_email"] = staff_email
        assert tool_enabled(_SLUG) is True


def test_a_signed_in_customer_does_not(monkeypatch, flask_app):
    monkeypatch.setenv(_VAR, "staff")
    with flask_app.test_request_context("/"):
        from flask import session

        session["user_email"] = "someone@example.com"
        assert tool_enabled(_SLUG) is False


def test_an_anonymous_visitor_does_not(monkeypatch, flask_app):
    monkeypatch.setenv(_VAR, "staff")
    with flask_app.test_request_context("/"):
        assert tool_enabled(_SLUG) is False


def test_staff_is_not_an_on_value_for_a_public_visitor(monkeypatch, flask_app):
    """Guards against ``staff`` being folded into _ON_VALUES by a later edit.

    If it were, every staff-gated tool would go public on the next deploy with
    no env var changing — the exact failure this value exists to prevent.
    """
    from shared.feature_flags import _ON_VALUES, _STAFF_VALUE

    assert _STAFF_VALUE not in _ON_VALUES
