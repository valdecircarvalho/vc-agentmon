"""Claude Code session collector (~/.claude/sessions/*.json + incremental JSONL usage)."""

from __future__ import annotations

import glob
import json
import re
import time
from collections import OrderedDict
from pathlib import Path

from agent_top.collectors.jsonl_tail import JsonlTailCache
from agent_top.collectors.proc_utils import (
    get_git_branch,
    read_direct_children,
    read_proc_cmdline,
    read_proc_cwd,
    read_proc_meta,
    read_proc_tty,
)
from agent_top.models import AgentSession
from agent_top.pricing import context_window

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


def new_jsonl_state() -> dict:
    return {
        "in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "ctx": 0,
        "model": "", "prompt": "", "action": "", "mtime": 0.0, "usage_by_id": OrderedDict(),
    }  # fmt: skip


_JSONL_CACHE = JsonlTailCache(new_jsonl_state)
_PATH_CACHE: dict[str, tuple[float, Path | None]] = {}


def find_claude_jsonl(cwd: str, session_id: str) -> Path | None:
    """Locate a transcript: by the known directory encoding, else by its unique session id."""
    if not session_id:
        return None
    now = time.monotonic()
    cached = _PATH_CACHE.get(session_id)
    if cached and (now - cached[0] < 30.0 if cached[1] is None else cached[1].exists()):
        return cached[1]
    path: Path | None = PROJECTS_DIR / re.sub(r"[/.]", "-", cwd) / f"{session_id}.jsonl"
    if not path.exists():
        path = next(PROJECTS_DIR.glob(f"*/{glob.escape(session_id)}.jsonl"), None)
    if len(_PATH_CACHE) > 1024:
        _PATH_CACHE.clear()
    _PATH_CACHE[session_id] = (now, path)
    return path


def add_usage(state: dict, msg: dict) -> None:
    """Accumulate model and tokens from one transcript message.

    Claude Code writes one line per content block, repeating the message id and its usage, so only
    what exceeds the usage already counted for that id is added.
    """
    model = msg.get("model")
    if model and model != "<synthetic>":
        state["model"] = str(model)
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return
    fields = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    current = tuple(int(usage.get(f) or 0) for f in fields)
    seen: OrderedDict = state["usage_by_id"]
    msg_id = msg.get("id")
    counted = seen.get(msg_id, (0, 0, 0, 0)) if msg_id else (0, 0, 0, 0)
    for key, new, old in zip(("in", "out", "cache_read", "cache_write"), current, counted, strict=True):
        state[key] += max(0, new - old)
    if msg_id:
        seen[msg_id] = tuple(map(max, current, counted))
        seen.move_to_end(msg_id)
        if len(seen) > 512:
            seen.popitem(last=False)
    context = current[0] + current[2] + current[3]
    if context > 0:
        state["ctx"] = context


def first_prompt_line(content: object) -> str:
    """First line of the user's text in a message, ignoring tool results."""
    texts = [content] if isinstance(content, str) else []
    if isinstance(content, list):
        texts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return next((t.strip().splitlines()[0][:160] for t in texts if t.strip()), "")


def _read_jsonl_incremental(cwd: str, session_id: str) -> dict:
    path = find_claude_jsonl(cwd, session_id)
    if path is None:
        return {}
    try:
        state, objects = _JSONL_CACHE.advance(path)
    except OSError:
        return {}
    for obj in objects:
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if obj.get("type") == "user":
            prompt = first_prompt_line(content)
            if prompt:
                state["prompt"] = state["prompt"] or prompt
                state["action"] = "user prompt"
            elif isinstance(content, list):
                state["action"] = "tool result"
        elif obj.get("type") == "assistant" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    kind = block.get("type")
                    if kind == "tool_use":
                        state["action"] = f"tool:{block.get('name', '?')}"
                    elif kind in ("thinking", "text"):
                        state["action"] = "thinking" if kind == "thinking" else "reply"
        add_usage(state, msg)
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
        ppid, create_sec, uptime = read_proc_meta(pid)
        if uptime == 0.0 and ppid == 0:
            continue
        argv = read_proc_cmdline(pid)
        create_ms = int(create_sec * 1000)

        meta: dict = {}
        meta_file = SESSIONS_DIR / f"{pid}.json"
        if meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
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
        cache_read = int(jstats.get("cache_read", 0))
        cache_write = int(jstats.get("cache_write", 0))
        tokens_cache = cache_read + cache_write
        # The transcript has the exact model; the flag may be just an alias such as "opus".
        model_name = str(jstats.get("model") or flag_model)
        ctx_tokens = int(jstats.get("ctx", 0))
        ctx_pct = min(100.0, round((ctx_tokens / context_window(model_name)) * 100.0, 1)) if ctx_tokens else 0.0

        sessions.append(
            AgentSession(
                session_key=f"claude:{session_id}" if session_id else f"claude:pid:{pid}:{create_ms}",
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
                tokens_cache_read=cache_read,
                tokens_cache_write=cache_write,
                tokens_total=tokens_in + tokens_out + tokens_cache,
                context_pct=ctx_pct,
                last_action=last_act,
                session_id=session_id,
                prompt_preview=str(jstats.get("prompt", "")),
                cmdline=" ".join(argv)[:240],
                started_at_ms=int(meta.get("startedAt") or create_ms),
                updated_at_ms=int(meta.get("updatedAt", 0) or 0),
                children=children,
            )
        )
    return sessions
