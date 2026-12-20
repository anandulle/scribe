"""Cloud setup: the daily time, encrypted secrets, and the whole GitHub flow against a pretend GitHub."""

import base64
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml

from scribe import cloud

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
WORKFLOW = 'on:\n  schedule:\n    - cron: "30 3 * * 1-5"      # old\n  workflow_dispatch:\n'


def test_cron_for_india_weekdays():
    line, words = cloud.cron_for("09:00", "Asia/Kolkata", ["mon", "tue", "wed", "thu", "fri"], NOW)
    assert line == "30 3 * * 1,2,3,4,5" and "03:30 UTC" in words


def test_cron_moves_the_weekday_when_utc_is_the_day_before():
    line, _ = cloud.cron_for("03:00", "Asia/Kolkata", ["mon", "fri"], NOW)       # 03:00 IST = 21:30 UTC the day before
    assert line == "30 21 * * 0,4"                                              # Sun, Thu


def test_cron_rejects_nonsense():
    for args in (("9am", "Asia/Kolkata", ["mon"]), ("09:00", "Mars/Base", ["mon"]), ("09:00", "UTC", [])):
        with pytest.raises(cloud.CloudError):
            cloud.cron_for(*args, NOW)


def test_patch_workflow_changes_only_the_cron_line():
    out = cloud.patch_workflow(WORKFLOW, "5 4 * * 1")
    assert '- cron: "5 4 * * 1"' in out and out.count("cron:") == 1 and "workflow_dispatch" in out


def test_secrets_are_encrypted_for_github():
    from nacl import public
    key = public.PrivateKey.generate()
    sealed = cloud.encrypt_secret(base64.b64encode(bytes(key.public_key)).decode(), "hunter2")
    assert "hunter2" not in sealed
    assert public.SealedBox(key).decrypt(base64.b64decode(sealed)) == b"hunter2"


def test_cloud_config_strips_laptop_settings():
    text = "topics: [{topic: a}]\nschedule: {days: [mon]}\nllm: {provider: ollama, model: qwen3:8b}\n"
    cfg = yaml.safe_load(cloud.cloud_config(text))
    assert "schedule" not in cfg and cfg["delivery_method"] == ["markdown"] and "model" not in cfg["llm"]
    with pytest.raises(cloud.CloudError):
        cloud.cloud_config("topics: []")


class FakeGitHub:
    """Just enough of api.github.com, remembering what was set."""

    def __init__(self, configured=False, scopes="repo, workflow"):
        self.scopes = scopes
        self.repo_exists = configured
        self.secrets = {n: "x" for n in cloud.SECRET_NAMES} if configured else {}
        self.variables = {"ENABLE_DIGEST": "true"} if configured else {}
        self.workflow = WORKFLOW
        self.puts, self.dispatched, self.calls = [], [], []
        from nacl import public
        self.sk = public.PrivateKey.generate()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path
        body = json.loads(req.content) if req.content else {}
        self.calls.append((m, path))
        J = lambda data, code=200, **h: httpx.Response(code, json=data, headers=h)  # noqa: E731
        if path == "/user":
            return J({"login": "ann"}, X_OAuth_Scopes=self.scopes) if False else httpx.Response(
                200, json={"login": "ann"}, headers={"X-OAuth-Scopes": self.scopes})
        if path == "/repos/anandulle/scribe/forks":
            self.repo_exists = True
            return J({}, 202)
        if path == "/repos/ann/scribe":
            return J({"default_branch": "main", "private": False}) if self.repo_exists else J({"message": "Not Found"}, 404)
        if path == "/repos/ann/scribe/merge-upstream":
            return J({}, 200)
        if path == "/repos/ann/scribe/actions/permissions":
            return httpx.Response(204)
        if path == "/repos/ann/scribe/actions/workflows":
            return J({"workflows": [{"id": 5, "path": cloud.WORKFLOW_PATH, "state": "active"}]})
        if path == "/repos/ann/scribe/actions/secrets/public-key":
            from nacl import encoding
            return J({"key_id": "k1", "key": self.sk.public_key.encode(encoding.Base64Encoder()).decode()})
        if path == "/repos/ann/scribe/actions/secrets" and m == "GET":
            return J({"secrets": [{"name": n} for n in self.secrets]})
        if path.startswith("/repos/ann/scribe/actions/secrets/") and m == "PUT":
            self.secrets[path.rsplit("/", 1)[1]] = body["encrypted_value"]
            self.puts.append(path.rsplit("/", 1)[1])
            return httpx.Response(201)
        if path == "/repos/ann/scribe/actions/variables" and m == "POST":
            self.variables[body["name"]] = body["value"]
            return J({}, 201)
        if path.startswith("/repos/ann/scribe/actions/variables/"):
            name = path.rsplit("/", 1)[1]
            if m == "PATCH":
                self.variables[name] = body["value"]
                return httpx.Response(204)
            return J({"value": self.variables[name]}) if name in self.variables else J({"message": "Not Found"}, 404)
        if path == f"/repos/ann/scribe/contents/{cloud.WORKFLOW_PATH}":
            if m == "PUT":
                self.workflow = base64.b64decode(body["content"]).decode()
                return J({})
            return J({"content": base64.b64encode(self.workflow.encode()).decode(), "sha": "s1"})
        if path.endswith("/dispatches"):
            self.dispatched.append(body["inputs"])
            return httpx.Response(204)
        if path.endswith("/runs"):
            return J({"workflow_runs": [{"id": 1, "status": "in_progress", "conclusion": None,
                                         "html_url": "https://github.com/ann/scribe/actions/runs/1",
                                         "created_at": "2099-01-01T00:00:00Z"}]})
        return J({"message": f"unexpected {m} {path}"}, 500)


