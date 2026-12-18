"""BindCraft tool adapter.

Modal app: ``ranomics-bindcraft-prod``. GPU: A100-80GB.
4-hour max session — pilot tier uses the webhook-only flow so the
caller can close the tab and receive the final results by email.

BindCraft is structure-based de novo binder design built on
JAX + AlphaFold2 multimer + ColabDesign. Every run requires a
caller-supplied target PDB (``requires_pdb=True``). The only preset
shipped is ``pilot`` (caller-controlled ``num_designs`` 1-500,
default 4 -- the range :func:`validate` below enforces at :83).
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from tools.base import (
    Preset,
    ToolAdapter,
    parse_design_controls,
    parse_hotspot_residues,
    parse_target_chains,
    register,
)


# ---------------------------------------------------------------------------
# Design controls (seed + sequence-design knobs)
# ---------------------------------------------------------------------------
# Read at the pinned upstream commit (docker/bindcraft/Dockerfile.modal:56-60,
# cytokineking/FreeBindCraft at 5a469149):
#
#   seed             bindcraft.py:94 takes ``--seed``, default None, and seeds
#                    numpy's global RNG only when it is not None
#                    (bindcraft.py:117-118). That one call fixes the whole
#                    per-trajectory sequence, because each trajectory's own
#                    seed is then drawn from that RNG (bindcraft.py:553-554)
#                    and stamped into every design's filename
#                    (bindcraft.py:586, ``_l<length>_s<seed>``). So BindCraft
#                    already RECORDS its seeds; this is what finally lets a
#                    caller CHOOSE them, and so repeat a run or deliberately
#                    vary it.
#
# The three below are keys of the advanced-settings JSON
# (settings_advanced/default_4stage_multimer.json at the same commit), not
# command-line flags, so they travel as ``advanced_overrides`` and are applied
# by the container's existing JSON patch, which only touches keys the default
# already has.
#
#   num_seqs         default 20, ceiling 32 -- 1.6x. A CEILING on the MPNN
#                    sequences designed and AF2-validated per trajectory, not
#                    a count that is always reached: the loop stops as soon as
#                    ``accepted_mpnn >= max_mpnn_sequences`` (bindcraft.py:988;
#                    ``max_mpnn_sequences`` is 2 in the pinned advanced
#                    defaults, fbc_advanced.json:40). So raising it costs GPU
#                    time only on trajectories whose sequences keep failing
#                    the filters, where the worst case is this many
#                    validations instead of 20. The wallet estimate scales on
#                    the TRAJECTORY count alone (``TOOL_SPECS["bindcraft"]``),
#                    so that worst case is unquoted and the charge clamps at
#                    the tool cap, which puts the overrun on Ranomics rather
#                    than the customer. The ceiling is a judgment on that, not
#                    a measurement.
#   sampling_temp    default 0.1. MPNN sampling temperature: higher is more
#                    sequence diversity per backbone and lower average score.
#   backbone_noise   default 0.00. Noise added to the backbone during sequence
#                    design.
_CONTROLS: dict[str, tuple] = {
    "seed": ("int", 0, 2**31 - 1),
    "num_seqs": ("int", 1, 32),
    "sampling_temp": ("float", 0.0001, 1.0),
    "backbone_noise": ("float", 0.0, 1.0),
}

# The controls that are advanced-settings keys rather than CLI flags.
_ADVANCED_CONTROLS = ("num_seqs", "sampling_temp", "backbone_noise")


def validate(
    form: Mapping[str, Any], files: Mapping[str, Any]
) -> tuple[Optional[dict], Optional[str]]:
    """Coerce form fields into the Kendrew BindCraft job_spec shape."""
    preset = (form.get("preset") or "").strip()
    if preset != "pilot":
        return None, "Pick a preset."

    # BindCraft's pipeline has always passed target_chain straight through to
    # its "chains" setting, so "A,B" already worked end to end there — this
    # form layer was the only thing rejecting chain-prefixed hotspots.
    # Upstream BindCraft documents both: "chains -> which chains to target"
    # and "target_hotspot_residues -> ... chain specific `A1-10,B1-20`".
    target_chain = (form.get("target_chain") or "A").strip()
    if not target_chain:
        return None, "Target chain is required."

    target_chains = parse_target_chains(target_chain)
    if not target_chains:
        return None, "Target chain is required."
    # Per TOKEN, not per string: a whole-string cap of 4 admitted "A,B" but
    # rejected "A,B,C", silently capping every target at two chains.
    for cid in target_chains:
        if len(cid) > 4:
            return None, f"Chain id {cid!r} is too long (max 4 characters)."

    hotspot_residues, err = parse_hotspot_residues(
        form.get("hotspot_residues") or "", target_chains
    )
    if err:
        return None, err

    try:
        binder_length_min = int(form.get("binder_length_min") or 50)
        binder_length_max = int(form.get("binder_length_max") or 100)
    except ValueError:
        return None, "Binder length must be whole numbers."

    if binder_length_min < 50:
        return None, "binder_length_min must be >= 50."
    if binder_length_max > 150:
        return None, "binder_length_max must be <= 150."
    if binder_length_min > binder_length_max:
        return None, "binder_length_min must be <= binder_length_max."

    raw_num_designs = (form.get("num_designs") or "4").strip()
    try:
        num_designs = int(raw_num_designs)
    except ValueError:
        return None, "num_designs must be a whole number."
    # Tier-collapse PR: raised the per-job cap from 24 to 500. BindCraft
    # designs are expensive (~10 min each on A100-80GB -- job 1c4d5803
    # billed 1170 GPU-s for 2 designs, reconciled against the wallet
    # ledger in meta.py's worked-example header), so the wallet $500
    # hard cap typically constrains real campaigns long before this
    # validator's ceiling. Bigger campaigns top up the wallet.
    if num_designs < 1 or num_designs > 500:
        return None, "num_designs must be between 1 and 500."

    controls, cerr = parse_design_controls(form, _CONTROLS)
    if cerr:
        return None, cerr

    return (
        {
            "preset": preset,
            # Canonical comma form regardless of what the user typed:
            # both separators are accepted at this boundary, exactly one
            # is emitted, so no container has to guess.
            "target_chain": ",".join(target_chains),
            "hotspot_residues": hotspot_residues,
            "binder_length_min": binder_length_min,
            "binder_length_max": binder_length_max,
            "num_designs": num_designs,
            # Flat, not nested: ``clone_from`` refills the form from
            # ``job.inputs`` and can only restore a scalar. ``build_payload``
            # is where the three advanced-settings keys are split out.
            **controls,
        },
        None,
    )


def build_payload(inputs: dict, presigned_url: str) -> dict:
    """Build the Kendrew job_spec BindCraft's run_pipeline.py expects.

    The target PDB presigned URL is forwarded separately by the
    generic submit route, so it is not embedded in this dict.
    """
    controls = {k: inputs[k] for k in _CONTROLS if inputs.get(k) is not None}
    # Three of the four controls are advanced-settings KEYS, not CLI flags, so
    # they travel as the ``advanced_overrides`` dict the container already
    # knows how to apply -- a JSON patch that only touches keys the default
    # settings already carry
    # (docker/bindcraft/run_pipeline.py::_write_patched_advanced).
    advanced = {k: controls.pop(k) for k in _ADVANCED_CONTROLS if k in controls}
    parameters = {
        "binder_length": {
            "min": inputs["binder_length_min"],
            "max": inputs["binder_length_max"],
        },
        "num_designs": inputs["num_designs"],
        # Absent unless the caller set one, so an ordinary submit builds the
        # parameters dict it built before.
        **controls,
    }
    if advanced:
        parameters["advanced_overrides"] = advanced
    return {
        "target_chain": inputs["target_chain"],
        "hotspot_residues": inputs["hotspot_residues"],
        "parameters": parameters,
    }


adapter = ToolAdapter(
    slug="bindcraft",
    label="BindCraft",
    blurb=(
        "Upload your target structure, mark the residues you want "
        "gripped, and get back new mini-proteins of 50 to 150 residues "
        "built to grip them, already refolded and filtered. Results "
        "are emailed when they finish."
    ),
    presets=(
        Preset(
            slug="pilot",
            label="Your target, a small batch on a small target",
            description=(
                "BindCraft against your uploaded PDB. "
                "Pick 1 to 500 trajectories. Start with a small batch "
                "(4 trajectories) to confirm your target and hotspots, "
                "then scale up. A batch too long for the limit one run "
                "is stopped at is refused when you submit it, and the "
                "refusal names a count that fits — about "
                "5 trajectories on a 320-residue target, 2 on a 500-residue "
                "one. A small target is not refused at any count: batches run "
                "in groups of 6, and 6 trajectories fit the limit up to about "
                "300 residues. "
                "Results emailed on completion."
            ),
            requires_pdb=True,
            long_running=True,
        ),
    ),
    validate=validate,
    build_payload=build_payload,
    design_controls=tuple(_CONTROLS),
    requires_pdb=True,
    form_template="tools/bindcraft_form.html",
    results_partial="tools/bindcraft_results.html",
)

register(adapter)
