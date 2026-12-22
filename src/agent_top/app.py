"""Textual TUI application for agent-top."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.markup import escape
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Header, Input, Static

from agent_top.collectors import AgentCollector
from agent_top.collectors.proc_utils import terminate_process
from agent_top.db import DEFAULT_DB_PATH, session_from_row
from agent_top.fmt import fmt_num, fmt_tool_label, fmt_uptime, short_cwd
from agent_top.models import AgentSession
from agent_top.quotas import read_quotas
from agent_top.recorder import Recorder
from agent_top.transcript import build_resume_command, read_recent_turns

log = logging.getLogger(__name__)

SPARK_CHARS = "▁▂▃▄▅▆▇█"

TOOL_COLORS = {
    "claude": "bold #d97757",
    "codex": "bold #10a37f",
    "agy": "bold #4285f4",
    "opencode": "bold #a855f7",
}

STATE_COLORS = {
    "BUSY": "bold green",
    "WAIT": "bold #f59e0b",
    "SHELL": "bold yellow",
    "IDLE": "dim white",
    "DAEMON": "cyan",
    "EXITED": "red",
}

SORT_MODES = ["state", "tokens", "ctx", "cpu", "uptime", "tool"]

COLUMNS = (
    "TOOL", "PID", "TTY", "STATE", "ACTION", "NAME / TASK", "MODEL", "CWD / BRANCH",
    "IN", "OUT", "CTX%", "CPU", "MEM", "UPTIME",
)  # fmt: skip


def _fmt_ctx(pct: float) -> Text:
    if pct <= 0:
        return Text("-", style="dim")
    style = "bold red" if pct >= 85 else ("bold yellow" if pct >= 65 else "green")
    return Text(f"{pct:4.0f}%", style=style)


def _fmt_reset(ts: int | None) -> str:
    if not ts:
        return ""
    sec = max(0, int(ts - time.time()))
    dt = datetime.fromtimestamp(ts)
    if sec >= 86400:
        d, rem = divmod(sec, 86400)
        h = rem // 3600
        return f"({d}d{h}h · {dt.strftime('%d/%m %H:%M')})"
    h, rem = divmod(sec, 3600)
    m = rem // 60
    dur = f"{h}h{m:02d}m" if h else f"{m}m"
    return f"({dur} · {dt.strftime('%H:%M')})"


def _quota_bar_str(rem: int, width: int = 8) -> str:
    filled = max(0, min(width, round(width * rem / 100)))
    color = "red" if rem < 20 else ("yellow" if rem < 50 else "green")
    return f"[{color}]{'▰' * filled}{'▱' * (width - filled)} {rem}%[/]"


def _format_quota_panel(sessions: list[AgentSession], quotas: dict[str, dict]) -> str:
    lines: list[str] = []

    # Line 1: Claude + Codex accounts
    row1: list[str] = []
    c_q = quotas.get("claude") or {}
    if c_q:
        segs = []
        for w in ("5h", "7d"):
            if f"{w}_rem" in c_q:
                segs.append(f"{w} {_quota_bar_str(int(c_q[f'{w}_rem']))}{_fmt_reset(c_q.get(f'{w}_reset'))}")
        row1.append(f"[{TOOL_COLORS['claude']}]Claude[/] " + " ".join(segs))
    else:
        row1.append(f"[{TOOL_COLORS['claude']}]Claude[/] [dim]aguardando turno statusline[/]")

    codex_q = quotas.get("codex") or {}
    for acct, info in sorted(codex_q.items()):
        segs = []
        for w in ("5h", "7d"):
            if f"{w}_rem" in info:
                segs.append(f"{w} {_quota_bar_str(int(info[f'{w}_rem']))}{_fmt_reset(info.get(f'{w}_reset'))}")
        if segs:
            row1.append(f"[{TOOL_COLORS['codex']}]Codex{escape(f'[{acct}]')}[/] " + " ".join(segs))

    lines.append("  |  ".join(row1))

    # Line 2: Agy + OpenCode
    agy_steps = sum(s.step_count for s in sessions if s.tool == "agy")
    agy_cnt = sum(1 for s in sessions if s.tool == "agy")
    oc = quotas.get("opencode") or {}
    oc_cost = float(oc.get("cost") or 0.0)
    oc_tok = fmt_num(int(oc.get("tokens") or 0))
    row2 = [
        f"[{TOOL_COLORS['agy']}]Agy[/] [dim]{agy_cnt} sessões · {agy_steps} steps (sem cota local)[/]",
        f"[{TOOL_COLORS['opencode']}]OpenCode[/] [dim]hist: {oc.get('cnt', 0)} sessões · {oc_tok} tok · ${oc_cost:.2f}[/]",
    ]
    lines.append("  |  ".join(row2))
    return "\n".join(lines)


def _fmt_spark(values: list[float]) -> str:
    if not values:
        return "─"
    tail = values[-10:]
    peak = max(max(tail), 10.0)
    return "".join(
        SPARK_CHARS[min(len(SPARK_CHARS) - 1, int((v / peak) * (len(SPARK_CHARS) - 1)))]
        for v in tail
    )


class ConversationModal(ModalScreen[None]):
    """Modal displaying recent conversation turns for the selected session."""

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
        Binding("q", "dismiss", "Close"),
        Binding("v", "dismiss", "Close"),
        Binding("c", "copy_resume", "Copy Resume"),
    ]

    CSS = """
    ConversationModal {
        align: center middle;
    }
    #conv-dialog {
        width: 88%;
        height: 80%;
        background: #161b22;
        border: solid #58a6ff;
        padding: 1 2;
    }
    #conv-header {
        height: 2;
        border-bottom: solid #30363d;
        margin-bottom: 1;
    }
    """

    def __init__(self, session: AgentSession) -> None:
        super().__init__()
        self.session = session

    def compose(self) -> ComposeResult:
        with Vertical(id="conv-dialog"):
            yield Static(
                f"[bold cyan]{self.session.tool.upper()}[/] {escape(self.session.name)}  "
                f"[dim](pid={self.session.pid} · Esc/q/v to close)[/]",
                id="conv-header",
            )
            with VerticalScroll():
                yield Static("[dim]Loading…[/]", id="conv-body")

    def on_mount(self) -> None:
        self.run_worker(self._load_turns())

    async def _load_turns(self) -> None:
        try:
            turns = await asyncio.to_thread(read_recent_turns, self.session, 16)
        except Exception:
            log.exception("could not read conversation")
            turns = [("INFO", "Could not read this conversation (see the log).")]
        role_colors = {
            "USER": "bold #58a6ff",
            "ASSISTANT": "bold #3fb950",
            "TOOL": "bold #d2a8ff",
            "TITLE": "bold cyan",
            "STATUS": "yellow",
            "PREVIEW": "white",
        }
        lines = [f"[{role_colors.get(role, 'white')}]{role:9s}[/] {escape(text)}" for role, text in turns]
        self.query_one("#conv-body", Static).update("\n".join(lines))

    def action_copy_resume(self) -> None:
        cmd = build_resume_command(
            self.session.tool, self.session.session_id, self.session.cwd, self.session.account
        )
        self.app.copy_to_clipboard(cmd)
        self.query_one("#conv-header", Static).update(
            f"[bold green]Copied:[/] {escape(cmd)}  [dim](Esc/q/v to close)[/]"
        )


class AgentTopApp(App[None]):
    """Interactive btop/htop-style TUI for AI coding agents."""

    TITLE = "vcagentmon"
    SUB_TITLE = "Claude · Codex · Agy · OpenCode"

    CSS = """
    Screen {
        background: #0d1117;
        color: #e6edf3;
    }
    #summary-bar {
        height: 3;
        padding: 0 1;
        background: #161b22;
        border-bottom: solid #30363d;
    }
    #search-input {
        display: none;
        dock: top;
        margin: 0 1;
    }
    #search-input.visible {
        display: block;
    }
    #main-table {
        height: 1fr;
    }
    #quota-bar {
        height: 3;
        padding: 0 1;
        background: #11161d;
        border-top: solid #30363d;
    }
    #detail-pane {
        height: 6;
        padding: 0 1;
        background: #161b22;
        border-top: solid #30363d;
    }
    #detail-pane.hidden {
        display: none;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("0", "filter_tool('all')", "All"),
        Binding("1", "filter_tool('claude')", "Claude"),
        Binding("2", "filter_tool('codex')", "Codex"),
        Binding("3", "filter_tool('agy')", "Agy"),
        Binding("4", "filter_tool('opencode')", "OpenCode"),
        Binding("s", "cycle_sort", "Sort"),
        Binding("t", "toggle_daemons", "Daemons"),
        Binding("d", "toggle_details", "Details"),
        Binding("h", "toggle_history", "History"),
        Binding("w", "toggle_wait_filter", "Wait"),
        Binding("v", "view_conversation", "View"),
        Binding("c", "copy_resume_selected", "Copy"),
        Binding("slash", "open_search", "Search"),
        Binding("space", "toggle_pause", "Pause"),
        Binding("k", "kill_selected", "Kill"),
        Binding("escape", "clear_search", "Clear", show=False),
    ]

    def __init__(self, interval: float = 2.5, db_path: Path | None = None) -> None:
        super().__init__()
        self.interval = interval
        self.collector = AgentCollector()
        self.recorder = Recorder(db_path or DEFAULT_DB_PATH, busy_timeout_ms=250)
        self.store = self.recorder.store
        self.quotas: dict[str, dict] = {}
        self._collecting: bool = False
        self.sessions: list[AgentSession] = []
        self.visible_sessions: list[AgentSession] = []
        self._row_to_session: dict[str, AgentSession] = {}
        self._shown_cells: dict[str, list[Text]] = {}
        self.tool_filter: str = "all"
        self.sort_idx: int = 0
        self.show_daemons: bool = True
        self.show_details: bool = True
        self.show_history: bool = False
        self.only_wait: bool = False
        self.paused: bool = False
        self.search_query: str = ""
        self._kill_confirm: tuple[tuple[int, int], float] | None = None
        self._status_notice: str = ""

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical():
            yield Static(id="summary-bar")
            yield Input(placeholder="Filter by name, model, cwd, branch, pid... (Esc to clear)", id="search-input")
            yield DataTable(id="main-table", cursor_type="row", zebra_stripes=True)
            yield Static(id="quota-bar")
            yield Static(id="detail-pane")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#main-table", DataTable)
        for column in COLUMNS:
            table.add_column(column, key=column)
        table.focus()  # otherwise the hidden search box swallows the key bindings
        self.refresh_data()
        self.set_interval(self.interval, self.refresh_data)

    def on_unmount(self) -> None:
        self.recorder.close()

    def refresh_data(self) -> None:
        """Start a collection unless one is still running: slow ticks are skipped, never queued."""
        if not self._collecting:
            self._collecting = True
            self.run_worker(self._collect(), group="collect")

    def _collect_blocking(self) -> tuple[list[AgentSession], dict[str, dict]]:
        sessions = self.collector.collect()
        self.recorder.tick(sessions)
        return sessions, read_quotas()

    async def _collect(self) -> None:
        """Collect and record off the UI thread. Pause and history only freeze the display."""
        try:
            sessions, quotas = await asyncio.to_thread(self._collect_blocking)
        except Exception:
            log.exception("collection failed")
            return
        finally:
            self._collecting = False
        self.quotas = quotas
        if not self.paused and not self.show_history:
            self.sessions = sessions
            self._render_all()

    def _filtered_sorted(self) -> list[AgentSession]:
        items = list(self.sessions)
        if self.tool_filter != "all":
            items = [s for s in items if s.tool == self.tool_filter]
        if self.only_wait:
            items = [s for s in items if s.status == "WAIT"]
        if not self.show_daemons:
            items = [s for s in items if not s.is_daemon]
        if self.search_query:
            q = self.search_query.lower()
            items = [
                s
                for s in items
                if q in s.name.lower()
                or q in s.cwd.lower()
                or q in s.git_branch.lower()
                or q in s.model.lower()
                or q in str(s.pid)
                or q in s.tool.lower()
            ]

        mode = SORT_MODES[self.sort_idx]
        state_rank = {"WAIT": 0, "BUSY": 1, "SHELL": 2, "IDLE": 3, "DAEMON": 4}
        if mode == "state":
            items.sort(key=lambda s: (state_rank.get(s.status, 9), -s.tokens_total))
        elif mode == "ctx":
            items.sort(key=lambda s: (s.context_pct, s.tokens_total), reverse=True)
        elif mode == "cpu":
            items.sort(key=lambda s: s.cpu_pct, reverse=True)
        elif mode == "uptime":
            items.sort(key=lambda s: s.uptime_sec, reverse=True)
        elif mode == "tokens":
            items.sort(key=lambda s: (s.tokens_total, s.step_count), reverse=True)
        elif mode == "tool":
            items.sort(key=lambda s: (s.tool, state_rank.get(s.status, 9)))
        return items

    def _render_all(self) -> None:
        self._render_summary()
        if self.show_history:
            self._render_history_table()
        else:
            self._render_live_table()
        self._render_quota()
        self._render_detail()

    def _render_quota(self) -> None:
        self.query_one("#quota-bar", Static).update(_format_quota_panel(self.sessions, self.quotas))

    def _render_summary(self) -> None:
        counts = {"claude": 0, "codex": 0, "agy": 0, "opencode": 0}
        busy = 0
        hi_ctx = 0
        total_tokens = 0
        for s in self.sessions:
            counts[s.tool] = counts.get(s.tool, 0) + 1
            if s.status == "BUSY":
                busy += 1
            if s.context_pct >= 75:
                hi_ctx += 1
            total_tokens += s.tokens_total

        mode_lbl = "[bold magenta]HISTORY[/]" if self.show_history else ("[bold yellow]PAUSED[/]" if self.paused else "[bold green]LIVE[/]")
        notice = f"  [bold yellow]{escape(self._status_notice)}[/]" if self._status_notice else ""

        wait_cnt = sum(1 for s in self.sessions if s.status == "WAIT")
        wait_seg = f"  [bold #f59e0b]WAIT:{wait_cnt}[/]" if wait_cnt else ""
        ctx_seg = f"  | [bold red]CTX>=75%:{hi_ctx}[/]" if hi_ctx else ""
        line1 = (
            f"{mode_lbl}{' [red]REC[/]' if self.recorder.recording else ''}  "
            f"[{TOOL_COLORS['claude']}]Claude:{counts['claude']}[/]  "
            f"[{TOOL_COLORS['codex']}]Codex:{counts['codex']}[/]  "
            f"[{TOOL_COLORS['agy']}]Agy:{counts['agy']}[/]  "
            f"[{TOOL_COLORS['opencode']}]OpenCode:{counts['opencode']}[/]"
            f"{wait_seg}  "
            f"| [bold]Busy:[/] {busy}/{len(self.sessions)}"
            f"{ctx_seg}  "
            f"| [bold]Tokens:[/] {fmt_num(total_tokens)}"
        )
        wait_filter_lbl = " [bold #f59e0b](WAIT ONLY)[/]" if self.only_wait else ""
        line2 = (
            f"[dim]Filter:[/] {self.tool_filter.upper()}{wait_filter_lbl}  "
            f"[dim]Sort:[/] {SORT_MODES[self.sort_idx].upper()}  "
            f"[dim]Daemons:[/] {'ON' if self.show_daemons else 'OFF'}  "
            f"[dim]Tokens(active):[/] {total_tokens:,}"
            f"{notice}"
        )
        self.query_one("#summary-bar", Static).update(f"{line1}\n{line2}")

    def _render_live_table(self) -> None:
        self.visible_sessions = self._filtered_sorted()
        self._fill_table(self.visible_sessions)

    def _render_history_table(self) -> None:
        tool = "" if self.tool_filter == "all" else self.tool_filter
        rows = self.store.get_recent_history(limit=80, tool=tool, query=self.search_query)
        self._fill_table([session_from_row(r) for r in rows])

    def _cells(self, s: AgentSession) -> list[Text]:
        cwd = short_cwd(s.cwd)
        if s.git_branch:
            cwd = f"{cwd} ({s.git_branch[:14]})"
        cpu = f"{s.cpu_pct:.0f}%" if s.cpu_pct else "-"
        if s.cpu_history:
            cpu = f"{cpu:>4} {_fmt_spark(s.cpu_history)}"
        return [
            Text(fmt_tool_label(s), style=TOOL_COLORS.get(s.tool, "white")),
            Text(str(s.pid)),
            Text(s.tty),
            Text(s.status, style=STATE_COLORS.get(s.status, "white")),
            Text((s.last_action or "-")[:14]),
            Text(s.name[:30]),
            Text((s.model or "-")[:18]),
            Text(cwd[:42]),
            Text(f"{s.step_count}st" if s.tool == "agy" and s.step_count else fmt_num(s.tokens_in)),
            Text("-" if s.tool == "agy" else fmt_num(s.tokens_out)),
            _fmt_ctx(s.context_pct),
            Text(cpu),
            Text(f"{s.mem_mb:.0f}M" if s.mem_mb else "-"),
            Text(fmt_uptime(s.uptime_sec)),
        ]

    def _fill_table(self, sessions: list[AgentSession]) -> None:
        """Update changed cells in place; rebuild only when the rows or their order change."""
        table = self.query_one("#main-table", DataTable)
        by_key = {s.session_key: s for s in sessions}
        cells = {key: self._cells(s) for key, s in by_key.items()}
        if list(cells) == list(self._shown_cells):
            for key, row in cells.items():
                for column, new, old in zip(COLUMNS, row, self._shown_cells[key], strict=True):
                    if (new.plain, new.style) != (old.plain, old.style):
                        table.update_cell(key, column, new, update_width=True)
        else:
            selected = self._current_row_key()
            table.clear()
            for key, row in cells.items():
                table.add_row(*row, key=key)
            if selected in cells:
                table.move_cursor(row=list(cells).index(selected))
        self._row_to_session = by_key
        self._shown_cells = cells

    def _current_row_key(self) -> str | None:
        table = self.query_one("#main-table", DataTable)
        if table.row_count == 0 or table.cursor_row < 0:
            return None
        try:
            row_key, _ = table.coordinate_to_cell_key((table.cursor_row, 0))
            return str(row_key.value)
        except Exception:
            return None

    def _selected_session(self) -> AgentSession | None:
        key = self._current_row_key()
        if not key:
            return None
        return self._row_to_session.get(key)

    def _render_detail(self) -> None:
        pane = self.query_one("#detail-pane", Static)
        if not self.show_details:
            pane.add_class("hidden")
            return
        pane.remove_class("hidden")

        s = self._selected_session()
        if s is None:
            pane.update("[dim]Select a session row to inspect cmdline, prompt, tokens, and child processes.[/]")
            return

        children_txt = "none"
        if s.children:
            top_c = ", ".join(f"{c.name}({c.pid})" for c in s.children[:6])
            if len(s.children) > 6:
                top_c += f" +{len(s.children) - 6} more"
            children_txt = top_c

        prompt = s.prompt_preview or "-"
        tok_detail = (
            f"in={s.tokens_in:,} out={s.tokens_out:,} cache={s.tokens_cache:,} total={s.tokens_total:,}"
            if s.tokens_total
            else f"steps={s.step_count}" if s.step_count else "-"
        )
        acct_txt = f"  [dim]acct=[/]{s.account}" if s.account else ""
        ctx_txt = f"  [dim]ctx=[/]{s.context_pct:.1f}%" if s.context_pct else ""
        act_txt = f"  [dim]action=[/]{escape(s.last_action)}" if s.last_action else ""
        text = (
            f"[bold]{s.tool.upper()}[/] [cyan]{escape(s.name)}[/]  "
            f"[dim]pid=[/]{s.pid}  [dim]sid=[/]{s.session_id or '-'}{acct_txt}{ctx_txt}{act_txt}  "
            f"[dim]effort=[/]{s.effort or '-'}  [dim]tokens=[/]{tok_detail}\n"
            f"[dim]cwd:[/] {escape(s.cwd)}  [dim]branch:[/] {escape(s.git_branch or '-')}\n"
            f"[dim]prompt:[/] {escape(prompt)}\n"
            f"[dim]children({len(s.children)}):[/] {escape(children_txt)}\n"
            f"[dim]cmd:[/] {escape(s.cmdline)}"
        )
        pane.update(text)

    def on_data_table_row_highlighted(self, _: DataTable.RowHighlighted) -> None:
        self._render_detail()

    def on_data_table_row_selected(self, _: DataTable.RowSelected) -> None:
        self.action_toggle_details()

    def action_filter_tool(self, tool: str) -> None:
        self.tool_filter = tool
        self._render_all()

    def action_cycle_sort(self) -> None:
        self.sort_idx = (self.sort_idx + 1) % len(SORT_MODES)
        self._render_all()

    def action_toggle_daemons(self) -> None:
        self.show_daemons = not self.show_daemons
        self._render_all()

    def action_toggle_details(self) -> None:
        self.show_details = not self.show_details
        self._render_detail()

    def action_toggle_history(self) -> None:
        self.show_history = not self.show_history
        self._render_all()

    def action_toggle_wait_filter(self) -> None:
        self.only_wait = not self.only_wait
        self._render_all()

    def action_view_conversation(self) -> None:
        s = self._selected_session()
        if s is not None:
            self.push_screen(ConversationModal(s))

    def action_copy_resume_selected(self) -> None:
        s = self._selected_session()
        if s is None:
            return
        cmd = build_resume_command(s.tool, s.session_id, s.cwd, s.account)
        self.copy_to_clipboard(cmd)
        self._status_notice = f"Copied: {cmd}"
        self._render_summary()

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        self._render_summary()

    def action_open_search(self) -> None:
        inp = self.query_one("#search-input", Input)
        inp.add_class("visible")
        inp.focus()

    def action_clear_search(self) -> None:
        inp = self.query_one("#search-input", Input)
        inp.value = ""
        self.search_query = ""
        inp.remove_class("visible")
        self.query_one("#main-table", DataTable).focus()
        self._render_all()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search-input":
            self.search_query = event.value.strip()
            self._render_all()  # no I/O: quotas and sessions come from the last collection

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input":
            self.query_one("#main-table", DataTable).focus()

    def action_kill_selected(self) -> None:
        s = self._selected_session()
        if s is None or self.show_history:
            return
        if s.shares_parent_process:
            self._status_notice = f"{s.name[:30]} runs inside a shared daemon; select the daemon row to stop it"
            self._render_summary()
            return
        now = time.time()
        target = (s.pid, s.start_ticks)
        if self._kill_confirm and self._kill_confirm[0] == target and (now - self._kill_confirm[1]) < 3.0:
            try:
                terminate_process(s.pid, s.start_ticks)
                self._status_notice = f"Sent SIGTERM to {s.tool} ({s.pid})"
            except OSError as exc:
                self._status_notice = f"Kill failed: {exc}"
            self._kill_confirm = None
            self.refresh_data()
        else:
            self._kill_confirm = (target, now)
            self._status_notice = f"Press 'k' again within 3s to SIGTERM {s.tool} PID {s.pid}"
            self._render_summary()
