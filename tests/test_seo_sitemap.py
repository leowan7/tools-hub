"""Sitemap entries resolve, and the free tool pages carry WebApplication JSON-LD."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from html import unescape
from urllib.parse import urlparse

import pytest

from shared.feature_flags import flag_name
from tools import base as tool_base

pytestmark = pytest.mark.usefixtures("isolate_supabase")

# Three, not four: "/library-planner" was dropped when the Library Planner
# was retired on 2026-09-30 (blueprints/tools.py::library_planner now 301s).
# It had to leave this tuple AND blueprints/public.py::sitemap_xml, because
# test_every_loc_is_a_200 below rejects a redirect in the sitemap and
# test_free_page_has_webapplication_ld reads JSON-LD off a 200 body.
FREE_PAGES = ("/prep", "/scout/", "/developability")


@pytest.fixture
def client(monkeypatch):
    import app as _app  # noqa: F401  (populates tools.base._REGISTRY)
    for adapter in tool_base.all_adapters():
        monkeypatch.setenv(flag_name(adapter.slug), "on")
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app
    flask_app = create_app()
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


def _locs(client):
    body = client.get("/sitemap.xml").get_data(as_text=True)
    return [urlparse(u).path for u in re.findall(r"<loc>([^<]*)</loc>", body)]


def test_free_pages_are_listed(client):
    assert set(FREE_PAGES) <= set(_locs(client))


def test_every_loc_is_a_200(client):
    paths = _locs(client)
    assert any(p.startswith("/tools/") for p in paths)
    bad = {p: client.get(p).status_code for p in paths}
    assert {p: s for p, s in bad.items() if s != 200} == {}


def test_sitemap_is_valid_xml_without_synthetic_lastmod(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert resp.mimetype == "application/xml"
    body = resp.get_data(as_text=True)
    root = ET.fromstring(body)
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    assert root.tag == "{http://www.sitemaps.org/schemas/sitemap/0.9}urlset"
    urls = root.findall("sm:url", ns)
    assert len(urls) > 0
    for url_el in urls:
        loc_el = url_el.find("sm:loc", ns)
        assert loc_el is not None and loc_el.text
        assert url_el.find("sm:lastmod", ns) is None
    assert "<lastmod>" not in body


@pytest.mark.parametrize("path", FREE_PAGES)
def test_free_page_has_webapplication_ld(client, path):
    html = client.get(path).get_data(as_text=True)
    blocks = [json.loads(b) for b in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
    app_ld = [b for b in blocks if b.get("@type") == "WebApplication"]
    assert len(app_ld) == 1
    desc = re.search(r'<meta name="description" content="([^"]*)"', html).group(1)
    assert app_ld[0]["description"] == unescape(desc)
    assert app_ld[0]["url"].endswith(path)
