"""Shared process, /proc, git, and read-only SQLite helpers."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import psutil

from agent_top.models import ChildProc


def open_sqlite_ro(path: Path) -> sqlite3.Connection | None:
    """Open an existing SQLite database in read-only URI mode without blocking."""
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.2)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def get_git_branch(cwd: str) -> str:
    """Read current git branch directly from .git/HEAD without spawning git."""
    if not cwd:
        return ""
    p = Path(cwd)
    for parent in (p, *p.parents):
        git_entry = parent / ".git"
        if git_entry.is_dir():
            head_file = git_entry / "HEAD"
            break
        if git_entry.is_file():
            # Worktree: .git is a file containing "gitdir: /path/to/gitdir"
            try:
                content = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
                if content.startswith("gitdir:"):
                    gd = Path(content.split(":", 1)[1].strip())
                    if not gd.is_absolute():
                        gd = (parent / gd).resolve()
                    head_file = gd / "HEAD"
                    break
            except OSError:
                return ""
    else:
        return ""

    try:
        head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if head.startswith("ref: refs/heads/"):
            return head[len("ref: refs/heads/") :]
        return head[:8] if head else ""
    except OSError:
        return ""


class ProcessTreeTracker:
    """Maintains psutil.Process instances across ticks for accurate CPU% and tree stats."""

    def __init__(self) -> None:
        self._proc_cache: dict[int, psutil.Process] = {}
        self._cpu_hist: dict[int, list[float]] = {}

    def prune(self, live_pids: set[int]) -> None:
        stale = [pid for pid in self._proc_cache if pid not in live_pids]
        for pid in stale:
            self._proc_cache.pop(pid, None)
            self._cpu_hist.pop(pid, None)

    def _get_proc(self, pid: int) -> psutil.Process | None:
        proc = self._proc_cache.get(pid)
        if proc is None:
            try:
                proc = psutil.Process(pid)
                proc.cpu_percent(interval=None)
                self._proc_cache[pid] = proc
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return None
        return proc

    def measure_tree(self, pid: int) -> tuple[float, float, float, list[ChildProc]]:
        """Return (total_cpu_pct, total_mem_mb, uptime_sec, active_children)."""
        proc = self._get_proc(pid)
        if proc is None:
            return 0.0, 0.0, 0.0, []

        total_cpu = 0.0
        total_mem = 0.0
        uptime = 0.0
        children_info: list[ChildProc] = []

        try:
            total_cpu += proc.cpu_percent(interval=None)
            total_mem += proc.memory_info().rss / (1024 * 1024)
            uptime = max(0.0, time.time() - proc.create_time())
            descendants = proc.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return 0.0, 0.0, 0.0, []

        for child in descendants:
            try:
                cp = self._get_proc(child.pid)
                if cp is None:
                    continue
                c_cpu = cp.cpu_percent(interval=None)
                c_mem = cp.memory_info().rss / (1024 * 1024)
                total_cpu += c_cpu
                total_mem += c_mem
                c_name = cp.name()
                c_cmd = " ".join(cp.cmdline())[:120]
                children_info.append(
                    ChildProc(
                        pid=child.pid,
                        name=c_name,
                        cpu_pct=round(c_cpu, 1),
                        mem_mb=round(c_mem, 1),
                        cmdline=c_cmd,
                    )
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        children_info.sort(key=lambda c: c.cpu_pct, reverse=True)
        hist = self._cpu_hist.setdefault(pid, [])
        hist.append(round(total_cpu, 1))
        if len(hist) > 30:
            del hist[:-30]

        return round(total_cpu, 1), round(total_mem, 1), uptime, children_info

    def get_history(self, pid: int) -> list[float]:
        return list(self._cpu_hist.get(pid, []))


def read_proc_tty(proc: psutil.Process) -> str:
    try:
        term = proc.terminal()
        if term:
            return term.removeprefix("/dev/")
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return "?"


def read_proc_cwd(proc: psutil.Process) -> str:
    try:
        return proc.cwd()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        try:
            return os.readlink(f"/proc/{proc.pid}/cwd")
        except OSError:
            return ""


def read_proc_env_var(pid: int, key: str) -> str:
    """Read a single environment variable from /proc/<pid>/environ."""
    prefix = f"{key}="
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        for entry in raw.split(b"\x00"):
            if entry.startswith(prefix.encode()):
                return entry.decode("utf-8", errors="ignore")[len(prefix) :]
    except OSError:
        pass
    return ""
