"""Every in-repo ``<path>.py::<symbol>`` citation must name a real symbol.

PRs #294, #305 and #309 converted roughly 450 code citations from
``<path>.py:NNN`` to ``<path>.py::<symbol>`` so they survive an edit above
them. Nothing verified the symbol half, so a rename silently rotted every
reference to it -- the failure the sweep was meant to end. #309 found six
already-rotted LINE citations, two of which had drifted into a different
function.

The scan is repo-wide and derived from ``git ls-files``. A guard scoped to a
hand-built candidate list reports its blind spots as zeros, so there is no
candidate list here: every tracked ``.py``/``.html``/``.js`` file is read, and
a citation that cannot be resolved FAILS rather than being skipped. The only
exceptions are ``_OUTSIDE_THIS_REPO``, lines marked ``not-a-citation`` and
the ``_CARRIED_OVER_ROT`` entries, all enumerated below.

Four things the guard deliberately accepts, because tightening any of them
buys no protection against a rename and would churn prose instead:

  * A bare symbol may be defined at ANY depth -- a method, a nested ``def``,
    a closure. ``app.py::inject_workspace_context`` (a context processor
    defined inside ``create_app``) and ``shared/targets.py::hotspot_error``
    (a method) are both cited bare and are both findable by name. A rename
    still turns them red, which is the whole point. An IMPORT of the name
    is NOT a definition -- a symbol moved out from under a leftover
    re-export must still go red, so ``ast.Import``/``ast.ImportFrom`` are
    not collected. No citation in the tree resolves that way today.
  * A directory-less citation (``base.py::parse_hotspot_residues``) resolves
    against the citing file's own directory, and stops there: a bare basename
    means the file next door. Only where nothing of that name sits next door
    does it fall back to every tracked file with that basename, and then the
    symbol need only exist in ONE of them -- weaker than an exact path, but
    not inert: no ``run_pipeline.py`` defining ``_run_shard`` means red.

    This bullet used to describe a sibling-FIRST lookup with the rest as
    fallback, which the code has never done. Reading the prose as a
    description of the code, I widened the code to match it. A reviewer showed
    what that cost: ``tools/af2/modal_app.py:192`` cites
    ``modal_app.py::run_tool`` and eight sibling tools define ``run_tool``
    too, so the widened resolver would have stayed green on a rename of the
    only file that citation can mean. The code was right; the prose and my fix
    to it were both wrong. What raised the question was two bare citations in
    ``shared/score_legends.py`` that the strict rule called rot -- they were
    under-qualified, not rotted, and are now qualified like the four citations
    beside them in the same comment. See ``_rot_message`` for the wording that
    now tells those two cases apart.
  * A ``tools-hub/``-prefixed path resolves by dropping the prefix. The two
    files in ``contracts/`` are byte-locked to the sibling llm-proteinDesigner
    repo, so they are written from the directory holding BOTH -- editing one
    here to suit this repo's vantage point fails
    ``.github/workflows/contracts-drift.yml``. Stripping keeps the symbol
    CHECKED, which exempting the path would not.
  * A template path is resolved the way Jinja resolves it, relative to the
    loader root: ``components/results_shell.html`` is
    ``templates/components/results_shell.html``. No ``::`` citation is
    written that way today, so this changes no verdict on its own. It is
    here because ``_candidates`` is also what the ``.html`` measurement
    below runs on, and both paths spelled that way are real files -- calling
    them out-of-repo made that measurement wrong, and would mis-handle the
    first citation someone writes beside an ``{% include %}``.

The DOTTED form is checked strictly: ``tests/test_data_retention.py::_FakeTable.is_``
requires ``is_`` inside ``_FakeTable``, not merely somewhere in the file.

The deliberate bad-citation example in ``blueprints/targets.py`` needs no
exemption: it is written in the LINE form (``lab_projects.py:521``) precisely
because it is showing what a line citation costs, and this guard only reads
the ``::`` form.

The LINE citations that point at an ``.html`` template stay in that form, and
#309 was right to leave them. Converting them wholesale would LOSE precision:
measured over all of them (57 when this landed), only 10 sit inside a narrow
macro -- ``candidate_table``, ``results_panel``, ``worked_example``,
``about_reference_card``, ``preflight_panel``. Every other one falls inside a
page-level ``block content``/``block og_image``, which is a whole page body
and far coarser than the line it would replace, or inside no named region at
all. This guard is still why that is not a gap: it resolves an ``.html``
target to its ``{% macro %}``/``{% block %}`` names and a ``.js`` target to
its declared functions already, so any that someone does convert are checked
from then on with no change here.

WHAT THIS DOES NOT COVER, stated rather than left as a zero. The token above
needs a PATH, so anything that elides one is outside this scan. Two shorthand
dialects used to be listed here and are gone: a continuation ``::symbol``
inheriting a path named a line or two above, and a module shorthand with no
extension (``test_multichain_targets`` standing for
``tests/test_multichain_targets.py``). Both were rewritten into the full form
in prose rather than caught by a wider regex -- inheriting the nearest path
also swallows ``::after``, ``::ffff`` and GitHub Actions' ``::error``, and
bare identifiers match any ``a::b`` in any file, while the continuation's
connector varies (nothing, ``and``, ``/``), so it is a relationship between
two lines rather than a prefix to grep for. Either heuristic's own misses
would have been silent, which is what this file refuses to ship. What moved
when they were written out is ``len(_CITATIONS)``; no count is written down
here, for the reason given in ``test_the_scan_still_reaches_the_citations``
below.

Three shapes are still outside the token, each on purpose. Every count is
measured over the tree MINUS this file, because the examples named here are
themselves instances.

  * A pytest node id that appends a method to a class citation. The path and
    the class ARE read and the class IS checked --
    tests/test_scout_anon_charge_pairing.py::TestTheChargeCannotBeEvaded, in
    ``scout/routes.py``, resolves like any other citation -- but the method
    after the second ``::`` is not read, the path in front of it having been
    consumed by the class's own match. 3 of these, in ``scout/routes.py``,
    ``shared/email.py`` and ``tests/test_proteina_empty_state_branches.py``.
    Respelling them ``Class.method`` would cover the method and destroy the
    pasteable node id, which is what that shape is for.
  * A symbol named only at runtime, ``f"{module}::{func}"``. 6 of these: 4 in
    ``tests/test_candidate_array_shape.py`` and 2 in
    ``tests/test_proteina_canary.py``. A text scan has no literal path to
    read there. Each is resolved by the test that builds it -- ``func in
    by_name`` in
    tests/test_candidate_array_shape.py::test_every_reader_routes_through_the_one_predicate
    and tests/test_candidate_array_shape.py::test_the_allowlist_is_not_stale,
    ``_func_node(path, "_poll_vram")`` in
    tests/test_proteina_canary.py::test_the_loop_does_not_gate_the_first_sample_on_the_stop_flag
    and
    tests/test_proteina_canary.py::test_an_already_stopped_poller_still_records_a_reading
    -- so a rename goes red where those are written, not here.
  * A Modal deploy name or CLI target, ``ranomics-af2-prod::run_tool`` and
    ``modal run ...::run_tool``. 4 of these, in ``tools/af2/__init__.py``,
    ``tools/mpnn/__init__.py``, ``tools/mpnn/modal_app.py`` and
    ``tools/mpnn/_canary_fixed_positions.py``. The left side is an app name
    or an ellipsis, not a file in this tree, so there is nothing to resolve.
    The spellings in those same tool directories that DO name a file --
    modal_app.py::run_tool -- are read and checked.
"""

