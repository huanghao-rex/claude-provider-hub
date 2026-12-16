#!/usr/bin/env python3
"""Unified read-only diagnostic health check (`clhub doctor`) for claude-provider-hub."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time
import urllib.request

from clhub_bridge import alerts as clhub_alerts
from clhub_bridge.breaker import CircuitBreaker
from clhub_bridge import budget as clhub_budget
from clhub_bridge import ledger as clhub_ledger
from clhub_bridge import ops as clhub_ops
import config_snapshot
import upgrade

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_BRIDGE_PORT = 58488
BRIDGE_LOG_WARN_BYTES = 20 * 1024 * 1024
EXPECTED_INGRESS_ENDPOINTS = ("/v1/messages", "/v1/chat/completions", "/v1/responses")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def compute_bridge_fingerprint(repo_dir: Path = REPO_DIR) -> str | None:
    """Compute the same SHA-256 fingerprint that bridge.py and clhub use for staleness checks."""
    bridge_path = repo_dir / "bridge.py"
    if not bridge_path.is_file():
        return None
    extra_files: list[tuple[str, Path]] = []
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


def inspect_installation(
    *,
    repo_dir: Path = REPO_DIR,
    home_dir: Path | None = None,
) -> dict:
    home = (home_dir or Path.home()).resolve()
    repo_real = repo_dir.resolve()
    version = upgrade.read_local_clhub_version(repo_real)
    install_mode = "git" if (repo_real / ".git").exists() else "archive"
    bin_dir = home / ".local" / "bin"
    expected_clhub = (repo_real / "clhub").resolve()

    symlinks: dict[str, dict] = {}
    issues: list[str] = []
    for name in ("clhub", "clagy"):
        link_path = bin_dir / name
        exists = link_path.exists() or link_path.is_symlink()
        resolved = str(link_path.resolve()) if link_path.exists() else None
        points_to_repo = bool(resolved and Path(resolved) == expected_clhub)
        symlinks[name] = {
            "path": str(link_path),
            "exists": exists,
            "points_to_repo": points_to_repo,
            "target": resolved,
        }
        if not exists:
            issues.append(f"Missing CLI symlink {link_path} (run ./install.sh)")
        elif not points_to_repo:
            issues.append(f"Symlink {link_path} points to {resolved or 'broken target'} instead of {expected_clhub}")

    status = "warn" if issues else "ok"
    return {
        "status": status,
        "clhub_version": version,
        "repo_dir": str(repo_real),
        "install_mode": install_mode,
        "python_version": platform.python_version(),
        "platform": platform.system(),
        "symlinks": symlinks,
        "issues": issues,
    }


def _fetch_bridge_health(port: int, timeout: float = 1.5) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            data = json.loads(resp.read(64 * 1024).decode("utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return None


def _inspect_ledger_readonly(ledger_path: Path, issues: list[str]) -> tuple[dict, sqlite3.Connection | None]:
    present = ledger_path.is_file()
    info: dict = {
        "present": present,
        "path": str(ledger_path),
        "mode_ok": None,
        "readable": None,
        "requests_24h": 0,
        "tokens_24h": 0,
        "cost_24h_usd": 0.0,
    }
    if not present:
        return info, None

    mode = stat.S_IMODE(ledger_path.stat().st_mode)
    mode_ok = (mode & 0o077) == 0
    info["mode_ok"] = mode_ok
    if not mode_ok:
        issues.append(f"Ledger DB permissions too broad ({oct(mode)}): run chmod 600 {ledger_path}")

    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{ledger_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        since_ts = time.time() - 86400.0
        row = conn.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(input_tokens + cache_read_tokens + cache_creation_tokens + output_tokens), 0),
                COALESCE(SUM(cost_usd), 0.0)
            FROM events
            WHERE ts >= ?
            """,
            (since_ts,),
        ).fetchone()
        info["readable"] = True
        if row:
            info["requests_24h"] = int(row[0] or 0)
            info["tokens_24h"] = int(row[1] or 0)
            info["cost_24h_usd"] = round(float(row[2] or 0.0), 6)
    except Exception as err:
        info["readable"] = False
        issues.append(f"Ledger DB unreadable ({ledger_path}): {err}")
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
    return info, conn


