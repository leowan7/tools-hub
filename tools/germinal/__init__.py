"""Germinal tool adapter — epitope-targeted de novo antibody design.

Modal app: ``ranomics-germinal-prod``. Container lives in this repo
(``tools/germinal/``), not in the sibling ``llm-proteinDesigner`` repo; the
reasoning is section 6.0 of ``docs/scoping/GERMINAL-SCOPE-2026-12-16.md``.

Upstream: https://github.com/SantiagoMille/germinal (Apache-2.0). Three stages
per trajectory — AlphaFold2 hallucination through ColabDesign, CDR redesign with
AbMPNN, then a cofold that scores the complex — with a filter set applied after
stage 1 and again at the end.

Release 1 is **VHH only**. Upstream's own README calls the scFv configs and
filters "preliminary … should therefore still be regarded as experimental",
while nanobody design is "fully functional and validated experimentally", so
scFv is a second preset to add after the first real runs land, not a launch
feature.

What the caller controls, and why these and not the other forty knobs
---------------------------------------------------------------------
Upstream exposes its whole Hydra config tree on the CLI. Four fields reach this
form:

    target PDB + chain      what to bind
    hotspot residues        where to bind it — the epitope. Required: an
                            untargeted Germinal run is a different product.
    trajectories            how much GPU work to buy. THE billing unit.
    stop-early count        how many accepted designs is enough.

Everything else (loss weights, ``ablm_scale``, filter thresholds, the structure
backend) is pinned in the container. Upstream is explicit that defaults "are not
meant to work well out of the box but rather be a set of reasonable default
parameters" and recommends a per-target sweep, which is a consulting engagement,
not a form field. Exposing a weight nobody can interpret sells a worse run.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from shared.pdb_inspect import split_hotspot
from tools.base import Preset, ToolAdapter, register

# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------
# TRAJECTORIES is the unit of GPU work and therefore the unit of money. Upstream
# README: "Designing against a 130 residue target takes anywhere from 2-8
# minutes for a nanobody design iteration on an H100 80GB GPU, depending on
# which stage the designed sequence reaches."
#
# The ceiling is set by the container's session timeout, not by taste. The
# session is capped at 21600 s (6 h), which modal_app.py must set as
# ``_MAX_SESSION_S``; shared/pdb_preflight_rules.py::_GERMINAL mirrors the
# wall-clock the pipeline actually dies at, which is that figure less the 120 s
# its subprocess timeout reserves, i.e. ``runtime_ceiling_s=21480``. At the slow end of the README's range (8 min, and +50% of
# that is already inside the range for a 40 GB card) a trajectory is ~480 s, so
# 21600 s is ~45 trajectories of pure compute before overhead. 40 is that bound
# with headroom for a cold start, the first trajectory's JAX compile, and the
# final uploads.
#
# 6 h rather than Modal's 24 h maximum because Germinal does NOT checkpoint: a
# container that dies loses the trajectory in flight, and a 24 h A100-80GB
# session is ~$151 of marked-up compute to put behind a single hold (24 x 3600
# x 0.001028 x 1.70, the A100-80GB rate and WALLET_MARKUP in shared/wallet.py). A run that
# wants more trajectories buys a second run; chunking many containers into one
# campaign is the scale-up path (shared/compute_campaigns.py) and is NOT in
# release 1.
_MIN_TRAJECTORIES = 1
_MAX_TRAJECTORIES = 40
_DEFAULT_TRAJECTORIES = 10

# The early exit. Upstream's loop stops on whichever of max_trajectories /
# max_passing_designs comes first, so this can only ever SHORTEN a run and can
# never make it cost more than the trajectory count already paid for. Default is
# the trajectory count itself, i.e. "never stop early", because a customer who
# did not ask for an early exit should get all the work they bought.
_MIN_PASSING = 1

# One chain. Upstream's multi-chain support is real but marked experimental in
# three separate places in its README ("this feature should be considered
# experimental as is still under development"), and it carries a chain-ORDER
# contract — the binder must be the last chain — that a customer's uploaded PDB
# does not satisfy by accident. shared/pdb_preflight_rules.py gates this too
# (multi_chain_supported / multi_chain_container_ready, both False for this
# tool); the check here is the one that produces a sentence a customer can act
# on rather than a preflight refusal.
_MAX_TARGET_CHAIN_LEN = 4


def validate(
    form: Mapping[str, Any], files: Mapping[str, Any]
) -> tuple[Optional[dict], Optional[str]]:
    """Coerce form fields into the Germinal job_spec shape.

    Returns ``(inputs, None)`` or ``(None, message)``. The message is rendered
    verbatim on the form, so each one says what to do, not just what is wrong.
    """
    preset = (form.get("preset") or "vhh").strip() or "vhh"
    if preset != "vhh":
        # scFv is a planned second preset; see the module docstring. Naming it
        # here rather than saying "pick a preset" means a caller who typed
        # ``scfv`` (or posted an old form) learns why it is refused.
        return None, (
            "Germinal runs in nanobody (VHH) mode. The scFv mode is still "
            "experimental upstream and is not offered yet."
        )

    # Absent key -> "A", the form's own default, so a programmatic caller that
    # omits the field behaves as the form does. Present-but-EMPTY is refused
    # instead of silently defaulting: a human who cleared the box is not asking
    # for chain A, and quietly supplying it designs an hour of nanobody against
    # whichever chain happens to be first in their file. rfantibody's adapter
    # defaults both cases and its "Target chain is required." branch is
    # consequently unreachable (tools/rfantibody/__init__.py:112-114).
    if "target_chain" in form:
        target_chain = str(form.get("target_chain") or "").strip()
        if not target_chain:
            return None, (
                "Target chain is required. Name the chain your epitope sits "
                "on, as it is labelled in your uploaded file (often A)."
            )
    else:
        target_chain = "A"
    if len(target_chain) > _MAX_TARGET_CHAIN_LEN:
        return None, (
            f"Target chain must be at most {_MAX_TARGET_CHAIN_LEN} characters."
        )
    if len(target_chain.replace(",", " ").split()) > 1:
        return None, (
            "Name one target chain. Germinal designs a nanobody against a "
            "single chain, and its multi-chain mode is experimental upstream. "
            "If your epitope spans two chains, pick the chain that carries "
            "most of it."
        )

    raw_hotspots = (form.get("hotspot_residues") or "").strip()
    if not raw_hotspots:
        return None, (
            "At least one hotspot residue is required. Germinal aims the "
            "nanobody's CDRs at the residues you name, so a run without them "
            "has no epitope to target."
        )
    # Bare ints in the payload. Upstream's target yaml takes
    # ``target_hotspots: "25,26,39,41"`` — residue numbers on the target chain,
    # no chain prefix — and the container prepends the chain itself. Accepting
    # the prefixed spelling here and dropping it matches rfantibody's adapter,
    # whose form copy taught customers that spelling.
    hotspot_residues: list[int] = []
    for tok in raw_hotspots.replace(" ", ",").split(","):
        if not tok.strip():
            continue
        _cid, resnum = split_hotspot(tok, [target_chain])
        if resnum is None:
            return None, (
                "Hotspot residues must be comma-separated residue numbers on "
                f"chain {target_chain} (e.g. 25,26,39,41 or "
                f"{target_chain}25,{target_chain}26)."
            )
        hotspot_residues.append(resnum)
    if not hotspot_residues:
        return None, "At least one hotspot residue is required."
    # De-duplicate, keep order. A repeated residue is not an error worth
    # refusing a paid run over, and upstream builds a selection set from the
    # list, so a duplicate changes nothing downstream.
    seen: set[int] = set()
    deduped: list[int] = []
    for res in hotspot_residues:
        if res not in seen:
            seen.add(res)
            deduped.append(res)
    hotspot_residues = deduped

    # ``num_designs`` on the WIRE, ``max_trajectories`` everywhere inside: the
    # form field has to carry a name the shared size parser reads, because
    # static/js/preflight.js forwards that input under its own name
    # (static/js/preflight.js::designsInput) and both /preflight and
    # /api/wallet/estimate resolve the count through
    # shared/pdb_intake.py::_parse_preflight_size_params, which reads
    # ``num_designs`` and ``designs_per_shard`` and nothing else. Named
    # ``max_trajectories`` the field was invisible to both, so every quote and
    # runtime figure came out at the 10-trajectory baseline whatever the
    # customer picked. Pinned by
    # tests/test_germinal_adapter.py::test_the_form_count_field_is_a_name_the_shared_size_parser_reads.
    raw_trajectories = (form.get("num_designs") or "").strip()
    raw_trajectories = raw_trajectories or str(_DEFAULT_TRAJECTORIES)
    try:
        max_trajectories = int(raw_trajectories)
    except (TypeError, ValueError):
        return None, "Number of trajectories must be a whole number."
    if max_trajectories < _MIN_TRAJECTORIES or max_trajectories > _MAX_TRAJECTORIES:
        return None, (
            f"Number of trajectories must be between {_MIN_TRAJECTORIES} and "
            f"{_MAX_TRAJECTORIES}."
        )

    # Blank means "no early exit": run every trajectory bought. Written as the
    # trajectory count rather than left absent so the container has one code
    # path and the stored inputs record what the run was actually told to do —
    # a clone of this run then refills the box with a number that reproduces it.
    raw_passing = (form.get("max_passing_designs") or "").strip()
    if raw_passing:
        try:
            max_passing_designs = int(raw_passing)
        except (TypeError, ValueError):
            return None, "Stop-early count must be a whole number."
        if max_passing_designs < _MIN_PASSING:
            return None, (
                f"Stop-early count must be at least {_MIN_PASSING}, or left "
                "blank to run every trajectory."
            )
        if max_passing_designs > max_trajectories:
            # Not an error in upstream — the trajectory cap simply wins — but a
            # box asking for 50 accepted designs out of 10 trajectories is a
            # customer who has misread the field, and letting it through sells
            # a run whose stated goal it cannot reach.
            return None, (
                f"Stop-early count ({max_passing_designs}) is higher than the "
                f"number of trajectories ({max_trajectories}), so it can never "
                "be reached. Raise the trajectory count or lower this."
            )
    else:
        max_passing_designs = max_trajectories

    return (
        {
            "preset": preset,
            "target_chain": target_chain,
            "hotspot_residues": hotspot_residues,
            "max_trajectories": max_trajectories,
            "max_passing_designs": max_passing_designs,
            # Read by shared/wallet_estimates.py as the scaling parameter. Named
            # separately from max_trajectories so the money path does not depend
            # on a field whose meaning is "upstream loop bound"; see TOOL_SPECS.
            "num_designs": max_trajectories,
            "target": f"Your uploaded PDB (chain {target_chain})",
        },
        None,
    )


def build_payload(inputs: dict, presigned_url: str) -> dict:
    """Build the job_spec ``tools/germinal/run_pipeline.py`` reads.

    ``presigned_url`` is forwarded separately by the generic submit route as
    ``_input_pdb_url`` / ``_input_presigned_url``
    (blueprints/tools.py:2834-2835); this function does not embed it.
    """
    return {
        "target_chain": inputs["target_chain"],
        "hotspot_residues": inputs["hotspot_residues"],
        # TOP LEVEL, and that is the whole point of these two lines.
        # tools/germinal/run_pipeline.py::main reads them with
        # ``parse_bounded_int(job_spec, "max_trajectories", 4, 1, 40)`` and
        # ``..., "max_passing_designs", 2, 1, 40)`` -- off job_spec itself, not
        # off any nested dict, and nothing between here and there flattens
        # one: blueprints/tools.py::tool_submit passes this dict through as
        # ``inputs``, gpu/modal_client.py::_build_payload sets
        # ``job_spec=inputs``, and tools/germinal/modal_app.py forwards
        # ``payload["job_spec"]`` verbatim. While these lived ONLY under
        # ``parameters`` the container read neither and silently took its own
        # defaults, so a customer who bought and was quoted ten trajectories
        # got four, stopping after two accepted designs. tools/rfd4 ships the
        # same keys at the top level for the same reason
        # (tools/rfd4/__init__.py::build_payload, "that is where main looks for
        # them"), and
        # tests/test_germinal_container_contract.py::TestThePurchasedRunSize
        # pins this against the container's real read rather than against a
        # restatement of it.
        "max_trajectories": inputs["max_trajectories"],
        "max_passing_designs": inputs["max_passing_designs"],
        # Kept as well, and deliberately not the only home for the two above.
        # Nothing reads this nest today -- the pricing path's
        # ``parameters`` fallbacks (shared/wallet_estimates.py:1354,
        # shared/wallet_guard.py:453, shared/scale_up.py:83) read the STORED
        # inputs from validate(), which are flat for this tool -- so it is a
        # record of what the container was told to run, next to the preset name
        # the container does not take as an argument.
        "parameters": {
            "antibody_format": "vhh",
            "max_trajectories": inputs["max_trajectories"],
            "max_passing_designs": inputs["max_passing_designs"],
        },
    }


adapter = ToolAdapter(
    slug="germinal",
    label="Germinal",
    blurb=(
        "Upload your target structure, name the epitope you want covered, "
        "and get back nanobody candidates that were designed against that "
        "patch and then re-folded and scored as a complex with it."
    ),
    presets=(
        Preset(
            slug="vhh",
            label="Nanobody against your epitope",
            description=(
                "Germinal designs single-domain antibodies (VHH) aimed at the "
                "residues you name. Each trajectory hallucinates a nanobody "
                "against your target, redesigns its binding loops, and folds "
                "the complex to score it. Start with a small batch of "
                "trajectories to confirm the epitope is reachable, then raise "
                "the count. Results are emailed when the run completes."
            ),
            requires_pdb=True,
            long_running=True,
        ),
    ),
    validate=validate,
    build_payload=build_payload,
    requires_pdb=True,
    form_template="tools/germinal_form.html",
    results_partial="tools/germinal_results.html",
)

register(adapter)
