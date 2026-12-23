"""Candidate serialization shared by per-job and campaign exports.

The per-job export routes (``/jobs/<id>/export.{csv,fasta,zip}``) and the new
campaign routes (``/campaigns/<id>/export.*``) produce the same three formats
over a list of candidate records — the only difference is that a campaign's
candidates come from many sub-jobs, so each carries a ``_source_job_id`` tag
(set by ``aggregate_campaign_candidates``) used to fetch its PDB and to
namespace it inside the ZIP. Keeping the serializers here means both paths stay
byte-for-byte identical and a bug is fixed once.

All three serializers take their leading columns, FASTA ids, and ZIP prefixes
from :func:`export_key`, so a row's identity is the same whichever format the
user downloads. That matters most once an export merges several tools over one
target: ``rank`` and ``pdb_key`` are no longer unique on their own there, since
every tool emits a rank 1 and a ``design_1.pdb``.

These are pure functions over candidate dicts; the ZIP builder takes a
``fetch_bytes(job_id, filename)`` callback so this module never imports the
Storage layer (and stays trivially testable).
"""

from __future__ import annotations

import base64
import csv
import io
import logging
import math
import re
import zipfile
from collections.abc import Mapping
from typing import Callable, Optional

from shared import metric_glossary as _metric_glossary
from shared import pdb_bfactors as _pdb_bfactors

logger = logging.getLogger(__name__)


def _dict_candidates(candidates) -> list:
    """The EXPORT-layer read of a candidate list: same length, same order,
    every row a plain dict. The mirror of ``shared.jobs.display_rows``, the
    RENDER layer's read of the SAME STORED ARRAY -- the export routes reach
    ``result["candidates"]`` / ``result["designs"]`` through
    ``shared.jobs.candidate_records``, while each tool's results template
    reads the key it stores under itself and wraps it in ``display_rows``
    (a Jinja global; see ``templates/tools/proteina_results.html`` and
    ``boltz2_results.html``). Two accessors over one array, so these two
    functions are the only place the page and the download can disagree
    about which rows exist.

    ``display_rows`` landed after this function, in the change that carried
    ``claude/zealous-hertz-98ca24``. This side was written first and to match
    it, so the two agree by neither shared code nor shared author -- they are
    separate bodies that return the same thing. Equal BY VALUE, not identity:
    this side converts a non-dict Mapping (below) where the render side keeps
    it, and a Mapping equals the dict of its items. That equality was once
    unrunnable here because only one side existed; both are now on one branch,
    and it is pinned by tests/test_malformed_candidate_row_render.py::
    test_the_export_and_render_accessors_agree_by_value.

    COERCES RATHER THAN FILTERING, and that is the whole fix. Every serializer
    here derives row identity from ``enumerate`` over this list --
    :func:`export_key` sets ``rank = i + 1`` -- so dropping a row renumbered
    every design after it and carried the FASTA ids and ZIP entry names with
    it. Once the page blanks such a row instead of 500ing, it shows N rows
    while the download had N-1 under different numbers, one click apart.

    A ``{}`` row needed no new skip in any of the three formats. Measured:

    * CSV -- a blank row under its own rank, later rows unmoved.
    * FASTA -- dropped by the existing ``if not seq`` (``{}`` carries no
      sequence), and :func:`candidates_to_fasta` numbers from the full list,
      so the next record keeps its own rank. Same path a backbone with no
      sequence already takes; :func:`export_key`'s docstring documents it.
    * ZIP -- dropped by the existing ``if data is None`` (no inline b64, and
      a falsy ``pdb_key`` blocks the Storage fetch), later entries named from
      their own keys.

    So a malformed row is a BLANK CSV ROW and an OMISSION from the FASTA and
    the ZIP, both with the index preserved. The CSV is the tabular mirror of
    the page and the page still shows the row; the other two carry a sequence
    and a structure, which that row does not have. Pinned by
    tests/test_export_shapes.py::TestMalformedCandidateRow.

    The PREDICATE ``Mapping`` and the list/tuple guard are ``display_rows``'s,
    because the point of this function is to agree with it about WHICH ROWS
    EXIST. The guard is load-bearing under a coercion that the old filter did
    not need: a candidates array that is a dict or a string would otherwise
    become one blank row per key or per character, where filtering returned
    ``[]``.

    A Mapping that is not a ``dict`` is CONVERTED rather than passed through,
    which the render side has no reason to do: three readers downstream of
    this one narrow the type again -- ``shared.score_legends.is_fabricated``
    and both probes in :func:`_metric_columns` gate on
    ``isinstance(..., dict)``. Passed through, such a row reached the CSV
    with its ``provenance`` column dropped, so a smoke stub's invented ipTM
    exported unmarked -- failing OPEN exactly where the old filter failed
    closed. A plain dict is returned as it is, so the only path that copies
    is one nothing produces today.

    Not imported from ``shared.jobs``: that module pulls Supabase in through
    ``shared.credits`` at import time and this one is deliberately free of it
    (see the module docstring), so two duplicated lines are the cheaper edge.

    Hardening, not a live failure: no in-repo producer writes a non-Mapping
    candidate row today.
    """
    if not isinstance(candidates, (list, tuple)):
        return []
    return [
        c if isinstance(c, dict) else dict(c) if isinstance(c, Mapping) else {}
        for c in candidates
    ]


def _decode_b64(encoded) -> Optional[bytes]:
    if not encoded:
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except Exception:
        return None


def _safe_arcname(name: str, prefix: str = "") -> str:
    """A ZIP entry name with any traversal (``..``, absolute, backslash)
    stripped, legit sub-directories preserved, optionally namespaced, and
    bounded to a length a ZIP header can actually store.

    Only ``name`` is cleaned here. ``prefix`` is trusted and must already be
    built from :func:`_safe_component` segments — see :func:`candidates_to_zip`,
    the only caller that passes one.
    """
    cleaned = (name or "").replace("\\", "/").lstrip("/")
    parts = [p for p in cleaned.split("/") if p not in ("", ".", "..")]
    safe = "/".join(parts) or "candidate.pdb"
    arc = f"{prefix}{safe}" if prefix else safe
    # A ZIP header stores the entry-name length in two bytes, so zipfile
    # raises struct.error above 65535 of them and the caller loses the WHOLE
    # archive rather than the one entry -- the same blast radius export_key's
    # type coercion closes, except nothing upstream bounds a LENGTH: a
    # container that wrote a list of every design coerces to a legal string
    # hundreds of kB long. Truncation can make two entries collide, which
    # zipfile allows with a UserWarning; losing the archive it does not.
    #
    # The rstrip is not cosmetic: a cut landing on a "/" ends the name in
    # one, and zipfile sets the directory bit on any such name, so that
    # entry extracts as an empty FOLDER and the design's bytes are dropped
    # with no error at all. One character of the key decides it.
    #
    # tests/test_export_shapes.py::TestNonStringPdbKey pins all three -- the
    # archive's survival, both edges of the bound, and the slash, in order:
    # tests/test_export_shapes.py::test_an_oversized_key_does_not_take_the_whole_zip
    # tests/test_export_shapes.py::test_the_bound_is_the_zip_limit_not_a_shorter_one
    # tests/test_export_shapes.py::test_a_cut_landing_on_a_separator_is_still_a_file
    encoded = arc.encode("utf-8")
    if len(encoded) > 65535:
        arc = encoded[:65535].decode("utf-8", "ignore").rstrip("/")
    return arc


def _safe_component(value, fallback: str = "unknown") -> str:
    """One ZIP path segment, with separators and traversal removed.

    A namespace prefix is interpolated into the arcname rather than passed
    through :func:`_safe_arcname`'s cleaner, so anything that reaches a prefix
    has to be made safe here. Today's inputs cannot contain a separator (a tool
    slug comes from the adapter registry and a job id is a uuid), so this is
    defence in depth rather than a fix: the traversal guard belongs with the
    function whose job is traversal safety, not with the caller that happens to
    supply clean values.
    """
    text = str(value or "").replace("\\", "/")
    segment = "".join(p for p in text.split("/") if p not in ("", ".", ".."))
    return segment or fallback


# Provenance the aggregator stamps onto every merged candidate, mapped to the
# column name it exports under. Ordered: these lead the CSV, ahead of pdb_key.
# A key absent from every candidate (a single-job export has no source job; a
# single-campaign export has no tool column) is omitted rather than exported
# blank, so each surface's CSV carries exactly the provenance it actually has.
_PROVENANCE_COLUMNS = (
    ("tool", "_source_tool"),
    ("campaign_id", "_source_campaign_id"),
    ("source_job", "_source_job_id"),
    ("source_chunk", "_source_chunk"),
)


