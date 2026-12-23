"""Modal entrypoint for Mosaic differentiable minibinder design.

Supports two design modes using a 100% MIT model code + weights stack
(``escalante-bio/mosaic`` + Boltz-2 via ``jfold`` + SolubleMPNN):

- **Mode A (``single_target``):** Epitope-targeted minibinder hallucination
  against a target PDB/mmCIF chain and verified hotspot residues.
- **Mode B (``contrastive``):** Paralog-selective negative design. Adds a
  counter-target (paralog) structure into the same differentiable JAX loss so
  every gradient step simultaneously maximizes on-target binding (contacts,
  ipTM, low PAE) and penalizes off-target binding on the counter-target.

Complete raw data capture is mandatory: ``main()`` installs a ``SIGTERM``
handler and wraps the entire run in a ``finally:`` block that tars the complete
work tree (all structures ``.cif`` / ``.pdb``, full LxL PAE ``.npz`` +
``.json``, confidence JSONs, per-step loss trajectories, PSSMs, and
``config_used.json``) to ``/tmp/raw_archive.tgz`` for ``modal_app.py`` to park
on the ``ranomics-mosaic-raw`` Volume. Nothing is filtered or dropped inside
the container.

JAX / Mosaic / Gemmi are imported lazily inside GPU-execution functions so the
payload validator, PDB/mmCIF residue-identity hotspot verifier, contrastive
loss planner, stub-score validator, and raw archive helpers can be unit-tested
offline without GPU packages installed.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import tarfile
import tempfile
import threading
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
logger = logging.getLogger("mosaic_pipeline")

SMOKE_RESULTS_PATH = "/tmp/smoke_results.json"
RAW_ARCHIVE_PATH = "/tmp/raw_archive.tgz"
DEFAULT_BOLTZ2_CKPT_PATH = "/root/.boltz/boltz2_conf.ckpt"
KEEPALIVE_INTERVAL_S = 60
CONTRASTIVE_ON_TARGET_FLOOR = 0.50

# Provenance metadata recorded verbatim in config_used.json.
MOSAIC_REPO_COMMIT = "42724be8d00d0e15ccefdd611142fdc4e870ab9f"
MOSAIC_LICENCE = "MIT"
BOLTZ2_WEIGHTS_LICENCE = "MIT"
SOLUBLE_MPNN_LICENCE = "MIT"

# Input contract bounds
MIN_TARGET_AA = 15
MAX_TARGET_AA = 1500
BINDER_LENGTH_MIN = 20
BINDER_LENGTH_MAX = 300
MIN_NUM_DESIGNS = 1
MAX_NUM_DESIGNS = 64
MAX_HOTSPOTS = 64
MIN_NEGATIVE_WEIGHT = 0.0
MAX_NEGATIVE_WEIGHT = 5.0
DEFAULT_NEGATIVE_WEIGHT = 0.75
DEFAULT_COUNTER_CONTACT_CLIP_MAX = 10.0
MAX_STRUCTURE_BYTES = 50 * 1024 * 1024  # 50 MiB hard download cap

_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9]{1,4}$")
_ICODE_RE = re.compile(r"^[A-Za-z]$")
_IDENTITY_KEY_RE = re.compile(r"^(?P<resseq>-?\d+)(?P<icode>[A-Za-z])?$")

_REQUIRED_ATOM_SITE_FIELDS = (
    "label_atom_id",
    "label_comp_id",
    "label_asym_id",
    "label_seq_id",
    "auth_asym_id",
    "auth_seq_id",
)

_AA3TO1: dict[str, str] = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}
_AA1TO3: dict[str, str] = {v: k for k, v in _AA3TO1.items() if k != "MSE"}
_TOKENS = "ARNDCQEGHILKMFPSTWYV"
_CYS_INDEX = _TOKENS.index("C")


# ===========================================================================
# Data structures
# ===========================================================================


@dataclasses.dataclass(frozen=True)
class ResidueInfo:
    """One polymer residue parsed from a PDB or mmCIF structure."""

    chain: str
    author_resseq: int
    icode: str
    resname_3: str
    resname_1: str
    seq_index_0based: int


@dataclasses.dataclass(frozen=True)
class HotspotSpec:
    """One parsed hotspot request prior to structure verification."""

    author_resseq: int
    chain: str | None = None
    expected_resname_1: str | None = None
    icode: str = ""
    raw: str = ""


@dataclasses.dataclass(frozen=True)
class ResolvedHotspot:
    """A hotspot verified against the uploaded target/counter-target structure."""

    chain: str
    author_resseq: int
    icode: str
    resname_3: str
    resname_1: str
    target_seq_idx_0based: int

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


# ===========================================================================
# Result writer, fail-fast, and raw work-tree archiving
# ===========================================================================


def _write_result(payload: dict[str, Any]) -> None:
    try:
        with open(SMOKE_RESULTS_PATH, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str, allow_nan=False)
    except (OSError, ValueError) as exc:
        logger.error("Could not write %s: %s", SMOKE_RESULTS_PATH, exc)


_URL_PATH_TOKEN_RE = re.compile(
    r"(/(?:webhooks/modal|api/upload-urls)/[^/\s]+/)([^/?#\s\"'<>)]+)"
)
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@\"'<>]+@")
_SECRET_QUERY_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://[^\s?#\"'<>]+)\?[^\s\"'<>]+"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_MAX_FAIL_DETAIL_LEN = 2000


def _redact_text(text: Any) -> str:
    """Strip callback path tokens, URL userinfo/query strings, and Bearer secrets."""
    raw = "" if text is None else str(text)
    redacted = _URL_PATH_TOKEN_RE.sub(r"\1***", raw)
    redacted = _URL_USERINFO_RE.sub(r"\1***@", redacted)
    redacted = _SECRET_QUERY_RE.sub(r"\1?<redacted>", redacted)
    redacted = _BEARER_RE.sub("Bearer <redacted>", redacted)
    job_tok = os.environ.get("JOB_TOKEN", "").strip()
    if len(job_tok) >= 8 and job_tok in redacted:
        redacted = redacted.replace(job_tok, "***")
    return redacted


def _fail(
    bucket: str,
    check: str,
    detail: Any,
    runtime_seconds: int | None = None,
) -> None:
    safe_detail = _redact_text(detail)[:_MAX_FAIL_DETAIL_LEN]
    logger.error("pipeline FAILED at %s/%s: %s", bucket, check, safe_detail)
    payload: dict[str, Any] = {
        "status": "FAILED",
        "error": {"bucket": bucket, "check": check, "detail": safe_detail},
        "tier": os.environ.get("JOB_TIER", ""),
        "provider_job_id": os.environ.get("JOB_ID", ""),
    }
    if runtime_seconds is not None:
        payload["runtime_seconds"] = runtime_seconds
    _write_result(payload)
    sys.exit(1)


def _ship_raw(work_dir: Path, dest: str | None = None) -> None:
    """Tar the COMPLETE work tree atomically to ``dest`` before teardown.

    Writes into a sibling temporary file and atomically ``os.replace``s into
    ``dest`` so a mid-tar ``SIGKILL`` never leaves a truncated file at ``dest``
    that would block ``modal_app._fallback_tar_work_dir()``. Unconditional,
    best-effort, never raises, always returns ``None``.
    """
    dst: str | None = None
    tmp_dst: str | None = None
    try:
        if dest is None:
            dest = RAW_ARCHIVE_PATH
        src = os.path.abspath(str(work_dir))
        if not os.path.isdir(src):
            logger.warning("[raw] no work dir to archive: %s", src)
            return
        dst = os.path.abspath(dest)
        if dst == src or dst.startswith(src + os.sep):
            logger.warning(
                "[raw] refusing to archive: dest %s is inside work_dir %s",
                dst,
                src,
            )
            return
        if os.path.isdir(dst):
            raise IsADirectoryError(f"Archive destination is a directory: {dst}")
        tmp_dst = f"{dst}.{os.getpid()}.tmp"
        with tarfile.open(tmp_dst, "w:gz") as tf:
            tf.add(src, arcname=os.path.basename(src.rstrip(os.sep)) or "work")
        os.replace(tmp_dst, dst)
        tmp_dst = None
        logger.info(
            "[raw] archived %s -> %s (%.2f MB)",
            src,
            dst,
            os.path.getsize(dst) / 1e6,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[raw] capture failed (non-fatal): %s: %s", type(exc).__name__, exc
        )
        for p in (tmp_dst, dst):
            try:
                if p is not None and os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass


# ===========================================================================
# Heartbeat + upload helpers
# ===========================================================================


def _heartbeat_url(webhook_url: str) -> str:
    parsed = urlparse(webhook_url)
    return urlunparse(
        parsed._replace(path="/webhooks/heartbeat", params="", query="", fragment="")
    )


def send_heartbeat(
    webhook_url: str,
    job_id: str,
    stage: str,
    designs_completed: int = 0,
    designs_total: int = 0,
    new_candidate: dict[str, Any] | None = None,
    job_token: str | None = None,
) -> None:
    if not webhook_url:
        return
    body: dict[str, Any] = {
        "job_id": job_id,
        "stage": stage,
        "designs_completed": int(designs_completed),
        "designs_total": int(designs_total),
    }
    if isinstance(new_candidate, dict):
        body["new_candidate"] = new_candidate
        body["job_token"] = (
            job_token if job_token is not None else os.environ.get("JOB_TOKEN", "")
        )
    try:
        resp = requests.post(_heartbeat_url(webhook_url), json=body, timeout=10)
        logger.debug("Heartbeat sent: %s (HTTP %d)", stage, resp.status_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Heartbeat failed (%s): %s", stage, type(exc).__name__)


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
        raise RuntimeError(f"upload_urls request failed: HTTP {resp.status_code}")
    return resp.json()["urls"]


def upload_file(url: str, data: bytes, content_type: str) -> None:
    resp = requests.put(
        url, data=data, headers={"Content-Type": content_type}, timeout=120
    )
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"upload failed: HTTP {resp.status_code}")


# ===========================================================================
# Pure-Python PDB / mmCIF chain residue extraction (offline-testable)
# ===========================================================================


def _cif_opt(value: str) -> str:
    """mmCIF null or whitespace-only tokens (``.``, ``?``, ``' '``) as empty string."""
    v = value.strip()
    return "" if v in ("", ".", "?") else v


def _tokenize_cif_line(line: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i].isspace():
            i += 1
            continue
        if line[i] == "#":
            break
        if line[i] in "'\"":
            quote = line[i]
            i += 1
            start = i
            closed = False
            while i < n:
                if line[i] == quote and (i + 1 >= n or line[i + 1].isspace()):
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError(f"Unclosed quoted string in mmCIF line: {line!r}")
            tokens.append(line[start:i])
            i += 1
            continue
        start = i
        while i < n and not line[i].isspace():
            i += 1
        tokens.append(line[start:i])
    return tokens


def _extract_residues_from_pdb(text: str, chain_id: str) -> list[ResidueInfo]:
    """Extract ordered polymer residues for ``chain_id`` from PDB text.

    Preserves exact author residue numbering (``resseq``, ``icode``) and never
    renumbers or silently offsets. Refuses multi-model PDB files and truncated
    coordinate records (``len < 54``). Uses a two-pass check on ``HETATM``
    residues before ``TER`` so covalently modified polymer amino acids (having
    backbone ``N``, ``CA``, ``C``) are recognized rather than silently dropped
    (which would shift downstream 0-based hotspot indices), while free ligands
    after ``TER`` and metal ions (such as calcium ``HETATM ... CA ... CA``) are
    ignored.
    """
    lines = text.splitlines()

    # Pass 1: refuse multi-model files and collect per-residue backbone atom
    # presence on the target chain before its TER record.
    model_count = 0
    saw_endmdl = False
    chain_terminated = False
    hetatm_backbone_atoms: dict[tuple[int, str], set[str]] = {}
    atom_ca_altlocs: dict[tuple[int, str], list[tuple[str, str, str]]] = {}
    order: list[tuple[int, str]] = []
    seen_order: set[tuple[int, str]] = set()

    for lineno, line in enumerate(lines, 1):
        rec = line[:6]
        if rec == "MODEL ":
            model_count += 1
            if model_count > 1:
                raise ValueError(
                    "PDB contains multiple MODEL records; upload a single model"
                )
            continue
        if rec == "ENDMDL":
            saw_endmdl = True
            continue
        if rec == "TER   " or line.strip() == "TER":
            if len(line) >= 22:
                ter_ch = line[21:22].strip()
                if ter_ch == chain_id or (not ter_ch and seen_order):
                    chain_terminated = True
            elif seen_order:
                chain_terminated = True
            continue
        if rec not in ("ATOM  ", "HETATM"):
            continue
        if saw_endmdl:
            raise ValueError(
                "PDB contains coordinate records after ENDMDL (multi-model); "
                "upload a single model"
            )
        if len(line) < 54:
            if len(line) >= 22 and line[21:22].strip() == chain_id:
                raise ValueError(
                    f"Truncated PDB coordinate record at line {lineno} "
                    f"(length {len(line)} < 54)"
                )
            continue

        ch = line[21:22].strip()
        if ch != chain_id:
            continue
        if rec == "ATOM  ":
            # Resume polymer state if a chain-break TER separated two segments of the same chain.
            chain_terminated = False
        elif chain_terminated and rec == "HETATM":
            # Free ligands/waters/ions after TER on the same chain ID are not polymer.
            continue

        resseq_str = line[22:26].strip()
        icode = line[26:27].strip().upper()
        try:
            resseq = int(resseq_str)
        except ValueError as exc:
            raise ValueError(
                f"Non-integer PDB residue number {resseq_str!r} in chain {chain_id}"
            ) from exc

        key = (resseq, icode)
        atom_name = line[12:16].strip()
        altloc = line[16:17].strip().upper()
        resname = line[17:20].strip().upper()

        if rec == "HETATM":
            if atom_name in ("N", "CA", "C"):
                hetatm_backbone_atoms.setdefault(key, set()).add(atom_name)
        if atom_name == "CA":
            atom_ca_altlocs.setdefault(key, []).append((altloc, rec, resname))
            if key not in seen_order:
                seen_order.add(key)
                order.append(key)

    residues: list[ResidueInfo] = []
    for key in order:
        candidates = atom_ca_altlocs.get(key, [])
        if not candidates:
            continue
        # Deterministic altLoc selection: prefer blank, then "A", else first seen.
        chosen = None
        for pref in ("", "A"):
            for cand in candidates:
                if cand[0] == pref:
                    chosen = cand
                    break
            if chosen is not None:
                break
        if chosen is None:
            chosen = candidates[0]

        _altloc, rec, resname = chosen
        if rec == "HETATM":
            # Require full N/CA/C peptide backbone for HETATM polymer residues so
            # calcium ions ("CA") and non-peptide ligands are ignored while
            # modified amino acids (MSE, SEP, TPO, PTR, CSO, etc.) are kept.
            if not ({"N", "CA", "C"} <= hetatm_backbone_atoms.get(key, set())):
                continue

        aa1 = _AA3TO1.get(resname, "X")
        residues.append(
            ResidueInfo(
                chain=chain_id,
                author_resseq=key[0],
                icode=key[1],
                resname_3=resname,
                resname_1=aa1,
                seq_index_0based=len(residues),
            )
        )
    return residues


def _extract_residues_from_cif(text: str, chain_id: str) -> list[ResidueInfo]:
    """Extract ordered polymer residues for ``chain_id`` from mmCIF text.

    Mirrors ``tools/rfd4/run_pipeline.py::read_atom_site`` trust-boundary
    guards: skips semicolon multiline text fields before ``_atom_site``,
    refuses semicolon fields inside ``_atom_site``, refuses mixed-category
    loops, enforces required columns, refuses multi-model files, handles
    ``"."`` / ``"?"`` null tokens, refuses multiple ``label_asym_id`` polymer
    subchains under one ``auth_asym_id``, and selects ``label_alt_id``
    deterministically.
    """
    lines = text.splitlines()
    i = 0
    rows: list[dict[str, str]] = []
    while i < len(lines):
        # Skip multiline semicolon text fields before _atom_site so a line
        # reading "loop_" inside a text block cannot confuse the scanner.
        if lines[i].startswith(";"):
            i += 1
            while i < len(lines) and not lines[i].startswith(";"):
                i += 1
            i += 1
            continue
        if lines[i].strip().lower() != "loop_":
            i += 1
            continue
        tags: list[str] = []
        j = i + 1
        while j < len(lines) and lines[j].strip().startswith("_"):
            tags.append(lines[j].strip().split()[0])
            j += 1
        if not any(t.startswith("_atom_site.") for t in tags):
            i = j
            continue
        if not all(t.startswith("_atom_site.") for t in tags):
            raise ValueError("mmCIF loop_ mixes _atom_site with another category")
        fields = [t.split(".", 1)[1] for t in tags]
        missing = [f for f in _REQUIRED_ATOM_SITE_FIELDS if f not in fields]
        if missing:
            raise ValueError(f"_atom_site is missing required columns: {missing}")

        tokens: list[str] = []
        while j < len(lines):
            if lines[j].startswith(";"):
                raise ValueError("Semicolon text field inside _atom_site is not supported")
            s = lines[j].strip()
            if not s or s.startswith("#"):
                j += 1
                continue
            low = s.lower()
            if s.startswith("_") or low == "loop_" or low.startswith("data_"):
                break
            tokens.extend(_tokenize_cif_line(lines[j]))
            j += 1
        if not tokens or len(tokens) % len(fields) != 0:
            raise ValueError(
                f"Malformed _atom_site loop: {len(tokens)} values for {len(fields)} columns"
            )
        rows = [
            dict(zip(fields, tokens[k : k + len(fields)]))
            for k in range(0, len(tokens), len(fields))
        ]
        if rows and "pdbx_PDB_model_num" in fields:
            models = {
                _cif_opt(r["pdbx_PDB_model_num"]) or "1" for r in rows
            }
            if len(models) > 1:
                raise ValueError(
                    f"mmCIF structure has {len(models)} models; upload a single model"
                )
        break

    if not rows:
        raise ValueError("No _atom_site loop found in mmCIF structure")

    chain_rows = [
        row
        for row in rows
        if (_cif_opt(row["auth_asym_id"]) or _cif_opt(row["label_asym_id"])) == chain_id
    ]
    # Standard RCSB mmCIFs populate label_seq_id on polymer rows and leave it
    # null ('.'/'?') on non-polymer HETATM ligands (including free amino acids
    # like buffer ARG/HIS/GLY sharing auth_asym_id). Only enable the
    # label_seq_id=='' fallback when the entire chain has no label_seq_id at all
    # (e.g., entity-less Gemmi-written mmCIFs).
    has_label_seq = any(_cif_opt(row["label_seq_id"]) for row in chain_rows)

    backbone_atoms: dict[tuple[int, str], set[str]] = {}
    ca_altlocs: dict[tuple[int, str], list[tuple[str, str, str, str, str]]] = {}
    key_label_seq: dict[tuple[int, str], str] = {}
    order: list[tuple[int, str]] = []
    seen_order: set[tuple[int, str]] = set()

    for row in chain_rows:
        label_seq = _cif_opt(row["label_seq_id"])
        if has_label_seq and not label_seq:
            continue
        raw_group_pdb = _cif_opt(row.get("group_PDB", "")).upper()
        raw_auth = _cif_opt(row["auth_seq_id"]) or label_seq
        if not raw_auth:
            continue
        try:
            resseq = int(raw_auth)
        except ValueError as exc:
            raise ValueError(
                f"Non-integer mmCIF auth_seq_id {raw_auth!r} in chain {chain_id}"
            ) from exc
        icode = _cif_opt(row.get("pdbx_PDB_ins_code", "")).upper()
        key = (resseq, icode)
        atom_name = row["label_atom_id"].strip()

        if not has_label_seq and atom_name in ("N", "CA", "C"):
            backbone_atoms.setdefault(key, set()).add(atom_name)
        if atom_name != "CA":
            continue
        if not has_label_seq and raw_group_pdb not in ("", "ATOM", "HETATM"):
            continue

        label_asym = _cif_opt(row["label_asym_id"])
        if label_seq:
            prev_ls = key_label_seq.get(key)
            if prev_ls is not None and prev_ls != label_seq:
                raise ValueError(
                    f"Duplicate mmCIF author residue {chain_id}:{resseq}{icode} "
                    f"maps to distinct label_seq_id values ({prev_ls!r} vs {label_seq!r})"
                )
            key_label_seq[key] = label_seq

        altloc = _cif_opt(row.get("label_alt_id", "")).upper()
        resname = row["label_comp_id"].strip().upper()
        ca_altlocs.setdefault(key, []).append(
            (altloc, label_seq, raw_group_pdb, label_asym, resname)
        )
        if key not in seen_order:
            seen_order.add(key)
            order.append(key)

    matched_label_asyms: set[str] = set()
    residues: list[ResidueInfo] = []
    for key in order:
        candidates = ca_altlocs[key]
        chosen = None
        for pref in ("", "A"):
            for cand in candidates:
                if cand[0] == pref:
                    chosen = cand
                    break
            if chosen is not None:
                break
        if chosen is None:
            chosen = candidates[0]
        _altloc, _label_seq, raw_group_pdb, label_asym, resname = chosen
        # In entity-less mmCIFs (no label_seq_id), require full N/CA/C peptide
        # backbone whenever group_PDB is absent or HETATM so calcium ions ("CA")
        # and non-peptide ligands are excluded even if group_PDB was omitted.
        if not has_label_seq and raw_group_pdb != "ATOM":
            if not ({"N", "CA", "C"} <= backbone_atoms.get(key, set())):
                continue
        if label_asym:
            matched_label_asyms.add(label_asym)
        aa1 = _AA3TO1.get(resname, "X")
        residues.append(
            ResidueInfo(
                chain=chain_id,
                author_resseq=key[0],
                icode=key[1],
                resname_3=resname,
                resname_1=aa1,
                seq_index_0based=len(residues),
            )
        )

    if len(matched_label_asyms) > 1:
        raise ValueError(
            f"Chain {chain_id!r} maps to multiple polymer label_asym_id subchains "
            f"({sorted(matched_label_asyms)}); upload a clean single-chain target"
        )
    return residues


def extract_chain_residues(structure_path: Path, chain_id: str) -> list[ResidueInfo]:
    """Read a PDB or mmCIF file and return ordered polymer residues for ``chain_id``."""
    text = structure_path.read_text(encoding="utf-8", errors="replace")
    is_cif = "_atom_site." in text or any(
        line.lstrip().lower().startswith("data_") for line in text.splitlines()[:40]
    )
    residues = (
        _extract_residues_from_cif(text, chain_id)
        if is_cif
        else _extract_residues_from_pdb(text, chain_id)
    )
    if not residues:
        raise ValueError(
            f"Chain {chain_id!r} not found or contains no polymer CA residues in "
            f"{structure_path.name}"
        )
    return residues


# ===========================================================================
# Hotspot parsing + residue-identity verification (never silently offsets)
# ===========================================================================


def _normalize_resname_to_1(resname: str) -> str:
    r = resname.strip().upper()
    if len(r) == 1 and r in _TOKENS:
        return r
    if len(r) == 3 and r in _AA3TO1:
        return _AA3TO1[r]
    raise ValueError(f"Unknown amino acid residue identity: {resname!r}")


def _validate_chain_id(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a string, got {type(raw).__name__}")
    ch = raw.strip()
    if not ch or not _CHAIN_ID_RE.fullmatch(ch):
        raise ValueError(
            f"{field_name} must be 1-4 alphanumeric characters, got {raw!r}"
        )
    return ch


def _normalize_icode(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"Insertion code must be a string or None, got {raw!r}")
    ic = raw.strip().upper()
    if ic and not _ICODE_RE.fullmatch(ic):
        raise ValueError(f"Invalid insertion code: {raw!r}")
    return ic


def parse_hotspot_specs(raw_hotspots: Any) -> list[HotspotSpec]:
    """Parse ``hotspot_residues`` into structured ``HotspotSpec`` objects.

    Accepted input forms:
    - ``None`` or empty list/string -> ``[]``
    - List of ints: ``[54, 57, 58]``
    - Comma/whitespace-separated string or list of strings:
      - Bare author residue (with optional insertion code): ``"54"``, ``"52A"``, ``"-5"``
      - Chain-qualified (1 ASCII letter, no colon): ``"A54"``, ``"A52A"``
      - Explicit colon chain-qualified (1-4 char chain, optional 1- or 3-letter AA):
        ``"A:54"``, ``"1:54"``, ``"A:L54"``, ``"A:LEU54"``, ``"A:52A"``, ``"A:L52A"``
      - 3-letter AA without colon: ``"LEU54"``, ``"ALEU54"`` (chain A + LEU54)
    - List of dicts: ``[{"resseq": 54, "chain": "A", "resname": "LEU", "icode": ""}]``

    Note: bare 1-letter prefixes without a colon (e.g. ``"A54"``, ``"L58"``) are
    ALWAYS parsed as ``chain + resseq`` (standard PDB hotspot syntax) to prevent
    ambiguity between single-letter chain IDs and 1-letter amino acid codes. For
    residue-identity verification, use ``"A:L54"``, ``"LEU54"``, ``"A:LEU54"``,
    dict ``{"resseq": 54, "resname": "L"}``, or ``hotspot_identities``.
    """
    if raw_hotspots is None:
        return []
    if isinstance(raw_hotspots, str):
        stripped = raw_hotspots.strip()
        if not stripped:
            return []
        items: list[Any] = [tok for tok in re.split(r"[,\s]+", stripped) if tok]
    elif isinstance(raw_hotspots, (list, tuple)):
        items = list(raw_hotspots)
    else:
        raise ValueError(
            f"hotspot_residues must be a list or comma-separated string, "
            f"got {type(raw_hotspots).__name__}"
        )

    if len(items) > MAX_HOTSPOTS:
        raise ValueError(
            f"Too many hotspot_residues ({len(items)} > max {MAX_HOTSPOTS})"
        )

    specs: list[HotspotSpec] = []
    for item in items:
        if isinstance(item, bool):
            raise ValueError(f"Invalid hotspot entry (bool): {item!r}")
        if isinstance(item, int):
            specs.append(HotspotSpec(author_resseq=item, raw=str(item)))
            continue
        if isinstance(item, dict):
            if "resseq" not in item:
                raise ValueError(f"Hotspot dict missing 'resseq': {item!r}")
            resseq_val = item["resseq"]
            if isinstance(resseq_val, bool) or not isinstance(resseq_val, int):
                raise ValueError(f"Hotspot dict 'resseq' must be int: {item!r}")
            ch = (
                _validate_chain_id(item["chain"], "hotspot.chain")
                if item.get("chain") is not None
                else None
            )
            exp_aa = (
                _normalize_resname_to_1(str(item["resname"]))
                if item.get("resname") is not None
                else None
            )
            icode = _normalize_icode(item.get("icode"))
            specs.append(
                HotspotSpec(
                    author_resseq=resseq_val,
                    chain=ch,
                    expected_resname_1=exp_aa,
                    icode=icode,
                    raw=json.dumps(item, sort_keys=True),
                )
            )
            continue
        if isinstance(item, str):
            tok = item.strip()
            if not tok:
                continue

            # 1. Bare integer residue with optional insertion code ("54", "52A", "-5", "-5A").
            m_bare = re.fullmatch(r"(?P<resseq>-?\d+)(?P<icode>[A-Za-z])?", tok)
            if m_bare:
                specs.append(
                    HotspotSpec(
                        author_resseq=int(m_bare.group("resseq")),
                        chain=None,
                        expected_resname_1=None,
                        icode=(m_bare.group("icode") or "").upper(),
                        raw=tok,
                    )
                )
                continue

            # 2. Explicit colon syntax: "<chain>:[<res3>|<res1>]<resseq>[<icode>]".
            if ":" in tok:
                chain_part, rest = tok.split(":", 1)
                chain_id = _validate_chain_id(chain_part, "hotspot chain")
                rest = rest.strip()
                m = re.fullmatch(
                    r"(?:(?P<res3>[A-Za-z]{3})|(?P<res1>[A-Za-z]))?(?P<resseq>-?\d+)(?P<icode>[A-Za-z])?",
                    rest,
                )
                if not m:
                    raise ValueError(f"Unparseable hotspot token: {tok!r}")
                exp_aa = None
                if m.group("res3"):
                    exp_aa = _normalize_resname_to_1(m.group("res3"))
                elif m.group("res1"):
                    exp_aa = _normalize_resname_to_1(m.group("res1"))
                specs.append(
                    HotspotSpec(
                        author_resseq=int(m.group("resseq")),
                        chain=chain_id,
                        expected_resname_1=exp_aa,
                        icode=(m.group("icode") or "").upper(),
                        raw=tok,
                    )
                )
                continue

            # 3. No colon: 1 ASCII letter chain + 3-letter AA + resseq + opt icode ("ALEU54").
            m_ch_res3 = re.fullmatch(
                r"(?P<chain>[A-Za-z])(?P<res3>[A-Za-z]{3})(?P<resseq>-?\d+)(?P<icode>[A-Za-z])?",
                tok,
            )
            if m_ch_res3 and m_ch_res3.group("res3").upper() in _AA3TO1:
                specs.append(
                    HotspotSpec(
                        author_resseq=int(m_ch_res3.group("resseq")),
                        chain=m_ch_res3.group("chain"),
                        expected_resname_1=_normalize_resname_to_1(m_ch_res3.group("res3")),
                        icode=(m_ch_res3.group("icode") or "").upper(),
                        raw=tok,
                    )
                )
                continue

            # 4. No colon: 3-letter AA + resseq + opt icode ("LEU54", "TYR52A").
            m_res3 = re.fullmatch(
                r"(?P<res3>[A-Za-z]{3})(?P<resseq>-?\d+)(?P<icode>[A-Za-z])?",
                tok,
            )
            if m_res3 and m_res3.group("res3").upper() in _AA3TO1:
                specs.append(
                    HotspotSpec(
                        author_resseq=int(m_res3.group("resseq")),
                        chain=None,
                        expected_resname_1=_normalize_resname_to_1(m_res3.group("res3")),
                        icode=(m_res3.group("icode") or "").upper(),
                        raw=tok,
                    )
                )
                continue

            # 5. No colon: 1 ASCII letter chain + resseq + opt icode ("A54", "A52A").
            # Digits are intentionally excluded here so "5-10" or "52A" can never
            # be misinterpreted as chain "5" (use "5:54" for numeric chain IDs).
            m_ch = re.fullmatch(
                r"(?P<chain>[A-Za-z])(?P<resseq>-?\d+)(?P<icode>[A-Za-z])?",
                tok,
            )
            if m_ch:
                specs.append(
                    HotspotSpec(
                        author_resseq=int(m_ch.group("resseq")),
                        chain=m_ch.group("chain"),
                        expected_resname_1=None,
                        icode=(m_ch.group("icode") or "").upper(),
                        raw=tok,
                    )
                )
                continue

            raise ValueError(f"Unparseable hotspot token: {tok!r}")

        raise ValueError(
            f"Unsupported hotspot entry type {type(item).__name__}: {item!r}"
        )

    return specs


def _parse_identity_key(raw_key: Any) -> tuple[int, str]:
    if isinstance(raw_key, bool):
        raise ValueError(f"Invalid hotspot_identities key (bool): {raw_key!r}")
    if isinstance(raw_key, int):
        return (raw_key, "")
    if isinstance(raw_key, str):
        m = _IDENTITY_KEY_RE.fullmatch(raw_key.strip())
        if m:
            return (int(m.group("resseq")), (m.group("icode") or "").upper())
    raise ValueError(
        f"Invalid hotspot_identities key {raw_key!r}; expected int or '<resseq>[<icode>]'"
    )


def resolve_and_verify_hotspots(
    specs: list[HotspotSpec],
    target_chain: str,
    chain_residues: list[ResidueInfo],
    expected_identities: dict[int | str, str] | None = None,
) -> list[ResolvedHotspot]:
    """Verify every hotspot against the structure's author numbering & residue identity.

    NEVER silently offsets ``author_resseq`` (e.g., never assumes ``index = resseq - 1``).
    Instead maps each author ``(resseq, icode)`` directly to the residue's actual
    0-based index in ``chain_residues`` (which is what Mosaic's
    ``sp.BinderTargetContact(epitope_idx=...)`` consumes).

    Raises ``ValueError`` on:
    - Chain qualifier mismatch against ``target_chain``
    - Missing author residue number in ``chain_residues``
    - Residue identity mismatch (from inline spec like ``A:L54`` / ``LEU54`` or
      from ``expected_identities`` mapping, keyed by ``(resseq, icode)``)
    - Duplicate resolved hotspot positions
    """
    if not chain_residues:
        raise ValueError(f"No residues provided for chain {target_chain!r}")

    by_key: dict[tuple[int, str], ResidueInfo] = {
        (r.author_resseq, r.icode): r for r in chain_residues
    }
    norm_identities: dict[tuple[int, str], str] = {}
    if expected_identities:
        for k, v in expected_identities.items():
            parsed_k = _parse_identity_key(k)
            aa = _normalize_resname_to_1(str(v))
            if parsed_k in norm_identities:
                raise ValueError(
                    f"Duplicate hotspot_identities key for residue "
                    f"{parsed_k[0]}{parsed_k[1]} (normalized from {k!r})"
                )
            norm_identities[parsed_k] = aa

    avail_nums = [r.author_resseq for r in chain_residues]
    avail_range = f"{min(avail_nums)}..{max(avail_nums)} ({len(chain_residues)} residues)"

    resolved: list[ResolvedHotspot] = []
    seen_indices: set[int] = set()

    for spec in specs:
        if spec.chain is not None and spec.chain != target_chain:
            raise ValueError(
                f"Hotspot {spec.raw!r} specifies chain {spec.chain!r}, "
                f"which does not match target_chain {target_chain!r}"
            )
        key = (spec.author_resseq, spec.icode)
        if key not in by_key:
            raise ValueError(
                f"Hotspot {spec.raw!r} (author residue {spec.author_resseq}{spec.icode}) "
                f"not found on chain {target_chain!r} (available author range: {avail_range}). "
                "Refusing to silently offset numbering."
            )
        res = by_key[key]

        exp_aa = spec.expected_resname_1
        if key in norm_identities:
            dict_aa = norm_identities[key]
            if exp_aa is not None and exp_aa != dict_aa:
                raise ValueError(
                    f"Conflicting expected identities for residue "
                    f"{spec.author_resseq}{spec.icode}: "
                    f"spec={exp_aa!r} vs hotspot_identities={dict_aa!r}"
                )
            exp_aa = dict_aa

        if exp_aa is not None and res.resname_1 != exp_aa:
            raise ValueError(
                f"Hotspot residue identity mismatch at {target_chain}:{spec.author_resseq}{spec.icode}: "
                f"expected {exp_aa} ({_AA1TO3.get(exp_aa, exp_aa)}), "
                f"but structure has {res.resname_1} ({res.resname_3}). "
                "Check PDB numbering offset before running."
            )

        if res.seq_index_0based in seen_indices:
            raise ValueError(
                f"Duplicate hotspot residue {target_chain}:{spec.author_resseq}{spec.icode}"
            )
        seen_indices.add(res.seq_index_0based)
        resolved.append(
            ResolvedHotspot(
                chain=res.chain,
                author_resseq=res.author_resseq,
                icode=res.icode,
                resname_3=res.resname_3,
                resname_1=res.resname_1,
                target_seq_idx_0based=res.seq_index_0based,
            )
        )

    if norm_identities:
        resolved_keys = {(h.author_resseq, h.icode) for h in resolved}
        unmatched = sorted(set(norm_identities) - resolved_keys)
        if unmatched:
            formatted = ", ".join(f"{r}{ic}" for r, ic in unmatched)
            raise ValueError(
                f"hotspot_identities specifies residue(s) not present in hotspot_residues: "
                f"{formatted}"
            )

    return resolved


# ===========================================================================
# Payload validation & contrastive loss configuration assembly
# ===========================================================================


def _validate_http_url(url: str, field_name: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        scheme = parsed.scheme or "<missing>"
        raise ValueError(
            f"{field_name} must be an http:// or https:// URL with a host (got scheme {scheme!r})"
        )
    return url


def _resolve_url_field(
    payload: dict[str, Any],
    spec: dict[str, Any],
    params: dict[str, Any],
    key: str,
) -> str:
    """Resolve presigned URL trusting top-level hub-signed ``payload`` FIRST.

    Prevents user-controlled ``job_spec`` fields from overriding or blanking out
    a hub-signed presigned URL, while still supporting direct staging calls that
    pass URLs inside ``job_spec``.
    """
    for source in (payload, spec, params):
        raw = source.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        if raw is not None and not isinstance(raw, str):
            raise ValueError(f"{key} must be a URL string, got {type(raw).__name__}")
    return ""


def _parse_binder_length(raw: Any) -> tuple[int, int]:
    if isinstance(raw, bool):
        raise ValueError("binder_length must be an int or [min, max], not bool")
    if isinstance(raw, int):
        lo = hi = raw
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        if any(isinstance(v, bool) or not isinstance(v, int) for v in raw):
            raise ValueError(f"binder_length range entries must be ints, got {raw!r}")
        lo, hi = int(raw[0]), int(raw[1])
    else:
        raise ValueError(
            f"binder_length must be an int or [min, max] pair, got {raw!r}"
        )
    if lo < BINDER_LENGTH_MIN or hi > BINDER_LENGTH_MAX or lo > hi:
        raise ValueError(
            f"binder_length [{lo}, {hi}] out of bounds "
            f"[{BINDER_LENGTH_MIN}, {BINDER_LENGTH_MAX}] or min > max"
        )
    return (lo, hi)


def _require_explicit_int_seed(raw: Any) -> int:
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(
            f"seed must be an explicit integer (not None/bool/str/float), got {raw!r}"
        )
    if raw < 0 or raw > 2**31 - 1:
        raise ValueError(f"seed must be in [0, 2^31 - 1], got {raw}")
    return raw


def _float_val(val: Any, key: str, default: float, lo: float, hi: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{key} must be numeric, got {val!r}")
    f = float(val)
    if not math.isfinite(f) or f < lo or f > hi:
        raise ValueError(f"{key}={f} out of allowed range [{lo}, {hi}]")
    return f


def _int_val(val: Any, key: str, default: int, lo: int, hi: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{key} must be an integer, got {val!r}")
    if val < lo or val > hi:
        raise ValueError(f"{key}={val} out of allowed range [{lo}, {hi}]")
    return val


def validate_job_spec(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a Mosaic Modal payload / ``job_spec``.

    Supports both Mode A (single-target epitope-targeted minibinder
    hallucination) and Mode B (paralog-selective contrastive negative design).
    """
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")

    spec = payload.get("job_spec")
    if spec is None:
        spec = payload
    if not isinstance(spec, dict):
        raise ValueError("job_spec must be a JSON object")

    raw_params = spec.get("parameters")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        raise ValueError(
            f"job_spec.parameters must be a JSON object, got {type(raw_params).__name__}"
        )

    def _get(key: str, default: Any = None) -> Any:
        if key in spec and spec[key] is not None:
            return spec[key]
        if key in params and params[key] is not None:
            return params[key]
        if key in payload and payload[key] is not None:
            return payload[key]
        return default

    input_url = _resolve_url_field(payload, spec, params, "input_presigned_url")
    if not input_url:
        raise ValueError("input_presigned_url is required")
    _validate_http_url(input_url, "input_presigned_url")

    raw_target_chain = _get("target_chain", "A")
    target_chain = _validate_chain_id(raw_target_chain, "target_chain")

    hotspot_specs = parse_hotspot_specs(_get("hotspot_residues"))
    hotspot_identities = _get("hotspot_identities")
    if hotspot_identities is not None and not isinstance(hotspot_identities, dict):
        raise ValueError("hotspot_identities must be a dict mapping resseq -> AA")

    binder_len_range = _parse_binder_length(_get("binder_length", [60, 90]))
    num_designs = _int_val(
        _get("num_designs", 4), "num_designs", 4, MIN_NUM_DESIGNS, MAX_NUM_DESIGNS
    )
    seed = _require_explicit_int_seed(_get("seed"))

    no_cys_raw = _get("no_cys", True)
    if not isinstance(no_cys_raw, bool):
        raise ValueError(f"no_cys must be a boolean, got {no_cys_raw!r}")

    use_msa_raw = _get("use_msa", False)
    if not isinstance(use_msa_raw, bool):
        raise ValueError(f"use_msa must be a boolean, got {use_msa_raw!r}")

    use_mpnn_raw = _get("use_mpnn", True)
    if not isinstance(use_mpnn_raw, bool):
        raise ValueError(f"use_mpnn must be a boolean, got {use_mpnn_raw!r}")

    # Mode B: optional paralog counter-target contrastive negative design
    counter_url = _resolve_url_field(
        payload, spec, params, "counter_target_presigned_url"
    )
    mode = "contrastive" if counter_url else "single_target"
    if mode == "contrastive":
        _validate_http_url(counter_url, "counter_target_presigned_url")
        counter_chain = _validate_chain_id(
            _get("counter_target_chain", "A"), "counter_target_chain"
        )
        counter_hotspot_specs = parse_hotspot_specs(_get("counter_hotspot_residues"))
        counter_hotspot_identities = _get("counter_hotspot_identities")
        if counter_hotspot_identities is not None and not isinstance(
            counter_hotspot_identities, dict
        ):
            raise ValueError(
                "counter_hotspot_identities must be a dict mapping resseq -> AA"
            )
        negative_weight = _float_val(
            _get("negative_weight", DEFAULT_NEGATIVE_WEIGHT),
            "negative_weight",
            DEFAULT_NEGATIVE_WEIGHT,
            MIN_NEGATIVE_WEIGHT,
            MAX_NEGATIVE_WEIGHT,
        )
        if negative_weight <= 0.0:
            raise ValueError(
                f"negative_weight must be > 0 in contrastive mode, got {negative_weight}"
            )
    else:
        counter_chain = None
        counter_hotspot_specs = []
        counter_hotspot_identities = None
        negative_weight = None
        # Reject counter-target knobs supplied without a counter-target URL so
        # typos cannot silently downgrade a contrastive job to single-target.
        if _get("negative_weight") is not None:
            nw_check = _float_val(
                _get("negative_weight"),
                "negative_weight",
                0.0,
                0.0,
                MAX_NEGATIVE_WEIGHT,
            )
            if nw_check > 0.0:
                raise ValueError(
                    "negative_weight > 0 requires counter_target_presigned_url"
                )
        if _get("counter_hotspot_residues") not in (None, "", []):
            raise ValueError(
                "counter_hotspot_residues requires counter_target_presigned_url"
            )
        if _get("counter_target_chain") not in (None, ""):
            raise ValueError(
                "counter_target_chain requires counter_target_presigned_url"
            )
        if _get("counter_hotspot_identities") not in (None, {}):
            raise ValueError(
                "counter_hotspot_identities requires counter_target_presigned_url"
            )

    opt = {
        "n_steps": _int_val(_get("n_steps"), "n_steps", 75, 1, 500),
        "sharpen_steps": _int_val(_get("sharpen_steps"), "sharpen_steps", 50, 0, 500),
        "stepsize": _float_val(_get("stepsize"), "stepsize", 0.1, 1e-4, 10.0),
        "sharpen_stepsize": _float_val(
            _get("sharpen_stepsize"), "sharpen_stepsize", 0.5, 1e-4, 10.0
        ),
        "sharpen_scale": _float_val(
            _get("sharpen_scale"), "sharpen_scale", 1.5, 1.0, 5.0
        ),
        "target_contact_weight": _float_val(
            _get("target_contact_weight"), "target_contact_weight", 2.0, 0.0, 20.0
        ),
        "within_binder_contact_weight": _float_val(
            _get("within_binder_contact_weight"),
            "within_binder_contact_weight",
            1.0,
            0.0,
            20.0,
        ),
        "iptm_weight": _float_val(_get("iptm_weight"), "iptm_weight", 1.0, 0.0, 20.0),
        "pae_weight": _float_val(_get("pae_weight"), "pae_weight", 0.05, 0.0, 10.0),
        "mpnn_weight": _float_val(_get("mpnn_weight"), "mpnn_weight", 5.0, 0.0, 50.0),
        "mpnn_temp": _float_val(_get("mpnn_temp"), "mpnn_temp", 0.01, 1e-4, 2.0),
        "counter_contact_weight": _float_val(
            _get("counter_contact_weight"), "counter_contact_weight", 2.0, 0.0, 20.0
        ),
        "counter_contact_clip_max": _float_val(
            _get("counter_contact_clip_max"),
            "counter_contact_clip_max",
            DEFAULT_COUNTER_CONTACT_CLIP_MAX,
            0.5,
            50.0,
        ),
        "counter_iptm_weight": _float_val(
            _get("counter_iptm_weight"), "counter_iptm_weight", 1.0, 0.0, 20.0
        ),
        "counter_pae_weight": _float_val(
            _get("counter_pae_weight"), "counter_pae_weight", 0.05, 0.0, 10.0
        ),
    }

    has_on_target = any(
        (
            opt["target_contact_weight"] > 0,
            opt["within_binder_contact_weight"] > 0,
            opt["iptm_weight"] > 0,
            opt["pae_weight"] > 0,
            use_mpnn_raw and opt["mpnn_weight"] > 0,
        )
    )
    if not has_on_target:
        raise ValueError(
            "At least one on-target loss term weight must be > 0"
        )

    if mode == "contrastive":
        has_off_target = any(
            (
                opt["counter_contact_weight"] > 0,
                opt["counter_iptm_weight"] > 0,
                opt["counter_pae_weight"] > 0,
            )
        )
        if not has_off_target:
            raise ValueError(
                "Contrastive mode requires at least one counter-target loss weight > 0"
            )

    return {
        "mode": mode,
        "input_presigned_url": input_url,
        "target_chain": target_chain,
        "hotspot_specs": hotspot_specs,
        "hotspot_identities": hotspot_identities,
        "binder_length_min": binder_len_range[0],
        "binder_length_max": binder_len_range[1],
        "num_designs": num_designs,
        "seed": seed,
        "no_cys": no_cys_raw,
        "use_msa": use_msa_raw,
        "use_mpnn": use_mpnn_raw,
        "counter_target_presigned_url": counter_url or None,
        "counter_target_chain": counter_chain,
        "counter_hotspot_specs": counter_hotspot_specs,
        "counter_hotspot_identities": counter_hotspot_identities,
        "negative_weight": negative_weight,
        "optimization": opt,
    }


