"""
deliver.py — Send the daily digest email.

    deliver(...)        Gmail/SMTP first; the macOS Mail app as fallback
    send_smtp(...)      SMTP over TLS; the password comes only from $SMTP_PASSWORD
    send_mail_app(...)  the Mail app (no password; sends from Mail's own account)

Which ones are used is ``delivery_method`` in the config ("email", "mail_app";
"markdown" is accepted and ignored — the day's folder is always saved).
Every failure is raised as ``DeliveryError``.
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import subprocess
import sys
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

logger = logging.getLogger(__name__)

_METHODS = ("email", "mail_app", "markdown")


class DeliveryError(Exception):
    """Sending the digest failed."""


def as_list(value: object) -> list[str]:
    """A string, comma-separated string or list → list of non-empty strings."""
    if value is None:
        return []
    items = value.split(",") if isinstance(value, str) else value
    return [str(v).strip() for v in items if str(v).strip()]


def _one_line(text: str) -> str:
    """Header values must not contain line breaks (header injection)."""
    return " ".join(str(text).split())


# ---------------------------------------------------------------------------
# SMTP (Gmail app password)
# ---------------------------------------------------------------------------

def build_message(subject: str, sender: str, recipients: list[str], text: str,
                  html: str | None = None, attachments: list | None = None,
                  sender_name: str = "") -> MIMEMultipart:
    """multipart/alternative(plain, html), wrapped in multipart/mixed when files are attached."""
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(text, "plain", "utf-8"))
    if html:
        body.attach(MIMEText(html, "html", "utf-8"))
    files = [Path(a) for a in (attachments or []) if Path(a).is_file()]
    msg = body
    if files:
        msg = MIMEMultipart("mixed")
        msg.attach(body)
        for f in files:
            part = MIMEApplication(f.read_bytes(), Name=f.name)
            part.add_header("Content-Disposition", "attachment", filename=f.name)
            msg.attach(part)
    msg["Subject"] = _one_line(subject)
    msg["From"] = formataddr((_one_line(sender_name), _one_line(sender))) if sender_name else _one_line(sender)
    msg["To"] = ", ".join(_one_line(r) for r in recipients)
    return msg


def send_smtp(email_cfg: dict, subject: str, text: str, html: str | None = None,
              attachments: list | None = None) -> None:
    missing = [k for k in ("smtp_host", "smtp_port", "sender", "recipient") if not email_cfg.get(k)]
    if missing:
        raise DeliveryError("email_config is missing: " + ", ".join(missing))
    password = (os.environ.get("SMTP_PASSWORD") or "").strip()
    if not password:
        raise DeliveryError("SMTP_PASSWORD is not set — add your Gmail app password to .env.")
    host, port = str(email_cfg["smtp_host"]), int(email_cfg["smtp_port"])
    sender, recipients = str(email_cfg["sender"]).strip(), as_list(email_cfg["recipient"])
    use_ssl = bool(email_cfg.get("ssl")) or port == 465
    if not use_ssl and not email_cfg.get("starttls", True):
        raise DeliveryError("Refusing to log in without encryption (enable ssl or starttls).")

    msg = build_message(subject, sender, recipients, text, html, attachments,
                        sender_name=str(email_cfg.get("sender_name") or ""))
    context = ssl.create_default_context()
    logger.info("Sending email via %s:%d", host, port)
    stage = "connecting"                        # named in the error: says where the server gave up
    try:
        server = (smtplib.SMTP_SSL(host, port, timeout=60, context=context) if use_ssl
                  else smtplib.SMTP(host, port, timeout=60))
        with server:
            if not use_ssl:
                stage = "starting TLS"
                server.starttls(context=context)
            stage = "logging in"
            server.login(str(email_cfg.get("username") or sender).strip(), password)
            stage = "sending"
            server.sendmail(sender, recipients, msg.as_string())
    except smtplib.SMTPAuthenticationError as exc:
        raise DeliveryError("Email login failed — check the app password in .env.") from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise DeliveryError(f"Could not send email via {host}:{port} (while {stage}): {exc}") from exc
    logger.info("Email sent to %d recipient(s)", len(recipients))


# ---------------------------------------------------------------------------
# macOS Mail app (fallback)
# ---------------------------------------------------------------------------

# Values arrive as arguments / environment, never pasted into the script source.
_MAIL_APP_SCRIPT = """
on run argv
    set theSubject to item 1 of argv
    set theBody to item 2 of argv
    set theSender to item 3 of argv
    set theFiles to system attribute "SCRIBE_ATTACH"
    set t0 to current date
    tell application "Mail"
        set msg to make new outgoing message with properties {subject:theSubject, content:theBody & return & return, visible:false}
        tell msg
            repeat with i from 4 to count of argv
                make new to recipient at end of to recipients with properties {address:(item i of argv)}
            end repeat
            if theSender is not "" then set sender to theSender
            if theFiles is not "" then
                repeat with p in paragraphs of theFiles
                    if (p as text) is not "" then
                        make new attachment with properties {file name:(POSIX file (p as text))} at after the last paragraph
                    end if
                end repeat
            end if
        end tell
        -- Mail loads attachments in the background; sending too early drops the message.
        if theFiles is not "" then delay 5
        set ok to send msg
    end tell
    if ok is false then return "not-sent"
    -- Confirm: the message must show up in some account's Sent folder.
    repeat 24 times
        delay 5
        tell application "Mail"
            try
                check for new mail
            end try
            repeat with a in accounts
                repeat with mb in (mailboxes of a whose name contains "Sent")
                    try
                        if (count of (messages of mb whose subject is theSubject and date sent ≥ t0)) > 0 then return "sent"
                    end try
                end repeat
            end repeat
        end tell
    end repeat
    return "unconfirmed"
