"""RFD4-Proteina tool adapter.

Modal app: ``ranomics-rfd4-prod`` (``tools/rfd4/modal_app.py``). GPU:
A100-80GB. The container lives in this repo -- ``tools/rfd4/run_pipeline.py``
is the contract this module writes to. Every bound below is RESTATED as a
literal with the container's symbol named in a trailing comment -- they are
two files, not one import -- and
tests/test_rfd4_adapter.py::test_adapter_bounds_are_the_containers_bounds
is what fails if the two ever drift apart.

Single modality in release 1: hotspot-conditioned protein binders against
one target chain.

REGISTERED, AND BEHIND ``FLAG_TOOL_RFD4``, WHICH IS OFF. This module
builds the adapter, exports it as ``adapter`` and calls
``tools.base.register`` at the bottom of the file. ``tools.base._REGISTRY``
is populated only by the ``import tools.<slug>`` side effects in app.py, so
that import is half of the registration;
tests/test_tool_categories.py::test_app_imports_every_registering_tool_package
is what fails if it is dropped.

Registration was measured 2026-11-05 as coupling rfd4 to three
exact-identity guards that read the live registry. Two landed ahead of it
-- the ``_TOOL_CATEGORIES`` band in shared/tools_catalog.py and the
``_FACTS`` row in shared/tool_chooser.py, both excused through
tests/test_tool_categories.py::UNREGISTERED_SLUGS, which this step empties.
The third, the GPU-table row in README.md, could not:
tests/test_tool_categories.py::test_readme_tool_table_matches_the_live_registry
asserts set equality against ``tools.base.all_adapters()``, so that row had
to land in the same commit as the ``register`` call and does.

rfd4 has no shared/result_columns.py entry and no score-legend row by
design: nothing in a run of it measures how well a binder holds.

ONE gate now stands between the slug and a customer, where two did before.
``blueprints/tools.py::_require_tool`` no longer 404s it on the registry
arm, so ``shared/feature_flags.py::tool_enabled`` -- fail-closed on the
unset env var -- is the only refusal left. Both arms are pinned by
tests/test_rfd4_adapter.py::
test_the_adapter_is_registered_and_the_flag_is_off -- the registry arm
against a missing ``register(adapter)`` call, not against a missing app.py
import, which only the source-level guard named above catches.

Customer-visible copy below is provisional and Leo's to approve; the scope
doc's steps 7-8 own it.
"""

from __future__ import annotations

import math
import re
from typing import Any, Mapping, Optional

from tools.base import (
    Preset,
    ToolAdapter,
    parse_design_controls,
    parse_hotspot_residues,
    parse_target_chains,
    register,
)

# The citation lives in ``tools/rfd4/meta.py``, not here, which is the house
# split -- see tools/rfantibody/meta.py for the shape. That file is reached
# without the registry: tests/test_citations_name_the_right_model.py::
# test_every_tool_meta_is_covered_here globs ``tools/*/meta.py`` ON DISK, so
# its three map entries (FIRST_AUTHOR, PAPER_YEAR, REQUIRED_URL_TOKENS) had
# to land in the same commit as the file. Leo settled all three on
# 2026-11-05: Corley, 2026, and the preprint PDF the README carries at the
# SHA we pin (ARG RFD4_SHA in tools/rfd4/Dockerfile.modal). The URL-token
# entry is the first in that map that is a path rather than a persistent
# identifier; its own comment in the test file carries the caveat.

# Mirrors of run_pipeline.py's own constants. Duplicated rather than
# imported: run_pipeline.py imports ``gemmi`` and ``requests`` at module
# scope and only ever runs inside the GPU image, so importing it from the
# web app would break app startup. The guard that keeps the two in step is
# tests/test_rfd4_adapter.py::test_adapter_bounds_are_the_containers_bounds,
# which reads the constants out of run_pipeline.py's source.
_BINDER_LEN_DEFAULT = (60, 120)       # run_pipeline.DEFAULT_BINDER_LENGTH
_BINDER_LEN_MIN = 20                  # run_pipeline.BINDER_LENGTH_FLOOR
_BINDER_LEN_MAX = 300                 # run_pipeline.BINDER_LENGTH_CEILING
_DEFAULT_NUM_DESIGNS = 8              # run_pipeline.DEFAULT_NUM_DESIGNS
_MAX_HOTSPOTS = 64                    # run_pipeline.MAX_HOTSPOTS