def _inspect_budget_readonly(
    budget_path: Path,
    daily_spent_24h: float,
    ledger_conn: sqlite3.Connection | None,
    issues: list[str],
) -> dict:
    present = budget_path.is_file()
    info: dict = {
        "present": present,
        "path": str(budget_path),
        "mode_ok": None,
        "valid": None,
        "active": False,
        "action": "downgrade",
        "daily_usd": None,
        "daily_spent_24h_usd": round(float(daily_spent_24h), 6),
        "daily_exceeded": False,
        "default_task_usd": None,
        "task_count": 0,
        "exceeded_tasks": [],
    }
    if not present:
        return info

    mode = stat.S_IMODE(budget_path.stat().st_mode)
    mode_ok = (mode & 0o077) == 0
    info["mode_ok"] = mode_ok
    if not mode_ok:
        issues.append(f"Budget config permissions too broad ({oct(mode)}): run chmod 600 {budget_path}")

    try:
        raw = json.loads(budget_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON must be an object")
    except Exception as err:
        info["valid"] = False
        issues.append(f"Budget config invalid JSON ({budget_path}): {err}")
        return info

    info["valid"] = True
    cfg = clhub_budget.load_budget_config(str(budget_path))
    info["active"] = clhub_budget.has_active_limits(cfg)
    info["action"] = str(cfg.get("action") or "downgrade")
    info["daily_usd"] = cfg.get("daily_usd")
    info["default_task_usd"] = cfg.get("default_task_usd")
    tasks = cfg.get("tasks") or {}
    info["task_count"] = len(tasks)

    if info["daily_usd"] is not None and daily_spent_24h >= float(info["daily_usd"]):
        info["daily_exceeded"] = True
        issues.append(
            f"Rolling 24h budget cap EXCEEDED (${daily_spent_24h:.4f} / ${float(info['daily_usd']):.4f} USD, "
            f"action={info['action']}); run 'clhub budget status'"
        )

    exceeded_tasks: list[str] = []
    for tid, rule in sorted(tasks.items()):
        t_lim = float(rule["limit_usd"])
        t_spent = 0.0
        if ledger_conn is not None:
            try:
                row = ledger_conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM events WHERE task_id = ?",
                    (tid,),
                ).fetchone()
                if row:
                    t_spent = float(row[0] or 0.0)
            except Exception:
                t_spent = 0.0
        if t_spent >= t_lim:
            exceeded_tasks.append(tid)
            t_act = str(rule.get("action") or info["action"])
            issues.append(
                f"Task '{tid}' budget cap EXCEEDED (${t_spent:.4f} / ${t_lim:.4f} USD, "
                f"action={t_act}); run 'clhub budget status'"
            )
    info["exceeded_tasks"] = exceeded_tasks
    return info


def _inspect_json_config_readonly(path: Path, label: str, issues: list[str]) -> dict:
    present = path.is_file()
    info: dict = {
        "present": present,
        "path": str(path),
        "mode_ok": None,
        "valid": None,
    }
    if not present:
        return info
    mode = stat.S_IMODE(path.stat().st_mode)
    mode_ok = (mode & 0o077) == 0
    info["mode_ok"] = mode_ok
    if not mode_ok:
        issues.append(f"{label} permissions too broad ({oct(mode)}): run chmod 600 {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON must be an object")
        info["valid"] = True
    except Exception as err:
        info["valid"] = False
        issues.append(f"{label} invalid JSON ({path}): {err}")
    return info


def _inspect_bridge_log_readonly(
    log_path: Path,
    issues: list[str],
    *,
    warn_bytes: int = BRIDGE_LOG_WARN_BYTES,
) -> dict:
    present = log_path.is_file()
    size = log_path.stat().st_size if present else 0
    oversized = present and size >= int(warn_bytes)
    if oversized:
        size_mib = size / (1024.0 * 1024.0)
        thresh_mib = int(warn_bytes) / (1024.0 * 1024.0)
        issues.append(
            f"Bridge log is large ({size_mib:.1f} MiB >= {thresh_mib:.1f} MiB, {log_path}): "
            f"run 'clhub bridge logs --rotate'"
        )
    return {
        "present": present,
        "path": str(log_path),
        "size_bytes": size,
        "warn_threshold_bytes": int(warn_bytes),
        "oversized": oversized,
    }


