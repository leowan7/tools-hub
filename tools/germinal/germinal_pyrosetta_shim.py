"""PyRosetta-free stand-in for germinal's ``pyrosetta_utils``.

Germinal imports ``pyrosetta_utils`` unconditionally at
``germinal/filters/filter_utils.py:17`` and calls into it on every filter pass,
initial and final. PyRosetta is non-commercial and its licensor separately
forbids serving it to third parties, so a paid hosted Germinal cannot contain
it (docs/scoping/GERMINAL-SCOPE-2026-12-16.md section 3). This module provides
the same call surface, and a patch rewrites that import to point here.

WHERE THE IMPLEMENTATIONS COME FROM
    Germinal's ``pyrosetta_utils.py`` is BindCraft's scoring file -- it says so
    in its own header. FreeBindCraft is the maintained PyRosetta-free fork of
    BindCraft, so its replacements target these same functions rather than
    merely analogous ones. ``score_interface`` and ``pr_relax`` therefore
    delegate to it, pinned to its last MIT commit
    (5a469149aae943139b47ac9c61eb1f8818c4a939; see Dockerfile.modal for why the
    pin is load-bearing). It is vendored into the image at /opt/freebindcraft
    and its MIT notice travels with it.

WHAT IS WRITTEN HERE RATHER THAN DELEGATED
    ``find_nearby_residues_from_pdb`` and ``get_residue_contacts`` are
    germinal's OWN additions, not BindCraft's, and FreeBindCraft has no
    equivalent. Upstream implements both with ``pose_from_pdb`` and
    ``pose.get_hbonds()``. They are reimplemented below on Biopython and
    cKDTree, in the same idiom FreeBindCraft's own ``hotspot_residues`` uses.
    They are what ``binder_near_hotspot`` and ``cdr3_hotspot_contacts`` depend
    on -- i.e. the only checks that verify a design reached the epitope it was
    aimed at -- so they are not optional and are the most consequential code in
    this file.

WHAT THIS MODULE DOES NOT RESTORE
    ``interface_dG`` and ``interface_dG_SASA_ratio`` are Rosetta energies with
    no SASA-based equivalent, and FreeBindCraft returns constants for them. So
    do six more of its fourteen interface keys. See SYNTHETIC_INTERFACE_KEYS.
"""

from __future__ import annotations

import os
import sys
import warnings
from collections import defaultdict
from typing import Sequence

import numpy as np
from Bio.PDB import PDBParser, Superimposer
from scipy.spatial import cKDTree

# FreeBindCraft is vendored, not installed; its functions/ directory is a plain
# package directory with no setup.py of its own.
#
# Imported LAZILY, inside the two functions that need it, for one reason that
# matters: the epitope-proximity functions below are pure Biopython and are the
# most consequential code in this file, and a module-scope import of a path that
# only exists inside the image would make them untestable anywhere else. They
# are covered by tests/test_germinal_pyrosetta_shim.py, which runs on a laptop.
_FBC_ROOT = os.environ.get("FREEBINDCRAFT_ROOT", "/opt/freebindcraft")


def _freebindcraft():
    if _FBC_ROOT not in sys.path:
        sys.path.insert(0, _FBC_ROOT)
    from functions import pr_alternative_utils

    return pr_alternative_utils

__all__ = [
    "SYNTHETIC_INTERFACE_KEYS",
    "align_pdbs",
    "find_nearby_residues_from_pdb",
    "get_residue_contacts",
    "get_sap_score",
    "pr_relax",
    "pr_relax_parallel",
    "score_interface",
    "score_interface_ensemble",
    "unaligned_rmsd",
]

