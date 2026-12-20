"""
cli.py — the `scribe` command.

    scribe init                 create configs/config.yaml and .env in this folder
    scribe run                  run every topic now (folder + email)
    scribe run --dry-run        show what would be sent; nothing saved or sent
    scribe run --scheduled      what the weekday-morning job runs (popup first)
    scribe schedule install|uninstall|status
    scribe doctor               check config, AI model, email, schedule, data folder
    scribe test-email           send a short test email
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

from scribe.config import (
    _CONFIG_CANDIDATES,
    expand_topics,
    get_llm_config,
    get_maintenance_config,
    get_schedule_config,
    get_search_providers,
    load_config,
    resolve_db_path,
)
from scribe.delivery.deliver import DeliveryError, deliver, delivery_methods
from scribe.pipeline import run_all
from scribe.processing.llm import check_llm

logger = logging.getLogger(__name__)


def _config_file(config_path: str | None) -> Path:
    if config_path:
        return Path(config_path)
    for candidate in _CONFIG_CANDIDATES:
        if Path(candidate).exists():
            return Path(candidate)
    sys.exit("ERROR: no config found — run `scribe init` here (or copy configs/config.example.yaml "
             "to configs/config.yaml).")


def _cmd_run(args: argparse.Namespace) -> None:
    code = run_all(config_path=args.config, dry_run=args.dry_run, scheduled=args.scheduled,
                   only_topic=args.topic)
    if code:
        sys.exit(code)


def _cmd_schedule(args: argparse.Namespace) -> None:
    from scribe import scheduler

    config_file = _config_file(args.config)
    try:
        sched = get_schedule_config(load_config(str(config_file)))
    except ValueError as exc:
        sys.exit(f"ERROR: {exc}")
    if args.action == "install":
        if config_file.name == "config.example.yaml":
            sys.exit("ERROR: create configs/config.yaml (copy the example) before scheduling.")
        try:
            print(scheduler.install(sched, config_file))
        except RuntimeError as exc:
            sys.exit(f"ERROR: {exc}")
    elif args.action == "uninstall":
        print(scheduler.uninstall(sched["label"]))
    else:
        print(scheduler.status(sched["label"]))


def _doctor_checks(config_path: str | None) -> list[tuple[bool, str]]:
    """Every health check as (ok, message)."""
    results: list[tuple[bool, str]] = []

    def add(ok: object, msg: str) -> None:
        results.append((bool(ok), msg))

    try:
        config = load_config(config_path)
        topic_cfgs = expand_topics(config)
        add(True, "config loads; topics: " + ", ".join(c.get("topic", "?") for c in topic_cfgs))
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        add(False, f"config failed to load: {exc}")
        return results

    try:
        check_llm(get_llm_config(config))
        add(True, f"AI model {get_llm_config(config).get('model')} ready")
    except Exception as exc:  # noqa: BLE001
        add(False, f"AI model check failed: {exc}")

    try:
        add(True, "sources: " + ", ".join(get_search_providers(config)) + " (no API keys needed)")
    except ValueError as exc:
        add(False, f"search_provider: {exc}")

    try:
        methods = delivery_methods(config)
    except ValueError as exc:
        add(False, str(exc))
        methods = []
    email = config.get("email_config") or {}
    if methods:
        add(email.get("recipient"), f"email goes to {email.get('recipient')}" if email.get("recipient")
            else "no recipient: set SCRIBE_EMAIL_TO in .env")
    if "email" in methods:
        missing = [k for k in ("smtp_host", "smtp_port") if not email.get(k)]
        add(not missing, "SMTP settings complete" if not missing else f"email_config is missing: {missing}")
        add(email.get("sender"), f"sending from {email.get('sender')}" if email.get("sender")
            else "no sender: set SCRIBE_EMAIL_FROM in .env")
        add(os.environ.get("SMTP_PASSWORD"),
            "Gmail app password " + ("set in .env" if os.environ.get("SMTP_PASSWORD") else "is NOT set"))
        env_file = Path(find_dotenv(usecwd=True) or ".env")
        # Windows has no Unix permission bits (every file reports 0o666) and no chmod: files in
        # your user folder are already private to your account there.
        if env_file.exists() and os.name != "nt":
            private = (env_file.stat().st_mode & 0o077) == 0
            add(private, f"{env_file.name} readable only by you" if private
                else f"{env_file} can be read by other users — run: chmod 600 {env_file}")

    if sys.platform == "darwin":
        from scribe import scheduler

        try:
            text = scheduler.status(get_schedule_config(config)["label"])
            ok = not text.startswith("Not installed") and "NOT loaded" not in text
            add(ok, "weekday-morning job installed and loaded" if ok else "schedule: " + text.splitlines()[0])
        except Exception as exc:  # noqa: BLE001
            add(False, f"schedule check failed: {exc}")

    try:
        data_dir = Path(resolve_db_path(topic_cfgs[0])).parent
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add(True, f"data folder writable: {data_dir}")
    except OSError as exc:
        add(False, f"data folder not writable: {exc}")
    return results


def _cmd_doctor(args: argparse.Namespace) -> None:
    results = _doctor_checks(args.config)
    for ok, msg in results:
        print(("✓ " if ok else "✗ ") + msg)
    if not all(ok for ok, _ in results):
        sys.exit(1)


def _cmd_init(args: argparse.Namespace) -> None:
    """Write a starter configs/config.yaml and .env into the current folder (never overwrites)."""
    from importlib.resources import files

    templates = files("scribe") / "templates"
    targets = [(Path(args.config or "configs/config.yaml"), "config.example.yaml"), (Path(".env"), "env.example")]
    for target, template in targets:
        if target.exists():
            print(f"• {target} already exists — left unchanged")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((templates / template).read_text(encoding="utf-8"), encoding="utf-8")
        if target.name == ".env":
            try:
                target.chmod(0o600)                 # the password file: only you may read it
            except OSError:
                pass
        print(f"✓ created {target}")
    print("\nNext:\n"
          "  1. configs/config.yaml : put your topics under `topics:`\n"
          "  2. .env                : your email addresses and Gmail app password\n"
          "  3. ollama pull qwen3:8b   (the free local AI model, one time)\n"
          "  4. scribe doctor  →  scribe test-email  →  scribe run")


def _cmd_test_email(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    try:
        method = deliver(config, subject="Reader's Digest · test email",
                         text="If you can read this, Scribe's email delivery works.",
                         html="<p>If you can read this, Scribe's email delivery works.</p>")
    except (DeliveryError, ValueError) as exc:
        sys.exit(f"✗ Test email failed: {exc}")
    if not method:
        sys.exit("✗ No delivery_method is set in the config.")
    print(f"✓ Test email sent via {method}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scribe", description="Daily research digest.")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def command(name: str, func, helptext: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--config", default=None, metavar="PATH",
                       help="config file (default: configs/config.yaml)")
        p.set_defaults(func=func)
        return p

    command("init", _cmd_init, "Create configs/config.yaml and .env in this folder.")
    run = command("run", _cmd_run, "Run every topic now.")
    run.add_argument("--dry-run", action="store_true", help="show the result; save and send nothing")
    run.add_argument("--scheduled", action="store_true",
                     help="weekday-morning mode: only inside the window, after the popup")
    run.add_argument("--topic", default=None, metavar="TOPIC", help="only this topic")
    command("schedule", _cmd_schedule, "Install/remove/show the weekday-morning job.").add_argument(
        "action", choices=["install", "uninstall", "status"])
    command("doctor", _cmd_doctor, "Check that everything is set up.")
    command("test-email", _cmd_test_email, "Send a short test email.")
    return parser


def _setup_file_logging(config_path: str | None) -> None:
    """Scheduled runs also log to a rotating file (schedule.log_file)."""
    try:
        config = load_config(config_path)
        log_file = Path(get_schedule_config(config).get("log_file") or "data/scribe.log")
        maint = get_maintenance_config(config)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=int(float(maint["log_max_mb"]) * 2**20),
            backupCount=int(maint["log_backups"]), encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                                               "%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(handler)
    except Exception as exc:  # noqa: BLE001 — logging must never stop the run
        logger.warning("Could not set up file logging: %s", exc)


def main() -> None:
    # Windows writes redirected output (a pipe, a log file, Task Scheduler) in an old code page with
    # no ✓ / ✗ / →: print a stand-in character instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    # Secrets come from .env (project root under launchd); real env vars win.
    load_dotenv(find_dotenv(usecwd=True) or find_dotenv())
    args = _build_parser().parse_args()
    if getattr(args, "scheduled", False):
        _setup_file_logging(args.config)
    args.func(args)
