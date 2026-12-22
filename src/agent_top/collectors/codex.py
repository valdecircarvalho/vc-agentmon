"""Codex CLI session collector (/proc + multi-account CODEX_HOME + rollout JSONL)."""

from __future__ import annotations

import functools
import json
import os
import threading
import time
from pathlib import Path

from agent_top.collectors.proc_utils import (
    get_git_branch,
    query_foreign_db,
    read_direct_children,
    read_proc_cmdline,
    read_proc_cwd,
    read_proc_env_var,
    read_proc_meta,
    read_proc_tty,
)
from agent_top.models import AgentSession

DEFAULT_CODEX_HOME = Path.home() / ".codex"

# Incremental rollout cache: {path: {"offset": int, "in": int, "out": int, "cache": int, "ctx_pct": float, "action": str}}
_ROLLOUT_CACHE: dict[Path, dict] = {}

# Latest rate_limits per Codex account: {account: {"5h_rem": int, "5h_reset": int, "7d_rem": int, "7d_reset": int}}
CODEX_RATE_LIMITS: dict[str, dict] = {}
_QUOTA_SCAN_CACHE: dict[Path, float] = {}
_QUOTA_LAST_SCAN_TS: float = 0.0

# The collector thread and the HTTP threads share the state above.
_STATE_LOCK = threading.RLock()


