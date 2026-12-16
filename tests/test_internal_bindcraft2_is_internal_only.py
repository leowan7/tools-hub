"""BindCraft2 is licensed for internal use and must not reach a customer.

Its licence exempts "the internal use of the Software ... and the provision of
design outputs" from a Hosted Service Restriction that otherwise covers
"Making the Software available to Third Parties as an invocable tool ... within
a hosted platform, such that those Third Parties can run the functionality of
the Software without installing it themselves". A self-serve hub tool is the
restricted case; running campaigns ourselves is the exempt one. See
``internal/bindcraft2/README.md`` and ``docs/BINDCRAFT2-SCOPE-2026-09-30.md``
section 1.

So this is a licence boundary expressed as a test, and the thing it guards is
not a feature flag but an absence: no adapter, no catalog row, no wallet spec,
no template. A flag would be one commit away from being flipped by someone who
does not know why it is there.

It also applies the digest-pin rule to this Dockerfile, because
``tests/test_dockerfile_digest_pins.py`` globs ``tools/*/Dockerfile.modal`` and
this one lives outside ``tools/`` on purpose.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys

import pytest

from gpu.modal_client import modal_app_name

_REPO = pathlib.Path(__file__).resolve().parent.parent
_DIR = _REPO / "internal" / "bindcraft2"
_DOCKERFILE = _DIR / "Dockerfile.modal"
_APP = _DIR / "modal_app.py"

# Surfaces a customer can reach, directly or through a template. `docs/` and
# `tests/` are deliberately absent: writing about the tool is how the decision
# got recorded, and recording it is not shipping it.
_CUSTOMER_SURFACES = ("tools", "templates", "shared", "blueprints", "static", "webhooks")


def test_the_internal_app_exists():
    """A rename that moved these files would make every test below vacuous."""
    assert _DOCKERFILE.is_file(), f"{_DOCKERFILE} is missing"
    assert _APP.is_file(), f"{_APP} is missing"


def test_app_name_is_unreachable_by_the_hub_dispatcher():
    """The app name is the enforcement, so it is what gets pinned.

    ``ModalClient.submit`` resolves ``modal_app_name(tool)`` with no per-tool
    branch, so an app whose name is not that string cannot be dispatched to by
    the hub however a slug is registered.
    """
    source = _APP.read_text(encoding="utf-8")
    declared = re.search(r'^APP_NAME\s*=\s*"([^"]+)"', source, re.M)
    assert declared, "modal_app.py no longer declares APP_NAME as a literal"
    name = declared.group(1)

    assert name != modal_app_name("bindcraft2"), (
        f"the internal app is named {name!r}, which is exactly what "
        "gpu.modal_client.modal_app_name('bindcraft2') resolves — the hub "
        "could now dispatch customer jobs to a tool we are not licensed to "
        "host. Keep it off the -prod suffix."
    )
    assert not name.endswith("-prod"), (
        f"{name!r} ends in -prod, the suffix modal_app_name builds; a future "
        "slug change would collide with it."
    )
    assert "modal.App(APP_NAME)" in source, (
        "modal.App() no longer takes APP_NAME, so the name checked above is not "
        "the name that gets deployed."
    )


def _prose_lines(path: pathlib.Path) -> frozenset[int]:
    """Line numbers of ``#`` comments and docstrings in a Python file.

    Prose cannot dispatch a tool, so these lines are exempt from the
    customer-surface scan. A file that will not parse returns only its comment
    lines, which keeps the scan strict rather than exempting the whole file.
    """
    if path.suffix != ".py":
        return frozenset()
    source = path.read_text(encoding="utf-8", errors="replace")
    lines = {
        n
        for n, line in enumerate(source.splitlines(), 1)
        if line.lstrip().startswith("#")
    }
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset(lines)
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, holders):
            continue
        first = next(iter(node.body), None)
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return frozenset(lines)


def test_prose_exemption_is_narrow(tmp_path):
    """A docstring mention is exempt; the same name in code is not.

    Guards that soften to clear a false positive can soften into uselessness
    (see the repo's history of alarms that caught nothing). This pins both
    halves, so the exemption cannot widen to cover real wiring.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        '"""Cites the bindcraft2-internal-container work."""\n'
        "# bindcraft2 in a comment\n"
        'TOOL_SLUG = "bindcraft2"\n',
        encoding="utf-8",
    )
    exempt = _prose_lines(probe)
    assert 1 in exempt, "module docstring must be exempt"
    assert 2 in exempt, "comment must be exempt"
    assert 3 not in exempt, "a slug in real code must still be caught"


