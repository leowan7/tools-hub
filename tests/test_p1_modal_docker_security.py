"""Regression tests for PR 3 (GPU tools, Modal wrappers, Dockerfiles, normalizers, Platform API)."""

from __future__ import annotations

import ast
import datetime
import importlib
import importlib.util
import json
import pathlib
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_REPO = pathlib.Path(__file__).resolve().parents[1]

_ALL_18_MODAL_APPS = [
    "infrastructure/modal/bindcraft_app.py",
    "infrastructure/modal/boltzgen_app.py",
    "infrastructure/modal/boltzgen_turbo_app.py",
    "infrastructure/modal/pxdesign_app.py",
    "infrastructure/modal/rfantibody_app.py",
    "infrastructure/modal/rfdiffusion_app.py",
    "tools/af2/modal_app.py",
    "tools/boltz2/modal_app.py",
    "tools/colabfold/modal_app.py",
    "tools/esmfold/modal_app.py",
    "tools/esmfold2_design/modal_app.py",
    "tools/germinal/modal_app.py",
    "tools/iggm/modal_app.py",
    "tools/mosaic/modal_app.py",
    "tools/mpnn/modal_app.py",
    "tools/opendde/modal_app.py",
    "tools/proteina/modal_app.py",
    "tools/rfd4/modal_app.py",
]


def _load_module_from_path(name: str, rel_path: str):
    path = _REPO / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Hub client, timeout billing, and campaign timeout reconciliation
# ---------------------------------------------------------------------------


