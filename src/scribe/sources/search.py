"""
search.py — Run every search on every source, merge, and keep only recent papers.

search(queries, max_results, provider, max_age_days, drop_undated, source_options)
    → list of dicts: url, title, snippet, published_date, source_query, content,
      source, pdf_url, citations, venue
Raises SearchFailedError only when every query failed on every source
(finding nothing is not a failure).
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

from scribe.sources.providers import create_search_provider, recency_cutoff

logger = logging.getLogger(__name__)

__all__ = ["SearchFailedError", "filter_by_recency", "parse_published_date", "recency_cutoff", "search"]


class SearchFailedError(RuntimeError):
    """Every query failed on every source (as opposed to finding nothing)."""


_RELATIVE_DATE_RE = re.compile(r"(\d+|an?)\s+(minute|hour|day|week|month|year)s?\s+ago")


def parse_published_date(value: object, today: date | None = None) -> date | None:
    """ISO 8601, RFC 2822, "Dec 5, 2026" or "3 days ago" → date; None if unknown."""
    if not value:
        return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        pass
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    m = _RELATIVE_DATE_RE.fullmatch(text.lower())
    if m:
        n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
        days = {"minute": 0, "hour": 0, "day": n, "week": 7 * n, "month": 30 * n, "year": 365 * n}
        return (today or date.today()) - timedelta(days=days[m.group(2)])
    return None


def filter_by_recency(results: list[dict], cutoff: date | None, drop_undated: bool = False) -> list[dict]:
    """Drop results published before *cutoff* (undated ones only with *drop_undated*)."""
    if cutoff is None:
        return results
    kept = []
    for r in results:
        published = parse_published_date(r.get("published_date"))
        if (published is None and drop_undated) or (published is not None and published < cutoff):
            continue
        kept.append(r)
    if len(kept) < len(results):
        logger.info("Recency filter (since %s): kept %d of %d", cutoff, len(kept), len(results))
    return kept


def search(
    queries: list[str],
    max_results: int,
    provider: str | list[str] = "arxiv",
    max_age_days: int | None = None,
    drop_undated: bool = False,
    source_options: dict | None = None,
) -> list[dict]:
    if not queries:
        return []
    source = create_search_provider(provider, max_age_days=max_age_days, source_options=source_options)
    seen: set[str] = set()
    merged: list[dict] = []
    failures: list[str] = []
    succeeded = 0
    for query in queries:
        try:
            results = source.search(query, max_results)
        except Exception as exc:  # noqa: BLE001 — one bad query must not stop the rest
            failures.append(f"{query!r}: {exc}")
            continue
        if getattr(source, "last_all_failed", False):
            failures.extend(getattr(source, "last_errors", None) or [f"{query!r}: failed"])
            continue
        succeeded += 1
        added = 0
        for r in results:
            if not r.url or r.url in seen:
                continue
            seen.add(r.url)
            merged.append({
                "url": r.url, "title": r.title, "snippet": r.snippet,
                "published_date": r.published_date, "source_query": r.source_query or query,
                "content": r.content, "source": r.source, "pdf_url": r.pdf_url,
                "citations": r.citations,
                "venue": r.venue or ("arXiv" if r.source == "arxiv" else None),
            })
            added += 1
        logger.info("Query %r: %d new results (total %d)", query, added, len(merged))

    if not succeeded:
        raise SearchFailedError("All searches failed: " + "; ".join(dict.fromkeys(failures))[:1000])
    if failures:
        logger.warning("%d search failure(s), continuing: %s", len(failures), "; ".join(failures)[:500])
    return filter_by_recency(merged, recency_cutoff(max_age_days), drop_undated)
