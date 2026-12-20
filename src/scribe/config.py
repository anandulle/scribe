"""
config.py — Load configs/config.yaml and fill in defaults for every section.

Secrets and personal details never live here: the Gmail app password, the
email addresses and optional API keys are read from .env (environment
variables) only.
"""

import logging
import os
import re
import sys
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Searched in order; configs/ is the standard location, a root config.yaml
# is still accepted for older checkouts.
_CONFIG_CANDIDATES = ("configs/config.yaml", "config.yaml", "configs/config.example.yaml")


def load_config(config_path: str | None = None) -> dict:
    """Load and return the YAML config as a dict.

    If *config_path* is given, that file is used exclusively.
    Otherwise the function tries ``configs/config.yaml``, ``config.yaml`` and
    ``configs/config.example.yaml`` in the current working directory, in that order.

    Raises
    ------
    SystemExit
        If the file cannot be found or parsed.  Callers should not catch this —
        it is meant to terminate the process with a user-readable message.
    """
    candidates: list[str]
    if config_path is not None:
        candidates = [config_path]
    else:
        candidates = list(_CONFIG_CANDIDATES)

    for path in candidates:
        p = Path(path)
        if p.exists():
            try:
                with p.open(encoding="utf-8") as fh:
                    config = yaml.safe_load(fh)
                if not isinstance(config, dict):
                    print(
                        f"ERROR: {path} did not parse to a mapping — "
                        "check that the file is valid YAML.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                logger.info("Loaded config from %s", p.resolve())
                return _apply_email_env(config)
            except yaml.YAMLError as exc:
                print(f"ERROR: Failed to parse {path}: {exc}", file=sys.stderr)
                sys.exit(1)

    tried = ", ".join(candidates)
    print(
        f"ERROR: No config file found. Tried: {tried}\n"
        "Copy configs/config.example.yaml to configs/config.yaml and edit it.",
        file=sys.stderr,
    )
    sys.exit(1)


# Email addresses come from .env so they never sit in a config file.
_EMAIL_ENV = {"recipient": "SCRIBE_EMAIL_TO", "sender": "SCRIBE_EMAIL_FROM"}


def _apply_email_env(config: dict) -> dict:
    """Fill email_config.recipient/sender from SCRIBE_EMAIL_TO/SCRIBE_EMAIL_FROM.

    SCRIBE_EMAIL_TO may hold several addresses separated by commas.  A set
    environment variable wins over anything written in the config file.
    """
    email = dict(config.get("email_config") or {})
    for key, env_name in _EMAIL_ENV.items():
        value = os.environ.get(env_name, "").strip()
        if not value:
            continue
        if key == "recipient":
            addresses = [a.strip() for a in value.split(",") if a.strip()]
            email[key] = addresses[0] if len(addresses) == 1 else addresses
        else:
            email[key] = value
    if email:
        config["email_config"] = email
    return config


_DEFAULT_DB_PATH = "data/scribe.db"


def _slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s-]+", "_", text)
    if len(text) > 60:      # a research question makes a long name: keep file names short but distinct
        import hashlib
        text = text[:50].rstrip("_") + "_" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return text


def resolve_db_path(config: dict) -> str:
    """Return the resolved SQLite database path for this config.

    Resolution order (first match wins):
    1. ``db_path`` key present → use as-is.
    2. ``db_dir`` key present → construct ``<db_dir>/scribe_<slug>.db``
       where ``<slug>`` is derived from the ``topic`` key.
    3. Neither → fall back to ``data/scribe.db``.

    Raises
    ------
    ValueError
        If ``db_dir`` is set but ``topic`` is absent or empty.
    """
    if "db_path" in config:
        return str(config["db_path"])

    if "db_dir" in config:
        topic: str = config.get("topic", "").strip()
        if not topic:
            raise ValueError(
                "'db_dir' requires 'topic' to be set so the filename can be derived."
            )
        return str(Path(config["db_dir"]) / f"scribe_{_slugify(topic)}.db")

    return _DEFAULT_DB_PATH


# ---------------------------------------------------------------------------
# Search sources
# ---------------------------------------------------------------------------

_VALID_SOURCE_NAMES = ("arxiv", "openalex", "pubmed", "europepmc", "rss")