class TestModalClientAndTimeoutBilling:
    def test_timed_out_maps_to_timeout_preserving_gpu_seconds(self):
        from gpu.modal_client import _interpret_pipeline_return

        out = _interpret_pipeline_return(
            {
                "exit_code": 124,
                "timed_out": True,
                "runtime_seconds": 3480,
                "provider_job_id": "job-1",
                "smoke_result": {
                    "status": "FAILED",
                    "runtime_seconds": 3480,
                    "provider_job_id": "job-1",
                    "error": {
                        "bucket": "modal_timeout",
                        "check": "subprocess_timeout",
                        "detail": "run_pipeline timed out after 3480s",
                    },
                },
            },
        )
        assert out["status"] == "timeout"
        assert out["gpu_seconds_used"] == 3480
        assert out["error_bucket"] == "modal_timeout"

    def test_timed_out_with_mismatched_smoke_result_still_returns_timeout(self):
        from gpu.modal_client import _interpret_pipeline_return

        out = _interpret_pipeline_return(
            {
                "exit_code": 124,
                "timed_out": True,
                "runtime_seconds": 3480,
                "provider_job_id": "job-new",
                "smoke_result": {
                    "status": "COMPLETED",
                    "runtime_seconds": 10,
                    "provider_job_id": "job-stale",
                    "error": "other customer",
                },
            },
        )
        assert out["status"] == "timeout"
        assert out["gpu_seconds_used"] == 3480
        assert "other customer" not in (out["error"] or "")

    def test_zero_smoke_runtime_does_not_shadow_positive_wrapper_runtime(self):
        from gpu.modal_client import _interpret_pipeline_return

        out_to = _interpret_pipeline_return(
            {
                "exit_code": 124,
                "timed_out": True,
                "runtime_seconds": 420,
                "provider_job_id": "job-zero",
                "smoke_result": {
                    "status": "FAILED",
                    "runtime_seconds": 0,
                    "provider_job_id": "job-zero",
                    "error": {"bucket": "modal_timeout", "check": "subprocess_timeout", "detail": "to"},
                },
            },
        )
        assert out_to["status"] == "timeout"
        assert out_to["gpu_seconds_used"] == 420

        out_fail = _interpret_pipeline_return(
            {
                "exit_code": 1,
                "runtime_seconds": 315,
                "provider_job_id": "job-fail",
                "smoke_result": {
                    "status": "FAILED",
                    "runtime_seconds": 0,
                    "provider_job_id": "job-fail",
                    "error": "oom",
                },
            },
        )
        assert out_fail["status"] == "failed"
        assert out_fail["gpu_seconds_used"] == 315

    def test_malformed_runtime_and_exit_code_never_crash_interpreter_or_poll(self):
        from gpu.modal_client import ModalClient, _interpret_pipeline_return

        out = _interpret_pipeline_return(
            {
                "exit_code": "not-an-int",
                "runtime_seconds": float("nan"),
                "provider_job_id": "job-bad",
                "smoke_result": {
                    "status": "COMPLETED",
                    "runtime_seconds": True,
                    "provider_job_id": "job-bad",
                },
            },
        )
        assert out["status"] == "error"
        assert out["gpu_seconds_used"] is None

        out_completed_bad_rt = _interpret_pipeline_return(
            {
                "exit_code": 0,
                "runtime_seconds": float("nan"),
                "provider_job_id": "job-bad-rt",
                "smoke_result": {
                    "status": "COMPLETED",
                    "runtime_seconds": True,
                    "provider_job_id": "job-bad-rt",
                },
            },
        )
        assert out_completed_bad_rt["status"] == "succeeded"
        assert out_completed_bad_rt["gpu_seconds_used"] is None

        client = ModalClient()
        fake_modal = MagicMock()
        with (
            patch("gpu.modal_client._import_modal", return_value=fake_modal),
            patch("gpu.modal_client._bounded_modal_call", return_value={"ok": 1}),
            patch("gpu.modal_client._interpret_pipeline_return", side_effect=RuntimeError("boom")),
        ):
            polled = client.poll("fc-123")
        assert polled["status"] == "error"
        assert "malformed modal return" in (polled["error"] or "").lower()

    def test_exit_124_modal_timeout_bucket_maps_to_timeout_without_flag(self):
        from gpu.modal_client import _interpret_pipeline_return

        out = _interpret_pipeline_return(
            {
                "exit_code": 124,
                "provider_job_id": "job-2",
                "smoke_result": {
                    "status": "FAILED",
                    "runtime_seconds": 1800,
                    "provider_job_id": "job-2",
                    "error": {"bucket": "modal_timeout", "check": "subprocess_timeout", "detail": "timed out"},
                },
            },
        )
        assert out["status"] == "timeout"
        assert out["gpu_seconds_used"] == 1800

    def test_completed_with_nonzero_exit_code_is_rejected(self):
        from gpu.modal_client import _interpret_pipeline_return

        out = _interpret_pipeline_return(
            {
                "exit_code": 1,
                "provider_job_id": "job-3",
                "smoke_result": {
                    "status": "COMPLETED",
                    "provider_job_id": "job-3",
                    "designs_completed": 2,
                    "runtime_seconds": 120,
                },
            },
        )
        assert out["status"] == "failed"
        assert "exit_code=1" in (out["error"] or "")

    @pytest.mark.parametrize("smoke_status", ["COMPLETED", "FAILED"])
    def test_stale_provider_job_id_rejected_before_status_branch(self, smoke_status):
        from gpu.modal_client import _interpret_pipeline_return

        out = _interpret_pipeline_return(
            {
                "exit_code": 0 if smoke_status == "COMPLETED" else 1,
                "provider_job_id": "job-new",
                "smoke_result": {
                    "status": smoke_status,
                    "provider_job_id": "job-old",
                    "error": "other customer error",
                },
            },
        )
        assert out["status"] == "failed"
        assert "mismatch" in (out["error"] or "").lower()
        assert "other customer error" not in (out["error"] or "")

    def test_persist_timeout_gpu_seconds_monotonic_and_noop(self):
        from blueprints.jobs import _persist_timeout_gpu_seconds
        from shared.jobs import persist_timeout_gpu_seconds

        fake_client = MagicMock()
        with patch("shared.jobs.get_service_client", return_value=fake_client):
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=None)
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=0)
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=-5)
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=50)
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=100)
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=True)
            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=float("inf"))
            # Malformed or negative current_gpu_seconds must not raise or allow <= 0 writes.
            persist_timeout_gpu_seconds("j1", current_gpu_seconds="corrupt", poll_gpu_seconds=0)
            persist_timeout_gpu_seconds("j1", current_gpu_seconds=-50, poll_gpu_seconds=-10)
            persist_timeout_gpu_seconds("j1", current_gpu_seconds=True, poll_gpu_seconds=0)
            fake_client.table.assert_not_called()

            _persist_timeout_gpu_seconds("j1", current_gpu_seconds=100, poll_gpu_seconds=250.4)
            fake_client.table.assert_called_once_with("tool_jobs")
            fake_client.table.return_value.update.assert_called_once_with({"gpu_seconds_used": 250})

            fake_client.reset_mock()
            persist_timeout_gpu_seconds("j2", current_gpu_seconds="bad", poll_gpu_seconds=75)
            fake_client.table.return_value.update.assert_called_once_with({"gpu_seconds_used": 75})

    def test_reconcile_campaign_children_handles_timeout_and_persists_gpu_seconds(self):
        from shared import compute_campaigns as cc

        fake_client = MagicMock()
        query = fake_client.table.return_value.select.return_value
        query.eq.return_value.in_.return_value.execute.return_value = SimpleNamespace(
            data=[
                {
                    "id": "child-1",
                    "status": "running",
                    "modal_function_call_id": "fc-1",
                    "tool": "proteina",
                    "inputs": {},
                    "gpu_seconds_used": 60,
                }
            ]
        )
        fake_modal = MagicMock()
        fake_modal.poll.return_value = {
            "status": "timeout",
            "gpu_seconds_used": 900,
            "error": "timed out",
        }
        with (
            patch.object(cc, "get_service_client", return_value=fake_client),
            patch("gpu.modal_client.ModalClient", return_value=fake_modal),
            patch("shared.jobs.timeout_stuck_job") as timeout_fn,
        ):
            changed = cc.reconcile_campaign_children("camp-1")

        assert changed == 1
        fake_client.table.return_value.update.assert_called_once_with({"gpu_seconds_used": 900})
        timeout_fn.assert_called_once_with("child-1", probe_modal=False)


# ---------------------------------------------------------------------------
# 2. Platform API CSRF and quote expiry
# ---------------------------------------------------------------------------


