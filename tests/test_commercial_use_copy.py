"""The commercial-use promise is stated on the pricing page and in the FAQ.

Why a test: the sentence is a licence claim about every tool offered, verified
per tool in ``docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md``, which cites a
source for every row.
If a tool whose terms restrict commercial use of its outputs is ever added, the
claim stops being true, and the cheapest place to notice is a test naming both
pages that carry it.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")

PAGES = ("/pricing", "/help/faq")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


@pytest.mark.parametrize("path", PAGES)
def test_the_page_says_commercial_use_is_included(client, path):
    body = client.get(path).get_data(as_text=True)
    assert "no separate commercial licence" in body, path
    assert "commercial use of the designs it produces" in body, path


@pytest.mark.parametrize("path", PAGES)
def test_the_claim_sits_next_to_the_terms_link(client, path):
    """The ownership half of the sentence restates Terms of Service section 3.

    That clause ("You retain ownership of your inputs and of any designs,
    structures, or other outputs the Service generates from them",
    ``templates/legal/terms.html``) is what makes the sentence a promise
    rather than marketing, so the copy links to it.
    """
    body = client.get(path).get_data(as_text=True)
    assert 'href="/terms"' in body, path