# Keys pr_alternative_score_interface returns as CONSTANTS rather than
# measurements, read off pr_alternative_utils.py:577-584 at the pinned commit.
# FOUR of the eight carry FreeBindCraft's own comment naming the BindCraft
# filter the constant is chosen to pass -- interface_interface_hbonds ("passes
# >= 3"), interface_delta_unsat_hbonds ("passes <= 4"), binder_score ("passes
# <= 0") and interface_dG ("passes <= 0"). The other four are marked
# "informational (no active filter)" there and the value is arbitrary, which
# makes gating on one of THOSE worse again, not better.
#
# These are passed through unchanged -- germinal looks every one of them up with
# a direct subscript in build_filter_metrics, so omitting one raises KeyError and
# kills the run. They are named here so two things downstream can act on it:
#
#   1. run_pipeline.py strips exactly this set from every candidate row before
#      shipping, so a constant is never rendered to a customer as a measurement.
#   2. The filter configs in germinal_configs/ must not gate on any of them. A
#      filter on a constant is inert: `interface_hbonds >= 3` against a hardcoded
#      5 passes every design for ever while reading as an enforced threshold.
#      germinal's stock final/vhh.yaml DOES carry that filter, which is why this
#      fork ships its own config rather than upstream's.
SYNTHETIC_INTERFACE_KEYS = frozenset({
    "binder_score",
    "interface_packstat",
    "interface_dG",
    "interface_dG_SASA_ratio",
    "interface_interface_hbonds",
    "interface_hbond_percentage",
    "interface_delta_unsat_hbonds",
    "interface_delta_unsat_hbonds_percentage",
})

# Measured, and therefore safe to gate on and to show.
MEASURED_INTERFACE_KEYS = frozenset({
    "interface_sc",
    "surface_hydrophobicity",
    "interface_dSASA",
    "interface_fraction",
    "interface_hydrophobicity",
    "interface_nres",
})


# ---------------------------------------------------------------------------
# Delegated to FreeBindCraft
# ---------------------------------------------------------------------------

def score_interface(pdb_file: str, binder_chain: str = "B", target_chain: str = "A"):
    """Return ``(interface_scores, interface_AA, interface_residues)``.

    The tuple order and the key names are already what germinal expects --
    ``filter_utils.py:149`` names the three, and ``build_filter_metrics`` reads
    ``interface_sc`` and ``interface_interface_hbonds`` by exactly those
    spellings. Both repos inherit the names from BindCraft, so no translation
    layer is needed and none should be added: a rename here would silently
    break the subscripts in build_filter_metrics.
    """
    return _freebindcraft().pr_alternative_score_interface(
        pdb_file, binder_chain=binder_chain, target_chain=target_chain
    )


def pr_relax(pdb_in: str, pdb_out: str) -> None:
    """Relax ``pdb_in`` to ``pdb_out``, OpenMM in place of FastRelax.

    The subprocess form is used, as FreeBindCraft's own pipeline does, to keep
    a wedged or crashing OpenCL/CUDA context out of this process -- a relax that
    takes the whole container down loses every design streamed so far.

    Upstream's pr_relax is a NO-OP when the output already exists
    (pyrosetta_utils.py:669), which silently reuses a truncated file from a
    killed run. That behaviour is deliberately NOT reproduced: a partial relax
    feeds every downstream metric.
    """
    if os.path.exists(pdb_out):
        os.remove(pdb_out)
    _freebindcraft().openmm_relax_subprocess(pdb_in, pdb_out, use_gpu_relax=True)
    if not os.path.exists(pdb_out):
        raise RuntimeError(f"relax produced no output for {pdb_in}")


def pr_relax_parallel(*_args, **_kwargs):
    """Not available in this fork; ``multi_relax`` must stay false.

    Both branches of germinal's multi_relax switch call PyRosetta, and the
    ensemble branch additionally re-inits it per child. Rather than approximate
    an ensemble, this fork pins multi_relax false in germinal_configs/ and
    fails loudly if anything reaches here, so a config edit cannot quietly
    enable a path with no implementation.
    """
    raise NotImplementedError(
        "multi_relax is not supported in the PyRosetta-free fork; "
        "set multi_relax: false (germinal_configs/run/vhh_hosted.yaml)"
    )


def score_interface_ensemble(*_args, **_kwargs):
    """Not available in this fork. See :func:`pr_relax_parallel`."""
    raise NotImplementedError(
        "multi_relax is not supported in the PyRosetta-free fork; "
        "set multi_relax: false (germinal_configs/run/vhh_hosted.yaml)"
    )


# ---------------------------------------------------------------------------
# Structure helpers — Biopython
# ---------------------------------------------------------------------------

_PARSER = PDBParser(QUIET=True)


def _model(pdb_path: str):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _PARSER.get_structure("s", pdb_path)[0]


