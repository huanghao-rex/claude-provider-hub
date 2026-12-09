"""Zero-dependency local read-only web dashboard (`clhub ui` / `GET /dashboard`).

Serves a self-contained single-page HTML/CSS/JS observability console from the
running local clhub bridge (127.0.0.1:58488). Strictly read-only, loopback-only,
and never exposes API keys, bridge tokens, or host ~/.claude.json data.

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional
import webbrowser

from .budget import collect_budget_status
from .ledger import UsageLedger, get_ledger, parse_since_duration
from .ops import DEFAULT_BRIDGE_PORT, _start_bridge_daemon, fetch_bridge_health

ALLOWED_WINDOWS = ("24h", "7d", "30d", "all")

DASHBOARD_SECURITY_HEADERS: Dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def normalize_window(raw: Optional[str]) -> str:
    val = (raw or "7d").strip().lower()
    if val in ALLOWED_WINDOWS:
        return val
    return "7d"


def collect_dashboard_payload(
    *,
    window: str = "7d",
    ledger: Optional[UsageLedger] = None,
    bridge_info: Optional[Dict[str, Any]] = None,
    breakers: Optional[Dict[str, Any]] = None,
    providers: Optional[List[Dict[str, Any]]] = None,
    recent_limit: int = 25,
) -> Dict[str, Any]:
    """Assemble a read-only, secret-free JSON snapshot for the local dashboard."""
    win = normalize_window(window)
    since_sec = parse_since_duration(win)
    lg = ledger or get_ledger()
    summary = lg.summary(since_seconds=since_sec, top_n=15)
    summary_24h = lg.summary(since_seconds=86400.0, top_n=5)
    recent = lg.recent(limit=max(1, min(100, int(recent_limit))))
    budget = collect_budget_status(ledger=lg)

    safe_providers: List[Dict[str, Any]] = []
    for p in providers or []:
        if not isinstance(p, dict):
            continue
        safe_providers.append(
            {
                "id": str(p.get("id") or ""),
                "name": str(p.get("name") or p.get("id") or ""),
                "alias": str(p.get("alias") or ""),
                "protocol": str(p.get("protocol") or ""),
                "auth": str(p.get("auth") or ""),
                "default_model": str(p.get("default_model") or ""),
            }
        )

    binfo = dict(bridge_info or {})
    return {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
        "window": win,
        "bridge": {
            "pid": binfo.get("pid"),
            "version": binfo.get("version"),
            "active_requests": int(binfo.get("active_requests") or 0),
            "warm_pool": binfo.get("warm_pool") or {},
            "upstream_retry": binfo.get("upstream_retry") or {},
            "telemetry": binfo.get("telemetry") or {},
            "ingress_endpoints": binfo.get("ingress_endpoints")
            or ["/v1/messages", "/v1/chat/completions", "/v1/responses"],
        },
        "breakers": breakers or {"open_count": 0, "open_providers": [], "half_open_providers": [], "providers": {}},
        "budget": budget,
        "ledger_24h": summary_24h.get("totals") or {},
        "ledger": {
            "totals": summary.get("totals") or {},
            "by_provider": summary.get("by_provider") or [],
            "by_model": summary.get("by_model") or [],
            "by_ingress": summary.get("by_ingress") or [],
            "by_task": summary.get("by_task") or [],
            "by_worktree": summary.get("by_worktree") or [],
            "recent": recent,
        },
        "providers": safe_providers,
    }


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>clhub · Local AI Kernel Dashboard</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #121826;
    --panel-alt: #171f30;
    --border: rgba(148, 163, 184, 0.16);
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #22c55e;
    --warn: #f59e0b;
    --danger: #ef4444;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
  }
  .wrap { max-width: 1240px; margin: 0 auto; padding: 20px 24px 48px; }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding-bottom: 18px;
    border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 36px; height: 36px; border-radius: 10px;
    background: linear-gradient(135deg, #0ea5e9, #6366f1);
    display: grid; place-items: center;
    font-family: var(--mono); font-weight: 700; font-size: 15px; color: #fff;
  }
  h1 { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: -0.01em; }
  .sub { color: var(--muted); font-size: 12px; font-family: var(--mono); }
  .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px;
    font-size: 12px; font-family: var(--mono);
    background: rgba(34, 197, 94, 0.12); color: #86efac;
    border: 1px solid rgba(34, 197, 94, 0.28);
  }
  .pill.warn { background: rgba(245, 158, 11, 0.14); color: #fcd34d; border-color: rgba(245, 158, 11, 0.35); }
  .pill.danger { background: rgba(239, 68, 68, 0.14); color: #fca5a5; border-color: rgba(239, 68, 68, 0.35); }
  .pill.muted { background: rgba(148, 163, 184, 0.12); color: var(--muted); border-color: var(--border); }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
  select, button, a.btn {
    background: var(--panel);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 11px;
    font-size: 12px;
    font-family: var(--sans);
    cursor: pointer;
    text-decoration: none;
    transition: border-color 0.15s, background 0.15s;
  }
  select:hover, button:hover, a.btn:hover { border-color: var(--accent); background: var(--panel-alt); }
  button.active { border-color: var(--accent); color: var(--accent); }
  .kpis {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 14px;
    margin-top: 20px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px 18px;
  }
  .kpi-label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .kpi-val { font-size: 26px; font-weight: 650; margin-top: 6px; font-family: var(--mono); }
  .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 6px; font-family: var(--mono); }
  .grid-2 {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
    gap: 16px;
    margin-top: 16px;
  }
  .section-head {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; margin-bottom: 12px;
  }
  .section-title { font-size: 14px; font-weight: 600; margin: 0; }
  .tabs { display: flex; flex-wrap: wrap; gap: 6px; }
  .tab {
    padding: 4px 10px; border-radius: 6px; font-size: 12px;
    background: transparent; border: 1px solid var(--border); color: var(--muted);
  }
  .tab.active { background: rgba(56, 189, 248, 0.14); border-color: var(--accent); color: var(--accent); }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 500; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
  td.num, th.num { text-align: right; font-family: var(--mono); }
  td.mono { font-family: var(--mono); }
  tr:last-child td { border-bottom: none; }
  .bar-track {
    width: 100%; height: 7px; border-radius: 999px;
    background: rgba(148, 163, 184, 0.14); overflow: hidden; margin-top: 6px;
  }
  .bar-fill { height: 100%; border-radius: 999px; background: var(--accent); transition: width 0.25s; }
  .bar-fill.ok { background: var(--ok); }
  .bar-fill.warn { background: var(--warn); }
  .bar-fill.danger { background: var(--danger); }
  .budget-row { padding: 10px 0; border-bottom: 1px solid var(--border); }
  .budget-row:last-child { border-bottom: none; }
  .budget-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12.5px; }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .chip {
    font-family: var(--mono); font-size: 12px;
    padding: 4px 9px; border-radius: 6px;
    background: var(--panel-alt); border: 1px solid var(--border);
  }
  .empty { color: var(--muted); font-size: 12.5px; padding: 14px 0; }
  .table-wrap { overflow-x: auto; }
  footer {
    margin-top: 24px; color: var(--muted); font-size: 12px;
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="logo">cl</div>
      <div>
        <h1>clhub · Local AI Kernel</h1>
        <div class="sub" id="hdr-sub">127.0.0.1 · read-only observability console</div>
      </div>
    </div>
    <div class="controls">
      <span class="pill" id="live-pill"><span class="dot"></span><span id="live-txt">CONNECTING</span></span>
      <select id="win-select" aria-label="Time window">
        <option value="24h">Window: 24h</option>
        <option value="7d" selected>Window: 7d</option>
        <option value="30d">Window: 30d</option>
        <option value="all">Window: All</option>
      </select>
      <button id="auto-btn" class="active" type="button">Auto 5s: ON</button>
      <button id="refresh-btn" type="button">Refresh</button>
      <a class="btn" id="exp-csv" href="/dashboard/api/export?format=csv&window=7d">Export CSV</a>
      <a class="btn" id="exp-json" href="/dashboard/api/export?format=json&window=7d">Export JSON</a>
    </div>
  </header>

  <section class="kpis">
    <div class="card">
      <div class="kpi-label">Estimated Spend</div>
      <div class="kpi-val" id="kpi-spend">$0.0000</div>
      <div class="kpi-sub" id="kpi-spend-sub">24h: $0.0000 USD</div>
    </div>
    <div class="card">
      <div class="kpi-label">Requests</div>
      <div class="kpi-val" id="kpi-reqs">0</div>
      <div class="kpi-sub" id="kpi-reqs-sub">ok=0 · err=0 · avg 0ms</div>
    </div>
    <div class="card">
      <div class="kpi-label">Tokens &amp; Cache</div>
      <div class="kpi-val" id="kpi-toks">0</div>
      <div class="kpi-sub" id="kpi-toks-sub">cache hit: 0.0%</div>
    </div>
    <div class="card">
      <div class="kpi-label">Budget &amp; Warm Pool</div>
      <div class="kpi-val" id="kpi-guard">OFF</div>
      <div class="kpi-sub" id="kpi-guard-sub">warm pool: 0/6 · hit 0.0%</div>
    </div>
  </section>

  <section class="grid-2">
    <div class="card">
      <div class="section-head">
        <h2 class="section-title">Budget Guardrails</h2>
        <span class="pill muted" id="budget-pill">DISABLED</span>
      </div>
      <div id="budget-body" class="empty">Loading...</div>
    </div>
    <div class="card">
      <div class="section-head">
        <h2 class="section-title">Circuit Breakers &amp; Ingress</h2>
        <span class="pill" id="breaker-pill">ALL CLOSED</span>
      </div>
      <div id="ingress-chips" class="chips" style="margin-bottom:12px;"></div>
      <div id="breaker-body" class="empty">Loading...</div>
    </div>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <h2 class="section-title">Usage &amp; Cost Breakdown</h2>
      <div class="tabs" id="dim-tabs">
        <button class="tab active" data-dim="by_provider" data-key="provider" type="button">Provider</button>
        <button class="tab" data-dim="by_model" data-key="model" type="button">Model</button>
        <button class="tab" data-dim="by_ingress" data-key="ingress" type="button">Protocol</button>
        <button class="tab" data-dim="by_task" data-key="task_id" type="button">Task</button>
        <button class="tab" data-dim="by_worktree" data-key="worktree" type="button">Worktree</button>
      </div>
    </div>
    <div class="table-wrap" id="breakdown-body"></div>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <h2 class="section-title">Recent Requests</h2>
      <span class="sub" id="recent-meta">Latest 25 events</span>
    </div>
    <div class="table-wrap" id="recent-body"></div>
  </section>

  <footer>
    <span>Read-only local dashboard · zero external dependencies · keys never exposed</span>
    <span id="updated-at" class="sub">Updated: -</span>
  </footer>
</div>

<script>
(function () {
  let currentWindow = "7d";
  let currentDim = "by_provider";
  let currentKey = "provider";
  let autoRefresh = true;
  let lastData = null;
  let timer = null;

  const $ = (id) => document.getElementById(id);

  function fmtTokens(n) {
    n = Number(n || 0);
    if (n >= 1000000) return (n / 1000000).toFixed(2) + "M";
    if (n >= 1000) return (n / 1000).toFixed(1) + "k";
    return String(Math.round(n));
  }

  function fmtUsd(n) {
    return "$" + Number(n || 0).toFixed(4);
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleString(undefined, { hour12: false });
  }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") node.className = v;
        else node.setAttribute(k, v);
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function renderBudget(b) {
    const body = $("budget-body");
    body.innerHTML = "";
    const pill = $("budget-pill");
    if (!b || !b.active) {
      pill.className = "pill muted";
      pill.textContent = "DISABLED";
      body.appendChild(el("div", { class: "empty" }, "No budget caps configured. Use 'clhub budget set --daily <usd> --warn-pct 80' to enable."));
      return;
    }
    const anyExc = b.daily_exceeded || (b.tasks || []).some((t) => t.exceeded);
    const anyWarn = b.daily_warning || (b.tasks || []).some((t) => t.warning);
    pill.className = anyExc ? "pill danger" : (anyWarn ? "pill warn" : "pill");
    pill.textContent = anyExc ? "EXCEEDED" : (anyWarn ? "WARN" : "ACTIVE");

    const addBar = (title, spent, limit, pct, exceeded, warning, sub) => {
      const row = el("div", { class: "budget-row" });
      const top = el("div", { class: "budget-top" });
      top.appendChild(el("span", { class: "mono" }, title));
      const state = exceeded ? "EXCEEDED" : (warning ? "WARN" : "OK");
      top.appendChild(el("span", { class: "mono" }, `${fmtUsd(spent)} / ${fmtUsd(limit)} (${pct.toFixed(1)}% · ${state})`));
      row.appendChild(top);
      const track = el("div", { class: "bar-track" });
      const cls = exceeded ? "bar-fill danger" : (warning ? "bar-fill warn" : "bar-fill ok");
      const fill = el("div", { class: cls });
      fill.style.width = Math.min(100, Math.max(0, pct)) + "%";
      track.appendChild(fill);
      row.appendChild(track);
      if (sub) row.appendChild(el("div", { class: "sub", style: "margin-top:4px;" }, sub));
      body.appendChild(row);
    };

    if (b.daily_usd !== null && b.daily_usd !== undefined) {
      const pct = b.daily_usd > 0 ? (Number(b.daily_spend_usd || 0) / Number(b.daily_usd)) * 100 : 100;
      addBar(
        "Rolling 24h Daily Cap",
        b.daily_spend_usd || 0,
        b.daily_usd,
        pct,
        !!b.daily_exceeded,
        !!b.daily_warning,
        `action=${b.action} · soft_warn=${b.warn_pct || 0}%`
      );
    }
    for (const t of b.tasks || []) {
      const pct = t.limit_usd > 0 ? (Number(t.spend_usd || 0) / Number(t.limit_usd)) * 100 : 100;
      addBar(
        `Task: ${t.task_id}`,
        t.spend_usd || 0,
        t.limit_usd,
        pct,
        !!t.exceeded,
        !!t.warning,
        `action=${t.action}`
      );
    }
    if (!body.children.length) {
      body.appendChild(el("div", { class: "empty" }, `Default task cap: $${Number(b.default_task_usd || 0).toFixed(2)} USD (action=${b.action}, soft_warn=${b.warn_pct || 0}%)`));
    }
  }

  function renderBreakers(br, ingress) {
    const chips = $("ingress-chips");
    chips.innerHTML = "";
    for (const ep of ingress || []) {
      chips.appendChild(el("span", { class: "chip" }, ep));
    }
    const pill = $("breaker-pill");
    const body = $("breaker-body");
    body.innerHTML = "";
    const openCount = Number((br && br.open_count) || 0);
    const halfOpen = (br && br.half_open_providers) || [];
    if (openCount > 0) {
      pill.className = "pill danger";
      pill.textContent = `${openCount} OPEN`;
    } else if (halfOpen.length > 0) {
      pill.className = "pill warn";
      pill.textContent = `${halfOpen.length} HALF_OPEN`;
    } else {
      pill.className = "pill";
      pill.textContent = "ALL CLOSED";
    }
    const provs = (br && br.providers) || {};
    const keys = Object.keys(provs);
    if (!keys.length) {
      body.appendChild(el("div", { class: "empty" }, "All providers healthy (no recorded breaker trips)."));
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of ["Provider", "State", "Cooldown", "Fails", "Kind"]) {
      hr.appendChild(el("th", null, h));
    }
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const pid of keys) {
      const info = provs[pid] || {};
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, pid));
      tr.appendChild(el("td", { class: "mono" }, info.state || "CLOSED"));
      tr.appendChild(el("td", { class: "mono" }, info.state === "OPEN" ? `${info.remaining_seconds || 0}s` : "-"));
      tr.appendChild(el("td", { class: "num" }, info.consecutive || 0));
      tr.appendChild(el("td", { class: "mono" }, info.kind || "-"));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    body.appendChild(tbl);
  }

  function renderBreakdown(data) {
    const container = $("breakdown-body");
    container.innerHTML = "";
    const rows = (data && data.ledger && data.ledger[currentDim]) || [];
    if (!rows.length) {
      container.appendChild(el("div", { class: "empty" }, "No recorded requests in this window."));
      return;
    }
    const maxCost = Math.max(0.000001, ...rows.map((r) => Number(r.cost_usd || 0)));
    const maxReq = Math.max(1, ...rows.map((r) => Number(r.requests || 0)));
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    hr.appendChild(el("th", null, "Name"));
    hr.appendChild(el("th", { class: "num" }, "Reqs"));
    hr.appendChild(el("th", { class: "num" }, "Tokens"));
    hr.appendChild(el("th", { class: "num" }, "Cache Hit"));
    hr.appendChild(el("th", { class: "num" }, "Cost (USD)"));
    hr.appendChild(el("th", { class: "num" }, "Avg Lat"));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      const nameTd = el("td", { class: "mono" });
      nameTd.appendChild(el("div", null, r[currentKey] || "-"));
      const track = el("div", { class: "bar-track" });
      const fill = el("div", { class: "bar-fill" });
      const pct = Number(r.cost_usd || 0) > 0 ? (Number(r.cost_usd) / maxCost) * 100 : (Number(r.requests || 0) / maxReq) * 100;
      fill.style.width = Math.max(2, Math.min(100, pct)) + "%";
      track.appendChild(fill);
      nameTd.appendChild(track);
      tr.appendChild(nameTd);
      tr.appendChild(el("td", { class: "num" }, r.requests || 0));
      tr.appendChild(el("td", { class: "num" }, fmtTokens(r.total_tokens)));
      tr.appendChild(el("td", { class: "num" }, (Number(r.cache_hit_rate || 0) * 100).toFixed(1) + "%"));
      tr.appendChild(el("td", { class: "num" }, fmtUsd(r.cost_usd)));
      tr.appendChild(el("td", { class: "num" }, `${r.avg_latency_ms || 0}ms`));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    container.appendChild(tbl);
  }

  function renderRecent(rows) {
    const container = $("recent-body");
    container.innerHTML = "";
    if (!rows || !rows.length) {
      container.appendChild(el("div", { class: "empty" }, "No recent requests recorded."));
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const [label, cls] of [
      ["Time", ""], ["Task", ""], ["Worktree", ""], ["Provider", ""],
      ["Model", ""], ["Ingress", ""], ["Tokens (I/O)", "num"],
      ["Cost", "num"], ["Lat", "num"], ["Status", ""]
    ]) {
      hr.appendChild(el("th", cls ? { class: cls } : null, label));
    }
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, fmtTime(r.ts)));
      tr.appendChild(el("td", { class: "mono" }, r.task_id || "unscoped"));
      tr.appendChild(el("td", { class: "mono" }, r.worktree || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.provider || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.model || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.ingress || "-"));
      tr.appendChild(el("td", { class: "num" }, `${fmtTokens(r.input_tokens)}/${fmtTokens(r.output_tokens)}`));
      tr.appendChild(el("td", { class: "num" }, fmtUsd(r.cost_usd)));
      tr.appendChild(el("td", { class: "num" }, `${r.latency_ms || 0}ms`));
      const st = String(r.status || "ok");
      const stCls = st === "ok" ? "pill" : (st.includes("budget") ? "pill danger" : "pill warn");
      const stTd = el("td");
      stTd.appendChild(el("span", { class: stCls }, st));
      tr.appendChild(stTd);
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    container.appendChild(tbl);
  }

  function renderAll(data) {
    lastData = data;
    const b = data.bridge || {};
    const tot = (data.ledger && data.ledger.totals) || {};
    const l24 = data.ledger_24h || {};
    const wp = b.warm_pool || {};
    const bud = data.budget || {};

    $("hdr-sub").textContent = `pid=${b.pid || "-"} · active=${b.active_requests || 0} · read-only local kernel`;
    $("live-pill").className = "pill";
    $("live-txt").textContent = `LIVE · PID ${b.pid || "-"}`;

    $("kpi-spend").textContent = fmtUsd(tot.cost_usd);
    $("kpi-spend-sub").textContent = `24h: ${fmtUsd(l24.cost_usd)} USD (${l24.requests || 0} reqs)`;

    $("kpi-reqs").textContent = String(tot.requests || 0);
    $("kpi-reqs-sub").textContent = `ok=${tot.ok_requests || 0} · err=${tot.error_requests || 0} · avg ${tot.avg_latency_ms || 0}ms`;

    $("kpi-toks").textContent = fmtTokens(tot.total_tokens);
    $("kpi-toks-sub").textContent = `in=${fmtTokens(tot.input_tokens)} · out=${fmtTokens(tot.output_tokens)} · cache ${(Number(tot.cache_hit_rate || 0) * 100).toFixed(1)}%`;

    const guardState = !bud.active ? "OFF" : (bud.daily_exceeded || (bud.tasks || []).some((t) => t.exceeded) ? "EXCEEDED" : (bud.daily_warning || (bud.tasks || []).some((t) => t.warning) ? "WARN" : "ACTIVE"));
    $("kpi-guard").textContent = guardState;
    $("kpi-guard-sub").textContent = `warm pool: ${wp.pool_size || 0}/${wp.max_size || 6} · hit ${(Number(wp.continuation_hit_rate || 0) * 100).toFixed(1)}%`;

    renderBudget(bud);
    renderBreakers(data.breakers, b.ingress_endpoints);
    renderBreakdown(data);
    renderRecent((data.ledger && data.ledger.recent) || []);

    $("exp-csv").href = `/dashboard/api/export?format=csv&window=${encodeURIComponent(currentWindow)}`;
    $("exp-json").href = `/dashboard/api/export?format=json&window=${encodeURIComponent(currentWindow)}`;
    $("updated-at").textContent = `Updated: ${data.generated_at || "-"}`;
  }

  async function fetchOverview() {
    try {
      const resp = await fetch(`/dashboard/api/overview?window=${encodeURIComponent(currentWindow)}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      renderAll(data);
    } catch (err) {
      $("live-pill").className = "pill danger";
      $("live-txt").textContent = `OFFLINE (${err.message})`;
    }
  }

  function schedule() {
    if (timer) clearInterval(timer);
    if (autoRefresh) timer = setInterval(fetchOverview, 5000);
  }

  $("win-select").addEventListener("change", (e) => {
    currentWindow = e.target.value;
    fetchOverview();
  });
  $("refresh-btn").addEventListener("click", fetchOverview);
  $("auto-btn").addEventListener("click", () => {
    autoRefresh = !autoRefresh;
    $("auto-btn").textContent = `Auto 5s: ${autoRefresh ? "ON" : "OFF"}`;
    $("auto-btn").className = autoRefresh ? "active" : "";
    schedule();
  });
  $("dim-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button.tab");
    if (!btn) return;
    currentDim = btn.dataset.dim;
    currentKey = btn.dataset.key;
    for (const b of $("dim-tabs").querySelectorAll("button.tab")) {
      b.classList.toggle("active", b === btn);
    }
    if (lastData) renderBreakdown(lastData);
  });

  fetchOverview();
  schedule();
})();
</script>
</body>
</html>
"""


