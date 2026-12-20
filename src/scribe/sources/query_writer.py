"""
query_writer.py — Turn a broad topic ("precision oncology") into specific searches.

You give only broad headings.  The AI writes ``auto_queries.count`` short
searches per heading, deliberately covering sub-areas and nearby emerging
directions you might not think to search for (e.g. liquid biopsy, ctDNA,
tumor-agnostic therapy for precision oncology).

The searches are saved in ``<data dir>/auto_queries.json`` and reused until
they are ``refresh_days`` old, so this costs one short AI call per topic per
week, and your search coverage stays stable from day to day.  If the AI fails,
the last saved searches (or just the topic itself) are used.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path

from scribe.processing.llm_utils import extract_json

logger = logging.getLogger(__name__)

_SYSTEM = (
    "You are an expert research librarian covering every scientific and scholarly field. "
    "You respond with valid JSON only."
)


def build_prompt(topic: str, count: int) -> str:
    return (
        f'A researcher wants to follow all new scientific papers on the broad area: "{topic}".\n\n'
        f"Write {count} search queries for literature databases (OpenAlex, arXiv, PubMed, Europe PMC) that together cover this area well: its main sub-areas AND "
        "closely related or emerging directions the researcher might not think to search "
        "for (specific methods, technologies, data types, applications).\n\n"
        "Rules:\n"
        "- 2 to 5 words each, plain keywords (no quotes, no AND/OR, no years)\n"
        "- every query must stay inside the area on its own: include a word that ties "
        f'it to "{topic}" (for example its subject, system or field), so a database '
        "search returns only papers from this area\n"
        "- each query about a clearly different sub-area; do not start every query "
        "with the same words, and do not just repeat the area name\n"
        '- "anchor": the ONE keyword every paper in this area would mention '
        '(e.g. "qubit" for quantum computing, "inflation" for monetary policy)\n\n'
        'Return only: {"anchor": "...", "queries": ["...", "..."]}'
    )


# Words that already tie a query to a domain, so no anchor is appended. These two families only apply
# when the topic itself uses such words (oncology, histopathology ...); other fields never get them.
_SYNONYMS = {
    "cancer": ("cancer", "tumor", "tumour", "oncolog", "carcinom", "neoplas", "malignan",
               "leukemi", "lymphoma", "melanoma", "glioma", "sarcoma", "metasta"),
    "pathology": ("patholog", "histolog", "histopath", "whole slide", "wsi", "h&e", "biopsy"),
}
_GENERIC = {"ai", "in", "of", "and", "for", "the", "a", "with", "on", "to", "using",
            "multi", "omics", "multiomics", "machine", "learning", "deep", "data"}


def _anchor_terms(topic: str, anchor: str) -> tuple[str, ...]:
    words = [w for w in re.findall(r"[a-z0-9&]+", f"{topic} {anchor}".lower())
             if w not in _GENERIC and len(w) > 2]
    terms = list(words)
    for w in words:
        for key, syns in _SYNONYMS.items():
            if w.startswith(key[:6]) or any(w.startswith(x) for x in syns):
                terms += syns
    return tuple(dict.fromkeys(terms))


def anchored(query: str, topic: str, anchor: str) -> str:
    """Append the anchor word when *query* has nothing tying it to the topic."""
    terms = _anchor_terms(topic, anchor)
    low = query.lower()
    if not terms or any(t in low for t in terms):
        return query
    return f"{query} {(anchor or '').strip() or _fallback_anchor(topic)}".strip()


def _fallback_anchor(topic: str) -> str:
    """Domain word for *topic* when the AI gave none: 'cancer' for oncology, etc."""
    words = [w for w in re.findall(r"[a-z0-9]+", topic.lower()) if w not in _GENERIC]
    for w in words:
        for key, syns in _SYNONYMS.items():
            if any(w.startswith(x) for x in syns):
                return key
    return words[-1] if words else ""


def _clean(raw: object, count: int, topic: str, anchor: str = "") -> list[str]:
    if not isinstance(raw, list):
        return []
    anchor = " ".join(re.sub(r"[^\w\s-]", " ", str(anchor or "")).split()[:2])
    out: list[str] = []
    seen = {topic.lower().strip()}
    for q in raw:
        q = re.sub(r'["“”()]|\b(AND|OR|NOT)\b', " ", str(q or ""))
        q = " ".join(q.split()).strip(" .,;:-")
        q = anchored(q, topic, anchor) if q else q
        if not q or len(q.split()) > 8 or q.lower() in seen:
            continue
        seen.add(q.lower())
        out.append(q)
    return out[:count]


def write_queries(topic: str, client, count: int) -> list[str]:
    """Ask the LLM for *count* searches. Returns [] on failure."""
    try:
        raw = client.generate(prompt=build_prompt(topic, count), system=_SYSTEM)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not write searches for %r: %s", topic, exc)
        return []
    parsed = extract_json(raw) or {}
    if isinstance(parsed, dict):
        return _clean(parsed.get("queries"), count, topic, parsed.get("anchor") or "")
    return _clean(parsed, count, topic)


def _load(cache: Path) -> dict:
    try:
        return json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def get_queries(
    topic: str,
    base_queries: list[str],
    client,
    cfg: dict,
    cache: Path,
    today: date | None = None,
    refresh: bool = False,
) -> list[str]:
    """Your own searches first, then the AI-written ones (cached)."""
    today = today or date.today()
    base = [q for q in dict.fromkeys(base_queries or [topic]) if q]
    if not cfg.get("enabled", True):
        return base

    data = _load(cache)
    entry = data.get(topic) or {}
    age = None
    try:
        age = (today - date.fromisoformat(entry.get("date", ""))).days
    except ValueError:
        pass
    max_age = int(cfg.get("refresh_days", 7) or 0)
    count = int(cfg.get("count", 6) or 6)

    auto = list(entry.get("queries") or [])
    if refresh or not auto or age is None or age >= max_age or len(auto) < min(count, 3):
        fresh = write_queries(topic, client, count)
        if fresh:
            auto = fresh
            data[topic] = {"date": today.isoformat(), "queries": auto}
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data, indent=2), encoding="utf-8")
            logger.info("Wrote %d new searches for %r: %s", len(auto), topic, "; ".join(auto))
        elif auto:
            logger.info("Keeping last saved searches for %r", topic)
    seen = {q.lower() for q in base}
    return base + [q for q in auto if q.lower() not in seen]
