"""The contract between static/js/preflight.js, the proteina form, and the
``/tools/<slug>/preflight`` route that sizes what they send.

WHY THIS FILE EXISTS. The size envelope is supposed to size the CONTIG — the
chain/residue range the user types ("A236-300,B236-300"), which is what the
container actually designs against — rather than the whole uploaded structure.
``preflight_for_tool`` took a ``target_segments`` argument for exactly that, the
route passed ``preflight_target_segments(request.form)``, and
``shared/pdb_intake.py`` parsed ``target_input`` off the form with the adapter's
own parser. Every server-side piece was correct and tested.

The browser never sent the field. ``preflight.js`` posted ``target_pdb``,
``target_chain``, ``hotspot_residues`` and (boltz2 only) ``binder_length_max``,
so ``request.form`` carried no ``target_input``, ``preflight_target_segments``
returned None, and the envelope fell back to counting whole chains. Uploading
3S7G (830 aa) and typing ``A236-300,B236-300`` produced ``needs_fix`` at
``residue_count=415`` and ``setSubmitEnabled(!!v.ok)`` disabled the Run button,
for a selection that is 130 residues and comfortably inside the cap (140 at the
time, 500 today). The only way through was to hand-trim the PDB — the exact work
the feature exists to remove. A route comment asserted the opposite in so many
words.

So the server half is NOT what these tests are about. Driving ``target_segments``
straight into ``preflight_for_tool`` passes with or without the fix and pins
nothing. The subject here is the SEAM: that the key the browser appends is the
key the server parses, that the field the browser looks for is the field the
form renders, and that a contig typed after the upload re-runs the panel.

HOW THE JS HALF IS SEARCHED. ``test_live_js_and_jinja_ready_panels_match_row_order``
and ``test_render_verdict_escapes_xss_payloads_under_node`` execute
``static/js/preflight.js`` under Node.js when ``node`` is on ``PATH``
(and skip otherwise). Because .github/workflows installs no node -- though a
hosted runner image may still put one on PATH, so "CI has none" is not
established -- every other JS check in this file reads it as source — under the
discipline tests/test_candidate_table_js_contract.py arrived at over its rounds
20 and 21. Its ``_lex`` is imported rather than copied: a second lexer would
drift, and this file needs it more than that one does, because the fix ships
comments that name ``target_input`` and ``input[name="target_input"]`` in prose.
Against the raw file every assertion below would be satisfied by a comment.

And the tokens are not string-compared where a real artifact is reachable. The
posted key and the queried field NAME are EXTRACTED from the JS and then run
through the production parser and the live route, so a rename on either side of
the boundary fails here instead of shipping a silently dead panel.
"""

from __future__ import annotations

import io
import pathlib
import re
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")

# The house lexer, not a copy of it. See the module docstring.
from tests.test_candidate_table_js_contract import _lex

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_JS_PATH = _ROOT / "static" / "js" / "preflight.js"
_JS_SOURCE = _JS_PATH.read_text(encoding="utf-8")
_JS, _SLASHES = _lex(_JS_SOURCE)


# ---------------------------------------------------------------------------
# What the JS actually does, extracted rather than asserted
# ---------------------------------------------------------------------------

# `const contigInput = form.querySelector('input[name="target_input"]');`
# -> {"contigInput": ("input", "target_input")}. Anchored on `const` +
# `form.querySelector` so a mention in prose cannot answer for a binding (the
# comment stripping already removed prose, and this is the belt to that's
# braces).
#
# THE TAG IS CAPTURED, NOT ASSUMED. An earlier version of this file recorded
# only the name and the rendered-form test then asserted `name="target_input"`
# appeared ANYWHERE in the body. Changing the proteina form's
# `<input name="target_input">` to a `<textarea name="target_input">` therefore
# left the entire suite green while `querySelector('input[name=...]')` returned
# null and the panel died exactly the way F1 died — in the one test written to
# close that hole. A CSS type selector is a claim about the element, so both
# halves of it travel together from here on.
_FIELD_OF = dict(
    (var, (tag, field))
    for var, tag, field in re.findall(
        r"const\s+([A-Za-z][A-Za-z0-9]*)\s*=\s*"
        r"form\.querySelector\(\s*'([a-z]+)\[name=\"([a-z_]+)\"\]'\s*\)",
        _JS,
    )
)

# `fd.append("target_input", contigInput.value || "");`
# -> {"target_input": "contigInput"}. The KEY is what lands in request.form.
_APPENDED_FROM = dict(
    (key, var)
    for key, var in re.findall(
        r'fd\.append\(\s*"([a-z_]+)"\s*,\s*([A-Za-z][A-Za-z0-9]*)\.value',
        _JS,
    )
)


def _rerun_watchlist() -> list:
    """The identifiers whose `input` event re-runs preflight.

    Extracted from the `for (const inp of [...])` array literal rather than
    substring-searched, because every one of these identifiers also appears at
    its own declaration and at its append site. A membership test against the
    whole file would be satisfied by those and could never notice a variable
    dropped from this list — which is the difference between a panel that
    refreshes when the user narrows the contig and one that leaves a stale
    refusal on screen with the Run button still disabled.
    """
    m = re.search(r"for\s*\(\s*const\s+inp\s+of\s*\[([^\]]*)\]", _JS)
    assert m, "the re-run loop's array literal is no longer recognisable"
    return [t.strip() for t in m.group(1).split(",") if t.strip()]


def _ready_branch() -> str:
    """The `ready` arm of renderVerdict, comment-stripped and sliced out.

    Sliced rather than searched whole-file so that a reference living in some
    other arm cannot answer for this one. The ready arm is the only place the
    contradiction below was reachable: the needs_fix arm has always printed
    ``v.reason``, which is ``hard_fail_message`` and already embeds the count
    the gate used.
    """
    start = _JS.index('if (v.kind === "ready"')
    end = _JS.index('} else if (v.kind === "needs_fix")', start)
    branch = _JS[start:end]
    # A field the arm renders THROUGH a helper is still rendered by the arm.
    # ``capPhrase`` exists so the two headers cannot print different caps, and
    # moving ``hard_cap_target_aa`` behind it must not read here as the arm
    # having dropped the cap. Only the helpers this arm actually CALLS are
    # spliced in, one level deep, so a token sitting in some unrelated function
    # still cannot answer for this one.
    for name in sorted(set(re.findall(r"\b([a-z][A-Za-z0-9]*)\(", branch))):
        if f"function {name}(" in _JS:
            branch += "\n" + _function_source(name)
    return branch


def _function_source(name: str) -> str:
    """The text of the top-level ``function name(...)`` declaration."""
    i = _JS.index(f"function {name}(")
    depth = 0
    for k in range(_JS.index("{", i), len(_JS)):
        if _JS[k] == "{":
            depth += 1
        elif _JS[k] == "}":
            depth -= 1
            if depth == 0:
                return _JS[i:k + 1]
    raise AssertionError(f"function {name} has unbalanced braces")


def _guard_before(branch: str, marker: str) -> str:
    """The condition of the nearest enclosing `if (...)` above ``marker``.

    Reads the guard rather than assuming one. A token search over a branch
    proves the code was WRITTEN, never that it RUNS — `if (false) {` leaves
    every token in place — and that is the one dead-branch mutation a
    source-level test can still decide.
    """
    i = branch.index(marker)
    j = branch.rindex("if (", 0, i)
    k = branch.index(")", j)
    return branch[j + len("if ("):k].strip()


def test_the_comment_stripping_removed_the_prose_that_would_fake_a_pass():
    """Precondition, and NOT the one test_candidate_table_js_contract makes.

    That file proves its lexer safe by asserting no slash survives in code
    position, which works because candidate_table.js has no regex literal.
    preflight.js has two (`/\\s+/g`), so the empty-list proof is unavailable
    here and asserting it would be a permanent false alarm.

    Prove the property this file actually depends on instead. The failure mode
    that matters is stripping too LITTLE — a token left sitting in a comment
    answering for code. (Stripping too much fails in the safe direction: the
    token disappears and the tests below go red.)

    PROVED ON A FIXTURE, NOT ON THE PRODUCTION COMMENTS. This test used to
    assert that the stripped source held strictly fewer `target_input` mentions
    than the raw source, plus the literal presence of one comment sentence.
    Both went red on a pure comment reword with no behaviour change whatsoever,
    which is a false alarm on a precondition — and a precondition that cries
    wolf is one someone eventually deletes. The guarantee needed here is a
    property of `_lex`, not of any particular comment: if it provably removes
    `//` and `/* */` comments containing the token, then no comment in
    preflight.js can satisfy the searches below. That is decidable on a fixture
    and is coupled to nothing.
    """
    fixture = (
        '// contigInput reads target_input from the form\n'
        '/* fd.append("target_input", x) — prose, not code */\n'
        'const real = "target_input";\n'
    )
    stripped, _ = _lex(fixture)
    assert stripped.count("target_input") == 1, (
        f"_lex left {stripped.count('target_input')} of 3 mentions standing; "
        f"comments can now answer for code in every search below"
    )
    assert 'const real = "target_input";' in stripped
    # And the real file still has the token in CODE, or the searches below are
    # passing on nothing.
    assert _JS.count("target_input") > 0


def test_the_panel_posts_the_contig():
    """THE BUG. Without this key the panel sizes the upload, not the run."""
    assert "target_input" in _APPENDED_FROM, (
        "preflight.js never appends target_input, so /tools/<slug>/preflight "
        "receives no contig and the size envelope falls back to counting whole "
        "chains — refusing selections that are well inside the cap."
    )


def test_the_key_posted_is_the_field_read_from_the_form():
    """One rename, one failure. The variable the JS appends from must be the
    variable it bound to an input, and that input's NAME must be the same
    string as the posted key — otherwise the browser reads one field and posts
    another, which is indistinguishable from not posting at all."""
    var = _APPENDED_FROM["target_input"]
    assert var in _FIELD_OF, (
        f"{var} is appended as target_input but is not bound to any "
        f"form.querySelector('input[name=...]')"
    )
    assert _FIELD_OF[var] == ("input", "target_input")


def test_the_posted_key_is_the_key_the_server_parses():
    """Drive the extracted key through the PRODUCTION parser, not a copy.

    ``preflight_target_segments`` is what the route calls. Feeding it a form
    keyed by whatever the JS decided to send is what makes a rename on either
    side of this boundary fail here rather than in production.
    """
    from shared.pdb_intake import preflight_target_segments

    key = next(k for k, v in _APPENDED_FROM.items()
               if (_FIELD_OF.get(v) or ("", ""))[1] == "target_input")
    segments = preflight_target_segments({key: "A236-300,B236-300"})
    assert segments == [("A", 236, 300), ("B", 236, 300)], (
        f"the server does not parse a contig out of the {key!r} key the "
        f"browser posts"
    )


def test_typing_a_contig_re_runs_the_panel():
    """A contig is normally typed AFTER the file is attached, so the first
    verdict is always the whole-upload one. Without a re-run the user reads a
    refusal for a run they have since narrowed, and the Run button stays
    disabled at the value it was disabled on."""
    var = _APPENDED_FROM["target_input"]
    assert var in _rerun_watchlist(), (
        f"{var} is not in the re-run watchlist, so narrowing the contig after "
        f"upload leaves the stale whole-upload refusal on screen"
    )


