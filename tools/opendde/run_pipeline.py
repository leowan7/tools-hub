"""Modal entrypoint for OpenDDE all-atom co-folding.

Reads job configuration from the ``JOB_PAYLOAD`` env var (same contract as the
boltz2 / iggm / proteina pipelines), writes the assembled OpenDDE spec to
``input.json``, runs ``opendde pred`` live-streaming its logs, uploads each
predicted structure via presigned PUT URLs requested from the hub, emits
per-prediction ``new_candidate`` heartbeats, and writes the final summary to
``/tmp/smoke_results.json`` (returned inline by ``tools/opendde/modal_app.py``).

OpenDDE inputs are INLINE — there is no PDB upload, so the whole spec travels
inside ``job_spec['spec']`` and this pipeline never downloads an input file.

Environment variables (set by ``tools/opendde/modal_app.py``):

    JOB_PAYLOAD     JSON: job_spec + upload_urls_endpoint + tier
    WEBHOOK_URL     URL to POST heartbeats to (derives /webhooks/heartbeat)
    JOB_ID          tool_jobs row id (log prefix + heartbeat body)
    JOB_TOKEN       job-specific auth token (heartbeat new_candidate gate)
    JOB_TIER        ``general`` | ``abag``
    OPENDDE_ROOT_DIR  runtime data root (checkpoint/ lives here, on the Volume)

OpenDDE 2.0.0 writes .cif only (``runner/dumper.py`` ``_save_structure``, at tag
v2.0.0) — one writer, no format flag — so globbing both formats is belt and
braces rather than a guess, and mmCIF is best-effort converted to PDB for the
viewer. The confidence file is likewise derived, not
guessed: ``runner/dumper.py`` writes one per sample beside the structure,
carrying the same sample index. Per the standing "never parse in the container"
rule, the COMPLETE output tree is tarred and parked on the raw Volume regardless
of what this light-touch parse recovers.
"""

from __future__ import annotations

import glob
import json
import logging
import math
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("opendde_pipeline")


SMOKE_RESULTS_PATH = "/tmp/smoke_results.json"
RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"

OPENDDE_BIN = os.environ.get("OPENDDE_BIN", "opendde")
OPENDDE_ROOT = os.environ.get("OPENDDE_ROOT_DIR", "/opt/opendde_root")
MODEL_NAME = "opendde_v1"
CHECKPOINTS = {
    "general": "opendde.pt",
    "abag": "opendde_abag.pt",
}
# Keys we try, in order, when reading a per-sample confidence JSON. OpenDDE writes
# ranking_score / ptm / iptm / plddt at the top level of every summary
# (``opendde/model/sample_confidence.py`` at tags v1.0.0 and v2.0.0), so
# each tuple hits on its FIRST candidate; the rest are tolerance for a rename. A
# missing score renders as "—", never fails.
_RANKING_KEYS = ("ranking_score", "ranking", "confidence", "score")
_PTM_KEYS = ("ptm", "pTM", "complex_ptm")
_IPTM_KEYS = ("iptm", "ipTM", "complex_iptm")
_PLDDT_KEYS = ("plddt", "pLDDT", "mean_plddt", "complex_plddt")


# ===========================================================================
# Result writer  (verbatim contract from boltz2)
# ===========================================================================


def _write_result(payload: dict[str, Any]) -> None:
    try:
        with open(SMOKE_RESULTS_PATH, "w") as fh:
            json.dump(payload, fh, indent=2, default=str)
    except OSError as exc:
        logger.error("Could not write %s: %s", SMOKE_RESULTS_PATH, exc)


