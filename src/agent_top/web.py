"""Lightweight stdlib web dashboard & background collector for vcagentmon."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import re
import signal
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent_top.collectors import AgentCollector
from agent_top.collectors.proc_utils import open_sqlite_ro
from agent_top.config import get_config
from agent_top.db import DEFAULT_DB_PATH, history_filter, session_from_row
from agent_top.log import log_limited
from agent_top.pricing import estimate_cost
from agent_top.quotas import read_quotas
from agent_top.recorder import Recorder
from agent_top.sdnotify import sd_notify
from agent_top.transcript import build_resume_command, read_recent_turns

log = logging.getLogger(__name__)

STALE_AFTER_MS = 60_000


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
<title>vcagentmon — Agent Performance &amp; Quotas</title>
<script src="/static/chart.umd.js"></script>
<style>
  :root {
    --bg: #f8fafc; --sidebar: #ffffff; --card: #ffffff; --hover: #f1f5f9;
    --border: #e2e8f0; --text: #0f172a; --muted: #64748b; --subtle: #94a3b8;
    --accent: #2563eb; --green: #16a34a; --green-bg: #dcfce7;
    --orange: #d97706; --orange-bg: #fef3c7; --red: #dc2626; --red-bg: #fee2e2;
    --claude: #d97757; --codex: #059669; --agy: #2563eb; --opencode: #7c3aed;
    --shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  body.dark {
    --bg: #0f172a; --sidebar: #111827; --card: #1e293b; --hover: #263449;
    --border: #334155; --text: #f1f5f9; --muted: #94a3b8; --subtle: #64748b;
    --green-bg: rgba(22,163,74,0.18); --orange-bg: rgba(217,119,6,0.18); --red-bg: rgba(220,38,38,0.18);
    --shadow: 0 1px 3px rgba(0,0,0,0.3);
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); font-size: 13px; -webkit-font-smoothing: antialiased; }
  .num { font-variant-numeric: tabular-nums; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }

  .layout { display: grid; grid-template-columns: 240px 1fr; min-height: 100vh; }
  aside { background: var(--sidebar); border-right: 1px solid var(--border); padding: 18px 14px; display: flex; flex-direction: column; justify-content: space-between; position: sticky; top: 0; height: 100vh; }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 15px; padding: 4px 8px 16px; }
  .brand-mark { width: 28px; height: 28px; border-radius: 8px; background: var(--text); color: var(--card); display: grid; place-items: center; font-weight: 800; font-size: 13px; }
  .nav-lbl { font-size: 11px; font-weight: 600; color: var(--subtle); text-transform: uppercase; letter-spacing: 0.5px; padding: 12px 10px 6px; }
  .nav-item { display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-radius: 8px; cursor: pointer; color: var(--muted); font-weight: 500; margin-bottom: 2px; border: none; background: transparent; width: 100%; text-align: left; font-size: 13px; }
  .nav-item:hover { background: var(--hover); color: var(--text); }
  .nav-item.active { background: var(--hover); color: var(--text); font-weight: 600; }
  .nav-pill { font-size: 11px; padding: 1px 7px; border-radius: 999px; background: var(--bg); color: var(--muted); border: 1px solid var(--border); }

  .side-quotas { border-top: 1px solid var(--border); padding-top: 14px; display: grid; gap: 10px; }
  .sq-card { background: var(--bg); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .sq-title { font-size: 11px; font-weight: 600; color: var(--muted); display: flex; justify-content: space-between; margin-bottom: 6px; }
  .bar-bg { height: 6px; background: var(--border); border-radius: 999px; overflow: hidden; }
  .bar-fg { height: 100%; border-radius: 999px; transition: width .3s; }

  main { padding: 20px 26px; max-width: 1440px; width: 100%; margin: 0 auto; display: grid; gap: 18px; align-content: start; }
  .topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
  .topbar h1 { margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.3px; }
  .topbar-right { display: flex; align-items: center; gap: 8px; }
  .search-box { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 6px 12px; font-size: 13px; color: var(--text); min-width: 220px; outline: none; }
  .search-box:focus { border-color: var(--accent); }
  .icon-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); border-radius: 8px; padding: 6px 11px; cursor: pointer; font-size: 12px; font-weight: 500; }
  .icon-btn:hover { color: var(--text); background: var(--hover); }
  .icon-btn.active { color: var(--accent); border-color: var(--accent); }

  .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }
  @media (max-width: 1100px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } .layout { grid-template-columns: 1fr; } aside { display: none; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; box-shadow: var(--shadow); }
  .kpi-head { display: flex; justify-content: space-between; align-items: center; color: var(--muted); font-size: 12px; font-weight: 500; }
  .badge { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; }
  .b-green { background: var(--green-bg); color: var(--green); }
  .b-orange { background: var(--orange-bg); color: var(--orange); }
  .b-red { background: var(--red-bg); color: var(--red); }
  .b-blue { background: rgba(37,99,235,0.1); color: var(--accent); }
  .kpi-val { font-size: 28px; font-weight: 700; letter-spacing: -0.8px; margin: 8px 0 4px; display: flex; align-items: baseline; gap: 6px; }
  .kpi-sub { font-size: 12px; color: var(--muted); }
  .mini-bars { display: flex; gap: 4px; margin-top: 10px; align-items: flex-end; height: 22px; }
  .mini-bar { flex: 1; border-radius: 3px; background: var(--border); }

  .grid-main { display: grid; grid-template-columns: 1.55fr 1fr; gap: 14px; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  @media (max-width: 1100px) { .grid-main, .grid-2 { grid-template-columns: 1fr; } }

  .card-title { font-size: 14px; font-weight: 600; margin: 0 0 12px; display: flex; justify-content: space-between; align-items: center; }
  .card-title span { font-size: 12px; color: var(--muted); font-weight: 400; }

  .hm-wrap { display: grid; gap: 6px; }
  .hm-grid { display: grid; grid-template-columns: 30px repeat(24, 1fr); gap: 3px; align-items: center; }
  .hm-day { font-size: 11px; color: var(--muted); text-align: right; padding-right: 6px; }
  .hm-cell { aspect-ratio: 1; border-radius: 4px; background: var(--hover); border: 1px solid rgba(15,23,42,0.03); }
  .gh-cal { display: grid; grid-template-columns: 28px 1fr; gap: 4px 6px; align-items: stretch; width: 100%; }
  .gh-months { display: grid; grid-template-columns: repeat(53, 1fr); gap: 3px; font-size: 11px; color: var(--muted); height: 15px; }
  .gh-days { display: grid; grid-template-rows: repeat(7, 1fr); gap: 3px; font-size: 10px; color: var(--muted); align-items: center; }
  .gh-grid { display: grid; grid-template-rows: repeat(7, 1fr); grid-template-columns: repeat(53, 1fr); grid-auto-flow: column; gap: 3px; }
  .gh-sq { width: 100%; aspect-ratio: 1; border-radius: 3px; background: var(--hover); border: 1px solid rgba(27,31,35,0.06); }
  .hm-legend { display: flex; align-items: center; gap: 5px; font-size: 11px; color: var(--muted); margin-top: 8px; }
  .hm-dot { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }

  .gauges-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr)); gap: 12px; }
  .gauge-box { text-align: center; padding: 8px 4px; }
  .gauge-lbl { font-size: 12px; font-weight: 600; margin-top: 2px; }
  .gauge-sub { font-size: 11px; color: var(--muted); margin-top: 2px; }

  table { width: 100%; border-collapse: collapse; }
  th { text-align: left; font-size: 11px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; padding: 10px 12px; border-bottom: 1px solid var(--border); }
  td { padding: 10px 12px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  tbody tr { cursor: pointer; }
  tbody tr:hover { background: var(--hover); }
  .status-dot { display: inline-flex; align-items: center; gap: 6px; font-weight: 500; font-size: 12px; }
  .status-dot i { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
  .truncate { max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .inline-bar { display: flex; align-items: center; gap: 8px; min-width: 110px; }
  .inline-bar .bar-bg { flex: 1; margin: 0; }

  .view { display: none; gap: 16px; }
  .view.active { display: grid; }

  .modal-bg { position: fixed; inset: 0; background: rgba(15,23,42,0.55); backdrop-filter: blur(2px); display: none; align-items: center; justify-content: center; z-index: 50; padding: 20px; }
  .modal-bg.open { display: flex; }
  .modal { background: var(--card); border: 1px solid var(--border); border-radius: 14px; width: min(920px, 95vw); max-height: 85vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 50px rgba(0,0,0,0.2); }
  .modal-head { padding: 14px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  .modal-body { padding: 16px 20px; overflow-y: auto; display: grid; gap: 10px; }
  .turn { padding: 10px 12px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border); white-space: pre-wrap; word-break: break-word; font-size: 12px; }
  .turn-role { font-weight: 700; font-size: 11px; margin-bottom: 4px; text-transform: uppercase; }
</style>
</head>
<body>
<div class="layout">
  <aside>
    <div>
      <div class="brand">
        <div class="brand-mark">vc</div>
        <span>vcagentmon</span>
      </div>
      <div class="nav-lbl">Observability</div>
      <button class="nav-item active" data-act="tab" data-arg="overview">Overview <span class="nav-pill" id="nav-busy">-</span></button>
      <button class="nav-item" data-act="tab" data-arg="live">Live Fleet <span class="nav-pill" id="nav-live">-</span></button>
      <button class="nav-item" data-act="tab" data-arg="history">History <span class="nav-pill" id="nav-hist">-</span></button>
      <button class="nav-item" data-act="tab" data-arg="projects">Projects <span class="nav-pill" id="nav-proj">-</span></button>
    </div>

    <div class="side-quotas" id="side-quotas"></div>
  </aside>

  <main>
    <div class="topbar">
      <h1 id="page-title">Fleet Performance</h1>
      <div class="topbar-right">
        <input id="search" class="search-box" placeholder="Search task, prompt, project...">
        <button class="icon-btn" id="btn-wait" data-act="wait">WAIT only</button>
        <button class="icon-btn" data-act="theme">Theme</button>
        <span id="updated" class="num" style="color:var(--muted);font-size:12px;"></span>
      </div>
    </div>

    <div id="stale-banner" class="card b-orange" style="display:none;padding:10px 14px;font-weight:600;"></div>

    <!-- KPI ROW -->
    <div class="kpi-grid" id="kpi-row"></div>

    <!-- VIEW: OVERVIEW -->
    <div id="view-overview" class="view active">
      <div class="grid-main">
        <div class="card">
          <div class="card-title">Activity Heatmap <span>Sessions by day &amp; hour (local)</span></div>
          <div id="heatmap-box" class="hm-wrap"></div>
          <div class="card-title" style="margin-top:16px;">Contributions (Last 12 Months) <span>Sessions per day</span></div>
          <div id="month-heatmap-box"></div>
        </div>
        <div class="card">
          <div class="card-title">Quotas &amp; Cache Gauges <span>Remaining windows</span></div>
          <div id="gauges-box" class="gauges-row"></div>
        </div>
      </div>

      <div class="grid-main">
        <div class="card">
          <div class="card-title">Fleet Activity Over Time <span>Active vs Busy sessions</span></div>
          <div style="height:220px;"><canvas id="chart-timeline"></canvas></div>
        </div>
        <div class="card">
          <div class="card-title">Tokens by Model <span id="donut-sub"></span></div>
          <div style="height:220px;"><canvas id="chart-models"></canvas></div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Estimated Cost per Day <span>Last 30 days, by session start</span></div>
        <div style="height:180px;"><canvas id="chart-cost"></canvas></div>
      </div>

      <div class="grid-2">
        <div class="card">
          <div class="card-title">Top Projects <span>Tokens &amp; sessions</span></div>
          <table><thead><tr><th>Project</th><th>Sessions</th><th>Share</th><th>Tokens</th><th>Est $</th></tr></thead><tbody id="ov-projects"></tbody></table>
        </div>
        <div class="card">
          <div class="card-title">Needs Attention <span>WAIT &amp; High Context (&ge;75%)</span></div>
          <table><thead><tr><th>Agent</th><th>Task</th><th>Status</th><th>Ctx%</th></tr></thead><tbody id="ov-attention"></tbody></table>
        </div>
      </div>
    </div>

    <!-- VIEW: LIVE FLEET / HISTORY -->
    <div id="view-table" class="view">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <button class="icon-btn active" data-act="tool" data-arg="all">All</button>
        <button class="icon-btn" data-act="tool" data-arg="claude">Claude</button>
        <button class="icon-btn" data-act="tool" data-arg="codex">Codex</button>
        <button class="icon-btn" data-act="tool" data-arg="agy">Agy</button>
        <button class="icon-btn" data-act="tool" data-arg="opencode">OpenCode</button>
        <div id="hist-controls" style="display:none;margin-left:auto;gap:8px;align-items:center;">
          <span id="hist-showing" class="num" style="color:var(--muted);font-size:12px;"></span>
          <button class="icon-btn" id="btn-prev-hist" data-act="page" data-arg="-1">&larr; Prev</button>
          <button class="icon-btn" id="btn-next-hist" data-act="page" data-arg="1">Next &rarr;</button>
        </div>
      </div>
      <div class="card" style="padding:0;overflow-x:auto;">
        <table>
          <thead><tr id="table-head"><th>Runtime</th><th>Status</th><th>Action</th><th>Task / Session</th><th>Prompt</th><th>Model</th><th>Project</th><th>In</th><th>Out</th><th>Ctx%</th><th>CPU</th><th>Mem</th><th>Est $</th><th>Uptime</th></tr></thead>
          <tbody id="tbody" class="num"></tbody>
        </table>
      </div>
    </div>

    <!-- VIEW: PROJECTS -->
    <div id="view-projects" class="view">
      <div class="card" style="padding:0;overflow-x:auto;">
        <table>
          <thead><tr><th>Project</th><th>Sessions</th><th>Share</th><th>Tokens</th><th>Est Cost</th></tr></thead>
          <tbody id="proj-tbody" class="num"></tbody>
        </table>
      </div>
    </div>
  </main>
</div>

<div id="modal-bg" class="modal-bg">
  <div class="modal">
    <div class="modal-head">
      <div id="modal-title" style="font-weight:700;font-size:15px;">Session Replay</div>
      <button class="icon-btn" data-act="close">Close (Esc)</button>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>

<script>
let activeTab = 'overview', toolFilter = 'all', onlyWait = false, histPage = 0, histPageSize = 100, histTotal = 0;
let liveRows = [], histRows = [], lastAn = {}, lastQ = {}, collectorStale = false;
let timelineChart = null, modelChart = null, costChart = null;

function esc(s) { return String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function fmtNum(n) { if (!n) return '-'; if (n >= 1e9) return (n/1e9).toFixed(2)+'B'; if (n >= 1e6) return (n/1e6).toFixed(1)+'M'; if (n >= 1e3) return (n/1e3).toFixed(1)+'k'; return String(n); }
function fmtDateTime(ms) {
  if (!ms) return '-';
  const d = new Date(ms);
  return d.toLocaleDateString([], {day:'2-digit', month:'2-digit'}) + ' ' + d.toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', hour12:false});
}
let histSeq = 0, searchTimer = null;
function onSearch() {
  if (activeTab !== 'history') { renderCurrentView(); return; }
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => goHistoryPage(0), 300);
}
async function getJson(url) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 10000);
  try {
    const r = await fetch(url, { signal: ctl.signal });
    if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
    return await r.json();
  } finally { clearTimeout(timer); }
}
async function loadHistory(offset) {
  const params = new URLSearchParams({ limit: histPageSize, offset });
  const q = document.getElementById('search').value.trim();
  if (q) params.set('q', q);
  if (toolFilter !== 'all') params.set('tool', toolFilter);
  const seq = ++histSeq;
  const res = await getJson(`/api/history?${params}`);
  if (seq !== histSeq) return;  // a newer request superseded this one
  histRows = res.sessions || [];
  histTotal = res.total || 0;
}
function goHistoryPage(p) {
  const maxPage = Math.max(0, Math.ceil(histTotal / histPageSize) - 1);
  histPage = Math.max(0, Math.min(maxPage, p));
  const offset = histPage * histPageSize;
  loadHistory(offset).then(renderTable).catch(e => console.error(e));
}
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
function barColor(p) { return p < 20 ? '#dc2626' : (p < 50 ? '#d97706' : '#16a34a'); }
function statusColor(s) { return s === 'BUSY' ? '#16a34a' : (s === 'WAIT' ? '#d97706' : (s === 'DAEMON' ? '#2563eb' : (s === 'EXITED' ? '#dc2626' : '#94a3b8'))); }

function switchTab(tab, el) {
  activeTab = tab;
  document.querySelectorAll('aside .nav-item').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  const titles = { overview: 'Fleet Performance', live: 'Live Fleet', history: 'Session History', projects: 'Projects Breakdown' };
  document.getElementById('page-title').textContent = titles[tab] || 'Dashboard';
  document.getElementById('view-overview').classList.toggle('active', tab === 'overview');
  document.getElementById('view-table').classList.toggle('active', tab === 'live' || tab === 'history');
  document.getElementById('view-projects').classList.toggle('active', tab === 'projects');
  renderCurrentView();
  if (tab === 'history') goHistoryPage(histPage);
}
function setTool(t, el) { toolFilter = t; document.querySelectorAll('#view-table .icon-btn').forEach(b => b.classList.remove('active')); el.classList.add('active'); if (activeTab === 'history') goHistoryPage(0); else renderTable(); }
function toggleWait(el) { onlyWait = !onlyWait; el.classList.toggle('active', onlyWait); renderCurrentView(); }

function semiGaugeSvg(pct, color) {
  const r = 42, cx = 54, cy = 50, circ = Math.PI * r;
  const off = circ * (1 - Math.max(0, Math.min(100, pct)) / 100);
  return `<svg width="108" height="62" viewBox="0 0 108 62">
    <path d="M 12 50 A 42 42 0 0 1 96 50" fill="none" stroke="var(--border)" stroke-width="9" stroke-linecap="round"/>
    <path d="M 12 50 A 42 42 0 0 1 96 50" fill="none" stroke="${color}" stroke-width="9" stroke-linecap="round" stroke-dasharray="${circ.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"/>
    <text x="54" y="48" text-anchor="middle" fill="var(--text)" font-size="16" font-weight="700" class="num">${Math.round(pct)}%</text>
  </svg>`;
}

function renderSidebarQuotas(q) {
  const el = document.getElementById('side-quotas');
  let html = '';
  const renderWin = (label, rem, resetTs) => `
    <div style="margin-top:6px;">
      <div class="sq-title" style="margin-bottom:3px;"><span>${label}</span><span class="num">${rem}%</span></div>
      <div class="bar-bg"><div class="bar-fg" style="width:${rem}%;background:${barColor(rem)}"></div></div>
      <div style="font-size:10px;color:var(--muted);margin-top:2px;">${fmtReset(resetTs)}</div>
    </div>`;

  const c = q.claude || {};
  if (c['5h_rem'] !== undefined || c['7d_rem'] !== undefined) {
    html += `<div class="sq-card"><div class="sq-title" style="margin-bottom:2px;color:var(--claude)"><span>Claude</span></div>`
      + (c['5h_rem'] !== undefined ? renderWin('5h', c['5h_rem'], c['5h_reset']) : '')
      + (c['7d_rem'] !== undefined ? renderWin('7d', c['7d_rem'], c['7d_reset']) : '')
      + `</div>`;
  }
  for (const [acct, info] of Object.entries(q.codex || {})) {
    if (info['5h_rem'] !== undefined || info['7d_rem'] !== undefined) {
      html += `<div class="sq-card"><div class="sq-title" style="margin-bottom:2px;color:var(--codex)"><span>Codex [${esc(acct)}]</span></div>`
        + (info['5h_rem'] !== undefined ? renderWin('5h', info['5h_rem'], info['5h_reset']) : '')
        + (info['7d_rem'] !== undefined ? renderWin('7d', info['7d_rem'], info['7d_reset']) : '')
        + `</div>`;
    }
  }
  el.innerHTML = html;
}

function renderKPIs(an) {
  const sum = an.summary || {};
  const busy = liveRows.filter(s => s.status === 'BUSY').length;
  const wait = liveRows.filter(s => s.status === 'WAIT').length;
  const hiCtx = liveRows.filter(s => (s.context_pct || 0) >= 75).length;
  const tools = an.by_tool || [];
  const maxTool = Math.max(1, ...tools.map(t => t.cnt));
  const bars = tools.map(t => `<div class="mini-bar" title="${esc(t.tool)}: ${t.cnt}" style="height:${Math.max(25, Math.round(t.cnt*100/maxTool))}%;background:var(--${esc(t.tool)})"></div>`).join('');

  const pts = (an.timeline || []).slice(-16).map(p => p.active_cnt);
  const spark = pts.length > 1 ? (() => {
    const mx = Math.max(1, ...pts);
    const d = pts.map((v, i) => `${(i*72/(pts.length-1)).toFixed(1)},${(20-(v/mx)*18).toFixed(1)}`).join(' ');
    return `<svg width="72" height="22"><polyline fill="none" stroke="var(--accent)" stroke-width="1.8" points="${d}"/></svg>`;
  })() : '';

  document.getElementById('kpi-row').innerHTML = `
    <div class="card">
      <div class="kpi-head"><span>Active Agents</span><span class="badge b-green">${busy} busy</span></div>
      <div class="kpi-val num">${liveRows.length} <span style="font-size:13px;color:var(--muted);font-weight:500">/ ${sum.total_sessions || 0} total</span></div>
      <div class="mini-bars">${bars}</div>
    </div>
    <div class="card">
      <div class="kpi-head"><span>Tokens Processed</span><span class="badge b-blue">${(sum.cache_hit_pct||0).toFixed(1)}% cache</span></div>
      <div class="kpi-val num">${fmtNum(sum.total_tokens)}</div>
      <div class="kpi-sub" style="display:flex;justify-content:space-between;align-items:center;"><span>In ${fmtNum(sum.total_in)} · Out ${fmtNum(sum.total_out)}</span>${spark}</div>
    </div>
    <div class="card">
      <div class="kpi-head"><span>Est. API Value</span><span class="badge b-green">Saved $${fmtNum(Math.round(sum.cache_savings_usd||0))}</span></div>
      <div class="kpi-val num">$${(sum.est_cost_usd||0).toLocaleString(undefined,{maximumFractionDigits:0})}</div>
      <div class="kpi-sub">Cache savings: $${(sum.cache_savings_usd||0).toLocaleString(undefined,{maximumFractionDigits:0})}</div>
    </div>
    <div class="card">
      <div class="kpi-head"><span>Attention Queue</span><span class="badge ${wait ? 'b-orange' : 'b-green'}">${wait ? 'Action needed' : 'All clear'}</span></div>
      <div class="kpi-val num">${wait} <span style="font-size:13px;color:var(--muted);font-weight:500">waiting</span></div>
      <div class="kpi-sub">${hiCtx} session(s) with CTX &ge;75%</div>
    </div>`;
}

function renderOverview(an, q) {
  // 1. 7x24 GitHub-style Heatmap
  const hm = an.heatmap_7x24 || [];
  const days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  let maxVal = 1;
  hm.forEach(row => row.forEach(v => { if (v > maxVal) maxVal = v; }));
  let hmHtml = '';
  for (let d = 0; d < 7; d++) {
    const row = hm[d] || Array(24).fill(0);
    hmHtml += `<div class="hm-grid"><span class="hm-day">${days[d]}</span>` + row.map((v, h) => {
      const ratio = v / maxVal;
      const bg = v === 0 ? 'var(--hover)' : (ratio < 0.25 ? '#bbf7d0' : (ratio < 0.5 ? '#86efac' : (ratio < 0.75 ? '#22c55e' : '#15803d')));
      return `<div class="hm-cell" title="${days[d]} ${String(h).padStart(2,'0')}:00 — ${v} sessions" style="background:${bg}"></div>`;
    }).join('') + `</div>`;
  }
  hmHtml += `<div class="hm-legend"><span>Less</span><i class="hm-dot" style="background:var(--hover)"></i><i class="hm-dot" style="background:#bbf7d0"></i><i class="hm-dot" style="background:#86efac"></i><i class="hm-dot" style="background:#22c55e"></i><i class="hm-dot" style="background:#15803d"></i><span>More</span></div>`;
  document.getElementById('heatmap-box').innerHTML = hmHtml;

  // 1b. GitHub-style Contributions Graph (53 weeks x 7 days, full-width)
  const weeks = an.heatmap_weeks || [];
  const mMax = Math.max(1, ...weeks.flatMap(w => w.days.map(d => d.cnt)));
  const ghColor = cnt => {
    if (!cnt) return 'var(--hover)';
    const r = cnt / mMax;
    if (r < 0.25) return '#9be9a8';
    if (r < 0.50) return '#40c463';
    if (r < 0.75) return '#30a14e';
    return '#216e39';
  };
  const monthCols = weeks.map((w, idx) => `<div style="overflow:visible;white-space:nowrap;">${idx > 0 ? esc(w.month || '') : ''}</div>`).join('');
  const squares = weeks.flatMap(w => w.days.map(d =>
    `<div class="gh-sq" title="${d.date}: ${d.cnt} sessions · ${fmtNum(d.tokens)} tok" style="background:${ghColor(d.cnt)}"></div>`
  )).join('');
  document.getElementById('month-heatmap-box').innerHTML = `
    <div class="gh-cal">
      <div></div>
      <div class="gh-months" style="grid-template-columns:repeat(${weeks.length},1fr)">${monthCols}</div>
      <div class="gh-days"><span></span><span>Mon</span><span></span><span>Wed</span><span></span><span>Fri</span><span></span></div>
      <div class="gh-grid" style="grid-template-columns:repeat(${weeks.length},1fr)">${squares}</div>
    </div>
    <div class="hm-legend"><span>Less</span><i class="hm-dot" style="background:var(--hover)"></i><i class="hm-dot" style="background:#9be9a8"></i><i class="hm-dot" style="background:#40c463"></i><i class="hm-dot" style="background:#30a14e"></i><i class="hm-dot" style="background:#216e39"></i><span>More</span></div>`;

  // 2. Semi-circle Gauges
  const sum = an.summary || {};
  let gHtml = `<div class="gauge-box">${semiGaugeSvg(sum.cache_hit_pct || 0, '#16a34a')}<div class="gauge-lbl">Cache Hit</div><div class="gauge-sub">${fmtNum(sum.total_cache)} cached</div></div>`;
  const c = q.claude || {};
  if (c['5h_rem'] !== undefined) gHtml += `<div class="gauge-box">${semiGaugeSvg(c['5h_rem'], barColor(c['5h_rem']))}<div class="gauge-lbl">Claude 5h</div><div class="gauge-sub">${fmtReset(c['5h_reset'])}</div></div>`;
  if (c['7d_rem'] !== undefined) gHtml += `<div class="gauge-box">${semiGaugeSvg(c['7d_rem'], barColor(c['7d_rem']))}<div class="gauge-lbl">Claude 7d</div><div class="gauge-sub">${fmtReset(c['7d_reset'])}</div></div>`;
  for (const [acct, info] of Object.entries(q.codex || {})) {
    if (info['5h_rem'] !== undefined) gHtml += `<div class="gauge-box">${semiGaugeSvg(info['5h_rem'], barColor(info['5h_rem']))}<div class="gauge-lbl">Codex[${esc(acct)}] 5h</div><div class="gauge-sub">${fmtReset(info['5h_reset'])}</div></div>`;
    if (info['7d_rem'] !== undefined) gHtml += `<div class="gauge-box">${semiGaugeSvg(info['7d_rem'], barColor(info['7d_rem']))}<div class="gauge-lbl">Codex[${esc(acct)}] 7d</div><div class="gauge-sub">${fmtReset(info['7d_reset'])}</div></div>`;
  }
  document.getElementById('gauges-box').innerHTML = gHtml;

  // 3. Timeline Area Chart
  const pts = an.timeline || [];
  const labels = pts.map(p => new Date(p.ts_ms).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', hour12:false}));
  if (window.Chart) {
    if (!timelineChart) {
      timelineChart = new Chart(document.getElementById('chart-timeline'), {
        type: 'line',
        data: { labels, datasets: [
          { label: 'Active', data: pts.map(p => p.active_cnt), borderColor: '#2563eb', backgroundColor: 'rgba(37,99,235,0.08)', fill: true, tension: 0.35, pointRadius: 0, borderWidth: 2 },
          { label: 'Busy', data: pts.map(p => p.busy_cnt), borderColor: '#16a34a', backgroundColor: 'rgba(22,163,74,0.10)', fill: true, tension: 0.35, pointRadius: 0, borderWidth: 2 },
        ]},
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { position: 'top', align: 'end', labels: { boxWidth: 10, usePointStyle: true } } }, scales: { x: { grid: { display: false }, ticks: { maxTicksLimit: 7 } }, y: { beginAtZero: true, grid: { color: 'rgba(148,163,184,0.15)' } } } }
      });
    } else {
      timelineChart.data.labels = labels;
      timelineChart.data.datasets[0].data = pts.map(p => p.active_cnt);
      timelineChart.data.datasets[1].data = pts.map(p => p.busy_cnt);
      timelineChart.update('none');
    }
  }

  // 4. Models Donut
  const models = (an.by_model || []).filter(m => m.tokens > 0);
  document.getElementById('donut-sub').textContent = fmtNum(sum.total_tokens) + ' total';
  const palette = ['#2563eb', '#d97757', '#059669', '#7c3aed', '#d97706', '#64748b'];
  if (window.Chart && models.length) {
    if (!modelChart) {
      modelChart = new Chart(document.getElementById('chart-models'), {
        type: 'doughnut',
        data: { labels: models.map(m => `${m.model} (${fmtNum(m.tokens)})`), datasets: [{ data: models.map(m => m.tokens), backgroundColor: palette, borderWidth: 2, borderColor: 'transparent', cutout: '66%' }] },
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { position: 'right', labels: { boxWidth: 10, usePointStyle: true } } } }
      });
    } else {
      modelChart.data.labels = models.map(m => `${m.model} (${fmtNum(m.tokens)})`);
      modelChart.data.datasets[0].data = models.map(m => m.tokens);
      modelChart.update('none');
    }
  }

  // 4b. Cost per day
  const byDay = an.by_day || [];
  if (window.Chart && byDay.length) {
    const cLabels = byDay.map(d => d.date.slice(8) + '/' + d.date.slice(5, 7)), cData = byDay.map(d => d.cost_usd);
    if (!costChart) {
      costChart = new Chart(document.getElementById('chart-cost'), {
        type: 'bar',
        data: { labels: cLabels, datasets: [{ label: 'USD', data: cData, backgroundColor: '#2563eb', borderRadius: 3 }] },
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { grid: { display: false }, ticks: { maxTicksLimit: 10 } }, y: { beginAtZero: true, grid: { color: 'rgba(148,163,184,0.15)' } } } }
      });
    } else {
      costChart.data.labels = cLabels;
      costChart.data.datasets[0].data = cData;
      costChart.update('none');
    }
  }

  // 5. Top Projects table + Attention table
  const projs = an.by_project || [];
  const maxP = Math.max(1, ...projs.map(p => p.tokens || p.cnt));
  document.getElementById('ov-projects').innerHTML = projs.slice(0, 6).map(p => {
    const pct = Math.max(4, Math.round(((p.tokens||p.cnt)*100)/maxP));
    return `<tr><td><b>${esc(p.project)}</b></td><td class="num">${p.cnt}</td><td><div class="inline-bar"><div class="bar-bg"><div class="bar-fg" style="width:${pct}%;background:var(--accent)"></div></div></div></td><td class="num">${fmtNum(p.tokens)}</td><td class="num">$${(p.cost_usd||0).toFixed(0)}</td></tr>`;
  }).join('');

  const alerts = liveRows.filter(s => s.status === 'WAIT' || (s.context_pct || 0) >= 75).slice(0, 6);
  document.getElementById('ov-attention').innerHTML = alerts.map(s => `
    <tr data-act="open" data-arg="${esc(s.session_key)}">
      <td style="font-weight:600;color:var(--${esc(s.tool)})">${esc(s.tool.toUpperCase())}</td>
      <td class="truncate">${esc(s.name)}</td>
      <td><span class="status-dot"><i style="background:${statusColor(s.status)}"></i>${esc(s.status)}</span></td>
      <td class="num">${s.context_pct ? Math.round(s.context_pct)+'%' : '-'}</td>
    </tr>`).join('') || '<tr><td colspan="4" style="color:var(--muted)">No agents waiting or near context limit.</td></tr>';
}

function renderTable() {
  const showHist = (activeTab === 'history');
  const hc = document.getElementById('hist-controls');
  if (hc) hc.style.display = showHist ? 'flex' : 'none';
  if (showHist) {
    const start = histTotal ? (histPage * histPageSize + 1) : 0;
    const end = Math.min(histTotal, histPage * histPageSize + histRows.length);
    const totalPages = Math.max(1, Math.ceil(histTotal / histPageSize));
    document.getElementById('hist-showing').textContent = `Page ${histPage + 1}/${totalPages} (${start}-${end} of ${histTotal})`;
    document.getElementById('btn-prev-hist').disabled = histPage <= 0;
    document.getElementById('btn-next-hist').disabled = (histPage + 1) >= totalPages;
  }
  document.getElementById('table-head').innerHTML = showHist
    ? `<th>Runtime</th><th>Started</th><th>Status</th><th>Action</th><th>Task / Session</th><th>Prompt</th><th>Model</th><th>Project</th><th>In</th><th>Out</th><th>Ctx%</th><th>CPU</th><th>Mem</th><th>Est $</th><th>Uptime</th>`
    : `<th>Runtime</th><th>Status</th><th>Action</th><th>Task / Session</th><th>Prompt</th><th>Model</th><th>Project</th><th>In</th><th>Out</th><th>Ctx%</th><th>CPU</th><th>Mem</th><th>Est $</th><th>Uptime</th>`;

  const q = document.getElementById('search').value.toLowerCase();
  const rows = (showHist ? histRows : liveRows).filter(r => {
    if (showHist) return true;  // filtered by the server
    if (toolFilter !== 'all' && r.tool !== toolFilter) return false;
    if (onlyWait && r.status !== 'WAIT') return false;
    if (q && !(`${r.name} ${r.prompt_preview} ${r.project} ${r.model} ${r.cwd}`.toLowerCase().includes(q))) return false;
    return true;
  });
  const now = Date.now();
  document.getElementById('tbody').innerHTML = rows.map(r => {
    const toolLbl = (r.account && r.account !== 'default') ? `${r.tool.toUpperCase()}:${r.account}` : r.tool.toUpperCase();
    const dur = showHist ? (r.ended_at_ms - r.started_at_ms) : (now - (r.started_at_ms || r.last_seen_ms));
    const inVal = (r.tool === 'agy' && r.step_count) ? `${r.step_count}st` : fmtNum(r.tokens_in);
    const outVal = r.tool === 'agy' ? '-' : fmtNum(r.tokens_out);
    const ctxVal = r.context_pct ? `${Math.round(r.context_pct)}%` : '-';
    const cpu = showHist ? r.peak_cpu_pct : r.cur_cpu_pct, mem = showHist ? r.peak_mem_mb : r.cur_mem_mb;
    const dtCol = showHist ? `<td style="color:var(--muted)">${fmtDateTime(r.started_at_ms || r.last_seen_ms)}</td>` : '';
    return `<tr data-act="open" data-arg="${esc(r.session_key)}">
      <td style="font-weight:600;color:var(--${esc(r.tool)})">${esc(toolLbl)}</td>
      ${dtCol}
      <td><span class="status-dot"><i style="background:${statusColor(r.status)}"></i>${esc(r.status)}</span></td>
      <td style="color:var(--muted)">${esc(r.last_action || '-')}</td>
      <td class="truncate" style="font-weight:500" title="${esc(r.name)}">${esc(r.name)}</td>
      <td class="truncate" style="color:var(--muted)" title="${esc(r.prompt_preview)}">${esc(r.prompt_preview || '-')}</td>
      <td>${esc(r.model || '-')}</td>
      <td>${esc(r.project || '-')}</td>
      <td>${inVal}</td><td>${outVal}</td>
      <td>${ctxVal}</td>
      <td title="${showHist ? 'peak' : 'current, updated every minute'}">${cpu ? cpu.toFixed(1)+'%' : '-'}</td>
      <td>${mem ? Math.round(mem)+'M' : '-'}</td>
      <td>${r.est_cost_usd ? '$'+r.est_cost_usd.toFixed(2) : '-'}</td>
      <td>${fmtDur(dur)}</td>
    </tr>`;
  }).join('');
}

function renderProjects(an) {
  const projs = an.by_project || [];
  const maxP = Math.max(1, ...projs.map(p => p.tokens || p.cnt));
  document.getElementById('proj-tbody').innerHTML = projs.map(p => {
    const pct = Math.max(4, Math.round(((p.tokens||p.cnt)*100)/maxP));
    return `<tr><td><b>${esc(p.project)}</b></td><td>${p.cnt}</td><td><div class="inline-bar"><div class="bar-bg"><div class="bar-fg" style="width:${pct}%;background:var(--accent)"></div></div><span style="color:var(--muted)">${pct}%</span></div></td><td>${fmtNum(p.tokens)}</td><td>$${(p.cost_usd||0).toFixed(2)}</td></tr>`;
  }).join('');
}

function renderCurrentView() {
  if (activeTab === 'overview') renderOverview(lastAn, lastQ);
  else if (activeTab === 'projects') renderProjects(lastAn);
  else renderTable();
}

async function openSession(key) {
  document.getElementById('modal-bg').classList.add('open');
  document.getElementById('modal-title').textContent = 'Loading...';
  document.getElementById('modal-body').innerHTML = '';
  let data;
  try { data = await getJson(`/api/session/turns?key=${encodeURIComponent(key)}`); }
  catch (e) { console.error(e); document.getElementById('modal-title').textContent = 'Failed to load session'; return; }
  const s = data.session || {};
  document.getElementById('modal-title').innerHTML = `<span style="color:var(--${esc(s.tool)})">${esc((s.tool||'').toUpperCase())}</span> ${esc(s.name || s.session_key)} <span style="color:var(--muted);font-weight:400">(pid=${s.pid||0})</span>`;
  let html = `<div style="display:flex;gap:8px;align-items:center;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:8px 12px;">
    <code id="resume-cmd" class="mono" style="flex:1;font-size:12px;overflow-x:auto;white-space:nowrap;">${esc(data.resume_cmd || '')}</code>
    <button class="icon-btn" id="copy-btn" data-act="copy">Copy Resume</button>
  </div>
  <div class="mono" style="color:var(--muted);font-size:12px;">
    <b>CWD:</b> ${esc(s.cwd||'-')} &nbsp;|&nbsp; <b>Branch:</b> ${esc(s.git_branch||'-')} &nbsp;|&nbsp; <b>Model:</b> ${esc(s.model||'-')}<br>
    <b>Tokens:</b> in=${fmtNum(s.tokens_in)} out=${fmtNum(s.tokens_out)} cache=${fmtNum(s.tokens_cache)} total=${fmtNum(s.tokens_total)}<br>
    <b>Cmd:</b> ${esc(s.cmdline||'-')}
  </div>`;
  if (s.prompt_preview) html += `<div class="turn"><div class="turn-role" style="color:var(--orange)">Initial Prompt</div>${esc(s.prompt_preview)}</div>`;
  for (const [role, txt] of (data.turns || [])) {
    const col = role === 'USER' ? 'var(--accent)' : (role === 'ASSISTANT' ? 'var(--green)' : 'var(--opencode)');
    html += `<div class="turn"><div class="turn-role" style="color:${col}">${esc(role)}</div>${esc(txt)}</div>`;
  }
  document.getElementById('modal-body').innerHTML = html;
}
function copyResume() {
  const txt = document.getElementById('resume-cmd')?.textContent || '';
  if (!txt) return;
  const done = () => { const b = document.getElementById('copy-btn'); if (b) { b.textContent = 'Copied!'; setTimeout(() => b.textContent = 'Copy Resume', 1800); } };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(txt).then(done).catch(() => fallbackCopy(txt, done));
  } else {
    fallbackCopy(txt, done);
  }
}
function fallbackCopy(txt, cb) {
  const ta = document.createElement('textarea');
  ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); cb(); } finally { document.body.removeChild(ta); }
}
function closeModal() { document.getElementById('modal-bg').classList.remove('open'); }
// The CSP forbids inline handlers: elements declare data-act / data-arg instead.
const ACTIONS = {
  tab: el => switchTab(el.dataset.arg, el),
  tool: el => setTool(el.dataset.arg, el),
  wait: el => toggleWait(el),
  theme: () => document.body.classList.toggle('dark'),
  page: el => goHistoryPage(histPage + Number(el.dataset.arg)),
  open: el => openSession(el.dataset.arg),
  copy: () => copyResume(),
  close: () => closeModal(),
};
document.addEventListener('click', e => {
  if (e.target.id === 'modal-bg') { closeModal(); return; }
  const el = e.target.closest('[data-act]');
  if (el) ACTIONS[el.dataset.act](el);
});
document.getElementById('search').addEventListener('input', onSearch);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

function renderStale(ageMs) {
  collectorStale = ageMs === null || ageMs === undefined || ageMs > 60000;
  const el = document.getElementById('stale-banner');
  el.style.display = collectorStale ? 'block' : 'none';
  el.textContent = ageMs ? `Collector stopped ${fmtDur(ageMs)} ago — live data may be outdated.` : 'Collector has not reported yet — live data may be outdated.';
  document.getElementById('nav-live').style.opacity = collectorStale ? 0.4 : 1;
}
let refreshTimer = null, refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  clearTimeout(refreshTimer);
  try {
    const [liveRes, qRes, anRes] = await Promise.all([
      getJson('/api/live'), getJson('/api/quotas'), getJson('/api/analytics'),
      activeTab === 'history' ? loadHistory(histPage * histPageSize) : null,
    ]);
    liveRows = liveRes.sessions || [];
    lastAn = anRes;
    lastQ = qRes;
    document.getElementById('nav-busy').textContent = liveRows.filter(s => s.status === 'BUSY').length;
    document.getElementById('nav-live').textContent = liveRows.length;
    document.getElementById('nav-hist').textContent = (anRes.summary || {}).exited_sessions || 0;
    document.getElementById('nav-proj').textContent = (anRes.by_project || []).length;
    renderStale(liveRes.collector_age_ms);
    renderSidebarQuotas(qRes);
    renderKPIs(anRes);
    renderCurrentView();
    document.getElementById('updated').textContent = new Date().toLocaleTimeString([], {hour12:false});
  } catch (e) { console.error(e); }
  finally {
    refreshing = false;
    if (!document.hidden) refreshTimer = setTimeout(refresh, 6000);
  }
}
document.addEventListener('visibilitychange', () => { if (document.hidden) clearTimeout(refreshTimer); else refresh(); });
refresh();
</script>
</body>
</html>
"""

