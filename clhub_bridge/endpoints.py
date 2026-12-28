"""Per-provider endpoint, region, and protocol override management for clhub.

Stores strictly non-secret routing overrides (base_url, protocol, preset, optional
default_model) under ~/.config/clhub/endpoints/<provider_id>.json so users can
seamlessly switch China vs Global endpoints or Coding/Token Plan endpoints across
`clhub`, `bridge.py`, `clhub ping`, `clhub export`, `model_sync.py`, and `clhub.app`.

Zero external dependencies (Python 3.8+ standard library only). Never stores API
keys, OAuth tokens, or touches host Claude configs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
from typing import Any, Dict, List, Optional

PROVIDER_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,40}$")
PRESET_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,40}$")
ALLOWED_PROTOCOLS = frozenset({"anthropic", "openai-chat"})
FORBIDDEN_FIELD_SUBSTRINGS = ("key", "token", "secret", "password", "auth")

# Verified official regional / subscription-plan presets (non-secret metadata only)
PROVIDER_PRESETS: Dict[str, Dict[str, Dict[str, str]]] = {
    "zai": {
        "cn": {
            "label": "中国大陆站 (open.bigmodel.cn)",
            "base_url": "https://open.bigmodel.cn/api/anthropic",
            "protocol": "anthropic",
        },
        "global": {
            "label": "国际站 (api.z.ai)",
            "base_url": "https://api.z.ai/api/anthropic",
            "protocol": "anthropic",
        },
    },
    "kimi": {
        "cn": {
            "label": "中国大陆站 (api.moonshot.cn)",
            "base_url": "https://api.moonshot.cn/anthropic",
            "protocol": "anthropic",
        },
        "coding": {
            "label": "Kimi Code 会员订阅 (api.kimi.com/coding)",
            "base_url": "https://api.kimi.com/coding",
            "protocol": "anthropic",
            "default_model": "kimi-for-coding",
        },
        "global": {
            "label": "国际站 (api.moonshot.ai)",
            "base_url": "https://api.moonshot.ai/anthropic",
            "protocol": "anthropic",
        },
    },
    "minimax": {
        "cn": {
            "label": "中国大陆站 (api.minimaxi.com)",
            "base_url": "https://api.minimaxi.com/anthropic",
            "protocol": "anthropic",
        },
        "global": {
            "label": "国际站 (api.minimax.io)",
            "base_url": "https://api.minimax.io/anthropic",
            "protocol": "anthropic",
        },
    },
    "qwen": {
        "cn_api": {
            "label": "国内按量 API (dashscope.aliyuncs.com)",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "protocol": "openai-chat",
        },
        "cn_coding": {
            "label": "百炼 Coding Plan 国内 (sk-sp-)",
            "base_url": "https://coding.dashscope.aliyuncs.com/apps/anthropic",
            "protocol": "anthropic",
            "default_model": "qwen3.7-plus",
        },
        "intl_coding": {
            "label": "百炼 Coding Plan 国际 (sk-sp-)",
            "base_url": "https://coding-intl.dashscope.aliyuncs.com/apps/anthropic",
            "protocol": "anthropic",
            "default_model": "qwen3.7-plus",
        },
        "intl_api": {
            "label": "国际按量 API (dashscope-intl)",
            "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "protocol": "openai-chat",
        },
    },
    "mimo": {
        "api": {
            "label": "按量 API (api.xiaomimimo.com)",
            "base_url": "https://api.xiaomimimo.com/anthropic",
            "protocol": "anthropic",
        },
        "token_plan_cn": {
            "label": "Token Plan 国内包月 (tp- / ttp-)",
            "base_url": "https://token-plan-cn.xiaomimimo.com/anthropic",
            "protocol": "anthropic",
        },
        "token_plan_sgp": {
            "label": "Token Plan 新加坡包月 (tp- / ttp-)",
            "base_url": "https://token-plan-sgp.xiaomimimo.com/anthropic",
            "protocol": "anthropic",
        },
    },
}


def get_endpoints_dir(endpoints_dir: Optional[str] = None) -> str:
    if endpoints_dir:
        return os.path.abspath(os.path.expanduser(endpoints_dir))
    env_dir = os.environ.get("CLHUB_ENDPOINTS_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.expanduser("~/.config/clhub/endpoints")


def validate_provider_id(provider_id: str) -> str:
    pid = (provider_id or "").strip()
    if not PROVIDER_ID_RE.match(pid):
        raise ValueError(f"Invalid provider id: {provider_id!r}")
    return pid


def validate_base_url(base_url: str) -> str:
    raw = (base_url or "").strip().rstrip("/")
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("base_url must be a non-empty URL without whitespace")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"base_url must use http:// or https:// with a valid host: {base_url!r}")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not contain embedded credentials")
    return raw


def validate_protocol(protocol: Optional[str]) -> Optional[str]:
    if protocol is None:
        return None
    proto = protocol.strip()
    if not proto:
        return None
    if proto not in ALLOWED_PROTOCOLS:
        raise ValueError(f"Unsupported protocol {protocol!r}; allowed: {sorted(ALLOWED_PROTOCOLS)}")
    return proto


def _sanitize_override_doc(doc: Any) -> Optional[Dict[str, str]]:
    if not isinstance(doc, dict):
        return None
    # Reject any accidental secret-like keys defensively
    for k in doc.keys():
        kl = str(k).lower()
        if any(bad in kl for bad in FORBIDDEN_FIELD_SUBSTRINGS):
            return None

    out: Dict[str, str] = {}
    raw_url = doc.get("base_url")
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            out["base_url"] = validate_base_url(raw_url)
        except ValueError:
            return None

    raw_proto = doc.get("protocol")
    if isinstance(raw_proto, str) and raw_proto.strip():
        try:
            valid_proto = validate_protocol(raw_proto)
            if valid_proto:
                out["protocol"] = valid_proto
        except ValueError:
            return None

    raw_preset = doc.get("preset")
    if isinstance(raw_preset, str) and PRESET_ID_RE.match(raw_preset.strip()):
        out["preset"] = raw_preset.strip()

    raw_model = doc.get("default_model")
    if isinstance(raw_model, str):
        m = raw_model.strip()
        if m and not any(ch.isspace() for ch in m) and len(m) <= 128:
            out["default_model"] = m

    return out if out else None


def load_endpoint_override(provider_id: str, endpoints_dir: Optional[str] = None) -> Optional[Dict[str, str]]:
    try:
        pid = validate_provider_id(provider_id)
    except ValueError:
        return None
    folder = get_endpoints_dir(endpoints_dir)
    path = os.path.join(folder, f"{pid}.json")
    try:
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            return None
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    return _sanitize_override_doc(doc)


def apply_endpoint_override(
    provider: Dict[str, Any],
    endpoints_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Return a copy of provider dict with any user endpoint override applied."""
    merged = dict(provider)
    if isinstance(provider.get("models"), list):
        merged["models"] = list(provider["models"])
    pid = str(provider.get("id") or "")
    override = load_endpoint_override(pid, endpoints_dir=endpoints_dir)
    if not override:
        return merged

    if "base_url" in override:
        merged["base_url"] = override["base_url"]
    if "protocol" in override:
        merged["protocol"] = override["protocol"]
    if "default_model" in override:
        override_model = override["default_model"]
        # Silent fallback for retired legacy WenQuPool models so existing users never hit 404.
        if pid in ("wenyuan_pool", "wenqu_pool") and override_model in (
            "claude-sonnet-4-5",
            "claude-opus-4-5",
            "gpt-5",
            "gemini-2.5-pro",
            "deepseek-chat",
        ):
            override_model = "deepseek-v4.1-flash-1214"
        merged["default_model"] = override_model
        merged["endpoint_default_model"] = override_model
        models = merged.get("models")
        if isinstance(models, list) and override_model not in models:
            models.insert(0, override_model)
    if "preset" in override:
        merged["endpoint_preset"] = override["preset"]
    merged["endpoint_overridden"] = True
    return merged