def get_search_providers(config: dict) -> list[str]:
    """Sources to search, in order: one name or a list (default: all four literature sources)."""
    raw = config.get("search_provider") or ["pubmed", "europepmc", "openalex", "arxiv"]
    names = list(dict.fromkeys([raw] if isinstance(raw, str) else raw))
    for name in names:
        if name not in _VALID_SOURCE_NAMES:
            raise ValueError(f"Invalid search_provider {name!r}. Use any of: {list(_VALID_SOURCE_NAMES)}.")
    return names


# ---------------------------------------------------------------------------
# Recency, arXiv, extraction
# ---------------------------------------------------------------------------

_RECENCY_DEFAULTS: dict = {
    # Only keep items published within this many days (0 / null = no limit).
    "max_age_days": 3,
    # Drop results whose publish date is unknown (search engines already
    # apply the date filter server-side, so keeping them is usually fine).
    "drop_undated": False,
}

_ARXIV_DEFAULTS: dict = {
    "categories": [],          # e.g. ["cs.LG", "cs.CV"]; empty = all of arXiv
    "max_results": 20,         # per query
    "base_url": "https://export.arxiv.org/api/query",
    "request_delay_seconds": 3.0,  # arXiv API etiquette: >= 3s between calls
}

_EXTRACTION_DEFAULTS: dict = {
    "timeout_seconds": 10,
    "max_workers": 5,
    "user_agent": "Mozilla/5.0 (compatible; scribe-bot/0.2)",
}


_PUBMED_DEFAULTS: dict = {"max_results": 20}
_EUROPEPMC_DEFAULTS: dict = {"max_results": 20, "include_preprints": True}

# The AI turns each broad topic into specific searches (cached, refreshed weekly).
_AUTO_QUERY_DEFAULTS: dict = {
    "enabled": True,
    "count": 6,                 # searches written per topic (the topic itself is always searched)
    "refresh_days": 7,          # write new ones after this many days (0 = every run)
}


def get_auto_query_config(config: dict) -> dict:
    return _merged(config, "auto_queries", _AUTO_QUERY_DEFAULTS)


_OPENALEX_DEFAULTS: dict = {
    "max_results": 20,          # works per query
    "base_url": "https://api.openalex.org/works",
    "mailto": "",               # optional: OpenAlex "polite pool" contact address
}

_RSS_DEFAULTS: dict = {
    "feeds": [],                # list of RSS/Atom URLs (blogs, journals, HF papers …)
    "max_items_per_feed": 30,
}

_LLM_DEFAULTS: dict = {
    # "ollama" (local, default) | "openai" (any OpenAI-compatible API:
    # OpenAI, OpenRouter, Groq, LM Studio …) | "anthropic"
    "provider": "ollama",
    "model": "",                # empty = qwen3:8b for ollama, else the provider default
    "base_url": "",             # empty = provider default
    "api_key_env": "",          # env var holding the key, e.g. OPENAI_API_KEY
    "timeout_seconds": 120,     # per LLM call — a stuck call can't hang the run
    "max_output_tokens": 800,   # cap on generated text per call
    "context_chars": 12000,     # article text is cut to this many characters
    "num_ctx": 8192,            # Ollama context window (tokens)
    "think": None,              # reasoning models (deepseek-r1, qwen3): false = no long
                                # hidden reasoning, answer directly. None = model default
    "unload_after_run": True,   # Ollama: unload the model as soon as a run ends
    "keep_alive": None,         # Ollama: free the model's memory this long after the
                                # last call, e.g. "2m". None = Ollama default (5m)
}

_DIGEST_DEFAULTS: dict = {
    "folder": "digests",        # digests/YYYY/MM/daily-digest-YYYY-MM-DD/
    "attach": True,             # attach the day's folder (.zip) to the email
}

_MAINTENANCE_DEFAULTS: dict = {
    "log_max_mb": 5,                # rotate data/scribe.log at this size
    "log_backups": 3,
}


def _merged(config: dict, key: str, defaults: dict) -> dict:
    return {**defaults, **(config.get(key) or {})}


def get_recency_config(config: dict) -> dict:
    return _merged(config, "recency", _RECENCY_DEFAULTS)


def get_arxiv_config(config: dict) -> dict:
    return _merged(config, "arxiv", _ARXIV_DEFAULTS)


