# Scope: the one-click binder campaign

Date: 2026-12-07; decisions added 2026-12-08. Scoping only — no product code,
no templates, no migrations, no GPU runs, no spend.

**All six open questions are now settled — see section 5.** Sections 2.4, 3.4
and 4 have been rewritten to match; nothing in this document is still waiting
on a decision.

Feature picked by Leo from `docs/growth/MARKET-ANALYSIS-2026-12-07.md:224-229`
("One named chained pipeline: Scout -> design -> fold -> score -> shortlist",
to be sold as "Binder campaign").

Every claim below carries a `file:line`. Where something could not be verified
from this repository it is labelled UNVERIFIED, and section 6 lists them.

**One cite cannot be opened from this branch.**
`docs/growth/MARKET-ANALYSIS-2026-12-07.md` is untracked and exists only in the
main checkout at `C:/Users/lab/Documents/Claude_projects/tools-hub`. Read it by
absolute path there; it is not in this branch and not on `origin/main`.

## 0. The headline, before the detail

The market analysis says the plumbing already exists and only the interface is
missing (`docs/growth/MARKET-ANALYSIS-2026-12-07.md:168`). That is **half right,
and the wrong half is the expensive one.**

What exists is a set of *one-hop, user-initiated* handoffs: three different
prefill mechanisms into a tool form, plus one path that genuinely spawns the
next step itself with its own money gate. What does **not** exist anywhere in
the repo is a parent object whose steps are *different tools running in
sequence*. Every multi-run object in the codebase is homogeneous in the tool:
`compute_campaigns.tool` is a single `text NOT NULL` column
(`supabase/migrations/0034_compute_campaigns.sql:38`) and `_dispatch_chunk`
rebuilds every chunk from `campaign.tool`
(`shared/compute_campaigns.py:1924`, `:1957`). The multi-tool launch screen runs
tools **in parallel against one target**, not in sequence
(`blueprints/targets.py:1273-1286`).

So the honest shape of the work is: one existing chain hop (design -> cofold),
one existing cross-app hop (Scout -> design form), and a new, thin sequencing
layer. The lazy version of that layer needs **no migration**, because the two
things it needs are already on `tool_jobs`: the free-form `campaign_label`
column and the underscore-prefixed `inputs` provenance convention. Section 4
builds on that.

---

## 1. What already exists

### 1.1 `from_job=<job_id>` — cross-tool target prefill, nothing more

`blueprints/tools.py:1505-1536`. It is a **GET-time form prefill**. It copies
exactly three things and nothing else:

| What it copies | Where |
| --- | --- |
| `target_chain` | `blueprints/tools.py:1516-1523` (loop over `("target_chain", "hotspot_residues")`) |
| `hotspot_residues`, list joined to a comma string | same loop, `:1519-1521` |
| a reuse token for the staged target PDB, `job:<id>` | `blueprints/tools.py:1527-1536` |

and it forces `preset = "pilot"` (`:1524`). It copies **no designs, no
sequences, no scores**. It is guarded by `if from_job and not pre_fill`
(`:1506`), so `clone_from` wins when both are present. If the source upload has
been age-swept it degrades to an "upload it again" notice rather than failing
(`:1528-1531`).

Which pairs it works for is decided on the **results page**, not here:
`blueprints/jobs.py:884-915` builds `send_target_tools`, requiring the source to
be `succeeded` with a staged `_pdb_storage_path` (`:886-889`), excluding `af2`
and `esmfold2-design` as non-PDB-input tools (`:882`), and keeping only tools in
the catalog band "Make new binders for my target" (`:904`, via
`shared/tools_catalog.py:138-147`).

So `from_job` is a **target -> target** hop: it moves the antigen sideways
between design tools. It is *not* a design -> fold hop and cannot become one
without new code. The market analysis cites it as the chain's plumbing
(`MARKET-ANALYSIS-2026-12-07.md:168`); for the design -> fold hop it is the
wrong primitive.

### 1.2 `handoff=<handoff_id>` — Epitope Scout into a design form

`blueprints/tools.py:1538-1587`. Same shape (a prefill), sourced from a row
rather than a job, and it also carries the PDB:

- Fetched owner-scoped and refused once consumed
  (`shared/handoffs.py:96-139`).
- `target_chain` and hotspot residues prefilled, with a per-tool field name:
  `iggm`'s form calls the field `epitope`, every other tool
  `hotspot_residues` (`blueprints/tools.py:1545-1550`).
- `preset = "pilot"` only when the destination actually has a pilot preset
  (`:1551-1558`) — prefilling a slug no radio carries leaves the whole group
  unchecked and the form posts no preset at all.
- `pdb_source` token is `handoff:<id>` (`:1559-1568`).
- `scout_handoff_opened` fires here, paired with `scout_handoff_created` at the
  Scout end, so a handoff created and never arrived shows as a gap between two
  counts (`:1569-1587`).

The Scout end is `POST /scout/handoff/tool` (`scout/routes.py:2226`), which
stages the PDB into the shared `tool-inputs` bucket and inserts the row
(`scout/handoff.py:1-21`, `shared/handoffs.py:57-94`).

**Destination set is six tools**, hand-maintained in a leaf module so three
surfaces agree: `scout/handoff.py:65-74` — `rfantibody, bindcraft, pxdesign,
boltzgen, rfdiffusion, iggm`. The exclusions are reasoned at
`scout/handoff.py:50-64`: `esmfold2-design` and `opendde` take sequences and
have no target upload; `boltz2` is excluded because it folds a binder the Scout
user does not have yet. `rfd4` and `proteina` are **not** in the set and no
reason is recorded for either (see section 6 item 5).

### 1.3 `public.scout_handoffs` — what the table actually holds

`supabase/migrations/0007_scout_handoffs.sql:15-28`:
`id, user_id, pdb_storage_path, pdb_filename, target_chain,
hotspot_residues integer[], scout_job_id, scout_epitope_id, created_at,
consumed_at, expires_at`. Service-role only, no anon/authenticated policies
(`:30-38`).

Two facts matter for a campaign:

1. **`expires_at` is read by nothing.** `get_handoff` checks only `consumed_at`
   (`shared/handoffs.py:107-121` and `:136-137`). The real deadline is the
   bucket's 30-day age sweep (`cron/purge_old_storage.py`).
2. It carries a **target**, not a design. Nothing in this table can represent
   step 2 of a chain.

### 1.4 The two "campaigns" areas, disambiguated

