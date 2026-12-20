"""
run_capture.py — run the normal `scribe run`, but capture the email instead of sending it.

Used on Kaggle (see kaggle_run.py). Scribe builds the email exactly as it does on a laptop
(subject, plain text, HTML card layout, .zip); here we only intercept the final "send" and
write it to $SCRIBE_OUT/email.json, so GitHub Actions can send the identical message.

    SCRIBE_OUT=/some/dir python run_capture.py        (run from the folder holding configs/)
"""

import json
import os
import shutil
import sys
from pathlib import Path

import scribe.pipeline as pipeline

OUT = Path(os.environ.get("SCRIBE_OUT", "out"))


def capture(config, subject, text, html=None, zip_path=None, files=None):
    """Stands in for scribe.delivery.deliver.deliver: save the message instead of sending."""
    OUT.mkdir(parents=True, exist_ok=True)
    zip_name = None
    if zip_path and Path(zip_path).is_file():
        zip_name = Path(zip_path).name
        shutil.copy(zip_path, OUT / zip_name)
    (OUT / "email.json").write_text(
        json.dumps({"subject": subject, "text": text, "html": html, "zip": zip_name},
                   ensure_ascii=False), encoding="utf-8")
    return "captured"


if __name__ == "__main__":
    pipeline.deliver = capture
    from scribe.cli import main

    sys.argv = ["scribe", "run"]
    main()
