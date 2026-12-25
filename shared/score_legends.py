"""Per-tool score legends for the candidate-table column headers.

Where ``shared.metric_glossary`` answers "what is this metric called and
where did it come from?", this module answers a narrower question with
sharper thresholds: "given THIS tool's outputs, what counts as a good
column value, and what counts as excellent?".

Lookup is keyed on ``(tool_slug, column_key)`` so the same metric label
can carry different thresholds across tools (e.g. ipTM means slightly
different things between a BindCraft AF2-IG re-score and a Boltz-2
calibrated cofold). When no tool-specific entry exists, the helper
returns ``None`` and the candidate_table macro falls back to the generic
``metric_glossary`` tooltip.

The macro reads ``score_legend_for(tool_slug, column)`` via a Jinja global
registered in ``app.py``; templates do not import this module directly.
That global is ``get_legend``, which folds case -- see there.
"""

from __future__ import annotations

import re

from datetime import datetime, timezone
from typing import NamedTuple, NotRequired, Optional, TypedDict

from shared import metric_glossary as _metric_glossary


class Legend(TypedDict):
    # OPTIONAL, because a legend is allowed to have no bar. Nothing renders
    # these — ``legend_text`` and ``email_caption`` read ``explanation`` and
    # ``caveat`` only — so they are the module's record of what the numbers
    # mean, and a wrong one sits inert until someone wires it up.
    #
    # boltzgen's ipTM omits them. It carried 0.7/0.8, which are the Boltz-2
    # COFOLD bars, against a number a generator confidence head produces from
    # its own output. On the audited 100-design replicate
    # `design_to_target_iptm` spans 0.084-0.583, 0/100 over 0.70. That is the
    # largest capture of THIS column on a multi-chain target; the peptide
    # trees below carry it too, on a single-chain one.
    #
    # CITE THAT, NOT THE FAMILIAR "460 designs, max 0.650". The 460 figure is
    # BoltzGen's bare `iptm`, averaged over EVERY chain pair, so on a
    # homodimer target it carries the target's own crystal interface;
    # boltzgen-workspace/aglyco-fc-vhh/modal_design.py records it as reading
    # "~2x high". Quoting it here would repeat, in the justification, the
    # exact wrong-quantity error this entry exists to correct.
    #
    # AND SCOPE THE CLAIM, do not universalise it. The same self-hosted
    # pipeline on peptide-anything reaches 0.777, with 16 of 36 designs over
    # 0.70 (boltzgen-workspace/mdm2-peptide). The HOSTED Boltz API clears 0.70
    # routinely, up to 0.983 — a different service, and the workspace does not
    # claim to know whether its `iptm` is the same quantity, so treat it as a
    # separate population rather than as a refutation.
    #
    # The bar comes off on the SCALE argument, which holds regardless of
    # reach: 0.70 is calibrated on a cofold, and the audited run's refold has
    # no target in it. A field named ``good`` holding a bar from a different
    # measurement is not a harmless copy, it is the same claim the
    # explanation was making, kept in data. Omit rather than invent a
    # replacement — no run here pairs this number against a cofold on the
    # same designs, so there is nothing to calibrate a bar from.
    good: NotRequired[float]
    excellent: NotRequired[float]
    direction: str  # "higher_is_better" or "lower_is_better"

    # ONE LINE. It is not only the column tooltip: shared/email.py puts it
    # verbatim into the job-completion email as ``top_score_caption``, which
    # templates/email/job_complete.html renders as a 13px line under a single
    # number. That template used to describe the whole slot as a "1-line
    # interpretation of the top score" and this comment repeated it; the slot
    # is one line about the metric PLUS, on a multi-chain job, the ``caveat``
    # below. It is ``explanation`` that is the one line, which is why the
    # tight ceiling is on this field. See ``caveat`` for what belongs
    # elsewhere, and tests/test_job_complete_email_caption.py, which bounds
    # this field AND the rendered caption, separately.
    explanation: str

    # Optional, and NOT part of the one line. A note that is true of a stored
    # result rather than of the metric — "an older run recorded this
    # differently". Every view that renders whatever a job SAVED needs it:
    # components/candidate_table.html via ``legend_text``, and the
    # job-completion email via ``email_caption``.
    #
    # THE EMAIL IS NOT EXEMPT, AND THE COMMENT THAT SAID IT WAS COST A ROUND.
    # It read "the completion email does not, and cannot: it is sent by
    # shared/jobs.complete_job at the terminal transition, so its number always
    # comes from the container running now". complete_job is not only the
    # webhook's caller. THREE paths finalize a job — and send this mail — about
    # a result the app read back out of storage long after the run:
    # shared/jobs.timeout_stuck_job (via shared/job_recovery, which rebuilds
    # result.candidates from a Storage listing), the inline poll in
    # blueprints/jobs.job_status (fires whenever the user next opens the page),
    # and scripts/finalize_stuck_job.py (an operator, days later). All three
    # were driven with the transport captured; each mailed
    # "the binder-to-target interface", uncaveated, for a job submitted before
    # the deploy that made that true.
    #
    # What is real is the LENGTH: ``explanation`` is a one-line slot every
    # legend shares, and an era note long enough to overrun that line would
    # be wrong in it on every legend that does not need one. So the split
    # stays and the email opts in per job — see ``email_caption``.
    caveat: NotRequired[str]

    # WHEN does ``caveat`` apply -- as an instant, for a caveat whose
    # antecedent is a DATE rather than a chain count.
    #
    # BoltzGen's caveat opens "On a multi-chain target ...", so the condition a
    # consumer must evaluate is the job's chain count, and ``caveat_applies``
    # falls back to that when this key is absent.
    #
    # RFdiffusion's opens "Runs before the September 2026 container update",
    # which is a different antecedent on a different axis, and the container
    # fix is deployed -- so a run happening NOW is not affected. An earlier
    # draft of this field was a bool (``caveat_always``) that simply skipped
    # the question, and three reviewers independently called it the same
    # defect the chain gate exists to prevent: every future RFdiffusion
    # customer mailed 400 characters whose premise is false for their run,
    # which is the "a caveat shown to everyone is a caveat nobody reads" rule
    # this repo pins at tests/test_multichain_iptm_notice.py.
    #
    # An ISO-8601 instant rather than a bool, because the antecedent IS a date
    # and a consumer holding ``job.created_at`` can evaluate it exactly. A
    # consumer that has no date over-warns rather than under-warns; see
    # ``caveat_applies``.
    caveat_before: NotRequired[str]


# The instant the fixed RFdiffusion pipeline could first serve a run HERE.
#
# THERE ARE TWO RFDIFFUSION IMAGES IN THE SIBLING REPO AND THEY SHIP THE
# PIPELINE DIFFERENTLY. Getting the wrong one is not a careless mistake -- the
# first version of this constant made it, and the reasoning it used is TRUE of
# the other image:
#
#   * docker/rfdiffusion/Dockerfile      -> `COPY run_pipeline.py` at line 69.
#     Built and pushed by .github/workflows/docker-rfdiffusion.yml to
#     ghcr.io/leowan7/kendrew-rfdiffusion, and pulled by RUNPOD pods
#     (llm-proteinDesigner/backend/config.py, `runpod_image_rfdiffusion`).
#     For that path the pipeline really does ship inside the image, so the
#     image build IS the boundary.
#   * docker/rfdiffusion/Dockerfile.modal -> `FROM runpod/base:0.6.2-cuda11.8.0`
#     under a header stating "No COPY run_pipeline.py". The pipeline is added
#     separately by infrastructure/modal/rfdiffusion_app.py, as
#     ``Image.from_dockerfile(...).add_local_file("docker/rfdiffusion/
#     run_pipeline.py", "/opt/run_pipeline.py", copy=True)`` -- copied into a
#     new image layer at `modal deploy` time, keyed on the file's content.
#
# TOOLS-HUB CALLS THE MODAL APP (gpu/modal_client.py; tool_jobs rows carry a
# modal_function_call_id and no RunPod field), so the second is the one that
# dates a change for THIS repo, and the registry push does not.
#
# WHERE THE NUMBER COMES FROM, so it can be re-derived rather than trusted:
# llm-proteinDesigner Actions run 33895498649 ("Deploy Modal apps", commit
# e976f32), its "Deploy rfdiffusion to main" job. The log reads "Created mount
# docker/rfdiffusion/run_pipeline.py" then "App deployed in 1.534s" at
# 16:30:43Z; that job's own completed_at is 16:30:46Z, which is the value
# below -- the later of the two, so the boundary cannot land before the deploy
# had finished. ("Job" there is a GitHub Actions job. Everywhere else in this
# file a job is a tool_jobs row.)
#
# IT IS COMPARED AGAINST ``created_at``, NOT ``started_at``, AND THAT IS A
# CHOICE. Both are on the row (migrations/0005_tool_jobs.sql; shared/jobs.py)
# and both reach every surface that calls this. ``started_at`` is strictly
# closer to the truth, since what ran a job is whatever was deployed when it
# EXECUTED. ``created_at`` is used because ``created_at <= started_at`` always,
# so it can only ever warn a run that did not need it -- never miss one that
# did -- and it is the field the completion email already prints. As of
# 2026-09-04 no rfdiffusion job straddles the boundary (zero rows with
# created_at < boundary <= started_at), so the two agree on live data.
#
# IT IS STILL A PROXY, for the reason the first version gave and which survives
# the correction: a job row records no container SHA (checked -- nothing in
# this repo reads, writes or requires such a field), so a date is the only
# handle available.
RFDIFFUSION_SCORE_ERA_BOUNDARY = "2026-09-04T16:30:46Z"

# Every AF2-derived RFdiffusion score from before llm-proteinDesigner#23 is a
# constant, not a measurement -- so it goes on all three of that tool's scored
# columns, defined ONCE here rather than pasted three times.
#
# WHAT CHANGED. #23 (squash-merged as e976f32 on that repo's master) changed
# THREE things about what a run stores, and an earlier draft of this comment
# said "two" and was corrected in review:
#
#   * The AF2 re-score passed ``--msa-mode single_sequence`` for the WHOLE
#     complex. That is right for the de novo binder, which has no homologs to
#     align, and wrong for the natural target, which has thousands. Measured on
#     job 7349a7bc (4ZQK chain A, 8 designs): the target chain came back at
#     pLDDT 38.7 and 16.4 A RMSD from its own crystal structure, and the
#     designed binder out-scored it. ipTM, pLDDT and i_pAE are all read off
#     that complex, so all three describe a target AF2 rebuilt wrongly.
#   * ``pLDDT`` CHANGED WHAT IT MEANS. It is now the mean over the BINDER
#     residues; before #23 it was the whole-complex mean, which that container
#     now reports separately as ``complex_pLDDT``. So the pLDDT legend's own
#     explanation -- "AF2 confidence on the designed binder" -- is false for
#     every pre-boundary row, and the old value was additionally dragged down
#     by the misfolded target it averaged over.
#   * ``denoiser.noise_scale_ca`` / ``noise_scale_frame`` were left at the
#     stock 1.0 instead of the 0 the binder recipe calls for, so the backbones
#     themselves differ from what the tool now produces.
#
# WHY THE ORDERING IS NAMED TOO, and leaving it out was a shipped half-measure
# here twice before (components/multichain_iptm_notice.html; the BoltzGen
# caveat below, which names it): rfdiffusion RANKS on ipTM
# (shared/result_columns.py), pre-boundary ipTM sat in a 0.06-0.13 band, and
# aggregate_target_candidates / aggregate_campaign_candidates sort then
# truncate at limit=300 -- so that near-constant decides which designs are
# visible at all. Disclaiming the values while the order silently persists is
# the exact shape this repo has already paid for.
#
# WHERE THIS RENDERS, and why it is not the only surface. A legend caveat
# reaches a column tooltip and the completion email. That is the right home
# for the POOLED TARGET PAGE, where a pre-boundary row sits beside a
# post-boundary one and shared/target_results.py tags rows with no date:
# neither _STANDALONE_COLUMNS nor _CHILD_COLUMNS selects created_at, so no
# per-row gate is available there and the ungated tooltip is what is left.
#
# It is NOT enough on a JOB or CAMPAIGN page, and an earlier draft of this
# comment generalised the pooled page's limitation to every surface and
# concluded "no banner". Those pages DO carry a date (job.created_at,
# campaign.created_at), the amber banner shape already exists, and the job
# page's own summary line tells a reader in body text that "the pipeline ran
# cleanly" while every number under it is void. A hover tooltip does not
# answer that. Hence components/score_era_notice.html, gated on the date.
#
# WHY ALL THREE COLUMNS RATHER THAN THE RANKING KEY ALONE. GATE_COLUMNS
# ["rfdiffusion"] is exactly ("ipTM", "pLDDT", "i_pAE"): those three ARE the
# conjunction ``judge`` evaluates into the verdict #216 renders, so a reader
# who checks only the column that carries the warning would still be handed a
# verdict derived from two that do not. The verdict CELL carries it too, for
# the same reason -- see components/candidate_table.html.
#
# ("rfdiffusion", "RMSD") is deliberately left uncaveated, and the evidence
# for that was wrong the first time it was written here. ``parse_af2_scores``
# in that container returns ipTM, pLDDT and i_pAE, plus ``complex_pLDDT`` on
# the branch that splits the binder out; ``filter_status`` is stamped onto the
# dict by its CALLERS rather than returned. What matters for RMSD survives the
# correction: the key appears nowhere in that container, so the legend renders
# nowhere and a caveat on it would be dead text.
_RFDIFFUSION_SCORE_ERA_CAVEAT = (
    "Runs before the September 2026 container update scored each design "
    "against a target AlphaFold had rebuilt without an MSA, so their "
    "ipTM, pLDDT and i_pAE describe that broken complex rather than the "
    "design; pLDDT there is a whole-complex mean, not the binder's. "
    "Designs are ordered on ipTM, so an older run's ordering is "
    "indicative only."
)


