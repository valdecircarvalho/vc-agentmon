"""Unified collector that discovers running claude, codex, agy, and opencode processes."""

from __future__ import annotations

import psutil

from agent_top.collectors.agy import collect_agy
from agent_top.collectors.claude import collect_claude
from agent_top.collectors.codex import collect_codex
from agent_top.collectors.opencode import collect_opencode
from agent_top.collectors.proc_utils import ProcessTreeTracker
from agent_top.models import AgentSession


class AgentCollector:
    """Scans running processes once per tick and delegates to per-tool collectors."""

    def __init__(self) -> None:
        self.tracker = ProcessTreeTracker()

    def collect(self) -> list[AgentSession]:
        buckets: dict[str, list[psutil.Process]] = {
            "claude": [],
            "codex": [],
            "agy": [],
            "opencode": [],
        }
        live_pids: set[int] = set()

        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pid = proc.info["pid"]
                live_pids.add(pid)
                pname = (proc.info["name"] or "").lower()
                if pname == "claude":
                    buckets["claude"].append(proc)
                elif pname in ("codex", "codex-code-mode-host"):
                    buckets["codex"].append(proc)
                elif pname == "agy":
                    buckets["agy"].append(proc)
                elif pname == "opencode":
                    buckets["opencode"].append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        sessions: list[AgentSession] = []
        sessions.extend(collect_claude(self.tracker, buckets["claude"]))
        sessions.extend(collect_codex(self.tracker, buckets["codex"]))
        sessions.extend(collect_agy(self.tracker, buckets["agy"]))
        sessions.extend(collect_opencode(self.tracker, buckets["opencode"]))

        self.tracker.prune(live_pids)
        return sessions
