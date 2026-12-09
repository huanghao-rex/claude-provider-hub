"""Proactive local alerting for clhub (`clhub alert`).

Dispatches cooldown-deduplicated notifications on budget guardrails
(`budget_warn`, `budget_block`, `budget_downgrade`) and circuit-breaker trips
(`breaker_open`) via macOS Notification Center (`osascript`) and/or a local or
HTTPS webhook (including Feishu/Lark bot payloads).

Security & privacy invariants:
- Config stored in ~/.config/clhub/alerts.json (mode 0600).
- Cooldown/history state stored in ~/.claude-agy/alert_state.json (mode 0600).
- Webhook URLs must be HTTPS or loopback HTTP (127.0.0.1 / localhost).
- Payloads contain strictly structured operational metadata; never secrets or prompts.
- Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

DEFAULT_ALERTS_FILE = os.path.expanduser("~/.config/clhub/alerts.json")
DEFAULT_ALERT_STATE_FILE = os.path.expanduser("~/.claude-agy/alert_state.json")

SUPPORTED_EVENTS: Tuple[str, ...] = (
    "budget_warn",
    "budget_block",
    "budget_downgrade",
    "breaker_open",
)
MAX_HISTORY_ENTRIES = 50


def default_alert_config() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "enabled": False,
        "cooldown_seconds": 300,
        "macos_notify": False,
        "webhook_url": "",
        "webhook_timeout_seconds": 3.0,
        "events": list(SUPPORTED_EVENTS),
    }


def alerts_config_path(config_path: Optional[str] = None) -> str:
    return os.path.abspath(
        os.path.expanduser(config_path or os.environ.get("CLHUB_ALERTS_FILE") or DEFAULT_ALERTS_FILE)
    )


def alert_state_path(state_path: Optional[str] = None) -> str:
    return os.path.abspath(
        os.path.expanduser(state_path or os.environ.get("CLHUB_ALERT_STATE_FILE") or DEFAULT_ALERT_STATE_FILE)
    )


def validate_webhook_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return cleaned
    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return cleaned
    raise ValueError(
        "Webhook URL must use https:// or loopback http://127.0.0.1 / http://localhost"
    )


def _normalize_events(events: Optional[Iterable[str]]) -> List[str]:
    if events is None:
        return list(SUPPORTED_EVENTS)
    out: List[str] = []
    for raw in events:
        ev = str(raw or "").strip().lower()
        if ev in SUPPORTED_EVENTS and ev not in out:
            out.append(ev)
    return out or list(SUPPORTED_EVENTS)


def load_alert_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = alerts_config_path(config_path)
    cfg = default_alert_config()
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return cfg
        cfg["enabled"] = bool(raw.get("enabled", False))
        try:
            cfg["cooldown_seconds"] = max(0, int(raw.get("cooldown_seconds", 300)))
        except (TypeError, ValueError):
            cfg["cooldown_seconds"] = 300
        cfg["macos_notify"] = bool(raw.get("macos_notify", False))
        try:
            cfg["webhook_url"] = validate_webhook_url(str(raw.get("webhook_url") or ""))
        except ValueError:
            cfg["webhook_url"] = ""
        try:
            cfg["webhook_timeout_seconds"] = max(0.5, min(15.0, float(raw.get("webhook_timeout_seconds", 3.0))))
        except (TypeError, ValueError):
            cfg["webhook_timeout_seconds"] = 3.0
        if isinstance(raw.get("events"), list):
            cfg["events"] = _normalize_events(raw.get("events"))
    except Exception:
        pass
    return cfg


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".alerts-", dir=parent or ".")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def save_alert_config(cfg: Dict[str, Any], config_path: Optional[str] = None) -> str:
    path = alerts_config_path(config_path)
    clean = default_alert_config()
    clean["enabled"] = bool(cfg.get("enabled", False))
    clean["cooldown_seconds"] = max(0, int(cfg.get("cooldown_seconds", 300)))
    clean["macos_notify"] = bool(cfg.get("macos_notify", False))
    clean["webhook_url"] = validate_webhook_url(str(cfg.get("webhook_url") or ""))
    clean["webhook_timeout_seconds"] = max(0.5, min(15.0, float(cfg.get("webhook_timeout_seconds", 3.0))))
    clean["events"] = _normalize_events(cfg.get("events"))
    _atomic_write_json(path, clean)
    return path


def _with_state_lock(state_path: str, fn: Callable[[Dict[str, Any]], Any]) -> Any:
    parent = os.path.dirname(state_path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    lock_path = state_path + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc: Dict[str, Any] = {"version": 1, "last_sent": {}, "history": []}
            if os.path.isfile(state_path):
                try:
                    with open(state_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        if isinstance(loaded.get("last_sent"), dict):
                            doc["last_sent"] = dict(loaded["last_sent"])
                        if isinstance(loaded.get("history"), list):
                            doc["history"] = list(loaded["history"])
                except Exception:
                    pass
            res, dirty = fn(doc)
            if dirty:
                _atomic_write_json(state_path, doc)
            return res
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def read_alert_history(limit: int = 20, state_path: Optional[str] = None) -> List[Dict[str, Any]]:
    path = alert_state_path(state_path)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        hist = doc.get("history") if isinstance(doc, dict) else []
        if not isinstance(hist, list):
            return []
        return list(reversed(hist))[: max(1, int(limit))]
    except Exception:
        return []


def _mask_webhook_url(url: str) -> str:
    if not url:
        return "(none)"
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or ""
    if len(path) > 16:
        path = path[:10] + "..." + path[-4:]
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _build_webhook_payload(webhook_url: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    summary_text = f"[{alert['severity'].upper()}] {alert['title']}: {alert['message']}"
    parsed = urllib.parse.urlsplit(webhook_url)
    host = (parsed.hostname or "").lower()
    if host.endswith("feishu.cn") or host.endswith("larksuite.com"):
        return {
            "msg_type": "text",
            "content": {"text": summary_text},
        }
    return {
        "source": "clhub",
        "text": summary_text,
        "alert": alert,
    }


def _send_macos_notification(title: str, message: str) -> Tuple[bool, str]:
    if platform.system() != "Darwin" or not shutil.which("osascript"):
        return False, "osascript unavailable"
    safe_title = json.dumps(str(title)[:120], ensure_ascii=False)
    safe_msg = json.dumps(str(message)[:240], ensure_ascii=False)
    script = f"display notification {safe_msg} with title {safe_title}"
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0:
            return True, "ok"
        return False, (res.stderr or res.stdout or f"rc={res.returncode}").strip()[:160]
    except Exception as exc:
        return False, str(exc)[:160]


def _send_webhook(webhook_url: str, alert: Dict[str, Any], timeout: float = 3.0) -> Tuple[bool, str]:
    payload = _build_webhook_payload(webhook_url, alert)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=raw,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "clhub-alerts/1.0",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            return (200 <= int(code) < 300), f"HTTP {code}"
    except Exception as exc:
        return False, str(exc)[:160]


def emit_alert(
    event: str,
    title: str,
    message: str,
    *,
    severity: str = "warning",
    provider: str = "",
    task_id: str = "",
    worktree: str = "",
    scope: str = "",
    dedupe_key: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    force: bool = False,
    dry_run: bool = False,
    sync: bool = False,
    now: Optional[float] = None,
    config_path: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate cooldown and dispatch an operational alert (non-blocking by default)."""
    ev = str(event or "").strip().lower()
    cfg = load_alert_config(config_path)
    ts = time.time() if now is None else float(now)
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

    alert_obj: Dict[str, Any] = {
        "event": ev,
        "severity": severity,
        "title": str(title),
        "message": str(message),
        "provider": str(provider or ""),
        "task_id": str(task_id or ""),
        "worktree": str(worktree or ""),
        "scope": str(scope or ""),
        "ts": ts,
        "ts_iso": ts_iso,
    }
    if meta:
        alert_obj["meta"] = dict(meta)

    if not force:
        if not cfg.get("enabled"):
            return {"dispatched": False, "reason": "disabled", "alert": alert_obj}
        if ev not in (cfg.get("events") or ()):
            return {"dispatched": False, "reason": "event_filtered", "alert": alert_obj}

    channels: List[str] = []
    if cfg.get("macos_notify"):
        channels.append("macos")
    if cfg.get("webhook_url"):
        channels.append("webhook")
    if not channels and not dry_run:
        return {"dispatched": False, "reason": "no_channels", "alert": alert_obj}

    key = dedupe_key or f"{ev}:{provider}:{scope}:{task_id or worktree or 'global'}"
    cooldown = int(cfg.get("cooldown_seconds", 300))
    st_path = alert_state_path(state_path)

    if not dry_run:
        def _claim(doc: Dict[str, Any]) -> Tuple[Tuple[bool, float], bool]:
            last_sent = doc.setdefault("last_sent", {})
            prev = last_sent.get(key)
            if not force and cooldown > 0 and isinstance(prev, (int, float)) and (ts - float(prev)) < cooldown:
                rem = round(cooldown - (ts - float(prev)), 1)
                return (False, rem), False
            last_sent[key] = ts
            # Prune stale keys older than 7 days
            cutoff = ts - 7 * 86400.0
            for k in list(last_sent.keys()):
                if not isinstance(last_sent.get(k), (int, float)) or float(last_sent[k]) < cutoff:
                    del last_sent[k]
            return (True, 0.0), True

        allowed, rem_sec = _with_state_lock(st_path, _claim)
        if not allowed:
            return {
                "dispatched": False,
                "reason": "cooldown",
                "cooldown_remaining_seconds": rem_sec,
                "alert": alert_obj,
            }

    if dry_run:
        return {
            "dispatched": False,
            "dry_run": True,
            "channels": channels,
            "webhook_preview": _mask_webhook_url(cfg.get("webhook_url") or ""),
            "alert": alert_obj,
        }

    def _deliver() -> Dict[str, Any]:
        results: Dict[str, Dict[str, Any]] = {}
        if cfg.get("macos_notify"):
            ok, detail = _send_macos_notification(alert_obj["title"], alert_obj["message"])
            results["macos"] = {"ok": ok, "detail": detail}
        if cfg.get("webhook_url"):
            ok, detail = _send_webhook(
                cfg["webhook_url"],
                alert_obj,
                timeout=float(cfg.get("webhook_timeout_seconds", 3.0)),
            )
            results["webhook"] = {"ok": ok, "detail": detail}

        record = {
            "ts": ts,
            "ts_iso": ts_iso,
            "event": ev,
            "severity": severity,
            "provider": alert_obj["provider"],
            "task_id": alert_obj["task_id"],
            "worktree": alert_obj["worktree"],
            "title": alert_obj["title"],
            "message": alert_obj["message"],
            "channels": results,
        }

        def _append_hist(doc: Dict[str, Any]) -> Tuple[None, bool]:
            hist = doc.setdefault("history", [])
            hist.append(record)
            if len(hist) > MAX_HISTORY_ENTRIES:
                del hist[:-MAX_HISTORY_ENTRIES]
            return None, True

        try:
            _with_state_lock(st_path, _append_hist)
        except Exception:
            pass
        return {
            "dispatched": True,
            "channels": results,
            "alert": alert_obj,
        }

    if sync:
        return _deliver()

    t = threading.Thread(target=_deliver, daemon=True)
    t.start()
    return {
        "dispatched": True,
        "async": True,
        "channels": channels,
        "alert": alert_obj,
    }