def render_dashboard_html() -> str:
    return _DASHBOARD_HTML


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub ui",
        description="Open or inspect the local read-only clhub web dashboard.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT, help="Local bridge port (default: 58488)")
    parser.add_argument("--no-open", action="store_true", help="Print URL without opening a browser tab")
    parser.add_argument("--no-start", action="store_true", help="Do not auto-start bridge daemon if stopped")
    parser.add_argument("--json", action="store_true", help="Output dashboard endpoint info as JSON")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    port = int(args.port)
    url = f"http://127.0.0.1:{port}/dashboard"

    health = fetch_bridge_health(port, timeout=1.0)
    running = health is not None
    if not running and not args.no_start:
        rc = _start_bridge_daemon(port)
        if rc != 0:
            return rc
        health = fetch_bridge_health(port, timeout=1.0)
        running = health is not None

    opened = False
    if running and not args.no_open and not args.json:
        try:
            opened = bool(webbrowser.open(url))
        except Exception:
            opened = False

    if args.json:
        print(
            json.dumps(
                {
                    "url": url,
                    "port": port,
                    "running": running,
                    "pid": health.get("pid") if isinstance(health, dict) else None,
                    "opened": opened,
                },
                indent=2,
            )
        )
        return 0

    status_txt = f"RUNNING (pid={health.get('pid')})" if running and isinstance(health, dict) else "STOPPED"
    print(f"clhub local dashboard ({status_txt}): {url}")
    if not running:
        print("Start the bridge first with: clhub bridge start")
    return 0


if __name__ == "__main__":
    sys.exit(main())
