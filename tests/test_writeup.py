"""Tests for the daily digest folder, its zip and index, and the email."""

import zipfile
from unittest.mock import MagicMock, patch

from scribe.delivery.deliver import send_mail_app
from scribe.delivery.writeup import (
    email_subject,
    render_email,
    render_readme,
    render_topic_list,
    save_daily_folder,
    update_index,
)

ITEM = {
    "title": "A &lt;new&gt; method | for X", "summary": "It does things.",
    "key_insight": "Matters a lot.", "relevance_score": 5, "importance_score": 4,
    "citations": 7, "published_date": "2026-12-05T00:00:00Z", "source": "pubmed",
    "url": "https://doi.org/10.1/a", "pdf_url": "https://x.org/a.pdf",
    "venue": "Nature Medicine", "venue_impact": 25.3, "senior_h_index": 88,
    "senior_author": "J. Doe", "institutions": ["Harvard Medical School"],
}
OTHER = {"title": "Minor note", "url": "https://doi.org/10.1/b", "venue": "Small Journal",
         "venue_impact": 1.2, "published_date": "2026-12-06"}
SECTIONS = [
    {"topic": "precision oncology", "items": [ITEM], "all": [ITEM, OTHER],
     "queries": ["precision oncology", "liquid biopsy cancer"]},
]


def test_readme_shows_top_papers_and_links_to_lists():
    md = render_readme(SECTIONS, "2026-12-07", model="qwen3:8b")
    assert md.startswith("# Reader's Digest — Monday, 7 December 2026")
    assert "> 1 topic · top 1 of 2 new papers · summarized by qwen3:8b" in md
    assert "| [Precision oncology](#precision-oncology) | 1 | [2 papers, ranked](precision-oncology.md) |" in md
    assert "### 1. A ‹new› method / for X" in md
    assert "> **Why it matters:** Matters a lot." in md
    assert "| ●●●●● 5/5 | ●●●●○ 4/5 | 25.3 | 88 | 7 |" in md
    assert "**Nature Medicine** · J. Doe, Harvard Medical School · 2026-12-05" in md
    assert "**In short.** It does things." in md
    assert "Searched for: precision oncology · liquid biopsy cancer" in md
    assert "Minor note" not in md


def test_topic_list_ranks_every_paper_and_journals():
    md = render_topic_list(SECTIONS[0], "2026-12-07")
    assert md.index("A ‹new› method") < md.index("Minor note")
    assert "| 1 | ⭐ [A ‹new› method / for X](<https://doi.org/10.1/a>) | Nature Medicine | 25.3 | 88 | 7 | 2026-12-05 |" in md
    assert "## Journals today, by impact" in md
    assert md.index("| 1 | Nature Medicine | 25.3 | 1 |") < md.index("| 2 | Small Journal | 1.2 | 1 |")


def test_email_has_only_top_papers(tmp_path):
    folder = tmp_path / "daily-digest-2026-12-07"
    body = render_email(SECTIONS, "2026-12-07", folder, attached=True)
    assert "①  A ‹new› method / for X" in body and "IN SHORT\n   It does things." in body
    assert "   Journal: Nature Medicine  (impact 25.3)" in body
    assert "   Lab: J. Doe, Harvard Medical School  (h-index 88)" in body
    assert "   •  Precision oncology — top 1 of 2" in body
    assert "Minor note" not in body
    assert "(1 more than shown here)" in body and "in the attached files" in body
    assert email_subject(SECTIONS, "2026-12-07") == "Reader's Digest · 7 Dec 2026 — top 1 of 2 new papers"


