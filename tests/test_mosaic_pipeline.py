"""Offline unit tests for ``tools/mosaic`` (escalante-bio/mosaic atomic tool).

Runs completely offline using ``tools-hub/venv/Scripts/python.exe`` without
touching live Supabase ``.env``, JAX GPU, or Modal compute. Covers:
1. Payload validation & trust-boundary URL precedence (Mode A & Mode B).
2. PDB / mmCIF parsing trust boundaries (multi-model, altLoc, calcium ions vs
   modified amino acids, truncated lines, semicolon blocks, required columns).
3. Hotspot parsing & residue-identity verification (never silently offsets,
   bare insertion codes ``52A``, strict chain vs residue disambiguation,
   insertion-code-aware ``hotspot_identities``).
4. Contrastive differentiable loss plan assembly (signs, ``ClippedLoss`` bound,
   NoCys, MPNN, all-zero weight refusal).
5. Stub-score rejection & ``NoCys`` argmax decoding guards.
6. Complete raw archive capture contract (``_ship_raw``, ``_fallback_tar_work_dir``,
   atomic ``_stash_raw`` collision/unknown handling, ``_normalize_payload``).
7. Strict MIT model stack, Modal self-containment scan, wallet cap sync, and
   catalog hygiene.
"""

from __future__ import annotations

from decimal import Decimal
import pathlib
import tarfile
from unittest.mock import MagicMock

import numpy as np
import pytest

from tools.mosaic import meta as mosaic_meta
from tools.mosaic import modal_app as mosaic_modal_app
from tools.mosaic import run_pipeline as mp

_REPO = pathlib.Path(__file__).resolve().parents[1]

# Synthetic PDB with non-1-based author numbering, an insertion code (52A),
# a gap jumping from 52A to 60, a calcium HETATM ion on chain A, and a second chain B.
_SAMPLE_PDB = """\
ATOM      1  CA  LEU A  50      10.000  10.000  10.000  1.00 20.00           C
ATOM      2  CA  ALA A  51      13.800  10.000  10.000  1.00 20.00           C
ATOM      3  CA  GLY A  52      17.600  10.000  10.000  1.00 20.00           C
ATOM      4  CA  SER A  52A     19.500  10.000  10.000  1.00 20.00           C
ATOM      5  CA  TYR A  60      21.400  10.000  10.000  1.00 20.00           C
ATOM      6  CA  TRP A  61      25.200  10.000  10.000  1.00 20.00           C
HETATM    7 CA    CA A 201      40.000  40.000  40.000  1.00 20.00          CA
TER       8      TRP A  61
ATOM      9  CA  VAL B  50      30.000  10.000  10.000  1.00 20.00           C
END
"""

