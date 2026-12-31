#!/usr/bin/env python3
"""
clhub bridge - Universal Multi-Provider Gateway Daemon for Anthropic Claude Code CLI.
Bridges Claude Code to Google Antigravity (AGY), OpenAI Codex, DeepSeek, xAI Grok,
Zhipu z.ai, Alibaba Qwen, Moonshot Kimi, Xiaomi MiMo, MiniMax, and Local Ollama.
"""

import sys
import os
import json
import re
import uuid
import time
import argparse
import atexit
import subprocess
import socket
import signal
import select
import selectors
import threading
import tempfile
import shutil
import shlex
import fcntl
import hashlib
import hmac
import urllib.parse
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

try:
    import model_sync
except ImportError:
    model_sync = None

from clhub_bridge.tool_args import (
    extract_tool_calls_balanced,
    find_tool_call_close,
    parse_tool_call_json,
    repair_tool_json,
)
from clhub_bridge.transformers import (
    OpenAIToAnthropicSSETranslator,
    anthropic_to_openai_chat as _modular_anthropic_to_openai_chat,
    canonicalize_tools,
    estimate_request_tokens,
    estimate_tokens,
    openai_response_to_anthropic,
    rectify_anthropic_payload,
    request_has_multimodal,
)
from clhub_bridge.router import SessionUsageLRU, extract_session_id, route_request
from clhub_bridge.breaker import (
    CircuitBreaker,
    ErrorKind,
    classify_upstream_error,
    plan_fallback_chain,
)
from clhub_bridge.agy_usage import (
    bucket_status_for_model,
    get_cached_or_probe_usage,
    model_usage_group,
)
from clhub_bridge.telemetry import AnthropicSSEUsageTap, UsageTelemetry
from clhub_bridge.upstream import (
    UpstreamOpenError,
    UpstreamRetryPolicy,
    UpstreamRetryStats,
    open_upstream_with_retry,
)
from clhub_bridge.ingress import (
    AnthropicToOpenAIChatSSETranslator,
    AnthropicToOpenAIResponsesSSETranslator,
    anthropic_to_openai_chat_response,
    anthropic_to_openai_responses_response,
    extract_request_context,
    normalize_model_name,
    openai_chat_to_anthropic,
    openai_responses_to_anthropic,
    parse_ingress_route,
)
from clhub_bridge.ledger import format_export_rows, get_ledger, parse_since_duration
from clhub_bridge.budget import (
    VALID_ACTIONS,
    ZERO_COST_PROVIDERS,
    collect_budget_status,
    evaluate_budget,
    load_budget_config,
    save_budget_config,
)
from clhub_bridge.alerts import emit_alert
from clhub_bridge.dashboard import (
    DASHBOARD_SECURITY_HEADERS,
    collect_dashboard_payload,
    get_dashboard_icon_bytes,
    normalize_window,
    render_dashboard_html,
)
from clhub_bridge.ping import ping_providers
from clhub_bridge.endpoints import apply_endpoint_overrides

SESSION_USAGE_LRU = SessionUsageLRU(max_size=100)
TELEMETRY = UsageTelemetry()
UPSTREAM_RETRY_STATS = UpstreamRetryStats()


def get_circuit_breaker():
    return CircuitBreaker(
        state_path=os.environ.get("CLHUB_BREAKER_STATE_FILE")
        or os.path.expanduser("~/.claude-agy/breaker.json")
    )

DEFAULT_PORT = 58488
DEFAULT_MODEL = "gemini-helium-high"
DEEPSEEK_CONTEXT = 1_000_000
DEEPSEEK_CONTEXT_RESERVE = 32_768
OMITTED_TOOL_OUTPUT = "[Historical tool output omitted by clhub to fit the fallback context window.]"
AGY_BIN = os.path.expanduser("~/.local/bin/agy")
DEFAULT_AGY_BIN = AGY_BIN
PROVIDERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "providers.json")
TOKEN_FILE = os.path.expanduser("~/.claude-agy/bridge_token")
def compute_bridge_fingerprint(bridge_path=__file__):
    """Hash bridge.py plus clhub_bridge/*.py and model_sync.py when present."""
    abs_path = os.path.abspath(bridge_path)
    base_dir = os.path.dirname(abs_path)
    extra_files = []
    pkg_dir = os.path.join(base_dir, "clhub_bridge")
    if os.path.isdir(pkg_dir):
        for fname in sorted(os.listdir(pkg_dir)):
            if fname.endswith(".py"):
                extra_files.append((f"clhub_bridge/{fname}", os.path.join(pkg_dir, fname)))
    ms_path = os.path.join(base_dir, "model_sync.py")
    if os.path.isfile(ms_path):
        extra_files.append(("model_sync.py", ms_path))
    with open(abs_path, "rb") as f:
        bridge_bytes = f.read()
    if not extra_files:
        return hashlib.sha256(bridge_bytes).hexdigest()
    h = hashlib.sha256()
    h.update(b"bridge.py\0")
    h.update(bridge_bytes)
    for rel, path in extra_files:
        h.update(b"\0" + rel.encode("utf-8") + b"\0")
        with open(path, "rb") as f:
            h.update(f.read())
    return h.hexdigest()


BRIDGE_FINGERPRINT = compute_bridge_fingerprint(__file__)

HUD_SCHEMA_VERSION = 2
FULL_BRIDGE_MODE = "full_bridge"
FULL_BRIDGE_CAPABILITIES = [
    "quota_probes",
    "burn_rate",
    "ledger_readonly",
    "control_mutations",
]


def read_bridge_version():
    ver_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    try:
        with open(ver_path, "r", encoding="utf-8") as f:
            val = f.read().strip()
            if val:
                return val
    except OSError:
        pass
    return "3.0"


def build_full_hud_snapshot(active_requests=0):
    """Assemble a Schema v2 HUD snapshot enriched with live full-bridge runtime state."""
    ver = read_bridge_version()
    ledger = get_ledger()
    base_state = os.path.dirname(os.path.abspath(quota_state_path()))
    budget_raw = collect_budget_status(ledger=ledger)
    breaker_raw = get_circuit_breaker().snapshot()
    try:
        import sidecar_server as _sidecar
        snap = _sidecar.collect_hud_snapshot(
            version=ver,
            state_dir=_sidecar.Path(base_state),
            ledger_path=_sidecar.Path(ledger.db_path),
            budget_status=budget_raw,
            breakers_snapshot=breaker_raw,
        )
    except Exception:
        snap = {
            "schema_version": HUD_SCHEMA_VERSION,
            "generated_at": time.time(),
            "kernel": {},
            "providers": [],
            "burn_rate": {
                "active_rate_per_hour": 0.0,
                "rate_15m_per_hour": 0.0,
                "rate_60m_per_hour": 0.0,
                "status": "idle",
                "overall_cache_hit_percent": None,
                "total_requests_24h": 0,
                "top_projects_24h": [],
                "spike": None,
            },
            "budget": {},
            "breakers": {},
        }

    wp_stats = WARM_POOL.stats()
    snap["schema_version"] = HUD_SCHEMA_VERSION
    snap["generated_at"] = time.time()
    snap["kernel"] = {
        "mode": FULL_BRIDGE_MODE,
        "pid": os.getpid(),
        "version": ver,
        "active_requests": int(active_requests or 0),
        "warm_pool_hit_rate": float(wp_stats.get("hit_rate") or 0.0),
        "capabilities": list(FULL_BRIDGE_CAPABILITIES),
    }

    raw_warn = budget_raw.get("warn_pct")
    snap["budget"] = {
        "active": bool(budget_raw.get("active", False)),
        "daily_usd": budget_raw.get("daily_usd"),
        "daily_spent_24h_usd": float(budget_raw.get("daily_spent_24h_usd") or 0.0),
        "daily_warning": bool(budget_raw.get("daily_warning", False)),
        "daily_exceeded": bool(budget_raw.get("daily_exceeded", False)),
        "action": str(budget_raw.get("action") or "downgrade"),
        "warn_pct": int(round(float(raw_warn if raw_warn is not None else 80))),
    }

    snap["breakers"] = {
        "open_count": int(breaker_raw.get("open_count") or 0),
        "open_providers": list(breaker_raw.get("open_providers") or []),
        "providers": dict(breaker_raw.get("providers") or {}),
    }
    return snap

# Map standard Claude models to AGY models
AGY_MODEL_MAP = {
    # Direct Gemini models
    "gemini-3.8-flash": "gemini-3.8-flash-high",
    "gemini-3.8-flash-high": "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium": "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low": "gemini-3.8-flash-low",
    "gemini-4-neon": "gemini-4-neon-high",
    "gemini-4-neon-high": "gemini-4-neon-high",
    "gemini-4-neon-medium": "gemini-4-neon-medium",
    "gemini-4-neon-low": "gemini-4-neon-low",
    "gemini-4-neon-xhigh": "gemini-4-neon-xhigh",
    "gemini-4-carbon": "gemini-4-carbon-medium",
    "gemini-4-carbon-high": "gemini-4-carbon-high",
    "gemini-4-carbon-medium": "gemini-4-carbon-medium",
    "gemini-4-carbon-low": "gemini-4-carbon-low",
    "gemini-helium": "gemini-helium-high",
    "gemini-helium-xhigh": "gemini-helium-xhigh",
    "gemini-helium-high": "gemini-helium-high",
    "gemini-helium-medium": "gemini-helium-medium",
    "gemini-helium-low": "gemini-helium-low",
    "gemini-4-hydrogen": "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-high": "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium": "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low": "gemini-4-hydrogen-low",
    "gemini-4-hydrogen-xhigh": "gemini-4-hydrogen-xhigh",
    "gemini-4-argon": "gemini-4-argon-high",
    "gemini-4-argon-high": "gemini-4-argon-high",
    "gemini-4-argon-medium": "gemini-4-argon-medium",
    "gemini-4-argon-low": "gemini-4-argon-low",
    "gemini-pro-orchestrator": "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-neon": "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator-argon": "gemini-pro-orchestrator-argon",
    "gemini-pro-orchestrator-g1-pro": "gemini-pro-orchestrator-argon",
    # Direct Antigravity Claude / OSS models
    "claude-sonnet-5-5": "claude-sonnet-5-5-high",
    "claude-sonnet-5-5-high": "claude-sonnet-5-5-high",
    "claude-sonnet-5-5-medium": "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-low": "claude-sonnet-5-5-low",
    "claude-opus-5-5": "claude-opus-5-5-high",
    "claude-opus-5-5-high": "claude-opus-5-5-high",
    "claude-opus-5-5-medium": "claude-opus-5-5-medium",
    "claude-opus-5-5-low": "claude-opus-5-5-low",
    "gpt-oss-120b": "gpt-oss-120b-medium",
    "gpt-oss-120b-medium": "gpt-oss-120b-medium",
    # Claude aliases & compatibility mapping
    "claude-sonnet-4-6": "gemini-4-carbon-medium",
    "claude-3-7-sonnet": "gemini-4-carbon-medium",
    "claude-3-5-sonnet": "gemini-3.8-flash-high",
    "claude-3-5-sonnet-20241022": "gemini-3.8-flash-high",
    "claude-opus-4-6": "gemini-helium-high",
    "claude-opus-4-6-thinking": "gemini-helium-high",
    "claude-3-opus": "gemini-helium-high",
    "claude-3-opus-20240229": "gemini-helium-high",
    "claude-haiku-4-5": "gemini-3.8-flash-medium",
    "claude-haiku-4-5-20251001": "gemini-3.8-flash-medium",
    "claude-3-haiku-20240307": "gemini-3.8-flash-medium",
}

AGY_NO_EFFORT_MODELS = {
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator-argon",
    "gemini-pro-orchestrator-g1-pro",
}

def get_or_create_bridge_token():
    os.makedirs(os.path.dirname(TOKEN_FILE), mode=0o700, exist_ok=True)
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                t = f.read().strip()
                if len(t) >= 16:
                    return t
        except Exception:
            pass
    token = f"clhub_tok_{uuid.uuid4().hex}"
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    return token

def load_providers():
    if os.path.exists(PROVIDERS_FILE):
        try:
            with open(PROVIDERS_FILE, "r", encoding="utf-8") as f:
                providers = json.load(f).get("providers", [])
                return apply_endpoint_overrides(providers)
        except Exception:
            pass
    return []

def get_provider(provider_id):
    for p in load_providers():
        if p.get("id") == provider_id or p.get("alias") == provider_id:
            return p
    return None

def get_provider_key(provider, auth_header=None):
    bridge_token = get_or_create_bridge_token()
    # If client passed an actual token in Authorization header
    if auth_header:
        token = auth_header.replace("Bearer ", "").strip()
        if token and token != bridge_token and not token.startswith("clhub-") and not token.startswith("clagy-"):
            return token
    # Check env vars
    key_env = provider.get("key_env")
    if key_env and os.environ.get(key_env):
        return os.environ.get(key_env)
    alt_env = provider.get("alt_env")
    if alt_env and os.environ.get(alt_env):
        return os.environ.get(alt_env)
    # Check stored key file ~/.config/clhub/keys/<provider_id> first
    key_file = os.path.expanduser(f"~/.config/clhub/keys/{provider.get('id')}")
    if os.path.exists(key_file) and os.path.getsize(key_file) > 0:
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                k = f.read().strip()
                if k:
                    return k
        except Exception:
            pass
    # Fallback to ~/.config/clagy/keys/<provider_id>
    old_key_file = os.path.expanduser(f"~/.config/clagy/keys/{provider.get('id')}")
    if os.path.exists(old_key_file) and os.path.getsize(old_key_file) > 0:
        try:
            with open(old_key_file, "r", encoding="utf-8") as f:
                k = f.read().strip()
                if k:
                    return k
        except Exception:
            pass
    return None

def resolve_agy_model(requested_model):
    if not requested_model or not isinstance(requested_model, str):
        raise ValueError("Model name must be a non-empty string")
    key = requested_model.strip()
    base_key = re.sub(r'\[\w+\]$', '', key)
    candidates = [key, base_key]
    if base_key.endswith("-thinking"):
        candidates.append(base_key[:-9])
    for candidate in candidates:
        if candidate in AGY_MODEL_MAP:
            return AGY_MODEL_MAP[candidate]
    agy_provider = get_provider("agy")
    configured_models = set(agy_provider.get("models", [])) if agy_provider else set()
    if model_sync is not None:
        configured_models.update(model_sync.get_provider_models("agy", registry_path=PROVIDERS_FILE))
    for candidate in candidates:
        if candidate in configured_models:
            return candidate
    if key.startswith("gemini-"):
        return key
    raise ValueError(f"Unknown or unsupported model '{requested_model}' for Google Antigravity bridge")

def parse_quota_reset_seconds(text):
    """Extract the reset duration from an Antigravity quota error."""
    m = re.search(r"Resets in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", text or "")
    if not m or not any(m.groups()):
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds

def describe_agy_failure(stderr_text, model, returncode):
    """Translate agy subprocess failures into actionable HTTP errors.

    Antigravity reports quota exhaustion as a 429 inside the CLI output; without
    this translation the bridge surfaced it as a generic 502 subprocess error and
    hid the reset time from the user.
    """
    raw = (stderr_text or "").strip()
    payload = {}
    m = re.search(r"AGY_ERROR:\s*(\{[^\n]*\})", raw)
    if m:
        try:
            payload = json.loads(m.group(1))
        except Exception:
            payload = {}

    code = payload.get("error_code")
    try:
        status = int(code)
    except (TypeError, ValueError):
        status = 502

    if status == 429 or "RESOURCE_EXHAUSTED" in raw or "quota reached" in raw.lower():
        status = 429
        detail = payload.get("short_error") or next(iter(raw.splitlines()), "quota exceeded")
        reset_seconds = parse_quota_reset_seconds(raw)
        reset_at = ""
        if reset_seconds is not None:
            reset_at = time.strftime(" (~%Y-%m-%d %H:%M %Z)", time.localtime(time.time() + reset_seconds))
        return status, (
            f"Antigravity quota exhausted (HTTP 429) for model '{model}': {detail}{reset_at} "
            "Wait until the reset, or explicitly select another available model with /model. "
            "The bridge will not silently change models."
        )

    if not raw:
        raw = "Execution failed"
    return status, f"Antigravity subprocess exited with code {returncode}: {raw[:1000]}"


