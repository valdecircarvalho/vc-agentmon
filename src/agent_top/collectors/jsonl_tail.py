"""Incremental reading of JSONL files that another process is still appending to."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path


def read_complete_lines(path: Path, offset: int, max_bytes: int = 16 * 1024 * 1024) -> tuple[list[bytes], int]:
    """Return the newline-terminated lines after offset, and the offset just past them."""
    with path.open("rb") as fh:
        fh.seek(offset)
        data = fh.read(max_bytes)
    end = data.rfind(b"\n")
    if end == -1:
        # A full buffer without a newline is one oversized line: skip it instead of stalling forever.
        return [], offset + len(data) if len(data) == max_bytes else offset
    return data[:end].split(b"\n"), offset + end + 1


class JsonlTailCache:
    """Per-file parse state, advanced as files grow and dropped after an hour without use."""

    def __init__(self, new_state: Callable[[], dict], idle_s: float = 3600.0) -> None:
        self._new_state = new_state
        self._idle_s = idle_s
        self._entries: dict[Path, dict] = {}
        self._last_evict = time.monotonic()

    def advance(self, path: Path) -> tuple[dict, Iterator[dict]]:
        """Return (state, new objects). Consume the iterator fully before using the state."""
        self._evict()
        entry = self._entries.get(path)
        st = path.stat()
        if entry is None or st.st_size < entry["offset"]:  # new, or truncated: start over
            entry = {"offset": 0, "state": self._new_state()}
            self._entries[path] = entry
        entry["used"] = time.monotonic()
        entry["state"]["mtime"] = st.st_mtime
        lines: list[bytes] = []
        if st.st_size > entry["offset"]:
            lines, entry["offset"] = read_complete_lines(path, entry["offset"])
        return entry["state"], parse_objects(lines)

    def _evict(self) -> None:
        now = time.monotonic()
        if now - self._last_evict < 300.0:
            return
        self._last_evict = now
        for path in [p for p, e in self._entries.items() if now - e["used"] > self._idle_s]:
            del self._entries[path]


def parse_objects(lines: Iterable[bytes]) -> Iterator[dict]:
    for line in lines:
        if line.strip():
            try:
                obj = json.loads(line.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj
