"""The safety net for GitHub's scheduler (scribe.watchdog): decisions, popup flow, and the Windows task script."""
from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import httpx
import pytest

from scribe import cloud, watchdog

CRON = "30 3 * * 1-5"          # Mon-Fri 03:30 UTC = 09:00 IST
MON_1026 = datetime(2026, 12, 21, 4, 56, tzinfo=UTC)      # Monday, 10:26 IST


def run(created: str, status: str = "completed", conclusion: str | None = "success") -> dict:
    return {"created_at": created, "status": status, "conclusion": conclusion, "event": "workflow_dispatch"}


def test_last_due_is_the_latest_firing_on_a_scheduled_weekday():
    assert watchdog.last_due(CRON, MON_1026) == datetime(2026, 12, 21, 3, 30, tzinfo=UTC)
    before = datetime(2026, 12, 21, 3, 0, tzinfo=UTC)               # before today's time: Friday's slot
    assert watchdog.last_due(CRON, before) == datetime(2026, 12, 18, 3, 30, tzinfo=UTC)
    assert watchdog.last_due("nonsense", MON_1026) is None
    assert watchdog.last_due("0 5 * * 0,6", MON_1026) == datetime(2026, 12, 20, 5, 0, tzinfo=UTC)   # Sunday=0


@pytest.mark.parametrize("runs, expected", [
    ([], "missing"),                                                                       # nothing started
    ([run("2026-12-20T16:57:32Z")], "missing"),                                            # only yesterday's run
    ([run("2026-12-21T05:00:00Z", "in_progress", None)], "ok"),                            # running
    ([run("2026-12-21T04:00:00Z")], "ok"),                                                 # finished fine
    ([run("2026-12-21T04:00:00Z", conclusion="failure")], "failed"),
    ([run("2026-12-21T04:00:00Z", conclusion="cancelled")], "missing"),                    # cancelled does not count
    ([run("2026-12-21T04:00:00Z", conclusion="skipped")], "missing"),
    ([run("2026-12-21T03:29:00Z")], "ok"),                                                 # created just before the due time
])
def test_assess(runs, expected):
    assert watchdog.assess(CRON, runs, MON_1026)["status"] == expected


def test_nothing_is_due_on_a_weekend():
    sunday = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    assert watchdog.assess(CRON, [], sunday)["status"] == "no_schedule_today"


def fake_github(runs: list[dict], seen: list[tuple[str, str]]) -> cloud.GitHub:
    wf = f"on:\n  schedule:\n    - cron: \"{CRON}\"\n"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path))
        if path == "/repos/alice/scribe":
            return httpx.Response(200, json={"default_branch": "main"})
        if path.endswith("/contents/" + cloud.WORKFLOW_PATH):
            return httpx.Response(200, json={"content": base64.b64encode(wf.encode()).decode()})
        if path.endswith("/runs"):
            return httpx.Response(200, json={"workflow_runs": runs})
        if path.endswith("/dispatches") and request.method == "POST":
            seen.append(("BODY", json.dumps(json.loads(request.content))))
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "unexpected " + path})

    return cloud.GitHub("tok", transport=httpx.MockTransport(handler))


def starts(seen):
    return [m for m, p in seen if m == "POST"]


def test_missing_run_asks_and_starts_the_full_digest_on_yes(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_PATH", tmp_path / "w.log")
    seen, asked = [], []
    out = watchdog.check("alice/scribe", now=MON_1026, gh=fake_github([], seen),
                         ask=lambda text, title="", ask=True: asked.append(text) or True)
    assert out == "started" and starts(seen) == ["POST"]
    body = json.loads(next(b for m, b in seen if m == "BODY"))
    assert body == {"ref": "main", "inputs": {"smoke_test": "false", "resend_last": "false"}}      # the full run
    assert "was due at 09:00" in asked[0] or "was due at" in asked[0]
    assert (tmp_path / "w.log").read_text(encoding="utf-8").count("started the full digest") == 1


def test_no_answer_starts_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_PATH", tmp_path / "w.log")
    seen = []
    out = watchdog.check("alice/scribe", now=MON_1026, gh=fake_github([], seen), ask=lambda *a, **k: False)
    assert out == "declined" and starts(seen) == []


def test_a_run_that_already_started_is_left_alone_and_nothing_pops_up(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_PATH", tmp_path / "w.log")
    seen = []

    def never(*a, **k):
        raise AssertionError("must not ask")

    out = watchdog.check("alice/scribe", now=MON_1026, gh=fake_github([run("2026-12-21T04:10:00Z", "in_progress", None)], seen),
                         ask=never)
    assert out == "ok" and starts(seen) == []


def test_a_failed_run_offers_to_run_again(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_PATH", tmp_path / "w.log")
    asked = []
    out = watchdog.check("alice/scribe", now=MON_1026, gh=fake_github([run("2026-12-21T04:00:00Z", conclusion="failure")], []),
                         ask=lambda text, title="", ask=True: asked.append(text) or False)
    assert out == "declined" and "did not finish successfully" in asked[0]


def test_dry_run_and_weekend(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_PATH", tmp_path / "w.log")
    seen = []
    assert watchdog.check("alice/scribe", now=MON_1026, gh=fake_github([], seen), dry_run=True) == "missing"
    assert starts(seen) == []
    sunday = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    assert watchdog.check("alice/scribe", now=sunday, gh=fake_github([], seen)) == "no_schedule_today"
    assert starts(seen) == []


def test_windows_task_script_is_daily_catches_up_and_escapes_quotes():
    script = watchdog.task_script(r"C:\Python311\pythonw.exe", r"C:\Users\O'Brien\scribe", "10:00")
    assert "New-ScheduledTaskTrigger -Daily -At '10:00'" in script
    assert "-StartWhenAvailable" in script and "-m scribe watchdog" in script
    assert r"C:\Users\O''Brien\scribe" in script and "Scribe digest check" in script
    with pytest.raises(cloud.CloudError):
        watchdog.task_script("py", "dir", "ten o'clock")


def test_popup_preview_starts_nothing():
    shown = []
    assert watchdog.demo(ask=lambda text, title="", ask=True: shown.append((text, ask)) or True) == "preview-yes"
    assert [a for _, a in shown] == [True, False] and "only a preview" in shown[0][0]
    assert watchdog.demo(ask=lambda *a, **k: False) == "preview-no"
