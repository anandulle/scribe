"""
scheduler.py — Ask every weekday morning, run only with your permission.

macOS (launchd)
---------------
``scribe schedule install`` writes ``~/Library/LaunchAgents/<label>.plist``
from the ``schedule:`` block and loads it.  On the configured ``days``
(default Mon–Fri) the job is triggered:

* every ``check_every_minutes`` inside the morning window ``time``–``until``
  (default 10:00–11:00).  If the Mac is asleep, launchd fires once when you
  open it;
* inside the evening window ``evening_notice``–``evening_until``
  (default 17:00–18:00);
* at login, when ``run_at_login`` is true (it still only acts inside a window).

Each trigger calls ``scribe run --scheduled``, which:

* morning — if today's digest isn't done and you haven't said "Not today",
  shows a popup explaining exactly what Scribe will do.  It runs **only after
  you click Start**.  "Not today" stops the asking until tomorrow; no answer
  closes the popup after ``ask_timeout_minutes`` and it asks again at the next
  check inside the window;
* evening — shows once: "Scribe is done for today and won't search the web
  again until <next run day>";
* any other day or time — does nothing.

Linux / other
-------------
``scribe schedule install`` prints crontab lines instead (no popups there).
"""

from __future__ import annotations

import logging
import os
import plistlib
import shlex
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

import httpx

from scribe.config import parse_schedule_time, project_root, resolve_db_path, topic_slug

logger = logging.getLogger(__name__)

_LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


# ---------------------------------------------------------------------------
# Once-per-day guard
# ---------------------------------------------------------------------------

def _stamp_path(topic_config: dict) -> Path:
    data_dir = Path(resolve_db_path(topic_config)).parent
    return data_dir / f".last_success_{topic_slug(topic_config.get('topic', ''))}"


def already_ran_today(topic_config: dict, today: date | None = None) -> bool:
    p = _stamp_path(topic_config)
    try:
        return p.read_text(encoding="utf-8").strip() == (today or date.today()).isoformat()
    except OSError:
        return False


def mark_success(topic_config: dict, today: date | None = None) -> None:
    p = _stamp_path(topic_config)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text((today or date.today()).isoformat(), encoding="utf-8")


_LAUNCHD_WEEKDAY = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_PY_WEEKDAY = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # date.weekday() order
_DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
              "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}


def _minutes(value: str) -> int:
    h, m = parse_schedule_time(str(value))
    return h * 60 + m


