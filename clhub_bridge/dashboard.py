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
    reliability = lg.provider_reliability(since_seconds=since_sec, limit=20)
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
        "reliability": reliability,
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
        <span class="eyebrow" data-i18n="eyebrow">Local AI Kernel · Observability</span>
        <div class="brand-title-row">
          <h1>clhub</h1>
          <span class="brand-meta" id="hdr-sub" data-i18n="hdr_sub_init">127.0.0.1 · read-only telemetry</span>
        </div>
      </div>
    </div>
    <div class="controls">
      <span class="pill" id="live-pill"><span class="pulse-dot"></span><span id="live-txt" data-i18n="connecting">CONNECTING</span></span>
      <div class="seg-group" id="win-seg" role="group" aria-label="Time window">
        <button class="seg-btn" data-win="24h" type="button">24H</button>
        <button class="seg-btn active" data-win="7d" type="button">7D</button>
        <button class="seg-btn" data-win="30d" type="button">30D</button>
        <button class="seg-btn" data-win="all" type="button" data-i18n="win_all">ALL</button>
      </div>
      <button class="ctrl-btn active" id="auto-btn" type="button" data-i18n-title="auto_title" title="Toggle 5s live polling">5s LIVE</button>
      <button class="ctrl-btn" id="refresh-btn" type="button" data-i18n-title="refresh_title" title="Refresh now">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
        <span data-i18n="refresh">Refresh</span>
      </button>
      <button class="ctrl-btn" id="lang-btn" type="button" title="Switch language / 切换中英文" aria-label="Toggle language">中文</button>
      <button class="ctrl-btn" id="theme-btn" type="button" data-i18n-title="theme_title" title="Switch Obsidian / Xuan Paper theme" aria-label="Toggle theme">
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
        <div class="kpi-label" data-i18n="kpi_spend">Estimated Spend</div>
        <div class="kpi-val accent" id="kpi-spend">$0.0000</div>
        <div class="kpi-sub" id="kpi-spend-sub">24h: $0.0000 USD</div>
      </div>
    </article>
    <article class="card kpi-card">
      <div class="kpi-main">
        <div class="kpi-label" data-i18n="kpi_reqs">Requests</div>
        <div class="kpi-val" id="kpi-reqs">0</div>
        <div class="kpi-sub" id="kpi-reqs-sub">ok 0 · err 0 · avg 0ms</div>
      </div>
    </article>
    <article class="card kpi-card">
      <div class="kpi-main">
        <div class="kpi-label" data-i18n="kpi_toks">Tokens &amp; Cache</div>
        <div class="kpi-val" id="kpi-toks">0</div>
        <div class="kpi-sub" id="kpi-toks-sub">in 0 · out 0</div>
      </div>
      <div class="ring-box" data-i18n-title="ring_cache_title" title="Prompt cache hit rate">
        <svg viewBox="0 0 60 60" aria-hidden="true">
          <circle class="ring-bg" cx="30" cy="30" r="24"/>
          <circle class="ring-fg" id="ring-cache" cx="30" cy="30" r="24" stroke-dasharray="150.8" stroke-dashoffset="150.8"/>
        </svg>
        <span class="ring-txt" id="ring-cache-txt">0%</span>
      </div>
    </article>
    <article class="card kpi-card">
      <div class="kpi-main">
        <div class="kpi-label" data-i18n="kpi_guard">Guardrails &amp; Pool</div>
        <div class="kpi-val" id="kpi-guard">OFF</div>
        <div class="kpi-sub" id="kpi-guard-sub">warm pool 0/6</div>
      </div>
      <div class="ring-box" data-i18n-title="ring_warm_title" title="Warm session continuation hit rate">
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
        <h2 class="section-title" data-i18n="sec_trend">Spend &amp; Request Trend</h2>
        <span class="section-caption" id="trend-caption" data-i18n="loading_trend">Loading time series...</span>
      </div>
      <div class="seg-group" id="trend-metric-seg" role="group" aria-label="Trend metric">
        <button class="seg-btn active" data-metric="cost" type="button" data-i18n="trend_cost">Spend (USD)</button>
        <button class="seg-btn" data-metric="requests" type="button" data-i18n="trend_reqs">Requests</button>
      </div>
    </div>
    <div class="trend-wrap" id="trend-body"></div>
  </section>

  <section class="grid-2">
    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title" data-i18n="sec_budget">Budget Guardrails</h2>
          <span class="section-caption" data-i18n="cap_budget">Soft-warn threshold tick &amp; hard enforcement caps</span>
        </div>
        <span class="pill muted" id="budget-pill">DISABLED</span>
      </div>
      <div id="budget-body" class="empty" data-i18n="loading_budget">Loading budget guardrails...</div>
    </article>

    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title" data-i18n="sec_breakers">Kernel Topology &amp; Breakers</h2>
          <span class="section-caption" data-i18n="cap_breakers">Multi-protocol ingress &amp; upstream circuit health</span>
        </div>
        <span class="pill" id="breaker-pill">ALL CLOSED</span>
      </div>
      <div class="mini-stats">
        <div class="mini-stat"><div class="mini-stat-k" data-i18n="ms_active">Active</div><div class="mini-stat-v" id="ms-active">0</div></div>
        <div class="mini-stat"><div class="mini-stat-k" data-i18n="ms_warm">Warm Pool</div><div class="mini-stat-v" id="ms-warm">0/6</div></div>
        <div class="mini-stat"><div class="mini-stat-k" data-i18n="ms_retries">Retries</div><div class="mini-stat-v" id="ms-retries">0</div></div>
        <div class="mini-stat"><div class="mini-stat-k" data-i18n="ms_provs">Providers</div><div class="mini-stat-v" id="ms-provs">0</div></div>
      </div>
      <div id="ingress-chips" class="chips"></div>
      <div id="breaker-body" class="empty" data-i18n="loading_breakers">Loading circuit breakers...</div>
    </article>
  </section>

  <section class="grid-2">
    <article class="card">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title" data-i18n="sec_routing">Smart Routing &amp; Custom Pricing</h2>
          <span class="section-caption" id="routing-caption" data-i18n="cap_routing">Scenario model routing &amp; pricing overrides (read-only)</span>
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
          <h2 class="section-title" data-i18n="sec_alerts">Proactive Alerts</h2>
          <span class="section-caption" id="alerts-caption" data-i18n="cap_alerts">Local notifications &amp; masked webhook dispatch log</span>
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
        <h2 class="section-title" data-i18n="sec_ping">Provider Connectivity &amp; Latency</h2>
        <span class="section-caption" id="ping-caption" data-i18n="cap_ping">Manual zero-token reachability probe (never runs during 5s polling)</span>
      </div>
      <div class="controls">
        <span class="pill muted" id="ping-pill" data-i18n="ping_idle">IDLE</span>
        <button class="ctrl-btn" id="ping-btn" type="button" data-i18n="ping_btn">Probe Now</button>
      </div>
    </div>
    <div class="table-wrap" id="ping-body"><div class="empty" data-i18n="ping_empty">Click Probe Now to check local &amp; cloud provider reachability without spending tokens.</div></div>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <div class="section-title-group">
        <h2 class="section-title" data-i18n="sec_reliability">Provider Reliability &amp; Latency (P50 / P95)</h2>
        <span class="section-caption" id="rel-caption" data-i18n="cap_reliability">Success rate, P50/P95 latency, retries, and HTTP error distribution</span>
      </div>
      <span class="pill muted" id="rel-pill" data-i18n="rel_pill_empty">NO DATA</span>
    </div>
    <div class="table-wrap" id="rel-body"></div>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <div class="section-title-group">
        <h2 class="section-title" data-i18n="sec_breakdown">Usage &amp; Cost Breakdown</h2>
        <span class="section-caption" id="breakdown-caption">Aggregated by provider</span>
      </div>
      <div class="tabs" id="dim-tabs">
        <button class="tab active" data-dim="by_provider" data-key="provider" data-label="provider" type="button"><span data-i18n="dim_provider">Provider</span> <span class="tab-cnt" id="cnt-by_provider">0</span></button>
        <button class="tab" data-dim="by_model" data-key="model" data-label="model" type="button"><span data-i18n="dim_model">Model</span> <span class="tab-cnt" id="cnt-by_model">0</span></button>
        <button class="tab" data-dim="by_ingress" data-key="ingress" data-label="protocol" type="button"><span data-i18n="dim_protocol">Protocol</span> <span class="tab-cnt" id="cnt-by_ingress">0</span></button>
        <button class="tab" data-dim="by_task" data-key="task_id" data-label="task" type="button"><span data-i18n="dim_task">Task</span> <span class="tab-cnt" id="cnt-by_task">0</span></button>
        <button class="tab" data-dim="by_worktree" data-key="worktree" data-label="worktree" type="button"><span data-i18n="dim_worktree">Worktree</span> <span class="tab-cnt" id="cnt-by_worktree">0</span></button>
      </div>
    </div>
    <div class="table-wrap" id="breakdown-body"></div>
  </section>

  <section class="card" style="margin-top:16px;">
    <div class="section-head">
      <div class="section-title-group">
        <h2 class="section-title" data-i18n="sec_recent">Recent Requests</h2>
        <span class="section-caption" id="recent-meta">Latest 25 events</span>
      </div>
      <div class="filter-box">
        <input class="filter-input" id="recent-filter" type="search" data-i18n-placeholder="filter_placeholder" placeholder="Filter task, provider, model, status..." aria-label="Filter recent requests">
      </div>
    </div>
    <div class="table-wrap" id="recent-body"></div>
  </section>

  <footer>
    <span data-i18n="footer_note">clhub · read-only loopback console · zero external assets · credentials never exposed</span>
    <span id="updated-at">Updated: -</span>
  </footer>
