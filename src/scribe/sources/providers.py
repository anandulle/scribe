"""
providers.py — The literature sources. All are free and need no key.

    arxiv      newest preprints (arXiv API)
    openalex   all journals (OpenAlex works API)
    pubmed     PubMed (NCBI E-utilities; NCBI_API_KEY in .env is optional)
    europepmc  Europe PMC incl. bioRxiv/medRxiv preprints
    rss        your own RSS/Atom feeds, filtered by keywords

create_search_provider(names, …) builds one provider, or a FanOutSearchProvider
that asks several in parallel and merges their results.
"""

from __future__ import annotations

import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


def recency_cutoff(max_age_days: int | None, today: date | None = None) -> date | None:
    """Oldest publish date still considered recent, or None for no limit."""
    if not max_age_days or int(max_age_days) <= 0:
        return None
    return (today or date.today()) - timedelta(days=int(max_age_days))


def _days(max_age_days: int | None) -> int | None:
    return int(max_age_days) if max_age_days and int(max_age_days) > 0 else None


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class SearchResult:
    """Canonical result shape produced by every search provider."""

    url: str
    title: str
    snippet: str
    source: str                      # arxiv | openalex | pubmed | europepmc | rss
    published_date: str | None = None
    source_query: str = ""
    # Full text already supplied by the source (e.g. an arXiv abstract).
    # When set, the pipeline skips fetching and scraping the page.
    content: str | None = None
    # Direct link to a PDF of the item, when known.
    pdf_url: str | None = None
    # Times cited (OpenAlex); None when the source doesn't say.
    citations: int | None = None
    # Journal / preprint server name.
    venue: str | None = None


class SearchProvider(Protocol):
    def search(self, query: str, max_results: int) -> list[SearchResult]: ...


# ---------------------------------------------------------------------------
# ArxivSearchProvider
# ---------------------------------------------------------------------------

_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}

# Words that help web search engines but make arXiv's keyword search miss.
_ARXIV_STOPWORDS = frozenset(
    """a an and are as at be by for from how in into is it latest new news
    of on or paper papers recent research results study the this to
    breakthrough breakthroughs advances update updates what with""".split()
)