def collect_alert_status(
    config_path: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = load_alert_config(config_path)
    hist = read_alert_history(limit=5, state_path=state_path)
    return {
        "config_path": alerts_config_path(config_path),
        "state_path": alert_state_path(state_path),
        "enabled": cfg["enabled"],
        "cooldown_seconds": cfg["cooldown_seconds"],
        "macos_notify": cfg["macos_notify"],
        "webhook_configured": bool(cfg["webhook_url"]),
        "webhook_preview": _mask_webhook_url(cfg["webhook_url"]),
        "webhook_timeout_seconds": cfg["webhook_timeout_seconds"],
        "events": cfg["events"],
        "recent_count": len(hist),
        "recent": hist,
    }


def format_alert_status(status: Dict[str, Any]) -> str:
    lines = [
        "=== CLHUB PROACTIVE ALERTS ===",
        f"Config File     : {status['config_path']}",
        f"Status          : {'ENABLED' if status['enabled'] else 'DISABLED'}",
        f"Cooldown        : {status['cooldown_seconds']}s",
        f"macOS Notify    : {'ON' if status['macos_notify'] else 'OFF'}",
        f"Webhook         : {status['webhook_preview']}",
        f"Subscribed Evts : {', '.join(status['events'])}",
    ]
    recent = status.get("recent") or []
    if recent:
        lines.append("")
        lines.append("Recent Dispatched Alerts:")
        for r in recent:
            t_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(r.get("ts") or 0)))
            ch_parts = []
            for cname, cres in (r.get("channels") or {}).items():
                ch_parts.append(f"{cname}={'ok' if cres.get('ok') else 'err'}")
            lines.append(
                f"  {t_str} [{str(r.get('event') or ''):<16}] {r.get('title', '')} ({', '.join(ch_parts) or '-'})"
            )
    return "\n".join(lines)


