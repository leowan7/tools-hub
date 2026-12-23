"""Modal client — submit + poll external Modal app GPU pipeline functions.

The contract is the interface every tool package depends on. Wave-0 was
a stub; this is the real implementation for Wave-2 launch (Stream C).

Contract (frozen; bump CONTRACT_VERSION for breaking changes and log it
in ORCH-LOG.md):

    ModalClient.submit(tool, preset, inputs, *, job_id, job_token, webhook_url)
        -> dict:
            function_call_id : str    Modal FunctionCall id
            gpu_seconds_cap  : int    upper bound on billable GPU seconds

    ModalClient.poll(function_call_id) -> dict:
        status           : Literal["pending", "running", "succeeded",
                                   "failed", "timeout", "error"]
        result           : dict | None    inline GPU pipeline smoke_result payload
        gpu_seconds_used : int | None
        error            : str | None

Behaviour
---------
Submit calls ``modal.Function.from_name("ranomics-<tool>-prod",
"run_tool").spawn(payload)`` with the GPU pipeline webhook-roundtrip payload
shape. Atomic tools return results inline via a ``smoke_result`` key, so
tools-hub can poll the FunctionCall rather than wait for the webhook.
For pilot and full tiers the Modal
function POSTs to ``webhook_url`` — poll() still reports "running" but
the webhook handler updates tool_jobs independently.

Poll uses a non-blocking ``FunctionCall.get(timeout=0)``. The builtin
``TimeoutError`` means "still running"; ``modal.exception.FunctionTimeoutError``
(the container hitting its own timeout) maps to status "timeout"; anything
else propagates as an error dict.

Every Modal gRPC round trip runs inside ``_bounded_modal_call``, because the
SDK applies no deadline of its own and these are called from request handlers.
Each of submit / poll / cancel makes exactly ONE bounded call covering both of
its hops, so a method's worst case is one budget rather than two. See
``_MODAL_CALL_TIMEOUT_SEC`` for the number and for why stacking is not safe.

Offline degradation
-------------------
When the ``modal`` package is not importable (local dev without the
external Modal environment), submit returns a stub FunctionCall id and poll
returns a deterministic "running" forever. This matches the Wave-0
behaviour so unit tests and contributors without Modal access still
work.

Environment
-----------
    GPU_ENVIRONMENT (optional) — Modal environment name. Defaults to
        "main" in production. Set to "staging" for a staging pool.
"""

from __future__ import annotations

import logging
import math
import os
import secrets
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, TypeVar

from contracts.rpc import ToolPayload

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Wall-clock ceiling on any single Modal gRPC round trip made from a request
# handler.
#
# Modal's client sets NO deadline of its own. ``Retry()`` defaults both
# ``attempt_timeout`` and ``total_timeout`` to None (modal 1.4.2,
# ``_utils/grpc_utils.py``), ``_grpc_client.py`` applies that as the default
# retry policy, and the timeout the RPC finally receives is therefore
# ``None``. grpclib's keepalive is off by default and the channel options set
# only HTTP/2 window sizes, so a half-open connection is never detected
# either. Only the initial handshake is bounded. A stale channel means the
# handshake succeeds, the request is written, and the response never arrives:
# the call blocks forever.
#
# This repo has already had that outage — see the note in
# ``shared/supabase_client.py`` for 2026-06-10, same cause (Railway egress,
# idle HTTP/2 goes stale). What saved it was gunicorn's sync worker being
# killed at ``timeout``, which is a process-level backstop, not a fix: it
# takes out every other in-flight request on that worker too. Bound the call
# instead, so the failure costs one request rather than one worker.
#
# Why 90 s, and not the "generous" 30 s this started at.
#
# 30 s was set from how long a healthy control-plane call takes (well under a
# second) rather than from how long the SDK is entitled to take, and it lands
# BELOW Modal's own retry budget. In modal 1.4.2,
# ``_utils/grpc_utils.py:231``:
#
#     @retry(n_attempts=18, base_delay=0.1, attempt_timeout=10.0,
#            max_delay=5.0, total_timeout=63.0)
#     async def connect_channel(channel): ...
#
# Establishing the channel is allowed **63 s** across 18 attempts, by design,
# for exactly the transient blips this deadline exists to survive. Any of
# these calls can be the one that triggers a connect. Capping below 63 s turns
# a blip the SDK would have ridden out into a hard failure — on ``submit``
# that means a released wallet hold and an error the user did not need to see.
#
# So the cap is bracketed on both sides:
#
#     63 s  <  _MODAL_CALL_TIMEOUT_SEC  <  gunicorn `timeout` (120 s default)
#
# Above 63 s so we never preempt the SDK's own retry; below the worker
# watchdog so a wedged channel costs one request rather than the worker and
# every other request on it. 90 s sits in the middle with 30 s of headroom
# under the watchdog for the rest of the request.
#
# That bracket is why each public method makes exactly ONE bounded call.
# ``submit`` used to bound ``from_name`` and ``spawn`` separately, which at
# 90 s each would be a 180 s worst case — straight through the watchdog — and
# which also opened a real orphan window: ``from_name`` inside its budget,
# ``spawn`` cut at its own, and a ``spawn`` that lands a second after we gave
# up is a **billed GPU job with no job row tracking it**. One call, one
# budget, per method.
#
# Coupling to record: ``gunicorn.conf.py::timeout`` floors the watchdog at 60 s
# (`max(60, GUNICORN_TIMEOUT)`). Setting GUNICORN_TIMEOUT below 90 puts the
# watchdog back underneath this cap and restores the old take-out-the-worker
# behaviour. Do not lower it without lowering this too.
_MODAL_CALL_TIMEOUT_SEC = 90.0


