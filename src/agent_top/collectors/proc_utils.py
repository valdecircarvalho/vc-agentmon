"""Fast /proc, git, and read-only SQLite helpers (no heavy psutil tree walks)."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from agent_top.models import ChildProc

_BOOT_TIME: float | None = None
_CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"])


def _get_boot_time() -> float:
    global _BOOT_TIME
    if _BOOT_TIME is None:
        try:
            for line in Path("/proc/stat").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("btime "):
                    _BOOT_TIME = float(line.split()[1])
                    break
        except OSError:
            pass
        if _BOOT_TIME is None:
            _BOOT_TIME = time.time()
    return _BOOT_TIME


def open_sqlite_ro(path: Path) -> sqlite3.Connection | None:
    """Open an existing SQLite database in read-only URI mode without blocking."""
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000;")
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


def scan_agent_pids() -> dict[str, list[int]]:
    """Scan /proc/<pid>/comm directly in <2ms and bucket agent PIDs."""
    buckets: dict[str, list[int]] = {
        "claude": [],
        "codex": [],
        "agy": [],
        "opencode": [],
    }
    try:
        with os.scandir("/proc") as it:
            for entry in it:
                name = entry.name
                if not name.isdigit():
                    continue
                try:
                    with open(f"/proc/{name}/comm", "r", encoding="utf-8", errors="ignore") as fh:
                        comm = fh.read().strip().lower()
                except OSError:
                    continue
                if comm == "claude":
                    buckets["claude"].append(int(name))
                elif comm in ("codex", "codex-code-mode"):
                    buckets["codex"].append(int(name))
                elif comm == "agy":
                    buckets["agy"].append(int(name))
                elif comm == "opencode":
                    buckets["opencode"].append(int(name))
    except OSError:
        pass
    return buckets


def read_proc_meta(pid: int) -> tuple[int, float, float]:
    """Return (ppid, create_time_sec, uptime_sec) from /proc/<pid>/stat."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        rparen = raw.rfind(")")
        if rparen == -1:
            return 0, 0.0, 0.0
        fields = raw[rparen + 2 :].split()
        ppid = int(fields[1])
        start_ticks = int(fields[19])
        create_sec = _get_boot_time() + (start_ticks / _CLK_TCK)
        uptime_sec = max(0.0, time.time() - create_sec)
        return ppid, create_sec, uptime_sec
    except (OSError, IndexError, ValueError):
        return 0, 0.0, 0.0


def read_proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a]
    except OSError:
        return []


def read_proc_tty(pid: int) -> str:
    try:
        target = os.readlink(f"/proc/{pid}/fd/0")
        if target.startswith("/dev/pts/") or target.startswith("/dev/tty"):
            return target.removeprefix("/dev/")
    except OSError:
        pass
    return "?"


def read_proc_cwd(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def read_proc_env_var(pid: int, key: str) -> str:
    prefix = f"{key}="
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        for entry in raw.split(b"\x00"):
            if entry.startswith(prefix.encode()):
                return entry.decode("utf-8", errors="ignore")[len(prefix) :]
    except OSError:
        pass
    return ""


def read_direct_children(pid: int) -> list[ChildProc]:
    """Read direct child PIDs via /proc/<pid>/task/*/children (fast, no tree walk)."""
    child_pids: list[int] = []
    task_dir = Path(f"/proc/{pid}/task")
    try:
        for t in task_dir.iterdir():
            cfile = t / "children"
            if cfile.exists():
                for tok in cfile.read_text(encoding="utf-8", errors="ignore").split():
                    if tok.isdigit():
                        child_pids.append(int(tok))
    except OSError:
        return []

    children: list[ChildProc] = []
    for cpid in child_pids[:12]:
        try:
            cname = Path(f"/proc/{cpid}/comm").read_text(encoding="utf-8", errors="ignore").strip()
            cmd = " ".join(read_proc_cmdline(cpid))[:120]
            children.append(ChildProc(pid=cpid, name=cname, cpu_pct=0.0, mem_mb=0.0, cmdline=cmd))
        except OSError:
            continue
    return children
