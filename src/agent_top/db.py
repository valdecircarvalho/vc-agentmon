"""SQLite persistence layer for agent-top (~/.local/share/agent-top/history.db)."""

from __future__ import annotations

import dataclasses
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_top.config import get_config
from agent_top.log import log_limited
from agent_top.models import AgentSession

log = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "agent-top" / "history.db"

HEARTBEAT_MS = 60_000  # rewrite an unchanged session at least this often, to keep last_seen_ms fresh
BATCH_SIZE = 200


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _migrate_1(conn: sqlite3.Connection) -> None:
    """Base schema. Idempotent: databases older than user_version already have the tables."""
    conn.execute(
        """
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
        )
        """
    )
    _add_columns(
        conn,
        "sessions",
        {"context_pct": "REAL DEFAULT 0.0", "account": "TEXT DEFAULT ''", "last_action": "TEXT DEFAULT ''"},
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_tool_seen ON sessions(tool, last_seen_ms DESC)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS samples (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms       INTEGER NOT NULL,
            session_key TEXT NOT NULL,
            cpu_pct     REAL NOT NULL,
            mem_mb      REAL NOT NULL,
            child_count INTEGER DEFAULT 0,
            status      TEXT DEFAULT ''
        )
        """
    )


def _migrate_2(conn: sqlite3.Connection) -> None:
    """Collector heartbeat table and indexes that match the queries actually issued.

    The partial indexes are only used when a query repeats their WHERE clause literally.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("DROP INDEX IF EXISTS idx_samples_key_ts")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts_ms)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_hist ON sessions(last_seen_ms DESC) WHERE ended_at_ms > 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_live ON sessions(session_key) WHERE ended_at_ms = 0")


def _migrate_3(conn: sqlite3.Connection) -> None:
    """Split cache tokens into read/write and add current CPU/memory."""
    _add_columns(
        conn,
        "sessions",
        {
            "tokens_cache_read": "INTEGER DEFAULT 0",
            "tokens_cache_write": "INTEGER DEFAULT 0",
            "cur_cpu_pct": "REAL DEFAULT 0.0",
            "cur_mem_mb": "REAL DEFAULT 0.0",
        },
    )
    # Codex reports cached tokens as part of the input; tokens_in now excludes them, as for other tools.
    conn.execute(
        "UPDATE sessions SET tokens_cache_read = tokens_cache, tokens_in = tokens_in - tokens_cache "
        "WHERE tool = 'codex' AND tokens_cache > 0 AND tokens_in >= tokens_cache"
    )


MIGRATIONS = [_migrate_1, _migrate_2, _migrate_3]
SCHEMA_VERSION = len(MIGRATIONS)

# How each column is updated when the session row already exists.
_REPLACE = "excluded.{c}"
_KEEP_IF_EMPTY = "CASE WHEN excluded.{c} != '' THEN excluded.{c} ELSE sessions.{c} END"
_MAX = "MAX(sessions.{c}, excluded.{c})"
_IF_NONZERO = "CASE WHEN excluded.{c} > 0 THEN excluded.{c} ELSE sessions.{c} END"
_IMMUTABLE = ""

_COLUMNS: dict[str, str] = {
    "session_key": _IMMUTABLE,
    "tool": _IMMUTABLE,
    "session_id": _IMMUTABLE,
    "started_at_ms": _IMMUTABLE,
    "pid": _REPLACE,
    "tty": _REPLACE,
    "status": _REPLACE,
    "is_daemon": _REPLACE,
    "context_pct": _REPLACE,
    "cmdline": _REPLACE,
    "last_seen_ms": _REPLACE,
    "ended_at_ms": _REPLACE,
    "name": _KEEP_IF_EMPTY,
    "prompt_preview": _KEEP_IF_EMPTY,
    "model": _KEEP_IF_EMPTY,
    "effort": _KEEP_IF_EMPTY,
    "cwd": _KEEP_IF_EMPTY,
    "git_branch": _KEEP_IF_EMPTY,
    "parent_id": _KEEP_IF_EMPTY,
    "account": _KEEP_IF_EMPTY,
    "last_action": _KEEP_IF_EMPTY,
    "cur_cpu_pct": _REPLACE,
    "cur_mem_mb": _REPLACE,
    "peak_cpu_pct": _MAX,
    "peak_mem_mb": _MAX,
    "tokens_in": _IF_NONZERO,
    "tokens_out": _IF_NONZERO,
    "tokens_cache": _IF_NONZERO,
    "tokens_cache_read": _IF_NONZERO,
    "tokens_cache_write": _IF_NONZERO,
    "tokens_total": _IF_NONZERO,
    "cost_usd": _IF_NONZERO,
    "step_count": _IF_NONZERO,
}
# Change every tick on their own, so they must not trigger a rewrite.
_VOLATILE = {"last_seen_ms", "cur_cpu_pct", "cur_mem_mb", "peak_cpu_pct", "peak_mem_mb"}
_FINGERPRINT = [c for c in _COLUMNS if c not in _VOLATILE]

