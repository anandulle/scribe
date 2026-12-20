"""Tests for the cloud run (deploy/): config prep, Kaggle worker, email capture, and the GitHub-side sender."""

import importlib.util
import json
import re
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
kaggle_run = _load("kaggle_run")

EXAMPLE = (DEPLOY / "config.kaggle.example.yaml").read_text(encoding="utf-8")

ITEM = {"title": "A new method for X", "summary": "It does things.", "key_insight": "Matters.",
        "relevance_score": 5, "importance_score": 4, "citations": 7, "source": "pubmed",
        "published_date": "2026-12-05T00:00:00Z", "url": "https://doi.org/10.1/a"}


# ---- prepare_config ------------------------------------------------------------------

def test_prepare_config_forces_markdown_delivery():
    raw = EXAMPLE + "\nemail_config: {recipient: me@example.com}\n"
    cfg = prepare_config.build(raw.replace('delivery_method: ["markdown"]',
                                           'delivery_method: ["email"]'), smoke=False)
    assert cfg["delivery_method"] == ["markdown"]          # Kaggle must never send email
    assert len(cfg["topics"]) == 3


def test_prepare_config_smoke_test_is_small():
    cfg = prepare_config.build(EXAMPLE, smoke=True)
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


# ---- kaggle_run: everything except the GPU -------------------------------------------

def _point_kaggle_dirs(monkeypatch, tmp_path):
    for name, sub in (("INPUT", "input"), ("WORK", "work"), ("RUN", "run")):
        monkeypatch.setattr(kaggle_run, name, tmp_path / sub)
        (tmp_path / sub).mkdir(exist_ok=True)
    monkeypatch.setattr(kaggle_run, "VLLM_LOG", tmp_path / "vllm.log")


def _dataset(tmp_path, token="tok1", name="scribe-state"):
    ds = tmp_path / "input" / name
    ds.mkdir(parents=True)
    (ds / "job.json").write_text(json.dumps({"token": token, "vllm_version": "0.35.0", "max_minutes": 60}))
    (ds / "config.yaml").write_text(yaml.safe_dump({"topics": [{"topic": "t"}],
                                                    "llm": {"think": False, "context_chars": 5000}}))
    (ds / "scribe_x.db").write_text("db")
    (ds / "auto_queries.json").write_text("{}")
    (ds / "dataset-metadata.json").write_text("{}")
    return ds


def test_job_with_the_wrong_token_is_rejected(tmp_path, monkeypatch):
    """Kaggle can hand the notebook an older dataset version: that must not silently run."""
    _point_kaggle_dirs(monkeypatch, tmp_path)
    _dataset(tmp_path, token="old-run")
    monkeypatch.setattr(kaggle_run, "TOKEN", "this-run")
    assert kaggle_run.find_job() is None
    _dataset(tmp_path, token="this-run", name="newer")
    job_dir, job = kaggle_run.find_job()
    assert job["token"] == "this-run" and job_dir.name == "newer"


