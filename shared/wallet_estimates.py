"""Wallet cost estimation and per-job hard caps.

Computes the dollar estimate shown to the user before submit and the
parameter-scaled hard cap enforced inside ``hold_for_job``. These two
numbers drive the route gate, the form UI, and the mid-run safety kill.

Estimate sources, in priority order:

1. Per-tool historical p90 ``gpu_seconds`` over the last 30 days, when
   the tool has at least ``MIN_HISTORICAL_RUNS`` completed runs on
   record.
2. Tool author ``expected_gpu_seconds`` registered in :data:`TOOL_SPECS`
   (the pilot-tier default). Used for new tools without enough history.

(``ToolSpec.tier_gpu_seconds`` overrides both sources for one preset. One
tier sets it today -- proteina's free ``validate`` pre-flight, at 0 -- and
every other shipped tier falls through to historical p90 or the pilot
default. A 0 there is what makes a free preset actually free: for a
signed-in user with a wallet row, ``shared/wallet_guard.py`` skips the HOLD
on ``estimate <= 0`` -- not the preflight -- so no hold is placed and, with
no ``hold_tx_id`` on the job,
``shared/jobs.py::_settle_wallet_hold_for_completed_job`` settles nothing.)

Parameter scaling: when the submitted ``params`` include a scaling
parameter (``num_designs`` and friends), the base ``gpu_seconds`` is
multiplied by ``actual / baseline``. The resulting USD estimate is then
clamped to the per-job absolute ceiling so a typo cannot translate
straight through into a giant hold.

Hard cap is computed the same way but starts from
``base_hard_cap_usd`` rather than the estimate and clamps to
``absolute_cap_usd``. The two ladders run in parallel: scaling pushes
both the estimate and the hard cap up together.

This module reads but does not write the database. Persistence is
handled by :mod:`shared.wallet`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite
from statistics import quantiles
from typing import Mapping, Optional

logger = logging.getLogger(__name__)

# Markup applied to raw Modal compute cost. Kept in sync with
# :data:`shared.wallet.WALLET_MARKUP`. Duplicated here so estimates do
# not pull in the full wallet module at import time.
WALLET_MARKUP = Decimal("1.70")

# Smallest amount a paid run is charged or quoted. Leo's number (2026-09-30);
# before it, a 12 GPU-s A10G run debited $0.0042 and the email's two-decimal
# line showed "charged $0.00". shared.wallet.compute_charge_usd applies it, so
# settle and the completion email agree; estimated_cost_for_tool applies it so
# no quote sits below the charge.
MIN_CHARGE_USD = Decimal("0.05")


def apply_min_charge(usd: Decimal) -> Decimal:
    """Raise a positive amount to ``MIN_CHARGE_USD``; leave 0 at 0."""
    return max(usd, MIN_CHARGE_USD) if usd > 0 else usd

# Modal GPU rate card (USD per second). See the comment in
# :data:`shared.wallet.GPU_USD_PER_SECOND`.
GPU_USD_PER_SECOND: Mapping[str, float] = {
    "A10G":      0.000208,
    "A100-40GB": 0.000714,
    "A100-80GB": 0.001028,
    "H100":      0.002417,
    "L4":        0.000236,
    "L40S":      0.000597,
    "T4":        0.000164,
}

DEFAULT_USD_PER_SECOND = 0.001028  # A100-80GB rate.

# Minimum number of historical rows before we trust per-tool p90.
MIN_HISTORICAL_RUNS = 20

# Lookback window for the p90 sample.
HISTORICAL_LOOKBACK_DAYS = 30

# Most rows the p90 sample will pull for one tool. The whole 30-day window
# is well under this today (40 succeeded rows across ALL tools, measured on
# prod 2026-09-09), so the cap never truncates; it exists so one busy tool
# cannot turn an uncached per-render SELECT into an unbounded one.
# ponytail: newest-N truncation skews the percentile if a tool ever exceeds
# this; move the percentile back into SQL (a per-unit view) if that happens.
_HISTORICAL_ROW_CAP = 500

# Multiplier applied to the point estimate to size the wallet HOLD (the
# reservation), so actual usually lands under the hold and settle releases
# surplus instead of posting a variance charge. The reservation is clamped to
# the per-tool hard cap in cushioned_hold_usd: the customer is capped at the
# hard cap regardless (settle clamps there and Ranomics absorbs above), so
# reserving beyond it would only lock up wallet funds with no billing benefit.
HOLD_CUSHION_MULTIPLIER = Decimal("1.5")


# ---------------------------------------------------------------------------
# Per-tool specs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    """Per-tool defaults consumed by the estimator.

    ``base_hard_cap_usd`` is the ceiling at default parameters. The
    scaled cap grows with the scaling parameter and saturates at
    ``absolute_cap_usd``.

    ``expected_gpu_seconds`` is the default (pilot-tier) bootstrap.
    ``tier_gpu_seconds`` maps a preset slug to the gpu_seconds to price
    THAT preset at, ahead of both history and the bootstrap. Today only
    proteina uses it (``validate`` -> 0, the free pre-flight); every
    other spec leaves it empty and falls through.
    """

    slug: str
    gpu_class: str
    expected_gpu_seconds: float
    designs_per_run_baseline: int
    scaling_param: Optional[str]
    base_hard_cap_usd: Decimal
    absolute_cap_usd: Decimal
    tier_gpu_seconds: Mapping[str, float] = field(default_factory=dict)
    # Fixed-container tools that bill ACTUAL wall-clock up to a physical session
    # cap can always bill their worst case, so the HOLD must cover it regardless
    # of the historical-p90 estimate (which only right-sizes the DISPLAYED price).
    # When set, ``cushioned_hold_usd`` floors the hold at the marked-up charge for
    # this many GPU-seconds — the physical session cap — so a fast p90 can never
    # shrink the hold below what one heavy job can still be billed. ``None`` = an
    # ordinary per-design-scaling tool with no worst-case floor.
    worst_case_gpu_seconds: Optional[float] = None
    # Whether ``worst_case_gpu_seconds`` is a PER-CONTAINER cap on a tool that
    # spawns one physical container per unit of ``scaling_param`` (a fan-out
    # tool, e.g. esmfold2-design: one H100 container per seed). For such tools a
    # single job-level hold covers ALL the containers, so the worst-case floor
    # must scale by the same ratio the point estimate uses — a flat per-container
    # floor would only cover ONE container and still under-hold a multi-unit job
    # after p90. Leave ``False`` (the default) for single-container tools whose
    # whole job runs in ONE session-capped container regardless of the scaling
    # param (proteina: one shard = one container; af2: the whole batch folds
    # sequentially inside one container; opendde: scaling_param is None): there
    # the flat per-container floor already covers the entire job and scaling it
    # would over-reserve (clamped to the cap, so still money-safe, but it locks
    # wallet funds with no billing benefit).
    worst_case_scales_with_param: bool = False


# Per-tool spec table. ``absolute_cap_usd`` is the per-job ceiling that
# :func:`compute_hard_cap` clamps to. New tools register by adding an
# entry here.
TOOL_SPECS: Mapping[str, ToolSpec] = {
    "mpnn": ToolSpec(
        slug="mpnn",
        gpu_class="A10G",
        expected_gpu_seconds=60.0,
        designs_per_run_baseline=8,
        scaling_param="num_seq_per_target",
        base_hard_cap_usd=Decimal("0.15"),
        absolute_cap_usd=Decimal("150.00"),
    ),
    "alphafold2": ToolSpec(
        slug="alphafold2",
        gpu_class="A100-80GB",
        expected_gpu_seconds=300.0,
        designs_per_run_baseline=1,
        scaling_param=None,
        base_hard_cap_usd=Decimal("1.50"),
        absolute_cap_usd=Decimal("500.00"),
        # Mirrors the af2 floor below (this historic key is never read by the prod
        # wallet route but is kept consistent with its live twin). One AF2 fold =
        # ONE A100-80GB container; a full-session hang bills up to the $1.50 cap,
        # so the floor clamps there. Flat (single container, scaling_param=None).
        worst_case_gpu_seconds=14400.0,
    ),
    # The AF2 ``ToolAdapter`` registers under slug ``af2``, not
    # ``alphafold2``. The historic ``alphafold2`` key above is preserved
    # for tests + the cross-domain SEO mapping in app.py:_RANOMICS_…
    # but is never read by the production wallet route. The ``af2``
    # entry below mirrors it and adds the batch scaling so the new
    # preset's held amount scales linearly with the record count.
    "af2": ToolSpec(
        slug="af2",
        gpu_class="A100-80GB",
        expected_gpu_seconds=300.0,
        designs_per_run_baseline=1,
        scaling_param="n_designs_total",
        base_hard_cap_usd=Decimal("1.50"),
        absolute_cap_usd=Decimal("500.00"),
        # worst_case_gpu_seconds=14400 (=_MAX_SESSION_S in tools/af2/modal_app.py).
        # The batch preset folds ALL records SEQUENTIALLY inside ONE A100-80GB
        # container physically capped at 14400 s, so the JOB worst case is one
        # container regardless of n_designs_total -> flat floor
        # (worst_case_scales_with_param stays False; scaling it would over-reserve
        # the batch). Floors the hold at the max chargeable (clamped to the
        # scaled cap) once p90 pulls the per-fold estimate down. Smaller blast
        # radius than proteina/esmfold2 (base cap $1.50 at one fold).
        worst_case_gpu_seconds=14400.0,
    ),
    "colabfold": ToolSpec(
        slug="colabfold",
        # ColabFold's Modal app runs on A100-40GB (see
        # tools/colabfold/modal_app.py _GPU). Standalone tier folds in
        # ~1-2 min warm.
        gpu_class="A100-40GB",
        expected_gpu_seconds=120.0,
        designs_per_run_baseline=1,
        # Batch preset stamps ``n_designs_total`` so the held amount
        # scales linearly with the record count. Standalone tier leaves
        # it at 1 and the estimate matches the existing single-fold cost.
        scaling_param="n_designs_total",
        base_hard_cap_usd=Decimal("0.50"),
        # Headroom for the 200-record batch ceiling: at the baseline
        # 120 s/fold, 200 folds × $0.000714/s × 1.7 markup ≈ $29. Capping
        # at $200 leaves room for historical drift / templates-on runs.
        absolute_cap_usd=Decimal("200.00"),
    ),
    "esmfold": ToolSpec(
        slug="esmfold",
        # ESMFold's Modal app runs on A100-40GB (see tools/esmfold/modal_app.py
        # _GPU). Standalone tier folds in ~30 s warm.
        gpu_class="A100-40GB",
        expected_gpu_seconds=60.0,
        designs_per_run_baseline=1,
        # Batch preset stamps ``n_designs_total`` so the held amount scales
        # linearly with the record count. Standalone tier leaves the param
        # at the baseline (1) and the estimate stays at the single-fold
        # cost. Mirrors Boltz-2's scaling shape.
        scaling_param="n_designs_total",
        base_hard_cap_usd=Decimal("0.30"),
        # Headroom for the 500-record batch ceiling: at the baseline
        # 60 s/fold, 500 folds × $0.000714/s × 1.7 markup ≈ $36. Capping
        # at $200 lets the historical p90 grow to ~150 s/fold without the
        # estimator silently clipping the hold.
        absolute_cap_usd=Decimal("200.00"),
    ),
    "rfdiffusion": ToolSpec(
        slug="rfdiffusion",
        gpu_class="A100-40GB",
        # 277.5 GPU-s per design, measured 2026-09-04 on job 25471e07: 2220
        # GPU-seconds for 8 designs. The container llm-proteinDesigner#23
        # shipped that day made the AlphaFold re-score fetch a real MSA for the
        # target instead of folding it single-sequence, which roughly tripled
        # the run (804 GPU-s before, 2220 after, same job shape). The previous
        # 1200.0 encoded the pre-update 120 s/design.
        #
        # This field is not only an estimate input. ``_chunk_size_for`` divides
        # it by ``designs_per_run_baseline`` to size campaign chunks and the
        # single-container ceiling, which move from 12 designs to 10 -- the
        # tool's own validated pilot size. That is what lets a campaign budget
        # cover its compute: at 1200.0 a 100-design campaign planned $18.09
        # against ~$33.68 of real cost, so fund-and-drain stalled part way.
        #
        # ``estimated_cost_for_tool`` prefers a 30-day p90 from
        # ``_historical_p90_seconds`` and only falls back here below
        # MIN_HISTORICAL_RUNS, so the live price self-corrects as post-update
        # runs accumulate. The chunking does not.
        #
        # ONE CONSEQUENCE, AND ITS LIMITS. WHILE THIS FALLBACK IS IN FORCE
        # the cushion (1.5x) exceeds the scaled cap by ~1.05% at every design
        # count, so the hold clamps AT the scaled cap. ``settle_hold``
        # caps the actual charge with the same ``compute_hard_cap`` on the same
        # num_designs, so charge <= hold and 0017_wallet.sql's variance-debit
        # and absorbed_variance branches stay shut. At 1200.0 the reverse held:
        # an ordinary 8-design run reserved $2.1849, settled $2.6946, and took
        # a $0.51 true-up that Ranomics absorbed whenever the balance was short.
        #
        # THE p90 HANDOVER NO LONGER MOVES THIS BY UNITS. The clamp needs a
        # baseline-equivalent p90 at or above ~2746 GPU-s, and
        # ``_historical_p90_seconds`` now returns exactly that unit -- a
        # per-design percentile times the baseline -- so a sample of
        # post-update runs lands near 277.5 * 10 = 2775 and the clamp holds
        # for the reason it holds today rather than by luck. Only NEAR: the
        # margin is 1.045%, and normalising divides the fixed ~83 s of
        # start-up by the run size, so a sample of runs LARGER than about 11
        # designs drops under the threshold (12-design runs read 2739.8) and
        # the clamp goes. It is lost by a fraction of a percent, and the
        # cushion still covers -- see the next paragraph. Before that fix
        # the p90 tracked past job SIZES: prod's sample is four 4-design and
        # two 8-design runs (528, 408, 468, 414, 804, 2220 GPU-s), whose RAW
        # p90 is 1512 -- so had the gate been open, a 10-design chunk would
        # have held $2.75 against a $3.37 charge (277.5 s/design at the rate
        # above; the 82.6 + 267.1n fit in _historical_p90_seconds puts the
        # same chunk at $3.34). It never was open --
        # six rows is under MIN_HISTORICAL_RUNS, so no rfdiffusion price has
        # ever come from the p90 branch; that is the counterfactual this
        # change closes, not a bug that shipped.
        #
        # It is still a percentile over a 30-day window that MIXES eras. The
        # pre-update runs sit near 100 s/design and the post-update ones near
        # 277.5, so the percentile over today's six-row sample would be 204.8
        # (below the clamp threshold). It rises past it once the post-update
        # rows fill the top decile -- 3 of 20, 4 of 30, 11 of 100, i.e. a
        # tenth of the sample PLUS about one row, which at the 20-row minimum
        # is 15%, not 10%. p90 sits near the TOP of the spread. In between, the
        # clamp is gone but the cushion still covers: the variance-debit and
        # absorbed_variance branches need the hold BELOW the charge, which at
        # the era's 277.5 s/design means a per-design p90 under ~185 s --
        # below the whole post-update era. (The exact figure moves with
        # num_designs, because _scale_seconds floors its ratio at 1.0 and
        # anything under the baseline prices as a baseline run: at 8 designs
        # it is 148 s/design, and it saturates at 185 for n >= baseline.)
        # tests/test_cushioned_hold.py pins both branches so whichever way it
        # lands is visible rather than silent.
        #
        # Nor is a clamped settle always a release: 0017_wallet.sql writes a
        # zero-amount 'charge' row when v_diff = 0, which is exactly what an
        # actual at or above the cap produces.
        expected_gpu_seconds=2775.0,
        designs_per_run_baseline=10,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("5.00"),
        absolute_cap_usd=Decimal("500.00"),
    ),
    "rfantibody": ToolSpec(
        slug="rfantibody",
        gpu_class="A100-40GB",
        # Was 3600 s per 2 designs, a pre-measurement bootstrap that quoted
        # $4.37 and held $6.55 for a run that settled at $0.63
        # (docs/qa/QA-2026-09-30-functional.md, uncommitted QA note; 1HEW, 2
        # designs; ~519 GPU-s derived from $0.63 / (0.000714 x 1.70), not
        # recorded). Measured A100-40GB runs: 474 s for job e29a462d
        # (docs/VALIDATION-LOG.md, rfantibody pilot row), 13.9 min (~834 s)
        # for 4 designs at ~115 aa and 2489 s for 4 designs on 1JFF at 412 aa
        # (both in the rfantibody anchor comment in
        # shared/pdb_preflight_rules.py; the 2489 s run is job 1 in
        # docs/CALIBRATION-WEEK2.md).
        # The price does not see target size, so 1200 s per 2-design baseline
        # is sized to the largest target preflight admits: runtime_estimate_min
        # on _RFANTIBODY at hard_cap_target_aa=600 gives 28.7 min for 2 designs
        # (1722 s), and the 1.5x cushioned hold is 1800 s. A typical ~115 aa
        # run is over-quoted about 3x as the price of that.
        # That covers a single run only. A campaign chunk is pinned at 16
        # designs in a 36000 s container (shared/compute_campaigns.py
        # _CAMPAIGN_CONTAINER_S / _CHUNK_SIZE_OVERRIDE): it holds $17.48 but a
        # chunk that runs the whole container can bill ~$43.70, and settle_hold
        # debits that overrun from a funded balance, as for proteina below.
        # The old 3600 s figure held $52.44 per chunk, which covered it.
        # GPU time follows num_designs (backbones); the per-backbone sequence
        # count is fixed inside the pipeline, so the extra result rows it
        # produces do not add a scaling term.
        # Changing this changes the campaign chunk derived from it in
        # shared/compute_campaigns.py::_chunk_size_for, so rfantibody is
        # pinned in _CHUNK_SIZE_OVERRIDE there.
        expected_gpu_seconds=1200.0,
        designs_per_run_baseline=2,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("13.00"),
        absolute_cap_usd=Decimal("500.00"),
    ),
    "bindcraft": ToolSpec(
        slug="bindcraft",
        gpu_class="A100-80GB",
        expected_gpu_seconds=3600.0,
        designs_per_run_baseline=2,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("8.00"),
        absolute_cap_usd=Decimal("500.00"),
    ),
    "pxdesign": ToolSpec(
        slug="pxdesign",
        gpu_class="A100-80GB",
        expected_gpu_seconds=3600.0,
        designs_per_run_baseline=2,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("13.00"),
        absolute_cap_usd=Decimal("500.00"),
    ),
    "boltz2": ToolSpec(
        slug="boltz2",
        gpu_class="A100-40GB",
        # Conservative bootstrap covering both presets, BOTH now measured.
        # standalone: ~69 s/design marginal, 81.9 s for a one-design run
        # including model load (job gate1-standalone-1789842854, A100-40GB,
        # 2026-09-19). msa_server: ~214 s/design AGGREGATE over a 3-design run
        # (job gate1-msa_server-1790046491, A100-40GB, 2026-09-21, 643 s of
        # pipeline runtime / 3 designs); the MSA-fetch and GPU halves were not
        # timed separately, so that is the whole per-design cost, not a
        # marginal one. Both runs used 242-246 aa binders against a 107 aa
        # antigen; provenance and caveats in the runtime note in
        # tools/boltz2/__init__.py and in docs/VALIDATION-LOG.md.
        #
        # 180 s NO LONGER BOUNDS THE SLOWER PRESET. It was written as a
        # deliberate over-guess while msa_server was unmeasured; at 214 s/design
        # the point estimate now reads ~16% LOW for that preset (180 / 214),
        # so the quote a user sees understates it. The RESERVATION is still
        # safe, but by the cushion rather than by this number:
        # ``cushioned_hold_usd`` below holds ``HOLD_CUSHION_MULTIPLIER``
        # (1.5, defined at the top of this module) times the point estimate,
        # i.e. 270 s of headroom against a 214 s actual (26%). boltz2 sets no
        # ``worst_case_gpu_seconds``, so that floor branch is skipped, and the
        # ``compute_hard_cap`` clamp cannot shave the cushion away: cap and
        # point estimate both scale linearly off ``n_designs_total``, holding
        # hold/cap at 0.819 for every design count up to MAX_BINDERS=50.
        # A settle reconciles against measured seconds, so an under-quote here
        # is a display-accuracy gap, not an under-charge.
        #
        # DELIBERATELY ONE SPEC, NOT SPLIT PER PRESET. At designs_per_run_
        # baseline=1 this over-reserves standalone ~2.2x (180 / 81.9) and
        # under-quotes msa_server ~0.84x. Splitting means a
        # ``tier_gpu_seconds`` row, and ``_historical_p90_seconds`` below
        # excludes every preset named there from its sample
        # (``query.not_.in_("preset", ...)``). standalone is the preset the
        # form pre-selects — ``templates/tools/boltz2_form.html`` passes
        # ``is_first=True`` to ``pre_checked`` for it and ``False`` for
        # msa_server — so it will be most rows, and pinning it that way
        # would drop the bulk of the sample, hold the remainder under
        # MIN_HISTORICAL_RUNS, and freeze BOTH presets on hand-written
        # numbers, each a three-fold sample from a single binder-length band.
        # Falling through leaves historical p90 free to supersede this once
        # >=20 runs land, which is the mechanism that actually retires both
        # the 2.2x and the 0.84x. Revisit if standalone and msa_server ever
        # need separate prices badly enough to give up that self-correction.
        expected_gpu_seconds=180.0,
        designs_per_run_baseline=1,
        scaling_param="n_designs_total",
        # ~2x the marked-up msa_server per-design cost at the baseline; scales
        # linearly with binder count up to the absolute cap.
        base_hard_cap_usd=Decimal("0.40"),
        absolute_cap_usd=Decimal("50.00"),
    ),
    "boltzgen": ToolSpec(
        slug="boltzgen",
        gpu_class="A100-40GB",
        # 2026-05-28 recal: the first prod pilot (job 758c45e5) used 4944
        # GPU-s. The prior 1800 under-reserved by ~2.7x, so overrun runs took
        # a true-up 'charge' on settle. 5000 ~= a typical pilot; historical
        # p90 supersedes this bootstrap once >=20 runs land.
        # That pilot settled at $8.64, which is 4944 s priced at the
        # A100-80GB rate -- both this spec and the settle-side fallback said
        # 80GB while the container has always been A100-40GB. At the correct
        # 40GB rate the same run is $6.00 and the 5000 s bootstrap estimates
        # $6.07.
        # The caps are NOT a physical bound here: boltzgen's container runs to
        # _MAX_SESSION_S = 82800 s (23 h), which at the 40GB rate can bill
        # $100.50 -- ten times base_hard_cap and a third of absolute_cap. As
        # everywhere else in this table the customer is capped and Ranomics
        # absorbs the rest; do not read the caps as a ceiling on real spend.
        # Lowering the estimate also opened a variance window this tool did not
        # have: the cushioned hold is now $9.10 against a $10 cap (it used to
        # clamp AT the cap), so a run past 7500 GPU-s posts a true-up of up to
        # $0.90 where none was possible before. Deliberate, and the settle
        # true-up path exists for it -- but note the 30.5% saving is the
        # UNCAPPED ratio and does not hold in this regime: both worlds clamp at
        # $10, so a 7500 s run pays 9.0% less and anything from 8239 s pays
        # exactly the same as before.
        expected_gpu_seconds=5000.0,
        designs_per_run_baseline=2,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("10.00"),
        absolute_cap_usd=Decimal("300.00"),
    ),
    "iggm": ToolSpec(
        slug="iggm",
        gpu_class="A100-40GB",
        # Refit from the canary: one diffusion pass measured ~24 s, plus a
        # ~30 s model load per job, so a single-pass job (complex_prediction,
        # I-1) ran ~51-59 s. 60 s/pass is the conservative bootstrap — it never
        # under-holds the 1-pass baseline and over-reserves multi-pass runs
        # (released as surplus on settle) until historical p90 takes over at
        # >=20 runs. NOTE: the scaling value is the TOTAL inference passes, not
        # raw num_samples — affinity_maturation expands per masked position, so
        # ``_effective_scaling_value`` multiplies by the FASTA mask count. The
        # session cap physically bounds any single job at ~3570 s ≈ $4.34.
        expected_gpu_seconds=60.0,
        designs_per_run_baseline=1,
        scaling_param="num_samples",
        # base_hard_cap is the ceiling at 1 pass. The scaled cap grows with the
        # effective pass count (compute_hard_cap) up to the $75 absolute ceiling.
        # For maturation (>=2 passes) the scaled cap is >= $6, above the ~$4.37 a
        # full 3600 s session can bill, so the customer is never over-charged.
        # For the rare 1-pass presets (complex_prediction / inverse_design) a
        # pathological full-session hang would bill ~$4.37, clamped here to
        # $3.00 with Ranomics absorbing the ~$1.37 remainder — an intentional
        # customer-protection choice, not an under-hold (holds are estimate-
        # driven; settle clamps the charge to this cap).
        base_hard_cap_usd=Decimal("3.00"),
        absolute_cap_usd=Decimal("75.00"),
    ),
    "proteina": ToolSpec(
        slug="proteina",
        gpu_class="A100-80GB",
        # Proteina runs as a fund-and-drain campaign of one-shard-per-container
        # jobs; it is a FIXED-container tool (see _FIXED_CONTAINER_TOOLS in
        # compute_campaigns), so the estimate AND the hold price at this baseline
        # (scale 1.0) — one whole container per shard — regardless of how many
        # designs survive the filter. designs_per_run_baseline mirrors the
        # 8-design shard yield pinned in _CHUNK_SIZE_OVERRIDE. One spec covers
        # all 4 presets; per-variant differences live in PRESET_CAPS + container
        # sizing.
        #
        # CANARY-MEASURED wall-clock (P-2/P-3 @916eaaed, 8-design shard, A100-80GB):
        #   protein_binder 02_PDL1        ~553 s  -> ~$0.97 charge  (65 GB peak VRAM)
        #   ligand_binder  39_7V11_LIGAND ~1343 s -> ~$2.35 charge  (7.3 GB; slower
        #     because LigandMPNN designability runs in evaluate).
        # plus the 2026-09-30 QA run (docs/qa/QA-2026-09-30-functional.md,
        # uncommitted QA note): protein_binder on 1HEW settled $0.80.
        # motif_ame has no recorded runtime (unverified).
        #
        # This used to be 7200 s, the full session _MAX_SESSION_S in
        # tools/proteina/modal_app.py, with worst_case_gpu_seconds=7200 flooring
        # the hold. That quoted $12.58 and held $15 for runs that settled near
        # $1, so a new user's $5 signup credit could not start the default run.
        # 1400 s covers the slower measured preset; the 1.5x cushioned hold
        # (2100 s, $3.67) covers it with margin.
        #
        # The worst-case floor is gone on purpose, and this is a known overrun.
        # A shard that hangs to the 7200 s session still bills up to ~$12.58,
        # above its $3.67 hold. settle_hold (supabase/migrations/
        # 0020_wallet_corrections.sql) debits that difference from a funded
        # balance whenever the balance covers all of it, so a funded customer
        # pays the full overrun. Only when it does not is the whole difference
        # booked as absorbed_variance at amount 0, so the balance never goes
        # negative.
        expected_gpu_seconds=1400.0,
        designs_per_run_baseline=8,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("15.00"),
        absolute_cap_usd=Decimal("60.00"),
        # ``validate`` is the free pre-flight: run_pipeline.py dispatches it to
        # ``run_validate`` (package import + config + checkpoint checks) and
        # returns before any GPU work, and its ``Preset.description`` promises
        # "No wallet charge" (the ``validate`` Preset in
        # tools/proteina/__init__.py -- which renders on /help/tools/proteina
        # via templates/help/tool_guide.html:99; the form itself shows only the
        # label, "Validate (free dry-run)"). With no row
        # here the preset inherited ``expected_gpu_seconds`` -- the whole 7200 s
        # session ceiling -- so /api/wallet/estimate answered $12.5827
        # (reproduced on ca36d70), and the gate in shared/wallet_guard.py
        # engaged: a submit WOULD have held $15, the cushioned hold clamped to
        # base_hard_cap, on the tier advertised as free. Would, not did -- that
        # is the estimator and the gate traced and re-run in-process, not a
        # completed validate job. Nor would the hold have lapsed unused:
        # ``_interpret_pipeline_return`` reports the container's own
        # ``runtime_seconds`` as gpu_seconds_used
        # (``gpu/modal_client.py::_interpret_pipeline_return``) and
        # shared/jobs.py settles a billed class at that number -- traced through
        # those two functions, not observed on a completed validate run. 0
        # restores the promise: the estimate is $0.0000 and wallet_guard's
        # ``free_run`` branch skips the hold, so with no hold_tx_id
        # shared/jobs.py::_settle_wallet_hold_for_completed_job settles nothing.
        # It skips the HOLD only -- the submit still goes through
        # ``wallet_preflight``, so a frozen wallet is still refused. Free to the
        # CUSTOMER only: modal_app.py's single @app.function takes ``gpu=_GPU``
        # with no branch (modal_app.py:246-248, _GPU = "A100-80GB" at :69), so
        # Ranomics still pays for the container (run_pipeline.py's "validate
        # tier" header).
        # tests/test_free_presets_cost_nothing.py pins the zero estimate, the
        # skipped hold, and the frozen-wallet refusal that survives it.
        tier_gpu_seconds={"validate": 0.0},
    ),
    "esmfold2-design": ToolSpec(
        slug="esmfold2-design",
        gpu_class="H100",
        # ESMFold2 binder design fans out on n_seeds: EACH seed is a separate
        # H100 container (modal_app run_tool .spawn per seed), and one container
        # is one session-capped bill. batch_size (1-6) packs its designs into
        # that SAME container, so it adds no container to pay for. THAT is why
        # COST scales with n_seeds and not with n_designs_total (= n_seeds *
        # batch_size): against designs_per_run_baseline=1, scaling on
        # n_designs_total multiplies the hold by batch_size for containers that
        # do not exist — a 6x OVER-hold at batch_size=6 ($90 vs $15, computed
        # by swapping the scaling_param, not observed in a run).
        #
        # This block used to justify that from a FALSE premise — that batch_size
        # 1-6 "runs its designs inside ONE gradient pass at the SAME wall-clock",
        # and that scaling on n_designs_total would UNDER-hold. Wall clock
        # GROWS with batch size: 3173 s and 3218 s at batch_size=6 against a
        # MEASURED 454.3 s mean at batch_size=1 (n=13) is 6.98x and 7.08x the
        # wall clock for a 6x batch, not 6x (docs/VALIDATION-LOG.md, the
        # 2026-08-23 17:53 UTC row, backfilled 2026-09-15, which supplied the
        # batch-1 anchor that used to be prose here). Whether that growth is
        # FASTER than proportional is UNCONFIRMED and was never measured: the
        # batch-1 runs are on 109/129 aa targets and both batch-6 runs on a
        # 185 aa target, so target length is confounded with batch size across
        # that ratio. Two points in batch size also fit a line exactly, so
        # this is a direction, not a fitted shape -- do not extrapolate it
        # past batch_size=6. And the
        # baseline above makes the second backwards. The container COUNT, which
        # is what this spec prices, was never the thing in question. Where the
        # false premise did damage was the container CEILING sized from it: see
        # tools/esmfold2_design/modal_app.py:_MAX_SESSION_S, now 5400 s.
        #
        # Bootstrap 2400 s/seed = $9.8614, shown as $9.87 (the panel ceils to
        # cents); x1.5 cushion = $14.79, which
        # the worst-case floor below then raises to the $15.00 cap. base_hard_cap
        # ($15) is the per-seed ceiling settle clamps the CHARGE at, reached at
        # ~3650 s of a 5400 s session — so past that point a seed bills flat and
        # Ranomics absorbs the rest. absolute_cap ($1000) still exceeds the
        # N_SEEDS_MAX=64 job ceiling (64 x $15 = $960). Historical p90 replaces
        # the 2400 s bootstrap after >=20 runs. Which DIRECTION it moves the
        # displayed estimate is not knowable yet, and an earlier draft of this
        # comment asserted it would rise. It depends on the batch-size mix of
        # those 20 runs: the only two recorded are batch_size=6 at 3185 s and
        # 3233 s, well ABOVE the bootstrap, but the form's default is batch 3,
        # interpolated at ~1500-1800 s, BELOW it. So the generic 'p90 refines
        # the estimate down' framing used elsewhere in this file may or may not
        # hold here. WAS UNREGISTERED -> the
        # atomic tier fell to the $0.10 / $10 no-spec default and under-held on
        # a max multi-seed run.
        #
        # worst_case_gpu_seconds TRACKS _MAX_SESSION_S and must be edited with
        # it; tests/test_worst_case_hold_floor.py pins the pair, because a stale
        # value here prices a ceiling the container no longer has. It floors the
        # cushioned hold once p90 pulls the estimate below the bootstrap. Unlike
        # proteina/af2 this is a FAN-OUT tool, and the single job-level hold
        # covers ALL n_seeds containers, so worst_case_scales_with_param=True
        # scales the floor by n_seeds — a flat per-seed floor would cover only
        # ONE seed and a p90-shrunk multi-seed job would still under-hold.
        #
        # Moving it 3600 -> 5400 DID move money, which an earlier draft of this
        # comment denied: the 1-seed hold and the per-seed max charge both go
        # $14.79 -> $15.00. $15.00 was also shared/wallet.SIGNUP_CREDIT_USD
        # exactly, which would have refused this tool to any new user who had
        # spent a cent of the free credit; that constant was raised to $20.00
        # in the same change, then cut to $5.00 on 2026-09-28, and removed on
        # 2026-10-23. A $5 minimum top-up does not start this tool
        # (tests/test_signup_credit_covers_smallest_run.py NEEDS_TOPUP). See
        # the cost note on _MAX_SESSION_S.
        expected_gpu_seconds=2400.0,
        designs_per_run_baseline=1,
        scaling_param="n_seeds",
        base_hard_cap_usd=Decimal("15.00"),
        absolute_cap_usd=Decimal("1000.00"),
        worst_case_gpu_seconds=5400.0,
        worst_case_scales_with_param=True,
    ),
    "opendde": ToolSpec(
        slug="opendde",
        gpu_class="H100",
        # OpenDDE is an ATOMIC single-container tool: all seeds * samples run
        # sequentially INSIDE one H100 container physically capped at
        # _MAX_SESSION_S=3600 s (tools/opendde/modal_app.py). So the cost is a
        # FIXED container budget, not a per-design fan-out. scaling_param=None
        # (like alphafold2) prices every job at the worst-case container time:
        # 3600 s * $0.002417/s * 1.70 markup = $14.79, and base_hard_cap ($15)
        # sits just above that. n_designs_total (seeds * samples) is stamped for
        # the job record and packs predictions INTO the fixed budget; it does not
        # move the hold. worst_case_gpu_seconds=3600 FLOORS the cushioned hold at
        # $14.79 so that once historical p90 pulls the DISPLAYED estimate down
        # (>=20 runs), the HOLD still covers a single heavy job that runs the full
        # session — without the floor the p90 branch would shrink the hold and a
        # max-sampler job would under-hold. If a larger complex needs a longer
        # session, bump _MAX_SESSION_S AND these caps AND worst_case_gpu_seconds
        # TOGETHER. (Deviates from the plan's 900 s / n_designs_total / $150 model,
        # which would under-hold a single heavy run on a single container.)
        expected_gpu_seconds=3600.0,
        designs_per_run_baseline=1,
        scaling_param=None,
        base_hard_cap_usd=Decimal("15.00"),
        absolute_cap_usd=Decimal("15.00"),
        worst_case_gpu_seconds=3600.0,
    ),
    "rfd4": ToolSpec(
        slug="rfd4",
        # The GPU its container requests: ``_GPU`` in tools/rfd4/modal_app.py:53.
        # test_wallet_gpu_class_matches_container in
        # tests/test_gpu_class_drift.py pins this field to that one.
        gpu_class="A100-80GB",
        # The section-4.3 runtime fit evaluated at 8 designs -- the default
        # section 4.2 proposes, and what the pipeline falls back to
        # (DEFAULT_NUM_DESIGNS in tools/rfd4/run_pipeline.py, and the value
        # templates/tools/rfd4_form.html pre-fills the count field with):
        # 65 + 12.3 x 8 = 163.4 s
        # (docs/scoping/RFD4-PROTEINA-SCOPE-2026-10-30.md section 4.3). The
        # fit is affine and this field is scaled purely proportionally
        # (``_scale_seconds`` below), so its 65 s fixed term has no field of
        # its own and SOME quote error is unavoidable. Anchoring at the
        # default puts that error in the OVER-quote direction as N rises
        # (N=100 quotes 163.4 x 12.5 = 2042.5 s = $3.57 where the fit predicts
        # 1295 s = $2.26) instead of under-quoting the size most runs use.
        # The MEASURED number behind the fit is rung 3's 159.2 s over eight
        # designs, ~$0.278 to the customer; 163.4 is the fit's value at N=8,
        # not a second measurement. So this constant is a JUDGMENT, not a
        # mechanical fill-in: it buys accuracy at the size most runs use and
        # pays for it with a ~58% over-quote at N=100.
        expected_gpu_seconds=163.4,
        designs_per_run_baseline=8,
        # The design count, under the name six other adapters already stamp
        # (tools/af2/__init__.py:351, boltz2:418, esmfold2_design:227,
        # iggm:394, opendde:463, proteina:756). The pipeline's own job-spec key
        # is ``nsamples`` (``parse_num_designs`` in
        # tools/rfd4/run_pipeline.py); the adapter translates.
        #
        # ``_effective_scaling_value`` looks this key up in the caller's params
        # and falls back to ``designs_per_run_baseline`` when it is ABSENT,
        # without raising -- so if the adapter stopped stamping it, every run
        # of every size would price as the default eight in silence. The
        # adapter landed in step 3 and does stamp it
        # (tools/rfd4/__init__.py:226). So
        # ``test_the_adapter_stamps_the_key_the_wallet_scales_on`` in
        # tests/test_rfd4_pipeline.py:747 RUNS rather than skipping; its skip
        # branch is kept for the adapter file being removed, not because it
        # is expected to fire.
        scaling_param="n_designs_total",
        # Caps: Leo, 2026-11-03, with the ~$0.28 (N=8) and ~$2.26 (N=100)
        # figures in front of him. His numbers, NOT derived from the runtime
        # above. ``compute_hard_cap`` scales the first by
        # ``max(N/8, 1.0)`` and clamps at the second, and $2.00 x (100/8) is
        # exactly $25.00, so from N=100 upward the cap is flat and no longer
        # tracks the design count.
        base_hard_cap_usd=Decimal("2.00"),
        absolute_cap_usd=Decimal("25.00"),
        # The container's own session cap: ``_MAX_SESSION_S = 2700`` passed as
        # ``timeout=_MAX_SESSION_S`` (tools/rfd4/modal_app.py:72,187). The
        # subprocess call at :227-230 is wrapped in a ``try`` whose ``finally``
        # (:231) calls ``_stash_raw`` (:235),
        # so a run that hangs to the ceiling can still deliver designs and bill
        # its actual wall-clock -- which is what the floor branch in
        # ``cushioned_hold_usd`` above exists for. ``_SESSION_CAP_SOURCE`` in
        # tests/test_worst_case_hold_floor.py maps this slug to that container
        # and pins the two numbers to each other. 2700 s is
        # $4.72 at this rate, so the floor clamps to the hard cap and the hold
        # becomes the full $2.00 at default size: a customer needs the cap in
        # balance to start. rfdiffusion and bindcraft reach that same outcome by
        # a different branch -- neither sets a worst case, and the 1.5x cushion
        # on their point estimate clamps to their cap on its own. One container
        # per job (one ``timeout`` on one function, no fan-out), so
        # ``worst_case_scales_with_param`` stays False.
        worst_case_gpu_seconds=2700.0,
    ),
    "germinal": ToolSpec(
        slug="germinal",
        # The GPU its container requests. Must equal the ``_GPU`` literal in
        # tools/germinal/modal_app.py;
        # test_wallet_gpu_class_matches_container in
        # tests/test_gpu_class_drift.py pins this field to that one, and that
        # file fails closed for a container directory with no spec -- which is
        # why this entry lands with the container, not after it.
        gpu_class="A100-80GB",
        # 2940 s = the 10-trajectory baseline, and NOT a measurement. It is
        # shared/pdb_preflight_rules.py::_GERMINAL's envelope evaluated at its
        # own anchor: runtime_base_min 45.0 + runtime_fixed_min 4.0, i.e.
        # (45 + 4) x 60 = 2940 s for runtime_baseline_designs 10. The 45 min
        # is upstream's 2-8 min per-trajectory range (quoted at
        # docs/scoping/GERMINAL-SCOPE-2026-12-16.md:73, for a 130
        # residue target on an H100 80GB) taken at its midpoint and moved to
        # the 120 aa anchor; the 4 min is the cold start plus trajectory 1's
        # JAX compile, which the cached ``germinal_design._af_model`` makes a
        # once-per-run cost rather than a per-trajectory one.
        #
        # EVERY NUMBER HERE IS UPSTREAM'S OR OURS BY JUDGMENT. No Germinal run
        # has executed on this infrastructure, so nothing below is measured.
        # Rung 3 of the ladder in
        # docs/scoping/GERMINAL-SCOPE-2026-12-16.md section 5.3 is what
        # replaces the midpoint with a figure; until it runs, the quote is an
        # estimate carrying upstream's own spread of 4x between the fast and
        # slow ends of its range (2-8 min per trajectory).
        expected_gpu_seconds=2940.0,
        designs_per_run_baseline=10,
        # TRAJECTORIES, under the key six other adapters already stamp.
        # tools/germinal/__init__.py::build_payload writes ``num_designs`` =
        # max_trajectories. Trajectories are the right thing to scale on
        # because they are the only BOUNDED quantity: upstream's loop stops on
        # whichever of max_trajectories / max_passing_designs comes first, and
        # accepted designs are an outcome, not an input. A run that accepts
        # zero designs is a legitimate result of this method
        # (upstream quotes roughly one passing design per GPU hour), so
        # billing accepted designs would mean billing nothing for real GPU
        # work. Section 7 of the scoping document records that reasoning;
        # question 4 of its section 9 is Leo confirming it.
        #
        # ``_effective_scaling_value`` falls back to
        # ``designs_per_run_baseline`` when the key is ABSENT, without
        # raising, so if the adapter stopped stamping it every run of every
        # size would silently price as ten trajectories.
        scaling_param="num_designs",
        # $8.00: the point estimate above is 2940 x 0.001028 x 1.70 = $5.14 to
        # the customer at the A100-80GB rate in shared/wallet.py, and the 1.5x
        # cushion ``cushioned_hold_usd`` applies is $7.71. $8.00 sits just
        # above that, so a default-size run holds its own cushioned estimate
        # rather than clamping early.
        base_hard_cap_usd=Decimal("8.00"),
        # $50.00 bounds a PRICING BUG, not a run. One container is physically
        # capped at _MAX_SESSION_S = 21600 s, which is
        # 21600 x 0.001028 x 1.70 = $37.75 of marked-up compute, so $50 sits
        # above physical and can never clip a legitimate charge.
        absolute_cap_usd=Decimal("50.00"),
        # Deliberately UNSET, unlike rfd4 and opendde. Those price a fixed
        # container budget, so flooring their hold at a full session is
        # correct. Germinal scales on trajectories, and a 4-trajectory pilot
        # must not hold the $37.75 a 40-trajectory run could reach -- that
        # would make the cheapest rung of the ladder the most expensive thing
        # to start, which is the opposite of what the ladder is for. The cost
        # of leaving it unset is that a job which hangs to the 6 h ceiling can
        # bill above its hold; the container's own timeout plus the
        # heartbeat reaper is what bounds that, not this field.
        worst_case_gpu_seconds=None,
    ),
    "mosaic": ToolSpec(
        slug="mosaic",
        # Must match ``_GPU`` in tools/mosaic/modal_app.py (pinned by
        # tests/test_gpu_class_drift.py::test_wallet_gpu_class_matches_container).
        # Unmeasured initial estimate; refine once staging runs land.
        gpu_class="A100-80GB",
        expected_gpu_seconds=1200.0,
        designs_per_run_baseline=4,
        scaling_param="num_designs",
        base_hard_cap_usd=Decimal("5.00"),
        absolute_cap_usd=Decimal("40.00"),
        worst_case_gpu_seconds=None,
    ),
}


def get_tool_spec(tool_slug: str) -> Optional[ToolSpec]:
    """Return the :class:`ToolSpec` for ``tool_slug`` or ``None``."""
    return TOOL_SPECS.get(tool_slug)


def fanout_containers(tool_slug: str, params: Mapping[str, object]) -> float:
    """Containers one job of ``tool_slug`` runs side by side: 1 unless its
    spec sets ``worst_case_scales_with_param``, then the scaling param over
    the baseline (esmfold2-design: ``n_seeds``)."""
    spec = TOOL_SPECS.get(tool_slug)
    if not (
        spec is not None
        and spec.worst_case_scales_with_param
        and spec.scaling_param
        and spec.designs_per_run_baseline > 0
    ):
        return 1.0
    return max(
        _effective_scaling_value(spec, _without_non_finite(dict(params or {})))
        / float(spec.designs_per_run_baseline),
        1.0,
    )


def _without_non_finite(params: Mapping[str, object]) -> dict:
    """Drop NaN/inf caller params so they read as absent (-> the baseline).

    ``float()`` accepts "nan", "inf" and "-inf" by name, and both param
    builders keep whatever it returned (``_wallet_params_from_form`` in
    shared/wallet_guard.py, and the query-arg coercion in blueprints/wallet.py's
    estimate route). A NaN then reaches ``min(Decimal("NaN"), cap)``, which
    raises InvalidOperation. That has always been a 500 on /api/wallet/estimate
    (blueprints/wallet.py returns ``estimate_failed``). The SUBMIT route never
    500'd on it before this change, but not because it handled it: the gate
    caught the raise, set the estimate to 0, and the zero estimate returned
    before ``wallet_preflight`` -- so the submit CLEARED THE GATE with no hold
    and nothing to settle. Only the crash was absent. Now that a free run goes
    through preflight, its ``compute_hard_cap`` call -- outside any try --
    would have made the same input a 500 there instead. This helper is what
    keeps that from being the price of routing free runs through the gate.

    Applied at all three public entry points (``estimated_cost_for_tool``,
    ``compute_hard_cap``, ``cushioned_hold_usd``) rather than inside
    ``_effective_scaling_value``, which the p90 row loop also calls -- there a
    poisoned row must be dropped, not defaulted
    (``test_non_finite_rows_are_filtered_not_percentiled``).

    ``None`` and booleans skip the finiteness test and are KEPT; everything
    else has ``float()`` tried on it, and a value that is not a number at all
    is kept too -- ``"protein_binder"`` raises ValueError, a list or a dict
    raises TypeError, and the one ``except (TypeError, ValueError)`` keeps
    both. Dropped: anything that parses non-finite, whether it arrives as a
    float or as a STRING ("Infinity", a 400-digit numeral), AND an ``int`` too
    large to convert at all, which raises OverflowError rather than returning
    ``inf``. So "finite numbers survive" is not quite the contract: ``10**400``
    is finite and is dropped.

    A dropped SCALING param then prices at the tool's BASELINE, and which way
    that moves the hold depends on the value, so do not read one direction into
    it. Measured on proteina at ``num_designs``, hold before -> after:

        inf / "inf" / 1e400   $60.00 (absolute cap) -> $15.00   LOWER
        -inf                  $15.00 -> $15.00                  unchanged
        nan / "nan" / 10**400 NO HOLD AT ALL -> $15.00           HIGHER

    The last row is the one worth knowing: those values used to RAISE, the gate
    swallowed the raise into a zero estimate, and the old zero-estimate branch
    returned before the wallet was consulted -- so a NaN on the scaling key let
    a submit CLEAR THE GATE with no hold and nothing to settle. On 13 of the 15
    specs, not all of them: ``alphafold2`` and ``opendde`` declare no
    ``scaling_param``, so neither ladder ever reads the SCALING param and
    neither ever raised. Scrubbing closes it on the 13; it loosens only a POSITIVE infinity
    (the table's middle row is the reminder that ``-inf`` was already pricing
    at the baseline). Whether any of this reaches a real run is the adapter's
    decision, and this module asserts nothing about that -- the measurements
    above are of the gate, not of a completed job.

    The CAP is recomputed at settle -- ``shared/jobs.py`` rebuilds the params
    from the job's stored inputs and ``shared/wallet.py::settle_hold``
    re-derives ``compute_hard_cap`` from them -- but do not read that as "the
    charge is unaffected", for two reasons. The settle-side recomputation runs
    this same scrubber, so a dropped param lowers the settle cap too, and
    ``LEAST(p_actual_usd, p_hard_cap_usd)``
    (supabase/migrations/0020_wallet_corrections.sql:188) clamps the actual to
    it before the ledger math -- a settle row is still written, but no row
    records the clamped-off amount. And a smaller hold is a weaker ADMISSION
    test:
    ``try_hold_for_job`` refuses a submit whose hold exceeds the balance
    (supabase/migrations/0035_phase2_remove_daily_cap.sql), so a hold sized off
    the baseline can admit a run the wallet cannot cover, whose overrun the
    ``absorbed_variance`` branch (supabase/migrations/0020_wallet_corrections
    .sql) then books to Ranomics at ``amount_usd = 0``.
    """
    clean: dict = {}
    for key, value in params.items():
        if value is not None and not isinstance(value, bool):
            try:
                if not isfinite(float(value)):  # type: ignore[arg-type]
                    continue
            except OverflowError:
                # An int too large for a float. ``int()`` takes 4300 digits,
                # so ``_wallet_params_from_form`` hands them over intact, and
                # OverflowError is NOT a ValueError -- leaving it uncaught
                # would turn every param key into the crash this helper exists
                # to prevent. Same treatment as an infinity: drop the key.
                continue
            except (TypeError, ValueError):
                pass  # not numeric at all -- keep it.
        clean[key] = value
    return clean


def gpu_class_for_job(
    tool_slug: Optional[str], reported: Optional[str] = None
) -> Optional[str]:
    """GPU class to price one job at: what the run reported, else the spec.

    The estimate and the hold are always priced at ``spec.gpu_class``. The
    settle-side charge prices at whatever the run reported -- but no Modal
    wrapper emits ``gpu_class``/``gpu_sku`` today and nothing stamps one into
    ``inputs._wallet``, so ``reported`` is in practice always ``None`` and
    :func:`shared.wallet.gpu_usd_per_second` used to fall through to
    ``DEFAULT_USD_PER_SECOND`` (the A100-80GB rate) for EVERY tool regardless
    of hardware. That silently billed A10G / A100-40GB work at 80GB prices and
    H100 work below cost, and it decoupled the charge from the quote.

    Falling back to the spec instead makes one declaration -- ``ToolSpec
    .gpu_class`` -- drive the estimate, the hold and the charge together. A
    wrapper that later does report its SKU still wins.

    ``tests/test_gpu_class_drift.py`` pins that declaration to the container's
    own ``_GPU`` for the nine tools whose Modal app lives in this repo (ten
    specs, since the historic ``alphafold2`` alias shares ``af2``'s). For the
    five deployed from llm-proteinDesigner (bindcraft, boltzgen, pxdesign,
    rfantibody, rfdiffusion) it pins against an in-repo mirror instead, which
    does NOT catch both sides drifting from that repo together -- see that
    file's docstring before trusting this one.

    Returns ``None`` for an unregistered slug, which keeps the old
    default-rate behaviour for tools with no spec.
    """
    spec = TOOL_SPECS.get(tool_slug or "")
    if reported:
        # Only if it is a class we can actually price. Modal's own device
        # strings are not rate-card keys: it reports SXM/PCIe part names like
        # "A100-SXM4-40GB", where this card is keyed on "A100-40GB" -- and a
        # miss falls to the default, not to an error. So returning `reported`
        # unchecked means
        # the FIRST wrapper that honestly reports its SKU silently reinstates
        # DEFAULT_USD_PER_SECOND, the exact bug this function exists to close.
        # An unpriceable report loses to the spec rather than to the default.
        if reported in GPU_USD_PER_SECOND:
            return reported
        logger.warning(
            "gpu_class_for_job: %s reported gpu_class=%r which is not on the "
            "rate card; pricing at the spec (%s) instead",
            tool_slug, reported, spec.gpu_class if spec else None,
        )
    return spec.gpu_class if spec is not None else None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def estimated_cost_for_tool(
    user_id: Optional[str],
    tool_slug: str,
    params: Optional[Mapping[str, object]] = None,
) -> Decimal:
    """Return the USD estimate for one job, rounded to 4 decimal places.

    Looks up the per-tool spec, picks the best ``gpu_seconds`` source
    (per-tier override for preview tiers, else historical p90, falling
    back to spec.expected_gpu_seconds), applies parameter scaling,
    converts to USD via the GPU rate card and ``WALLET_MARKUP``, and
    clamps to the parameter-scaled hard cap.

    ``user_id`` is accepted so future implementations can use per-user
    historical data. The current implementation ignores it.
    """
    params = _without_non_finite(dict(params or {}))
    spec = TOOL_SPECS.get(tool_slug)
    # ``.strip()`` as well as ``.lower()``, to agree with the adapter, which
    # strips before matching its preset registry
    # (``tools/proteina/__init__.py::validate``). NOT reachable from a submit:
    # the gate builds its params with
    # ``shared/wallet_guard.py::_wallet_params_from_form``, which stores the
    # stripped string, so a padded preset never arrives here from that path.
    # It arrives from /api/wallet/estimate, whose query-arg coercion does not
    # strip (``blueprints/wallet.py::api_wallet_estimate``), where the cost was
    # a DISPLAYED price of $12.5827 on a preset the adapter runs for free.
    # Prefer symbols to line numbers, especially into a file you are also
    # editing: a line citation goes stale the moment anyone adds a line above
    # its target, and it goes stale silently. Nothing enforces this -- no test,
    # no lint -- so it is a habit, not a guarantee.
    preset = str(params.get("preset") or "").strip().lower()

    if spec is None:
        # Conservative default: pretend the tool is one default A100-80GB minute.
        logger.warning(
            "estimated_cost_for_tool: no TOOL_SPEC for slug=%s", tool_slug
        )
        raw = Decimal("60") * Decimal(str(DEFAULT_USD_PER_SECOND))
        return _quantize_usd(raw * WALLET_MARKUP)

    # Per-tier override, ahead of both history and the bootstrap. Only
    # proteina's free ``validate`` sets one today (0); every other preset
    # falls straight through to the historical p90 lookup. ``is not None``,
    # not truthiness: 0 is the whole point of the override.
    tier_override = spec.tier_gpu_seconds.get(preset)
    if tier_override is not None:
        base_seconds = float(tier_override)
    else:
        base_seconds = _historical_p90_seconds(tool_slug)
        if base_seconds is None:
            base_seconds = float(spec.expected_gpu_seconds)

    scaled_seconds = _scale_seconds(base_seconds, spec, params)
    rate = Decimal(str(GPU_USD_PER_SECOND.get(spec.gpu_class, DEFAULT_USD_PER_SECOND)))
    raw_usd = Decimal(str(scaled_seconds)) * rate
    marked_up = apply_min_charge(raw_usd * WALLET_MARKUP)

    scaled_cap = compute_hard_cap(tool_slug, params)
    estimate = min(marked_up, scaled_cap)
    return _quantize_usd(estimate)


def compute_hard_cap(
    tool_slug: str, params: Optional[Mapping[str, object]] = None
) -> Decimal:
    """Return the parameter-scaled hard cap, clamped to the absolute ceiling.

    Tools without a scaling parameter return ``base_hard_cap_usd``.
    Tools with a scaling parameter return
    ``base_hard_cap_usd * max(actual/baseline, 1.0)`` clamped at
    ``absolute_cap_usd``.
    """
    spec = TOOL_SPECS.get(tool_slug)
    if spec is None:
        # Conservative fallback when the tool is not yet registered.
        return Decimal("10.00")
    params = _without_non_finite(dict(params or {}))
    if not spec.scaling_param:
        return spec.base_hard_cap_usd
    actual = _effective_scaling_value(spec, params)
    scale_factor = max(actual / float(spec.designs_per_run_baseline), 1.0)
    scaled = spec.base_hard_cap_usd * Decimal(str(scale_factor))
    return _quantize_usd(min(scaled, spec.absolute_cap_usd))


def cushioned_hold_usd(
    user_id: Optional[str],
    tool_slug: str,
    params: Optional[Mapping[str, object]] = None,
) -> Decimal:
    """Return the USD amount to HOLD for one job: a cushioned point estimate.

    ``HOLD_CUSHION_MULTIPLIER`` times the point estimate
    (:func:`estimated_cost_for_tool`), clamped to the parameter-scaled hard
    cap (:func:`compute_hard_cap`). The cushion makes the reservation usually
    cover actual, so settle releases the surplus (a clean ledger) instead of
    posting a variance charge; the clamp keeps the hold at or below the tool's
    charge ceiling, where the customer is capped and Ranomics absorbs overage
    regardless, so reserving past it would just lock up wallet funds.

    This sizes the reservation only. The point estimate stays the displayed
    price and the value settle-monitoring reconciles against.
    """
    # Scrubbed here too, not just in the two calls below: the worst-case floor
    # scales by its own ``_effective_scaling_value`` call, where a NaN ratio
    # would reach ``min(Decimal("NaN"), cap)`` and raise on the submit path.
    params = _without_non_finite(dict(params or {}))
    point = estimated_cost_for_tool(user_id, tool_slug, params)
    cap = compute_hard_cap(tool_slug, params)
    hold = HOLD_CUSHION_MULTIPLIER * point
    # Fixed-container floor: a tool that bills actual wall-clock up to a physical
    # session cap can ALWAYS bill its worst case, so the hold must cover it even
    # after historical p90 pulls the point estimate down. Without this the p90
    # branch lowers the HOLD (not just the displayed price) and a single heavy job
    # under-holds. The floor is itself clamped to the hard cap.
    spec = TOOL_SPECS.get(tool_slug)
    if spec is not None and spec.worst_case_gpu_seconds:
        rate = Decimal(str(GPU_USD_PER_SECOND.get(spec.gpu_class, DEFAULT_USD_PER_SECOND)))
        wc_seconds = Decimal(str(spec.worst_case_gpu_seconds))
        # Fan-out tools spawn one physical container per unit of the scaling
        # param, so their JOB-level worst case is one container's cap TIMES the
        # container count. Scale the floor by the same ratio the point estimate
        # uses (see _scale_seconds) so it covers the whole multi-unit job, not
        # just one container. Single-container tools skip this (flag defaults
        # False) and floor at one container.
        wc_seconds *= Decimal(str(fanout_containers(tool_slug, params)))
        floor = wc_seconds * rate * WALLET_MARKUP
        hold = max(hold, min(floor, cap))
    return _quantize_usd(min(hold, cap))


# ---------------------------------------------------------------------------
# Historical lookup
# ---------------------------------------------------------------------------


def _historical_p90_seconds(tool_slug: str) -> Optional[float]:
    """Return a BASELINE-EQUIVALENT p90 ``gpu_seconds``, or ``None``.

    The return value is in the same units as ``spec.expected_gpu_seconds``:
    the seconds a ``designs_per_run_baseline``-sized run takes. The caller
    hands it straight to :func:`_scale_seconds`, which multiplies by
    ``actual / baseline`` — so the two sources are interchangeable and the
    p90 handover cannot move the price by units alone.

    Getting there means normalising PER ROW before taking the percentile.
    The ``tool_jobs_p90`` view percentiles RAW per-job ``gpu_seconds_used``,
    which is a different quantity: a job's seconds depend on how many designs
    that particular job asked for. Feeding a raw p90 into ``_scale_seconds``
    multiplies by the ratio a second time, so the historical price tracked
    the SIZE of past jobs rather than the cost of a design. Measured on prod
    (2026-09-09): rfdiffusion's sample was four 4-design and two 8-design
    runs, and pricing a 10-design campaign chunk off it held $2.75 against a
    $3.34 charge — a debit the wallet absorbs. It errs the other way just as
    easily: every mpnn row is ``num_seq_per_target=50``, so its 36.8 s p90 is
    already a 50-sequence run and got scaled 6.25x again, holding 9.4x the
    real cost. Thirteen of the fifteen specs have a ``scaling_param``, so
    this is not one tool's problem.

    Normalising removes the FIRST-ORDER dependence on job size. It does not
    remove all of it: a run costs a fixed startup plus a per-unit cost, so
    seconds/units reads high for jobs smaller than the one being priced and
    low for jobs larger. Sized on rfdiffusion's measured fit (82.6 s fixed +
    267.1 s per design), pricing a 10-design chunk off a sample of 1-design
    runs is 27% over, off 4-design runs 4.5% over, and off 25-, 100- and
    500-design runs 1.8%, 2.7% and 2.9% UNDER. The residual is bounded by
    the fixed share either way, and the under-side is small and asymptotic,
    but it is not zero -- do not read this as an over-hold guarantee.

    Returns ``None`` — and the caller falls back to the spec constant — when
    the service client is missing, the query fails, or fewer than
    :data:`MIN_HISTORICAL_RUNS` usable rows sit inside the window.
    """
    from .credits import get_service_client  # noqa: PLC0415

    spec = TOOL_SPECS.get(tool_slug)
    if spec is None or spec.designs_per_run_baseline <= 0:
        return None
    client = get_service_client()
    if client is None:
        return None

    # Read the scaling parameter out of ``inputs`` BY PATH rather than
    # selecting the jsonb whole: it carries hotspot lists, preflight payloads
    # and pasted FASTA (median 1.4 KB, max 28 KB per row on prod), and this
    # SELECT is uncached and runs on every /tools/<slug> render. ``preset`` is
    # a real column, so it comes for free.
    columns = ["gpu_seconds_used", "preset"]
    if spec.scaling_param:
        # TWO paths, because adapters disagree about where the scaling
        # parameter lives in the stored ``inputs``. rfdiffusion, mpnn, iggm,
        # bindcraft and rfantibody put it at the top level; af2, colabfold,
        # esmfold and boltz2 nest it under "parameters" (see the validate()
        # return in each tools/<slug>/__init__.py). Reading only the top
        # level leaves those four permanently unresolvable.
        columns.append(f"units:inputs->>{spec.scaling_param}")
        columns.append(f"nested_units:inputs->parameters->>{spec.scaling_param}")
        # IgGM's affinity_maturation runs one pass per masked position per
        # sample; the stored job spec carries the pre-computed product, which
        # is exactly the stored-job shape ``_effective_scaling_value`` prefers.
        columns.append("total_passes:inputs->>total_passes")

    cutoff = datetime.now(timezone.utc) - timedelta(days=HISTORICAL_LOOKBACK_DAYS)
    try:
        query = (
            client.table("tool_jobs")
            .select(",".join(columns))
            .eq("tool", tool_slug)
            .eq("status", "succeeded")
            .gt("gpu_seconds_used", 0)
            .gte("created_at", cutoff.isoformat())
        )
        if spec.tier_gpu_seconds:
            # Server-side, so the _HISTORICAL_ROW_CAP window below is spent on
            # rows that can actually price something. Filtering these out in
            # Python instead would still let them fill the newest 500: once
            # more than 480 of the newest 500 were free ``validate`` runs,
            # fewer than MIN_HISTORICAL_RUNS paid rows would survive, the p90
            # would switch off, and the price would snap back to the 7200 s
            # bootstrap -- 13.0x the p90 quote on the sample in
            # tests/test_wallet_estimates.py (0.9664 -> 12.5827). How fast a
            # free tier actually accumulates rows is not measured here.
            query = query.not_.in_("preset", sorted(spec.tier_gpu_seconds))
        response = (
            query
            .order("created_at", desc=True)
            .limit(_HISTORICAL_ROW_CAP)
            .execute()
        )
        rows = getattr(response, "data", None) or []

        per_unit: list[float] = []
        for row in rows:
            seconds = _safe_float(row.get("gpu_seconds_used"), 0.0)
            if seconds <= 0:
                continue
            # No preset filter here: the server-side ``not.in`` above already
            # removed the free-tier rows, and no CODE PATH writes a preset it
            # could miss on case or padding: ``shared/jobs.py::create_job`` is
            # the sole inserter, its three callers pass ``preset.slug``
            # (blueprints/tools.py, resolved by the exact-match
            # ``ToolAdapter.preset_for``), the literal "standalone"
            # (blueprints/jobs.py) and ``campaign.preset`` (compute_campaigns,
            # itself gated through ``preset_for``), and no UPDATE touches the
            # column. A Python-side repeat of the same condition lived here for
            # one round and was deleted once that sweep came back clean.
            # What the sweep covers is the writers, not the table: it does not
            # prove some historical or hand-written row is canonical, only that
            # nothing in this repo can add one.
            if spec.scaling_param:
                # Top-level key first, then the nested one. When NEITHER
                # resolves, _effective_scaling_value falls back to the
                # baseline -- and for the tools that actually reach here that
                # is exact rather than a guess: af2, colabfold and esmfold
                # omit the parameter only on their standalone preset, which
                # really is one unit, and their baseline is 1.
                #
                # DROPPING those rows instead was tried and is worse. It
                # leaves the sample made of batch rows only, whose per-unit
                # cost is lower (warm container, amortised load), so the p90
                # stops seeing the expensive standalone tier: on 25 batch
                # rows at 1200 s/40 records plus standalone rows at 120 s it
                # reads 30 s/fold against a real 120. For COLABFOLD and
                # ESMFOLD that lands the hold under the charge ($0.0546
                # against $0.1457 on that sample) and reopens the
                # variance-debit path this function exists to keep shut. af2
                # is immune only because worst_case_gpu_seconds floors its
                # hold at the cap -- do not read af2 as the example here.
                #
                # The cost of keeping them: one p90 now spans two cost tiers,
                # and a 90th percentile sits on the expensive one, so a large
                # BATCH job prices off the standalone rate whenever standalone
                # rows fill the top decile -- a tenth of the sample plus about
                # one row (11 of 100; exactly 10 of 100 still interpolates
                # between the tiers). Below that the p90 drops into the batch
                # block. That is an over-hold, and still nearer the truth than
                # the spec constant it replaces.
                #
                # boltzgen is the one tool the default is genuinely wrong
                # for: it records no design count anywhere in ``inputs``
                # (the campaign key is ``budget``), so its p90 stays raw and
                # is scaled a second time downstream. That predates this
                # change and is unchanged by it; closing it needs the adapter
                # to store the count.
                raw_units = row.get("units")
                if raw_units is None:
                    raw_units = row.get("nested_units")
                units = _effective_scaling_value(
                    spec,
                    {
                        spec.scaling_param: raw_units,
                        "preset": row.get("preset"),
                        "total_passes": row.get("total_passes"),
                    },
                )
            else:
                # Flat tool: ``_scale_seconds`` never scales it, so the raw
                # seconds ARE the baseline-equivalent figure. The baseline is
                # known here, not inferred.
                units = float(spec.designs_per_run_baseline)
            if units <= 0:
                continue
            # Filter the ROWS, not the percentile: sorted() is not NaN-safe,
            # so a single NaN reorders the sample arbitrarily and the cut
            # point lands on a real but wrong value rather than on NaN, while
            # +inf survives a >0 check and pegs the estimate to the cap.
            #
            # Testing the QUOTIENT rather than its operands covers both in one
            # check, and covers what the operands cannot: two finite positive
            # numbers still divide to +inf on overflow (1e300 / 5e-324) or to
            # 0.0 on underflow (1e-300 / 1e308, which the estimator would
            # accept as a price, since it only rejects None). A NaN or inf
            # operand propagates into the quotient and is caught here too --
            # the ``units <= 0`` test above only exists to keep the division
            # itself from raising.
            value = seconds / units
            if not isfinite(value) or value <= 0:
                continue
            per_unit.append(value)
    except Exception:
        # The row loop is INSIDE the try on purpose: this runs on every
        # public /tools/<slug> render, and an unexpected row shape escaping
        # here would 500 the page rather than fall back to the spec constant.
        logger.warning(
            "Could not read tool_jobs history for %s", tool_slug, exc_info=True
        )
        return None

    if len(per_unit) < MIN_HISTORICAL_RUNS:
        return None
    # ``method="inclusive"`` is the R-7 interpolation Postgres' own
    # ``percentile_cont(0.9)`` uses, so the figure matches what the
    # ``tool_jobs_p90`` view would report for the same list.
    p90_per_unit = quantiles(per_unit, n=10, method="inclusive")[8]
    return p90_per_unit * float(spec.designs_per_run_baseline)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iggm_mask_count(params: Mapping[str, object]) -> int:
    """Count masked (X) positions in the pasted antibody FASTA.

    The estimator receives the raw form, so ``params['fasta']`` is the
    antibody design FASTA (headers + sequence lines, X = design mask, no
    antigen record). Count X only on sequence lines. Returns 0 when the FASTA
    is absent (e.g. the live GET preview passes only query args) — the caller
    then falls back to the raw sample count.
    """
    fasta = params.get("fasta")
    if not isinstance(fasta, str) or not fasta:
        return 0
    # Uppercase before counting: ``tools.iggm.validate`` uppercases the FASTA
    # before computing n_masked (and design.py runs on the uppercased sequence),
    # so a lowercase ``x`` mask is a real design position. Counting only "X" here
    # would under-hold whenever the user typed lowercase masks.
    return sum(
        line.upper().count("X") for line in fasta.splitlines()
        if not line.lstrip().startswith(">")
    )


def _effective_scaling_value(spec: ToolSpec, params: Mapping[str, object]) -> float:
    """The scaling-parameter value, with tool-specific expansion applied.

    Almost every tool runs one inference pass per unit of its scaling
    parameter, so the raw value is used directly. IgGM's ``affinity_maturation``
    is the exception: it runs one pass PER masked position PER sample, so the
    true compute is ``num_samples * n_masked``. Scaling on raw ``num_samples``
    there would under-hold by the mask-count factor, so we expand it to mirror
    ``tools.iggm.validate`` (both derive the same product from the same inputs).

    Two callers pass different ``params`` shapes: the submit-time hold passes the
    raw form (has ``fasta`` but no ``total_passes``), while settle/estimate on a
    stored job passes the job_spec (has the pre-computed ``total_passes`` but the
    FASTA only as a parsed list, no top-level ``fasta`` string). Prefer the
    stored ``total_passes`` when present — it is the authoritative pass count —
    then fall back to deriving it from the FASTA mask count.

    The scaling key is read top-level first (the submit form), then under
    ``parameters`` (a stored job: tools/boltz2/__init__.py::validate nests
    ``n_designs_total`` there, as af2/colabfold/esmfold do on batch).
    Pinned by tests/test_wallet_scaling_nested.py."""
    value = params.get(spec.scaling_param)
    nested = params.get("parameters")
    if value is None and isinstance(nested, Mapping):
        value = _without_non_finite(nested).get(spec.scaling_param)
    raw = _safe_float(value, spec.designs_per_run_baseline)
    # No non-finite guard HERE: the p90 row loop calls this with row-derived
    # params, where a NaN must survive to be DROPPED by the isfinite check
    # further down rather than become a plausible number that shifts the
    # percentile (test_non_finite_rows_are_filtered_not_percentiled). Caller
    # params are scrubbed by ``_without_non_finite`` at the three public entry
    # points instead.
    # ``.strip().lower()`` to match how estimated_cost_for_tool reads the same
    # key. Every reading of ``preset`` in this module is pricing-side (a dict
    # lookup there, a comparison here), so the risk is not "prices
    # as one preset and runs as another" -- what RUNS is the adapter's call --
    # but that one padded value prices under one preset's rules and scales
    # under another's.
    if spec.slug == "iggm" and str(params.get("preset") or "").strip().lower() == "affinity_maturation":
        stored = params.get("total_passes")
        if stored is not None:
            val = _safe_float(stored, 0.0)
            if val > 0:
                return val
        n_masked = _iggm_mask_count(params)
        if n_masked > 0:
            return raw * n_masked
    if spec.slug == "mosaic" and str(params.get("preset") or "").strip().lower() == "contrastive":
        # Mode B evaluates both target and counter-target complexes in each
        # gradient step and final prediction (~2x compute per design).
        return raw * 2.0
    return raw


def _scale_seconds(
    base_seconds: float, spec: ToolSpec, params: Mapping[str, object]
) -> float:
    """Scale a baseline gpu_seconds value by the relevant parameter ratio."""
    if not spec.scaling_param:
        return float(base_seconds)
    actual = _effective_scaling_value(spec, params)
    if spec.designs_per_run_baseline <= 0:
        return float(base_seconds)
    ratio = max(actual / float(spec.designs_per_run_baseline), 1.0)
    return float(base_seconds) * ratio


def _safe_float(value: object, default: float) -> float:
    """Best-effort numeric coercion. Returns ``default`` on failure.

    Non-finite values are NOT a failure here and must not be defaulted: this
    is also how the p90 reads ``tool_jobs`` rows, where a NaN or +inf row has
    to be DROPPED rather than turned into a plausible number that changes the
    percentile (see ``test_non_finite_rows_are_filtered_not_percentiled``).
    Caller params are scrubbed by ``_without_non_finite`` instead, which also
    means ``OverflowError`` does not belong here: it was added and removed
    again once a sweep showed the arm is never entered. Caller values are
    dropped by the scrubber first, and the row values are bounded by their
    column types -- ``gpu_seconds_used`` is an ``integer``
    (supabase/migrations/0005_tool_jobs.sql:40) and the ``inputs->>`` reads are
    TEXT, where ``float()`` of a long numeral returns ``inf`` rather than
    raising.
    """
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _quantize_usd(value: Decimal) -> Decimal:
    """Round a Decimal to 4 decimal places, banker rounding flipped to half-up."""
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
