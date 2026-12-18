"""Unified collector that discovers running claude, codex, agy, and opencode processes via /proc."""

from __future__ import annotations

from agent_top.collectors.agy import collect_agy
from agent_top.collectors.claude import collect_claude
from agent_top.collectors.codex import collect_codex
from agent_top.collectors.opencode import collect_opencode
from agent_top.collectors.proc_utils import scan_agent_pids
from agent_top.models import AgentSession


class AgentCollector:
    """Scans /proc once per tick and delegates to per-tool collectors."""

    def collect(self) -> list[AgentSession]:
        buckets = scan_agent_pids()
        sessions: list[AgentSession] = []
        sessions.extend(collect_claude(buckets["claude"]))
        sessions.extend(collect_codex(buckets["codex"]))
        sessions.extend(collect_agy(buckets["agy"]))
        sessions.extend(collect_opencode(buckets["opencode"]))
        return sessions
