"""CLI entrypoint for agent-top."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import time
from pathlib import Path

from rich.console import Console
from rich.table import Table

from agent_top.app import AgentTopApp, _fmt_num, _fmt_tokens, _fmt_tool_label, _fmt_uptime, _short_cwd
from agent_top.backfill import run_backfill
from agent_top.collectors import AgentCollector
from agent_top.db import HistoryStore
from agent_top.web import run_web_server


def _print_list(sessions: list) -> None:
    console = Console()
    table = Table(title="vcagentmon (live snapshot)", show_lines=False)
    for col in ("TOOL", "PID", "TTY", "STATE", "ACTION", "NAME / TASK", "MODEL", "CWD", "IN", "OUT", "CTX%", "UPTIME"):
        table.add_column(col)

    for s in sorted(sessions, key=lambda x: (x.tokens_total, x.uptime_sec), reverse=True):
        in_disp = f"{s.step_count}st" if (s.tool == "agy" and s.step_count) else _fmt_num(s.tokens_in)
        out_disp = "-" if s.tool == "agy" else _fmt_num(s.tokens_out)
        ctx_disp = f"{s.context_pct:.0f}%" if s.context_pct else "-"
        table.add_row(
            _fmt_tool_label(s),
            str(s.pid),
            s.tty,
            s.status,
            (s.last_action or "-")[:14],
            s.name[:30],
            (s.model or "-")[:18],
            _short_cwd(s.cwd),
            in_disp,
            out_disp,
            ctx_disp,
            _fmt_uptime(s.uptime_sec),
        )
    console.print(table)


def _print_history(db_path: Path | None) -> None:
    store = HistoryStore(db_path) if db_path else HistoryStore()
    try:
        rows = store.get_recent_history(limit=40)
        stats = store.get_summary_stats()
    finally:
        store.close()

    console = Console()
    console.print(
        f"[bold]SQLite History[/] ({store.db_path}) — "
        f"total={stats.get('total_sessions', 0)} active={stats.get('active_sessions', 0)} "
        f"tokens={stats.get('total_tokens', 0):,}"
    )
    table = Table(show_lines=False)
    for col in ("TOOL", "PID", "NAME", "MODEL", "CWD", "PEAK CPU", "PEAK MEM", "TOKENS", "DURATION"):
        table.add_column(col)
    for r in rows:
        dur = max(0.0, (r["ended_at_ms"] - r["started_at_ms"]) / 1000.0)
        table.add_row(
            str(r["tool"]).upper(),
            str(r["pid"]),
            str(r["name"])[:32],
            (str(r["model"]) or "-")[:18],
            _short_cwd(str(r["cwd"])),
            f"{r['peak_cpu_pct']:.1f}%",
            f"{r['peak_mem_mb']:.0f}M",
            f"{r['tokens_total']:,}" if r["tokens_total"] else "-",
            _fmt_uptime(dur),
        )
    console.print(table)


def main() -> None:
    parser = argparse.ArgumentParser(description="htop/btop-style TUI monitor for Claude, Codex, Agy, and OpenCode")
    parser.add_argument("-l", "--list", action="store_true", help="Print live sessions table and exit")
    parser.add_argument("-j", "--json", action="store_true", help="Dump live sessions as JSON and exit")
    parser.add_argument("--history", action="store_true", help="Show exited sessions from SQLite history and exit")
    parser.add_argument("--backfill", action="store_true", help="Import historical sessions from native tool logs into SQLite")
    parser.add_argument("--web", action="store_true", help="Start web dashboard reading from SQLite")
    parser.add_argument("--serve", action="store_true", help="Run background SQLite collector + web dashboard together")
    parser.add_argument("--host", default="0.0.0.0", help="Web server bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Web server port (default: 8765)")
    parser.add_argument("-i", "--interval", type=float, default=2.5, help="Refresh interval in seconds (default: 2.5)")
    parser.add_argument("--db", type=Path, default=None, help="Custom SQLite history DB path")
    args = parser.parse_args()

    if args.backfill:
        res = run_backfill(args.db)
        print(f"Backfill complete: {res} (total added: {sum(res.values())})")
        return

    if args.serve or args.web:
        collect_int = max(2.0, args.interval if args.interval != 2.5 else 10.0) if args.serve else None
        run_web_server(host=args.host, port=args.port, db_path=args.db, collect_interval=collect_int)
        return

    if args.history:
        _print_history(args.db)
        return

    if args.list or args.json:
        collector = AgentCollector()
        sessions = collector.collect()
        store = HistoryStore(args.db) if args.db else HistoryStore()
        try:
            store.record_snapshot(sessions, sample_metrics=True)
        except sqlite3.OperationalError:
            pass
        finally:
            store.close()

        if args.json:
            print(json.dumps([dataclasses.asdict(s) for s in sessions], indent=2))
        else:
            _print_list(sessions)
        return

    app = AgentTopApp(interval=args.interval, db_path=args.db)
    app.run()


if __name__ == "__main__":
    main()