def _chain(pdb_path: str, chain_id: str):
    model = _model(pdb_path)
    if chain_id not in model:
        raise ValueError(
            f"Chain {chain_id} not found in {pdb_path}. "
            f"Available chains: {[c.id for c in model]}"
        )
    return model[chain_id]


def _ca_atoms(chain) -> dict:
    """CA atom per residue, keyed by the residue's 1-BASED POSITION IN CHAIN.

    Position in chain, not author residue number, because that is the
    coordinate system germinal's filter path uses for hotspots
    (``utils.idx_from_ranges`` into ``compute_hotspot_proximity``). The hub's
    normalizer renumbers uploads from 1 per chain so the two agree -- see
    shared/pipeline_normalize.py::normalize_for_germinal.
    """
    out = {}
    position = 0
    for residue in chain:
        if residue.id[0] != " ":      # HETATM / water
            continue
        position += 1
        if "CA" in residue:
            out[position] = residue
    return out


def find_nearby_residues_from_pdb(
    pdb_path: str,
    target_residues: Sequence[int] | int,
    distance_threshold: float = 6.0,
    chain: str = "A",
) -> list[int]:
    """Positions in ``chain`` within ``distance_threshold`` of any of
    ``target_residues`` (themselves positions in that same chain).

    Replaces upstream's ``pose_from_pdb``-based implementation. Upstream raises
    ValueError for an out-of-range position, OUTSIDE the try that wraps the next
    call, so a bad hotspot kills a run after GPU time is spent; that refusal is
    kept deliberately, because silently dropping an unreachable hotspot would
    design against an epitope the customer did not ask for. The hub refuses an
    out-of-range hotspot at preflight so this should be unreachable in
    production.

    Distances are all-atom to all-atom, matching upstream's use of a residue
    neighbour search rather than CA-only -- a 6 A CA-CA cutoff and a 6 A
    side-chain cutoff select materially different residue sets.
    """
    if isinstance(target_residues, int):
        target_residues = [target_residues]
    target_residues = [int(r) for r in target_residues]

    ch = _chain(pdb_path, chain)
    residues = [r for r in ch if r.id[0] == " "]
    n = len(residues)

    for position in target_residues:
        if position < 1 or position > n:
            raise ValueError(
                f"Invalid residue number {position} for chain {chain}. "
                f"Chain has {n} residues."
            )

    atoms, owners = [], []
    for index, residue in enumerate(residues, start=1):
        for atom in residue:
            atoms.append(atom.coord)
            owners.append(index)
    if not atoms:
        return []

    tree = cKDTree(np.asarray(atoms))
    wanted = set(target_residues)
    seed_indices = [i for i, owner in enumerate(owners) if owner in wanted]

    # Fancy-indexing with a list keeps the array 2-D even for a single seed, so
    # query_ball_point always returns one list of hits per seed. Verified
    # against scipy rather than assumed, because the single-point form returns
    # a bare list instead and would iterate as ints.
    nearby: set[int] = set()
    seeds = np.asarray(atoms)[seed_indices]
    for hits in tree.query_ball_point(seeds, distance_threshold):
        for hit in hits:
            nearby.add(owners[hit])
    return sorted(nearby)


# Side-chain atoms that make an apolar contact, for the contact typing below.
_HYDROPHOBIC = frozenset({
    "ALA", "CYS", "PHE", "GLY", "ILE", "LEU", "MET", "PRO", "VAL", "TRP", "TYR",
})
# Donors and acceptors, by atom name. A geometric H-bond test needs hydrogens,
# which a predicted structure does not carry, so this is a DISTANCE-ONLY
# heuristic between polar atoms and is weaker than Rosetta's hbond set. It feeds
# the contact TYPES only; no filter in germinal_configs/ gates on an H-bond
# count, precisely because this cannot support one.
_POLAR_ATOMS = frozenset({
    "N", "O", "OD1", "OD2", "OE1", "OE2", "OG", "OG1", "OH", "ND1", "ND2",
    "NE", "NE1", "NE2", "NH1", "NH2", "NZ", "SG", "OXT",
})


