"""3-tier zero-dependency tool argument JSON repair for OpenAI SSE & AGY XML tool calls."""

from __future__ import annotations

import ast
import json
import re
from typing import Any, Tuple


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


_VALID_JSON_ESCAPES = frozenset('"\\/bfnrtu')
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _escape_control_chars_in_strings(text: str) -> str:
    """Escape raw control chars and invalid backslash escapes inside JSON double-quoted strings."""
    out = []
    in_str = False
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\":
                if i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in _VALID_JSON_ESCAPES:
                        if nxt == "u" and not (i + 5 < n and all(c in _HEX_CHARS for c in text[i + 2:i + 6])):
                            out.append("\\\\")
                        else:
                            out.append("\\")
                            out.append(nxt)
                            i += 2
                            continue
                    else:
                        out.append("\\\\")
                else:
                    out.append("\\\\")
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            elif ord(ch) < 0x20:
                out.append(f"\\u{ord(ch):04x}")
            else:
                out.append(ch)
        else:
            out.append(ch)
            if ch == '"':
                in_str = True
        i += 1
    return "".join(out)


def _replace_json_literals_outside_strings(text: str) -> str:
    """Replace unquoted JSON true/false/null literals with Python True/False/None."""
    out = []
    in_str = None
    escaped = False
    n = len(text)
    i = 0
    mapping = {"true": "True", "false": "False", "null": "None"}
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            ident = text[i:j]
            out.append(mapping.get(ident, ident))
            i = j
            continue
        out.append(ch)
        i += 1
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
        py_candidate = _replace_json_literals_outside_strings(candidate)
        parsed = ast.literal_eval(py_candidate)
        if isinstance(parsed, dict):
            return parsed, json.dumps(parsed, ensure_ascii=False)
    except Exception:
        pass

    # Tier 3: safe fallback
    return {}, "{}"


def find_tool_call_close(post_tag: str, close_tag: str = "</tool_call>", *, final: bool = False) -> int:
    """Find the true closing `</tool_call>` outside JSON string literals and nested braces.

    Prevents splitting inside Bash/Edit/Write tool arguments that literally contain `</tool_call>`.
    When `final=True` (EOF flush), falls back to the first outside-string `</tool_call>` (or last `</tool_call>` if quotes were unclosed).
    """
    in_str = None
    escaped = False
    brace_depth = 0
    seen_open_brace = False
    first_outside_str_close = -1
    n = len(post_tag)
    close_len = len(close_tag)

    i = 0
    while i < n:
        ch = post_tag[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        else:
            if ch == "<" and i + close_len <= n and post_tag.startswith(close_tag, i):
                if not seen_open_brace or brace_depth == 0:
                    return i
                if first_outside_str_close < 0:
                    first_outside_str_close = i
            if ch in ('"', "'"):
                in_str = ch
            elif ch == "{":
                brace_depth += 1
                seen_open_brace = True
            elif ch == "}" and brace_depth > 0:
                brace_depth -= 1
        i += 1

    if final:
        if first_outside_str_close >= 0:
            return first_outside_str_close
        return post_tag.rfind(close_tag)
    return -1


def extract_tool_calls_balanced(
    text: str,
    open_tag: str = "<tool_call>",
    close_tag: str = "</tool_call>",
) -> Tuple[list, str]:
    """Extract all `<tool_call>...</tool_call>` blocks using JSON-string-aware matching."""
    tool_calls = []
    clean_parts = []
    cursor = 0
    n = len(text)
    open_len = len(open_tag)
    close_len = len(close_tag)

    while cursor < n:
        start = text.find(open_tag, cursor)
        if start < 0:
            clean_parts.append(text[cursor:])
            break
        clean_parts.append(text[cursor:start])
        post_start = start + open_len
        rel_close = find_tool_call_close(text[post_start:], close_tag, final=True)
        if rel_close < 0:
            tail = text[post_start:]
            if tail.lstrip().startswith("{"):
                parsed = parse_tool_call_json(tail)
                if parsed:
                    tool_calls.append(parsed)
                    break
            clean_parts.append(text[start:])
            break
        tc_raw = text[post_start:post_start + rel_close]
        parsed = parse_tool_call_json(tc_raw)
        if parsed:
            tool_calls.append(parsed)
        cursor = post_start + rel_close + close_len

    return tool_calls, "".join(clean_parts).strip()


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
