"""Modal app for ESMFold2-design (``ranomics-esmfold2-design-prod``).

Deploy:
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 \\
        modal deploy tools/esmfold2_design/modal_app.py

Runtime: tools-hub's ``gpu.modal_client.ModalClient.submit`` resolves
this function via ``modal.Function.from_name("ranomics-esmfold2-design-prod",
"run_tool")`` and calls ``.spawn(payload)``. The function body writes the
payload to env vars and runs ``run_pipeline.py`` as a subprocess, which
invokes the gradient-descent loop from the upstream
``binder_design.py`` (vendored into /opt/ by the ``.run_commands()``
layer below -- this app has no Dockerfile, as the PIN block says). The
wrapper reads ``/tmp/smoke_results.json`` and returns it inline via
``smoke_result``.

GPU: H100. Two runs on a warm Volume put the 150-step gradient run at
3185 s and 3233 s at batch_size=6 (docs/VALIDATION-LOG.md, with job ids).
The batch_size=1 figure those are compared against, ~450 s, is asserted in
that file's prose but has NO run row behind it, so "scales roughly linearly
with batch size" is the shape of one measured point against one unsourced
one — enough to retire the old "~10-15 min per design", not enough to
predict a size nobody has run. Weights pull is ~30-40 GB on a cold Volume,
which the repo records at 15-30 min; see _MAX_SESSION_S. VRAM is ~27 GB
AT batch_size=1 because ``run_pipeline.py`` sets upstream's
``REUSE_ESMC = True`` before ``ESMFold2Design.load()``; upstream's own
default of False costs ~51 GB at that same size. (This block used to
claim 27 GB for the False path -- that was the True figure, and the
mismatch is what shipped a batch cap the container could not honour.)

Both figures are upstream's, measured at batch_size=1 on cd45 plus
trastuzumab. "Enables increasing batch size up to 6" is upstream's
assertion, not upstream's measurement -- every upstream entrypoint runs
batch_size=1 -- and BATCH_SIZE_MAX here was lifted from that sentence.
So the 1-6 bound is plausible, not verified: the pre-deploy GPU run
should be scfv at batch_size=6, which is the only size that actually
tests the cap.

The four hero critics load on GPU and are the only critics loaded:
``run_pipeline.py`` calls ``designer.load(False)`` unconditionally. A
``use_scaling_critics`` flag used to make that argument user-settable, adding
a 15-checkpoint ensemble on the HOST (upstream loads scaling critics with
``device="cpu"``, recommending 60 GB host RAM) against the 10 GB ``memory=``
below. Since no scaling row is ever read, that bought six times the documented
host-RAM requirement and no change to any score, so the flag was removed.
Restoring it means raising ``memory=`` first. Note the bare integer form is a
Modal SOFT limit, not a hard cap, so the failure mode there is unproven --
throttling and an OOM kill are both consistent with it, and the path never ran
in prod.

Raw capture: ``run_pipeline.py`` tars its COMPLETE work tree to
``/tmp/raw_archive.tgz`` before the container dies; ``_park_raw_archive``
moves it onto the ``ranomics-esmfold2-design-raw`` Volume under a
deterministic name and reports where it landed via the top-level
``raw_tgz_volume`` / ``raw_tgz_volume_path`` keys.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

import modal

_TOOL = "esmfold2-design"
_RUN_PIPELINE_LOCAL = "tools/esmfold2_design/run_pipeline.py"
_RUN_PIPELINE_REMOTE = "/opt/run_pipeline.py"
_GPU = "H100"

# Pinned upstream commit on Biohub/esm. binder_design.py at this
# SHA is cloned into /opt/ at image build time so run_pipeline.py can do
# ``import binder_design`` directly. Bump the SHA to bump the algorithm.
#
# The repo moved to a different org -- a transfer, not a rename: the two orgs
# have distinct GitHub ids, and a rename keeps the id. The old owner path kept
# building only because git and pip follow the 301 silently, which holds right
# up until someone re-creates that repo under the old owner. The old name is
# barred by tests/test_citations_name_the_right_model.py, so it is not here.
_ESM_GIT_SHA = "f652b471d29da828b31e9b7a9cf7d0a7803240f5"
# 90 min ceiling per H100 worker. The 60 min it replaces claimed to cover "the
# worst-case scfv preset with batch_size=6 plus weight-load tail latency on a
# cold container". scfv / cd45 / trastuzumab_framework_vhvl at batch_size=6,
# n_seeds=1 then ran 3185 s and 3233 s (docs/VALIDATION-LOG.md) — 10-12% under
# that ceiling on a WARM Volume, with steps degrading ~19.5 s -> ~22.9 s inside
# one run. Both runs were warm, so they do not by themselves disprove the
# cold-container half of the old claim; what disproves it is the warm figure
# PLUS this repo's own 15-30 min for the cold weights pull
# (scripts/prewarm_esmfold2_design.py). 3233 + 900 already overruns 3600. A
# worker timeout returns NOTHING after a full hour of H100 — the same
# charged-for-nothing class as the OOM #242 fixed.
#
# 5400 s leaves the measured warm worst case 40% headroom and covers a cold
# pull at the 15 min end. It does NOT comfortably cover the 30 min end
# (3233 + 1800 = 5033 s, ~7% left), and that combination is UNMEASURED: making
# the shared prod Volume ranomics-esmfold2-models cold would degrade live runs.
# Keep the cold path off the user path instead — run
# scripts/prewarm_esmfold2_design.py after anything that resets that Volume.
#
# WHAT THIS COSTS, stated plainly, because the first draft of this comment got
# it wrong by claiming it was free:
#   * The per-seed CHARGE ceiling rises $14.79 -> $15.00. settle clamps at the
#     scaled base_hard_cap_usd ($15/seed, shared/wallet_estimates.py), and a
#     seed only reaches that clamp at ~3650 s — which no measured run has hit
#     (3185, 3233), but which is now reachable where it previously was not.
#   * A run between 3600 s and 5400 s used to hit the worker timeout and be
#     FULLY REFUNDED (no_progress_timeout is in shared/jobs._REFUNDED_FAILURE
#     _CLASSES). It now completes and bills. That is the point of the change —
#     the user gets designs instead of nothing — but it is a charge where
#     there was none.
#   * The 1-seed HOLD rises $14.79 -> $15.00, which was EXACTLY the old
#     shared/wallet.SIGNUP_CREDIT_USD, taking headroom against the free credit
#     to zero. SIGNUP_CREDIT_USD was raised to $20.00 in the same change to
#     restore it. The constant and its sizing rule were removed on
#     2026-10-23, when new accounts stopped receiving a signup credit.
#   * Unbilled H100 on a failed child rises 3600 s -> 5400 s ($8.70 -> $13.05
#     raw), and a full-session seed now recovers cost at an effective 1.15x
#     rather than the intended 1.70x markup. Revenue crosses below raw Modal
#     cost at 6206 s, so 5400 stays the right side of that line.
#
#   * A cancelled job, or one whose orchestrator times out, used to leave its
#     children running: run_tool spawned them and never reaped them, and only
#     the orchestrator's call id is stored, so nothing downstream could either.
#     The children billed on; the job eventually terminalised via cron/sweep
#     _stuck_jobs.py (not via the status poll, which ignores the "error" status
#     that a Modal timeout produces) and landed in a refunded failure class —
#     up to 64 x 5400 s = $835 of raw H100 absorbed for zero revenue, against
#     $557 at 3600 s. run_tool now reaps: see _gather_children /
#     _reap_children and _CHILD_WAIT_BUDGET_S below. What that does NOT cover
#     is the orchestrator container dying without unwinding (preemption, an
#     infra kill) — there is still no persisted handle on any child, so that
#     residual path is bounded only by each child's own _MAX_SESSION_S.
#
# Two values move WITH this one: ToolSpec.worst_case_gpu_seconds (else the
# wallet hold prices a ceiling this container no longer has) and
# _ORCHESTRATOR_TIMEOUT_S below, which derives from it rather than restating
# it. tests/test_worst_case_hold_floor.py pins the first to EQUALITY with the
# timeout= this container is actually handed; the second only as an inequality
# (orchestrator > worker), with nothing asserting the derivation itself.
_MAX_SESSION_S = 5400
# Orchestrator waits for the slowest child; 15 min over the worker timeout
# absorbs spawn overhead + aggregation.
_ORCHESTRATOR_TIMEOUT_S = _MAX_SESSION_S + 15 * 60

# How long ``run_tool`` blocks on its children before it gives up, reaps them
# and aggregates whatever finished. Derived from _ORCHESTRATOR_TIMEOUT_S rather
# than restating it: the margin has to be time this container still HAS.
#
# Why a self-imposed deadline rather than leaning on the Modal timeout: Modal
# enforces ``timeout=`` by killing the task, and FunctionTimeoutError is raised
# on the CLIENT side while reading the result (modal 1.4.2,
# _utils/function_utils.py), never inside the container. So a ``finally`` here
# cannot be relied on to run on the timeout path. Waking up 5 min early makes
# the reap ordinary code, and lets the job return a partial aggregate instead of
# returning nothing, being swept into a refunded failure class, and leaving up
# to N_SEEDS_MAX H100s billing.
#
# A user cancel is the other trigger and needs no deadline: Modal cancels an
# input by delivering SIGUSR1, whose handler raises InputCancellation, which
# subclasses BaseException (modal 1.4.2 exception.py) precisely so user
# ``except Exception`` cannot swallow it. A ``finally`` therefore does run.
# That holds only while the hub cancels with the DEFAULT
# terminate_containers=False (``ModalClient.cancel``, gpu/modal_client.py):
# flipping that to True kills this container outright and takes the reap with
# it. tests/test_esmfold2_orchestrator_reaps_children.py pins both halves.
_REAP_MARGIN_S = 5 * 60
_CHILD_WAIT_BUDGET_S = _ORCHESTRATOR_TIMEOUT_S - _REAP_MARGIN_S
# Passes _reap_children makes over its list. 2, not 1, because a cancel that
# raises is not recorded and the normal-return path has no outer reap to retry
# it; not more, because the retry is unbounded gRPC inside _REAP_MARGIN_S and
# each pass costs at most N_SEEDS_MAX round trips.
_REAP_ATTEMPTS = 2
_PYTHON = "python3"

# Raw run artifacts get their OWN Volume, never the weights Volume: a weights
# cache exists to make cold starts cheap and has no eviction path, so parking
# GB-scale run output in it bloats the very thing it is for and leaves no way to
# reap raw without touching weights.
#
# A Volume rather than an inline return or an upload — all three were checked.
# gpu/modal_client.py rejects a non-dict return outright and pipes dict values
# into the tool_jobs.result JSONB column (inline b64 has already broken that
# write, which is why shared/jobs.py carries the scar tissue for it), and
# Supabase Storage caps objects at 20 MB with no gzip/tar in its MIME allowlist.
# Naming the tar deterministically means nothing new has to travel through the
# DB at all — _interpret_pipeline_return ignores unknown top-level keys, so this
# needs zero client changes.
_RAW_MOUNT = "/raw"
_RAW_VOLUME = f"ranomics-{_TOOL}-raw"
# Fixed path run_pipeline.py tars its work tree to (RAW_ARCHIVE_PATH there).
_RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"


def _build_run_env(payload: dict) -> dict[str, str]:
    """Translate a Modal payload into env vars for ``run_pipeline.py``."""
    env: dict[str, str] = {
        "JOB_PAYLOAD": json.dumps(
            {
                "job_spec": payload.get("job_spec") or {},
                "input_presigned_url": payload.get("input_presigned_url") or "",
                "upload_urls_endpoint": payload.get("upload_urls_endpoint") or "",
                "job_token": payload.get("job_token") or "",
                "tier": payload.get("tier") or "",
            }
        ),
        "WEBHOOK_URL": "" if payload.get("webhook_url") is None else str(payload.get("webhook_url")),
        "JOB_ID": "" if payload.get("job_id") is None else str(payload.get("job_id")),
        "JOB_TOKEN": "" if payload.get("job_token") is None else str(payload.get("job_token")),
        "JOB_TIER": str(payload.get("job_tier") or "minibinder"),
        # "seed3" for run_tool's ``seed3_`` child, "" for a single-seed run.
        "SEED_NAME": str(
            (payload.get("job_spec") or {}).get("pdb_prefix") or ""
        ).removesuffix("_"),
    }
    return env


def _merged_environment(payload: dict) -> dict[str, str]:
    """Merge run-specific env vars into the container's existing env."""
    merged = dict(os.environ)
    merged.update(_build_run_env(payload))
    return merged


