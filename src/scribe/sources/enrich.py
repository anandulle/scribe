"""
enrich.py — Add journal impact, research-group strength and citations to papers.

Uses the free OpenAlex API in a few batched calls (no key):

1. works by DOI        → journal, citations, authors + institutions
2. sources (journals)  → 2-year mean citedness (an impact-factor-like number),
                         damped for journals without a long track record (h-index)
3. authors             → h-index of the senior (last) and first author

Sets on each item (when found): ``venue``, ``venue_impact``, ``senior_author``,
``senior_h_index``, ``institutions``, ``citations``.  Papers without a DOI, or
not yet in OpenAlex, are simply left as they are.  Never raises.
"""

from __future__ import annotations

import logging
import os
import re

import httpx

logger = logging.getLogger(__name__)

_API = "https://api.openalex.org"
_BATCH = 50
# A journal's 2-year citedness can be inflated by a handful of hugely cited
# papers in a small or new journal.  Trust it in proportion to the journal's
# track record: full trust at h-index >= _TRUSTED_H, otherwise pulled toward
# a typical journal's value (_PRIOR_IMPACT).
_TRUSTED_H = 150
_PRIOR_IMPACT = 3.0


def adjusted_impact(two_year: float, h_index: int | None) -> float:
    if not isinstance(h_index, (int, float)) or h_index <= 0:
        return float(two_year)
    trust = min(1.0, float(h_index) / _TRUSTED_H)
    return float(two_year) * trust + _PRIOR_IMPACT * (1 - trust)


_DOI_RE = re.compile(r"10\.\d{4,9}/\S+", re.I)


def doi_of(item: dict) -> str:
    for key in ("doi", "url"):
        m = _DOI_RE.search(str(item.get(key) or ""))
        if m:
            return m.group(0).rstrip(".,;)").lower()
    return ""


def _short_id(url: str | None) -> str:
    return (url or "").rsplit("/", 1)[-1]


def _get(client: httpx.Client, path: str, params: dict, mailto: str | None) -> list[dict]:
    if mailto:
        params = {**params, "mailto": mailto}
    # Optional free key (https://help.openalex.org/api/authentication/): its own daily budget.
    if os.environ.get("OPENALEX_API_KEY"):
        params = {**params, "api_key": os.environ["OPENALEX_API_KEY"]}
    for attempt in (1, 2):
        try:
            r = client.get(f"{_API}/{path}", params=params)
            r.raise_for_status()
            return r.json().get("results") or []
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                logger.warning("OpenAlex %s lookup failed: %s", path, exc)
    return []


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def enrich(items: list[dict], mailto: str | None = None, timeout: float = 30) -> list[dict]:
    """Add impact information to *items* in place; returns *items*."""
    by_doi: dict[str, list[dict]] = {}
    for it in items:
        d = doi_of(it)
        if d:
            by_doi.setdefault(d, []).append(it)
    if not by_doi:
        return items

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        works: list[dict] = []
        for chunk in _chunks(list(by_doi), _BATCH):
            works += _get(client, "works", {
                "filter": "doi:" + "|".join(chunk),
                "select": "doi,cited_by_count,primary_location,authorships",
                "per-page": _BATCH,
            }, mailto)

        source_ids: set[str] = set()
        author_ids: set[str] = set()
        info: dict[str, dict] = {}
        for w in works:
            d = doi_of({"doi": w.get("doi")})
            if not d:
                continue
            src = ((w.get("primary_location") or {}).get("source")) or {}
            auths = w.get("authorships") or []
            senior = next((a for a in reversed(auths) if a.get("author_position") == "last"),
                          auths[-1] if auths else None)
            insts: list[str] = []
            for a in [senior] + auths[:1]:
                for inst in (a or {}).get("institutions") or []:
                    name = inst.get("display_name")
                    if name and name not in insts:
                        insts.append(name)
            entry = {
                "venue": src.get("display_name") or "",
                "source_id": _short_id(src.get("id")),
                "citations": w.get("cited_by_count"),
                "senior_author": ((senior or {}).get("author") or {}).get("display_name") or "",
                "senior_id": _short_id(((senior or {}).get("author") or {}).get("id")),
                "institutions": insts[:2],
            }
            info[d] = entry
            if entry["source_id"]:
                source_ids.add(entry["source_id"])
            if entry["senior_id"]:
                author_ids.add(entry["senior_id"])

        impact: dict[str, float] = {}
        raw_impact: dict[str, float] = {}
        for chunk in _chunks(sorted(source_ids), _BATCH):
            for s in _get(client, "sources", {"filter": "openalex:" + "|".join(chunk),
                                              "select": "id,summary_stats", "per-page": _BATCH}, mailto):
                stats = s.get("summary_stats") or {}
                v = stats.get("2yr_mean_citedness")
                if isinstance(v, (int, float)):
                    sid = _short_id(s.get("id"))
                    raw_impact[sid] = float(v)
                    impact[sid] = adjusted_impact(float(v), stats.get("h_index"))

        h_index: dict[str, int] = {}
        for chunk in _chunks(sorted(author_ids), _BATCH):
            for a in _get(client, "authors", {"filter": "openalex:" + "|".join(chunk),
                                              "select": "id,summary_stats", "per-page": _BATCH}, mailto):
                v = (a.get("summary_stats") or {}).get("h_index")
                if isinstance(v, int):
                    h_index[_short_id(a.get("id"))] = v

    n = 0
    for d, entry in info.items():
        for it in by_doi.get(d, []):
            n += 1
            old = str(it.get("venue") or "")
            # OpenAlex spells journals in Title Case; PubMed often doesn't.
            if entry["venue"] and (not old or old.lower() == entry["venue"].lower()
                                   or old.lower() in {"arxiv", "europe pmc", "pubmed"}):
                it["venue"] = entry["venue"]
            if entry["source_id"] in impact:
                it["venue_impact"] = round(impact[entry["source_id"]], 1)
                it["venue_impact_raw"] = round(raw_impact[entry["source_id"]], 1)
            if entry["senior_author"]:
                it["senior_author"] = entry["senior_author"]
            if entry["senior_id"] in h_index:
                it["senior_h_index"] = h_index[entry["senior_id"]]
            if entry["institutions"]:
                it["institutions"] = entry["institutions"]
            c = entry["citations"]
            if isinstance(c, int) and c > int(it.get("citations") or 0):
                it["citations"] = c
    logger.info("Impact info found for %d of %d paper(s)", n, len(items))
    return items