def _fail(
    bucket: str, check: str, detail: str, runtime_seconds: int | None = None
) -> None:
    """Write a FAILED result and exit 1.

    ``runtime_seconds`` is GPU time already burned; see ``_fail`` in
    tools/esmfold/run_pipeline.py for how it reaches the Workspace cap.
    """
    logger.error("pipeline FAILED at %s/%s: %s", bucket, check, detail)
    payload = {
        "status": "FAILED",
        "error": {"bucket": bucket, "check": check, "detail": detail},
        "tier": os.environ.get("JOB_TIER", ""),
        "provider_job_id": os.environ.get("JOB_ID", ""),
    }
    if runtime_seconds is not None:
        payload["runtime_seconds"] = runtime_seconds
    _write_result(payload)
    sys.exit(1)


def _num(value: Any) -> float | None:
    """Coerce to a finite float, else None.

    NaN poisons the ranking sort key (measured: one NaN puts 0.9 above 0.95);
    inf sorts fine but would render as "inf". A JSON int too big for a float
    raises OverflowError outside every guard — ``_first`` runs from the sort key
    and again per row, and ``main()``'s try has no ``except``. None is observed
    upstream; all are one clause.
    """
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(num, 4) if math.isfinite(num) else None


# ===========================================================================
# Heartbeat + upload helpers  (verbatim contract from boltz2)
# ===========================================================================


def _heartbeat_url(webhook_url: str) -> str:
    parsed = urlparse(webhook_url)
    return urlunparse(parsed._replace(path="/webhooks/heartbeat"))


def send_heartbeat(
    webhook_url: str,
    job_id: str,
    stage: str,
    designs_completed: int = 0,
    designs_total: int = 0,
    new_candidate: dict | None = None,
) -> None:
    """Fire-and-forget heartbeat. Never raises."""
    if not webhook_url:
        return
    body = {
        "job_id": job_id,
        "stage": stage,
        "designs_completed": int(designs_completed),
        "designs_total": int(designs_total),
    }
    if isinstance(new_candidate, dict):
        body["new_candidate"] = new_candidate
        body["job_token"] = os.environ.get("JOB_TOKEN", "")
    try:
        resp = requests.post(_heartbeat_url(webhook_url), json=body, timeout=10)
        logger.debug("Heartbeat sent: %s (HTTP %d)", stage, resp.status_code)
    except Exception as exc:
        logger.warning("Heartbeat failed (%s): %s", stage, exc)


def request_upload_urls(
    upload_endpoint: str, job_token: str, filenames: list[str]
) -> dict[str, str]:
    resp = requests.post(
        upload_endpoint,
        json={"filenames": filenames},
        headers={"Authorization": f"Bearer {job_token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"upload_urls request failed: HTTP {resp.status_code} {resp.text[:200]}"
        )
    return resp.json()["urls"]


def upload_structure(url: str, data: bytes, content_type: str) -> None:
    resp = requests.put(url, data=data, headers={"Content-Type": content_type}, timeout=120)
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"upload failed: HTTP {resp.status_code} {resp.text[:200]}")


# ===========================================================================
# Payload parsing
# ===========================================================================


def parse_payload() -> dict[str, Any]:
    raw = os.environ.get("JOB_PAYLOAD", "").strip()
    if not raw:
        _fail("preflight", "env", "JOB_PAYLOAD env var is empty")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        _fail("preflight", "env", f"JOB_PAYLOAD is not valid JSON: {exc}")
    return {}  # unreachable


# ===========================================================================
# Output collection (structure format defensive; confidence path derived)
# ===========================================================================


