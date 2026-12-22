import asyncio
import sqlite3
import time

import pytest

from agent_top import app as app_module
from agent_top.app import AgentTopApp


class FakeCollector:
    def __init__(self, sessions):
        self.sessions = sessions

    def collect(self):
        return list(self.sessions)


@pytest.fixture
def tui(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_read_quotas", dict)

    def _make(sessions, interval=0.1):
        a = AgentTopApp(interval=interval, db_path=tmp_path / "h.db")
        a.collector = FakeCollector(sessions)
        return a

    return _make


async def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


def test_markup_in_names_and_responsive_while_locked(tui, make_session):
    async def run():
        a = tui([make_session(name="fix [/b] [red]", prompt_preview="see [/x]", cmdline="claude [a")])
        async with a.run_test(size=(180, 40)) as pilot:
            table = a.query_one("#main-table")
            await _until(lambda: table.row_count == 1)
            other = sqlite3.connect(a.recorder.store.db_path, isolation_level=None)
            a.recorder.store.conn.execute("PRAGMA busy_timeout = 1500")
            other.execute("BEGIN IMMEDIATE")
            a.collector.sessions.append(make_session("claude:two", name="b"))
            start = time.monotonic()
            for _ in range(5):
                await pilot.press("s")
            assert time.monotonic() - start < 1.2  # on the UI thread the lock alone would take 1.5s
            await _until(lambda: table.row_count == 2)  # the display keeps updating
            other.execute("ROLLBACK")
            await pilot.press("v")
            await pilot.pause(0.2)
            assert "Loading" not in str(a.screen.query_one("#conv-body").render())

    asyncio.run(run())


def test_pause_keeps_recording(tui, make_session):
    async def run():
        a = tui([make_session()])
        async with a.run_test(size=(180, 40)) as pilot:
            table = a.query_one("#main-table")
            await _until(lambda: table.row_count == 1)
            await pilot.press("space")
            a.collector.sessions.clear()
            await _until(lambda: a.store.get_session("claude:abc")["ended_at_ms"] > 0)
            assert table.row_count == 1

    asyncio.run(run())
