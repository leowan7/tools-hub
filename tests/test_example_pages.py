"""Public /examples pages, behind EXAMPLE_PAGES_ENABLED (off by default)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_no_prerun_numbers import _hits, _visible

pytestmark = pytest.mark.usefixtures("isolate_supabase")

ROOT = Path(__file__).resolve().parents[1]


def _example_slugs(client) -> list[str]:
    page = client.get("/examples").get_data(as_text=True)
    return re.findall(r'href="/examples/([a-z0-9_-]+)"', page)


def test_flag_off_hides_routes_and_links(all_tools_app, monkeypatch):
    flask_app, _slugs = all_tools_app
    monkeypatch.delenv("EXAMPLE_PAGES_ENABLED", raising=False)
    client = flask_app.test_client()
    assert client.get("/examples").status_code == 404
    assert client.get("/examples/rfd4").status_code == 404
    assert "/examples/" not in client.get("/tools/rfd4").get_data(as_text=True)


def test_flag_on_renders_every_example_without_job_links_or_prerun_numbers(all_tools_app, monkeypatch):
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    client = flask_app.test_client()
    slugs = _example_slugs(client)
    assert len(slugs) >= 14, slugs
    bad = {}
    for slug in slugs:
        resp = client.get(f"/examples/{slug}")
        assert resp.status_code == 200, slug
        page = resp.get_data(as_text=True)
        job_links = re.findall(r'href="[^"]*(?:/jobs/|/api/jobs/)[^"]*"', page)
        hits = _hits(flask_app, _visible(page))
        if job_links or hits:
            bad[slug] = (job_links, hits)
        assert f'href="/examples/{slug}"' in client.get(f"/tools/{slug}").get_data(as_text=True)
    assert not bad, bad


def test_unknown_tool_404s(all_tools_app, monkeypatch):
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    assert flask_app.test_client().get("/examples/not-a-tool").status_code == 404


def test_structures_are_viewable_and_never_downloadable(all_tools_app, monkeypatch):
    """The viewer stays, the download goes.

    Leo, 2026-11-27: "we don't let people download the structure". Each
    committed file must still be reachable by the viewer, which loads it
    by URL, and no download control may name it. The file itself is still
    served from /static/example/, so this asserts the page makes no
    offer, not that the bytes are unreachable.

    EVERY example page, not a sample. Removing the links from
    templates/examples/page.html was not enough: esmfold's own results
    partial rendered a data-URI "Download PDB" and the shared candidate
    table rendered a per-design .pdb column, and both survived a version
    of this test that only read /examples/rfd4.
    """
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    client = flask_app.test_client()
    slugs = _example_slugs(client)
    assert len(slugs) >= 14, slugs
    offers = {}
    for slug in slugs:
        page = client.get(f"/examples/{slug}").get_data(as_text=True)
        # Attribute positions only. The bare word is left alone: it is
        # ordinary prose on a results partial ("each downloaded structure")
        # and matching it would fail on copy that offers nothing.
        hits = re.findall(r"download=|data-example-download|<a[^>]*\sdownload[>\s]", page)
        if hits:
            offers[slug] = hits
    assert not offers, offers

    page = client.get("/examples/rfd4").get_data(as_text=True)
    files = sorted(p.name for p in (ROOT / "static" / "example" / "rfd4").glob("*.cif"))
    assert files
    for name in files:
        assert f'data-example-view="/static/example/rfd4/{name}"' in page
    assert "js/mol_viewer.js" in page


def test_viewer_buttons_are_named_by_file_not_by_position(all_tools_app, monkeypatch):
    """A number on the button reads as a row of the table above it, and on
    two tools it would be the wrong row: boltzgen's files start at
    design_002 because rank 1 has no file, and opendde's files sort by seed
    while its results table sorts by rank. The label is the file's own
    name, and the first structure loads from the viewer element rather than
    from the first button, so a single-file example still fills the box.
    """
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    client = flask_app.test_client()
    for slug in ("boltzgen", "opendde"):
        page = client.get(f"/examples/{slug}").get_data(as_text=True)
        files = sorted(
            p.name for p in (ROOT / "static" / "example" / slug).iterdir()
            if p.suffix in (".pdb", ".cif")
        )
        assert len(files) > 1, slug
        buttons = re.findall(r"<button[^>]*data-example-view[^>]*>([^<]*)</button>", page)
        assert buttons == [f.rsplit(".", 1)[0] for f in files], (slug, buttons)
        assert f'data-example-first="/static/example/{slug}/{files[0]}"' in page


def test_every_example_structure_names_a_design_in_its_payload():
    """A committed file must belong to that tool's example run."""
    import json  # noqa: PLC0415

    for folder in (ROOT / "static" / "example").iterdir():
        if not folder.is_dir():
            continue
        payload = (ROOT / "tools" / folder.name.replace("-", "_") / "example" / "result.json").read_text(encoding="utf-8")
        data = json.loads(payload)
        rows = data.get("candidates") or data.get("designs") or []
        keys = {Path(r["pdb_key"]).name for r in rows if isinstance(r, dict) and r.get("pdb_key")}
        for f in folder.iterdir():
            if f.suffix in (".pdb", ".cif") and keys:
                assert f.name in keys, (folder.name, f.name)