class TestPlatformApiSecurity:
    def test_account_csrf_utf8_and_non_string_expected(self):
        from flask import Flask, session
        from tools.platform_api.account_bp import _CSRF_SESSION_KEY, _csrf_ok

        app = Flask(__name__)
        app.secret_key = "test-key"
        with app.test_request_context("/", method="POST", data={"_csrf": "tok-é-α"}):
            session[_CSRF_SESSION_KEY] = "tok-é-α"
            assert _csrf_ok() is True

        with app.test_request_context("/", method="POST", data={"_csrf": "abc"}):
            session[_CSRF_SESSION_KEY] = 12345
            assert _csrf_ok() is False

    def test_is_quote_expired_edge_cases(self):
        from tools.platform_api.routes import _is_quote_expired

        now = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
        assert _is_quote_expired(None, now=now) is False
        assert _is_quote_expired("2026-06-15", now=now) is False
        assert _is_quote_expired("2026-06-14", now=now) is True
        assert _is_quote_expired("2026-06-15T12:00:01Z", now=now) is False
        assert _is_quote_expired("2026-06-15T11:59:59Z", now=now) is True
        assert _is_quote_expired(datetime.datetime(2026, 6, 15, 13, 0, tzinfo=datetime.timezone.utc), now=now) is False
        assert _is_quote_expired(datetime.datetime(2026, 6, 15, 11, 0, tzinfo=datetime.timezone.utc), now=now) is True
        # Fail closed on naive datetime, blank, or unparseable strings
        assert _is_quote_expired(datetime.datetime(2099, 1, 1, 0, 0), now=now) is True
        assert _is_quote_expired("2099-01-01T00:00:00", now=now) is True
        assert _is_quote_expired("", now=now) is True
        assert _is_quote_expired("not-a-date", now=now) is True

    def test_confirm_quote_returns_409_when_expired(self):
        from flask import Flask
        from shared.api_keys import APIKeyContext
        from shared.campaigns import Campaign
        from tools.platform_api import platform_api_bp
        from tools.platform_api import routes as api_routes
        from tools.platform_api.openapi_spec import build_spec

        spec = build_spec()
        assert "409" in spec["paths"]["/quotes/{quote_id}/confirm"]["post"]["responses"]

        app = Flask(__name__)
        app.register_blueprint(platform_api_bp)
        fake_ctx = APIKeyContext(
            key_id="k1",
            user_id="u1",
            role="member",
            prefix="rk_live_abcd",
            label="test",
            created_at=None,
            last_used_at=None,
            revoked_at=None,
        )
        expired_campaign = Campaign.from_row(
            {
                "id": "q-1",
                "user_id": "u1",
                "source_job_id": None,
                "candidate_indices": [],
                "target_name": "HER2",
                "target_context": "",
                "assay_type": "yeast_display",
                "affinity_goal_kd_nm": None,
                "timeline_weeks": None,
                "budget_band": "standard",
                "status": "QuoteSent",
                "ranomics_contact": None,
                "notes_internal": None,
                "created_at": None,
                "reviewed_at": None,
                "name": "Expired quote",
                "submission_source": "api",
                "quote_total_usd": 5000.0,
                "quote_valid_until": "2020-01-01",
            }
        )
        with (
            patch("shared.api_auth.resolve_token", return_value=fake_ctx),
            patch.object(api_routes, "_load_owned_campaign", return_value=expired_campaign),
        ):
            resp = app.test_client().post(
                "/api/v1/quotes/q-1/confirm",
                json={},
                headers={"Authorization": "Bearer rk_live_xxx"},
            )
        assert resp.status_code == 409
        body = resp.get_json()
        assert body["error"]["code"] == "quote_expired"