The task flagged this as unknown. They are **two unrelated products**, and the
collision is already documented in the repo.

**(a) `templates/campaigns/` and the admin campaigns view = the WET-LAB CRO
funnel. Not reusable as the engine.**

- Rendered from `blueprints/lab_projects.py:1441` (`campaigns/dashboard.html`)
  and `:1526` (`campaigns/detail.html`). The page title is "My Lab Projects"
  (`templates/campaigns/dashboard.html:2`); the subtitle reads "Scoping requests
  you have submitted to the Ranomics CRO team" (`:8`).
- Backed by `public.lab_campaigns`
  (`supabase/migrations/0011_lab_campaigns.sql:24-41`): `source_job_id`,
  `candidate_indices`, `assay_type` in `(yeast_display, mammalian_display,
  dms)`, `budget_band`, and the FSM `submitted -> reviewed -> scoped ->
  accepted -> declined`.
- Admin side: `blueprints/admin.py:125` renders
  `templates/admin/campaign_detail.html` with a shortlist and a quote panel, and
  `templates/admin/campaigns_list.html:57` names
  `templates/campaigns/dashboard.html` as its user-facing mirror.
- `0034_compute_campaigns.sql:21-24` states the separation outright: it is "the
  wet-lab CRO sales handoff with an incompatible FSM, RLS, and
  (manual/off-platform) billing model. **Do not overload that table.**"

It is **not abandoned**: it is live, it already supports three shortlist shapes
(job-scoped `shared/campaigns.py:240`, target-scoped `:297`, campaign-scoped per
`shared/campaigns.py:129-136` from migrations 0037 and 0040), and it is the
natural **terminus** of a binder campaign (section 2.1, hop 4). It is just not
the engine.

**(b) `templates/runs/` + `blueprints/campaigns.py` +
`shared/compute_campaigns.py` = the SELF-SERVE COMPUTE campaign.** This is the
reusable machine, and it is substantial (2,813 lines in
`shared/compute_campaigns.py`). Its routes live at `/campaigns/*` and render
`runs/*.html` (`blueprints/campaigns.py:156`, `:185`, `:838`); the vacated
wet-lab `/campaigns/*` URLs 301 to `/lab-projects/*` (`:1238-1267`).

What it already gives us:

| Capability | Where |
| --- | --- |
| Coordinator row plus child `tool_jobs` linked by `campaign_id`, `chunk_index`, `attempt` | `0034_compute_campaigns.sql:88-168` |
| DB-enforced single dispatch per chunk (partial UNIQUE index) | `0034_compute_campaigns.sql:135-137` |
| Fund-and-drain billing: **no escrow**, a normal per-child hold on the unchanged `reserve_hold` path | `0034_compute_campaigns.sql:19-29`, `shared/compute_campaigns.py:1924-1950` |
| A summed start gate that checks and never debits | `shared/compute_campaigns.py:1609-1651` (`campaign_preauth`) |
| Driver: read -> launch -> reconcile -> finalize, O(1) per tick | `shared/compute_campaigns.py:2253-2275` |
| **Advance-on-child-completion hook** | `shared/jobs.py:2524-2529` -> `:2534-2549` -> `shared/compute_campaigns.py:2621-2638` |
| Terminal rollup with fail-safe counts | `shared/compute_campaigns.py:2419-2455` (`_maybe_finalize`) |
| Pause on insufficient funds, resume on top-up, 14-day TTL | `shared/compute_campaigns.py:2525-2558`, `0036_campaign_pause_columns.sql` |
| Cancel: stop dispatch, cancel in-flight children through the owner-scoped `cancel_job` CAS, refund surplus | `shared/compute_campaigns.py:2770-2812` |
| Progress JSON on a 5 s poll with a throttled inline reconcile | `blueprints/campaigns.py:855-915` |
| Quality counting computed at render, never stored | `blueprints/campaigns.py:916-968` |

### 1.5 The one real chain hop that already ships: the refold

The most important finding, and the market analysis does not mention it.

`POST /jobs/<id>/refold` (`blueprints/jobs.py:1509`) and
`POST /campaigns/<id>/refold` (`blueprints/campaigns.py:1112`) take a finished
design run and **spawn N new jobs in a different tool, with their own pre-spawn
money gate**, then land the user on `/jobs/compare`.

- Source set: `shared/refold.py:27-42` — `rfdiffusion, bindcraft, rfantibody,
  pxdesign, boltzgen, rfd4`.
- Destination set: `shared/refold.py:46-56` — `colabfold, esmfold, boltz2`.
- Sequences come from the source result's candidates
  (`shared/refold.py:110-131`), capped at `MAX_REFOLD_N = 10`
  (`shared/refold.py:62`).
- Boltz-2 is a **cofold against the source job's own staged antigen**, not a
  monomer fold (`blueprints/jobs.py:1405-1447`).
- Money: `refold_gate` runs **before any Modal submit** and refuses a frozen or
  unreadable wallet and a balance under `refold_start_usd`
  (`shared/wallet_guard.py:323-375`, called at `blueprints/jobs.py:1573`). The
  figure is $0.11 per Boltz-2 fold and $0 for colabfold/esmfold — the latter
  named as a gap, not a measurement (`shared/wallet_guard.py:292-321`,
  `_REFOLD_PER_FOLD_USD` at `:126`).
- Scores come back onto the **source** job's table by rebuilding the FASTA
  header on both sides of a join: no new column, works for refolds spawned
  before that module existed (`shared/refold_scores.py:1-23`, `design_key` at
  `:46-57`).

So "design -> cofold -> score joined back" is **built, funded and shipped**. It
is one button press, not automatic, and it requires `src.status == "succeeded"`
(`blueprints/jobs.py:1536-1537`).

### 1.6 The multi-tool launch, which is parallel and not a chain

`shared/target_launch.py` plus `POST /targets/<id>/launch`
(`blueprints/targets.py:1273`). Worth reading before designing anything here,
because it already solved two problems a chain has:

- **Preauth must be summed, not looped.** `campaign_preauth` never debits, so N
  per-tool calls all read the same balance and N-1 campaigns silently park in
  `paused_insufficient_funds` (`shared/target_launch.py:33-44`).
- **Ordering is the whole design:** validate every tool, one summed start gate,
  create every run as `draft` (inert — `drive_campaign` refuses it and no hold
  is ever placed), only then fund and drive
  (`blueprints/targets.py:1276-1286`).

