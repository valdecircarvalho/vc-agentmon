import sqlite3
import time

import pytest

from agent_top import db
from agent_top.db import SCHEMA_VERSION, HistoryStore


@pytest.fixture
def store(tmp_path):
    s = HistoryStore(tmp_path / "h.db")
    yield s
    s.close()


def _row(store, key="claude:abc"):
    return dict(store.get_session(key))


def _session_writes(store, fn):
    """Count writes other than the heartbeat row."""
    before = store.conn.total_changes
    assert fn()
    return store.conn.total_changes - before - 1


def test_legacy_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    db._migrate_1(conn)
    conn.execute("CREATE INDEX idx_samples_key_ts ON samples(session_key, ts_ms DESC)")
    conn.execute("INSERT INTO sessions (session_key, tool, ended_at_ms) VALUES ('claude:x', 'claude', 5)")
    conn.commit()
    conn.close()
    s = HistoryStore(path)
    names = {r[0] for r in s.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_samples_key_ts" not in names and "idx_samples_ts" in names
    assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert _row(s, "claude:x")["ended_at_ms"] == 5
    s.close()


def test_unchanged_snapshot_writes_nothing(store, make_session):
    assert store.record_snapshot([make_session()], sample_metrics=False)
    same = lambda: store.record_snapshot([make_session(cpu_pct=9.0)], sample_metrics=False)  # noqa: E731
    assert _session_writes(store, same) == 0
    changed = lambda: store.record_snapshot([make_session(status="WAIT")], sample_metrics=False)  # noqa: E731
    assert _session_writes(store, changed) == 1
    row = _row(store)
    assert row["status"] == "WAIT"
    assert row["peak_cpu_pct"] == 9.0  # the peak seen between writes is not lost


def test_locked_database_fails_fast_and_recovers(store, make_session):
    other = sqlite3.connect(store.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    start = time.monotonic()
    assert store.record_snapshot([make_session()]) is False
    assert store.get_recent_history() == []  # readers are not blocked
    assert time.monotonic() - start < 1.0
    other.execute("ROLLBACK")
    assert store.record_snapshot([make_session()]) is True
    assert _row(store)["status"] == "BUSY"


def test_schema_is_retried_when_first_open_is_locked(tmp_path, make_session):
    path = tmp_path / "h.db"
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("PRAGMA journal_mode = WAL")
    other.execute("BEGIN IMMEDIATE")
    s = HistoryStore(path)
    assert s.record_snapshot([make_session()]) is False
    other.execute("ROLLBACK")
    assert s.record_snapshot([make_session()]) is True
    s.close()


def test_exit_time(tmp_path, make_session):
    a = HistoryStore(tmp_path / "h.db")
    a.record_snapshot([make_session()])
    a.conn.execute("UPDATE sessions SET last_seen_ms = 1700000005000")
    a.close()
    b = HistoryStore(tmp_path / "h.db")
    b.record_snapshot([])  # died while nobody was collecting
    assert _row(b)["ended_at_ms"] == 1700000005000
    b.record_snapshot([make_session()])
    assert _row(b)["ended_at_ms"] == 0
    b.record_snapshot([])
    assert _row(b)["ended_at_ms"] > 1700000005000
    b.close()


def test_maintain_prunes_old_samples(store, make_session):
    store.record_snapshot([make_session()])
    store.conn.execute("INSERT INTO samples (ts_ms, session_key, cpu_pct, mem_mb) VALUES (1, 'x', 0, 0)")
    assert store.maintain()
    assert store.conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 1


def test_queries_use_partial_indexes(store):
    plan = store.conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM sessions WHERE ended_at_ms > 0 ORDER BY last_seen_ms DESC LIMIT 5"
    ).fetchall()
    assert "idx_sessions_hist" in plan[0]["detail"]


def test_insert_historical(store, make_session):
    base = {"tool": "codex", "started_at_ms": 1, "ended_at_ms": 2}
    rows = [{"session_key": f"codex:{i}", "tokens_total": 10, **base} for i in range(450)]
    assert store.insert_historical(iter(rows)) == (450, 0)
    assert store.insert_historical(iter(rows)) == (0, 0)
    store.conn.execute("UPDATE sessions SET tokens_in = 7 WHERE session_key = 'codex:1'")
    store.record_snapshot([make_session(tokens_total=99)])
    rows = [{"session_key": k, "tokens_total": 5, **base} for k in ("codex:1", "claude:abc")]
    assert store.insert_historical(rows, refresh=True) == (0, 1)
    assert _row(store, "codex:1")["tokens_total"] == 5
    assert _row(store, "codex:1")["tokens_in"] == 7  # not provided by the source: untouched
    assert _row(store)["tokens_total"] == 99  # live session: untouched


def test_sessions_without_id_are_not_kept(store, make_session):
    store.record_snapshot([make_session("claude:pid:1:2", session_id="")])
    assert store.get_session("claude:pid:1:2")
    store.record_snapshot([])
    assert store.get_session("claude:pid:1:2") is None


def test_corrected_tokens_may_go_down_but_missing_ones_do_not(store, make_session):
    store.record_snapshot([make_session(tokens_in=100)])
    store.record_snapshot([make_session(tokens_in=60)])
    assert _row(store)["tokens_in"] == 60
    store.record_snapshot([make_session(tokens_in=0)])
    assert _row(store)["tokens_in"] == 60


def test_cleanup_backs_up_first(store, make_session):
    base = {"started_at_ms": 1, "ended_at_ms": 2}
    store.insert_historical(
        [
            {"session_key": "claude:123", "tool": "claude", **base},
            {"session_key": "opencode:77", "tool": "opencode", "session_id": "ses_x", **base},
            {"session_key": "opencode:ses_x", "tool": "opencode", "session_id": "ses_x", **base},
        ]
    )
    store.record_snapshot([make_session("claude:pid:1:2", session_id="")])
    backup, deleted = store.cleanup()
    assert deleted == {"claude": 1, "opencode": 1}
    assert store.existing_keys() == {"opencode:ses_x", "claude:pid:1:2"}
    assert sqlite3.connect(backup).execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 4


def test_codex_cached_input_is_split_once(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    db._migrate_1(conn)
    conn.execute(
        "INSERT INTO sessions (session_key, tool, tokens_in, tokens_cache) VALUES ('codex:a', 'codex', 100, 80)"
    )
    conn.commit()
    conn.close()
    for _ in range(2):
        s = HistoryStore(path)
        assert (_row(s, "codex:a")["tokens_in"], _row(s, "codex:a")["tokens_cache_read"]) == (20, 80)
        s.close()


def test_downsample_keeps_one_per_minute(store, make_session):
    store.record_snapshot([make_session()], sample_metrics=False)
    base = (int(time.time() * 1000) - 7 * 3_600_000) // 60_000 * 60_000
    for off in (0, 10_000, 20_000, 60_000):
        store.conn.execute(
            "INSERT INTO samples (ts_ms, session_key, cpu_pct, mem_mb) VALUES (?, 'x', 0, 0)", (base + off,)
        )
    assert store.maintain() and store.maintain()
    assert [r[0] - base for r in store.conn.execute("SELECT ts_ms FROM samples ORDER BY ts_ms")] == [0, 60_000]
