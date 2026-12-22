"""Quota and usage totals of every tool, in one place."""

from __future__ import annotations

from agent_top.collectors.claude import get_claude_quota
from agent_top.collectors.codex import refresh_all_codex_quotas
from agent_top.collectors.opencode import get_opencode_totals


def read_quotas() -> dict[str, dict]:
    """Blocking: reads files and other tools' databases. Never call from a TUI render."""
    return {"claude": get_claude_quota(), "codex": refresh_all_codex_quotas(), "opencode": get_opencode_totals()}
