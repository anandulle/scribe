"""
field_profile.py — Learn what the best-known work in a field is, then use it to find and rank new papers.

You give a broad field ("precision oncology"). Optionally you also give a few of your own key
publications. For each field, Scribe builds a *field profile*:

  landmarks   the field's best-known papers.  Two sources, both checked against OpenAlex:
                * the most-cited recent works that match the field (citations per year), and
                * papers the AI model names from its own knowledge of the field, kept ONLY when
                  OpenAlex finds a work with (nearly) the same title, so nothing invented gets in;
              your own key publications are added too, but never more than ``max_my_share`` of all
              landmarks, so the field itself always supplies the majority.
  venues      the journals those landmarks were published in
  authors     the senior (last) authors who appear again and again

The profile is saved in ``data/field_profiles.json`` and refreshed monthly.  It is used in two ways:

  1. More candidates: new papers that CITE a landmark, and new papers by a key author.
  2. Better ranking: every new paper gets ``field_fit`` (0–1) and ``field_signals`` (why), based on
     citing a landmark, a key author, and a core journal.  ``ranking.weights.field`` weighs it.

Everything is free OpenAlex calls (no key); the optional AI call only names landmark papers.
This module never raises into the pipeline: callers treat a failure as "no profile".
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import date
from pathlib import Path

import httpx

from scribe.processing.llm_utils import extract_json
from scribe.sources.enrich import _API, _chunks, _short_id, doi_of
from scribe.sources.providers import OpenAlexSearchProvider, recency_cutoff

logger = logging.getLogger(__name__)

_PAUSE = 0.25          # seconds between OpenAlex calls (it rate-limits bursts with HTTP 429)


def _get(client: httpx.Client, path: str, params: dict, mailto: str | None) -> list[dict]:
    """OpenAlex list endpoint with pacing and back-off on 429/5xx. [] when it keeps failing."""
    if mailto:
        params = {**params, "mailto": mailto}
    if os.environ.get("OPENALEX_API_KEY"):
        params = {**params, "api_key": os.environ["OPENALEX_API_KEY"]}
    for attempt in range(1, 5):
        time.sleep(_PAUSE)
        try:
            r = client.get(f"{_API}/{path}", params=params)
            wait = float(r.headers.get("Retry-After") or 0) if r.status_code == 429 else 0.0
            if r.status_code == 429 and wait > 60:        # the free daily budget is used up: don't hammer it
                logger.warning("OpenAlex's free daily limit is used up (resets in about %d min). Add a free "
                               "OPENALEX_API_KEY to .env (https://help.openalex.org/api/authentication/).",
                               int(wait // 60))
                return []
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(min(20.0, wait or 2.0 * attempt))
                continue
            r.raise_for_status()
            return r.json().get("results") or []
        except httpx.HTTPError as exc:
            if attempt == 4:
                logger.warning("OpenAlex %s lookup failed: %s", path, exc)
    return []

PREPRINT_VENUES = ("arxiv", "biorxiv", "medrxiv", "ssrn", "research square", "preprints", "zenodo",
                   "europe pmc", "chemrxiv", "osf")
_WORK_FIELDS = ("id,doi,title,display_name,publication_year,publication_date,cited_by_count,"
                "primary_location,authorships,type")
_CHANNEL_FIELDS = (_WORK_FIELDS + ",abstract_inverted_index,best_oa_location,open_access,referenced_works")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _norm_title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _venue_of(work: dict) -> tuple[str, str]:
    src = ((work.get("primary_location") or {}).get("source")) or {}
    return _short_id(src.get("id")), (src.get("display_name") or "").strip()


def _senior_of(work: dict) -> tuple[str, str]:
    auths = work.get("authorships") or []
    senior = next((a for a in reversed(auths) if a.get("author_position") == "last"),
                  auths[-1] if auths else None)
    author = (senior or {}).get("author") or {}
    return _short_id(author.get("id")), (author.get("display_name") or "").strip()


def _landmark(work: dict, origin: str) -> dict:
    vid, vname = _venue_of(work)
    aid, aname = _senior_of(work)
    return {"id": _short_id(work.get("id")), "title": " ".join(str(work.get("title") or work.get(
        "display_name") or "").split()), "year": work.get("publication_year"),
        "cites": int(work.get("cited_by_count") or 0), "doi": doi_of({"doi": work.get("doi")}),
        "venue_id": vid, "venue": vname, "author_id": aid, "author": aname, "origin": origin}


def _cites_per_year(work: dict, today: date) -> float:
    age = max(2, today.year - int(work.get("publication_year") or today.year) + 1)
    return int(work.get("cited_by_count") or 0) / age


# ---------------------------------------------------------------------------
# Finding landmark papers
# ---------------------------------------------------------------------------

def discover_landmarks(client: httpx.Client, topic: str, n: int, since_years: int,
                       mailto: str | None = None, today: date | None = None) -> list[dict]:
    """The field's most-cited recent works: top matches for the topic, ordered by citations per year."""
    today = today or date.today()
    works = _get(client, "works", {
        "search": topic,
        "filter": f"from_publication_date:{today.year - since_years}-01-01,type:article|review,"
                  "has_abstract:true",
        "select": _WORK_FIELDS, "per-page": 100}, mailto)
    # The search already ranks by match quality; among the best 100 matches, the most cited per year win.
    works.sort(key=lambda w: -_cites_per_year(w, today))
    return [w for w in works if int(w.get("cited_by_count") or 0) > 0][:n]


