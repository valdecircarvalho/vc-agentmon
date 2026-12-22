"""Unified collector that discovers running claude, codex, agy, and opencode processes via /proc."""

from __future__ import annotations

import time
from collections import deque

from agent_top.collectors.agy import collect_agy
from agent_top.collectors.claude import collect_claude
from agent_top.collectors.codex import collect_codex
from agent_top.collectors.opencode import collect_opencode
from agent_top.collectors.proc_utils import CLK_TCK, read_proc_usage, scan_agent_pids
from agent_top.models import AgentSession, ChildProc


class AgentCollector:
    """Scans /proc once per tick, delegates to per-tool collectors and measures CPU and memory."""

    def __init__(self) -> None:
        self._prev: dict[int, tuple[int, int, float]] = {}  # pid -> (start ticks, cpu ticks, when)
        self._cpu_history: dict[str, deque[float]] = {}

    def collect(self) -> list[AgentSession]:
        buckets = scan_agent_pids()
        sessions: list[AgentSession] = []
        sessions.extend(collect_claude(buckets["claude"]))
        sessions.extend(collect_codex(buckets["codex"]))
        sessions.extend(collect_agy(buckets["agy"]))
        sessions.extend(collect_opencode(buckets["opencode"]))
        self._measure(sessions)
        return sessions

    def _measure(self, sessions: list[AgentSession]) -> None:
        """CPU is the share of one core used since the previous tick (0 on the first one)."""
        now = time.monotonic()
        seen: dict[int, tuple[int, int, float]] = {}
        usage: dict[int, tuple[float, float]] = {}

        def measure(target: AgentSession | ChildProc) -> None:
            pid = target.pid
            if pid not in usage:
                current = read_proc_usage(pid)
                if current is None:
                    return
                start, ticks, mem = current
                prev = self._prev.get(pid)
                cpu = 0.0
                if prev and prev[0] == start and now > prev[2]:
                    cpu = max(0.0, (ticks - prev[1]) / CLK_TCK / (now - prev[2]) * 100.0)
                seen[pid] = (start, ticks, now)
                usage[pid] = (round(cpu, 1), round(mem, 1))
            target.cpu_pct, target.mem_mb = usage[pid]

        for s in sessions:
            if s.shares_parent_process:
                continue  # its resource use is already reported on the parent's row
            measure(s)
            s.start_ticks = seen[s.pid][0] if s.pid in seen else 0
            for child in s.children:
                measure(child)
        self._prev = seen

        history = {}
        for s in sessions:
            history[s.session_key] = self._cpu_history.get(s.session_key) or deque(maxlen=20)
            history[s.session_key].append(s.cpu_pct)
            s.cpu_history = list(history[s.session_key])
        self._cpu_history = history
