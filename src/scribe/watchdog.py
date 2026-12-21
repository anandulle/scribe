"""A safety net for GitHub's scheduler: "did today's cloud digest start?" and, if not, one click to start it.

GitHub runs the daily digest from a cron line, but scheduled workflows are best-effort and can start late or
not at all. This module is meant to be run by a task on your own computer a little after the scheduled time
(``scribe watchdog install`` sets that up on Windows). It

1. works out when today's scheduled run was due (from the cron line in your copy of the workflow),
2. asks GitHub whether a run started since then,
3. stays silent if one did and it is fine, and otherwise pops up a message asking
   "Start it now?" (Yes starts the full digest through the same button as *Run workflow* on GitHub).

Nothing leaves your machine except calls to api.github.com with your own token.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scribe import cloud
from scribe.cloud import CloudError, GitHub

logger = logging.getLogger(__name__)

TASK_NAME = "Scribe digest check"
LOG_PATH = Path("data") / "watchdog.log"
GRACE = timedelta(minutes=2)             # a run created this long before the due time still counts


# ---------------------------------------------------------------------------
# When was the scheduled run due?
# ---------------------------------------------------------------------------

def _dow_set(field: str) -> set[int]:
    out: set[int] = set()
    for part in field.split(","):
        if part == "*":
            out |= set(range(7))
            continue
        m = re.fullmatch(r"(\d)(?:-(\d))?", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
            out |= {d % 7 for d in range(lo, hi + 1)}
    return out


def last_due(cron: str, now: datetime) -> datetime | None:
    """The latest firing time of a GitHub cron line ('M H * * D', UTC) at or before *now* (aware datetime)."""
    parts = cron.split()
    if len(parts) < 5 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    minute, hour, days = int(parts[0]), int(parts[1]), _dow_set(parts[4])
    now_utc = now.astimezone(UTC)
    for back in range(0, 9):
        day = (now_utc - timedelta(days=back)).date()
        due = datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)
        if due <= now_utc and (due.weekday() + 1) % 7 in days:       # cron: Sunday = 0
            return due
    return None


def assess(cron: str, runs: list[dict], now: datetime) -> dict:
    """Decide what to do. ``runs`` are GitHub workflow-run dicts (newest first).

    status: "no_schedule_today" | "ok" (started, running or fine) | "failed" | "missing".
    """
    due = last_due(cron, now)
    local = now.astimezone()
    if due is None or due.astimezone().date() != local.date():
        return {"status": "no_schedule_today", "due": due}
    real = []
    for run in runs:
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if created >= due - GRACE and run.get("conclusion") not in ("skipped", "cancelled"):
            real.append(run)
    if not real:
        return {"status": "missing", "due": due}
    run = real[0]
    if run.get("status") == "completed" and run.get("conclusion") != "success":
        return {"status": "failed", "due": due, "run": run}
    return {"status": "ok", "due": due, "run": run}


# ---------------------------------------------------------------------------
# Finding the token and the repository
# ---------------------------------------------------------------------------

def _gh_exe() -> str | None:
    found = shutil.which("gh")
    if found:
        return found
    for guess in (r"C:\Program Files\GitHub CLI\gh.exe", "/usr/local/bin/gh", "/opt/homebrew/bin/gh"):
        if Path(guess).exists():
            return guess
    return None


def find_token() -> str:
    from scribe.setup_ui import read_env

    token = read_env().get("SCRIBE_GITHUB_TOKEN") or os.environ.get("SCRIBE_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token.strip()
    exe = _gh_exe()
    if exe:
        try:
            out = subprocess.run([exe, "auth", "token"], capture_output=True, text=True, timeout=20)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    raise CloudError("No GitHub token found. Run `scribe setup` (cloud mode) or `gh auth login` once.")


def find_repo(gh: GitHub, explicit: str | None = None) -> str:
    if explicit:
        return explicit
    if os.environ.get("SCRIBE_REPO"):
        return os.environ["SCRIBE_REPO"]
    saved = cloud.load_state(Path("configs/cloud.json")).get("repo")
    if saved:
        return saved
    try:
        url = subprocess.run(["git", "config", "--get", "remote.origin.url"], capture_output=True, text=True,
                             timeout=10).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
        if m:
            return m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return cloud.repo_name(gh.get("/user").json()["login"])


def fetch_state(gh: GitHub, repo: str) -> tuple[str, str, list[dict]]:
    """(cron line, default branch, recent runs) of the repository's daily workflow."""
    branch = gh.get(f"/repos/{repo}").json().get("default_branch") or "main"
    wf = gh.request("GET", f"/repos/{repo}/contents/{cloud.WORKFLOW_PATH}", ok=(200, 404), params={"ref": branch})
    cron = ""
    if wf.status_code == 200:
        m = re.search(r'-\s*cron:\s*"([^"]*)"', base64.b64decode(wf.json()["content"]).decode("utf-8"))
        cron = m.group(1) if m else ""
    runs = gh.request("GET", f"/repos/{repo}/actions/workflows/{cloud.WORKFLOW_FILE}/runs", ok=(200, 404),
                      params={"per_page": 10})
    return cron, branch, (runs.json().get("workflow_runs") or []) if runs.status_code == 200 else []