# Sanity ceiling only -- the wallet's per-tool hard cap is what bounds spend.
# 200 is where the container's own wall-clock runs out, not a policy pick:
# tools/rfd4/modal_app.py::run_tool kills the subprocess at
# ``max(60, _MAX_SESSION_S - 120)`` = 2580 s, and scope section 4.3's measured
# fit ``65 + 12.3 x N`` seconds reaches that at N = 204 on the 115 aa target
# it was measured on. A larger target reaches it sooner, which is what the
# preflight runtime-ceiling gate is for (shared/pdb_preflight.py::
# _check_size_envelope, via _RFD4.size.runtime_ceiling_s).
#
# CHECKED AGAINST THE OTHER FIT TOO, because N=204 comes from the eager
# rung-3 run. Scope section 5.8's fit over the production configuration,
# ``128 + 4.3 x (N-1) + 20 x (B-1) + 21``, puts N=200 near 1005 s for a
# single padded length bucket -- so rung 3 is the tighter of the two bases
# and 200 sits under both. shared/pdb_preflight_rules.py's _RFD4 envelope
# carries the same note where the runtime terms are set.
_MAX_NUM_DESIGNS = 200


def _parse_binder_length(
    form: Mapping[str, Any]
) -> tuple[Optional[tuple[int, int]], Optional[str]]:
    """Coerce binder_length_min / binder_length_max into a (lo, hi) pair.

    Returns a TUPLE; validate() ships ``list(...)`` of it because
    run_pipeline.parse_binder_length reads a two-element sequence out of
    JSON. Bounds are the container's own floor and ceiling.
    """
    raw_min = str(form.get("binder_length_min") or _BINDER_LEN_DEFAULT[0]).strip()
    raw_max = str(form.get("binder_length_max") or _BINDER_LEN_DEFAULT[1]).strip()
    try:
        lo = int(raw_min)
        hi = int(raw_max)
    except (TypeError, ValueError):
        return None, "Binder length must be integers."
    if lo > hi:
        return None, "Binder length min must be <= max."
    if lo < _BINDER_LEN_MIN or hi > _BINDER_LEN_MAX:
        return None, (
            f"Binder length must be between {_BINDER_LEN_MIN} and "
            f"{_BINDER_LEN_MAX} residues."
        )
    return (lo, hi), None


# ---------------------------------------------------------------------------
# Design controls (seed + sampler)
# ---------------------------------------------------------------------------
# Hydra override keys and defaults below were read at the pinned upstream
# commit (tools/rfd4/Dockerfile.modal, RFD4_SHA aaccdd2a):
#
#   seed        -> ``seed`` (configs/inference.yaml:66, ``null``: upstream
#                  sets a random one when it is null)
#   nsteps      -> ``generation.args.nsteps``
#                  (configs/generation/inference_base.yaml, default 60)
#   guidance_w  -> ``generation.args.guidance_w`` (same file, default 1.0;
#                  1.0 means no classifier-free guidance)
#
# The temperature-schedule knobs are NOT separate parameters here, because
# upstream carries one set PER MODALITY with different defaults, and naming
# six fields for them would be inventing an interface. They go through
# ``hydra_overrides`` instead, and these are the paths and the pinned
# defaults, all in configs/generation/inference_base.yaml:
#
#   generation.model.bb_ca.simulation_step_params.tsr_k           16.0
#   generation.model.bb_ca.simulation_step_params.tsr_sigma        3.0
#   generation.model.bb_ca.simulation_step_params.sc_scale_noise   1.0
#   generation.model.local_latents.simulation_step_params.tsr_k     4.0
#   generation.model.local_latents.simulation_step_params.tsr_sigma 12.0
#   generation.model.local_latents.simulation_step_params.sc_scale_noise 1.0
#
# (Upstream's own note: tsr_k controls how low the temperature goes, tsr_sigma
# how fast it gets there, and both apply only when sampling_mode is vf_tsr,
# which is the pinned default for both modalities.)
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
#   nsteps  upstream default 60, ceiling 120 -- 2x. Diffusion steps are the
#           dominant generation cost, so this is the largest multiplier on
#           this tool.
_CONTROLS: dict[str, tuple] = {
    "seed": ("int", 0, 2**31 - 1),
    "nsteps": ("int", 1, 120),
    "guidance_w": ("float", 0.0, 5.0),
    "hydra_overrides": ("str", 0, 0),
}

