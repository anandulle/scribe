"""The seen-papers database."""

import sqlite3

import numpy as np

from scribe.storage import state


def test_embedding_round_trip():
    arr = np.arange(6, dtype=np.float32).reshape(2, 3)
    out = state.deserialize_embedding(state.serialize_embedding(arr))
    assert out.dtype == np.float32 and np.array_equal(out, arr)


def test_add_seen_remove(tmp_path):
    db = str(tmp_path / "s.db")
    state.init_db(db)
    vec = np.ones(4, dtype=np.float32)
    state.add_item("https://a", "A", "h", vec, "sum", "T", db, first_seen_date="2026-12-07",
                   relevance_score=4)
    state.add_item("https://a", "A again", "h", vec, "", "T", db)        # ignored, no error
    assert state.is_url_seen("https://a", db) and not state.is_url_seen("https://b", db)
    assert [i["title"] for i in state.get_items_since("2026-12-01", db)] == ["A"]
    assert len(state.get_all_embeddings(db)) == 1
    assert state.remove_items(["https://a"], db) == 1 and state.remove_items([], db) == 0
    assert not state.is_url_seen("https://a", db)


def test_obsolete_tables_are_dropped(tmp_path):
    db = str(tmp_path / "old.db")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE llm_call_log (id INTEGER, raw_response TEXT)")
        conn.execute("CREATE TABLE seen_items (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL,"
                     " title TEXT, content_hash TEXT, embedding BLOB, summary TEXT,"
                     " first_seen_date TEXT NOT NULL, topic TEXT)")
    state.init_db(db)
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cols = {r[1] for r in conn.execute("PRAGMA table_info(seen_items)")}
    assert "llm_call_log" not in tables and "relevance_score" in cols
