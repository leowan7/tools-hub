#!/usr/bin/env python
"""Reap raw output archives off the ranomics-*-raw Modal Volumes on an age policy.

Ships WITH the capture patch, deliberately. The archives it prunes are GB-scale, one per job, on
Volumes with no TTL and no cap, billed per GB-month. Without this, capture quietly becomes an
unbounded cost with no signal until the invoice.

This is the reaper migration 0021 promised in a comment and never built. Do not repeat that.

Retention defaults to 90 days to match templates/legal/terms.html:64-68, which already tells
users artifacts are kept for ninety days - rather than inventing a third window alongside the 30 in
0021 and the 90 in the Terms.

Dry-run unless --apply. Deleting an archive is irreversible and re-creating one costs a GPU run.

Usage:
    python scripts/prune_raw_volumes.py                      # dry run, 90d
    python scripts/prune_raw_volumes.py --apply
    python scripts/prune_raw_volumes.py --apply --days 30 --volume ranomics-boltzgen-raw
"""
from __future__ import annotations

import argparse
import sys
import time

# One raw Volume per prod tool, created by the capture patch as f"ranomics-{_TOOL}-raw".
TOOLS = [
    "bindcraft", "boltzgen", "rfdiffusion", "rfantibody", "pxdesign",
    "mpnn", "af2", "colabfold", "esmfold", "boltz2", "iggm", "proteina",
    "esmfold2-design", "opendde", "rfd4", "germinal", "mosaic",
    "boltzgen-turbo",
]
DEFAULT_DAYS = 90
MIN_DAYS = 7


def _is_not_found(exc: Exception, modal_mod) -> bool:
    """True when ``exc`` is Modal's NotFoundError (uncreated raw volume)."""
    exc_mod = getattr(modal_mod, "exception", None)
    not_found_cls = getattr(exc_mod, "NotFoundError", None)
    if isinstance(not_found_cls, type) and isinstance(exc, not_found_cls):
        return True
    return type(exc).__name__ == "NotFoundError"


def _entries(vol):
    """Yield (path, mtime, size) for every file at the volume root. Tars are written flat."""
    for e in vol.iterdir("/"):
        mtime = getattr(e, "mtime", None)
        size = getattr(e, "size", 0) or 0
        if mtime is None:
            continue
        yield e.path, float(mtime), int(size)


def prune(name: str, cutoff: float, apply: bool) -> tuple[int, int, int]:
    """Prune archives older than ``cutoff`` from ``name``.

    Returns ``(count, freed_bytes, error_count)``. Uncreated volumes
    (``modal.exception.NotFoundError`` on lookup or lazy hydration during
    ``iterdir``) are skipped cleanly with zero errors.
    """
    import modal
    try:
        vol = modal.Volume.from_name(name)
    except Exception as exc:  # noqa: BLE001
        if _is_not_found(exc, modal):
            print(f"  {name}: not found; skipping")
            return 0, 0, 0
        print(
            f"  {name}: lookup failed ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 0, 0, 1

    n = freed = errors = 0
    try:
        entries = list(_entries(vol))
    except Exception as exc:  # noqa: BLE001
        if _is_not_found(exc, modal):
            # modal.Volume.from_name is lazy in modal>=1.x and hydrates on
            # iterdir("/"), so an uncreated volume raises NotFoundError here.
            print(f"  {name}: not found; skipping")
            return 0, 0, 0
        print(
            f"  {name}: cannot list ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 0, 0, 1

    for path, mtime, size in entries:
        if mtime >= cutoff:
            continue
        age = (time.time() - mtime) / 86400.0
        print(f"  {name}: {path}  {size/1e6:8.1f} MB  {age:5.1f}d old"
              f"{'' if apply else '   [dry run]'}")
        n += 1
        freed += size
        if apply:
            try:
                # remove_file is an immediate server-side RPC; vol.commit() is
                # only valid for mounted volumes inside a Modal container.
                vol.remove_file(path)
            except Exception as exc:  # noqa: BLE001 - one bad delete must not stop the sweep
                print(
                    f"  {name}: FAILED to remove {path}: {exc}",
                    file=sys.stderr,
                )
                n -= 1
                freed -= size
                errors += 1
    return n, freed, errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS,
                    help=f"retention window in days (default {DEFAULT_DAYS}, minimum {MIN_DAYS})")
    ap.add_argument("--apply", action="store_true",
                    help="actually delete. Without this, nothing is removed.")
    ap.add_argument("--volume", action="append",
                    help="limit to one volume (repeatable). Default: every ranomics-*-raw.")
    a = ap.parse_args(argv)

    if a.days < MIN_DAYS:
        print(
            f"Refusing --days {a.days}: retention window must be at least "
            f"{MIN_DAYS} days.",
            file=sys.stderr,
        )
        return 2

    try:
        import modal  # noqa: F401
    except ImportError:
        print(
            "modal is not importable; run this where the Modal CLI is configured.",
            file=sys.stderr,
        )
        return 2

    names = a.volume or [f"ranomics-{t}-raw" for t in TOOLS]
    cutoff = time.time() - a.days * 86400
    mode = "DELETING" if a.apply else "DRY RUN (nothing will be removed; pass --apply)"
    print(f"Raw archive prune - {mode}; retention {a.days}d across {len(names)} volume(s)\n")

    total_n = total_freed = total_errors = 0
    for name in names:
        n, freed, errs = prune(name, cutoff, a.apply)
        total_n += n
        total_freed += freed
        total_errors += errs

    verb = "removed" if a.apply else "would remove"
    print(
        f"\n{verb} {total_n} archive(s), {total_freed/1e9:.2f} GB, "
        f"errors={total_errors}"
    )
    if not a.apply and total_n:
        print("Re-run with --apply to actually delete. This cannot be undone: re-creating one of "
              "these archives means paying for the GPU run again.")
    return 1 if total_errors else 0


if __name__ == "__main__":
    sys.exit(main())