class ModalCallTimeout(TimeoutError):
    """A Modal gRPC call exceeded ``_MODAL_CALL_TIMEOUT_SEC``."""


def _bounded_modal_call(what: str, fn: Callable[[], _T]) -> _T:
    """Run ``fn`` with a hard wall-clock cap and surface a timeout as an error.

    The Modal SDK exposes no per-call deadline (see
    ``_MODAL_CALL_TIMEOUT_SEC``), so the cap has to come from outside the
    call. Same shape as ``shared.webhooks._resolve_addrinfo_bounded``, and
    for the same reason: a daemon worker joined for a bounded time, with no
    process-wide state touched.

    ponytail: on timeout the worker thread is orphaned and stays blocked on
    the dead channel for the life of the process — one thread per timed-out
    call, which is the price of Python having no way to interrupt a blocking
    C-level read. That is strictly better than the caller blocking forever,
    and it is bounded by how often Modal can time out. Revisit only if Modal
    ever exposes a real deadline.
    """
    box: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — re-raised on the caller
            box["error"] = exc

    worker = threading.Thread(
        target=_worker, name=f"modal-{what}", daemon=True
    )
    worker.start()
    worker.join(_MODAL_CALL_TIMEOUT_SEC)
    if worker.is_alive():
        raise ModalCallTimeout(
            f"Modal {what} did not return within {_MODAL_CALL_TIMEOUT_SEC:g}s"
        )
    if "error" in box:
        raise box["error"]
    return box["value"]


CONTRACT_VERSION = "2.0.0"


# ---------------------------------------------------------------------------
# Preset registry
# ---------------------------------------------------------------------------
# GPU-seconds caps per (tool, preset). Values are upper bounds used for
# credit pre-authorisation; the actual billed seconds come from Modal and
# drive any prorated refund. Numbers derived from
# docs/VALIDATION-LOG.md real observations + docs/PRODUCT-PLAN.md pricing.

