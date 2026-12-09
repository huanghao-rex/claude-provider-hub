#!/usr/bin/env python3
"""Minimal read-only local sidecar server for rex-quota embedded HUD mode.

Serves loopback-only read-only endpoints (/health, /v1/hud/snapshot, /v1/hud/events)
using Python 3.8+ standard library only. Strictly read-only: never proxies LLM
requests, never modifies provider configs or credentials, and never touches host
~/.claude.json.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
from socketserver import ThreadingMixIn
import sys
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.parse

from clhub_bridge.ledger import UsageLedger

SCHEMA_VERSION = 2
SIDECAR_MODE = "readonly_sidecar"
CAPABILITIES: List[str] = ["quota_probes", "burn_rate", "ledger_readonly"]
ROOT_DIR = Path(__file__).resolve().parent


def read_sidecar_version(root_dir: Path = ROOT_DIR) -> str:
    ver_file = root_dir / "VERSION"
    try:
        val = ver_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    except OSError:
        pass
    return "0.0.0"


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _collect_agy_provider(state_dir: Path) -> Dict[str, Any]:
    snap_path = Path(
        os.environ.get("CLHUB_AGY_SNAPSHOT_FILE") or str(state_dir / "usage-snapshot.json")
    )
    snap = _read_json_file(snap_path)
    if not snap or not isinstance(snap.get("accounts"), dict):
        return {
            "id": "agy",
            "name": "Antigravity",
            "status": "NOT_CONNECTED",
            "source": "sidecar:agy-snapshot",
            "observed_at": None,
            "primary_window_id": None,
            "balance": None,
            "currency": None,
            "spend_rate_per_day": None,
            "refresh_issue": None,
            "windows": [],
            "agy": {
                "active_account": None,
                "configured_model": None,
                "accounts": [],
                "rotation": None,
            },
        }

    preferred = str(snap.get("preferred") or "default")
    pref_file = Path(
        os.environ.get("CLHUB_AGY_PREFERRED_FILE") or str(state_dir / "preferred_account")
    )
    try:
        if pref_file.is_file():
            file_pref = pref_file.read_text(encoding="utf-8").strip()
            if file_pref and file_pref in snap["accounts"]:
                preferred = file_pref
    except OSError:
        pass
    accounts_out: List[Dict[str, Any]] = []
    active_windows: List[Dict[str, Any]] = []
    active_observed: Optional[float] = None
    active_status = "NOT_CONNECTED"

    for aid, raw in sorted(snap["accounts"].items()):
        if not isinstance(raw, dict):
            continue
        raw_buckets = raw.get("buckets") or {}
        windows: List[Dict[str, Any]] = []
        if isinstance(raw_buckets, dict):
            for bid, b in sorted(raw_buckets.items()):
                if not isinstance(b, dict):
                    continue
                rem_frac = b.get("remaining_fraction")
                rem_pct = round(float(rem_frac) * 100.0, 2) if isinstance(rem_frac, (int, float)) else None
                raw_period = str(b.get("window") or "")
                win_min = 300 if "5h" in bid or "5h" in raw_period else (10080 if "week" in bid or "week" in raw_period else None)
                grp = str(b.get("group") or "")
                label = f"{grp} · {raw_period}" if grp and raw_period else (grp or bid)
                windows.append(
                    {
                        "id": str(bid),
                        "bucket_id": str(bid),
                        "group_name": grp,
                        "label": label,
                        "remaining_percent": rem_pct,
                        "window_minutes": win_min,
                        "resets_at": b.get("reset_epoch"),
                        "disabled": bool(b.get("disabled", False)),
                        "raw_period": raw_period,
                    }
                )
        raw_status = str(raw.get("status") or "unavailable").lower()
        norm_status = "LIVE" if raw_status == "ok" and windows else ("ERROR" if raw_status == "error" else "NOT_CONNECTED")
        is_active = aid == preferred
        acct_entry = {
            "id": str(aid),
            "status": norm_status,
            "is_active": is_active,
            "disabled": bool(raw.get("disabled", False)),
            "note": str(raw.get("note") or ""),
            "cooling_models": raw.get("cooldowns") if isinstance(raw.get("cooldowns"), dict) else {},
            "windows": windows,
        }
        accounts_out.append(acct_entry)
        if is_active:
            active_windows = windows
            active_status = norm_status
            fetched = raw.get("fetched_at")
            if isinstance(fetched, (int, float)):
                active_observed = float(fetched)

    return {
        "id": "agy",
        "name": "Antigravity",
        "status": active_status,
        "source": f"sidecar:{snap.get('source', 'agy-snapshot')}",
        "observed_at": active_observed,
        "primary_window_id": None,
        "balance": None,
        "currency": None,
        "spend_rate_per_day": None,
        "refresh_issue": None,
        "windows": active_windows,
        "agy": {
            "active_account": preferred,
            "configured_model": None,
            "accounts": accounts_out,
            "rotation": None,
        },
    }


def _collect_ledger_and_burn(ledger_path: Path) -> Dict[str, Any]:
    empty_burn = {
        "active_rate_per_hour": 0.0,
        "rate_15m_per_hour": 0.0,
        "rate_60m_per_hour": 0.0,
        "status": "idle",
        "overall_cache_hit_percent": None,
        "total_requests_24h": 0,
        "top_projects_24h": [],
        "spike": None,
    }
    if not ledger_path.is_file():
        return empty_burn
    try:
        ledger = UsageLedger(db_path=str(ledger_path))
        summary_24h = ledger.summary(since_seconds=86400.0, top_n=3)
        totals = summary_24h.get("totals") or {}
        reqs_24h = int(totals.get("requests") or 0)
        hit_rate = totals.get("cache_hit_rate")
        hit_pct = round(float(hit_rate) * 100.0, 1) if reqs_24h > 0 and isinstance(hit_rate, (int, float)) else None

        sum_15m = ledger.summary(since_seconds=900.0, top_n=1).get("totals") or {}
        sum_60m = ledger.summary(since_seconds=3600.0, top_n=1).get("totals") or {}
        u15 = float(sum_15m.get("total_tokens") or 0)
        u60 = float(sum_60m.get("total_tokens") or 0)
        r15 = u15 * 4.0
        r60 = u60
        active_rate = round(0.6 * r15 + 0.4 * r60, 2)

        top_projects = []
        for row in summary_24h.get("by_worktree") or []:
            wt = str(row.get("worktree") or "")
            if not wt or wt == "(none)":
                continue
            top_projects.append(
                {
                    "project": wt,
                    "cli": "clhub",
                    "weighted_units": float(row.get("total_tokens") or 0),
                    "request_count": int(row.get("requests") or 0),
                }
            )

        return {
            "active_rate_per_hour": active_rate,
            "rate_15m_per_hour": round(r15, 2),
            "rate_60m_per_hour": round(r60, 2),
            "status": "safe" if u15 > 0 else "idle",
            "overall_cache_hit_percent": hit_pct,
            "total_requests_24h": reqs_24h,
            "top_projects_24h": top_projects,
            "spike": None,
        }
    except Exception:
        return empty_burn


def collect_hud_snapshot(
    *,
    version: Optional[str] = None,
    state_dir: Optional[Path] = None,
    ledger_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Assemble a read-only, secret-free schema v2 HUD snapshot."""
    ver = version or read_sidecar_version()
    base_state = state_dir or Path(os.path.expanduser("~/.claude-agy"))
    db_path = ledger_path or Path(os.environ.get("CLHUB_LEDGER_DB") or str(base_state / "ledger.sqlite3"))

    agy_provider = _collect_agy_provider(base_state)
    burn_rate = _collect_ledger_and_burn(db_path)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": time.time(),
        "kernel": {
            "mode": SIDECAR_MODE,
            "pid": os.getpid(),
            "version": ver,
            "active_requests": 0,
            "warm_pool_hit_rate": 0.0,
            "capabilities": list(CAPABILITIES),
        },
        "providers": [agy_provider],
        "burn_rate": burn_rate,
        "budget": {
            "active": False,
            "daily_usd": None,
            "daily_spent_24h_usd": 0.0,
            "daily_warning": False,
            "daily_exceeded": False,
            "action": "downgrade",
            "warn_pct": 80,
            "hot_scopes": [],
        },
        "breakers": {
            "open_count": 0,
            "open_providers": [],
            "providers": {},
        },
    }


class SidecarHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        version: str,
        token: str,
        state_dir: Optional[Path] = None,
        ledger_path: Optional[Path] = None,
    ) -> None:
        self.sidecar_version = version
        self.sidecar_token = token
        self.state_dir = state_dir
        self.ledger_path = ledger_path
        self.stop_event = threading.Event()
        super().__init__(server_address, handler_cls)


class SidecarRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout clean for the initial JSON handshake line.
        return

    def _check_loopback_security(self) -> bool:
        host = self.headers.get("Host", "")
        host_name = host.split(":")[0].strip().lower()
        if host_name not in ("127.0.0.1", "localhost"):
            self._send_json(403, {"error": "forbidden_host", "message": "Loopback access only."})
            return False
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if origin:
            m = re.match(r"^https?://([^/:]+)", origin)
            if m and m.group(1).lower() not in ("127.0.0.1", "localhost"):
                self._send_json(403, {"error": "forbidden_origin", "message": "Cross-origin access denied."})
                return False
        return True

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if not self._check_loopback_security():
            return
        parsed = urllib.parse.urlsplit(self.path)
        clean_path = parsed.path
        srv: SidecarHTTPServer = self.server  # type: ignore[assignment]

        if clean_path in ("/health", "/v1/health"):
            self._send_json(
                200,
                {
                    "status": "clhub_sidecar",
                    "mode": SIDECAR_MODE,
                    "version": srv.sidecar_version,
                    "schema_version": SCHEMA_VERSION,
                    "pid": os.getpid(),
                    "capabilities": list(CAPABILITIES),
                },
            )
            return

        if clean_path == "/v1/hud/snapshot":
            snap = collect_hud_snapshot(
                version=srv.sidecar_version,
                state_dir=srv.state_dir,
                ledger_path=srv.ledger_path,
            )
            self._send_json(200, snap)
            return

        if clean_path == "/v1/hud/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                snap = collect_hud_snapshot(
                    version=srv.sidecar_version,
                    state_dir=srv.state_dir,
                    ledger_path=srv.ledger_path,
                )
                first = f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8")
                self.wfile.write(first)
                self.wfile.flush()
                while not srv.stop_event.wait(25.0):
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            return

        self._send_json(404, {"error": "not_found", "message": f"Unknown path: {clean_path}"})

    def _reject_write(self) -> None:
        if not self._check_loopback_security():
            return
        self._send_json(
            405,
            {
                "error": "readonly_sidecar",
                "message": "Embedded sidecar is strictly read-only. Start full clhub bridge for control mutations.",
            },
        )

    def do_POST(self) -> None:
        self._reject_write()

    def do_PUT(self) -> None:
        self._reject_write()

    def do_DELETE(self) -> None:
        self._reject_write()