def export_key(cand: dict, i: int) -> dict:
    """The provenance block for one exported row, at global index ``i``.

    ``rank`` is the row's 1-based index in the CANDIDATE LIST handed to the
    serializer. For the CSV that is also its position in the file. For the FASTA
    it is not: :func:`candidates_to_fasta` skips rows carrying no sequence but
    still numbers from the full list, so a target whose best design is a
    backbone with no sequence produces a file whose first record is ``rank2``.
    The numbers are monotonic and unique either way, which is what the ids need
    them for; they are not a count of the file's own records.

    It is NOT a cross-surface identifier. This docstring used to claim it
    "matches the on-screen order of the merged table", which holds only while
    the page is uncapped: the target page ranks with
    :data:`shared.ranking.DEFAULT_LIMIT` and these files rank the whole set, so
    a row the page numbers 298 can be rank 377 here whenever
    :func:`shared.ranking.select_under_cap`'s per-tool floor reserved it from
    beyond the cap, which is the very case the floor exists for. ``source_job``
    plus ``pdb_key`` identify a design across both surfaces; the rank does not.

    The tool's own rank is demoted to
    ``source_rank``: across a merged export those collide (every tool emits a
    rank 1), so using it as the export rank made the CSV look shuffled and made
    "row 7" ambiguous. ``pdb_key`` collides the same way (every tool emits
    ``design_1.pdb``), which is why the source job and chunk travel beside it.

    All three serializers derive from this one function so the CSV, the FASTA
    ids, and the ZIP entry names cannot disagree about where a row came from.
    """
    key: dict = {"rank": i + 1}
    for column, source in _PROVENANCE_COLUMNS:
        value = cand.get(source)
        if value is not None:
            key[column] = value
    raw_pdb_key = cand.get("pdb_key", "")
    # Whatever the tool container wrote into ``job.result``, and not every
    # container's source lives in this repo, so its TYPE is not ours to
    # guarantee. Coerced HERE, at the definition, because a non-string
    # aborts the WHOLE file rather than one row -- ``_basename`` (FASTA
    # ids) and ``_safe_arcname`` (ZIP entry names) both call ``.replace``
    # on it, and each serializer builds one document out of every row, so
    # one bad key takes every other design in the export with it. Only the
    # CSV survived, because ``csv`` stringifies what it writes. Same defect
    # and same fix as the ``pdb_key`` set in
    # templates/components/candidate_table.html and the basename in
    # ``shared.job_recovery._candidate_from_partial``.
    #
    # Falsy stays falsy rather than a blanket ``str()``: ``str(0)`` is the
    # truthy ``"0"``, a legal filename, and ``str(None)`` would name a file
    # "None" -- where a falsy key is what selects the rank fallback,
    # ``candidate_{i + 1}`` for the FASTA id and ``candidate_{i + 1}.pdb``
    # for the ZIP entry.
    #
    # ``_basename`` and ``_safe_arcname`` carry no coercion of their own:
    # every value either one receives is this line's output (they have one
    # caller each, both in this module), so their ``str`` annotations hold
    # once this one does. Pinned by
    # tests/test_export_shapes.py::TestNonStringPdbKey.
    #
    # The TYPE is settled here. The LENGTH is not, and coercing one without
    # the other leaves the blast radius where it was: a container that wrote
    # a LIST coerces to a legal string long enough to overflow a ZIP header,
    # which aborts the whole archive exactly as the AttributeError did.
    # ``_safe_arcname`` bounds it there. ``_basename`` needs no equivalent --
    # a long FASTA id is a long header line, not a crash, and its
    # ``"_".join(tail.split())`` already neutralises the whitespace that
    # would otherwise forge a second record.
    key["pdb_key"] = str(raw_pdb_key) if raw_pdb_key else ""
    key["source_rank"] = cand.get("rank", i + 1)
    # Whether these numbers were measured at all. The smoke tier fabricates
    # deterministic scores when no model output exists, and stripping the
    # stored verdict field took the only marker saying so out of every CSV --
    # so the file handed over invented values with nothing to distinguish
    # them, while the page beside it said "scores fabricated". PER ROW, and
    # omitted entirely when nothing in the file is a stub, matching how every
    # other column here behaves.
    from shared.score_legends import is_fabricated  # noqa: PLC0415

    if is_fabricated(cand):
        key["provenance"] = "stub (smoke)"
    return key


def _export_keys(cands: list) -> tuple[list[dict], list[str]]:
    """Per-row provenance plus the leading column names actually present."""
    keys = [export_key(c, i) for i, c in enumerate(cands)]
    leading = ["rank"]
    for column, _ in _PROVENANCE_COLUMNS:
        if any(column in k for k in keys):
            leading.append(column)
    leading += ["pdb_key", "source_rank"]
    if any("provenance" in k for k in keys):
        leading.append("provenance")
    return keys, leading


