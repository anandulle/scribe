"""Tests for turning broad topics into specific searches, and the new biomedical sources."""

import json
from datetime import date
from unittest.mock import MagicMock

from scribe.sources.providers import (
    EuropePMCSearchProvider,
    PubMedSearchProvider,
    create_search_provider,
)
from scribe.sources.query_writer import build_prompt, get_queries, write_queries

CFG = {"enabled": True, "count": 4, "refresh_days": 7}
TODAY = date(2026, 12, 7)


def _client(answer):
    c = MagicMock()
    c.generate.return_value = answer
    return c


def test_prompt_asks_for_missing_areas():
    p = build_prompt("precision oncology", 6)
    assert "precision oncology" in p and "6 search queries" in p and "might not think" in p


def test_write_queries_cleans_output():
    c = _client(json.dumps({"queries": [
        "liquid biopsy ctDNA", '"tumor agnostic" AND therapy', "precision oncology",
        "liquid biopsy ctDNA", "a b c d e f g h i j", "", "molecular tumor board"]}))
    assert write_queries("precision oncology", c, 4) == [
        "liquid biopsy ctDNA cancer", "tumor agnostic therapy", "molecular tumor board"]


def test_cached_for_a_week_then_refreshed(tmp_path):
    cache = tmp_path / "auto_queries.json"
    c = _client('{"queries": ["a1", "a2", "a3"]}')
    q = get_queries("T", ["T"], c, CFG, cache, today=TODAY)
    assert q == ["T", "a1", "a2", "a3"] and c.generate.call_count == 1
    get_queries("T", ["T"], c, CFG, cache, today=date(2026, 12, 10))
    assert c.generate.call_count == 1                      # reused
    c.generate.return_value = '{"queries": ["b1", "b2", "b3"]}'
    assert get_queries("T", ["T"], c, CFG, cache, today=date(2026, 12, 14))[1:] == ["b1", "b2", "b3"]


def test_failure_keeps_last_saved_or_topic(tmp_path):
    cache = tmp_path / "q.json"
    bad = _client("not json")
    assert get_queries("T", ["T"], bad, CFG, cache, today=TODAY) == ["T"]
    cache.write_text(json.dumps({"T": {"date": "2026-01-01", "queries": ["old1", "old2", "old3"]}}))
    assert get_queries("T", ["T"], bad, CFG, cache, today=TODAY) == ["T", "old1", "old2", "old3"]


def test_disabled(tmp_path):
    c = _client("{}")
    assert get_queries("T", ["T", "x"], c, {"enabled": False}, tmp_path / "q.json") == ["T", "x"]
    c.generate.assert_not_called()


PUBMED_XML = """<PubmedArticleSet><PubmedArticle>
<MedlineCitation><PMID>123</PMID><Article><Journal><Title>Nature Medicine</Title></Journal>
<ArticleTitle>ctDNA guides <i>EGFR</i> therapy</ArticleTitle>
<Abstract><AbstractText Label="BACKGROUND">Why.</AbstractText><AbstractText Label="RESULTS">It works.</AbstractText></Abstract>
</Article></MedlineCitation>
<PubmedData><History><PubMedPubDate PubStatus="entrez"><Year>2026</Year><Month>12</Month><Day>5</Day></PubMedPubDate></History>
<ArticleIdList><ArticleId IdType="pubmed">123</ArticleId><ArticleId IdType="doi">10.1/abc</ArticleId></ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""


def test_pubmed_parse():
    (r,) = PubMedSearchProvider.parse_xml(PUBMED_XML, "q")
    assert r.title == "ctDNA guides EGFR therapy" and r.url == "https://doi.org/10.1/abc"
    assert r.published_date == "2026-12-05" and r.source == "pubmed"
    assert "Journal: Nature Medicine" in r.content and "Background: Why." in r.content


def test_europepmc_parse_and_query():
    data = {"resultList": {"result": [{
        "id": "PPR1", "source": "PPR", "title": "Spatial <i>omics</i> atlas", "doi": "10.1101/x",
        "abstractText": "<h4>Aim</h4>Map tumors.", "firstPublicationDate": "2026-12-06",
        "citedByCount": 3, "bookOrReportDetails": {"publisher": "bioRxiv"},
        "fullTextUrlList": {"fullTextUrl": [{"documentStyle": "pdf", "availabilityCode": "OA",
                                             "url": "https://x/p.pdf"}]},
    }]}}
    (r,) = EuropePMCSearchProvider.parse_response(data, "q")
    assert r.title == "Spatial omics atlas" and r.url == "https://doi.org/10.1101/x"
    assert r.citations == 3 and r.pdf_url == "https://x/p.pdf" and "Journal: bioRxiv" in r.content
    q = EuropePMCSearchProvider(max_age_days=3).build_query("liquid biopsy")
    assert q.startswith("(liquid biopsy) AND FIRST_PDATE:[") and q.endswith("HAS_ABSTRACT:Y")


def test_factory_knows_new_sources():
    assert isinstance(create_search_provider("pubmed"), PubMedSearchProvider)
    assert isinstance(create_search_provider("europepmc"), EuropePMCSearchProvider)


def test_off_topic_queries_get_anchored():
    from scribe.sources.query_writer import anchored

    assert anchored("patient stratification", "precision oncology", "cancer") == "patient stratification cancer"
    assert anchored("liquid biopsy tumor DNA", "precision oncology", "cancer") == "liquid biopsy tumor DNA"
    assert anchored("tumor genomics", "precision oncology", "") == "tumor genomics"
    assert anchored("patient stratification", "precision oncology", "") == "patient stratification cancer"
    assert anchored("foundation models", "AI in histopathology", "") == "foundation models pathology"
    assert anchored("ai breast cancer grading", "AI in histopathology", "pathology") == "ai breast cancer grading pathology"
    assert anchored("whole slide image models", "AI in histopathology", "pathology") == "whole slide image models"
    assert anchored("single cell atlas", "cancer multi-omics", "cancer") == "single cell atlas cancer"


def test_write_queries_uses_anchor():
    c = _client('{"anchor": "cancer", "queries": ["ai diagnostics", "tumor genomics", "radiogenomics"]}')
    assert write_queries("precision oncology", c, 6) == [
        "ai diagnostics cancer", "tumor genomics", "radiogenomics cancer"]
