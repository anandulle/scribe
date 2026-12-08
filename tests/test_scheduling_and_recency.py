"""
Tests for the daily-automation features: recency filtering, the arXiv source,
multi-source / multi-topic config, multi-recipient email, and the scheduler.
"""

from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scribe.config import (
    expand_topics,
    get_schedule_config,
    get_search_providers,
    parse_schedule_time,
    resolve_db_path,
)
from scribe.sources.providers import (
    ArxivSearchProvider,
    FanOutSearchProvider,
    create_search_provider,
)
from scribe.sources.search import filter_by_recency, parse_published_date, recency_cutoff

TODAY = date(2026, 12, 7)


# ---------------------------------------------------------------------------
# Recency
# ---------------------------------------------------------------------------

class TestParsePublishedDate:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("2026-12-05", date(2026, 12, 5)),
            ("2026-12-05T10:00:00Z", date(2026, 12, 5)),
            ("Fri, 05 Dec 2026 10:00:00 GMT", date(2026, 12, 5)),
            ("Dec 5, 2026", date(2026, 12, 5)),
            ("3 days ago", date(2026, 12, 4)),
            ("1 week ago", date(2026, 11, 30)),
            ("5 hours ago", TODAY),
            ("a day ago", date(2026, 12, 6)),
        ],
    )
    def test_formats(self, value, expected):
        assert parse_published_date(value, today=TODAY) == expected

    @pytest.mark.parametrize("value", [None, "", "sometime", "not a date"])
    def test_unparseable_returns_none(self, value):
        assert parse_published_date(value, today=TODAY) is None


class TestRecencyFilter:
    def test_cutoff_disabled(self):
        assert recency_cutoff(None) is None
        assert recency_cutoff(0) is None

    def test_cutoff(self):
        assert recency_cutoff(3, today=TODAY) == date(2026, 12, 4)

    def test_drops_old_keeps_recent_and_undated(self):
        results = [
            {"url": "new", "published_date": "2026-12-06"},
            {"url": "old", "published_date": "2026-10-01"},
            {"url": "nodate", "published_date": None},
        ]
        kept = filter_by_recency(results, date(2026, 12, 4))
        assert [r["url"] for r in kept] == ["new", "nodate"]

    def test_drop_undated(self):
        results = [{"url": "nodate", "published_date": None}]
        assert filter_by_recency(results, date(2026, 12, 4), drop_undated=True) == []

    def test_no_cutoff_is_passthrough(self):
        results = [{"url": "old", "published_date": "2000-01-01"}]
        assert filter_by_recency(results, None) == results


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

_ARXIV_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2612.01234v2</id>
    <published>2026-12-05T17:00:00Z</published>
    <title>A New   Contrastive
      Method</title>
    <summary>  We propose a method.  </summary>
    <author><name>Ada Lovelace</name></author>
    <author><name>Alan Turing</name></author>
  </entry>
  <entry>
    <id>http://arxiv.org/api/errors#bad_query</id>
    <title>Error</title>
  </entry>
