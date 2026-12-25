"""Top-N second-opinion fold helpers (C3 of the growth plan).

When a user runs RFdiffusion / BindCraft / RFantibody / PXDesign /
BoltzGen, they get back a list of candidate binder designs ranked by an
AlphaFold2 multimer score. To check whether that ranking holds up under
an *orthogonal* predictor (ColabFold's no-MSA path, or ESMFold's
single-sequence path), we let them spawn N independent fold jobs in one
click and route them to the existing /jobs/compare view.

This module extracts the sequences and provides the source-of-truth list
of which destination tools support the second-opinion-fold handoff.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

# Tools whose results justify a second-opinion fold. These are the
# tools whose results.candidates carry a designed binder sequence that
# can be re-folded by an orthogonal predictor. RFdiffusion is included
# because its pipeline bundles MPNN sequence design + AF2 multimer
# scoring (so each candidate has a sequence even though MPNN was upstream).
SOURCE_TOOLS: frozenset[str] = frozenset({
    "rfdiffusion",
    "bindcraft",
    "rfantibody",
    "pxdesign",
    "boltzgen",
    # rfd4 is the one source here that carries NO score of its own: the fold
    # is not a second opinion on an AF2 ranking, it is the only ranking its
    # designs ever get (scope docs/scoping/RFD4-PROTEINA-SCOPE-2026-10-30.md
    # section 7C). Its container streams the designed chain's sequence for
    # exactly this (tools/rfd4/run_pipeline.py::_upload_design), and only on
    # a succeeded run -- the mid-run heartbeat allowlist drops it
    # (webhooks/modal.py::_sanitize_candidate), as it does for every source
    # tool here, so a cancelled or recovered run has no sequences to refold.
    "rfd4",
    "germinal",
    "mosaic",
})

# Destination tools that accept a single binder and produce a per-design
# fold for the comparison view. ColabFold (no-MSA monomer) and ESMFold
# (single-sequence monomer) are the cheapest orthogonal checks; both run
# < 2 min on tools-hub. Boltz-2 is the antibody-trained cofold against
# the SOURCE job's original antigen — same target, different predictor —
# so it is the strongest orthogonal signal for binder-design results.
# Each candidate spawns its own Boltz-2 job to match the per-spawned-job
# row layout of /jobs/compare.
DESTINATION_TOOLS: frozenset[str] = frozenset({
    "colabfold",
    "esmfold",
    "boltz2",
})


# Conservative refold cap. The /jobs/compare view today handles up to 6
# columns; we lift the cap to 10 alongside this so a "top 10 refold" can
# land in one comparison page.
MAX_REFOLD_N: int = 10
DEFAULT_REFOLD_N: int = 5


@dataclass(frozen=True)
class CandidateSeq:
    """A single candidate's sequence with provenance for FASTA headers."""

    rank: int
    pdb_key: str
    sequence: str

    @property
    def fasta_header(self) -> str:
        # The key's stem: a Boltz-2 refold names its input file after this
        # header (tools/boltz2/run_pipeline.py::main), so "designs/" points
        # into a missing folder, and a kept ".pdb" makes boltz name its output
        # folders "*.pdb", which tools/boltz2/run_pipeline.py::collect_outputs
        # returns in place of the model.
        # tests/test_boltz2_smoke.py::TestRefoldToBoltz2Folds
        return f"rank{self.rank}_{PurePosixPath(self.pdb_key).stem}"


def _candidate_sequence(cand: dict) -> Optional[str]:
    """Best-effort sequence extraction from a single candidate dict.

    Binder design tools expose the designed binder sequence under one of
    a few keys depending on the adapter generation:
      * ``sequence``         — BindCraft, BoltzGen, PXDesign.
      * ``binder_sequence``  — RFantibody, some RFdiffusion variants.
    """
    seq = cand.get("sequence") or cand.get("binder_sequence") or ""
    return seq.strip() if isinstance(seq, str) and seq.strip() else None


def _candidate_seq(cand: dict, idx: int, seq: str) -> CandidateSeq:
    """A :class:`CandidateSeq` for ``cand`` carrying an already-resolved
    ``seq``. ``idx`` seeds the rank/pdb_key fallbacks."""
    rank = cand.get("rank", idx + 1)
    pdb_key = cand.get("pdb_key", f"design_{idx + 1}")
    return CandidateSeq(rank=int(rank), pdb_key=str(pdb_key), sequence=seq)


