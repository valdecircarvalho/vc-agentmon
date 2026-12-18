"""Codex CLI session collector (/proc + ~/.codex/state_5.sqlite)."""

from __future__ import annotations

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

CODEX_STATE_DB = Path.home() / ".codex" / "state_5.sqlite"


def _load_recent_threads() -> list[dict]:
    conn = open_sqlite_ro(CODEX_STATE_DB)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT id, cwd, title, first_user_message, model, reasoning_effort,
                   tokens_used, git_branch, created_at_ms, updated_at_ms, name
            FROM threads
            WHERE archived = 0
            ORDER BY updated_at_ms DESC
            LIMIT 100
            """
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def collect_codex(tracker: ProcessTreeTracker, procs: list[psutil.Process]) -> list[AgentSession]:
    threads = _load_recent_threads()
    used_thread_ids: set[str] = set()
    sessions: list[AgentSession] = []

    # Process interactive TTY sessions first so they claim their matching thread
    ordered_procs = sorted(procs, key=lambda p: (read_proc_tty(p) == "?", p.pid))

    for proc in ordered_procs:
        try:
            pid = proc.pid
            ppid = proc.ppid()
            argv = proc.cmdline()
            create_ms = int(proc.create_time() * 1000)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

        tty = read_proc_tty(proc)
        cmd_str = " ".join(argv)
        is_daemon = tty == "?" or "app-server" in cmd_str or "code-mode-host" in cmd_str
        cwd = read_proc_cwd(proc)

        cpu_pct, mem_mb, uptime, children = tracker.measure_tree(pid)

        matched: dict | None = None
        if not is_daemon and threads:
            # Match by cwd and closest created_at_ms to process create_time
            candidates = [
                t for t in threads if t["id"] not in used_thread_ids and t.get("cwd") == cwd
            ]
            if not candidates:
                candidates = [t for t in threads if t["id"] not in used_thread_ids]
            if candidates:
                matched = min(
                    candidates,
                    key=lambda t: abs(int(t.get("created_at_ms") or 0) - create_ms),
                )
                used_thread_ids.add(matched["id"])

        if is_daemon:
            if "pid-update-loop" in cmd_str:
                name = "codex-daemon-watcher"
            elif "managed-daemon" in cmd_str:
                name = "codex-app-server"
            elif "code-mode-host" in cmd_str:
                name = "codex-code-mode-host"
            else:
                name = "codex-daemon"
            status = "DAEMON"
        else:
            name = (
                (matched.get("name") or matched.get("title") or matched.get("first_user_message"))
                if matched
                else ""
            ) or f"codex-{pid}"
            status = "BUSY" if (cpu_pct >= 2.0 or children) else "IDLE"

        session_id = str(matched.get("id", "")) if matched else ""
        tokens_total = int(matched.get("tokens_used") or 0) if matched else 0

        sessions.append(
            AgentSession(
                session_key=f"codex:{session_id or pid}",
                tool="codex",
                pid=pid,
                ppid=ppid,
                tty=tty,
                status=status,
                name=str(name).splitlines()[0][:80],
                model=str(matched.get("model") or "") if matched else "",
                effort=str(matched.get("reasoning_effort") or "") if matched else "",
                cwd=cwd,
                git_branch=str((matched.get("git_branch") if matched else "") or get_git_branch(cwd)),
                cpu_pct=cpu_pct,
                mem_mb=mem_mb,
                uptime_sec=uptime,
                tokens_total=tokens_total,
                session_id=session_id,
                prompt_preview=str(matched.get("first_user_message") or "")[:160] if matched else "",
                cmdline=cmd_str[:240],
                is_daemon=is_daemon,
                started_at_ms=create_ms,
                updated_at_ms=int(matched.get("updated_at_ms") or 0) if matched else 0,
                children=children,
                cpu_history=tracker.get_history(pid),
            )
        )
    return sessions
