"""Design controls: the seed and diversity parameters, and what they cost.

Every tool here now takes optional controls out of ``job_spec["parameters"]``.
The property this file exists to hold is ABSENCE: with no control supplied,
each adapter must build what it built before. The three
``..._is_unchanged_without_controls`` tests assert whole argv equality against
a LITERAL copy of the old command -- pxdesign, boltzgen and rfd4 -- so a
drifted constant fails here instead of at the next paid run. BindCraft has no
such literal: its seed is an argv fragment (``_seed_args`` returning ``[]``)
and its controls land in a settings file, so it is covered by a dict
comparison of that file against default-plus-cap instead. The per-slug
payload tests compare ``parameters`` as a dict, not as bytes.

Runs fully offline: no container is started, no Modal function is invoked and
no GPU second is spent. The command builders are pure functions over paths.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tools import bindcraft as bindcraft_adapter
from tools import boltzgen as boltzgen_adapter
from tools import pxdesign as pxdesign_adapter
from tools import rfd4 as rfd4_adapter
from tools.base import parse_design_controls
from tools.rfd4.run_pipeline import rfd4_command

REPO = Path(__file__).resolve().parents[1]


def _load(name: str, relpath: str):
    """Import a container entrypoint that is not on a package path."""
    spec = importlib.util.spec_from_file_location(name, str(REPO / relpath))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def px():
    return _load("_px_controls", "docker/pxdesign/run_pipeline.py")


@pytest.fixture(scope="module")
def bg():
    return _load("_bg_controls", "docker/boltzgen/run_pipeline.py")


@pytest.fixture(scope="module")
def bc():
    return _load("_bc_controls", "docker/bindcraft/run_pipeline.py")


# ===========================================================================
# PXDesign
# ===========================================================================

_PX_BASE = [
    "pxdesign", "pipeline",
    "--preset", "preview",
    "-i", "/w/spec.yaml",
    "-o", "/w/out",
    "--N_sample", "8",
    "--dtype", "bf16",
]


def test_pxdesign_argv_is_unchanged_without_controls(px):
    """The pilot path, which passed no tier and therefore no seed."""
    assert px.pxdesign_command("/w/spec.yaml", "/w/out", 8) == _PX_BASE


def test_pxdesign_inline_tiers_keep_their_fixed_seed(px):
    """smoke and mini_pilot stayed reproducible; that must not change."""
    for tier in ("smoke", "mini_pilot"):
        assert px.pxdesign_command(
            "/w/spec.yaml", "/w/out", 8, tier=tier,
        ) == _PX_BASE + ["--seed", "42"]


def test_pxdesign_caller_seed_wins_on_every_tier(px):
    for tier in ("", "smoke", "mini_pilot"):
        assert px.pxdesign_command(
            "/w/spec.yaml", "/w/out", 8, tier=tier, controls={"seed": 7},
        ) == _PX_BASE + ["--seed", "7"]


def test_pxdesign_one_seed_becomes_one_per_round(px):
    """Upstream asserts len(seeds) == N_max_runs; the expansion is why.

    pxdesign/runner/pipeline.py:389 raises inside the container, after the
    image has loaded, so a mismatch here would be paid for.

    Three rounds, which is above the adapter's current ceiling of two: this is
    the container half, and it has to expand whatever reaches it, including an
    input stored while the ceiling was higher.
    """
    cmd = px.pxdesign_command(
        "/w/spec.yaml", "/w/out", 8,
        controls={"seed": 100, "N_max_runs": 3},
    )
    assert cmd[-4:] == ["--N_max_runs", "3", "--seed", "100,101,102"]


def test_pxdesign_inline_tier_expands_the_default_seed(px):
    """A seed count disagreeing with N_max_runs fails a PAID run.

    smoke and mini_pilot supply seed 42 when the caller names none. With
    rounds asked for too, that seed has to be expanded like any other, or
    upstream's ``len(seeds) == N_max_runs`` assertion fires inside the
    container. Resolving the default seed after the expansion, as this did
    before QC, built ``--N_max_runs 2 --seed 42``.
    """
    for tier in ("smoke", "mini_pilot"):
        cmd = px.pxdesign_command(
            "/w/spec.yaml", "/w/out", 8, tier=tier, controls={"N_max_runs": 2},
        )
        assert cmd == _PX_BASE + ["--N_max_runs", "2", "--seed", "42,43"]


def test_pxdesign_highest_seed_is_not_reduced(px):
    """The top of the advertised range must not silently run as seed 0.

    Upstream reduces a ``time.time_ns()`` base mod ``2**31 - 1``; copied onto
    an in-range base that is an identity for every seed but the highest one,
    which it maps to 0 while the log still names the base.
    """
    top = pxdesign_adapter._CONTROLS["seed"][2]
    cmd = px.pxdesign_command("/w/spec.yaml", "/w/out", 8, controls={"seed": top})
    assert cmd == _PX_BASE + ["--seed", str(top)]


def test_non_finite_floats_are_refused():
    """nan is not comparable, so the range check alone lets it through.

    ``nan < lo`` and ``nan > hi`` are both False. A posted nan reached the GPU
    argv and, on bindcraft, json.dump into the settings file as a bare ``NaN``
    literal that is not legal JSON -- and the same value has to round-trip
    through the job_spec JSONB, which Postgres refuses, after the wallet hold
    has been taken. ``inf`` was already caught by the range check.
    """
    spec = {"t": ("float", 0.0, 1.0)}
    for bad in ("nan", "NaN", "-nan", "inf", "-inf"):
        out, err = parse_design_controls({"t": bad}, spec)
        assert out is None, bad
        assert "t" in err
    out, err = parse_design_controls({"t": "0.5"}, spec)
    assert out == {"t": 0.5} and err is None


def test_a_huge_integer_is_refused_cleanly(px):
    """An int control must not be able to raise out of ``validate``.

    Python ints are arbitrary precision and ``math.isfinite`` converts to
    float, so the non-finite guard raised OverflowError on a value of about
    310 digits or more. ``_run_validate`` calls ``validate`` with no
    try/except (blueprints/tools.py:1907), which made that a 500 where the
    range check returns a 400.
    """
    spec = {"seed": ("int", 0, 2**31 - 1)}
    for digits in (400, 5000):
        out, err = parse_design_controls({"seed": "1" + "0" * digits}, spec)
        assert out is None, digits
        assert "seed" in err
    out, err = parse_design_controls({"seed": "7"}, spec)
    assert out == {"seed": 7} and err is None


def test_pxdesign_rounds_without_a_seed_pass_no_seed(px):
    """N_max_runs alone must not invent a seed: upstream derives its own."""
    cmd = px.pxdesign_command("/w/spec.yaml", "/w/out", 8, controls={"N_max_runs": 2})
    assert cmd == _PX_BASE + ["--N_max_runs", "2"]


def test_pxdesign_sampler_controls_reach_the_argv(px):
    cmd = px.pxdesign_command(
        "/w/spec.yaml", "/w/out", 8,
        controls={"N_step": 200, "eta_min": 1.5, "eta_max": 3.0},
    )
    assert cmd[len(_PX_BASE):] == [
        "--N_step", "200", "--eta_min", "1.5", "--eta_max", "3.0",
    ]


def test_pxdesign_reads_only_its_own_control_keys(px):
    """An unrelated parameter must never become a flag."""
    controls = px._design_controls({"parameters": {
        "num_designs": 8, "preset": "preview", "post_filter": True,
        "seed": 5, "N_step": 200,
    }})
    assert controls == {"seed": 5, "N_step": 200}


# ===========================================================================
# BoltzGen
# ===========================================================================

_BG_BASE = [
    "boltzgen", "run", "/w/spec.yaml",
    "--output", "/w/out",
    "--protocol", "protein-anything",
    "--num_designs", "200",
    "--budget", "50",
    "--devices", "1",
]


def test_boltzgen_argv_is_unchanged_without_controls(bg):
    assert bg.boltzgen_command(
        "/w/spec.yaml", "/w/out", "protein-anything", 200, 50,
    ) == _BG_BASE


def test_boltzgen_controls_reach_the_argv(bg):
    cmd = bg.boltzgen_command(
        "/w/spec.yaml", "/w/out", "protein-anything", 200, 50,
        controls={
            "alpha": 0.5,
            "inverse_fold_num_sequences": 4,
            "step_scale": 1.8,
            "noise_scale": 0.98,
            "size_buckets": "60-80:10 80-100:10",
        },
    )
    assert cmd[len(_BG_BASE):] == [
        "--alpha", "0.5",
        "--inverse_fold_num_sequences", "4",
        "--step_scale", "1.8",
        "--noise_scale", "0.98",
        # nargs="+": one flag, one argument per band.
        "--size_buckets", "60-80:10", "80-100:10",
    ]


def test_boltzgen_takes_no_seed(bg):
    """The limitation, asserted rather than only described.

    boltzgen 0.3.2 has no --seed. This reads only this repo -- it never looks
    upstream, so a later boltzgen gaining a seed flag would NOT fail it. What
    it holds is the adapter's half: that ``seed`` is not offered as a control
    and that a seed arriving in the payload anyway is dropped rather than
    turned into a flag the CLI would reject.
    """
    assert "seed" not in bg._CONTROL_KEYS
    cmd = bg.boltzgen_command(
        "/w/spec.yaml", "/w/out", "protein-anything", 200, 50,
        controls={"seed": 42},
    )
    assert cmd == _BG_BASE


# ===========================================================================
# RFD4-Proteina
# ===========================================================================

# Rung 4's invocation, spelled out. tests/test_rfd4_pipeline.py::
# test_the_command_is_rung_4s_command checks the same thing against the
# recorded GPU artefact; this literal is what catches an override APPENDED
# to it.
_RFD4_EXPECTED = [
    "rfd4-generate",
    "inference_experiment=inference_on_user_inputs",
    "hf_ckpt_path=null",
    "ckpt_name=rfd4_proteina_flow-ema.ckpt",
    "delete_failing_pre_oracle=False",
    "inputs=/w/spec.yaml",
    "num_replicates=8",
    "metrics_tags=[design,interchain_interactions,hotspot_conditioning]",
    "out_dir=/w/out",
]


def test_rfd4_argv_is_unchanged_without_controls():
    for controls in (None, {}):
        cmd = rfd4_command(Path("/w/spec.yaml"), Path("/w/out"), 8, controls=controls)
        assert [c.replace("\\", "/") for c in cmd] == _RFD4_EXPECTED


def test_rfd4_controls_append_hydra_overrides():
    cmd = rfd4_command(
        Path("/w/spec.yaml"), Path("/w/out"), 8,
        controls={
            "seed": 11,
            "nsteps": 80,
            "guidance_w": 1.5,
            "hydra_overrides":
                "generation.model.bb_ca.simulation_step_params.tsr_k=24.0",
        },
    )
    assert cmd[len(_RFD4_EXPECTED):] == [
        "seed=11",
        "generation.args.nsteps=80",
        "generation.args.guidance_w=1.5",
        "generation.model.bb_ca.simulation_step_params.tsr_k=24.0",
    ]


@pytest.mark.parametrize("override", [
    "metrics_tags=[design,af3]",
    "generation.dataset.transform.metrics_tags=[af3]",
    "delete_failing_pre_oracle=True",
    "seed=5",
    "generation.args.nsteps=10",
    "~metrics",
    "+metrics.oracle=af3",
    "ckpt_name=other.ckpt",
    "num_replicates=99",
    "out_dir=/tmp/elsewhere",
    "generation.dataset.transform={metrics_tags:[af3]}",
    "generation.args={nsteps:500}",
    # Value spellings: float() takes these, a config grammar may not, and a
    # token Hydra reads as a string fails the run inside the container.
    "generation.model.bb_ca.simulation_step_params.tsr_k=1_0",
    "generation.model.bb_ca.simulation_step_params.tsr_k=\uff11\uff12",
    "generation.model.bb_ca.simulation_step_params.tsr_k=\u0663",
    "generation.model.bb_ca.simulation_step_params.tsr_k=1e400",
    "generation.model.bb_ca.simulation_step_params.tsr_k=0x10",
])
def test_rfd4_refuses_overrides_it_must_not_take(override):
    """Licence first: the AF3 oracle group must stay uncomposed.

    An allow-list of six leaf paths, so every spelling outside those six is
    refused and these cases are examples rather than the boundary. The last
    two are the ones a key-only deny-list let through: a dict value on a
    permitted parent re-composes any leaf beneath it.
    """
    tokens, err = rfd4_adapter._parse_hydra_overrides(override)
    assert tokens is None and err


def test_rfd4_accepts_the_temperature_schedule_paths():
    paths = " ".join([
        "generation.model.bb_ca.simulation_step_params.tsr_k=24.0",
        "generation.model.bb_ca.simulation_step_params.tsr_sigma=5.0",
        "generation.model.bb_ca.simulation_step_params.sc_scale_noise=1.2",
        "generation.model.local_latents.simulation_step_params.tsr_k=6.0",
    ])
    tokens, err = rfd4_adapter._parse_hydra_overrides(paths)
    assert err is None
    assert tokens == paths.split()


# ===========================================================================
# BindCraft
# ===========================================================================

def test_bindcraft_passes_no_seed_without_one(bc):
    assert bc._seed_args({}) == []
    assert bc._seed_args({"parameters": {}}) == []
    assert bc._seed_args({"parameters": {"num_designs": 4}}) == []


def test_bindcraft_passes_a_caller_seed(bc):
    assert bc._seed_args({"parameters": {"seed": 1234}}) == ["--seed", "1234"]


def test_bindcraft_advanced_patch_without_overrides_is_the_default(bc, tmp_path, monkeypatch):
    """The paid path's file must differ from the baked default in ONE key."""
    default = {"max_trajectories": False, "num_seqs": 20, "sampling_temp": 0.1}
    baked = tmp_path / "default_advanced.json"
    baked.write_text(json.dumps(default, indent=2))
    monkeypatch.setattr(bc, "BINDCRAFT_ADVANCED", str(baked))

    path, report = bc._write_patched_advanced(
        str(tmp_path), {}, filename="advanced_pilot.json",
        forced={"max_trajectories": 10},
    )
    written = json.loads(Path(path).read_text())
    assert written == {**default, "max_trajectories": 10}
    assert report["unknown"] == {}


