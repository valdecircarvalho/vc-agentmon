"""SQLite persistence layer for agent-top (~/.local/share/agent-top/history.db)."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from agent_top.models import AgentSession

DEFAULT_DB_PATH = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "agent-top" / "history.db"

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS sessions (
    session_key     TEXT PRIMARY KEY,
    tool            TEXT NOT NULL,
    session_id      TEXT DEFAULT '',
    pid             INTEGER DEFAULT 0,
    tty             TEXT DEFAULT '',
    name            TEXT DEFAULT '',
    prompt_preview  TEXT DEFAULT '',
    model           TEXT DEFAULT '',
    effort          TEXT DEFAULT '',
    cwd             TEXT DEFAULT '',
    git_branch      TEXT DEFAULT '',
    status          TEXT DEFAULT '',
    is_daemon       INTEGER DEFAULT 0,
    parent_id       TEXT DEFAULT '',
    started_at_ms   INTEGER DEFAULT 0,
    last_seen_ms    INTEGER DEFAULT 0,
    ended_at_ms     INTEGER DEFAULT 0,
    peak_cpu_pct    REAL DEFAULT 0.0,
    peak_mem_mb     REAL DEFAULT 0.0,
    tokens_in       INTEGER DEFAULT 0,
    tokens_out      INTEGER DEFAULT 0,
    tokens_cache    INTEGER DEFAULT 0,
    tokens_total    INTEGER DEFAULT 0,
    cost_usd        REAL DEFAULT 0.0,
    context_pct     REAL DEFAULT 0.0,
    account         TEXT DEFAULT '',
    last_action     TEXT DEFAULT '',
    step_count      INTEGER DEFAULT 0,
    cmdline         TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sessions_tool_seen ON sessions(tool, last_seen_ms DESC);

CREATE TABLE IF NOT EXISTS samples (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms       INTEGER NOT NULL,
    session_key TEXT NOT NULL,
    cpu_pct     REAL NOT NULL,
    mem_mb      REAL NOT NULL,
    child_count INTEGER DEFAULT 0,
    status      TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_samples_key_ts ON samples(session_key, ts_ms DESC);
"""


