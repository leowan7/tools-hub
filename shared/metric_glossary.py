"""Single source of truth for metric definitions shown in the candidate table.

Each entry maps a score key (as it appears in ``job.result.candidates[].scores``)
to a display label, one-sentence definition, the "good" range, and the primary
citation. Referenced by the ``candidate_table.html`` macro and the export routes.
"""

from __future__ import annotations


GLOSSARY: dict[str, dict] = {
    "ranking_score": {
        "label": "Ranking score",
        "definition": (
            "OpenDDE's confidence-head ranking of a predicted complex. Used by the "
            "model to select the best sample; higher is more confident."
        ),
        "good_range": "higher is better (relative within a run)",
        "citation": (
            "Aureka AI OpenDDE project, Folding, Reasoning, and Scaling "
            "with Open-source Drug Discovery Engine, arXiv 2026"
        ),
    },
    "ipTM": {
        "label": "ipTM",
        # DO NOT PROMISE WHICH INTERFACE. This entry is global — it is stacked
        # after the per-tool legend into ONE tooltip string
        # (components/candidate_table.html), and it used to end "at the
        # binder–target interface SPECIFICALLY". Four words after the boltzgen
        # legend says "an older run stored a complex-wide value instead", that
        # is a flat contradiction inside a single tooltip, and it is equally
        # false for rfdiffusion and pxdesign on a multi-chain target, where the
        # number covers the target's own chain-chain contact as well.
        #
        # What is true of ipTM everywhere is the CONSTRUCTION: a pTM restricted
        # to an interface rather than to the whole fold. Which chains that
        # interface spans is a per-tool fact, so it is left to the per-tool
        # legend (shared/score_legends.py) and to the multi-chain banner, both
        # of which know the tool and can say so without lying to the others.
        "definition": (
            "Interface predicted Template Modeling score. A pTM restricted to "
            "an interface rather than to the whole fold (0–1 scale). Which "
            "chains that interface spans depends on the tool that produced "
            "the number, and for some tools on when the run happened."
        ),
        "good_range": "0.65 to 0.75 depending on the tool",
        "citation": "Evans et al., bioRxiv 2021 (AlphaFold-Multimer)",
    },
    "pLDDT": {
        # THE BANDS ARE THE CITED PAPER'S, and they were not: this read
        # "> 80 very high confidence; 60-80 acceptable" until 2026-09-17.
        # Jumper et al. put "very high" at 90 and up, "confident" at
        # 70-90, "low" at 50-70, so 80 was a tier too generous and the
        # 60-80 band straddled the 70 edge, mixing two of them. All nine
        # per-tool pLDDT legends in shared/score_legends.py draw their
        # top tier at 90, where the paper draws it; the old string drew
        # it at 80, which every one of them calls only "confidently
        # folded".
        #
        # This string is not decoration. It renders on ONE live column --
        # opendde's pLDDT, the only displayed pLDDT column with no
        # per-tool legend, where components/candidate_table.html makes it
        # the reader's only answer to "what is good?". The other pLDDT
        # columns either carry a legend (suppressed since #277) or are
        # keyed mean_pLDDT / af2_plddt, which this dict has no entry for.
        # Both the band and that exposure are pinned by
        # tests/test_column_tooltip_states_one_bar.py.
        "label": "pLDDT",
        "definition": (
            "Predicted Local Distance Difference Test. Per-residue confidence "
            "in the modelled structure on a 0–100 scale."
        ),
        "good_range": "90 or more very high confidence; 70–90 confident; 50–70 low",
        "citation": "Jumper et al., Nature 2021 (AlphaFold2)",
    },
    "pAE": {
        "label": "pAE (Å)",
        "definition": (
            "Predicted Aligned Error. Expected positional error (Å) between two "
            "residues after optimal alignment. Low cross-interface pAE indicates "
            "confident complex geometry."
        ),
        "good_range": "< 5 Å across the interface",
        "citation": "Evans et al., bioRxiv 2021 (AlphaFold-Multimer)",
    },
    "ipAE": {
        "label": "ipAE (Å)",
        "definition": (
            "Interaction Predicted Aligned Error. The pAE restricted to residue "
            "pairs that span the binder-target interface. RFantibody's primary "
            "binding-quality metric — a confident interface predicts a real "
            "interaction. Lower is better."
        ),
        "good_range": "< 10 Å passes; < 6 Å strong",
        "citation": "Bennett et al., Nature 2026 (RFantibody)",
    },
    "i_pAE": {
        "label": "i_pAE (Å)",
        "definition": (
            "Interface Predicted Aligned Error. The pAE restricted to residue "
            "pairs that span the binder-target interface. AF2-multimer's "
            "binder-quality metric — a confident interface predicts a real "
            "interaction. Lower is better."
        ),
        "good_range": "< 10 Å passes; < 6 Å strong",
        "citation": "Evans et al., bioRxiv 2021 (AlphaFold-Multimer)",
    },
    "pTM": {
        "label": "pTM",
        "definition": (
            "Predicted Template Modeling score. Global structural confidence "
            "across the entire complex (0–1 scale)."
        ),
        "good_range": "> 0.7 strong; > 0.5 acceptable",
        "citation": "Jumper et al., Nature 2021 (AlphaFold2)",
    },
    "refolding_rmsd": {
        "label": "Refolding RMSD (Å)",
        # DO NOT NAME AN ENGINE HERE. This entry is global and is stacked after
        # the per-tool legend into ONE tooltip (components/candidate_table.html),
        # and WHICH predictor does the refold is a per-tool fact. It said
        # "refolded independently by AlphaFold2"; boltzgen — today the only tool
        # that emits this column (shared/result_columns.py) — refolds with its
        # own model, so the assembled tooltip read "BoltzGen's refold ... refolded
        # independently by AlphaFold2", four words apart. Same shape as the ipTM
        # entry below: the glossary says what the metric IS, the per-tool legend
        # says who computed it and against what.
        "definition": (
            "Backbone RMSD between the designed binder and the same sequence "
            "refolded from scratch. Low values confirm the binder is "
            "self-consistent — it will fold to the intended backbone."
        ),
        "good_range": "< 1.5 Å; < 1.0 Å excellent",
        # THE CUTOFFS ABOVE ARE OURS, and the citation is not their source.
        # candidate_table.html renders good_range and citation adjacent, which
        # in every OTHER entry here does mean the cited paper states the bar;
        # this one is the exception. Published numbers for the same idea are
        # all looser or from a different pipeline: BoltzGen's paper filters at
        # 2.5 Å, its CLI ships --refolding_rmsd_threshold with a 3.0 example,
        # and BindCraft's default filters use 3.5 Å for the binder predicted
        # in bound vs unbound form. (RFdiffusion's published filters do quote
        # a 1.0 Å binder r.m.s.d., but for its own AF2 pipeline, not a refold
        # of this shape.) So do not "correct" 1.5/1.0 toward whatever number
        # the cited paper happens to use.
        #
        # THE NUMBERS THAT ACTUALLY GATE THE UI ARE NOT THESE. good_range is a
        # display string; the pass/excellent verdict comes from
        # shared/score_legends.py ("boltzgen", "refolding_rmsd"), which carries
        # a pointer back here. Change one and you must change the other, or the
        # tooltip states two different bars in one sentence.
        #
        # This read "Bennett et al., Nat Commun 2023 (BindCraft)", wrong twice
        # over: BindCraft is Pacesa et al. (Nature 646, 483-492, 2025), and
        # Bennett et al. 2023 filters af2_complex_rmsd < 5 Å on the COMPLEX,
        # not a monomer refold.
        #
        # NO ENGINE IN THE PARENTHETICAL, per the rule at the top of this
        # entry: it read "(BoltzGen)", which is the same global-entry-naming-a-
        # per-tool-fact mistake the definition was just cleaned of, and it also
        # begged the question of whether BoltzGen or the Boltz-2 it invokes at
        # the refold step is "the model that does the refold". The per-tool
        # legend already says whose refold it is.
        "citation": "Stark et al., bioRxiv 2025.",
    },
    "RMSD": {
        "label": "RMSD (Å)",
        "definition": (
            "Root Mean Square Deviation of Cα atoms between the designed binder "
            "and a reference scaffold or template."
        ),
        "good_range": "Context-dependent; lower is closer to the input scaffold",
        "citation": "",
    },
    "shape_complementarity": {
        "label": "Shape complementarity (SC)",
        "definition": (
            "Lawrence & Colman shape complementarity index. Measures geometric "
            "fit between the binder and target at the interface surface (0–1 scale)."
        ),
        "good_range": "> 0.65 good; > 0.75 excellent (antibody–antigen avg ~0.64)",
        "citation": "Lawrence & Colman, J Mol Biol 1993",
    },
    # Was "SAP", labelled "SAP score", defined as Spatial Aggregation
    # Propensity and cited to Chennamsetty et al., PNAS 2009. BindCraft
    # computes none of that; what it reports is the fraction below, and
    # the bindcraft legend in shared/score_legends.py carries the full
    # account. The citation is empty rather than repointed: this is a
    # quantity BindCraft defines in its own code, not one a paper named,
    # and a plausible-looking substitute would be the same error again.
    #
    # ``good_range`` is dropped for the same reason the legend carries no
    # ``good``. The header tooltip stacks this Range onto the legend text
    # only while the tool's legend states a bar, so with none stated the
    # 0.35 filter is said once, in the legend, where it is true.
    "surface_hydrophobicity": {
        "label": "Surface hydrophobicity",
        "definition": (
            "Fraction of the designed binder's own solvent-accessible surface "
            "contributed by apolar and aromatic residues, measured on the "
            "binder alone. A proxy for aggregation risk, not a SAP score."
        ),
        "good_range": "",
        "citation": "",
    },
    # Replaces a "filter_status" entry that defined the WORD a pipeline
    # stamped. No word is stored now; this column is computed when the page
    # renders. See the block comment in shared/score_legends.py.
    "against_bar": {
        "label": "vs. quality bar",
        "definition": (
            "How this design's own measurements compare to the bar for its "
            "tool, computed when this page loaded rather than when the run "
            "finished. A design that falls short names the measurement and "
            "the bar it fell short of. 'Not measured' means at least one leg "
            "of the bar was never recorded for this design, which is not a "
            "failure; the commonest cause is a job rebuilt from records "
            "streamed mid-run, which cannot contain a metric the run produces "
            "at the end. 'Not usable' is a different thing: the pipeline wrote "
            "a stand-in rather than a reading, so the column is not empty but "
            "its value is not a measurement either. Smoke-test rows say that "
            "too, their scores being fabricated. The bars are the "
            "per-column 'good' values in shared/score_legends.py, the same "
            "numbers the column tooltips quote, and a value exactly ON a bar "
            "counts as meeting it."
        ),
        "good_range": "meets the bar on every leg",
        "citation": "",
    },
    "n_hotspot_contacts": {
        "label": "Hotspot hits",
        "definition": (
            "Number of user-requested antigen hotspot residues that the "
            "binder contacts in the predicted complex (any heavy atom "
            "within 5 Å). Boltz-2 cofold validation only."
        ),
        "good_range": "> 4 out of 7 typical for strict-pass designs",
        "citation": "",
    },
    "epitope_contacts": {
        "label": "Epitope contacts",
        "definition": (
            "Number of the epitope residues you requested that the "
            "designed antibody contacts in the predicted complex (any "
            "heavy atom within 5 Å). IgGM antibody design only."
        ),
        "good_range": "higher is better; more epitope engagement",
        "citation": "",
    },
    # esmfold2-design's scFv gate leg (score_legends.MODE_GATE_COLUMNS).
    # ADDED BECAUSE THE LEG NEEDS A NAME A SENTENCE CAN HOLD: without an
    # entry here score_legends.label_and_unit falls back to the raw key, and
    # a shortfall reads "CDR_iPTM_proxy 0.42, below 0.5" on the panel that
    # offers a sequence for synthesis.
    #
    # NOT AN ipTM, despite the name, and the definition says so because this
    # entry is stacked into the same tooltip as the per-tool legend
    # (components/candidate_table.html). It is a pair-ENTROPY statistic over
    # the distogram, restricted to CDR-to-target pairs
    # (tools/esmfold2_design/run_pipeline.py::_classify cites upstream's
    # "Algorithm 15 Distogram ipTM Proxy"), so a reader who applies the ipTM
    # scale they know from every other tool here is applying the wrong one.
    "CDR_iPTM_proxy": {
        "label": "CDR distogram proxy",
        "definition": (
            "How certain the ESMFold2 critic is about where it places an "
            "antibody's CDRs against the target: the pair entropy of the "
            "distogram over CDR-to-target pairs, on a 0-1 scale. A "
            "confidence in the CDR placement, not in the interface itself."
        ),
        "good_range": "0.50 or more (esmfold2-design scFv runs)",
        "citation": "",
    },
    # Proteina's declared primary metric (shared/result_columns.py). Added for
    # the combined target table, whose Score cell prints the primary metric's
    # LABEL beside its value, so a metric with no glossary entry would render
    # its raw key.
    #
    # The definition names both variants deliberately. This is NOT one quantity:
    # tools/proteina/run_pipeline.py::_SCORE_COLUMNS, verified there against the
    # P-2 and P-3 canary reward CSVs, records that the protein_binder reward
    # comes from the AF2 refold and equals -i_pAE, while the ligand_binder
    # reward comes from the RF3 fold. Describing it as a single score would be
    # wrong, and it is why shared/ranking.py keys its cohorts on (tool, preset)
    # rather than on tool alone: two proteina runs at different presets must
    # never be ranked against each other.
    # ADDED BECAUSE A TEMPLATE WAS STATING A THRESHOLD THIS FILE DID NOT HOLD.
    # components/about_panel.html renders a general "what good looks like"
    # legend on all 14 tool pages, and its recovery entry read "well
    # calibrated above roughly 0.4 on diverse folds" — a number with no
    # source, four entries below the ipTM one that had just been converted to
    # a glossary read. The number itself is right and was already sourced
    # elsewhere: shared/score_legends.py ("mpnn", "recovery") sets good=0.4
    # and excellent=0.6, and words them "Above 0.4 is a usable design; above
    # 0.6 is excellent". ``good_range`` below says that and nothing more —
    # "well calibrated ... on diverse folds" was an unsourced embellishment on
    # top of a sourced number.
    "recovery": {
        "label": "Sequence recovery",
        "definition": (
            "Fraction of the native residues a sequence-design model puts "
            "back when it redesigns a known sequence onto its own backbone. "
            "Higher means the model reproduces what nature chose more often."
        ),
        "good_range": "> 0.4 usable; > 0.6 excellent",
        "citation": "Dauparas et al., Science 2022 (ProteinMPNN)",
    },
    "total_reward": {
        "label": "Reward",
        "definition": (
            "Proteina's composite design reward. What it measures depends on "
            "the preset: for protein binders it is the negated AF2 interface "
            "pAE (so a value of -6 means an i_pAE of 6 Å), and for ligand "
            "binders it is derived from the RF3 fold instead. Comparable "
            "within one preset, not across two."
        ),
        "good_range": "higher is better, within a single preset",
        "citation": "",
    },
    "selectivity_iptm_delta": {
        "label": "Selectivity ΔipTM",
        "definition": (
            "On-target ipTM minus counter-target ipTM in Mosaic contrastive "
            "negative design. Positive values indicate stronger predicted "
            "binding to the intended target than to the paralog counter-target."
        ),
        "good_range": "higher positive values indicate stronger selectivity",
        "citation": "Boyd & Guns, Escalante Bio, 2026 (Mosaic)",
    },
    "counter_ipTM": {
        "label": "Counter ipTM",
        "definition": (
            "Predicted interface pTM of the designed binder against the "
            "counter-target paralog in Mosaic contrastive mode (0 to 1 scale). "
            "Lower values indicate weaker predicted off-target binding."
        ),
        "good_range": "lower is better for selectivity",
        "citation": "Boyd & Guns, Escalante Bio, 2026 (Mosaic)",
    },
    "counter_i_pae": {
        "label": "Counter i_pAE (Å)",
        "definition": (
            "Mean binder-to-counter-target interface PAE in angstroms in "
            "Mosaic contrastive mode. Higher values indicate lower off-target "
            "complex confidence."
        ),
        "good_range": "higher is better for off-target rejection",
        "citation": "Boyd & Guns, Escalante Bio, 2026 (Mosaic)",
    },
    "complex_pLDDT": {
        "label": "Complex pLDDT",
        "definition": (
            "Mean per-residue pLDDT across the full binder and target complex "
            "on a 0 to 100 scale."
        ),
        "good_range": "90 or more very high confidence; 70 to 90 confident",
        "citation": "Jumper et al., Nature 2021 (AlphaFold2)",
    },
    "bt_pae": {
        "label": "Binder to Target pAE (Å)",
        "definition": (
            "Mean predicted aligned error (Å) of target residues aligned on "
            "the binder frame."
        ),
        "good_range": "lower is better",
        "citation": "Boyd & Guns, Escalante Bio, 2026 (Mosaic)",
    },
    "tb_pae": {
        "label": "Target to Binder pAE (Å)",
        "definition": (
            "Mean predicted aligned error (Å) of binder residues aligned on "
            "the target frame."
        ),
        "good_range": "lower is better",
        "citation": "Boyd & Guns, Escalante Bio, 2026 (Mosaic)",
    },
}

