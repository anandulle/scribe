"""
prepare_config.py — turn the SCRIBE_CONFIG secret into ds/config.yaml for the Kaggle run.

    SCRIBE_CONFIG=<yaml text> [SMOKE=true] python deploy/prepare_config.py [out_path]

Always forces the Kaggle-safe settings (local Ollama, "markdown" delivery: Kaggle must never
try to send email). With SMOKE=true it also shrinks the run so a first test costs minutes of
GPU time instead of hours: one topic, a tiny model, one paper.
"""

import os
import sys
from pathlib import Path

import yaml


def build(raw: str, smoke: bool) -> dict:
    cfg = yaml.safe_load(raw)
    if not isinstance(cfg, dict) or not cfg.get("topics"):
        raise SystemExit("ERROR: SCRIBE_CONFIG is empty or has no 'topics'.")
    cfg["delivery_method"] = ["markdown"]
    llm = dict(cfg.get("llm") or {})
    llm["provider"] = "ollama"
    llm.pop("base_url", None)
    llm.setdefault("model", "qwen3:30b")
    cfg["llm"] = llm
    if smoke:
        llm["model"] = "qwen3:0.6b"
        cfg["topics"] = cfg["topics"][:1]
        cfg["ranking"] = {**(cfg.get("ranking") or {}), "top_n": 1, "candidates": 5}
        cfg["auto_queries"] = {**(cfg.get("auto_queries") or {}), "count": 2}
    return cfg


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "ds/config.yaml")
    cfg = build(os.environ.get("SCRIBE_CONFIG", ""), os.environ.get("SMOKE", "") == "true")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"wrote {out} (model={cfg['llm']['model']}, topics={len(cfg['topics'])})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
