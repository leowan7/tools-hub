"""Offline unit tests for ``tools/mosaic`` (escalante-bio/mosaic atomic tool).

Runs completely offline using ``tools-hub/venv/Scripts/python.exe`` without
touching live Supabase ``.env``, JAX GPU, or Modal compute. Covers:
1. Payload validation (Mode A single-target and Mode B contrastive).
2. PDB / mmCIF hotspot parsing and residue-identity verification (never silently
   offsets author numbering).
3. Contrastive differentiable loss plan assembly (signs, weights, NoCys, MPNN).
4. Complete raw archive capture contract (``_ship_raw`` and ``_stash_raw``).
5. Strict 100% MIT stack & Modal Volume hygiene (reuses ``boltz2-weights``,
   dedicated ``ranomics-mosaic-raw``, zero PyRosetta / non-commercial weights).
"""

from __future__ import annotations

import pathlib
import tarfile
from unittest.mock import MagicMock

import pytest

from tools.mosaic import meta as mosaic_meta
from tools.mosaic import modal_app as mosaic_modal_app
from tools.mosaic import run_pipeline as mp

_REPO = pathlib.Path(__file__).resolve().parents[1]

# Synthetic PDB with non-1-based author numbering AND an insertion gap:
# Chain A residues: LEU 50 (idx 0), ALA 51 (idx 1), GLY 52 (idx 2), TYR 60 (idx 3), TRP 61 (idx 4)
# Chain B residue:  VAL 50 (idx 0)
_SAMPLE_PDB = """\
ATOM      1  CA  LEU A  50      10.000  10.000  10.000  1.00 20.00           C
ATOM      2  CA  ALA A  51      13.800  10.000  10.000  1.00 20.00           C
ATOM      3  CA  GLY A  52      17.600  10.000  10.000  1.00 20.00           C
ATOM      4  CA  TYR A  60      21.400  10.000  10.000  1.00 20.00           C
ATOM      5  CA  TRP A  61      25.200  10.000  10.000  1.00 20.00           C
ATOM      6  CA  VAL B  50      30.000  10.000  10.000  1.00 20.00           C
END
"""

# Synthetic mmCIF with non-1-based auth_seq_id (105, 106, 110)
_SAMPLE_CIF = """\
data_test
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_atom_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_seq_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.pdbx_PDB_model_num
ATOM 1 CA PHE A 1 A 105 ? 1
ATOM 2 CA ASP A 2 A 106 ? 1
ATOM 3 CA LYS A 3 A 110 ? 1
"""


# ---------------------------------------------------------------------------
# 1. Payload validation
# ---------------------------------------------------------------------------


