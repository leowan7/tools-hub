"""Live charging, option (ii) of docs/design/LIVE-CHARGING-2026-10-01.md."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from shared import jobs as jobs_mod
from shared.wallet import (
    REASON_INSUFFICIENT,
    REASON_OK,
    REASON_PER_TOOL_CAP,
    REASON_SELF_SERVE_CEILING,
    REASON_WALLET_FROZEN,
    PreflightResult,
    live_due_usd,
)
from shared.wallet_estimates import TOOL_SPECS, compute_hard_cap, gpu_class_for_job
from shared.wallet_guard import REASON_WALLET_EMPTY, live_charging_enabled, live_start_usd

pytestmark = pytest.mark.usefixtures("isolate_supabase")

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
LIVE = {"af2", "colabfold", "esmfold", "boltz2"}
LIVE_ALL_PRESETS = {"bindcraft", "boltz2", "esmfold2-design", "germinal", "iggm",
                    "mosaic", "proteina", "pxdesign", "rfantibody", "rfd4", "rfdiffusion"}
# 936.78 s, _RFDIFFUSION's one-design run at the 120-aa pivot, at the A100-40GB rate.
RFD_START = Decimal("1.1371")
# A flat $2.00 to start an rfantibody run, the figure Leo picked 2026-10-20.
RFA_START = Decimal("2.00")
# bindcraft's base cap (Leo, PR #431), so the $5 signup credit is refused.
BC_START = Decimal("8.00")
# iggm's base cap, the start minimum Leo picked on 2026-10-16.
IGGM_START = Decimal("3.00")
# Leo, 2026-10-19: a flat $1.00 to start a proteina run.
PROTEINA_START = Decimal("1.00")
# esmfold2-design's base cap, approved by Leo on PR #440 review (2026-10-19).
ESMFOLD2_START = Decimal("15.00")
# A flat $2.00 to start a pxdesign run, the figure Leo picked 2026-10-21: the
# next round figure above a one-design pxdesign run's live cost. See
# shared/wallet_guard.py::live_start_usd.
PXDESIGN_START = Decimal("2.00")
# A flat $1.00 to start an rfd4 run. Proposed in scope §9 item 6, confirmed
# by Leo on 2026-11-04. See shared/wallet_guard.py::live_start_usd.
RFD4_START = Decimal("1.00")
# The live tools that refuse a balance below a start minimum.
# germinal's start minimum is its $8.00 base_hard_cap_usd, the same mechanism
# bindcraft and iggm use (shared/wallet_guard.py::live_start_usd). Unlike every
# other figure here it is NOT derived from a measured first-design time -- no
# Germinal run has executed on this account -- so it is a conservative stand-in
# until rung 3 of docs/scoping/GERMINAL-SCOPE-2026-12-16.md times one.
GERMINAL_START = Decimal("8.00")
# Provisional flat $3.00 start minimum for Mosaic (mirrors iggm so a $5
# minimum top-up covers a run) until Rung 2 to 3 staging timing lands.
MOSAIC_START = Decimal("3.00")
STARTS = {"rfdiffusion": RFD_START, "rfantibody": RFA_START,
          "bindcraft": BC_START, "iggm": IGGM_START,
          "proteina": PROTEINA_START, "esmfold2-design": ESMFOLD2_START,
          "pxdesign": PXDESIGN_START, "rfd4": RFD4_START,
          "germinal": GERMINAL_START, "mosaic": MOSAIC_START}


# ---------------------------------------------------------------------------
# Enable list: only tiers whose container uploads each design as it finishes
# ---------------------------------------------------------------------------


def _upload_sites(tool: str, callee: str = "upload_pdb") -> list[tuple[tuple[str, ...], bool]]:
    """(enclosing function chain, inside a loop) for every ``callee`` call."""
    path = ROOT / "tools" / tool.replace("-", "_") / "run_pipeline.py"
    sites: list = []

    def walk(node, funcs, in_loop):  # noqa: ANN001
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, funcs + (child.name,), False)
                continue
            if isinstance(child, ast.Call) and getattr(child.func, "id", None) == callee:
                sites.append((funcs, in_loop))
            walk(child, funcs, in_loop or isinstance(child, (ast.For, ast.While)))

    walk(ast.parse(path.read_text(encoding="utf-8")), (), False)
    return sites


@pytest.mark.parametrize("tool,chain,needs_loop", [
    ("af2", ("_run_batch", "_dispatch"), False),
    ("colabfold", ("_run_batch", "_dispatch"), False),
    ("esmfold", ("_run_batch_folds",), True),
    ("boltz2", ("main",), True),
    ("proteina", ("_run_shard",), True),
])
def test_live_tools_upload_each_design_mid_run(tool, chain, needs_loop):
    sites = _upload_sites(tool)
    assert sites
    for funcs, in_loop in sites:
        assert funcs == chain
        assert in_loop or not needs_loop


def test_iggm_uploads_and_beats_once_per_design():
    """iggm streams through one sweep, which uploads and beats per design.

    It is listed apart from the tools above because it uploads through
    ``upload_file`` rather than ``upload_pdb``, and the per-design loop lives
    in ``sweep_designs`` rather than in the caller: ``upload_one`` is the
    injected uploader (``_upload_design`` at the call in ``main``).
    """
    assert _upload_sites("iggm", "upload_one") == [(("sweep_designs",), True)]
    assert (("sweep_designs",), True) in _upload_sites("iggm", "send_heartbeat")


def test_rfd4_uploads_and_beats_once_per_design():
    """rfd4 streams through one sweep too, the same shape as iggm's.

    Listed apart for the same reason: the uploader is injected
    (``upload_one`` is the closure over ``_upload_design`` that ``main``
    passes in), so there is no ``upload_pdb`` call to find. Only the
    per-design beat is asserted here; the file's four others are all outside
    any loop (run_pipeline.py:1102, :1113, :1188, :1312).
    """
    assert _upload_sites("rfd4", "upload_one") == [(("sweep_designs",), True)]
    assert (("sweep_designs",), True) in _upload_sites("rfd4", "send_heartbeat")


def test_mosaic_uploads_and_beats_once_per_design():
    """mosaic uploads per-design artifacts and sends a heartbeat inside main's loop."""
    assert _upload_sites("mosaic", "_upload_design_artifacts") == [(("main",), True)]
    assert _upload_sites("mosaic", "upload_file") == [(("_upload_design_artifacts",), True)]
    assert (("main",), True) in _upload_sites("mosaic", "send_heartbeat")


# Live tools whose container is not in this repo, so the heartbeat check
# cannot read them.
OUT_OF_REPO = {"bindcraft", "pxdesign", "rfantibody", "rfdiffusion"}


@pytest.mark.parametrize("tool", sorted((LIVE | LIVE_ALL_PRESETS) - OUT_OF_REPO))
def test_live_tools_send_a_heartbeat(tool):
    assert _upload_sites(tool, "send_heartbeat")


@pytest.mark.parametrize("tool", sorted(OUT_OF_REPO))
def test_out_of_repo_live_tools_have_no_pipeline_here(tool):
    assert not (ROOT / "tools" / tool / "run_pipeline.py").exists()


@pytest.mark.parametrize("tool", ["af2", "colabfold", "esmfold"])
def test_batch_records_reach_the_container_only_on_the_batch_preset(tool):
    import importlib

    build = importlib.import_module(f"tools.{tool}").build_payload
    inputs = {"num_recycles": 3, "use_templates": False, "model_preset": "monomer",
              "fasta_records": [], "fasta_text": ">a\nMK\n",
              "batch_records": [{"name": "a", "sequence": "MK"}]}
    assert "batch_records" in build({**inputs, "preset": "batch"}, "")
    assert "batch_records" not in build({**inputs, "preset": "standalone"}, "")


@pytest.mark.parametrize("preset", ["smoke", "mini_pilot", "full", "batch"])
def test_rfdiffusion_submits_only_the_pilot_tier(preset):
    from tools.rfdiffusion import validate

    assert validate({"preset": preset}, {}) == (None, "Pick a preset.")


@pytest.mark.parametrize("preset", ["", "smoke", "full", "batch"])
def test_bindcraft_submits_only_the_pilot_tier(preset):
    from tools.bindcraft import validate

    assert validate({"preset": preset}, {}) == (None, "Pick a preset.")


@pytest.mark.parametrize("preset", ["smoke", "mini_pilot", "full", "batch"])
def test_rfantibody_submits_only_the_pilot_tier(preset):
    from tools.rfantibody import validate

    assert validate({"preset": preset}, {}) == (None, "Pick a preset.")


@pytest.mark.parametrize("preset", ["smoke", "mini_pilot", "full", "batch"])
def test_pxdesign_submits_only_the_pilot_tier(preset):
    from tools.pxdesign import validate

    assert validate({"preset": preset}, {}) == (None, "Pick a preset.")


@pytest.mark.parametrize("slug", sorted(TOOL_SPECS))
def test_live_charging_only_on_the_enabled_tiers(slug):
    for preset in ("", "standalone", "batch", "pilot", "full", "smoke", "validate"):
        expected = slug in LIVE_ALL_PRESETS or (slug in LIVE and preset == "batch")
        assert live_charging_enabled(slug, {"preset": preset}) is expected


def test_enabled_tools_are_priced_tools():
    assert LIVE | LIVE_ALL_PRESETS <= set(TOOL_SPECS)


# ---------------------------------------------------------------------------
# requires_wallet: a $0 anchor on a live tier; the empty-wallet refusal at balance <= $0
# ---------------------------------------------------------------------------


