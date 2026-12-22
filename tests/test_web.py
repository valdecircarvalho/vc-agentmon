import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from agent_top import web
from agent_top.recorder import Recorder


@pytest.fixture
def server(tmp_path, monkeypatch, make_session):
    monkeypatch.setattr(web, "read_quotas", lambda: {"claude": {}})
    rec = Recorder(tmp_path / "h.db", 250)
    rec.tick([make_session(), make_session("claude:old%20x")])
    rec.tick([make_session()])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web._make_handler(tmp_path / "h.db"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def get(path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}{path}", timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    get.recorder = rec
    get.url = f"http://127.0.0.1:{srv.server_port}"
    yield get
    srv.shutdown()
    srv.server_close()
    rec.close()


def test_routes(server):
    assert b"vcagentmon" in server("/")[1]
    status, body = server("/api/live")
    live = json.loads(body)
    assert status == 200 and live["total"] == 1 and live["collector_age_ms"] < 5000
    assert json.loads(server("/api/history?limit=abc")[1])["total"] == 1
    summary = json.loads(server("/api/analytics")[1])["summary"]
    assert (summary["total_sessions"], summary["exited_sessions"]) == (2, 1)
    assert server("/api/quotas")[0] == 200
    turns = json.loads(server("/api/session/turns?key=claude%3Aold%2520x")[1])
    assert turns["session"]["session_key"] == "claude:old%20x"  # decoded exactly once
    assert server("/nope")[0] == 404


def test_healthz_reports_a_stopped_collector(server):
    assert server("/healthz")[0] == 200
    server.recorder.store.conn.execute("UPDATE meta SET value = '1000' WHERE key = 'last_collect_ms'")
    assert server("/healthz")[0] == 503


def test_errors_become_500(server, monkeypatch):
    def boom(*a, **k):
        raise ValueError("x")

    monkeypatch.setattr(web, "_read_sessions_ro", boom)
    assert server("/api/live") == (500, b'{"error": "internal"}')


def test_collector_survives_exceptions(tmp_path, make_session):
    stop = threading.Event()

    class Flaky:
        calls = 0

        def collect(self):
            self.calls += 1
            if self.calls < 3:
                raise OSError("proc")
            if self.calls == 4:
                stop.set()
            return [make_session()]

    rec = Recorder(tmp_path / "h.db", 250)
    web.collect_forever(rec, Flaky(), 0.01, stop)
    assert rec.store.get_session("claude:abc")["status"] == "BUSY"
    rec.close()


def test_history_filters(server):
    def total(qs):
        return json.loads(server(f"/api/history?{qs}")[1])["total"]

    assert total("tool=claude&q=n") == 1
    assert total("tool=codex") == 0
    assert total("q=%25") == 0  # LIKE wildcards are literal
    assert total("to=5") == 0 and total("from=5") == 1


def test_cost_per_day(server):
    by_day = json.loads(server("/api/analytics")[1])["by_day"]
    assert len(by_day) == 30 and by_day[0]["date"] < by_day[-1]["date"]


def test_timeline_reaches_the_present(server):
    now = int(time.time() * 1000)
    server.recorder.store.conn.executemany(
        "INSERT INTO samples (ts_ms, session_key, cpu_pct, mem_mb) VALUES (?, 'x', 0, 0)",
        [(now - m * 60_000,) for m in range(300)],
    )
    timeline = json.loads(server("/api/analytics")[1])["timeline"]
    assert len(timeline) >= 300 and now - timeline[-1]["ts_ms"] < 120_000


def test_only_known_hosts(server, monkeypatch):
    monkeypatch.setattr(web.socket, "gethostname", lambda: "devbox")
    ok = ("127.0.0.1:8765", "192.168.0.9", "[::1]:8765", "localhost:8765", "DevBox", "devbox.local")
    assert all(web._host_allowed(h) for h in ok)
    assert not any(web._host_allowed(h) for h in ("evil.example", "127.0.0.1.evil.example", "", None))
    monkeypatch.setitem(web.get_config()["web"], "allowed_hosts", ["mon.lan"])
    assert web._host_allowed("mon.lan:8765")
    request = urllib.request.Request(server.url + "/api/live", headers={"Host": "evil.example"})
    with pytest.raises(urllib.error.HTTPError, match="403"):
        urllib.request.urlopen(request, timeout=5)


def test_csp_and_bundled_chart(server):
    with urllib.request.urlopen(server.url + "/", timeout=5) as r:
        csp, html = r.headers["Content-Security-Policy"], r.read().decode()
    assert "'sha256-" in csp and "unsafe-inline" not in csp.split("style-src")[0]
    assert not re.search(r"\son\w+=|https?://", html)
    assert b"Chart.js v4.4.7" in server("/static/chart.umd.js")[1]


def test_stalled_client_is_dropped(tmp_path):
    handler = web._make_handler(tmp_path / "h.db")
    assert handler.timeout == 15
    handler.timeout = 0.2
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with socket.create_connection(srv.server_address, timeout=3) as c:
        c.sendall(b"GET / HT")
        assert c.recv(10) == b""  # closed by the server
    srv.shutdown()
    srv.server_close()