class TestPayloadValidation:
    def _base_payload(self, **overrides):
        spec = {
            "input_presigned_url": "https://example.invalid/target.pdb",
            "target_chain": "A",
            "hotspot_residues": [50, 60],
            "binder_length": [60, 90],
            "num_designs": 4,
            "seed": 42,
            "no_cys": True,
        }
        spec.update(overrides)
        return {"job_id": "test-job-1", "job_spec": spec}

    def test_valid_mode_a_range_length(self):
        cfg = mp.validate_job_spec(self._base_payload())
        assert cfg["mode"] == "single_target"
        assert cfg["target_chain"] == "A"
        assert cfg["binder_length_min"] == 60
        assert cfg["binder_length_max"] == 90
        assert cfg["num_designs"] == 4
        assert cfg["seed"] == 42
        assert cfg["no_cys"] is True
        assert cfg["counter_target_presigned_url"] is None
        assert cfg["negative_weight"] is None

    def test_valid_mode_a_fixed_int_length(self):
        cfg = mp.validate_job_spec(self._base_payload(binder_length=75))
        assert cfg["binder_length_min"] == 75
        assert cfg["binder_length_max"] == 75

    def test_valid_mode_b_contrastive(self):
        cfg = mp.validate_job_spec(
            self._base_payload(
                counter_target_presigned_url="https://example.invalid/paralog.pdb",
                counter_target_chain="B",
                counter_hotspot_residues=["B50"],
                negative_weight=0.8,
            )
        )
        assert cfg["mode"] == "contrastive"
        assert cfg["counter_target_chain"] == "B"
        assert cfg["negative_weight"] == pytest.approx(0.8)
        assert len(cfg["counter_hotspot_specs"]) == 1
        assert cfg["counter_hotspot_specs"][0].author_resseq == 50

    @pytest.mark.parametrize("bad_seed", [None, True, False, "42", 42.5, -1])
    def test_rejects_non_explicit_int_seed(self, bad_seed):
        with pytest.raises(ValueError, match="seed"):
            mp.validate_job_spec(self._base_payload(seed=bad_seed))

    def test_rejects_missing_target_url(self):
        with pytest.raises(ValueError, match="input_presigned_url"):
            mp.validate_job_spec(self._base_payload(input_presigned_url=""))

    @pytest.mark.parametrize("bad_len", [10, 500, [90, 60], [60], True, "75"])
    def test_rejects_invalid_binder_length(self, bad_len):
        with pytest.raises(ValueError, match="binder_length"):
            mp.validate_job_spec(self._base_payload(binder_length=bad_len))

    def test_rejects_negative_weight_without_counter_target(self):
        with pytest.raises(ValueError, match="counter_target_presigned_url"):
            mp.validate_job_spec(self._base_payload(negative_weight=0.5))

    def test_rejects_zero_negative_weight_in_contrastive_mode(self):
        with pytest.raises(ValueError, match="negative_weight"):
            mp.validate_job_spec(
                self._base_payload(
                    counter_target_presigned_url="https://example.invalid/paralog.pdb",
                    negative_weight=0.0,
                )
            )


# ---------------------------------------------------------------------------
# 2. Hotspot parsing & residue-identity verification (no silent offset)
# ---------------------------------------------------------------------------


