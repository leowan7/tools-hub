"""Unified tool catalog for the homepage tile grid and the /tools page.

Extracted verbatim from ``app.py`` (blueprint refactor, Commit 0). Consumed by
``index`` (homepage) and ``tools_comparison`` (``/tools``), which land in
different blueprints, so the catalog lives in a shared leaf both can import.
"""

from flask import url_for

from shared.feature_flags import tool_enabled
from shared.tool_meta import meta_for
from tools import base as tool_base

# Static taglines for the hardcoded (non-adapter) tools. These two tools
# are not part of the GPU tool_base registry, so they are added to the
# catalog directly.
#
# NOTE (blueprint refactor): the "developability" endpoint value becomes
# "tools.developability" when that standalone route moves into the tools
# blueprint (Commit 7). "scout.index" is already blueprint-qualified.
#
# The Yeast Display Library Planner was delisted 2026-08-17 and then
# RETIRED 2026-09-30, both at Leo's request. Dropping its entry here is
# what removed the tile from the homepage and /tools; the retirement
# then emptied the tool itself. Its two endpoints now only 301 to /tools
# (blueprints/tools.py::library_planner, ::library_planner_plan;
# tests/test_library_planner_retired.py), kept registered rather than
# 404ed because callouts on ranomics.com still point at the URL. No job
# history depends on it: planning never wrote a tool_jobs row, and a
# census on 2026-09-30 found 0 rows for any 'librar*' slug.
_HARDCODED_TOOLS: tuple[dict, ...] = (
    {
        "slug": "epitope-scout",
        "name": "Epitope Scout",
        "tagline": (
            "Score a target's surface for binder-design feasibility "
            "before committing GPU time."
        ),
        "comparison_one_liner": (
            "Pick Epitope Scout first to identify candidate epitopes "
            "and per-dimension feasibility for any target."
        ),
        "category": "Check if my target is a good one to bind",
        "paper_citation": "—",
        "paper_url": "",
        "github_url": "",
        "endpoint": "scout.index",
        "external": False,
        "status": "live",
    },
    {
        "slug": "developability",
        "name": "Binder Developability Scout",
        "tagline": (
            "Flag developability liabilities in antibody and nanobody "
            "sequences before you order them."
        ),
        "comparison_one_liner": (
            "Pick Developability Scout when you have a sequence and "
            "need a quick liability scan (CDR length, hydrophobic "
            "patches, charge balance, isoelectric point)."
        ),
        "category": "See if a binder will hold up in the lab",
        "paper_citation": "—",
        "paper_url": "",
        "github_url": "",
        "endpoint": "tools.developability",
        "external": False,
        "status": "live",
    },
)


# Maps each GPU tool slug to a workflow-stage category. All binder and
# antibody scaffold designers share one design bucket so the catalog
# reads as scope -> design -> sequence -> predict -> QC. (An earlier
# revision split the designers into per-scaffold subsections; that was
# reverted back to the single bucket.)
#
# The band labels are written as the task a bench biologist has, not as
# the pipeline stage a computational scientist would name. They are the
# literal section headings on the homepage and /tools, and they are also
# the keys of ``shared.category_glyphs._CATEGORY_GLYPHS`` -- renaming one
# without the other silently drops the glyph, so tests/test_tool_categories.py
# asserts every band still resolves one.
# A slug may carry its band before it carries a ``register(adapter)``
# call: ``_build_tools_catalog`` reads the live registry, so an entry for
# an unregistered slug renders nothing and only takes effect at
# registration. ``rfd4`` was in that state until step 7A registered it;
# no slug is today, and tests/test_tool_categories.py::UNREGISTERED_SLUGS
# -- the exception list that named it -- is empty, which
# test_the_unregistered_exception_list_is_still_true keeps honest.
_TOOL_CATEGORIES: dict[str, str] = {
    "rfdiffusion": "Make new binders for my target",
    "bindcraft": "Make new binders for my target",
    "pxdesign": "Make new binders for my target",
    "rfantibody": "Make new binders for my target",
    "esmfold2-design": "Make new binders for my target",
    "boltzgen": "Make new binders for my target",
    "iggm": "Make new binders for my target",
    "proteina": "Make new binders for my target",
    "rfd4": "Make new binders for my target",
    "germinal": "Make new binders for my target",
    "mosaic": "Make new binders for my target",
    "mpnn": "Choose sequences for a structure I already have",
    "af2": "Predict or check a 3D structure",
    "colabfold": "Predict or check a 3D structure",
    "esmfold": "Predict or check a 3D structure",
    "boltz2": "Predict or check a 3D structure",
    "opendde": "Predict or check a 3D structure",
}


