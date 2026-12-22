"""Inter-chain protein-protein interaction (PPI) interface detection.

Analyzes the uploaded structure to find natural binding interfaces between
the target chain and all other chains. This identifies functional interaction
sites (e.g. RBX1 binding site on Cullin) directly from the co-crystal
structure — no external database required.

Usage:
    from scout.interfaces import detect_interfaces
    interfaces = detect_interfaces(pdb_path, "A")

Each returned dict has:
    partner_chain   str       — Chain ID of the interacting partner
    contact_residues list[int] — Target chain residue numbers at the interface
    contact_count   int       — Number of target residues in contact
"""

import logging

from scout import polymer

logger = logging.getLogger(__name__)

# Distance cutoff for defining inter-chain contacts. 4.5 Å captures
# hydrogen bonds and van der Waals contacts at protein-protein interfaces.
_CONTACT_CUTOFF = 4.5

# Minimum number of contact residues to report an interface.
# Filters out crystal contacts and incidental chain proximity.
_MIN_CONTACT_RESIDUES = 5



def detect_interfaces(pdb_path, target_chain_id: str) -> list:
    """Detect protein-protein interaction interfaces in the uploaded structure.

    For each non-target chain in the structure, computes heavy-atom contacts
    within the distance cutoff. Returns interfaces with at least
    _MIN_CONTACT_RESIDUES residues on the target chain.

    Args:
        pdb_path: Path to the uploaded PDB or mmCIF file.
        target_chain_id: Chain ID selected by the user for epitope analysis.

    Returns:
        List of interface dicts sorted by contact count (largest first).
        Empty list if the structure has only one chain or no significant
        interfaces are found.
    """
    try:
        from Bio.PDB import MMCIFParser, PDBParser  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
        from scipy.spatial import cKDTree  # noqa: PLC0415
    except ImportError:
        # scipy is checked HERE, up front and loudly, and there is no longer a
        # pure-Python fallback behind it.
        #
        # There used to be one, inside the per-partner loop, and it was an
        # O(n_target_atoms x n_partner_atoms) double loop in Python: measured
        # at 323 CPU-s on a 6 MB structure against 0.64 on the cKDTree path, a
        # ~500x cliff reachable by an import failure rather than by anything
        # about the input. `scipy>=1.11` is in requirements.txt, so in
        # production that fallback could only ever have been a silent
        # catastrophe, never a feature. Skipping interface detection with an
        # error in the log is the honest degradation.
        logger.error(
            "BioPython, NumPy or SciPy unavailable; skipping interface "
            "detection. scipy is a hard requirement (requirements.txt) — a "
            "missing one means the image is built wrong.",
            exc_info=True,
        )
        return []

    pdb_str = str(pdb_path)
    try:
        if pdb_str.lower().endswith((".cif", ".mmcif")):
            parser = MMCIFParser(QUIET=True)
        else:
            parser = PDBParser(PERMISSIVE=True, QUIET=True)

        structure = parser.get_structure("query", pdb_str)
        model = next(structure.get_models())
        chain_map = {chain.id: chain for chain in model.get_chains()}
    except Exception:
        logger.debug("Structure parsing failed for interface detection.", exc_info=True)
        return []

    if target_chain_id not in chain_map:
        return []

    # Collect target chain residue atoms.
    target_chain = chain_map[target_chain_id]
    target_residues = []
    target_atoms = []
    target_atom_residx = []  # maps atom index → residue index

    for residue in polymer.polymer_residues(target_chain):
        res_idx = len(target_residues)
        target_residues.append(residue)
        for atom in residue.get_atoms():
            target_atoms.append(atom.coord)
            target_atom_residx.append(res_idx)

    if not target_atoms:
        return []

    target_coords = np.array(target_atoms, dtype=np.float32)

    interfaces = []

    for partner_id, partner_chain in chain_map.items():
        if partner_id == target_chain_id:
            continue

        # Collect partner chain atoms.
        partner_atoms = []

        for residue in polymer.polymer_residues(partner_chain):
            for atom in residue.get_atoms():
                partner_atoms.append(atom.coord)

        if not partner_atoms:
            continue

        partner_coords = np.array(partner_atoms, dtype=np.float32)

        # Find contacts using KDTree for efficiency.
        partner_tree = cKDTree(partner_coords)
        # Query each target atom against partner tree.
        distances, _ = partner_tree.query(target_coords, distance_upper_bound=_CONTACT_CUTOFF)
        contact_target_atoms = np.where(distances <= _CONTACT_CUTOFF)[0]

        # Map back to residue numbers.
        contact_target_residx = set(target_atom_residx[i] for i in contact_target_atoms)
        contact_target_resnums = sorted(
            target_residues[i].id[1] for i in contact_target_residx
        )

        if len(contact_target_resnums) < _MIN_CONTACT_RESIDUES:
            continue

        n_contacts = len(contact_target_resnums)

        interfaces.append({
            "partner_chain": partner_id,
            "contact_residues": contact_target_resnums,
            "contact_count": n_contacts,
        })

    # Sort by contact count descending.
    interfaces.sort(key=lambda x: x["contact_count"], reverse=True)

    logger.info(
        "Detected %d PPI interface(s) for chain %s in %s.",
        len(interfaces), target_chain_id, pdb_path,
    )
    return interfaces
