#!/usr/bin/env python3
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    from clhub_bridge.endpoints import apply_endpoint_overrides
except ImportError:
    apply_endpoint_overrides = None

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REGISTRY_FILE = os.path.join(REPO_DIR, "providers.json")
DEFAULT_CACHE_FILE = os.path.expanduser("~/.claude-agy/models_cache.json")
DEFAULT_CODEX_CACHE_FILE = os.path.expanduser("~/.codex/models_cache.json")
DEFAULT_TTL_SECONDS = 6 * 3600

AGY_KNOWN_DESCRIPTIONS = {
    "gemini-3.8-flash-high": ("Google Antigravity Flash 主力模型（快速响应/日常编程）", "claude-sonnet-4-6"),
    "gemini-3.8-flash-medium": ("Google Antigravity Flash 均衡推理（较快响应）", "claude-sonnet-4-6"),
    "gemini-3.8-flash-low": ("Google Antigravity Flash 轻量推理（极速响应）", "claude-sonnet-4-6"),
    "gemini-4-neon-xhigh": ("Google Antigravity Neon 最高深度推理（极限难题）", "claude-opus-4-6"),
    "gemini-4-neon-high": ("Google Antigravity Neon 深度思考模型（高难度任务）", "claude-opus-4-6"),
    "gemini-4-neon-medium": ("Google Antigravity Neon 均衡深度模型（质量与速度平衡）", "claude-opus-4-6"),
    "gemini-4-neon-low": ("Google Antigravity Neon 轻量深度模型（快速思考）", "claude-opus-4-6"),
    "gemini-4-carbon-high": ("Google Antigravity Carbon 深度思考模型（复杂任务）", "claude-opus-4-6"),
    "gemini-4-carbon-medium": ("Google Antigravity Carbon 均衡主力模型（日常编码/推理）", "claude-sonnet-4-6"),
    "gemini-4-carbon-low": ("Google Antigravity Carbon 轻量模型（快速响应/省额度）", "claude-sonnet-4-6"),
    "gemini-helium-xhigh": ("Google Antigravity Helium 最高深度推理（极限难题）", "claude-opus-4-6"),
    "gemini-helium-high": ("Google Antigravity Helium 深度思考模型（高难度任务）", "claude-opus-4-6"),
    "gemini-helium-medium": ("Google Antigravity Helium 均衡深度模型（质量与速度平衡）", "claude-opus-4-6"),
    "gemini-helium-low": ("Google Antigravity Helium 轻量深度模型（快速思考）", "claude-opus-4-6"),
    "gemini-4-hydrogen-xhigh": ("Google Antigravity Hydrogen 最高深度推理（极限难题）", "claude-opus-4-6"),
    "gemini-4-hydrogen-high": ("Google Antigravity Hydrogen 深度思考模型（高难度任务）", "claude-opus-4-6"),
    "gemini-4-hydrogen-medium": ("Google Antigravity Hydrogen 均衡深度模型（质量与速度平衡）", "claude-opus-4-6"),
    "gemini-4-hydrogen-low": ("Google Antigravity Hydrogen 轻量深度模型（快速思考）", "claude-opus-4-6"),
    "gemini-4-argon-high": ("Google Antigravity Argon 深度思考模型（高难度/复杂架构）", "claude-opus-4-6"),
    "gemini-4-argon-medium": ("Google Antigravity Argon 均衡思考模型（常规复杂任务）", "claude-opus-4-6"),
    "gemini-4-argon-low": ("Google Antigravity Argon 轻量思考模型（快速深度分析）", "claude-opus-4-6"),
    "gemini-pro-orchestrator-neon": ("Google Antigravity Orchestrator Neon 编排模型", "claude-opus-4-6"),
    "gemini-pro-orchestrator": ("Google Antigravity Orchestrator Carbon 编排模型", "claude-opus-4-6"),
    "gemini-pro-orchestrator-argon": ("Google Antigravity Orchestrator Argon 编排模型", "claude-opus-4-6"),
    "claude-opus-5-5-high": ("Antigravity Claude Opus 5.5 深度推理（高难度任务）", "claude-opus-4-6"),
    "claude-opus-5-5-medium": ("Antigravity Claude Opus 5.5 均衡推理（主力高质量）", "claude-opus-4-6"),
    "claude-opus-5-5-low": ("Antigravity Claude Opus 5.5 轻量推理（快速旗舰响应）", "claude-opus-4-6"),
    "claude-sonnet-5-5-high": ("Antigravity Claude Sonnet 5.5 高推理（日常编程与工程）", "claude-sonnet-4-6"),
    "claude-sonnet-5-5-medium": ("Antigravity Claude Sonnet 5.5 均衡推理（高效日常开发）", "claude-sonnet-4-6"),
    "claude-sonnet-5-5-low": ("Antigravity Claude Sonnet 5.5 轻量推理（快速日常问答）", "claude-sonnet-4-6"),
    "gpt-oss-120b-medium": ("Antigravity GPT-OSS 120B 开源推理模型（均衡档）", "claude-sonnet-4-6"),
}