# (tool_slug, column_key) -> Legend.
# The column_key matches the score key in candidate.scores[...] (the same
# keys the candidate_table macro iterates over). Numeric thresholds are
# chosen to be defensible across the major papers, not aspirational.
SCORE_LEGENDS: dict[tuple[str, str], Legend] = {
    # ── ProteinMPNN (sequence design) ─────────────────────────────────
    ("mpnn", "recovery"): {
        "good": 0.4,
        "excellent": 0.6,
        "direction": "higher_is_better",
        "explanation": (
            "Recovery is the fraction of native residues recovered. "
            "Above 0.4 is a usable design; above 0.6 is excellent."
        ),
    },
    ("mpnn", "score"): {
        "good": 1.2,
        "excellent": 1.0,
        "direction": "lower_is_better",
        "explanation": (
            "MPNN negative log likelihood per residue. Lower means the "
            "designed sequence is more confident on the input backbone. "
            "Below 1.2 is usable; below 1.0 is excellent."
        ),
    },

    # ── AlphaFold2 (single-prediction fold) ───────────────────────────
    # THE pLDDT KEY BELOW IS SPELLED AS THE RESULTS PAGE SPELLS IT, and
    # so are colabfold's and esmfold's. Their containers store
    # ``mean_plddt``, which ``get_legend``'s case fold still reaches.
    # A consequence worth knowing before these three are wired into any
    # surface that names the column ``pLDDT`` -- the spelling
    # ``_COLUMN_ALIASES`` is keyed on: ``pLDDT`` folds to ``plddt``, not
    # to ``mean_plddt``, and will NOT resolve here. Nothing passes it to
    # these three today from the sources a results page draws COLUMNS from
    # -- the per-tool template, ``columns_for``, ``primary_metric_for`` --
    # which tests/test_score_legend_lookup.py checks. ON A RESULTS PAGE a
    # gate column is the other way a name reaches this function, and
    # tests/test_derived_verdicts.py guards that one. (components/
    # about_panel.html and help/tool_guide.html also call in, off a results
    # page, and each passes a literal ``ipTM``.)
    ("af2", "mean_pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT is AF2 confidence. Above 80 is confidently folded; "
            "above 90 is high confidence."
        ),
    },
    ("af2", "ptm"): {
        "good": 0.7,
        "excellent": 0.8,
        "direction": "higher_is_better",
        "explanation": (
            "pTM is global fold confidence. Above 0.7 is a credible "
            "model; above 0.8 is strong."
        ),
    },
    ("af2", "iptm"): {
        "good": 0.6,
        "excellent": 0.75,
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM predicts complex confidence. Above 0.6 is a "
            "plausible interface; above 0.75 is strong."
        ),
    },

    # ── ColabFold and ESMFold reuse AF2-style pLDDT scale ────────────
    ("colabfold", "mean_pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT is AF2 confidence. Above 80 is confidently folded; "
            "above 90 is high confidence."
        ),
    },
    ("colabfold", "ptm"): {
        "good": 0.7,
        "excellent": 0.8,
        "direction": "higher_is_better",
        "explanation": (
            "pTM is global fold confidence. Above 0.7 is a credible "
            "model; above 0.8 is strong."
        ),
    },
    ("colabfold", "iptm"): {
        "good": 0.6,
        "excellent": 0.75,
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM predicts complex confidence. Above 0.6 is a "
            "plausible interface; above 0.75 is strong."
        ),
    },
    ("esmfold", "mean_pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT is ESMFold confidence (AF2 scale). Above 80 is "
            "confidently folded; above 90 is high confidence."
        ),
    },

    # ── RFdiffusion (backbone diffusion + MPNN + AF2 multimer rescore)
    ("rfdiffusion", "ipTM"): {
        "good": 0.65,
        "excellent": 0.75,
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM from the AF2 multimer re-score. 0.65 or more "
            "is a credible binder; 0.75 or more is strong."
        ),
        "caveat": _RFDIFFUSION_SCORE_ERA_CAVEAT,
        "caveat_before": RFDIFFUSION_SCORE_ERA_BOUNDARY,
    },
    ("rfdiffusion", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT is AF2 confidence on the designed binder. 80 or more "
            "is confidently folded; 90 or more is high confidence."
        ),
        "caveat": _RFDIFFUSION_SCORE_ERA_CAVEAT,
        "caveat_before": RFDIFFUSION_SCORE_ERA_BOUNDARY,
    },
    ("rfdiffusion", "i_pAE"): {
        "good": 10.0,
        "excellent": 6.0,
        "direction": "lower_is_better",
        "explanation": (
            "Interface pAE is AF2's expected positional error across "
            "the binder-target interface. 10 angstroms or less passes; "
            "6 or less is strong."
        ),
        "caveat": _RFDIFFUSION_SCORE_ERA_CAVEAT,
        "caveat_before": RFDIFFUSION_SCORE_ERA_BOUNDARY,
    },
    ("rfdiffusion", "RMSD"): {
        "good": 1.5,
        "excellent": 1.0,
        "direction": "lower_is_better",
        "explanation": (
            "RMSD against the design target. Below 1.5 angstroms is "
            "good agreement; below 1.0 is excellent."
        ),
    },

    # ── BindCraft (free hallucination + AF2-IG filters) ──────────────
    ("bindcraft", "ipTM"): {
        "good": 0.75,
        "excellent": 0.85,
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM predicts binding likelihood. Above 0.75 is "
            "a credible binder; above 0.85 is a strong candidate."
        ),
    },
    ("bindcraft", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT is AF2 confidence on the designed binder. Above 80 "
            "is confidently folded; above 90 is high confidence."
        ),
    },
    ("bindcraft", "RMSD"): {
        "good": 1.5,
        "excellent": 1.0,
        "direction": "lower_is_better",
        "explanation": (
            "Refolding RMSD against the designed backbone. Below 1.5 "
            "angstroms is good agreement; below 1.0 is excellent."
        ),
    },
    ("bindcraft", "shape_complementarity"): {
        "good": 0.65,
        "excellent": 0.75,
        "direction": "higher_is_better",
        "explanation": (
            "Shape complementarity at the interface. Above 0.65 is "
            "antibody-grade fit; above 0.75 is excellent."
        ),
    },
    # THIS COLUMN WAS CALLED "SAP" AND IT IS NOT SAP. BindCraft computes no
    # Spatial Aggregation Propensity anywhere: the image installs
    # FreeBindCraft with --no-pyrosetta (llm-proteinDesigner's
    # docker/bindcraft/Dockerfile.modal) and neither scoring path has a SAP
    # term. Both write an apolar/aromatic share of the binder on 0-1 under
    # ``surface_hydrophobicity``, and the two are NOT the same quantity -- an
    # AREA fraction on the free path that ships (hydrophobic-residue SASA /
    # binder monomer SASA, FreeBindCraft's functions/pr_alternative_utils.py)
    # and a surface-RESIDUE-COUNT fraction on the PyRosetta path
    # (FreeBindCraft's functions/pyrosetta_utils.py). Same name, same range,
    # neither one SAP. The container's _METRIC_MAP USED TO map
    # Average_Surface_Hydrophobicity onto the key "SAP", so a 0-1 fraction
    # arrived under a name whose bars were 10 and 5 and read
    # better-than-excellent by construction: 0.29 against a bar of 5. It now
    # maps onto surface_hydrophobicity, and says why in its own comment
    # (``_METRIC_MAP`` in llm-proteinDesigner
    # docker/bindcraft/run_pipeline.py). Results stored before that change
    # still carry the old key, which is why this legend keeps reading it.
    #
    # THOSE BARS ARE NOT CHENNAMSETTY'S. This repo's old glossary entry
    # attributed "< 5 favourable; > 10 developability concern" to Chennamsetty
    # PNAS 2009. That paper introduces SAP as a per-atom value mapped onto a
    # structure; it is not the source of a 5/10 split, and nothing here cites
    # it for one now. Describing the removed bars by the paper's name would
    # repeat the misattribution inside the note correcting it.
    #
    # NO ``good`` AND NO ``excellent``, and not because the real bar is
    # unknown. It is 0.35 (settings_filters/default_filters.json,
    # Average_Surface_Hydrophobicity, higher=false). A pilot applies that file
    # and candidates are globbed from Accepted/ only, so a pilot row has
    # already passed it -- upstream's own 101 accepted PD-L1 designs top out
    # at 0.34. A bar the delivered values cannot fail is the defect this entry
    # exists to remove, not a repair of it.
    #
    # WHICH IS WHY THE EXPLANATION DESCRIBES THE FILTER AND NOT THIS TABLE.
    # 0.35 is upstream's default filter value; this legend renders on every
    # bindcraft page there will ever be. "Every design here is already under
    # that", the first draft's wording, promises the rows on screen instead.
    #
    # ``i_pAE`` is in this tool's payload (0.26, 0.27 on the worked example)
    # and deliberately has NO legend. It is a normalised interface pAE on 0-1
    # whose own filter bar is 0.35, NOT the angstrom quantity rfdiffusion and
    # rfantibody judge at 10/6. It also holds its key only by dict insertion
    # order -- _METRIC_MAP lists Average_Binder_pAE, an intra-binder value,
    # first and lets later entries win -- so a FreeBindCraft that stopped
    # writing Average_i_pAE would substitute a different quantity silently.
    # Copying an angstrom legend onto it is this same defect again;
    # tests/test_worked_examples.py::TestABarAndItsValuesShareAScale fails
    # the moment anyone does.
    ("bindcraft", "surface_hydrophobicity"): {
        "direction": "lower_is_better",
        "explanation": (
            "Share of the binder's own surface that is hydrophobic. "
            "BindCraft's standard filters reject anything above 0.35."
        ),
    },

    # ── RFantibody (antibody binder design) ──────────────────────────
    ("rfantibody", "ipAE"): {
        "good": 10.0,
        "excellent": 6.0,
        "direction": "lower_is_better",
        "explanation": (
            "Interaction pAE (binder-target). 10 angstroms or less is "
            "the RFantibody pass bar; 6 or less is strong."
        ),
    },
    ("rfantibody", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "Predicted local confidence on the designed antibody. "
            "80 or more is confidently folded; 90 or more is high confidence."
        ),
    },
    ("rfantibody", "pAE"): {
        "good": 5.0,
        "excellent": 3.0,
        "direction": "lower_is_better",
        "explanation": (
            "Global predicted aligned error. 5 angstroms or less is "
            "good complex geometry; 3 or less is excellent."
        ),
    },

    # ── PXDesign (backbone hallucination + AF2-IG re-score) ──────────
    ("pxdesign", "ipTM"): {
        "good": 0.75,
        "excellent": 0.85,
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM from AF2-IG re-scoring. 0.75 or more is a "
            "credible binder; 0.85 or more is strong."
        ),
    },
    ("pxdesign", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT is AF2 confidence on the designed binder. 80 or more "
            "is confidently folded; 90 or more is high confidence."
        ),
    },
    # NOT a gate leg, and the reason is worth the space. What pxdesign stores
    # under "pAE" is the INTERFACE PAE, not a global one: the container takes
    # the first key present from unscaled_i_pae, unscaled_ipae, unscaled_pae,
    # af2_unscaled_ipae, af2_unscaled_i_pae, af2_ipae, af2_pae, ipae, pae,
    # i_pae, mean_pae (llm-proteinDesigner/docker/pxdesign/run_pipeline.py,
    # parse_summary_csv), and
    # its own comment there says the af2_* forms are the [0,1] NORMALISED
    # shape. So one column arrives on two scales, and a 0-1 reading clears an
    # Angstrom bar unconditionally -- 0.42 would read as better than excellent.
    # A column that can be either scale cannot answer a single bar, and unlike
    # pLDDT no value-range test separates them: a 0.42 A interface PAE and a
    # 0.42 normalised one are both plausible readings.
    ("pxdesign", "pAE"): {
        "good": 5.0,
        "excellent": 3.0,
        "direction": "lower_is_better",
        "explanation": (
            "Global predicted aligned error. Below 5 angstroms is good "
            "complex geometry; below 3 is excellent."
        ),
    },

    # ── BoltzGen (all-atom binder generator + refold check) ──────────
    ("boltzgen", "ipTM"): {
        # NO ``good``/``excellent`` — see the Legend TypedDict. They were 0.7
        # and 0.8, copied from the boltz2 cofold legend directly below, and
        # this number is not on that scale: 0.70 is a COFOLD bar and the
        # audited run's refold folds the binder alone, so it has no interface
        # to score. That is the argument, and it does not depend on reach.
        #
        # On reach, scoped and on THIS column: the audited n100 gives
        # `design_to_target_iptm` 0.084-0.583, 0/100 over 0.70. NOT a
        # property of the metric — peptide-anything reaches 0.777 on the same
        # pipeline, and the hosted Boltz API reaches 0.983. Do not pool them,
        # and do not reach for the older "460 designs, max 0.650": that is
        # the bare all-chain-pair `iptm`, contaminated by the target's own
        # interface (see the Legend TypedDict).
        #
        # For scale, the same campaign's designs re-scored on a real Boltz-2
        # cofold span 0.166-0.806 on `binder_to_target` (29 rows, 1 over
        # 0.70) — the per-chain-pair column feld1/13_boltz_cofold.py exists to
        # read, since X:A and X:B are binder-to-target pairs with, in its
        # words, "no target-internal contamination possible". It is the better
        # of those two pairs, so it sits ~0.03 above their mean; that is well
        # inside the gap to 0.70 and does not change the conclusion. Its
        # complex-wide `cofold_iptm` sibling reads 0.263-0.852 and is the
        # wrong column for the same reason the 460 figure is.
        # llm-proteinDesigner fix/boltzgen-unreachable-gate removes the
        # matching container-side gate leg for the same reason.
        "direction": "higher_is_better",
        # llm-proteinDesigner#18 (squash-merged as 311c29f; the Modal deploy
        # for that SHA is green) puts `design_to_target_iptm` first in
        # IPTM_KEYS, so the deployed container reports the binder-to-target
        # interface and this may finally say so.
        #
        # It carries the pre-deploy caveat because a results page renders
        # whatever the JOB STORED, and multi-chain runs from before the deploy
        # still hold the complex-wide value. THIS LEGEND IS WHERE THAT CAVEAT
        # LIVES NOW — see MULTICHAIN_IPTM_UNRELIABLE_TOOLS below for why it is
        # not the banner. The two move together: if boltzgen ever goes back
        # into that set, this text must stop calling the number
        # binder-to-target in the same commit, or the tooltip and the banner
        # directly above the same column contradict each other on one screen.
        #
        # BOTH HALVES OF THE BANNER'S CAVEAT HAVE TO BE HERE, and the first
        # attempt moved only one. The banner said, in bold, "these designs are
        # ALSO RANKED BY IT, so both the values and the ORDER of this table
        # should be treated as indicative only". Only the value half arrived,
        # and the words "rank" and "order" then appeared nowhere on a
        # pre-deploy boltzgen results page. boltzgen ranks on ipTM
        # (shared/result_columns.py), and the order is load-bearing rather than
        # cosmetic: aggregate_campaign_candidates / aggregate_target_candidates
        # sort and then truncate at limit=300, so past 300 candidates the ipTM
        # order decides which designs are visible at all. Saying the number may
        # be wrong while saying nothing about the order it produced is the
        # half-measure the banner existed to avoid.
        #
        # IT GOES IN ``caveat``, NOT IN ``explanation``, AND THE REASON IS
        # LENGTH AND SCOPE — NOT THAT THE EMAIL IS SAFE FROM IT. Written into
        # ``explanation`` it took the string from 161 characters (as it then
        # stood) to 496, shared/email.py hands ``explanation``
        # to the job-completion email, and every BoltzGen completion mail then
        # said "treat the order of the table as indicative" — in a message that
        # shows ONE number for ONE design and contains no table — including on
        # single-chain runs, because a legend keyed on (tool, column) cannot
        # see the chains. Those are two real defects: furniture the message
        # does not have, and a multi-chain note on a single-chain run.
        #
        # THE FIX FOR THEM WAS NOT "the email never shows a caveat", AND THAT
        # WRONG COMMENT IS WHAT ROUND 4 SHIPPED. It claimed the mail can only
        # describe a run that just finished, so the caveat's antecedent could
        # never hold there. False: shared/jobs.timeout_stuck_job,
        # blueprints/jobs.job_status's inline poll and
        # scripts/finalize_stuck_job.py all call complete_job with a result the
        # app read back out of Storage, and complete_job sends this mail. I
        # drove all three with the transport captured; each one mailed
        # "the binder-to-target interface" with no caveat about a job submitted
        # 2026-08-01. The email needs the caveat for exactly the same reason
        # the results page does.
        #
        # So the caveat is opt-in per job rather than absent: ``email_caption``
        # appends THIS ONE when that job's target names more than one chain,
        # which is the condition its own first clause states and which the
        # email — unlike the legend — can evaluate, because it has the job.
        # The gate belongs to the caveat, not to the function: a legend whose
        # caveat names an ERA instead of a chain count sets ``caveat_before``,
        # and ``caveat_applies`` reads that job's date. See the RFdiffusion
        # legends above.
        #
        # Truncating in the email instead was considered and rejected: every
        # other legend is "definition. threshold.", so "first sentence only"
        # would drop the actionable half from all 31 of them to fix one. So was
        # paraphrasing the caveat into a shorter email-only clause — that is a
        # second string saying the same thing, and every regression in this
        # area so far has been two copies of one claim drifting apart.
        "explanation": (
            "Interface pTM, the binder-to-target interface as BoltzGen's "
            "generator scores it. Not on the Boltz-2 cofold scale, so 0.7 "
            "does not apply. Rank on it, then re-fold a shortlist to confirm."
        ),
        # Deixis-free for the same reason the banner is
        # (components/multichain_iptm_notice.html): this renders in a column
        # header tooltip AND in a pooled per-row tooltip, and in the pooled
        # table the visible order is by percentile, not by this number.
        #
        # AND IT IS NOT CHAIN-GATED IN THE TABLE, deliberately, although the
        # EMAIL gates it (``email_caption``). The tooltip therefore shows on
        # single-chain BoltzGen tables too, where the antecedent is false —
        # over-warning, which this repo's own rule ("a caveat shown to everyone
        # is a caveat nobody reads") argues against. It stays because the gate
        # would have to come from a chain the table does not have. A job page
        # and a campaign page know the chain THEIR run used
        # (job.inputs / campaign.params), but the pooled target page — the one
        # view where a pre-deploy row sits beside a post-deploy one, and so the
        # one that most needs the caveat — has only ``target.target_chain``,
        # which is a default the launch form overrides per run
        # ("Overrides the target default for these runs only",
        # templates/targets/launch.html) and which shared/target_results.py
        # does not record per row. Gating on it would HIDE the caveat from rows
        # that need it, to remove hover-only noise from rows that do not. The
        # email has no such problem: it is about exactly one job and reads that
        # job's own inputs.
        "caveat": (
            "On a multi-chain target the binder-to-target reading holds "
            "for runs after the August 2026 container update; an older run "
            "stored a complex-wide value instead, inflated by the target's "
            "own chain-chain interface, and the stored result does not "
            "record which it is. Designs are ranked on this number, so for "
            "an older multi-chain run treat any ordering derived from it "
            "as indicative too."
        ),
    },
    # These two DO keep their bars, and the reason is the point of the split:
    # both are measured on BoltzGen's refold, which folds the binder on its
    # own. So each describes the binder and nothing else, which is the
    # quantity 80 and 1.5 A were calibrated on. Only ipTM lacked a reading of
    # its own kind — a fold with no target in it has no interface to score.
    ("boltzgen", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "pLDDT of the binder, refolded on its own from its designed "
            "sequence. 80 or more is confidently folded; 90 or more is "
            "high confidence."
        ),
    },
    ("boltzgen", "refolding_rmsd"): {
        # THESE TWO NUMBERS ARE OURS, not BoltzGen's -- its paper filters at
        # 2.5 A and its CLI example uses 3.0. The reasoning lives in
        # shared/metric_glossary.py under "refolding_rmsd"; this is the copy
        # that actually decides the pass/excellent verdict, so a maintainer
        # "correcting" them to the paper's number would never see that comment
        # from here. The two are stacked into ONE tooltip: change one without
        # the other and it reads "below 2.5 is self-consistent ... Range:
        # < 1.5 A" in a single sentence.
        "good": 1.5,
        "excellent": 1.0,
        "direction": "lower_is_better",
        "explanation": (
            "Backbone RMSD between the designed binder and BoltzGen's "
            "refold of its sequence. 1.5 angstroms or less is "
            "self-consistent; 1.0 or less is excellent."
        ),
    },

    # ── Boltz-2 (calibrated cofold validator) ────────────────────────
    ("boltz2", "ipTM"): {
        "good": 0.7,
        "excellent": 0.8,
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM from Boltz-2's calibrated confidence head. "
            "0.7 or more is a credible binder; 0.8 or more is strong."
        ),
    },
    ("boltz2", "pTM"): {
        "good": 0.7,
        "excellent": 0.8,
        "direction": "higher_is_better",
        "explanation": (
            "pTM is global complex confidence. Above 0.7 is a credible "
            "model; above 0.8 is strong."
        ),
    },
    ("boltz2", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "Complex pLDDT (rescaled to the AF2 0-100 range). 80 or "
            "more is confidently folded; 90 or more is high confidence."
        ),
    },
    ("boltz2", "n_hotspot_contacts"): {
        "good": 4,
        "excellent": 5,
        "direction": "higher_is_better",
        "explanation": (
            "Number of user-requested hotspots contacted by the binder. "
            "4 or more of 7 is the strict-pass bar; 5 or more is strong."
        ),
    },
    # ── ESMFold2-design (gradient design + critic re-score) ──────────
    # HYPHEN, NOT UNDERSCORE. The registered slug is "esmfold2-design"
    # (tools/esmfold2_design/__init__.py::adapter) even though the package
    # directory is esmfold2_design, and this entry shipped keyed on the
    # directory name. Nothing raised: an unknown tool simply has no legend and
    # no bar, so the feature was inert for this tool while its own test passed
    # over the dead key. shared/tool_meta.py's module docstring records the same
    # trap: a PILOT card that silently did not render.
    # tests/test_derived_verdicts.py now asserts every tool key here is in
    # tools.base._REGISTRY.
    #
    # A GATE LEG IN MINIBINDER MODE ONLY, via MODE_GATE_COLUMNS; it was a
    # tooltip and nothing else until then. esmfold2-design still declares no
    # entry in GATE_COLUMNS, so ``judge`` called without a preset reads no bar
    # here -- see the note above MODE_GATE_COLUMNS for why the bar is keyed on
    # the run's mode rather than on the tool alone.
    # The number is the pipeline's own STRICT_IPTM, raised there from 0.55 on
    # 2026-06-03 after three runs returned 0.83 / 0.83 / 0.95.
    ("esmfold2-design", "ipTM"): {
        "good": 0.75,
        "excellent": 0.85,
        "direction": "higher_is_better",
        # "0.75 OR MORE", not "above 0.75". _classify gates on ``>=`` and #241
        # corrected the same slip in meta.py and in the results template; this
        # copy was missed because it is English in a Python dict rather than
        # an HTML entity, so that commit's regex could not see it. It matters
        # more now than it did as a tooltip: this column is a gate leg in
        # minibinder mode, and judge() is inclusive at exactly 0.75.
        "explanation": (
            "Interface pTM from the ESMFold2 critic re-score. 0.75 or more "
            "is a credible designed interface; 0.85 or more is strong."
        ),
    },
    # The other half of the minibinder bar, and the reason an ipTM-only bar
    # was refused here: on job 2b917b54 the HIGHEST-ipTM design (0.956) is a
    # 158 aa poly-Leu/Arg run at pI 11.95 that the pipeline drops. A bar that
    # cannot see pI prints "meets" on the one design the page tells you not
    # to order.
    #
    # NULL BY CONSTRUCTION IN SCFV MODE (run_pipeline.py writes
    # ``"pI": None if is_antibody``), which is exactly why this leg is scoped
    # to one mode: as a plain GATE_COLUMNS entry it would leave every antibody
    # design permanently unjudged.
    #
    # BOUNDARY: the pipeline gates on ``pi < STRICT_PI`` (strict), and ``judge``
    # compares ``<= good`` for a lower-is-better column, so the two disagree at
    # the bar -- this reads "meets" where _classify reads "drop".
    #
    # IT IS A WINDOW, NOT A POINT, and calling it "exactly pI 6.00 and nowhere
    # else" was wrong. ``judge`` compares ``shown_value``, the DISPLAYED
    # number, and this column displays at ".2f" -- so EVERY reading that is at
    # or above 6.0 and still renders "6.00" meets the bar here while the
    # pipeline drops it. The ipTM leg has the same window at ".3f". No numeric
    # interval is written down for it on purpose: where the rounding turns
    # over is a float-representation detail, and a literal would pin trivia.
    # That is inherent to comparing what the page shows (see ``shown_value``
    # for why it must), and it errs toward "meets" on a design the pipeline
    # dropped, which is the direction that matters here.
    #
    # THE DIVERGENCE IS VISIBLE BETWEEN TWO WEB PAGES, not only against the
    # container: the tool's own results template applies ``_pi < 6.0``, so a
    # design stored at pI 6.000 is "rejected" there and "Meets pI 6 and
    # ipTM 0.75" on /jobs/compare. The cause is the OPERATOR above, not the
    # rounding -- at exactly 6.000 the raw and displayed values are the same
    # number and the two still disagree. (An earlier draft here blamed
    # raw-vs-displayed, which is a second, wider effect, not this one.)
    # Reconciling them is a decision about the results template, which #241's
    # tests pin, and it is NOT made here.
    #
    # The bar stays the legend's ``good`` by decision (see the note above
    # GATE_COLUMNS); 5.99 would invent precision the pipeline does not have.
    # Pinned at both edges by tests/test_jobs_compare_headline.py -- NOT by
    # test_derived_verdicts.py, whose drift check compares the two NUMBERS
    # (6.0 == STRICT_PI) and structurally cannot see an operator difference.
    #
    # THE WORDING BELOW IS ALSO A TOOLTIP ON THE TOOL'S OWN RESULTS PAGE
    # (components/candidate_table.html renders every legend that way), and
    # that page's panel prose states the bar as "pI < 6". So "6 or less" and
    # "pI < 6" sit on one screen. Both are accurate about their own side --
    # the tooltip describes what judge() does, the prose what _classify does
    # -- and the inclusive wording here is required by the prose guard in
    # tests/test_derived_verdicts.py, which exists because a strict word
    # beside an inclusive comparison is the worse error. Noted rather than
    # reconciled: reconciling means changing the results template's operator,
    # which is #241's territory.
    ("esmfold2-design", "pI"): {
        "good": 6.0,
        "direction": "lower_is_better",
        # ONE LINE, and kept under the corpus's existing peak (185, boltzgen
        # ipTM) on purpose: this field is the completion email's whole caption
        # slot, bounded by _SLOT_LIMIT in
        # tests/test_job_complete_email_caption.py. Staying under the peak
        # means this entry cannot be the one that re-dates that ceiling's
        # justification -- which, separately, already cites a stale figure.
        # "6 OR LESS", NOT "BELOW 6". judge counts a value exactly on the bar
        # as meeting it, and test_derived_verdicts' prose guard forbids strict
        # wording on a gate leg for exactly that reason. The first draft of
        # this line read "Below 6" -- the same defect this very commit fixed
        # by hand in the ipTM legend above -- and shipped only because that
        # guard was keyed on GATE_COLUMNS and could not see a mode-scoped leg.
        # It iterates ALL_GATE_LEGS now.
        "explanation": (
            "Isoelectric point of the designed binder. 6 or less is what "
            "downstream display needs; a high-pI design is usually an "
            "insoluble, non-specific scaffold."
        ),
    },
    # ("esmfold2-design", "CDR_iPTM_proxy") IS THE scFv HALF OF THAT BAR, and
    # it exists because the COLUMN was split, not because this map learned
    # about modes. An ("esmfold2-design", "iPTM_proxy") entry and an scFv gate
    # leg were added here once, removed in review, and are now back under a
    # different column name; the reason for each step is worth keeping,
    # because the wrong half of it is the tempting one to repeat.
    #
    # WHY THE OLD COLUMN COULD NOT CARRY A LEGEND. Until 2026-09-14 the
    # pipeline emitted both proxies under one key, ``iPTM_proxy``: the
    # CDR-restricted one on scFv runs and the all-pairs one on minibinder
    # runs. This map is keyed on (tool, column) with no mode in it, and
    # ``score_legends_for(tool)`` hands the whole set out mode-blind to two
    # readers -- components/candidate_table.html, which renders ``legend_text``
    # as that column's tooltip, and shared/email.py::_top_candidate_summary,
    # which picks the first scored column that HAS a legend. So one
    # explanation string had to be true of two different quantities. It could
    # not be; the column therefore carried no legend; and a gate leg with no
    # legend is answered ``unmeasured`` by :func:`judge` (its ``legend is
    # None`` branch). A bar may be mode-scoped. A legend may not.
    #
    # WHAT CHANGED IS THE PAYLOAD, NOT THIS FILE'S KEYING.
    # tools/esmfold2_design/run_pipeline.py picks the KEY by mode
    # (``"CDR_iPTM_proxy" if is_antibody else "iPTM_proxy"``), so each name
    # holds exactly one quantity on every row that has it and the sentence
    # below is about the CDR quantity alone. It is displayed only where that
    # quantity is: templates/tools/esmfold2_design_results.html lists this
    # column in its antibody branch only, and on a minibinder run the key is
    # absent from ``scores`` entirely, which is also what keeps it out of
    # _top_candidate_summary's chooser on those runs.
    #
    # THE BAR IS THE PIPELINE'S OWN STRICT_CDR_IPTM_PROXY, mirrored into
    # tests/test_derived_verdicts.py::CONTAINER_GATES the same way every other
    # leg is -- which closes the gap the note above MODE_GATE_COLUMNS used to
    # record as a gap. NO ``excellent`` BAND: the 8-seed PD-L1 calibration
    # sweep in run_pipeline.py's module TODO has not run, so there is no
    # second band to state. ``good`` invents nothing either -- it is the
    # number _classify has gated antibody designs on since the mode existed.
    ("esmfold2-design", "CDR_iPTM_proxy"): {
        "good": 0.50,
        "direction": "higher_is_better",
        # "0.50 OR MORE", not "above 0.50": _classify gates on ``>=`` and
        # judge() is inclusive at exactly the bar. Same slip #241 fixed
        # elsewhere; written correctly here the first time.
        "explanation": (
            "Distogram ipTM proxy over CDR-to-target pairs from the ESMFold2 "
            "critic: how sure the model is about where it puts the CDRs. "
            "0.50 or more is the antibody bar. Not a second reading of ipTM, "
            "which scores the interface."
        ),
    },

    # ── Proteina (guided diffusion + AF2 or RF3 reward) ──────────────
    #
    # ONE ENTRY FOR FIVE COLUMNS, AND THE FOUR OMISSIONS ARE THE POINT.
    # proteina DOES reach the completion mail's caption chooser --
    # ``shared/email.py::_top_candidate_summary`` admits it because it stores a
    # ranked ``candidates[]`` -- so with no legend at all that mail printed a
    # bare number under a blank caption. The fix is one column, not five.
    #
    # THREE OF THE FIVE CARRY A DIFFERENT QUANTITY PER PRESET, and this map is
    # keyed on (tool, column) with no preset in it. That is the wall the
    # esmfold2-design note above records ``iPTM_proxy`` hitting before its
    # column was split, and it states the rule this rests on: a bar may be
    # mode-scoped, a legend may not. The way out taken there was to split
    # the upstream column so each name carries one quantity. proteina has
    # not done that: ``_SCORE_COLUMNS`` in tools/proteina/run_pipeline.py
    # maps each display key onto whichever upstream column exists, and the
    # variants write different ones:
    #
    #   * ``total_reward`` is recorded as ``-i_pae`` on protein_binder and as
    #     an RF3-derived reward on ligand_binder -- inherited from the
    #     ``_SCORE_COLUMNS`` header in tools/proteina/run_pipeline.py, not
    #     re-derived here. What IS pinned is the consequence: the two fixtures
    #     in tests/test_proteina_smoke.py::TestRewardParse do not even share a
    #     SIGN -- -0.45 in ``test_parse_and_rank``, +0.87 in
    #     ``test_ligand_columns_map`` -- and shared/result_columns.py sorts
    #     both ``desc`` under the one key. Its SCALE is open on top of that:
    #     the glossary entry named below illustrates the protein reading as
    #     "-6 means an i_pAE of 6 A", while every value in the one captured
    #     shard committed here (tools/proteina/example/result.json, 64
    #     designs) lies between -0.96 and -0.18. A one-line slot cannot state
    #     a scale this file cannot settle.
    #   * ``af2_iptm`` is AF2's ``af2folding_i_ptm_log`` on protein_binder and
    #     RF3's ``rf3folding_ipTM``, against a SMALL MOLECULE, on
    #     ligand_binder. Its multi-chain reading is separately open -- see the
    #     note above MULTICHAIN_IPTM_UNRELIABLE_TOOLS, which leaves proteina
    #     out and says why.
    #   * ``af2_plddt`` reads ``af2folding_plddt_log`` on protein_binder; its
    #     ligand source ``rf3folding_plddt`` is marked UNVERIFIED in
    #     ``_SCORE_COLUMNS`` itself. It is also the column whose polarity was
    #     inverted once already -- ``_SCORE_COLUMNS`` records that it read the
    #     AfDesign LOSS term -- and tools/proteina/meta.py's own
    #     ``how_to_read_it`` tells the customer to read ``binder_scrmsd``
    #     before trusting it.
    #
    # All three scoring presets are selectable on the form (``presets=`` in
    # tools/proteina/__init__.py), so the split is live, not latent.
    # ONLY ``total_reward`` HAS ANYWHERE TO FALL BACK TO, and an earlier draft
    # of this note said all three did. shared/metric_glossary.py carries an
    # entry for it that STATES the split, in the room a glossary has and a
    # one-line slot does not. ``af2_iptm`` and ``af2_plddt`` are in neither
    # map, so nothing sources a tooltip for their column heads: the head in
    # candidate_table.html reads exactly those two. That is still right: the
    # alternative on offer is one sentence that is false under one of the two
    # presets.
    #
    # ``rf3_score`` is not preset-split -- it resolves on the RF3 variants
    # only -- and is omitted for want of a source: what
    # ``rf3folding_ranking_score`` aggregates has not been traced, and
    # the repo tracks no reward CSV at all -- TestRewardParse builds its own
    # inline and calls it synthetic -- so the only artifact naming it is
    # hand-written.
    #
    # NO ``good``/``excellent`` ON THE ONE ENTRY EITHER, for the reason the
    # Legend TypedDict gives. proteina declares no GATE_COLUMNS entry, so
    # nothing here judges a proteina design against a bar. The nearest thing
    # to one is ``REFOLD_CUT_A = 5.0`` in tools/proteina/export_campaign.py,
    # and -- unlike ``SELF_COPY_FRACTION`` in that same file, which carries a
    # measured justification -- it carries none at all; it is one export
    # script's filter. Promoting it would be the boltzgen ipTM mistake
    # exactly: a number from somewhere else, kept in a field named ``good``.
    #
    # WHAT THE ONE EXPLANATION RESTS ON. Two shipped, customer-facing sources
    # say the same thing: export_campaign.py's "## Filters" paragraph ("AF2 is
    # given the designed sequence alone and its prediction is compared to the
    # designed pose") and meta.py's ``how_to_read_it`` ("the generator's
    # backbone compared against an independent re-fold of its own sequence").
    # The fixture then discriminates between that reading and the obvious
    # alternative, an RMSD against the TARGET. In
    # tools/proteina/example/result.json the designs that refold past 30 A sit
    # at af2_iptm 0.0861 to 0.1543, against a 0.727 median for the rest --
    # measured over that file, whose ranges are a property of one captured
    # shard. meta.py identifies twelve of that signature as the generator
    # handing back verbatim stretches of the target's own sequence, quoting
    # "af2_iptm 0.086-0.098 and binder_scrmsd 32-44 A" for them. A verbatim
    # copy refolds into the TARGET's shape, so an RMSD measured against the
    # target would put exactly those rows near zero. They are the farthest
    # rows in the table instead, which is what a SELF-consistency RMSD does.
    #
    # A LIGAND RUN IS UNAFFECTED: ``test_ligand_columns_map`` asserts the
    # ligand header yields ``binder_scrmsd is None``, and the caption chooser
    # skips a non-numeric score.
    #
    # THIS BECOMES THE MAIL'S HEADLINE NUMBER, and that is deliberate rather
    # than incidental. The chooser takes the first scored column that HAS a
    # legend, in stored order, and Postgres orders jsonb keys by (length,
    # bytewise) -- which puts ``af2_iptm`` first and ``binder_scrmsd`` last.
    # So registering this one and nothing else moves the mail off the column
    # this file has filed as open and onto the one the tool's own page tells
    # the customer to read first. The explanation says what the number is NOT
    # for the same reason: standing alone under a headline, a refold distance
    # would read as a claim about binding.
    ("proteina", "binder_scrmsd"): {
        "direction": "lower_is_better",
        "explanation": (
            "Self-consistency RMSD in angstroms: how far an AlphaFold2 "
            "refold of the design's sequence alone lands from the backbone "
            "the generator drew. A shape check, not evidence that it binds."
        ),
    },

    ("iggm", "epitope_contacts"): {
        "good": 3,
        "excellent": 5,
        "direction": "higher_is_better",
        "explanation": (
            "Number of your requested epitope residues the designed "
            "antibody contacts. More engagement means the antibody is "
            "docking where you asked."
        ),
    },
    # ── Mosaic (differentiable Boltz-2 + SolubleMPNN minibinder design) ───
    # Unjudged in Release 1 (omitted from GATE_COLUMNS): scores come from the
    # same Boltz-2 model used during gradient optimization, so orthogonal
    # refolding is recommended before synthesis.
    ("mosaic", "ipTM"): {
        "direction": "higher_is_better",
        "explanation": (
            "On-target interface pTM from Mosaic's Boltz-2 prediction. "
            "Validate top candidates with an orthogonal fold predictor."
        ),
    },
    ("mosaic", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "Mean binder pLDDT on a 0 to 100 scale from Mosaic's Boltz-2 "
            "prediction. 80 or more is confidently folded; 90 or more is "
            "high confidence."
        ),
    },
    ("mosaic", "i_pae"): {
        "direction": "lower_is_better",
        "explanation": (
            "Mean binder-target interface PAE in angstroms from Mosaic's "
            "Boltz-2 complex prediction. Lower values indicate tighter geometry."
        ),
    },
    ("mosaic", "counter_ipTM"): {
        "direction": "lower_is_better",
        "explanation": (
            "Predicted interface pTM against the counter-target paralog. "
            "Lower values indicate weaker predicted off-target binding."
        ),
    },
    ("mosaic", "counter_i_pae"): {
        "direction": "higher_is_better",
        "explanation": (
            "Mean interface PAE in angstroms against the counter-target "
            "paralog. Higher values indicate weaker predicted off-target geometry."
        ),
    },
    ("mosaic", "selectivity_iptm_delta"): {
        "direction": "higher_is_better",
        "explanation": (
            "Difference between on-target ipTM and counter-target ipTM "
            "in contrastive mode. Higher positive values indicate stronger "
            "predicted target selectivity."
        ),
    },
    # ── Germinal (epitope-targeted VHH design, Chai-1 cofold scoring) ─────
    # Omitted from GATE_COLUMNS: Germinal ships only candidates that already
    # passed its container filter cascade, and its Chai-1 interface thresholds
    # have not yet been calibrated on our hardware
    # (docs/scoping/GERMINAL-SCOPE-2026-12-16.md section 3A). ipTM and pAE stay
    # barless until calibration runs land; pLDDT carries the site-wide 80/90
    # confidence bands (matching mosaic above and TestTheGlobalPlddtBand).
    ("germinal", "ipTM"): {
        "direction": "higher_is_better",
        "explanation": (
            "Interface pTM from the Chai-1 complex prediction of the "
            "designed nanobody and target. Higher values indicate stronger "
            "predicted binding confidence."
        ),
    },
    ("germinal", "pLDDT"): {
        "good": 80,
        "excellent": 90,
        "direction": "higher_is_better",
        "explanation": (
            "Mean complex pLDDT on a 0 to 100 scale from the Chai-1 "
            "prediction. 80 or more is confidently folded; 90 or more is "
            "high confidence."
        ),
    },
    ("germinal", "pAE"): {
        "direction": "lower_is_better",
        "explanation": (
            "Mean predicted aligned error in angstroms across the Chai-1 "
            "complex prediction. Lower values indicate tighter predicted "
            "structural geometry."
        ),
    },
}