def _post(slug, form, *, balance=None, state=None, estimate=Decimal("2.00"),
          reason=None, open_run=None, consume=True, cushion=Decimal("1.23")):
    """POST through requires_wallet with the wallet layer faked."""
    from flask import Flask, g

    from shared.wallet_guard import requires_wallet

    state = state if state is not None else {"balance": Decimal(str(balance))}
    seen: dict = {}

    @requires_wallet(tool_slug=slug)
    def handler():
        seen["hold_tx_id"] = g.wallet_hold_tx_id
        seen["live"] = getattr(g, "wallet_live", False)
        g.wallet_hold_consumed = consume
        return "RAN"

    app = Flask(__name__)
    app.config["SECRET_KEY"] = "k"
    app.add_url_rule("/x", view_func=handler, methods=["POST"])
    app.add_url_rule("/tools/<tool>", endpoint="tools.tool_form", view_func=lambda tool: "form")

    def preflight(_uid, _slug, amount, _params):
        bal = state["balance"]
        why = reason or (REASON_OK if bal >= amount else REASON_INSUFFICIENT)
        return PreflightResult(
            allow=why == REASON_OK, reason=why, estimated_cost_usd=amount,
            balance_usd=bal, deficit_usd=max(amount - bal, Decimal("0")),
            hard_cap_usd=Decimal("999"),
        )

    open_mock = MagicMock(side_effect=open_run or (lambda *a: "anchor-1"))
    reserve_mock = MagicMock(return_value="tx-1")
    with app.test_client() as c, patch(
        "shared.wallet_guard.estimated_cost_for_tool", return_value=estimate,
    ), patch(
        "shared.wallet_guard.get_or_create_wallet",
        side_effect=lambda _uid: {"balance_usd": state["balance"]},
    ), patch(
        "shared.wallet_guard.wallet_preflight", side_effect=preflight,
    ), patch(
        "shared.wallet_guard.cushioned_hold_usd", return_value=cushion,
    ), patch(
        "shared.wallet_guard.open_live_run", open_mock,
    ), patch(
        "shared.wallet_guard.wallet_reserve_hold", reserve_mock,
    ), patch(
        "shared.wallet_guard.wallet_release_hold",
    ) as release, patch(
        "shared.wallet_guard.render_template", return_value="GATE",
    ) as render:
        with c.session_transaction() as sess:
            sess["user_id"] = "u-1"
        body = c.post("/x", data=form).get_data(as_text=True)
    gate = render.call_args.kwargs.get("gate_reason") if render.called else None
    return SimpleNamespace(body=body, seen=seen, open=open_mock, reserve=reserve_mock,
                           release=release, gate=gate)


LIVE_FORMS = [("boltz2", {}), ("rfdiffusion", {}), ("rfantibody", {}),
              ("bindcraft", {}), ("iggm", {}), ("pxdesign", {}),
              ("af2", {"preset": "batch"}), ("colabfold", {"preset": "batch"}),
              ("esmfold", {"preset": "batch"})]


@pytest.mark.parametrize("slug,form", [f for f in LIVE_FORMS if f[0] not in STARTS])
def test_live_run_opens_an_anchor_on_any_balance_above_zero(slug, form):
    r = _post(slug, form, balance="0.01")
    assert r.body == "RAN"
    r.open.assert_called_once_with("u-1", slug)
    r.reserve.assert_not_called()
    assert r.seen == {"hold_tx_id": "anchor-1", "live": True}


@pytest.mark.parametrize("tool", sorted(STARTS))
def test_start_minimum_does_not_depend_on_num_designs(tool):
    for n in (1, 4, 10, 100):
        assert live_start_usd(tool, {"num_designs": n}) == STARTS[tool]


def test_start_minimum_is_zero_on_every_other_live_tool():
    for tool in sorted((LIVE | LIVE_ALL_PRESETS) - set(STARTS)):
        assert live_start_usd(tool, {"preset": "batch"}) == 0


@pytest.mark.parametrize("tool", sorted(STARTS))
def test_below_the_start_minimum_is_refused(tool):
    r = _post(tool, {}, balance=STARTS[tool] - Decimal("0.0001"))
    assert r.body == "GATE"
    assert r.gate == REASON_INSUFFICIENT
    r.open.assert_not_called()


@pytest.mark.parametrize("tool", sorted(STARTS))
def test_at_the_start_minimum_opens_an_anchor(tool):
    r = _post(tool, {}, balance=STARTS[tool])
    assert r.body == "RAN"
    r.open.assert_called_once_with("u-1", tool)
    assert r.seen == {"hold_tx_id": "anchor-1", "live": True}


def test_iggm_start_minimum_is_its_base_cap_whatever_the_run_asks_for():
    for params in ({}, {"num_samples": 1}, {"num_samples": 100},
                   {"preset": "cdr_design", "num_samples": 4}):
        assert live_start_usd("iggm", params) == IGGM_START
    assert IGGM_START == TOOL_SPECS["iggm"].base_hard_cap_usd


def test_the_minimum_topup_admits_an_iggm_run():
    from shared.wallet import MIN_TOPUP_USD

    assert IGGM_START < MIN_TOPUP_USD


def test_iggm_below_its_start_minimum_is_refused():
    r = _post("iggm", {}, balance=IGGM_START - Decimal("0.0001"))
    assert r.body == "GATE"
    assert r.gate == REASON_INSUFFICIENT
    r.open.assert_not_called()


def test_proteina_starts_at_one_dollar():
    from shared.pdb_preflight_rules import TOOL_RULES, runtime_estimate_min
    from shared.wallet import MIN_TOPUP_USD
    from shared.wallet_guard import live_due_usd

    for params in ({}, {"num_designs": 1}, {"num_designs": 8}):
        assert live_start_usd("proteina", params) == PROTEINA_START
    one_shard = runtime_estimate_min(TOOL_RULES["proteina"], 120, 8) * 60
    assert live_due_usd("proteina", one_shard, gpu_class_for_job("proteina"), {})         == Decimal("0.9437")
    assert PROTEINA_START < MIN_TOPUP_USD


def test_pxdesign_starts_at_two_dollars():
    from shared.wallet import MIN_TOPUP_USD
    from shared.wallet_guard import live_due_usd

    for params in ({}, {"num_designs": 1}, {"num_designs": 8}):
        assert live_start_usd("pxdesign", params) == PXDESIGN_START
    # The longest one-design smoke run on record, 1051 GPU-s
    # (docs/VALIDATION-LOG.md, row 2026-04-29).
    assert live_due_usd("pxdesign", 1051, gpu_class_for_job("pxdesign"), {})         == Decimal("1.8367")
    assert PXDESIGN_START < MIN_TOPUP_USD


def test_pxdesign_start_minimum_does_not_scale():
    """The gap the flat figure leaves, in figures, so a change to it is visible.

    A larger pilot is admitted on a balance that cannot fund it, where the
    cushioned hold refused it. Sound only once the streaming container is
    deployed: the meter stops the run at $0 and the user keeps what streamed.
    No flat figure closes the gap -- the $13.00 base cap is under a 24-design
    pilot too, and only the scaled cap, which is what the hold used to be,
    covers it. Scaling it is Leo's call (shared/wallet_guard.py::live_start_usd).
    """
    from shared.wallet_estimates import (
        TOOL_SPECS, compute_hard_cap, cushioned_hold_usd, estimated_cost_for_tool,
    )

    expected = {
        1: (Decimal("6.2914"), Decimal("9.4371"), Decimal("13.0000")),
        8: (Decimal("25.1654"), Decimal("37.7481"), Decimal("52.0000")),
        24: (Decimal("75.4963"), Decimal("113.2445"), Decimal("156.0000")),
    }
    for n, (estimate, hold, cap) in expected.items():
        params = {"num_designs": n, "preset": "pilot"}
        assert estimated_cost_for_tool(None, "pxdesign", params) == estimate
        assert cushioned_hold_usd(None, "pxdesign", params) == hold
        assert compute_hard_cap("pxdesign", params) == cap
        # Flat: the same figure admits all three.
        assert live_start_usd("pxdesign", params) == PXDESIGN_START
        assert PXDESIGN_START < hold
    assert TOOL_SPECS["pxdesign"].base_hard_cap_usd < expected[24][0]


def test_pxdesign_below_its_start_minimum_is_refused():
    r = _post("pxdesign", {}, balance=PXDESIGN_START - Decimal("0.0001"))
    assert r.body == "GATE"
    assert r.gate == REASON_INSUFFICIENT
    r.open.assert_not_called()


def test_pxdesign_at_its_start_minimum_opens_an_anchor():
    r = _post("pxdesign", {}, balance=PXDESIGN_START)
    assert r.body == "RAN"
    r.open.assert_called_once_with("u-1", "pxdesign")


def test_rfd4_starts_at_one_dollar():
    """The three figures scope §9 item 6's $1.00 was proposed against.

    Measured, not derived: §5.8 timed the production configuration on an
    8-design run. Leo confirmed the figure on 2026-11-04, so this test is
    what makes a later change to it visible.
    """
    from shared.wallet import MIN_TOPUP_USD
    from shared.wallet_guard import live_due_usd

    gpu = gpu_class_for_job("rfd4")
    for params in ({}, {"nsamples": 1}, {"nsamples": 8}, {"nsamples": 200}):
        assert live_start_usd("rfd4", params) == RFD4_START
    # 128.2 s to the first design; 217.4 s for the whole 8-design run.
    assert live_due_usd("rfd4", 128.2, gpu, {}) == Decimal("0.2240")
    assert live_due_usd("rfd4", 217.4, gpu, {}) == Decimal("0.3799")
    assert RFD4_START < MIN_TOPUP_USD


def test_the_rfd4_cap_mirrors_its_spec():
    """$25.00 in both maps, and above one container's physical maximum.

    The container is one A100-80GB run per job with no fan-out, killed at
    ``_MAX_SESSION_S`` (tools/rfd4/modal_app.py), so the full session below
    IS the physical ceiling on a single rfd4 charge.
    """
    from shared.wallet import PER_JOB_HARD_CAP_USD, compute_charge_usd

    spec = TOOL_SPECS["rfd4"]
    assert PER_JOB_HARD_CAP_USD["rfd4"] == spec.absolute_cap_usd == Decimal("25.00")
    full_session = compute_charge_usd(spec.worst_case_gpu_seconds, spec.gpu_class)
    assert full_session == Decimal("4.7185")
    assert full_session < spec.absolute_cap_usd
    # The scaled cap saturates at the absolute one, and $2.00 x (100/8) hits
    # it exactly, so it is flat from 100 designs to the adapter's 200 ceiling.
    assert compute_hard_cap("rfd4", {"n_designs_total": 100}) == Decimal("25.0000")
    assert compute_hard_cap("rfd4", {"n_designs_total": 200}) == Decimal("25.0000")


