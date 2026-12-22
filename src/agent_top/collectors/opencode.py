"""OpenCode session collector (process + ~/.local/share/opencode/opencode.db)."""

from __future__ import annotations

import os
import time
from pathlib import Path

from agent_top.collectors.proc_utils import (
    get_git_branch,
    query_foreign_db,
    read_direct_children,
    read_proc_cmdline,
    read_proc_cwd,
    read_proc_meta,
    read_proc_tty,
)
from agent_top.models import AgentSession
from agent_top.pricing import model_name

OPENCODE_DB = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "opencode" / "opencode.db"


def get_opencode_totals() -> dict[str, float | int]:
    """Return total cost and tokens from OpenCode session_v2 (at most one query every 30s)."""
    rows = query_foreign_db(
        OPENCODE_DB,
        """
        SELECT COUNT(*) AS cnt,
               COALESCE(SUM(cost), 0.0) AS cost,
               COALESCE(SUM(tokens_input + tokens_output), 0) AS tokens
        FROM session_v2
        WHERE time_archived IS NULL
        """,
        min_age_s=30.0,
    )
    return dict(rows[0]) if rows else {}


def _load_active_sessions() -> list[dict]:
    return query_foreign_db(
        OPENCODE_DB,
        """
        SELECT id, parent_id, directory, title, agent, model, cost,
               tokens_input, tokens_output, tokens_reasoning,
               tokens_cache_read, tokens_cache_write,
               time_created, time_updated, time_busy, time_idle, time_compacting
        FROM session_v2
        WHERE time_archived IS NULL
        ORDER BY time_updated DESC
        LIMIT 50
        """,
    )


def _is_busy(row: dict, now_ms: int) -> bool:
    return (row.get("time_busy") or 0) > (row.get("time_idle") or 0) and (
        now_ms - (row.get("time_updated") or 0)
    ) < 900_000


def _session_fields(row: dict) -> dict:
    """AgentSession fields taken from exactly one session_v2 row (never a sum over several)."""
    t_in, t_out = int(row.get("tokens_input") or 0), int(row.get("tokens_output") or 0)
    read, write = int(row.get("tokens_cache_read") or 0), int(row.get("tokens_cache_write") or 0)
    return {
        "session_key": f"opencode:{row['id']}",
        "session_id": str(row["id"]),
        "name": str(row.get("title") or row["id"])[:80],
        "model": model_name(row.get("model")),
        "cwd": str(row.get("directory") or ""),
        "started_at_ms": int(row.get("time_created") or 0),
        "tokens_in": t_in,
        "tokens_out": t_out,
        "tokens_cache": read + write,
        "tokens_cache_read": read,
        "tokens_cache_write": write,
        "tokens_total": t_in + t_out + read + write,
        "cost_usd": float(row.get("cost") or 0.0),
    }


def collect_opencode(pids: list[int]) -> list[AgentSession]:
    if not pids:
        return []
    sessions: list[AgentSession] = []
    db_sessions = _load_active_sessions()
    now_ms = int(time.time() * 1000)
    used: set[str] = set()
    daemons: list[AgentSession] = []

    for pid in pids:
        ppid, create_sec, uptime = read_proc_meta(pid)
        if uptime == 0.0 and ppid == 0:
            continue
        argv = read_proc_cmdline(pid)
        create_ms = int(create_sec * 1000)
        tty = read_proc_tty(pid)
        is_daemon = "serve" in argv or tty == "?"
        cwd = read_proc_cwd(pid)
        children = read_direct_children(pid)
        fields = {
            "session_key": f"opencode:pid:{pid}:{create_ms}",
            "name": f"opencode-{pid}",
            "model": "",
            "cwd": cwd,
            "started_at_ms": create_ms,
        }
        status = "DAEMON"
        if not is_daemon:
            # Rows are ordered by last update; one older than the process belongs to an earlier run.
            match = next(
                (
                    r
                    for r in db_sessions
                    if r["id"] not in used
                    and r.get("directory") == cwd
                    and (r.get("time_updated") or 0) >= create_ms - 60_000
                ),
                None,
            )
            if match:
                used.add(match["id"])
                fields = _session_fields(match)
            status = "BUSY" if children or (match and _is_busy(match, now_ms)) else "IDLE"
        session = AgentSession(
            tool="opencode",
            pid=pid,
            ppid=ppid,
            tty=tty,
            status=status,
            effort="",
            git_branch=get_git_branch(fields["cwd"]),
            cpu_pct=0.0,
            mem_mb=0.0,
            uptime_sec=uptime,
            cmdline=" ".join(argv)[:240],
            is_daemon=is_daemon,
            children=children,
            **fields,
        )
        sessions.append(session)
        if is_daemon:
            daemons.append(session)

    if daemons:
        # A daemon serves many sessions: list each busy one under it, with its own numbers.
        daemon = daemons[0]
        busy = [r for r in db_sessions if r["id"] not in used and _is_busy(r, now_ms)]
        for d in daemons:
            d.name = "opencode serve"
        if busy:
            daemon.name = f"opencode serve ({len(busy)} busy)"
        for row in busy:
            fields = _session_fields(row)
            sessions.append(
                AgentSession(
                    tool="opencode",
                    pid=daemon.pid,
                    ppid=daemon.ppid,
                    tty=daemon.tty,
                    status="BUSY",
                    effort="",
                    git_branch=get_git_branch(fields["cwd"]),
                    cpu_pct=0.0,
                    mem_mb=0.0,
                    uptime_sec=max(0.0, (now_ms - fields["started_at_ms"]) / 1000),
                    parent_id=daemon.session_key,
                    cmdline=daemon.cmdline,
                    shares_parent_process=True,
                    **fields,
                )
            )
    return sessions
