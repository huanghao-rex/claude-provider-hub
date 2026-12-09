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
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional
import webbrowser

from .alerts import collect_alert_status
from .budget import collect_budget_status
from .ledger import UsageLedger, get_ledger, parse_since_duration
from .ops import DEFAULT_BRIDGE_PORT, _start_bridge_daemon, fetch_bridge_health
from .pricing import collect_pricing_table
from .router import collect_router_status

ALLOWED_WINDOWS = ("24h", "7d", "30d", "all")
ICON_PATH = Path(__file__).resolve().parent / "clhub-icon.png"


def get_dashboard_icon_bytes() -> Optional[bytes]:
    """Return bundled clhub-icon.png bytes when present on disk."""
    try:
        if ICON_PATH.is_file():
            return ICON_PATH.read_bytes()
    except OSError:
        return None
    return None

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


def _safe_routing_snapshot(routing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if isinstance(routing, dict):
        raw = routing
    else:
        try:
            raw = collect_router_status()
        except Exception:
            raw = {}
    scenarios = raw.get("scenarios") if isinstance(raw.get("scenarios"), dict) else {}
    return {
        "enabled": bool(raw.get("enabled")),
        "config_exists": bool(raw.get("config_exists")),
        "longContextThreshold": int(raw.get("longContextThreshold") or 60000),
        "longContextHysteresisFloor": int(raw.get("longContextHysteresisFloor") or 48000),
        "scenarios": scenarios,
    }


def _safe_pricing_snapshot(pricing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if isinstance(pricing, dict):
        raw = pricing
    else:
        try:
            raw = collect_pricing_table(custom_only=True)
        except Exception:
            raw = {}
    models = raw.get("models") if isinstance(raw.get("models"), list) else []
    return {
        "pricing_file_exists": bool(raw.get("pricing_file_exists")),
        "custom_count": int(raw.get("custom_count") or 0),
        "builtin_count": int(raw.get("builtin_count") or 0),
        "zero_cost_providers": list(raw.get("zero_cost_providers") or []),
        "models": models[:20],
    }


def _safe_alerts_snapshot(alerts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if isinstance(alerts, dict):
        raw = alerts
    else:
        try:
            raw = collect_alert_status()
        except Exception:
            raw = {}
    recent = raw.get("recent") if isinstance(raw.get("recent"), list) else []
    events_raw = raw.get("events")
    events_safe: Any = dict(events_raw) if isinstance(events_raw, dict) else list(events_raw or [])
    return {
        "enabled": bool(raw.get("enabled")),
        "cooldown_seconds": int(raw.get("cooldown_seconds") or 0),
        "macos_notify": bool(raw.get("macos_notify")),
        "webhook_configured": bool(raw.get("webhook_configured")),
        "webhook_preview": str(raw.get("webhook_preview") or ""),
        "events": events_safe,
        "recent_count": int(raw.get("recent_count") or len(recent)),
        "recent": recent[:10],
    }


def collect_dashboard_payload(
    *,
    window: str = "7d",
    ledger: Optional[UsageLedger] = None,
    bridge_info: Optional[Dict[str, Any]] = None,
    breakers: Optional[Dict[str, Any]] = None,
    providers: Optional[List[Dict[str, Any]]] = None,
    routing: Optional[Dict[str, Any]] = None,
    pricing: Optional[Dict[str, Any]] = None,
    alerts: Optional[Dict[str, Any]] = None,
    recent_limit: int = 25,
) -> Dict[str, Any]:
    """Assemble a read-only, secret-free JSON snapshot for the local dashboard."""
    win = normalize_window(window)
    since_sec = parse_since_duration(win)
    lg = ledger or get_ledger()
    summary = lg.summary(since_seconds=since_sec, top_n=15)
    summary_24h = lg.summary(since_seconds=86400.0, top_n=5)
    trend = lg.trend_series(since_seconds=since_sec, window=win)
    recent = lg.recent(limit=max(1, min(100, int(recent_limit))))
    budget = collect_budget_status(ledger=lg)
    routing_snap = _safe_routing_snapshot(routing)
    pricing_snap = _safe_pricing_snapshot(pricing)
    alerts_snap = _safe_alerts_snapshot(alerts)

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
        "routing": routing_snap,
        "pricing": pricing_snap,
        "alerts": alerts_snap,
        "trend": trend,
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
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>clhub · Local AI Kernel</title>
<link rel="icon" type="image/png" href="/dashboard/icon.png">
<style>
  :root {
    --bg: #0f0e0c;
    --bg-dot: rgba(245, 241, 234, 0.045);
    --bg-glow: rgba(217, 107, 73, 0.14);
    --bg-glow-2: rgba(196, 152, 92, 0.06);
    --surface: #171513;
    --surface-2: #1f1c19;
    --surface-hover: #25211d;
    --border: rgba(245, 241, 234, 0.085);
    --border-strong: rgba(245, 241, 234, 0.16);
    --inner-hi: inset 0 1px 0 rgba(255, 250, 242, 0.055);
    --shadow: 0 1px 2px rgba(0, 0, 0, 0.35), 0 16px 40px -20px rgba(0, 0, 0, 0.65);
    --text: #f5f1ea;
    --text-2: #b5aca0;
    --muted: #7f776d;
    --accent: #d96b49;
    --accent-hi: #eb8463;
    --accent-soft: rgba(217, 107, 73, 0.14);
    --accent-border: rgba(217, 107, 73, 0.36);
    --ok: #34d399;
    --ok-soft: rgba(52, 211, 153, 0.12);
    --ok-border: rgba(52, 211, 153, 0.30);
    --warn: #f5b041;
    --warn-soft: rgba(245, 176, 65, 0.14);
    --warn-border: rgba(245, 176, 65, 0.36);
    --danger: #f87171;
    --danger-soft: rgba(248, 113, 113, 0.14);
    --danger-border: rgba(248, 113, 113, 0.36);
    --ring-track: rgba(245, 241, 234, 0.09);
    --bar-track: rgba(245, 241, 234, 0.075);
    --serif: "New York", "Iowan Old Style", "Palatino Linotype", Georgia, "Songti SC", serif;
    --sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", sans-serif;
    --mono: "SF Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }
  html[data-theme="light"] {
    --bg: #f6f2ea;
    --bg-dot: rgba(26, 24, 22, 0.055);
    --bg-glow: rgba(200, 90, 56, 0.10);
    --bg-glow-2: rgba(180, 140, 84, 0.07);
    --surface: #fffdf9;
    --surface-2: #f3eee4;
    --surface-hover: #ebe4d7;
    --border: rgba(26, 24, 22, 0.095);
    --border-strong: rgba(26, 24, 22, 0.18);
    --inner-hi: inset 0 1px 0 rgba(255, 255, 255, 0.85);
    --shadow: 0 1px 2px rgba(26, 24, 22, 0.04), 0 14px 34px -18px rgba(26, 24, 22, 0.12);
    --text: #1a1816;
    --text-2: #575048;
    --muted: #8a8176;
    --accent: #c85a38;
    --accent-hi: #b24a2a;
    --accent-soft: rgba(200, 90, 56, 0.10);
    --accent-border: rgba(200, 90, 56, 0.30);
    --ok: #0d8a5c;
    --ok-soft: rgba(13, 138, 92, 0.10);
    --ok-border: rgba(13, 138, 92, 0.26);
    --warn: #b4690e;
    --warn-soft: rgba(180, 105, 14, 0.11);
    --warn-border: rgba(180, 105, 14, 0.30);
    --danger: #c6362b;
    --danger-soft: rgba(198, 54, 43, 0.10);
    --danger-border: rgba(198, 54, 43, 0.28);
    --ring-track: rgba(26, 24, 22, 0.09);
    --bar-track: rgba(26, 24, 22, 0.07);
  }
  * { box-sizing: border-box; }
  html { -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }
  body {
    margin: 0;
    min-height: 100vh;
    background-color: var(--bg);
    background-image:
      radial-gradient(ellipse 68% 42% at 14% -6%, var(--bg-glow), transparent 62%),
      radial-gradient(ellipse 52% 36% at 88% 4%, var(--bg-glow-2), transparent 64%),
      radial-gradient(var(--bg-dot) 1px, transparent 1px);
    background-size: 100% 100%, 100% 100%, 24px 24px;
    color: var(--text);
    font-family: var(--sans);
    font-size: 13.5px;
    line-height: 1.5;
    transition: background-color 0.25s ease, color 0.25s ease;
  }
  .shell {
    max-width: 1280px;
    margin: 0 auto;
    padding: 26px 28px 56px;
  }
  .topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding-bottom: 22px;
    border-bottom: 1px solid var(--border);
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 15px;
  }
  .brand-icon-wrap {
    position: relative;
    width: 48px;
    height: 48px;
    border-radius: 13px;
    padding: 1px;
    background: linear-gradient(145deg, rgba(217, 107, 73, 0.55), rgba(245, 241, 234, 0.12));
    box-shadow: 0 10px 26px -8px rgba(217, 107, 73, 0.42), 0 2px 6px rgba(0, 0, 0, 0.35);
    flex-shrink: 0;
  }
  .brand-icon {
    width: 100%;
    height: 100%;
    display: block;
    border-radius: 12px;
    object-fit: cover;
    background: #1a1816;
  }
  .brand-copy { display: flex; flex-direction: column; gap: 2px; }
  .eyebrow {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-family: var(--mono);
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--accent);
  }
  .eyebrow::before {
    content: "";
    width: 14px;
    height: 1.5px;
    border-radius: 2px;
    background: var(--accent);
    opacity: 0.85;
  }
  .brand-title-row {
    display: flex;
    align-items: baseline;
    gap: 10px;
    flex-wrap: wrap;
  }
  h1 {
    margin: 0;
    font-family: var(--serif);
    font-size: 24px;
    font-weight: 600;
    letter-spacing: -0.02em;
    line-height: 1.15;
  }
  .brand-meta {
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .seg-group {
    display: inline-flex;
    align-items: center;
    padding: 3px;
    border-radius: 10px;
    background: var(--surface);
    border: 1px solid var(--border);
    box-shadow: var(--inner-hi);
  }
  .seg-btn {
    border: 0;
    background: transparent;
    color: var(--muted);
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.06em;
    padding: 5px 10px;
    border-radius: 7px;
    cursor: pointer;
    transition: color 0.15s ease, background 0.15s ease;
  }
  .seg-btn:hover { color: var(--text); }
  .seg-btn.active {
    background: var(--accent-soft);
    color: var(--accent-hi);
    box-shadow: inset 0 0 0 1px var(--accent-border);
  }
  .ctrl-btn, a.ctrl-btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 32px;
    padding: 0 11px;
    border-radius: 9px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-2);
    font-family: var(--sans);
    font-size: 12px;
    font-weight: 500;
    text-decoration: none;
    cursor: pointer;
    box-shadow: var(--inner-hi);
    transition: border-color 0.15s ease, color 0.15s ease, background 0.15s ease, transform 0.12s ease;
  }
  .ctrl-btn:hover, a.ctrl-btn:hover {
    border-color: var(--border-strong);
    background: var(--surface-2);
    color: var(--text);
  }
  .ctrl-btn:active, a.ctrl-btn:active { transform: translateY(0.5px); }
  .ctrl-btn.active {
    border-color: var(--accent-border);
    background: var(--accent-soft);
    color: var(--accent-hi);
  }
  .ctrl-btn svg { width: 14px; height: 14px; stroke: currentColor; fill: none; stroke-width: 1.75; stroke-linecap: round; stroke-linejoin: round; }
  .icon-sun { display: none; }
  .icon-moon { display: block; }
  html[data-theme="light"] .icon-sun { display: block; }
  html[data-theme="light"] .icon-moon { display: none; }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.04em;
    font-variant-numeric: tabular-nums;
    background: var(--ok-soft);
    color: var(--ok);
    border: 1px solid var(--ok-border);
    white-space: nowrap;
  }
  .pill.warn { background: var(--warn-soft); color: var(--warn); border-color: var(--warn-border); }
  .pill.danger { background: var(--danger-soft); color: var(--danger); border-color: var(--danger-border); }
  .pill.muted { background: var(--surface-2); color: var(--muted); border-color: var(--border); }
  .pill.accent { background: var(--accent-soft); color: var(--accent-hi); border-color: var(--accent-border); }
  .pulse-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: currentColor;
    box-shadow: 0 0 0 0 currentColor;
    animation: pulse 2.2s ease-out infinite;
  }
  @keyframes pulse {
    0% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.55); }
    70% { box-shadow: 0 0 0 6px rgba(52, 211, 153, 0); }
    100% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0); }
  }
  .pill.danger .pulse-dot, .pill.warn .pulse-dot, .pill.muted .pulse-dot { animation: none; }

  .kpis {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
    margin-top: 22px;
  }
  @media (max-width: 1020px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 560px) { .kpis { grid-template-columns: 1fr; } }
  .card {
    position: relative;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 18px 20px;
    box-shadow: var(--shadow), var(--inner-hi);
    transition: border-color 0.2s ease, background-color 0.2s ease;
  }
  .card:hover { border-color: var(--border-strong); }
  .kpi-card {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    overflow: hidden;
  }
  .kpi-card.hero-spend::before {
    content: "";
    position: absolute;
    top: 0; left: 20px; right: 20px; height: 2px;
    border-radius: 0 0 2px 2px;
    background: linear-gradient(90deg, var(--accent), transparent 85%);
  }
  .kpi-main { min-width: 0; flex: 1; }
  .kpi-label {
    font-family: var(--mono);
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--muted);
  }
  .kpi-val {
    margin-top: 8px;
    font-family: var(--mono);
    font-size: 27px;
    font-weight: 600;
    letter-spacing: -0.03em;
    line-height: 1.1;
    font-variant-numeric: tabular-nums;
    color: var(--text);
  }
  .kpi-val.accent { color: var(--accent-hi); }
  .kpi-sub {
    margin-top: 8px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--text-2);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .ring-box {
    position: relative;
    width: 58px;
    height: 58px;
    flex-shrink: 0;
    display: grid;
    place-items: center;
  }
  .ring-box svg { width: 58px; height: 58px; transform: rotate(-90deg); }
  .ring-bg { fill: none; stroke: var(--ring-track); stroke-width: 4.5; }
  .ring-fg {
    fill: none;
    stroke: var(--accent);
    stroke-width: 4.5;
    stroke-linecap: round;
    transition: stroke-dashoffset 0.55s cubic-bezier(0.22, 1, 0.36, 1);
  }
  .ring-fg.ok { stroke: var(--ok); }
  .ring-txt {
    position: absolute;
    font-family: var(--mono);
    font-size: 10.5px;
    font-weight: 600;
    color: var(--text-2);
    font-variant-numeric: tabular-nums;
  }

  .grid-2 {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 16px;
    margin-top: 16px;
  }
  @media (max-width: 900px) { .grid-2 { grid-template-columns: 1fr; } }
  .section-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 16px;
  }
  .section-title-group { display: flex; flex-direction: column; gap: 2px; }
  .section-title {
    margin: 0;
    font-family: var(--serif);
    font-size: 17px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }
  .section-caption {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
  }

  .budget-row {
    padding: 12px 0;
    border-bottom: 1px solid var(--border);
  }
  .budget-row:first-child { padding-top: 2px; }
  .budget-row:last-child { border-bottom: none; padding-bottom: 2px; }
  .budget-top {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
    font-size: 12.5px;
  }
  .budget-name { font-weight: 600; color: var(--text); }
  .budget-nums {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--text-2);
    font-variant-numeric: tabular-nums;
  }
  .bar-track {
    position: relative;
    width: 100%;
    height: 8px;
    border-radius: 999px;
    background: var(--bar-track);
    overflow: visible;
    margin-top: 8px;
  }
  .bar-fill {
    height: 100%;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--accent), var(--accent-hi));
    transition: width 0.35s cubic-bezier(0.22, 1, 0.36, 1);
  }
  .bar-fill.ok { background: linear-gradient(90deg, #10b981, var(--ok)); }
  .bar-fill.warn { background: linear-gradient(90deg, #d97706, var(--warn)); }
  .bar-fill.danger { background: linear-gradient(90deg, #dc2626, var(--danger)); }
  .warn-tick {
    position: absolute;
    top: -3px;
    bottom: -3px;
    width: 2px;
    border-radius: 2px;
    background: var(--warn);
    opacity: 0.85;
    pointer-events: none;
  }
  .budget-meta {
    margin-top: 7px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
  }

  .mini-stats {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
    margin-bottom: 14px;
  }
  @media (max-width: 520px) { .mini-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .mini-stat {
    padding: 9px 11px;
    border-radius: 10px;
    background: var(--surface-2);
    border: 1px solid var(--border);
  }
  .mini-stat-k {
    font-family: var(--mono);
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
  }
  .mini-stat-v {
    margin-top: 3px;
    font-family: var(--mono);
    font-size: 14px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: var(--text);
  }
  .chips { display: flex; flex-wrap: wrap; gap: 7px; margin-bottom: 14px; }
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-family: var(--mono);
    font-size: 11.5px;
    padding: 4px 10px;
    border-radius: 8px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--text-2);
  }
  .chip-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--accent);
  }

  .tabs { display: flex; flex-wrap: wrap; gap: 6px; }
  .tab {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border-radius: 8px;
    font-size: 12px;
    font-weight: 500;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--text-2);
    cursor: pointer;
    transition: all 0.15s ease;
  }
  .tab:hover { color: var(--text); border-color: var(--border-strong); }
  .tab.active {
    background: var(--accent-soft);
    border-color: var(--accent-border);
    color: var(--accent-hi);
  }
  .tab-cnt {
    font-family: var(--mono);
    font-size: 10.5px;
    padding: 1px 5px;
    border-radius: 999px;
    background: var(--bar-track);
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .tab.active .tab-cnt {
    background: rgba(217, 107, 73, 0.22);
    color: var(--accent-hi);
  }

  .filter-box {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  .filter-input {
    width: 240px;
    max-width: 100%;
    height: 31px;
    padding: 0 11px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    font-family: var(--mono);
    font-size: 12px;
    outline: none;
    transition: border-color 0.15s ease;
  }
  .filter-input::placeholder { color: var(--muted); }
  .filter-input:focus { border-color: var(--accent-border); }

  .table-wrap { overflow-x: auto; }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }
  th, td {
    text-align: left;
    padding: 10px 11px;
    border-bottom: 1px solid var(--border);
    vertical-align: middle;
  }
  th {
    color: var(--muted);
    font-family: var(--mono);
    font-weight: 600;
    font-size: 10.5px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    white-space: nowrap;
  }
  tbody tr { transition: background-color 0.12s ease; }
  tbody tr:hover { background: var(--surface-hover); }
  tbody tr:last-child td { border-bottom: none; }
  td.num, th.num {
    text-align: right;
    font-family: var(--mono);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  td.mono { font-family: var(--mono); font-size: 12px; }
  .cell-trunc {
    max-width: 210px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .share-wrap { display: flex; flex-direction: column; gap: 5px; min-width: 160px; }
  .share-label { font-weight: 500; color: var(--text); }
  .share-track {
    width: 100%;
    height: 5px;
    border-radius: 999px;
    background: var(--bar-track);
    overflow: hidden;
  }
  .share-fill {
    height: 100%;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--accent), var(--accent-hi));
  }
  .empty {
    padding: 18px 14px;
    border-radius: 10px;
    background: var(--surface-2);
    border: 1px dashed var(--border-strong);
    color: var(--text-2);
    font-size: 12.5px;
  }
  .empty code {
    font-family: var(--mono);
    font-size: 11.5px;
    padding: 2px 6px;
    border-radius: 5px;
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--accent-hi);
  }
  .trend-wrap {
    width: 100%;
    overflow-x: auto;
  }
  .trend-svg {
    width: 100%;
    height: 186px;
    display: block;
  }
  .trend-grid {
    stroke: var(--border);
    stroke-width: 1;
    stroke-dasharray: 3 4;
  }
  .trend-axis {
    fill: var(--muted);
    font-family: var(--mono);
    font-size: 10px;
  }
  .trend-line {
    fill: none;
    stroke-width: 2.2;
    stroke-linecap: round;
    stroke-linejoin: round;
  }
  .trend-dot {
    stroke: var(--surface);
    stroke-width: 1.8;
    cursor: pointer;
    transition: r 0.12s ease;
  }
  .trend-dot:hover { r: 5; }
  footer {
    margin-top: 28px;
    padding-top: 16px;
    border-top: 1px solid var(--border);
    color: var(--muted);
    font-family: var(--mono);
    font-size: 11.5px;
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
  }
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <div class="brand">
      <div class="brand-icon-wrap">
        <img class="brand-icon" src="/dashboard/icon.png" alt="clhub" width="46" height="46">
      </div>
      <div class="brand-copy">
        <span class="eyebrow">Local AI Kernel · Observability</span>
        <div class="brand-title-row">
          <h1>clhub</h1>
          <span class="brand-meta" id="hdr-sub">127.0.0.1 · read-only telemetry</span>
        </div>
      </div>
    </div>
    <div class="controls">
      <span class="pill" id="live-pill"><span class="pulse-dot"></span><span id="live-txt">CONNECTING</span></span>
      <div class="seg-group" id="win-seg" role="group" aria-label="Time window">
        <button class="seg-btn" data-win="24h" type="button">24H</button>
        <button class="seg-btn active" data-win="7d" type="button">7D</button>
        <button class="seg-btn" data-win="30d" type="button">30D</button>
        <button class="seg-btn" data-win="all" type="button">ALL</button>
      </div>
      <button class="ctrl-btn active" id="auto-btn" type="button" title="Toggle 5s live polling">5s LIVE</button>
      <button class="ctrl-btn" id="refresh-btn" type="button" title="Refresh now">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
        <span>Refresh</span>
      </button>
      <button class="ctrl-btn" id="theme-btn" type="button" title="Switch Obsidian / Xuan Paper theme" aria-label="Toggle theme">
        <svg class="icon-moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>
        <svg class="icon-sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>
      </button>
      <a class="ctrl-btn" id="exp-csv" href="/dashboard/api/export?format=csv&window=7d">CSV</a>
      <a class="ctrl-btn" id="exp-json" href="/dashboard/api/export?format=json&window=7d">JSON</a>
    </div>
  </header>

  <section class="kpis">
    <article class="card kpi-card hero-spend">
      <div class="kpi-main">
        <div class="kpi-label">Estimated Spend</div>
        <div class="kpi-val accent" id="kpi-spend">$0.0000</div>
        <div class="kpi-sub" id="kpi-spend-sub">24h: $0.0000 USD</div>
      </div>
    </article>
    <article class="card kpi-card">
      <div class="kpi-main">
        <div class="kpi-label">Requests</div>
        <div class="kpi-val" id="kpi-reqs">0</div>
        <div class="kpi-sub" id="kpi-reqs-sub">ok 0 · err 0 · avg 0ms</div>
      </div>
    </article>
    <article class="card kpi-card">
      <div class="kpi-main">
        <div class="kpi-label">Tokens &amp; Cache</div>
        <div class="kpi-val" id="kpi-toks">0</div>
        <div class="kpi-sub" id="kpi-toks-sub">in 0 · out 0</div>
      </div>
      <div class="ring-box" title="Prompt cache hit rate">
        <svg viewBox="0 0 60 60" aria-hidden="true">
          <circle class="ring-bg" cx="30" cy="30" r="24"/>
          <circle class="ring-fg" id="ring-cache" cx="30" cy="30" r="24" stroke-dasharray="150.8" stroke-dashoffset="150.8"/>
        </svg>
        <span class="ring-txt" id="ring-cache-txt">0%</span>
      </div>
    </article>
    <article class="card kpi-card">
      <div class="kpi-main">
        <div class="kpi-label">Guardrails &amp; Pool</div>
        <div class="kpi-val" id="kpi-guard">OFF</div>
        <div class="kpi-sub" id="kpi-guard-sub">warm pool 0/6</div>
      </div>
      <div class="ring-box" title="Warm session continuation hit rate">
        <svg viewBox="0 0 60 60" aria-hidden="true">
          <circle class="ring-bg" cx="30" cy="30" r="24"/>
          <circle class="ring-fg ok" id="ring-warm" cx="30" cy="30" r="24" stroke-dasharray="150.8" stroke-dashoffset="150.8"/>
        </svg>
        <span class="ring-txt" id="ring-warm-txt">0%</span>
      </div>
    </article>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <div class="section-title-group">
        <h2 class="section-title">Spend &amp; Request Trend</h2>
        <span class="section-caption" id="trend-caption">Loading time series...</span>
      </div>
      <div class="seg-group" id="trend-metric-seg" role="group" aria-label="Trend metric">
        <button class="seg-btn active" data-metric="cost" type="button">Spend (USD)</button>
        <button class="seg-btn" data-metric="requests" type="button">Requests</button>
      </div>
    </div>
    <div class="trend-wrap" id="trend-body"></div>
  </section>

  <section class="grid-2">
    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title">Budget Guardrails</h2>
          <span class="section-caption">Soft-warn threshold tick &amp; hard enforcement caps</span>
        </div>
        <span class="pill muted" id="budget-pill">DISABLED</span>
      </div>
      <div id="budget-body" class="empty">Loading budget guardrails...</div>
    </article>

    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title">Kernel Topology &amp; Breakers</h2>
          <span class="section-caption">Multi-protocol ingress &amp; upstream circuit health</span>
        </div>
        <span class="pill" id="breaker-pill">ALL CLOSED</span>
      </div>
      <div class="mini-stats">
        <div class="mini-stat"><div class="mini-stat-k">Active</div><div class="mini-stat-v" id="ms-active">0</div></div>
        <div class="mini-stat"><div class="mini-stat-k">Warm Pool</div><div class="mini-stat-v" id="ms-warm">0/6</div></div>
        <div class="mini-stat"><div class="mini-stat-k">Retries</div><div class="mini-stat-v" id="ms-retries">0</div></div>
        <div class="mini-stat"><div class="mini-stat-k">Providers</div><div class="mini-stat-v" id="ms-provs">0</div></div>
      </div>
      <div id="ingress-chips" class="chips"></div>
      <div id="breaker-body" class="empty">Loading circuit breakers...</div>
    </article>
  </section>

  <section class="grid-2">
    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title">Smart Routing &amp; Custom Pricing</h2>
          <span class="section-caption" id="routing-caption">Scenario model routing &amp; pricing overrides (read-only)</span>
        </div>
        <span class="pill muted" id="routing-pill">DEFAULT</span>
      </div>
      <div id="routing-chips" class="chips"></div>
      <div id="routing-body" class="table-wrap"></div>
      <div id="pricing-body" style="margin-top:12px;"></div>
    </article>

    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title">Proactive Alerts</h2>
          <span class="section-caption" id="alerts-caption">Local notifications &amp; masked webhook dispatch log</span>
        </div>
        <span class="pill muted" id="alerts-pill">DISABLED</span>
      </div>
      <div id="alerts-chips" class="chips"></div>
      <div id="alerts-body" class="table-wrap"></div>
    </article>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <div class="section-title-group">
        <h2 class="section-title">Usage &amp; Cost Breakdown</h2>
        <span class="section-caption" id="breakdown-caption">Aggregated by provider</span>
      </div>
      <div class="tabs" id="dim-tabs">
        <button class="tab active" data-dim="by_provider" data-key="provider" data-label="provider" type="button">Provider <span class="tab-cnt" id="cnt-by_provider">0</span></button>
        <button class="tab" data-dim="by_model" data-key="model" data-label="model" type="button">Model <span class="tab-cnt" id="cnt-by_model">0</span></button>
        <button class="tab" data-dim="by_ingress" data-key="ingress" data-label="protocol" type="button">Protocol <span class="tab-cnt" id="cnt-by_ingress">0</span></button>
        <button class="tab" data-dim="by_task" data-key="task_id" data-label="task" type="button">Task <span class="tab-cnt" id="cnt-by_task">0</span></button>
        <button class="tab" data-dim="by_worktree" data-key="worktree" data-label="worktree" type="button">Worktree <span class="tab-cnt" id="cnt-by_worktree">0</span></button>
      </div>
    </div>
    <div class="table-wrap" id="breakdown-body"></div>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <div class="section-title-group">
        <h2 class="section-title">Recent Requests</h2>
        <span class="section-caption" id="recent-meta">Latest 25 events</span>
      </div>
      <div class="filter-box">
        <input class="filter-input" id="recent-filter" type="search" placeholder="Filter task, provider, model, status..." aria-label="Filter recent requests">
      </div>
    </div>
    <div class="table-wrap" id="recent-body"></div>
  </section>

  <footer>
    <span>clhub · read-only loopback console · zero external assets · credentials never exposed</span>
    <span id="updated-at">Updated: -</span>
  </footer>
</div>

<script>
(function () {
  const RING_CIRC = 2 * Math.PI * 24;
  let currentWindow = "7d";
  let currentTrendMetric = "cost";
  let currentDim = "by_provider";
  let currentKey = "provider";
  let currentLabel = "provider";
  let autoRefresh = true;
  let filterQuery = "";
  let lastData = null;
  let timer = null;

  const $ = (id) => document.getElementById(id);

  try {
    const savedTheme = localStorage.getItem("clhub_dash_theme");
    if (savedTheme === "light" || savedTheme === "dark") {
      document.documentElement.setAttribute("data-theme", savedTheme);
    }
  } catch (_) {}

  function setRing(circleId, textId, ratio) {
    const clamped = Math.max(0, Math.min(1, Number(ratio || 0)));
    const circle = $(circleId);
    const label = $(textId);
    if (circle) {
      circle.style.strokeDasharray = RING_CIRC.toFixed(2);
      circle.style.strokeDashoffset = (RING_CIRC * (1 - clamped)).toFixed(2);
    }
    if (label) label.textContent = Math.round(clamped * 100) + "%";
  }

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
    return d.toLocaleString(undefined, {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
    });
  }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") node.className = v;
        else if (v !== null && v !== undefined) node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function renderBudget(b) {
    const body = $("budget-body");
    clearNode(body);
    const pill = $("budget-pill");
    if (!b || !b.active) {
      pill.className = "pill muted";
      pill.textContent = "DISABLED";
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode("No budget caps active. Configure with "));
      empty.appendChild(el("code", null, "clhub budget set --daily 5 --warn-pct 80"));
      body.appendChild(empty);
      return;
    }
    const scopedAll = [].concat(b.tasks || [], b.worktrees || [], b.providers || []);
    const anyExc = b.daily_exceeded || scopedAll.some((x) => x.exceeded);
    const anyWarn = b.daily_warning || scopedAll.some((x) => x.warning);
    pill.className = anyExc ? "pill danger" : (anyWarn ? "pill warn" : "pill");
    pill.textContent = anyExc ? "EXCEEDED" : (anyWarn ? "WARN" : "ACTIVE");

    const warnPct = Number(b.warn_pct || 0);
    const addBar = (title, spent, limit, pct, exceeded, warning, action) => {
      const row = el("div", { class: "budget-row" });
      const top = el("div", { class: "budget-top" });
      top.appendChild(el("span", { class: "budget-name" }, title));
      top.appendChild(el("span", { class: "budget-nums" }, `${fmtUsd(spent)} / ${fmtUsd(limit)} (${pct.toFixed(1)}%)`));
      row.appendChild(top);
      const track = el("div", { class: "bar-track" });
      const cls = exceeded ? "bar-fill danger" : (warning ? "bar-fill warn" : "bar-fill ok");
      const fill = el("div", { class: cls });
      fill.style.width = Math.min(100, Math.max(0, pct)) + "%";
      track.appendChild(fill);
      if (warnPct > 0 && warnPct < 100) {
        const tick = el("div", { class: "warn-tick", title: `Soft-warn threshold: ${warnPct}%` });
        tick.style.left = warnPct + "%";
        track.appendChild(tick);
      }
      row.appendChild(track);
      const meta = el("div", { class: "budget-meta" });
      meta.appendChild(el("span", null, `action=${action}${warnPct > 0 ? " · warn@" + warnPct + "%" : ""}`));
      const st = exceeded ? "EXCEEDED" : (warning ? "WARN" : "OK");
      const stCls = exceeded ? "pill danger" : (warning ? "pill warn" : "pill");
      meta.appendChild(el("span", { class: stCls }, st));
      row.appendChild(meta);
      body.appendChild(row);
    };

    if (b.daily_usd !== null && b.daily_usd !== undefined) {
      const spent24 = Number(b.daily_spent_24h_usd || b.daily_spend_usd || 0);
      const pct = b.daily_usd > 0 ? (spent24 / Number(b.daily_usd)) * 100 : 100;
      addBar("Rolling 24h Daily Cap", spent24, b.daily_usd, pct, !!b.daily_exceeded, !!b.daily_warning, b.action || "downgrade");
    }
    for (const t of b.tasks || []) {
      const sp = Number(t.spent_usd || t.spend_usd || 0);
      const pct = t.limit_usd > 0 ? (sp / Number(t.limit_usd)) * 100 : 100;
      addBar(`Task · ${t.task_id}`, sp, t.limit_usd, pct, !!t.exceeded, !!t.warning, t.action || b.action || "downgrade");
    }
    for (const w of b.worktrees || []) {
      const sp = Number(w.spent_usd || 0);
      const pct = w.limit_usd > 0 ? (sp / Number(w.limit_usd)) * 100 : 100;
      addBar(`Worktree · ${w.worktree}`, sp, w.limit_usd, pct, !!w.exceeded, !!w.warning, w.action || b.action || "downgrade");
    }
    for (const p of b.providers || []) {
      const sp = Number(p.spent_usd || 0);
      const pct = p.limit_usd > 0 ? (sp / Number(p.limit_usd)) * 100 : 100;
      addBar(`Provider (24h) · ${p.provider}`, sp, p.limit_usd, pct, !!p.exceeded, !!p.warning, p.action || b.action || "downgrade");
    }
    if (!body.children.length) {
      const parts = [];
      if (b.default_task_usd !== null && b.default_task_usd !== undefined) parts.push(`default task $${Number(b.default_task_usd).toFixed(2)}`);
      if (b.default_worktree_usd !== null && b.default_worktree_usd !== undefined) parts.push(`default worktree $${Number(b.default_worktree_usd).toFixed(2)}`);
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode(`Active defaults: ${parts.join(" · ") || "configured"} (action=${b.action}, warn=${warnPct}%).`));
      body.appendChild(empty);
    }
  }

  function renderBreakers(br, ingress) {
    const chips = $("ingress-chips");
    clearNode(chips);
    for (const ep of ingress || []) {
      const chip = el("span", { class: "chip" });
      chip.appendChild(el("span", { class: "chip-dot" }));
      chip.appendChild(document.createTextNode(ep));
      chips.appendChild(chip);
    }
    const pill = $("breaker-pill");
    const body = $("breaker-body");
    clearNode(body);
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
      body.appendChild(el("div", { class: "empty" }, "All upstream circuits healthy — no recorded breaker trips."));
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of ["Provider", "State", "Cooldown", "Fails", "Kind"]) {
      hr.appendChild(el("th", h === "Fails" ? { class: "num" } : null, h));
    }
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const pid of keys) {
      const info = provs[pid] || {};
      const st = info.state || "CLOSED";
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, pid));
      const stTd = el("td");
      const stCls = st === "OPEN" ? "pill danger" : (st === "HALF_OPEN" ? "pill warn" : "pill");
      stTd.appendChild(el("span", { class: stCls }, st));
      tr.appendChild(stTd);
      tr.appendChild(el("td", { class: "mono" }, st === "OPEN" ? `${info.remaining_seconds || 0}s` : "-"));
      tr.appendChild(el("td", { class: "num" }, info.consecutive || 0));
      tr.appendChild(el("td", { class: "mono" }, info.kind || "-"));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    body.appendChild(tbl);
  }

  function renderBreakdown(data) {
    const ledger = (data && data.ledger) || {};
    for (const dim of ["by_provider", "by_model", "by_ingress", "by_task", "by_worktree"]) {
      const badge = $("cnt-" + dim);
      if (badge) badge.textContent = String((ledger[dim] || []).length);
    }
    $("breakdown-caption").textContent = `Aggregated by ${currentLabel} · window ${currentWindow}`;
    const container = $("breakdown-body");
    clearNode(container);
    const rows = ledger[currentDim] || [];
    if (!rows.length) {
      container.appendChild(el("div", { class: "empty" }, `No recorded requests in the ${currentWindow} window.`));
      return;
    }
    const maxCost = Math.max(0.000001, ...rows.map((r) => Number(r.cost_usd || 0)));
    const maxReq = Math.max(1, ...rows.map((r) => Number(r.requests || 0)));
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    hr.appendChild(el("th", null, "Dimension"));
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
      const wrap = el("div", { class: "share-wrap" });
      wrap.appendChild(el("span", { class: "share-label" }, r[currentKey] || "-"));
      const track = el("div", { class: "share-track" });
      const fill = el("div", { class: "share-fill" });
      const pct = Number(r.cost_usd || 0) > 0 ? (Number(r.cost_usd) / maxCost) * 100 : (Number(r.requests || 0) / maxReq) * 100;
      fill.style.width = Math.max(2, Math.min(100, pct)) + "%";
      track.appendChild(fill);
      wrap.appendChild(track);
      nameTd.appendChild(wrap);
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
    clearNode(container);
    const allRows = rows || [];
    const q = filterQuery.trim().toLowerCase();
    const filtered = q
      ? allRows.filter((r) =>
          [r.task_id, r.worktree, r.provider, r.model, r.ingress, r.status]
            .map((x) => String(x || "").toLowerCase())
            .some((s) => s.includes(q))
        )
      : allRows;
    $("recent-meta").textContent = q
      ? `Showing ${filtered.length} of ${allRows.length} recent events`
      : `Latest ${allRows.length} events`;
    if (!filtered.length) {
      container.appendChild(el("div", { class: "empty" }, q ? `No events matching "${filterQuery}".` : "No recent requests recorded yet."));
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
    for (const r of filtered) {
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, fmtTime(r.ts)));
      tr.appendChild(el("td", { class: "mono cell-trunc", title: r.task_id || "unscoped" }, r.task_id || "unscoped"));
      tr.appendChild(el("td", { class: "mono cell-trunc", title: r.worktree || "-" }, r.worktree || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.provider || "-"));
      tr.appendChild(el("td", { class: "mono cell-trunc", title: r.model || "-" }, r.model || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.ingress || "-"));
      tr.appendChild(el("td", { class: "num" }, `${fmtTokens(r.input_tokens)} / ${fmtTokens(r.output_tokens)}`));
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

  function renderRoutingPricing(rt, pr) {
    const pill = $("routing-pill");
    const chips = $("routing-chips");
    const rBody = $("routing-body");
    const pBody = $("pricing-body");
    clearNode(chips);
    clearNode(rBody);
    clearNode(pBody);

    const scenarios = (rt && rt.scenarios) || {};
    const customModels = (pr && pr.models) || [];
    const customCount = Number((pr && pr.custom_count) || customModels.length || 0);
    const activeRoutes = Object.entries(scenarios).filter(([, info]) => info && info.effective);

    if ((rt && rt.enabled) || customCount > 0) {
      pill.className = "pill";
      pill.textContent = `${activeRoutes.length} ROUTES · ${customCount} CUSTOM`;
    } else {
      pill.className = "pill muted";
      pill.textContent = "DEFAULT";
    }

    const addChip = (txt) => {
      const c = el("span", { class: "chip" });
      c.appendChild(el("span", { class: "chip-dot" }));
      c.appendChild(document.createTextNode(txt));
      chips.appendChild(c);
    };
    addChip(`longContext >= ${fmtTokens((rt && rt.longContextThreshold) || 60000)}`);
    addChip(`pricing: ${customCount} custom / ${(pr && pr.builtin_count) || 0} built-in`);

    if (!activeRoutes.length) {
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode("No scenario routes active. Configure with "));
      empty.appendChild(el("code", null, "clhub route set background deepseek,deepseek-chat"));
      rBody.appendChild(empty);
    } else {
      const tbl = el("table");
      const thead = el("thead");
      const hr = el("tr");
      for (const h of ["Scenario", "Target", "Source"]) hr.appendChild(el("th", null, h));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = el("tbody");
      for (const [name, info] of activeRoutes) {
        const tr = el("tr");
        tr.appendChild(el("td", { class: "mono" }, name));
        tr.appendChild(el("td", { class: "mono cell-trunc", title: info.effective }, info.effective));
        tr.appendChild(el("td", { class: "mono" }, info.source || "config"));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      rBody.appendChild(tbl);
    }

    if (customModels.length) {
      const tbl = el("table");
      const thead = el("thead");
      const hr = el("tr");
      for (const [h, cls] of [["Custom Model", ""], ["In/1M", "num"], ["CacheR", "num"], ["Out/1M", "num"]]) {
        hr.appendChild(el("th", cls ? { class: cls } : null, h));
      }
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = el("tbody");
      for (const m of customModels) {
        const tr = el("tr");
        tr.appendChild(el("td", { class: "mono cell-trunc", title: m.model }, m.model));
        tr.appendChild(el("td", { class: "num" }, `$${Number(m.input || 0).toFixed(2)}`));
        tr.appendChild(el("td", { class: "num" }, `$${Number(m.cache_read || 0).toFixed(2)}`));
        tr.appendChild(el("td", { class: "num" }, `$${Number(m.output || 0).toFixed(2)}`));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      pBody.appendChild(tbl);
    }
  }

  function renderAlerts(al) {
    const pill = $("alerts-pill");
    const chips = $("alerts-chips");
    const body = $("alerts-body");
    clearNode(chips);
    clearNode(body);

    const enabled = !!(al && al.enabled);
    pill.className = enabled ? "pill" : "pill muted";
    pill.textContent = enabled ? "ACTIVE" : "DISABLED";

    const addChip = (txt) => {
      const c = el("span", { class: "chip" });
      c.appendChild(el("span", { class: "chip-dot" }));
      c.appendChild(document.createTextNode(txt));
      chips.appendChild(c);
    };
    addChip(`macOS: ${(al && al.macos_notify) ? "on" : "off"}`);
    addChip((al && al.webhook_configured) ? `webhook: ${al.webhook_preview || "configured"}` : "webhook: none");
    if (al && al.cooldown_seconds) addChip(`cooldown: ${al.cooldown_seconds}s`);

    const recent = (al && al.recent) || [];
    if (!recent.length) {
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode("No alerts dispatched yet. Inspect or test with "));
      empty.appendChild(el("code", null, "clhub alert status"));
      body.appendChild(empty);
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of ["Time", "Severity", "Event", "Detail"]) hr.appendChild(el("th", null, h));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const item of recent) {
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, fmtTime(item.ts)));
      const sev = String(item.severity || "info").toLowerCase();
      const sevCls = sev === "critical" || sev === "error" ? "pill danger" : (sev === "warn" || sev === "warning" ? "pill warn" : "pill");
      const sevTd = el("td");
      sevTd.appendChild(el("span", { class: sevCls }, sev.toUpperCase()));
      tr.appendChild(sevTd);
      tr.appendChild(el("td", { class: "mono" }, item.event || "-"));
      tr.appendChild(el("td", { class: "cell-trunc", title: item.message || item.title || "-" }, item.title || item.message || "-"));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    body.appendChild(tbl);
  }

  function renderAll(data) {
    lastData = data;
    const b = data.bridge || {};
    const tot = (data.ledger && data.ledger.totals) || {};
    const l24 = data.ledger_24h || {};
    const wp = b.warm_pool || {};
    const ur = b.upstream_retry || {};
    const bud = data.budget || {};
    const provs = data.providers || [];

    $("hdr-sub").textContent = `127.0.0.1 · pid ${b.pid || "-"} · v${b.version || "3.0"} · active ${b.active_requests || 0}`;
    $("live-pill").className = "pill";
    $("live-txt").textContent = `LIVE · PID ${b.pid || "-"}`;

    $("kpi-spend").textContent = fmtUsd(tot.cost_usd);
    const savedUsd = Number(tot.cache_savings_usd || 0);
    const savedTxt = savedUsd > 0 ? ` · cache saved ${fmtUsd(savedUsd)}` : "";
    $("kpi-spend-sub").textContent = `24h: ${fmtUsd(l24.cost_usd)} USD · ${l24.requests || 0} reqs${savedTxt}`;

    $("kpi-reqs").textContent = String(tot.requests || 0);
    $("kpi-reqs-sub").textContent = `ok ${tot.ok_requests || 0} · err ${tot.error_requests || 0} · avg ${tot.avg_latency_ms || 0}ms`;

    $("kpi-toks").textContent = fmtTokens(tot.total_tokens);
    $("kpi-toks-sub").textContent = `in ${fmtTokens(tot.input_tokens)} · out ${fmtTokens(tot.output_tokens)}`;
    setRing("ring-cache", "ring-cache-txt", Number(tot.cache_hit_rate || 0));

    const budScoped = [].concat(bud.tasks || [], bud.worktrees || [], bud.providers || []);
    const guardState = !bud.active ? "OFF" : (bud.daily_exceeded || budScoped.some((x) => x.exceeded) ? "EXCEEDED" : (bud.daily_warning || budScoped.some((x) => x.warning) ? "WARN" : "ACTIVE"));
    $("kpi-guard").textContent = guardState;
    $("kpi-guard-sub").textContent = `warm pool ${wp.pool_size || 0}/${wp.max_size || 6} · hits ${wp.hits || 0}`;
    setRing("ring-warm", "ring-warm-txt", Number(wp.continuation_hit_rate || 0));

    $("ms-active").textContent = String(b.active_requests || 0);
    $("ms-warm").textContent = `${wp.pool_size || 0}/${wp.max_size || 6}`;
    $("ms-retries").textContent = String(ur.total_retries || 0);
    $("ms-provs").textContent = String(provs.length || 0);

    renderTrend(data.trend);
    renderBudget(bud);
    renderBreakers(data.breakers, b.ingress_endpoints);
    renderRoutingPricing(data.routing, data.pricing);
    renderAlerts(data.alerts);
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

  $("win-seg").addEventListener("click", (e) => {
    const btn = e.target.closest("button.seg-btn");
    if (!btn) return;
    currentWindow = btn.dataset.win;
    for (const b of $("win-seg").querySelectorAll("button.seg-btn")) {
      b.classList.toggle("active", b === btn);
    }
    fetchOverview();
  });
  $("refresh-btn").addEventListener("click", fetchOverview);
  $("auto-btn").addEventListener("click", () => {
    autoRefresh = !autoRefresh;
    $("auto-btn").textContent = autoRefresh ? "5s LIVE" : "PAUSED";
    $("auto-btn").classList.toggle("active", autoRefresh);
    schedule();
  });
  $("theme-btn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
    const next = cur === "light" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem("clhub_dash_theme", next); } catch (_) {}
  });
  $("dim-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button.tab");
    if (!btn) return;
    currentDim = btn.dataset.dim;
    currentKey = btn.dataset.key;
    currentLabel = btn.dataset.label || currentKey;
    for (const b of $("dim-tabs").querySelectorAll("button.tab")) {
      b.classList.toggle("active", b === btn);
    }
    if (lastData) renderBreakdown(lastData);
  });
  function svgEl(tag, attrs, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== null && v !== undefined) node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function renderTrend(trend) {
    const container = $("trend-body");
    clearNode(container);
    const pts = (trend && trend.points) || [];
    const isCost = currentTrendMetric === "cost";
    const gran = (trend && trend.granularity === "hour") ? "hourly" : "daily";
    const peakVal = isCost ? Number((trend && trend.max_cost_usd) || 0) : Number((trend && trend.max_requests) || 0);
    const totVal = isCost ? Number((trend && trend.total_cost_usd) || 0) : Number((trend && trend.total_requests) || 0);
    const peakStr = isCost ? fmtUsd(peakVal) : `${peakVal} reqs`;
    const totStr = isCost ? `${fmtUsd(totVal)} USD` : `${totVal} reqs`;
    $("trend-caption").textContent = `${gran} · window ${currentWindow} · peak ${peakStr} · total ${totStr}`;

    if (!pts.length || peakVal <= 0) {
      container.appendChild(el("div", { class: "empty" }, `No ${isCost ? "spend" : "request"} activity recorded in the ${currentWindow} window.`));
      return;
    }

    const W = 920, H = 186;
    const padL = 58, padR = 16, padT = 14, padB = 28;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxY = peakVal * 1.12;
    const strokeColor = isCost ? "var(--accent)" : "var(--ok)";
    const gradId = isCost ? "trendGradCost" : "trendGradReq";

    const svg = svgEl("svg", { class: "trend-svg", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Usage trend chart" });
    const defs = svgEl("defs");
    const grad = svgEl("linearGradient", { id: gradId, x1: "0", y1: "0", x2: "0", y2: "1" });
    grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": strokeColor, "stop-opacity": "0.28" }));
    grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": strokeColor, "stop-opacity": "0.02" }));
    defs.appendChild(grad);
    svg.appendChild(defs);

    for (const frac of [0, 0.5, 1]) {
      const y = padT + plotH * (1 - frac);
      svg.appendChild(svgEl("line", { class: "trend-grid", x1: padL, y1: y.toFixed(1), x2: W - padR, y2: y.toFixed(1) }));
      const tickVal = maxY * frac;
      const lbl = isCost ? (tickVal >= 1 ? "$" + tickVal.toFixed(2) : "$" + tickVal.toFixed(4)) : String(Math.round(tickVal));
      svg.appendChild(svgEl("text", { class: "trend-axis", x: padL - 8, y: (y + 3.5).toFixed(1), "text-anchor": "end" }, lbl));
    }

    const coords = pts.map((p, idx) => {
      const x = pts.length === 1 ? padL + plotW / 2 : padL + (idx / (pts.length - 1)) * plotW;
      const val = isCost ? Number(p.cost_usd || 0) : Number(p.requests || 0);
      const y = padT + plotH - (val / maxY) * plotH;
      return { x, y, p, val };
    });

    const linePts = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
    const baseY = (padT + plotH).toFixed(1);
    const areaD = `M ${coords[0].x.toFixed(1)} ${baseY} ` +
      coords.map((c) => `L ${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(" ") +
      ` L ${coords[coords.length - 1].x.toFixed(1)} ${baseY} Z`;

    svg.appendChild(svgEl("path", { d: areaD, fill: `url(#${gradId})` }));
    svg.appendChild(svgEl("polyline", { class: "trend-line", points: linePts, stroke: strokeColor }));

    const labelStep = Math.max(1, Math.ceil(pts.length / 8));
    coords.forEach((c, idx) => {
      const dot = svgEl("circle", { class: "trend-dot", cx: c.x.toFixed(1), cy: c.y.toFixed(1), r: c.val > 0 ? "3.2" : "2", fill: strokeColor });
      dot.appendChild(svgEl("title", null, `${c.p.bucket}: ${fmtUsd(c.p.cost_usd)} · ${c.p.requests} reqs · ${fmtTokens(c.p.tokens)} tok`));
      svg.appendChild(dot);
      if (idx === 0 || idx === pts.length - 1 || idx % labelStep === 0) {
        svg.appendChild(svgEl("text", { class: "trend-axis", x: c.x.toFixed(1), y: H - 8, "text-anchor": "middle" }, c.p.label));
      }
    });

    container.appendChild(svg);
  }

  $("trend-metric-seg").addEventListener("click", (e) => {
    const btn = e.target.closest("button.seg-btn");
    if (!btn) return;
    currentTrendMetric = btn.dataset.metric || "cost";
    for (const b of $("trend-metric-seg").querySelectorAll("button.seg-btn")) {
      b.classList.toggle("active", b === btn);
    }
    if (lastData) renderTrend(lastData.trend);
  });
  $("recent-filter").addEventListener("input", (e) => {
    filterQuery = e.target.value || "";
    if (lastData) renderRecent((lastData.ledger && lastData.ledger.recent) || []);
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
