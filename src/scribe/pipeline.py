"""
pipeline.py — One daily run.

For every topic:   collect_topic   search → drop already-seen papers → rank all
                                   new papers → AI summary of the top few
Then for all:      save the day's folder (README, ranked lists, journals, .zip)
                   remember the new papers → send ONE email
                   (sending failed → forget them again, so nothing is lost)

run_all() is the entry point; with ``scheduled=True`` it follows the popup
rules (weekday mornings, only after you click Start).
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import date as _date
from pathlib import Path

from scribe import scheduler
from scribe.config import (
    expand_topics,
    get_auto_query_config,
    get_digest_config,
    get_extraction_config,
    get_llm_config,
    get_profile_config,
    get_ranking_config,
    get_recency_config,
    get_schedule_config,
    get_search_providers,
    get_source_options,
    load_config,
    resolve_db_path,
)
from scribe.delivery import writeup
from scribe.delivery.deliver import DeliveryError, deliver, delivery_methods
from scribe.processing.dedup import compute_embedding, filter_new_items, set_model_name
from scribe.processing.llm import check_llm, make_llm_client, release_llm
from scribe.processing.ranking import pick_top, rate_batch, shortlist
from scribe.processing.summarize import summarize_item
from scribe.sources import enrich as _enrich
from scribe.sources import extract as _extract
from scribe.sources import field_profile as _field
from scribe.sources.query_writer import get_queries
from scribe.sources.search import search
from scribe.storage.state import add_item, init_db, remove_items

logger = logging.getLogger(__name__)

# Fields from the ranking step that the summary keeps (they win over the summary's own).
_CARRY_OVER = ("relevance_score", "importance_score", "rank_score", "venue", "venue_impact",
               "senior_author", "senior_h_index", "institutions", "citations", "also_seen_at",
               "pdf_url", "code_url", "source", "published_date", "source_query", "field_signals")


@dataclass
class TopicRun:
    topic: str
    config: dict
    db_path: str
    today: str
    dry_run: bool = False
    queries: list[str] = field(default_factory=list)
    digest_items: list[dict] = field(default_factory=list)   # summarized top papers
    all_new: list[dict] = field(default_factory=list)        # every new paper, best first
    passed_over: list[dict] = field(default_factory=list)    # new, not summarized
    n_new: int = 0
    persisted_urls: list[str] = field(default_factory=list)


def paper_keys(item: dict) -> set[str]:
    """Ways to recognise the same paper found via different sources."""
    keys = set()
    doi = _enrich.doi_of(item)
    if doi:
        keys.add("doi:" + doi)
    title = re.sub(r"\W+", " ", str(item.get("title") or "").casefold()).strip()
    if len(title) > 20:
        keys.add("title:" + title)
    if item.get("url"):
        keys.add("url:" + str(item["url"]).strip().lower())
    return keys


def _content_hash(content: str | None) -> str:
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Stage 1: collect (no database writes)
# ---------------------------------------------------------------------------

def _fill_missing_text(candidates: list[dict]) -> None:
    """Fetch page text for results that arrived without any (mostly RSS)."""
    missing = [c["url"] for c in candidates if not c.get("content")]
    by_url = {r["url"]: r for r in _extract.extract_batch(missing)}
    for c in candidates:
        got = by_url.get(c["url"])
        if got and got["extraction_success"]:
            c["content"] = got["content"]
            c["title"] = c.get("title") or got["title"]


def _summarize_top(ranked: list[dict], topic: str, client, top_n: int,
                   context_chars: int) -> tuple[list[dict], set[str]]:
    """Summaries of the best *top_n*; a failed one is replaced by the next best."""
    summarized: list[dict] = []
    failed: set[str] = set()
    for item in ranked[: top_n + 3]:
        if len(summarized) >= top_n:
            break
        result = summarize_item(item, topic=topic, client=client, context_chars=context_chars)
        if result.get("summary_failed"):
            logger.warning("Summary failed for %s — trying the next paper", item.get("url"))
            failed.add(item.get("url"))
            continue
        result.update({k: item[k] for k in _CARRY_OVER if item.get(k) not in (None, "")})
        result["_content"], result["_snippet"] = item.get("content"), item.get("snippet") or ""
        summarized.append(result)
    if ranked and not summarized:
        raise RuntimeError(f"The AI could not summarize any top paper for {topic!r}.")
    return summarized, failed


def collect_topic(config: dict, dry_run: bool = False, taken: set[str] | None = None) -> TopicRun:
    """Find, rank and summarize today's new papers for one topic.

    *taken*: keys of papers already top-picked for another topic today; they
    stay in this topic's full list but are not picked again.
    """
    topic = str(config.get("topic") or "").strip()
    if not topic:
        raise ValueError("Every topic needs a name ('topic').")
    db_path = resolve_db_path(config)
    llm_cfg = get_llm_config(config)
    extraction = get_extraction_config(config)
    _extract.configure(extraction.get("timeout_seconds"), extraction.get("max_workers"),
                       extraction.get("user_agent"))
    set_model_name(config.get("embedding_model"))
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    init_db(db_path)

    check_llm(llm_cfg)
    client = make_llm_client(llm_cfg)
    run = TopicRun(topic=topic, config=config, db_path=db_path,
                   today=_date.today().isoformat(), dry_run=dry_run)

    base = list(config.get("search_queries") or [topic])
    run.queries = get_queries(topic, base, client, get_auto_query_config(config),
                              Path(db_path).parent / "auto_queries.json")
    logger.info("Running %d searches for %r", len(run.queries), topic)

    recency = get_recency_config(config)
    candidates = search(run.queries, max_results=int(config.get("max_results_per_query", 10)),
                        provider=get_search_providers(config),
                        max_age_days=recency.get("max_age_days"),
                        drop_undated=bool(recency.get("drop_undated")),
                        source_options=get_source_options(config))
    logger.info("Search returned %d result(s)", len(candidates))

    # Optional: the field's best-known papers, journals and authors (extra candidates + a "fit" score).
    profile = None
    profile_cfg = get_profile_config(config)
    mailto = (config.get("openalex") or {}).get("mailto") or None
    if profile_cfg["enabled"]:
        try:
            profile = _field.get_profile(topic, profile_cfg, client, Path(db_path).parent / "field_profiles.json",
                                         mailto)
            if profile:
                known = {c["url"] for c in candidates} | {d for d in map(_enrich.doi_of, candidates) if d}
                for extra in _field.channel_candidates(profile, recency.get("max_age_days"),
                                                       int(profile_cfg["channel_results"]), mailto):
                    if extra["url"] not in known and _enrich.doi_of(extra) not in known:
                        candidates.append(extra)
        except Exception as exc:  # noqa: BLE001 — the profile only adds to the normal search
            logger.warning("Field profile skipped for %r: %s", topic, exc)
            profile = None
    if not candidates:
        return run
    _fill_missing_text(candidates)

    new_items = filter_new_items(candidates, db_path=db_path,
                                 threshold=float(config.get("dedup_similarity_threshold", 0.85)))
    run.n_new = len(new_items)
    logger.info("%d new paper(s)", run.n_new)
    if not new_items:
        return run

    # Rank everything new; one AI call rates the best candidates.
    ranking = get_ranking_config(config)
    weights, top_n = ranking["weights"], ranking["top_n"] or len(new_items)
    shortlist(new_items, topic, 0)                     # topic similarity for every paper
    if ranking.get("enrich", True):
        _enrich.enrich(new_items, mailto=(config.get("openalex") or {}).get("mailto") or None)
    if profile:
        _field.annotate(new_items, profile, mailto)
        if "field" not in weights:
            weights = {**weights, "field": float(profile_cfg["weight"])}
    pre = pick_top(new_items, 0, weights)
    n_cand = ranking["candidates"] or len(pre)
    candidates, rest = pre[:n_cand], pre[n_cand:]
    rate_batch(candidates, topic, client)
    ranked = pick_top(candidates, 0, weights)
    min_rel = int(config.get("min_relevance_score", 0) or 0)
    if min_rel:
        ranked = [c for c in ranked if int(c.get("relevance_score") or 5) >= min_rel]
    run.all_new = ranked + [c for c in candidates if c not in ranked] + rest

    taken = taken or set()
    choices = [i for i in ranked if not (paper_keys(i) & taken)]
    if len(choices) < len(ranked):
        logger.info("%d paper(s) already top-picked for another topic", len(ranked) - len(choices))
    run.digest_items, failed = _summarize_top(choices, topic, client, top_n,
                                              int(llm_cfg.get("context_chars", 12000)))
    # Failed summaries are not remembered, so they are tried again next run.
    done = {s.get("url") for s in run.digest_items} | failed
    run.passed_over = [i for i in new_items if i.get("url") not in done]
    logger.info("Summarized the top %d of %d new paper(s)", len(run.digest_items), run.n_new)
    return run


# ---------------------------------------------------------------------------
# Stage 2: remember (and forget again if sending fails)
# ---------------------------------------------------------------------------

def commit_topic(run: TopicRun) -> list[str]:
    """Record every new paper as seen, so tomorrow only genuinely new ones count."""
    if run.dry_run:
        return []
    for item in run.digest_items + run.passed_over:
        url = item.get("url", "")
        content = item.get("_content") or item.get("content")
        text = content or item.get("_snippet") or item.get("snippet") or item.get("title") or url
        try:
            add_item(url=url, title=item.get("title") or "", content_hash=_content_hash(content),
                     embedding=compute_embedding(text), summary=item.get("summary") or "",
                     topic=run.topic, db_path=run.db_path, first_seen_date=run.today,
                     relevance_score=item.get("relevance_score") if item.get("summary") else None)
            run.persisted_urls.append(url)
        except Exception as exc:  # noqa: BLE001 — one bad row must not stop the rest
            logger.warning("Could not record %s: %s", url, exc)
    return run.persisted_urls


def _rollback(runs: list[TopicRun]) -> None:
    for run in runs:
        try:
            remove_items(run.persisted_urls, run.db_path)
        except Exception as exc:  # noqa: BLE001
            logger.error("Rollback failed for %r: %s", run.topic, exc)


# ---------------------------------------------------------------------------
# Stage 3: the day's folder + one email
# ---------------------------------------------------------------------------

def _deliver_digest(runs: list[TopicRun], cfg: dict, dry_run: bool, scheduled: bool) -> bool:
    """Save the folder and send the email. Returns False when sending failed."""
    today = runs[0].today
    model = str(get_llm_config(cfg).get("model") or "")
    sections = [{"topic": r.topic, "items": r.digest_items, "considered": r.n_new,
                 "all": r.all_new, "queries": r.queries} for r in runs]
    if dry_run:
        print(writeup.render_readme([s for s in sections if s["items"]] or sections, today, model))
        return True

    for run in runs:
        commit_topic(run)
    sections = [s for s in sections if s["items"]]
    if not sections:
        logger.info("No new papers since the last run — nothing saved or sent.")
        if scheduled:
            scheduler.notify("Scribe", "No new papers since last time — nothing to send today.")
        return True

    digest_cfg = get_digest_config(cfg)
    attach = bool(digest_cfg.get("attach", True))
    try:
        folder, zip_path = writeup.save_daily_folder(sections, today, digest_cfg["folder"], model=model)
        logger.info("Daily digest saved: %s", folder)
        deliver(cfg, subject=writeup.email_subject(sections, today),
                text=writeup.render_email(sections, today, folder, attached=attach),
                html=writeup.render_html(sections, today, folder, attached=attach),
                zip_path=zip_path if attach else None,
                files=[folder / "digest.html", *sorted(folder.glob("*.md"), key=lambda p: p.name)] if attach else None)
    except (DeliveryError, ValueError, OSError) as exc:
        logger.error("Saving or sending failed: %s", exc)
        print(f"ERROR: sending failed: {exc}", file=sys.stderr)
        _rollback(runs)
        return False
    if scheduled:
        n = sum(len(s["items"]) for s in sections)
        scheduler.notify("Scribe", f"Done — {n} paper{'s' if n != 1 else ''} sent. "
                                   f"Saved in {folder.name}.")
    return True


def _run_topics(config: dict, topic_configs: list[dict], dry_run: bool, scheduled: bool) -> int:
    runs: list[TopicRun] = []
    failures: list[str] = []
    taken: set[str] = set()      # top picks so far, so no paper is top in two topics
    for cfg in topic_configs:
        topic = cfg.get("topic", "")
        logger.info("===== Topic: %s =====", topic)
        try:
            run = collect_topic(cfg, dry_run=dry_run, taken=taken)
        except Exception as exc:  # noqa: BLE001 — keep going with the other topics
            logger.exception("Topic %r failed: %s", topic, exc)
            failures.append(topic)
            continue
        for item in run.digest_items:
            taken |= paper_keys(item)
        runs.append(run)

    if runs and not _deliver_digest(runs, topic_configs[0], dry_run, scheduled):
        failures = [r.topic for r in runs] + failures
    elif scheduled and not dry_run:
        for run in runs:
            scheduler.mark_success(run.config)

    if failures:
        logger.error("Failed: %s", ", ".join(failures))
        if scheduled:
            scheduler.notify("Scribe", "Digest failed for: " + ", ".join(failures))
        return 1
    return 0


# ---------------------------------------------------------------------------
# Entry point and the scheduled-run rules
# ---------------------------------------------------------------------------

def run_all(config_path: str | None = None, dry_run: bool = False, scheduled: bool = False,
            only_topic: str | None = None) -> int:
    """Run every configured topic (or just *only_topic*). Returns an exit code."""
    config = load_config(config_path)
    try:
        topic_configs = expand_topics(config)
        delivery_methods(config)                     # fail early on a typo
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if only_topic:
        topic_configs = [c for c in topic_configs if c.get("topic", "").lower() == only_topic.lower()]
        if not topic_configs:
            print(f"ERROR: topic {only_topic!r} is not in the config.", file=sys.stderr)
            return 1
    try:
        if scheduled:
            return _run_scheduled(config, topic_configs, dry_run)
        return _run_topics(config, topic_configs, dry_run, scheduled=False)
    finally:
        llm_cfg = get_llm_config(config)
        if llm_cfg.get("unload_after_run", True):
            release_llm(llm_cfg)                     # free the model's memory right away


_SOURCE_WORDS = {
    "arxiv": "arXiv (new research papers)",
    "openalex": "OpenAlex (journals: Nature, Cell, Lancet …)",
    "pubmed": "PubMed",
    "europepmc": "Europe PMC (incl. bioRxiv/medRxiv preprints)",
    "rss": "your RSS feeds",
}


def permission_message(config: dict, topic_configs: list[dict]) -> str:
    """Plain-language text for the morning popup: exactly what Scribe will do."""
    first = topic_configs[0]
    topics = ", ".join(c.get("topic", "") for c in topic_configs)
    sources = ", ".join(_SOURCE_WORDS.get(p, p) for p in get_search_providers(first))
    days = get_recency_config(first).get("max_age_days") or 0
    llm = get_llm_config(config)
    where = "on this Mac" if llm.get("provider", "ollama") == "ollama" else f"via {llm.get('provider')}"
    recipients = (first.get("email_config") or {}).get("recipient") or []
    recipients = [recipients] if isinstance(recipients, str) else recipients
    send = (f"Email the top papers to {', '.join(recipients)}." if recipients and delivery_methods(first)
            else "Save the digest in the digests folder.")
    top_n = get_ranking_config(config)["top_n"] or "all"
    recent = f"from the last {days} day{'s' if days != 1 else ''}" if days else "that are new"
    return (
        "Scribe would like to look for new research now.\n\n"
        "If you click Start, it will:\n"
        f"• Search for papers {recent} on: {topics}\n"
        f"• Look in: {sources}\n"
        f"• Rank them by relevance, importance, journal, lab and citations with the AI model "
        f"{llm.get('model')} {where}, and summarize the top {top_n} per topic\n"
        f"• {send}\n\n"
        "Nothing happens unless you click Start. "
        "\"Not today\" means no searching until the next weekday morning."
    )


def _run_scheduled(config: dict, topic_configs: list[dict], dry_run: bool) -> int:
    """Background trigger: act only inside a window, and only with permission."""
    try:
        sched = get_schedule_config(config)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if not sched.get("enabled", True):
        return 0
    data_dir = Path(resolve_db_path(topic_configs[0])).parent
    with scheduler.single_instance(data_dir) as got_lock:
        if not got_lock:
            logger.info("Another Scribe run or popup is already open — skipping.")
            return 0
        if scheduler.in_evening_window(sched):
            if not scheduler.stamped_today(data_dir, "evening_notice"):
                scheduler.show_evening_notice(sched)
                scheduler.stamp_today(data_dir, "evening_notice")
            return 0
        reason = scheduler.skip_reason(sched)
        if reason:
            logger.info("Not a run time (%s) — nothing to do.", reason)
            return 0
        if scheduler.stamped_today(data_dir, "declined"):
            logger.info("You chose 'Not today' — nothing to do until the next run day.")
            return 0
        pending = [c for c in topic_configs if not scheduler.already_ran_today(c)]
        if not pending:
            logger.info("Today's digest was already delivered — nothing to do.")
            return 0

        if sched.get("ask_permission", True):
            answer = scheduler.ask_permission(permission_message(config, pending),
                                              sched.get("ask_timeout_minutes", 5))
            if answer == "skip":
                scheduler.stamp_today(data_dir, "declined")
                return 0
            if answer != "start":
                logger.info("No answer to the popup — will ask again at the next check.")
                return 0

        scheduler.notify("Scribe", "Looking for new research… you'll get an email when it's done.")
        # Laptops need a moment for Wi-Fi after waking; Ollama is started on demand later.
        if not scheduler.wait_until_ready(None, sched.get("network_wait_seconds", 180)):
            scheduler.notify("Scribe", "Couldn't start: no internet connection.")
            return 1
        return _run_topics(config, pending, dry_run, scheduled=True)