def test_the_rfd4_scoring_fold_is_covered_by_boltz2s_existing_cap():
    """§7C.1's scoring leg is a separate boltz2 job, and its cap already fits.

    §7C.4 measured the batched 8-design fold at $0.21-$0.31, with $0.69 as
    the per-design ceiling for the same shape. boltz2's scaled cap at 8
    designs is the headroom over that. The leg's $0 start minimum is
    deliberate and closes at the spawn instead -- ``refold_start_usd``,
    asserted below.
    """
    from shared.wallet_guard import refold_start_usd
    import shared.refold as refold

    assert compute_hard_cap("boltz2", {"n_designs_total": 8}) == Decimal("3.20")
    assert live_start_usd("boltz2", {}) == 0
    # The spawn path exists, so the gate is where the $0 start minimum is
    # made safe. One job per design, each 1 process and 1 record, so the
    # figure is §7C.4's "n=1, one design" row at its slow end -- NOT the
    # batched $0.31, which prices eight records in one process.
    assert "rfd4" in refold.SOURCE_TOOLS
    assert refold_start_usd("boltz2", 1) == Decimal("0.11")
    assert refold_start_usd("boltz2", 8) == Decimal("0.88")
    # No per-fold anchor for these two: each fold asks for its hold.
    assert refold_start_usd("colabfold", 8) > 0
    assert refold_start_usd("esmfold", 8) > 0


def test_proteina_below_its_start_minimum_is_refused():
    r = _post("proteina", {}, balance=PROTEINA_START - Decimal("0.0001"))
    assert r.body == "GATE"
    assert r.gate == REASON_INSUFFICIENT
    r.open.assert_not_called()


def test_proteina_at_its_start_minimum_opens_an_anchor():
    r = _post("proteina", {}, balance=PROTEINA_START)
    assert r.body == "RAN"
    r.open.assert_called_once_with("u-1", "proteina")


def test_iggm_at_its_start_minimum_opens_an_anchor():
    r = _post("iggm", {}, balance=IGGM_START)
    assert r.body == "RAN"
    r.open.assert_called_once_with("u-1", "iggm")
    assert r.seen == {"hold_tx_id": "anchor-1", "live": True}


@pytest.mark.parametrize("balance", ["0", "0.00"])
def test_empty_wallet_is_refused(balance):
    r = _post("boltz2", {}, balance=balance)
    assert r.body == "GATE"
    assert r.gate == REASON_WALLET_EMPTY
    r.open.assert_not_called()


def test_failed_open_shows_the_retry_gate():
    r = _post("boltz2", {}, balance="0.30", open_run=lambda *_a: None)
    assert r.gate == "hold_failed"


def test_failed_open_on_an_emptied_wallet_is_refused_as_empty():
    state = {"balance": Decimal("0.30")}

    def open_run(*_a):
        state["balance"] = Decimal("0")

    assert _post("boltz2", {}, state=state, open_run=open_run).gate == REASON_WALLET_EMPTY


def test_unused_anchor_is_released_on_an_early_return():
    r = _post("boltz2", {}, balance="5", consume=False)
    assert r.body == "RAN"
    assert r.release.call_args.args[0] == "anchor-1"


@pytest.mark.parametrize("why", [REASON_WALLET_FROZEN, REASON_PER_TOOL_CAP, REASON_SELF_SERVE_CEILING])
def test_live_tools_keep_the_other_refusals(why):
    r = _post("boltz2", {}, balance="50", reason=why)
    assert r.gate == why
    r.open.assert_not_called()


# boltzgen is posted with no preset; af2 with one. Neither slug is in
# _LIVE_ALL_PRESETS, so both still take the cushioned hold. This case named
# pxdesign and rfantibody in turn until each went live.
@pytest.mark.parametrize("slug,form", [("af2", {"preset": "standalone"}), ("boltzgen", {})])
def test_other_tools_keep_the_cushioned_hold(slug, form):
    short = _post(slug, form, balance="1.00")
    assert short.gate == REASON_INSUFFICIENT
    short.reserve.assert_not_called()

    ok = _post(slug, form, balance="50")
    assert ok.body == "RAN"
    assert ok.reserve.call_args.args[3] == Decimal("1.23")
    ok.open.assert_not_called()
    assert ok.seen == {"hold_tx_id": "tx-1", "live": False}


def test_free_run_takes_no_hold():
    r = _post("boltz2", {}, balance="0", estimate=Decimal("0"))
    assert r.body == "RAN"
    r.open.assert_not_called()
    r.reserve.assert_not_called()


# ---------------------------------------------------------------------------
# Submit route: the live mark reaches the job row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset,allow,wallet", [
    ("batch", False, {"hold_tx_id": "anchor-1", "estimate_usd": "2.00", "live": True,
                      "tool_slug": "af2"}),
    ("standalone", True, {"hold_tx_id": "tx-1", "estimate_usd": "2.00", "tool_slug": "af2"}),
])
def test_submit_stashes_the_live_mark(monkeypatch, preset, allow, wallet):
    monkeypatch.setenv("FLAG_TOOL_AF2", "on")
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    ctx = SimpleNamespace(user_id="u-test", tier="free", balance=100, email="u@example.com")
    monkeypatch.setattr("blueprints.tools.load_user_context", lambda: ctx)
    fake_job = SimpleNamespace(id="job-1", user_id="u-test", tool="af2", preset=preset,
                               job_token="t" * 64, inputs={})
    pre = PreflightResult(allow=allow, reason=REASON_OK if allow else REASON_INSUFFICIENT,
                          estimated_cost_usd=Decimal("2.00"), balance_usd=Decimal("0.30"),
                          deficit_usd=Decimal("0") if allow else Decimal("1.70"),
                          hard_cap_usd=Decimal("999"))
    with patch("blueprints.tools.create_job", return_value=fake_job) as create_job, patch(
        "blueprints.tools.set_modal_call",
    ), patch("gpu.modal_client.ModalClient.submit",
             return_value={"function_call_id": "fc-1", "gpu_seconds_cap": 600}), patch(
        "shared.wallet_guard.estimated_cost_for_tool", return_value=Decimal("2.00"),
    ), patch("shared.wallet_guard.get_or_create_wallet",
             return_value={"balance_usd": Decimal("0.30")}), patch(
        "shared.wallet_guard.wallet_preflight", return_value=pre,
    ), patch("shared.wallet_guard.cushioned_hold_usd", return_value=Decimal("0.25")), patch(
        "shared.wallet_guard.open_live_run", return_value="anchor-1",
    ), patch("shared.wallet_guard.wallet_reserve_hold", return_value="tx-1"), patch(
        "shared.wallet_guard.wallet_release_hold",
    ), patch("shared.idempotency.get_service_client", return_value=None):
        client = flask_app.test_client()
        with client.session_transaction() as sess:
            sess["user_email"] = "u@example.com"
            sess["user_id"] = "u-test"
        fasta = ">a\nMKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQAPILSRVGDGTQDNLSGAEKAVQVKVKALPDAQFEVVHSLAKWKRQTL\n"
        client.post("/tools/af2/submit", data={"preset": preset, "sequences": fasta, "fasta": fasta},
                    content_type="multipart/form-data")
    create_job.assert_called_once()
    assert create_job.call_args.kwargs["inputs"]["_wallet"] == wallet


# ---------------------------------------------------------------------------
# Estimate endpoint: the form's gate agrees with requires_wallet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool,params,balance,short", [
    ("boltz2", {}, "0.10", False),
    ("af2", {"preset": "batch"}, "0.10", False),
    ("boltz2", {}, "0", True),
    ("af2", {"preset": "standalone"}, "0.10", True),
    ("rfdiffusion", {}, str(RFD_START - Decimal("0.0001")), True),
    ("rfdiffusion", {}, str(RFD_START), False),
    ("rfantibody", {}, str(RFA_START - Decimal("0.0001")), True),
    ("rfantibody", {}, str(RFA_START), False),
    ("bindcraft", {}, str(BC_START - Decimal("0.0001")), True),
    ("bindcraft", {}, str(BC_START), False),
    ("iggm", {}, str(IGGM_START - Decimal("0.0001")), True),
    ("iggm", {}, str(IGGM_START), False),
    ("pxdesign", {}, str(PXDESIGN_START - Decimal("0.0001")), True),
    ("pxdesign", {}, str(PXDESIGN_START), False),
])
def test_estimate_deficit_matches_the_guard(monkeypatch, tool, params, balance, short):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    client = flask_app.test_client()
    with client.session_transaction() as sess:
        sess["user_email"] = "u@example.com"
        sess["user_id"] = "u-test"
    with patch("blueprints.wallet.get_or_create_wallet", return_value={"balance_usd": balance}), \
         patch("blueprints.wallet.estimated_cost_for_tool", return_value=Decimal("0.20")), \
         patch("blueprints.wallet.cushioned_hold_usd", return_value=Decimal("0.25")):
        body = client.get("/api/wallet/estimate", query_string={
            "tool": tool, "params": json.dumps(params),
        }).get_json()
    assert body["hard_block"] is False
    assert (Decimal(body["deficit_usd"]) > 0) is short


# ---------------------------------------------------------------------------
# The meter (campaigns:tick) over an in-memory tool_jobs table
# ---------------------------------------------------------------------------


def _col(row, col):
    if "->" not in col:
        return row.get(col)
    head, *path = col.replace("->>", "->").split("->")
    value = row.get(head)
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value)


class _Query:
    def __init__(self, store, payload=None):
        self.store, self.payload, self.filters, self.one = store, payload, [], False
        self.order_by = None

    def select(self, *_a):
        return self

    def update(self, payload):
        return _Query(self.store, payload)

    def eq(self, col, val):
        self.filters.append((col, lambda v: v == val))
        return self

    def in_(self, col, vals):
        self.filters.append((col, lambda v: v in vals))
        return self

    def order(self, col):
        self.order_by = col
        return self

    def single(self):
        self.one = True
        return self

    def execute(self):
        hits = [r for r in self.store.rows.values()
                if all(test(_col(r, c)) for c, test in self.filters)]
        if self.order_by:
            hits.sort(key=lambda r: r[self.order_by])
        if self.payload is not None:
            for r in hits:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in hits])
        if self.one:
            return SimpleNamespace(data=dict(hits[0]) if hits else None)
        return SimpleNamespace(data=[dict(r) for r in hits])


class _Jobs:
    def __init__(self, *rows):
        self.rows = {r["id"]: r for r in rows}

    def client(self):
        return SimpleNamespace(table=lambda _name: _Query(self))


