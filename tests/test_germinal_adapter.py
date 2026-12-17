"""Tests for the Germinal adapter's submit-time gate.

Germinal runs for hours and bills by trajectory, so every field this form
accepts has to be rejected here or it is rejected by the container an hour in,
on the customer's money. Pure-function tests: no Flask app, no Supabase, no
Modal.

Three rules carry the most weight and each has its own case below:

* **hotspots are mandatory** — an untargeted run is a different product, and
  upstream's hotspot-conditioned configuration has nothing to condition on;
* **one target chain** — upstream's multi-chain mode is experimental and
  carries a binder-must-be-last chain-order contract a customer upload does not
  satisfy by accident;
* **the stop-early count cannot exceed the trajectory count** — upstream's loop
  takes whichever bound comes first, so such a run silently ignores the goal the
  customer typed.
"""

from __future__ import annotations

import re

import pytest

from tools import germinal
from tools.germinal import build_payload, validate


def _form(**overrides):
    base = {
        "preset": "vhh",
        "target_chain": "A",
        "hotspot_residues": "25,26,39,41",
        "num_designs": "10",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_a_minimal_valid_form_passes():
    inputs, err = validate(_form(), {})
    assert err is None
    assert inputs["target_chain"] == "A"
    assert inputs["hotspot_residues"] == [25, 26, 39, 41]
    assert inputs["max_trajectories"] == 10


def test_trajectories_default_when_the_field_is_blank():
    inputs, err = validate(_form(num_designs=""), {})
    assert err is None
    assert inputs["max_trajectories"] == 10


def test_blank_stop_early_means_run_every_trajectory():
    """Not absent: recorded as the trajectory count, so a clone reproduces it."""
    inputs, err = validate(_form(num_designs="25"), {})
    assert err is None
    assert inputs["max_passing_designs"] == 25


def test_num_designs_mirrors_trajectories_for_the_estimator():
    """shared/wallet_estimates.py scales on ``num_designs``."""
    inputs, err = validate(_form(num_designs="7"), {})
    assert err is None
    assert inputs["num_designs"] == inputs["max_trajectories"] == 7


# ---------------------------------------------------------------------------
# Hotspots
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("25,26,39,41", [25, 26, 39, 41]),
        ("25, 26, 39", [25, 26, 39]),      # spaces after commas
        ("25 26 39", [25, 26, 39]),        # space-separated
        ("A25,A26", [25, 26]),             # chain-prefixed, prefix dropped
        ("25,25,26", [25, 26]),            # duplicate collapsed, order kept
        ("41,25", [41, 25]),               # order preserved, not sorted
    ],
)
def test_hotspot_spellings_parse_to_bare_residue_numbers(raw, expected):
    inputs, err = validate(_form(hotspot_residues=raw), {})
    assert err is None
    assert inputs["hotspot_residues"] == expected


def test_missing_hotspots_is_refused_with_a_reason():
    inputs, err = validate(_form(hotspot_residues=""), {})
    assert inputs is None
    assert "hotspot" in err.lower()
    assert "epitope" in err.lower()


def test_a_hotspot_on_another_chain_is_refused():
    """``B296`` against target chain A must not be read as residue 296 on A."""
    inputs, err = validate(_form(hotspot_residues="B296"), {})
    assert inputs is None
    assert "chain A" in err


def test_an_unparseable_hotspot_is_refused():
    inputs, err = validate(_form(hotspot_residues="xyz"), {})
    assert inputs is None
    assert "residue numbers" in err


# ---------------------------------------------------------------------------
# Chains
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["A,B", "A B"])
def test_two_target_chains_are_refused(raw):
    inputs, err = validate(_form(target_chain=raw), {})
    assert inputs is None
    assert "one target chain" in err.lower()


def test_a_cleared_target_chain_is_refused_not_defaulted():
    """A human who emptied the box is not asking for chain A."""
    inputs, err = validate(_form(target_chain=""), {})
    assert inputs is None
    assert "required" in err.lower()


