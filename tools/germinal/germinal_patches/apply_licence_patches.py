"""Strip non-commercial dependencies from a germinal checkout, in place.

Run at IMAGE BUILD TIME against /opt/germinal. Exact-string edits with a
per-edit assertion, deliberately not unified diffs: a .patch fails on a
whitespace change in a way that reads like a merge conflict, while a failed
assertion here names the string that moved. Every edit is checked, and the
script exits non-zero if any did not apply -- a silent no-op would leave an
image that still contains academic-only code while the Dockerfile's comments
claim it does not.

Written against germinal 1e1c1a5b79884ae45abae030c9df90d9423a990a. Bumping
GERMINAL_SHA means re-reading every string below.

What it removes and why: docs/scoping/GERMINAL-SCOPE-2026-12-16.md section 3.
  PyRosetta  non-commercial, plus a licensor prohibition on serving it to
             third parties; supplies germinal's whole interface-scoring layer
  IgLM       JHU academic licence, non-commercial; imported unconditionally at
             two sites regardless of what ablm_model says
"""

from __future__ import annotations

import pathlib
import shutil
import sys

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/germinal")

# (path, old, new, why)
EDITS: list[tuple[str, str, str, str]] = [
    # ---------------------------------------------------------------- PyRosetta
    (
        "run_germinal.py",
        "import pyrosetta as pr\n",
        "",
        "entrypoint's top-level PyRosetta import",
    ),
    (
        "run_germinal.py",
        """    io.save_run_config(run_settings, target_settings)
    # initialize pyrosetta
    pr.init(
        f"-ignore_unrecognized_res -ignore_zero_occupancy -mute all "
        f"-holes:dalphaball {run_settings['dalphaball_path']} "
        f"-corrections::beta_nov16 true -relax:default_repeats 1"
    )
""",
        """    io.save_run_config(run_settings, target_settings)
    # PyRosetta init removed: this build scores with
    # germinal/filters/germinal_pyrosetta_shim.py instead. The -holes:dalphaball
    # flag went with it, which is why params/DAlphaBall.gcc is not shipped --
    # that binary carries no licence statement anywhere upstream and was
    # reachable only through this call.
""",
        "pr.init() block",
    ),
    (
        # Keep the module ALIAS so every call site downstream is untouched. The
        # shim deliberately exposes the same names; redirecting here rather than
        # rewriting ~10 call sites keeps this fork diffable against upstream.
        "germinal/filters/filter_utils.py",
        "from germinal.filters import af3, chai, protenix, pDockQ, pyrosetta_utils\n",
        "from germinal.filters import af3, chai, protenix, pDockQ\n"
        "from germinal.filters import germinal_pyrosetta_shim as pyrosetta_utils\n",
        "redirect pyrosetta_utils to the shim",
    ),
    # --------------------------------------------------------------------- IgLM
    (
        "germinal/filters/filter_utils.py",
        "from iglm import IgLM\n",
        "# IgLM import removed (JHU academic licence, non-commercial). get_iglm_ll\n"
        "# below is unreachable while ablm_model is not \"iglm\"; the stub keeps the\n"
        "# name bound so the module still imports, and fails loudly rather than\n"
        "# silently scoring if a config ever selects it.\n"
        "def IgLM(*_args, **_kwargs):  # noqa: N802 - matches the removed class\n"
        "    raise RuntimeError(\n"
        "        'IgLM is not available in this build: JHU academic licence, '\n"
        "        'non-commercial. Set ablm_model to \"none\".'\n"
        "    )\n",
        "filter_utils IgLM import",
    ),
    (
        "colabdesign/colabdesign/af/prep.py",
        "from colabdesign.iglm.model import CustomIgLM\n",
        "# CustomIgLM import removed (IgLM is JHU academic-only). This import was\n"
        "# UNCONDITIONAL and on the path of every run via mk_afdesign_model, so it\n"
        "# loaded academic-only code even with ablm_model: \"ablang\". prep_iglm is\n"
        "# unreachable while ablm_model is not \"iglm\".\n"
        "def CustomIgLM(*_args, **_kwargs):  # noqa: N802 - matches the removed class\n"
        "    raise RuntimeError(\n"
        "        'IgLM is not available in this build: JHU academic licence, '\n"
        "        'non-commercial. Set ablm_model to \"none\".'\n"
        "    )\n"
        "\n"
        "\n"
        "class _NoAntibodyLM:\n"
        '    \"\"\"Stand-in for an antibody language model when there is none.\n'
        "\n"
        "    REQUIRED, not cosmetic. _prep_binder's dispatch raises ValueError on\n"
        "    any ablm_model that is not 'iglm' or 'ablang', and this build can use\n"
        "    neither (IgLM is academic-only; the ablang1-heavy VHH weights state no\n"
        "    terms at all). Without this stand-in every run would die in design prep\n"
        "    AFTER the GPU had started and been billed.\n"
        "\n"
        "    Skipping the prep instead is not an option: design.py calls\n"
        "    self.ablm_model.get_ablm_grad UNCONDITIONALLY at its lines 342, 703 and\n"
        "    711 -- every gradient step and every mutation try -- so an unset\n"
        "    attribute raises there instead.\n"
        "\n"
        "    Returning a zero gradient is safe rather than merely quiet:\n"
        "    normalize_ablm_grad (design.py:40-42) tests the gradient's norm against\n"
        "    _ABLM_NORM_EPS and returns zeros_like for anything below it, so no\n"
        "    division by a zero norm happens. A log-likelihood of 0.0 contributes\n"
        "    nothing to the mutation-acceptance loss, which is\n"
        "    `loss - ablm_scale[-1] * lm_ll`: equal for every candidate, so it\n"
        "    cancels out of the comparison rather than biasing it.\n"
        "\n"
        "    This is a REAL CAPABILITY LOSS. Humanness steering is one of the\n"
        "    preprint's contributions and upstream's ablm_scale values were tuned\n"
        '    with it on. Revisit if OPIG ever states terms for those weights.\n'
        '    \"\"\"\n'
        "\n"
        "    is_scfv = False\n"
        "    ablm_method = None\n"
        "\n"
        "    def get_ablm_grad(self, seq, method=None):\n"
        "        import numpy as _np\n"
        "\n"
        "        arr = seq['logits'] if isinstance(seq, dict) else seq\n"
        "        arr = _np.asarray(arr, dtype=_np.float32)\n"
        "        if arr.ndim == 3 and arr.shape[0] == 1:\n"
        "            arr = arr[0]\n"
        "        return _np.zeros_like(arr), 0.0\n",
        "ColabDesign prep.py IgLM import",
    ),
    (
        # THE DISPATCH ITSELF. Upstream accepts only "iglm" and "ablang" and
        # raises on everything else, so the hosted config's ablm_model: "none"
        # would kill every run. Adding the branch is what makes "none" a real
        # option rather than a value that merely looks inert.
        "colabdesign/colabdesign/af/prep.py",
        """    if ablm_model == "iglm":
      self.prep_iglm(lens, **kwargs)
    elif ablm_model == "ablang":
      self.prep_ablang(lens, **kwargs)
    else:
      raise ValueError(f"Invalid ablm_model: {ablm_model}")""",
        """    if ablm_model == "iglm":
      self.prep_iglm(lens, **kwargs)
    elif ablm_model == "ablang":
      self.prep_ablang(lens, **kwargs)
    elif ablm_model in (None, "none", "None", ""):
      # No antibody language model. See _NoAntibodyLM above for why a
      # stand-in object is needed rather than simply skipping the prep.
      self.ablm_model = _NoAntibodyLM()
    else:
      raise ValueError(f"Invalid ablm_model: {ablm_model}")""",
        "accept ablm_model=none in the prep dispatch",
    ),
    (
        # germinal ADDED this dependency to the vendored ColabDesign; upstream
        # ColabDesign v1.1.3 does not declare it. Left in, `pip install -e`
        # reinstalls the package this fork exists to remove.
        "colabdesign/setup.py",
        "'matplotlib', 'iglm'],",
        "'matplotlib'],",
        "drop iglm from vendored ColabDesign install_requires",
    ),
]