Reuse that ordering verbatim. It is the answer to "what happens if the thing
fails half-built".

---

## 2. Which chains are real

### 2.1 Hop-by-hop verdict

**Hop 1 — Scout -> design tool.** Works today for six tools, as one user click
plus a form submit (`scout/handoff.py:65-74`,
`blueprints/tools.py:1538-1587`). It carries the PDB, the chain and the
residues. *Missing for one-click:* nothing is auto-submitted — the handoff lands
on a **form** the user must fill and POST, and that POST goes through the
ordinary wallet decorator (`shared/wallet_guard.py:525`). A campaign has to
drive the submit itself.

**Hop 2 — design tool -> folding / cofolding tool.** Works today for six source
tools into three destinations, already funded, already spawning real jobs
(section 1.5). *Missing:* it is a button, not automatic, and it needs
`succeeded`. The webhook sanitiser strips the sequence key from mid-run
heartbeats (`webhooks/modal.py:419`, noted at `shared/refold.py:34-39`), so a
cancelled, timed-out or swept design run has **no sequences to refold at all**.
The chain cannot salvage step 2 from a partial step 1.

**Hop 3 — fold -> score / shortlist.** Partly works. Scores join back to the
source rows with no new storage (`shared/refold_scores.py`); the quality bar is
computed at render from `shared/score_legends.py:1527` (`GATE_COLUMNS`) via
`shared/jobs.py:642` (`count_candidates_meeting_bar`), summed per campaign at
`blueprints/campaigns.py:916-968`; and the per-design surface and liability
screen exists as an **on-request, one-design endpoint**
(`blueprints/jobs.py:1965`, `shared/design_quality.py:1-27`). *Missing:* the
shortlist itself is a browser-side selection —
`blueprints/lab_projects.py:1456` calls the key "the browser's sessionStorage
key suffix" — so a campaign that wants to *present* a shortlist must compute one
server-side, and nothing does that today.

**Hop 4 — shortlist -> wet lab.** Works today as a scoping request, from a job,
a campaign or a target (`shared/campaigns.py:193`, `:240`, `:297`). Out of scope
for this feature; it is the existing terminus.

### 2.2 The "identifiable designed chain" rule — reuse, do not invent

PR #523 (commit `837c2e28`, "Quality and safety flags on design results")
settled this. **Do not write a new rule.** It is two functions:

- `shared/design_quality.py:69-100` — `designs_its_own_chain(tool)`: whether a
  row of this tool can yield ONE identifiable designed chain. It reads
  `BINDER_DESIGN_TOOLS | {"esmfold2-design"}`
  (`shared/design_quality.py:66`, `:98-100`; `BINDER_DESIGN_TOOLS` is derived
  from the PDB preflight rules at `shared/pdb_preflight_rules.py:1146`). **The
  gate is the TOOL, never the row's shape** — the docstring records the defect
  that forced it: `_single_fold_record` gives an ESMFold fold a one-row
  candidate list carrying `sequence` and an inline PDB, which matched the
  row-shape rule, so a customer's own input protein was screened and labelled as
  a design (`shared/design_quality.py:79-100`).
- `shared/design_quality.py:101-185` — `designed_chains(...)`: two rules in
  order, both borrowed from `shared/exports.py` rather than invented. (1) the
  chain carrying the row's own designed sequence; (2) failing that, every chain
  that is not the target chain named by `target_chain_for_export`.

Resolved membership, as of this commit:

| Tool | Identifiable designed chain? | Why |
| --- | --- | --- |
| `rfdiffusion`, `bindcraft`, `boltzgen`, `pxdesign`, `rfantibody`, `proteina`, `rfd4` | **Yes** | in `TOOL_RULES` (`shared/pdb_preflight_rules.py:1132-1140`) |
| `esmfold2-design` | **Yes** | explicit extra: designs from a target *sequence*, so it has no preflight entry (`shared/design_quality.py:60-66`) |
| `iggm` | **No** | a designer, excluded on the science — an antibody design has a heavy AND a light chain, and the figure describes one chain (`shared/design_quality.py:72-78`) |
| `af2`, `colabfold`, `esmfold`, `boltz2`, `opendde`, `mpnn` | **No** | fold or re-sequence tools: no designed chain at all |

Also reuse the copy constraint, which is already a product rule held in code:
these are screening numbers on a predicted structure, nothing there supports
comparing designs, and **no copy may read as a pass or a fail**
(`shared/design_quality.py:35-47`). A "shortlist" that reads as a verdict breaks
it.

### 2.3 Candidate chains, scored against the four sets

Four sets must agree for a hop to work with no new per-tool code: Scout handoff
destinations (`scout/handoff.py:65-74`), refold sources
(`shared/refold.py:27-42`), identifiable designed chain (section 2.2), and
compute-campaign supported tools (`shared/compute_campaigns.py:59-88`).

| Design tool | Scout -> it | it -> Boltz-2 | designed chain | campaign-able | Start minimum |
| --- | --- | --- | --- | --- | --- |
| `rfdiffusion` | yes | yes | yes | yes | derived from a 1-design run at the 120-aa pivot (`shared/wallet_guard.py:288-289`) |
| `bindcraft` | yes | yes | yes | yes | **base hard cap, $8.00** (`shared/wallet_guard.py:274`; Leo 2026-10-16 at `:162-167`) |
| `rfantibody` | yes | yes | yes | yes | flat $2.00 (`shared/wallet_guard.py:117`, `:282`) |
| `pxdesign` | yes | yes | yes | yes | flat $2.00 (`shared/wallet_guard.py:116`, `:280`) |
| `boltzgen` | yes | yes | yes | yes | $0 — no branch, falls through (`shared/wallet_guard.py:286-287`) |
| `iggm` | yes | **no** | **no** | yes | base hard cap $3.00 (`shared/wallet_guard.py:274`) |
| `rfd4` | **no** | yes | yes | **no** | flat $1.00 (`shared/wallet_guard.py:120`, `:284`) |
| `proteina` | **no** | **no** | yes | yes | flat $1.00 (`shared/wallet_guard.py:113`) |
| `esmfold2-design` | **no** | **no** | yes | **no** | base cap x `n_seeds` (`shared/wallet_guard.py:276-277`) |

Five tools clear all four columns as they stand: `rfdiffusion, bindcraft,
rfantibody, pxdesign, boltzgen`. `rfd4` clears three and fails only the Scout
handoff column, which D1 closes with a one-line addition (section 2.4), making
six.

