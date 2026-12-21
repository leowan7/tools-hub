"""Build-time validation for the germinal image. Run from /opt/germinal.

A FILE, not a heredoc in the Dockerfile. Classic Docker's parser treats the
lines after ``RUN python - <<'EOF'`` as new Dockerfile instructions unless the
file opts into BuildKit heredocs with a ``# syntax=`` directive, which no image
in this repo does -- every other one validates with ``python3 -c`` one-liners
(tools/af2/Dockerfile.modal:95-97). A wall of one-liners cannot carry the
reasoning below, so this is a file.

Exits non-zero on the first failed assertion, which fails the build on the CPU
builder before any GPU is paid for.
"""

import importlib
import importlib.metadata
import os
import sys

# /opt/germinal must be importable. The germinal package itself is NOT pip
# installed -- only colabdesign is (`pip install -e /opt/germinal/colabdesign`)
# -- so `germinal.filters` resolves from the path alone. This insert is explicit
# rather than relying on the invocation because `python -I` drops the script's
# own directory from sys.path, and the script lives in /opt while the package
# lives in /opt/germinal, so neither the script dir nor the CWD would supply it.
_ROOT = os.environ.get("GERMINAL_ROOT", "/opt/germinal")
_FBC_ROOT = os.environ.get("FREEBINDCRAFT_ROOT", "/opt/freebindcraft")
_CHAI_DIR = os.environ.get("CHAI_DOWNLOADS_DIR", "/opt/chai_downloads")
sys.path.insert(0, _ROOT)
os.chdir(_ROOT)

# 1. THE LICENCE GUARD. These two must NOT be importable. If either resolves,
#    the image carries non-commercial code and must not be published or run.
for forbidden in ("pyrosetta", "iglm"):
    try:
        importlib.import_module(forbidden)
    except ImportError:
        pass
    else:
        sys.exit(f"FATAL: {forbidden} is importable; the licence patches did not take")

# 2. haiku must import at module scope. The proteina incident was 0.0.17
#    hoisting jax.core.take_current_trace to module scope against a jax that
#    lacked it: import raised, ColabDesign imports haiku, so every design run
#    died before reading its target with the full GPU startup billed.
import haiku
import jax
assert jax.__version__ == "0.5.3", jax.__version__
assert haiku.__version__ == "0.0.13", haiku.__version__

# 3. ColabDesign must import, which is what pulls haiku and what the patches
#    touched (prep.py lost its IgLM import), plus AbMPNN's model loader.
from colabdesign import mk_afdesign_model, clear_mem  # noqa: F401
from colabdesign.mpnn import mk_mpnn_model  # noqa: F401

# 3b. Exercise _NoAntibodyLM.get_ablm_grad with both call-site input types
#     (the aux["seq"] dict from design.py:342 and the 2-D one-hot array from
#     design.py:703/711) and verify it merges cleanly through
#     normalize_ablm_grad and pcgrad.
import numpy as _np
from colabdesign.af.prep import _NoAntibodyLM
from colabdesign.af.design import normalize_ablm_grad, pcgrad
_no_lm = _NoAntibodyLM()
_g_dict, _ll_dict = _no_lm.get_ablm_grad(
    {"logits": _np.ones((1, 131, 20), dtype=_np.float32)}
)
assert _g_dict.shape == (131, 20) and _g_dict.dtype == _np.float32 and _ll_dict == 0.0
_g_arr, _ll_arr = _no_lm.get_ablm_grad(_np.zeros((131, 20), dtype=_np.float32), method="pll")
assert _g_arr.shape == (131, 20) and _g_arr.dtype == _np.float32 and _ll_arr == 0.0
_af_grad = _np.ones((1, 131, 20), dtype=_np.float32)
_norm_grad = normalize_ablm_grad(_g_dict, _af_grad)
_merged_grad, _, _ = pcgrad(_af_grad[0], _norm_grad)
assert _merged_grad.shape == (1, 131, 20) and _np.allclose(_merged_grad, _af_grad)

# 4. germinal's filter module must import with no PyRosetta present. Upstream
#    imports pyrosetta_utils unconditionally at filter_utils.py:17, so this
#    assertion is what proves the shim is wired in rather than bypassed.
from germinal.filters import filter_utils  # noqa: F401

# 5. The replacement scorer must be reachable under the names the shim maps,
#    AND the lazy FreeBindCraft bridge must actually import cleanly with
#    FreeSASA active (not silently falling back to Biopython SASA).
from germinal.filters import germinal_pyrosetta_shim as shim
for fn in ("score_interface", "pr_relax", "find_nearby_residues_from_pdb",
           "get_residue_contacts", "align_pdbs", "unaligned_rmsd",
           "get_sap_score"):
    assert hasattr(shim, fn), f"shim is missing {fn}"
