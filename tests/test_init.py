"""`scribe init`: a pip-installed Scribe can create its own starter files."""

import argparse
from pathlib import Path

from scribe import cli

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "src" / "scribe" / "templates"


def test_packaged_templates_match_the_repo_copies():
    """The package ships copies of the repo templates; they must never drift apart."""
    assert (TEMPLATES / "config.example.yaml").read_text(encoding="utf-8") == \
        (ROOT / "configs" / "config.example.yaml").read_text(encoding="utf-8")
    assert (TEMPLATES / "env.example").read_text(encoding="utf-8") == \
        (ROOT / ".env.example").read_text(encoding="utf-8")


def test_init_creates_both_files_and_never_overwrites(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cli._cmd_init(argparse.Namespace(config=None))
    config, env = tmp_path / "configs" / "config.yaml", tmp_path / ".env"
    assert "topics:" in config.read_text(encoding="utf-8")
    assert "SMTP_PASSWORD" in env.read_text(encoding="utf-8")

    config.write_text("topics: [mine]", encoding="utf-8")
    env.write_text("SMTP_PASSWORD=mine", encoding="utf-8")
    cli._cmd_init(argparse.Namespace(config=None))
    assert config.read_text(encoding="utf-8") == "topics: [mine]"
    assert env.read_text(encoding="utf-8") == "SMTP_PASSWORD=mine"
    assert "left unchanged" in capsys.readouterr().out


def test_init_is_a_command():
    args = cli._build_parser().parse_args(["init"])
    assert args.func is cli._cmd_init
