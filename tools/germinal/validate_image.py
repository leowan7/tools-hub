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
import os
import sys

# /opt/germinal must be importable. The germinal package itself is NOT pip
# installed -- only colabdesign is (`pip install -e /opt/germinal/colabdesign`)
# -- so `germinal.filters` resolves from the path alone. This insert is explicit
# rather than relying on the invocation because `python -I` drops the script's
# own directory from sys.path, and the script lives in /opt while the package
# lives in /opt/germinal, so neither the script dir nor the CWD would supply it.
_ROOT = os.environ.get("GERMINAL_ROOT", "/opt/germinal")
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
#    touched (prep.py lost its IgLM import).
from colabdesign import mk_afdesign_model, clear_mem  # noqa: F401

# 4. germinal's filter module must import with no PyRosetta present. Upstream
#    imports pyrosetta_utils unconditionally at filter_utils.py:17, so this
#    assertion is what proves the shim is wired in rather than bypassed.
from germinal.filters import filter_utils  # noqa: F401

# 5. The replacement scorer must be reachable under the names the shim maps.
from germinal.filters import germinal_pyrosetta_shim as shim
for fn in ("score_interface", "pr_relax", "find_nearby_residues_from_pdb",
           "get_residue_contacts", "align_pdbs", "unaligned_rmsd",
           "get_sap_score"):
    assert hasattr(shim, fn), f"shim is missing {fn}"

# 6. The replacement stack itself. pdbfixer is in this list because it is the
#    one member installed from a git SHA rather than from the index, so the
#    install step resolving is NOT evidence that it imports. Without this the
#    first thing to exercise it would be openmm_relax inside a paid run.
import openmm, freesasa, Bio, pdbfixer  # noqa: F401

# 7. AF2 params must be where the CWD-relative loader will look.
assert os.path.isdir("params"), "params/ missing from the repo root"
assert os.path.isfile("params/params_model_1_multimer_v3.npz"), "AF2 multimer params missing"

# 8. The DSSP binary must be present AND executable. git records it 100755 so a
#    Linux checkout preserves the bit, but a future COPY or archive step can drop
#    it -- and without the bit, Biopython's DSSP wrapper fails on EVERY design at
#    the secondary-structure step, i.e. after the GPU has done the expensive part.
assert os.access("params/dssp", os.X_OK), "params/dssp is missing or not executable"

print("germinal image validation OK")