# One override token: a dotted Hydra key, "=", and a value with no spaces.
# Hydra's add/delete prefixes (``+``, ``++``, ``~``) are not matched, so a
# caller cannot add or remove a config group -- only set a key that exists.
_OVERRIDE_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*=[^\s]+$")

# The keys ``hydra_overrides`` accepts: an ALLOW-LIST holding exactly the six
# temperature-schedule leaf paths enumerated above, and nothing else. Values
# must be finite numbers.
#
# This was a deny-list of keys and substrings until QC on this change, and a
# deny-list cannot hold here, because vetting reads the KEY while Hydra reads
# the VALUE too. A dict-valued override on a permitted parent re-composes any
# denied leaf beneath it:
#
#   generation.dataset.transform={metrics_tags:[af3]}
#       -- the key names neither "metric" nor "oracle", so a substring deny
#       passes it, and it composes the AF3 oracle metric group that is absent
#       from this image on licence grounds (tools/rfd4/Dockerfile.modal:14-19,
#       kept out by ``RFD4_METRICS_TAGS`` and pinned by
#       tests/test_rfd4_pipeline.py::test_no_oracle_metric_group_is_selected).
#   generation.args={nsteps:500}
#       -- the key is not the denied ``generation.args.nsteps``, and the token
#       is appended AFTER this adapter's own ``generation.args.nsteps=<n>``,
#       which Hydra then lets it overwrite, defeating the 1..500 bound in
#       ``_CONTROLS`` and the range check together.
#
# A leaf-path allow-list with scalar values cannot express either one.
# Refusals are pinned by
# tests/test_design_controls.py::test_rfd4_refuses_overrides_it_must_not_take.
# An override value: an ASCII decimal number and nothing else. ``float()``
# alone is laxer than a config-override grammar -- it takes ``1_0``, full-width
# and Arabic-Indic digits, and other spellings Hydra may read as a string or
# refuse, either of which fails the run INSIDE the container, after the image
# has loaded. ``[0-9]`` rather than ``\d`` on purpose: ``\d`` is Unicode-aware
# in Python and matches those same non-ASCII digits. Magnitude is checked
# separately, because this pattern still admits ``1e400``.
_OVERRIDE_VALUE = re.compile(r"^[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?$")

_OVERRIDE_ALLOWED = frozenset(
    f"generation.model.{modality}.simulation_step_params.{knob}"
    for modality in ("bb_ca", "local_latents")
    for knob in ("tsr_k", "tsr_sigma", "sc_scale_noise")
)


def _parse_hydra_overrides(raw: str) -> tuple[Optional[list], Optional[str]]:
    """Split and vet a whitespace-separated list of Hydra overrides."""
    tokens = raw.split()
    for token in tokens:
        if not _OVERRIDE_TOKEN.match(token):
            return None, (
                f"Override {token!r} must read key=value, where the key is a "
                f"dotted config path and the value has no spaces."
            )
        key, _, value = token.partition("=")
        if key not in _OVERRIDE_ALLOWED:
            return None, (
                f"Override key {key!r} is not one this tool accepts. The "
                f"accepted keys are "
                f"generation.model.<bb_ca|local_latents>"
                f".simulation_step_params.<tsr_k|tsr_sigma|sc_scale_noise>."
            )
        if not _OVERRIDE_VALUE.match(value):
            return None, f"Override {token!r} must set a number."
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None, f"Override {token!r} must set a number."
        if not math.isfinite(number):
            return None, f"Override {token!r} must set a number."
    return tokens, None



