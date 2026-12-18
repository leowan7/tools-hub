"""Geometry checks for the two epitope functions germinal cannot run without.

tools/germinal/germinal_pyrosetta_shim.py replaces germinal's PyRosetta scoring
layer. Most of it delegates to FreeBindCraft, but
``find_nearby_residues_from_pdb`` and ``get_residue_contacts`` are reimplemented
from scratch because FreeBindCraft has no equivalent. They produce
``binder_near_hotspot`` and ``cdr3_hotspot_contacts`` -- the only metrics that
verify a design reached the epitope the customer paid to target -- so a silent
error here does not fail a run, it ships designs against the wrong site.

These build structures with KNOWN geometry and assert the answer, rather than
asserting that the functions return something. Distances are chosen so a
one-residue or one-coordinate-system error changes the result.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "germinal"))

import germinal_pyrosetta_shim as shim  # noqa: E402


def _pdb(atoms: list[tuple[str, int, str, str, float, float, float]]) -> str:
    """ATOM records from (chain, resseq, resname, atomname, x, y, z)."""
    lines = []
    for serial, (chain, resseq, resname, name, x, y, z) in enumerate(atoms, start=1):
        lines.append(
            f"ATOM  {serial:>5} {name:<4}{resname:>4} {chain}{resseq:>4}    "
            f"{x:>8.3f}{y:>8.3f}{z:>8.3f}  1.00  0.00          "
            f"{name.strip()[0]:>2}"
        )
    lines.append("END")
    return "\n".join(lines) + "\n"


def _write(tmp_path: Path, name: str, atoms) -> str:
    path = tmp_path / name
    path.write_text(_pdb(atoms), encoding="utf-8")
    return str(path)


# A 5-residue chain A laid out along x at 4 A spacing, so residue positions and
# their separations are exact and obvious: 1 at x=0, 2 at x=4, ... 5 at x=16.
_LADDER = [("A", n, "ALA", " CA ", (n - 1) * 4.0, 0.0, 0.0) for n in range(1, 6)]


class TestFindNearbyResidues:
    def test_finds_only_what_is_within_the_cutoff(self, tmp_path):
        pdb = _write(tmp_path, "ladder.pdb", _LADDER)
        # From residue 3 (x=8): residue 2 is 4 A away, residue 4 is 4 A away,
        # residues 1 and 5 are 8 A away. A 5 A cutoff must select exactly 2,3,4.
        assert shim.find_nearby_residues_from_pdb(
            pdb, [3], distance_threshold=5.0, chain="A"
        ) == [2, 3, 4]

    def test_cutoff_is_a_real_distance_not_a_neighbour_count(self, tmp_path):
        pdb = _write(tmp_path, "ladder.pdb", _LADDER)
        # 9 A reaches two residues either side, i.e. the whole ladder.
        assert shim.find_nearby_residues_from_pdb(
            pdb, [3], distance_threshold=9.0, chain="A"
        ) == [1, 2, 3, 4, 5]
        # 3 A reaches nothing but the seed; 4 A spacing is deliberately just
        # outside, so an off-by-one in the comparison shows up here.
        assert shim.find_nearby_residues_from_pdb(
            pdb, [3], distance_threshold=3.0, chain="A"
        ) == [3]

    def test_several_hotspots_union_rather_than_intersect(self, tmp_path):
        pdb = _write(tmp_path, "ladder.pdb", _LADDER)
        assert shim.find_nearby_residues_from_pdb(
            pdb, [1, 5], distance_threshold=5.0, chain="A"
        ) == [1, 2, 4, 5]

    def test_a_bare_int_is_accepted_like_a_list(self, tmp_path):
        pdb = _write(tmp_path, "ladder.pdb", _LADDER)
        assert shim.find_nearby_residues_from_pdb(
            pdb, 3, distance_threshold=3.0, chain="A"
        ) == [3]

    def test_out_of_range_hotspot_is_refused_not_dropped(self, tmp_path):
        """Dropping it would design against an epitope nobody asked for."""
        pdb = _write(tmp_path, "ladder.pdb", _LADDER)
        with pytest.raises(ValueError, match="Invalid residue number 9"):
            shim.find_nearby_residues_from_pdb(pdb, [9], chain="A")
        with pytest.raises(ValueError, match="Invalid residue number 0"):
            shim.find_nearby_residues_from_pdb(pdb, [0], chain="A")

    def test_missing_chain_is_refused_and_says_what_is_there(self, tmp_path):
        pdb = _write(tmp_path, "ladder.pdb", _LADDER)
        with pytest.raises(ValueError, match=r"Chain Z not found.*\['A'\]"):
            shim.find_nearby_residues_from_pdb(pdb, [1], chain="Z")

    def test_positions_are_counted_in_chain_not_read_off_the_file(self, tmp_path):
        """The coordinate system is the whole point.

        germinal's hotspots index position-in-chain. A file numbered from 101
        must therefore answer about position 3, not residue 103 -- the hub's
        normalizer renumbers uploads from 1 so the two agree, and if this
        function read author numbering instead, every hotspot would silently
        land on a different residue.
        """
        offset = [("A", 100 + n, "ALA", " CA ", (n - 1) * 4.0, 0.0, 0.0)
                  for n in range(1, 6)]
        pdb = _write(tmp_path, "offset.pdb", offset)
        assert shim.find_nearby_residues_from_pdb(
            pdb, [3], distance_threshold=5.0, chain="A"
        ) == [2, 3, 4]

    def test_waters_and_ligands_do_not_shift_the_numbering(self, tmp_path):
        """A HETATM between residues must not consume a position."""
        path = tmp_path / "het.pdb"
        body = _pdb(_LADDER).replace("END\n", "")
        body += (
            "HETATM   99  O   HOH A 900       2.000   0.000   0.000"
            "  1.00  0.00           O\nEND\n"
        )
        path.write_text(body, encoding="utf-8")
        assert shim.find_nearby_residues_from_pdb(
            str(path), [3], distance_threshold=5.0, chain="A"
        ) == [2, 3, 4]


class TestResidueContacts:
    def _two_chains(self, gap: float):
        # Chain A: 3 residues along x. Chain B: 3 residues directly above them,
        # `gap` angstroms away in z. Every A(i) pairs with B(i) at exactly `gap`.
        atoms = [("A", n, "ALA", " CA ", (n - 1) * 8.0, 0.0, 0.0) for n in range(1, 4)]
        atoms += [("B", n, "ALA", " CA ", (n - 1) * 8.0, 0.0, gap) for n in range(1, 4)]
        return atoms

    def test_pairs_are_keyed_by_position_in_each_chain(self, tmp_path):
        pdb = _write(tmp_path, "pair.pdb", self._two_chains(3.0))
        contacts = shim.get_residue_contacts(pdb, "A", "B", cutoff_distance=4.0)
        # 8 A apart along x, 3 A apart in z: only the facing pairs are in range.
        assert sorted(contacts) == [(1, 1), (2, 2), (3, 3)]

    def test_cutoff_excludes_a_wider_gap(self, tmp_path):
        pdb = _write(tmp_path, "far.pdb", self._two_chains(6.0))
        assert shim.get_residue_contacts(pdb, "A", "B", cutoff_distance=4.0) == {}

    def test_distance_recorded_is_the_closest_atom_pair(self, tmp_path):
        pdb = _write(tmp_path, "pair.pdb", self._two_chains(3.0))
        contacts = shim.get_residue_contacts(pdb, "A", "B", cutoff_distance=4.0)
        assert contacts[(1, 1)]["distance"] == pytest.approx(3.0, abs=1e-4)

    def test_chain_order_transposes_the_key(self, tmp_path):
        """germinal calls this as (target_chain, binder_chain); a transposed key
        space would make every cdr3_hotspot_contacts intersection empty."""
        atoms = [("A", 1, "ALA", " CA ", 0.0, 0.0, 0.0),
                 ("A", 2, "ALA", " CA ", 8.0, 0.0, 0.0),
                 ("B", 1, "ALA", " CA ", 8.0, 0.0, 3.0)]
        pdb = _write(tmp_path, "t.pdb", atoms)
        assert sorted(shim.get_residue_contacts(pdb, "A", "B", 4.0)) == [(2, 1)]
        assert sorted(shim.get_residue_contacts(pdb, "B", "A", 4.0)) == [(1, 2)]

    def test_missing_chain_is_refused(self, tmp_path):
        pdb = _write(tmp_path, "pair.pdb", self._two_chains(3.0))
        with pytest.raises(ValueError, match="Chain Q not found"):
            shim.get_residue_contacts(pdb, "A", "Q", 4.0)

    def test_polar_atom_pairs_are_typed_as_hydrogen_bonds(self, tmp_path):
        atoms = [("A", 1, "SER", " OG ", 0.0, 0.0, 0.0),
                 ("B", 1, "SER", " OG ", 0.0, 0.0, 2.8)]
        pdb = _write(tmp_path, "hb.pdb", atoms)
        contacts = shim.get_residue_contacts(pdb, "A", "B", 4.0)
        assert "Hydrogen bond" in contacts[(1, 1)]["types"]

    def test_carbon_pairs_are_not_typed_as_hydrogen_bonds(self, tmp_path):
        atoms = [("A", 1, "LEU", " CB ", 0.0, 0.0, 0.0),
                 ("B", 1, "LEU", " CB ", 0.0, 0.0, 3.0)]
        pdb = _write(tmp_path, "hc.pdb", atoms)
        types = shim.get_residue_contacts(pdb, "A", "B", 4.0)[(1, 1)]["types"]
        assert "Hydrogen bond" not in types
        assert "Hydrophobic" in types


class TestRmsd:
    def test_identical_chains_have_zero_rmsd(self, tmp_path):
        pdb = _write(tmp_path, "a.pdb", _LADDER)
        assert shim.unaligned_rmsd(pdb, pdb, "A", "A") == pytest.approx(0.0)

    def test_a_rigid_shift_is_reported_as_that_shift(self, tmp_path):
        """Unaligned is the point: align_pdbs has already superposed on the
        target, so this residual is how far the binder moved."""
        a = _write(tmp_path, "a.pdb", _LADDER)
        shifted = [(c, n, rn, an, x, y + 2.5, z) for c, n, rn, an, x, y, z in _LADDER]
        b = _write(tmp_path, "b.pdb", shifted)
        assert shim.unaligned_rmsd(a, b, "A", "A") == pytest.approx(2.5, abs=1e-4)


class TestSyntheticKeyBookkeeping:
    def test_the_two_key_sets_do_not_overlap(self):
        assert not (shim.SYNTHETIC_INTERFACE_KEYS & shim.MEASURED_INTERFACE_KEYS)

    def test_the_hbond_count_is_known_to_be_synthetic(self):
        """The one that would otherwise look like a working filter.

        FreeBindCraft hardcodes interface_interface_hbonds to 5 so BindCraft's
        `>= 3` gate passes. germinal ships the same gate in its stock
        final/vhh.yaml; this fork deletes it. If this assertion ever fails,
        that deletion has lost its reason and the gate may be restored.
        """
        assert "interface_interface_hbonds" in shim.SYNTHETIC_INTERFACE_KEYS

    def test_shape_complementarity_is_known_to_be_measured(self):
        """It is the main surviving interface gate; if it were ever synthetic the
        final filter set would have no measured interface geometry left."""
        assert "interface_sc" in shim.MEASURED_INTERFACE_KEYS

    def test_every_key_germinal_subscripts_is_classified(self):
        """germinal's build_filter_metrics reads these fourteen with a direct
        subscript, so each must be accounted for as measured or synthetic --
        an unclassified one is a key nobody checked.
        """
        germinal_reads = {
            "binder_score", "surface_hydrophobicity", "interface_sc",
            "interface_packstat", "interface_dG", "interface_dSASA",
            "interface_dG_SASA_ratio", "interface_fraction",
            "interface_hydrophobicity", "interface_nres",
            "interface_interface_hbonds", "interface_hbond_percentage",
            "interface_delta_unsat_hbonds",
            "interface_delta_unsat_hbonds_percentage",
        }
        classified = shim.SYNTHETIC_INTERFACE_KEYS | shim.MEASURED_INTERFACE_KEYS
        assert germinal_reads == classified


class TestUnsupportedPaths:
    @pytest.mark.parametrize("name", ["pr_relax_parallel", "score_interface_ensemble"])
    def test_multi_relax_fails_loudly_rather_than_approximating(self, name):
        with pytest.raises(NotImplementedError, match="multi_relax"):
            getattr(shim, name)("x", "y")


class TestWrapperAndShimAgreeOnSyntheticKeys:
    """The container drops the synthetic metrics before they reach the hub.

    tools/germinal/run_pipeline.py::build_candidate strips
    SYNTHETIC_METRIC_COLUMNS so a constant never lands in tool_jobs.result,
    where an export or a future results panel would read it as a measurement.
    That list must stay in step with the shim's SYNTHETIC_INTERFACE_KEYS, but
    the two are NOT spelled identically: germinal's build_filter_metrics renames
    exactly one key on its way out, ``interface_interface_hbonds`` ->
    ``interface_hbonds`` (filter_utils.py:401-403 at the pinned commit). This
    test is what holds both the set and that single rename.
    """

    # The rename germinal applies between the scorer's dict and its own metrics
    # dict. One entry, verified against filter_utils.py at
    # 1e1c1a5b79884ae45abae030c9df90d9423a990a; every other synthetic key passes
    # through under the same name.
    GERMINAL_RENAMES = {"interface_interface_hbonds": "interface_hbonds"}

    def _wrapper_columns(self):
        import importlib.util

        path = (Path(__file__).resolve().parents[1]
                / "tools" / "germinal" / "run_pipeline.py")
        spec = importlib.util.spec_from_file_location("germinal_run_pipeline", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.SYNTHETIC_METRIC_COLUMNS

    def test_the_wrapper_drops_exactly_the_shim_s_synthetic_keys(self):
        expected = {
            self.GERMINAL_RENAMES.get(key, key)
            for key in shim.SYNTHETIC_INTERFACE_KEYS
        }
        assert self._wrapper_columns() == expected

    def test_the_wrapper_drops_nothing_that_is_actually_measured(self):
        """A measured metric stripped here would silently remove the surviving
        interface evidence from the results page."""
        measured_out = {
            self.GERMINAL_RENAMES.get(key, key)
            for key in shim.MEASURED_INTERFACE_KEYS
        }
        assert not (self._wrapper_columns() & measured_out)

    def test_shape_complementarity_survives_to_the_customer(self):
        """Renamed to interface_shape_comp by germinal and NOT dropped: it is
        the main measured interface gate this fork still has."""
        assert "interface_sc" not in self._wrapper_columns()
        assert "interface_shape_comp" not in self._wrapper_columns()
