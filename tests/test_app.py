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
    monkeypatch.setattr(app_module, "read_quotas", dict)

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


def test_history_view_supports_details_and_filters(tui, make_session):
    async def run():
        a = tui([make_session(name="alpha"), make_session("codex:x", name="beta")])
        async with a.run_test(size=(200, 40)) as pilot:
            table = a.query_one("#main-table")
            await _until(lambda: table.row_count == 2)
            a.collector.sessions.clear()
            await _until(lambda: table.row_count == 0)
            await pilot.press("h")
            assert table.row_count == 2
            await pilot.press("2")
            assert [s.name for s in a._row_to_session.values()] == ["beta"]
            assert "beta" in str(a.query_one("#detail-pane").render())
            await pilot.press("v")
            await pilot.pause(0.1)
            assert a.screen.query_one("#conv-body")

    asyncio.run(run())


def test_table_updates_in_place(tui, make_session):
    async def run():
        a = tui([make_session()], interval=60)
        async with a.run_test(size=(200, 40)) as pilot:
            table = a.query_one("#main-table")
            await _until(lambda: table.row_count == 1)
            rebuilt = []
            table.clear = lambda *x, **k: rebuilt.append(1)
            a.collector.sessions[:] = [make_session(status="WAIT")]
            a.refresh_data()
            await _until(lambda: str(table.get_cell("claude:abc", "STATE")) == "WAIT")
            await pilot.pause()
            assert not rebuilt

    asyncio.run(run())


def test_kill_needs_confirmation_and_the_same_process(tui, make_session, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "terminate_process", lambda pid, start: calls.append((pid, start)))

    async def run():
        a = tui([make_session(start_ticks=7)], interval=60)
        async with a.run_test(size=(200, 40)) as pilot:
            await _until(lambda: a.query_one("#main-table").row_count == 1)
            await pilot.press("k")
            a._row_to_session["claude:abc"].start_ticks = 8  # pid reused between the two presses
            await pilot.press("k")
            assert calls == []
            await pilot.press("k")
            assert calls == [(100, 8)]
            a._row_to_session["claude:abc"].shares_parent_process = True
            await pilot.press("k", "k")
            assert len(calls) == 1

    asyncio.run(run())