def _start_parent_watchdog(parent_pid: int, stop_event: threading.Event, server: HTTPServer) -> None:
    def _watch() -> None:
        while not stop_event.wait(2.0):
            try:
                os.kill(parent_pid, 0)
            except OSError:
                stop_event.set()
                try:
                    server.shutdown()
                except Exception:
                    pass
                os._exit(0)

    t = threading.Thread(target=_watch, name="parent-watchdog", daemon=True)
    t.start()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sidecar_server.py",
        description="Read-only local HUD sidecar server for rex-quota.",
    )
    parser.add_argument("--port", type=int, default=0, help="Loopback port to bind (default: 0 for ephemeral)")
    parser.add_argument("--parent-pid", type=int, default=0, help="Exit automatically if this parent PID disappears")
    parser.add_argument("--state-dir", type=Path, default=None, help="Override AGY state directory (read-only)")
    parser.add_argument("--ledger-db", type=Path, default=None, help="Override SQLite ledger path (read-only)")
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Validate imports, version, and snapshot assembly without binding a socket",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    version = read_sidecar_version()

    if args.self_check:
        snap = collect_hud_snapshot(
            version=version,
            state_dir=args.state_dir,
            ledger_path=args.ledger_db,
        )
        out = {
            "status": "ok",
            "mode": SIDECAR_MODE,
            "version": version,
            "schema_version": snap["schema_version"],
            "capabilities": list(CAPABILITIES),
            "provider_count": len(snap["providers"]),
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0

    token = secrets.token_hex(16)
    server = SidecarHTTPServer(
        ("127.0.0.1", int(args.port)),
        SidecarRequestHandler,
        version=version,
        token=token,
        state_dir=args.state_dir,
        ledger_path=args.ledger_db,
    )
    bound_port = int(server.server_address[1])

    def _handle_signal(signum: int, _frame: Any) -> None:
        server.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.parent_pid and args.parent_pid > 1:
        _start_parent_watchdog(int(args.parent_pid), server.stop_event, server)

    handshake = {
        "status": "ready",
        "mode": SIDECAR_MODE,
        "port": bound_port,
        "token": token,
        "pid": os.getpid(),
        "version": version,
        "schema_version": SCHEMA_VERSION,
        "capabilities": list(CAPABILITIES),
    }
    sys.stdout.write(json.dumps(handshake, ensure_ascii=False) + "\n")
    sys.stdout.flush()

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
