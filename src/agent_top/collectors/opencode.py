"""OpenCode session collector (process + ~/.local/share/opencode/opencode.db)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import psutil

from agent_top.collectors.proc_utils import (
    ProcessTreeTracker,
    get_git_branch,
    open_sqlite_ro,
    read_proc_cwd,
    read_proc_tty,
)
from agent_top.models import AgentSession

OPENCODE_DB = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "opencode" / "opencode.db"


def get_opencode_totals() -> dict[str, float | int]:
    """Return total cost and tokens from OpenCode session_v2."""
    conn = open_sqlite_ro(OPENCODE_DB)
    if conn is None:
        return {}
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(cost), 0.0) AS cost,
                   COALESCE(SUM(tokens_input + tokens_output), 0) AS tokens
            FROM session_v2
            WHERE time_archived IS NULL
            """
        ).fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}
    finally:
        conn.close()


def _load_active_sessions() -> list[dict]:
    conn = open_sqlite_ro(OPENCODE_DB)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT id, parent_id, directory, title, agent, model, cost,
                   tokens_input, tokens_output, tokens_reasoning,
                   tokens_cache_read, tokens_cache_write,
                   time_created, time_updated, time_busy, time_idle, time_compacting
            FROM session_v2
            WHERE time_archived IS NULL
            ORDER BY time_updated DESC
            LIMIT 10
            """
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def collect_opencode(tracker: ProcessTreeTracker, procs: list[psutil.Process]) -> list[AgentSession]:
    sessions: list[AgentSession] = []
    db_sessions = _load_active_sessions()
    now_ms = int(time.time() * 1000)

    for proc in procs:
        try:
            pid = proc.pid
            ppid = proc.ppid()
            argv = proc.cmdline()
            create_ms = int(proc.create_time() * 1000)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

        tty = read_proc_tty(proc)
        cmd_str = " ".join(argv)
        is_daemon = "serve" in argv or tty == "?"
        cwd = read_proc_cwd(proc)
        cpu_pct, mem_mb, uptime, children = tracker.measure_tree(pid)

        latest = db_sessions[0] if db_sessions else {}
        busy_sessions = [
            s for s in db_sessions
            if (s.get("time_busy") or 0) > (s.get("time_idle") or 0)
            and (now_ms - (s.get("time_updated") or 0)) < 900_000
        ]

        if is_daemon:
            name = f"opencode serve ({len(busy_sessions)} busy)" if busy_sessions else "opencode serve"
            status = "BUSY" if busy_sessions else "DAEMON"
            model = str(busy_sessions[0].get("model") or "") if busy_sessions else ""
        else:
            name = str(latest.get("title") or f"opencode-{pid}")
            status = "BUSY" if (cpu_pct >= 2.0 or children) else "IDLE"
            model = str(latest.get("model") or "")

        t_in = sum(int(s.get("tokens_input") or 0) for s in busy_sessions)
        t_out = sum(int(s.get("tokens_output") or 0) for s in busy_sessions)
        t_cache = sum(int(s.get("tokens_cache_read") or 0) + int(s.get("tokens_cache_write") or 0) for s in busy_sessions)
        cost = sum(float(s.get("cost") or 0.0) for s in busy_sessions)

        sessions.append(
            AgentSession(
                session_key=f"opencode:{pid}",
                tool="opencode",
                pid=pid,
                ppid=ppid,
                tty=tty,
                status=status,
                name=name[:80],
                model=model,
                effort="",
                cwd=cwd,
                git_branch=get_git_branch(cwd),
                cpu_pct=cpu_pct,
                mem_mb=mem_mb,
                uptime_sec=uptime,
                tokens_in=t_in,
                tokens_out=t_out,
                tokens_cache=t_cache,
                tokens_total=t_in + t_out + t_cache,
                cost_usd=cost,
                session_id=str(busy_sessions[0].get("id") or "") if busy_sessions else "",
                cmdline=cmd_str[:240],
                is_daemon=is_daemon,
                started_at_ms=create_ms,
                children=children,
                cpu_history=tracker.get_history(pid),
            )
        )
    return sessions