def _cif_to_pdb(cif_bytes: bytes) -> bytes | None:
    """Best-effort mmCIF -> PDB for the browser viewer. None on any failure.

    OpenDDE writes AF3-style mmCIF. The image's gemmi is bounded but not pinned
    (Dockerfile.modal installs ``gemmi<0.8``), so parse via a temp file with
    ``read_structure`` (format auto-detect) rather than relying on a
    string-reader API being present.
    Multi-entity complexes (ligands / ions / nucleic acids / multi-char chains)
    that overflow legacy PDB, or any parse that yields no atoms, return None and
    are served as native mmCIF by the caller.
    """
    tmp: str | None = None
    try:
        import gemmi

        with tempfile.NamedTemporaryFile("wb", suffix=".cif", delete=False) as fh:
            fh.write(cif_bytes)
            tmp = fh.name
        st = gemmi.read_structure(tmp)
        st.setup_entities()
        pdb = st.make_pdb_string()
        if "ATOM" not in pdb and "HETATM" not in pdb:
            logger.warning("cif->pdb produced no atom records; serving native file")
            return None
        return pdb.encode("utf-8")
    except Exception as exc:  # noqa: BLE001 — conversion is optional
        logger.warning("cif->pdb conversion failed (%s); serving native file", exc)
        return None
    finally:
        if tmp is not None:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _confidence_path(structure_path: Path) -> Path | None:
    """The confidence JSON upstream writes for THIS sample, or None.

    ``runner/dumper.py`` writes both files into one per-seed ``predictions/``
    dir, from two loops over a single ``sorted_indices`` list, so both carry the
    same ``k``::

        {name}_sample_{k}.cif
        {name}_summary_confidence_sample_{k}.json

    ``k`` is the sample's rank, not its sampling index — irrelevant to the join,
    since both files carry the same one. Read from ``runner/dumper.py``
    ``_save_structure`` and ``_save_confidence`` at upstream tag v2.0.0; the
    same names were used by the 1.0.0 image this replaced.
    """
    base, sep, idx = structure_path.stem.rpartition("_sample_")
    if not sep:
        return None
    return structure_path.with_name(f"{base}_summary_confidence_sample_{idx}.json")


