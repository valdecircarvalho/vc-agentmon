"""Logging setup and a rate-limited helper for errors that repeat every tick."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path

_LAST_LOGGED: dict[str, float] = {}
_LOCK = threading.Lock()


def setup_logging(mode: str) -> None:
    """Log to a file in 'tui' mode (stderr would corrupt the screen), to stderr otherwise."""
    root = logging.getLogger("agent_top")
    if root.handlers:
        return
    handler: logging.Handler
    if mode == "tui":
        state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agent-top"
        try:
            state.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(state / "tui.log", encoding="utf-8")
        except OSError:
            handler = logging.NullHandler()
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    level = getattr(logging, os.environ.get("VCAGENTMON_LOG_LEVEL", "INFO").upper(), logging.INFO)
    root.setLevel(level)
    root.addHandler(handler)
    root.propagate = False


def log_limited(logger: logging.Logger, level: int, key: str, msg: str, *args: object, every: float = 60.0) -> None:
    """Emit at most one record per `key` every `every` seconds."""
    now = time.monotonic()
    with _LOCK:
        last = _LAST_LOGGED.get(key)
        if last is not None and now - last < every:
            return
        _LAST_LOGGED[key] = now
    logger.log(level, msg, *args)