class HistoryStore:
    """Stores live snapshots and historical session metrics in SQLite."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 30000;")
        try:
            mode = self.conn.execute("PRAGMA journal_mode;").fetchone()[0]
            if str(mode).lower() != "wal":
                self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
            has_tbl = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
            ).fetchone()
            if not has_tbl:
                self.conn.executescript(SCHEMA_SQL)
            self._migrate_columns()
        except sqlite3.OperationalError:
            pass
        self._last_prune_ms = 0

    def _migrate_columns(self) -> None:
        existing = {r[1] for r in self.conn.execute("PRAGMA table_info(sessions)").fetchall()}
        migrations = [
            ("context_pct", "REAL DEFAULT 0.0"),
            ("account", "TEXT DEFAULT ''"),
            ("last_action", "TEXT DEFAULT ''"),
        ]
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} {col_def}")

    def close(self) -> None:
        self.conn.close()

    def record_snapshot(self, sessions: list[AgentSession], sample_metrics: bool = True) -> None:
        now_ms = int(time.time() * 1000)
        active_keys = {s.session_key for s in sessions}

        with self.conn:
            # Mark previously active sessions as EXITED if they disappeared
            if active_keys:
                placeholders = ",".join("?" for _ in active_keys)
                self.conn.execute(
                    f"""
                    UPDATE sessions
                    SET status = 'EXITED', ended_at_ms = ?
                    WHERE ended_at_ms = 0 AND session_key NOT IN ({placeholders})
                    """,
                    [now_ms, *active_keys],
                )
            else:
                self.conn.execute(
                    "UPDATE sessions SET status = 'EXITED', ended_at_ms = ? WHERE ended_at_ms = 0",
                    (now_ms,),
                )

            for s in sessions:
                self.conn.execute(
                    """
                    INSERT INTO sessions (
                        session_key, tool, session_id, pid, tty, name, prompt_preview,
                        model, effort, cwd, git_branch, status, is_daemon, parent_id,
                        started_at_ms, last_seen_ms, ended_at_ms, peak_cpu_pct, peak_mem_mb,
                        tokens_in, tokens_out, tokens_cache, tokens_total, cost_usd,
                        context_pct, account, last_action, step_count, cmdline
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_key) DO UPDATE SET
                        pid = excluded.pid,
                        tty = excluded.tty,
                        name = CASE WHEN excluded.name != '' THEN excluded.name ELSE sessions.name END,
                        prompt_preview = CASE WHEN excluded.prompt_preview != '' THEN excluded.prompt_preview ELSE sessions.prompt_preview END,
                        model = CASE WHEN excluded.model != '' THEN excluded.model ELSE sessions.model END,
                        effort = CASE WHEN excluded.effort != '' THEN excluded.effort ELSE sessions.effort END,
                        cwd = CASE WHEN excluded.cwd != '' THEN excluded.cwd ELSE sessions.cwd END,
                        git_branch = CASE WHEN excluded.git_branch != '' THEN excluded.git_branch ELSE sessions.git_branch END,
                        status = excluded.status,
                        is_daemon = excluded.is_daemon,
                        parent_id = CASE WHEN excluded.parent_id != '' THEN excluded.parent_id ELSE sessions.parent_id END,
                        last_seen_ms = excluded.last_seen_ms,
                        ended_at_ms = 0,
                        peak_cpu_pct = MAX(sessions.peak_cpu_pct, excluded.peak_cpu_pct),
                        peak_mem_mb = MAX(sessions.peak_mem_mb, excluded.peak_mem_mb),
                        tokens_in = MAX(sessions.tokens_in, excluded.tokens_in),
                        tokens_out = MAX(sessions.tokens_out, excluded.tokens_out),
                        tokens_cache = MAX(sessions.tokens_cache, excluded.tokens_cache),
                        tokens_total = MAX(sessions.tokens_total, excluded.tokens_total),
                        cost_usd = MAX(sessions.cost_usd, excluded.cost_usd),
                        context_pct = excluded.context_pct,
                        account = CASE WHEN excluded.account != '' THEN excluded.account ELSE sessions.account END,
                        last_action = CASE WHEN excluded.last_action != '' THEN excluded.last_action ELSE sessions.last_action END,
                        step_count = MAX(sessions.step_count, excluded.step_count),
                        cmdline = excluded.cmdline
                    """,
                    (
                        s.session_key,
                        s.tool,
                        s.session_id,
                        s.pid,
                        s.tty,
                        s.name,
                        s.prompt_preview,
                        s.model,
                        s.effort,
                        s.cwd,
                        s.git_branch,
                        s.status,
                        int(s.is_daemon),
                        s.parent_id,
                        s.started_at_ms or now_ms,
                        now_ms,
                        s.cpu_pct,
                        s.mem_mb,
                        s.tokens_in,
                        s.tokens_out,
                        s.tokens_cache,
                        s.tokens_total,
                        s.cost_usd,
                        s.context_pct,
                        s.account,
                        s.last_action,
                        s.step_count,
                        s.cmdline,
                    ),
                )
                if sample_metrics:
                    self.conn.execute(
                        "INSERT INTO samples (ts_ms, session_key, cpu_pct, mem_mb, child_count, status) VALUES (?, ?, ?, ?, ?, ?)",
                        (now_ms, s.session_key, s.cpu_pct, s.mem_mb, len(s.children), s.status),
                    )

        # Prune samples older than 48h once every 5 minutes
        if now_ms - self._last_prune_ms > 300_000:
            cutoff_ms = now_ms - (48 * 3600 * 1000)
            with self.conn:
                self.conn.execute("DELETE FROM samples WHERE ts_ms < ?", (cutoff_ms,))
            self._last_prune_ms = now_ms

    def get_recent_history(self, limit: int = 100) -> list[sqlite3.Row]:
        try:
            return self.conn.execute(
                """
                SELECT * FROM sessions
                WHERE ended_at_ms > 0
                ORDER BY last_seen_ms DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []

    def get_summary_stats(self) -> dict[str, int | float]:
        try:
            row = self.conn.execute(
                """
                SELECT
                    COUNT(*) AS total_sessions,
                    SUM(CASE WHEN ended_at_ms = 0 THEN 1 ELSE 0 END) AS active_sessions,
                    COALESCE(SUM(tokens_total), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost
                FROM sessions
                """
            ).fetchone()
            return dict(row) if row else {}
        except sqlite3.OperationalError:
            return {}