class _Wallet:
    """debit_live_run as supabase/migrations/0045_live_run_debits.sql writes it:
    take due less taken, as far as the balance goes (the SQL itself is proven
    by scripts/check_live_charging_local_pg.py)."""

    def __init__(self, balance):
        self.balance, self.taken, self.calls = Decimal(balance), {}, []

    def debit(self, hold_tx_id, user_id, due, gpu_seconds, gpu_class):
        self.calls.append((hold_tx_id, user_id, due, gpu_seconds, gpu_class))
        target = due - self.taken.get(hold_tx_id, Decimal("0"))
        take = min(max(target, Decimal("0")), self.balance)
        self.balance -= take
        self.taken[hold_tx_id] = self.taken.get(hold_tx_id, Decimal("0")) + take
        return {"settled": False, "debited": take, "taken": self.taken[hold_tx_id],
                "short": max(target - take, Decimal("0")), "balance_after": self.balance}


GPU = gpu_class_for_job("boltz2", None)


def _job_row(job_id="job-1", wallet=None, **over):
    row = {
        "id": job_id, "user_id": "u-1", "tool": "boltz2", "preset": "pilot",
        "status": "running", "result": None, "error": None,
        "modal_function_call_id": "fc-1", "job_token": "t" * 64,
        "gpu_seconds_used": None, "created_at": "2026-10-01T00:00:00+00:00",
        "started_at": NOW.isoformat(), "completed_at": None,
        "campaign_id": None, "failure_class": None,
        "inputs": {"_wallet": wallet if wallet is not None else {
            "hold_tx_id": "hold-1", "estimate_usd": "2.00", "live": True,
            "tool_slug": over.get("tool", "boltz2"),
        }, "_progress": {"stage": "folding"}},
    }
    row.update(over)
    return row


def _due(seconds, tool="boltz2"):
    return live_due_usd(tool, seconds, gpu_class_for_job(tool, None), {})


def _meter(store, elapsed, *, wallet=None, debit=None, cancel=None, candidates=(),
           reconstruct_exc=None):
    wallet = wallet if wallet is not None else _Wallet("0")
    modal = MagicMock()
    modal.cancel.side_effect = cancel or (lambda _fc: {"ok": True, "error": None})
    rec = MagicMock(side_effect=reconstruct_exc, return_value=list(candidates))
    with patch.object(jobs_mod, "get_service_client", store.client), \
         patch.object(jobs_mod, "_send_completion_email") as email, \
         patch("shared.job_recovery.reconstruct", rec), \
         patch("shared.wallet.debit_live_run", debit or wallet.debit), \
         patch("shared.wallet.settle_live_run") as settle, \
         patch("shared.wallet.settle_hold") as settle_hold, \
         patch("shared.wallet.release_hold") as release:
        summary = jobs_mod.meter_live_runs(
            modal_client=modal, now=NOW + timedelta(seconds=elapsed),
        )
    return SimpleNamespace(summary=summary, modal=modal, settle=settle, wallet=wallet,
                           settle_hold=settle_hold, release=release, email=email, rec=rec)


DESIGNS = [{"name": "d1", "pdb_key": "designs/d1.pdb"},
           {"name": "d2", "pdb_key": "designs/d2.pdb"}]


def test_meter_takes_what_the_run_owes_so_far():
    store, wallet = _Jobs(_job_row()), _Wallet("50")
    first = _meter(store, 60, wallet=wallet)
    assert first.summary == {"debited": 1, "stopped": 0, "cancel_failed": 0, "errors": []}
    assert wallet.calls == [("hold-1", "u-1", _due(60), 60, GPU)]
    assert wallet.taken["hold-1"] == _due(60) > 0

    _meter(store, 120, wallet=wallet)
    assert wallet.taken["hold-1"] == _due(120)
    assert wallet.balance == Decimal("50") - _due(120)
    assert store.rows["job-1"]["status"] == "running"
    first.modal.cancel.assert_not_called()


def test_tick_with_nothing_new_due_debits_nothing():
    store, wallet = _Jobs(_job_row()), _Wallet("50")
    _meter(store, 60, wallet=wallet)
    assert _meter(store, 60, wallet=wallet).summary["debited"] == 0


def test_meter_prices_the_run_on_its_own_params():
    inputs = {"num_samples": 7, "_partial_candidates": [], **_job_row()["inputs"]}
    store = _Jobs(_job_row(inputs=inputs))
    with patch("shared.wallet.live_due_usd", return_value=Decimal("0.01")) as due:
        _meter(store, 60, wallet=_Wallet("50"))
    due.assert_called_once_with("boltz2", 60, GPU, {"num_samples": 7})


ESM2 = "esmfold2-design"


def _esm2_row(n_seeds):
    row = _job_row(tool=ESM2)
    row["inputs"] = {"n_seeds": n_seeds, "batch_size": 3, **row["inputs"]}
    return row


@pytest.mark.parametrize("n_seeds", [1, 4])
def test_meter_counts_every_esmfold2_seed(n_seeds):
    store, wallet = _Jobs(_esm2_row(n_seeds)), _Wallet("500")
    _meter(store, 60, wallet=wallet)
    params = {"n_seeds": n_seeds, "batch_size": 3}
    due = live_due_usd(ESM2, 60 * n_seeds, gpu_class_for_job(ESM2, None), params)
    assert wallet.calls == [("hold-1", "u-1", due, 60 * n_seeds, gpu_class_for_job(ESM2, None))]


def test_balance_stop_on_a_multi_seed_run_bills_every_seed():
    store = _Jobs(_esm2_row(4))
    _meter(store, 300, wallet=_Wallet("0.05"), candidates=DESIGNS)
    assert store.rows["job-1"]["gpu_seconds_used"] == 1200


def test_heartbeat_meter_counts_every_esmfold2_seed():
    job = jobs_mod.ToolJob.from_row(_esm2_row(4))
    with patch.object(jobs_mod, "get_job", return_value=job), \
         patch.object(jobs_mod, "_cas_update") as cas:
        jobs_mod.mid_run_monitor_check("job-1", 90.4)
    assert cas.call_args.args[1] == {"gpu_seconds_used": 360}


def _esm2_seeds_done(done):
    """A 4-seed, batch-3 row where seed{N} streamed ``count`` designs, the last
    ``at`` seconds after started_at."""
    row = _esm2_row(4)
    row["inputs"]["_partial_candidates"] = [
        {"name": f"seed{n}_design_{i}", "rank": 3 * n + i}
        for n, (count, _at) in done.items() for i in range(count)
    ]
    row["inputs"]["_seed_last_design_at"] = {
        f"seed{n}": (NOW + timedelta(seconds=at)).isoformat() for n, (_c, at) in done.items()
    }
    return row


def test_a_seed_that_streamed_its_batch_stops_counting_at_its_last_design():
    # seed0 and seed1 finished at 200 s and 300 s; seed2 has 2 of 3 designs, so
    # it and seed3 still run: 200 + 300 + 2 * 1000.
    row = _esm2_seeds_done({0: (3, 200), 1: (3, 300), 2: (2, 400)})
    assert jobs_mod.billed_gpu_seconds(jobs_mod.ToolJob.from_row(row), 1000) == 2500


def test_balance_stop_bills_finished_seeds_only_to_their_last_design():
    store = _Jobs(_esm2_seeds_done({0: (3, 100), 1: (3, 150), 2: (3, 200)}))
    _meter(store, 300, wallet=_Wallet("0.05"), candidates=DESIGNS)
    assert store.rows["job-1"]["gpu_seconds_used"] == 100 + 150 + 200 + 300


def test_cancel_bills_finished_seeds_only_to_their_last_design():
    job = jobs_mod.ToolJob.from_row(_esm2_seeds_done({0: (3, 30), 1: (3, 60)}))
    with patch.object(jobs_mod, "get_job", return_value=job), \
         patch.object(jobs_mod, "_cas_update") as cas:
        jobs_mod.mid_run_monitor_check("job-1", 90.4)
    assert cas.call_args.args[1] == {"gpu_seconds_used": 30 + 60 + 2 * 90}


def test_a_seed_finishing_after_the_wall_clock_counts_the_wall_clock():
    row = _esm2_seeds_done({0: (3, 5000)})
    assert jobs_mod.billed_gpu_seconds(jobs_mod.ToolJob.from_row(row), 1000) == 4000


def test_single_container_tools_meter_one_gpu():
    job = jobs_mod.ToolJob.from_row(_job_row(inputs={"num_designs": 8, **_job_row()["inputs"]}))
    assert jobs_mod.billed_gpu_seconds(job, 90) == 90


def test_live_meter_and_final_bill_count_seeds_the_same_way():
    from tools.esmfold2_design import modal_app

    children = [(s, {"smoke_result": {"status": "ok", "runtime_seconds": 600}})
                for s in range(3)]
    final = modal_app._aggregate(children, [], {"job_id": "job-1"})["smoke_result"]["runtime_seconds"]
    assert final == jobs_mod.billed_gpu_seconds(jobs_mod.ToolJob.from_row(_esm2_row(3)), 600)


def _with_beats(row, beats):
    """``beats``: seed{N} -> (first, last) beat, in seconds after started_at."""
    row["inputs"]["_seed_beats"] = {
        f"seed{n}": [(NOW + timedelta(seconds=a)).isoformat(),
                     (NOW + timedelta(seconds=b)).isoformat()]
        for n, (a, b) in beats.items()
    }
    return row


def _billed(row, wall):
    return jobs_mod.billed_gpu_seconds(jobs_mod.ToolJob.from_row(row), wall)


def test_a_late_starting_seed_counts_from_its_own_first_beat():
    # seed1 first beat 600 s in; seeds 2 and 3 have not started.
    row = _with_beats(_esm2_row(4), {0: (0, 990), 1: (600, 990)})
    assert _billed(row, 1000) == 1000 + 400


def test_a_seed_that_died_without_streaming_stops_at_its_last_beat():
    row = _with_beats(_esm2_row(2), {0: (0, 990), 1: (0, 300)})
    assert _billed(row, 1000) == 1000 + 300


def test_a_seed_beat_inside_the_stale_window_still_counts_to_now():
    row = _with_beats(_esm2_row(2), {0: (0, 990), 1: (0, 1000 - jobs_mod._SEED_BEAT_STALE_S)})
    assert _billed(row, 1000) == 2000


