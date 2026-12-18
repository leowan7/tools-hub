"""BoltzGen tool adapter.

Modal app: ``ranomics-boltzgen-prod``. GPU: A100-40GB.

BoltzGen is its own all-atom generative model -- NOT Boltz-2, which it
invokes separately at the fold/refold step. It generates binder backbones
against a target, then scores each candidate for refolding RMSD, ipTM, and
pLDDT. The pilot tier accepts a caller-supplied target PDB, optional
hotspot residues, a configurable binder-length window, and a BoltzGen
design protocol (mini-protein or nanobody). Runs on
A100-40GB and emails results on completion.
"""

from __future__ import annotations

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


# BoltzGen design protocols the wrapper forwards via ``--protocol``.
# A SUBSET of the upstream BoltzGen CLI, not a mirror of it:
# protein-small_molecule is omitted because the form does not yet collect
# a ligand input, and antibody-anything and peptide-anything were removed
# on 2026-11-13 because no record on trunk shows either one ever run
# through this app: docs/SESSION-HANDOFF-2026-05-30.md files that live
# proof as deferred and no later doc records it. A peptide-anything run
# IS on trunk (see shared/score_legends.py, the 0.777 ipTM note), but in
# the separate boltzgen-workspace pipeline, not through this form. ``validate`` below refuses anything
# outside this set, so a submit still naming either removed value is
# rejected rather than coerced;
# tests/test_boltzgen_retired_protocols.py pins that.
ALLOWED_PROTOCOLS: frozenset[str] = frozenset({
    "protein-anything",
    "nanobody-anything",
})


# ---------------------------------------------------------------------------
# Design controls (diversity knobs)
# ---------------------------------------------------------------------------
# Every flag and default below was read in the published boltzgen 0.3.2 wheel
# (boltzgen/cli/boltzgen.py). The image installs boltzgen UNPINNED
# (docker/boltzgen/Dockerfile.modal:45), so the version a run actually used is
# whatever the last image build resolved; the container records it per run
# (``boltzgen_version`` in docker/boltzgen/run_pipeline.py) rather than this
# file asserting it.
#
#   alpha                       quality/diversity trade-off in the SELECTION
#                               step, 0.0 quality-only to 1.0 diversity-only.
#                               Unset upstream resolves to 0.001 for every
#                               protocol this adapter offers (0.01 only for
#                               peptide-anything, which it does not offer), so
#                               today every run selects almost purely on
#                               quality.
#   size_buckets                "min-max:count" tokens, nargs="+"; caps how
#                               many designs may come from each binder-length
#                               band, which is the only way to force a spread
#                               of lengths rather than whatever the sampler
#                               favours. Unset.
#   inverse_fold_num_sequences  sequences per backbone, default 1.
#   step_scale / noise_scale    pin the diffusion step and noise scales, which
#                               by default follow a four-phase schedule
#                               (boltzgen/resources/config/design.yaml,
#                               step_scale_schedule / noise_scale_schedule).
#                               Upstream types both as strings ("e.g. 1.8",
#                               "e.g. 0.98"); they are validated as numbers
#                               here and emitted as the string form.
#
# NOT here, and why:
#   seed                        boltzgen 0.3.2 has none -- no flag, no config
#                               key, no seeding call on the design path. See
#                               ``boltzgen_command``'s docstring in
#                               docker/boltzgen/run_pipeline.py.
#   binder length               already a caller parameter on this form
#                               (``binder_length_min`` / ``binder_length_max``
#                               -> the YAML ``sequence: "min..max"``), so
#                               there is nothing to expose.
#   solublempnn temperature     not a flag in 0.3.2.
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
#   inverse_fold_num_sequences  upstream default 1, ceiling 8. It multiplies
#           the inverse-fold step per backbone, not the whole pipeline, so 8x
#           of that step is a smaller share of the run than the figure looks.
_CONTROLS: dict[str, tuple] = {
    "alpha": ("float", 0.0, 1.0),
    "size_buckets": ("str", 0, 0),
    "inverse_fold_num_sequences": ("int", 1, 8),
    "step_scale": ("float", 0.0, 10.0),
    "noise_scale": ("float", 0.0, 10.0),
}

