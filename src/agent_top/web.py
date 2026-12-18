"""Lightweight stdlib web dashboard & background collector for vcagentmon."""

from __future__ import annotations

import json
import signal
import threading
import time
from datetime import datetime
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


def _model_rates(model: str) -> tuple[float, float, float]:
    """Return (in_per_M, out_per_M, cache_per_M) USD rates."""
    m = (model or "").lower()
    if "opus" in m:
        return 15.0, 75.0, 1.50
    if "haiku" in m:
        return 0.80, 4.0, 0.08
    if "gpt" in m or "codex" in m or "o3" in m or "o4" in m:
        return 2.50, 10.0, 0.25
    # Default / Sonnet
    return 3.0, 15.0, 0.30


def _estimate_cost(model: str, t_in: int, t_out: int, t_cache: int) -> tuple[float, float]:
    """Return (estimated_cost_usd, cache_savings_usd)."""
    r_in, r_out, r_cache = _model_rates(model)
    cost = (t_in * r_in + t_out * r_out + t_cache * r_cache) / 1_000_000.0
    savings = (t_cache * max(0.0, r_in - r_cache)) / 1_000_000.0
    return round(cost, 4), round(savings, 4)


def _project_name(cwd: str) -> str:
    if not cwd:
        return "unknown"
    p = Path(cwd)
    parts = p.parts
    if "projects" in parts:
        idx = parts.index("projects")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return p.name or cwd


INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vcagentmon — AI Agent Observability</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
  :root {
    --bg: #0b0f17; --card: #131924; --card2: #182030; --border: #253047;
    --text: #e6edf3; --dim: #8b9bb4; --claude: #e07a5f; --codex: #10b981;
    --agy: #3b82f6; --opencode: #a855f7; --green: #22c55e; --yellow: #eab308;
    --orange: #f59e0b; --red: #ef4444; --cyan: #38bdf8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); font-size: 13px; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  header { padding: 14px 22px; background: var(--card); border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between; }
  .brand { font-weight: 700; font-size: 16px; display: flex; align-items: center; gap: 10px; }
  .brand span.dot { width: 9px; height: 9px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px var(--green); display: inline-block; }
  .tabs { display: flex; gap: 6px; }
  .tab { background: transparent; color: var(--dim); border: 1px solid transparent; padding: 6px 14px; border-radius: 7px; cursor: pointer; font-weight: 600; font-size: 13px; }
  .tab:hover { color: var(--text); background: var(--card2); }
  .tab.active { color: var(--cyan); background: rgba(56,189,248,0.1); border-color: rgba(56,189,248,0.35); }
  .wrap { padding: 18px 22px; max-width: 1600px; margin: 0 auto; display: grid; gap: 16px; }
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 14px; }
  .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 14px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .card h3 { margin: 0 0 10px 0; font-size: 11px; color: var(--dim); text-transform: uppercase; letter-spacing: 0.7px; display: flex; justify-content: space-between; align-items: center; }
  .big { font-size: 24px; font-weight: 700; letter-spacing: -0.5px; }
  .sub { font-size: 12px; color: var(--dim); margin-top: 4px; }
  .bar-bg { height: 7px; background: #1e293b; border-radius: 4px; overflow: hidden; margin-top: 5px; }
  .bar-fg { height: 100%; border-radius: 4px; transition: width .3s; }
  .q-row { margin-top: 7px; font-size: 12px; }
  .q-head { display: flex; justify-content: space-between; gap: 8px; }
  .filters { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  button.btn, input { background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 6px 11px; font-size: 12px; }
  button.btn { cursor: pointer; }
  button.btn.active { border-color: var(--cyan); color: var(--cyan); background: rgba(56,189,248,0.08); }
  table { width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  th, td { padding: 8px 11px; border-bottom: 1px solid #1e2738; text-align: left; white-space: nowrap; }
  th { color: var(--dim); font-size: 11px; text-transform: uppercase; background: #101520; letter-spacing: 0.5px; }
  tbody tr { cursor: pointer; }
  tbody tr:hover td { background: var(--card2); }
  .BUSY { color: var(--green); font-weight: 700; } .WAIT { color: var(--orange); font-weight: 700; }
  .IDLE { color: var(--dim); } .DAEMON { color: var(--cyan); } .EXITED { color: var(--red); }
  .t-claude { color: var(--claude); font-weight: 700; } .t-codex { color: var(--codex); font-weight: 700; }
  .t-agy { color: var(--agy); font-weight: 700; } .t-opencode { color: var(--opencode); font-weight: 700; }
  .truncate { max-width: 220px; overflow: hidden; text-overflow: ellipsis; }
  .stat-row { display: grid; grid-template-columns: 150px 1fr 110px; gap: 10px; align-items: center; margin: 8px 0; font-size: 12px; }
  .heatmap { display: grid; grid-template-columns: repeat(24, 1fr); gap: 4px; margin-top: 8px; }
  .hm-cell { height: 28px; border-radius: 4px; display: flex; align-items: center; justify-content: center; font-size: 10px; color: rgba(255,255,255,0.75); border: 1px solid rgba(255,255,255,0.04); }
  .alert-item { display: flex; justify-content: space-between; align-items: center; padding: 7px 10px; border-radius: 6px; background: var(--card2); margin-bottom: 6px; cursor: pointer; border: 1px solid transparent; }
  .alert-item:hover { border-color: var(--cyan); }
  .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,0.75); display: none; align-items: center; justify-content: center; z-index: 50; padding: 20px; }
  .modal-bg.open { display: flex; }
  .modal { background: var(--card); border: 1px solid var(--cyan); border-radius: 12px; width: min(980px, 95vw); max-height: 86vh; display: flex; flex-direction: column; overflow: hidden; }
  .modal-head { padding: 14px 18px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .modal-body { padding: 16px 18px; overflow-y: auto; display: grid; gap: 10px; }
  .turn { padding: 9px 12px; border-radius: 7px; background: #0d121b; border: 1px solid #222c40; white-space: pre-wrap; word-break: break-word; font-size: 12px; }
  .turn-role { font-weight: 700; font-size: 11px; margin-bottom: 3px; }
  .r-USER { color: var(--cyan); } .r-ASSISTANT { color: var(--green); } .r-TOOL { color: #c084fc; } .r-PROMPT { color: var(--yellow); }
  .view { display: none; gap: 16px; }
  .view.active { display: grid; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span class="dot"></span>
    <span>vcagentmon</span>
    <span style="color:var(--dim);font-weight:400;font-size:13px;">AI Coding Fleet Observability</span>
  </div>
  <div class="tabs">
    <button class="tab active" onclick="switchTab('overview', this)">Overview &amp; Analytics</button>
    <button class="tab" onclick="switchTab('live', this)">Live Fleet <span id="tab-live-cnt" class="mono"></span></button>
    <button class="tab" onclick="switchTab('history', this)">History <span id="tab-hist-cnt" class="mono"></span></button>
  </div>
  <div id="updated" class="mono" style="color:var(--dim);font-size:12px;"></div>
</header>

<div class="wrap">
  <!-- KPI + Quota Row -->
  <div class="kpi-grid" id="top-cards"></div>

  <!-- VIEW 1: OVERVIEW & ANALYTICS -->
  <div id="view-overview" class="view active">
    <div class="grid-2">
      <div class="card">
        <h3>Active &amp; Busy Agents Over Time</h3>
        <div style="height:210px;"><canvas id="chart-timeline"></canvas></div>
      </div>
      <div class="card">
        <h3>Token Distribution by Model</h3>
        <div style="height:210px;"><canvas id="chart-models"></canvas></div>
      </div>
    </div>

    <div class="grid-3">
      <div class="card">
        <h3>Top Projects / Repositories</h3>
        <div id="by-project"></div>
      </div>
      <div class="card">
        <h3>By Runtime / Tool</h3>
        <div id="by-tool"></div>
        <h3 style="margin-top:16px;">24h Activity Heatmap (Sessions / Hour)</h3>
        <div id="heatmap" class="heatmap"></div>
      </div>
      <div class="card">
        <h3>Attention Needed (WAIT &amp; High Context &ge;75%)</h3>
        <div id="attention-list"></div>
      </div>
    </div>
  </div>

  <!-- VIEW 2 & 3: LIVE FLEET / HISTORY TABLE -->
  <div id="view-table" class="view">
    <div class="filters">
      <button class="btn active" onclick="setTool('all', this)">All</button>
      <button class="btn" onclick="setTool('claude', this)">Claude</button>
      <button class="btn" onclick="setTool('codex', this)">Codex</button>
      <button class="btn" onclick="setTool('agy', this)">Agy</button>
      <button class="btn" onclick="setTool('opencode', this)">OpenCode</button>
      <button id="btn-wait" class="btn" onclick="toggleWait(this)">WAIT only</button>
      <input id="search" placeholder="Filter by task, prompt, project, model..." oninput="renderTable()" style="min-width:260px;">
    </div>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr><th>Tool</th><th>State</th><th>Action</th><th>Name / Task</th><th>Prompt</th><th>Model</th><th>Project</th><th>In</th><th>Out</th><th>Cache</th><th>Ctx%</th><th>Est $</th><th>Uptime</th></tr>
        </thead>
        <tbody id="tbody" class="mono"></tbody>
      </table>
    </div>
  </div>
</div>

<div id="modal-bg" class="modal-bg" onclick="if(event.target===this) closeModal()">
  <div class="modal">
    <div class="modal-head">
      <div id="modal-title" style="font-weight:700;">Session Replay</div>
      <button class="btn" onclick="closeModal()">Close (Esc)</button>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>

<script>
let activeTab = 'overview', toolFilter = 'all', onlyWait = false;
let liveRows = [], histRows = [], timelineChart = null, modelChart = null;

function esc(s) { return String(s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtNum(n) { if (!n) return '-'; if (n >= 1e9) return (n/1e9).toFixed(2)+'B'; if (n >= 1e6) return (n/1e6).toFixed(1)+'M'; if (n >= 1e3) return (n/1e3).toFixed(1)+'k'; return String(n); }
function fmtDur(ms) {
  let s = Math.max(0, Math.floor(ms/1000));
  if (s < 60) return s+'s'; if (s < 3600) return Math.floor(s/60)+'m'+(s%60).toString().padStart(2,'0')+'s';
  let h = Math.floor(s/3600), m = Math.floor((s%3600)/60);
  return h < 24 ? h+'h'+m.toString().padStart(2,'0')+'m' : Math.floor(h/24)+'d'+(h%24)+'h';
}
function fmtReset(ts) {
  if (!ts) return '';
  const sec = Math.max(0, Math.floor(ts - Date.now()/1000));
  const dt = new Date(ts * 1000);
  const hhmm = dt.toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', hour12:false});
  if (sec >= 86400) {
    const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600);
    const ddmm = dt.toLocaleDateString([], {day:'2-digit', month:'2-digit'});
    return `${d}d${h}h · ${ddmm} ${hhmm}`;
  }
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return `${h ? h+'h'+String(m).padStart(2,'0')+'m' : m+'m'} · ${hhmm}`;
}
function barColor(p) { return p < 20 ? 'var(--red)' : (p < 50 ? 'var(--yellow)' : 'var(--green)'); }

function switchTab(tab, el) {
  activeTab = tab;
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('view-overview').classList.toggle('active', tab === 'overview');
  document.getElementById('view-table').classList.toggle('active', tab !== 'overview');
  if (tab !== 'overview') renderTable();
}
function setTool(t, el) { toolFilter = t; document.querySelectorAll('#view-table .filters .btn').forEach(b => { if (!b.id) b.classList.remove('active'); }); el.classList.add('active'); renderTable(); }
function toggleWait(el) { onlyWait = !onlyWait; el.classList.toggle('active', onlyWait); renderTable(); }

function renderTopCards(q, analytics) {
  const sum = analytics.summary || {};
  const busy = liveRows.filter(s => s.status === 'BUSY').length;
  const wait = liveRows.filter(s => s.status === 'WAIT').length;
  const hiCtx = liveRows.filter(s => (s.context_pct || 0) >= 75).length;

  let html = `
    <div class="card">
      <h3>Fleet Status</h3>
      <div class="big">${liveRows.length} <span style="font-size:13px;color:var(--dim);font-weight:400;">live (${busy} busy)</span></div>
      <div class="sub">
        <span class="WAIT">${wait} WAIT</span> &nbsp;·&nbsp;
        <span style="color:${hiCtx ? 'var(--red)' : 'var(--dim)'}">${hiCtx} CTX &ge;75%</span> &nbsp;·&nbsp;
        <span>${sum.total_sessions || 0} total DB</span>
      </div>
    </div>
    <div class="card">
      <h3>Tokens &amp; Cache Efficiency</h3>
      <div class="big">${fmtNum(sum.total_tokens || 0)}</div>
      <div class="sub">In ${fmtNum(sum.total_in)} · Out ${fmtNum(sum.total_out)} · <span style="color:var(--green)">${(sum.cache_hit_pct||0).toFixed(1)}% cache hit</span></div>
    </div>
    <div class="card">
      <h3>API Equivalent Cost</h3>
      <div class="big" style="color:var(--yellow)">$${(sum.est_cost_usd || 0).toFixed(2)}</div>
      <div class="sub">Cache saved: <span style="color:var(--green)">$${(sum.cache_savings_usd || 0).toFixed(2)}</span></div>
    </div>`;

  const c = q.claude || {};
  if (c['5h_rem'] !== undefined || c['7d_rem'] !== undefined) {
    html += `<div class="card"><h3 style="color:var(--claude)">Claude Quota</h3>`
      + (c['5h_rem'] !== undefined ? `<div class="q-row"><div class="q-head"><span>5h: <b>${c['5h_rem']}%</b></span><span class="mono" style="color:var(--dim)">${fmtReset(c['5h_reset'])}</span></div><div class="bar-bg"><div class="bar-fg" style="width:${c['5h_rem']}%;background:${barColor(c['5h_rem'])}"></div></div></div>` : '')
      + (c['7d_rem'] !== undefined ? `<div class="q-row"><div class="q-head"><span>7d: <b>${c['7d_rem']}%</b></span><span class="mono" style="color:var(--dim)">${fmtReset(c['7d_reset'])}</span></div><div class="bar-bg"><div class="bar-fg" style="width:${c['7d_rem']}%;background:${barColor(c['7d_rem'])}"></div></div></div>` : '')
      + `</div>`;
  }
  for (const [acct, info] of Object.entries(q.codex || {})) {
    html += `<div class="card"><h3 style="color:var(--codex)">Codex [${esc(acct)}]</h3>`
      + (info['5h_rem'] !== undefined ? `<div class="q-row"><div class="q-head"><span>5h: <b>${info['5h_rem']}%</b></span><span class="mono" style="color:var(--dim)">${fmtReset(info['5h_reset'])}</span></div><div class="bar-bg"><div class="bar-fg" style="width:${info['5h_rem']}%;background:${barColor(info['5h_rem'])}"></div></div></div>` : '')
      + (info['7d_rem'] !== undefined ? `<div class="q-row"><div class="q-head"><span>7d: <b>${info['7d_rem']}%</b></span><span class="mono" style="color:var(--dim)">${fmtReset(info['7d_reset'])}</span></div><div class="bar-bg"><div class="bar-fg" style="width:${info['7d_rem']}%;background:${barColor(info['7d_rem'])}"></div></div></div>` : '')
      + `</div>`;
  }
  document.getElementById('top-cards').innerHTML = html;
}

function renderAnalytics(data) {
  // 1. Timeline Chart (Active vs Busy agents)
  const pts = data.timeline || [];
  const labels = pts.map(p => new Date(p.ts_ms).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', hour12:false}));
  const activeVals = pts.map(p => p.active_cnt);
  const busyVals = pts.map(p => p.busy_cnt);
  if (window.Chart) {
    if (!timelineChart) {
      timelineChart = new Chart(document.getElementById('chart-timeline'), {
        type: 'line',
        data: { labels, datasets: [
          { label: 'Active Agents', data: activeVals, borderColor: '#38bdf8', backgroundColor: 'rgba(56,189,248,0.12)', fill: true, tension: 0.3, pointRadius: 0 },
          { label: 'Busy Agents', data: busyVals, borderColor: '#22c55e', backgroundColor: 'rgba(34,197,94,0.15)', fill: true, tension: 0.3, pointRadius: 0 },
        ]},
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { labels: { color: '#8b9bb4' } } }, scales: { x: { ticks: { color: '#8b9bb4', maxTicksLimit: 8 }, grid: { color: '#1e2738' } }, y: { beginAtZero: true, ticks: { color: '#8b9bb4' }, grid: { color: '#1e2738' } } } }
      });
    } else {
      timelineChart.data.labels = labels;
      timelineChart.data.datasets[0].data = activeVals;
      timelineChart.data.datasets[1].data = busyVals;
      timelineChart.update('none');
    }
  }

  // 2. Models Doughnut
  const models = (data.by_model || []).filter(m => m.tokens > 0);
  const palette = ['#38bdf8', '#e07a5f', '#10b981', '#a855f7', '#eab308', '#f43f5e'];
  if (window.Chart && models.length) {
    if (!modelChart) {
      modelChart = new Chart(document.getElementById('chart-models'), {
        type: 'doughnut',
        data: { labels: models.map(m => `${m.model} (${fmtNum(m.tokens)})`), datasets: [{ data: models.map(m => m.tokens), backgroundColor: palette, borderColor: '#131924', borderWidth: 2 }] },
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { position: 'right', labels: { color: '#e6edf3', boxWidth: 12 } } } }
      });
    } else {
      modelChart.data.labels = models.map(m => `${m.model} (${fmtNum(m.tokens)})`);
      modelChart.data.datasets[0].data = models.map(m => m.tokens);
      modelChart.update('none');
    }
  }

  // 3. Top Projects
  const projs = data.by_project || [];
  const maxP = Math.max(1, ...projs.map(p => p.tokens || p.cnt));
  document.getElementById('by-project').innerHTML = projs.map(p => `
    <div class="stat-row">
      <span class="truncate" title="${esc(p.project)}"><b>${esc(p.project)}</b> <span style="color:var(--dim)">(${p.cnt})</span></span>
      <div class="bar-bg"><div class="bar-fg" style="width:${Math.max(4, Math.round(((p.tokens||p.cnt)*100)/maxP))}%;background:var(--cyan)"></div></div>
      <span class="mono" style="text-align:right;color:var(--dim)">${fmtNum(p.tokens)} · $${(p.cost_usd||0).toFixed(1)}</span>
    </div>`).join('') || '<span style="color:var(--dim)">No project data yet</span>';

  // 4. By Runtime / Tool
  const tools = data.by_tool || [];
  const maxT = Math.max(1, ...tools.map(x => x.tokens || x.cnt));
  document.getElementById('by-tool').innerHTML = tools.map(t => `
    <div class="stat-row">
      <span class="t-${esc(t.tool)}">${esc(t.tool.toUpperCase())} (${t.cnt})</span>
      <div class="bar-bg"><div class="bar-fg" style="width:${Math.max(4, Math.round(((t.tokens||t.cnt)*100)/maxT))}%;background:var(--${esc(t.tool)}, var(--cyan))"></div></div>
      <span class="mono" style="text-align:right;color:var(--dim)">${fmtNum(t.tokens)} · ${fmtDur(t.runtime_ms)}</span>
    </div>`).join('');

  // 5. 24h Heatmap
  const hm = data.heatmap || Array(24).fill(0);
  const maxH = Math.max(1, ...hm);
  document.getElementById('heatmap').innerHTML = hm.map((cnt, hr) => {
    const alpha = cnt === 0 ? 0.06 : (0.2 + 0.75 * (cnt / maxH));
    return `<div class="hm-cell" title="${hr}:00 — ${cnt} sessions" style="background:rgba(56,189,248,${alpha.toFixed(2)})">${hr}</div>`;
  }).join('');

  // 6. Attention Needed (WAIT + High CTX)
  const alerts = liveRows.filter(s => s.status === 'WAIT' || (s.context_pct || 0) >= 75);
  document.getElementById('attention-list').innerHTML = alerts.slice(0, 8).map(s => `
    <div class="alert-item" onclick="openSession('${encodeURIComponent(s.session_key)}')">
      <div>
        <span class="t-${esc(s.tool)}">${esc(s.tool.toUpperCase())}</span>
        <b>${esc(s.name)}</b>
        <div style="color:var(--dim);font-size:11px;">${esc(s.last_action || s.prompt_preview || '-')}</div>
      </div>
      <div class="mono" style="text-align:right;">
        <span class="${esc(s.status)}">${esc(s.status)}</span>
        ${s.context_pct ? `<div style="color:${s.context_pct>=85?'var(--red)':'var(--yellow)'}">CTX ${Math.round(s.context_pct)}%</div>` : ''}
      </div>
    </div>`).join('') || '<div style="color:var(--dim)">All clear — no agents waiting or near context limit.</div>';
}

function renderTable() {
  const showHist = (activeTab === 'history');
  const q = document.getElementById('search').value.toLowerCase();
  const rows = (showHist ? histRows : liveRows).filter(r => {
    if (toolFilter !== 'all' && r.tool !== toolFilter) return false;
    if (!showHist && onlyWait && r.status !== 'WAIT') return false;
    if (q && !(`${r.name} ${r.prompt_preview} ${r.project} ${r.model} ${r.cwd}`.toLowerCase().includes(q))) return false;
    return true;
  });
  const now = Date.now();
  document.getElementById('tbody').innerHTML = rows.map(r => {
    const toolLbl = (r.account && r.account !== 'default') ? `${r.tool.toUpperCase()}:${r.account}` : r.tool.toUpperCase();
    const dur = showHist ? (r.ended_at_ms - r.started_at_ms) : (now - (r.started_at_ms || r.last_seen_ms));
    const inVal = (r.tool === 'agy' && r.step_count) ? `${r.step_count}st` : fmtNum(r.tokens_in);
    const outVal = r.tool === 'agy' ? '-' : fmtNum(r.tokens_out);
    const cacheVal = r.tool === 'agy' ? '-' : fmtNum(r.tokens_cache);
    const ctxVal = r.context_pct ? `${Math.round(r.context_pct)}%` : '-';
    const ctxCol = (r.context_pct >= 85) ? 'var(--red)' : (r.context_pct >= 65 ? 'var(--yellow)' : 'var(--text)');
    return `<tr onclick="openSession('${encodeURIComponent(r.session_key)}')">
      <td class="t-${esc(r.tool)}">${esc(toolLbl)}</td>
      <td class="${esc(r.status)}">${esc(r.status)}</td>
      <td>${esc(r.last_action || '-')}</td>
      <td class="truncate" title="${esc(r.name)}">${esc(r.name)}</td>
      <td class="truncate" style="color:var(--dim)" title="${esc(r.prompt_preview)}">${esc(r.prompt_preview || '-')}</td>
      <td>${esc(r.model || '-')}</td>
      <td>${esc(r.project || '-')}</td>
      <td>${inVal}</td>
      <td>${outVal}</td>
      <td style="color:var(--dim)">${cacheVal}</td>
      <td style="color:${ctxCol}">${ctxVal}</td>
      <td style="color:var(--yellow)">${r.est_cost_usd ? '$'+r.est_cost_usd.toFixed(2) : '-'}</td>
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
  let html = `<div class="mono" style="color:var(--dim);font-size:12px;">
    <b>CWD:</b> ${esc(s.cwd||'-')} &nbsp;|&nbsp; <b>Branch:</b> ${esc(s.git_branch||'-')} &nbsp;|&nbsp; <b>Model:</b> ${esc(s.model||'-')}<br>
    <b>Tokens:</b> in=${fmtNum(s.tokens_in)} out=${fmtNum(s.tokens_out)} cache=${fmtNum(s.tokens_cache)} total=${fmtNum(s.tokens_total)}<br>
    <b>Cmd:</b> ${esc(s.cmdline||'-')}
  </div>`;
  if (s.prompt_preview) html += `<div class="turn"><div class="turn-role r-PROMPT">INITIAL PROMPT</div>${esc(s.prompt_preview)}</div>`;
  for (const [role, txt] of (data.turns || [])) html += `<div class="turn"><div class="turn-role r-${esc(role)}">${esc(role)}</div>${esc(txt)}</div>`;
  document.getElementById('modal-body').innerHTML = html;
}
function closeModal() { document.getElementById('modal-bg').classList.remove('open'); }
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

async function refresh() {
  try {
    const [liveRes, histRes, qRes, anRes] = await Promise.all([
      fetch('/api/live').then(r => r.json()),
      fetch('/api/history').then(r => r.json()),
      fetch('/api/quotas').then(r => r.json()),
      fetch('/api/analytics').then(r => r.json()),
    ]);
    liveRows = liveRes.sessions || [];
    histRows = histRes.sessions || [];
    document.getElementById('tab-live-cnt').textContent = `(${liveRows.length})`;
    document.getElementById('tab-hist-cnt').textContent = `(${histRows.length})`;
    renderTopCards(qRes, anRes);
    if (activeTab === 'overview') renderAnalytics(anRes);
    else renderTable();
    document.getElementById('updated').textContent = new Date().toLocaleTimeString([], {hour12:false});
  } catch (e) { console.error(e); }
}
refresh();
setInterval(refresh, 6000);
</script>
</body>
</html>
"""


def _enrich_row(d: dict) -> dict:
    d["project"] = _project_name(d.get("cwd", ""))
    cost, savings = _estimate_cost(
        d.get("model", ""),
        int(d.get("tokens_in") or 0),
        int(d.get("tokens_out") or 0),
        int(d.get("tokens_cache") or 0),
    )
    d["est_cost_usd"] = cost
    d["cache_savings_usd"] = savings
    return d


def _read_sessions_ro(db_path: Path, exited: bool = False, limit: int = 150) -> list[dict]:
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return []
    try:
        cond = "ended_at_ms > 0" if exited else "ended_at_ms = 0"
        order = "last_seen_ms DESC" if exited else "tokens_total DESC"
        rows = conn.execute(f"SELECT * FROM sessions WHERE {cond} ORDER BY {order} LIMIT ?", (limit,)).fetchall()
        return [_enrich_row(dict(r)) for r in rows]
    finally:
        conn.close()


_ANALYTICS_CACHE: tuple[float, dict] = (0.0, {})


def _read_analytics_ro(db_path: Path) -> dict:
    global _ANALYTICS_CACHE
    now = time.time()
    if (now - _ANALYTICS_CACHE[0]) < 10.0 and _ANALYTICS_CACHE[1]:
        return _ANALYTICS_CACHE[1]
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return {}
    try:
        all_rows = [dict(r) for r in conn.execute("SELECT * FROM sessions").fetchall()]
        tot_in = sum(int(r.get("tokens_in") or 0) for r in all_rows)
        tot_out = sum(int(r.get("tokens_out") or 0) for r in all_rows)
        tot_cache = sum(int(r.get("tokens_cache") or 0) for r in all_rows)
        tot_tokens = sum(int(r.get("tokens_total") or 0) for r in all_rows)
        denom = tot_in + tot_cache
        cache_hit_pct = (tot_cache / denom * 100.0) if denom > 0 else 0.0

        est_cost = 0.0
        cache_savings = 0.0
        proj_map: dict[str, dict] = {}
        heatmap = [0] * 24

        for r in all_rows:
            cost, sav = _estimate_cost(
                r.get("model", ""),
                int(r.get("tokens_in") or 0),
                int(r.get("tokens_out") or 0),
                int(r.get("tokens_cache") or 0),
            )
            est_cost += cost
            cache_savings += sav

            proj = _project_name(r.get("cwd", ""))
            pe = proj_map.setdefault(proj, {"project": proj, "cnt": 0, "tokens": 0, "cost_usd": 0.0})
            pe["cnt"] += 1
            pe["tokens"] += int(r.get("tokens_total") or 0)
            pe["cost_usd"] += cost

            st_ms = int(r.get("started_at_ms") or 0)
            if st_ms > 0:
                hr = datetime.fromtimestamp(st_ms / 1000.0).hour
                heatmap[hr] += 1

        by_project = sorted(proj_map.values(), key=lambda x: (x["tokens"], x["cnt"]), reverse=True)[:10]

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
                LIMIT 10
                """
            ).fetchall()
        ]
        timeline = [
            dict(r)
            for r in conn.execute(
                """
                SELECT (ts_ms / 60000) * 60000 AS ts_ms,
                       COUNT(DISTINCT session_key) AS active_cnt,
                       COUNT(DISTINCT CASE WHEN status = 'BUSY' THEN session_key END) AS busy_cnt
                FROM samples
                WHERE ts_ms >= ?
                GROUP BY 1
                ORDER BY 1 ASC
                LIMIT 180
                """,
                (int(time.time() * 1000) - 6 * 3600 * 1000,),
            ).fetchall()
        ]
        res = {
            "summary": {
                "total_sessions": len(all_rows),
                "total_in": tot_in,
                "total_out": tot_out,
                "total_cache": tot_cache,
                "total_tokens": tot_tokens,
                "cache_hit_pct": round(cache_hit_pct, 1),
                "est_cost_usd": round(est_cost, 2),
                "cache_savings_usd": round(cache_savings, 2),
            },
            "by_project": by_project,
            "by_tool": by_tool,
            "by_model": by_model,
            "timeline": timeline,
            "heatmap": heatmap,
        }
        _ANALYTICS_CACHE = (now, res)
        return res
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
