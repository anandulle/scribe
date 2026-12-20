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
    if result.get("status") != "ok":
        print(f"ERROR: Kaggle run failed (exit {result.get('exit_code')}).", file=sys.stderr)
        return 1

    email_file = out / "email.json"
    if not email_file.is_file():
        print("No email captured: no new papers today — nothing to send.")
        return 0
    mail = json.loads(email_file.read_text(encoding="utf-8"))
    zip_file = out / mail["zip"] if mail.get("zip") else None

    cfg = {"smtp_host": "smtp.gmail.com", "smtp_port": 465, "ssl": True,
           "sender": os.environ.get("SCRIBE_EMAIL_FROM", ""),
           "recipient": os.environ.get("SCRIBE_EMAIL_TO", ""),
           "sender_name": "Reader's Digest"}
    try:
        send_smtp(cfg, mail["subject"], mail["text"], mail.get("html"),
                  [zip_file] if zip_file and zip_file.is_file() else None)
    except DeliveryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Sent: {mail['subject']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "out")))
