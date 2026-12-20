"""
setup_ui.py — `scribe setup`: a friendly setup page for people who don't want to edit YAML.

Starts a small web server that listens ONLY on this computer (127.0.0.1), opens the page in the
browser, and lets the user:

  * type topics, email addresses and the Gmail app password into a form (with step-by-step help),
  * save them into configs/config.yaml and .env (existing comments and settings are kept),
  * check the setup, send a test email, download the AI model,
  * press Start: Scribe runs in the background and the digest arrives by email.

No extra dependencies: only the standard library.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

import yaml

from scribe import cloud as cloud_mod

CONFIG_PATH = Path("configs/config.yaml")
CLOUD_STATE = Path("configs/cloud.json")          # what was set up in the cloud (no secrets)
ENV_PATH = Path(".env")
RUN_LOG = Path("data/setup-run.log")
MAX_BODY = 64 * 1024

HOSTED_KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


# ---------------------------------------------------------------------------
# Reading and writing the two files
# ---------------------------------------------------------------------------

def _template(name: str) -> str:
    return (files("scribe") / "templates" / name).read_text(encoding="utf-8")


def read_env(path: Path = ENV_PATH) -> dict[str, str]:
    """KEY=value lines of a .env file (comments and blanks ignored)."""
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if m:
                values[m.group(1)] = m.group(2).strip("'\"")
    return values


def update_env(updates: dict[str, str], path: Path = ENV_PATH) -> None:
    """Set KEY=value lines, replacing an existing (or commented-out) line, keeping everything else."""
    text = path.read_text(encoding="utf-8") if path.exists() else _template("env.example")
    for key, value in updates.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} must be a single line")
        line = f"{key}={value}"
        pattern = re.compile(rf"^[ \t]*#?[ \t]*{re.escape(key)}[ \t]*=.*$", re.M)
        # Prefer an active line; otherwise uncomment the first commented example; otherwise append.
        active = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*$", re.M)
        if active.search(text):
            text = active.sub(lambda _m, line=line: line, text, count=1)
        elif pattern.search(text):
            text = pattern.sub(lambda _m, line=line: line, text, count=1)
        else:
            text = text.rstrip("\n") + f"\n{line}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _existing_topic_extras(text: str) -> dict[str, dict]:
    """Per-topic settings (e.g. arxiv categories) already in the file, so renaming nothing loses them."""
    try:
        topics = (yaml.safe_load(text) or {}).get("topics") or []
    except yaml.YAMLError:
        return {}
    extras: dict[str, dict] = {}
    for item in topics:
        if isinstance(item, dict) and item.get("topic"):
            extras[str(item["topic"]).strip().lower()] = {k: v for k, v in item.items() if k != "topic"}
    return extras


def _topics_block(topics: list[str], extras: dict[str, dict]) -> str:
    lines = ["topics:"]
    for name in topics:
        lines.append(f"  - topic: {json.dumps(name, ensure_ascii=False)}")   # JSON string = valid YAML
        extra = dict(extras.get(name.lower()) or {})
        if extra.pop("question", False):
            lines.append("    question: true")        # a research question, followed like a topic
        if extra:
            dumped = yaml.safe_dump(extra, default_flow_style=None, sort_keys=False, allow_unicode=True)
            lines += ["    " + ln for ln in dumped.rstrip("\n").splitlines()]
        lines.append("")
    return "\n".join(lines) + "\n"


def _set_scalar(text: str, key: str, value: str, section: str | None = None) -> str:
    """Replace `key: <old>` (keeping its trailing comment). With `section`, only inside that block."""
    pattern = re.compile(rf"^([ \t]*{re.escape(key)}:[ \t]*)(\"[^\"]*\"|'[^']*'|[^\s#]*)", re.M)
    if section is None:
        return pattern.sub(lambda m: m.group(1) + value, text, count=1)
    start = re.search(rf"^{re.escape(section)}:[ \t]*$", text, re.M)
    if not start:
        return text
    end = re.search(r"^\S", text[start.end():], re.M)          # next top-level line ends the block
    stop = start.end() + end.start() if end else len(text)
    block = pattern.sub(lambda m: m.group(1) + value, text[start.end():stop], count=1)
    return text[:start.end()] + block + text[stop:]


def _set_line_in(text: str, section: str, key: str, value: str) -> str:
    """Replace the whole `key: ...` line (its value and comment) inside the top-level *section* block."""
    start = re.search(rf"^{re.escape(section)}:[ \t]*$", text, re.M)
    if not start:
        return text
    end = re.search(r"^\S", text[start.end():], re.M)
    stop = start.end() + end.start() if end else len(text)
    block = re.sub(rf"^([ \t]*{re.escape(key)}:)[ \t]*.*$", lambda m: f"{m.group(1)} {value}",
                   text[start.end():stop], count=1, flags=re.M)
    return text[:start.end()] + block + text[stop:]


def validate(data: dict) -> list[str]:
    """Plain-language problems with the form, empty if it is fine."""
    problems: list[str] = []
    topics = [t for t in data.get("topics", []) if str(t).strip()]
    questions = [q for q in data.get("questions", []) if str(q).strip()]
    if not topics and not questions:
        problems.append("Add at least one topic or research question.")
    if data.get("mode") == "cloud" and len(topics) + len(questions) > cloud_mod.MAX_TOPICS:
        problems.append(f"Use at most {cloud_mod.MAX_TOPICS} topics and questions together in the cloud "
                        "(the daily run has a two-hour limit).")
    if any(len(str(q)) > 300 for q in questions):
        problems.append("A research question is too long (300 characters at most).")
    email = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")
    recipients = [e.strip() for e in str(data.get("email_to", "")).split(",") if e.strip()]
    if not recipients:
        problems.append("Enter the email address that should receive the digest.")
    elif not all(email.match(e) for e in recipients):
        problems.append("One of the 'send to' email addresses doesn't look right.")
    sender = str(data.get("email_from", "")).strip()
    if not email.match(sender):
        problems.append("Enter your Gmail address (the one the app password belongs to).")
    if data.get("mode") != "cloud" and data.get("llm_provider") not in ("ollama", "openai", "anthropic"):
        problems.append("Choose an AI model type.")
    return problems


def _norm_list(raw) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        text = " ".join(str(item).split())
        if text and text.lower() not in {t.lower() for t in out}:
            out.append(text)
    return out


def _is_template(path: Path, template: str) -> bool:
    """True for a file that `scribe init` wrote and nobody has edited (so it counts as 'not set up yet')."""
    try:
        return path.read_text(encoding="utf-8").strip() == _template(template).strip()
    except OSError:
        return False


def _build(data: dict, config_path: Path) -> tuple[str, dict[str, str]]:
    """The new config.yaml text and the new .env values for this form. Writes nothing."""
    problems = validate(data)
    if problems:
        raise ValueError(" ".join(problems))
    topics, questions = _norm_list(data["topics"]), _norm_list(data.get("questions"))
    questions = [q for q in questions if q.lower() not in {t.lower() for t in topics}]

    text = config_path.read_text(encoding="utf-8") if config_path.exists() else _template("config.example.yaml")
    extras = _existing_topic_extras(text)
    for q in questions:                       # a research question is followed like a topic of its own
        extras[q.lower()] = {**extras.get(q.lower(), {}), "question": True}
    for t in topics:
        extras.get(t.lower(), {}).pop("question", None)
    block = _topics_block(topics + questions, extras)
    # The topics block = the `topics:` line plus every indented/blank line after it.
    topic_re = re.compile(r"^topics:[ \t]*\n(?:(?:[ \t]+.*|[ \t]*)\n)*", re.M)
    text = topic_re.sub(lambda _m: block, text, count=1) if topic_re.search(text) else block + "\n" + text

    days = max(0, min(365, int(data.get("max_age_days", 3))))
    top_n = max(1, min(10, int(data.get("top_n", 3))))
    text = _set_scalar(text, "max_age_days", str(days))
    text = _set_scalar(text, "top_n", str(top_n))

    # Field profile (learn the field's best-known papers) and the user's own key publications.
    my_papers = _norm_list(data.get("my_papers"))
    if re.search(r"^profile:[ \t]*$", text, re.M):
        text = _set_scalar(text, "enabled", "true" if data.get("use_profile") else "false", section="profile")
        text = _set_line_in(text, "profile", "my_papers", json.dumps(my_papers, ensure_ascii=False))
    elif data.get("use_profile"):
        text = text.rstrip("\n") + "\n\nprofile:\n  enabled: true\n  my_papers: " + json.dumps(
            my_papers, ensure_ascii=False) + "\n"

    provider = data.get("llm_provider") or "ollama"
    model = str(data.get("llm_model") or "").strip()
    if data.get("mode") != "cloud":          # in the cloud the model is Qwen3-30B-A3B on Kaggle, set there
        if provider == "ollama":
            model = model or "qwen3:8b"
        elif not model:
            raise ValueError("Enter the model name of your hosted AI service.")
        if not re.fullmatch(r"[A-Za-z0-9._:/@+-]+", model):
            raise ValueError("The AI model name has unusual characters.")
        text = _set_scalar(text, "provider", json.dumps(provider), section="llm")
        text = _set_scalar(text, "model", json.dumps(model), section="llm")
        if provider in HOSTED_KEYS:
            text = re.sub(r"^([ \t]*)#?[ \t]*api_key_env:.*$",
                          lambda m: f'{m.group(1)}api_key_env: "{HOSTED_KEYS[provider]}"',
                          text, count=1, flags=re.M)

    env = {"SCRIBE_EMAIL_TO": ", ".join(e.strip() for e in str(data["email_to"]).split(",") if e.strip()),
           "SCRIBE_EMAIL_FROM": str(data["email_from"]).strip()}
    secrets = {"SMTP_PASSWORD": re.sub(r"\s+", "", str(data.get("smtp_password") or "")),   # Google shows 4 groups
               "SCRIBE_GITHUB_TOKEN": str(data.get("github_token") or "").strip(),
               "KAGGLE_USERNAME": str(data.get("kaggle_username") or "").strip(),
               "KAGGLE_KEY": str(data.get("kaggle_key") or "").strip()}
    if provider in HOSTED_KEYS and data.get("mode") != "cloud":
        secrets[HOSTED_KEYS[provider]] = str(data.get("api_key") or "").strip()
    env.update({k: v for k, v in secrets.items() if v})            # blank = keep what is saved
    return text, env


def _state_of(text: str, env: dict[str, str]) -> dict:
    """The form values behind a config.yaml text and .env values (never the secrets themselves)."""
    state = {"topics": [], "questions": [], "max_age_days": 3, "top_n": 3, "llm_provider": "ollama",
             "llm_model": "qwen3:8b", "use_profile": False, "my_papers": []}
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        cfg = {}
    for t in cfg.get("topics") or []:
        if isinstance(t, dict) and t.get("topic"):
            state["questions" if t.get("question") else "topics"].append(str(t["topic"]))
    state["max_age_days"] = (cfg.get("recency") or {}).get("max_age_days", 3)
    state["top_n"] = (cfg.get("ranking") or {}).get("top_n", 3)
    llm = cfg.get("llm") or {}
    state["llm_provider"], state["llm_model"] = llm.get("provider", "ollama"), llm.get("model", "qwen3:8b")
    prof = cfg.get("profile") or {}
    state["use_profile"] = bool(prof.get("enabled", False))
    state["my_papers"] = [str(p) for p in prof.get("my_papers") or []]
    for key, name in (("SCRIBE_EMAIL_TO", "email_to"), ("SCRIBE_EMAIL_FROM", "email_from")):
        value = env.get(key, "")
        state[name] = "" if value.startswith("you@") else value
    return state


_LABELS = {"topics": "topics", "questions": "research questions", "my_papers": "your key publications",
           "max_age_days": "how recent", "top_n": "papers per topic", "use_profile": "learn the field",
           "email_to": "send-to address", "email_from": "sender address", "llm_provider": "AI model type",
           "llm_model": "AI model"}


def save(data: dict, config_path: Path = CONFIG_PATH, env_path: Path = ENV_PATH, force: bool = False) -> dict:
    """Write the form into config.yaml and .env, but never over settings that already exist unless *force*.

    Returns {"status": "created" | "unchanged" | "updated" | "needs_confirm", "changes": [...]}.
    """
    text, env = _build(data, config_path)
    old_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    old_env = read_env(env_path)
    fresh = (not config_path.exists() or _is_template(config_path, "config.example.yaml")) and \
            (not env_path.exists() or _is_template(env_path, "env.example"))
    new_env = {**old_env, **env}
    if not fresh and text.strip() == old_text.strip() and all(old_env.get(k) == v for k, v in env.items()):
        return {"status": "unchanged", "changes": []}
    if not fresh and not force:
        before, after = _state_of(old_text, old_env), _state_of(text, new_env)
        changes = [_LABELS[k] for k in _LABELS if before.get(k) != after.get(k)]
        changes += ["a saved password or key" for k in env if k.endswith(("PASSWORD", "KEY", "TOKEN"))
                    and old_env.get(k) != env[k] and old_env.get(k) is not None][:1]
        return {"status": "needs_confirm", "changes": changes or ["settings"]}
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(text, encoding="utf-8")
    update_env(env, env_path)
    return {"status": "created" if fresh else "updated", "changes": []}


def current_state(config_path: Path = CONFIG_PATH, env_path: Path = ENV_PATH) -> dict:
    """What the form should start with: the saved values (never the secrets themselves)."""
    env = read_env(env_path)
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    state = _state_of(text, env) if text and not _is_template(config_path, "config.example.yaml") else {
        "topics": [], "questions": [], "max_age_days": 3, "top_n": 3, "llm_provider": "ollama",
        "llm_model": "qwen3:8b", "use_profile": True, "my_papers": [],
        "email_to": "", "email_from": ""}
    cloud = cloud_mod.load_state(CLOUD_STATE)
    state.update({
        "has_password": bool(env.get("SMTP_PASSWORD")),
        "has_api_key": any(env.get(k) for k in HOSTED_KEYS.values()),
        "has_github_token": bool(env.get("SCRIBE_GITHUB_TOKEN")),
        "has_kaggle_key": bool(env.get("KAGGLE_KEY")), "kaggle_username": env.get("KAGGLE_USERNAME", ""),
        "mode": cloud.get("mode", "local"),
        "run_time": cloud.get("run_time", "09:00"), "timezone": cloud.get("timezone", ""),
        "run_days": cloud.get("run_days", ["mon", "tue", "wed", "thu", "fri"]),
        "cloud": {k: cloud.get(k) for k in ("repo", "when", "run_url") if cloud.get(k)},
        "configured": config_path.exists() and env_path.exists() and not _is_template(config_path, "config.example.yaml"),
    })
    # What the page shows instead of the full form once everything is saved.
    state["saved"] = bool(state["configured"] and (state["topics"] or state["questions"])
                          and (state["mode"] != "cloud" or state["cloud"].get("repo")))
    state["summary"] = {
        "mode": state["mode"], "topics": state["topics"], "questions": state["questions"],
        "runs": state["cloud"].get("when", "") if state["mode"] == "cloud" else "when you press Start",
        "repo": state["cloud"].get("repo", "") if state["mode"] == "cloud" else "",
        "email_to": state["email_to"]}
    return state


# ---------------------------------------------------------------------------
# Running Scribe from the page
# ---------------------------------------------------------------------------

class Runner:
    """Starts `scribe run` (or other commands) as a background process and reports on it."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.label = ""
        self.lock = threading.Lock()

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, label: str, argv: list[str]) -> bool:
        with self.lock:
            if self.running():
                return False
            RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
            log = open(RUN_LOG, "w", encoding="utf-8", errors="replace")   # noqa: SIM115 — lives with the process
            log.write(f"== {label} ==\n")
            log.flush()
            flags = 0
            if sys.platform == "win32":
                flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            self.proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         creationflags=flags, env=_utf8_env())
            self.label = label
            return True

    def status(self) -> dict:
        tail = ""
        if RUN_LOG.exists():
            tail = RUN_LOG.read_text(encoding="utf-8", errors="replace")[-4000:]
        code = None if self.proc is None else self.proc.poll()
        return {"running": self.running(), "label": self.label, "exit_code": code, "log": tail}


