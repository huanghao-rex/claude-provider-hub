"""3-tier zero-dependency tool argument JSON repair for OpenAI SSE & AGY XML tool calls."""

from __future__ import annotations

import ast
import json
import re
from typing import Any, Tuple


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _escape_control_chars_in_strings(text: str) -> str:
    """Escape raw newline/CR/tab characters appearing inside JSON double-quoted strings."""
    out = []
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            else:
                out.append(ch)
        else:
            out.append(ch)
            if ch == '"':
                in_str = True
    return "".join(out)


def _close_truncated_json(text: str) -> str:
    """Close unbalanced string quote and trailing braces/brackets on truncated output."""
    stack = []
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]") and stack and stack[-1] == ch:
                stack.pop()

    repaired = text
    if in_str:
        if escaped:
            repaired += "\\"
        repaired += '"'
    repaired = _TRAILING_COMMA_RE.sub(r"\1", repaired)
    if stack:
        repaired += "".join(reversed(stack))
    return repaired


def _extract_object_slice(text: str) -> str:
    m = _FENCE_RE.match(text)
    if m:
        text = m.group(1)
    start = text.find("{")
    if start > 0:
        text = text[start:]
    return text.strip()


def repair_tool_json(raw: Any) -> Tuple[dict, str]:
    """Parse tool arguments using 3-tier stdlib repair.

    Returns (parsed_dict, canonical_json_str). Never raises on malformed input.
    """
    if isinstance(raw, dict):
        return raw, json.dumps(raw, ensure_ascii=False)
    if raw is None:
        return {}, "{}"
    text = str(raw).strip()
    if not text:
        return {}, "{}"

    # Tier 1: strict json.loads
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed, json.dumps(parsed, ensure_ascii=False)
        return {"value": parsed}, json.dumps({"value": parsed}, ensure_ascii=False)
    except Exception:
        pass

    # Tier 2a: strip fences, escape control chars, drop trailing commas, close truncation
    candidate = _extract_object_slice(text)
    candidate = _escape_control_chars_in_strings(candidate)
    candidate = _TRAILING_COMMA_RE.sub(r"\1", candidate)
    for attempt in (candidate, _close_truncated_json(candidate)):
        try:
            parsed = json.loads(attempt)
            if isinstance(parsed, dict):
                return parsed, json.dumps(parsed, ensure_ascii=False)
        except Exception:
            pass

    # Tier 2b: Python-style single-quoted literal dict (safe ast.literal_eval only)
    try:
        py_candidate = re.sub(r"\btrue\b", "True", candidate)
        py_candidate = re.sub(r"\bfalse\b", "False", py_candidate)
        py_candidate = re.sub(r"\bnull\b", "None", py_candidate)
        parsed = ast.literal_eval(py_candidate)
        if isinstance(parsed, dict):
            return parsed, json.dumps(parsed, ensure_ascii=False)
    except Exception:
        pass

    # Tier 3: safe fallback
    return {}, "{}"


def parse_tool_call_json(raw: str) -> dict | None:
    """Parse an AGY <tool_call>{name, arguments}</tool_call> JSON block with repair."""
    parsed, _ = repair_tool_json(raw)
    if not parsed or not parsed.get("name"):
        return None
    args = parsed.get("arguments", {})
    if isinstance(args, str):
        args, _ = repair_tool_json(args)
    elif not isinstance(args, dict):
        args = {}
    return {"name": str(parsed["name"]), "arguments": args}
