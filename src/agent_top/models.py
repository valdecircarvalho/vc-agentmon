"""Data models for monitored AI coding agent sessions."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ChildProc:
    """Lightweight representation of an active child process."""

    pid: int
    name: str
    cpu_pct: float
    mem_mb: float
    cmdline: str


@dataclass
class AgentSession:
    """Normalized view of a running or historical AI agent session."""

    session_key: str
    tool: str  # "claude" | "codex" | "agy" | "opencode"
    pid: int
    ppid: int
    tty: str
    status: str  # "BUSY" | "IDLE" | "SHELL" | "DAEMON" | "EXITED"
    name: str
    model: str
    effort: str
    cwd: str
    git_branch: str
    cpu_pct: float
    mem_mb: float
    uptime_sec: float
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cache: int = 0  # tokens_cache_read + tokens_cache_write
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    tokens_total: int = 0
    context_pct: float = 0.0
    cost_usd: float = 0.0
    step_count: int = 0
    account: str = ""
    last_action: str = ""
    session_id: str = ""
    parent_id: str = ""
    prompt_preview: str = ""
    cmdline: str = ""
    is_daemon: bool = False
    start_ticks: int = 0  # kernel start time of pid; (pid, start_ticks) identifies a process uniquely
    shares_parent_process: bool = False  # one of several sessions served by the same daemon
    started_at_ms: int = 0
    updated_at_ms: int = 0
    children: list[ChildProc] = field(default_factory=list)
    cpu_history: list[float] = field(default_factory=list)