@pytest.mark.parametrize("surface", _CUSTOMER_SURFACES)
def test_no_customer_surface_mentions_bindcraft2(surface):
    """A mention here is BindCraft2 entering the product, unless it is a comment.

    Case-insensitive and substring-wide on purpose: ``bindcraft2``,
    ``BindCraft2`` and ``bindcraft_2`` would all be the same mistake. The
    existing ``bindcraft`` tool does not match, because the pattern requires a
    2 right after the name.

    In ``.py`` files, ``#`` comments and docstrings are exempt, because prose
    cannot make anything dispatchable. This docstring previously claimed any
    mention at all meant the tool was entering the product, and
    ``tools/germinal/modal_app.py:17`` falsified that on 2026-12-16 by citing
    this work as the provenance of a weights measurement, from inside a module
    docstring. Exempting prose costs no enforcement: the binding guarantee is
    the Modal app name, checked in code by
    ``test_app_name_is_not_the_hub_name`` and
    ``test_app_name_does_not_end_in_prod``. A slug or app name in real code is
    still caught, which ``test_prose_exemption_is_narrow`` holds in place.
    """
    root = _REPO / surface
    if not root.is_dir():
        pytest.skip(f"{surface}/ does not exist")
    pattern = re.compile(r"bindcraft[ _-]?2", re.I)
    hits = [
        f"{p.relative_to(_REPO)}:{n}"
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.suffix in (".py", ".html", ".json", ".md", ".txt", ".modal")
        for n, line in enumerate(
            p.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        )
        if pattern.search(line) and n not in _prose_lines(p)
    ]
    assert not hits, (
        f"{surface}/ mentions BindCraft2 at {hits}. It is licensed for internal "
        "use only and must not appear on a customer surface — see "
        "internal/bindcraft2/README.md. If it is genuinely being commercialised, "
        "a written commercial licence from UZH comes first, then this test."
    )


def test_base_image_is_digest_pinned():
    """Same rule as tools/*/Dockerfile.modal, which globs past this file."""
    froms = [
        m.group(1)
        for line in _DOCKERFILE.read_text(encoding="utf-8").splitlines()
        if (m := re.match(r"^FROM\s+(\S+)", line))
    ]
    assert froms, "no FROM instruction"
    unpinned = [ref for ref in froms if not re.search(r"@sha256:[0-9a-f]{64}$", ref)]
    assert not unpinned, (
        f"base image(s) {unpinned} pinned by tag, not digest. A tag is a mutable "
        "pointer: upstream can overwrite it and the next build differs with "
        "nothing in this repo having changed."
    )


def test_upstream_is_pinned_to_a_commit():
    """``--depth 1`` off a branch is what left BindCraft 1 unreproducible.

    docs/BINDCRAFT2-SCOPE-2026-09-30.md UNKNOWN 8: which FreeBindCraft commit is
    inside the production BindCraft 1 image cannot be recovered, so no BC1
    baseline can be rebuilt. Not repeating it here.
    """
    text = _DOCKERFILE.read_text(encoding="utf-8")
    pin = re.search(r"^ARG\s+BINDCRAFT2_COMMIT=([0-9a-f]{40})\s*$", text, re.M)
    assert pin, (
        "Dockerfile.modal must carry `ARG BINDCRAFT2_COMMIT=<full 40-char sha>`; "
        "a tag or a branch is not a pin."
    )
    assert "--depth 1 origin \"$BINDCRAFT2_COMMIT\"" in text or (
        "$BINDCRAFT2_COMMIT" in text.split("fetch", 1)[-1].splitlines()[0]
    ), "the fetch does not use the pinned commit"
    assert f'= "$BINDCRAFT2_COMMIT"' in text, (
        "nothing verifies the checked-out HEAD equals the pin, so the pin is an "
        "assertion rather than a checked fact"
    )


