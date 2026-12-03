# OriDTP scope — Tools Hub

Date: 2026-12-03. Planning only; no code written, no GPU run, no weights pulled.
Upstream read at `TencentAI4S/ori` default branch `master`, `pushed_at` 2026-09-07
(`gh api repos/TencentAI4S/ori`).

**Recommendation up front: PARK** — a licence blocks the scoring half and the half we
may host has no score to show. Reasoning in section 11.

---

## 1. What it is

OriDTP designs peptides that bind two targets at once. Three modules, run in sequence
(`projects/oridtp/README.md`):

| Module | Does | Input | Output |
| --- | --- | --- | --- |
| PepDif | conditional diffusion generator, 87,416,936 params, conditioned on **one** receptor sequence | `PepDif/pepdif/example/<split>.jsonl`, one line per candidate: `{"src": "<receptor seq>", "trg": "X"}` | `generation_outputs_<split>_<top_p>/PepDif/seed<N>_step0.json`, one JSON object per line: `recover` (peptide), `source` (receptor). **No score.** |
| PepDRL | MCTS/RL mutation search; reward `lam * y(pdbid) + (1 - lam) * y(dual_pdbid)` | a starting peptide + two receptor IDs | `<output_dir>/Move_and_playout.csv`: `peptide`, `loss`, `losses_A`, `losses_B` — reciprocals of predicted affinity, **lower is better** |
| PepDAF | protein–peptide affinity predictor; 5-fold ensemble (`PepDAF/predict.py` `get_checkpoints`, `fold_1..5.pt`) | receptor ID + peptide(s) | `PepDAF/output/batch.tsv`: `pro_name`, `pep_seq`, `y_pred` (higher is better); single mode prints one float |

Receptors are **not free-form**: they must be IDs in
`PepDAF/receptor_data/supported_receptor_pdbid.txt`, `<pdb>_<chain>`. Adding one means
hand-authoring four per-ID entries — sequence, backbone coordinates, interface residues,
ESM embedding (README, "Adding a receptor that is not in the supported list"). The list's
length is UNVERIFIED: it ships inside the Zenodo `receptor_data.zip`, not in the repo.

Claims — "De novo design of high-potency dual-target therapeutic peptides with ORIDTP",
Nature, online 2026-11-25, DOI `10.1038/s41586-026-11338-1`, 23 authors, first author
Lv T, Tencent AI for Life Sciences Lab (verified in Crossref
`api.crossref.org/works/10.1038/s41586-026-11338-1`; abstract via NCBI efetch, PMID
43086428). Abstract: GLP-1R/GCGR co-agonists, "six of which surpassed the strongest
natural binders of each receptor in bioactivity"; zero-shot PD-1/CTLA-4 transfer, "Out of
15 designed peptides, 8 blocked both checkpoint interactions and 3 further exhibited in
vivo antitumour efficacy". All efficacy is mouse data. The abstract gives **no** benchmark
numbers for PepDAF — no Pearson, no RMSE, no baseline. PepDAF accuracy is UNVERIFIED.

## 2. Licence — the blocker