### 2.4 The chain the customer chooses (Leo, 2026-12-08)

Leo's ruling: do not pick one designer. Use the newest, state-of-the-art
designers, and take account of what the customer actually wants -- a nanobody
(VHH) or a mini-protein binder. The shape of the binder is a fork in the TOOL
SET, not a preset of one tool, so the campaign asks which shape and lists the
designers that serve it.

**Do not build a new list.** `shared/tool_chooser.py` already asks exactly this
question. Its question 2 is "what shape of binder do you want back", with
options `mini-protein`, `nanobody`, `scfv`, `peptide` and `unsure`
(`shared/tool_chooser.py:68-74`), resolved against one typed table whose every
entry cites the tool's own copy (`:106-325`). The claims a customer acts on are
read off the enforcing code path, and `tests/test_tool_chooser.py` asserts the
chooser and the gate cannot drift (`shared/tool_chooser.py:19-34`). `/tools`,
which renders it, needs no login and carries no `noindex`
(`blueprints/tools.py:2878-2879`), so strangers already answer this question.

Shape to designers, read off that table:

| Shape | Designers the chooser returns | Can run as a chain today |
| --- | --- | --- |
| `mini-protein` | rfdiffusion, bindcraft, pxdesign, boltzgen, proteina, rfd4, esmfold2-design | all but `proteina` and `esmfold2-design`; `rfd4` needs one line (below) |
| `nanobody` | boltzgen, rfantibody | both |
| `scfv` | esmfold2-design | none -- it takes a target SEQUENCE, so Scout cannot reach it |

**Decision: the campaign lists only the chain-capable designers, and `rfd4`
joins them.** So the lists are:

* **Nanobody / VHH** -- `rfantibody` (dedicated single-domain designer,
  `tools/rfantibody/__init__.py:192-196`; Bennett et al., Nature 2026,
  `tools/rfantibody/meta.py:42`) and `boltzgen`'s `nanobody-anything` protocol
  (`tools/boltzgen/__init__.py:38-42`,
  `templates/tools/boltzgen_form.html:185`).
* **Mini-protein** -- `rfd4` (newest on the hub: Corley et al., 2026, a
  preprint with no DOI, `tools/rfd4/meta.py:30-42`), `boltzgen`
  (Stark et al., bioRxiv 2025, `tools/boltzgen/meta.py:23-24`), `bindcraft`
  (Pacesa et al., Nature 2025), `pxdesign` and `rfdiffusion`.

`proteina` is absent because both its ends are closed (section 2.5), and no
scFv chain exists in phase 1.

**The one-line change `rfd4` needs.** It is missing from
`VALID_HANDOFF_TOOLS` (`scout/handoff.py:65-74`) while meeting that set's own
stated membership test -- "its form has a target-structure upload, a
target-chain field, and a field for the residues"
(`scout/handoff.py:50-64`). Its form has all three under the standard names:
`target_pdb`, `target_chain`, `hotspot_residues`
(`templates/tools/rfd4_form.html:169-192`), and its `validate` REFUSES a submit
with no hotspots (`tools/rfd4/__init__.py:156-162`), which is precisely what
Scout supplies. The set lists reasons for excluding `esmfold2-design`,
`opendde` and `boltz2` and says nothing about `rfd4`, so this is the oversight
section 6 item 5 already flagged. Adding it is one line plus its entry in
`tests/test_scout_handoff_prefill.py`.

**Caveat to state on the nanobody list.** `boltzgen`'s nanobody path has never
been run through this app. Leo's 2026-11-13 ruling on #514 was "strip both,
keep nanobody, fix its wording", and that commit records that the live nanobody
proof was filed as deferred in two handoff docs and never recorded since
(`e9848c4e`, and the surviving note at `tools/boltzgen/__init__.py:25-37`).
`boltzgen` also has no start-minimum branch, so it falls through to $0
(`shared/wallet_guard.py:286-287`) -- a named gap, not a measurement
(`:306-312`), which means a drained balance can start a BoltzGen chain that
stops with nothing. `rfantibody`, at $2.00, cannot.

**INTERNAL FIGURES, NOT CUSTOMER-FACING (see D7).** Chain cost, design start
minimum plus five Boltz-2 folds at $0.11: `boltzgen` about $0.55, `rfd4` about
$1.55, `pxdesign` and `rfantibody` about $2.55, `bindcraft` about $8.55. Only
`bindcraft` is outside a $5 minimum top-up. These exist to size the gate and to
order the list; none of them appears on any screen.

### 2.4b The sentence beside each designer (Leo, 2026-12-08)

Leo: the sentences saying what each designer IS are important. They are the
screen's real content -- the list is otherwise five names a bench biologist
cannot choose between.

**The copy already exists, per tool, in the customer's voice.** Every design
tool carries a `when_to_use` list in its `about` block, written as the reason a
customer would pick it:

* `rfantibody` -- "You want a nanobody scaffold rather than a de novo
  mini-protein." (`tools/rfantibody/meta.py`, `about["when_to_use"]`)
* `boltzgen` -- "You have not settled on the binder format and want to aim
  mini-proteins and nanobodies at the same site."
  (`tools/boltzgen/meta.py`, same key)
* `bindcraft` -- "You would rather see a filtered shortlist than every candidate
  the run generated." (`tools/bindcraft/meta.py`, same key)
* `rfd4` -- "You would rather have sequence and structure out of one model than
  run a separate sequence-design step." (`tools/rfd4/meta.py`, same key)
* `pxdesign` and `rfdiffusion` additionally carry a `comparison_one_liner`
  paragraph in the same register (`tools/pxdesign/meta.py:comparison_one_liner`,
  `tools/rfdiffusion/meta.py:comparison_one_liner`).

These are the SAME strings `shared/tool_chooser.py`'s table cites as the source
of each tool's claims (`shared/tool_chooser.py:8-18`), so reusing them is what
stops the campaign screen and `/tools` drifting apart. Write no new copy for
this screen.

**THE COPY CANNOT BE LIFTED BLINDLY, and one sentence is already false inside a
chain.** `rfd4`'s third `when_to_use` bullet reads "You have your own way of
judging a complex. This tool hands back structures and no score." That is true
of the tool alone -- `rfd4` streams no score (`shared/refold.py:34-39`) -- and
FALSE on this screen, because the campaign's entire second step is the score it
says the customer will not get. Each sentence must be read as it will appear
inside a chain, and any that describes the standalone tool's limits has to be
dropped or rewritten. A task, not an assumption.

