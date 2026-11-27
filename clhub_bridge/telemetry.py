"""Zero-delay SSE usage tap and per-scenario/provider cache telemetry."""

from __future__ import annotations

import json
import threading
from typing import Any, Dict, Tuple


class AnthropicSSEUsageTap:
    """Sidecar parser extracting Anthropic SSE usage metrics without delaying forwarded chunks."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.input_tokens = 0
        self.cache_read_tokens = 0
        self.cache_creation_tokens = 0
        self.output_tokens = 0

    def _consume_line(self, raw_line: bytes) -> None:
        line = raw_line.strip()
        if not line.startswith(b"data:") or b'"usage"' not in line:
            return
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            return
        try:
            doc = json.loads(payload.decode("utf-8", errors="ignore"))
        except Exception:
            return
        if not isinstance(doc, dict):
            return

        ev_type = doc.get("type")
        usage: Any = None
        if ev_type == "message_start" and isinstance(doc.get("message"), dict):
            usage = doc["message"].get("usage")
        elif isinstance(doc.get("usage"), dict):
            usage = doc.get("usage")
        if not isinstance(usage, dict):
            return

        if isinstance(usage.get("input_tokens"), int) and usage["input_tokens"] >= 0:
            self.input_tokens = usage["input_tokens"]
        if isinstance(usage.get("cache_read_input_tokens"), int) and usage["cache_read_input_tokens"] >= 0:
            self.cache_read_tokens = usage["cache_read_input_tokens"]
        if isinstance(usage.get("cache_creation_input_tokens"), int) and usage["cache_creation_input_tokens"] >= 0:
            self.cache_creation_tokens = usage["cache_creation_input_tokens"]
        # Anthropic message_delta.usage.output_tokens is cumulative across the turn: overwrite, never sum.
        if isinstance(usage.get("output_tokens"), int) and usage["output_tokens"] >= 0:
            self.output_tokens = usage["output_tokens"]

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf.extend(chunk)
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            self._consume_line(line)

    def finish(self) -> Tuple[int, int, int, int]:
        if self._buf:
            self._consume_line(bytes(self._buf))
            self._buf.clear()
        return (
            self.input_tokens,
            self.cache_read_tokens,
            self.cache_creation_tokens,
            self.output_tokens,
        )


class UsageTelemetry:
    """Thread-safe counter aggregating requests, token usage, cache hits, and paid fallbacks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[str, Dict[str, Any]] = {}
        self._paid_fallbacks = 0

    def record(
        self,
        scenario: str,
        provider_id: str,
        model: str,
        *,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        output_tokens: int = 0,
        paid_fallback: bool = False,
    ) -> None:
        key = f"{scenario or 'default'}:{provider_id}:{model or 'unknown'}"
        with self._lock:
            if paid_fallback:
                self._paid_fallbacks += 1
            entry = self._buckets.get(key)
            if entry is None:
                entry = {
                    "scenario": scenario or "default",
                    "provider": provider_id,
                    "model": model or "unknown",
                    "requests": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "output_tokens": 0,
                }
                self._buckets[key] = entry
            entry["requests"] += 1
            entry["input_tokens"] += max(0, int(input_tokens or 0))
            entry["cache_read_tokens"] += max(0, int(cache_read_tokens or 0))
            entry["cache_creation_tokens"] += max(0, int(cache_creation_tokens or 0))
            entry["output_tokens"] += max(0, int(output_tokens or 0))

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            buckets_out: Dict[str, Dict[str, Any]] = {}
            for key, entry in sorted(self._buckets.items()):
                denom = entry["input_tokens"] + entry["cache_read_tokens"] + entry["cache_creation_tokens"]
                hit_rate = round(entry["cache_read_tokens"] / denom, 4) if denom > 0 else 0.0
                buckets_out[key] = dict(entry, cache_hit_rate=hit_rate)
            return {
                "paid_fallbacks": self._paid_fallbacks,
                "buckets": buckets_out,
            }

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._paid_fallbacks = 0