def test_new_event_types_are_registered():
    from shared.events import USER_EVENT_TYPES  # noqa: PLC0415

    js = (ROOT / "static" / "js" / "track.js").read_text(encoding="utf-8")
    for event in ("example_view",):
        assert event in USER_EVENT_TYPES
        assert f'"{event}"' in js


def test_inline_structure_example_gets_one_viewer_and_no_download(all_tools_app, monkeypatch):
    """AF2's payload carries its own structure, so its partial renders the
    only viewer and the structures panel does not render at all."""
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    page = flask_app.test_client().get("/examples/af2").get_data(as_text=True)
    assert page.count('id="af2-ngl-viewer"') == 1
    assert 'id="example-viewer-0"' not in page
    assert "ubiquitin_human_unrelaxed_rank_001_alphafold2_ptm_model_1_seed_000.pdb" not in page
    assert "data-example-download" not in page


@pytest.mark.parametrize("flag_on", [True, False])
def test_entry_points_link_examples_only_while_the_flag_is_on(all_tools_app, monkeypatch, flag_on):
    """Homepage, /tools cards, footer and sitemap all follow the flag, and
    /tools links exactly the tools the /examples index lists."""
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    client = flask_app.test_client()
    expected = sorted(set(_example_slugs(client)))
    if not flag_on:
        monkeypatch.delenv("EXAMPLE_PAGES_ENABLED")

    home = client.get("/").get_data(as_text=True)
    tools = client.get("/tools").get_data(as_text=True)
    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    card_links = sorted(set(re.findall(r'class="catalog-card-example" href="/examples/([a-z0-9_-]+)"', tools)))
    sitemap_links = sorted(set(re.findall(r"<loc>[^<]*/examples/([a-z0-9_-]+)</loc>", sitemap)))

    if flag_on:
        assert 'href="/examples"' in home
        assert card_links == expected
        assert re.search(r"<loc>[^<]*/examples</loc>", sitemap)
        assert sitemap_links == expected
    else:
        for page in (home, tools):
            assert 'href="/examples' not in page
        assert "/examples" not in sitemap


# A dot in a hotspot-contact grid: filled where the design contacted that
# hotspot, outlined where it did not. Matched on the whole inline style so
# neither string can match some other --accent-coloured element on the page.
_FILLED_DOT = "border-radius:50%; background: var(--accent);"
_EMPTY_DOT = "border-radius:50%; background: transparent;"


