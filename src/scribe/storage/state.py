"""
state.py — The "papers already seen" database (SQLite, one file per topic).

seen_items: url (unique), title, content_hash, embedding (for near-duplicate
checks), summary, first_seen_date, topic, relevance_score.

Embeddings are stored as a small self-describing binary blob:
    uint32 dtype-name length | dtype name | uint32 ndim | uint64 shape… | raw data
"""

from __future__ import annotations

import logging
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date as _date

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "data/scribe.db"

_CREATE_SEEN_ITEMS_SQL = """
CREATE TABLE IF NOT EXISTS seen_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT UNIQUE NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    content_hash    TEXT NOT NULL DEFAULT '',
    embedding       BLOB,
    summary         TEXT NOT NULL DEFAULT '',
    first_seen_date TEXT NOT NULL,
    topic           TEXT NOT NULL DEFAULT '',
    dim_id          TEXT,
    relevance_score INTEGER
)
"""

# Tables from removed features (query planner, term extraction, LLM call log).
_OBSOLETE_TABLES = ("extracted_terms", "query_log", "research_plans", "dimension_registry",
                    "topic_scaffold", "topic_embeddings", "llm_call_log")


# ---------------------------------------------------------------------------
# Embedding serialization
# ---------------------------------------------------------------------------

def serialize_embedding(arr: np.ndarray) -> bytes:
    name = arr.dtype.name.encode("ascii")
    header = struct.pack(f">I{len(name)}sI{arr.ndim}Q", len(name), name, arr.ndim, *arr.shape)
    return header + arr.tobytes()


def deserialize_embedding(blob: bytes) -> np.ndarray:
    (n,) = struct.unpack_from(">I", blob, 0)
    (name,) = struct.unpack_from(f">{n}s", blob, 4)
    offset = 4 + n
    (ndim,) = struct.unpack_from(">I", blob, offset)
    offset += 4
    shape = struct.unpack_from(f">{ndim}Q", blob, offset)
    offset += ndim * 8
    return np.frombuffer(blob[offset:], dtype=np.dtype(name.decode("ascii"))).reshape(shape)


# ---------------------------------------------------------------------------
# Connection-level functions (used directly by dedup and the tests)
# ---------------------------------------------------------------------------

@contextmanager
def _open_conn(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db_conn(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_SEEN_ITEMS_SQL)
    for column in ("dim_id TEXT", "relevance_score INTEGER"):   # older databases
        try:
            conn.execute(f"ALTER TABLE seen_items ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass
    for table in _OBSOLETE_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def is_url_seen_conn(url: str, conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM seen_items WHERE url = ? LIMIT 1", (url,)).fetchone() is not None


def get_all_embeddings_conn(conn: sqlite3.Connection) -> list[tuple[int, np.ndarray]]:
    out: list[tuple[int, np.ndarray]] = []
    for row in conn.execute("SELECT id, embedding FROM seen_items WHERE embedding IS NOT NULL"):
        try:
            out.append((row["id"], deserialize_embedding(row["embedding"])))
        except Exception as exc:  # noqa: BLE001 — one bad row must not stop the run
            logger.warning("Skipping unreadable embedding id=%d: %s", row["id"], exc)
    return out


def add_item_conn(url: str, title: str, content_hash: str, embedding: np.ndarray, summary: str,
                  topic: str, conn: sqlite3.Connection, first_seen_date: str | None = None,
                  relevance_score: int | None = None) -> None:
    """Insert one item; an already-known URL is left unchanged."""
    conn.execute(
        "INSERT OR IGNORE INTO seen_items (url, title, content_hash, embedding, summary,"
        " first_seen_date, topic, relevance_score) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (url, title, content_hash, serialize_embedding(embedding), summary,
         first_seen_date or _date.today().isoformat(), topic, relevance_score),
    )


def get_items_since_conn(date: str, conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, url, title, content_hash, summary, first_seen_date, topic FROM seen_items"
        " WHERE first_seen_date >= ? ORDER BY first_seen_date, id", (date,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Path-level wrappers (open and close their own connection)
# ---------------------------------------------------------------------------

def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _open_conn(db_path) as conn:
        init_db_conn(conn)


def is_url_seen(url: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    with _open_conn(db_path) as conn:
        return is_url_seen_conn(url, conn)


def get_all_embeddings(db_path: str = DEFAULT_DB_PATH) -> list[tuple[int, np.ndarray]]:
    with _open_conn(db_path) as conn:
        return get_all_embeddings_conn(conn)


def add_item(url: str, title: str, content_hash: str, embedding: np.ndarray, summary: str,
             topic: str, db_path: str = DEFAULT_DB_PATH, first_seen_date: str | None = None,
             relevance_score: int | None = None) -> None:
    with _open_conn(db_path) as conn:
        add_item_conn(url, title, content_hash, embedding, summary, topic, conn,
                      first_seen_date=first_seen_date, relevance_score=relevance_score)


def get_items_since(date: str, db_path: str = DEFAULT_DB_PATH) -> list[dict]:
    with _open_conn(db_path) as conn:
        return get_items_since_conn(date, conn)


def remove_items(urls: list[str], db_path: str = DEFAULT_DB_PATH) -> int:
    """Forget *urls* again (used when sending fails). Returns rows removed."""
    if not urls:
        return 0
    with _open_conn(db_path) as conn:
        return conn.execute(f"DELETE FROM seen_items WHERE url IN ({','.join('?' * len(urls))})",
                            tuple(urls)).rowcount
