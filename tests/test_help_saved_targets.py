"""The public saved-targets explainer: crawlable, linked, and leaks no target.

The feature's own pages under ``templates/targets/`` are per-user and
``noindex``; this page is the only crawlable description of the feature, so
the two things worth pinning are that a logged-out visitor gets a 200 and
that the page is indexable.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")

PATH = "/help/saved-targets"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


def test_anonymous_visitor_gets_the_page(client):
    assert client.get(PATH).status_code == 200


def test_the_page_is_indexable(client):
    body = client.get(PATH).get_data(as_text=True)
    # The private target pages set noindex; this one must not inherit that.
    assert 'name="robots" content="index,follow"' in body


def test_the_sitemap_lists_it(client):
    body = client.get("/sitemap.xml").get_data(as_text=True)
    paths = [urlparse(u).path for u in re.findall(r"<loc>([^<]*)</loc>", body)]
    assert PATH in paths


def test_the_footer_and_help_hub_link_to_it(client):
    # Rendered links, not template source: a url_for typo is a 500 at render,
    # and an unlinked page is one no visitor reaches.
    for source in ("/help", "/pricing"):
        body = client.get(source).get_data(as_text=True)
        assert f'href="{PATH}"' in body, source


def test_the_page_names_no_stored_target(client):
    """It is static prose: it must not read or render anybody's target.

    ``isolate_supabase`` raises ``_RealSupabaseClientRefused`` from any real
    client build (tests/conftest.py), and that is a ``BaseException``, so it
    escapes Flask's error handling rather than becoming a 500. Either way a
    page that queried targets fails this test instead of passing it.
    """
    body = client.get(PATH).get_data(as_text=True)
    assert "Saved targets" in body
    assert "/targets/" not in body