fbc = shim._freebindcraft()
for fn in ("pr_alternative_score_interface", "openmm_relax_subprocess"):
    assert hasattr(fbc, fn), f"FreeBindCraft pr_alternative_utils is missing {fn}"
assert getattr(fbc, "_HAS_FREESASA", False) is True, (
    "FreeBindCraft failed to import freesasa; SASA scoring would silently fall back"
)

# 6. The replacement stack itself, including OpenMM's CUDA 12 plugin and
#    OpenCL ICD. pdbfixer is installed from a git SHA rather than PyPI, so
#    unconditional import here is what proves it imports on the CPU builder.
#    Note: libcuda.so.1 is absent on the GPU-less CPU builder, so we verify
#    OpenMM-CUDA-12 metadata and libOpenMMCUDA.so on disk rather than calling
#    Platform.getPlatformByName('CUDA') at build time.
import openmm, freesasa, Bio, pdbfixer  # noqa: F401
assert importlib.metadata.version("openmm") == "8.6.1", importlib.metadata.version("openmm")
assert importlib.metadata.version("OpenMM-CUDA-12") == "8.6.1", (
    importlib.metadata.version("OpenMM-CUDA-12")
)
_cuda_plugin = os.path.join(
    openmm.version.openmm_library_path, "plugins", "libOpenMMCUDA.so"
)
assert os.path.isfile(_cuda_plugin), f"OpenMM CUDA plugin missing at {_cuda_plugin}"
assert os.path.isfile("/etc/OpenCL/vendors/nvidia.icd"), "OpenCL nvidia.icd missing"

# 7. FreeBindCraft helper binaries and data files. Without executable `sc`,
#    _calculate_shape_complementarity silently returns a hardcoded 0.70, making
#    the interface_shape_comp >= 0.6 filter inert.
assert os.access(os.path.join(_FBC_ROOT, "functions", "sc"), os.X_OK), (
    "FreeBindCraft functions/sc is missing or not executable"
)
assert os.access(os.path.join(_FBC_ROOT, "functions", "FASPR"), os.X_OK), (
    "FreeBindCraft functions/FASPR is missing or not executable"
)
assert os.path.isfile(os.path.join(_FBC_ROOT, "functions", "dun2010bbdep.bin")), (
    "FreeBindCraft FASPR rotamer library dun2010bbdep.bin missing"
)
assert os.path.isfile(os.path.join(_FBC_ROOT, "functions", "freesasa_naccess.cfg")), (
    "FreeBindCraft freesasa_naccess.cfg missing"
)
assert not os.path.exists(os.path.join(_FBC_ROOT, "functions", "DAlphaBall.gcc")), (
    "unlicensed DAlphaBall.gcc still present under FreeBindCraft"
)

# 8. AF2 params, AbMPNN weights, and executable DSSP binary must be present.
assert os.path.isdir("params"), "params/ missing from the repo root"
assert os.path.isfile("params/params_model_1_multimer_v3.npz"), "AF2 multimer params missing"
assert os.path.isfile("colabdesign/colabdesign/mpnn/weights_abmpnn/abmpnn.pkl"), (
    "AbMPNN weights missing"
)
assert os.access("params/dssp", os.X_OK), "params/dssp is missing or not executable"

# 9. All 8 baked Chai-1 artifacts must exist and be non-empty in CHAI_DOWNLOADS_DIR
#    so a cold container never spends billed GPU time downloading checkpoints.
_CHAI_REQUIRED = (
    "conformers_v1.apkl",
    os.path.join("models_v2", "feature_embedding.pt"),
    os.path.join("models_v2", "bond_loss_input_proj.pt"),
    os.path.join("models_v2", "token_embedder.pt"),
    os.path.join("models_v2", "trunk.pt"),
    os.path.join("models_v2", "diffusion_module.pt"),
    os.path.join("models_v2", "confidence_head.pt"),
    os.path.join("esm", "traced_sdpa_esm2_t36_3B_UR50D_fp16.pt"),
)
for rel in _CHAI_REQUIRED:
    full = os.path.join(_CHAI_DIR, rel)
    assert os.path.isfile(full) and os.path.getsize(full) > 0, (
        f"baked Chai-1 artifact missing or empty: {full}"
    )

print("germinal image validation OK")