def build_loss_plan(
    config: dict[str, Any],
    target_hotspots: list[ResolvedHotspot],
    counter_hotspots: list[ResolvedHotspot] | None = None,
) -> dict[str, Any]:
    """Assemble the deterministic, inspectable Mosaic differentiable loss plan.

    In Mode A (``single_target``):
        L_total(x) = L_on_target(x)

    In Mode B (``contrastive``):
        L_total(x) = L_on_target(x) - negative_weight * L_off_target_binding(x)

    Sign convention (verified against ``escalante-bio/mosaic@42724be``):
    - ``BinderTargetContact`` returns ``-average_log_prob >= 0`` (near 0 when
      bound, large positive when unbound). Because it has no upper bound, the
      off-target copy is wrapped in ``ClippedLoss(l=0.0, u=counter_contact_clip_max)``
      so subtracting it cannot diverge to ``-inf`` and overwhelm on-target terms.
    - ``IPTMLoss`` returns ``-ipTM in [-1, 0]`` (more negative when bound).
    - ``BinderTargetPAE`` returns ``+PAE in [0.25, 31.75]`` (smaller when bound).

    Therefore subtracting ``negative_weight * L_off_target_binding`` actively
    drives down off-target contacts and off-target ipTM while rewarding higher
    off-target PAE in the exact same JAX gradient step.
    """
    opt = config["optimization"]
    target_epitope_idx = (
        [h.target_seq_idx_0based for h in target_hotspots] if target_hotspots else None
    )

    on_target_terms: list[dict[str, Any]] = []
    if opt["target_contact_weight"] > 0:
        on_target_terms.append(
            {
                "term": "BinderTargetContact",
                "weight": opt["target_contact_weight"],
                "epitope_idx": target_epitope_idx,
            }
        )
    if opt["within_binder_contact_weight"] > 0:
        on_target_terms.append(
            {
                "term": "WithinBinderContact",
                "weight": opt["within_binder_contact_weight"],
            }
        )
    if opt["iptm_weight"] > 0:
        on_target_terms.append(
            {"term": "IPTMLoss", "weight": opt["iptm_weight"]}
        )
    if opt["pae_weight"] > 0:
        on_target_terms.append(
            {"term": "BinderTargetPAE", "weight": opt["pae_weight"]}
        )
    if config["use_mpnn"] and opt["mpnn_weight"] > 0:
        on_target_terms.append(
            {
                "term": "InverseFoldingSequenceRecovery",
                "model": "SolubleMPNN (soluble_v_48_020)",
                "weight": opt["mpnn_weight"],
                "temp": opt["mpnn_temp"],
            }
        )

    if not on_target_terms:
        raise ValueError("Loss plan has no active on-target terms")

    plan: dict[str, Any] = {
        "mode": config["mode"],
        "no_cys": config["no_cys"],
        "sequence_alphabet_dim": 19 if config["no_cys"] else 20,
        "on_target": {
            "sign": +1.0,
            "epitope_idx": target_epitope_idx,
            "terms": on_target_terms,
        },
        "off_target": None,
    }

    if config["mode"] == "contrastive":
        neg_w = float(config["negative_weight"])
        counter_epitope_idx = (
            [h.target_seq_idx_0based for h in counter_hotspots]
            if counter_hotspots
            else None
        )
        off_terms: list[dict[str, Any]] = []
        if opt["counter_contact_weight"] > 0:
            off_terms.append(
                {
                    "term": "BinderTargetContact",
                    "weight": opt["counter_contact_weight"],
                    "epitope_idx": counter_epitope_idx,
                    "clip_min": 0.0,
                    "clip_max": float(opt["counter_contact_clip_max"]),
                }
            )
        if opt["counter_iptm_weight"] > 0:
            off_terms.append(
                {"term": "IPTMLoss", "weight": opt["counter_iptm_weight"]}
            )
        if opt["counter_pae_weight"] > 0:
            off_terms.append(
                {"term": "BinderTargetPAE", "weight": opt["counter_pae_weight"]}
            )
        if not off_terms:
            raise ValueError("Contrastive loss plan has no active off-target terms")
        plan["off_target"] = {
            "sign": -neg_w,
            "negative_weight": neg_w,
            "epitope_idx": counter_epitope_idx,
            "terms": off_terms,
        }

    return plan


