"""Antigravity CLI (agy) session collector (/proc/<pid>/fd presence lock + conversation_summaries.db)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from agent_top.collectors.proc_utils import (
    get_git_branch,
    open_sqlite_ro,
    read_direct_children,
    read_proc_cmdline,
    read_proc_cwd,
    read_proc_meta,
    read_proc_tty,
)
from agent_top.models import AgentSession

AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"
AGY_DB = AGY_DIR / "conversation_summaries.db"
AGY_HISTORY = AGY_DIR / "history.jsonl"
PRESENCE_MARKER = "/presence/"

_AGY_HIST_CACHE: tuple[float, dict[str, str]] = (0.0, {})


def _load_latest_prompts() -> dict[str, str]:
    """Return {conversation_id: latest_prompt} from agy history.jsonl (mtime-cached)."""
    global _AGY_HIST_CACHE
    if not AGY_HISTORY.exists():
        return {}
    try:
        mtime = AGY_HISTORY.stat().st_mtime
        if mtime == _AGY_HIST_CACHE[0]:
            return _AGY_HIST_CACHE[1]
        prompts: dict[str, str] = {}
        with AGY_HISTORY.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cid = obj.get("conversationId")
                disp = (obj.get("display") or "").strip()
                if cid and disp:
                    prompts[str(cid)] = disp.replace("\n", " ")[:160]
        _AGY_HIST_CACHE = (mtime, prompts)
        return prompts
    except OSError:
        return {}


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


def collect_agy(pids: list[int]) -> list[AgentSession]:
    pid_to_conv: dict[int, str] = {pid: _find_presence_conv_id(pid) for pid in pids}
    summaries = _load_summaries([cid for cid in pid_to_conv.values() if cid])
    latest_prompts = _load_latest_prompts()
    sessions: list[AgentSession] = []

    for pid in pids:
        ppid, create_sec, uptime = read_proc_meta(pid)
        if uptime == 0.0 and ppid == 0:
            continue
        argv = read_proc_cmdline(pid)
        create_ms = int(create_sec * 1000)

        conv_id = pid_to_conv.get(pid, "")
        meta = summaries.get(conv_id, {})
        cwd = read_proc_cwd(pid)
        children = read_direct_children(pid)

        not_idle = bool(meta.get("not_fully_idle"))
        raw_status = str(meta.get("status") or "").upper()
        if not_idle or "RUNNING" in raw_status or children:
            status = "BUSY"
        else:
            status = "IDLE"

        title = str(meta.get("title") or meta.get("agent_name") or f"agy-{pid}")

        prompt = latest_prompts.get(conv_id) or str(meta.get("preview") or "")[:160]

        sessions.append(
            AgentSession(
                session_key=f"agy:{conv_id or pid}",
                tool="agy",
                pid=pid,
                ppid=ppid,
                tty=read_proc_tty(pid),
                status=status,
                name=title.splitlines()[0][:80],
                model="",
                effort="",
                cwd=cwd,
                git_branch=get_git_branch(cwd),
                cpu_pct=0.0,
                mem_mb=0.0,
                uptime_sec=uptime,
                step_count=int(meta.get("step_count") or 0),
                session_id=conv_id,
                parent_id=str(meta.get("parent_conversation_id") or ""),
                prompt_preview=prompt,
                cmdline=" ".join(argv)[:240],
                started_at_ms=create_ms,
                children=children,
            )
        )
    return sessions
