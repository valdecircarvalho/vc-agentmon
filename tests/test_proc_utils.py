import sqlite3
import time

import pytest

from agent_top.collectors import proc_utils
from agent_top.collectors.proc_utils import query_foreign_db


def test_foreign_db_locked_returns_last_good_quickly(tmp_path):
    path = tmp_path / "a b?.db"  # needs URI quoting
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (1)")
    sql = "SELECT x FROM t"
    assert query_foreign_db(path, sql) == [{"x": 1}]
    conn.execute("INSERT INTO t VALUES (2)")
    conn.execute("BEGIN EXCLUSIVE")
    start = time.monotonic()
    assert query_foreign_db(path, sql) == [{"x": 1}]
    assert time.monotonic() - start < 0.5
    conn.execute("ROLLBACK")
    assert query_foreign_db(path, sql) == [{"x": 1}, {"x": 2}]
    assert query_foreign_db(tmp_path / "missing.db", sql) == []


def test_proc_failure_is_not_an_empty_scan(monkeypatch):
    def fail(_):
        raise PermissionError

    monkeypatch.setattr(proc_utils.os, "scandir", fail)
    with pytest.raises(OSError):
        proc_utils.scan_agent_pids()
