"""Regression tests for RFantibody DGL pin and Layer-1 CUDA build checks.

Prevents regressions of the latent `data.dgl.ai` exposure discovered while
fixing RFdiffusion in PR #580: `docker/rfantibody/Dockerfile.modal` previously
pinned `RFANTIBODY_SHA=8fe311415754e0276d1a39c87c57e69c88927a2d` (upstream #89,
pre-RosettaCommons/RFantibody#109), whose `uv.lock` referenced expired
`data.dgl.ai` (NXDOMAIN) and only stayed green in CI because Modal's image
layer cache had not been busted.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_DOCKERFILE = _REPO / "docker" / "rfantibody" / "Dockerfile.modal"
_MODAL_APP = _REPO / "infrastructure" / "modal" / "rfantibody_app.py"

_EXPIRED_DGL_SHA = "8fe311415754e0276d1a39c87c57e69c88927a2d"
_PINNED_SHA = "efe4b9040f051edc229e9318ead586ff76236c9b"
_EXPECTED_WHEEL_SHA256 = (
    "3bcbbc6387ac67d5785353b3b067db49d131f5b455d385cfaa7f4b4a3a4d195d"
)


def _active_dockerfile_text() -> str:
    df_text = _DOCKERFILE.read_text(encoding="utf-8")
    return "\n".join(
        line for line in df_text.splitlines() if not line.lstrip().startswith("#")
    )


def test_rfantibody_dockerfile_pins_post_pr109_sha_without_data_dgl_ai():
    full_text = _DOCKERFILE.read_text(encoding="utf-8")
    active_text = _active_dockerfile_text()

    assert "data.dgl.ai" not in active_text, (
        "docker/rfantibody/Dockerfile.modal must not reference expired "
        "data.dgl.ai in active instructions"
    )
    assert "http://" not in active_text, (
        "docker/rfantibody/Dockerfile.modal must not introduce plain HTTP URLs "
        "in active instructions"
    )

    m = re.search(r"^ARG RFANTIBODY_SHA=([0-9a-f]+)\s*$", active_text, re.M)
    assert m is not None, "ARG RFANTIBODY_SHA must be pinned to a full hex SHA"
    sha = m.group(1)
    assert len(sha) == 40
    assert sha != _EXPIRED_DGL_SHA, (
        "RFANTIBODY_SHA points at pre-#109 commit whose uv.lock references "
        "expired data.dgl.ai"
    )
    assert sha == _PINNED_SHA
    assert _EXPECTED_WHEEL_SHA256 in full_text


def test_rfantibody_dockerfile_enforces_lockfile_and_checks_cuda_dgl_safely():
    active_text = _active_dockerfile_text()

    assert "uv sync --frozen" in active_text, (
        "uv sync --frozen is required so uv installs the locked deps-dgl-2.4.0 "
        "wheel and verifies its SHA-256 hash without re-resolving"
    )
    assert "dgl.__version__ == '2.4.0+cu118'" in active_text
    assert "torch.__version__.split('+')[0] == '2.3.1'" in active_text
    assert "dgl.graph(([0, 1], [1, 2]))" in active_text
    assert "libdgl.so" in active_text
    assert "libgraphbolt_pytorch_2.3.1.so" in active_text
    assert "libdgl_sparse_pytorch_2.3.1.so" in active_text
    assert "libtensoradapter_pytorch_2.3.1.so" in active_text
    assert "'readelf', '-d'" in active_text
    assert "[libcudart.so.11.0]" in active_text

    # Modal's CPU image builder has no host libcuda.so.1; importing
    # dgl.graphbolt or dgl_sparse at build time dlopens libcuda.so.1 and fails.
    assert "import dgl.graphbolt" not in active_text
    assert "dgl, dgl.graphbolt" not in active_text
    assert "built_with_cuda" not in active_text


def test_rfantibody_modal_app_venv_matches_dockerfile():
    active_text = _active_dockerfile_text()
    app_text = _MODAL_APP.read_text(encoding="utf-8")

    assert "RFANTIBODY_DIR=/opt/rfantibody" in active_text
    assert 'ENV PATH="$RFANTIBODY_DIR/.venv/bin:$PATH"' in active_text
    assert "/opt/rfantibody/.venv/bin/python" in app_text
    assert 'docker/{_TOOL}/Dockerfile.modal' in app_text