def _read_score_json(structure_path: Path) -> dict:
    """Read THIS sample's confidence JSON. ``{}`` when there is not one.

    Strict by construction. The previous version globbed the structure's dir AND
    its parent, preferred a JSON whose stem contained the structure's stem, and
    otherwise took the first one found. That preference cannot fire (it would
    need a job name that is ITSELF a suffix of ``_summary_confidence``;
    ``__init__.py`` pins ``JOB_NAME``), and OpenDDE writes one dir per SEED
    holding every sample of that seed, so every sample fell through to the same
    alphabetically-first file. Reproduced from the upstream layout (4 samples x
    2 seeds, as field job 0c89ce0a): 8 distinct structures, 2 distinct score
    sets, 6 rows on a neighbour's numbers. The caller sorts and assigns rank
    from these, so the ranking was wrong too, not merely the cells.

    A missing score is the safe outcome: ``_first`` returns None, the sort puts
    it last, the row's score cells render as an em dash, and the complete tree is
    on the raw Volume regardless. A borrowed score is none of those things.
    """
    jp = _confidence_path(structure_path)
    if jp is None:
        logger.warning("no sample index in %s — recording no score", structure_path.name)
        return {}
    try:
        with jp.open() as fh:
            data = json.load(fh)
    except FileNotFoundError:
        logger.warning("no confidence file %s for %s — recording no score", jp.name, structure_path.name)
        return {}
    except Exception as exc:  # noqa: BLE001 — a best-effort scrape never fails a paid run
        logger.warning("confidence file %s unreadable (%s) — recording no score", jp.name, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _first(d: dict, keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k in d and d[k] is not None:
            v = _num(d[k])
            if v is not None:
                return v
    return None


def collect_structures(out_dir: Path) -> list[Path]:
    """Glob predicted structures. Prefer mmCIF (AF3-class default); fall back to PDB.

    Picking one format per run avoids double-counting if both were ever emitted;
    2.0.0 writes .cif only, so the PDB arm is contingency, not a live path.

    ``glob`` skips dot-directories under ``**``, which keeps out the
    ``.predictions-staging-*`` / ``.predictions-backup-*`` dirs upstream's
    atomic write leaves if the process is killed mid-dump (test_opendde_pins.py). ``Path.rglob``
    does not skip them: do not swap it in.
    """
    cif = sorted(glob.glob(f"{out_dir}/**/*.cif", recursive=True)) + sorted(
        glob.glob(f"{out_dir}/**/*.mmcif", recursive=True)
    )
    if cif:
        return [Path(p) for p in cif]
    pdb = sorted(glob.glob(f"{out_dir}/**/*.pdb", recursive=True))
    return [Path(p) for p in pdb]


def seeds_without_output(spec: list, out_dir: Path, structures: list[Path]) -> list[int]:
    """Requested ``modelSeeds`` that left no structure under ``seed_<n>/``.

    Upstream writes each seed to ``<out_dir>/<name>/seed_<n>/predictions/``
    (``runner/dumper.py`` ``_get_dump_dir`` and ``dump_predictions`` at tag
    v2.0.0), staging the directory under a dot-name and renaming it into place
    once every sample and confidence file is written.
    """
    requested = [
        seed
        for job in spec
        if isinstance(job, dict)
        for seed in (job.get("modelSeeds") or [])
    ]
    written = {part for sp in structures for part in sp.relative_to(out_dir).parts}
    return [s for s in dict.fromkeys(requested) if f"seed_{s}" not in written]


# ===========================================================================
# Raw output capture  (verbatim contract from boltz2)
# ===========================================================================


def archive_raw_outputs(work_dir: str, dest: str | None = None) -> None:
    """Tar the ENTIRE work tree to ``dest`` before teardown destroys it.

    A container must never decide which fields are worth keeping. This one keeps
    four scalars per sample, so the local re-parse of this tar stays the source of
    truth for everything else OpenDDE emits — gpde, has_clash, num_recycles,
    disorder and the chain_* matrices (atom-level full_data is not written:
    run_opendde passes --need_atom_confidence false). Unconditional and
    best-effort by design: it runs on every exit path (a run that folded
    nothing is exactly the tree you need) and never raises.

    ``dest`` defaults to None and resolves to ``RAW_ARCHIVE_PATH`` on call, not
    at import: a ``dest: str = RAW_ARCHIVE_PATH`` default binds the constant's
    value once at def time, so any later reassignment of the module constant is
    silently ignored and the tar lands on the original path regardless. Only
    None resolves — an explicit dest is used exactly as given.
    """
    # Contract hardening rather than an observed failure: the callers all pass an
    # absolute str, so dest_abs is bound long before the handler wants it. It is
    # pre-bound so the never-raises contract holds of the code and not merely of
    # today's call sites — an UnboundLocalError is a NameError, so the ``except
    # OSError`` below would let it straight out of a function run from a finally.
    dest_abs: str | None = None
    try:
        # Placement, not peril. ``dest is None`` is an identity check that invokes
        # no dunder on dest at all, and a pathological dest first throws at the
        # os.path.abspath() below, which has always been inside the try. The one
        # thin but honest reason to keep it here: RAW_ARCHIVE_PATH is then read
        # under the guard, so losing or renaming the constant is a logged warning
        # rather than a NameError escaping the finally in main(). Starting the try
        # at the top of the body closes that one class of escape and no more — it
        # does not let a reader read the never-raises contract off the shape of
        # the function, because the handler below runs outside every guard:
        # delete the module logger and its logger.warning() raises NameError
        # straight out of this function.
        if dest is None:
            dest = RAW_ARCHIVE_PATH
        if not os.path.isdir(work_dir):
            logger.warning("raw capture: %s is not a directory — nothing to archive", work_dir)
            return
        root = os.path.abspath(work_dir)
        dest_abs = os.path.abspath(dest)
        if os.path.commonpath([dest_abs, root]) == root:
            logger.error(
                "raw capture: refusing to write %s inside the tree it archives (%s)",
                dest_abs, root,
            )
            return
        with tarfile.open(dest_abs, "w:gz") as tf:
            tf.add(root, arcname=os.path.basename(root) or "work")
        logger.info(
            "raw capture: archived %s -> %s (%.1f MB)",
            root, dest_abs, os.path.getsize(dest_abs) / 1e6,
        )
    except Exception as exc:
        logger.warning("raw capture failed (non-fatal): %s: %s", type(exc).__name__, exc)
        try:
            if dest_abs is not None and os.path.exists(dest_abs):
                os.remove(dest_abs)
        except OSError:
            pass


# ===========================================================================
# OpenDDE invocation
# ===========================================================================


_SENSITIVE_SUBPROC_ENV_KEYS = frozenset(
    {"JOB_TOKEN", "WEBHOOK_URL", "JOB_PAYLOAD", "WEBHOOK_HMAC_SECRET"}
)
_OPENDDE_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_OPENDDE_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9]{1,4}$")
_OPENDDE_CCD_LIGAND_RE = re.compile(r"^CCD_[A-Z0-9]{1,5}(?:_[A-Z0-9]{1,5}){0,31}$")
_ALLOWED_JOB_KEYS = frozenset({"id", "name", "modelSeeds", "sequences"})
_ALLOWED_ENTITY_KEYS = frozenset({"proteinChain", "dnaSequence", "rnaSequence", "ligand"})
_ALLOWED_POLYMER_FIELDS = frozenset({"sequence", "count", "id"})
_ALLOWED_LIGAND_FIELDS = frozenset({"ligand", "count", "id"})


def _clean_subproc_env() -> dict[str, str]:
    """Return a copy of os.environ without hub secrets/tokens."""
    return {
        k: v for k, v in os.environ.items() if k not in _SENSITIVE_SUBPROC_ENV_KEYS
    }


def _validate_runtime_spec(spec: Any) -> str | None:
    """Defense-in-depth validation of OpenDDE spec before writing input.json.

    Enforces strict top-level job, entity, and field allowlists matching
    ``tools/opendde/__init__.py`` (blocking Protenix/OpenDDE path-bearing keys
    such as ``msa``, ``*Path``, ``userCCD``, and ``FILE_*`` ligands), traversal
    job names, malformed ``CCD_`` codes, and invalid chain IDs even on direct
    Modal invocations. Allows empty ``sequences`` lists so minimal smoke-harness
    unit tests stay valid.
    """
    if not isinstance(spec, list) or not spec:
        return "job_spec['spec'] is missing or not a non-empty list"
    for ji, job in enumerate(spec):
        if not isinstance(job, dict):
            return f"spec[{ji}] must be an object"
        extra_job_keys = set(job.keys()) - _ALLOWED_JOB_KEYS
        if extra_job_keys:
            return f"spec[{ji}] contains disallowed key(s): {sorted(extra_job_keys)}"
        for id_field in ("name", "id"):
            val_id = job.get(id_field)
            if val_id is not None:
                if (
                    not isinstance(val_id, str)
                    or ".." in val_id
                    or not _OPENDDE_JOB_NAME_RE.fullmatch(val_id)
                ):
                    return f"spec[{ji}][{id_field!r}] is invalid: {val_id!r}"
        seeds = job.get("modelSeeds")
        if seeds is not None:
            if (
                not isinstance(seeds, list)
                or not seeds
                or any(isinstance(s, bool) or not isinstance(s, int) for s in seeds)
            ):
                return f"spec[{ji}]['modelSeeds'] must be a non-empty list of integers"
        seqs = job.get("sequences")
        if seqs is None:
            continue
        if not isinstance(seqs, list):
            return f"spec[{ji}]['sequences'] must be a list"
        for ei, entity in enumerate(seqs):
            if not isinstance(entity, dict) or len(entity) != 1:
                return f"spec[{ji}].sequences[{ei}] must be a single-key object"
            (key, val), = entity.items()
            if key not in _ALLOWED_ENTITY_KEYS:
                return f"spec[{ji}].sequences[{ei}] uses unsupported entity key {key!r}"
            if not isinstance(val, dict):
                return f"spec[{ji}].sequences[{ei}].{key} must be an object"
            allowed_fields = (
                _ALLOWED_LIGAND_FIELDS if key == "ligand" else _ALLOWED_POLYMER_FIELDS
            )
            extra_fields = set(val.keys()) - allowed_fields
            if extra_fields:
                return (
                    f"spec[{ji}].sequences[{ei}].{key} contains disallowed key(s): "
                    f"{sorted(extra_fields)}"
                )
            count = val.get("count")
            if count is not None and (
                isinstance(count, bool) or not isinstance(count, int) or count < 1
            ):
                return f"spec[{ji}].sequences[{ei}].{key}.count must be a positive integer"
            ids = val.get("id")
            if ids is not None:
                if not isinstance(ids, list) or not all(
                    isinstance(x, str) and _OPENDDE_CHAIN_ID_RE.fullmatch(x)
                    for x in ids
                ):
                    return f"spec[{ji}].sequences[{ei}].{key} has invalid chain id(s)"
            if key == "ligand":
                raw = val.get("ligand")
                if not isinstance(raw, str) or not raw.strip():
                    return f"spec[{ji}].sequences[{ei}].ligand must be a non-empty string"
                token = raw.strip()
                if raw != token or len(token) > 512:
                    return f"spec[{ji}].sequences[{ei}].ligand is padded or exceeds 512 chars"
                upper = token.upper()
                if upper.startswith("FILE_"):
                    return f"spec[{ji}].sequences[{ei}].ligand uses disallowed FILE_ prefix"
                if upper.startswith("CCD_"):
                    if not _OPENDDE_CCD_LIGAND_RE.fullmatch(token):
                        return f"spec[{ji}].sequences[{ei}].ligand has invalid CCD code"
                elif any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
                    return f"spec[{ji}].sequences[{ei}].ligand contains invalid characters"
                val["ligand"] = token
            else:
                seq_val = val.get("sequence")
                if seq_val is not None and (
                    not isinstance(seq_val, str) or not seq_val.strip()
                ):
                    return f"spec[{ji}].sequences[{ei}].{key}.sequence must be a non-empty string"
    return None


def run_opendde(
    input_json: Path, out_dir: Path, preset: str, sample: int, step: int, cycle: int
) -> int:
    """Run one ``opendde pred``. stdout/stderr live-stream to Modal logs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        OPENDDE_BIN, "pred",
        "-i", str(input_json),
        "-o", str(out_dir),
        "-n", MODEL_NAME,
        # fp32 with TF32 on: the default of 1.0.0, the image this replaced, per
        # upstream CHANGELOG 1.2.0, which moved the default to bf16.
        "--dtype", "fp32",
        "--enable_tf32", "true",
        # Fail fast with no GPU; "auto" would fold on CPU until the timeout
        # (opendde/utils/environment.py select_torch_device at v2.0.0).
        "--device", "cuda",
        # Skips the per-sample *_full_data_sample_*.json, which nothing here
        # reads. Per-atom pLDDT still reaches the CIF B-factors
        # (opendde/model/sample_confidence.py at v2.0.0).
        "--need_atom_confidence", "false",
        "--use_msa", "false",
        "--use_template", "false",
        "--use_rna_msa", "false",
        "--sample", str(sample),
        "--step", str(step),
        "--cycle", str(cycle),
    ]
    # The ABAG checkpoint is selected by an explicit path override; the general
    # checkpoint resolves from OPENDDE_ROOT_DIR/checkpoint/opendde.pt by default.
    if preset == "abag":
        cmd += ["--load_checkpoint_path", os.path.join(OPENDDE_ROOT, "checkpoint", CHECKPOINTS["abag"])]
    logger.info("opendde cmd: %s", " ".join(cmd))
    # Live-stream — never capture_output for long-running GPU subprocesses.
    result = subprocess.run(
        cmd,
        stdout=sys.stdout,
        stderr=sys.stderr,
        check=False,
        env=_clean_subproc_env(),
    )
    return result.returncode


# ===========================================================================
# Main
# ===========================================================================


def main() -> None:
    start = time.time()
    payload = parse_payload()

    job_spec = payload.get("job_spec") or {}
    preset = str(job_spec.get("preset") or payload.get("tier") or "general").lower()
    if preset not in CHECKPOINTS:
        preset = "general"

    spec = job_spec.get("spec")
    spec_err = _validate_runtime_spec(spec)
    if spec_err:
        _fail("input", "spec", spec_err, runtime_seconds=int(time.time() - start))

    sample = int(job_spec.get("sample") or 1)
    step = int(job_spec.get("step") or 200)
    cycle = int(job_spec.get("cycle") or 10)
    designs_total = int(job_spec.get("n_designs_total") or sample)

    webhook_url = os.environ.get("WEBHOOK_URL", "")
    job_id = os.environ.get("JOB_ID", "")
    job_token = payload.get("job_token", "") or os.environ.get("JOB_TOKEN", "")
    upload_endpoint = payload.get("upload_urls_endpoint", "")
    if not upload_endpoint:
        _fail("preflight", "upload_urls_endpoint", "upload_urls_endpoint missing from payload")

    # Preflight: the checkpoint must be present on the Volume BEFORE any GPU spend
    # so a paying job never races a cold / missing weight download.
    ckpt = os.path.join(OPENDDE_ROOT, "checkpoint", CHECKPOINTS[preset])
    if not os.path.isfile(ckpt):
        _fail("preflight", "weights", f"checkpoint not found: {ckpt} (seed the opendde-weights Volume)")

    logger.info(
        "opendde starting: preset=%s sample=%d step=%d cycle=%d designs_total=%d",
        preset, sample, step, cycle, designs_total,
    )
    send_heartbeat(webhook_url, job_id, stage="loading_model", designs_completed=0, designs_total=designs_total)

    with tempfile.TemporaryDirectory(prefix="opendde_", dir="/tmp") as _td:
        workdir = Path(_td)
        designs_out: list[dict] = []
        n_failures = 0
        failed_seeds: list[int] = []
        try:
            input_json = workdir / "input.json"
            input_json.write_text(json.dumps(spec, indent=2))
            out_dir = workdir / "output"

            send_heartbeat(webhook_url, job_id, stage="folding", designs_completed=0, designs_total=designs_total)

            rc = run_opendde(input_json, out_dir, preset, sample, step, cycle)
            structures = collect_structures(out_dir)
            if rc != 0:
                # Upstream 2.0.0 runs every seed, then raises if any failed
                # (runner/inference.py run_jobs at tag v2.0.0), so a non-zero
                # exit can sit beside finished seeds. Deliver those.
                if not structures:
                    _fail(
                        "run",
                        "opendde",
                        f"opendde pred exited with code {rc}",
                        runtime_seconds=int(time.time() - start),
                    )
                failed_seeds = seeds_without_output(spec, out_dir, structures)
                n_failures += len(failed_seeds) * sample
                logger.warning(
                    "opendde pred exited with code %d; delivering %d structures, "
                    "seeds without output: %s",
                    rc, len(structures), failed_seeds,
                )
            if not structures:
                _fail(
                    "output", "structures", "opendde produced no predicted structures",
                    runtime_seconds=int(time.time() - start),
                )

            # Score + rank. Missing scores sort last; rank is assigned after sorting.
            scored: list[tuple[Path, dict]] = []
            for sp in structures:
                score_json = _read_score_json(sp)
                scored.append((sp, score_json))
            scored.sort(
                key=lambda t: (
                    _first(t[1], _RANKING_KEYS) is None,
                    -(_first(t[1], _RANKING_KEYS) or 0.0),
                )
            )

            for rank, (sp, score_json) in enumerate(scored):
                design_start = time.time()
                # Key on the path RELATIVE to out_dir (not the bare stem): OpenDDE
                # writes one predictions/ dir PER seed, and the per-sample
                # filenames repeat across seeds, so a stem-only key would collide
                # and overwrite structures for any n_seeds > 1 run.
                try:
                    rel = sp.relative_to(out_dir).with_suffix("")
                    name = "_".join(rel.parts) or f"prediction_{rank}"
                except ValueError:
                    name = sp.stem or f"prediction_{rank}"
                name = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in name)
                raw_bytes = sp.read_bytes()
                is_cif = sp.suffix.lower() in (".cif", ".mmcif")

                if is_cif:
                    pdb_bytes = _cif_to_pdb(raw_bytes)
                    if pdb_bytes is not None:
                        struct_key, struct_bytes, ctype = f"{name}.pdb", pdb_bytes, "chemical/x-pdb"
                    else:
                        struct_key, struct_bytes, ctype = f"{name}.cif", raw_bytes, "chemical/x-cif"
                else:
                    struct_key, struct_bytes, ctype = f"{name}.pdb", raw_bytes, "chemical/x-pdb"

                try:
                    urls = request_upload_urls(upload_endpoint, job_token, [struct_key])
                    upload_structure(urls[struct_key], struct_bytes, ctype)
                except Exception as exc:
                    n_failures += 1
                    logger.warning("prediction %s: upload failed (%s) — skipping", name, exc)
                    continue

                ranking = _first(score_json, _RANKING_KEYS)
                design_entry = {
                    "rank": rank,
                    "name": name,
                    "pdb_key": struct_key,
                    "ranking_score": ranking,
                    "ptm": _first(score_json, _PTM_KEYS),
                    "iptm": _first(score_json, _IPTM_KEYS),
                    "plddt": _first(score_json, _PLDDT_KEYS),
                    "filter_status": "scored" if ranking is not None else "no_score",
                    "runtime_seconds": int(time.time() - design_start),
                }
                designs_out.append(design_entry)
                send_heartbeat(
                    webhook_url, job_id,
                    stage="folding",
                    designs_completed=len(designs_out),
                    designs_total=designs_total,
                    new_candidate=design_entry,
                )
                logger.info("  -> %s ranking=%s (%s)", name, ranking, struct_key)

        finally:
            # Ship the COMPLETE tree home BEFORE TemporaryDirectory deletes it —
            # a _fail sys.exit, an unexpected raise, or a zero-output run is a path
            # whose tree is worth more, not less (and the container keeps only
            # four scalars per sample, so the re-parse depends on this tar).
            archive_raw_outputs(str(workdir))

    runtime_seconds = int(time.time() - start)
    if not designs_out:
        _fail(
            "storage",
            "no_designs",
            f"all {len(structures)} predicted structures failed to upload "
            f"— nothing to deliver.",
            runtime_seconds=runtime_seconds,
        )
    _write_result(
        {
            "status": "COMPLETED",
            "tier": preset,
            "designs_total": designs_total,
            "designs_completed": len(designs_out),
            "n_failures": n_failures,
            "n_failed_seeds": len(failed_seeds),
            "failed_seeds": failed_seeds,
            "designs": designs_out,
            "sample": sample,
            "step": step,
            "cycle": cycle,
            "runtime_seconds": runtime_seconds,
            "provider_job_id": os.environ.get("JOB_ID", ""),
        }
    )
    send_heartbeat(
        webhook_url, job_id,
        stage="complete",
        designs_completed=len(designs_out),
        designs_total=designs_total,
    )
    logger.info(
        "pipeline ok — %d predictions uploaded, %d failures, runtime=%ds",
        len(designs_out), n_failures, runtime_seconds,
    )


if __name__ == "__main__":
    main()