def test_an_absent_target_chain_key_defaults_to_A():
    """A programmatic caller that omits the field behaves as the form does."""
    form = _form()
    del form["target_chain"]
    inputs, err = validate(form, {})
    assert err is None
    assert inputs["target_chain"] == "A"


# ---------------------------------------------------------------------------
# Trajectory and stop-early bounds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["0", "-1", "41", "1000"])
def test_out_of_range_trajectory_counts_are_refused(raw):
    inputs, err = validate(_form(num_designs=raw), {})
    assert inputs is None
    # Read off the module rather than hard-coded, so moving the cap moves the
    # test with it instead of failing on the message text.
    assert (
        f"between {germinal._MIN_TRAJECTORIES} and {germinal._MAX_TRAJECTORIES}"
        in err
    )


def test_the_trajectory_cap_matches_the_session_ceiling_it_is_derived_from():
    """The cap exists because the container session is 6 h; pin the two.

    ``_MAX_TRAJECTORIES`` is derived in tools/germinal/__init__.py from a
    21600 s session at ~480 s a trajectory, and
    shared/pdb_preflight_rules.py::_GERMINAL carries the same ceiling as
    ``runtime_ceiling_s``. If either moves without the other, the form will
    accept a run the container cannot finish.
    """
    from shared.pdb_preflight_rules import TOOL_RULES

    ceiling_s = TOOL_RULES["germinal"].size.runtime_ceiling_s
    worst_case_s = germinal._MAX_TRAJECTORIES * 480

    # A full-size run at the SLOW end of the README's range must still finish
    # inside the session, with room left for the cold start, trajectory 1's JAX
    # compile and the final uploads.
    assert worst_case_s <= ceiling_s, (
        f"a {germinal._MAX_TRAJECTORIES}-trajectory run is {worst_case_s} s at "
        f"the slow end and cannot finish inside {ceiling_s} s"
    )
    # ...but not so conservative that the cap wastes the session it paid for.
    assert worst_case_s >= ceiling_s * 0.5, (
        "cap leaves more than half the session unusable; either raise the cap "
        "or shorten the session"
    )


@pytest.mark.parametrize("raw", ["abc", "1.5", "1e3", " "])
def test_non_integer_trajectory_counts_are_refused(raw):
    inputs, err = validate(_form(num_designs=raw), {})
    if raw.strip() == "":
        # Blank defaults rather than failing; covered above.
        assert inputs is not None
        return
    assert inputs is None
    assert "whole number" in err


def test_a_stop_early_count_above_the_trajectory_count_is_refused():
    inputs, err = validate(
        _form(num_designs="10", max_passing_designs="50"), {}
    )
    assert inputs is None
    assert "never be reached" in err


def test_a_stop_early_count_equal_to_the_trajectory_count_is_allowed():
    inputs, err = validate(
        _form(num_designs="10", max_passing_designs="10"), {}
    )
    assert err is None
    assert inputs["max_passing_designs"] == 10


def test_a_zero_stop_early_count_is_refused():
    inputs, err = validate(
        _form(num_designs="10", max_passing_designs="0"), {}
    )
    assert inputs is None
    assert "at least 1" in err


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------

def test_scfv_is_refused_by_name_in_release_1():
    inputs, err = validate(_form(preset="scfv"), {})
    assert inputs is None
    assert "scFv" in err


def test_the_preset_defaults_to_vhh():
    form = _form()
    del form["preset"]
    inputs, err = validate(form, {})
    assert err is None
    assert inputs["preset"] == "vhh"


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------

