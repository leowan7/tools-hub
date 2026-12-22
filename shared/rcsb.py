"""RCSB keyword search and entry download for the target-prep page."""

from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urljoin

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util.url import parse_url as _urllib3_parse_url

from scout.epitope_db import RCSB_SEARCH_URL

logger = logging.getLogger(__name__)

RCSB_GRAPHQL_URL = "https://data.rcsb.org/graphql"
PDB_ID_RE = re.compile(r"^[A-Za-z0-9]{4}$")

_TITLES_QUERY = (
    "query($ids:[String!]!){entries(entry_ids:$ids){rcsb_id struct{title}}}"
)


def search_entries(query: str, rows: int = 10) -> Optional[list[dict]]:
    """Full-text RCSB search. ``[{"id", "title"}]``, or None when RCSB fails."""
    body = {
        "query": {
            "type": "terminal",
            "service": "full_text",
            "parameters": {"value": query},
        },
        "return_type": "entry",
        "request_options": {"paginate": {"start": 0, "rows": rows}},
    }
    try:
        resp = requests.post(RCSB_SEARCH_URL, json=body, timeout=15)
        # This endpoint answers 204 with no body when nothing matches (measured
        # live on a different query: the 204 branch in scout/epitope_db.py).
        if resp.status_code == 204:
            return []
        resp.raise_for_status()
        ids = [r["identifier"] for r in resp.json().get("result_set", [])]
    except Exception:  # noqa: BLE001
        logger.warning("RCSB search failed for %r", query, exc_info=True)
        return None
    if not ids:
        return []

    titles: dict[str, str] = {}
    try:
        resp = requests.post(
            RCSB_GRAPHQL_URL,
            json={"query": _TITLES_QUERY, "variables": {"ids": ids}},
            timeout=15,
        )
        resp.raise_for_status()
        for e in (resp.json().get("data") or {}).get("entries") or []:
            titles[e["rcsb_id"]] = ((e.get("struct") or {}).get("title")) or ""
    except Exception:  # noqa: BLE001 - ids without titles are still usable
        logger.warning("RCSB title lookup failed", exc_info=True)
    return [{"id": i, "title": titles.get(i, "")} for i in ids]


class EntryTooLarge(Exception):
    pass


_RCSB_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RCSB_MAX_REDIRECTS = 3
_DNS_HOST_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*$")


def _is_allowed_rcsb_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    # Reject backslashes and whitespace/controls so urllib.parse vs urllib3
    # authority parsing can never diverge (e.g. https://evil.com\.rcsb.org/).
    if "\\" in url or any(c <= "\x20" or "\x7f" <= c <= "\x9f" for c in url):
        return False
    try:
        parsed = _urllib3_parse_url(url)
        port = parsed.port
    except (LocationParseError, ValueError):
        return False
    if (parsed.scheme or "").lower() != "https":
        return False
    if parsed.auth is not None or "@" in url.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]:
        return False
    host = (parsed.host or "").lower()
    if not host or not _DNS_HOST_RE.match(host):
        return False
    if host != "files.rcsb.org" and not host.endswith(".rcsb.org"):
        return False
    if port not in (None, 443):
        return False
    return True


def fetch_entry(pdb_id: str, size_cap: int) -> Optional[tuple[bytes, str]]:
    """Download ``pdb_id`` as .pdb, falling back to .cif.

    Returns ``(data, filename)``, or None when RCSB has neither. Raises
    ``EntryTooLarge`` past ``size_cap`` bytes; the body is streamed so an
    oversized entry is never read whole.
    """
    pdb_id = (pdb_id or "").strip().upper()
    if not PDB_ID_RE.match(pdb_id):
        return None
    for ext in (".pdb", ".cif"):
        url = f"https://files.rcsb.org/download/{pdb_id}{ext}"
        try:
            current = url
            chunks: list[bytes] = []
            total = 0
            fetched = False
            for _ in range(_RCSB_MAX_REDIRECTS + 1):
                if not _is_allowed_rcsb_url(current):
                    logger.warning("RCSB download refused redirect to %r", current)
                    break
                with requests.get(
                    current, timeout=30, stream=True, allow_redirects=False
                ) as resp:
                    if resp.status_code in _RCSB_REDIRECT_STATUSES:
                        headers = getattr(resp, "headers", None) or {}
                        loc = headers.get("Location") or headers.get("location")
                        if not isinstance(loc, str) or not loc.strip():
                            break
                        current = urljoin(current, loc.strip())
                        continue
                    if resp.status_code != 200:
                        break
                    for chunk in resp.iter_content(65536):
                        total += len(chunk)
                        if total > size_cap:
                            raise EntryTooLarge(pdb_id)
                        chunks.append(chunk)
                    fetched = True
                    break
        except EntryTooLarge:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("RCSB download failed: %s", url, exc_info=True)
            continue
        if fetched and total:
            return b"".join(chunks), f"{pdb_id}{ext}"
    return None
