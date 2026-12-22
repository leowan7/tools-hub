"""Mosaic tool adapter: differentiable Boltz-2 and SolubleMPNN minibinder design.

Modal app: ``ranomics-mosaic-prod``. Container lives in this repo
(``tools/mosaic/``).

Upstream: https://github.com/escalante-bio/mosaic (100% MIT model code and
weights: Mosaic + Boltz-2 via ``jfold`` + SolubleMPNN).

Supports two presets:
- ``single_target``: epitope-targeted minibinder hallucination against one
  target chain with optional author-numbered and residue-identity-verified
  hotspots.
- ``contrastive``: paralog-selective negative design that adds a counter-target
  structure into the same differentiable JAX loss to maximize on-target binding
  while penalizing off-target binding.
"""

from __future__ import annotations

import math
import re
import secrets
from typing import Any, Mapping, Optional

from tools.base import Preset, ToolAdapter, register
from tools.mosaic import run_pipeline as _mosaic_rp

# ---------------------------------------------------------------------------
# Bounds (provisional until Rung 2 to 3 staging timing is measured)
# ---------------------------------------------------------------------------
_MIN_DESIGNS = 1
_MAX_DESIGNS_SINGLE = 16
_MAX_DESIGNS_CONTRASTIVE = 8
_DEFAULT_DESIGNS = 4

_MIN_BINDER_LEN = _mosaic_rp.BINDER_LENGTH_MIN  # 20
_MAX_BINDER_LEN = _mosaic_rp.BINDER_LENGTH_MAX  # 300
_DEFAULT_BINDER_LEN = 65

_MIN_N_STEPS = 10
_MAX_N_STEPS = 150
_DEFAULT_N_STEPS = 75

_MIN_SHARPEN_STEPS = 0
_MAX_SHARPEN_STEPS = 100
_DEFAULT_SHARPEN_STEPS = 50

_MIN_NEGATIVE_WEIGHT = 0.05
_MAX_NEGATIVE_WEIGHT = _mosaic_rp.MAX_NEGATIVE_WEIGHT  # 5.0
_DEFAULT_NEGATIVE_WEIGHT = _mosaic_rp.DEFAULT_NEGATIVE_WEIGHT  # 0.75

_MAX_SEED = 2**31 - 1
_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9]{1,4}$")

VALID_PRESETS = frozenset({"single_target", "contrastive"})
MAX_DESIGNS_BY_PRESET: dict[str, int] = {
    "single_target": _MAX_DESIGNS_SINGLE,
    "contrastive": _MAX_DESIGNS_CONTRASTIVE,
}


def _parse_bool_checkbox(
    form: Mapping[str, Any], key: str, *, default: bool
) -> bool:
    """Parse a form checkbox while distinguishing omitted vs unchecked on POST.

    HTML forms omit unchecked checkboxes on submit, so ``mosaic_form.html``
    ships a hidden ``<key>_present=1`` sentinel alongside default-on checkboxes.
    When the sentinel is present and ``key`` is absent, the user explicitly
    unchecked the box (important for clone fidelity). Programmatic callers that
    send neither key receive ``default``.
    """
    if key in form:
        raw = form.get(key)
        if isinstance(raw, bool):
            return raw
        text = str(raw if raw is not None else "").strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no", ""):
            return False
        return default
    if f"{key}_present" in form:
        return False
    return default


def _parse_hotspot_field(
    raw: Any, label: str
) -> tuple[Optional[list[str]], Optional[str]]:
    """Validate optional Mosaic hotspot tokens via the container's own parser."""
    if raw is None:
        return [], None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return [], None
        source: Any = text
    elif isinstance(raw, (list, tuple)):
        if not raw:
            return [], None
        source = list(raw)
    else:
        return None, f"{label} must be comma-separated residue tokens."

    try:
        specs = _mosaic_rp.parse_hotspot_specs(source)
    except ValueError as exc:
        return None, f"{label} is invalid: {exc}"

    tokens: list[Any] = []
    for s in specs:
        if s.chain is None and s.expected_resname_1 is None and not s.icode:
            tokens.append(int(s.author_resseq))
        elif s.raw and s.raw.strip():
            tokens.append(s.raw.strip())
    return tokens, None