def ai_named_titles(topic: str, llm, n: int) -> list[dict]:
    """Ask the AI which papers/publications are best known in the field: [{title, year}]. [] on failure."""
    prompt = (f'List the {n} most influential, best-known publications in the research field "{topic}": '
              "landmark papers, key reviews, major guidelines, important datasets or benchmarks. "
              "Only publications you are confident exist. Give the exact title and the year.\n"
              'Return only JSON: {"papers": [{"title": "...", "year": 2020}]}')
    try:
        raw = llm.generate(prompt=prompt, system="You are an expert research librarian. Respond with JSON only.")
        parsed = extract_json(raw) if isinstance(raw, str) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI could not name landmark papers for %r: %s", topic, exc)
        return []
    papers = parsed.get("papers") if isinstance(parsed, dict) else parsed
    out = []
    for p in papers or []:
        if isinstance(p, dict) and str(p.get("title") or "").strip():
            out.append({"title": str(p["title"]).strip(), "year": p.get("year")})
    return out[:n]


def verify_title(client: httpx.Client, title: str, year: object = None, mailto: str | None = None,
                 min_ratio: float = 0.88) -> dict | None:
    """The OpenAlex work whose title matches *title* closely (and the year, if given); else None."""
    works = _get(client, "works", {"search": title, "select": _WORK_FIELDS, "per-page": 5}, mailto)
    want = _norm_title(title)
    best, best_ratio = None, 0.0
    for w in works:
        ratio = difflib.SequenceMatcher(None, want, _norm_title(w.get("title") or "")).ratio()
        try:
            if year and abs(int(year) - int(w.get("publication_year") or 0)) > 1:
                continue
        except (TypeError, ValueError):
            pass
        if ratio > best_ratio:
            best, best_ratio = w, ratio
    return best if best is not None and best_ratio >= min_ratio else None


def resolve_seed(client: httpx.Client, seed: str, mailto: str | None = None) -> dict | None:
    """One of the user's own key publications (DOI, OpenAlex id/link, or title) → its OpenAlex work."""
    seed = str(seed or "").strip()
    if not seed:
        return None
    doi = doi_of({"doi": seed})
    m = re.search(r"\bW\d{4,}\b", seed)
    params = {"select": _WORK_FIELDS, "per-page": 1}
    if doi:
        works = _get(client, "works", {**params, "filter": f"doi:{doi}"}, mailto)
    elif m:
        works = _get(client, "works", {**params, "filter": f"openalex:{m.group(0)}"}, mailto)
    else:
        found = verify_title(client, seed, None, mailto, min_ratio=0.8)
        works = [found] if found else []
    return works[0] if works else None


# ---------------------------------------------------------------------------
# Building the profile
# ---------------------------------------------------------------------------

def _tally(landmarks: list[dict], id_key: str, name_key: str, top: int, skip_preprints: bool = False) -> list[dict]:
    counts: Counter[str] = Counter()
    names: dict[str, str] = {}
    for lm in landmarks:
        i, name = lm.get(id_key), lm.get(name_key)
        if not i or (skip_preprints and any(p in str(name).lower() for p in PREPRINT_VENUES)):
            continue
        counts[i] += 1
        names[i] = name
    return [{"id": i, "name": names[i], "count": c} for i, c in counts.most_common(top)]


