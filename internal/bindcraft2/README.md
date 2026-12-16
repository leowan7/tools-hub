# BindCraft2 — internal only

A Modal app that runs BindCraft2 campaigns for us. **It is not a hub tool and
must not become one.** No adapter, no form, no catalog row, no pricing, no
preflight envelope.

## Why internal only

BindCraft2 ships under the "BindCraft2 Source-Available License
(Hosting-Restricted)" (Martin Pacesa / University of Zurich). Two clauses decide
the shape of this directory, quoted from `LICENSE` at the pinned commit:

- A hosted offering needs a separate commercial licence, and the licence
  expressly counts as hosted "Making the Software available to Third Parties as
  an invocable tool, plugin, agent action, connector, or workflow step within a
  hosted platform, such that those Third Parties can run the functionality of
  the Software without installing it themselves". A self-serve form on
  tools.ranomics.com is that case.
- But: "the internal use of the Software (including execution directed by your
  own automated or agentic tooling), and the provision of design outputs (for
  example designed binders, sequences, or structures) are not Hosted Services
  and require no commercial license."

So running campaigns ourselves and delivering binders — the Sprint and
custom-campaign side — sits inside the carve-out; a customer-facing tool does
not. BindCraft2 was set aside in September on licence grounds rather than on
merit; the decision itself is recorded outside this repo, and what the scope
doc of 2026-09-30 carries is the recommendation not to start engineering work
until a commercial hosting licence is in hand. **The reading above is not legal
advice and no lawyer has confirmed it**; the
background is `docs/BINDCRAFT2-SCOPE-2026-09-30.md` §1, which also records that
a commercial-licence enquiry to the UZH technology transfer office was the
recommended next step and is, as far as this directory knows, still unsent.

The licence's Naming Restriction bars using the name "BindCraft2" to market or
describe *a Hosted Service*, and explicitly permits accurate statements that a
work is based on or derived from it. Naming it here is fine. Naming it on a
customer page is the thing not to do.

This is not an isolated case, which is the reason to keep the pattern rather
than treat it as a one-off: `docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md`
finds the same hosting-restricted / outputs-free shape on FreeBindCraft (which
the **live BindCraft 1** tool runs, relicensed to Elastic License 2.0 on
2026-11-19) and on the OpenDDE v2 weights. That audit is the current licence
record and supersedes the September scope doc where they disagree — in
particular the scope doc's statement that FreeBindCraft is MIT with no hosting
restriction is out of date for upstream HEAD. **The BindCraft 1 finding is a
live question for a tool already serving customers and is not addressed by
anything in this directory.**

## How the restriction is enforced in code

`gpu.modal_client.modal_app_name` resolves `f"ranomics-{tool}-prod"` and
`ModalClient.submit` has no per-tool branch, so **the hub can only dispatch to
an app named `-prod`**. This app is `ranomics-bindcraft2-internal`. That one
word is why a stray `bindcraft2` slug cannot silently become a live tool.

It also lives outside `tools/`, which keeps it off the `tools/**` trigger in
`.github/workflows/deploy-modal.yml` — so adding it does not redeploy the ten
production GPU apps, and it is not in that workflow's matrix. Deploys here are
by hand, on purpose.

`tests/test_internal_bindcraft2_is_internal_only.py` pins the parts that carry
the licence boundary: the app name, that `modal.App()` is given that name, that
no customer surface mentions the tool, the digest pin, the commit pin and the
`max_trajectories` refusal. It does **not** read `deploy-modal.yml` — adding
this app to that matrix would pass every test. That would make it auto-deploy
on any `tools/**` push; it would not make it customer-reachable, because the
app name still blocks the dispatcher.

## Running it

From the repository root, with Modal auth in the environment:

```bash
modal deploy internal/bindcraft2/modal_app.py            # optional, see below
modal run internal/bindcraft2/modal_app.py::seed_weights # once: AlphaFold params
modal run internal/bindcraft2/modal_app.py::check        # GPU smoke, under ~$0.62
modal run internal/bindcraft2/modal_app.py::main --settings internal/bindcraft2/example-campaign.json
```