def get_legend(tool_slug: str, column_key: str) -> Optional[Legend]:
    """Return the legend for ``(tool_slug, column_key)`` or None.

    Exact match first, then case-insensitive, as #258 left it. The keys
    are each tool's OWN column spelling: af2 and colabfold register their
    interface score as ``iptm`` where other tools register ``ipTM``, so a
    caller naming the display column read those as having no legend.

    The case fold is all the results table needs, now that af2, colabfold
    and esmfold register their pLDDT legend as ``mean_pLDDT`` rather than
    ``plddt``. That is the spelling their pages pass, so THAT key
    satisfies the invariant above :data:`SCORE_LEGENDS`; the same two
    tools still register ``iptm``/``ptm`` against a displayed
    ``ipTM``/``pTM``, and those ride on this fold. The re-keyed legends
    also reach the ``mean_plddt`` their containers store, which differs
    from the new key by case alone.

    NOT ``_COLUMN_ALIASES``: that maps a column to the STORAGE spellings a
    result RECORD may carry, and deliberately folds ``complex_pLDDT`` into
    ``pLDDT``. A legend is per (tool, column); the note above that map
    warns against answering a bar with another column's READING, and the
    same reasoning applies to its legend.

    The first case-insensitive match in SCORE_LEGENDS order wins. That no
    tool declares two spellings of one column -- so that nothing is
    ambiguous today -- is pinned by tests/test_score_legend_lookup.py; a
    future one would resolve silently.
    """
    if not tool_slug or not column_key:
        return None
    hit = SCORE_LEGENDS.get((tool_slug, column_key))
    if hit is not None or not isinstance(column_key, str):
        return hit
    folded = column_key.lower()
    for (slug, column), legend in SCORE_LEGENDS.items():
        if slug == tool_slug and column.lower() == folded:
            return legend
    return None