# Display format per metric (Python format spec applied to the float value).
# "str" means no numeric conversion — render as-is.
_FORMAT: dict[str, str] = {
    "ipTM": ".3f",
    "pLDDT": ".1f",
    "pAE": ".2f",
    "ipAE": ".2f",
    "i_pAE": ".2f",
    "pTM": ".3f",
    "refolding_rmsd": ".2f",
    "RMSD": ".2f",
    "shape_complementarity": ".3f",
    "surface_hydrophobicity": ".2f",
    "against_bar": "str",
    "n_hotspot_contacts": ".0f",
    "epitope_contacts": ".0f",
    # A 0-1 fraction. The ".3f" default printed a third digit ProteinMPNN's
    # own FASTA header does not carry.
    "recovery": ".2f",
    # Two decimals, matching ipAE: under the protein_binder preset this IS an
    # interface pAE in Angstrom, negated. Without an entry it fell to the ".3f"
    # default and printed a third digit the underlying number does not carry.
    "total_reward": ".2f",
    # esmfold2-design's minibinder gate leg. ".2f" because that is what
    # components/candidate_table.html renders it at in single-tool mode (it is
    # in none of that macro's ".3f"/".1f"/".0f" lists, so it falls to the
    # ".2f" default), and score_legends compares at the format declared HERE:
    # without this the verdict beside a cell reading "5.67" asserted
    # "pI 5.669".
    #
    # STILL NO "iPTM_proxy" ENTRY. That column is the MINIBINDER proxy and it
    # gates nothing, carries no legend, and reaches neither reader of this
    # map: format_metric_value renders only the MULTI-tool table, which has
    # no esmfold2-design entry in shared/result_columns, and shown_value is
    # only called for gate legs. A format for a key nothing formats is dead
    # weight with a justification attached, which is worse than no entry.
    "pI": ".2f",
    # esmfold2-design's scFv gate leg, at ipTM's three decimals rather than
    # the two a 0-1 confidence would otherwise take here.
    #
    # THIS STRING IS WHAT JUDGES THE LEG, not just what prints it:
    # score_legends.shown_value (shared/score_legends.py::shown_value) rounds the
    # reading to this format before comparing it to the bar, and _reading
    # (shared/score_legends.py::_reading) writes the verdict sentence at it. So
    # the format sets the width of the window where judge() says "meets" and
    # run_pipeline._classify (raw ">= 0.50",
    # tools/esmfold2_design/run_pipeline.py::_classify) says "drop".
    #
    # At ".2f" that window ran from just above 0.4950 to 0.50, and the share
    # card prints the raw value at three decimals unconditionally
    # (blueprints/jobs.py::_top_score_for_share), so a design inside it
    # published the clause "CDR distogram proxy 0.495" under wording
    # asserting it cleared 0.50. Measured by setting this entry to ".2f" and
    # driving blueprints.jobs._top_score_for_share: raw 0.4951 published that
    # clause, raw 0.4950 published nothing. At ".3f" the window starts at
    # 0.4996 (0.4995 is judged below) and the card prints "0.500" -- the
    # number it judged. templates/components/candidate_table.html lists this
    # column with ipTM in its ``%.3f`` branch for the same reason, so the
    # cell, the verdict beside it and the card all show three decimals.
    # test_a_gate_leg_renders_at_the_precision_the_share_card_prints pins it.
    "CDR_iPTM_proxy": ".3f",
    "selectivity_iptm_delta": "+.3f",
    "counter_ipTM": ".3f",
    "counter_i_pae": ".2f",
    "complex_pLDDT": ".1f",
    "bt_pae": ".2f",
    "tb_pae": ".2f",
}


