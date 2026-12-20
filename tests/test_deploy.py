"""Tests for the cloud run (deploy/): config prep, email capture, and the GitHub-side sender."""

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from scribe import pipeline
from scribe.config import expand_topics, load_config
from scribe.delivery.deliver import DeliveryError

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"deploy_{name}", DEPLOY / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


prepare_config = _load("prepare_config")
run_capture = _load("run_capture")
send_digest = _load("send_digest")

EXAMPLE = (DEPLOY / "config.kaggle.example.yaml").read_text(encoding="utf-8")

ITEM = {"title": "A new method for X", "summary": "It does things.", "key_insight": "Matters.",
        "relevance_score": 5, "importance_score": 4, "citations": 7, "source": "pubmed",
        "published_date": "2026-12-05T00:00:00Z", "url": "https://doi.org/10.1/a"}


# ---- prepare_config ------------------------------------------------------------------

def test_prepare_config_forces_kaggle_safe_settings():
    raw = EXAMPLE + "\nemail_config: {recipient: me@example.com}\n"
    cfg = prepare_config.build(raw.replace('delivery_method: ["markdown"]',
                                           'delivery_method: ["email"]'), smoke=False)
    assert cfg["delivery_method"] == ["markdown"]          # Kaggle must never send email
    assert cfg["llm"]["provider"] == "ollama" and cfg["llm"]["model"] == "qwen3:30b"
    assert len(cfg["topics"]) == 3


def test_prepare_config_smoke_test_is_small():
    cfg = prepare_config.build(EXAMPLE, smoke=True)
    assert cfg["llm"]["model"] == "qwen3:0.6b"
    assert len(cfg["topics"]) == 1 and cfg["ranking"]["top_n"] == 1


def test_prepare_config_rejects_empty_secret():
    with pytest.raises(SystemExit):
        prepare_config.build("", smoke=False)


def test_example_config_loads_with_scribes_own_loader(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(prepare_config.build(EXAMPLE, smoke=False)), encoding="utf-8")
    topics = expand_topics(load_config(str(path)))
    assert [t["topic"] for t in topics][0] == "precision oncology"
    assert all(t["delivery_method"] == ["markdown"] for t in topics)


# ---- run_capture: Scribe builds the email, we only intercept the send ----------------

