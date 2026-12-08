"""Tests for adding journal impact / group h-index from OpenAlex (no network)."""

from unittest.mock import MagicMock, patch

from scribe.processing.ranking import group_score, pick_top, rate_batch, venue_score
from scribe.sources.enrich import doi_of, enrich

WORKS = {"results": [{
    "doi": "https://doi.org/10.1038/abc",
    "cited_by_count": 12,
    "primary_location": {"source": {"id": "https://openalex.org/S1", "display_name": "Nature Medicine"}},
    "authorships": [
        {"author_position": "first", "author": {"id": "https://openalex.org/A1", "display_name": "First"},
         "institutions": [{"display_name": "MSKCC"}]},
        {"author_position": "last", "author": {"id": "https://openalex.org/A2", "display_name": "Senior"},
         "institutions": [{"display_name": "Broad Institute"}]},
    ],
}]}
SOURCES = {"results": [{"id": "https://openalex.org/S1", "summary_stats": {"2yr_mean_citedness": 25.34}}]}
AUTHORS = {"results": [{"id": "https://openalex.org/A2", "summary_stats": {"h_index": 90}}]}


def _resp(data):
    r = MagicMock()
    r.json.return_value = data
    return r


def test_doi_of():
    assert doi_of({"url": "https://doi.org/10.1038/ABC."}) == "10.1038/abc"
    assert doi_of({"url": "https://arxiv.org/abs/1"}) == ""


def test_enrich_adds_impact_group_and_citations():
    items = [{"url": "https://doi.org/10.1038/abc", "citations": 3}, {"url": "https://arxiv.org/abs/1"}]
    client = MagicMock()
    client.__enter__.return_value = client
    client.get.side_effect = lambda url, params: _resp(
        WORKS if url.endswith("/works") else SOURCES if url.endswith("/sources") else AUTHORS)
    with patch("scribe.sources.enrich.httpx.Client", return_value=client):
        enrich(items)
    a = items[0]
    assert a["venue"] == "Nature Medicine" and a["venue_impact"] == 25.3
    assert a["senior_author"] == "Senior" and a["senior_h_index"] == 90
    assert a["institutions"] == ["Broad Institute", "MSKCC"] and a["citations"] == 12
    assert "venue" not in items[1]


def test_enrich_never_raises():
    client = MagicMock()
    client.__enter__.return_value = client
    client.get.side_effect = RuntimeError("down")
    with patch("scribe.sources.enrich.httpx.Client", return_value=client), \
         patch("scribe.sources.enrich.time", create=True):
        items = [{"url": "https://doi.org/10.1/x"}]
        assert enrich(items) == items


def test_strong_journal_and_lab_rank_higher():
    assert venue_score({"venue_impact": 30}) == 1.0 and venue_score({}) == 0.0
    assert 0.9 < group_score({"senior_h_index": 90}) < 1.0
    big = {"url": "a", "similarity": 0.6, "venue_impact": 25, "senior_h_index": 90}
    small = {"url": "b", "similarity": 0.65, "venue_impact": 1, "senior_h_index": 5}
    assert [i["url"] for i in pick_top([small, big], 0)] == ["a", "b"]


def test_rate_batch_one_call():
    items = [{"title": "A"}, {"title": "B"}]
    client = MagicMock()
    client.generate.return_value = '{"ratings": [{"id": 1, "relevance": 9, "importance": 4}, {"id": 2, "relevance": 14, "importance": 0}]}'
    assert rate_batch(items, "t", client) == 2
    assert client.generate.call_count == 1
    assert items[0]["relevance_score"] == 5 and items[0]["importance_score"] == 2
    assert items[1] == {"title": "B", "relevance_10": 10, "importance_10": 1,
                        "relevance_score": 5, "importance_score": 1}
    client.generate.return_value = "garbage"
    assert rate_batch([{"title": "C"}], "t", client) == 0


def test_small_young_journal_impact_is_damped():
    from scribe.sources.enrich import adjusted_impact
    assert adjusted_impact(20.7, 795) == 20.7                     # Nature Communications
    assert adjusted_impact(21.9, 57) < 11                         # Discover Artificial Intelligence
    assert adjusted_impact(374.2, 285) == 374.2                   # CA Cancer J Clin stays top
    assert adjusted_impact(5.0, None) == 5.0


def test_fine_ratings_separate_papers():
    from scribe.processing.ranking import pick_top
    a = {"title": "a", "relevance_10": 10, "relevance_score": 5, "importance_10": 9, "importance_score": 5}
    b = {"title": "b", "relevance_10": 9, "relevance_score": 5, "importance_10": 8, "importance_score": 4}
    ranked = pick_top([b, a], 0)
    assert ranked[0] is a and a["rank_score"] > b["rank_score"]