def get(metric_key: str) -> dict:
    """Return the glossary entry for ``metric_key``, or a generic fallback."""
    return GLOSSARY.get(
        metric_key,
        {
            "label": metric_key,
            "definition": "No definition available for this metric.",
            "good_range": "—",
            "citation": "",
        },
    )


def format_value(metric_key: str, raw) -> str:
    """Format ``raw`` for display using the metric's defined precision.

    Returns '—' for None/missing. Never raises.
    """
    if raw is None:
        return "—"
    fmt = _FORMAT.get(metric_key, ".3f")
    if fmt == "str":
        return str(raw) if raw else "—"
    try:
        val = float(raw)
        formatted = format(val, fmt)
        if formatted.startswith(("-", "+")):
            try:
                if float(formatted) == 0.0:
                    return formatted[1:]
            except ValueError:
                pass
        return formatted
    except (TypeError, ValueError):
        return str(raw) if raw is not None else "—"


# ── pLDDT lives on two scales in this codebase ───────────────────────
#
# Every column key under which a pLDDT is stored. Used by
# components/candidate_table.html to decide which cells to normalise.
# ``iplddt`` variants are here too: they are the same quantity measured
# at an interface, on the same scale as their sibling.
PLDDT_COLUMNS = frozenset({
    "pLDDT", "plddt",
    "mean_pLDDT", "mean_plddt", "plddt_mean",
    "af2_plddt",
    "complex_pLDDT", "complex_plddt",
    "iplddt", "complex_iplddt",
})


