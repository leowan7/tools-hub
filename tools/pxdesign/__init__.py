"""PXDesign tool adapter.

Modal app: ``ranomics-pxdesign-prod``. GPU: A100-80GB.
PXDesign generates binders and validates them with JAX AF2 Initial
Guess (AF2-IG) — real ipTM / pLDDT / pAE scores from the AF2 monomer
model run in initial-guess mode against the target.

Known-good on commit ``5f22eec`` (the cuDNN 9 upgrade). The pilot tier
accepts a caller-supplied target PDB with hotspot residues and runs
real-target binder design on A100-80GB.

Three pilot runs are on record: 8.4 min at 2 designs and 7.7 min at 5
(jobs 816fc4a9 and 79228f03 in docs/VALIDATION-LOG.md), 23.0 min at 25
(``runtime_minutes`` in tools/pxdesign/example/result.json). All three
SUCCEEDED; the same log carries a mini_pilot that ran 75.3 min and then
failed.

Runtime is not ordered by design count: 5 designs ran FASTER than 2, and
the smoke runs in the same log took 16.5 to 17.5 min on a single design.
``_PXDESIGN`` in shared/pdb_preflight_rules.py anchors the runtime
estimator on job 79228f03 and discloses its residuals against the other
two.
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
from tools.pxdesign import meta as _meta  # noqa: F401 — re-export for templates

# Re-export so callers can do ``from tools.pxdesign import paper_citation``.
paper_citation = _meta.paper_citation
paper_url = _meta.paper_url
github_url = _meta.github_url
comparison_one_liner = _meta.comparison_one_liner
example_output_id = _meta.example_output_id


# Optional design controls, all absent by default. Every bound and default
# below was read at the pinned upstream commit
# (docker/pxdesign/Dockerfile.modal:53, PXDESIGN_SHA f7884413):
#
#   seed        -> upstream's ``seeds`` list config
#                  (pxdesign/configs/configs_infer.py, ``"seeds": ListValue([])``).
#                  Unset, pxdesign/runner/pipeline.py:385-387 derives it from
#                  ``time.time_ns()``, so no run is reproducible.
#   N_max_runs  -> pxdesign/runner/cli.py:251 (click, default 1) and
#                  pxdesign/runner/pipeline.py:226 (argparse, default 1). Each
#                  round gets its own seed and its own ``seed_<N>`` output
#                  directory, which is the one place in this stack where
#                  several recorded seeds come out of one job.
#   N_step      -> pxdesign/runner/cli.py:110, default 400.
#   eta_min     -> pxdesign/runner/cli.py:96, default 2.5.
#   eta_max     -> pxdesign/runner/cli.py:89, default 2.5.
#
# CEILINGS ON THE CONTROLS THAT MULTIPLY GPU WORK
#
# None of these has a visible form field, but ``validate`` is handed the whole
# posted form, so any signed-in user can set one on an ordinary submit, and no
# quote or preflight path reads them: the wallet estimate scales on the design
# or trajectory count alone. A control that multiplies GPU work therefore
# raises the bill above the figure the customer consented to, bounded only by
# the tool cap, and the overrun lands on Ranomics through the cap clamp. Each
# ceiling below is set to keep that worst case small and names its multiplier
# against the upstream default. Every one is a judgment, not a measurement:
# no run has been made through this adapter at any of them.
#   N_max_runs  upstream default 1, ceiling 2 -- 2x. Each extra round is
#           another full inference + AF2 evaluation pass, and all of them
#           share ONE subprocess whose timeout is 5400 s (``run_pxdesign``'s
#           default in docker/pxdesign/run_pipeline.py), so an overrun also
#           DROPS the rounds it had not finished from a paid run. That
#           delivery risk, not the cost alone, is why this is the tightest
#           ceiling here.
#   N_step  upstream default 400, ceiling 800 -- 2x. Diffusion steps.
_CONTROLS: dict[str, tuple] = {
    "seed": ("int", 0, 2**31 - 1),
    "N_max_runs": ("int", 1, 2),
    "N_step": ("int", 50, 800),
    "eta_min": ("float", 0.0, 10.0),
    "eta_max": ("float", 0.0, 10.0),
}


def validate(
    form: Mapping[str, Any], files: Mapping[str, Any]
) -> tuple[Optional[dict], Optional[str]]:
    """Coerce form fields into the Kendrew PXDesign job_spec shape.

    The Kendrew PXDesign pipeline rejects ``preset="basic"`` — only
    ``preview`` is a valid ``parameters.preset`` value, so the pilot
    tier translates to ``preview`` on the payload side.
    """
    preset = (form.get("preset") or "pilot").strip() or "pilot"
    if preset != "pilot":
        return None, "Pick a preset."

    # pilot tier — real user target + hotspots.
    # target_chain may name one chain ("A") or several ("A,B" / "A B"):
    # PXDesign's target.chains is a per-chain map upstream and only the
    # BINDER is single-chain.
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

    raw_length = (form.get("binder_length") or "80").strip()
    try:
        binder_length = int(raw_length)
    except (TypeError, ValueError):
        return None, "Binder length must be an integer."
    if binder_length < 40 or binder_length > 150:
        return None, "Binder length must be between 40 and 150 residues."

    raw_num_designs = (form.get("num_designs") or "8").strip()
    try:
        num_designs = int(raw_num_designs)
    except (TypeError, ValueError):
        return None, "Number of designs must be an integer."
    # One pilot container does up to 24 designs; larger counts are not rejected
    # here so the form's campaign auto-route (and the tool_submit backstop) can
    # fan them out instead. 1000 is an absolute sanity bound.
    if num_designs < 1 or num_designs > 1000:
        return None, "Number of designs must be between 1 and 1000."

    controls, cerr = parse_design_controls(form, _CONTROLS)
    if cerr:
        return None, cerr
    if (
        "eta_min" in controls
        and "eta_max" in controls
        and controls["eta_min"] > controls["eta_max"]
    ):
        return None, "eta_min must be <= eta_max."

    return (
        {
            "preset": preset,
            # Canonical comma form regardless of what the user typed:
            # both separators are accepted at this boundary, exactly one
            # is emitted, so no container has to guess.
            "target_chain": ",".join(target_chains),
            "hotspot_residues": hotspot_residues,
            "binder_length": binder_length,
            "num_designs": num_designs,
            # Flat, not nested: ``clone_from`` refills the form from
            # ``job.inputs`` and can only restore a scalar.
            **controls,
        },
        None,
    )


def build_payload(inputs: dict, presigned_url: str) -> dict:
    """Build the Kendrew job_spec that PXDesign's run_pipeline.py expects.

    ``parameters.preset`` MUST be ``"preview"`` — the pipeline rejects
    ``"basic"``. The pilot tier runs against a caller-supplied target —
    the presigned URL is forwarded separately by the generic submit
    route.
    """
    # pilot
    return {
        "target_chain": inputs["target_chain"],
        "hotspot_residues": inputs["hotspot_residues"],
        "parameters": {
            "num_designs": inputs["num_designs"],
            "preset": "preview",
            "binder_length": inputs["binder_length"],
            "post_filter": True,
            # Absent unless the caller set one, so an ordinary submit builds
            # the parameters dict it built before.
            **{k: inputs[k] for k in _CONTROLS if inputs.get(k) is not None},
        },
    }


adapter = ToolAdapter(
    slug="pxdesign",
    label="PXDesign",
    blurb=(
        "Upload your target structure, mark the residues you want "
        "gripped, and get back binders that each carry a real "
        "AlphaFold2 confidence score against that target."
    ),
    presets=(
        Preset(
            slug="pilot",
            label="Trial run on your target",
            description=(
                "Real PXDesign run against your uploaded target with "
                "AF2-IG validation. Up to 24 candidates with real "
                "ipTM, pLDDT, and pAE scores; results emailed when "
                "complete. Runtime measured at 2 to 25 "
                "designs; allow more time above that."
            ),
            requires_pdb=True,
            long_running=True,
        ),
    ),
    validate=validate,
    build_payload=build_payload,
    design_controls=tuple(_CONTROLS),
    requires_pdb=True,
    form_template="tools/pxdesign_form.html",
    results_partial="tools/pxdesign_results.html",
)

register(adapter)