ANSWERS = {"github_token": "ghp_x", "kaggle_username": "ann", "kaggle_key": "KGAT_x", "smtp_password": "abcd efgh ijkl mnop",
           "email_from": "ann@gmail.com", "email_to": "ann@gmail.com", "run_time": "09:00", "timezone": "Asia/Kolkata",
           "run_days": ["mon", "tue", "wed", "thu", "fri"], "email_direct": True,
           "topics": ["precision oncology"], "questions": []}
CONFIG = "topics:\n  - topic: precision oncology\n"


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(cloud.time, "sleep", lambda _s: None)


def run(fake, **kw):
    log = []
    state = cloud.launch(ANSWERS, CONFIG, log.append, transport=httpx.MockTransport(fake), **kw)
    return state, log


def test_first_setup_does_everything_and_starts_a_smoke_run():
    fake = FakeGitHub()
    state, log = run(fake)
    assert set(fake.secrets) == set(cloud.SECRET_NAMES)
    assert fake.variables == {"ENABLE_DIGEST": "true"}
    assert not any(p == "/user/repos" or "/keys" in p for _m, p in fake.calls)       # one repository only
    assert any("scribe-state" in line for line in log)
    assert any("is public" in line for line in log)
    assert 'cron: "30 3 * * 1,2,3,4,5"' in fake.workflow
    assert fake.dispatched == [{"smoke_test": "true", "resend_last": "false"}]
    assert state["repo"] == "ann/scribe" and state["updated"] is True and "results_repo" not in state
    assert "abcd" not in " ".join(log) and "KGAT" not in " ".join(log)           # no secret in the progress text


def test_already_configured_and_no_update_changes_nothing_but_still_runs():
    fake = FakeGitHub(configured=True)
    fake.workflow = cloud.patch_workflow(WORKFLOW, "30 3 * * 1,2,3,4,5")
    state, log = run(fake, update=False)
    assert fake.puts == [] and fake.variables == {"ENABLE_DIGEST": "true"}       # untouched
    assert not any(m in ("PUT", "PATCH", "DELETE") for m, _p in fake.calls)
    assert fake.dispatched and state["updated"] is False
    assert any("already on GitHub" in line for line in log)


def test_yes_update_rewrites_the_settings():
    fake = FakeGitHub(configured=True)
    fake.workflow = cloud.patch_workflow(WORKFLOW, "0 1 * * 1")
    state, _log = run(fake, update=True, smoke=False)
    assert set(fake.puts) == set(cloud.SECRET_NAMES) and 'cron: "30 3 * * 1,2,3,4,5"' in fake.workflow
    assert fake.dispatched == [{"smoke_test": "false", "resend_last": "false"}]


def test_check_reports_whether_it_is_configured():
    assert cloud.check("ghp_x", httpx.MockTransport(FakeGitHub()))["configured"] is False
    fake = FakeGitHub(configured=True)
    fake.workflow = cloud.patch_workflow(WORKFLOW, "1 2 * * 1")
    info = cloud.check("ghp_x", httpx.MockTransport(fake))
    assert info["configured"] is True and info["cron"] == "1 2 * * 1"
    fake.secrets.pop("KAGGLE_KEY")
    assert "KAGGLE_KEY" in cloud.check("ghp_x", httpx.MockTransport(fake))["missing"]


def test_token_without_workflow_permission_is_explained():
    with pytest.raises(cloud.CloudError, match="workflow"):
        cloud.check("ghp_x", httpx.MockTransport(FakeGitHub(scopes="repo")))


def test_missing_answers_are_named_before_anything_is_changed():
    fake = FakeGitHub()
    with pytest.raises(cloud.CloudError, match="Kaggle API key"):
        cloud.launch({**ANSWERS, "kaggle_key": ""}, CONFIG, lambda _m: None, transport=httpx.MockTransport(fake))
    assert not any(m in ("PUT", "POST") for m, _p in fake.calls)