# ---------------------------------------------------------------------------
# The popup
# ---------------------------------------------------------------------------

def popup(message: str, title: str = "Scribe", ask: bool = True) -> bool:
    """Show a message; with ask=True return True for Yes. Windows and macOS have real popups; elsewhere the console."""
    if sys.platform == "win32":
        import ctypes

        # MB_YESNO + question icon, or MB_OK + information icon; always in front (SETFOREGROUND | TOPMOST)
        flags = 0x10000 | 0x40000 | ((0x4 | 0x20) if ask else 0x40)
        answer = ctypes.windll.user32.MessageBoxW(0, message, title, flags)
        return answer == 6 if ask else True                      # 6 = Yes
    if sys.platform == "darwin":
        from scribe import scheduler

        buttons = ["No", "Yes"] if ask else ["OK"]
        return scheduler.show_dialog(message, title, buttons, 3600 * 3) == ("Yes" if ask else "OK")
    print(f"{title}: {message}")
    return input("Start it now? [y/N] ").strip().lower().startswith("y") if ask else True


def _log(line: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}  {line}\n")
    except OSError:
        pass


def _clock(dt: datetime) -> str:
    return dt.astimezone().strftime("%H:%M")


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def check(repo: str | None = None, *, assume_yes: bool = False, dry_run: bool = False, force: bool = False,
          now: datetime | None = None, gh: GitHub | None = None, ask=None) -> str:
    """Run the check once. Returns the status string (also logged to data/watchdog.log)."""
    ask = ask or popup
    now = now or datetime.now(UTC)
    gh = gh or GitHub(find_token())
    repo = find_repo(gh, repo)
    cron, branch, runs = fetch_state(gh, repo)
    if not cron:
        raise CloudError(f"No schedule found in {repo}'s {cloud.WORKFLOW_FILE}. Is the daily digest set up there?")
    result = assess(cron, runs, now)
    status, due = result["status"], result.get("due")
    if status == "no_schedule_today" and force:
        status = "missing"
    if status == "no_schedule_today":
        _log(f"{repo}: nothing was due today (cron {cron}).")
        return status
    if status == "ok":
        _log(f"{repo}: today's run (due {_clock(due)}) started: {result['run'].get('status')}.")
        return status
    when = _clock(due) if due else "today"
    if status == "missing":
        text = (f"Today's Scribe digest was due at {when} but has not started on GitHub.\n\n"
                "Start it now? It takes about 20-40 minutes, then the digest arrives by email.")
    else:
        text = (f"Today's Scribe digest (due {when}) ran but did not finish successfully.\n\n"
                "Run it again now? It takes about 20-40 minutes, then the digest arrives by email.")
    if dry_run:
        _log(f"{repo}: {status} (dry run, nothing started).")
        print(f"{status}: {text}")
        return status
    if not (assume_yes or ask(text, "Scribe: start today's digest?")):
        _log(f"{repo}: {status}; you chose not to start it.")
        return "declined"
    cloud.dispatch(gh, repo, branch, smoke=False)
    _log(f"{repo}: {status}; started the full digest by hand.")
    if not assume_yes:
        ask("Started. Your digest should arrive by email in about 20-40 minutes.", "Scribe", False)
    return "started"