def validate(
    form: Mapping[str, Any], files: Mapping[str, Any]
) -> tuple[Optional[dict], Optional[str]]:
    """Coerce the RFD4 form into the job_spec ``run_pipeline.main`` reads.

    Every refusal here mirrors one the container would make anyway. The
    converse does NOT hold -- a run this function passes can still be one the
    container refuses, and such a run IS funded. The case that made that
    concrete was a PDB holding a second polymer chain while the form named one:
    it got through every hub-side gate and died in
    ``run_pipeline.resolve_target_chain``, so the customer paid the start
    minimum for zero designs. CLOSED 2026-11-10 by Leo's decision in scope
    section 9 item 11 -- the container crops to the named chain instead of
    refusing the file, the gates and the preflight are deliberately unchanged,
    and both halves are pinned by tests/test_rfd4_adapter.py::
    test_an_extra_polymer_chain_passes_the_gates_and_the_container_crops.
    The converse still does not hold for other inputs; this one case is closed,
    not the general gap.

    * ONE target chain PER RUN. ``run_pipeline.resolve_target_chain``'s
      docstring records why only one chain is designed against: no committed
      artefact shows upstream accepting a two-chain target. A multi-chain
      upload is no longer refused for it -- ``run_pipeline.load_target`` crops
      a PDB upload to the chain named here -- but a run still conditions on one
      chain, so naming two in this field is still refused below. A BLANK field
      is NOT a naming: it becomes ``"A"`` below for this function's own gates,
      and ``target_chain_named`` tells the container so, because cropping to a
      default would design against whichever protomer happens to be chain A.
    * AT LEAST ONE HOTSPOT. ``run_pipeline.build_hotspot_selections``
      ``_fail``s on an empty token list -- this tool runs upstream's
      hotspot-conditioned configuration and has nothing to condition on
      without them. ``parse_hotspot_residues`` already refuses an empty
      field, so no extra check is needed here; scope section 4.2's
      "Hotspots | optional" is wrong about this tool, and the envelope in
      shared/pdb_preflight_rules.py records the requirement as
      ``hotspots_required=True``.
    * At most 64 hotspots, the container's ``MAX_HOTSPOTS``.
    """
    preset = (form.get("preset") or "binder_design").strip() or "binder_design"
    if preset != "binder_design":
        return None, "Pick a preset."

    target_chains = parse_target_chains(form.get("target_chain") or "A")
    if not target_chains:
        return None, "Target chain is required."
    if len(target_chains) > 1:
        return None, (
            "This tool designs against one target chain. Pick the chain "
            "carrying the epitope, or use Proteina-Complexa for a multi-chain target."
        )
    if len(target_chains[0]) > 4:
        return None, (
            f"Chain id {target_chains[0]!r} is too long (max 4 characters)."
        )

    hotspot_residues, err = parse_hotspot_residues(
        form.get("hotspot_residues") or "", target_chains
    )
    if err:
        return None, err
    if len(hotspot_residues) > _MAX_HOTSPOTS:
        return None, (
            f"At most {_MAX_HOTSPOTS} hotspot residues "
            f"(you gave {len(hotspot_residues)})."
        )

    binder_length, err = _parse_binder_length(form)
    if err:
        return None, err

    raw_num_designs = str(form.get("num_designs") or _DEFAULT_NUM_DESIGNS).strip()
    try:
        num_designs = int(raw_num_designs)
    except (TypeError, ValueError):
        return None, "Number of designs must be an integer."
    if num_designs < 1 or num_designs > _MAX_NUM_DESIGNS:
        return None, (
            f"Number of designs must be between 1 and {_MAX_NUM_DESIGNS}."
        )

    controls, cerr = parse_design_controls(form, _CONTROLS)
    if cerr:
        return None, cerr
    if "hydra_overrides" in controls:
        tokens, oerr = _parse_hydra_overrides(controls["hydra_overrides"])
        if oerr:
            return None, oerr
        # Kept as the whitespace-joined STRING the caller typed, not as the
        # token list: this value is stored in ``job.inputs`` and refilled into
        # a hidden form field when the run is cloned, and a list cannot make
        # that round trip. The container splits it again.
        controls["hydra_overrides"] = " ".join(tokens)

    return (
        {
            "preset": preset,
            "target_chain": target_chains[0],
            # Did the CUSTOMER name that chain, or is it the "A" substituted
            # above for a blank field? run_pipeline.main crops only on a named
            # chain, so a dimer submitted with the field blank still reaches
            # resolve_target_chain's "no target chain was named" refusal
            # instead of designing against whichever protomer is chain A.
            # blueprints/targets.py always sends the key, with "" when the
            # stored target has no chain (:104, :213), so a prefilled form
            # template is not enough to rule the blank case out.
            "target_chain_named": bool((form.get("target_chain") or "").strip()),
            # ONE representation, and it is the one that ships.
            # ``shared.pdb_preflight.shipped_hotspots`` -- what every paid
            # gate reads -- prefers ``hotspot_spec`` and falls back to this
            # key. A single-chain tool has nothing to lose by stripping the
            # chain letter, so there is no second authority to keep in
            # step, unlike proteina (see _parse_hotspots there).
            "hotspot_residues": hotspot_residues,
            "binder_length": list(binder_length),
            # The container's own key for the design count
            # (run_pipeline.parse_num_designs reads ``nsamples``).
            "nsamples": num_designs,
            "target": f"Your uploaded structure (chain {target_chains[0]})",
            # THE WALLET SCALES ON THIS KEY BY THIS NAME.
            # ``TOOL_SPECS["rfd4"].scaling_param`` is "n_designs_total" and
            # ``shared.wallet_estimates._effective_scaling_value`` falls back
            # to ``designs_per_run_baseline`` (8) in silence when it is
            # absent, so a missing stamp prices every run of every size as
            # eight designs. Pinned by tests/test_rfd4_pipeline.py::
            # test_the_adapter_stamps_the_key_the_wallet_scales_on.
            "parameters": {"n_designs_total": num_designs},
            # Flat, not nested, and NOT inside ``parameters``: ``clone_from``
            # refills the form from ``job.inputs`` and can only restore a
            # scalar at the top level. ``build_payload`` moves them into
            # ``parameters``, which is where the container reads them.
            **controls,
        },
        None,
    )


