"""Claude Code session collector (~/.claude/sessions/*.json + incremental JSONL usage)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from agent_top.collectors.proc_utils import (
    get_git_branch,
    read_direct_children,
    read_proc_cmdline,
    read_proc_cwd,
    read_proc_meta,
    read_proc_tty,
)
from agent_top.models import AgentSession

CLAUDE_DIR = Path.home() / ".claude"
SESSIONS_DIR = CLAUDE_DIR / "sessions"
PROJECTS_DIR = CLAUDE_DIR / "projects"
CLAUDE_QUOTA_FILE = Path.home() / ".cache" / "vcagentmon" / "claude-quota.txt"


def get_claude_quota() -> dict[str, dict]:
    """Read cached Claude rate_limits written by ~/.claude/statusline.sh."""
    if not CLAUDE_QUOTA_FILE.exists():
        return {}
    try:
        raw = CLAUDE_QUOTA_FILE.read_text(encoding="utf-8", errors="ignore").strip()
        if not raw or "\t" not in raw:
            return {}
        _, limits_str = raw.split("\t", 1)
        out: dict[str, dict] = {}
        for item in limits_str.split():
            parts = item.split("|")
            if len(parts) < 2:
                continue
            key = parts[0].lower()
            try:
                used = float(parts[1])
            except ValueError:
                continue
            rem = max(0, min(100, 100 - int(round(used))))
            label = "5h" if ("five" in key or "5h" in key) else ("7d" if ("seven" in key or "7d" in key or "week" in key) else key)
            out[f"{label}_rem"] = rem
            if len(parts) >= 3 and parts[2]:
                try:
                    out[f"{label}_reset"] = int(float(parts[2]))
                except ValueError:
                    pass
        # Normalize into flat dict like {"5h_rem": 88, "5h_reset": ..., "7d_rem": ...}
        return out
    except OSError:
        return {}

# Cache incremental JSONL state: {path: {"offset": int, "in": int, "out": int, "cache": int, "ctx": int, "model": str, "prompt": str, "action": str}}
_JSONL_CACHE: dict[Path, dict] = {}


def _encode_cwd(cwd: str) -> str:
    return re.sub(r"[/.]", "-", cwd)


def _context_window_for(model: str) -> int:
    m = model.lower()
    if "1m" in m or "opus-4-6" in m or "sonnet-4-6" in m:
        return 1_000_000
    return 200_000


def _read_jsonl_incremental(cwd: str, session_id: str) -> dict:
    if not cwd or not session_id:
        return {}
    jsonl_path = PROJECTS_DIR / _encode_cwd(cwd) / f"{session_id}.jsonl"
    if not jsonl_path.exists():
        return {}

    state = _JSONL_CACHE.setdefault(
        jsonl_path,
        {"offset": 0, "in": 0, "out": 0, "cache": 0, "ctx": 0, "model": "", "prompt": "", "action": ""},
    )
    try:
        size = jsonl_path.stat().st_size
        if size < state["offset"]:
            state["offset"] = 0
            state["in"] = state["out"] = state["cache"] = state["ctx"] = 0
        if size == state["offset"]:
            return state

        with jsonl_path.open("r", encoding="utf-8", errors="ignore") as fh:
            fh.seek(state["offset"])
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                otype = obj.get("type")
                if otype == "user":
                    msg = obj.get("message", {})
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, str) and content.strip():
                        if not state["prompt"]:
                            state["prompt"] = content.strip().splitlines()[0][:160]
                        state["action"] = "user prompt"
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict):
                                btype = block.get("type")
                                if btype == "tool_result":
                                    state["action"] = "tool result"
                                elif btype == "text":
                                    txt = block.get("text", "").strip()
                                    if txt and not state["prompt"]:
                                        state["prompt"] = txt.splitlines()[0][:160]
                                        state["action"] = "user prompt"
                                        break

                msg = obj.get("message")
                if isinstance(msg, dict):
                    if msg.get("model"):
                        state["model"] = str(msg["model"])
                    content = msg.get("content")
                    if otype == "assistant" and isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict):
                                btype = block.get("type")
                                if btype == "tool_use":
                                    state["action"] = f"tool:{block.get('name', '?')}"
                                elif btype == "thinking":
                                    state["action"] = "thinking"
                                elif btype == "text":
                                    state["action"] = "reply"
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        u_in = int(usage.get("input_tokens", 0) or 0)
                        u_out = int(usage.get("output_tokens", 0) or 0)
                        u_cr = int(usage.get("cache_read_input_tokens", 0) or 0)
                        u_cc = int(usage.get("cache_creation_input_tokens", 0) or 0)
                        state["in"] += u_in
                        state["out"] += u_out
                        state["cache"] += u_cr + u_cc
                        if (u_in + u_cr + u_cc) > 0:
                            state["ctx"] = u_in + u_cr + u_cc
            state["offset"] = fh.tell()
            state["mtime"] = jsonl_path.stat().st_mtime
    except OSError:
        pass
    return state


def _parse_cmdline_flags(argv: list[str]) -> tuple[str, str, str]:
    """Extract (--model, --effort, -n name) from claude argv."""
    model = ""
    effort = ""
    name = ""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--model" and i + 1 < len(argv):
            model = argv[i + 1]
            i += 2
        elif arg == "--effort" and i + 1 < len(argv):
            effort = argv[i + 1]
            i += 2
        elif arg in ("-n", "--name") and i + 1 < len(argv):
            name = argv[i + 1]
            i += 2
        else:
            i += 1
    return model, effort, name


def collect_claude(pids: list[int]) -> list[AgentSession]:
    sessions: list[AgentSession] = []
    now = time.time()
    for pid in pids:
        ppid, _, uptime = read_proc_meta(pid)
        if uptime == 0.0 and ppid == 0:
            continue
        argv = read_proc_cmdline(pid)

        meta: dict = {}
        meta_file = SESSIONS_DIR / f"{pid}.json"
        if meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {}

        flag_model, flag_effort, flag_name = _parse_cmdline_flags(argv)
        session_id = str(meta.get("sessionId", ""))
        cwd = str(meta.get("cwd") or read_proc_cwd(pid))
        name = str(meta.get("name") or flag_name or "")
        raw_status = str(meta.get("status") or "").upper()

        children = read_direct_children(pid)
        jstats = _read_jsonl_incremental(cwd, session_id)
        recently_active = (now - float(jstats.get("mtime") or 0)) < 10.0

        if not name:
            name = jstats.get("prompt") or Path(cwd).name or f"claude-{pid}"

        last_act = str(jstats.get("action", ""))
        if raw_status in ("BUSY", "RUNNING", "THINKING", "TOOL"):
            status = "BUSY"
        elif raw_status == "SHELL":
            status = "BUSY" if (children or recently_active) else "SHELL"
        elif children or recently_active:
            status = "BUSY"
        elif last_act == "reply" or last_act.startswith("tool:"):
            status = "WAIT"
        else:
            status = "IDLE"

        tokens_in = int(jstats.get("in", 0))
        tokens_out = int(jstats.get("out", 0))
        tokens_cache = int(jstats.get("cache", 0))
        model_name = flag_model or str(jstats.get("model", ""))
        ctx_tokens = int(jstats.get("ctx", 0))
        ctx_pct = min(100.0, round((ctx_tokens / _context_window_for(model_name)) * 100.0, 1)) if ctx_tokens else 0.0

        sessions.append(
            AgentSession(
                session_key=f"claude:{session_id or pid}",
                tool="claude",
                pid=pid,
                ppid=ppid,
                tty=read_proc_tty(pid),
                status=status,
                name=name,
                model=model_name,
                effort=flag_effort,
                cwd=cwd,
                git_branch=get_git_branch(cwd),
                cpu_pct=0.0,
                mem_mb=0.0,
                uptime_sec=uptime,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_cache=tokens_cache,
                tokens_total=tokens_in + tokens_out + tokens_cache,
                context_pct=ctx_pct,
                last_action=last_act,
                session_id=session_id,
                prompt_preview=str(jstats.get("prompt", "")),
                cmdline=" ".join(argv)[:240],
                started_at_ms=int(meta.get("startedAt", 0) or 0),
                updated_at_ms=int(meta.get("updatedAt", 0) or 0),
                children=children,
            )
        )
    return sessions
