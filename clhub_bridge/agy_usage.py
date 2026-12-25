"""Compliant AGY quota probe via official `agy --print /usage --output-format json` (P0-4).

Strictly never reads OAuth tokens, Keychain entries, or private Google endpoints.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CACHE_TTL_SECONDS = 60
DEFAULT_WATERLINE = 0.01  # <= 1% treated as exhausted safety waterline


def parse_iso_epoch(iso_str: Optional[str]) -> Optional[float]:
    if not iso_str or not isinstance(iso_str, str):
        return None
    s = iso_str.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def parse_usage_json(raw_stdout: str) -> Optional[Dict[str, Any]]:
    """Parse stdout from `agy --print /usage --output-format json` into normalized buckets."""
    text = (raw_stdout or "").strip()
    if not text:
        return None
    # Locate JSON object even if proxy/init warnings precede stdout
    start = text.find("{")
    if start < 0:
        return None
    try:
        doc = json.loads(text[start:])
    except json.JSONDecodeError:
        return None

    cmd = doc.get("command") or {}
    data = cmd.get("data") or {}
    groups = data.get("groups") or []
    if not isinstance(groups, list) or not groups:
        return None

    buckets: Dict[str, Dict[str, Any]] = {}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        for b in grp.get("buckets") or []:
            if not isinstance(b, dict) or not b.get("id"):
                continue
            bid = str(b["id"])
            reset_time = b.get("reset_time")
            buckets[bid] = {
                "id": bid,
                "group": grp.get("name", ""),
                "window": b.get("window", ""),
                "remaining_fraction": float(b.get("remaining_fraction", 0.0)),
                "disabled": bool(b.get("disabled", False)),
                "reset_time": reset_time,
                "reset_epoch": parse_iso_epoch(reset_time),
                "description": b.get("description", ""),
            }
    return {"fetched_at": time.time(), "buckets": buckets} if buckets else None


def _is_auth_required(stdout: str, stderr: str) -> bool:
    combined = f"{stdout or ''}\n{stderr or ''}".lower()
    return (
        "authentication required" in combined
        or "please visit the url to log in" in combined
        or "accounts.google.com/o/oauth2/auth" in combined
    )


def probe_account_usage(
    agy_bin: str,
    account_home: Optional[str] = None,
    *,
    timeout: float = 15.0,
) -> Optional[Dict[str, Any]]:
    """Run official `agy --print /usage --output-format json` with 3P Gemini API env stripped."""
    env = os.environ.copy()
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_GEMINI_BASE_URL", None)
    env.pop("GOOGLE_API_KEY", None)
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    if account_home:
        env["HOME"] = account_home
    cmd = [agy_bin, "--print", "/usage", "--output-format", "json"]
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None
    parsed = parse_usage_json(proc.stdout)
    if parsed is not None:
        return parsed
    if _is_auth_required(proc.stdout, getattr(proc, "stderr", "")):
        return {
            "fetched_at": time.time(),
            "buckets": {},
            "status": "needs_auth",
            "error": "Authentication required",
        }
    return None


def _usage_cache_path(cache_path: Optional[str] = None) -> str:
    return os.path.abspath(
        cache_path
        or os.environ.get("CLHUB_AGY_USAGE_CACHE")
        or os.path.expanduser("~/.claude-agy/agy_usage_cache.json")
    )


def get_cached_or_probe_usage(
    account_id: str,
    agy_bin: str,
    account_home: Optional[str] = None,
    *,
    ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
    cache_path: Optional[str] = None,
    force_refresh: bool = False,
    timeout: float = 15.0,
) -> Optional[Dict[str, Any]]:
    path = _usage_cache_path(cache_path)
    doc: Dict[str, Any] = {"accounts": {}}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("accounts"), dict):
                    doc = loaded
        except Exception:
            doc = {"accounts": {}}

    now = time.time()
    cached = doc["accounts"].get(account_id)
    if (
        not force_refresh
        and isinstance(cached, dict)
        and isinstance(cached.get("fetched_at"), (int, float))
        and (now - cached["fetched_at"]) < max(0, ttl_seconds)
    ):
        return cached

    fresh = probe_account_usage(agy_bin, account_home, timeout=timeout)
    if fresh is None:
        return cached if isinstance(cached, dict) else None

    doc["accounts"][account_id] = fresh
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".agy-usage-", dir=parent)
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        pass
    try:
        from clhub_bridge.agy_rotation import upsert_snapshot_account

        upsert_snapshot_account(account_id, fresh, source="agy-usage-probe")
    except Exception:
        pass
    return fresh


def model_usage_group(agy_model: str) -> str:
    low = (agy_model or "").lower()
    if low.startswith(("claude-", "gpt-")):
        return "3p"
    return "gemini"


def bucket_status_for_model(
    usage: Optional[Dict[str, Any]],
    agy_model: str,
    *,
    waterline: float = DEFAULT_WATERLINE,
) -> Tuple[bool, Optional[float], Optional[float], Optional[float], Optional[str]]:
    """Evaluate whether the model's AGY bucket group is exhausted (<= waterline).

    Returns (exhausted, rem_5h, rem_weekly, reset_epoch, reset_iso).
    """
    if not isinstance(usage, dict):
        return False, None, None, None, None
    buckets = usage.get("buckets") or {}
    grp = model_usage_group(agy_model)
    b5 = buckets.get(f"{grp}-5h")
    bw = buckets.get(f"{grp}-weekly")

    rem_5h = None if not b5 or b5.get("disabled") else float(b5.get("remaining_fraction", 0.0))
    rem_wk = None if not bw or bw.get("disabled") else float(bw.get("remaining_fraction", 0.0))

    if rem_wk is not None and rem_wk <= waterline:
        return True, rem_5h, rem_wk, bw.get("reset_epoch"), bw.get("reset_time")
    if rem_5h is not None and rem_5h <= waterline:
        return True, rem_5h, rem_wk, b5.get("reset_epoch"), b5.get("reset_time")
    return False, rem_5h, rem_wk, None, None


def format_usage_summary(usage: Optional[Dict[str, Any]]) -> str:
    if not isinstance(usage, dict) or not usage.get("buckets"):
        return "usage=unavailable"
    buckets = usage["buckets"]
    parts: List[str] = []
    for key, label in (
        ("gemini-5h", "gem5h"),
        ("gemini-weekly", "gemWk"),
        ("3p-5h", "3p5h"),
        ("3p-weekly", "3pWk"),
    ):
        b = buckets.get(key)
        if not b:
            continue
        if b.get("disabled"):
            parts.append(f"{label}=disabled")
        else:
            pct = int(round(float(b.get("remaining_fraction", 0.0)) * 100))
            reset = b.get("reset_time") or ""
            suffix = f"@{reset[11:16]}Z" if len(reset) >= 16 and pct <= 5 else ""
            parts.append(f"{label}={pct}%{suffix}")
    return " ".join(parts) if parts else "usage=unavailable"
