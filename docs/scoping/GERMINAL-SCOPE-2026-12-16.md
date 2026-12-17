# Germinal — research and scoping pass, 2026-12-16

Upstream: [SantiagoMille/germinal](https://github.com/SantiagoMille/germinal), Apache-2.0,
312 stars, last push 2026-04-24. Preprint:
[Mille-Fragoso et al., bioRxiv 2025](https://www.biorxiv.org/content/10.1101/2025.09.19.677421v1),
"Efficient generation of epitope-targeted de novo antibodies with Germinal".

Status of this document: **SCOPING, not a plan of record.** Sections 1, 6, 7 and 8 are
derived from files in this repo and are citable. Sections 2, 3, 4 and 5 are filled from
two read-only research passes over the upstream repository and from licence sources; each
claim there carries its evidence or is marked UNKNOWN.

---

## 0. Recommendation in one line

**Build it, with FreeBindCraft pinned to its last MIT commit as the PyRosetta
replacement.** Germinal's scoring file is BindCraft's scoring file, so the replacement
BindCraft already has on this hub drops into it — recovering the filter cascade rather
than abandoning it. Two pieces still need writing (two epitope-proximity functions and a
five-line IgLM import patch), and the published thresholds need re-checking against the
replacement's scales rather than copying. Section 3A is the finding; section 9 Q1 is
what is left for Leo.

---

## 1. Where Germinal would sit in a catalog we already sell

`shared/tools_catalog.py::_TOOL_CATEGORIES` puts eight tools in the band
**"Make new binders for my target"**. Four of them already produce an antibody or
antibody-like binder:

| Slug | What it designs | Scaffold | Scoring it ships with |
|---|---|---|---|
| `rfantibody` | VHH against named hotspots | nanobody | RF2 pAE / ipAE / pLDDT (`shared/result_columns.py:29`) |
| `iggm` | antibody + nanobody, diffusion | Fv / VHH | own confidence; relax forced off (`tools/iggm/__init__.py:389`) |
| `esmfold2-design` | minibinder, scFv | scFv | ESMFold2 inversion scores |
| `boltzgen` | binder, sugar-tolerant targets | mini-protein | — |

Germinal's distinguishing claims, from the preprint abstract and README, are that it is
(a) epitope-targeted by construction rather than by filtering, (b) experimentally
validated for nanobodies, and (c) shipped with the exact filter cascade the paper used.
Against `rfantibody` — the closest thing we sell — the difference is the generator:
RFantibody diffuses a backbone onto a framework, Germinal hallucinates through
AlphaFold2 and then redesigns CDRs with AbMPNN.

**It is already hosted commercially by a competitor.** `docs/PRODUCT-PLAN.md:118` lists
Ariax Bio's catalog as "BindCraft, BoltzGen, Germinal, FreeBindCraft". That is evidence
about the market, not about our licence position; section 3 settles the latter.

---

## 2. What Germinal is, stage by stage

One GPU, one trajectory at a time, strictly serial (`run_germinal.py:61` is a plain
`for i in range(max_trajectories)`). Per trajectory:

| Stage | What runs | Where | Cost |
|---|---|---|---|
| 1. Hallucinate | ColabDesign AF2-multimer, three phases (logits → softmax → PSSM semigreedy), hotspot-biased, CDR positions fixed by `cdr_lengths`/`fw_lengths` | `germinal/design/design.py:43-441` | dominant; README:509 quotes 2-8 min/trajectory on an H100 80GB, +50% on 40 GB or for scFv |
| 2. Redesign CDRs | AbMPNN samples `num_seqs` (40) sequences in a **spawned child process**, dedups, keeps the best `max_mpnn_sequences` (4) | `germinal/filters/redesign.py:265-317` | seconds to ~1 min |
| 3. Cofold + filter | Chai / AF3 / Protenix re-folds the complex, PyRosetta FastRelax, then ~53 metrics evaluated against a threshold list. Runs **twice** per trajectory: once on the hallucination, once per redesigned sequence | `germinal/filters/filter_utils.py:21-333` | predictor-dominated |

Three structural facts that shape the wrapper:

- **No checkpointing.** Killed mid-trajectory, the in-flight design is lost entirely — no
  row is written until after the initial-filter decision (`run_germinal.py:173`).
  Everything already finished stays on disk, so save-as-you-go streaming is viable and a
  cancel is never total loss.
- **The hallucination model is cached on the function object**
  (`germinal_design._af_model`, `design.py:112-147`) to dodge JAX recompilation, so
  trajectory 1 pays a compile cost the rest do not. Budget a warm-up.
- **Zero accepted designs is a legitimate outcome.** README:511 quotes roughly one
  passing design per GPU hour. The stop conditions are re-read from disk each iteration
  (`germinal/utils/io.py:388-434`), so the loop runs to `max_trajectories` whether or not
  anything passes.

### The trap that decides the backend

With `structure_model: "chai"`, **no design can ever be accepted.**
`run_structure_prediction` initialises `ipsae = None` (`filter_utils.py:608`) and the chai
branch (`:622-650`) never sets it, so `compute_pdockq_and_lis:782-788` leaves
`pDockQ2 = None`, and `evaluate_filters` fails a `None` metric closed (`:476-490`). Every
shipped final-filter YAML contains `pdockq2`. The shipped multi-chain example is in
exactly this configuration. Any hosted service on the chai backend must delete `pdockq2`
and `ipsae` from the final set or compute ipSAE itself.

---

## 3. Licence position

**Verdict: Germinal as shipped cannot be hosted commercially, and the blocker is the
scoring layer, not the design engine.** Full audit with blob SHAs and quoted terms:
`C:\Users\lab\AppData\Local\Temp\claude\s\771024697630\scratchpad\germinal-licence-audit.md`
(scratch — copy anything load-bearing into this repo before the session ends).

### Clear for a paid, customer-facing tool

| Component | Licence | Note |
|---|---|---|
| germinal's own code | Apache-2.0 | `LICENSE` blob `261eeb9e9f8b` |
| vendored `colabdesign/` | **Beer-Ware Rev 42** | `colabdesign/LICENSE.txt` blob `43a66aa26ca6`; maximally permissive. Not MIT — section 3's bullet below, inherited from the 2026-12-08 audit, is wrong on this point |
| AF2 / AF2-multimer parameters | CC BY 4.0 | attribution required; the CC BY legalcode ships in-repo at `params/LICENSE` |
| Chai-1 (`chai-lab==0.6.1`) | **Apache-2.0, code *and* weights** | verified at the pinned tag; the older Chai Community Licence was non-commercial, so the tag matters |
| Protenix v1 (`protenix_base_default_v1.0.0`) | Apache-2.0, code and parameters | **v2 checkpoints are proprietary — never switch `protenix_model_name`** |
| ProteinMPNN weights | MIT | not on the default path |
| `params/dssp` | BSD-2-Clause | plain subprocess, survives a PyRosetta removal |
| AbMPNN weights | CC BY 4.0 on the Zenodo original | **provenance caveat below** |

### Blocked

1. **PyRosetta — blocked twice over, and no off-switch exists.**
   `grep -rniE "no_pyrosetta|use_pyrosetta|skip_relax|disable_relax"` over the whole repo
   returns **zero** hits; `multi_relax` is not an off-switch because both of its branches
   call PyRosetta. The UW licence is non-commercial, and its definition of
   "Non-Commercial User" excludes "any use by, for, or on behalf of an entity organized
   for profit" — **so internal use at Ranomics is blocked too, and the staff-flag rollout
   in section 8 buys no legal cover.** Separately, the RosettaCommons licensing FAQ
   carves out "serving software that uses Rosetta or makes Rosetta accessible to third
   parties" as not permitted even *with* a commercial licence, pending a conversation
   with UW CoMotion. Buying the licence does not by itself clear a self-serve web tool.
2. **IgLM — JHU academic licence, non-commercial, and it loads on every run regardless of
   config.** Two unconditional top-level imports:
   `colabdesign/colabdesign/af/prep.py:16` (reached from `mk_afdesign_model`) and
   `germinal/filters/filter_utils.py:14`. Germinal also *added* `'iglm'` to the vendored
   ColabDesign's `install_requires`. Setting `ablm_model: "ablang"` stops IgLM weights
   from loading but does not stop the package importing. Remediation is small — make the
   two imports lazy, drop the dependency — roughly five lines across four files.
3. **AlphaFold 3 weights** — non-commercial, non-transferable, non-sublicensable, and
   "only available for non-commercial use by, or on behalf of, non-commercial
   organizations". A config choice, so simply never selected. Note this is the backend
   **every published filter threshold is calibrated against** (README:515).
4. **`params/DAlphaBall.gcc`** — no licence statement found anywhere, including upstream
   in Rosetta and in BindCraft (byte-identical blob `27b120a3089b` in both). Reachable
   only through `pr.init(-holes:dalphaball)`, so it leaves with PyRosetta.

### What dies with PyRosetta — verified, and worse than the audit first reported

The audit listed `binder_near_hotspot` and `cdr3_hotspot_contacts` as surviving. **They do
not.** `compute_hotspot_proximity` routes through
`pyrosetta_utils.find_nearby_residues_from_pdb`, which opens the structure with
`pose_from_pdb`, and `get_residue_contacts` additionally calls `pose.get_hbonds()` — both
pure PyRosetta (read directly off the clone, `germinal/filters/pyrosetta_utils.py:781,915`).

So a PyRosetta-free Germinal loses **every epitope-contact check**, on top of the whole
physics layer: `interface_shape_comp`, `interface_hbonds`, `interface_dG`,
`interface_dSASA`, `interface_packstat`, buried-unsat H-bonds, `surface_hydrophobicity`,
`interface_hydrophobicity`, `binder_score`, `sap_score`/`cdr_sap`, `sc_rmsd`,
`binder_near_hotspot`, `cdr3_hotspot_contacts`, `cdr_hotspot_contacts`, and `clashes` as
reported (it is measured on the relaxed structure only PyRosetta produces).

Surviving, on the chai backend, after `pdockq2`/`ipsae` also go:

| Stage | Filters left |
|---|---|
| initial | `percent_interface_cdr` |
| final | `percent_interface_cdr`, `external_plddt`, `external_iptm`, `external_ptm`, `external_pae` |

That is confidence metrics plus one CDR-fraction check. The hotspot bias still steers the
AF2 hallucination (ColabDesign side, Beer-Ware, clean), so designs are still *aimed* at
the epitope — but nothing verifies they hit it. **The epitope targeting Germinal is sold
on becomes unverified in the clean build.** That is why section 6A stops being a
nice-to-have and becomes the product.

## 3A. The FreeBindCraft route — this is the answer to the PyRosetta block

Leo's observation, 2026-12-16: BindCraft had this exact problem and FreeBindCraft was the
workaround. It applies here more directly than the audit's framing suggested, because
**germinal's PyRosetta code IS BindCraft's PyRosetta code** —
`germinal/filters/pyrosetta_utils.py` is self-described as "PyRosetta utility functions
from BindCraft". FreeBindCraft's replacements therefore target the same functions, not
merely the same kind of function.

### What the replacement covers

`functions/pr_alternative_utils.py` provides `pr_alternative_score_interface(pdb_file,
binder_chain, target_chain, sasa_engine)` — the same signature shape as germinal's
`score_interface` — and `openmm_relax` / `openmm_relax_subprocess` in place of
`pr_relax`. Our own BindCraft Dockerfile records the substitution stack: OpenMM for
relaxation, `sc-rs` (Rust) for shape complementarity, FreeSASA + Biopython for SASA and
interface analysis (`llm-proteinDesigner/docker/bindcraft/Dockerfile:1-6`).

Returned keys, read at the pinned commit, against the four PyRosetta-derived metrics in
`configs/filter/final/vhh.yaml`:

| germinal filter key | FreeBindCraft key | Covered |
|---|---|---|
| `interface_shape_comp` | `interface_sc` | yes, computed (sc-rs) |
| `interface_hbonds` | `interface_interface_hbonds` | **NO — constant 5** |
| `surface_hydrophobicity` | `surface_hydrophobicity` | yes, computed (SASA) |
| `interface_hydrophobicity` | `interface_hydrophobicity` | yes, computed |

**CORRECTION, 2026-12-16, after reading the replacement's source rather than its
key list.** An earlier version of this table said all four were covered. They are
not. FreeBindCraft computes six of its fourteen returned metrics and
**hardcodes the other eight as constants chosen to pass BindCraft's own
filters**, each with a comment in `pr_alternative_utils.py:577-584` saying so:

| key | value | FreeBindCraft's own comment |
|---|---|---|
| `interface_interface_hbonds` | `5` | "passes >= 3 (active filter)" |
| `interface_delta_unsat_hbonds` | `1` | "passes <= 4 (active filter)" |
| `binder_score` | `-1.0` | "passes <= 0 (active filter)" |
| `interface_dG` | `-10.0` | "passes <= 0 (active filter)" |
| `interface_packstat` | `0.65` | "informational (no active filter)" |
| `interface_hbond_percentage` | `60.0` | "informational" |
| `interface_delta_unsat_hbonds_percentage` | `0.0` | "informational" |
| `interface_dG_SASA_ratio` | `0.0` | "informational" |

Genuinely measured: `interface_sc`, `surface_hydrophobicity`, `interface_dSASA`,
`interface_fraction`, `interface_hydrophobicity`, `interface_nres`.

Two consequences, and neither is optional:

1. **`interface_hbonds >= 3` must be DELETED from the final filter set, not
   inherited.** Left in, it receives a constant 5 and passes every design for
   ever -- an inert gate that reads on the page as an enforced one. That is the
   exact failure the `guards-that-certify-false` memory names.
2. **No synthetic key may reach a customer.** germinal looks all fourteen up
   with a direct subscript, so the shim cannot omit them without raising
   KeyError. It passes them through and names them in
   `SYNTHETIC_INTERFACE_KEYS`; `run_pipeline.py` strips exactly that set from
   every candidate row before it is shipped, so a constant cannot be rendered
   as a measurement.

So the recovered filter stack is **three real interface gates, not four**:
shape complementarity, surface hydrophobicity and interface hydrophobicity --
plus the confidence metrics, plus the two epitope-contact checks written here.
That is still far more than the confidence-only subset section 3 arrived at, and
it is what the thresholds get re-checked against on rung 3.

It also returns `binder_score`, `interface_packstat`, `interface_fraction`,
`interface_nres`, `interface_hbond_percentage`, `interface_delta_unsat_hbonds` and its
percentage. `openmm_relax` restores the relaxed structure, which is what `clashes` is
measured on and what `sc_rmsd` needs before its Biopython alignment. So the earlier
conclusion in section 3 — that only confidence metrics and one CDR-fraction check survive
— **is superseded for every metric in the table above.**

### The licence, and why it must be pinned

FreeBindCraft was relicensed to **Elastic License 2.0 on 2026-11-19** (commit
`c1fcd0e52316`), whose first limitation prohibits providing the software "to third
parties as a hosted or managed service". Taking it from HEAD today is therefore blocked
for exactly our use.

Its parent, **`5a469149aae9` (2026-11-16), is the last MIT commit** — verified by reading
`LICENSE` at that ref, which is an unmodified copy of BindCraft's MIT licence. A relicence
is not retroactive, so that version remains available under MIT. **Pin to
`5a469149aae9`.**

**DECIDED — Leo, 2026-12-16: "Lock the version."** The full SHA to pin is
`5a469149aae943139b47ac9c61eb1f8818c4a939`. Two build-time preconditions were
checked at that ref before the decision was recorded, because pinning BACKWARDS
can break a build that HEAD satisfies:

- `functions/pr_alternative_utils.py` exists there and exports
  `pr_alternative_score_interface` and `openmm_relax` (the key list in the table
  above was read at this ref, not at HEAD).
- `install_bindcraft.sh` at that ref dispatches Linux builds through
  `install_linux.sh "$@"`, and `install_linux.sh` accepts all three flags our
  Dockerfiles pass -- `--pkg_manager`, `--cuda` and `--no-pyrosetta`. The macOS
  branch above it accepts only the pyrosetta flags, but no image of ours takes
  that branch.

`--depth 1` cannot check out an arbitrary commit, so the clone becomes an
`init` + `fetch --depth 1 origin <sha>` + `checkout FETCH_HEAD`, which keeps the
shallow fetch. The BindCraft side of this lands in llm-proteinDesigner, not
here; Germinal's own container carries the same pin.

This also closes a live exposure on a tool we already sell.
`llm-proteinDesigner/docker/bindcraft/Dockerfile.modal:46` clones FreeBindCraft with an
unpinned `git clone --depth 1`, so the **next rebuild of the production BindCraft image
pulls ELv2** — the open question `docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md:36-55`
records and says is a reason not to rebuild that image casually. Pinning fixes BindCraft
and unblocks Germinal in one change. (Upstream is still active — `pushed_at`
2026-12-16 — so the unpinned clone is not a theoretical risk.)

### What this does NOT fix

1. **IgLM.** A separate blocker with nothing to do with Rosetta: JHU academic licence,
   non-commercial, imported unconditionally at
   `colabdesign/colabdesign/af/prep.py:16` and `germinal/filters/filter_utils.py:14`
   whatever `ablm_model` says. Still needs the five-line patch.
2. **The two epitope-proximity functions.** `find_nearby_residues_from_pdb` and
   `get_residue_contacts` are germinal's own additions, not BindCraft's, and they use
   `pose_from_pdb` and `pose.get_hbonds()` directly. FreeBindCraft has no drop-in for
   these, so they are rewritten against Biopython — the one genuinely new piece of work,
   and small. They are what `binder_near_hotspot` and `cdr3_hotspot_contacts` depend on,
   i.e. the epitope verification, so they are not optional.
3. **AbLang1-heavy weights** on the VHH path — unrelated to Rosetta, still UNKNOWN.
4. **`interface_dG` and `interface_dG_SASA_ratio` are RETURNED, as constants.**
   Corrected 2026-12-16 against the CORRECTION table above, which this item used to
   contradict: an earlier version said all three of `interface_dG`, `interface_dSASA`
   and `interface_dG_SASA_ratio` were absent from the returned key set. They are all
   three present. `interface_dSASA` is genuinely MEASURED. The other two are hardcoded
   (`-10.0` and `0.0`), so the loss is not that they are missing — it is that a number
   arrives under a name a customer would read as a measurement. That is what
   `SYNTHETIC_INTERFACE_KEYS` names and what `run_pipeline.py` strips, and it is why no
   filter config may gate on them. None of the three appears in germinal's VHH filter
   sets, so no filter needs them either way.

### The caveat that must not be skipped

**FreeBindCraft's numbers are not PyRosetta's numbers on the same scale.** Germinal's
thresholds (`interface_shape_comp >= 0.6`, `interface_hbonds >= 3`,
`surface_hydrophobicity <= 0.4`) were calibrated against PyRosetta output. Our own
BindCraft wrapper documents that FreeBindCraft's `surface_hydrophobicity` is
"hydrophobic-residue SASA over binder-monomer SASA, a 0-1 fraction" rejected above
**0.35** by FreeBindCraft's own default filters
(`llm-proteinDesigner/docker/bindcraft/run_pipeline.py:681-695`) — a different cut from
germinal's 0.4 for a same-named key. So the thresholds are re-checked on rung 3's output
before anything is sold on them, not transplanted. Germinal's own README already says its
filters are calibrated for AF3 only and that Chai thresholds do not yet exist, so this
re-check was owed regardless of which scorer runs.

### Open licence items — UNKNOWN, not safe to assume

- **AbLang1-heavy weights**, pulled from `opig.stats.ox.ac.uk/data/downloads/ablang-heavy.tar.gz`,
  carry **no stated terms**. The BSD-3-Clause on the AbLang *code* does not reach weights
  hosted off-repo. This is the VHH path specifically
  (`colabdesign/colabdesign/ablang/model.py:52` picks `ablang1-heavy` when not scFv), so
  release 1 being VHH-only does not dodge it. AbLang2-paired (scFv) **is** clear —
  BSD-3-Clause-Clear, Zenodo 10185169.
- **AbMPNN `.pkl` provenance.** Licence is clear (CC BY 4.0) but the shipped
  6,649,841-byte JAX pickle cannot be hash-matched to the 20,042,525-byte `abmpnn.pt` on
  Zenodo, and `gh api search/code` finds no second public copy. CC BY also requires
  attribution **and** an indication that changes were made (§3(a)); germinal attributes
  the paper but never states the file is a format conversion. Our deployment must carry
  both notices.
- **ColabFold public MSA API.** The default `msa_mode: "target"` still hits
  `api.colabfold.com` (`af3.py:391`). A paid service driving the free public server is a
  fair-use exposure independent of licensing. The chai path touches no MSA code at all,
  which is a third reason to pick chai.

### Consequence for the build

The clean configuration is: **chai backend, no antibody language model at all** (IgLM
blocked, AbLang1-heavy unknown — and an absent `ablm_model` simply disables the steering
and stamps a `lm_ll = -100` sentinel, `filter_utils.py:294-305`, which no filter reads),
AbMPNN for redesign, and PyRosetta **swapped out rather than removed** — see section 3A,
which supersedes the "bypass the filter layer entirely" conclusion this section reached
before Leo pointed at the FreeBindCraft precedent. The filter layer stays; its two
scoring calls are redirected at MIT-licensed replacements and its two epitope-proximity
helpers are rewritten.

Prior art in this repo that bounds the question:

- `docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md:27` — **AF2 parameters are CC BY 4.0**
  since the 2022-12-06 release, attribution required. Germinal's hallucination step uses
  exactly that release (README: `alphafold_params_2022-12-06.tar`).
- Same file, `:18` — **ColabDesign is MIT, ProteinMPNN is MIT.**
- Same file, `:30` — **Boltz-2 is MIT for code and weights**, which matters because
  Boltz-2 is the fallback cofold backend if Germinal's default is blocked.
- `docs/BINDCRAFT2-SCOPE-2026-09-30.md` and the
  `bindcraft2-parked-bc1-provenance` memory — the shape of blocker to look for is a
  **hosted-service restriction**, not a restriction on the outputs. BindCraft2 was parked
  on exactly that clause and FreeBindCraft moved to Elastic License 2.0 on 2026-11-19
  (`docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md:39-56`).
- `oridtp-iupred-licence-block` memory — a permissive top-level LICENSE does not cover a
  vendored subdirectory. Germinal vendors the whole of `colabdesign/`, so that directory
  is checked on its own terms, by blob SHA against upstream.
- PyRosetta is non-commercial. Production BindCraft avoids it by running FreeBindCraft
  with `--no-pyrosetta`, and IgGM ships with relax off for the same reason
  (`tools/iggm/__init__.py:389`). Any Germinal filter that needs PyRosetta is therefore
  out of a paid image unless it is replaced.

---

## 4. Inputs, form fields and preflight

Germinal's Hydra config exposes well over a hundred keys across four groups. The form
exposes **five**. Everything else is pinned by the preset or left at its default, because
most of it is either dead, licence-blocked, or calibrated for a backend we cannot use.

| Field | Why it is on the form | Bounds |
|---|---|---|
| target structure (upload) | the epitope has to sit on something | preflight panel, section 4.1 |
| `target_chain` | which chain carries the epitope | 1-4 chars; absent key defaults to `A`, a **cleared** field is refused rather than silently defaulted (`tools/germinal/__init__.py`) |
| `hotspot_residues` | the epitope itself — this is the whole point of the tool | parsed by `tools/base.py::parse_hotspot_residues`; accepts bare, spaced and chain-prefixed spellings, dedups, preserves order |
| `max_trajectories` | the only honest cost knob | 1-40, default 10 (section 7) |
| `max_passing_designs` | stop early when enough designs pass | 1-`max_trajectories` |

Pinned by the VHH preset, not asked: `type: nb`, `cdr_lengths: [11,8,18]`,
`fw_lengths: [25,17,38,14]`. **These are not free parameters.**
`sum(fw_lengths) + sum(cdr_lengths)` must equal the template binder length exactly — 131
for `pdbs/nb.pdb` — or ColabDesign either hard-asserts
(`colabdesign/.../prep.py:281`, "positions N and chain B not found") or, if the sum is too
small, silently designs a 131-residue binder with its CDRs in the wrong places. Exposing
CDR lengths on a form is a footgun with a silent-wrong-answer branch; it stays pinned.

### 4.1 Preflight

`shared/pdb_preflight_rules.py::_GERMINAL` is registered and gates the upload. Values and
their provenance are commented in that file; the only *evidenced* number is upstream's
130 aa target footnote, and `cap_basis="untested"` marks the rest as ours.
`hotspots_required=True` — a Germinal run without an epitope is a different, worse tool
(`""` disables the AF2 hotspot bias at `design.py:151-152` **and** force-passes
`binder_near_hotspot` at `filter_utils.py:698`).

### 4.2 The renumbering decision — settled, and it overrides the normalizer

Hotspot numbering is interpreted **twice, differently**: ColabDesign reads `"A37"` as
author chain + residue number (`colabdesign/.../prep.py:295`), while the filter path
strips the chain letter and treats the number as a **1-based position within that chain**
(`utils.idx_from_ranges:219-249` → `+1` at `filter_utils.py:708`). All three shipped
targets are renumbered from 1 with no gaps, so the two agree and the divergence is
invisible upstream. On a customer upload with author numbering starting at, say, 27, they
point at different residues and nothing errors.

An out-of-range hotspot is worse: `ValueError` at
`pyrosetta_utils.find_nearby_residues_from_pdb:984`, raised **outside** the `try` at
`filter_utils.py:722-734`, so it kills the run after GPU time is spent.

**Therefore `normalize_for_germinal` must renumber residues from 1 per chain.** It
currently passes `renumber_residues=False`, copied from the rfantibody precedent; that is
wrong for this tool and is fixed as part of the build. The user-facing consequence is that
hotspots are entered against **their uploaded file's own numbering**, which the preflight
panel already previews, and the container maps them. This is the single most likely
source of silent wrong answers in the whole integration.

---

## 5. Image, GPU class and the validation ladder

### 5.1 Image

Upstream pins Python 3.10, CUDA 12.4, torch 2.6, **jax 0.5.3** and **dm-haiku 0.0.13**.
That is a different jax line from this repo's proteina image, so the
`dm-haiku==0.0.16` lesson in section 6.4 does not transfer by version number — it
transfers as the *rule*: pin haiku exactly, and pin the upstream clone to a SHA.

The upstream `Dockerfile` is **not** a usable base. It bakes PyRosetta in
(`Dockerfile:68-71`), which makes the image itself unpublishable, and it installs `iglm`
(`:53`). The hub image is built from the repo's own Dockerfile pattern, cloning germinal
at a pinned SHA and applying a small patch series:

**SUPERSEDED, 2026-12-16 — section 3A is what was built.** Items 1, 2 and 4 below are
accurate and were implemented. Item 3 and the paragraph after it describe the ABANDONED
approach: this section was written before Leo pointed at the FreeBindCraft precedent, and
it reached "bypass the filter layer entirely", which section 3A replaces. What
`tools/germinal/germinal_patches/apply_licence_patches.py` actually does is KEEP the
filter layer and redirect its two scoring calls at the shim, so `filter_utils.py:17`'s
import of `pyrosetta_utils` is not left unimported — it is rewritten to import
`germinal_pyrosetta_shim`, and `pyrosetta_utils.py` is deleted from the image (the
Dockerfile asserts both at build time). The epitope-proximity helpers the filter layer
needs are reimplemented on Biopython rather than dropped, which is the whole point:
bypassing the filters would have left the epitope targeting unverified.

1. drop `import pyrosetta` and the `pr.init()` block (`run_germinal.py:8,32-37`)
2. make the two IgLM imports lazy / removed (`colabdesign/.../af/prep.py:16`,
   `filter_utils.py:14`) and drop `'iglm'` from the vendored `setup.py`
3. ~~stop at the cofold — do not call germinal's filter layer at all~~ — NOT DONE; see
   above. The filter layer runs, with the hosted filter configs in
   `tools/germinal/germinal_configs/`.
4. do not ship `params/DAlphaBall.gcc`

Chai weights must be warmed **at build time** — `run_inference` fetches them on first call
and a Modal container should not depend on outbound network mid-run.

Three container details this repo has already learned (section 6.3): a silent job gets
reaped, upload URLs are one filename per request, and there are no Modal retries anywhere.

### 5.2 GPU class

**A100-80GB.** README asks 40 GB minimum and 60 GB+ for larger runs, and the code checks
nothing (`config.py:128` is `assert get_jax_device()` and nothing else). H100 would be
~2.4x the rate for a tool whose cost story is already its weakest point; A100-40GB risks
the +50% runtime penalty README:509 quotes and an OOM with no guard rail.

### 5.3 Validation ladder

No rung spends GPU before the one below it passes.

| Rung | What it proves | Cost |
|---|---|---|
| 0 | image builds; `python -c "import germinal"` with no PyRosetta and no IgLM present | build only |
| 1 | one trajectory, `max_trajectories: 1`, shipped pdl1 target, chai backend — proves the stripped pipeline runs end to end and writes a complex | ~10 min A100 |
| 2 | same, but through the hub: heartbeat arrives, a design streams to storage, the job settles | ~10 min A100 |
| 3 | 4 trajectories (the `PILOT` in `tools/germinal/meta.py`) on a **customer-shaped upload** with author numbering not starting at 1 — this is the rung that tests section 4.2 | ~45 min A100 |
| 4 | hub-side scoring agrees with a hand-check on rung 3's output | no GPU |

Rung 3 is the gate for the staff flag; rung 4 is the gate for charging anyone.

---

## 6. Hub integration surface — the files a new slug has to touch

Every item below is a per-tool registration point read off the newest tool in the repo
(`rfd4`, added 2026-11-10) by grepping its slug. This is the checklist, not a wish list.

### 6.0 Which repo hosts the container — decided: this one

The fifteen tools split across two repos. Ten atomics have their whole container in
`tools/<slug>/` here; five composites (`bindcraft`, `boltzgen`, `pxdesign`,
`rfantibody`, `rfdiffusion`) are dispatched to images built in the sibling
`llm-proteinDesigner` repo (`README.md` §Architecture). Germinal is structurally a
composite — three stages, a trajectory loop, hours per run — so the composite repo is
the obvious home, and the deploy edit there is one line
(`.github/workflows/deploy-modal.yml`'s `ALL=` list) against three guard tests here.

**It still goes in this repo.** Four reasons, in order of weight:

1. `shared/pdb_preflight_rules.py:191-209` — `multi_chain_container_ready` is True for
   `proteina` **alone**, "because proteina is the only tool whose container lives in
   THIS repo … and was rewritten and proven on a live A100". Every composite is gated
   conservatively because its image cannot be inspected from here. Germinal is an
   antibody tool whose multi-chain support we will be asked about on day one.
2. BindCraft's image clones FreeBindCraft unpinned
   (`llm-proteinDesigner/docker/bindcraft/Dockerfile.modal:46`), and the consequence is
   recorded twice: the `bindcraft2-parked-bc1-provenance` memory
   ("which FreeBindCraft commit is in the image" is **not recoverable**) and
   `docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md:49-56`, where that same unpinned
   clone makes the tool's *licence* unknowable. That is the house pattern for the other
   repo, not an accident of one file.
3. The contracts directory is vendored byte-identically into both repos with a
   SHA256 lockfile and a CI drift guard (`CLAUDE.md`-adjacent §Contracts in
   `README.md`). Anything needing a payload field change becomes a two-repo release.
4. The one real advantage of the composite route — a 23-hour
   `timeout=_MAX_SESSION_S` versus the atomics' 600-14400 s — is a constant in the
   app file, not a property of the repo. `tools/af2/modal_app.py` already sets 14400;
   nothing stops a hub app setting 82800.

Cost of the decision: the eleventh matrix entry and its three guard tests (§6.2),
versus a one-line `ALL=` edit. Paid once.

### 6.1 The tool package — `tools/germinal/`

The modern, self-contained pattern, as `tools/rfd4/` (added 2026-11-10) shipped it.

| File | Role | Reference |
|---|---|---|
| `__init__.py` | `ToolAdapter` + `validate` + `build_payload`, registered via `tools.base.register` | `tools/rfantibody/__init__.py` |
| `meta.py` | citation, about panel, PILOT recipe, worked EXAMPLE. Web-tier only | `tools/rfd4/meta.py` |
| `modal_app.py` | `modal.App("ranomics-germinal-prod")` with one `run_tool` function | `tools/rfd4/modal_app.py` |
| `Dockerfile.modal` | the image, digest-pinned base, build-time fail-fast layer | `tools/af2/Dockerfile.modal` |
| `run_pipeline.py` | runs in-container: parse payload, run the pipeline, stream designs, write `/tmp/smoke_results.json` | `tools/rfd4/run_pipeline.py` |
| `example/result.json` | a real captured run for the worked example; `None` until one exists | `scripts/capture_example_result.py` |

### 6.2 Registration points outside the package

| File | What it needs |
|---|---|
| `app.py:147-161` | `import tools.germinal  # noqa: F401` |
| `shared/tools_catalog.py` | `"germinal": "Make new binders for my target"` |
| `shared/feature_flags.py` | nothing — `FLAG_TOOL_GERMINAL` is derived from the slug (`flag_name`) |
| `gpu/modal_client.py::PRESET_CAPS` | one row per preset, or `submit` raises `ValueError` |
| `shared/wallet_estimates.py::TOOL_SPECS` | `gpu_class`, `expected_gpu_seconds`, `designs_per_run_baseline`, `scaling_param`, `base_hard_cap_usd`, `absolute_cap_usd` |
| `shared/wallet.py` (per-tool cap map, `:140-180`) | an absolute cap mirroring `TOOL_SPECS`; the mirror is pinned by `tests/test_live_charging.py` |
| `shared/wallet_guard.py:97-108` | membership in `_LIVE_ALL_PRESETS` for live charging, plus a start-figure branch at `:275-290` |
| `shared/pdb_preflight_rules.py` | a `ToolRules` entry: GPU, multi-chain flags, hotspot flags, `SizeEnvelope` |
| `shared/pdb_preflight.py:251` | a normalizer in the dispatch map |
| `shared/pipeline_normalize.py:742` | the normalizer itself |
| `shared/result_columns.py:29,95` | the table columns and the sort key |
| `shared/score_legends.py` | one `(slug, metric)` legend per rendered metric |
| `shared/ranking.py` | the headline metric and its direction |
| `shared/refold.py:27` | membership in `SOURCE_TOOLS` if designs can be re-folded |
| `shared/chains.py`, `shared/exports.py`, `shared/email.py` | chain handling, CSV/FASTA export, completion email name |
| `shared/tool_chooser.py` | a `_Facts` entry for `/tools` |
| `blueprints/tools.py` | `_PREFLIGHT_PANEL_FORMS`, SEO phrase pair, preview title, `_CLONE_RENAMES` if form keys differ from stored keys |
| `templates/tools/germinal_form.html` | the form; composed from the shared macros used by `templates/tools/rfd4_form.html:1-8` |
| `templates/tools/germinal_results.html` | the results partial |
| `.github/workflows/deploy-modal.yml` | an eleventh matrix entry **and** the header comment |
| `tests/test_deploy_paths_exclusions.py` | `test_deploy_matrix_is_the_ten_known_apps` asserts the matrix is exactly ten apps; it has to learn the eleventh (and be renamed), plus `_UNDEPLOYED_DOCKERFILE_SLUGS` and `test_dockerfiles_are_discovered` |
| `tests/test_gpu_class_drift.py` | nothing to edit, but it **fails closed**: its docstring says "a container directory with no spec fails, so a new GPU app cannot be added and billed at the default rate while this file looks green". `TOOL_SPECS["germinal"].gpu_class` must equal the `_GPU` literal in `modal_app.py`, in the same commit |
| `tests/test_tool_categories.py` | `UNREGISTERED_SLUGS` is empty and must stay so |
| `tests/test_deploy_trigger_covers_dockerfile_copies.py` | fails if `Dockerfile.modal` COPYs a path the workflow's `paths:` does not cover |
| `README.md` | the tool table |

### 6.3 The GPU contract

`gpu/modal_client.py` resolves `modal.Function.from_name("ranomics-germinal-prod",
"run_tool")` and calls `.spawn(payload)`. The payload is `contracts.rpc.ToolPayload`.
The container gets it as env vars, runs `run_pipeline.py` as a subprocess, and the
wrapper returns `{"exit_code", "smoke_result", "provider_job_id"}`
(`gpu/modal_client.py::_interpret_pipeline_return`).

Two things the pipeline must do to be a well-behaved paid tool:

1. **Heartbeat.** `POST /webhooks/heartbeat` with `{job_id, stage,
   designs_completed, designs_total}`. The hub stamps `started_at` on the first
   heartbeat and a cancel bills from it, so a run that does not beat early is a run
   whose cancel is unpriced (`tools/rfd4/modal_app.py::_start_beat`, which cites
   `webhooks/modal.py::_handle_heartbeat` and `shared/jobs.py::cancel_job`).
2. **Stream designs as they land** ("save as you go"). Request a presigned PUT per
   finished design, upload it, and carry it on the heartbeat as `new_candidate`. The
   mid-run allowlist is `webhooks/modal.py::_sanitize_candidate`; its numeric slots
   already cover `iptm`, `plddt`, `i_pae`, `filter_status`, `rank`, `name` and
   `pdb_key`, which is enough for Germinal's headline metrics without a schema change.
   A run that is cancelled or killed keeps whatever was streamed
   (`shared/job_recovery.py::_completion_signal` reads that snapshot).

Three operational details that bite a long pipeline in particular:

- **A silent job gets killed.** BindCraft runs a daemon heartbeat thread on a
  60-second interval because the stale-detection cron reaps jobs that go quiet
  (`llm-proteinDesigner/docker/bindcraft/run_pipeline.py::_HeartbeatThread`). Germinal
  can spend minutes inside one trajectory with nothing to report, so the keepalive beat
  is load-bearing, not decoration.
- **One filename per upload-URL request.** `POST /api/upload-urls/<job_id>/<job_token>`
  accepts a list, but the hub returns 502 for the whole batch if any single name fails
  to sign, so the composites ask for one at a time.
- **There are no Modal retries anywhere in either repo.** Durability comes from
  idempotent webhooks, per-design upload retry on the next heartbeat tick, and
  `shared/job_recovery.py::reconstruct`. A Germinal container that dies at minute 90
  keeps only what it streamed.

### 6.4 Image hazards this repo has already paid for

Germinal's hallucination stage is ColabDesign on JAX, which is a stack this repo has
been bitten by twice. Both fixes are copied, not re-derived.

1. **Pin `dm-haiku==0.0.16`.** `tools/proteina/Dockerfile.modal:163-199` records the
   full diagnosis: dm-haiku is the one unbounded floater in the ColabDesign dependency
   set (its PyPI metadata declares jax only as an optional extra, so a resolver has no
   information to keep the pair compatible), and 0.0.17 hoisted
   `jax.core.take_current_trace` to module scope, which jax 0.4.29 does not have.
   `import haiku` then raises at import, ColabDesign imports haiku, so **every design
   run dies before reading its target: full GPU startup billed, zero designs.** 0.0.16
   is proven sufficient by an A/B/A swap inside the deployed image, not inferred.
2. **Pin the upstream clone to a SHA.** Both the BindCraft licence unknown and its
   streaming-correctness argument rest on an unpinned `git clone --depth 1`
   (§6.0 reason 2). Germinal's own README names a last-user-validated commit,
   `2c0a13b`, and says commits after it are validated only on a branch — so there is a
   specific SHA to pin and a reason to pin it.
3. **AF2 parameters: three provisioning patterns exist, all working.** The direct tar
   (`llm-proteinDesigner/docker/pxdesign/Dockerfile.modal:124-127` pulls
   `alphafold_params_2022-12-06.tar`, which is exactly the file Germinal's README
   names), the colabfold downloader (`tools/af2/Dockerfile.modal:61-66`), or a Modal
   Volume. Germinal expects the tar's own `params/` layout, so pattern 1 is the match.
   Baked into the image rather than mounted: BindCraft bakes AF2 and runs ~25 GB, and
   a weights Volume has no eviction path (`tools/rfd4/modal_app.py:68-70`).
4. **AbMPNN and ProteinMPNN weights ship inside the Germinal repo.** The tree carries
   `colabdesign/colabdesign/mpnn/weights_abmpnn/abmpnn.pkl` (6.6 MB) and four vanilla
   plus four soluble ProteinMPNN checkpoints, which is most of the repo's 56 MB. The
   clone provides them; nothing is downloaded for stage 2.

### 6.5 Deploying it redeploys everything

`.github/workflows/deploy-modal.yml` has no per-path routing: any push matching
`tools/**` (minus `meta.py`, `example/**` and `__init__.py`) rebuilds **all** apps in the
matrix. Adding `tools/germinal/Dockerfile.modal` therefore triggers an eleven-way
redeploy. The `feedback-gpu-redeploy-only-when-idle` memory makes that a gate: check
`tool_jobs` for pending/running rows on every affected tool before the merge lands.

---

## 6A. One free differentiator we already own

`shared/developability/score_developability(sequence, chain_type="VH")` is shipped,
in-repo, sequence-only Ranomics code (liabilities, charge, aggregation) that powers the
Binder Developability Scout. It costs no GPU time. `chain_type` is echoed on the result
as a label and does not change the score (`shared/developability/score.py:129`), so
what this needs from Germinal is the designed sequence and nothing else.

`rfantibody`'s own about panel says why it cannot use it: "No hydrophobic-patch screen
is shown for these designs: that figure is measured on the designed chain by itself, and
an RFantibody result does not say which of its chains that is"
(`tools/rfantibody/meta.py`, `about["output_summary"]`). **Germinal does know** — the
binder chain is a declared input (`binder_chain` in its target config), and the pipeline
writes the designed sequence into `designs.csv`. So every Germinal candidate can carry a
developability score on the results page for free, which is a column the closest tool we
sell is structurally unable to show.

### 6A.1 What the hub still scores itself

Section 3A recovers the interface metrics from FreeBindCraft, so this list is no longer
the whole filter stack. Two entries are still load-bearing — the epitope-contact checks
have no FreeBindCraft equivalent, and without them the tool cannot honestly claim
epitope targeting — and the rest are the free differentiator this section started as:

| Metric to recover | How, with no Rosetta | Status in repo |
|---|---|---|
| hotspot contacts, `binder_near_hotspot`, CDR3-hotspot contacts | neighbour search between binder CDR atoms and the declared hotspot residues | **to write**, ~30 lines on Biopython `NeighborSearch`, parsing via the `_parse_model` pattern in `shared/surface_patch.py` |
| interface dSASA | ShrakeRupley on the complex minus the chains apart | **to write**, same module's machinery |
| clashes | CA KD-tree at 2.4 Å | germinal's own `calculate_clash_score` is already scipy + Biopython, **not** PyRosetta — it survives the strip |
| surface hydrophobicity, largest apolar patch | `shared/surface_patch.py`, Biopython ShrakeRupley, already calibrated against four committed structures | **shipped** |
| sequence liabilities, charge, aggregation | `shared/developability/score_developability` | **shipped** |

Genuinely lost under section 3A as well: `interface_dG` and `interface_dG_SASA_ratio`,
both Rosetta energies with no SASA-based equivalent. Neither appears in germinal's VHH
filter sets, so no filter needs them — they are missing columns, not missing gates.
Shape complementarity, packstat and buried-unsatisfied H-bonds are **recovered**, not
lost: `pr_alternative_score_interface` returns all three.

The honest product claim is therefore the paper's filter shape computed by a different
engine, on thresholds we re-checked ourselves — not "the published cascade ran". The
results copy says that; `templates/tools/germinal_results.html` carries the reason in its
header comment.

---


## 6B. Three boundary defects found while building, and how

Each of these was found by READING the hub-side contract rather than by running
the tool, and each would have cost a full A100 run to discover. They are
recorded because the next tool to be added here will meet all three.

**1. A streamed design with no `rank` is discarded in full.**
`webhooks/modal.py::_sanitize_candidate` is a strict allowlist that rebuilds
each candidate from named keys, and it opens with `int(cand.get("rank"))`
inside a `try` that returns `None`. A candidate without an integer rank is not
degraded, it is dropped, so designs would have streamed from the container and
never appeared on the page. `build_candidate` now takes `rank` as a required
argument (the 1-based order of acceptance; germinal does not rank designs
against each other).

**2. That same allowlist silently strips any metric it does not name.**
germinal emits `external_iptm`, `external_plddt`, `external_i_pae`,
`external_ptm`. None is allowlisted, so every number would have been removed
from a streamed row while the structure arrived intact. The wrapper now renames
those four onto the hub's canonical `iptm` / `plddt` / `i_pae` / `ptm`, which
every other binder tool already uses, rather than widening the allowlist.

The asymmetry this leaves is deliberate and is worth knowing: the
germinal-specific metrics (`interface_shape_comp`, `cdr3_hotspot_contacts`,
`sc_rmsd`) are NOT allowlisted and so reach the customer only in the final
candidates list, not while the run streams. `shared/result_columns.py` declares
only the four canonical columns for that reason -- a column that fills in at the
end reads as a broken column for the hours before it does.

**3. The success status is one exact word.**
`gpu/modal_client.py::_interpret_pipeline_return` accepts `"COMPLETED"`,
accepts `"FAILED"`, and routes EVERY other string to "treat as error so we do
not silently succeed on a malformed result". The wrapper first wrote
`"SUCCESS"`, which means a run that finished and delivered its designs would
have been reported to the customer as an error, with the wallet settling off
that verdict. It now writes `"COMPLETED"`, matching
`tools/rfd4/run_pipeline.py:1684` and `tools/iggm/run_pipeline.py:966`.

`tests/test_germinal_container_contract.py` pins all three against the real
functions rather than against a restatement of them.

## 7. Money

Rates are `shared/wallet.py:118-122`, markup `WALLET_MARKUP = 1.70` at `:71`.

| Class | Raw $/hr | Customer $/hr |
|---|---|---|
| A100-40GB | 2.57 | 4.37 |
| A100-80GB | 3.70 | 6.29 |
| L40S | 2.15 | 3.66 |
| H100 | 8.70 | 14.79 |

The README's own figures: 2-8 minutes per nanobody trajectory on an H100 80GB for a
130-residue target, "around ~1 [passing design] per GPU hour", and 200-400 H100
GPU-hours for ~200 successful designs. Taken at face value on A100-80GB that is
**$0.21-$0.84 of customer-facing compute per trajectory** and **≈$6.29 per accepted
design**. Those are the README's numbers, not ours; nothing here has been measured.

Two consequences for the product:

1. **Bill the bounded thing.** Upstream's loop stops on `max_trajectories` OR
   `max_passing_designs`, whichever comes first. Only the first is bounded work. The
   scaling parameter for `TOOL_SPECS` has to be trajectories, with the passing-design
   count exposed as an early-exit, or the hold cannot be sized.
2. **Zero accepted designs is a legitimate outcome**, not a failure. The
   `trajectories/` and `redesign_candidates/` output folders exist precisely to show
   near-misses. Two house rules bear on this: the
   `feedback-opendde-low-scores-not-a-defect` memory (Leo, 2026-12-07 — designs can just
   be bad) and `upload-only-failure-blamed-the-model` (an empty *delivery* is refunded,
   `#356`/`#504`). A Germinal run that delivers fifty scored near-misses and no accepted
   design has delivered; a run that delivers nothing has not.

---

## 8. Internal first, then customer-facing

There is no per-user tool gate today. `shared/feature_flags.py::tool_enabled` reads one
env var and returns a bool, and `blueprints/tools.py::_require_tool` 404s a flag-off slug
for everyone including staff. `STAFF_EMAILS` (`shared/auth.py:37`) gates `/admin` only.

So "internal, then customer facing" is two steps, and the smallest honest way to get the
first one is to teach `tool_enabled` a third value:

```
FLAG_TOOL_GERMINAL unset   → nobody (today's behaviour)
FLAG_TOOL_GERMINAL=staff   → STAFF_EMAILS only
FLAG_TOOL_GERMINAL=on      → everyone (today's behaviour)
```

That is one function, a request-context guard so `tool_enabled` stays callable from
`/sitemap.xml` generation, and one test. It also makes every future tool launchable
internally first, which today requires either a public flag flip or a hand-run canary
script (`tools/proteina/_design_canary.py` is the current substitute).

**This is a rollout mechanism, not a licence workaround.** Section 3 found that
PyRosetta's "Non-Commercial User" definition excludes "any use by, for, or on behalf of
an entity organized for profit", so staff-only access is just as blocked as public
access. The staff value exists so a cleaned build can be exercised on real targets before
it is sold — it does not make a PyRosetta build runnable. Built and shipped
(`shared/feature_flags.py`, `tests/test_staff_only_tool_flag.py`, 8 tests passing), and
useful to every future tool regardless of how Q1 is answered.

---

## 9. Open questions for Leo

**Q1 — pin FreeBindCraft at the MIT commit, for Germinal and for BindCraft? ANSWERED —
Leo, 2026-12-16: "Lock the version." Section 3A carries the decision and the full SHA; the
reasoning below is kept as the record of what he was deciding, not as an open item.**
Section 3A
settles the engineering: `5a469149aae9` is the last MIT commit, a relicence is not
retroactive, and pinning there gives Germinal a licence-clean PyRosetta replacement that
covers every PyRosetta-derived metric in its VHH filter set. The same pin also closes a
live exposure — production BindCraft clones FreeBindCraft unpinned, so its next rebuild
pulls Elastic-2.0, which forbids hosted service use. What is Leo's rather than mine is
whether relying on a superseded MIT grant is a position he wants to take; the 2026-12-08
audit already flagged the same question for the running BindCraft image and called it "a
Leo / counsel question, not an engineering one". Had the answer been no, Germinal would have gone back
to the geometry-and-confidence subset in section 3. BindCraft no longer needs a separate
decision: #563 moved its pipeline into this repo carrying the same pin, so
`docker/bindcraft/Dockerfile.modal` now fetches FreeBindCraft at
`5a469149aae943139b47ac9c61eb1f8818c4a939` too. The exposure this section describes --
production BindCraft cloning FreeBindCraft unpinned and picking up Elastic-2.0 on its next
rebuild -- is closed. llm-proteinDesigner, where that fix was first written as PR #44, was
archived on 2026-12-17.

**Q2 — do we restrict release 1 to scFv instead of VHH?** The one remaining licence
UNKNOWN is AbLang1-heavy's weights, and that is the VHH path specifically. If we disable
the antibody language model entirely — which is the plan in section 3 — the question
disappears, at the cost of the humanness steering the published `ablm_scale` values were
tuned for. Alternative: email OPIG and ask. Cheap, slow.

**Q3 — do we ask the Germinal authors to confirm the AbMPNN weights provenance?** The
licence is clear but the shipped pickle cannot be hash-matched to the Zenodo original and
no second public copy exists. Either they confirm in writing, or we re-derive the
conversion ourselves from the Zenodo `.pt` with ColabDesign's own notebook. The second is
a day's work and removes the question permanently.

**Q4 — pricing shape.** Section 7 bills trajectories, which is the only bounded quantity,
and a run that accepts zero designs still costs money. That is legitimate for a
stochastic design tool and it is how the upstream loop behaves, but it is the first thing
a customer will complain about. Confirm trajectories-not-designs before the wallet entry
is pinned by tests.

**Q5 — which competitor claim do we not make?** Ariax Bio hosts Germinal commercially
(`docs/PRODUCT-PLAN.md:118`). Whatever they are doing about PyRosetta, we should not
assume it is cleared, and we should not match marketing copy that implies the paper's
filter cascade is running when ours is not.
