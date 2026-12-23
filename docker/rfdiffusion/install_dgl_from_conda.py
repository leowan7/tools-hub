"""Repackage the official DGL 2.4.0 (torch 2.2 / CUDA 11.8 / cp310) Conda archive as a wheel.

Background
----------
``docker/rfdiffusion/Dockerfile.modal`` originally installed CUDA-enabled DGL via:

    pip install dgl -f https://data.dgl.ai/wheels/torch-2.2/cu118/repo.html

In November 2026 the ``dgl.ai`` domain registration expired (tracked in
``dmlc/dgl#7935`` and ``RosettaCommons/RFantibody#108``), and direct downloads
from the legacy S3 bucket return ``403 Forbidden``. Because ``pip`` treats an
unreachable ``--find-links`` URL as a warning, it silently fell back to PyPI's
CPU-only ``dgl==2.1.0``, which lacks CUDA 11.8 support and
``libgraphbolt_pytorch_2.2.2.so``, failing Layer-1 build validation on
``import dgl``.

The DGL team still publishes the official DGL 2.4.0 compiled binaries on
anaconda.org under the ``dglteam`` channel (label ``th22_cu118``). This script
verifies the downloaded ``.tar.bz2`` against its published SHA-256 digest and
streams its ``lib/python3.10/site-packages/`` tree (excluding bytecode caches
and ``.egg-info``) into a PEP 427 wheel so ``pip`` can install it with full
package metadata and dependency resolution.
"""

from __future__ import annotations

import argparse
import base64
import csv
import email.parser
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

CONDA_URL = (
    "https://conda.anaconda.org/dglteam/label/th22_cu118/linux-64/"
    "dgl-2.4.0.th22.cu118-py310_0.tar.bz2"
)
# Published by conda.anaconda.org/dglteam/label/th22_cu118/linux-64/repodata.json
CONDA_SHA256 = "27770b60e166b105d2a607f3483d1a24d93d674ddad5c333c75304d591cc7673"

VERSION = "2.4.0+cu118"
WHEEL_NAME = f"dgl-{VERSION}-cp310-cp310-manylinux1_x86_64.whl"
SITE_PACKAGES = "lib/python3.10/site-packages/"
EGG_INFO = f"{SITE_PACKAGES}dgl-{VERSION}-py3.10.egg-info/"
LICENSE_MEMBER = "info/licenses/LICENSE0.txt"
DIST_INFO = f"dgl-{VERSION}.dist-info/"
# Fixed timestamp (DGL 2.4.0 release month) for deterministic wheel builds.
ZIP_DATE = (2024, 8, 30, 0, 0, 0)
_CHUNK_SIZE = 1 << 20  # 1 MiB streaming chunks to keep peak RAM low
_ZIP64_SINGLE_FILE_LIMIT = (1 << 31) - 1

REQUIRED_WHEEL_MEMBERS = frozenset(
    {
        "dgl/libdgl.so",
        "dgl/dgl_sparse/libdgl_sparse_pytorch_2.2.2.so",
        "dgl/graphbolt/libgraphbolt_pytorch_2.2.2.so",
        "dgl/tensoradapter/pytorch/libtensoradapter_pytorch_2.2.2.so",
    }
)


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_conda_package(dest: Path | str, url: str = CONDA_URL) -> None:
    print(f"Downloading {url}", file=sys.stderr, flush=True)
    # anaconda.org rejects Python's default urllib User-Agent with HTTP 403.
    req = urllib.request.Request(
        url, headers={"User-Agent": "ranomics-rfdiffusion-build/1.0"}
    )
    with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as out:
        for chunk in iter(lambda: resp.read(_CHUNK_SIZE), b""):
            out.write(chunk)


def _normalize_tar_name(raw_name: str) -> str:
    name = raw_name
    while name.startswith("./"):
        name = name[2:]
    return name


def _validate_wheel_relpath(rel: str) -> str:
    if (
        not rel
        or rel.startswith("/")
        or rel.endswith("/")
        or "\\" in rel
        or "\x00" in rel
        or "\n" in rel
        or "\r" in rel
    ):
        raise ValueError(f"Unsafe wheel member path: {rel!r}")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Path traversal or unnormalized segment in wheel member path: {rel!r}")
    if parts[0].endswith(".dist-info") or rel.startswith(DIST_INFO):
        raise ValueError(f"Archive member collides with dist-info: {rel!r}")
    return rel


