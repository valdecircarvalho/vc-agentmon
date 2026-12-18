"""Lightweight stdlib web dashboard & background collector for vcagentmon."""

from __future__ import annotations

import json
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from agent_top.collectors import AgentCollector
from agent_top.collectors.claude import get_claude_quota
from agent_top.collectors.codex import refresh_all_codex_quotas
from agent_top.collectors.opencode import get_opencode_totals
from agent_top.collectors.proc_utils import open_sqlite_ro
from agent_top.db import DEFAULT_DB_PATH, HistoryStore
from agent_top.models import AgentSession
from agent_top.transcript import read_recent_turns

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
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .card h3 { margin: 0 0 8px 0; font-size: 12px; color: var(--dim); text-transform: uppercase; letter-spacing: 0.5px; }
  .big { font-size: 20px; font-weight: 700; }
  .bar-bg { height: 8px; background: #21262d; border-radius: 4px; overflow: hidden; margin-top: 4px; }
  .bar-fg { height: 100%; transition: width .3s; }
  table { width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
  th, td { padding: 7px 10px; border-bottom: 1px solid #21262d; text-align: left; white-space: nowrap; }
  th { color: var(--dim); font-size: 11px; text-transform: uppercase; background: #11161d; }
  tbody tr { cursor: pointer; }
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
  .truncate { max-width: 220px; overflow: hidden; text-overflow: ellipsis; }
  .stat-row { display: grid; grid-template-columns: 140px 1fr 90px; gap: 8px; align-items: center; margin: 6px 0; font-size: 12px; }
  .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,0.72); display: none; align-items: center; justify-content: center; z-index: 50; padding: 20px; }
  .modal-bg.open { display: flex; }
  .modal { background: var(--card); border: 1px solid var(--cyan); border-radius: 10px; width: min(960px, 95vw); max-height: 85vh; display: flex; flex-direction: column; overflow: hidden; }
  .modal-head { padding: 12px 16px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .modal-body { padding: 14px 16px; overflow-y: auto; display: grid; gap: 10px; }
  .turn { padding: 8px 10px; border-radius: 6px; background: #0d1117; border: 1px solid #21262d; white-space: pre-wrap; word-break: break-word; }
  .turn-role { font-weight: 700; font-size: 11px; margin-bottom: 3px; }
  .r-USER { color: var(--cyan); } .r-ASSISTANT { color: var(--green); } .r-TOOL { color: #d2a8ff; } .r-PROMPT { color: var(--yellow); }
  #analytics-view { display: none; gap: 12px; }
  #analytics-view.open { display: grid; }
</style>
</head>
<body>
<header>
  <div class="brand">vcagentmon <span style="color:var(--dim);font-weight:400;">— Live Agent Monitor & Analytics</span></div>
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
    <button id="btn-analytics" onclick="toggleAnalytics(this)">Analytics &amp; Charts</button>
    <input id="search" placeholder="Search name, prompt, cwd, model..." oninput="renderTable()">
    <span id="updated" style="margin-left:auto;color:var(--dim);"></span>
  </div>

  <div id="analytics-view">
    <div class="card">
      <h3>CPU% &amp; Active Agents Over Time (SQLite samples)</h3>
      <div id="timeline-chart" style="width:100%;height:140px;"></div>
    </div>
    <div class="grid-2">
      <div class="card"><h3>By Runtime / Tool (Sessions · Tokens · Time)</h3><div id="by-tool"></div></div>
      <div class="card"><h3>By Model (Sessions · Tokens)</h3><div id="by-model"></div></div>
    </div>
  </div>

  <div id="table-wrap" style="overflow-x:auto;">
    <table>
      <thead>
        <tr><th>Tool</th><th>PID</th><th>State</th><th>Action</th><th>Name / Task</th><th>Prompt</th><th>Model</th><th>CWD</th><th>CPU%</th><th>Mem</th><th>In</th><th>Out</th><th>Ctx%</th><th>Uptime</th></tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
</div>

<div id="modal-bg" class="modal-bg" onclick="if(event.target===this) closeModal()">
  <div class="modal">
    <div class="modal-head">
      <div id="modal-title" style="font-weight:700;">Session Details</div>
      <button onclick="closeModal()">Close (Esc)</button>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>

<script>
let toolFilter = 'all', onlyWait = false, showHist = false, showAnalytics = false;
let liveRows = [], histRows = [];
function esc(s) { return String(s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtNum(n) { if (!n) return '-'; if (n >= 1e9) return (n/1e9).toFixed(2)+'B'; if (n >= 1e6) return (n/1e6).toFixed(1)+'M'; if (n >= 1e3) return (n/1e3).toFixed(1)+'k'; return String(n); }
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
function toggleAnalytics(el) { showAnalytics = !showAnalytics; el.classList.toggle('active', showAnalytics); document.getElementById('analytics-view').classList.toggle('open', showAnalytics); if (showAnalytics) loadAnalytics(); }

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
    html += `<div class="card"><h3 style="color:var(--codex)">Codex [${esc(acct)}]</h3>`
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
    if (q && !(`${r.name} ${r.prompt_preview} ${r.cwd} ${r.model} ${r.git_branch} ${r.pid}`.toLowerCase().includes(q))) return false;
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
    return `<tr onclick="openSession('${encodeURIComponent(r.session_key)}')">
      <td class="t-${esc(r.tool)}">${esc(toolLbl)}</td>
      <td>${r.pid}</td>
      <td class="badge ${esc(r.status)}">${esc(r.status)}</td>
      <td>${esc(r.last_action || '-')}</td>
      <td class="truncate" title="${esc(r.name)}">${esc(r.name)}</td>
      <td class="truncate" style="color:var(--dim)" title="${esc(r.prompt_preview)}">${esc(r.prompt_preview || '-')}</td>
      <td>${esc(r.model || '-')}</td>
      <td class="truncate" title="${esc(r.cwd)}">${esc((r.cwd||'').replace('/home/valdecir','~'))}</td>
      <td>${(cpu||0).toFixed(1)}%</td>
      <td>${Math.round(mem||0)}M</td>
      <td>${inVal}</td>
      <td>${outVal}</td>
      <td>${ctxVal}</td>
      <td>${fmtDur(dur)}</td>
    </tr>`;
  }).join('');
}

async function openSession(encodedKey) {
  document.getElementById('modal-bg').classList.add('open');
  document.getElementById('modal-title').textContent = 'Loading...';
  document.getElementById('modal-body').innerHTML = '';
  const data = await fetch(`/api/session/turns?key=${encodedKey}`).then(r => r.json());
  const s = data.session || {};
  document.getElementById('modal-title').innerHTML = `<span class="t-${esc(s.tool)}">${esc((s.tool||'').toUpperCase())}</span> ${esc(s.name || s.session_key)} <span style="color:var(--dim);font-weight:400">(pid=${s.pid||0})</span>`;
  let html = `<div style="color:var(--dim);font-size:12px;">
    <b>CWD:</b> ${esc(s.cwd||'-')} &nbsp;|&nbsp; <b>Branch:</b> ${esc(s.git_branch||'-')} &nbsp;|&nbsp; <b>Model:</b> ${esc(s.model||'-')}<br>
    <b>Tokens:</b> in=${fmtNum(s.tokens_in)} out=${fmtNum(s.tokens_out)} cache=${fmtNum(s.tokens_cache)} total=${fmtNum(s.tokens_total)} &nbsp;|&nbsp; <b>Peak CPU/Mem:</b> ${(s.peak_cpu_pct||0).toFixed(1)}% / ${Math.round(s.peak_mem_mb||0)}M<br>
    <b>Cmd:</b> ${esc(s.cmdline||'-')}
  </div>`;
  if (s.prompt_preview) {
    html += `<div class="turn"><div class="turn-role r-PROMPT">INITIAL PROMPT</div>${esc(s.prompt_preview)}</div>`;
  }
  for (const [role, txt] of (data.turns || [])) {
    html += `<div class="turn"><div class="turn-role r-${esc(role)}">${esc(role)}</div>${esc(txt)}</div>`;
  }
  document.getElementById('modal-body').innerHTML = html;
}
function closeModal() { document.getElementById('modal-bg').classList.remove('open'); }
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

async function loadAnalytics() {
  const data = await fetch('/api/analytics').then(r => r.json());
  const tools = data.by_tool || [];
  const maxT = Math.max(1, ...tools.map(x => x.tokens || 0));
  document.getElementById('by-tool').innerHTML = tools.map(t => `
    <div class="stat-row">
      <span class="t-${esc(t.tool)}">${esc(t.tool.toUpperCase())} (${t.cnt})</span>
      <div class="bar-bg"><div class="bar-fg" style="width:${Math.max(4, Math.round((t.tokens||0)*100/maxT))}%;background:var(--${esc(t.tool)}, var(--cyan))"></div></div>
      <span style="text-align:right;color:var(--dim)">${fmtNum(t.tokens)} · ${fmtDur(t.runtime_ms)}</span>
    </div>`).join('') || '<span style="color:var(--dim)">No data yet</span>';

  const models = data.by_model || [];
  const maxM = Math.max(1, ...models.map(x => x.tokens || x.cnt));
  document.getElementById('by-model').innerHTML = models.map(m => `
    <div class="stat-row">
      <span class="truncate" title="${esc(m.model)}">${esc(m.model || 'unknown')} (${m.cnt})</span>
      <div class="bar-bg"><div class="bar-fg" style="width:${Math.max(4, Math.round(((m.tokens||m.cnt)*100)/maxM))}%;background:var(--cyan)"></div></div>
      <span style="text-align:right;color:var(--dim)">${fmtNum(m.tokens)}</span>
    </div>`).join('') || '<span style="color:var(--dim)">No data yet</span>';

  const pts = data.timeline || [];
  const el = document.getElementById('timeline-chart');
  if (pts.length < 2) { el.innerHTML = '<span style="color:var(--dim)">Collecting samples...</span>'; return; }
  const w = 900, h = 120, maxCpu = Math.max(20, ...pts.map(p => p.cpu_sum));
  const poly = pts.map((p, i) => `${(i * w / (pts.length - 1)).toFixed(1)},${(h - (p.cpu_sum / maxCpu) * (h - 16) - 8).toFixed(1)}`).join(' ');
  const t0 = new Date(pts[0].ts_ms).toLocaleTimeString(), t1 = new Date(pts[pts.length-1].ts_ms).toLocaleTimeString();
  el.innerHTML = `<svg viewBox="0 0 ${w} ${h}" style="width:100%;height:120px;background:#0d1117;border-radius:6px;">
    <polyline fill="none" stroke="#3fb950" stroke-width="2" points="${poly}" />
    <text x="8" y="16" fill="#8b949e" font-size="11">Peak CPU sum: ${maxCpu.toFixed(0)}%</text>
    <text x="8" y="${h-6}" fill="#8b949e" font-size="10">${t0}</text>
    <text x="${w-65}" y="${h-6}" fill="#8b949e" font-size="10">${t1}</text>
  </svg>`;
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
    if (showAnalytics) loadAnalytics();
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


def _read_analytics_ro(db_path: Path) -> dict:
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return {}
    try:
        by_tool = [
            dict(r)
            for r in conn.execute(
                """
                SELECT tool,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(tokens_total), 0) AS tokens,
                       COALESCE(SUM(CASE WHEN ended_at_ms > 0 THEN ended_at_ms - started_at_ms ELSE last_seen_ms - started_at_ms END), 0) AS runtime_ms
                FROM sessions
                GROUP BY tool
                ORDER BY tokens DESC, cnt DESC
                """
            ).fetchall()
        ]
        by_model = [
            dict(r)
            for r in conn.execute(
                """
                SELECT COALESCE(NULLIF(model, ''), 'unknown') AS model,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(tokens_total), 0) AS tokens
                FROM sessions
                GROUP BY 1
                ORDER BY tokens DESC, cnt DESC
                LIMIT 12
                """
            ).fetchall()
        ]
        timeline = [
            dict(r)
            for r in conn.execute(
                """
                SELECT (ts_ms / 60000) * 60000 AS ts_ms,
                       SUM(cpu_pct) AS cpu_sum,
                       SUM(mem_mb) AS mem_sum,
                       COUNT(DISTINCT session_key) AS active_cnt
                FROM (
                    SELECT ts_ms, session_key, AVG(cpu_pct) AS cpu_pct, AVG(mem_mb) AS mem_mb
                    FROM samples
                    WHERE ts_ms >= ?
                    GROUP BY (ts_ms / 60000), session_key
                )
                GROUP BY 1
                ORDER BY 1 ASC
                LIMIT 120
                """,
                (int(time.time() * 1000) - 6 * 3600 * 1000,),
            ).fetchall()
        ]
        return {"by_tool": by_tool, "by_model": by_model, "timeline": timeline}
    finally:
        conn.close()


def _read_session_turns_ro(db_path: Path, session_key: str) -> dict:
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return {"session": {}, "turns": []}
    try:
        row = conn.execute("SELECT * FROM sessions WHERE session_key = ?", (session_key,)).fetchone()
        if not row:
            return {"session": {}, "turns": []}
        d = dict(row)
        sess = AgentSession(
            session_key=d["session_key"],
            tool=d["tool"],
            pid=d["pid"],
            ppid=0,
            tty=d["tty"],
            status=d["status"],
            name=d["name"],
            model=d["model"],
            effort=d["effort"],
            cwd=d["cwd"],
            git_branch=d["git_branch"],
            cpu_pct=d["peak_cpu_pct"],
            mem_mb=d["peak_mem_mb"],
            uptime_sec=0.0,
            session_id=d["session_id"],
            account=d.get("account", ""),
            prompt_preview=d.get("prompt_preview", ""),
        )
        turns = read_recent_turns(sess, limit=24)
        return {"session": d, "turns": turns}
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
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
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
            elif path == "/api/analytics":
                self._send_json(_read_analytics_ro(db_path))
            elif path == "/api/session/turns":
                qs = parse_qs(parsed.query)
                key = unquote(qs.get("key", [""])[0])
                self._send_json(_read_session_turns_ro(db_path, key))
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
