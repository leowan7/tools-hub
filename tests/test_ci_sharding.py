"""Invariants for deterministic CI matrix sharding in tests/conftest.py and
.github/workflows/pytest.yml.

A broken sharding hook or drifted matrix config can silently drop an entire
slice of the test suite while reporting green CI. These tests pin:
  1. Partition completeness and disjointness (every collected item runs in
     exactly one shard; union == full suite, intersection == empty).
  2. Whole-file preservation (tests in the same module stay on the same shard).
  3. Determinism across input orderings and balanced load distribution.
  4. Loud UsageError on malformed PYTEST_SHARD_INDEX / PYTEST_SHARD_COUNT.
  5. Workflow wiring: matrix.shard == [1..total], unfiltered triggers, and
     the required "Run pytest suite" fan-in gate job.
"""

from __future__ import annotations

import pathlib
import types

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pytest.yml"


def _live_conftest(config):
    for plugin in config.pluginmanager.get_plugins():
        path = (getattr(plugin, "__file__", "") or "").replace("\\", "/")
        if path.endswith("tests/conftest.py"):
            return plugin
    raise AssertionError("tests/conftest.py is not registered as a pytest plugin")


@pytest.fixture
def ct(request):
    return _live_conftest(request.config)


def _fake_items(spec: dict[str, int]) -> list:
    items = []
    for file_key, count in spec.items():
        for i in range(count):
            items.append(types.SimpleNamespace(nodeid=f"{file_key}::test_{i}"))
    return items


@pytest.mark.parametrize("shard_count", [1, 2, 3, 4])
def test_partition_is_complete_disjoint_and_keeps_files_together(ct, shard_count):
    spec = {
        "tests/test_big_a.py": 120,
        "tests/test_big_b.py": 95,
        "tests/test_mid_a.py": 40,
        "tests/test_mid_b.py": 35,
        "tests/test_small_a.py": 7,
        "tests/test_small_b.py": 5,
        "tools/library_planner/tests/test_canonical.py": 18,
    }
    all_items = _fake_items(spec)

    seen_ids: list[str] = []
    file_to_shards: dict[str, set[int]] = {}
    for shard_index in range(1, shard_count + 1):
        selected, deselected = ct._partition_items_by_file(
            all_items, shard_index, shard_count
        )
        assert len(selected) + len(deselected) == len(all_items)
        sel_ids = [it.nodeid for it in selected]
        desel_ids = [it.nodeid for it in deselected]
        assert set(sel_ids).isdisjoint(desel_ids)
        seen_ids.extend(sel_ids)
        for nodeid in sel_ids:
            fkey = nodeid.split("::", 1)[0]
            file_to_shards.setdefault(fkey, set()).add(shard_index)

    # Every item appears in exactly one shard.
    assert len(seen_ids) == len(all_items)
    assert set(seen_ids) == {it.nodeid for it in all_items}
    # Every file stays whole inside a single shard.
    assert all(len(shards) == 1 for shards in file_to_shards.values()), file_to_shards


def test_partition_is_deterministic_across_file_order(ct):
    spec_a = {"tests/test_a.py": 50, "tests/test_b.py": 50, "tests/test_c.py": 20}
    spec_b = {"tests/test_c.py": 20, "tests/test_b.py": 50, "tests/test_a.py": 50}
    for idx in (1, 2):
        sel_a, _ = ct._partition_items_by_file(_fake_items(spec_a), idx, 2)
        sel_b, _ = ct._partition_items_by_file(_fake_items(spec_b), idx, 2)
        assert {it.nodeid for it in sel_a} == {it.nodeid for it in sel_b}


def test_partition_balances_heavy_files_across_shards(ct):
    items = _fake_items({
        "tests/test_heavy_1.py": 400,
        "tests/test_heavy_2.py": 380,
        "tests/test_medium_1.py": 100,
        "tests/test_medium_2.py": 90,
    })
    s1, _ = ct._partition_items_by_file(items, 1, 2)
    s2, _ = ct._partition_items_by_file(items, 2, 2)
    assert len(s1) == 490
    assert len(s2) == 480