def inspect_bridge(
    *,
    repo_dir: Path = REPO_DIR,
    home_dir: Path | None = None,
    port: int = DEFAULT_BRIDGE_PORT,
    check_live: bool = True,
    breaker_state_file: Path | None = None,
    bridge_log_warn_bytes: int = BRIDGE_LOG_WARN_BYTES,
) -> dict:
    home = (home_dir or Path.home()).resolve()
    token_file = home / ".claude-agy" / "bridge_token"
    token_present = token_file.is_file()
    token_mode_ok: bool | None = None
    issues: list[str] = []

    if token_present:
        mode = stat.S_IMODE(token_file.stat().st_mode)
        token_mode_ok = (mode & 0o077) == 0
        if not token_mode_ok:
            issues.append(f"Bridge token permissions too broad ({oct(mode)}): run chmod 600 {token_file}")

    expected_fp = compute_bridge_fingerprint(repo_dir)
    health = _fetch_bridge_health(port) if check_live else None
    running = health is not None
    fingerprint_match: bool | None = None
    active_requests: int | None = None
    ingress_endpoints: list[str] | None = None

    if running and isinstance(health, dict):
        remote_fp = health.get("fingerprint")
        if expected_fp and isinstance(remote_fp, str):
            fingerprint_match = remote_fp == expected_fp
            if not fingerprint_match:
                issues.append(
                    f"Running bridge on 127.0.0.1:{port} is stale (fingerprint mismatch); "
                    f"run clhub bridge restart"
                )
        raw_active = health.get("active_requests")
        if isinstance(raw_active, int) and not isinstance(raw_active, bool):
            active_requests = raw_active
        raw_ingress = health.get("ingress_endpoints")
        if isinstance(raw_ingress, list):
            ingress_endpoints = [str(ep) for ep in raw_ingress]
            missing_ep = [ep for ep in EXPECTED_INGRESS_ENDPOINTS if ep not in ingress_endpoints]
            if missing_ep:
                issues.append(
                    f"Running bridge missing expected ingress endpoint(s): {', '.join(missing_ep)}; "
                    f"run clhub bridge restart"
                )

    breaker_path = (
        str(breaker_state_file)
        if breaker_state_file is not None
        else (
            str(home / ".claude-agy" / "breaker.json")
            if home_dir is not None
            else None
        )
    )
    open_breakers: list[str] = []
    try:
        breaker_snap = CircuitBreaker(state_path=breaker_path).snapshot()
        open_breakers = list(breaker_snap.get("open_providers") or [])
        for pid in open_breakers:
            entry = (breaker_snap.get("providers") or {}).get(pid) or {}
            rem = entry.get("remaining_seconds", 0)
            kind = entry.get("kind", "cooldown")
            issues.append(
                f"Provider '{pid}' circuit breaker is OPEN ({rem}s remaining, {kind}); "
                f"run 'clhub bridge breaker reset {pid}' once recovered"
            )
    except Exception:
        pass

    ledger_path = home / ".claude-agy" / "ledger.sqlite3"
    budget_path = home / ".config" / "clhub" / "budgets.json"
    ledger_info, ledger_conn = _inspect_ledger_readonly(ledger_path, issues)
    try:
        budget_info = _inspect_budget_readonly(
            budget_path,
            ledger_info["cost_24h_usd"],
            ledger_conn,
            issues,
        )
    finally:
        if ledger_conn is not None:
            try:
                ledger_conn.close()
            except Exception:
                pass

    configs_info = {
        "pricing": _inspect_json_config_readonly(
            home / ".config" / "clhub" / "pricing.json", "Pricing config", issues
        ),
        "router": _inspect_json_config_readonly(
            home / ".claude-agy" / "router.json", "Router config", issues
        ),
        "alerts": _inspect_json_config_readonly(
            home / ".config" / "clhub" / "alerts.json", "Alerts config", issues
        ),
    }
    bridge_log_info = _inspect_bridge_log_readonly(
        home / ".claude-agy" / "bridge.log",
        issues,
        warn_bytes=bridge_log_warn_bytes,
    )

    status = "warn" if issues else "ok"
    return {
        "status": status,
        "port": port,
        "checked": check_live,
        "running": running,
        "fingerprint_match": fingerprint_match,
        "active_requests": active_requests,
        "ingress_endpoints": ingress_endpoints,
        "token_file_present": token_present,
        "token_file_mode_ok": token_mode_ok,
        "open_breakers": open_breakers,
        "ledger": ledger_info,
        "budget": budget_info,
        "configs": configs_info,
        "bridge_log": bridge_log_info,
        "issues": issues,
    }