def test_both_request_builders_send_the_same_target_fields():
    """The upload path and the AlphaFold path must not drift.

    They append the target fields from ONE helper for this reason: two copies
    of the same three lines is how a field ends up on one path and not the
    other, and a panel that sizes a different run than submit does is worse
    than no panel. Asserted structurally — each builder calls the helper — so
    adding a fourth field cannot land on only one of them.
    """
    assert re.search(r"function\s+appendTargetFields\s*\(", _JS), (
        "the shared target-field builder is gone; the two request builders "
        "can now drift"
    )
    # `(?<!function )` so the DEFINITION cannot answer for a call site — the
    # same superstring hole this repo's other JS contract test documents.
    calls = re.findall(r"(?<!function )\bappendTargetFields\(fd\)", _JS)
    assert len(calls) == 2, (
        f"expected both request builders (upload + alphafold) to call "
        f"appendTargetFields, found {len(calls)} call site(s)"
    )


# ---------------------------------------------------------------------------
# The rendered form: the field the JS queries has to actually be there
# ---------------------------------------------------------------------------


# EVERY form that mounts #preflight-panel, which is every consumer of
# preflight.js -- all eight, verified against the templates that load the
# script. An earlier version of this tuple listed six, so the "other requests
# are unchanged" guard below was 5 of 7 rather than 7 of 7; boltz2 and iggm
# were never rendered by it. Neither carries a contig, so nothing was broken,
# but the claim was wider than the coverage.
#
# `tool_enabled` is fail-closed on a missing env var, so without these flags
# the negative test would read 404 for every tool and pass by never rendering
# anything -- which is why each row asserts its 200 and its panel first.
_PANEL_TOOLS = (
    "proteina", "rfdiffusion", "bindcraft", "boltzgen", "rfantibody",
    "pxdesign", "boltz2", "iggm",
)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    # _PANEL_TOOLS alone is not enough: blueprints/tools.py::_require_tool
    # returns coming_soon.html / 404 for a flag-off slug BEFORE tool_preflight
    # reads anything, so a tool in PREFLIGHT_TOOLS that is not in
    # _PANEL_TOOLS answers 404 to the CIF test below and fails on the status
    # line rather than on a verdict. The union is the set of slugs this module
    # posts to, and every route it exercises is flag-gated.
    #
    # The flag is the SECOND gate, not the only one: _require_tool reads
    # tool_base.get(slug) first and 404s a None before it ever looks at the
    # env var -- that is its first arm, and BOTH arms return 404. So a flag
    # here does NOT make an unregistered slug answer 200 -- which is the case
    # rfd4 is in, and which the CIF test asserts rather than skips.
    for slug in set(_PANEL_TOOLS) | set(_CIF_SLUGS):
        monkeypatch.setenv("FLAG_TOOL_" + slug.upper(), "on")
    from app import create_app
    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def _login(client):
    with client.session_transaction() as sess:
        sess["user_id"] = "u-1"
        sess["user_email"] = "u@example.com"


def _ctx():
    return SimpleNamespace(
        user_id="u-1", tier="free", balance=100, email="u@example.com",
    )


def _get_form(client, slug):
    with patch("blueprints.tools.load_user_context", return_value=_ctx()):
        return client.get(f"/tools/{slug}")


def _squash(body: str) -> str:
    """The shared field macros render one attribute per line, so an assertion
    on `name="x" id="x"` against the raw body silently never matches."""
    return " ".join(body.split())


