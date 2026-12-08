"""Allow ``python -m scribe ...`` (used by the scheduled launchd job)."""

from scribe.cli import main as cli

if __name__ == "__main__":
    cli()