### 2.4c No money on the choose screen (Leo, 2026-12-08)

Leo: do not give the customer a rough cost to start; they fund a wallet either
way.

**No figure appears on the shape question, the designer list, or the confirm
screen.** Not a start minimum, not a chain total, not a band. The internal
figures above size the gate and order the list and go nowhere near a template.

**This needs no new copy either, because the gate already obeys the rule.**
When the balance is short the customer gets `templates/wallet/topup.html` with a
reason, and that page names no amount: the `insufficient_balance` arm reads
"Your balance does not cover this run. Top up, then go back to the form and run
the job once your balance updates" (`templates/wallet/topup.html:152-160`), and
the `wallet_empty` arm likewise (`:139-148`). The campaign-side refusal copy is
pinned to name no amount as well (`shared/compute_campaigns.py:1653-1661`).

**The one real cost of the rule, stated rather than hidden.** `bindcraft` needs
$8.00 to start and `MIN_TOPUP_USD` is $5, so a customer who funds the minimum,
picks BindCraft and is refused has no way to tell how much more is needed. Two
mitigations, neither of which names a price:

1. **Order each list cheapest-to-start first**, so the default reading order is
   also the affordable one. `boltzgen`, `rfd4`, `pxdesign`, `rfdiffusion`, then
   `bindcraft` last. Costs nothing and is where the plan now stands.
2. `bindcraft` carries one sentence in its own words saying it is the
   heaviest run on the list -- a sentence about size, not about dollars.

Not mitigated: nothing tells a refused customer the figure. That is the rule
working as instructed, and it is recorded here so it is a choice rather than a
defect found later.


### 2.5 Chains that are NOT real today

- **Any chain through `proteina`:** it is in neither the Scout handoff set nor
  the refold source set, so both ends are closed (`scout/handoff.py:65-74`,
  `shared/refold.py:27-42`).
- **Any chain whose step 2 reads a *partial* step 1:** sequences are stripped
  from mid-run heartbeats (`webhooks/modal.py:419`), so a cancelled, timed-out
  or swept design run yields nothing to fold.
- **Any chain that puts `mpnn` between design and fold:** `mpnn` is reachable
  only through the separate `resample_from` prefill, which is destination-pinned
  and needs `src.status == "succeeded"` plus an inline `pdb_b64`
  (`blueprints/tools.py:1596-1630`). Not worth v1.
- **Scout -> several design tools at once:** the Scout POST targets one tool
  (`scout/routes.py:2226`).

---

## 3. The hard problems, each with the code that causes it

### 3.1 Billing a multi-step run on a per-GPU-second wallet, committed once

**What the wallet does today.** Three money shapes, and the campaign layer
deliberately reuses the ordinary ones:

- A *hold*: a cushioned reservation at dispatch, settled on completion
  (`shared/compute_campaigns.py:1741-1758`, `child_hold_usd`).
- A *live anchor*: a $0 anchor plus a per-GPU-second meter for tools in
  `_LIVE_ALL_PRESETS` (`shared/wallet_guard.py:96-108`) — which is **every
  design tool in the recommended chain**. The balance drains as the run
  proceeds, the run stops at $0, and the user keeps whatever already streamed.
- A *start minimum*: the balance a live run needs before it may start
  (`shared/wallet_guard.py:138-292`). This is the only up-front figure.

**What is held, and when: nothing is escrowed.**
`0034_compute_campaigns.sql:19-29` is explicit — "No escrow debit.
`compute_campaigns.budget_usd` is the authorized ceiling; `reserved_usd` is a
DERIVED admission counter (sum of open child holds) ... So
`balance == SUM(wallet_transactions.amount_usd)` holds automatically and
delivered-only billing falls out for free."

**So a chain's commit-once gate must be a start minimum, summed over the steps,
checked and never debited.** Both halves exist:

- `campaign_preauth` checks without debiting and is documented as safe to sum
  (`shared/compute_campaigns.py:1609-1651`, `shared/target_launch.py:33-44`).
- `refold_gate` is the precedent for funding a *chained* step at the spawn
  (`shared/wallet_guard.py:323-375`). Its design note is the whole lesson: the
  funding hole "closes at the SPAWN, in the step that builds the chain: refuse
  to spawn the fold unless the balance covers it"
  (`shared/wallet_guard.py:267-275`).

Recommended gate:
`live_start_usd(design_tool, params) + refold_start_usd("boltz2", n)`. It must
return **402, not 200**, because both refold routes are `@idempotent()` and a
200 refusal is stored for the idempotency TTL — the exact hazard
`shared/wallet_guard.py:349-353` names.

**If step 2 fails after step 1 was charged.** Step 1 is already settled and
billed on its own ledger rows; step 2's children settle or refund on their own.
There is no cross-step refund anywhere in the code, and there must not be one —
step 1's designs were genuinely delivered, and the delivered-only model is what
makes the ledger self-consistent (`0034_compute_campaigns.sql:19-29`).
**The user keeps step 1's designs and pays for step 1.** That is correct
behaviour and a copy problem, not a code problem (section 3.2).

**What a cancel mid-chain refunds.** Reuse `cancel_campaign`
(`shared/compute_campaigns.py:2770-2812`): it flips the parent, then cancels each
in-flight child through the owner-scoped `cancel_job` CAS, which bills the
consumed GPU time and refunds the surplus; undispatched work simply never runs.
Two cautions carried from memory (UNVERIFIED in the repo, but cheap to respect):
a cancel before the first heartbeat is $0 with the full hold returned, and a
native `window.confirm` on a cancel button has previously wedged the tab so the
cancel POST never fired. Do not reintroduce one.

**Do not show a pre-run total.** Leo's standing rule is held in code:
`tests/test_no_prerun_numbers_logged_in.py:1-12` enforces it, and `:78` is where
`templates/runs/new.html` and `static/js/preflight.js` enter its scan list. A
chain confirm screen is a new template and inherits that rule. Separately, any
money a confirm screen *does* render above a consent checkbox must come from a
server-side printed string rather than being re-derived in the template
(`tests/money_display_guard.py:1-9`).
The insufficient-funds refusal is likewise pinned to **name no amount**
(`shared/compute_campaigns.py:1653-1661`; the verification message deliberately
does print a threshold, `:1664-1667`).

### 3.2 Showing failure partway through

