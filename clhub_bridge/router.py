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


def load_router_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = config_path or os.environ.get("CLHUB_ROUTER_CONFIG") or os.path.expanduser("~/.claude-agy/router.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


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
