"""Scribe works for any field: no biomedical wording or anchors leak into other topics. Offline (fake AI)."""

import json
import os
from unittest.mock import MagicMock

import pytest

from scribe.processing.ranking import _rating_prompt
from scribe.processing.summarize import build_prompt as summary_prompt
from scribe.sources import query_writer as qw

NON_BIO = {
    "quantum error correction": ("qubit", ["surface code decoder", "logical qubit threshold", "magic state distillation",
                                            "bosonic cat qubit", "ldpc code qubit"]),
    "monetary policy and inflation": ("inflation", ["central bank rate rule", "inflation expectations survey",
                                                    "quantitative tightening effects", "phillips curve slope"]),
    "LLM agents": ("agents", ["tool use agents", "multi agent planning", "agents memory retrieval", "agent benchmark"]),
}
# conftest replaces qw.write_queries in every test module but test_query_writer: keep the real one.
write_queries = qw.write_queries
BIO_WORDS = ("cancer", "patholog", "tumor", "tumour", "patient", "clinical", "disease", "tissue", "oncolog")


def _client(payload):
    c = MagicMock()
    c.generate.return_value = json.dumps(payload)
    return c


@pytest.mark.parametrize("topic", list(NON_BIO))
def test_queries_for_other_fields_never_get_biomedical_anchors(topic):
    anchor, queries = NON_BIO[topic]
    out = write_queries(topic, _client({"anchor": anchor, "queries": queries}), 4)
    assert 1 <= len(out) <= 4
    for q in out:
        assert 1 <= len(q.split()) <= 8
        assert not any(w in q.lower() for w in BIO_WORDS), q


@pytest.mark.parametrize("topic", list(NON_BIO))
def test_an_off_topic_query_is_tied_back_with_the_fields_own_word(topic):
    anchor, _ = NON_BIO[topic]
    out = write_queries(topic, _client({"anchor": anchor, "queries": ["entirely unrelated phrase"]}), 3)
    assert out and anchor in out[0] and not any(w in out[0].lower() for w in BIO_WORDS)


def test_no_anchor_from_the_ai_falls_back_to_a_word_of_the_topic():
    for topic in NON_BIO:
        out = write_queries(topic, _client({"queries": ["entirely unrelated phrase"]}), 3)
        assert out and not any(w in out[0].lower() for w in BIO_WORDS)


@pytest.mark.parametrize("topic", list(NON_BIO))
def test_prompts_are_field_neutral(topic):
    items = [{"title": "A paper", "snippet": "text", "venue": "Journal"}]
    for text in (qw.build_prompt(topic, 5) + qw._SYSTEM, _rating_prompt(items, topic),
                 summary_prompt(topic, "Some article text.")):
        low = text.lower().replace(topic.lower(), "")
        assert not any(w in low for w in ("clinical", "cohort", "hazard", "patient", "tumor", "cancer",
                                          "biomedical", "disease", "pathology")), low[:200]


def test_original_biomedical_topics_behave_as_before():
    # The anchor is still added where it always was ...
    assert qw.anchored("liquid biopsy ctDNA", "precision oncology", "cancer") == "liquid biopsy ctDNA cancer"
    assert qw.anchored("tumor agnostic therapy", "precision oncology", "cancer") == "tumor agnostic therapy"
    assert qw.anchored("stain normalization", "AI in histopathology", "pathology") == "stain normalization pathology"
    assert qw.anchored("proteomics integration", "cancer multi-omics", "cancer") == "proteomics integration cancer"
    # ... and the fallback anchor for a biomedical topic is still its domain word.
    assert qw._fallback_anchor("precision oncology") == "cancer"
    assert qw._fallback_anchor("AI in histopathology") == "pathology"


def test_json_formats_are_unchanged():
    assert 'Return only: {"anchor": "...", "queries": ["...", "..."]}' in qw.build_prompt("x", 3)
    assert '{"ratings": [{"id": 1, "relevance": 8, "importance": 5}, ...]}' in _rating_prompt([{"title": "t"}], "x")
    for key in ("title", "summary", "key_findings", "methods", "limitations", "key_insight",
                "relevance_score", "importance_score"):
        assert f'"{key}"' in summary_prompt("x", "y")


def test_global_arxiv_default_is_not_biased_towards_one_field():
    from importlib.resources import files

    import yaml
    cfg = yaml.safe_load((files("scribe") / "templates" / "config.example.yaml").read_text(encoding="utf-8"))
    assert cfg["arxiv"]["categories"] == []                       # a new topic searches all of arXiv
    assert all(t["arxiv"]["categories"] for t in cfg["topics"])   # the three original topics keep their own


@pytest.mark.skipif(os.environ.get("SCRIBE_LIVE") != "1", reason="live network test: set SCRIBE_LIVE=1")
def test_live_a_physics_topic_finds_recent_papers():
    from scribe.sources.search import search
    results = search(["quantum error correction"], 10, provider=["openalex", "arxiv"], max_age_days=30)
    assert results and all(r["title"] for r in results)
