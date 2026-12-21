"""One-time / on-demand historical backfill from native Claude, Codex, Agy, and OpenCode logs."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from agent_top.collectors.agy import AGY_DB, AGY_HISTORY
from agent_top.collectors.claude import PROJECTS_DIR
from agent_top.collectors.codex import _account_name
from agent_top.collectors.opencode import OPENCODE_DB
from agent_top.collectors.proc_utils import open_sqlite_ro
from agent_top.db import DEFAULT_DB_PATH, HistoryStore


def _iso_to_ms(val: str | None) -> int:
    if not val:
        return 0
    try:
        return int(datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def _insert_historical(store: HistoryStore, row: dict) -> bool:
    cur = store.conn.execute(
        """
        INSERT OR IGNORE INTO sessions (
            session_key, tool, session_id, pid, tty, name, prompt_preview,
            model, effort, cwd, git_branch, status, is_daemon, parent_id,
            started_at_ms, last_seen_ms, ended_at_ms, peak_cpu_pct, peak_mem_mb,
            tokens_in, tokens_out, tokens_cache, tokens_total, cost_usd,
            context_pct, account, last_action, step_count, cmdline
        ) VALUES (?, ?, ?, 0, 'hist', ?, ?, ?, ?, ?, ?, 'EXITED', 0, ?, ?, ?, ?, 0.0, 0.0, ?, ?, ?, ?, ?, 0.0, ?, '', ?, '')
        """,
        (
            row["session_key"],
            row["tool"],
            row.get("session_id", ""),
            row.get("name", "")[:80],
            row.get("prompt_preview", "")[:160],
            row.get("model", ""),
            row.get("effort", ""),
            row.get("cwd", ""),
            row.get("git_branch", ""),
            row.get("parent_id", ""),
            row["started_at_ms"],
            row["ended_at_ms"],
            row["ended_at_ms"],
            row.get("tokens_in", 0),
            row.get("tokens_out", 0),
            row.get("tokens_cache", 0),
            row.get("tokens_total", 0),
            row.get("cost_usd", 0.0),
            row.get("account", ""),
            row.get("step_count", 0),
        ),
    )
    return cur.rowcount > 0


def _backfill_claude(store: HistoryStore) -> int:
    if not PROJECTS_DIR.exists():
        return 0
    added = 0
    for jpath in PROJECTS_DIR.glob("*/*.jsonl"):
        if jpath.name.startswith("agent-"):
            continue
        sid = jpath.stem
        t_in = t_out = t_cache = 0
        model = cwd = branch = prompt = ""
        first_ms = last_ms = 0
        try:
            with jpath.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ts = _iso_to_ms(obj.get("timestamp"))
                    if ts:
                        if not first_ms:
                            first_ms = ts
                        last_ms = ts
                    if not cwd and obj.get("cwd"):
                        cwd = str(obj["cwd"])
                    if not branch and obj.get("gitBranch"):
                        branch = str(obj["gitBranch"])
                    if not prompt and obj.get("type") == "user":
                        msg = obj.get("message", {})
                        c = msg.get("content") if isinstance(msg, dict) else None
                        if isinstance(c, str) and c.strip():
                            prompt = c.strip().splitlines()[0][:160]
                        elif isinstance(c, list):
                            for b in c:
                                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                                    prompt = b["text"].strip().splitlines()[0][:160]
                                    break
                    msg = obj.get("message")
                    if isinstance(msg, dict):
                        if msg.get("model"):
                            model = str(msg["model"])
                        u = msg.get("usage")
                        if isinstance(u, dict):
                            t_in += int(u.get("input_tokens") or 0)
                            t_out += int(u.get("output_tokens") or 0)
                            t_cache += int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
            st = jpath.stat()
            if not first_ms:
                first_ms = int(st.st_mtime * 1000)
            if not last_ms:
                last_ms = int(st.st_mtime * 1000)
        except OSError:
            continue

        if _insert_historical(
            store,
            {
                "session_key": f"claude:{sid}",
                "tool": "claude",
                "session_id": sid,
                "name": prompt or (Path(cwd).name if cwd else sid[:12]),
                "prompt_preview": prompt,
                "model": model,
                "cwd": cwd,
                "git_branch": branch,
                "started_at_ms": first_ms,
                "ended_at_ms": last_ms,
                "tokens_in": t_in,
                "tokens_out": t_out,
                "tokens_cache": t_cache,
                "tokens_total": t_in + t_out + t_cache,
            },
        ):
            added += 1
    return added


def _backfill_codex(store: HistoryStore) -> int:
    added = 0
    for home_dir in sorted(Path.home().glob(".codex*")):
        if not home_dir.is_dir():
            continue
        conn = open_sqlite_ro(home_dir / "state_5.sqlite")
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
                if _insert_historical(
                    store,
                    {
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
                    },
                ):
                    added += 1
        except Exception:
            pass
        finally:
            conn.close()
    return added


def _backfill_agy(store: HistoryStore) -> int:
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

    conn = open_sqlite_ro(AGY_DB)
    if conn is None:
        return 0
    added = 0
    try:
        rows = conn.execute(
            "SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, parent_conversation_id FROM conversation_summaries"
        ).fetchall()
        for r in rows:
            cid = str(r["conversation_id"])
            last_ms = int(r["last_modified_time"] or 0)
            if last_ms and last_ms < 1_000_000_000_000:
                last_ms *= 1000
            p_info = prompts_by_cid.get(cid)
            start_ms = (p_info[0] if (p_info and p_info[0]) else last_ms) or int(time.time() * 1000)
            end_ms = last_ms or start_ms
            cwd = ""
            uris = str(r["workspace_uris"] or "")
            if uris:
                first_uri = uris.split(",")[0].strip().strip('[]"')
                if first_uri.startswith("file://"):
                    cwd = first_uri[len("file://") :]
            if _insert_historical(
                store,
                {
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
                },
            ):
                added += 1
    except Exception:
        pass
    finally:
        conn.close()
    return added


def _backfill_opencode(store: HistoryStore) -> int:
    conn = open_sqlite_ro(OPENCODE_DB)
    if conn is None:
        return 0
    added = 0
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
            t_cache = int(r["tokens_cache_read"] or 0) + int(r["tokens_cache_write"] or 0)
            c_ms = int(r["time_created"] or 0)
            u_ms = int(r["time_updated"] or c_ms)
            if _insert_historical(
                store,
                {
                    "session_key": f"opencode:{sid}",
                    "tool": "opencode",
                    "session_id": sid,
                    "name": str(r["title"] or sid[:12]),
                    "model": str(r["model"] or ""),
                    "cwd": str(r["directory"] or ""),
                    "parent_id": str(r["parent_id"] or ""),
                    "started_at_ms": c_ms,
                    "ended_at_ms": u_ms,
                    "tokens_in": t_in,
                    "tokens_out": t_out,
                    "tokens_cache": t_cache,
                    "tokens_total": t_in + t_out + t_cache,
                    "cost_usd": float(r["cost"] or 0.0),
                },
            ):
                added += 1
    except Exception:
        pass
    finally:
        conn.close()
    return added


def run_backfill(db_path: Path | None = None) -> dict[str, int]:
    store = HistoryStore(db_path or DEFAULT_DB_PATH)
    try:
        with store.conn:
            c = _backfill_claude(store)
            x = _backfill_codex(store)
            a = _backfill_agy(store)
            o = _backfill_opencode(store)
        return {"claude": c, "codex": x, "agy": a, "opencode": o}
    finally:
        store.close()