PRESET_CAPS: Dict[tuple[str, str], int] = {
    # Germinal epitope-targeted antibody design: slug "germinal" ->
    # ``ranomics-germinal-prod``. ONE preset, ``vhh``
    # (tools/germinal/__init__.py::validate refuses anything else), so there is no
    # second row to add until scFv lands.
    #
    # 21600 s = 6 h, and it MUST equal _MAX_SESSION_S in
    # tools/germinal/modal_app.py: that is the Modal function timeout, so a cap
    # above it would promise runtime the platform kills first. Derived from the
    # 40-trajectory cap at ~480 s a trajectory, not measured -- no Germinal run
    # has executed on this account as of 2026-12-16.
    ("germinal", "vhh"):           21600,
    # Mosaic differentiable minibinder design: slug "mosaic" ->
    # ``ranomics-mosaic-prod``. Matches _MAX_SESSION_S = 3600 in
    # tools/mosaic/modal_app.py (provisional until Rung 2 to 3 timing).
    ("mosaic", "single_target"):    3600,
    ("mosaic", "contrastive"):      3600,
    # Atomic primitives.
    # D1 MPNN: slug "mpnn" matches the tools-hub adapter; the Modal app
    # is named ``ranomics-mpnn-prod`` per the ``ranomics-<slug>-prod``
    # convention in ``modal_app_name``.
    ("mpnn", "smoke"):             120,
    ("mpnn", "standalone"):        360,
    ("proteinmpnn", "standalone"): 360,  # legacy alias — pre-D1 planning
    # D2 AF2 standalone: slug "af2" → ``ranomics-af2-prod``. Smoke runs
    # the baked BPTI fixture at 1 recycle / no MSA (~1-2 min cold,
    # <30 s warm). Standalone runs user FASTA with MSA + 3 recycles,
    # capped at 1500 AA total on the atomic tier; real runs observed
    # in the 5-10 min window, cap at 20 min to match the Modal
    # timeout.
    ("af2", "smoke"):              180,
    ("af2", "standalone"):         1200,
    ("af2", "standard"):           720,   # legacy alias — pre-D2 planning
    # AF2 batch: sequential per-fold inside one warm A100-80GB container.
    # Cap matches tools/af2/modal_app.py:_MAX_SESSION_S (14400 s = 4 h)
    # which covers a 50-record run at ~5 min/fold warm with cold-start
    # headroom on the first fold.
    ("af2", "batch"):              14400,
    # D3 ColabFold: slug "colabfold" → ``ranomics-colabfold-prod``.
    # Smoke fits in ~120 s post-JIT (first run includes ~3 min JAX
    # compile on a cold container). Standalone budgets 420 s — no-MSA
    # ColabFold on <=600 aa completes in 1-2 min once cached.
    ("colabfold", "smoke"):        120,
    ("colabfold", "standalone"):   420,
    ("colabfold", "fast"):         720,  # legacy alias — pre-D3 planning
    # ColabFold batch: sequential per-fold inside one warm A100-40GB
    # container. Cap matches tools/colabfold/modal_app.py:_MAX_SESSION_S
    # (14400 s = 4 h) — supports up to 200 records at ~1-2 min/fold warm
    # with cold-start headroom on the first fold.
    ("colabfold", "batch"):        14400,
    # D4 ESMFold: slug "esmfold" → ``ranomics-esmfold-prod``. Smoke
    # folds the baked 76 aa ubiquitin fixture on ESMFold-3B in ~30 s
    # once warm (~60-90 s cold including model load). Standalone caps
    # at 360 s for monomers up to 400 aa.
    ("esmfold", "smoke"):          90,
    ("esmfold", "standalone"):     360,
    ("esmfold", "fast"):           360,   # legacy alias — pre-D4 planning
    # ESMFold batch: sequential per-fold inside one warm A100-40GB
    # container. Cap matches tools/esmfold/modal_app.py:_MAX_SESSION_S
    # (3600 s) so a 500-record run that hits the modal session ceiling
    # surfaces a clean timeout instead of silently truncating designs.
    ("esmfold", "batch"):          3600,
    # Boltz-2 cofold. ``standalone`` = single-sequence, MEASURED at ~69 s
    # marginal and 81.9 s for the first design including model load.
    # ``msa_server`` = --use_msa_server, MEASURED at ~214 s/design
    # aggregate over a 3-design run (job gate1-msa_server-1790046491,
    # 2026-09-21) — not the "~3 min/design" this comment used to carry,
    # and not a marginal rate: the MSA fetch and the GPU compute were not
    # timed separately. Provenance and caveats for both tiers in the
    # runtime note in ``tools/boltz2/__init__.py``.
    #
    # Both rows are sized against "a 10-binder run", which is NOT the
    # ceiling the product enforces: ``tools/boltz2/__init__.py::validate``
    # allows ``MAX_BINDERS = 50`` on standalone and
    # ``MAX_BINDERS_BY_PRESET["msa_server"] = 16`` on the slower preset, and
    # ``tools/boltz2/meta.py`` advertises both to users. Extrapolating the
    # measured rates, a 50-binder standalone run is ~3463 s (~2.9x this row,
    # passing 1200 s at 18 binders), so standalone still cannot finish its
    # own maximum inside its row. msa_server now can: its 16 extrapolate to
    # ~3424 s, inside the 3600 s row below — which is the ceiling that cap
    # was sized against, 50 being ~10700 s and crossing 3600 s at the 17th
    # binder.
    #
    # Left at 1200/3600 anyway, because for boltz2 these rows are INERT
    # beyond the ``cap == 0`` guard in ``submit`` below: the cap is not in
    # the ``ToolPayload`` that ``_build_payload`` sends, so it bounds
    # nothing on the GPU side; no non-test caller reads the
    # ``gpu_seconds_cap`` that ``SubmitResult`` returns; and both callers
    # of ``preset_gpu_seconds`` miss this tool — boltz2 is absent from
    # ``shared/compute_campaigns.py::SUPPORTED_TOOLS`` (which gates
    # ``_campaign_container_seconds``) and
    # ``scripts/calibration/poll_results.py`` asks for preset "pilot",
    # which has no boltz2 row. boltz2 is priced from ``TOOL_SPECS`` in
    # ``shared/wallet_estimates.py`` instead, so the file header's
    # "used for credit pre-authorisation" does not describe these two
    # rows. Re-derive that before making the cap load-bearing; sizing it
    # honestly needs a real large-batch measurement, which does not exist.
    # Modal hard timeout is 3600 s.
    ("boltz2", "standalone"):      1200,
    ("boltz2", "msa_server"):      3600,
    # ESMFold2-design: gradient-based inversion of ESMFold2 on H100.
    # These rows carried "~4-6 s/step ... ~10-15 min per gradient run" and
    # "2400 s ... room for batch_size up to 6". The first prod measurements
    # falsify both: 150 steps at batch_size=6 ran 3185 s and 3233 s
    # (~21 s/step; docs/VALIDATION-LOG.md), so 2400 s was 25% UNDER a run it
    # claimed to leave room for. Step time is a function of batch size, not a
    # constant. (The ~3 s/step implied at batch_size=1 is derived from a ~450 s
    # figure carried only in VALIDATION-LOG prose, with no run row behind it --
    # tools/esmfold2_design/modal_app.py labels it as such.)
    #
    # Corrected to 5400 to match tools/esmfold2_design/modal_app.py
    # _MAX_SESSION_S, which is the ceiling that actually bounds these runs.
    #
    # Nothing is repriced by this edit, but NOT for the reason an earlier draft
    # gave. The note at the head of this map says these values ARE used for
    # credit pre-authorisation, and the rfdiffusion block below names two
    # value-carrying readers. Neither can read the rows below, but for two
    # DIFFERENT reasons, and an earlier draft lumped them together:
    # compute_campaigns._campaign_container_seconds is genuinely unreachable
    # (every call site is gated on SUPPORTED_TOOLS, which omits this tool);
    # scripts/calibration/poll_results.py IS reached with this slug, but asks
    # for preset "pilot", which has no row here, so it gets 0 and its
    # slow-success check no-ops. So ``submit``'s non-zero check is the only
    # live reader of these two rows, and they are corrected so the next person
    # sizing this tool does not reason from a falsified number.
    ("esmfold2-design", "minibinder"): 5400,
    ("esmfold2-design", "scfv"):       5400,
    # IgGM antibody/nanobody design (diffusion) on A100-40GB. Canary-measured:
    # ~24 s per diffusion pass + ~35 s model load. Every preset is bounded to
    # MAX_TOTAL_PASSES=100 inference passes (tools.iggm), so the realistic max
    # wall-clock is ~35 + 100*24 ≈ 2435 s + heartbeat/upload overhead ≈ 2600 s.
    # affinity_maturation runs one pass PER masked position PER sample, so its
    # 100-pass ceiling is the num_samples*n_masked product (not raw samples).
    # Uniform 3000 s ceiling covers that with margin, under the 3570 s Modal
    # subprocess timeout. Historical p90 supersedes once >=20 runs land.
    ("iggm", "complex_prediction"):  3000,
    ("iggm", "cdr_design"):          3000,
    ("iggm", "fr_design"):           3000,
    ("iggm", "affinity_maturation"): 3000,
    ("iggm", "inverse_design"):      3000,
    # Composite pipelines. smoke + mini_pilot tiers were removed
    # 2026-05-29; pilot is the only user-facing tier and full is reserved
    # for AI Binder Sprint runs that go through the webhook flow.
    ("bindcraft", "pilot"):         7200,
    ("bindcraft", "full"):          14400,
    # rfantibody: these two rows are hand-written. Nothing in this file
    # derives them, and the measured runs are recorded elsewhere -- the
    # TOOL_SPECS["rfantibody"] comment at shared/wallet_estimates.py:331
    # names 474 s for job e29a462d, ~834 s for 4 designs at ~115 aa, and
    # 2489 s for 4 designs on 1JFF at 412 aa. That last run EXCEEDS the
    # 1800 pilot row, so despite the "upper bounds" wording at the head of
    # this map the pilot row is not one. It is also not what prices an
    # rfantibody run: the hold comes from that ToolSpec (1200 s per
    # 2-design baseline), not from here. And it does not size a campaign
    # chunk: _campaign_container_seconds returns the
    # _RFANTIBODY_CAMPAIGN_CONTAINER_S override (36000, defined at
    # shared/compute_campaigns.py:507 and mapped for rfantibody at :513)
    # and returns it at :563-565, before it would ever read this row.
    ("rfantibody", "pilot"):        1800,
    ("rfantibody", "full"):         3600,
    ("boltzgen", "pilot"):          3600,
    ("boltzgen", "full"):           7200,
    ("pxdesign", "pilot"):          3600,
    # rfdiffusion pilot: an upper bound for the 10-design single-container
    # ceiling at the 277.5 GPU-s/design measured 2026-09-04 (job 25471e07 =
    # 2220 GPU-s for 8 designs), with headroom. The previous 1800 sat BELOW
    # that one observed run, so it was not an upper bound at all.
    #
    # This row does NOT size the hold, despite 1800 * rate * markup having
    # equalled job 25471e07's $2.1849 hold exactly -- that is arithmetic
    # coincidence (1800 == 1200 * HOLD_CUSHION_MULTIPLIER). The hold comes from
    # ``cushioned_hold_usd`` off ``ToolSpec.expected_gpu_seconds``; ``submit``
    # only checks this row is non-zero, and the ``gpu_seconds_cap`` it returns
    # reaches no consumer and is absent from the Modal payload. On the request
    # path the one value-carrying reader is
    # ``compute_campaigns._campaign_container_seconds``, where 3600 makes the
    # chunk DERIVE 10 designs rather than be clamped up to 10 from 5 against a
    # container it would overrun by 54%. Off that path there is one more:
    # scripts/calibration/poll_results.py scores a finished run fast or slow
    # against 0.8 * this value.
    #
    # ("rfdiffusion", "full") is unreachable -- tools/rfdiffusion/__init__.py
    # rejects every preset but "pilot" -- and is left at its planning value.
    ("rfdiffusion", "pilot"):       3600,
    ("rfdiffusion", "full"):        3600,
    # Proteina-Complexa de novo binder search on A100-80GB, run as a
    # fund-and-drain campaign of one-shard-per-container jobs. The preset IS
    # the model variant (not a "pilot"/"full" tier): each design variant is
    # capped at the 7200 s (2 h) container that _MAX_SESSION_S enforces, the
    # physical bound on a single shard's spend (~$12.6 marked-up at A100-80GB).
    # BOOTSTRAP until the P4/P5 canaries measure real per-shard wall-clock;
    # historical p90 supersedes at >=20 runs. `validate` is the free
    # complexa-validate pre-flight gate: no GPU WORK, but the same A100
    # container (modal_app.py declares one @app.function, gpu=_GPU), so its cap
    # is nominal for spend, not zero.
    ("proteina", "protein_binder"): 7200,
    ("proteina", "ligand_binder"):  7200,
    ("proteina", "motif_ame"):      7200,
    ("proteina", "validate"):        900,
    # OpenDDE all-atom co-folding on H100. Atomic tool: one container per job,
    # both checkpoints share the same architecture so the cap is size/sampler
    # driven, not preset driven. 3600 s matches tools/opendde/modal_app.py
    # _MAX_SESSION_S — the physical bound on a single job's spend (~$14.79
    # marked-up at H100). BOOTSTRAP until the O-1/O-2 canaries measure real
    # per-prediction wall-clock; historical p90 supersedes at >=20 runs.
    ("opendde", "general"):         3600,
    ("opendde", "abag"):            3600,
    # RFD4-Proteina binder design on A100-80GB. 2700 s matches
    # tools/rfd4/modal_app.py:72 (_MAX_SESSION_S), the house convention for
    # this dict: the physical bound on one job's spend. The container dies
    # 30 s earlier than this (modal_app.py:229 kills the subprocess at
    # _MAX_SESSION_S - 30), which is the number the preflight runtime ceiling
    # carries; the pre-authorisation cap stays on the outer bound.
    # BOOTSTRAP: TWO runs have completed, both on the same 115 aa target at
    # 8 designs -- 159.2 s on the eager ``quickstart`` configuration (scope
    # section 5.7) and 217.4 s on the production one release 1 runs (section
    # 5.8). Against the slower, production figure this cap is 12x. Historical
    # p90 supersedes it at >=20 runs, as for every other tool here.
    ("rfd4", "binder_design"):      2700,
}