`classify_terminal_state` is **per job and has no parent notion whatsoever**
(`shared/jobs.py:861-920`). Its vocabulary is `succeeded`,
`completed_no_yield`, `user_cancelled`, `timeout_with_delivery`,
`no_progress_timeout`, and the mapped failure buckets. There is no "step 2 of 3
failed" class, and there should not be one.

The parent-level rollup already exists one layer up, and already has the right
three-way answer: `_maybe_finalize` resolves to `completed`,
`completed_with_failures` or `failed` on the succeeded-child count
(`shared/compute_campaigns.py:2437-2446`), with fail-safe count defaults that can
never terminalise a parent while a child is still running (`:2428-2436`).

For a chain, `completed_with_failures` is exactly "you have designs, you have no
scores". The user keeps step 1's output because step 1's result rows are never
touched, and the partial-run copy helper is already built:
`shared/run_notices.py::campaign_partial_line`, imported at
`blueprints/campaigns.py:33` and used at `:847`.

One hazard to design around, recorded at `shared/design_quality.py:28-33`:
`job_status` has **no terminal guard**, so a persist-time write can land on a run
that has already been refunded or cancelled — "streamed designs were delivered on
a refunded run for exactly this reason". Any chain code that writes to a parent
on a child's completion must check terminal state itself.

### 3.3 Progress polling, and whether the job machinery can express a parent

**It already can, for a homogeneous parent.** The pieces:

- Parent -> child linkage: `tool_jobs.campaign_id`, `chunk_index`, `attempt`,
  with a DB `CHECK` that a campaign child always carries the latter two
  (`0034_compute_campaigns.sql:88-168`).
- Counts: `get_progress_counts` (`shared/compute_campaigns.py:1346`), served by
  the partial `(campaign_id, status)` index
  (`0034_compute_campaigns.sql:130-132`).
- Poll endpoint: `/campaigns/<id>/status.json`
  (`blueprints/campaigns.py:855-915`), which also runs a throttled inline
  reconcile so atomic-pattern tools — `proteina`, `iggm`, and the
  `boltz2`/`mpnn`/`af2` shape, which return inline and post no terminal webhook
  — still advance on a watched page (`:865-881`,
  `shared/compute_campaigns.py:2640`). **This matters for the chain**: the
  Boltz-2 step is one of those tools, so its children do not advance without
  either a watched page or the five-minute cron.
- Advance-on-completion: `complete_job` -> `_drive_campaign_after_terminal` ->
  `maybe_drive_campaign_for_job` (`shared/jobs.py:2524-2549`,
  `shared/compute_campaigns.py:2621-2638`). **This is the hook a chain needs**,
  and it is already best-effort and already cannot break the terminal write.

**What it cannot express:** a parent whose steps use *different tools*.
`compute_campaigns` has one `tool`, one `preset` and one shared `params` jsonb
(`0034_compute_campaigns.sql:38-46`), and `_dispatch_chunk` rebuilds every
chunk's payload from exactly those (`shared/compute_campaigns.py:1957-1990`). A
chain is heterogeneous by definition.

**Two ways out; the lazy one wins for v1.**

- **(A) A new `design_chains` table** with ordered step rows. Clean, but it is a
  migration plus a second driver, a second status FSM and a second cancel path —
  a near-duplicate of a 2,813-line module.
- **(B) Reuse what is already on `tool_jobs`.** Two existing untyped grouping
  mechanisms need no schema change:
  - `tool_jobs.campaign_label`, a free-form grouping string already set by the
    refold spawn to `validation-of-<srcid>` (`shared/jobs.py:722`, `:1416`,
    `:1431`; `blueprints/jobs.py:1582`).
  - underscore-prefixed `inputs` keys, the established convention for
    provenance that is not a tool parameter — `_refold_of_job_id`,
    `_campaign_label`, `_pdb_storage_path`
    (`blueprints/jobs.py:1392-1393`, `:1444-1447`). The settle and cap-math
    paths are what skip the prefix (`shared/jobs.py:2726`, `:2877`);
    `create_job` itself does not filter on it.

  Reading them back is a single jsonb-filtered query, the pattern
  `shared/refold_scores.py:19-23` already uses on
  `inputs->>_refold_of_job_id`: one round trip per page.

  **Recommendation: (B) for phase 1, (A) only if phase 2 needs resume or an
  admin view.** A two-step chain with a known shape does not need a table.

### 3.4 Is a schema change needed?

**Settled by D5: no, in either phase.** The sketch below is kept as a record of
what was considered and is withdrawn, not deferred.

**Phase 1: no.** Nothing in option (B) writes a column that does not exist.

**Phase 2, only if we take option (A) or add a parent status.** Two precedents
set exactly what to hand Leo:

- Adding a *status value* to `compute_campaigns` required rewriting the CHECK
  constraint in its own migration: `paused_insufficient_funds` went in at
  `supabase/migrations/0035_phase2_remove_daily_cap.sql:97-113`, and the Python
  constant set still does not list it (`shared/compute_campaigns.py:244-247`,
  against the pause code at `:2525-2558`). So *any* new parent status is a
  migration.
- Adding *columns* follows the 0036 pattern: `ADD COLUMN IF NOT EXISTS`,
  idempotent, applied **before** the code deploys
  (`0036_campaign_pause_columns.sql:17-21`).

If phase 2 wants a real chain object, the minimum honest migration is:

```sql
-- 00NN_design_chains.sql   (NOT part of phase 1)
-- Why: a chain's steps use DIFFERENT tools, which compute_campaigns.tool
-- (one text NOT NULL column, 0034:38) structurally cannot represent.
CREATE TABLE IF NOT EXISTS public.design_chains (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    target_id    uuid,          -- design_targets (0039), nullable
    handoff_id   uuid,          -- scout_handoffs (0007), provenance only
    spec         jsonb NOT NULL,-- the ordered steps, as submitted
    status       text NOT NULL, -- CHECK (...) mirroring 0034:47-52
    created_at   timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);
ALTER TABLE public.tool_jobs ADD COLUMN IF NOT EXISTS chain_id   uuid;
ALTER TABLE public.tool_jobs ADD COLUMN IF NOT EXISTS chain_step integer;
-- plus a partial index on (chain_id, status) WHERE chain_id IS NOT NULL,
-- mirroring 0034:130-132, and an RLS self-read policy mirroring 0034:84-86.
```

That is a proposal, not a decision (Q5).

### 3.5 Does any of this land under `tools/**` and redeploy ten GPU apps?