from __future__ import annotations

import ast
import pathlib
import re
import subprocess

import pytest

_REPO = pathlib.Path(__file__).resolve().parent.parent

# Citations whose target is genuinely not in this repository. Each is a real
# file in another tree, so no symbol here can confirm it.
_OUTSIDE_THIS_REPO = frozenset(
    {
        # The Modal SDK's own source. It is an installed dependency
        # (``requirements.txt`` pins ``modal``), never a file here.
        "modal/_utils/function_utils.py",
        # The container repo. The real token is the templated
        # ``llm-proteinDesigner/docker/<tool>/run_pipeline.py``; the ``<tool>``
        # placeholder is what truncates it to a leading slash here.
        "/run_pipeline.py",
        # The llm-proteinDesigner web backend, cited from the five
        # docker/<tool>/run_pipeline.py files. Those files were copied here
        # from that repo; its backend/ tree was not, apart from the two files
        # under backend/ that the images are built from.
        "backend/pipelines/bindcraft.py",
        "backend/pipelines/boltzgen.py",
        "backend/pipelines/rfdiffusion.py",
        "backend/webhooks/router.py",
        "backend/jobs/router.py",
        "backend/storage/client.py",
        # Upstream tool sources, cited from the same run_pipeline.py files:
        # FreeBindCraft (docker/bindcraft), BoltzGen (docker/boltzgen) and
        # RFantibody (docker/rfantibody). None is tracked here.
        "functions/generic_utils.py",
        "generic_utils.py",
        "boltzgen/model/layers/confidence_utils.py",
        "src/rfantibody/util/quiver.py",
        "rf2/modules/model_runner.py",
        "quiver.py",
        # The vendored upstream ESM / ESMFold2 sources, which exist only
        # inside the built esmfold2-design image: ``binder_design.py`` is
        # copied to /opt from the esm tarball by a .run_commands() layer in
        # tools/esmfold2_design/modal_app.py, and the two
        # ``*_esmfold2_*`` modules ship inside the pip-installed ``esm``
        # package. tools/esmfold2_design/run_pipeline.py cites them because
        # the 2026-09-30 weights failure can only be explained by naming
        # them; exempting the path keeps the SYMBOL unchecked, which is the
        # real cost here and is unavoidable for a file this repo does not
        # track. ``esm`` is pinned to a git SHA, so these do not move under
        # us silently.
        "binder_design.py",
        "configuration_esmfold2.py",
        "modeling_esmfold2_common.py",
        # Upstream IgGM, which exists only inside the built iggm image:
        # tools/iggm/Dockerfile.modal git-clones TencentAI4S/IgGM at a pinned
        # IGGM_SHA, so nothing under IgGM/ is tracked here.
        # templates/tools/iggm_results.html cites infer_pdb because the
        # reason that page can show no quality score is that this function
        # writes one FASTA and one PDB per design and nothing else, and a
        # reader who cannot find the function cannot check that. The SHA is
        # pinned, so the symbol cannot move under us silently; exempting the
        # path leaves it unchecked here, which is unavoidable for a file this
        # repo does not track.
        "IgGM/deploy/ab_design.py",
        # Upstream germinal, which exists only inside the built germinal image:
        # tools/germinal/Dockerfile.modal fetches SantiagoMille/germinal at a
        # pinned GERMINAL_SHA, so nothing under germinal/ is tracked here.
        # tools/germinal/run_pipeline.py cites ``idx_from_ranges`` because it is
        # the function that reads a hotspot number as a POSITION rather than an
        # author number -- the whole reason that file renumbers the target, and
        # unverifiable by a reader who cannot find it. Same trade as the two
        # entries above: the SHA is pinned so the symbol cannot move under us
        # silently, and exempting the path leaves the symbol unchecked, which is
        # unavoidable for a file this repo does not track.
        "germinal/utils/utils.py",
    }
)