def _parse_bool_flag(val: str) -> bool:
    low = str(val or "").strip().lower()
    if low in ("1", "true", "on", "yes", "enable", "enabled"):
        return True
    if low in ("0", "false", "off", "no", "disable", "disabled"):
        return False
    raise argparse.ArgumentTypeError(f"Expected on/off or true/false, got '{val}'")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub alert",
        description="Configure proactive local alerts (macOS notifications & webhooks) for budget and breaker events.",
    )
    sub = parser.add_subparsers(dest="command")

    p_st = sub.add_parser("status", help="Show alert configuration and recent dispatches (default)")
    p_st.add_argument("--json", action="store_true")

    p_set = sub.add_parser("set", help="Configure alert channels, events, and cooldown")
    p_set.add_argument("--enable", action="store_true", help="Enable proactive alerts")
    p_set.add_argument("--disable", action="store_true", help="Disable proactive alerts")
    p_set.add_argument("--macos-notify", type=_parse_bool_flag, default=None, help="Enable/disable macOS Notification Center (on|off)")
    p_set.add_argument("--webhook", dest="webhook_url", help="Set HTTPS or loopback HTTP webhook URL")
    p_set.add_argument("--clear-webhook", action="store_true", help="Remove configured webhook URL")
    p_set.add_argument("--cooldown", type=int, help="Deduplication cooldown in seconds (default: 300)")
    p_set.add_argument("--events", help=f"Comma-separated events ({','.join(SUPPORTED_EVENTS)})")
    p_set.add_argument("--json", action="store_true")

    p_test = sub.add_parser("test", help="Send a test alert through configured channels")
    p_test.add_argument("--event", choices=list(SUPPORTED_EVENTS), default="budget_warn")
    p_test.add_argument("--dry-run", action="store_true")
    p_test.add_argument("--json", action="store_true")

    p_hist = sub.add_parser("history", help="Show recently dispatched alerts")
    p_hist.add_argument("--limit", type=int, default=20)
    p_hist.add_argument("--json", action="store_true")

    p_clr = sub.add_parser("clear", help="Reset alert configuration to disabled defaults")
    p_clr.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(argv) if argv is not None else sys.argv[1:]
    known = {"status", "set", "test", "history", "clear", "-h", "--help"}
    if not args_list or args_list[0] not in known:
        args_list = ["status"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)
    cmd = args.command or "status"

    if cmd == "status":
        st = collect_alert_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_alert_status(st))
        return 0

    if cmd == "set":
        cfg = load_alert_config()
        if args.enable and args.disable:
            parser.error("Cannot pass both --enable and --disable.")
        if args.enable:
            cfg["enabled"] = True
        elif args.disable:
            cfg["enabled"] = False
        if args.macos_notify is not None:
            cfg["macos_notify"] = bool(args.macos_notify)
            if args.macos_notify and not args.disable:
                cfg["enabled"] = True
        if args.clear_webhook:
            cfg["webhook_url"] = ""
        elif args.webhook_url is not None:
            try:
                cfg["webhook_url"] = validate_webhook_url(args.webhook_url)
            except ValueError as err:
                parser.error(str(err))
            if cfg["webhook_url"] and not args.disable:
                cfg["enabled"] = True
        if args.cooldown is not None:
            if args.cooldown < 0:
                parser.error("--cooldown must be >= 0")
            cfg["cooldown_seconds"] = int(args.cooldown)
        if args.events is not None:
            parsed_events = [e.strip().lower() for e in args.events.split(",") if e.strip()]
            invalid = [e for e in parsed_events if e not in SUPPORTED_EVENTS]
            if invalid:
                parser.error(f"Unsupported event(s): {', '.join(invalid)}. Valid: {', '.join(SUPPORTED_EVENTS)}")
            cfg["events"] = parsed_events
        save_alert_config(cfg)
        st = collect_alert_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_alert_status(st))
        return 0

    if cmd == "test":
        res = emit_alert(
            args.event,
            f"clhub test alert ({args.event})",
            "Synthetic verification alert triggered by 'clhub alert test'.",
            severity="warning" if args.event in ("budget_warn", "budget_downgrade") else "critical",
            provider="deepseek",
            task_id="ALERT-TEST",
            scope="test",
            force=True,
            dry_run=bool(args.dry_run),
            sync=True,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            if res.get("dry_run"):
                print(f"[DRY-RUN] event={args.event} channels={','.join(res.get('channels') or []) or 'none'}")
            elif res.get("dispatched"):
                ch_summary = ", ".join(
                    f"{k}={'OK' if v.get('ok') else 'ERR'}({v.get('detail', '')})"
                    for k, v in (res.get("channels") or {}).items()
                )
                print(f"[SENT] event={args.event} -> {ch_summary}")
            else:
                print(f"[SKIPPED] event={args.event} reason={res.get('reason')}")
        return 0

    if cmd == "history":
        rows = read_alert_history(limit=args.limit)
        if args.json:
            print(json.dumps({"history": rows}, indent=2, ensure_ascii=False))
        else:
            print("=== CLHUB ALERT HISTORY ===")
            if not rows:
                print("No alerts dispatched yet.")
            else:
                for r in rows:
                    t_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(r.get("ts") or 0)))
                    print(f"{t_str} [{str(r.get('event') or ''):<16}] {r.get('title', '')} — {r.get('message', '')}")
        return 0

    if cmd == "clear":
        save_alert_config(default_alert_config())
        st = collect_alert_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_alert_status(st))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