def plddt_on_100(raw):
    """Return a pLDDT on the 0-100 scale this site renders everything on.

    The scale is NOT knowable from the tool. esmfold and proteina store
    0-1; af2, colabfold and pxdesign store 0-100; boltz2 stores 0-1 and
    its template scaled it inline; and opendde stores whichever of four
    upstream keys its scorer happened to write, so the SAME adapter
    yields either. A per-tool table would be wrong for opendde on its
    first run.

    It IS knowable from the value. pLDDT is a confidence, and on the
    0-100 scale even a fully disordered residue lands around 20-40 --
    the disordered example on this site bottoms out at 21. A value at or
    below 1.0 is therefore the 0-1 form, not a structure with
    essentially no confidence anywhere.

    APPLY IT EXACTLY ONCE. It is NOT idempotent, and an earlier version
    of this docstring claimed it was. The claim holds for the values it
    was tested on and fails below 0.01, where scaling lands back inside
    the 0-1 window: 0.005 -> 0.5 -> 50.0. boltz2's template used to
    normalise and then hand the result to candidate_table, which
    normalised the ``pLDDT`` key again; that was harmless only because
    boltz2's real range is 0.91-0.97.

    What IS guaranteed is the property the callers actually need: one
    application to a value on EITHER scale yields 0-100. So a later
    pipeline fix that starts emitting 0-100 is safe, because that value
    passes through untouched.

    Negatives pass through untouched rather than being invented into
    something plausible -- they mean the payload is broken and that
    should stay visible. Anything unparseable, NaN included, returns
    None, and the CALLER must render that as a missing value: it is not
    a number and formatting it as one raises.
    """
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val != val:  # NaN
        return None
    if 0.0 <= val <= 1.0:
        return val * 100.0
    # Already on 0-100: hand back the ORIGINAL object, not the float()
    # copy. Callers that format ints and floats differently -- the
    # completion email and the share card's og:title both do
    # ``f"{v:.3f}" if isinstance(v, float) else f"{v}"`` -- turned a
    # stored int 88 into "88.000" purely because this coerced. Scale is
    # what this function changes; nothing else.
    return raw if isinstance(raw, (int, float)) else val