def test_daily_folder_zip_and_index(tmp_path):
    folder, zp = save_daily_folder(SECTIONS, "2026-12-07", tmp_path, model="m")
    assert folder == (tmp_path / "2026" / "12" / "daily-digest-2026-12-07").resolve()
    assert {p.name for p in folder.iterdir()} == {"README.md", "precision-oncology.md", "digest.html"}
    assert zp.name == "daily-digest-2026-12-07.zip"
    assert sorted(zipfile.ZipFile(zp).namelist()) == [
        "daily-digest-2026-12-07/README.md", "daily-digest-2026-12-07/digest.html",
        "daily-digest-2026-12-07/precision-oncology.md"]
    again, _ = save_daily_folder(SECTIONS, "2026-12-07", tmp_path)
    assert again.name == "daily-digest-2026-12-07-2"
    save_daily_folder(SECTIONS, "2026-11-30", tmp_path)
    index = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert index.index("December 2026") < index.index("November 2026")
    assert "- [Mon 7 Dec](2026/12/daily-digest-2026-12-07/README.md) — 1 topic" in index
    assert "(run 2)" in index
    assert update_index(tmp_path) == tmp_path / "README.md"


def test_mail_app_attaches_file(tmp_path):
    f = tmp_path / "w.zip"
    f.write_text("x")
    ok = MagicMock(returncode=0, stdout="", stderr="")
    ok.stdout = "sent"
    with patch("scribe.delivery.deliver.sys.platform", "darwin"), \
            patch("scribe.delivery.deliver.subprocess.run", return_value=ok) as m:
        send_mail_app({"recipient": "me@example.com"}, "subj", "hi",
                      attachments=[f, tmp_path / "missing.md"])
    assert m.call_args.kwargs["env"]["SCRIBE_ATTACH"] == str(f.resolve())
    assert "make new attachment" in m.call_args.kwargs["input"]


def test_run_all_saves_folder_and_emails_top_with_zip(tmp_path, monkeypatch):
    from scribe.pipeline import TopicRun, run_all

    monkeypatch.chdir(tmp_path)

    def fake_collect(c, dry_run=False, taken=None):
        r = TopicRun(topic=c["topic"], config=c, db_path="", today="2026-12-07", dry_run=dry_run)
        r.digest_items, r.all_new, r.n_new = [dict(ITEM)], [dict(ITEM), dict(OTHER)], 2
        return r

    with (
        patch("scribe.pipeline.collect_topic", side_effect=fake_collect),
        patch("scribe.pipeline.commit_topic"),
        patch("scribe.pipeline.deliver") as m_deliver,
    ):
        assert run_all(_brief_config(tmp_path)) == 0
    day = tmp_path / "out" / "2026" / "12" / "daily-digest-2026-12-07"
    assert (day / "README.md").exists() and (day / "a.md").exists() and (day / "b.md").exists()
    kw = m_deliver.call_args.kwargs
    assert [p.name for p in kw["files"]] == ["digest.html", "README.md", "a.md", "b.md"]   # same order on every OS
    assert kw["zip_path"].name == "daily-digest-2026-12-07.zip"
    assert kw["subject"] == "Reader's Digest · 7 Dec 2026 — top 2 of 4 new papers"
    assert "Minor note" not in kw["text"]


def _brief_config(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"topics: ['A', 'B']\ndb_path: {tmp_path}/scribe.db\n"
        "delivery_method: [mail_app, markdown]\nemail_config: {recipient: me@example.com}\n"
        "digest: {folder: out}\nllm: {model: qwen3:8b}\n"
    )
    return str(cfg)


def test_nothing_new_sends_nothing(tmp_path, monkeypatch):
    from scribe.pipeline import TopicRun, run_all

    monkeypatch.chdir(tmp_path)

    def empty(c, dry_run=False, taken=None):
        r = TopicRun(topic=c["topic"], config=c, db_path="", today="2026-12-07", dry_run=dry_run)
        return r

    with (
        patch("scribe.pipeline.collect_topic", side_effect=empty),
        patch("scribe.pipeline.deliver") as m_deliver,
    ):
        assert run_all(_brief_config(tmp_path)) == 0
    m_deliver.assert_not_called()
    assert not (tmp_path / "out").exists()