# ---------------------------------------------------------------------------
# 3. PDB normalizers (shared and backend/pdb_utils)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mod_name",
    ["shared.pipeline_normalize", "backend.pdb_utils.pipeline_normalize"],
)
class TestPdbNormalizers:
    def test_atom_mse_converts_to_met_and_renames_se_to_sd(self, mod_name, tmp_path):
        mod = importlib.import_module(mod_name)
        pdb = (
            "ATOM      1  N   MSE A   1       1.000   1.000   1.000  1.00 20.00           N\n"
            "ATOM      2  CA  MSE A   1       2.000   1.000   1.000  1.00 20.00           C\n"
            "ATOM      3  C   MSE A   1       3.000   1.000   1.000  1.00 20.00           C\n"
            "ATOM      4  O   MSE A   1       4.000   1.000   1.000  1.00 20.00           O\n"
            "ATOM      5 SE   MSE A   1       2.500   2.500   1.000  1.00 20.00          SE\n"
            "END\n"
        )
        src = tmp_path / "atom_mse.pdb"
        dst = tmp_path / "out.pdb"
        src.write_text(pdb, encoding="utf-8")
        mod.normalize_for_pipeline(str(src), str(dst), target_chain="A")
        out_text = dst.read_text(encoding="utf-8")
        assert "MET A" in out_text
        assert "MSE" not in out_text
        assert " SD  MET" in out_text
        assert "SE  " not in out_text

    def test_colliding_hetatm_mse_is_skipped_cleanly(self, mod_name, tmp_path):
        mod = importlib.import_module(mod_name)
        pdb = (
            "ATOM      1  N   ALA A   5       1.000   1.000   1.000  1.00 20.00           N\n"
            "ATOM      2  CA  ALA A   5       2.000   1.000   1.000  1.00 20.00           C\n"
            "ATOM      3  C   ALA A   5       3.000   1.000   1.000  1.00 20.00           C\n"
            "ATOM      4  O   ALA A   5       4.000   1.000   1.000  1.00 20.00           O\n"
            "HETATM    5  CA  MSE A   5       5.000   5.000   5.000  1.00 20.00           C\n"
            "END\n"
        )
        src = tmp_path / "collide.pdb"
        dst = tmp_path / "out.pdb"
        src.write_text(pdb, encoding="utf-8")
        mod.normalize_for_pipeline(str(src), str(dst), target_chain="A")
        out_text = dst.read_text(encoding="utf-8")
        assert "ALA A" in out_text
        assert "MSE" not in out_text

    def test_disordered_mse_se_atom_renames_and_blanks_single_altloc(self, mod_name, tmp_path):
        mod = importlib.import_module(mod_name)
        pdb = (
            "HETATM    1  N  AMSE A   1       1.000   1.000   1.000  1.00 20.00           N\n"
            "HETATM    2  CA AMSE A   1       2.000   1.000   1.000  1.00 20.00           C\n"
            "HETATM    3  C  AMSE A   1       3.000   1.000   1.000  1.00 20.00           C\n"
            "HETATM    4  O  AMSE A   1       4.000   1.000   1.000  1.00 20.00           O\n"
            "HETATM    5 SE  AMSE A   1       2.500   2.500   1.000  0.60 20.00          SE\n"
            "HETATM    6 SE  BMSE A   1       2.700   2.600   1.000  0.40 20.00          SE\n"
            "END\n"
        )
        src = tmp_path / "disordered_mse.pdb"
        dst = tmp_path / "out.pdb"
        src.write_text(pdb, encoding="utf-8")
        mod.normalize_for_pipeline(str(src), str(dst), target_chain="A")
        atom_lines = [ln for ln in dst.read_text(encoding="utf-8").splitlines() if ln.startswith("ATOM")]
        assert any(" SD  MET" in ln for ln in atom_lines), atom_lines
        # Column 17 (0-indexed 16) must be blank for EVERY written atom line.
        assert all(ln[16] == " " for ln in atom_lines), atom_lines

    def test_single_altloc_only_is_still_blanked(self, mod_name, tmp_path):
        mod = importlib.import_module(mod_name)
        pdb = (
            "ATOM      1  N  AALA A   1       1.000   1.000   1.000  0.50 20.00           N\n"
            "ATOM      2  CA AALA A   1       2.000   1.000   1.000  0.50 20.00           C\n"
            "ATOM      3  C  AALA A   1       3.000   1.000   1.000  0.50 20.00           C\n"
            "ATOM      4  O  AALA A   1       4.000   1.000   1.000  0.50 20.00           O\n"
            "END\n"
        )
        src = tmp_path / "single_alt.pdb"
        dst = tmp_path / "out.pdb"
        src.write_text(pdb, encoding="utf-8")
        mod.normalize_for_pipeline(str(src), str(dst), target_chain="A")
        atom_lines = [ln for ln in dst.read_text(encoding="utf-8").splitlines() if ln.startswith("ATOM")]
        assert len(atom_lines) == 4
        assert all(ln[16] == " " for ln in atom_lines), atom_lines


# ---------------------------------------------------------------------------
# 4. OpenDDE, RFD4, MPNN, ESMFold, Mosaic, and Composite Pipeline hardening
# ---------------------------------------------------------------------------