</div>

<script>
(function () {
  const RING_CIRC = 2 * Math.PI * 24;
  const I18N = {
    en: {
      page_title: "clhub · Local AI Kernel",
      eyebrow: "Local AI Kernel · Observability",
      hdr_sub_init: "127.0.0.1 · read-only telemetry",
      connecting: "CONNECTING",
      win_all: "ALL",
      auto_live: "5s LIVE",
      auto_paused: "PAUSED",
      auto_title: "Toggle 5s live polling",
      refresh: "Refresh",
      refresh_title: "Refresh now",
      theme_title: "Switch Obsidian / Xuan Paper theme",
      lang_btn: "中文",
      kpi_spend: "Estimated Spend",
      kpi_reqs: "Requests",
      kpi_toks: "Tokens & Cache",
      kpi_guard: "Guardrails & Pool",
      ring_cache_title: "Prompt cache hit rate",
      ring_warm_title: "Warm session continuation hit rate",
      sec_trend: "Spend & Request Trend",
      loading_trend: "Loading time series...",
      trend_cost: "Spend (USD)",
      trend_reqs: "Requests",
      sec_budget: "Budget Guardrails",
      cap_budget: "Soft-warn threshold tick & hard enforcement caps",
      loading_budget: "Loading budget guardrails...",
      sec_breakers: "Kernel Topology & Breakers",
      cap_breakers: "Multi-protocol ingress & upstream circuit health",
      loading_breakers: "Loading circuit breakers...",
      ms_active: "Active",
      ms_warm: "Warm Pool",
      ms_retries: "Retries",
      ms_provs: "Providers",
      sec_routing: "Smart Routing & Custom Pricing",
      cap_routing: "Scenario model routing & pricing overrides (read-only)",
      sec_alerts: "Proactive Alerts",
      cap_alerts: "Local notifications & masked webhook dispatch log",
      sec_breakdown: "Usage & Cost Breakdown",
      dim_provider: "Provider",
      dim_model: "Model",
      dim_protocol: "Protocol",
      dim_task: "Task",
      dim_worktree: "Worktree",
      sec_recent: "Recent Requests",
      filter_placeholder: "Filter task, provider, model, status...",
      footer_note: "clhub · read-only loopback console · zero external assets · credentials never exposed",
      st_disabled: "DISABLED",
      st_active: "ACTIVE",
      st_warn: "WARN",
      st_exceeded: "EXCEEDED",
      st_ok: "OK",
      st_off: "OFF",
      st_default: "DEFAULT",
      st_all_closed: "ALL CLOSED",
      st_open: "{n} OPEN",
      st_half_open: "{n} HALF_OPEN",
      live_pid: "LIVE · PID {pid}",
      offline_err: "OFFLINE ({msg})",
      hdr_sub: "127.0.0.1 · pid {pid} · v{ver} · active {active}",
      spend_sub: "24h: {cost} USD · {reqs} reqs{saved}",
      cache_saved: " · cache saved {usd}",
      reqs_sub: "ok {ok} · err {err} · avg {lat}ms",
      toks_sub: "in {inp} · out {out}",
      guard_sub: "warm pool {pool}/{max} · hits {hits}",
      updated_at: "Updated: {ts}",
      gran_hour: "hourly",
      gran_day: "daily",
      trend_cap: "{gran} · window {win} · peak {peak} · total {total}",
      trend_empty: "No {metric} activity recorded in the {win} window.",
      trend_metric_cost: "spend",
      trend_metric_req: "request",
      reqs_unit: "{n} reqs",
      budget_empty_pre: "No budget caps active. Configure with ",
      budget_daily: "Rolling 24h Daily Cap",
      budget_task: "Task · {id}",
      budget_wt: "Worktree · {id}",
      budget_prov: "Provider (24h) · {id}",
      budget_warn_tip: "Soft-warn threshold: {pct}%",
      budget_defaults: "Active defaults: {parts} (action={action}, warn={warn}%).",
      breakers_empty: "All upstream circuits healthy — no recorded breaker trips.",
      th_provider: "Provider",
      th_state: "State",
      th_cooldown: "Cooldown",
      th_fails: "Fails",
      th_kind: "Kind",
      th_dimension: "Dimension",
      th_reqs: "Reqs",
      th_tokens: "Tokens",
      th_cache_hit: "Cache Hit",
      th_cost_usd: "Cost (USD)",
      th_avg_lat: "Avg Lat",
      breakdown_cap: "Aggregated by {dim} · window {win}",
      breakdown_empty: "No recorded requests in the {win} window.",
      recent_showing: "Showing {shown} of {total} recent events",
      recent_latest: "Latest {total} events",
      recent_no_match: "No events matching '{q}'.",
      recent_empty: "No recent requests recorded yet.",
      th_time: "Time",
      th_task: "Task",
      th_worktree: "Worktree",
      th_model: "Model",
      th_ingress: "Ingress",
      th_tok_io: "Tokens (I/O)",
      th_cost: "Cost",
      th_lat: "Lat",
      th_status: "Status",
      routing_pill: "{routes} ROUTES · {custom} CUSTOM",
      routing_pricing_chip: "pricing: {custom} custom / {builtin} built-in",
      routing_empty_pre: "No scenario routes active. Configure with ",
      th_scenario: "Scenario",
      th_target: "Target",
      th_source: "Source",
      th_custom_model: "Custom Model",
      th_in_1m: "In/1M",
      th_cache_r: "CacheR",
      th_out_1m: "Out/1M",
      alerts_macos: "macOS: {st}",
      alerts_webhook: "webhook: {val}",
      alerts_cooldown: "cooldown: {sec}s",
      on: "on",
      off: "off",
      none: "none",
      configured: "configured",
      alerts_empty_pre: "No alerts dispatched yet. Inspect or test with ",
      th_severity: "Severity",
      th_event: "Event",
      th_detail: "Detail",
      sec_ping: "Provider Connectivity & Latency",
      cap_ping: "Manual zero-token reachability probe (never runs during 5s polling)",
      ping_idle: "IDLE",
      ping_probing: "PROBING...",
      ping_btn: "Probe Now",
      ping_empty: "Click Probe Now to check local & cloud provider reachability without spending tokens.",
      ping_cap_done: "Checked {n} providers at {ts}",
      ping_pill_ok: "{ok} OK · {total} TOTAL",
      ping_pill_err: "{ok} OK · {err} ERR",
      ping_err: "Probe failed: {msg}",
      th_alias: "Alias",
      th_protocol: "Protocol",
      th_latency: "Latency",
      sec_reliability: "Provider Reliability & Latency (P50 / P95)",
      cap_reliability: "Success rate, P50/P95 latency, retries, and HTTP error distribution",
      rel_empty: "No provider latency/reliability data in the {win} window.",
      rel_pill_empty: "NO DATA",
      rel_pill_ok: "{n} PROVIDERS · {pct}% OK",
      rel_pill_warn: "{n} PROVIDERS · {err} ERR",
      th_success: "Success",
      th_p50: "P50",
      th_p95: "P95",
      th_retries: "Retries",
      th_errors: "Errors",
    },
    zh: {
      page_title: "clhub · 本地 AI 内核观测台",
      eyebrow: "本地 AI 内核 · 只读观测台",
      hdr_sub_init: "127.0.0.1 · 只读遥测",
      connecting: "连接中",
      win_all: "全部",
      auto_live: "5秒刷新",
      auto_paused: "已暂停",
      auto_title: "切换 5 秒自动轮询",
      refresh: "刷新",
      refresh_title: "立即刷新",
      theme_title: "切换曜石黑 / 宣纸白主题",
      lang_btn: "EN",
      kpi_spend: "估算费用",
      kpi_reqs: "请求次数",
      kpi_toks: "Token 与缓存",
      kpi_guard: "护栏与热池",
      ring_cache_title: "Prompt 缓存命中率",
      ring_warm_title: "热会话续接命中率",
      sec_trend: "费用与请求趋势",
      loading_trend: "正在加载时间序列...",
      trend_cost: "费用 (USD)",
      trend_reqs: "请求数",
      sec_budget: "预算护栏",
      cap_budget: "软预警刻度线与硬上限拦截状态",
      loading_budget: "正在加载预算护栏...",
      sec_breakers: "内核拓扑与熔断器",
      cap_breakers: "多协议入口与上游链路健康度",
      loading_breakers: "正在加载熔断器状态...",
      ms_active: "活跃请求",
      ms_warm: "热会话池",
      ms_retries: "上游重试",
      ms_provs: "已载厂商",
      sec_routing: "智能路由与自定义单价",
      cap_routing: "场景模型路由规则与单价覆盖（只读）",
      sec_alerts: "主动告警",
      cap_alerts: "本地通知通道与脱敏 Webhook 派发记录",
      sec_breakdown: "用量与成本拆解",
      dim_provider: "厂商",
      dim_model: "模型",
      dim_protocol: "协议",
      dim_task: "任务",
      dim_worktree: "工作树",
      sec_recent: "最近请求",
      filter_placeholder: "筛选任务、厂商、模型、状态...",
      footer_note: "clhub · 本地回环只读控制台 · 零外部资源 · 永不暴露密钥",
      st_disabled: "未启用",
      st_active: "运行中",
      st_warn: "预警",
      st_exceeded: "已超限",
      st_ok: "正常",
      st_off: "关闭",
      st_default: "默认",
      st_all_closed: "全部闭合",
      st_open: "{n} 个熔断",
      st_half_open: "{n} 个半开",
      live_pid: "在线 · PID {pid}",
      offline_err: "离线 ({msg})",
      hdr_sub: "127.0.0.1 · pid {pid} · v{ver} · 活跃 {active}",
      spend_sub: "24h: {cost} USD · {reqs} 次请求{saved}",
      cache_saved: " · 缓存省 {usd}",
      reqs_sub: "成功 {ok} · 错误 {err} · 均耗 {lat}ms",
      toks_sub: "输入 {inp} · 输出 {out}",
      guard_sub: "热池 {pool}/{max} · 命中 {hits}",
      updated_at: "更新于: {ts}",
      gran_hour: "按小时",
      gran_day: "按天",
      trend_cap: "{gran} · 窗口 {win} · 峰值 {peak} · 合计 {total}",
      trend_empty: "当前 {win} 窗口内暂无{metric}记录。",
      trend_metric_cost: "费用",
      trend_metric_req: "请求",
      reqs_unit: "{n} 次请求",
      budget_empty_pre: "当前未启用预算上限，可通过命令配置：",
      budget_daily: "滚动 24h 日上限",
      budget_task: "任务 · {id}",
      budget_wt: "工作树 · {id}",
      budget_prov: "厂商 (24h) · {id}",
      budget_warn_tip: "软预警阈值：{pct}%",
      budget_defaults: "生效默认策略：{parts}（动作={action}，预警={warn}%）。",
      breakers_empty: "所有上游链路健康——暂无熔断触发记录。",
      th_provider: "厂商",
      th_state: "状态",
      th_cooldown: "冷却剩余",
      th_fails: "连续失败",
      th_kind: "类型",
      th_dimension: "维度",
      th_reqs: "请求",
      th_tokens: "Tokens",
      th_cache_hit: "缓存命中",
      th_cost_usd: "费用 (USD)",
      th_avg_lat: "平均耗时",
      breakdown_cap: "按{dim}聚合 · 窗口 {win}",
      breakdown_empty: "当前 {win} 窗口内暂无请求记录。",
      recent_showing: "显示 {shown} / {total} 条最近事件",
      recent_latest: "最近 {total} 条事件",
      recent_no_match: "没有匹配 “{q}” 的请求记录。",
      recent_empty: "暂无最近请求记录。",
      th_time: "时间",
      th_task: "任务",
      th_worktree: "工作树",
      th_model: "模型",
      th_ingress: "入口协议",
      th_tok_io: "Tokens (入/出)",
      th_cost: "费用",
      th_lat: "耗时",
      th_status: "状态",
      routing_pill: "{routes} 条路由 · {custom} 项单价",
      routing_pricing_chip: "单价：{custom} 自定义 / {builtin} 内置",
      routing_empty_pre: "尚未配置场景路由，可执行：",
      th_scenario: "场景",
      th_target: "目标模型",
      th_source: "来源",
      th_custom_model: "自定义模型",
      th_in_1m: "输入/1M",
      th_cache_r: "缓存读",
      th_out_1m: "输出/1M",
      alerts_macos: "macOS 通知: {st}",
      alerts_webhook: "Webhook: {val}",
      alerts_cooldown: "冷却: {sec}s",
      on: "开",
      off: "关",
      none: "无",
      configured: "已配置",
      alerts_empty_pre: "暂无告警派发记录，可查看或测试：",
      th_severity: "级别",
      th_event: "事件",
      th_detail: "详情",
      sec_ping: "厂商连通性与延迟",
      cap_ping: "按需零 Token 探活（不随 5 秒轮询自动触发）",
      ping_idle: "待检测",
      ping_probing: "探活中...",
      ping_btn: "立即探活",
      ping_empty: "点击「立即探活」并发检测本地与云端厂商连通性和延迟，不消耗 Token。",
      ping_cap_done: "已检测 {n} 家厂商 · {ts}",
      ping_pill_ok: "{ok} 正常 · 共 {total} 家",
      ping_pill_err: "{ok} 正常 · {err} 异常",
      ping_err: "探活失败：{msg}",
      th_alias: "别名",
      th_protocol: "协议",
      th_latency: "延迟",
      sec_reliability: "厂商可靠性与延迟分布 (P50 / P95)",
      cap_reliability: "各厂商成功率、P50/P95 延迟、重试次数与错误状态码分布",
      rel_empty: "当前 {win} 窗口内暂无厂商延迟与可靠性记录。",
      rel_pill_empty: "暂无数据",
      rel_pill_ok: "{n} 家厂商 · 成功率 {pct}%",
      rel_pill_warn: "{n} 家厂商 · {err} 次错误",
      th_success: "成功率",
      th_p50: "P50",
      th_p95: "P95",
      th_retries: "重试",
      th_errors: "错误码",
    },
  };

  let currentLang = "en";
  let currentWindow = "7d";
  let currentTrendMetric = "cost";
  let currentDim = "by_provider";
  let currentKey = "provider";
  let currentLabel = "provider";
  let autoRefresh = true;
  let filterQuery = "";
  let lastData = null;
  let lastPing = null;
  let pingBusy = false;
  let timer = null;

  const $ = (id) => document.getElementById(id);

  try {
    const savedTheme = localStorage.getItem("clhub_dash_theme");
    if (savedTheme === "light" || savedTheme === "dark") {
      document.documentElement.setAttribute("data-theme", savedTheme);
    }
    const savedLang = localStorage.getItem("clhub_dash_lang");
    if (savedLang === "zh" || savedLang === "en") {
      currentLang = savedLang;
    } else if (typeof navigator !== "undefined" && String(navigator.language || "").toLowerCase().startsWith("zh")) {
      currentLang = "zh";
    }
  } catch (_) {}

  function t(key, vars) {
    const dict = I18N[currentLang] || I18N.en;
    let str = dict[key] !== undefined ? dict[key] : (I18N.en[key] !== undefined ? I18N.en[key] : key);
    if (vars) {
      for (const [k, v] of Object.entries(vars)) {
        str = str.split("{" + k + "}").join(String(v));
      }
    }
    return str;
  }

  function applyLang() {
    document.documentElement.setAttribute("lang", currentLang === "zh" ? "zh-CN" : "en");
    document.title = t("page_title");
    for (const node of document.querySelectorAll("[data-i18n]")) {
      node.textContent = t(node.getAttribute("data-i18n"));
    }
    for (const node of document.querySelectorAll("[data-i18n-placeholder]")) {
      node.setAttribute("placeholder", t(node.getAttribute("data-i18n-placeholder")));
    }
    for (const node of document.querySelectorAll("[data-i18n-title]")) {
      node.setAttribute("title", t(node.getAttribute("data-i18n-title")));
    }
    $("lang-btn").textContent = t("lang_btn");
    $("auto-btn").textContent = autoRefresh ? t("auto_live") : t("auto_paused");
    if (lastData) {
      renderAll(lastData);
    }
    if (lastPing) {
      renderPing(lastPing);
    }
  }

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
    return d.toLocaleString(currentLang === "zh" ? "zh-CN" : undefined, {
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
      pill.textContent = t("st_disabled");
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode(t("budget_empty_pre")));
      empty.appendChild(el("code", null, "clhub budget set --daily 5 --warn-pct 80"));
      body.appendChild(empty);
      return;
    }
    const scopedAll = [].concat(b.tasks || [], b.worktrees || [], b.providers || []);
    const anyExc = b.daily_exceeded || scopedAll.some((x) => x.exceeded);
    const anyWarn = b.daily_warning || scopedAll.some((x) => x.warning);
    pill.className = anyExc ? "pill danger" : (anyWarn ? "pill warn" : "pill");
    pill.textContent = anyExc ? t("st_exceeded") : (anyWarn ? t("st_warn") : t("st_active"));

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
        const tick = el("div", { class: "warn-tick", title: t("budget_warn_tip", { pct: warnPct }) });
        tick.style.left = warnPct + "%";
        track.appendChild(tick);
      }
      row.appendChild(track);
      const meta = el("div", { class: "budget-meta" });
      meta.appendChild(el("span", null, `action=${action}${warnPct > 0 ? " · warn@" + warnPct + "%" : ""}`));
      const st = exceeded ? t("st_exceeded") : (warning ? t("st_warn") : t("st_ok"));
      const stCls = exceeded ? "pill danger" : (warning ? "pill warn" : "pill");
      meta.appendChild(el("span", { class: stCls }, st));
      row.appendChild(meta);
      body.appendChild(row);
    };

    if (b.daily_usd !== null && b.daily_usd !== undefined) {
      const spent24 = Number(b.daily_spent_24h_usd || b.daily_spend_usd || 0);
      const pct = b.daily_usd > 0 ? (spent24 / Number(b.daily_usd)) * 100 : 100;
      addBar(t("budget_daily"), spent24, b.daily_usd, pct, !!b.daily_exceeded, !!b.daily_warning, b.action || "downgrade");
    }
    for (const item of b.tasks || []) {
      const sp = Number(item.spent_usd || item.spend_usd || 0);
      const pct = item.limit_usd > 0 ? (sp / Number(item.limit_usd)) * 100 : 100;
      addBar(t("budget_task", { id: item.task_id }), sp, item.limit_usd, pct, !!item.exceeded, !!item.warning, item.action || b.action || "downgrade");
    }
    for (const w of b.worktrees || []) {
      const sp = Number(w.spent_usd || 0);
      const pct = w.limit_usd > 0 ? (sp / Number(w.limit_usd)) * 100 : 100;
      addBar(t("budget_wt", { id: w.worktree }), sp, w.limit_usd, pct, !!w.exceeded, !!w.warning, w.action || b.action || "downgrade");
    }
    for (const p of b.providers || []) {
      const sp = Number(p.spent_usd || 0);
      const pct = p.limit_usd > 0 ? (sp / Number(p.limit_usd)) * 100 : 100;
      addBar(t("budget_prov", { id: p.provider }), sp, p.limit_usd, pct, !!p.exceeded, !!p.warning, p.action || b.action || "downgrade");
    }
    if (!body.children.length) {
      const parts = [];
      if (b.default_task_usd !== null && b.default_task_usd !== undefined) parts.push(`default task $${Number(b.default_task_usd).toFixed(2)}`);
      if (b.default_worktree_usd !== null && b.default_worktree_usd !== undefined) parts.push(`default worktree $${Number(b.default_worktree_usd).toFixed(2)}`);
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode(t("budget_defaults", { parts: parts.join(" · ") || t("configured"), action: b.action, warn: warnPct })));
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
      pill.textContent = t("st_open", { n: openCount });
    } else if (halfOpen.length > 0) {
      pill.className = "pill warn";
      pill.textContent = t("st_half_open", { n: halfOpen.length });
    } else {
      pill.className = "pill";
      pill.textContent = t("st_all_closed");
    }
    const provs = (br && br.providers) || {};
    const keys = Object.keys(provs);
    if (!keys.length) {
      body.appendChild(el("div", { class: "empty" }, t("breakers_empty")));
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const [k, cls] of [["th_provider", ""], ["th_state", ""], ["th_cooldown", ""], ["th_fails", "num"], ["th_kind", ""]]) {
      hr.appendChild(el("th", cls ? { class: cls } : null, t(k)));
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
    $("breakdown-caption").textContent = t("breakdown_cap", { dim: t("dim_" + currentLabel), win: currentWindow });
    const container = $("breakdown-body");
    clearNode(container);
    const rows = ledger[currentDim] || [];
    if (!rows.length) {
      container.appendChild(el("div", { class: "empty" }, t("breakdown_empty", { win: currentWindow })));
      return;
    }
    const maxCost = Math.max(0.000001, ...rows.map((r) => Number(r.cost_usd || 0)));
    const maxReq = Math.max(1, ...rows.map((r) => Number(r.requests || 0)));
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    hr.appendChild(el("th", null, t("th_dimension")));
    hr.appendChild(el("th", { class: "num" }, t("th_reqs")));
    hr.appendChild(el("th", { class: "num" }, t("th_tokens")));
    hr.appendChild(el("th", { class: "num" }, t("th_cache_hit")));
    hr.appendChild(el("th", { class: "num" }, t("th_cost_usd")));
    hr.appendChild(el("th", { class: "num" }, t("th_avg_lat")));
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
      ? t("recent_showing", { shown: filtered.length, total: allRows.length })
      : t("recent_latest", { total: allRows.length });
    if (!filtered.length) {
      container.appendChild(el("div", { class: "empty" }, q ? t("recent_no_match", { q: filterQuery }) : t("recent_empty")));
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const [labelKey, cls] of [
      ["th_time", ""], ["th_task", ""], ["th_worktree", ""], ["th_provider", ""],
      ["th_model", ""], ["th_ingress", ""], ["th_tok_io", "num"],
      ["th_cost", "num"], ["th_lat", "num"], ["th_status", ""]
    ]) {
      hr.appendChild(el("th", cls ? { class: cls } : null, t(labelKey)));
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
      pill.textContent = t("routing_pill", { routes: activeRoutes.length, custom: customCount });
    } else {
      pill.className = "pill muted";
      pill.textContent = t("st_default");
    }

    const addChip = (txt) => {
      const c = el("span", { class: "chip" });
      c.appendChild(el("span", { class: "chip-dot" }));
      c.appendChild(document.createTextNode(txt));
      chips.appendChild(c);
    };
    addChip(`longContext >= ${fmtTokens((rt && rt.longContextThreshold) || 60000)}`);
    addChip(t("routing_pricing_chip", { custom: customCount, builtin: (pr && pr.builtin_count) || 0 }));

    if (!activeRoutes.length) {
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode(t("routing_empty_pre")));
      empty.appendChild(el("code", null, "clhub route set background deepseek,deepseek-chat"));
      rBody.appendChild(empty);
    } else {
      const tbl = el("table");
      const thead = el("thead");
      const hr = el("tr");
      for (const h of ["th_scenario", "th_target", "th_source"]) hr.appendChild(el("th", null, t(h)));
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
      for (const [h, cls] of [["th_custom_model", ""], ["th_in_1m", "num"], ["th_cache_r", "num"], ["th_out_1m", "num"]]) {
        hr.appendChild(el("th", cls ? { class: cls } : null, t(h)));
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
    pill.textContent = enabled ? t("st_active") : t("st_disabled");

    const addChip = (txt) => {
      const c = el("span", { class: "chip" });
      c.appendChild(el("span", { class: "chip-dot" }));
      c.appendChild(document.createTextNode(txt));
      chips.appendChild(c);
    };
    addChip(t("alerts_macos", { st: (al && al.macos_notify) ? t("on") : t("off") }));
    addChip(t("alerts_webhook", { val: (al && al.webhook_configured) ? (al.webhook_preview || t("configured")) : t("none") }));
    if (al && al.cooldown_seconds) addChip(t("alerts_cooldown", { sec: al.cooldown_seconds }));

    const recent = (al && al.recent) || [];
    if (!recent.length) {
      const empty = el("div", { class: "empty" });
      empty.appendChild(document.createTextNode(t("alerts_empty_pre")));
      empty.appendChild(el("code", null, "clhub alert status"));
      body.appendChild(empty);
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of ["th_time", "th_severity", "th_event", "th_detail"]) hr.appendChild(el("th", null, t(h)));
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

    $("hdr-sub").textContent = t("hdr_sub", { pid: b.pid || "-", ver: b.version || "3.0", active: b.active_requests || 0 });
    $("live-pill").className = "pill";
    $("live-txt").textContent = t("live_pid", { pid: b.pid || "-" });

    $("kpi-spend").textContent = fmtUsd(tot.cost_usd);
    const savedUsd = Number(tot.cache_savings_usd || 0);
    const savedTxt = savedUsd > 0 ? t("cache_saved", { usd: fmtUsd(savedUsd) }) : "";
    $("kpi-spend-sub").textContent = t("spend_sub", { cost: fmtUsd(l24.cost_usd), reqs: l24.requests || 0, saved: savedTxt });

    $("kpi-reqs").textContent = String(tot.requests || 0);
    $("kpi-reqs-sub").textContent = t("reqs_sub", { ok: tot.ok_requests || 0, err: tot.error_requests || 0, lat: tot.avg_latency_ms || 0 });

    $("kpi-toks").textContent = fmtTokens(tot.total_tokens);
    $("kpi-toks-sub").textContent = t("toks_sub", { inp: fmtTokens(tot.input_tokens), out: fmtTokens(tot.output_tokens) });
    setRing("ring-cache", "ring-cache-txt", Number(tot.cache_hit_rate || 0));

    const budScoped = [].concat(bud.tasks || [], bud.worktrees || [], bud.providers || []);
    const guardState = !bud.active ? t("st_off") : (bud.daily_exceeded || budScoped.some((x) => x.exceeded) ? t("st_exceeded") : (bud.daily_warning || budScoped.some((x) => x.warning) ? t("st_warn") : t("st_active")));
    $("kpi-guard").textContent = guardState;
    $("kpi-guard-sub").textContent = t("guard_sub", { pool: wp.pool_size || 0, max: wp.max_size || 6, hits: wp.hits || 0 });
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
    renderReliability(data.reliability);
    renderBreakdown(data);
    renderRecent((data.ledger && data.ledger.recent) || []);

    $("exp-csv").href = `/dashboard/api/export?format=csv&window=${encodeURIComponent(currentWindow)}`;
    $("exp-json").href = `/dashboard/api/export?format=json&window=${encodeURIComponent(currentWindow)}`;
    $("updated-at").textContent = t("updated_at", { ts: data.generated_at || "-" });
  }

  async function fetchOverview() {
    try {
      const resp = await fetch(`/dashboard/api/overview?window=${encodeURIComponent(currentWindow)}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      renderAll(data);
    } catch (err) {
      $("live-pill").className = "pill danger";
      $("live-txt").textContent = t("offline_err", { msg: err.message });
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
    $("auto-btn").textContent = autoRefresh ? t("auto_live") : t("auto_paused");
    $("auto-btn").classList.toggle("active", autoRefresh);
    schedule();
  });
  $("lang-btn").addEventListener("click", () => {
    currentLang = currentLang === "zh" ? "en" : "zh";
    try { localStorage.setItem("clhub_dash_lang", currentLang); } catch (_) {}
    applyLang();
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
    const gran = (trend && trend.granularity === "hour") ? t("gran_hour") : t("gran_day");
    const peakVal = isCost ? Number((trend && trend.max_cost_usd) || 0) : Number((trend && trend.max_requests) || 0);
    const totVal = isCost ? Number((trend && trend.total_cost_usd) || 0) : Number((trend && trend.total_requests) || 0);
    const peakStr = isCost ? fmtUsd(peakVal) : t("reqs_unit", { n: peakVal });
    const totStr = isCost ? `${fmtUsd(totVal)} USD` : t("reqs_unit", { n: totVal });
    $("trend-caption").textContent = t("trend_cap", { gran, win: currentWindow, peak: peakStr, total: totStr });

    if (!pts.length || peakVal <= 0) {
      container.appendChild(el("div", { class: "empty" }, t("trend_empty", { metric: isCost ? t("trend_metric_cost") : t("trend_metric_req"), win: currentWindow })));
      return;
    }

    const W = 920, H = 186;
    const padL = 58, padR = 16, padT = 14, padB = 28;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxY = peakVal * 1.12;
    const strokeColor = isCost ? "var(--accent)" : "var(--ok)";
    const gradId = isCost ? "trendGradCost" : "trendGradReq";

    const svg = svgEl("svg", { class: "trend-svg", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": t("sec_trend") });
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
      dot.appendChild(svgEl("title", null, `${c.p.bucket}: ${fmtUsd(c.p.cost_usd)} · ${t("reqs_unit", { n: c.p.requests })} · ${fmtTokens(c.p.tokens)} tok`));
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
  function renderReliability(rows) {
    const body = $("rel-body");
    const pill = $("rel-pill");
    clearNode(body);
    const list = Array.isArray(rows) ? rows : [];
    if (!list.length) {
      pill.className = "pill muted";
      pill.textContent = t("rel_pill_empty");
      body.appendChild(el("div", { class: "empty" }, t("rel_empty", { win: currentWindow })));
      return;
    }
    const totReq = list.reduce((acc, r) => acc + Number(r.requests || 0), 0);
    const totOk = list.reduce((acc, r) => acc + Number(r.ok_requests || 0), 0);
    const totErr = list.reduce((acc, r) => acc + Number(r.error_requests || 0), 0);
    const pct = totReq > 0 ? ((totOk / totReq) * 100).toFixed(1) : "100.0";
    if (totErr > 0) {
      pill.className = "pill warn";
      pill.textContent = t("rel_pill_warn", { n: list.length, err: totErr });
    } else {
      pill.className = "pill";
      pill.textContent = t("rel_pill_ok", { n: list.length, pct });
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const [k, cls] of [
      ["th_provider", ""], ["th_reqs", "num"], ["th_success", "num"],
      ["th_p50", "num"], ["th_p95", "num"], ["th_avg_lat", "num"],
      ["th_retries", "num"], ["th_errors", ""]
    ]) {
      hr.appendChild(el("th", cls ? { class: cls } : null, t(k)));
    }
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const r of list) {
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, r.provider || "-"));
      tr.appendChild(el("td", { class: "num" }, r.requests || 0));
      const sr = Number(r.success_rate || 0) * 100;
      const srTd = el("td", { class: "num" });
      const srCls = sr >= 99 ? "pill" : (sr >= 90 ? "pill warn" : "pill danger");
      srTd.appendChild(el("span", { class: srCls }, sr.toFixed(1) + "%"));
      tr.appendChild(srTd);
      tr.appendChild(el("td", { class: "num" }, `${r.p50_latency_ms || 0}ms`));
      tr.appendChild(el("td", { class: "num" }, `${r.p95_latency_ms || 0}ms`));
      tr.appendChild(el("td", { class: "num" }, `${r.avg_latency_ms || 0}ms`));
      tr.appendChild(el("td", { class: "num" }, r.total_retries || 0));
      const errs = r.error_statuses || {};
      const errEntries = Object.entries(errs).map(([k, v]) => `${k}:${v}`);
      tr.appendChild(el("td", { class: "mono" }, errEntries.length ? errEntries.join(", ") : "-"));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    body.appendChild(tbl);
  }

  function renderPing(data) {
    lastPing = data;
    const pill = $("ping-pill");
    const body = $("ping-body");
    const cap = $("ping-caption");
    clearNode(body);
    const rows = (data && data.results) || [];
    const counts = (data && data.counts) || {};
    const okCount = Number(counts.OK || 0);
    const errCount = Number(counts.AUTH_ERROR || 0) + Number(counts.UNREACHABLE || 0) + Number(counts.ERROR || 0);
    cap.textContent = t("ping_cap_done", { n: rows.length, ts: (data && data.checked_at) || "-" });
    if (errCount > 0) {
      pill.className = "pill danger";
      pill.textContent = t("ping_pill_err", { ok: okCount, err: errCount });
    } else {
      pill.className = "pill";
      pill.textContent = t("ping_pill_ok", { ok: okCount, total: rows.length });
    }
    if (!rows.length) {
      body.appendChild(el("div", { class: "empty" }, t("ping_empty")));
      return;
    }
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const [k, cls] of [["th_provider", ""], ["th_alias", ""], ["th_protocol", ""], ["th_status", ""], ["th_latency", "num"], ["th_detail", ""]]) {
      hr.appendChild(el("th", cls ? { class: cls } : null, t(k)));
    }
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      tr.appendChild(el("td", { class: "mono" }, r.id || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.alias || "-"));
      tr.appendChild(el("td", { class: "mono" }, r.protocol || "-"));
      const st = String(r.status || "ERROR");
      const stCls = st === "OK" ? "pill" : (st === "UNCONFIGURED" ? "pill muted" : (st === "RATE_LIMITED" ? "pill warn" : "pill danger"));
      const stTd = el("td");
      stTd.appendChild(el("span", { class: stCls }, st));
      tr.appendChild(stTd);
      tr.appendChild(el("td", { class: "num" }, r.latency_ms !== null && r.latency_ms !== undefined ? `${r.latency_ms}ms` : "-"));
      tr.appendChild(el("td", { class: "cell-trunc", title: r.detail || "-" }, r.detail || "-"));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    body.appendChild(tbl);
  }

  async function runPingProbe() {
    if (pingBusy) return;
    pingBusy = true;
    const btn = $("ping-btn");
    const pill = $("ping-pill");
    btn.disabled = true;
    pill.className = "pill warn";
    pill.textContent = t("ping_probing");
    try {
      const resp = await fetch("/dashboard/api/ping?timeout=4", { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      renderPing(data);
    } catch (err) {
      pill.className = "pill danger";
      pill.textContent = t("ping_err", { msg: err.message });
    } finally {
      pingBusy = false;
      btn.disabled = false;
    }
  }

  $("ping-btn").addEventListener("click", runPingProbe);
  $("recent-filter").addEventListener("input", (e) => {
    filterQuery = e.target.value || "";
    if (lastData) renderRecent((lastData.ledger && lastData.ledger.recent) || []);
  });

  applyLang();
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
