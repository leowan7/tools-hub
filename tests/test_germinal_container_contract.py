"""The germinal container's result must survive the hub's own interpreters.

Three defects were found by reading these two contracts rather than by running
the tool, and each would have cost a full GPU run to discover:

  1. ``build_candidate`` wrote no ``rank``, and
     webhooks/modal.py::_sanitize_candidate does ``int(cand.get("rank"))`` and
     returns None on failure -- so every streamed design was dropped and
     nothing appeared while the run progressed.
  2. The metrics travelled under germinal's own ``external_*`` names, which
     that same allowlist does not carry, so every number was stripped.
  3. The final result said ``"SUCCESS"``, while
     gpu/modal_client.py::_interpret_pipeline_return accepts only
     ``"COMPLETED"`` and routes anything else to an error -- so a run that
     finished and delivered designs would be reported as having errored.

These tests exercise the REAL functions, not a restatement of them, so a change
to either contract fails here rather than on a customer's job.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


def _pipeline():
    path = _REPO / "tools" / "germinal" / "run_pipeline.py"
    spec = importlib.util.spec_from_file_location("germinal_run_pipeline", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pipeline():
    return _pipeline()


class TestFinalResultStatus:
    def test_success_is_spelled_the_one_word_the_client_accepts(self, pipeline):
        """``_interpret_pipeline_return`` succeeds on COMPLETED and errors on
        every other string, so this is a one-word contract with no synonyms."""
        from gpu.modal_client import _interpret_pipeline_return

        verdict = _interpret_pipeline_return({
            "exit_code": 0,
            "smoke_result": {
                "status": "COMPLETED",
                "runtime_seconds": 120,
                "candidates": [{"rank": 1, "name": "d1", "pdb_key": "d1.pdb"}],
                "designs_completed": 1,
            },
        })
        assert verdict["status"] == "succeeded"
        assert verdict["result"]["candidates"][0]["name"] == "d1"

    def test_the_word_the_wrapper_used_to_write_would_have_errored(self):
        """Guards the fix rather than restating it: if someone 'tidies'
        COMPLETED back to SUCCESS, this shows what that costs."""
        from gpu.modal_client import _interpret_pipeline_return

        verdict = _interpret_pipeline_return({
            "exit_code": 0,
            "smoke_result": {"status": "SUCCESS", "candidates": []},
        })
        assert verdict["status"] == "error"

    def test_the_wrapper_writes_only_those_two_statuses(self, pipeline):
        source = (_REPO / "tools" / "germinal" / "run_pipeline.py").read_text(
            encoding="utf-8")
        written = set()
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith('"status":'):
                written.add(stripped.split(":", 1)[1].strip().rstrip(",").strip('"'))
        assert written == {"COMPLETED", "FAILED"}, written


class TestStreamedCandidateSurvivesTheAllowlist:
    def _candidate(self, pipeline, tmp_path, rank=1):
        pdb = tmp_path / "design_0001.pdb"
        pdb.write_text("ATOM\nEND\n", encoding="utf-8")
        row = {
            # Real upstream TRAJECTORY_METRICS_TO_SAVE (germinal/utils/io.py:42-52,
            # ColabDesign pae/i_pae normalized by /31.0 onto [0, 1]).
            "plddt": "0.84",
            "ptm": "0.79",
            "i_ptm": "0.72",
            "i_pae": "0.21",
            "pae": "0.24",
            "loss": "1.15",
            "helix": "0.05",
            "beta_strand": "0.58",
            # Chai-1 final complex scores (external_pae is Angstroms).
            "external_iptm": "0.81",
            "external_plddt": "0.91",
            "external_pae": "6.2",
            # Normalized [0, 1] higher-is-better score from upstream pDockQ;
            # must NEVER be renamed onto the lower-is-better Angstrom i_pae.
            "external_i_pae": "0.85",
            "external_ptm": "0.88",
            "trajectory_sequence": "QVQLVESGGGLVQAGGSLRLSCAAS",
            "interface_shape_comp": "0.67",
            # Synthetic FreeBindCraft constant + non-measured upstream
            # placeholders, none of which may survive build_candidate.
            "interface_hbonds": "5",
            "lm_ll": "-100",
            "external_chain_ptm": "1",
        }
        return pipeline.build_candidate(pdb, row, "design_0001.pdb", rank=rank)

    def test_the_webhook_keeps_the_design_and_its_numbers(self, pipeline, tmp_path):
        from webhooks.modal import _sanitize_candidate

        kept = _sanitize_candidate(self._candidate(pipeline, tmp_path))
        assert kept is not None, (
            "the streamed candidate was dropped entirely; _sanitize_candidate "
            "returns None when rank is absent or not an int")
        assert kept["iptm"] == pytest.approx(0.81)
        assert kept["plddt"] == pytest.approx(0.91)
        assert kept["pae"] == pytest.approx(6.2)
        assert kept.get("i_pae") is None, (
            "external_i_pae is a [0, 1] higher-is-better score and must never "
            "populate the lower-is-better Angstrom i_pae field")
        assert "sequence" not in kept, (
            "mid-run webhook sanitization strips sequence by design")

    def test_a_candidate_without_rank_is_dropped(self, pipeline, tmp_path):
        """The failure mode the rank fix prevents, stated as a fact about the
        webhook rather than as a comment in the wrapper."""
        from webhooks.modal import _sanitize_candidate

        candidate = self._candidate(pipeline, tmp_path)
        candidate.pop("rank")
        assert _sanitize_candidate(candidate) is None

    def test_no_synthetic_constant_reaches_the_candidate(self, pipeline, tmp_path):
        candidate = self._candidate(pipeline, tmp_path)
        for key in pipeline.SYNTHETIC_METRIC_COLUMNS:
            assert key not in candidate, (
                f"{key} is a constant FreeBindCraft returns to pass a filter, "
                "not a measurement; it must not reach the hub")
        for key in pipeline.NON_MEASURED_UPSTREAM_COLUMNS:
            assert key not in candidate, (
                f"{key} is a non-measured upstream placeholder and must not "
                "reach the hub")

    def test_external_i_pae_is_not_aliased_to_angstrom_i_pae(
            self, pipeline, tmp_path):
        candidate = self._candidate(pipeline, tmp_path)
        assert "i_pae" not in candidate
        assert candidate["pae"] == pytest.approx(6.2)
        assert candidate["trajectory_i_pae"] == pytest.approx(0.21)
        assert candidate["trajectory_pae"] == pytest.approx(0.24)
        assert candidate["trajectory_plddt"] == pytest.approx(0.84)
        assert candidate["trajectory_ptm"] == pytest.approx(0.79)
        assert candidate["trajectory_iptm"] == pytest.approx(0.72)

    def test_af2_trajectory_columns_never_collide_regardless_of_order_or_blanks(
            self, pipeline, tmp_path):
        from webhooks.modal import _sanitize_candidate

        pdb = tmp_path / "design_rev.pdb"
        pdb.write_text("ATOM\nEND\n", encoding="utf-8")
        # Reverse order: external_* BEFORE AF2 trajectory metrics, plus blank
        # external_pae. Chai-1 values must survive untouched and AF2 [0, 1]
        # pae/i_pae must NEVER fall back into pae or i_pae.
        row = {
            "external_iptm": "0.83",
            "external_plddt": "0.92",
            "external_pae": "",
            "external_ptm": "0.89",
            "external_i_pae": "0.88",
            "plddt": "0.75",
            "ptm": "0.71",
            "i_ptm": "0.66",
            "pae": "0.22",
            "i_pae": "0.19",
        }
        cand = pipeline.build_candidate(pdb, row, "design_rev.pdb", rank=1)
        assert cand["iptm"] == pytest.approx(0.83)
        assert cand["plddt"] == pytest.approx(0.92)
        assert cand["ptm"] == pytest.approx(0.89)
        assert "pae" not in cand
        assert "i_pae" not in cand
        assert cand["trajectory_pae"] == pytest.approx(0.22)
        assert cand["trajectory_i_pae"] == pytest.approx(0.19)
        kept = _sanitize_candidate(cand)
        assert kept is not None
        assert kept["iptm"] == pytest.approx(0.83)
        assert kept["plddt"] == pytest.approx(0.92)
        assert kept.get("pae") is None
        assert kept.get("i_pae") is None

    def test_trajectory_sequence_maps_to_sequence_and_feeds_hub_consumers(
            self, pipeline, tmp_path):
        from shared.design_quality import designed_chains
        from shared.exports import _candidate_sequence as export_candidate_seq
        from shared.refold import extract_top_n_sequences

        candidate = self._candidate(pipeline, tmp_path)
        seq = "QVQLVESGGGLVQAGGSLRLSCAAS"
        assert candidate["sequence"] == seq
        assert "trajectory_sequence" not in candidate
        assert export_candidate_seq(candidate) == seq
        assert designed_chains(
            candidate, 0, "germinal", {"candidates": [candidate]},
            {"target_chain": "A"}, [("A", "MKTAYIAKQR"), ("B", seq)],
        ) == ["B"]
        extracted = extract_top_n_sequences({"candidates": [candidate]}, 5)
        assert len(extracted) == 1
        assert extracted[0].sequence == seq

    def test_job_recovery_preserves_pae_from_streamed_partial(
            self, pipeline, tmp_path):
        from shared.job_recovery import _candidate_from_partial
        from webhooks.modal import _sanitize_candidate

        kept = _sanitize_candidate(self._candidate(pipeline, tmp_path))
        recovered = _candidate_from_partial(kept)
        assert recovered["scores"]["ipTM"] == pytest.approx(0.81)
        assert recovered["scores"]["pLDDT"] == pytest.approx(0.91)
        assert recovered["scores"]["pAE"] == pytest.approx(6.2)

    def test_measured_interface_geometry_is_kept_in_the_final_result(
            self, pipeline, tmp_path):
        """It does not survive the webhook allowlist, but it must survive
        build_candidate -- the final candidates list is where it reaches the
        customer."""
        candidate = self._candidate(pipeline, tmp_path)
        assert candidate["interface_shape_comp"] == pytest.approx(0.67)


class TestDeclaredColumnsAreFillable:
    def test_every_declared_column_can_actually_be_filled(self, pipeline, tmp_path):
        """A column header is a claim the number exists
        (shared/result_columns.py's cluster_id note). Each declared germinal
        column must therefore be a key the container can emit, matched the way
        the table matches it -- case-insensitively."""
        from shared.result_columns import columns_for

        assert columns_for("germinal") == ["ipTM", "pLDDT", "pAE"]
        pdb = tmp_path / "d.pdb"
        pdb.write_text("ATOM\nEND\n", encoding="utf-8")
        emitted = pipeline.build_candidate(
            pdb,
            {"external_iptm": "0.8", "external_plddt": "0.9",
             "external_pae": "6.0"},
            "d.pdb", rank=1,
        )
        lowered = {k.lower() for k in emitted}
        for column in columns_for("germinal"):
            if column == "against_bar":
                continue  # a rendered bar, not a stored metric
            assert column.lower() in lowered, (
                f"germinal declares column {column!r} but the container emits "
                f"no such key: {sorted(emitted)}")


class TestRuntimeCeilingsAgreeAcrossFiles:
    """Three files state germinal's runtime budget; they must not drift.

    tests/test_gpu_class_drift.py already holds the GPU class and
    tests/test_runtime_ceiling.py the preflight ceiling. The link this pins is
    the one neither covers: PRESET_CAPS against the Modal function timeout. A
    cap ABOVE the timeout promises the customer runtime the platform kills
    first, and the kill arrives as an opaque failure after hours of billed GPU.
    """

    def _modal_app_constant(self, name: str) -> int:
        import re

        source = (_REPO / "tools" / "germinal" / "modal_app.py").read_text(
            encoding="utf-8")
        match = re.search(rf"^{name} = (\d+)", source, re.M)
        assert match, f"{name} not found as a module-level int in modal_app.py"
        return int(match.group(1))

    def test_preset_cap_equals_the_modal_timeout(self):
        from gpu.modal_client import PRESET_CAPS

        assert PRESET_CAPS[("germinal", "vhh")] == self._modal_app_constant(
            "_MAX_SESSION_S")

    def test_the_preflight_ceiling_fits_inside_the_modal_timeout(self):
        from shared.pdb_preflight_rules import TOOL_RULES

        ceiling = TOOL_RULES["germinal"].size.runtime_ceiling_s
        assert ceiling <= self._modal_app_constant("_MAX_SESSION_S")

    def test_vhh_is_still_the_only_preset_with_a_cap(self):
        """If scFv lands it needs its own cap; without one
        ``preset_cap`` returns 0 and the run is uncapped."""
        from gpu.modal_client import PRESET_CAPS

        germinal_presets = {p for (t, p) in PRESET_CAPS if t == "germinal"}
        assert germinal_presets == {"vhh"}, germinal_presets


# ===========================================================================
# The epitope the customer typed must reach germinal as the SAME residue
# ===========================================================================


def _atom(serial, name, resname, chain, resseq, xyz, element, hetatm=False):
    x, y, z = xyz
    record = "HETATM" if hetatm else "ATOM  "
    return (
        f"{record}{serial:5d} {name:<4s}{' '}{resname:>3s} {chain}{resseq:4d} "
        f"   {x:8.3f}{y:8.3f}{z:8.3f}{1.00:6.2f}{0.00:6.2f}          "
        f"{element:>2s}"
    )


def _residue(serial, resname, chain, resseq, origin):
    """Four backbone atoms, so drop_zero_backbone keeps the residue."""
    ox, oy, oz = origin
    out = []
    for i, (name, element) in enumerate(
            [("N", "N"), ("CA", "C"), ("C", "C"), ("O", "O")]):
        out.append(_atom(serial + i, name, resname, chain, resseq,
                         (ox + i * 1.3, oy, oz), element))
    return out


def _customer_shaped_pdb(tmp_path):
    """A target numbered the way a real upload is, not the way upstream's are.

    Chain A starts at author residue 27, not 1 -- which is the whole defect
    class: every shipped germinal target is numbered 1..N with no gaps, so
    upstream never sees its two readings of a hotspot string disagree.

    It also carries the three things cleanup removes, each placed so that a
    container which skipped cleanup would produce a DIFFERENT map: a water and
    a ligand inside chain A's numbering, and a whole second chain. A residue
    with no O is included too, since that is the one preflight refuses a
    hotspot on (``allow_backbone_only_hotspot`` is True for this tool).
    """
    # 40 residues, not 10: shared/pdb_preflight_rules.py::_GERMINAL sets
    # min_target_aa=30, and a chain under it short-circuits the verdict before
    # the panel ever builds its InputRemap.
    lines = []
    serial = 1
    for n in range(27, 67):           # author 27..66 -> positions 1..40
        lines += _residue(serial, "ALA", "A", n, (n * 4.0, 0.0, 0.0))
        serial += 4
    # A water and a ligand, numbered inside chain A's own range.
    lines.append(_atom(serial, "O", "HOH", "A", 500, (1.0, 1.0, 1.0), "O",
                       hetatm=True))
    serial += 1
    lines.append(_atom(serial, "C1", "NAG", "A", 501, (2.0, 2.0, 2.0), "C",
                       hetatm=True))
    serial += 1
    # A residue modelled to backbone only: N/CA/C and no O.
    for i, (name, element) in enumerate([("N", "N"), ("CA", "C"), ("C", "C")]):
        lines.append(_atom(serial + i, name, element=element, resname="GLY",
                           chain="A", resseq=67, xyz=(400.0 + i, 0.0, 0.0)))
    serial += 3
    # A second chain the customer did not name.
    for n in range(1, 4):
        lines += _residue(serial, "GLY", "B", n, (n * 4.0, 50.0, 0.0))
        serial += 4
    lines.append("END")
    path = tmp_path / "upload.pdb"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestTheTypedEpitopeReachesGerminalUntranslated:
    """The highest-consequence contract in this tool, and a silent one.

    germinal reads a hotspot string in two coordinate systems at once:
    ColabDesign parses ``"A37"`` as author chain + AUTHOR RESIDUE NUMBER, while
    the filter path strips the chain letter and reads the number as a 1-BASED
    POSITION WITHIN THE CHAIN (``germinal/utils/utils.py::idx_from_ranges`` into
    ``filter_utils.compute_hotspot_proximity``). On an upload numbered from
    anything but 1 those are different residues, NOTHING RAISES, and the run
    completes looking successful while the hallucination aimed at one epitope
    and the filters scored another.
    """

    def test_the_hotspot_is_renumbered_not_passed_through(self, pipeline, tmp_path):
        src = _customer_shaped_pdb(tmp_path)
        clean, renumber = pipeline.clean_target(src, "A")

        # Author 27 is the chain's FIRST residue, so it is position 1.
        assert renumber[27] == 1
        assert renumber[66] == 40

        hotspots = pipeline.hotspot_string({"hotspot_residues": [27, 30]},
                                           renumber)
        assert hotspots == "A1,A4", (
            f"hotspot string is {hotspots!r}. 'A27,A30' means the map was "
            "dropped and the author numbers were passed straight through -- "
            "the exact silent-wrong-answer this test exists for."
        )
        assert clean.is_file()

    def test_cleanup_is_what_makes_the_positions_right(self, pipeline, tmp_path):
        """Non-vacuity for the test above, from the other side.

        A container that renumbered the raw upload in file order rather than
        cleaning it first would still turn 27 into 1 -- so that alone proves
        nothing about the water, the ligand and the second chain. This pins the
        cleaned file itself: one chain, ten residues, numbered 1..10.
        """
        src = _customer_shaped_pdb(tmp_path)
        clean, renumber = pipeline.clean_target(src, "A")
        text = clean.read_text(encoding="utf-8")
        chains = {ln[21] for ln in text.splitlines()
                  if ln.startswith(("ATOM  ", "HETATM")) and len(ln) > 21}
        assert chains == {"A"}, f"chain B survived the crop: {chains}"
        assert "HOH" not in text and "NAG" not in text
        assert sorted(renumber.values()) == list(range(1, 41)), (
            f"positions are {sorted(renumber.values())}; the backbone-only "
            "residue 67 or a dropped HETATM is still being counted"
        )
        # And relabel_single_chain, which runs next in main(), accepts it --
        # i.e. the crop is what keeps that function's single-chain refusal off
        # a legitimate multi-chain UPLOAD.
        assert pipeline.relabel_single_chain(clean) == "A"

    def test_the_container_map_is_what_the_preflight_panel_printed(
            self, pipeline, tmp_path):
        """The disclosure has to be TRUE, not merely present.

        shared/pdb_preflight.py's InputRemap promises the customer "you typed
        241, that means A118" before they pay. It derives that from
        ``normalize_for_germinal`` in preview mode; the container derives its
        own from the same function with a real output_path. Same function, same
        bytes, so the two must agree -- and if they ever stop agreeing, the
        page is quoting a residue the run will not use.

        The fixture deliberately does NOT contain the one case where those two
        are known to disagree (a MODRES-mapped HETATM sharing a resSeq with a
        polymer residue in the same chain, recorded in
        shared/pipeline_normalize.py and not closed by this tool), because this
        test asserts agreement and that case is a documented inequality, not a
        regression this test should start failing on.
        """
        from shared.pdb_preflight import preflight_for_tool

        src = _customer_shaped_pdb(tmp_path)
        _clean, renumber = pipeline.clean_target(src, "A")

        verdict = preflight_for_tool(
            "germinal", src.read_bytes(), target_chain="A", hotspots=[27, 33])
        printed = {row["typed"]: row["means"] for row in verdict.remap.hotspots}
        assert printed, (
            "the preflight panel disclosed no hotspot translation at all, so "
            "the customer is told nothing about a renumbering that happens")
        for typed in ("27", "33"):
            assert printed[typed] == f"A{renumber[int(typed)]}", (
                f"the panel tells the customer their {typed} means "
                f"{printed[typed]}, but the container will use "
                f"A{renumber[int(typed)]}"
            )

    def test_a_hotspot_the_structure_does_not_have_fails_before_the_gpu(
            self, pipeline, tmp_path):
        """Upstream raises for this INSIDE ``find_nearby_residues_from_pdb``,
        outside the enclosing try at ``filter_utils.py:722-734`` -- i.e. after
        the GPU time is spent. Here it is refused while the config is written.
        """
        src = _customer_shaped_pdb(tmp_path)
        _clean, renumber = pipeline.clean_target(src, "A")
        with pytest.raises(SystemExit):
            pipeline.hotspot_string({"hotspot_residues": [27, 9999]}, renumber)

    def test_a_hotspot_on_a_residue_cleanup_drops_also_fails(
            self, pipeline, tmp_path):
        """Author 67 is modelled to backbone only (no O), so cleanup drops it
        and it has no position. shared/pdb_preflight_rules.py::_GERMINAL leaves
        ``allow_backbone_only_hotspot`` True for exactly this reason, and that
        refusal is pre-payment; this one is the container's backstop.
        """
        src = _customer_shaped_pdb(tmp_path)
        _clean, renumber = pipeline.clean_target(src, "A")
        assert 67 not in renumber
        with pytest.raises(SystemExit):
            pipeline.hotspot_string({"hotspot_residues": [67]}, renumber)

    def test_a_chain_that_is_not_there_is_refused_by_name(
            self, pipeline, tmp_path):
        src = _customer_shaped_pdb(tmp_path)
        with pytest.raises(SystemExit):
            pipeline.clean_target(src, "Z")

    def test_the_target_chain_defaults_the_way_the_adapter_defaults_it(
            self, pipeline):
        assert pipeline.target_chain_of({}) == "A"
        assert pipeline.target_chain_of({"target_chain": " B "}) == "B"


class TestThePurchasedRunSize:
    """The run size the customer paid for has to reach the container.

    This is the pin the adapter-side test could not be: ``build_payload`` put
    ``max_trajectories`` and ``max_passing_designs`` ONLY under a
    ``parameters`` nest, while ``main`` reads them off ``job_spec`` itself and
    ``grep -n parameters tools/germinal/run_pipeline.py`` finds no reader for
    that nest. Nothing in between flattens it -- blueprints/tools.py::
    tool_submit passes the dict through as ``inputs``, gpu/modal_client.py::
    _build_payload sets ``job_spec=inputs``, tools/germinal/modal_app.py
    forwards ``payload["job_spec"]`` verbatim -- so a purchase of ten
    trajectories reached the container as no key at all and took
    ``parse_bounded_int``'s own defaults: four trajectories, stopping after two
    accepted designs. The money is unaffected (``_priced_params`` prices from
    ``validate()``'s flat ``num_designs``), which is exactly what made it
    silent: the customer is quoted, held and billed for ten and gets four.

    Asserted through the REAL ``parse_bounded_int``, not against the shape, so
    a future change to either side has to keep them agreeing.
    """

    def _job_spec(self, trajectories, passing):
        from tools.germinal import build_payload, validate

        form = {
            "preset": "vhh",
            "target_chain": "A",
            "hotspot_residues": "25,26",
            # ``num_designs`` is the FORM key; ``max_trajectories`` is what
            # validate() stores and the container then reads. See
            # tools/germinal/__init__.py::validate for why the wire name is the
            # shared one.
            "num_designs": str(trajectories),
            "max_passing_designs": str(passing),
        }
        inputs, err = validate(form, {})
        assert err is None, err
        return build_payload(inputs, "https://example.invalid/signed")

    def test_the_container_reads_the_count_the_customer_bought(self, pipeline):
        job_spec = self._job_spec(10, 7)
        assert pipeline.parse_bounded_int(
            job_spec, "max_trajectories", 4, 1, 40) == 10, (
            "the container fell back to its default: the purchased trajectory "
            "count is not where main reads it")
        assert pipeline.parse_bounded_int(
            job_spec, "max_passing_designs", 2, 1, 40) == 7

    def test_the_form_default_is_not_silently_quartered(self, pipeline):
        """The form's own default, which is the common case and the one that
        made this worth a test: 10 trajectories must not run as 4."""
        from tools.germinal import _DEFAULT_TRAJECTORIES

        job_spec = self._job_spec(_DEFAULT_TRAJECTORIES, _DEFAULT_TRAJECTORIES)
        assert pipeline.parse_bounded_int(
            job_spec, "max_trajectories", 4, 1, 40) == _DEFAULT_TRAJECTORIES

    def test_the_largest_run_is_not_quartered_either(self, pipeline):
        from tools.germinal import _MAX_TRAJECTORIES

        job_spec = self._job_spec(_MAX_TRAJECTORIES, 1)
        assert pipeline.parse_bounded_int(
            job_spec, "max_trajectories", 4, 1, 40) == _MAX_TRAJECTORIES


def _active_dockerfile_text(dockerfile_text: str) -> str:
    return "\n".join(
        line for line in dockerfile_text.splitlines()
        if not line.lstrip().startswith("#")
    )


def _check_pdbfixer_dockerfile_pin(dockerfile_text: str, expected_sha: str) -> None:
    """Assert active Dockerfile lines install pdbfixer ONLY from ``expected_sha``."""
    import re

    active_text = _active_dockerfile_text(dockerfile_text)
    pin_re = re.compile(
        r"pdbfixer\s*@\s*git\+https://github\.com/openmm/pdbfixer\.git@"
        r"([0-9a-f]{40})(?=['\"\s\\]|$)"
    )
    matches = list(pin_re.finditer(active_text))
    assert len(matches) == 1, (
        "tools/germinal/Dockerfile.modal must contain exactly one full 40-char "
        f"git-SHA pdbfixer install specifier; found {len(matches)}"
    )
    actual_sha = matches[0].group(1)
    assert actual_sha == expected_sha, (
        f"pdbfixer SHA drifted to {actual_sha}; expected {expected_sha}"
    )
    # Remove the single verified git-SHA specifier and reject any other
    # reference to pdbfixer on active lines (e.g. a trailing `pdbfixer<2`,
    # `pdbfixer == 1.12.0`, `pdbfixer>=1.12`, or bare `pdbfixer`).
    start, end = matches[0].span()
    remainder = active_text[:start] + active_text[end:]
    assert not re.search(r"\bpdbfixer\b", remainder, re.IGNORECASE), (
        "found an unexpected or overriding pdbfixer specifier outside the "
        "single pinned git-SHA install in tools/germinal/Dockerfile.modal"
    )


def _check_openmm_dockerfile_pin(dockerfile_text: str, expected_version: str) -> None:
    """Assert active Dockerfile lines install ``openmm[cuda12]==<version>`` only."""
    import re

    active_text = _active_dockerfile_text(dockerfile_text)
    pin_re = re.compile(
        r"openmm\[cuda12\]==([0-9]+(?:\.[0-9]+)*)(?=['\"\s\\]|$)"
    )
    matches = list(pin_re.finditer(active_text))
    assert len(matches) == 1, (
        "tools/germinal/Dockerfile.modal must install openmm[cuda12]==<version> "
        f"exactly once (bare openmm lacks the CUDA platform); found {len(matches)}"
    )
    assert matches[0].group(1) == expected_version, (
        f"openmm[cuda12] version drifted to {matches[0].group(1)}; expected "
        f"{expected_version}"
    )
    start, end = matches[0].span()
    remainder = active_text[:start] + active_text[end:]
    # Reject any second/bare `openmm` pip specifier (case-insensitive), while
    # allowing ENV vars like OPENMM_PLATFORM_ORDER (trailing `_`) and URLs
    # like github.com/openmm/pdbfixer.git (surrounding `/`).
    assert not re.search(
        r"(?<![A-Za-z0-9_/-])openmm(?:\[[^\]]*\])?(?![A-Za-z0-9_/-])",
        remainder,
        re.IGNORECASE,
    ), "found an unexpected or bare openmm specifier in Dockerfile.modal"


def _check_colabfold_dockerfile_pin(dockerfile_text: str, expected_version: str) -> None:
    """Assert active Dockerfile lines install ``colabfold==<version>`` only."""
    import re

    active_text = _active_dockerfile_text(dockerfile_text)
    pin_re = re.compile(
        r"colabfold==([0-9]+(?:\.[0-9]+)*)(?=['\"\s\\]|$)"
    )
    matches = list(pin_re.finditer(active_text))
    assert len(matches) == 1, (
        "tools/germinal/Dockerfile.modal must pin colabfold==<version> "
        f"exactly once; found {len(matches)}"
    )
    assert matches[0].group(1) == expected_version, (
        f"colabfold version drifted to {matches[0].group(1)}; expected "
        f"{expected_version}"
    )
    start, end = matches[0].span()
    remainder = active_text[:start] + active_text[end:]
    assert not re.search(r"\bcolabfold\b", remainder, re.IGNORECASE), (
        "found an unexpected or unpinned colabfold reference in Dockerfile.modal"
    )


def _executable_python_code(source: str) -> str:
    """Return Python source with ``#`` comments and docstrings removed.

    Prevents comments or docstrings (for example a comment mentioning
    ``OpenMM-CUDA-12`` or ``libOpenMMCUDA.so``) from satisfying assertions that
    check executable build-time validation logic.
    """
    import ast
    import io
    import tokenize

    tree = ast.parse(source)
    docstring_spans: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstring_spans.add((first.value.lineno, first.value.col_offset))

    kept_tokens = [
        tok
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type != tokenize.COMMENT
        and not (tok.type == tokenize.STRING and tok.start in docstring_spans)
    ]
    return tokenize.untokenize(kept_tokens)


def _top_level_imports(source: str) -> set[str]:
    """Return top-level module names imported unconditionally at module scope.

    Inspects only ``tree.body`` rather than ``ast.walk(tree)`` so an import
    hidden inside ``try ... except ImportError: pass``, ``if False:``, or an
    uncalled function cannot satisfy the build-time validation check.
    """
    import ast

    tree = ast.parse(source)
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported


class TestReplacementStackPins:
    """Guard the Dockerfile replacement-stack pins, baked weights, and build checks.

    Covers the build/runtime defects that prevented ``ranomics-germinal-prod``
    from building and functioning end to end:

    - ``pdbfixer==1.10`` never existed on PyPI; upstream FreeBindCraft
      (``5a469149aae943139b47ac9c61eb1f8818c4a939``) pins git commit
      ``5e658a4fb8d2b90d65ca8408c845cbf104ce7099`` (carrying OXT fix #347).
    - bare ``openmm==8.2.0`` lacks the CUDA platform plugin while
      ``openmm_relax(use_gpu_relax=True)`` has no CPU fallback; upstream pins
      ``openmm[cuda12]==8.6.1`` (plus OpenCL ICDs for fallback).
    - ``colabfold`` was unpinned; pinned to ``1.6.3``.
    - FreeBindCraft's ``sc``/``FASPR`` binaries must be executable and
      unlicensed ``DAlphaBall.gcc`` removed.
    - All 8 Chai-1 + ESM2 artifacts must be warmed into ``CHAI_DOWNLOADS_DIR``
      at build time and verified by ``validate_image.py``.
    """

    _EXPECTED_PDBFIXER_SHA = "5e658a4fb8d2b90d65ca8408c845cbf104ce7099"
    _EXPECTED_OPENMM_VERSION = "8.6.1"
    _EXPECTED_COLABFOLD_VERSION = "1.6.3"
    _EXPECTED_CHAI_ARTIFACTS = (
        "conformers_v1.apkl",
        "feature_embedding.pt",
        "bond_loss_input_proj.pt",
        "token_embedder.pt",
        "trunk.pt",
        "diffusion_module.pt",
        "confidence_head.pt",
        "traced_sdpa_esm2_t36_3B_UR50D_fp16.pt",
    )

    def _dockerfile(self) -> str:
        return (_REPO / "tools" / "germinal" / "Dockerfile.modal").read_text(
            encoding="utf-8"
        )

    def _validate_image(self) -> str:
        return (_REPO / "tools" / "germinal" / "validate_image.py").read_text(
            encoding="utf-8"
        )

    def test_dockerfile_pins_pdbfixer_to_upstream_git_sha(self):
        _check_pdbfixer_dockerfile_pin(
            self._dockerfile(), self._EXPECTED_PDBFIXER_SHA
        )

    @pytest.mark.parametrize(
        "bad_dockerfile",
        [
            # Original broken PyPI tag pin
            'RUN python -m pip install "openmm==8.2.0" "pdbfixer==1.10"',
            # Malformed >40-hex SHA suffix
            f'RUN pip install "pdbfixer @ git+https://github.com/openmm/pdbfixer.git@{_EXPECTED_PDBFIXER_SHA}deadbeef"',
            # Floating ceiling overriding an earlier valid pin
            (
                f'RUN pip install "pdbfixer @ git+https://github.com/openmm/pdbfixer.git@{_EXPECTED_PDBFIXER_SHA}"\n'
                'RUN pip install "pdbfixer<2"\n'
            ),
            # Spaced PyPI pin overriding an earlier valid pin
            (
                f'RUN pip install "pdbfixer @ git+https://github.com/openmm/pdbfixer.git@{_EXPECTED_PDBFIXER_SHA}"\n'
                'RUN pip install "pdbfixer == 1.12.0"\n'
            ),
            # Bare unpinned reinstall
            (
                f'RUN pip install "pdbfixer @ git+https://github.com/openmm/pdbfixer.git@{_EXPECTED_PDBFIXER_SHA}"\n'
                "RUN pip install pdbfixer\n"
            ),
        ],
    )
    def test_dockerfile_pin_guard_rejects_bypasses(self, bad_dockerfile):
        with pytest.raises(AssertionError):
            _check_pdbfixer_dockerfile_pin(
                bad_dockerfile, self._EXPECTED_PDBFIXER_SHA
            )

    def test_dockerfile_pins_openmm_cuda12_and_wires_gpu_platforms(self):
        dockerfile = self._dockerfile()
        _check_openmm_dockerfile_pin(dockerfile, self._EXPECTED_OPENMM_VERSION)
        active = _active_dockerfile_text(dockerfile)
        assert "OPENMM_PLATFORM_ORDER=CUDA,OpenCL" in active
        assert "OPENMM_DEFAULT_PLATFORM=CUDA" in active
        assert "ocl-icd-libopencl1" in active
        assert "/etc/OpenCL/vendors/nvidia.icd" in active

    @pytest.mark.parametrize(
        "bad_dockerfile",
        [
            'RUN python -m pip install "openmm==8.2.0"',
            'RUN python -m pip install "openmm==8.6.1"',
            'RUN python -m pip install "openmm[cuda12]==8.2.0"',
            'RUN python -m pip install "openmm[cuda12]==8.6.1"\nRUN pip install "openmm==8.2.0"\n',
            'RUN python -m pip install "openmm[cuda12]==8.6.1"\nRUN pip install openmm freesasa==2.2.1\n',
            'RUN python -m pip install "openmm[cuda12]==8.6.1"\nRUN pip install openmm\nRUN echo done\n',
            'RUN python -m pip install "openmm[cuda12]==8.6.1"\nRUN pip install "OpenMM==8.2.0"\n',
        ],
    )
    def test_openmm_pin_guard_rejects_bare_or_wrong_version(self, bad_dockerfile):
        with pytest.raises(AssertionError):
            _check_openmm_dockerfile_pin(
                bad_dockerfile, self._EXPECTED_OPENMM_VERSION
            )

    def test_dockerfile_pins_colabfold(self):
        _check_colabfold_dockerfile_pin(
            self._dockerfile(), self._EXPECTED_COLABFOLD_VERSION
        )

    @pytest.mark.parametrize(
        "bad_dockerfile",
        [
            "RUN python -m pip install --no-deps colabfold",
            'RUN python -m pip install --no-deps "colabfold==1.6.3"\nRUN pip install colabfold\n',
        ],
    )
    def test_colabfold_pin_guard_rejects_unpinned(self, bad_dockerfile):
        with pytest.raises(AssertionError):
            _check_colabfold_dockerfile_pin(
                bad_dockerfile, self._EXPECTED_COLABFOLD_VERSION
            )

    def test_dockerfile_sets_freebindcraft_binaries_and_warms_chai_weights(self):
        active = _active_dockerfile_text(self._dockerfile())
        assert "chmod +x /opt/freebindcraft/functions/sc /opt/freebindcraft/functions/FASPR" in active
        assert "rm -f /opt/freebindcraft/functions/DAlphaBall.gcc" in active
        # Parent dirs must exist before FileLock opens .download_lock
        assert "${CHAI_DOWNLOADS_DIR}/models_v2" in active
        assert "${CHAI_DOWNLOADS_DIR}/esm" in active
        assert "cached_conformers.get_path()" in active
        for comp in self._EXPECTED_CHAI_ARTIFACTS[1:]:
            assert comp in active, f"Chai-1 build warm step missing {comp}"

    def test_validate_image_imports_replacement_stack_including_pdbfixer(self):
        source = self._validate_image()
        imported = _top_level_imports(source)
        required = {"openmm", "freesasa", "Bio", "pdbfixer"}
        missing = required - imported
        assert not missing, (
            f"tools/germinal/validate_image.py must unconditionally import "
            f"{sorted(required)} at module scope; missing {sorted(missing)}"
        )

    def test_validate_image_checks_freebindcraft_cuda_plugin_and_chai_weights(self):
        code = _executable_python_code(self._validate_image())
        for needle in (
            "_NoAntibodyLM",
            "get_ablm_grad",
            "normalize_ablm_grad",
            "pcgrad",
            "shim._freebindcraft()",
            "_HAS_FREESASA",
            "OpenMM-CUDA-12",
            "libOpenMMCUDA.so",
            "/etc/OpenCL/vendors/nvidia.icd",
            '"sc"',
            '"FASPR"',
            "dun2010bbdep.bin",
            "freesasa_naccess.cfg",
            "DAlphaBall.gcc",
            "abmpnn.pkl",
            *self._EXPECTED_CHAI_ARTIFACTS,
        ):
            assert needle in code, (
                f"tools/germinal/validate_image.py missing executable build-time "
                f"check for {needle}"
            )

    def test_no_antibody_lm_patch_handles_aux_seq_dict_and_2d_array(self):
        """Exercise the real ``_NoAntibodyLM`` class injected by
        ``apply_licence_patches.py`` against both ColabDesign call sites:
        ``design.py:342`` passes ``self.aux["seq"]`` (a dict containing a
        3-D ``logits`` tensor) while ``design.py:703/711`` pass a 2-D one-hot
        array. Both must return a 2-D ``(L, 20)`` float32 zero gradient and
        ``0.0`` log-likelihood.
        """
        import numpy as np

        patch_path = (
            _REPO / "tools" / "germinal" / "germinal_patches" / "apply_licence_patches.py"
        )
        spec = importlib.util.spec_from_file_location("germinal_licence_patches", patch_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        prep_snippets = [
            new for rel, _old, new, _why in mod.EDITS
            if rel == "colabdesign/colabdesign/af/prep.py" and "class _NoAntibodyLM" in new
        ]
        assert len(prep_snippets) == 1, "expected exactly one _NoAntibodyLM patch snippet"
        ns: dict = {}
        exec(prep_snippets[0], ns)
        lm = ns["_NoAntibodyLM"]()

        # Call site 1 (design.py:342): aux["seq"] dict with (1, L, 20) logits
        grad_dict, ll_dict = lm.get_ablm_grad(
            {
                "logits": np.ones((1, 131, 20), dtype=np.float32),
                "pseudo": np.ones((1, 131, 20), dtype=np.float32),
            },
            method=None,
        )
        assert grad_dict.shape == (131, 20)
        assert grad_dict.dtype == np.float32
        assert np.all(grad_dict == 0.0)
        assert ll_dict == 0.0

        # Call site 2 (design.py:703, 711): 2-D one-hot array (L, 20)
        one_hot = np.eye(20, dtype=np.float32)[np.arange(131) % 20]
        grad_arr, ll_arr = lm.get_ablm_grad(one_hot, method="pll")
        assert grad_arr.shape == (131, 20)
        assert grad_arr.dtype == np.float32
        assert np.all(grad_arr == 0.0)
        assert ll_arr == 0.0

    @pytest.mark.parametrize(
        "comment_or_docstring",
        [
            "# OpenMM-CUDA-12 libOpenMMCUDA.so\nx = 1\n",
            '"""OpenMM-CUDA-12 libOpenMMCUDA.so"""\nx = 1\n',
        ],
    )
    def test_validate_image_code_guard_ignores_comments_and_docstrings(
        self, comment_or_docstring
    ):
        stripped = _executable_python_code(comment_or_docstring)
        assert "OpenMM-CUDA-12" not in stripped
        assert "libOpenMMCUDA.so" not in stripped

    @pytest.mark.parametrize(
        "guarded_source",
        [
            "try:\n    import pdbfixer\nexcept ImportError:\n    pass\n",
            "if False:\n    import pdbfixer\n",
            "def _unused():\n    import pdbfixer\n",
        ],
    )
    def test_validate_image_import_guard_rejects_conditional_or_dead_imports(
        self, guarded_source
    ):
        assert "pdbfixer" not in _top_level_imports(guarded_source)


def _check_hosted_run_config(yaml_text: str) -> dict:
    """Validate that ``run/vhh_hosted.yaml`` inherits upstream ``vhh`` before ``_self_``."""
    import yaml

    first_nonempty = next(
        (ln.strip() for ln in yaml_text.splitlines() if ln.strip()), ""
    )
    assert first_nonempty == "# @package _global_", (
        f"run/vhh_hosted.yaml must start with '# @package _global_', got {first_nonempty!r}"
    )
    data = yaml.safe_load(yaml_text)
    assert isinstance(data, dict), "run/vhh_hosted.yaml must parse to a YAML mapping"
    defaults = data.get("defaults")
    assert defaults == ["vhh", "_self_"], (
        "run/vhh_hosted.yaml must declare defaults: [vhh, _self_] in that order "
        "so Hydra merges upstream configs/run/vhh.yaml first and then overlays "
        "the hosted keys (without defaults, run=vhh_hosted drops the base keys "
        f"from configs/run/vhh.yaml including cdr_lengths); got {defaults!r}"
    )
    return data


def _stmt_called_name(stmt) -> str | None:
    """Return the bare function name if ``stmt`` is a direct ``name(...)`` Expr call."""
    import ast

    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
    ):
        return stmt.value.func.id
    return None


def _check_main_warm_container_hygiene(source: str) -> None:
    """Assert ``main()`` resets work dir and clears cached complexes before download
    and clears cached complexes again in ``try/finally``."""
    import ast

    tree = ast.parse(source)
    main_fn = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "main"
        ),
        None,
    )
    assert main_fn is not None, "run_pipeline.py must define top-level main()"

    top_calls = [
        (idx, name)
        for idx, stmt in enumerate(main_fn.body)
        if (name := _stmt_called_name(stmt)) is not None
    ]
    download_indices = [idx for idx, name in top_calls if name == "download_target"]
    assert download_indices, "main() must call download_target(...)"
    first_download = download_indices[0]

    reset_before = [
        idx for idx, name in top_calls
        if name == "reset_work_dir" and idx < first_download
    ]
    assert reset_before, (
        "main() must unconditionally call reset_work_dir() before download_target()"
    )
    clear_before = [
        idx for idx, name in top_calls
        if name == "clear_cached_starting_complexes" and idx < first_download
    ]
    assert clear_before, (
        "main() must unconditionally call clear_cached_starting_complexes() "
        "before download_target()"
    )

    finally_cleared = any(
        _stmt_called_name(f_stmt) == "clear_cached_starting_complexes"
        for stmt in main_fn.body
        if isinstance(stmt, ast.Try)
        for f_stmt in stmt.finalbody
    )
    assert finally_cleared, (
        "main() must unconditionally call clear_cached_starting_complexes() "
        "in a try/finally block"
    )


class TestHostedHydraConfigAndWarmContainerHygiene:
    """Guard against the two bugs caught by the Rung 1 pilot audit:

    1. ``run=vhh_hosted`` without ``defaults: [vhh, _self_]`` replaces upstream
       ``configs/run/vhh.yaml`` instead of inheriting it, crashing
       ``initialize_germinal_run`` on ``cdr_lengths = None``.
    2. Reusing a warm Modal container without clearing ``WORK_DIR`` and
       ``pdbs/hosted_target_*.pdb`` leaks prior-job files into ``_ship_raw``
       and causes upstream's ``if not os.path.exists(starting_pdb_complex)``
       cache check to reuse Job 1's target PDB for Job 2.
    """

    def test_vhh_hosted_inherits_upstream_vhh_and_pins_hosted_overrides(self):
        cfg_path = (
            _REPO / "tools" / "germinal" / "germinal_configs" / "run" / "vhh_hosted.yaml"
        )
        data = _check_hosted_run_config(cfg_path.read_text(encoding="utf-8"))
        assert data["structure_model"] == "chai"
        assert data["ablm_model"] == "none"
        assert data["multi_relax"] is False
        assert data["pregenerate_seeds"] is False, (
            "pregenerate_seeds must stay False so repeat jobs on the same "
            "target draw fresh time_ns seeds instead of replaying upstream's "
            "hardcoded np.random.seed(1) sequence (run_germinal.py:42-53)"
        )
        assert data["save_design_trajectory_plots"] is True
        assert data["save_design_animations"] is False

    @pytest.mark.parametrize(
        "bad_yaml",
        [
            # Original bug: no defaults list at all
            "# @package _global_\nstructure_model: chai\n",
            # Reversed order: upstream vhh would overwrite hosted overrides
            "# @package _global_\ndefaults:\n  - _self_\n  - vhh\nstructure_model: chai\n",
            # Missing _self_
            "# @package _global_\ndefaults:\n  - vhh\nstructure_model: chai\n",
            # Wrong package header
            "# @package run\ndefaults:\n  - vhh\n  - _self_\nstructure_model: chai\n",
        ],
    )
    def test_hosted_run_config_guard_rejects_broken_inheritance(self, bad_yaml):
        with pytest.raises(AssertionError):
            _check_hosted_run_config(bad_yaml)

    def test_clear_cached_starting_complexes_only_removes_hosted_target_files(
        self, pipeline, tmp_path
    ):
        pdbs = tmp_path / "pdbs"
        pdbs.mkdir()
        stale_nb = pdbs / "hosted_target_11_8_18_nb.pdb"
        stale_scfv = pdbs / "hosted_target_11_8_18_scfv.pdb"
        template_nb = pdbs / "nb.pdb"
        shipped_pdl1 = pdbs / "pdl1.pdb"
        for p in (stale_nb, stale_scfv, template_nb, shipped_pdl1):
            p.write_text("ATOM\nEND\n", encoding="utf-8")

        removed = pipeline.clear_cached_starting_complexes(tmp_path)
        assert removed == 2
        assert not stale_nb.exists()
        assert not stale_scfv.exists()
        assert template_nb.exists()
        assert shipped_pdl1.exists()

    def test_reset_work_dir_wipes_stale_prior_job_files(self, pipeline, tmp_path):
        work = tmp_path / "germinal_work"
        old_file = work / "results" / "prior_job" / "designs.csv"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("design_name\nold\n", encoding="utf-8")

        out = pipeline.reset_work_dir(work)
        assert out == work
        assert work.is_dir()
        assert list(work.iterdir()) == []

    def test_main_resets_work_dir_and_clears_cached_starting_complexes(self):
        source = (_REPO / "tools" / "germinal" / "run_pipeline.py").read_text(
            encoding="utf-8"
        )
        _check_main_warm_container_hygiene(source)

    @pytest.mark.parametrize(
        "bad_source",
        [
            # Wrong ordering: reset_work_dir() AFTER download_target() deletes target.pdb
            (
                "def main():\n"
                "    clear_cached_starting_complexes()\n"
                "    download_target('u', 'p')\n"
                "    reset_work_dir()\n"
                "    try:\n"
                "        pass\n"
                "    finally:\n"
                "        clear_cached_starting_complexes()\n"
            ),
            # Missing finally cleanup (even with two calls at top of main)
            (
                "def main():\n"
                "    reset_work_dir()\n"
                "    clear_cached_starting_complexes()\n"
                "    clear_cached_starting_complexes()\n"
                "    download_target('u', 'p')\n"
                "    try:\n"
                "        pass\n"
                "    finally:\n"
                "        pass\n"
            ),
            # Guarded dead code inside if False
            (
                "def main():\n"
                "    if False:\n"
                "        reset_work_dir()\n"
                "        clear_cached_starting_complexes()\n"
                "    download_target('u', 'p')\n"
                "    try:\n"
                "        pass\n"
                "    finally:\n"
                "        clear_cached_starting_complexes()\n"
            ),
        ],
    )
    def test_main_warm_container_hygiene_guard_rejects_broken_wiring(self, bad_source):
        with pytest.raises(AssertionError):
            _check_main_warm_container_hygiene(bad_source)


class TestReadFailureCountsWideCsv:
    """Upstream ``germinal/utils/io.py:473-493`` writes ``failure_counts.csv``
    in wide pandas format (header = reason names, data row = counts). Pilot #3
    caught that the old 2-column ``csv.reader`` loop returned ``{}`` for a
    1-column wide CSV and misread numeric counts as keys for multi-column CSVs.
    """

    def _write_csv(self, tmp_path: Path, experiment: str, content: str) -> None:
        csv_path = tmp_path / "results" / experiment / "failure_counts.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(content, encoding="utf-8")

    def test_single_column_wide_csv_from_pilot_parses_count(self, pipeline, tmp_path):
        self._write_csv(tmp_path, "exp1", "Trajectory_logits_pLDDT\n1\n")
        assert pipeline.read_failure_counts("exp1", work_dir=tmp_path) == {
            "Trajectory_logits_pLDDT": 1,
        }

    def test_multi_column_wide_csv_parses_all_reasons_and_floats(self, pipeline, tmp_path):
        self._write_csv(
            tmp_path,
            "exp2",
            "Trajectory_logits_pLDDT,Trajectory_Clashes,interface_shape_comp\n3,1.0,\n",
        )
        assert pipeline.read_failure_counts("exp2", work_dir=tmp_path) == {
            "Trajectory_logits_pLDDT": 3,
            "Trajectory_Clashes": 1,
        }

    def test_empty_or_missing_failure_counts_returns_empty_dict(self, pipeline, tmp_path):
        self._write_csv(tmp_path, "empty", "")
        assert pipeline.read_failure_counts("empty", work_dir=tmp_path) == {}
        assert pipeline.read_failure_counts("missing", work_dir=tmp_path) == {}


class TestBackfillDeliveredMetrics:
    """When the 60 s watcher sweeps a freshly copied accepted PDB before
    upstream appends its row to ``accepted/designs.csv``, ``delivered`` keeps
    a bare candidate entry. ``backfill_delivered_metrics`` must populate full
    metrics and ``sequence`` before ``smoke_results.json`` is written."""

    def test_backfill_populates_metrics_and_sequence_after_early_sweep(
            self, pipeline, tmp_path, monkeypatch):
        monkeypatch.setattr(pipeline, "WORK_DIR", tmp_path)
        exp = "exp_race"
        acc = tmp_path / "results" / exp / "accepted"
        (acc / "structures").mkdir(parents=True)
        pdb = acc / "structures" / "design_0001.pdb"
        pdb.write_text("ATOM\nEND\n", encoding="utf-8")

        # Initial sweep happened before designs.csv had the row.
        delivered = [pipeline.build_candidate(pdb, {}, "design_0001.pdb", rank=1)]
        assert "iptm" not in delivered[0]
        assert "sequence" not in delivered[0]

        # Upstream then appends the full row (including TRAJECTORY_METRICS_TO_SAVE
        # plus a non-finite NaN cell) to accepted/designs.csv.
        (acc / "designs.csv").write_text(
            "design_name,plddt,ptm,i_ptm,i_pae,pae,loss,lm_ll,helix,beta_strand,"
            "external_iptm,external_plddt,external_pae,"
            "external_i_pae,trajectory_sequence,interface_shape_comp,"
            "interface_hbonds,external_chain_ptm,sc_rmsd\n"
            "design_0001,0.84,0.79,0.72,0.21,0.24,1.1,-100,0.05,0.58,"
            "0.82,0.92,5.8,0.87,QVQLVESGGGLVQAGGSLRL,0.69,5,1,nan\n",
            encoding="utf-8",
        )

        updated = pipeline.backfill_delivered_metrics(exp, delivered)
        assert updated == 1
        cand = delivered[0]
        assert cand["rank"] == 1
        assert cand["name"] == "design_0001"
        assert cand["pdb_key"] == "design_0001.pdb"
        assert cand["iptm"] == pytest.approx(0.82)
        assert cand["plddt"] == pytest.approx(0.92)
        assert cand["pae"] == pytest.approx(5.8)
        assert cand["trajectory_i_pae"] == pytest.approx(0.21)
        assert cand["trajectory_pae"] == pytest.approx(0.24)
        assert cand["sequence"] == "QVQLVESGGGLVQAGGSLRL"
        assert cand["interface_shape_comp"] == pytest.approx(0.69)
        assert "i_pae" not in cand
        assert "interface_hbonds" not in cand
        assert "lm_ll" not in cand
        assert "external_chain_ptm" not in cand
        assert "sc_rmsd" not in cand  # non-finite NaN dropped cleanly

        # Second call is idempotent even when CSV contains a NaN cell.
        assert pipeline.backfill_delivered_metrics(exp, delivered) == 0

    def test_main_calls_backfill_on_both_exit_paths(self):
        source = (_REPO / "tools" / "germinal" / "run_pipeline.py").read_text(
            encoding="utf-8"
        )
        main_body = source.split("def main(", 1)[1]
        assert main_body.count("backfill_delivered_metrics(experiment, delivered)") >= 2
        assert main_body.count("rank_delivered_candidates(delivered)") >= 2

    def test_rank_delivered_candidates_orders_by_descending_iptm_and_reranks(
            self, pipeline):
        delivered = [
            {"rank": 1, "name": "d_low", "iptm": 0.76, "plddt": 0.90, "pae": 6.5},
            {"rank": 2, "name": "d_missing"},
            {"rank": 3, "name": "d_top", "iptm": 0.89, "plddt": 0.92, "pae": 5.1},
            {"rank": 4, "name": "d_tie_better_pae", "iptm": 0.81, "plddt": 0.91, "pae": 5.2},
            {"rank": 5, "name": "d_tie_worse_pae", "iptm": 0.81, "plddt": 0.91, "pae": 6.8},
            {"rank": 6, "name": "d_nan", "iptm": float("nan"), "plddt": 0.95, "pae": 4.0},
        ]
        pipeline.rank_delivered_candidates(delivered)
        assert [c["name"] for c in delivered] == [
            "d_top",
            "d_tie_better_pae",
            "d_tie_worse_pae",
            "d_low",
            "d_nan",
            "d_missing",
        ]
        assert [c["rank"] for c in delivered] == [1, 2, 3, 4, 5, 6]


class TestGerminalHubIntegrationAndCopy:
    """Pins Germinal's ranking, legends, completion email, 5 hub hooks, and
    customer-facing copy rules."""

    def test_ranking_normalization_legends_and_email_caption(self):
        from shared.email import _top_candidate_summary
        from shared.ranking import resolve_metric
        from shared.result_columns import normalize_candidate, primary_metric_for
        from shared.score_legends import get_legend

        raw = {
            "rank": 1,
            "name": "design_0001",
            "pdb_key": "design_0001.pdb",
            "iptm": 0.81,
            "plddt": 0.91,
            "pae": 6.2,
            "ptm": 0.88,
            "sequence": "QVQLVESGGGLVQAGGSLRLSCAAS",
        }
        norm = normalize_candidate(raw, "germinal")
        assert norm["scores"]["ipTM"] == pytest.approx(0.81)
        assert norm["scores"]["pLDDT"] == pytest.approx(0.91)
        assert norm["scores"]["pAE"] == pytest.approx(6.2)
        assert norm["scores"]["pTM"] == pytest.approx(0.88)

        assert primary_metric_for("germinal") == ("ipTM", "desc")
        assert resolve_metric(raw, "germinal", "ipTM") == pytest.approx(0.81)

        for col in ("ipTM", "pLDDT", "pAE"):
            leg = get_legend("germinal", col)
            assert leg is not None, col
            assert "chai-1" in leg["explanation"].lower()

        from types import SimpleNamespace

        job = SimpleNamespace(
            tool="germinal",
            preset="vhh",
            status="succeeded",
            inputs={"target_chain": "A"},
            result={"candidates": [raw]},
            created_at="2026-12-24T00:00:00Z",
        )
        label, value, caption, pdb_key, _verdict, pos_note = _top_candidate_summary(
            job=job, tone="success",
        )
        assert label == "ipTM"
        assert value == "0.810"
        assert "chai-1" in caption.lower()
        assert pdb_key == "design_0001.pdb"
        assert pos_note == ""

        # When headline_candidate picks index > 0 (e.g. skipping a malformed
        # first element), normalize_candidate returning a copy must NOT break
        # the ``rec is top`` identity check for position_note.
        job_second = SimpleNamespace(
            tool="germinal",
            preset="vhh",
            status="succeeded",
            inputs={"target_chain": "A"},
            result={"candidates": ["malformed_row", raw]},
            created_at="2026-12-24T00:00:00Z",
        )
        label2, value2, _cap2, pdb2, _v2, pos_note2 = _top_candidate_summary(
            job=job_second, tone="success",
        )
        assert label2 == "ipTM"
        assert value2 == "0.810"
        assert pdb2 == "design_0001.pdb"
        assert pos_note2 == "not the first design listed"

    def test_all_five_hub_hooks_include_germinal(self):
        from blueprints.tools import _HOTSPOT_TOOLS, _RELATED_TOOLS
        from scout.handoff import VALID_HANDOFF_TOOLS
        from shared.refold import SOURCE_TOOLS
        from shared.scale_up import SCALE_UP, SINGLE_JOB_TOOLS
        from shared.tool_chooser import _NO_BINDER_LENGTH_FIELD

        assert "germinal" in VALID_HANDOFF_TOOLS
        feas_html = (_REPO / "templates" / "scout" / "feasibility.html").read_text(
            encoding="utf-8"
        )
        assert 'value="germinal"' in feas_html
        assert "germinal" in _HOTSPOT_TOOLS
        assert "germinal" in SOURCE_TOOLS
        assert "germinal" in _NO_BINDER_LENGTH_FIELD
        assert "germinal" in SINGLE_JOB_TOOLS
        assert SCALE_UP["germinal"] == ("num_designs", 40)
        assert "germinal" in _RELATED_TOOLS
        job_detail_html = (_REPO / "templates" / "job_detail.html").read_text(
            encoding="utf-8"
        )
        assert "'germinal'" in job_detail_html

    def test_customer_facing_copy_has_no_banned_patterns(self):
        import re

        from tools.germinal import meta as germinal_meta

        def _strip_jinja_comments(text: str) -> str:
            return re.sub(r"\{#.*?#\}", "", text, flags=re.S)

        form_html = _strip_jinja_comments(
            (_REPO / "templates" / "tools" / "germinal_form.html").read_text(
                encoding="utf-8"
            )
        )
        # Drop the shared page <title> suffix ("— Ranomics Tools").
        form_body = form_html.split("{% block content %}", 1)[1]
        results_html = _strip_jinja_comments(
            (_REPO / "templates" / "tools" / "germinal_results.html").read_text(
                encoding="utf-8"
            )
        )
        meta_texts = [
            germinal_meta.about["what_it_is"],
            germinal_meta.about["output_summary"],
            *germinal_meta.about["when_to_use"],
            germinal_meta.PILOT["goal"],
            germinal_meta.PILOT["you_need"],
            germinal_meta.PILOT["next_step"],
        ]
        surfaces = {
            "germinal_form.html": form_body,
            "germinal_results.html": results_html,
            "germinal/meta.py": "\n".join(meta_texts),
        }
        for name, text in surfaces.items():
            assert "\u2014" not in text, f"{name} contains an em-dash"
            assert "&mdash;" not in text, f"{name} contains &mdash;"
            assert "per gpu hour" not in text.lower(), (
                f"{name} quotes a GPU-hour rate")
            assert "hybridoma" not in text.lower(), (
                f"{name} mentions hybridoma for a VHH nanobody")
            # Bare "GPU time" without "cloud " in front.
            assert re.search(r"(?<!cloud )gpu time", text, re.I) is None, (
                f"{name} uses bare 'GPU time' instead of 'cloud GPU time'")