`modal deploy` is optional and nothing here depends on it: **nothing resolves
this app by name**, which is the whole point of the `-internal` suffix, so
`modal run` is enough and builds the image the same way. Deploying only makes
the app visible in the Modal dashboard.

The `check` figure is a CEILING, not a measurement: its selfcheck subprocess is
capped at 600 s and 600 s of A100-80GB at our raw rate ($0.001028/s,
`shared/wallet_estimates.py:74`) is $0.62. Nothing here has run, so the real
number is unknown and should be read off the first run.

`example-campaign.json` is the smallest real campaign — upstream's shipped
`hPDL1` target, so no target file has to be staged, 1 design, 5 trajectories.
Run it first: its job is to show what the output tree actually contains.

A settings file otherwise follows upstream's `examples/`. Every campaign **must** set
`max_trajectories`; the app refuses one that does not, because BindCraft2's
default is to keep trying without limit and an unbounded campaign against a
fixed container ceiling spends the ceiling and can return nothing. That is the
failure that cost real money on BindCraft 1.

```json
{
  "modality": "binder",
  "campaign_name": "my_pdl1_binders",
  "targets": [{"name": "PDL1", "target_path": "PDL1.pdb",
               "chains": "A", "hotspots": "A54,A56,A66,A115"}],
  "binder_lengths": [60, 100],
  "number_of_final_designs": 2,
  "max_trajectories": 50
}
```

`project_folder` is ignored and rewritten: output goes to the `bindcraft2-runs`
Volume under a timestamped run id, which is the only thing that survives the
container. Pull a finished run with
`modal volume get bindcraft2-runs <run_id>`.

## Verified on 2026-12-16

- **The Modal image builds**, and `git rev-parse` inside it returns the pinned
  commit, so this runtime is reproducible — the thing BindCraft 1's image is not.
- **CUDA initialises on an A100-80GB**: `jax.devices()` returned `['cuda:0']`,
  not `[CpuDevice(id=0)]`, so the `ld.so.conf` + `NVIDIA_*` wiring works here.
- **The AlphaFold parameters seed**: 5.59 GB on the Volume, `fetch-weights`
  exit 0 (it validates the checkpoints and exits 2 on a short one).
- The image builder appends no step that trips Ubuntu 24.04's
  externally-managed rule — the risk noted in `Dockerfile.modal` did not fire.

On this machine, `modal run` needs UTF-8 output or it dies instantly on its own
tick mark (`'charmap' codec can't encode '✓'`):

```powershell
$env:PYTHONIOENCODING="utf-8"; $env:PYTHONUTF8="1"
```

NOT verified: the full `selfcheck cuda13` exit code. The first `check` run
printed only the device list, because `modal run <file>::check` discards a
function's return value — fixed since, so the next run states its verdict. Its
three components did each pass separately (build-time `--shipped-only`
selfcheck, `fetch-weights` exit 0, CUDA init), so a pass is INFERRED, not read.

## What is not known yet

No campaign has run. Unmeasured, and all of it first-run work:

- **Runtime on an A100-80GB.** The only figure upstream states anywhere is a
  40-trajectory campaign on a GH200 (3620 s at one worker, 2021 s at seven).
  That does not transfer.
- **Trajectories per accepted design** on a real target — the cost driver, and
  what `max_trajectories` should actually be set to.
- ~~**The AlphaFold download size.**~~ MEASURED 2026-12-16: `seed_weights`
  reported **5.59 GB** on the Volume, against the 5.3 GB upstream documents.
  Close, unlike the earlier weights Volume in this repo that was off by ~7×.
- **Where `!_Ranked.csv` sits** relative to `project_folder`, and what its header
  contains. Read from upstream source, never from a run, so the app globs for it.

`_MAX_SESSION_S` is a spend ceiling chosen to bound a run, not an estimate.