# A line carrying this marker holds a ``path::symbol`` token that is data, not
# a reference. The recurring case is the pytest node id: it is spelled exactly
# like a citation, nothing in the token separates the two, so this marker is
# the only cure and a new one arrives whenever somebody writes a node id.
# ``test_an_untracked_path_is_pointed_at_the_marker`` pins the cure.
#
# A count stood here, naming the one file that then carried a node id. It was
# true when written and false by the end of the same pull request, falsified by
# the mechanism it described: a node id landed on main, this guard refused it,
# and curing that wrote further marked lines. A count of this set cannot
# survive in a file holding part of the set. ``git grep`` it for the live one.
#
# Matching is by substring, so a line that merely NAMES the marker exempts
# itself and the line below -- starting with the assignment underneath, which
# cannot avoid holding its own value. Nothing testable follows: a citation
# hidden under a marker is indistinguishable from a token deliberately marked
# as data, which is what the marker is for. A documented limit, not a defect.
_NOT_A_CITATION = "not-a-citation"

# ``(citing file, path, symbol)`` citations that do not resolve and are let
# through anyway. docker/rfdiffusion/run_pipeline.py was copied byte-for-byte
# from llm-proteinDesigner at 313b732, and one of its citations names a
# function blueprints/jobs.py does not define. The comment is left as copied,
# because rewriting it is an edit to the pipeline script.
# ``test_the_carried_over_rot_list_is_not_stale`` fails once an entry stops
# matching a live unresolved citation, so the entry goes when the comment does.
_CARRIED_OVER_ROT = frozenset(
    {("docker/rfdiffusion/run_pipeline.py", "blueprints/jobs.py", "_share_top_score")}
)

# A line break either side of the ``::``. 79-column prose wraps at the nearest
# space, and a citation is mostly space-free, so the ``::`` boundary is where
# the wrapper lands. It breaks both ways -- ``blueprints/tools.py`` then
# ``::_normalize_clone_pre_fill``
# (``templates/tools/rfdiffusion_form.html:259``), and
# ``tests/test_malformed_candidate_row_render.py::`` then
# ``test_a_tuple_of_good_rows_is_not_blanked``, in
# ``shared/jobs.py::display_rows``.
# 25 of these existed across 18 files when ``_GAP`` was written, and 26 across
# the same 18 as this branch merges main. Read both as stamps, not as a live
# figure: any PR that reflows a comment anywhere moves the first number.
# Without this they match nothing at all, which is a blind spot reported as a
# zero -- the failure this guard exists to prevent. Pinned by
# ``test_a_citation_wrapped_at_the_colons_is_still_found``.
_GAP = r"(?:\n[ \t]*(?:#|\*|//)?[ \t]*)?"

_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"([A-Za-z0-9_./-]+\.(?:py|html|js))" + _GAP + r"::" + _GAP + r"("
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
)

# Long snake_case names get wrapped by the 79-column prose in this repo, and a
# wrapper breaks them at an underscore. Rejoining a name that ENDS in one is
# unambiguous, and without it the guard reports the truncation as a rename:
# ``shared/pdb_preflight_rules.py`` cites
# ``tests/test_pdb_preflight.py::test_the_proteina_cap_is_
# traceable_to_three_post_prealloc_shards`` across two comment lines,
# breaking it straight after the ``is_``.
#
# Applied at the matched token's own end, NOT substituted across the whole file
# first. Joining first deletes a newline, so every later citation in that file
# is reported one line early per join -- by up to five lines in
# ``tools/proteina/run_pipeline.py``, which is the half that matters, because
# it means the error is not a uniform off-by-one a reader could correct for.
# A tree-wide count of the affected sites stood here and has been removed: it
# read 24, and the predicate that reproduces the five exactly at every commit
# tested gives 28 at ``2d1f977``, the commit that WROTE the 24, then 34 before
# this branch merged main and 36 after. It neither reproduced nor held still,
# and the predicate behind it was never written down -- the same defect as the
# two ``17``s described in the tripwire below. Pinned by
# ``test_a_wrapped_symbol_rejoins_without_moving_the_line_number``.
#
# The mirror case -- a break just BEFORE the underscore -- is NOT rejoined,
# because the continuation cannot be told apart from an unrelated ``_NAME``
# opening the next line, which is what the bullet list in the module docstring
# of ``tests/test_proteina_shard_size.py`` actually holds. The single citation
# that wrapped that way was unwrapped in prose instead.
_WRAP_TAIL = re.compile(r"\n[ \t]*(?:#|\*|//)?[ \t]*([A-Za-z0-9_]+)")

