"""Runtime bridge observability and circuit-breaker operations CLI (`clhub bridge`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional
import urllib.request

from .breaker import CircuitBreaker

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_BRIDGE_PORT = 58488


def compute_bridge_fingerprint(repo_dir: Path = REPO_DIR) -> Optional[str]:
    bridge_path = repo_dir / "bridge.py"
    if not bridge_path.is_file():
        return None
    extra_files = []
    pkg_dir = repo_dir / "clhub_bridge"
    if pkg_dir.is_dir():
        for fname in sorted(os.listdir(pkg_dir)):
            if fname.endswith(".py"):
                fpath = pkg_dir / fname
                if fpath.is_file():
                    extra_files.append((f"clhub_bridge/{fname}", fpath))
    ms_path = repo_dir / "model_sync.py"
    if ms_path.is_file():
        extra_files.append(("model_sync.py", ms_path))
    bridge_bytes = bridge_path.read_bytes()
    if not extra_files:
        return hashlib.sha256(bridge_bytes).hexdigest()
    h = hashlib.sha256()
    h.update(b"bridge.py\0")
    h.update(bridge_bytes)
    for rel, path in extra_files:
        h.update(b"\0" + rel.encode("utf-8") + b"\0")
        h.update(path.read_bytes())
    return h.hexdigest()


def fetch_bridge_health(port: int = DEFAULT_BRIDGE_PORT, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            data = json.loads(resp.read(128 * 1024).decode("utf-8"))
            if isinstance(data, dict) and data.get("status") in ("clhub", "clagy"):
                return data
    except Exception:
        pass
    return None


def collect_bridge_status(
    *,
    port: int = DEFAULT_BRIDGE_PORT,
    repo_dir: Path = REPO_DIR,
    breaker_state_file: Optional[str] = None,
    check_live: bool = True,
) -> Dict[str, Any]:
    expected_fp = compute_bridge_fingerprint(repo_dir)
    health = fetch_bridge_health(port) if check_live else None
    running = health is not None
    fp_match: Optional[bool] = None
    if running and isinstance(health, dict) and expected_fp and isinstance(health.get("fingerprint"), str):
        fp_match = health["fingerprint"] == expected_fp

    breaker = CircuitBreaker(state_path=breaker_state_file)
    breaker_snap = breaker.snapshot()

    return {
        "port": port,
        "running": running,
        "pid": health.get("pid") if running and isinstance(health, dict) else None,
        "version": health.get("version") if running and isinstance(health, dict) else None,
        "fingerprint_match": fp_match,
        "active_requests": health.get("active_requests") if running and isinstance(health, dict) else None,
        "warm_pool": health.get("warm_pool") if running and isinstance(health, dict) else None,
        "telemetry": health.get("telemetry") if running and isinstance(health, dict) else None,
        "upstream_retry": health.get("upstream_retry") if running and isinstance(health, dict) else None,
        "ledger_24h": health.get("ledger_24h") if running and isinstance(health, dict) else None,
        "budget": health.get("budget") if running and isinstance(health, dict) else None,
        "breakers": breaker_snap,
    }


def format_breaker_snapshot(snap: Dict[str, Any]) -> str:
    providers = snap.get("providers") or {}
    lines = ["=== CLHUB CIRCUIT BREAKERS ==="]
    lines.append(f"State file      : {snap.get('state_path', '')}")
    if not providers:
        lines.append("Status          : all providers CLOSED (no recorded failures)")
        return "\n".join(lines)
    lines.append(
        f"Summary         : {snap.get('open_count', 0)} OPEN, "
        f"{len(snap.get('half_open_providers') or [])} HALF_OPEN, "
        f"{len(providers)} tracked"
    )
    lines.append(f"{'PROVIDER':<12} {'STATE':<18} {'COOLDOWN':<10} {'FAILS':<6} {'KIND':<16} {'REASON'}")
    lines.append("-" * 80)
    for pid, info in providers.items():
        state = str(info.get("state") or "CLOSED")
        rem = int(info.get("remaining_seconds") or 0)
        probe_rem = int(info.get("probe_remaining_seconds") or 0)
        if state == "OPEN":
            cd_str = f"{rem}s"
        elif state == "HALF_OPEN_PROBING":
            cd_str = f"probe:{probe_rem}s"
        else:
            cd_str = "-"
        fails = int(info.get("consecutive") or 0)
        kind = str(info.get("kind") or "-")
        reason = " ".join(str(info.get("reason") or "-").split())
        if len(reason) > 48:
            reason = reason[:45] + "..."
        lines.append(f"{pid:<12} {state:<18} {cd_str:<10} {fails:<6} {kind:<16} {reason}")
    return "\n".join(lines)


def format_bridge_status(status: Dict[str, Any]) -> str:
    lines = ["=== CLHUB BRIDGE STATUS ==="]
    port = status["port"]
    if status["running"]:
        fp_txt = (
            "fingerprint ok"
            if status["fingerprint_match"] is True
            else ("STALE fingerprint" if status["fingerprint_match"] is False else "fingerprint unknown")
        )
        lines.append(
            f"Daemon          : RUNNING on 127.0.0.1:{port} "
            f"(pid={status['pid']}, active={status['active_requests']}, {fp_txt})"
        )
        wp = status.get("warm_pool")
        if isinstance(wp, dict):
            hit_pct = float(wp.get("continuation_hit_rate") or 0.0) * 100.0
            lines.append(
                f"Warm AGY Pool   : {wp.get('pool_size', 0)}/{wp.get('max_size', 0)} active | "
                f"hits={wp.get('hits', 0)} misses={wp.get('misses', 0)} (continuation hit={hit_pct:.1f}%)"
            )
        ur = status.get("upstream_retry")
        if isinstance(ur, dict):
            lines.append(
                f"Upstream Retry  : requests={ur.get('requests', 0)} retries={ur.get('retries', 0)} "
                f"recovered={ur.get('recovered', 0)} exhausted={ur.get('exhausted', 0)}"
            )
        tel = status.get("telemetry")
        if isinstance(tel, dict):
            buckets = tel.get("buckets") or {}
            lines.append(
                f"Telemetry       : {len(buckets)} route bucket(s), paid_fallbacks={tel.get('paid_fallbacks', 0)}"
            )
            for key, b in list(buckets.items())[:8]:
                hit_pct = float(b.get("cache_hit_rate") or 0.0) * 100.0
                lines.append(
                    f"  - {key}: req={b.get('requests', 0)} in={b.get('input_tokens', 0)} "
                    f"cache_read={b.get('cache_read_tokens', 0)} out={b.get('output_tokens', 0)} "
                    f"cache_hit={hit_pct:.1f}%"
                )
        l24 = status.get("ledger_24h")
        if isinstance(l24, dict):
            lines.append(
                f"Ledger (24h)    : req={l24.get('requests', 0)} tokens={l24.get('total_tokens', 0)} "
                f"est_spend=${float(l24.get('cost_usd') or 0.0):.4f} USD"
            )
        bud = status.get("budget")
        if isinstance(bud, dict) and bud.get("active"):
            d_cap = f"${float(bud['daily_usd']):.2f}/24h" if bud.get("daily_usd") is not None else "unlimited"
            t_cap = f"${float(bud['default_task_usd']):.2f}/task" if bud.get("default_task_usd") is not None else "unlimited"
            lines.append(
                f"Budget Guard    : ACTIVE (daily={d_cap}, task={t_cap}, action={bud.get('action')})"
            )
    else:
        lines.append(f"Daemon          : STOPPED on 127.0.0.1:{port}")

    breakers = status.get("breakers") or {}
    open_list = breakers.get("open_providers") or []
    half_open = breakers.get("half_open_providers") or []
    tracked = breakers.get("providers") or {}
    if not tracked:
        lines.append("Circuit Breakers: all CLOSED")
    else:
        lines.append(
            f"Circuit Breakers: {len(open_list)} OPEN ({', '.join(open_list) or 'none'}), "
            f"{len(half_open)} HALF_OPEN ({', '.join(half_open) or 'none'})"
        )
        for pid, info in tracked.items():
            state = info.get("state")
            rem = info.get("remaining_seconds", 0)
            suffix = f" ({rem}s remaining)" if state == "OPEN" else ""
            lines.append(f"  - {pid}: {state}{suffix} [{info.get('kind', '')}]")
    return "\n".join(lines)


def _start_bridge_daemon(port: int, repo_dir: Path = REPO_DIR) -> int:
    if fetch_bridge_health(port) is not None:
        print(f"clhub bridge is already running on 127.0.0.1:{port}.")
        return 0
    bridge_script = repo_dir / "bridge.py"
    state_dir = Path.home() / ".claude-agy"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_path = state_dir / "bridge.log"
    env = dict(os.environ)
    env.setdefault("CLHUB_FALLBACK_PROVIDER", "gemini,deepseek,ollama")
    env.setdefault("CLHUB_SMART_ROUTING", "1")
    with log_path.open("ab") as log_f:
        subprocess.Popen(
            [sys.executable, str(bridge_script), "--port", str(port)],
            stdout=log_f,
            stderr=log_f,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        health = fetch_bridge_health(port, timeout=0.5)
        if health is not None:
            print(f"Started clhub bridge on 127.0.0.1:{port} (pid={health.get('pid')}).")
            return 0
        time.sleep(0.1)
    print(f"Error: clhub bridge did not become healthy on 127.0.0.1:{port}. Check {log_path}", file=sys.stderr)
    return 1


def _stop_bridge_daemon(port: int, repo_dir: Path = REPO_DIR) -> int:
    bridge_script = repo_dir / "bridge.py"
    res = subprocess.run(
        [sys.executable, str(bridge_script), "--stop", "--port", str(port)],
        check=False,
    )
    return res.returncode


_SECRET_PATTERNS = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"(x-api-key\s*[:=]\s*)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"\bclhub_tok_[A-Za-z0-9]{8,}\b"), "clhub_tok_<REDACTED>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "sk-<REDACTED>"),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{20,}\b"), "AIza<REDACTED>"),
    (re.compile(r"https?://[^\s\"']*(?:hooks\.slack\.com|discord\.com/api/webhooks|open\.feishu\.cn/open-apis/bot/v2/hook|oapi\.dingtalk\.com/robot/send)[^\s\"']*"), "<REDACTED_WEBHOOK>"),
)

_ERROR_RE = re.compile(
    r"(\bERROR\b|\bCRITICAL\b|\bTraceback\b|failure|exhausted|budget_blocked|\b(?:401|402|429|500|502|503|504)\b)",
    re.IGNORECASE,
)
_WARN_RE = re.compile(
    r"(\bWARN\b|WARNING|BUDGET|FALLBACK|cooldown|\bOPEN\b|breaker|retry|timeout)",
    re.IGNORECASE,
)


def default_bridge_log_path() -> Path:
    env_path = os.environ.get("CLHUB_BRIDGE_LOG")
    if env_path:
        return Path(os.path.abspath(os.path.expanduser(env_path)))
    return Path.home() / ".claude-agy" / "bridge.log"


def redact_log_line(line: str) -> str:
    out = line
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _line_matches_filter(line: str, level: str, grep: Optional[str]) -> bool:
    lvl = (level or "all").strip().lower()
    if lvl == "error" and not _ERROR_RE.search(line):
        return False
    if lvl == "warn" and not (_ERROR_RE.search(line) or _WARN_RE.search(line)):
        return False
    if grep and grep.lower() not in line.lower():
        return False
    return True


def read_bridge_logs(
    log_path: Optional[Path] = None,
    *,
    lines: int = 50,
    level: str = "all",
    grep: Optional[str] = None,
    redact: bool = True,
) -> Dict[str, Any]:
    path = Path(log_path) if log_path is not None else default_bridge_log_path()
    limit = max(1, min(2000, int(lines or 50)))
    if not path.is_file():
        return {
            "log_path": str(path),
            "exists": False,
            "level": level,
            "grep": grep or "",
            "total_lines": 0,
            "matched_lines": 0,
            "lines": [],
        }
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    all_lines = raw_text.splitlines()
    matched: List[str] = []
    for raw in all_lines:
        if _line_matches_filter(raw, level, grep):
            matched.append(redact_log_line(raw) if redact else raw)
    tail = matched[-limit:]
    return {
        "log_path": str(path),
        "exists": True,
        "level": level,
        "grep": grep or "",
        "total_lines": len(all_lines),
        "matched_lines": len(matched),
        "lines": tail,
    }


def rotate_bridge_logs(
    log_path: Optional[Path] = None,
    *,
    keep_lines: int = 2000,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Atomically truncate bridge.log to the last `keep_lines` lines with 0o600 mode."""
    path = Path(log_path) if log_path is not None else default_bridge_log_path()
    keep = max(0, int(keep_lines))
    if not path.is_file():
        return {
            "log_path": str(path),
            "exists": False,
            "dry_run": bool(dry_run),
            "keep_lines": keep,
            "lines_before": 0,
            "lines_after": 0,
            "dropped_lines": 0,
            "bytes_before": 0,
            "bytes_after": 0,
            "reclaimed_bytes": 0,
            "rotated": False,
        }
    raw_bytes = path.read_bytes()
    bytes_before = len(raw_bytes)
    all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    lines_before = len(all_lines)
    kept_lines = all_lines[-keep:] if keep > 0 else []
    new_text = ("\n".join(kept_lines) + "\n") if kept_lines else ""
    new_bytes = new_text.encode("utf-8")
    bytes_after = len(new_bytes)
    dropped_lines = max(0, lines_before - len(kept_lines))
    reclaimed = max(0, bytes_before - bytes_after)
    if dry_run:
        return {
            "log_path": str(path),
            "exists": True,
            "dry_run": True,
            "keep_lines": keep,
            "lines_before": lines_before,
            "lines_after": len(kept_lines),
            "dropped_lines": dropped_lines,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "reclaimed_bytes": reclaimed,
            "rotated": False,
        }
    fd, tmp_name = tempfile.mkstemp(prefix=".bridge-log-rot-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, str(path))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return {
        "log_path": str(path),
        "exists": True,
        "dry_run": False,
        "keep_lines": keep,
        "lines_before": lines_before,
        "lines_after": len(kept_lines),
        "dropped_lines": dropped_lines,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "reclaimed_bytes": reclaimed,
        "rotated": True,
    }