class AgyFailure(Exception):
    def __init__(self, status, message, retry_after=None, hard_quota=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.hard_quota = hard_quota


class PrestreamFailure(Exception):
    """Upstream gave up before any byte reached the client.

    Auto-chain mode raises this instead of writing an HTTP error so the same
    request can be retried on the next provider. Never raised after response
    headers are sent: at that point failover would corrupt the stream.
    """

    def __init__(self, status, err_type, message, retry_after=None, should_retry=None):
        super().__init__(message)
        self.status = status
        self.err_type = err_type
        self.message = message
        self.retry_after = retry_after
        self.should_retry = should_retry


def agy_accounts_dir():
    return os.environ.get("CLHUB_AGY_ACCOUNTS_DIR", os.path.expanduser("~/.clhub-agy-accounts"))


def preferred_account_path():
    return os.environ.get("CLHUB_AGY_PREFERRED_FILE", os.path.expanduser("~/.claude-agy/preferred_account"))


AGY_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def read_preferred_agy_account():
    try:
        with open(preferred_account_path(), "r", encoding="utf-8") as f:
            val = f.read().strip()
            return val or None
    except OSError:
        return None


def write_preferred_agy_account(account_id):
    if not isinstance(account_id, str):
        raise ValueError("account_id must be a string")
    normalized = account_id.strip()
    if not AGY_ACCOUNT_ID_RE.match(normalized):
        raise ValueError(f"Invalid AGY account_id '{account_id}'")
    previous = read_preferred_agy_account()
    path = os.path.abspath(preferred_account_path())
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".preferred-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(normalized + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return previous, normalized


def get_agy_accounts():
    """Return ordered enabled AGY accounts: preferred first (if present), then default and others."""
    accounts = [{"id": "default", "home": None}]
    base = agy_accounts_dir()
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            if name.startswith("."):
                continue
            acc_home = os.path.join(base, name)
            cli_dir = os.path.join(acc_home, ".gemini", "antigravity-cli")
            if os.path.isdir(acc_home) and os.path.isdir(cli_dir):
                accounts.append({"id": name, "home": acc_home})
    meta_file = os.environ.get(
        "CLHUB_AGY_META_FILE",
        os.path.join(os.path.dirname(os.path.abspath(quota_state_path())), "agy_accounts_meta.json"),
    )
    disabled_ids = set()
    try:
        with open(meta_file, "r", encoding="utf-8") as f:
            mdoc = json.load(f)
        if isinstance(mdoc, dict) and isinstance(mdoc.get("accounts"), dict):
            for aid, entry in mdoc["accounts"].items():
                if isinstance(entry, dict) and entry.get("disabled"):
                    disabled_ids.add(str(aid))
    except Exception:
        pass
    if disabled_ids:
        enabled = [a for a in accounts if a["id"] not in disabled_ids]
        if enabled:
            accounts = enabled
    preferred = read_preferred_agy_account()
    if preferred:
        accounts.sort(key=lambda a: (0 if a["id"] == preferred else 1))
    return accounts


def build_agy_env(account):
    env = os.environ.copy()
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    home = account.get("home") if account else None
    if home:
        env["HOME"] = home
    return env


def quota_state_path():
    return os.environ.get("CLHUB_AGY_STATE_FILE", os.path.expanduser("~/.claude-agy/quota.json"))


def _read_quota_doc():
    try:
        with open(quota_state_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"models": {}, "accounts": {}}
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        raise ValueError("Invalid AGY quota state; restore quota.json.bak or inspect quota.json")
    accounts = data.get("accounts")
    if accounts is None:
        accounts = {}
    elif not isinstance(accounts, dict):
        raise ValueError("Invalid AGY quota state; restore quota.json.bak or inspect quota.json")
    return {"models": data["models"], "accounts": accounts}


def read_quota_state(account_id="default"):
    doc = _read_quota_doc()
    if account_id == "default":
        acc = doc["accounts"].get("default")
        return acc if isinstance(acc, dict) else doc["models"]
    acc = doc["accounts"].get(account_id)
    return acc if isinstance(acc, dict) else {}


def cached_quota_failure(model, account_id="default"):
    entry = read_quota_state(account_id).get(model)
    if entry:
        remaining = int(entry["reset_at"] - time.time() + 0.999)
        if remaining > 0:
            reset = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(entry["reset_at"]))
            return AgyFailure(429, f"Antigravity quota exhausted for model '{model}' (account '{account_id}'); resets at {reset}. "
                              "No upstream request was sent. Wait for reset or explicitly choose another model with /model.",
                              remaining, True)
    return None


def quota_entry_recorded_at(model, account_id="default"):
    entry = read_quota_state(account_id).get(model)
    if isinstance(entry, dict):
        rec = entry.get("recorded_at")
        if isinstance(rec, (int, float)):
            return float(rec)
    try:
        return float(os.path.getmtime(quota_state_path()))
    except OSError:
        return 0.0


def remember_quota_failure(model, seconds, account_id="default"):
    """Persist only model/reset time per account, with a lock, backup and atomic replacement."""
    path = os.path.abspath(quota_state_path())
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    lock_fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = _read_quota_doc()
        now = time.time()
        accounts = doc["accounts"]
        for aid in list(accounts.keys()):
            if isinstance(accounts[aid], dict):
                accounts[aid] = {k: v for k, v in accounts[aid].items() if v["reset_at"] > now}
            else:
                del accounts[aid]
        acct_models = accounts.setdefault(account_id, {})
        entry = {"reset_at": now + seconds, "recorded_at": now}
        acct_models[model] = dict(entry)
        if account_id == "default":
            models = {k: v for k, v in doc["models"].items() if v["reset_at"] > now}
            models[model] = dict(entry)
        else:
            models = {k: v for k, v in doc["models"].items() if v["reset_at"] > now}
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
        fd, tmp = tempfile.mkstemp(prefix=".quota-", dir=parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"models": models, "accounts": accounts}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def clear_quota_failure(account_id="default", *, model=None, usage_group=None):
    """Clear stale cooldown entries for an account (and mirrored top-level models for default)."""
    path = os.path.abspath(quota_state_path())
    if not os.path.exists(path):
        return []
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    lock_fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = _read_quota_doc()
        now = time.time()
        accounts = doc["accounts"]
        models = doc["models"]
        cleared = []

        def _matches(m):
            if model and m == model:
                return True
            if usage_group and model_usage_group(m) == usage_group:
                return True
            return False

        acct_models = accounts.get(account_id)
        if isinstance(acct_models, dict):
            new_acct = {}
            for k, v in acct_models.items():
                if not isinstance(v, dict) or v.get("reset_at", 0) <= now or _matches(k):
                    if _matches(k):
                        cleared.append(k)
                else:
                    new_acct[k] = v
            accounts[account_id] = new_acct

        if account_id == "default":
            new_models = {}
            for k, v in models.items():
                if not isinstance(v, dict) or v.get("reset_at", 0) <= now or _matches(k):
                    if _matches(k) and k not in cleared:
                        cleared.append(k)
                else:
                    new_models[k] = v
            models = new_models

        if not cleared:
            return []

        shutil.copy2(path, path + ".bak")
        fd, tmp = tempfile.mkstemp(prefix=".quota-", dir=parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"models": models, "accounts": accounts}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return cleared


def ensure_agy_workspace():
    """Provide an isolated repository root for AGY subprocesses.

    Running agy inside the bridge repository CWD causes it to walk up and load
    parent AGENTS.md rules and inspect repository files via native tools across
    100+ internal steps. Creating a dedicated root with .git and a PreToolUse
    deny hook keeps each turn single-step and prevents cross-workspace leaks.
    """
    base_dir = os.path.dirname(os.path.abspath(quota_state_path()))
    ws_dir = os.path.join(base_dir, "agy_workspace")
    git_dir = os.path.join(ws_dir, ".git")
    agents_dir = os.path.join(ws_dir, ".agents")
    os.makedirs(git_dir, mode=0o700, exist_ok=True)
    os.makedirs(agents_dir, mode=0o700, exist_ok=True)
    hooks_path = os.path.join(agents_dir, "hooks.json")
    deny_payload = json.dumps({
        "decision": "deny",
        "reason": (
            "Native Antigravity tools are disabled in clhub bridge mode. "
            "Do NOT invoke built-in tools (read_file, run_command, etc.). "
            "Output your response or <tool_call> JSON block in plain text and end your turn immediately."
        )
    })
    hooks_cfg = {
        "clhub-disable-native-tools": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"printf '%s\\n' {shlex.quote(deny_payload)}"
                        }
                    ]
                }
            ]
        }
    }
    if not os.path.exists(hooks_path):
        try:
            with open(hooks_path, "w", encoding="utf-8") as f:
                json.dump(hooks_cfg, f, indent=2)
        except OSError:
            pass
    agents_md_path = os.path.join(ws_dir, "AGENTS.md")
    if not os.path.exists(agents_md_path):
        try:
            with open(agents_md_path, "w", encoding="utf-8") as f:
                f.write(
                    "# CLHUB Bridge LLM Backend\n"
                    "- You are acting as the single-turn LLM completion backend for an external Claude Code CLI session.\n"
                    "- NEVER invoke native Antigravity built-in tools (read_file, write_file, edit_file, run_command, manage_task, invoke_subagent, search_web, etc.).\n"
                    "- When calling a host tool from === Available Tools ===, output ONLY the <tool_call> JSON block in plain text and finish your turn immediately.\n"
                )
        except OSError:
            pass
    return ws_dir


def should_use_warm_pool(agy_bin):
    """Enable persistent stream-json reuse for real agy unless explicitly disabled."""
    mode = os.environ.get("CLHUB_AGY_WARM_POOL", "auto").strip().lower()
    if mode in ("0", "false", "off", "no"):
        return False
    if mode in ("1", "true", "on", "yes"):
        return True
    return os.path.realpath(agy_bin) == os.path.realpath(DEFAULT_AGY_BIN)


def _canonical_system_digest(system_prompt):
    if not system_prompt:
        text = ""
    elif isinstance(system_prompt, list):
        text = "\n".join(b.get("text", "") for b in system_prompt if isinstance(b, dict))
    else:
        text = str(system_prompt)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_tools_digest(tools):
    if not tools:
        return hashlib.sha256(b"[]").hexdigest()
    canon = canonicalize_tools(tools)
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _canonicalize_message_content(content):
    if isinstance(content, list):
        parts = []
        for b in content:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "text":
                t = b.get("text", "")
                if t:
                    parts.append(["text", t])
            elif btype == "tool_use":
                parts.append([
                    "tool_use",
                    b.get("name", ""),
                    json.dumps(b.get("input", {}), sort_keys=True, ensure_ascii=False),
                ])
            elif btype == "tool_result":
                val = b.get("content", "")
                if isinstance(val, list):
                    val = "\n".join(item.get("text", "") for item in val if isinstance(item, dict))
                parts.append(["tool_result", b.get("tool_use_id", ""), str(val)])
        return parts
    return str(content)


def _effective_messages(messages):
    """Filter synthetic API Error turns identically to format_anthropic_to_prompt."""
    total = len(messages)
    out = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "assistant" and total > 1:
            if isinstance(content, list):
                text = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
            else:
                text = str(content)
            if text.strip().startswith("API Error: "):
                continue
        out.append(msg)
    return out


def _messages_prefix_digest(messages):
    canon = [
        [m.get("role", "user"), _canonicalize_message_content(m.get("content", ""))]
        for m in messages
    ]
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _assistant_turn_sig_from_output(text_blocks, tool_calls):
    if isinstance(text_blocks, str):
        blocks = [text_blocks]
    else:
        blocks = list(text_blocks or [])
    cleaned_text = "\n".join(t.strip() for t in blocks if t and t.strip())
    tcs = [
        [tc.get("name", ""), json.dumps(tc.get("arguments", {}), sort_keys=True, ensure_ascii=False)]
        for tc in (tool_calls or [])
    ]
    return (cleaned_text, tuple(tuple(x) for x in tcs))


def _assistant_turn_sig_from_message(msg):
    content = msg.get("content", "")
    if isinstance(content, list):
        texts = []
        tcs = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                t = b.get("text", "").strip()
                if t:
                    texts.append(t)
            elif b.get("type") == "tool_use":
                tcs.append([
                    b.get("name", ""),
                    json.dumps(b.get("input", {}), sort_keys=True, ensure_ascii=False),
                ])
        return ("\n".join(texts), tuple(tuple(x) for x in tcs))
    return (str(content).strip(), ())


class WarmAgySession:
    """Persistent stream-json agy child bound to one exact conversation prefix."""

    def __init__(self, key, agy_bin, proc, system_digest, tools_digest):
        self.key = key  # (acct_id, agy_model, cwd)
        self.agy_bin = agy_bin
        self.proc = proc
        self.system_digest = system_digest
        self.tools_digest = tools_digest
        self.msg_count = 0
        self.prefix_digest = ""
        self.last_assistant_sig = None
        self.seen_reminders = set()
        self.stdout_buf = bytearray()
        self.stderr_buf = bytearray()
        self.turns = 0
        self.next_step_base = 0
        self.last_used = time.monotonic()

    def is_alive(self):
        return self.proc is not None and self.proc.poll() is None