_JINJA_DEF = re.compile(r"{%-?\s*(?:macro|block)\s+([A-Za-z_]\w*)")
_JS_DEF = re.compile(r"(?:function\s+|(?:const|let|var|class)\s+)([A-Za-z_$][\w$]*)")


def _tracked() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [p for p in out.split("\0") if p]


_TRACKED = _tracked()
_TRACKED_SET = frozenset(_TRACKED)
_BY_BASENAME: dict[str, list[str]] = {}
for _p in _TRACKED:
    _BY_BASENAME.setdefault(_p.rsplit("/", 1)[-1], []).append(_p)


def _read(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8", errors="replace")


def _citations(text: str):
    """Yield ``(line, path, symbol)`` for every citation token in ``text``."""
    marked = {i + 1 for i, ln in enumerate(text.split("\n")) if _NOT_A_CITATION in ln}
    for m in _TOKEN.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        symbol = m.group(2)
        end = m.end()
        if symbol.endswith("_"):
            tail = _WRAP_TAIL.match(text, end)
            if tail is not None:
                symbol += tail.group(1)
                end = tail.end()
        # ANY line the token occupies, plus the one above it -- the line above
        # so a marker never has to be crammed onto an already-long line of
        # code, and the rest because _GAP and _WRAP_TAIL let a single token
        # straddle two lines. Checking only the first would ignore a marker
        # written on the continuation, which reads as the natural place to put
        # it. Pinned by the last assert in
        # test_a_citation_wrapped_at_the_colons_is_still_found.
        if any(n in marked for n in range(line - 1, text.count("\n", 0, end) + 2)):
            continue
        yield line, m.group(1), symbol


_NAMES: dict[str, tuple[frozenset[str], dict]] = {}


def _py_names(rel: str) -> tuple[frozenset[str], dict]:
    """``(every def/class/module-level name, the nested def/class tree)``."""
    if rel not in _NAMES:
        tree = ast.parse(_read(rel))
        flat = {
            n.name
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }

        def bound(target):
            """Names an assignment target BINDS. A subscript/attribute binds none.

            Descending with ``ast.walk`` instead harvests the base object of
            ``os.environ["X"] = y`` and puts ``os`` -- an import -- into the
            name set, which is the thing this file refuses to accept as a
            definition. Measured over the tree, that descent pulled in 11
            distinct ``(file, name)`` pairs, 9 of which -- in 9 files --
            nothing else in the file defines, so they resolved falsely. The
            predicate is the PAIRS: count occurrences instead and the same
            tree reads 15 and 13, because ``sys`` is assigned twice in each of
            the four proteina scripts. ``os`` in ``gunicorn.conf.py`` is the
            only subscript; the other 8 are ATTRIBUTE targets -- ``stripe`` in
            four ``scripts/deploy/pass7_*.py`` and ``sys`` in four
            ``tools/proteina/*.py`` -- so the attribute shape is the common
            one, not the exotic one. The 2 pairs that are NOT false are
            ``create_args`` and ``_GENERIC_RESULT``, each genuinely defined in
            its own file. Unlike the other counts in this file these held
            unchanged across the main merge, but no test enforces them; one
            instance of each shape is pinned by
            ``test_a_subscript_or_attribute_target_does_not_define_its_base``.
            """
            if isinstance(target, ast.Name):
                yield target.id
            elif isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    yield from bound(element)
            elif isinstance(target, ast.Starred):
                yield from bound(target.value)

        def module_level(body) -> None:
            for n in body:
                if isinstance(n, ast.Assign):
                    for target in n.targets:
                        flat.update(bound(target))
                elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    flat.add(n.target.id)
                elif isinstance(n, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                    for field in ("body", "orelse", "finalbody"):
                        module_level(getattr(n, field, []) or [])
                    for handler in getattr(n, "handlers", []) or []:
                        module_level(handler.body)

        module_level(tree.body)

        def subtree(body) -> dict:
            return {
                n.name: subtree(n.body)
                for n in body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }

        _NAMES[rel] = (frozenset(flat), subtree(tree.body))
    return _NAMES[rel]


def _symbol_exists(rel: str, symbol: str) -> bool:
    """Is ``symbol`` defined in the tracked file ``rel``?"""
    if rel.endswith(".html"):
        return symbol in set(_JINJA_DEF.findall(_read(rel)))
    if rel.endswith(".js"):
        return symbol in set(_JS_DEF.findall(_read(rel)))
    flat, tree = _py_names(rel)
    if "." not in symbol:
        return symbol in flat
    scope = tree
    for part in symbol.split("."):
        if part not in scope:
            return False
        scope = scope[part]
    return True


def _candidates(citing: str, path: str) -> list[str]:
    """Tracked files a citation's path may mean. Empty means unresolvable."""
    if path in _TRACKED_SET:
        return [path]
    # ``contracts/`` is byte-locked to the sibling llm-proteinDesigner repo --
    # ``.github/workflows/contracts-drift.yml`` fails the build when either
    # file drifts from ``CONTRACTS_SHA256.lock``. Those files are therefore
    # written from the directory holding BOTH repos, so a path there reads
    # ``tools-hub/gpu/...`` here and ``docker/<tool>/...`` in the sibling.
    # Resolved rather than exempted, so a rename still turns them red.
    from_parent = path.removeprefix("tools-hub/")
    if from_parent != path and from_parent in _TRACKED_SET:
        return [from_parent]
    # Jinja addresses a template relative to the loader root, so prose written
    # alongside ``{% include "components/results_shell.html" %}`` names the
    # same path the engine does, without the ``templates/`` prefix. Both such
    # paths in the tree are real files, so calling them out-of-repo would have
    # been wrong. Pinned by ``test_a_loader_relative_template_path_resolves``.
    from_templates = f"templates/{path}"
    if from_templates in _TRACKED_SET:
        return [from_templates]
    if "/" in path:
        return []
    # A bare basename is ambiguous -- nine tracked files are named
    # ``run_pipeline.py`` and thirty-one ``__init__.py`` -- so the file beside
    # the citing one is taken as the reading, and ONLY it. That is the strict
    # choice and it is deliberate: ``tools/af2/modal_app.py:192`` cites
    # ``modal_app.py::run_tool``, which eight sibling tools also define, so
    # offering every same-named file leaves that citation green after a rename
    # of the one file it means -- measured, not argued. The same holds for the
    # bare ``validate`` citation in ``tools/boltzgen/meta.py``, whose basename
    # offers thirty-one candidates, fourteen of them defining that symbol.
    # The cost is that a bare basename meaning a same-named file ELSEWHERE
    # goes red -- correctly, because the repo convention is a qualified path
    # (450 of 505 citations carried a directory when this was measured), and
    # ``_rot_message`` says which path to write. This comment used to quote
    # that bare citation in full; the guard read the quotation as a citation
    # and reported it, which is the mechanism working, so the sentence names
    # the symbol instead.
    # Pinned by ``test_a_bare_basename_resolves_to_the_sibling_and_stops``.
    sibling = f"{citing.rsplit('/', 1)[0]}/{path}" if "/" in citing else path
    if sibling in _TRACKED_SET:
        return [sibling]
    return _BY_BASENAME.get(path, [])


def _all_citations() -> list[tuple[str, int, str, str]]:
    found = []
    for rel in _TRACKED:
        if rel.endswith((".py", ".html", ".js")):
            found.extend((rel, *c) for c in _citations(_read(rel)))
    return found


_CITATIONS = _all_citations()


def _rot_message(citing: str, line: int, path: str, symbol: str) -> str | None:
    """Why this citation is red, or ``None`` if it resolves.

    Split out of the guard so the UNDER-QUALIFIED branch is reachable from a
    test. No citation in the tree reaches it today, because the two that did
    were qualified in this same commit -- and a branch that only fires on
    someone else's future mistake is exactly the branch that rots unexercised.
    Pinned by ``test_an_under_qualified_citation_is_told_where_to_look`` and
    ``test_a_qualified_citation_is_not_called_under_qualified``.
    """
    candidates = _candidates(citing, path)
    if not candidates:
        return (
            f"{citing}:{line} cites {path}::{symbol} -- no such file is "
            f"tracked. If it is an example or a synthetic pytest node id, mark "
            f"the line {_NOT_A_CITATION}; if the file is real but lives in "
            f"another repo, add it to _OUTSIDE_THIS_REPO; otherwise fix the "
            f"path."
        )
    if any(_symbol_exists(c, symbol) for c in candidates):
        return None
    # Resolution is deliberately narrow, so "not defined here" and "defined,
    # but in a file you did not name" are different failures with different
    # fixes. Saying so is not a nicety: reading the second as the first is how
    # the resolver came to be loosened for the whole tree in an earlier draft
    # of this file, which cost the rename detection the comment above defends.
    #
    # Only a same-basename move is found, because that is the set the resolver
    # could plausibly have been expected to search. A symbol that moved to a
    # differently-named file falls through to the plain message below, so the
    # wording says "a same-named file" and not "it is now here".
    elsewhere = [
        c
        for c in _BY_BASENAME.get(path.rsplit("/", 1)[-1], [])
        if c not in candidates and _symbol_exists(c, symbol)
    ]
    if elsewhere:
        # WHICH failure this is turns on the citation, not on the search: a
        # citation is under-qualified only if it left the directory off. The
        # first draft decided it by `if elsewhere` alone, so a citation naming
        # `shared/jobs.py` in full, for a `job_refold` that had moved to
        # `blueprints/jobs.py` -- a moved symbol, the exact rot this guard is
        # for -- was told it was "not rotted". Reproduced before fixing; pinned
        # by ``test_a_qualified_citation_is_not_called_under_qualified``, whose
        # code states that pair precisely, as two arguments rather than a token
        # this scan would read as a live citation.
        if "/" not in path:
            return (
                f"{citing}:{line} cites {path}::{symbol} -- UNDER-QUALIFIED, "
                f"not rotted: {symbol} is not in {', '.join(candidates)} but "
                f"is defined in {', '.join(elsewhere)}. Write that path into "
                f"the citation."
            )
        return (
            f"{citing}:{line} cites {path}::{symbol} -- {symbol} is not "
            f"defined in {', '.join(candidates)}; a same-named file defines "
            f"it: {', '.join(elsewhere)}. Moved, or the wrong directory?"
        )
    return (
        f"{citing}:{line} cites {path}::{symbol} -- {symbol} is not "
        f"defined in {', '.join(candidates)}"
    )


# The Workspace cap charge was removed from shared/jobs.py in a pull request
# that may not touch ``tools/**`` (an edit there redeploys the GPU apps). Six
# comments under ``tools/`` still cite it. Delete this set, and fix those
# comments, in the next pull request that redeploys the GPU apps anyway.
# test_the_retired_citation_exemption_is_still_needed fails once they are gone.
_RETIRED_SYMBOLS_STILL_CITED_UNDER_TOOLS = frozenset(
    {("shared/jobs.py", "_charge_workspace_for_completed_job")}
)


def _is_retired_tools_citation(citing: str, path: str, symbol: str) -> bool:
    return (
        citing.startswith("tools/")
        and (path, symbol) in _RETIRED_SYMBOLS_STILL_CITED_UNDER_TOOLS
    )


def test_every_code_citation_resolves_to_a_real_symbol():
    """The guard. One message listing every rotted citation, not the first."""
    rotted = []
    for citing, line, path, symbol in _CITATIONS:
        if path in _OUTSIDE_THIS_REPO or (citing, path, symbol) in _CARRIED_OVER_ROT:
            continue
        if _is_retired_tools_citation(citing, path, symbol):
            continue
        message = _rot_message(citing, line, path, symbol)
        if message:
            rotted.append(message)
    assert not rotted, "\n".join(["rotted code citations:", *rotted])


def test_the_carried_over_rot_list_is_not_stale():
    """Every ``_CARRIED_OVER_ROT`` entry is still a live, unresolved citation."""
    live = {(citing, path, symbol): line for citing, line, path, symbol in _CITATIONS}
    for entry in _CARRIED_OVER_ROT:
        assert entry in live, f"{entry} is no longer cited; delete it"
        citing, path, symbol = entry
        assert _rot_message(citing, live[entry], path, symbol), f"{entry} resolves; delete it"


def test_the_retired_citation_exemption_is_still_needed():
    exempted = {
        (path, symbol)
        for citing, _line, path, symbol in _CITATIONS
        if _is_retired_tools_citation(citing, path, symbol)
    }
    assert exempted == _RETIRED_SYMBOLS_STILL_CITED_UNDER_TOOLS


def test_the_scan_still_reaches_the_citations():
    """Tripwire: a broken regex or walker would otherwise pass on an empty set.

    No token count is written here, on purpose. Every count this docstring has
    carried was right when measured and stale within days, and not once
    because of an edit to this file: citations move whenever any PR touches
    prose anywhere in the tree, which happened repeatedly while this one PR
    was open. Read ``len(_CITATIONS)`` instead -- that import IS the
    measurement, so it cannot disagree with itself the way a sentence about it
    can.

    The assert below is a FLOOR for the same reason: slack enough to delete a
    file's worth of prose, tight enough that a scan returning nothing is red.
    An exact count here would be a test that goes red on other people's
    commits, which trains the next reader to raise the number without ever
    asking what moved.
    """
    assert len(_CITATIONS) >= 400, f"only {len(_CITATIONS)} citations found"


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("_symbol_exists", True),  # a real top-level def in this file
        ("_symbol_exists_RENAMED", False),  # the rename this guard exists to catch
        ("_TOKEN", True),  # a module-level assignment
        ("os.path.join", False),  # a dotted path with no such class here
        # ``ast`` is imported at the top of this file but defined in the
        # stdlib. An import must not satisfy a citation.
        ("ast", False),
    ],
)
def test_the_checker_can_fail(symbol, expected):
    """Negative control. A guard that cannot go red proves nothing when green."""
    assert _symbol_exists("tests/test_code_citations_resolve.py", symbol) is expected