# Files deleted outright. pyrosetta_utils.py has ~20 top-level
# `from pyrosetta.rosetta...` imports; nothing imports it once the redirect
# above lands, and leaving it would trip the Dockerfile's own grep guard.
DELETE = [
    "germinal/filters/pyrosetta_utils.py",
    "params/DAlphaBall.gcc",
    # Upstream's own environment checker; it imports pyrosetta at its line 75 to
    # report whether the install is complete. Useless in a built image -- the
    # Dockerfile's own validation layer checks more, and checks the right things
    # -- and it would otherwise trip that layer's grep guard.
    "validate_install.py",
]

# Directories deleted whole. colabdesign/iglm/ is the vendored IgLM wrapper;
# model.py:1 is a bare `from iglm import IgLM`, so the package cannot be left in
# place even though nothing imports it once prep.py is patched.
DELETE_TREES = [
    "colabdesign/colabdesign/iglm",
]


def main() -> int:
    failures: list[str] = []

    for relative, old, new, why in EDITS:
        path = ROOT / relative
        if not path.exists():
            failures.append(f"{relative}: file missing ({why})")
            continue
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            failures.append(
                f"{relative}: expected exactly 1 occurrence for {why!r}, found {count}"
            )
            continue
        path.write_text(text.replace(old, new), encoding="utf-8")
        print(f"patched {relative}: {why}")

    for relative in DELETE:
        path = ROOT / relative
        if path.exists():
            path.unlink()
            print(f"deleted {relative}")
        else:
            # Not a failure: upstream may drop a file. Printed so a bump that
            # removes one is visible in the build log.
            print(f"note: {relative} was already absent")

    for relative in DELETE_TREES:
        path = ROOT / relative
        if path.is_dir():
            shutil.rmtree(path)
            print(f"deleted tree {relative}")
        else:
            print(f"note: {relative} was already absent")

    # Final sweep: nothing may still import what was removed. This is what
    # caught validate_install.py and colabdesign/iglm/model.py, neither of which
    # was on the call path the scope document mapped -- so the sweep is load
    # bearing, not decorative.
    for path in ROOT.rglob("*.py"):
        body = path.read_text(encoding="utf-8", errors="replace")
        relative = path.relative_to(ROOT)
        if "import pyrosetta" in body:
            failures.append(f"{relative}: still imports pyrosetta")
        for needle in ("from iglm import", "import iglm\n", "from colabdesign.iglm"):
            if needle in body:
                failures.append(f"{relative}: still imports iglm ({needle.strip()})")
        if ("filters import" in body and "pyrosetta_utils" in body
                and "germinal_pyrosetta_shim as pyrosetta_utils" not in body):
            failures.append(f"{relative}: still imports pyrosetta_utils")

    if failures:
        print("\nLICENCE PATCHES FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    print("licence patches applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