def test_a_finished_seed_counts_from_its_first_beat_to_its_last_design():
    row = _with_beats(_esm2_seeds_done({0: (3, 400)}), {0: (100, 450), 1: (0, 990)})
    assert _billed(row, 1000) == 300 + 1000


def test_balance_stop_bills_each_seed_over_its_own_beats():
    row = _with_beats(_esm2_row(4), {0: (0, 290), 1: (200, 290), 2: (0, 100)})
    store = _Jobs(row)
    _meter(store, 300, wallet=_Wallet("0.05"), candidates=DESIGNS)
    assert store.rows["job-1"]["gpu_seconds_used"] == 300 + 100 + 100


def test_cancel_bills_each_seed_over_its_own_beats():
    job = jobs_mod.ToolJob.from_row(_with_beats(_esm2_row(4), {0: (0, 90), 1: (60, 90)}))
    with patch.object(jobs_mod, "get_job", return_value=job), \
         patch.object(jobs_mod, "_cas_update") as cas:
        jobs_mod.mid_run_monitor_check("job-1", 90.4)
    assert cas.call_args.args[1] == {"gpu_seconds_used": 90 + 30}


def test_esmfold2_start_minimum_covers_the_most_one_seed_can_owe():
    from shared.wallet import MIN_TOPUP_USD

    assert ESMFOLD2_START == TOOL_SPECS[ESM2].base_hard_cap_usd
    assert live_due_usd(ESM2, 5400, gpu_class_for_job(ESM2, None), {"n_seeds": 1}) == ESMFOLD2_START
    assert ESMFOLD2_START > MIN_TOPUP_USD


# Leo, 2026-10-24: "scale the $15 by seeds".
@pytest.mark.parametrize("params, seeds", [
    ({"n_seeds": 1}, 1),
    ({"n_seeds": 4}, 4),
    ({"parameters": {"n_seeds": 4}}, 4),
    ({}, 1),
    ({"n_seeds": "abc"}, 1),
    ({"n_seeds": float("nan")}, 1),
    ({"n_seeds": 0}, 1),
    ({"n_seeds": 65}, 64),
    ({"n_seeds": 10**9}, 64),
])
def test_esmfold2_start_minimum_scales_with_seeds(params, seeds):
    from tools.esmfold2_design import N_SEEDS_MAX

    assert N_SEEDS_MAX == 64
    assert live_start_usd(ESM2, params) == ESMFOLD2_START * seeds


@pytest.mark.parametrize("tool", sorted(LIVE_ALL_PRESETS))
def test_run_stops_when_the_balance_runs_short(tool):
    store, wallet = _Jobs(_job_row(tool=tool)), _Wallet("0.05")
    t = 300
    assert _due(t, tool) > Decimal("0.05")
    r = _meter(store, t, wallet=wallet, candidates=DESIGNS)
    row = store.rows["job-1"]
    assert r.summary == {"debited": 1, "stopped": 1, "cancel_failed": 0, "errors": []}
    assert wallet.balance == 0
    r.modal.cancel.assert_called_once_with("fc-1")
    assert row["status"] == "succeeded"
    assert row["failure_class"] == "succeeded"
    assert row["gpu_seconds_used"] == t
    assert row["result"]["partial"] is True
    assert row["result"]["stop_reason"] == jobs_mod.WALLET_STOP_REASON
    assert [c["name"] for c in row["result"]["candidates"]] == ["d1", "d2"]
    r.settle.assert_called_once()
    assert r.settle.call_args.args[:3] == ("hold-1", t, gpu_class_for_job(tool, None))
    assert not r.settle.call_args.kwargs.get("refund")
    r.settle_hold.assert_not_called()
    r.release.assert_not_called()
    r.email.assert_called_once()


def test_debit_that_exactly_empties_the_wallet_keeps_the_run_going():
    store, wallet = _Jobs(_job_row()), _Wallet(str(_due(60)))
    r = _meter(store, 60, wallet=wallet)
    assert wallet.balance == 0
    assert r.summary["stopped"] == 0
    assert store.rows["job-1"]["status"] == "running"
    assert _meter(store, 120, wallet=wallet).summary["stopped"] == 1


def test_stop_before_any_design_finished_is_billed_as_no_yield():
    store = _Jobs(_job_row())
    r = _meter(store, 60)
    assert store.rows["job-1"]["failure_class"] == "completed_no_yield"
    r.settle.assert_called_once()
    assert not r.settle.call_args.kwargs.get("refund")


def test_reconstruct_error_still_stops_the_run():
    store = _Jobs(_job_row())
    r = _meter(store, 60, reconstruct_exc=RuntimeError("storage"))
    assert r.summary["stopped"] == 1
    assert store.rows["job-1"]["failure_class"] == "completed_no_yield"


@pytest.mark.parametrize("over", [
    {"status": "pending", "started_at": None},
    {"started_at": (NOW - timedelta(hours=1)).isoformat()},
])
def test_run_before_its_first_heartbeat_is_not_metered(over):
    inputs = {"_wallet": _job_row()["inputs"]["_wallet"]}
    store = _Jobs(_job_row(inputs=inputs, **over))
    r = _meter(store, 60, candidates=DESIGNS)
    assert r.summary == {"debited": 0, "stopped": 0, "cancel_failed": 0, "errors": []}
    assert r.wallet.calls == []
    assert store.rows["job-1"]["status"] == over.get("status", "running")
    r.modal.cancel.assert_not_called()


def _heartbeat(store, at):
    from flask import Flask

    from webhooks import modal as modal_webhook

    app = Flask(__name__)
    modal_webhook.register_modal_webhooks(app)

    def progress(**kw):
        store.rows[kw["job_id"]]["inputs"]["_progress"] = {"stage": kw["stage"]}

    with patch.object(jobs_mod, "get_service_client", store.client), \
         patch.object(jobs_mod, "_now_iso", return_value=at.isoformat()), \
         patch.object(modal_webhook, "_append_heartbeat_state", side_effect=progress), \
         patch.object(modal_webhook, "_run_mid_run_monitor"):
        resp = app.test_client().post(
            "/webhooks/heartbeat", json={"job_id": "job-1", "stage": "folding"},
        )
    assert resp.status_code == 200


@pytest.mark.parametrize("page_open", [False, True])
def test_debits_start_at_the_first_heartbeat_whether_or_not_the_page_is_open(page_open):
    inputs = {"_wallet": _job_row()["inputs"]["_wallet"]}
    store = _Jobs(_job_row(status="pending", started_at=None, inputs=inputs,
                           created_at=(NOW - timedelta(seconds=600)).isoformat()))
    if page_open:
        with patch.object(jobs_mod, "get_service_client", store.client), \
             patch.object(jobs_mod, "_now_iso",
                          return_value=(NOW - timedelta(seconds=590)).isoformat()):
            assert jobs_mod.mark_running("job-1")
    wallet = _Wallet("50")
    _meter(store, -300, wallet=wallet)
    assert wallet.calls == []
    _heartbeat(store, NOW)
    _heartbeat(store, NOW + timedelta(seconds=30))
    _meter(store, 60, wallet=wallet)
    assert [(c[2], c[3]) for c in wallet.calls] == [(_due(60), 60)]
    assert store.rows["job-1"]["status"] == "running"


def _raise(_fc):
    raise RuntimeError("modal down")


@pytest.mark.parametrize("cancel", [lambda _fc: {"ok": False, "error": "x"}, _raise])
def test_failed_modal_cancel_leaves_the_run_going(cancel):
    store = _Jobs(_job_row())
    r = _meter(store, 60, cancel=cancel, candidates=DESIGNS)
    assert r.summary == {"debited": 0, "stopped": 0, "cancel_failed": 1, "errors": []}
    assert store.rows["job-1"]["status"] == "running"
    r.settle.assert_not_called()


def test_stop_rebuilds_from_the_row_as_it_is_after_the_cancel():
    store = _Jobs(_job_row())
    late = {"name": "d3", "pdb_key": "designs/d3.pdb"}

    def cancel(_fc):
        row = store.rows["job-1"]
        row["inputs"] = {**row["inputs"], "_partial_candidates": [late]}
        return {"ok": True, "error": None}

    r = _meter(store, 60, cancel=cancel, candidates=DESIGNS)
    assert r.rec.call_args.args[0].inputs["_partial_candidates"] == [late]


def test_run_with_no_modal_call_stops_without_a_cancel():
    store = _Jobs(_job_row(modal_function_call_id=None))
    r = _meter(store, 60, candidates=DESIGNS)
    assert r.summary["stopped"] == 1
    r.modal.cancel.assert_not_called()


def test_meter_pays_the_oldest_run_first():
    newer = _job_row("job-new", created_at="2026-10-02T00:00:00+00:00",
                     modal_function_call_id="fc-new",
                     wallet={"hold_tx_id": "hold-new", "live": True})
    older = _job_row("job-old", created_at="2026-10-01T00:00:00+00:00",
                     modal_function_call_id="fc-old",
                     wallet={"hold_tx_id": "hold-old", "live": True})
    store, wallet = _Jobs(newer, older), _Wallet(str(_due(60)))
    r = _meter(store, 60, wallet=wallet, candidates=DESIGNS)
    assert [c[0] for c in wallet.calls] == ["hold-old", "hold-new"]
    assert store.rows["job-old"]["status"] == "running"
    assert store.rows["job-new"]["status"] == "succeeded"
    r.modal.cancel.assert_called_once_with("fc-new")


@pytest.mark.parametrize("debit,errors", [
    ({"settled": True, "debited": Decimal("0"), "taken": Decimal("0.30"),
      "short": Decimal("1"), "balance_after": Decimal("0")}, []),
    (None, ["job-1:debit failed"]),
])
def test_settled_or_failed_debit_leaves_the_run_alone(debit, errors):
    store = _Jobs(_job_row())
    r = _meter(store, 60, debit=MagicMock(return_value=debit), candidates=DESIGNS)
    assert r.summary == {"debited": 0, "stopped": 0, "cancel_failed": 0, "errors": errors}
    assert store.rows["job-1"]["status"] == "running"
    r.modal.cancel.assert_not_called()