def test_a_citation_is_found_and_a_marked_line_is_not():
    """Both halves of ``_citations``: the token scan and the opt-out marker."""
    assert list(_citations("see shared/jobs.py::complete_job for it")) == [
        (1, "shared/jobs.py", "complete_job")
    ]
    marked = f"x = 'shared/jobs.py::complete_job'  # {_NOT_A_CITATION}"
    assert list(_citations(marked)) == []
    above = f"# {_NOT_A_CITATION}\nx = 'shared/jobs.py::complete_job'"
    assert list(_citations(above)) == []


def test_a_sibling_repo_path_resolves_rather_than_being_exempted():
    """``contracts/`` is byte-locked, so its citations are written from the
    directory holding both repos. Dropping the prefix keeps the symbol checked.
    """
    assert _candidates("contracts/rpc.py", "tools-hub/gpu/modal_client.py") == [
        "gpu/modal_client.py"
    ]
    assert _symbol_exists("gpu/modal_client.py", "ModalClient._build_payload")
    # Still a real check, and still only for a path that exists.
    assert not _symbol_exists("gpu/modal_client.py", "ModalClient._build_payload_X")
    assert _candidates("contracts/rpc.py", "tools-hub/gpu/no_such_file.py") == []


def test_a_bare_basename_resolves_to_the_sibling_and_stops():
    """A bare ``campaigns.py`` means the one next door, not any of that name.

    This is the strict reading and it is what keeps rename detection: were the
    fallback offered here too, ``tools/af2/modal_app.py``'s citation of
    ``modal_app.py::run_tool`` would stay green after that symbol was renamed,
    because eight sibling tools (at the time of writing) define ``run_tool``
    as well. That was measured by renaming it and re-resolving that one
    citation, not argued.

    Measured at the level of the CITATION, which is the honest scope of the
    claim. The whole GUARD happens to go red on that rename either way, and
    the first attempt to demonstrate the loss missed it for that reason: the
    same file also cites ``tools/af2/modal_app.py::run_tool`` in full at :175,
    and a qualified citation fails under either rule. Both at-risk citations
    have such a twin today -- the bare ``validate`` one is shadowed by a
    qualified citation in ``templates/tools/boltzgen_form.html:221``. So the
    widening would not have turned this suite green on any rename I can
    currently write; it would have
    removed one of two independent reasons for the red, leaving a guard that
    passes as soon as somebody edits the other citation. The strictness is
    worth keeping for that, not for a live hole.
    """
    assert _candidates("shared/score_legends.py", "campaigns.py") == [
        "shared/campaigns.py"
    ]
    assert _candidates("tools/af2/modal_app.py", "modal_app.py") == [
        "tools/af2/modal_app.py"
    ]
    # The reason it matters, measured: the fallback would offer further files
    # that define ``run_tool``, any one of which would mask a rename.
    others = [
        c
        for c in _BY_BASENAME["modal_app.py"]
        if c != "tools/af2/modal_app.py" and _symbol_exists(c, "run_tool")
    ]
    assert len(others) >= 2, others
    # With no same-named file next door, every candidate is offered instead.
    assert (
        _candidates("shared/score_legends.py", "run_pipeline.py")
        == _BY_BASENAME["run_pipeline.py"]
    )
    # A basename matching nothing tracked is still unresolvable.
    assert _candidates("shared/score_legends.py", "no_such_file.py") == []


