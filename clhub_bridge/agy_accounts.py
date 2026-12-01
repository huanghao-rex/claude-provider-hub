"""Native Antigravity (AGY) multi-account lifecycle, env sync, doctor, and cleanup (P0).

Strictly compliant: never reads, logs, or exports OAuth tokens, Keychain entries,
or private Google endpoints. Relies exclusively on isolated HOME directories,
official `agy` CLI subcommands, and local non-secret state files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from clhub_bridge.agy_usage import (
    DEFAULT_CACHE_TTL_SECONDS,
    format_usage_summary,
    get_cached_or_probe_usage,
)

ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED_NEW_NAMES = frozenset({"default", "auto", "all", "preferred"})

# Bloat thresholds for doctor warnings
BLOAT_BYTES_THRESHOLD = 200 * 1024 * 1024  # 200 MiB
BLOAT_CONV_COUNT_THRESHOLD = 500
BLOAT_LOG_COUNT_THRESHOLD = 1000

# Symlink spec: (relative path under HOME, replace_empty_file)
SHARED_ENV_LINKS: Tuple[Tuple[str, bool], ...] = (
    (".gemini/GEMINI.md", False),
    (".gemini/skills", False),
    (".gemini/config/plugins", False),
    (".gemini/config/skills", False),
    (".gemini/config/mcp_config.json", True),
    (".agents", False),
    (".gitconfig", False),
    (".ssh", False),
    (".config/gh", False),
    (".config/git", False),
    (".local", False),
)

# Host settings.json keys safely inherited into isolated account settings.json
INHERITED_SCALAR_SETTINGS = (
    "allowNonWorkspaceAccess",
    "colorScheme",
    "contextWindow",
    "model",
    "runningLightSpeed",
)


def real_home() -> str:
    return os.path.abspath(
        os.path.expanduser(os.environ.get("CLHUB_AGY_REAL_HOME") or "~")
    )


def agy_accounts_dir() -> str:
    env = os.environ.get("CLHUB_AGY_ACCOUNTS_DIR")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(real_home(), ".clhub-agy-accounts")


def claude_agy_dir() -> str:
    state_file = os.environ.get("CLHUB_AGY_STATE_FILE")
    if state_file:
        return os.path.dirname(os.path.abspath(os.path.expanduser(state_file)))
    return os.path.join(real_home(), ".claude-agy")


def preferred_account_path() -> str:
    env = os.environ.get("CLHUB_AGY_PREFERRED_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "preferred_account")


def quota_state_path() -> str:
    env = os.environ.get("CLHUB_AGY_STATE_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "quota.json")


def meta_path() -> str:
    env = os.environ.get("CLHUB_AGY_META_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "agy_accounts_meta.json")


def agy_bin_path() -> str:
    env = os.environ.get("CLHUB_AGY_BIN")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(real_home(), ".local", "bin", "agy")


def validate_account_id(name: str, *, for_create: bool = False) -> str:
    cleaned = (name or "").strip()
    if not cleaned or not ACCOUNT_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(
            f"Invalid account name '{name}'. Use 1-64 characters of [A-Za-z0-9._-]."
        )
    if for_create and cleaned.lower() in RESERVED_NEW_NAMES:
        raise ValueError(f"Account name '{cleaned}' is reserved.")
    return cleaned


def _atomic_write_json(path: str, data: Dict[str, Any], mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agy-json-", dir=parent)
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_accounts_meta() -> Dict[str, Dict[str, Any]]:
    path = meta_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict) and isinstance(doc.get("accounts"), dict):
            return {
                str(k): v
                for k, v in doc["accounts"].items()
                if isinstance(v, dict)
            }
    except Exception:
        pass
    return {}


def save_accounts_meta(accounts_meta: Dict[str, Dict[str, Any]]) -> None:
    _atomic_write_json(
        meta_path(),
        {"version": 1, "accounts": accounts_meta},
        mode=0o600,
    )


def update_account_meta(
    account_id: str,
    *,
    note: Optional[str] = None,
    clear_note: bool = False,
    disabled: Optional[bool] = None,
) -> Dict[str, Any]:
    aid = validate_account_id(account_id)
    meta = load_accounts_meta()
    entry = dict(meta.get(aid) or {})
    now = int(time.time())
    if "created_at" not in entry:
        entry["created_at"] = now
    if clear_note:
        entry.pop("note", None)
    elif note is not None:
        entry["note"] = note.strip()
    if disabled is not None:
        entry["disabled"] = bool(disabled)
    entry["updated_at"] = now
    meta[aid] = entry
    save_accounts_meta(meta)
    return entry


def read_preferred_account() -> Optional[str]:
    try:
        with open(preferred_account_path(), "r", encoding="utf-8") as f:
            val = f.read().strip()
            return val or None
    except OSError:
        return None


def _account_initialized(home_dir: str, is_isolated: bool) -> bool:
    cli_dir = os.path.join(home_dir, ".gemini", "antigravity-cli")
    if os.path.exists(os.path.join(cli_dir, "jetski_state.pbtxt")):
        return True
    if os.path.exists(os.path.join(cli_dir, "antigravity-oauth-token")):
        return True
    if not is_isolated and os.path.exists(os.path.join(cli_dir, "settings.json")):
        return True
    return False


def discover_accounts(*, include_uninitialized: bool = True) -> List[Dict[str, Any]]:
    host_home = real_home()
    preferred = read_preferred_account() or "default"
    meta = load_accounts_meta()

    raw: List[Tuple[str, str, bool]] = [("default", host_home, False)]
    base = agy_accounts_dir()
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            if name.startswith(".") or name == "default":
                continue
            acc_home = os.path.join(base, name)
            if os.path.isdir(acc_home):
                raw.append((name, acc_home, True))

    accounts: List[Dict[str, Any]] = []
    for aid, acc_home, is_iso in raw:
        init_ok = _account_initialized(acc_home, is_iso)
        if not include_uninitialized and not init_ok:
            continue
        m = meta.get(aid) or {}
        accounts.append(
            {
                "id": aid,
                "home": acc_home,
                "isolated": is_iso,
                "initialized": init_ok,
                "preferred": aid == preferred,
                "disabled": bool(m.get("disabled", False)),
                "note": str(m.get("note") or ""),
            }
        )
    return accounts


def read_quota_cooldowns() -> Dict[str, Dict[str, float]]:
    """Return {account_id: {model_id: reset_at_epoch}} for still-active cooldowns."""
    try:
        with open(quota_state_path(), "r", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return {}
    if not isinstance(doc, dict):
        return {}
    now = time.time()
    out: Dict[str, Dict[str, float]] = {}

    def _extract(raw_map: Any) -> Dict[str, float]:
        if not isinstance(raw_map, dict):
            return {}
        res: Dict[str, float] = {}
        for mid, val in raw_map.items():
            if isinstance(val, dict):
                reset_at = val.get("reset_at")
                if isinstance(reset_at, (int, float)) and reset_at > now:
                    res[str(mid)] = float(reset_at)
        return res

    if isinstance(doc.get("accounts"), dict):
        for aid, raw_map in doc["accounts"].items():
            active = _extract(raw_map)
            if active:
                out[str(aid)] = active
    if "default" not in out and isinstance(doc.get("models"), dict):
        active = _extract(doc["models"])
        if active:
            out["default"] = active
    return out


def read_cached_usage(account_id: str) -> Optional[Dict[str, Any]]:
    """Read freshest cached usage from unified usage-snapshot.json or agy_usage_cache.json."""
    best: Optional[Dict[str, Any]] = None
    best_ts = -1.0
    snap_file = os.path.abspath(
        os.path.expanduser(
            os.environ.get("CLHUB_AGY_SNAPSHOT_FILE")
            or os.path.join(claude_agy_dir(), "usage-snapshot.json")
        )
    )
    cache_file = os.path.abspath(
        os.path.expanduser(
            os.environ.get("CLHUB_AGY_USAGE_CACHE")
            or os.path.join(claude_agy_dir(), "agy_usage_cache.json")
        )
    )
    for path in (snap_file, cache_file):
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            acc = (doc.get("accounts") or {}).get(account_id)
            if isinstance(acc, dict) and isinstance(acc.get("buckets"), dict) and acc["buckets"]:
                ts = float(acc.get("fetched_at") or 0.0)
                if best is None or ts > best_ts:
                    best = acc
                    best_ts = ts
        except Exception:
            continue
    return best


def _ensure_symlink(
    src: str, dst: str, *, replace_empty_file: bool = False
) -> str:
    if not os.path.exists(src):
        return "source_missing"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    src_real = os.path.realpath(src)
    if os.path.islink(dst):
        if os.path.realpath(dst) == src_real:
            return "ok"
        os.unlink(dst)
        os.symlink(src, dst)
        return "updated"
    if os.path.exists(dst):
        if (
            replace_empty_file
            and os.path.isfile(dst)
            and os.path.getsize(dst) == 0
        ):
            os.unlink(dst)
            os.symlink(src, dst)
            return "linked"
        return "preserved_local"
    os.symlink(src, dst)
    return "linked"


def _sync_settings_baseline(host_home: str, acc_home: str) -> str:
    host_settings = os.path.join(host_home, ".gemini", "antigravity-cli", "settings.json")
    acc_settings = os.path.join(acc_home, ".gemini", "antigravity-cli", "settings.json")
    if not os.path.isfile(host_settings):
        return "host_missing"
    try:
        with open(host_settings, "r", encoding="utf-8") as f:
            host_doc = json.load(f)
        if not isinstance(host_doc, dict):
            return "host_invalid"
    except Exception:
        return "host_unreadable"

    acc_doc: Dict[str, Any] = {}
    if os.path.isfile(acc_settings):
        try:
            with open(acc_settings, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                acc_doc = loaded
        except Exception:
            return "isolated_unreadable"

    changed = False
    for key in INHERITED_SCALAR_SETTINGS:
        if key in host_doc and key not in acc_doc:
            acc_doc[key] = host_doc[key]
            changed = True

    if "$schema" in host_doc and "$schema" not in acc_doc:
        acc_doc["$schema"] = host_doc["$schema"]
        changed = True

    # Union trustedWorkspaces
    host_tw = host_doc.get("trustedWorkspaces")
    if isinstance(host_tw, list):
        cur_tw = list(acc_doc.get("trustedWorkspaces") or [])
        seen_tw = set(cur_tw)
        for item in host_tw:
            if isinstance(item, str) and item not in seen_tw:
                cur_tw.append(item)
                seen_tw.add(item)
                changed = True
        if cur_tw and acc_doc.get("trustedWorkspaces") != cur_tw:
            acc_doc["trustedWorkspaces"] = cur_tw

    # Union permissions.allow (non-destructive)
    host_allow = (host_doc.get("permissions") or {}).get("allow")
    if isinstance(host_allow, list) and host_allow:
        perms = dict(acc_doc.get("permissions") or {})
        cur_allow = list(perms.get("allow") or [])
        seen_allow = set(cur_allow)
        for rule in host_allow:
            if isinstance(rule, str) and rule not in seen_allow:
                cur_allow.append(rule)
                seen_allow.add(rule)
                changed = True
        if changed:
            perms["allow"] = cur_allow
            acc_doc["permissions"] = perms

    if not changed and os.path.isfile(acc_settings):
        return "ok"

    _atomic_write_json(acc_settings, acc_doc, mode=0o600)
    return "synced"


def sync_account_env(account_id: str) -> Dict[str, Any]:
    aid = validate_account_id(account_id)
    if aid == "default":
        return {"account": "default", "skipped": True, "reason": "host home"}

    host_home = real_home()
    acc_home = os.path.join(agy_accounts_dir(), aid)
    os.makedirs(acc_home, mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(acc_home, ".gemini", "antigravity-cli"), exist_ok=True)
    os.makedirs(os.path.join(acc_home, ".gemini", "config"), exist_ok=True)
    os.makedirs(os.path.join(acc_home, ".config"), exist_ok=True)
    try:
        os.chmod(agy_accounts_dir(), 0o700)
        os.chmod(acc_home, 0o700)
    except OSError:
        pass

    links: Dict[str, str] = {}
    for rel, replace_empty in SHARED_ENV_LINKS:
        src = os.path.join(host_home, rel)
        dst = os.path.join(acc_home, rel)
        links[rel] = _ensure_symlink(src, dst, replace_empty_file=replace_empty)

    settings_status = _sync_settings_baseline(host_home, acc_home)
    return {
        "account": aid,
        "home": acc_home,
        "skipped": False,
        "links": links,
        "settings": settings_status,
    }


def check_env_sync(account: Dict[str, Any]) -> List[str]:
    """Return list of missing/unlinked shared items for an isolated account."""
    if not account.get("isolated"):
        return []
    host_home = real_home()
    acc_home = account["home"]
    issues: List[str] = []
    for rel, _ in SHARED_ENV_LINKS:
        src = os.path.join(host_home, rel)
        dst = os.path.join(acc_home, rel)
        if not os.path.exists(src):
            continue
        if not os.path.islink(dst) or os.path.realpath(dst) != os.path.realpath(src):
            issues.append(rel)
    return issues


def _min_remaining_fraction(usage: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(usage, dict):
        return None
    buckets = usage.get("buckets") or {}
    vals: List[float] = []
    for key in ("gemini-5h", "gemini-weekly"):
        b = buckets.get(key)
        if isinstance(b, dict) and not b.get("disabled"):
            vals.append(float(b.get("remaining_fraction", 0.0)))
    if not vals:
        for b in buckets.values():
            if isinstance(b, dict) and not b.get("disabled"):
                vals.append(float(b.get("remaining_fraction", 0.0)))
    return min(vals) if vals else None


def pick_account(
    requested: str = "auto",
    *,
    live_probe: bool = False,
    ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
) -> Tuple[Dict[str, Any], str]:
    accounts = discover_accounts(include_uninitialized=True)
    by_id = {a["id"]: a for a in accounts}

    req = (requested or "auto").strip()
    if req.lower() != "auto":
        if req not in by_id:
            known = ", ".join(by_id.keys())
            raise ValueError(f"Unknown AGY account '{req}'. Known accounts: {known}")
        acc = by_id[req]
        reason = "explicit"
        if acc["disabled"]:
            reason = "explicit (disabled in metadata)"
        return acc, reason

    candidates = [a for a in accounts if a["initialized"] and not a["disabled"]]
    if not candidates:
        candidates = [a for a in accounts if a["initialized"]]
    if not candidates:
        return by_id["default"], "fallback-default (no initialized account found)"

    cooldowns = read_quota_cooldowns()
    agy_bin = agy_bin_path()
    try:
        from clhub_bridge.agy_rotation import get_active_waterline_fraction

        waterline_frac = get_active_waterline_fraction("gemini", default=0.05)
    except Exception:
        waterline_frac = 0.05
    scored: List[Tuple[Tuple[int, int, int, float, int], Dict[str, Any], Optional[float]]] = []

    for idx, acc in enumerate(candidates):
        aid = acc["id"]
        usage = read_cached_usage(aid)
        if live_probe and os.path.exists(agy_bin):
            probed = get_cached_or_probe_usage(
                aid, agy_bin, acc["home"], ttl_seconds=ttl_seconds
            )
            if probed:
                usage = probed
        min_rem = _min_remaining_fraction(usage)
        # Only count Gemini-family cooldowns as blocking default native agy selection,
        # so an unrelated 3p (Claude/GPT) bucket cooldown does not falsely mark a
        # healthy Gemini account as cooling.
        acc_cds = cooldowns.get(aid) or {}
        gemini_cooling = [
            m for m in acc_cds.keys() if not m.lower().startswith(("claude-", "gpt-"))
        ]
        cooling = 1 if gemini_cooling else 0
        waterline_low = 1 if (min_rem is not None and min_rem <= waterline_frac) else 0
        pref_rank = 0 if acc["preferred"] else 1
        rem_score = -min_rem if min_rem is not None else 1.0
        scored.append(((cooling, waterline_low, pref_rank, rem_score, idx), acc, min_rem))

    scored.sort(key=lambda item: item[0])
    best_key, best_acc, best_rem = scored[0]
    cooling, waterline_low, pref_rank, _, _ = best_key
    reasons: List[str] = []
    if pref_rank == 0 and cooling == 0 and waterline_low == 0:
        reasons.append("preferred")
    elif cooling == 0 and waterline_low == 0:
        reasons.append("healthy-alternate")
    elif cooling == 1:
        reasons.append("all-cooling-fallback")
    else:
        reasons.append("low-quota-fallback")
    if best_rem is not None:
        reasons.append(f"min_rem={int(round(best_rem * 100))}%")
    return best_acc, ", ".join(reasons)


def build_session_settings_json(statusline_script: str) -> str:
    payload = {
        "statusLine": {
            "type": "command",
            "command": f'bash "{os.path.abspath(statusline_script)}"',
            "enabled": True,
            "padding": 0,
            "stack_with_default": True,
        }
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _dir_size_and_count(path: str) -> Tuple[int, int]:
    total = 0
    count = 0
    if not os.path.isdir(path):
        return 0, 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, count


def _direct_entry_count(path: str) -> int:
    if not os.path.isdir(path):
        return 0
    try:
        with os.scandir(path) as it:
            return sum(1 for e in it if not e.name.startswith("."))
    except OSError:
        return 0


def measure_account_disk(home_dir: str) -> Dict[str, Any]:
    cli_dir = os.path.join(home_dir, ".gemini", "antigravity-cli")
    if not os.path.isdir(cli_dir):
        return {
            "total_bytes": 0,
            "db_bytes": 0,
            "conversations_count": 0,
            "brain_count": 0,
            "log_count": 0,
            "log_bytes": 0,
            "bloat_warning": False,
        }
    total_bytes, _ = _dir_size_and_count(cli_dir)
    db_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        p = os.path.join(cli_dir, f"conversation_summaries.db{suffix}")
        try:
            if os.path.isfile(p) and not os.path.islink(p):
                db_bytes += os.path.getsize(p)
        except OSError:
            pass
    conv_count = _direct_entry_count(os.path.join(cli_dir, "conversations"))
    brain_count = _direct_entry_count(os.path.join(cli_dir, "brain"))
    log_bytes, log_count = _dir_size_and_count(os.path.join(cli_dir, "log"))
    bloat = (
        total_bytes >= BLOAT_BYTES_THRESHOLD
        or conv_count >= BLOAT_CONV_COUNT_THRESHOLD
        or log_count >= BLOAT_LOG_COUNT_THRESHOLD
    )
    return {
        "total_bytes": total_bytes,
        "db_bytes": db_bytes,
        "conversations_count": conv_count,
        "brain_count": brain_count,
        "log_count": log_count,
        "log_bytes": log_bytes,
        "bloat_warning": bloat,
    }


def format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(val)}B"
            return f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{val:.1f}GB"


def doctor_accounts(*, live: bool = True, ttl_seconds: int = 60) -> Dict[str, Any]:
    accounts = discover_accounts(include_uninitialized=True)
    cooldowns = read_quota_cooldowns()
    agy_bin = agy_bin_path()
    reports: List[Dict[str, Any]] = []

    for acc in accounts:
        aid = acc["id"]
        env_issues = check_env_sync(acc)
        disk = measure_account_disk(acc["home"])
        cd = cooldowns.get(aid) or {}

        usage: Optional[Dict[str, Any]] = None
        live_status = "SKIPPED"
        if not acc["initialized"]:
            live_status = "NOT_INITIALIZED"
        elif live and os.path.exists(agy_bin):
            usage = get_cached_or_probe_usage(
                aid, agy_bin, acc["home"], ttl_seconds=ttl_seconds
            )
            live_status = "LIVE" if usage else "NEEDS_AUTH_OR_UNAVAILABLE"
        else:
            usage = read_cached_usage(aid)
            live_status = "CACHED" if usage else "NO_CACHE"

        warnings: List[str] = []
        if not acc["initialized"]:
            warnings.append("账号尚未完成登录初始化（运行 clhub agy-login）")
        if acc["disabled"]:
            warnings.append("账号已被手动停用")
        if env_issues:
            warnings.append(
                f"隔离环境缺少 {len(env_issues)} 项共享配置（运行 clhub agy-sync {aid}）"
            )
        if disk["bloat_warning"]:
            warnings.append(
                f"磁盘偏大 ({format_bytes(disk['total_bytes'])}, {disk['conversations_count']} 会话, {disk['log_count']} 日志; 可运行 clhub agy-clean {aid})"
            )
        if live_status == "NEEDS_AUTH_OR_UNAVAILABLE":
            warnings.append("实时 /usage 探测失败（检查代理或重新登录）")
        if cd:
            warnings.append(f"{len(cd)} 个模型冷却中")

        if acc["disabled"]:
            health = "DISABLED"
        elif not acc["initialized"] or live_status == "NEEDS_AUTH_OR_UNAVAILABLE":
            health = "ERROR"
        elif warnings:
            health = "WARN"
        else:
            health = "OK"

        reports.append(
            {
                "id": aid,
                "home": acc["home"],
                "isolated": acc["isolated"],
                "preferred": acc["preferred"],
                "disabled": acc["disabled"],
                "note": acc["note"],
                "initialized": acc["initialized"],
                "health": health,
                "live_status": live_status,
                "usage_summary": format_usage_summary(usage) if usage else None,
                "usage": usage,
                "cooldown_models": sorted(cd.keys()),
                "env_sync_issues": env_issues,
                "disk": disk,
                "warnings": warnings,
            }
        )

    return {
        "checked_at": int(time.time()),
        "accounts_dir": agy_accounts_dir(),
        "preferred": read_preferred_account() or "default",
        "accounts": reports,
    }


def clean_account(
    account_id: str,
    *,
    older_than: str = "7d",
    keep_recent: int = 20,
    logs_days: Optional[int] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    accounts = {a["id"]: a for a in discover_accounts(include_uninitialized=True)}
    if account_id not in accounts:
        raise ValueError(f"Unknown AGY account '{account_id}'.")
    acc = accounts[account_id]
    before = measure_account_disk(acc["home"])

    agy_bin = agy_bin_path()
    cmd = [
        agy_bin,
        "conversations",
        "clean",
        "--older-than",
        older_than,
        "--keep-recent",
        str(max(0, int(keep_recent))),
    ]
    cmd.append("--yes" if apply else "--dry-run")

    env = os.environ.copy()
    if acc["isolated"]:
        env["HOME"] = acc["home"]
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"

    conv_rc = 0
    conv_out = ""
    conv_err = ""
    if os.path.exists(agy_bin) and acc["initialized"]:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        conv_rc = proc.returncode
        conv_out = proc.stdout.strip()
        conv_err = proc.stderr.strip()
    else:
        conv_out = "skipped (account not initialized or agy binary missing)"

    # Optional old CLI log cleanup (only cli-*.log files, never symlinks/tokens)
    logs_matched = 0
    logs_bytes = 0
    logs_deleted = 0
    if logs_days is not None and logs_days >= 0:
        log_dir = os.path.join(acc["home"], ".gemini", "antigravity-cli", "log")
        cutoff = time.time() - (logs_days * 86400)
        if os.path.isdir(log_dir):
            try:
                with os.scandir(log_dir) as it:
                    for entry in it:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        if not entry.name.startswith("cli-") or not entry.name.endswith(".log"):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime < cutoff:
                            logs_matched += 1
                            logs_bytes += st.st_size
                            if apply:
                                try:
                                    os.unlink(entry.path)
                                    logs_deleted += 1
                                except OSError:
                                    pass
            except OSError:
                pass

    after = measure_account_disk(acc["home"]) if apply else before
    return {
        "account": account_id,
        "apply": apply,
        "older_than": older_than,
        "keep_recent": keep_recent,
        "conversations_rc": conv_rc,
        "conversations_output": conv_out,
        "conversations_stderr": conv_err,
        "logs_days": logs_days,
        "logs_matched": logs_matched,
        "logs_bytes": logs_bytes,
        "logs_deleted": logs_deleted,
        "disk_before": before,
        "disk_after": after,
        "reclaimed_bytes": max(0, before["total_bytes"] - after["total_bytes"]),
    }


def _print_accounts_table(report: Dict[str, Any], *, verbose_doctor: bool = False) -> None:
    print(f"AGY 账号总览 (首选: {report['preferred']})")
    for acc in report["accounts"]:
        star = "*" if acc["preferred"] else " "
        note = f" ({acc['note']})" if acc["note"] else ""
        disk = acc["disk"]
        disk_str = (
            f"{format_bytes(disk['total_bytes'])} / {disk['conversations_count']}会话"
            f" (db {format_bytes(disk['db_bytes'])})"
        )
        usage_str = acc["usage_summary"] or acc["live_status"]
        print(f" {star} {acc['id']:<12}{note:<14} [{acc['health']:<8}]  {usage_str}  |  {disk_str}")
        if verbose_doctor and acc["warnings"]:
            for w in acc["warnings"]:
                print(f"     ! {w}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agy_accounts")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list")
    p_list.add_argument("--no-live", action="store_true")
    p_list.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--no-live", action="store_true")
    p_doc.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("sync")
    p_sync.add_argument("target", nargs="?", default="all")
    p_sync.add_argument("--json", action="store_true")

    p_note = sub.add_parser("note")
    p_note.add_argument("account")
    p_note.add_argument("text", nargs="*")
    p_note.add_argument("--clear", action="store_true")
    p_note.add_argument("--disable", action="store_true")
    p_note.add_argument("--enable", action="store_true")

    p_pick = sub.add_parser("pick")
    p_pick.add_argument("target", nargs="?", default="auto")
    p_pick.add_argument("--live", action="store_true")
    p_pick.add_argument("--statusline-script", default="")

    p_clean = sub.add_parser("clean")
    p_clean.add_argument("target", nargs="?", default="all")
    p_clean.add_argument("--older-than", default="7d")
    p_clean.add_argument("--keep-recent", type=int, default=20)
    p_clean.add_argument("--logs-days", type=int, default=None)
    p_clean.add_argument("--yes", "--apply", dest="apply", action="store_true")
    p_clean.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    if args.cmd in ("list", "doctor"):
        rep = doctor_accounts(live=not args.no_live)
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            _print_accounts_table(rep, verbose_doctor=(args.cmd == "doctor"))
        return 0

    if args.cmd == "sync":
        if args.target == "all":
            targets = [a["id"] for a in discover_accounts() if a["isolated"]]
        else:
            targets = [validate_account_id(args.target)]
        results = [sync_account_env(t) for t in targets]
        if args.json:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        else:
            if not results:
                print("没有可同步的隔离账号（先用 clhub agy-login <账号名> 添加）。")
            for r in results:
                if r.get("skipped"):
                    print(f"  - {r['account']}: skipped ({r.get('reason')})")
                else:
                    linked = sum(1 for v in r["links"].values() if v in ("linked", "updated"))
                    ok = sum(1 for v in r["links"].values() if v == "ok")
                    print(
                        f"  - {r['account']}: 共享环境已就绪 (新增/更新 {linked} 项, 已对齐 {ok} 项, settings={r['settings']})"
                    )
        return 0

    if args.cmd == "note":
        disabled_opt: Optional[bool] = None
        if args.disable and args.enable:
            print("Cannot specify both --disable and --enable", file=sys.stderr)
            return 2
        if args.disable:
            disabled_opt = True
        elif args.enable:
            disabled_opt = False
        text = " ".join(args.text).strip() if args.text else None
        entry = update_account_meta(
            args.account,
            note=text,
            clear_note=args.clear,
            disabled=disabled_opt,
        )
        print(json.dumps({"account": args.account, **entry}, ensure_ascii=False))
        return 0

    if args.cmd == "pick":
        acc, reason = pick_account(args.target, live_probe=args.live)
        out: Dict[str, Any] = {
            "id": acc["id"],
            "home": acc["home"],
            "isolated": acc["isolated"],
            "note": acc["note"],
            "disabled": acc["disabled"],
            "reason": reason,
        }
        if args.statusline_script:
            out["settings_json"] = build_session_settings_json(args.statusline_script)
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.cmd == "clean":
        if args.target == "all":
            targets = [a["id"] for a in discover_accounts(include_uninitialized=True)]
        else:
            targets = [validate_account_id(args.target)]
        results = [
            clean_account(
                t,
                older_than=args.older_than,
                keep_recent=args.keep_recent,
                logs_days=args.logs_days,
                apply=args.apply,
            )
            for t in targets
        ]
        if args.json:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        else:
            mode = "执行清理" if args.apply else "预览模式（加 --yes 才会真正删除）"
            print(f"AGY 账号清理 · {mode}")
            for r in results:
                b = r["disk_before"]
                a = r["disk_after"]
                print(
                    f"\n[{r['account']}] 清理前 {format_bytes(b['total_bytes'])} "
                    f"({b['conversations_count']} 会话, {b['log_count']} 日志)"
                )
                if r["conversations_output"]:
                    for line in r["conversations_output"].splitlines()[:8]:
                        print(f"  {line}")
                if r["logs_days"] is not None:
                    action_word = "已删" if r["apply"] else "待删"
                    print(
                        f"  旧日志 (>{r['logs_days']}天): {action_word} {r['logs_deleted'] if r['apply'] else r['logs_matched']} 个 ({format_bytes(r['logs_bytes'])})"
                    )
                if r["apply"]:
                    print(
                        f"  清理后 {format_bytes(a['total_bytes'])}（释放 {format_bytes(r['reclaimed_bytes'])}）"
                    )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