@pytest.mark.parametrize("over", [
    {"wallet": {"hold_tx_id": "hold-1", "live": "true"}},
    {"wallet": {"hold_tx_id": "hold-1", "live": False}},
    {"wallet": {"hold_tx_id": "hold-1", "estimate_usd": "2.00"}},
    {"wallet": {"live": True}},
    {"status": "pending", "started_at": None, "modal_function_call_id": None},
])
def test_rows_the_meter_never_touches(over):
    store = _Jobs(_job_row(**over))
    status = store.rows["job-1"]["status"]
    r = _meter(store, 10 * 86400, candidates=DESIGNS)
    assert r.summary == {"debited": 0, "stopped": 0, "cancel_failed": 0, "errors": []}
    assert r.wallet.calls == []
    assert store.rows["job-1"]["status"] == status
    r.modal.cancel.assert_not_called()


def _child_row(**over):
    return _job_row(tool="proteina", preset="protein_binder", campaign_id="camp-1",
                    **over)


def test_campaign_child_is_metered_once_per_tick_and_settled_once():
    store, wallet = _Jobs(_child_row()), _Wallet("50")
    _meter(store, 60, wallet=wallet)
    _meter(store, 120, wallet=wallet)
    assert wallet.taken["hold-1"] == _due(120, "proteina")
    assert [c[2] for c in wallet.calls] == [_due(60, "proteina"), _due(120, "proteina")]

    from shared.jobs import ToolJob, _settle_wallet_hold_for_completed_job

    store.rows["job-1"].update(status="succeeded", failure_class="succeeded",
                               gpu_seconds_used=180)
    with patch("shared.wallet.settle_live_run") as settle,          patch("shared.wallet.settle_hold") as settle_hold,          patch("shared.wallet.release_hold") as release:
        _settle_wallet_hold_for_completed_job(ToolJob.from_row(store.rows["job-1"]))
    settle.assert_called_once()
    assert settle.call_args.args[0] == "hold-1"
    settle_hold.assert_not_called()
    release.assert_not_called()


def test_campaign_child_stops_at_zero_and_drives_its_campaign():
    store, wallet = _Jobs(_child_row()), _Wallet("0.05")
    with patch.object(jobs_mod, "_drive_campaign_after_terminal") as drive:
        r = _meter(store, 300, wallet=wallet, candidates=DESIGNS)
    row = store.rows["job-1"]
    assert r.summary["stopped"] == 1
    assert wallet.balance == 0
    assert row["result"]["stop_reason"] == jobs_mod.WALLET_STOP_REASON
    assert [c["name"] for c in row["result"]["candidates"]] == ["d1", "d2"]
    r.settle.assert_called_once()
    r.settle_hold.assert_not_called()
    drive.assert_called_once()
    assert drive.call_args.args[0].campaign_id == "camp-1"


def test_campaign_cancel_mid_chunk_bills_the_metered_seconds_and_keeps_designs():
    store = _Jobs(_child_row(gpu_seconds_used=240))
    modal = MagicMock()
    modal.cancel.return_value = {"ok": True, "error": None}
    with patch.object(jobs_mod, "get_service_client", store.client),          patch.object(jobs_mod, "_drive_campaign_after_terminal"),          patch("shared.job_recovery.reconstruct", return_value=list(DESIGNS)),          patch("shared.wallet.settle_live_run") as settle,          patch("shared.wallet.settle_hold") as settle_hold,          patch("shared.wallet.release_hold") as release:
        job, err = jobs_mod.cancel_job("job-1", user_id="u-1", modal_client=modal,
                                       leave_running_if_cancel_fails=False,
                                       now=NOW + timedelta(seconds=240))
    assert err is None
    row = store.rows["job-1"]
    assert row["status"] == "cancelled"
    settle.assert_called_once()
    assert settle.call_args.args[:3] == ("hold-1", 240, gpu_class_for_job("proteina", None))
    assert not settle.call_args.kwargs.get("refund")
    settle_hold.assert_not_called()
    release.assert_not_called()
    assert [c["name"] for c in row["result"]["candidates"]] == ["d1", "d2"]


def _cancel(store, seconds):
    modal = MagicMock()
    modal.cancel.return_value = {"ok": True, "error": None}
    with patch.object(jobs_mod, "get_service_client", store.client),          patch("shared.job_recovery.reconstruct", return_value=[]),          patch("shared.wallet.settle_live_run") as settle:
        _job, err = jobs_mod.cancel_job("job-1", user_id="u-1", modal_client=modal,
                                        now=NOW + timedelta(seconds=seconds))
    assert err is None
    return SimpleNamespace(settle=settle, row=store.rows["job-1"])


def test_iggm_cancel_between_heartbeats_bills_up_to_the_cancel():
    # iggm F1: the last keepalive wrote 60 s; the cancel lands at 125 s, before
    # the next one. The bill is 125 s, not the stale 60 s.
    r = _cancel(_Jobs(_job_row(tool="iggm", gpu_seconds_used=60)), 125)
    assert r.row["gpu_seconds_used"] == 125
    assert r.settle.call_args.args[:2] == ("hold-1", 125)


def test_cancel_before_the_first_heartbeat_stays_free():
    row = _job_row(tool="iggm")
    del row["inputs"]["_progress"]
    r = _cancel(_Jobs(row), 125)
    assert r.row["gpu_seconds_used"] is None
    assert r.settle.call_args.kwargs.get("refund") is True


def test_cancel_after_the_start_beat_bills_from_it():
    # The container's start beat is the job's first beat: it stamps started_at,
    # so a cancel 125 s later bills 125 s though no work beat has arrived.
    inputs = {"_wallet": _job_row()["inputs"]["_wallet"]}
    store = _Jobs(_job_row(tool="iggm", status="pending", started_at=None, inputs=inputs))
    _heartbeat(store, NOW)
    r = _cancel(store, 125)
    assert r.row["gpu_seconds_used"] == 125
    assert r.settle.call_args.args[:2] == ("hold-1", 125)
    assert not r.settle.call_args.kwargs.get("refund")


# The modal_app.py of every live tool whose container is in this repo.
START_BEAT_APPS = sorted(t.replace("-", "_") for t in (LIVE | LIVE_ALL_PRESETS) - OUT_OF_REPO)


def _start_beat_source(tool):
    tree = ast.parse((ROOT / "tools" / tool / "modal_app.py").read_text(encoding="utf-8"))
    return tree, next(n for n in tree.body
                      if isinstance(n, ast.FunctionDef) and n.name == "_start_beat")


@pytest.mark.parametrize("tool", START_BEAT_APPS)
def test_gpu_function_sends_the_start_beat_before_its_work(tool):
    tree, _ = _start_beat_source(tool)
    callers = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
               and any(isinstance(c, ast.Call) and getattr(c.func, "id", "") == "_merged_environment"
                       for c in ast.walk(f)) and f.name != "_start_beat"]
    assert callers
    for fn in callers:
        stmts = [ast.unparse(s) for s in fn.body]
        at = stmts.index("env = _merged_environment(payload)")
        assert stmts[at + 1] == "_start_beat(env)", (tool, fn.name)


@pytest.mark.parametrize("tool", START_BEAT_APPS)
def test_start_beat_is_the_same_in_every_app(tool):
    assert ast.dump(_start_beat_source(tool)[1]) == ast.dump(_start_beat_source("af2")[1])


@pytest.mark.parametrize("env,body", [
    ({"WEBHOOK_URL": "https://hub/webhooks/modal", "JOB_ID": "j1"},
     {"job_id": "j1", "stage": "starting"}),
    ({"WEBHOOK_URL": "https://hub/webhooks/modal", "JOB_ID": "j1",
      "SEED_NAME": "seed3", "JOB_TOKEN": "tok"},
     {"job_id": "j1", "stage": "starting", "seed": "seed3", "job_token": "tok"}),
])
def test_start_beat_posts_to_the_heartbeat_route(env, body):
    ns = {"json": json}
    exec(compile(ast.Module([_start_beat_source("af2")[1]], []), "modal_app", "exec"), ns)
    with patch("urllib.request.urlopen") as urlopen:
        ns["_start_beat"](env)
    req = urlopen.call_args.args[0]
    assert req.full_url == "https://hub/webhooks/heartbeat"
    assert json.loads(req.data) == body


def test_start_beat_survives_a_failed_post():
    ns = {"json": json}
    exec(compile(ast.Module([_start_beat_source("af2")[1]], []), "modal_app", "exec"), ns)
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        ns["_start_beat"]({"WEBHOOK_URL": "https://hub/x", "JOB_ID": "j1"})
    ns["_start_beat"]({"WEBHOOK_URL": "not a url", "JOB_ID": "j1"})


def test_webhook_that_lands_during_the_cancel_wins():
    store = _Jobs(_job_row())

    def webhook_first(_fc):
        store.rows["job-1"].update(status="succeeded", result={"candidates": DESIGNS})
        return {"ok": True, "error": None}

    r = _meter(store, 60, cancel=webhook_first, candidates=DESIGNS[:1])
    assert r.summary["stopped"] == 0
    assert "stop_reason" not in store.rows["job-1"]["result"]
    r.settle.assert_not_called()


# ---------------------------------------------------------------------------
# A2: a failed user cancel leaves the job running
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cancel", [lambda _fc: {"ok": False, "error": "x"}, _raise])
def test_failed_user_cancel_leaves_the_job_running(cancel):
    store = _Jobs(_job_row())
    modal = MagicMock()
    modal.cancel.side_effect = cancel
    with patch.object(jobs_mod, "get_service_client", store.client), \
         patch("shared.wallet.settle_live_run") as settle:
        job, err = jobs_mod.cancel_job("job-1", user_id="u-1", modal_client=modal)
    assert (job, err) == (None, "modal_cancel_failed")
    assert store.rows["job-1"]["status"] == "running"
    settle.assert_not_called()