def legend_text(legend: Optional[Legend]) -> str:
    """The whole legend, as a reader of a STORED results table needs it.

    ``explanation`` plus ``caveat``. Registered as a Jinja global in app.py
    and called from components/candidate_table.html in all three places a
    legend is shown — the column header's ``data-tooltip`` and ``title``, and
    the per-row Score cell in multi-tool mode — so a caveat cannot arrive on
    two surfaces out of three.

    The other consumer of a stored result is the job-completion email, and it
    calls ``email_caption`` rather than this, because it knows which job it is
    about and a table does not.
    """
    if not isinstance(legend, dict):
        return ""
    parts = [str(legend.get("explanation") or ""), str(legend.get("caveat") or "")]
    return " ".join(p for p in (part.strip() for part in parts) if p)


def names_multiple_chains(target_chain) -> bool:  # noqa: ANN001
    """Does this ``target_chain`` field name more than one distinct chain?

    Both separators are accepted and the value is de-duplicated, matching
    ``tools.base.parse_target_chains`` and every other consumer of the field:
    ``"A,B"`` and ``"A B"`` are two chains, ``"A,A"`` is one. Lives here rather
    than in ``tools.base`` so ``shared.email`` — which is sent from workers
    that have not imported the tool adapters — can ask the question without
    importing the registry.
    """
    if isinstance(target_chain, (list, tuple, set)):
        target_chain = ",".join(str(c) for c in target_chain)
    chains = [c for c in str(target_chain or "").replace(",", " ").split() if c]
    return len(set(chains)) > 1


def _as_instant(value) -> Optional[datetime]:  # noqa: ANN001
    """Parse an ISO-8601 instant, or ``None`` if it is not one.

    Returns ``None`` rather than raising, because every caller here treats an
    unreadable date as "I do not know when this ran" and over-warns. A naive
    value is read as UTC: Supabase hands these back with an offset, and the
    one shape that arrives without one is a hand-written test fixture.
    """
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def caveat_applies(legend: Optional[Legend], target_chain=None,  # noqa: ANN001
                   created_at=None) -> bool:  # noqa: ANN001
    """Does this legend's ``caveat`` hold for THIS job?

    ONE place decides, because the question is asked from three: the
    completion email, the era banner, and the tests that pin both. When it
    lived inline in ``email_caption`` the banner could not reuse it.

    A caveat states its own antecedent and this reads whichever one it states:

      * ``caveat_before`` -- a date. True when the job was created before that
        instant. This is RFdiffusion's shape.
      * otherwise -- the chain count, which is BoltzGen's shape ("On a
        multi-chain target ...").

    WHEN THE DATE IS UNKNOWN IT RETURNS TRUE, and that asymmetry is the whole
    design. A missing or unparseable ``created_at`` means the caller cannot
    tell which container ran, and the two errors are not equal: over-warning
    costs a sentence on a run that did not need it, under-warning lets a
    number that is not a measurement render as one. The pooled target page is
    exactly this case -- shared/target_results.py tags rows with no date -- so
    it gets the caveat on every RFdiffusion row rather than none.
    """
    if not isinstance(legend, dict):
        return False
    if not str(legend.get("caveat") or "").strip():
        return False
    before = legend.get("caveat_before")
    if before:
        moment = _as_instant(created_at)
        boundary = _as_instant(before)
        if moment is None or boundary is None:
            return True
        return moment < boundary
    return names_multiple_chains(target_chain)


