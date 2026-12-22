"""The OpenDDE image, weights and command keep their pins in code, not prose.

Offline. These check the shapes that make a run reproducible are present; they
cannot check that the image runs on a GPU (that takes a paid run).
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess

from tools.opendde import run_pipeline as rp

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_DOCKERFILE = _ROOT / "tools" / "opendde" / "Dockerfile.modal"
_SEEDER = _ROOT / "tools" / "opendde" / "seed_volumes.py"

# linux/amd64 manifest of aurekaresearch/opendde:v2 (index sha256:3d283d2c...),
# read from the Docker Hub registry API on 2026-12-03.
_IMAGE_DIGEST = "sha256:d96da926c7b8d1a8a0f12fab556d5a583db254de8ea0f3c4c5d1fb0dcfca384e"
_HF_REVISION = "eddd563ce96571f784012edd8f045181c8f8627d"


def _dockerfile() -> str:
    return _DOCKERFILE.read_text(encoding="utf-8")


def _seeder() -> str:
    return _SEEDER.read_text(encoding="utf-8")


def test_base_image_is_the_pinned_v2_digest():
    froms = re.findall(r"^FROM\s+(\S+)", _dockerfile(), re.MULTILINE)
    assert froms == [f"aurekaresearch/opendde:v2@{_IMAGE_DIGEST}"], froms


def test_build_gate_requires_opendde_2_0_0():
    assert "assert v == '2.0.0' == opendde.__version__" in _dockerfile()


def test_build_gate_checks_every_flag_the_pipeline_passes(monkeypatch, tmp_path):
    """The `opendde pred --help` grep loop names every long flag we send."""
    cmd = _captured_cmd(monkeypatch, tmp_path, "abag")
    long_flags = {a for a in cmd if a.startswith("--")}
    loop = re.search(r"for f in (.*?); do", _dockerfile(), re.DOTALL)
    assert loop, "flag gate loop not found"
    gated = set(loop.group(1).replace("\\", " ").split())
    assert long_flags <= gated, long_flags - gated


def test_seeder_keeps_the_v1_weights_revision_and_files():
    text = _seeder()
    assert f'_HF_REVISION = "{_HF_REVISION}"' in text
    assert '_CHECKPOINTS = ("opendde.pt", "opendde_abag.pt")' in text


_OPENDDE_TEXT_SUFFIXES = {".py", ".modal", ".json", ".md", ".yaml", ".yml", ".txt", ".sh"}


def test_v2_weights_are_never_named_in_code():
    """Community-licensed v2 checkpoints must never be named anywhere under tools/opendde."""
    opendde_dir = _ROOT / "tools" / "opendde"
    scanned: list[pathlib.Path] = []
    for path in sorted(opendde_dir.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix.lower() not in _OPENDDE_TEXT_SUFFIXES:
            continue
        scanned.append(path)
        assert "opendde_v2" not in path.read_text(encoding="utf-8"), path
    assert _DOCKERFILE in scanned and _SEEDER in scanned


def _captured_cmd(monkeypatch, tmp_path, preset: str) -> list[str]:
    seen: list[list[str]] = []

    def fake_run(cmd, **_kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    monkeypatch.setattr(rp, "OPENDDE_ROOT", "/opt/opendde_root")
    rc = rp.run_opendde(tmp_path / "input.json", tmp_path / "out", preset, 5, 200, 10)
    assert rc == 0 and len(seen) == 1
    return seen[0]


def test_exact_command_general(monkeypatch, tmp_path):
    cmd = _captured_cmd(monkeypatch, tmp_path, "general")
    assert cmd == [
        "opendde", "pred",
        "-i", str(tmp_path / "input.json"),
        "-o", str(tmp_path / "out"),
        "-n", "opendde_v1",
        "--dtype", "fp32",
        "--enable_tf32", "true",
        "--device", "cuda",
        "--need_atom_confidence", "false",
        "--use_msa", "false",
        "--use_template", "false",
        "--use_rna_msa", "false",
        "--sample", "5",
        "--step", "200",
        "--cycle", "10",
    ]


def test_exact_command_abag_adds_only_the_checkpoint_path(monkeypatch, tmp_path):
    general = _captured_cmd(monkeypatch, tmp_path, "general")
    abag = _captured_cmd(monkeypatch, tmp_path, "abag")
    assert abag[: len(general)] == general
    assert abag[len(general):] == [
        "--load_checkpoint_path", os.path.join("/opt/opendde_root", "checkpoint", "opendde_abag.pt"),
    ]


def test_staging_and_backup_dirs_are_not_collected(tmp_path):
    """Upstream's atomic dump leaves .predictions-staging-*/backup-* if killed mid-dump."""
    seed = tmp_path / "opendde_job" / "seed_1"
    for d in ("predictions", ".predictions-staging-abc", ".predictions-backup-def"):
        (seed / d).mkdir(parents=True)
        (seed / d / "opendde_job_sample_0.cif").write_text("data_x\n")
    got = rp.collect_structures(tmp_path)
    assert got == [seed / "predictions" / "opendde_job_sample_0.cif"]