def preset_gpu_seconds(tool: str, preset: str) -> int:
    """Return the GPU-seconds cap for a (tool, preset) pair, or 0 if unknown."""
    return PRESET_CAPS.get((tool, preset), 0)


# ---------------------------------------------------------------------------
# Modal app names
# ---------------------------------------------------------------------------
# All Modal apps follow the ``ranomics-<tool>-prod`` naming convention,
# including both composite pipelines (BindCraft, BoltzGen, RFantibody,
# PXDesign, RFdiffusion) and atomic primitives (D1..D9 per ATOMIC-TOOLS.md).


def modal_app_name(tool: str) -> str:
    """Return the Modal app name to resolve for a given tool slug."""
    return f"ranomics-{tool}-prod"


@dataclass(frozen=True)
class SubmitResult:
    """Return shape of ``ModalClient.submit``."""

    function_call_id: str
    gpu_seconds_cap: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "function_call_id": self.function_call_id,
            "gpu_seconds_cap": self.gpu_seconds_cap,
        }


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class ModalClient:
    """Thin abstraction over Modal ``Function.spawn`` + ``FunctionCall.get``.

    Degrades to a deterministic stub when the ``modal`` package is not
    importable, so local contributors and unit tests run offline.
    """

    def __init__(self, environment: Optional[str] = None) -> None:
        self.environment = environment or os.environ.get(
            "GPU_ENVIRONMENT", "main"
        )

    # -- submit -----------------------------------------------------------

    def submit(
        self,
        tool: str,
        preset: str,
        inputs: Dict[str, Any],
        *,
        job_id: str,
        job_token: str,
        webhook_url: str = "",
    ) -> Dict[str, Any]:
        """Submit a GPU job to the external Modal app for ``tool``.

        ``inputs`` is the tool-specific payload (e.g. target_chain,
        parameters) that maps onto the GPU pipeline ``job_spec`` shape. The
        caller is responsible for pre-uploading any large input files
        (PDB, FASTA, etc.) and passing a reachable URL — this client
        does not stage file uploads.

        Raises:
            ValueError: unknown (tool, preset) pair.
            RuntimeError: Modal call failed at submit time.
        """
        cap = preset_gpu_seconds(tool, preset)
        if cap == 0:
            raise ValueError(
                f"Unknown (tool, preset)=({tool!r}, {preset!r}). Add an "
                "entry to PRESET_CAPS before submitting."
            )

        payload = self._build_payload(
            tool=tool,
            preset=preset,
            inputs=inputs,
            job_id=job_id,
            job_token=job_token,
            webhook_url=webhook_url,
        )

        modal = _import_modal()
        if modal is None:
            # Offline stub — predictable FunctionCall id so poll() behaves.
            fake_id = f"fc-stub-{tool}-{preset}-{secrets.token_hex(6)}"
            logger.info(
                "ModalClient.submit offline stub: tool=%s preset=%s id=%s",
                tool,
                preset,
                fake_id,
            )
            return SubmitResult(
                function_call_id=fake_id, gpu_seconds_cap=cap
            ).to_dict()

        def _lookup_and_spawn() -> Any:
            # ONE bounded call, not two. Two budgets would stack past the
            # gunicorn watchdog, and a `spawn` cut on its own deadline can
            # still land — a billed GPU job with no job row. See
            # ``_MODAL_CALL_TIMEOUT_SEC``.
            fn = modal.Function.from_name(
                modal_app_name(tool),
                "run_tool",
                environment_name=self.environment,
            )
            return fn.spawn(payload)

        try:
            function_call = _bounded_modal_call("submit", _lookup_and_spawn)
            fc_id = getattr(function_call, "object_id", None) or str(function_call)
        except Exception as exc:  # pragma: no cover — exercised live only
            logger.exception("Modal submit failed for tool=%s", tool)
            raise RuntimeError(f"Modal submit failed: {exc}") from exc

        logger.info(
            "ModalClient.submit: tool=%s preset=%s env=%s fc_id=%s",
            tool,
            preset,
            self.environment,
            fc_id,
        )
        return SubmitResult(
            function_call_id=fc_id, gpu_seconds_cap=cap
        ).to_dict()

    # -- poll -------------------------------------------------------------

    def poll(self, function_call_id: str) -> Dict[str, Any]:
        """Poll a FunctionCall non-blockingly.

        Returns:
            dict with ``status`` in
            ``{"running","succeeded","failed","timeout","error"}``, plus
            ``result`` (the inline GPU pipeline return dict when succeeded)
            and ``error`` (string on timeout/error).
        """
        if function_call_id.startswith("fc-stub-"):
            # Offline stub path — never advances.
            return {
                "status": "running",
                "result": None,
                "gpu_seconds_used": None,
                "error": None,
            }

        modal = _import_modal()
        if modal is None:
            return {
                "status": "error",
                "result": None,
                "gpu_seconds_used": None,
                "error": "modal package not available",
            }

        def _fetch() -> Any:
            # Non-blocking poll. timeout=0 raises TimeoutError when the
            # function has not yet returned. One bounded call covers both
            # hops — see ``_MODAL_CALL_TIMEOUT_SEC``.
            fc = modal.FunctionCall.from_id(function_call_id)
            return fc.get(timeout=0)

        # Resolved off the module object rather than imported at the top:
        # ``modal`` is optional here (see ``_import_modal``) and tests stub it.
        # ``except ()`` never matches, so a stub or a modal without the class
        # keeps the previous behaviour instead of raising AttributeError out of
        # the handler and 500-ing the status route.
        _fn_timeout = getattr(
            getattr(modal, "exception", None), "FunctionTimeoutError", None
        )
        function_timeout_errors = (
            (_fn_timeout,) if isinstance(_fn_timeout, type) else ()
        )

        try:
            try:
                raw_result = _bounded_modal_call("poll", _fetch)
            except ModalCallTimeout:
                # Our own wall-clock cap on a wedged channel, NOT Modal's
                # "not finished yet" signal. Both leave the job row alone and
                # both are retried by the next poll, but only one of them is
                # visible in the logs — so do not let it fall into the
                # `except TimeoutError` below and be reported as healthy.
                raise
            except function_timeout_errors as exc:
                # The CONTAINER hit its own timeout: Modal recorded
                # GENERIC_STATUS_TIMEOUT for this call and will never return a
                # result, so this is TERMINAL, not an infra blip to retry.
                # FunctionTimeoutError does NOT subclass builtins.TimeoutError
                # (its base is modal.exception.TimeoutError, a separate
                # hierarchy -- asserted against the installed modal by
                # tests/test_modal_function_timeout.py), so without this clause
                # it missed both TimeoutError arms and fell into ``except
                # Exception`` as status="error" -- which no caller
                # terminalises, leaving the job row non-terminal and its wallet
                # hold unsettled until the stuck-job sweeper.
                logger.warning(
                    "Modal function timeout for fc=%s: %s", function_call_id, exc
                )
                return {
                    "status": "timeout",
                    "result": None,
                    "gpu_seconds_used": None,
                    "error": f"Modal function timeout: {exc}",
                }
            except TimeoutError:
                return {
                    "status": "running",
                    "result": None,
                    "gpu_seconds_used": None,
                    "error": None,
                }
        except Exception as exc:  # pragma: no cover — exercised live only
            logger.warning(
                "Modal poll failed for fc=%s", function_call_id, exc_info=True
            )
            return {
                "status": "error",
                "result": None,
                "gpu_seconds_used": None,
                "error": str(exc),
            }

        # GPU pipeline apps return a dict with "smoke_result" (inline payload on
        # smoke/mini_pilot tiers) + "exit_code" + "provider_job_id".
        try:
            return _interpret_pipeline_return(raw_result)
        except Exception as exc:  # pragma: no cover — defensive guard
            logger.warning(
                "Modal return interpretation failed for fc=%s",
                function_call_id, exc_info=True,
            )
            return {
                "status": "error",
                "result": None,
                "gpu_seconds_used": None,
                "error": f"malformed Modal return: {exc}",
            }

    # -- cancel -----------------------------------------------------------

    def cancel(self, function_call_id: str) -> Dict[str, Any]:
        """Best-effort cancel of a running FunctionCall.

        Returns a dict with ``ok`` (bool) and ``error`` (str | None).
        Offline stubs and missing-modal environments return ``ok=True``
        so tests and local dev do not block the tools-hub cancel flow;
        the authoritative state lives in the tool_jobs row regardless.
        """
        if function_call_id.startswith("fc-stub-"):
            return {"ok": True, "error": None}

        modal = _import_modal()
        if modal is None:
            return {"ok": True, "error": "modal package not available"}

        def _lookup_and_cancel() -> None:
            # One bounded call — see ``_MODAL_CALL_TIMEOUT_SEC``.
            modal.FunctionCall.from_id(function_call_id).cancel()

        try:
            _bounded_modal_call("cancel", _lookup_and_cancel)
        except Exception as exc:  # pragma: no cover — exercised live only
            logger.warning(
                "Modal cancel failed for fc=%s", function_call_id, exc_info=True
            )
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "error": None}

    # -- internals --------------------------------------------------------

    def _build_payload(
        self,
        *,
        tool: str,
        preset: str,
        inputs: Dict[str, Any],
        job_id: str,
        job_token: str,
        webhook_url: str,
    ) -> Dict[str, Any]:
        """Assemble the dict passed to ``run_tool.spawn``.

        Mirrors the webhook-roundtrip shape the GPU pipeline's run_pipeline.py
        expects. Keys not used by a given tier are simply ignored on the
        GPU pipeline side, so one shape fits all presets.

        The dict is constructed via ``ToolPayload`` from the shared
        contracts module so both sides validate against the same schema.
        """
        extra_kwargs: Dict[str, Any] = {}
        counter_url = inputs.get("_counter_target_presigned_url", "")
        if counter_url:
            extra_kwargs["counter_target_presigned_url"] = counter_url
        payload = ToolPayload(
            job_id=job_id,
            job_token=job_token,
            job_tier=preset,
            tier=preset,
            job_spec=inputs,
            webhook_url=webhook_url,
            input_presigned_url=inputs.get("_input_presigned_url", ""),
            input_pdb_url=inputs.get("_input_pdb_url", ""),
            upload_urls_endpoint=inputs.get("_upload_urls_endpoint", ""),
            total_budget_hours=inputs.get("_total_budget_hours", 4),
            **extra_kwargs,
        )
        return payload.model_dump()


