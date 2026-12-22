import sqlite3

from agent_top import backfill


def test_any_to_ms():
    assert backfill._any_to_ms(1_700_000_000) == 1_700_000_000_000
    assert backfill._any_to_ms(1_700_000_000_123) == 1_700_000_000_123
    assert backfill._any_to_ms("2023-11-14 22:13:20.381078022+00:00") == 1_700_000_000_381
    assert backfill._any_to_ms(None) == 0


def test_agy_iso_timestamps_are_imported(tmp_path, monkeypatch):
    path = tmp_path / "agy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE conversation_summaries (conversation_id, title, preview, step_count, "
        "last_modified_time, workspace_uris, parent_conversation_id)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES "
        "('c1', 't', 'p', 3, '2023-11-14 22:13:20+00:00', '[\"file:///home/x\"]', '')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(backfill, "AGY_DB", path)
    monkeypatch.setattr(backfill, "AGY_HISTORY", tmp_path / "none")
    (row,) = backfill._read_agy(set())
    assert (row["cwd"], row["ended_at_ms"], row["step_count"]) == ("/home/x", 1_700_000_000_000, 3)
