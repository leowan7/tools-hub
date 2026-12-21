"""Static reference metadata for the Mosaic tool (slug ``mosaic``).

Plain data only. The About panel, citation blocks, and catalog import these
constants without touching the adapter contract.

Licence provenance (100% MIT code and weights):
- Code: ``escalante-bio/mosaic`` (MIT LICENSE, pinned commit
  ``42724be8d00d0e15ccefdd611142fdc4e870ab9f``), ``escalante-bio/jfold`` (MIT),
  ``bjing2016/tinyprot`` (MIT).
- Structure backend weights: Boltz-2 (``boltz-community/boltz-2``,
  ``boltz2_conf.ckpt``, MIT).
- Sequence / inverse-folding weights: SolubleMPNN (``soluble_v_48_020``,
  bundled in-tree inside ``escalante-bio/mosaic``, derived from
  ``dauparas/ProteinMPNN``, MIT).
- Zero PyRosetta, zero non-commercial weights (no AF3, no ESM3, no Protenix-v2).
"""

from __future__ import annotations

from typing import Optional

paper_citation: str = "Boyd & Guns, Escalante Bio, 2026 (Zenodo 10.5281/zenodo.23193038)"
paper_url: str = "https://doi.org/10.5281/zenodo.23193038"
github_url: str = "https://github.com/escalante-bio/mosaic"
comparison_one_liner: str = (
    "You have a target structure and want de-novo minibinders optimized "
    "directly against your epitope with a differentiable Boltz-2 and "
    "SolubleMPNN objective. Mosaic also supports paralog-selective negative "
    "design, maximizing contacts and interface confidence on your target while "
    "actively penalizing binding to a counter-target in the same optimization "
    "loop."
)
example_output_id: Optional[str] = None


about: dict = {
    "what_it_is": (
        "Designs de-novo protein minibinders by continuous gradient "
        "optimization through Boltz-2 and SolubleMPNN in JAX. In single-target "
        "mode it maximizes contacts, interface confidence, and sequence "
        "recoverability on the epitope you name. In contrastive mode it adds a "
        "paralog or counter-target structure into the same differentiable loss "
        "to push off-target binding down while optimizing on-target binding. "
        "Mosaic, Boyd &amp; Guns, Escalante Bio."
    ),
    "when_to_use": [
        (
            "You need a small de-novo minibinder aimed at a specific epitope "
            "patch on a protein target."
        ),
        (
            "You need selectivity against a close paralog or decoy and want "
            "negative design inside the optimization loop rather than only "
            "filtering afterwards."
        ),
        (
            "You want a fully permissive MIT code and weights stack running on "
            "Boltz-2 and SolubleMPNN."
        ),
    ],
    "prerequisites": [
        "Target structure (<code>.pdb</code> or <code>.cif</code>).",
        "Chain ID of the target (default <code>A</code>).",
        "Hotspot residue numbers on the target chain, verified by residue "
        "identity against the uploaded structure.",
        "Optional: a counter-target paralog structure, chain ID, and hotspot "
        "residues for contrastive negative design.",
    ],
    "inputs": [
        {
            "name": "Target structure",
            "explanation": (
                "Upload the target protein as <code>.pdb</code> or "
                "<code>.cif</code>."
            ),
        },
        {
            "name": "Target chain",
            "explanation": (
                "Single chain ID on the target structure (default "
                "<code>A</code>)."
            ),
        },
        {
            "name": "Hotspot residues",
            "explanation": (
                "Author-numbered residues on the target chain defining the "
                "epitope (bare integers, chain-qualified such as "
                "<code>A54</code>, or residue-identity-qualified such as "
                "<code>A:L54</code>). Verified directly against the structure "
                "without silent renumbering."
            ),
        },
        {
            "name": "Binder length (residues)",
            "explanation": (
                "Fixed integer length or <code>[min, max]</code> range "
                "between 20 and 300 residues."
            ),
        },
        {
            "name": "Counter-target structure (optional)",
            "explanation": (
                "Paralog or off-target structure for contrastive negative "
                "design, paired with its chain ID, optional counter-hotspots, "
                "and <code>negative_weight</code>."
            ),
        },
        {
            "name": "Seed and cysteine exclusion",
            "explanation": (
                "Explicit integer seed for reproducibility, plus "
                "<code>no_cys</code> (default on) to exclude cysteines during "
                "optimization."
            ),
        },
    ],
    "output_summary": (
        "Per-design predicted complex structures (<code>.cif</code> and "
        "<code>.pdb</code>), full L&times;L PAE matrices, confidence metrics "
        "(ipTM, chain-pair ipTM, pLDDT, interface PAE), per-step loss "
        "trajectories, and counter-target predictions when contrastive mode is "
        "enabled. All raw outputs are archived without filtering."
    ),
    "paper_citation": paper_citation,
    "paper_url": paper_url,
    "github_url": github_url,
}


PILOT: dict | None = None
EXAMPLE: dict | None = None