class ArxivSearchProvider:
    """Queries the free arXiv API (no key) for the newest matching papers.

    Results are sorted by submission date, limited to the recency window and
    (optionally) to specific arXiv categories.  The abstract is returned as
    ``content`` so the pipeline summarises it directly instead of scraping.
    """

    def __init__(
        self,
        max_age_days: int | None = None,
        categories: list[str] | None = None,
        max_results: int = 20,
        base_url: str = "https://export.arxiv.org/api/query",
        request_delay_seconds: float = 3.0,
    ) -> None:
        self._max_age_days = _days(max_age_days)
        self._categories = [c.strip() for c in (categories or []) if c and c.strip()]
        self._max_results = int(max_results)
        self._base_url = base_url
        self._delay = float(request_delay_seconds)
        self._last_call = 0.0

    @staticmethod
    def build_search_query(query: str, categories: list[str], cutoff, today) -> str:
        words = [
            w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9.+-]*", query)
            if w.lower() not in _ARXIV_STOPWORDS and not re.fullmatch(r"(19|20)\d\d", w)
        ]
        if not words:
            words = query.split()
        if len(words) <= 3:
            # Short keyword sets ("contrastive learning") work best as a phrase.
            expr = 'all:"' + " ".join(words).replace('"', "") + '"'
        else:
            expr = " AND ".join(f"all:{w}" for w in words)
        if categories:
            expr = f"({expr}) AND (" + " OR ".join(f"cat:{c}" for c in categories) + ")"
        if cutoff is not None:
            expr += (
                f" AND submittedDate:[{cutoff.strftime('%Y%m%d')}0000"
                f" TO {today.strftime('%Y%m%d')}2359]"
            )
        return expr

    def search(self, query: str, max_results: int) -> list[SearchResult]:
        today = date.today()
        cutoff = recency_cutoff(self._max_age_days, today)
        params = {
            "search_query": self.build_search_query(query, self._categories, cutoff, today),
            "start": 0,
            "max_results": max(1, min(self._max_results, max_results * 2)),
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }

        wait = self._delay - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        logger.debug("Querying arXiv: %s", params["search_query"])
        try:
            with httpx.Client(timeout=30, follow_redirects=True) as client:
                response = client.get(self._base_url, params=params)
        finally:
            self._last_call = time.monotonic()
        response.raise_for_status()
        return self.parse_feed(response.text, query)

    @staticmethod
    def parse_feed(xml_text: str, query: str) -> list[SearchResult]:
        root = ET.fromstring(xml_text)
        results: list[SearchResult] = []
        for entry in root.findall("atom:entry", _ATOM_NS):
            url = (entry.findtext("atom:id", "", _ATOM_NS) or "").strip()
            if not url or "/abs/" not in url:
                continue  # arXiv returns an error entry for malformed queries
            url = re.sub(r"v\d+$", "", url.replace("http://", "https://"))
            title = " ".join((entry.findtext("atom:title", "", _ATOM_NS) or "").split())
            abstract = " ".join((entry.findtext("atom:summary", "", _ATOM_NS) or "").split())
            published = (entry.findtext("atom:published", "", _ATOM_NS) or "")[:10] or None
            authors = [
                (a.findtext("atom:name", "", _ATOM_NS) or "").strip()
                for a in entry.findall("atom:author", _ATOM_NS)
            ]
            byline = ", ".join(authors[:5]) + (" et al." if len(authors) > 5 else "")
            content = f"{title}\n\nAuthors: {byline}\n\nAbstract: {abstract}" if byline else abstract
            results.append(
                SearchResult(
                    url=url,
                    title=title,
                    snippet=abstract[:500],
                    source="arxiv",
                    published_date=published,
                    source_query=query,
                    content=content or None,
                    pdf_url=url.replace("/abs/", "/pdf/"),
                )
            )
        logger.debug("arXiv query %r returned %d paper(s)", query, len(results))
        return results


# ---------------------------------------------------------------------------
# OpenAlexSearchProvider
# ---------------------------------------------------------------------------

def _rebuild_abstract(inverted_index: dict | None) -> str:
    """Rebuild abstract text from OpenAlex's ``abstract_inverted_index``."""
    if not inverted_index:
        return ""
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted_index.items():
        for i in idxs or []:
            positions.append((i, word))
    return " ".join(w for _, w in sorted(positions))