def test_build_payload_carries_both_loop_bounds_and_no_presigned_url():
    inputs, err = validate(
        _form(num_designs="12", max_passing_designs="3"), {}
    )
    assert err is None
    spec = build_payload(inputs, "https://example.invalid/signed")
    assert spec["target_chain"] == "A"
    assert spec["hotspot_residues"] == [25, 26, 39, 41]
    # TOP LEVEL is the load-bearing half: that is where the container reads
    # them. This test used to assert ONLY the nested copies, which is why it
    # passed while the container was taking its own defaults -- it agreed with
    # the adapter instead of with the thing the adapter feeds. The pin that
    # cannot drift that way is
    # tests/test_germinal_container_contract.py::TestThePurchasedRunSize.
    assert spec["max_trajectories"] == 12
    assert spec["max_passing_designs"] == 3
    assert spec["parameters"]["antibody_format"] == "vhh"
    assert spec["parameters"]["max_trajectories"] == 12
    assert spec["parameters"]["max_passing_designs"] == 3
    # The generic submit route attaches the URL itself
    # (blueprints/tools.py:2834-2835); an adapter that embedded it would send
    # it twice under two names.
    assert "example.invalid" not in repr(spec)


def test_the_adapter_is_registered_under_its_slug():
    from tools.base import get

    adapter = get("germinal")
    assert adapter is not None
    assert adapter.requires_pdb is True
    assert adapter.form_template == "tools/germinal_form.html"
    assert adapter.results_partial == "tools/germinal_results.html"

# ---------------------------------------------------------------------------
# The wire name of the run-size field
# ---------------------------------------------------------------------------

def test_the_form_count_field_is_a_name_the_shared_size_parser_reads():
    """The form's count field must be readable by the SHARED size parser.

    The bug this pins: the field shipped as ``max_trajectories``, which
    ``shared/pdb_intake.py::_parse_preflight_size_params`` does not read (it
    reads ``num_designs`` then ``designs_per_shard``). static/js/preflight.js
    forwards the input under its own ``name``, so both /preflight and
    /api/wallet/estimate received no count at all and fell back to
    ``designs_per_run_baseline`` -- 10 trajectories -- for a 1-trajectory run
    and a 40-trajectory run alike. The submit path was never wrong, because it
    parses the VALIDATED inputs, which carry ``num_designs`` either way; only
    the two pre-submit endpoints were blind, which is why nothing failed.

    Asserted against the template rather than against a dict of my own, because
    the template is where the name has to be right.
    """
    from pathlib import Path

    from shared.pdb_intake import _parse_preflight_size_params

    html = (Path(__file__).resolve().parents[1] / "templates" / "tools"
            / "germinal_form.html").read_text(encoding="utf-8")
    names = re.findall(r'<input[^>]*?name="([^"]+)"', html)
    assert names, "no input fields found -- the regex or the template moved"
    readable = [n for n in names
                if _parse_preflight_size_params({n: "7"})[1] == 7]
    assert readable == ["num_designs"], (
        "the run-size field must be named so the shared parser reads it; "
        f"the template's inputs are {names} and the parser reads {readable}"
    )

def test_the_results_page_columns_match_the_registry():
    """The single-run page hardcodes its own column list; it must not drift.

    Two lists describe germinal's columns: ``shared/result_columns.py`` (read by
    the campaign and target-detail pages) and the ``{% set columns %}`` line in
    the per-job template. Dropping ``against_bar`` from the registry alone left
    the single-run page still drawing it -- four columns on one page and three
    on another for the same designs, the extra one an em dash on every row
    because shared/score_legends.py declares no germinal bar.

    The general version of this check, over every tool, is register item 8/10
    and is still open (tests/test_result_columns_sync.py docstring); this is the
    germinal-sized piece of it.
    """
    from pathlib import Path

    from shared.result_columns import columns_for

    html = (Path(__file__).resolve().parents[1] / "templates" / "tools"
            / "germinal_results.html").read_text(encoding="utf-8")
    m = re.search(r"\{%\s*set columns\s*=\s*\[(.*?)\]\s*%\}", html, re.S)
    assert m, "the page's `{% set columns %}` line moved or changed shape"
    in_page = [c.strip().strip("'\"") for c in m.group(1).split(",") if c.strip()]
    assert in_page == list(columns_for("germinal")), (
        f"the page draws {in_page} but the registry says "
        f"{list(columns_for('germinal'))}"
    )
