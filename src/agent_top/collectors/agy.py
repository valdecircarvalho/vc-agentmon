"""Antigravity CLI (agy) session collector (/proc/<pid>/fd presence lock + conversation_summaries.db)."""

from __future__ import annotations

import os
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

AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"
AGY_DB = AGY_DIR / "conversation_summaries.db"
PRESENCE_MARKER = "/presence/"


def _find_presence_conv_id(pid: int) -> str:
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
                if PRESENCE_MARKER in target and target.endswith(".lock"):
                    return Path(target).stem
            except OSError:
                continue
    except OSError:
        pass
    return ""


def _load_summaries(conv_ids: list[str]) -> dict[str, dict]:
    if not conv_ids:
        return {}
    conn = open_sqlite_ro(AGY_DB)
    if conn is None:
        return {}
    try:
        placeholders = ",".join("?" for _ in conv_ids)
        rows = conn.execute(
            f"""
            SELECT conversation_id, title, preview, step_count, last_modified_time,
                   status, agent_name, parent_conversation_id, not_fully_idle, killed
            FROM conversation_summaries
            WHERE conversation_id IN ({placeholders})
            """,
            conv_ids,
        ).fetchall()
        return {str(r["conversation_id"]): dict(r) for r in rows}
    except Exception:
        return {}
    finally:
        conn.close()


def collect_agy(tracker: ProcessTreeTracker, procs: list[psutil.Process]) -> list[AgentSession]:
    pid_to_conv: dict[int, str] = {}
    for proc in procs:
        pid_to_conv[proc.pid] = _find_presence_conv_id(proc.pid)

    summaries = _load_summaries([cid for cid in pid_to_conv.values() if cid])
    sessions: list[AgentSession] = []

    for proc in procs:
        try:
            pid = proc.pid
            ppid = proc.ppid()
            argv = proc.cmdline()
            create_ms = int(proc.create_time() * 1000)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

        conv_id = pid_to_conv.get(pid, "")
        meta = summaries.get(conv_id, {})
        cwd = read_proc_cwd(proc)
        cpu_pct, mem_mb, uptime, children = tracker.measure_tree(pid)

        not_idle = bool(meta.get("not_fully_idle"))
        raw_status = str(meta.get("status") or "").upper()
        if not_idle or "RUNNING" in raw_status or cpu_pct >= 2.0 or children:
            status = "BUSY"
        else:
            status = "IDLE"

        title = str(meta.get("title") or meta.get("agent_name") or f"agy-{pid}")

        sessions.append(
            AgentSession(
                session_key=f"agy:{conv_id or pid}",
                tool="agy",
                pid=pid,
                ppid=ppid,
                tty=read_proc_tty(proc),
                status=status,
                name=title.splitlines()[0][:80],
                model="",
                effort="",
                cwd=cwd,
                git_branch=get_git_branch(cwd),
                cpu_pct=cpu_pct,
                mem_mb=mem_mb,
                uptime_sec=uptime,
                step_count=int(meta.get("step_count") or 0),
                session_id=conv_id,
                parent_id=str(meta.get("parent_conversation_id") or ""),
                prompt_preview=str(meta.get("preview") or "")[:160],
                cmdline=" ".join(argv)[:240],
                started_at_ms=create_ms,
                children=children,
                cpu_history=tracker.get_history(pid),
            )
        )
    return sessions