_SIZE_BUCKET = re.compile(r"^\d+-\d+:\d+$")


def _parse_size_buckets(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Vet the ``--size_buckets`` tokens hub-side.

    Upstream's own ``parse_size_buckets`` (boltzgen/cli/boltzgen.py:1479-1512)
    checks that the three fields are integers and nothing else, so a reversed
    band and a zero count both pass it. Whether either then costs GPU time was
    NOT read; this refuses them for a legible message at submit, which is the
    only claim made for it.
    """
    tokens = raw.split()
    if not tokens:
        return None, "size_buckets must name at least one band."
    for token in tokens:
        if not _SIZE_BUCKET.match(token):
            return None, (
                f"size_buckets entry {token!r} must read min-max:count, for "
                f"example 60-80:10."
            )
        band, count = token.split(":")
        low, high = band.split("-")
        if int(low) > int(high):
            return None, (
                f"size_buckets entry {token!r} has its band reversed: "
                f"min must be <= max."
            )
        if int(count) < 1:
            return None, (
                f"size_buckets entry {token!r} allows no designs at all."
            )
    return " ".join(tokens), None


def _parse_int(value: Any, default: int) -> int:
    """Coerce ``value`` to int, falling back to ``default`` on failure."""
    try:
        if value in (None, ""):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def validate(
    form: Mapping[str, Any], files: Mapping[str, Any]
) -> tuple[Optional[dict], Optional[str]]:
    """Coerce form fields into the Kendrew BoltzGen job_spec shape.

    Pilot tier requires caller-supplied target PDB + hotspots + binder
    length.
    """
    preset = (form.get("preset") or "pilot").strip() or "pilot"
    if preset != "pilot":
        return None, "Pick a preset."

    # target_chain may name one chain ("A") or several ("A,B" / "A B"):
    # BoltzGen's include: and binding_types: are per-chain LISTS upstream, and
    # the two-chain path is verified on GPU.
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

    raw_hotspots = (form.get("hotspot_residues") or "").strip()
    if raw_hotspots:
        # Parsing these as bare ints accepted "A,B" as a target and then
        # attributed EVERY hotspot to chain A — both protomers in the design
        # context, the epitope spec silently on one of them.
        hotspot_residues, err = parse_hotspot_residues(raw_hotspots, target_chains)
        if err:
            return None, err
    else:
        # BoltzGen accepts an empty hotspot list as "no hotspot constraint".
        hotspot_residues = []

    binder_length_min = _parse_int(form.get("binder_length_min"), 50)
    binder_length_max = _parse_int(form.get("binder_length_max"), 100)

    # The floor of 10 was lowered to fit peptide-anything (typical 5-30
    # aa), and that protocol was removed on 2026-11-13. The number is left
    # at 10 deliberately: nothing in that removal requires moving it, and
    # where it should sit now is a product decision, not a consequence.
    # Upper bound of 200 leaves headroom above the nanobody range
    # (110-130 aa) that the form's own guidance quotes.
    if binder_length_min < 10 or binder_length_min > 200:
        return None, "binder_length_min must be between 10 and 200."
    if binder_length_max < 10 or binder_length_max > 200:
        return None, "binder_length_max must be between 10 and 200."
    if binder_length_min > binder_length_max:
        return None, "binder_length_min must be <= binder_length_max."

    budget = _parse_int(form.get("budget"), 4)
    # Cap is 50, not the candidate pool size of 200. budget is the
    # top N selected from the num_designs=200 pool that build_payload
    # sends. Capping budget at 50 preserves a 4x selectivity ratio
    # (200 generated, top 50 returned). Going closer to budget=200
    # collapses the filter to a no op and the user gets every
    # candidate regardless of score. Raising this requires a
    # coordinated bump to num_designs in build_payload and the 6600s
    # subprocess timeout in llm-proteinDesigner. The wallet $300 hard
    # cap on boltzgen still constrains actual spend.
    if budget < 1 or budget > 50:
        return None, "budget must be between 1 and 50."

    protocol = (form.get("protocol") or "protein-anything").strip()
    if protocol not in ALLOWED_PROTOCOLS:
        return None, (
            "Protocol must be one of: "
            + ", ".join(sorted(ALLOWED_PROTOCOLS))
            + "."
        )

    controls, cerr = parse_design_controls(form, _CONTROLS)
    if cerr:
        return None, cerr
    if "size_buckets" in controls:
        buckets, berr = _parse_size_buckets(controls["size_buckets"])
        if berr:
            return None, berr
        controls["size_buckets"] = buckets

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
            "budget": budget,
            "protocol": protocol,
            # Flat, not nested: ``clone_from`` refills the form from
            # ``job.inputs`` and can only restore a scalar.
            **controls,
        },
        None,
    )


def build_payload(inputs: dict, presigned_url: str) -> dict:
    """Build the Kendrew job_spec BoltzGen's run_pipeline.py expects.

    Caller target; presigned URL is forwarded by the generic submit
    route, not embedded here.
    """
    # job_tier is also set at the wrapper level by gpu/modal_client.py, but we
    # echo it inside job_spec so older run_pipeline.py builds (which read
    # job_spec.get("job_tier")) still resolve the tier correctly. This is what
    # gates the pilot fallback that emits top-N designs when none pass the
    # strict ipTM/pLDDT/RMSD thresholds.

    # Pilot tier. num_designs is the candidate population BoltzGen generates
    # and refolds (budget then selects the top-N to return). 1000 was the
    # original wave-2 default but ran past the 6600s subprocess timeout
    # (``boltzgen_timeout`` in ``main``, llm-proteinDesigner
    # docker/boltzgen/run_pipeline.py) on A100-40GB. 200 fits inside that
    # timeout (one recorded 200-design run took 82.4 min,
    # tools/boltzgen/example/result.json) and gives the filter a 4x
    # selectivity ratio against the validate-side budget cap of 50.
    return {
        "job_tier": "pilot",
        "target_chain": inputs["target_chain"],
        "hotspot_residues": inputs["hotspot_residues"],
        "parameters": {
            "binder_length": {
                "min": inputs["binder_length_min"],
                "max": inputs["binder_length_max"],
            },
            "num_designs": 200,
            "budget": inputs["budget"],
            "protocol": inputs["protocol"],
            # Absent unless the caller set one, so an ordinary submit builds
            # the parameters dict it built before.
            **{k: inputs[k] for k in _CONTROLS if inputs.get(k) is not None},
        },
    }


adapter = ToolAdapter(
    slug="boltzgen",
    label="BoltzGen",
    # NOT "each refolded and scored against that target": the refold folds the
    # binder on its own, so it scores the design against ITSELF, and the
    # against-the-target number comes from the generator instead. Saying both
    # in one clause is what made a run of ordinary scores read as a failure.
    blurb=(
        "Upload your target, choose the format you want — mini-protein "
        "or nanobody — and get back candidates, each "
        "refolded from its sequence to check the fold holds and ranked on "
        "its predicted interface with your target. Handles sugars and "
        "modified residues on the target natively."
    ),
    presets=(
        Preset(
            slug="pilot",
            # The container folds a fixed 200-design pool whatever budget
            # the form sends, so wall-clock moves with target size only --
            # and the pipeline stops the run at 6600 s, which is why the
            # form refuses a target much over ~150 aa.
            # docs/qa/RUNTIME-CEILING-2026-09-30.md. The only boltzgen
            # pilot on record is 4944 GPU-s at 115 aa (job 758c45e5,
            # docs/VALIDATION-LOG.md).
            label="Your target, a guided first run",
            description=(
                # No "start small, then scale up": the search is a fixed
                # 200-design pool at every budget from 1 to 50, so a
                # smaller first batch returns fewer designs out of the
                # same search.
                "Real BoltzGen run against your uploaded target. Pick "
                "1 to 50 final candidates with refolding RMSD and ipTM "
                "scores. 4 is enough to read through while you confirm "
                "your target and binder length, and raising it on a later "
                "run returns more candidates out of the same search. "
                "Results emailed when complete."
            ),
            requires_pdb=True,
            long_running=True,
        ),
    ),
    validate=validate,
    build_payload=build_payload,
    design_controls=tuple(_CONTROLS),
    requires_pdb=True,
    form_template="tools/boltzgen_form.html",
    results_partial="tools/boltzgen_results.html",
)

register(adapter)