def inspect_providers(
    *,
    repo_dir: Path = REPO_DIR,
    home_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict:
    home = (home_dir or Path.home()).resolve()
    environ = env if env is not None else os.environ
    registry_path = repo_dir / "providers.json"
    if not registry_path.is_file():
        return {
            "status": "fail",
            "total": 0,
            "configured": 0,
            "missing_key": 0,
            "permission_warnings": [],
            "providers": [],
            "issues": [f"Missing provider registry: {registry_path}"],
        }

    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        raw_providers = data.get("providers")
        if not isinstance(raw_providers, list) or not raw_providers:
            raise ValueError("providers list is empty")
    except Exception as err:
        return {
            "status": "fail",
            "total": 0,
            "configured": 0,
            "missing_key": 0,
            "permission_warnings": [],
            "providers": [],
            "issues": [f"Invalid providers.json: {err}"],
        }

    keys_dir = home / ".config" / "clhub" / "keys"
    old_keys_dir = home / ".config" / "clagy" / "keys"
    permission_warnings: list[str] = []
    if keys_dir.is_dir():
        dir_mode = stat.S_IMODE(keys_dir.stat().st_mode)
        if (dir_mode & 0o077) != 0:
            permission_warnings.append(f"Keys directory permissions too broad ({oct(dir_mode)}): chmod 700 {keys_dir}")

    items: list[dict] = []
    configured_count = 0
    missing_count = 0

    for p in raw_providers:
        pid = str(p.get("id", ""))
        auth = str(p.get("auth", ""))
        key_env = str(p.get("key_env", "") or "")
        alt_env = str(p.get("alt_env", "") or "")
        key_file = keys_dir / pid
        old_key_file = old_keys_dir / pid

        configured = False
        key_source = "missing"
        if auth in ("subscription", "local"):
            configured = True
            key_source = auth
        elif key_env and environ.get(key_env):
            configured = True
            key_source = f"env:{key_env}"
        elif alt_env and environ.get(alt_env):
            configured = True
            key_source = f"env:{alt_env}"
        elif key_file.is_file() and key_file.stat().st_size > 0:
            configured = True
            key_source = f"file:{key_file}"
            fmode = stat.S_IMODE(key_file.stat().st_mode)
            if (fmode & 0o077) != 0:
                permission_warnings.append(f"Key file {key_file} has mode {oct(fmode)}: run chmod 600 {key_file}")
        elif old_key_file.is_file() and old_key_file.stat().st_size > 0:
            configured = True
            key_source = f"file:{old_key_file}"
            fmode = stat.S_IMODE(old_key_file.stat().st_mode)
            if (fmode & 0o077) != 0:
                permission_warnings.append(f"Key file {old_key_file} has mode {oct(fmode)}: run chmod 600 {old_key_file}")

        if configured:
            configured_count += 1
        else:
            missing_count += 1

        items.append(
            {
                "id": pid,
                "alias": p.get("alias", ""),
                "protocol": p.get("protocol", ""),
                "auth": auth,
                "default_model": p.get("default_model", ""),
                "configured": configured,
                "key_source": key_source,
            }
        )

    issues = list(permission_warnings)
    status = "warn" if issues else "ok"
    return {
        "status": status,
        "total": len(items),
        "configured": configured_count,
        "missing_key": missing_count,
        "permission_warnings": permission_warnings,
        "providers": items,
        "issues": issues,
    }


def inspect_maintenance(
    *,
    repo_dir: Path = REPO_DIR,
    website_dir: Path | None | object = upgrade._UNSET,
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
    auto_update_state_file: Path | None = None,
    launch_agent_plist: Path | None = None,
) -> dict:
    try:
        snaps = config_snapshot.list_snapshots(home_dir=home_dir, snapshot_dir=snapshot_dir)
    except Exception:
        snaps = []
    latest_snap = None
    if snaps:
        top = snaps[0]
        latest_snap = {
            "id": top.get("id"),
            "created_at": top.get("created_at"),
            "label": top.get("label"),
            "clhub_version": top.get("clhub_version"),
            "file_count": top.get("file_count"),
        }

    au_state = upgrade.read_auto_update_state(auto_update_state_file)
    plist_path = launch_agent_plist or upgrade.get_launch_agent_plist_path()
    failed_versions = sorted((au_state.get("failed_versions") or {}).keys())
    drift: dict | None = None
    if au_state.get("last_outcome") in ("upgraded", "up_to_date") and au_state.get("installed_version"):
        drift = upgrade.detect_release_sync_drift(
            au_state.get("installed_version"),
            repo_dir=repo_dir,
            website_dir=website_dir,
        )

    issues: list[str] = []
    if failed_versions:
        issues.append(f"Auto-update previously rolled back Claude CLI version(s): {', '.join(failed_versions)}")
    if drift:
        issues.append(
            f"Release sync drift: verified Claude CLI {drift['verified_version']} is ahead of "
            f"{', '.join(drift['stale_targets'])}"
        )

    return {
        "status": "warn" if issues else "ok",
        "snapshot_count": len(snaps),
        "latest_snapshot": latest_snap,
        "auto_update": {
            "plist_installed": plist_path.is_file(),
            "last_checked_at": au_state.get("last_checked_at"),
            "last_outcome": au_state.get("last_outcome"),
            "latest_npm_version": au_state.get("latest_npm_version"),
            "failed_versions": failed_versions,
            "release_sync_drift": drift,
        },
        "issues": issues,
    }


def collect_doctor_report(
    *,
    offline: bool = False,
    refresh: bool = False,
    port: int = DEFAULT_BRIDGE_PORT,
    check_bridge: bool = True,
    repo_dir: Path = REPO_DIR,
    website_dir: Path | None | object = upgrade._UNSET,
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
    auto_update_state_file: Path | None = None,
    launch_agent_plist: Path | None = None,
    bridge_log_warn_bytes: int = BRIDGE_LOG_WARN_BYTES,
) -> dict:
    installation = inspect_installation(repo_dir=repo_dir, home_dir=home_dir)

    manifest, source, fetch_error = upgrade.load_manifest(
        refresh=refresh,
        offline=offline,
        allow_network=not offline,
        repo_dir=repo_dir,
    )
    claude_info = upgrade.detect_claude_cli(fast=False)
    compat = upgrade.evaluate_compatibility(
        manifest,
        claude_info,
        installation["clhub_version"],
        source,
        fetch_error,
    )
    cc_state = compat["claude_cli"]["state"]
    if not compat["compatible"] or cc_state in ("missing", "blocked", "below_min"):
        compat_status = "fail"
    elif compat["clhub"]["update_available"] or cc_state in (
        "update_available",
        "ahead_of_recommended",
        "unknown_version",
    ):
        compat_status = "warn"
    else:
        compat_status = "ok"
    compat_section = dict(compat)
    compat_section["status"] = compat_status

    bridge = inspect_bridge(
        repo_dir=repo_dir,
        home_dir=home_dir,
        port=port,
        check_live=check_bridge,
        bridge_log_warn_bytes=bridge_log_warn_bytes,
    )
    providers = inspect_providers(repo_dir=repo_dir, home_dir=home_dir)
    maintenance = inspect_maintenance(
        repo_dir=repo_dir,
        website_dir=website_dir,
        home_dir=home_dir,
        snapshot_dir=snapshot_dir,
        auto_update_state_file=auto_update_state_file,
        launch_agent_plist=launch_agent_plist,
    )

    sections = {
        "installation": installation,
        "compatibility": compat_section,
        "bridge": bridge,
        "providers": providers,
        "maintenance": maintenance,
    }

    statuses = [sec["status"] for sec in sections.values()]
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "ok"

    recommendations: list[str] = []
    if installation["issues"]:
        recommendations.append(f"Run 'bash {repo_dir / 'install.sh'}' to refresh ~/.local/bin symlinks.")
    if compat["clhub"]["update_available"]:
        if installation["install_mode"] == "git":
            recommendations.append("Run 'clhub upgrade --clhub-only' to update clhub.")
        else:
            recommendations.append(
                "Download the latest release archive and run 'clhub upgrade --from-archive <archive> --clhub-only'."
            )
    if cc_state in ("missing", "blocked", "below_min", "update_available"):
        recommendations.append("Run 'clhub upgrade --claude-only' to install the verified Claude Code CLI.")
    elif cc_state == "ahead_of_recommended":
        rec_ver = compat["claude_cli"]["recommended"]
        recommendations.append(
            f"If bridge issues appear on newer Claude CLI, run 'clhub rollback {rec_ver}'."
        )
    if bridge["running"] and bridge["fingerprint_match"] is False:
        recommendations.append("Restart stale bridge daemon: clhub bridge restart")
    for pid in bridge.get("open_breakers") or []:
        recommendations.append(f"Reset circuit breaker after provider recovers: clhub bridge breaker reset {pid}")
    ledger_sec = bridge.get("ledger") or {}
    if ledger_sec.get("present") and ledger_sec.get("mode_ok") is False:
        recommendations.append(f"Tighten ledger DB permissions: chmod 600 {ledger_sec['path']}")
    budget_sec = bridge.get("budget") or {}
    if budget_sec.get("present") and budget_sec.get("mode_ok") is False:
        recommendations.append(f"Tighten budget config permissions: chmod 600 {budget_sec['path']}")
    if budget_sec.get("daily_exceeded") or budget_sec.get("exceeded_tasks"):
        recommendations.append("Inspect or adjust exceeded USD budget caps: clhub budget status")
    for cfg_name, cfg_info in (bridge.get("configs") or {}).items():
        if cfg_info.get("present") and cfg_info.get("mode_ok") is False:
            recommendations.append(f"Tighten {cfg_name} config permissions: chmod 600 {cfg_info['path']}")
        if cfg_info.get("valid") is False:
            recommendations.append(f"Fix invalid JSON in {cfg_name} config: {cfg_info['path']}")
    blog_sec = bridge.get("bridge_log") or {}
    if blog_sec.get("oversized"):
        recommendations.append("Rotate oversized bridge log: clhub bridge logs --rotate")
    for warn in providers["permission_warnings"]:
        recommendations.append(warn)
    if maintenance["snapshot_count"] == 0:
        recommendations.append("Create a baseline config snapshot: clhub snapshot create --label baseline")
    drift = (maintenance.get("auto_update") or {}).get("release_sync_drift")
    if drift:
        recommendations.append(
            f"Sync compatibility.json & huanghao.ink release page to verified Claude CLI {drift['verified_version']}: "
            "clhub auto-update sync-release"
        )

    return {
        "schema_version": 1,
        "generated_at": _now_iso(),
        "overall_status": overall,
        "summary": {
            "ok": statuses.count("ok"),
            "warn": statuses.count("warn"),
            "fail": statuses.count("fail"),
        },
        "sections": sections,
        "recommendations": recommendations,
    }


def format_doctor_report(report: dict) -> str:
    sec = report["sections"]
    inst = sec["installation"]
    compat = sec["compatibility"]
    bridge = sec["bridge"]
    prov = sec["providers"]
    maint = sec["maintenance"]

    lines: list[str] = []
    lines.append(f"=== CLHUB DOCTOR ({report['overall_status'].upper()}) ===")
    lines.append(f"Generated at    : {report['generated_at']}")
    lines.append(
        f"Installation    : [{inst['status'].upper()}] clhub {inst['clhub_version']} "
        f"({inst['install_mode']}, Python {inst['python_version']}) @ {inst['repo_dir']}"
    )
    for issue in inst["issues"]:
        lines.append(f"  [WARN] {issue}")

    ch = compat["clhub"]
    cc = compat["claude_cli"]
    lines.append(
        f"Compatibility   : [{compat['status'].upper()}] manifest={compat['manifest_source']} "
        f"(updated {compat['manifest_updated_at'] or 'unknown'})"
    )
    lines.append(
        f"  clhub         : {ch['current']} (latest: {ch['latest']}, min: {ch['min_supported']})"
    )
    lines.append(
        f"  claude CLI    : {cc['current'] or 'not installed'} "
        f"(verified: {cc['recommended']}, state: {cc['state']}, method: {cc['install_method']})"
    )
    for w in compat["warnings"]:
        lines.append(f"  [WARN] {w}")

    if not bridge["checked"]:
        bridge_desc = "skipped"
    elif bridge["running"]:
        fp_txt = (
            "fingerprint ok"
            if bridge["fingerprint_match"] is True
            else ("STALE fingerprint" if bridge["fingerprint_match"] is False else "fingerprint unknown")
        )
        act_txt = f", active={bridge['active_requests']}" if bridge["active_requests"] is not None else ""
        bridge_desc = f"running on 127.0.0.1:{bridge['port']} ({fp_txt}{act_txt})"
    else:
        bridge_desc = f"stopped on 127.0.0.1:{bridge['port']} (starts on demand)"
    lines.append(f"Local Bridge    : [{bridge['status'].upper()}] {bridge_desc}")
    if bridge.get("ingress_endpoints"):
        lines.append(f"  ingress       : {', '.join(bridge['ingress_endpoints'])}")
    ledger_sec = bridge.get("ledger") or {}
    if ledger_sec.get("present"):
        if ledger_sec.get("readable") is False:
            lines.append(f"  ledger (24h)  : unreadable ({ledger_sec['path']})")
        else:
            lines.append(
                f"  ledger (24h)  : {ledger_sec.get('requests_24h', 0)} req(s), "
                f"{ledger_sec.get('tokens_24h', 0)} tok, "
                f"${float(ledger_sec.get('cost_24h_usd', 0.0)):.4f} USD"
            )
    else:
        lines.append("  ledger        : not initialized yet (created on first bridge request)")
    budget_sec = bridge.get("budget") or {}
    if budget_sec.get("valid") is False:
        lines.append(f"  budget        : invalid JSON ({budget_sec['path']})")
    elif budget_sec.get("active"):
        daily_txt = (
            f"daily=${float(budget_sec['daily_spent_24h_usd']):.4f}/${float(budget_sec['daily_usd']):.4f}"
            if budget_sec.get("daily_usd") is not None
            else "daily=unlimited"
        )
        ex_count = (1 if budget_sec.get("daily_exceeded") else 0) + len(budget_sec.get("exceeded_tasks") or [])
        ex_txt = f", EXCEEDED={ex_count}" if ex_count else ""
        lines.append(
            f"  budget        : ACTIVE (action={budget_sec.get('action', 'downgrade')}, "
            f"{daily_txt}, tasks={budget_sec.get('task_count', 0)}{ex_txt})"
        )
    else:
        lines.append("  budget        : disabled (no caps configured)")
    configs_sec = bridge.get("configs") or {}
    present_cfgs = []
    for cname in ("pricing", "router", "alerts"):
        cinfo = configs_sec.get(cname) or {}
        if cinfo.get("present"):
            st_lbl = "ok" if (cinfo.get("valid") is not False and cinfo.get("mode_ok") is not False) else "warn"
            present_cfgs.append(f"{cname}={st_lbl}")
    lines.append(f"  configs       : {', '.join(present_cfgs) if present_cfgs else 'defaults (no optional overrides)'}")
    blog_sec = bridge.get("bridge_log") or {}
    if blog_sec.get("present"):
        sz = int(blog_sec.get("size_bytes") or 0)
        sz_txt = f"{sz / (1024.0 * 1024.0):.2f} MiB" if sz >= 1024 * 1024 else f"{sz / 1024.0:.1f} KiB"
        flag = " (LARGE)" if blog_sec.get("oversized") else ""
        lines.append(f"  bridge.log    : {sz_txt}{flag}")
    for issue in bridge["issues"]:
        lines.append(f"  [WARN] {issue}")

    lines.append(
        f"Providers       : [{prov['status'].upper()}] {prov['configured']}/{prov['total']} configured "
        f"({prov['missing_key']} missing API key)"
    )
    for issue in prov["issues"]:
        lines.append(f"  [WARN] {issue}")

    latest = maint["latest_snapshot"]
    snap_desc = (
        f"{maint['snapshot_count']} snapshot(s), latest={latest['id']} ({latest['label']})"
        if latest
        else "0 snapshots"
    )
    au = maint["auto_update"]
    au_desc = (
        f"LaunchAgent={'installed' if au['plist_installed'] else 'not installed'}, "
        f"last={au['last_outcome'] or 'never'}"
    )
    lines.append(f"Maintenance     : [{maint['status'].upper()}] {snap_desc} | auto-update: {au_desc}")
    for issue in maint["issues"]:
        lines.append(f"  [WARN] {issue}")

    if report["recommendations"]:
        lines.append("Next steps:")
        for rec in report["recommendations"]:
            lines.append(f"  - {rec}")

    return "\n".join(lines)


def create_diagnostic_bundle(
    output_path: str | Path | None = None,
    *,
    offline: bool = False,
    refresh: bool = False,
    port: int = DEFAULT_BRIDGE_PORT,
    check_bridge: bool = True,
    log_lines: int = 200,
    repo_dir: Path = REPO_DIR,
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
    auto_update_state_file: Path | None = None,
    launch_agent_plist: Path | None = None,
) -> dict:
    """Generate a 0o600 redacted diagnostic .tar.gz bundle (never includes keys, tokens, prompts, or ~/.claude.json)."""
    home = (home_dir or Path.home()).resolve()
    if output_path:
        out_path = Path(os.path.abspath(os.path.expanduser(str(output_path))))
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        out_path = (Path.cwd() / f"clhub-diag-{stamp}.tar.gz").resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    report = collect_doctor_report(
        offline=offline,
        refresh=refresh,
        port=port,
        check_bridge=check_bridge,
        repo_dir=repo_dir,
        home_dir=home,
        snapshot_dir=snapshot_dir,
        auto_update_state_file=auto_update_state_file,
        launch_agent_plist=launch_agent_plist,
    )

    log_path = home / ".claude-agy" / "bridge.log"
    log_snap = clhub_ops.read_bridge_logs(log_path, lines=log_lines, level="all", redact=True)
    log_text = "\n".join(log_snap.get("lines") or []) + ("\n" if log_snap.get("lines") else "")

    ledger_path = home / ".claude-agy" / "ledger.sqlite3"
    lg = clhub_ledger.UsageLedger(db_path=str(ledger_path))
    lg_stats = lg.stats()
    lg_rel = lg.provider_reliability(since_seconds=7 * 86400.0, limit=25) if lg_stats.get("exists") else []
    ledger_payload = {
        "stats": lg_stats,
        "reliability_7d": lg_rel,
    }

    alerts_cfg = home / ".config" / "clhub" / "alerts.json"
    alerts_state = home / ".claude-agy" / "alert_state.json"
    try:
        alerts_status = clhub_alerts.collect_alert_status(
            config_path=str(alerts_cfg),
            state_path=str(alerts_state),
        )
    except Exception:
        alerts_status = {"enabled": False, "recent": []}
    if isinstance(alerts_status, dict):
        alerts_status.pop("webhook_url", None)

    members: list[tuple[str, bytes]] = [
        ("doctor.json", (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8")),
        ("bridge-logs-tail.txt", log_text.encode("utf-8")),
        ("ledger-stats.json", (json.dumps(ledger_payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")),
        ("alerts-status.json", (json.dumps(alerts_status, indent=2, ensure_ascii=False) + "\n").encode("utf-8")),
    ]

    fd, tmp_name = tempfile.mkstemp(prefix=".clhub-diag-", suffix=".tar.gz", dir=str(out_path.parent))
    os.close(fd)
    try:
        with tarfile.open(tmp_name, "w:gz") as tf:
            now_ts = int(time.time())
            for arcname, data in members:
                ti = tarfile.TarInfo(name=arcname)
                ti.size = len(data)
                ti.mode = 0o600
                ti.mtime = now_ts
                tf.addfile(ti, io.BytesIO(data))
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, str(out_path))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    return {
        "bundle_path": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "mode": oct(stat.S_IMODE(out_path.stat().st_mode)),
        "files": [name for name, _ in members],
        "overall_status": report["overall_status"],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub doctor",
        description="Unified read-only diagnostic check for clhub, Claude CLI, local bridge, providers, and snapshots.",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument("--offline", action="store_true", help="Use cached/local manifest without remote fetch")
    parser.add_argument("--refresh", action="store_true", help="Force remote compatibility manifest refresh")
    parser.add_argument("--no-bridge", action="store_true", help="Skip live localhost bridge /health check")
    parser.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT, help="Bridge localhost port (default: 58488)")
    parser.add_argument(
        "--bundle",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Create a 0600 redacted diagnostic .tar.gz bundle (default: ./clhub-diag-YYYYMMDD-HHMMSS.tar.gz)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.bundle is not None:
        res = create_diagnostic_bundle(
            output_path=args.bundle or None,
            offline=args.offline,
            refresh=args.refresh,
            port=args.port,
            check_bridge=not args.no_bridge,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Created redacted diagnostic bundle: {res['bundle_path']} ({res['size_bytes']} bytes, mode {res['mode']})")
            print(f"Included files: {', '.join(res['files'])}")
            print(f"Overall status: {res['overall_status'].upper()}")
        return 1 if res["overall_status"] == "fail" else 0

    report = collect_doctor_report(
        offline=args.offline,
        refresh=args.refresh,
        port=args.port,
        check_bridge=not args.no_bridge,
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_doctor_report(report))
    return 1 if report["overall_status"] == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
