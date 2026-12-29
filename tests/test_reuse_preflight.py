"""Tests for reuse-token verification (gap 2) and full-clone ``job:`` preflight.

Non-``job:`` reuse tokens (``target:``/``handoff:``/``resample:``) stage PDB
bytes that skip upload-boundary inspection + hard-gate;
``app._verify_reuse_pdb_bytes`` re-runs that gate on the resolved bytes so a
mismatch is flagged upfront instead of crashing 30-60 min into a Modal run.
``resample:`` in particular pipes a fold model's predicted PDB straight into
MPNN. Full-clone ``job:`` submits resolve, inspect, and run preflight
pre-``create_job`` so ``inputs["_preflight"]`` is persisted consistently with
fresh uploads.

The ``_verify_reuse_pdb_bytes`` unit tests import ``app`` directly (no
``create_app``); ``TestFullCloneSubmitPersistsPreflight`` exercises
``create_app()`` offline with mocked storage, Supabase, and Modal.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import app as app_mod
import blueprints.tools as tools_mod

pytestmark = pytest.mark.usefixtures("isolate_supabase")


def _atom_line(serial, name, chain, resnum, x):
    elem = name[0].rjust(2)
    aname = f" {name:<3s}" if len(name) < 4 else name[:4]
    return (
        f"ATOM  {serial:5d} {aname} ALA "
        f"{chain:1s}{resnum:4d}    "
        f"{x:8.3f}{1.0:8.3f}{1.0:8.3f}{1.0:6.2f}{10.0:6.2f}          {elem}\n"
    )


def _chain_pdb(chain_id, residues) -> bytes:
    lines = ["HEADER    SYNTHETIC\n"]
    serial = 0
    for i, rn in enumerate(residues):
        xb = float(i * 4.0)
        for nm, off in [("N", 0.0), ("CA", 1.0), ("C", 2.0), ("O", 3.0)]:
            serial += 1
            lines.append(_atom_line(serial, nm, chain_id, rn, xb + off))
    lines.append("END\n")
    return "".join(lines).encode()


def _two_chain_pdb(a_res, b_res, b_chain="B") -> bytes:
    a = [ln for ln in _chain_pdb("A", a_res).decode().splitlines() if ln.startswith("ATOM")]
    b = [ln for ln in _chain_pdb(b_chain, b_res).decode().splitlines() if ln.startswith("ATOM")]
    return ("HEADER    TWOCHAIN\n" + "\n".join(a + b) + "\nEND\n").encode()


def _adapter(slug):
    return SimpleNamespace(slug=slug)


CLEAN_100 = _chain_pdb("A", list(range(1, 101)))


# ---------------------------------------------------------------------------
# Non-preflight tools (e.g. MPNN — the resample: target): inspection only
# ---------------------------------------------------------------------------

def test_clean_bytes_no_target_chain_pass():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("mpnn"), CLEAN_100,
        target_chain="", hotspots=[], filename="predicted.pdb",
    )
    assert err is None


def test_garbage_bytes_rejected():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("mpnn"), b"not a pdb at all\n",
        target_chain="", hotspots=[], filename="predicted.pdb",
    )
    assert err is not None


def test_empty_bytes_rejected():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("mpnn"), b"",
        target_chain="", hotspots=[], filename="predicted.pdb",
    )
    assert err is not None


def test_mpnn_design_chain_present_passes():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("mpnn"), CLEAN_100,
        target_chain="A", hotspots=[], filename="predicted.pdb",
    )
    assert err is None


def test_mpnn_design_chain_absent_rejected():
    # resample chain: user asked MPNN to design chain B but the predicted
    # PDB only has chain A -> caught upfront.
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("mpnn"), CLEAN_100,
        target_chain="B", hotspots=[], filename="predicted.pdb",
    )
    assert err is not None
    assert "B" in err


# ---------------------------------------------------------------------------
# Binder tools: full hard-gate runs on the reused bytes
# ---------------------------------------------------------------------------

def test_binder_clean_target_passes():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("rfdiffusion"), CLEAN_100,
        target_chain="A", hotspots=[40, 60], filename="clone.pdb",
    )
    assert err is None


def test_binder_oversized_target_rejected():
    big = _chain_pdb("A", list(range(1, 551)))   # 550 aa > rfdiffusion cap 500
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("rfdiffusion"), big,
        target_chain="A", hotspots=[100, 200], filename="clone.pdb",
    )
    assert err is not None
    assert "GPU envelope" in err or "out of memory" in err.lower()


def test_binder_hotspot_out_of_range_rejected():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("rfdiffusion"), CLEAN_100,   # residues 1..100
        target_chain="A", hotspots=[500], filename="clone.pdb",
    )
    assert err is not None
    assert "500" in err


# ---------------------------------------------------------------------------
# boltz2 reuse: sequence-position semantics + multi-chain
# ---------------------------------------------------------------------------

def test_boltz2_reuse_seq_position_hotspot_out_of_range_rejected():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("boltz2"), CLEAN_100,
        target_chain="A", hotspots=[200], filename="clone.pdb",
    )
    assert err is not None
    assert "200" in err


def test_boltz2_reuse_multi_chain_rejected():
    data = _two_chain_pdb(list(range(1, 101)), list(range(1, 81)))
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("boltz2"), data,
        target_chain="A", hotspots=[], filename="clone.pdb",
    )
    assert err is not None
    assert "B" in err


def test_boltz2_reuse_clean_single_chain_passes():
    err = app_mod._verify_reuse_pdb_bytes(
        _adapter("boltz2"), CLEAN_100,
        target_chain="A", hotspots=[5, 50], filename="clone.pdb",
    )
    assert err is None


# ---------------------------------------------------------------------------
# Combined-complex binder size derivation (drives boltz2 / pxdesign caps)
# ---------------------------------------------------------------------------

def test_size_params_derive_binder_from_boltz2_sequences():
    bmax, _ = app_mod._parse_preflight_size_params(
        {"binder_sequences": [
            {"name": "a", "sequence": "A" * 120},
            {"name": "b", "sequence": "A" * 250},
        ]}
    )
    assert bmax == 250  # longest binder


def test_size_params_derive_binder_from_pxdesign_length():
    bmax, _ = app_mod._parse_preflight_size_params({"binder_length": "140"})
    assert bmax == 140


def test_size_params_prefer_binder_length_max_when_present():
    bmax, _ = app_mod._parse_preflight_size_params(
        {"binder_length_max": "90", "binder_length": "140"}
    )
    assert bmax == 90  # explicit max wins over the fallbacks


# ---------------------------------------------------------------------------
# Panel parity (gap 3): pxdesign + boltz2 forms now render the rich preflight
# panel. Membership in _PREFLIGHT_PANEL_FORMS is what flips a submit-side
# hard-gate rejection from the plain ``error`` string to the verdict UI, and
# it is what tells the rest of the form to mount preflight.js for live
# feedback. Lock the membership so a future refactor can't silently drop a
# tool back to the plain-error path.
# ---------------------------------------------------------------------------

def test_pxdesign_and_boltz2_are_panel_forms():
    assert "pxdesign" in tools_mod._PREFLIGHT_PANEL_FORMS
    assert "boltz2" in tools_mod._PREFLIGHT_PANEL_FORMS


def test_original_binder_tools_remain_panel_forms():
    for slug in ("rfantibody", "rfdiffusion", "bindcraft", "boltzgen"):
        assert slug in tools_mod._PREFLIGHT_PANEL_FORMS


def test_every_preflight_tool_has_a_panel():
    # The item-3 goal: every PDB tool with a preflight evaluator also gives
    # live panel feedback, so none silently lands on the plain-error path by
    # omission. The fallback branch in tool_submit stays as a defensive net.
    from shared.pdb_preflight import PREFLIGHT_TOOLS

    assert PREFLIGHT_TOOLS <= tools_mod._PREFLIGHT_PANEL_FORMS


# ---------------------------------------------------------------------------
# Full-clone ``reuse_pdb_token="job:..."`` submit tests (non-Mosaic)
# ---------------------------------------------------------------------------


def _chain_cif(chain_id, residues) -> bytes:
    header = [
        "data_clone_cif",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_alt_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_entity_id",
        "_atom_site.label_seq_id",
        "_atom_site.pdbx_PDB_ins_code",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_atom_id",
        "_atom_site.pdbx_PDB_model_num",
    ]
    rows = []
    idx = 1
    for i, rn in enumerate(residues, start=1):
        xb = float(i * 4.0)
        for nm, off in (("N", 0.0), ("CA", 1.0), ("C", 2.0), ("O", 3.0)):
            elem = nm[0]
            rows.append(
                f"ATOM {idx} {elem} {nm} . ALA {chain_id} 1 {i} ? "
                f"{xb + off:.3f} 1.000 1.000 1.00 10.00 {rn} ALA {chain_id} {nm} 1"
            )
            idx += 1
    return ("\n".join(header + rows) + "\n").encode("utf-8")


class TestFullCloneSubmitPersistsPreflight:
    @pytest.fixture
    def clone_app(self, monkeypatch):
        monkeypatch.setenv("FLAG_TOOL_RFDIFFUSION", "on")
        monkeypatch.setenv("FLAG_TOOL_MPNN", "on")
        monkeypatch.setenv("FLAG_TOOL_PROTEINA", "on")
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        from app import create_app

        flask_app = create_app()
        flask_app.config["TESTING"] = True
        return flask_app

    def _login(self, client, email="clone@example.com"):
        with client.session_transaction() as sess:
            sess["user_email"] = email

    def _ctx(self, user_id="u-clone", balance=100):
        return SimpleNamespace(
            user_id=user_id, tier="free", balance=balance, email="clone@example.com"
        )

    def _rfdiff_form(self, token="job:job-prior-1", **extra):
        data = {
            "preset": "pilot",
            "target_chain": "A",
            "hotspot_residues": "40,60",
            "binder_length_min": "55",
            "binder_length_max": "65",
            "num_designs": "2",
            "reuse_pdb_token": token,
        }
        data.update(extra)
        return data

    def test_rfdiffusion_full_clone_persists_preflight_and_renders_pdb_ready(self, clone_app):
        from decimal import Decimal
        from unittest.mock import patch

        client = clone_app.test_client()
        self._login(client)
        prior = SimpleNamespace(
            id="job-prior-1",
            user_id="u-clone",
            inputs={
                "_pdb_storage_path": "u-clone/job-prior-1/antigen.pdb",
                "_pdb_filename": "antigen.pdb",
            },
        )
        captured: dict = {}
        uploaded: list[dict] = []

        def fake_upload(**kw):
            uploaded.append(kw)
            return f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-rfd-clone",
                job_token="tok-rfd-clone",
                tool=kwargs["tool"],
                preset=kwargs["preset"],
                inputs=kwargs["inputs"],
            )

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-rfd"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior) as mock_get, \
                patch("blueprints.tools.download_input", return_value=CLEAN_100) as mock_dl, \
                patch("shared.storage.download_input") as mock_storage_dl, \
                patch("blueprints.tools.copy_input") as mock_copy, \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.presigned_input_url",
                      side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs") as mock_update, \
                patch("blueprints.tools.set_modal_call"), \
                patch("blueprints.tools._verify_reuse_pdb_bytes") as mock_verify, \
                patch.object(clone_app.modal_client, "submit",
                             return_value={"function_call_id": "fc-rfd"}):
            resp = client.post(
                "/tools/rfdiffusion/submit",
                data=self._rfdiff_form(),
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        mock_get.assert_called_once_with("job-prior-1", user_id="u-clone")
        mock_dl.assert_called_once_with("u-clone/job-prior-1/antigen.pdb")
        mock_storage_dl.assert_not_called()
        mock_copy.assert_not_called()
        mock_verify.assert_not_called()
        assert [(u["filename"], u["content_type"], u["data"]) for u in uploaded] == [
            ("antigen.pdb", "chemical/x-pdb", CLEAN_100),
        ]

        pf = captured["inputs"]["_preflight"]
        assert pf["kind"] in ("ready", "ready_with_fallback")
        assert pf["ok"] is True
        assert pf["source_label"] == "antigen.pdb"
        assert pf["target_chain"] == "A"
        assert pf["residues_kept_on_target_chain"] == 100
        assert pf["hotspots"]["surviving"] == [40, 60]
        assert mock_update.call_args.args[1]["_preflight"] == pf

        job = SimpleNamespace(
            id="job-rfd-clone",
            user_id="u-clone",
            tool="rfdiffusion",
            preset="pilot",
            status="running",
            name="RFdiffusion clone",
            created_at="2026-12-24T00:00:00Z",
            started_at="2026-12-24T00:00:05Z",
            completed_at=None,
            actual_credits=0,
            gpu_seconds_used=0,
            modal_function_call_id="fc-rfd",
            campaign_label=None,
            target_id=None,
            inputs=captured["inputs"],
            result=None,
            error=None,
            error_message=None,
            progress_log=[],
            partial_candidates=[],
            share_token=None,
            is_public=False,
        )
        with patch("blueprints.jobs.load_user_context", return_value=self._ctx()), \
                patch("blueprints.jobs.get_job", return_value=job), \
                patch("blueprints.jobs.cofold_scores_for_source", return_value={}), \
                patch("shared.wallet.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}):
            page = client.get("/jobs/job-rfd-clone")
        assert page.status_code == 200
        body = " ".join(page.get_data(as_text=True).split())
        assert "PDB ready" in body
        assert "antigen.pdb" in body
        assert "100 residues" in body

    def test_rfdiffusion_full_clone_from_cif_converts_once_and_persists_preflight(self, clone_app):
        from decimal import Decimal
        from unittest.mock import patch

        client = clone_app.test_client()
        self._login(client)
        cif_bytes = _chain_cif("A", list(range(1, 101)))
        prior = SimpleNamespace(
            id="job-mosaic-src",
            user_id="u-clone",
            inputs={
                "_pdb_storage_path": "u-clone/job-mosaic-src/target.cif",
                "_pdb_filename": "target.cif",
            },
        )
        captured: dict = {}
        uploaded: list[dict] = []
        seen_inspect: list[tuple[bytes, str]] = []

        real_inspect = tools_mod.inspect_pdb_bytes
        real_convert = tools_mod.convert_cif_to_pdb_bytes

        def spy_inspect(raw, filename=""):
            seen_inspect.append((raw, filename))
            return real_inspect(raw, filename=filename)

        def fake_upload(**kw):
            uploaded.append(kw)
            return f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-rfd-from-cif",
                job_token="tok-rfd-cif",
                tool=kwargs["tool"],
                preset=kwargs["preset"],
                inputs=kwargs["inputs"],
            )

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-cif"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior) as mock_get, \
                patch("blueprints.tools.download_input", return_value=cif_bytes) as mock_dl, \
                patch("blueprints.tools.inspect_pdb_bytes", side_effect=spy_inspect), \
                patch("blueprints.tools.convert_cif_to_pdb_bytes", side_effect=real_convert) as mock_conv, \
                patch("blueprints.tools.copy_input") as mock_copy, \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.presigned_input_url",
                      side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs") as mock_update, \
                patch("blueprints.tools.set_modal_call"), \
                patch("blueprints.tools._verify_reuse_pdb_bytes") as mock_verify, \
                patch.object(clone_app.modal_client, "submit",
                             return_value={"function_call_id": "fc-rfd-cif"}):
            resp = client.post(
                "/tools/rfdiffusion/submit",
                data=self._rfdiff_form(token="job:job-mosaic-src"),
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        assert seen_inspect == [(cif_bytes, "target.cif")]
        mock_get.assert_called_once_with("job-mosaic-src", user_id="u-clone")
        mock_dl.assert_called_once_with("u-clone/job-mosaic-src/target.cif")
        mock_conv.assert_called_once()
        mock_copy.assert_not_called()
        mock_verify.assert_not_called()
        assert len(uploaded) == 1
        assert uploaded[0]["filename"] == "target.pdb"
        assert uploaded[0]["content_type"] == "chemical/x-pdb"
        assert b"ATOM" in uploaded[0]["data"]

        pf = captured["inputs"]["_preflight"]
        assert pf["source_label"] == "target.pdb"
        assert pf["residues_kept_on_target_chain"] == 100
        assert mock_update.call_args.args[1]["_pdb_filename"] == "target.pdb"
        assert mock_update.call_args.args[1]["_preflight"] == pf

    def test_rfdiffusion_full_clone_rejections_release_hold_without_creating_job(self, clone_app):
        from decimal import Decimal
        from unittest.mock import patch
        from shared.pdb_inspect import CifConversionError
        from shared.storage import StorageError

        client = clone_app.test_client()
        self._login(client)
        prior_pdb = SimpleNamespace(
            id="job-prior-1",
            user_id="u-clone",
            inputs={
                "_pdb_storage_path": "u-clone/job-prior-1/antigen.pdb",
                "_pdb_filename": "antigen.pdb",
            },
        )
        prior_cif = SimpleNamespace(
            id="job-prior-cif",
            user_id="u-clone",
            inputs={
                "_pdb_storage_path": "u-clone/job-prior-cif/bad.cif",
                "_pdb_filename": "bad.cif",
            },
        )
        big_pdb = _chain_pdb("A", list(range(1, 551)))
        cif_bytes = _chain_cif("A", list(range(1, 101)))

        def _post(form_data, *, prior, dl_value=None, dl_exc=None, conv_exc=None, hold_id="hold-1"):
            dl_kwargs = {"side_effect": dl_exc} if dl_exc else {"return_value": dl_value}
            conv_ctx = (
                patch("blueprints.tools.convert_cif_to_pdb_bytes", side_effect=conv_exc)
                if conv_exc
                else patch("blueprints.tools.convert_cif_to_pdb_bytes", wraps=tools_mod.convert_cif_to_pdb_bytes)
            )
            with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                    patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                    patch("shared.wallet_guard.get_or_create_wallet",
                          return_value={"balance_usd": 25, "wallet_frozen": False}), \
                    patch("shared.wallet_guard.wallet_preflight",
                          return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                    patch("shared.wallet_guard.open_live_run", return_value=hold_id), \
                    patch("shared.wallet_guard.wallet_release_hold") as guard_rel, \
                    patch("blueprints.tools.wallet_release_hold") as tools_rel, \
                    patch("blueprints.tools.get_or_create_wallet",
                          return_value={"balance_usd": 25, "wallet_frozen": False}), \
                    patch("blueprints.tools.get_job", return_value=prior) as mock_get, \
                    patch("blueprints.tools.download_input", **dl_kwargs) as mock_dl, \
                    conv_ctx, \
                    patch("blueprints.tools.create_job") as mock_create, \
                    patch.object(clone_app.modal_client, "submit") as mock_submit:
                resp = client.post(
                    "/tools/rfdiffusion/submit",
                    data=form_data,
                    content_type="multipart/form-data",
                )
            mock_create.assert_not_called()
            mock_submit.assert_not_called()
            return resp, mock_get, mock_dl, guard_rel, tools_rel

        # Missing/unowned job:
        r, mg, mdl, gr, _ = _post(self._rfdiff_form(token="job:other-user"), prior=None, hold_id="h-miss")
        assert r.status_code == 200
        assert "Could not find the reused structure." in r.get_data(as_text=True)
        mg.assert_called_once_with("other-user", user_id="u-clone")
        mdl.assert_not_called()
        gr.assert_called_once_with("h-miss", reason="view_early_return")

        # Blank id after job:
        r, mg, mdl, gr, _ = _post(self._rfdiff_form(token="job:   "), prior=prior_pdb, hold_id="h-blank")
        assert r.status_code == 200
        mg.assert_not_called()
        mdl.assert_not_called()
        gr.assert_called_once_with("h-blank", reason="view_early_return")

        # StorageError:
        r, _, _, gr, _ = _post(self._rfdiff_form(), prior=prior_pdb, dl_exc=StorageError("gone"), hold_id="h-st")
        assert r.status_code == 200
        assert "Could not load the reused structure from storage." in r.get_data(as_text=True)
        gr.assert_called_once_with("h-st", reason="view_early_return")

        # Corrupt PDB:
        r, _, _, gr, _ = _post(self._rfdiff_form(), prior=prior_pdb, dl_value=b"not a pdb\n", hold_id="h-bad")
        assert r.status_code == 200
        gr.assert_called_once_with("h-bad", reason="view_early_return")

        # Wrong chain:
        r, _, _, gr, _ = _post(self._rfdiff_form(target_chain="B"), prior=prior_pdb, dl_value=CLEAN_100, hold_id="h-ch")
        assert r.status_code == 200
        assert "B" in r.get_data(as_text=True)
        gr.assert_called_once_with("h-ch", reason="view_early_return")

        # Out-of-range hotspot:
        r, _, _, gr, _ = _post(self._rfdiff_form(hotspot_residues="500"), prior=prior_pdb, dl_value=CLEAN_100, hold_id="h-hs")
        assert r.status_code == 200
        assert "500" in r.get_data(as_text=True)
        gr.assert_called_once_with("h-hs", reason="view_early_return")

        # CIF conversion error:
        r, _, _, gr, _ = _post(
            self._rfdiff_form(token="job:job-prior-cif"),
            prior=prior_cif,
            dl_value=cif_bytes,
            conv_exc=CifConversionError("Could not convert mmCIF."),
            hold_id="h-cif",
        )
        assert r.status_code == 200
        assert "Could not convert mmCIF." in r.get_data(as_text=True)
        gr.assert_called_once_with("h-cif", reason="view_early_return")

        # Hard-gate preflight failure (oversized target):
        r, _, _, _, tr = _post(self._rfdiff_form(hotspot_residues="100,200"), prior=prior_pdb, dl_value=big_pdb, hold_id="h-big")
        assert r.status_code == 200
        body = " ".join(r.get_data(as_text=True).split())
        assert "Can&#39;t run this target as-is" in body or "Can't run this target as-is" in body
        tr.assert_called_once_with("h-big", reason="preflight_failed")

    def test_non_preflight_tool_full_clone_skips_preflight_blob_and_gates_chain(self, clone_app):
        from decimal import Decimal
        from unittest.mock import patch

        client = clone_app.test_client()
        self._login(client)
        prior = SimpleNamespace(
            id="job-mpnn-src",
            user_id="u-clone",
            inputs={
                "_pdb_storage_path": "u-clone/job-mpnn-src/backbone.pdb",
                "_pdb_filename": "backbone.pdb",
            },
        )
        captured: dict = {}
        uploaded: list[dict] = []

        def fake_upload(**kw):
            uploaded.append(kw)
            return f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-mpnn-clone",
                job_token="tok-mpnn-clone",
                tool=kwargs["tool"],
                preset=kwargs["preset"],
                inputs=kwargs["inputs"],
            )

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.wallet_reserve_hold", return_value="hold-mpnn"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior) as mock_get, \
                patch("blueprints.tools.download_input", return_value=CLEAN_100) as mock_dl, \
                patch("shared.storage.download_input") as mock_storage_dl, \
                patch("blueprints.tools.copy_input") as mock_copy, \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.presigned_input_url",
                      side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs"), \
                patch("blueprints.tools.set_modal_call"), \
                patch("blueprints.tools._verify_reuse_pdb_bytes") as mock_verify, \
                patch.object(clone_app.modal_client, "submit",
                             return_value={"function_call_id": "fc-mpnn"}):
            resp = client.post(
                "/tools/mpnn/submit",
                data={
                    "preset": "standalone",
                    "chains_to_design": "A",
                    "num_seq_per_target": "4",
                    "sampling_temp": "0.1",
                    "reuse_pdb_token": "job:job-mpnn-src",
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        assert "_preflight" not in captured["inputs"]
        mock_get.assert_called_once_with("job-mpnn-src", user_id="u-clone")
        mock_dl.assert_called_once_with("u-clone/job-mpnn-src/backbone.pdb")
        mock_storage_dl.assert_not_called()
        mock_copy.assert_not_called()
        mock_verify.assert_not_called()
        assert [(u["filename"], u["content_type"], u["data"]) for u in uploaded] == [
            ("backbone.pdb", "chemical/x-pdb", CLEAN_100),
        ]

        # Wrong chain on non-PREFLIGHT_TOOLS clone is still rejected before create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.wallet_reserve_hold", return_value="hold-mpnn-bad"), \
                patch("shared.wallet_guard.wallet_release_hold") as guard_rel, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior), \
                patch("blueprints.tools.download_input", return_value=CLEAN_100), \
                patch("blueprints.tools.create_job") as mock_create, \
                patch.object(clone_app.modal_client, "submit") as mock_submit:
            resp_bad = client.post(
                "/tools/mpnn/submit",
                data={
                    "preset": "standalone",
                    "chains_to_design": "B",
                    "num_seq_per_target": "4",
                    "sampling_temp": "0.1",
                    "reuse_pdb_token": "job:job-mpnn-src",
                },
                content_type="multipart/form-data",
            )
        assert resp_bad.status_code == 200
        assert "B" in resp_bad.get_data(as_text=True)
        mock_create.assert_not_called()
        mock_submit.assert_not_called()
        guard_rel.assert_called_once_with("hold-mpnn-bad", reason="view_early_return")

    def test_full_clone_multichain_proteina_second_chain_hotspot_persists_preflight(self, clone_app):
        from decimal import Decimal
        from unittest.mock import patch

        client = clone_app.test_client()
        self._login(client)
        two_chain_pdb = _two_chain_pdb(list(range(1, 101)), list(range(200, 301)))
        prior = SimpleNamespace(
            id="job-prot-1",
            user_id="u-clone",
            inputs={
                "_pdb_storage_path": "u-clone/job-prot-1/dimer.pdb",
                "_pdb_filename": "dimer.pdb",
            },
        )
        captured: dict = {}
        uploaded: list[dict] = []

        def fake_upload(**kw):
            uploaded.append(kw)
            return f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-prot-clone",
                job_token="tok-prot-clone",
                tool=kwargs["tool"],
                preset=kwargs["preset"],
                inputs=kwargs["inputs"],
            )

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-prot"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior) as mock_get, \
                patch("blueprints.tools.download_input", return_value=two_chain_pdb) as mock_dl, \
                patch("shared.storage.download_input") as mock_storage_dl, \
                patch("blueprints.tools.copy_input") as mock_copy, \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.presigned_input_url",
                      side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs") as mock_update, \
                patch("blueprints.tools.set_modal_call"), \
                patch("blueprints.tools._verify_reuse_pdb_bytes") as mock_verify, \
                patch.object(clone_app.modal_client, "submit",
                             return_value={"function_call_id": "fc-prot"}):
            resp = client.post(
                "/tools/proteina/submit",
                data={
                    "preset": "protein_binder",
                    "target_source": "custom",
                    "target_input": "A1-100,B200-300",
                    "chain_hotspots": "B250",
                    "reuse_pdb_token": "job:job-prot-1",
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        mock_get.assert_called_once_with("job-prot-1", user_id="u-clone")
        mock_dl.assert_called_once_with("u-clone/job-prot-1/dimer.pdb")
        mock_storage_dl.assert_not_called()
        mock_copy.assert_not_called()
        mock_verify.assert_not_called()
        assert [(u["filename"], u["content_type"], u["data"]) for u in uploaded] == [
            ("dimer.pdb", "chemical/x-pdb", two_chain_pdb),
        ]
        pf = captured["inputs"]["_preflight"]
        assert pf["source_label"] == "dimer.pdb"
        assert pf["hotspots"]["surviving"] == ["B250"]
        assert mock_update.call_args.args[1]["_preflight"] == pf