**Code (Tencent's own): MIT.** `projects/oridtp/LICENSE`, "Copyright (c) 2025 Tencent AI
For Life Sciences Lab"; repo-level `license.spdx_id = MIT`.

**Weights: CC-BY-4.0.** Zenodo record 15597537, `license.id = cc-by-4.0`, open access
(`zenodo.org/api/records/15597537`). Commercial hosting is fine under both.

**But a third licence is vendored in.** `PepDAF/utils/iupred/` and `PepDRL/iupred/`
contain IUPred2A. Its `iupred2a_lib.py` has git blob SHA
`f4f39bc1363e0b18c797b3d189647c3e329e9733` in `TencentAI4S/ori` and the **identical SHA**
in `doszilab/iupred2a` — byte-for-byte the upstream package, which ships
`iupred2a/LICENSE`, a "STATEMENT FOR ACADEMIC LICENSE" naming ELTE, not Tencent, as
"exlusive owner". The MIT grant cannot reach it. Its terms:

- "IUPred2A software is available for free only for academic users and it cannot be used for commercial purpose."
- Clause 5: "I will not use the software in commercial activities. Incorporation of the software into a commercial website or other fee paying service is not allowed."
- Clause 6: "I will not redistribute the software to others."

**It is load-bearing, not optional.** `PepDAF/fpa.py:20` imports `fasta_2_matrix` from
the IUPred2A wrapper and `fpa.py:83` calls it per peptide; the result is a three-column
feature matrix (IUPred long, IUPred short, ANCHOR2 —
`PepDAF/utils/iupred/calculate_matrix.py`) fed as model input to the trained PepAF
ensemble, so dropping it needs PepAF retrained. `PepDRL/affinity_env.py:20` and `:74` do
the same, so PepDRL inherits the block.

**May a paid hosted website run it? PepDAF: no. PepDRL: no. PepDif: yes** — the full
PepDif file list (recursive git tree, 21 blobs) contains no iupred and no PepAF; it needs
only its own checkpoint, a tokenizer, and ESM-2 650M (MIT, Meta).

## 3. Dependencies and network

`projects/oridtp/requirements.txt`: Python 3.10, `torch==2.0.1`, CUDA 11.0 claimed,
`torch-cluster==1.6.3`, `torch-geometric==2.6.1`, `transformers==4.30.2`,
`numpy==1.24.3`, `scipy==1.10.1`, `rdkit-pypi`, `dm-tree==0.1.7`. Our nearest bases are
`pytorch/pytorch:2.4.0-cuda12.1` (boltz2) and CUDA 12.6 (opendde), so this needs a new,
older base — torch 2.0.1 plus a matching `torch-cluster` wheel is the single largest
build risk.

Network: a code search for `urllib`, `requests.get`, `torch.hub`, `load_url` across
`projects/oridtp` returns **zero** hits. ESM-2 loads from local paths only
(`fpa.py:102-103,114-115`; `utils/preprocess/extract_pro_esm.py:8-9`), confirmed by the
committed run log `PepDRL/nohup.out:2`. Two things to close anyway:
`transformers.from_pretrained` on a *missing* local path falls back to the Hub by repo id,
so bake the weights in and set `HF_HUB_OFFLINE=1`; and `PepDif/pepdif/utils/logger.py:17`
imports `wandb` at module level and calls `wandb.log` at `:372`, so set
`WANDB_MODE=disabled`. **No path found that uploads a user sequence.**

## 4. Weights

Zenodo 10.5281/zenodo.15597537, published 2025-06-05, CC-BY-4.0, no version field:

| File | Bytes | md5 |
| --- | --- | --- |
| `model_weights.zip` | 12,820,989,114 (11.94 GiB) | `35292f63dedfcaeb6ea1322132974040` |
| `receptor_data.zip` | 374,940,013 (357 MiB) | `37c18f28df06e37a0b3be30524633103` |

12.29 GiB compressed, extracting to `ESM-2/`, `ESM-Pep/`, `PepAF/`, `PepDif/` (README
step 5). Extracted size and the PepDif-only subset are UNVERIFIED — nothing was
downloaded.

## 5. GPU, VRAM, runtime

Measured upstream numbers only; **no number below was measured by us.**

| Step | Time | Source | GPU |
| --- | --- | --- | --- |
| PepDif decode, generic, `--bsz 60 --step 2000` | 249.90 s | README option 1 transcript | unnamed |
| PepDif decode, GLP1R/GCGR checkpoint | 169.21 s | README option 2 transcript | unnamed |
| PepDRL, 100 plays | **1:55:03** | `PepDRL/nohup.out:250`; clocks at `:12` (11:37:47) and `:251` (13:32:51) | `nohup.out:13` says only "cuda" |
| PepDAF single | no timing published | — | UNVERIFIED |

VRAM is UNVERIFIED. The only evidence is the README hardware list, "NVIDIA TESLA P40,
V100, A100" — a P40 is 24 GB, so the demo fits in 24 GB. PepDif is 87 M params plus ESM-2
650M, so **A10G (24 GB) is the rung to try first, not H100**: at our rate card
(`shared/wallet_estimates.py:71-79`) a 250 s decode is $0.052 raw on A10G (~$0.09 charged
at the 1.70 markup) against $0.60 raw on H100 (~$1.03). Note
`PepDif/scripts/run_decode.py` shells out through `torch.distributed.launch
--nproc_per_node=1` with a seed-derived `--master_port`; that process layer is untested
under Modal.

## 6. How it maps onto our tool pattern

File list taken from the rfd4 arc — the last new tool — by unioning the diffstats of
`1ede8b57`, `0572c571`, `ec8e1c4c`, `0f41562e`, `613aa2e2`, `2856445f`, `4026ca9d`.
This is what a new slug actually costs.

| Add | Touch |
| --- | --- |
| `tools/oridtp/Dockerfile.modal` | `.github/workflows/deploy-modal.yml` (matrix `app:` list, lines 173-183, plus the header inventory at 6-15) |
| `tools/oridtp/seed_volumes.py` | `shared/wallet_estimates.py` (`TOOL_SPECS`) |
| `tools/oridtp/modal_app.py` | `shared/tools_catalog.py`, `shared/tool_chooser.py` |
| `tools/oridtp/run_pipeline.py` | `blueprints/tools.py`, `blueprints/public.py`, `blueprints/jobs.py`, `blueprints/admin.py` |
| `tools/oridtp/__init__.py` (adapter) | `app.py` (adapter import), `README.md` |
| `tools/oridtp/meta.py` (`paper_citation`, `paper_url`, `github_url`, `comparison_one_liner`, `example_output_id`, `about`, `PILOT`, `EXAMPLE`) | `shared/exports.py`, `shared/result_columns.py`, `shared/score_legends.py`, `shared/email.py`, `shared/job_recovery.py` |
| `tools/oridtp/example/result.json` | `shared/pdb_preflight_rules.py` only if a structure upload is added (not needed: input is a receptor ID) |
| `templates/tools/oridtp_form.html`, `templates/tools/oridtp_results.html` | `gpu/modal_client.py` |
| `tests/test_oridtp_pins.py`, `_adapter.py`, `_pipeline.py`, `_results_and_exports.py` | `tests/test_deploy_paths_exclusions.py`, `test_gpu_class_drift.py`, `test_tool_categories.py`, `test_tool_chooser.py`, `test_public_tool_pages.py`, `test_help_tool_guides.py`, `test_worked_examples.py`, `test_worst_case_hold_floor.py`, `test_export_page_parity.py`, `test_gpu_image_certifi_floor.py` |

Merging a `tools/<slug>/modal_app.py` or `Dockerfile.modal` **redeploys all Modal GPU
apps** and needs an idle-fleet window (`deploy-modal.yml:102-106`; and per memory, check
`tool_jobs` pending/running = 0 first).

## 7. Form design (PepDif-only tool)

| Field | Limit | Note |
| --- | --- | --- |
| Target receptor | dropdown from `supported_receptor_pdbid.txt` | **not** a free-text sequence or an upload; the list is fixed and we cannot extend it without authoring backbone coordinates and interface residues per ID |
| Number of peptides | 1–60, default 8 | one `.jsonl` line per candidate; 60 is the upstream `--bsz` |
| Seed | integer, default 0 | feeds `--master_port` too, so it must stay an int |

Hide: `--step` (2000), `--top_p` (-1), `--model_path`, `--pattern`, every PepDRL flag
(`--n_playout`, `--niter`, `--c_puct`, `--jumpout`, `--lam`, `--fixed_positions`), and the
GLP1R/GCGR checkpoint — the README says it "is specific to that pair", so exposing it
invites misuse on other targets.

## 8. Results design — the product problem

PepDif output has exactly two keys, `recover` and `source`. **No score, no confidence, no
coordinates.** So no score columns (`shared/result_columns.py` gets no `oridtp` key — the
same call made for rfd4 at `result_columns.py:61-78`, where a header is a claim the number
exists), nothing to render in 3D, no ranking. Exports would be a FASTA plus a CSV of
sequence, length and seed. A customer pays for 8 unordered peptides with no basis to
choose between them, and the obvious fix — chain a scoring step — is the licence-blocked
module.

## 9. Billing (shape of `shared/wallet_estimates.py::TOOL_SPECS`)

PepDif is atomic: all candidates decode in one container, so this is a fixed container
budget like opendde, not a fan-out.

```
"oridtp": ToolSpec(
    slug="oridtp",
    gpu_class="A10G",                  # must match _GPU in modal_app.py (test_gpu_class_drift)
    expected_gpu_seconds=900.0,        # 3.6x the 249.90 s README decode; PROVISIONAL
    designs_per_run_baseline=1,
    scaling_param=None,
    base_hard_cap_usd=Decimal("0.50"),
    absolute_cap_usd=Decimal("0.50"),
    worst_case_gpu_seconds=900.0,      # tracks _MAX_SESSION_S; edit together
),
```

`_MAX_SESSION_S = 900` in `modal_app.py`. At the A10G rate 900 s = $0.187 raw, $0.32
charged — one preset, no tiers, clear of the $0.05 `MIN_CHARGE_USD`. Every number here
derives from an upstream transcript on an unnamed GPU and must be replaced by a measured
run before anything ships.

## 10. Risks, ranked, with the cheapest experiment that settles each

| # | Risk | Cheapest experiment | Cost |
| --- | --- | --- | --- |
| 1 | IUPred2A academic licence blocks PepDAF and PepDRL — the ranking half | Leo emails `innovacio@innovacio.elte.hu` for commercial terms; separately ask Tencent (issue on the repo) whether they hold a commercial grant | free, no compute |
| 2 | PepDif alone has no score, so there is no sellable results page | already settled above by reading the output schema | done |
| 3 | Fixed receptor list may not contain targets our customers care about | unzip `receptor_data.zip` (357 MiB, CPU only) and read `supported_receptor_pdbid.txt` | one CPU download, no GPU |
| 4 | torch 2.0.1 + CUDA 11.0 + `torch-cluster` wheel may not build | CPU-only Docker build of the image with an import probe — the pattern already used for GPU images | free, CPU builder |
| 5 | VRAM and runtime unmeasured; A10G may not hold ESM-2 650M + PepDif | one PepDif decode, 8 candidates, A10G, `--step 2000`: `modal run tools/oridtp/modal_app.py` after seeding. Expect ~250-400 s, ~$0.08 | **needs Leo's approval** |
| 6 | `torch.distributed.launch` wrapper under Modal | covered by the same run as #5 | — |
| 7 | `wandb` import and HF fallback could reach the network | build the image with `WANDB_MODE=disabled`, `HF_HUB_OFFLINE=1` and probe at build time | free |
| 8 | PepDAF accuracy has no published benchmark | moot while #1 stands | — |

Nothing above #4 needs a GPU. **No GPU run is proposed**; if #5 is ever wanted, its row
carries the command, GPU and expected duration for Leo to approve per job.

## 11. Recommendation

**Park it.** The licence splits the tool exactly along the line of what customers would
pay for: IUPred2A's ELTE academic terms forbid a fee-paying service, and it is a trained
feature input to PepDAF, so the affinity scoring and the dual-target optimisation cannot
ship and cannot be engineered around without retraining. PepDif on its own is legally
clean and cheap, but it returns unscored, structureless peptide sequences restricted to a
receptor list we cannot extend — nothing our results page can rank and nothing a bench
scientist can act on. Revisit if ELTE grants commercial terms, or if Tencent ships a
PepAF variant without the IUPred features.