def test_a_timed_out_command_still_leaves_its_output_behind(tmp_path):
    """A timed-out command must still leave its output in the log file.

    The point is durability, not rescue: a timed-out campaign is the most
    expensive outcome this app has, and its log has to be on the Volume for
    ``modal volume get`` afterwards rather than only inside a return value. This
    fails if ``_run`` goes back to ``stdout=subprocess.PIPE``, which would put
    the output somewhere that dies with the container.

    It does NOT rest on piping losing output — it does not. CPython populates
    ``TimeoutExpired`` on POSIX as well as Windows. An earlier version of this
    docstring claimed otherwise and was wrong.

    ``_run`` is loaded by source rather than imported: ``modal_app.py`` is a
    Modal entrypoint, and importing it as a module is not how it is ever run.
    """
    import subprocess as sp

    namespace: dict = {}
    exec(compile(_APP.read_text(encoding="utf-8"), str(_APP), "exec"), namespace)
    run = namespace["_run"]
    tail = namespace["_tail"]

    log = tmp_path / "out.log"
    with pytest.raises(sp.TimeoutExpired):
        run(
            [
                sys.executable, "-c",
                "import time; print('campaign stopped: marker', flush=True); time.sleep(30)",
            ],
            cwd=str(tmp_path), timeout=3, log_path=str(log),
        )

    assert "campaign stopped: marker" in tail(str(log)), (
        "output printed before the timeout was lost. _run must write the "
        "child's output straight to log_path; a pipe drops it on Linux."
    )


def test_staged_targets_are_matched_on_the_full_path_not_the_basename():
    """A basename match silently designs against the wrong structure.

    Upstream ships multi-target campaigns (examples/pdl1_ortholog_pair.json)
    whose arms can name same-basename files in different folders. Keyed on the
    basename, the second blob overwrites the first and both arms are rewritten
    to it: one structure, two arms, no error, up to six hours of GPU spent
    attributing designs to a target that was never folded.
    """
    source = _APP.read_text(encoding="utf-8")
    assert "matched = [t for t, original in original_paths if original == ref]" in source, (
        "campaign() no longer matches targets[].target_path against the ref as "
        "written in the settings, taken from a snapshot made before any "
        "rewriting. A basename comparison, or matching against live values an "
        "earlier iteration already rewrote, collapses two targets onto one "
        "structure."
    )
    assert 'files[ref] = local.read_bytes()' in source, (
        "_load() no longer keys staged files by the path as written, so two "
        "targets sharing a basename overwrite each other before campaign() "
        "ever sees them."
    )


def test_campaign_refuses_an_unbounded_trajectory_budget():
    """BindCraft2's default campaign is unbounded; this app must refuse that.

    Upstream leaves ``max_trajectories`` unset and keeps trying until it has the
    designs it was asked for — its design guide warns a difficult target "may
    need thousands of attempts per design". Against a fixed container ceiling
    that spends the whole ceiling and can return nothing, which is exactly how
    BindCraft 1 lost money (docs/BINDCRAFT2-SCOPE-2026-09-30.md section 3.4).

    Checked on the source rather than by calling it: ``modal_app.py`` imports
    ``modal`` and its function bodies only run inside the image.
    """
    source = _APP.read_text(encoding="utf-8")
    body = source.split("def campaign(", 1)
    assert len(body) == 2, "campaign() is gone; this guard reads nothing"
    guard = body[1].split("run_id =", 1)[0]
    assert "max_trajectories" in guard and "raise ValueError" in guard, (
        "campaign() no longer refuses a settings dict without a positive "
        "max_trajectories before doing any work."
    )