def get_residue_contacts(
    pdb_path: str,
    chain1: str = "A",
    chain2: str = "B",
    cutoff_distance: float = 4.0,
) -> dict:
    """Cross-interface residue pairs, keyed ``(pos_in_chain1, pos_in_chain2)``.

    Germinal reads only ``contacts.keys()`` (``filter_utils.py:720``), so the
    key space is the load-bearing part of this function and the per-pair values
    are informational. Upstream keys on
    ``(res1 - chain1_offset, res2 - target_len)``, which is position-in-chain
    for both members whenever the binder occupies the final residue block;
    keying directly on position in chain reproduces that WITHOUT the
    trailing-block assumption, so it is also correct for a pose whose chains are
    not in alphabetical order.

    Replaces an implementation that used ``pose.get_hbonds()``. The H-bond
    component here is a polar-atom distance heuristic, not Rosetta's hbond set
    -- see the note on _POLAR_ATOMS.
    """
    model = _model(pdb_path)
    for chain_id in (chain1, chain2):
        if chain_id not in model:
            raise ValueError(
                f"Chain {chain_id} not found in {pdb_path}. "
                f"Available chains: {[c.id for c in model]}"
            )

    def indexed(chain_id):
        return [r for r in model[chain_id] if r.id[0] == " "]

    res1_list, res2_list = indexed(chain1), indexed(chain2)

    coords2, owners2, names2 = [], [], []
    for index, residue in enumerate(res2_list, start=1):
        for atom in residue:
            coords2.append(atom.coord)
            owners2.append(index)
            names2.append(atom.get_id())
    if not coords2:
        return {}
    tree2 = cKDTree(np.asarray(coords2))

    contacts: dict = {}
    details = defaultdict(set)
    distances: dict = {}

    for index1, residue1 in enumerate(res1_list, start=1):
        for atom1 in residue1:
            hits = tree2.query_ball_point(atom1.coord, cutoff_distance)
            for hit in hits:
                key = (index1, owners2[hit])
                distance = float(np.linalg.norm(atom1.coord - coords2[hit]))
                if key not in distances or distance < distances[key]:
                    distances[key] = distance
                if atom1.get_id() in _POLAR_ATOMS and names2[hit] in _POLAR_ATOMS:
                    details[key].add("Hydrogen bond")
                if (residue1.get_resname() in _HYDROPHOBIC
                        and res2_list[owners2[hit] - 1].get_resname() in _HYDROPHOBIC
                        and distance <= 5.0):
                    details[key].add("Hydrophobic")

    for key, distance in distances.items():
        contacts[key] = {
            "distance": distance,
            "types": sorted(details.get(key, {"Contact"})),
        }
    return contacts


def align_pdbs(
    reference_pdb: str,
    mobile_pdb: str,
    reference_chain: str,
    mobile_chain: str,
) -> None:
    """Superpose ``mobile_pdb`` onto ``reference_pdb`` on the named chains, in
    place, so a later ``unaligned_rmsd`` on the BINDER chains measures binder
    deviation rather than whole-complex displacement.

    Upstream raises when fewer than 3 CA pairs match; that refusal is kept. The
    caller wraps both this and unaligned_rmsd in ``except Exception:
    binder_rmsd = 100`` (filter_utils.py:270), which fails every sc_rmsd gate
    indistinguishably from a bad design -- so a raise here is NOT silent in the
    way it looks, and run_pipeline.py logs it.
    """
    from Bio.PDB import PDBIO  # local: only this function writes

    ref = _ca_atoms(_chain(reference_pdb, reference_chain))
    mobile_structure = _parse_structure(mobile_pdb)
    mob = _ca_atoms(mobile_structure[0][mobile_chain])

    shared = sorted(set(ref) & set(mob))
    if len(shared) < 3:
        raise ValueError(
            f"Only {len(shared)} matched CA pairs between "
            f"{reference_chain} and {mobile_chain}; need at least 3"
        )

    superimposer = Superimposer()
    superimposer.set_atoms([ref[p]["CA"] for p in shared],
                           [mob[p]["CA"] for p in shared])
    superimposer.apply(list(mobile_structure.get_atoms()))

    io_handle = PDBIO()
    io_handle.set_structure(mobile_structure)
    io_handle.save(mobile_pdb)