def test_bindcraft_caller_cannot_raise_the_trajectory_cap(bc, tmp_path, monkeypatch):
    """The cost bound is applied last, so an override cannot lift it."""
    baked = tmp_path / "default_advanced.json"
    baked.write_text(json.dumps({"max_trajectories": False, "num_seqs": 20}, indent=2))
    monkeypatch.setattr(bc, "BINDCRAFT_ADVANCED", str(baked))

    path, _ = bc._write_patched_advanced(
        str(tmp_path),
        {"parameters": {"advanced_overrides": {"max_trajectories": 500, "num_seqs": 8}}},
        filename="advanced_pilot.json",
        forced={"max_trajectories": 10},
    )
    written = json.loads(Path(path).read_text())
    assert written["max_trajectories"] == 10
    assert written["num_seqs"] == 8


def test_bindcraft_unknown_advanced_keys_are_reported_not_applied(bc, tmp_path, monkeypatch):
    baked = tmp_path / "default_advanced.json"
    baked.write_text(json.dumps({"num_seqs": 20}, indent=2))
    monkeypatch.setattr(bc, "BINDCRAFT_ADVANCED", str(baked))

    _, report = bc._write_patched_advanced(
        str(tmp_path), {"parameters": {"advanced_overrides": {"renamed_key": 1}}},
    )
    assert report["unknown"] == {"renamed_key": 1}
    assert report["applied"] == {}