def _synchronized(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _STATE_LOCK:
            return fn(*args, **kwargs)

    return wrapper


def _newest_rollout_fast(sess_dir: Path) -> Path | None:
    """Walk only the newest YYYY/MM/DD directory instead of full rglob."""
    try:
        years = sorted((d for d in sess_dir.iterdir() if d.is_dir()), reverse=True)
        for y in years[:2]:
            months = sorted((d for d in y.iterdir() if d.is_dir()), reverse=True)
            for m in months[:2]:
                days = sorted((d for d in m.iterdir() if d.is_dir()), reverse=True)
                for day in days[:2]:
                    with os.scandir(day) as it:
                        files = [
                            (e.stat().st_mtime, e.path)
                            for e in it
                            if e.name.startswith("rollout-") and e.name.endswith(".jsonl")
                        ]
                    if files:
                        return Path(max(files)[1])
    except OSError:
        pass
    return None


@_synchronized
def refresh_all_codex_quotas() -> dict[str, dict]:
    """Scan all ~/.codex* homes' latest rollout file for rate_limits (30s TTL cache)."""
    global _QUOTA_LAST_SCAN_TS
    now = time.time()
    if (now - _QUOTA_LAST_SCAN_TS) < 30.0 and CODEX_RATE_LIMITS:
        return {k: dict(v) for k, v in CODEX_RATE_LIMITS.items()}
    _QUOTA_LAST_SCAN_TS = now

    for home_dir in sorted(Path.home().glob(".codex*")):
        if not home_dir.is_dir():
            continue
        sess_dir = home_dir / "sessions"
        if not sess_dir.is_dir():
            continue
        account = _account_name(home_dir)
        newest = _newest_rollout_fast(sess_dir)
        if not newest:
            continue
        try:
            mtime = newest.stat().st_mtime
        except OSError:
            continue
        if _QUOTA_SCAN_CACHE.get(newest) == mtime and account in CODEX_RATE_LIMITS:
            continue
        _QUOTA_SCAN_CACHE[newest] = mtime
        _parse_rollout_incremental(str(newest), account)
    return {k: dict(v) for k, v in CODEX_RATE_LIMITS.items()}


def _account_name(codex_home: Path) -> str:
    name = codex_home.name
    if name == ".codex":
        return "default"
    if name.startswith(".codex-"):
        return name[len(".codex-") :]
    return name.lstrip(".") or "default"


def _load_recent_threads(codex_home: Path) -> list[dict]:
    return query_foreign_db(
        codex_home / "state_5.sqlite",
        """
        SELECT id, rollout_path, cwd, title, first_user_message, model, reasoning_effort,
               tokens_used, git_branch, created_at_ms, updated_at_ms, name
        FROM threads
        WHERE archived = 0
        ORDER BY updated_at_ms DESC
        LIMIT 100
        """,
    )


@_synchronized
def _parse_rollout_incremental(rollout_path_str: str, account: str) -> dict:
    if not rollout_path_str:
        return {}
    rpath = Path(rollout_path_str)
    if not rpath.exists():
        return {}

    state = _ROLLOUT_CACHE.setdefault(
        rpath,
        {"offset": 0, "in": 0, "out": 0, "cache": 0, "ctx_pct": 0.0, "action": ""},
    )
    try:
        size = rpath.stat().st_size
        if size < state["offset"]:
            state["offset"] = 0
        if size == state["offset"]:
            return state

        with rpath.open("r", encoding="utf-8", errors="ignore") as fh:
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
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue

                if otype == "event_msg":
                    ptype = payload.get("type")
                    if ptype == "token_count":
                        info = payload.get("info")
                        if isinstance(info, dict):
                            tot = info.get("total_token_usage") or {}
                            if isinstance(tot, dict):
                                state["in"] = int(tot.get("input_tokens") or 0)
                                state["out"] = int(tot.get("output_tokens") or 0)
                                state["cache"] = int(tot.get("cached_input_tokens") or 0)
                            last_u = info.get("last_token_usage") or {}
                            ctx_win = int(info.get("model_context_window") or 0)
                            if isinstance(last_u, dict) and ctx_win > 0:
                                last_tot = int(last_u.get("total_tokens") or 0)
                                if last_tot > 0:
                                    state["ctx_pct"] = min(100.0, round((last_tot / ctx_win) * 100.0, 1))
                        rl = payload.get("rate_limits")
                        if isinstance(rl, dict):
                            _update_rate_limits(account, rl)
                    elif ptype == "user_message":
                        state["action"] = "user prompt"
                    elif ptype == "agent_message":
                        state["action"] = "reply"
                elif otype == "response_item":
                    ptype = payload.get("type")
                    if ptype in ("function_call", "custom_tool_call"):
                        state["action"] = f"tool:{payload.get('name', '?')}"
                    elif ptype == "reasoning":
                        state["action"] = "thinking"
                    elif ptype == "message":
                        role = payload.get("role")
                        if role == "user":
                            state["action"] = "user prompt"
                        elif role == "assistant":
                            state["action"] = "reply"
            state["offset"] = fh.tell()
            state["mtime"] = rpath.stat().st_mtime
    except OSError:
        pass
    return state


def _update_rate_limits(account: str, rl: dict) -> None:
    entry = CODEX_RATE_LIMITS.setdefault(account, {})
    for key, label in (("primary", "5h"), ("secondary", "7d")):
        win = rl.get(key)
        if isinstance(win, dict) and isinstance(win.get("used_percent"), (int, float)):
            rem = max(0, min(100, 100 - int(round(win["used_percent"]))))
            entry[f"{label}_rem"] = rem
            if isinstance(win.get("resets_at"), (int, float)):
                entry[f"{label}_reset"] = int(win["resets_at"])


def collect_codex(pids: list[int]) -> list[AgentSession]:
    threads_by_home: dict[Path, list[dict]] = {}
    used_thread_ids: set[str] = set()
    sessions: list[AgentSession] = []
    now = time.time()

    ordered_pids = sorted(pids, key=lambda pid: (read_proc_tty(pid) == "?", pid))

    for pid in ordered_pids:
        ppid, create_sec, uptime = read_proc_meta(pid)
        if uptime == 0.0 and ppid == 0:
            continue
        argv = read_proc_cmdline(pid)
        create_ms = int(create_sec * 1000)

        env_home = read_proc_env_var(pid, "CODEX_HOME")
        codex_home = Path(env_home).expanduser() if env_home else DEFAULT_CODEX_HOME
        account = _account_name(codex_home)

        if codex_home not in threads_by_home:
            threads_by_home[codex_home] = _load_recent_threads(codex_home)
        threads = threads_by_home[codex_home]

        tty = read_proc_tty(pid)
        cmd_str = " ".join(argv)
        is_daemon = tty == "?" or "app-server" in cmd_str or "code-mode-host" in cmd_str
        cwd = read_proc_cwd(pid)
        children = read_direct_children(pid)

        matched: dict | None = None
        if not is_daemon and threads:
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

        rstats: dict = {}
        if matched and matched.get("rollout_path"):
            rstats = _parse_rollout_incremental(str(matched["rollout_path"]), account)
        recently_active = (now - float(rstats.get("mtime") or 0)) < 10.0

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
            last_act = str(rstats.get("action") or "")
            if children or recently_active:
                status = "BUSY"
            elif last_act == "reply" or last_act.startswith("tool:"):
                status = "WAIT"
            else:
                status = "IDLE"

        session_id = str(matched.get("id", "")) if matched else ""
        t_in = int(rstats.get("in") or 0)
        t_out = int(rstats.get("out") or 0)
        t_cache = int(rstats.get("cache") or 0)
        tokens_total = int(matched.get("tokens_used") or 0) if matched else (t_in + t_out)

        sessions.append(
            AgentSession(
                session_key=f"codex:{account}:{session_id or pid}",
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
                cpu_pct=0.0,
                mem_mb=0.0,
                uptime_sec=uptime,
                tokens_in=t_in,
                tokens_out=t_out,
                tokens_cache=t_cache,
                tokens_total=tokens_total,
                context_pct=float(rstats.get("ctx_pct") or 0.0),
                account=account,
                last_action=str(rstats.get("action") or ""),
                session_id=session_id,
                prompt_preview=str(matched.get("first_user_message") or "")[:160] if matched else "",
                cmdline=cmd_str[:240],
                is_daemon=is_daemon,
                started_at_ms=create_ms,
                updated_at_ms=int(matched.get("updated_at_ms") or 0) if matched else 0,
                children=children,
            )
        )
    return sessions