def _follow_bridge_logs(
    log_path: Path,
    *,
    initial_lines: int = 50,
    level: str = "all",
    grep: Optional[str] = None,
    poll_interval: float = 0.25,
) -> int:
    snap = read_bridge_logs(log_path, lines=initial_lines, level=level, grep=grep, redact=True)
    for ln in snap["lines"]:
        print(ln, flush=True)
    if not log_path.is_file():
        print(f"Waiting for bridge log file: {log_path} (Ctrl+C to exit)", file=sys.stderr, flush=True)
    offset = log_path.stat().st_size if log_path.is_file() else 0
    try:
        while True:
            if log_path.is_file():
                size = log_path.stat().st_size
                if size < offset:
                    offset = 0
                if size > offset:
                    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                        offset = fh.tell()
                    for ln in chunk.splitlines():
                        if _line_matches_filter(ln, level, grep):
                            print(redact_log_line(ln), flush=True)
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub bridge",
        description="Inspect and manage the local clhub bridge daemon and provider circuit breakers.",
    )
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Show live bridge health, telemetry, retries, and circuit breakers")
    p_status.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)
    p_status.add_argument("--json", action="store_true")
    p_status.add_argument("--no-live", action="store_true", help="Skip localhost /health HTTP request")

    p_breaker = sub.add_parser("breaker", help="Inspect or reset provider circuit breakers")
    p_breaker.add_argument("action", nargs="?", choices=("status", "reset"), default="status")
    p_breaker.add_argument("provider", nargs="?", help="Provider ID to reset (or use --all)")
    p_breaker.add_argument("--all", action="store_true", dest="reset_all", help="Reset all provider breakers")
    p_breaker.add_argument("--json", action="store_true")

    p_logs = sub.add_parser("logs", help="Inspect, tail, or rotate secret-redacted local bridge logs")
    p_logs.add_argument("--lines", "-n", type=int, default=50, help="Number of matching lines to show (default: 50)")
    p_logs.add_argument("--level", choices=("all", "warn", "error"), default="all", help="Filter log severity")
    p_logs.add_argument("--grep", default="", help="Case-insensitive substring filter")
    p_logs.add_argument("--follow", "-f", action="store_true", help="Follow new log lines until Ctrl+C")
    p_logs.add_argument("--rotate", action="store_true", help="Atomically truncate bridge.log to the last --keep-lines lines")
    p_logs.add_argument("--keep-lines", type=int, default=2000, help="Lines to keep when rotating bridge.log (default: 2000)")
    p_logs.add_argument("--dry-run", action="store_true", help="Preview --rotate impact without modifying bridge.log")
    p_logs.add_argument("--json", action="store_true", help="Output log snapshot or rotation summary as JSON")

    p_start = sub.add_parser("start", help="Start the local bridge daemon in background")
    p_start.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)

    p_stop = sub.add_parser("stop", help="Stop the local bridge daemon")
    p_stop.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)

    p_restart = sub.add_parser("restart", help="Restart the local bridge daemon")
    p_restart.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "status"

    if cmd == "status":
        status = collect_bridge_status(
            port=getattr(args, "port", DEFAULT_BRIDGE_PORT),
            check_live=not getattr(args, "no_live", False),
        )
        if getattr(args, "json", False):
            print(json.dumps(status, indent=2, ensure_ascii=False))
        else:
            print(format_bridge_status(status))
        return 0

    if cmd == "breaker":
        breaker = CircuitBreaker()
        if args.action == "reset":
            if args.reset_all:
                cleared = breaker.reset(None)
                target = "all"
            elif args.provider:
                cleared = breaker.reset(args.provider)
                target = args.provider
            else:
                print("Usage: clhub bridge breaker reset <provider_id> | --all", file=sys.stderr)
                return 2
            payload = {
                "target": target,
                "cleared": cleared,
                "cleared_count": len(cleared),
                "breakers": breaker.snapshot(),
            }
            if args.json:
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            elif cleared:
                print(f"Reset circuit breaker for: {', '.join(cleared)}")
            else:
                print(f"No active breaker state found for '{target}'.")
            return 0

        snap = breaker.snapshot()
        if args.json:
            print(json.dumps(snap, indent=2, ensure_ascii=False))
        else:
            print(format_breaker_snapshot(snap))
        return 0

    if cmd == "logs":
        log_path = default_bridge_log_path()
        if getattr(args, "rotate", False):
            res = rotate_bridge_logs(
                log_path,
                keep_lines=getattr(args, "keep_lines", 2000),
                dry_run=getattr(args, "dry_run", False),
            )
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
                return 0
            if not res["exists"]:
                print(f"Bridge log not found at {res['log_path']}. Nothing to rotate.")
                return 0
            if res["dry_run"]:
                print(
                    f"[DRY-RUN] Would rotate {res['log_path']}: keep {res['lines_after']}/{res['lines_before']} line(s), "
                    f"drop {res['dropped_lines']}, reclaim {res['reclaimed_bytes']} bytes."
                )
            else:
                print(
                    f"Rotated {res['log_path']}: kept {res['lines_after']}/{res['lines_before']} line(s), "
                    f"dropped {res['dropped_lines']}, reclaimed {res['reclaimed_bytes']} bytes (mode 0600)."
                )
            return 0
        if args.follow and not args.json:
            return _follow_bridge_logs(
                log_path,
                initial_lines=args.lines,
                level=args.level,
                grep=args.grep or None,
            )
        snap = read_bridge_logs(
            log_path,
            lines=args.lines,
            level=args.level,
            grep=args.grep or None,
            redact=True,
        )
        if args.json:
            print(json.dumps(snap, indent=2, ensure_ascii=False))
            return 0
        if not snap["exists"]:
            print(f"Bridge log not found at {snap['log_path']}. Start the bridge with 'clhub bridge start'.")
            return 0
        if not snap["lines"]:
            print(f"No log lines matched (file={snap['log_path']}, total={snap['total_lines']}, level={snap['level']}).")
            return 0
        for ln in snap["lines"]:
            print(ln)
        return 0

    if cmd == "start":
        return _start_bridge_daemon(args.port)

    if cmd == "stop":
        return _stop_bridge_daemon(args.port)

    if cmd == "restart":
        rc = _stop_bridge_daemon(args.port)
        if rc != 0:
            return rc
        return _start_bridge_daemon(args.port)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