def unaligned_rmsd(
    pdb_a: str,
    pdb_b: str,
    chain_a: str,
    chain_b: str,
) -> float:
    """CA RMSD between the named chains WITHOUT superposing them.

    "Unaligned" is the point: align_pdbs has already superposed on the target,
    so the residual here is how far the binder moved, which is what
    ``sc_rmsd`` gates on.
    """
    a = _ca_atoms(_chain(pdb_a, chain_a))
    b = _ca_atoms(_chain(pdb_b, chain_b))
    shared = sorted(set(a) & set(b))
    if len(shared) < 3:
        raise ValueError(
            f"Only {len(shared)} matched CA pairs between {chain_a} and {chain_b}"
        )
    diff = np.asarray([a[p]["CA"].coord - b[p]["CA"].coord for p in shared])
    return float(np.sqrt((diff ** 2).sum() / len(shared)))


def _parse_structure(pdb_path: str):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _PARSER.get_structure("s", pdb_path)


# ---------------------------------------------------------------------------
# Spatial aggregation propensity
# ---------------------------------------------------------------------------

def get_sap_score(
    pdb_path: str,
    binder_chain: str = "B",
    only_binder: bool = True,
    limit_sasa: float = 3.0,
    patch_radius: float = 7.5,
    avg_sasa_patch_thr: float = 1.5,
    **_kwargs,
):
    """Return ``(sap_score, cdr_sap, struct_patches, binder_patches)``.

    The four-tuple shape and the ignored third element are the caller's
    (``filter_utils.py:249`` unpacks ``sap_score, cdr_sap, _,
    hydrophobic_patches_binder``). Upstream's own third element is always empty
    too -- ``filter_utils.py:259`` hardcodes ``hydrophobic_patches_struct`` to
    ``[]`` -- so returning an empty list here changes nothing.

    THIS IS AN APOLAR-EXPOSURE PROXY, NOT ROSETTA SAP. Rosetta's
    ``calculate_per_res_sap`` weights each residue's apolar area by its
    neighbourhood; this sums exposed apolar atom area per residue from
    Shrake-Rupley and clusters the exposed ones, which is the same quantity
    shared/surface_patch.py measures for the hub's own hydrophobic-patch column.
    The numbers are therefore NOT on Rosetta's scale and nothing in
    germinal_configs/ gates on them; they are reported, and reported under a
    name that says what they are.
    """
    from Bio.PDB.SASA import ShrakeRupley

    structure = _parse_structure(pdb_path)
    model = structure[0]
    if only_binder:
        for chain in [c for c in model if c.id != binder_chain]:
            model.detach_child(chain.id)
    if binder_chain not in model:
        raise ValueError(f"Chain {binder_chain} not found in {pdb_path}")

    for residue in [r for r in model[binder_chain] if r.id[0] != " "]:
        model[binder_chain].detach_child(residue.id)
    for residue in list(model[binder_chain]):
        for atom in [a for a in residue if a.element == "H"]:
            residue.detach_child(atom.get_id())

    ShrakeRupley().compute(model, level="A")

    apolar = {"C", "S"}
    per_residue, exposed_coords = {}, []
    for position, residue in enumerate(model[binder_chain], start=1):
        area = sum(a.sasa for a in residue if a.element in apolar)
        per_residue[position] = area
        if area >= limit_sasa:
            for atom in residue:
                if atom.element in apolar and atom.sasa >= avg_sasa_patch_thr:
                    exposed_coords.append(atom.coord)

    sap_score = float(sum(per_residue.values()))

    patches: list = []
    if exposed_coords:
        coords = np.asarray(exposed_coords)
        pairs = cKDTree(coords).query_pairs(patch_radius)
        parent = list(range(len(coords)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i, j in pairs:
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[ri] = rj
        clusters = defaultdict(list)
        for i in range(len(coords)):
            clusters[find(i)].append(i)
        patches = [sorted(v) for v in clusters.values()]

    # cdr_sap needs CDR positions, which this module is not given. The caller
    # treats it as informational and no config gates on it; returning the whole
    # binder's figure would be WRONG rather than approximate, so it is None.
    return sap_score, None, [], patches


def calculate_loop_sc(*_args, **_kwargs):
    """Computed upstream but never surfaced in ``build_filter_metrics``.

    Kept so an attribute lookup resolves, returning the empty shape rather than
    a fabricated number.
    """
    return None, None