def test_parse_shard_env_returns_none_when_unset(ct):
    assert ct._parse_shard_env({}) is None
    assert ct._parse_shard_env({"PYTEST_SHARD_INDEX": "", "PYTEST_SHARD_COUNT": ""}) is None


def test_parse_shard_env_accepts_valid_1_based_bounds(ct):
    assert ct._parse_shard_env({"PYTEST_SHARD_INDEX": "1", "PYTEST_SHARD_COUNT": "2"}) == (1, 2)
    assert ct._parse_shard_env({"PYTEST_SHARD_INDEX": "2", "PYTEST_SHARD_COUNT": "2"}) == (2, 2)


@pytest.mark.parametrize(
    "env",
    [
        {"PYTEST_SHARD_INDEX": "1"},
        {"PYTEST_SHARD_COUNT": "2"},
        {"PYTEST_SHARD_INDEX": "0", "PYTEST_SHARD_COUNT": "2"},
        {"PYTEST_SHARD_INDEX": "3", "PYTEST_SHARD_COUNT": "2"},
        {"PYTEST_SHARD_INDEX": "1", "PYTEST_SHARD_COUNT": "0"},
        {"PYTEST_SHARD_INDEX": "-1", "PYTEST_SHARD_COUNT": "2"},
        {"PYTEST_SHARD_INDEX": "one", "PYTEST_SHARD_COUNT": "2"},
        {"PYTEST_SHARD_INDEX": "1", "PYTEST_SHARD_COUNT": "two"},
        {"PYTEST_SHARD_INDEX": "+1", "PYTEST_SHARD_COUNT": "2"},
        {"PYTEST_SHARD_INDEX": "1_0", "PYTEST_SHARD_COUNT": "10"},
    ],
)
def test_parse_shard_env_rejects_malformed_config(ct, env):
    with pytest.raises(pytest.UsageError):
        ct._parse_shard_env(env)


def test_pytest_workflow_matrix_and_gate_invariants():
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    # PyYAML parses bare `on:` as boolean True.
    triggers = data.get("on", data.get(True))
    assert isinstance(triggers, dict)
    # Never drop or path-filter PR or push triggers (incident 2026-07-16).
    for event in ("pull_request", "push"):
        assert event in triggers, f"pytest.yml missing required trigger {event!r}"
        cfg = triggers[event]
        if isinstance(cfg, dict):
            assert "paths" not in cfg and "paths-ignore" not in cfg

    jobs = data["jobs"]
    shard_job = jobs["pytest-shard"]
    strategy = shard_job["strategy"]
    assert strategy.get("fail-fast") is False
    matrix = strategy["matrix"]
    assert len(matrix["total"]) == 1
    total = int(matrix["total"][0])
    assert total >= 2
    assert matrix["shard"] == list(range(1, total + 1)), (
        f"matrix.shard={matrix['shard']} does not cover 1..{total}"
    )

    pytest_steps = [
        step
        for step in shard_job["steps"]
        if isinstance(step.get("run"), str) and "pytest" in step["run"]
    ]
    assert len(pytest_steps) == 1, pytest_steps
    step_env = pytest_steps[0].get("env") or {}
    assert "matrix.shard" in str(step_env.get("PYTEST_SHARD_INDEX", ""))
    assert "matrix.total" in str(step_env.get("PYTEST_SHARD_COUNT", ""))

    gate_job = jobs["test"]
    assert gate_job["name"] == "Run pytest suite"
    needs = gate_job["needs"]
    assert needs == "pytest-shard" or "pytest-shard" in needs
    # Gate MUST use always() without cancelled() so cancelling a workflow can
    # never mark the required check `skipped` (which branch protection treats
    # as passing).
    gate_if = str(gate_job.get("if") or "")
    assert "always()" in gate_if and "cancelled()" not in gate_if, gate_if
    gate_steps = gate_job.get("steps") or []
    assert any(
        "needs.pytest-shard.result" in str(step.get("env", "")) + str(step.get("run", ""))
        and "success" in str(step.get("run", ""))
        for step in gate_steps
    ), gate_steps
