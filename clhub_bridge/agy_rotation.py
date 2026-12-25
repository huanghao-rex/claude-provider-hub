"""Unified AGY usage snapshot and Claudepot-inspired auto-rotation engine (P1).

Components:
- Unified snapshot store: `~/.claude-agy/usage-snapshot.json` (mode 0600, atomic write)
- Rotation rules schema + validation: `~/.claude-agy/rotation-rules.json`
- Pure evaluator: `evaluate_rotation(...)` (no I/O, deterministic)
- Per-rule circuit breaker: `~/.claude-agy/rotation-breaker.json`
- Ring-buffer audit log: `~/.claude-agy/rotation-audit.json` (max 200 entries)
- Orchestrator: applies `auto` rules or queues `confirm` recommendations safely.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from clhub_bridge.agy_accounts import (
    agy_bin_path,
    claude_agy_dir,
    discover_accounts,
    preferred_account_path,
    read_cached_usage,
    read_preferred_account,
    read_quota_cooldowns,
    validate_account_id,
)
from clhub_bridge.agy_usage import (
    DEFAULT_CACHE_TTL_SECONDS,
    format_usage_summary,
    get_cached_or_probe_usage,
)

SNAPSHOT_SCHEMA_VERSION = 1
RULES_SCHEMA_VERSION = 1
AUDIT_SCHEMA_VERSION = 1
BREAKER_SCHEMA_VERSION = 1

MAX_AUDIT_ENTRIES = 200
DEFAULT_BREAKER_THRESHOLD = 3
DEFAULT_BREAKER_OPEN_SECS = 900  # 15 minutes
DEFAULT_SNAPSHOT_TTL_SECS = 300  # 5 minutes

VALID_GROUPS = frozenset({"gemini", "3p", "any"})
VALID_WINDOWS = frozenset({"5h", "weekly", "any"})
VALID_SELECTORS = frozenset({"fullest", "explicit"})
VALID_MODES = frozenset({"confirm", "auto"})


def snapshot_path() -> str:
    env = os.environ.get("CLHUB_AGY_SNAPSHOT_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "usage-snapshot.json")


def rules_path() -> str:
    env = os.environ.get("CLHUB_AGY_ROTATION_RULES_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "rotation-rules.json")


def audit_path() -> str:
    env = os.environ.get("CLHUB_AGY_ROTATION_AUDIT_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "rotation-audit.json")


def breaker_path() -> str:
    env = os.environ.get("CLHUB_AGY_ROTATION_BREAKER_FILE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(claude_agy_dir(), "rotation-breaker.json")


def _atomic_write_json(path: str, data: Dict[str, Any], mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agy-p1-", dir=parent)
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


def _atomic_write_text(path: str, text: str, mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agy-pref-", dir=parent)
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _bucket_pct(buckets: Dict[str, Any], key: str) -> Optional[int]:
    b = buckets.get(key)
    if not isinstance(b, dict) or b.get("disabled"):
        return None
    frac = b.get("remaining_fraction")
    if not isinstance(frac, (int, float)):
        return None
    return max(0, min(100, int(round(float(frac) * 100))))


def _group_min_pct(buckets: Dict[str, Any], group: str, window: str = "any") -> Optional[int]:
    keys: List[str] = []
    groups = ("gemini", "3p") if group == "any" else (group,)
    windows = ("5h", "weekly") if window == "any" else (window,)
    for g in groups:
        for w in windows:
            keys.append(f"{g}-{w}")
    vals = [p for k in keys for p in (_bucket_pct(buckets, k),) if p is not None]
    return min(vals) if vals else None


# ---------------------------------------------------------------------------
# Unified Usage Snapshot (~/.claude-agy/usage-snapshot.json)
# ---------------------------------------------------------------------------


def build_account_snapshot_entry(
    acc: Dict[str, Any],
    usage: Optional[Dict[str, Any]],
    cooldowns: Dict[str, float],
    *,
    now: float,
    ttl_secs: int = DEFAULT_SNAPSHOT_TTL_SECS,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    buckets = (usage.get("buckets") or {}) if isinstance(usage, dict) else {}
    usage_status = str(usage.get("status") or "").lower() if isinstance(usage, dict) else ""
    usage_error = str(usage.get("error") or "").strip() if isinstance(usage, dict) else ""
    effective_error = error or usage_error or None
    fetched_at = (
        float(usage.get("fetched_at", now))
        if isinstance(usage, dict) and isinstance(usage.get("fetched_at"), (int, float))
        else now
    )
    if not acc.get("initialized"):
        status = "not_initialized"
    elif buckets:
        status = "ok"
    elif usage_status == "needs_auth":
        status = "needs_auth"
        if not effective_error:
            effective_error = "Authentication required"
    elif effective_error:
        status = "error"
    else:
        status = "unavailable"

    return {
        "id": acc["id"],
        "preferred": bool(acc.get("preferred", False)),
        "disabled": bool(acc.get("disabled", False)),
        "note": str(acc.get("note") or ""),
        "status": status,
        "fetched_at": int(fetched_at),
        "ttl_secs": int(ttl_secs),
        "buckets": buckets,
        "summary": format_usage_summary(usage) if buckets else None,
        "gemini_5h_pct": _bucket_pct(buckets, "gemini-5h"),
        "gemini_weekly_pct": _bucket_pct(buckets, "gemini-weekly"),
        "3p_5h_pct": _bucket_pct(buckets, "3p-5h"),
        "3p_weekly_pct": _bucket_pct(buckets, "3p-weekly"),
        "cooldowns": cooldowns,
        **({"error": effective_error} if effective_error else {}),
    }


def load_snapshot() -> Optional[Dict[str, Any]]:
    doc = _load_json(snapshot_path())
    if not doc or not isinstance(doc.get("accounts"), dict):
        return None
    return doc


def upsert_snapshot_account(
    account_id: str,
    usage: Dict[str, Any],
    *,
    source: str = "clhub",
    ttl_secs: int = DEFAULT_SNAPSHOT_TTL_SECS,
) -> Dict[str, Any]:
    """Update a single account in usage-snapshot.json without probing other accounts."""
    now = time.time()
    existing = load_snapshot() or {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "accounts": {},
    }
    accounts_map = dict(existing.get("accounts") or {})
    discovered = {a["id"]: a for a in discover_accounts(include_uninitialized=True)}
    acc = discovered.get(
        account_id,
        {
            "id": account_id,
            "initialized": True,
            "preferred": account_id == (read_preferred_account() or "default"),
            "disabled": False,
            "note": "",
        },
    )
    cds = read_quota_cooldowns().get(account_id) or {}
    accounts_map[account_id] = build_account_snapshot_entry(
        acc,
        usage,
        cds,
        now=now,
        ttl_secs=ttl_secs,
        error=(usage.get("error") if isinstance(usage, dict) else None),
    )
    out = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "written_at": int(now),
        "ttl_secs": int(ttl_secs),
        "source": source,
        "preferred": read_preferred_account() or "default",
        "accounts": accounts_map,
    }
    _atomic_write_json(snapshot_path(), out, mode=0o600)
    return out


def refresh_snapshot(
    *,
    live: bool = True,
    force: bool = False,
    ttl_secs: int = DEFAULT_SNAPSHOT_TTL_SECS,
    source: str = "clhub",
) -> Dict[str, Any]:
    """Refresh unified usage-snapshot.json across all discovered AGY accounts."""
    now = time.time()
    accounts = discover_accounts(include_uninitialized=True)
    cooldowns = read_quota_cooldowns()
    agy_bin = agy_bin_path()
    entries: Dict[str, Any] = {}

    for acc in accounts:
        aid = acc["id"]
        usage: Optional[Dict[str, Any]] = None
        err: Optional[str] = None
        if acc["initialized"]:
            if live and os.path.exists(agy_bin):
                usage = get_cached_or_probe_usage(
                    aid,
                    agy_bin,
                    acc["home"],
                    ttl_seconds=0 if force else min(ttl_secs, DEFAULT_CACHE_TTL_SECONDS),
                    force_refresh=force,
                )
                if usage is None:
                    err = "live /usage probe returned no data"
            else:
                usage = read_cached_usage(aid)
        entries[aid] = build_account_snapshot_entry(
            acc,
            usage,
            cooldowns.get(aid) or {},
            now=now,
            ttl_secs=ttl_secs,
            error=err,
        )

    doc = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "written_at": int(now),
        "ttl_secs": int(ttl_secs),
        "source": source,
        "preferred": read_preferred_account() or "default",
        "accounts": entries,
    }
    _atomic_write_json(snapshot_path(), doc, mode=0o600)
    return doc


# ---------------------------------------------------------------------------
# Rotation Rules, Audit Log, and Circuit Breaker Stores
# ---------------------------------------------------------------------------


def default_rules_doc(
    *, mode: str = "confirm", threshold: int = 15
) -> Dict[str, Any]:
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode '{mode}', expected confirm or auto")
    t = max(1, min(95, int(threshold)))
    target_min = min(99, t + 10)
    return {
        "schema_version": RULES_SCHEMA_VERSION,
        "rules": [
            {
                "id": "gemini-low-watermark",
                "enabled": True,
                "group": "gemini",
                "window": "any",
                "trigger_remaining_lte": t,
                "target_remaining_gte": target_min,
                "selector": "fullest",
                "mode": mode,
                "guards": {
                    "cooldown_secs": 300,
                    "max_swaps_per_hour": 6,
                    "min_margin_pct": 10,
                },
            }
        ],
    }


def validate_rules_doc(doc: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    if not isinstance(doc, dict):
        return ["rules document must be a JSON object"]
    ver = doc.get("schema_version", RULES_SCHEMA_VERSION)
    if ver != RULES_SCHEMA_VERSION:
        errors.append(f"unsupported schema_version: {ver}")
    rules = doc.get("rules")
    if not isinstance(rules, list):
        return errors + ["'rules' must be a list"]
    seen_ids = set()
    for idx, r in enumerate(rules):
        if not isinstance(r, dict):
            errors.append(f"rule[{idx}] must be an object")
            continue
        rid = str(r.get("id") or "").strip()
        if not rid:
            errors.append(f"rule[{idx}] missing non-empty 'id'")
        elif rid in seen_ids:
            errors.append(f"duplicate rule id '{rid}'")
        else:
            seen_ids.add(rid)
        if r.get("group", "gemini") not in VALID_GROUPS:
            errors.append(f"rule '{rid}' invalid group '{r.get('group')}'")
        if r.get("window", "any") not in VALID_WINDOWS:
            errors.append(f"rule '{rid}' invalid window '{r.get('window')}'")
        if r.get("selector", "fullest") not in VALID_SELECTORS:
            errors.append(f"rule '{rid}' invalid selector '{r.get('selector')}'")
        if r.get("selector") == "explicit" and not str(r.get("target_account") or "").strip():
            errors.append(f"rule '{rid}' explicit selector requires 'target_account'")
        if r.get("mode", "confirm") not in VALID_MODES:
            errors.append(f"rule '{rid}' invalid mode '{r.get('mode')}'")
        trig = r.get("trigger_remaining_lte")
        if not isinstance(trig, int) or isinstance(trig, bool) or not (0 <= trig <= 100):
            errors.append(f"rule '{rid}' trigger_remaining_lte must be int 0..100")
        tfloor = r.get("target_remaining_gte", 20)
        if not isinstance(tfloor, int) or isinstance(tfloor, bool) or not (0 <= tfloor <= 100):
            errors.append(f"rule '{rid}' target_remaining_gte must be int 0..100")
    return errors


def load_rules() -> Dict[str, Any]:
    doc = _load_json(rules_path())
    if not doc:
        return {"schema_version": RULES_SCHEMA_VERSION, "rules": []}
    if validate_rules_doc(doc):
        return {"schema_version": RULES_SCHEMA_VERSION, "rules": []}
    return doc


def save_rules(doc: Dict[str, Any]) -> None:
    errs = validate_rules_doc(doc)
    if errs:
        raise ValueError("; ".join(errs))
    _atomic_write_json(rules_path(), doc, mode=0o600)


def load_audit() -> Dict[str, Any]:
    doc = _load_json(audit_path())
    if doc and isinstance(doc.get("entries"), list):
        return doc
    return {"schema_version": AUDIT_SCHEMA_VERSION, "entries": []}


def append_audit(entry: Dict[str, Any]) -> Dict[str, Any]:
    doc = load_audit()
    entries = list(doc.get("entries") or [])
    entries.append(entry)
    if len(entries) > MAX_AUDIT_ENTRIES:
        entries = entries[-MAX_AUDIT_ENTRIES:]
    doc = {"schema_version": AUDIT_SCHEMA_VERSION, "entries": entries}
    _atomic_write_json(audit_path(), doc, mode=0o600)
    return doc


def load_breaker() -> Dict[str, Any]:
    doc = _load_json(breaker_path())
    if doc and isinstance(doc.get("rules"), dict):
        return doc
    return {"schema_version": BREAKER_SCHEMA_VERSION, "rules": {}}


def save_breaker(doc: Dict[str, Any]) -> None:
    _atomic_write_json(breaker_path(), doc, mode=0o600)


def record_breaker_failure(
    rule_id: str,
    error_msg: str,
    *,
    now: Optional[float] = None,
    threshold: int = DEFAULT_BREAKER_THRESHOLD,
    open_secs: int = DEFAULT_BREAKER_OPEN_SECS,
) -> Dict[str, Any]:
    ts = int(now if now is not None else time.time())
    doc = load_breaker()
    rules_map = dict(doc.get("rules") or {})
    entry = dict(rules_map.get(rule_id) or {})
    fails = int(entry.get("consecutive_failures", 0)) + 1
    entry["consecutive_failures"] = fails
    entry["last_error"] = str(error_msg)[:300]
    entry["last_failure_at"] = ts
    if fails >= threshold:
        entry["opened_until"] = ts + int(open_secs)
    rules_map[rule_id] = entry
    doc["rules"] = rules_map
    save_breaker(doc)
    return entry


def record_breaker_success(rule_id: str) -> None:
    doc = load_breaker()
    rules_map = dict(doc.get("rules") or {})
    if rule_id in rules_map:
        rules_map.pop(rule_id, None)
        doc["rules"] = rules_map
        save_breaker(doc)


def reset_breaker(rule_id: Optional[str] = None) -> Dict[str, Any]:
    doc = load_breaker()
    if rule_id:
        rules_map = dict(doc.get("rules") or {})
        rules_map.pop(rule_id, None)
        doc["rules"] = rules_map
    else:
        doc["rules"] = {}
    save_breaker(doc)
    return doc


# ---------------------------------------------------------------------------
# Pure Rotation Evaluator (No I/O, deterministic)
# ---------------------------------------------------------------------------


def _account_has_group_cooldown(
    acc_snap: Dict[str, Any], group: str, now: float
) -> bool:
    cds = acc_snap.get("cooldowns") or {}
    if not isinstance(cds, dict):
        return False
    for mid, reset_at in cds.items():
        if not isinstance(reset_at, (int, float)) or reset_at <= now:
            continue
        is_3p = str(mid).lower().startswith(("claude-", "gpt-"))
        if group == "any":
            return True
        if group == "3p" and is_3p:
            return True
        if group == "gemini" and not is_3p:
            return True
    return False


def evaluate_rotation(
    rules_doc: Dict[str, Any],
    snapshot_doc: Optional[Dict[str, Any]],
    active_account: str,
    audit_doc: Optional[Dict[str, Any]] = None,
    breaker_doc: Optional[Dict[str, Any]] = None,
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Pure evaluation: maps (rules, snapshot, active, audit, breaker, now) -> decisions."""
    ts = float(now if now is not None else time.time())
    accounts = (snapshot_doc or {}).get("accounts") or {}
    audit_entries = (audit_doc or {}).get("entries") or []
    breaker_rules = (breaker_doc or {}).get("rules") or {}

    decisions: List[Dict[str, Any]] = []
    if active_account not in accounts:
        return {
            "evaluated_at": int(ts),
            "active_account": active_account,
            "decisions": [],
            "recommendation": None,
            "note": f"active account '{active_account}' absent from snapshot",
        }

    active_snap = accounts[active_account]

    for rule in (rules_doc or {}).get("rules") or []:
        rid = str(rule.get("id") or "")
        if not rule.get("enabled", True):
            decisions.append({"rule_id": rid, "status": "skipped", "reason": "disabled"})
            continue

        # 1. Circuit breaker gate
        b_entry = breaker_rules.get(rid) or {}
        opened_until = b_entry.get("opened_until", 0)
        if isinstance(opened_until, (int, float)) and opened_until > ts:
            decisions.append(
                {
                    "rule_id": rid,
                    "status": "breaker_open",
                    "reason": f"breaker open until {int(opened_until)} ({int(opened_until - ts)}s left)",
                }
            )
            continue

        group = rule.get("group", "gemini")
        window = rule.get("window", "any")
        trig_lte = int(rule.get("trigger_remaining_lte", 15))
        target_gte = int(rule.get("target_remaining_gte", 25))
        selector = rule.get("selector", "fullest")
        mode = rule.get("mode", "confirm")
        guards = rule.get("guards") or {}
        cooldown_secs = int(guards.get("cooldown_secs", 300))
        max_per_hour = int(guards.get("max_swaps_per_hour", 6))
        min_margin = int(guards.get("min_margin_pct", 10))

        # 2. Check trigger on active account
        active_buckets = active_snap.get("buckets") or {}
        active_rem = _group_min_pct(active_buckets, group, window)
        active_cooling = _account_has_group_cooldown(active_snap, group, ts)

        triggered = False
        trigger_detail = ""
        if active_cooling:
            triggered = True
            trigger_detail = f"{active_account} {group} cooling"
            if active_rem is None:
                active_rem = 0
        elif active_rem is not None and active_rem <= trig_lte:
            triggered = True
            trigger_detail = f"{active_account} {group}/{window}={active_rem}% <= {trig_lte}%"

        if not triggered:
            decisions.append(
                {
                    "rule_id": rid,
                    "status": "ok",
                    "reason": f"{active_account} {group}/{window}={active_rem}% > {trig_lte}%",
                }
            )
            continue

        # 3. Audit-based anti-flap guards (cooldown & max swaps/hr)
        recent_swaps = [
            e
            for e in audit_entries
            if isinstance(e, dict)
            and e.get("outcome") == "swapped"
            and isinstance(e.get("timestamp"), (int, float))
        ]
        rule_swaps = [e for e in recent_swaps if e.get("rule_id") == rid]
        if rule_swaps:
            last_ts = max(float(e["timestamp"]) for e in rule_swaps)
            if (ts - last_ts) < cooldown_secs:
                rem_cd = int(cooldown_secs - (ts - last_ts))
                decisions.append(
                    {
                        "rule_id": rid,
                        "status": "skipped_guard",
                        "reason": f"rule cooldown active ({rem_cd}s remaining)",
                    }
                )
                continue
        swaps_last_hour = [e for e in recent_swaps if (ts - float(e["timestamp"])) < 3600]
        if len(swaps_last_hour) >= max_per_hour:
            decisions.append(
                {
                    "rule_id": rid,
                    "status": "skipped_guard",
                    "reason": f"hourly swap cap reached ({len(swaps_last_hour)}/{max_per_hour})",
                }
            )
            continue

        # 4. Select candidate target account
        candidates: List[Tuple[int, str]] = []
        for cid, csnap in sorted(accounts.items()):
            if cid == active_account:
                continue
            if csnap.get("disabled"):
                continue
            if csnap.get("status") != "ok":
                continue
            if _account_has_group_cooldown(csnap, group, ts):
                continue
            if selector == "explicit" and cid != rule.get("target_account"):
                continue
            crem = _group_min_pct(csnap.get("buckets") or {}, group, window)
            if crem is None:
                continue
            if crem < target_gte:
                continue
            if active_rem is not None and not active_cooling and (crem - active_rem) < min_margin:
                continue
            candidates.append((crem, cid))

        if not candidates:
            decisions.append(
                {
                    "rule_id": rid,
                    "status": "no_candidate",
                    "reason": f"{trigger_detail}; no healthy target >= {target_gte}% (margin +{min_margin}%)",
                }
            )
            continue

        # Fullest candidate wins; alphabetical tie-break
        candidates.sort(key=lambda item: (-item[0], item[1]))
        target_rem, target_id = candidates[0]
        decisions.append(
            {
                "rule_id": rid,
                "status": "pending_swap",
                "mode": mode,
                "from_account": active_account,
                "to_account": target_id,
                "from_remaining_pct": active_rem,
                "to_remaining_pct": target_rem,
                "group": group,
                "window": window,
                "reason": f"{trigger_detail} -> {target_id} ({target_rem}%)",
            }
        )

    recommendation = next((d for d in decisions if d.get("status") == "pending_swap"), None)
    return {
        "evaluated_at": int(ts),
        "active_account": active_account,
        "decisions": decisions,
        "recommendation": recommendation,
    }