class OpenAlexSearchProvider:
    """Queries the free OpenAlex works API (no key) for recent scholarly works."""

    def __init__(
        self,
        max_age_days: int | None = None,
        max_results: int = 20,
        base_url: str = "https://api.openalex.org/works",
        mailto: str | None = None,
    ) -> None:
        self._max_age_days = _days(max_age_days)
        self._max_results = int(max_results)
        self._base_url = base_url
        self._mailto = mailto or None

    def search(self, query: str, max_results: int) -> list[SearchResult]:
        cutoff = recency_cutoff(self._max_age_days)
        params: dict = {
            "search": query,
            # The date filter already guarantees recency; rank by match quality.
            "sort": "relevance_score:desc",
            "per-page": max(1, min(self._max_results, max_results * 2)),
        }
        if cutoff is not None:
            # Upper bound too: some journals list issue dates months ahead.
            params["filter"] = (
                f"from_publication_date:{cutoff.isoformat()},"
                f"to_publication_date:{date.today().isoformat()}"
            )
        if self._mailto:
            params["mailto"] = self._mailto

        logger.debug("Querying OpenAlex: %r", query)
        if os.environ.get("OPENALEX_API_KEY"):          # optional free key: its own daily budget
            params["api_key"] = os.environ["OPENALEX_API_KEY"]
        with httpx.Client(timeout=30, follow_redirects=True) as client:
            response = client.get(self._base_url, params=params)
        response.raise_for_status()
        return self.parse_response(response.json(), query)

    @staticmethod
    def parse_response(data: dict, query: str) -> list[SearchResult]:
        results: list[SearchResult] = []
        for work in data.get("results") or []:
            title = " ".join((work.get("title") or work.get("display_name") or "").split())
            abstract = _rebuild_abstract(work.get("abstract_inverted_index"))
            if not abstract and not title:
                continue
            primary = work.get("primary_location") or {}
            url = work.get("doi") or primary.get("landing_page_url") or work.get("id") or ""
            if not url:
                continue
            venue = ((primary.get("source") or {}).get("display_name") or "").strip()
            cited = work.get("cited_by_count")

            pdf_url = None
            candidates = [
                (work.get("best_oa_location") or {}).get("pdf_url"),
                (work.get("open_access") or {}).get("oa_url"),
            ]
            for cand in candidates:
                if cand and cand.lower().split("?")[0].endswith(".pdf"):
                    pdf_url = cand
                    break

            header = [title] if title else []
            if venue:
                header.append(f"Venue: {venue}")
            if cited is not None:
                header.append(f"Cited by: {cited}")
            content = "\n".join(header)
            if abstract:
                content += f"\n\nAbstract: {abstract}"
            results.append(
                SearchResult(
                    url=url,
                    title=title,
                    snippet=abstract[:500],
                    source="openalex",
                    published_date=work.get("publication_date"),
                    source_query=query,
                    content=content or None,
                    pdf_url=pdf_url,
                    citations=cited if isinstance(cited, int) else None,
                    venue=venue or None,
                )
            )
        logger.debug("OpenAlex query %r returned %d work(s)", query, len(results))
        return results


# ---------------------------------------------------------------------------
# Biomedical literature: PubMed and Europe PMC (free, no key)
# ---------------------------------------------------------------------------

def _doi_url(doi: str | None) -> str:
    doi = (doi or "").strip()
    return f"https://doi.org/{doi}" if doi else ""