# Synthetic mmCIF with non-1-based auth_seq_id (105, 106, 110) and a semicolon
# text block containing a decoy "loop_" before _atom_site.
_SAMPLE_CIF = """\
data_test
_struct.title
;
loop_
decoy text inside semicolon block
;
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
# 1. Payload validation & URL trust boundaries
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

    def test_top_level_presigned_url_wins_over_user_job_spec(self):
        payload = {
            "job_id": "hub-job",
            "input_presigned_url": "https://hub.example/signed-target.pdb",
            "counter_target_presigned_url": "https://hub.example/signed-paralog.pdb",
            "job_spec": {
                "input_presigned_url": "/etc/passwd",
                "counter_target_presigned_url": "",
                "seed": 1,
            },
        }
        cfg = mp.validate_job_spec(payload)
        assert cfg["input_presigned_url"] == "https://hub.example/signed-target.pdb"
        assert cfg["mode"] == "contrastive"
        assert cfg["counter_target_presigned_url"] == "https://hub.example/signed-paralog.pdb"

    @pytest.mark.parametrize("bad_url", ["/etc/passwd", "file:///etc/passwd", "ftp://x/a.pdb"])
    def test_rejects_non_http_target_urls(self, bad_url):
        with pytest.raises(ValueError, match="http:// or https://"):
            mp.validate_job_spec(self._base_payload(input_presigned_url=bad_url))

    def test_download_structure_refuses_local_file_path(self, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("TOP_SECRET_DATA" * 20, encoding="utf-8")
        dest = tmp_path / "out.struct"
        with pytest.raises(SystemExit):
            mp._download_structure(str(secret), dest, "target")
        assert not dest.exists()

    @pytest.mark.parametrize("bad_seed", [None, True, False, "42", 42.5, -1, 2**31])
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

    @pytest.mark.parametrize("bad_chain", ["", "   ", 1, True, "TOOLONG"])
    def test_rejects_blank_or_invalid_target_chain(self, bad_chain):
        with pytest.raises(ValueError, match="target_chain"):
            mp.validate_job_spec(self._base_payload(target_chain=bad_chain))

    def test_rejects_non_dict_parameters(self):
        with pytest.raises(ValueError, match="parameters"):
            mp.validate_job_spec(self._base_payload(parameters="bad"))

    def test_none_optimization_params_fall_back_to_defaults(self):
        cfg = mp.validate_job_spec(
            self._base_payload(n_steps=None, stepsize=None, parameters={"n_steps": 40})
        )
        assert cfg["optimization"]["n_steps"] == 40
        assert cfg["optimization"]["stepsize"] == pytest.approx(0.1)

    def test_rejects_all_zero_on_target_weights(self):
        with pytest.raises(ValueError, match="on-target loss term"):
            mp.validate_job_spec(
                self._base_payload(
                    target_contact_weight=0.0,
                    within_binder_contact_weight=0.0,
                    iptm_weight=0.0,
                    pae_weight=0.0,
                    use_mpnn=False,
                )
            )

    def test_rejects_all_zero_off_target_weights_in_contrastive_mode(self):
        with pytest.raises(ValueError, match="counter-target loss weight"):
            mp.validate_job_spec(
                self._base_payload(
                    counter_target_presigned_url="https://example.invalid/paralog.pdb",
                    counter_contact_weight=0.0,
                    counter_iptm_weight=0.0,
                    counter_pae_weight=0.0,
                )
            )

    def test_rejects_counter_knobs_without_counter_target(self):
        with pytest.raises(ValueError, match="counter_target_presigned_url"):
            mp.validate_job_spec(self._base_payload(negative_weight=0.5))
        with pytest.raises(ValueError, match="counter_target_presigned_url"):
            mp.validate_job_spec(self._base_payload(counter_hotspot_residues=[50]))
        with pytest.raises(ValueError, match="counter_target_presigned_url"):
            mp.validate_job_spec(self._base_payload(counter_target_chain="B"))
        with pytest.raises(ValueError, match="counter_target_presigned_url"):
            mp.validate_job_spec(self._base_payload(counter_hotspot_identities={50: "L"}))

    def test_rejects_zero_negative_weight_in_contrastive_mode(self):
        with pytest.raises(ValueError, match="negative_weight"):
            mp.validate_job_spec(
                self._base_payload(
                    counter_target_presigned_url="https://example.invalid/paralog.pdb",
                    negative_weight=0.0,
                )
            )


# ---------------------------------------------------------------------------
# 2. PDB / mmCIF parser trust boundaries
# ---------------------------------------------------------------------------


class TestStructureParsingGuards:
    def test_pdb_skips_calcium_ion_and_keeps_modified_hetatm_aa(self, tmp_path):
        pdb = """\
ATOM      1  CA  LEU A  50      10.000  10.000  10.000  1.00 20.00           C
HETATM    2  N   SEP A  51      12.000  10.000  10.000  1.00 20.00           N
HETATM    3  CA  SEP A  51      13.800  10.000  10.000  1.00 20.00           C
HETATM    4  C   SEP A  51      15.000  10.000  10.000  1.00 20.00           C
ATOM      5  CA  TYR A  52      17.600  10.000  10.000  1.00 20.00           C
HETATM    6 CA    CA A 201      40.000  40.000  40.000  1.00 20.00          CA
TER       7      TYR A  52
HETATM    8  N   MSE A 300      50.000  50.000  50.000  1.00 20.00           N
HETATM    9  CA  MSE A 300      51.000  50.000  50.000  1.00 20.00           C
HETATM   10  C   MSE A 300      52.000  50.000  50.000  1.00 20.00           C
END
"""
        p = tmp_path / "mod.pdb"
        p.write_text(pdb, encoding="utf-8")
        res = mp.extract_chain_residues(p, "A")
        # Calcium ion (201) and free post-TER MSE (300) ignored; SEP (51) kept as X
        # so downstream sequence validation catches it instead of silently shifting TYR 52.
        assert [(r.author_resseq, r.resname_3, r.resname_1) for r in res] == [
            (50, "LEU", "L"),
            (51, "SEP", "X"),
            (52, "TYR", "Y"),
        ]

    def test_pdb_refuses_multimodel_and_truncated_lines(self, tmp_path):
        multimodel = (
            "MODEL        1\n"
            "ATOM      1  CA  LEU A  50      10.000  10.000  10.000  1.00 20.00           C\n"
            "ENDMDL\n"
            "MODEL        2\n"
            "ATOM      1  CA  LEU A  50      10.000  10.000  10.000  1.00 20.00           C\n"
            "ENDMDL\n"
        )
        p = tmp_path / "nmr.pdb"
        p.write_text(multimodel, encoding="utf-8")
        with pytest.raises(ValueError, match="multiple MODEL"):
            mp.extract_chain_residues(p, "A")

        trunc = tmp_path / "trunc.pdb"
        trunc.write_text("ATOM      1  CA  LEU A  50      10.000\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Truncated PDB"):
            mp.extract_chain_residues(trunc, "A")

    def test_cif_refuses_multimodel_missing_cols_and_multiple_subchains(self, tmp_path):
        mm = _SAMPLE_CIF + "ATOM 4 CA PHE A 1 A 105 ? 2\n"
        p = tmp_path / "mm.cif"
        p.write_text(mm, encoding="utf-8")
        with pytest.raises(ValueError, match="2 models"):
            mp.extract_chain_residues(p, "A")

        multi_sub = _SAMPLE_CIF + "ATOM 4 CA GLY B 1 A 115 ? 1\n"
        p2 = tmp_path / "sub.cif"
        p2.write_text(multi_sub, encoding="utf-8")
        with pytest.raises(ValueError, match="multiple polymer label_asym_id"):
            mp.extract_chain_residues(p2, "A")

        bad_cols = "data_x\nloop_\n_atom_site.label_atom_id\nCA\n"
        p3 = tmp_path / "bad.cif"
        p3.write_text(bad_cols, encoding="utf-8")
        with pytest.raises(ValueError, match="missing required columns"):
            mp.extract_chain_residues(p3, "A")

    def test_cif_handles_gemmi_dot_label_seq_id_quoted_blanks_and_rejects_bad_rows(self, tmp_path):
        # Gemmi-written mmCIF without _entity tables has label_seq_id='.' and
        # quoted blank ' ' for pdbx_PDB_ins_code / label_alt_id.
        gemmi_cif = """\