def apply_preferred_swap(target_account: str) -> None:
    aid = validate_account_id(target_account)
    known = {a["id"] for a in discover_accounts(include_uninitialized=True)}
    if aid not in known:
        raise ValueError(f"target account '{aid}' not found")
    _atomic_write_text(preferred_account_path(), f"{aid}\n", mode=0o600)


def run_rotation_cycle(
    *,
    refresh: bool = False,
    force_apply: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate rules and execute auto swaps (or confirm swaps when force_apply=True)."""
    ts = float(now if now is not None else time.time())
    snap = refresh_snapshot(live=True) if refresh else load_snapshot()
    if snap is None:
        snap = refresh_snapshot(live=False)

    rules_doc = load_rules()
    audit_doc = load_audit()
    breaker_doc = load_breaker()
    active = read_preferred_account() or "default"

    eval_res = evaluate_rotation(
        rules_doc, snap, active, audit_doc, breaker_doc, now=ts
    )
    rec = eval_res.get("recommendation")
    action_taken = "none"

    if rec:
        rid = rec["rule_id"]
        should_swap = force_apply or (rec.get("mode") == "auto")
        if should_swap:
            try:
                apply_preferred_swap(rec["to_account"])
                record_breaker_success(rid)
                action_taken = "swapped"
                append_audit(
                    {
                        "timestamp": int(ts),
                        "rule_id": rid,
                        "mode": "confirmed" if force_apply and rec.get("mode") == "confirm" else rec.get("mode"),
                        "from_account": rec["from_account"],
                        "to_account": rec["to_account"],
                        "from_remaining_pct": rec.get("from_remaining_pct"),
                        "to_remaining_pct": rec.get("to_remaining_pct"),
                        "reason": rec["reason"],
                        "outcome": "swapped",
                    }
                )
                # Keep snapshot preferred field aligned immediately
                snap["preferred"] = rec["to_account"]
                for aid, entry in (snap.get("accounts") or {}).items():
                    if isinstance(entry, dict):
                        entry["preferred"] = aid == rec["to_account"]
                _atomic_write_json(snapshot_path(), snap, mode=0o600)
            except Exception as err:
                record_breaker_failure(rid, str(err), now=ts)
                action_taken = "error"
                append_audit(
                    {
                        "timestamp": int(ts),
                        "rule_id": rid,
                        "mode": rec.get("mode"),
                        "from_account": rec["from_account"],
                        "to_account": rec["to_account"],
                        "reason": f"{rec['reason']} (error: {err})",
                        "outcome": "error",
                    }
                )
        else:
            action_taken = "pending_confirm"
            append_audit(
                {
                    "timestamp": int(ts),
                    "rule_id": rid,
                    "mode": "confirm",
                    "from_account": rec["from_account"],
                    "to_account": rec["to_account"],
                    "from_remaining_pct": rec.get("from_remaining_pct"),
                    "to_remaining_pct": rec.get("to_remaining_pct"),
                    "reason": rec["reason"],
                    "outcome": "pending_confirm",
                }
            )

    eval_res["action_taken"] = action_taken
    return eval_res


def get_active_waterline_fraction(group: str = "gemini", default: float = 0.05) -> float:
    """Return configured trigger fraction (0..1) from enabled rotation rules, else default."""
    doc = load_rules()
    matched: List[int] = []
    for r in doc.get("rules") or []:
        if not isinstance(r, dict) or not r.get("enabled", True):
            continue
        rg = r.get("group", "gemini")
        if rg in (group, "any"):
            trig = r.get("trigger_remaining_lte")
            if isinstance(trig, int) and 0 <= trig <= 100:
                matched.append(trig)
    if not matched:
        return default
    return max(matched) / 100.0


def set_rule_mode(mode: str, *, rule_id: Optional[str] = None) -> Dict[str, Any]:
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode '{mode}', expected confirm or auto")
    doc = load_rules()
    if not doc.get("rules"):
        doc = default_rules_doc(mode=mode)
    else:
        changed = False
        for r in doc["rules"]:
            if rule_id is None or r.get("id") == rule_id:
                r["mode"] = mode
                changed = True
        if not changed:
            raise ValueError(f"Rule '{rule_id}' not found")
    save_rules(doc)
    return doc


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _fmt_ts(ts: Any) -> str:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agy_rotation")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("action", nargs="?", default="show", choices=["show", "refresh"])
    p_snap.add_argument("--force", action="store_true")
    p_snap.add_argument("--no-live", action="store_true")
    p_snap.add_argument("--json", action="store_true")

    p_init = sub.add_parser("init")
    p_init.add_argument("--mode", default="confirm", choices=["confirm", "auto"])
    p_init.add_argument("--threshold", type=int, default=15)
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status")
    p_status.add_argument("--json", action="store_true")

    p_eval = sub.add_parser("eval")
    p_eval.add_argument("--refresh", action="store_true")
    p_eval.add_argument("--json", action="store_true")

    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--refresh", action="store_true")
    p_apply.add_argument("--json", action="store_true")

    p_mode = sub.add_parser("mode")
    p_mode.add_argument("new_mode", choices=["confirm", "auto"])
    p_mode.add_argument("--rule", default=None)

    p_audit = sub.add_parser("audit")
    p_audit.add_argument("--limit", type=int, default=20)
    p_audit.add_argument("--json", action="store_true")

    p_rb = sub.add_parser("reset-breaker")
    p_rb.add_argument("--rule", default=None)

    args = parser.parse_args(argv)

    if args.cmd == "snapshot":
        if args.action == "refresh":
            doc = refresh_snapshot(live=not args.no_live, force=args.force)
        else:
            doc = load_snapshot() or refresh_snapshot(live=False)
        if args.json:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            print(
                f"AGY 统一余量快照 ({snapshot_path()})\n"
                f"更新时间: {_fmt_ts(doc.get('written_at'))} | 首选账号: {doc.get('preferred')}"
            )
            for aid, a in (doc.get("accounts") or {}).items():
                star = "*" if a.get("preferred") else " "
                note = f" ({a['note']})" if a.get("note") else ""
                print(
                    f" {star} {aid:<12}{note:<12} [{a.get('status'):<11}]  "
                    f"{a.get('summary') or '-'}  (fetched {_fmt_ts(a.get('fetched_at'))})"
                )
        return 0

    if args.cmd == "init":
        if os.path.exists(rules_path()) and not args.force:
            doc = load_rules()
            if args.json:
                print(json.dumps({"created": False, "path": rules_path(), "rules": doc}, indent=2, ensure_ascii=False))
            else:
                print(f"轮换规则已存在：{rules_path()}（加 --force 可重置为默认模板）")
            return 0
        doc = default_rules_doc(mode=args.mode, threshold=args.threshold)
        save_rules(doc)
        if args.json:
            print(json.dumps({"created": True, "path": rules_path(), "rules": doc}, indent=2, ensure_ascii=False))
        else:
            print(
                f"已创建轮换规则：{rules_path()}\n"
                f"  默认规则: gemini-low-watermark | 阈值 <= {args.threshold}% | 模式: {args.mode}"
            )
        return 0

    if args.cmd == "status":
        rules_doc = load_rules()
        snap = load_snapshot() or refresh_snapshot(live=False)
        audit_doc = load_audit()
        breaker_doc = load_breaker()
        active = read_preferred_account() or "default"
        ev = evaluate_rotation(rules_doc, snap, active, audit_doc, breaker_doc)
        payload = {
            "rules_file": rules_path(),
            "snapshot_file": snapshot_path(),
            "preferred": active,
            "rules": rules_doc.get("rules") or [],
            "breaker": breaker_doc.get("rules") or {},
            "evaluation": ev,
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"AGY 轮换状态 | 当前首选: {active} | 规则数: {len(payload['rules'])}")
            for r in payload["rules"]:
                en = "ON " if r.get("enabled", True) else "OFF"
                print(
                    f"  - [{en}] {r['id']} | {r.get('group')}/{r.get('window')} <= {r.get('trigger_remaining_lte')}% "
                    f"-> >= {r.get('target_remaining_gte')}% ({r.get('selector')}, mode={r.get('mode')})"
                )
            rec = ev.get("recommendation")
            if rec:
                print(
                    f"  >> 待切建议: {rec['from_account']} -> {rec['to_account']} ({rec['reason']})"
                    + ("  [运行 clhub agy-rotate apply 确认切换]" if rec.get("mode") == "confirm" else "")
                )
            else:
                print("  >> 当前无需切号")
        return 0

    if args.cmd in ("eval", "apply"):
        res = run_rotation_cycle(
            refresh=args.refresh,
            force_apply=(args.cmd == "apply"),
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            act = res.get("action_taken")
            rec = res.get("recommendation")
            if act == "swapped" and rec:
                print(f"已切换首选账号: {rec['from_account']} -> {rec['to_account']} ({rec['reason']})")
            elif act == "pending_confirm" and rec:
                print(
                    f"建议切换首选账号（当前为 confirm 模式，尚未自动切）:\n"
                    f"  {rec['from_account']} -> {rec['to_account']} ({rec['reason']})\n"
                    f"  执行 `clhub agy-rotate apply` 立即生效，或 `clhub agy-rotate mode auto` 开启全自动。"
                )
            elif act == "error":
                print("切号执行失败，已记入熔断器与审计日志（clhub agy-rotate audit 查看）。", file=sys.stderr)
                return 1
            else:
                print(f"评估完成：当前首选 {res.get('active_account')} 无需切换。")
                for d in res.get("decisions") or []:
                    print(f"  - {d.get('rule_id')}: {d.get('status')} ({d.get('reason')})")
        return 0

    if args.cmd == "mode":
        doc = set_rule_mode(args.new_mode, rule_id=args.rule)
        print(f"已将轮换模式设为 {args.new_mode}（共 {len(doc.get('rules') or [])} 条规则）。")
        return 0

    if args.cmd == "audit":
        doc = load_audit()
        entries = list(doc.get("entries") or [])[-max(1, args.limit):]
        if args.json:
            print(json.dumps({"entries": entries}, indent=2, ensure_ascii=False))
        else:
            if not entries:
                print("暂无轮换审计记录。")
            for e in reversed(entries):
                print(
                    f"  {_fmt_ts(e.get('timestamp'))} | [{e.get('outcome'):<15}] "
                    f"{e.get('from_account')} -> {e.get('to_account')} | rule={e.get('rule_id')} | {e.get('reason')}"
                )
        return 0

    if args.cmd == "reset-breaker":
        reset_breaker(args.rule)
        print("已重置轮换熔断器。" if not args.rule else f"已重置规则 {args.rule} 的熔断器。")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