# ===========================================================================
# The hub boundary: a submit with no controls builds the payload it did before
# ===========================================================================

_FORMS = {
    "bindcraft": {
        "preset": "pilot", "target_chain": "A", "hotspot_residues": "56,58",
        "binder_length_min": "50", "binder_length_max": "100",
        "num_designs": "4",
    },
    "boltzgen": {
        "preset": "pilot", "target_chain": "A", "hotspot_residues": "56,58",
        "binder_length_min": "50", "binder_length_max": "100",
        "budget": "4", "protocol": "protein-anything",
    },
    "pxdesign": {
        "preset": "pilot", "target_chain": "A", "hotspot_residues": "56,58",
        "binder_length": "80", "num_designs": "8",
    },
    "rfd4": {
        "preset": "binder_design", "target_chain": "A",
        "hotspot_residues": "56,58", "binder_length_min": "60",
        "binder_length_max": "120", "num_designs": "16",
    },
}

_EXPECTED_PARAMETERS = {
    "bindcraft": {
        "binder_length": {"min": 50, "max": 100},
        "num_designs": 4,
    },
    "boltzgen": {
        "binder_length": {"min": 50, "max": 100},
        "num_designs": 200,
        "budget": 4,
        "protocol": "protein-anything",
    },
    "pxdesign": {
        "num_designs": 8,
        "preset": "preview",
        "binder_length": 80,
        "post_filter": True,
    },
    "rfd4": {"n_designs_total": 16},
}