def _window_times(start: str, end: str | None, step: int) -> list[tuple[int, int]]:
    first = _minutes(start)
    last = _minutes(end) if end else first + 1
    return [(m // 60, m % 60) for m in range(first, last, max(1, step))]


def trigger_times(schedule_cfg: dict) -> list[tuple[int, int]]:
    """Clock times (hour, minute) of the morning checks on each run day."""
    step = int(schedule_cfg.get("check_every_minutes") or 15)
    return _window_times(schedule_cfg["time"], schedule_cfg.get("until") or None, step)


def evening_times(schedule_cfg: dict) -> list[tuple[int, int]]:
    if not schedule_cfg.get("evening_notice"):
        return []
    step = int(schedule_cfg.get("check_every_minutes") or 15)
    return _window_times(
        schedule_cfg["evening_notice"], schedule_cfg.get("evening_until") or None, step
    )


def is_run_day(schedule_cfg: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    return _PY_WEEKDAY[now.weekday()] in (schedule_cfg.get("days") or _PY_WEEKDAY)


def skip_reason(schedule_cfg: dict, now: datetime | None = None) -> str | None:
    """Why a morning trigger at *now* should do nothing, or None to go ahead."""
    now = now or datetime.now()
    if not is_run_day(schedule_cfg, now):
        return f"{_DAY_NAMES[_PY_WEEKDAY[now.weekday()]]} is not a run day"
    if too_early(schedule_cfg, now):
        return f"before {schedule_cfg['time']}"
    if schedule_cfg.get("until") and now.hour * 60 + now.minute >= _minutes(schedule_cfg["until"]):
        return f"after {schedule_cfg['until']} (outside the morning window)"
    return None


def in_evening_window(schedule_cfg: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if not schedule_cfg.get("evening_notice") or not is_run_day(schedule_cfg, now):
        return False
    start = _minutes(schedule_cfg["evening_notice"])
    end = _minutes(schedule_cfg.get("evening_until") or "23:59")
    return start <= now.hour * 60 + now.minute < end


def next_run_day_text(schedule_cfg: dict, today: date | None = None) -> str:
    today = today or date.today()
    days = schedule_cfg.get("days") or list(_PY_WEEKDAY)
    for offset in range(1, 8):
        d = _PY_WEEKDAY[(today.weekday() + offset) % 7]
        if d in days:
            return "tomorrow" if offset == 1 else _DAY_NAMES[d]
    return "the next run day"


def describe_schedule(schedule_cfg: dict) -> str:
    days = schedule_cfg.get("days") or list(_PY_WEEKDAY)
    day_txt = "every day" if len(days) == 7 else ", ".join(_DAY_NAMES[d][:3] for d in days)
    when = (f"between {schedule_cfg['time']} and {schedule_cfg['until']}"
            if schedule_cfg.get("until") else f"at {schedule_cfg['time']}")
    ask = " after you click Start" if schedule_cfg.get("ask_permission", True) else ""
    return f"{day_txt}, {when}{ask}"


# ---------------------------------------------------------------------------
# Per-day stamps (shared by all topics) and a single-instance lock
# ---------------------------------------------------------------------------

def _day_stamp(data_dir: Path, name: str) -> Path:
    return Path(data_dir) / f".scribe_{name}"


def stamped_today(data_dir: Path, name: str, today: date | None = None) -> bool:
    try:
        return _day_stamp(data_dir, name).read_text(encoding="utf-8").strip() == (
            today or date.today()
        ).isoformat()
    except OSError:
        return False


def stamp_today(data_dir: Path, name: str, today: date | None = None) -> None:
    p = _day_stamp(data_dir, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text((today or date.today()).isoformat(), encoding="utf-8")


def _try_lock(fh) -> None:
    """Take an exclusive, non-blocking lock on *fh*; raises OSError if another process holds it."""
    if sys.platform == "win32":          # no fcntl on Windows
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def single_instance(data_dir: Path, name: str = "run"):
    """Yield True if this process got the lock, False if another one holds it."""
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    fh = open(Path(data_dir) / f".scribe_{name}.lock", "a+")   # "a+": never truncates a lock another run holds
    try:
        try:
            _try_lock(fh)
        except OSError:
            yield False
            return
        yield True
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# Popups (macOS)
# ---------------------------------------------------------------------------

_DIALOG_SCRIPT = """
on run argv
    set theButtons to {}
    repeat with i from 4 to count of argv
        set end of theButtons to item i of argv
    end repeat
    set r to display dialog (item 1 of argv) with title (item 2 of argv) buttons theButtons default button (last item of theButtons) with icon note giving up after ((item 3 of argv) as integer)
    if gave up of r then return "__no_answer__"
    return button returned of r
end run
"""


def show_dialog(message: str, title: str, buttons: list[str], timeout_seconds: int) -> str | None:
    """Show a macOS popup; return the clicked button, or None if unanswered/unavailable."""
    if sys.platform != "darwin":
        logger.warning("Popups need macOS — treating as unanswered.")
        return None
    try:
        result = subprocess.run(
            ["osascript", "-", message, title, str(int(timeout_seconds)), *buttons],
            input=_DIALOG_SCRIPT, capture_output=True, text=True,
            timeout=timeout_seconds + 60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not show popup: %s", exc)
        return None
    answer = result.stdout.strip()
    if result.returncode != 0 or not answer or answer == "__no_answer__":
        if result.returncode != 0:
            logger.warning("Popup failed: %s", result.stderr.strip())
        return None
    return answer


def ask_permission(message: str, timeout_minutes: float) -> str:
    """Morning popup. Returns "start", "skip" (Not today) or "no_answer"."""
    answer = show_dialog(
        message, "Scribe — morning research digest",
        ["Not today", "Start"], int(float(timeout_minutes) * 60),
    )
    if answer == "Start":
        return "start"
    if answer == "Not today":
        return "skip"
    return "no_answer"


def show_evening_notice(schedule_cfg: dict, today: date | None = None) -> None:
    when = next_run_day_text(schedule_cfg, today)
    window = (f"between {schedule_cfg['time']} and {schedule_cfg['until']}"
              if schedule_cfg.get("until") else f"at {schedule_cfg['time']}")
    message = (
        "Scribe is done for today.\n\n"
        "It will not search the internet or look for new papers again until "
        f"{when} morning {window}"
        + (" — and only if you click Start then." if schedule_cfg.get("ask_permission", True) else ".")
    )
    show_dialog(message, "Scribe — finished for today", ["OK"], 30 * 60)


def too_early(schedule_cfg: dict, now: datetime | None = None) -> bool:
    """True when it is still before today's scheduled time."""
    hour, minute = parse_schedule_time(str(schedule_cfg["time"]))
    now = now or datetime.now()
    return (now.hour, now.minute) < (hour, minute)


# ---------------------------------------------------------------------------
# Readiness after wake-up
# ---------------------------------------------------------------------------

def _network_up(host: str = "1.1.1.1", port: int = 443, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _ollama_up(base_url: str) -> bool:
    try:
        return httpx.get(base_url.rstrip("/") + "/api/tags", timeout=3.0).is_success
    except httpx.HTTPError:
        return False


def wait_until_ready(ollama_base_url: str | None, timeout_seconds: float, poll_seconds: float = 10.0) -> bool:
    """Wait for internet + Ollama (laptops need a moment after waking).

    *ollama_base_url* ``None`` skips the Ollama check (remote LLM providers).

    Returns True when both are reachable, False if *timeout_seconds* elapsed.
    """
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        net = _network_up()
        llm = _ollama_up(ollama_base_url) if ollama_base_url else True
        if net and llm:
            return True
        if time.monotonic() >= deadline:
            logger.warning(
                "Not ready after %.0fs (network=%s, ollama=%s)", timeout_seconds, net, llm
            )
            return False
        logger.info("Waiting for %s ...", " and ".join(
            n for n, ok in (("network", net), ("Ollama", llm)) if not ok
        ))
        time.sleep(poll_seconds)


_NOTIFY_SCRIPT = """
on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run
"""


def notify(title: str, message: str) -> None:
    """Show a macOS notification (no-op elsewhere or on failure)."""
    if sys.platform != "darwin":
        return
    try:   # text goes in as arguments, never into the script source
        subprocess.run(["osascript", "-", title, message], input=_NOTIFY_SCRIPT, text=True,
                       check=False, timeout=10, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------------------
# launchd job management
# ---------------------------------------------------------------------------

def build_plist(schedule_cfg: dict, config_path: Path, python: str | None = None) -> dict:
    """Return the launchd job definition for *schedule_cfg*."""
    config_path = config_path.resolve()
    workdir = project_root(config_path)
    python = python or sys.executable
    times = sorted(set(trigger_times(schedule_cfg)) | set(evening_times(schedule_cfg)))
    days = schedule_cfg.get("days") or list(_PY_WEEKDAY)
    if len(days) == 7:
        intervals = [{"Hour": h, "Minute": m} for h, m in times]
    else:
        intervals = [
            {"Weekday": _LAUNCHD_WEEKDAY[d], "Hour": h, "Minute": m}
            for d in days for h, m in times
        ]
    # Normal logs go to schedule.log_file via a rotating handler in the CLI;
    # launchd's own stdout/stderr capture only receives crash output.
    log_file = str((workdir / "data" / "launchd.log").resolve())
    path_dirs = [str(Path(python).parent), "/opt/homebrew/bin", "/usr/local/bin",
                 "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return {
        "Label": schedule_cfg["label"],
        "ProgramArguments": [
            python, "-m", "scribe", "run", "--scheduled", "--config", str(config_path),
        ],
        "WorkingDirectory": str(workdir),
        "StartCalendarInterval": intervals,
        "RunAtLoad": bool(schedule_cfg.get("run_at_login", True)),
        # Stay out of your way: macOS gives this job the lowest CPU/disk priority.
        "LowPriorityIO": True,
        "Nice": 10,
        "StandardOutPath": log_file,
        "StandardErrorPath": log_file,
        "EnvironmentVariables": {
            "PATH": ":".join(dict.fromkeys(path_dirs)),
            "PYTHONUNBUFFERED": "1",
        },
        "ProcessType": "Background",
    }


def _plist_path(label: str) -> Path:
    return _LAUNCH_AGENTS_DIR / f"{label}.plist"


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def install(schedule_cfg: dict, config_path: Path) -> str:
    """Install (or replace) the daily job.  Returns a human-readable report."""
    if sys.platform != "darwin":
        return _cron_instructions(schedule_cfg, config_path)

    label = schedule_cfg["label"]
    plist = build_plist(schedule_cfg, config_path)
    Path(plist["StandardOutPath"]).parent.mkdir(parents=True, exist_ok=True)
    _LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    path = _plist_path(label)

    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{label}")  # ignore "not loaded"
    with path.open("wb") as fh:
        plistlib.dump(plist, fh)
    result = _launchctl("bootstrap", domain, str(path))
    if result.returncode != 0:
        raise RuntimeError(
            f"launchctl bootstrap failed ({result.returncode}): {result.stderr.strip()}"
        )

    evening = (f"\n  Evening notice: {schedule_cfg['evening_notice']}–{schedule_cfg.get('evening_until')}"
               if schedule_cfg.get("evening_notice") else "")
    return (
        f"Installed {path}\n"
        f"  Runs {describe_schedule(schedule_cfg)}. If the Mac is asleep, it asks when you open it."
        f"{evening}\n"
        f"  Config: {config_path.resolve()}\n"
        f"  Log:    {schedule_cfg.get('log_file', 'data/scribe.log')} "
        f"(crash output: {plist['StandardOutPath']})\n"
        "At most one digest per day; nothing on other days."
    )


def uninstall(label: str) -> str:
    if sys.platform != "darwin":
        return "Remove the scribe line from your crontab (crontab -e)."
    _launchctl("bootout", f"gui/{os.getuid()}/{label}")
    path = _plist_path(label)
    if path.exists():
        path.unlink()
        return f"Removed {path}"
    return f"No scheduled job found ({path} does not exist)."


def status(label: str) -> str:
    if sys.platform != "darwin":
        return "On this platform check `crontab -l` for the scribe line."
    path = _plist_path(label)
    if not path.exists():
        return "Not installed. Run: scribe schedule install"
    result = _launchctl("print", f"gui/{os.getuid()}/{label}")
    loaded = result.returncode == 0
    with path.open("rb") as fh:
        plist = plistlib.load(fh)
    names = {v: k.capitalize() for k, v in _LAUNCHD_WEEKDAY.items()}
    entries = plist.get("StartCalendarInterval", [])
    clock = sorted({(i["Hour"], i["Minute"]) for i in entries})
    wdays = sorted({i["Weekday"] for i in entries if "Weekday" in i}, key=lambda d: (d - 1) % 7)
    times = ", ".join(f"{h:02d}:{m:02d}" for h, m in clock) + (
        " on " + ", ".join(names[d] for d in wdays) if wdays else " every day"
    )
    last_exit = next(
        (line.split("=", 1)[1].strip() for line in result.stdout.splitlines()
         if "last exit code" in line), "n/a",
    )
    return (
        f"Job:       {label} ({'loaded' if loaded else 'NOT loaded'})\n"
        f"Plist:     {path}\n"
        f"Triggers:  {times}{' + at login' if plist.get('RunAtLoad') else ''}\n"
        f"Command:   {' '.join(plist.get('ProgramArguments', []))}\n"
        f"Log:       {plist.get('StandardOutPath')}\n"
        f"Last exit: {last_exit}"
    )


def _cron_instructions(schedule_cfg: dict, config_path: Path) -> str:
    days = schedule_cfg.get("days") or list(_PY_WEEKDAY)
    dow = "*" if len(days) == 7 else ",".join(str(_LAUNCHD_WEEKDAY[d]) for d in days)
    workdir = project_root(config_path)
    log = workdir / schedule_cfg.get("log_file", "data/scribe.log")
    q = shlex.quote
    cmd = (f"cd {q(str(workdir))} && {q(sys.executable)} -m scribe run --scheduled "
           f"--config {q(str(config_path.resolve()))} >> {q(str(log))} 2>&1")
    lines = [f"{m} {h} * * {dow} {cmd}" for h, m in sorted(set(trigger_times(schedule_cfg)) | set(evening_times(schedule_cfg)))]
    if schedule_cfg.get("run_at_login", True):
        lines.append(f"@reboot sleep 60 && {cmd}")
    return "Add these lines with `crontab -e`:\n\n" + "\n".join(lines)
