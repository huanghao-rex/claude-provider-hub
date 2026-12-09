"""Scenario-based intelligent router (P0-2) following Gemini 4 Carbon's precedence rules."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from .transformers import (
    estimate_request_tokens,
    request_has_multimodal,
    request_has_web_search_tool,
)


_SUBAGENT_TAG_RE = re.compile(
    r"<(?:CLHUB|CCR)-SUBAGENT-MODEL>(.*?)</(?:CLHUB|CCR)-SUBAGENT-MODEL>",
    re.DOTALL | re.IGNORECASE,
)


class SessionUsageLRU:
    """Thread-safe bounded LRU tracking last real provider input_tokens per Claude session."""

    def __init__(self, max_size: int = 100):
        self._max_size = max(1, int(max_size))
        self._lock = threading.Lock()
        self._data: "OrderedDict[str, int]" = OrderedDict()

    def get(self, session_id: Optional[str]) -> Optional[int]:
        if not session_id:
            return None
        with self._lock:
            val = self._data.get(session_id)
            if val is not None:
                self._data.move_to_end(session_id)
            return val

    def set(self, session_id: Optional[str], input_tokens: int) -> None:
        if not session_id or not isinstance(input_tokens, int) or input_tokens <= 0:
            return
        with self._lock:
            self._data[session_id] = input_tokens
            self._data.move_to_end(session_id)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)


def extract_session_id(req_data: Dict[str, Any]) -> Optional[str]:
    meta = req_data.get("metadata")
    if isinstance(meta, dict):
        uid = meta.get("user_id")
        if isinstance(uid, str) and "_session_" in uid:
            sid = uid.split("_session_", 1)[1].strip()
            if sid:
                return sid
    return None


def extract_subagent_tag(req_data: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    """Extract and strip <CLHUB-SUBAGENT-MODEL>...</CLHUB-SUBAGENT-MODEL> from system prompt."""
    system = req_data.get("system")
    if isinstance(system, list):
        for idx, block in enumerate(system):
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                m = _SUBAGENT_TAG_RE.search(block["text"])
                if m:
                    captured = m.group(1).strip()
                    cloned = copy.deepcopy(req_data)
                    cloned["system"][idx]["text"] = _SUBAGENT_TAG_RE.sub("", block["text"], count=1).lstrip()
                    return captured, cloned
    elif isinstance(system, str):
        m = _SUBAGENT_TAG_RE.search(system)
        if m:
            captured = m.group(1).strip()
            cloned = copy.deepcopy(req_data)
            cloned["system"] = _SUBAGENT_TAG_RE.sub("", system, count=1).lstrip()
            return captured, cloned
    return None, req_data


def _parse_route_spec(spec: Optional[str]) -> Optional[Tuple[str, str]]:
    if not spec or not isinstance(spec, str):
        return None
    text = spec.strip()
    if not text or text.lower() in ("off", "none", "0", "false"):
        return None
    if "," in text:
        p, m = text.split(",", 1)
        p, m = p.strip(), m.strip()
        if p and m:
            return p, m
    return None


ROUTE_SCENARIO_KEYS = ("background", "image", "longContext", "webSearch", "think")
_SCENARIO_ENV_MAP = {
    "background": "CLHUB_BACKGROUND_ROUTE",
    "image": "CLHUB_IMAGE_ROUTE",
    "longContext": "CLHUB_LONG_CONTEXT_ROUTE",
    "webSearch": "CLHUB_WEBSEARCH_ROUTE",
    "think": "CLHUB_THINK_ROUTE",
}
_SCENARIO_ALIASES = {
    "background": "background",
    "bg": "background",
    "image": "image",
    "multimodal": "image",
    "longcontext": "longContext",
    "long-context": "longContext",
    "long_context": "longContext",
    "websearch": "webSearch",
    "web-search": "webSearch",
    "web_search": "webSearch",
    "think": "think",
    "thinking": "think",
}


def router_config_path(config_path: Optional[str] = None) -> str:
    return os.path.abspath(
        os.path.expanduser(config_path or os.environ.get("CLHUB_ROUTER_CONFIG") or "~/.claude-agy/router.json")
    )


def load_router_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = router_config_path(config_path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_router_config(cfg: Dict[str, Any], config_path: Optional[str] = None) -> str:
    """Atomically save router.json with 0o600 permissions."""
    import tempfile

    path = router_config_path(config_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".router-", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return path


@dataclass
class RouteDecision:
    provider_id: str
    model: str
    scenario: str
    est_tokens: int
    has_multimodal: bool
    session_id: Optional[str]
    mutated_req_data: Dict[str, Any]
    overridden: bool = False


def route_request(
    default_provider_id: str,
    req_data: Dict[str, Any],
    *,
    providers_by_id: Dict[str, Dict[str, Any]],
    has_key: Callable[[str], bool],
    usage_lru: Optional[SessionUsageLRU] = None,
    config: Optional[Dict[str, Any]] = None,
) -> RouteDecision:
    """Resolve target (provider_id, model, scenario) with Carbon's exact safety precedence:

    1. Explicit `provider,model` in req_data["model"]
    2. `image` (multimodal image/PDF) — intercepts BEFORE background; never routes to deepseek/ollama
    3. `longContext` (>96K est OR hysteresis >96K last_usage & >20K est) — intercepts BEFORE background
    4. `<CLHUB-SUBAGENT-MODEL>` tag (stripped from system)
    5. `background` (haiku model) -> deepseek,deepseek-chat (100% zero AGY 5h consumption)
    6. `webSearch` (tools contains web_search*)
    7. `think` (req_data["thinking"] enabled)
    8. `default`
    """
    cfg = config if config is not None else load_router_config()
    smart_env = os.environ.get("CLHUB_SMART_ROUTING", "1").strip().lower()
    smart_enabled = smart_env not in ("0", "false", "off", "no") and cfg.get("enabled", True) is not False

    requested_model = str(req_data.get("model") or "")
    session_id = extract_session_id(req_data)
    est_tokens = estimate_request_tokens(req_data)
    has_multimodal = request_has_multimodal(req_data)
    last_input = usage_lru.get(session_id) if usage_lru is not None else None

    long_threshold = int(
        os.environ.get("CLHUB_LONG_CONTEXT_THRESHOLD")
        or cfg.get("longContextThreshold")
        or 96_000
    )
    hysteresis_floor = int(cfg.get("longContextHysteresisFloor") or 20_000)

    def can_use_route(spec: Optional[Tuple[str, str]], *, allow_text_only: bool = True) -> bool:
        if not spec:
            return False
        pid, _ = spec
        if pid not in providers_by_id:
            return False
        if not allow_text_only and pid in ("deepseek", "ollama"):
            return False
        if pid == "agy":
            return True
        if providers_by_id[pid].get("auth") == "local":
            return True
        return has_key(pid)

    # 1. Explicit provider,model override
    explicit = _parse_route_spec(requested_model)
    if explicit and explicit[0] in providers_by_id:
        mutated = dict(req_data, model=explicit[1])
        return RouteDecision(
            provider_id=explicit[0],
            model=explicit[1],
            scenario="explicit",
            est_tokens=est_tokens,
            has_multimodal=has_multimodal,
            session_id=session_id,
            mutated_req_data=mutated,
            overridden=(explicit[0] != default_provider_id),
        )

    # Extract subagent tag early so system prompt is always cleaned
    subagent_raw, cleaned_req = extract_subagent_tag(req_data)

    # 2. Multimodal guard (MUST intercept BEFORE background!)
    if has_multimodal:
        img_route = _parse_route_spec(os.environ.get("CLHUB_IMAGE_ROUTE") or cfg.get("image"))
        if smart_enabled and can_use_route(img_route, allow_text_only=False):
            pid, mdl = img_route  # type: ignore[misc]
            mutated = dict(cleaned_req, model=mdl)
            return RouteDecision(pid, mdl, "image", est_tokens, True, session_id, mutated, overridden=(pid != default_provider_id))
        return RouteDecision(default_provider_id, requested_model, "image", est_tokens, True, session_id, cleaned_req)

    # 3. Long context guard with hysteresis (MUST intercept BEFORE background!)
    is_long = (est_tokens > long_threshold) or (
        last_input is not None and last_input > long_threshold and est_tokens > hysteresis_floor
    )
    if is_long:
        long_route = _parse_route_spec(os.environ.get("CLHUB_LONG_CONTEXT_ROUTE") or cfg.get("longContext"))
        if smart_enabled and can_use_route(long_route, allow_text_only=False):
            pid, mdl = long_route  # type: ignore[misc]
            mutated = dict(cleaned_req, model=mdl)
            return RouteDecision(pid, mdl, "longContext", est_tokens, False, session_id, mutated, overridden=(pid != default_provider_id))
        return RouteDecision(default_provider_id, requested_model, "longContext", est_tokens, False, session_id, cleaned_req)

    # 4. Subagent tag override
    if subagent_raw:
        sub_spec = _parse_route_spec(subagent_raw)
        if sub_spec and can_use_route(sub_spec):
            pid, mdl = sub_spec
            mutated = dict(cleaned_req, model=mdl)
            return RouteDecision(pid, mdl, "subagent", est_tokens, False, session_id, mutated, overridden=(pid != default_provider_id))
        if subagent_raw:
            mutated = dict(cleaned_req, model=subagent_raw)
            return RouteDecision(default_provider_id, subagent_raw, "subagent", est_tokens, False, session_id, mutated)

    # 5. Background (Haiku / clhub default Haiku tier) -> default deepseek,deepseek-chat to save 100% AGY 5h quota
    model_lower = requested_model.lower()
    bg_match_flash = os.environ.get("CLHUB_BACKGROUND_MATCH_FLASH_MEDIUM", "1").strip().lower() not in ("0", "false", "off")
    is_background = ("haiku" in model_lower) or (bg_match_flash and model_lower == "gemini-3.8-flash-medium")
    if is_background and smart_enabled and default_provider_id == "agy":
        bg_env = os.environ.get("CLHUB_BACKGROUND_ROUTE")
        if bg_env is not None:
            bg_spec = _parse_route_spec(bg_env)
        elif "background" in cfg:
            bg_spec = _parse_route_spec(cfg.get("background"))
        else:
            bg_spec = ("deepseek", "deepseek-chat")
        if can_use_route(bg_spec):
            pid, mdl = bg_spec  # type: ignore[misc]
            mutated = dict(cleaned_req, model=mdl)
            return RouteDecision(pid, mdl, "background", est_tokens, False, session_id, mutated, overridden=(pid != default_provider_id))

    # 6. WebSearch scenario
    if request_has_web_search_tool(cleaned_req):
        ws_spec = _parse_route_spec(os.environ.get("CLHUB_WEBSEARCH_ROUTE") or cfg.get("webSearch"))
        if smart_enabled and can_use_route(ws_spec):
            pid, mdl = ws_spec  # type: ignore[misc]
            mutated = dict(cleaned_req, model=mdl)
            return RouteDecision(pid, mdl, "webSearch", est_tokens, False, session_id, mutated, overridden=(pid != default_provider_id))
        return RouteDecision(default_provider_id, requested_model, "webSearch", est_tokens, False, session_id, cleaned_req)

    # 7. Think scenario
    thinking_cfg = cleaned_req.get("thinking")
    is_think = isinstance(thinking_cfg, dict) and thinking_cfg.get("type") not in (None, "disabled")
    if is_think:
        think_spec = _parse_route_spec(os.environ.get("CLHUB_THINK_ROUTE") or cfg.get("think"))
        if smart_enabled and can_use_route(think_spec):
            pid, mdl = think_spec  # type: ignore[misc]
            mutated = dict(cleaned_req, model=mdl)
            return RouteDecision(pid, mdl, "think", est_tokens, False, session_id, mutated, overridden=(pid != default_provider_id))
        return RouteDecision(default_provider_id, requested_model, "think", est_tokens, False, session_id, cleaned_req)

    # 8. Default
    return RouteDecision(default_provider_id, requested_model, "default", est_tokens, False, session_id, cleaned_req)


def _load_providers_map(registry_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    reg = registry_path or os.path.join(base_dir, "providers.json")
    try:
        with open(reg, "r", encoding="utf-8") as f:
            provs = json.load(f).get("providers", [])
        return {str(p["id"]): p for p in provs if isinstance(p, dict) and p.get("id")}
    except Exception:
        return {}


def _provider_has_key(pid: str, providers_by_id: Dict[str, Dict[str, Any]]) -> bool:
    info = providers_by_id.get(pid) or {}
    auth = info.get("auth")
    if pid == "agy" or auth in ("subscription", "local"):
        return True
    for env_key in (info.get("key_env"), info.get("alt_env")):
        if env_key and os.environ.get(str(env_key)):
            return True
    for base in ("~/.config/clhub/keys", "~/.config/clagy/keys"):
        kf = os.path.expanduser(os.path.join(base, pid))
        if os.path.isfile(kf) and os.path.getsize(kf) > 0:
            return True
    return False


def _validate_route_value(val: str) -> str:
    raw = (val or "").strip()
    if raw.lower() in ("off", "none", "0", "false"):
        return "off"
    parsed = _parse_route_spec(raw)
    if not parsed:
        raise ValueError(f"Invalid route spec '{val}'. Expected 'provider,model' or 'off'.")
    return f"{parsed[0]},{parsed[1]}"


def collect_router_status(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = router_config_path(config_path)
    cfg = load_router_config(path)
    smart_env = os.environ.get("CLHUB_SMART_ROUTING", "1").strip().lower()
    enabled = smart_env not in ("0", "false", "off", "no") and cfg.get("enabled", True) is not False
    long_threshold = int(
        os.environ.get("CLHUB_LONG_CONTEXT_THRESHOLD")
        or cfg.get("longContextThreshold")
        or 96_000
    )
    hysteresis_floor = int(cfg.get("longContextHysteresisFloor") or 20_000)

    scenarios: Dict[str, Dict[str, Any]] = {}
    for key in ROUTE_SCENARIO_KEYS:
        env_name = _SCENARIO_ENV_MAP[key]
        env_val = os.environ.get(env_name)
        file_val = cfg.get(key)
        if env_val is not None:
            eff = env_val
            source = f"env:{env_name}"
        elif key in cfg:
            eff = file_val
            source = "file"
        elif key == "background":
            eff = "deepseek,deepseek-chat"
            source = "builtin-default"
        else:
            eff = None
            source = "unset"
        scenarios[key] = {
            "effective": eff,
            "source": source,
            "parsed": list(_parse_route_spec(eff)) if isinstance(eff, str) and _parse_route_spec(eff) else None,
        }

    return {
        "config_file": path,
        "config_exists": os.path.isfile(path),
        "enabled": enabled,
        "file_enabled": cfg.get("enabled", True) is not False,
        "smart_routing_env": os.environ.get("CLHUB_SMART_ROUTING"),
        "longContextThreshold": long_threshold,
        "longContextHysteresisFloor": hysteresis_floor,
        "scenarios": scenarios,
    }


def format_router_status(status: Dict[str, Any]) -> str:
    lines = [
        "=== CLHUB SMART ROUTING RULES ===",
        f"Config File     : {status['config_file']}"
        + (" (present)" if status.get("config_exists") else " (not created)"),
        f"Smart Routing   : {'ENABLED' if status.get('enabled') else 'DISABLED'}",
        f"Long Context    : threshold={status['longContextThreshold']:,} tokens "
        f"(hysteresis_floor={status['longContextHysteresisFloor']:,})",
        "",
        f"{'SCENARIO':<14} {'TARGET (provider,model)':<34} {'SOURCE'}",
        "-" * 70,
    ]
    for key in ROUTE_SCENARIO_KEYS:
        sc = (status.get("scenarios") or {}).get(key) or {}
        eff = sc.get("effective") or "-"
        lines.append(f"{key:<14} {str(eff):<34} {sc.get('source', 'unset')}")
    return "\n".join(lines)


def build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="clhub route",
        description="Inspect, configure, and dry-run clhub smart scenario routing rules (~/.claude-agy/router.json).",
    )
    sub = parser.add_subparsers(dest="command")

    p_show = sub.add_parser("show", help="Show effective smart routing rules (default)")
    p_show.add_argument("--json", action="store_true")

    p_set = sub.add_parser("set", help="Update smart routing rules in router.json")
    p_set.add_argument("--enabled", choices=["true", "false"], help="Enable or disable smart routing")
    p_set.add_argument("--background", help="Route for background/haiku tasks (provider,model or off)")
    p_set.add_argument("--image", help="Route for multimodal image/PDF requests (provider,model or off)")
    p_set.add_argument("--long-context", dest="long_context", help="Route for long-context requests (provider,model or off)")
    p_set.add_argument("--web-search", dest="web_search", help="Route for web_search tool requests (provider,model or off)")
    p_set.add_argument("--think", help="Route for extended-thinking requests (provider,model or off)")
    p_set.add_argument("--long-threshold", dest="long_threshold", type=int, help="Long-context token threshold (default: 96000)")
    p_set.add_argument("--hysteresis-floor", dest="hysteresis_floor", type=int, help="Long-context hysteresis floor (default: 20000)")
    p_set.add_argument("--json", action="store_true")

    p_clr = sub.add_parser("clear", help="Clear one scenario rule or reset all rules")
    p_clr.add_argument("scenario", nargs="?", help="Scenario name: background, image, longContext, webSearch, think")
    p_clr.add_argument("--all", dest="clear_all", action="store_true", help="Reset all router.json overrides")
    p_clr.add_argument("--json", action="store_true")

    p_dry = sub.add_parser("dry-run", help="Simulate routing decision for a synthetic request")
    p_dry.add_argument("--provider", default="agy", help="Default entry provider ID (default: agy)")
    p_dry.add_argument("--model", default="claude-sonnet-4-6", help="Requested model name")
    p_dry.add_argument("--tokens", type=int, default=1000, help="Approximate request token count")
    p_dry.add_argument("--multimodal", action="store_true", help="Include an image block in the synthetic request")
    p_dry.add_argument("--web-search", dest="web_search", action="store_true", help="Include a web_search tool")
    p_dry.add_argument("--think", action="store_true", help="Enable thinking mode")
    p_dry.add_argument("--subagent", help="Inject <CLHUB-SUBAGENT-MODEL>SPEC</CLHUB-SUBAGENT-MODEL>")
    p_dry.add_argument("--last-input", dest="last_input", type=int, default=None, help="Simulate prior session input_tokens for hysteresis")
    p_dry.add_argument("--json", action="store_true")

    return parser


def main(argv=None) -> int:
    import sys

    args_list = list(argv) if argv is not None else sys.argv[1:]
    known = {"show", "set", "clear", "dry-run", "-h", "--help"}
    if not args_list or (args_list[0] not in known):
        args_list = ["show"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)
    cmd = args.command or "show"

    try:
        if cmd == "show":
            st = collect_router_status()
            if args.json:
                print(json.dumps(st, indent=2, ensure_ascii=False))
            else:
                print(format_router_status(st))
            return 0

        if cmd == "set":
            cfg = load_router_config()
            changed = False
            if args.enabled is not None:
                cfg["enabled"] = args.enabled == "true"
                changed = True
            for field, key in (
                ("background", "background"),
                ("image", "image"),
                ("long_context", "longContext"),
                ("web_search", "webSearch"),
                ("think", "think"),
            ):
                val = getattr(args, field, None)
                if val is not None:
                    cfg[key] = _validate_route_value(val)
                    changed = True
            if args.long_threshold is not None:
                if args.long_threshold <= 0:
                    raise ValueError("--long-threshold must be positive.")
                cfg["longContextThreshold"] = int(args.long_threshold)
                changed = True
            if args.hysteresis_floor is not None:
                if args.hysteresis_floor < 0:
                    raise ValueError("--hysteresis-floor must be >= 0.")
                cfg["longContextHysteresisFloor"] = int(args.hysteresis_floor)
                changed = True
            if not changed:
                raise ValueError("Nothing to update. Pass at least one option (e.g. --background deepseek,deepseek-chat).")
            save_router_config(cfg)
            st = collect_router_status()
            if args.json:
                print(json.dumps(st, indent=2, ensure_ascii=False))
            else:
                print(format_router_status(st))
            return 0

        if cmd == "clear":
            cfg = load_router_config()
            if args.clear_all:
                save_router_config({})
            else:
                raw_sc = (args.scenario or "").strip().lower()
                canonical = _SCENARIO_ALIASES.get(raw_sc)
                if not canonical:
                    raise ValueError(
                        f"Unknown scenario '{args.scenario}'. Choose one of: {', '.join(ROUTE_SCENARIO_KEYS)} or --all."
                    )
                cfg.pop(canonical, None)
                save_router_config(cfg)
            st = collect_router_status()
            if args.json:
                print(json.dumps(st, indent=2, ensure_ascii=False))
            else:
                print(format_router_status(st))
            return 0

        if cmd == "dry-run":
            providers_by_id = _load_providers_map()
            if args.provider not in providers_by_id:
                raise ValueError(f"Unknown provider '{args.provider}'.")
            content: Any
            text_payload = "a" * max(0, int(args.tokens) * 4)
            if args.multimodal:
                content = [
                    {"type": "text", "text": text_payload},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}},
                ]
            else:
                content = text_payload or "hello"
            req: Dict[str, Any] = {
                "model": args.model,
                "messages": [{"role": "user", "content": content}],
            }
            if args.web_search:
                req["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]
            if args.think:
                req["thinking"] = {"type": "enabled", "budget_tokens": 4096}
            if args.subagent:
                req["system"] = f"<CLHUB-SUBAGENT-MODEL>{args.subagent}</CLHUB-SUBAGENT-MODEL>"
            lru = None
            if args.last_input is not None:
                req["metadata"] = {"user_id": "dryrun_session_preview"}
                lru = SessionUsageLRU()
                lru.set("preview", int(args.last_input))
            dec = route_request(
                args.provider,
                req,
                providers_by_id=providers_by_id,
                has_key=lambda pid: _provider_has_key(pid, providers_by_id),
                usage_lru=lru,
            )
            out = {
                "input_provider": args.provider,
                "input_model": args.model,
                "scenario": dec.scenario,
                "target_provider": dec.provider_id,
                "target_model": dec.model,
                "overridden": dec.overridden,
                "est_tokens": dec.est_tokens,
                "has_multimodal": dec.has_multimodal,
            }
            if args.json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print("=== CLHUB ROUTE DRY-RUN ===")
                print(f"Input    : provider={out['input_provider']} model={out['input_model']} (est_tokens={out['est_tokens']})")
                print(f"Scenario : {out['scenario']}")
                print(f"Resolved : provider={out['target_provider']} model={out['target_model']} (overridden={out['overridden']})")
            return 0
    except ValueError as err:
        print(f"clhub route error: {err}", file=sys.stderr)
        return 2

    parser.print_help()
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
