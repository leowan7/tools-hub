"""Shared adapter interface for GPU tools.

Stream C (Wave-2 launch prep). Every GPU tool module under ``tools/``
registers a :class:`ToolAdapter` via :func:`register`. The generic route
handlers in ``app.py`` look up the adapter by slug and dispatch form
rendering, validation, Modal payload assembly, and results rendering
to it — so adding a new GPU tool is a matter of writing one module,
not editing routes.

Adapter contract
----------------
    slug             — URL slug, matches Kendrew Modal app (``bindcraft``,
                       ``rfantibody``, ``boltzgen``, ``pxdesign``, ...).
                       Also used to derive the FLAG_TOOL_<NAME> env var.
    label            — human-readable name shown in UI.
    blurb            — one-line subtitle on the form page.
    presets          — tuple of :class:`Preset` values offered on the form.
    requires_pdb     — if True the form includes a PDB upload field; the
                       generic submit route stages the upload to Supabase
                       Storage and passes a presigned URL to the adapter.
    form_template    — path to the form template under ``templates/``.
    results_partial  — path to the results template rendered inside
                       ``templates/job_detail.html`` on success.
    validate         — callable (form, files) → (inputs_dict, error_msg).
                       Returns inputs_dict=None on validation error.
    build_payload    — callable (inputs, presigned_url) → Kendrew job_spec
                       dict. The generic route forwards this to
                       ``gpu.modal_client.submit``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional


# ---------------------------------------------------------------------------
# Multi-chain target helpers
# ---------------------------------------------------------------------------
# The binder generators (bindcraft, pxdesign, rfdiffusion) take a target that
# may be an oligomer — an IgG1 Fc homodimer binder grips both protomers, and
# designing against one chain aims at half the epitope. The pipeline-side
# contract in llm-proteinDesigner is:
#
#     target_chain:     "A,B"              comma string; "A" behaves as before
#     hotspot_residues: ["A296", "B264"]   chain-prefixed; bare ints still
#                                          accepted and attributed to the
#                                          FIRST target chain
#
# This repo independently arrived at a WHITESPACE convention for the same
# field ("A B C"), which predates the above and is wired through
# shared/pdb_inspect, shared/pdb_preflight, shared/targets and the form copy.
# Both are accepted everywhere; neither side has to migrate.
#
# These helpers keep the three adapters from each growing their own parser.


def parse_target_chains(raw: str) -> list:
    """Split a target-chain field into an ordered, de-duplicated list.

    ``"A"`` -> ``["A"]``; ``"A,B"`` and ``"A B"`` -> ``["A", "B"]``. Order is
    preserved because it drives contig and FASTA concatenation downstream.

    Splitting on only one separator puts this validator at odds with the
    gates that run after it in the same request — ``validate_target_chain``,
    ``validate_hotspots``, and the ``preflight_for_tool`` hard gate all split
    on whitespace — so a comma-only parse is accepted here and then rejected
    three more times before anything reaches Modal.
    """
    ordered: list = []
    for tok in str(raw or "").replace(",", " ").split():
        if tok not in ordered:
            ordered.append(tok)
    return ordered


def parse_hotspot_residues(
    raw: str, target_chains: list
) -> tuple[Optional[list], Optional[str]]:
    """Parse the hotspot field into the pipeline's ``hotspot_residues`` shape.

    Accepts bare integers (``54,56,115``) and chain-prefixed tokens
    (``A296,B264``), mixed freely. Returns ``(residues, None)`` or
    ``(None, error_message)`` to match the adapters' validate() convention.

    Output shape is chosen to keep existing single-chain jobs byte-identical:
    a single target chain with only bare integers still emits plain ints, the
    exact payload submitted before multi-chain existed. Anything else emits
    normalized chain-prefixed strings, which is what the pipelines need to
    tell apart residue 264 on protomer A from residue 264 on protomer B.

    A token naming a chain that is not a target is an error rather than a
    silent drop — a hotspot that quietly disappears yields an untargeted
    design that still completes and still scores.
    """
    if not target_chains:
        return None, "Target chain is required."

    tokens = str(raw or "").replace(",", " ").split()
    if not tokens:
        return None, "At least one hotspot residue is required."

    example = f"{target_chains[0]}296"
    parsed: list = []
    all_bare = True
    for token in tokens:
        try:
            parsed.append((target_chains[0], int(token)))
            continue
        except ValueError:
            pass
        all_bare = False
        for chain in sorted(target_chains, key=len, reverse=True):
            if token.startswith(chain):
                remainder = token[len(chain):].strip()
                try:
                    parsed.append((chain, int(remainder)))
                except ValueError:
                    return None, (
                        f"Hotspot {token!r} must be a chain letter followed by "
                        f"an integer residue number (e.g. {example})."
                    )
                break
        else:
            return None, (
                f"Hotspot {token!r} does not name one of your target chains "
                f"({', '.join(target_chains)}). Use a bare integer residue "
                f"number (e.g. 296, read as chain {target_chains[0]}) or "
                f"prefix it with the chain (e.g. {example})."
            )

    if len(target_chains) == 1 and all_bare:
        return [res for _, res in parsed], None
    return [f"{chain}{res}" for chain, res in parsed], None


@dataclass(frozen=True)
class Preset:
    """One selectable preset on a tool form."""

    slug: str                    # ``standalone`` / ``pilot`` / ``full``
    label: str                   # e.g. "Pilot — your target, ~30 min"
    description: str             # subtitle shown under the option
    requires_pdb: bool = False   # if True, this preset needs a PDB upload + hotspots
    long_running: bool = False   # if True, render "we'll email you" UX (>5 min jobs)


ValidateFn = Callable[
    [Mapping[str, Any], Mapping[str, Any]],
    tuple[Optional[dict], Optional[str]],
]
BuildPayloadFn = Callable[[dict, str], dict]


@dataclass(frozen=True)
class ToolAdapter:
    """Per-tool interface consumed by the generic routes in ``app.py``."""

    slug: str
    label: str
    blurb: str
    presets: tuple[Preset, ...]
    validate: ValidateFn
    build_payload: BuildPayloadFn
    requires_pdb: bool = False
    form_template: str = ""
    results_partial: str = ""
    # The optional design-control field names this tool accepts, in the order
    # its own ``_CONTROLS`` declares them. The form template renders a hidden
    # input per name so a CLONED run re-submits the controls it ran with --
    # without it a cloned seeded run silently becomes a different run, which
    # tests/test_clone_prefill_restore.py::
    # test_every_tool_clone_resubmits_the_same_inputs refuses. That guard
    # drives the round trip off the shared form in
    # tests/test_clone_roundtrip.py, which carries ``seed`` and
    # ``sampling_temp`` only, so it exercises those two and covers the rest by
    # construction: the macro loops over this tuple.
    design_controls: tuple[str, ...] = ()

    def preset_for(self, preset_slug: str) -> Optional[Preset]:
        for p in self.presets:
            if p.slug == preset_slug:
                return p
        return None


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, ToolAdapter] = {}


def register(adapter: ToolAdapter) -> None:
    """Add ``adapter`` to the registry. Re-registering the same slug replaces."""
    _REGISTRY[adapter.slug] = adapter


def get(slug: str) -> Optional[ToolAdapter]:
    return _REGISTRY.get(slug)


def all_adapters() -> list[ToolAdapter]:
    """Return adapters in insertion order."""
    return list(_REGISTRY.values())


# ---------------------------------------------------------------------------
# Design controls (seed + diversity knobs)
# ---------------------------------------------------------------------------
# The four binder generators (bindcraft, boltzgen, pxdesign, rfd4) each leave
# their sampler at one fixed setting because the adapter passes nothing, and
# none of them took a seed. These helpers let a caller set both, per tool,
# without any adapter growing its own int/float/range parser.
#
# The load-bearing property is ABSENCE: a field the caller did not send is
# absent from the returned dict, so ``build_payload`` adds no key, so the
# container appends no argument and builds the argv it built before. Each
# adapter has a test asserting that byte-for-byte
# (tests/test_design_controls.py).
#
# ``spec`` maps a form field name to ``(kind, lo, hi)``. ``kind`` is "int",
# "float" or "str"; ``lo``/``hi`` bound the numeric kinds inclusively and are
# ignored for "str". The key in the returned dict is the form field name, so
# the form field, the stored input, the job_spec parameter and the tool's own
# flag all carry one name and nothing has to translate between them.
#
# Each adapter spreads these FLAT into its ``inputs`` rather than nesting them,
# because ``clone_from`` copies ``job.inputs`` straight into the form's
# ``pre_fill`` (blueprints/tools.py::_normalize_clone_pre_fill) and a nested
# dict could not be refilled from there.
#
# ``seed`` is bounded 0..2**31-1 in each adapter that takes one, which is the
# convention this repo already had: ``tools/esmfold2_design/__init__.py``
# (``SEED_MAX``, :54) has taken a ``seed`` form field on exactly that range
# since before these four did, and its ``n_seeds`` sweeps ``[seed, seed +
# n_seeds)`` -- the same consecutive expansion PXDesign's ``N_max_runs`` uses
# in docker/pxdesign/run_pipeline.py::pxdesign_command.

DesignControlSpec = Mapping[str, tuple]


def parse_design_controls(
    form: Mapping[str, Any], spec: DesignControlSpec
) -> tuple[Optional[dict], Optional[str]]:
    """Read the optional design controls in ``spec`` out of ``form``.

    Returns ``({}, None)`` when the caller sent none of them — the ordinary
    case, and the one that keeps every tool's behaviour unchanged.

    An empty string counts as absent: an HTML form posts every field it
    renders, so a blank numeric input must not become a value. ``None``
    counts as absent for the same reason on the API path.
    """
    out: dict = {}
    for field, (kind, lo, hi) in spec.items():
        raw = form.get(field)
        if raw is None:
            continue
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw:
                continue
        if kind == "str":
            out[field] = str(raw)
            continue
        if isinstance(raw, bool):
            # ``isinstance(True, int)`` is True in Python and ``int(True)`` is
            # 1, so a JSON body carrying ``"seed": true`` would otherwise
            # become seed 1 and run. The same refusal
            # ``coerce_binder_length`` makes in docker/pxdesign.
            return None, f"{field} must be a number, not {raw!r}."
        try:
            value = int(raw) if kind == "int" else float(raw)
        except (TypeError, ValueError):
            unit = "a whole number" if kind == "int" else "a number"
            return None, f"{field} must be {unit}."
        if kind == "float" and not math.isfinite(value):
            # Floats only: Python ints are arbitrary precision, and
            # ``math.isfinite`` converts its argument to a float, so running
            # this for an int kind raises OverflowError on a value of about
            # 310 digits or more. ``_run_validate`` calls ``validate`` with no
            # try/except (blueprints/tools.py:1907), so that surfaced as a 500
            # where the range check below returns a 400. A huge int needs no
            # guard: it compares cleanly against the bounds. Pinned by
            # tests/test_design_controls.py::test_a_huge_integer_is_refused_cleanly.
            #
            # ``nan < lo`` and ``nan > hi`` are BOTH False, so without this a
            # posted ``nan`` passes the range check below and is stored. It
            # then reaches the GPU argv, and on bindcraft it json.dumps into
            # the settings file as a bare ``NaN`` literal, which is not legal
            # JSON and which Postgres refuses on the job_spec JSONB write --
            # after the wallet hold has already been taken. ``inf`` is caught
            # by the range check; ``nan`` is not comparable to anything.
            # Pinned by
            # tests/test_design_controls.py::test_non_finite_floats_are_refused.
            return None, f"{field} must be between {lo} and {hi}."
        if value < lo or value > hi:
            return None, f"{field} must be between {lo} and {hi}."
        out[field] = value
    return out, None
