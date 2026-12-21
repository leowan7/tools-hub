# Licence audit of every offered Tools Hub tool — 2026-12-08

Scope: the live GPU slugs in `shared/tools_catalog.py::_TOOL_CATEGORIES` (plus
staging tool `mosaic`, noted below), and the two non-GPU catalog entries
(Epitope Scout, Developability Scout) which are Ranomics code with no
third-party model weights.

Two columns matter and they are NOT the same question:
- **Customer commercial use of outputs** — may a paying user commercialize the
  designs/structures the tool returns? This is what the pricing-page line claims.
- **Our right to host it self-serve** — may Ranomics operate the model as a hosted
  service? Not mentioned in the copy, but two tools now have a problem here.

## Table

| Tool | Code licence | Weights licence | Customer commercial use of outputs | Source |
|---|---|---|---|---|
| rfdiffusion | BSD-3 (UW/IPD) | same BSD-3, licence text says it "covers both the source code and model weights" | YES | `gh api repos/RosettaCommons/RFdiffusion/contents/LICENSE` |
| bindcraft | **FreeBindCraft fork: Elastic License 2.0 since 2026-11-19** (upstream martinpacesa/BindCraft is MIT) | AF2 params CC BY 4.0 (2022-12-06 release), ColabDesign MIT, ProteinMPNN MIT | YES (ELv2 restricts hosting, not use of outputs) | `gh api repos/cytokineking/FreeBindCraft/contents/LICENSE`; relicence commit c1fcd0e5 2026-11-19 |
| pxdesign | Apache-2.0 (bytedance/PXDesign), README: "free for both academic research and commercial use" | pxdesign_v0.1.0.pt + protenix v0.5.0 ckpts; Protenix README: "code and model parameters … Apache 2.0 … free for both academic research and commercial use" | YES | PXDesign README §License; Protenix README §License |
| rfantibody | MIT, text says it "covers both the source code and the model weights" | same MIT | YES | `gh api repos/RosettaCommons/RFantibody/contents/LICENSE` |
| esmfold2-design | MIT (Biohub/esm, `LICENSE.md`) | biohub/ESMFold2 MIT; biohub/ESMC-6B `license: [mit, other]` where "other" links only to THIRD_PARTY_NOTICE.md (flash-attn/PyTorch/xformers BSD, jaxtyping/einops/attrs MIT, omegaconf BSD, scipy BSD-3, lightning Apache-2.0) | YES | HF card metadata for both repos; THIRD_PARTY_NOTICE.md |
| boltzgen | MIT (HannesStark/boltzgen) | boltzgen/boltzgen-1 `license: mit` | YES | GH licence API; HF card metadata |
| iggm | MIT (TencentAI4S/IgGM); README: "can be freely used for both academic and commercial purposes" | Zenodo record 16909543, `cc-by-4.0` | YES | GH licence API + README §License; Zenodo API |
| proteina | Apache-2.0 (`licenses/license_code.txt`) | NVIDIA Open Model License (`licenses/license_weights.txt`), which states "Models are commercially usable"; plus ESM2 MIT, AF2 params CC BY 4.0, RF3 foundry ckpt from files.ipd.uw.edu | YES, with the attribution notice already rendered by `tools/proteina/meta.py::model_license_notice` | repo `licenses/` dir; `nvidia/NV-Proteina-Complexa-*` HF cards (`nvidia-open-model-license`) |
| rfd4 | BSD-3-Clause | `nvidia/RFD4-Proteina` HF card `license: bsd-3-clause` | YES | GH licence API; HF card metadata |
| mpnn | MIT (dauparas/ProteinMPNN) | same repo, vanilla/CA weights in-tree | YES | GH licence API |
| af2 | MIT (sokrypton/ColabFold) | AF2 params CC BY 4.0 since the 2022-12-06 release (attribution required) | YES | GH licence API; DeepMind relicence commit 8173117 (recorded in `docs/scoping/RFD4-PROTEINA-SCOPE-2026-10-30.md` §7B.1) |
| colabfold | MIT | same AF2 params CC BY 4.0 | YES | as above |
| esmfold | MIT (facebookresearch/esm) | `facebook/esmfold_v1` card `license: mit` | YES | GH licence API; HF README front matter |
| boltz2 | MIT (jwohlwend/boltz) | `boltz-community/boltz-2` card `license: mit` | YES | GH licence API; HF card metadata |
| mosaic *(staging / unregistered)* | MIT (`escalante-bio/mosaic` commit `42724be8d00d0e15ccefdd611142fdc4e870ab9f`; `escalante-bio/jfold` MIT; `escalante-bio/boltz` commit `6e405c65237fee0c55eb6daf5c0e964897f9cc41` MIT; `bjing2016/tinyprot` MIT) | Boltz-2 `boltz2_conf.ckpt` (`boltz-community/boltz-2`, MIT, reused from `boltz2-weights` Volume via offline `jfold` conversion); SolubleMPNN `soluble_v_48_020` (bundled in-tree, derived from `dauparas/ProteinMPNN`, MIT). Zero PyRosetta, zero non-commercial weights (no AF3, no ESM3, no Protenix-v2) | YES (100% MIT model code + weights) | `gh api repos/escalante-bio/mosaic/license`; `gh api repos/escalante-bio/jfold/license`; `gh api repos/escalante-bio/boltz/license`; `gh api repos/bjing2016/tinyprot/license`; `tools/mosaic/Dockerfile.modal` |
| opendde | Apache-2.0 (aurekaresearch/OpenDDE) | pinned revision `eddd563c` (v1 weights `opendde.pt`, `opendde_abag.pt`) — no LICENSE file at that revision, README there carries the Apache-2.0 badge. **HF main today carries `opendde-v2-community-license`** | YES — the v2 licence itself §4 expressly permits designing, developing and commercializing molecules and claims no share | `tools/opendde/seed_volumes.py:31`; HF tree + README at that revision; `LICENSE-OpenDDE-v2.md` on HF main |
| scout (Epitope Scout) | Ranomics code | none | YES | repo |
| developability | Ranomics code | none | YES | repo |

