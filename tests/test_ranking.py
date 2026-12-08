"""Tests for picking the top papers per topic."""

from unittest.mock import MagicMock, patch

import numpy as np

from scribe.config import get_ranking_config
from scribe.processing.ranking import citation_scores, pick_top, shortlist
from scribe.processing.summarize import _validate_summary

W = {"relevance": 0.5, "importance": 0.3, "citations": 0.2}


def test_defaults():
    cfg = get_ranking_config({})
    assert cfg["top_n"] == 3 and cfg["candidates"] == 20
    assert set(cfg["weights"]) == {"relevance", "importance", "venue", "group", "citations"}
    assert get_ranking_config({"ranking": {"top_n": 5, "shortlist": 2}})["candidates"] == 5
    assert get_ranking_config({"ranking": {"weights": {"citations": 1}}})["weights"] == {"citations": 1.0}


def test_citation_scores():
    assert citation_scores([{"citations": 0}, {}]) == [0.0, 0.0]
    s = citation_scores([{"citations": 100}, {"citations": 0}, {"citations": 9}])
    assert s[0] == 1.0 and s[1] == 0.0 and 0 < s[2] < 1


def test_pick_top_combines_relevance_importance_citations():
    items = [
        {"url": "a", "relevance_score": 5, "importance_score": 2, "citations": 0},
        {"url": "b", "relevance_score": 5, "importance_score": 5, "citations": 0},
        {"url": "c", "relevance_score": 2, "importance_score": 2, "citations": 0},
        {"url": "d", "relevance_score": 4, "importance_score": 4, "citations": 50},
    ]
    top = pick_top(items, 3, W)
    assert [i["url"] for i in top] == ["b", "d", "a"]
    assert all(0 <= i["rank_score"] <= 1 for i in items)
    assert len(pick_top(items, 0, W)) == 4


def test_shortlist_keeps_best_matches_in_search_order():
    items = [{"url": u, "title": u} for u in "abcde"]
    sims = {"topic": np.array([1.0, 0.0]), "a": np.array([0.1, 1]), "b": np.array([0.9, 0.1]),
            "c": np.array([0.2, 1]), "d": np.array([0.8, 0.2]), "e": np.array([0.0, 1])}
    with patch("scribe.processing.dedup.compute_embedding", side_effect=lambda t: sims[t]):
        out = shortlist(items, "topic", 2, W)
    assert [i["url"] for i in out] == ["b", "d"]
    assert shortlist(items, "topic", 0, W) == items
    assert shortlist(items[:2], "topic", 5, W) == items[:2]


def test_importance_validated():
    v = _validate_summary({"relevance_score": 4, "importance_score": 9})
    assert v["importance_score"] == 5 and v["relevance_score"] == 4


def test_ollama_empty_answer_retried_with_more_room():
    from scribe.processing.llm import OllamaClient

    empty = MagicMock(done_reason="length", message=MagicMock(content="", thinking="..."))
    good = MagicMock(done_reason="stop", message=MagicMock(content='{"a": 1}', thinking=None))
    client = OllamaClient("http://x", "deepseek-r1:8b", max_output_tokens=100)
    budgets = []

    def fake_chat(messages):
        budgets.append(client._max_output_tokens)
        return empty if len(budgets) == 1 else good

    with patch.object(client, "_chat", side_effect=fake_chat):
        assert client.generate("p") == '{"a": 1}'
    assert budgets == [100, 400]
    assert client._max_output_tokens == 100
