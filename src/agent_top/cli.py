"""CLI entrypoint for agent-top."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from agent_top.db import DEFAULT_DB_PATH, HistoryStore
from agent_top.fmt import fmt_num, fmt_tool_label, fmt_uptime, short_cwd
from agent_top.log import setup_logging


def _print_list(sessions: list) -> None:
    console = Console()
    table = Table(title="vcagentmon (live snapshot)", show_lines=False)
    for col in ("TOOL", "PID", "TTY", "STATE", "ACTION", "NAME / TASK", "MODEL", "CWD", "IN", "OUT", "CTX%", "UPTIME"):
        table.add_column(col)

    for s in sorted(sessions, key=lambda x: (x.tokens_total, x.uptime_sec), reverse=True):
        in_disp = f"{s.step_count}st" if (s.tool == "agy" and s.step_count) else fmt_num(s.tokens_in)
        out_disp = "-" if s.tool == "agy" else fmt_num(s.tokens_out)
        ctx_disp = f"{s.context_pct:.0f}%" if s.context_pct else "-"
        table.add_row(
            fmt_tool_label(s),
            str(s.pid),
            s.tty,
            s.status,
            escape((s.last_action or "-")[:14]),
            escape(s.name[:30]),
            escape((s.model or "-")[:18]),
            escape(short_cwd(s.cwd)),
            in_disp,
            out_disp,
            ctx_disp,
            fmt_uptime(s.uptime_sec),
        )
    console.print(table)


def _print_history(db_path: Path) -> None:
    store = HistoryStore(db_path)
    try:
        rows = store.get_recent_history(limit=40)
        stats = store.get_summary_stats()
    finally:
        store.close()

    console = Console()
    console.print(
        f"[bold]SQLite History[/] ({db_path}) — "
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
            escape(str(r["name"])[:32]),
            escape((str(r["model"]) or "-")[:18]),
            escape(short_cwd(str(r["cwd"]))),
            f"{r['peak_cpu_pct']:.1f}%",
            f"{r['peak_mem_mb']:.0f}M",
            f"{r['tokens_total']:,}" if r["tokens_total"] else "-",
            fmt_uptime(dur),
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
    parser.add_argument(
        "-i", "--interval", type=float, default=None, help="Refresh interval in seconds (default: 2.5, or 10 with --serve)"
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Custom SQLite history DB path")
    parser.add_argument("--refresh", action="store_true", help="With --backfill: also recompute already imported sessions")
    parser.add_argument(
        "--cleanup", action="store_true", help="Back up the DB, then delete finished rows without a session id"
    )
    args = parser.parse_args()
    if args.refresh and not args.backfill:
        parser.error("--refresh requires --backfill")
    interval = max(1.0, args.interval if args.interval is not None else (10.0 if args.serve else 2.5))

    one_shot = args.backfill or args.cleanup or args.serve or args.web or args.history or args.list or args.json
    setup_logging("cli" if one_shot else "tui")

    # Imports below are deferred: the service and one-shot commands must not load Textual.
    if args.cleanup:
        from agent_top.writer_lock import WriterLock

        lock = WriterLock(args.db)
        if not lock.try_acquire():
            parser.exit(1, "Another vcagentmon is recording. Stop the service and any open TUI first.\n")
        store = HistoryStore(args.db, busy_timeout_ms=5000)
        try:
            backup, deleted = store.cleanup()
        finally:
            store.close()
            lock.release()
        print(f"Backup: {backup}")
        print(f"Deleted: {deleted or 'nothing'}")
        return

    if args.backfill:
        from agent_top.backfill import run_backfill

        res = run_backfill(args.db, refresh=args.refresh)
        for tool, (added, updated) in res.items():
            print(f"{tool}: {added} added, {updated} updated")
        print(f"Backfill complete: {sum(a for a, _ in res.values())} added, {sum(u for _, u in res.values())} updated")
        return

    if args.serve or args.web:
        from agent_top.web import run_web_server

        run_web_server(host=args.host, port=args.port, db_path=args.db, collect_interval=interval if args.serve else None)
        return

    if args.history:
        _print_history(args.db)
        return

    if args.list or args.json:
        from agent_top.collectors import AgentCollector
        from agent_top.writer_lock import WriterLock

        sessions = AgentCollector().collect()
        lock = WriterLock(args.db)
        if lock.try_acquire():  # otherwise the service or a TUI is already recording
            store = HistoryStore(args.db)
            try:
                store.record_snapshot(sessions, sample_metrics=True)
            finally:
                store.close()
                lock.release()

        if args.json:
            print(json.dumps([dataclasses.asdict(s) for s in sessions], indent=2))
        else:
            _print_list(sessions)
        return

    from agent_top.app import AgentTopApp

    AgentTopApp(interval=interval, db_path=args.db).run()


if __name__ == "__main__":
    main()