def _patch_example_payload(monkeypatch, slug, mutate):
    """Serve ``tools/<slug>/example/result.json`` with ``mutate`` applied.

    Patches ``_example_result`` rather than the file: it is the module global
    ``_example_context`` looks up per call, and it is ``lru_cache``d on the
    real path, so writing the file would both mutate the repo and be ignored.
    """
    import json  # noqa: PLC0415

    from blueprints import tools as tools_bp  # noqa: PLC0415

    real = json.loads(
        (ROOT / "tools" / slug.replace("-", "_") / "example" / "result.json")
        .read_text(encoding="utf-8")
    )
    mutate(real)
    monkeypatch.setattr(
        tools_bp, "_example_result",
        lambda s, _p=real, _slug=slug: _p if s == _slug else None,
    )
    return real


class TestTheBoltz2HotspotGridNeedsItsData:
    """The grid is drawn only where the rows it lists carry the contacts.

    Found on the live /examples/boltz2 page: the committed payload carries
    ``n_hotspot_contacts`` on every design and no ``contacted_residues`` at
    all, so a 12x14 grid of entirely empty circles sat beside a column
    claiming hits on every row -- "13 / 14" on eleven of the twelve designs
    and "14 / 14" on the other. One panel contradicting itself.

    Every branch, because the test is the contradiction and not the absence:
    hiding the panel must not hide it from a run whose designs carry contacts,
    nor from one whose designs honestly contacted nothing.
    """

    def test_the_committed_payload_draws_no_grid(self, all_tools_app, monkeypatch):
        flask_app, _slugs = all_tools_app
        monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
        page = flask_app.test_client().get("/examples/boltz2").get_data(as_text=True)
        assert "Hotspot contacts" not in page
        assert _EMPTY_DOT not in page
        assert _FILLED_DOT not in page
        # The per-design count is still on the page, as a column of the
        # candidate table, so hiding the panel loses no number.
        assert 'data-col="n_hotspot_contacts"' in page
        assert "Hotspot hits" in page

    def test_contacted_residues_bring_the_grid_back(self, all_tools_app, monkeypatch):
        flask_app, _slugs = all_tools_app
        monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")

        # Give each design the first `n_hotspot_contacts` hotspots, which is
        # the shape tools/boltz2/run_pipeline.py stores: a list of the
        # requested positions this design actually reached.
        def _add_contacts(payload):
            hotspots = payload["hotspots_requested"]
            for design in payload["designs"]:
                design["contacted_residues"] = hotspots[: design["n_hotspot_contacts"]]

        payload = _patch_example_payload(monkeypatch, "boltz2", _add_contacts)
        page = flask_app.test_client().get("/examples/boltz2").get_data(as_text=True)

        assert "Hotspot contacts" in page
        n_hotspots = len(payload["hotspots_requested"])
        rows = payload["designs"][:12]
        expected_filled = sum(len(d["contacted_residues"]) for d in rows)
        assert page.count(_FILLED_DOT) == expected_filled
        assert page.count(_EMPTY_DOT) == len(rows) * n_hotspots - expected_filled

    def test_contacts_on_a_design_the_grid_does_not_list_do_not_switch_it_on(
        self, all_tools_app, monkeypatch,
    ):
        """The panel lists the first 12 designs, so the test reads those.

        A 13th design carrying contacts would otherwise draw a grid whose
        twelve visible rows are all empty -- the same contradiction with an
        extra step.
        """
        flask_app, _slugs = all_tools_app
        monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")

        def _contacts_on_the_thirteenth_only(payload):
            hotspots = payload["hotspots_requested"]
            designs = payload["designs"]
            assert len(designs) == 12, len(designs)
            extra = dict(designs[-1], name="design 13", rank=12, iptm=0.0)
            extra["contacted_residues"] = hotspots[:3]
            designs.append(extra)
            payload["designs_total"] = payload["designs_completed"] = len(designs)

        _patch_example_payload(monkeypatch, "boltz2", _contacts_on_the_thirteenth_only)
        page = flask_app.test_client().get("/examples/boltz2").get_data(as_text=True)
        assert "Hotspot contacts" not in page


    def test_a_run_that_contacted_nothing_keeps_its_empty_grid(
        self, all_tools_app, monkeypatch,
    ):
        """Zero contacts is not missing contacts.

        A design that genuinely touched none of the requested hotspots stores
        ``contacted_residues: []`` (tools/boltz2/run_pipeline.py stores
        ``contacts["contacted"]``, which is ``[]`` on a miss), and the reshape
        in the results partial coerces an ABSENT list to ``[]`` as well. So a
        test on truthiness alone would hide the panel from the run that needs
        it most: an all-empty grid beside "0 / 14" agrees with itself, and the
        grid is the only thing that shows which hotspots were missed.
        """
        flask_app, _slugs = all_tools_app
        monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")

        def _contacted_nothing(payload):
            for design in payload["designs"]:
                design["contacted_residues"] = []
                design["n_hotspot_contacts"] = 0

        payload = _patch_example_payload(monkeypatch, "boltz2", _contacted_nothing)
        page = flask_app.test_client().get("/examples/boltz2").get_data(as_text=True)

        assert "Hotspot contacts" in page
        assert _FILLED_DOT not in page
        expected = len(payload["designs"][:12]) * len(payload["hotspots_requested"])
        assert page.count(_EMPTY_DOT) == expected
        assert "0 / 14" in page


    @pytest.mark.parametrize("stored", ["13", "n/a", None, [1, 2]])
    def test_a_stored_hit_count_that_is_not_a_number_does_not_500(
        self, all_tools_app, monkeypatch, stored,
    ):
        """The gate COMPARES n_hotspot_contacts; the rest of the page only
        prints it.

        The reshape in the results partial passes the stored value through
        uncoerced, and templates/components/candidate_table.html already
        tolerates a stored "n/a" in this column via ``raw | float(default=
        none)``. Comparing a str to an int raises, and this loop runs before
        the hotspots_requested gate, so without the coercion a malformed
        stored count would 500 every boltz2 results page rather than one
        panel.
        """
        flask_app, _slugs = all_tools_app
        monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")

        def _store_a_non_number(payload):
            for design in payload["designs"]:
                design["n_hotspot_contacts"] = stored

        _patch_example_payload(monkeypatch, "boltz2", _store_a_non_number)
        resp = flask_app.test_client().get("/examples/boltz2")
        assert resp.status_code == 200, stored

    def test_scores_that_are_not_a_mapping_do_not_500(self, all_tools_app, monkeypatch):
        """Same loop, the other malformed shape: a row whose ``scores`` is a
        truthy non-mapping would make ``.get`` itself the failing read."""
        flask_app, _slugs = all_tools_app
        monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")

        def _candidates_with_a_string_for_scores(payload):
            payload["candidates"] = [
                {"rank": 0, "name": "d1", "scores": "not-a-mapping"},
            ]

        _patch_example_payload(
            monkeypatch, "boltz2", _candidates_with_a_string_for_scores)
        resp = flask_app.test_client().get("/examples/boltz2")
        assert resp.status_code == 200


def test_no_label_claims_a_value_the_run_never_recorded(all_tools_app, monkeypatch):
    """ProteinMPNN's "Designed chain(s)" line, both directions.

    The committed payload holds only ``sequences`` and ``status``, so the
    line rendered "Designed chain(s): <em dash>". A real completed run
    carries the field (tools/mpnn/run_pipeline.py writes ``chains_designed``
    into the same ``_write_result`` dict as ``sequences``), and must still
    show it.
    """
    flask_app, _slugs = all_tools_app
    monkeypatch.setenv("EXAMPLE_PAGES_ENABLED", "1")
    client = flask_app.test_client()

    page = client.get("/examples/mpnn").get_data(as_text=True)
    assert "Designed chain(s)" not in page
    assert "temperature" not in page

    def _record_what_a_real_run_records(payload):
        payload["chains_designed"] = "A"
        payload["sampling_temp"] = 0.1

    _patch_example_payload(monkeypatch, "mpnn", _record_what_a_real_run_records)
    page = client.get("/examples/mpnn").get_data(as_text=True)
    assert "Designed chain(s): <code>A</code>" in page
    assert "temperature <code>0.1</code>" in page