def _utf8_env() -> dict[str, str]:
    import os
    return {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def scribe_argv(*args: str) -> list[str]:
    return [sys.executable, "-m", "scribe", *args]


def ollama_status(model: str) -> dict:
    """Is Ollama installed, and is the chosen model downloaded?"""
    exe = shutil.which("ollama")
    if not exe:
        return {"installed": False, "model_ready": False}
    try:
        out = subprocess.run([exe, "list"], capture_output=True, text=True, timeout=20,
                             creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        names = {ln.split()[0] for ln in out.stdout.splitlines()[1:] if ln.strip()}
        ready = model in names or f"{model}:latest" in names
        return {"installed": True, "model_ready": ready}
    except (OSError, subprocess.SubprocessError):
        return {"installed": True, "model_ready": False}


# ---------------------------------------------------------------------------
# The cloud setup, run in the background while the page shows its progress
# ---------------------------------------------------------------------------

_SECRET_FIELDS = (("github_token", "SCRIBE_GITHUB_TOKEN"), ("kaggle_username", "KAGGLE_USERNAME"),
                  ("kaggle_key", "KAGGLE_KEY"), ("smtp_password", "SMTP_PASSWORD"),
                  ("email_from", "SCRIBE_EMAIL_FROM"), ("email_to", "SCRIBE_EMAIL_TO"))


def cloud_answers(data: dict, env_path: Path = ENV_PATH) -> dict:
    """The form, with anything left blank filled from what is already saved (so nothing is asked twice)."""
    env, answers = read_env(env_path), dict(data)
    answers["mode"] = "cloud"
    for key, env_key in _SECRET_FIELDS:
        if not str(answers.get(key) or "").strip():
            answers[key] = env.get(env_key, "")
    answers.setdefault("run_days", ["mon", "tue", "wed", "thu", "fri"])
    return answers


def fingerprint(answers: dict, config_text: str) -> str:
    """A short hash of what is on GitHub (no secrets), to tell 'same answers again' from 'something changed'."""
    import hashlib

    try:
        cfg = cloud_mod.cloud_config(config_text)
    except cloud_mod.CloudError:
        cfg = ""
    keys = ("email_from", "email_to", "kaggle_username", "run_time", "timezone", "run_days")
    blob = json.dumps([cfg] + [answers.get(k) for k in keys], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


class CloudJob:
    """One cloud setup / launch at a time, with a log the page can poll."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.log: list[str] = []
        self.running = False
        self.error = ""
        self.state: dict = {}

    def start(self, work) -> bool:
        with self.lock:
            if self.running:
                return False
            self.log, self.error, self.state, self.running = [], "", {}, True
        threading.Thread(target=self._run, args=(work,), daemon=True).start()
        return True

    def _run(self, work) -> None:
        try:
            self.state = work(self.log.append) or {}
        except cloud_mod.CloudError as exc:
            self.error = str(exc)
        except Exception as exc:  # noqa: BLE001 - shown on the page, never a stack trace
            logger_ = logging.getLogger(__name__)
            logger_.exception("cloud setup failed")
            self.error = f"Something unexpected went wrong ({exc.__class__.__name__}: {exc})."
        finally:
            self.running = False

    def status(self, answers_token: str) -> dict:
        out = {"running": self.running, "log": list(self.log), "error": self.error, "state": self.state}
        repo = self.state.get("repo") or cloud_mod.load_state(CLOUD_STATE).get("repo")
        if not self.running and not self.error and repo and answers_token:
            try:
                out["run"] = cloud_mod.run_status(answers_token, repo, self.state.get("asked"))
            except cloud_mod.CloudError as exc:
                out["run"] = {"status": "unknown", "conclusion": None, "error": str(exc)}
        return out


def _cloud_check(data: dict) -> dict:
    """Is the cloud already set up? If so, is it the same as the form? (Looks only; changes nothing.)"""
    answers = cloud_answers(data)
    info = cloud_mod.check(answers["github_token"])
    out = {"configured": info["configured"], "repo": info["repo"], "missing": info["missing"], "cron": info["cron"]}
    if info["configured"]:
        saved = cloud_mod.load_state(CLOUD_STATE)
        out["when"] = saved.get("when", "")
        try:
            text, _env = _build({**data, "mode": "cloud"}, CONFIG_PATH)
            env = read_env()
            typed = any(str(data.get(k) or "").strip() and re.sub(r"\s+", "", str(data[k])) != env.get(e, "")
                        for k, e in _SECRET_FIELDS)
            out["unchanged"] = bool(saved.get("fingerprint")) and saved["fingerprint"] == fingerprint(answers, text) \
                and not typed
        except ValueError:
            out["unchanged"] = False
    else:
        out["problems"] = validate({**data, "mode": "cloud"}) + cloud_mod.problems(answers)
    return out


def _launch_work(data: dict, update: bool, smoke: bool):
    """Returns the function the background thread runs for /api/cloud-launch."""
    answers = cloud_answers(data)
    config_text = None
    if update:
        save({**data, "mode": "cloud"}, force=True)             # the user said yes: write the files
        config_text = CONFIG_PATH.read_text(encoding="utf-8")
        update_env({k: answers[a] for a, k in _SECRET_FIELDS if answers.get(a)}, ENV_PATH)

    def work(log):
        state = cloud_mod.launch(answers, config_text, log, update=update, smoke=smoke)
        saved = cloud_mod.load_state(CLOUD_STATE)
        saved.update({k: state[k] for k in ("repo", "cron", "when", "run_url") if state.get(k)})
        if update:
            saved.update(mode="cloud", run_time=answers["run_time"], timezone=answers["timezone"],
                         run_days=answers["run_days"],
                         fingerprint=fingerprint(answers, config_text or ""))
        cloud_mod.save_state(saved, CLOUD_STATE)
        return state
    return work


# ---------------------------------------------------------------------------
# The web server
# ---------------------------------------------------------------------------

def make_handler(token: str, runner: Runner, port: int, job: CloudJob | None = None):
    job = job or CloudJob()
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "ScribeSetup"

        def log_message(self, *_args) -> None:        # keep the terminal quiet
            pass

        # -- helpers --
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict, code: int = 200) -> None:
            self._send(code, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

        def _trusted(self) -> bool:
            """Blocks other websites and other computers from talking to this server."""
            if self.headers.get("Host", "") not in allowed_hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin.replace("http://", "") in allowed_hosts

        def _authed(self) -> bool:
            return self._trusted() and secrets.compare_digest(self.headers.get("X-Scribe-Token", ""), token)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("request too large")
            return json.loads(self.rfile.read(length) or b"{}")

        # -- routes --
        def do_GET(self) -> None:       # noqa: N802
            if not self._trusted():
                return self._send(403, b"forbidden", "text/plain")
            if self.path == "/":
                html = (files("scribe") / "templates" / "setup.html").read_text(encoding="utf-8")
                return self._send(200, html.replace("__TOKEN__", token).encode("utf-8"),
                                  "text/html; charset=utf-8")
            if not self._authed():
                return self._send(403, b"forbidden", "text/plain")
            if self.path == "/api/state":
                state = current_state()
                state["ollama"] = ollama_status(state["llm_model"]) if state["llm_provider"] == "ollama" else None
                return self._json(state)
            if self.path == "/api/status":
                return self._json(runner.status())
            if self.path == "/api/cloud-status":
                return self._json(job.status(read_env().get("SCRIBE_GITHUB_TOKEN", "")))
            self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:      # noqa: N802
            if not self._authed():
                return self._send(403, b"forbidden", "text/plain")
            try:
                data = self._body()
                if self.path == "/api/save":
                    # Never overwrites saved settings unless the page says the user agreed.
                    return self._json({"ok": True, **save(data, force=bool(data.get("confirm_update")))})
                if self.path == "/api/cloud-check":
                    return self._json({"ok": True, **_cloud_check(data)})
                if self.path in ("/api/cloud-launch", "/api/cloud-run-full"):
                    full = self.path == "/api/cloud-run-full"
                    update = bool(data.get("update")) and not full
                    work = _launch_work({**data, "mode": "cloud"}, update=update, smoke=not full)
                    started = job.start(work)
                    return self._json({"ok": started, "error": "" if started else
                                       "A cloud setup is already running. Wait for it to finish."})
                if self.path == "/api/check":
                    return self._json({"ok": runner.start("Checking your setup", scribe_argv("doctor"))})
                if self.path == "/api/test-email":
                    return self._json({"ok": runner.start("Sending a test email", scribe_argv("test-email"))})
                if self.path == "/api/pull-model":
                    model = current_state()["llm_model"]
                    exe = shutil.which("ollama")
                    if not exe:
                        return self._json({"ok": False, "error": "Ollama is not installed yet."}, 400)
                    return self._json({"ok": runner.start(f"Downloading the AI model {model} (about 5 GB)",
                                                           [exe, "pull", model])})
                if self.path == "/api/start":
                    return self._json({"ok": runner.start("Scribe is working", scribe_argv("run"))})
                self._send(404, b"not found", "text/plain")
            except (ValueError, TypeError, json.JSONDecodeError, cloud_mod.CloudError) as exc:
                self._json({"ok": False, "error": str(exc)}, 400)

    return Handler


def serve(port: int = 8765, open_browser: bool = True) -> None:
    token = secrets.token_urlsafe(24)
    runner = Runner()
    server = None
    for p in range(port, port + 20):                 # first free port
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), make_handler(token, runner, p))
            port = p
            break
        except OSError:
            continue
    if server is None:
        sys.exit("ERROR: could not open a local port for the setup page.")
    url = f"http://127.0.0.1:{port}/"
    print(f"Scribe setup is open at {url}\nLeave this window open while you use it. Press Ctrl+C to close.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nSetup closed. (A run that you started keeps going in the background.)")
    finally:
        server.server_close()