def test_capture_saves_the_exact_email_scribe_would_send(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setattr(run_capture, "OUT", out)
    monkeypatch.setattr(pipeline, "deliver", run_capture.capture)
    monkeypatch.setattr(pipeline, "commit_topic", lambda run: [])   # no embedding model needed
    cfg = {"delivery_method": ["markdown"], "digest": {"folder": str(tmp_path / "digests")},
           "llm": {"model": "qwen3:30b"}}
    run = pipeline.TopicRun(topic="precision oncology", config=cfg, db_path=str(tmp_path / "x.db"),
                            today="2026-12-07", digest_items=[ITEM], all_new=[ITEM], n_new=1)
    assert pipeline._deliver_digest([run], cfg, dry_run=False, scheduled=False) is True

    mail = json.loads((out / "email.json").read_text(encoding="utf-8"))
    assert mail["subject"].startswith("Reader's Digest") and "top 1 of 1" in mail["subject"]
    assert "A new method for X" in mail["text"] and "<html" in mail["html"].lower()
    assert (out / mail["zip"]).is_file()


# ---- send_digest ---------------------------------------------------------------------

def _out(tmp_path, status="ok", email=True):
    out = tmp_path / "out"
    out.mkdir()
    (out / "result.json").write_text(json.dumps({"status": status, "exit_code": 0}))
    if email:
        (out / "d.zip").write_bytes(b"PK")
        (out / "email.json").write_text(json.dumps(
            {"subject": "Reader's Digest · 7 Dec 2026", "text": "plain", "html": "<p>hi</p>",
             "zip": "d.zip"}), encoding="utf-8")
    return out


def test_send_digest_sends_captured_email_unchanged(tmp_path, monkeypatch):
    sent = {}
    monkeypatch.setattr(send_digest, "send_smtp",
                        lambda cfg, subject, text, html, att: sent.update(
                            cfg=cfg, subject=subject, text=text, html=html, att=att))
    monkeypatch.setenv("SCRIBE_EMAIL_TO", "to@example.com")
    monkeypatch.setenv("SCRIBE_EMAIL_FROM", "from@example.com")
    assert send_digest.main(_out(tmp_path)) == 0
    assert sent["subject"] == "Reader's Digest · 7 Dec 2026"
    assert sent["text"] == "plain" and sent["html"] == "<p>hi</p>"
    assert sent["cfg"]["recipient"] == "to@example.com" and sent["cfg"]["smtp_port"] == 465
    assert [p.name for p in sent["att"]] == ["d.zip"]


def test_send_digest_nothing_to_send_is_success(tmp_path, monkeypatch):
    monkeypatch.setattr(send_digest, "send_smtp", lambda *a, **k: pytest.fail("must not send"))
    assert send_digest.main(_out(tmp_path, email=False)) == 0


def test_send_digest_failed_run_fails_so_state_is_not_saved(tmp_path):
    assert send_digest.main(_out(tmp_path, status="failed")) == 1
    assert send_digest.main(tmp_path / "missing") == 1


def test_send_digest_smtp_error_fails_so_state_is_not_saved(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise DeliveryError("login failed")
    monkeypatch.setattr(send_digest, "send_smtp", boom)
    assert send_digest.main(_out(tmp_path)) == 1


# ---- kaggle_run: the file hand-off that does not need Kaggle -------------------------

kaggle_run = _load("kaggle_run")


def _point_kaggle_dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(kaggle_run, "RUN", tmp_path / "run")
    monkeypatch.setattr(kaggle_run, "OUT", tmp_path / "out")
    (tmp_path / "out").mkdir()


def test_dataset_files_land_where_scribe_expects(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    ds = tmp_path / "ds"
    ds.mkdir()
    for name in ("config.yaml", "scribe_x.db", "auto_queries.json", "dataset-metadata.json"):
        (ds / name).write_text(name)
    kaggle_run.prepare_inputs(ds / "config.yaml")
    run = tmp_path / "run"
    assert (run / "configs" / "config.yaml").read_text() == "config.yaml"
    assert sorted(p.name for p in (run / "data").iterdir()) == ["auto_queries.json", "scribe_x.db"]


def test_outputs_keep_state_and_digests_but_not_logs(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    run = tmp_path / "run"
    (run / "data").mkdir(parents=True)
    (run / "digests" / "2026" / "12").mkdir(parents=True)
    (run / "data" / "scribe_x.db").write_text("db")
    (run / "data" / "scribe.log").write_text("log")
    (run / "digests" / "2026" / "12" / "d.zip").write_text("zip")
    kaggle_run.collect_outputs()
    out = tmp_path / "out"
    assert (out / "data" / "scribe_x.db").exists() and not (out / "data" / "scribe.log").exists()
    assert (out / "digests" / "2026" / "12" / "d.zip").exists()


def test_finish_always_leaves_a_result_for_the_sender(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    kaggle_run.finish("failed", 3, "m")
    assert json.loads((tmp_path / "out" / "result.json").read_text()) == {
        "status": "failed", "exit_code": 3, "model": "m"}


# ---- the workflow itself: guards that protect your secrets and your data ---------------

WORKFLOW = yaml.safe_load(
    (DEPLOY.parent / ".github" / "workflows" / "daily-digest.yml").read_text(encoding="utf-8"))
STEPS = WORKFLOW["jobs"]["digest"]["steps"]


def _step(prefix):
    return next(i for i, s in enumerate(STEPS) if s.get("name", "").startswith(prefix))


def test_workflow_is_off_until_enabled_and_never_runs_on_pull_requests():
    assert "vars.ENABLE_DIGEST" in WORKFLOW["jobs"]["digest"]["if"]
    assert set(WORKFLOW[True]) == {"schedule", "workflow_dispatch"}    # YAML reads `on:` as True


def test_workflow_sends_email_before_saving_state():
    assert _step("Email the digest") < _step("Save state")
    assert "smoke_test" in STEPS[_step("Save state")]["if"]            # a smoke test saves nothing


def test_workflow_never_pastes_a_secret_into_a_shell_command():
    for step in STEPS:
        assert "secrets." not in step.get("run", ""), step.get("name")