def build_metadata(pkg_info: str, requires_txt: str) -> str:
    msg = email.parser.Parser().parsestr(pkg_info)
    lines = ["Metadata-Version: 2.1", "Name: dgl", f"Version: {VERSION}"]
    for key in ("Summary", "Home-page", "License"):
        val = msg.get(key)
        if val and val != "UNKNOWN":
            clean = " ".join(val.split())
            if clean:
                lines.append(f"{key}: {clean}")
    lines.append("License-File: LICENSE")
    for raw_line in requires_txt.splitlines():
        req = raw_line.strip()
        if not req or req.startswith("#"):
            continue
        if req.startswith("["):
            break
        lines.append(f"Requires-Dist: {req}")
    return "\n".join(lines) + "\n"


def _record_entry(rel: str, sha256_digest: bytes, size: int) -> tuple[str, str, str]:
    b64 = base64.urlsafe_b64encode(sha256_digest).rstrip(b"=").decode("ascii")
    return (rel, f"sha256={b64}", str(size))


def _write_bytes_to_wheel(
    zf: zipfile.ZipFile,
    rel: str,
    data: bytes,
    mode: int,
    compress_type: int,
) -> tuple[str, str, str]:
    info = zipfile.ZipInfo(rel, date_time=ZIP_DATE)
    info.create_system = 3  # UNIX so POSIX mode bits in external_attr apply everywhere
    info.external_attr = (0o100000 | (mode & 0o777)) << 16
    info.compress_type = compress_type
    zf.writestr(info, data)
    return _record_entry(rel, hashlib.sha256(data).digest(), len(data))