</feed>"""


class TestArxivProvider:
    def test_parse_feed(self):
        results = ArxivSearchProvider.parse_feed(_ARXIV_FEED, "q")
        assert len(results) == 1  # error entry skipped
        r = results[0]
        assert r.url == "https://arxiv.org/abs/2612.01234"
        assert r.title == "A New Contrastive Method"
        assert r.published_date == "2026-12-05"
        assert r.source == "arxiv"
        assert "Ada Lovelace, Alan Turing" in r.content
        assert "We propose a method." in r.content

    def test_query_strips_filler_words_and_years(self):
        q = ArxivSearchProvider.build_search_query(
            "contrastive learning new paper 2026", [], None, TODAY
        )
        assert q == 'all:"contrastive learning"'

    def test_query_with_categories_and_dates(self):
        q = ArxivSearchProvider.build_search_query(
            "contrastive learning", ["cs.LG", "cs.CV"], date(2026, 12, 4), TODAY
        )
        assert "(cat:cs.LG OR cat:cs.CV)" in q
        assert "submittedDate:[202612040000 TO 202612072359]" in q

    def test_long_query_uses_and(self):
        q = ArxivSearchProvider.build_search_query(
            "self supervised graph contrastive pretraining", [], None, TODAY
        )
        assert q.count(" AND ") == 4

    def test_search_calls_api(self):
        provider = ArxivSearchProvider(max_age_days=3, request_delay_seconds=0)
        response = MagicMock(text=_ARXIV_FEED)
        with patch("scribe.sources.providers.httpx.Client") as m_client:
            m_client.return_value.__enter__.return_value.get.return_value = response
            results = provider.search("contrastive learning", 5)
        params = m_client.return_value.__enter__.return_value.get.call_args.kwargs["params"]
        assert params["sortBy"] == "submittedDate"
        assert "submittedDate:[" in params["search_query"]
        assert len(results) == 1


class TestProviderFactory:
    def test_list_builds_fanout(self):
        p = create_search_provider(["arxiv", "pubmed"], max_age_days=3)
        assert isinstance(p, FanOutSearchProvider)

    def test_single_item_list(self):
        assert isinstance(create_search_provider(["arxiv"]), ArxivSearchProvider)

    def test_arxiv_options(self):
        p = create_search_provider("arxiv", source_options={"arxiv": {"categories": ["cs.LG"], "max_results": 7}})
        assert p._categories == ["cs.LG"] and p._max_results == 7


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class TestConfig:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            (None, ["pubmed", "europepmc", "openalex", "arxiv"]),
            ("pubmed", ["pubmed"]),
            (["openalex", "arxiv"], ["openalex", "arxiv"]),
            (["arxiv", "arxiv"], ["arxiv"]),
        ],
    )
    def test_search_providers(self, raw, expected):
        cfg = {} if raw is None else {"search_provider": raw}
        assert get_search_providers(cfg) == expected

    def test_invalid_provider(self):
        with pytest.raises(ValueError):
            get_search_providers({"search_provider": ["bing"]})
        with pytest.raises(ValueError):
            get_search_providers({"search_provider": "tavily"})   # removed

    def test_schedule_time(self):
        assert parse_schedule_time("10:30") == (10, 30)
        with pytest.raises(ValueError):
            parse_schedule_time("25:00")
        with pytest.raises(ValueError):
            get_schedule_config({"schedule": {"time": "ten"}})

    def test_expand_single_topic(self):
        cfg = {"topic": "x"}
        assert expand_topics(cfg) == [cfg]

    def test_expand_topics_merges_and_separates_dbs(self):
        cfg = {
            "topic": "ignored",
            "db_path": "data/scribe.db",
            "email_config": {"smtp_host": "h", "recipient": "a@x"},
            "topics": ["Topic A", {"topic": "B", "email_config": {"recipient": ["b@x"]}}],
        }
        a, b = expand_topics(cfg)
        assert a["topic"] == "Topic A" and b["topic"] == "B"
        assert resolve_db_path(a) == str(Path("data") / "scribe_topic_a.db")
        assert b["email_config"] == {"smtp_host": "h", "recipient": ["b@x"]}

    def test_expand_topics_requires_topic(self):
        with pytest.raises(ValueError):
            expand_topics({"topics": [{"search_queries": ["x"]}]})


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

class _Stack:
    def __init__(self, patches):
        self._patches = patches

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


class TestScheduler:
    def test_too_early(self):
        from scribe import scheduler

        sched = {"time": "10:30"}
        assert scheduler.too_early(sched, datetime(2026, 12, 7, 9, 0))
        assert not scheduler.too_early(sched, datetime(2026, 12, 7, 10, 30))
        assert not scheduler.too_early(sched, datetime(2026, 12, 7, 15, 0))

    def test_once_per_day(self, tmp_path):
        from scribe import scheduler

        cfg = {"topic": "x", "db_path": str(tmp_path / "x.db")}
        assert not scheduler.already_ran_today(cfg, TODAY)
        scheduler.mark_success(cfg, TODAY)
        assert scheduler.already_ran_today(cfg, TODAY)
        assert not scheduler.already_ran_today(cfg, date(2026, 12, 8))

    def test_build_plist_weekdays_and_windows(self, tmp_path):
        from scribe import scheduler

        config_file = tmp_path / "config.yaml"
        config_file.write_text("topic: x\n")
        sched = get_schedule_config({})
        plist = scheduler.build_plist(sched, config_file, python="/venv/bin/python")
        entries = plist["StartCalendarInterval"]
        assert {e["Weekday"] for e in entries} == {1, 2, 3, 4, 5}  # Mon–Fri, never Sat/Sun
        times = sorted({(e["Hour"], e["Minute"]) for e in entries})
        assert times == [(10, 0), (10, 15), (10, 30), (10, 45),
                         (17, 0), (17, 15), (17, 30), (17, 45)]
        assert len(entries) == 5 * 8
        assert plist["RunAtLoad"] is True
        assert plist["WorkingDirectory"] == str(tmp_path.resolve())
        assert plist["ProgramArguments"][:5] == ["/venv/bin/python", "-m", "scribe", "run", "--scheduled"]

    def test_defaults_are_weekdays_with_permission(self):
        sched = get_schedule_config({})
        assert sched["days"] == ["mon", "tue", "wed", "thu", "fri"]
        assert sched["ask_permission"] is True
        assert (sched["time"], sched["until"]) == ("10:00", "11:00")
        assert (sched["evening_notice"], sched["evening_until"]) == ("17:00", "18:00")

    def test_invalid_window_rejected(self):
        with pytest.raises(ValueError):
            get_schedule_config({"schedule": {"time": "11:00", "until": "10:00"}})

    def test_skip_reason(self):
        from scribe import scheduler

        sched = get_schedule_config({})
        mon = datetime(2026, 12, 7, 10, 20)  # a Monday
        assert scheduler.skip_reason(sched, mon) is None
        assert "before" in scheduler.skip_reason(sched, mon.replace(hour=9))
        assert "after" in scheduler.skip_reason(sched, mon.replace(hour=11, minute=0))
        assert "Saturday" in scheduler.skip_reason(sched, datetime(2026, 12, 12, 10, 20))
        assert "Sunday" in scheduler.skip_reason(sched, datetime(2026, 12, 13, 10, 20))

    def test_evening_window(self):
        from scribe import scheduler

        sched = get_schedule_config({})
        assert scheduler.in_evening_window(sched, datetime(2026, 12, 7, 17, 30))
        assert not scheduler.in_evening_window(sched, datetime(2026, 12, 7, 18, 0))
        assert not scheduler.in_evening_window(sched, datetime(2026, 12, 12, 17, 30))  # Sat

    def test_next_run_day_text(self):
        from scribe import scheduler

        sched = get_schedule_config({})
        assert scheduler.next_run_day_text(sched, date(2026, 12, 7)) == "tomorrow"   # Mon
        assert scheduler.next_run_day_text(sched, date(2026, 12, 11)) == "Monday"    # Fri

    def test_ask_permission_buttons(self):
        from scribe import scheduler

        def fake(stdout):
            return MagicMock(returncode=0, stdout=stdout, stderr="")

        with patch("sys.platform", "darwin"), patch("subprocess.run", return_value=fake("Start\n")) as m:
            assert scheduler.ask_permission("Do it?", 5) == "start"
        args = m.call_args.args[0]
        assert args[:2] == ["osascript", "-"] and args[2] == "Do it?" and args[4] == "300"
        assert args[5:] == ["Not today", "Start"]
        with patch("sys.platform", "darwin"), patch("subprocess.run", return_value=fake("Not today")):
            assert scheduler.ask_permission("x", 5) == "skip"
        with patch("sys.platform", "darwin"), patch("subprocess.run", return_value=fake("__no_answer__")):
            assert scheduler.ask_permission("x", 5) == "no_answer"
        with patch("sys.platform", "linux"):
            assert scheduler.ask_permission("x", 5) == "no_answer"

    def test_single_instance(self, tmp_path):
        from scribe import scheduler

        with scheduler.single_instance(tmp_path) as first:
            assert first
            with scheduler.single_instance(tmp_path) as second:
                assert not second
        with scheduler.single_instance(tmp_path) as again:
            assert again


def _empty_run(config, dry_run=False, taken=None):
    """A topic run that found nothing new (so nothing is saved or sent)."""
    from scribe.pipeline import TopicRun

    return TopicRun(topic=config["topic"], config=config, db_path="", today=TODAY.isoformat())


class TestRunAll:
    def _write_config(self, tmp_path, extra=""):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            f"topics: ['A', 'B']\ndb_path: {tmp_path}/scribe.db\n"
            "delivery_method: markdown\n"
            "schedule: {network_wait_seconds: 0}\n" + extra
        )
        return str(cfg)

    @staticmethod
    def _morning(answer="start", ready=True):
        return _Stack([
            patch("scribe.scheduler.in_evening_window", return_value=False),
            patch("scribe.scheduler.skip_reason", return_value=None),
            patch("scribe.scheduler.ask_permission", return_value=answer),
            patch("scribe.scheduler.wait_until_ready", return_value=ready),
            patch("scribe.scheduler.notify"),
        ])

    def test_runs_every_topic_and_continues_after_failure(self, tmp_path):
        from scribe.pipeline import run_all

        calls = []

        def fake_run(config, dry_run=False, taken=None):
            calls.append(config["topic"])
            if config["topic"] == "A":
                raise RuntimeError("search failed")
            return _empty_run(config)

        with patch("scribe.pipeline.collect_topic", side_effect=fake_run):
            code = run_all(self._write_config(tmp_path))
        assert calls == ["A", "B"]
        assert code == 1

    def test_scheduled_outside_window_does_nothing(self, tmp_path):
        from scribe.pipeline import run_all

        with (
            patch("scribe.scheduler.in_evening_window", return_value=False),
            patch("scribe.scheduler.skip_reason", return_value="Saturday is not a run day"),
            patch("scribe.scheduler.ask_permission") as m_ask,
            patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run,
        ):
            assert run_all(self._write_config(tmp_path), scheduled=True) == 0
        m_ask.assert_not_called()
        m_run.assert_not_called()

    def test_scheduled_runs_only_after_start_and_once_per_day(self, tmp_path):
        from scribe.pipeline import run_all

        cfg = self._write_config(tmp_path)
        with self._morning("start"), patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run:
            assert run_all(cfg, scheduled=True) == 0
            assert m_run.call_count == 2
            assert run_all(cfg, scheduled=True) == 0
            assert m_run.call_count == 2  # second trigger the same day does nothing

    def test_not_today_stops_asking(self, tmp_path):
        from scribe import scheduler
        from scribe.pipeline import run_all

        cfg = self._write_config(tmp_path)
        with self._morning("skip"), patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run:
            assert run_all(cfg, scheduled=True) == 0
            assert scheduler.ask_permission.call_count == 1
            assert run_all(cfg, scheduled=True) == 0
            assert scheduler.ask_permission.call_count == 1  # not asked again today
        m_run.assert_not_called()

    def test_no_answer_asks_again(self, tmp_path):
        from scribe import scheduler
        from scribe.pipeline import run_all

        cfg = self._write_config(tmp_path)
        with self._morning("no_answer"), patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run:
            run_all(cfg, scheduled=True)
            run_all(cfg, scheduled=True)
            assert scheduler.ask_permission.call_count == 2
        m_run.assert_not_called()

    def test_permission_message_is_clear(self, tmp_path):
        from scribe.config import expand_topics, load_config
        from scribe.pipeline import permission_message

        cfg = load_config(self._write_config(
            tmp_path, "search_provider: [arxiv]\nrecency: {max_age_days: 3}\n"
            "llm: {model: 'deepseek-r1:8b'}\n"
        ))
        msg = permission_message(cfg, expand_topics(cfg))
        assert "A, B" in msg and "arXiv" in msg and "last 3 days" in msg
        assert "deepseek-r1:8b" in msg and "Start" in msg

    def test_evening_notice_once(self, tmp_path):
        from scribe.pipeline import run_all

        cfg = self._write_config(tmp_path)
        with (
            patch("scribe.scheduler.in_evening_window", return_value=True),
            patch("scribe.scheduler.show_evening_notice") as m_notice,
            patch("scribe.scheduler.ask_permission") as m_ask,
            patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run,
        ):
            assert run_all(cfg, scheduled=True) == 0
            assert run_all(cfg, scheduled=True) == 0
        assert m_notice.call_count == 1
        m_ask.assert_not_called()
        m_run.assert_not_called()

    def test_scheduled_waits_for_readiness(self, tmp_path):
        from scribe.pipeline import run_all

        with self._morning("start", ready=False), patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run:
            assert run_all(self._write_config(tmp_path), scheduled=True) == 1
        m_run.assert_not_called()

    def test_only_topic(self, tmp_path):
        from scribe.pipeline import run_all

        with patch("scribe.pipeline.collect_topic", side_effect=_empty_run) as m_run:
            run_all(self._write_config(tmp_path), only_topic="b")
        assert [c.args[0]["topic"] for c in m_run.call_args_list] == ["B"]


def test_topic_without_queries_searches_its_own_name():
    cfg = {
        "search_queries": ["shared query"],
        "topics": [{"topic": "A"}, {"topic": "B", "search_queries": ["b1", "b2"]}],
    }
    a, b = expand_topics(cfg)
    assert a["search_queries"] == ["A"]
    assert b["search_queries"] == ["b1", "b2"]