end run
"""


def send_mail_app(email_cfg: dict, subject: str, text: str, attachments: list | None = None) -> None:
    """Send through the Mail app. Attach .md/.html files only — a .zip can hang Mail."""
    if sys.platform != "darwin":
        raise DeliveryError("The Mail app is only available on macOS.")
    recipients = as_list(email_cfg.get("recipient"))
    if not recipients:
        raise DeliveryError("email_config.recipient is not set.")
    files = [str(Path(a).resolve()) for a in (attachments or []) if Path(a).is_file()]
    args = ["osascript", "-", _one_line(subject), text, str(email_cfg.get("sender") or ""), *recipients]
    try:
        result = subprocess.run(args, input=_MAIL_APP_SCRIPT, capture_output=True, text=True,
                                timeout=180, env={**os.environ, "SCRIBE_ATTACH": "\n".join(files)})
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeliveryError(f"Could not run the Mail app: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        hint = (" — allow it in System Settings → Privacy & Security → Automation."
                if "-1743" in detail or "not allowed" in detail.lower() else "")
        raise DeliveryError(f"Mail could not send the digest: {detail}{hint}")
    status = ((result.stdout or "").strip().splitlines() or [""])[-1]
    if status != "sent":
        raise DeliveryError("Mail did not confirm sending (check Mail's Outbox)."
                            if status == "unconfirmed" else "Mail refused to send the message.")
    logger.info("Sent through the Mail app to %d recipient(s)", len(recipients))


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def delivery_methods(config: dict) -> list[str]:
    methods = as_list(config.get("delivery_method"))
    unknown = [m for m in methods if m not in _METHODS]
    if unknown:
        raise ValueError(f"Unknown delivery_method {unknown[0]!r} (use 'email' and/or 'mail_app').")
    return [m for m in methods if m != "markdown"]


def deliver(config: dict, subject: str, text: str, html: str | None = None,
            zip_path: Path | None = None, files: list | None = None) -> str | None:
    """Send the digest. Returns the method that worked ("email"/"mail_app"), None if none is set.

    Gmail gets the HTML card email plus *zip_path*; the Mail app gets the plain
    text plus the loose *files*.  When email fails and ``email_config.fallback``
    is "mail_app", the Mail app is tried before giving up.
    """
    methods = delivery_methods(config)
    email_cfg = config.get("email_config") or {}
    if methods == ["email"] and email_cfg.get("fallback") == "mail_app":
        methods.append("mail_app")
    error: DeliveryError | None = None
    for method in methods:
        try:
            if method == "email":
                send_smtp(email_cfg, subject, text, html, [zip_path] if zip_path else None)
            else:
                send_mail_app(email_cfg, subject, text, files)
            return method
        except DeliveryError as exc:
            logger.warning("%s failed: %s", method, exc)
            error = exc
    if error:
        raise error
    return None