class PubMedSearchProvider:
    """NCBI PubMed via E-utilities. Recent = added to PubMed within the window.

    No key needed (3 requests/s); set NCBI_API_KEY in .env for 10/s.
    URLs use the DOI when there is one, so the same paper found in OpenAlex or
    Europe PMC is merged instead of listed twice.
    """

    _BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

    def __init__(self, max_age_days: int | None = None, max_results: int = 20,
                 request_delay_seconds: float = 0.4) -> None:
        self._max_age_days = _days(max_age_days)
        self._max_results = int(max_results)
        self._delay = float(request_delay_seconds)
        self._api_key = os.environ.get("NCBI_API_KEY") or None

    def _params(self, **extra) -> dict:
        params = {"db": "pubmed", "tool": "scribe", **extra}
        if self._api_key:
            params["api_key"] = self._api_key
        return params

    def search(self, query: str, max_results: int) -> list[SearchResult]:
        cutoff = recency_cutoff(self._max_age_days)
        params = self._params(term=query, retmode="json", sort="relevance",
                              retmax=max(1, min(self._max_results, max_results * 2)))
        if cutoff is not None:
            params.update(datetype="edat", mindate=cutoff.strftime("%Y/%m/%d"),
                          maxdate=date.today().strftime("%Y/%m/%d"))
        with httpx.Client(timeout=30, follow_redirects=True) as client:
            r = client.get(f"{self._BASE}/esearch.fcgi", params=params)
            r.raise_for_status()
            ids = (r.json().get("esearchresult") or {}).get("idlist") or []
            if not ids:
                return []
            time.sleep(self._delay)
            r = client.get(f"{self._BASE}/efetch.fcgi",
                           params=self._params(id=",".join(ids), retmode="xml"))
            r.raise_for_status()
        return self.parse_xml(r.text, query)

    @staticmethod
    def _text(el) -> str:
        return " ".join("".join(el.itertext()).split()) if el is not None else ""

    @staticmethod
    def _date(article) -> str | None:
        for status in ("entrez", "pubmed"):
            d = article.find(f".//PubmedData/History/PubMedPubDate[@PubStatus='{status}']")
            if d is not None and d.findtext("Year"):
                try:
                    return date(int(d.findtext("Year")), int(d.findtext("Month") or 1),
                                int(d.findtext("Day") or 1)).isoformat()
                except ValueError:
                    continue
        return None

    @classmethod
    def parse_xml(cls, xml_text: str, query: str) -> list[SearchResult]:
        results: list[SearchResult] = []
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise RuntimeError(f"PubMed returned unreadable XML: {exc}") from exc
        for art in root.findall(".//PubmedArticle"):
            pmid = art.findtext(".//MedlineCitation/PMID") or ""
            title = cls._text(art.find(".//ArticleTitle"))
            parts = []
            for ab in art.findall(".//Abstract/AbstractText"):
                label, text = ab.get("Label"), cls._text(ab)
                if text:
                    parts.append(f"{label.capitalize()}: {text}" if label else text)
            abstract = "\n".join(parts)
            if not (title or abstract) or not pmid:
                continue
            journal = cls._text(art.find(".//Journal/Title"))
            doi = next((e.text for e in art.findall(".//PubmedData/ArticleIdList/ArticleId")
                        if e.get("IdType") == "doi" and e.text), "")
            content = "\n".join(x for x in (title, f"Journal: {journal}" if journal else "") if x)
            if abstract:
                content += f"\n\nAbstract: {abstract}"
            results.append(SearchResult(
                url=_doi_url(doi) or f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                title=title, snippet=abstract[:500], source="pubmed",
                published_date=cls._date(art), source_query=query, content=content,
                venue=journal or None,
            ))
        logger.debug("PubMed query %r returned %d article(s)", query, len(results))
        return results


class EuropePMCSearchProvider:
    """Europe PMC REST API: PubMed + PMC + preprints (bioRxiv, medRxiv …), with citations."""

    def __init__(self, max_age_days: int | None = None, max_results: int = 20,
                 base_url: str = "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                 include_preprints: bool = True) -> None:
        self._max_age_days = _days(max_age_days)
        self._max_results = int(max_results)
        self._base_url = base_url
        self._preprints = include_preprints

    def build_query(self, query: str) -> str:
        q = f"({query})"
        cutoff = recency_cutoff(self._max_age_days)
        if cutoff is not None:
            q += f" AND FIRST_PDATE:[{cutoff.isoformat()} TO {date.today().isoformat()}]"
        if not self._preprints:
            q += " NOT SRC:PPR"
        return q + " AND HAS_ABSTRACT:Y"

    def search(self, query: str, max_results: int) -> list[SearchResult]:
        params = {"query": self.build_query(query), "format": "json", "resultType": "core",
                  "pageSize": max(1, min(self._max_results, max_results))}
        with httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=True) as client:
            r = client.get(self._base_url, params=params)
        r.raise_for_status()
        return self.parse_response(r.json(), query)

    @staticmethod
    def parse_response(data: dict, query: str) -> list[SearchResult]:
        results: list[SearchResult] = []
        for rec in ((data.get("resultList") or {}).get("result")) or []:
            title = _strip_html(rec.get("title") or "")
            abstract = _strip_html(rec.get("abstractText") or "")
            if not (title or abstract):
                continue
            src, rid = rec.get("source") or "", rec.get("id") or ""
            url = _doi_url(rec.get("doi")) or (
                f"https://europepmc.org/article/{src}/{rid}" if src and rid else "")
            if not url:
                continue
            journal = (((rec.get("journalInfo") or {}).get("journal")) or {}).get("title") or ""
            if not journal and src == "PPR":
                journal = ((rec.get("bookOrReportDetails") or {}).get("publisher") or "Preprint")
            pdf = next((u.get("url") for u in
                        ((rec.get("fullTextUrlList") or {}).get("fullTextUrl") or [])
                        if u.get("documentStyle") == "pdf" and u.get("availabilityCode") in ("OA", "F")),
                       None)
            cited = rec.get("citedByCount")
            header = [title] + ([f"Journal: {journal}"] if journal else [])
            if isinstance(cited, int):
                header.append(f"Cited by: {cited}")
            content = "\n".join(header) + (f"\n\nAbstract: {abstract}" if abstract else "")
            results.append(SearchResult(
                url=url, title=title, snippet=abstract[:500], source="europepmc",
                published_date=rec.get("firstPublicationDate"), source_query=query,
                content=content, pdf_url=pdf,
                citations=cited if isinstance(cited, int) else None,
                venue=journal or None,
            ))
        logger.debug("Europe PMC query %r returned %d record(s)", query, len(results))
        return results