def _import_modal():
    """Import the ``modal`` package lazily; return None if unavailable."""
    try:
        import modal  # noqa: PLC0415
        return modal
    except Exception:
        return None


def _extract_gpu_seconds(*candidates: Any) -> Any:
    """Return the first finite positive numeric runtime, falling back to 0 if present."""
    saw_zero = False
    for val in candidates:
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and math.isfinite(val):
            if val > 0:
                return val
            if val == 0:
                saw_zero = True
    return 0 if saw_zero else None


def _parse_exit_code(raw: Any) -> tuple[int, bool]:
    """Parse ``raw`` into ``(exit_code, valid)`` without raising or coercing bool."""
    if raw is None:
        return 0, True
    if isinstance(raw, bool):
        return 1, False
    if isinstance(raw, int):
        return raw, True
    if isinstance(raw, str):
        try:
            return int(raw.strip()), True
        except ValueError:
            return 1, False
    return 1, False


def _interpret_pipeline_return(raw_result: Any) -> Dict[str, Any]:
    """Translate an external Modal app function return into poll() shape.

    GPU pipeline apps return::
        {
            "exit_code": int,
            "smoke_result": dict | None,
            "provider_job_id": str,
            "webhook_outcome": dict | None,  # {"delivered": bool, "detail": str}
            ...
        }

    Modal calls are synchronous: by the time the FunctionCall returns,
    the entire subprocess (including post_webhook for the webhook tier)
    has finished. So ``smoke_result is None`` here means the pipeline
    took the webhook path AND the webhook was already attempted. If the
    webhook had succeeded the job would already be terminal via the
    ``/webhooks/modal`` handler, not via this poll. So smoke_result
    missing here is treated as a webhook-delivery failure.
    """
    if not isinstance(raw_result, dict):
        return {
            "status": "error",
            "result": None,
            "gpu_seconds_used": None,
            "error": f"unexpected Modal return type: {type(raw_result).__name__}",
        }

    raw_exit_code = raw_result.get("exit_code")
    exit_code, exit_code_valid = _parse_exit_code(raw_exit_code)
    if not exit_code_valid:
        return {
            "status": "error",
            "result": None,
            "gpu_seconds_used": None,
            "error": f"invalid exit_code in Modal return: {raw_exit_code!r}",
        }
    smoke = raw_result.get("smoke_result")
    timed_out_flag = raw_result.get("timed_out") is True

    if isinstance(smoke, dict):
        expected_job_id = str(raw_result.get("provider_job_id") or "").strip()
        smoke_job_id = str(
            smoke.get("provider_job_id") or smoke.get("job_id") or ""
        ).strip()
        if expected_job_id and smoke_job_id and smoke_job_id != expected_job_id:
            if timed_out_flag:
                # Stale smoke_result must not hijack a genuine timeout or poison
                # its runtime/error fields — drop it and fall into timeout handling.
                smoke = None
            else:
                return {
                    "status": "failed",
                    "result": None,
                    "gpu_seconds_used": None,
                    "exit_code": exit_code,
                    "error_bucket": "pipeline",
                    "error": (
                        "stale smoke_result provider_job_id mismatch "
                        f"(expected {expected_job_id}, got {smoke_job_id})"
                    ),
                }

    smoke_err = smoke.get("error") if isinstance(smoke, dict) else None
    smoke_err_bucket = (
        smoke_err.get("bucket") if isinstance(smoke_err, dict) else None
    )
    if timed_out_flag or (
        exit_code == 124 and smoke_err_bucket == "modal_timeout"
    ):
        gpu_s = _extract_gpu_seconds(
            smoke.get("runtime_seconds") if isinstance(smoke, dict) else None,
            smoke.get("gpu_seconds") if isinstance(smoke, dict) else None,
            raw_result.get("runtime_seconds"),
        )
        return {
            "status": "timeout",
            "result": None,
            "gpu_seconds_used": gpu_s,
            "exit_code": exit_code or 124,
            "error_bucket": smoke_err_bucket or "modal_timeout",
            "error": _stringify_error(smoke_err) or "subprocess timed out",
        }

    if isinstance(smoke, dict):
        status_raw = str(smoke.get("status") or "").upper()
        if status_raw == "COMPLETED":
            if exit_code != 0:
                return {
                    "status": "failed",
                    "result": None,
                    "gpu_seconds_used": _extract_gpu_seconds(
                        smoke.get("runtime_seconds"),
                        smoke.get("gpu_seconds"),
                        raw_result.get("runtime_seconds"),
                    ),
                    "exit_code": exit_code,
                    "error_bucket": "pipeline",
                    "error": (
                        "pipeline returned COMPLETED with non-zero "
                        f"exit_code={exit_code}"
                    ),
                }
            # Two shapes land here:
            #   - Composite tools (mini_pilot legacy) nest results under
            #     ``smoke["output"]`` so the webhook path and the inline
            #     path agree on a shared ``payload["output"]`` contract.
            #   - Atomic tools (MPNN / AF2 / ColabFold / ESMFold /
            #     Boltz-2) emit a FLAT ``smoke_results.json`` whose
            #     domain keys (sequences, designs, ...) sit at the top
            #     level next to status / tier / runtime_seconds.
            # Unwrap accordingly so job.result always carries the
            # tool-specific keys without silently dropping any of them.
            raw_output = smoke.get("output")
            if isinstance(raw_output, dict):
                output = dict(raw_output)
                # Composite shape — merge tier + timing from the wrapper
                # so templates that read them off the top level still see
                # them when they live one level up.
                for key in ("tier", "gpu_seconds", "runtime_seconds"):
                    if key in smoke and key not in output:
                        output[key] = smoke[key]
            else:
                # Flat atomic-tool shape — take everything except
                # ``status`` (already used to branch above). Preserves
                # designs / sequences / antigen_length / contacted_residues
                # / ... without per-tool key allowlists.
                output = {k: v for k, v in smoke.items() if k != "status"}
            return {
                "status": "succeeded",
                "result": output,
                "gpu_seconds_used": _extract_gpu_seconds(
                    smoke.get("runtime_seconds"),
                    smoke.get("gpu_seconds"),
                    raw_result.get("runtime_seconds"),
                ),
                "exit_code": exit_code,
                "error": None,
            }
        if status_raw == "FAILED":
            err = smoke.get("error")
            return {
                "status": "failed",
                "result": None,
                "gpu_seconds_used": _extract_gpu_seconds(
                    smoke.get("runtime_seconds"),
                    smoke.get("gpu_seconds"),
                    raw_result.get("runtime_seconds"),
                ),
                "exit_code": exit_code,
                # The bucket travels separately from the flattened string: the
                # poll path (blueprints/jobs.py::job_status) rebuilds an error
                # dict for complete_job, and classify_terminal_state
                # (shared/jobs.py) routes the wallet hold off that bucket.
                "error_bucket": err.get("bucket") if isinstance(err, dict) else None,
                "error": _stringify_error(err),
            }
        # Unknown status string — treat as error so we do not silently
        # succeed on a malformed result.
        return {
            "status": "error",
            "result": smoke,
            "gpu_seconds_used": None,
            "error": f"unexpected smoke_result.status: {status_raw!r}",
        }

    # smoke_result missing: pipeline used the webhook path. Modal is
    # synchronous, so the webhook was already attempted by the time we
    # see this return. If it had succeeded the job would already be
    # terminal — so missing-result here means webhook delivery failed.
    webhook_outcome = raw_result.get("webhook_outcome") or {}
    detail = webhook_outcome.get("detail") or "no webhook_outcome reported by pipeline"
    if exit_code == 0:
        # Pipeline process exited cleanly but tools-hub never confirmed the
        # terminal webhook. The run itself succeeded; the payload was
        # delivered out-of-band. ``exit_code`` lets the stuck-job recovery
        # path distinguish this (recoverable) case from a genuine crash.
        return {
            "status": "failed",
            "result": None,
            "gpu_seconds_used": None,
            "exit_code": 0,
            "error": f"webhook delivery failed (pipeline exited 0): {detail}",
        }
    return {
        "status": "failed",
        "result": None,
        "gpu_seconds_used": None,
        "exit_code": exit_code,
        "error": f"run_pipeline exited {exit_code} with no smoke_result; webhook detail: {detail}",
    }


def _stringify_error(err: Any) -> str:
    """Best-effort flattening of the GPU pipeline error dict into a string."""
    if isinstance(err, dict):
        bucket = err.get("bucket", "unknown")
        check = err.get("check", "")
        detail = err.get("detail", "")
        return f"{bucket}:{check} — {detail}" if check else f"{bucket} — {detail}"
    return str(err) if err else ""