class TestHotspotVerification:
    def test_pdb_author_numbering_never_silently_offsets(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        assert [r.author_resseq for r in residues] == [50, 51, 52, 60, 61]

        specs = mp.parse_hotspot_specs([50, "A60", "A:W61"])
        resolved = mp.resolve_and_verify_hotspots(specs, "A", residues)
        # Author 50 -> 0-based index 0; Author 60 -> 0-based index 3 (NOT 59!); Author 61 -> 4
        assert [(h.author_resseq, h.resname_1, h.target_seq_idx_0based) for h in resolved] == [
            (50, "L", 0),
            (60, "Y", 3),
            (61, "W", 4),
        ]

    def test_cif_author_numbering_and_3letter_identity(self, tmp_path):
        cif_path = tmp_path / "target.cif"
        cif_path.write_text(_SAMPLE_CIF, encoding="utf-8")
        residues = mp.extract_chain_residues(cif_path, "A")
        specs = mp.parse_hotspot_specs("A:PHE105, LYS110")
        resolved = mp.resolve_and_verify_hotspots(specs, "A", residues)
        assert [(h.author_resseq, h.resname_3, h.target_seq_idx_0based) for h in resolved] == [
            (105, "PHE", 0),
            (110, "LYS", 2),
        ]

    def test_rejects_missing_residue_in_gap_without_offsetting(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        specs = mp.parse_hotspot_specs([55])
        with pytest.raises(ValueError, match="Refusing to silently offset"):
            mp.resolve_and_verify_hotspots(specs, "A", residues)

    def test_rejects_residue_identity_mismatch_inline(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        # Residue 50 is LEU, not ALA
        specs = mp.parse_hotspot_specs(["A:ALA50"])
        with pytest.raises(ValueError, match="identity mismatch"):
            mp.resolve_and_verify_hotspots(specs, "A", residues)

    def test_rejects_residue_identity_mismatch_via_dict(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        specs = mp.parse_hotspot_specs([50, 60])
        with pytest.raises(ValueError, match="identity mismatch"):
            mp.resolve_and_verify_hotspots(
                specs, "A", residues, expected_identities={50: "L", 60: "G"}
            )

    def test_rejects_chain_mismatch(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        specs = mp.parse_hotspot_specs(["B50"])
        with pytest.raises(ValueError, match="does not match target_chain"):
            mp.resolve_and_verify_hotspots(specs, "A", residues)

    def test_rejects_duplicate_hotspots(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        specs = mp.parse_hotspot_specs(["A50", "A:L50"])
        with pytest.raises(ValueError, match="Duplicate hotspot"):
            mp.resolve_and_verify_hotspots(specs, "A", residues)


# ---------------------------------------------------------------------------
# 3. Contrastive loss config assembly
# ---------------------------------------------------------------------------


class TestContrastiveLossPlan:
    def _resolved(self, chain, pairs):
        return [
            mp.ResolvedHotspot(
                chain=chain,
                author_resseq=resseq,
                icode="",
                resname_3="LEU",
                resname_1="L",
                target_seq_idx_0based=idx,
            )
            for resseq, idx in pairs
        ]

    def test_mode_a_loss_plan_with_no_cys_and_mpnn(self):
        cfg = mp.validate_job_spec(
            {
                "job_spec": {
                    "input_presigned_url": "https://example.invalid/t.pdb",
                    "seed": 7,
                    "no_cys": True,
                    "use_mpnn": True,
                }
            }
        )
        plan = mp.build_loss_plan(cfg, target_hotspots=self._resolved("A", [(50, 0), (60, 3)]))
        assert plan["mode"] == "single_target"
        assert plan["no_cys"] is True
        assert plan["sequence_alphabet_dim"] == 19
        assert plan["on_target"]["sign"] == +1.0
        assert plan["on_target"]["epitope_idx"] == [0, 3]
        assert plan["off_target"] is None
        term_names = [t["term"] for t in plan["on_target"]["terms"]]
        assert "BinderTargetContact" in term_names
        assert "WithinBinderContact" in term_names
        assert "IPTMLoss" in term_names
        assert "BinderTargetPAE" in term_names
        assert "InverseFoldingSequenceRecovery" in term_names

    def test_mode_b_contrastive_loss_plan_negates_off_target(self):
        cfg = mp.validate_job_spec(
            {
                "job_spec": {
                    "input_presigned_url": "https://example.invalid/t.pdb",
                    "counter_target_presigned_url": "https://example.invalid/paralog.pdb",
                    "counter_target_chain": "B",
                    "negative_weight": 0.75,
                    "seed": 11,
                    "no_cys": False,
                }
            }
        )
        plan = mp.build_loss_plan(
            cfg,
            target_hotspots=self._resolved("A", [(50, 0)]),
            counter_hotspots=self._resolved("B", [(50, 2), (55, 5)]),
        )
        assert plan["mode"] == "contrastive"
        assert plan["sequence_alphabet_dim"] == 20
        assert plan["on_target"]["sign"] == +1.0
        assert plan["off_target"] is not None
        assert plan["off_target"]["sign"] == pytest.approx(-0.75)
        assert plan["off_target"]["negative_weight"] == pytest.approx(0.75)
        assert plan["off_target"]["epitope_idx"] == [2, 5]
        off_terms = [t["term"] for t in plan["off_target"]["terms"]]
        assert off_terms == ["BinderTargetContact", "IPTMLoss", "BinderTargetPAE"]


# ---------------------------------------------------------------------------
# 4. Raw archive contract
# ---------------------------------------------------------------------------


class TestRawArchiveContract:
    def test_ship_raw_archives_complete_work_tree(self, tmp_path):
        work_dir = tmp_path / "mosaic_work"
        design_dir = work_dir / "designs" / "mosaic_design_000"
        design_dir.mkdir(parents=True)
        expected_files = [
            work_dir / "config_used.json",
            design_dir / "on_target.cif",
            design_dir / "on_target.pdb",
            design_dir / "on_target_pae.npz",
            design_dir / "on_target_pae.json",
            design_dir / "on_target_confidence.json",
            design_dir / "counter_target.cif",
            design_dir / "counter_target_pae.npz",
            design_dir / "trajectory.json",
            design_dir / "pssm.npz",
        ]
        for f in expected_files:
            f.write_text("payload", encoding="utf-8")

        archive_path = tmp_path / "raw_archive.tgz"
        ok = mp._ship_raw(work_dir, dest=str(archive_path))
        assert ok is True
        assert archive_path.is_file()

        with tarfile.open(archive_path, "r:gz") as tf:
            names = set(tf.getnames())
        for f in expected_files:
            rel = "mosaic_work/" + f.relative_to(work_dir).as_posix()
            assert rel in names, f"Missing {rel} from raw archive"

    def test_ship_raw_refuses_dest_inside_work_dir(self, tmp_path):
        work_dir = tmp_path / "mosaic_work"
        work_dir.mkdir()
        (work_dir / "config_used.json").write_text("{}", encoding="utf-8")
        inside_dest = work_dir / "raw_archive.tgz"
        assert mp._ship_raw(work_dir, dest=str(inside_dest)) is False
        assert not inside_dest.exists()

    def test_stash_raw_sanitizes_job_id_and_returns_volume_keys(self, tmp_path, monkeypatch):
        src_archive = tmp_path / "raw_archive.tgz"
        src_archive.write_bytes(b"fake-tgz-bytes")
        raw_mount = tmp_path / "raw_mount"
        fake_vol = MagicMock()

        monkeypatch.setattr(mosaic_modal_app, "_RAW_ARCHIVE", str(src_archive))
        monkeypatch.setattr(mosaic_modal_app, "_RAW_MOUNT", str(raw_mount))
        monkeypatch.setattr(mosaic_modal_app, "raw", fake_vol)

        info = mosaic_modal_app._stash_raw("../../evil/job 123")
        assert info["raw_tgz_volume"] == "ranomics-mosaic-raw"
        assert info["raw_tgz_volume_path"].endswith("evil_job_123.tgz")
        assert pathlib.Path(info["raw_tgz_volume_path"]).is_file()
        fake_vol.commit.assert_called_once()


# ---------------------------------------------------------------------------
# 5. Strict 100% MIT & Modal Volume hygiene
# ---------------------------------------------------------------------------


class TestLicenseAndVolumeHygiene:
    def test_dockerfile_has_zero_non_commercial_or_pyrosetta_deps(self):
        dockerfile = (_REPO / "tools/mosaic/Dockerfile.modal").read_text(encoding="utf-8")
        # Check non-comment executable lines only
        exec_lines = "\n".join(
            ln for ln in dockerfile.splitlines() if not ln.lstrip().startswith("#")
        ).lower()
        for forbidden in ("pyrosetta", "alphafold3", "esm3", "protenix", "opendde_v2_co.pt"):
            assert forbidden not in exec_lines, f"Forbidden dependency {forbidden!r} in Dockerfile.modal"

    def test_modal_app_reuses_boltz2_weights_and_dedicated_raw_volume(self):
        assert mosaic_modal_app._WEIGHTS_VOLUME == "boltz2-weights"
        assert mosaic_modal_app._RAW_VOLUME == "ranomics-mosaic-raw"
        assert hasattr(mosaic_modal_app, "check")
        assert hasattr(mosaic_modal_app, "run_tool")

    def test_meta_and_catalog_registration(self):
        from shared.tools_catalog import _TOOL_CATEGORIES

        assert _TOOL_CATEGORIES["mosaic"] == "Make new binders for my target"
        assert "escalante-bio/mosaic" in mosaic_meta.github_url
        assert "zenodo" in mosaic_meta.paper_url.lower()
        assert mosaic_meta.about["what_it_is"]