# ---------------------------------------------------------------------------
# RSSSearchProvider
# ---------------------------------------------------------------------------

def _query_words(query: str) -> list[str]:
    words = [
        w.lower() for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9.+-]*", query)
        if w.lower() not in _ARXIV_STOPWORDS and not re.fullmatch(r"(19|20)\d\d", w)
    ]
    return words or [w.lower() for w in query.split()]


def _strip_html(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text or "")).split())


class RSSSearchProvider:
    """Filters entries of configured RSS/Atom feeds by the query's keywords.

    Each feed is fetched once per instance (i.e. once per run) and cached; the
    page behind each entry is fetched later (``content`` is None).
    """

    def __init__(
        self,
        feeds: list[str] | None = None,
        max_items_per_feed: int = 30,
        max_age_days: int | None = None,
    ) -> None:
        self._feeds = [f for f in (feeds or []) if f]
        self._max_items = int(max_items_per_feed)
        self._max_age_days = _days(max_age_days)
        self._cache: dict[str, list] | None = None

    def _entries(self) -> list:
        if self._cache is None:
            import feedparser

            self._cache = {}
            failed = 0
            for feed_url in self._feeds:
                try:
                    parsed = feedparser.parse(feed_url)
                except Exception as exc:
                    logger.warning("RSS feed %s failed: %s", feed_url, exc)
                    failed += 1
                    continue
                entries = list(parsed.get("entries") or [])
                if not entries and parsed.get("bozo") and not parsed.get("status"):
                    logger.warning("RSS feed %s could not be read: %s", feed_url, parsed.get("bozo_exception"))
                    failed += 1
                self._cache[feed_url] = entries[: self._max_items]
            if self._feeds and failed == len(self._feeds):
                self._cache = None
                raise RuntimeError("All RSS feeds failed to load")
        return [e for entries in self._cache.values() for e in entries]

    @staticmethod
    def _entry_date(entry) -> date | None:
        parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        if not parsed:
            return None
        try:
            return datetime(*parsed[:6]).date()
        except (TypeError, ValueError):
            return None

    def search(self, query: str, max_results: int) -> list[SearchResult]:
        if not self._feeds:
            return []
        cutoff = recency_cutoff(self._max_age_days)
        words = _query_words(query)
        results: list[SearchResult] = []
        for entry in self._entries():
            link = entry.get("link") or ""
            if not link:
                continue
            title = " ".join((entry.get("title") or "").split())
            summary = _strip_html(entry.get("summary") or entry.get("description") or "")
            haystack = f"{title} {summary}".lower()
            if not all(w in haystack for w in words):
                continue
            published = self._entry_date(entry)
            if cutoff is not None and published is not None and published < cutoff:
                continue
            results.append(
                SearchResult(
                    url=link,
                    title=title,
                    snippet=summary[:500],
                    source="rss",
                    published_date=published.isoformat() if published else None,
                    source_query=query,
                    content=None,
                )
            )
        return results[:max_results]