class TestGpuPipelineSecurity:
    def test_opendde_blocks_file_prefix_and_bad_ccd_and_allows_glycan(self, monkeypatch):
        from tools.opendde import _validate_ligand_code
        from tools.opendde import run_pipeline as od_rp

        assert _validate_ligand_code("FILE_/etc/passwd")[1] is not None
        assert _validate_ligand_code("file_secret.sdf")[1] is not None
        assert _validate_ligand_code("CCD_INVALID!BAD")[1] is not None
        assert _validate_ligand_code("CCD_atp")[1] is not None
        assert _validate_ligand_code("CCD_ATP")[1] is None
        assert _validate_ligand_code("CCD_NAG_BMA_MAN_NAG_FUC_GAL")[1] is None
        assert _validate_ligand_code("CCO")[1] is None
        assert _validate_ligand_code("CCO bad")[1] is not None

        err_file = od_rp._validate_runtime_spec(
            [{"name": "ok_job", "sequences": [{"ligand": {"ligand": "FILE_/etc/passwd", "count": 1}}]}]
        )
        assert err_file is not None and "FILE_" in err_file
        err_ccd = od_rp._validate_runtime_spec(
            [{"name": "ok_job", "sequences": [{"ligand": {"ligand": "CCD_bad!smiles", "count": 1}}]}]
        )
        assert err_ccd is not None and "CCD" in err_ccd
        err_lower_ccd = od_rp._validate_runtime_spec(
            [{"name": "ok_job", "sequences": [{"ligand": {"ligand": "CCD_atp", "count": 1}}]}]
        )
        assert err_lower_ccd is not None
        err_padded = od_rp._validate_runtime_spec(
            [{"name": "ok_job", "sequences": [{"ligand": {"ligand": " CCD_ATP ", "count": 1}}]}]
        )
        assert err_padded is not None
        # Strict allowlist blocks path-bearing / unexpected keys (msa, userCCD, msaPath, ion).
        assert od_rp._validate_runtime_spec([{"name": "ok", "sequences": [], "msa": "/etc/passwd"}]) is not None
        assert od_rp._validate_runtime_spec([{"name": "ok", "sequences": [{"ion": {"ion": "MG"}}]}]) is not None
        assert od_rp._validate_runtime_spec(
            [{"name": "ok", "sequences": [{"proteinChain": {"sequence": "ACDEF", "msaPath": "/etc/passwd"}}]}]
        ) is not None
        assert od_rp._validate_runtime_spec(
            [{"name": "ok", "sequences": [{"ligand": {"ligand": "CCD_ATP", "userCCD": "/etc/passwd"}}]}]
        ) is not None
        err_name = od_rp._validate_runtime_spec([{"name": "../escape", "sequences": []}])
        assert err_name is not None and "name" in err_name
        err_id = od_rp._validate_runtime_spec([{"id": "../escape"}])
        assert err_id is not None and "id" in err_id
        assert od_rp._validate_runtime_spec([{"id": "A"}]) is None
        # Empty sequences stays allowed (pinned by test_opendde_smoke.py).
        assert od_rp._validate_runtime_spec([{"name": "empty_ok", "sequences": []}]) is None

        monkeypatch.setenv("JOB_TOKEN", "tok")
        monkeypatch.setenv("WEBHOOK_URL", "https://x")
        monkeypatch.setenv("JOB_PAYLOAD", "{}")
        monkeypatch.setenv("WEBHOOK_HMAC_SECRET", "sec")
        clean = od_rp._clean_subproc_env()
        assert "JOB_TOKEN" not in clean
        assert "WEBHOOK_URL" not in clean
        assert "JOB_PAYLOAD" not in clean
        assert "WEBHOOK_HMAC_SECRET" not in clean

    def test_rfd4_numbering_yaml_and_hydra_overrides(self):
        from tools.rfd4 import numbering as rfd4_num
        from tools.rfd4 import run_pipeline as rfd4_rp

        with pytest.raises(rfd4_num.NumberingError):
            rfd4_num.format_hotspot_selection("A,B", 10, ("CA",))
        with pytest.raises(rfd4_num.NumberingError):
            rfd4_num.format_hotspot_selection("A", 10, ("CA\nX",))
        assert rfd4_num.format_hotspot_selection("A", 10, ("CA",)) == "sel('A/*/10/[CA]')"

        for bad in ("\x7f", "\u0085", "\u2028", "\u2029"):
            with pytest.raises(ValueError):
                rfd4_rp._yaml_dq(f"a{bad}b")
        assert rfd4_rp._yaml_dq("safe_value") == '"safe_value"'

        ok_override = (
            "generation.model.bb_ca.simulation_step_params.tsr_k=0.5 "
            "generation.model.local_latents.simulation_step_params.sc_scale_noise=1.2"
        )
        assert rfd4_rp._validate_hydra_overrides(ok_override) == ok_override.split()
        with pytest.raises(ValueError):
            rfd4_rp._validate_hydra_overrides("evil.key=1")
        with pytest.raises(ValueError):
            rfd4_rp._validate_hydra_overrides(
                "generation.model.bb_ca.simulation_step_params.tsr_k=true"
            )
        with pytest.raises(ValueError):
            rfd4_rp._validate_hydra_overrides(
                "generation.model.bb_ca.simulation_step_params.tsr_k=1e999"
            )

        src = (_REPO / "tools/rfd4/run_pipeline.py").read_text(encoding="utf-8")
        assert "_sweep(True)" in src

    def test_mpnn_blocks_flag_injection_and_strips_secrets(self, tmp_path, monkeypatch):
        from tools.mpnn import validate as mpnn_validate
        from tools.mpnn import run_pipeline as mpnn_rp

        inputs, err = mpnn_validate({"chains_to_design": "--bad"}, {})
        assert inputs is None and err is not None

        with pytest.raises(SystemExit):
            mpnn_rp._validate_chains_to_design("--flag")
        assert mpnn_rp._validate_chains_to_design("A B") == "A B"

        pdb = tmp_path / "target.pdb"
        pdb.write_text("ATOM      1  CA  ALA A   1       1.000   1.000   1.000\nEND\n", encoding="utf-8")
        monkeypatch.setenv("JOB_TOKEN", "tok")
        monkeypatch.setenv("WEBHOOK_URL", "https://x")
        monkeypatch.setenv("JOB_PAYLOAD", "{}")
        monkeypatch.setenv("WEBHOOK_HMAC_SECRET", "sec")
        captured: dict = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env") or {}
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(mpnn_rp.subprocess, "run", _fake_run)
        mpnn_rp.run_mpnn(pdb, "A B", 4, 0.1, tmp_path)
        assert "--pdb_path_chains=A B" in captured["cmd"]
        for secret_key in ("JOB_TOKEN", "WEBHOOK_URL", "JOB_PAYLOAD", "WEBHOOK_HMAC_SECRET"):
            assert secret_key not in captured["env"]

    def test_rfdiffusion_https_and_validation_guards(self, tmp_path, monkeypatch):
        df = (_REPO / "docker/rfdiffusion/Dockerfile.modal").read_text(encoding="utf-8")
        assert "http://files.ipd.uw.edu" not in df
        assert "https://files.ipd.uw.edu" in df

        monkeypatch.delitem(sys.modules, "pipeline_normalize", raising=False)
        monkeypatch.syspath_prepend(str(_REPO / "backend" / "pdb_utils"))
        rfd_rp = _load_module_from_path("_test_rfd_rp", "docker/rfdiffusion/run_pipeline.py")
        pdb = tmp_path / "target.pdb"
        pdb.write_text(
            "ATOM      1  N   ALA A   1       1.000   1.000   1.000  1.00 20.00           N\n"
            "ATOM      2  CA  ALA A   1       2.000   1.000   1.000  1.00 20.00           C\n"
            "ATOM      3  C   ALA A   1       3.000   1.000   1.000  1.00 20.00           C\n"
            "ATOM      4  O   ALA A   1       4.000   1.000   1.000  1.00 20.00           O\n"
            "END\n",
            encoding="utf-8",
        )
        ok_args = rfd_rp.build_hydra_args(
            {"target_chain": "A", "parameters": {"checkpoint": "Base_ckpt.pt", "num_designs": 2}},
            str(pdb),
        )
        assert any("Base_ckpt.pt" in a for a in ok_args)
        with pytest.raises(ValueError, match="checkpoint"):
            rfd_rp.build_hydra_args(
                {"target_chain": "A", "parameters": {"checkpoint": "../evil.pt", "num_designs": 2}},
                str(pdb),
            )
        with pytest.raises(ValueError, match="num_designs"):
            rfd_rp.build_hydra_args(
                {"target_chain": "A", "parameters": {"num_designs": True}},
                str(pdb),
            )
        with pytest.raises(ValueError, match="num_designs"):
            rfd_rp.build_hydra_args(
                {"target_chain": "A", "parameters": {"num_designs": 0}},
                str(pdb),
            )
        with pytest.raises(ValueError, match="noise_scale"):
            rfd_rp.build_hydra_args(
                {"target_chain": "A", "parameters": {"noise_scale": float("inf")}},
                str(pdb),
            )
        with pytest.raises(ValueError, match="noise_scale"):
            rfd_rp.build_hydra_args(
                {"target_chain": "A", "parameters": {"noise_scale": -0.5}},
                str(pdb),
            )

    def test_composite_pipelines_redact_secrets_and_stamp_metadata(self, tmp_path, monkeypatch):
        for rel in ("docker/pxdesign/run_pipeline.py", "docker/rfantibody/run_pipeline.py"):
            src = (_REPO / rel).read_text(encoding="utf-8")
            assert "logger.exception(" not in src, f"unredacted logger.exception in {rel}"

        for idx, rel in enumerate(
            (
                "docker/boltzgen/run_pipeline.py",
                "docker/boltzgen_turbo/run_pipeline.py",
                "docker/rfdiffusion/run_pipeline.py",
                "docker/bindcraft/run_pipeline.py",
            )
        ):
            mod = _load_module_from_path(f"_test_comp_rp_{idx}", rel)
            redacted = mod._redact_text(
                "Bearer SECRET_BEARER https://storage.example/f.pdb?token=TOP_SECRET_TOK&sig=XYZ"
            )
            assert "SECRET_BEARER" not in redacted
            assert "TOP_SECRET_TOK" not in redacted

        rfd_rp = _load_module_from_path("_test_rfd_smoke_fail", "docker/rfdiffusion/run_pipeline.py")
        smoke_path = tmp_path / "rfd_smoke.json"
        monkeypatch.setattr(rfd_rp, "SMOKE_RESULTS_PATH", str(smoke_path))
        monkeypatch.setenv("JOB_ID", "job-rfd-1")
        rfd_rp._write_smoke_failure(
            "compute",
            "download",
            "download failed https://s.example/a?token=SECRET123",
            runtime_seconds=17,
        )
        data = json.loads(smoke_path.read_text(encoding="utf-8"))
        assert data["provider_job_id"] == "job-rfd-1"
        assert data["runtime_seconds"] == 17
        assert "SECRET123" not in data["error"]["detail"]

        bg_rp = _load_module_from_path("_test_bg_smoke_fail", "docker/boltzgen/run_pipeline.py")
        bg_smoke = tmp_path / "bg_smoke.json"
        monkeypatch.setattr(bg_rp, "SMOKE_RESULTS_PATH", str(bg_smoke))
        monkeypatch.setenv("JOB_ID", "job-bg-1")
        bg_rp._write_smoke_failure(
            "compute",
            "download",
            "failed https://s.example/b?token=SECRET999",
            runtime_seconds=23,
        )
        bg_data = json.loads(bg_smoke.read_text(encoding="utf-8"))
        assert bg_data["provider_job_id"] == "job-bg-1"
        assert bg_data["runtime_seconds"] == 23
        assert "SECRET999" not in bg_data["error"]["detail"]

    @pytest.mark.parametrize(
        "pipeline_path",
        [
            "docker/bindcraft/run_pipeline.py",
            "docker/boltzgen/run_pipeline.py",
            "docker/boltzgen_turbo/run_pipeline.py",
            "docker/pxdesign/run_pipeline.py",
            "docker/rfantibody/run_pipeline.py",
            "docker/rfdiffusion/run_pipeline.py",
        ],
    )
    def test_all_composite_send_heartbeat_strip_query_and_redact_errors(
        self, pipeline_path, monkeypatch, caplog
    ):
        mod_name = "_test_hb_" + pipeline_path.split("/")[1]
        mod = _load_module_from_path(mod_name, pipeline_path)

        posted_urls: list[str] = []

        def _fake_post(url, **_kw):
            posted_urls.append(url)
            return SimpleNamespace(status_code=200)

        monkeypatch.setattr(mod.requests, "post", _fake_post)
        mod.send_heartbeat("", "j1", "running")
        assert posted_urls == []
        mod.send_heartbeat(
            "https://hub.example/webhooks/modal/job-1/tok;p=1?secret=LEAK123#frag",
            "j1",
            "running",
        )
        assert posted_urls == ["https://hub.example/webhooks/heartbeat"]

        def _fail_post(url, **_kw):
            raise RuntimeError(
                "POST failed https://hub.example/webhooks/modal/job-1/SECRET_TOK?sig=SECRET_SIG Bearer SUPER_SECRET"
            )

        monkeypatch.setattr(mod.requests, "post", _fail_post)
        with caplog.at_level("WARNING"):
            mod.send_heartbeat("https://hub.example/webhooks/modal/job-1/tok", "j1", "running")
        joined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "SECRET_TOK" not in joined
        assert "SECRET_SIG" not in joined
        assert "SUPER_SECRET" not in joined

    def test_bindcraft_post_webhook_guards_empty_url_and_writes_outcome(self, tmp_path, monkeypatch):
        bc_rp = _load_module_from_path("_test_bc_rp", "docker/bindcraft/run_pipeline.py")
        outcome_file = tmp_path / "webhook_outcome.json"
        monkeypatch.setattr(bc_rp, "_WEBHOOK_OUTCOME_PATH", str(outcome_file))
        bc_rp.post_webhook("", "j1", "pod1", {"candidates": []})
        outcome = json.loads(outcome_file.read_text(encoding="utf-8"))
        assert outcome["delivered"] is False
        assert "empty" in outcome["detail"]

    def test_pxdesign_fail_compute_raises_system_exit(self, tmp_path, monkeypatch):
        px_rp = _load_module_from_path("_test_px_rp", "docker/pxdesign/run_pipeline.py")
        smoke_file = tmp_path / "smoke_results.json"
        monkeypatch.setattr(px_rp, "SMOKE_RESULTS_PATH", str(smoke_file))
        with pytest.raises(SystemExit) as excinfo:
            px_rp.fail_compute("smoke", "boom", runtime_seconds=42)
        assert excinfo.value.code == 1
        data = json.loads(smoke_file.read_text(encoding="utf-8"))
        assert data["status"] == "FAILED"
        assert data["runtime_seconds"] == 42

    def test_mosaic_download_redacts_query_token(self, tmp_path, monkeypatch):
        import requests
        from tools.mosaic import run_pipeline as mp

        secret_url = "https://storage.example/bucket/target.pdb?token=SUPER_SECRET_TOKEN_XYZ"

        def _boom(*_args, **_kwargs):
            resp = SimpleNamespace(status_code=403)
            raise requests.HTTPError(f"403 Client Error for url: {secret_url}", response=resp)

        monkeypatch.setattr(mp.requests, "get", _boom)
        captured: list[str] = []

        def _fake_fail(bucket, check, detail, **_kw):
            captured.append(detail)
            raise SystemExit(1)

        monkeypatch.setattr(mp, "_fail", _fake_fail)
        with pytest.raises(SystemExit):
            mp._download_structure(secret_url, tmp_path / "t.pdb", "target")
        assert captured
        assert "SUPER_SECRET_TOKEN_XYZ" not in captured[0]
        assert "HTTP 403" in captured[0]