class _Elements(HTMLParser):
    """Every rendered element as ``(tag, attrs)``.

    Same device test_candidate_table_js_contract.py settled on in its round 20:
    an attribute NAME compared against a parsed attribute dict cannot be
    satisfied by a longer attribute that merely starts with it, and html.parser
    puts <style>/<script> into CDATA mode so nothing inside them is ever
    reported as an element. Here it buys the property a substring search cannot
    give at all — WHICH ELEMENT the attribute sits on.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.elements: list = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def _elements(body: str) -> list:
    p = _Elements()
    p.feed(body)
    return p.elements


def test_the_proteina_form_renders_the_field_the_js_queries(client):
    """The RENDERED artifact, not the template source. A field that only
    exists in a Jinja branch the page never takes is a field the browser never
    sees, and `querySelector` would return null with no error anywhere.

    THE ELEMENT TYPE IS PART OF THE CONTRACT, and this test used to skip it.
    It asserted the NAME appeared somewhere in the body, so swapping the
    proteina form's `<input name="target_input">` for a
    `<textarea name="target_input">` kept the whole suite green while
    `querySelector('input[name=...]')` returned null and the panel went back to
    sizing the whole upload — the exact failure this file was written to close,
    passing through the file written to close it. Both halves of the selector
    now come out of the JS and are checked against parsed elements.
    """
    _login(client)
    resp = _get_form(client, "proteina")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    tag, field = _FIELD_OF[_APPENDED_FROM["target_input"]]
    matches = [
        (t, a) for t, a in _elements(body)
        if t == tag and a.get("name") == field
    ]
    assert matches, (
        f"preflight.js queries {tag}[name=\"{field}\"]; the rendered proteina "
        f"form has no <{tag}> with that name. Present on other elements: "
        + repr(sorted({t for t, a in _elements(body)
                       if a.get("name") == field}))
    )
    # And the panel is on this page at all — the script bails without it.
    assert 'id="preflight-panel"' in _squash(body)


def test_no_other_panel_form_carries_the_contig_field(client):
    """BLAST RADIUS, over all seven other panel forms rather than a subset.

    preflight.js is shared by eight tool forms. The contig is proteina's alone,
    so `querySelector` returns null everywhere else and a null appends nothing
    — their requests stay byte-identical. If another form ever grows a
    `target_input`, that tool starts sending a contig to a size envelope that
    would parse it with PROTEINA's parser, and this test is the thing that
    makes someone think about it first."""
    _login(client)
    # The NAME only, deliberately: for the negative half a substring search is
    # the stronger assertion, because a contig field would be a problem on any
    # element, not only on the one the JS currently queries.
    field = _FIELD_OF[_APPENDED_FROM["target_input"]][1]
    for slug in (s for s in _PANEL_TOOLS if s != "proteina"):
        resp = _get_form(client, slug)
        # A 404 here would make the assertion below vacuous, so the render is
        # asserted before what it rendered.
        assert resp.status_code == 200, f"{slug} did not render"
        body = _squash(resp.get_data(as_text=True))
        assert 'id="preflight-panel"' in body, (
            f"{slug} no longer mounts the panel, so this row is not testing "
            f"a preflight.js consumer at all"
        )
        assert f'name="{field}"' not in body, (
            f"{slug}'s form now renders {field}; preflight.js will start "
            f"posting a contig for it"
        )


# ---------------------------------------------------------------------------
# The seam, driven end to end through the real route
# ---------------------------------------------------------------------------

def _pdb(chains: dict) -> bytes:
    """Backbone-complete residues, the shape pipeline_normalize keeps."""
    lines = ["HEADER    SYNTHETIC\n"]
    serial = 0
    for chain_id, resnums in chains.items():
        for i, rn in enumerate(resnums):
            xb = float(i * 4.0)
            for nm, off in [("N", 0.0), ("CA", 1.0), ("C", 2.0), ("O", 3.0)]:
                serial += 1
                elem = nm[0].rjust(2)
                lines.append(
                    f"ATOM  {serial:5d}  {nm:<3s} ALA "
                    f"{chain_id:1s}{rn:4d}    "
                    f"{xb + off:8.3f}{1.0:8.3f}{1.0:8.3f}"
                    f"{1.0:6.2f}{10.0:6.2f}          {elem}\n"
                )
    lines.append("END\n")
    return "".join(lines).encode()


# 3S7G's shape in miniature: a big two-chain upload whose CH2+CH3-style window
# is a small fraction of it. Whole = 600 aa (over proteina's 500 cap),
# A100-164,B236-300 = 130 (inside it, and the smallest of the three paid GPU
# runs). The chains were 200 residues each while the cap was 140; they grew
# with the cap, because the whole subject here is an upload that does NOT fit
# and a contig that makes it run. At 400 aa it would now fit unaided and the
# admission below would prove nothing.
_BIG_UPLOAD = _pdb({
    "A": list(range(1, 301)),
    "B": list(range(101, 401)),
})
_CONTIG = "A100-164,B236-300"


def _post_preflight(client, **extra):
    data = {
        "target_chain": "A B",
        "hotspot_residues": "",
        "target_pdb": (io.BytesIO(_BIG_UPLOAD), "big.pdb"),
    }
    data.update(extra)
    with patch("blueprints.tools.load_user_context", return_value=_ctx()):
        return client.post(
            "/tools/proteina/preflight", data=data,
            content_type="multipart/form-data",
        )


def test_the_whole_upload_is_refused_without_a_contig(client):
    """Precondition for the test below. If this upload fitted anyway, the
    admission below would prove nothing about the contig."""
    _login(client)
    body = _post_preflight(client).get_json()
    assert body["ok"] is False
    assert body["kind"] == "needs_fix"
    assert body["size_envelope"]["residue_count"] == 600


def test_the_contig_the_browser_posts_sizes_the_selection(client):
    """END TO END, through the real route, on the real key.

    The same oversized upload plus the contig is a 130-residue run and has to
    be admitted — `ok` is what `setSubmitEnabled(!!v.ok)` reads, so this is
    literally whether the Run button is clickable. The form key is the one
    extracted from the JS above, so this cannot pass against a key the browser
    does not send.
    """
    _login(client)
    key = _FIELD_OF[_APPENDED_FROM["target_input"]][1]
    body = _post_preflight(client, **{key: _CONTIG}).get_json()
    assert body["ok"] is True, body.get("reason")
    # 130, not 600: the number the panel reports is the SELECTION's. Asserted
    # on the count rather than on a `size_basis` flag because the JSON block
    # ships neither `size_basis` nor `selection_label` (shared/pdb_intake.py
    # ::_verdict_to_json), and the count is the discriminator anyway — nothing
    # but the contig can move it from 600 to 130.
    assert body["size_envelope"]["residue_count"] == 130


# ---------------------------------------------------------------------------
# The panel must not print a number the gate did not judge
# ---------------------------------------------------------------------------
#
# Wiring the contig made a latent JSON divergence REACHABLE. The payload has
# always carried two different residue counts — ``residues_kept_on_target
# _chain`` (the whole named chains, i.e. the file) and
# ``size_envelope.residue_count`` (what the envelope actually judged) — and at
# 352de0a they were 400 and 130 for this upload, against a 140 cap. No user
# could see it: without the contig in the request the verdict was needs_fix on
# the whole file and the ready arm never rendered.
#
# With the contig posted, the sequence a real user walks is: upload -> refusal
# naming the whole file against the cap -> type the contig -> "Ready to run —
# <whole file> residues." Nothing on screen reconciled those, and the ready arm
# rendered neither the cap nor the envelope. Not a money bug — the gate was
# right throughout — but it is collateral of this commit's own headline feature
# and it undermines the single job the panel has.
#
# The two counts are 600 and 130 today, because the fixture grew when the cap
# was raised from 140 to 500. The DIVERGENCE is the subject, not the pair of
# numbers, so the assertions below read them from the payload rather than
# restating the arithmetic in prose.
# ---------------------------------------------------------------------------

def test_the_verdict_says_which_number_the_gate_counted(client):
    """The discriminator has to be IN the payload before the panel can use it.

    ``size_basis`` and ``selection_label`` were computed by the envelope and
    dropped on the floor by ``_verdict_to_json``, so the browser had no way to
    tell a whole-chain count from a contig selection.
    """
    _login(client)
    key = _FIELD_OF[_APPENDED_FROM["target_input"]][1]
    body = _post_preflight(client, **{key: _CONTIG}).get_json()
    env = body["size_envelope"]
    assert env["size_basis"] == "selection"
    assert env["selection_label"] == _CONTIG
    # The two numbers the payload carries, and the fact that they DIFFER —
    # which is the precondition that makes rendering the wrong one visible.
    assert env["residue_count"] == 130
    assert body["residues_kept_on_target_chain"] == 600


def test_a_whole_chain_run_still_reports_the_chain_basis(client):
    """The other side of the discriminator. Without this, the assertion above
    is satisfied by hardcoding "selection"."""
    _login(client)
    body = _post_preflight(client).get_json()
    assert body["size_envelope"]["size_basis"] == "chains"
    assert body["size_envelope"]["selection_label"] is None


def test_the_ready_panel_renders_the_gates_number_and_the_cap():
    """THE FIX, on the arm where the contradiction was reachable.

    The ready arm must consume the discriminator and print the envelope's own
    count, not the file's. It must also print the cap: a bare residue count is
    not interpretable, and this is the screen on which the user decides whether
    to spend money.
    """
    branch = _ready_branch()
    assert "size_basis" in branch, (
        "the ready panel does not look at size_basis, so it cannot tell a "
        "contig selection from a whole-chain count and will print the file's "
        "number for a run sized on the selection"
    )
    assert "size_envelope.residue_count" in branch or "env.residue_count" in branch, (
        "the ready panel never renders the count the gate actually judged"
    )
    assert "hard_cap_target_aa" in branch, (
        "the ready panel prints a residue count with no cap beside it"
    )
    # A substring search cannot tell a live block from a dead one: rewriting
    # the guard to `if (false)` leaves every token above exactly where it was.
    # So the GUARD is read too, and it has to be the truthiness of the payload
    # field rather than a constant. This closes the one dead-branch mutation
    # reachable without a JS runtime; the others QC found (a condition false
    # only for proteina, the append moved after the POST) genuinely need one,
    # and are named as open in the commit message rather than papered over.
    guard = _guard_before(branch, "Size envelope:")
    assert guard == "v.size_envelope", (
        f"the size-envelope block is guarded on {guard!r}, not on the payload "
        f"field being present; a constant guard renders nothing while every "
        f"token this test looks for stays in the source"
    )


def test_neither_panel_names_the_gpu_chip():
    """Leo ruled 2026-11-06 that customer copy should not name a GPU chip. The payload still
    carries ``size_envelope.gpu`` (shared/pdb_preflight_rules.py); neither
    panel may render it."""
    twin = (_ROOT / "templates" / "components" / "preflight_panel.html").read_text(
        encoding="utf-8"
    )
    assert "size_envelope.gpu" not in twin
    assert "env.gpu" not in _JS_SOURCE and "env2.gpu" not in _JS_SOURCE


def test_the_two_panels_agree_on_what_they_show():
    """The AJAX panel and its server-rendered twin describe the same verdict.

    templates/components/preflight_panel.html has always rendered
    ``size_envelope.residue_count`` next to ``hard_cap_target_aa``; the AJAX
    panel rendered neither. Whichever one a user happens to hit, the number on
    screen has to be the number the gate used.
    """
    twin = (_ROOT / "templates" / "components" / "preflight_panel.html").read_text(
        encoding="utf-8")
    for token in ("size_envelope.residue_count", "size_envelope.hard_cap_target_aa"):
        assert token in twin, f"the server-rendered twin no longer shows {token}"
    branch = _ready_branch()
    assert "residue_count" in branch and "hard_cap_target_aa" in branch


_READY_ROW_MARKERS = (
    "Target:",
    "Counter-target:",
    "Hotspots ",
    "Counter-target hotspots ",
    "Size envelope:",
    "preflight-warn",
    "Numbering in this run:",
    "Cleanup applied:",
    "preflight-af--soft",
)


def _sample_ready_verdict() -> dict:
    """A ready_with_fallback verdict populating every shared ready-panel row."""
    return {
        "kind": "ready_with_fallback",
        "ok": True,
        "tool_slug": "mosaic",
        "source_label": "1UBQ.pdb",
        "target_chain": "A",
        "residues_kept_on_target_chain": 22,
        "counter_target": {
            "source_label": "1NDD.pdb",
            "chain": "B",
            "residue_count": 19,
            "hotspots": {"surviving": ["B:L50", "B:L55"], "dropped": []},
        },
        "hotspots": {"surviving": ["A:L40", "A:L44"], "dropped": []},
        "size_envelope": {
            "residue_count": 22,
            "size_basis": "chains",
            "selection_label": None,
            "hard_cap_target_aa": 500,
            "soft_warn_target_aa": 10,
            "over_soft_warn": True,
            "over_hard_cap": False,
            "over_combined_cap": False,
            "over_runtime_ceiling": False,
            "combined_aa": 87,
            "hard_cap_combined_aa": 600,
            "contrastive_max_complex_aa": 87,
            "contrastive_hard_cap_complex_aa": 450,
            "contrastive_total_aa": 171,
            "contrastive_hard_cap_total_aa": 800,
            "runtime_cap_target_aa": None,
            "runtime_basis": None,
            "warn_message": "Target is near the soft warning threshold.",
        },
        "remap": {
            "notes": ["Chains renumbered sequentially."],
            "hotspots": [{"typed": "40", "means": "A:L40", "why": "chain A"}],
        },
        "cleanup_items": ["Removed water molecules."],
        "alphafold": {
            "accession": "P0CG48",
            "display_id": "AF-P0CG48",
            "reuse_token": "alphafold:P0CG48",
        },
    }


def _assert_marker_order(
    rendered: str, markers: tuple[str, ...], label: str
) -> None:
    positions = []
    for marker in markers:
        count = rendered.count(marker)
        assert count == 1, (
            f"{label}: expected marker {marker!r} once, found {count}"
        )
        positions.append(rendered.index(marker))
    assert all(a < b for a, b in zip(positions, positions[1:])), (
        f"{label}: ready-panel rows out of order: "
        f"{list(zip(markers, positions))}"
    )


def _render_jinja_ready_panel(app, verdict: dict, *, summary: bool) -> str:
    with app.app_context():
        rendered = app.jinja_env.from_string(
            '{% from "components/preflight_panel.html" import preflight_panel %}'
            "{{ preflight_panel(verdict, tool_slug='mosaic', summary=summary) }}"
        ).render(verdict=verdict, summary=summary)
    return _squash(rendered)


def test_both_panels_render_ready_rows_in_the_same_order(app):
    """The live AJAX panel and server-rendered twin keep identical row order."""
    branch = _ready_branch()
    _assert_marker_order(branch, _READY_ROW_MARKERS, "static/js/preflight.js")

    verdict = _sample_ready_verdict()
    jinja_live = _render_jinja_ready_panel(app, verdict, summary=False)
    _assert_marker_order(
        jinja_live, _READY_ROW_MARKERS, "preflight_panel.html (summary=False)"
    )

    jinja_summary = _render_jinja_ready_panel(app, verdict, summary=True)
    _assert_marker_order(
        jinja_summary,
        _READY_ROW_MARKERS[:-1],
        "preflight_panel.html (summary=True)",
    )
    assert "preflight-af--soft" not in jinja_summary


def test_live_js_and_jinja_ready_panels_match_row_order(app):
    """Execute preflight.js under Node.js and compare row order with Jinja."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")

    verdict = _sample_ready_verdict()
    harness = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const listeners = {};
