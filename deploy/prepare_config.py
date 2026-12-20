"""
prepare_config.py — turn the SCRIBE_CONFIG secret into ds/config.yaml for the Kaggle run.

    SCRIBE_CONFIG=<yaml text> [SMOKE=true] python deploy/prepare_config.py [out_path]

Always forces "markdown" delivery (Kaggle must never try to send email). The model section is set on
Kaggle itself, to whichever vLLM model actually started (see kaggle_run.runtime_config). With
SMOKE=true the run is shrunk so a first test is short: one topic, one summarized paper.
"""

import os
import sys
from pathlib import Path

import yaml


def build(raw: str, smoke: bool) -> dict:
    try:
        cfg = yaml.safe_load(raw)
    except yaml.YAMLError as exc:            # never echo the text: this log is public, the topics are private
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise SystemExit(f"ERROR: SCRIBE_CONFIG is not valid YAML{where}.") from None
    if not isinstance(cfg, dict) or not cfg.get("topics"):
        raise SystemExit("ERROR: SCRIBE_CONFIG is empty or has no 'topics'.")
    cfg["delivery_method"] = ["markdown"]
    if smoke:
        cfg["topics"] = cfg["topics"][:1]
        cfg["ranking"] = {**(cfg.get("ranking") or {}), "top_n": 1, "candidates": 5}
        cfg["auto_queries"] = {**(cfg.get("auto_queries") or {}), "count": 2}
    return cfg


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "ds/config.yaml")
    cfg = build(os.environ.get("SCRIBE_CONFIG", ""), os.environ.get("SMOKE", "") == "true")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"wrote {out} (topics={len(cfg['topics'])}, top_n={(cfg.get('ranking') or {}).get('top_n')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