def test_an_under_qualified_citation_is_told_where_to_look():
    """Strictness is only safe if the failure says which path to write.

    This is the case that misled me. ``shared/score_legends.py`` cited
    ``campaigns.py::compute_campaign_refold`` with no directory; the symbol
    lives in ``blueprints/campaigns.py``, a ``shared/campaigns.py`` sits beside
    the citing file, and the guard reported it in the same words it uses for a
    symbol that no longer exists anywhere. I read that as rot in the guard and
    widened the resolver. The citation was simply under-qualified -- as four
    others in the very same comment block were not -- and is now qualified.
    The wording below is what would have said so.
    """
    message = _rot_message(
        "shared/score_legends.py", 1387, "campaigns.py", "compute_campaign_refold"
    )
    assert message is not None
    assert "UNDER-QUALIFIED" in message, message
    assert "blueprints/campaigns.py" in message, message
    # A symbol defined NOWHERE must not borrow this wording.
    plain = _rot_message(
        "shared/score_legends.py", 1, "campaigns.py", "no_such_symbol_anywhere"
    )
    assert plain is not None
    assert "UNDER-QUALIFIED" not in plain, plain
    # ...and the real citation, now qualified, resolves.
    assert (
        _rot_message(
            "shared/score_legends.py",
            1387,
            "blueprints/campaigns.py",
            "compute_campaign_refold",
        )
        is None
    )


