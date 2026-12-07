"""``EXAMPLE`` — a real past run replayed on the public tool page.

``templates/components/worked_example.html`` renders a canned
``job.result`` through the tool's OWN results partial, which is what
stops the demo drifting from the real results page. The cost of that is
that the partial does not know it is a demo: it emits a clone link keyed
on ``job.id``, artifact downloads keyed on storage paths, and on some
tools whole POST forms. With ``job.id = "example"`` every one of those
404s, and nothing about the page would look wrong.

THIS FILE IS THAT REGRESSION. It renders every tool that declares an
EXAMPLE and fails on any surviving job-scoped href or form action.

The guard itself is NOT per-partial. Every job-scoped URL in the app
comes from two shared macros — components/results_shell.html (the
refold POSTs, the clone link) and components/candidate_table.html (the
exports, the per-design .pdb, the lab-submit modal) — and thirteen of
the fourteen partials route through one or both. Both macros suppress
those controls when ``job_id`` is the "example" sentinel that
components/worked_example.html passes, so every tool is example-safe
before it has an EXAMPLE rather than after. mpnn is the fourteenth: it
deliberately skips both macros (its schema is ``sequences``, not
``candidates``) and carries its own inline guard keyed on ``example``.

``TestEveryPartialIsExampleSafe`` verifies that across all fourteen,
driving each with a synthetic payload rather than its own, so the guard
is proven independently of what any tool has captured. (It once said
"the thirteen with no payload yet"; all fourteen ship one now.)
``TestTheDetectorIsNotBlind`` is the positive control: the same renders
with a REAL job id must still emit the links,
otherwise the scan has gone blind and everything above it is vacuous.
"""

from __future__ import annotations

import base64
import html
import json
import math
import os
import statistics
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from markupsafe import Markup

from shared.metric_glossary import plddt_on_100
from shared.score_legends import SCORE_LEGENDS, _resolve_state
from shared.tool_meta import meta_for

pytestmark = pytest.mark.usefixtures("isolate_supabase")

REPO = Path(__file__).resolve().parent.parent

# A URL is dead in an example if it is scoped to a job, a campaign or a
# storage artifact that the stub does not have behind it.
DEAD_URL_PATTERNS = (
    "/jobs/",
    "clone_from=",
    "resample_from=",
    "campaign_id=",
    "/lab-projects/",
    "/export.",
)


@pytest.fixture(scope="module")
def tools_app(isolate_supabase_module):
    import os

    import app as app_module
    from shared.feature_flags import flag_name
    from tools import base as tool_base

    slugs = sorted(a.slug for a in tool_base.all_adapters())
    assert len(slugs) >= 14, f"adapter registry holds {len(slugs)} tools"
    prior = {}
    for slug in slugs:
        prior[flag_name(slug)] = os.environ.get(flag_name(slug))
        os.environ[flag_name(slug)] = "on"
    # Into the SAME prior dict the flags use, so the teardown loop
    # below restores it. setdefault() reads as safe and is not: it
    # leaks the key into every test that runs after this module.
    prior["SESSION_SECRET_KEY"] = os.environ.get("SESSION_SECRET_KEY")
    os.environ["SESSION_SECRET_KEY"] = "test-secret"
    flask_app = app_module.create_app()
    flask_app.config["TESTING"] = True
    yield flask_app, slugs
    for key, val in prior.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


def _examples(slugs):
    return {s: getattr(meta_for(s), "EXAMPLE", None) for s in slugs}


def _dead_urls(html: str) -> list[str]:
    """Every href/action in ``html`` that only a real job could satisfy."""
    urls = re.findall(r'\b(?:href|action)\s*=\s*"([^"]*)"', html)
    return [u for u in urls if any(p in u for p in DEAD_URL_PATTERNS)]



def _form_labels(html: str) -> set[str]:
    """Every <label> on a rendered form page, whitespace-normalised.

    The set the reader can actually see. Anything ``inputs_used`` names
    has to be in here verbatim.
    """
    out = set()
    for raw in re.findall(r"<label[^>]*>(.*?)</label>", html, re.S | re.I):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
        if text:
            out.add(text)
    return out

def _stub_job(slug: str, result: dict, job_id: str = "example") -> dict:
    """The same mapping worked_example.html builds. A dict, not a model:
    the partials only ever read .id / .status / .result / .inputs.

    ``job_id`` is overridable for the positive control only: passing a
    realistic id renders exactly what a signed-in user sees on
    /jobs/<id>, which must still be full of job-scoped links.
    """
    return {
        "id": job_id, "status": "succeeded", "tool": slug,
        "inputs": {}, "result": result,
    }


# A payload wide enough to populate any of the fourteen partials: the
# composite tools read ``candidates``, boltz2 reads ``designs``, mpnn
# reads ``sequences``, and the score keys are the union of every
# ``columns`` list. Deliberately not per-tool — the point is to drive
# each partial far enough down its own happy path to emit its links.
_GENERIC_RESULT = {
    "tier": "pilot",
    "candidates": [{
        "rank": 1, "name": "d1", "pdb_key": "design_001.pdb", "seq": "MKV",
        "scores": {
            "ipTM": 0.81, "pTM": 0.80, "pLDDT": 0.94, "i_pAE": 4.8,
            "refolding_rmsd": 1.2, "n_hotspot_contacts": 5,
            "af2_iptm": 0.81, "af2_plddt": 0.90, "binder_scrmsd": 1.1,
            "total_reward": 0.4, "rf3_score": 0.5, "cluster_id": 1,
            "filter_status": "pass",
        },
    }],
    "sequences": [{"seq": "MKV", "score": 0.76, "recovery": 0.53, "sample": 1}],
    "designs_total": 1, "designs_completed": 1, "n_failures": 0,
    "runtime_seconds": 100, "gpu_seconds": 100,
    "hotspots_requested": [], "antigen_length": 100,
}
_GENERIC_RESULT["designs"] = _GENERIC_RESULT["candidates"]

# One payload is not enough. A partial's job-scoped links are spread
# across its success branch, its empty branch and blocks gated on
# optional payload keys, so a single rich payload leaves whole branches
# unrendered and their links unscanned. Three shapes were the minimum
# that exposed real leaks: the empty shape caught the clone links af2,
# colabfold and esmfold emit outside the shared macros, and the b64
# shape caught af2's download_pdb / download_pae / resample_from block,
# which is gated on ``pdb_b64`` and invisible without it.
_EMPTY_RESULT = {
    "tier": "pilot", "candidates": [], "designs": [], "sequences": [],
    "runtime_seconds": 10,
}
_B64_RESULT = dict(
    _GENERIC_RESULT,
    pdb_b64="UERC", pae_matrix_b64="UEFF",
    pdb_content_b64="UERC",
)
_PAYLOAD_SHAPES = {
    "rich": _GENERIC_RESULT,
    "empty": _EMPTY_RESULT,
    "with-b64-artifacts": _B64_RESULT,
}


def _render_partial(
    flask_app, slug: str, *, job_id: str, example: bool, result=None,
) -> str:
    from tools import base as tool_base

    adapter = tool_base.get(slug)
    with flask_app.test_request_context(f"/tools/{slug}"):
        return flask_app.jinja_env.get_template(adapter.results_partial).render(
            job=_stub_job(
                slug, _GENERIC_RESULT if result is None else result,
                job_id=job_id,
            ),
            example=example,
            send_target_tools=[],
        )


class TestExampleDeclaration:

    def test_every_tool_declares_example_explicitly(self, tools_app):
        """None is a decision — and each meta.py records which. A missing
        attribute is an oversight.

        This used to say "thirteen of fourteen have no captured payload",
        which stopped being true as the examples landed: all fourteen
        declare a truthy EXAMPLE and ship an example/result.json today. The
        guard is unchanged and still correct; only the count was stale."""
        _, slugs = tools_app
        missing = [s for s in slugs if not hasattr(meta_for(s), "EXAMPLE")]
        assert not missing, f"meta.py declares no EXAMPLE for: {missing}"

    def test_at_least_one_example_ships(self, tools_app):
        """Otherwise every assertion below passes over an empty set."""
        _, slugs = tools_app
        assert any(_examples(slugs).values()), (
            "no tool ships a worked example; the link regression below "
            "would be vacuously green"
        )

    def test_narration_and_payload_travel_together(self, tools_app):
        """A declared EXAMPLE must have a real result.json beside it.

        Narration alone would render a description of results above an
        empty results panel.
        """
        _, slugs = tools_app
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            path = (
                REPO / "tools" / slug.replace("-", "_")
                / "example" / "result.json"
            )
            assert path.is_file(), f"{slug}: EXAMPLE declared, {path} missing"
            assert isinstance(json.loads(path.read_text(encoding="utf-8")), dict)

    def test_no_html_entity_in_an_escaped_narration_field(self, tools_app):
        """``inputs_used`` renders as ``{{ field }}`` / ``{{ value }}``,
        without ``|safe`` — unlike every prose field beside it. So an
        ``&ndash;`` written there reaches the page as the six literal
        characters, which is exactly what happened. Prose fields may
        keep their entities; these two may not."""
        _, slugs = tools_app
        bad = {}
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            for field, value, _why in example["inputs_used"]:
                for cell in (field, value):
                    if re.search(r"&[a-zA-Z]+;|&#\d+;", cell):
                        bad.setdefault(slug, []).append(cell)
        assert not bad, (
            f"HTML entities in a field rendered without |safe: {bad}"
        )

    def test_structure_file_exists(self, tools_app):
        """The offered download must be a file that is actually served."""
        _, slugs = tools_app
        for slug, example in _examples(slugs).items():
            if not example or not example.get("structure_file"):
                continue
            path = REPO / "static" / "example" / example["structure_file"]
            assert path.is_file(), f"{slug}: {path} is not on disk"


class TestNoDeadLinkInsideAnExample:
    """The regression that would otherwise reach production silently."""

    def test_rendered_tool_page_has_no_job_scoped_url(self, tools_app):
        flask_app, slugs = tools_app
        client = flask_app.test_client()
        broken = {}
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            resp = client.get(f"/tools/{slug}")
            assert resp.status_code == 200, f"{slug} -> {resp.status_code}"
            html = resp.get_data(as_text=True)
            assert "A past run we actually did" in html, (
                f"{slug} declares an EXAMPLE but the page does not render "
                "it — the scan below would be vacuously clean"
            )
            dead = _dead_urls(html)
            if dead:
                broken[slug] = dead
        assert not broken, f"dead links inside a worked example: {broken}"

    def test_partial_rendered_in_isolation_is_also_clean(self, tools_app):
        """Same check one layer down, so a page-level wrapper cannot mask it."""
        flask_app, slugs = tools_app
        from tools import base as tool_base

        for slug, example in _examples(slugs).items():
            if not example:
                continue
            adapter = tool_base.get(slug)
            result = json.loads(
                (
                    REPO / "tools" / slug.replace("-", "_")
                    / "example" / "result.json"
                ).read_text(encoding="utf-8"),
            )
            with flask_app.test_request_context(f"/tools/{slug}"):
                html = flask_app.jinja_env.get_template(
                    adapter.results_partial,
                ).render(job=_stub_job(slug, result), example=True)
            assert not _dead_urls(html), f"{slug}: {_dead_urls(html)}"