def _parse_chain(
    form: Mapping[str, Any], key: str, label: str
) -> tuple[Optional[str], Optional[str]]:
    """Validate a single Mosaic chain ID (1 to 4 alphanumeric characters)."""
    if key in form:
        chain = str(form.get(key) or "").strip()
        if not chain:
            return None, (
                f"{label} is required. Enter the chain ID from your uploaded "
                "structure (for example A)."
            )
    else:
        chain = "A"
    if len(chain.replace(",", " ").split()) > 1:
        return None, (
            f"Enter one {label.lower()}. Mosaic optimizes against a single "
            "protein chain per uploaded structure."
        )
    if not _CHAIN_ID_RE.fullmatch(chain):
        return None, (
            f"{label} must be 1 to 4 letters or digits (for example A or AA)."
        )
    return chain, None


def _parse_bounded_int(
    raw: Any,
    *,
    label: str,
    default: int,
    lo: int,
    hi: int,
) -> tuple[Optional[int], Optional[str]]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default, None
    if isinstance(raw, bool):
        return None, f"{label} must be a whole number."
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, f"{label} must be a whole number."
    if val < lo or val > hi:
        return None, f"{label} must be between {lo} and {hi}."
    return val, None


def validate(
    form: Mapping[str, Any], files: Mapping[str, Any]
) -> tuple[Optional[dict], Optional[str]]:
    """Coerce form fields into the Mosaic job_spec shape."""
    preset = (str(form.get("preset") or "")).strip() or "single_target"
    if preset not in VALID_PRESETS:
        return None, "Pick a valid Mosaic design mode: Single-target or Paralog-selective contrastive."

    target_chain, err = _parse_chain(form, "target_chain", "Target chain")
    if err:
        return None, err

    hotspot_tokens, err = _parse_hotspot_field(
        form.get("hotspot_residues"), "Hotspot residues"
    )
    if err:
        return None, err

    len_min, err = _parse_bounded_int(
        form.get("binder_length_min"),
        label="Minimum binder length",
        default=_DEFAULT_BINDER_LEN,
        lo=_MIN_BINDER_LEN,
        hi=_MAX_BINDER_LEN,
    )
    if err:
        return None, err

    raw_len_max = form.get("binder_length_max")
    default_len_max = len_min if (raw_len_max is None or not str(raw_len_max).strip()) else _DEFAULT_BINDER_LEN
    len_max, err = _parse_bounded_int(
        raw_len_max,
        label="Maximum binder length",
        default=default_len_max,
        lo=_MIN_BINDER_LEN,
        hi=_MAX_BINDER_LEN,
    )
    if err:
        return None, err
    assert len_min is not None and len_max is not None
    if len_min > len_max:
        return None, (
            f"Minimum binder length ({len_min}) cannot exceed maximum binder "
            f"length ({len_max})."
        )

    max_designs = MAX_DESIGNS_BY_PRESET[preset]
    num_designs, err = _parse_bounded_int(
        form.get("num_designs"),
        label="Number of designs",
        default=_DEFAULT_DESIGNS,
        lo=_MIN_DESIGNS,
        hi=max_designs,
    )
    if err:
        return None, err

    n_steps, err = _parse_bounded_int(
        form.get("n_steps"),
        label="Soft optimization steps",
        default=_DEFAULT_N_STEPS,
        lo=_MIN_N_STEPS,
        hi=_MAX_N_STEPS,
    )
    if err:
        return None, err

    sharpen_steps, err = _parse_bounded_int(
        form.get("sharpen_steps"),
        label="Sharpening steps",
        default=_DEFAULT_SHARPEN_STEPS,
        lo=_MIN_SHARPEN_STEPS,
        hi=_MAX_SHARPEN_STEPS,
    )
    if err:
        return None, err

    raw_seed = form.get("seed")
    if raw_seed is None or (isinstance(raw_seed, str) and not raw_seed.strip()):
        seed = secrets.randbelow(_MAX_SEED + 1)
    else:
        seed, err = _parse_bounded_int(
            raw_seed,
            label="Random seed",
            default=0,
            lo=0,
            hi=_MAX_SEED,
        )
        if err:
            return None, err

    no_cys = _parse_bool_checkbox(form, "no_cys", default=True)
    use_mpnn = _parse_bool_checkbox(form, "use_mpnn", default=True)

    inputs: dict[str, Any] = {
        "preset": preset,
        "target_chain": target_chain,
        "hotspot_residues": hotspot_tokens,
        "binder_length_min": len_min,
        "binder_length_max": len_max,
        "num_designs": num_designs,
        "seed": seed,
        "no_cys": no_cys,
        "use_mpnn": use_mpnn,
        "n_steps": n_steps,
        "sharpen_steps": sharpen_steps,
        "target": f"Your uploaded structure (chain {target_chain})",
    }

    if preset == "contrastive":
        counter_chain, err = _parse_chain(
            form, "counter_target_chain", "Counter-target chain"
        )
        if err:
            return None, err
        counter_hotspots, err = _parse_hotspot_field(
            form.get("counter_hotspot_residues"), "Counter-target hotspot residues"
        )
        if err:
            return None, err

        raw_nw = form.get("negative_weight")
        if raw_nw is None or (isinstance(raw_nw, str) and not raw_nw.strip()):
            negative_weight = _DEFAULT_NEGATIVE_WEIGHT
        elif isinstance(raw_nw, bool):
            return None, "Selectivity weight must be a number."
        else:
            try:
                negative_weight = float(str(raw_nw).strip())
            except (TypeError, ValueError):
                return None, "Selectivity weight must be a number."
            if not math.isfinite(negative_weight):
                return None, "Selectivity weight must be a finite number."
            if (
                negative_weight < _MIN_NEGATIVE_WEIGHT
                or negative_weight > _MAX_NEGATIVE_WEIGHT
            ):
                return None, (
                    f"Selectivity weight must be between {_MIN_NEGATIVE_WEIGHT} "
                    f"and {_MAX_NEGATIVE_WEIGHT}."
                )

        inputs["counter_target_chain"] = counter_chain
        inputs["counter_hotspot_residues"] = counter_hotspots
        inputs["negative_weight"] = round(negative_weight, 4)

    # SSRF defense: never let user form values smuggle presigned URL keys.
    for forbidden in ("input_presigned_url", "counter_target_presigned_url"):
        inputs.pop(forbidden, None)

    return inputs, None


