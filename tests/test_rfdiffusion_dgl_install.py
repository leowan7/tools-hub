"""Regression tests for RFdiffusion DGL Conda-to-wheel installation.

Prevents regressions of the 2026-12-22 CI failure where `data.dgl.ai` had
expired (dmlc/dgl#7935, RosettaCommons/RFantibody#108) and `pip install dgl -f
https://data.dgl.ai/...` silently fell back to CPU-only PyPI `dgl==2.1.0`,
breaking Layer-1 build validation with a missing `libgraphbolt_pytorch_2.2.2.so`.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.util
import io
import re
import tarfile
import zipfile
from pathlib import Path

import pytest
from packaging.metadata import parse_email
from packaging.utils import parse_wheel_filename

_REPO = Path(__file__).resolve().parent.parent
_DOCKERFILE = _REPO / "docker" / "rfdiffusion" / "Dockerfile.modal"
_INSTALLER = _REPO / "docker" / "rfdiffusion" / "install_dgl_from_conda.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "_test_install_dgl_from_conda", _INSTALLER
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_synthetic_conda_archive(
    dest: Path,
    mod,
    *,
    include_pkg_info: bool = True,
    include_requires: bool = True,
    include_license: bool = True,
    omit_members: set[str] | None = None,
    extra_entries: list[tuple[str, bytes, int]] | None = None,
    extra_symlink: tuple[str, str] | None = None,
    extra_hardlink: tuple[str, str] | None = None,
    compression: str = "bz2",
) -> str:
    """Create a synthetic Conda .tar.bz2 archive and return its SHA-256 hex."""
    omit = omit_members or set()
    entries: list[tuple[str, bytes, int]] = [
        (f"{mod.SITE_PACKAGES}dgl/__init__.py", b"__version__ = '2.4.0+cu118'\n", 0o644),
        (f"./{mod.SITE_PACKAGES}dgl/utils.py", b"VALUE = 1\n", 0o644),
        (f"{mod.SITE_PACKAGES}dgl/__pycache__/__init__.cpython-310.pyc", b"\x00\x01", 0o644),
        (f"{mod.SITE_PACKAGES}dgl/stale.pyo", b"\x00\x02", 0o644),
    ]
    for rel in sorted(mod.REQUIRED_WHEEL_MEMBERS):
        if rel not in omit:
            entries.append((f"{mod.SITE_PACKAGES}{rel}", f"ELF-{rel}".encode(), 0o755))

    if include_pkg_info:
        entries.append(
            (
                f"{mod.EGG_INFO}PKG-INFO",
                (
                    "Metadata-Version: 2.1\n"
                    "Name: dgl\n"
                    f"Version: {mod.VERSION}\n"
                    "Summary: Deep Graph Library\n"
                    "Home-page: https://github.com/dmlc/dgl\n"
                    "License: APACHE\n"
                ).encode("utf-8"),
                0o644,
            )
        )
    if include_requires:
        entries.append(
            (
                f"{mod.EGG_INFO}requires.txt",
                (
                    "networkx>=2.1\n"
                    "numpy>=1.14.0\n"
                    "torch<=2.4.0\n"
                    "\n"
                    "# comment line\n"
                    "[dev]\n"
                    "pytest>=7\n"
                ).encode("utf-8"),
                0o644,
            )
        )
    if include_license:
        entries.append((mod.LICENSE_MEMBER, b"Apache License 2.0\n", 0o644))

    if extra_entries:
        entries.extend(extra_entries)

    mode = f"w:{compression}" if compression else "w"
    with tarfile.open(dest, mode) as tar:
        for name, data, perm in entries:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = perm
            tar.addfile(ti, io.BytesIO(data))
        if extra_symlink is not None:
            link_name, link_target = extra_symlink
            ti = tarfile.TarInfo(name=link_name)
            ti.type = tarfile.SYMTYPE
            ti.linkname = link_target
            tar.addfile(ti)
        if extra_hardlink is not None:
            link_name, link_target = extra_hardlink
            ti = tarfile.TarInfo(name=link_name)
            ti.type = tarfile.LNKTYPE
            ti.linkname = link_target
            tar.addfile(ti)

    return mod.sha256_file(dest)


def test_rfdiffusion_dockerfile_uses_verified_conda_dgl_installer():
    mod = _load_installer()
    df_text = _DOCKERFILE.read_text(encoding="utf-8")
    active_lines = [
        line for line in df_text.splitlines() if not line.lstrip().startswith("#")
    ]
    active_text = "\n".join(active_lines)

    assert "data.dgl.ai" not in active_text, (
        "docker/rfdiffusion/Dockerfile.modal must not reference expired data.dgl.ai "
        "in active instructions"
    )
    assert mod.CONDA_URL.startswith("https://")
    assert re.fullmatch(r"[0-9a-f]{64}", mod.CONDA_SHA256)

    assert (
        "COPY docker/rfdiffusion/install_dgl_from_conda.py /tmp/install_dgl_from_conda.py"
        in active_text
    )
    assert mod.CONDA_URL in active_text
    assert "/tmp/install_dgl_from_conda.py" in active_text
    assert mod.WHEEL_NAME in active_text
    assert "rm -rf /tmp/dgl.tar.bz2 /tmp/dgl_wheel /tmp/install_dgl_from_conda.py" in active_text
    assert "dgl.__version__ == '2.4.0+cu118'" in active_text
    assert "dgl.graph(([0, 1], [1, 2]))" in active_text
    assert "libgraphbolt_pytorch_2.2.2.so" in active_text
    assert "libdgl_sparse_pytorch_2.2.2.so" in active_text
    assert "libtensoradapter_pytorch_2.2.2.so" in active_text
    assert "'readelf', '-d'" in active_text
    assert "[libcudart.so.11.0]" in active_text
    # Modal's CPU image builder has no host libcuda.so.1; importing dgl.graphbolt
    # at build time would dlopen libgraphbolt_pytorch_2.2.2.so and fail.
    assert "import dgl.graphbolt" not in active_text
    assert "dgl, dgl.graphbolt" not in active_text
    assert "built_with_cuda" not in active_text


@pytest.mark.parametrize("compress", [False, True])
def test_convert_conda_to_wheel_valid_archive(tmp_path, compress):
    mod = _load_installer()
    archive = tmp_path / "dgl.tar.bz2"
    digest = _build_synthetic_conda_archive(archive, mod)
    out_dir = tmp_path / "out"

    wheel = mod.convert_conda_to_wheel(
        archive, out_dir, expected_sha256=digest, compress=compress
    )

    assert wheel == out_dir / mod.WHEEL_NAME
    assert not list(out_dir.glob(".*.tmp"))

    pkg_name, pkg_ver, _, tags = parse_wheel_filename(wheel.name)
    assert pkg_name == "dgl"
    assert str(pkg_ver) == mod.VERSION
    assert any(str(t) == "cp310-cp310-manylinux1_x86_64" for t in tags)

    with zipfile.ZipFile(wheel, "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert "dgl/__init__.py" in names
        assert "dgl/utils.py" in names
        assert mod.REQUIRED_WHEEL_MEMBERS.issubset(names)
        assert not any("__pycache__" in n or n.endswith((".pyc", ".pyo")) for n in names)
        assert not any("egg-info" in n for n in names)

        # Executable mode and UNIX create_system preserved on native libraries
        so_info = zf.getinfo("dgl/libdgl.so")
        assert so_info.create_system == 3
        assert (so_info.external_attr >> 16) & 0o777 == 0o755

        # Valid PEP 427 metadata without extra sections
        meta_raw = zf.read(f"{mod.DIST_INFO}METADATA").decode("utf-8")
        parsed, unparsed = parse_email(meta_raw)
        assert not unparsed
        assert parsed["name"] == "dgl"
        assert parsed["version"] == mod.VERSION
        assert parsed["requires_dist"] == ["networkx>=2.1", "numpy>=1.14.0", "torch<=2.4.0"]
        assert "pytest" not in meta_raw

        wheel_meta = zf.read(f"{mod.DIST_INFO}WHEEL").decode("utf-8")
        assert "Root-Is-Purelib: false" in wheel_meta
        assert "Tag: cp310-cp310-manylinux1_x86_64" in wheel_meta
        assert zf.read(f"{mod.DIST_INFO}top_level.txt") == b"dgl\n"
        assert zf.read(f"{mod.DIST_INFO}LICENSE") == b"Apache License 2.0\n"

        # Every RECORD entry matches actual archive bytes
        record_text = zf.read(f"{mod.DIST_INFO}RECORD").decode("utf-8")
        rows = list(csv.reader(io.StringIO(record_text)))
        assert len(rows) == len(names)
        assert rows[-1] == [f"{mod.DIST_INFO}RECORD", "", ""]
        for rel, hash_col, size_col in rows[:-1]:
            raw = zf.read(rel)
            expected_b64 = (
                "sha256="
                + base64.urlsafe_b64encode(hashlib.sha256(raw).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            assert hash_col == expected_b64
            assert int(size_col) == len(raw)


def test_convert_conda_to_wheel_rejects_sha256_mismatch(tmp_path):
    mod = _load_installer()
    archive = tmp_path / "dgl.tar.bz2"
    _build_synthetic_conda_archive(archive, mod)
    out_dir = tmp_path / "out"

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        mod.convert_conda_to_wheel(archive, out_dir, expected_sha256="0" * 64)

    assert not out_dir.exists() or not list(out_dir.iterdir())


def test_convert_conda_to_wheel_rejects_missing_native_binary(tmp_path):
    mod = _load_installer()
    archive = tmp_path / "dgl.tar.bz2"
    digest = _build_synthetic_conda_archive(
        archive,
        mod,
        omit_members={"dgl/graphbolt/libgraphbolt_pytorch_2.2.2.so"},
    )
    out_dir = tmp_path / "out"

    with pytest.raises(ValueError, match="libgraphbolt_pytorch_2.2.2.so"):
        mod.convert_conda_to_wheel(archive, out_dir, expected_sha256=digest)

    assert not list(out_dir.iterdir())


@pytest.mark.parametrize(
    "flags",
    [
        {"include_pkg_info": False},
        {"include_requires": False},
        {"include_license": False},
    ],
)
def test_convert_conda_to_wheel_rejects_missing_metadata(tmp_path, flags):
    mod = _load_installer()
    archive = tmp_path / "dgl.tar.bz2"
    digest = _build_synthetic_conda_archive(archive, mod, **flags)
    out_dir = tmp_path / "out"

    with pytest.raises(ValueError, match="Unexpected conda package layout"):
        mod.convert_conda_to_wheel(archive, out_dir, expected_sha256=digest)

    assert not list(out_dir.iterdir())


@pytest.mark.parametrize(
    "bad_rel",
    [
        "",
        "/abs.py",
        "dgl/trailing/",
        "dgl\\win.py",
        "dgl/bad\x00.py",
        "dgl/nl\n.py",
        "dgl/cr\r.py",
        ".",
        "..",
        "../escape.py",
        "dgl/./__init__.py",
        "dgl//__init__.py",
        "./dgl-2.4.0+cu118.dist-info/METADATA",
        "other-1.0.dist-info/METADATA",
        "dgl-2.4.0+cu118.dist-info/METADATA",
    ],
)
def test_validate_wheel_relpath_rejects_unsafe_paths(bad_rel):
    mod = _load_installer()
    with pytest.raises(ValueError):
        mod._validate_wheel_relpath(bad_rel)


@pytest.mark.parametrize(
    "bad_rel",
    [
        "../escape.py",
        "./dgl-2.4.0+cu118.dist-info/METADATA",
        "other-1.0.dist-info/METADATA",
        "dgl/./__init__.py",
        "dgl//__init__.py",
        ".",
        "dgl\\win.py",
        "dgl/nl\n.py",
        "dgl/cr\r.py",
        "dgl-2.4.0+cu118.dist-info/METADATA",
    ],
)
def test_convert_conda_to_wheel_rejects_unsafe_tar_member_paths(tmp_path, bad_rel):
    mod = _load_installer()
    bad_tar = tmp_path / "bad.tar.bz2"
    digest = _build_synthetic_conda_archive(
        bad_tar,
        mod,
        extra_entries=[(f"{mod.SITE_PACKAGES}{bad_rel}", b"x", 0o644)],
    )
    out_dir = tmp_path / "out_bad"
    with pytest.raises(ValueError):
        mod.convert_conda_to_wheel(bad_tar, out_dir, expected_sha256=digest)
    assert not list(out_dir.iterdir())


def test_convert_conda_to_wheel_rejects_symlinks_hardlinks_and_duplicates(tmp_path):
    mod = _load_installer()

    # Symlink inside site-packages
    sym = tmp_path / "sym.tar.bz2"
    d_sym = _build_synthetic_conda_archive(
        sym,
        mod,
        extra_symlink=(f"{mod.SITE_PACKAGES}dgl/link.so", "/etc/passwd"),
    )
    with pytest.raises(ValueError, match="non-regular file"):
        mod.convert_conda_to_wheel(sym, tmp_path / "o_sym", expected_sha256=d_sym)

    # Hardlink inside site-packages
    hl = tmp_path / "hl.tar.bz2"
    d_hl = _build_synthetic_conda_archive(
        hl,
        mod,
        extra_hardlink=(f"{mod.SITE_PACKAGES}dgl/hard.so", f"{mod.SITE_PACKAGES}dgl/libdgl.so"),
    )
    with pytest.raises(ValueError, match="non-regular file"):
        mod.convert_conda_to_wheel(hl, tmp_path / "o_hl", expected_sha256=d_hl)

    # Duplicate member
    dup = tmp_path / "dup.tar.bz2"
    d_dup = _build_synthetic_conda_archive(
        dup,
        mod,
        extra_entries=[(f"{mod.SITE_PACKAGES}dgl/__init__.py", b"dup", 0o644)],
    )
    with pytest.raises(ValueError, match="Duplicate wheel member"):
        mod.convert_conda_to_wheel(dup, tmp_path / "o_dup", expected_sha256=d_dup)


def test_build_metadata_sanitizes_multiline_headers_and_cli_main(tmp_path, monkeypatch):
    mod = _load_installer()
    meta = mod.build_metadata(
        "Metadata-Version: 2.1\nName: dgl\nSummary: Line one\n  Injected: bad\nLicense: UNKNOWN\n",
        "numpy>=1.14.0\n",
    )
    assert "Summary: Line one Injected: bad\n" in meta
    assert "License: UNKNOWN" not in meta
    assert "Requires-Dist: numpy>=1.14.0\n" in meta

    archive = tmp_path / "dgl.tar.bz2"
    digest = _build_synthetic_conda_archive(archive, mod)
    monkeypatch.setattr(mod, "CONDA_SHA256", digest)
    out_dir = tmp_path / "cli_out"
    rc = mod.main(["--conda-package", str(archive), "--out-dir", str(out_dir)])
    assert rc == 0
    assert (out_dir / mod.WHEEL_NAME).is_file()