def get_llm_config(config: dict) -> dict:
    cfg = _merged(config, "llm", _LLM_DEFAULTS)
    if cfg["provider"] == "ollama":
        cfg["model"] = cfg["model"] or "qwen3:8b"
        cfg["base_url"] = cfg["base_url"] or "http://localhost:11434"
    return cfg


_RANKING_DEFAULTS: dict = {
    "top_n": 3,                 # papers per topic that get a full summary
    "candidates": 20,           # best topic matches checked for impact + rated by the AI
    "enrich": True,             # look up journal impact / group h-index on OpenAlex
    "weights": {"relevance": 0.35, "importance": 0.15, "venue": 0.2,
                "group": 0.15, "citations": 0.15},
}


# "Field profile": learn the field's best-known papers, journals and authors, then use them to find
# and rank new papers (sources/field_profile.py).  Off unless switched on, so old configs behave as before.
_PROFILE_DEFAULTS: dict = {
    "enabled": False,
    "landmarks": 20,            # best-known papers kept per field
    "since_years": 15,          # look back this far for landmark papers
    "refresh_days": 30,         # relearn the field this often
    "use_ai_landmarks": True,   # also let the AI name landmark papers (each is checked on OpenAlex)
    "my_papers": [],            # your own key publications: DOIs, links or titles (a minority of the landmarks)
    "max_my_share": 0.3,        # your papers fill at most this share of the landmarks
    "channel_results": 30,      # recent papers fetched per channel (cites a landmark / key author)
    "weight": 0.2,              # weight of "field fit" in the ranking when ranking.weights has no `field`
}


def get_profile_config(config: dict) -> dict:
    cfg = _merged(config, "profile", _PROFILE_DEFAULTS)
    mine = cfg.get("my_papers") or []
    cfg["my_papers"] = [mine] if isinstance(mine, str) else [str(s).strip() for s in mine if str(s).strip()]
    return cfg


def get_ranking_config(config: dict) -> dict:
    """How many papers per topic are summarized, and how they are chosen."""
    raw = dict(config.get("ranking") or {})
    if "shortlist" in raw and "candidates" not in raw:   # older name
        raw["candidates"] = raw.pop("shortlist")
    cfg = {**_RANKING_DEFAULTS, **{k: v for k, v in raw.items() if v is not None}}
    if raw.get("weights"):
        cfg["weights"] = {k: float(v) for k, v in raw["weights"].items()}
    else:
        cfg["weights"] = dict(_RANKING_DEFAULTS["weights"])
    cfg["top_n"] = max(0, int(cfg["top_n"]))
    cfg["candidates"] = max(0, int(cfg["candidates"]))
    if cfg["candidates"] and cfg["top_n"] and cfg["candidates"] < cfg["top_n"]:
        cfg["candidates"] = cfg["top_n"]
    return cfg


def get_digest_config(config: dict) -> dict:
    return _merged(config, "digest", _DIGEST_DEFAULTS)


def get_maintenance_config(config: dict) -> dict:
    return _merged(config, "maintenance", _MAINTENANCE_DEFAULTS)


def get_source_options(config: dict) -> dict:
    """Per-source settings, keyed by source name, for ``sources.search.search``."""
    return {
        "arxiv": get_arxiv_config(config),
        "openalex": _merged(config, "openalex", _OPENALEX_DEFAULTS),
        "pubmed": _merged(config, "pubmed", _PUBMED_DEFAULTS),
        "europepmc": _merged(config, "europepmc", _EUROPEPMC_DEFAULTS),
        "rss": _merged(config, "rss", _RSS_DEFAULTS),
    }


def get_extraction_config(config: dict) -> dict:
    return _merged(config, "extraction", _EXTRACTION_DEFAULTS)


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

_ALL_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_SCHEDULE_DEFAULTS: dict = {
    "enabled": True,
    "days": ["mon", "tue", "wed", "thu", "fri"],  # no runs or popups on other days
    # Morning window: when the Mac is open in this window Scribe asks to run.
    "time": "10:00",
    "until": "11:00",
    "check_every_minutes": 15,     # how often it checks (and re-asks) inside the window
    "ask_permission": True,        # show a popup and run only after you click Start
    "ask_timeout_minutes": 5,      # unanswered popup closes itself; asked again next check
    # Evening notice: "Scribe is done for today" popup. "" turns it off.
    "evening_notice": "17:00",
    "evening_until": "18:00",
    "run_at_login": True,          # also check right after login (never outside the windows)
    "network_wait_seconds": 180,   # after you click Start, wait this long for Wi-Fi + Ollama
    "label": "com.scribe.daily",   # launchd job label
}