class TestTheDetectorIsNotBlind:
    """Without this, the tests above could pass by scanning for nothing."""

    def test_a_real_job_still_emits_job_scoped_urls(self, tools_app):
        """The same fourteen renders, with a real job id.

        This is what stops TestEveryPartialIsExampleSafe passing for the
        wrong reason. If a partial emitted no job-scoped URL even for a
        real job, its clean example would prove nothing — the guard
        would be sitting in front of a door that was never open.

        It replaces an earlier control that rendered rfdiffusion as the
        specimen "with no guard". Once the guard moved into the two
        shared macros, no unguarded partial was left to point at; keying
        the control on the job id instead means it can never be
        invalidated by guarding one more tool.

        Asserted per TOOL, not per (tool, payload shape): a branch may
        legitimately carry no job-scoped link at all. proteina is the
        real case — its partial never passes ``clone_url``, so its
        empty-candidates branch has nothing to suppress. Demanding a
        link from every shape would assert something false about that
        template and force a guard where there is nothing to guard.
        """
        flask_app, slugs = tools_app
        silent = [
            s for s in slugs
            if not any(
                _dead_urls(_render_partial(
                    flask_app, s, job_id="real-job-123", example=False,
                    result=result,
                ))
                for result in _PAYLOAD_SHAPES.values()
            )
        ]
        assert not silent, (
            f"{silent} emitted no job-scoped URL under ANY payload shape "
            "even for a real job, so their worked examples would be clean "
            "for the wrong reason"
        )

    def test_the_guard_is_what_makes_mpnn_clean(self, tools_app):
        """Drop the flag and mpnn's partial must emit its links again."""
        flask_app, _ = tools_app
        from tools import base as tool_base

        adapter = tool_base.get("mpnn")
        result = json.loads(
            (REPO / "tools" / "mpnn" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        with flask_app.test_request_context("/tools/mpnn"):
            html = flask_app.jinja_env.get_template(
                adapter.results_partial,
            ).render(job=_stub_job("mpnn", result), example=False)
        assert _dead_urls(html), (
            "mpnn_results.html emitted no job-scoped URL even unguarded, "
            "so the example=true guard is not what is keeping it clean"
        )


class TestEveryPartialIsExampleSafe:
    """The guard is proven for a tool BEFORE that tool gains a payload.

    It lives in two shared macros, so it can be verified without one —
    which is the difference between shipping an example safely and
    discovering on the public page that its partial was the one nobody
    guarded. (This opened "Thirteen of these tools have no EXAMPLE yet"
    when it was written; all fourteen ship one now, and the property is
    what still matters, not the count.)
    """

    def test_no_partial_emits_a_job_scoped_url_under_the_sentinel(
        self, tools_app,
    ):
        flask_app, slugs = tools_app
        broken = {}
        for slug in slugs:
            for shape, result in _PAYLOAD_SHAPES.items():
                dead = _dead_urls(_render_partial(
                    flask_app, slug, job_id="example", example=True,
                    result=result,
                ))
                if dead:
                    broken[f"{slug}/{shape}"] = dead
        assert not broken, f"job-scoped URLs survive the example guard: {broken}"

    def test_the_sentinel_alone_is_enough(self, tools_app):
        """``example=False`` but the sentinel id: still clean.

        worked_example.html sets both, but an imported macro cannot see
        the ``example`` flag (Jinja needs ``with context``), so for the
        thirteen macro-driven tools the job id is the ONLY signal that
        reaches the guard. If this ever fails, the guard silently
        depends on a variable the macros do not actually receive.
        """
        flask_app, slugs = tools_app
        broken = {}
        for slug in slugs:
            if slug == "mpnn":  # guards itself on ``example``; see above
                continue
            for shape, result in _PAYLOAD_SHAPES.items():
                dead = _dead_urls(_render_partial(
                    flask_app, slug, job_id="example", example=False,
                    result=result,
                ))
                if dead:
                    broken[f"{slug}/{shape}"] = dead
        assert not broken, f"guard depends on a flag the macros never see: {broken}"

    # Copy that names a control the example suppresses. Not cosmetic: the
    # wet-lab panel told the reader the designs "above" were theirs to
    # download and pointed at a shortlist button, on a page carrying
    # neither. A dead link is caught by the scan above; a sentence
    # describing a button that is not there is not, so it is pinned here.
    PROMISES_A_SUPPRESSED_CONTROL = (
        "shortlist button above",
        "designs above are yours to download",
        # opendde said this in TWO places -- the results partial and
        # about["output_summary"]. The panel sentence renders four text
        # blocks above the worked example's HEADING; the two occurrences
        # are about thirty blocks apart. (An earlier version of this
        # comment said the two occurrences were "four visible lines
        # apart", conflating those two measurements, and the commit that
        # was supposed to correct it left it here and said it had not.)
        #
        # #251 guarded the partial, left the panel, and added nothing
        # here, so the half it fixed could come back in silence and the
        # half it missed shipped. Registering the phrase rather than
        # either sentence catches both, and any third that uses the same
        # words -- the comprehension in
        # test_example_copy_does_not_promise_controls_it_hides is a plain
        # case-sensitive `in`, so a REWORDED promise passes. Verified:
        # "Each structure is yours to download, or open in the 3D viewer"
        # is not caught. (This once cited a LINE NUMBER. Exactly one
        # commit did so, and the number was wrong the moment it was
        # written -- 438 against an actual 457, and 476 one commit later.
        # Name the method, not the line.)
        "Download each structure",
        # RETIRED WORDINGS. af2 and colabfold said these directly above
        # example pages that render no download at all: af2's controls are
        # double-gated on `not is_example` AND `pdb_b64`
        # (both gates in af2_results.html) and NEITHER example payload carries a
        # blob, so both pages instructed a download they did not offer.
        # Both are reworded now, which means -- unlike the three entries
        # above -- these are written nowhere, so the control test below
        # cannot vouch for them. They block a return, nothing more.
        #
        # The full phrase, not a bare "Download PDB": esmfold's example
        # page carries a REAL working download button by that name
        # (esmfold_results.html:193, live because its example payload does
        # hold a pdb_b64), so the short form flags it falsely.
        "Download PDB or PAE matrix",
        "Download as PDB or PAE matrix",
        # The adjectival half of the same family. Five tools said
        # "downloadable PDBs" and mpnn said "downloadable as FASTA",
        # five of the six directly above an example page that renders no
        # such control. Weaker than an imperative -- it describes the tool,
        # not the table -- but it sat in the same place and read the
        # same way.
        #
        # boltzgen is the exception and was rescoped anyway: its example
        # page renders exactly ONE .pdb, for rank 1, because its payload
        # carries a single inline blob. "downloadable PDBs" plural still
        # overstated the other four rows. An earlier version of this
        # comment said all six rendered none, which was wrong for
        # boltzgen and wrong about mpnn's wording.
        #
        # NOT registered alongside it: "downloadable as FASTA",
        # which mpnn still carries in scoped form, and "downloadable
        # structures", which proteina still carries while separate work
        # on its clustering promises is in flight.
        #
        # CAVEAT this entry needs and the two above already have: esmfold
        # and boltzgen DO render a working structure download on their
        # example pages (esmfold a data-URI, boltzgen an inline blob on
        # rank 1). If either ever describes its output with this wording
        # the phrase would be true copy and this entry would flag it
        # falsely -- narrow it then, the way "Download PDB" was narrowed
        # to "Download PDB or PAE matrix" for esmfold.
        "downloadable PDBs",
    )

    def test_example_copy_does_not_promise_controls_it_hides(self, tools_app):
        flask_app, slugs = tools_app
        offenders = {}
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            html = flask_app.test_client().get(f"/tools/{slug}").get_data(
                as_text=True,
            )
            # Whitespace-flattened: the raw HTML wraps mid-phrase, so a
            # promise split across two source lines reads normally to a
            # human and was invisible to `p in html`. Demonstrated on
            # comparison.html -- which the OTHER scan below renders, not
            # this one; both had the same hole and both are flattened.
            flat = re.sub(r"\s+", " ", html)
            found = [p for p in self.PROMISES_A_SUPPRESSED_CONTROL if p in flat]
            if found:
                offenders[slug] = found
        assert not offenders, f"example page promises absent controls: {offenders}"

    def test_the_public_pages_make_no_suppressed_promise(self, tools_app):
        """Every page an anonymous visitor can open without a parameter,
        plus the per-tool help guides.

        The scan above walks /tools/<slug> only. The catalog hero read
        "Every pipeline lands ranked candidates with downloadable PDBs"
        -- false for ProteinMPNN, for the folding tools, and for the two
        hardcoded catalog entries -- and nothing here would have noticed.
        A review found it by grepping, not by a test.

        The homepage was exempt while templates/index.html carried the
        bare phrase for its design step. It no longer does -- that copy
        says "downloadable structures" now, for the same format reason
        (BoltzGen writes .cif for most rows) -- so the exemption is gone.

        The path list is DERIVED from url_map rather than written out.
        Two successive reviews found this scan short by a page: first
        /pricing, /showcase and the five /help routes, then /scout/,
        /developability and the auth and legal pages. A hand-written
        list goes stale every time a route is added, and the docstring
        claiming it was complete went stale with it. Login-gated routes
        (302) and non-HTML endpoints drop out on their own responses,
        so nothing here encodes which ones those are.

        NOT covered: anything behind a login, and any parameterised
        route except the tool guides -- /jobs/<id> above all, which is
        where a promise is read against a real result.

        This scan is NOT what found the defect that prompted the last
        extension: /help/faq named ProteinMPNN as the only result
        without a CSV or a star, which is a wrong SCOPE rather than a
        registered phrase, and no entry here matches it. A phrase
        register catches re-use of known-bad wording; it does not check
        that a sentence is true.
        """
        flask_app, slugs = tools_app
        client = flask_app.test_client()
        # Skipped BEFORE the request, because the request itself is the
        # hazard -- not because of what they return. GET /scout/example
        # copies a fixture into a new tmp/<uuid> directory, mints an
        # anon session id, spends a rate-limit bucket and runs
        # cleanup_old_jobs(), which rmtree's over the SHARED tmp/ and
        # has fired destructively in prod before. /scout/progress opens
        # an event stream; /readyz and /healthz read Supabase. None of
        # them answers text/html, so none contributes to this scan.
        #
        # Residual risk, stated: a NEW prose page is still picked up
        # automatically, which is the direction that matters. A new
        # side-effecting endpoint would be probed once until it is
        # added here.
        NO_PROBE = (
            "/api/", "/scout/example", "/scout/progress",
            "/scout/feasibility/", "/health",
            "/readyz", "/metrics", "/debug/",
        )
        # The skip changes NOTHING about which pages are scanned: most
        # of the rules it removes answer non-HTML, and the rest answer
        # text/html only as a 301/302 redirect body, which the status
        # check drops. (An earlier version said every one answers
        # non-HTML; the two /api/ estimate redirects and the scout
        # feasibility stream do not. Named, not counted -- a count
        # here goes stale the next time a route is added.) So no
        # assertion ABOUT PAGES can see the skip, and deleting it was
        # silent until the snapshot below, which is now the only thing
        # holding it.
        # /scout/example mints one job directory per probe.
        tmp_dir = REPO / "tmp"
        before = set(os.listdir(tmp_dir)) if tmp_dir.is_dir() else set()
        paths = [f"/help/tools/{slug}" for slug in slugs]
        for rule in flask_app.url_map.iter_rules():
            if rule.arguments or "GET" not in (rule.methods or ()):
                continue
            if rule.rule.startswith(NO_PROBE):
                continue
            probe = client.get(rule.rule)
            if probe.status_code != 200:
                continue
            if not probe.headers.get("Content-Type", "").startswith(
                "text/html"
            ):
                continue
            paths.append(rule.rule)
        # 14 guides + 16 parameterless HTML pages today. The floor is a
        # vacuity guard: the probe keeps a rule only on a 200 with an
        # HTML content type, so anything that makes the app answer
        # differently -- a 500 from a broken render, a 302 from a login
        # redirect -- silently collapses `paths` to the guides and the
        # scan then passes over almost nothing. Mutation-tested by
        # making the status check unsatisfiable: it fails at 14.
        assert len(paths) >= 25, f"only {len(paths)} pages scanned: {paths}"
        after = set(os.listdir(tmp_dir)) if tmp_dir.is_dir() else set()
        # `==`, not `<=`: a subset test passes every DELETION, and
        # deletion is the half of this hazard with a production
        # incident behind it -- cleanup_old_jobs rmtree's entries it
        # did not create. Executed both ways against the real app
        # with an extra probed route that rmtree'd a staged
        # directory: `<=` passed, `==` failed naming it.
        assert after == before, (
            "probing the route table changed the shared tmp/. "
            f"created: {sorted(after - before)}; "
            f"removed: {sorted(before - after)}. Add the offending "
            "rule to NO_PROBE rather than letting a copy scan touch "
            "state it does not own."
        )
        for path in paths:
            flat = re.sub(
                r"\s+", " ", client.get(path).get_data(as_text=True),
            )
            found = [
                p for p in self.PROMISES_A_SUPPRESSED_CONTROL if p in flat
            ]
            assert not found, (
                f"{path} names a control it does not show: {found}"
            )

    def test_a_real_page_with_nothing_to_download_promises_nothing(
        self, tools_app,
    ):
        """The sentinel is not the only way a page can have no downloads.

        opendde's download line was gated on "not the example page", which
        is not the same as "there is something to download". A real job
        that returns zero designs renders an empty table, and the sentence
        sat above it promising a control for rows that do not exist. The
        gate now also requires raw_designs, and reverting that half was
        caught by nothing until this.
        """
        flask_app, _ = tools_app
        empty = _render_partial(
            flask_app, "opendde", job_id="real-job-1", example=False,
            result={
                # The load-bearing keys a real zero-design opendde job
                # writes, not a minimal stand-in. Six of the eleven the
                # COMPLETED path emits (_fail writes a different, shorter
                # payload); the five omitted -- status, sample, step,
                # cycle, provider_job_id -- reach no branch this
                # exercises.
                # run_pipeline sets designs_total from
                # the job spec, never from len(designs_out). A fixture
                # without it lets the gate be rewritten against
                # designs_total and stay green while the promise breaks
                # on a real run -- demonstrated.
                "designs": [], "designs_total": 5, "designs_completed": 0,
                "n_failures": 5, "tier": "general", "runtime_seconds": 412,
            },
        )
        assert "Download each structure" not in empty, (
            "opendde promises a structure download on a real job that "
            "returned no designs, so there is nothing to download"
        )

    def test_a_real_results_page_still_makes_those_promises(self, tools_app):
        """The control. If the phrases vanished from the real page too,
        the test above would pass by scanning for text nobody writes."""
        flask_app, _ = tools_app
        html = _render_partial(
            flask_app, "boltz2", job_id="real-job-1", example=False,
        )
        assert "shortlist button above" in html, (
            "the phrase is gone from the real results page as well, so the "
            "example-side assertion no longer proves anything"
        )
        # Same control for the opendde entry, which the register gained
        # without one. Deleting that sentence outright rather than guarding
        # it left the block scanning for text nobody writes, and every test
        # stayed green -- the exact vacuity this method exists to catch.
        odd = _render_partial(
            flask_app, "opendde", job_id="real-job-1", example=False,
        )
        assert "Download each structure" in odd, (
            "opendde's real results page no longer offers the download, so "
            "blocking that phrase on the example page proves nothing"
        )
        # The third control assertion, covering the tuple's SECOND live
        # entry -- assert order and tuple order are not the same, and an
        # earlier version of this comment called it the third entry. The
        # tuple has six entries. Two are retired wordings written
        # nowhere, and no control can vouch for those.
        #
        # The third, "downloadable PDBs", WAS live copy when this entry
        # was added -- an earlier version of this comment said it was
        # written nowhere, and following that wrong claim is how a
        # reviewer found three live defects: the completion email
        # promised it for runs that returned nothing (shared/email.py),
        # /tools promised it for every pipeline including the ones that
        # return sequences or a structure
        # (templates/tools/comparison.html), and the homepage promised
        # the format for a design step that includes BoltzGen, which
        # writes .cif (templates/index.html).
        #
        # All three are fixed, so the phrase is in NO template:
        # `git grep -c "downloadable PDBs" -- templates/` is the check,
        # and it is zero. Elsewhere it survives in code that quotes the
        # defect -- this file, tests/test_email_failure_copy.py and
        # shared/email.py. docs/PRODUCT-PLAN.md carried it as a live
        # product bullet rather than a quotation until this commit; a
        # review found it, because "only where code quotes it" was the
        # previous sentence here and was wrong.
        #
        # Do NOT write the repo-wide occurrence count here. A count
        # stated inside a file that itself holds copies of the phrase
        # changes the count as it is written: the previous version of
        # this comment said eleven, and writing it made twelve.
        #
        # All three entries here are retired wordings today -- but this
        # one was not when it was added, which is why it is worth saying
        # so rather than quietly relisting it with the other two.
        # results_shell.html renders this one in the `else` of the same
        # `is_example` branch that carries the shortlist line, so the
        # boltz2 render above holds both.
        assert "designs above are yours to download" in html, (
            "the real results page no longer says the designs are yours to "
            "download, so blocking that phrase on the example page proves "
            "nothing"
        )


class TestExampleNumbersComeFromThePayload:
    """The narration must not drift off the data it sits beside.

    Not a general check — it cannot be — but every figure quoted in
    mpnn's narration is derivable from its result.json, and this pins
    the ones a copy edit is most likely to round away.
    """

    def test_mpnn_narration_matches_its_result_json(self, tools_app):
        _, slugs = tools_app
        example = _examples(slugs)["mpnn"]
        result = json.loads(
            (REPO / "tools" / "mpnn" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        seqs = result["sequences"]
        assert len(seqs) == 2
        # "Two sequences, 129 residues each, recovering 53% and 50% ...
        #  at scores of 0.758 and 0.756."
        assert {len(s["seq"]) for s in seqs} == {129}
        assert [round(s["recovery"] * 100) for s in seqs] == [53, 50]
        # THREE decimals, because that is what the table prints. This
        # line rounded to two and the prose said 0.76 to match it, so
        # both agreed with each other and neither agreed with the page.
        assert [round(s["score"], 3) for s in seqs] == [0.758, 0.756]
        assert "129 residues each" in example["what_came_back"]
        assert "53% and 50%" in example["what_came_back"]
        assert "0.758 and 0.756" in example["what_came_back"]
        assert "2" == example["inputs_used"][2][1]

    def test_boltz2_narration_matches_its_result_json(self, tools_app):
        """Same pin for boltz2. Its scores sit FLAT on the design rather
        than nested under ``scores``, which is the shape difference that
        made the capture script print nothing at all until it handled
        both — so the figures here are worth holding down."""
        _, slugs = tools_app
        example = _examples(slugs)["boltz2"]
        result = json.loads(
            (REPO / "tools" / "boltz2" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        designs = result["designs"]
        assert len(designs) == 12
        assert result["antigen_length"] == 85
        assert result["hotspots_requested"] == [
            54, 57, 58, 61, 62, 67, 72, 75, 86, 91, 93, 96, 99, 100,
        ]
        iptm = [d["iptm"] for d in designs]
        plddt = [d["complex_plddt"] * 100 for d in designs]
        hits = {d["n_hotspot_contacts"] for d in designs}
        # "every one strict_pass ... 0.874 to 0.952 ... 91.3 to 97.1 ...
        #  13 or 14 of the 14 cleft residues"
        assert all(d["filter_status"] == "strict_pass" for d in designs)
        assert (round(min(iptm), 3), round(max(iptm), 3)) == (0.874, 0.952)
        assert (round(min(plddt), 1), round(max(plddt), 1)) == (91.3, 97.1)
        assert hits == {13, 14}
        assert {d["n_hotspots"] for d in designs} == {14}
        blurb = example["what_came_back"]
        for figure in ("0.874", "0.952", "91.3", "97.1", "strict_pass",
                       "13 or 14"):
            assert figure in blurb, f"{figure} missing from what_came_back"
        assert "1YCR" in example["target"] and "85 residues" in example["target"]
        assert example["inputs_used"][2][1] == (
            "54, 57, 58, 61, 62, 67, 72, 75, 86, 91, 93, 96, 99, 100"
        )

        # The reference band is quoted in prose because those folds are
        # NOT rows in the payload — see the comment in meta.py. Nothing
        # in this file can re-derive them, so this pins the shape of the
        # claim instead: three named binders, each with a range, and the
        # affinity caveat that is the whole point of quoting them.
        # 2026-11-27: the reading was cut to three sentences, and the
        # three named folds with their ranges went with it. What survives
        # is the ONE claim those figures existed to support, that a high
        # ipTM is not an affinity ranking, and it still names the binder
        # that makes the point. The ipTM range it quotes IS re-derivable,
        # so that half is pinned against the payload rather than by eye.
        reading = example["how_to_read_it"]
        assert "PMI" in reading, (
            "the reading no longer names the binder that scored lowest "
            "and binds tightest, so 'does not rank affinity' is asserted "
            "with nothing behind it"
        )
        assert "does not rank affinity" in reading
        assert f"{min(iptm):.3f}" in reading and f"{max(iptm):.3f}" in reading

        # No invented price: campaign compute, not a wallet-billed job.
        assert not example.get("cost_usd")
        # No structure_file: static/example/ carries no 1YCR.
        assert not example.get("structure_file")

    def test_bindcraft_narration_matches_its_result_json(self, tools_app):
        """The surface-hydrophobicity column, whose figures went into the
        narration only once the column stopped claiming to be SAP.

        Pinned because that column is the one a reader is most likely to
        misread: it is narrated as a PRECONDITION -- BindCraft's own 0.35
        reject line, already passed by everything on the page -- and the
        two claims that make that reading true are the values themselves
        and the 0.35. If a recapture moves the values, this fails rather
        than leaving prose asserting the old ones.
        """
        _, slugs = tools_app
        example = _examples(slugs)["bindcraft"]
        result = json.loads(
            (REPO / "tools" / "bindcraft" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        rows = result["candidates"]
        assert len(rows) == 2
        # Still stored under the container's own key. shared/score_legends
        # aliases it; the narration must match what is actually in the file.
        assert all("SAP" in (r.get("scores") or {}) for r in rows), (
            "the example payload no longer stores this column under "
            "the container key 'SAP'. If the container was renamed "
            "and the example re-captured, update these reads and the "
            "_COLUMN_ALIASES comment together."
        )
        stored = [r["scores"]["SAP"] for r in rows]
        assert stored == [0.29, 0.30]
        # FIGURE BY FIGURE, not as one joined phrase. "0.29 and 0.30" failed
        # on bolding either numeral -- which the same sentence already does
        # to ipTM -- and on "0.29 / 0.30" and on reordering. The file's own
        # boltz2 test pins figures individually for this reason; a guard that
        # fails on a presentational copy-edit teaches people to loosen it.
        blurb = example["what_came_back"]
        for figure in ("0.29", "0.30", "surface hydrophobicity"):
            assert figure in blurb.lower(), f"{figure} missing from blurb"
        reading = example["how_to_read_it"]
        # Every stored value must actually be under the line the prose
        # says they were pre-filtered by, or the reading is false.
        assert all(v < 0.35 for v in stored)
        # AND IT MUST CARRY THE CORRECTION, NOT MERELY OMIT THE ERROR. On the
        # 101 accepted designs FreeBindCraft publishes for this same target
        # the median is 0.26 and the max 0.34, so roughly three-quarters of
        # accepted designs sit below 0.29/0.30 -- nearer the reject line than
        # most designs that pass. An earlier draft said "are low", which
        # reads as a developability all-clear and is backwards.
        #
        # BOTH DIRECTIONS, because neither alone holds. A draft asserted only
        # `"are low" not in reading`; "is low" walks past it. The draft after
        # that replaced it with the positive pins below and DROPPED the
        # negative, which is strictly worse: appending "Both are low." then
        # satisfies every positive pin, and the earlier draft would at least
        # have caught that one. Substring checks cannot bound what else the
        # prose says, so this asserts what must be present AND excludes the
        # phrasing actually written once.
        # 2026-11-27: the reading was cut to three sentences and the
        # FreeBindCraft reference distribution went with it, so the figures
        # named in the comment above are no longer on the page to compare
        # against. The correction survives in the stronger form: the column
        # is pre-filtered, so it cannot rank these designs at all. That
        # refuses the misreading outright instead of out-arguing it.
        assert "filtered out before you see it" in reading, (
            "the reading no longer says this column is pre-filtered, so "
            "nothing stops a reader taking 0.29 for an achievement"
        )
        assert "cannot rank" in reading, (
            "the reading says the column is filtered but no longer draws "
            "the conclusion, which is the half that corrects the error"
        )
        assert "are low" not in reading and "is low" not in reading, (
            "the reading calls these values low again. They are upper-"
            "quartile among accepted designs; see the comment above"
        )


    # Phrases that OWN an all-failed banner. Every one is a universal
    # negative on its own: it says nothing here cleared the bar, which is
    # the claim the banner makes and the claim a narration has to stand
    # behind. Reserved vocabulary -- the paired test below fails if any of
    # them appears in an example whose banner does NOT fire.
    OWNS_A_FAILING_BANNER = ("none of these", "none of them", "no design here")

    @staticmethod
    def _banner_fires(slug, result):
        """True when ``results_shell.html`` would print the all-failed banner.

        Mirrors that template's condition and nothing else: it fires on
        ``ns.below > 0 and ns.below == ns.total and not ns.foreign``,
        judging every row against THIS tool. An unjudged row (a gate
        column that was never measured) is not a shortfall, so its
        presence keeps the banner silent -- "none of these reaches the
        bar" would otherwise be a claim the measurements do not support.
        """
        import shared.jobs as jobs_mod
        from shared.score_legends import judge

        rows = jobs_mod.candidate_records(result)
        # A row tagged with another tool makes the banner's sentence
        # false, so the template suppresses the banner outright. No
        # example payload carries _source_tool today; without this the
        # guard would demand an acknowledgement for a banner nobody sees
        # the moment one did.
        if any(r.get("_source_tool") not in (None, slug) for r in rows):
            return False
        verdicts = [judge(slug, r) for r in rows]
        below = [v for v in verdicts if v.verdict == "below"]
        return bool(below) and len(below) == len(rows)

    def test_a_failing_payload_is_owned_by_its_narration(self, tools_app):
        """The defect class, not one instance.

        ``results_shell.html`` prints a yellow banner -- "No design here
        reaches ..." / "Every design here falls short on at least one of
        ..." -- when every candidate falls short of this site's bar. The
        boltzgen example is the one payload that trips it, and the first
        draft of its narration said the designs PASSED, twice, in the
        sentences either side of that banner. The numbers were all
        correct; the page contradicted itself anyway, because the
        narration was written against the payload and never read against
        the render.

        So: any example whose payload trips the banner has to say so in
        words. A page can absolutely show a failed run -- that is often
        the honest thing -- but it cannot show one while claiming
        otherwise.

        THE BANNER'S WORDS HAVE MOVED ONCE ALREADY, and the guard and the
        prose it guards went stale together. It used to demand "below
        threshold", the words printed while the banner read a stored
        ``filter_status``; the banner states the measurement now, and the
        boltzgen narration was still saying "the platform marks all five
        of these below threshold" -- describing a page that no longer
        rendered -- while this test certified it. A guard and a sentence
        pinned to the same dead phrase go stale silently together, which
        is why the phrase list is reserved vocabulary checked by the test
        below rather than a quotation of the banner.
        """
        _, slugs = tools_app
        for slug, example in sorted(_examples(slugs).items()):
            path = REPO / "tools" / slug.replace("-", "_") / "example" / "result.json"
            if not path.exists():
                continue
            result = json.loads(path.read_text(encoding="utf-8"))
            if not self._banner_fires(slug, result):
                continue

            blob = " ".join(str(v) for v in example.values()).lower()
            assert any(p in blob for p in self.OWNS_A_FAILING_BANNER), (
                f"{slug}: every design in its example payload falls short "
                "of this site's bar, so the results banner tells the reader "
                "so -- and the narration never does. Say it plainly (any of "
                f"{list(self.OWNS_A_FAILING_BANNER)}), or capture a "
                "different run."
            )

    def test_the_owning_phrases_are_reserved_for_a_failing_banner(
        self, tools_app,
    ):
        """No owning phrase may appear where the banner does NOT fire.

        This is what keeps the list above honest, and it is not
        hypothetical. The list briefly held "reaches the bar", which
        pxdesign's narration already uses to say ONE design PASSED, and
        "not one of", which proteina's already contains. Either would let
        a narration asserting the OPPOSITE of the banner satisfy the
        guard -- the exact contradiction it exists to catch. Two
        independent reviewers found that hole by mutation; the suite
        found nothing, because the guard only ever reads payloads that
        fail, and the loose phrase lives in one that passes.

        A phrase honest passing prose already contains cannot certify a
        failing page. So these are reserved words: if this fails, either
        the phrase is too loose to mean "nothing here cleared the bar"
        and belongs out of the list, or a narration is using a reserved
        phrase loosely and should be reworded.
        """
        _, slugs = tools_app
        checked = 0
        for slug, example in sorted(_examples(slugs).items()):
            path = REPO / "tools" / slug.replace("-", "_") / "example" / "result.json"
            if not path.exists():
                continue
            result = json.loads(path.read_text(encoding="utf-8"))
            if self._banner_fires(slug, result):
                continue
            checked += 1
            blob = " ".join(str(v) for v in example.values()).lower()
            used = [p for p in self.OWNS_A_FAILING_BANNER if p in blob]
            assert not used, (
                f"{slug}: its narration uses {used}, which this file "
                "reserves for owning an all-failed banner -- but this "
                "example's banner does not fire, so either the phrase is "
                "used loosely here or it is too loose to be reserved."
            )
        # Vacuous otherwise: if every example tripped the banner this
        # would pass having compared nothing.
        assert checked >= 5, f"only {checked} non-failing examples examined"

    def test_banner_fires_agrees_with_the_template_on_the_cases_no_example_has(
        self,
    ):
        """The three branches of ``_banner_fires`` no payload exercises.

        Every worked example today is all-below (boltzgen) or not-all-below
        (the rest), so the interesting conditions -- a foreign row, an
        unjudged row, an empty table -- are reached by NO example and the
        helper's agreement with ``results_shell.html`` on them is
        asserted nowhere. An unexercised branch inside a guard is how a
        guard comes to certify falsely: it reads as covered because the
        tests around it are green.

        Each case below is the template's own rule, restated:
        ``ns.below > 0 and ns.below == ns.total and not ns.foreign``.
        """
        below = {"scores": {"pLDDT": 10.0, "refolding_rmsd": 99.0}}
        meets = {"scores": {"pLDDT": 95.0, "refolding_rmsd": 0.5}}
        # Genuinely unjudged: the measured leg MEETS its bar and the
        # other is absent. A row measured at pLDDT 10 with no RMSD is
        # "below", not unjudged -- one leg short is enough, even when
        # another was never measured. Getting that backwards here is
        # what this fixture originally did.
        unjudged = {"scores": {"pLDDT": 95.0}}          # no refolding_rmsd

        fires = self._banner_fires

        # The ordinary firing case, so the negatives below mean something.
        assert fires("boltzgen", {"candidates": [below, below]}) is True
        assert fires("boltzgen", {"candidates": [below, meets]}) is False

        # ns.total == 0: the template never reaches the banner.
        assert fires("boltzgen", {"candidates": []}) is False

        # An unmeasured gate column is NOT a shortfall. "None of these
        # reaches the bar" would be a claim the measurements cannot
        # support, so one unjudged row silences the banner.
        assert fires("boltzgen", {"candidates": [below, unjudged]}) is False

        # ns.foreign: a row from another tool makes the banner's sentence
        # false, so the template suppresses it even though every row is
        # below. This is the branch with no payload behind it.
        foreign = dict(below, _source_tool="pxdesign")
        assert fires("boltzgen", {"candidates": [below, foreign]}) is False
        assert fires("boltzgen", {"candidates": [dict(below, _source_tool="boltzgen")]}) is True

    def test_boltzgen_narration_matches_its_result_json(self, tools_app):
        """Every figure the boltzgen page prints, held against the
        payload it prints them from."""
        _, slugs = tools_app
        example = _examples(slugs)["boltzgen"]
        result = json.loads(
            (REPO / "tools" / "boltzgen" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        cands = result["candidates"]
        assert len(cands) == 5
        assert result["total_designs"] == 200
        assert round(result["runtime_minutes"]) == 82

        def col(name):
            return [c["scores"][name] for c in cands]

        assert round(min(col("ipTM")), 3) == 0.538
        assert round(max(col("ipTM")), 3) == 0.653
        assert round(min(col("pLDDT")), 1) == 69.1
        assert round(max(col("pLDDT")), 1) == 78.2
        assert round(min(col("refolding_rmsd")), 2) == 0.51
        assert round(max(col("refolding_rmsd")), 2) == 1.77

        blob = " ".join(str(v) for v in example.values())
        # 0.51 and 1.77 (the refolding RMSD of ranks 1 and 2) left the
        # prose on 2026-11-27 with the three-sentence cut; the bound the
        # reading now states, "under 1.5", is pinned below against the
        # legend instead. The ranges that remain are still re-derived
        # above, which is what this loop is for.
        for figure in ("200", "69.1 to 78.2", "0.538 to 0.653",
                       "82 minutes", "6.00"):
            assert figure in blob, f"boltzgen narration lost {figure}"

        # The bars the narration quotes are the legend's, not invented:
        # an earlier draft said 2 A was "self-consistent" where the
        # column tooltip says 1.5, and never mentioned the pLDDT bar
        # that 0 of 5 designs clear.
        from shared.score_legends import SCORE_LEGENDS
        assert SCORE_LEGENDS[("boltzgen", "refolding_rmsd")]["good"] == 1.5
        assert SCORE_LEGENDS[("boltzgen", "pLDDT")]["good"] == 80
        assert "1.5" in blob and "80" in blob
        assert not any(
            c["scores"]["pLDDT"] >= 80 for c in cands
        ), "a design now clears pLDDT 80; the narration says none does"

    def test_pxdesign_narration_matches_its_result_json(self, tools_app):
        """Third pin. This example's whole lesson is a contrast between two
        columns, so if either median drifts the page argues for something
        the table no longer shows."""
        _, slugs = tools_app
        example = _examples(slugs)["pxdesign"]
        result = json.loads(
            (REPO / "tools" / "pxdesign" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        cands = result["candidates"]
        scores = [c["scores"] for c in cands]
        iptm = [s["ipTM"] for s in scores]
        plddt = [s["pLDDT"] for s in scores]

        assert len(cands) == 25 == result["total_designs"]
        # TWO COUNTS, AND THE NARRATION MUST QUOTE THE RIGHT ONE. The stored
        # ``filter_status`` is what the CONTAINER decided when this round ran,
        # kept in the fixture as a historical record; the page renders a
        # verdict derived from the measurements every time it loads. They
        # differ here, and that is the whole point of the change: the second
        # design the pipeline passed sits at pLDDT 78, under the 80 bar, and
        # cleared only because PXDesign's own summary said so.
        from shared.score_legends import judge

        assert sum(1 for s in scores if s["filter_status"] == "pass") == 2
        derived = sum(
            1 for c in cands if judge("pxdesign", c).verdict == "meets"
        )
        assert derived == 1
        assert max(iptm) == 0.88
        assert statistics.median(iptm) == 0.14
        assert statistics.median(plddt) == 91
        # The headline claim, re-counted rather than trusted.
        assert sum(
            1 for s in scores if s["pLDDT"] >= 85 and s["ipTM"] < 0.3
        ) == 21
        # Rank 1 is the design the narration describes.
        assert scores[0]["ipTM"] == 0.88 and scores[0]["pLDDT"] == 88.0

        blurb = example["what_came_back"]
        # "one" is the DERIVED count asserted above, not the stored one. If a
        # bar moves, this fails and the copy has to be rewritten with it --
        # which is the guard: a worked example that narrates a number the page
        # no longer shows is exactly the contradiction this change removes.
        for figure in ("25 designs", "<strong>one</strong> reaches the bar",
                       "0.88", "88", "91", "0.14", "21 of the 25"):
            assert figure in blurb, f"{figure} missing from what_came_back"

        # Only ipTM / pLDDT / pAE / filter_status: the four keys the live
        # tool emits. An example that carried complex RMSD or buried area
        # would render a payload shape pxdesign never returns, so those two
        # figures stay in prose and this asserts they cannot creep in.
        assert all(
            set(s) == {"ipTM", "pLDDT", "pAE", "filter_status"} for s in scores
        )
        # 0.50 and 3.0 (the ipTM bar and the RMSD bar) left the reading on
        # 2026-11-27 with the three-sentence cut. The instruction they
        # supported is the sentence that matters and it is still here, and
        # the count it rests on is re-derived above.
        reading = example["how_to_read_it"]
        assert "21 of the 25" in reading
        assert "Sort by ipTM, never by pLDDT." in reading

        # No sequences, no structures, no target identity anywhere.
        blob = json.dumps(result)
        for leaked in ("sequence", "pdb_key", "pdb_content_b64", "struct_path"):
            assert leaked not in blob, f"{leaked} leaked into the payload"
        assert not example.get("structure_file")

        # The length-sweep counts (0, 2, 2 and 4, at 25 per bin) lived in
        # what_we_did_next, and that field was removed from every example on
        # 2026-11-27 because the pages no longer carry a "What happened
        # next" section. There is no prose left making that claim, so there
        # is nothing here to pin it against.
        assert "what_we_did_next" not in example

    def test_proteina_narration_matches_its_result_json(self, tools_app):
        """Proteina's example exists to name one failure mode: the
        generator handing the target's own sequence back as the binder.
        That claim rests on three numbers — how many rows do it, what
        their ``binder_scrmsd`` is, and what their ``af2_plddt`` is — and
        the third is the load-bearing one, because the whole point is
        that pLDDT does NOT flag them. Re-derived here so a copy edit
        cannot soften any of the three."""
        _, slugs = tools_app
        example = _examples(slugs)["proteina"]
        result = json.loads(
            (REPO / "tools" / "proteina" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        cands = result["candidates"]
        assert len(cands) == 64
        assert result["gpu_seconds"] == 3447

        def col(key, rows=None):
            return [c["scores"][key] for c in (rows if rows is not None else cands)]

        # Ranks are the pipeline's own order: total_reward descending.
        assert [c["rank"] for c in cands] == list(range(1, 65))
        rewards = col("total_reward")
        assert rewards == sorted(rewards, reverse=True)

        # "12 passed — ipTM at or above 0.80 with the re-folded complex
        #  landing within 5 A ... ranks 1 to 11 and 13"
        passed = [
            c for c in cands
            if c["scores"]["af2_iptm"] >= 0.80
            and c["scores"]["binder_scrmsd"] < 5.0
        ]
        assert len(passed) == 12
        assert [c["rank"] for c in passed] == list(range(1, 12)) + [13]
        assert "12 passed" in example["what_came_back"]
        assert "ranks 1 to 11 and 13" in example["what_came_back"]

        # "The best scored ipTM 0.89 at pLDDT 0.89, re-folding 1.32 A"
        top = cands[0]["scores"]
        assert round(top["af2_iptm"], 2) == 0.89
        assert round(top["af2_plddt"], 2) == 0.89
        assert round(top["binder_scrmsd"], 2) == 1.32
        assert "1.32 &Aring;" in example["what_came_back"]

        # "Of the 52 that did not pass, 30 failed on the re-fold."
        assert len(cands) - len(passed) == 52
        failed_refold = [c for c in cands if c["scores"]["binder_scrmsd"] >= 5.0]
        assert len(failed_refold) == 30
        assert "52 that did not pass, 30 failed" in example["what_came_back"]

        reading = example["how_to_read_it"]

        # THE SHORTLIST, AND WHY IT IS NOT THE ANSWER. The score profile
        # the prose names catches THIRTEEN rows; only twelve of them are
        # copies. Which twelve is a sequence-vs-target measurement, and
        # this payload deliberately carries no sequences, so the test pins
        # the shortlist and the one member that is not a copy rather than
        # pretending the scores settle it. An earlier draft asserted 12
        # here and was wrong by exactly this row.
        band = [
            c for c in cands
            if c["scores"]["binder_scrmsd"] >= 30.0
            and c["scores"]["af2_iptm"] < 0.10
        ]
        assert len(band) == 13
        # "Thirteen rows here" and "twelve of them are copies" left the
        # reading on 2026-11-27 with the three-sentence cut. The twelve are
        # still named there and still counted here; what_came_back, which is
        # no longer rendered but still guarded, keeps the fuller claim.
        assert "twelve target copies" in reading
        assert "Twelve of those 30" in example["what_came_back"]

        odd = [c for c in band if c["scores"]["af2_plddt"] < 0.70]
        assert [c["rank"] for c in odd] == [55]
        assert round(odd[0]["scores"]["af2_plddt"], 2) == 0.58
        # The thirteenth row, rank 55 at 58.38 on the rendered scale, is no
        # longer described in the reading (2026-11-27 cut), so there is no
        # sentence left to contradict the table. The payload side of that
        # check is kept above, which is what catches a re-capture moving it.
        copies = [c for c in band if c not in odd]
        assert len(copies) == 12

        # pLDDT does NOT flag them: 0.71-0.76, inside the shard's own
        # spread. If a re-capture ever made these look broken on pLDDT,
        # the paragraph would be arguing for a check nobody needs.
        cp = col("af2_plddt", copies)
        assert 0.70 <= min(cp) and max(cp) < 0.77
        # Payload 0-1, prose on the 0-100 scale the table renders.
        assert (round(plddt_on_100(min(cp)), 2),
                round(plddt_on_100(max(cp)), 2)) == (70.79, 75.65)
        assert "70.79 to 75.65" in reading
        cs = col("binder_scrmsd", copies)
        assert 32.0 <= min(cs) and max(cs) <= 44.5
        assert "32 to 44 &Aring;" in reading
        ci = col("af2_iptm", copies)
        assert 0.086 <= min(ci) and max(ci) <= 0.098
        # The prose may not quote this range: the column renders two
        # decimals, so 0.086 is on no row of the table the sentence sits
        # above. Nor may it say "under 0.10" unqualified -- true of the
        # payload, max 0.0977, and false of the PAGE, where five of these
        # twelve cells print exactly 0.10.
        #
        # Two rounds shipped a version of this line: one quoting the raw
        # bound, one quoting the printed values, each repairing the
        # other's fault and reintroducing its own. What settles it is
        # quoting the cells here AND marking the selection rule four
        # lines below as raw, so the two clauses stop competing.
        assert max(ci) < 0.10
        assert sorted({f"{v:.2f}" for v in ci}) == ["0.09", "0.10"]

        # The ipTM sentence, the comparison against the rest of the shard
        # and the rank range were all cut from the reading on 2026-11-27.
        # Their payload derivations stay here, both because they are what a
        # re-capture would move and because the two figures the reading DOES
        # still quote are pinned just below.
        rest = [c for c in cands if c not in copies]
        assert round(statistics.median(col("binder_scrmsd", rest)), 1) == 2.0
        assert round(statistics.median(col("af2_iptm", rest)), 2) == 0.67
        assert min(c["rank"] for c in copies) >= 51
        assert "binder_scrmsd" in reading and "af2_plddt" in reading

        # THE HOTSPOT NOTE IS PINNED TO THE LIVE GATE, not to memory. The
        # first draft of it described the PRE-#130 behaviour — a bare
        # token silently promoted onto chain A — which #130 replaced with
        # a refusal. Prose about a fixed bug reads as current advice, so
        # the claim is asserted against the validator that enforces it.
        from tools import proteina as proteina_adapter

        hotspot_why = example["inputs_used"][1][2]
        assert "refuses a bare" in hotspot_why
        spec, err = proteina_adapter.validate(
            {
                "preset": "protein_binder",
                "target_input": "A1-40,B500-539",
                "hotspot_residues": "520",
                "binder_length_min": "60",
                "binder_length_max": "80",
                "_has_custom_target": "1",
            },
            {},
        )
        assert err and spec is None, (
            "a bare hotspot on a two-chain proteina run is accepted again — "
            "the worked example tells the reader it is refused"
        )

        # THE pLDDT POLARITY CHECK the previous EXAMPLE = None note asked
        # for. Pre-#129 payloads stored 1 - pLDDT, which flips both signs.
        # This is the assertion a re-capture from an old run cannot pass.
        plddt, iptm = col("af2_plddt"), col("af2_iptm")
        assert statistics.correlation(plddt, iptm) > 0.5
        assert statistics.correlation(plddt, rewards) > 0.5
        assert (statistics.median(col("af2_plddt", cands[:12]))
                > statistics.median(col("af2_plddt", cands[-12:])))

        # rf3_score is ABSENT, not zero. The narration tells the reader why
        # there is no such column: this preset does not run RF3, and
        # templates/components/candidate_table.html drops the column only when
        # no row has a value, so a stub 0 would bring it back
        # (test_proteina_drops_rf3_score_only_when_no_row_has_one).
        #
        # cluster_id is absent too and is NOT narrated, because it is no longer
        # a rendered column (shared/result_columns.py, 2026-09-10). The key set
        # below is the whole check that it stays out of the payload.
        for c in cands:
            assert set(c["scores"]) == {
                "total_reward", "af2_iptm", "af2_plddt", "binder_scrmsd",
            }
        assert "rf3_score" in example["inputs_used"][4][2]

        blob = json.dumps(result)
        for leaked in ("sequence", "pdb_key", "pdb_content_b64", "struct_path"):
            assert leaked not in blob, f"{leaked} leaked into the payload"
        assert not example.get("structure_file")

        # The campaign-scale claim (17,024 designs, 29%) lived in
        # what_we_did_next, removed from every example on 2026-11-27 with
        # the "What happened next" section. It was never derivable from this
        # payload, so with the sentence gone there is nothing to pin.
        assert "what_we_did_next" not in example

    def test_proteina_drops_rf3_score_only_when_no_row_has_one(self, tools_app):
        """protein_binder never writes rf3_score; one row with a value brings
        the column back."""
        flask_app, _ = tools_app
        result = json.loads(
            (REPO / "tools" / "proteina" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )

        def render():
            return _render_partial(
                flask_app, "proteina", job_id="example", example=True,
                result=result,
            )

        html = render()
        assert 'data-col="af2_iptm"' in html
        assert 'data-col="rf3_score"' not in html
        result["candidates"][0]["scores"]["rf3_score"] = 0.5
        assert 'data-col="rf3_score"' in render()

    # GPU-seconds behind each example's recorded cost. proteina carries it
    # in the payload; pxdesign's payload records runtime_minutes instead.
    # The four predictors record it as runtime_seconds, which for these
    # jobs equals the gpu_seconds_used the wallet settled on.
    _EXAMPLE_GPU_SECONDS = {
        "proteina": 3447.0,
        "pxdesign": 1380.0,
        "esmfold": 32.0,
        "colabfold": 55.0,
        "af2": 73.0,
        "esmfold2-design": 306.0,
        # job e291f753, gpu_seconds_used 98 (tools/opendde/meta.py EXAMPLE).
        "opendde": 98.0,
        # 4944 s is what the boltzgen example's run consumed; the
        # settled charge for it is what that page must print. The figure
        # is NOT frozen: #211 re-billed at the GPU class the container
        # actually runs on and moved this from $8.64 to $6.00 (and
        # pxdesign's from $1.68 to $2.41), which this guard caught on the
        # merge. That is the whole point of pinning it here rather than
        # trusting the number in the page. Absent, and the price on that
        # page was pinned by nothing: a reviewer found the two guards
        # that check FIGURES and COST both skipped this tool, which is
        # why adding a whole worked example moved the suite count by
        # zero.
        "boltzgen": 4944.0,
        # 217 s, read off the run artefact this example narrates --
        # docs/scoping/rung4-probe/gpu_result_20261103T114437.json gives
        # wall_s 217.4, and tools/rfd4/example/result.json carries it as
        # runtime_seconds 217, the same key the four predictors above use.
        # The loop below walks the slugs the registry hands the app, which
        # has carried rfd4 since step 7A, so this entry pins the $0.38.
        "rfd4": 217.0,
    }

    def test_recorded_cost_is_what_this_tool_would_charge(self, tools_app):
        """``cost_usd`` records what that run was charged, so it has to be
        the CUSTOMER-facing charge rather than the raw Modal cost. The two
        differ by shared.wallet.WALLET_MARKUP, and the first pxdesign
        example quoted the raw figure — 41% under what the wallet would
        actually settle at. It is no longer rendered; calibration comments
        in shared/pdb_preflight_rules.py still cite it.

        Recomputing it here ties the record to the rate card: change a
        tool's ``gpu_class`` in shared/wallet_estimates.py and this fails
        rather than leaving a stale record."""
        from decimal import Decimal

        from shared.wallet import compute_charge_usd
        from shared.wallet_estimates import TOOL_SPECS

        _, slugs = tools_app
        for slug, example in _examples(slugs).items():
            gpu_seconds = self._EXAMPLE_GPU_SECONDS.get(slug)
            if gpu_seconds is None:
                continue
            spec = TOOL_SPECS[slug]
            expected = compute_charge_usd(gpu_seconds, spec.gpu_class)
            assert Decimal(example["cost_usd"]) == expected.quantize(
                Decimal("0.01"),
            ), (
                f"{slug} example says ${example['cost_usd']} but "
                f"{gpu_seconds:.0f} GPU-s on {spec.gpu_class} settles at "
                f"${expected}"
            )


    # ---------------- the four predictors ----------------
    #
    # Each of these examples is built on ONE reading of its payload, and
    # the reading is the whole value of the page: a mean that hides a
    # shape, a spread too narrow to rank, a top score that must not be
    # ordered. A copy edit that rounds a figure away takes the lesson
    # with it, so every number the prose quotes is recomputed here from
    # the JSON beside it.

    @staticmethod
    def _plddt_pct(result):
        """Per-residue pLDDT on a 0-100 scale.

        ESMFold reports 0-1 and ColabFold reports 0-100 for the same
        metric. Each page prints its own payload raw, so the NARRATION
        differs by tool on purpose -- but a distribution has to be
        compared on one scale, which is this.
        """
        vals = result["plddt_per_residue"]
        scale = 100.0 if max(vals) <= 1.0 else 1.0
        return [v * scale for v in vals]

    def test_esmfold_narration_matches_its_result_json(self, tools_app):
        """The disordered-protein reading: low EVERYWHERE, which is the
        correct answer rather than a failure. The claim that carries it
        is that no residue reaches 70 -- one residue at 71 would make
        the page wrong."""
        _, slugs = tools_app
        example = _examples(slugs)["esmfold"]
        result = json.loads(
            (REPO / "tools" / "esmfold" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        assert result["total_length"] == 304
        assert result["mean_plddt"] == 0.39
        assert round(result["ptm"], 3) == 0.119

        # TWO scales, asserted as two halves that must agree.
        #
        # The PAYLOAD stores 0-1, because that is what ESMFold's head
        # returns and the stored job is not rewritten. The PAGE renders
        # 0-100, because plddt_on_100 normalises at display time. The
        # prose describes the PAGE. Asserting only one half is how the
        # original defect shipped: the old version of this test
        # normalised the payload to whatever scale the prose used, so it
        # certified the prose against the data while the reader was shown
        # something else.
        from shared.metric_glossary import plddt_on_100

        raw = result["plddt_per_residue"]
        assert len(raw) == 304
        assert max(raw) <= 1.0, "the stored payload is on 0-1"

        shown = [plddt_on_100(v) for v in raw]
        assert max(shown) > 1.0, "the displayed value is on 0-100"
        assert sum(1 for v in shown if v >= 70) == 0, (
            "the example's central claim is that NOTHING reaches 70"
        )
        assert round(max(shown), 1) == 65.9
        # The strip's own colour buckets, because "the whole strip is red"
        # was the claim before this and 26 residues are not red.
        assert sum(1 for v in shown if v < 50) == 278
        assert sum(1 for v in shown if 50 <= v < 70) == 26
        assert sum(1 for v in shown if v >= 90) == 0

        longest = run = 0
        for v in shown:
            run = run + 1 if v >= 50 else 0
            longest = max(longest, run)
        assert longest == 10

        came = example["what_came_back"]
        assert "39.00" in came and "0.119" in came
        assert "65.9" in came and "278 of 304" in came
        assert "26 are amber" in came
        assert "10 residues" in came
        assert "<strong>Not one residue reaches 70</strong>" in came
        # The page no longer needs a units caveat, and must not carry a
        # stale one. Both were true of this page at different times.
        assert "0-to-1 scale" not in came
        # The reading, not just the numbers.
        # Reworded on 2026-11-27 from "correct answer, not a failed run";
        # the claim is the same one and this pins the new wording.
        assert (
            "the correct answer rather than a failed run"
            in example["how_to_read_it"]
        )

    def test_colabfold_narration_matches_its_result_json(self, tools_app):
        """The opposite reading on a similar-looking number: a mean that
        hides a folded core plus a floppy tail. The 22-residue boundary
        is load-bearing -- it is what turns 'redesign it' into 'trim
        22 residues'."""
        _, slugs = tools_app
        example = _examples(slugs)["colabfold"]
        result = json.loads(
            (REPO / "tools" / "colabfold" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        assert result["total_length"] == 101
        assert result["mean_plddt"] == 61.05
        assert result["ptm"] == 0.62
        assert result["num_recycles"] == 2
        assert result["use_templates"] is False

        pct = self._plddt_pct(result)
        lead = 0
        while lead < len(pct) and pct[lead] < 50:
            lead += 1
        assert lead == 22, "the N-terminal disordered run is the finding"
        rest = pct[lead:]
        assert len(rest) == 79
        assert round(sum(rest) / len(rest), 1) == 67.3
        assert round(max(pct), 1) == 89.9
        assert sum(1 for v in rest if v >= 70) == 27

        came = example["what_came_back"]
        for figure in ("61.05", "0.62", "22 residues", "67.3", "89.9",
                       "27 residues"):
            assert figure in came, figure
        assert "The mean cannot tell those apart" in example["how_to_read_it"]

    def test_af2_narration_matches_its_result_json(self, tools_app):
        """A confident fold whose only low residues are the C-terminal
        tail. If a future capture moved the low residues off the chain end,
        the 'a few at a chain end is normal' reading would stop being true."""
        _, slugs = tools_app
        example = _examples(slugs)["af2"]
        result = json.loads(
            (REPO / "tools" / "af2" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        assert result["tier"] == "standalone"
        assert result["num_chains"] == 1 and result["total_aa"] == 76
        assert result["iptm"] is None, (
            "the narration says there is no ipTM row because this is a monomer"
        )
        plddt = result["plddt_per_residue"]
        assert len(plddt) == 76
        assert result["mean_plddt"] == 95.4 and result["ptm"] == 0.83
        assert round(min(plddt), 1) == 53.1 and round(max(plddt), 1) == 98.5
        assert sum(1 for v in plddt if v > 90) == 71
        low = [i + 1 for i, v in enumerate(plddt) if v <= 90]
        assert low == [72, 73, 74, 75, 76]
        assert plddt.index(min(plddt)) == 75

        came = example["what_came_back"]
        for figure in ("95.4", "0.83", "53.1 to 98.5", "71 of the 76",
                       "the last five"):
            assert figure in came, figure
        read = example["how_to_read_it"]
        assert "final residue" in read
        assert "0.70" not in read and "0 to 1" not in read

    def test_esmfold2_design_narration_matches_its_result_json(
        self, tools_app,
    ):
        """The top-scoring design is the rejected one. That inversion is
        the entire example, so it is asserted as a RELATION between the
        two rows rather than as two remembered numbers -- swap the
        payload for one where the best score also passes and this
        fails, as it should."""
        _, slugs = tools_app
        example = _examples(slugs)["esmfold2-design"]
        result = json.loads(
            (REPO / "tools" / "esmfold2_design" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )
        designs = result["designs"]
        assert len(designs) == 2
        assert result["target_name"] == "pd-l1"
        assert result["is_antibody"] is False

        best = max(designs, key=lambda d: d["iptm"])
        worst = min(designs, key=lambda d: d["iptm"])
        assert best["filter_status"] == "drop", (
            "the example teaches that the HIGHEST ipTM was rejected"
        )
        assert worst["filter_status"] == "strict_pass"
        assert best["isoelectric_point"] > 6 > worst["isoelectric_point"]

        assert round(best["iptm"], 3) == 0.956
        assert round(worst["iptm"], 3) == 0.935
        assert round(best["isoelectric_point"], 2) == 11.95
        assert round(worst["isoelectric_point"], 2) == 5.67
        # ipTM separates them by noise; pI separates them by a mile.
        assert round(best["iptm"] - worst["iptm"], 2) == 0.02

        came = example["what_came_back"]
        for figure in ("0.956", "0.935", "5.67", "11.95"):
            assert figure in came, figure
        # 2026-11-27: the three-sentence cut dropped both of those
        # sentences. The warning they carried, that the top ipTM is the
        # design you must not order, survives as the reason for reading pI
        # first, and the pI figures that make it true are pinned above.
        read = example["how_to_read_it"]
        assert "puts the worst design on top" in read, (
            "the reading no longer warns that sorting by ipTM promotes the "
            "disqualified seed, which is the whole point of this example"
        )
        assert "11.95" in read and "5.67" in read

    def test_no_example_warns_that_its_own_scores_are_not_measurements(
        self, tools_app,
    ):
        """An example must not carry an era notice about itself.

        components/score_era_notice.html renders whenever
        score_legends.score_era_caveat cannot tell WHEN a run happened, and
        that unknown-date case over-warns on purpose -- the pooled target page
        has no per-row date and still needs the warning. A worked example is
        rendered through a STUB job, so if that stub carries no ``created_at``
        the notice fires on every example that has an era caveat registered
        for its tool, printing "these scores are not measurements" directly
        above the numbers the page exists to teach.

        components/worked_example.html passes ``ex.ran_on`` into the stub for
        exactly this reason. This is what keeps it there: delete that line and
        the RFdiffusion example starts disclaiming itself.

        Asserted for every tool, not just RFdiffusion, because the next tool
        to get an era caveat inherits the same trap and nothing else would
        catch it.
        """
        from shared.score_legends import SCORE_LEGENDS

        dated = {
            tool for (tool, _col), legend in SCORE_LEGENDS.items()
            if legend.get("caveat_before")
        }
        assert dated, (
            "no legend carries caveat_before any more, so this check cannot "
            "fire; re-point it rather than leave it passing"
        )

        app, slugs = tools_app
        offenders = {}
        checked = []
        with app.test_client() as client:
            for slug, example in _examples(slugs).items():
                if not example or slug not in dated:
                    continue
                checked.append(slug)
                assert example.get("ran_on"), (
                    f"{slug} has an era caveat and a worked example but no "
                    f"'ran_on', so the stub job has no date and the notice "
                    f"cannot be gated"
                )
                page = client.get(f"/tools/{slug}").get_data(as_text=True)
                if "data-score-era-notice" in page:
                    offenders[slug] = "renders the era banner over its example"
        assert checked, (
            "no tool has BOTH an era caveat and a worked example, so this "
            "test is measuring nothing"
        )
        assert not offenders, offenders

    def test_narration_does_not_cite_a_score_the_table_never_shows(
        self, tools_app,
    ):
        """A score named in the prose must be a column the table renders.

        The sibling test below does this for INPUT field names. Scores
        needed their own, and not hypothetically: the bindcraft narration
        was first written around ``Target_RMSD`` 0.38 -- the number that
        says AlphaFold rebuilt the known target correctly, and so the one
        most worth teaching, given that scoring a design against a
        MISFOLDED target is exactly what was wrong with RFdiffusion
        before the September 2026 fix. It is in the payload and it is not
        in bindcraft's column list, so the page never showed it. The
        prose sent the reader hunting for a column that is not there.

        The obvious version of this scrapes the rendered <th> text and
        was written first. It is unsound twice over and both showed up
        immediately: a header carries a DISPLAY LABEL, not a key, so
        proteina's ``total_reward`` renders as "Reward" and read as
        missing; and the <th> regex swallowed a page-local <style>
        block, quietly promoting every CSS word to a column name. The
        declared column list is the actual source of truth, so use it.

        Scope, stated rather than assumed: only the tools in
        ``_TOOL_RESULT_COLUMNS`` are checked, since a tool absent from it
        has no declared list to compare against. And it matches the key,
        not paraphrases of it -- the same bad draft also said "interface
        pAE column" for ``i_pAE``, which this would not catch. Prose has
        no compiler; this narrows the gap, it does not close it.
        """
        from shared.result_columns import _TOOL_RESULT_COLUMNS

        # Numeric keys that are not scores.
        NOT_A_SCORE = {"rank", "idx", "seed", "id", "index", "length",
                       "runtime_seconds"}

        _, slugs = tools_app
        offenders = {}
        checked = []
        for slug, example in sorted(_examples(slugs).items()):
            if not example:
                continue
            declared = _TOOL_RESULT_COLUMNS.get(slug)
            if not declared:
                continue
            path = (REPO / "tools" / slug.replace("-", "_")
                    / "example" / "result.json")
            if not path.exists():
                continue
            result = json.loads(path.read_text(encoding="utf-8"))
            rows = result.get("candidates") or result.get("designs") or []
            if not rows or not isinstance(rows[0], dict):
                continue
            scores = rows[0].get("scores")
            if not isinstance(scores, dict):
                scores = rows[0]

            shown = {c.lower() for c in declared}
            prose = " ".join(str(v) for v in example.values()).lower()
            prose_tokens = " " + " ".join(
                re.findall("[a-z0-9]+", prose)) + " "

            for key, val in sorted(scores.items()):
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    continue
                if key.lower() in shown or key.lower() in NOT_A_SCORE:
                    continue
                checked.append((slug, key))
                # Token phrase, not a substring: 'ptm' must not match
                # inside 'iptm'. A word-boundary regex is a trap here --
                # the escapes did not survive the tools that write this
                # file, and a mangled anchor fails OPEN. Tokens need no
                # escapes.
                phrase = " " + " ".join(
                    re.findall("[a-z0-9]+", key.lower())) + " "
                if phrase in prose_tokens:
                    offenders.setdefault(slug, []).append(key)

        assert len(checked) >= 5, (
            f"only {len(checked)} undisplayed score keys examined "
            f"({checked}); this guard is measuring almost nothing"
        )
        assert not offenders, (
            "worked-example prose names a score that is not in that "
            f"tool's declared result columns: {offenders}"
        )

    def test_input_field_names_exist_on_the_form(self, tools_app):
        """``inputs_used`` names a form field and the value put in it, and
        it renders directly below that form. A name the form does not use
        sends the reader looking for a control that is not there.

        Caught four of these by hand on the predictors: the pages said
        "Mode / Single sequence", "Recycles" and "Use templates" where
        the forms say "Preset / Standalone, one FASTA", "Number of
        recycles" and "Use PDB templates" -- and one named a "Model"
        field that does not exist at all, because AF2 derives monomer vs
        multimer from the record rather than asking. Prose is the surface
        with no compiler, so it gets this instead.
        """
        app, slugs = tools_app

        # Match against the RENDERED <label> text, exactly. Scanning the
        # template SOURCE for a substring is the obvious version and it
        # is hollow three ways over: it matches Jinja comments, which are
        # stripped before anyone sees them; it matches CSS inside a
        # <style> block, so "grid-template-columns" passes; and being a
        # substring it accepts a truncation of a real label, which sends
        # the reader hunting for a control whose name does not quite
        # match. Four of those were live here.
        wrong = {}
        with app.test_client() as client:
            for slug, example in _examples(slugs).items():
                if not example:
                    continue
                html = client.get(f"/tools/{slug}").get_data(as_text=True)
                labels = _form_labels(html)
                assert labels, f"{slug}: no form labels rendered at all"
                for field, _value, _why in example["inputs_used"]:
                    if field not in labels:
                        near = [l for l in labels if l.startswith(field)]
                        wrong.setdefault(slug, []).append(
                            f"{field!r}" + (f" (label is {near[0]!r})"
                                            if near else " (no such label)")
                        )
        assert not wrong, (
            "worked-example input names that are not a form label, "
            f"exactly as rendered: {wrong}"
        )


class TestCaptureScrubsBeforeItPublishes:
    """scripts/capture_example_result.py pulls from the PRODUCTION jobs
    table and writes into a page anyone can read. The scrub is the only
    thing between a customer's run and a public URL, so it is tested
    rather than eyeballed."""

    def test_sensitive_keys_are_stripped_at_every_depth(self):
        from scripts.capture_example_result import scrub

        payload = {
            "tier": "pilot",
            "user_email": "someone@example.com",
            "candidates": [
                {"rank": 1, "storage_path": "s3://bucket/x.pdb", "score": 0.8},
                {"rank": 2, "nested": {"workspace_id": "ws_1", "keep": "yes"}},
            ],
        }
        clean, removed = scrub(payload)
        flat = json.dumps(clean)
        for leaked in ("someone@example.com", "s3://bucket", "ws_1"):
            assert leaked not in flat, f"{leaked} survived the scrub"
        assert clean["tier"] == "pilot"
        assert clean["candidates"][0]["score"] == 0.8
        assert clean["candidates"][1]["nested"]["keep"] == "yes"
        assert set(removed) == {
            "user_email",
            "candidates[0].storage_path",
            "candidates[1].nested.workspace_id",
        }

    def test_inline_pdb_is_kept_only_for_the_top_designs(self):
        """Keeping the blob AND dropping the key is what makes the
        example's own .pdb download work: candidate_table falls back to
        a self-contained data: URI when there is no storage key. Every
        other design drops the blob, because eight of them is 3.5 MB."""
        from scripts.capture_example_result import trim_structures

        result = {"candidates": [
            {"rank": i, "pdb_key": f"d{i}.pdb", "pdb_content_b64": "UERC"}
            for i in range(4)
        ]}
        assert trim_structures(result, 1) == 1
        top, rest = result["candidates"][0], result["candidates"][1:]
        assert top["pdb_content_b64"] == "UERC" and "pdb_key" not in top
        for row in rest:
            assert "pdb_content_b64" not in row
            assert row["pdb_key"]

    def test_inline_pdb_zero_keeps_none(self):
        from scripts.capture_example_result import trim_structures

        result = {"candidates": [{"pdb_key": "d.pdb", "pdb_content_b64": "X"}]}
        assert trim_structures(result, 0) == 0
        assert "pdb_content_b64" not in result["candidates"][0]


# ── The publishing rule ──────────────────────────────────────────────
#
# Written down here because a test enforcing an unwritten rule drifts
# the moment two people read it differently:
#
#   No CUSTOMER or CAMPAIGN designed sequence may reach a public page.
#
# Scores are always fine. So is the sequence of a PUBLISHED reference
# protein — that is what lets a reader check the example against the
# literature instead of taking our word for it. So is one of our own
# demo designs on a published reference backbone: there is no customer
# target behind it. Everything else is somebody's IP on an index,follow
# URL.
#
# Every sequence allowed to ship is named below with the reason it is
# allowed. A new one fails until someone writes its reason down, and
# that is the point: the question is not "does this look like a design"
# — the detector already answers that — it is "whose design is it",
# which only a human knows.
MIN_PUBLISHED_SEQUENCE = 25

PUBLISHABLE_SEQUENCES = {
    ("mpnn", "sequences[0].seq"): (
        "our own ProteinMPNN demo redesign of hen egg-white lysozyme, "
        "PDB 1HEW chain A: a published backbone, no customer target"
    ),
    ("mpnn", "sequences[1].seq"): (
        "second sample from the same 1HEW demo run"
    ),
    ("esmfold", "sequence"): (
        "human myelin basic protein, a published reference sequence -- it "
        "is what lets a reader check this example against the literature"
    ),
    ("boltzgen", "candidates[0].pdb_content_b64"): (
        "the delivered complex from our own BoltzGen demo run against a "
        "PUBLISHED target: chain A is human PD-L1, the extracellular "
        "domain of PDB 4ZQK, and chain B is the 57-residue binder that run "
        "designed against it. A published reference plus one of our own "
        "demo designs on it -- no customer target, no campaign design. It "
        "is kept inline deliberately: the download on the example page is "
        "this file, and a worked example whose download does not work "
        "teaches the wrong thing about the tool"
    ),
    ("af2", "pdb_b64"): (
        "human ubiquitin, a published reference sequence "
        "(static/example/ubiquitin.fasta), folded on Leo's own account"
    ),
    ("esmfold", "pdb_b64"): (
        "the folded structure OF that published reference; the sequence it "
        "encodes is the cleared one above"
    ),
}

_AA1 = set("ACDEFGHIKLMNPQRSTVWY")
_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}


def _ca_sequence(pdb_text: str) -> str:
    """The one-letter sequence a reader can recover from CA records."""
    return "".join(
        _AA3.get(line[17:20].strip(), "X")
        for line in pdb_text.splitlines()
        if line.startswith("ATOM") and line[12:16].strip() == "CA"
    )


def _sequence_in(value):
    """``(kind, sequence)`` if ``value`` publishes a protein sequence.

    TWO ways, because guarding only the first is how the earlier
    version of this check passed while a design shipped. A bare string
    is the obvious one. A base64 structure is the one that got through:
    dropping the ``sequence`` KEY and keeping ``pdb_b64`` leaves the
    whole sequence on the page, recoverable from the CA records by
    anyone who clicks Download PDB.
    """
    if not isinstance(value, str) or len(value) < MIN_PUBLISHED_SEQUENCE:
        return None
    if set(value.upper()) <= _AA1:
        return ("bare sequence", value)
    if len(value) >= 200:
        try:
            text = base64.b64decode(value, validate=True).decode(
                "utf-8", "replace"
            )
        except Exception:
            return None
        if "ATOM" in text:
            seq = _ca_sequence(text)
            if len(seq) >= MIN_PUBLISHED_SEQUENCE:
                return ("structure", seq)
    return None


def _published_sequences(obj, path=""):
    """Every publishable sequence in ``obj``, at any depth."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            child = f"{path}.{key}" if path else str(key)
            yield from _published_sequences(val, child)
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            yield from _published_sequences(val, f"{path}[{i}]")
    else:
        found = _sequence_in(obj)
        if found:
            yield (path, *found)


def _example_payloads(slugs):
    """``{slug: payload}`` for every tool that actually ships one."""
    out = {}
    for slug, example in _examples(slugs).items():
        if not example:
            continue
        path = REPO / "tools" / slug.replace("-", "_") / "example"
        out[slug] = json.loads((path / "result.json").read_text("utf-8"))
    return out


class TestNoUnclearedSequenceReachesAPublicPage:
    """The publishing rule, enforced on VALUES rather than key names.

    The obvious shape for this guard is a list of the key names a
    designed sequence has been seen under. That is a proxy for the
    rule, not the rule: it cannot see a design stored under a key
    nobody thought of, and it cannot see one encoded inside a
    structure blob at all.
    """

    def test_every_published_sequence_has_been_cleared(self, tools_app):
        _app, slugs = tools_app
        uncleared = []
        for slug, payload in _example_payloads(slugs).items():
            for where, kind, seq in _published_sequences(payload):
                if (slug, where) not in PUBLISHABLE_SEQUENCES:
                    uncleared.append(
                        f"{slug}: {len(seq)} residues as a {kind} at "
                        f"{where} -> {seq[:40]}..."
                    )
        assert not uncleared, (
            "a sequence reaches a public page with no recorded reason.\n"
            + "\n".join(uncleared)
            + "\n\nIf it is a published reference or one of our own demo "
            "designs on a published backbone, add it to "
            "PUBLISHABLE_SEQUENCES with the reason. If it belongs to a "
            "customer or a campaign it must not ship: drop the key, and "
            "drop any structure blob that encodes it."
        )

    def test_the_detector_is_not_blind(self, tools_app):
        """Positive control. Every cleared entry must still be FOUND,
        otherwise the test above passes by detecting nothing at all —
        which is the failure mode it exists to replace."""
        _app, slugs = tools_app
        seen = set()
        for slug, payload in _example_payloads(slugs).items():
            for where, _kind, _seq in _published_sequences(payload):
                seen.add((slug, where))
        assert seen >= set(PUBLISHABLE_SEQUENCES), (
            "the detector no longer finds sequences it has cleared, so "
            "it would not find an uncleared one either. Missing: "
            f"{sorted(set(PUBLISHABLE_SEQUENCES) - seen)}"
        )

    def test_a_structure_blob_cannot_smuggle_a_sequence(self):
        """The leak a key-name check cannot see, in isolation."""
        pdb = "\n".join(
            f"ATOM  {i:5d}  CA  LEU A{i:4d}      0.000   0.000   0.000"
            for i in range(1, 41)
        )
        blob = base64.b64encode(pdb.encode()).decode()
        found = list(_published_sequences({"pdb_b64": blob}))
        assert found == [("pdb_b64", "structure", "L" * 40)]


# Every real captured run, keyed by the tool that produced it, is a set of
# readings on the SAME scale a legend bar claims to judge. That pairing is
# what makes the guard below possible.
_CANDIDATE_LIST_KEYS = ("candidates", "designs", "sequences")

# How far past its own strict bar every design in a captured run may sit
# before the column stops being able to discriminate. Not tuned to one
# instance: measured over every worked example, the busiest legitimate column
# is boltz2's hotspot count and the defect this guard was written for --
# bindcraft's surface hydrophobicity against a bar meant for a Spatial
# Aggregation Propensity -- sat more than six times further out. Anything in
# between is a column nobody can fail, which is the same fact whether the
# cause is a scale mismatch or a bar set where the data never goes.
#
# BOUNDED ON BOTH SIDES BY test_the_threshold_sits_between_the_two_populations
# below. A ceiling alone let this be relaxed to 16.0 with every test green --
# a 3.2x silent weakening, found by mutation. The floor is the measured
# legitimate margin; the ceiling is the defect's.
#
# The narrowest real headroom is boltz2's hotspot count, and it is the one
# margin set by a USER INPUT rather than by physics: the column counts
# contacted hotspots against a fixed bar of 5, so a future capture on a large
# epitope where every design contacts 25+ would trip this guard on a correct
# legend. The higher-is-better columns whose bar shares their value's scale
# need an unreachable reading to trip (pLDDT would need 450) -- but that is a
# fact about those bars, not about bounded columns in general: a
# lower-is-better margin is bar/worst and grows without limit as the readings
# approach zero, which is how a bounded 0-1 column produced the 16.67x this
# guard exists for.
_MAX_MARGIN_OVER_BAR = 5.0


def _example_rows(payload):
    """The per-design records in a worked-example payload."""
    for key in _CANDIDATE_LIST_KEYS:
        rows = payload.get(key)
        if isinstance(rows, list):
            return rows
    return []


def _example_margins(payloads):
    """``{(tool, column): (margin, bar, worst, n)}`` over every barred legend.

    ONE COPY, DELIBERATELY. The sweep and the threshold-band test below both
    need this and were first written as two hand-copied loops. They had
    already drifted apart on the divide-by-zero branch -- one returned
    ``inf`` where the other returned ``0.0`` -- which is a disagreement about
    the single number both tests exist to reason about. A guard whose two
    halves compute their subject differently cannot be trusted about either.

    ``margin`` is how far past its own strict bar the WORST design in a
    captured run sits. A legend stating no bar is skipped, as is a column
    the resolver finds nothing for.
    """
    out = {}
    for slug, payload in payloads.items():
        rows = _example_rows(payload)
        for (tool, column), legend in SCORE_LEGENDS.items():
            if tool != slug:
                continue
            bar = legend.get("excellent", legend.get("good"))
            if bar is None:              # a legend may state no bar
                continue
            # _resolve_state is the SAME resolution the table and the verdict
            # use, aliases and the pLDDT rescale included, so this compares
            # the number a reader is actually shown.
            values = [
                value
                for value, state in (
                    _resolve_state(row, tool, column) for row in rows
                )
                if state == "ok"
            ]
            if not values:
                continue
            if legend["direction"] == "lower_is_better":
                worst = max(values)
                margin = (bar / worst) if worst else float("inf")
            else:
                worst = min(values)
                margin = (worst / bar) if bar else float("inf")
            out[(tool, column)] = (margin, bar, worst, len(values))
    return out


class TestABarAndItsValuesShareAScale:
    """A legend bar and the values it judges must be the same quantity.

    THE DEFECT THIS REPLACES, IN FULL. bindcraft stored a 0-1 surface
    hydrophobicity fraction under the key "SAP" and shared/score_legends.py
    judged it at 10 and 5, bars meant for a Spatial Aggregation Propensity --
    a quantity BindCraft never computes. 0.29 against a bar of 5 is "better
    than excellent" by construction, so the column read favourable for every
    design that ever ran. The GATE_COLUMNS block in shared/score_legends.py
    had already named the shape -- "a leg that can silently pass everything
    is worse than no leg" -- five days earlier, in 16735f5 (#216). Days, not
    years: the gap this guard closes is between naming a defect and enforcing
    against it, and that gap is short and still real.

    WHY A MARGIN AND NOT A UNIT CHECK. The obvious guard is to declare each
    column's units and compare. That is a second copy of the same guess: the
    legend author who picked the wrong bar would have declared the wrong
    unit beside it, and the test would agree with them. The observed values
    are not a guess -- they came off a billed GPU -- so the check runs
    against those. Deriving the unit from the glossary LABEL was rejected
    for the same reason: a label is rendering, not a declaration.

    WHAT IT DOES NOT CATCH. The three known instances of the shape in this
    repo, against this guard. bindcraft's bar of 5 and boltzgen's of 0.8 are
    the bars as they stood when each was a defect; pxdesign's 3.0 is live:

      bindcraft SAP    bar 5     worst 0.30    16.67x   caught
      pxdesign pAE     bar 3.0   worst 28.36    0.11x   NOT caught
      boltzgen ipTM    bar 0.8   worst 0.538    0.67x   NOT caught

    pxdesign's is the dual-scale column and its worked example stores the
    angstrom form, so nothing here can see the other scale. boltzgen's sat
    on the far side: this guard fires only when a bar cannot be FAILED, and
    that one could not be MET.

    Beyond those: a bar wrong by less than the threshold, and a column whose
    worked example holds even one poor design, since one value inside the
    bar makes the column look discriminating. Barred legends the sweep never
    reaches at all are enumerated in the positive control below, beside the
    assertion that checks them. Mutation shows what that costs: af2's
    payload stores ``mean_plddt``, no alias reaches it, and moving af2's
    plddt bar from 80/90 to 0.8/0.9 -- the same 0-1-against-0-100 mistake
    this repo has a memory file about -- leaves this guard green.

    So it is a floor and a narrow one.
    """

    def test_no_legend_bar_is_unfailable_on_its_own_worked_example(
        self, tools_app,
    ):
        _app, slugs = tools_app
        payloads = _example_payloads(slugs)
        margins = _example_margins(payloads)
        checked = sorted(margins)
        offenders = [
            f"{tool}.{column}: every one of {n} designs beats its bar of "
            f"{bar:g} by {margin:.1f}x (worst reading {worst:g})"
            for (tool, column), (margin, bar, worst, n) in margins.items()
            if margin >= _MAX_MARGIN_OVER_BAR
        ]

        assert not offenders, (
            "a legend bar no shipped design can fail is judging a different "
            "quantity than the one stored, or sits where the data never "
            "goes. Check what the container actually writes into this key "
            "before touching the bar: " + "; ".join(offenders)
        )
        # Positive control. The loop above is vacuous if nothing resolves --
        # a renamed column key or a payload shape change would empty it
        # silently and leave every assertion above passing on zero rows.
        #
        # AN EXACT LITERAL OF (tool, column) PAIRS, and both halves of that
        # are load-bearing. A set derived from _example_rows -- the call the
        # sweep itself makes -- equals what the sweep found by construction,
        # so it passes under any mutation rather than merely the one below:
        # every pair that leaves the sweep leaves the expectation with it,
        # and the control then vouches only for what it still sees. Drop
        # "candidates" from _CANDIDATE_LIST_KEYS to watch that happen.
        # And a control over TOOLS cannot tell "checked" from "skipped":
        # drop bindcraft's shape_complementarity from the payload and a
        # per-tool control still passes, because bindcraft's other three
        # columns cover for it, while this one names the pair that went
        # dark. Both were found by mutation, not by reading.
        #
        # DO NOT cite af2's plddt bar here as the motivating mutation. It is
        # a genuine hole -- see the class docstring -- but it survives BOTH
        # controls, so it is not evidence for this one. A draft cited it and
        # was falsified by running it under both.
        #
        # Adding a legend or a worked example SHOULD fail here: that is the
        # notification that the guard's reach changed, which is the one
        # thing a floor must not do quietly.
        #
        # The barred legends the sweep never reaches, and why:
        #
        #   colabfold iptm / plddt / ptm    payload carries no per-design rows
        #   esmfold plddt                   payload carries no per-design rows
        #   af2 plddt                       stored as mean_plddt, no alias
        #   af2 iptm                        key present, every value null
        #   rfdiffusion RMSD                no RMSD key in scores
        #   iggm epitope_contacts           stored at the RECORD ROOT as
        #                                   n_epitope_contacts; shared/
        #                                   result_columns lifts it via
        #                                   _ROOT_METRIC_ALIASES, which
        #                                   _resolve_state does not apply
        #
        # rfantibody and iggm were in this list as "no worked example at all"
        # until #235 shipped one for each. That is what the exact-set control
        # is for: it FIRED on the rebase naming the three rfantibody pairs as
        # newly reached, rather than absorbing them silently. iggm stayed dark
        # for a different reason, which is why its line moved rather than
        # disappearing.
        expect = {
            ("rfantibody", "ipAE"), ("rfantibody", "pAE"),
            ("rfantibody", "pLDDT"),
            ("bindcraft", "ipTM"), ("bindcraft", "pLDDT"),
            ("bindcraft", "RMSD"), ("bindcraft", "shape_complementarity"),
            ("boltz2", "ipTM"), ("boltz2", "pTM"), ("boltz2", "pLDDT"),
            ("boltz2", "n_hotspot_contacts"),
            ("boltzgen", "pLDDT"), ("boltzgen", "refolding_rmsd"),
            ("esmfold2-design", "ipTM"),
            # NEWLY REACHED, and the exact-set control is what said so rather
            # than absorbing it. pI became a legend with a bar when
            # MODE_GATE_COLUMNS gave this tool a minibinder gate; its worked
            # example carries an isoelectric point, so the sweep resolves it.
            # ``iPTM_proxy`` is deliberately NOT here: it carries no legend
            # at all (its scFv gate leg was removed in review), so there is no
            # bar for the sweep to reach. The worked example also stores null
            # for it under both of its spellings.
            ("esmfold2-design", "pI"),
            ("mpnn", "recovery"), ("mpnn", "score"),
            ("pxdesign", "ipTM"), ("pxdesign", "pLDDT"), ("pxdesign", "pAE"),
            ("rfdiffusion", "ipTM"), ("rfdiffusion", "pLDDT"),
            ("rfdiffusion", "i_pAE"),
        }
        assert set(checked) == expect, (
            "the set of (tool, column) pairs this guard actually resolves "
            "has changed. Gone dark (was checked, now skipped): "
            f"{sorted(expect - set(checked))}. Newly reached: "
            f"{sorted(set(checked) - expect)}. A pair going dark means the "
            "guard silently stopped covering it; update this literal only "
            "once you know which it is."
        )

    def test_the_margin_check_fires_on_the_defect_it_replaces(self):
        """The bug as it shipped, reconstructed: the real captured
        readings against the bar that used to judge them."""
        rows = json.loads(
            (REPO / "tools" / "bindcraft" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )["candidates"]
        assert all("SAP" in (r.get("scores") or {}) for r in rows), (
            "the example payload no longer stores this column under "
            "the container key 'SAP'. If the container was renamed "
            "and the example re-captured, update these reads and the "
            "_COLUMN_ALIASES comment together."
        )
        stored = [r["scores"]["SAP"] for r in rows]
        assert stored == [0.29, 0.30]
        assert min(5 / v for v in stored) >= _MAX_MARGIN_OVER_BAR, (
            "the SAP bar of 5 no longer looks unfailable against the "
            "values it judged, so this guard would not have caught the "
            "defect it was written for"
        )

    def test_the_threshold_sits_between_the_two_populations(self, tools_app):
        """_MAX_MARGIN_OVER_BAR needs a FLOOR, not just a ceiling.

        The test above only asserts the defect's 16.67x still exceeds the
        threshold, so the constant could be relaxed anywhere up to 16.6 with
        every test green. Mutation confirmed it: 16.0 passed the whole file,
        a 3.2x silent weakening of the only thing this guard measures.

        The floor is the largest margin a CORRECT legend reaches on real
        captured data, recomputed here rather than quoted, so a re-captured
        example moves the evidence and this fails instead of going stale.
        """
        _app, slugs = tools_app
        payloads = _example_payloads(slugs)
        # FINITE ONLY. The shared helper returns inf when a column's worst
        # reading is 0.0, which is right for the sweep -- a bar nothing can
        # fail -- and wrong here, where ``legitimate`` means "the largest
        # margin a CORRECT legend reaches". A parser default of 0.0 in any
        # payload would otherwise make this test report "a correct legend
        # now reaches infx" and advise raising the threshold, which cannot
        # help. The sweep still fails on that payload, clearly.
        margins = {
            k: v[0] for k, v in _example_margins(payloads).items()
            if math.isfinite(v[0])
        }

        legitimate = max(margins.values())
        assert legitimate < _MAX_MARGIN_OVER_BAR, (
            f"a correct legend now reaches {legitimate:.2f}x, at or past the "
            f"threshold of {_MAX_MARGIN_OVER_BAR}. The guard would fail on "
            "it. Raising the threshold is only right if that column really "
            f"cannot discriminate: {max(margins, key=margins.get)}"
        )

        # THE DEFECT'S WORST READING IS READ OFF THE PAYLOAD. A draft wrote
        # ``5 / 0.30`` here; re-capturing the example with SAP [0.29, 0.62]
        # then left this test certifying a threshold its own criterion
        # rejects, because the stale 0.30 kept the midpoint at 6.58 when the
        # real one was 4.58. The bar of 5 stays a literal on purpose: it is
        # a historical fact about a legend this change deleted, not
        # something the payload can tell us.
        #
        # RESOLVED THROUGH THE ALIAS, not by indexing "SAP" directly, so the
        # planned container rename does not turn this into a bare KeyError.
        rows = json.loads(
            (REPO / "tools" / "bindcraft" / "example" / "result.json")
            .read_text(encoding="utf-8"),
        )["candidates"]
        worst = max(
            _resolve_state(r, "bindcraft", "surface_hydrophobicity")[0]
            for r in rows
        )
        defect = 5 / worst

        # NOT merely "somewhere between the two". That was the first fix here
        # and it did not work: 16.0 sits between 2.60 and 16.67, so it passed
        # while making the guard catch its own motivating defect by 4% and
        # miss a 10x one entirely. Sensitivity was the thing being lost, and
        # a band that wide does not measure it.
        #
        # The threshold must sit at or below the GEOMETRIC MIDPOINT of the
        # gap. That is not the most sensitive placement available -- anything
        # just above the largest correct margin cannot false-positive on
        # today's data, and a draft claiming otherwise had it backwards, the
        # midpoint being this band's CEILING. It is the placement that keeps
        # equal ratio headroom on both sides, so a correct legend drifting
        # upward has room before it trips. Above it the threshold is nearer
        # the defect than the data, which is a deliberate loss of reach.
        midpoint = (legitimate * defect) ** 0.5
        assert _MAX_MARGIN_OVER_BAR <= midpoint, (
            f"the threshold {_MAX_MARGIN_OVER_BAR} sits above the midpoint "
            f"{midpoint:.2f}x between the worst correct legend "
            f"({legitimate:.2f}x) and the defect ({defect:.2f}x). It still "
            "catches that one defect, but it has been relaxed toward it and "
            "will miss milder cases of the same shape."
        )

    def test_the_alias_that_carries_every_stored_bindcraft_row(self):
        """The rename's load-bearing half, which nothing else pins.

        The display column is ``surface_hydrophobicity``; every bindcraft job
        already in the table stores it as ``SAP``. Deleting "SAP" from the
        _COLUMN_ALIASES tuple blanks that cell on every past run -- exactly
        the damage the comment above the alias says it exists to prevent --
        and it survived the whole suite, because the column declares no bar
        so the margin sweep skips it and the column-name pins never read a
        value. This is the one assertion that fails.
        """
        stored_the_old_way = {"scores": {"SAP": 0.29}}
        assert _resolve_state(
            stored_the_old_way, "bindcraft", "surface_hydrophobicity",
        ) == (0.29, "ok"), (
            "a stored bindcraft row no longer resolves under the display "
            "column, so every historical job renders an em-dash there"
        )
        # BOTH SPELLINGS, because the alias is a tuple and the first draft
        # pinned only the legacy half of it. Reducing the tuple to ("SAP",)
        # survived the whole suite: harmless today, since nothing writes the
        # new name yet, but it is exactly the half that has to work when the
        # container is renamed. Synthetic values on purpose -- a re-captured
        # example must not be able to move this test.
        stored_the_new_way = {"scores": {"surface_hydrophobicity": 0.31}}
        assert _resolve_state(
            stored_the_new_way, "bindcraft", "surface_hydrophobicity",
        ) == (0.31, "ok"), (
            "a row written under the canonical name does not resolve, so a "
            "container renamed to match this column would render nothing"
        )


# ---------------------------------------------------------------------------
# Narration numerals against the rendered table
# ---------------------------------------------------------------------------

# Signed, because proteina's leading column (total_reward) is negative
# throughout. An unsigned pattern could never match any of its 153 printable
# entries, so the prose could misquote that column freely.
_SCORE_NUMERAL = re.compile(r"(?<![\w.])-?\d+\.\d+(?![\w])")

# The two fields that describe the rows. ``what_we_did_next`` is about a
# later run and ``why_this_target`` about the input, so neither is a claim
# about the table underneath them.
_TABLE_PROSE_FIELDS = ("what_came_back", "how_to_read_it")

# A numeral that IS a row value and legitimately is not being quoted as one.
# Keyed (slug, field, numeral) so an entry cannot spread past the sentence it
# was written for, and swept for dead entries below: an exception that stops
# applying has to fail, not linger and quietly cover something else.
# Empty since 2026-11-27: bindcraft's reading was cut to three sentences and
# the FreeBindCraft reference median (0.26) went with it, so the one entry
# here stopped applying. The sweep below fails on a dead entry, which is how
# this was noticed; the dict stays for the next legitimate exception.
_NOT_QUOTING_A_ROW: dict[tuple[str, str, str], str] = {}


def _row_floats(obj, in_row=False):
    """Every float that reaches a candidate row, and nothing else.

    Row keys are ``_CANDIDATE_LIST_KEYS``, the same three the margin sweep
    uses. A float elsewhere in a payload -- a per-residue array, a run-level
    total -- is not a cell, so quoting it is not the claim being pinned.

    NOTE this sweeps every field of a row, including ones the tool does
    not render, and the reason first given for that was simply false. It
    said opendde declares no columns and would lose all its coverage.
    opendde's partial declares four, and restricting the sweep to them
    leaves its count at 21 either way -- measured, not assumed.

    The real reason to sweep everything is that "rendered" has no single
    source: opendde has no shared/result_columns.py entry, so its column
    list exists only inside the template. The real cost is that an
    unrendered field can collide with a legitimate non-row numeral, which
    is the entire reason _NOT_QUOTING_A_ROW exists. Narrowing the sweep to
    the rendered columns would retire that allowlist. It is a fair trade
    and it is deliberately not taken here.
    """
    if isinstance(obj, dict):
        for key, val in obj.items():
            yield from _row_floats(val, in_row or key in _CANDIDATE_LIST_KEYS)
    elif isinstance(obj, list):
        for val in obj:
            yield from _row_floats(val, in_row)
    elif isinstance(obj, float) and in_row:
        yield obj


def _quotable_row_values(payload) -> set[str]:
    """Numeral strings that would read as "the value in the row above".

    Two to four decimals always. One decimal ONLY at 10 and above, on the
    scaled path as well as the raw one: one decimal on a sub-unit score
    would sweep in every threshold in the prose, and "aim above 0.7" is not
    a claim about a cell. That single restriction is what keeps this off
    the thirty-odd thresholds, published comparators and cross-row
    statistics the narrations legitimately carry.

    Sub-unit values are ALSO offered on the 0-100 scale through the shared
    ``plddt_on_100``, because several tools store a 0-1 score and render it
    x100 -- proteina and boltz2 for pLDDT, bindcraft too, and the branch
    applies to every sub-unit row float on every tool, not to a named list.
    Without it the most-quoted column on those pages is unguarded: six
    figures that ARE printed cells sat out of scope.

    The >= 10 gate on the scaled path is INERT TODAY and kept anyway.
    Measured both ways: with the gate and without it, the sweep checks the
    same 89 numerals and flags the same one. It removes nothing, because no
    tool's prose happens to carry a numeral in the band it excludes. An
    earlier version of this paragraph said an "9.0 A" cutoff in proteina's
    prose "was pulled into scope and flagged" -- proteina's prose contains
    no 8.x or 9.x numeral at all. That sentence was reasoned, not measured,
    which is the exact move this test exists to catch in narration.

    What the gate does buy is a real hazard that no payload has yet.
    proteina's af2_iptm spans 0.0861 to 0.8906, and its fourteen lowest
    rows sit in 0.0861-0.0977, scaling to 8.6-9.8 -- so a prose threshold
    anywhere in that band would enter scope on that tool and be flagged as
    an unprinted row value -- specifically at one of the nine one-decimal
    values those rows actually produce (8.6, 8.7, 9.0, and 9.3 through
    9.8), not anywhere in the band: no row yields 8.8, 8.9, 9.1 or 9.2.
    (Two earlier versions of this sentence were wrong in turn. One gave
    0.086-0.098 as the whole column's range, which is the low fourteen
    rows only -- the page itself quotes a best design at ipTM 0.89. The
    next said "anywhere in that band".)

    ``plddt_on_100`` is also not idempotent at or below 0.01: 0.005
    scales to 0.5 and 0.01 to 1.0, both back inside the 0-1 window, which
    is why BOTH scaled forms are gated
    and not just the one-decimal one. Gating only the one-decimal form left
    the two-decimal form free to put "0.50", "0.65", "0.70", "0.75" and
    "0.80" into scope off a sub-0.01 row float -- and pxdesign's prose does
    contain 0.50, which is not a printed cell. No shipped payload holds a
    row float below 0.01 today; the gate is what keeps that from being one
    payload away.
    """
    out: set[str] = set()
    for val in _row_floats(payload):
        out.update(f"{val:.{places}f}" for places in (2, 3, 4))
        if abs(val) >= 10:
            out.add(f"{val:.1f}")
        if 0 < val <= 1:
            scaled = plddt_on_100(val)
            if scaled >= 10:
                out.update(f"{scaled:.{places}f}" for places in (1, 2))
    return out


class _DataCellText(HTMLParser):
    """Character data inside a table's <td>/<th>, or a refusal to guess.

    READ THE LIMIT BEFORE TRUSTING THIS. Four review rounds were spent
    making this browser-accurate and it is still not, so the limit is
    stated first and the history second.

    WHAT IT IS EXACT ON: the fourteen partials this repo ships. All
    fourteen parse balanced, and every one returns a set identical to
    Chrome's own querySelectorAll("td,th") text -- verified independently
    by three reviewers. ``test_every_partial_parses_balanced`` pins that,
    and it is the only property here that a template change can actually
    break.

    WHAT IT IS NOT EXACT ON: malformed table markup in general, INCLUDING
    malformed table markup -- but NARROWER than the version of this
    paragraph that preceded it, and in BOTH directions. That version said
    omitting </td> alone was enough. It is not: strip every </td> from all
    fourteen partials and the output stays byte-identical to Chrome,
    because after an omitted </td> the next token is either another cell
    (both readings stay inside one) or a </tr> that restores the depth. A
    divergence needs a SECOND malformation. Two four-tag witnesses, each
    confirmed against a real browser:

    * fail-OPEN, and it needs an untracked <tbody>:
      "<table> 2.01 <td> 3.01 <tbody> 4.01 </table>" -- Chrome
      foster-parents 4.01 OUT of the table; this collects it as a cell.
    * fail-CLOSED, and it needs a mismatched end tag:
      "<table> 2.01 <td> 3.01 </th> 4.01 </table>" -- Chrome ignores the
      </th> inside a <td> and keeps the cell open through 4.01; this
      treats the two as interchangeable, closes early, and MISSES a value
      the table really prints.

    The earlier "all of them fail-OPEN" was wrong on the second class, and
    its document counts are omitted here rather than restated: they were
    entirely dependent on which tags the generator enumerated, and an
    independent sweep did not reproduce them.

    <template> and <noscript> hide a whole table from a browser and not
    from this. A self-closed <script/>, and a </ script> with a space,
    both leave the skip open in the browser's model and closed here.

    NONE OF THAT IS FIXED, ON PURPOSE. Rounds four through seven each
    patched the previously-found shapes and each patch was defeated by the
    next round. Every defect found in all four rounds was on markup this
    repo does not contain: stripping every optional end tag from all
    fourteen partials admits exactly zero numerals. A hand-rolled reader
    will keep losing to a browser, and the way to stop losing is to stop
    playing -- pin what ships, state what is not covered, and let a real
    parser be someone's deliberate decision rather than this test's
    accident.

    WHAT THE REFUSAL STILL BUYS: if the document ends with a cell, a row or
    a table open, ``_printed_numbers`` raises rather than returning a set
    it cannot stand behind. That catches the shapes where the leak runs to
    the end of the page -- the ones that would hand a footnote threshold to
    the guard as a row value -- and it converts them from silent to loud.
    It does not catch the within-row case above.

    <th> counts. Header cells hold column labels today -- no partial
    renders a decimal in one -- but a score promoted to <th scope="row">,
    the correct markup for a row header, is still a value the table prints,
    and excluding it turned that ordinary accessibility fix into a red
    suite telling the author to invent a source for it.
    """

    _CELLS = {"td", "th"}
    _SKIP = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._tables = 0
        self._depth = 0
        self._skip = 0
        self._marks: list[int] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "table":
            self._tables += 1
            self._marks.append(self._depth)
        elif tag == "tr":
            self._marks.append(self._depth)
        elif tag in self._CELLS and self._tables > 0:
            # "> 0" is defence in depth, not a live fix: the decrement
            # below is guarded, so _tables cannot currently go negative
            # (measured over 9,348 generated documents: never). An earlier
            # comment here claimed the negative case was reachable and it
            # is not.
            self._depth += 1

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag == "table":
            if self._tables:
                self._tables -= 1
            if self._marks:
                self._depth = self._marks.pop()
        elif tag == "tr":
            if self._marks:
                self._depth = self._marks.pop()
        elif tag in self._CELLS and self._depth:
            self._depth -= 1

    def handle_data(self, data):
        if self._depth and not self._skip:
            self.chunks.append(data)

    @property
    def left_open(self) -> int:
        """Nonzero if the parse ended inside a cell, row or table."""
        return self._depth or self._tables or len(self._marks)


def _printed_numbers(markup: str) -> set[float]:
    """Every number the partial prints IN A DATA CELL, as floats.

    Data cells only. Reading the whole partial let the page's own
    explanatory copy stand in for a cell -- a threshold in body text or a
    glossary line could satisfy a claim about a row.

    BE PRECISE ABOUT WHAT THAT FIXED, because the first version of this
    docstring was not. On the shipped tree the narrowing changes no
    verdict: the collision needs a numeral that is BOTH a rounding of a
    candidate-row float AND shown only outside a cell, and no payload here
    has one. Three tools print a number outside a cell -- colabfold 0.62
    and 61.05, esmfold 0.119 and 39.0, esmfold2-design 0.75 -- and not one
    is quotable, so each is discarded before this function is reached. The
    narrowing removes a class of future collision, not a live defect.

    Floats, not strings, on purpose. A substring test cannot tell "0.88
    quoted against a cell reading 0.880" -- the same number, trailing zero
    -- from "0.47 quoted against a cell reading 0.471", a different number
    that happens to share a prefix. Comparing numerically accepts the first
    and rejects the second. A string test accepted both, which left half of
    the precision defect uncaught.
    """
    parser = _DataCellText()
    parser.feed(markup)
    parser.close()
    assert not parser.left_open, (
        "this markup ends with a table cell, row or table still open, so "
        "_DataCellText will not read it and will not guess. Guessing is "
        "how this comparison failed open twice: it collects the rest of "
        "the document as cell text, and a threshold in a footnote then "
        "satisfies a claim about a row. Close the </td> and </tr> in the "
        "template -- those two are what this counts; </tbody> is not "
        "tracked and adding one will not clear this."
    )
    return {
        float(tok) for tok in _SCORE_NUMERAL.findall(" ".join(parser.chunks))
    }


def _quoted_row_values(flask_app, slugs):
    """``(checked, flagged)`` over every shipped example.

    ``checked`` lists the numerals in scope; ``flagged`` are the ones the
    table does not print.
    """
    checked: list[tuple[str, str, str]] = []
    flagged: set[tuple[str, str, str]] = set()
    for slug, payload in _example_payloads(slugs).items():
        printed = _printed_numbers(_render_partial(
            flask_app, slug, job_id="example", example=True, result=payload,
        ))
        quotable = _quotable_row_values(payload)
        example = meta_for(slug).EXAMPLE
        for field in _TABLE_PROSE_FIELDS:
            prose = re.sub(r"<[^>]+>", " ", example.get(field) or "")
            for numeral in dict.fromkeys(_SCORE_NUMERAL.findall(prose)):
                if numeral not in quotable:
                    continue
                checked.append((slug, field, numeral))
                if float(numeral) not in printed:
                    flagged.add((slug, field, numeral))
    return checked, flagged


class TestNarrationQuotesTheTable:
    """A row value quoted in the prose must be a number a data cell prints.

    READ THE SCOPE BEFORE TRUSTING THIS. Two adversarial passes established
    what it does and does not do by mutation, and the gap is wide enough
    that a reviewer who reads only the class name will over-trust it. The
    second pass found five sentences of this docstring wrong; they are
    corrected below rather than quietly dropped, because the wrong version
    is the reason nobody looked again.

    WHAT IT ENFORCES. A decimal numeral in ``what_came_back`` or
    ``how_to_read_it`` that is a rounding of a float held by a candidate
    row must equal a number printed in a ``<td>`` of the rendered results
    partial. That is the precision-drift defect: prose quoting 0.086 above
    a cell reading 0.09, or 0.76 above cells reading 0.758 and 0.756. Both
    of those shipped, both were caught by hand, and this is what stops the
    third.

    WHAT IT DOES NOT ENFORCE -- each demonstrated by mutation, not assumed:

    * A FABRICATED figure passes. A numeral that is not a rounding of any
      row value is skipped before any check, so replacing opendde's top
      pair with an invented 0.911 / 0.872 leaves the suite green. Four
      tools -- opendde, rfantibody, rfdiffusion, iggm -- have no other
      numeric pin anywhere in this file, so for them nothing guards
      against a figure that was never measured. That is not theoretical:
      pxdesign's shipped narration quotes five Angstrom figures whose only
      source in the entire repository is the sentence containing them.
    * A MIS-ROUNDED figure passes too, in EITHER direction. An earlier
      version of this bullet said round-down was caught and only round-up
      slipped through; that was wrong. Against a cell reading 0.689 both
      0.68 and 0.688 pass, because neither is a correct rounding of the
      row float at two, three or four places and anything that is not a
      correct rounding is skipped before the check. The real rule is not
      up-versus-down: a CORRECT rounding quoted at a precision the cell
      does not use is caught; an INCORRECT rounding is invisible, exactly
      like a fabrication.
    * The ROW and the COLUMN are not checked. The comparison is against
      every data cell on the page, so pTM values sold as ipTM pass, and so
      does handing the losing pair the winning pair's figures. Measured
      cost: 689 of 1759 quotable numerals, 39.2%, are printed somewhere in
      the table and so cannot fail whatever they are attached to. It runs
      92.2% for rfantibody and 87.2% for pxdesign, whose pins therefore
      count toward the vacuity floor while being nearly unable to fire.
      (That denominator was 1773 one commit ago, before both scaled forms
      were gated. Re-measure, do not copy.)
    * Integers are out of scope entirely: "223 residues", "thirteen rows",
      "ranks 51 to 64" are unguarded.
    * Three of the fourteen tools contribute nothing, for two different
      reasons. colabfold and esmfold are single-structure and render no
      candidate table. iggm DOES render one -- an earlier version of this
      list said it did not -- but every value in its rows is an int, so
      ``_row_floats`` yields nothing for it.
    * Both floors in the vacuity test count numerals in scope, not pins
      that can fail, so padding prose with values copied out of the same
      tool's own table satisfies them for free.

    The rule is narrow on purpose. A blanket "every prose numeral must
    appear in the table" flags 38 figures across the fourteen tools, and
    nearly all are legitimate: thresholds, published comparators, and
    statistics taken across rows.

    That count has moved three times and the movement is the lesson: 32
    under a substring test over the whole partial, 33 once the comparison
    became numeric, 38 once it was narrowed to data cells. Each was right
    when written and stale one commit later, and each sat here being read
    as current. Re-measure it before you cite it.
    """

    def test_every_quoted_row_value_is_printed(self, tools_app):
        flask_app, slugs = tools_app
        _checked, flagged = _quoted_row_values(flask_app, slugs)

        unlisted = sorted(flagged - set(_NOT_QUOTING_A_ROW))
        assert not unlisted, (
            "narration quotes a row value the table never prints, so the "
            "reader cannot find it: "
            + "; ".join(f"{s}.{f} says {n}" for s, f, n in unlisted)
            + " -- quote the figure at the precision the cell prints, or "
            "add it to _NOT_QUOTING_A_ROW with the source it really came "
            "from"
        )
        dead = sorted(set(_NOT_QUOTING_A_ROW) - flagged)
        assert not dead, (
            "these _NOT_QUOTING_A_ROW entries no longer apply and are now "
            f"covering nothing: {dead}"
        )

    def test_only_data_cells_count_as_printed(self):
        """Undoing the data-cell narrowing has to fail somewhere. Here.

        Nothing else in this file can see that revert. The collision the
        narrowing prevents needs a numeral that is BOTH a rounding of a
        candidate-row float AND shown only outside a cell, and no shipped
        payload has one -- so every other test here stays green whichever
        way _printed_numbers reads. This is the one that does not.

        Each bullet below names the mutation that a value is known to
        catch, established by running that mutation. Two earlier versions
        of this list were wrong -- one claimed three pins that pinned
        nothing, one wrote a case as "0.7300px" where the CSS unit made
        the numeral pattern miss it so the assertion could never fire --
        so what is NOT pinned is listed too:

        * 0.55 catches dropping <th> from the cell set. A score promoted
          to <th scope="row">, correct markup for a row header, is still a
          value the table prints.
        * 0.77 catches deleting either depth mark: without them a nested
          table's </table> closes the OUTER cell and swallows its tail.
        * 1.66 catches dropping the open-<table> requirement. A bare <td>
          in body context is a parse error browsers discard, so collecting
          it invents a cell.
        * 0.99 and 0.73 catch dropping the <script> and <style> skips, and
          1.11 and 1.55 catch a skip that opens and never closes.
        * 1.77 catches convert_charrefs=False -- it is written
          "1&#46;7700", which the page renders as a number and a byte
          comparison would miss.
        * 0.88 catches dropping the depth term from handle_data.

        NOT PINNED BY ANY VALUE HERE, measured rather than assumed: 0.9111
        moves under no mutation of any current rule at all -- it is a
        regression pin against the regex this replaced, not against the
        parser. 0.44 and 1.22 are never the SOLE catcher of a mutation,
        though both do move if <td> is dropped from the cell set. And the
        mark-restore and negative-counter guards are
        caught by the REFUSAL raising, not by a value comparison, so an
        earlier claim that 1.66 and 0.88 pinned them was wrong: under those
        mutations the assertion never reaches the set.
        """
        markup = (
            "<table><tbody><tr>"
            '<td title="drop anything > 0.9111">0.4400</td>'
            '<th scope="row">0.5500</th>'
            "<td><table><tr><td>0.6600</td></tr></table>0.7700</td>"
            "<td>1.2200</td >"
            "<td><script>var x = 0.9900;</script>1.1100</td>"
            "<td><style>i{opacity:0.7300}</style>1.5500</td>"
            "<td>1&#46;7700</td>"
            "</tr></tbody></table>"
            "</table></tr></td>"
            "<td>1.6600</td>"
            "<p>a 0.8800 threshold in body copy</p>"
        )
        assert _printed_numbers(markup) == {
            0.44, 0.55, 0.66, 0.77, 1.11, 1.22, 1.55, 1.77,
        }

    def test_every_partial_parses_balanced(self, tools_app):
        """The one property here that a template edit can actually break.

        _DataCellText is exact on these fourteen pages and inexact on
        malformed table markup in general -- read its docstring, the gap is
        wide and deliberate. So the thing worth pinning is not
        browser-equivalence in the abstract; it is that the pages this repo
        ships stay inside the subset it reads correctly.

        If a template starts omitting </tr>, or a minifier is added to the
        build, this says so in one clear failure -- before _printed_numbers
        begins refusing every render and the whole narration sweep errors
        out with a message about markup rather than about narration.

        It does NOT fire on an omitted </td> alone. Measured, including
        deleting all twelve of them from components/candidate_table.html:
        the </tr> that follows restores the depth, the document stays
        balanced, and the output stays correct. That is the parser being
        right on that input, not a hole here.

        Detection is redundant, but not with the neighbours you would
        guess. Under a </tr> deletion this fires alongside
        test_every_quoted_row_value_is_printed and
        test_the_sweep_is_not_vacuous. It does NOT fire alongside
        test_only_data_cells_count_as_printed, which sits directly above
        and renders a hardcoded markup literal -- that one is structurally
        incapable of reacting to any template change. What this adds is the
        MESSAGE: it names the SLUG. The other two fail on the parser's
        markup refusal, which already points at the template and says to
        close the </td> and </tr> -- they simply do not say which template.
        An earlier version of this sentence said they "report a narration
        mismatch and leave you hunting", which this docstring itself
        contradicts two paragraphs above.
        """
        flask_app, slugs = tools_app
        for slug, payload in _example_payloads(slugs).items():
            markup = _render_partial(
                flask_app, slug, job_id="example", example=True,
                result=payload,
            )
            parser = _DataCellText()
            parser.feed(markup)
            parser.close()
            assert not parser.left_open, (
                f"{slug}'s results partial ends with a cell, row or table "
                f"still open ({parser.left_open}), so _printed_numbers "
                "refuses it and this tool's narration is no longer checked "
                "against anything. Close the </td> and </tr> in that "
                "template."
            )

    @pytest.mark.parametrize(
        "markup",
        [
            "<table><tr><td>1.11<tr><td>2.22</table><p>3.33</p>",
            "<table><tbody><tr><td>1.11</tbody><p>2.22</p></table>",
            "<table><tr><td>1.11<tr><td>2.22<tr><td>3.33</table><p>4.44</p>",
            # left_open has three terms. Of the three above, only _marks
            # is common to all of them (two also set _depth). These two
            # isolate the other terms: the first ends with ONLY _depth
            # set, the second with ONLY _tables. Each of the three terms
            # is now the sole reason exactly one case refuses, so none can
            # be deleted in silence.
            "<table></tr><td>1.11</table><p>2.22</p>",
            "<table></tr>1.11",
        ],
        ids=[
            "two-rows", "tbody-closes-a-cell", "three-rows",
            "depth-term-only", "tables-term-only",
        ],
    )
    def test_markup_it_cannot_read_is_refused(self, markup):
        """Markup the parser cannot model must fail loudly, not quietly.

        All three of these omit an end tag HTML makes OPTIONAL, which is
        what a minifier with removeOptionalTags emits and what hand-written
        table markup often looks like. A browser closes them implicitly.
        This parser does not, and for three review rounds it responded by
        staying inside the cell for the rest of the document -- so a
        threshold in a footnote counted as a value a row had printed, and
        the whole point of reading data cells was silently undone.

        Each patch aimed at one of these shapes was itself defeated by the
        next one: bounding the leak to a row missed two unclosed rows, and
        neither touched </tbody>, which every shipped partial already uses.
        Refusing covers the family instead of chasing its members.
        """
        with pytest.raises(AssertionError, match="will not guess"):
            _printed_numbers(markup)

    def test_the_sweep_is_not_vacuous(self, tools_app):
        """The rule above skips any numeral that is not a row value, so a
        regex or key-name slip makes it pass over an empty set in silence.

        Both floors matter. The total alone is not enough: opendde supplies
        21 of the 89, and bindcraft plus rfdiffusion are another 22, so one
        tool losing all of its coverage can hide under a total-only bound.

        KNOWN SLACK, measured rather than guessed. The total floor sits 9
        below the current count, so nine real pins can be deleted in
        silence; the per-tool floor sits at exactly the current 11, so it
        has none at all. mpnn and pxdesign contribute two numerals each,
        which means an ordinary copy edit on either trips this. That is
        intended -- it is a prompt to re-read, not an accusation -- and the
        messages say so, because a guard that reads like a bug report when
        it is not is a guard someone quietly lowers.
        """
        flask_app, slugs = tools_app
        checked, _flagged = _quoted_row_values(flask_app, slugs)
        # Lowered from 80 to 55 on 2026-11-27, when every tool's
        # how_to_read_it was cut to three sentences (Leo: the pages are too
        # wordy). The pins that went with it were the per-rank figures the
        # readings used to walk through: boltz2's three reference folds,
        # bindcraft's FreeBindCraft distribution, boltzgen's 0.51 and 1.77,
        # pxdesign's 0.50 and 3.0, proteina's rank-55 row, and the opendde
        # and esmfold2_design score walks. The count after the cut is
        # whatever the failure message below prints; it is not restated
        # here, because a number in a comment drifts and this one did.
        assert len(checked) >= 55, (
            f"only {len(checked)} narration numerals resolve to a row "
            "value; the sweep above is close to testing nothing. If this is "
            "a deliberate copy edit, lower the floor in the same commit and "
            "say which pins went"
        )
        covered = {slug for slug, _field, _numeral in checked}
        # 10 since af2's example became a single standalone fold: its
        # figures are on the metric table, not in a candidate row.
        assert len(covered) >= 10, (
            f"only {len(covered)} tools contribute a checked numeral "
            f"({sorted(covered)}); a tool that used to quote its own table "
            "has stopped. Fine if you meant it -- lower the floor and name "
            "the tool -- but check it was not an accident first"
        )


class _RankCells(HTMLParser):
    """The text of the ``.cand-rank-n`` span in every candidate row.

    Narrower than :class:`_DataCellText` on purpose: that one collects
    every cell in the document and has no row structure, and the property
    here is per-row and positional.

    Keyed on the span, not on "the text before the first span in cell 0",
    which is the only reading available without a hook and infers the
    number's identity from its position in the markup. That reading goes
    silently empty the moment anything else moves into the cell -- and the
    cell already carries two other spans, the "Top" badge and the sub-job
    tag. ``_rank_column`` turns that silence into a named failure. The
    span is the same hook
    static/js/candidate_table.js::renumberRows writes to after a column
    sort, and tests/test_candidate_table_js_contract.py pins that the JS
    and the macro still agree on its name.
    """

    def __init__(self):
        super().__init__()
        self.cells: list[str] = []
        self.rows = 0
        self._in_row = False
        self._capturing = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            # Token, not substring: templates/job_detail.html:592 writes
            # "live-cand-row", which contains this name. No results partial
            # renders that markup, so this is not reachable today -- matching
            # the way the JS's classList.contains does keeps it that way.
            self._in_row = "cand-row" in (
                (dict(attrs).get("class") or "").split()
            )
            if self._in_row:
                self.rows += 1
        elif tag == "span" and self._in_row:
            if "cand-rank-n" in (dict(attrs).get("class") or "").split():
                self._capturing, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "span" and self._capturing:
            self.cells.append(" ".join("".join(self._buf).split()))
            self._capturing = False
        elif tag == "tr":
            self._in_row = False

    def handle_data(self, data):
        if self._capturing:
            self._buf.append(data)


def _rank_column(html_text: str) -> list[str]:
    """The "#" column, or a loud failure naming the right cause.

    Rows that render without a ``.cand-rank-n`` are the hook having gone, not
    a tool that stopped rendering -- and the difference matters, because the
    callers below treat an empty column as "this partial renders no candidate
    table" and skip it. Drop the span from the macro and every column comes
    back empty, every tool is skipped, and the only thing left to fail is a
    coverage floor whose message sends the reader looking for a deleted
    example. Measured: that is exactly what happened under the pre-fix
    expression, which carried no span.

    PER ROW, not all-or-nothing. The equality also catches a PARTIAL loss,
    which an "empty column" test cannot: drop the span from all rows but the
    first and the column comes back short, and the caller then compares it
    against a range computed from that same short column, so the expectation
    validates itself.
    """
    parser = _RankCells()
    parser.feed(html_text)
    assert len(parser.cells) == parser.rows, (
        f"{parser.rows} candidate rows rendered but {len(parser.cells)} "
        ".cand-rank-n spans found. The macro and this reader disagree about the "
        "hook; static/js/candidate_table.js::renumberRows writes to the same "
        "one, so those rows have stopped following a sort too"
    )
    return parser.cells


class TestTheRankColumnIsAPosition:
    """The "#" column numbers rows 1..n, on every tool's own results table.

    It used to print ``cand.rank`` from the payload, and that field means
    different things per tool. Measured by rendering the shipped examples
    before the fix -- eleven of the fourteen render a candidate row at all
    (colabfold and esmfold take their single-fold branch, mpnn skips the
    macro) -- three numbered from 0 (boltz2, esmfold2-design, opendde) and
    six from 1 (bindcraft, boltzgen, proteina, pxdesign, rfantibody,
    rfdiffusion), so the catalog disagreed with itself about what to call a
    first design. The remaining two are worse than an offset: on af2 and
    iggm, rank is a production index -- af2's over its input records,
    iggm's over its output files -- and the partial re-sorts
    by score before rendering (templates/tools/af2_results.html:70,
    templates/tools/iggm_results.html:40), so af2's ten rows rendered
    0,9,6,1,8,4,7,5,3,2 -- production indices under a "#" heading, on a page
    whose narration hinges on which row is row one (tools/af2/meta.py::EXAMPLE).

    TWO TESTS, because they fail for different reasons. The first reads
    today's captured payloads and is what a reader actually sees. The
    second feeds every partial a payload whose ranks are deliberately
    0-based AND shuffled, which is the one that still fails if someone
    reinstates cand.rank and recaptures examples that happen to be
    1-based. It asserts on thirteen of the fourteen partials -- including
    colabfold and esmfold, whose own examples render no row -- because a
    synthetic payload drives them all; mpnn is the fourteenth and renders no
    ``cand-row`` at all, since it skips the shared macro (see this file's
    header). mpnn numbers its own table positionally at
    templates/tools/mpnn_results.html:84 (``loop.index``), which neither
    test here can see.

    NOT IN SCOPE: the live table a running job streams into
    (templates/job_detail.html:563) still prints the raw payload rank
    under the same "#" heading (:231), so a running job can number its rows
    differently from the finished table that replaces it. Its rows are
    appended in arrival order and keyed by that value, so it has no stable
    position to use.
    """

    # Numbered 0-based and out of order, which is the af2 shape.
    _SCRAMBLED = [0, 3, 1, 4, 2]

    def _payload(self):
        rows = []
        for slot, rank in enumerate(self._SCRAMBLED):
            row = json.loads(json.dumps(_GENERIC_RESULT["candidates"][0]))
            row["rank"] = rank
            row["name"] = f"d{rank}"
            row["pdb_key"] = f"design_{rank}.pdb"
            # ASCENDING on slot, against partials that sort DESCENDING
            # (af2_results.html:70, iggm_results.html:40 both pass
            # reverse=True), so the rendered order is the reverse of the
            # input order and the re-sort is actually exercised. Measured:
            # input 86..90 renders 90..86.
            #
            # BOTH VALUES HAVE TO ASCEND, which is the trap here. Feed a
            # descending series to a descending sort and it is a no-op --
            # the rendered order equals the input order and the partial's
            # sort is never exercised at all. The two keys are read by
            # different partials (mean_plddt by af2, n_epitope_contacts by
            # iggm), so flipping one back leaves the other still sorting
            # and the mistake half-invisible.
            row["mean_plddt"] = 86.0 + slot
            row["n_epitope_contacts"] = 5 + slot
            row["scores"] = dict(row["scores"], mean_pLDDT=86.0 + slot)
            rows.append(row)
        return dict(_GENERIC_RESULT, candidates=rows, designs=rows)

    def test_every_example_numbers_its_rows_from_one(self, tools_app):
        """What the reader sees, on the examples that render a table."""
        flask_app, slugs = tools_app
        checked = {}
        for slug, example in sorted(_examples(slugs).items()):
            if not example:
                continue
            path = REPO / "tools" / slug.replace("-", "_") / "example" / "result.json"
            if not path.exists():
                continue
            rendered = _render_partial(
                flask_app, slug, job_id="example", example=True,
                result=json.loads(path.read_text(encoding="utf-8")),
            )
            column = _rank_column(rendered)
            if not column:
                continue
            checked[slug] = column
            assert column == [str(i) for i in range(1, len(column) + 1)], (
                f"{slug}: its example's # column reads {column[:12]}, not "
                f"1..{len(column)}. The column is the row's position in the "
                "table; if this is printing a payload field again, the tools "
                "do not agree on what that field means"
            )
        # The examples that render no candidate row are af2, colabfold and
        # esmfold (their
        # examples take the standalone single-fold branch) and mpnn (no
        # shared macro).
        assert len(checked) >= 10, (
            f"only {sorted(checked)} rendered a candidate table, so this "
            "test covers less than it claims. A tool losing its example is "
            "fine -- lower the floor and say which -- but check first"
        )
        # The four (af2 was a fifth until its example became a single fold)
        # whose real example was wrong before the fix. A count alone
        # would still pass if one of these dropped out and an untouched tool
        # took its place in the tally.
        for slug in ("boltz2", "esmfold2-design", "opendde", "iggm"):
            assert slug in checked, (
                f"{slug}'s example renders no candidate table any more, so "
                "the tool this test was written for is no longer covered"
            )

    def test_no_partial_echoes_a_payload_rank(self, tools_app):
        """The mechanism, on thirteen of the fourteen, not just today's
        captures.

        Every partial gets ranks 0,3,1,4,2. Any tool whose column comes
        back holding a 0, or reading in that order, is printing the
        payload again. mpnn renders no ``cand-row`` and is skipped; see the
        class docstring.
        """
        flask_app, slugs = tools_app
        payload = self._payload()
        checked = {}
        for slug in slugs:
            column = _rank_column(_render_partial(
                flask_app, slug, job_id="example", example=True,
                result=payload,
            ))
            if not column:
                continue
            checked[slug] = column
            assert column == [str(i) for i in range(1, len(column) + 1)], (
                f"{slug}: fed ranks {self._SCRAMBLED}, its # column came "
                f"back {column}. It is echoing the payload's rank instead "
                "of numbering the rows it actually rendered"
            )
        assert len(checked) >= 13, (
            f"only {sorted(checked)} rendered a candidate row from the "
            "shared payload. This is meant to reach every partial but mpnn, "
            "which skips the shared macro (see this file's header); a "
            "partial that stopped rendering is worth understanding before "
            "the floor is lowered"
        )
        # The five that were wrong before the fix must be among the covered,
        # or the guard has gone blind on exactly the tools it exists for.
        for slug in ("af2", "boltz2", "esmfold2-design", "opendde", "iggm"):
            assert slug in checked, (
                f"{slug} rendered no candidate row from the shared payload, "
                "so this guard no longer covers the tool it was written for"
            )


class TestTheTeaserComesFromTheExample:
    """The form-hero teaser that points down at the worked example.

    It exists because nothing linked to ``#worked-example``: the example
    renders in the right rail thousands of pixels below the form, so an
    anonymous visitor's first view of the page carried no evidence that a
    real run was on it at all. The teaser is therefore read by people who
    will never reach the panel it summarises, which makes a hand-typed
    figure in it the one number on the page that no run backs.

    ``blueprints/tools._example_teaser`` derives every word from
    ``EXAMPLE``. These tests are what stops that quietly becoming prose.
    """

    def test_no_figure_in_the_teaser_is_invented(self, tools_app):
        """Every number in the teaser traces to a field of EXAMPLE.

        The load-bearing one. ``target`` carries residue counts and PDB
        ids, so a digit outside it was typed by a person rather than
        recorded by a run.
        """
        from blueprints.tools import _example_teaser

        _, slugs = tools_app
        number = re.compile(r"\d+(?:\.\d+)?")
        checked = []
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            teaser = _example_teaser(example)
            recorded = Markup(example["target"]).striptags()
            for figure in number.findall(teaser):
                assert figure in recorded, (
                    f"{slug}: the teaser says {figure!r}, which appears in "
                    f"no EXAMPLE field it is built from. Teaser: {teaser!r}"
                )
            checked.append(slug)
        assert len(checked) >= 14, (
            f"only {checked} produced a teaser; this is meant to cover "
            "every tool that ships an EXAMPLE"
        )

    def test_the_teaser_opens_with_the_targets_own_words(self, tools_app):
        """The prose half is a prefix of ``target``, not a paraphrase."""
        from blueprints.tools import _example_teaser

        _, slugs = tools_app
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            target = Markup(example["target"]).striptags()
            # 25 characters is inside the shortest first sentence any
            # EXAMPLE currently carries (boltz2, 38), so this compares
            # real prose on every tool rather than passing on a short one.
            assert _example_teaser(example).startswith(target[:25]), (
                f"{slug}: teaser does not open with its own target.\n"
                f"  target: {target[:60]!r}\n"
                f"  teaser: {_example_teaser(example)[:60]!r}"
            )

    def test_no_recorded_price_or_runtime_reaches_the_teaser(self, tools_app):
        """The tool page shows no price or time before a run."""
        from blueprints.tools import _example_teaser

        _, slugs = tools_app
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            teaser = _example_teaser(example)
            assert "$" not in teaser, f"{slug}: {teaser!r}"
            if example.get("runtime"):
                assert example["runtime"] not in teaser, f"{slug}: {teaser!r}"

    def test_the_teaser_renders_above_the_panel_it_links_to(self, tools_app):
        """Placement is the whole point, so it is asserted and not assumed.

        A teaser rendering BELOW the worked example would be a link the
        reader meets only after arriving unaided, which is the state this
        change exists to end.
        """
        from blueprints.tools import _example_teaser

        flask_app, slugs = tools_app
        client = flask_app.test_client()
        for slug, example in _examples(slugs).items():
            if not example:
                continue
            page = client.get(f"/tools/{slug}").get_data(as_text=True)
            # markupsafe's escaper, not html.escape: the two disagree on the
            # apostrophe (&#39; vs &#x27;) and esmfold2-design's target has
            # one, so html.escape reports a false absence for that tool.
            teaser = str(Markup.escape(_example_teaser(example)))
            assert teaser in page, (
                f"{slug}: the derived teaser is not on the rendered page"
            )
            assert 'id="worked-example"' in page, f"{slug}: no anchor target"
            assert page.index(teaser) < page.index('id="worked-example"'), (
                f"{slug}: the teaser renders below the panel it links to"
            )

    def test_a_tool_without_an_example_renders_no_teaser(self, tools_app):
        """The None branch, driven rather than reasoned about.

        All fourteen tools ship an EXAMPLE today, so this is the only way
        the empty case is exercised at all.
        """
        flask_app, slugs = tools_app
        client = flask_app.test_client()
        slug = "bindcraft"
        assert "Example run" in client.get(f"/tools/{slug}").get_data(
            as_text=True,
        ), "positive control: bindcraft should carry a teaser to remove"

        meta = meta_for(slug)
        original = meta.EXAMPLE
        meta.EXAMPLE = None
        try:
            page = client.get(f"/tools/{slug}").get_data(as_text=True)
        finally:
            meta.EXAMPLE = original
        assert "Example run" not in page, (
            "EXAMPLE is None and the hero still rendered a teaser"
        )
        assert 'id="worked-example"' not in page, (
            "EXAMPLE is None and the panel still rendered — the assertion "
            "above would then be testing the wrong absence"
        )

    def test_a_targetless_example_does_not_500(self, tools_app):
        """An EXAMPLE missing ``target`` degrades, it does not take the page.

        Nothing requires the key: no schema guard here, and the three gates
        in shared/tool_chooser.has_example are EXAMPLE being truthy,
        result.json parsing, and adapter.results_partial — none of them
        looks inside the dict. Before blueprints/tools._example_teaser
        existed the panel read it as ``ex.target|safe`` and jinja's default
        Undefined rendered an empty paragraph, so a hard subscript in the
        teaser would have turned that into a 500 on the form itself.
        """
        flask_app, slugs = tools_app
        client = flask_app.test_client()
        slug = "bindcraft"

        meta = meta_for(slug)
        original = meta.EXAMPLE
        meta.EXAMPLE = {
            key: value for key, value in original.items() if key != "target"
        }
        try:
            response = client.get(f"/tools/{slug}")
        finally:
            meta.EXAMPLE = original
        assert response.status_code == 200, (
            f"EXAMPLE without 'target' returned {response.status_code}"
        )
        page = response.get_data(as_text=True)
        assert "Example run" in page, (
            "the teaser vanished rather than degrading — then this test "
            "would pass without exercising _example_teaser at all"
        )