def design_fasta_header(cand: dict, idx: int) -> Optional[str]:
    """The FASTA header a refold of this row would carry, or ``None`` for a
    row that is not a dict or whose ``rank`` is not a number.

    THE HEADER DOES NOT DEPEND ON THE SEQUENCE -- it is rank plus the
    ``pdb_key`` stem (:attr:`CandidateSeq.fasta_header`) -- and that is why
    this is separate from :func:`candidate_seq_from_record`.
    ``shared/refold_scores.py::design_key`` joins a cofold's scores back onto
    its source row by this header, and while it built the header by asking for
    the row's SEQUENCE, a row that stores none could be refolded (through
    :func:`designed_sequence_from_structure`) and then never matched to its
    own score. The customer paid for those folds and the campaign page showed
    every design as not yet folded. Pinned by
    tests/test_binder_campaign.py::
    test_a_sequenceless_rows_score_joins_back_to_its_design.
    """
    if not isinstance(cand, dict):
        return None
    try:
        return _candidate_seq(cand, idx, "").fasta_header
    except (TypeError, ValueError):
        return None


def candidate_seq_from_record(cand: dict, idx: int) -> Optional[CandidateSeq]:
    """A :class:`CandidateSeq` for one candidate record, or None when it
    carries no designed sequence. ``idx`` seeds the rank/pdb_key fallbacks."""
    if not isinstance(cand, dict):
        return None
    seq = _candidate_sequence(cand)
    if seq is None:
        return None
    return _candidate_seq(cand, idx, seq)


def _structure_fetcher(job):
    """``fetch_bytes`` for :func:`shared.exports._structure_bytes`: a design's
    stored structure, or None on a StorageError (logged, not raised). The same
    shape as ``blueprints/jobs.py::_storage_fetcher``, which this module cannot
    import without importing the blueprint."""
    from shared.storage import StorageError, download_output  # noqa: PLC0415

    def _fetch(src_job_id: str, filename: str):
        try:
            return download_output(
                user_id=job.user_id, job_id=src_job_id, filename=filename,
            )
        except StorageError:
            logger.warning(
                "refold: storage miss for %s/%s", src_job_id, filename,
            )
            return None
    return _fetch


def uploaded_target_sequences(job) -> Optional[frozenset[str]]:
    """The chain sequences of the run's UPLOADED TARGET, upper-cased, or
    ``None`` when the target cannot be read.

    ``_pdb_storage_path`` is the staged object the Boltz-2 cofold targets for
    the callers that reach this fallback (``blueprints/jobs.py::
    _spawn_refold_job``, the ``dest_tool == "boltz2"`` branch, which neither
    ``job_refold`` nor ``shared/jobs.py::_spawn_chain_cofold`` gives an
    ``antigen_storage_path`` to). So for them a run with no readable target
    here has nothing to cofold against either.
    """
    from shared.exports import structure_chain_sequences  # noqa: PLC0415
    from shared.storage import download_input  # noqa: PLC0415

    inputs = job.inputs if isinstance(getattr(job, "inputs", None), dict) else {}
    path = str(inputs.get("_pdb_storage_path") or "").strip()
    if not path:
        return None
    try:
        data = download_input(path)
    except Exception:  # noqa: BLE001 -- a missing target is "no sequence"
        # The type only: a storage message can quote the object path.
        logger.warning("refold: uploaded target could not be read")
        return None
    chains = structure_chain_sequences(data) if data else None
    if not chains:
        return None
    return frozenset(
        s.strip().upper() for _c, s in chains if isinstance(s, str) and s.strip()
    )


def designed_sequence_from_structure(
    cand: dict, idx: int, job, target_seqs: Optional[frozenset[str]],
    fetch_bytes=None,
) -> Optional[str]:
    """The designed chain's sequence, read off the design's OWN STORED
    STRUCTURE, for a row that stores no sequence. ``None`` whenever the
    designed chain cannot be named.

    WHY THIS EXISTS. rfantibody rows carry ``pdb_key`` and boltzgen rows carry
    ``pdb_content_b64``, both alongside rank and scores and NEITHER with a
    sequence (``tools/rfantibody/example/result.json``,
    ``tools/boltzgen/example/result.json``), so :func:`_candidate_sequence`
    returns None for them and the cofold step spawned nothing. Reading the
    sequence back off the structure needs no container change and no
    migration, so it also reaches design runs that have already been paid for.

    WHICH CHAIN IS THE DESIGNED ONE is decided by ELIMINATING THE ANTIGEN, not
    by chain letter and not by length. A chain of the design whose sequence is
    also a chain of the uploaded target is the target; the designed chain is
    what is left. A length rule is not an acceptable fallback here for the
    reason ``shared/design_quality.py::designed_chains`` records: in the
    committed rung-4 rfd4 run the binder is the longest chain in one design of
    eight and the target in the other seven.

    THE TARGET MUST ACTUALLY BE FOUND IN THE DESIGN. When no chain matches the
    uploaded target, "everything else" is not evidence of anything, so this
    returns None rather than folding a chain it has not identified. That is
    the same guard, for the same reason, as the target-chain presence check in
    ``designed_chains`` (``shared/design_quality.py``, rule 2).

    EXACTLY ONE CHAIN MUST BE LEFT. A full antibody run designs a heavy AND a
    light chain, and a single-monomer refold of either alone is not that
    design; two or more leftover chains therefore yield None. A single-domain
    nanobody leaves one chain and resolves.

    The chain match is EXACT. A pipeline that delivers the antigen cropped or
    renumbered relative to the uploaded file will not match, and this returns
    None for it. No committed artefact in this repo shows that happening for
    rfantibody or boltzgen, and no run has exercised this path (2026-12-11).
    """
    from shared.design_quality import designs_its_own_chain  # noqa: PLC0415
    from shared.exports import (  # noqa: PLC0415
        _structure_bytes, export_key, structure_chain_sequences,
    )

    if not target_seqs:
        return None
    # The TOOL decides whether one identifiable designed chain can exist at
    # all; iggm is excluded there because it designs two.
    if not designs_its_own_chain(getattr(job, "tool", None)):
        return None

    data = _structure_bytes(
        cand, export_key(cand, idx),
        fetch_bytes if fetch_bytes is not None else _structure_fetcher(job),
        job.id,
    )
    if not data:
        return None
    chains = structure_chain_sequences(data)
    if not chains:
        return None

    def _is_target(seq) -> bool:
        return isinstance(seq, str) and seq.strip().upper() in target_seqs

    if not any(_is_target(s) for _c, s in chains):
        logger.info(
            "refold: no chain of the design matches the uploaded target; "
            "not naming a designed chain",
        )
        return None
    designed = [s.strip() for _c, s in chains if not _is_target(s) and s.strip()]
    if len(designed) != 1:
        logger.info(
            "refold: %d chains left after removing the target; "
            "not naming a designed chain", len(designed),
        )
        return None
    return designed[0]