def get_schedule_config(config: dict) -> dict:
    cfg = _merged(config, "schedule", _SCHEDULE_DEFAULTS)
    start = parse_schedule_time(str(cfg["time"]))
    if cfg.get("until"):
        if parse_schedule_time(str(cfg["until"])) <= start:
            raise ValueError(
                f"schedule.until ({cfg['until']}) must be later than schedule.time ({cfg['time']})"
            )
    if cfg.get("evening_notice"):
        ev = parse_schedule_time(str(cfg["evening_notice"]))
        ev_end = parse_schedule_time(str(cfg.get("evening_until") or "23:59"))
        if ev_end <= ev:
            raise ValueError("schedule.evening_until must be later than schedule.evening_notice")
    days = cfg.get("days") or list(_ALL_DAYS)
    if isinstance(days, str):
        days = [d.strip() for d in days.split(",")]
    days = [str(d).strip().lower()[:3] for d in days]
    if not days or any(d not in _ALL_DAYS for d in days):
        raise ValueError(f"schedule.days must be names like mon, tue … sun; got {cfg.get('days')!r}")
    cfg["days"] = [d for d in _ALL_DAYS if d in days]  # canonical order, no duplicates
    if int(cfg.get("check_every_minutes") or 0) < 1:
        raise ValueError("schedule.check_every_minutes must be at least 1")
    return cfg


def parse_schedule_time(value: str) -> tuple[int, int]:
    """Parse ``"HH:MM"`` into ``(hour, minute)``; raise ValueError if malformed."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", value)
    if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
        raise ValueError(f"schedule.time must be 'HH:MM' (24h), got {value!r}")
    return int(m.group(1)), int(m.group(2))


# ---------------------------------------------------------------------------
# Multiple topics
# ---------------------------------------------------------------------------

def expand_topics(config: dict) -> list[dict]:
    """Return one fully-merged config dict per topic.

    A config may define a single ``topic`` or a ``topics`` list.
    Each ``topics`` entry is either a string (just the topic) or a mapping
    whose keys override the top-level settings for that topic, e.g.::

        topics:
          - topic: "contrastive learning"
          - topic: "protein folding"
            search_queries: ["AlphaFold new paper"]
            email_config: {recipient: "lab@example.com"}

    Nested mappings (``email_config``, ``recency`` …) are merged one level deep
    so an entry only needs to list what differs.  An entry without its own
    ``search_queries`` searches for its topic name.  Unless an entry sets its own
    ``db_path``, each topic gets its own database (``<db_dir>/scribe_<slug>.db``)
    so seen-article history is never shared between topics.
    """
    entries = config.get("topics")
    if not entries:
        return [config]

    base = {k: v for k, v in config.items() if k != "topics"}
    out: list[dict] = []
    for entry in entries:
        if isinstance(entry, str):
            entry = {"topic": entry}
        if not isinstance(entry, dict) or not str(entry.get("topic", "")).strip():
            raise ValueError("Every entry in 'topics' needs a non-empty 'topic'.")
        merged = dict(base)
        for key, value in entry.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                merged[key] = {**base[key], **value}
            else:
                merged[key] = value
        if "search_queries" not in entry:
            # Don't inherit another topic's searches: search for the topic itself.
            merged["search_queries"] = [str(entry["topic"]).strip()]
        if "db_path" not in entry:
            merged.pop("db_path", None)
            if not merged.get("db_dir"):
                merged["db_dir"] = str(Path(base.get("db_path", _DEFAULT_DB_PATH)).parent)
        out.append(merged)
    return out


def topic_slug(topic: str) -> str:
    return _slugify(topic) or "topic"


def project_root(config_path: str | Path) -> Path:
    """Directory that relative paths in the config (``data/…``) are relative to.

    For ``<root>/configs/config.yaml`` that is ``<root>``; for a config file
    anywhere else it is the file's own directory.
    """
    parent = Path(config_path).resolve().parent
    return parent.parent if parent.name == "configs" else parent
