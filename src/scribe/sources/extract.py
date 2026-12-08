"""
extract.py — Fetch a paper's page (or PDF) and pull out the main text.

Only needed for results that arrive without text (mostly RSS entries); the
literature sources already supply the abstract.

extract_batch(urls) → [{url, title, content, extraction_success}] in input order.

Safety: only http(s) links to public internet addresses are fetched (every
redirect is checked too), so a link in a feed can't make Scribe call into
this Mac or the home network.  Downloads are size-capped.
"""

from __future__ import annotations

import io
import ipaddress
import json
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

import requests
import trafilatura

logger = logging.getLogger(__name__)

_TIMEOUT = 10                      # seconds per request
_MAX_WORKERS = 5
_USER_AGENT = "Mozilla/5.0 (compatible; scribe-bot/0.2)"
_MAX_BYTES = 15 * 1024 * 1024      # per download (page or PDF)
_PDF_MAX_PAGES = 15
_MAX_REDIRECTS = 5


def configure(timeout_seconds: int | None = None, max_workers: int | None = None,
              user_agent: str | None = None) -> None:
    """Override fetch settings from the ``extraction:`` config block."""
    global _TIMEOUT, _MAX_WORKERS, _USER_AGENT
    _TIMEOUT = int(timeout_seconds or _TIMEOUT)
    _MAX_WORKERS = max(1, int(max_workers or _MAX_WORKERS))
    _USER_AGENT = str(user_agent or _USER_AGENT)


def is_public_url(url: str) -> bool:
    """http(s) URL whose host resolves only to public internet addresses."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, ValueError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            return False
    return bool(infos)


def _download(url: str) -> tuple[bytes, str] | None:
    """GET *url* (following only safe redirects); (body, content-type) or None."""
    for _ in range(_MAX_REDIRECTS + 1):
        if not is_public_url(url):
            logger.warning("Not fetching non-public address: %s", url)
            return None
        try:
            with requests.get(url, timeout=_TIMEOUT, stream=True, allow_redirects=False,
                              headers={"User-Agent": _USER_AGENT}) as resp:
                if resp.is_redirect and resp.headers.get("Location"):
                    url = urljoin(url, resp.headers["Location"])
                    continue
                resp.raise_for_status()
                chunks, size = [], 0
                for chunk in resp.iter_content(65536):
                    size += len(chunk)
                    if size > _MAX_BYTES:
                        logger.warning("Download larger than %d MB, skipped: %s",
                                       _MAX_BYTES // 2**20, url)
                        return None
                    chunks.append(chunk)
                return b"".join(chunks), (resp.headers.get("Content-Type") or "").lower()
        except requests.RequestException as exc:
            logger.warning("Could not fetch %s: %s", url, exc)
            return None
    logger.warning("Too many redirects: %s", url)
    return None


def _pdf_to_text(data: bytes) -> str | None:
    try:
        from pypdf import PdfReader

        pages = PdfReader(io.BytesIO(data)).pages[:_PDF_MAX_PAGES]
        text = "\n\n".join(t.strip() for t in (p.extract_text() or "" for p in pages) if t.strip())
    except Exception as exc:  # noqa: BLE001 — malformed PDFs are common
        logger.warning("Could not read PDF: %s", exc)
        return None
    return text or None


def _extract_one(url: str) -> dict:
    result = {"url": url, "title": "", "content": None, "extraction_success": False}
    got = _download(url)
    if got is None:
        return result
    body, ctype = got
    if "application/pdf" in ctype or urlparse(url).path.lower().endswith(".pdf"):
        text, title = _pdf_to_text(body), ""
    else:
        raw = trafilatura.extract(body.decode("utf-8", errors="replace"),
                                  with_metadata=True, output_format="json")
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        text, title = data.get("text") or None, data.get("title") or ""
    if text:
        result.update(title=title, content=text, extraction_success=True)
    return result


def extract(url: str) -> str | None:
    """Main text of one page or PDF, or None."""
    return _extract_one(url)["content"]


def extract_batch(urls: list[str]) -> list[dict]:
    if not urls:
        return []
    logger.info("Fetching %d page(s)", len(urls))

    def safe(url: str) -> dict:
        try:
            return _extract_one(url)
        except Exception as exc:  # noqa: BLE001 — one bad page must not stop the batch
            logger.error("Unexpected error extracting %s: %s", url, exc)
            return {"url": url, "title": "", "content": None, "extraction_success": False}

    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        results = list(pool.map(safe, urls))
    logger.info("Fetched text for %d of %d page(s)", sum(r["extraction_success"] for r in results),
                len(urls))
    return results