def build_payload(inputs: dict, presigned_url: str) -> dict:
    """Build the ``job_spec`` read by ``tools/mosaic/run_pipeline.py``.

    Presigned URLs are injected separately at top level of ``ToolPayload`` by
    ``gpu.modal_client.ModalClient._build_payload`` so user-controlled fields
    can never override server-signed storage URLs.
    """
    lo = int(inputs.get("binder_length_min", _DEFAULT_BINDER_LEN))
    hi = int(inputs.get("binder_length_max", lo))
    binder_length: Any = lo if lo == hi else [lo, hi]

    spec: dict[str, Any] = {
        "target_chain": inputs["target_chain"],
        "hotspot_residues": list(inputs.get("hotspot_residues") or []),
        "binder_length": binder_length,
        "num_designs": int(inputs["num_designs"]),
        "seed": int(inputs["seed"]),
        "no_cys": bool(inputs.get("no_cys", True)),
        "use_msa": False,
        "use_mpnn": bool(inputs.get("use_mpnn", True)),
        "n_steps": int(inputs.get("n_steps", _DEFAULT_N_STEPS)),
        "sharpen_steps": int(inputs.get("sharpen_steps", _DEFAULT_SHARPEN_STEPS)),
    }
    if inputs.get("preset") == "contrastive":
        spec["counter_target_chain"] = inputs.get("counter_target_chain", "A")
        spec["counter_hotspot_residues"] = list(
            inputs.get("counter_hotspot_residues") or []
        )
        spec["negative_weight"] = float(
            inputs.get("negative_weight", _DEFAULT_NEGATIVE_WEIGHT)
        )
    return spec


adapter = ToolAdapter(
    slug="mosaic",
    label="Mosaic",
    blurb=(
        "Design de novo minibinders by continuous gradient optimization through "
        "Boltz-2 and SolubleMPNN, with optional contrastive negative design "
        "against a paralog counter-target."
    ),
    presets=(
        Preset(
            slug="single_target",
            label="Single-target minibinder design",
            description=(
                "Optimize minibinders directly against one target chain and "
                "optional epitope hotspots using differentiable Boltz-2 and "
                "SolubleMPNN losses. Results are emailed when the run finishes."
            ),
            requires_pdb=True,
            long_running=True,
        ),
        Preset(
            slug="contrastive",
            label="Paralog-selective contrastive design",
            description=(
                "Upload a target and a counter-target paralog structure to "
                "maximize on-target binding while penalizing off-target binding "
                "inside the same optimization loop. Results are emailed when "
                "the run finishes."
            ),
            requires_pdb=True,
            long_running=True,
        ),
    ),
    validate=validate,
    build_payload=build_payload,
    requires_pdb=True,
    form_template="tools/mosaic_form.html",
    results_partial="tools/mosaic_results.html",
)

register(adapter)