# Display order for the catalog bands, shared by the homepage and
# /tools so the two can never drift apart. "Other" is the
# ``_build_tools_catalog`` fallback for a slug with no category; it stays
# last so a miscategorised tool is still visible rather than dropped.
CATEGORY_ORDER: tuple[str, ...] = (
    "Check if my target is a good one to bind",
    "Make new binders for my target",
    "Choose sequences for a structure I already have",
    "Predict or check a 3D structure",
    "See if a binder will hold up in the lab",
    "Other",
)

# The band whose tools take a TARGET structure and design something new
# against it. Named here because it is read outside the catalog: the
# cross-tool handoff on a results page (``blueprints/jobs.py::job_detail``
# builds ``send_target_tools``) keeps exactly this band and drops the rest,
# so renaming the string in one place and not the other would silently
# empty that list. It is one of the category VALUES ``_TOOL_CATEGORIES``
# above stamps on a slug, and a member of ``CATEGORY_ORDER`` just above;
# both spellings are held together by
# ``test_the_target_design_band_is_a_real_category`` in
# tests/test_results_reuse_target_tools.py.
TARGET_DESIGN_CATEGORY = "Make new binders for my target"


def designs_against_a_target(slug: str) -> bool:
    """True when ``slug`` designs something new against a target structure,
    rather than predicting, folding or re-sequencing a structure it is handed.

    Reads ``_TOOL_CATEGORIES`` rather than a second hand-kept list, so a tool
    added to that band is offered by every consumer at once. A slug with no
    category is False: ``_build_tools_catalog``'s fallback for one is
    "Other", and "Other" is not this band.
    """
    return _TOOL_CATEGORIES.get(slug) == TARGET_DESIGN_CATEGORY


def group_catalog(catalog: list[dict]) -> list[tuple[str, list[dict]]]:
    """Group a catalog into ordered ``(band, tools)`` pairs.

    Bands with no members are dropped, so an all-flags-off deployment
    renders nothing rather than a run of empty headings.
    """
    grouped: list[tuple[str, list[dict]]] = []
    for category in CATEGORY_ORDER:
        members = [t for t in catalog if t.get("category") == category]
        if members:
            grouped.append((category, members))
    return grouped


def _build_tools_catalog() -> list[dict]:
    """Return the unified tool catalog used by the homepage tile grid
    and the ``/tools`` discovery page.

    Each entry includes display name, tagline, category, route, and
    runtime bands so a single template can render the tile layout, the
    comparison matrix, and the homepage cards from one source of truth.
    Hardcoded tools (Epitope Scout, Developability) are included
    regardless of feature flags; GPU adapters are filtered through
    ``tool_enabled`` so a flag-off tool stays invisible to the catalog.
    """
    catalog: list[dict] = []

    # Hardcoded tools (not part of tool_base registry). External Scout
    # link is resolved at request time so the URL adapts to the current
    # host (covers local dev vs production).
    for entry in _HARDCODED_TOOLS:
        item = dict(entry)
        endpoint = item.pop("endpoint", None)
        try:
            item["route"] = url_for(endpoint) if endpoint else "#"
        except Exception:  # noqa: BLE001 — outside request context
            item["route"] = "#"
        catalog.append(item)

    # GPU adapters (flag-gated).
    for adapter in tool_base.all_adapters():
        if not tool_enabled(adapter.slug):
            continue

        # meta_for(), not a raw-slug import path: package dirs use
        # underscores and ``esmfold2-design`` does not, so interpolating
        # the slug here raised ImportError and silently gave that tool no
        # metadata on the homepage catalog. Fifth and last call site.
        meta = meta_for(adapter.slug)

        display_name = adapter.label.split("—")[0].strip() or adapter.label
        try:
            route = url_for("tools.tool_form", tool=adapter.slug)
        except Exception:  # noqa: BLE001
            route = f"/tools/{adapter.slug}"

        catalog.append(
            {
                "slug": adapter.slug,
                "name": display_name,
                "tagline": adapter.blurb,
                "comparison_one_liner": getattr(
                    meta, "comparison_one_liner", "—"
                ) if meta is not None else "—",
                "category": _TOOL_CATEGORIES.get(adapter.slug, "Other"),
                "paper_citation": getattr(
                    meta, "paper_citation", "—"
                ) if meta is not None else "—",
                "paper_url": getattr(
                    meta, "paper_url", ""
                ) if meta is not None else "",
                "github_url": getattr(
                    meta, "github_url", ""
                ) if meta is not None else "",
                "route": route,
                "external": False,
                "status": "live",
            }
        )

    return catalog


def _short_name_for_label(label: str) -> str:
    """Return the algorithm name only — strip any 'X — descriptor' tail.

    Accepts em-dash ('—'), double-dash ('--'), or bare label. Used
    in SEO titles and h1s so the page leads with the searchable
    algorithm name rather than the full marketing label.
    """
    for sep in (" — ", " -- ", " – "):
        if sep in label:
            return label.split(sep, 1)[0].strip()
    return label.strip()
