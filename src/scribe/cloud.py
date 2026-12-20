"""
cloud.py — one-time cloud setup: put everything on GitHub, then start the first run.

The daily digest runs in the cloud: GitHub Actions is the scheduler, a free Kaggle GPU runs the
Qwen3-30B-A3B model (deploy/kaggle_run.py, unchanged), and the email comes from GitHub.  This module does
the clicking a person would otherwise do on github.com, from the answers given on the setup page:

  1. your own copy (fork) of Scribe, with GitHub Actions switched on and brought up to date
  2. the secrets (Kaggle login, Gmail app password, addresses, your topics/questions/key papers) stored
     encrypted on GitHub, and the variable ENABLE_DIGEST
  3. the daily time, written into the workflow's cron line (converted to UTC)
  4. a first run (the short smoke test), so you know it works before the schedule takes over

Only this one repository is used: the "already seen" history is kept on its ``scribe-state`` branch by the
workflow itself (deploy/save_result.py), and the digest is emailed.

Every step checks before it changes anything, so running it again with edited answers is safe: it only
updates what changed.  Nothing here prints a secret.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import yaml

logger = logging.getLogger(__name__)

UPSTREAM = os.environ.get("SCRIBE_UPSTREAM", "anandulle/scribe")     # the repository that gets forked
WORKFLOW_FILE = "daily-digest.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW_FILE}"
STATE_BRANCH = "scribe-state"
API = "https://api.github.com"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CRON_DAYS = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 0}
MAX_TOPICS = 8        # topics + research questions: the Kaggle run is capped at about 2 hours

SECRET_NAMES = ("KAGGLE_USERNAME", "KAGGLE_KEY", "SMTP_PASSWORD", "SCRIBE_EMAIL_FROM", "SCRIBE_EMAIL_TO",
                "SCRIBE_CONFIG")


class CloudError(Exception):
    """A problem explained in plain words, safe to show on the page."""


# ---------------------------------------------------------------------------
# Time: "09:00 in India" -> a UTC cron line
# ---------------------------------------------------------------------------

def valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def cron_for(time_text: str, tz: str, days: list[str], today: datetime | None = None) -> tuple[str, str]:
    """(cron line in UTC, plain-words summary) for HH:MM in timezone *tz* on the given weekdays.

    GitHub's cron is always UTC and has no daylight saving, so the offset used is today's.
    """
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", time_text or "")
    if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
        raise CloudError("The daily time must look like 09:00 (24-hour clock).")
    if not valid_timezone(tz):
        raise CloudError(f"I don't know the timezone {tz!r}. Use a name like Asia/Kolkata or Europe/London.")
    days = [d for d in DAYS if d in {str(x).lower()[:3] for x in days}]
    if not days:
        raise CloudError("Pick at least one day of the week.")
    zone = ZoneInfo(tz)
    now = (today or datetime.now(zone)).astimezone(zone)
    local = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    utc = local.astimezone(ZoneInfo("UTC"))
    shift = (utc.date() - local.date()).days                      # the UTC time may fall on another weekday
    utc_days = sorted({(CRON_DAYS[d] + shift) % 7 for d in days})
    dow = "*" if len(utc_days) == 7 else ",".join(str(d) for d in utc_days)
    names = ", ".join(d.capitalize() for d in days) if len(days) < 7 else "every day"
    return (f"{utc.minute} {utc.hour} * * {dow}",
            f"{names} at {int(m.group(1)):02d}:{m.group(2)} ({tz}) = {utc:%H:%M} UTC")


# ---------------------------------------------------------------------------
# What goes into the SCRIBE_CONFIG secret
# ---------------------------------------------------------------------------

def cloud_config(config_text: str) -> str:
    """The config for the cloud run: the user's own settings, minus things that only matter on a laptop.

    The model section is replaced on Kaggle itself (vLLM + Qwen3-30B-A3B), so only the time limits stay.
    """
    cfg = yaml.safe_load(config_text) or {}
    if not cfg.get("topics"):
        raise CloudError("There are no topics or questions to follow yet.")
    cfg.pop("schedule", None)                       # the laptop popups; the cloud schedule is the cron line
    cfg["delivery_method"] = ["markdown"]           # Kaggle only saves; GitHub sends the email
    cfg["llm"] = {"timeout_seconds": 600, "max_output_tokens": 1500, "context_chars": 12000}
    return yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)


def encrypt_secret(public_key_b64: str, value: str) -> str:
    """GitHub's secret format: a libsodium sealed box under the repository's public key."""
    try:
        from nacl import encoding, public
    except ImportError as exc:                      # pragma: no cover - PyNaCl is a dependency
        raise CloudError("The 'pynacl' package is missing: run  pip install pynacl") from exc
    key = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    return base64.b64encode(public.SealedBox(key).encrypt(value.encode("utf-8"))).decode("ascii")


# ---------------------------------------------------------------------------
# A small GitHub client
# ---------------------------------------------------------------------------

class GitHub:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None, base_url: str = API) -> None:
        self.client = httpx.Client(base_url=base_url, timeout=30, transport=transport, headers={
            "Authorization": f"Bearer {token.strip()}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "scribe-setup"})
        self.scopes: set[str] | None = None

    def request(self, method: str, path: str, ok: tuple[int, ...] = (200, 201, 202, 204), **kw) -> httpx.Response:
        try:
            r = self.client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise CloudError(f"Could not reach GitHub ({exc.__class__.__name__}). Check your internet connection.") from exc
        if r.status_code in ok:
            return r
        message = ""
        try:
            message = str(r.json().get("message") or "")
        except ValueError:
            pass
        if r.status_code == 401:
            raise CloudError("GitHub did not accept the token. Create a new one (step 1 on the page) and paste it again.")
        if r.status_code == 403 and "rate limit" in message.lower():
            raise CloudError("GitHub says too many requests were made. Wait a few minutes and press the button again.")
        if r.status_code in (403, 404):
            raise CloudError(f"GitHub refused {method} {path.split('?')[0]} ({r.status_code}: {message or 'not allowed'}). "
                             "The token needs the 'repo' and 'workflow' permissions.")
        raise CloudError(f"GitHub answered {r.status_code} to {method} {path.split('?')[0]}: {message}")

    def get(self, path: str, **kw) -> httpx.Response:
        return self.request("GET", path, **kw)

    def user(self) -> str:
        r = self.get("/user")
        header = r.headers.get("X-OAuth-Scopes")
        self.scopes = {s.strip() for s in header.split(",") if s.strip()} if header is not None else None
        if self.scopes is not None and not {"repo", "workflow"} <= self.scopes:
            missing = sorted({"repo", "workflow"} - self.scopes)
            raise CloudError("The GitHub token is missing permission: " + ", ".join(missing)
                             + ". Create a new token with the link on the page (it ticks them for you).")
        return r.json()["login"]

    def exists(self, path: str) -> bool:
        return self.request("GET", path, ok=(200, 404)).status_code == 200


# ---------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------

def _wait(fn: Callable[[], bool], seconds: int, what: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if fn():
            return
        time.sleep(2)
    raise CloudError(f"GitHub is taking too long to {what}. Wait a minute and press the button again.")


def ensure_fork(gh: GitHub, login: str, log: Callable[[str], None]) -> tuple[str, str]:
    """Your copy of Scribe: (owner/name, default branch)."""
    up_owner, up_name = UPSTREAM.split("/", 1)
    repo = UPSTREAM if login.lower() == up_owner.lower() else f"{login}/{up_name}"
    if gh.exists(f"/repos/{repo}"):
        log(f"✓ Using your copy of Scribe: {repo}")
    else:
        log(f"Making your own copy of Scribe ({repo}) …")
        gh.request("POST", f"/repos/{UPSTREAM}/forks", json={"default_branch_only": True})
        _wait(lambda: gh.exists(f"/repos/{repo}"), 90, "create your copy of Scribe")
        time.sleep(3)
        log(f"✓ Created {repo}")
    branch = gh.get(f"/repos/{repo}").json().get("default_branch") or "main"
    if repo != UPSTREAM:        # bring a fork up to date (best effort: it may already be, or have changes)
        r = gh.request("POST", f"/repos/{repo}/merge-upstream", json={"branch": branch}, ok=(200, 409, 422, 404))
        log("✓ Your copy is up to date with Scribe" if r.status_code == 200 else
            "• Could not sync your copy with the latest Scribe (kept as it is)")
    # Forks start with Actions switched off: turn them on.
    gh.request("PUT", f"/repos/{repo}/actions/permissions", json={"enabled": True, "allowed_actions": "all"},
               ok=(204, 200, 409))
    wf = gh.get(f"/repos/{repo}/actions/workflows").json().get("workflows") or []
    daily = next((w for w in wf if w.get("path") == WORKFLOW_PATH), None)
    if not daily:
        raise CloudError(f"The copy {repo} has no {WORKFLOW_PATH}. Is it a copy of Scribe?")
    if daily.get("state") != "active":
        gh.request("PUT", f"/repos/{repo}/actions/workflows/{daily['id']}/enable", ok=(204, 200))
    log("✓ GitHub Actions is on")
    return repo, branch


def set_secret(gh: GitHub, repo: str, name: str, value: str) -> None:
    pk = gh.get(f"/repos/{repo}/actions/secrets/public-key").json()
    gh.request("PUT", f"/repos/{repo}/actions/secrets/{name}",
               json={"encrypted_value": encrypt_secret(pk["key"], value), "key_id": pk["key_id"]})


def set_variable(gh: GitHub, repo: str, name: str, value: str) -> None:
    if gh.exists(f"/repos/{repo}/actions/variables/{name}"):
        gh.request("PATCH", f"/repos/{repo}/actions/variables/{name}", json={"name": name, "value": value})
    else:
        gh.request("POST", f"/repos/{repo}/actions/variables", json={"name": name, "value": value})


def patch_workflow(text: str, cron: str) -> str:
    """The workflow text with its cron line replaced by *cron*."""
    new, n = re.subn(r'(-\s*cron:\s*)"[^"]*"', lambda m: f'{m.group(1)}"{cron}"', text, count=1)
    if n != 1:
        raise CloudError("The workflow file has no schedule line I can change.")
    return new


def set_schedule(gh: GitHub, repo: str, branch: str, cron: str, log: Callable[[str], None]) -> None:
    r = gh.get(f"/repos/{repo}/contents/{WORKFLOW_PATH}", params={"ref": branch}).json()
    current = base64.b64decode(r["content"]).decode("utf-8")
    updated = patch_workflow(current, cron)
    if updated == current:
        log("✓ The daily time is already set")
        return
    gh.request("PUT", f"/repos/{repo}/contents/{WORKFLOW_PATH}", json={
        "message": "scribe: set the daily time", "branch": branch, "sha": r["sha"],
        "content": base64.b64encode(updated.encode("utf-8")).decode("ascii")})
    log(f"✓ Daily time saved on GitHub (cron {cron} UTC)")


def dispatch(gh: GitHub, repo: str, branch: str, smoke: bool) -> datetime:
    """Start the pipeline now. Returns the moment it was asked for."""
    asked = datetime.now().astimezone()
    gh.request("POST", f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/dispatches", json={
        "ref": branch, "inputs": {"smoke_test": "true" if smoke else "false", "resend_last": "false"}})
    return asked


def latest_run(gh: GitHub, repo: str, since: datetime | None = None) -> dict | None:
    """The newest manual run of the workflow (started after *since*), in plain fields."""
    runs = gh.get(f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs",
                  params={"event": "workflow_dispatch", "per_page": 5}).json().get("workflow_runs") or []
    for run in runs:
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if since is None or created >= since - timedelta(seconds=30):
            return {"id": run["id"], "status": run["status"], "conclusion": run.get("conclusion"),
                    "url": run["html_url"], "created": run["created_at"]}
    return None


# ---------------------------------------------------------------------------
# Everything, in order
# ---------------------------------------------------------------------------

def problems(answers: dict) -> list[str]:
    """What is still missing or wrong for the cloud setup, in plain words."""
    out: list[str] = []
    for key, label in (("github_token", "the GitHub token"), ("kaggle_username", "your Kaggle username"),
                       ("kaggle_key", "your Kaggle API key"), ("smtp_password", "the Gmail app password"),
                       ("email_from", "the Gmail address that sends the digest"),
                       ("email_to", "where the digest should go")):
        if not str(answers.get(key) or "").strip():
            out.append(f"Fill in {label}.")
    if len(answers.get("topics") or []) + len(answers.get("questions") or []) > MAX_TOPICS:
        out.append(f"Use at most {MAX_TOPICS} topics and questions together: the daily cloud run has a "
                   "two-hour limit and every one takes time.")
    try:
        cron_for(answers.get("run_time") or "", answers.get("timezone") or "", answers.get("run_days") or [])
    except CloudError as exc:
        out.append(str(exc))
    return out


def repo_name(login: str) -> str:
    up_owner, up_name = UPSTREAM.split("/", 1)
    return UPSTREAM if login.lower() == up_owner.lower() else f"{login}/{up_name}"


def inspect(gh: GitHub, login: str) -> dict:
    """Is the cloud already set up? Looks only (changes nothing).

    configured = your copy exists, every secret is stored, the digest is switched on and the workflow has a
    schedule.  ``missing`` says what is not there yet.
    """
    repo = repo_name(login)
    info = {"configured": False, "repo": repo, "branch": "main", "cron": "", "missing": []}
    r = gh.request("GET", f"/repos/{repo}", ok=(200, 404))
    if r.status_code != 200:
        info["missing"].append("your copy of Scribe")
        return info
    info["branch"] = r.json().get("default_branch") or "main"
    have = {s["name"] for s in gh.get(f"/repos/{repo}/actions/secrets", params={"per_page": 100}).json().get("secrets", [])}
    info["missing"] += [n for n in SECRET_NAMES if n not in have]
    on = gh.request("GET", f"/repos/{repo}/actions/variables/ENABLE_DIGEST", ok=(200, 404))
    if on.status_code != 200 or on.json().get("value") != "true":
        info["missing"].append("ENABLE_DIGEST")
    wf = gh.request("GET", f"/repos/{repo}/contents/{WORKFLOW_PATH}", ok=(200, 404), params={"ref": info["branch"]})
    if wf.status_code == 200:
        m = re.search(r'-\s*cron:\s*"([^"]*)"', base64.b64decode(wf.json()["content"]).decode("utf-8"))
        info["cron"] = m.group(1) if m else ""
    if not info["cron"]:
        info["missing"].append("the daily schedule")
    info["configured"] = not info["missing"]
    return info


def check(token: str, transport: httpx.BaseTransport | None = None) -> dict:
    """{configured, repo, cron, missing}: used by the page before it asks the user anything."""
    if not str(token or "").strip():
        raise CloudError("Paste your GitHub token first.")
    gh = GitHub(token, transport)
    return inspect(gh, gh.user())


def launch(answers: dict, config_text: str | None, log: Callable[[str], None], *, update: bool = True,
           smoke: bool = True, run_now: bool = True, transport: httpx.BaseTransport | None = None) -> dict:
    """The cloud setup, then the first run.

    Settings that are already on GitHub are left alone unless *update* is true: then only the run starts.
    *answers* carries the secrets (never logged). Returns what the page should remember.
    """
    if not str(answers.get("github_token") or "").strip():
        raise CloudError("Fill in the GitHub token.")
    gh = GitHub(answers["github_token"], transport)
    login = gh.user()
    log(f"✓ Signed in to GitHub as {login}")
    info = inspect(gh, login)
    repo, branch = info["repo"], info["branch"]

    if info["configured"] and not update:
        log(f"✓ Your configuration is already on GitHub ({repo}) - left exactly as it is")
        state = {"repo": repo, "branch": branch, "cron": info["cron"], "updated": False}
    else:
        bad = problems(answers)
        if bad:
            raise CloudError(" ".join(bad))
        if not config_text:
            raise CloudError("There is no saved config to send.")
        cron, when = cron_for(answers["run_time"], answers["timezone"], answers["run_days"])
        repo, branch = ensure_fork(gh, login, log)
        if not gh.get(f"/repos/{repo}").json().get("private"):
            log(f"• {repo} is public, so its `{STATE_BRANCH}` branch (links, titles and summaries of papers you "
                "have seen, and your topic names; never keys, passwords or email addresses) is public too.")
        secrets = {"KAGGLE_USERNAME": answers["kaggle_username"].strip(), "KAGGLE_KEY": answers["kaggle_key"].strip(),
                   "SMTP_PASSWORD": re.sub(r"\s+", "", answers["smtp_password"]),
                   "SCRIBE_EMAIL_FROM": answers["email_from"].strip(), "SCRIBE_EMAIL_TO": answers["email_to"].strip(),
                   "SCRIBE_CONFIG": cloud_config(config_text)}
        for name, value in secrets.items():
            set_secret(gh, repo, name, value)
        log("✓ Stored your settings on GitHub, encrypted: " + ", ".join(secrets))
        set_variable(gh, repo, "ENABLE_DIGEST", "true")
        log(f"✓ Switched the daily digest on (what you have already seen is kept on the `{STATE_BRANCH}` branch of {repo})")
        set_schedule(gh, repo, branch, cron, log)
        log(f"✓ Scheduled: {when}")
        state = {"repo": repo, "branch": branch, "cron": cron, "when": when, "updated": True}
    state["run_url"] = f"https://github.com/{repo}/actions/workflows/{WORKFLOW_FILE}"
    if run_now:
        asked = dispatch(gh, repo, branch, smoke)
        state["asked"] = asked.isoformat()
        log("✓ Started the " + ("short test run" if smoke else "full run") + " now. You will get an email in roughly "
            "20-40 minutes.")
    return state


def run_status(token: str, repo: str, since: str | None = None, transport: httpx.BaseTransport | None = None) -> dict:
    gh = GitHub(token, transport)
    run = latest_run(gh, repo, datetime.fromisoformat(since) if since else None)
    return run or {"status": "waiting", "conclusion": None, "url": f"https://github.com/{repo}/actions"}


def save_state(state: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
