"""Error-classified circuit breaker, atomic store, and Carbon-approved cross-provider fallback chain (P0-3).

Formal model: specs/CircuitBreaker.tla (CLOSED / OPEN / HALF_OPEN_READY / HALF_OPEN_PROBING).
Fixes verified by exhaustive state-space checking:
  - B1: Single half-open probe lease under file lock (prevents half-open thundering herd)
  - B2: Failed half-open RETRYABLE probe immediately re-opens breaker
  - B3: Read-only evaluate() executes under _with_lock() to prevent unlocked corrupt-file race
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import shutil
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple


class ErrorKind:
    NON_RETRYABLE = "non_retryable"
    QUOTA_EXHAUSTED = "quota_exhausted"
    AUTH_ERROR = "auth_error"
    RETRYABLE = "retryable"


BACKOFF_SCHEDULE_SECONDS = (300, 600, 1200, 1800)  # 5m -> 10m -> 20m -> 30m
DEFAULT_FAILURE_THRESHOLD = 3
HALF_OPEN_PROBE_LEASE_SECONDS = 30
DEEPSEEK_MAX_TOKENS = 128_000
OLLAMA_MAX_TOKENS = 32_000


def classify_upstream_error(status_code: int, body: str = "") -> str:
    """Separate retryable provider faults from client 4xx errors that must NOT poison breakers."""
    lower = (body or "").lower()
    if status_code == 429 or "resource_exhausted" in lower or "quota" in lower or "rate limit" in lower:
        return ErrorKind.QUOTA_EXHAUSTED
    if status_code == 402 or "insufficient balance" in lower or "insufficient_balance" in lower:
        return ErrorKind.QUOTA_EXHAUSTED
    if status_code in (401, 403):
        return ErrorKind.AUTH_ERROR
    if 400 <= status_code < 500:
        return ErrorKind.NON_RETRYABLE
    return ErrorKind.RETRYABLE


class CircuitBreaker:
    """Per-provider sticky cooldown circuit breaker with explicit half-open single-probe FSM."""

    def __init__(
        self,
        state_path: Optional[str] = None,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        probe_lease_seconds: int = HALF_OPEN_PROBE_LEASE_SECONDS,
    ):
        self.state_path = os.path.abspath(
            state_path
            or os.environ.get("CLHUB_BREAKER_STATE_FILE")
            or os.path.expanduser("~/.claude-agy/breaker.json")
        )
        self.failure_threshold = max(1, int(failure_threshold))
        self.probe_lease_seconds = max(1, int(probe_lease_seconds))

    def _lock_path(self) -> str:
        return self.state_path + ".lock"

    def _read_doc(self) -> Dict[str, Any]:
        if not os.path.exists(self.state_path):
            return {"version": 1, "providers": {}}
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
                raise ValueError("Invalid breaker schema")
            return data
        except (json.JSONDecodeError, ValueError):
            corrupt_dst = f"{self.state_path}.corrupt.{int(time.time())}"
            try:
                os.replace(self.state_path, corrupt_dst)
            except OSError:
                pass
            return {"version": 1, "providers": {}}

    def _write_doc(self, doc: Dict[str, Any]) -> None:
        parent = os.path.dirname(self.state_path)
        os.makedirs(parent, exist_ok=True)
        if os.path.exists(self.state_path):
            try:
                shutil.copy2(self.state_path, self.state_path + ".bak")
            except OSError:
                pass
        fd, tmp = tempfile.mkstemp(prefix=".breaker-", dir=parent)
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _with_lock(self, fn: Callable[[Dict[str, Any]], Any]) -> Any:
        parent = os.path.dirname(self.state_path)
        os.makedirs(parent, exist_ok=True)
        with open(self._lock_path(), "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                doc = self._read_doc()
                return fn(doc)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _evaluate_with_token(
        self,
        provider_id: str,
        now: Optional[float] = None,
        *,
        acquire_probe: bool = False,
    ) -> Tuple[bool, int, str, Optional[str]]:
        """Internal locked evaluation returning (allowed, remaining, reason, probe_token)."""
        ts = time.time() if now is None else now

        def _op(doc: Dict[str, Any]) -> Tuple[bool, int, str, Optional[str]]:
            providers = doc.setdefault("providers", {})
            entry = providers.get(provider_id)
            if not isinstance(entry, dict):
                return True, 0, "", None
            cooldown_until = entry.get("cooldown_until", 0)
            if not isinstance(cooldown_until, (int, float)) or cooldown_until <= 0:
                return True, 0, "", None
            if ts < cooldown_until:
                rem = max(1, int(cooldown_until - ts))
                return False, rem, str(entry.get("reason") or "cooldown"), None

            # Cooldown elapsed -> HALF_OPEN_READY or HALF_OPEN_PROBING
            probe_until = entry.get("half_open_probe_until", 0)
            if isinstance(probe_until, (int, float)) and ts < probe_until:
                rem = max(1, int(probe_until - ts))
                return False, rem, "half-open-probe-in-flight", None

            probe_token: Optional[str] = None
            if acquire_probe:
                epochs = doc.setdefault("epochs", {})
                next_epoch = int(epochs.get(provider_id) or entry.get("epoch") or 0) + 1
                epochs[provider_id] = next_epoch
                probe_token = f"{provider_id}:{next_epoch}"
                updated = dict(entry)
                updated["half_open_probe_until"] = ts + self.probe_lease_seconds
                updated["epoch"] = next_epoch
                updated["probe_token"] = probe_token
                providers[provider_id] = updated
                self._write_doc(doc)
            return True, 0, "half-open", probe_token

        return self._with_lock(_op)

    def evaluate(
        self,
        provider_id: str,
        now: Optional[float] = None,
        *,
        acquire_probe: bool = False,
    ) -> Tuple[bool, int, str]:
        """Check breaker state under lock: returns (allowed, remaining_cooldown_seconds, reason).

        When cooldown has elapsed (HALF_OPEN):
        - If a single half-open probe lease is already active, returns
          (False, remaining_lease, 'half-open-probe-in-flight') (TLA+ AtMostOneHalfOpenProbe).
        - If acquire_probe=True, atomically claims the single half-open probe lease.
        """
        allowed, rem, reason, _ = self._evaluate_with_token(provider_id, now=now, acquire_probe=acquire_probe)
        return allowed, rem, reason

    def try_acquire_probe_with_token(
        self,
        provider_id: str,
        now: Optional[float] = None,
    ) -> Tuple[bool, int, str, Optional[str]]:
        """Atomically evaluate and claim the single half-open probe slot, returning a fencing token.

        Returns (allowed, remaining_cooldown_seconds, reason, probe_token).
        When the breaker is CLOSED, returns (True, 0, '', None).
        When a half-open probe lease is granted, returns (True, 0, 'half-open', '<provider>:<epoch>').
        """
        return self._evaluate_with_token(provider_id, now=now, acquire_probe=True)

    def try_acquire_probe(self, provider_id: str, now: Optional[float] = None) -> Tuple[bool, int, str]:
        """Atomically evaluate and claim the single half-open probe slot if in HALF_OPEN_READY."""
        allowed, rem, reason, _ = self.try_acquire_probe_with_token(provider_id, now=now)
        return allowed, rem, reason

    def record_success(self, provider_id: str, probe_token: Optional[str] = None) -> None:
        """Close the breaker for provider_id.

        When probe_token is supplied, the completion is ignored if the provider was
        reset, re-opened, or superseded by a newer half-open probe lease.
        """
        def _op(doc: Dict[str, Any]) -> None:
            providers = doc.setdefault("providers", {})
            if probe_token is not None:
                entry = providers.get(provider_id)
                if not isinstance(entry, dict) or entry.get("probe_token") != probe_token:
                    return
            if provider_id in providers:
                del providers[provider_id]
                self._write_doc(doc)

        self._with_lock(_op)

    def record_failure(
        self,
        provider_id: str,
        kind: str,
        *,
        retry_after: Optional[float] = None,
        reason: str = "",
        now: Optional[float] = None,
        probe_token: Optional[str] = None,
    ) -> Tuple[bool, int]:
        """Record upstream failure. Returns (tripped_now, cooldown_seconds).

        NON_RETRYABLE client errors are ignored and never poison the breaker.
        Any failure while in HALF_OPEN (cooldown previously tripped and elapsed)
        immediately re-opens the breaker (TLA+ B2 fix).

        Fencing policy:
        - When probe_token is supplied and does not match the current active
          half-open probe lease/epoch (or the provider was reset), the stale
          failure is ignored and (False, 0) is returned without mutating state.

        Retry-After policy (QUOTA_EXHAUSTED):
        - Sub-second positive values (0 < retry_after < 1) round up via math.ceil
          so e.g. 0.5 becomes a 1s cooldown instead of truncating to 0.
        - retry_after == 0 (or negative/non-finite) is treated as absent and falls
          back to BACKOFF_SCHEDULE_SECONDS to prevent immediate retry storms.
        """
        if kind == ErrorKind.NON_RETRYABLE:
            return False, 0

        ts = time.time() if now is None else now

        def _op(doc: Dict[str, Any]) -> Tuple[bool, int]:
            providers = doc.setdefault("providers", {})
            existing = providers.get(provider_id)
            if probe_token is not None:
                if not isinstance(existing, dict) or existing.get("probe_token") != probe_token:
                    return False, 0
            entry = dict(existing or {})
            consecutive = int(entry.get("consecutive") or 0) + 1
            backoff_step = int(entry.get("backoff_step") or 0)

            prev_cooldown_until = entry.get("cooldown_until", 0)
            was_half_open = (
                isinstance(prev_cooldown_until, (int, float))
                and prev_cooldown_until > 0
                and ts >= prev_cooldown_until
            )

            cooldown = 0
            tripped = False
            if kind == ErrorKind.QUOTA_EXHAUSTED:
                tripped = True
                if isinstance(retry_after, (int, float)) and math.isfinite(retry_after) and retry_after > 0:
                    cooldown = max(1, int(math.ceil(retry_after)))
                else:
                    cooldown = BACKOFF_SCHEDULE_SECONDS[min(backoff_step, len(BACKOFF_SCHEDULE_SECONDS) - 1)]
                    backoff_step += 1
            elif kind == ErrorKind.AUTH_ERROR:
                tripped = True
                cooldown = 600
                backoff_step = max(backoff_step, 1)
            else:  # RETRYABLE
                if was_half_open or consecutive >= self.failure_threshold:
                    tripped = True
                    cooldown = BACKOFF_SCHEDULE_SECONDS[min(backoff_step, len(BACKOFF_SCHEDULE_SECONDS) - 1)]
                    backoff_step += 1

            entry.update({
                "consecutive": consecutive,
                "backoff_step": backoff_step,
                "last_failure": ts,
                "kind": kind,
                "reason": reason or kind,
                "cooldown_until": ts + cooldown if tripped else float(prev_cooldown_until or 0),
                "half_open_probe_until": 0,
                "probe_token": None,
            })
            providers[provider_id] = entry
            self._write_doc(doc)
            return tripped, cooldown

        return self._with_lock(_op)

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Return a read-only snapshot of all tracked provider circuit breakers under lock."""
        ts = time.time() if now is None else now

        def _op(doc: Dict[str, Any]) -> Dict[str, Any]:
            providers = doc.get("providers") or {}
            entries: Dict[str, Dict[str, Any]] = {}
            open_providers: List[str] = []
            half_open_providers: List[str] = []
            for pid in sorted(providers.keys()):
                raw = providers.get(pid)
                if not isinstance(raw, dict):
                    continue
                cooldown_until = float(raw.get("cooldown_until") or 0)
                probe_until = float(raw.get("half_open_probe_until") or 0)
                remaining = max(0, int(cooldown_until - ts + 0.999)) if cooldown_until > ts else 0
                probe_remaining = max(0, int(probe_until - ts + 0.999)) if probe_until > ts else 0

                if cooldown_until > 0 and ts < cooldown_until:
                    state = "OPEN"
                    open_providers.append(pid)
                elif cooldown_until > 0 and ts >= cooldown_until:
                    if probe_until > ts:
                        state = "HALF_OPEN_PROBING"
                    else:
                        state = "HALF_OPEN_READY"
                    half_open_providers.append(pid)
                else:
                    state = "CLOSED"

                entries[pid] = {
                    "state": state,
                    "remaining_seconds": remaining,
                    "probe_remaining_seconds": probe_remaining,
                    "consecutive": int(raw.get("consecutive") or 0),
                    "backoff_step": int(raw.get("backoff_step") or 0),
                    "kind": str(raw.get("kind") or ""),
                    "reason": str(raw.get("reason") or ""),
                    "last_failure": raw.get("last_failure"),
                    "cooldown_until": cooldown_until,
                }
            return {
                "state_path": self.state_path,
                "open_count": len(open_providers),
                "open_providers": open_providers,
                "half_open_providers": half_open_providers,
                "providers": entries,
            }

        return self._with_lock(_op)

    def reset(self, provider_id: Optional[str] = None) -> List[str]:
        """Clear breaker state for one provider (or all when provider_id is None).

        Increments the monotonic epoch for each cleared provider so any in-flight
        half-open probe tokens issued prior to the reset are invalidated.
        Returns sorted list of cleared provider IDs.
        """
        def _op(doc: Dict[str, Any]) -> List[str]:
            providers = doc.setdefault("providers", {})
            epochs = doc.setdefault("epochs", {})
            if provider_id is None:
                cleared = sorted(providers.keys())
                if cleared:
                    for pid in cleared:
                        entry = providers.get(pid) or {}
                        prev = int(epochs.get(pid) or entry.get("epoch") or 0)
                        epochs[pid] = prev + 1
                    providers.clear()
                    self._write_doc(doc)
                return cleared
            if provider_id in providers:
                entry = providers.get(provider_id) or {}
                prev = int(epochs.get(provider_id) or entry.get("epoch") or 0)
                epochs[provider_id] = prev + 1
                del providers[provider_id]
                self._write_doc(doc)
                return [provider_id]
            return []

        return self._with_lock(_op)


