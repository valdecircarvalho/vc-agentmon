"""Text formatting shared by the CLI and the TUI (must not import Textual)."""

from __future__ import annotations

from pathlib import Path

from agent_top.models import AgentSession


def fmt_uptime(sec: float) -> str:
    s = int(sec)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    h = s // 3600
    m = (s % 3600) // 60
    if h < 24:
        return f"{h}h{m:02d}m"
    return f"{h // 24}d{h % 24}h"


def fmt_num(n: int) -> str:
    if n <= 0:
        return "-"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def fmt_tool_label(s: AgentSession) -> str:
    if s.account and s.account != "default":
        return f"{s.tool.upper()}:{s.account}"
    return s.tool.upper()


def short_cwd(cwd: str) -> str:
    if not cwd:
        return "-"
    home = str(Path.home())
    if cwd.startswith(home):
        cwd = "~" + cwd[len(home) :]
    if len(cwd) > 34:
        return "…" + cwd[-33:]
    return cwd