**No, if the work stays on the web tier — which it should.**

The deploy trigger is `.github/workflows/deploy-modal.yml:51-158`. It fires on
`tools/**` (`:103`) with negations for `tools/**/meta.py`,
`tools/**/example/**` and `tools/**/__init__.py` (`:104-106`), plus three named
`static/example/` fixtures (`:153-156`) and the workflow file itself (`:157`).
There is **no per-path routing in the matrix**, so any entry that fires
redeploys all ten apps (`:135-137`).

Everything this feature needs is outside that trigger: `blueprints/`, `shared/`,
`templates/`, `scout/`, `supabase/migrations/`, `docs/`. This document is
docs-only, so **NO MODAL REDEPLOY**.

The one way phase 2 could trip it is if a chain needed a container to emit a new
key — the way #506 (`72d25895`) added a streamed designed-chain sequence to
`tools/rfd4/run_pipeline.py` and redeployed all ten apps. Avoid that: the
Boltz-2 and RFdiffusion containers already emit everything the recommended chain
reads. If it ever becomes unavoidable it needs an idle-fleet window.

---

## 4. Phased build plan

Effort figures are rough developer-days for one session in this repository, and
exclude Leo's review and any GPU validation wait.

### Phase 1 — "Binder campaign", two steps, no migration

**Gated on D3 passing.** The smallest thing a customer could actually use:
from a finished Epitope Scout feasibility result, the customer says whether
they want a nanobody or a mini-protein, picks a designer from the chain-capable
list for that shape (section 2.4), and one button runs it at pilot size and,
on success, automatically cofolds its top 5 designs on Boltz-2 and lands them
on one page showing the designs ranked by the cofold score.

Files touched:

- `scout/routes.py`, `templates/scout/feasibility.html` — a "Run a binder
  campaign" action beside the existing per-tool handoff picker. Reuses
  `create_handoff` unchanged.
- `blueprints/campaigns.py`, or a small new `blueprints/chains.py` — three
  routes: a confirm screen, a POST that gates and submits step 1, and a
  `status.json`. Model the POST's ordering on
  `blueprints/targets.py:1276-1286`: validate, one summed start gate, create
  inert, then fund.
- `shared/chains.py` (new, small) — the step spec, the summed gate
  (`live_start_usd` + `refold_start_usd`), and the `inputs` / `campaign_label`
  stamping convention from section 3.3 option (B).
- `shared/jobs.py` — one call beside `_drive_campaign_after_terminal`
  (`:2524-2529`) that, for a `succeeded` job carrying the chain stamp, triggers
  the existing refold spawn. It must check terminal state itself (section 3.2).
- `blueprints/jobs.py` — extract the spawn-loop body of `job_refold`
  (`:1583-1590`) so the hook can call it without a request context. No
  behaviour change to the existing route.
- `templates/` — one chain page and one confirm screen, each with an anonymous
  and a signed-in render (D6). The confirm screen carries the shape question and
  the per-designer list, each designer's sentence lifted from its own
  `when_to_use` copy and reread for chain context (D7a, section 2.4b). NO money
  figure on either screen (D7b, section 2.4c). No pass/fail language
  (`shared/design_quality.py:35-47`).
- `scout/handoff.py` — add `rfd4` to `VALID_HANDOFF_TOOLS` (one line), plus its
  entry in `tests/test_scout_handoff_prefill.py`.

Tests:

- The summed gate refuses with 402 and spawns nothing (the 402-not-200 reason is
  at `shared/wallet_guard.py:349-353`).
- Step 1 failing spawns no step 2, and the chain page reports the partial state
  with step 1's designs still listed.
- The terminal hook is a no-op for a cancelled or refunded step 1.
- No money figure of ANY kind on either new template, start minimums included
  (`tests/test_no_prerun_numbers_logged_in.py`); stricter than the existing rule,
  which allows an estimate-backed figure above a consent checkbox.
- Each designer's sentence is the live string from that tool's `when_to_use`,
  not a copy, so a tool's own wording cannot drift from the campaign screen.
- `rfd4`'s no-score sentence does not appear on the campaign screen (D7a).
- `tests/test_deploy_paths_exclusions.py` and
  `tests/test_deploy_trigger_covers_dockerfile_copies.py` still pass — they
  will, since nothing under `tools/**` changes.

Migration: **none.** GPU run: **one paid end-to-end validation**, Leo-approved
per job, roughly $1.70 at the figures in section 2.4. Effort: **4-6 days.**

### Phase 2 — widen the lists and close the gaps

Only if phase 1 lands and is used. **No migration** (D5) and **no resume path**
(D2), both of which this phase originally carried.

- BindCraft on the mini-protein list, behind its $8.00 start minimum, with copy
  that says so in full sentences — it is the one chain a $5 top-up cannot begin.
