"""A refold-spawned job keeps its Modal call id.

Boltz-2 has no terminal webhook, so job_status and tick_campaigns settle it
by polling ``modal_function_call_id``; a row without the id never settles
through those polls (12-09 prod test: four cofolds wedged, unbilled).
"""
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("isolate_supabase")


@pytest.mark.parametrize("dest_tool", ["boltz2", "colabfold", "esmfold"])
def test_refold_spawn_stores_the_modal_call_id(monkeypatch, dest_tool):
    import app as app_module
    import blueprints.jobs as jobs_bp
    from tools import base as tool_base

    flask_app = app_module.app
    stored = {}
    monkeypatch.setattr(
        jobs_bp, "create_job",
        lambda **kw: SimpleNamespace(id="new-1", job_token="tok"),
    )
    monkeypatch.setattr(jobs_bp, "presigned_input_url", lambda *a, **k: "https://signed")
    monkeypatch.setattr(
        jobs_bp, "set_modal_call",
        lambda job_id, fc_id: stored.setdefault(job_id, fc_id) and True,
        raising=False,
    )
    monkeypatch.setattr(jobs_bp, "place_run_hold", lambda *a: {"hold_tx_id": "h-1"})
    monkeypatch.setattr(
        jobs_bp, "mark_failed",
        lambda *a, **k: pytest.fail("refold spawn took the failure path"),
    )
    monkeypatch.setattr(
        flask_app, "modal_client",
        SimpleNamespace(submit=lambda *a, **k: {
            "function_call_id": "fc-123", "gpu_seconds_cap": 600,
        }),
        raising=False,
    )

    seq = SimpleNamespace(fasta_header="d1", sequence="ACDEFGHIK", rank=1)
    src = SimpleNamespace(
        id="src-12345678", tool="rfdiffusion", target_id=None,
        inputs={"_pdb_storage_path": "u/x.pdb", "target_chain": "A",
                "hotspot_residues": "54,56"},
    )
    with flask_app.test_request_context():
        jid = jobs_bp._spawn_refold_job(
            SimpleNamespace(user_id="u-1"), tool_base.get(dest_tool),
            dest_tool, seq, src, "validation-of-src",
        )

    assert jid == "new-1"
    assert stored == {"new-1": "fc-123"}