_ADAPTERS = {
    "bindcraft": bindcraft_adapter,
    "boltzgen": boltzgen_adapter,
    "pxdesign": pxdesign_adapter,
    "rfd4": rfd4_adapter,
}


@pytest.mark.parametrize("slug", sorted(_FORMS))
def test_payload_parameters_are_unchanged_without_controls(slug):
    inputs, err = _ADAPTERS[slug].validate(_FORMS[slug], {})
    assert err is None, err
    payload = _ADAPTERS[slug].build_payload(inputs, "")
    assert payload["parameters"] == _EXPECTED_PARAMETERS[slug]


@pytest.mark.parametrize("slug", sorted(_FORMS))
def test_a_blank_control_field_is_absence_not_a_value(slug):
    """An HTML form posts every field it renders, blank ones included."""
    form = dict(_FORMS[slug])
    form.update({key: "" for key in _ADAPTERS[slug]._CONTROLS})
    inputs, err = _ADAPTERS[slug].validate(form, {})
    assert err is None, err
    payload = _ADAPTERS[slug].build_payload(inputs, "")
    assert payload["parameters"] == _EXPECTED_PARAMETERS[slug]


@pytest.mark.parametrize("slug", sorted(_FORMS))
def test_a_seedable_tool_carries_the_seed_into_the_payload(slug):
    """Three of the four take a seed; BoltzGen has none to take."""
    if slug == "boltzgen":
        assert "seed" not in boltzgen_adapter._CONTROLS
        return
    inputs, err = _ADAPTERS[slug].validate({**_FORMS[slug], "seed": "4321"}, {})
    assert err is None, err
    assert _ADAPTERS[slug].build_payload(inputs, "")["parameters"]["seed"] == 4321