# ---------------------------------------------------------------------------
# 5. All 18 Modal wrappers — parity, redaction, containment, timeout kill
# ---------------------------------------------------------------------------


class TestAll18ModalWrappers:
    def test_start_beat_ast_identical_across_all_18_apps(self):
        def _fn_dump(rel: str) -> str:
            tree = ast.parse((_REPO / rel).read_text(encoding="utf-8"))
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_start_beat")
            return ast.dump(fn)

        baseline = _fn_dump("tools/af2/modal_app.py")
        for rel in _ALL_18_MODAL_APPS:
            assert _fn_dump(rel) == baseline, f"_start_beat AST drift in {rel}"

    @pytest.mark.parametrize("rel", _ALL_18_MODAL_APPS)
    def test_wrapper_helpers_redact_and_reject_stale_smoke(self, rel):
        mod = _load_module_from_path(f"_modal_{rel.replace('/', '_').replace('.', '_')}", rel)

        redacted = mod._redact_webhook_url("https://hub.example/webhooks/modal/secret-token?sig=abc")
        assert "secret-token" not in redacted
        assert "sig=abc" not in redacted
        assert redacted == "https://hub.example/webhooks/modal/***"

        stale_payload = {"status": "COMPLETED", "provider_job_id": "other-job"}
        loaded = mod._verify_smoke_result(stale_payload, "expected-job")
        assert loaded is not None
        assert loaded["status"] == "FAILED"
        assert loaded["error"]["check"] == "stale_smoke_result"

        ok_payload = {"status": "COMPLETED", "provider_job_id": "expected-job"}
        assert mod._verify_smoke_result(ok_payload, "expected-job") == ok_payload

        # Every wrapper must reserve at least 120s below _MAX_SESSION_S and anchor t0 before _start_beat.
        src = (_REPO / rel).read_text(encoding="utf-8")
        assert "_MAX_SESSION_S - 120" in src, f"{rel} missing 120s timeout margin"
        assert "t0 = time.monotonic()" in src, f"{rel} missing monotonic t0 anchor"
        assert src.index("t0 = time.monotonic()") < src.index("_start_beat(env)"), (
            f"{rel} must anchor t0 before _start_beat(env)"
        )

    def test_wait_with_timeout_kills_process_and_deducts_started_at(self):
        import time

        mod = _load_module_from_path("_modal_af2_timeout", "tools/af2/modal_app.py")
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        rc, timed_out = mod._wait_with_timeout(proc, timeout=0.15, grace_s=1)
        assert rc == 124
        assert timed_out is True

        # started_at deducts elapsed time since container entry
        seen_timeouts: list[float] = []

        class _FakeProc:
            pid = 12345

            def wait(self, timeout=None):
                seen_timeouts.append(timeout)
                return 0

        rc2, to2 = mod._wait_with_timeout(
            _FakeProc(), timeout=300, started_at=time.monotonic() - 10.0, grace_s=1
        )
        assert (rc2, to2) == (0, False)
        assert 285.0 <= seen_timeouts[0] <= 291.0

    def test_terminate_process_group_escalates_sigkill_for_surviving_grandchild(self, monkeypatch):
        import signal as _sig

        mod = _load_module_from_path("_modal_af2_pgkill", "tools/af2/modal_app.py")
        signals_sent: list[int] = []
        alive_checks = {"n": 0}

        class _ExitedParentProc:
            pid = 99999

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        def _fake_killpg(proc, sig):
            signals_sent.append(sig)

        kill_sig = getattr(_sig, "SIGKILL", None)

        def _fake_alive(_pgid):
            alive_checks["n"] += 1
            # Stay alive until SIGKILL escalation is sent.
            return kill_sig not in signals_sent

        monkeypatch.setattr(mod, "_kill_process_group", _fake_killpg)
        monkeypatch.setattr(mod, "_process_group_alive", _fake_alive)
        mod._terminate_process_group(_ExitedParentProc(), grace_s=0.05)
        assert signals_sent == [_sig.SIGTERM, kill_sig]

    def test_germinal_modal_app_defaults_job_tier_to_vhh(self):
        mod = _load_module_from_path("_modal_germinal_tier", "tools/germinal/modal_app.py")
        env = mod._build_run_env({"job_id": "g-1"})
        assert env["JOB_TIER"] == "vhh"

    def test_esmfold2_aggregate_handles_nonzero_exit_missing_smoke_and_mixed_timeouts(self):
        from tools.esmfold2_design.modal_app import _aggregate

        timed_out_child = {
            "exit_code": 124,
            "timed_out": True,
            "runtime_seconds": 5280,
            "raw_tgz_volume_path": "/raw/seed0_j1.tgz",
            "smoke_result": {
                "status": "FAILED",
                "runtime_seconds": 5280,
                "error": {"bucket": "modal_timeout", "check": "subprocess_timeout", "detail": "timed out"},
            },
        }
        all_to = _aggregate([(0, timed_out_child), (1, timed_out_child)], [], {"job_id": "j1", "tier": "design"})
        assert all_to["timed_out"] is True
        assert all_to["exit_code"] == 124
        assert all_to["smoke_result"]["runtime_seconds"] == 10560
        assert all_to["smoke_result"]["error"]["bucket"] == "modal_timeout"

        # Mixed timeout: seed 0 timed out in _run_one_seed, seed 1 timed out in _gather_children.
        mixed_to = _aggregate(
            [(0, timed_out_child)],
            [(1, "no result within the orchestrator's 6000s child budget (TimeoutError)")],
            {"job_id": "j-mixto", "tier": "design"},
        )
        assert mixed_to["timed_out"] is True
        assert mixed_to["exit_code"] == 124

        # Child with smoke_result=None must be treated as failed, not succeeded.
        empty_child = {"exit_code": 0, "timed_out": False, "runtime_seconds": 90, "smoke_result": None}
        all_empty = _aggregate([(0, empty_child)], [], {"job_id": "j-empty", "tier": "design"})
        assert all_empty["exit_code"] == 1
        assert all_empty["timed_out"] is False
        assert all_empty["smoke_result"]["seeds_succeeded"] == 0
        assert all_empty["smoke_result"]["seeds_failed"] == 1
        assert all_empty["smoke_result"]["runtime_seconds"] == 90

        good_child = {
            "exit_code": 0,
            "timed_out": False,
            "runtime_seconds": 600,
            "raw_tgz_volume_path": "/raw/seed0_j2.tgz",
            "smoke_result": {
                "status": "COMPLETED",
                "designs_total": 2,
                "designs_completed": 2,
                "n_failures": 0,
                "n_upload_failures": 0,
                "runtime_seconds": 600,
                "designs": [{"iptm": 0.85, "name": "seed0_d0"}],
                "candidates": [{"sequence": "MKT", "scores": {"ipTM": 0.85}}],
            },
        }
        mixed = _aggregate([(0, good_child), (1, timed_out_child)], [], {"job_id": "j2", "tier": "design"})
        assert mixed["exit_code"] == 0
        assert mixed["timed_out"] is False
        assert mixed["runtime_seconds"] == 5880
        assert mixed["smoke_result"]["seeds_succeeded"] == 1
        assert mixed["smoke_result"]["seeds_failed"] == 1
        assert mixed["smoke_result"]["runtime_seconds"] == 5880
        assert mixed["smoke_result"]["wall_clock_seconds"] == 5280