class WarmAgyPool:
    """Thread-safe pool of warm agy stream-json processes keyed by exact conversation."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions = []
        self._reaper_started = False
        self._hits = 0
        self._misses_by_reason = {}
        self._evictions_by_reason = {}

    def _ttl(self):
        try:
            return max(10.0, float(os.environ.get("CLHUB_AGY_WARM_TTL", "900")))
        except ValueError:
            return 900.0

    def _max_size(self):
        try:
            return max(1, int(os.environ.get("CLHUB_AGY_MAX_POOL", "6")))
        except ValueError:
            return 6

    def _max_turns(self):
        try:
            return max(1, int(os.environ.get("CLHUB_AGY_MAX_WARM_TURNS", "40")))
        except ValueError:
            return 40

    def _record_miss_locked(self, reason):
        self._misses_by_reason[reason] = self._misses_by_reason.get(reason, 0) + 1

    def _record_evict_locked(self, reason):
        self._evictions_by_reason[reason] = self._evictions_by_reason.get(reason, 0) + 1

    def _start_reaper_locked(self):
        if self._reaper_started:
            return
        self._reaper_started = True
        t = threading.Thread(target=self._reap_loop, daemon=True)
        t.start()

    def _reap_loop(self):
        while True:
            time.sleep(30)
            self.evict_expired()

    def _matches_session(self, sess, key, agy_bin, system_digest, tools_digest, eff_messages, max_turns):
        return (
            sess.key == key
            and os.path.realpath(sess.agy_bin) == os.path.realpath(agy_bin)
            and sess.turns < max_turns
            and sess.system_digest == system_digest
            and sess.tools_digest == tools_digest
            and len(eff_messages) == sess.msg_count + 2
            and eff_messages[sess.msg_count].get("role") == "assistant"
            and _messages_prefix_digest(eff_messages[:sess.msg_count]) == sess.prefix_digest
            and _assistant_turn_sig_from_message(eff_messages[sess.msg_count]) == sess.last_assistant_sig
        )

    def has_matching_session(self, key, agy_bin, system_digest, tools_digest, eff_messages):
        """Read-only check for an existing live warm session matching the exact turn continuation."""
        if not eff_messages or len(eff_messages) < 3 or eff_messages[-1].get("role") != "user":
            return False
        now = time.monotonic()
        ttl = self._ttl()
        max_turns = self._max_turns()
        with self._lock:
            for sess in self._sessions:
                if not sess.is_alive() or (now - sess.last_used) > ttl:
                    continue
                if self._matches_session(sess, key, agy_bin, system_digest, tools_digest, eff_messages, max_turns):
                    return True
        return False

    def evict_expired(self, log_fn=None):
        now = time.monotonic()
        ttl = self._ttl()
        evicted = []
        with self._lock:
            kept = []
            for sess in self._sessions:
                if not sess.is_alive():
                    self._record_evict_locked("error")
                    evicted.append(("error", sess))
                elif (now - sess.last_used) > ttl:
                    self._record_evict_locked("ttl")
                    evicted.append(("ttl", sess))
                else:
                    kept.append(sess)
            self._sessions = kept
        for reason, sess in evicted:
            if log_fn:
                log_fn("warm_evict reason=%s account=%s model=%s", reason, sess.key[0], sess.key[1])
            kill_process_tree(sess.proc)

    def acquire(self, key, agy_bin, system_digest, tools_digest, eff_messages, log_fn=None):
        """Pop an idle warm session matching the exact conversation prefix, or return None."""
        now = time.monotonic()
        ttl = self._ttl()
        max_turns = self._max_turns()
        matched = None
        evicted = []
        miss_reason = None
        pool_size = 0

        with self._lock:
            live = []
            saw_expired_same_key = False
            saw_dead_same_key = False
            for sess in self._sessions:
                if not sess.is_alive():
                    self._record_evict_locked("error")
                    evicted.append(("error", sess))
                    if sess.key == key:
                        saw_dead_same_key = True
                    continue
                if (now - sess.last_used) > ttl:
                    self._record_evict_locked("ttl")
                    evicted.append(("ttl", sess))
                    if sess.key == key:
                        saw_expired_same_key = True
                    continue
                live.append(sess)

            if len(eff_messages) < 3 or eff_messages[-1].get("role") != "user":
                self._sessions = live
                miss_reason = "first_turn" if len(eff_messages) < 3 else "non_linear_turns"
                self._record_miss_locked(miss_reason)
                pool_size = len(self._sessions)
            else:
                remaining = []
                same_key_reasons = []
                for sess in live:
                    if matched is None and self._matches_session(
                        sess, key, agy_bin, system_digest, tools_digest, eff_messages, max_turns
                    ):
                        matched = sess
                        continue
                    if sess.key == key and os.path.realpath(sess.agy_bin) == os.path.realpath(agy_bin):
                        if sess.turns >= max_turns:
                            same_key_reasons.append("max_turns")
                        elif sess.system_digest != system_digest:
                            same_key_reasons.append("system_changed")
                        elif sess.tools_digest != tools_digest:
                            same_key_reasons.append("tools_changed")
                        elif len(eff_messages) != sess.msg_count + 2:
                            same_key_reasons.append("non_linear_turns")
                        elif _messages_prefix_digest(eff_messages[:sess.msg_count]) != sess.prefix_digest:
                            same_key_reasons.append("prefix_changed")
                        else:
                            same_key_reasons.append("assistant_mismatch")
                    remaining.append(sess)
                self._sessions = remaining
                pool_size = len(self._sessions)
                if matched is not None:
                    self._hits += 1
                else:
                    if same_key_reasons:
                        miss_reason = same_key_reasons[0]
                    elif saw_expired_same_key:
                        miss_reason = "ttl_expired"
                    elif saw_dead_same_key:
                        miss_reason = "dead_proc"
                    elif remaining:
                        miss_reason = "key_mismatch"
                    else:
                        miss_reason = "cold"
                    self._record_miss_locked(miss_reason)

        for reason, sess in evicted:
            if log_fn:
                log_fn("warm_evict reason=%s account=%s model=%s", reason, sess.key[0], sess.key[1])
            kill_process_tree(sess.proc)

        if matched is not None:
            if log_fn:
                log_fn(
                    "warm_hit account=%s model=%s turns=%d pool_size=%d",
                    key[0], key[1], matched.turns, pool_size,
                )
            return matched

        if log_fn and miss_reason:
            log_fn(
                "warm_miss reason=%s account=%s model=%s pool_size=%d",
                miss_reason, key[0], key[1], pool_size,
            )
        return None

    def release(self, sess, log_fn=None):
        """Return a healthy warm session to the pool, evicting LRU if full."""
        if not sess.is_alive():
            with self._lock:
                self._record_evict_locked("error")
            if log_fn:
                log_fn("warm_evict reason=error account=%s model=%s", sess.key[0], sess.key[1])
            kill_process_tree(sess.proc)
            return
        if sess.turns >= self._max_turns():
            with self._lock:
                self._record_evict_locked("max_turns")
            if log_fn:
                log_fn("warm_evict reason=max_turns account=%s model=%s", sess.key[0], sess.key[1])
            kill_process_tree(sess.proc)
            return
        sess.last_used = time.monotonic()
        evicted = []
        max_size = self._max_size()
        with self._lock:
            self._start_reaper_locked()
            kept = []
            for s in self._sessions:
                if not s.is_alive():
                    self._record_evict_locked("error")
                    evicted.append(("error", s))
                else:
                    kept.append(s)
            self._sessions = kept
            while len(self._sessions) >= max_size:
                oldest_idx = min(range(len(self._sessions)), key=lambda i: self._sessions[i].last_used)
                victim = self._sessions.pop(oldest_idx)
                self._record_evict_locked("lru")
                evicted.append(("lru", victim))
            self._sessions.append(sess)
        for reason, victim in evicted:
            if log_fn:
                log_fn("warm_evict reason=%s account=%s model=%s", reason, victim.key[0], victim.key[1])
            kill_process_tree(victim.proc)

    def record_evict(self, reason, sess=None, log_fn=None):
        with self._lock:
            self._record_evict_locked(reason)
        if log_fn and sess is not None:
            log_fn("warm_evict reason=%s account=%s model=%s", reason, sess.key[0], sess.key[1])

    def size(self):
        with self._lock:
            return sum(1 for s in self._sessions if s.is_alive())

    def stats(self):
        now = time.monotonic()
        with self._lock:
            misses_by_reason = dict(self._misses_by_reason)
            evictions_by_reason = dict(self._evictions_by_reason)
            total_misses = sum(misses_by_reason.values())
            cont_misses = sum(v for k, v in misses_by_reason.items() if k != "first_turn")
            total_acquires = self._hits + total_misses
            cont_acquires = self._hits + cont_misses
            active = [
                {
                    "account": s.key[0],
                    "model": s.key[1],
                    "turns": s.turns,
                    "age_sec": round(max(0.0, now - s.last_used), 1),
                }
                for s in self._sessions
                if s.is_alive()
            ]
            return {
                "pool_size": len(active),
                "max_size": self._max_size(),
                "ttl_seconds": self._ttl(),
                "hits": self._hits,
                "misses": total_misses,
                "misses_by_reason": misses_by_reason,
                "evictions": sum(evictions_by_reason.values()),
                "evictions_by_reason": evictions_by_reason,
                "hit_rate": round(self._hits / total_acquires, 4) if total_acquires else 0.0,
                "continuation_hit_rate": round(self._hits / cont_acquires, 4) if cont_acquires else 0.0,
                "active_sessions": active,
            }

    def close_all(self):
        with self._lock:
            procs = [s.proc for s in self._sessions]
            self._sessions = []
        for proc in procs:
            kill_process_tree(proc)


WARM_POOL = WarmAgyPool()
atexit.register(WARM_POOL.close_all)


def agy_process_events(proc, prompt, connection, timeout_max, timeout_inactivity,
                       persistent=False, stdout_buf=None, stderr_buf=None, step_base=0, turn_stats=None):
    """Pump all three binary pipes without blocking the timeout/cancellation loop.

    select() on TextIOWrapper misses prefetched lines, readline() blocks on partial
    lines, and an undrained stderr pipe can stop the child. Use raw nonblocking IO
    for stdin, stdout and stderr together; cap retained diagnostic output.
    When persistent=True, stdin stays open after sending one NDJSON line and the
    generator yields until this turn's terminal 'result' (or error/exit).
    """
    start = last_activity = last_ping = time.monotonic()
    ping_interval = max(0.05, float(os.environ.get("CLHUB_AGY_PING_INTERVAL", "10")))
    max_steps = max(1, int(os.environ.get("CLHUB_AGY_MAX_STEPS", "6")))
    pending = memoryview(prompt.encode("utf-8"))
    stdout = stdout_buf if stdout_buf is not None else bytearray()
    stderr = stderr_buf if stderr_buf is not None else bytearray()
    result_error = None
    turn_done = False
    max_step_seen = step_base - 1
    current_base = step_base
    with selectors.DefaultSelector() as sel:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(pipe.fileno(), False)
        sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
        sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, "stderr")
        while not turn_done and (sel.get_map() or proc.poll() is None):
            now = time.monotonic()
            if is_client_disconnected(connection):
                raise BrokenPipeError("Client disconnected")
            if now - start >= timeout_max:
                raise TimeoutError(f"Subprocess exceeded execution timeout of {timeout_max}s")
            if now - last_activity >= timeout_inactivity:
                raise TimeoutError(f"Subprocess inactive for more than {timeout_inactivity}s")
            if now - last_ping >= ping_interval:
                yield None
                last_ping = now
            wait = max(0, min(0.1, timeout_max - (now - start),
                              timeout_inactivity - (now - last_activity), ping_interval - (now - last_ping)))
            for key, _ in sel.select(wait):
                pipe = key.fileobj
                if key.data == "stdin":
                    try:
                        if pending:
                            pending = pending[os.write(pipe.fileno(), pending[:65536]):]
                    except BrokenPipeError:
                        pending = memoryview(b"")
                    if not pending:
                        sel.unregister(pipe)
                        if not persistent:
                            pipe.close()
                    continue
                try:
                    chunk = os.read(pipe.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(pipe)
                    if not persistent:
                        pipe.close()
                    if key.data == "stdout" and persistent:
                        turn_done = True
                if key.data == "stderr":
                    stderr.extend(chunk)
                    del stderr[:-16384]
                    continue
                if chunk:
                    stdout.extend(chunk)
                if len(stdout) > 8 * 1024 * 1024:
                    raise AgyFailure(502, "AGY emitted a JSON line exceeding the 8 MiB limit")
                while b"\n" in stdout or (not chunk and stdout):
                    line, _, rest = stdout.partition(b"\n")
                    stdout[:] = rest
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    ev_type = event.get("event")
                    if ev_type == "step_update":
                        su = event.get("step_update", {})
                        if isinstance(su, dict):
                            step_idx = su.get("step_index")
                            if isinstance(step_idx, int):
                                if su.get("step_type") == "user_input":
                                    current_base = step_idx
                                max_step_seen = max(max_step_seen, step_idx)
                                if (step_idx - current_base) > max_steps:
                                    raise AgyFailure(
                                        502,
                                        f"AGY exceeded maximum internal step limit ({max_steps}); native tool loop aborted"
                                    )
                            if su.get("text_delta") or not isinstance(step_idx, int) or (step_idx - current_base) <= 1:
                                last_activity = time.monotonic()
                    else:
                        last_activity = time.monotonic()
                    result = event.get("result", {})
                    if ev_type == "error":
                        result_error = str(event.get("error", event))
                        if persistent:
                            turn_done = True
                    elif ev_type == "result" and isinstance(result, dict):
                        status = str(result.get("status", "SUCCESS")).upper()
                        if status not in ("SUCCESS", "OK") or result.get("is_error"):
                            result_error = str(result.get("error") or result.get("response") or status)
                        if persistent:
                            turn_done = True
                    yield event
                    if turn_done:
                        break
                if turn_done:
                    break
        if turn_stats is not None:
            turn_stats["next_step_base"] = max_step_seen + 1
        if not persistent:
            proc.wait(timeout=0.1)
        elif result_error or proc.poll() is not None:
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
    rc = proc.poll()
    if (rc is not None and rc != 0) or result_error or (persistent and not turn_done):
        raw = stderr.decode("utf-8", errors="replace") or result_error or "Execution failed"
        status, message = describe_agy_failure(raw, "requested model", rc if rc is not None else -1)
        seconds = parse_quota_reset_seconds(raw)
        # Long quota resets must not be retried as transient rate limits.
        hard = status == 429 and seconds is not None and seconds > 60
        failure = AgyFailure(status, message, seconds, hard)
        failure.raw = raw
        raise failure

def _utf8_head_tail(text, max_bytes, head_ratio=0.35, marker="\n[... middle omitted to fit AGY 200KB prompt limit ...]\n"):
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker_bytes = marker.encode("utf-8")
    avail = max(64, max_bytes - len(marker_bytes))
    head_len = max(32, int(avail * head_ratio))
    tail_len = max(32, avail - head_len)
    head_str = raw[:head_len].decode("utf-8", errors="ignore")
    tail_str = raw[-tail_len:].decode("utf-8", errors="ignore")
    return f"{head_str}{marker}{tail_str}"


def _compact_schema_node(node, depth=0):
    if not isinstance(node, dict) or depth > 6:
        return node
    out = {}
    for k in ("type", "enum", "required", "format"):
        if k in node:
            out[k] = node[k]
    desc = node.get("description")
    if isinstance(desc, str) and desc.strip():
        first_line = desc.strip().split("\n\n", 1)[0].strip()
        out["description"] = first_line[:140] + ("..." if len(first_line) > 140 else "")
    if isinstance(node.get("properties"), dict):
        out["properties"] = {
            pk: _compact_schema_node(pv, depth + 1)
            for pk, pv in node["properties"].items()
        }
    if isinstance(node.get("items"), dict):
        out["items"] = _compact_schema_node(node["items"], depth + 1)
    return out


def _compact_tools_for_prompt(tools):
    if not tools or not isinstance(tools, list):
        return ""
    tools = canonicalize_tools(tools)
    raw_dump = json.dumps(tools, sort_keys=True, ensure_ascii=False)
    if len(raw_dump.encode("utf-8")) <= 6000:
        return json.dumps(tools, indent=2, sort_keys=True, ensure_ascii=False)
    compact_list = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        desc = str(t.get("description", "")).strip()
        if desc:
            desc = desc.split("<example>", 1)[0].split("\n\n", 1)[0].strip()
            if len(desc) > 220:
                desc = desc[:220] + "..."
        entry = {"name": t.get("name", "")}
        if desc:
            entry["description"] = desc
        if isinstance(t.get("input_schema"), dict):
            entry["input_schema"] = _compact_schema_node(t["input_schema"])
        compact_list.append(json.dumps(entry, ensure_ascii=False))
    return "[\n  " + ",\n  ".join(compact_list) + "\n]"


def _strip_duplicate_system_reminders(text, seen_reminders, is_final_turn=False):
    if "<system-reminder>" not in text:
        return text

    def _repl(match):
        block = match.group(0)
        inner = match.group(1).strip()
        if inner.startswith("<total_tokens>") and inner.endswith("</total_tokens>"):
            return ""
        digest = hashlib.sha256(inner.encode("utf-8")).hexdigest()
        if digest in seen_reminders:
            return ""
        if not is_final_turn:
            seen_reminders.add(digest)
        return block

    cleaned = re.sub(r"<system-reminder>(.*?)</system-reminder>", _repl, text, flags=re.DOTALL)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _format_single_message(msg, seen_reminders, is_final_turn=False):
    role = msg.get("role", "user")
    content = msg.get("content", "")
    if isinstance(content, list):
        text_blocks = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    text_blocks.append(b.get("text", ""))
                elif b.get("type") == "tool_use":
                    tool_call_obj = {
                        "name": b.get("name"),
                        "arguments": b.get("input", {})
                    }
                    text_blocks.append(f"<tool_call>\n{json.dumps(tool_call_obj, ensure_ascii=False)}\n</tool_call>")
                elif b.get("type") == "tool_result":
                    content_val = b.get("content", "")
                    if isinstance(content_val, list):
                        content_val = "\n".join(item.get("text", "") for item in content_val if isinstance(item, dict))
                    text_blocks.append(f"=== Tool Result ({b.get('tool_use_id', '')}) ===\n{content_val}")
        content_str = "\n".join(text_blocks)
    else:
        content_str = str(content)

    if role == "user":
        content_str = _strip_duplicate_system_reminders(
            content_str, seen_reminders, is_final_turn=is_final_turn
        )
    role_label = "User" if role == "user" else "Assistant"
    return f"{role_label}: {content_str}\n"


def format_delta_user_prompt(msg, seen_reminders):
    max_prompt_bytes = max(32768, int(os.environ.get("CLHUB_AGY_MAX_PROMPT_BYTES", "140000")))
    entry_str = _format_single_message(msg, seen_reminders, is_final_turn=True)
    entry_str = _utf8_head_tail(entry_str, max_prompt_bytes - 512, head_ratio=0.25)
    return (
        f"{entry_str}\n"
        "Bridge reminder: NEVER invoke native Antigravity tools; "
        "if calling a host tool from === Available Tools ===, output ONLY <tool_call> JSON.\n"
        "Assistant: "
    )


def format_anthropic_to_prompt(system_prompt, messages, tools, seen_reminders=None):
    """Serialize Anthropic Messages request into a single prompt within AGY's 200KB limit.

    agy.real truncates <USER_REQUEST> at ~200,000 UTF-8 bytes by cutting off the
    tail of the prompt. If a multi-turn conversation + tool definitions exceed
    that threshold, agy.real chops off the latest User message at the end and
    leaves the prompt ending mid-sentence inside an old Assistant turn, causing
    high-effort models to spin in thinking until the 120s inactivity timeout.
    """
    max_prompt_bytes = max(32768, int(os.environ.get("CLHUB_AGY_MAX_PROMPT_BYTES", "140000")))
    header_parts = []
    if seen_reminders is None:
        seen_reminders = set()

    if system_prompt:
        if isinstance(system_prompt, list):
            sys_text = "\n".join(b.get("text", "") for b in system_prompt if isinstance(b, dict))
        else:
            sys_text = str(system_prompt)
        sys_cap = int(max_prompt_bytes * 0.25)
        sys_text = _utf8_head_tail(sys_text, sys_cap, head_ratio=0.6)
        header_parts.append(f"=== System Instructions ===\n{sys_text}\n")

    header_parts.append(
        "=== Bridge Execution Rules ===\n"
        "You are acting as a single-turn language model backend for an external host CLI. "
        "NEVER invoke any native Antigravity built-in tools or function declarations "
        "(such as read_file, write_file, edit_file, run_command, manage_task, invoke_subagent, search_web, etc.).\n"
    )

    if tools:
        header_parts.append("=== Available Tools ===")
        header_parts.append(
            "You have access to the following host tools to execute tasks. "
            "Do NOT call native Antigravity tools; when you need to call a tool, "
            "you MUST output ONLY the tool call block in the following format and nothing else:\n"
        )
        header_parts.append("<tool_call>\n{\"name\": \"<tool_name>\", \"arguments\": {<tool_args>}}\n</tool_call>\n")
        header_parts.append(f"{_compact_tools_for_prompt(tools)}\n")

    header_str = "\n".join(header_parts)
    header_bytes = len(header_str.encode("utf-8"))
    msg_budget = max(16384, max_prompt_bytes - header_bytes - 256)

    formatted_msgs = []
    total_msgs = len(messages)
    for idx, msg in enumerate(messages):
        role = msg.get("role", "user")
        entry_str = _format_single_message(msg, seen_reminders, is_final_turn=(idx == total_msgs - 1))
        body_only = entry_str.split(": ", 1)[1].strip() if ": " in entry_str else entry_str.strip()
        if role == "assistant" and total_msgs > 1 and body_only.startswith("API Error: "):
            continue
        if role == "user" and formatted_msgs and formatted_msgs[-1] == entry_str:
            continue
        formatted_msgs.append(entry_str)

    all_msgs_str = "\n".join(formatted_msgs)
    if len(all_msgs_str.encode("utf-8")) <= msg_budget:
        return f"{header_str}\n{all_msgs_str}\nAssistant: "

    if len(formatted_msgs) == 1:
        compacted_only = _utf8_head_tail(formatted_msgs[0], msg_budget, head_ratio=0.35)
        return f"{header_str}\n{compacted_only}\nAssistant: "

    # Middle-out compaction: preserve initial task context (formatted_msgs[0])
    # and the most recent turns at the tail (especially formatted_msgs[-1]).
    first_cap = max(4096, int(msg_budget * 0.20))
    first_msg = _utf8_head_tail(formatted_msgs[0], first_cap, head_ratio=0.5)
    first_bytes = len(first_msg.encode("utf-8"))
    omission_notice = (
        "[... Earlier conversation turns omitted by clhub bridge to stay within AGY 200KB prompt limit; "
        "prioritize the recent turns and final User request below ...]\n"
    )
    tail_budget = max(8192, msg_budget - first_bytes - len(omission_notice.encode("utf-8")) - 64)

    # Always preserve the final message (keeping its tail intact if it alone exceeds tail_budget)
    last_msg = _utf8_head_tail(formatted_msgs[-1], tail_budget, head_ratio=0.25)
    tail_selected = [last_msg]
    used_tail = len(last_msg.encode("utf-8"))

    omitted_any = False
    for idx in range(len(formatted_msgs) - 2, 0, -1):
        candidate = formatted_msgs[idx]
        c_bytes = len(candidate.encode("utf-8"))
        if used_tail + c_bytes <= tail_budget:
            tail_selected.append(candidate)
            used_tail += c_bytes
        elif len(tail_selected) < 4 and (tail_budget - used_tail) >= 4096:
            trimmed = _utf8_head_tail(candidate, tail_budget - used_tail - 64, head_ratio=0.35)
            tail_selected.append(trimmed)
            used_tail += len(trimmed.encode("utf-8"))
            if idx > 1:
                omitted_any = True
            break
        else:
            omitted_any = True
            break

    tail_selected.reverse()
    middle = [omission_notice] if omitted_any else []
    body_str = "\n".join([first_msg] + middle + tail_selected)
    return f"{header_str}\n{body_str}\nAssistant: "


def _strip_hallucinated_next_turn(text):
    markers = (
        "\nUser: ",
        "\n\nUser: ",
        "\n=== Tool Result",
        "=== Tool Result",
        "</USER_REQUEST>",
        "<ADDITIONAL_METADATA>",
        "Bridge reminder:",
    )
    cut = len(text)
    for marker in markers:
        idx = text.find(marker)
        if idx >= 0 and idx < cut:
            cut = idx
    result = text[:cut].strip()
    if result.startswith("User: "):
        return ""
    return result


def parse_tool_calls(text):
    tool_calls, clean_text = extract_tool_calls_balanced(text)
    if tool_calls:
        clean_text = _strip_hallucinated_next_turn(clean_text)
        return tool_calls, clean_text

    if text and "<tool_call>" not in text:
        stripped = _strip_hallucinated_next_turn(text).strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            parsed, _ = repair_tool_json(stripped)
            if (
                isinstance(parsed, dict)
                and isinstance(parsed.get("name"), str)
                and parsed["name"].strip()
                and isinstance(parsed.get("arguments"), dict)
                and set(parsed.keys()) <= {"name", "arguments"}
            ):
                return [{"name": parsed["name"], "arguments": parsed["arguments"]}], ""

    return None, clean_text

def deepseek_needs_non_thinking_history(provider, payload):
    """Foreign tool history has no DeepSeek reasoning to return or recover.

    Never invent thinking or discard history. DeepSeek accepts that history
    with thinking explicitly disabled. Complete native histories keep thinking;
    adjacent assistant messages form one turn, as in the Messages API.
    """
    if provider.get("id") != "deepseek" or (payload.get("thinking") or {}).get("type") == "disabled":
        return False
    turns = []
    current_turn = None
    has_tools = bool(payload.get("tools"))
    for message in payload.get("messages", []):
        if message.get("role") != "assistant":
            current_turn = None
            continue
        if current_turn is None:
            current_turn = []
            turns.append(current_turn)
        content = message.get("content", [])
        blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if content else [])
        current_turn.extend(blocks)
        has_tools = has_tools or any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)
    return has_tools and any(turn and not any(
        isinstance(b, dict) and b.get("type") == "thinking"
        and isinstance(b.get("thinking"), str) and b["thinking"].strip()
        for b in turn
    ) for turn in turns)


def fit_deepseek_fallback(payload, provider):
    """Budget wire bytes conservatively and preserve the latest tool exchange."""
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="backslashreplace")

    def add_notice(text):
        system = payload.get("system")
        if isinstance(system, list):
            candidate["system"] = [*system, {"type": "text", "text": text}]
        else:
            candidate["system"] = f"{system}\n\n{text}" if system else text

    output_tokens = payload.get("max_tokens")
    if type(output_tokens) is not int or output_tokens <= 0:
        output_tokens = 384_000
    context = provider.get("context") or DEEPSEEK_CONTEXT
    budget = context - output_tokens - DEEPSEEK_CONTEXT_RESERVE
    encoded = encode(payload)
    if len(encoded) <= budget:
        return encoded, None

    calls_by_id = {}
    results = []
    messages = payload.get("messages", [])
    for index, message in enumerate(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for offset, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if message.get("role") == "assistant" and block.get("type") == "tool_use":
                tool_id = block.get("id")
                if isinstance(tool_id, str) and tool_id:
                    calls_by_id.setdefault(tool_id, []).append((index, offset))
            if message.get("role") == "user" and block.get("type") == "tool_result":
                results.append((index, offset, block))

    latest_result_index = results[-1][0] if results else 0
    while latest_result_index and messages[latest_result_index - 1].get("role") == "user":
        latest_result_index -= 1
    result_counts = {}
    for _, _, block in results:
        tool_id = block.get("tool_use_id")
        if isinstance(tool_id, str) and tool_id:
            result_counts[tool_id] = result_counts.get(tool_id, 0) + 1

    candidate = dict(payload, messages=list(messages))
    candidate_messages = candidate["messages"]
    estimated_size = len(encoded)
    for index, offset, block in results:
        if index >= latest_result_index:
            break
        replacement = dict(block, content=OMITTED_TOOL_OUTPUT)
        saved_bytes = len(encode(block)) - len(encode(replacement))
        if saved_bytes <= 0:
            continue
        if candidate_messages[index] is messages[index]:
            candidate_messages[index] = dict(messages[index], content=list(messages[index]["content"]))
        candidate_messages[index]["content"][offset] = replacement
        estimated_size -= saved_bytes
        if estimated_size <= budget:
            return encode(candidate), "trimmed-old-tool-results"

    # If tool arguments alone still exceed the budget, drop only complete,
    # unambiguous historical exchanges. Keep user/assistant text in place.
    omit = set()
    for index, offset, block in results:
        if index >= latest_result_index:
            break
        tool_id = block.get("tool_use_id")
        if not isinstance(tool_id, str) or not tool_id:
            continue
        calls = calls_by_id.get(tool_id, [])
        if result_counts[tool_id] == 1 and len(calls) == 1 and calls[0][0] < index:
            omit.update((calls[0], (index, offset)))

    projected = []
    for index, message in enumerate(candidate_messages):
        content = message.get("content")
        if omit and isinstance(content, list):
            remaining = [block for offset, block in enumerate(content) if (index, offset) not in omit]
            if len(remaining) != len(content):
                if not remaining:
                    continue
                message = dict(message, content=remaining)
        projected.append((index, message))

    candidate["messages"] = [message for _, message in projected]
    if omit:
        add_notice("clhub omitted some historical tool calls and results. Verify current state before relying on those results.")
    encoded = encode(candidate)
    if len(encoded) <= budget:
        return encoded, "trimmed-old-tool-exchanges"

    # Long conversations may still be dominated by old assistant prose.
    # Preserve the last substantive reply and the whole latest tool exchange.
    protected_from = latest_result_index if results else len(messages)
    for index, message in reversed(projected):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        text_blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        if any(isinstance(block, dict) and block.get("type") == "text"
               and isinstance(block.get("text"), str) and block["text"].strip() for block in text_blocks):
            protected_from = min(protected_from, index)
            break
    while protected_from and messages[protected_from - 1].get("role") == "assistant":
        protected_from -= 1

    history = "historical assistant replies and tool exchanges" if omit else "historical assistant replies"
    add_notice(f"clhub omitted some {history}. Follow the user's instructions and verify current state before acting.")
    estimated_size = len(encode(candidate))
    shortened = []
    for index, message in projected:
        if estimated_size > budget and index < protected_from and message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str):
                estimated_size -= len(encode(message))
                continue
            if isinstance(content, list):
                remaining = [block for block in content
                             if not isinstance(block, dict) or block.get("type") != "text"]
                if len(remaining) != len(content):
                    original_size = len(encode(message))
                    if not remaining:
                        estimated_size -= original_size
                        continue
                    message = dict(message, content=remaining)
                    estimated_size -= original_size - len(encode(message))
        shortened.append(message)
    candidate["messages"] = shortened
    encoded = encode(candidate)
    if len(encoded) <= budget:
        return encoded, "trimmed-old-assistant-text"

    raise ValueError(
        f"DeepSeek fallback context still exceeds the local budget after trimming history "
        f"({len(encoded)} bytes for a {budget}-byte budget). "
        "Start a new Claude Code session with a short handoff, or reduce the size of the current input."
    )


def anthropic_to_openai_chat(anthropic_body, default_model, provider_id=None):
    return _modular_anthropic_to_openai_chat(anthropic_body, default_model, provider_id=provider_id)

def kill_process_tree(proc):
    if proc is None:
        return
    try:
        # Every caller spawns with start_new_session=True. The group can outlive
        # its leader, so poll()/getpgid(leader) cannot gate descendant cleanup.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        try:
            proc.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    except Exception:
        pass
    finally:
        for stream_f in (getattr(proc, 'stdin', None), getattr(proc, 'stdout', None), getattr(proc, 'stderr', None)):
            if stream_f and not getattr(stream_f, 'closed', True):
                try:
                    stream_f.close()
                except Exception:
                    pass

def is_client_disconnected(sock):
    if sock is None:
        return True
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if r:
            data = sock.recv(1, socket.MSG_PEEK)
            if not data:
                return True
    except Exception:
        return True
    return False

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._active_requests_lock = threading.Lock()
        self._active_requests = 0

    def begin_request(self):
        with self._active_requests_lock:
            self._active_requests += 1

    def end_request(self):
        with self._active_requests_lock:
            if self._active_requests > 0:
                self._active_requests -= 1

    @property
    def active_requests(self):
        with self._active_requests_lock:
            return self._active_requests

    def handle_error(self, request, client_address):
        ex_type, ex_val, _ = sys.exc_info()
        if ex_type in (BrokenPipeError, ConnectionResetError) or (isinstance(ex_val, socket.error) and getattr(ex_val, 'errno', None) == 32):
            return
        super().handle_error(request, client_address)

class ClagyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, socket.error):
            self.close_connection = True

    def _raw_send_chunk(self, data: bytes):
        if not data:
            return
        length = hex(len(data))[2:].encode('ascii')
        self.wfile.write(length + b'\r\n' + data + b'\r\n')
        self.wfile.flush()

    def _feed_ingress_raw_sse(self, raw_bytes: bytes):
        buf = getattr(self, "_ingress_sse_buf", "") + raw_bytes.decode("utf-8", errors="ignore")
        lines = buf.split("\n")
        self._ingress_sse_buf = lines.pop()
        cur_event = getattr(self, "_ingress_sse_event", "")
        translator = getattr(self, "_ingress_translator", None)
        for line in lines:
            stripped = line.strip()
            if not stripped:
                cur_event = ""
                continue
            if stripped.startswith("event:"):
                cur_event = stripped[6:].strip()
            elif stripped.startswith("data:"):
                data_str = stripped[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    parsed = json.loads(data_str)
                except Exception:
                    continue
                if translator is not None and isinstance(parsed, dict):
                    for out_chunk in translator.feed_event(cur_event, parsed):
                        self._raw_send_chunk(out_chunk)
        self._ingress_sse_event = cur_event

    def _format_ingress_json_body(self, body, model=None) -> bytes:
        mode = getattr(self, "_ingress_mode", "anthropic_messages")
        if mode == "anthropic_messages":
            if isinstance(body, (bytes, bytearray)):
                return bytes(body)
            return json.dumps(body).encode("utf-8")
        if isinstance(body, (bytes, bytearray)):
            try:
                parsed = json.loads(body.decode("utf-8", errors="ignore"))
            except Exception:
                return bytes(body)
        else:
            parsed = body
        if not isinstance(parsed, dict):
            return json.dumps(parsed).encode("utf-8")
        eff_model = model or getattr(self, "_ingress_model", None) or parsed.get("model")
        if mode == "openai_chat":
            return json.dumps(anthropic_to_openai_chat_response(parsed, model=eff_model)).encode("utf-8")
        if mode == "openai_responses":
            return json.dumps(anthropic_to_openai_responses_response(parsed, model=eff_model)).encode("utf-8")
        return json.dumps(parsed).encode("utf-8")

    def send_chunk(self, data: bytes):
        if getattr(self, "_ingress_mode", "anthropic_messages") != "anthropic_messages":
            self._feed_ingress_raw_sse(data)
            return
        self._raw_send_chunk(data)

    def end_chunks(self):
        translator = getattr(self, "_ingress_translator", None)
        if getattr(self, "_ingress_mode", "anthropic_messages") != "anthropic_messages" and translator is not None:
            if getattr(self, "_ingress_sse_buf", ""):
                self._feed_ingress_raw_sse(b"\n")
            for out_chunk in translator.finish():
                self._raw_send_chunk(out_chunk)
        self.wfile.write(b'0\r\n\r\n')
        self.wfile.flush()

    def send_sse_event(self, event: str, data: dict):
        translator = getattr(self, "_ingress_translator", None)
        if getattr(self, "_ingress_mode", "anthropic_messages") != "anthropic_messages" and translator is not None:
            for out_chunk in translator.feed_event(event, data):
                self._raw_send_chunk(out_chunk)
            return
        line = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode('utf-8')
        self._raw_send_chunk(line)

    def extract_provider_id(self):
        clean_path = self.path.split('?')[0]
        if clean_path.startswith('/providers/'):
            parts = clean_path.split('/')
            if len(parts) >= 3:
                return parts[2]
        header_p = self.headers.get("x-target-provider") or self.headers.get("x-clhub-provider") or self.headers.get("x-clagy-provider")
        if header_p:
            return header_p
        return "agy"

    def check_security(self):
        # 1. Host header validation (must be localhost or 127.0.0.1)
        host = self.headers.get("Host", "")
        host_name = host.split(":")[0].strip().lower()
        if host_name not in ("127.0.0.1", "localhost"):
            self.send_error_json(403, "forbidden", f"Forbidden Host header '{host}'. Bridge only binds to local loopback.")
            return False
            
        # 2. Origin validation (prevent DNS rebinding / unauthorized cross-origin requests)
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if origin:
            m = re.match(r'^https?://([^/:]+)', origin)
            if m:
                origin_host = m.group(1).lower()
                if origin_host not in ("127.0.0.1", "localhost"):
                    self.send_error_json(403, "forbidden", f"Forbidden Origin '{origin}'. Cross-origin access denied.")
                    return False
        return True

    def send_error_json(self, status_code, err_type, message, retry_after=None, should_retry=None):
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Connection', 'close')
        if retry_after is not None:
            self.send_header('Retry-After', str(max(1, int(retry_after))))
        if should_retry is not None:
            self.send_header('x-should-retry', 'true' if should_retry else 'false')
        self.end_headers()
        self.wfile.write(json.dumps({
            "type": "error",
            "error": {"type": err_type, "message": message}
        }).encode())

    def do_GET(self):
        if not self.check_security():
            return
            
        parsed_url = urllib.parse.urlsplit(self.path)
        clean_path = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if clean_path in ('/dashboard', '/dashboard/'):
            html_bytes = render_dashboard_html().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(html_bytes)))
            for hk, hv in DASHBOARD_SECURITY_HEADERS.items():
                self.send_header(hk, hv)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if clean_path == '/dashboard/icon.png':
            icon_bytes = get_dashboard_icon_bytes()
            if not icon_bytes:
                self.send_error_json(404, "not_found_error", "Dashboard icon not found.")
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(icon_bytes)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'public, max-age=86400')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(icon_bytes)
            return

        if clean_path == '/dashboard/api/overview':
            window = normalize_window((qs.get('window') or ['7d'])[0])
            active_requests = getattr(getattr(self, "server", None), "active_requests", 0)
            payload = collect_dashboard_payload(
                window=window,
                ledger=get_ledger(),
                bridge_info={
                    "pid": os.getpid(),
                    "version": read_bridge_version(),
                    "active_requests": active_requests,
                    "warm_pool": WARM_POOL.stats(),
                    "telemetry": TELEMETRY.snapshot(),
                    "upstream_retry": UPSTREAM_RETRY_STATS.snapshot(),
                    "ingress_endpoints": ["/v1/messages", "/v1/chat/completions", "/v1/responses"],
                },
                breakers=get_circuit_breaker().snapshot(),
                providers=load_providers(),
            )
            body_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body_bytes)))
            for hk, hv in DASHBOARD_SECURITY_HEADERS.items():
                self.send_header(hk, hv)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body_bytes)
            return

        if clean_path == '/dashboard/api/export':
            fmt = ((qs.get('format') or ['csv'])[0] or 'csv').strip().lower()
            if fmt not in ('csv', 'json', 'jsonl'):
                self.send_error_json(400, "invalid_request_error", f"Unsupported export format '{fmt}'. Use csv, json, or jsonl.")
                return
            window = normalize_window((qs.get('window') or ['7d'])[0])
            since_sec = parse_since_duration(window)
            rows = get_ledger().export_rows(since_seconds=since_sec)
            rendered = format_export_rows(rows, fmt=fmt, window=window).encode('utf-8')
            ctype_map = {
                'csv': 'text/csv; charset=utf-8',
                'json': 'application/json; charset=utf-8',
                'jsonl': 'application/x-ndjson; charset=utf-8',
            }
            self.send_response(200)
            self.send_header('Content-Type', ctype_map[fmt])
            self.send_header('Content-Length', str(len(rendered)))
            self.send_header('Content-Disposition', f'attachment; filename="clhub-ledger-{window}.{fmt}"')
            for hk, hv in DASHBOARD_SECURITY_HEADERS.items():
                self.send_header(hk, hv)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(rendered)
            return

        if clean_path == '/dashboard/api/ping':
            cfg_only = ((qs.get('configured_only') or ['0'])[0] or '0').strip().lower() in ('1', 'true', 'yes')
            try:
                timeout_val = max(1.0, min(10.0, float((qs.get('timeout') or ['4.0'])[0])))
            except (TypeError, ValueError):
                timeout_val = 4.0
            srv_port = getattr(getattr(self, 'server', None), 'server_port', DEFAULT_PORT)
            ping_res = ping_providers(
                'all',
                configured_only=cfg_only,
                timeout=timeout_val,
                bridge_port=int(srv_port or DEFAULT_PORT),
            )
            body_bytes = json.dumps(ping_res, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body_bytes)))
            for hk, hv in DASHBOARD_SECURITY_HEADERS.items():
                self.send_header(hk, hv)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body_bytes)
            return

        if clean_path in ('/health', '/v1/health') or clean_path.endswith('/health'):
            providers = [p.get("id") for p in load_providers()]
            active_requests = getattr(getattr(self, "server", None), "active_requests", 0)
            health_bytes = json.dumps({
                "status": "clhub",
                "mode": FULL_BRIDGE_MODE,
                "version": read_bridge_version(),
                "schema_version": HUD_SCHEMA_VERSION,
                "capabilities": list(FULL_BRIDGE_CAPABILITIES),
                "fingerprint": BRIDGE_FINGERPRINT,
                "pid": os.getpid(),
                "active_requests": active_requests,
                "warm_agy_sessions": WARM_POOL.size(),
                "warm_pool": WARM_POOL.stats(),
                "telemetry": TELEMETRY.snapshot(),
                "upstream_retry": UPSTREAM_RETRY_STATS.snapshot(),
                "breakers": get_circuit_breaker().snapshot(),
                "ledger_24h": get_ledger().summary(since_seconds=86400.0).get("totals"),
                "budget": collect_budget_status(ledger=get_ledger()),
                "ingress_endpoints": ["/v1/messages", "/v1/chat/completions", "/v1/responses"],
                "supported_providers": providers
            }, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(health_bytes)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(health_bytes)
            return

        if clean_path == '/v1/hud/snapshot':
            active_requests = getattr(getattr(self, "server", None), "active_requests", 0)
            snap_bytes = json.dumps(
                build_full_hud_snapshot(active_requests=active_requests),
                ensure_ascii=False,
            ).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(snap_bytes)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(snap_bytes)
            return
            
        if clean_path.endswith('/models'):
            provider_id = self.extract_provider_id()
            provider = get_provider(provider_id)
            if provider:
                synced = model_sync.get_provider_models(provider_id, registry_path=PROVIDERS_FILE) if model_sync is not None else []
                models = synced or provider.get("models", ["default-model"])
            else:
                models = sorted(set(AGY_MODEL_MAP.values()))
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            models_data = {
                "object": "list",
                "data": [{"id": m, "object": "model", "created": int(time.time()), "owned_by": provider_id} for m in models]
            }
            self.wfile.write(json.dumps(models_data).encode())
            return

        self.send_error_json(404, "not_found_error", "Not found.")

    def _send_json_response(self, status_code, payload):
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body_bytes)

    def _authenticate_control_request(self):
        auth_header = self.headers.get("Authorization") or ""
        token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        if not token:
            token = (self.headers.get("X-Clhub-Token") or "").strip()
        bridge_token = get_or_create_bridge_token()
        if not token or not hmac.compare_digest(token, bridge_token):
            self.send_error_json(
                401,
                "authentication_error",
                "Unauthorized: Valid local bridge session token required for control mutations.",
            )
            return False
        return True

    def _handle_control_post(self, clean_path):
        if not self._authenticate_control_request():
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            self.send_error_json(400, "invalid_request_error", "Invalid Content-Length header.")
            return
        if length < 0 or length > 65536:
            self.send_error_json(413, "invalid_request_error", "Control request body too large.")
            return
        raw_body = self.rfile.read(length) if length > 0 else b""
        if not raw_body.strip():
            req_data = {}
        else:
            try:
                req_data = json.loads(raw_body.decode("utf-8"))
            except Exception as exc:
                self.send_error_json(400, "invalid_request_error", f"Malformed JSON: {exc}")
                return
            if not isinstance(req_data, dict):
                self.send_error_json(400, "invalid_request_error", "Control payload must be a JSON object.")
                return

        active_requests = getattr(getattr(self, "server", None), "active_requests", 0)

        if clean_path == "/v1/control/agy/prefer":
            raw_id = req_data.get("account_id")
            if not isinstance(raw_id, str) or not AGY_ACCOUNT_ID_RE.match(raw_id.strip()):
                self.send_error_json(400, "invalid_request_error", "Invalid or missing 'account_id'.")
                return
            target_id = raw_id.strip()
            available_ids = {a["id"] for a in get_agy_accounts()}
            if target_id not in available_ids:
                self.send_error_json(
                    404,
                    "not_found_error",
                    f"AGY account '{target_id}' not found or disabled.",
                )
                return
            try:
                prev_id, new_id = write_preferred_agy_account(target_id)
            except Exception as exc:
                self.send_error_json(500, "api_error", f"Failed to persist preferred account: {exc}")
                return
            self._send_json_response(200, {
                "ok": True,
                "action": "agy_prefer",
                "account_id": new_id,
                "previous_account_id": prev_id,
                "snapshot": build_full_hud_snapshot(active_requests=active_requests),
            })
            return

        if clean_path == "/v1/control/breaker/reset":
            raw_provider = req_data.get("provider")
            target = None
            if raw_provider is not None:
                if not isinstance(raw_provider, str):
                    self.send_error_json(400, "invalid_request_error", "'provider' must be a string.")
                    return
                stripped = raw_provider.strip()
                if stripped and stripped.lower() != "all":
                    if not AGY_ACCOUNT_ID_RE.match(stripped):
                        self.send_error_json(400, "invalid_request_error", f"Invalid provider '{stripped}'.")
                        return
                    target = stripped
            cleared = get_circuit_breaker().reset(target)
            self._send_json_response(200, {
                "ok": True,
                "action": "breaker_reset",
                "provider": target or "all",
                "cleared_providers": cleared,
                "snapshot": build_full_hud_snapshot(active_requests=active_requests),
            })
            return

        if clean_path == "/v1/control/refresh":
            force = bool(req_data.get("force", True))
            refreshed_accounts = []
            if force:
                agy_bin = AGY_BIN if os.path.exists(AGY_BIN) else shutil.which("agy")
                if agy_bin:
                    for acct in get_agy_accounts():
                        try:
                            doc = get_cached_or_probe_usage(
                                acct["id"], agy_bin, acct.get("home"), force_refresh=True, timeout=15.0
                            )
                            if isinstance(doc, dict) and (doc.get("status") == "ok" or bool(doc.get("buckets"))):
                                refreshed_accounts.append(acct["id"])
                        except Exception:
                            pass
            self._send_json_response(200, {
                "ok": True,
                "action": "refresh",
                "force": force,
                "refreshed_accounts": refreshed_accounts,
                "snapshot": build_full_hud_snapshot(active_requests=active_requests),
            })
            return

        if clean_path == "/v1/control/budget/set":
            raw_provider = req_data.get("provider")
            if not isinstance(raw_provider, str) or not AGY_ACCOUNT_ID_RE.match(raw_provider.strip()):
                self.send_error_json(400, "invalid_request_error", "Invalid or missing 'provider'.")
                return
            pid = raw_provider.strip().lower()
            if pid in ZERO_COST_PROVIDERS:
                self.send_error_json(
                    400,
                    "invalid_request_error",
                    f"Zero-cost provider '{pid}' does not support USD budget caps.",
                )
                return
            clear_flag = bool(req_data.get("clear", False))
            raw_usd = req_data.get("limit_usd")
            raw_cny = req_data.get("limit_cny")
            if clear_flag or ("limit_usd" in req_data and raw_usd is None and raw_cny is None):
                cfg = load_budget_config()
                (cfg.get("providers") or {}).pop(pid, None)
                try:
                    save_budget_config(cfg)
                except Exception as exc:
                    self.send_error_json(500, "api_error", f"Failed to clear provider budget: {exc}")
                    return
                self._send_json_response(200, {
                    "ok": True,
                    "action": "budget_set",
                    "provider": pid,
                    "limit_usd": None,
                    "cleared": True,
                    "snapshot": build_full_hud_snapshot(active_requests=active_requests),
                })
                return
            limit_usd = None
            if raw_usd is not None:
                if isinstance(raw_usd, bool) or not isinstance(raw_usd, (int, float)):
                    self.send_error_json(400, "invalid_request_error", "'limit_usd' must be a non-negative number.")
                    return
                val = float(raw_usd)
                if not (val >= 0.0 and val < 1e9):
                    self.send_error_json(400, "invalid_request_error", "'limit_usd' must be between 0 and 1e9.")
                    return
                limit_usd = round(val, 6)
            elif raw_cny is not None:
                if isinstance(raw_cny, bool) or not isinstance(raw_cny, (int, float)):
                    self.send_error_json(400, "invalid_request_error", "'limit_cny' must be a non-negative number.")
                    return
                cny_val = float(raw_cny)
                if not (cny_val >= 0.0 and cny_val < 1e10):
                    self.send_error_json(400, "invalid_request_error", "'limit_cny' must be between 0 and 1e10.")
                    return
                raw_rate = req_data.get("cny_per_usd", 7.2)
                if isinstance(raw_rate, bool) or not isinstance(raw_rate, (int, float)) or float(raw_rate) <= 0.0:
                    self.send_error_json(400, "invalid_request_error", "'cny_per_usd' must be a positive number.")
                    return
                limit_usd = round(cny_val / float(raw_rate), 4)
            else:
                self.send_error_json(
                    400,
                    "invalid_request_error",
                    "Provide 'limit_usd', 'limit_cny', or 'clear': true.",
                )
                return
            raw_action = req_data.get("action")
            entry = {"limit_usd": limit_usd}
            if raw_action is not None:
                if not isinstance(raw_action, str) or raw_action.strip().lower() not in VALID_ACTIONS:
                    self.send_error_json(
                        400,
                        "invalid_request_error",
                        f"'action' must be one of {', '.join(VALID_ACTIONS)}.",
                    )
                    return
                entry["action"] = raw_action.strip().lower()
            cfg = load_budget_config()
            cfg.setdefault("providers", {})[pid] = entry
            try:
                save_budget_config(cfg)
            except Exception as exc:
                self.send_error_json(500, "api_error", f"Failed to persist provider budget: {exc}")
                return
            self._send_json_response(200, {
                "ok": True,
                "action": "budget_set",
                "provider": pid,
                "limit_usd": limit_usd,
                "cleared": False,
                "snapshot": build_full_hud_snapshot(active_requests=active_requests),
            })
            return

        self.send_error_json(404, "not_found_error", f"Unknown control endpoint '{clean_path}'.")

    def do_POST(self):
        if not self.check_security():
            return

        clean_path = urllib.parse.urlsplit(self.path).path
        if clean_path.startswith("/v1/control/"):
            self._handle_control_post(clean_path)
            return

        self._ingress_mode = "anthropic_messages"
        self._ingress_translator = None
        self._ingress_sse_buf = ""
        self._ingress_sse_event = ""
        self._ingress_model = None
        self._req_start_mono = time.monotonic()
        self._budget_warning_header = None
        self._task_id, self._worktree = extract_request_context(self.path, self.headers)

        route_provider, endpoint_kind = parse_ingress_route(self.path)

        # Token count endpoint
        if endpoint_kind == "count_tokens":
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            est_tokens = max(1, length // 4)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps({"input_tokens": est_tokens}).encode())
            return

        if endpoint_kind not in ("anthropic_messages", "openai_chat", "openai_responses"):
            self.send_error_json(404, "not_found_error", "Endpoint not found.")
            return

        # Authenticate local request
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key") or ""
        token = auth_header.replace("Bearer ", "").strip()
        bridge_token = get_or_create_bridge_token()

        provider_id = route_provider or self.extract_provider_id()
        provider = get_provider(provider_id)

        # Provider existence check
        if not provider and provider_id != "agy":
            self.send_error_json(404, "not_found_error", f"Provider '{provider_id}' not found in providers.json registry.")
            return

        protocol = provider.get("protocol") if provider else "local-process"

        # Routing check: External subscription bridges (e.g. codex/clcd) stay out-of-band
        if protocol not in ("local-process", "openai-chat", "anthropic"):
            self.send_error_json(400, "invalid_request_error",
                f"Provider '{provider_id}' uses protocol '{protocol}', which runs via an external subscription bridge. Do not route through the local bridge daemon.")
            return

        # Validate authorization token
        is_authed = False
        if token == bridge_token:
            is_authed = True
        elif provider and protocol in ("openai-chat", "anthropic"):
            if provider.get("auth") == "local" and token in (bridge_token, "ollama-local-key", "clhub-local-auth"):
                is_authed = True
            else:
                provider_key = get_provider_key(provider, auth_header)
                if token and token == provider_key:
                    is_authed = True

        if not is_authed:
            self.send_error_json(401, "authentication_error", "Unauthorized: Valid local bridge session token or provider API key required.")
            return

        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length)
        
        try:
            req_data = json.loads(body)
        except Exception as e:
            self.send_error_json(400, "invalid_request_error", f"Malformed JSON: {e}")
            return

        if endpoint_kind == "openai_chat":
            self._ingress_mode = "openai_chat"
            self._ingress_model = normalize_model_name(req_data.get("model")) or (provider.get("default_model") if provider else DEFAULT_MODEL)
            self._ingress_translator = AnthropicToOpenAIChatSSETranslator(self._ingress_model)
            req_data = openai_chat_to_anthropic(req_data)
            if not req_data.get("model"):
                req_data["model"] = self._ingress_model
        elif endpoint_kind == "openai_responses":
            self._ingress_mode = "openai_responses"
            self._ingress_model = normalize_model_name(req_data.get("model")) or (provider.get("default_model") if provider else DEFAULT_MODEL)
            self._ingress_translator = AnthropicToOpenAIResponsesSSETranslator(self._ingress_model)
            req_data = openai_responses_to_anthropic(req_data)
            if not req_data.get("model"):
                req_data["model"] = self._ingress_model

        server = getattr(self, "server", None)
        has_counter = hasattr(server, "begin_request") and hasattr(server, "end_request")
        if has_counter:
            server.begin_request()
        try:
            budget_dec = evaluate_budget(
                provider_id,
                self._task_id,
                worktree=self._worktree,
                ledger=get_ledger(),
            )
            if budget_dec.exceeded:
                if budget_dec.action == "warn":
                    self._budget_warning_header = (
                        f"{budget_dec.scope}; state=exceeded; spent={budget_dec.spent_usd:.4f}; "
                        f"limit={float(budget_dec.limit_usd or 0.0):.4f}"
                    )
                    self.log_message(
                        "WARN [BUDGET] provider=%s task=%s %s",
                        provider_id, self._task_id, budget_dec.reason,
                    )
                    emit_alert(
                        "budget_warn",
                        f"clhub budget exceeded ({budget_dec.scope})",
                        budget_dec.reason,
                        severity="warning",
                        provider=provider_id,
                        task_id=self._task_id,
                        worktree=self._worktree,
                        scope=budget_dec.scope,
                        meta={"spent_usd": budget_dec.spent_usd, "limit_usd": budget_dec.limit_usd},
                    )
                elif budget_dec.action == "downgrade":
                    downgraded = False
                    for dp in budget_dec.downgrade_providers:
                        if dp == "agy":
                            agy_exists = os.path.exists(AGY_BIN) or bool(shutil.which("agy"))
                            if agy_exists:
                                self.log_message(
                                    "BUDGET_DOWNGRADE from=%s to=agy task=%s (%s)",
                                    provider_id, self._task_id, budget_dec.reason,
                                )
                                emit_alert(
                                    "budget_downgrade",
                                    f"clhub budget downgrade ({provider_id} -> agy)",
                                    budget_dec.reason,
                                    severity="warning",
                                    provider=provider_id,
                                    task_id=self._task_id,
                                    worktree=self._worktree,
                                    scope=budget_dec.scope,
                                    meta={"downgraded_to": "agy", "spent_usd": budget_dec.spent_usd, "limit_usd": budget_dec.limit_usd},
                                )
                                self.handle_agy(dict(req_data, model=DEFAULT_MODEL))
                                downgraded = True
                                break
                        else:
                            dp_prov = get_provider(dp)
                            if dp_prov and dp_prov.get("auth") == "local" and dp_prov.get("protocol") == "anthropic":
                                allowed_dp, _, _, dp_probe_token = get_circuit_breaker().try_acquire_probe_with_token(dp)
                                if allowed_dp:
                                    self.log_message(
                                        "BUDGET_DOWNGRADE from=%s to=%s task=%s (%s)",
                                        provider_id, dp, self._task_id, budget_dec.reason,
                                    )
                                    emit_alert(
                                        "budget_downgrade",
                                        f"clhub budget downgrade ({provider_id} -> {dp})",
                                        budget_dec.reason,
                                        severity="warning",
                                        provider=provider_id,
                                        task_id=self._task_id,
                                        worktree=self._worktree,
                                        scope=budget_dec.scope,
                                        meta={"downgraded_to": dp, "spent_usd": budget_dec.spent_usd, "limit_usd": budget_dec.limit_usd},
                                    )
                                    self.handle_anthropic_proxy(
                                        dp_prov,
                                        dict(req_data, model=dp_prov.get("default_model")),
                                        fallback=True,
                                        scenario="budget_downgrade",
                                        probe_token=dp_probe_token,
                                    )
                                    downgraded = True
                                    break
                    if downgraded:
                        return
                    emit_alert(
                        "budget_block",
                        f"clhub budget blocked ({budget_dec.scope})",
                        f"{budget_dec.reason} (no free downgrade target available)",
                        severity="critical",
                        provider=provider_id,
                        task_id=self._task_id,
                        worktree=self._worktree,
                        scope=budget_dec.scope,
                        meta={"spent_usd": budget_dec.spent_usd, "limit_usd": budget_dec.limit_usd},
                    )
                    self._record_ledger(
                        provider_id,
                        normalize_model_name(req_data.get("model")) or (provider.get("default_model") if provider else ""),
                        scenario="budget_guard",
                        status="budget_blocked",
                        http_status=402,
                    )
                    self.send_error_json(
                        402,
                        "budget_exceeded",
                        f"Budget limit reached ({budget_dec.reason}) and no free downgrade target ({','.join(budget_dec.downgrade_providers)}) is available. Run 'clhub budget status'.",
                        should_retry=False,
                    )
                    return
                else:
                    emit_alert(
                        "budget_block",
                        f"clhub budget blocked ({budget_dec.scope})",
                        budget_dec.reason,
                        severity="critical",
                        provider=provider_id,
                        task_id=self._task_id,
                        worktree=self._worktree,
                        scope=budget_dec.scope,
                        meta={"spent_usd": budget_dec.spent_usd, "limit_usd": budget_dec.limit_usd},
                    )
                    self._record_ledger(
                        provider_id,
                        normalize_model_name(req_data.get("model")) or (provider.get("default_model") if provider else ""),
                        scenario="budget_guard",
                        status="budget_blocked",
                        http_status=402,
                    )
                    self.send_error_json(
                        402,
                        "budget_exceeded",
                        f"Budget limit reached: {budget_dec.reason}. Inspect with 'clhub budget status' or raise cap with 'clhub budget set'.",
                        should_retry=False,
                    )
                    return

            elif budget_dec.warning:
                pct_val = budget_dec.pct_used if budget_dec.pct_used is not None else 0.0
                self._budget_warning_header = (
                    f"{budget_dec.scope}; state=soft_warn; used={pct_val:.1f}%; "
                    f"spent={budget_dec.spent_usd:.4f}; limit={float(budget_dec.limit_usd or 0.0):.4f}"
                )
                self.log_message(
                    "WARN [BUDGET_SOFT] provider=%s task=%s %s",
                    provider_id, self._task_id, budget_dec.reason,
                )
                emit_alert(
                    "budget_warn",
                    f"clhub budget soft-warn ({budget_dec.scope}, {pct_val:.1f}%)",
                    budget_dec.reason,
                    severity="warning",
                    provider=provider_id,
                    task_id=self._task_id,
                    worktree=self._worktree,
                    scope=budget_dec.scope,
                    meta={"pct_used": pct_val, "spent_usd": budget_dec.spent_usd, "limit_usd": budget_dec.limit_usd},
                )

            if protocol == "openai-chat":
                self.handle_openai_chat(provider, req_data)
            elif protocol == "anthropic":
                self.handle_anthropic_proxy(provider, req_data, fallback=False)
            else:
                self.handle_agy(req_data)
        finally:
            if has_counter:
                server.end_request()

    def _emit_budget_warning_header(self):
        hdr = getattr(self, "_budget_warning_header", None)
        if hdr:
            self.send_header("x-clhub-budget-warning", hdr)

    def _is_client_disconnected(self):
        # In-memory test handlers omit `connection` or set it to None; treat only a real closed socket as disconnected.
        conn = getattr(self, "connection", None)
        return False if conn is None else is_client_disconnected(conn)

    def _log_usage_summary(self, scenario, provider_id, model, in_tok, cache_read, cache_create, out_tok):
        denom = max(0, int(in_tok or 0)) + max(0, int(cache_read or 0)) + max(0, int(cache_create or 0))
        hit_pct = (cache_read / denom * 100.0) if denom > 0 else 0.0
        self.log_message(
            "Usage summary: scenario=%s provider=%s model=%s in=%d cache_read=%d cache_create=%d out=%d hit=%.1f%%",
            scenario or "default", provider_id, model or "unknown",
            int(in_tok or 0), int(cache_read or 0), int(cache_create or 0), int(out_tok or 0), hit_pct,
        )

    def _record_ledger(
        self,
        provider_id,
        model,
        *,
        scenario="default",
        input_tokens=0,
        cache_read_tokens=0,
        cache_creation_tokens=0,
        output_tokens=0,
        paid_fallback=False,
        status="ok",
        http_status=200,
    ):
        start_mono = getattr(self, "_req_start_mono", None)
        latency_ms = int((time.monotonic() - start_mono) * 1000) if start_mono is not None else 0
        get_ledger().record(
            provider=provider_id,
            model=model or "unknown",
            task_id=getattr(self, "_task_id", "unscoped"),
            worktree=getattr(self, "_worktree", ""),
            ingress=getattr(self, "_ingress_mode", "anthropic_messages"),
            scenario=scenario or "default",
            input_tokens=input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            status=status,
            paid_fallback=paid_fallback,
            http_status=http_status,
        )

    def handle_openai_chat(self, provider, req_data, raise_prestream=False, cross_provider=False, session_id=None, scenario="default", is_fallback_chain=False, probe_token=None):
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key")
        api_key = get_provider_key(provider, auth_header)
        pid = provider.get("id", "openai")
        if not api_key:
            key_name = provider.get('key_env', 'API_KEY')
            message = (f"Missing API key for {provider.get('name')}. "
                       f"Set ${key_name} or run 'clhub key set {pid}'.")
            if raise_prestream:
                raise PrestreamFailure(401, "authentication_error", message, should_retry=False)
            self.send_error_json(401, "authentication_error", message)
            return

        target_model = normalize_model_name(req_data.get("model")) or provider.get("default_model")
        provider_models = provider.get("models", [])
        if (
            target_model.startswith("claude-")
            or (target_model.startswith("gemini-") and pid != "gemini")
            or (provider_models and target_model not in provider_models)
        ):
            target_model = provider.get("default_model")

        paid_fallback = is_fallback_chain and provider.get("auth") == "api"
        if paid_fallback:
            self.log_message(
                "WARN [PAID_FALLBACK] scenario=%s from=subscription -> provider=%s model=%s",
                scenario, pid, target_model,
            )

        base_url = provider.get("base_url", "").rstrip("/")
        endpoint = f"{base_url}/chat/completions"
        openai_payload = anthropic_to_openai_chat(req_data, target_model, provider_id=pid)
        req_bytes = json.dumps(openai_payload, sort_keys=True).encode("utf-8")

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "text/event-stream" if openai_payload.get("stream") else "application/json"
        }

        http_req = urllib.request.Request(endpoint, data=req_bytes, headers=headers, method="POST")
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        breaker = get_circuit_breaker()
        connect_timeout = 15 if cross_provider else 120
        retry_policy = UpstreamRetryPolicy.from_env(is_fallback_chain=is_fallback_chain)

        try:
            upstream_resp = open_upstream_with_retry(
                lambda: urllib.request.urlopen(http_req, timeout=connect_timeout),
                provider_id=pid,
                policy=retry_policy,
                stats=UPSTREAM_RETRY_STATS,
                is_cancelled=self._is_client_disconnected,
                log_fn=self.log_message,
            )
        except BrokenPipeError:
            return
        except UpstreamOpenError as err:
            err_type = "rate_limit_error" if err.status_code == 429 else "api_error"
            if raise_prestream:
                raise PrestreamFailure(
                    err.status_code,
                    err_type,
                    err.message,
                    retry_after=err.retry_after,
                    should_retry=err.should_retry,
                )
            tripped, cd_sec = breaker.record_failure(pid, err.kind, retry_after=err.retry_after, reason=err.message[:160], probe_token=probe_token)
            if tripped:
                emit_alert(
                    "breaker_open",
                    f"clhub circuit breaker OPEN ({pid})",
                    f"Provider '{pid}' tripped ({err.kind}, cooldown={cd_sec}s): {err.message[:120]}",
                    severity="critical",
                    provider=pid,
                    scope="breaker",
                    meta={"kind": err.kind, "cooldown_seconds": cd_sec},
                )
            self.send_error_json(err.status_code, err_type, err.message, err.retry_after, err.should_retry)
            return

        est_in = estimate_request_tokens(req_data)
        if openai_payload.get("stream"):
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'close')
            if cross_provider:
                self.send_header('x-clhub-routed-provider', pid)
            self._emit_budget_warning_header()
            self.end_headers()

            translator = OpenAIToAnthropicSSETranslator(msg_id, target_model, est_input_tokens=est_in)
            try:
                for ev_name, ev_data in translator.start_events():
                    self.send_sse_event(ev_name, ev_data)

                for line in upstream_resp:
                    line_str = line.decode('utf-8', errors='ignore').strip()
                    if not line_str.startswith("data:"):
                        continue
                    data_str = line_str[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        continue
                    for ev_name, ev_data in translator.feed_chunk(chunk):
                        self.send_sse_event(ev_name, ev_data)

                for ev_name, ev_data in translator.finish_events():
                    self.send_sse_event(ev_name, ev_data)
                self.end_chunks()
            finally:
                in_tok = int(translator.usage_input_tokens or 0)
                cache_read = int(translator.usage_cached_tokens or 0)
                out_tok = int(translator.usage_output_tokens or 0)
                if session_id and (in_tok + cache_read) > 0:
                    SESSION_USAGE_LRU.set(session_id, in_tok + cache_read)
                TELEMETRY.record(
                    scenario, pid, target_model,
                    input_tokens=in_tok or est_in,
                    cache_read_tokens=cache_read,
                    output_tokens=out_tok,
                    paid_fallback=paid_fallback,
                )
                self._record_ledger(
                    pid, target_model,
                    scenario=scenario,
                    input_tokens=in_tok or est_in,
                    cache_read_tokens=cache_read,
                    output_tokens=out_tok,
                    paid_fallback=paid_fallback,
                )
                self._log_usage_summary(scenario, pid, target_model, in_tok or est_in, cache_read, 0, out_tok)
            breaker.record_success(pid, probe_token=probe_token)
        else:
            resp_data = json.loads(upstream_resp.read().decode("utf-8"))
            resp_body = openai_response_to_anthropic(resp_data, msg_id, target_model)
            u = resp_body.get("usage") or {}
            in_tok_only = int(u.get("input_tokens") or 0)
            cache_read = int(u.get("cache_read_input_tokens") or 0)
            out_tok = int(u.get("output_tokens") or 0)
            in_tok = in_tok_only + cache_read
            if session_id and in_tok > 1:
                SESSION_USAGE_LRU.set(session_id, in_tok)
            TELEMETRY.record(
                scenario, pid, target_model,
                input_tokens=in_tok_only,
                cache_read_tokens=cache_read,
                output_tokens=out_tok,
                paid_fallback=paid_fallback,
            )
            self._record_ledger(
                pid, target_model,
                scenario=scenario,
                input_tokens=in_tok_only,
                cache_read_tokens=cache_read,
                output_tokens=out_tok,
                paid_fallback=paid_fallback,
            )
            self._log_usage_summary(scenario, pid, target_model, in_tok_only, cache_read, 0, out_tok)
            breaker.record_success(pid, probe_token=probe_token)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            if cross_provider:
                self.send_header('x-clhub-routed-provider', pid)
            self._emit_budget_warning_header()
            self.end_headers()
            self.wfile.write(self._format_ingress_json_body(resp_body, model=target_model))

    def _build_providers_map(self, extra_ids=()):
        pmap = {}
        for p in load_providers():
            if isinstance(p, dict) and p.get("id"):
                pmap[p["id"]] = p
        for pid in set(list(pmap.keys()) + list(extra_ids) + ["gemini", "deepseek", "ollama"]):
            resolved = get_provider(pid)
            if resolved:
                pmap[pid] = resolved
            elif pid in pmap and get_provider(pid) is None:
                # Honor monkeypatched get_provider returning None in isolated tests
                del pmap[pid]
        return pmap

    def resolve_fallback_provider(self):
        fb_spec = (self.headers.get("x-clhub-fallback") or os.environ.get("CLHUB_FALLBACK_PROVIDER", "")).strip()
        if not fb_spec:
            return None
        for candidate in fb_spec.split(","):
            cid = candidate.strip()
            if not cid or cid in ("agy", "clagy", "none", "off", "0", "false"):
                continue
            prov = get_provider(cid)
            if not prov:
                continue
            proto = prov.get("protocol")
            if proto in ("anthropic", "openai-chat") and (prov.get("auth") == "local" or get_provider_key(prov)):
                return prov
        return None

    def resolve_fallback_candidates(self, req_data, scenario="default", requested_model=""):
        fb_spec = (self.headers.get("x-clhub-fallback") or os.environ.get("CLHUB_FALLBACK_PROVIDER", "")).strip()
        if not fb_spec:
            return [], []
        extra_ids = [c.strip() for c in fb_spec.split(",") if c.strip()]
        pmap = self._build_providers_map(extra_ids)
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key")
        return plan_fallback_chain(
            explicit_spec=fb_spec,
            scenario=scenario,
            requested_model=requested_model,
            est_tokens=estimate_request_tokens(req_data),
            has_multimodal=request_has_multimodal(req_data),
            providers_by_id=pmap,
            has_key=lambda pid: bool(get_provider_key(pmap[pid], auth_header)),
            breaker=get_circuit_breaker(),
        )

    def handle_anthropic_proxy(self, provider, req_data, *, fallback=False, raise_prestream=False, ollama_num_ctx=None, session_id=None, scenario="default", is_fallback_chain=False, probe_token=None):
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key")
        api_key = get_provider_key(provider, auth_header)
        pid = provider.get("id", "anthropic")
        if not api_key and provider.get("auth") != "local":
            key_name = provider.get("key_env", "API_KEY")
            message = f"Missing API key for {provider.get('name')}. Set ${key_name} or run 'clhub key set {pid}'."
            if raise_prestream:
                raise PrestreamFailure(401, "authentication_error", message, should_retry=False)
            self.send_error_json(401, "authentication_error", message, should_retry=False)
            return

        breaker = get_circuit_breaker()
        if not fallback and not is_fallback_chain:
            allowed, rem, b_reason, probe_token = breaker.try_acquire_probe_with_token(pid)
            if not allowed:
                msg = f"Provider '{pid}' circuit breaker is OPEN ({b_reason or 'cooldown'}, {rem}s remaining). Run 'clhub bridge breaker reset {pid}' after recovery."
                self._record_ledger(
                    pid, normalize_model_name(req_data.get("model")) or provider.get("default_model"),
                    scenario=scenario, status="breaker_open", http_status=503,
                )
                if raise_prestream:
                    raise PrestreamFailure(503, "api_error", msg, retry_after=rem, should_retry=False)
                self.send_error_json(503, "api_error", msg, retry_after=rem, should_retry=False)
                return

        payload = dict(req_data)
        target_model = normalize_model_name(payload.get("model")) or provider.get("default_model")
        provider_models = provider.get("models", [])
        if target_model.startswith(("claude-", "gemini-")) or (provider_models and target_model not in provider_models):
            target_model = provider.get("default_model")
        payload["model"] = target_model

        paid_fallback = is_fallback_chain and provider.get("auth") == "api"
        if paid_fallback:
            self.log_message(
                "WARN [PAID_FALLBACK] scenario=%s from=subscription -> provider=%s model=%s",
                scenario, pid, target_model,
            )

        thinking_adjusted = deepseek_needs_non_thinking_history(provider, payload)
        if thinking_adjusted:
            payload["thinking"] = {"type": "disabled"}
            self.log_message("DeepSeek fallback: thinking disabled for incomplete assistant reasoning history")
        payload, rectify_notes = rectify_anthropic_payload(
            payload, pid, cross_provider=fallback, ollama_num_ctx=ollama_num_ctx
        )
        if rectify_notes:
            self.log_message("Rectifier (%s): %s", pid, ",".join(rectify_notes))
        stream = bool(payload.get("stream", False))

        base_url = provider.get("base_url", "").rstrip("/")
        endpoint = f"{base_url}/v1/messages"
        context_adjustment = None
        if fallback and pid == "deepseek":
            try:
                req_bytes, context_adjustment = fit_deepseek_fallback(payload, provider)
            except ValueError as exc:
                self.log_message("DeepSeek fallback context rejected: %s", exc)
                if raise_prestream:
                    raise PrestreamFailure(400, "invalid_request_error", str(exc), should_retry=False)
                self.send_error_json(400, "invalid_request_error", str(exc), should_retry=False)
                return
            if context_adjustment:
                self.log_message("DeepSeek fallback context: %s; forwarded bytes=%d",
                                 context_adjustment, len(req_bytes))
        else:
            req_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": self.headers.get("anthropic-version") or "2023-06-01",
            "Accept": "text/event-stream" if stream else "application/json",
        }
        if api_key:
            headers["x-api-key"] = api_key
            headers["Authorization"] = f"Bearer {api_key}"

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        http_req = urllib.request.Request(endpoint, data=req_bytes, headers=headers, method="POST")
        breaker = get_circuit_breaker()
        retry_policy = UpstreamRetryPolicy.from_env(is_fallback_chain=is_fallback_chain)
        try:
            upstream_resp = open_upstream_with_retry(
                lambda: opener.open(http_req, timeout=120),
                provider_id=pid,
                policy=retry_policy,
                stats=UPSTREAM_RETRY_STATS,
                is_cancelled=self._is_client_disconnected,
                log_fn=self.log_message,
            )
        except BrokenPipeError:
            return
        except UpstreamOpenError as err:
            err_type = "rate_limit_error" if err.status_code == 429 else "api_error"
            if raise_prestream:
                raise PrestreamFailure(
                    err.status_code,
                    err_type,
                    err.message,
                    retry_after=err.retry_after,
                    should_retry=err.should_retry,
                )
            tripped, cd_sec = breaker.record_failure(pid, err.kind, retry_after=err.retry_after, reason=err.message[:160], probe_token=probe_token)
            if tripped:
                emit_alert(
                    "breaker_open",
                    f"clhub circuit breaker OPEN ({pid})",
                    f"Provider '{pid}' tripped ({err.kind}, cooldown={cd_sec}s): {err.message[:120]}",
                    severity="critical",
                    provider=pid,
                    scope="breaker",
                    meta={"kind": err.kind, "cooldown_seconds": cd_sec},
                )
            self.send_error_json(err.status_code, err_type, err.message, err.retry_after, err.should_retry)
            return

        with upstream_resp:
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if thinking_adjusted:
                    self.send_header("x-clhub-thinking", "disabled-incomplete-history")
                if context_adjustment:
                    self.send_header("x-clhub-context", context_adjustment)
                if fallback:
                    self.send_header("x-clhub-routed-provider", pid)
                self._emit_budget_warning_header()
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                tap = AnthropicSSEUsageTap()
                try:
                    for raw_line in upstream_resp:
                        if self._is_client_disconnected():
                            raise BrokenPipeError("Client disconnected")
                        self.send_chunk(raw_line)
                        tap.feed(raw_line)
                    self.end_chunks()
                finally:
                    in_tok, cache_read, cache_create, out_tok = tap.finish()
                    total_in = in_tok + cache_read
                    if session_id and total_in > 1:
                        SESSION_USAGE_LRU.set(session_id, total_in)
                    TELEMETRY.record(
                        scenario, pid, target_model,
                        input_tokens=in_tok,
                        cache_read_tokens=cache_read,
                        cache_creation_tokens=cache_create,
                        output_tokens=out_tok,
                        paid_fallback=paid_fallback,
                    )
                    self._record_ledger(
                        pid, target_model,
                        scenario=scenario,
                        input_tokens=in_tok,
                        cache_read_tokens=cache_read,
                        cache_creation_tokens=cache_create,
                        output_tokens=out_tok,
                        paid_fallback=paid_fallback,
                    )
                    self._log_usage_summary(scenario, pid, target_model, in_tok, cache_read, cache_create, out_tok)
            else:
                raw_body = upstream_resp.read()
                in_tok = cache_read = cache_create = out_tok = 0
                try:
                    parsed = json.loads(raw_body.decode("utf-8", errors="ignore"))
                    u = parsed.get("usage") or {}
                    in_tok = int(u.get("input_tokens") or 0)
                    cache_read = int(u.get("cache_read_input_tokens") or 0)
                    cache_create = int(u.get("cache_creation_input_tokens") or 0)
                    out_tok = int(u.get("output_tokens") or 0)
                    total_in = in_tok + cache_read
                    if session_id and total_in > 1:
                        SESSION_USAGE_LRU.set(session_id, total_in)
                except Exception:
                    pass
                TELEMETRY.record(
                    scenario, pid, target_model,
                    input_tokens=in_tok,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_create,
                    output_tokens=out_tok,
                    paid_fallback=paid_fallback,
                )
                self._record_ledger(
                    pid, target_model,
                    scenario=scenario,
                    input_tokens=in_tok,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_create,
                    output_tokens=out_tok,
                    paid_fallback=paid_fallback,
                )
                self._log_usage_summary(scenario, pid, target_model, in_tok, cache_read, cache_create, out_tok)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if thinking_adjusted:
                    self.send_header("x-clhub-thinking", "disabled-incomplete-history")
                if context_adjustment:
                    self.send_header("x-clhub-context", context_adjustment)
                if fallback:
                    self.send_header("x-clhub-routed-provider", pid)
                self._emit_budget_warning_header()
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(self._format_ingress_json_body(raw_body, model=target_model))
        breaker.record_success(pid, probe_token=probe_token)

    def dispatch_fallback(self, provider, req_data, *, raise_prestream=False, ollama_num_ctx=None, session_id=None, scenario="default", is_fallback_chain=False, probe_token=None):
        if provider.get("protocol") == "anthropic":
            self.handle_anthropic_proxy(
                provider, req_data, fallback=True, raise_prestream=raise_prestream,
                ollama_num_ctx=ollama_num_ctx, session_id=session_id,
                scenario=scenario, is_fallback_chain=is_fallback_chain,
                probe_token=probe_token,
            )
        else:
            self.handle_openai_chat(
                provider, req_data, raise_prestream=raise_prestream, cross_provider=True,
                session_id=session_id, scenario=scenario, is_fallback_chain=is_fallback_chain,
                probe_token=probe_token,
            )

    def dispatch_fallback_chain(self, req_data, scenario, requested_model, *, session_id=None):
        """Execute Carbon's ordered cross-provider fallback chain with circuit breaker tracking.

        Returns (handled: bool, failure_notes: list[str]).
        """
        candidates, skipped = self.resolve_fallback_candidates(req_data, scenario=scenario, requested_model=requested_model)
        notes = list(skipped)
        if not candidates:
            return False, notes

        breaker = get_circuit_breaker()
        for cand in candidates:
            pid = cand.provider.get("id", "unknown")
            allowed, rem, b_reason, probe_token = breaker.try_acquire_probe_with_token(pid)
            if not allowed:
                notes.append(f"{pid}:{b_reason or 'cooldown'}({rem}s)")
                continue
            cand_req = dict(req_data, model=cand.model)
            self.log_message("Cross-provider fallback attempt: scenario=%s -> provider=%s model=%s",
                             scenario, pid, cand.model)
            try:
                self.dispatch_fallback(
                    cand.provider, cand_req, raise_prestream=True,
                    ollama_num_ctx=cand.ollama_num_ctx, session_id=session_id,
                    scenario=scenario, is_fallback_chain=True, probe_token=probe_token,
                )
                return True, notes
            except PrestreamFailure as pf:
                kind = classify_upstream_error(pf.status, pf.message)
                tripped, cd_sec = breaker.record_failure(pid, kind, retry_after=pf.retry_after, reason=pf.message[:160], probe_token=probe_token)
                if tripped:
                    emit_alert(
                        "breaker_open",
                        f"clhub circuit breaker OPEN ({pid})",
                        f"Fallback provider '{pid}' tripped ({kind}, cooldown={cd_sec}s): {pf.message[:120]}",
                        severity="critical",
                        provider=pid,
                        scope="breaker",
                        meta={"kind": kind, "cooldown_seconds": cd_sec},
                    )
                notes.append(f"{pid}:HTTP-{pf.status}({kind})")
                self.log_message("Fallback hop failed: provider=%s status=%s kind=%s", pid, pf.status, kind)
                if kind == ErrorKind.NON_RETRYABLE:
                    self.send_error_json(pf.status, pf.err_type, pf.message, pf.retry_after, pf.should_retry)
                    return True, notes
        return False, notes

    def handle_agy(self, req_data):
        requested_model = req_data.get("model", "")
        if not requested_model:
            self.send_error_json(400, "invalid_request_error", "Missing required 'model' parameter")
            return

        # P0-2: Scenario-based intelligent routing (image & longContext intercept BEFORE background)
        pmap = self._build_providers_map(["agy", "gemini", "deepseek", "ollama"])
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key")
        decision = route_request(
            "agy",
            req_data,
            providers_by_id=pmap,
            has_key=lambda pid: bool(get_provider_key(pmap[pid], auth_header)),
            usage_lru=SESSION_USAGE_LRU,
        )
        req_data = decision.mutated_req_data
        scenario = decision.scenario
        session_id = decision.session_id

        if decision.overridden and decision.provider_id != "agy":
            routed_prov = pmap.get(decision.provider_id)
            breaker = get_circuit_breaker()
            allowed, rem, _, probe_token = breaker.try_acquire_probe_with_token(decision.provider_id)
            if routed_prov and allowed:
                self.log_message(
                    "Scenario route: scenario=%s model=%s -> provider=%s model=%s (est_tokens=%d)",
                    scenario, requested_model, decision.provider_id, decision.model, decision.est_tokens,
                )
                try:
                    self.dispatch_fallback(
                        routed_prov, req_data, raise_prestream=True, session_id=session_id,
                        scenario=scenario, is_fallback_chain=False, probe_token=probe_token,
                    )
                    return
                except PrestreamFailure as pf:
                    kind = classify_upstream_error(pf.status, pf.message)
                    tripped, cd_sec = breaker.record_failure(decision.provider_id, kind, retry_after=pf.retry_after, reason=pf.message[:160], probe_token=probe_token)
                    if tripped:
                        emit_alert(
                            "breaker_open",
                            f"clhub circuit breaker OPEN ({decision.provider_id})",
                            f"Routed provider '{decision.provider_id}' tripped ({kind}, cooldown={cd_sec}s): {pf.message[:120]}",
                            severity="critical",
                            provider=decision.provider_id,
                            scope="breaker",
                            meta={"kind": kind, "cooldown_seconds": cd_sec},
                        )
                    self.log_message(
                        "Scenario route %s -> %s failed (HTTP %s, %s); falling back to AGY",
                        scenario, decision.provider_id, pf.status, kind,
                    )
                    req_data = dict(req_data, model=requested_model)
            elif routed_prov:
                self.log_message("Scenario route %s -> %s skipped (cooldown %ss); using AGY",
                                 scenario, decision.provider_id, rem)
                req_data = dict(req_data, model=requested_model)

        try:
            agy_model = resolve_agy_model(req_data.get("model") or requested_model)
        except ValueError as err:
            self.send_error_json(400, "invalid_request_error", str(err))
            return
        accounts = get_agy_accounts()
        preferred_acct = read_preferred_agy_account()
        candidate_entries = []
        last_blocked = None
        earliest_reset_iso = None
        earliest_reset_epoch = None

        # P0-4: Optional real-time official `/usage` waterline check (only for real AGY binary or explicit opt-in)
        agy_bin = AGY_BIN if os.path.exists(AGY_BIN) else "agy"
        usage_probe_env = os.environ.get("CLHUB_AGY_USAGE_PROBE", "").strip().lower()
        usage_probe_enabled = (
            usage_probe_env in ("1", "true", "on")
            or (usage_probe_env not in ("0", "false", "off") and os.path.abspath(agy_bin) == os.path.abspath(DEFAULT_AGY_BIN))
        )

        try:
            for orig_idx, acct in enumerate(accounts):
                try:
                    blocked = cached_quota_failure(agy_model, acct["id"])
                except TypeError:
                    blocked = cached_quota_failure(agy_model)
                rem_5h = None
                rem_wk = None
                if blocked and usage_probe_enabled:
                    usage_doc = get_cached_or_probe_usage(
                        acct["id"], agy_bin, acct.get("home"), ttl_seconds=300
                    )
                    exhausted, rem_5h, rem_wk, reset_ep, reset_iso = bucket_status_for_model(usage_doc, agy_model)
                    fetched_at = float(usage_doc.get("fetched_at") or 0.0) if isinstance(usage_doc, dict) else 0.0
                    recorded_at = quota_entry_recorded_at(agy_model, acct["id"])
                    if not exhausted and (rem_5h is not None or rem_wk is not None) and fetched_at > recorded_at:
                        grp = model_usage_group(agy_model)
                        try:
                            cleared = clear_quota_failure(acct["id"], model=agy_model, usage_group=grp)
                        except Exception:
                            cleared = []
                        self.log_message(
                            "AGY quota cooldown cleared by live usage: account=%s model=%s group=%s 5h=%s weekly=%s cleared=%s",
                            acct["id"], agy_model, grp, rem_5h, rem_wk, ",".join(cleared) or agy_model,
                        )
                        blocked = None
                elif not blocked and usage_probe_enabled:
                    usage_doc = get_cached_or_probe_usage(
                        acct["id"], agy_bin, acct.get("home"), ttl_seconds=60
                    )
                    exhausted, rem_5h, rem_wk, reset_ep, reset_iso = bucket_status_for_model(usage_doc, agy_model)
                    if exhausted:
                        secs = max(60, int(reset_ep - time.time())) if reset_ep and reset_ep > time.time() else 3600
                        try:
                            remember_quota_failure(agy_model, secs, acct["id"])
                        except Exception:
                            pass
                        blocked = AgyFailure(
                            429,
                            f"AGY usage waterline reached for model '{agy_model}' (account '{acct['id']}', "
                            f"5h={rem_5h}, weekly={rem_wk}, resets={reset_iso or 'unknown'})",
                            retry_after=secs,
                            hard_quota=True,
                        )
                        if reset_ep and (earliest_reset_epoch is None or reset_ep < earliest_reset_epoch):
                            earliest_reset_epoch = reset_ep
                            earliest_reset_iso = reset_iso
                if blocked:
                    last_blocked = blocked
                    if blocked.retry_after:
                        ep = time.time() + blocked.retry_after
                        if earliest_reset_epoch is None or ep < earliest_reset_epoch:
                            earliest_reset_epoch = ep
                            earliest_reset_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ep))
                    self.log_message("AGY account cooldown: account=%s model=%s remaining=%ss",
                                     acct["id"], agy_model, blocked.retry_after)
                else:
                    candidate_entries.append((orig_idx, acct, rem_5h, rem_wk))
        except (ValueError, OSError, KeyError, TypeError) as err:
            self.send_error_json(503, "api_error", f"Cannot read AGY quota state: {err}", should_retry=False)
            return
        if not candidate_entries:
            handled, fb_notes = self.dispatch_fallback_chain(
                req_data, scenario=scenario, requested_model=requested_model, session_id=session_id
            )
            if handled:
                return
            self.log_message("AGY quota cooldown: model=%s remaining=%ss upstream=not_called fb=%s",
                             agy_model, last_blocked.retry_after, ",".join(fb_notes))
            detail = str(last_blocked)
            if fb_notes and fb_notes != ["fallback-disabled"]:
                reset_hint = f" AGY earliest reset_at: {earliest_reset_iso}." if earliest_reset_iso else ""
                detail = f"{detail}{reset_hint} Fallback chain exhausted ({', '.join(fb_notes)})."
            self.send_error_json(429, "rate_limit_error", detail, last_blocked.retry_after, False)
            return
        # Anthropic Messages defaults to JSON. Auto-mode classifier calls omit
        # stream; returning SSE makes the non-streaming SDK wait/retry instead
        # of receiving the safety verdict. Main chat explicitly sends true.
        stream = req_data.get("stream", False)

        raw_messages = req_data.get("messages", [])
        eff_messages = _effective_messages(raw_messages)
        seen_reminders = set()
        prompt = format_anthropic_to_prompt(
            req_data.get("system"),
            raw_messages,
            req_data.get("tools"),
            seen_reminders=seen_reminders,
        )

        # D4: Session-Sticky (prefer existing warm session) + High-Waterline Cold Start
        warm_enabled = should_use_warm_pool(agy_bin) and eff_messages is not None
        if len(candidate_entries) > 1:
            agy_cwd = ensure_agy_workspace()
            system_digest = _canonical_system_digest(req_data.get("system"))
            tools_digest = _canonical_tools_digest(req_data.get("tools"))

            try:
                from clhub_bridge.agy_rotation import get_active_waterline_fraction

                configured_waterline = get_active_waterline_fraction(
                    model_usage_group(agy_model), default=0.05
                )
            except Exception:
                configured_waterline = 0.05

            def _acct_sort_key(entry):
                orig_idx, acct, rem_5h, rem_wk = entry
                aid = acct["id"]
                sticky_rank = 0 if (
                    warm_enabled and WARM_POOL.has_matching_session(
                        (aid, agy_model, agy_cwd), agy_bin, system_digest, tools_digest, eff_messages
                    )
                ) else 1
                waterline_low = 1 if (
                    (rem_wk is not None and rem_wk <= configured_waterline)
                    or (rem_5h is not None and rem_5h <= configured_waterline)
                ) else 0
                pref_rank = 0 if (preferred_acct and aid == preferred_acct) else 1
                avail = [v for v in (rem_wk, rem_5h) if v is not None]
                waterline_score = -min(avail) if avail else 1.0
                return (sticky_rank, waterline_low, pref_rank, waterline_score, orig_idx)

            candidate_entries.sort(key=_acct_sort_key)

        candidates = [entry[1] for entry in candidate_entries]
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        for idx, acct in enumerate(candidates):
            has_next = idx + 1 < len(candidates)
            if self._handle_agy_attempt(
                req_data, agy_model, requested_model, prompt, msg_id, stream, acct, has_next,
                eff_messages=eff_messages, initial_seen_reminders=seen_reminders,
                scenario=scenario, session_id=session_id,
            ):
                return

    def _handle_agy_attempt(self, req_data, agy_model, requested_model, prompt, msg_id, stream, account, has_next_account,
                            eff_messages=None, initial_seen_reminders=None, scenario="default", session_id=None, allow_warm_acquire=True):
        acct_id = account["id"]
        agy_bin = AGY_BIN if os.path.exists(AGY_BIN) else "agy"
        warm_enabled = should_use_warm_pool(agy_bin) and eff_messages is not None
        agy_cwd = ensure_agy_workspace()
        system_digest = _canonical_system_digest(req_data.get("system"))
        tools_digest = _canonical_tools_digest(req_data.get("tools"))
        session_key = (acct_id, agy_model, agy_cwd)

        warm_session = None
        if warm_enabled and allow_warm_acquire:
            warm_session = WARM_POOL.acquire(
                session_key, agy_bin, system_digest, tools_digest, eff_messages, log_fn=self.log_message
            )
        reused_warm = warm_session is not None

        proc = None
        if warm_session is not None:
            proc = warm_session.proc
            delta_prompt = format_delta_user_prompt(eff_messages[-1], warm_session.seen_reminders)
            wire_prompt = json.dumps({"event": "user", "message": {"content": delta_prompt}}, ensure_ascii=False) + "\n"
            persistent = True
        else:
            input_fmt = "stream-json" if warm_enabled else "text"
            cmd = [
                agy_bin,
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "--model", agy_model,
                "--input-format", input_fmt,
                "--output-format", "stream-json"
            ]
            if agy_model not in AGY_NO_EFFORT_MODELS and not any(
                agy_model.endswith(s) for s in ("-high", "-medium", "-low", "-xhigh", "-max")
            ):
                cmd.extend(["--effort", "low"])

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=agy_cwd,
                    env=build_agy_env(account),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    start_new_session=True
                )
            except Exception as e:
                self.send_error_json(502, "api_error", f"Failed to spawn agy binary: {e}", should_retry=False)
                if proc is not None:
                    kill_process_tree(proc)
                return True

            if warm_enabled:
                warm_session = WarmAgySession(session_key, agy_bin, proc, system_digest, tools_digest)
                warm_session.seen_reminders = set(initial_seen_reminders or ())
                wire_prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
                persistent = True
            else:
                wire_prompt = prompt
                persistent = False

        timeout_max = int(os.environ.get("CLHUB_AGY_TIMEOUT", "300"))
        timeout_inactivity = int(os.environ.get("CLHUB_AGY_INACTIVITY_TIMEOUT", "180"))
        stream_started = False
        pending_ping = False
        completed_cleanly = False
        emitted_text_blocks = []
        emitted_tools = []
        turn_stats = {}

        def ensure_stream_started():
            nonlocal stream_started, pending_ping
            if not stream_started:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Transfer-Encoding', 'chunked')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'close')
                self.end_headers()

                self.send_sse_event('message_start', {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": requested_model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": max(1, len(prompt)//4), "output_tokens": 0}
                    }
                })
                stream_started = True
                if pending_ping:
                    self.send_sse_event('ping', {"type": "ping"})
                    pending_ping = False

        try:
            if stream:
                full_text = ""
                total_output_tokens = 0

                # Streaming block tracking
                next_block_idx = 0
                text_block_idx = None
                text_block_open = False
                tool_calls_emitted = []
                pending_stream_text = ""

                tool_call_tag = "<tool_call>"

                for event in agy_process_events(
                    proc, wire_prompt, self.connection, timeout_max, timeout_inactivity,
                    persistent=persistent,
                    stdout_buf=warm_session.stdout_buf if warm_session else None,
                    stderr_buf=warm_session.stderr_buf if warm_session else None,
                    step_base=warm_session.next_step_base if warm_session else 0,
                    turn_stats=turn_stats,
                ):
                    if event is None:
                        if stream_started:
                            self.send_sse_event('ping', {"type": "ping"})
                        else:
                            pending_ping = True
                        continue
                    try:
                        ev_type = event.get("event")
                        new_delta = ""
                        if ev_type == "step_update":
                            su = event.get("step_update", {})
                            delta = su.get("text_delta")
                            if delta:
                                new_delta = delta
                        elif ev_type == "result":
                            res = event.get("result", {})
                            if res.get("response") and not full_text:
                                new_delta = res.get("response")
                            usage = res.get("usage", {})
                            total_output_tokens = usage.get("output_tokens", 0)

                        if new_delta:
                            ensure_stream_started()
                            full_text += new_delta
                            pending_stream_text += new_delta

                            # Process pending_stream_text for tool_call tags
                            while True:
                                if tool_call_tag in pending_stream_text:
                                    pre_text, post_tag = pending_stream_text.split(tool_call_tag, 1)
                                    if pre_text:
                                        if not text_block_open and text_block_idx is None:
                                            text_block_idx = next_block_idx
                                            next_block_idx += 1
                                            self.send_sse_event('content_block_start', {
                                                "type": "content_block_start",
                                                "index": text_block_idx,
                                                "content_block": {"type": "text", "text": ""}
                                            })
                                            text_block_open = True
                                            emitted_text_blocks.append("")
                                        emitted_text_blocks[-1] += pre_text
                                        self.send_sse_event('content_block_delta', {
                                            "type": "content_block_delta",
                                            "index": text_block_idx,
                                            "delta": {"type": "text_delta", "text": pre_text}
                                        })
                                    if text_block_open:
                                        self.send_sse_event('content_block_stop', {
                                            "type": "content_block_stop",
                                            "index": text_block_idx
                                        })
                                        text_block_open = False
                                        text_block_idx = None

                                    close_tag = "</tool_call>"
                                    close_pos = find_tool_call_close(post_tag, close_tag, final=False)
                                    if close_pos >= 0:
                                        tc_json_str = post_tag[:close_pos]
                                        after_close = post_tag[close_pos + len(close_tag):]
                                        stripped_after = _strip_hallucinated_next_turn(after_close)
                                        if tool_call_tag not in after_close or tool_call_tag not in stripped_after:
                                            after_close = stripped_after
                                        pending_stream_text = after_close
                                        tc_obj = parse_tool_call_json(tc_json_str)
                                        if tc_obj:
                                            tc_name = tc_obj["name"]
                                            tc_args = tc_obj["arguments"]
                                            b_idx = next_block_idx
                                            next_block_idx += 1
                                            call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                                            self.send_sse_event('content_block_start', {
                                                "type": "content_block_start",
                                                "index": b_idx,
                                                "content_block": {"type": "tool_use", "id": call_id, "name": tc_name, "input": {}}
                                            })
                                            self.send_sse_event('content_block_delta', {
                                                "type": "content_block_delta",
                                                "index": b_idx,
                                                "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc_args)}
                                            })
                                            self.send_sse_event('content_block_stop', {
                                                "type": "content_block_stop",
                                                "index": b_idx
                                            })
                                            tool_calls_emitted.append({"name": tc_name, "arguments": tc_args})
                                        continue
                                    else:
                                        pending_stream_text = tool_call_tag + post_tag
                                        break
                                else:
                                    # Once a tool_call has been emitted in this turn, hold trailing text until
                                    # either another <tool_call> appears or EOF so hallucinated tool results
                                    # split across chunks never leak into visible assistant text.
                                    if tool_calls_emitted:
                                        break
                                    # Hold potential unwrapped bare-JSON tool call until EOF
                                    if next_block_idx == 0 and pending_stream_text.lstrip().startswith("{") and len(pending_stream_text) < 65536:
                                        break
                                    hold_back = 0
                                    for i in range(len(tool_call_tag) - 1, 0, -1):
                                        if pending_stream_text.endswith(tool_call_tag[:i]):
                                            hold_back = i
                                            break
                                    if hold_back > 0:
                                        emit_text = pending_stream_text[:-hold_back]
                                        pending_stream_text = pending_stream_text[-hold_back:]
                                    else:
                                        emit_text = pending_stream_text
                                        pending_stream_text = ""

                                    if emit_text:
                                        if not text_block_open and text_block_idx is None:
                                            text_block_idx = next_block_idx
                                            next_block_idx += 1
                                            self.send_sse_event('content_block_start', {
                                                "type": "content_block_start",
                                                "index": text_block_idx,
                                                "content_block": {"type": "text", "text": ""}
                                            })
                                            text_block_open = True
                                            emitted_text_blocks.append("")
                                        emitted_text_blocks[-1] += emit_text
                                        self.send_sse_event('content_block_delta', {
                                            "type": "content_block_delta",
                                            "index": text_block_idx,
                                            "delta": {"type": "text_delta", "text": emit_text}
                                        })
                                    break
                    except (BrokenPipeError, ConnectionResetError, socket.error):
                        raise
                    except Exception:
                        pass

                if not full_text.strip():
                    raise AgyFailure(502, "AGY exited without an assistant response")

                ensure_stream_started()

                if pending_stream_text:
                    tcs, clean_remainder = parse_tool_calls(pending_stream_text)
                    if tcs:
                        if text_block_open:
                            self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": text_block_idx})
                            text_block_open = False
                            text_block_idx = None
                        for tc in tcs:
                            b_idx = next_block_idx
                            next_block_idx += 1
                            call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                            self.send_sse_event('content_block_start', {
                                "type": "content_block_start",
                                "index": b_idx,
                                "content_block": {"type": "tool_use", "id": call_id, "name": tc["name"], "input": {}}
                            })
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": b_idx,
                                "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc["arguments"])}
                            })
                            self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": b_idx})
                            tool_calls_emitted.append(tc)
                    elif clean_remainder:
                        if tool_calls_emitted:
                            clean_remainder = _strip_hallucinated_next_turn(clean_remainder)
                        if not clean_remainder:
                            pass
                        else:
                            if not text_block_open and text_block_idx is None:
                                text_block_idx = next_block_idx
                                next_block_idx += 1
                                self.send_sse_event('content_block_start', {
                                    "type": "content_block_start",
                                    "index": text_block_idx,
                                    "content_block": {"type": "text", "text": ""}
                                })
                                text_block_open = True
                                emitted_text_blocks.append("")
                            emitted_text_blocks[-1] += clean_remainder
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": text_block_idx,
                                "delta": {"type": "text_delta", "text": clean_remainder}
                            })

                if text_block_open:
                    self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": text_block_idx})
                    text_block_open = False
                    text_block_idx = None

                if not tool_calls_emitted:
                    tcs, _ = parse_tool_calls(full_text)
                    if tcs:
                        for tc in tcs:
                            b_idx = next_block_idx
                            next_block_idx += 1
                            call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                            self.send_sse_event('content_block_start', {
                                "type": "content_block_start",
                                "index": b_idx,
                                "content_block": {"type": "tool_use", "id": call_id, "name": tc["name"], "input": {}}
                            })
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": b_idx,
                                "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc["arguments"])}
                            })
                            self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": b_idx})
                            tool_calls_emitted.append(tc)

                if next_block_idx == 0:
                    fallback_text = full_text or " "
                    emitted_text_blocks.append(fallback_text)
                    self.send_sse_event('content_block_start', {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""}
                    })
                    self.send_sse_event('content_block_delta', {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": fallback_text}
                    })
                    self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": 0})

                stop_reason = "tool_use" if tool_calls_emitted else "end_turn"
                emitted_tools = tool_calls_emitted
                self.send_sse_event('message_delta', {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": {"output_tokens": max(1, total_output_tokens or len(full_text)//4)}
                })
                self.send_sse_event('message_stop', {"type": "message_stop"})
                self.end_chunks()
                completed_cleanly = True
            else:
                full_text = ""
                total_output_tokens = 0

                for event in agy_process_events(
                    proc, wire_prompt, self.connection, timeout_max, timeout_inactivity,
                    persistent=persistent,
                    stdout_buf=warm_session.stdout_buf if warm_session else None,
                    stderr_buf=warm_session.stderr_buf if warm_session else None,
                    step_base=warm_session.next_step_base if warm_session else 0,
                    turn_stats=turn_stats,
                ):
                    if event is None:
                        continue
                    try:
                        ev_type = event.get("event")
                        if ev_type == "result":
                            res = event.get("result", {})
                            if res.get("response"):
                                full_text = res["response"]
                            usage = res.get("usage", {})
                            total_output_tokens = usage.get("output_tokens", len(full_text)//4)
                        elif ev_type == "step_update":
                            delta = event.get("step_update", {}).get("text_delta")
                            if delta:
                                full_text += delta
                    except (BrokenPipeError, ConnectionResetError, socket.error):
                        raise
                    except Exception:
                        pass

                if not full_text.strip():
                    raise AgyFailure(502, "AGY exited without an assistant response")

                tool_calls, clean_text = parse_tool_calls(full_text)
                content_blocks = []
                stop_reason = "end_turn"

                if clean_text or not tool_calls:
                    t_val = clean_text or " "
                    emitted_text_blocks.append(t_val)
                    content_blocks.append({"type": "text", "text": t_val})

                if tool_calls:
                    stop_reason = "tool_use"
                    emitted_tools = tool_calls
                    for tc in tool_calls:
                        content_blocks.append({
                            "type": "tool_use",
                            "id": f"toolu_{uuid.uuid4().hex[:20]}",
                            "name": tc["name"],
                            "input": tc["arguments"]
                        })

                resp_body = {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": requested_model,
                    "content": content_blocks,
                    "stop_reason": stop_reason,
                    "usage": {
                        "input_tokens": max(1, len(prompt)//4),
                        "output_tokens": max(1, total_output_tokens or len(full_text)//4)
                    }
                }
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(self._format_ingress_json_body(resp_body, model=requested_model))
                completed_cleanly = True
            if completed_cleanly:
                agy_in = max(1, len(prompt)//4)
                agy_out = max(1, total_output_tokens or len(full_text)//4)
                TELEMETRY.record(
                    scenario, "agy", agy_model,
                    input_tokens=agy_in,
                    output_tokens=agy_out,
                )
                self._record_ledger(
                    "agy", agy_model,
                    scenario=scenario,
                    input_tokens=agy_in,
                    output_tokens=agy_out,
                )
            if completed_cleanly and warm_enabled and warm_session is not None and proc.poll() is None:
                warm_session.msg_count = len(eff_messages)
                warm_session.prefix_digest = _messages_prefix_digest(eff_messages)
                warm_session.last_assistant_sig = _assistant_turn_sig_from_output(emitted_text_blocks, emitted_tools)
                warm_session.turns += 1
                warm_session.next_step_base = turn_stats.get("next_step_base", warm_session.next_step_base)
                WARM_POOL.release(warm_session, log_fn=self.log_message)
                proc = None
            return True
        except AgyFailure as failure:
            raw_lower = (getattr(failure, 'raw', None) or str(failure)).lower()
            is_account_failover = failure.status == 429 or "sign in" in raw_lower or "authentication" in raw_lower
            is_zombie_warm_crash = (
                reused_warm
                and allow_warm_acquire
                and not stream_started
                and not failure.hard_quota
                and not is_account_failover
                and "maximum internal step limit" not in raw_lower
                and not is_client_disconnected(self.connection)
            )
            if is_zombie_warm_crash:
                if proc is not None:
                    kill_process_tree(proc)
                    proc = None
                WARM_POOL.record_evict("error", warm_session, log_fn=self.log_message)
                self.log_message("AGY warm retry: account=%s model=%s reason=%s -> retrying cold",
                                 acct_id, agy_model, str(failure)[:120])
                return self._handle_agy_attempt(
                    req_data, agy_model, requested_model, prompt, msg_id, stream, account, has_next_account,
                    eff_messages=eff_messages, initial_seen_reminders=initial_seen_reminders,
                    scenario=scenario, session_id=session_id, allow_warm_acquire=False,
                )
            self.log_message("AGY failure: account=%s model=%s status=%s hard_quota=%s retry_after=%s",
                             acct_id, agy_model, failure.status, failure.hard_quota, failure.retry_after)
            if failure.hard_quota:
                try:
                    remember_quota_failure(agy_model, failure.retry_after, acct_id)
                except (OSError, ValueError, KeyError, TypeError) as err:
                    failure = AgyFailure(503, f"Cannot persist AGY quota cooldown: {err}")
            if not stream_started and has_next_account and is_account_failover:
                self.log_message("AGY account failover: account=%s model=%s status=%s -> trying next AGY account",
                                 acct_id, agy_model, failure.status)
                return False
            if not stream_started and failure.status in (429, 502, 503, 504):
                handled, _ = self.dispatch_fallback_chain(
                    req_data, scenario=scenario, requested_model=requested_model, session_id=session_id
                )
                if handled:
                    return True
            raw = getattr(failure, 'raw', None)
            message = describe_agy_failure(raw, agy_model, proc.returncode)[1] if raw else str(failure)
            err_type = "rate_limit_error" if failure.status == 429 else "api_error"
            try:
                if stream and stream_started:
                    self.send_sse_event('error', {"type": "error", "error": {"type": err_type, "message": message}})
                    self.end_chunks()
                else:
                    self.send_error_json(failure.status, err_type, message, failure.retry_after,
                                         False if (failure.hard_quota or failure.status >= 500) else None)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return True
        except TimeoutError as te:
            if proc is not None:
                kill_process_tree(proc)
                proc = None
            if reused_warm and allow_warm_acquire and not stream_started and not is_client_disconnected(self.connection):
                WARM_POOL.record_evict("error", warm_session, log_fn=self.log_message)
                self.log_message("AGY warm retry: account=%s model=%s reason=timeout -> retrying cold",
                                 acct_id, agy_model)
                return self._handle_agy_attempt(
                    req_data, agy_model, requested_model, prompt, msg_id, stream, account, has_next_account,
                    eff_messages=eff_messages, initial_seen_reminders=initial_seen_reminders,
                    scenario=scenario, session_id=session_id, allow_warm_acquire=False,
                )
            self.log_message("AGY timeout: account=%s model=%s reason=%s", acct_id, agy_model, te)
            if not stream_started:
                handled, _ = self.dispatch_fallback_chain(
                    req_data, scenario=scenario, requested_model=requested_model, session_id=session_id
                )
                if handled:
                    return True
            if stream:
                try:
                    ensure_stream_started()
                    self.send_sse_event('error', {
                        "type": "error",
                        "error": {"type": "api_error", "message": str(te)}
                    })
                    self.end_chunks()
                except Exception:
                    pass
            else:
                try:
                    self.send_error_json(504, "timeout_error", str(te), should_retry=False)
                except Exception:
                    pass
            return True
        except (BrokenPipeError, ConnectionResetError, socket.error) as sock_err:
            if reused_warm and allow_warm_acquire and not stream_started and not is_client_disconnected(self.connection):
                if proc is not None:
                    kill_process_tree(proc)
                    proc = None
                WARM_POOL.record_evict("error", warm_session, log_fn=self.log_message)
                self.log_message("AGY warm retry: account=%s model=%s reason=%s -> retrying cold",
                                 acct_id, agy_model, sock_err)
                return self._handle_agy_attempt(
                    req_data, agy_model, requested_model, prompt, msg_id, stream, account, has_next_account,
                    eff_messages=eff_messages, initial_seen_reminders=initial_seen_reminders,
                    scenario=scenario, session_id=session_id, allow_warm_acquire=False,
                )
            return True
        finally:
            if proc is not None:
                kill_process_tree(proc)

def fetch_server_health(port, timeout=2.0):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
            if isinstance(data, dict) and data.get("status") in ("clhub", "clagy"):
                return data
    except Exception:
        pass
    return None

def check_server_health(port):
    return fetch_server_health(port) is not None

def _wait_for_pid_exit(pid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        time.sleep(0.05)
    return False

def _terminate_pid(pid, sigterm_timeout=3.0, sigkill_timeout=2.0):
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "already_exited"
    if _wait_for_pid_exit(pid, timeout=sigterm_timeout):
        return True, "sigterm"
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, "sigterm"
    if _wait_for_pid_exit(pid, timeout=sigkill_timeout):
        return True, "sigkill"
    return False, "timeout"

def main():
    parser = argparse.ArgumentParser(description="clhub bridge - Universal Multi-Provider Gateway for Claude Code")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default: {DEFAULT_PORT})")
    parser.add_argument("--daemon", action="store_true", help="Run server as a daemon process")
    parser.add_argument("--stop", action="store_true", help="Stop existing daemon on specified port")
    parser.add_argument("--status", action="store_true", help="Check server status on specified port")
    args = parser.parse_args()

    pid_file = os.path.expanduser(f"~/.claude-agy/bridge_{args.port}.pid")
    os.makedirs(os.path.dirname(pid_file), mode=0o700, exist_ok=True)

    if args.status:
        if check_server_health(args.port):
            print(f"clhub bridge is RUNNING and healthy on port {args.port}.")
            sys.exit(0)
        else:
            print(f"clhub bridge is NOT running or unhealthy on port {args.port}.")
            sys.exit(1)

    if args.stop:
        try:
            stop_timeout = max(0.1, float(os.environ.get("CLHUB_STOP_TIMEOUT", "3.0")))
        except ValueError:
            stop_timeout = 3.0

        def _cleanup_pid_file():
            try:
                os.unlink(pid_file)
            except OSError:
                pass

        stopped = False
        pid_from_file = None
        if os.path.exists(pid_file):
            try:
                with open(pid_file, "r") as f:
                    pid_from_file = int(f.read().strip())
            except Exception as e:
                print(f"Warning: invalid pid file {pid_file}: {e}", file=sys.stderr)
                _cleanup_pid_file()

        if pid_from_file is not None and pid_from_file > 1 and pid_from_file != os.getpid():
            try:
                exited, mode = _terminate_pid(pid_from_file, sigterm_timeout=stop_timeout)
            except Exception as e:
                print(f"Error: failed to stop clhub daemon on port {args.port} (PID {pid_from_file}): {e}", file=sys.stderr)
                sys.exit(1)
            if exited:
                _cleanup_pid_file()
                if mode != "already_exited":
                    suffix = ", SIGKILL)." if mode == "sigkill" else ")."
                    print(f"Stopped clhub daemon on port {args.port} (PID {pid_from_file}{suffix}")
                    stopped = True
            else:
                print(f"Error: clhub daemon on port {args.port} (PID {pid_from_file}) did not exit.", file=sys.stderr)
                sys.exit(1)

        if not stopped:
            health = fetch_server_health(args.port)
            if health is not None:
                health_pid = health.get("pid")
                if (
                    isinstance(health_pid, int)
                    and not isinstance(health_pid, bool)
                    and health_pid > 1
                    and health_pid != os.getpid()
                ):
                    try:
                        exited, mode = _terminate_pid(health_pid, sigterm_timeout=stop_timeout)
                    except Exception as e:
                        print(f"Error: failed to stop clhub daemon on port {args.port} via /health PID {health_pid}: {e}", file=sys.stderr)
                        sys.exit(1)
                    if exited:
                        _cleanup_pid_file()
                        suffix = " (SIGKILL)." if mode == "sigkill" else "."
                        print(f"Stopped clhub daemon on port {args.port} via /health PID {health_pid}{suffix}")
                        stopped = True
                    else:
                        print(f"Error: clhub daemon on port {args.port} (PID {health_pid}) did not exit.", file=sys.stderr)
                        sys.exit(1)
                else:
                    print(f"Warning: port {args.port} is responding to health checks, but no matching pid was found.", file=sys.stderr)
                    sys.exit(1)
            else:
                _cleanup_pid_file()
        sys.exit(0)

    if check_server_health(args.port):
        print(f"clhub bridge is already running and healthy on port {args.port}.")
        sys.exit(0)

    server = ThreadedHTTPServer(('127.0.0.1', args.port), ClagyHandler)
    # Claim the listener before publishing its PID; a losing parallel launcher
    # must not replace the live daemon's PID file.
    get_or_create_bridge_token()
    fd, tmp = tempfile.mkstemp(prefix=".bridge-pid-", dir=os.path.dirname(pid_file))
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))
    os.replace(tmp, pid_file)
    def _handle_sigterm(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, _handle_sigterm)
    print(f"clhub bridge listening on http://127.0.0.1:{args.port}...")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        WARM_POOL.close_all()
        server.server_close()
        if os.path.exists(pid_file):
            try:
                with open(pid_file, "r") as f:
                    recorded = f.read().strip()
                if recorded == str(os.getpid()):
                    os.unlink(pid_file)
            except Exception:
                pass

if __name__ == "__main__":
    main()