def test_an_untracked_path_is_pointed_at_the_marker():
    """The branch a new file trips, and the one cure its message left out.

    CI found this before any local run could: the branch fires on a path that
    is not tracked, and a citation-shaped token only becomes untracked when
    someone ELSE commits one. `tests/test_supabase_isolation_enforced.py`
    arrived on main carrying a synthetic pytest node id as a default argument
    -- a node id is spelled exactly like a citation, and there is no way to
    tell them apart from the token alone, so this branch will keep firing on
    them.

    The message used to offer two cures and neither fitted. Adding a fictional
    path to the sibling-repo allowlist is worse than the failure it silences,
    because the allowlist is keyed on the path and would exempt a REAL citation
    someone later writes to that name.

    Asserting the cure works, not just that the message names it: the marked
    form of the same token is dropped by the scanner.
    """
    msg = _rot_message("tests/x.py", 1, "tests/does_not_exist.py", "test_y")
    assert msg is not None
    assert _NOT_A_CITATION in msg, msg
    assert "_OUTSIDE_THIS_REPO" in msg, msg
    # The cure itself, on a node-id-shaped token: marked, the scan drops it.
    # The literal below needs the marker for the reason the message gives, and
    # the message is how I found that out -- it fired on this line, in the
    # wording added three lines up. An example the scanner must actually read
    # is the case the marker is reserved for.
    node_id = "tests/does_not_exist.py::test_y"  # not-a-citation
    assert list(_citations(f"nodeid = '{node_id}'")) == [
        (1, "tests/does_not_exist.py", "test_y")
    ]
    marked = f"nodeid = '{node_id}'  # {_NOT_A_CITATION}"
    assert list(_citations(marked)) == []


