"""The five composite pipeline apps: their build inputs exist and trigger a deploy.

Each ``infrastructure/modal/<tool>_app.py`` names repo-relative files that
``modal deploy`` reads from the repo root. This fails when one of them is
missing, when one is not covered by a trigger path of
``.github/workflows/deploy-modal-pipelines.yml``, or when that workflow's
matrix and the app files disagree.
"""
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_APPS = sorted((_REPO / "infrastructure" / "modal").glob("*_app.py"))
_WORKFLOW = (_REPO / ".github" / "workflows" / "deploy-modal-pipelines.yml").read_text(
    encoding="utf-8"
)


def _inputs(app: Path) -> set[str]:
    tool = app.name[: -len("_app.py")]
    dockerfile = "docker/%s/Dockerfile.modal" % tool
    found = {
        app.relative_to(_REPO).as_posix(),
        dockerfile,
        "docker/%s/run_pipeline.py" % tool,
    }
    # String literals in the app file that point outside docker/<tool>/.
    for lit in re.findall(r'"((?:\./)?(?:backend|contracts)[^"\s]*)"', app.read_text(encoding="utf-8")):
        found.add(lit.removeprefix("./"))
    # COPY sources in the Dockerfile, skipping multi-stage COPY --from=.
    for line in (_REPO / dockerfile).read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts[:1] == ["COPY"] and not parts[1].startswith("--"):
            found.update(parts[1:-1])
    return found


def _covered(path: str, patterns: list[str]) -> bool:
    return any(
        path == p or (p.endswith("/**") and path.startswith(p[:-2])) for p in patterns
    )


def test_every_build_input_exists_and_is_a_deploy_trigger():
    patterns = re.findall(r"^\s+- '([^']+)'\s*$", _WORKFLOW, re.M)
    assert len(_APPS) == 5
    for app in _APPS:
        for rel in sorted(_inputs(app)):
            assert (_REPO / rel).exists(), "%s needs %s" % (app.name, rel)
            target = rel + "/x" if (_REPO / rel).is_dir() else rel
            assert _covered(target, patterns), "%s is not a trigger path" % rel


def test_workflow_matrix_lists_exactly_the_app_files():
    block = _WORKFLOW.split("matrix:\n        app:\n", 1)[1].split("\n\n", 1)[0]
    matrix = re.findall(r"^\s+- (\w+)\s*$", block, re.M)
    assert sorted(matrix) == [a.name[: -len("_app.py")] for a in _APPS]