@pytest.mark.parametrize("slug", sorted(_FORMS))
def test_inputs_stored_before_this_change_still_build(slug):
    """A campaign created earlier has no control keys in its stored inputs.

    ``shared/compute_campaigns.py`` calls ``build_payload`` on the inputs dict
    read back off the campaign row, which for every campaign created before
    this change carries neither ``design_controls`` nor
    ``advanced_overrides``. Reading those with ``[]`` instead of ``.get`` would
    raise there, after the row and the wallet hold already exist.
    """
    inputs, err = _ADAPTERS[slug].validate(_FORMS[slug], {})
    assert err is None, err
    legacy = {k: v for k, v in inputs.items()
              if k not in _ADAPTERS[slug].adapter.design_controls}
    assert _ADAPTERS[slug].build_payload(legacy, "")["parameters"] == (
        _EXPECTED_PARAMETERS[slug]
    )


@pytest.mark.parametrize("slug", sorted(_FORMS))
def test_the_adapter_declares_its_controls_for_the_clone_form(slug):
    """The form renders a hidden input per declared name, so a clone keeps it.

    Without the declaration the names would be invisible to
    templates/tools/_prefill.html::design_controls and a cloned seeded run
    would re-submit unseeded. The round trip itself is asserted in
    tests/test_clone_prefill_restore.py.
    """
    assert _ADAPTERS[slug].adapter.design_controls == tuple(
        _ADAPTERS[slug]._CONTROLS
    )


@pytest.mark.parametrize("slug", sorted(_FORMS))
def test_an_out_of_range_control_is_refused(slug):
    field = sorted(_ADAPTERS[slug]._CONTROLS)[0]
    kind, lo, hi = _ADAPTERS[slug]._CONTROLS[field]
    if kind == "str":
        pytest.skip(f"{slug}.{field} is a string control, not a bounded number")
    inputs, err = _ADAPTERS[slug].validate({**_FORMS[slug], field: str(hi + 1)}, {})
    assert inputs is None
    assert field in err
