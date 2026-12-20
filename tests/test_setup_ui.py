"""`scribe setup`: the form writes config.yaml and .env without losing anything."""

import pytest
import yaml

from scribe import cli, setup_ui

FORM = {"topics": ["Precision oncology", "gut microbiome", "gut Microbiome"], "max_age_days": 5, "top_n": 2,
        "email_to": "a@x.com, b@x.com", "email_from": "me@gmail.com", "smtp_password": "abcd efgh ijkl mnop",
        "llm_provider": "ollama", "llm_model": ""}


@pytest.fixture
def paths(tmp_path):
    return tmp_path / "configs" / "config.yaml", tmp_path / ".env"


def test_save_writes_both_files(paths):
    cfg_path, env_path = paths
    setup_ui.save(FORM, cfg_path, env_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert [t["topic"] for t in cfg["topics"]] == ["Precision oncology", "gut microbiome"]   # de-duplicated
    assert cfg["recency"]["max_age_days"] == 5 and cfg["ranking"]["top_n"] == 2
    assert cfg["llm"]["provider"] == "ollama" and cfg["llm"]["model"] == "qwen3:8b"
    env = setup_ui.read_env(env_path)
    assert env["SMTP_PASSWORD"] == "abcdefghijklmnop"
    assert env["SCRIBE_EMAIL_TO"] == "a@x.com, b@x.com" and env["SCRIBE_EMAIL_FROM"] == "me@gmail.com"


def test_save_twice_keeps_settings_and_blank_password(paths):
    cfg_path, env_path = paths
    setup_ui.save(FORM, cfg_path, env_path)
    setup_ui.save({**FORM, "topics": ["precision oncology"], "smtp_password": ""}, cfg_path, env_path, force=True)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert [t["topic"] for t in cfg["topics"]] == ["precision oncology"]
    assert cfg["arxiv"]["max_results"] == 20 and cfg["schedule"]["days"][0] == "mon"   # rest untouched
    assert setup_ui.read_env(env_path)["SMTP_PASSWORD"] == "abcdefghijklmnop"          # blank = keep


def test_per_topic_extras_survive(paths):
    cfg_path, env_path = paths
    setup_ui.save({**FORM, "topics": ["precision oncology"]}, cfg_path, env_path, force=True)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert cfg["topics"][0]["arxiv"]["categories"]            # the template's categories were kept


def test_hosted_provider_sets_key_env(paths):
    cfg_path, env_path = paths
    setup_ui.save({**FORM, "llm_provider": "openai", "llm_model": "gpt-4o-mini", "api_key": "sk-test"},
                  cfg_path, env_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert cfg["llm"]["provider"] == "openai" and cfg["llm"]["api_key_env"] == "OPENAI_API_KEY"
    assert setup_ui.read_env(env_path)["OPENAI_API_KEY"] == "sk-test"


@pytest.mark.parametrize("change", [{"topics": []}, {"email_to": "nope"}, {"email_from": ""},
                                    {"llm_provider": "x"}])
def test_bad_forms_are_rejected(paths, change):
    with pytest.raises(ValueError):
        setup_ui.save({**FORM, **change}, *paths)


def test_state_hides_secrets(paths):
    setup_ui.save(FORM, *paths)
    state = setup_ui.current_state(*paths)
    assert state["has_password"] is True and "abcd" not in str(state)
    assert state["topics"] == ["Precision oncology", "gut microbiome"]


def test_setup_is_a_command():
    assert cli._build_parser().parse_args(["setup"]).func is cli._cmd_setup


def test_existing_settings_are_not_touched_without_a_yes(paths):
    cfg_path, env_path = paths
    assert setup_ui.save(FORM, cfg_path, env_path)["status"] == "created"
    before = (cfg_path.read_text(encoding="utf-8"), env_path.read_text(encoding="utf-8"))

    same = setup_ui.save(FORM, cfg_path, env_path)                       # same answers again
    assert same["status"] == "unchanged"

    changed = {**FORM, "topics": ["something else"], "email_to": "new@x.com"}
    ask = setup_ui.save(changed, cfg_path, env_path)                     # different answers, no yes
    assert ask["status"] == "needs_confirm" and "topics" in ask["changes"] and "send-to address" in ask["changes"]
    assert (cfg_path.read_text(encoding="utf-8"), env_path.read_text(encoding="utf-8")) == before

    assert setup_ui.save(changed, cfg_path, env_path, force=True)["status"] == "updated"   # the yes
    assert "something else" in cfg_path.read_text(encoding="utf-8")


def test_unedited_init_files_count_as_not_set_up(paths):
    cfg_path, env_path = paths
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(setup_ui._template("config.example.yaml"), encoding="utf-8")
    env_path.write_text(setup_ui._template("env.example"), encoding="utf-8")
    assert setup_ui.save(FORM, cfg_path, env_path)["status"] == "created"      # no question: nothing was set up


def test_research_questions_are_followed_as_topics_and_come_back(paths):
    cfg_path, env_path = paths
    q = "Does ctDNA predict relapse in stage II colon cancer?"
    setup_ui.save({**FORM, "questions": [q, "precision oncology"]}, cfg_path, env_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    entries = {t["topic"]: t for t in cfg["topics"]}
    assert entries[q]["question"] is True and "question" not in entries["Precision oncology"]
    assert len(cfg["topics"]) == 3                      # the duplicate of a topic was dropped
    state = setup_ui.current_state(cfg_path, env_path)
    assert state["questions"] == [q] and "Precision oncology" in state["topics"]


def test_cloud_mode_limits_topics_and_needs_no_model_choice(paths):
    cfg_path, env_path = paths
    many = {**FORM, "mode": "cloud", "topics": [f"topic {i}" for i in range(9)]}
    with pytest.raises(ValueError, match="at most 8"):
        setup_ui.save(many, cfg_path, env_path)
    setup_ui.save({**FORM, "mode": "cloud", "llm_provider": ""}, cfg_path, env_path)      # no AI model asked
    assert cfg_path.exists()


def test_long_question_gets_a_short_distinct_database_name():
    from scribe.config import resolve_db_path
    a = resolve_db_path({"topic": "Does " + "x" * 200 + " a?", "db_dir": "data"})
    b = resolve_db_path({"topic": "Does " + "x" * 200 + " b?", "db_dir": "data"})
    assert a != b and len(a) < 90
    assert resolve_db_path({"topic": "precision oncology", "db_dir": "data"}).endswith("scribe_precision_oncology.db")


def test_state_says_when_everything_is_already_saved(paths, monkeypatch, tmp_path):
    cfg_path, env_path = paths
    monkeypatch.setattr(setup_ui, "CLOUD_STATE", tmp_path / "cloud.json")
    fresh = setup_ui.current_state(cfg_path, env_path)                     # first time: nothing saved
    assert fresh["saved"] is False and fresh["summary"]["topics"] == []

    setup_ui.save({**FORM, "questions": ["Does X help Y?"]}, cfg_path, env_path)
    local = setup_ui.current_state(cfg_path, env_path)
    assert local["saved"] is True
    assert local["summary"]["topics"] == ["Precision oncology", "gut microbiome"]
    assert local["summary"]["questions"] == ["Does X help Y?"] and local["summary"]["mode"] == "local"

    # In cloud mode "saved" also needs the GitHub copy to have been set up.
    setup_ui.cloud_mod.save_state({"mode": "cloud"}, setup_ui.CLOUD_STATE)
    assert setup_ui.current_state(cfg_path, env_path)["saved"] is False
    setup_ui.cloud_mod.save_state({"mode": "cloud", "repo": "ann/scribe", "when": "Mon at 09:00"}, setup_ui.CLOUD_STATE)
    cloud = setup_ui.current_state(cfg_path, env_path)
    assert cloud["saved"] is True and cloud["summary"]["repo"] == "ann/scribe" and cloud["summary"]["runs"] == "Mon at 09:00"
    assert "results_repo" not in cloud["cloud"] and "email_direct" not in cloud


def test_page_is_generic_and_its_script_parses():
    import re
    html = (setup_ui.files("scribe") / "templates" / "setup.html").read_text(encoding="utf-8")
    low = html.lower()
    for biomedical in ("precision oncology", "histopathology", "multi-omics", "ctdna"):
        assert biomedical not in low
    assert "any topic" in low and "scribe-state" in html and "email_direct" not in html
    esprima = pytest.importorskip("esprima")
    esprima.parseScript(re.search(r"<script>(.*)</script>", html, re.S).group(1))


def test_launchers_exist_and_run_scribe_setup():
    root = setup_ui.Path(__file__).resolve().parent.parent
    for name in ("start.bat", "start.sh"):
        text = (root / name).read_text(encoding="utf-8")
        assert "scribe" in text and "setup" in text and "python.org" in text and ".venv" in text
