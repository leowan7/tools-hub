"""A recovered or kept Boltz-2 run draws its hotspot contact grid.

The grid in templates/tools/boltz2_results.html needs ``hotspots_requested`` on
the result root. Each test drives one of the four writers that build a result
from ``job_recovery.reconstruct`` and reads the key off what it wrote.
"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from shared import job_recovery
from tests.test_cancel_keeps_designs import _cancel
from tests.test_example_pages import _EMPTY_DOT, _FILLED_DOT
from tests.test_live_charging import _Jobs, _job_row, _meter
from tests.test_streamed_scores_survive_the_gates import (  # noqa: F401
    BOLTZ2, _render, flask_app,
)

pytestmark = pytest.mark.usefixtures("isolate_supabase")

HOTSPOTS = [50, 51, 52, 60]
_INPUTS = {"hotspot_residues": HOTSPOTS}
DESIGNS = [{"rank": 1, "pdb_key": "designs/d1.pdb",
            "scores": {"n_hotspot_contacts": 2}, "contacted_residues": [50, 51]}]
# What reconstruct() lists straight from Storage when no partial survived.
UNMEASURED = [{"rank": 1, "pdb_key": "designs/d1.pdb", "scores": {}}]


def _row(**over):
    row = _job_row(**over)
    row["inputs"] = {**row["inputs"], **_INPUTS}
    return row


def test_a_recovered_run_renders_the_grid(flask_app, monkeypatch):  # noqa: F811
    from webhooks.modal import _sanitize_candidate

    part = _sanitize_candidate({**BOLTZ2, "contacted_residues": [50, 51, 52]})
    job = SimpleNamespace(
        id="job-1", user_id="u-1", tool="boltz2", status="running",
        inputs={**_INPUTS, "_partial_candidates": [part],
                "_progress": {"designs_completed": 1, "designs_total": 1}},
    )
    monkeypatch.setattr(job_recovery, "_list_prefix_names", lambda *_: ["d1.pdb"])

    result = job_recovery.recover_stuck_job_result(job, probe_modal=False)

    assert result["hotspots_requested"] == HOTSPOTS
    html = _render(flask_app, "boltz2", result, inputs=job.inputs)
    assert "Hotspot contacts" in html
    assert html.count(_FILLED_DOT) == 3
    assert html.count(_EMPTY_DOT) == 1


def test_a_cancel_that_keeps_designs_writes_the_hotspots():
    store = _Jobs(_row(gpu_seconds_used=120))
    _cancel(store, candidates=DESIGNS)
    assert store.rows["job-1"]["result"]["hotspots_requested"] == HOTSPOTS


def test_a_wallet_stop_writes_the_hotspots():
    store = _Jobs(_row())
    r = _meter(store, 600, candidates=DESIGNS)
    assert r.summary["stopped"] == 1, r.summary
    assert store.rows["job-1"]["result"]["hotspots_requested"] == HOTSPOTS


def test_the_manual_finalize_script_writes_the_hotspots(monkeypatch, capsys):
    # The script calls load_dotenv() at import, which would read a developer's
    # .env into this process.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.syspath_prepend("scripts")
    monkeypatch.delitem(sys.modules, "finalize_stuck_job", raising=False)
    import finalize_stuck_job as script
    job = SimpleNamespace(id="job-1", user_id="u-1", tool="boltz2",
                          status="running", inputs=_INPUTS)
    monkeypatch.setattr(sys, "argv", ["finalize_stuck_job.py", "--job-id", "job-1"])
    with patch.object(script, "get_job", return_value=job), \
         patch.object(script, "reconstruct", return_value=list(DESIGNS)):
        assert script.main() == 0
    printed = capsys.readouterr().out
    result = json.loads(printed[: printed.index("\n}") + 2])
    assert result["hotspots_requested"] == HOTSPOTS


@pytest.mark.parametrize("tool,inputs,candidates", [
    ("rfdiffusion", {"hotspot_residues": [50]}, DESIGNS),
    ("boltz2", {}, DESIGNS),
    ("boltz2", {"hotspot_residues": ["A50"]}, DESIGNS),
    ("boltz2", None, DESIGNS),
    ("boltz2", _INPUTS, UNMEASURED),
])
def test_no_key_where_it_would_draw_a_wrong_grid(tool, inputs, candidates):
    job = SimpleNamespace(tool=tool, inputs=inputs)
    assert job_recovery.run_level_keys(job, candidates) == {}


def test_rows_listed_from_storage_draw_no_grid(flask_app, monkeypatch):  # noqa: F811
    job = SimpleNamespace(
        id="job-1", user_id="u-1", tool="boltz2", status="running",
        inputs={**_INPUTS, "_progress": {"designs_completed": 1, "designs_total": 1}},
    )
    monkeypatch.setattr(job_recovery, "_list_prefix_names", lambda *_: ["d1.pdb"])
    result = job_recovery.recover_stuck_job_result(job, probe_modal=False)
    assert result["candidates"] == UNMEASURED
    assert "Hotspot contacts" not in _render(flask_app, "boltz2", result, inputs=job.inputs)


def test_a_measured_zero_still_gets_its_key():
    job = SimpleNamespace(tool="boltz2", inputs=_INPUTS)
    rows = [{"scores": {"n_hotspot_contacts": 0}}]
    assert job_recovery.run_level_keys(job, rows) == {"hotspots_requested": HOTSPOTS}
