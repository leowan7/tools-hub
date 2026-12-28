"""End-to-end offline tests for Mosaic web integration in tools-hub."""

from __future__ import annotations

import io
import zipfile
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import app as app_module  # noqa: F401
from gpu.modal_client import ModalClient, PRESET_CAPS, _interpret_pipeline_return
from shared import email as email_mod
from shared import exports as exports_mod
from shared import job_recovery
from shared import jobs as jobs_mod
from shared import result_columns
from shared import scale_up
from shared import tool_chooser
from shared.pdb_preflight import VerdictKind, preflight_for_tool
from shared.wallet_estimates import TOOL_SPECS, _effective_scaling_value
from shared.wallet_guard import live_charging_enabled, live_start_usd
from tools import mosaic as mosaic_adapter
from tools.mosaic import run_pipeline as mosaic_rp
from webhooks.modal import _sanitize_candidate

pytestmark = pytest.mark.usefixtures("isolate_supabase")


def _make_pdb(chain: str = "A", n_res: int = 20, *, start: int = 50, icode_at: int | None = None, modres_at: int | None = None) -> bytes:
    lines = []
    atom_idx = 1
    for i in range(n_res):
        resnum = start + i
        resname = "SEP" if modres_at == resnum else "LEU"
        rec = "HETATM" if resname == "SEP" else "ATOM  "
        ic = "A" if icode_at == resnum else " "
        for aname, dx in (("N", 0.0), ("CA", 1.5), ("C", 3.0), ("O", 4.0)):
            lines.append(
                f"{rec}{atom_idx:5d}  {aname:<3s} {resname} {chain}{resnum:4d}{ic}   "
                f"{10.0 + i * 3.8 + dx:8.3f}  10.000  10.000  1.00 20.00           {aname[0]:>2s}"
            )
            atom_idx += 1
    lines.append("END")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _make_multichar_cif(chain: str = "AA", n_res: int = 20) -> bytes:
    header = [
        "data_multichar",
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
    for i in range(1, n_res + 1):
        for aname, dx in (("N", 0.0), ("CA", 1.5), ("C", 3.0), ("O", 4.0)):
            elem = aname[0]
            rows.append(
                f"ATOM {idx} {elem} {aname} . LEU {chain} 1 {i} ? "
                f"{10.0 + i * 3.8 + dx:.3f} 10.000 10.000 1.00 20.00 {100 + i} LEU {chain} {aname} 1"
            )
            idx += 1
    return ("\n".join(header + rows) + "\n").encode("utf-8")


class TestMosaicAdapterValidation:
    def test_single_target_defaults_and_seed_autogeneration(self):
        inputs, err = mosaic_adapter.validate({"preset": "single_target"}, {})
        assert err is None and inputs is not None
        assert inputs["preset"] == "single_target"
        assert inputs["target_chain"] == "A"
        assert inputs["hotspot_residues"] == []
        assert inputs["binder_length_min"] == 65
        assert inputs["binder_length_max"] == 65
        assert inputs["num_designs"] == 4
        assert inputs["no_cys"] is True
        assert inputs["use_mpnn"] is True
        assert isinstance(inputs["seed"], int) and 0 <= inputs["seed"] <= 2**31 - 1
        assert "counter_target_chain" not in inputs
        assert "negative_weight" not in inputs

    def test_unchecked_checkboxes_respected_via_sentinel(self):
        inputs, err = mosaic_adapter.validate(
            {
                "preset": "single_target",
                "no_cys_present": "1",
                "use_mpnn_present": "1",
                "seed": "7",
            },
            {},
        )
        assert err is None and inputs is not None
        assert inputs["no_cys"] is False
        assert inputs["use_mpnn"] is False
        assert inputs["seed"] == 7

    def test_contrastive_validation_and_single_target_counter_stripping(self):
        # Switching back to single_target with counter fields filled strips them cleanly.
        inputs_a, err_a = mosaic_adapter.validate(
            {
                "preset": "single_target",
                "counter_target_chain": "B",
                "negative_weight": "1.2",
                "counter_hotspot_residues": "50,51",
                "input_presigned_url": "https://evil.invalid/a.pdb",
                "counter_target_presigned_url": "https://evil.invalid/b.pdb",
            },
            {},
        )
        assert err_a is None and inputs_a is not None
        assert "counter_target_chain" not in inputs_a
        assert "negative_weight" not in inputs_a
        assert "input_presigned_url" not in inputs_a
        assert "counter_target_presigned_url" not in inputs_a

        # Reject NaN and infinity for negative_weight.
        for bad_nw in ("nan", "NaN", "inf", "-inf"):
            _, err_nw = mosaic_adapter.validate(
                {"preset": "contrastive", "negative_weight": bad_nw}, {}
            )
            assert err_nw and "finite" in err_nw.lower(), bad_nw

        # Contrastive mode validates counter fields and enforces cap of 8 designs.
        _, err_cap = mosaic_adapter.validate(
            {"preset": "contrastive", "num_designs": "12"}, {}
        )
        assert err_cap and "between 1 and 8" in err_cap

        inputs_b, err_b = mosaic_adapter.validate(
            {
                "preset": "contrastive",
                "target_chain": "AA",
                "hotspot_residues": "AA:L101, 102",
                "counter_target_chain": "B",
                "counter_hotspot_residues": "B:50",
                "negative_weight": "1.25",
                "num_designs": "6",
                "seed": "99",
            },
            {},
        )
        assert err_b is None and inputs_b is not None
        spec = mosaic_adapter.build_payload(inputs_b, "https://unused.invalid")
        assert spec["counter_target_chain"] == "B"
        assert spec["negative_weight"] == pytest.approx(1.25)
        assert spec["binder_length"] == 65
        assert "input_presigned_url" not in spec
        assert "counter_target_presigned_url" not in spec


class TestMosaicPreflight:
    def test_accepts_native_multichar_cif_and_identity_hotspots(self):
        cif = _make_multichar_cif("AA", n_res=25)
        v = preflight_for_tool(
            "mosaic",
            cif,
            target_chain="AA",
            hotspots="AA:L101, 105",
            binder_max_aa=65,
        )
        assert v.kind is VerdictKind.READY
        assert v.hotspot_status["surviving"] == ["AA:L101", "AA:L105"]

    def test_rejects_identity_mismatch_multimodel_and_non_mse_modres(self):
        pdb = _make_pdb("A", n_res=20, start=50)
        v_mis = preflight_for_tool(
            "mosaic", pdb, target_chain="A", hotspots="A:ALA50", binder_max_aa=65
        )
        assert v_mis.kind is VerdictKind.NEEDS_FIX
        assert "identity mismatch" in (v_mis.reason or "").lower()

        nmr = b"MODEL        1\n" + pdb.replace(b"END\n", b"ENDMDL\nMODEL        2\n") + pdb.replace(b"END\n", b"ENDMDL\nEND\n")
        v_nmr = preflight_for_tool(
            "mosaic", nmr, target_chain="A", hotspots=[], binder_max_aa=65
        )
        assert v_nmr.kind is VerdictKind.NEEDS_FIX
        assert "model" in (v_nmr.reason or "").lower()

        mod_pdb = _make_pdb("A", n_res=20, start=50, modres_at=55)
        v_mod = preflight_for_tool(
            "mosaic", mod_pdb, target_chain="A", hotspots=[], binder_max_aa=65
        )
        assert v_mod.kind is VerdictKind.NEEDS_FIX
        assert "SEP 55" in (v_mod.reason or "")

    def test_rejects_oversized_single_and_contrastive_targets(self):
        big = _make_pdb("A", n_res=510, start=1)
        v_big = preflight_for_tool("mosaic", big, target_chain="A", hotspots=[], binder_max_aa=65)
        assert v_big.kind is VerdictKind.NEEDS_FIX

        med = _make_pdb("A", n_res=400, start=1)
        v_cnt = preflight_for_tool(
            "mosaic",
            med,
            target_chain="A",
            hotspots=[],
            binder_max_aa=65,
            preset="contrastive",
            counter_pdb_bytes=med,
            counter_target_chain="A",
        )
        assert v_cnt.kind is VerdictKind.NEEDS_FIX
        assert v_cnt.counter_target is not None
        assert v_cnt.counter_target.chain == "A"
        assert v_cnt.counter_target.residue_count == 400
        assert v_cnt.size_envelope is not None
        assert v_cnt.size_envelope.hard_cap_target_aa == 500
        assert v_cnt.size_envelope.combined_aa == 465
        assert v_cnt.size_envelope.hard_cap_combined_aa == 600
        assert v_cnt.size_envelope.contrastive_max_complex_aa == 465
        assert v_cnt.size_envelope.contrastive_hard_cap_complex_aa == 450
        assert v_cnt.size_envelope.contrastive_total_aa == 930
        assert v_cnt.size_envelope.contrastive_hard_cap_total_aa == 800

    def test_contrastive_verdict_json_template_and_js_parity(self):
        import pathlib

        from flask import render_template_string

        from app import create_app
        from shared.pdb_intake import _verdict_to_json, job_preflight_for_display
        from tests.test_candidate_table_js_contract import _lex

        target_pdb = _make_pdb("A", n_res=25, start=50)
        counter_pdb = _make_pdb("B", n_res=22, start=60)

        v_single = preflight_for_tool(
            "mosaic",
            target_pdb,
            target_chain="A",
            hotspots="A:L50",
            binder_max_aa=65,
            preset="single_target",
        )
        assert v_single.kind is VerdictKind.READY
        assert v_single.counter_target is None
        assert v_single.size_envelope is not None
        assert v_single.size_envelope.contrastive_max_complex_aa is None
        single_json = _verdict_to_json(v_single, "target.pdb")
        assert "counter_target" not in single_json
        assert "contrastive_max_complex_aa" not in single_json["size_envelope"]

        v = preflight_for_tool(
            "mosaic",
            target_pdb,
            target_chain="A",
            hotspots="A:L50, A:L52",
            binder_max_aa=65,
            preset="contrastive",
            counter_pdb_bytes=counter_pdb,
            counter_target_chain="B",
            counter_hotspots="B:L60, B:L64",
            counter_source_label="1NDD.pdb",
        )
        assert v.kind is VerdictKind.READY
        assert v.counter_target is not None
        assert v.counter_target.source_label == "1NDD.pdb"
        assert v.counter_target.chain == "B"
        assert v.counter_target.residue_count == 22
        assert v.counter_target.hotspots_surviving == ["B:L60", "B:L64"]

        payload = _verdict_to_json(v, "1UBQ.pdb")
        assert payload["counter_target"] == {
            "source_label": "1NDD.pdb",
            "chain": "B",
            "residue_count": 22,
            "hotspots": {"surviving": ["B:L60", "B:L64"], "dropped": []},
        }
        assert payload["size_envelope"]["combined_aa"] == 90
        assert payload["size_envelope"]["hard_cap_combined_aa"] == 600
        assert payload["size_envelope"]["contrastive_max_complex_aa"] == 90
        assert payload["size_envelope"]["contrastive_hard_cap_complex_aa"] == 450
        assert payload["size_envelope"]["contrastive_total_aa"] == 177
        assert payload["size_envelope"]["contrastive_hard_cap_total_aa"] == 800

        # job_preflight_for_display preserves all contrastive metadata for /jobs/<id>.
        display = job_preflight_for_display({"_preflight": payload})
        assert display == payload

        flask_app = create_app()
        with flask_app.test_request_context("/"):
            html_ready = " ".join(
                render_template_string(
                    '{% from "components/preflight_panel.html" import preflight_panel %}'
                    "{{ preflight_panel(v, tool_slug='mosaic', summary=True) }}",
                    v=display,
                ).split()
            )
            assert "1UBQ.pdb" in html_ready
            assert "Counter-target: <code>1NDD.pdb</code>, chain B, 22 residues." in html_ready
            assert "Counter-target hotspots B:L60, B:L64 are all preserved." in html_ready
            assert "Combined with binder: 90 aa (cap 600 aa)." in html_ready
            assert (
                "Contrastive envelope: max single complex 90 aa (cap 450 aa), "
                "dual total 177 aa (cap 800 aa)."
            ) in html_ready

            # Single counter-target hotspot uses singular phrasing.
            v_one = preflight_for_tool(
                "mosaic",
                target_pdb,
                target_chain="A",
                hotspots="A:L50",
                binder_max_aa=65,
                preset="contrastive",
                counter_pdb_bytes=counter_pdb,
                counter_target_chain="B",
                counter_hotspots="B:L60",
            )
            html_one = " ".join(
                render_template_string(
                    '{% from "components/preflight_panel.html" import preflight_panel %}'
                    "{{ preflight_panel(v, tool_slug='mosaic') }}",
                    v=_verdict_to_json(v_one, "1UBQ.pdb"),
                ).split()
            )
            assert "Counter-target: chain B, 22 residues." in html_one
            assert "Counter-target hotspot B:L60 is preserved." in html_one

            # Blank counter-target hotspots keep the counter-target structure line only.
            v_none = preflight_for_tool(
                "mosaic",
                target_pdb,
                target_chain="A",
                hotspots="A:L50",
                binder_max_aa=65,
                preset="contrastive",
                counter_pdb_bytes=counter_pdb,
                counter_target_chain="B",
                counter_hotspots="",
                counter_source_label="1NDD.pdb",
            )
            html_none = " ".join(
                render_template_string(
                    '{% from "components/preflight_panel.html" import preflight_panel %}'
                    "{{ preflight_panel(v, tool_slug='mosaic') }}",
                    v=_verdict_to_json(v_none, "1UBQ.pdb"),
                ).split()
            )
            assert "Counter-target: <code>1NDD.pdb</code>, chain B, 22 residues." in html_none
            assert "Counter-target hotspot" not in html_none

            # Missing counter_target.hotspots key does not crash Jinja.
            html_no_hs_key = " ".join(
                render_template_string(
                    '{% from "components/preflight_panel.html" import preflight_panel %}'
                    "{{ preflight_panel(v, tool_slug='mosaic') }}",
                    v={
                        **display,
                        "counter_target": {
                            "source_label": "1NDD.pdb",
                            "chain": "B",
                            "residue_count": 22,
                        },
                    },
                ).split()
            )
            assert "Counter-target: <code>1NDD.pdb</code>, chain B, 22 residues." in html_no_hs_key
            assert "Counter-target hotspot" not in html_no_hs_key

            # Contrastive NEEDS_FIX shows accurate single and contrastive envelopes.
            med = _make_pdb("A", n_res=400, start=1)
            v_fail = preflight_for_tool(
                "mosaic",
                med,
                target_chain="A",
                hotspots=[],
                binder_max_aa=65,
                preset="contrastive",
                counter_pdb_bytes=med,
                counter_target_chain="A",
                counter_source_label="big_counter.pdb",
            )
            html_fail = " ".join(
                render_template_string(
                    '{% from "components/preflight_panel.html" import preflight_panel %}'
                    "{{ preflight_panel(v, tool_slug='mosaic') }}",
                    v=_verdict_to_json(v_fail, "big_target.pdb"),
                ).split()
            )
            assert "Size envelope: 400 aa target (cap 500 aa)." in html_fail
            assert "Combined with binder: 465 aa (cap 600 aa)." in html_fail
            assert (
                "Contrastive envelope: max single complex 465 aa (cap 450 aa), "
                "dual total 930 aa (cap 800 aa)."
            ) in html_fail

            # Non-contrastive panel omits counter-target and contrastive copy.
            html_single = render_template_string(
                '{% from "components/preflight_panel.html" import preflight_panel %}'
                "{{ preflight_panel(v, tool_slug='mosaic', summary=True) }}",
                v=single_json,
            )
            assert "Counter-target" not in html_single
            assert "Contrastive envelope" not in html_single

        js_src = (
            pathlib.Path(__file__).resolve().parents[1]
            / "static" / "js" / "preflight.js"
        ).read_text(encoding="utf-8")
        js, _ = _lex(js_src)
        ready_start = js.index('if (v.kind === "ready"')
        ready_end = js.index('} else if (v.kind === "needs_fix")', ready_start)
        ready_arm = js[ready_start:ready_end]
        for token in (
            "v.counter_target",
            "escapeHtml(ct.source_label)",
            "escapeHtml(ct.chain",
            "escapeHtml(ct.residue_count)",
            "counter_target.hotspots.surviving",
            "ctHs.map(escapeHtml)",
            "is preserved.",
            "are all preserved.",
            "capPhrase(env2)",
        ):
            assert token in ready_arm, token

        cap_start = js.index("function capPhrase(")
        cap_end = js.index("function maxBinderLen(", cap_start)
        cap_body = js[cap_start:cap_end]
        for token in (
            "env.combined_aa",
            "env.hard_cap_combined_aa",
            "Combined with binder:",
            "env.contrastive_max_complex_aa",
            "env.contrastive_hard_cap_complex_aa",
            "env.contrastive_total_aa",
            "env.contrastive_hard_cap_total_aa",
            "Contrastive envelope: max single complex",
        ):
            assert token in cap_body, token

        fail_end = js.index("if (!html) {", ready_end)
        fail_arm = js[ready_end:fail_end]
        assert "capPhrase(envFail)" in fail_arm


class TestMosaicLifecycleRankingExportsAndBilling:
    def test_timeout_inline_return_maps_to_timeout_not_failed(self):
        res = _interpret_pipeline_return(
            {"exit_code": 124, "timed_out": True, "smoke_result": None}
        )
        assert res["status"] == "timeout"

    def test_modal_client_preset_caps_and_top_level_counter_url(self):
        assert PRESET_CAPS[("mosaic", "single_target")] == 3600
        assert PRESET_CAPS[("mosaic", "contrastive")] == 3600
        client = ModalClient()
        payload = client._build_payload(
            tool="mosaic",
            preset="contrastive",
            inputs={
                "target_chain": "A",
                "_input_presigned_url": "https://hub.invalid/t.cif",
                "_counter_target_presigned_url": "https://hub.invalid/c.cif",
            },
            job_id="job-1",
            job_token="tok-1",
            webhook_url="https://hub.invalid/webhooks/modal",
        )
        assert payload["input_presigned_url"] == "https://hub.invalid/t.cif"
        assert payload["counter_target_presigned_url"] == "https://hub.invalid/c.cif"

    def test_heartbeat_recovery_dedup_and_recovered_columns(self):
        cand = mosaic_rp.build_candidate_record(
            design_id="mosaic_design_000",
            seed=1,
            binder_length=65,
            binder_sequence="A" * 65,
            on_conf={
                "iptm": 0.85,
                "mean_binder_plddt": 0.91,
                "mean_complex_plddt": 0.89,
                "mean_bt_pae": 4.0,
                "mean_tb_pae": 4.2,
            },
            counter_conf={
                "iptm": 0.15,
                "mean_binder_plddt": 0.60,
                "mean_complex_plddt": 0.62,
                "mean_bt_pae": 22.0,
                "mean_tb_pae": 24.0,
            },
            pdb_key="designs/mosaic_design_000_on_target.cif",
            counter_pdb_key="designs/mosaic_design_000_counter_target.cif",
        )
        hb = mosaic_rp.build_heartbeat_candidate(cand, interim_rank=1)
        sanitized = _sanitize_candidate(hb)
        assert sanitized is not None
        assert sanitized["rank"] == 1
        assert sanitized["counter_pdb_key"] == "designs/mosaic_design_000_counter_target.cif"
        assert sanitized["selectivity_iptm_delta"] == pytest.approx(0.70)

        rebuilt = job_recovery._candidate_from_partial(
            sanitized,
            present={"mosaic_design_000_on_target.cif", "mosaic_design_000_counter_target.cif"},
        )
        assert rebuilt["counter_pdb_key"] == "designs/mosaic_design_000_counter_target.cif"
        assert rebuilt["scores"]["selectivity_iptm_delta"] == pytest.approx(0.70)
        assert rebuilt["scores"]["counter_ipTM"] == pytest.approx(0.15)
        cols = jobs_mod.recovered_columns([rebuilt])
        assert cols[0] == "selectivity_iptm_delta"
        assert "counter_ipTM" in cols

        # Storage-only fallback deduplicates .cif + .pdb and pairs counter_target.
        paired = job_recovery._dedup_and_pair_design_files(
            [
                "mosaic_design_000_counter_target.cif",
                "mosaic_design_000_counter_target.pdb",
                "mosaic_design_000_on_target.cif",
                "mosaic_design_000_on_target.pdb",
            ]
        )
        assert len(paired) == 1
        assert paired[0]["pdb_key"] == "designs/mosaic_design_000_on_target.cif"
        assert paired[0]["counter_pdb_key"] == "designs/mosaic_design_000_counter_target.cif"
        assert paired[0]["pdb_download_key"] == "designs/mosaic_design_000_on_target.pdb"

    def test_mode_b_ranking_email_and_exports(self):
        assert result_columns.primary_metric_for("mosaic", "single_target") == ("ipTM", "desc")
        assert result_columns.primary_metric_for("mosaic", "contrastive") == (
            "selectivity_iptm_delta",
            "desc",
        )

        cand = {
            "rank": 1,
            "name": "mosaic_design_000",
            "pdb_key": "designs/mosaic_design_000_on_target.cif",
            "counter_pdb_key": "designs/mosaic_design_000_counter_target.cif",
            "pdb_download_key": "designs/mosaic_design_000_on_target.pdb",
            "sequence": "M" * 65,
            "scores": {
                "ipTM": 0.85,
                "pLDDT": 91.2,
                "i_pae": 4.1,
                "counter_ipTM": 0.15,
                "selectivity_iptm_delta": 0.70,
            },
        }
        fake_job = SimpleNamespace(
            tool="mosaic",
            preset="contrastive",
            inputs={"target_chain": "A"},
            created_at="2026-12-22T00:00:00Z",
            result={"mode": "contrastive", "candidates": [cand]},
        )
        label, val, caption, _pdb_key, _verdict, _pos = email_mod._top_candidate_summary(
            job=fake_job, tone="success"
        )
        assert label == "selectivity_iptm_delta"
        assert val == "0.700"
        assert "selectivity" in caption.lower()

        csv_text = exports_mod.candidates_to_csv([cand])
        header = csv_text.splitlines()[0].split(",")
        assert "counter_pdb_key" not in header
        assert "pdb_download_key" not in header
        assert "selectivity_iptm_delta" in header
        assert "counter_ipTM" in header

        fasta_text = exports_mod.candidates_to_fasta([cand])
        assert ("M" * 65) in fasta_text

        fake_files = {
            "designs/mosaic_design_000_on_target.cif": b"data_on\n",
            "designs/mosaic_design_000_counter_target.cif": b"data_cnt\n",
            "designs/mosaic_design_000_on_target.pdb": b"ATOM on\n",
        }
        zbytes = exports_mod.candidates_to_zip(
            [cand], lambda _jid, key: fake_files.get(key), default_job_id="job-1"
        )
        with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
            names = set(zf.namelist())
        assert "designs/mosaic_design_000_on_target.cif" in names
        assert "designs/mosaic_design_000_counter_target.cif" in names
        assert "designs/mosaic_design_000_on_target.pdb" in names

    def test_billing_scale_up_and_tool_chooser_guards(self):
        assert live_charging_enabled("mosaic", {"preset": "single_target"}) is True
        assert live_charging_enabled("mosaic", {"preset": "contrastive"}) is True
        assert live_start_usd("mosaic", {"preset": "single_target"}) == Decimal("3.00")

        spec = TOOL_SPECS["mosaic"]
        assert _effective_scaling_value(spec, {"preset": "single_target", "num_designs": 4}) == 4.0
        assert _effective_scaling_value(spec, {"preset": "contrastive", "num_designs": 4}) == 8.0

        assert scale_up.max_count_for("mosaic", "single_target") == 16
        assert scale_up.max_count_for("mosaic", "contrastive") == 8

        assert "mosaic" in tool_chooser._ADAPTER_SINGLE_CHAIN_TARGETS
        assert tool_chooser.target_size_ceiling_aa("mosaic") == 500
        assert "500 residues" in tool_chooser._size_clause("mosaic")

    def test_refold_hotspot_ints_parses_mosaic_syntax(self):
        from blueprints.jobs import _refold_hotspot_ints

        parsed = _refold_hotspot_ints(["54", "A:58", "A:L62", "LEU70", "52A"])
        assert parsed == [54, 58, 62, 70]


class TestMosaicFlaskRoutes:
    @pytest.fixture
    def mosaic_app(self, monkeypatch):
        monkeypatch.setenv("FLAG_TOOL_MOSAIC", "on")
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        from app import create_app

        flask_app = create_app()
        flask_app.config["TESTING"] = True
        return flask_app

    def _login(self, client, email="u@example.com"):
        with client.session_transaction() as sess:
            sess["user_email"] = email

    def _ctx(self, user_id="u-mosaic", balance=100):
        return SimpleNamespace(
            user_id=user_id, tier="free", balance=balance, email="u@example.com"
        )

    def test_get_form_anonymous_and_signed_in_and_flag_fail_closed(self, monkeypatch):
        monkeypatch.delenv("FLAG_TOOL_MOSAIC", raising=False)
        monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
        from app import create_app

        closed_app = create_app()
        closed_app.config["TESTING"] = True
        resp_closed = closed_app.test_client().get("/tools/mosaic")
        assert resp_closed.status_code == 404

        monkeypatch.setenv("FLAG_TOOL_MOSAIC", "on")
        open_app = create_app()
        open_app.config["TESTING"] = True
        client = open_app.test_client()
        resp_anon = client.get("/tools/mosaic")
        assert resp_anon.status_code == 200
        html_anon = resp_anon.get_data(as_text=True)
        assert "Mosaic" in html_anon

        self._login(client)
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 20, "wallet_frozen": False}):
            resp_auth = client.get("/tools/mosaic")
        assert resp_auth.status_code == 200
        html_auth = resp_auth.get_data(as_text=True)
        assert "Single-target minibinder design" in html_auth
        assert "Paralog-selective contrastive design" in html_auth
        assert "no_cys_present" in html_auth

    def test_preflight_route_supports_mosaic_hotspots_and_clone_reuse(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        pdb_bytes = _make_pdb("A", n_res=20, start=50, icode_at=52)
        prior_job = SimpleNamespace(
            id="job-prior-1",
            inputs={
                "_pdb_storage_path": "u-mosaic/job-prior-1/target.pdb",
                "_pdb_filename": "target.pdb",
            },
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=prior_job), \
                patch("blueprints.tools.download_input", return_value=pdb_bytes):
            resp = client.post(
                "/tools/mosaic/preflight",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "A:L50, 52A",
                    "binder_length_max": "65",
                    "reuse_pdb_token": "job:job-prior-1",
                    "counter_target_chain": "A",
                    "counter_target_pdb": (io.BytesIO(pdb_bytes), "counter.pdb"),
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["kind"] == "ready", data
        assert "A:L50" in data["hotspots"]["surviving"]
        assert "A:L52A" in data["hotspots"]["surviving"]
        assert data["counter_target"]["source_label"] == "counter.pdb"
        assert data["counter_target"]["chain"] == "A"
        assert data["counter_target"]["residue_count"] == 20
        assert data["size_envelope"]["combined_aa"] == 85
        assert data["size_envelope"]["contrastive_max_complex_aa"] == 85
        assert data["size_envelope"]["contrastive_total_aa"] == 170

        # Reusing a counter-target from a prior job forwards _counter_pdb_filename.
        prior_counter_job = SimpleNamespace(
            id="job-prior-c",
            inputs={
                "_pdb_storage_path": "u-mosaic/job-prior-c/target.pdb",
                "_pdb_filename": "1UBQ.pdb",
                "_counter_pdb_storage_path": "u-mosaic/job-prior-c/counter_1NDD.pdb",
                "_counter_pdb_filename": "counter_1NDD.pdb",
            },
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=prior_counter_job), \
                patch("blueprints.tools.download_input", return_value=pdb_bytes):
            resp_reuse = client.post(
                "/tools/mosaic/preflight",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "A:L50",
                    "binder_length_max": "65",
                    "reuse_pdb_token": "job:job-prior-c",
                    "counter_target_chain": "A",
                    "counter_hotspot_residues": "A:L52A",
                    "reuse_counter_pdb_token": "job:job-prior-c",
                },
                content_type="multipart/form-data",
            )
        assert resp_reuse.status_code == 200
        reuse_data = resp_reuse.get_json()
        assert reuse_data["kind"] == "ready", reuse_data
        assert reuse_data["counter_target"] == {
            "source_label": "counter_1NDD.pdb",
            "chain": "A",
            "residue_count": 20,
            "hotspots": {"surviving": ["A:L52A"], "dropped": []},
        }

    def test_preflight_rejects_unresolvable_reused_counter_target(self, mosaic_app, monkeypatch):
        from shared.storage import StorageError

        monkeypatch.setenv("FLAG_TOOL_BINDCRAFT", "on")
        client = mosaic_app.test_client()
        self._login(client)
        target_bytes = _make_pdb("A", n_res=20, start=50, icode_at=52)
        counter_bytes = _make_pdb("B", n_res=19, start=60)

        def _post_preflight(path, **extra):
            data = {
                "preset": "contrastive",
                "target_chain": "A",
                "hotspot_residues": "A:L50",
                "binder_length_max": "65",
                "counter_target_chain": "B",
                "target_pdb": (io.BytesIO(target_bytes), "target.pdb"),
            }
            data.update(extra)
            return client.post(path, data=data, content_type="multipart/form-data")

        expected_base = {
            "kind": "needs_fix",
            "ok": False,
            "tool_slug": "mosaic",
            "cleanup_items": [],
            "hotspots": {"surviving": [], "dropped": []},
            "alphafold": None,
        }

        # 1. Missing prior job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=None) as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="job:job-missing",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "The reused counter-target structure could not be found.",
            "suggested_fix": "Upload a counter-target structure file above.",
        }
        mock_get_job.assert_called_once_with("job-missing", user_id="u-mosaic")
        mock_dl.assert_not_called()

        # 2. Unowned cross-user prior job (owner-scoped get_job returns None).
        other_users_job = SimpleNamespace(
            id="job-other",
            user_id="u-other",
            inputs={
                "_counter_pdb_storage_path": "u-other/job-other/counter.pdb",
                "_counter_pdb_filename": "counter.pdb",
            },
        )

        def owner_scoped_get_job(job_id, user_id=None):
            if job_id == other_users_job.id and user_id == other_users_job.user_id:
                return other_users_job
            return None

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", side_effect=owner_scoped_get_job) as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="job:job-other",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "The reused counter-target structure could not be found.",
            "suggested_fix": "Upload a counter-target structure file above.",
        }
        mock_get_job.assert_called_once_with("job-other", user_id="u-mosaic")
        mock_dl.assert_not_called()

        # 3. Empty job ID after "job:" prefix.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job") as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="job:   ",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "The reused counter-target structure could not be found.",
            "suggested_fix": "Upload a counter-target structure file above.",
        }
        mock_get_job.assert_not_called()
        mock_dl.assert_not_called()

        # 4. Prior job missing _counter_pdb_storage_path.
        no_path_job = SimpleNamespace(
            id="job-no-path",
            user_id="u-mosaic",
            inputs={"_counter_pdb_filename": "counter.pdb"},
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=no_path_job) as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="job:job-no-path",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "The reused counter-target structure could not be found.",
            "suggested_fix": "Upload a counter-target structure file above.",
        }
        mock_get_job.assert_called_once_with("job-no-path", user_id="u-mosaic")
        mock_dl.assert_not_called()

        # 5. Prior job missing _counter_pdb_filename (parity with tool_submit gate).
        no_name_job = SimpleNamespace(
            id="job-no-name",
            user_id="u-mosaic",
            inputs={"_counter_pdb_storage_path": "u-mosaic/job-no-name/counter.pdb"},
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=no_name_job) as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="job:job-no-name",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "The reused counter-target structure could not be found.",
            "suggested_fix": "Upload a counter-target structure file above.",
        }
        mock_get_job.assert_called_once_with("job-no-name", user_id="u-mosaic")
        mock_dl.assert_not_called()

        # 6. StorageError raised while loading reused counter-target.
        valid_prior = SimpleNamespace(
            id="job-valid-c",
            user_id="u-mosaic",
            inputs={
                "_counter_pdb_storage_path": "u-mosaic/job-valid-c/counter_1NDD.pdb",
                "_counter_pdb_filename": "counter_1NDD.pdb",
            },
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=valid_prior) as mock_get_job, \
                patch("blueprints.tools.download_input", side_effect=StorageError("bucket down")) as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="job:job-valid-c",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "Could not load the reused counter-target structure from storage.",
            "suggested_fix": "Upload the counter-target structure file again.",
        }
        mock_get_job.assert_called_once_with("job-valid-c", user_id="u-mosaic")
        mock_dl.assert_called_once_with("u-mosaic/job-valid-c/counter_1NDD.pdb")

        # 7. Malformed non-empty reuse_counter_pdb_token.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job") as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="not-a-job-token",
            )
        assert resp.status_code == 200
        assert resp.get_json() == {
            **expected_base,
            "reason": "The reused counter-target reference is invalid.",
            "suggested_fix": "Upload a counter-target structure file above.",
        }
        mock_get_job.assert_not_called()
        mock_dl.assert_not_called()

        # 8. Valid counter-target reuse with fresh target upload still passes.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=valid_prior) as mock_get_job, \
                patch("blueprints.tools.download_input", return_value=counter_bytes) as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                counter_hotspot_residues="B:L60",
                reuse_counter_pdb_token="job:job-valid-c",
            )
        assert resp.status_code == 200
        data_valid = resp.get_json()
        assert data_valid["kind"] == "ready"
        assert data_valid["ok"] is True
        assert data_valid["counter_target"] == {
            "source_label": "counter_1NDD.pdb",
            "chain": "B",
            "residue_count": 19,
            "hotspots": {"surviving": ["B:L60"], "dropped": []},
        }
        mock_get_job.assert_called_once_with("job-valid-c", user_id="u-mosaic")
        mock_dl.assert_called_once_with("u-mosaic/job-valid-c/counter_1NDD.pdb")

        # 9. Uploaded counter_target_pdb overrides invalid reuse_counter_pdb_token.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job") as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="not-a-job-token",
                counter_target_pdb=(io.BytesIO(counter_bytes), "fresh_counter.pdb"),
            )
        assert resp.status_code == 200
        data_up = resp.get_json()
        assert data_up["kind"] == "ready"
        assert data_up["ok"] is True
        assert data_up["counter_target"]["source_label"] == "fresh_counter.pdb"
        mock_get_job.assert_not_called()
        mock_dl.assert_not_called()

        # 10. Blank reuse_counter_pdb_token with no upload remains unchanged.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job") as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                reuse_counter_pdb_token="",
            )
        assert resp.status_code == 200
        data_blank = resp.get_json()
        assert data_blank["kind"] == "ready"
        assert data_blank["ok"] is True
        assert "counter_target" not in data_blank
        mock_get_job.assert_not_called()
        mock_dl.assert_not_called()

        # 11. Single-target Mosaic mode ignores reuse_counter_pdb_token.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job") as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/mosaic/preflight",
                preset="single_target",
                reuse_counter_pdb_token="not-a-job-token",
            )
        assert resp.status_code == 200
        data_single = resp.get_json()
        assert data_single["kind"] == "ready"
        assert data_single["ok"] is True
        assert "counter_target" not in data_single
        mock_get_job.assert_not_called()
        mock_dl.assert_not_called()

        # 12. Non-Mosaic tools ignore reuse_counter_pdb_token even with preset=contrastive.
        bc_target_bytes = _make_pdb("A", n_res=35, start=50)
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job") as mock_get_job, \
                patch("blueprints.tools.download_input") as mock_dl:
            resp = _post_preflight(
                "/tools/bindcraft/preflight",
                preset="contrastive",
                hotspot_residues="A50",
                reuse_counter_pdb_token="not-a-job-token",
                target_pdb=(io.BytesIO(bc_target_bytes), "bc_target.pdb"),
            )
        assert resp.status_code == 200
        data_bc = resp.get_json()
        assert data_bc["tool_slug"] == "bindcraft"
        assert data_bc["kind"] == "ready", data_bc
        assert data_bc["ok"] is True
        assert "counter_target" not in data_bc
        mock_get_job.assert_not_called()
        mock_dl.assert_not_called()

    def test_submit_contrastive_prefixes_counter_filename_and_dispatches_urls(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        pdb_bytes = _make_pdb("A", n_res=20, start=50)
        uploaded: list[tuple[str, str]] = []
        dispatched: dict = {}

        def fake_upload(*, user_id, job_id, filename, data, content_type="chemical/x-pdb"):
            uploaded.append((filename, content_type))
            return f"{user_id}/{job_id}/{filename}"

        def fake_presigned(path, expires_seconds=7200, **_kw):
            return f"https://storage.invalid/{path}"

        def fake_create_job(**kwargs):
            dispatched["create_job"] = kwargs
            return SimpleNamespace(
                id="job-mosaic-1",
                job_token="tok-1",
                tool=kwargs["tool"],
                preset=kwargs["preset"],
                inputs=kwargs["inputs"],
            )

        def fake_submit(tool_slug, preset_slug, **kwargs):
            dispatched["submit"] = {"tool": tool_slug, "preset": preset_slug, **kwargs}
            return {"function_call_id": "fc-123"}

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.presigned_input_url", side_effect=fake_presigned), \
                patch("blueprints.tools.update_inputs"), \
                patch("blueprints.tools.set_modal_call"), \
                patch.object(mosaic_app.modal_client, "submit", side_effect=fake_submit):
            resp = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "A:L50",
                    "counter_target_chain": "A",
                    "negative_weight": "1.0",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "num_designs": "2",
                    "seed": "42",
                    "no_cys_present": "1",
                    "no_cys": "1",
                    "use_mpnn_present": "1",
                    "use_mpnn": "1",
                    "target_pdb": (io.BytesIO(pdb_bytes), "target.pdb"),
                    "counter_target_pdb": (io.BytesIO(pdb_bytes), "target.pdb"),
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        assert [fn for fn, _ in uploaded] == ["target.pdb", "counter_target.pdb"]
        submit_inputs = dispatched["submit"]["inputs"]
        assert submit_inputs["_input_presigned_url"].endswith("/target.pdb")
        assert submit_inputs["_counter_target_presigned_url"].endswith("/counter_target.pdb")
        assert "input_presigned_url" not in dispatched["create_job"]["inputs"]
        assert "counter_target_presigned_url" not in dispatched["create_job"]["inputs"]
        stored_pf = dispatched["create_job"]["inputs"]["_preflight"]
        assert stored_pf["counter_target"] == {
            "source_label": "target.pdb",
            "chain": "A",
            "residue_count": 20,
            "hotspots": {"surviving": [], "dropped": []},
        }
        assert stored_pf["size_envelope"]["contrastive_max_complex_aa"] == 85
        assert stored_pf["size_envelope"]["contrastive_total_aa"] == 170

    def test_from_job_preserves_mosaic_preset_instead_of_forcing_pilot(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        prior = SimpleNamespace(
            id="job-prior-9",
            tool="bindcraft",
            preset="pilot",
            status="succeeded",
            inputs={
                "preset": "pilot",
                "target_chain": "A",
                "hotspot_residues": [50, 54],
                "_pdb_storage_path": "u-mosaic/job-prior-9/t.pdb",
                "_pdb_filename": "t.pdb",
            },
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=prior), \
                patch("blueprints.tools.input_exists", return_value=True), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}):
            resp = client.get("/tools/mosaic?from_job=job-prior-9")
        import re

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        # Should NOT force non-existent preset="pilot"; first radio ("single_target") stays checked.
        assert re.search(r'value="single_target"\s+checked', html)

    def test_candidate_pdb_route_serves_mmcif_mime_and_results_renders_dual_toggle(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        job = SimpleNamespace(
            id="job-m-res",
            user_id="u-mosaic",
            tool="mosaic",
            preset="contrastive",
            status="succeeded",
            name="Mosaic contrastive run",
            created_at="2026-12-22T00:00:00Z",
            started_at="2026-12-22T00:00:10Z",
            completed_at="2026-12-22T00:05:10Z",
            actual_credits=0,
            gpu_seconds_used=120,
            modal_function_call_id="fc-1",
            campaign_label=None,
            target_id=None,
            inputs={
                "preset": "contrastive",
                "target_chain": "A",
                "counter_target_chain": "B",
                "negative_weight": 1.0,
                "binder_length_min": 65,
                "binder_length_max": 65,
                "num_designs": 1,
                "seed": 42,
                "no_cys": True,
                "use_mpnn": True,
            },
            result={
                "mode": "contrastive",
                "target_resolved_hotspots": [
                    {"chain": "A", "resname_1": "L", "author_resseq": 50, "icode": ""}
                ],
                "candidates": [
                    {
                        "rank": 1,
                        "name": "mosaic_design_000",
                        "pdb_key": "designs/mosaic_design_000_on_target.cif",
                        "counter_pdb_key": "designs/mosaic_design_000_counter_target.cif",
                        "pdb_download_key": "designs/mosaic_design_000_on_target.pdb",
                        "counter_pdb_download_key": "designs/mosaic_design_000_counter_target.pdb",
                        "sequence": "M" * 65,
                        "scores": {
                            "ipTM": 0.84,
                            "pLDDT": 90.5,
                            "i_pae": 4.2,
                            "counter_ipTM": 0.14,
                            "selectivity_iptm_delta": 0.70,
                        },
                    },
                    {
                        "rank": 2,
                        "name": "mosaic_design_001",
                        "pdb_key": "designs/mosaic_design_001_on_target.cif",
                        "sequence": "A" * 65,
                        "scores": {
                            "ipTM": 0.7501,
                            "pLDDT": 88.0,
                            "i_pae": 5.5,
                            "counter_ipTM": 0.7503,
                            "selectivity_iptm_delta": -0.0002,
                        },
                    },
                    {
                        "rank": 3,
                        "name": "mosaic_design_002",
                        "pdb_key": "designs/mosaic_design_002_on_target.cif",
                        "sequence": "G" * 65,
                        "scores": {
                            "ipTM": 0.60,
                            "pLDDT": 82.0,
                            "i_pae": 7.0,
                            "counter_ipTM": 0.725,
                            "selectivity_iptm_delta": -0.125,
                        },
                    },
                ],
            },
            error=None,
            error_message=None,
            progress_log=[],
            partial_candidates=[],
            share_token=None,
            is_public=False,
        )
        with patch("blueprints.jobs.load_user_context", return_value=self._ctx()), \
                patch("blueprints.jobs.get_job", return_value=job), \
                patch("blueprints.jobs.output_exists", return_value=True), \
                patch("blueprints.jobs.download_output", return_value=b"data_on\n"):
            resp_cif = client.get("/api/jobs/job-m-res/pdb/mosaic_design_000_on_target.cif")
            resp_prefixed = client.get(
                "/api/jobs/job-m-res/pdb/designs/mosaic_design_000_counter_target.cif"
            )
        assert resp_cif.status_code == 200
        assert resp_cif.mimetype == "chemical/x-mmcif"
        assert resp_prefixed.status_code == 200
        assert resp_prefixed.mimetype == "chemical/x-mmcif"

        from shared import score_legends as _sl

        counter_ipae_leg = _sl.get_legend("mosaic", "counter_i_pae")
        assert counter_ipae_leg is not None
        assert counter_ipae_leg["direction"] == "higher_is_better"

        with patch("blueprints.jobs.load_user_context", return_value=self._ctx()), \
                patch("blueprints.jobs.get_job", return_value=job), \
                patch("blueprints.jobs.cofold_scores_for_source", return_value={}), \
                patch("shared.wallet.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}):
            resp_page = client.get("/jobs/job-m-res")
        assert resp_page.status_code == 200
        html = resp_page.get_data(as_text=True)
        assert "On-target complex" in html
        assert "Counter-target complex" in html
        assert 'aria-pressed="true"' in html
        assert 'aria-pressed="false"' in html
        assert ".complex-toggle-btn.is-active" in html
        assert "+0.700" in html
        assert "-0.125" in html
        assert ">-0.000</td>" not in html
        assert ">+0.000</td>" not in html
        assert ">0.000</td>" in html
        assert "toggle between the on-target and counter-target complexes" in html
        assert "side by side" not in html
        assert "mol-viewer-counter-" in html
        assert "A:L50" in html

        from shared.metric_glossary import format_value

        assert format_value("selectivity_iptm_delta", 0.7) == "+0.700"
        assert format_value("selectivity_iptm_delta", -0.125) == "-0.125"
        assert format_value("selectivity_iptm_delta", 0.0) == "0.000"
        assert format_value("selectivity_iptm_delta", -0.0) == "0.000"
        assert format_value("selectivity_iptm_delta", -0.0002) == "0.000"
        assert format_value("selectivity_iptm_delta", 0.0002) == "0.000"

    def test_clone_preserves_zero_seed_and_zero_sharpen_steps(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        prior = SimpleNamespace(
            id="job-zero-vals",
            user_id="u-mosaic",
            tool="mosaic",
            preset="single_target",
            status="succeeded",
            inputs={
                "preset": "single_target",
                "target_chain": "A",
                "hotspot_residues": ["A:L54"],
                "binder_length_min": 65,
                "binder_length_max": 65,
                "num_designs": 4,
                "seed": 0,
                "n_steps": 75,
                "sharpen_steps": 0,
                "no_cys": False,
                "use_mpnn": False,
            },
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=prior), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}):
            resp = client.get("/tools/mosaic?clone_from=job-zero-vals")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'id="seed" min="0" max="2147483647" value="0"' in html
        assert 'id="sharpen_steps" min="0" max="100" value="0"' in html
        assert 'value="A:L54"' in html
        # Single-target mode renders hidden contrastive fieldset disabled so
        # browser HTML5 constraint validation never blocks single-target submits.
        assert 'id="mosaic-contrastive-fieldset"' in html
        assert 'id="mosaic-contrastive-fieldset" style="border:0; padding:0; margin:0; min-width:0;" disabled>' in html

        prior_b = SimpleNamespace(
            id="job-contrastive-open",
            user_id="u-mosaic",
            tool="mosaic",
            preset="contrastive",
            status="succeeded",
            inputs={
                **prior.inputs,
                "preset": "contrastive",
                "counter_target_chain": "B",
                "negative_weight": 1.25,
            },
        )
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=prior_b), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}):
            resp_b = client.get("/tools/mosaic?clone_from=job-contrastive-open")
        assert resp_b.status_code == 200
        html_b = resp_b.get_data(as_text=True)
        assert 'id="mosaic-contrastive-fieldset" style="border:0; padding:0; margin:0; min-width:0;" >' in html_b

    def test_validate_route_and_error_rerender_and_filename_collision_and_bad_token(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        pdb_bytes = _make_pdb("A", n_res=20, start=50)

        # 1. /tools/mosaic/validate rejects contrastive without counter-target.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()):
            resp_val_miss = client.post(
                "/tools/mosaic/validate",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "A",
                    "target_pdb": (io.BytesIO(pdb_bytes), "target.pdb"),
                },
                content_type="multipart/form-data",
            )
            assert resp_val_miss.status_code == 200
            assert resp_val_miss.get_json()["ok"] is False

            resp_val_ok = client.post(
                "/tools/mosaic/validate",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "A",
                    "target_pdb": (io.BytesIO(pdb_bytes), "target.pdb"),
                    "counter_target_pdb": (io.BytesIO(pdb_bytes), "counter.pdb"),
                },
                content_type="multipart/form-data",
            )
            assert resp_val_ok.status_code == 200
            assert resp_val_ok.get_json()["ok"] is True

        # 2. Malformed reuse_counter_pdb_token rejected before create_job, and
        #    error re-render formats hotspot lists as comma-separated text (no repr).
        create_called = False

        def fail_if_called(**_kw):
            nonlocal create_called
            create_called = True
            raise AssertionError("create_job must not be called on bad counter token")

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("shared.wallet_guard.wallet_release_hold"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.create_job", side_effect=fail_if_called):
            resp_err = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "54, A:L58",
                    "counter_target_chain": "A",
                    "counter_hotspot_residues": "50, 52",
                    "reuse_counter_pdb_token": "not-a-job-token",
                    "target_pdb": (io.BytesIO(pdb_bytes), "target.pdb"),
                },
                content_type="multipart/form-data",
            )
        assert resp_err.status_code == 200
        assert not create_called
        err_html = resp_err.get_data(as_text=True)
        assert 'value="54,A:L58"' in err_html
        assert 'value="50,52"' in err_html
        assert "[54," not in err_html

        # 3. Colliding counter_-prefixed filenames never overwrite each other.
        uploaded: list[str] = []

        def fake_upload(*, user_id, job_id, filename, data, content_type="chemical/x-pdb"):
            uploaded.append(filename)
            return f"{user_id}/{job_id}/{filename}"

        def fake_create(**kwargs):
            return SimpleNamespace(
                id="job-col-1",
                job_token="tok-1",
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
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.create_job", side_effect=fake_create), \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.presigned_input_url", side_effect=lambda p, **_kw: f"https://s.invalid/{p}"), \
                patch("blueprints.tools.update_inputs"), \
                patch("blueprints.tools.set_modal_call"), \
                patch.object(mosaic_app.modal_client, "submit", return_value={"function_call_id": "fc-col"}):
            resp_col = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "A",
                    "target_pdb": (io.BytesIO(pdb_bytes), "counter_paralog.pdb"),
                    "counter_target_pdb": (io.BytesIO(pdb_bytes), "counter_paralog.pdb"),
                },
                content_type="multipart/form-data",
            )
        assert resp_col.status_code in (302, 303), resp_col.get_data(as_text=True)
        assert len(uploaded) == 2
        assert uploaded[0] == "counter_paralog.pdb"
        assert uploaded[1] != uploaded[0]
        assert uploaded[1].startswith("counter_target_")

    def test_submit_and_job_detail_render_contrastive_preflight_summary(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        target_bytes = _make_pdb("A", n_res=22, start=40)
        counter_bytes = _make_pdb("B", n_res=19, start=50)
        captured: dict = {}

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-m-cnt",
                job_token="tok-cnt",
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
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.upload_input", side_effect=lambda **kw: f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"), \
                patch("blueprints.tools.presigned_input_url", side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs"), \
                patch("blueprints.tools.set_modal_call"), \
                patch.object(mosaic_app.modal_client, "submit", return_value={"function_call_id": "fc-cnt"}):
            resp = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "A:L40, A:L44",
                    "counter_target_chain": "B",
                    "counter_hotspot_residues": "B:L50, B:L55",
                    "negative_weight": "0.75",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "num_designs": "2",
                    "seed": "7",
                    "no_cys_present": "1",
                    "no_cys": "1",
                    "use_mpnn_present": "1",
                    "use_mpnn": "1",
                    "target_pdb": (io.BytesIO(target_bytes), "1UBQ.pdb"),
                    "counter_target_pdb": (io.BytesIO(counter_bytes), "1NDD.pdb"),
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        pf = captured["inputs"]["_preflight"]
        assert pf["counter_target"] == {
            "source_label": "1NDD.pdb",
            "chain": "B",
            "residue_count": 19,
            "hotspots": {"surviving": ["B:L50", "B:L55"], "dropped": []},
        }

        job = SimpleNamespace(
            id="job-m-cnt",
            user_id="u-mosaic",
            tool="mosaic",
            preset="contrastive",
            status="running",
            name="Mosaic contrastive",
            created_at="2026-12-24T00:00:00Z",
            started_at="2026-12-24T00:00:05Z",
            completed_at=None,
            actual_credits=0,
            gpu_seconds_used=0,
            modal_function_call_id="fc-cnt",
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
            page = client.get("/jobs/job-m-cnt")
        assert page.status_code == 200
        body = " ".join(page.get_data(as_text=True).split())
        assert "PDB ready" in body
        assert "1UBQ.pdb" in body
        assert "Counter-target: <code>1NDD.pdb</code>, chain B, 19 residues." in body
        assert "Counter-target hotspots B:L50, B:L55 are all preserved." in body
        assert "Combined with binder: 87 aa (cap 600 aa)." in body
        assert (
            "Contrastive envelope: max single complex 87 aa (cap 450 aa), "
            "dual total 171 aa (cap 800 aa)."
        ) in body

    def test_submit_fresh_target_with_reused_counter_target_persists_preflight_and_gates(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        target_bytes = _make_pdb("A", n_res=22, start=40)
        counter_bytes = _make_pdb("B", n_res=19, start=50)
        big_counter_bytes = _make_pdb("B", n_res=400, start=1)
        prior = SimpleNamespace(
            id="job-prior-cnt",
            user_id="u-mosaic",
            inputs={
                "_counter_pdb_storage_path": "u-mosaic/job-prior-cnt/counter_1NDD.pdb",
                "_counter_pdb_filename": "counter_1NDD.pdb",
            },
        )
        captured: dict = {}

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-m-mix",
                job_token="tok-mix",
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
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior) as mock_get_job, \
                patch("blueprints.tools.download_input", return_value=counter_bytes) as mock_dl, \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.upload_input", side_effect=lambda **kw: f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"), \
                patch("blueprints.tools.copy_input", side_effect=lambda **kw: f"{kw['dest_user_id']}/{kw['dest_job_id']}/{kw['filename']}"), \
                patch("blueprints.tools.presigned_input_url", side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs"), \
                patch("blueprints.tools.set_modal_call"), \
                patch.object(mosaic_app.modal_client, "submit", return_value={"function_call_id": "fc-mix"}):
            resp = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "A:L40",
                    "counter_target_chain": "B",
                    "counter_hotspot_residues": "B:L50",
                    "negative_weight": "0.75",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "num_designs": "2",
                    "seed": "11",
                    "no_cys_present": "1",
                    "no_cys": "1",
                    "use_mpnn_present": "1",
                    "use_mpnn": "1",
                    "target_pdb": (io.BytesIO(target_bytes), "1UBQ.pdb"),
                    "reuse_counter_pdb_token": "job:job-prior-cnt",
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        assert mock_dl.call_count == 1
        mock_get_job.assert_called_with("job-prior-cnt", user_id="u-mosaic")
        assert mock_get_job.call_count == 2
        assert all(
            call.args == ("job-prior-cnt",) and call.kwargs == {"user_id": "u-mosaic"}
            for call in mock_get_job.call_args_list
        )
        pf = captured["inputs"]["_preflight"]
        assert pf["counter_target"] == {
            "source_label": "counter_1NDD.pdb",
            "chain": "B",
            "residue_count": 19,
            "hotspots": {"surviving": ["B:L50"], "dropped": []},
        }
        assert pf["size_envelope"]["contrastive_max_complex_aa"] == 87
        assert pf["size_envelope"]["contrastive_total_aa"] == 171

        job = SimpleNamespace(
            id="job-m-mix",
            user_id="u-mosaic",
            tool="mosaic",
            preset="contrastive",
            status="running",
            name="Mosaic mixed reuse",
            created_at="2026-12-24T00:00:00Z",
            started_at="2026-12-24T00:00:05Z",
            completed_at=None,
            actual_credits=0,
            gpu_seconds_used=0,
            modal_function_call_id="fc-mix",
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
            page = client.get("/jobs/job-m-mix")
        assert page.status_code == 200
        body = " ".join(page.get_data(as_text=True).split())
        assert "Counter-target: <code>counter_1NDD.pdb</code>, chain B, 19 residues." in body
        assert "Counter-target hotspot B:L50 is preserved." in body
        assert (
            "Contrastive envelope: max single complex 87 aa (cap 450 aa), "
            "dual total 171 aa (cap 800 aa)."
        ) in body

        # Oversized reused counter-target is rejected BEFORE create_job.
        create_called = False

        def fail_create(**_kw):
            nonlocal create_called
            create_called = True
            raise AssertionError("create_job must not run for oversized reused counter-target")

        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("shared.wallet_guard.wallet_release_hold"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior), \
                patch("blueprints.tools.download_input", return_value=big_counter_bytes), \
                patch("blueprints.tools.create_job", side_effect=fail_create):
            resp_big = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "B",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "target_pdb": (io.BytesIO(target_bytes), "1UBQ.pdb"),
                    "reuse_counter_pdb_token": "job:job-prior-cnt",
                },
                content_type="multipart/form-data",
            )
        assert resp_big.status_code == 200
        assert not create_called
        big_body = " ".join(resp_big.get_data(as_text=True).split())
        assert "Can&#39;t run this target as-is" in big_body or "Can't run this target as-is" in big_body
        assert (
            "Contrastive envelope: max single complex 465 aa (cap 450 aa), "
            "dual total 552 aa (cap 800 aa)."
        ) in big_body

        # Missing reused counter-target job is rejected BEFORE create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("shared.wallet_guard.wallet_release_hold"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=None), \
                patch("blueprints.tools.create_job", side_effect=fail_create):
            resp_miss = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "B",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "target_pdb": (io.BytesIO(target_bytes), "1UBQ.pdb"),
                    "reuse_counter_pdb_token": "job:job-missing",
                },
                content_type="multipart/form-data",
            )
        assert resp_miss.status_code == 200
        assert not create_called
        assert "Could not find the reused counter-target structure." in resp_miss.get_data(as_text=True)

    def test_non_dict_prior_inputs_fails_gracefully(self, mosaic_app):
        from blueprints.tools import _job_inputs_dict

        assert _job_inputs_dict(None) == {}
        assert _job_inputs_dict(SimpleNamespace(inputs=["list"])) == {}
        assert _job_inputs_dict(SimpleNamespace(inputs="bad")) == {}
        assert _job_inputs_dict(SimpleNamespace(inputs=123)) == {}
        assert _job_inputs_dict(SimpleNamespace(inputs={"k": "v"})) == {"k": "v"}

        client = mosaic_app.test_client()
        self._login(client)
        target_bytes = _make_pdb("A", n_res=22, start=40)
        malformed_list = SimpleNamespace(id="job-bad-list", user_id="u-mosaic", inputs=["bad"])
        malformed_str = SimpleNamespace(id="job-bad-str", user_id="u-mosaic", inputs="bad")

        # 1. tool_preflight target reuse with non-dict inputs returns 200 needs_fix.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=malformed_list):
            resp_pf_tgt = client.post(
                "/tools/mosaic/preflight",
                data={
                    "preset": "single_target",
                    "target_chain": "A",
                    "reuse_pdb_token": "job:job-bad-list",
                },
                content_type="multipart/form-data",
            )
        assert resp_pf_tgt.status_code == 200
        pf_tgt = resp_pf_tgt.get_json()
        assert pf_tgt["ok"] is False
        assert pf_tgt["kind"] == "needs_fix"
        assert "reused structure could not be found" in pf_tgt["reason"].lower()

        # 2. tool_preflight counter-target reuse with non-dict inputs fails closed cleanly.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("blueprints.tools.get_job", return_value=malformed_str), \
                patch("blueprints.tools.download_input") as mock_dl:
            resp_pf_cnt = client.post(
                "/tools/mosaic/preflight",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "B",
                    "target_pdb": (io.BytesIO(target_bytes), "1UBQ.pdb"),
                    "reuse_counter_pdb_token": "job:job-bad-str",
                },
                content_type="multipart/form-data",
            )
        assert resp_pf_cnt.status_code == 200
        pf_cnt = resp_pf_cnt.get_json()
        assert pf_cnt["ok"] is False
        assert pf_cnt["kind"] == "needs_fix"
        assert "reused counter-target structure could not be found" in pf_cnt["reason"].lower()
        assert mock_dl.call_count == 0

        # 3. tool_submit early counter-target reuse check rejects gracefully before create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("shared.wallet_guard.wallet_release_hold") as guard_rel_cnt, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=malformed_list) as mock_get_cnt, \
                patch("blueprints.tools.create_job") as mock_create:
            resp_sub_cnt = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "counter_target_chain": "B",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "target_pdb": (io.BytesIO(target_bytes), "1UBQ.pdb"),
                    "reuse_counter_pdb_token": "job:job-bad-list",
                },
                content_type="multipart/form-data",
            )
        assert resp_sub_cnt.status_code == 200
        assert mock_create.call_count == 0
        mock_get_cnt.assert_called_once_with("job-bad-list", user_id="u-mosaic")
        guard_rel_cnt.assert_called_once_with("hold-1", reason="view_early_return")
        assert "Could not find the reused counter-target structure." in resp_sub_cnt.get_data(as_text=True)

        # 4. tool_submit early target reuse check with non-dict inputs rejects before create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-2"), \
                patch("shared.wallet_guard.wallet_release_hold") as guard_rel_tgt, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=malformed_str) as mock_get_tgt, \
                patch("blueprints.tools.create_job") as mock_create_tgt:
            resp_sub_tgt = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "single_target",
                    "target_chain": "A",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "reuse_pdb_token": "job:job-bad-str",
                },
                content_type="multipart/form-data",
            )
        assert resp_sub_tgt.status_code == 200
        assert mock_create_tgt.call_count == 0
        mock_get_tgt.assert_called_once_with("job-bad-str", user_id="u-mosaic")
        guard_rel_tgt.assert_called_once_with("hold-2", reason="view_early_return")
        assert "Could not find the reused structure." in resp_sub_tgt.get_data(as_text=True)

    def test_full_clone_contrastive_persists_preflight_and_renders_job_detail(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        target_bytes = _make_pdb("A", n_res=22, start=40)
        counter_bytes = _make_pdb("B", n_res=19, start=50)
        # tool_form emits the same job:<id> token for both target and counter-target
        # when cloning a contrastive Mosaic run.
        prior_job = SimpleNamespace(
            id="job-prior-mc",
            user_id="u-mosaic",
            inputs={
                "_pdb_storage_path": "u-mosaic/job-prior-mc/1UBQ.pdb",
                "_pdb_filename": "1UBQ.pdb",
                "_counter_pdb_storage_path": "u-mosaic/job-prior-mc/counter_1NDD.pdb",
                "_counter_pdb_filename": "counter_1NDD.pdb",
            },
        )
        captured: dict = {}
        uploaded: list[dict] = []

        def fake_get_job(job_id, *, user_id):
            assert user_id == "u-mosaic"
            return prior_job if job_id == "job-prior-mc" else None

        def fake_download(path):
            if path == "u-mosaic/job-prior-mc/1UBQ.pdb":
                return target_bytes
            if path == "u-mosaic/job-prior-mc/counter_1NDD.pdb":
                return counter_bytes
            raise AssertionError(f"unexpected download path: {path}")

        def fake_upload(**kw):
            uploaded.append(kw)
            return f"{kw['user_id']}/{kw['job_id']}/{kw['filename']}"

        def fake_create_job(**kwargs):
            captured["inputs"] = kwargs["inputs"]
            return SimpleNamespace(
                id="job-m-clone",
                job_token="tok-m-clone",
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
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", side_effect=fake_get_job) as mock_get, \
                patch("blueprints.tools.download_input", side_effect=fake_download) as mock_dl, \
                patch("shared.storage.download_input") as mock_storage_dl, \
                patch("blueprints.tools.copy_input") as mock_copy, \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.presigned_input_url", side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs") as mock_update, \
                patch("blueprints.tools.set_modal_call"), \
                patch("blueprints.tools._verify_reuse_pdb_bytes") as mock_verify, \
                patch.object(mosaic_app.modal_client, "submit", return_value={"function_call_id": "fc-clone"}):
            resp = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "contrastive",
                    "target_chain": "A",
                    "hotspot_residues": "A:L40, A:L44",
                    "counter_target_chain": "B",
                    "counter_hotspot_residues": "B:L50, B:L55",
                    "negative_weight": "0.75",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "num_designs": "2",
                    "seed": "7",
                    "no_cys_present": "1",
                    "no_cys": "1",
                    "use_mpnn_present": "1",
                    "use_mpnn": "1",
                    "reuse_pdb_token": "job:job-prior-mc",
                    "reuse_counter_pdb_token": "job:job-prior-mc",
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        # Single get_job for the shared job id and single download_input per object
        # (no hidden re-download through copy_input).
        mock_get.assert_called_once_with("job-prior-mc", user_id="u-mosaic")
        assert mock_dl.call_count == 2
        mock_storage_dl.assert_not_called()
        mock_copy.assert_not_called()
        mock_verify.assert_not_called()
        assert [(u["filename"], u["content_type"], u["data"]) for u in uploaded] == [
            ("1UBQ.pdb", "chemical/x-pdb", target_bytes),
            ("counter_1NDD.pdb", "chemical/x-pdb", counter_bytes),
        ]
        pf = captured["inputs"]["_preflight"]
        assert pf["source_label"] == "1UBQ.pdb"
        assert pf["counter_target"] == {
            "source_label": "counter_1NDD.pdb",
            "chain": "B",
            "residue_count": 19,
            "hotspots": {"surviving": ["B:L50", "B:L55"], "dropped": []},
        }
        assert pf["size_envelope"]["contrastive_max_complex_aa"] == 87
        assert pf["size_envelope"]["contrastive_total_aa"] == 171
        assert mock_update.call_args.args[1]["_preflight"] == pf

        job = SimpleNamespace(
            id="job-m-clone",
            user_id="u-mosaic",
            tool="mosaic",
            preset="contrastive",
            status="running",
            name="Mosaic cloned contrastive",
            created_at="2026-12-24T00:00:00Z",
            started_at="2026-12-24T00:00:05Z",
            completed_at=None,
            actual_credits=0,
            gpu_seconds_used=0,
            modal_function_call_id="fc-clone",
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
            page = client.get("/jobs/job-m-clone")
        assert page.status_code == 200
        body = " ".join(page.get_data(as_text=True).split())
        assert "PDB ready" in body
        assert "1UBQ.pdb" in body
        assert "Counter-target: <code>counter_1NDD.pdb</code>, chain B, 19 residues." in body
        assert "Counter-target hotspots B:L50, B:L55 are all preserved." in body
        assert "Combined with binder: 87 aa (cap 600 aa)." in body
        assert (
            "Contrastive envelope: max single complex 87 aa (cap 450 aa), "
            "dual total 171 aa (cap 800 aa)."
        ) in body

    def test_full_clone_mosaic_preserves_native_cif_without_conversion(self, mosaic_app):
        client = mosaic_app.test_client()
        self._login(client)
        cif_bytes = _make_multichar_cif("AA", n_res=25)
        prior_cif = SimpleNamespace(
            id="job-prior-cif",
            user_id="u-mosaic",
            inputs={
                "_pdb_storage_path": "u-mosaic/job-prior-cif/target.cif",
                "_pdb_filename": "target.cif",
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
                id="job-m-cif-clone",
                job_token="tok-m-cif",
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
                patch("shared.wallet_guard.open_live_run", return_value="hold-1"), \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior_cif) as mock_get, \
                patch("blueprints.tools.download_input", return_value=cif_bytes) as mock_dl, \
                patch("shared.storage.download_input") as mock_storage_dl, \
                patch("blueprints.tools.convert_cif_to_pdb_bytes") as mock_convert, \
                patch("blueprints.tools.copy_input") as mock_copy, \
                patch("blueprints.tools.upload_input", side_effect=fake_upload), \
                patch("blueprints.tools.create_job", side_effect=fake_create_job), \
                patch("blueprints.tools.presigned_input_url", side_effect=lambda p, **_kw: f"https://storage.invalid/{p}"), \
                patch("blueprints.tools.update_inputs"), \
                patch("blueprints.tools.set_modal_call"), \
                patch.object(mosaic_app.modal_client, "submit", return_value={"function_call_id": "fc-cif"}):
            resp = client.post(
                "/tools/mosaic/submit",
                data={
                    "preset": "single_target",
                    "target_chain": "AA",
                    "hotspot_residues": "AA:L101, 105",
                    "binder_length_min": "65",
                    "binder_length_max": "65",
                    "num_designs": "2",
                    "seed": "5",
                    "reuse_pdb_token": "job:job-prior-cif",
                },
                content_type="multipart/form-data",
            )
        assert resp.status_code in (302, 303), resp.get_data(as_text=True)
        assert mock_get.call_count == 1
        assert mock_dl.call_count == 1
        mock_storage_dl.assert_not_called()
        mock_convert.assert_not_called()
        mock_copy.assert_not_called()
        assert [(u["filename"], u["content_type"], u["data"]) for u in uploaded] == [
            ("target.cif", "chemical/x-mmcif", cif_bytes),
        ]
        pf = captured["inputs"]["_preflight"]
        assert pf["source_label"] == "target.cif"
        assert pf["hotspots"]["surviving"] == ["AA:L101", "AA:L105"]

    def test_full_clone_mosaic_rejections_release_hold_without_creating_job(self, mosaic_app):
        from shared.storage import StorageError

        client = mosaic_app.test_client()
        self._login(client)
        target_bytes = _make_pdb("A", n_res=22, start=40)
        big_counter_bytes = _make_pdb("B", n_res=400, start=1)
        prior_target = SimpleNamespace(
            id="job-prior-t",
            user_id="u-mosaic",
            inputs={
                "_pdb_storage_path": "u-mosaic/job-prior-t/1UBQ.pdb",
                "_pdb_filename": "1UBQ.pdb",
            },
        )
        prior_counter = SimpleNamespace(
            id="job-prior-c",
            user_id="u-mosaic",
            inputs={
                "_counter_pdb_storage_path": "u-mosaic/job-prior-c/counter_big.pdb",
                "_counter_pdb_filename": "counter_big.pdb",
            },
        )
        base_data = {
            "preset": "contrastive",
            "target_chain": "A",
            "hotspot_residues": "A:L40",
            "counter_target_chain": "B",
            "binder_length_min": "65",
            "binder_length_max": "65",
            "reuse_pdb_token": "job:job-prior-t",
            "reuse_counter_pdb_token": "job:job-prior-c",
        }

        def _get_job(job_id, *, user_id):
            assert user_id == "u-mosaic"
            return {"job-prior-t": prior_target, "job-prior-c": prior_counter}.get(job_id)

        # 1. Missing or unowned primary target job: rejected before download/create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-miss"), \
                patch("shared.wallet_guard.wallet_release_hold") as guard_rel, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=None) as mock_get, \
                patch("blueprints.tools.download_input") as mock_dl, \
                patch("blueprints.tools.create_job") as mock_create, \
                patch.object(mosaic_app.modal_client, "submit") as mock_submit:
            resp = client.post(
                "/tools/mosaic/submit",
                data={**base_data, "preset": "single_target", "reuse_pdb_token": "job:job-other-user"},
                content_type="multipart/form-data",
            )
        assert resp.status_code == 200
        assert "Could not find the reused structure." in resp.get_data(as_text=True)
        mock_get.assert_called_once_with("job-other-user", user_id="u-mosaic")
        mock_dl.assert_not_called()
        mock_create.assert_not_called()
        mock_submit.assert_not_called()
        guard_rel.assert_called_once_with("hold-miss", reason="view_early_return")

        # 2. StorageError loading primary target job: rejected before create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-err"), \
                patch("shared.wallet_guard.wallet_release_hold") as guard_rel, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", return_value=prior_target), \
                patch("blueprints.tools.download_input", side_effect=StorageError("boom")), \
                patch("blueprints.tools.create_job") as mock_create, \
                patch.object(mosaic_app.modal_client, "submit") as mock_submit:
            resp = client.post(
                "/tools/mosaic/submit",
                data={**base_data, "preset": "single_target"},
                content_type="multipart/form-data",
            )
        assert resp.status_code == 200
        assert "Could not load the reused structure from storage." in resp.get_data(as_text=True)
        mock_create.assert_not_called()
        mock_submit.assert_not_called()
        guard_rel.assert_called_once_with("hold-err", reason="view_early_return")

        # 3. Oversized cloned counter-target: needs_fix panel + release_hold, no create_job.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-big"), \
                patch("shared.wallet_guard.wallet_release_hold"), \
                patch("blueprints.tools.wallet_release_hold") as tools_rel, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", side_effect=_get_job), \
                patch("blueprints.tools.download_input", side_effect=lambda p: target_bytes if "1UBQ" in p else big_counter_bytes), \
                patch("blueprints.tools.create_job") as mock_create, \
                patch.object(mosaic_app.modal_client, "submit") as mock_submit:
            resp = client.post(
                "/tools/mosaic/submit",
                data=base_data,
                content_type="multipart/form-data",
            )
        assert resp.status_code == 200
        body = " ".join(resp.get_data(as_text=True).split())
        assert (
            "Contrastive envelope: max single complex 465 aa (cap 450 aa), "
            "dual total 552 aa (cap 800 aa)."
        ) in body
        mock_create.assert_not_called()
        mock_submit.assert_not_called()
        tools_rel.assert_called_once_with("hold-big", reason="preflight_failed")

        # 4. Corrupt cloned counter-target: rejected pre-create_job by inspection
        #    even before preflight_for_tool runs.
        with patch("blueprints.tools.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.load_user_context", return_value=self._ctx()), \
                patch("shared.wallet_guard.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("shared.wallet_guard.wallet_preflight",
                      return_value=SimpleNamespace(allow=True, reason=None, balance_usd=Decimal("25.00"))), \
                patch("shared.wallet_guard.open_live_run", return_value="hold-bad-c"), \
                patch("shared.wallet_guard.wallet_release_hold") as guard_rel, \
                patch("blueprints.tools.get_or_create_wallet",
                      return_value={"balance_usd": 25, "wallet_frozen": False}), \
                patch("blueprints.tools.get_job", side_effect=_get_job), \
                patch("blueprints.tools.download_input", side_effect=lambda p: target_bytes if "1UBQ" in p else b"not a pdb\n"), \
                patch("blueprints.tools.create_job") as mock_create, \
                patch.object(mosaic_app.modal_client, "submit") as mock_submit:
            resp = client.post(
                "/tools/mosaic/submit",
                data=base_data,
                content_type="multipart/form-data",
            )
        assert resp.status_code == 200
        assert "Counter-target structure:" in resp.get_data(as_text=True)
        mock_create.assert_not_called()
        mock_submit.assert_not_called()
        guard_rel.assert_called_once_with("hold-bad-c", reason="view_early_return")