def score_era_caveat(tool_slug: str, created_at=None) -> str:  # noqa: ANN001
    """The era caveat for one tool's run, or ``""`` when it does not apply.

    What components/score_era_notice.html renders, and what the verdict cell
    in components/candidate_table.html appends to its tooltip. Returns the
    SAME string the column tooltips and the completion email carry -- the
    banner exists to change where the sentence appears, not what it says, and
    a second wording would be two copies of one claim drifting apart.

    Returns ``""`` for a run after the boundary, which is what self-gates the
    banner: a template can call it unconditionally.
    """
    if not tool_slug:
        return ""
    for (slug, _col), legend in SCORE_LEGENDS.items():
        if slug != tool_slug or not legend.get("caveat_before"):
            continue
        if caveat_applies(legend, created_at=created_at):
            return str(legend.get("caveat") or "").strip()
        return ""
    return ""


def email_caption(legend: Optional[Legend], target_chain,  # noqa: ANN001
                  created_at=None) -> str:  # noqa: ANN001
    """The legend as the JOB-COMPLETION EMAIL needs it, for one job.

    ``explanation`` always; plus ``caveat`` when ``caveat_applies`` says this
    job meets the caveat's own antecedent -- the chain count for BoltzGen's,
    the creation date for RFdiffusion's.

    WHY THE EMAIL GETS THE CAVEAT AT ALL. The mail is not only sent about a run
    that just finished. ``shared/jobs.complete_job`` — which sends it — is
    called by ``timeout_stuck_job`` (whose ``shared/job_recovery`` rebuilds
    ``result.candidates`` from a Storage listing), by the inline poll in
    ``blueprints/jobs.job_status`` (whenever the user next opens the page), and
    by ``scripts/finalize_stuck_job.py`` (by hand, days later). All three were
    driven with the transport captured before this function existed, and all
    three mailed a pre-deploy BoltzGen result described as
    "the binder-to-target interface" with no caveat. A caveat is about what a
    STORED result may hold, and these mails are about stored results.

    WHY THERE IS A GATE AT ALL. BoltzGen's caveat opens "On a multi-chain
    target …", so on a single-chain run it is a conditional with a false
    antecedent: true, but noise — and a caveat shown to everyone is a caveat
    nobody reads (the rule this repo pins at
    tests/test_multichain_iptm_notice.py). The LEGEND cannot apply that gate,
    because it is keyed on ``(tool, column)`` and never sees a job; the email
    can, because ``job.inputs`` carries the chain the run was submitted with.
    That is the whole difference between the two consumers, and it is why this
    is a second function rather than an argument to ``legend_text``.

    WHY THE GATE IS NOT ALWAYS THE CHAIN GATE. A caveat states its own
    antecedent, and the chain count is only ONE antecedent a caveat can have.
    RFdiffusion's is a DATE — what changed was the container, so a run on the
    fixed image is simply not affected. Gating that on chain count would
    silently withhold it from every single-chain run; NOT gating it at all
    (the first draft of this change, and what three reviewers rejected) mails
    400 characters to every future customer about a defect their run does not
    have. This function asks ``caveat_applies`` instead, and the email is the
    consumer that can answer, because it holds the job: ``job.created_at`` is
    already printed in the same message.

    The alternative considered and rejected was widening the chain gate for
    everyone: that would put BoltzGen's multi-chain sentence into
    single-chain BoltzGen mail, which is the defect the gate was added to fix.

    The caveat is appended VERBATIM rather than paraphrased into something
    shorter. A shorter email-only wording is a second copy of one claim, and
    two copies drifting apart is what produced the last three defects here.
    """
    if not isinstance(legend, dict):
        return ""
    caption = str(legend.get("explanation") or "").strip()
    caveat = str(legend.get("caveat") or "").strip()
    if caveat and caveat_applies(legend, target_chain, created_at):
        caption = f"{caption} {caveat}".strip()
    return caption


def score_legends_for(tool_slug: str) -> dict[str, Legend]:
    """Return ``{column_key: Legend}`` for one tool. Empty dict on miss.

    No template reads this: ``candidate_table.html`` resolved its header
    legend here until it moved to ``score_legend_for`` (``get_legend``),
    which folds case where this exact-case comprehension cannot. In
    production the remaining caller is ``shared/email.py``; several test
    modules also call it and register it as a Jinja global.
    """
    if not tool_slug:
        return {}
    return {
        col: legend
        for (ts, col), legend in SCORE_LEGENDS.items()
        if ts == tool_slug
    }


# ---------------------------------------------------------------------------
# Multi-chain ipTM is not comparable
# ---------------------------------------------------------------------------
#
# ipTM is computed over the interfaces of the WHOLE COMPLEX, not the
# binder-to-target pair alone. On a single-chain target that is harmless — the
# only interface in the complex is the one you designed. On a multi-chain
# target it is not: the target's own chain-chain interface is large and well
# formed whatever the binder does, so it holds the number up almost
# independently of binder quality, and a mediocre binder can rank first
# carrying a plausible-looking score.
#
# DO NOT state the reduction more precisely than this repo can support. This
# comment used to open "a MAX over residues, not a mean", and four pipeline
# files here say the opposite in as many words — interface-pTM "averaged over
# EVERY chain pair" (tools/af2, tools/colabfold, tools/esmfold2_design and
# tools/proteina run_pipeline.py — named without line numbers on purpose; the
# proteina one was cited as :1787 and is now at :3688), all of them describing
# the incident where 460 boltzgen designs were scored on it. The conclusion above survives
# either reduction. The "~0.9 for a real crystal dimer" figure that travelled
# with the max does not, so it is gone from here and from the banner. The
# sibling repo states the mechanism in
# llm-proteinDesigner/docs/MULTI-CHAIN-TARGETS.md — there is no such file in
# THIS repo, and citing it unqualified sent readers looking for one.
#
# This matters more than a mis-rendered number because ipTM is still the
# RANKING key (shared/result_columns.py). It no longer decides pass anywhere:
# llm-proteinDesigner#22 dropped that leg in the container (master 5f60456),
# and GATE_COLUMNS["boltzgen"] leaves it out here, so the bar is pLDDT and
# refolding RMSD on both sides. Order is what is left to get wrong.
#
# BOLTZGEN IS OUT, AND THE RUNS THAT PREDATE THE FIX ARE WHY IT TOOK AN
# ARGUMENT. llm-proteinDesigner#18 (squash-merged as 311c29f, Modal deploy
# green) moves `design_to_target_iptm` to the front of IPTM_KEYS, so the
# deployed container reports the binder-to-target interface. For every
# boltzgen run from here on, the banner's central claim — that the number is
# computed over interfaces including the target's own chain-chain contact —
# is FALSE.
#
# The wrinkle is that a results page renders whatever the job STORED, and
# designs that ran before the deploy still carry the old complex-wide value.
# At least one pre-deploy multi-chain boltzgen run exists (the 4ZQK GPU
# verification). A blanket removal takes their caveat away.
#
# Neither way of telling the two apart exists here, and both were checked
# rather than assumed:
#
#   * NO PER-RECORD MARKER. tools-hub stores the container's result verbatim
#     and reads the number out of `scores["ipTM"]`; nothing in this repo
#     reads, writes or requires a key saying WHICH IPTM_KEYS entry produced
#     it. Grep `design_iptm` here and every hit is a comment. Gating on a key
#     we merely hope the new container emits is a guess about another repo's
#     output shape, which is exactly how design_iptm was lost in the first
#     place.
#   * NO TIMESTAMP AT THE SEAM THAT NEEDS IT — but say this precisely, because
#     an earlier version of this comment said "no usable timestamp" and that
#     is stronger than what was checked. Jobs and campaigns DO carry
#     created_at/completed_at. The pooled target page is one of the six call
#     sites and its candidates are tagged only with _source_tool /
#     _source_preset / _source_campaign_id / _source_job_id / _source_index /
#     _source_chunk (shared/target_results.py), so the row a legend renders
#     against has no date on it. That is a PROJECTION, not an absence: neither
#     _STANDALONE_COLUMNS ("id,tool,preset,status,inputs,result") nor
#     _CHILD_COLUMNS ("id,user_id,chunk_index,attempt,result") selects
#     created_at, and both would have to, plus a new _source_created_at tag,
#     plus a deploy boundary to compare it against. The cost is real and the
#     boundary is fuzzy — the container SHA a job ran under is not recorded
#     either, so a date is a proxy for the thing that actually changed — which
#     is why the answer below is still the right one. It is not right because
#     the data does not exist.
#
# So the choice is which error to make uniformly, and they are not symmetric.
# KEEPING boltzgen shows every future user a mechanism sentence that is untrue
# of their run — not an over-cautious warning but a wrong explanation of a
# correct number, on the one tool where the fix actually landed. DROPPING it
# leaves a shrinking set of historical runs without a BANNER.
#
# It is dropped, and the caveat moves to the boltzgen ipTM LEGEND above, which
# is the only surface that can state it per tool and per era without lying to
# anyone. That legend renders on the ipTM column of every boltzgen table, old
# and new: the header tooltip in single-tool mode, and per row resolved from
# that row's own tool in pooled mode (components/candidate_table.html) — which
# is also the one view where a pre-deploy design sits beside a post-deploy
# one. The banner cannot do that; it is handed a tool slug, not a run.
#
# This does not weaken the rule bindcraft is kept under below. That rule — a
# false positive costs a sentence — holds only while the sentence would be
# TRUE if the run happened. For post-deploy boltzgen it is not true, so the
# cost is not a sentence.
#
# rfdiffusion and pxdesign have no equivalent fix available: the per-pair
# value does not exist anywhere in their output and deriving it from the chain
# layout is a separate piece of work. For them this notice is the remedy, not
# a stopgap.
#
# bindcraft is included even though multi_chain_container_ready=False blocks
# it. When this set was written that block reached the tool-form path only,
# because POST /campaigns and POST /targets/<id>/launch funded and drove runs
# without calling preflight_for_tool. They still do not call it, but the
# capability half was since extracted into
# shared/pdb_preflight.py::multi_chain_refusal and wired into both
# (blueprints/campaigns.py::compute_campaign_create and
# blueprints/targets.py::_collect_launch_specs, reached from
# blueprints/targets.py::target_launch_submit), and it shares
# shared/pdb_preflight.py::_multi_chain_block with the submit gate — so all
# THREE of those routes refuse a two-chain bindcraft run today. Those three
# are the ones checked; the refold paths
# (blueprints/campaigns.py::compute_campaign_refold and
# blueprints/jobs.py::job_refold) were not, so read this as three routes
# closed and not as a claim about every surface.
# Membership is kept as belt-and-braces rather than as cover for a live
# hole: the notice is non-blocking, so a false positive costs a sentence and
# a false negative costs trust in a number.
#
# PROTEINA IS DELIBERATELY ABSENT, and it is the exclusion worth arguing,
# because proteina is the only tool that has actually run a multi-chain target
# on a GPU here. It does surface an interface score — ``af2_iptm``, resolved
# from ``rf3folding_ipTM`` first (tools/proteina/run_pipeline.py) — and that
# number is open to the same inflation as everyone else's. But it is NOT what
# proteina ranks on: its primary metric is ``total_reward``
# (shared/result_columns.py), which proteina defines as ``-i_pae``, an
# interface PAE. So the second half of this notice — "these designs are also
# ranked by it", the half that makes it worth interrupting the user for —
# would be FALSE on a proteina table. A caveat that overstates its own scope
# is precisely the failure this notice exists to avoid.
#
# Open, and deliberately NOT resolved here: proteina's ``af2_iptm`` COLUMN may
# still read high on a multi-chain target for the reasons above, and whether
# i_pae is itself computed over the right chain pair has not been traced. That
# needs its own copy and its own verification, not membership in this set.
# Filed, not fixed.
MULTICHAIN_IPTM_UNRELIABLE_TOOLS = frozenset(
    {"rfdiffusion", "pxdesign", "bindcraft"}
)


def multichain_iptm_unreliable(tools, target_chain: str) -> bool:
    """Should the results view warn that ipTM cannot be read at face value?

    True only when the target names more than one chain AND at least one tool
    in play ranks on a complex-wide ipTM. Registered as a Jinja global in
    ``app.py`` so the decision stays here, in Python, where it is testable —
    rather than as a string-splitting expression repeated across six templates.

    ``tools`` is a single slug on a job or campaign page, or an iterable of
    slugs on the pooled target page, where one table mixes several tools and
    the caveat applies if ANY of them is affected.

    Both chain separators are accepted, matching every other consumer of this
    field (``"A,B"`` and ``"A B"``); see ``tools.base.parse_target_chains``.
    """
    if not names_multiple_chains(target_chain):
        return False
    if not tools:
        return False
    if isinstance(tools, str):
        tools = [tools]
    return any(t in MULTICHAIN_IPTM_UNRELIABLE_TOOLS for t in tools)


# ---------------------------------------------------------------------------
# Derived quality — the bar is applied when a page RENDERS, never stored
# ---------------------------------------------------------------------------
#
# A measurement is true forever. A verdict is true only against a threshold,
# so every frozen copy of one silently becomes a lie the moment the threshold
# moves. Four production defects came out of the verdict layer and none out of
# the measurements:
#
#   1. BoltzGen labelled 65/65 candidates "below threshold" against an ipTM
#      bar of 0.70 its refold cannot reach. The container was fixed
#      (llm-proteinDesigner#22, master 5f60456); the 65 stored labels were not,
#      and could not be.
#   2. shared/job_recovery rebuilds a lost result from records streamed DURING
#      the run. Those carry filter_status but no refolding_rmsd, because the
#      refold happens at the end — a verdict written before one of the two
#      measurements it depends on exists, then frozen.
#   3. On BoltzGen's peptide protocol the refold metrics are never produced at
#      all, so the gate quietly fell through to other columns.
#   4. Two stored candidates carry refolding_rmsd exactly 0.00. That is a
#      placeholder, and it clears a "<= 1.5" bar.
#
# Deriving here makes all four impossible rather than fixed. 1 dies because no
# label is stored to go stale. 2 and 3 die because a gate column with NO
# measurement leaves the record UNJUDGED — "not enough measured to say" is
# itself a fact, and it is never a silent fall-through to whatever else
# happened to be present. 4 dies because a placeholder is declared as one and
# is read as absent.
#
# Nothing in shared/, blueprints/ or templates/ may read ``filter_status``
# for a VERDICT again; tests/test_derived_verdicts.py greps all three. The one
# carve-out is ``is_fabricated`` below, which reads the "stub (smoke)"
# PROVENANCE half of that same field.
#
# WHERE THE COUNTS COME FROM. 65, 50 and 2 are the figures in the change
# request that commissioned this work, not queries run from here; no code or
# test depends on them, and the mechanism argument stands without any of
# them. Treat them as reported, and re-derive before quoting them anywhere
# a reader would take them as measured.


