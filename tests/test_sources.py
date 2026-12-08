"""The literature sources, the fan-out and search()."""

from unittest.mock import MagicMock, patch

import pytest

from scribe.sources.providers import (
    EuropePMCSearchProvider,
    FanOutSearchProvider,
    OpenAlexSearchProvider,
    PubMedSearchProvider,
    RSSSearchProvider,
    SearchResult,
    create_search_provider,
)
from scribe.sources.search import SearchFailedError, search

PUBMED_XML = """<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><PMID>123</PMID><Article>
    <Journal><Title>Nature medicine</Title></Journal>
    <ArticleTitle>ctDNA guides <i>therapy</i></ArticleTitle>
    <Abstract><AbstractText Label="BACKGROUND">Why.</AbstractText>
              <AbstractText Label="RESULTS">It works.</AbstractText></Abstract>
  </Article></MedlineCitation>
  <PubmedData>
    <History><PubMedPubDate PubStatus="entrez"><Year>2026</Year><Month>12</Month><Day>6</Day></PubMedPubDate></History>
    <ArticleIdList><ArticleId IdType="doi">10.1/xyz</ArticleId></ArticleIdList>
  </PubmedData>
</PubmedArticle></PubmedArticleSet>"""


def test_pubmed_parse_prefers_doi_and_keeps_structure():
    (r,) = PubMedSearchProvider.parse_xml(PUBMED_XML, "q")
    assert r.url == "https://doi.org/10.1/xyz" and r.title == "ctDNA guides therapy"
    assert r.venue == "Nature medicine" and r.published_date == "2026-12-06"
    assert "Background: Why." in r.content and "Results: It works." in r.content


def test_pubmed_bad_xml_raises():
    with pytest.raises(RuntimeError):
        PubMedSearchProvider.parse_xml("<not xml", "q")


def test_europepmc_parse_and_query():
    data = {"resultList": {"result": [{
        "title": "<b>Spatial</b> omics", "abstractText": "Abs", "doi": "10.2/s", "source": "MED",
        "id": "9", "journalInfo": {"journal": {"title": "Cell"}}, "citedByCount": 4,
        "firstPublicationDate": "2026-12-05",
        "fullTextUrlList": {"fullTextUrl": [{"documentStyle": "pdf", "availabilityCode": "OA",
                                             "url": "https://e/x.pdf"}]}}]}}
    (r,) = EuropePMCSearchProvider.parse_response(data, "q")
    assert (r.url, r.title, r.venue, r.citations, r.pdf_url) == (
        "https://doi.org/10.2/s", "Spatial omics", "Cell", 4, "https://e/x.pdf")
    q = EuropePMCSearchProvider(max_age_days=3, include_preprints=False).build_query("liquid biopsy")
    assert q.startswith("(liquid biopsy) AND FIRST_PDATE:[") and "NOT SRC:PPR" in q


def test_openalex_parse_rebuilds_abstract():
    data = {"results": [{"title": "T", "doi": "https://doi.org/10.3/t", "cited_by_count": 2,
                         "abstract_inverted_index": {"world": [1], "hello": [0]},
                         "primary_location": {"source": {"display_name": "Lancet"}},
                         "publication_date": "2026-12-06"}]}
    (r,) = OpenAlexSearchProvider.parse_response(data, "q")
    assert r.snippet == "hello world" and r.venue == "Lancet" and r.citations == 2


def test_rss_filters_by_keywords():
    p = RSSSearchProvider(feeds=["f"])
    p._cache = {"f": [{"link": "https://a", "title": "Liquid biopsy in cancer", "summary": "x"},
                      {"link": "https://b", "title": "Weather", "summary": "rain"}]}
    assert [r.url for r in p.search("liquid biopsy", 5)] == ["https://a"]


def test_fanout_merges_retries_and_reports_total_failure():
    ok = MagicMock()
    ok.search.return_value = [SearchResult("https://a", "A", "", "pubmed"),
                              SearchResult("https://a", "dup", "", "pubmed")]
    bad = MagicMock()
    bad.search.side_effect = ValueError("down")
    fan = FanOutSearchProvider([ok, bad])
    assert [r.title for r in fan.search("q", 5)] == ["A"] and not fan.last_all_failed
    fan = FanOutSearchProvider([bad, bad])
    assert fan.search("q", 5) == [] and fan.last_all_failed


def test_factory_rejects_removed_web_sources():
    for name in ("tavily", "serper", "both"):
        with pytest.raises(ValueError):
            create_search_provider(name)


def test_search_merges_queries_and_fails_only_when_everything_failed():
    provider = MagicMock(last_all_failed=False)
    provider.search.side_effect = lambda q, n: [SearchResult(f"https://{q}", q, "", "arxiv"),
                                               SearchResult("https://same", "s", "", "arxiv")]
    with patch("scribe.sources.search.create_search_provider", return_value=provider):
        out = search(["a", "b"], 5, provider="arxiv")
    assert [r["url"] for r in out] == ["https://a", "https://same", "https://b"]
    assert out[0]["venue"] == "arXiv"

    provider.search.side_effect = RuntimeError("offline")
    with patch("scribe.sources.search.create_search_provider", return_value=provider):
        with pytest.raises(SearchFailedError):
            search(["a"], 5)
