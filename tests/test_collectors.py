import json
import os
import sqlite3
import time

import pytest

from agent_top import collectors
from agent_top.collectors import AgentCollector, claude, codex, opencode


def test_repeated_message_id_is_counted_once():
    state = claude.new_jsonl_state()
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 7}
    for _ in range(3):
        claude.add_usage(state, {"id": "m1", "model": "claude-opus-5-6", "usage": usage})
    claude.add_usage(state, {"id": "m1", "usage": {**usage, "output_tokens": 9}})
    claude.add_usage(state, {"id": "m2", "model": "<synthetic>", "usage": {"input_tokens": 1}})
    assert [state[k] for k in ("in", "out", "cache_read", "cache_write")] == [11, 9, 100, 7]
    assert state["model"] == "claude-opus-5-6"


def test_transcript_found_whatever_the_directory_encoding(tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(claude, "_PATH_CACHE", {})
    (tmp_path / "-tmp-meu-projeto").mkdir()
    f = tmp_path / "-tmp-meu-projeto" / "sid-1.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"content": "olá\nx"}}) + "\n")
    assert claude.find_claude_jsonl("/tmp/meu_projeto", "sid-1") == f
    assert claude._read_jsonl_incremental("/tmp/meu_projeto", "sid-1")["prompt"] == "olá"
    assert claude.find_claude_jsonl("/tmp", "missing") is None


def _patch_proc(monkeypatch, module, cwd, tty="pts/1", argv=("x",)):
    monkeypatch.setattr(module, "read_proc_meta", lambda pid: (1, 1_700_000_000.0, 5.0))
    monkeypatch.setattr(module, "read_proc_cmdline", lambda pid: list(argv))
    monkeypatch.setattr(module, "read_proc_cwd", lambda pid: cwd)
    monkeypatch.setattr(module, "read_proc_tty", lambda pid: tty)
    monkeypatch.setattr(module, "read_direct_children", lambda pid: [])


def _oc(id, directory, updated, tokens, busy=0):
    return {
        "id": id, "directory": directory, "title": id, "model": '{"id":"glm-5.3"}', "time_updated": updated,
        "time_busy": busy, "time_idle": 0, "tokens_input": tokens, "time_created": 1,
    }  # fmt: skip


def test_opencode_uses_only_the_matching_session(monkeypatch):
    now = int(time.time() * 1000)
    rows = [_oc("ses_b", "/b", now, 7, busy=1), _oc("ses_a", "/a", now, 5), _oc("ses_old", "/c", 5, 99)]
    monkeypatch.setattr(opencode, "_load_active_sessions", lambda: rows)
    _patch_proc(monkeypatch, opencode, "/a")
    (s,) = opencode.collect_opencode([1])
    assert (s.session_key, s.tokens_total, s.model) == ("opencode:ses_a", 5, "glm-5.3")
    _patch_proc(monkeypatch, opencode, "/c")  # last used before this process started
    (s,) = opencode.collect_opencode([1])
    assert (s.session_id, s.tokens_total) == ("", 0)
    _patch_proc(monkeypatch, opencode, "/", tty="?")
    daemon, busy = opencode.collect_opencode([1])
    assert daemon.is_daemon and daemon.tokens_total == 0 and "1 busy" in daemon.name
    assert (busy.session_key, busy.parent_id, busy.tokens_total) == ("opencode:ses_b", daemon.session_key, 7)


@pytest.fixture
def codex_home(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    home.mkdir()
    conn = sqlite3.connect(home / "state_5.sqlite")
    cols = "id, rollout_path, cwd, title, first_user_message, model, reasoning_effort, tokens_used, git_branch, name"
    conn.execute(f"CREATE TABLE threads ({cols}, archived, created_at_ms, updated_at_ms)")
    rollout = tmp_path / "rollout-1.jsonl"
    payload = {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 3}}}  # fmt: skip
    rollout.write_text(json.dumps({"type": "event_msg", "payload": payload}) + "\n")
    start = 1_700_000_000_000
    for id, path, cwd, created, updated in (
        ("resumed", str(rollout), "/a", 1, start + 5),
        ("fresh", "", "/a", start + 1, start + 9),
        ("stale", "", "/z", start - 10**7, start - 10**6),
    ):
        conn.execute(
            f"INSERT INTO threads VALUES ({','.join('?' * 13)})",
            (id, path, cwd, id, "", "gpt-6-luna", "", 103, "", "", 0, created, updated),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr(codex, "read_proc_env_var", lambda pid, key: str(home))
    return rollout


def test_codex_open_rollout_beats_the_guess(codex_home, monkeypatch):
    _patch_proc(monkeypatch, codex, "/a")
    with codex_home.open():  # this test process holds the file open, as Codex does
        (s,) = codex.collect_codex([os.getpid()])
    assert (s.session_id, s.tokens_in, s.tokens_cache_read, s.tokens_out) == ("resumed", 20, 80, 3)
    (s,) = codex.collect_codex([os.getpid()])
    assert s.session_id == "fresh"


def test_codex_never_takes_an_unrelated_thread(codex_home, monkeypatch):
    for cwd in ("/other", "/z"):
        _patch_proc(monkeypatch, codex, cwd)
        (s,) = codex.collect_codex([os.getpid()])
        assert s.session_id == "" and ":pid:" in s.session_key


def test_cpu_and_memory_are_measured(monkeypatch, make_session):
    monkeypatch.setattr(collectors, "scan_agent_pids", lambda: dict.fromkeys(("claude", "codex", "agy", "opencode"), []))
    monkeypatch.setattr(collectors, "collect_claude", lambda pids: [make_session(pid=os.getpid())])
    c = AgentCollector()
    (s,) = c.collect()
    assert s.cpu_pct == 0.0 and s.mem_mb > 1
    end = time.process_time() + 0.15
    while time.process_time() < end:
        pass
    (s,) = c.collect()
    assert s.cpu_pct > 20 and s.cpu_history == [0.0, s.cpu_pct]