def get_cache_file(cache_path=None):
    return cache_path or os.environ.get("CLHUB_MODELS_CACHE_FILE") or DEFAULT_CACHE_FILE


def get_ttl_seconds():
    raw = os.environ.get("CLHUB_MODEL_SYNC_TTL", "")
    try:
        val = int(raw)
        if val >= 0:
            return val
    except ValueError:
        pass
    return DEFAULT_TTL_SECONDS


def load_registry(registry_path=None):
    path = registry_path or DEFAULT_REGISTRY_FILE
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    providers = data.get("providers", []) if isinstance(data, dict) else []
    if apply_endpoint_overrides is not None:
        return apply_endpoint_overrides(providers)
    return providers


def get_registry_provider(provider_id, registry_path=None):
    for p in load_registry(registry_path):
        if p.get("id") == provider_id or provider_id in p.get("aliases", []):
            return p
    return None


def _atomic_write_json(path, payload):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    lock_path = path + ".lock"
    fd_lock = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd_lock, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


def load_cache(cache_path=None):
    path = get_cache_file(cache_path)
    for candidate in (path, path + ".bak"):
        if not os.path.exists(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("providers"), dict):
                return data
        except Exception:
            continue
    return {"schema_version": 1, "providers": {}}


def _resolve_api_key(provider):
    key_env = provider.get("key_env")
    if key_env and os.environ.get(key_env):
        return os.environ.get(key_env)
    alt_env = provider.get("alt_env")
    if alt_env and os.environ.get(alt_env):
        return os.environ.get(alt_env)
    pid = provider.get("id", "")
    for base in ("~/.config/clhub/keys", "~/.config/clagy/keys"):
        key_file = os.path.expanduser(os.path.join(base, pid))
        if os.path.exists(key_file) and os.path.getsize(key_file) > 0:
            try:
                with open(key_file, "r", encoding="utf-8") as f:
                    k = f.read().strip()
                    if k:
                        return k
            except Exception:
                pass
    return None


def _humanize_model_id(model_id):
    parts = re.split(r"[-_]+", model_id)
    titled = []
    for p in parts:
        low = p.lower()
        if low in ("gpt", "oss", "ai", "glm"):
            titled.append(p.upper())
        elif low == "xhigh":
            titled.append("(XHigh)")
        elif low in ("high", "medium", "low"):
            titled.append(f"({p.capitalize()})")
        else:
            titled.append(p.capitalize())
    return " ".join(titled)


def _infer_behaves_as(model_id):
    low = model_id.lower()
    if any(k in low for k in ("flash", "sonnet", "mini", "haiku", "oss", "turbo", "air")):
        return "claude-sonnet-4-6"
    return "claude-opus-4-6"


def fetch_agy_models(agy_bin=None, timeout=10):
    exe = agy_bin or os.environ.get("AGY_BIN") or shutil.which("agy") or "/Users/huanghao/.local/bin/agy"
    if not exe or not os.path.exists(exe):
        return None
    proc = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        return None
    items = []
    seen = set()
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("fetching "):
            continue
        if "\t" in line:
            model_id, label = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            model_id = parts[0]
            label = parts[1] if len(parts) > 1 else _humanize_model_id(model_id)
        model_id = model_id.strip()
        label = label.strip() or _humanize_model_id(model_id)
        if model_id and model_id not in seen:
            seen.add(model_id)
            items.append({"id": model_id, "label": label})
    return items or None