# Columns whose conjunction decides whether one design meets this tool's bar.
#
# THIS IS AN EXPLICIT WHITELIST AND NOT "every column that has a legend",
# which was the first design and would have reproduced defect 1 above:
# boltzgen HAS an ipTM legend, and an all-legend conjunction silently
# reinstates the very leg llm-proteinDesigner#22 removed.
#
# A tool absent from this map has NO bar and every one of its designs is
# ``unjudged`` — that is the correct reading for bindcraft (ships only its own
# accepted designs), proteina and iggm (no gate), and opendde (co-folding has
# no pass/fail concept at all). Absent is not the same as failing.
#
# Every column named here must have a legend for the same tool, because the
# legend carries the bar. tests/test_derived_verdicts.py asserts that.
# WHERE THESE BARS DIFFER FROM THE CONTAINERS' OWN, and they differ on FIVE
# legs. The bar is the legend's ``good`` value by decision, so that a column's
# tooltip and the verdict in the cell beside it can never quote different
# numbers. That decision re-labels delivered work in both directions, and the
# full list is here rather than spread across the containers:
#
#   boltzgen     refolding RMSD   1.5   vs the container's RMSD_THRESHOLD 2.0
#   rfdiffusion  ipTM             0.65  vs its IPTM_THRESHOLD 0.70   (LOOSER)
#   rfantibody   pAE              5.0   vs its PAE_THRESHOLD 10.0
#   pxdesign     ipTM             0.75  vs its IPTM_THRESHOLD 0.70
#   boltz2       pLDDT            80    vs its STRICT_PLDDT 0.85, i.e. 85 on
#                                       the 0-100 scale this site renders
#                                       (LOOSER)
#
# Every other gate leg matches its container exactly. An earlier version of
# this comment said "four" and omitted the pxdesign line while asserting the
# list was complete -- on the tool that produces the most designs, and in the
# stricter direction, so a design its container passed at ipTM 0.72 reads as
# falling short with nothing saying why. tests/test_derived_verdicts.py now
# checks this list against the containers rather than trusting it.
#
# So a boltzgen design the container called "pass" at RMSD 1.8 now reads as
# falling short, and a boltz2 design it called soft_pass at pLDDT 82 now reads
# as meeting the bar. Neither is a bug; both are this decision. Changing a
# number here changes what every historical results page says, which is the
# property the whole design exists to have -- a correction reaches the old
# pages instead of being frozen out of them.
GATE_COLUMNS: dict[str, tuple[str, ...]] = {
    # ipTM is deliberately NOT a leg. BoltzGen refolds the design ALONE, so
    # its ipTM is not the cofold quantity 0.70 describes. See the IPTM_THRESHOLD
    # note in llm-proteinDesigner/docker/boltzgen/run_pipeline.py.
    "boltzgen": ("pLDDT", "refolding_rmsd"),
    "rfdiffusion": ("ipTM", "pLDDT", "i_pAE"),
    # pAE is deliberately absent, even though the container gates on it. The
    # column arrives on two scales (see the pxdesign pAE legend above) and a
    # 0-1 reading clears an Angstrom bar unconditionally. A leg that can
    # silently pass everything is worse than no leg.
    "pxdesign": ("ipTM", "pLDDT"),
    "rfantibody": ("pLDDT", "ipAE", "pAE"),
    "boltz2": ("ipTM", "pLDDT", "n_hotspot_contacts"),
    # esmfold2-design is ABSENT, and that is a decision rather than the
    # oversight it looks like. Its bar is genuinely mode-dependent: the
    # pipeline's own classifier judges an scFv on the CDR distogram proxy
    # AND ipTM, and a minibinder on ipTM AND pI < 6, since an undisplayable
    # scaffold is a drop however well it folds. Neither can join a uniform
    # conjunction. pI is null by construction in scFv mode, so a pI leg leaves
    # every antibody design permanently unjudged; the CDR proxy is absent by
    # construction on a minibinder run and would leave every minibinder design
    # unjudged in the same way; and picking between them from whichever columns
    # happen to be populated is defect 3 wearing a new name.
    #
    # An ipTM-only bar was tried and is worse than nothing here. This tool's
    # worked example exists to teach that its HIGHEST-ipTM design (0.956) was
    # rejected on pI 11.95, so an ipTM-only bar prints "meets" on the one
    # design the copy beside it tells you not to order.
    #
    # This note used to close "saying nothing is the honest answer until a
    # record carries its own mode". That conclusion is superseded and the
    # condition in it was never met: no record carries a mode even now. See
    # MODE_GATE_COLUMNS below, which keys the bar on the RUN's mode instead.
    #
    # THE UPGRADE PATH WAS TAKEN, one step short of what this note predicted:
    # see MODE_GATE_COLUMNS below. Every objection above is an objection to a
    # bar keyed on the TOOL, and all three survive intact; the bar is keyed on
    # (tool, mode) instead. The mode does not need stamping onto each record
    # and so does NOT rebuild the GPU images, because ``is_antibody`` is
    # already on every job result -- a fact about the run, which is the level
    # the mode belongs at anyway. This entry stays absent so that
    # ``tool_has_bar("esmfold2-design")`` is still False and every caller that
    # cannot supply a mode keeps reading no bar rather than the wrong one.
}


# The bar for a tool whose gate is a property of the RUN's mode, not of the
# tool. ``{tool: {mode: gate columns}}``, consulted only when a caller
# supplies the mode -- ``gate_columns(tool)`` with no preset returns empty for
# a tool keyed here, so a caller with no run in hand still reads no bar.
#
# THE CONSUMERS THIS COMMENT ONCE LISTED AS UNCHANGED NOW SUPPLY A MODE. It
# read "which is what keeps ``tool_has_bar`` and every unmoded consumer (the
# campaign counts, the target ranking table, shared/ranking) reading exactly
# what they read before this map existed". True when written, false now: the
# counts and the ranking table resolve the run's mode through
# :func:`resolve_mode` and pass it. ``tool_has_bar(tool)`` with no argument is
# still False, which is the property that sentence was really about.
#
# WHY NOT JUST PUT IT IN GATE_COLUMNS. Each of the three objections in the
# note above is an objection to a UNIFORM conjunction and none of them is an
# objection to this:
#
#   * pI is null by construction on an scFv run, so as a tool-wide leg it
#     leaves every antibody design permanently unjudged. Here it is a
#     minibinder leg and an scFv design is never measured against it.
#   * The proxy held a different quantity in each mode and had a defensible
#     bar in only one, so as a tool-wide leg it could carry no legend. That is
#     a fact about the COLUMN and it was fixed there: run_pipeline now names
#     the two proxies apart, and the scFv one is a leg below. As a tool-wide
#     leg it would still be wrong -- it is absent by construction on a
#     minibinder run. See SCORE_LEGENDS.
#   * Picking between them from whichever columns happen to be populated is
#     the original defect wearing a new name. Nothing here reads a populated
#     column: the mode comes from ``result_mode``, off ``is_antibody``.
#
# The legs are the pipeline's own _classify, and STRICT_IPTM, STRICT_PI and
# STRICT_CDR_IPTM_PROXY are each checked against these legends by
# tests/test_derived_verdicts.py the same way every GATE_COLUMNS leg is. The
# CDR constant was NOT mirrored there while the scFv mode had no entry here,
# which this note recorded as a gap in the drift guard; the entry below closes
# it.
# ORDER IS THE BAR'S READING ORDER. pI leads the minibinder gate because it is
# a hard gate in the pipeline, checked before the iPTM bands, and the CDR proxy
# leads the scFv one for the same reason -- so a shortfall sentence names what
# the pipeline decided first.
MODE_GATE_COLUMNS: dict[str, dict[str, tuple[str, ...]]] = {
    "esmfold2-design": {
        "minibinder": ("pI", "ipTM"),
        # "scfv" IS THE WHOLE CONJUNCTION _classify APPLIES TO AN ANTIBODY,
        # in its reading order: the CDR proxy is the antibody-side
        # precondition and run_pipeline._classify checks it first, a design
        # failing it being a drop at any ipTM.
        #
        # AN scFv ENTRY WAS REFUSED TWICE BEFORE AND BOTH REFUSALS WERE OF
        # SOMETHING ELSE. The first was an ``iPTM_proxy`` leg, withdrawn
        # because that column held a different quantity in each mode and could
        # therefore carry no legend. The second was ``("ipTM",)`` alone,
        # refused because a SUBSET of the gate can only err permissively --
        # print "meets" on a design the pipeline drops for a low proxy -- and
        # this is the panel that offers a sequence for synthesis. Neither
        # objection reaches this entry. The column split (see the
        # CDR_iPTM_proxy legend in SCORE_LEGENDS above) gives the CDR quantity
        # a name that means one thing and so a legend that can be true
        # wherever it renders, and with that leg present this is the full
        # conjunction rather than a subset of it.
        #
        # WHAT MADE "NO ENTRY" STOP BEING THE CONSERVATIVE ANSWER. While the
        # leg was withdrawn, a mode with no entry cost one surface: this
        # tool's own results page, which derives the tier itself. #266 then
        # wired ``resolve_mode`` into the others -- the share card
        # (blueprints/jobs.py::_top_score_for_share), /jobs/compare, the FASTA
        # export, the campaign and target counts
        # (shared/jobs.py::count_candidates_meeting_bar) and the target
        # ranking table (shared/target_results.py). For a mode with no entry
        # ``tool_has_bar`` is False there, and that function's no-bar branch
        # returns ``len(records)`` -- EVERY delivered design counted a keeper.
        # No entry became strictly more permissive than the ipTM-only entry
        # that was refused for being permissive, on a public share card.
        #
        # AS CALIBRATED AS THE PIPELINE IS AND NO MORE. Both numbers are
        # _classify's own; the 8-seed PD-L1 sweep named in run_pipeline.py's
        # module TODO still has not run. This entry does not settle what the
        # proxy bar should be. It stops six surfaces answering, with no bar, a
        # question the pipeline already answers.
        "scfv": ("CDR_iPTM_proxy", "ipTM"),
    },
}


def result_mode(result: object) -> Optional[str]:
    """Which of a moded tool's bars a JOB RESULT calls for, or None.

    Reads ``is_antibody``, which every esmfold2-design run stores on its
    summary. A fact about the run, recorded by the pipeline -- not an
    inference from which score columns came back populated, which is the
    defect the note above MODE_GATE_COLUMNS exists to refuse.

    Returns None rather than guessing when the flag is absent or is not a
    bool, so a caller falls back to the preset the way
    templates/tools/esmfold2_design_results.html already does
    (``output.get('is_antibody', preset == 'scfv')``). Both routes must agree:
    resolving from the preset FIRST reads the other way round from every other
    surface, because a job's stored preset can be the default string while the
    result records what the run actually did.

    Tolerates the legacy wrapped result shape (``result["output"]``), which is
    still on rows written before ``_interpret_pipeline_return`` unwrapped;
    ``shared.jobs.candidate_records`` normalises the candidate list for those
    rows, and the mode has to survive the same trip or a wrapped row gets its
    candidates read against no bar at all.
    """
    if not isinstance(result, dict):
        return None
    flag = result.get("is_antibody")
    if not isinstance(flag, bool):
        nested = result.get("output")
        flag = nested.get("is_antibody") if isinstance(nested, dict) else None
    if not isinstance(flag, bool):
        return None
    return "scfv" if flag else "minibinder"


def resolve_mode(
    tool: str, result: object, preset: Optional[str] = None
) -> Optional[str]:
    """The mode to judge one RUN under: the RESULT first, the preset second.

    THE ORDER IS THE WHOLE POINT and it is written down once, here, because
    every consumer needs it and reversing it is silent. A job's stored preset
    can be a default string while the result records what the run actually
    did, so ``result_mode`` leads and ``preset`` is the fallback -- the same
    order ``templates/tools/esmfold2_design_results.html`` resolves
    ``is_antibody`` in (``output.get('is_antibody', preset == 'scfv')``).
    ``blueprints/jobs.py::jobs_compare`` wrote it inline first; this is that
    expression with one guard added.

    THE GUARD: for a tool NOT in :data:`MODE_GATE_COLUMNS` this returns
    ``preset`` untouched and never reads the result at all. ``result_mode`` is
    tool-blind by design -- it reads an ``is_antibody`` key off any dict it is
    handed -- and one consumer uses the answer as a COHORT KEY
    (``shared.target_results._candidate_rows`` stamps it as
    ``_source_preset``, which ``shared.ranking.cohort_key_for`` reads). A tool
    that starts writing that key for its own reasons would split its own
    percentile denominator in half with nothing raising. Only esmfold2-design
    writes ``is_antibody`` today; the guard is what keeps that a fact about
    the present rather than a dependency.

    Passing the answer to a tool keyed in ``GATE_COLUMNS`` changes nothing
    either way -- ``gate_columns`` ignores ``preset`` for those -- so callers
    do not branch on the tool before calling this.
    """
    if (tool or "") not in MODE_GATE_COLUMNS:
        return preset
    return result_mode(result) or preset


# Values that are a placeholder rather than a measurement, per (tool, column).
# Defect 4: two stored BoltzGen candidates carry refolding_rmsd 0.00, which is
# a perfect self-consistency no refold produces and which clears the bar. Read
# as absent, so the record goes unjudged instead of passing on a stand-in.
IMPLAUSIBLE_VALUES: dict[tuple[str, str], frozenset[float]] = {
    # Two stored BoltzGen candidates carry a refolding RMSD of exactly 0.00 --
    # a perfect self-consistency no refold produces, and it clears a "<= 1.5"
    # bar. 99.0 is the same column's parse-failure default, which fails the bar
    # instead, and it was missed the first time round: the paragraph below
    # named three other tools and skipped the one this comment is about.
    ("boltzgen", "refolding_rmsd"): frozenset({0.0, 99.0}),
    ("boltzgen", "pLDDT"): frozenset({0.0}),

    # The container parsers' own fallbacks, read off their metric key lists.
    # EVERY GATING TOOL HAS THEM; an earlier version of this covered two of the
    # four and the commit message said so, which was wrong twice over.
    # boltzgen's metrics-CSV reader calls _safe_float(raw, 99.0) for the
    # refolding RMSD and _safe_float(raw, 0.0) for ipTM and pLDDT (it rescales
    # pLDDT to 0-100 itself, so 0.0 stays 0.0);
    # rfdiffusion's AF2 score reader returns iptm 0.0 / mean pLDDT 0.0 when the
    # JSON has no such key and i_pAE 99.0 when it has no PAE matrix;
    # pxdesign's parse_summary_csv calls _safe_float(..., 0.0) for every metric
    # but pAE, and 99.0 for pAE; rfantibody's declares (metric, keys, default)
    # triples with 0.0 for pLDDT/ipTM/pTM and 99.0 for pAE/ipAE. Those numbers
    # mean "the column was there and would not parse", and every one of them
    # falls on the FAILING side of its bar, so without this the page reports a
    # parse failure as a confident measured shortfall. Unmeasured is the true
    # answer. A real reading never lands on them: an ipTM or pLDDT of exactly
    # 0.0, or a PAE of exactly 99.0 Angstrom, is not a thing a model emits.
    ("rfdiffusion", "ipTM"): frozenset({0.0}),
    ("rfdiffusion", "pLDDT"): frozenset({0.0}),
    ("rfdiffusion", "i_pAE"): frozenset({99.0}),
    ("pxdesign", "ipTM"): frozenset({0.0}),
    ("pxdesign", "pLDDT"): frozenset({0.0}),
    ("rfantibody", "pLDDT"): frozenset({0.0}),
    ("rfantibody", "ipAE"): frozenset({99.0}),
    ("rfantibody", "pAE"): frozenset({99.0}),
}