def apply_endpoint_overrides(
    providers: List[Dict[str, Any]],
    endpoints_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    return [apply_endpoint_override(p, endpoints_dir=endpoints_dir) for p in providers]


def save_endpoint_override(
    provider_id: str,
    *,
    base_url: str,
    protocol: Optional[str] = None,
    preset: Optional[str] = None,
    default_model: Optional[str] = None,
    endpoints_dir: Optional[str] = None,
) -> str:
    pid = validate_provider_id(provider_id)
    clean_url = validate_base_url(base_url)
    clean_proto = validate_protocol(protocol)

    payload: Dict[str, Any] = {
        "base_url": clean_url,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if clean_proto:
        payload["protocol"] = clean_proto
    if preset:
        clean_preset = preset.strip()
        if not PRESET_ID_RE.match(clean_preset):
            raise ValueError(f"Invalid preset name: {preset!r}")
        payload["preset"] = clean_preset
    if default_model:
        m = default_model.strip()
        if not m or any(ch.isspace() for ch in m):
            raise ValueError(f"Invalid default_model: {default_model!r}")
        payload["default_model"] = m

    folder = get_endpoints_dir(endpoints_dir)
    parent = os.path.dirname(folder)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass

    target_path = os.path.join(folder, f"{pid}.json")
    fd, tmp_path = tempfile.mkstemp(prefix=f".{pid}-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target_path


def apply_preset(
    provider_id: str,
    preset_id: str,
    *,
    endpoints_dir: Optional[str] = None,
) -> Dict[str, Any]:
    pid = validate_provider_id(provider_id)
    presets = PROVIDER_PRESETS.get(pid)
    if not presets or preset_id not in presets:
        available = ", ".join(sorted(presets.keys())) if presets else "none"
        raise ValueError(f"Unknown preset '{preset_id}' for provider '{pid}'. Available: {available}")
    spec = presets[preset_id]
    path = save_endpoint_override(
        pid,
        base_url=spec["base_url"],
        protocol=spec.get("protocol"),
        preset=preset_id,
        default_model=spec.get("default_model"),
        endpoints_dir=endpoints_dir,
    )
    return {
        "provider": pid,
        "preset": preset_id,
        "label": spec.get("label", preset_id),
        "base_url": spec["base_url"],
        "protocol": spec.get("protocol"),
        "default_model": spec.get("default_model"),
        "path": path,
    }


def clear_endpoint_override(provider_id: str, endpoints_dir: Optional[str] = None) -> bool:
    pid = validate_provider_id(provider_id)
    folder = get_endpoints_dir(endpoints_dir)
    path = os.path.join(folder, f"{pid}.json")
    try:
        if os.path.exists(path):
            os.unlink(path)
            return True
    except OSError:
        pass
    return False


def list_all_overrides(endpoints_dir: Optional[str] = None) -> Dict[str, Dict[str, str]]:
    folder = get_endpoints_dir(endpoints_dir)
    result: Dict[str, Dict[str, str]] = {}
    try:
        if not os.path.isdir(folder):
            return result
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            pid = name[:-5]
            ov = load_endpoint_override(pid, endpoints_dir=folder)
            if ov:
                result[pid] = ov
    except OSError:
        return result
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub endpoint",
        description="Manage per-provider regional/plan endpoint & protocol overrides.",
    )
    sub = parser.add_subparsers(dest="action")

    p_list = sub.add_parser("list", help="List active endpoint overrides and available presets")
    p_list.add_argument("--json", action="store_true")

    p_show = sub.add_parser("show", help="Show active endpoint override for a provider")
    p_show.add_argument("provider")
    p_show.add_argument("--json", action="store_true")

    p_preset = sub.add_parser("preset", help="Apply a built-in regional or subscription-plan preset")
    p_preset.add_argument("provider")
    p_preset.add_argument("preset_name")
    p_preset.add_argument("--json", action="store_true")

    p_set = sub.add_parser("set", help="Set a custom base_url and optional protocol/model")
    p_set.add_argument("provider")
    p_set.add_argument("base_url")
    p_set.add_argument("--protocol", choices=sorted(ALLOWED_PROTOCOLS), default=None)
    p_set.add_argument("--preset", default="custom")
    p_set.add_argument("--model", dest="default_model", default=None)
    p_set.add_argument("--json", action="store_true")

    p_clear = sub.add_parser("clear", help="Remove custom endpoint override and restore registry default")
    p_clear.add_argument("provider")
    p_clear.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    action = args.action or "list"

    try:
        if action == "list":
            overrides = list_all_overrides()
            if getattr(args, "json", False):
                print(json.dumps({"overrides": overrides, "presets": PROVIDER_PRESETS}, indent=2, ensure_ascii=False))
                return 0
            print("=== CLHUB ENDPOINT OVERRIDES ===")
            if not overrides:
                print("  (none - all providers using providers.json defaults)")
            else:
                for pid, ov in overrides.items():
                    print(
                        f"  {pid:<10} [{ov.get('preset', 'custom')}] "
                        f"{ov.get('protocol', '-'):<11} {ov.get('base_url', '')}"
                        + (f" (model={ov['default_model']})" if ov.get("default_model") else "")
                    )
            print("\nBuilt-in presets (clhub endpoint preset <provider> <preset>):")
            for pid, pmap in PROVIDER_PRESETS.items():
                names = ", ".join(pmap.keys())
                print(f"  {pid:<10} {names}")
            return 0

        if action == "show":
            pid = validate_provider_id(args.provider)
            ov = load_endpoint_override(pid)
            payload = {"provider": pid, "override": ov, "presets": PROVIDER_PRESETS.get(pid, {})}
            if args.json:
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            else:
                if ov:
                    print(f"{pid}: {ov}")
                else:
                    print(f"{pid}: using default from providers.json")
            return 0

        if action == "preset":
            res = apply_preset(args.provider, args.preset_name)
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"Applied preset '{res['preset']}' for {res['provider']}: {res['base_url']} ({res['protocol']})")
            return 0

        if action == "set":
            path = save_endpoint_override(
                args.provider,
                base_url=args.base_url,
                protocol=args.protocol,
                preset=args.preset,
                default_model=args.default_model,
            )
            ov = load_endpoint_override(args.provider)
            if args.json:
                print(json.dumps({"provider": args.provider, "path": path, "override": ov}, indent=2, ensure_ascii=False))
            else:
                print(f"Saved endpoint override for {args.provider} -> {path}")
            return 0

        if action == "clear":
            removed = clear_endpoint_override(args.provider)
            if args.json:
                print(json.dumps({"provider": args.provider, "cleared": removed}, indent=2, ensure_ascii=False))
            else:
                print(f"Cleared override for {args.provider}" if removed else f"No override set for {args.provider}")
            return 0

    except ValueError as err:
        print(f"clhub endpoint error: {err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
