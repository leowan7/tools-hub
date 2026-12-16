"""BindCraft2 on Modal, for INTERNAL use only (``ranomics-bindcraft2-internal``).

Not a customer tool. ``internal/bindcraft2/README.md`` carries the licence
basis; the short form is that BindCraft2's licence exempts "the internal use of
the Software (including execution directed by your own automated or agentic
tooling)" and "the provision of design outputs" from its Hosted Service
Restriction, while treating a self-serve form on tools.ranomics.com as a hosted
service needing a commercial licence we do not have.

**The app name is the enforcement.** ``gpu.modal_client.modal_app_name`` returns
``f"ranomics-{tool}-prod"`` (gpu/modal_client.py:404-406) and
``ModalClient.submit`` resolves exactly that name, with no per-tool branch
(:499-500). This app is ``-internal``, so the hub's dispatcher cannot reach it
even if a ``bindcraft2`` slug were added by accident. No customer surface
mentions this tool either: no adapter, no ``meta.py``, no catalog row, no
wallet spec, no preflight envelope.
``tests/test_internal_bindcraft2_is_internal_only.py`` is what keeps both true
(``docs/`` and ``tests/`` do name it, and are deliberately exempt there —
recording the decision is not shipping the tool).

Deploy (by hand, deliberately — this app is NOT in the deploy matrix in
.github/workflows/deploy-modal.yml, and living outside ``tools/`` keeps it off
that workflow's ``tools/**`` trigger so adding it does not redeploy the ten
production GPU apps)::

    modal deploy internal/bindcraft2/modal_app.py

Run, from the repository root::

    modal run internal/bindcraft2/modal_app.py::seed_weights       # once, ~5.3 GB
    modal run internal/bindcraft2/modal_app.py::check              # GPU smoke
    modal run internal/bindcraft2/modal_app.py::main --settings my.json  # a campaign

Output stays on the ``bindcraft2-runs`` Volume; pull a finished run with
``modal volume get bindcraft2-runs <run_id>``.

UNMEASURED, and every one of these is a first-run question rather than a
setting anyone here has validated: BindCraft2's runtime on an A100-80GB (the
only figure upstream states is a GH200 campaign), how many trajectories an
accepted design costs on a real target, and the actual size of the AlphaFold
download. ``docs/BINDCRAFT2-SCOPE-2026-09-30.md`` section 7 lists them as
UNKNOWNs and they are still UNKNOWN; `_MAX_SESSION_S` below is a ceiling
chosen to bound spend, not a runtime estimate.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time

import modal

_DOCKERFILE = "internal/bindcraft2/Dockerfile.modal"

# Deliberately not "ranomics-bindcraft2-prod" — see the module docstring.
APP_NAME = "ranomics-bindcraft2-internal"

_GPU = "A100-80GB"

# 6 h. A SPEND CEILING, not an estimate: BindCraft2's default campaign contract
# is unbounded ("BC2 continues until it reaches that number, with no limit on
# design attempts", upstream README; `max_trajectories` defaults to null), so
# the only hard bound on one run is this timeout plus the `max_trajectories`
# every campaign here is required to carry. At the A100-80GB raw rate in
# shared/wallet_estimates.py ($0.001028/s) a full 6 h is ~$22 of our own spend.
_MAX_SESSION_S = 21600

# BINDCRAFT_WEIGHTS is upstream's override for the weight cache
# (bindcraft/model_weights.py::weight_cache); the AlphaFold parameters land in
# `<cache>/alphafold`. Volume rather than baked into the image: 5.3 GB of
# parameters in a layer makes every rebuild carry them.
_WEIGHTS_MOUNT = "/weights"
_RUNS_MOUNT = "/runs"

image = modal.Image.from_dockerfile(_DOCKERFILE, add_python=None).env(
    {"BINDCRAFT_WEIGHTS": _WEIGHTS_MOUNT}
)

weights = modal.Volume.from_name("bindcraft2-weights", create_if_missing=True)
runs = modal.Volume.from_name("bindcraft2-runs", create_if_missing=True)

app = modal.App(APP_NAME)


def _run(argv: list[str], cwd: str, timeout: int, log_path: str) -> int:
    """Run a bindcraft command with its output going straight to ``log_path``.

    A file rather than a pipe, for durability: a campaign's log lands on the
    Volume beside its results and outlives the container, so a finished or a
    timed-out run is diagnosable afterwards from ``modal volume get`` alone
    rather than only from a returned value. It is also the same file on both
    paths, so a timeout reports the way a completion does.

    NOT the reason, because an earlier version of this comment said it and it is
    false: piping does not lose output on a timeout. CPython's
    ``subprocess.run`` populates ``TimeoutExpired`` on POSIX too — its
    ``else:`` branch reads "POSIX _communicate already populated the output so
    far into the TimeoutExpired exception" — and only the mechanism differs on
    Windows. The file is a better place to put the log; it is not a rescue.

    The cost, stated because it is a real one: Modal's own logs show only this
    wrapper's prints while a command runs, not the command's.
    """
    with open(log_path, "w", encoding="utf-8") as log:
        return subprocess.run(
            argv, cwd=cwd, timeout=timeout, stdout=log, stderr=subprocess.STDOUT
        ).returncode


def _tail(log_path: str, limit: int = 8000) -> str:
    """The end of a log file, or "" if it never got written."""
    try:
        return pathlib.Path(log_path).read_text(
            encoding="utf-8", errors="replace"
        )[-limit:]
    except OSError:
        return ""


@app.function(image=image, volumes={_WEIGHTS_MOUNT: weights}, timeout=3600)
def seed_weights() -> dict:
    """Download the AlphaFold parameters onto the weights Volume. Run once.

    No GPU: this is a download. ProteinMPNN's weights ship inside the package
    and are already in the image, so only the AlphaFold parameters are fetched.
    """
    log = "/tmp/fetch-weights.log"
    # try/finally, not a bare call: _run raises on timeout, and a stalled
    # download must still print what it managed and still commit. The log lives
    # in the container's /tmp and dies with it, so an uncaught raise here would
    # leave a bare traceback and lose a partial download as well.
    try:
        code = _run(
            ["bindcraft", "fetch-weights"], cwd="/tmp", timeout=3300, log_path=log
        )
    finally:
        print(_tail(log), flush=True)
        weights.commit()
    out = _tail(log)
    total = sum(
        p.stat().st_size for p in pathlib.Path(_WEIGHTS_MOUNT).rglob("*") if p.is_file()
    )
    print(f"[weights] {total / 1e9:.2f} GB on the Volume", flush=True)
    if code != 0:
        # Raised, not returned. Upstream exits 2 when a checkpoint is missing or
        # truncated, and a byte count printed next to a quietly non-zero code
        # reads as success. The commit above is kept deliberately: a partial
        # download is resumable progress, it is only reporting it as done that
        # is wrong.
        raise RuntimeError(
            f"bindcraft fetch-weights exited {code}; the Volume holds "
            f"{total / 1e9:.2f} GB and may be incomplete. Tail:\n{out[-2000:]}"
        )
    return {"returncode": code, "bytes_on_volume": total, "output": out[-4000:]}


@app.function(image=image, gpu=_GPU, volumes={_WEIGHTS_MOUNT: weights}, timeout=900)
def check() -> dict:
    """Prove CUDA initialises on our card and the weights Volume is readable.

    jax falls back to the CPU on its own and says so only in a warning, so
    ``jax.devices()`` is checked explicitly: one CudaDevice per card is the
    answer, ``[CpuDevice(id=0)]`` means the driver never reached the container
    (upstream containers/README.md).
    """
    import jax  # noqa: PLC0415 — only importable inside the image

    devices = [str(d) for d in jax.devices()]
    print(f"[check] jax.devices() = {devices}", flush=True)
    log = "/tmp/selfcheck.log"
    # Same reason as seed_weights: a hung selfcheck must still show its output.
    try:
        code = _run(
            ["python3", "-m", "bindcraft.selfcheck", "cuda13"],
            cwd="/tmp", timeout=600, log_path=log,
        )
    finally:
        print(_tail(log), flush=True)
    out = _tail(log)
    cuda = any("cuda" in d.lower() for d in devices)
    # PRINTED, not just returned. `modal run <file>::check` discards a
    # function's return value, so a dict is invisible to the operator running
    # this -- which is exactly how the first run of this function left its
    # selfcheck exit code unseen. The verdict has to reach stdout.
    print(
        f"[check] cuda={cuda} devices={devices} selfcheck_returncode={code}"
        f" -> {'PASS' if cuda and code == 0 else 'FAIL'}",
        flush=True,
    )
    return {
        "devices": devices,
        "cuda": cuda,
        "selfcheck_returncode": code,
        "output": out[-4000:],
    }


@app.function(
    image=image, gpu=_GPU,
    volumes={_WEIGHTS_MOUNT: weights, _RUNS_MOUNT: runs},
    # 4 GB of host RAM per design worker (upstream docs/source/installation.md);
    # upstream packs workers from free GPU memory, so the worker count — and
    # with it the host-RAM need — is not knowable here. 32 GB covers the 7-worker
    # ceiling with headroom.
    memory=32768,
    timeout=_MAX_SESSION_S,
)
def campaign(settings: dict, files: dict[str, bytes] | None = None) -> dict:
    """Run one BindCraft2 campaign and leave its whole output on the Volume.

    ``files`` maps each ref exactly as ``target_path`` spells it to its bytes — the target structures the settings
    reference. Each is written beside the settings file and the matching
    ``targets[].target_path`` is rewritten to point at it, because a path from
    the operator's machine means nothing in here.
    """
    trajectories = settings.get("max_trajectories")
    if not isinstance(trajectories, int) or isinstance(trajectories, bool) or trajectories <= 0:
        # Refused rather than defaulted. BindCraft2 leaves max_trajectories
        # unset by design and then runs until it has the designs it was asked
        # for -- upstream's design guide warns a difficult target "may need
        # thousands of attempts per design". Unset, against a fixed container
        # ceiling, is the failure that cost BindCraft 1 real money: a run burns
        # the whole timeout and returns nothing.
        raise ValueError(
            "settings must carry a positive integer max_trajectories; "
            f"got {trajectories!r}. BindCraft2's default is unbounded, and an "
            f"unbounded campaign against this app's {_MAX_SESSION_S} s ceiling "
            "spends the whole ceiling and may return no designs."
        )

    run_id = f"{settings.get('campaign_name') or 'campaign'}-{time.strftime('%Y%m%d-%H%M%S')}"
    run_id = "".join(c if c.isalnum() or c in "._-" else "_" for c in run_id)
    workdir = pathlib.Path(_RUNS_MOUNT) / run_id
    workdir.mkdir(parents=True, exist_ok=True)

    settings = json.loads(json.dumps(settings))  # don't mutate the caller's dict
    # Keyed and matched on the target_path AS WRITTEN in the settings, never on
    # the basename. Upstream ships multi-target campaigns whose arms can name
    # files with the same basename in different folders (examples/
    # pdl1_ortholog_pair.json, pdl1_crossreactive_detarget.json): on a basename
    # the second blob overwrites the first and BOTH arms get rewritten to it, so
    # a six-hour run designs against one structure and reports two. The staged
    # name carries an index for the same reason - it has to be collision-free
    # even when two refs do share a basename.
    # Snapshotted BEFORE the loop, so matching never sees a value an earlier
    # iteration rewrote. Without this, a target whose path happens to equal an
    # earlier iteration's staged name matches twice and both arms collapse onto
    # one structure -- the same silent wrong-target failure, reintroduced by the
    # fix for it.
    original_paths = [
        (t, str(t.get("target_path", "")))
        for t in settings.get("targets", [])
        if isinstance(t, dict)
    ]
    for index, (ref, blob) in enumerate(sorted((files or {}).items())):
        leaf = ref.replace("\\", "/").rsplit("/", 1)[-1]
        safe = f"{index:02d}_" + "".join(
            c if c.isalnum() or c in "._-" else "_" for c in leaf
        )
        (workdir / safe).write_bytes(blob)
        matched = [t for t, original in original_paths if original == ref]
        for target in matched:
            target["target_path"] = safe
        if not matched:
            raise ValueError(
                f"staged file {ref!r} matches no targets[].target_path in the "
                "settings. Refused rather than ignored: the campaign would run "
                "against whatever path the settings still name, which does not "
                "exist in this container."
            )
        print(
            f"[campaign] staged {ref} -> {safe} ({len(blob)} bytes, "
            f"{len(matched)} target(s))", flush=True
        )

    # Overridden, not merged: whatever project_folder the operator wrote is a
    # path on their machine. Only the Volume survives this container.
    settings["project_folder"] = str(workdir / "results")
    settings_path = workdir / "settings.json"
    settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    runs.commit()

    log_path = workdir / "campaign.log"
    print(f"[campaign] {run_id}: bindcraft design {settings_path}", flush=True)
    print(f"[campaign] output log: {log_path}", flush=True)
    timed_out, code = False, 124
    try:
        code = _run(
            ["bindcraft", "design", str(settings_path)],
            cwd=str(workdir), timeout=_MAX_SESSION_S - 120, log_path=str(log_path),
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        print(f"[campaign] hit the {_MAX_SESSION_S - 120} s ceiling", flush=True)
    finally:
        runs.commit()

    # Read AFTER the commit, and from the file, so a timed-out run reports the
    # same way a finished one does.
    out = _tail(str(log_path))
    print(out, flush=True)

    # Globbed, not constructed. The scope doc read `3_Ranked/!_Ranked.csv` out
    # of upstream SOURCE, never out of a real run
    # (docs/BINDCRAFT2-SCOPE-2026-09-30.md section 7, UNKNOWN 4), and where it
    # sits relative to project_folder was never confirmed. A glob is right
    # whatever the layout turns out to be.
    ranked = next(iter(sorted(workdir.rglob("!_Ranked.csv"))), None)
    structures = sorted(
        str(p.relative_to(workdir))
        for p in workdir.rglob("*")
        if p.suffix.lower() in (".cif", ".pdb") and "3_Ranked" in p.parts
    )

    return {
        "run_id": run_id,
        "volume": "bindcraft2-runs",
        "volume_path": str(workdir),
        "returncode": code,
        "timed_out": timed_out,
        # "campaign stopped" is upstream's own marker for running out of
        # trajectories before running out of designs, and it is matched on the
        # TEXT rather than on the function name campaign_budget_exhausted,
        # which is never printed. Both strings that function returns open with
        # it (campaign_log.py:198 and :200 at the pinned commit), it appears
        # nowhere else in upstream, and the one print site is guarded by
        # exactly this condition (campaign.py:241: accepted < requested and
        # max_trajectories and trajectory_count >= max_trajectories).
        # Surfaced because "ran its budget and found nothing" and "crashed"
        # are different answers and the exit code does not tell them apart.
        "budget_exhausted": "campaign stopped" in out,
        "ranked_csv": ranked.read_text(encoding="utf-8") if ranked else None,
        "ranked_structures": structures,
        "output": out,
    }


def _load(settings_path: str) -> tuple[dict, dict[str, bytes]]:
    """Read a settings file and the target structures it names, from disk."""
    path = pathlib.Path(settings_path).resolve()
    settings = json.loads(path.read_text(encoding="utf-8"))
    files: dict[str, bytes] = {}
    for target in settings.get("targets", []):
        ref = str((target or {}).get("target_path", ""))
        if not ref:
            continue  # a shipped `target` preset names no file
        local = pathlib.Path(ref)
        if not local.is_absolute():
            # Relative to the settings file, matching how upstream resolves it
            # (bindcraft/settings.py::read_settings).
            local = path.parent / local
        # Keyed by the ref as written, which is what campaign() matches on.
        files[ref] = local.read_bytes()
    return settings, files


@app.local_entrypoint()
def main(settings: str) -> None:
    """``modal run internal/bindcraft2/modal_app.py::main --settings my_campaign.json``"""
    spec, files = _load(settings)
    result = campaign.remote(spec, files)
    print(json.dumps({k: v for k, v in result.items() if k != "output"}, indent=2))
    if result["ranked_csv"]:
        print("\n--- !_Ranked.csv ---\n" + result["ranked_csv"])
    print(
        f"\nFull output: modal volume get {result['volume']} {result['run_id']}"
    )