def test_a_qualified_citation_is_not_called_under_qualified():
    """A citation that named its directory cannot be under-qualified.

    The first draft of ``_rot_message`` chose its wording on ``if elsewhere``
    alone -- "the symbol is in some file of this basename" -- which does not
    discriminate the two cases it claimed to separate. A citation naming
    ``shared/jobs.py`` in full, for a ``job_refold`` that lives in
    ``blueprints/jobs.py``, is a MOVED symbol -- the rot this guard exists for
    -- and it was reported as "UNDER-QUALIFIED, not rotted". Twenty basenames in
    the tree have more than one tracked file, so the reachable class is not
    exotic: nine ``modal_app.py`` and nine ``run_pipeline.py`` among them.

    That pair is spelled out below as two arguments and not as a ``::`` token,
    because this guard reads prose. Writing the example in full is what turned
    the suite red on the commit that added it -- in this function's new wording,
    which declined to call it under-qualified.

    This paragraph used to end "for the third time in this file". That count is
    deleted rather than corrected. Its predicate was never written down, and the
    readings available do not agree: a red run naming a citation inside this
    file, an authoring episode, an occasion a comment here records. Nor could a
    reader settle it, since none of the three is countable from the tree. The
    recurrence is the point and it carries without a number; what IS checkable
    here is the residue it left -- the ``not-a-citation`` marker inside
    ``test_a_wrapped_symbol_rejoins_without_moving_the_line_number``, and prose
    like this that names the two halves apart instead of quoting the token.

    Both wordings still name where the symbol is, because that is the half a
    reader acts on either way.
    """
    moved = _rot_message("shared/score_legends.py", 1, "shared/jobs.py", "job_refold")
    assert moved is not None
    assert "UNDER-QUALIFIED" not in moved, moved
    assert "blueprints/jobs.py" in moved, moved
    # The bare form of the same citation keeps the under-qualified wording.
    bare = _rot_message("shared/score_legends.py", 1, "jobs.py", "job_refold")
    assert bare is not None
    assert "UNDER-QUALIFIED" in bare, bare
    assert "blueprints/jobs.py" in bare, bare
    # Both are red. The wording differs; the verdict does not.
    assert _symbol_exists("blueprints/jobs.py", "job_refold")
    assert not _symbol_exists("shared/jobs.py", "job_refold")


def test_a_citation_wrapped_at_the_colons_is_still_found():
    """A break at the ``::`` must not make a citation vanish from the scan.

    Both directions occur in the tree, and before ``_GAP`` both matched
    nothing at all -- 25 citations that the guard silently never checked.
    The reported line is the PATH's, not the continuation's.
    """
    at_colons = "see blueprints/tools.py\n   ::_normalize_clone_pre_fill now"
    assert list(_citations(at_colons)) == [
        (1, "blueprints/tools.py", "_normalize_clone_pre_fill")
    ]
    after_colons = "pinned by shared/jobs.py::\n    # complete_job and more"
    assert list(_citations(after_colons)) == [(1, "shared/jobs.py", "complete_job")]
    # The gap is ONE line break. A citation cannot reach across a blank line.
    assert list(_citations("shared/jobs.py\n\n::complete_job")) == []
    # The marker works on EITHER line a wrapped citation occupies, not just
    # the first -- the continuation reads as the natural place to put it.
    on_second = f"x = 'shared/jobs.py::\n# complete_job'  # {_NOT_A_CITATION}"
    assert list(_citations(on_second)) == []


def test_a_subscript_or_attribute_target_does_not_define_its_base():
    """``os.environ["X"] = y`` must not put ``os`` into the name set.

    ``gunicorn.conf.py`` is the live subscript instance: ``import os`` on line
    13, then ``os.environ["PROMETHEUS_MULTIPROC_DIR"] = ...`` at module level
    on line 208. Nothing in that file defines ``os``.

    The ATTRIBUTE shape is the commoner one -- 8 of the 9 names the old
    ``ast.walk`` descent leaked -- so it gets its own assert.
    ``tools/proteina/_design_canary.py`` imports ``sys`` and assigns
    ``sys.stdout`` at module level on line 140; nothing there defines ``sys``.
    Both shapes are covered by the same fall-through, which yields nothing for
    any node kind this function does not name.

    These are asserted as line numbers rather than ``::`` citations because
    the whole point is that neither name is a definition -- a ``::`` citation
    to one would be a citation this file is built to reject.
    """
    assert not _symbol_exists("gunicorn.conf.py", "os")
    assert not _symbol_exists("tools/proteina/_design_canary.py", "sys")
    # Tuple unpacking still binds, or narrowing the descent would be a hole of
    # its own: ``SAMPLE_MIN, SAMPLE_MAX, SAMPLE_DEFAULT = 1, 4, 1``.
    assert _symbol_exists("tools/opendde/__init__.py", "SAMPLE_MAX")


def test_a_loader_relative_template_path_resolves():
    """Jinja names a template without the ``templates/`` prefix, and so does
    the prose written beside an ``{% include %}``. Both such paths are real.
    """
    assert _candidates(
        "templates/components/candidate_table.html", "components/results_shell.html"
    ) == ["templates/components/results_shell.html"]
    # Only for a template that exists -- this is resolution, not an exemption.
    assert _candidates("templates/x.html", "components/no_such_template.html") == []


def test_a_wrapped_symbol_rejoins_without_moving_the_line_number():
    """A rejoin must not shift the line the failure message points at.

    The earlier draft substituted the join across the whole text before
    matching, which cost a newline and reported every later citation in that
    file one line early. The second citation below is what catches it: it is
    on line 4, and the joining version called it line 3.
    """
    text = (
        "line one\n"
        # not-a-citation: input text for the scanner, not a reference.
        "# see a/fixture.py::wrapped_name_\n"
        "# here for it\n"
        "# and shared/jobs.py::complete_job after\n"
    )
    assert list(_citations(text)) == [
        (2, "a/fixture.py", "wrapped_name_here"),
        (4, "shared/jobs.py", "complete_job"),
    ]