def test_dataset_files_land_where_scribe_expects(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    kaggle_run.prepare_inputs(_dataset(tmp_path))
    run = tmp_path / "run"
    assert (run / "configs" / "config.yaml").exists()
    assert sorted(p.name for p in (run / "data").iterdir()) == ["auto_queries.json", "scribe_x.db"]


def test_outputs_keep_state_and_digests_but_not_logs(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    run = tmp_path / "run"
    (run / "data").mkdir(parents=True, exist_ok=True)
    (run / "digests" / "2026" / "12").mkdir(parents=True)
    (run / "data" / "scribe_x.db").write_text("db")
    (run / "data" / "scribe.log").write_text("log")
    (run / "digests" / "2026" / "12" / "d.zip").write_text("zip")
    kaggle_run.collect_outputs()
    work = tmp_path / "work"
    assert (work / "data" / "scribe_x.db").exists() and not (work / "data" / "scribe.log").exists()
    assert (work / "digests" / "2026" / "12" / "d.zip").exists()


def test_scribe_is_pointed_at_the_vllm_server_with_thinking_off(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    kaggle_run.prepare_inputs(_dataset(tmp_path))
    kaggle_run.runtime_config({"name": "Qwen/Qwen3-30B-A3B-GPTQ-Int4"}, "http://127.0.0.1:8000/v1")
    cfg = yaml.safe_load((tmp_path / "run" / "configs" / "config.yaml").read_text())
    assert cfg["delivery_method"] == ["markdown"]
    assert cfg["llm"]["provider"] == "openai" and cfg["llm"]["model"] == "Qwen/Qwen3-30B-A3B-GPTQ-Int4"
    assert cfg["llm"]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert cfg["llm"]["api_key_env"] == "SCRIBE_LLM_KEY" and cfg["llm"]["context_chars"] == 5000
    assert "think" not in cfg["llm"]                        # an Ollama-only setting


def test_vllm_command_uses_both_t4s_without_bfloat16():
    t4 = {"name": "Tesla T4", "mib": 15360, "cc": 7.5}
    cmd = kaggle_run.vllm_command(kaggle_run.DEFAULT_MODELS[0], [t4, t4])
    assert cmd[cmd.index("--tensor-parallel-size") + 1] == "2"
    assert cmd[cmd.index("--dtype") + 1] == "half"
    assert cmd[cmd.index("--model") + 1] == "Qwen/Qwen3-30B-A3B-GPTQ-Int4"
    assert "127.0.0.1" in cmd                               # the server is never exposed
    ampere = {"name": "A100", "mib": 40960, "cc": 8.0}
    assert "--dtype" not in kaggle_run.vllm_command(kaggle_run.DEFAULT_MODELS[0], [ampere])


def test_main_rehearsal_leaves_everything_the_sender_needs(tmp_path, monkeypatch):
    """The whole worker with no GPU: job found, state staged, Scribe run, outputs collected."""
    _point_kaggle_dirs(monkeypatch, tmp_path)
    _dataset(tmp_path)
    monkeypatch.setattr(kaggle_run, "TOKEN", "tok1")
    monkeypatch.setattr(kaggle_run, "DRY_RUN_SERVER", "http://127.0.0.1:9/v1")

    def fake_scribe(limit):                                 # what run_capture.py does in the real run
        (tmp_path / "run" / "data" / "scribe_x.db").write_text("db-updated")
        (tmp_path / "work" / "email.json").write_text(json.dumps({"subject": "s", "text": "t"}))
        return 0
    monkeypatch.setattr(kaggle_run, "run_scribe", fake_scribe)
    kaggle_run.main()
    work = tmp_path / "work"
    assert json.loads((work / "result.json").read_text())["status"] == "ok"
    assert (work / "data" / "scribe_x.db").read_text() == "db-updated"
    assert (work / "email.json").exists()


def test_main_without_a_matching_job_fails_loudly(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    _dataset(tmp_path, token="stale")
    monkeypatch.setattr(kaggle_run, "TOKEN", "fresh")
    kaggle_run.main()
    result = json.loads((tmp_path / "work" / "result.json").read_text())
    assert result["status"] == "failed" and "older dataset version" in result["error"]


def test_a_failed_scribe_run_is_reported_failed(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    _dataset(tmp_path)
    monkeypatch.setattr(kaggle_run, "TOKEN", "tok1")
    monkeypatch.setattr(kaggle_run, "DRY_RUN_SERVER", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(kaggle_run, "run_scribe", lambda limit: 1)
    kaggle_run.main()
    assert json.loads((tmp_path / "work" / "result.json").read_text())["status"] == "failed"


def test_the_token_placeholder_is_replaced_exactly_once():
    """The workflow swaps the first `TOKEN = "__TOKEN__"` only; a second swap would accept any job."""
    src = (DEPLOY / "kaggle_run.py").read_text(encoding="utf-8")
    assert src.count('TOKEN = "__TOKEN__"') == 1
    assert 'TOKEN == "__TOKEN__"' in src                    # the dry-run check keeps the sentinel


# ---- the workflow itself: guards that protect your secrets and your data ---------------

WORKFLOW = yaml.safe_load(
    (DEPLOY.parent / ".github" / "workflows" / "daily-digest.yml").read_text(encoding="utf-8"))
STEPS = WORKFLOW["jobs"]["digest"]["steps"]


def _step(prefix):
    return next(i for i, s in enumerate(STEPS) if s.get("name", "").startswith(prefix))


def test_workflow_is_off_until_enabled_and_never_runs_on_pull_requests():
    assert "vars.ENABLE_DIGEST" in WORKFLOW["jobs"]["digest"]["if"]
    assert set(WORKFLOW[True]) == {"schedule", "workflow_dispatch"}    # YAML reads `on:` as True


def test_workflow_never_pastes_a_secret_into_a_shell_command():
    for step in STEPS:
        assert "secrets." not in step.get("run", ""), step.get("name")


def test_workflow_waits_for_a_new_dataset_version_and_caps_the_gpu_time():
    upload = STEPS[_step("Upload config")]["run"]
    assert "current_version_number" in upload and '"$now" -gt "$before"' in upload
    run = STEPS[_step("Run Scribe on Kaggle")]["run"]
    assert '-t "$LIMIT"' in run and "--accelerator" in run


def test_schedule_starts_at_9am_ist_on_weekdays():
    """GitHub cron is UTC: 03:30 UTC on Mon-Fri is 09:00 IST (UTC+5:30) the same weekday."""
    crons = [s["cron"] for s in WORKFLOW[True]["schedule"]]
    assert crons == ["30 3 * * 1-5"]

def test_kaggle_login_is_checked_before_any_upload():
    """A run once failed deep inside the upload with 'Authentication required' because Kaggle's new
    KGAT_ tokens must go in KAGGLE_API_TOKEN. The login is now checked first and handles both styles."""
    steps = WORKFLOW["jobs"]["digest"]["steps"]
    names = [s.get("name", "") for s in steps]
    login = names.index("Kaggle login check")
    assert login < names.index("Upload config + state + job to the private Kaggle dataset")
    script = steps[login]["run"]
    assert "KGAT_" in script and "KAGGLE_API_TOKEN" in script
    # `datasets list --mine` exits 0 even with wrong credentials (anonymous fallback), so it must
    # not be the check; `kernels list --mine` returns 401 on a bad login.
    assert "kaggle kernels list --mine" in script
    assert "kaggle datasets list" not in script

# ---- saved downloads: the model and vLLM wheels, built once by kaggle_cache.py --------------

kaggle_cache = _load("kaggle_cache")
MODEL = kaggle_run.DEFAULT_MODELS[0]
T4 = {"name": "Tesla T4", "mib": 15360, "cc": 7.5}


def _model_cache(tmp_path, name=MODEL["name"], truncate=False):
    folder = tmp_path / "input" / "scribe-cache-model"
    (folder / "model").mkdir(parents=True)
    (folder / "model" / "config.json").write_text("{}")
    (folder / "model" / "model.safetensors").write_bytes(b"x" * 100)
    files = {"config.json": 2, "model.safetensors": 100}
    if truncate:
        (folder / "model" / "model.safetensors").write_bytes(b"x" * 10)   # a cut-off save
    (folder / "scribe-cache.json").write_text(json.dumps({"kind": "model", "name": name, "files": files}))
    return folder


def test_saved_model_is_used_when_complete(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    folder = _model_cache(tmp_path)
    path = kaggle_run.local_model(MODEL)
    assert path == str(folder / "model")
    cmd = kaggle_run.vllm_command(MODEL, [T4, T4], path)
    assert cmd[cmd.index("--model") + 1] == path
    # Scribe still asks for the model by its real name
    assert cmd[cmd.index("--served-model-name") + 1] == MODEL["name"]


def test_saved_model_is_ignored_when_incomplete_or_another_model(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    assert kaggle_run.local_model(MODEL) is None                       # nothing attached
    _model_cache(tmp_path, truncate=True)
    assert kaggle_run.local_model(MODEL) is None
    other = tmp_path / "other"
    other.mkdir()
    _point_kaggle_dirs(monkeypatch, other)
    _model_cache(other, name="Qwen/Qwen3-14B-AWQ")
    assert kaggle_run.local_model(MODEL) is None


def _wheels_cache(tmp_path, version="0.35.0"):
    folder = tmp_path / "input" / "scribe-cache-wheels"
    (folder / "wheels").mkdir(parents=True)
    (folder / "scribe-cache.json").write_text(json.dumps({"kind": "wheels", "vllm_version": version}))
    return folder


def _record_pip(monkeypatch, tmp_path, offline_ok=True):
    calls = []
    monkeypatch.setattr(kaggle_run, "SRC", DEPLOY.parent)               # the repo itself: no clone

    def fake_run(cmd, check=False, **kw):
        calls.append(cmd)
        ok = offline_ok or "--no-index" not in cmd

        class R:
            returncode = 0 if ok else 1
        return R()
    monkeypatch.setattr(kaggle_run.subprocess, "run", fake_run)
    return calls


def test_install_uses_saved_wheels_with_todays_requirements(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    folder = _wheels_cache(tmp_path)
    calls = _record_pip(monkeypatch, tmp_path)
    kaggle_run.install({"vllm_version": "0.35.0"})
    offline = calls[0]
    assert "--no-index" in offline and str(folder / "wheels") in offline
    assert "vllm==0.35.0" in offline and any(r.startswith("trafilatura") for r in offline)
    assert calls[1][-3:] == ["--no-deps", "-e", str(DEPLOY.parent)] and len(calls) == 2


def test_install_downloads_when_wheels_fail_or_do_not_match(tmp_path, monkeypatch):
    _point_kaggle_dirs(monkeypatch, tmp_path)
    _wheels_cache(tmp_path)
    calls = _record_pip(monkeypatch, tmp_path, offline_ok=False)
    kaggle_run.install({"vllm_version": "0.35.0"})
    assert "--no-index" in calls[0] and "--no-index" not in calls[-1] and "vllm==0.35.0" in calls[-1]

    calls = _record_pip(monkeypatch, tmp_path)
    kaggle_run.install({"vllm_version": "0.36.0"})                      # wheels are for another vLLM
    assert len(calls) == 1 and "--no-index" not in calls[0]


def test_cache_builder_records_every_model_file_and_size(tmp_path, monkeypatch):
    monkeypatch.setattr(kaggle_cache, "WORK", tmp_path)

    def fake_download(repo_id, revision, local_dir):
        Path(local_dir, ".cache").mkdir(parents=True)
        Path(local_dir, ".cache", "x.lock").write_text("")
        Path(local_dir, "model-00001.safetensors").write_bytes(b"w" * 50)
        Path(local_dir, "config.json").write_text("{}")
    import sys
    import types
    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(snapshot_download=fake_download))

    class Resp:
        def read(self):
            return b'{"sha": "abc123"}'
    monkeypatch.setattr(kaggle_cache.urllib.request, "urlopen", lambda *a, **k: Resp())
    monkeypatch.setattr(kaggle_cache, "CACHE_JOB", {"kind": "model", "model": MODEL["name"]})
    kaggle_cache.main()
    marker = json.loads((tmp_path / "scribe-cache.json").read_text())
    assert marker == {"kind": "model", "name": MODEL["name"], "revision": "abc123",
                      "files": {"config.json": 2, "model-00001.safetensors": 50}}
    # and what it wrote is exactly what the daily run accepts
    assert kaggle_run.complete(tmp_path / "model", marker["files"])


def test_cache_builder_refuses_more_than_kaggle_keeps(tmp_path, monkeypatch):
    monkeypatch.setattr(kaggle_cache, "WORK", tmp_path)
    monkeypatch.setattr(kaggle_cache, "MAX_OUTPUT_BYTES", 10)
    monkeypatch.setattr(kaggle_cache, "build_model", lambda *a: {"kind": "model", "files": {"a": 11}})
    monkeypatch.setattr(kaggle_cache, "CACHE_JOB", {"kind": "model", "model": "m"})
    with pytest.raises(SystemExit):
        kaggle_cache.main()
    assert not (tmp_path / "scribe-cache.json").exists()               # no marker -> never used


CACHE_WORKFLOW = yaml.safe_load(
    (DEPLOY.parent / ".github" / "workflows" / "build-cache.yml").read_text(encoding="utf-8"))


def test_cache_workflow_matches_the_daily_run_and_keeps_secrets_out_of_shell():
    env = CACHE_WORKFLOW["jobs"]["cache"]["env"]
    assert env["CACHE_MODEL"] == MODEL["name"]
    assert env["VLLM_VERSION"] == WORKFLOW["jobs"]["digest"]["env"]["VLLM_VERSION"]
    assert True not in CACHE_WORKFLOW or "schedule" not in CACHE_WORKFLOW[True]   # manual only
    for step in CACHE_WORKFLOW["jobs"]["cache"]["steps"]:
        assert "secrets." not in step.get("run", "")
        run = step.get("run", "")
        if "kernels push" in run:
            assert '"enable_gpu": "false"' in run and "--accelerator" not in run       # no GPU quota
        if "kernels output" in run:
            assert "--file-pattern" in run                                          # never the 17 GB
    src = (DEPLOY / "kaggle_cache.py").read_text(encoding="utf-8")
    assert src.count("CACHE_JOB = {}") == 1


def test_daily_run_attaches_only_finished_caches():
    run = STEPS[_step("Run Scribe on Kaggle")]["run"]
    assert "scribe-cache-$kind" in run and "grep -qi COMPLETE" in run
    assert '"kernel_sources": os.environ["CACHES"].split()' in run


def test_send_digest_tries_587_when_gmail_drops_465(tmp_path, monkeypatch):
    ports = []

    def flaky(cfg, *a):
        ports.append(cfg["smtp_port"])
        if cfg["smtp_port"] == 465:
            raise DeliveryError("Could not send email via smtp.gmail.com:465 (while connecting): "
                                "Connection unexpectedly closed")
    monkeypatch.setattr(send_digest, "send_smtp", flaky)
    monkeypatch.setenv("SCRIBE_EMAIL_TO", " to@example.com\n")
    monkeypatch.setenv("SCRIBE_EMAIL_FROM", "from@example.com\n")
    assert send_digest.main(_out(tmp_path)) == 0
    assert ports == [465, 587]


def test_send_digest_does_not_retry_a_wrong_password(tmp_path, monkeypatch):
    ports = []

    def wrong(cfg, *a):
        ports.append(cfg["smtp_port"])
        raise DeliveryError("Email login failed — check the app password in .env.")
    monkeypatch.setattr(send_digest, "send_smtp", wrong)
    assert send_digest.main(_out(tmp_path)) == 1 and ports == [465]


# ---- save_result: the digest copied to the private research-results repo (Research Runner) ----------------

save_result = _load("save_result")


def _bare_results(tmp_path):
    import subprocess
    bare = tmp_path / "results.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("results")
    for a in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
              ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", "-C", str(seed), *a], check=True, capture_output=True)
    return bare


def _sent_out(tmp_path):
    out = _out(tmp_path)
    day = out / "digests" / "2026" / "12" / "daily-digest-2026-12-07"
    day.mkdir(parents=True)
    (day / "README.md").write_text("# Top papers")
    (day / "precision-oncology.md").write_text("# every paper ranked")
    (day / "digest.html").write_text("<p>card</p>")
    return out


def test_saved_digest_holds_the_email_the_ranked_lists_and_meta(tmp_path):
    folder = save_result.result_folder(_sent_out(tmp_path), tmp_path / "dest", smoke=False)
    assert sorted(p.name for p in folder.iterdir()) == ["README.md", "d.zip", "email.html", "meta.json",
                                                        "precision-oncology.md"]
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["day"] == "daily-digest-2026-12-07" and meta["smoke"] is False and meta["project"] == "scribe"
    (tmp_path / "x").mkdir()
    assert save_result.result_folder(_out(tmp_path / "x", email=False), tmp_path / "d2", False) is None


def test_a_stale_kaggle_output_is_never_sent_as_todays(tmp_path, monkeypatch):
    """Kaggle can refuse a push (exit 0) and the old output is downloaded: its token gives it away."""
    out = _out(tmp_path)
    result = json.loads((out / "result.json").read_text())
    (out / "result.json").write_text(json.dumps({**result, "token": "yesterday"}))
    monkeypatch.setattr(send_digest, "send_smtp", lambda *a, **k: pytest.fail("must not send"))
    monkeypatch.setenv("TOKEN", "today")
    assert send_digest.main(out) == 1
    monkeypatch.setenv("RESEND", "true")                       # re-sending the last one is allowed
    monkeypatch.setattr(send_digest, "send_smtp", lambda *a, **k: None)
    assert send_digest.main(out) == 0


# ---- nothing generated in public; the digest is saved first, emailed only as a fallback ------------------

def _names():
    return [st.get("name", "") for st in STEPS]


def test_digest_is_saved_first_emailed_only_as_a_fallback_and_history_saved_last():
    names = _names()
    save = next(i for i, n in enumerate(names) if n.startswith("Save the digest"))
    email = next(i for i, n in enumerate(names) if n.startswith("Email the digest"))
    state = next(i for i, n in enumerate(names) if n.startswith("Save the seen-papers history"))
    assert save < email < state
    assert STEPS[save]["id"] == "save"
    assert "steps.save.outputs.saved != 'true'" in STEPS[email]["if"] and "inputs.resend_last == true" in STEPS[email]["if"]
    assert "inputs.smoke_test != true" in STEPS[state]["if"] and "inputs.resend_last != true" in STEPS[state]["if"]


def test_the_workflow_never_commits_or_lists_generated_files_itself():
    assert WORKFLOW["permissions"]["contents"] == "write"              # only for the `scribe-state` history branch
    text = (DEPLOY.parent / ".github" / "workflows" / "daily-digest.yml").read_text(encoding="utf-8")
    assert "git push" not in text and "ls -R" not in text and "ls -la" not in text and "tail -n" not in text
    for line in text.splitlines():                                     # Kaggle's CLI lists file names unless -q
        if re.search(r"kaggle (kernels output|datasets (version|create))", line):
            assert " -q" in line, line


def test_resend_uses_no_gpu_and_saves_nothing():
    for prefix in ("Upload config", "Run Scribe on Kaggle", "Save the digest", "Load the seen-papers history"):
        assert "inputs.resend_last != true" in STEPS[_step(prefix)]["if"]
    assert "inputs.resend_last == true" in STEPS[_step("Fetch the last Kaggle result")]["if"]


def _bare(tmp_path):
    import subprocess
    bare = tmp_path / "results.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("results")
    for a in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
              ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", "-C", str(seed), *a], check=True, capture_output=True)
    return bare


def _ls(bare, path):
    import subprocess
    return subprocess.run(["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "main", path],
                          capture_output=True, text=True, check=True).stdout.split()


def test_digest_save_reports_its_outcome_and_a_second_digest_of_the_day_keeps_its_own_folder(tmp_path, monkeypatch):
    bare = _bare(tmp_path)
    monkeypatch.setattr(save_result, "RESULTS_REPO", str(bare))
    monkeypatch.delenv("SMOKE", raising=False)
    output = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    out = _sent_out(tmp_path)
    assert save_result.main([str(out)]) == 0
    mail = json.loads((out / "email.json").read_text())
    (out / "email.json").write_text(json.dumps({**mail, "html": "<p>the afternoon digest</p>"}))
    assert save_result.main([str(out)]) == 0 and save_result.main([str(out)]) == 0   # the same again: no third
    assert sorted({f.split("/")[1] for f in _ls(bare, "scribe")}) == ["daily-digest-2026-12-07", "daily-digest-2026-12-07-2"]
    assert output.read_text().split() == ["saved=true"] * 3
    monkeypatch.setattr(save_result, "RESULTS_REPO", str(tmp_path / "missing.git"))
    assert save_result.main([str(out)]) == 0                         # cannot save: the email step takes over
    assert output.read_text().split()[-1] == "saved=false"


def test_history_round_trip_through_the_results_repository(tmp_path, monkeypatch):
    bare = _bare(tmp_path)
    monkeypatch.setattr(save_result, "RESULTS_REPO", str(bare))
    out = tmp_path / "out"
    (out / "data").mkdir(parents=True)
    (out / "data" / "scribe_topic.db").write_text("db")
    (out / "data" / "scribe.log").write_text("log")
    assert save_result.main(["--load-state", str(tmp_path / "s0")]) == 0 and not list((tmp_path / "s0" / "data").iterdir())
    assert save_result.main(["--save-state", str(out)]) == 0
    assert _ls(bare, "state") == ["state/scribe/data/scribe_topic.db"]   # logs are not history
    assert save_result.main(["--load-state", str(tmp_path / "s1")]) == 0
    assert (tmp_path / "s1" / "data" / "scribe_topic.db").read_text() == "db"


def test_a_failed_or_stale_kaggle_run_fails_the_step_instead_of_passing_as_no_news(tmp_path, monkeypatch):
    bare = _bare(tmp_path)
    monkeypatch.setattr(save_result, "RESULTS_REPO", str(bare))
    output = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    out = _sent_out(tmp_path)
    (out / "result.json").write_text(json.dumps({"status": "failed", "exit_code": 1}))
    assert save_result.main([str(out)]) == 1                       # a red run, not "no new papers"
    (out / "result.json").write_text(json.dumps({"status": "ok", "token": "yesterday"}))
    monkeypatch.setenv("TOKEN", "today")
    assert save_result.main([str(out)]) == 1                       # someone else's output is never saved as today's
    assert not _ls(bare, "scribe")
    (out / "result.json").unlink()
    assert save_result.main([str(out)]) == 1


def test_a_broken_topics_secret_never_prints_its_text(capsys):
    with pytest.raises(SystemExit) as err:
        prepare_config.build('topics:\n  - topic: "unclosed SECRET-TOPIC\n', smoke=False)
    assert "SECRET-TOPIC" not in str(err.value) and "line" in str(err.value)


# ---- same-repository mode: the history lives on the `scribe-state` branch, the digest is only emailed ----------

def _same_repo(tmp_path, monkeypatch):
    bare = _bare(tmp_path)
    monkeypatch.setattr(save_result, "SAME_REPO", False)               # main() switches it on; undone after the test
    monkeypatch.setattr(save_result, "results_url", lambda: str(bare))
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "ann/scribe")
    for name in ("RESULTS_DEPLOY_KEY", "RESULTS_REPO", "GITHUB_OUTPUT", "SMOKE"):
        monkeypatch.delenv(name, raising=False)
    return bare


def _ls_branch(bare, branch, path=""):
    import subprocess
    r = subprocess.run(["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", branch, *([path] if path else [])],
                       capture_output=True, text=True)
    return r.stdout.split() if r.returncode == 0 else None


def test_same_repo_history_round_trips_on_its_own_branch(tmp_path, monkeypatch, capsys):
    bare = _same_repo(tmp_path, monkeypatch)
    out = tmp_path / "out"
    (out / "data").mkdir(parents=True)
    (out / "data" / "scribe_topic.db").write_text("db")
    (out / "data" / "scribe.log").write_text("log")
    assert _ls_branch(bare, "scribe-state") is None
    assert save_result.main(["--load-state", str(tmp_path / "s0")]) == 0       # no branch yet: an empty start
    assert not list((tmp_path / "s0" / "data").iterdir()) and "fresh start" in capsys.readouterr().out
    assert save_result.main(["--save-state", str(out)]) == 0
    assert _ls_branch(bare, "scribe-state") == ["data/scribe_topic.db"]        # the branch holds only history, no logs
    assert _ls_branch(bare, "main") == ["README.md"]                           # the main branch is never touched
    assert save_result.main(["--load-state", str(tmp_path / "s1")]) == 0
    assert (tmp_path / "s1" / "data" / "scribe_topic.db").read_text() == "db"
    out2 = tmp_path / "out2"                                                   # a later run replaces the files
    (out2 / "data").mkdir(parents=True)
    (out2 / "data" / "scribe_other.db").write_text("db2")
    assert save_result.main(["--save-state", str(out2)]) == 0
    assert _ls_branch(bare, "scribe-state") == ["data/scribe_other.db"]
    assert "t0ken" not in capsys.readouterr().out


def test_same_repo_digest_is_emailed_not_stored(tmp_path, monkeypatch):
    bare = _same_repo(tmp_path, monkeypatch)
    output = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    out = _sent_out(tmp_path)
    assert save_result.main([str(out)]) == 0
    assert output.read_text().split() == ["saved=false"]                       # the email step runs
    assert _ls_branch(bare, "scribe-state") is None and _ls_branch(bare, "main") == ["README.md"]
    (out / "email.json").unlink()                                              # no new papers: nothing to email
    assert save_result.main([str(out)]) == 0 and output.read_text().split()[-1] == "saved=true"


def test_same_repo_still_fails_loudly_on_a_failed_kaggle_run(tmp_path, monkeypatch):
    _same_repo(tmp_path, monkeypatch)
    out = _sent_out(tmp_path)
    (out / "result.json").write_text(json.dumps({"status": "failed", "exit_code": 1}))
    assert save_result.main([str(out)]) == 1


def test_a_deploy_key_keeps_the_private_results_repository_behaviour(tmp_path, monkeypatch):
    monkeypatch.setattr(save_result, "SAME_REPO", False)
    monkeypatch.setenv("RESULTS_DEPLOY_KEY", "KEY")
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "ann/scribe")
    used = []
    monkeypatch.setattr(save_result, "load_state", lambda dest, key: used.append((key, save_result.SAME_REPO)) or 0)
    assert save_result.main(["--load-state", str(tmp_path / "s")]) == 0
    assert used == [("KEY", False)]                                            # the key wins; same-repo mode stays off
