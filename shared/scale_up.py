"""The "Run more candidates" offer on a finished job."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

SUGGESTED_COUNT = 100

# Tools whose whole validator range runs as one job, so no count is ever sent to
# a full-size run. iggm: tools/iggm/__init__.py caps samples at NUM_SAMPLES_MAX,
# which its MAX_TOTAL_PASSES comment sizes to fit one session. Its campaign
# ceiling (compute_campaigns._CHUNK_SIZE_OVERRIDE) is a lower, pricing-derived
# chunk size; gating on it would reprice single runs of 41-100 samples.
SINGLE_JOB_TOOLS = frozenset({"iggm", "germinal", "mosaic"})

# tool -> (the input key that carries the candidate count, the most one run takes)
SCALE_UP: dict[str, tuple[str, int]] = {
    "bindcraft": ("num_designs", 100),
    "pxdesign": ("num_designs", 100),
    "rfantibody": ("num_designs", 100),
    "rfdiffusion": ("num_designs", 100),
    "proteina": ("num_designs", 100),
    "iggm": ("num_samples", 100),
    "mpnn": ("num_seq_per_target", 100),
    # tools/boltzgen/__init__.py refuses a budget above 50.
    "boltzgen": ("budget", 50),
    # tools/esmfold2_design/__init__.py N_SEEDS_MAX.
    "esmfold2-design": ("n_seeds", 64),
    # tools/germinal/__init__.py _MAX_TRAJECTORIES = 40.
    "germinal": ("num_designs", 40),
    # tools/mosaic/__init__.py: 16 in single_target, 8 in contrastive (override below).
    "mosaic": ("num_designs", 16),
}

# Preset-specific max-count overrides when a tool enforces a tighter cap on
# one preset (e.g. Mosaic contrastive mode is capped at 8 designs vs 16).
_PRESET_SCALE_UP_CAP: dict[tuple[str, str], int] = {
    ("mosaic", "contrastive"): 8,
}


def max_count_for(tool: str, preset: Optional[str] = None) -> int:
    """Maximum single-run candidate count for ``(tool, preset)``."""
    if preset:
        override = _PRESET_SCALE_UP_CAP.get((tool, str(preset).strip()))
        if override is not None:
            return override
    entry = SCALE_UP.get(tool)
    return entry[1] if entry is not None else SUGGESTED_COUNT


# Fold predictors get an offer too, so a successful fold is not a dead end.
# The step is the one the results partials already link to unpriced: feed the
# predicted structure into ProteinMPNN (shared/resample.py). Count and defaults
# come from shared.resample.RESAMPLE_MPNN_DEFAULTS, which is what the form
# prefill actually applies, so the quote prices the run the button opens.
FOLD_TOOLS: frozenset[str] = frozenset({"af2", "colabfold", "esmfold"})


@dataclass(frozen=True)
class ScaleUp:
    tool: str
    count: int
    clamped: bool
    # "split"  — via /campaigns/new
    # "single" — clone this tool's form with the count raised
    # "resample" — open the MPNN form on this job's predicted structure
    # "clone"  — clone this tool's form, count unchanged
    route: str
    price_usd: Decimal
    price_display: str
    topup_usd: int  # 0 when the balance covers the price
    offer_text: str = ""  # sentence after "Want more?"; count-based when blank
    cta_text: str = ""  # button label; count-based when blank


def topup_usd(price, balance) -> int:  # noqa: ANN001
    """Whole dollars the balance is short of ``price``, rounded up; 0 if none."""
    short = Decimal(str(price)) - Decimal(str(balance))
    return max(0, math.ceil(short))


def _current_count(inputs: dict, key: str) -> int:
    try:
        return int(inputs.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _stored_count(inputs: dict) -> int:
    """How many designs the job actually ran, from its stored inputs.

    The batch adapters record the count one level down, under ``parameters``
    (tools/af2/__init__.py:351, tools/colabfold/__init__.py:337,
    tools/esmfold/__init__.py:231, tools/boltz2/__init__.py:418). None of them
    writes it at the top level, so a flat read returns 0 and prices a batch of
    any size as a single design. Pinned by
    tests/test_scale_up.py::test_clone_offer_prices_the_stored_batch_size.
    """
    nested = inputs.get("parameters")
    if isinstance(nested, dict):
        count = _current_count(nested, "n_designs_total")
        if count:
            return count
    records = inputs.get("batch_records") or inputs.get("binder_sequences")
    if isinstance(records, list) and records:
        return len(records)
    return _current_count(inputs, "n_designs_total")


def _offer(
    user_id: str, *, tool: str, count: int, route: str, params: dict,
    offer_text: str, cta_text: str,
) -> Optional[ScaleUp]:
    """Price ``params`` for ``tool`` and wrap it as an offer."""
    from shared import compute_campaigns as cc  # noqa: PLC0415
    from shared.wallet import get_or_create_wallet  # noqa: PLC0415
    from shared.wallet_estimates import (  # noqa: PLC0415
        cushioned_hold_usd,
        estimated_cost_for_tool,
    )

    price = estimated_cost_for_tool(user_id, tool, params)
    # The submit reserves the cushioned hold, not the estimate
    # (shared/wallet_guard.py), so the top-up figure has to clear that.
    needed = cushioned_hold_usd(user_id, tool, params)
    wallet = get_or_create_wallet(user_id) or {}
    balance = Decimal(str(wallet.get("balance_usd") or 0))
    return ScaleUp(
        tool=tool,
        count=count,
        clamped=False,
        route=route,
        price_usd=price,
        price_display=cc.display_cost_usd(price),
        topup_usd=topup_usd(needed, balance),
        offer_text=offer_text,
        cta_text=cta_text,
    )


def _next_step(user_id: str, job) -> Optional[ScaleUp]:  # noqa: ANN001
    """The offer for a tool with no candidate count to raise, or None.

    A fold that produced a structure points at MPNN sequence design on it;
    everything else here points at another run of the same shape. Both open a
    form the existing prefill already fills (``?resample_from=`` and
    ``?clone_from=`` in blueprints/tools.py::tool_form), so the gates here
    mirror that route's: a resample needs the predicted PDB the token resolver
    decodes, a clone needs nothing beyond the job.
    """
    from shared.feature_flags import tool_enabled  # noqa: PLC0415
    from shared.resample import (  # noqa: PLC0415
        RESAMPLE_DESTINATION,
        RESAMPLE_MPNN_DEFAULTS,
        can_resample,
    )

    if job.tool in FOLD_TOOLS and can_resample(job.tool):
        has_pdb = bool(((job.result or {}).get("pdb_b64") or "").strip())
        if has_pdb and tool_enabled(RESAMPLE_DESTINATION):
            count = int(RESAMPLE_MPNN_DEFAULTS["num_seq_per_target"])
            return _offer(
                user_id,
                tool=RESAMPLE_DESTINATION,
                count=count,
                route="resample",
                params=dict(RESAMPLE_MPNN_DEFAULTS),
                offer_text=(
                    f"Design {count} sequences on the structure you just "
                    f"predicted, with ProteinMPNN"
                ),
                cta_text=f"Design {count} sequences",
            )
    # Everything else here has no structure to hand on and no count field the
    # card can raise, so the offer is another run of the same shape. The
    # ``?clone_from=`` prefill copies the whole stored input
    # (blueprints/tools.py:1227), and for boltz2 that includes the pasted
    # ``binder_sequences`` list, so the quote prices the batch the form will
    # actually carry rather than a round number the user never submits.
    if (job.tool in FOLD_TOOLS or job.tool == "boltz2") and tool_enabled(job.tool):
        inputs = {k: v for k, v in (job.inputs or {}).items()
                  if not k.startswith("_")}
        count = max(1, _stored_count(inputs))
        screening = job.tool == "boltz2"
        if count == 1:
            offer_text = (
                "Screen another binder against the same target" if screening
                else "Fold another structure on the same settings"
            )
            cta_text = "Screen another" if screening else "Fold another"
        else:
            offer_text = (
                f"Screen another {count} binders against the same target"
                if screening
                else f"Fold another {count} on the same settings"
            )
            cta_text = f"Screen {count} more" if screening else f"Fold {count} more"
        return _offer(
            user_id,
            tool=job.tool,
            count=count,
            route="clone",
            params={
                **inputs,
                "n_designs_total": count,
                "preset": job.preset or "standalone",
            },
            offer_text=offer_text,
            cta_text=cta_text,
        )

    return None


def full_size_plan(tool: str, count: int, preset: str):  # noqa: ANN201
    """The full-size run ``count`` designs of ``tool`` would start, or None.

    None when the tool is gated off, the preset is refused, or
    ``plan_chunks`` refuses the size. The result-page offer below and the
    tool form's estimate (blueprints/wallet.py::api_wallet_estimate) both
    price an over-ceiling count from this plan's ``budget_usd``.
    """
    from blueprints.campaigns import campaign_preset_refusal  # noqa: PLC0415
    from shared import compute_campaigns as cc  # noqa: PLC0415

    if cc.campaign_tool_gated_off(tool) or campaign_preset_refusal(tool, preset):
        return None
    try:
        return cc.plan_chunks(tool, count, preset)
    except ValueError:
        return None


def over_ceiling_count(tool: str, params: dict, preset: str) -> Optional[int]:
    """The count in ``params`` when it needs a full-size run, else None.

    The count is read from the tool's full-size design field
    (``compute_campaigns.design_param_key``: boltzgen's is ``budget``). None
    for ``SINGLE_JOB_TOOLS``, and when the preset cannot run full-size
    (``campaign_preset_refusal``), since the single job is then the only
    route. The submit backstop
    (blueprints/tools.py::_single_container_refusal) and the form estimate
    (blueprints/wallet.py::api_wallet_estimate) both call this.
    """
    from blueprints.campaigns import campaign_preset_refusal  # noqa: PLC0415
    from shared import compute_campaigns as cc  # noqa: PLC0415

    key = cc.design_param_key(tool)
    if key is None or tool in SINGLE_JOB_TOOLS or campaign_preset_refusal(tool, preset):
        return None
    try:
        count = int(str(params.get(key)).strip())
    except ValueError:
        return None
    return count if count > cc.single_container_ceiling(tool) else None


def quote(user_id: str, job) -> Optional[ScaleUp]:  # noqa: ANN001
    """The offer for ``job``, or None when there is nothing to offer."""
    from shared import compute_campaigns as cc  # noqa: PLC0415
    from shared.feature_flags import tool_enabled  # noqa: PLC0415
    from shared.jobs import candidate_records  # noqa: PLC0415
    from shared.wallet import get_or_create_wallet  # noqa: PLC0415
    from shared.wallet_estimates import (  # noqa: PLC0415
        cushioned_hold_usd,
        estimated_cost_for_tool,
    )

    if job.status != "succeeded" or job.preset == "validate":
        return None
    entry = SCALE_UP.get(job.tool)
    if entry is None:
        return _next_step(user_id, job)
    if not candidate_records(job.result):
        return None
    if not tool_enabled(job.tool):
        return None
    key, _default_max = entry
    preset = job.preset or "pilot"
    max_count = max_count_for(job.tool, preset)
    inputs = {k: v for k, v in (job.inputs or {}).items() if not k.startswith("_")}
    count = min(SUGGESTED_COUNT, max_count)
    if _current_count(inputs, key) >= count:
        return None

    split = job.tool in cc.SUPPORTED_TOOLS and count > cc.single_container_ceiling(job.tool, preset)
    if split and job.tool in SINGLE_JOB_TOOLS:
        from blueprints.campaigns import campaign_preset_refusal  # noqa: PLC0415

        # iggm maturation runs samples x masked positions passes, so the
        # validator (MAX_TOTAL_PASSES) refuses this count unless one position
        # is masked. No offer, as before this exemption.
        if campaign_preset_refusal(job.tool, preset):
            return None
        split = False
    if split:
        plan = full_size_plan(job.tool, count, preset)
        if plan is None:
            return None
        price = plan.budget_usd
        # The start gate (cc.campaign_preauth) needs the first batch, which can
        # exceed the whole estimate when a run has fewer pieces than slots.
        needed = max(price, cc.first_wave_hold_usd(plan, cc.launch_concurrency_for(job.tool)))
        route = "split"
    else:
        params = {**inputs, key: count, "preset": preset}
        price = estimated_cost_for_tool(user_id, job.tool, params)
        # The submit reserves this, not the estimate (shared/wallet_guard.py).
        needed = cushioned_hold_usd(user_id, job.tool, params)
        route = "single"

    wallet = get_or_create_wallet(user_id) or {}
    balance = Decimal(str(wallet.get("balance_usd") or 0))
    # Germinal buys trajectories (attempts), not guaranteed accepted candidates
    # (tools/germinal/meta.py, templates/tools/germinal_form.html), so name the
    # unit honestly rather than falling back to "candidates".
    offer_text = (
        f"Run {count} trajectories on the same target"
        if job.tool == "germinal"
        else ""
    )
    cta_text = f"Run {count} trajectories" if job.tool == "germinal" else ""
    return ScaleUp(
        tool=job.tool,
        count=count,
        clamped=max_count < SUGGESTED_COUNT,
        route=route,
        price_usd=price,
        price_display=cc.display_cost_usd(price),
        topup_usd=topup_usd(needed, balance),
        offer_text=offer_text,
        cta_text=cta_text,
    )