const panel = {
  dataset: { tool: "mosaic" },
  className: "",
  innerHTML: "",
  textContent: "",
  setAttribute() {},
  querySelectorAll() { return []; },
  closest() { return form; },
};
const fileInput = {
  files: [{ name: payload.source_label || "target.pdb" }],
  value: "target.pdb",
  addEventListener(ev, fn) { listeners[ev] = fn; },
  dispatchEvent() {},
};
const reuseTokenInput = { value: "" };
const submitBtn = { dataset: {}, disabled: false, setAttribute() {} };
const form = {
  querySelector(sel) {
    if (sel === 'input[type="file"][name="target_pdb"]') return fileInput;
    if (sel === 'input[name="reuse_pdb_token"]') return reuseTokenInput;
    return null;
  },
  querySelectorAll() { return []; },
};
global.console = { warn(...a) { process.stderr.write(a.join(" ")); } };
global.document = {
  getElementById(id) {
    if (id === "preflight-panel") return panel;
    if (id === "tool-submit-btn") return submitBtn;
    return null;
  },
  createElement() { return { type: "", name: "", value: "" }; },
};
global.FormData = class { append() {} set() {} };
global.Event = class { constructor(t) { this.type = t; } };
global.fetch = () => Promise.resolve({ json: () => Promise.resolve(payload) });
eval(src);
listeners.change();
setImmediate(() => {
  if (!panel.innerHTML) process.exit(2);
  process.stdout.write(panel.innerHTML);
});
"""
    single_verdict = {
        **verdict,
        "kind": "ready",
        "counter_target": {
            **verdict["counter_target"],
            "hotspots": {"surviving": ["B:L50"], "dropped": []},
        },
        "cleanup_items": [],
        "alphafold": None,
    }
    no_counter_verdict = {
        **single_verdict,
        "counter_target": None,
    }
    cases = [
        (verdict, _READY_ROW_MARKERS, ()),
        (
            single_verdict,
            (
                "Target:",
                "Counter-target:",
                "Hotspots ",
                "Counter-target hotspot ",
                "Size envelope:",
                "preflight-warn",
                "Numbering in this run:",
                "Nothing to clean.",
            ),
            ("Counter-target hotspots", "Cleanup applied:", "preflight-af--soft"),
        ),
        (
            no_counter_verdict,
            (
                "Target:",
                "Hotspots ",
                "Size envelope:",
                "preflight-warn",
                "Numbering in this run:",
                "Nothing to clean.",
            ),
            (
                "Counter-target:",
                "Counter-target hotspot",
                "Cleanup applied:",
                "preflight-af--soft",
            ),
        ),
    ]
    for case_verdict, markers, forbidden in cases:
        out = subprocess.run(
            [node, "-e", harness, str(_JS_PATH)],
            input=json.dumps(case_verdict),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
            check=True,
        )
        js_html = _squash(out.stdout)
        jinja_html = _render_jinja_ready_panel(app, case_verdict, summary=False)
        _assert_marker_order(js_html, markers, "live preflight.js")
        _assert_marker_order(jinja_html, markers, "live preflight_panel.html")
        for marker in forbidden:
            assert marker not in js_html, (
                f"live preflight.js unexpectedly rendered {marker!r}"
            )
            assert marker not in jinja_html, (
                f"live preflight_panel.html unexpectedly rendered {marker!r}"
            )


# ---------------------------------------------------------------------------
# The panel must score the SAME hotspot value the submit gate will read
# ---------------------------------------------------------------------------
#
# blueprints/tools.py runs preflight twice: once for this panel, off the raw
# form, and once as the submit hard gate, off adapter.validate()'s
# inputs["hotspot_residues"]. Those two have to be the same value, or the panel
# is previewing a different run than the one the Run button launches.
#
# They diverged twice. Before the chain-prefix fix the panel parsed with a bare
# int() and silently dropped "A296", so it rendered a clean verdict for a field
# the gate then rejected. The fix routed the panel through
# tools.base.parse_hotspot_residues, which is right for the four binder tools
# and wrong for proteina, whose validate() keeps hotspot_residues BARE and
# carries the prefixed form separately under hotspot_spec — so the panel began
# applying a per-chain rule proteina's own gate does not.

_PANEL_HOTSPOT_FORMS = {
    "bindcraft":   {"preset": "pilot", "binder_length_min": "55",
                    "binder_length_max": "65", "num_designs": "2"},
    "boltzgen":    {"preset": "pilot", "binder_length_min": "55",
                    "binder_length_max": "65", "num_designs": "2"},
    "pxdesign":    {"preset": "pilot", "binder_length": "80",
                    "num_designs": "2"},
    "rfdiffusion": {"preset": "pilot", "binder_length_min": "55",
                    "binder_length_max": "65", "num_designs": "2"},
    "rfantibody":  {"preset": "pilot", "num_designs": "2"},
    "boltz2":      {"preset": "standalone",
                    "binder_sequences": "M" * 40},
    # proteina resolves its target chains from the CONTIG, not from
    # target_chain (tools/proteina/__init__.py::validate), and validates hotspot
    # prefixes against that. Without target_input its chain set is empty and
    # every prefixed hotspot is refused — which is the same asymmetry that
    # made the panel block its own documented multi-chain flow, so the table
    # carries the contig rather than papering over it.
    "proteina":    {"preset": "protein_binder", "_has_custom_target": "1",
                    "target_input": "A1-80,B1-80",
                    "binder_length_min": "55", "binder_length_max": "65",
                    "num_designs": "2"},
    # rfd4 designs against ONE target chain -- its validate() refuses a
    # second before it parses hotspots (tools/rfd4/__init__.py::validate),
    # because tools/rfd4/run_pipeline.py::resolve_target_chain _fails one.
    # That makes it the first row here whose adapter can refuse the
    # two-chain target the three multi-chain tests below hand it, which
    # test_what_each_adapter_does_with_a_chain_prefixed_hotspot handles by
    # name. Its preset slug is "binder_design", not "pilot".
    "rfd4":        {"preset": "binder_design", "binder_length_min": "55",
                    "binder_length_max": "65", "num_designs": "2"},
    # germinal refuses a second target chain the same way rfd4 does, one layer
    # before hotspots are parsed (tools/germinal/__init__.py::validate), so it
    # is the second row whose adapter can refuse the two-chain target the
    # multi-chain tests below hand it. Binder length is NOT a field: the VHH
    # preset pins it to the template's 131 residues, because the CDR and
    # framework lengths must sum to exactly that.
    "germinal":    {"preset": "vhh", "num_designs": "2"},
    # mosaic designs against ONE target chain per structure; its validate()
    # refuses a second chain before parsing hotspots, emits bare ints for bare
    # numbers, and preserves chain-prefixed / identity / insertion-code tokens.
    "mosaic":      {"preset": "single_target", "binder_length_min": "65",
                    "binder_length_max": "65", "num_designs": "2"},
}


def test_every_preflight_tool_is_covered_by_the_shape_table():
    """A new tool added to PREFLIGHT_TOOLS gets its panel/gate agreement
    checked, instead of inheriting whichever branch it happens to fall into."""
    from shared.pdb_preflight import PREFLIGHT_TOOLS

    assert set(_PANEL_HOTSPOT_FORMS) == set(PREFLIGHT_TOOLS), (
        "PREFLIGHT_TOOLS and the panel shape table have drifted: "
        f"{set(PREFLIGHT_TOOLS) ^ set(_PANEL_HOTSPOT_FORMS)}"
    )


@pytest.mark.parametrize("slug", sorted(_PANEL_HOTSPOT_FORMS))
def test_single_chain_bare_hotspots_stay_bare_for_every_tool(slug):
    """R1 across the whole table: the pre-multi-chain payload is bare ints for
    every adapter, declared chain-prefixed or not."""
    import importlib

    mod = importlib.import_module(f"tools.{slug}")
    form = dict(_PANEL_HOTSPOT_FORMS[slug])
    form.update({"target_chain": "A", "hotspot_residues": "5,7"})
    # The table's proteina entry carries a TWO-chain contig, because the other
    # three tests that read it need a chain set that accepts a prefix. This
    # test is the single-chain one — its own name says so — and proteina reads
    # its chain set from the contig, so "target_chain": "A" does not make the
    # run single-chain the way it does for every other adapter. Narrow the
    # contig instead of asserting single-chain behaviour against a dimer: a
    # bare hotspot on two chains cannot say which protomer it means and is now
    # refused (tools/proteina/__init__.py::_parse_hotspots).
    if form.get("target_input"):
        form["target_input"] = form["target_input"].split(",")[0]

    inputs, err = mod.validate(form, {})
    assert err is None, f"{slug}: {err}"
    assert inputs.get("hotspot_residues") == [5, 7], (
        f"{slug} emitted {inputs.get('hotspot_residues')!r} for a bare "
        f"single-chain field"
    )


def test_the_panel_does_not_block_proteinas_own_multichain_flow(client):
    """THE REGRESSION THIS PINS. templates/tools/proteina_form.html tells the
    user to leave target_chain at "A" and name several chains in the contig
    field instead ("For several chains, use the target region field below"),
    and gives "A113,C73" as the hotspot example.

    A panel that reads its chain set from target_chain alone calls C73 a
    hotspot on an untargeted chain, returns NEEDS_FIX, and
    preflight.js:setSubmitEnabled(!!v.ok) disables the Run button — for a
    submission the gate accepts. target_chain carries maxlength="4", so past
    two chains there is not even a value the user could type to escape it.
    """
    _login(client)
    pdb = _pdb({"A": list(range(1, 161)), "C": list(range(1, 161))})
    resp = _post_preflight(
        client,
        target_chain="A",
        target_input="A12-80,C12-80",
        hotspot_residues="A113,C73",
        target_pdb=(io.BytesIO(pdb), "ac.pdb"),
    )
    body = resp.get_json()

    # And the adapter itself accepts the very same field.
    from tools import proteina as proteina_mod
    inputs, err = proteina_mod.validate({
        "preset": "protein_binder", "_has_custom_target": "1",
        "target_chain": "A", "target_input": "A12-80,C12-80",
        "hotspot_residues": "A113,C73",
        "binder_length_min": "55", "binder_length_max": "65",
        "num_designs": "2",
    }, {})
    assert err is None, err

    assert body["ok"] is True, (
        f"panel refused a submit the adapter accepts: {body.get('reason')!r}"
    )
    # `ok is True` alone pins neither half of the fix: without the contig
    # chains C73 is skipped as unparseable and the panel is still green with
    # one hotspot, and without the chain-set/gate agreement C73 resolves and
    # is then dropped downstream. Both show up here and nowhere else, because
    # preflight.js and preflight_panel.html render `hotspots.surviving` only —
    # so a dropped hotspot is invisible to the user by construction.
    assert body["hotspots"]["dropped"] == [], body["hotspots"]
    assert body["hotspots"]["surviving"] == ["A113", "C73"], (
        f"panel kept {body['hotspots']['surviving']!r}; the user typed "
        f"A113,C73 and would read 'all preserved' either way"
    )
    # The echoed chain set is what the refusal sentence and the cleanup list
    # interpolate, so it must be the chains the run actually targets — not a
    # union carrying the untyped default "A".
    assert body["target_chain"] == "A C", body["target_chain"]


def test_the_panel_verdict_does_not_change_with_the_hotspot_field(client):
    """The chain set feeds cleanup, the size envelope and the gap analysis.
    Computing it inside `if raw_hotspots:` made all three — and the sentence
    the user reads — flip when they typed into an unrelated box."""
    _login(client)
    pdb = _pdb({"A": list(range(1, 161)), "C": list(range(1, 161))})

    def _panel(hotspots):
        return _post_preflight(
            client, target_chain="A", target_input="A12-80,C12-80",
            hotspot_residues=hotspots,
            target_pdb=(io.BytesIO(pdb), "ac.pdb"),
        ).get_json()

    empty, filled = _panel(""), _panel("A113")
    assert empty["target_chain"] == filled["target_chain"], (
        f"chain set is {empty['target_chain']!r} with an empty hotspot field "
        f"and {filled['target_chain']!r} with one filled in"
    )
    assert empty["cleanup_items"] == filled["cleanup_items"]


_GATE_SLUGS = ["rfdiffusion", "bindcraft", "pxdesign"]


@pytest.mark.parametrize("slug", _GATE_SLUGS)
@pytest.mark.parametrize("hotspots", [
    "A5,B7", "A5, B7", "A5;B7",
    "A5 B7",  # whitespace: what tools/base.py::parse_hotspot_residues accepts
    "5 7", "5,7",
    "A5", "5",
])
def test_the_panel_is_never_stricter_than_the_gate(client, slug, hotspots):
    """THE INVARIANT, and it has to be stated as "ok is True", not as the
    absence of some sentence.

    The first version of this test asserted that the reason did not contain
    "does not name one of your target chains" — a string produced by
    tools/base.py::parse_hotspot_residues, which the panel route stopped
    calling in the same commit that added the assertion. It was born
    unfalsifiable, and a mutation that hard-refused every unparseable token
    (precisely the forbidden direction) passed the entire suite.

    preflight.js does setSubmitEnabled(!!v.ok) with no re-enable path except
    the network-error catch. So: whenever the adapter accepts a field, the
    panel must not be what stops the user submitting it.
    """
    import importlib

    _login(client)
    mod = importlib.import_module(f"tools.{slug}")
    form = dict(_PANEL_HOTSPOT_FORMS[slug])
    form.update({"target_chain": "A,B", "hotspot_residues": hotspots})
    inputs, adapter_err = mod.validate(dict(form), {})
    if adapter_err is not None:
        pytest.skip(f"{slug} rejects {hotspots!r} at the adapter: {adapter_err}")

    pdb = _pdb({"A": list(range(1, 121)), "B": list(range(1, 121))})

    # THE GATE, exactly as blueprints/tools.py runs it at submit: the
    # adapter's own inputs, not the raw form. Comparing the panel against
    # validate() alone is wrong — bindcraft's adapter accepts a multi-chain
    # target while its container gate refuses one, and a red panel there is
    # correct rather than a violation.
    from shared.pdb_intake import _parse_preflight_size_params
    from shared.pdb_preflight import preflight_for_tool
    _binder_max, _num = _parse_preflight_size_params(inputs)
    gate = preflight_for_tool(
        slug, pdb,
        target_chain=inputs["target_chain"],
        hotspots=inputs.get("hotspot_residues") or [],
        binder_max_aa=_binder_max, num_designs=_num,
    )

    data = dict(form)
    data["target_pdb"] = (io.BytesIO(pdb), "ab.pdb")
    with patch("blueprints.tools.load_user_context", return_value=_ctx()):
        body = client.post(
            f"/tools/{slug}/preflight", data=data,
            content_type="multipart/form-data",
        ).get_json()

    if not gate.ok:
        return  # the gate refuses too; panel and gate agree.

    assert body["ok"] is True, (
        f"{slug} hotspots={hotspots!r}: the gate says READY but the panel "
        f"disabled Run: {body.get('reason')!r}"
    )
    # NOT an equality assertion, and the difference is the point. On a
    # multi-chain target the adapters attribute a BARE hotspot to the first
    # chain (parse_hotspot_residues("5,7", ["A","B"]) -> ["A5","A7"]) while
    # the panel keeps it unattributed, so "5" can survive here and be dropped
    # by the gate. That is the panel being more permissive, which is the
    # direction it is allowed to be wrong in; demanding equality would make
    # this test fail for correct behaviour.
    assert not (
        set(map(str, body["hotspots"]["dropped"]))
        - set(map(str, gate.hotspot_status["dropped"]))
    ), (
        f"{slug} hotspots={hotspots!r}: panel dropped "
        f"{body['hotspots']['dropped']!r}, more than the gate's "
        f"{gate.hotspot_status['dropped']!r}"
    )


@pytest.mark.parametrize("slug", _GATE_SLUGS)
def test_the_panel_round_trips_the_chain_prefix_into_the_gate(client, slug):
    """When the typed field is ALREADY chain-prefixed, panel and gate see the
    same value, prefix and all.

    Flattening "A5" to 5 in the panel passes the never-stricter invariant
    above — a bare number is checked against the union, so it survives at
    least as often — while scoring a different run than the one the Run
    button launches, and on a homodimer a different protomer.
    """
    import importlib

    _login(client)
    mod = importlib.import_module(f"tools.{slug}")
    form = dict(_PANEL_HOTSPOT_FORMS[slug])
    form.update({"target_chain": "A,B", "hotspot_residues": "A5,B7"})
    inputs, err = mod.validate(dict(form), {})
    if err is not None:
        pytest.skip(f"{slug} rejects the prefixed form: {err}")

    pdb = _pdb({"A": list(range(1, 121)), "B": list(range(1, 121))})
    from shared.pdb_intake import _parse_preflight_size_params
    from shared.pdb_preflight import preflight_for_tool
    _binder_max, _num = _parse_preflight_size_params(inputs)
    gate = preflight_for_tool(
        slug, pdb, target_chain=inputs["target_chain"],
        hotspots=inputs.get("hotspot_residues") or [],
        binder_max_aa=_binder_max, num_designs=_num,
    )
    if not gate.ok:
        pytest.skip(f"{slug}: gate refuses this target ({gate.reason})")

    data = dict(form)
    data["target_pdb"] = (io.BytesIO(pdb), "ab.pdb")
    with patch("blueprints.tools.load_user_context", return_value=_ctx()):
        body = client.post(
            f"/tools/{slug}/preflight", data=data,
            content_type="multipart/form-data",
        ).get_json()

    assert body["hotspots"]["surviving"] == gate.hotspot_status["surviving"], (
        f"{slug}: panel forwarded {body['hotspots']['surviving']!r}, gate saw "
        f"{gate.hotspot_status['surviving']!r} — the prefix must round-trip"
    )
    assert body["hotspots"]["surviving"] == ["A5", "B7"]


@pytest.mark.parametrize("slug", sorted(_PANEL_HOTSPOT_FORMS))
def test_what_each_adapter_does_with_a_chain_prefixed_hotspot(slug):
    """The landscape the panel has to live with, pinned so it cannot shift
    silently underneath it.

    Four behaviours, not two, which is why a single "parse it like the
    adapters do" rule kept failing:
      - the four binder tools accept the prefixed form and EMIT it
      - proteina accepts it but emits bare ints, carrying the prefixed form
        separately under hotspot_spec
      - rfantibody and boltz2 reject it outright
      - rfd4 never reaches the question: it refuses the two-chain TARGET
        first, so its prefix behaviour is asserted on one chain instead

    proteina's split is safe because nothing range-checks the bare copy any
    more: the four money gates read `shared.pdb_preflight.shipped_hotspots`,
    which prefers `hotspot_spec`. The panel must keep reading the pair, not
    the bare key alone.
    """
    import importlib

    mod = importlib.import_module(f"tools.{slug}")
    form = dict(_PANEL_HOTSPOT_FORMS[slug])
    form.update({"target_chain": "A B", "hotspot_residues": "A5,B7"})
    inputs, err = mod.validate(form, {})

    # THESE REFUSE THE TARGET, NOT THE PREFIX, and the difference is why they
    # cannot join the reject branch below: both are single-chain by
    # construction, so a two-chain form never gets as far as the hotspot
    # field. rfd4: tools/rfd4/__init__.py::validate, mirroring
    # tools/rfd4/run_pipeline.py::resolve_target_chain. germinal:
    # tools/germinal/__init__.py::validate, because upstream's multi-chain
    # path scores the wrong interface in silence rather than failing (the
    # three hardcodings are listed at tests/test_pdb_preflight.py's
    # _SINGLE_CHAIN_TOOLS). Asserted on the refusal's own wording so that
    # either tool going multi-chain lands here rather than passing by falling
    # into a wider branch.
    #
    # They differ in what they emit once the target is single-chain, so each
    # pins its own: rfd4 KEEPS the prefix because its container prepends
    # nothing, germinal STRIPS it to bare ints. That split is the whole reason
    # this test reads the emission rather than just the error.
    SINGLE_CHAIN_PREFIX_STRIPPERS = {"germinal": [5]}
    SINGLE_CHAIN_PREFIX_KEEPERS = {"rfd4": ["A5"], "mosaic": ["A5"]}
    if slug in SINGLE_CHAIN_PREFIX_KEEPERS or slug in SINGLE_CHAIN_PREFIX_STRIPPERS:
        assert err is not None and "one target chain" in err, (
            f"{slug} accepted a two-chain target: err={err!r}"
        )
        form.update({"target_chain": "A", "hotspot_residues": "A5"})
        inputs, err = mod.validate(form, {})
        assert err is None, f"{slug} rejected its own single chain: {err}"
        expected = {**SINGLE_CHAIN_PREFIX_KEEPERS,
                    **SINGLE_CHAIN_PREFIX_STRIPPERS}[slug]
        assert inputs.get("hotspot_residues") == expected, (
            f"{slug} emitted {inputs.get('hotspot_residues')!r} for a "
            f"prefixed single-chain field, expected {expected!r}"
        )
        return

    if slug in {"rfantibody", "boltz2"}:
        assert err is not None, (
            f"{slug} now accepts chain-prefixed hotspots; the panel assumes "
            f"it does not"
        )
        return

    assert err is None, f"{slug}: {err}"
    emitted = inputs.get("hotspot_residues") or []
    if slug == "proteina":
        assert emitted == [5, 7], emitted
        assert inputs.get("hotspot_spec") == ["A5", "B7"], (
            "proteina moved the prefixed form off hotspot_spec"
        )
    else:
        assert emitted == ["A5", "B7"], f"{slug} emitted {emitted!r}"


def test_the_contig_chains_replace_the_typed_chain_rather_than_joining_it(client):
    """REPLACE, not union — and the fixture has to be able to tell them apart.

    test_the_panel_does_not_block_proteinas_own_multichain_flow uses
    target_chain="A" with a contig that already names A, so both rules produce
    {A, C} and re-introducing the union passes it. Here the typed chain is
    proteina's shipped default "A" and the structure does not contain an A at
    all — which is the real shape of the bug, since the form tells the user to
    leave that field alone and name their chains in the contig.

    Under the union the panel reported:

        "Target chain 'A,H,L' isn't in this PDB. Found chain(s): H, L."

    naming H and L as absent in the same sentence that lists them as present,
    over a chain set the user never typed. proteina's own validate() replaces
    (tools/proteina/__init__.py::validate), so unioning also put the panel and
    the gate on different chain sets.
    """
    _login(client)
    pdb = _pdb({"H": list(range(1, 61)), "L": list(range(1, 61))})
    body = _post_preflight(
        client, target_chain="A", target_input="H1-60,L1-60",
        hotspot_residues="H20", target_pdb=(io.BytesIO(pdb), "hl.pdb"),
    ).get_json()

    assert body["target_chain"] == "H L", body["target_chain"]
    assert "A" not in body["target_chain"].split(), (
        f"the untyped default leaked into the chain set: "
        f"{body['target_chain']!r}"
    )
    reason = body.get("reason") or ""
    assert "isn't in this PDB" not in reason, reason

    # And the adapter agrees, which is the whole point of replacing.
    from tools import proteina as proteina_mod
    inputs, err = proteina_mod.validate({
        "preset": "protein_binder", "_has_custom_target": "1",
        "target_chain": "A", "target_input": "H1-60,L1-60",
        "hotspot_residues": "H20",
        "binder_length_min": "55", "binder_length_max": "65",
        "num_designs": "2",
    }, {})
    assert err is None, err
    assert inputs["target_chain"] == "H L", inputs["target_chain"]


# ---------------------------------------------------------------------------
# A .cif upload, which nothing in this repo had ever sent through the web tier
# ---------------------------------------------------------------------------
#
# tool_preflight converted CIF -> PDB and THEN called inspect_pdb_bytes with
# the ORIGINAL `.cif` filename. inspect_pdb_bytes picks its parser off the
# extension (shared/pdb_inspect.py), so MMCIFParser was handed PDB text and
# raised on the first token. Every CIF upload, on all eight forms that mount
# the panel, came back:
#
#     Could not parse the uploaded file as mmCIF. Error: ValueError.
#
# while tool_submit -- which inspects raw and converts after -- accepted the
# same bytes and ran the job. The panel refused targets the gate was happy to
# run, and the run went ahead anyway because of the button defect below.
#
# PREFLIGHT_TOOLS, not the forms that mount the panel, and the two sets are
# no longer even the same size: iggm mounts the panel and is not in
# PREFLIGHT_TOOLS, so the route answers READY before it ever reads the upload
# (proved by test_iggm_mounts_the_panel_and_inspects_nothing rather than
# asserted here), while rfd4 is in PREFLIGHT_TOOLS and mounts no form yet --
# this route is reachable for it, its rendered form is step 7's. So the
# membership is read off PREFLIGHT_TOOLS and neither count is restated.
#
# Nothing caught it because no test fed a `.cif` through a TOOLS route --
# scout has its own upload path and does, via _cif_two_chains in
# tests/test_scout_chain_scoped_results.py -- named rather than given a line
# number, because the line moved within hours of this being written -- and
# tests/test_pdb_inspect.py never passes `filename=`
# at all, so the is_cif branch it selects on was unexercised in both
# directions.

def _as_cif(pdb: bytes) -> bytes:
    """The same structure, re-expressed as real mmCIF.

    Round-tripped through Biopython rather than hand-written, so these bytes
    are by construction what MMCIFParser accepts and the two uploads below
    differ in container format and in nothing else. A hand-rolled fixture
    could drift into something only one of the two parsers likes, which is the
    failure mode this whole section is about.
    """
    from Bio.PDB import MMCIFIO, PDBParser

    structure = PDBParser(QUIET=True).get_structure(
        "t", io.StringIO(pdb.decode())
    )
    out = io.StringIO()
    writer = MMCIFIO()
    writer.set_structure(structure)
    writer.save(out)
    return out.getvalue().encode()


# Small enough to sit inside every tool's cap, so neither upload is refused
# for its size and the comparison below is about the container format alone.
_CIF_TWIN_CHAIN_A_AA = 40
_CIF_TWIN_PDB = _pdb({
    "A": list(range(1, _CIF_TWIN_CHAIN_A_AA + 1)),
    "B": list(range(1, 41)),
})


def _preflight_upload(
    client, slug, data_bytes, filename, *, expect_status=200, **extra
):
    data = {"target_chain": "A", "hotspot_residues": ""}
    data.update(extra)
    data["target_pdb"] = (io.BytesIO(data_bytes), filename)
    with patch("blueprints.tools.load_user_context", return_value=_ctx()):
        resp = client.post(
            f"/tools/{slug}/preflight", data=data,
            content_type="multipart/form-data",
        )
    assert resp.status_code == expect_status, (
        f"{slug} {filename}: {resp.status_code}"
    )
    if expect_status != 200:
        # A refusal renders 404.html or coming_soon.html, and get_json()
        # raises UnsupportedMediaType on HTML. A caller that asked for a
        # non-200 is asserting the status, not reading a verdict.
        return None
    return resp.get_json()


# WHAT THE ROUTE ACTUALLY INSPECTS, not what renders the panel. iggm mounts
# the panel and is not in PREFLIGHT_TOOLS, so tool_preflight returns an
# unconditional {"kind": "ready"} before it ever reads the upload -- its panel
# inspects nothing at all. Parametrizing over the panel forms added one case
# that compared "ready" with "ready" about a file nothing had opened, and it
# was the one case that passed with the fix reverted. The exclusion is proved
# rather than asserted, two tests down.
from shared.pdb_preflight import PREFLIGHT_TOOLS as _CIF_SLUGS


# pytest turns an EMPTY parametrize into one silent skip and a green suite, so
# the set is asserted non-empty rather than trusted. A LOWER BOUND, not the
# exact size: the literal 7 here was the one thing that went red when rfd4
# joined TOOL_RULES (PREFLIGHT_TOOLS derives from BINDER_DESIGN_TOOLS, which
# derives from it), and it failed at import, so the whole module stopped
# collecting over a count that proves nothing the emptiness check does not.
assert len(_CIF_SLUGS) >= 7, sorted(_CIF_SLUGS)


@pytest.mark.parametrize("slug", sorted(_CIF_SLUGS))
def test_a_cif_upload_gets_the_same_verdict_as_its_own_pdb_twin(client, slug):
    """THE BUG, on every form whose panel reads the upload.

    Compared against the PDB twin rather than asserted to be READY, because
    the per-tool rules differ -- some of these refuse a two-chain target, some
    want hotspots -- and none of that is the subject. Whatever a tool decides
    about this structure it must decide identically whichever container the
    same coordinates arrive in.

    ONE REAL EXCEPTION, and the fixture avoids it deliberately. The
    AlphaFold swap offer comes from DBREF records, which Biopython's
    PDBIO does not emit, so a PDB carrying DBREF can return
    ready_with_fallback where its converted CIF twin returns ready.
    Measured: extract_uniprot_map finds P25779 in the PDB and {} in the
    round trip. That is pre-existing -- an mmCIF never carried a DBREF to
    lose -- and it applies equally to the submit gate, so panel and gate
    still agree. _pdb() emits no DBREF, so it cannot reach this test. If
    you add one to the fixture, expect this to fail and fix the offer,
    not the assertion.

    TWO LEGS, and they fail for different reasons. Dropping either one leaves
    a shipped defect green:

      * the parse refusal is absent -- the reported symptom.
      * the residue COUNT matches -- the reorder going the WRONG way.
        shared/pdb_preflight.py has no CIF handling at all: it scans raw
        ATOM/HETATM columns. MEASURED, and the guess most people make is
        wrong: nothing raises out of the route and nothing passes either.
        Every tool refuses with a sentence blaming the user's file --
        "Couldn't pre-flight your upload (IndexError)" for six of them,
        "Antigen chain 'A' has no protein residues" for boltz2 -- and all
        of them size the target at 0. The count is the one thing they
        share, so the count is what this asserts.
    """
    _login(client)

    # A slug with no adapter in the registry has no route to compare two
    # verdicts on, and that is the contract rather than an exemption:
    # _require_tool reads tool_base.get(slug) first and 404s a None
    # (_require_tool's first arm). rfd4 is the first slug to reach here that
    # way -- it has a TOOL_RULES envelope and a _PREVIEW_FN entry, so
    # PREFLIGHT_TOOLS carries it, while register(adapter) waits for its
    # templates and registry copy.
    #
    # ASSERTED, NOT SKIPPED, and not excluded from _CIF_SLUGS by name: a skip
    # reads green whatever the route does, a by-name exclusion silently
    # outlives the deferral, and this branch stops being taken the moment
    # registration lands, with no edit here. The 404 does not by itself prove
    # WHICH gate refused -- both arms of _require_tool return 404 -- so the
    # registry is read directly above it.
    from tools.base import get as _registered_adapter

    if _registered_adapter(slug) is None:
        _preflight_upload(
            client, slug, _CIF_TWIN_PDB, "twin.pdb", expect_status=404,
        )
        return

    pdb_body = _preflight_upload(client, slug, _CIF_TWIN_PDB, "twin.pdb")
    cif_body = _preflight_upload(
        client, slug, _as_cif(_CIF_TWIN_PDB), "twin.cif",
    )

    assert "Could not parse" not in (cif_body.get("reason") or ""), (
        f"{slug}: a valid mmCIF was refused as unparseable — {cif_body!r}"
    )
    assert cif_body["kind"] == pdb_body["kind"], (
        f"{slug}: same coordinates, different verdict. "
        f"cif={cif_body['kind']!r} pdb={pdb_body['kind']!r} "
        f"cif_reason={cif_body.get('reason')!r}"
    )

    counted = cif_body.get("residues_kept_on_target_chain")
    expected = pdb_body.get("residues_kept_on_target_chain")
    assert counted == expected, (
        f"{slug}: cif sized {counted!r}, pdb sized {expected!r}"
    )


# boltz2 has no TOOL_RULES entry, so preflight_for_tool hands it the
# defensive no-op READY with an empty CleanupSummary: its count is 0 on BOTH
# containers -- equal, and equally uninformative. Its parameter still earns
# its place on the parse-refusal leg, which it did fail before the fix, but
# it is the weakest of the seven. So the count leg gets its own test below,
# with a real number in it, on a tool that counts. Do not read the
# parametrized test alone as covering the ordering.
def test_the_cif_target_is_sized_at_its_real_residue_count(client):
    """The wrong-side reorder, pinned to a literal.

    shared/pdb_preflight.py has no CIF handling: it scans raw ATOM/HETATM
    columns (:1178, :1295, :1940) and states the assumption in its docstring
    at :414.

    Handed mmCIF, rfdiffusion surfaces "Couldn't pre-flight your upload
    (IndexError). The file may be malformed." -- a refusal that blames the
    file for the route's own mistake -- and sizes the target at 0. boltz2
    says something different and equally wrong for the same reason. Since
    EVERY tool refuses, no test can catch the wrong order from the verdict
    alone; the count is the symptom they share, and this is the only leg
    that states the RIGHT number rather than merely a different one.
    """
    _login(client)
    body = _preflight_upload(
        client, "rfdiffusion", _as_cif(_CIF_TWIN_PDB), "twin.cif",
    )
    assert body["residues_kept_on_target_chain"] == _CIF_TWIN_CHAIN_A_AA, (
        f"chain A of the twin is {_CIF_TWIN_CHAIN_A_AA} residues; the CIF "
        f"upload was sized at {body['residues_kept_on_target_chain']!r}"
    )


def test_the_route_inspects_what_it_holds_and_converts_before_the_gate(client):
    """THE ORDER ITSELF, pinned in both directions.

    The test above proves the outcome; this one proves the mechanism, so a
    future edit that restores the inversion fails here by name instead of
    somewhere downstream.

      inspect_pdb_bytes  <- the RAW upload, under the name it arrived with.
                            Inverting this is the shipped bug: a `.cif` name
                            over PDB bytes selects MMCIFParser.
      preflight_for_tool <- the CONVERTED bytes. Inverting THIS trades the
                            loud wrong error for a silent one.
    """
    import blueprints.tools as bp

    _login(client)
    cif = _as_cif(_CIF_TWIN_PDB)
    order: list = []
    seen: dict = {}

    real_inspect = bp.inspect_pdb_bytes
    real_convert = bp.convert_cif_to_pdb_bytes
    real_gate = bp.preflight_for_tool

    def inspect(data, filename=""):
        order.append("inspect")
        seen["inspect"] = (data, filename)
        return real_inspect(data, filename=filename)

    def convert(data, filename="input.cif"):
        order.append("convert")
        seen["convert"] = (data, filename)
        return real_convert(data, filename)

    def gate(slug, pdb_bytes, **kw):
        order.append("gate")
        seen["gate"] = pdb_bytes
        return real_gate(slug, pdb_bytes, **kw)

    with patch.object(bp, "inspect_pdb_bytes", inspect), \
            patch.object(bp, "convert_cif_to_pdb_bytes", convert), \
            patch.object(bp, "preflight_for_tool", gate):
        body = _preflight_upload(client, "rfdiffusion", cif, "twin.cif")

    assert order == ["inspect", "convert", "gate"], (
        f"expected inspect -> convert -> gate, got {order!r}. "
        f"verdict was {body.get('reason')!r}"
    )

    inspected_bytes, inspected_name = seen["inspect"]
    assert inspected_bytes == cif, (
        "inspect_pdb_bytes was handed converted bytes; it selects its parser "
        "off the filename, so this is the shipped defect returning."
    )
    assert inspected_name.endswith(".cif"), inspected_name

    assert seen["convert"][0] == cif
    assert seen["gate"] != cif, (
        "preflight_for_tool was handed raw mmCIF. It scans ATOM/HETATM "
        "columns and will size the target at zero without raising."
    )
    assert b"ATOM  " in seen["gate"], seen["gate"][:120]


# ---------------------------------------------------------------------------
# One button, two scripts
# ---------------------------------------------------------------------------
#
# preflight.js takes #tool-submit-btn; templates/wallet/_partials.html takes
# the same element via button[type="submit"]:not([data-gate-button]). Both
# assigned `.disabled` outright, with no shared state, so the later response
# won. Uploading a file fires both: a FAILING preflight is the fastest answer
# the route can give, so it disabled the button and the 250ms-debounced wallet
# estimate then re-enabled it -- a red refusal above a live Submit button.
# It broke the other way too, a ready verdict clearing a wallet hard block.
#
# Each side now owns one dataset flag and both recompute from the union. The
# pairing checks below read the source so they run even without Node.js.
#
# HOW FAR THE COMMENT STRIPPING ACTUALLY GOES, because the first version of
# this section overclaimed it. `_lex` is defeated by a REGEX LITERAL and
# preflight.js has several inside escapeHtml, so nothing after them is
# stripped -- `_SLASHES` is non-empty, which is the lexer's own documented
# tell. The assertions below therefore never search a whole file for a name.
# They read the right-hand side of each `submitBtn.disabled =` assignment,
# which in both files sits well before the first regex literal, and they
# compare extracted IDENTIFIERS rather than substrings.

_WALLET_PATH = _ROOT / "templates" / "wallet" / "_partials.html"
_WALLET_SOURCE = _WALLET_PATH.read_text(encoding="utf-8")
# One block, asserted rather than assumed: rindex would silently pick the
# last of several and quietly stop covering the rest.
assert _WALLET_SOURCE.count("<script>") == 1, "wallet partial gained a script"
_WALLET_JS, _WALLET_SLASHES = _lex(
    _WALLET_SOURCE[
        _WALLET_SOURCE.index("<script>"):_WALLET_SOURCE.index("</script>")
    ]
)

_DISABLED_RHS = re.compile(r"submitBtn\.disabled\s*=\s*([^;]+);")
_DATASET_FLAG = re.compile(r"dataset\.([A-Za-z_][A-Za-z0-9_]*)")
_DATASET_WRITTEN = re.compile(
    r"dataset\.([A-Za-z_][A-Za-z0-9_]*)\s*=|"
    r"delete\s+\w+\.dataset\.([A-Za-z_][A-Za-z0-9_]*)"
)

# The pairing, named once. Compared by set EQUALITY, never containment:
# "blockWallet" is a substring of "blockWalletV2", so a containment test let
# a one-sided rename through with the whole suite green -- which is exactly
# the failure these guards exist to stop, and it was found in review.
_GATE_FLAGS = frozenset({"blockPreflight", "blockWallet"})


def _flags_each_disabled_write_reads(source: str) -> list:
    """One set of dataset identifiers per `submitBtn.disabled =` in src."""
    return [
        set(_DATASET_FLAG.findall(rhs))
        for rhs in _DISABLED_RHS.findall(source)
    ]


@pytest.mark.parametrize("label", [
    "static/js/preflight.js",
    "templates/wallet/_partials.html",
])
def test_neither_writer_of_the_submit_button_ignores_the_other(label):
    """Every assignment, not just the one each file is 'about'.

    Asserting that the two flag names merely APPEAR in a file would pass on a
    file that names them in one branch and clobbers the button in another, so
    this reads the right-hand side of each assignment and requires both.
    """
    source = _JS if label.endswith("preflight.js") else _WALLET_JS
    per_write = _flags_each_disabled_write_reads(source)
    assert per_write, (
        f"{label} no longer assigns submitBtn.disabled at all. If the "
        f"button moved, move this guard with it rather than deleting it."
    )
    for flags in per_write:
        assert flags == set(_GATE_FLAGS), (
            f"{label} has a submitBtn.disabled assignment reading "
            f"{sorted(flags)}, not {sorted(_GATE_FLAGS)}. Two scripts own "
            f"this button; an assignment that ignores the other one's flag "
            f"silently clears its refusal."
        )


def test_the_wallet_hidden_branch_still_keys_off_the_wallet_alone():
    """The counterpart, and it is a real trap.

    `blocked` in _partials.html feeds BOTH the disabled write and the
    show/hide of the top-up gate. Folding the preflight flag into `blocked` to
    satisfy the guard above would make an unparseable PDB hide the Submit
    button and show a top-up prompt to someone whose wallet is fine.
    """
    assert "var blocked = ceiling || hard;" in _WALLET_JS
    assert "if (insufficient && !blocked)" in _WALLET_JS


def test_both_files_agree_on_the_two_attribute_names():
    """A rename on ONE side leaves both scripts running and the pairing dead.

    Two assertions, because a rename lands on one of two halves and they
    fail differently. Renaming what preflight.js READS makes the two files
    disagree. Renaming what _partials.html WRITES leaves them agreeing about
    a flag nothing sets. A containment test caught neither: both renames
    kept the whole suite green when this was written with `in`.
    """
    js_reads = set().union(*_flags_each_disabled_write_reads(_JS))
    wallet_reads = set().union(*_flags_each_disabled_write_reads(_WALLET_JS))
    assert js_reads == wallet_reads, (
        f"the two writers no longer read the same flags: preflight.js "
        f"{sorted(js_reads)} vs _partials.html {sorted(wallet_reads)}"
    )

    written = set()
    for src in (_JS, _WALLET_JS):
        for a, b in _DATASET_WRITTEN.findall(src):
            written.add(a or b)
    orphans = js_reads - written
    assert not orphans, (
        f"the submit gate reads {sorted(orphans)}, which neither file ever "
        f"sets or deletes -- so that half of the pairing is dead and the "
        f"refusal it was carrying is silently gone."
    )

def test_iggm_mounts_the_panel_and_inspects_nothing(client):
    """Why the CIF test runs over PREFLIGHT_TOOLS and not over the eight
    forms that render the panel.

    Stated as behaviour rather than as set membership, because the reason
    the iggm parameter was vacuous is that the route returns before it
    opens the file -- and only a file the route WOULD refuse can show
    that. If iggm ever joins PREFLIGHT_TOOLS this fails, which is the
    signal to add it to _CIF_SLUGS rather than to delete this.
    """
    assert 'iggm' in _PANEL_TOOLS, 'iggm stopped mounting the panel'
    assert 'iggm' not in _CIF_SLUGS

    _login(client)
    body = _preflight_upload(
        client, 'iggm', b'this is not a structure file at all', 'x.pdb',
    )
    assert body['kind'] == 'ready', (
        'iggm now reads the upload, so it belongs in the CIF test above: '
        f'{body!r}'
    )


# ---------------------------------------------------------------------------
# Three ways the union could wedge Run, all found in review, none in the wild
# ---------------------------------------------------------------------------
#
# Making the two writers respect each other removed an accidental safety net:
# the wallet estimate used to overwrite `disabled` unconditionally every 250ms,
# so ANY stuck refusal cleared itself within a beat. Three paths relied on that
# without anyone knowing, and each now needs its own answer. All three were
# deletable with this file still green until these tests existed.


def test_a_superseded_preflight_response_cannot_decide_the_button():
    """Attach the wrong file, notice, attach the right one: two requests are
    in flight and nothing cancels the first. If the slow one lands last its
    stale needs_fix disables Run for a file that is no longer attached.

    BOTH branches must drop a superseded response. Guarding only the success
    path leaves the catch free to re-enable the button for a request the user
    has already replaced."""
    checks = _JS.count("mine !== preflightSeq")
    assert checks >= 2, (
        f"preflight.js compares the response sequence {checks} time(s); the "
        f"resolve AND the reject branch of postPreflight both need it."
    )
    assert "const mine = ++preflightSeq;" in _JS, (
        "postPreflight no longer takes a sequence number, so 'superseded' "
        "cannot mean anything."
    )


def test_a_verdict_of_no_known_kind_leaves_run_usable():
    """`renderVerdict` builds html only for the kinds it knows. A body of any
    other shape leaves it empty -- and that is reachable without touching the
    network catch, because tool_preflight answers an unknown OR DISABLED tool
    with ({"error": "Unknown tool"}, 404), which fetch does not reject and
    r.json() parses. Blanking the panel over a button showLoading() has
    already disabled is the wedge."""
    assert "if (!html) {" in _JS, (
        "renderVerdict no longer handles a verdict of no known kind; an "
        "unrecognised body blanks the panel and leaves Run dead."
    )
    assert _JS.count("renderUnavailable()") >= 2, (
        "renderUnavailable should be reached from BOTH the network catch and "
        "the unknown-kind branch."
    )
    # It must ENABLE. A fallback that disables is the defect with nicer copy.
    # The whole function, bounded by the next top-level declaration rather
    # than by a brace count -- this file lexes JavaScript, it does not parse it.
    fallback = _JS.split("function renderUnavailable", 1)[1]
    fallback = fallback.split("  function ", 1)[0]
    assert "setSubmitEnabled(true)" in fallback, (
        "renderUnavailable must re-enable Run: the server-side gate in "
        "tool_submit is the authority, and a panel that cannot judge must "
        "not be what stops someone submitting."
    )


def test_the_server_s_own_refusal_is_seeded_into_the_union():
    """THE THIRD REFUSAL, and it has no script behind it.

    After a POST whose preflight failed, the form templates re-render with the
    button already `disabled`. Neither flag is set, so the wallet's first
    estimate computes false || false and re-enables a button the SERVER
    refused -- and clears only the property, leaving the server's
    aria-disabled="true" behind on a live control.

    Seeded in the wallet partial rather than preflight.js because that script
    is inline and runs at parse time while preflight.js is deferred: it is the
    last moment the button's `disabled` is still exactly what the server sent.
    """
    written_here = set()
    for a, b in _DATASET_WRITTEN.findall(_WALLET_JS):
        written_here.add(a or b)
    assert "blockPreflight" in written_here, (
        "_partials.html no longer seeds blockPreflight, so the first wallet "
        "estimate silently clears a server-rendered refusal."
    )
    assert "if (submitBtn && submitBtn.disabled)" in _WALLET_JS, (
        "the seed must read the button's own initial disabled state; anything "
        "else is guessing at why the server refused."
    )

    # And the property alone is not enough. The server emits
    # aria-disabled="true" beside disabled, so a writer that clears one
    # without the other leaves assistive tech announcing a live button as
    # disabled -- which is how this defect reached a screen reader.
    assert "aria-disabled" in _WALLET_JS, (
        "_partials.html writes .disabled without mirroring aria-disabled"
    )


@pytest.mark.parametrize("slug", sorted(_PANEL_TOOLS))
def test_every_panel_form_really_does_render_that_refusal(slug):
    """The seed above is only worth having if the templates produce what it
    reads. Asserted per form so a new tool that forgets the conditional shows
    up here rather than as a button that re-enables itself."""
    src = (_ROOT / "templates" / "tools" / f"{slug}_form.html").read_text(
        encoding="utf-8",
    )
    assert "preflight_verdict and not preflight_verdict.ok" in src, (
        f"{slug}_form.html no longer disables the button on a failed "
        f"submit-time verdict."
    )


def test_the_panel_judges_one_container_not_the_campaign_total(client):
    """A count above the container ceiling is not a run anyone can submit.

    Above ``single_container_ceiling`` the form re-points at the campaign
    chunker (``templates/tools/_campaign_reroute.html``) and
    ``_single_container_refusal`` rejects a larger single job, and the campaign
    route judges the ceiling PER CHUNK (``plan.designs_for_chunk(0)``). So
    judging the form total here refused runs the campaign route funds:
    bindcraft at 115 aa / 100 designs is 15.6 h as one job and greys out Run,
    while the six-design chunk it actually becomes is accepted. The panel began
    posting the count at all in the same change set that added the ceiling, so
    this is the first release where the total could reach the route.
    """
    from shared import compute_campaigns as cc
    from shared.pdb_preflight import _check_size_envelope
    from shared.pdb_preflight_rules import TOOL_RULES

    rules = TOOL_RULES["bindcraft"]
    ceiling = cc.single_container_ceiling("bindcraft")
    # The premise: the two counts really do straddle the ceiling at this size,
    # so a route that judged the total would answer differently. Without this
    # the assertion below could pass on a tool that has no ceiling at all.
    assert _check_size_envelope(
        rules, 115, binder_max_aa=None, num_designs=100,
    ).over_runtime_ceiling
    assert not _check_size_envelope(
        rules, 115, binder_max_aa=None, num_designs=ceiling,
    ).over_runtime_ceiling

    _login(client)
    body = _preflight_upload(
        client, "bindcraft", _pdb({"A": list(range(1, 116))}), "t.pdb",
        num_designs="100", hotspot_residues="A40,A42",
    )
    assert body["ok"] is True, (
        "the panel refused a 100-design bindcraft request, which is not a "
        f"single job at all -- it runs as {ceiling}-design chunks: "
        f"{body.get('reason')!r}"
    )
    env = body["size_envelope"]
    assert not env["over_runtime_ceiling"]
    assert env["runtime_basis"] == f"{ceiling} designs", env["runtime_basis"]


# ---------------------------------------------------------------------------
# HTML escaping in renderVerdict and capPhrase
# ---------------------------------------------------------------------------

def test_render_verdict_and_cap_phrase_escape_interpolated_fields():
    """Every hotspot, residue count, and cap figure interpolated into innerHTML
    must pass through ``escapeHtml`` in both arms of ``renderVerdict`` and in
    ``capPhrase`` (post PR #583 primary-hotspot parity fix)."""
    ready_arm = _ready_branch()
    assert 'v.hotspots.surviving.map(escapeHtml).join(", ")' in ready_arm
    assert "v.hotspots.surviving.join(" not in _JS
    assert not re.search(
        r"\$\{\s*v\.hotspots\.surviving(?!\.map\(\s*escapeHtml\s*\))",
        ready_arm,
    )
    for expr in (
        "env.residue_count",
        "v.residues_kept_on_target_chain",
        "env2.residue_count",
    ):
        assert f"escapeHtml({expr})" in ready_arm, expr
        assert not re.search(rf"\$\{{\s*{re.escape(expr)}\b", ready_arm), expr

    fail_start = _JS.index('} else if (v.kind === "needs_fix")')
    fail_end = _JS.index("if (!html) {", fail_start)
    fail_arm = _JS[fail_start:fail_end]
    assert "escapeHtml(envFail.residue_count)" in fail_arm
    assert not re.search(r"\$\{\s*envFail\.residue_count\b", fail_arm)
    assert "capPhrase(envFail)" in fail_arm

    # Slice capPhrase from _JS_SOURCE before lexing so the regex literals in
    # escapeHtml (which sits above capPhrase) cannot desync _lex.
    cap_start = _JS_SOURCE.index("function capPhrase(")
    cap_end = _JS_SOURCE.index("function maxBinderLen(", cap_start)
    cap_code, cap_slashes = _lex(_JS_SOURCE[cap_start:cap_end])
    assert cap_slashes == [], f"unexpected slashes in capPhrase: {cap_slashes}"
    for expr in (
        "env.runtime_cap_target_aa",
        "env.hard_cap_target_aa",
        "env.combined_aa",
        "env.hard_cap_combined_aa",
        "env.contrastive_max_complex_aa",
        "env.contrastive_hard_cap_complex_aa",
        "env.contrastive_total_aa",
        "env.contrastive_hard_cap_total_aa",
    ):
        assert re.search(rf"\bescapeHtml\(\s*{re.escape(expr)}\s*\)", cap_code), expr
        assert not re.search(rf"\$\{{\s*{re.escape(expr)}\b", cap_code), expr
    assert re.search(
        r'\bescapeHtml\(\s*env\.runtime_basis\s*\|\|\s*""\s*\)', cap_code
    )


def test_render_verdict_escapes_xss_payloads_under_node():
    """Execute the shipped static/js/preflight.js under Node.js with XSS
    payloads in hotspots, counts, and caps, plus normal numeric/string parity."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    script = r"""
"use strict";
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const jsPath = process.argv[1];
const source = fs.readFileSync(jsPath, "utf8");

async function runVerdict(verdict) {
  const listeners = {};
  const fileInput = {
    files: [{ name: "t.pdb" }],
    value: "",
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatchEvent() {},
  };
  const reuseInput = { type: "hidden", name: "reuse_pdb_token", value: "" };
  const submitBtn = {
    dataset: {},
    disabled: false,
    setAttribute() {},
  };
  const form = {
    querySelector(sel) {
      if (sel === 'input[type="file"][name="target_pdb"]') return fileInput;
      if (sel === 'input[name="reuse_pdb_token"]') return reuseInput;
      return null;
    },
    querySelectorAll() { return []; },
    appendChild() {},
  };
  const panel = {
    dataset: { tool: "mosaic" },
    className: "",
    innerHTML: "",
    textContent: "",
    closest(sel) { return sel === "form" ? form : null; },
    setAttribute() {},
    querySelectorAll() { return []; },
  };
  class FakeFormData { append() {} set() {} }
  const sandbox = {
    console,
    FormData: FakeFormData,
    Event: class { constructor(t) { this.type = t; } },
    setTimeout,
    clearTimeout,
    encodeURIComponent,
    document: {
      getElementById(id) {
        if (id === "preflight-panel") return panel;
        if (id === "tool-submit-btn") return submitBtn;
        return null;
      },
      createElement() { return { type: "", name: "", value: "" }; },
    },
    fetch() {
      return Promise.resolve({ json: () => Promise.resolve(verdict) });
    },
  };
  vm.runInNewContext(source, sandbox, { filename: jsPath });
  listeners.change[0]();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  return panel.innerHTML.replace(/\s+/g, " ").trim();
}

(async () => {
  // Primary + counter-target hotspots with XSS payloads
  const h = await runVerdict({
    kind: "ready",
    ok: true,
    source_label: "t.pdb",
    target_chain: "A",
    residues_kept_on_target_chain: 120,
    hotspots: { surviving: ["A:<img src=x>", 'B:"\'&<script>alert(1)</script>'] },
    counter_target: {
      source_label: "c.pdb",
      chain: "B",
      residue_count: 80,
      hotspots: { surviving: ["B:<svg onload=alert(1)>"] },
    },
    size_envelope: { residue_count: 120, hard_cap_target_aa: 500, over_soft_warn: false },
    cleanup_items: [],
  });
  for (const bad of ["<img", "<script", "<svg"]) assert.ok(!h.includes(bad), h);
  assert.ok(
    h.includes(
      "Hotspots A:&lt;img src=x&gt;, B:&quot;&#39;&amp;&lt;script&gt;alert(1)&lt;/script&gt; — all preserved"
    ),
    h
  );
  assert.ok(
    h.includes("Counter-target hotspot B:&lt;svg onload=alert(1)&gt; is preserved."),
    h
  );

  // Whole-chain ready arm: residues_kept_on_target_chain, env2.residue_count, hard_cap_target_aa
  const h2 = await runVerdict({
    kind: "ready",
    ok: true,
    source_label: "t.pdb",
    target_chain: "A",
    residues_kept_on_target_chain: "<img src=a>",
    size_envelope: {
      residue_count: "<img src=b>",
      hard_cap_target_aa: "<img src=c>",
      over_soft_warn: false,
    },
    cleanup_items: [],
  });
  assert.ok(!h2.includes("<img"), h2);
  assert.ok(h2.includes("— &lt;img src=a&gt; residues"), h2);
  assert.ok(h2.includes("Size envelope: &lt;img src=b&gt; aa target (cap &lt;img src=c&gt; aa)."), h2);

  // Selection ready arm: env.residue_count, runtime_cap_target_aa
  const h3 = await runVerdict({
    kind: "ready",
    ok: true,
    source_label: "big.pdb",
    target_chain: "A B",
    residues_kept_on_target_chain: 600,
    size_envelope: {
      size_basis: "selection",
      selection_label: "A100-164,B236-300",
      residue_count: "<svg onload=x>",
      runtime_cap_target_aa: "<img src=r>",
      runtime_basis: "4 designs",
      hard_cap_target_aa: 500,
      over_soft_warn: false,
    },
    cleanup_items: [],
  });
  assert.ok(!h3.includes("<svg") && !h3.includes("<img"), h3);
  assert.ok(h3.includes("region <code>A100-164,B236-300</code> — &lt;svg onload=x&gt; residues"), h3);
  assert.ok(h3.includes("Size envelope: &lt;svg onload=x&gt; aa target (cap &lt;img src=r&gt; aa at 4 designs)."), h3);

  // needs_fix arm: envFail.residue_count, runtime_cap_target_aa, hard_cap_target_aa
  const h4 = await runVerdict({
    kind: "needs_fix",
    ok: false,
    reason: "Too large",
    size_envelope: {
      over_runtime_ceiling: true,
      residue_count: "<img src=f>",
      runtime_cap_target_aa: "<img src=rc>",
      runtime_basis: "<b>b</b>",
    },
  });
  assert.ok(!h4.includes("<img") && !h4.includes("<b>"), h4);
  assert.ok(h4.includes("Size envelope: &lt;img src=f&gt; aa target (cap &lt;img src=rc&gt; aa at &lt;b&gt;b&lt;/b&gt;)."), h4);

  const h5 = await runVerdict({
    kind: "needs_fix",
    ok: false,
    reason: "Over cap",
    size_envelope: {
      over_hard_cap: true,
      residue_count: "<img src=f2>",
      hard_cap_target_aa: "<img src=hc>",
    },
  });
  assert.ok(!h5.includes("<img"), h5);
  assert.ok(h5.includes("Size envelope: &lt;img src=f2&gt; aa target (cap &lt;img src=hc&gt; aa)."), h5);

  // Normal numeric/string parity including combined and contrastive copy
  const h6 = await runVerdict({
    kind: "ready",
    ok: true,
    source_label: "big.pdb",
    target_chain: "A B",
    residues_kept_on_target_chain: 600,
    hotspots: { surviving: ["A113", "C73"] },
    size_envelope: {
      size_basis: "selection",
      selection_label: "A100-164,B236-300",
      residue_count: 130,
      hard_cap_target_aa: 500,
      combined_aa: 195,
      hard_cap_combined_aa: 600,
      contrastive_max_complex_aa: 195,
      contrastive_hard_cap_complex_aa: 450,
      contrastive_total_aa: 340,
      contrastive_hard_cap_total_aa: 800,
      over_soft_warn: false,
    },
    cleanup_items: [],
  });
  assert.ok(h6.includes("region <code>A100-164,B236-300</code> — 130 residues"), h6);
  assert.ok(
    h6.includes(
      "Size envelope: 130 aa target (cap 500 aa). Combined with binder: 195 aa (cap 600 aa). " +
      "Contrastive envelope: max single complex 195 aa (cap 450 aa), dual total 340 aa (cap 800 aa)."
    ),
    h6
  );
  assert.ok(h6.includes("Hotspots A113, C73 — all preserved"), h6);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", script, str(_JS_PATH)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