_INSERT_SQL = "INTO sessions ({}) VALUES ({})".format(", ".join(_COLUMNS), ", ".join(f":{c}" for c in _COLUMNS))
_UPSERT_SQL = f"INSERT {_INSERT_SQL} ON CONFLICT(session_key) DO UPDATE SET " + ", ".join(
    f"{c} = {rule.format(c=c)}" for c, rule in _COLUMNS.items() if rule
)

# Fields --backfill --refresh may overwrite, and only when the source provides them.
_REFRESHABLE = (
    "tokens_in",
    "tokens_out",
    "tokens_cache",
    "tokens_cache_read",
    "tokens_cache_write",
    "tokens_total",
    "model",
    "cost_usd",
    "step_count",
)


def history_filter(
    tool: str = "", query: str = "", since_ms: int = 0, until_ms: int = 0
) -> tuple[str, list[str | int]]:
    """WHERE clause (and parameters) selecting finished sessions."""
    where: list[str] = ["ended_at_ms > 0"]  # literal, so the partial index applies
    params: list[str | int] = []
    if tool:
        where.append("tool = ?")
        params.append(tool)
    if query:
        pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        columns = ("name", "prompt_preview", "cwd", "model", "git_branch")
        where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in columns) + ")")
        params += [pattern] * len(columns)
    if since_ms:
        where.append("last_seen_ms >= ?")
        params.append(since_ms)
    if until_ms:
        where.append("started_at_ms < ?")
        params.append(until_ms)
    return " AND ".join(where), params


def session_from_row(row: sqlite3.Row | dict) -> AgentSession:
    d = dict(row)
    known = {f.name for f in dataclasses.fields(AgentSession)}
    ended = d["ended_at_ms"] or d["last_seen_ms"]
    return AgentSession(
        **{k: v for k, v in d.items() if k in known and k != "is_daemon"},
        ppid=0,
        cpu_pct=d["peak_cpu_pct"],
        mem_mb=d["peak_mem_mb"],
        uptime_sec=max(0.0, (ended - d["started_at_ms"]) / 1000),
        is_daemon=bool(d["is_daemon"]),
    )


def _session_row(s: AgentSession) -> dict:
    row = {c: getattr(s, c) for c in _COLUMNS if hasattr(s, c)}
    row["is_daemon"] = int(s.is_daemon)
    row["cur_cpu_pct"] = row["peak_cpu_pct"] = s.cpu_pct
    row["cur_mem_mb"] = row["peak_mem_mb"] = s.mem_mb
    row["ended_at_ms"] = 0
    return row