def _start_beat(env: dict) -> None:
    """POST a ``starting`` heartbeat to the hub as the GPU function begins.

    The hub stamps ``started_at`` on a job's first heartbeat
    (webhooks/modal.py::_handle_heartbeat), and a cancel bills from
    ``started_at`` once a heartbeat has arrived (shared/jobs.py::cancel_job).
    A failed POST is printed and the run goes on.
    """
    import urllib.parse
    import urllib.request

    url, job_id = env.get("WEBHOOK_URL", ""), env.get("JOB_ID", "")
    if not (url and job_id):
        return
    body = {"job_id": job_id, "stage": "starting"}
    if env.get("SEED_NAME"):
        body.update(seed=env["SEED_NAME"], job_token=env.get("JOB_TOKEN", ""))
    try:
        beat_url = urllib.parse.urlunparse(
            urllib.parse.urlparse(url)._replace(
                path="/webhooks/heartbeat", params="", query="", fragment=""
            )
        )
        req = urllib.request.Request(
            beat_url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as exc:  # noqa: BLE001
        print(f"[start_beat] heartbeat failed: {type(exc).__name__}", flush=True)


def _redact_webhook_url(url: str) -> str:
    import urllib.parse

    raw_url = str(url or "").strip()
    if not raw_url:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw_url)
        segs = [s for s in (parts.path or "").split("/") if s]
        if len(segs) >= 2:
            segs[-1] = "***"
            path = "/" + "/".join(segs)
        else:
            path = parts.path
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    except Exception:  # noqa: BLE001
        return "<redacted>"