@pytest.mark.parametrize("cancel", [lambda _fc: {"ok": False, "error": "x"}, _raise])
def test_campaign_child_is_cancelled_locally_when_modal_cancel_fails(cancel):
    store = _Jobs(_job_row())
    modal = MagicMock()
    modal.cancel.side_effect = cancel
    with patch.object(jobs_mod, "get_service_client", store.client), \
         patch.object(jobs_mod, "_settle_wallet_hold_for_completed_job"):
        job, err = jobs_mod.cancel_job("job-1", user_id="u-1", modal_client=modal,
                                       leave_running_if_cancel_fails=False)
    assert err is None
    assert store.rows["job-1"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# A finished live run settles through settle_live_run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure_class,seconds,refund", [
    ("succeeded", 120, False),
    ("completed_no_yield", 120, False),
    ("user_cancelled", 120, False),
    ("user_cancelled", 0, True),
    ("infra_crash", 120, True),
    ("no_progress_timeout", 120, True),
])
def test_live_run_settles_through_settle_live_run(failure_class, seconds, refund):
    from shared.jobs import ToolJob, _settle_wallet_hold_for_completed_job

    status = {"succeeded": "succeeded", "completed_no_yield": "succeeded",
              "user_cancelled": "cancelled"}.get(failure_class, "failed")
    job = ToolJob.from_row(_job_row(status=status, failure_class=failure_class,
                                    gpu_seconds_used=seconds))
    with patch("shared.wallet.settle_live_run") as settle, \
         patch("shared.wallet.settle_hold") as settle_hold, \
         patch("shared.wallet.release_hold") as release:
        _settle_wallet_hold_for_completed_job(job)
    settle.assert_called_once()
    assert settle.call_args.args[:3] == ("hold-1", seconds, GPU)
    assert bool(settle.call_args.kwargs.get("refund")) is refund
    settle_hold.assert_not_called()
    release.assert_not_called()


def test_held_run_still_settles_through_settle_hold():
    from shared.jobs import ToolJob, _settle_wallet_hold_for_completed_job

    job = ToolJob.from_row(_job_row(
        status="succeeded", failure_class="succeeded", gpu_seconds_used=120,
        wallet={"hold_tx_id": "hold-1", "estimate_usd": "2.00", "tool_slug": "boltz2"},
    ))
    with patch("shared.wallet.settle_live_run") as settle, \
         patch("shared.wallet.settle_hold") as settle_hold:
        _settle_wallet_hold_for_completed_job(job)
    settle.assert_not_called()
    settle_hold.assert_called_once()


# ---------------------------------------------------------------------------
# shared.wallet's live calls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("data,expected", [
    ("a-1", "a-1"), (["a-1"], "a-1"), ([], None), (None, None),
])
def test_open_live_run_returns_the_anchor_id(data, expected):
    from shared import wallet as wallet_mod

    with patch.object(wallet_mod, "_rpc_data", return_value=data) as rpc:
        assert wallet_mod.open_live_run("u-1", "boltz2") == expected
    rpc.assert_called_once_with("open_live_run", {"p_user_id": "u-1", "p_tool_slug": "boltz2"})


@pytest.mark.parametrize("debited,hooked", [("0.25", True), ("0", False)])
def test_debit_runs_the_settle_hooks_only_when_it_took_money(debited, hooked):
    from shared import wallet as wallet_mod

    data = {"settled": False, "debited": debited, "taken": "0.25", "short": "0",
            "balance_after": "4.75"}
    with patch.object(wallet_mod, "_rpc_data", return_value=data) as rpc, \
         patch.object(wallet_mod, "_post_settle_hooks") as hooks:
        out = wallet_mod.debit_live_run("hold-1", "u-1", Decimal("0.25"), 60, GPU)
    assert rpc.call_args.args[1] == {"p_hold_tx_id": "hold-1", "p_due_usd": "0.25",
                                     "p_gpu_seconds": 60.0, "p_gpu_class": GPU}
    assert out == {"settled": False, "debited": Decimal(debited), "taken": Decimal("0.25"),
                   "short": Decimal("0"), "balance_after": Decimal("4.75")}
    if hooked:
        hooks.assert_called_once_with("u-1", {"balance_usd": Decimal("4.75")}, Decimal("0.25"))
    else:
        hooks.assert_not_called()


def test_debit_that_failed_returns_none():
    from shared import wallet as wallet_mod

    with patch.object(wallet_mod, "_rpc_data", return_value=None):
        assert wallet_mod.debit_live_run("hold-1", "u-1", Decimal("1"), 60, GPU) is None


@pytest.mark.parametrize("refund", [False, True])
def test_settle_live_run_closes_at_the_metered_cost_or_zero(refund):
    from shared import wallet as wallet_mod

    client = MagicMock()
    (client.table.return_value.select.return_value.eq.return_value
     .maybe_single.return_value.execute.return_value) = SimpleNamespace(
        data={"user_id": "u-1", "tool_slug": "boltz2"})
    data = {"settled_before": False, "final": "0", "taken": "0.40", "charged": "0.10",
            "released": "0", "absorbed": "0", "balance_after": "3"}
    with patch.object(wallet_mod, "get_service_client", return_value=client), \
         patch.object(wallet_mod, "_rpc_data", return_value=data) as rpc, \
         patch.object(wallet_mod, "_post_settle_hooks") as hooks:
        wallet_mod.settle_live_run("hold-1", 120, GPU, {}, "failed", refund=refund)
    args = rpc.call_args.args[1]
    assert args["p_final_due_usd"] == ("0" if refund else str(_due(120)))
    assert args["p_failure_reason"] == "failed"
    hooks.assert_called_once_with("u-1", {"balance_usd": Decimal("3")}, Decimal("0.10"))


@pytest.mark.parametrize("tool", sorted(LIVE_ALL_PRESETS))
def test_live_due_is_clamped_at_the_tool_cap(tool):
    cap = compute_hard_cap(tool, {})
    assert _due(60, tool) < cap
    assert _due(10 * 86400, tool) == cap


# ---------------------------------------------------------------------------
# campaigns:tick runs the meter
# ---------------------------------------------------------------------------


def _tick(meter):
    from cron.tick_campaigns import tick_campaigns

    client = MagicMock()
    (
        client.table.return_value.select.return_value.in_.return_value
        .order.return_value.range.return_value.execute.return_value.data
    ) = []
    with patch("shared.credits.get_service_client", return_value=client), \
         patch("shared.jobs.meter_live_runs", meter), \
         patch("shared.compute_campaigns.sweep_paused_campaigns", return_value={}):
        return tick_campaigns()


def test_tick_runs_the_meter():
    out = {"debited": 2, "stopped": 1, "cancel_failed": 0, "errors": []}
    meter = MagicMock(return_value=out)
    summary = _tick(meter)
    meter.assert_called_once_with()
    assert summary["live_meter"] == out


def test_tick_counts_the_meter_errors():
    meter = MagicMock(return_value={"debited": 0, "stopped": 0, "cancel_failed": 0,
                                    "errors": ["job-1:boom"]})
    assert "live meter: job-1:boom" in _tick(meter)["errors"]


def test_tick_carries_on_when_the_meter_raises():
    summary = _tick(MagicMock(side_effect=RuntimeError("boom")))
    assert "live meter failed" in summary["errors"]
    assert "reconciled" in summary


# ---------------------------------------------------------------------------
# Wallet history: one line per run, its debits folded under it
# ---------------------------------------------------------------------------


def _tx(tx_id, kind, amount, *, parent=None, at="2026-10-05T12:00:00+00:00"):
    return {"id": tx_id, "user_id": "u-1", "kind": kind, "amount_usd": Decimal(amount),
            "balance_after_usd": Decimal("1"), "created_at": at, "tool_slug": "boltz2",
            "job_id": None, "parent_tx_id": parent, "notes": None, "stripe_event_id": None}


def _run_rows(*closing):
    return [
        _tx("h-1", "hold", "0"),
        _tx("d-2", "run_debit", "-0.10", parent="h-1", at="2026-10-05T12:10:00+00:00"),
        _tx("d-1", "run_debit", "-0.10", parent="h-1", at="2026-10-05T12:05:00+00:00"),
        *closing,
    ]


def _annotate(rows):
    from blueprints.wallet import _build_tx_lineage_annotations
    from tests.test_wallet_templates import _FakeLedgerClient

    return _build_tx_lineage_annotations(_FakeLedgerClient(rows), "u-1", rows)


def test_running_run_is_one_line_with_its_debits_oldest_first():
    ann = _annotate(_run_rows())
    run = ann["h-1"]
    assert (run["role"], run["settled"], run["taken"], run["net"]) == (
        "run", False, Decimal("0.20"), Decimal("-0.20"))
    assert [d["id"] for d in run["debits"]] == ["d-1", "d-2"]
    assert ann["d-1"] == ann["d-2"] == {"role": "debit"}


@pytest.mark.parametrize("closing,net", [
    (_tx("r-1", "hold_release", "0.05", parent="h-1"), Decimal("-0.15")),
    (_tx("c-1", "charge", "-0.03", parent="h-1"), Decimal("-0.23")),
    (_tx("c-1", "charge", "0", parent="h-1"), Decimal("-0.20")),
])
def test_closed_run_nets_its_debits_and_closing_row(closing, net):
    run = _annotate(_run_rows(closing))["h-1"]
    assert (run["role"], run["settled"], run["net"]) == ("run", True, net)


def test_unused_anchor_reads_as_a_run():
    ann = _annotate([_tx("h-1", "hold", "0"), _tx("r-1", "hold_release", "0", parent="h-1")])
    assert ann["h-1"]["role"] == "run"
    assert ann["h-1"]["debits"] == []


def _history(rows, annotations):
    from flask import render_template

    from app import create_app

    app = create_app()
    with app.test_request_context("/account/wallet/transactions"):
        return render_template("wallet/transactions.html", wallet={"balance_usd": 0},
                               transactions=rows, filter_kind=None, page=1,
                               page_size=50, has_next=False, has_prev=False,
                               total_count=len(rows), tx_annotations=annotations)


@pytest.mark.parametrize("closing,hint", [
    ((), "charged as it runs; $0.20 so far"),
    ((_tx("r-1", "hold_release", "0.05", parent="h-1"),), "charged as it ran; it closed at $0.15"),
    ((_tx("r-1", "hold_release", "0.20", parent="h-1"),),
     "charged as it ran; all of it was returned when it closed"),
])
def test_history_says_what_a_run_cost(monkeypatch, closing, hint):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    rows = _run_rows(*closing)
    page = [r for r in rows if r["kind"] != "run_debit"]
    html = _history(page, _annotate(rows))
    assert hint in html
    assert "2 charges while it ran" in html
    assert html.index("12:05") < html.index("12:10")


def test_history_explains_a_debit_row_when_charges_are_filtered(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    rows = _run_rows()
    assert "taken from your balance while the run went" in _history(rows[1:], _annotate(rows))


class _Recorder:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args))
            if name == "execute":
                return SimpleNamespace(data=[], count=0)
            return self
        return call