# Storage spellings for a legend column key. Pipelines are not consistent:
# boltz2 persists a flat ``designs[]`` with lowercase root keys (``iptm``,
# ``complex_plddt``) while every container writes a capitalised ``scores``
# dict. Resolution tries these in order, under ``scores`` then at the record
# root, which is how the table and the ranking helpers already resolve metrics.
#
# ``complex_iplddt`` / ``iplddt`` are absent on purpose. Interface pLDDT is the
# same quantity measured over a different REGION, so it cannot stand in for a
# whole-structure pLDDT when that column is missing — substituting it would
# answer the bar with a reading of something else, which is defect 3 wearing a
# different column name. shared.metric_glossary.PLDDT_COLUMNS does list both,
# correctly: that set says which values need rescaling to 0-100, not which are
# interchangeable.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "ipTM": ("ipTM", "iptm"),
    "pTM": ("pTM", "ptm"),
    "pLDDT": ("pLDDT", "plddt", "complex_pLDDT", "complex_plddt"),
    "pAE": ("pAE", "pae"),
    "i_pAE": ("i_pAE", "i_pae"),
    # "i_pae" included: the webhook's streamed-partial schema
    # (webhooks/modal.py::_sanitize_candidate) carries ONE interface-PAE field
    # and every container maps its own onto it, so a live rfantibody row holds
    # its ipAE under that name. Interface PAE is one quantity under three
    # spellings. "pAE" below is NOT aliased to it: a global PAE is a different
    # measurement and must not answer the interface bar.
    "ipAE": ("ipAE", "ipae", "i_pae"),
    # "SAP" is a STORAGE spelling here and nothing more. The bindcraft
    # container writes its surface-hydrophobicity fraction under that key
    # (see the bindcraft legend above for why the name is wrong), so every
    # job already in the table holds it there. Renaming the display column
    # without this alias would blank the cell on every past run.
    "surface_hydrophobicity": ("surface_hydrophobicity", "SAP"),
    # "isoelectric_point" is the STORAGE spelling on esmfold2-design's
    # ``designs[]`` rows; the orchestrator's ``candidates[]`` view renames it
    # to "pI". Both shapes reach the web tier -- shared.jobs.candidate_records
    # falls through to ``designs[]`` for the legacy/single-seed rows that
    # pre-dated the candidates contract, and for those the pI leg resolved to
    # nothing, every record came back ``unjudged``, and /jobs/compare led with
    # the pI 11.95 reject again with no bar shown. A gate leg that silently
    # evaporates on one of the two shapes its own tool writes is worse than no
    # leg. One quantity, two spellings, same as ipAE below.
    #
    # ``iPTM_proxy`` IS NOT ALIASED AND MUST NOT BE. It is the MINIBINDER
    # proxy's column, and its ``designs[]`` spelling
    # (``distogram_iptm_proxy``) is one quantity while the scFv column's
    # (``cdr_distogram_iptm_proxy``) is another. Listing both under one key is
    # what the 2026-09-14 column split undid; re-adding it here would put it
    # back where nothing can see the mode.
    "pI": ("pI", "isoelectric_point"),
    # THE THIRD SPELLING BELOW IS A LEGACY ONE AND IT IS MODE-BLIND, so this
    # entry is safe only while nothing asks for ``CDR_iPTM_proxy`` on a
    # minibinder row. The first two spellings are unambiguous -- both name the
    # CDR quantity on every shape that stores it, the ``candidates[]`` view
    # and the ``designs[]`` rows. ``iPTM_proxy`` is not: on a run from before
    # the column split (and from the deployed GPU image until it is rebuilt)
    # an scFv row carries its CDR proxy under that name, while a minibinder
    # row carries the all-pairs proxy under it. Reached only under the scFv
    # bar, it resolves the CDR quantity; reached under a minibinder one it
    # would answer with a different measurement.
    #
    # WHAT KEEPS IT CONTAINED, and it is a convention rather than a mechanism:
    # ``CDR_iPTM_proxy`` is asked for only in scFv contexts.
    # MODE_GATE_COLUMNS lists it under "scfv" alone, so :func:`judge` resolves
    # it only when the run's mode is scFv, and
    # templates/tools/esmfold2_design_results.html lists it in its antibody
    # branch alone, which is the only column list ``raw_metric`` sees it
    # through. It is deliberately NOT in jobs_compare.html's
    # ``priority_keys``, whose shared-metric rule asks only whether every job
    # has a NUMBER and would place an scFv row beside a minibinder one.
    # tests/test_esmfold2_design_scfv_iptm_leg.py pins those three.
    #
    # WITHOUT THE LEGACY SPELLING the leg evaporates on every scFv run already
    # delivered -- its ``candidates[]`` rows hold neither of the first two
    # names -- so ``judge`` answers ``unjudged`` and
    # shared/jobs.count_candidates_meeting_bar counts those designs as not
    # meeting the bar, taking every past scFv run's keeper total to zero. That
    # is the same failure the ``isoelectric_point`` spelling above exists to
    # prevent, on the other one of this tool's two shapes.
    "CDR_iPTM_proxy": (
        "CDR_iPTM_proxy", "cdr_distogram_iptm_proxy", "iPTM_proxy",
    ),
}


class Judgement(NamedTuple):
    """What the measurements on ONE record say about ONE tool's bar.

    ``verdict`` is one of:

    ``meets``
        Every gate column is measured and at or better than its ``good``.
    ``below``
        At least one gate column is measured and worse than its ``good``.
        A shortfall settles it even when another leg is unmeasured: one leg
        definitively failing is a fact about the design, not about the gaps.
    ``unjudged``
        The tool declares no bar, or no leg fell short and at least one was
        not measured. NOT a failure. ``shared.ranking`` depends on that
        reading: judging an unmeasured record as failed once sank 240
        recovered pxdesign rows at ipTM 0.99 below 100 bindcraft rows at 0.70.

    ``shortfalls`` and ``unmeasured`` are rendered text, already carrying the
    number and the bar ("pLDDT 72.4, below 80"), because the reader needs the
    fact and not the word.
    """

    verdict: str
    shortfalls: tuple[str, ...]
    unmeasured: tuple[str, ...]

    # The gate columns behind ``shortfalls``, as column KEYS rather than
    # rendered text. A results banner speaks about a whole table, and
    # "no design here reaches pLDDT 80 and Refolding RMSD 1.5" is FALSE when
    # every row fell short on pLDDT and not one of them ever measured the
    # RMSD: half that sentence is then a claim about a number the page does
    # not have. With the keys, a banner names only the legs it actually saw
    # fall short. See :func:`shortfall_bar_text`.
    shortfall_columns: tuple[str, ...] = ()

    # Gate columns that carried a DECLARED PLACEHOLDER rather than a reading:
    # a container's parse-failure default, or BoltzGen's 0.00 refolding RMSD.
    #
    # ABSENT AND BROKEN ARE NOT THE SAME THING, and collapsing them cost a
    # correct ordering. Both leave the verdict ``unjudged``, because neither
    # supports a claim about the design. But an absent metric is the ordinary
    # shape of a job rebuilt from mid-run records and MUST NOT sink it -- that
    # is the rule this module is built around. A placeholder is evidence the
    # pipeline could not produce a number at all, and a record like that has no
    # business outranking designs that were measured and fell short. Ranking
    # reads this field to tell them apart; display uses it to say "not usable"
    # rather than "not measured", which are different facts.
    unusable: tuple[str, ...] = ()


def _fmt(value: float) -> str:
    """Trim a bar or a reading to what it actually carries: 80.0 -> 80."""
    return f"{value:g}"


# Trailing parentheticals in a glossary label that really are units. Anything
# else stays part of the name: "Shape complementarity (SC)" is an ABBREVIATION,
# and splitting it produced the reading "Shape complementarity 0.700 SC".
_UNIT_PARENTHETICALS = ("\u00c5", "A", "kcal/mol", "%")


def label_and_unit(column: str) -> tuple[str, str]:
    """Split a glossary label into its name and its trailing unit.

    The glossary labels a column for a TABLE HEADER, where a unit belongs in a
    parenthetical: "Refolding RMSD (A)". Dropped into a sentence that reading
    comes out "Refolding RMSD (A) 1.5", with the unit stranded ahead of the
    number it qualifies. Split here and the sentence reads
    "Refolding RMSD 1.5 A", which is how anyone would say it aloud.

    A label whose parenthetical is not in :data:`_UNIT_PARENTHETICALS` is
    returned whole, unit empty.
    """
    label = str(_metric_glossary.get(column).get("label") or column)
    if label.endswith(")") and " (" in label:
        name, _, unit = label.rpartition(" (")
        unit = unit[:-1]
        if unit in _UNIT_PARENTHETICALS:
            return name, " " + unit
    return label, ""


def shown_value(column: str, value: float) -> Optional[float]:
    """``value`` as the page RENDERS it, back as a number.

    THE COMPARISON USES THIS, NOT THE RAW READING, and that is what stops a
    cell refuting itself. ipTM renders to three decimals, so 0.7499999 shows
    as 0.750; comparing the raw value against a 0.75 bar produced the cell
    "ipTM 0.750, below 0.75" -- a sentence a reader can only read as a bug.
    A page cannot assert a distinction it does not render, so the number on
    screen is the number judged.

    The bar keeps its own exact value: it is a chosen threshold, not a
    measurement, and rounding it would be inventing precision.
    """
    try:
        return float(_metric_glossary.format_value(column, value))
    except (TypeError, ValueError):
        return None


def _reading(column: str, value: float) -> str:
    """A MEASUREMENT as a sentence fragment: "Refolding RMSD 1.80 A".

    Formatted at the metric's own declared precision (the same
    ``shared.metric_glossary`` format the table cell uses), not at %g. %g
    gives six significant figures and then trims, so an ipTM of 0.7499999
    printed "0.75" and the cell read "ipTM 0.75, below 0.75" -- a sentence
    that refutes itself and leaves a reader nothing to check.
    """
    label, unit = label_and_unit(column)
    return f"{label} {_metric_glossary.format_value(column, value)}{unit}"


def _bar_reading(column: str, good: float) -> str:
    """A THRESHOLD as a sentence fragment: "Refolding RMSD 1.5 A".

    %g here, deliberately, where :func:`_reading` uses display precision: a
    bar is an exact chosen number and 1.5 is how it was chosen. Rendering it
    "1.50" would dress a decision up as a measurement.
    """
    label, unit = label_and_unit(column)
    return f"{label} {_fmt(good)}{unit}"


def _join_bar(tool: str, columns) -> str:
    """``columns`` of ``tool``'s bar as an English list, in bar order."""
    parts = [
        _bar_reading(col, float(get_legend(tool, col)["good"]))
        for col in columns
        # Not ``is not None``: a legend can exist and state no bar, and the
        # index above would raise on it. Some legends are like that -- the set
        # is pinned by test_the_barless_legends_are_the_ones_declared_here in
        # tests/test_boltzgen_iptm_has_no_cofold_bar.py -- and each already
        # reached the index under its declared spelling. The case fold widens
        # that to any casing; of the OTHER casings, ``iptm`` is the only one
        # used anywhere as a column key. No caller reaches any of them: every
        # gate leg carries ``good``, per test_every_gate_column_has_a_legend.
        if "good" in (get_legend(tool, col) or {})
    ]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def gate_columns(tool: str, preset: Optional[str] = None) -> tuple[str, ...]:
    """Columns whose conjunction is ``tool``'s bar; empty when it has none.

    ``preset`` is the run's MODE and it refines nothing except a tool keyed in
    :data:`MODE_GATE_COLUMNS`. Two properties this signature is chosen for:

    * A moded tool with NO preset returns ``()``. That is not a shrug, it is
      the only honest answer -- its legs are not comparable across modes, and
      it keeps every caller that cannot supply a mode reading exactly what it
      read before the map existed.
    * A tool keyed in ``GATE_COLUMNS`` IGNORES ``preset`` entirely. Its bar is
      a property of the tool, so passing a mode in must not be able to shrink
      or move it; a caller that hands every column its job's preset therefore
      changes nothing for boltzgen, pxdesign or the rest.
    """
    modes = MODE_GATE_COLUMNS.get(tool or "")
    if modes is not None:
        return modes.get(preset or "", ())
    return GATE_COLUMNS.get(tool or "", ())


def tool_has_bar(tool: str, preset: Optional[str] = None) -> bool:
    """Does this tool declare a quality bar at all?

    A PROPERTY OF THE TOOL, not of what one result happened to store, and that
    is the whole point. The regime used to be inferred per cohort from whether
    any row carried a ``filter_status``, which made it depend on which
    container version ran and on whether job recovery had rebuilt the row.

    A moded tool answers False without a ``preset`` and True with one.

    THE COUNTERS DO PASS ONE NOW, and this docstring used to say the opposite
    -- "callers that count designs across a whole campaign deliberately do not
    pass one: 'N of M meet the bar' over a mixed cohort would be summing two
    different bars". The objection was to resolving ONE mode for a whole
    cohort, which nothing does. ``shared.jobs.count_candidates_meeting_bar``
    resolves the mode PER RUN, from that run's own result
    (:func:`resolve_mode`), so a cohort total is a sum of per-run counts each
    taken against its own run's bar. That is what ``passed_total`` already is
    across TOOLS: a target carrying a boltzgen campaign and a pxdesign one
    already sums designs judged on pLDDT-and-refolding-RMSD with designs
    judged on ipTM-and-pLDDT, into one number. A mixed-mode esmfold2-design
    cohort is therefore not a new kind of mixing. What stays true is the
    sentence above it: a caller that cannot name a run still gets False and
    still reads no bar.
    """
    return bool(gate_columns(tool, preset))