def select_landmarks(field: list[dict], mine: list[dict], n: int, max_my_share: float) -> list[dict]:
    """*n* landmarks: the field's own first; your publications fill at most *max_my_share* of the total."""
    max_my_share = max(0.0, min(0.5, float(max_my_share)))
    my_cap = int(n * max_my_share)
    chosen_mine = mine[:my_cap]
    seen = {m["id"] for m in chosen_mine}
    chosen_field = [f for f in field if f["id"] not in seen][: max(0, n - len(chosen_mine))]
    return chosen_field + chosen_mine


def build_profile(topic: str, cfg: dict, llm=None, mailto: str | None = None,
                  today: date | None = None, timeout: float = 30) -> dict:
    """Learn the field. Needs only OpenAlex (free); *llm* adds the AI-named landmark papers."""
    today = today or date.today()
    n = int(cfg.get("landmarks", 20))
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        found = [_landmark(w, "field") for w in
                 discover_landmarks(client, topic, n * 2, int(cfg.get("since_years", 15)), mailto, today)]
        named = 0
        if llm is not None and cfg.get("use_ai_landmarks", True):
            for guess in ai_named_titles(topic, llm, max(5, n // 2)):
                work = verify_title(client, guess["title"], guess.get("year"), mailto)
                if work:
                    found.append(_landmark(work, "ai"))
                    named += 1
        unique: dict[str, dict] = {}
        for lm in found:                       # most cited first, no repeats
            unique.setdefault(lm["id"], lm)
        field = sorted(unique.values(), key=lambda lm: (lm["origin"] != "ai", -lm["cites"]))
        mine, unresolved = [], []
        for seed in cfg.get("my_papers") or []:
            work = resolve_seed(client, seed, mailto)
            (mine.append(_landmark(work, "you")) if work else unresolved.append(str(seed)))
    landmarks = select_landmarks(field, mine, n, float(cfg.get("max_my_share", 0.3)))
    profile = {
        "topic": topic, "date": today.isoformat(), "landmarks": landmarks,
        "venues": _tally(landmarks, "venue_id", "venue", 8, skip_preprints=True),
        "authors": _tally(landmarks, "author_id", "author", 12),
        "n_ai_named": named, "n_mine": sum(1 for lm in landmarks if lm["origin"] == "you"),
        "unresolved_seeds": unresolved,
    }
    logger.info("Field profile for %r: %d landmarks (%d AI-named, %d yours), %d venues, %d authors",
                topic, len(landmarks), named, profile["n_mine"], len(profile["venues"]), len(profile["authors"]))
    return profile


def get_profile(topic: str, cfg: dict, llm, cache: Path, mailto: str | None = None,
                today: date | None = None, refresh: bool = False) -> dict | None:
    """The saved profile, rebuilt when older than ``refresh_days`` or when your key papers changed."""
    today = today or date.today()
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    entry = data.get(topic) or {}
    mine_now = [str(s).strip() for s in cfg.get("my_papers") or [] if str(s).strip()]
    try:
        age = (today - date.fromisoformat(entry.get("date", ""))).days
    except ValueError:
        age = None
    stale = (refresh or not entry.get("landmarks") or age is None
             or age >= int(cfg.get("refresh_days", 30)) or entry.get("my_papers") != mine_now)
    if stale:
        try:
            fresh = build_profile(topic, {**cfg, "my_papers": mine_now}, llm, mailto, today)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not build a field profile for %r: %s", topic, exc)
            return entry or None
        if fresh["landmarks"]:
            fresh["my_papers"] = mine_now
            data[topic] = entry = fresh
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return entry or None


# ---------------------------------------------------------------------------
# Using the profile: more candidates, and a "fit" score
# ---------------------------------------------------------------------------

def _get_raw(client: httpx.Client, params: dict, mailto: str | None, label: str) -> list[dict]:
    works = _get(client, "works", params, mailto)
    if not works:
        logger.info("Field profile: nothing for %r", label)
    return works


def on_topic_share(items: list[dict], topic: str) -> float:
    """Share of *items* whose title/abstract mention a key word of the topic (a cheap precision check)."""
    stop = {"ai", "in", "of", "and", "for", "the", "a", "with", "on", "to", "using", "data"}
    words = [w for w in re.findall(r"[a-z0-9]+", topic.lower()) if w not in stop and len(w) > 2]
    if not items or not words:
        return 0.0
    hits = 0
    for it in items:
        text = f"{it.get('title') or ''} {it.get('snippet') or ''}".lower()
        hits += any(w[:6] in text for w in words)
    return hits / len(items)


def _as_results(data: dict, query: str) -> list[dict]:
    out = []
    for r in OpenAlexSearchProvider.parse_response(data, query):
        out.append({"url": r.url, "title": r.title, "snippet": r.snippet, "published_date": r.published_date,
                    "source_query": r.source_query, "content": r.content, "source": r.source,
                    "pdf_url": r.pdf_url, "citations": r.citations, "venue": r.venue})
    return out


def channel_candidates(profile: dict, max_age_days: int | None, per_channel: int = 30,
                       mailto: str | None = None, timeout: float = 30) -> list[dict]:
    """Recent papers that cite a landmark, and recent papers by a key author (OpenAlex, free)."""
    cutoff = recency_cutoff(max_age_days)
    window = (f"from_publication_date:{cutoff.isoformat()},to_publication_date:{date.today().isoformat()}"
              if cutoff else "")
    ids = [lm["id"] for lm in profile.get("landmarks") or [] if lm.get("id")]
    authors = [a for a in profile.get("authors") or [] if a.get("id")]
    recurring = [a["id"] for a in authors if a.get("count", 1) >= 2]
    author_ids = recurring if len(recurring) >= 3 else [a["id"] for a in authors]
    topic = str(profile.get("topic") or "")
    # Citing a landmark is already on-topic; a key author's other work is not, so it must also match the topic.
    plans = ([(f"cites:{'|'.join(c)}", "", "cites a landmark paper of this field") for c in _chunks(ids, 25)]
             + [(f"authorships.author.id:{'|'.join(c)}", topic, "by a key author of this field")
                for c in _chunks(author_ids, 25)])
    results: list[dict] = []
    seen: set[str] = set()
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for flt, search, label in plans:
            params = {"filter": ",".join(x for x in (flt, window, "has_abstract:true") if x),
                      "sort": "publication_date:desc", "per-page": max(1, min(per_channel, 100)),
                      "select": _CHANNEL_FIELDS}
            if search:
                params["search"] = search
                params["sort"] = "relevance_score:desc"
            for item in _as_results({"results": _get_raw(client, params, mailto, label)},
                                    f"field profile: {label}"):
                if item["url"] not in seen:
                    seen.add(item["url"])
                    results.append(item)
    logger.info("Field profile added %d candidate(s)", len(results))
    return results


def annotate(items: list[dict], profile: dict, mailto: str | None = None, timeout: float = 30) -> list[dict]:
    """Set ``field_fit`` (0–1) and ``field_signals`` on every item; returns *items*. Never raises."""
    landmark_ids = {lm["id"] for lm in profile.get("landmarks") or []}
    author_ids = {a["id"]: a["name"] for a in profile.get("authors") or []}
    venue_ids = {v["id"] for v in profile.get("venues") or []}
    by_doi: dict[str, list[dict]] = {}
    for it in items:
        d = doi_of(it)
        if d:
            by_doi.setdefault(d, []).append(it)
    works: list[dict] = []
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            for chunk in _chunks(list(by_doi), 50):
                works += _get(client, "works", {"filter": "doi:" + "|".join(chunk), "per-page": 50,
                                                "select": _WORK_FIELDS + ",referenced_works"}, mailto)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Field fit lookup failed: %s", exc)
    for w in works:
        signals: list[str] = []
        cited = len(landmark_ids & {_short_id(r) for r in w.get("referenced_works") or []})
        if cited:
            signals.append(f"cites {cited} landmark paper{'s' if cited != 1 else ''} of this field")
        aids = {_short_id((a.get("author") or {}).get("id")) for a in w.get("authorships") or []}
        hit = next((author_ids[a] for a in aids if a in author_ids), "")
        if hit:
            signals.append(f"key author: {hit}")
        vid, vname = _venue_of(w)
        if vid in venue_ids:
            signals.append(f"core journal: {vname}")
        fit = min(1.0, 0.5 * min(1.0, cited / 2) + 0.3 * bool(hit) + 0.2 * (vid in venue_ids))
        for it in by_doi.get(doi_of({"doi": w.get("doi")}), []):
            it["field_fit"], it["field_signals"] = round(fit, 3), signals
    for it in items:
        it.setdefault("field_fit", 0.0)
        it.setdefault("field_signals", [])
    return items
