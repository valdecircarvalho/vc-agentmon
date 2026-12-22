"""Read recent conversation turns for Claude, Codex, and Agy sessions."""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
from pathlib import Path

from agent_top.collectors.agy import AGY_DB, AGY_HISTORY
from agent_top.collectors.opencode import OPENCODE_DB
from agent_top.collectors.proc_utils import open_sqlite_ro
from agent_top.models import AgentSession


def build_resume_command(tool: str, session_id: str, cwd: str, account: str = "") -> str:
    """Build a shell-ready resume command for claude, codex, agy, or opencode."""
    cd_part = f"cd {shlex.quote(cwd)} && " if cwd else ""
    sid = shlex.quote(session_id) if session_id else ""
    if tool == "claude":
        return f"{cd_part}claude --resume {sid}" if sid else f"{cd_part}claude --continue"
    if tool == "codex":
        env = f"CODEX_HOME={shlex.quote(str(Path.home() / f'.codex-{account}'))} " if account and account != "default" else ""
        return f"{cd_part}{env}codex resume {sid}" if sid else f"{cd_part}{env}codex resume"
    if tool == "agy":
        return f"{cd_part}agy --conversation {sid}" if sid else f"{cd_part}agy --continue"
    if tool == "opencode":
        return f"{cd_part}opencode -s {sid}" if sid else f"{cd_part}opencode -c"
    return f"{cd_part}{tool}"


def _tail_lines(path: Path, max_bytes: int = 250_000) -> list[str]:
    if not path.exists():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial line
            return fh.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []


def read_recent_turns(session: AgentSession, limit: int = 12) -> list[tuple[str, str]]:
    """Return list of (role_label, text_snippet) for the selected session."""
    if session.tool == "claude" and session.session_id and session.cwd:
        encoded = re.sub(r"[/.]", "-", session.cwd)
        jpath = Path.home() / ".claude" / "projects" / encoded / f"{session.session_id}.jsonl"
        turns: list[tuple[str, str]] = []
        for line in _tail_lines(jpath):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            otype = obj.get("type")
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if otype == "user":
                if isinstance(content, str) and content.strip():
                    turns.append(("USER", content.strip().replace("\n", " ")[:240]))
                elif isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                            turns.append(("USER", b["text"].strip().replace("\n", " ")[:240]))
            elif otype == "assistant" and isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_use":
                        turns.append(("TOOL", f"{b.get('name', '?')}"))
                    elif bt == "text" and b.get("text", "").strip():
                        turns.append(("ASSISTANT", b["text"].strip().replace("\n", " ")[:240]))
        return turns[-limit:]

    if session.tool == "codex" and session.session_id:
        acct = session.account
        home = Path.home() / (".codex" if acct in ("", "default") else f".codex-{acct}")
        conn = open_sqlite_ro(home / "state_5.sqlite", timeout_s=1.0)
        rpath_str = ""
        if conn:
            try:
                row = conn.execute("SELECT rollout_path FROM threads WHERE id = ?", (session.session_id,)).fetchone()
                if row:
                    rpath_str = str(row["rollout_path"] or "")
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        if rpath_str:
            turns = []
            for line in _tail_lines(Path(rpath_str)):
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if obj.get("type") == "event_msg":
                    pt = payload.get("type")
                    if pt == "user_message" and payload.get("message"):
                        turns.append(("USER", str(payload["message"]).replace("\n", " ")[:240]))
                    elif pt == "agent_message" and payload.get("message"):
                        turns.append(("ASSISTANT", str(payload["message"]).replace("\n", " ")[:240]))
                elif obj.get("type") == "response_item":
                    pt = payload.get("type")
                    if pt in ("function_call", "custom_tool_call"):
                        turns.append(("TOOL", str(payload.get("name", "?"))))
                    elif pt == "message":
                        role = payload.get("role")
                        if role in ("user", "assistant"):
                            label = "USER" if role == "user" else "ASSISTANT"
                            for blk in (payload.get("content") or []):
                                if isinstance(blk, dict) and blk.get("text"):
                                    txt = str(blk["text"]).strip().replace("\n", " ")
                                    # Skip huge system/AGENTS.md injections
                                    if txt and not txt.startswith("# AGENTS.md") and not txt.startswith("<environment_context>"):
                                        turns.append((label, txt[:300]))
            return turns[-limit:]

    if session.tool == "opencode" and session.session_id:
        conn = open_sqlite_ro(OPENCODE_DB, timeout_s=1.0)
        if conn:
            try:
                rows = conn.execute(
                    """
                    SELECT m.type AS mtype, p.type AS ptype, p.data AS pdata
                    FROM session_message m
                    LEFT JOIN session_part p ON p.message_id = m.id
                    WHERE m.session_id = ?
                    ORDER BY m.time_created ASC, p.ordinal ASC
                    """,
                    (session.session_id,),
                ).fetchall()
                turns = []
                for r in rows:
                    mtype = str(r["mtype"] or "").upper()
                    role = "USER" if "USER" in mtype else ("ASSISTANT" if "ASSIST" in mtype else mtype or "MSG")
                    pdata = r["pdata"]
                    if pdata:
                        try:
                            po = json.loads(pdata)
                            txt = po.get("text") or po.get("tool") or po.get("name") or ""
                            if txt:
                                turns.append((role, str(txt).strip().replace("\n", " ")[:300]))
                        except Exception:
                            pass
                if turns:
                    return turns[-limit:]
            except sqlite3.Error:
                pass
            finally:
                conn.close()

    if session.tool == "agy" and session.session_id:
        turns: list[tuple[str, str]] = []
        conn = open_sqlite_ro(AGY_DB, timeout_s=1.0)
        if conn:
            try:
                row = conn.execute(
                    "SELECT title, step_count, status FROM conversation_summaries WHERE conversation_id = ?",
                    (session.session_id,),
                ).fetchone()
                if row:
                    turns.append(("TITLE", str(row["title"] or "-")))
                    turns.append(("STATUS", f"{row['status']} ({row['step_count']} steps)"))
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        if AGY_HISTORY.exists():
            try:
                with AGY_HISTORY.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if session.session_id not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("conversationId") == session.session_id and obj.get("display"):
                            turns.append(("USER", str(obj["display"]).strip()[:400]))
            except OSError:
                pass
        if turns:
            return turns[-limit:]

    if session.prompt_preview:
        return [("PROMPT", session.prompt_preview)]
    return [("INFO", "No transcript turns found for this session.")]