def _kill_process_group(proc: subprocess.Popen, sig: int | None) -> None:
    try:
        if hasattr(os, "killpg") and sig is not None:
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _process_group_alive(pgid: int) -> bool:
    if not hasattr(os, "killpg") or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(proc: subprocess.Popen, grace_s: float = 15) -> None:
    _kill_process_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(grace_s))
    try:
        proc.wait(timeout=max(0.05, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        pass
    while _process_group_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is None or _process_group_alive(proc.pid):
        _kill_process_group(proc, getattr(signal, "SIGKILL", None))
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        kill_deadline = time.monotonic() + 5.0
        while _process_group_alive(proc.pid) and time.monotonic() < kill_deadline:
            time.sleep(0.1)


def _wait_with_timeout(
    proc: subprocess.Popen,
    *,
    timeout: float,
    started_at: float | None = None,
    grace_s: float = 15,
) -> tuple[int, bool]:
    remaining = float(timeout)
    if started_at is not None:
        remaining = max(1.0, remaining - max(0.0, time.monotonic() - started_at))
    try:
        return proc.wait(timeout=remaining), False
    except subprocess.TimeoutExpired:
        print(
            f"[_run_one_seed] subprocess timed out after {remaining:.1f}s; terminating pg",
            flush=True,
        )
        _terminate_process_group(proc, grace_s=grace_s)
        return 124, True
    except BaseException:
        _terminate_process_group(proc, grace_s=5)
        raise


def _verify_smoke_result(loaded: Any, expected_job_id: str) -> dict | None:
    if not isinstance(loaded, dict):
        return None
    exp_id = str(expected_job_id or "").strip()
    got_id = str(
        loaded.get("provider_job_id") or loaded.get("job_id") or ""
    ).strip()
    if exp_id and got_id and got_id != exp_id:
        print(
            f"[_run_one_seed] discarding stale smoke_results.json "
            f"(expected job_id={exp_id}, got {got_id})",
            flush=True,
        )
        return {
            "status": "FAILED",
            "provider_job_id": exp_id,
            "error": {
                "bucket": "pipeline",
                "check": "stale_smoke_result",
                "detail": f"stale smoke_results.json from job {got_id}",
            },
        }
    print(
        f"[_run_one_seed] loaded smoke_results.json: "
        f"status={loaded.get('status')} "
        f"completed={loaded.get('designs_completed')}/"
        f"{loaded.get('designs_total')}",
        flush=True,
    )
    return loaded


# ESMFold2 + ESMC weights download is ~30-40 GB on first run. The Volume
# survives deploys so only the very first cold prod call pays the cost.
weights = modal.Volume.from_name(
    "ranomics-esmfold2-models", create_if_missing=True
)

raw_volume = modal.Volume.from_name(_RAW_VOLUME, create_if_missing=True)


def _raw_stem(prefix: Any, job_id: Any) -> str:
    """Deterministic, filesystem-safe archive name for one container's tree.

    ``pdb_prefix`` is the mechanism this tool already uses to stop fan-out
    children colliding in the per-job Storage namespace (``seed{N}_``), so reuse
    it here for exactly the same reason: every child of one job shares a job_id,
    and without the prefix N seeds would race to write the same ``<job_id>.tgz``
    and N-1 trees would be lost silently. Single-seed runs get an empty prefix
    and land at ``<job_id>.tgz``.

    Deterministic on purpose — the caller reconstructs the path from the job id
    and seed, which is what lets the archive be found even when the return dict
    never made it home. No time-based fallback for that reason.
    """
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{prefix or ''}{job_id or ''}").strip("_-")[:96]
    return stem or "unknown"


def _park_raw_archive(payload: Any) -> dict[str, str]:
    """Move run_pipeline.py's raw archive onto the raw Volume. Never raises.

    Returns the keys telling the caller where the tar landed, or ``{}`` if there
    was nothing to park. Capture must never fail the run: a tool that crashed
    before writing output is exactly when the tree matters most, so problems are
    printed, not raised.
    """
    try:
        if not os.path.isfile(_RAW_ARCHIVE_PATH):
            print(
                f"[raw] no archive at {_RAW_ARCHIVE_PATH} — pipeline died before "
                f"its finally ran (hard timeout / OOM kill?)",
                flush=True,
            )
            return {}
        spec = (payload or {}).get("job_spec", {}) or {}
        stem = _raw_stem(spec.get("pdb_prefix", ""), (payload or {}).get("job_id", ""))
        os.makedirs(_RAW_MOUNT, exist_ok=True)
        dest = os.path.join(_RAW_MOUNT, f"{stem}.tgz")
        mount_real = os.path.realpath(_RAW_MOUNT)
        if os.path.commonpath([mount_real, os.path.realpath(dest)]) != mount_real:
            raise ValueError(f"raw archive path escapes {_RAW_MOUNT}: {stem!r}")
        size = os.path.getsize(_RAW_ARCHIVE_PATH)
        shutil.move(_RAW_ARCHIVE_PATH, dest)
        try:
            raw_volume.commit()
        except Exception as exc:  # noqa: BLE001 — a commit race must not lose the run
            print(f"[raw] volume commit failed (non-fatal): {exc}", flush=True)
        print(
            f"[raw] parked {size / 1e6:.1f} MB at {dest} (volume {_RAW_VOLUME})",
            flush=True,
        )
        # Top-level keys are ignored by _interpret_pipeline_return, so this needs
        # zero client changes; they exist so the caller can fetch the tar itself
        # rather than have a human run a `modal volume get` line, which has a
        # demonstrated ~0% follow-through rate.
        return {"raw_tgz_volume": _RAW_VOLUME, "raw_tgz_volume_path": dest}
    except Exception as exc:  # noqa: BLE001 — capture is best-effort by design
        print(
            f"[raw] parking failed (non-fatal): {type(exc).__name__}: {exc}",
            flush=True,
        )
        return {}

# Mirrors the upstream cookbook image build (Biohub/esm
# cookbook/tutorials/binder_design.py, ~line 1150): micromamba base for
# the conda-only deps (anarci + hmmer from bioconda), then pip for esm
# itself. abnumber is the pythonic wrapper around anarci that
# binder_design imports. Switched from a hand-rolled Dockerfile after
# micromamba 2.x changed the shell-init CLI and broke the build.
#
# PIN: every DIRECT spec below is exact — but see the transitive caveat at the
# bottom of this block, which is not closable from here. This app has no
# Dockerfile, so it is invisible to the base-image digest guard that covers the
# other eight — but it sits in the same deploy-modal.yml matrix and rebuilds on
# the same `tools/**` push, so an unconstrained dep here drifts on a merge that
# has nothing to do with this tool. That is the dm-haiku failure verbatim: a dep
# moved under an unpinned build and every proteina design run broke on rebuild.
#
# The versions are the ones MEASURED in the running image on 2026-08-17 (built
# 2026-06-03), not "latest" — this freezes current behaviour rather than adopting
# new. The drift was already live when they were read: PyPI had moved biopython
# to 1.88 and pandas to 3.0.5, so the next rebuild would have taken both.
#
# The conda specs use `==` and carry a BUILD string. A single `=` is a fuzzy
# "startswith" match, so `anarci=2024.05.21` would still float across builds —
# and bioconda demonstrably republishes: anarci 2020.04.23 exists under four
# separate build numbers, hmmer 3.4 under twenty-one. `=` also would not have
# stopped a future 3.4.1 matching `hmmer=3.4`.
#
# CAVEAT — the closure is NOT pinned, only these direct specs. `esm` is frozen by
# SHA, but its own pyproject at that SHA declares
#   transformers @ git+https://github.com/Biohub/transformers.git@main
# — an unpinned BRANCH on a third-party fork, re-resolved on every rebuild. It
# cannot be pinned from this repo (it would need --no-deps or a fork), so it is
# named here rather than left to imply the closure is handled. `torch` is pinned
# below because it is the one transitive whose drift changes NUMERICAL output:
# run_pipeline.py drives a seeded 150-step gradient descent through
# binder_design, so a torch bump moves the trajectory silently instead of
# crashing. numpy/rdkit/biotite are deliberately left to the resolver — numpy is
# effectively constrained by the selected torch wheel, and over-pinning invites a
# resolver conflict on a build no offline test can validate.
#
# To bump: change deliberately and validate on a GPU run; these feed the ESM
# binder-design cookbook path, which no offline test exercises.
image = (
    modal.Image.micromamba(python_version="3.12")
    .apt_install("git", "build-essential", "curl", "wget", "ca-certificates")
    .micromamba_install(
        "anarci==2024.05.21=pyhdfd78af_0",
        "hmmer==3.4=hb6cb901_4",
        channels=["conda-forge", "bioconda"],
    )
    .pip_install(
        "abnumber==0.4.4",
        "biopython==1.87",
        "requests==2.34.2",
        "pandas==3.0.3",
        "py3Dmol==2.5.5",
        "torch==2.12.0",
        f"esm @ git+https://github.com/Biohub/esm.git@{_ESM_GIT_SHA}",
    )
    .run_commands(
        # Fetch the pinned binder_design.py via GitHub's archive endpoint
        # rather than git clone — we only need one file, and shallow git
        # fetch by SHA fails on GitHub (couldn't find remote ref).
        f"curl -fL https://github.com/Biohub/esm/archive/{_ESM_GIT_SHA}.tar.gz "
        f"  -o /tmp/esm.tar.gz "
        f"&& tar -xzf /tmp/esm.tar.gz -C /tmp/ "
        f"&& cp /tmp/esm-{_ESM_GIT_SHA}/cookbook/tutorials/binder_design.py "
        f"     /opt/binder_design.py "
        f"&& test -f /opt/binder_design.py "
        f"&& rm -rf /tmp/esm.tar.gz /tmp/esm-{_ESM_GIT_SHA}",
    )
    # certifi: the requirements.txt floor (#452, eMudhra key compromise). Its
    # own layer, so the micromamba and pip layers above keep their build cache.
    .pip_install("certifi==2026.10.23")
    .env({
        "HF_HOME": "/models",
        "HF_XET_HIGH_PERFORMANCE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        # Both observed OOM messages recommended this verbatim, and at
        # batch_size=2 the run died needing 20-38 MiB with ~1.4 GB sitting
        # reserved-but-unallocated -- i.e. lost to fragmentation, which is
        # exactly what expandable_segments reclaims. Set on the image, not in
        # _build_run_env: it is a container constant, not payload-derived, and
        # _merged_environment seeds itself from os.environ so run_pipeline.py
        # inherits it. Lands on the .env layer, so pip/micromamba stay cached.
        "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
    })
    .workdir("/opt")
    .add_local_file(_RUN_PIPELINE_LOCAL, _RUN_PIPELINE_REMOTE, copy=True)
)

# Orchestrator runs CPU-only (no GPU, no weights mount) — its job is to
# spawn N child workers, wait, and aggregate. debian_slim is enough; the
# orchestrator only needs stdlib + the modal package (preinstalled by the
# Modal runtime).
orchestrator_image = modal.Image.debian_slim(python_version="3.12")

app = modal.App("ranomics-esmfold2-design-prod")


@app.function(
    image=image,
    gpu=_GPU,
    timeout=_MAX_SESSION_S,
    cpu=16,
    memory=10 * 1024,
    volumes={"/models": weights, _RAW_MOUNT: raw_volume},
)
def _run_one_seed(payload: Any) -> dict:
    """Worker — runs one ESMFold2-design gradient pass at one seed.

    Internal entry point used by the ``run_tool`` orchestrator. Body is
    the previous monolithic ``run_tool`` implementation, unchanged: read
    JOB_PAYLOAD env, subprocess into ``run_pipeline.py``, load the resulting
    ``/tmp/smoke_results.json``, commit the weights Volume, return.

    Subprocess stdout/stderr stream live to Modal's function logs so
    failures are visible via ``modal app logs ranomics-esmfold2-design-prod``
    without fetching the FunctionCall return.
    """
    t0 = time.monotonic()
    env = _merged_environment(payload)
    _start_beat(env)
    cmd = [_PYTHON, "-u", _RUN_PIPELINE_REMOTE]
    job_spec = (payload or {}).get("job_spec", {}) or {}

    print(f"[_run_one_seed] spawning: {' '.join(cmd)}", flush=True)
    print(
        f"[_run_one_seed] JOB_ID={env.get('JOB_ID')} TIER={env.get('JOB_TIER')} "
        f"seed={job_spec.get('seed')} pdb_prefix={job_spec.get('pdb_prefix', '')!r} "
        f"WEBHOOK={_redact_webhook_url(env.get('WEBHOOK_URL', ''))}",
        flush=True,
    )

    for _stale in (
        "/tmp/smoke_results.json",
        _RAW_ARCHIVE_PATH,
        "/tmp/webhook_outcome.json",
        "/tmp/preflight_failure.json",
    ):
        try:
            os.remove(_stale)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"[_run_one_seed] could not remove stale {_stale}: {exc}", flush=True)

    rc = 1
    timed_out = False
    raw_keys: dict[str, str] = {}
    job_id = str((payload or {}).get("job_id") or "")
    try:
        popen_kwargs: dict[str, Any] = (
            {"start_new_session": True} if hasattr(os, "setsid") else {}
        )
        proc = subprocess.Popen(
            cmd, env=env, stdout=sys.stdout, stderr=sys.stderr, **popen_kwargs,
        )
        rc, timed_out = _wait_with_timeout(
            proc, timeout=max(60, _MAX_SESSION_S - 120), started_at=t0, grace_s=15,
        )
    finally:
        raw_keys = _park_raw_archive(payload)
        try:
            weights.commit()
        except Exception as exc:
            print(f"[_run_one_seed] weights.commit() raised: {exc}", flush=True)

    elapsed_s = int(time.monotonic() - t0)
    print(f"[_run_one_seed] subprocess exited: {rc} (timed_out={timed_out})", flush=True)

    if timed_out:
        smoke_result: dict | None = {
            "status": "FAILED",
            "runtime_seconds": elapsed_s,
            "provider_job_id": job_id,
            "error": {
                "bucket": "modal_timeout",
                "check": "subprocess_timeout",
                "detail": f"run_pipeline timed out after {max(60, _MAX_SESSION_S - 120)}s",
            },
        }
    else:
        smoke_result = None
        try:
            with open("/tmp/smoke_results.json") as fh:
                smoke_result = _verify_smoke_result(json.load(fh), job_id)
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[_run_one_seed] failed to read smoke_results.json: {exc}", flush=True)

    return {
        "exit_code": rc,
        "timed_out": timed_out,
        "runtime_seconds": elapsed_s,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": job_id,
        "smoke_result": smoke_result,
        **raw_keys,
    }


def _reap_children(
    children: list[tuple[int, Any]], settled: set[int]
) -> None:
    """Cancel every spawned child that has not reached a terminal state.

    Best-effort and per-child: nothing one child raises may leave the rest
    running, including a cancel that lands mid-reap.

    ``settled`` is the set of seeds that need no cancel, and it is MUTATED:
    each successful cancel is recorded, so calling this twice over the same
    list and set cancels each call once. ``run_tool`` relies on that -- it
    shares one set with :func:`_gather_children` so the inner reap and the
    outer guard around it do not both cancel the same handles.

    On the way in, ``settled`` holds only the seeds whose ``.get()`` RETURNED
    -- the one outcome that proves a child is terminal. An exception does not
    prove it, because a failed poll raises too while the child runs on, so
    those seeds stay unsettled and get cancelled. The asymmetry is the point: a
    redundant cancel of an already-terminated call costs one round trip, a
    skipped one costs an H100 session. A cancel that RAISES is not recorded, so
    it is retried: this makes up to _REAP_ATTEMPTS passes over the list,
    stopping as soon as every seed is settled. On the normal-return path there
    is no outer reap to retry it for us, so without that a single flaky gRPC
    cancel would hand that one child its full _MAX_SESSION_S. Everything that
    succeeded on an earlier pass is skipped, so the retry costs nothing when
    nothing failed. Pinned by test_a_flaky_cancel_is_retried_inside_one_reap.

    ``terminate_containers`` is left at its default False. That is the opposite
    of tools/proteina/_hotspot_canary.py's explicit True, and deliberate:
    False cancels the INPUT (SIGUSR1 -> InputCancellation in the worker's main
    thread; ``_wait_with_timeout`` catches ``BaseException`` and tears down the
    entire subprocess process group via ``_terminate_process_group`` before
    re-raising), so ``_run_one_seed``'s ``finally`` still parks the raw archive
    on the way out. True kills the container
    mid-flight and takes that archive with it. What False leaves on the table
    is the now-idle container's scaledown window, not another session.
    Pinned by test_reap_leaves_terminate_containers_at_its_default.
    """
    # ponytail: call.cancel() is left to Modal's own gRPC deadlines rather than
    # wrapped; _REAP_MARGIN_S is this function's only budget. Wrap it in the
    # container-side equivalent of gpu/modal_client.py::_bounded_modal_call
    # if a reap is ever seen to run long.
    # ponytail: the guard is per-iteration, not a signal mask. Every statement
    # that could strand a child is inside the try; what is left interruptible
    # is the loop machinery itself and the handler's own print. Closing that
    # too means masking SIGUSR1 for the duration -- which DROPS the
    # cancellation rather than deferring it, so the orchestrator would never
    # learn it was cancelled. Not worth it for the remaining bytecodes.
    pending: BaseException | None = None
    for _attempt in range(_REAP_ATTEMPTS):
        for seed, call in children:
            fc_id = "?"
            try:
                if seed in settled:
                    continue
                fc_id = getattr(call, "object_id", "?")
                call.cancel()
                settled.add(seed)
                print(f"[run_tool] reaped seed={seed} fc_id={fc_id}", flush=True)
            except BaseException as exc:  # noqa: BLE001 - nothing may stop this
                # The whole body is guarded, not just call.cancel(): a cancel
                # lands on whichever bytecode is executing, the getattr and the
                # print included, and escaping the loop anywhere strands every
                # child after this one. BaseException, not Exception, because
                # InputCancellation is not an Exception (modal 1.4.2
                # exception.py). Ordinary failures stay swallowed -- the reap
                # is best effort and must never be what fails the job. A
                # non-Exception is deferred, not dropped, so the container
                # still sees the cancel.
                print(
                    f"[run_tool] REAP FAILED seed={seed} fc_id={fc_id}: {exc}",
                    flush=True,
                )
                if pending is None and not isinstance(exc, Exception):
                    pending = exc
        if all(seed in settled for seed, _ in children):
            break
    if pending is not None:
        raise pending


def _gather_children(
    children: list[tuple[int, Any]],
    *,
    budget_s: float,
    monotonic: Any = time.monotonic,
    settled: set[int] | None = None,
) -> tuple[list[tuple[int, dict]], list[tuple[int, str]]]:
    """Collect child results under a wall-clock budget, reaping the rest.

    Returns ``(successes, failures)`` in :func:`_aggregate`'s shape.

    The budget is shared across the whole list, not per child: it is spent by
    whichever child finishes last, and the ones after it in iteration order are
    typically already sitting on completed results -- the wait is sequential,
    the runs are not. So an exhausted budget still polls (``timeout=0``) rather
    than skipping, and only a child that really has not returned is failed.

    The reap is in a ``finally`` so it covers the cancel path too, where
    InputCancellation unwinds this frame instead of returning through it.

    Pass ``settled`` to share the "needs no cancel" bookkeeping with a caller
    that reaps around this call as well; :func:`_reap_children` records its own
    cancels in it, so the two reaps never cancel the same handle twice.
    """
    if settled is None:
        settled = set()
    deadline = monotonic() + budget_s
    successes: list[tuple[int, dict]] = []
    failures: list[tuple[int, str]] = []
    try:
        for seed, call in children:
            remaining = max(0.0, deadline - monotonic())
            try:
                r = call.get(timeout=remaining)
            except TimeoutError as exc:
                # The BUILTIN TimeoutError, which is what modal 1.4.2 raises
                # when the call has produced no output yet (_functions.py:327,
                # in a module whose `from .exception import` block does not
                # shadow the builtin). So this branch means "still running" --
                # the child is NOT terminal and must be reaped.
                #
                # Modal's own FunctionTimeoutError, meaning the CHILD hit its
                # own ceiling, is a different type: it derives from
                # modal.exception.Error, not the builtin, so it lands in the
                # ``except Exception`` below. Neither branch settles the seed,
                # so a child Modal already killed picks up one redundant
                # cancel; see that branch for why that is the cheap side.
                failures.append(
                    (
                        seed,
                        f"no result within the orchestrator's "
                        f"{budget_s:.0f}s child budget ({exc})",
                    )
                )
                print(
                    f"[run_tool] child seed={seed} UNFINISHED at deadline",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 - one bad seed is not the job
                # Deliberately NOT settled. This branch catches two things that
                # cannot be told apart by type: the child's own exception, where
                # it really is terminal, and a failure of the POLL, where it is
                # still running -- modal.exception.ConnectionError / ClientClosed,
                # raised once the FunctionGetOutputs retries are exhausted (modal
                # 1.4.2 _utils/grpc_utils.py:76,123,305,307). Both are
                # Error(Exception), and a whitelist of the child's own types is
                # impossible because that is arbitrary user code. Leaving the
                # seed unsettled costs one redundant cancel on an
                # already-terminal call; settling it on a blip costs a whole
                # H100 session.
                failures.append((seed, str(exc)))
                print(f"[run_tool] child seed={seed} FAILED: {exc}", flush=True)
            else:
                settled.add(seed)
                successes.append((seed, r))
                print(f"[run_tool] child seed={seed} completed", flush=True)
    finally:
        _reap_children(children, settled)
    return successes, failures


@app.function(
    image=orchestrator_image,
    cpu=2,
    memory=1024,
    timeout=_ORCHESTRATOR_TIMEOUT_S,
)
def run_tool(payload: Any) -> dict:
    """Orchestrator entrypoint — fans out N parallel seeds, aggregates.

    Reads ``payload["job_spec"]["n_seeds"]`` (default 1). The seed sweep
    runs over ``[seed, seed + n_seeds)``. Each child gets its own
    ``pdb_prefix=seed{N}_`` so PDB filenames don't collide in the per-job
    Storage namespace. Children run in parallel on H100s; the orchestrator
    blocks on each call's ``.get()`` under a shared ``_CHILD_WAIT_BUDGET_S``
    deadline, then merges their ``candidates`` and ``designs`` arrays, globally
    re-ranks by ipTM, and returns one umbrella smoke_result. The shape matches
    what tools-hub's ``_interpret_pipeline_return`` already consumes — fan-out
    is invisible to the hub.

    Every child this function spawns is cancelled on the way out unless it
    reached a terminal state first — on the deadline, on a user cancel, and on
    a cancel that lands while the spawn loop is still running.
    :func:`_gather_children` covers the wait, the ``except BaseException``
    around each spawn loop covers the rest, and
    tests/test_esmfold2_orchestrator_reaps_children.py pins both. It is the
    difference between a refunded job costing Ranomics the elapsed seconds and
    one costing it ``n_seeds`` full H100 sessions.

    For ``n_seeds == 1`` this is a thin pass-through with one child spawn
    (~5s orchestrator overhead vs going direct to ``_run_one_seed``).
    """
    job_spec = (payload or {}).get("job_spec", {}) or {}
    n_seeds = max(1, int(job_spec.get("n_seeds") or 1))
    start_seed = int(job_spec.get("seed") or 0)
    # Stride for the per-child rank_offset below. Each child is handed the
    # FULL batch_size (see the spawn loop), so batch_size ranks per child is
    # exactly enough to keep the streamed ranks disjoint.
    batch_size = max(1, int(job_spec.get("batch_size") or 1))
    job_id = str(payload.get("job_id", "")) if isinstance(payload, dict) else ""

    print(
        f"[run_tool] fanout: n_seeds={n_seeds} start_seed={start_seed} "
        f"job_id={job_id}",
        flush=True,
    )

    if n_seeds == 1:
        cp = copy.deepcopy(payload) if isinstance(payload, dict) else payload
        if isinstance(cp, dict):
            cp.setdefault("job_spec", {})
            cp["job_spec"].setdefault("pdb_prefix", "")
            cp["job_spec"]["n_seeds"] = 1
        # spawn + _gather_children, not ``.remote()``. The two are synchronous
        # equivalents, but ``.remote()`` hands back no FunctionCall -- with no
        # handle there is nothing to cancel, so a cancelled or timed-out
        # single-seed run leaked its H100 exactly the way a fan-out did. The
        # return SHAPE is unchanged: the worker's full dict, passed through,
        # never _aggregate.
        singleton: list[tuple[int, Any]] = []
        single_settled: set[int] = set()
        try:
            call = _run_one_seed.spawn(cp)
            singleton.append((start_seed, call))
            print(
                f"[run_tool] spawned child seed={start_seed} fc_id="
                f"{getattr(call, 'object_id', '?')}",
                flush=True,
            )
            singles, single_failures = _gather_children(
                singleton, budget_s=_CHILD_WAIT_BUDGET_S, settled=single_settled
            )
        except BaseException:
            _reap_children(singleton, single_settled)
            raise
        if singles:
            return singles[0][1]
        # ``.remote()`` propagated the child's exception to the hub; keep doing
        # that rather than returning a dict _interpret_pipeline_return would
        # read as a result.
        raise RuntimeError(f"seed {start_seed}: {single_failures[0][1]}")

    children: list[tuple[int, Any]] = []
    settled: set[int] = set()
    # One guard from the first spawn to the last harvest, with no unguarded
    # statement between them. The spawn loop is n_seeds SEQUENTIAL gRPC round
    # trips -- seconds of wall clock at N_SEEDS_MAX -- and a cancel landing
    # there is the likeliest cancel there is (an accidental submit, retracted
    # immediately). But the gap AFTER it matters just as much: a cancel landing
    # on the log write or on the call into _gather_children arrives with
    # ``children`` fully populated and no reaping frame on the stack yet, so
    # every one of the n_seeds H100s would run to its own _MAX_SESSION_S on a
    # job the hub refunds in full. ``settled`` is shared with _gather_children
    # so its own reap and this one do not both cancel the same call. Pinned by
    # tests/test_esmfold2_orchestrator_reaps_children.py's
    # test_every_spawn_and_harvest_in_run_tool_is_inside_a_reaping_guard.
    try:
        for i in range(n_seeds):
            seed = start_seed + i
            cp = copy.deepcopy(payload) if isinstance(payload, dict) else {}
            cp.setdefault("job_spec", {})
            cp["job_spec"]["seed"] = seed
            cp["job_spec"]["pdb_prefix"] = f"seed{seed}_"
            # pdb_prefix's counterpart for the live page. The children all
            # enumerate their designs from 0 and the live table keys its rows
            # on rank alone, so without this every seed's rank 0 would
            # overwrite one row (run_pipeline.py::_shape_designs' docstring).
            # Streamed ranks only -- _aggregate re-ranks the manifest below.
            cp["job_spec"]["rank_offset"] = i * batch_size
            cp["job_spec"]["n_seeds"] = 1
            call = _run_one_seed.spawn(cp)
            children.append((seed, call))
            print(
                f"[run_tool] spawned child seed={seed} fc_id="
                f"{getattr(call, 'object_id', '?')}",
                flush=True,
            )
        print(
            f"[run_tool] waiting for {len(children)} children to complete "
            f"(budget {_CHILD_WAIT_BUDGET_S}s)",
            flush=True,
        )
        successes, failures = _gather_children(
            children, budget_s=_CHILD_WAIT_BUDGET_S, settled=settled
        )
    except BaseException:
        _reap_children(children, settled)
        raise

    print(
        f"[run_tool] aggregation: {len(successes)} succeeded, "
        f"{len(failures)} failed",
        flush=True,
    )
    return _aggregate(successes, failures, payload)


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(f) or f < 0:
        return 0
    return int(f)


def _is_timeout_failure_note(msg: Any) -> bool:
    low = str(msg or "").lower()
    return (
        "no result within the orchestrator" in low
        or "functiontimeouterror" in low
        or "timed out" in low
        or "timeout" in low
    )


def _aggregate(
    successes: list[tuple[int, dict]],
    failures: list[tuple[int, str]],
    orig_payload: dict,
) -> dict:
    """Merge N child returns into one umbrella ``run_tool`` return dict.

    Concats ``candidates`` and ``designs`` across children, globally
    re-ranks by ipTM, tags each entry with its source seed so the CSV
    exporter and UI can attribute hits. Sums failure counts. If every
    child failed, returns a FAILED umbrella so tools-hub marks the job
    failed and surfaces the first few error strings to the user.

    Also forwards the children's raw-archive pointers. One container per seed
    means one archive per seed, so the umbrella carries the plural
    ``raw_tgz_volume_paths``: collapsing N trees into the scalar
    ``raw_tgz_volume_path`` that the single-seed path returns would silently
    point at one of them and drop the rest.
    """
    tier = ""
    if isinstance(orig_payload, dict):
        tier = str(orig_payload.get("tier") or "")
    umbrella_provider_id = ""
    if isinstance(orig_payload, dict):
        umbrella_provider_id = str(orig_payload.get("job_id") or "")

    good_successes: list[tuple[int, dict]] = []
    returned_failures: list[tuple[int, dict]] = []
    returned_child_errors: list[Any] = []
    returned_failure_notes: list[tuple[int, str]] = []
    failed_raw_paths: list[str] = []
    failed_runtime_s = 0
    failed_wall_s = 0
    all_returned_timed_out = True

    for seed, child_ret in successes:
        is_dict = isinstance(child_ret, dict)
        ret = child_ret if is_dict else {}
        raw_smoke = ret.get("smoke_result")
        has_smoke_dict = isinstance(raw_smoke, dict) and bool(raw_smoke)
        smoke = raw_smoke if has_smoke_dict else {}
        ec_raw = ret.get("exit_code")
        bad_exit = False
        if ec_raw is not None:
            if isinstance(ec_raw, bool):
                bad_exit = True
            else:
                try:
                    bad_exit = int(ec_raw) != 0
                except (TypeError, ValueError):
                    bad_exit = True
        child_timed_out = bool(ret.get("timed_out"))
        child_err = smoke.get("error")
        if not child_timed_out and isinstance(child_err, dict) and child_err.get("bucket") == "modal_timeout":
            child_timed_out = True
        smoke_status = str(smoke.get("status") or "").strip().upper()
        smoke_failed = (not is_dict) or (not has_smoke_dict) or smoke_status not in ("COMPLETED", "OK")
        if bad_exit or child_timed_out or smoke_failed:
            returned_failures.append((seed, ret))
            if not child_timed_out:
                all_returned_timed_out = False
            raw_path = ret.get("raw_tgz_volume_path")
            if raw_path:
                failed_raw_paths.append(str(raw_path))
            else:
                failed_raw_paths.append(
                    f"{_RAW_MOUNT}/{_raw_stem(f'seed{seed}_', umbrella_provider_id)}.tgz"
                )
            rt = _safe_nonneg_int(smoke.get("runtime_seconds")) or _safe_nonneg_int(ret.get("runtime_seconds"))
            failed_runtime_s += rt
            failed_wall_s = max(failed_wall_s, rt)
            if child_err:
                returned_child_errors.append(child_err)
                if isinstance(child_err, dict):
                    note = f"{child_err.get('bucket', '')}:{child_err.get('check', '')} - {child_err.get('detail', '')}".strip(" :-")
                else:
                    note = str(child_err)
            elif child_timed_out:
                note = "timed out"
            elif not is_dict or not has_smoke_dict:
                note = f"missing smoke_result (exit_code={ec_raw})"
            else:
                note = f"exit_code={ec_raw} status={smoke_status or 'missing'}"
            returned_failure_notes.append((seed, note))
        else:
            good_successes.append((seed, ret))

    all_failures = list(failures) + returned_failure_notes

    if not good_successes:
        err = "; ".join(f"seed {s}: {e}" for s, e in all_failures[:5])
        bucketed = [e for e in returned_child_errors if isinstance(e, dict)]
        umbrella_error: Any = (
            bucketed[0]
            if bucketed
            else (
                returned_child_errors[0]
                if returned_child_errors
                else f"All {len(all_failures)} seeds failed. {err}"
            )
        )
        all_failures_timed_out = all(_is_timeout_failure_note(msg) for _, msg in failures)
        all_timed_out = (
            bool(all_failures)
            and all_returned_timed_out
            and all_failures_timed_out
        )
        all_raw_paths = list(failed_raw_paths) + [
            f"{_RAW_MOUNT}/{_raw_stem(f'seed{s}_', umbrella_provider_id)}.tgz"
            for s, _ in failures
        ]
        return {
            "exit_code": 124 if all_timed_out else 1,
            "timed_out": all_timed_out,
            "runtime_seconds": failed_runtime_s,
            "stdout_tail": "",
            "stderr_tail": "",
            "provider_job_id": umbrella_provider_id,
            "smoke_result": {
                "status": "FAILED",
                "tier": tier,
                "error": umbrella_error,
                "designs_total": 0,
                "designs_completed": 0,
                "n_failures": len(all_failures),
                "designs": [],
                "candidates": [],
                "runtime_seconds": failed_runtime_s,
                "wall_clock_seconds": failed_wall_s,
                "n_seeds": len(all_failures),
                "seeds_succeeded": 0,
                "seeds_failed": len(all_failures),
                "failure_notes": [f"seed {s}: {e}" for s, e in all_failures],
                "provider_job_id": umbrella_provider_id,
            },
            "raw_tgz_volume": _RAW_VOLUME,
            "raw_tgz_volume_paths": all_raw_paths,
        }

    template = (good_successes[0][1].get("smoke_result") or {}) if isinstance(
        good_successes[0][1], dict
    ) else {}
    preset = template.get("preset", "")
    target_name = template.get("target_name")
    target_label = template.get("target_label", "")
    binder_name = template.get("binder_name", "")
    binder_label = template.get("binder_label", "")
    is_antibody = bool(template.get("is_antibody", False))

    all_candidates: list[dict] = []
    all_designs: list[dict] = []
    raw_paths: list[str] = list(failed_raw_paths)
    # Each seed runs in its OWN container (see spawn loop in run_tool), so the
    # GPU time the account is billed for is the SUM of the children, not the
    # max. ``runtime_seconds`` feeds ``gpu_seconds_used`` at the billing seam
    # (gpu/modal_client.py), so it MUST be the sum or a multi-seed run is
    # under-charged by up to Nx. ``wall_clock_seconds`` keeps the parallel
    # elapsed time (~max) for honest UI display.
    total_gpu_seconds = failed_runtime_s
    wall_clock_seconds = failed_wall_s
    designs_total = 0
    designs_completed = 0
    inner_failures = 0
    upload_failures = 0

    for seed, child_ret in good_successes:
        smoke = (child_ret or {}).get("smoke_result") or {}
        raw_path = (child_ret or {}).get("raw_tgz_volume_path")
        if raw_path:
            raw_paths.append(str(raw_path))
        for cand in smoke.get("candidates", []) or []:
            tagged = dict(cand)
            tagged["seed"] = seed
            scores = dict(tagged.get("scores") or {})
            scores["seed"] = seed
            tagged["scores"] = scores
            all_candidates.append(tagged)
        for d in smoke.get("designs", []) or []:
            tagged = dict(d)
            tagged["seed"] = seed
            all_designs.append(tagged)
        designs_total += _safe_nonneg_int(smoke.get("designs_total"))
        designs_completed += _safe_nonneg_int(smoke.get("designs_completed"))
        inner_failures += _safe_nonneg_int(smoke.get("n_failures"))
        upload_failures += _safe_nonneg_int(smoke.get("n_upload_failures"))
        child_runtime = (
            _safe_nonneg_int(smoke.get("runtime_seconds"))
            or _safe_nonneg_int((child_ret or {}).get("runtime_seconds"))
        )
        total_gpu_seconds += child_runtime
        wall_clock_seconds = max(wall_clock_seconds, child_runtime)

    # Descending iPTM with UNMEASURED LAST. -1.0 was the sentinel, which is
    # the negation of iPTM 1.0 and therefore sorts a design with no iPTM at
    # all to the TOP, ahead of every measured one -- the opposite of what the
    # comment on run_pipeline's matching sort claims. The table led with the
    # blanks, and so did anything reading candidates[0].
    def _cand_sort_key(c: dict) -> float:
        iptm = (c.get("scores") or {}).get("ipTM")
        return float("inf") if not isinstance(iptm, (int, float)) else -float(iptm)

    def _design_sort_key(d: dict) -> float:
        iptm = d.get("iptm")
        return float("inf") if not isinstance(iptm, (int, float)) else -float(iptm)

    all_candidates.sort(key=_cand_sort_key)
    all_designs.sort(key=_design_sort_key)

    # Best = top iPTM WITHIN the best non-empty filter tier, not top iPTM
    # overall. A design the tool's own filter dropped can lead the table
    # (real job 2b917b54: ipTM 0.9556 at pI 11.95 outscored a strict_pass at
    # 0.9354), and best_sequence reads as the one to order.
    #
    # The results template no longer trusts this value -- it re-derives the
    # pick from the candidates' own measurements, because a stored pick is a
    # frozen verdict and every job that ran before this fix carries a wrong
    # one. That does not make picking correctly here optional: this is the
    # root cause, and the derivation falls back to this field on records
    # whose candidates carry no binder-only ``sequence`` to choose from.
    #
    # all_candidates is iPTM-sorted, so the first member of a tier is its
    # highest-iPTM member. In scFv mode the TIER is decided on the CDR
    # distogram proxy AND iPTM (the proxy leg alone until 2026-09-10) while
    # the RANK stays iPTM alone; that split is deliberate, because iPTM is
    # the calibrated number and the proxy is a gate leg that asks a narrower
    # question -- whether the CDRs are placed confidently, not whether the
    # interface is good. See _classify in run_pipeline.py.
    def _tier_of(c: dict | None) -> str:
        return str(((c or {}).get("scores") or {}).get("filter_status") or "")

    def _binder_only(c: dict | None) -> str | None:
        """The binder half alone, which is what ``best_sequence`` means.

        ``designed_sequence`` is ``target|binder`` concatenated. Returning it
        whole puts the target into the panel the results page offers for a
        synthesis order. (Only that panel: export.fasta reads each
        candidate's own ``sequence``, not this field.) Mirrors
        run_pipeline._extract_binder_sequence -- duplicated, not imported,
        because this function runs on the orchestrator container, which has
        neither run_pipeline.py nor shared/ on its path.
        """
        seq = (c or {}).get("sequence")
        if seq:
            return str(seq)
        concat = str((c or {}).get("designed_sequence") or "")
        if not concat:
            return None
        return concat.split("|", 1)[1] if "|" in concat else concat

    # Only a candidate we can quote a binder for is eligible to BE the best;
    # picking one we then cannot render just empties the panel.
    offerable = [c for c in all_candidates if _binder_only(c)]
    best_pool = (
        [c for c in offerable if _tier_of(c) == "strict_pass"]
        or [c for c in offerable if _tier_of(c) == "borderline"]
        or offerable
    )
    best = best_pool[0] if best_pool else None
    best_seq = _binder_only(best) if best else None

    # Rank only. Each child's name is already ``seed{N}_design_{i}`` (prefix
    # set in run_tool, named in run_pipeline.py::_shape_designs), the stem of
    # its own pdb_key; a position-based name here would point at a different
    # design's file. Pinned by tests/test_esmfold2_design_name_matches_file.py.
    for rank, c in enumerate(all_candidates):
        c["rank"] = rank
    for rank, d in enumerate(all_designs):
        d["rank"] = rank

    n_failures_total = inner_failures + len(all_failures)

    smoke_result = {
        "status": "COMPLETED" if designs_completed > 0 else "FAILED",
        "tier": tier,
        "preset": preset,
        "is_antibody": is_antibody,
        "target_name": target_name,
        "target_label": target_label,
        "binder_name": binder_name,
        "binder_label": binder_label,
        "designs_total": designs_total,
        "designs_completed": designs_completed,
        "n_failures": n_failures_total,
        # Summed over the children, like n_failures, and kept separate from it
        # for the reason run_pipeline.py's summary gives: a design whose PDB
        # upload failed is still a returned design.
        "n_upload_failures": upload_failures,
        "best_sequence": best_seq,
        "designs": all_designs,
        "candidates": all_candidates,
        "runtime_seconds": total_gpu_seconds,
        "wall_clock_seconds": wall_clock_seconds,
        "n_seeds": len(good_successes) + len(all_failures),
        "seeds_succeeded": len(good_successes),
        "seeds_failed": len(all_failures),
        "failure_notes": [f"seed {s}: {e}" for s, e in all_failures],
        "provider_job_id": umbrella_provider_id,
    }
    if designs_completed == 0:
        child_errors = [
            err
            for _seed, child_ret in good_successes
            if (err := ((child_ret or {}).get("smoke_result") or {}).get("error"))
        ] + list(returned_child_errors)
        bucketed = [e for e in child_errors if isinstance(e, dict)]
        smoke_result["error"] = (
            bucketed[0]
            if bucketed
            else (child_errors[0] if child_errors else "All seeds returned zero designs")
        )

    out = {
        "exit_code": 0 if designs_completed > 0 else 1,
        "timed_out": False,
        "runtime_seconds": total_gpu_seconds,
        "stdout_tail": "",
        "stderr_tail": "",
        "provider_job_id": umbrella_provider_id,
        "smoke_result": smoke_result,
    }
    if raw_paths:
        out["raw_tgz_volume"] = _RAW_VOLUME
        out["raw_tgz_volume_paths"] = raw_paths
    return out