- A measured start minimum for `boltzgen`, closing the $0 gap
  (`shared/wallet_guard.py:306-312`) so a drained balance cannot start its
  chain, and a first live run of its nanobody path before that path is
  advertised as one-click (section 2.4's caveat).
- A server-side ranking by the Boltz-2 cofold score, so hop 3 is real, plus a
  one-click handoff into the existing wet-lab intake
  (`shared/campaigns.py:240`).
- Admin visibility, mirroring `blueprints/admin.py:125`.

Migration: **yes, one.** GPU run: one per new chain. Effort: **5-8 days.**

### Phase 3 — the things that make it a product rather than a demo

- Chains from a saved target rather than only from Scout (`design_targets`,
  migration 0039), which also makes a chain findable in the existing target
  fan-in.
- Observed quantity ranges on the confirm screen (market analysis item 5,
  `MARKET-ANALYSIS-2026-12-07.md:245-250`) — the only honest way to answer
  "what do I get" without quoting a price.
- Email on chain completion, reusing `_notify_campaign_finished`
  (`shared/compute_campaigns.py:2457`).

Effort: **4-7 days**, mostly copy and surface.

---

## 5. Decisions taken (Leo, 2026-12-08)

All six open questions were settled in one session. Where a decision supersedes
an earlier recommendation in this document, the superseded text has been
rewritten rather than left standing.

**D1. The customer picks the shape; the campaign lists the designers that serve
it, and only the ones that can run end to end.** Leo: use the newest,
state-of-the-art designers and take account of whether the customer wants a VHH
or a mini-protein. Reuses `shared/tool_chooser.py` rather than adding a second
list. `rfd4` joins the Scout handoff set (one line). Full detail and the lists
are in section 2.4, which replaces the single-default recommendation this
document originally carried.

**D2. One commitment at the start; the existing gate does the real work before
scoring.** There is no escrow to reserve against
(`0034_compute_campaigns.sql:19-29`), so a single commitment can only ever be a
balance check. `refold_gate` stays where it is, before any Modal submit
(`shared/wallet_guard.py:323-375`). A chain whose balance has drained by the
time the designs land ends as "designs delivered, scoring not funded" with a
top-up link. No second confirm, and nothing is held up front.

**D3. Prove step 2 before building anything, with no new code.** Nothing in
this repository shows a Boltz-2 cofold ever spawned off a design run, so the
money gate, the spawn, the cofold against the staged antigen and the score
join-back are all merged and unexercised (`72d25895`; section 6 item 4). The
existing second-opinion-fold button on a finished design run exercises all four
(`blueprints/jobs.py:1509`), at about $0.55 for five designs. Leo approved that
one job. If it fails, phase 1 does not start until it is fixed.

**D4. The final screen ranks by the cofold score and states no pass count.**
Ordered by the Boltz-2 score, the number shown per design, and no
"how many passed" figure. So the chain page calls neither
`count_candidates_meeting_bar` (`shared/jobs.py:642`) nor the quality-card
helper (`blueprints/campaigns.py:916-968`), which also keeps it clear of the
trap that `shared/score_legends.py:1527` names: a design tool's own ipTM is not
the cofold quantity, so two bars on one screen read as a contradiction. The
no-pass-or-fail rule (`shared/design_quality.py:35-47`) is satisfied by
construction.

**D5. No database table, in either phase.** The chain is built from
`tool_jobs.campaign_label` plus the underscore-`inputs` provenance keys and read
back with the jsonb filter `shared/refold_scores.py:19-23` already uses.
Revisit only if something concrete needs it, such as an admin view. D2 removed
the paused state a table would have tracked and D4 removed the rollup it would
have stored, so section 3.4's `design_chains` sketch is **withdrawn, not
deferred** -- it is kept there only as a record of what was considered.
**Nothing for Leo to apply by hand in phase 1 or phase 2.**

**D6. The campaign page is public and indexable.** Same two-render pattern as
the tool forms: strangers read the whole page and answer the shape question, the
submit control becomes a sign-in link, and the SEO title and description are
added on the anonymous render only (`blueprints/tools.py:1422-1452`). Nothing
leaks, because no money figure appears before a run in any case (section 3.1).

**D7. The designer sentences are the screen's content; no money figure is.**
Two instructions, same screen. (a) The sentence beside each designer matters and
comes from each tool's existing `when_to_use` copy, not from new writing --
except that any sentence describing the standalone tool's limits must be reread,
because `rfd4`'s "hands back structures and no score" is false inside a chain.
(b) No cost to start appears anywhere on the shape question, the designer list
or the confirm screen; the customer funds a wallet either way, and the existing
top-up gate already names no amount. Detail in sections 2.4b and 2.4c. The known
cost: a customer refused on a $5 balance is told no figure, which is the rule
working as asked.

### What these decisions changed about the build

D4 and D5 both removed work. The phase 1 slice is now smaller than section 4
originally scoped: no counting code on the chain page, no migration in any
phase, and no pause or resume logic. D1 added work: a shape question on the
confirm screen, one line in the Scout handoff set, and per-designer copy for up
to five mini-protein and two nanobody options. Net effect on phase 1 is roughly
flat, and phase 2 loses its migration and its resume path entirely.


## 6. What could not be settled from the repository

1. **Which tools are live in production.** `tool_enabled` reads
   `FLAG_TOOL_<NAME>` env vars only, fail-closed
   (`shared/feature_flags.py:59-62`), and the values live on Railway. The flag
   states for `boltzgen`, `iggm` and `proteina` are not readable here, and
   `shared/compute_campaigns.py:63-70` warns in as many words not to trust its
   own comment about `proteina`'s flag. Check the live values before committing
   to a chain.
2. **The ~$1.13 RFdiffusion start minimum** comes from memory of the 2026-10-15
   live test, not from this repository. The repo gives the derivation
   (`shared/wallet_guard.py:288-289`), not the number. Recompute it before
   putting it in a gate. Less load-bearing after D1, since RFdiffusion is one
   option in a list rather than the default, but its chain cost is still quoted
   in section 2.4.
3. **Whether Scout runs in-process or as a separate service in production.**
   `scout_bp` is registered in this app (`app.py:163`, `:856`), but
   `scout/handoff.py:34` redirects to a `TOOLS_ORIGIN` env var and its module
   docstring describes env vars "set on Railway scout service"
   (`scout/handoff.py:18-21`). If Scout is deployed separately, a one-click
   chain started from a Scout page is a cross-service POST and needs its own
   design.
4. **Whether any Boltz-2 cofold has ever been spawned in production.** The
   refold path and its gate are merged (`72d25895`, #506), but no run record in
   this repository shows the chain exercised end to end. Treat phase 1's
   validation run as the first.
5. **Why `rfd4` was left out of the Scout handoff set.** SETTLED as an action
   by D1 — it is being added — but the original reason is still unknown.
   `scout/handoff.py:50-64` gives reasons for excluding `esmfold2-design`,
   `opendde` and `boltz2` and says nothing about `rfd4` or `proteina`, and
   `rfd4` meets the set's own membership test. Treated as an oversight. If it
   was in fact deliberate, that reason is not in this repository.
6. **RFdiffusion's design yield.** The "2 of 8 runs produced no binder" figure
   comes from memory, not from any record in this repository. Treat it as a
   reason to validate, not as a measurement. D1 made it less consequential:
   RFdiffusion is now one option among five mini-protein designers rather than
   the default, so a customer who picks it is making their own choice.
7. **Whether BoltzGen's nanobody path has ever run through this app.** The
   evidence in the repo is negative but indirect: `e9848c4e` records the live
   nanobody proof as deferred in two handoff docs with nothing later recording
   it, and `tools/boltzgen/__init__.py:25-37` keeps that note. Absence of a
   record is not proof it never ran. It is on the nanobody list under D1, so
   this matters — confirm before the path is advertised as one-click.
8. **The two cancel cautions in section 3.1** (a cancel before the first
   heartbeat is $0 with the full hold returned; a native `window.confirm` once
   wedged a cancel POST) come from memory, not from code read in this session.