def demo(ask=None) -> str:
    """Show the real popup with sample wording, so you know what to expect. Starts nothing."""
    ask = ask or popup
    text = ("TEST: Today's Scribe digest was due at 09:00 but has not started on GitHub.\n\n"
            "Start it now? It takes about 20-40 minutes, then the digest arrives by email.\n\n"
            "(This is only a preview: nothing will be started.)")
    yes = ask(text, "Scribe: start today's digest? (preview)")
    ask("You pressed Yes. A real check would start the digest now and tell you the email is on its way."
        if yes else "You pressed No. A real check would leave things as they are.", "Scribe (preview)", False)
    return "preview-yes" if yes else "preview-no"


# ---------------------------------------------------------------------------
# The Windows task
# ---------------------------------------------------------------------------

def task_arguments(src_dir: str) -> str:
    """Run `scribe watchdog` with this copy's source folder on the path (no `pip install` needed for the task)."""
    return ('-c "import sys; sys.path.insert(0, \'' + src_dir.replace("\\", "/") + '\'); sys.argv = [\'scribe\', \'watchdog\']; '
            'from scribe.cli import main; main()"')


def task_script(python: str, workdir: str, time_text: str, arguments: str = "-m scribe watchdog") -> str:
    """PowerShell that registers the daily check (current user, only when logged on, so the popup can show)."""
    if not re.fullmatch(r"\d{1,2}:\d{2}", time_text):
        raise CloudError("Give the time as HH:MM, for example 10:00.")
    q = lambda s: s.replace("'", "''")                                                          # noqa: E731
    return "\n".join([
        "$ErrorActionPreference = 'Stop'",
        f"$action = New-ScheduledTaskAction -Execute '{q(python)}' -Argument '{q(arguments)}' "
        f"-WorkingDirectory '{q(workdir)}'",
        f"$trigger = New-ScheduledTaskTrigger -Daily -At '{time_text}'",
        "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3)",
        f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action -Trigger $trigger -Settings $settings "
        "-Description 'Asks whether today''s Scribe digest started on GitHub and offers to start it.' -Force | Out-Null",
    ])


def _powershell(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                          capture_output=True, text=True, timeout=60)


def install(time_text: str = "10:00") -> str:
    if sys.platform != "win32":
        raise CloudError("The automatic task is for Windows. Elsewhere, run `scribe watchdog` from cron or launchd "
                         f"at {time_text}.")
    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    python = str(windowless if windowless.exists() else exe)
    src_dir = str(Path(__file__).resolve().parents[1])
    out = _powershell(task_script(python, str(Path.cwd()), time_text, task_arguments(src_dir)))
    if out.returncode != 0:
        raise CloudError("Could not create the Windows task: " + (out.stderr or out.stdout).strip()[:300])
    return (f"Installed: '{TASK_NAME}' runs every day at {time_text}. If today's digest has not started on GitHub, "
            "a popup asks whether to start it. It stays silent when everything is fine.")


def uninstall() -> str:
    if sys.platform != "win32":
        return "Nothing to remove here."
    out = _powershell(f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false")
    return "Removed." if out.returncode == 0 else "There was no such task."


def status() -> str:
    if sys.platform != "win32":
        return "Not applicable on this system."
    out = _powershell(f"$t = Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue; "
                      "if ($t) { $i = $t | Get-ScheduledTaskInfo; \"installed; next run: $($i.NextRunTime); "
                      "last run: $($i.LastRunTime)\" } else { 'not installed' }")
    return out.stdout.strip() or "unknown"