@pytest.mark.parametrize("kind,expected", [
    (None, ("neq", ("kind", "run_debit"))),
    ("charge", ("in_", ("kind", ["charge", "run_debit"]))),
    ("topup", ("eq", ("kind", "topup"))),
])
def test_history_filter_hides_debits_unless_charges_are_asked_for(monkeypatch, kind, expected):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    client, rec = app.test_client(), _Recorder()
    with client.session_transaction() as sess:
        sess["user_email"] = "u@example.com"
    with patch("blueprints.wallet.load_user_context",
               return_value=SimpleNamespace(user_id="u-1")), \
         patch("blueprints.wallet.get_or_create_wallet", return_value={"balance_usd": 0}), \
         patch("shared.credits.get_service_client", return_value=rec):
        resp = client.get("/account/wallet/transactions",
                          query_string={"kind": kind} if kind else {})
    assert resp.status_code == 200
    kind_calls = [c for c in rec.calls if c[0] in ("eq", "neq", "in_") and c[1][0] == "kind"]
    assert kind_calls == [expected]


# ---------------------------------------------------------------------------
# Jobs table and failed-run page: a live run's money reads as taken so far
# ---------------------------------------------------------------------------


def _spend(usd, settled, *, held="0", taken="0"):
    return {"hold-1": {"usd": Decimal(usd), "settled": settled,
                       "held": Decimal(held), "taken": Decimal(taken)}}


def _job(live, status="running", **over):
    wallet = {"hold_tx_id": "hold-1", **({"live": True} if live else {})}
    return SimpleNamespace(id="job-1", status=status, started_at=None, completed_at=None,
                           failure_class=None, inputs={"_wallet": wallet}, **over)


@pytest.mark.parametrize("live,text,note", [(True, "$0.20", "so far"), (False, "$0.21", "reserved")])
def test_jobs_table_names_a_live_run_s_spend_so_far(live, text, note):
    from blueprints.jobs import _jobs_table_cells

    with patch("shared.wallet.job_spend_by_hold", return_value=_spend("0.203", False)):
        cell = _jobs_table_cells([_job(live)], "u-1", NOW)["job-1"]
    assert (cell["spend"], cell["spend_note"]) == (text, note)


@pytest.mark.parametrize("live,spend,line", [
    (True, _spend("0.20", False, taken="0.20"),
     "$0.20 has been taken for this run so far; it has not been settled yet."),
    (True, _spend("0", True, taken="0.20"),
     "The $0.20 taken while this run went was returned to your wallet in full. "
     "You were not charged for this run."),
    (True, _spend("0.15", True, taken="0.20"),
     "You were charged $0.15 for the GPU time this run used. "
     "The rest of the $0.20 taken while this run went was returned to your wallet."),
    (False, _spend("0", True, held="2.00"),
     "The $2.00 hold was returned to your wallet in full. You were not charged for this run."),
])
def test_failed_live_run_says_what_was_taken(live, spend, line):
    from blueprints.jobs import _failure_money

    with patch("shared.wallet.job_spend_by_hold", return_value=spend):
        assert _failure_money("u-1", _job(live, status="failed")) == line


# ---------------------------------------------------------------------------
# What a stopped run tells the user
# ---------------------------------------------------------------------------

STOP_HEAD = "This run stopped when your wallet balance reached $0"


def _finished(n, *, stop_reason=jobs_mod.WALLET_STOP_REASON, status="succeeded"):
    from tests.test_run_notices import _job

    result = {
        "candidates": [{"rank": i + 1, "sequence": "ACDE", "scores": {}} for i in range(n)],
        "candidate_count": n,
        "partial": True,
    }
    if stop_reason:
        result["stop_reason"] = stop_reason
    return _job(result=result, status=status, tool="boltz2")


def test_stop_line_counts_the_finished_designs():
    from shared.run_notices import run_notices

    assert run_notices(_finished(2)) == [
        f"{STOP_HEAD}, after 2 designs. The finished designs are in your "
        "results and downloads. Add funds to run again."
    ]


def test_stop_line_with_no_design_says_none_finished():
    from shared.run_notices import partial_line

    assert partial_line(_finished(0)) == (
        f"{STOP_HEAD}, before any design finished. Add funds to run again."
    )


def test_other_partial_runs_keep_their_line():
    from shared.run_notices import partial_line, stopped_for_balance

    job = _finished(2, stop_reason=None)
    assert not stopped_for_balance(job)
    assert partial_line(job) == "This run stopped early after 2 designs."


def test_unfinished_run_with_a_stop_reason_gets_no_stop_copy():
    from shared.run_notices import partial_line, stopped_for_balance

    job = _finished(2, status="running")
    assert not stopped_for_balance(job)
    assert partial_line(job) == ""


@pytest.fixture
def job_client(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


def _page_text(client, job):
    from tests.test_failed_run_refund_copy import _page

    with patch("shared.jobs.resolve_user_email_and_meta",
               return_value=("u@example.com", {})):
        return _page(client, job)


def test_job_page_says_a_stopped_run_stopped(job_client):
    text = _page_text(job_client, _finished(2))
    assert "Stopped: your wallet balance reached $0. Add funds" in text
    assert "Completed in" not in text
    assert f"{STOP_HEAD}, after 2 designs." in text


def test_job_page_keeps_the_completed_line_for_other_runs(job_client):
    text = _page_text(job_client, _finished(2, stop_reason=None))
    assert "Completed in 600 GPU-seconds." in text
    assert "wallet balance reached $0" not in text


def _mail(monkeypatch, job):
    from tests.test_job_complete_email_headline import _bodies, _sent

    monkeypatch.setattr("shared.wallet.job_spend_by_hold", lambda user_id, holds: {})
    payload = _sent(job)
    return payload, _bodies(payload)


def test_email_for_a_stopped_run_says_so_and_links_to_top_up(monkeypatch):
    payload, bodies = _mail(monkeypatch, _finished(2))
    assert payload["subject"].endswith("run stopped: your wallet balance reached $0")
    assert "run stopped: your wallet balance reached $0" in bodies["html"]
    assert f"{STOP_HEAD}, after 2 designs." in bodies["text"]
    assert "Add funds: " in bodies["text"]
    assert "/account/wallet/topup" in payload["text"]
    assert '/account/wallet/topup"' in payload["html"]
    assert "Add funds" in bodies["html"]


def test_email_for_a_stopped_run_with_no_design(monkeypatch):
    _payload, bodies = _mail(monkeypatch, _finished(0))
    assert "The run stopped before any design finished." in bodies["text"]
    assert "The run stopped before any design finished." in bodies["html"]


def test_email_for_other_runs_has_no_stop_copy(monkeypatch):
    payload, bodies = _mail(monkeypatch, _finished(2, stop_reason=None))
    assert payload["subject"].endswith("run is done")
    assert "wallet balance reached $0" not in bodies["text"] + bodies["html"]
    assert "/account/wallet/topup" not in payload["text"] + payload["html"]


def test_wallet_history_explains_an_absorbed_row(monkeypatch):
    from flask import render_template

    monkeypatch.setenv("SESSION_SECRET_KEY", "test-secret")
    from app import create_app

    app = create_app()
    hint = "Ranomics covered the rest, and you were not charged for it."
    rows = [{"id": f"tx-{kind}", "kind": kind, "amount_usd": Decimal(amount),
             "balance_after_usd": Decimal("0"), "created_at": "2026-10-05T12:00:00Z",
             "tool_slug": "boltz2", "job_id": "job-1", "notes": None,
             "stripe_event_id": None}
            for kind, amount in (("absorbed_variance", "0"), ("charge", "-0.30"))]
    with app.test_request_context("/account/wallet/transactions"):
        both = render_template("wallet/transactions.html", wallet={"balance_usd": 0},
                               transactions=rows, filter_kind=None, page=1,
                               page_size=50, has_next=False, has_prev=False,
                               total_count=2, tx_annotations={})
        charge_only = render_template("wallet/transactions.html", wallet={"balance_usd": 0},
                                      transactions=rows[1:], filter_kind=None, page=1,
                                      page_size=50, has_next=False, has_prev=False,
                                      total_count=1, tx_annotations={})
    assert both.count(hint) == 1
    assert hint not in charge_only


def test_a_frozen_wallet_cannot_start_a_refold_chain(monkeypatch):
    """The refold gate refuses a frozen wallet before any fold spawns.

    A balance comparison alone would let a frozen wallet (chargeback dispute)
    through this gate. shared/wallet.py::wallet_preflight refuses frozen
    before it looks at the balance; this gate matches that order.
    """
    import shared.wallet_guard as wg

    seen = {}
    monkeypatch.setattr(
        wg, "render_template", lambda *a, **kw: seen.update(kw) or "PAGE"
    )

    def wallet(balance, frozen):
        monkeypatch.setattr(
            wg, "get_or_create_wallet",
            lambda _uid: {"balance_usd": balance, "wallet_frozen": frozen},
        )

    # Funded and not frozen: the chain may start.
    wallet("5.00", False)
    assert wg.refold_gate("u", "boltz2", 8, "/back") is None

    # Funded but frozen: refused, and the page says why -- the arm
    # templates/wallet/topup.html already has.
    wallet("5.00", True)
    page, status = wg.refold_gate("u", "boltz2", 8, "/back")
    assert (page, status) == ("PAGE", 402)
    assert seen["gate_reason"] == "wallet_frozen"

    # Not frozen, short of the $0.88 the eight folds need.
    wallet("0.50", False)
    assert wg.refold_gate("u", "boltz2", 8, "/back")[1] == 402
    assert seen["gate_reason"] == "insufficient_balance"

    # colabfold asks for its per-fold hold, so an empty wallet is refused...
    wallet("0.00", False)
    assert wg.refold_gate("u", "colabfold", 8, "/back")[1] == 402
    # ...and a frozen wallet is refused there whatever the balance.
    wallet("5.00", True)
    assert wg.refold_gate("u", "colabfold", 8, "/back")[1] == 402
    assert seen["gate_reason"] == "wallet_frozen"
    # A wallet that cannot be read is refused too, on every destination: a
    # transient DB error must not be the way a frozen account starts GPU work.
    monkeypatch.setattr(wg, "get_or_create_wallet", lambda _uid: None)
    for dest in ("boltz2", "colabfold"):
        assert wg.refold_gate("u", dest, 8, "/back")[1] == 402
        assert seen["gate_reason"] == "wallet_frozen"