def extract_top_n_sequences(
    job_result: dict, n: int, job=None,
) -> list[CandidateSeq]:
    """Return the top ``n`` candidate sequences from a completed binder
    design job. Caller is responsible for clamping ``n`` to
    ``MAX_REFOLD_N``.

    Candidates already arrive ranked from the source pipeline; we trust
    their order. Candidates that have no sequence field are skipped (so
    the returned list may be shorter than ``n`` if the source job has
    sparse output).

    ``job`` is optional and changes nothing for a row that stores its own
    sequence. Given one, a row that stores none falls back to
    :func:`designed_sequence_from_structure`, which reads the sequence off
    that row's stored structure. That fallback costs at most one read of the
    uploaded target per call plus one read per sequence-less row -- a row
    carrying an inline ``pdb_content_b64`` needs no read of its own -- so a
    caller that passes ``job`` should be a user-initiated request or a
    completion hook, not a page render.
    """
    from shared.jobs import candidate_records  # noqa: PLC0415

    out: list[CandidateSeq] = []
    # candidate_records, not a raw read: a designs-only source (boltz2, iggm)
    # would otherwise yield no sequences and silently spawn zero refold jobs.
    candidates: Iterable[dict] = candidate_records(job_result)
    target_seqs: Optional[frozenset[str]] = None
    target_read = False
    # THE FALLBACK IS BOUNDED BY STORAGE READS, because the loop otherwise
    # walks every row of a run that can carry a thousand designs
    # (``tools/rfantibody/__init__.py``'s num_designs cap). A run whose rows
    # never resolve -- an antigen delivered cropped, say -- would make one
    # blocking read per row inside a user's POST and again inside the
    # completion hook, which runs synchronously from the Modal webhook.
    #
    # READS, NOT ATTEMPTS, and the budget is 2n rather than n. Counting
    # attempts charged a boltzgen row carrying an inline ``pdb_content_b64``
    # for IO it never did, and a budget of n meant a single unresolvable
    # design ahead of good ones left the whole run with no folds at all and no
    # error anywhere. 2n reads still bounds the pathological run at ten reads
    # instead of a thousand, while tolerating n bad rows before n good ones.
    reads = 0
    base_fetch = _structure_fetcher(job) if job is not None else None

    def _counted_fetch(src_job_id: str, filename: str):
        nonlocal reads
        reads += 1
        return base_fetch(src_job_id, filename)

    for idx, cand in enumerate(candidates):
        if len(out) >= n:
            break
        cs = candidate_seq_from_record(cand, idx)
        if (cs is None and job is not None and isinstance(cand, dict)
                and reads < 2 * n):
            if not target_read:
                # Read once per call, and only once a row actually needs it.
                target_seqs = uploaded_target_sequences(job)
                target_read = True
            seq = designed_sequence_from_structure(
                cand, idx, job, target_seqs, _counted_fetch,
            )
            if seq:
                cs = _candidate_seq(cand, idx, seq)
        if cs is not None:
            out.append(cs)
    return out


def can_refold(source_tool: str, dest_tool: str) -> bool:
    """Gate for the refold button: source must produce binder
    sequences, destination must accept a single-monomer FASTA.
    """
    return (
        source_tool in SOURCE_TOOLS and dest_tool in DESTINATION_TOOLS
    )