CHART_JS = Path(__file__).with_name("static") / "chart.umd.js"


def _content_security_policy(html: str) -> str:
    """Allow only this page's own script (by hash) and files served from here."""
    script = re.search(r"<script>(.*?)</script>", html, re.S)
    digest = base64.b64encode(hashlib.sha256(script.group(1).encode()).digest()).decode() if script else ""
    return (
        f"default-src 'none'; script-src 'self' 'sha256-{digest}'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


CSP = _content_security_policy(INDEX_HTML)


def _host_allowed(header: str | None) -> bool:
    """Reject DNS rebinding: a page on evil.example resolving to this machine still sends its own Host.

    IP addresses cannot be rebound, so they are always accepted, as are this machine's own names.
    """
    host = (header or "").strip().lower()
    name = host[1:].partition("]")[0] if host.startswith("[") else host.partition(":")[0]
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    name = name.rstrip(".")
    own = socket.gethostname().lower()
    allowed = {"localhost", own, f"{own}.local"} | {
        str(h).lower().rstrip(".") for h in get_config()["web"]["allowed_hosts"]
    }
    return name in allowed


def _enrich_row(d: dict) -> dict:
    d["project"] = _project_name(d.get("cwd", ""))
    cost, savings = estimate_cost(d)
    d["est_cost_usd"] = cost
    d["cache_savings_usd"] = savings
    return d


def _read_sessions_ro(
    db_path: Path, where: str, params: Sequence[str | int] = (), order: str = "last_seen_ms DESC", limit: int = 100, offset: int = 0
) -> tuple[list[dict], int]:
    conn = open_sqlite_ro(db_path, timeout_s=2.0)
    if conn is None:
        return [], 0
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM sessions WHERE {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM sessions WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return [_enrich_row(dict(r)) for r in rows], total
    except sqlite3.Error as exc:
        log_limited(log, logging.WARNING, "web-read", "dashboard query failed: %s", exc)
        return [], 0
    finally:
        conn.close()


def _collector_age_ms(db_path: Path) -> int | None:
    """Milliseconds since the last recorded snapshot, or None if unknown."""
    conn = open_sqlite_ro(db_path, timeout_s=2.0)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'last_collect_ms'").fetchone()
        return max(0, int(time.time() * 1000) - int(row[0])) if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


class _TtlCache:
    """Caches one value; concurrent callers wait for a single computation instead of repeating it."""

    def __init__(self, ttl_s: float) -> None:
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._at = float("-inf")
        self._value: dict = {}

    def get(self, compute: Callable[[], dict]) -> dict:
        with self._lock:
            if time.monotonic() - self._at >= self.ttl_s:
                value = compute()
                if not value:  # failed: keep serving the last good value and retry on the next request
                    return self._value
                self._value, self._at = value, time.monotonic()
            return self._value


def _read_analytics_ro(db_path: Path) -> dict:
    conn = open_sqlite_ro(db_path, timeout_s=2.0)
    if conn is None:
        return {}
    try:
        all_rows = [dict(r) for r in conn.execute(
            """
            SELECT cwd, model, tokens_in, tokens_out, tokens_cache, tokens_cache_read, tokens_cache_write,
                   tokens_total, cost_usd, started_at_ms, last_seen_ms, ended_at_ms
            FROM sessions
            """
        )]
        tot_in = sum(int(r.get("tokens_in") or 0) for r in all_rows)
        tot_out = sum(int(r.get("tokens_out") or 0) for r in all_rows)
        tot_cache = sum(int(r.get("tokens_cache") or 0) for r in all_rows)
        tot_tokens = sum(int(r.get("tokens_total") or 0) for r in all_rows)
        denom = tot_in + tot_cache
        cache_hit_pct = (tot_cache / denom * 100.0) if denom > 0 else 0.0

        est_cost = 0.0
        cache_savings = 0.0
        proj_map: dict[str, dict] = {}
        heatmap_7x24 = [[0] * 24 for _ in range(7)]
        day_map: dict[str, dict] = {}

        for r in all_rows:
            cost, sav = estimate_cost(r)
            est_cost += cost
            cache_savings += sav

            proj = _project_name(r.get("cwd", ""))
            pe = proj_map.setdefault(proj, {"project": proj, "cnt": 0, "tokens": 0, "cost_usd": 0.0})
            pe["cnt"] += 1
            pe["tokens"] += int(r.get("tokens_total") or 0)
            pe["cost_usd"] += cost

            st_ms = int(r.get("started_at_ms") or r.get("last_seen_ms") or 0)
            if st_ms > 0:
                dt = datetime.fromtimestamp(st_ms / 1000.0)
                heatmap_7x24[dt.weekday()][dt.hour] += 1
                dkey = dt.strftime("%Y-%m-%d")
                de = day_map.setdefault(dkey, {"cnt": 0, "tokens": 0, "cost_usd": 0.0})
                de["cnt"] += 1
                de["tokens"] += int(r.get("tokens_total") or 0)
                de["cost_usd"] += cost

        today = datetime.now().date()
        # Align to Sunday-start 53 weeks (full 12 months GitHub contributions graph)
        days_since_sun = (today.weekday() + 1) % 7
        end_sat = today + timedelta(days=(6 - days_since_sun))
        start_sun = end_sat - timedelta(weeks=53) + timedelta(days=1)
        heatmap_weeks = []
        last_month = ""
        cur = start_sun
        while cur <= end_sat:
            w_days = []
            month_lbl = ""
            for i in range(7):
                d = cur + timedelta(days=i)
                m = d.strftime("%b")
                if i == 0 and m != last_month:
                    month_lbl = m
                    last_month = m
                dkey = d.strftime("%Y-%m-%d")
                info = day_map.get(dkey, {"cnt": 0, "tokens": 0})
                w_days.append({"date": dkey, "cnt": info["cnt"], "tokens": info["tokens"]})
            heatmap_weeks.append({"month": month_lbl, "days": w_days})
            cur += timedelta(days=7)

        by_day = []
        for back in range(29, -1, -1):
            dkey = (today - timedelta(days=back)).strftime("%Y-%m-%d")
            info = day_map.get(dkey, {"cnt": 0, "tokens": 0, "cost_usd": 0.0})
            by_day.append({"date": dkey, **info, "cost_usd": round(info["cost_usd"], 2)})

        by_project = sorted(proj_map.values(), key=lambda x: (x["tokens"], x["cnt"]), reverse=True)[:12]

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
                """,
                (int(time.time() * 1000) - 6 * 3600 * 1000,),
            ).fetchall()
        ]
        res = {
            "summary": {
                "total_sessions": len(all_rows),
                "exited_sessions": sum(1 for r in all_rows if r["ended_at_ms"]),
                "total_in": tot_in,
                "total_out": tot_out,
                "total_cache": tot_cache,
                "total_tokens": tot_tokens,
                "cache_hit_pct": round(cache_hit_pct, 1),
                "est_cost_usd": round(est_cost, 2),
                "cache_savings_usd": round(cache_savings, 2),
            },
            "by_project": by_project,
            "by_day": by_day,
            "by_tool": by_tool,
            "by_model": by_model,
            "timeline": timeline,
            "heatmap_7x24": heatmap_7x24,
            "heatmap_weeks": heatmap_weeks,
        }
        return res
    except sqlite3.Error as exc:
        log_limited(log, logging.WARNING, "web-read", "dashboard query failed: %s", exc)
        return {}
    finally:
        conn.close()


def _read_session_turns_ro(db_path: Path, session_key: str) -> dict:
    conn = open_sqlite_ro(db_path, timeout_s=2.0)
    if conn is None:
        return {"session": {}, "turns": []}
    try:
        row = conn.execute("SELECT * FROM sessions WHERE session_key = ?", (session_key,)).fetchone()
        if not row:
            return {"session": {}, "turns": []}
        d = dict(row)
        turns = read_recent_turns(session_from_row(d), limit=24)
        resume_cmd = build_resume_command(d["tool"], d["session_id"], d["cwd"], d.get("account", ""))
        return {"session": d, "turns": turns, "resume_cmd": resume_cmd}
    except sqlite3.Error as exc:
        log_limited(log, logging.WARNING, "web-read", "dashboard query failed: %s", exc)
        return {"session": {}, "turns": []}
    finally:
        conn.close()


def _int_param(qs: dict[str, list[str]], name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(qs.get(name, [str(default)])[0])))
    except ValueError:
        return default


def _make_handler(db_path: Path):
    analytics = _TtlCache(30.0)
    quotas = _TtlCache(15.0)

    class Handler(BaseHTTPRequestHandler):
        timeout = 15  # seconds a client may stall before its thread is released

        def end_headers(self) -> None:
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def log_message(self, format: str, *args) -> None:
            return

        def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, payload: dict, status: int = 200) -> None:
            self._send(json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8", status)

        def do_GET(self) -> None:
            try:
                self._route()
            except (ConnectionError, TimeoutError):
                self.close_connection = True  # the browser went away or stalled
            except Exception:
                log.exception("request failed: %s", urlparse(self.path).path)
                try:
                    self._send_json({"error": "internal"}, status=500)
                except (ConnectionError, TimeoutError):
                    pass

        def _route(self) -> None:
            if not _host_allowed(self.headers.get("Host")):
                log_limited(log, logging.WARNING, "host", "rejected request for host %r", self.headers.get("Host"))
                self._send(b"Unknown host. Add it to [web].allowed_hosts in config.toml.\n", "text/plain", 403)
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                self._send(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/static/chart.umd.js":
                self._send(CHART_JS.read_bytes(), "text/javascript; charset=utf-8")
            elif path == "/healthz":
                age = _collector_age_ms(db_path)
                ok = age is not None and age < STALE_AFTER_MS
                self._send_json({"ok": ok, "collector_age_ms": age}, status=200 if ok else 503)
            elif path == "/api/live":
                rows, total = _read_sessions_ro(db_path, "ended_at_ms = 0", order="tokens_total DESC", limit=300)
                self._send_json({"sessions": rows, "total": total, "collector_age_ms": _collector_age_ms(db_path)})
            elif path == "/api/history":
                lim = _int_param(qs, "limit", 100, 10, 1000)
                off = _int_param(qs, "offset", 0, 0, 2**31)
                where, params = history_filter(
                    tool=qs.get("tool", [""])[0],
                    query=qs.get("q", [""])[0].strip(),
                    since_ms=_int_param(qs, "from", 0, 0, 2**53),
                    until_ms=_int_param(qs, "to", 0, 0, 2**53),
                )
                rows, total = _read_sessions_ro(db_path, where, params, limit=lim, offset=off)
                self._send_json({"sessions": rows, "total": total})
            elif path == "/api/analytics":
                self._send_json(analytics.get(lambda: _read_analytics_ro(db_path)))
            elif path == "/api/session/turns":
                self._send_json(_read_session_turns_ro(db_path, qs.get("key", [""])[0]))
            elif path == "/api/quotas":
                self._send_json(quotas.get(read_quotas))
            else:
                self.send_error(404)

    return Handler


def collect_forever(recorder: Recorder, collector: AgentCollector, interval: float, stop: threading.Event) -> None:
    """Collect until stopped. No failure ends the loop; repeated ones slow it down (max 60s)."""
    failures = 0
    while not stop.is_set():
        try:
            ok = recorder.tick(collector.collect())
        except Exception:
            ok = False
            log.exception("collection failed")
        if ok:
            sd_notify("WATCHDOG=1")
        failures = 0 if ok else failures + 1
        backoff = 2 ** min(failures - 4, 6) if failures >= 5 else 1
        stop.wait(max(interval, min(60.0, interval * backoff)))


def run_web_server(
    host: str = "0.0.0.0",
    port: int = 8765,
    db_path: Path | None = None,
    collect_interval: float | None = None,
) -> None:
    """Run HTTP dashboard server, optionally with a background collector thread (--serve)."""
    resolved_db = db_path or DEFAULT_DB_PATH
    stop_event = threading.Event()
    server = ThreadingHTTPServer((host, port), _make_handler(resolved_db))
    recorder: Recorder | None = None
    worker: threading.Thread | None = None

    if collect_interval is not None:
        recorder = Recorder(resolved_db, busy_timeout_ms=5000)
        worker = threading.Thread(
            target=collect_forever, args=(recorder, AgentCollector(), collect_interval, stop_event), daemon=True
        )
        worker.start()

    def _shutdown(signum, frame) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    sd_notify("READY=1")
    log.info("listening on http://%s:%d", host, port)

    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
        if worker and recorder:
            worker.join(timeout=10)
            recorder.close()