class HistoryStore:
    """Stores live snapshots and historical session metrics in SQLite.

    Writes and reads use separate connections, so a reader (the TUI thread) never waits for a
    write or a VACUUM running in a worker thread. No public method raises sqlite3.Error.
    """

    def __init__(self, db_path: Path = DEFAULT_DB_PATH, busy_timeout_ms: int = 250) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        self.conn = self._connect(busy_timeout_ms)
        self._read_conn = self._connect(250)
        self._ready = False
        self._closed = False
        self._fingerprints: dict[str, tuple] = {}
        self._last_write_ms: dict[str, int] = {}
        self._peaks: dict[str, tuple[float, float]] = {}
        self._first_snapshot = True
        self._vacuum_checked = False
        with self._lock:
            self._ensure_schema()

    def _connect(self, busy_timeout_ms: int) -> sqlite3.Connection:
        # isolation_level=None: transactions are always explicit (see _write_tx)
        conn = sqlite3.connect(
            str(self.db_path), timeout=busy_timeout_ms / 1000, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        return conn

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.conn.close()
        with self._read_lock:
            self._read_conn.close()

    # -- writing -------------------------------------------------------------------------------

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """Caller must hold self._lock. IMMEDIATE takes the write lock up front, honouring busy_timeout."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _ensure_schema(self) -> bool:
        """Apply pending migrations. Caller must hold self._lock; retried on the next write if it fails."""
        if self._closed:  # a collection was still running when the app quit
            return False
        if self._ready:
            return True
        try:
            if str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
            if self.conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                with self._write_tx() as conn:
                    # Re-read inside the transaction: another process may have just migrated.
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    for number, migrate in enumerate(MIGRATIONS[version:], start=version + 1):
                        log.info("migrating %s to schema version %d", self.db_path, number)
                        migrate(conn)
                        conn.execute(f"PRAGMA user_version = {number}")
            self._ready = True
        except sqlite3.Error as exc:
            log_limited(log, logging.WARNING, "schema", "database not ready, will retry: %s", exc)
        return self._ready

    def record_snapshot(self, sessions: list[AgentSession], sample_metrics: bool = True) -> bool:
        """Persist the live sessions. Returns False (and logs) if the database is unavailable."""
        now_ms = int(time.time() * 1000)
        rows = {s.session_key: _session_row(s) for s in sessions}
        prints = {key: tuple(row[c] for c in _FINGERPRINT) for key, row in rows.items()}

        changed: list[dict] = []
        for key, row in rows.items():
            cpu, mem = self._peaks.get(key, (0.0, 0.0))
            peak = (max(cpu, row["peak_cpu_pct"]), max(mem, row["peak_mem_mb"]))
            self._peaks[key] = peak
            if self._fingerprints.get(key) == prints[key] and now_ms - self._last_write_ms[key] < HEARTBEAT_MS:
                continue
            row["peak_cpu_pct"], row["peak_mem_mb"] = peak
            row["started_at_ms"] = row["started_at_ms"] or now_ms
            row["last_seen_ms"] = now_ms
            changed.append(row)

        with self._lock:
            if not self._ensure_schema():
                return False
            try:
                with self._write_tx() as conn:
                    # Sessions that vanished while nobody was collecting ended when last seen, not now.
                    ended = "MAX(last_seen_ms, started_at_ms, 1)" if self._first_snapshot else str(now_ms)
                    placeholders = ",".join("?" for _ in rows)
                    # Without a session id there is nothing to resume or refresh: do not keep it as history.
                    conn.execute(
                        "DELETE FROM sessions "
                        f"WHERE ended_at_ms = 0 AND session_id = '' AND session_key NOT IN ({placeholders})",
                        list(rows),
                    )
                    conn.execute(
                        f"UPDATE sessions SET status = 'EXITED', ended_at_ms = {ended} "
                        f"WHERE ended_at_ms = 0 AND session_key NOT IN ({placeholders})",
                        list(rows),
                    )
                    conn.executemany(_UPSERT_SQL, changed)
                    if sample_metrics:
                        conn.executemany(
                            "INSERT INTO samples (ts_ms, session_key, cpu_pct, mem_mb, child_count, status) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            [
                                (now_ms, key, s.cpu_pct, s.mem_mb, len(s.children), s.status)
                                for key, s in {s.session_key: s for s in sessions}.items()
                            ],
                        )
                    self._set_meta(conn, "last_collect_ms", now_ms)
            except sqlite3.Error as exc:
                log_limited(log, logging.WARNING, "snapshot", "snapshot not recorded: %s", exc)
                return False

        self._first_snapshot = False
        for row in changed:
            self._last_write_ms[row["session_key"]] = now_ms
        self._fingerprints = prints
        for cache in (self._last_write_ms, self._peaks):
            for key in cache.keys() - rows.keys():
                del cache[key]
        return True

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def maintain(self) -> bool:
        """Prune old samples and reclaim space. Only the process recording snapshots should call this."""
        now_ms = int(time.time() * 1000)
        cutoff_ms = now_ms - int(get_config()["storage"]["samples_retention_hours"] * 3_600_000)
        with self._lock:
            if not self._ensure_schema():
                return False
            try:
                with self._write_tx() as conn:
                    conn.execute("DELETE FROM samples WHERE ts_ms < ?", (cutoff_ms,))
                    self._downsample(conn, now_ms)
                if not self._vacuum_checked:
                    pages = self.conn.execute("PRAGMA page_count").fetchone()[0]
                    free = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
                    if pages > 2500 and free / pages > 0.25:
                        log.info("vacuuming %s (%d of %d pages free)", self.db_path, free, pages)
                        self.conn.execute("VACUUM")
                    self._vacuum_checked = True
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                return True
            except sqlite3.Error as exc:
                log_limited(log, logging.WARNING, "maintain", "maintenance postponed: %s", exc)
                return False

    def _downsample(self, conn: sqlite3.Connection, now_ms: int) -> None:
        """Keep one sample per session and minute beyond the configured age."""
        hours = get_config()["storage"]["samples_downsample_after_hours"]
        until = (now_ms - int(hours * 3_600_000)) // 60_000 * 60_000
        row = conn.execute("SELECT value FROM meta WHERE key = 'downsampled_until_ms'").fetchone()
        since = int(row[0]) if row else 0
        if until <= since:
            return
        conn.execute(
            """
            DELETE FROM samples
            WHERE ts_ms >= :since AND ts_ms < :until
              AND id NOT IN (SELECT MIN(id) FROM samples
                             WHERE ts_ms >= :since AND ts_ms < :until
                             GROUP BY session_key, ts_ms / 60000)
            """,
            {"since": since, "until": until},
        )
        self._set_meta(conn, "downsampled_until_ms", until)

    def insert_historical(self, rows: Iterable[dict], refresh: bool = False) -> tuple[int, int]:
        """Import finished sessions in short transactions. Returns (added, updated).

        With refresh, existing *finished* sessions get the fields the source provides overwritten.
        """
        added = updated = 0
        batch: list[dict] = []
        for row in rows:
            batch.append(row)
            if len(batch) >= BATCH_SIZE:
                a, u = self._insert_batch(batch, refresh)
                added, updated, batch = added + a, updated + u, []
        if batch:
            a, u = self._insert_batch(batch, refresh)
            added, updated = added + a, updated + u
        return added, updated

    def _insert_batch(self, batch: list[dict], refresh: bool, attempts: int = 5) -> tuple[int, int]:
        for attempt in range(1, attempts + 1):
            try:
                with self._lock:
                    if not self._ensure_schema():
                        raise sqlite3.OperationalError("schema not ready")
                    added = updated = 0
                    with self._write_tx() as conn:
                        for row in batch:
                            full = {c: 0 if rule in (_MAX, _IF_NONZERO) else "" for c, rule in _COLUMNS.items()}
                            full |= {"pid": 0, "is_daemon": 0, "context_pct": 0.0, "cur_cpu_pct": 0.0, "cur_mem_mb": 0.0, "tty": "hist", "status": "EXITED"}
                            full |= {k: v for k, v in row.items() if k in _COLUMNS}
                            full["name"], full["prompt_preview"] = full["name"][:80], full["prompt_preview"][:160]
                            full["last_seen_ms"] = full["ended_at_ms"]
                            if conn.execute(f"INSERT OR IGNORE {_INSERT_SQL}", full).rowcount > 0:
                                added += 1
                                continue
                            fields = [c for c in _REFRESHABLE if row.get(c) not in (None, "")]
                            if refresh and fields:
                                sets = ", ".join(f"{c} = :{c}" for c in fields)
                                updated += conn.execute(
                                    f"UPDATE sessions SET {sets} WHERE session_key = :session_key AND ended_at_ms > 0",
                                    {c: row[c] for c in (*fields, "session_key")},
                                ).rowcount
                return added, updated
            except sqlite3.OperationalError as exc:
                log.warning("backfill batch attempt %d/%d failed: %s", attempt, attempts, exc)
                if attempt < attempts:
                    time.sleep(1.0)
        raise RuntimeError(f"could not write to {self.db_path}: database stayed locked")

    def cleanup(self) -> tuple[Path, dict[str, int]]:
        """Back up the database, then delete finished rows that never identified a real session.

        Raises sqlite3.Error on failure: unlike the other methods this one is run by hand.
        """
        backup = self.db_path.with_name(f"{self.db_path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        with self._lock:
            if not self._ensure_schema():
                raise sqlite3.OperationalError("database not ready")
            target = sqlite3.connect(backup)
            try:
                self.conn.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError(f"backup {backup} failed verification")
            finally:
                target.close()
            deleted: dict[str, int] = {}
            with self._write_tx() as conn:
                # OpenCode rows keyed by pid held the sum of several sessions; real ids start with "ses_".
                where = "ended_at_ms > 0 AND (session_id = '' OR session_key GLOB 'opencode:[0-9]*')"
                for tool, count in conn.execute(f"SELECT tool, COUNT(*) FROM sessions WHERE {where} GROUP BY tool"):
                    deleted[tool] = count
                conn.execute(f"DELETE FROM sessions WHERE {where}")
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        return backup, deleted

    # -- reading -------------------------------------------------------------------------------

    def _read(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        with self._read_lock:
            try:
                return self._read_conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                log_limited(log, logging.WARNING, "read", "history read failed: %s", exc)
                return []

    def existing_keys(self) -> set[str]:
        return {r[0] for r in self._read("SELECT session_key FROM sessions")}

    def get_session(self, session_key: str) -> sqlite3.Row | None:
        rows = self._read("SELECT * FROM sessions WHERE session_key = ?", (session_key,))
        return rows[0] if rows else None

    def get_recent_history(self, limit: int = 100, tool: str = "", query: str = "") -> list[sqlite3.Row]:
        where, params = history_filter(tool=tool, query=query)
        return self._read(
            f"SELECT * FROM sessions WHERE {where} ORDER BY last_seen_ms DESC LIMIT ?", (*params, limit)
        )

    def get_summary_stats(self) -> dict[str, int | float]:
        rows = self._read(
            """
            SELECT COUNT(*) AS total_sessions,
                   COALESCE(SUM(ended_at_ms = 0), 0) AS active_sessions,
                   COALESCE(SUM(tokens_total), 0) AS total_tokens,
                   COALESCE(SUM(cost_usd), 0.0) AS total_cost
            FROM sessions
            """
        )
        return dict(rows[0]) if rows else {}
