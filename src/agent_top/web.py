"""Lightweight stdlib web dashboard & background collector for vcagentmon."""

from __future__ import annotations

import json
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from agent_top.collectors import AgentCollector
from agent_top.collectors.claude import get_claude_quota
from agent_top.collectors.codex import refresh_all_codex_quotas
from agent_top.collectors.opencode import get_opencode_totals
from agent_top.collectors.proc_utils import open_sqlite_ro
from agent_top.db import DEFAULT_DB_PATH, HistoryStore

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vcagentmon — AI Agent Monitor</title>
<style>
  :root {
    --bg: #0d1117; --card: #161b22; --border: #30363d; --text: #e6edf3; --dim: #8b949e;
    --claude: #d97757; --codex: #10a37f; --agy: #4285f4; --opencode: #a855f7;
    --green: #3fb950; --yellow: #d29922; --orange: #f59e0b; --red: #f85149; --cyan: #58a6ff;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background: var(--bg); color: var(--text); font-size: 13px; }
  header { padding: 12px 18px; background: var(--card); border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between; }
  .brand { font-weight: 700; font-size: 15px; color: var(--cyan); }
  .pills { display: flex; flex-wrap: wrap; gap: 10px; }
  .pill { padding: 4px 10px; border-radius: 6px; background: #0d1117; border: 1px solid var(--border); }
  .wrap { padding: 14px 18px; display: grid; gap: 14px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .card h3 { margin: 0 0 8px 0; font-size: 12px; color: var(--dim); text-transform: uppercase; letter-spacing: 0.5px; }
  .big { font-size: 20px; font-weight: 700; }
  .bar-bg { height: 8px; background: #21262d; border-radius: 4px; overflow: hidden; margin-top: 4px; }
  .bar-fg { height: 100%; transition: width .3s; }
  table { width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
  th, td { padding: 7px 10px; border-bottom: 1px solid #21262d; text-align: left; white-space: nowrap; }
  th { color: var(--dim); font-size: 11px; text-transform: uppercase; background: #11161d; }
  tr:hover td { background: #1c2128; }
  .badge { padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 700; }
  .BUSY { color: var(--green); } .WAIT { color: var(--orange); } .IDLE { color: var(--dim); } .DAEMON { color: var(--cyan); } .EXITED { color: var(--red); }
  .t-claude { color: var(--claude); font-weight: 700; }
  .t-codex { color: var(--codex); font-weight: 700; }
  .t-agy { color: var(--agy); font-weight: 700; }
  .t-opencode { color: var(--opencode); font-weight: 700; }
  .filters { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  button, input { background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 5px 10px; font-family: inherit; font-size: 12px; }
  button { cursor: pointer; }
  button.active { border-color: var(--cyan); color: var(--cyan); }
  .truncate { max-width: 240px; overflow: hidden; text-overflow: ellipsis; }
</style>
</head>
<body>
<header>
  <div class="brand">vcagentmon <span style="color:var(--dim);font-weight:400;">— Live Agent Monitor</span></div>
  <div class="pills" id="top-pills"></div>
</header>
<div class="wrap">
  <div class="grid" id="quota-cards"></div>
  <div class="filters">
    <button class="active" onclick="setTool('all', this)">All</button>
    <button onclick="setTool('claude', this)">Claude</button>
    <button onclick="setTool('codex', this)">Codex</button>
    <button onclick="setTool('agy', this)">Agy</button>
    <button onclick="setTool('opencode', this)">OpenCode</button>
    <button id="btn-wait" onclick="toggleWait(this)">WAIT only</button>
    <button id="btn-hist" onclick="toggleHist(this)">History (Exited)</button>
    <input id="search" placeholder="Search name, cwd, model..." oninput="renderTable()">
    <span id="updated" style="margin-left:auto;color:var(--dim);"></span>
  </div>
  <div style="overflow-x:auto;">
    <table>
      <thead>
        <tr><th>Tool</th><th>PID</th><th>State</th><th>Action</th><th>Name / Task</th><th>Model</th><th>CWD</th><th>CPU%</th><th>Mem</th><th>In</th><th>Out</th><th>Ctx%</th><th>Uptime</th></tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
</div>
<script>
let toolFilter = 'all', onlyWait = false, showHist = false, liveRows = [], histRows = [];
function fmtNum(n) { if (!n) return '-'; if (n >= 1e6) return (n/1e6).toFixed(1)+'M'; if (n >= 1e3) return (n/1e3).toFixed(1)+'k'; return String(n); }
function fmtDur(ms) {
  let s = Math.max(0, Math.floor(ms/1000));
  if (s < 60) return s+'s'; if (s < 3600) return Math.floor(s/60)+'m'+(s%60).toString().padStart(2,'0')+'s';
  let h = Math.floor(s/3600), m = Math.floor((s%3600)/60);
  return h < 24 ? h+'h'+m.toString().padStart(2,'0')+'m' : Math.floor(h/24)+'d'+(h%24)+'h';
}
function fmtReset(ts) { if (!ts) return ''; let s = Math.max(0, Math.floor(ts - Date.now()/1000)); let h = Math.floor(s/3600), m = Math.floor((s%3600)/60); return h ? ` (${h}h${m.toString().padStart(2,'0')}m)` : ` (${m}m)`; }
function barColor(p) { return p < 20 ? 'var(--red)' : (p < 50 ? 'var(--yellow)' : 'var(--green)'); }
function setTool(t, el) { toolFilter = t; document.querySelectorAll('.filters button').forEach(b => { if (!b.id) b.classList.remove('active'); }); el.classList.add('active'); renderTable(); }
function toggleWait(el) { onlyWait = !onlyWait; el.classList.toggle('active', onlyWait); renderTable(); }
function toggleHist(el) { showHist = !showHist; el.classList.toggle('active', showHist); renderTable(); }

function renderQuotas(q) {
  const box = document.getElementById('quota-cards');
  let html = '';
  const c = q.claude || {};
  if (c['5h_rem'] !== undefined || c['7d_rem'] !== undefined) {
    html += `<div class="card"><h3 style="color:var(--claude)">Claude Quota</h3>`
      + (c['5h_rem'] !== undefined ? `<div>5h: <b>${c['5h_rem']}%</b>${fmtReset(c['5h_reset'])}</div><div class="bar-bg"><div class="bar-fg" style="width:${c['5h_rem']}%;background:${barColor(c['5h_rem'])}"></div></div>` : '')
      + (c['7d_rem'] !== undefined ? `<div style="margin-top:6px">7d: <b>${c['7d_rem']}%</b>${fmtReset(c['7d_reset'])}</div><div class="bar-bg"><div class="bar-fg" style="width:${c['7d_rem']}%;background:${barColor(c['7d_rem'])}"></div></div>` : '')
      + `</div>`;
  }
  for (const [acct, info] of Object.entries(q.codex || {})) {
    html += `<div class="card"><h3 style="color:var(--codex)">Codex [${acct}]</h3>`
      + (info['5h_rem'] !== undefined ? `<div>5h: <b>${info['5h_rem']}%</b>${fmtReset(info['5h_reset'])}</div><div class="bar-bg"><div class="bar-fg" style="width:${info['5h_rem']}%;background:${barColor(info['5h_rem'])}"></div></div>` : '')
      + (info['7d_rem'] !== undefined ? `<div style="margin-top:6px">7d: <b>${info['7d_rem']}%</b>${fmtReset(info['7d_reset'])}</div><div class="bar-bg"><div class="bar-fg" style="width:${info['7d_rem']}%;background:${barColor(info['7d_rem'])}"></div></div>` : '')
      + `</div>`;
  }
  const st = q.stats || {};
  html += `<div class="card"><h3>SQLite Totals</h3><div class="big">${st.total_sessions || 0} <span style="font-size:12px;color:var(--dim)">sessions</span></div><div style="color:var(--dim);margin-top:4px">Tokens: ${fmtNum(st.total_tokens || 0)}</div></div>`;
  const oc = q.opencode || {};
  html += `<div class="card"><h3 style="color:var(--opencode)">OpenCode</h3><div class="big">${oc.cnt || 0} <span style="font-size:12px;color:var(--dim)">sessions</span></div><div style="color:var(--dim);margin-top:4px">Tokens: ${fmtNum(oc.tokens || 0)} · $${(oc.cost || 0).toFixed(2)}</div></div>`;
  box.innerHTML = html;
}

function renderTable() {
  const q = document.getElementById('search').value.toLowerCase();
  const rows = (showHist ? histRows : liveRows).filter(r => {
    if (toolFilter !== 'all' && r.tool !== toolFilter) return false;
    if (!showHist && onlyWait && r.status !== 'WAIT') return false;
    if (q && !(`${r.name} ${r.cwd} ${r.model} ${r.git_branch} ${r.pid}`.toLowerCase().includes(q))) return false;
    return true;
  });
  const now = Date.now();
  document.getElementById('tbody').innerHTML = rows.map(r => {
    const toolLbl = (r.account && r.account !== 'default') ? `${r.tool.toUpperCase()}:${r.account}` : r.tool.toUpperCase();
    const cpu = showHist ? r.peak_cpu_pct : r.cpu_pct;
    const mem = showHist ? r.peak_mem_mb : r.mem_mb;
    const dur = showHist ? (r.ended_at_ms - r.started_at_ms) : (now - (r.started_at_ms || r.last_seen_ms));
    const inVal = (r.tool === 'agy' && r.step_count) ? `${r.step_count}st` : fmtNum(r.tokens_in);
    const outVal = r.tool === 'agy' ? '-' : fmtNum(r.tokens_out);
    const ctxVal = r.context_pct ? `${Math.round(r.context_pct)}%` : '-';
    return `<tr>
      <td class="t-${r.tool}">${toolLbl}</td>
      <td>${r.pid}</td>
      <td class="badge ${r.status}">${r.status}</td>
      <td>${r.last_action || '-'}</td>
      <td class="truncate" title="${r.name}">${r.name}</td>
      <td>${r.model || '-'}</td>
      <td class="truncate" title="${r.cwd}">${r.cwd.replace('/home/valdecir','~')}</td>
      <td>${(cpu||0).toFixed(1)}%</td>
      <td>${Math.round(mem||0)}M</td>
      <td>${inVal}</td>
      <td>${outVal}</td>
      <td>${ctxVal}</td>
      <td>${fmtDur(dur)}</td>
    </tr>`;
  }).join('');
}

async function refresh() {
  try {
    const [liveRes, histRes, qRes] = await Promise.all([
      fetch('/api/live').then(r => r.json()),
      fetch('/api/history').then(r => r.json()),
      fetch('/api/quotas').then(r => r.json()),
    ]);
    liveRows = liveRes.sessions || [];
    histRows = histRes.sessions || [];
    const counts = {claude:0, codex:0, agy:0, opencode:0};
    let cpu = 0, mem = 0, wait = 0;
    liveRows.forEach(s => { counts[s.tool]=(counts[s.tool]||0)+1; cpu += s.cpu_pct||0; mem += s.mem_mb||0; if (s.status==='WAIT') wait++; });
    document.getElementById('top-pills').innerHTML = `
      <span class="pill t-claude">Claude: ${counts.claude}</span>
      <span class="pill t-codex">Codex: ${counts.codex}</span>
      <span class="pill t-agy">Agy: ${counts.agy}</span>
      <span class="pill t-opencode">OpenCode: ${counts.opencode}</span>
      ${wait ? `<span class="pill WAIT">WAIT: ${wait}</span>` : ''}
      <span class="pill">CPU: ${cpu.toFixed(1)}%</span>
      <span class="pill">RAM: ${(mem/1024).toFixed(2)} GB</span>`;
    renderQuotas(qRes);
    renderTable();
    document.getElementById('updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
  } catch (e) { console.error(e); }
}
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def _read_sessions_ro(db_path: Path, exited: bool = False, limit: int = 120) -> list[dict]:
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return []
    try:
        cond = "ended_at_ms > 0" if exited else "ended_at_ms = 0"
        order = "last_seen_ms DESC" if exited else "peak_cpu_pct DESC"
        rows = conn.execute(f"SELECT * FROM sessions WHERE {cond} ORDER BY {order} LIMIT ?", (limit,)).fetchall()
        res = []
        for r in rows:
            d = dict(r)
            if not exited:
                # Attach latest sample cpu_pct/mem_mb if available
                srow = conn.execute(
                    "SELECT cpu_pct, mem_mb FROM samples WHERE session_key = ? ORDER BY ts_ms DESC LIMIT 1",
                    (d["session_key"],),
                ).fetchone()
                d["cpu_pct"] = float(srow["cpu_pct"]) if srow else float(d["peak_cpu_pct"])
                d["mem_mb"] = float(srow["mem_mb"]) if srow else float(d["peak_mem_mb"])
            res.append(d)
        if not exited:
            res.sort(key=lambda x: (x.get("cpu_pct", 0.0), x.get("mem_mb", 0.0)), reverse=True)
        return res
    finally:
        conn.close()


def _read_stats_ro(db_path: Path) -> dict:
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return {}
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS total_sessions, COALESCE(SUM(tokens_total), 0) AS total_tokens FROM sessions"
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _make_handler(db_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/" or path == "/index.html":
                body = INDEX_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/live":
                self._send_json({"sessions": _read_sessions_ro(db_path, exited=False)})
            elif path == "/api/history":
                self._send_json({"sessions": _read_sessions_ro(db_path, exited=True)})
            elif path == "/api/quotas":
                self._send_json(
                    {
                        "claude": get_claude_quota(),
                        "codex": refresh_all_codex_quotas(),
                        "opencode": get_opencode_totals(),
                        "stats": _read_stats_ro(db_path),
                    }
                )
            else:
                self.send_error(404)

    return Handler


def run_web_server(
    host: str = "0.0.0.0",
    port: int = 8765,
    db_path: Path | None = None,
    collect_interval: float | None = None,
) -> None:
    """Run HTTP dashboard server, optionally with a background collector thread (--serve)."""
    resolved_db = db_path or DEFAULT_DB_PATH
    stop_event = threading.Event()

    def _collector_loop() -> None:
        collector = AgentCollector()
        store = HistoryStore(resolved_db)
        collector.collect()
        time.sleep(0.35)
        try:
            while not stop_event.is_set():
                sessions = collector.collect()
                store.record_snapshot(sessions, sample_metrics=True)
                stop_event.wait(collect_interval or 10.0)
        finally:
            store.close()

    if collect_interval is not None:
        t = threading.Thread(target=_collector_loop, daemon=True)
        t.start()

    server = ThreadingHTTPServer((host, port), _make_handler(resolved_db))

    def _shutdown(signum, frame) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