def build_payload(inputs: dict, presigned_url: str) -> dict:
    """Build the job_spec ``tools/rfd4/run_pipeline.py::main`` reads.

    Five keys at the top level because that is where ``main`` looks for
    them: ``preset``, ``binder_length``, ``nsamples``, ``target_chain`` and
    ``target_chain_named``, plus hotspots via ``hotspot_tokens``. ``parameters``
    carries the wallet stamp, and the optional design controls when the caller
    set any -- ``run_pipeline.py::_design_controls`` reads those back out of it
    and nothing else in ``parameters`` is read by the container.

    ``presigned_url`` is unused: the generic submit route puts the same URL
    on the top-level payload as ``_input_presigned_url``
    (blueprints/tools.py::tool_submit), which
    ``gpu/modal_client.py::_build_payload`` forwards as
    ``input_presigned_url`` -- the key ``main`` downloads the target from.
    Same arrangement as rfdiffusion. Both cited by symbol rather than by
    line: step 3's own edits to those two files moved the line numbers an
    earlier draft of this docstring named.
    """
    return {
        "preset": inputs["preset"],
        "target_chain": inputs["target_chain"],
        # `main` reads this gate with `.get` (run_pipeline.py:1360), so a
        # missing key reads as False: a MULTI-CHAIN upload would then take the
        # "no target chain was named" refusal even where the customer named a
        # chain, while a single-chain upload is unaffected (it falls to
        # `picked = chains[0]`). So it travels with `target_chain` rather than
        # being derivable at the other end.
        "target_chain_named": inputs["target_chain_named"],
        "hotspot_residues": inputs["hotspot_residues"],
        "binder_length": inputs["binder_length"],
        "nsamples": inputs["nsamples"],
        "parameters": {
            **inputs["parameters"],
            # Absent unless the caller set one, so an ordinary submit stamps
            # the wallet key and nothing else.
            **{k: inputs[k] for k in _CONTROLS if inputs.get(k) is not None},
        },
    }


adapter = ToolAdapter(
    slug="rfd4",
    label="RFD4-Proteina",
    blurb=(
        "Upload your target structure, mark the residues in your target "
        "epitope, and get back binders from a sequence and all-atom "
        "structure generator"
    ),
    presets=(
        Preset(
            slug="binder_design",
            label="Protein binder (de novo, vs your target chain)",
            description=(
                "Hotspot-conditioned binder design against one chain of "
                "your uploaded structure. Sequence and all-atom structure "
                "are generated together, so a design arrives complete "
                "rather than as a backbone still needing a sequence step. "
                "Runs on our GPUs."
            ),
            requires_pdb=True,
            long_running=True,
        ),
    ),
    validate=validate,
    build_payload=build_payload,
    design_controls=tuple(_CONTROLS),
    requires_pdb=True,
    # Both templates exist -- templates/tools/rfd4_results.html came with
    # step 5 and templates/tools/rfd4_form.html with step 7. The form is
    # also covered unregistered by the template-source guards that read the
    # templates tree off disk, named in the comment above rfd4's entry in
    # tests/test_hotspot_picker.py's PICKER_FORM_TEMPLATES.
    form_template="tools/rfd4_form.html",
    results_partial="tools/rfd4_results.html",
)

register(adapter)
