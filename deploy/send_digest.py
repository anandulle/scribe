"""
send_digest.py — email the digest that the Kaggle run produced (runs in GitHub Actions).

    python deploy/send_digest.py out/

Reads out/result.json and out/email.json (written by run_capture.py: the exact subject,
plain text, HTML and .zip that Scribe builds on a laptop) and sends it through Scribe's own
SMTP code. Needs these environment variables (GitHub Secrets):
    SMTP_PASSWORD       Gmail app password
    SCRIBE_EMAIL_TO     where the digest goes (comma-separated for several)
    SCRIBE_EMAIL_FROM   the Gmail address that sends it

Exit codes: 0 = sent, or nothing to send (no new papers) · 1 = failed (state must NOT be saved).
"""

import json
import os
import sys
from pathlib import Path

from scribe.delivery.deliver import DeliveryError, send_smtp


def main(out: Path) -> int:
    result_file = out / "result.json"
    if not result_file.is_file():
        print("ERROR: no result.json — the Kaggle run did not finish.", file=sys.stderr)
        return 1
    result = json.loads(result_file.read_text(encoding="utf-8"))
    expected = os.environ.get("TOKEN", "")
    if expected and os.environ.get("RESEND") != "true" and result.get("token") != expected:
        print("ERROR: the Kaggle output is from an earlier run, not this one (Kaggle did not run this job).",
              file=sys.stderr)
        return 1
    if result.get("status") != "ok":
        print(f"ERROR: Kaggle run failed (exit {result.get('exit_code')}).", file=sys.stderr)
        return 1

    email_file = out / "email.json"
    if not email_file.is_file():
        print("No email captured: no new papers today — nothing to send.")
        return 0
    mail = json.loads(email_file.read_text(encoding="utf-8"))
    zip_file = out / mail["zip"] if mail.get("zip") else None

    sender = os.environ.get("SCRIBE_EMAIL_FROM", "").strip()
    recipient = os.environ.get("SCRIBE_EMAIL_TO", "").strip()
    # Names the problem without showing the values (GitHub masks secrets, but say nothing anyway).
    print(f"From: {'set' if sender else 'EMPTY'}, looks like an address: {'@' in sender}; "
          f"to: {len([r for r in recipient.split(',') if r.strip()])} address(es); "
          f"app password: {len((os.environ.get('SMTP_PASSWORD') or '').replace(' ', '').strip())} characters "
          f"(Gmail app passwords have 16)")
    attachments = [zip_file] if zip_file and zip_file.is_file() else None
    errors = []
    # Gmail on 465 (SSL) first, then 587 (STARTTLS): cloud runners sometimes get one dropped.
    for port, use_ssl in ((465, True), (587, False)):
        cfg = {"smtp_host": "smtp.gmail.com", "smtp_port": port, "ssl": use_ssl, "starttls": True,
               "sender": sender, "recipient": recipient, "sender_name": "Reader's Digest"}
        try:
            send_smtp(cfg, mail["subject"], mail["text"], mail.get("html"), attachments)
        except DeliveryError as exc:
            errors.append(str(exc))
            print(f"Attempt on port {port} failed: {exc}", file=sys.stderr)
            if "login failed" in str(exc):          # a wrong password is wrong on every port
                break
            continue
        print(f"Sent: {mail['subject']}")
        return 0
    print("ERROR: " + " | ".join(errors), file=sys.stderr)
    if any("while logging in" in e for e in errors):
        # Gmail answers a wrong app password by dropping the connection, not with "535 bad password".
        print("Gmail refused the login. Make a new app password (myaccount.google.com/apppasswords) "
              "while signed in to the SAME Gmail as SCRIBE_EMAIL_FROM, save it as SMTP_PASSWORD, "
              "and re-run with resend_last ticked (no GPU).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "out")))
