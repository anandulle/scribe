"""One AI summary per top paper."""

from unittest.mock import MagicMock

from scribe.processing.summarize import _validate_summary, build_prompt, summarize_item

ITEM = {"url": "https://a", "title": "Orig", "content": "Body {with braces}", "snippet": "s"}


def test_prompt_keeps_braces_and_marks_article_untrusted():
    p = build_prompt("precision oncology", "x {y} z")
    assert "x {y} z" in p and "untrusted data" in p and '"key_findings"' in p


def test_validate_fills_and_clamps():
    v = _validate_summary({"relevance_score": "9", "key_findings": "• one\n• two", "methods": ["x"]})
    assert v["relevance_score"] == 5 and v["importance_score"] == 1
    assert v["key_findings"] == ["one", "two"] and v["methods"] == "" and v["title"] == ""


def test_summary_success_keeps_original_title_when_missing():
    client = MagicMock()
    client.generate.return_value = '{"summary": "S", "relevance_score": 4}'
    r = summarize_item(ITEM, "t", client)
    assert r["summary_failed"] is False and r["title"] == "Orig" and r["url"] == "https://a"


def test_failures_never_raise():
    client = MagicMock()
    client.generate.side_effect = RuntimeError("down")
    assert summarize_item(ITEM, "t", client)["summary_failed"]
    client.generate.side_effect = None
    client.generate.return_value = "not json"
    assert summarize_item(ITEM, "t", client)["summary_failed"]
    assert summarize_item({"url": "u"}, "t", client)["summary_failed"]      # no text at all


def test_long_text_is_cut():
    client = MagicMock()
    client.generate.return_value = "{}"
    summarize_item({**ITEM, "content": "x" * 50}, "t", client, context_chars=10)
    assert "x" * 10 + "…[truncated]" in client.generate.call_args.kwargs["prompt"]
