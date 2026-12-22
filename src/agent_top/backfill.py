"""One-time / on-demand historical backfill from native Claude, Codex, Agy, and OpenCode logs."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from agent_top.collectors.agy import AGY_DB, AGY_HISTORY
from agent_top.collectors.claude import PROJECTS_DIR, add_usage, first_prompt_line, new_jsonl_state
from agent_top.collectors.codex import _account_name
from agent_top.collectors.jsonl_tail import parse_objects
from agent_top.collectors.opencode import OPENCODE_DB
from agent_top.collectors.proc_utils import open_sqlite_ro
from agent_top.db import DEFAULT_DB_PATH, HistoryStore
from agent_top.pricing import model_name

log = logging.getLogger(__name__)


def _iso_to_ms(val: object) -> int:
    if not isinstance(val, str) or not val:
        return 0
    try:
        return int(datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def _any_to_ms(val: str | int | float | None) -> int:
    """Accept epoch seconds, epoch milliseconds, or ISO text (agy has used more than one)."""
    try:
        num = float(val or 0)
    except ValueError:
        return _iso_to_ms(str(val))
    return int(num if num >= 1e12 else num * 1000)


def _read_claude(skip: set[str]) -> Iterator[dict]:
    if not PROJECTS_DIR.exists():
        return
    for jpath in PROJECTS_DIR.glob("*/*.jsonl"):
        if jpath.name.startswith("agent-"):
            continue
        sid = jpath.stem
        if f"claude:{sid}" in skip:
            continue
        state = new_jsonl_state()
        cwd = branch = prompt = ""
        first_ms = last_ms = 0
        try:
            with jpath.open("rb") as fh:
                for obj in parse_objects(fh):
                    ts = _iso_to_ms(obj.get("timestamp"))
                    if ts:
                        first_ms = first_ms or ts
                        last_ms = ts
                    cwd = cwd or str(obj.get("cwd") or "")
                    branch = branch or str(obj.get("gitBranch") or "")
                    msg = obj.get("message")
                    if isinstance(msg, dict):
                        if not prompt and obj.get("type") == "user":
                            prompt = first_prompt_line(msg.get("content"))
                        add_usage(state, msg)
            st = jpath.stat()
            if not first_ms:
                first_ms = int(st.st_mtime * 1000)
            if not last_ms:
                last_ms = int(st.st_mtime * 1000)
        except OSError:
            continue

        cache = state["cache_read"] + state["cache_write"]
        yield {
            "session_key": f"claude:{sid}",
            "tool": "claude",
            "session_id": sid,
            "name": prompt or (Path(cwd).name if cwd else sid[:12]),
            "prompt_preview": prompt,
            "model": state["model"],
            "cwd": cwd,
            "git_branch": branch,
            "started_at_ms": first_ms,
            "ended_at_ms": last_ms,
            "tokens_in": state["in"],
            "tokens_out": state["out"],
            "tokens_cache": cache,
            "tokens_cache_read": state["cache_read"],
            "tokens_cache_write": state["cache_write"],
            "tokens_total": state["in"] + state["out"] + cache,
        }


def _read_codex(skip: set[str]) -> Iterator[dict]:
    for home_dir in sorted(Path.home().glob(".codex*")):
        if not home_dir.is_dir():
            continue
        conn = open_sqlite_ro(home_dir / "state_5.sqlite", timeout_s=5.0)
        if conn is None:
            continue
        account = _account_name(home_dir)
        try:
            rows = conn.execute(
                """
                SELECT id, cwd, title, first_user_message, model, reasoning_effort,
                       tokens_used, git_branch, created_at_ms, updated_at_ms, name
                FROM threads
                """
            ).fetchall()
            for r in rows:
                sid = str(r["id"])
                c_ms = int(r["created_at_ms"] or 0)
                u_ms = int(r["updated_at_ms"] or c_ms)
                name = str(r["name"] or r["title"] or r["first_user_message"] or sid[:12]).splitlines()[0][:80]
                yield {
                    "session_key": f"codex:{account}:{sid}",
                    "tool": "codex",
                    "session_id": sid,
                    "name": name,
                    "prompt_preview": str(r["first_user_message"] or "")[:160],
                    "model": str(r["model"] or ""),
                    "effort": str(r["reasoning_effort"] or ""),
                    "cwd": str(r["cwd"] or ""),
                    "git_branch": str(r["git_branch"] or ""),
                    "started_at_ms": c_ms,
                    "ended_at_ms": u_ms,
                    "tokens_total": int(r["tokens_used"] or 0),
                    "account": account,
                }
        except (sqlite3.Error, ValueError, TypeError, IndexError) as exc:
            log.warning("backfill: could not read %s: %s", home_dir, exc)
        finally:
            conn.close()


def _read_agy(skip: set[str]) -> Iterator[dict]:
    prompts_by_cid: dict[str, tuple[int, str]] = {}
    if AGY_HISTORY.exists():
        try:
            with AGY_HISTORY.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    cid = obj.get("conversationId")
                    if cid and obj.get("display"):
                        ts = int(obj.get("timestamp") or 0)
                        prev = prompts_by_cid.get(cid)
                        first_ts = min(prev[0], ts) if (prev and prev[0] and ts) else (ts or (prev[0] if prev else 0))
                        prompts_by_cid[cid] = (first_ts, str(obj["display"]).strip().replace("\n", " ")[:160])
        except OSError:
            pass

    conn = open_sqlite_ro(AGY_DB, timeout_s=5.0)
    if conn is None:
        return
    try:
        rows = conn.execute(
            "SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, parent_conversation_id FROM conversation_summaries"
        ).fetchall()
        for r in rows:
            cid = str(r["conversation_id"])
            last_ms = _any_to_ms(r["last_modified_time"])
            p_info = prompts_by_cid.get(cid)
            start_ms = (p_info[0] if (p_info and p_info[0]) else last_ms) or int(time.time() * 1000)
            end_ms = last_ms or start_ms
            cwd = ""
            uris = str(r["workspace_uris"] or "")
            if uris:
                first_uri = uris.split(",")[0].strip().strip('[]"')
                if first_uri.startswith("file://"):
                    cwd = first_uri[len("file://") :]
            yield {
                "session_key": f"agy:{cid}",
                "tool": "agy",
                "session_id": cid,
                "name": str(r["title"] or cid[:12]),
                "prompt_preview": (p_info[1] if p_info else str(r["preview"] or ""))[:160],
                "cwd": cwd,
                "parent_id": str(r["parent_conversation_id"] or ""),
                "started_at_ms": start_ms,
                "ended_at_ms": end_ms,
                "step_count": int(r["step_count"] or 0),
            }
    except (sqlite3.Error, ValueError, TypeError, IndexError) as exc:
        log.warning("backfill: could not read %s: %s", AGY_DB, exc)
    finally:
        conn.close()


def _read_opencode(skip: set[str]) -> Iterator[dict]:
    conn = open_sqlite_ro(OPENCODE_DB, timeout_s=5.0)
    if conn is None:
        return
    try:
        rows = conn.execute(
            """
            SELECT id, parent_id, directory, title, model, cost,
                   tokens_input, tokens_output, tokens_cache_read, tokens_cache_write,
                   time_created, time_updated
            FROM session_v2
            """
        ).fetchall()
        for r in rows:
            sid = str(r["id"])
            t_in = int(r["tokens_input"] or 0)
            t_out = int(r["tokens_output"] or 0)
            c_read, c_write = int(r["tokens_cache_read"] or 0), int(r["tokens_cache_write"] or 0)
            t_cache = c_read + c_write
            c_ms = int(r["time_created"] or 0)
            u_ms = int(r["time_updated"] or c_ms)
            yield {
                "session_key": f"opencode:{sid}",
                "tool": "opencode",
                "session_id": sid,
                "name": str(r["title"] or sid[:12]),
                "model": model_name(r["model"]),
                "cwd": str(r["directory"] or ""),
                "parent_id": str(r["parent_id"] or ""),
                "started_at_ms": c_ms,
                "ended_at_ms": u_ms,
                "tokens_in": t_in,
                "tokens_out": t_out,
                "tokens_cache": t_cache,
                "tokens_cache_read": c_read,
                "tokens_cache_write": c_write,
                "tokens_total": t_in + t_out + t_cache,
                "cost_usd": float(r["cost"] or 0.0),
            }
    except (sqlite3.Error, ValueError, TypeError, IndexError) as exc:
        log.warning("backfill: could not read %s: %s", OPENCODE_DB, exc)
    finally:
        conn.close()


def run_backfill(db_path: Path | None = None, refresh: bool = False) -> dict[str, tuple[int, int]]:
    """Import native history. Returns {tool: (added, updated)}.

    Sources are parsed outside any write transaction; the store commits small batches.
    """
    store = HistoryStore(db_path or DEFAULT_DB_PATH, busy_timeout_ms=5000)
    try:
        skip = set() if refresh else store.existing_keys()
        readers = {"claude": _read_claude, "codex": _read_codex, "agy": _read_agy, "opencode": _read_opencode}
        return {
            tool: store.insert_historical((r for r in read(skip) if r["session_key"] not in skip), refresh)
            for tool, read in readers.items()
        }
    finally:
        store.close()
