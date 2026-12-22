"""Fast /proc, git, and read-only SQLite helpers (no heavy psutil tree walks)."""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path

from agent_top.log import log_limited
from agent_top.models import ChildProc

log = logging.getLogger(__name__)

_BOOT_TIME: float | None = None
CLK_TCK = os.sysconf("SC_CLK_TCK")
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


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


def open_sqlite_ro(path: Path, timeout_s: float = 0.25) -> sqlite3.Connection | None:
    """Open an existing SQLite database read-only. The timeout is short: other tools own these files."""
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=timeout_s)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        log.debug("cannot open %s: %s", path, exc)
        return None


_FOREIGN_CACHE: OrderedDict[tuple, tuple[tuple, float, list[dict]]] = OrderedDict()
_FOREIGN_LOCK = threading.Lock()


def _db_signature(path: Path) -> tuple:
    sig = []
    for f in (path, path.with_name(path.name + "-wal")):
        try:
            st = f.stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def query_foreign_db(path: Path, sql: str, params: tuple = (), min_age_s: float = 0.0) -> list[dict]:
    """Query another tool's database without ever blocking on it.

    The result is reused while the files are unchanged (or younger than min_age_s), and the last good
    result is returned if the query fails, so sessions do not flicker. Callers must not mutate it.
    """
    key = (str(path), sql, params)
    now = time.monotonic()
    signature = _db_signature(path)
    with _FOREIGN_LOCK:
        cached = _FOREIGN_CACHE.get(key)
    if cached and (cached[0] == signature or now - cached[1] < min_age_s):
        return cached[2]
    stale = cached[2] if cached else []
    conn = open_sqlite_ro(path)
    if conn is None:
        return stale
    try:
        rows = [dict(r) for r in conn.execute(sql, params)]
    except sqlite3.Error as exc:
        log_limited(log, logging.WARNING, f"foreign:{path}", "using last known data from %s: %s", path, exc)
        return stale
    finally:
        conn.close()
    with _FOREIGN_LOCK:
        _FOREIGN_CACHE[key] = (signature, now, rows)
        _FOREIGN_CACHE.move_to_end(key)
        while len(_FOREIGN_CACHE) > 64:
            _FOREIGN_CACHE.popitem(last=False)
    return rows


_BRANCH_CACHE: dict[str, tuple[float, str]] = {}


def get_git_branch(cwd: str) -> str:
    """Current branch of cwd's repository, cached for 5s."""
    now = time.monotonic()
    cached = _BRANCH_CACHE.get(cwd)
    if cached and now - cached[0] < 5.0:
        return cached[1]
    if len(_BRANCH_CACHE) > 256:
        _BRANCH_CACHE.clear()
    branch = _read_git_branch(cwd)
    _BRANCH_CACHE[cwd] = (now, branch)
    return branch


def _read_git_branch(cwd: str) -> str:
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
    """Scan /proc/<pid>/comm directly in <2ms and bucket agent PIDs.

    Raises OSError if /proc cannot be listed: an empty result would mark every session as exited.
    """
    buckets: dict[str, list[int]] = {
        "claude": [],
        "codex": [],
        "agy": [],
        "opencode": [],
    }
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
        create_sec = _get_boot_time() + (start_ticks / CLK_TCK)
        uptime_sec = max(0.0, time.time() - create_sec)
        return ppid, create_sec, uptime_sec
    except (OSError, IndexError, ValueError):
        return 0, 0.0, 0.0


def read_proc_usage(pid: int) -> tuple[int, int, float] | None:
    """Return (start ticks, CPU ticks used so far, resident MB), or None if the process is gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        fields = raw[raw.rindex(")") + 2 :].split()
        return int(fields[19]), int(fields[11]) + int(fields[12]), int(fields[21]) * _PAGE_SIZE / 1048576
    except (OSError, IndexError, ValueError):
        return None


def terminate_process(pid: int, start_ticks: int) -> None:
    """SIGTERM exactly the process that was observed, never another one that reused its pid.

    The pidfd pins whatever process has the pid now; if its start time matches, it is the same one,
    and the signal goes to it even if the pid is recycled in between.
    """
    fd = os.pidfd_open(pid)
    try:
        usage = read_proc_usage(pid)
        if not start_ticks or usage is None or usage[0] != start_ticks:
            raise ProcessLookupError(f"PID {pid} is no longer the selected session")
        signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)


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