def probe_ollama_models(base_url: str, timeout: float = 0.5) -> List[str]:
    """Fast local Ollama reachability & loaded-model check (<500ms)."""
    url = base_url.rstrip("/") + "/api/tags"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return []
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            models = data.get("models") or []
            return [str(m.get("name")) for m in models if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


@dataclass
class FallbackCandidate:
    provider: Dict[str, Any]
    model: str
    reason: str
    ollama_num_ctx: Optional[int] = None


def _select_model_for_fallback(provider: Dict[str, Any], scenario: str, requested_model: str) -> str:
    pid = provider.get("id")
    models = provider.get("models") or []
    default_model = provider.get("default_model") or (models[0] if models else "")
    is_heavy = (
        scenario in ("think", "longContext")
        or any(tok in (requested_model or "").lower() for tok in ("opus", "neon", "argon", "high", "xhigh", "reasoner"))
    )

    if pid == "gemini":
        if is_heavy:
            for m in ("gemini-4-hydrogen", "gemini-4-neon", "gemini-2.5-pro"):
                if m in models:
                    return m
            return default_model
        for m in ("gemini-3.8-flash", "gemini-2.5-flash"):
            if m in models:
                return m
        return default_model

    if pid == "deepseek":
        if is_heavy and "deepseek-reasoner" in models:
            return "deepseek-reasoner"
        return "deepseek-chat" if "deepseek-chat" in models else default_model

    return default_model


def plan_fallback_chain(
    *,
    explicit_spec: str,
    scenario: str,
    requested_model: str,
    est_tokens: int,
    has_multimodal: bool,
    providers_by_id: Dict[str, Dict[str, Any]],
    has_key: Callable[[str], bool],
    breaker: Optional[CircuitBreaker] = None,
    ollama_probe: Callable[[str], List[str]] = probe_ollama_models,
    default_chain: Tuple[str, ...] = ("gemini", "deepseek", "ollama"),
) -> Tuple[List[FallbackCandidate], List[str]]:
    """Build ordered fallback candidates + skip diagnostics following Carbon's rules.

    Explicit `none`/`off`/`0`/`false` disables fallback entirely.
    Empty explicit_spec uses Carbon's default chain: gemini -> deepseek -> ollama.
    """
    spec = (explicit_spec or "").strip()
    if spec.lower() in ("none", "off", "0", "false"):
        return [], ["fallback-disabled"]

    order = [c.strip() for c in spec.split(",") if c.strip()] if spec else list(default_chain)
    candidates: List[FallbackCandidate] = []
    skipped: List[str] = []

    for cid in order:
        if cid in ("agy", "clagy", "none", "off", "0", "false"):
            continue
        prov = providers_by_id.get(cid)
        if not prov:
            skipped.append(f"{cid}:not-found")
            continue
        proto = prov.get("protocol")
        if proto not in ("anthropic", "openai-chat"):
            skipped.append(f"{cid}:unsupported-protocol({proto})")
            continue
        if prov.get("auth") != "local" and not has_key(cid):
            skipped.append(f"{cid}:missing-key")
            continue

        if breaker is not None:
            allowed, rem, _ = breaker.evaluate(cid)
            if not allowed:
                skipped.append(f"{cid}:cooldown({rem}s)")
                continue

        if cid == "deepseek":
            if has_multimodal:
                skipped.append("deepseek:multimodal-not-supported")
                continue
            if len(order) > 1 and est_tokens > DEEPSEEK_MAX_TOKENS:
                skipped.append(f"deepseek:context-exceeds-128k({est_tokens})")
                continue

        if cid == "ollama":
            if has_multimodal:
                skipped.append("ollama:multimodal-not-supported")
                continue
            if est_tokens > OLLAMA_MAX_TOKENS:
                skipped.append(f"ollama:context-exceeds-32k({est_tokens})")
                continue
            loaded = ollama_probe(prov.get("base_url") or "http://127.0.0.1:11434")
            if not loaded:
                skipped.append("ollama:unreachable-or-no-models")
                continue
            default_m = prov.get("default_model")
            chosen = default_m if default_m in loaded else loaded[0]
            candidates.append(FallbackCandidate(provider=prov, model=chosen, reason=f"fallback:{cid}", ollama_num_ctx=OLLAMA_MAX_TOKENS))
            continue

        chosen_model = _select_model_for_fallback(prov, scenario, requested_model)
        candidates.append(FallbackCandidate(provider=prov, model=chosen_model, reason=f"fallback:{cid}"))

    return candidates, skipped