def fetch_codex_models(codex_cache_path=None):
    path = codex_cache_path or os.environ.get("CLHUB_CODEX_CACHE_FILE") or DEFAULT_CODEX_CACHE_FILE
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    raw_models = data.get("models", data) if isinstance(data, dict) else data
    if not isinstance(raw_models, list):
        return None
    items = []
    seen = set()
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        if m.get("visibility") and m.get("visibility") != "list":
            continue
        model_id = (m.get("slug") or m.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        label = (m.get("display_name") or _humanize_model_id(model_id)).strip()
        items.append({"id": model_id, "label": label})
    return items or None


def fetch_ollama_models(base_url="http://127.0.0.1:11434", timeout=2):
    url = base_url.rstrip("/") + "/api/tags"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        data = json.load(resp)
    items = []
    seen = set()
    for m in data.get("models", []):
        name = (m.get("name") or "").strip()
        if name and name not in seen:
            seen.add(name)
            items.append({"id": name, "label": name})
    return items or None


def fetch_api_models(provider, timeout=5):
    api_key = _resolve_api_key(provider)
    if not api_key:
        return None
    base_url = (provider.get("base_url") or "").rstrip("/")
    if not base_url:
        return None
    proto = provider.get("protocol", "")
    urls = [base_url + "/v1/models", base_url + "/models"] if proto == "anthropic" else [base_url + "/models"]
    headers = {
        "Authorization": f"Bearer {api_key}",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    for url in urls:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            raw_list = data.get("data", []) if isinstance(data, dict) else []
            items = []
            seen = set()
            for m in raw_list:
                mid = (m.get("id") if isinstance(m, dict) else str(m)).strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    items.append({"id": mid, "label": mid})
            if items:
                return items
        except Exception:
            continue
    return None


def sync_provider(provider_id, force=False, registry_path=None, cache_path=None, agy_bin=None, codex_cache_path=None):
    provider = get_registry_provider(provider_id, registry_path=registry_path)
    if not provider:
        return None
    pid = provider["id"]
    cache = load_cache(cache_path=cache_path)
    existing = cache["providers"].get(pid)
    now = int(time.time())
    ttl = get_ttl_seconds()
    if not force and existing and (now - existing.get("synced_at", 0)) < ttl and existing.get("models"):
        return existing

    fetched = None
    source = None
    try:
        if pid == "agy":
            fetched = fetch_agy_models(agy_bin=agy_bin)
            source = "agy models"
        elif pid == "codex":
            fetched = fetch_codex_models(codex_cache_path=codex_cache_path)
            source = "codex models_cache.json"
        elif pid == "ollama":
            fetched = fetch_ollama_models(provider.get("base_url", "http://127.0.0.1:11434"))
            source = "ollama /api/tags"
        elif provider.get("auth") == "api":
            fetched = fetch_api_models(provider)
            source = "api /models"
    except Exception:
        fetched = None

    if fetched:
        entry = {
            "synced_at": now,
            "source": source,
            "models": fetched,
            "verification": "unverified",
            "selection_basis": "model-list-sync-only",
        }
        cache["providers"][pid] = entry
        _atomic_write_json(get_cache_file(cache_path), cache)
        return entry
    return existing


def sync_all(force=False, registry_path=None, cache_path=None):
    results = {}
    for p in load_registry(registry_path=registry_path):
        pid = p.get("id")
        if pid:
            results[pid] = sync_provider(pid, force=force, registry_path=registry_path, cache_path=cache_path)
    return results


def get_provider_model_entries(provider_id, registry_path=None, cache_path=None):
    provider = get_registry_provider(provider_id, registry_path=registry_path)
    pid = provider["id"] if provider else provider_id
    cache = load_cache(cache_path=cache_path)
    cached = cache["providers"].get(pid, {}).get("models")
    if cached:
        if provider and provider.get("models"):
            reg_order = {mid: idx for idx, mid in enumerate(provider["models"])}
            return sorted(cached, key=lambda item: reg_order.get(item["id"], len(reg_order)))
        return cached
    if provider:
        return [{"id": m, "label": _humanize_model_id(m)} for m in provider.get("models", [])]
    return []


def get_provider_models(provider_id, registry_path=None, cache_path=None):
    return [item["id"] for item in get_provider_model_entries(provider_id, registry_path=registry_path, cache_path=cache_path)]


def get_default_model(provider_id, registry_path=None, cache_path=None):
    provider = get_registry_provider(provider_id, registry_path=registry_path)
    models = get_provider_models(provider_id, registry_path=registry_path, cache_path=cache_path)
    reg_default = provider.get("default_model", "") if provider else ""
    if provider_id == "codex" and models:
        return models[0]
    if reg_default and (not models or reg_default in models):
        return reg_default
    if models:
        return models[0]
    return reg_default


def build_model_picker(provider_id, registry_path=None, cache_path=None):
    entries = get_provider_model_entries(provider_id, registry_path=registry_path, cache_path=cache_path)
    options = []
    for item in entries:
        model_id = item["id"]
        label = item.get("label") or _humanize_model_id(model_id)
        if provider_id == "agy" and model_id in AGY_KNOWN_DESCRIPTIONS:
            desc, behaves_as = AGY_KNOWN_DESCRIPTIONS[model_id]
        else:
            desc = f"{provider_id.upper()} 模型（{label}）"
            behaves_as = _infer_behaves_as(model_id)
        options.append({
            "model": model_id,
            "label": label,
            "description": desc,
            "behavesAs": behaves_as,
        })
    return {
        "replaceBuiltInOptions": True,
        "options": options,
    }


def sync_profile_model_picker(profile_dir, provider_id="agy", registry_path=None, cache_path=None):
    settings_path = os.path.join(profile_dir, "settings.json")
    model_picker = build_model_picker(provider_id, registry_path=registry_path, cache_path=cache_path)
    if not model_picker["options"]:
        return False
    default_model = get_default_model(provider_id, registry_path=registry_path, cache_path=cache_path) or model_picker["options"][0]["model"]
    os.makedirs(profile_dir, mode=0o700, exist_ok=True)
    lock_path = settings_path + ".lock"
    fd_lock = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd_lock, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
        except FileNotFoundError:
            settings = {}
        if settings.get("modelPicker") != model_picker or not settings.get("model"):
            settings["modelPicker"] = model_picker
            settings["model"] = settings.get("model") or default_model
            if os.path.exists(settings_path):
                shutil.copy2(settings_path, settings_path + ".bak")
            fd, tmp_path = tempfile.mkstemp(prefix=".settings-", dir=profile_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(settings, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, settings_path)
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="clhub model synchronization helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Sync models for one or all providers")
    p_sync.add_argument("target", nargs="?", default="all")
    p_sync.add_argument("--force", action="store_true")
    p_sync.add_argument("--quiet", action="store_true")

    p_picker = sub.add_parser("picker", help="Sync modelPicker into profile settings.json")
    p_picker.add_argument("profile_dir")
    p_picker.add_argument("provider_id", nargs="?", default="agy")

    p_default = sub.add_parser("default", help="Print resolved default model for provider")
    p_default.add_argument("provider_id")

    args = parser.parse_args(argv)
    if args.cmd == "sync":
        if args.target == "all":
            results = sync_all(force=args.force)
            if not args.quiet:
                for pid, entry in results.items():
                    if entry and entry.get("models"):
                        ver = entry.get("verification", "unverified")
                        print(f"  [SYNCED] {pid:<10} {len(entry['models']):>3} models (source: {entry.get('source')}, verification: {ver})")
                    else:
                        print(f"  [SKIP]   {pid:<10} using providers.json fallback")
        else:
            entry = sync_provider(args.target, force=args.force)
            if not args.quiet:
                if entry and entry.get("models"):
                    ver = entry.get("verification", "unverified")
                    print(f"  [SYNCED] {args.target:<10} {len(entry['models']):>3} models (source: {entry.get('source')}, verification: {ver})")
                else:
                    print(f"  [SKIP]   {args.target:<10} using providers.json fallback")
    elif args.cmd == "picker":
        sync_profile_model_picker(args.profile_dir, args.provider_id)
    elif args.cmd == "default":
        print(get_default_model(args.provider_id))


if __name__ == "__main__":
    main()
