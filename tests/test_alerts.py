import socket

from agent_top.alerts import AlertMonitor
from agent_top.sdnotify import sd_notify


def test_alert_fires_once_and_rearms(make_session):
    m = AlertMonitor()
    wait, busy = [make_session(status="WAIT")], [make_session()]
    assert m.check(wait, {}, now=0) == []
    (alert,) = m.check(wait, {}, now=130)
    assert alert == {"tool": "claude", "session": "n", "rule": "wait", "value": 130}
    assert m.check(wait, {}, now=140) == []
    assert m.check(busy, {}, now=150) == []
    assert m.check(wait, {}, now=160) == []
    assert len(m.check(wait, {}, now=300)) == 1


def test_context_and_quota_rules(make_session):
    quotas = {"claude": {"5h_rem": 5, "7d_rem": 50}, "codex": {"work": {"7d_rem": 0}}}
    rules = {a["rule"] for a in AlertMonitor().check([make_session(context_pct=90)], quotas)}
    assert rules == {"context", "quota_5h", "quota_7d"}


def test_sd_notify(tmp_path, monkeypatch):
    sd_notify("READY=1")  # no socket: no-op
    path = str(tmp_path / "s")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
        srv.bind(path)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        sd_notify("READY=1")
        assert srv.recv(64) == b"READY=1"
