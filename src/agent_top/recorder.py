"""Decides whether this process records snapshots, and how often it samples and prunes."""

from __future__ import annotations

import time
from pathlib import Path

from agent_top.alerts import AlertMonitor, send_alerts
from agent_top.config import get_config
from agent_top.db import HistoryStore
from agent_top.models import AgentSession
from agent_top.quotas import read_quotas
from agent_top.writer_lock import WriterLock

SAMPLE_EVERY_S = 9.5  # slightly under 10s so a 10s collector samples on every tick
MAINTAIN_EVERY_S = 300.0


class Recorder:
    """Owns the store. Every process collects; only the one holding the writer lock records."""

    def __init__(self, db_path: Path, busy_timeout_ms: int) -> None:
        self.store = HistoryStore(db_path, busy_timeout_ms=busy_timeout_ms)
        self.lock = WriterLock(db_path)
        self._alerts = AlertMonitor()
        self._last_sample = float("-inf")
        self._last_maintain = float("-inf")

    @property
    def recording(self) -> bool:
        return self.lock.held

    def tick(self, sessions: list[AgentSession]) -> bool:
        """Record if this process is the writer. False only when it is the writer and the write failed."""
        if not self.lock.try_acquire():
            return True
        now = time.monotonic()
        sample = now - self._last_sample >= SAMPLE_EVERY_S
        ok = self.store.record_snapshot(sessions, sample_metrics=sample)
        if ok and sample:
            self._last_sample = now
        if ok and now - self._last_maintain >= MAINTAIN_EVERY_S:
            self.store.maintain()
            self._last_maintain = now
        if get_config()["alerts"]["enabled"]:
            send_alerts(self._alerts.check(sessions, read_quotas()))
        return ok

    def close(self) -> None:
        self.store.close()
        self.lock.release()
