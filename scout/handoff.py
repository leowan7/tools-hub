"""Scout -> Tools-hub handoff helpers.

Wave 3C. When a user clicks "Design binder in Tools" on a feasibility
result, Scout:

  1. Resolves the logged-in email to a Supabase user_id via the Auth
     admin API (requires the service-role key).
  2. Uploads the target structure from ``tmp/<scout_job_id>/input.{pdb,cif}``
     (converting mmCIF to PDB bytes so downstream tools and reuse preflight
     receive valid PDB) to the shared ``tool-inputs`` bucket under
     ``{user_id}/scout-handoff-{handoff_id}/input.pdb``.
  3. Inserts a row into ``public.scout_handoffs`` recording the storage
     path + target chain + hotspot residues.
  4. Redirects the browser to
     ``https://tools.ranomics.com/tools/<slug>?handoff=<id>`` where the
     tools-hub form route pre-fills the visible fields and (on submit)
     copies the staged PDB into the new job's storage prefix.

Env vars (set on Railway scout service):
  SUPABASE_URL                 — same project as tools-hub
  SUPABASE_SERVICE_ROLE_KEY    — service-role key (not the anon key)
"""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

BUCKET = "tool-inputs"
TOOLS_ORIGIN = os.environ.get("TOOLS_ORIGIN", "https://tools.ranomics.com")

# The tools a Scout result can be handed off TO. Three surfaces have to
# agree on this set or a user is sent on a round trip that dead-ends:
# the POST gate (``scout/routes.py::handoff_to_tool``), the picker the
# user actually chooses from (``templates/scout/feasibility.html``), and
# the pilot card's "its results hand the target and the residues back
# into this form" clause (``blueprints/tools.py::_pilot_context``).
#
# It lives HERE, in the leaf module, rather than in ``scout/routes.py``,
# so ``blueprints/tools.py`` can read it without importing the whole
# routes module — a hand-copied second list in the tools blueprint is
# exactly how the card once came to promise a handoff for rfdiffusion
# while this set did not hold it.
# tests/test_pilot_recipes.py::TestHotspotDeflection locks all three.
#
# Membership test, applied per tool: its form has a target-structure
# upload the staged PDB can replace, a target-chain field, and a field
# for the residues. rfdiffusion and iggm both meet it and were both
# missing, so both sent the user off to copy the numbers across by
# hand — iggm's ``validate()`` (tools/iggm/__init__.py) REFUSES a
# submit that names no epitope, so for iggm that copy was mandatory.
# esmfold2-design and opendde are excluded because
# they take sequences and have no target upload at all; boltz2 is
# excluded because it folds a binder the Scout user does not have yet.
#
# The per-tool field name for the residues is NOT uniform: iggm's form
# calls it ``epitope`` (the ``name="epitope"`` input in
# templates/tools/iggm_form.html), everything
# here calls it ``hotspot_residues``. blueprints/tools.py::tool_form
# maps it; tests/test_scout_handoff_prefill.py locks every member.
VALID_HANDOFF_TOOLS = frozenset(
    {
        "rfantibody",
        "bindcraft",
        "pxdesign",
        "boltzgen",
        "rfdiffusion",
        "iggm",
        # rfd4 meets this set's own membership test and was simply absent:
        # its form has ``target_pdb``, ``target_chain`` and
        # ``hotspot_residues`` (templates/tools/rfd4_form.html), and its
        # ``validate`` REFUSES a submit with no hotspots
        # (tools/rfd4/__init__.py), which is exactly what Scout supplies. The
        # reasons above cover esmfold2-design, opendde and boltz2 and say
        # nothing about rfd4, so this was an oversight rather than a decision
        # (docs/scoping/BINDER-CAMPAIGN-SCOPE-2026-12-07.md section 2.4).
        "rfd4",
        "germinal",
        "mosaic",
    }
)


def _get_service_client():
    """Return a Supabase client authed with the service-role key, or None."""
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not key:
        logger.warning(
            "SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY not set — "
            "handoff unavailable."
        )
        return None
    try:
        from supabase import create_client  # noqa: PLC0415
        from shared.supabase_client import _client_options  # noqa: PLC0415

        # Bound the PostgREST/Storage timeout (and inherit the HTTP/1.1 patch)
        # so a stalled scout read cannot pin a worker for the 120s library
        # default — the 2026-06-10 worker-wedge class. Matches shared.credits.
        return create_client(url, key, options=_client_options())
    except Exception:
        logger.warning("Could not create service-role client.", exc_info=True)
        return None


def resolve_user_id(email: str) -> Optional[str]:
    """Look up a Supabase Auth user by email. Returns UUID string or None."""
    if not email:
        return None
    client = _get_service_client()
    if client is None:
        return None
    try:
        from shared.auth import find_auth_user_by_email  # noqa: PLC0415

        user = find_auth_user_by_email(client, email)
        if user is None:
            return None
        uid = getattr(user, "id", None) or (
            user.get("id") if isinstance(user, dict) else None
        )
        return str(uid) if uid else None
    except Exception:
        logger.warning("Could not resolve user id for %s", email, exc_info=True)
    return None


def stage_pdb(
    *,
    user_id: str,
    handoff_id: str,
    pdb_path: Path,
    filename: str = "input.pdb",
) -> Optional[str]:
    """Upload ``pdb_path`` into the shared tool-inputs bucket as PDB bytes.

    If ``pdb_path`` is an mmCIF file (``.cif`` / ``.mmcif``), it is converted
    to PDB bytes via :func:`shared.pdb_inspect.convert_cif_to_pdb_bytes` so
    downstream reuse preflight and PDB-only tool pipelines work seamlessly.
    Returns the storage object path, or None on failure. The path is
    chosen so tools-hub's RLS owner-prefix match still holds when the
    service client later copies the file into the new job's prefix.
    """
    client = _get_service_client()
    if client is None:
        return None
    if not pdb_path.is_file():
        logger.warning("Scout PDB missing at %s", pdb_path)
        return None
    try:
        data = pdb_path.read_bytes()
    except Exception:
        logger.warning("Could not read PDB at %s", pdb_path, exc_info=True)
        return None
    if pdb_path.suffix.lower() in (".cif", ".mmcif"):
        try:
            from shared.pdb_inspect import (  # noqa: PLC0415
                CifConversionError,
                convert_cif_to_pdb_bytes,
            )

            data = convert_cif_to_pdb_bytes(data, pdb_path.name)
            if filename.lower().endswith((".cif", ".mmcif")):
                filename = f"{Path(filename).stem}.pdb"
        except CifConversionError as exc:
            logger.warning(
                "Could not convert Scout mmCIF %s to PDB: %s", pdb_path, exc
            )
            return None
        except Exception:
            logger.warning(
                "Unexpected error converting Scout mmCIF %s to PDB",
                pdb_path,
                exc_info=True,
            )
            return None
    object_path = f"{user_id}/scout-handoff-{handoff_id}/{filename}"
    try:
        bucket = client.storage.from_(BUCKET)
        bucket.upload(
            path=object_path,
            file=data,
            file_options={
                "content-type": "chemical/x-pdb",
                "upsert": "true",
            },
        )
    except Exception:
        logger.warning(
            "Failed to upload Scout PDB to %s", object_path, exc_info=True
        )
        return None
    return object_path


def create_handoff(
    *,
    user_email: str,
    scout_job_id: str,
    target_chain: str,
    hotspot_residues: list[int],
    scout_epitope_id: Optional[str] = None,
    pdb_path: Optional[Path] = None,
) -> Optional[str]:
    """Full end-to-end: upload PDB, insert handoff row, return its id.

    Returns None on any failure; caller surfaces a generic error.
    """
    user_id = resolve_user_id(user_email)
    if not user_id:
        logger.warning("scout handoff failed: user_unresolved")
        return None

    handoff_id = str(uuid.uuid4())
    # Prefer the caller-supplied (already confined) path. Otherwise derive
    # one from scout_job_id, but only after UUID-validating + safe_join'ing
    # it so a malicious id cannot traverse out of tmp/ (defence in depth —
    # the route already validates + ownership-checks before calling here).
    if pdb_path is not None:
        path = pdb_path
    else:
        from scout.jobs import safe_job_dir  # noqa: PLC0415

        job_dir = safe_job_dir(scout_job_id)
        if job_dir is None:
            logger.warning("scout handoff failed: job_dir_invalid")
            return None
        path = job_dir / "input.pdb"
        if not path.is_file():
            for ext in (".cif", ".mmcif"):
                candidate = job_dir / f"input{ext}"
                if candidate.is_file():
                    path = candidate
                    break
    staged_filename = (
        f"{path.stem}.pdb"
        if path.suffix.lower() in (".cif", ".mmcif")
        else path.name
    )
    storage_path = stage_pdb(
        user_id=user_id,
        handoff_id=handoff_id,
        pdb_path=path,
    )
    if not storage_path:
        logger.warning("scout handoff failed: stage_pdb")
        return None

    client = _get_service_client()
    if client is None:
        logger.warning("scout handoff failed: no_service_client")
        return None
    row = {
        "id": handoff_id,
        "user_id": user_id,
        "pdb_storage_path": storage_path,
        "pdb_filename": staged_filename,
        "target_chain": (target_chain or "A").strip() or "A",
        "hotspot_residues": list(hotspot_residues or []),
        "scout_job_id": scout_job_id,
        "scout_epitope_id": scout_epitope_id,
    }
    try:
        response = client.table("scout_handoffs").insert(row).execute()
        rows = list(getattr(response, "data", None) or [])
        if not rows:
            logger.warning("scout handoff failed: insert_returned_no_rows")
            return None
    except Exception:
        logger.warning(
            "scout handoff failed: insert_raised", exc_info=True
        )
        return None
    return handoff_id


def _tools_origin() -> str:
    """Resolve TOOLS_ORIGIN dynamically so runtime env updates take effect."""
    env_val = os.environ.get("TOOLS_ORIGIN")
    origin = env_val if env_val is not None and env_val.strip() else TOOLS_ORIGIN
    return (origin or "https://tools.ranomics.com").strip().rstrip("/")


def handoff_redirect_url(tool_slug: str, handoff_id: str) -> str:
    """Build the tools-hub URL the browser is redirected to."""
    return f"{_tools_origin()}/tools/{tool_slug}?handoff={handoff_id}"


def campaign_redirect_url(handoff_id: str) -> str:
    """The binder campaign screen for a staged handoff.

    The same staged row and the same ``?handoff=`` argument as
    :func:`handoff_redirect_url`; the difference is that the campaign screen
    asks which SHAPE of binder the customer wants and then which designer,
    so the Scout POST names no tool (blueprints/chains.py::binder_campaign).
    """
    return f"{_tools_origin()}/binder-campaign?handoff={handoff_id}"
