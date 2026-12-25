"""Static reference metadata for the Germinal tool.

Separate from ``__init__.py`` (which owns the :class:`ToolAdapter`
registration) so the About panel, citation block and pilot card can import
plain data without touching the adapter contract — the same split every other
tool here uses.

THE CITATION IS A PREPRINT AND IS LABELLED AS ONE. Unlike RFantibody's, whose
preprint resolved to a Nature article through a Crossref ``has-preprint``
relation (see ``tools/rfantibody/meta.py``), no journal version of this work
was found as of 2026-12-16. Do not quietly upgrade the citation to a journal
without checking the DOI relation in both directions; do upgrade it when one
appears, because a preprint citation on a paid page is a claim about the
evidence behind the tool.
"""

from __future__ import annotations

from typing import Optional

paper_citation: str = "Mille-Fragoso et al., bioRxiv 2025 (preprint)"
paper_url: str = "https://www.biorxiv.org/content/10.1101/2025.09.19.677421v1"
github_url: str = "https://github.com/SantiagoMille/germinal"
comparison_one_liner: str = (
    "You have a target structure and a specific patch of it you need "
    "covered, and you want nanobodies that were built to aim at that patch "
    "rather than binders filtered for hitting it afterwards. Every candidate "
    "is re-folded as a complex with your target and scored before you see "
    "it. For a nanobody built on a fixed framework use RFantibody; for a "
    "non-antibody mini-protein use RFdiffusion or BindCraft; to rebuild the "
    "loops of an antibody you already have, use IgGM."
)
example_output_id: Optional[str] = None


# Structured about-panel content. Consumed by the shared
# components/about_panel.html macro on the form page.
about: dict = {
    "what_it_is": (
        "Designs nanobodies (single-domain VHH antibodies) against the "
        "residues you name on your target. Each attempt is built in three "
        "steps: a nanobody is hallucinated against the epitope through "
        "AlphaFold2, its binding loops are redesigned with an "
        "antibody-specific sequence model, and the resulting complex is "
        "folded again and scored. Only candidates that clear this build's "
        "filter set are reported as accepted. That set is not the published "
        "one. The paper measures the interface with software that cannot be "
        "licensed for a hosted service, so the interface here is measured "
        "with a permissively licensed replacement. Two published gates are "
        "omitted: interface hydrogen bonds because the replacement returns a "
        "constant rather than a measurement, and pDockQ2 because the Chai-1 "
        "structure backend does not compute it. Germinal, Mille-Fragoso et "
        "al., bioRxiv 2025."
    ),
    "when_to_use": [
        (
            "You know which patch of your target has to be covered and want "
            "the design aimed there from the start."
        ),
        (
            "You want nanobodies, the single-domain antibody format that "
            "carries easily into yeast display, phage display, and mammalian "
            "expression workflows."
        ),
        (
            "You would rather see a small number of candidates that were "
            "scored as a complex and filtered than a long unranked list."
        ),
    ],
    "prerequisites": [
        "Target structure (<code>.pdb</code> / <code>.cif</code>).",
        "Chain ID of the target.",
        "At least one hotspot residue defining the epitope face.",
    ],
    "inputs": [
        {
            "name": "Hotspot residues",
            "explanation": (
                "Residue numbers on the target chain that mark the epitope. "
                "The design is conditioned on them, so they are required "
                "rather than optional."
            ),
        },
        {
            "name": "Number of trajectories",
            "explanation": (
                "How many design attempts to run. This is the work you are "
                "buying. Each attempt either reaches the end and is scored, "
                "or is dropped at one of the filter stages, so the number of "
                "accepted designs is normally lower than the number you ask "
                "for here and is never higher than it."
            ),
        },
        {
            "name": "Stop early at",
            "explanation": (
                "Optional. Ends the run once this many designs have passed "
                "every filter, so a target that works well does not spend "
                "the rest of the trajectories. Leave it blank to run them "
                "all."
            ),
        },
    ],
    # What is DELIVERED, and nothing more. The accepted designs stream to
    # storage as they land, and tools/germinal/run_pipeline.py's final result
    # also carries ``failure_counts``, a count per filter of how many attempts
    # that filter stopped, which templates/tools/germinal_results.html renders.
    # The rejected attempts THEMSELVES are not delivered: they survive only in
    # the raw work-tree archive parked on the ranomics-germinal-raw Volume,
    # which no customer-facing route reads. An earlier version of this string
    # promised "the near-misses ... with the stage they stopped at", which read
    # as per-design rows that have never existed.
    "output_summary": (
        "Accepted nanobody designs with their complex confidence scores and "
        "downloadable structures, together with a count of how many attempts "
        "each filter stopped. On a hard epitope a run can finish with no "
        "accepted designs at all, and those counts are then the result: they "
        "say which part of the design the epitope refused, which is a real "
        "answer about the target rather than a failed run."
    ),
    "paper_citation": paper_citation,
    "paper_url": paper_url,
    "github_url": github_url,
}


# ---------------------------------------------------------------------------
# PILOT — the guided starter recipe rendered by
# templates/components/pilot_card.html.
#
# NO PRICE AND NO RUNTIME STRING BELONGS IN THIS DICT.
#
# ``params`` keys are FORM FIELD NAMES; the same dict pre-fills the form via
# ?pilot=1 and feeds the estimator.
# ---------------------------------------------------------------------------
PILOT: dict | None = {
    "label": "Trial run: 4 trajectories",
    "goal": (
        "Find out whether a nanobody can be placed on the patch you picked "
        "at all, before paying for a full campaign."
    ),
    "you_need": (
        "A structure file for your target (.pdb or .cif), the chain ID, and "
        "the residues that define the face you want covered."
    ),
    # 4, against the form's default of 10. Four attempts is enough to see
    # whether trajectories reach the scoring stage at all on this epitope,
    # which is the question a pilot answers; it is not enough to expect an
    # accepted design, and the next_step below says so rather than letting the
    # number imply it.
    "params": {
        "preset": "vhh",
        "num_designs": "4",
    },
    "next_step": (
        "Read where the four attempts stopped, not how many passed. If they "
        "reached the final scoring filters, clone the run and raise the "
        "trajectory count. If they were all stopped at the first filter after "
        "the hallucination, the epitope or the chain is usually the thing to "
        "change, not the count."
    ),
}


# ---------------------------------------------------------------------------
# EXAMPLE — one real past run, rendered by
# templates/components/worked_example.html. None, deliberately: no Germinal run
# has been executed on our hardware, so there is no result payload to narrate
# and nothing on disk to capture. ``scripts/capture_example_result.py`` pulls a
# succeeded run out of the jobs table and prints the figures a narration has to
# match; this becomes a two-file change (example/result.json plus the narration
# here) once a real run exists. Inventing one would put fabricated metrics on a
# page customers price a run from.
# ---------------------------------------------------------------------------
EXAMPLE: dict | None = None
