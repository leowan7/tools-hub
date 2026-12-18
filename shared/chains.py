"""The binder campaign: one design run, then a Boltz-2 cofold of its designs.

Phase 1 of docs/scoping/BINDER-CAMPAIGN-SCOPE-2026-12-07.md. The customer
answers one question -- what shape of binder do you want back -- picks a
designer from the list for that shape, and one button runs the design job and,
when it succeeds, cofolds its top designs on Boltz-2 so the designs land on one
page ranked by the cofold score.

WHAT IS NEW HERE AND WHAT IS REUSED
-----------------------------------
New: this module (the designer lists, the summed start gate, the stamp that
marks a design run as a campaign step), two routes in blueprints/chains.py, two
templates, and one hook in shared/jobs.py::complete_job.

Reused unchanged: the design run is an ordinary form submit
(``blueprints/tools.py::tool_submit``), so validate, the PDB staging, the
wallet hold and the Modal submit are the same code every tool form runs. Step 2
is the second-opinion refold spawn (``blueprints/jobs.py::spawn_refolds_for_job``,
``shared/wallet_guard.py::refold_gate``), the path #550 and #551 built and a
production run exercised on 2026-12-09 (reported, not recorded here; see
``MINI_PROTEIN_DESIGNERS``). The scores come back onto the
design rows through ``shared/refold_scores.py`` with no new column, and no
migration is needed (decision D5).

NO MONEY FIGURE REACHES EITHER TEMPLATE (decision D7b). The figures below size
the gate only. A customer the gate refuses is sent to the ordinary top-up page,
which names no amount either (templates/wallet/topup.html).
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

logger = logging.getLogger(__name__)

# Step 2 is always a Boltz-2 cofold against the design run's own antigen: the
# only destination in shared/refold.py::DESTINATION_TOOLS that folds the binder
# WITH the target, so the only one whose number says anything about binding.
COFOLD_DEST = "boltz2"

# How many of the run's top designs step 2 folds. shared.refold's own default,
# so the campaign and the Refold button fold the same number.
def cofold_n() -> int:
    from shared.refold import DEFAULT_REFOLD_N  # noqa: PLC0415

    return DEFAULT_REFOLD_N


# The ``inputs`` key that marks a design run as step 1 of a campaign, and
# carries how many designs step 2 should fold. Underscore-prefixed, the
# established convention for provenance that is not a tool parameter
# (``_refold_of_job_id``, ``_pdb_storage_path``); ``create_job`` keeps it and
# the settle and cap-math paths skip the prefix.
STAMP = "_chain_cofold_n"

# Question 2 of shared/tool_chooser.py, which already asks exactly this and is
# the one place the question's wording lives. Phase 1 offers two of its five
# answers: scfv and peptide have no chain at all (scope section 2.4) and
# "unsure" is not a shape a designer list can be built from.
CAMPAIGN_SHAPES: tuple[str, ...] = ("mini-protein", "nanobody")

# Mini-protein designers, CHEAPEST TO START FIRST (decision D7b's first
# mitigation: the default reading order is also the affordable one).
#
# Two, not the five of scope section 2.4, and the cut is about evidence rather
# than taste: step 2 can only fold a design whose ROW carries the designed
# sequence, and for three of those five the row does not.
#
# * ``rfd4`` -- its container writes ``entry["sequence"]`` per design
#   (tools/rfd4/run_pipeline.py::_upload_design).
# * ``rfdiffusion`` -- a paid Boltz-2 refold of four RFdiffusion designs ran,
#   scored and billed in production on 2026-12-09. NOT A COMMITTED ARTEFACT:
#   that run is recorded outside this repository, so it is a report rather
#   than something a reader here can check. The nearest thing in the repo is
#   that ``rfdiffusion`` is in ``shared/refold.py::SOURCE_TOOLS`` with the
#   reason its sequences exist (MPNN runs inside its pipeline).
# * ``pxdesign`` -- its candidates carry NO sequence field. Read live under
#   build 582e0ebc: the CSV header is ``rank,pdb_key,source_rank,pAE,ipTM,
#   pLDDT`` and the FASTA download is the empty stub
#   (docs/qa/QA-2026-09-30-functional.md, finding P1-3).
# * ``boltzgen`` -- no committed artefact shows a sequence on its rows
#   (tools/boltzgen/example/result.json carries rank, scores and an inline
#   structure only), and it has no branch in
#   ``shared/wallet_guard.py::live_start_usd``, so its start minimum falls
#   through to $0. Phase 2 widens the list.
# * ``bindcraft`` -- scope section 4 puts it in phase 2 behind its $8.00 start
#   minimum, which a $5 minimum top-up cannot begin.
#
# A designer whose rows carry no sequence would run, bill, deliver designs and
# then silently fold nothing, which is the one failure this list exists to
# avoid. Adding one is a one-line change here plus one paid run to confirm the
# row shape.
MINI_PROTEIN_DESIGNERS: tuple[str, ...] = ("rfd4", "rfdiffusion")

# Both are nanobody designers by the hub's OWN mapping, not by a judgment made
# here: ``shared/tool_chooser.py::_FACTS`` gives rfantibody ``shapes={
# "nanobody"}`` and boltzgen ``shapes={"mini-protein", "nanobody"}``.
#
# NEITHER ROW CARRIES A SEQUENCE. rfantibody's candidates carry ``rank``,
# ``pdb_key`` and ``scores``; boltzgen's carry ``rank``, ``pdb_content_b64``
# and ``scores`` (tools/*/example/result.json). They reach step 2 because
# ``shared/refold.py::designed_sequence_from_structure`` reads the designed
# chain's sequence back off the design's own structure, naming that chain by
# eliminating the chains of the uploaded target rather than by letter or
# length. A design whose antigen cannot be matched, or that leaves more than
# one chain -- a full heavy-plus-light antibody run does -- yields no sequence
# and spawns no fold, which is the pre-existing "the scoring step did not
# start" path.
#
# NO NANOBODY CAMPAIGN HAS RUN END TO END IN PRODUCTION (2026-12-11). The
# fallback is covered by tests on the committed rfantibody- and
# boltzgen-shaped rows, and by nothing else.
#
# boltzgen's start minimum is $0 (``shared/wallet_guard.py::live_start_usd``
# has no branch for it, measured 2026-12-11), so a boltzgen campaign's summed
# gate asks only for the folds. That is how a standalone boltzgen run already
# behaves on its own form; this screen does not change it.
#
# ``pxdesign`` is NOT here and is not fixed by that fallback: its rows carry
# ``rank`` and ``scores`` only, with no structure of any kind to read
# (tools/pxdesign/example/result.json).
#
# ``germinal`` is NOT here either, and its absence is a DECISION taken when it
# was registered on 2026-12-16, not an oversight. It is a nanobody designer by
# the hub's own mapping (``shared/tool_chooser.py::_FACTS`` gives it
# ``shapes={"nanobody"}``), and its rows would very likely reach step 2 through
# the same structure-reading fallback -- its accepted designs are two-chain
# target-plus-binder complexes. But "very likely" is the whole problem: NO
# GERMINAL RUN HAS EVER EXECUTED, so there is no committed artefact and no
# production run showing the row shape, and this list's own standard is a paid
# run that confirms it. Adding it on the reasoning above would be exactly the
# failure the paragraph above ``MINI_PROTEIN_DESIGNERS`` describes -- a
# designer that runs, bills, delivers and then silently folds nothing.
#
# It also shares bindcraft's phase-2 reason: germinal's start minimum is its
# $8.00 base cap (``shared/wallet_guard.py::live_start_usd``), which a $5
# minimum top-up cannot begin. Revisit after rung 3 of
# docs/scoping/GERMINAL-SCOPE-2026-12-16.md runs one design end to end.
NANOBODY_DESIGNERS: tuple[str, ...] = ("rfantibody", "boltzgen")

_DESIGNERS_BY_SHAPE: dict[str, tuple[str, ...]] = {
    "mini-protein": MINI_PROTEIN_DESIGNERS,
    "nanobody": NANOBODY_DESIGNERS,
}

# A ``when_to_use`` bullet that is true of the tool alone and FALSE inside a
# campaign, so it is skipped rather than rendered (decision D7a). rfd4's third
# bullet is "You have your own way of judging a complex. This tool hands back
# structures and no score." -- and the campaign's whole second step is the score
# it says the customer will not get.
_NOT_TRUE_IN_A_CAMPAIGN = ("no score", "and no score")


def shape_label(shape: str) -> str:
    """The wording of one shape answer, read from the chooser that asks the
    question rather than written again here
    (``shared/tool_chooser.py::SHAPE_CHOICES``)."""
    from shared.tool_chooser import SHAPE_CHOICES  # noqa: PLC0415

    for value, label in SHAPE_CHOICES:
        if value == shape:
            return label
    return shape


def campaign_preset(adapter) -> Optional[str]:
    """The preset a campaign runs ``adapter`` at, or ``None`` when its form
    offers a choice this screen cannot make for the customer.

    "Pilot size" is not a universal slug: rfdiffusion's only preset is
    ``pilot`` and rfd4's only preset is ``binder_design``
    (tools/*/__init__.py). So: the pilot tier when the tool has one, else the
    tool's single tier, else nothing -- a tool with several non-pilot tiers is
    dropped from the list instead of being run at a tier nobody chose.
    """
    slugs = [p.slug for p in getattr(adapter, "presets", ())]
    if "pilot" in slugs:
        return "pilot"
    return slugs[0] if len(slugs) == 1 else None


def designer_sentence(slug: str) -> str:
    """The sentence shown beside a designer: the first of that tool's own
    ``about["when_to_use"]`` bullets that is still true inside a campaign.

    The live string, not a copy, so a tool's own wording and this screen cannot
    drift apart -- they are the same strings shared/tool_chooser.py cites.
    Empty when the tool carries no such copy, and the template then shows the
    tool's name alone rather than a sentence this module invented.
    """
    from shared.tool_meta import meta_for  # noqa: PLC0415

    meta = meta_for(slug)
    about = getattr(meta, "about", None) or {}
    for bullet in about.get("when_to_use") or ():
        text = str(bullet or "").strip()
        if not text:
            continue
        low = text.lower()
        if any(bad in low for bad in _NOT_TRUE_IN_A_CAMPAIGN):
            continue
        return text
    return ""


def chain_capable(slug: str) -> bool:
    """Whether ``slug`` can be step 1 of a campaign TODAY.

    Every clause is read off the code that enforces it, so a tool cannot be
    offered here and then refused one hop later:

    * it and the cofold tool are both enabled in this environment
      (``shared.feature_flags``);
    * Epitope Scout can hand a target to it (``scout.handoff.VALID_HANDOFF_TOOLS``);
    * its designs can be re-folded on Boltz-2 (``shared.refold.can_refold``);
    * a row of it yields one identifiable designed chain
      (``shared.design_quality.designs_its_own_chain``);
    * and :func:`campaign_preset` can name the tier to run it at.
    """
    from scout.handoff import VALID_HANDOFF_TOOLS  # noqa: PLC0415
    from shared.design_quality import designs_its_own_chain  # noqa: PLC0415
    from shared.feature_flags import tool_enabled  # noqa: PLC0415
    from shared.refold import can_refold  # noqa: PLC0415
    from tools import base as tool_base  # noqa: PLC0415

    if not tool_enabled(slug) or not tool_enabled(COFOLD_DEST):
        return False
    if slug not in VALID_HANDOFF_TOOLS:
        return False
    if not can_refold(slug, COFOLD_DEST):
        return False
    if not designs_its_own_chain(slug):
        return False
    adapter = tool_base.get(slug)
    return adapter is not None and campaign_preset(adapter) is not None


# Form fields a designer needs so that the run it starts is the SHAPE the
# customer picked. The campaign card posts the tool's own submit route with no
# form for the customer to fill, so any choice the tool's own form would have
# offered has to be made here or the tool's default decides it.
#
# boltzgen is the one that needs this, and without it the nanobody button was
# a lie: ``tools/boltzgen/__init__.py::validate`` defaults ``protocol`` to
# ``protein-anything`` and the binder length to 50-100 aa, so a customer who
# asked for a nanobody would have been billed for mini-proteins. The lengths
# are the nanobody range that validator's own comment quotes (110-130 aa), and
# ``nanobody-anything`` is in its ``ALLOWED_PROTOCOLS``.
#
# rfantibody needs no entry: its one preset designs VHH candidates
# (tools/rfantibody/__init__.py, the pilot preset's description), so the shape
# the customer picked is the only thing it makes.
_SHAPE_FIELDS: dict[tuple[str, str], dict[str, str]] = {
    ("nanobody", "boltzgen"): {
        "protocol": "nanobody-anything",
        "binder_length_min": "110",
        "binder_length_max": "130",
    },
}


def designers_for_shape(shape: str) -> list[dict]:
    """The designer cards for one shape: ``slug``, ``label``, ``preset``,
    ``sentence`` and any ``fields`` the shape needs, in the order
    :data:`MINI_PROTEIN_DESIGNERS` gives (cheapest to start first). Only
    chain-capable tools, so the list cannot offer a designer this deployment
    would refuse."""
    from tools import base as tool_base  # noqa: PLC0415

    out: list[dict] = []
    for slug in _DESIGNERS_BY_SHAPE.get(shape, ()):
        if not chain_capable(slug):
            continue
        adapter = tool_base.get(slug)
        out.append({
            "slug": slug,
            "label": adapter.label,
            "preset": campaign_preset(adapter),
            "sentence": designer_sentence(slug),
            "fields": _SHAPE_FIELDS.get((shape, slug), {}),
        })
    return out


# A sentence shown under a shape's heading, above its designers. The nanobody
# one says what the scoring step needs, because that arm reaches step 2 through
# ``shared/refold.py::designed_sequence_from_structure``, which names the
# designed chain only when one chain is left after the target's chains are
# removed. A run that returns a paired heavy and light chain leaves two, so it
# scores nothing -- and the customer is better told that here than after
# paying. It claims no result: no nanobody campaign has run end to end in
# production (2026-12-11).
SHAPE_NOTES: dict[str, str] = {
    "nanobody": (
        "The scoring step reads the designed chain out of each design's own "
        "structure, so it scores a single-domain binder. A run that returns a "
        "paired heavy and light chain together is delivered and kept, but it "
        "is not scored."
    ),
}


def campaign_shapes() -> list[dict]:
    """One entry per shape the campaign asks about: ``shape``, ``label``, its
    ``designers`` and any ``note``. A shape with no designers is kept, so the
    screen says the arm is not available instead of hiding the question."""
    return [
        {
            "shape": shape,
            "label": shape_label(shape),
            "designers": designers_for_shape(shape),
            "note": SHAPE_NOTES.get(shape),
        }
        for shape in CAMPAIGN_SHAPES
    ]


def listed_designers() -> frozenset[str]:
    """Every designer the campaign screens offer, whatever the shape."""
    return frozenset(MINI_PROTEIN_DESIGNERS) | frozenset(NANOBODY_DESIGNERS)


def cofold_request(form, tool_slug: str) -> int:
    """How many designs the submitted form asks to cofold, or ``0``.

    Read in ``blueprints/tools.py::tool_submit``, so it is a gate on a form
    field a crafted POST can set. BOTH tests, not just ``chain_capable``: a
    tool can clear every capability clause and still be off the list, and
    ``pxdesign`` is exactly that -- it is a refold source, a handoff target and
    a designer with a pilot preset, while its rows carry no designed sequence,
    which is why :data:`MINI_PROTEIN_DESIGNERS` leaves it out. Without the
    membership test a hand-written POST would stamp such a run, double-fund it,
    and then fold nothing.
    """
    if str(form.get("chain_cofold") or "").strip() not in ("1", "true", "on"):
        return 0
    if tool_slug not in listed_designers():
        return 0
    if not chain_capable(tool_slug):
        return 0
    return cofold_n()


def chain_start_usd(tool_slug: str, params: dict, n_folds: int) -> Decimal:
    """The balance a whole campaign needs before step 1 starts: the design
    run's start minimum plus the cofold's.

    SUMMED, NOT LOOPED, and checked without debiting -- there is no escrow
    anywhere in this application (supabase/migrations/0034_compute_campaigns.sql
    records why), so one commitment at the start can only ever be a balance
    check (decision D2). Both halves are the existing figures:
    ``live_start_usd`` for the design run, which is the same figure its own
    form gate applies, and ``refold_start_usd`` for the folds, which is the
    figure ``refold_gate`` applies at the spawn.

    The spawn's own gate is still the real guard on step 2: by the time the
    designs land the balance may have drained, and then the campaign ends as
    designs delivered and scoring not funded. This figure does not reserve
    anything against that.
    """
    from shared.wallet_guard import live_start_usd, refold_start_usd  # noqa: PLC0415

    return (
        live_start_usd(tool_slug, params or {})
        + refold_start_usd(COFOLD_DEST, n_folds)
    )


def chain_gate(user_id: str, tool_slug: str, params: dict, n_folds: int,
               back_url: str):
    """``None`` when the balance covers the whole campaign, else the top-up
    page with status 402.

    IT IS ``refold_gate`` ITSELF, asked for the design step's minimum as well:
    one wallet read, one comparison, the same page, the same reason codes and
    the same 402. That status is the reason this is not a plain boolean -- the
    caller is ``@idempotent()``, and a 200 refusal would be stored for the
    idempotency TTL and replayed to a customer who had topped up in another
    tab (``shared/wallet_guard.py::refold_gate``). The page names no amount,
    which is also decision D7b.
    """
    from shared.wallet_guard import (  # noqa: PLC0415
        live_start_usd, refold_gate,
    )

    return refold_gate(
        user_id, COFOLD_DEST, n_folds, back_url,
        extra_usd=live_start_usd(tool_slug, params or {}),
        tool_slug=tool_slug,
    )


def cofold_affordable(user_id: str, n_folds: int) -> bool:
    """Whether the balance still covers ``n_folds`` Boltz-2 cofolds.

    THE GATE AT THE SPAWN, and the campaign cannot do without it. Each fold's
    own ``place_run_hold`` admits any positive balance, because boltz2's start
    minimum is $0 by design -- it has no branch in ``live_start_usd``, so a
    standalone boltz2 fold is not refused. That is the hole
    ``blueprints/jobs.py::job_refold`` names and closes with ``refold_gate``
    before its spawn loop, and the automatic step needs the same check: the
    balance the hook meets is whatever the design run left, which can be a few
    cents. Five live-metered folds started on a few cents stop at $0 with no
    score, and the customer has paid for them.

    A refusal here is the state decision D2 describes -- designs delivered,
    scoring not funded -- and the campaign page says so with a top-up link.

    Not ``refold_gate`` itself: that renders a template and returns a
    response, and this runs from a completion hook that has no page to render.
    Same figure (``refold_start_usd``), same frozen-and-unreadable-wallet
    rule: a wallet that cannot be read is refused, as
    ``shared/wallet.py::wallet_preflight`` orders it.
    """
    from decimal import Decimal as _D  # noqa: PLC0415

    from shared.wallet import get_or_create_wallet  # noqa: PLC0415
    from shared.wallet_guard import refold_start_usd  # noqa: PLC0415

    wallet = get_or_create_wallet(user_id)
    if not wallet or bool(wallet.get("wallet_frozen")):
        return False
    need = refold_start_usd(COFOLD_DEST, n_folds)
    return _D(str(wallet.get("balance_usd") or 0)) >= need


def cofold_n_for(job) -> int:
    """How many designs of a finished job step 2 should fold: the number
    :data:`STAMP` carries, clamped to ``shared.refold.MAX_REFOLD_N``, or ``0``
    for a job that is not a campaign step."""
    from shared.refold import MAX_REFOLD_N  # noqa: PLC0415

    inputs = getattr(job, "inputs", None)
    if not isinstance(inputs, dict):
        return 0
    try:
        n = int(inputs.get(STAMP) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(n, MAX_REFOLD_N))