def _basename(pdb_key: str, fallback: str) -> str:
    """Last path segment of a pdb_key. Keys arrive as ``designs/design_0.pdb``
    for most tools; a ``/`` inside a FASTA id terminates parsing in several
    downstream tools, so the prefix is stripped rather than escaped."""
    tail = (pdb_key or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    # Whitespace ends a FASTA id and turns the rest into a free-text
    # description, which would silently truncate the provenance we just added.
    return "_".join(tail.split()) or fallback


# Root-level keys that are never metrics: identity, provenance, bulk payloads.
# Everything else scalar at the root IS exported (see _metric_columns).
# The verdict a pipeline stamped, which is NOT a metric and is no longer true
# of anything. Excluded from BOTH loops in _metric_columns -- a CSV is the one
# copy of a result that leaves this site, and shipping "below threshold" beside
# the measurements would hand a customer a file contradicting the page they
# downloaded it from, on candidates whose bar has since moved.
#
# UNCONDITIONALLY. A first attempt kept the whole column whenever ANY row in
# the file was a smoke stub, so one fabricated design re-opened it for every
# real row beside it and shipped their stale verdict after all -- reachable in
# a cross-job export that happens to include a smoke sub-job. The fabrication
# marker travels as its own per-row provenance column instead (see
# ``export_key``), which is a column the stale word has no way into.
#
# ``passed`` is listed with it. No pipeline in either repo writes one today and
# the helpers that honoured it are gone; the entry is here so a pipeline that
# starts writing one cannot quietly reopen the door. It was dropped from this
# set once, silently, which is the reason for this paragraph.
_STALE_VERDICT_KEYS = frozenset({"filter_status", "passed"})


# Keys no pipeline has a SOURCE for. A column header is a claim that the number
# exists, and these carry that claim while being empty in every row.
#
# ``cluster_id`` is proteina's. It was dropped from the rendered column set on
# 2026-09-10 once it was measured null on 17,024 of 17,024 candidates (four
# length-sweep driver runs, not compute_campaigns rows) with no
# code anywhere that originates a value (see the note on
# ``_SCORE_COLUMNS["cluster_id"]`` in tools/proteina/run_pipeline.py). Removing
# it from the page did NOT remove it from the file: this function derives its
# header from the STORED payload's ``scores`` keys, not from
# ``shared.result_columns``, so /jobs/<id> export.csv, the campaign export and
# the target export all kept emitting an empty column the page had stopped
# showing -- one click apart, contradicting each other. Found by review, not by
# a test; `tests/test_proteina_promises_no_clustering.py` now pins it.
#
# THE FIX HAS TO LIVE HERE rather than in the pipeline. This header is built
# from what is STORED, and stored rows are expected to carry ``"cluster_id":
# null`` inside ``result`` (run_pipeline.py writes the key,
# webhooks/modal.py::_sanitize_candidate copies it through) -- expected, not
# observed: the production jobs table has not been read from here.
#
# Scoped by NAME, across every tool, because no RENDERED column list declares
# ``cluster_id`` -- ``shared/result_columns.py`` and all 14
# ``{% set columns %}`` template lines are clean. Two OFFLINE operator exports
# still declare it and are deliberately untouched:
# ``tools/proteina/export_campaign.py``'s SCORE_COLUMNS and
# ``shard_driver.py``'s MANIFEST_COLUMNS.
_UNSOURCED_METRIC_KEYS = frozenset({"cluster_id"})


_NON_METRIC_ROOT_KEYS = frozenset({
    "pdb_key", "counter_pdb_key", "pdb_download_key", "counter_pdb_download_key",
    "design_id", "name", "rank", "scores",
    "sequence", "binder_sequence", "designed_sequence",
    "pdb_content_b64", "pdb_content", "cif_content_b64",
})


def _metric_columns(cands: list, leading: list[str]) -> list[str]:
    """Metric column names, in first-seen order.

    Reads ``scores`` AND the record root. The designs-shape pipelines (boltz2,
    af2, colabfold, esmfold, iggm, opendde) put every metric at the root and
    have no ``scores`` dict at all — their results templates reshape inline, so
    the screen looked fine while a scores-only export produced a file with the
    row count right and every metric missing.

    Root names are the pipeline's own (``iptm``, not ``ipTM``); mapping those
    onto canonical display names is a per-tool concern and belongs with the
    cross-tool aliasing work, not here. Exporting the real numbers under their
    real names beats exporting nothing.
    """
    # Suppress an unsourced key only WHILE it is unsourced. Keyed on the name
    # alone, a cluster_id that someone finally wires up would be deleted from
    # the file -- header and value -- with nothing failing; review caught that
    # a name-only filter drops a real 7 as readily as a null. Checking the rows
    # means the column comes back by itself the moment it means something.
    #
    # The test is ``_is_metric_value``, NOT ``is not None``, and that is the
    # second fix here: a list / dict / over-long string is not None, so one such
    # row re-opened the header while the writer below refused to print it --
    # an empty column for every row, which is the exact defect this suppression
    # exists to remove. Whatever cannot be printed cannot count as a source.
    def _is_printable_value(v: object) -> bool:
        # A source is a value the writer would actually PRINT.
        # ``_is_metric_value`` says yes to None (a null prints as an
        # empty cell), so calling it alone made every null count as a
        # source and suppressed nothing at all.
        return v is not None and _is_metric_value(v)

    def _scores_of(cand: object) -> dict:
        # ``scores`` is container-authored, and the loops below only ITERATE
        # it, so calling ``.get`` here introduced an AttributeError on a
        # non-dict that the function did not raise before. (It raised other
        # things -- measured on the pre-change code, a str or list `scores`
        # gives ValueError and an int gives TypeError -- so this restores the
        # previous behaviour exactly, it does not make non-dicts safe.)
        raw = cand.get("scores") if isinstance(cand, dict) else None
        return raw if isinstance(raw, dict) else {}

    unsourced = {
        k for k in _UNSOURCED_METRIC_KEYS
        if not any(_is_printable_value(_scores_of(c).get(k))
                   or (isinstance(c, dict) and _is_printable_value(c.get(k)))
                   for c in cands)
    }
    out: list[str] = []
    for cand in cands:
        for k in (cand.get("scores") or {}):
            if (k not in out and k not in leading
                    and k not in _STALE_VERDICT_KEYS
                    and k not in unsourced):
                out.append(k)
    for cand in cands:
        for k, v in cand.items():
            if k in _STALE_VERDICT_KEYS or k in unsourced:
                continue
            if k in out or k in leading or k in _NON_METRIC_ROOT_KEYS:
                continue
            if k.startswith("_"):          # provenance tags
                continue
            if not _is_metric_value(v):
                continue
            out.append(k)
    return out


# No metric is a long string. The cap is insurance against a pipeline putting a
# bulk payload (structure text, a base64 blob) under a key not in the denylist:
# without it one such key would inline megabytes into every CSV row.
_MAX_METRIC_STR = 512


def _is_metric_value(v) -> bool:
    """Scalar, and small enough to belong in a spreadsheet cell."""
    if v is None or isinstance(v, (int, float, bool)):
        return True
    if isinstance(v, str):
        return len(v) <= _MAX_METRIC_STR
    return False                           # lists/dicts (per-residue contacts)


def _candidate_sequence(cand: dict) -> str:
    """The designed sequence a row stores: ``sequence``, else
    ``binder_sequence``, else ``scores["sequence"]``, else ``""``. Read by the
    CSV and the FASTA."""
    scores = cand.get("scores")
    seq = (cand.get("sequence") or cand.get("binder_sequence")
           or (scores.get("sequence") if isinstance(scores, dict) else None)
           or "")
    return seq if isinstance(seq, str) else ""


# One column per chain, named by its chain id: "sequence_chainB".
_SEQ_CHAIN_PREFIX = "sequence_chain"
# Why a row has no chain columns. One of five strings; see _add_chain_columns.
_SEQ_NOTE = "sequence_note"
# The two SEQUENCE developability terms, computed for the DESIGNED chain only
# and only when the caller names the target chain (see
# :func:`target_chain_for_export`). Upstream RFD4's own ``developability``
# criterion thresholds four quantities; the other two (``sap_score``,
# ``hydrophobic_exposure_sasa``) are Rosetta-side and deliberately out --
# docs/scoping/RFD4-PROTEINA-SCOPE-2026-10-30.md:997 records that split and the
# reason. Not pass/fail columns: neither name appears in
# shared/score_legends.py::GATE_COLUMNS, so no verdict is derived from them
# (tests/test_rfd4_results_and_exports.py,
# ``test_the_developability_columns_are_not_a_pass_fail_bar``).
_DEV_COLUMNS = ("gravy", "instability_index")


def _is_reserved_seq_name(name: str) -> bool:
    """A column name :func:`sequence_columns` owns, so no metric may use it.

    Covers :data:`_DEV_COLUMNS` for the reason :func:`candidate_table`'s own
    comment gives for the chain names: a ``scores`` key of the same name would
    otherwise be written into the row by ``row.update(scores)`` and printed in
    the column this module computes. Nothing under ``tools/`` emits either name
    today (no match for "gravy" or "instability" anywhere in the package), so
    this guards a shape rather than an observed run, and the cost of the guard
    is that a pipeline that starts scoring one loses the column instead of
    corrupting this one."""
    return (name == _SEQ_NOTE or name.startswith(_SEQ_CHAIN_PREFIX)
            or name in _DEV_COLUMNS)


# Tools whose ``target_chain`` names exactly one chain of the DELIVERED
# structure. See :func:`target_chain_for_export` for why this is not every tool
# that has the field.
_TARGET_CHAIN_TOOLS = frozenset({"rfd4"})


def target_chain_for_export(
    tool: Optional[str], result, inputs,
) -> Optional[str]:
    """The chain an export may treat as the UPLOADED TARGET, or ``None``.

    Only the designed chain gets the :data:`_DEV_COLUMNS` pair, so an export
    has to be told which chain is not it. ``target_chain`` is a form field on
    most PDB tools, and reading it for all of them would be wrong: it accepts
    SEVERAL chains on tools whose adapter does not refuse a multi-chain request
    (``tools/base.py::parse_target_chains``), and iggm's delivered PDB can carry
    a relabelled antigen chain, which is why ``epitope_contacts`` matches that
    chain on LENGTH instead (``relabel_colliding_antigen`` in
    ``tools/iggm/run_pipeline.py``; the same caveat is recorded in
    :func:`_add_chain_columns`). So this is an allow-list of one.

    For rfd4 the key is a single concrete chain id of the delivered structure
    or the run has no result at all: the adapter refuses a multi-chain request
    and defaults a blank field to ``"A"``, so it stores exactly one id
    (``tools/rfd4/__init__.py:148-158``, ``:189``; :148 is
    ``parse_target_chains(form.get("target_chain") or "A")``, so the
    "Target chain is required" refusal at :149-150 fires only on a field that
    parses to nothing, such as separators alone), and
    ``run_pipeline.py::resolve_target_chain`` (:643) either
    returns exactly that chain or ``_fail``s the run (:657-674). The pipeline
    copies it to the result root (``run_pipeline.py:1286-1303``); a recovered,
    wallet-stopped or cancel-kept result keeps no root key of the tool's own
    (``shared/job_recovery.py:480-484``, ``shared/jobs.py:2093-2100``,
    ``:2299-2303``), hence the inputs fallback -- the same two sources, in the
    same order, as ``templates/tools/rfd4_results.html``.

    THE AUTHOR CHAIN ID, NOT THE LABEL ASYM ID. The result root carries both
    (``target_chain`` = author, ``target_asym_id`` = label,
    ``run_pipeline.py:1294-1296``) and the contig handed upstream is built from
    the LABEL one (``build_contig``, ``:922-924``), so the two are easy to
    confuse; but Biopython's ``MMCIFParser`` keys chains by ``auth_asym_id``,
    so the author id is what :func:`structure_chain_sequences` reads back off
    the delivered file and therefore the only one the comparisons in
    :func:`_add_chain_columns` and :func:`_chain_records` can match.
    ``tests/test_rfd4_results_and_exports.py``,
    ``test_the_matching_key_is_the_author_chain_id_not_the_label_asym_id``
    measures this on a probe CIF whose two ids differ; in an unmodified rfd4
    design they agree, which is why no other test here can tell them apart.
    """
    if tool not in _TARGET_CHAIN_TOOLS:
        return None
    for src in (result, inputs):
        value = src.get("target_chain") if isinstance(src, Mapping) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _sequence_developability(seq: str) -> Optional[tuple[float, float]]:
    """``(gravy, instability_index)`` for one chain, or ``None``.

    Biopython's ``ProteinAnalysis`` rather than a ported formula: it is already
    this module's structure parser (:func:`structure_chain_sequences`), and
    both quantities are table lookups whose tables it ships -- Kyte-Doolittle
    for GRAVY, Guruprasad's dipeptide weights for the instability index.

    ``None`` when it raises, which it does on a residue letter outside the
    twenty (``KeyError``) and on an empty sequence (``ZeroDivisionError``);
    both probed at biopython 1.87. A caller gets no cells rather than a
    partial pair, so a row never carries one of the two.
    """
    from Bio.SeqUtils.ProtParam import ProteinAnalysis  # noqa: PLC0415

    try:
        analysis = ProteinAnalysis(seq)
        return round(analysis.gravy(), 3), round(analysis.instability_index(), 2)
    except Exception as exc:  # noqa: BLE001 -- see docstring
        # The type only: the message can quote the sequence.
        logger.warning("developability not computed: %s", type(exc).__name__)
        return None
# Once this many structures have been read, the remaining rows that would need
# one get a note instead of a read -- counted in reads, not rows. The web tier
# kills a request at gunicorn's ``timeout`` (120s by default) under sync
# workers, taking the worker down with it -- see gunicorn.conf.py. Chosen, not
# computed: per-download latency is unmeasured here. Above the two form caps
# that sit below it -- boltzgen's ``budget`` 50 and iggm's ``num_samples`` 100
# -- so for those two it is unreachable. Forms that DO admit more rows than
# this, each in its tools/<pkg>/__init__.py: bindcraft 500, pxdesign /
# rfdiffusion 1000, rfantibody 1000 backbones at five candidates each
# (tools/rfantibody/meta.py), and esmfold's 500-record batch. A campaign or a
# target merges many runs, so it can pass it with any tool.
_MAX_STRUCTURE_READS = 200
# Concurrent structure downloads per export request (:func:`_read_chains`).
_STRUCTURE_READ_THREADS = 16
# A row's chains, once read, kept on the row itself as
# ``[[chain_id, sequence], ...]`` in extractor order, so an export reads no
# structure for it and spends none of ``_MAX_STRUCTURE_READS`` on it. Written
# when a job finishes (``shared.jobs._slim_result_for_persist``) and by
# scripts/backfill_chain_sequences.py. A list of pairs, not a ``{chain: seq}``
# object: tool_jobs.result is jsonb (supabase/migrations/0005_tool_jobs.sql),
# and jsonb reorders object keys by length then bytes.
STORED_CHAINS = "chain_sequences"
# Characters of chain sequence :func:`store_chain_sequences` adds to one
# result before it stops; rows past it keep reading their structure at export
# time. Chosen, not measured: _slim_result_for_persist's docstring records a
# multi-MB result failing its write, at a size nobody wrote down. A 116-residue
# target plus a ~125-residue heavy chain is ~250 characters a row, so this is
# ~8,000 such rows.
_MAX_STORED_CHAIN_CHARS = 2_000_000


def stored_chains(cand) -> Optional[list[tuple[str, str]]]:
    """The row's :data:`STORED_CHAINS` as ``[(chain_id, sequence), ...]``,
    or ``None`` when it has none or the value is not a list of string
    pairs."""
    value = cand.get(STORED_CHAINS) if isinstance(cand, Mapping) else None
    if not isinstance(value, list) or not all(
            isinstance(p, list) and len(p) == 2
            and all(isinstance(x, str) for x in p) for p in value):
        return None
    return [(c, s) for c, s in value]


def store_chain_sequences(
    candidates, *, fetch_bytes=None, default_job_id=None,
) -> tuple[list, int]:
    """``(rows, filled)``: a copy of ``candidates`` in which each dict row
    that stores no sequence and no :data:`STORED_CHAINS` gets them, read from
    its structure the way the exports read it (:func:`_structure_bytes`,
    :func:`structure_chain_sequences`). Without ``fetch_bytes`` only inline
    ``pdb_content_b64`` is read. A row whose bytes are missing or do not
    parse is left as it was; one that parses to no chain stores ``[]``.
    Stops adding once :data:`_MAX_STORED_CHAIN_CHARS` would be passed. Rows
    that change are new dicts; ``candidates`` is not mutated."""
    rows = list(candidates)
    todo = []
    for i, cand in enumerate(rows):
        if (not isinstance(cand, dict) or _candidate_sequence(cand)
                or stored_chains(cand) is not None):
            continue
        key = export_key(cand, i)
        if _would_read(cand, key, default_job_id):
            todo.append((i, cand, key))
    results = _read_chains([(c, k) for _i, c, k in todo],
                           fetch_bytes, default_job_id)
    spent = filled = 0
    for (i, cand, _key), (had_data, chains) in zip(todo, results):
        if not had_data or chains is None:
            continue
        spent += sum(len(c) + len(s) for c, s in chains)
        if spent > _MAX_STORED_CHAIN_CHARS:
            break
        rows[i] = {**cand, STORED_CHAINS: [[c, s] for c, s in chains]}
        filled += 1
    return rows, filled


def _would_read(cand: dict, key: dict, default_job_id) -> bool:
    """Whether :func:`_structure_bytes` would read anything for this row:
    inline content, or a ``pdb_key`` and a job id to fetch it from."""
    return bool(cand.get("pdb_content_b64") or (
        (key.get("source_job") or default_job_id) and key["pdb_key"]))


def _read_chains(pairs, fetch_bytes, default_job_id) -> list:
    """``[(data_was_read, chains), ...]`` for each ``(cand, key)``, in order:
    :func:`_structure_bytes` then :func:`structure_chain_sequences`, run on a
    thread pool so the reads are not one sequential download each. Each
    worker returns only the chains, so the bytes are not all held at once."""
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    def one(pair):
        data = _structure_bytes(pair[0], pair[1], fetch_bytes, default_job_id)
        return bool(data), (structure_chain_sequences(data) if data else [])

    if not pairs:
        return []
    with ThreadPoolExecutor(max_workers=_STRUCTURE_READ_THREADS) as pool:
        return list(pool.map(one, pairs))


def _add_chain_columns(
    cands, keys, rows, fetch_bytes, default_job_id, target_chain=None,
) -> None:
    """Write each row's per-chain sequence columns, in place.

    Every chain :func:`structure_chain_sequences` returns, which is the whole
    complex less whatever that extractor skips: the designed chain or chains
    plus the target they were designed against. It keeps a chain only when
    the sequence it reads has two or more distinct residue letters, so a
    poly-GLY placeholder backbone is no column here -- and no record in the
    FASTA either, both calling the same extractor
    (tests/test_export_page_parity.py,
    ``test_structure_chain_sequences_skips_placeholder_chains``). Nothing in a
    stored ROW says which is which -- a boltzgen / proteina / rfantibody row
    carries ``rank``, ``scores``, sometimes a ``name``, and no chain id at all
    (their ``tools/<pkg>/example/result.json``), and iggm's ``antigen_chain``
    is the id of the antigen chain in the delivered PDB, which is not
    necessarily the one the form supplied
    (``relabel_colliding_antigen`` in ``tools/iggm/run_pipeline.py``):
    ``epitope_contacts`` in ``tools/iggm/run_pipeline.py`` works around that
    by matching the antigen on LENGTH (``tests/test_iggm_smoke.py``,
    ``test_epitope_contacts_identifies_antigen_by_length``). So does
    :func:`candidates_to_fasta`, which writes a record per chain for the same
    reason.

    ``target_chain`` IS THAT STATEMENT, AND IT COMES FROM THE RUN, NOT THE ROW
    -- the sentence above is unchanged, and this is the whole reason the
    argument exists rather than a per-row read. Given it, every chain whose
    stripped id differs from it is a designed chain, and when there is exactly
    one such chain its sequence gets the :data:`_DEV_COLUMNS` pair. Exactly
    one, because the pair describes A chain: a row with two designed chains
    would need a column each, widening every tool's CSV, and this argument is
    what avoids that. No document in this repository records that decision --
    it came through the session that commissioned this change, so this
    sentence is the reason for the shape, not a cite for it. The caller
    resolves it through :func:`target_chain_for_export`, which is an
    allow-list of one tool; omitted, the loop writes neither column
    (``if not target_chain: continue``, below), which
    tests/test_rfd4_results_and_exports.py,
    ``test_no_target_chain_means_no_developability_columns`` asserts for an
    rfd4 CSV -- absence of the two columns, not byte-identity with the
    pre-change file, which no test here compares against.

    A LENGTH RULE WOULD NOT DO INSTEAD. In the committed rung-4 rfd4 run
    (docs/scoping/rung4-probe/gpu_result_20261103T114437.json) design 4's
    binder is 116 residues against a 115-residue target, so the longest chain
    is the binder in one of the eight and the target in the other seven
    (tests/test_rfd4_results_and_exports.py,
    ``test_the_designed_chain_is_not_the_longest_chain``).

    An earlier draft dropped a chain whose sequence repeated verbatim in
    every row, on the theory that only the target does that. It also drops a
    designed chain that a run happened not to vary -- an antibody run whose
    light chain came out identical across designs -- with no column and no
    blank cell to show it, while the FASTA for that job still carries it. A
    redundant target column costs a reader nothing; a missing designed chain
    is the bug this function exists to fix, so no chain the extractor returns
    is dropped here and the two downloads carry the same chains, read under
    the same condition
    (tests/test_export_page_parity.py,
    ``test_the_csv_and_the_fasta_carry_the_same_chains``). Not the same NAMES
    in every case: :func:`candidates_to_fasta` suffixes ``_chain<ID>`` with
    the id unstripped, so a blank chain id reads ``_chain `` there and
    ``sequence_chain`` here.

    A row that stores :data:`STORED_CHAINS` takes its columns from them and
    reads nothing; an empty list there gets "no sequence in structure".
    Otherwise it reads a row's structure only when the row stores no
    sequence field -- the same condition, and the same :func:`_structure_bytes` call, as the
    FASTA's structure fallback in :func:`candidates_to_fasta`, so a job's CSV
    download costs no more storage reads than its FASTA download.
    tests/test_export_page_parity.py
    (``test_the_csv_reads_no_more_structures_than_the_fasta``).

    A row left with no chain columns gets a ``sequence_note`` instead of a
    row of blank cells. The FASTA can drop such a record and leave a visible
    gap; a CSV row is the design itself and cannot be dropped, so blank cells
    would read as a design that has no sequence. Five outcomes, five notes,
    because any one string is false for the other four, and every branch that
    leaves a row without chain columns writes one, so such a row carries a
    reason rather than silent blanks (tests in tests/test_export_page_parity.py
    named after each):

    * "not read: ..." -- the row is past ``_MAX_STRUCTURE_READS``, so this
      function never looked at its structure. The only one of the five that
      says nothing about the structure itself, which may be perfectly readable
      (``test_a_job_past_the_cap_reads_up_to_it_and_notes_the_rest``).
    * "structure unavailable" -- no bytes to read. A storage miss or a
      zero-length object, both ``StorageError`` (``shared/storage.py``),
      caught in ``blueprints/jobs.py``'s ``_storage_fetcher``, which returns
      ``None``. Also a row with a ``pdb_key`` but no job id to fetch it
      from, where :func:`_structure_bytes` does not try at all, which is why
      that case is decided before the cap rather than out of it; both routes
      here pass ``default_job_id``, so that is a future caller's case
      (``test_an_unreadable_structure_says_so_instead_of_leaving_blank_cells``).
    * "structure did not parse" -- bytes read, extractor returned ``None``:
      Biopython raised or found no model in them
      (``test_a_structure_that_does_not_parse_says_so_in_the_csv``).
    * "no sequence in structure" -- bytes parsed, extractor returned ``[]``:
      a structure holding no protein sequence it will take, placeholder
      chains, or a nucleic-only model, whose residues map to no letter.
      Nothing in this repo shows one of these tools emitting such a file, so
      this branch is written for a shape the extractor can return, not for
      an observed run
      (``test_a_structure_with_no_readable_chain_says_that_instead``).
    * "no structure stored" -- the row references no structure at all, so
      there was nothing to read: no ``pdb_key`` and no ``pdb_content_b64``.
      Reachable in a job where only some rows carry one, and the rows that
      do supply the chain columns the rest would otherwise sit blank in
      (``test_a_row_with_no_structure_at_all_says_so_too``). Costs no read,
      so it is settled before the cap and spends none of its budget
      (``test_the_read_cap_counts_reads_and_not_rows``).

    Modelled on the ``provenance`` column in :func:`export_key`: per row, and
    absent from the file entirely when no row needs it.

    ponytail: a row with no stored chains is downloaded on every export --
    capped at ``_MAX_STRUCTURE_READS`` reads, ``_STRUCTURE_READ_THREADS`` at
    a time, in :func:`_read_chains`, which the FASTA shares. Such rows are
    ones whose job finished with no inline structure or before chains were
    stored, whose structure did not parse, or that fell past
    ``_MAX_STORED_CHAIN_CHARS`` (:func:`store_chain_sequences`);
    scripts/backfill_chain_sequences.py fills the first two.
    """
    to_read, settled = [], []
    for cand, key, row in zip(cands, keys, rows):
        if row.get("sequence"):
            continue
        stored = stored_chains(cand)
        if stored is not None:
            settled.append((row, (True, stored)))
            continue
        # Rows :func:`_structure_bytes` would not read anything for are settled
        # before the budget, not out of it: counting those as reads let a
        # job's structureless rows exhaust the budget and report rows that DO
        # have a readable structure as unread
        # (test_the_read_cap_counts_reads_and_not_rows). Inline content that
        # is present but will not decode passes here and spends a slot on a
        # call that then makes no request; its note, "structure unavailable",
        # is true either way.
        # No fetcher: the stored chains above are the only source, and the
        # three notes this skips are each decided only on the read path.
        if fetch_bytes is None:
            continue
        if not _would_read(cand, key, default_job_id):
            row[_SEQ_NOTE] = ("structure unavailable" if key["pdb_key"]
                              else "no structure stored")
            continue
        if len(to_read) >= _MAX_STRUCTURE_READS:
            row[_SEQ_NOTE] = (
                f"not read: this export reads at most "
                f"{_MAX_STRUCTURE_READS} structures")
            continue
        to_read.append((cand, key, row))
    results = _read_chains([(c, k) for c, k, _ in to_read],
                           fetch_bytes, default_job_id)
    settled += [(row, res) for (_c, _k, row), res in zip(to_read, results)]
    for row, (had_data, chains) in settled:
        if not chains:
            row[_SEQ_NOTE] = ("structure unavailable" if not had_data
                              else "structure did not parse" if chains is None
                              else "no sequence in structure")
            continue
        for cid, seq in chains:
            # Stripped: a PDB that leaves the chain column blank parses as
            # the chain id " ", which would name a column "sequence_chain "
            # with a trailing space (tests/test_export_page_parity.py,
            # test_a_blank_chain_id_does_not_put_a_space_in_the_column_name).
            # ponytail: one blank-ish id per structure. Two of them -- " " and
            # "" out of the same file -- would name one column and the second
            # would overwrite the first, dropping a chain the FASTA still
            # carries, since it does not strip. No structure in this repo
            # yields a blank-ish id at all (probed over static/ and tests/),
            # and PDB's chain column is one character wide, so "" needs a
            # mmCIF this repo has no example of. If one turns up, the fix is a
            # collision check here, not a second naming rule.
            row[f"{_SEQ_CHAIN_PREFIX}{cid.strip()}"] = seq
        if not target_chain:
            continue
        # The same present test :func:`_chain_records` uses, and the docstring
        # there claimed the skip below already was. It is not: with the named
        # chain absent, a file reading back as exactly one chain leaves one
        # "designed" chain and gets the pair, so a relabelled target delivered
        # alone would print the operator's own target under the design's name
        # (tests/test_rfd4_results_and_exports.py,
        # test_a_lone_relabelled_target_is_not_scored_as_the_design).
        if not any(cid.strip() == target_chain for cid, _ in chains):
            continue
        designed = [s for cid, s in chains if cid.strip() != target_chain]
        if len(designed) != 1:
            continue
        pair = _sequence_developability(designed[0])
        if pair is not None:
            row.update(zip(_DEV_COLUMNS, pair))


def row_chain_sequences(row) -> list[dict]:
    """``[{"id": chain_id, "seq": sequence}, ...]`` for the chain columns
    :func:`candidate_table` wrote on ``row``, in column order. For a reader
    that renders one row at a time rather than a CSV header."""
    return [{"id": k[len(_SEQ_CHAIN_PREFIX):], "seq": row[k]}
            for k in sorted(row) if k.startswith(_SEQ_CHAIN_PREFIX)]


def sequence_columns(rows: list[dict]) -> list[str]:
    """The sequence column names for ``rows``, in the order the CSV writes
    them: the stored ``sequence`` when any row has one, then one column per
    chain in chain-id order, then the two :data:`_DEV_COLUMNS` when any row
    has them, then ``sequence_note`` when any row has one.

    The developability pair sits beside the chains it was computed from, and
    before the note, so the note stays the last column it has always been."""
    stored = ["sequence"] if any(r.get("sequence") for r in rows) else []
    chains = sorted(
        {k for r in rows for k in r if k.startswith(_SEQ_CHAIN_PREFIX)}
    )
    # Both or neither: _add_chain_columns writes the pair in one update.
    dev = [c for c in _DEV_COLUMNS if any(r.get(c) is not None for r in rows)]
    note = [_SEQ_NOTE] if any(r.get(_SEQ_NOTE) for r in rows) else []
    return stored + chains + dev + note


def candidate_table(
    candidates, *, fetch_bytes: Optional[Callable[[str, str], Optional[bytes]]] = None,
    default_job_id: Optional[str] = None, target_chain: Optional[str] = None,
) -> tuple[list[str], list[str], list[dict]]:
    """``(leading, metrics, rows)``: the cells :func:`candidates_to_csv`
    writes, before they are serialised. One row per candidate, in the order
    given, each carrying a ``sequence`` key (``""`` when it stores none). Also
    read by ``blueprints.admin._shortlist_tables`` for the lab-project page.

    A row that stores no sequence but carries :data:`STORED_CHAINS` gets one
    ``sequence_chain<ID>`` key per stored chain whether or not
    ``fetch_bytes`` is given, because those chains are on the row already
    and cost no read (:func:`_add_chain_columns`).

    ``fetch_bytes`` (with ``default_job_id``) additionally reads the structure
    of a row that has neither, and writes the same keys from what the
    extractor returns. Not every such row is read: one that
    references no structure is settled without a read, and one past
    ``_MAX_STRUCTURE_READS`` is noted instead of read. A row left with no
    chain columns, read or not, carries a ``sequence_note`` saying why
    (:func:`_add_chain_columns`). Omitted, no structure is read and a row
    with no stored chains keeps an empty ``sequence`` and no note.

    ``target_chain`` names the run's uploaded target chain, from
    :func:`target_chain_for_export`. With it the row additionally carries the
    ``gravy`` / ``instability_index`` pair for its one designed chain
    (:func:`_add_chain_columns`), computed from whichever chains that
    function has for the row: the ones ``fetch_bytes`` read, or the row's own
    :data:`STORED_CHAINS`. With neither it knows no chains and writes
    neither column."""
    cands = _dict_candidates(candidates)
    keys, leading = _export_keys(cands)
    # "sequence" passed as a leading name so a ``scores["sequence"]`` cannot
    # add a second column of that name.
    all_score_keys = _metric_columns(cands, [*leading, "sequence"])
    # Same hazard, same answer, for the names sequence_columns owns: the
    # reserved name wins. Filtered here rather than passed to _metric_columns
    # because the chain names are not known until the structures are read.
    # Unconditional, and it has to reach the ROW as well (below): both halves
    # were defects in the first version of this guard, which filtered only the
    # header and only when fetch_bytes was given. Without a fetcher
    # sequence_columns's prefix scan still found the scores key in the row and
    # emitted the column twice; with one, row.update(scores) wrote the value
    # under that name and any row that ends up with a note kept it, printing a
    # metric number where a chain's sequence belongs. Both reproduced before
    # fixing; both pinned by test_export_page_parity.py,
    # test_a_scores_key_named_like_a_sequence_column_is_not_also_a_metric.
    # So a tool scoring a per-chain quantity under one of these names loses
    # that column rather than corrupting a sequence cell. Nothing under tools/
    # emits either name today (no match for "sequence_chain" or
    # "sequence_note"), so this guards a shape, not an observed run.
    all_score_keys = [k for k in all_score_keys if not _is_reserved_seq_name(k)]
    rows = []
    for cand, key in zip(cands, keys):
        # Root metrics first, then scores (which win, matching how
        # candidate_metric resolves), then provenance (which wins outright).
        # A key can be scalar on one candidate and a list on another, so the
        # value is re-checked here and not just at column-discovery time.
        row = {
            k: cand[k] for k in all_score_keys
            if k in cand and _is_metric_value(cand[k])
        }
        row.update(cand.get("scores") or {})
        row.update(key)
        # The header filter above cannot stop these two updates from writing a
        # reserved name back into the row, and sequence_columns scans the row.
        for name in [k for k in row if _is_reserved_seq_name(k)]:
            del row[name]
        # Same scale as the page this was downloaded from. Without this
        # the workflow "read the table, export the CSV, filter > 70"
        # returns an empty file for every tool that stores 0-1, with no
        # hint why -- the page says 88.5 and the CSV says 0.885.
        for col in _metric_glossary.PLDDT_COLUMNS & row.keys():
            scaled = _metric_glossary.plddt_on_100(row[col])
            # Rounded, because 0.8728 * 100 is 86.24000000000001 and the
            # page shows 86.24. Fixing a 100x disagreement and opening a
            # 1e-14 one is not fixing it.
            row[col] = scaled if scaled is None else round(scaled, 2)
        row["sequence"] = _candidate_sequence(cand)
        rows.append(row)
    _add_chain_columns(cands, keys, rows, fetch_bytes, default_job_id,
                       target_chain)
    return leading, all_score_keys, rows


_CSV_FORMULA_LEADERS = ("=", "+", "-", "@", "\t", "\r", "\n", "\ufeff")
_CSV_NUMERIC_RE = re.compile(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_CSV_LEADING_WS_CTRL_RE = re.compile(r"^[\s\x00-\x1f\ufeff]+")


def _csv_safe_cell(value):  # noqa: ANN001, ANN202
    """Neutralize spreadsheet formula leaders while preserving finite numbers."""
    if value is None or value == "":
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
        if not text:
            return text
    if _CSV_NUMERIC_RE.fullmatch(text):
        return text
    stripped = _CSV_LEADING_WS_CTRL_RE.sub("", text)
    if (
        text[0] in _CSV_FORMULA_LEADERS
        or ord(text[0]) < 0x20
        or (stripped and stripped[0] in ("=", "+", "-", "@"))
    ):
        return "'" + text
    return text


def _csv_safe_row(row: dict) -> dict:
    return {k: _csv_safe_cell(v) for k, v in row.items()}


def candidates_to_csv(
    candidates, *, fetch_bytes: Optional[Callable[[str, str], Optional[bytes]]] = None,
    default_job_id: Optional[str] = None, target_chain: Optional[str] = None,
) -> str:
    """Provenance columns (:func:`export_key`) + every metric found, then the
    sequence columns (:func:`sequence_columns`).

    Sequences last so the columns before them keep their positions.

    Without ``fetch_bytes`` the sources are the stored ``sequence`` field and
    the row's own :data:`STORED_CHAINS`, so a row that has neither -- its
    sequence only in a structure file this call will not read -- gets an
    empty cell. That is what the admin lab-project PAGE passes
    (``admin._shortlist_tables``).

    The job, campaign and target CSV routes pass a fetcher
    (``blueprints/jobs.py``, ``campaigns.py``, ``targets.py``), as does the
    staff copy of the job one, ``admin_source_export_csv``. Such a row is then read from the same bytes
    through the same extractor the FASTA fallback uses, one column per chain
    it returns, or a ``sequence_note`` saying why that row has none.

    ``target_chain``, from :func:`target_chain_for_export`, additionally buys
    the ``gravy`` / ``instability_index`` pair for the one chain that is not
    the target (:func:`_add_chain_columns`), from the chains that function
    has for the row -- read with ``fetch_bytes``, or stored on the row.
    """
    leading, metrics, rows = candidate_table(
        candidates, fetch_bytes=fetch_bytes, default_job_id=default_job_id,
        target_chain=target_chain,
    )
    fieldnames = leading + metrics + sequence_columns(rows)
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=fieldnames,
        extrasaction="ignore",
    )
    writer.writerow({k: _csv_safe_cell(k) for k in fieldnames})
    writer.writerows(_csv_safe_row(r) for r in rows)
    return buf.getvalue()


def sequences_to_csv(sequences) -> str:
    """CSV for MPNN's ``result["sequences"]`` (``{seq, score, recovery, ...}``).

    MPNN stores no ``candidates``/``designs``, so :func:`candidates_to_csv`
    over :func:`shared.jobs.candidate_records` wrote a header and no rows
    (QA 2026-09-30 P0-3). Columns follow templates/tools/mpnn_results.html --
    #, Score, Recovery, Sequence -- plus any other scalar the row carries.
    Rows are coerced, never filtered, so ``rank`` is the page's ``#``.
    """
    rows = _dict_candidates(sequences)
    extra: list[str] = []
    for row in rows:
        for k, v in row.items():
            if (k not in ("seq", "score", "recovery", "rank", "sequence")
                    and k not in extra
                    and not k.startswith("_") and _is_metric_value(v)):
                extra.append(k)
    fields = ["rank", "score", "recovery", *extra, "sequence"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writerow({k: _csv_safe_cell(k) for k in fields})
    for i, row in enumerate(rows):
        out = {k: row.get(k) for k in ("score", "recovery", *extra)
               if _is_metric_value(row.get(k))}
        out["rank"] = i + 1
        seq = row.get("seq")
        out["sequence"] = seq if isinstance(seq, str) else ""
        writer.writerow(_csv_safe_row(out))
    return buf.getvalue()


def _bar_scope(cand: dict, tool, preset) -> tuple[str, object]:
    """``(tool, mode)`` to judge ONE exported row under.

    A merged export carries several runs, so a row that has its own
    ``_source_tool`` is judged by it; the scalars are the single-run routes'
    answer for rows that carry no provenance at all. ``_source_preset`` holds
    the run's MODE on merged rows (``shared.target_results._candidate_rows``),
    which is exactly what the bar wants.
    """
    if cand.get("_source_tool"):
        return str(cand["_source_tool"]), cand.get("_source_preset")
    return (tool or ""), preset


def _structure_bytes(cand: dict, key: dict, fetch_bytes, default_job_id) -> Optional[bytes]:
    """A row's structure: inline ``pdb_content_b64`` first, then
    ``fetch_bytes(job_id, pdb_key)``. Shared by the ZIP and the FASTA
    structure fallback so the two resolve a row the same way."""
    data = _decode_b64(cand.get("pdb_content_b64"))
    job_id = key.get("source_job") or default_job_id
    if data is None and fetch_bytes is not None and job_id and key["pdb_key"]:
        data = fetch_bytes(job_id, key["pdb_key"])
    return data


def structure_chain_sequences(data: bytes) -> Optional[list[tuple[str, str]]]:
    """``[(chain_id, sequence), ...]`` for the first model of PDB or mmCIF
    bytes, protein residues only (modified residues mapped by Biopython's
    extended 3-to-1 table; waters and ligands skipped). ``[]`` when the
    bytes parse but no chain qualifies; ``None``, logged, when the decode or
    the parse raises or the parse yields no model, so a caller can say "did
    not parse" rather than "no sequence" (tests/test_export_page_parity.py,
    ``test_a_structure_that_does_not_parse_is_none_not_an_empty_list``).
    Those exceptions are caught here, not raised: this is a fallback, not a
    reason to fail the download.

    mmCIF is a file with a line starting ``data_``, not one whose first
    characters are ``data_``: PXDesign's files open with ``#`` lines before
    it, and PDBParser handed mmCIF returns a structure with no model without
    raising (``test_structure_chain_sequences_reads_a_pxdesign_cif``). Not
    :func:`shared.pdb_bfactors._looks_like_cif`, which also takes ``loop_``
    and would hand MMCIFParser a PDB it refuses
    (``test_a_pdb_with_a_loop_line_is_still_read_as_pdb``).
    """
    from Bio.Data.PDBData import protein_letters_3to1_extended  # noqa: PLC0415
    from Bio.PDB import MMCIFParser  # noqa: PLC0415

    try:
        text = data.decode("utf-8", errors="replace")
        if re.search(r"^\s*data_\S", text, re.M):
            model = next(iter(MMCIFParser(QUIET=True).get_structure(
                "s", io.StringIO(text))), None)
            residues = None if model is None else {
                str(chain.get_id()): [r.get_resname().strip() for r in chain]
                for chain in model}
        else:
            residues = _pdb_residue_names(text) or None
    except Exception as exc:  # noqa: BLE001 -- see docstring
        # The type only: a parser message can quote the file's own text.
        logger.warning("structure did not parse: %s", type(exc).__name__)
        return None
    if residues is None:
        logger.warning("structure did not parse: no model in %d bytes", len(data))
        return None
    out: list[tuple[str, str]] = []
    for cid, names in residues.items():
        seq = "".join(protein_letters_3to1_extended.get(n, "") for n in names)
        # A one-letter chain (poly-GLY placeholder backbone) is not a
        # designed sequence; test_structure_chain_sequences_skips_placeholder_chains.
        if len(set(seq)) > 1:
            out.append((cid, seq))
    return out


def _pdb_residue_names(text: str) -> dict[str, list[str]]:
    """``{chain_id: [resname, ...]}`` for the first model of PDB text, chains
    and residues in first-seen order. A line scan, not Biopython's PDBParser,
    which was 5-18x slower on static/example/3ave_igg1_fc_dimer.pdb (3,348
    atoms) across two machines (unrecorded hand timings). Keys a
    residue the way PDBParser ids one -- chain, hetero flag, resSeq + iCode --
    so altloc atoms are one residue. ``{}`` when there is no ATOM/HETATM
    record, where PDBParser yields no model."""
    chains: dict[str, dict] = {}
    for line in text.splitlines():
        rec = line[:6]
        if rec == "ENDMDL":
            break
        if rec not in ("ATOM  ", "HETATM"):
            continue
        name = line[17:20].strip()
        het = (" " if rec == "ATOM  "
               else "W" if name in ("HOH", "WAT") else "H_" + name)
        chains.setdefault(line[21:22], {}).setdefault((het, line[22:27]), name)
    return {cid: list(res.values()) for cid, res in chains.items()}


def _chain_records(
    chains, target_chain: Optional[str],
) -> list[tuple[str, str, str]]:
    """``(id suffix, description marker, sequence)`` per chain of one row.

    The marker is empty unless the caller named the target chain, so an export
    that does not know the run writes exactly what it wrote before
    (tests/test_rfd4_results_and_exports.py,
    ``test_the_fasta_marks_the_binder_chain``).

    It is also empty when the named chain is not AMONG ``chains``, the same
    test :func:`_add_chain_columns` now makes before it scores a chain. An
    earlier draft of this sentence credited that function's
    ``len(designed) != 1`` skip with the fail-safe instead, which was false
    for a file reading back as exactly one chain: without it "the target is
    not in this file"
    reads as "every chain here is a design", and the operator's own uploaded
    target would be delivered labelled ``[designed chain]``. That state is
    reachable because a CIF upload goes to upstream verbatim
    (``tools/rfd4/run_pipeline.py:599-601``) while only a PDB upload is
    normalised through ``numbering.pdb_to_cif``, so the delivered chain ids
    come from the operator's own file; whether upstream re-emits the target
    under a different letter is NOT settled by any committed artefact, so this
    is a guard against an unproven input, not a fix for a measured one.
    Marking is otherwise per record, so a file with the target plus two
    designed chains labels both of those -- that is the shape of this function
    and no test here exercises it. Both the guard and the marked and unmarked
    forms are pinned by tests/test_rfd4_results_and_exports.py,
    ``test_the_fasta_marks_the_binder_chain`` and
    ``test_the_fasta_marks_nothing_when_the_target_chain_is_absent``.
    """
    present = any(cid.strip() == target_chain for cid, _ in chains)
    out = []
    for cid, seq in chains:
        marker = ""
        if target_chain and present:
            marker = (" [target chain]" if cid.strip() == target_chain
                      else " [designed chain]")
        out.append((f"_chain{cid}", marker, seq))
    return out


def candidates_to_fasta(
    candidates, sequences=None, *, tool=None, preset=None,
    fetch_bytes: Optional[Callable[[str, str], Optional[bytes]]] = None,
    default_job_id: Optional[str] = None,
    max_reads: Optional[int] = None,
    target_chain: Optional[str] = None,
) -> str:
    """FASTA body for a job/campaign/target. Binder-design tools carry a
    ``sequence`` / ``binder_sequence`` per candidate; MPNN's sequence-design
    output arrives as a separate ``sequences`` list (seq + score + recovery).
    Returns ``""`` when there is nothing to write (caller supplies the empty
    message so the download still names sensibly) -- unless a structure it
    read did not parse, when it returns one ``#`` line saying how many, so
    the job route's "No sequences found" stub does not stand in for a file
    the parser refused (tests/test_export_page_parity.py,
    ``test_fasta_storage_miss_and_unparseable_bytes_fall_back_to_the_note``).

    ``tool`` / ``preset`` NAME THE RUN when every row came from one. They are
    NOT the only source: a row carrying its own ``_source_tool`` is judged
    from that, scalars or no scalars, which is how the merged target export
    works (see :func:`_bar_scope` and blueprints/targets.py). So "without
    ``tool`` nothing is judged" is true ONLY of rows with no provenance -- a
    per-job or per-campaign export -- and an earlier version of this sentence
    stated it unconditionally, contradicting a comment added to targets.py in
    the same change. With them, a record that does not clear the bar carries the
    verdict in its DESCRIPTION -- the free text after the id, which
    :func:`_basename` already treats as a distinct field when it strips
    whitespace out of the id itself. ``preset`` is the run's mode for a tool
    in ``shared.score_legends.MODE_GATE_COLUMNS`` and inert elsewhere; resolve
    it with ``score_legends.resolve_mode``.

    ``fetch_bytes`` (with ``default_job_id``) turns on the STRUCTURE
    FALLBACK: a row carrying no sequence field and no :data:`STORED_CHAINS`
    is read from its structure --
    the same bytes :func:`candidates_to_zip` would archive -- and written as
    one record per protein chain, id suffixed ``_chain<X>``. Every chain, so a
    complex's target chain repeats once per design. A row with stored chains is
    written from them the same way, with or without ``fetch_bytes``. Without
    ``fetch_bytes`` a row with neither is skipped. With ``max_reads``, reads past it are skipped too, counted in a
    leading ``#`` line; the campaign and target routes pass
    ``_MAX_STRUCTURE_READS``, the job route passes none.

    ``target_chain``, from :func:`target_chain_for_export`, says WHICH of those
    chains the operator uploaded, and each chain record then carries
    ``[target chain]`` or ``[designed chain]`` in its description. Without it
    the records are unmarked, which is every tool's behaviour today -- the
    caller has to know the run, and only an allow-listed tool's
    ``target_chain`` names exactly one chain of the delivered structure (see
    :func:`target_chain_for_export`). Marked per record, not by the CSV's
    exactly-one-designed-chain rule (:func:`_add_chain_columns`), because a
    record describes ONE chain; so a structure with two designed chains would
    label both, which is the shape of :func:`_chain_records` and not something
    any test here exercises -- the probe rfd4 run has one designed chain per
    structure. The marked and unmarked forms of that run are both pinned by
    tests/test_rfd4_results_and_exports.py,
    ``test_the_fasta_marks_the_binder_chain``.

    WHY A NOTE AND NOT A REORDER. ``rank1`` on a per-job export is
    ``candidates[0]`` of the list the route hands over -- page order, via
    ``shared.jobs.page_ordered_records`` -- which is not the bar --
    on esmfold2-design job 2b917b54 that is the pI 11.95 design the pipeline
    drops. Moving it would fix the leading record and break something worse:
    the CSV and this function take their ``rank`` LABEL from
    :func:`export_key`, off one index into one list, so ``rank7`` is the same
    design in both and re-sorting only this one would silently end that. NOT
    their POSITIONS: :func:`export_key`'s own docstring says so, because this
    function skips rows with no sequence while still numbering from the full
    list, so a file whose first record is ``rank2`` is ordinary.

    THE ZIP IS NOT THE THIRD MEMBER OF THAT SET, and two drafts of this
    paragraph got it wrong in opposite directions. It labels nothing
    ``rank7``: :func:`candidates_to_zip` reads ``pdb_key`` out of the same key
    and names the entry from that. But "the ZIP has no N at all" is false too
    -- ``key["pdb_key"] or f"candidate_{i + 1}.pdb"`` falls back to the rank
    for a row carrying no key, which is reachable, and probed:
    ``['designs/a.pdb', 'candidate_2.pdb', 'candidate_3.pdb']``.

    The FASTA is the format that most needs the sentence anyway. The CSV
    carries the measurements a reader could apply the bar to themselves; the
    ZIP carries structures, whose B-factor column this module rewrites to the
    0-100 pLDDT scale on the way out, so a reader has a confidence signal
    there too. Only the FASTA is an id and a sequence with nothing to judge
    by.

    ``verdict_text`` renders it, never a hand-join of ``verdict.shortfalls``:
    that drops the ``unusable`` and ``unmeasured`` halves, which is a
    disclosure about a design whose metric was never measured going missing.
    """
    from shared.score_legends import judge, verdict_text  # noqa: PLC0415

    lines: list[str] = []
    unparsed = 0
    cands = _dict_candidates(candidates)
    keys = [export_key(cand, i) for i, cand in enumerate(cands)]
    # The CSV's read set (_add_chain_columns).
    stored = {i: chains for i, cand in enumerate(cands)
              if not _candidate_sequence(cand)
              and (chains := stored_chains(cand)) is not None}
    to_read = [] if fetch_bytes is None else [
        i for i, cand in enumerate(cands)
        if not _candidate_sequence(cand) and i not in stored
        and _would_read(cand, keys[i], default_job_id)]
    unread = 0 if max_reads is None else len(to_read[max_reads:])
    to_read = to_read[:max_reads]
    read = dict(zip(to_read, _read_chains(
        [(cands[i], keys[i]) for i in to_read], fetch_bytes, default_job_id)))
    for i, cand in enumerate(cands):
        key = keys[i]
        seq = _candidate_sequence(cand)
        if seq:
            records = [("", "", seq)]
        elif i in stored:
            records = _chain_records(stored[i], target_chain)
        elif i in read:
            chains = read[i][1]
            unparsed += chains is None
            records = _chain_records(chains or [], target_chain)
        else:
            records = []
        if not records:
            continue
        # rank{global}_{tool}_{job8}_{basename}: unique across a merged export,
        # where the old rank+pdb_key pair was not (every tool emits a rank 1
        # and a design_1.pdb). Segments absent from this export are omitted.
        parts = [f"rank{key['rank']}"]
        if key.get("tool"):
            parts.append(str(key["tool"]))
        if key.get("source_job"):
            parts.append(str(key["source_job"])[:8])
        parts.append(_basename(key["pdb_key"], f"candidate_{i + 1}"))
        base_id = header = ">" + "_".join(parts)
        row_tool, row_mode = _bar_scope(cand, tool, preset)
        if row_tool:
            verdict = judge(row_tool, cand, preset=row_mode)
            # shared.ranking's predicate, negated. A record can be BOTH
            # "below" and carrying a declared placeholder, and the "below"
            # branch of verdict_text reports both halves.
            if verdict.verdict == "below" or verdict.unusable:
                note = verdict_text(row_tool, verdict, preset=row_mode)
                if note:
                    header += (
                        f" [does not meet bar: {note}]"
                        if verdict.verdict == "below" else f" [{note}]"
                    )
        # Chain suffix goes after the id, its own marker next, then any note.
        for suffix, marker, rec_seq in records:
            lines.append(base_id + suffix + marker + header[len(base_id):])
            for start in range(0, len(rec_seq), 80):
                lines.append(rec_seq[start:start + 80])
    for i, seq_obj in enumerate(sequences or []):
        if not isinstance(seq_obj, dict):
            continue
        seq = seq_obj.get("seq") or ""
        if not seq:
            continue
        header_parts = [f">mpnn_rank{i + 1}"]
        score = seq_obj.get("score")
        recovery = seq_obj.get("recovery")
        if score is not None:
            header_parts.append(f"score={score}")
        if recovery is not None:
            header_parts.append(f"recovery={recovery}")
        lines.append(" ".join(header_parts))
        for start in range(0, len(seq), 80):
            lines.append(seq[start:start + 80])
    if unread:
        lines.insert(0, f"# {unread} structure(s) not read: this export reads "
                        f"at most {max_reads} structures")
    if not lines:
        return (f"# No sequence read: {unparsed} stored structure(s) did not parse.\n"
                if unparsed else "")
    return "\n".join(lines) + "\n"


def _missing_note(missing, written_count: int) -> str:
    """The body of the ``MISSING.txt`` a partial archive carries.

    Says only that the bytes did not arrive. An earlier draft asserted that
    "storage did not return" them, which this function cannot know: a row is
    recorded missing on the strength of the row alone (see the promise test in
    :func:`candidates_to_zip`), and a row whose inline ``pdb_content_b64`` is
    corrupt and that carries no ``pdb_key`` or job id reaches here without a fetch ever
    being attempted.
    """
    total = written_count + len(missing)
    # Counts are LABELLED, not written into sentences. "The other 1 are
    # present" was the previous phrasing, and the asymmetric fixture added to
    # catch a swapped-count MUTANT is exactly the case that exhibits the
    # singular. Making the verb agree needs a plural rule in two sentences
    # that carry no other meaning; a label needs none and cannot disagree.
    lines = [
        "This archive is incomplete.",
        "",
        # "Structures", not "Designs": `total` counts rows that REFERENCE a
        # structure, so a design carrying none is in neither number. The value
        # columns line up -- a reader compares them vertically.
        f"  Structures present:     {written_count} of {total}",
        f"  Could not be retrieved: {len(missing)}",
        "",
        "The designs below carry a structure in the results that could not be",
        "read when the archive was built.",
        "",
        "Missing:",
    ]
    lines.extend(f"  {name}" for name in missing)
    return "\n".join(lines) + "\n"


def zip_unresolved_message(missing) -> str:
    """Body for the refusal a ZIP route returns when nothing promised resolved.

    Called by the job, campaign and target ZIP routes (``blueprints/jobs.py``,
    ``blueprints/campaigns.py``, ``blueprints/targets.py``).

    The copy offers a possible cause ("storage may have been briefly
    unreachable") and asserts none. It receives only the missing arcnames, so
    it cannot tell the arms that reach it apart: an inline
    ``pdb_content_b64`` that does not decode and has no ``pdb_key`` and job id to fall
    back on (no fetch is attempted, :func:`candidates_to_zip`); a ``pdb_key``
    whose object is gone; and Storage being briefly unreachable. The routes'
    fetchers catch the ``StorageError`` that
    ``shared/storage.py::download_output`` raises for any download failure
    and return ``None``, so even the caller cannot tell the last two apart.
    The retry advice therefore says a retry is worth trying without
    predicting what a second failure means.

    One missing file takes a singular opening; the rest of the body is
    count-neutral. The exact text is pinned by
    ``test_the_refusal_copy_is_pinned_word_for_word`` and
    ``test_a_single_missing_structure_reads_as_one`` in
    tests/test_export_zip_unresolved.py.
    """
    count = len(missing)
    opening = (
        "The structure file in this export could not be retrieved,\n"
        if count == 1 else
        f"None of the {count} structure files in this export could be "
        f"retrieved,\n"
    )
    return (
        opening
        + "so no archive was sent rather than sending you an empty one.\n"
        "\n"
        # Everything after the opening is COUNT-NEUTRAL, so the singular
        # branch has one line to get right rather than four. An earlier pass
        # fixed only the opening and left "these files" and "these designs"
        # plural underneath it.
        "The scores on the page do not depend on structure files, and neither "
        "do the\n"
        "CSV and FASTA exports.\n"
        "\n"
        "Trying again is worth doing -- storage may have been briefly "
        "unreachable, and\n"
        "an outage can outlast more than one attempt. If it keeps failing, "
        "the structure\n"
        "data for this export may no longer be available. The run and its "
        "scores stay\n"
        "either way.\n"
    )


def candidates_to_zip(
    candidates,
    fetch_bytes: Callable[[str, str], Optional[bytes]],
    *,
    default_job_id: Optional[str] = None,
    namespace: bool = False,
    report: Optional[dict] = None,
) -> bytes:
    """Bundle candidate PDBs into a ZIP (bytes).

    Per candidate, try inline ``pdb_content_b64`` first, then
    ``fetch_bytes(source_job_id, pdb_key)`` (Storage). ``source_job_id`` is the
    candidate's ``_source_job_id`` (campaign merge) or ``default_job_id``
    (single job). Candidates that resolve via neither path are skipped rather
    than failing the archive.

    Skipping splits in two, and the caller needs the difference. A row that
    references no structure at all promised nothing, and an archive without it
    is a complete answer. A row that DOES carry a ``pdb_key`` or inline
    ``pdb_content_b64`` and still does not resolve is a design the surface
    offered and this file does not contain. Only the second kind is recorded
    as missing.

    ``report``, when passed, is filled with ``written`` and ``missing`` lists
    of arcnames so the route can answer a total failure with an error status
    instead of a 200 carrying an empty archive. A partial archive additionally
    names the absent designs in a ``MISSING.txt`` entry. The other channel a
    download has is the filename, which the routes already use for this class
    of caveat (``blueprints/targets.py`` marks a capped or partial export
    there); the two are complementary, since a filename cannot name each
    absent design.

    With ``namespace=True`` each entry is prefixed so identically-named designs
    from different sources do not collide. Which prefix depends on the
    provenance the rows actually carry:

    * ``<tool>/<job8>/`` when the row carries ``_source_tool``, which only the
      TARGET aggregate stamps. Chunk index is not enough there: every campaign
      starts at chunk 0, so a bindcraft and a boltzgen ``chunk000/design_1.pdb``
      would be one arcname and one design would silently overwrite the other.
      The job id rather than the chunk is the second segment because two
      campaigns of the SAME tool on one target both have a chunk 0 too.
    * ``chunk###/`` or ``<job8>/`` otherwise, which is every campaign and
      single-job export. Gating on ``_source_tool`` is what keeps those
      byte-identical to what they produced before that branch existed -- for
      a COMPLETE archive. A partial one gains a ``MISSING.txt`` member it did
      not have before, so the guarantee is now about the structure members
      rather than the whole file; each archived design is still byte-for-byte
      what it was.
    """
    buf = io.BytesIO()
    written = []
    missing = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, cand in enumerate(_dict_candidates(candidates)):
            key = export_key(cand, i)
            # Already a str, coerced once in export_key -- see the note there
            # for why it is done at the source and not here.
            lookup_key = key["pdb_key"]
            pdb_key = lookup_key or f"candidate_{i + 1}.pdb"
            job_id = key.get("source_job") or default_job_id
            # The prefix is computed before the bytes are resolved because a
            # design that does NOT resolve is reported by the same arcname it
            # would have been archived under. In a merged target export the
            # bare pdb_key does not identify a row -- every tool emits a
            # design_1.pdb -- so an unprefixed name in MISSING.txt would not
            # say which design is absent.
            prefix = ""
            if namespace:
                tool = key.get("tool")
                chunk = key.get("source_chunk")
                if tool:
                    tool_seg = _safe_component(tool, "unknown-tool")
                    job_seg = _safe_component(str(job_id or "")[:8], "unknown-job")
                    prefix = f"{tool_seg}/{job_seg}/"
                elif chunk is not None:
                    prefix = f"chunk{int(chunk):03d}/"
                elif job_id:
                    prefix = f"{str(job_id)[:8]}/"
            arcname = _safe_arcname(pdb_key, prefix)
            data = _structure_bytes(cand, key, fetch_bytes, default_job_id)
            if data is None:
                # Read the row, not the archive: a structureless row is not a
                # miss, and the archive it produces is byte-identical to the
                # one a total failure produces. Two tests hold the two halves
                # of that apart, and they are not interchangeable:
                # tests/test_target_export.py::
                # test_an_owned_but_empty_target_exports_an_empty_file_not_a_404
                # covers ZERO rows (a target whose runs have not returned yet),
                # while tests/test_export_zip_unresolved.py::
                # test_a_structureless_row_is_not_a_failure_and_still_exports_200
                # covers a row that is present and references no structure.
                if cand.get("pdb_content_b64") or key["pdb_key"]:
                    missing.append(arcname)
                continue
            # One conversion covers the job, campaign and target ZIP
            # routes, which all come through here. Same whole-file gate
            # as every other download: a structure that is not a
            # fractional confidence is archived untouched.
            data = _pdb_bfactors.bfactors_on_100_bytes(data)
            zf.writestr(arcname, data)
            written.append(arcname)
            # Pack companion structures when present (e.g. Mosaic Mode B
            # counter-target .cif and optional .pdb downloads).
            for comp_field in (
                "counter_pdb_key",
                "pdb_download_key",
                "counter_pdb_download_key",
            ):
                comp_key = cand.get(comp_field)
                if not isinstance(comp_key, str) or not comp_key.strip() or not job_id:
                    continue
                comp_arc = _safe_arcname(comp_key.strip(), prefix)
                comp_bytes = fetch_bytes(job_id, comp_key.strip())
                if comp_bytes is None:
                    if comp_field == "counter_pdb_key":
                        missing.append(comp_arc)
                    continue
                comp_bytes = _pdb_bfactors.bfactors_on_100_bytes(comp_bytes)
                zf.writestr(comp_arc, comp_bytes)
                written.append(comp_arc)
        # Written only for a PARTIAL archive, and BOTH halves of that are
        # load-bearing. With nothing written the route refuses the download,
        # so a note would be the archive's only member; with nothing missing
        # there is nothing to say. Dropping either half is caught by
        # tests/test_export_zip_unresolved.py::
        # test_the_note_is_written_only_when_the_archive_is_really_partial.
        if missing and written:
            zf.writestr("MISSING.txt", _missing_note(missing, len(written)))
    if report is not None:
        report["written"] = written
        report["missing"] = missing
    buf.seek(0)
    return buf.read()