def convert_conda_to_wheel(
    conda_pkg: Path | str,
    out_dir: Path | str,
    *,
    expected_sha256: str = CONDA_SHA256,
    compress: bool = False,
    required_members: frozenset[str] = REQUIRED_WHEEL_MEMBERS,
) -> Path:
    """Verify ``conda_pkg`` SHA-256 and stream-repackage it into a PEP 427 wheel."""
    conda_path = Path(conda_pkg)
    actual_sha256 = sha256_file(conda_path)
    if actual_sha256.lower() != expected_sha256.lower():
        raise ValueError(
            f"SHA-256 mismatch for {conda_path}: got {actual_sha256}, "
            f"expected {expected_sha256}"
        )

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    wheel_path = out_path / WHEEL_NAME
    with tempfile.NamedTemporaryFile(
        dir=out_path, prefix=f".{WHEEL_NAME}.", suffix=".tmp", delete=False
    ) as tmp_fh:
        tmp_wheel = Path(tmp_fh.name)
    compress_type = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED

    pkg_info: str | None = None
    requires_txt: str | None = None
    license_bytes: bytes | None = None
    seen: set[str] = set()
    record_rows: list[tuple[str, str, str]] = []

    try:
        with (
            tarfile.open(conda_path, mode="r|*") as tar,
            zipfile.ZipFile(tmp_wheel, "w", compression=compress_type, allowZip64=True) as zf,
        ):
            for member in tar:
                name = _normalize_tar_name(member.name)
                if member.isdir():
                    continue
                if name.startswith(SITE_PACKAGES) and not member.isfile():
                    raise ValueError(
                        f"Unsupported non-regular file under site-packages: {name!r}"
                    )
                if not member.isfile():
                    continue

                if name == LICENSE_MEMBER:
                    src = tar.extractfile(member)
                    if src is None:
                        raise ValueError(f"Could not read {LICENSE_MEMBER}")
                    license_bytes = src.read()
                    continue

                if not name.startswith(SITE_PACKAGES):
                    continue

                if name.startswith(EGG_INFO):
                    if name == f"{EGG_INFO}PKG-INFO":
                        src = tar.extractfile(member)
                        if src is None:
                            raise ValueError("Could not read PKG-INFO")
                        pkg_info = src.read().decode("utf-8")
                    elif name == f"{EGG_INFO}requires.txt":
                        src = tar.extractfile(member)
                        if src is None:
                            raise ValueError("Could not read requires.txt")
                        requires_txt = src.read().decode("utf-8")
                    continue

                rel = _validate_wheel_relpath(name[len(SITE_PACKAGES) :])
                parts = rel.split("/")
                if "__pycache__" in parts or rel.endswith((".pyc", ".pyo")):
                    continue
                if rel in seen:
                    raise ValueError(f"Duplicate wheel member in archive: {rel!r}")
                seen.add(rel)

                src = tar.extractfile(member)
                if src is None:
                    raise ValueError(f"Could not read archive member {name!r}")

                info = zipfile.ZipInfo(rel, date_time=ZIP_DATE)
                info.create_system = 3
                info.external_attr = (0o100000 | (member.mode & 0o777)) << 16
                info.compress_type = compress_type

                hasher = hashlib.sha256()
                total_bytes = 0
                with zf.open(
                    info,
                    "w",
                    force_zip64=(member.size >= _ZIP64_SINGLE_FILE_LIMIT),
                ) as dst:
                    while True:
                        chunk = src.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        dst.write(chunk)
                        hasher.update(chunk)
                        total_bytes += len(chunk)

                record_rows.append(_record_entry(rel, hasher.digest(), total_bytes))

            if pkg_info is None or requires_txt is None or license_bytes is None:
                raise ValueError(
                    "Unexpected conda package layout: missing PKG-INFO, "
                    "requires.txt, or LICENSE0.txt"
                )

            missing_required = sorted(required_members - seen)
            if missing_required:
                raise ValueError(
                    f"Conda archive missing required native binaries: {missing_required}"
                )

            metadata_bytes = build_metadata(pkg_info, requires_txt).encode("utf-8")
            wheel_meta_bytes = (
                "Wheel-Version: 1.0\n"
                "Generator: tools-hub-install_dgl_from_conda\n"
                "Root-Is-Purelib: false\n"
                "Tag: cp310-cp310-manylinux1_x86_64\n"
            ).encode("ascii")

            for dist_name, payload in (
                (f"{DIST_INFO}METADATA", metadata_bytes),
                (f"{DIST_INFO}WHEEL", wheel_meta_bytes),
                (f"{DIST_INFO}top_level.txt", b"dgl\n"),
                (f"{DIST_INFO}LICENSE", license_bytes),
            ):
                record_rows.append(
                    _write_bytes_to_wheel(zf, dist_name, payload, 0o644, compress_type)
                )

            record_rows.sort(key=lambda row: row[0])
            record_buf = io.StringIO()
            writer = csv.writer(record_buf, lineterminator="\n")
            writer.writerows(record_rows)
            writer.writerow((f"{DIST_INFO}RECORD", "", ""))
            _write_bytes_to_wheel(
                zf,
                f"{DIST_INFO}RECORD",
                record_buf.getvalue().encode("utf-8"),
                0o644,
                compress_type,
            )

        os.replace(tmp_wheel, wheel_path)
        return wheel_path
    except BaseException:
        try:
            tmp_wheel.unlink()
        except FileNotFoundError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify and repackage the official DGL 2.4.0+cu118 Conda package into a wheel."
    )
    parser.add_argument(
        "--conda-package",
        help="Path to an already-downloaded dgl-2.4.0.th22.cu118-py310_0.tar.bz2 archive.",
    )
    parser.add_argument(
        "--out-dir",
        default=".",
        help="Directory where the generated wheel will be written.",
    )
    parser.add_argument(
        "--compress",
        action="store_true",
        help="Use DEFLATE compression (default: ZIP_STORED for fast container builds).",
    )
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        conda_pkg = args.conda_package or str(Path(tmp) / "dgl.tar.bz2")
        if not args.conda_package:
            fetch_conda_package(conda_pkg)
        wheel = convert_conda_to_wheel(
            conda_pkg,
            args.out_dir,
            expected_sha256=CONDA_SHA256,
            compress=args.compress,
        )

    print(f"Built wheel: {wheel}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
