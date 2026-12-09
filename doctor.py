#!/usr/bin/env python3
"""Unified read-only diagnostic health check (`clhub doctor`) for claude-provider-hub."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import sys
import urllib.request

from clhub_bridge.breaker import CircuitBreaker
import config_snapshot
import upgrade

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_BRIDGE_PORT = 58488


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


def inspect_bridge(
    *,
    repo_dir: Path = REPO_DIR,
    home_dir: Path | None = None,
    port: int = DEFAULT_BRIDGE_PORT,
    check_live: bool = True,
    breaker_state_file: Path | None = None,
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

    status = "warn" if issues else "ok"
    return {
        "status": status,
        "port": port,
        "checked": check_live,
        "running": running,
        "fingerprint_match": fingerprint_match,
        "active_requests": active_requests,
        "token_file_present": token_present,
        "token_file_mode_ok": token_mode_ok,
        "open_breakers": open_breakers,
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

    issues: list[str] = []
    if failed_versions:
        issues.append(f"Auto-update previously rolled back Claude CLI version(s): {', '.join(failed_versions)}")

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
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
    auto_update_state_file: Path | None = None,
    launch_agent_plist: Path | None = None,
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
    )
    providers = inspect_providers(repo_dir=repo_dir, home_dir=home_dir)
    maintenance = inspect_maintenance(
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
    for warn in providers["permission_warnings"]:
        recommendations.append(warn)
    if maintenance["snapshot_count"] == 0:
        recommendations.append("Create a baseline config snapshot: clhub snapshot create --label baseline")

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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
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