def test_only_topics_with_new_papers_are_included(tmp_path, monkeypatch):
    from scribe.pipeline import TopicRun, run_all

    monkeypatch.chdir(tmp_path)

    def some(c, dry_run=False, taken=None):
        r = TopicRun(topic=c["topic"], config=c, db_path="", today="2026-12-07", dry_run=dry_run)
        r.digest_items = [dict(ITEM)] if c["topic"] == "A" else []
        return r

    with (
        patch("scribe.pipeline.collect_topic", side_effect=some),
        patch("scribe.pipeline.commit_topic"),
        patch("scribe.pipeline.deliver") as m_deliver,
    ):
        assert run_all(_brief_config(tmp_path)) == 0
    body = m_deliver.call_args.kwargs["text"]
    assert "\nA\n" in body and "\nB\n" not in body
    assert m_deliver.call_args.kwargs["subject"].startswith("Reader's Digest · 7 Dec 2026 — top 1 of 1")


def test_passed_over_papers_are_remembered(tmp_path):
    from scribe.pipeline import TopicRun, commit_topic
    from scribe.storage.state import init_db, is_url_seen

    db = str(tmp_path / "s.db")
    init_db(db)
    run = TopicRun(topic="T", config={}, db_path=db, today="2026-12-07", dry_run=False)
    run.digest_items = [{"url": "https://a", "title": "A", "summary": "s", "relevance_score": 4}]
    run.passed_over = [{"url": "https://b", "title": "B", "snippet": "b"}]
    with patch("scribe.pipeline.compute_embedding", return_value=__import__("numpy").zeros(4)):
        commit_topic(run)
    assert is_url_seen("https://a", db) and is_url_seen("https://b", db)
    assert set(run.persisted_urls) == {"https://a", "https://b"}


def test_html_cards():
    from scribe.delivery.writeup import render_html

    page = render_html(SECTIONS, "2026-12-07", attached=True)
    assert page.startswith("<!doctype html>") and "Reader&#x27;s Digest" in page
    assert "Top 1 of 2 new papers today" in page
    assert "A ‹new› method / for X" in page and "Matters a lot." in page
    assert "📰 Nature Medicine · impact 25.3" in page and "h-index 88" in page
    assert 'href="https://doi.org/10.1/a"' in page and "Minor note" not in page
    assert "<script" not in page


def test_smtp_email_has_cards_and_zip(tmp_path):
    from scribe.delivery.deliver import build_message

    z = tmp_path / "daily-digest-2026-12-07.zip"
    z.write_bytes(b"PK\x03\x04")
    msg = build_message("S", "me@example.com", ["me@example.com"], "plain body",
                        html="<b>cards</b>", attachments=[z], sender_name="Reader's Digest")
    assert msg.get_content_type() == "multipart/mixed" and msg["Subject"] == "S"
    alt, att = msg.get_payload()
    assert [p.get_content_type() for p in alt.get_payload()] == ["text/plain", "text/html"]
    assert "cards" in alt.get_payload()[1].get_payload(decode=True).decode()
    assert att.get_filename() == "daily-digest-2026-12-07.zip"
    assert msg["From"] == "Reader's Digest <me@example.com>"


def test_gmail_failure_falls_back_to_mail_app(tmp_path, monkeypatch):
    from scribe.delivery import deliver as d

    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    calls = []
    monkeypatch.setattr(d, "send_mail_app", lambda cfg, subject, text, files=None: calls.append(files))
    cfg = {"delivery_method": ["email", "markdown"],
           "email_config": {"recipient": "me@example.com", "sender": "me@example.com",
                            "smtp_host": "h", "smtp_port": 465, "fallback": "mail_app"}}
    assert d.deliver(cfg, "S", "text", html="<b>x</b>", files=["a.md"]) == "mail_app"
    assert calls == [["a.md"]]


def test_journal_table_merges_case_variants():
    from scribe.delivery.writeup import _journal_table
    table = _journal_table([
        {"venue": "Nature Communications", "venue_impact": 20.7},
        {"venue": "Nature communications"},
        {"venue": "The Lancet Oncology", "venue_impact": 13.6},
        {"venue": "Lancet oncology"},
    ])
    assert table.count("ature") == 1 and table.count("ancet") == 1
    assert "| Nature Communications | 20.7 | 2 |" in table