# ---------------------------------------------------------------------------
# FanOutSearchProvider
# ---------------------------------------------------------------------------

class FanOutSearchProvider:
    """Asks several providers in parallel; merges results, first-listed source wins on a duplicate URL.

    A failing provider is retried once, then skipped.  ``last_all_failed`` tells
    a total failure apart from a genuinely empty result.
    """

    def __init__(self, providers: list[SearchProvider]) -> None:
        if not providers:
            raise ValueError("FanOutSearchProvider requires at least one provider")
        self._providers = providers
        self.last_errors: list[str] = []
        self.last_all_failed = False

    def search(self, query: str, max_results: int) -> list[SearchResult]:
        self.last_errors = []
        failed = 0
        seen_urls: set[str] = set()
        merged: list[SearchResult] = []

        def _one(provider):
            for attempt in (1, 2):  # one retry for network glitches
                try:
                    return provider.search(query, max_results), None
                except Exception as exc:  # noqa: BLE001
                    if attempt == 2 or isinstance(exc, (ValueError, KeyError)):
                        return None, exc
                    time.sleep(1.5)
            return None, None

        with ThreadPoolExecutor(max_workers=len(self._providers)) as pool:
            outcomes = list(pool.map(_one, self._providers))

        for provider, (results, exc) in zip(self._providers, outcomes, strict=True):
            provider_name = type(provider).__name__
            if exc is not None or results is None:
                logger.error(
                    "Provider %s failed for query %r: %s — continuing with other providers",
                    provider_name,
                    query,
                    exc,
                )
                failed += 1
                self.last_errors.append(f"{provider_name} ({query!r}): {exc}")
                continue

            added = 0
            for result in results:
                if not result.url:
                    continue
                if result.url in seen_urls:
                    logger.debug(
                        "FanOut: deduplicating URL (already seen from earlier provider): %s",
                        result.url,
                    )
                    continue
                seen_urls.add(result.url)
                merged.append(result)
                added += 1

            logger.debug(
                "FanOut: provider %s added %d new result(s) for query %r",
                provider_name,
                added,
                query,
            )

        self.last_all_failed = failed == len(self._providers)
        return merged


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def create_search_provider(
    provider_name: str | list[str],
    max_age_days: int | None = None,
    source_options: dict | None = None,
) -> SearchProvider:
    """One provider for a name, or a FanOutSearchProvider for a list of names.

    *source_options* are per-source settings keyed by name (``config.get_source_options``).
    """
    if isinstance(provider_name, (list, tuple)):
        providers = [create_search_provider(n, max_age_days, source_options) for n in provider_name]
        return providers[0] if len(providers) == 1 else FanOutSearchProvider(providers)

    opts = dict((source_options or {}).get(provider_name) or {})
    n = int(opts.get("max_results", 20))
    match provider_name:
        case "arxiv":
            return ArxivSearchProvider(
                max_age_days=max_age_days, categories=opts.get("categories"), max_results=n,
                base_url=opts.get("base_url") or "https://export.arxiv.org/api/query",
                request_delay_seconds=float(opts.get("request_delay_seconds", 3.0)))
        case "openalex":
            return OpenAlexSearchProvider(
                max_age_days=max_age_days, max_results=n,
                base_url=opts.get("base_url") or "https://api.openalex.org/works",
                mailto=opts.get("mailto") or None)
        case "pubmed":
            return PubMedSearchProvider(max_age_days=max_age_days, max_results=n)
        case "europepmc":
            return EuropePMCSearchProvider(max_age_days=max_age_days, max_results=n,
                                           include_preprints=bool(opts.get("include_preprints", True)))
        case "rss":
            return RSSSearchProvider(feeds=list(opts.get("feeds") or []),
                                     max_items_per_feed=int(opts.get("max_items_per_feed", 30)),
                                     max_age_days=max_age_days)
    raise ValueError(f"Unknown search source {provider_name!r} "
                     "(use arxiv, openalex, pubmed, europepmc or rss).")