**Customer commercial use of outputs: YES for every offered tool, none unclear.**

## Two hosting-side findings — NOT about the pricing copy, but they need a decision

1. **FreeBindCraft was relicensed to Elastic License 2.0 on 2026-11-19**
   (commit `c1fcd0e5`, "Add tmol scoring/relaxation backend, validation caching,
   and Elastic-2.0 license"). ELv2's first limitation: "You may not provide the
   software to third parties as a hosted or managed service, where the service
   provides users with access to any substantial set of the features or
   functionality of the software." That is the same shape as the BindCraft2
   Hosted Service Restriction that `docs/BINDCRAFT2-SCOPE-2026-09-30.md` §1 says
   blocks a self-serve BC2 tool, and that document's §183 statement that
   "FreeBindCraft's upstream LICENSE is MIT with no hosting restriction" is now
   out of date for upstream HEAD.
   What is NOT established: which commit our deployed image holds.
   `llm-proteinDesigner/docker/bindcraft/Dockerfile.modal:46` is an unpinned
   `git clone --depth 1`, so the image carries whatever HEAD was at build time.
   If the running image was built before 2026-11-19 it was obtained under the
   old MIT grant; if it is rebuilt now, it is ELv2. Nobody has read the commit
   inside the image (the same open question `bindcraft2-parked-bc1-provenance`
   memory records). This is a Leo / counsel question, not an engineering one,
   and it is a reason not to rebuild that image casually.
2. **OpenDDE v2 weights would need a written agreement with Aureka.**
   `LICENSE-OpenDDE-v2.md` §3 requires a written service agreement (or an interim
   authorization plus notice) to operate an "External Model Service", which is
   what tools.ranomics.com is. Today's deployment is unaffected: PR #541/#544
   deliberately kept the v1 Apache-2.0 weights at the pinned revision. A future
   weights bump to v2 is gated on that agreement.

Separate, smaller caveat, service terms rather than a licence: `af2` and
`colabfold` send MSAs to the free public `api.colabfold.com` server
(`tools/af2/run_pipeline.py:675`, `tools/colabfold/run_pipeline.py:757`), whose
README asks that queries come serially from a single IP. That is a dependency on
someone else's free academic service inside a paid product; worth its own look,
unrelated to the copy.
