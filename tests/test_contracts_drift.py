"""Verify contracts/CONTRACTS_SHA256.lock covers and matches every contracts/*.py file.

Runs completely offline using LF-normalized bytes (matching .gitattributes and
Linux CI's ``sha256sum -c CONTRACTS_SHA256.lock``) so Windows working trees
never disagree with GitHub Actions.
"""

from __future__ import annotations

import hashlib
import pathlib

_CONTRACTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "contracts"
_LOCK_FILE = _CONTRACTS_DIR / "CONTRACTS_SHA256.lock"


def _lf_sha256(path: pathlib.Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _parse_lock() -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw_line in _LOCK_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        digest, name = line.split(None, 1)
        name = name.lstrip("* ")
        assert name not in entries, f"duplicate entry in CONTRACTS_SHA256.lock: {name}"
        entries[name] = digest.lower()
    return entries


def test_contracts_lock_covers_every_python_module():
    entries = _parse_lock()
    py_files = sorted(p.name for p in _CONTRACTS_DIR.glob("*.py"))
    assert py_files, "expected contracts/*.py files"
    assert sorted(entries.keys()) == py_files, (
        "contracts/CONTRACTS_SHA256.lock is out of sync with contracts/*.py: "
        f"lock={sorted(entries.keys())!r}, disk={py_files!r}"
    )


def test_contracts_lock_sha256_matches_files():
    entries = _parse_lock()
    for name, expected in entries.items():
        target = _CONTRACTS_DIR / name
        assert target.is_file(), f"missing locked contract file: {target}"
        actual = _lf_sha256(target)
        assert actual == expected, (
            f"contracts/{name} hash drift: lock={expected}, actual={actual}. "
            "Refresh contracts/CONTRACTS_SHA256.lock when intentionally changing contracts."
        )