data_gemmi
loop_
_atom_site.group_PDB
_atom_site.label_atom_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_seq_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.label_alt_id
ATOM CA LEU A . A 50 ' ' ' '
ATOM CA TYR A . A 51 ' ' ' '
HETATM CA CA A . A 201 ' ' ' '
"""
        p = tmp_path / "gemmi.cif"
        p.write_text(gemmi_cif, encoding="utf-8")
        res = mp.extract_chain_residues(p, "A")
        assert [(r.author_resseq, r.icode, r.resname_3) for r in res] == [
            (50, "", "LEU"),
            (51, "", "TYR"),
        ]

        # Duplicate auth_seq_id with distinct label_seq_id must fail loudly.
        dup_cif = _SAMPLE_CIF + "ATOM 4 CA VAL A 4 A 105 ? 1\n"
        p_dup = tmp_path / "dup.cif"
        p_dup.write_text(dup_cif, encoding="utf-8")
        with pytest.raises(ValueError, match="distinct label_seq_id"):
            mp.extract_chain_residues(p_dup, "A")

        # Unclosed quoted string must fail loudly.
        unclosed = _SAMPLE_CIF + 'ATOM 4 CA VAL A 4 A 115 ? "1\n'
        p_un = tmp_path / "unclosed.cif"
        p_un.write_text(unclosed, encoding="utf-8")
        with pytest.raises(ValueError, match="Unclosed quoted string"):
            mp.extract_chain_residues(p_un, "A")

        # Standard RCSB mmCIF: free amino-acid buffer ligand (HETATM ARG with
        # label_seq_id='.' and N/CA/C) on the same auth_asym_id must be ignored.
        rcsb_free_aa = (
            _SAMPLE_CIF
            + "HETATM 4 N ARG B . A 501 ? 1\n"
            + "HETATM 5 CA ARG B . A 501 ? 1\n"
            + "HETATM 6 C ARG B . A 501 ? 1\n"
        )
        p_free = tmp_path / "rcsb_free_aa.cif"
        p_free.write_text(rcsb_free_aa, encoding="utf-8")
        res_free = mp.extract_chain_residues(p_free, "A")
        assert [r.author_resseq for r in res_free] == [105, 106, 110]

        # Entity-less mmCIF omitting group_PDB: calcium ion CA (no N/C backbone)
        # must still be excluded, while peptide residue with N/CA/C is kept.
        no_group = """\
data_nogroup
loop_
_atom_site.label_atom_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_seq_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
N LEU A . A 50
CA LEU A . A 50
C LEU A . A 50
CA CA B . A 201
"""
        p_ng = tmp_path / "no_group.cif"
        p_ng.write_text(no_group, encoding="utf-8")
        res_ng = mp.extract_chain_residues(p_ng, "A")
        assert [(r.author_resseq, r.resname_3) for r in res_ng] == [(50, "LEU")]

        # Entity-less mmCIF with two distinct label_asym_id polymer subchains
        # sharing auth_asym_id='A' must fail loudly.
        dot_multi = """\