def gate_bar_text(tool: str, preset: Optional[str] = None) -> str:
    """The tool's WHOLE bar as a sentence fragment.

    Every leg, which is right for a tooltip explaining what the bar is. It is
    NOT right for a sentence asserting something about designs -- use
    :func:`shortfall_bar_text` there.
    """
    return _join_bar(tool, gate_columns(tool, preset))


def shortfall_bar_text(tool: str, columns, preset: Optional[str] = None) -> str:
    """The bar restricted to ``columns``: what a banner may safely assert.

    A leg nobody measured cannot be a leg anything failed to reach. Pass the
    union of the rows' ``Judgement.shortfall_columns`` and the sentence names
    only legs the page has evidence about. Bar order is preserved, so the
    banner reads the same way the tooltip does.

    ``preset`` must be the SAME mode the judgements were produced under, or
    the filter drops every leg and the banner quietly loses its bar.
    """
    wanted = set(columns or ())
    return _join_bar(
        tool, [c for c in gate_columns(tool, preset) if c in wanted]
    )


def _resolve_state(record: object, tool: str, column: str):
    """``(value, state)`` where state is "ok", "absent" or "unusable".

    ``scores`` first then the record root, PER SPELLING, over every storage
    name in ``_COLUMN_ALIASES``. Close to but not the same as
    ``shared.result_columns.candidate_metric``, which checks scores then root
    for ONE key: here a root ``pLDDT`` beats a ``scores.plddt``, because the
    alias list is ordered by which spelling is canonical rather than by where
    it sits. The table shares this function (see ``raw_metric``) so the two
    cannot disagree about which value a row has.

    "unusable" is a value the pipeline declared as a stand-in
    (:data:`IMPLAUSIBLE_VALUES`). It is separated from "absent" because the two
    justify different orderings; see ``Judgement.unusable``.
    """
    if not isinstance(record, dict):
        return None, "absent"
    scores = record.get("scores")
    scores = scores if isinstance(scores, dict) else {}
    raw = None
    for key in _COLUMN_ALIASES.get(column, (column,)):
        if scores.get(key) is not None:
            raw = scores[key]
            break
        if record.get(key) is not None:
            raw = record[key]
            break
    if raw is None:
        return None, "absent"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, "absent"
    if value != value:  # NaN
        return None, "absent"

    # ORDER MATTERS, AND GETTING IT WRONG MADE THE PLACEHOLDER GUARD INERT.
    # This check used to sit after the pLDDT rescale below, so it could not be
    # declared on any pLDDT column at all -- the family most likely to carry a
    # stand-in, since three container parsers default pLDDT to 0.0. Declared
    # values are compared in the STORED scale, which is why it sits ahead of
    # the rescale; 0.0 is 0.0 on either scale, so nothing is lost.
    if value in IMPLAUSIBLE_VALUES.get((tool, column), frozenset()):
        return None, "unusable"

    if column in _metric_glossary.PLDDT_COLUMNS:
        # A negative pLDDT is a broken payload, not a confidence. plddt_on_100
        # passes it through on purpose so a reader SEES it in the table; a bar
        # must not turn it into a confident "pLDDT -5, below 80", which reads
        # as something that was measured.
        if value < 0:
            return None, "unusable"
        # Applied exactly once (plddt_on_100 is not idempotent below 0.01),
        # because every legend here is written for the 0-100 scale while
        # boltz2 and others store 0-1.
        return _metric_glossary.plddt_on_100(value), "ok"

    return value, "ok"


def raw_metric(record: object, column: str):
    """The RAW stored value the judge resolved for ``column``, or None.

    THE TABLE AND THE VERDICT HAVE TO READ THE SAME CELL. The metric columns
    used ``scores.get(col)`` while the judge resolved aliases and fell back to
    the record root, so a recovered rfdiffusion row -- the exact shape
    shared/job_recovery rebuilds, which stores the interface PAE under the
    streamed name ``i_pae`` -- rendered "-" in its i_pAE column beside a
    verdict cell quoting "i_pAE 12.50 A, above 10 A". Nothing may assert a
    number the table shows as missing.

    THAT IS THE OBSERVED CASE AND IT IS THE ONLY ONE. An earlier version of
    this paragraph also claimed a boltz2 row keyed entirely at the record root
    "rendered every column as a dash", which no surface produces: boltz2's
    results template reshapes each design into a ``scores`` dict before the
    macro sees it, and shared/result_columns has no boltz2 entry, so the
    pooled target table renders no metric cells for it at all. Root resolution
    here is defensive rather than a repair, and it is worth having for the
    same reason the alias list is: the judge already resolves that way, so the
    two sides agreeing costs nothing.

    Raw and unscaled on purpose: the caller normalises pLDDT itself, exactly
    once, and ``plddt_on_100`` is not idempotent below 0.01.

    NO TOOL ARGUMENT. It carried one that nothing read, and a signature
    implying tool-awareness it does not have is a claim like any other: this
    does NOT apply that tool's IMPLAUSIBLE_VALUES, which is why a boltzgen row
    can print 99.00 in its RMSD column beside "Not usable: Refolding RMSD".
    That pairing is intended -- the column shows what is stored, the verdict
    says the stored value is not a reading -- but it is only legible if the
    signature does not promise otherwise.
    """
    if not isinstance(record, dict):
        return None
    scores = record.get("scores")
    scores = scores if isinstance(scores, dict) else {}
    for key in _COLUMN_ALIASES.get(column, (column,)):
        if scores.get(key) is not None:
            return scores[key]
        if record.get(key) is not None:
            return record[key]
    return None


def _resolve(record: object, tool: str, column: str):
    """The value only. See :func:`_resolve_state` for why it was not found."""
    return _resolve_state(record, tool, column)[0]


# The one string a pipeline stamps that this module still reads, and it is
# not a verdict. The smoke tier fabricates deterministic scores when no real
# model output exists (``_stub_scores`` / ``_stub_af2_scores`` in the container
# repo) and marks them "stub (smoke)". That is PROVENANCE -- a fact about where
# a number came from, which is exactly the kind of thing this design says to
# store.
#
# WHAT THE STUB ACTUALLY LOOKS LIKE, because an earlier version of this comment
# got it wrong in a way worth recording. It claimed the boltzgen stub "at rank
# 10" clears its own bar. Both smoke tiers emit ONE design (``_smoke_params``
# sets num_designs 1, and rfdiffusion's stub path runs only under smoke's
# skip_af2), so rank is always 1 and no such row exists. At rank 1 the boltzgen
# stub is ipTM 0.46 / pLDDT 71.0 / RMSD 2.4 and the rfdiffusion one is
# ipTM 0.46 / pLDDT 71.0 / i_pAE 11.9: both MISS their bars.
#
# The guard is still the right call, for the opposite reason to the one first
# given. Judging a stub does not print a false "meets"; it prints a confident
# "pLDDT 71.0, below 80" about a number no model produced, which is a
# measurement claim over invented data. Either direction is a lie; this one is
# simply the one that occurs.
#
# Whole word, anchored. A substring test on "stub" also fires on "no_stub",
# "substub" and anything else a container invents, and
# llm-proteinDesigner/docker/pxdesign passes
# an ARBITRARY value through from its upstream summary CSV
# (``filter_status = val``), so the input is not a closed vocabulary.
_FABRICATED_RE = re.compile(r"\bstub\b", re.IGNORECASE)


def is_fabricated(record: object) -> bool:
    """True when a pipeline marked this record's scores as fabricated.

    Reads the provenance marker only. Nothing here consults, or may consult,
    the pass/fail half of that field -- see the block comment above for the
    difference and why it matters.
    """
    if not isinstance(record, dict):
        return False
    scores = record.get("scores")
    scores = scores if isinstance(scores, dict) else {}
    marker = scores.get("filter_status")
    if marker is None:
        marker = record.get("filter_status")
    return bool(_FABRICATED_RE.search(str(marker or "")))


def verdict_text(
    tool: str, verdict: "Judgement", preset: Optional[str] = None
) -> str:
    """One judgement as the one sentence every surface shows for it.

    THE ONLY RENDERER, and there used to be two. The results table branched on
    the verdict in Jinja and the live status endpoint branched on it again in
    Python, so when a fifth state arrived -- ``unusable``, added to stop a
    fabricated row reading as measured -- the table learned it and the endpoint
    did not. The live page then showed a smoke stub's invented ipTM and pLDDT
    beside an empty bar column while the finished table on the same page said
    "Not usable: smoke-test stub, scores fabricated". A page contradicting
    itself about invented numbers is the exact harm this whole change exists
    to remove, and it took one un-mirrored branch.

    Returns "" when there is no bar to name: either the tool declares none, or
    it declares a MODE-scoped one and the caller omitted the mode. The second
    case is the "meets" branch below refusing to render the bare word "Meets",
    and this sentence used to say "only when the tool declares no bar" -- true
    until mode-scoped bars existed, and falsified by the branch six lines
    down.

    ``preset`` MUST be the mode the judgement was produced under, for a tool
    in :data:`MODE_GATE_COLUMNS`. Without it the "meets" branch composes its
    sentence from a bar that resolves to nothing and renders the bare word
    "Meets" -- the same shape as the empty "Not measured:" that a mis-keyed
    slug once put in every cell on this tool's page. The branch refuses to
    assert a bar it cannot name rather than trusting the caller.
    """
    if verdict.verdict == "below":
        parts = ["; ".join(verdict.shortfalls)]
        if verdict.unmeasured:
            parts.append(", ".join(verdict.unmeasured) + " not measured")
        if verdict.unusable:
            parts.append(", ".join(verdict.unusable) + " not usable")
        return "; ".join(parts)
    if verdict.verdict == "meets":
        bar = gate_bar_text(tool, preset)
        return "Meets " + bar if bar else ""
    if verdict.unusable:
        text = "Not usable: " + ", ".join(verdict.unusable)
        if verdict.unmeasured:
            text += "; " + ", ".join(verdict.unmeasured) + " not measured"
        return text
    if verdict.unmeasured:
        return "Not measured: " + ", ".join(verdict.unmeasured)
    return ""


def bar_is_answerable(tool: str, records) -> bool:
    """Could ANY of ``records`` resolve every leg of ``tool``'s bar?

    For the live in-progress counter, which is fed streamed partials rather
    than finished candidates. A boltzgen partial never carries a refolding
    RMSD (the container's heartbeat sends ipTM, pLDDT and i_pae only, and the
    refold happens at the end anyway) and an rfantibody partial never carries
    a global pAE, so those bars cannot be answered mid-run at all.

    THE OBVIOUS PREDICATE IS WRONG AND WAS SHIPPED ONCE. "some record is not
    unjudged" looks equivalent and is not: one partial short on a leg that DOES
    stream makes the set non-unjudged, so the counter reported a hard 0 that
    could never rise, and flipped between 0 and None depending on whether a bad
    design happened to arrive. Ask instead whether every leg was resolvable
    somewhere; if not, the honest answer to "how many met the bar" is that this
    page cannot say yet.
    """
    rows = [r for r in (records or []) if isinstance(r, dict)]
    if not rows or not gate_columns(tool):
        # ``all()`` over no columns is True, so a tool with no bar would report
        # that its bar is answerable -- and the caller would then count designs
        # as meeting one. Unreachable today only because blueprints/jobs asks
        # tool_has_bar first, which is one reordering away from being the
        # defect this function exists to prevent.
        return False
    return all(
        any(_resolve(r, tool, col) is not None for r in rows)
        for col in gate_columns(tool)
    )


def judge(
    tool: str, record: object, preset: Optional[str] = None
) -> Judgement:
    """Compare ONE record's measurements against ``tool``'s bar, right now.

    The only place in this repo that decides whether a design meets a bar.
    Call it at render time and throw the answer away; never persist it.

    ``preset`` is the run's mode, and it only means anything for a tool in
    :data:`MODE_GATE_COLUMNS`; see :func:`gate_columns`. Resolve it with
    :func:`result_mode` off the job RESULT, falling back to the job's stored
    preset -- never from the preset alone, which reads the other way round
    from every other surface. Omit it and a moded tool is ``unjudged``, which
    is the answer it gave before modes existed.
    """
    columns = gate_columns(tool, preset)
    if not columns:
        return Judgement("unjudged", (), ())

    if is_fabricated(record):
        # UNUSABLE, NOT UNMEASURED, and the distinction this module just drew
        # applies to itself. The columns beside a stub row are not empty: they
        # hold invented numbers. That is the textbook declared placeholder, so
        # it belongs in the same bucket, which also means ranking sinks a stub
        # row rather than floating it on "unjudged is not failed".
        return Judgement(
            "unjudged", (), (), (), ("smoke-test stub, scores fabricated",),
        )

    shortfalls: list[str] = []
    shortfall_cols: list[str] = []
    unmeasured: list[str] = []
    unusable: list[str] = []
    for col in columns:
        # The bare name. A unit on a column nobody measured is noise: "Not
        # measured: Refolding RMSD" is the fact, and "(A)" adds nothing when
        # there is no number for it to qualify.
        label, _unit = label_and_unit(col)
        legend = get_legend(tool, col)
        if legend is None:
            # A gate column with no legend has no bar to be compared against.
            # tests/test_derived_verdicts.py makes this unreachable; if it ever
            # happens anyway, "we cannot say" is the safe answer, not "failed".
            unmeasured.append(label)
            continue
        value, state = _resolve_state(record, tool, col)
        if state == "unusable":
            unusable.append(label)
            continue
        if value is None:
            unmeasured.append(label)
            continue
        if "good" not in legend:
            # A legend can exist and state no bar (boltzgen's ipTM), and
            # ``good`` is indexed unconditionally below. Deliberately BELOW
            # the two branches above rather than beside the None check: a
            # declared placeholder must still reach ``unusable``, which
            # shared/ranking.py::annotate_rows and
            # shared/jobs.py::headline_candidate both read to sink those
            # rows. Same pin as above makes this unreachable too.
            unmeasured.append(label)
            continue
        good = float(legend["good"])
        lower_is_better = legend["direction"] == "lower_is_better"
        # The DISPLAYED value, so the cell's sentence is self-consistent: what
        # the reader sees is what was compared. See shown_value.
        seen = shown_value(col, value)
        if seen is None:
            unmeasured.append(label)
            continue
        meets = seen <= good if lower_is_better else seen >= good
        if not meets:
            side = "above" if lower_is_better else "below"
            _, unit = label_and_unit(col)
            shortfalls.append(
                f"{_reading(col, value)}, {side} {_fmt(good)}{unit}"
            )
            shortfall_cols.append(col)

    if shortfalls:
        return Judgement(
            "below",
            tuple(shortfalls),
            tuple(unmeasured),
            tuple(shortfall_cols),
            tuple(unusable),
        )
    if unmeasured or unusable:
        return Judgement(
            "unjudged", (), tuple(unmeasured), (), tuple(unusable),
        )
    return Judgement("meets", (), ())