# ===========================================================================
# Stub-score rejection & sequence decoding guards (offline-testable)
# ===========================================================================


def decode_binder_sequence(
    full_pssm_np: Any, *, no_cys: bool
) -> tuple[Any, str]:
    """Decode a ``(L, 20)`` soft PSSM to integer indices and a 1-letter sequence.

    Guards against silent NaN -> poly-Ala collapse and enforces ``no_cys`` even
    if a row is all zeros or negative.
    """
    import numpy as np

    arr = np.asarray(full_pssm_np, dtype=np.float32)
    if arr.ndim != 2 or arr.shape[1] != 20 or arr.shape[0] < 1:
        raise ValueError(f"Expected PSSM shape (L, 20), got {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("PSSM contains non-finite (NaN/Inf) entries")
    scores = arr.copy()
    if no_cys:
        scores[:, _CYS_INDEX] = -np.inf
    seq_indices = scores.argmax(axis=-1)
    binder_sequence = "".join(_TOKENS[int(i)] for i in seq_indices)
    if no_cys and "C" in binder_sequence:
        raise ValueError("Decoded binder sequence contains C despite no_cys=True")
    return seq_indices, binder_sequence


def validate_prediction_metrics(
    *,
    iptm: float,
    plddt: Any,
    pae: Any,
    binder_length: int,
    cif_bytes: int,
    pdb_bytes: int,
    label: str = "on_target",
) -> None:
    """Reject silent-stub or corrupted predictions per ``docs/ATOMIC-TOOLS.md``."""
    import numpy as np

    if binder_length < 1:
        raise ValueError(f"{label}: binder_length must be >= 1, got {binder_length}")
    if cif_bytes < 100 or pdb_bytes < 100:
        raise ValueError(
            f"{label}: predicted structure file is empty/tiny "
            f"(cif={cif_bytes}B, pdb={pdb_bytes}B)"
        )
    if not math.isfinite(iptm) or not (0.0 <= iptm <= 1.0):
        raise ValueError(f"{label}: implausible or non-finite iptm={iptm!r}")

    plddt_arr = np.asarray(plddt, dtype=np.float32)
    if plddt_arr.ndim != 1 or plddt_arr.shape[0] <= binder_length:
        raise ValueError(
            f"{label}: unexpected plddt shape {plddt_arr.shape} for binder_length={binder_length}"
        )
    if not np.all(np.isfinite(plddt_arr)):
        raise ValueError(f"{label}: plddt contains NaN/Inf")
    if float(plddt_arr.min()) < 0.0 or float(plddt_arr.max()) > 1.0 + 1e-4:
        raise ValueError(
            f"{label}: plddt out of [0, 1] range: [{plddt_arr.min()}, {plddt_arr.max()}]"
        )
    if float(plddt_arr.mean()) < 0.05:
        raise ValueError(
            f"{label}: degenerate near-zero mean plddt={float(plddt_arr.mean()):.4f}"
        )
    if float(np.ptp(plddt_arr)) <= 1e-4:
        raise ValueError(
            f"{label}: uniform plddt array (ptp={float(np.ptp(plddt_arr)):.6f}), "
            "rejecting as silent stub"
        )

    pae_arr = np.asarray(pae, dtype=np.float32)
    if (
        pae_arr.ndim != 2
        or pae_arr.shape[0] != pae_arr.shape[1]
        or pae_arr.shape[0] != plddt_arr.shape[0]
    ):
        raise ValueError(
            f"{label}: unexpected pae shape {pae_arr.shape} (expected square {plddt_arr.shape[0]})"
        )
    if not np.all(np.isfinite(pae_arr)):
        raise ValueError(f"{label}: pae matrix contains NaN/Inf")


def validate_batch_non_degenerate(results: list[dict[str, Any]]) -> None:
    """Reject silent-stub batches where >= 3 designs collapse to identical outputs."""
    if len(results) < 3:
        return
    seqs = {str(r.get("sequence") or r.get("binder_sequence") or "") for r in results}
    if len(seqs) == 1:
        raise ValueError(
            f"All {len(results)} designs produced the exact same sequence; "
            "rejecting as silent stub"
        )
    score_pairs = set()
    for r in results:
        scores = r.get("scores")
        if isinstance(scores, dict) and "ipTM" in scores and "pLDDT" in scores:
            score_pairs.add((round(float(scores["ipTM"]), 6), round(float(scores["pLDDT"]), 6)))
        else:
            on_t = r.get("on_target") or {}
            score_pairs.add(
                (round(float(on_t["iptm"]), 6), round(float(on_t["mean_binder_plddt"]), 6))
            )
    if len(score_pairs) == 1:
        raise ValueError(
            f"All {len(results)} designs produced identical (iptm, mean_binder_plddt) "
            "scores; rejecting as silent stub"
        )


def build_candidate_record(
    *,
    design_id: str,
    seed: int,
    binder_length: int,
    binder_sequence: str,
    on_conf: dict[str, Any],
    counter_conf: dict[str, Any] | None = None,
    pdb_key: str = "",
    counter_pdb_key: str = "",
    pdb_download_key: str = "",
    counter_pdb_download_key: str = "",
) -> dict[str, Any]:
    """Build one canonical hub-compatible candidate dict (no inline per-residue arrays).

    Expects ``on_conf`` / ``counter_conf`` to have already passed
    ``validate_prediction_metrics`` on raw ``[0, 1]`` pLDDT values, then scales
    pLDDT to ``[0, 100]`` for hub display and glossary alignment.
    """
    on_iptm = round(float(on_conf["iptm"]), 4)
    on_plddt = round(float(on_conf["mean_binder_plddt"]) * 100.0, 2)
    on_complex_plddt = round(float(on_conf["mean_complex_plddt"]) * 100.0, 2)
    bt_pae = round(float(on_conf["mean_bt_pae"]), 3)
    tb_pae = round(float(on_conf["mean_tb_pae"]), 3)
    i_pae = round(0.5 * (float(on_conf["mean_bt_pae"]) + float(on_conf["mean_tb_pae"])), 3)

    scores: dict[str, float] = {
        "ipTM": on_iptm,
        "pLDDT": on_plddt,
        "complex_pLDDT": on_complex_plddt,
        "i_pae": i_pae,
        "bt_pae": bt_pae,
        "tb_pae": tb_pae,
    }
    if counter_conf is not None:
        c_iptm = round(float(counter_conf["iptm"]), 4)
        c_i_pae = round(
            0.5 * (float(counter_conf["mean_bt_pae"]) + float(counter_conf["mean_tb_pae"])),
            3,
        )
        scores["counter_ipTM"] = c_iptm
        scores["counter_i_pae"] = c_i_pae
        scores["selectivity_iptm_delta"] = round(float(on_conf["iptm"]) - float(counter_conf["iptm"]), 4)

    record: dict[str, Any] = {
        "rank": 0,
        "name": design_id,
        "pdb_key": pdb_key,
        "sequence": binder_sequence,
        "binder_length": int(binder_length),
        "seed": int(seed),
        "scores": scores,
    }
    if counter_pdb_key:
        record["counter_pdb_key"] = counter_pdb_key
    if pdb_download_key:
        record["pdb_download_key"] = pdb_download_key
    if counter_pdb_download_key:
        record["counter_pdb_download_key"] = counter_pdb_download_key
    return record


def build_heartbeat_candidate(cand: dict[str, Any], *, interim_rank: int) -> dict[str, Any]:
    """Project a canonical candidate into the hub heartbeat ``new_candidate`` shape."""
    scores = cand.get("scores") or {}
    hb: dict[str, Any] = {
        "rank": int(interim_rank),
        "name": str(cand.get("name") or ""),
        "pdb_key": str(cand.get("pdb_key") or ""),
        "iptm": float(scores["ipTM"]),
        "plddt": float(scores["pLDDT"]),
        "i_pae": float(scores["i_pae"]),
    }
    if cand.get("counter_pdb_key"):
        hb["counter_pdb_key"] = str(cand["counter_pdb_key"])
    if "counter_ipTM" in scores:
        hb["counter_iptm"] = float(scores["counter_ipTM"])
    if "selectivity_iptm_delta" in scores:
        hb["selectivity_iptm_delta"] = float(scores["selectivity_iptm_delta"])
    return hb


def rank_candidates(
    candidates: list[dict[str, Any]],
    *,
    mode: str,
    on_target_floor: float = CONTRASTIVE_ON_TARGET_FLOOR,
) -> list[dict[str, Any]]:
    """Sort candidates and stamp 1-based ``rank`` without mutating inputs.

    - ``single_target``: descending ``ipTM``, ascending ``i_pae``, descending ``pLDDT``.
    - ``contrastive``: tiered selectivity — designs with ``ipTM >= on_target_floor``
      rank ahead of weak binders, ordered within each tier by descending
      ``selectivity_iptm_delta``, descending ``ipTM``, ascending ``i_pae``,
      descending ``pLDDT``.
    """

    def _key(c: dict[str, Any]) -> tuple[float, ...]:
        s = c.get("scores") or {}
        iptm = float(s.get("ipTM", -1e9))
        i_pae = float(s.get("i_pae", 1e9))
        plddt = float(s.get("pLDDT", -1e9))
        if mode == "contrastive":
            delta = float(s.get("selectivity_iptm_delta", -1e9))
            tier = 1.0 if iptm >= on_target_floor else 0.0
            return (-tier, -delta, -iptm, i_pae, -plddt)
        return (-iptm, i_pae, -plddt)

    ordered = sorted(candidates, key=_key)
    return [{**cand, "rank": idx + 1} for idx, cand in enumerate(ordered)]


def _upload_design_artifacts(
    design_id: str,
    design_dir: Path,
    *,
    mode: str,
    upload_endpoint: str,
    job_token: str,
) -> tuple[dict[str, str], list[str]]:
    """Upload per-design `.cif` and `.pdb` artifacts to hub Storage.

    Returns ``(keys_by_slot, failed_filenames)``. Slots are ``pdb_key``,
    ``pdb_download_key``, and (in contrastive mode) ``counter_pdb_key`` and
    ``counter_pdb_download_key``. Never raises on transient upload failure so
    raw archiving and remaining designs can still complete.
    """
    if not (upload_endpoint and job_token):
        return {}, []

    specs: list[tuple[str, str, Path, str]] = [
        ("pdb_key", f"{design_id}_on_target.cif", design_dir / "on_target.cif", "chemical/x-mmcif"),
        ("pdb_download_key", f"{design_id}_on_target.pdb", design_dir / "on_target.pdb", "chemical/x-pdb"),
    ]
    if mode == "contrastive":
        specs.extend(
            [
                (
                    "counter_pdb_key",
                    f"{design_id}_counter_target.cif",
                    design_dir / "counter_target.cif",
                    "chemical/x-mmcif",
                ),
                (
                    "counter_pdb_download_key",
                    f"{design_id}_counter_target.pdb",
                    design_dir / "counter_target.pdb",
                    "chemical/x-pdb",
                ),
            ]
        )

    existing = [(slot, fname, path, ct) for slot, fname, path, ct in specs if path.is_file()]
    if not existing:
        return {}, []

    filenames = [fname for _, fname, _, _ in existing]
    uploaded_keys: dict[str, str] = {}
    failed: list[str] = []
    try:
        urls = request_upload_urls(upload_endpoint, job_token, filenames)
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", None)
        reason = (
            f"HTTP {status}"
            if status is not None
            else (_redact_text(str(exc)) if isinstance(exc, RuntimeError) else type(exc).__name__)
        )
        logger.warning("Upload URL request failed for %s: %s", design_id, reason)
        return {}, filenames

    for slot, fname, path, ct in existing:
        url = urls.get(fname)
        if not url:
            failed.append(fname)
            continue
        try:
            upload_file(url, path.read_bytes(), ct)
            uploaded_keys[slot] = f"designs/{fname}"
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = (
                f"HTTP {status}"
                if status is not None
                else (_redact_text(str(exc)) if isinstance(exc, RuntimeError) else type(exc).__name__)
            )
            logger.warning("Upload failed for %s: %s", fname, reason)
            failed.append(fname)
    return uploaded_keys, failed


# ===========================================================================
# GPU runtime: Mosaic + Boltz-2 + SolubleMPNN instantiation and execution
# ===========================================================================


def _instantiate_mosaic_loss(
    loss_plan: dict[str, Any],
    model: Any,
    target_features: Any,
    counter_features: Any | None = None,
    mpnn: Any | None = None,
) -> Any:
    """Instantiate a live Mosaic JAX ``LossTerm`` / ``LinearCombination`` from ``loss_plan``."""
    import jax.numpy as jnp
    import mosaic.losses.structure_prediction as sp
    from mosaic.losses.protein_mpnn import InverseFoldingSequenceRecovery
    from mosaic.losses.transformations import ClippedLoss, NoCys

    def _build_inner(terms: list[dict[str, Any]]) -> Any:
        acc = None
        for entry in terms:
            name = entry["term"]
            w = float(entry["weight"])
            if name == "BinderTargetContact":
                t: Any = sp.BinderTargetContact(epitope_idx=entry.get("epitope_idx"))
                if "clip_max" in entry:
                    t = ClippedLoss(
                        t,
                        l=float(entry.get("clip_min", 0.0)),
                        u=float(entry["clip_max"]),
                        name="clipped_counter_contact",
                    )
            elif name == "WithinBinderContact":
                t = sp.WithinBinderContact()
            elif name == "IPTMLoss":
                t = sp.IPTMLoss()
            elif name == "BinderTargetPAE":
                t = sp.BinderTargetPAE()
            elif name == "InverseFoldingSequenceRecovery":
                if mpnn is None:
                    raise RuntimeError("MPNN term requested but mpnn model is None")
                t = InverseFoldingSequenceRecovery(
                    mpnn, temp=jnp.array(float(entry["temp"]))
                )
            else:
                raise ValueError(f"Unknown Mosaic loss term: {name!r}")
            weighted = w * t
            acc = weighted if acc is None else (acc + weighted)
        if acc is None:
            raise ValueError("Loss plan has no active terms")
        return acc

    on_target_inner = _build_inner(loss_plan["on_target"]["terms"])
    total_loss = model.build_loss(loss=on_target_inner, features=target_features)

    if loss_plan["mode"] == "contrastive":
        if counter_features is None:
            raise RuntimeError(
                "Contrastive loss plan requires counter_features"
            )
        off_cfg = loss_plan["off_target"]
        off_target_inner = _build_inner(off_cfg["terms"])
        off_target_loss = model.build_loss(
            loss=off_target_inner, features=counter_features
        )
        total_loss = total_loss - float(off_cfg["negative_weight"]) * off_target_loss

    if loss_plan["no_cys"]:
        total_loss = NoCys(total_loss)

    return total_loss


def _download_structure(url: str, dest: Path, label: str) -> Path:
    """Download a target or counter-target structure strictly over HTTP(S).

    Refuses local filesystem paths (prevents arbitrary local file read / raw
    archive exfiltration) and enforces a streaming byte limit.
    """
    try:
        _validate_http_url(url, f"{label}_url")
    except ValueError as exc:
        _fail("input", f"url_{label}", str(exc))

    total = 0
    try:
        with requests.get(url, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=32768):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_STRUCTURE_BYTES:
                        raise ValueError(
                            f"{label} structure exceeds {MAX_STRUCTURE_BYTES} byte limit"
                        )
                    fh.write(chunk)
    except Exception as exc:  # noqa: BLE001
        try:
            if dest.exists():
                dest.unlink()
        except OSError:
            pass
        if isinstance(exc, ValueError):
            reason = str(exc)
        else:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status is not None else type(exc).__name__
        _fail("input", f"download_{label}", f"{label} structure download failed: {reason}")

    if not dest.is_file() or dest.stat().st_size < 100:
        _fail("input", f"download_{label}", f"downloaded {label} structure is empty or tiny")
    return dest


def _extract_scalar_metrics(aux: Any) -> dict[str, float]:
    """Flatten JAX pytree ``aux`` to plain JSON-serializable scalar floats."""
    import jax

    out: dict[str, float] = {}
    for path, leaf in jax.tree_util.tree_leaves_with_path(aux):
        val: float | None = None
        if isinstance(leaf, (int, float)):
            val = float(leaf)
        elif hasattr(leaf, "shape") and getattr(leaf, "shape") == ():
            try:
                val = float(leaf)
            except Exception:  # noqa: BLE001
                val = None
        if val is not None and math.isfinite(val):
            key_str = jax.tree_util.keystr(path, simple=True, separator=".").strip(".")
            out[key_str or "value"] = val
    return out


def _save_prediction_artifacts(
    pred: Any,
    binder_length: int,
    binder_sequence: str,
    out_dir: Path,
    prefix: str,
    design_seed: int,
) -> dict[str, Any]:
    """Write raw .cif, .pdb, full LxL PAE (.npz + .json), and confidence JSON."""
    import numpy as np

    st = pred.st
    cif_path = out_dir / f"{prefix}.cif"
    pdb_path = out_dir / f"{prefix}.pdb"
    st.make_mmcif_document().write_file(str(cif_path))
    st.write_pdb(str(pdb_path))

    pae = np.asarray(pred.pae, dtype=np.float32)
    plddt = np.asarray(pred.plddt, dtype=np.float32)
    iptm = float(pred.iptm)

    validate_prediction_metrics(
        iptm=iptm,
        plddt=plddt,
        pae=pae,
        binder_length=binder_length,
        cif_bytes=cif_path.stat().st_size,
        pdb_bytes=pdb_path.stat().st_size,
        label=prefix,
    )

    chain_pair_iptm = {
        f"{a}:{b}": float(v)
        for (a, b), v in pred.model_output.chain_pair_iptm().items()
    }

    pae_npz_path = out_dir / f"{prefix}_pae.npz"
    pae_json_path = out_dir / f"{prefix}_pae.json"
    np.savez_compressed(pae_npz_path, pae=pae, plddt=plddt)
    pae_json_path.write_text(
        json.dumps(
            {
                "shape": list(pae.shape),
                "binder_length": binder_length,
                "pae": np.round(pae, 4).tolist(),
            },
            allow_nan=False,
        ),
        encoding="utf-8",
    )

    mean_binder_plddt = float(plddt[:binder_length].mean())
    mean_complex_plddt = float(plddt.mean())
    mean_bt_pae = float(pae[:binder_length, binder_length:].mean())
    mean_tb_pae = float(pae[binder_length:, :binder_length].mean())

    confidence = {
        "prefix": prefix,
        "binder_sequence": binder_sequence,
        "binder_length": binder_length,
        "seed": design_seed,
        "iptm": iptm,
        "chain_pair_iptm": chain_pair_iptm,
        "mean_binder_plddt": mean_binder_plddt,
        "mean_complex_plddt": mean_complex_plddt,
        "mean_bt_pae": mean_bt_pae,
        "mean_tb_pae": mean_tb_pae,
        "plddt_per_residue": np.round(plddt, 4).tolist(),
        "cif_file": cif_path.name,
        "pdb_file": pdb_path.name,
        "pae_npz_file": pae_npz_path.name,
        "pae_json_file": pae_json_path.name,
    }
    conf_path = out_dir / f"{prefix}_confidence.json"
    conf_path.write_text(
        json.dumps(confidence, indent=2, allow_nan=False), encoding="utf-8"
    )
    return confidence


def _build_verified_template(
    path: Path,
    chain_id: str,
    expected_residues: list[ResidueInfo],
) -> Any:
    """Build a ``jfold.featurize.Template`` guaranteed 1-to-1 with ``expected_residues``.

    Uses ``gemmi.CoorFormat.Detect`` so format sniffing never fails on temporary
    filenames, refuses multi-model files, drops alternate conformations, maps
    selenomethionine (``MSE``) ``SE`` -> ``SD`` cleanly to ``MET`` so jfold does
    not reject crystal structures containing ``MSE``, and verifies exact 1-to-1
    alignment against ``expected_residues`` (preventing silent template/epitope
    shifts).
    """
    import gemmi
    from jfold.featurize import Template

    st = gemmi.read_structure(str(path), format=gemmi.CoorFormat.Detect)
    if len(st) == 0:
        raise ValueError(f"Structure {path.name} has no models")
    if len(st) > 1:
        raise ValueError(
            f"Structure {path.name} has {len(st)} models; upload a single model"
        )
    # Assign entity_type on PDBs lacking TER records and minimal mmCIFs lacking
    # _entity/_struct_asym tables so remove_ligands_and_waters() and
    # chain.get_polymer() never fail with "missing entity_type".
    st.setup_entities()
    st.remove_alternative_conformations()
    st.remove_ligands_and_waters()

    model0 = st[0]
    gemmi_chain = None
    for ch in model0:
        if ch.name == chain_id:
            gemmi_chain = ch
            break
    if gemmi_chain is None:
        raise ValueError(f"Chain {chain_id!r} not found in {path.name}")

    by_key: dict[tuple[int, str], Any] = {}
    for res in gemmi_chain.get_polymer():
        ic = (res.seqid.icode or "").strip().upper()
        key = (int(res.seqid.num), ic)
        if key not in by_key:
            by_key[key] = res

    atoms: list[dict[str, tuple[float, float, float]]] = []
    for exp in expected_residues:
        key = (exp.author_resseq, exp.icode)
        if key not in by_key:
            raise ValueError(
                f"Template mismatch on chain {chain_id!r}: residue "
                f"{exp.author_resseq}{exp.icode} ({exp.resname_3}) missing from "
                "Gemmi polymer chain"
            )
        gres = by_key[key]
        if gres.name.strip().upper() != exp.resname_3:
            raise ValueError(
                f"Template mismatch on chain {chain_id!r} at "
                f"{exp.author_resseq}{exp.icode}: parser saw {exp.resname_3}, "
                f"Gemmi saw {gres.name}"
            )
        positions: dict[str, tuple[float, float, float]] = {}
        for atom in gres:
            if atom.is_hydrogen():
                continue
            aname = "SD" if (exp.resname_3 == "MSE" and atom.name == "SE") else atom.name
            positions.setdefault(aname, (atom.pos.x, atom.pos.y, atom.pos.z))
        atoms.append(positions)

    seq = "".join(r.resname_1 for r in expected_residues)
    return Template(seq, tuple(atoms))


def preflight() -> dict[str, Any]:
    """Run <=60s container preflight per ``docs/ATOMIC-TOOLS.md``."""
    raw = os.environ.get("JOB_PAYLOAD", "").strip()
    if not raw:
        _fail("preflight", "env", "JOB_PAYLOAD env var is empty")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        _fail("preflight", "env", f"JOB_PAYLOAD is not valid JSON: {exc}")

    try:
        config = validate_job_spec(payload)
    except ValueError as exc:
        _fail("preflight", "payload", str(exc))

    try:
        import jax

        devices = jax.devices("gpu")
        if not devices:
            _fail("preflight", "gpu", "jax.devices('gpu') returned no GPU devices")
        logger.info("Preflight GPU devices: %s", devices)
    except Exception as exc:  # noqa: BLE001
        _fail("preflight", "gpu", f"JAX GPU check failed: {exc}")

    ckpt_path = Path(os.environ.get("BOLTZ2_CKPT_PATH", DEFAULT_BOLTZ2_CKPT_PATH))
    if not ckpt_path.is_file():
        _fail(
            "preflight",
            "weights",
            f"Boltz-2 checkpoint missing at {ckpt_path} (expected shared boltz2-weights volume)",
        )

    # Probe /tmp writability using a separate temp file and unlink immediately
    # so SMOKE_RESULTS_PATH never holds a dummy "{}" on post-preflight crashes.
    probe_path = Path(f"{SMOKE_RESULTS_PATH}.probe.{os.getpid()}")
    try:
        probe_path.write_text("ok", encoding="utf-8")
        probe_path.unlink()
    except OSError as exc:
        _fail("preflight", "tmp", f"/tmp not writable: {exc}")

    return {"payload": payload, "config": config, "ckpt_path": ckpt_path}


def _validate_target_sequence(seq: str, chain: str, label: str) -> None:
    if "X" in seq:
        raise ValueError(
            f"{label} chain {chain!r} contains non-standard residue(s) mapped to X"
        )
    if len(seq) < MIN_TARGET_AA or len(seq) > MAX_TARGET_AA:
        raise ValueError(
            f"{label} chain {chain!r} length {len(seq)} out of allowed range "
            f"[{MIN_TARGET_AA}, {MAX_TARGET_AA}]"
        )


def main() -> None:
    t0 = time.monotonic()

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        logger.warning("Received SIGTERM; unwinding cleanly to archive raw outputs")
        raise SystemExit(124)

    signal.signal(signal.SIGTERM, _on_sigterm)

    pf = preflight()
    payload = pf["payload"]
    config = pf["config"]
    ckpt_path: Path = pf["ckpt_path"]

    job_id = os.environ.get("JOB_ID", "unknown")
    job_tier = os.environ.get("JOB_TIER", "")
    webhook_url = os.environ.get("WEBHOOK_URL", "")
    upload_endpoint = str(payload.get("upload_urls_endpoint", "") or "")
    job_token = str(payload.get("job_token") or os.environ.get("JOB_TOKEN", ""))

    env_work_dir = os.environ.get("MOSAIC_WORK_DIR", "").strip()
    owns_work_dir = not bool(env_work_dir)
    if env_work_dir:
        work_dir = Path(env_work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        work_dir = Path(tempfile.mkdtemp(prefix="mosaic_"))

    logger.info(
        "Work dir: %s | mode=%s | num_designs=%d",
        work_dir,
        config["mode"],
        config["num_designs"],
    )

    progress_state: dict[str, Any] = {"stage": "starting", "completed": 0}
    stop_keepalive = threading.Event()
    keepalive_thread: threading.Thread | None = None

    def _keepalive_loop() -> None:
        while not stop_keepalive.wait(KEEPALIVE_INTERVAL_S):
            send_heartbeat(
                webhook_url,
                job_id,
                str(progress_state.get("stage") or "running"),
                int(progress_state.get("completed") or 0),
                config["num_designs"],
                job_token=job_token,
            )

    if webhook_url and job_id:
        keepalive_thread = threading.Thread(
            target=_keepalive_loop, name="mosaic-keepalive", daemon=True
        )
        keepalive_thread.start()

    try:
        # 1. Download target (and optional counter-target) structures.
        target_path = _download_structure(
            config["input_presigned_url"], work_dir / "target_input.struct", "target"
        )
        try:
            target_residues = extract_chain_residues(target_path, config["target_chain"])
            target_hotspots = resolve_and_verify_hotspots(
                config["hotspot_specs"],
                config["target_chain"],
                target_residues,
                expected_identities=config["hotspot_identities"],
            )
            target_seq = "".join(r.resname_1 for r in target_residues)
            _validate_target_sequence(target_seq, config["target_chain"], "Target")
        except ValueError as exc:
            _fail("input", "target_hotspots", str(exc), int(time.monotonic() - t0))

        counter_path: Path | None = None
        counter_residues: list[ResidueInfo] = []
        counter_hotspots: list[ResolvedHotspot] = []
        counter_seq: str | None = None

        if config["mode"] == "contrastive":
            counter_path = _download_structure(
                config["counter_target_presigned_url"],
                work_dir / "counter_target_input.struct",
                "counter_target",
            )
            try:
                counter_residues = extract_chain_residues(
                    counter_path, config["counter_target_chain"]
                )
                counter_hotspots = resolve_and_verify_hotspots(
                    config["counter_hotspot_specs"],
                    config["counter_target_chain"],
                    counter_residues,
                    expected_identities=config["counter_hotspot_identities"],
                )
                counter_seq = "".join(r.resname_1 for r in counter_residues)
                _validate_target_sequence(
                    counter_seq, config["counter_target_chain"], "Counter-target"
                )
            except ValueError as exc:
                _fail("input", "counter_hotspots", str(exc), int(time.monotonic() - t0))

        # 2. Build and persist exact loss plan & config_used.json BEFORE GPU work.
        loss_plan = build_loss_plan(
            config,
            target_hotspots=target_hotspots,
            counter_hotspots=counter_hotspots if config["mode"] == "contrastive" else None,
        )
        config_used = {
            "job_id": job_id,
            "tier": job_tier,
            "mosaic_commit": MOSAIC_REPO_COMMIT,
            "licences": {
                "mosaic": MOSAIC_LICENCE,
                "boltz2_weights": BOLTZ2_WEIGHTS_LICENCE,
                "soluble_mpnn": SOLUBLE_MPNN_LICENCE,
            },
            "mode": config["mode"],
            "seed": config["seed"],
            "no_cys": config["no_cys"],
            "use_msa": config["use_msa"],
            "use_mpnn": config["use_mpnn"],
            "binder_length_range": [
                config["binder_length_min"],
                config["binder_length_max"],
            ],
            "num_designs": config["num_designs"],
            "target": {
                "chain": config["target_chain"],
                "length": len(target_seq),
                "sequence": target_seq,
                "resolved_hotspots": [h.to_dict() for h in target_hotspots],
            },
            "counter_target": (
                {
                    "chain": config["counter_target_chain"],
                    "length": len(counter_seq or ""),
                    "sequence": counter_seq,
                    "negative_weight": config["negative_weight"],
                    "resolved_hotspots": [h.to_dict() for h in counter_hotspots],
                }
                if config["mode"] == "contrastive"
                else None
            ),
            "optimization": config["optimization"],
            "loss_plan": loss_plan,
        }
        (work_dir / "config_used.json").write_text(
            json.dumps(config_used, indent=2, allow_nan=False), encoding="utf-8"
        )

        # 3. Verify & construct Gemmi Templates BEFORE paying for Boltz-2 model load.
        try:
            target_template = _build_verified_template(
                target_path, config["target_chain"], target_residues
            )
            counter_template = (
                _build_verified_template(
                    counter_path, config["counter_target_chain"], counter_residues
                )
                if counter_path is not None
                else None
            )
        except Exception as exc:  # noqa: BLE001
            _fail("input", "template", str(exc), int(time.monotonic() - t0))

        # 4. Load Boltz-2 offline from shared weights Volume (hub=False) & SolubleMPNN.
        progress_state["stage"] = "loading_models"
        send_heartbeat(
            webhook_url, job_id, "loading_models", 0, config["num_designs"], job_token=job_token
        )
        import jax
        import jax.numpy as jnp
        import numpy as np
        from jfold import pretrained
        from mosaic.cache import cache_dir
        from mosaic.losses.transformations import NoCys
        from mosaic.models.boltz2 import Boltz2
        from mosaic.optimizers import simplex_APGM
        from mosaic.proteinmpnn.mpnn import load_mpnn_sol
        from mosaic.structure_prediction import TargetChain

        loaded_boltz2 = pretrained.load(
            "boltz2",
            checkpoint_path=ckpt_path,
            cache=cache_dir("jfold"),
            hub=False,
        )
        model = Boltz2(model=loaded_boltz2)
        mpnn = load_mpnn_sol() if config["use_mpnn"] else None

        # Deterministic per-design binder length sampling & disjoint PRNG streams.
        rng = np.random.default_rng(config["seed"])
        root_key = jax.random.key(config["seed"])
        feat_root_key = jax.random.fold_in(root_key, 0)
        design_root_key = jax.random.fold_in(root_key, 1)

        designs_dir = work_dir / "designs"
        designs_dir.mkdir(parents=True, exist_ok=True)
        opt = config["optimization"]
        alpha_dim = 19 if config["no_cys"] else 20

        # Cache features & compiled losses per binder_length to avoid recompiling.
        features_cache: dict[int, tuple[Any, Any | None, Any]] = {}
        results: list[dict[str, Any]] = []
        failed_uploads: list[str] = []

        for idx in range(config["num_designs"]):
            design_seed = int(config["seed"]) + idx
            binder_len = int(
                rng.integers(config["binder_length_min"], config["binder_length_max"] + 1)
            )
            design_id = f"mosaic_design_{idx:03d}"
            design_dir = designs_dir / design_id
            design_dir.mkdir(parents=True, exist_ok=True)

            progress_state["stage"] = f"optimizing_{design_id}"
            progress_state["completed"] = idx
            send_heartbeat(
                webhook_url,
                job_id,
                f"optimizing_{design_id}",
                idx,
                config["num_designs"],
                job_token=job_token,
            )

            if binder_len not in features_cache:
                feat_key = jax.random.fold_in(feat_root_key, binder_len)
                k_tgt, k_cnt = jax.random.split(feat_key)
                t_feat = model.binder_features(
                    binder_length=binder_len,
                    chains=[
                        TargetChain(
                            sequence=target_seq,
                            use_msa=config["use_msa"],
                            template_chain=target_template,
                        )
                    ],
                    key=k_tgt,
                )
                c_feat = None
                if config["mode"] == "contrastive" and counter_seq is not None:
                    c_feat = model.binder_features(
                        binder_length=binder_len,
                        chains=[
                            TargetChain(
                                sequence=counter_seq,
                                use_msa=config["use_msa"],
                                template_chain=counter_template,
                            )
                        ],
                        key=k_cnt,
                    )
                loss_fn = _instantiate_mosaic_loss(
                    loss_plan,
                    model=model,
                    target_features=t_feat,
                    counter_features=c_feat,
                    mpnn=mpnn,
                )
                features_cache[binder_len] = (t_feat, c_feat, loss_fn)

            t_feat, c_feat, loss_fn = features_cache[binder_len]

            design_key = jax.random.fold_in(design_root_key, idx)
            k_init, k_soft, k_sharp, k_pred_t, k_pred_c = jax.random.split(design_key, 5)
            x0 = jax.nn.softmax(
                0.5 * jax.random.gumbel(key=k_init, shape=(binder_len, alpha_dim))
            )

            def _traj_cb(aux: Any, _x: Any) -> dict[str, float]:
                return _extract_scalar_metrics(aux)

            _, best_soft, traj_soft = simplex_APGM(
                loss_function=loss_fn,
                n_steps=opt["n_steps"],
                x=x0,
                stepsize=opt["stepsize"],
                momentum=0.0,
                key=k_soft,
                trajectory_fn=_traj_cb,
            )

            traj_sharp: list[dict[str, float]] = []
            if opt["sharpen_steps"] > 0:
                pssm_opt, _, traj_sharp = simplex_APGM(
                    loss_function=loss_fn,
                    n_steps=opt["sharpen_steps"],
                    x=best_soft,
                    stepsize=opt["sharpen_stepsize"],
                    scale=opt["sharpen_scale"],
                    momentum=0.0,
                    key=k_sharp,
                    trajectory_fn=_traj_cb,
                )
            else:
                pssm_opt = best_soft

            full_pssm = NoCys.sequence(pssm_opt) if config["no_cys"] else pssm_opt
            full_pssm_np = np.asarray(full_pssm, dtype=np.float32)
            seq_indices, binder_sequence = decode_binder_sequence(
                full_pssm_np, no_cys=config["no_cys"]
            )
            hard_one_hot = jax.nn.one_hot(jnp.asarray(seq_indices), 20)

            np.savez_compressed(
                design_dir / "pssm.npz",
                soft_pssm=full_pssm_np,
                seq_indices=seq_indices,
            )
            (design_dir / "trajectory.json").write_text(
                json.dumps(
                    {
                        "design_id": design_id,
                        "seed": design_seed,
                        "binder_length": binder_len,
                        "soft_stage": traj_soft,
                        "sharpen_stage": traj_sharp,
                    },
                    indent=2,
                    allow_nan=False,
                ),
                encoding="utf-8",
            )

            # Predict final complex on target (and counter-target in Mode B).
            on_pred = model.predict(PSSM=hard_one_hot, features=t_feat, key=k_pred_t)
            on_conf = _save_prediction_artifacts(
                on_pred,
                binder_length=binder_len,
                binder_sequence=binder_sequence,
                out_dir=design_dir,
                prefix="on_target",
                design_seed=design_seed,
            )

            counter_conf: dict[str, Any] | None = None
            if config["mode"] == "contrastive" and c_feat is not None:
                off_pred = model.predict(PSSM=hard_one_hot, features=c_feat, key=k_pred_c)
                counter_conf = _save_prediction_artifacts(
                    off_pred,
                    binder_length=binder_len,
                    binder_sequence=binder_sequence,
                    out_dir=design_dir,
                    prefix="counter_target",
                    design_seed=design_seed,
                )

            uploaded_keys, design_failed = _upload_design_artifacts(
                design_id,
                design_dir,
                mode=config["mode"],
                upload_endpoint=upload_endpoint,
                job_token=job_token,
            )
            failed_uploads.extend(design_failed)

            cand = build_candidate_record(
                design_id=design_id,
                seed=design_seed,
                binder_length=binder_len,
                binder_sequence=binder_sequence,
                on_conf=on_conf,
                counter_conf=counter_conf,
                pdb_key=uploaded_keys.get("pdb_key", ""),
                counter_pdb_key=uploaded_keys.get("counter_pdb_key", ""),
                pdb_download_key=uploaded_keys.get("pdb_download_key", ""),
                counter_pdb_download_key=uploaded_keys.get("counter_pdb_download_key", ""),
            )
            results.append(cand)
            progress_state["completed"] = idx + 1

            send_heartbeat(
                webhook_url,
                job_id,
                f"completed_{design_id}",
                idx + 1,
                config["num_designs"],
                new_candidate=build_heartbeat_candidate(cand, interim_rank=idx + 1),
                job_token=job_token,
            )

        validate_batch_non_degenerate(results)
        ranked_candidates = rank_candidates(results, mode=config["mode"])

        runtime_s = int(time.monotonic() - t0)
        ranking_metric = (
            "selectivity_iptm_delta" if config["mode"] == "contrastive" else "ipTM"
        )
        summary = {
            "status": "COMPLETED",
            "tool": "mosaic",
            "tier": job_tier,
            "provider_job_id": job_id,
            "mode": config["mode"],
            "seed": config["seed"],
            "no_cys": config["no_cys"],
            "use_mpnn": config["use_mpnn"],
            "negative_weight": config["negative_weight"],
            "ranking_metric": ranking_metric,
            "designs_completed": len(ranked_candidates),
            "designs_total": config["num_designs"],
            "runtime_seconds": runtime_s,
            "target_resolved_hotspots": [h.to_dict() for h in target_hotspots],
            "counter_target_resolved_hotspots": (
                [h.to_dict() for h in counter_hotspots]
                if config["mode"] == "contrastive"
                else None
            ),
            "failed_uploads": failed_uploads,
            "candidates": ranked_candidates,
        }
        (work_dir / "summary.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8"
        )
        _write_result(summary)
        send_heartbeat(
            webhook_url,
            job_id,
            "complete",
            len(ranked_candidates),
            config["num_designs"],
            job_token=job_token,
        )
        logger.info("Mosaic run COMPLETED: %d designs in %d s", len(ranked_candidates), runtime_s)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail("pipeline", type(exc).__name__, str(exc), int(time.monotonic() - t0))
    finally:
        stop_keepalive.set()
        if keepalive_thread is not None:
            keepalive_thread.join(timeout=5)
        # Mandatory complete raw data capture — always archives the entire work_dir.
        _ship_raw(work_dir)
        if owns_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