data_dotmulti
loop_
_atom_site.group_PDB
_atom_site.label_atom_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_seq_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
ATOM CA LEU A . A 50
ATOM CA VAL B . A 51
"""
        p_dm = tmp_path / "dot_multi.cif"
        p_dm.write_text(dot_multi, encoding="utf-8")
        with pytest.raises(ValueError, match="multiple polymer label_asym_id"):
            mp.extract_chain_residues(p_dm, "A")


# ---------------------------------------------------------------------------
# 3. Hotspot parsing & residue-identity verification (no silent offset)
# ---------------------------------------------------------------------------


class TestHotspotVerification:
    def test_pdb_author_numbering_and_bare_insertion_code_never_offset(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        assert [(r.author_resseq, r.icode) for r in residues] == [
            (50, ""), (51, ""), (52, ""), (52, "A"), (60, ""), (61, "")
        ]

        specs = mp.parse_hotspot_specs([50, "52A", "A60", "A:W61"])
        resolved = mp.resolve_and_verify_hotspots(specs, "A", residues)
        assert [
            (h.author_resseq, h.icode, h.resname_1, h.target_seq_idx_0based)
            for h in resolved
        ] == [
            (50, "", "L", 0),
            (52, "A", "S", 3),
            (60, "", "Y", 4),
            (61, "", "W", 5),
        ]

    def test_bare_negative_insertion_code_and_rejects_range_typo(self):
        specs = mp.parse_hotspot_specs(["-5A", "1:54", {"resseq": 50, "icode": None}])
        assert specs[0].chain is None and specs[0].author_resseq == -5 and specs[0].icode == "A"
        assert specs[1].chain == "1" and specs[1].author_resseq == 54
        assert specs[2].author_resseq == 50 and specs[2].icode == ""

        with pytest.raises(ValueError, match="Unparseable hotspot token"):
            mp.parse_hotspot_specs(["5-10"])

    def test_hotspot_identities_distinguishes_insertion_codes(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        specs = mp.parse_hotspot_specs(["52", "52A"])
        # 52 is GLY, 52A is SER — {52: "G"} must NOT apply to 52A!
        resolved = mp.resolve_and_verify_hotspots(
            specs, "A", residues, expected_identities={52: "G", "52A": "S"}
        )
        assert [(h.author_resseq, h.icode, h.resname_1) for h in resolved] == [
            (52, "", "G"),
            (52, "A", "S"),
        ]
        with pytest.raises(ValueError, match="identity mismatch"):
            mp.resolve_and_verify_hotspots(
                specs, "A", residues, expected_identities={"52A": "Y"}
            )
        # Unmatched identity key (typo 61 not in specs) must fail loudly.
        with pytest.raises(ValueError, match="not present in hotspot_residues"):
            mp.resolve_and_verify_hotspots(
                specs, "A", residues, expected_identities={52: "G", 61: "W"}
            )
        # Duplicate normalized identity keys ("52a" and "52A") must fail loudly.
        with pytest.raises(ValueError, match="Duplicate hotspot_identities"):
            mp.resolve_and_verify_hotspots(
                specs, "A", residues, expected_identities={"52a": "W", "52A": "S"}
            )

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

    def test_rejects_residue_identity_mismatch_inline_and_dict(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        with pytest.raises(ValueError, match="identity mismatch"):
            mp.resolve_and_verify_hotspots(mp.parse_hotspot_specs(["A:ALA50"]), "A", residues)
        with pytest.raises(ValueError, match="identity mismatch"):
            mp.resolve_and_verify_hotspots(
                mp.parse_hotspot_specs([50, 60]),
                "A",
                residues,
                expected_identities={50: "L", 60: "G"},
            )

    def test_rejects_chain_mismatch_and_duplicates(self, tmp_path):
        pdb_path = tmp_path / "target.pdb"
        pdb_path.write_text(_SAMPLE_PDB, encoding="utf-8")
        residues = mp.extract_chain_residues(pdb_path, "A")
        with pytest.raises(ValueError, match="does not match target_chain"):
            mp.resolve_and_verify_hotspots(mp.parse_hotspot_specs(["B50"]), "A", residues)
        with pytest.raises(ValueError, match="Duplicate hotspot"):
            mp.resolve_and_verify_hotspots(mp.parse_hotspot_specs(["A50", "A:L50"]), "A", residues)


# ---------------------------------------------------------------------------
# 4. Contrastive loss config assembly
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
        assert term_names == [
            "BinderTargetContact",
            "WithinBinderContact",
            "IPTMLoss",
            "BinderTargetPAE",
            "InverseFoldingSequenceRecovery",
        ]

    def test_mode_b_contrastive_loss_plan_clips_and_negates_off_target(self):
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
        assert plan["off_target"]["epitope_idx"] == [2, 5]
        off_terms = plan["off_target"]["terms"]
        assert [t["term"] for t in off_terms] == [
            "BinderTargetContact",
            "IPTMLoss",
            "BinderTargetPAE",
        ]
        # Off-target BinderTargetContact must be upper-clipped so subtracting it
        # cannot diverge to -infinity.
        assert off_terms[0]["clip_min"] == 0.0
        assert off_terms[0]["clip_max"] == pytest.approx(mp.DEFAULT_COUNTER_CONTACT_CLIP_MAX)


# ---------------------------------------------------------------------------
# 5. Stub-score rejection & NoCys decoding guards
# ---------------------------------------------------------------------------


class TestStubAndDecodingGuards:
    def test_decode_binder_sequence_enforces_no_cys_and_finiteness(self):
        # All-zero row: Cys column (idx 4) is 0.0, must still NOT be chosen under no_cys=True.
        pssm = np.full((5, 20), -1.0, dtype=np.float32)
        pssm[:, 4] = 0.0  # Cys has highest raw score if unmasked
        _idx, seq = mp.decode_binder_sequence(pssm, no_cys=True)
        assert "C" not in seq and len(seq) == 5

        pssm_nan = np.zeros((5, 20), dtype=np.float32)
        pssm_nan[2, 0] = np.nan
        with pytest.raises(ValueError, match="non-finite"):
            mp.decode_binder_sequence(pssm_nan, no_cys=True)

    def test_stub_score_rejection_catches_uniform_nan_and_identical_batch(self):
        good_plddt = np.linspace(0.6, 0.9, 30, dtype=np.float32)
        good_pae = np.full((30, 30), 4.0, dtype=np.float32)
        mp.validate_prediction_metrics(
            iptm=0.81, plddt=good_plddt, pae=good_pae, binder_length=10, cif_bytes=500, pdb_bytes=500
        )

        # Uniform pLDDT -> reject
        with pytest.raises(ValueError, match="uniform plddt"):
            mp.validate_prediction_metrics(
                iptm=0.8,
                plddt=np.full(30, 0.9, dtype=np.float32),
                pae=good_pae,
                binder_length=10,
                cif_bytes=500,
                pdb_bytes=500,
            )

        # NaN ipTM -> reject
        with pytest.raises(ValueError, match="iptm"):
            mp.validate_prediction_metrics(
                iptm=float("nan"),
                plddt=good_plddt,
                pae=good_pae,
                binder_length=10,
                cif_bytes=500,
                pdb_bytes=500,
            )

        # 3 identical designs -> reject
        dup_batch = [
            {"binder_sequence": "ACDEF", "on_target": {"iptm": 0.7, "mean_binder_plddt": 0.8}}
            for _ in range(3)
        ]
        with pytest.raises(ValueError, match="exact same sequence"):
            mp.validate_batch_non_degenerate(dup_batch)


# ---------------------------------------------------------------------------
# 6. Raw archive contract & Modal wrapper safety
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
        assert mp._ship_raw(work_dir, dest=str(archive_path)) is None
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
        assert mp._ship_raw(work_dir, dest=str(inside_dest)) is None
        assert not inside_dest.exists()

    def test_fallback_tar_recovers_work_dir_after_sigkill(self, tmp_path, monkeypatch):
        work_dir = tmp_path / "mosaic_killed"
        work_dir.mkdir()
        (work_dir / "config_used.json").write_text('{"mode":"contrastive"}', encoding="utf-8")
        archive = tmp_path / "raw_archive.tgz"
        monkeypatch.setattr(mosaic_modal_app, "_RAW_ARCHIVE", str(archive))
        mosaic_modal_app._fallback_tar_work_dir(str(work_dir))
        assert archive.is_file()
        with tarfile.open(archive, "r:gz") as tf:
            assert "mosaic_killed/config_used.json" in tf.getnames()

    def test_stash_raw_sanitizes_and_prevents_overwrite(self, tmp_path, monkeypatch):
        src1 = tmp_path / "raw_archive.tgz"
        src1.write_bytes(b"first-run")
        raw_mount = tmp_path / "raw_mount"
        fake_vol = MagicMock()

        monkeypatch.setattr(mosaic_modal_app, "_RAW_ARCHIVE", str(src1))
        monkeypatch.setattr(mosaic_modal_app, "_RAW_MOUNT", str(raw_mount))
        monkeypatch.setattr(mosaic_modal_app, "raw", fake_vol)

        info1 = mosaic_modal_app._stash_raw("../../evil/job 123")
        assert info1["raw_tgz_volume"] == "ranomics-mosaic-raw"
        assert info1["raw_tgz_volume_path"].endswith("evil_job_123.tgz")
        assert pathlib.Path(info1["raw_tgz_volume_path"]).read_bytes() == b"first-run"

        # Second write for the SAME job_id must NOT clobber the first archive.
        src1.write_bytes(b"second-run")
        info2 = mosaic_modal_app._stash_raw("../../evil/job 123")
        assert info2["raw_tgz_volume_path"] != info1["raw_tgz_volume_path"]
        assert pathlib.Path(info1["raw_tgz_volume_path"]).read_bytes() == b"first-run"
        assert pathlib.Path(info2["raw_tgz_volume_path"]).read_bytes() == b"second-run"
        assert fake_vol.commit.call_count == 2

    def test_normalize_payload_and_env_handle_none_flat_and_long_job_ids(self, tmp_path, monkeypatch):
        assert mosaic_modal_app._normalize_payload('{"job_id": "abc"}') == {"job_id": "abc"}
        assert mosaic_modal_app._normalize_payload({"job_id": "abc"}) == {"job_id": "abc"}
        with pytest.raises(TypeError):
            mosaic_modal_app._normalize_payload([1, 2, 3])

        # Explicit None fields must never turn into literal "None".
        env = mosaic_modal_app._build_run_env(
            {
                "job_id": None,
                "webhook_url": None,
                "job_token": None,
                "tier": None,
                "input_presigned_url": "https://example.invalid/t.pdb",
                "seed": 7,
            }
        )
        assert env["JOB_ID"] == ""
        assert env["WEBHOOK_URL"] == ""
        assert env["JOB_TOKEN"] == ""
        assert env["JOB_TIER"] == "standalone"
        # Flat staging payloads must preserve design fields inside job_spec.
        import json as _json
        jp = _json.loads(env["JOB_PAYLOAD"])
        assert jp["job_spec"]["seed"] == 7

        # Long job IDs are capped; rapid unknown stashes never collide.
        assert len(mosaic_modal_app._sanitize_job_id("a" * 300)) <= 120
        src = tmp_path / "raw_archive.tgz"
        raw_mount = tmp_path / "raw_mount"
        fake_vol = MagicMock()
        monkeypatch.setattr(mosaic_modal_app, "_RAW_ARCHIVE", str(src))
        monkeypatch.setattr(mosaic_modal_app, "_RAW_MOUNT", str(raw_mount))
        monkeypatch.setattr(mosaic_modal_app, "raw", fake_vol)
        src.write_bytes(b"u1")
        i1 = mosaic_modal_app._stash_raw("")
        src.write_bytes(b"u2")
        i2 = mosaic_modal_app._stash_raw("")
        assert i1["raw_tgz_volume_path"] != i2["raw_tgz_volume_path"]
        assert pathlib.Path(i1["raw_tgz_volume_path"]).read_bytes() == b"u1"
        assert pathlib.Path(i2["raw_tgz_volume_path"]).read_bytes() == b"u2"


# ---------------------------------------------------------------------------
# 7. Strict MIT model stack, Modal self-containment & wallet cap sync
# ---------------------------------------------------------------------------


class TestLicenseAndVolumeHygiene:
    def test_dockerfile_has_zero_non_commercial_or_pyrosetta_deps(self):
        dockerfile = (_REPO / "tools/mosaic/Dockerfile.modal").read_text(encoding="utf-8")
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
        assert hasattr(mosaic_modal_app, "cli")

    def test_modal_app_passes_deploy_self_containment_scan(self):
        from tests.test_deploy_paths_exclusions import _scan

        src = (_REPO / "tools/mosaic/modal_app.py").read_text(encoding="utf-8")
        scan = _scan(src)
        assert not scan["violations"], f"modal_app.py violations: {scan['violations']}"
        bad_imports = [
            imp for imp in scan["imports"] if imp[1] in ("tools", "shared") or imp[2] > 0
        ]
        assert not bad_imports, f"modal_app.py imports repo packages: {bad_imports}"

    def test_meta_catalog_and_wallet_cap_sync(self):
        from shared.tools_catalog import _TOOL_CATEGORIES
        from shared.wallet import PER_JOB_HARD_CAP_USD
        from shared.wallet_estimates import TOOL_SPECS

        assert _TOOL_CATEGORIES["mosaic"] == "Make new binders for my target"
        assert PER_JOB_HARD_CAP_USD["mosaic"] == TOOL_SPECS["mosaic"].absolute_cap_usd == Decimal("40.00")
        assert "escalante-bio/mosaic" in mosaic_meta.github_url
        assert "zenodo" in mosaic_meta.paper_url.lower()
        assert mosaic_meta.about["what_it_is"]


# ---------------------------------------------------------------------------
# 8. Canonical candidate schema, ranking, heartbeat & uploads
# ---------------------------------------------------------------------------


class TestCanonicalCandidatesAndUploads:
    def _conf(self, iptm: float, plddt: float = 0.88, bt_pae: float = 4.0, tb_pae: float = 4.4):
        return {
            "iptm": iptm,
            "mean_binder_plddt": plddt,
            "mean_complex_plddt": plddt - 0.02,
            "mean_bt_pae": bt_pae,
            "mean_tb_pae": tb_pae,
            "plddt_per_residue": [0.85, 0.90, 0.88],
        }

    def test_build_candidate_record_scales_plddt_and_drops_per_residue_bloat(self):
        cand = mp.build_candidate_record(
            design_id="mosaic_design_000",
            seed=42,
            binder_length=65,
            binder_sequence="A" * 65,
            on_conf=self._conf(0.842, 0.913, 4.0, 4.4),
            counter_conf=self._conf(0.145, 0.61, 24.0, 25.6),
            pdb_key="designs/mosaic_design_000_on_target.cif",
            counter_pdb_key="designs/mosaic_design_000_counter_target.cif",
            pdb_download_key="designs/mosaic_design_000_on_target.pdb",
            counter_pdb_download_key="designs/mosaic_design_000_counter_target.pdb",
        )
        assert cand["sequence"] == "A" * 65
        assert cand["pdb_key"] == "designs/mosaic_design_000_on_target.cif"
        assert cand["counter_pdb_key"] == "designs/mosaic_design_000_counter_target.cif"
        assert "plddt_per_residue" not in cand
        assert "on_target" not in cand
        assert cand["scores"]["ipTM"] == pytest.approx(0.842)
        assert cand["scores"]["pLDDT"] == pytest.approx(91.3)
        assert cand["scores"]["i_pae"] == pytest.approx(4.2)
        assert cand["scores"]["counter_ipTM"] == pytest.approx(0.145)
        assert cand["scores"]["selectivity_iptm_delta"] == pytest.approx(0.697)

        hb = mp.build_heartbeat_candidate(cand, interim_rank=1)
        assert hb["rank"] == 1
        assert hb["pdb_key"] == "designs/mosaic_design_000_on_target.cif"
        assert hb["counter_pdb_key"] == "designs/mosaic_design_000_counter_target.cif"
        assert hb["iptm"] == pytest.approx(0.842)
        assert hb["plddt"] == pytest.approx(91.3)
        assert hb["i_pae"] == pytest.approx(4.2)
        assert hb["counter_iptm"] == pytest.approx(0.145)
        assert hb["selectivity_iptm_delta"] == pytest.approx(0.697)

    def test_rank_candidates_single_target_and_contrastive_tiered(self):
        c1 = mp.build_candidate_record(
            design_id="d_weak_high_delta",
            seed=1,
            binder_length=65,
            binder_sequence="G" * 65,
            on_conf=self._conf(0.40, 0.80, 9.0, 9.0),
            counter_conf=self._conf(0.02, 0.50, 28.0, 28.0),  # delta = +0.38, but on < 0.50
        )
        c2 = mp.build_candidate_record(
            design_id="d_strong_mod_delta",
            seed=2,
            binder_length=65,
            binder_sequence="L" * 65,
            on_conf=self._conf(0.85, 0.90, 4.0, 4.0),
            counter_conf=self._conf(0.55, 0.80, 12.0, 12.0),  # delta = +0.30, on >= 0.50
        )
        c3 = mp.build_candidate_record(
            design_id="d_strong_best_delta",
            seed=3,
            binder_length=65,
            binder_sequence="V" * 65,
            on_conf=self._conf(0.80, 0.89, 5.0, 5.0),
            counter_conf=self._conf(0.15, 0.65, 22.0, 22.0),  # delta = +0.65, on >= 0.50
        )

        ranked_b = mp.rank_candidates([c1, c2, c3], mode="contrastive")
        assert [c["name"] for c in ranked_b] == [
            "d_strong_best_delta",
            "d_strong_mod_delta",
            "d_weak_high_delta",
        ]
        assert [c["rank"] for c in ranked_b] == [1, 2, 3]

        ranked_a = mp.rank_candidates([c1, c2, c3], mode="single_target")
        assert [c["name"] for c in ranked_a] == [
            "d_strong_mod_delta",
            "d_strong_best_delta",
            "d_weak_high_delta",
        ]

    def test_validate_batch_non_degenerate_supports_canonical_candidates(self):
        dup = [
            mp.build_candidate_record(
                design_id=f"d{i}",
                seed=i,
                binder_length=20,
                binder_sequence="A" * 20,
                on_conf=self._conf(0.75, 0.85),
            )
            for i in range(3)
        ]
        with pytest.raises(ValueError, match="exact same sequence"):
            mp.validate_batch_non_degenerate(dup)

    def test_upload_design_artifacts_uploads_dual_cif_and_pdb_and_tracks_failures(
        self, tmp_path, monkeypatch
    ):
        design_dir = tmp_path / "mosaic_design_000"
        design_dir.mkdir()
        (design_dir / "on_target.cif").write_text("data_on\n", encoding="utf-8")
        (design_dir / "on_target.pdb").write_text("ATOM on\n", encoding="utf-8")
        (design_dir / "counter_target.cif").write_text("data_cnt\n", encoding="utf-8")
        (design_dir / "counter_target.pdb").write_text("ATOM cnt\n", encoding="utf-8")

        uploaded: list[tuple[str, str]] = []

        def fake_request_urls(_endpoint, _token, filenames):
            # Omit counter_target.pdb to verify failed_uploads tracking
            return {f: f"https://upload.invalid/{f}" for f in filenames if not f.endswith("counter_target.pdb")}

        def fake_upload_file(url, data, content_type):
            uploaded.append((url, content_type))

        monkeypatch.setattr(mp, "request_upload_urls", fake_request_urls)
        monkeypatch.setattr(mp, "upload_file", fake_upload_file)

        keys, failed = mp._upload_design_artifacts(
            "mosaic_design_000",
            design_dir,
            mode="contrastive",
            upload_endpoint="https://hub.invalid/upload",
            job_token="tok",
        )
        assert keys["pdb_key"] == "designs/mosaic_design_000_on_target.cif"
        assert keys["pdb_download_key"] == "designs/mosaic_design_000_on_target.pdb"
        assert keys["counter_pdb_key"] == "designs/mosaic_design_000_counter_target.cif"
        assert "counter_pdb_download_key" not in keys
        assert failed == ["mosaic_design_000_counter_target.pdb"]
        assert len(uploaded) == 3

    def test_heartbeat_strips_query_and_redacts_errors(self, monkeypatch, caplog):
        posted: list[str] = []

        def fake_post(url, **_kw):
            posted.append(url)
            return type("R", (), {"status_code": 200})()

        monkeypatch.setattr(mp.requests, "post", fake_post)
        mp.send_heartbeat(
            "https://hub.example/webhooks/modal/job-1/tok;p=1?secret=LEAK123#frag",
            "job-1",
            "running",
        )
        assert posted == ["https://hub.example/webhooks/heartbeat"]

        def fail_post(url, **_kw):
            raise RuntimeError(
                "POST failed https://hub.example/webhooks/modal/job-1/SECRET_TOK?sig=SECRET_SIG Bearer TOP_SECRET"
            )

        monkeypatch.setattr(mp.requests, "post", fail_post)
        with caplog.at_level("WARNING"):
            mp.send_heartbeat("https://hub.example/webhooks/modal/job-1/tok", "job-1", "running")
        joined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "SECRET_TOK" not in joined
        assert "SECRET_SIG" not in joined
        assert "TOP_SECRET" not in joined

    def test_upload_artifacts_and_fail_redact_presigned_tokens(self, tmp_path, monkeypatch, caplog):
        design_dir = tmp_path / "mosaic_design_000"
        design_dir.mkdir()
        (design_dir / "on_target.cif").write_text("data_on\n", encoding="utf-8")

        secret_url = "https://storage.example/upload/file.cif?token=SUPER_SECRET_UPLOAD_TOK"

        monkeypatch.setattr(
            mp,
            "request_upload_urls",
            lambda _ep, _tok, fnames: {f: secret_url for f in fnames},
        )

        def boom_upload(_url, _data, _ct):
            raise RuntimeError(f"PUT failed for {secret_url} with Bearer BEARER_SECRET_XYZ")

        monkeypatch.setattr(mp, "upload_file", boom_upload)
        with caplog.at_level("WARNING"):
            keys, failed = mp._upload_design_artifacts(
                "mosaic_design_000",
                design_dir,
                mode="single_target",
                upload_endpoint="https://hub.invalid/upload",
                job_token="tok",
            )
        assert keys == {}
        assert failed == ["mosaic_design_000_on_target.cif"]
        joined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "SUPER_SECRET_UPLOAD_TOK" not in joined
        assert "BEARER_SECRET_XYZ" not in joined

        smoke_file = tmp_path / "smoke.json"
        monkeypatch.setattr(mp, "SMOKE_RESULTS_PATH", str(smoke_file))
        monkeypatch.setenv("JOB_TOKEN", "ENV_JOB_SECRET_987654")
        with pytest.raises(SystemExit):
            mp._fail(
                "pipeline",
                "boom",
                (
                    f"line1 {secret_url}\n"
                    "line2 https://tools.ranomics.com/webhooks/modal/job-123/PATH_WEBHOOK_SECRET\n"
                    "line3 https://tools.ranomics.com/api/upload-urls/job-123/PATH_UPLOAD_SECRET\n"
                    "line4 https://user:PASS_SECRET@proxy.example/path\n"
                    "line5 ftp://storage.example/obj?token=FTP_QUERY_SECRET\n"
                    "line6 Bearer BEARER_SECRET_XYZ env=ENV_JOB_SECRET_987654"
                ),
            )
        smoke_text = smoke_file.read_text(encoding="utf-8")
        for secret in (
            "SUPER_SECRET_UPLOAD_TOK",
            "PATH_WEBHOOK_SECRET",
            "PATH_UPLOAD_SECRET",
            "PASS_SECRET",
            "FTP_QUERY_SECRET",
            "BEARER_SECRET_XYZ",
            "ENV_JOB_SECRET_987654",
        ):
            assert secret not in smoke_text

        # Direct _redact_text edge cases: None, non-string, and detail length cap.
        assert mp._redact_text(None) == ""
        assert mp._redact_text(42) == "42"
        assert "/webhooks/modal/job-1/***" in mp._redact_text(
            "https://hub.example/webhooks/modal/job-1/SECRET_A"
        )
        assert "/api/upload-urls/job-1/***" in mp._redact_text(
            "https://hub.example/api/upload-urls/job-1/SECRET_B"
        )
        with pytest.raises(ValueError) as excinfo:
            mp._validate_http_url("ftp://storage.example/obj?token=RAW_FTP_TOK", "input_presigned_url")
        assert "RAW_FTP_TOK" not in str(excinfo.value)

        import json as _json

        long_smoke = tmp_path / "smoke_long.json"
        monkeypatch.setattr(mp, "SMOKE_RESULTS_PATH", str(long_smoke))
        with pytest.raises(SystemExit):
            mp._fail("pipeline", "boom", "X" * 5000)
        long_data = _json.loads(long_smoke.read_text(encoding="utf-8"))
        assert len(long_data["error"]["detail"]) <= mp._MAX_FAIL_DETAIL_LEN
