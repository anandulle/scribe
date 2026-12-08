"""One topic end to end (all outside calls faked), plus remember/forget."""

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scribe import pipeline


def _paper(n, **extra):
    return {"url": f"https://doi.org/10.1/{n}", "title": f"Paper number {n} on cancer genomics",
            "snippet": "s", "content": f"body {n}", "source": "pubmed", **extra}


@pytest.fixture
def faked(tmp_path, monkeypatch):
    """collect_topic with search, the AI and embeddings faked."""
    papers = [_paper(i) for i in range(5)]
    client = MagicMock()
    client.generate.return_value = '{"summary": "S", "relevance_score": 4}'
    monkeypatch.setattr(pipeline, "check_llm", lambda cfg: None)
    monkeypatch.setattr(pipeline, "make_llm_client", lambda cfg: client)
    monkeypatch.setattr(pipeline, "search", lambda *a, **k: [dict(p) for p in papers])
    monkeypatch.setattr(pipeline, "filter_new_items", lambda items, **k: items)
    monkeypatch.setattr(pipeline, "rate_batch", lambda items, topic, c: 0)
    monkeypatch.setattr(pipeline, "shortlist", lambda items, topic, n: items)
    monkeypatch.setattr(pipeline, "compute_embedding", lambda t: np.zeros(4, dtype=np.float32))
    cfg = {"topic": "T", "db_path": str(tmp_path / "t.db"), "ranking": {"top_n": 2}}
    return cfg, client


def test_collect_summarizes_top_n_and_lists_all(faked):
    cfg, client = faked
    run = pipeline.collect_topic(cfg)
    assert len(run.digest_items) == 2 and len(run.all_new) == 5 and run.n_new == 5
    assert len(run.passed_over) == 3
    assert all(i["summary"] == "S" for i in run.digest_items)


def test_failed_summary_is_replaced_and_retried_tomorrow(faked):
    cfg, client = faked
    client.generate.side_effect = ["not json", '{"summary": "S"}', '{"summary": "S"}']
    run = pipeline.collect_topic(cfg)
    assert len(run.digest_items) == 2
    failed = run.all_new[0]["url"]
    assert failed not in {i["url"] for i in run.passed_over + run.digest_items}


def test_paper_already_top_in_other_topic_is_skipped(faked):
    cfg, _ = faked
    taken = pipeline.paper_keys(_paper(0))
    run = pipeline.collect_topic(cfg, taken=taken)
    assert _paper(0)["url"] not in {i["url"] for i in run.digest_items}
    assert len(run.all_new) == 5


def test_commit_then_rollback(faked):
    from scribe.storage.state import is_url_seen

    cfg, _ = faked
    run = pipeline.collect_topic(cfg)
    pipeline.commit_topic(run)
    assert all(is_url_seen(i["url"], run.db_path) for i in run.all_new)
    pipeline._rollback([run])
    assert not any(is_url_seen(i["url"], run.db_path) for i in run.all_new)


def test_send_failure_forgets_papers_so_they_come_back(faked, tmp_path, monkeypatch):
    from scribe.storage.state import is_url_seen

    cfg, _ = faked
    monkeypatch.chdir(tmp_path)
    run = pipeline.collect_topic(cfg)
    with patch.object(pipeline, "deliver", side_effect=pipeline.DeliveryError("offline")):
        ok = pipeline._deliver_digest([run], {**cfg, "delivery_method": "email",
                                              "digest": {"folder": str(tmp_path / "out")}},
                                      dry_run=False, scheduled=False)
    assert ok is False
    assert not any(is_url_seen(i["url"], run.db_path) for i in run.all_new)


def test_dry_run_saves_and_sends_nothing(faked, tmp_path, capsys):
    cfg, _ = faked
    run = pipeline.collect_topic(cfg, dry_run=True)
    with patch.object(pipeline, "deliver") as send:
        assert pipeline._deliver_digest([run], cfg, dry_run=True, scheduled=False)
    send.assert_not_called()
    assert "Reader's Digest" in capsys.readouterr().out
    assert pipeline.commit_topic(run) == []
