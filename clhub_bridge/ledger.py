"""Task & Worktree usage and cost ledger for clhub (`clhub ledger`).

Persists per-request token usage, estimated USD cost, latency, retries, and
fallback events in a local SQLite database (WAL mode, 0o600 permissions) so
solo developers and multi-agent orchestrators (Multica, Orca) can audit spend
and reliability by task, worktree, provider, model, and ingress protocol.

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_LEDGER_DB = os.path.expanduser("~/.claude-agy/ledger.sqlite3")
CUSTOM_PRICING_FILE = os.path.expanduser("~/.config/clhub/pricing.json")

# Conservative estimated USD per 1M tokens: (input, cache_read, cache_creation, output).
# Subscription / local providers (agy, ollama) are $0.00 direct API spend.
DEFAULT_PRICING_PER_1M: Dict[str, Tuple[float, float, float, float]] = {
    "deepseek-chat": (0.27, 0.07, 0.27, 1.10),
    "deepseek-reasoner": (0.55, 0.14, 0.55, 2.19),
    "qwen3-max": (1.60, 0.40, 1.60, 6.40),
    "qwen-plus": (0.40, 0.10, 0.40, 1.20),
    "qwen-turbo": (0.05, 0.01, 0.05, 0.20),
    "qwen2.5-coder-32b-instruct": (0.20, 0.05, 0.20, 0.60),
    "glm-5.3": (0.60, 0.15, 0.60, 2.20),
    "glm-4-plus": (0.70, 0.18, 0.70, 2.10),
    "glm-4-air": (0.14, 0.04, 0.14, 0.42),
    "kimi-k3": (0.60, 0.15, 0.60, 2.50),
    "moonshot-v1-auto": (0.80, 0.20, 0.80, 2.40),
    "moonshot-v1-128k": (1.20, 0.30, 1.20, 3.60),
    "grok-4.6": (3.00, 0.75, 3.00, 15.00),
    "grok-beta": (5.00, 1.25, 5.00, 15.00),
    "grok-2-1212": (2.00, 0.50, 2.00, 10.00),
    "minimax-m3.1-flash": (0.30, 0.08, 0.30, 1.20),
    "minimax-text-01": (0.20, 0.05, 0.20, 1.10),
    "mimo-v1": (0.20, 0.05, 0.20, 0.80),
    "mimo-chat": (0.20, 0.05, 0.20, 0.80),
    "gemini-2.5-pro": (1.25, 0.31, 1.25, 10.00),
    "gemini-2.5-flash": (0.15, 0.04, 0.15, 0.60),
    "gemini-3.8-flash": (0.15, 0.04, 0.15, 0.60),
    "gemini-4-hydrogen": (1.25, 0.31, 1.25, 10.00),
    "gemini-4-neon": (1.25, 0.31, 1.25, 10.00),
}

ZERO_COST_PROVIDERS = {"agy", "ollama", "codex"}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    task_id TEXT NOT NULL DEFAULT 'unscoped',
    worktree TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    ingress TEXT NOT NULL DEFAULT 'anthropic_messages',
    scenario TEXT NOT NULL DEFAULT 'default',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    paid_fallback INTEGER NOT NULL DEFAULT 0,
    retries INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER NOT NULL DEFAULT 200
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_task_ts ON events(task_id, ts);
CREATE INDEX IF NOT EXISTS idx_events_worktree_ts ON events(worktree, ts);
CREATE INDEX IF NOT EXISTS idx_events_provider_ts ON events(provider, ts);
"""


def _load_custom_pricing(pricing_path: Optional[str] = None) -> Dict[str, Tuple[float, float, float, float]]:
    path = pricing_path or os.environ.get("CLHUB_PRICING_FILE") or CUSTOM_PRICING_FILE
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        out: Dict[str, Tuple[float, float, float, float]] = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                inp = float(v.get("input", 0.0))
                cr = float(v.get("cache_read", inp * 0.25))
                cc = float(v.get("cache_creation", inp))
                outp = float(v.get("output", 0.0))
                out[str(k).strip().lower()] = (inp, cr, cc, outp)
            elif isinstance(v, (list, tuple)) and len(v) == 4:
                out[str(k).strip().lower()] = (float(v[0]), float(v[1]), float(v[2]), float(v[3]))
        return out
    except Exception:
        return {}


def _resolve_model_rates(
    provider: str,
    model: str,
    *,
    custom_pricing: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    pricing_path: Optional[str] = None,
) -> Optional[Tuple[float, float, float, float]]:
    """Resolve (input, cache_read, cache_creation, output) USD/1M rates."""
    pid = (provider or "").strip().lower()
    if pid in ZERO_COST_PROVIDERS:
        return None

    mkey = (model or "").strip().lower()
    custom = custom_pricing if custom_pricing is not None else _load_custom_pricing(pricing_path)
    rates = custom.get(mkey) or DEFAULT_PRICING_PER_1M.get(mkey)
    if rates is None:
        for catalog in (custom, DEFAULT_PRICING_PER_1M):
            for k, v in catalog.items():
                if mkey.startswith(k):
                    rates = v
                    break
            if rates is not None:
                break
    return rates


def estimate_cost_usd(
    provider: str,
    model: str,
    *,
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    output_tokens: int = 0,
    pricing_path: Optional[str] = None,
) -> float:
    """Estimate USD spend for a single request using built-in + optional user rates."""
    rates = _resolve_model_rates(provider, model, pricing_path=pricing_path)
    if rates is None:
        return 0.0

    in_rate, cr_rate, cc_rate, out_rate = rates
    cost = (
        max(0, int(input_tokens)) * in_rate
        + max(0, int(cache_read_tokens)) * cr_rate
        + max(0, int(cache_creation_tokens)) * cc_rate
        + max(0, int(output_tokens)) * out_rate
    ) / 1_000_000.0
    return round(cost, 8)


def estimate_cache_savings_usd(
    provider: str,
    model: str,
    *,
    cache_read_tokens: int = 0,
    custom_pricing: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    pricing_path: Optional[str] = None,
) -> float:
    """Estimate USD saved by prompt cache hits vs full input token pricing."""
    cr_tokens = max(0, int(cache_read_tokens or 0))
    if cr_tokens <= 0:
        return 0.0
    rates = _resolve_model_rates(provider, model, custom_pricing=custom_pricing, pricing_path=pricing_path)
    if rates is None:
        return 0.0
    in_rate, cr_rate, _, _ = rates
    delta = max(0.0, float(in_rate) - float(cr_rate))
    return round((cr_tokens * delta) / 1_000_000.0, 8)


def parse_since_duration(spec: Optional[str]) -> Optional[float]:
    """Parse durations like '24h', '7d', '30d', '15m', or 'all' into seconds."""
    if not spec:
        return 7 * 86400.0
    raw = str(spec).strip().lower()
    if raw in ("all", "ever", "0", "none"):
        return None
    multipliers = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}
    unit = raw[-1]
    if unit in multipliers:
        val = float(raw[:-1])
        if val <= 0:
            raise ValueError(f"Duration must be positive: '{spec}'")
        return val * multipliers[unit]
    val = float(raw)
    if val <= 0:
        raise ValueError(f"Duration must be positive: '{spec}'")
    return val * 86400.0


class UsageLedger:
    """Thread-safe local SQLite ledger for per-task / per-worktree usage and cost."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = os.path.abspath(
            os.path.expanduser(db_path or os.environ.get("CLHUB_LEDGER_DB") or DEFAULT_LEDGER_DB)
        )
        self._lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        if not self._initialized:
            conn.executescript(_SCHEMA_SQL)
            self._initialized = True
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
        return conn

    def record(
        self,
        *,
        provider: str,
        model: str,
        task_id: Optional[str] = None,
        worktree: Optional[str] = None,
        ingress: str = "anthropic_messages",
        scenario: str = "default",
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        status: str = "ok",
        paid_fallback: bool = False,
        retries: int = 0,
        http_status: int = 200,
        ts: Optional[float] = None,
        cost_usd: Optional[float] = None,
    ) -> Optional[int]:
        """Append one request event. Fail-safe: never raises to callers."""
        try:
            eff_task = (task_id or "").strip() or "unscoped"
            eff_wt = (worktree or "").strip()
            eff_ts = float(ts) if ts is not None else time.time()
            in_t = max(0, int(input_tokens or 0))
            cr_t = max(0, int(cache_read_tokens or 0))
            cc_t = max(0, int(cache_creation_tokens or 0))
            out_t = max(0, int(output_tokens or 0))
            lat = max(0, int(latency_ms or 0))
            eff_cost = (
                float(cost_usd)
                if cost_usd is not None
                else estimate_cost_usd(
                    provider,
                    model,
                    input_tokens=in_t,
                    cache_read_tokens=cr_t,
                    cache_creation_tokens=cc_t,
                    output_tokens=out_t,
                )
            )
            with self._lock:
                with self._connect() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO events (
                            ts, task_id, worktree, provider, model, ingress, scenario,
                            input_tokens, cache_read_tokens, cache_creation_tokens, output_tokens,
                            cost_usd, latency_ms, status, paid_fallback, retries, http_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            eff_ts,
                            eff_task,
                            eff_wt,
                            str(provider or "unknown"),
                            str(model or "unknown"),
                            str(ingress or "anthropic_messages"),
                            str(scenario or "default"),
                            in_t,
                            cr_t,
                            cc_t,
                            out_t,
                            eff_cost,
                            lat,
                            str(status or "ok"),
                            1 if paid_fallback else 0,
                            max(0, int(retries or 0)),
                            int(http_status or 200),
                        ),
                    )
                    return int(cur.lastrowid) if cur.lastrowid is not None else None
        except Exception:
            return None

    def _build_where(
        self,
        *,
        since_seconds: Optional[float] = None,
        task_id: Optional[str] = None,
        worktree: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        ingress: Optional[str] = None,
    ) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if since_seconds is not None:
            clauses.append("ts >= ?")
            params.append(time.time() - float(since_seconds))
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id.strip())
        if worktree:
            clauses.append("worktree = ?")
            params.append(worktree.strip())
        if provider:
            clauses.append("provider = ?")
            params.append(provider.strip())
        if model:
            clauses.append("model = ?")
            params.append(model.strip())
        if ingress:
            clauses.append("ingress = ?")
            params.append(ingress.strip())
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where_sql, params

    @staticmethod
    def _row_to_agg(row: sqlite3.Row, label_key: Optional[str] = None) -> Dict[str, Any]:
        in_t = int(row["input_tokens"] or 0)
        cr_t = int(row["cache_read_tokens"] or 0)
        cc_t = int(row["cache_creation_tokens"] or 0)
        out_t = int(row["output_tokens"] or 0)
        denom = in_t + cr_t + cc_t
        hit_rate = round(cr_t / denom, 4) if denom > 0 else 0.0
        reqs = int(row["requests"] or 0)
        out: Dict[str, Any] = {
            "requests": reqs,
            "ok_requests": int(row["ok_requests"] or 0),
            "error_requests": int(row["error_requests"] or 0),
            "input_tokens": in_t,
            "cache_read_tokens": cr_t,
            "cache_creation_tokens": cc_t,
            "output_tokens": out_t,
            "total_tokens": in_t + cr_t + cc_t + out_t,
            "cache_hit_rate": hit_rate,
            "cost_usd": round(float(row["cost_usd"] or 0.0), 6),
            "paid_fallbacks": int(row["paid_fallbacks"] or 0),
            "avg_latency_ms": int(round(float(row["avg_latency_ms"] or 0.0))),
        }
        if label_key is not None:
            out[label_key] = row["group_key"]
        return out

    def summary(
        self,
        *,
        since_seconds: Optional[float] = 7 * 86400.0,
        task_id: Optional[str] = None,
        worktree: Optional[str] = None,
        provider: Optional[str] = None,
        top_n: int = 10,
    ) -> Dict[str, Any]:
        where_sql, params = self._build_where(
            since_seconds=since_seconds,
            task_id=task_id,
            worktree=worktree,
            provider=provider,
        )
        agg_cols = """
            COUNT(*) AS requests,
            SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_requests,
            SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_requests,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
            COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
            COALESCE(SUM(paid_fallback), 0) AS paid_fallbacks,
            COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms
        """
        with self._lock:
            with self._connect() as conn:
                tot_row = conn.execute(f"SELECT {agg_cols} FROM events{where_sql}", params).fetchone()
                prov_rows = conn.execute(
                    f"SELECT provider AS group_key, {agg_cols} FROM events{where_sql} "
                    f"GROUP BY provider ORDER BY cost_usd DESC, requests DESC LIMIT ?",
                    params + [top_n],
                ).fetchall()
                task_rows = conn.execute(
                    f"SELECT task_id AS group_key, {agg_cols} FROM events{where_sql} "
                    f"GROUP BY task_id ORDER BY cost_usd DESC, (input_tokens + cache_read_tokens + output_tokens) DESC, requests DESC LIMIT ?",
                    params + [top_n],
                ).fetchall()
                wt_rows = conn.execute(
                    f"SELECT COALESCE(NULLIF(worktree, ''), '(none)') AS group_key, {agg_cols} FROM events{where_sql} "
                    f"GROUP BY group_key ORDER BY cost_usd DESC, requests DESC LIMIT ?",
                    params + [top_n],
                ).fetchall()
                model_rows = conn.execute(
                    f"SELECT model AS group_key, {agg_cols} FROM events{where_sql} "
                    f"GROUP BY model ORDER BY cost_usd DESC, requests DESC LIMIT ?",
                    params + [top_n],
                ).fetchall()
                ingress_rows = conn.execute(
                    f"SELECT ingress AS group_key, {agg_cols} FROM events{where_sql} "
                    f"GROUP BY ingress ORDER BY requests DESC LIMIT ?",
                    params + [top_n],
                ).fetchall()
                cache_rows = conn.execute(
                    f"SELECT provider, model, COALESCE(SUM(cache_read_tokens), 0) AS cr "
                    f"FROM events{where_sql} GROUP BY provider, model",
                    params,
                ).fetchall()

        custom_pricing = _load_custom_pricing()
        cache_savings = 0.0
        for cr_row in cache_rows:
            cr_val = int(cr_row["cr"] or 0)
            if cr_val > 0:
                cache_savings += estimate_cache_savings_usd(
                    str(cr_row["provider"] or ""),
                    str(cr_row["model"] or ""),
                    cache_read_tokens=cr_val,
                    custom_pricing=custom_pricing,
                )
        totals = self._row_to_agg(tot_row)
        totals["cache_savings_usd"] = round(cache_savings, 6)

        return {
            "db_path": self.db_path,
            "filters": {
                "since_seconds": since_seconds,
                "task_id": task_id,
                "worktree": worktree,
                "provider": provider,
            },
            "totals": totals,
            "by_provider": [self._row_to_agg(r, "provider") for r in prov_rows],
            "by_model": [self._row_to_agg(r, "model") for r in model_rows],
            "by_task": [self._row_to_agg(r, "task_id") for r in task_rows],
            "by_worktree": [self._row_to_agg(r, "worktree") for r in wt_rows],
            "by_ingress": [self._row_to_agg(r, "ingress") for r in ingress_rows],
        }

    def group_breakdown(
        self,
        dimension: str,
        *,
        since_seconds: Optional[float] = 7 * 86400.0,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        if dimension not in ("task_id", "worktree", "provider", "model", "ingress"):
            raise ValueError(f"Unsupported dimension: {dimension}")
        where_sql, params = self._build_where(since_seconds=since_seconds)
        group_expr = "COALESCE(NULLIF(worktree, ''), '(none)')" if dimension == "worktree" else dimension
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT
                        {group_expr} AS group_key,
                        COUNT(*) AS requests,
                        SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_requests,
                        SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_requests,
                        COALESCE(SUM(input_tokens), 0) AS input_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                        COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
                        COALESCE(SUM(output_tokens), 0) AS output_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(paid_fallback), 0) AS paid_fallbacks,
                        COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms
                    FROM events{where_sql}
                    GROUP BY group_key
                    ORDER BY cost_usd DESC, requests DESC
                    LIMIT ?
                    """,
                    params + [max(1, int(limit))],
                ).fetchall()
        return [self._row_to_agg(r, dimension) for r in rows]

    @staticmethod
    def _percentile_int(sorted_vals: List[int], p: float) -> int:
        if not sorted_vals:
            return 0
        n = len(sorted_vals)
        idx = max(0, min(n - 1, int(math.ceil(p * n)) - 1))
        return int(sorted_vals[idx])

    def provider_reliability(
        self,
        *,
        since_seconds: Optional[float] = 7 * 86400.0,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        """Compute per-provider success rate, P50/P95 latency, retries, and HTTP error distribution."""
        where_sql, params = self._build_where(since_seconds=since_seconds)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT provider, status, latency_ms, retries, paid_fallback, http_status
                    FROM events{where_sql}
                    """,
                    params,
                ).fetchall()
        buckets: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            pid = str(r["provider"] or "unknown")
            b = buckets.get(pid)
            if b is None:
                b = {
                    "requests": 0,
                    "ok_requests": 0,
                    "error_requests": 0,
                    "latencies": [],
                    "total_retries": 0,
                    "paid_fallbacks": 0,
                    "error_statuses": {},
                }
                buckets[pid] = b
            b["requests"] += 1
            st = str(r["status"] or "ok")
            http_st = int(r["http_status"] or 200)
            if st == "ok":
                b["ok_requests"] += 1
            else:
                b["error_requests"] += 1
                code_key = str(http_st) if http_st > 0 else st
                b["error_statuses"][code_key] = b["error_statuses"].get(code_key, 0) + 1
            b["latencies"].append(max(0, int(r["latency_ms"] or 0)))
            b["total_retries"] += max(0, int(r["retries"] or 0))
            b["paid_fallbacks"] += 1 if int(r["paid_fallback"] or 0) else 0

        out: List[Dict[str, Any]] = []
        for pid, b in buckets.items():
            reqs = b["requests"]
            lats = sorted(b["latencies"])
            avg_lat = int(round(sum(lats) / len(lats))) if lats else 0
            out.append(
                {
                    "provider": pid,
                    "requests": reqs,
                    "ok_requests": b["ok_requests"],
                    "error_requests": b["error_requests"],
                    "success_rate": round(b["ok_requests"] / reqs, 4) if reqs > 0 else 0.0,
                    "avg_latency_ms": avg_lat,
                    "p50_latency_ms": self._percentile_int(lats, 0.50),
                    "p95_latency_ms": self._percentile_int(lats, 0.95),
                    "total_retries": b["total_retries"],
                    "avg_retries": round(b["total_retries"] / reqs, 3) if reqs > 0 else 0.0,
                    "paid_fallbacks": b["paid_fallbacks"],
                    "error_statuses": dict(sorted(b["error_statuses"].items())),
                }
            )
        out.sort(key=lambda item: (-int(item["requests"]), str(item["provider"])))
        return out[: max(1, int(limit))]

    def recent(
        self,
        *,
        limit: int = 20,
        task_id: Optional[str] = None,
        worktree: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        where_sql, params = self._build_where(
            since_seconds=None,
            task_id=task_id,
            worktree=worktree,
            provider=provider,
        )
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM events{where_sql} ORDER BY ts DESC, id DESC LIMIT ?",
                    params + [max(1, int(limit))],
                ).fetchall()
        return [dict(r) for r in rows]

    def export_rows(
        self,
        *,
        since_seconds: Optional[float] = None,
        task_id: Optional[str] = None,
        worktree: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        ingress: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        where_sql, params = self._build_where(
            since_seconds=since_seconds,
            task_id=task_id,
            worktree=worktree,
            provider=provider,
            model=model,
            ingress=ingress,
        )
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM events{where_sql} ORDER BY ts ASC, id ASC",
                    params,
                ).fetchall()
        return [dict(r) for r in rows]

    def _file_sizes(self) -> Tuple[int, int]:
        db_size = os.path.getsize(self.db_path) if os.path.isfile(self.db_path) else 0
        wal_path = self.db_path + "-wal"
        wal_size = os.path.getsize(wal_path) if os.path.isfile(wal_path) else 0
        return db_size, wal_size

    def stats(self) -> Dict[str, Any]:
        """Return database size, row counts, and time span health metrics."""
        exists = os.path.isfile(self.db_path)
        if not exists:
            return {
                "db_path": self.db_path,
                "exists": False,
                "db_size_bytes": 0,
                "wal_size_bytes": 0,
                "total_size_bytes": 0,
                "total_events": 0,
                "distinct_providers": 0,
                "distinct_models": 0,
                "distinct_tasks": 0,
                "oldest_ts": None,
                "newest_ts": None,
                "oldest_iso": None,
                "newest_iso": None,
            }
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_events,
                        COUNT(DISTINCT provider) AS distinct_providers,
                        COUNT(DISTINCT model) AS distinct_models,
                        COUNT(DISTINCT task_id) AS distinct_tasks,
                        MIN(ts) AS oldest_ts,
                        MAX(ts) AS newest_ts
                    FROM events
                    """
                ).fetchone()
        db_size, wal_size = self._file_sizes()
        oldest_ts = float(row["oldest_ts"]) if row["oldest_ts"] is not None else None
        newest_ts = float(row["newest_ts"]) if row["newest_ts"] is not None else None
        return {
            "db_path": self.db_path,
            "exists": True,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "total_size_bytes": db_size + wal_size,
            "total_events": int(row["total_events"] or 0),
            "distinct_providers": int(row["distinct_providers"] or 0),
            "distinct_models": int(row["distinct_models"] or 0),
            "distinct_tasks": int(row["distinct_tasks"] or 0),
            "oldest_ts": oldest_ts,
            "newest_ts": newest_ts,
            "oldest_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(oldest_ts)) if oldest_ts else None,
            "newest_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(newest_ts)) if newest_ts else None,
        }

    def prune(self, keep_days: int = 30) -> int:
        res = self.prune_events(keep_days=keep_days, dry_run=False, vacuum=False)
        return int(res.get("deleted") or 0)

    def prune_events(
        self,
        *,
        older_than_seconds: Optional[float] = None,
        keep_days: int = 30,
        dry_run: bool = False,
        vacuum: bool = False,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Prune events older than a threshold with optional dry-run and VACUUM."""
        now_ts = float(now) if now is not None else time.time()
        if older_than_seconds is not None:
            if float(older_than_seconds) <= 0:
                raise ValueError("older_than_seconds must be positive.")
            cutoff = now_ts - float(older_than_seconds)
        else:
            cutoff = now_ts - max(1, int(keep_days)) * 86400.0
        cutoff_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cutoff))
        db_before, wal_before = self._file_sizes()
        size_before = db_before + wal_before

        with self._lock:
            conn = self._connect()
            try:
                total_before = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] or 0)
                match_count = int(conn.execute("SELECT COUNT(*) FROM events WHERE ts < ?", (cutoff,)).fetchone()[0] or 0)
                if dry_run:
                    return {
                        "db_path": self.db_path,
                        "dry_run": True,
                        "cutoff_ts": cutoff,
                        "cutoff_iso": cutoff_iso,
                        "would_delete": match_count,
                        "deleted": 0,
                        "remaining": max(0, total_before - match_count),
                        "size_before_bytes": size_before,
                        "size_after_bytes": size_before,
                        "reclaimed_bytes": 0,
                        "vacuumed": False,
                    }
                with conn:
                    cur = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
                    deleted = int(cur.rowcount or 0)
                remaining = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] or 0)
                vacuumed = False
                if vacuum:
                    conn.isolation_level = None
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    conn.execute("VACUUM;")
                    vacuumed = True
            finally:
                conn.close()

        db_after, wal_after = self._file_sizes()
        size_after = db_after + wal_after
        return {
            "db_path": self.db_path,
            "dry_run": False,
            "cutoff_ts": cutoff,
            "cutoff_iso": cutoff_iso,
            "would_delete": match_count,
            "deleted": deleted,
            "remaining": remaining,
            "size_before_bytes": size_before,
            "size_after_bytes": size_after,
            "reclaimed_bytes": max(0, size_before - size_after),
            "vacuumed": vacuumed,
        }

    def trend_series(
        self,
        *,
        since_seconds: Optional[float] = 7 * 86400.0,
        window: str = "7d",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Aggregate cost and request counts into hourly (24h) or daily buckets."""
        now_ts = float(now) if now is not None else time.time()
        win = (window or "7d").strip().lower()
        hourly = win == "24h" or (since_seconds is not None and float(since_seconds) <= 48 * 3600.0)
        granularity = "hour" if hourly else "day"
        sql_fmt = "%Y-%m-%d %H:00" if hourly else "%Y-%m-%d"
        py_fmt = "%Y-%m-%d %H:00" if hourly else "%Y-%m-%d"

        clauses: List[str] = []
        params: List[Any] = []
        if since_seconds is not None:
            clauses.append("ts >= ?")
            params.append(now_ts - float(since_seconds))
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT
                        strftime('{sql_fmt}', ts, 'unixepoch', 'localtime') AS bucket,
                        COUNT(*) AS requests,
                        SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_requests,
                        COALESCE(SUM(input_tokens + cache_read_tokens + cache_creation_tokens + output_tokens), 0) AS tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                    FROM events{where_sql}
                    GROUP BY bucket
                    ORDER BY bucket ASC
                    """,
                    params,
                ).fetchall()

        observed: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            bkey = str(r["bucket"] or "")
            if not bkey:
                continue
            observed[bkey] = {
                "requests": int(r["requests"] or 0),
                "error_requests": int(r["error_requests"] or 0),
                "tokens": int(r["tokens"] or 0),
                "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
            }

        bucket_keys: List[str] = []
        if hourly:
            count = 24
            base_sec = int(now_ts // 3600) * 3600
            for i in range(count - 1, -1, -1):
                bkey = time.strftime(py_fmt, time.localtime(base_sec - i * 3600))
                if bkey not in bucket_keys:
                    bucket_keys.append(bkey)
        elif win in ("7d", "30d"):
            count = 7 if win == "7d" else 30
            lt_now = time.localtime(now_ts)
            noon_today = time.mktime((lt_now.tm_year, lt_now.tm_mon, lt_now.tm_mday, 12, 0, 0, 0, 0, -1))
            for i in range(count - 1, -1, -1):
                bkey = time.strftime(py_fmt, time.localtime(noon_today - i * 86400))
                if bkey not in bucket_keys:
                    bucket_keys.append(bkey)
        else:
            bucket_keys = sorted(observed.keys())
            if not bucket_keys:
                lt_now = time.localtime(now_ts)
                noon_today = time.mktime((lt_now.tm_year, lt_now.tm_mon, lt_now.tm_mday, 12, 0, 0, 0, 0, -1))
                for i in range(6, -1, -1):
                    bucket_keys.append(time.strftime(py_fmt, time.localtime(noon_today - i * 86400)))

        for k in sorted(observed.keys()):
            if k not in bucket_keys:
                bucket_keys.append(k)
        bucket_keys.sort()

        points: List[Dict[str, Any]] = []
        max_cost = 0.0
        max_reqs = 0
        total_cost = 0.0
        total_reqs = 0
        for bkey in bucket_keys:
            item = observed.get(bkey) or {"requests": 0, "error_requests": 0, "tokens": 0, "cost_usd": 0.0}
            label = bkey[11:16] if hourly and len(bkey) >= 16 else bkey[5:10] if len(bkey) >= 10 else bkey
            c = round(float(item["cost_usd"]), 6)
            rq = int(item["requests"])
            max_cost = max(max_cost, c)
            max_reqs = max(max_reqs, rq)
            total_cost += c
            total_reqs += rq
            points.append(
                {
                    "bucket": bkey,
                    "label": label,
                    "requests": rq,
                    "error_requests": int(item["error_requests"]),
                    "tokens": int(item["tokens"]),
                    "cost_usd": c,
                }
            )

        return {
            "window": win,
            "granularity": granularity,
            "points": points,
            "max_cost_usd": round(max_cost, 6),
            "max_requests": max_reqs,
            "total_cost_usd": round(total_cost, 6),
            "total_requests": total_reqs,
        }


_DEFAULT_LEDGER: Optional[UsageLedger] = None
_DEFAULT_LEDGER_LOCK = threading.Lock()


def get_ledger(db_path: Optional[str] = None) -> UsageLedger:
    if db_path or os.environ.get("CLHUB_LEDGER_DB"):
        return UsageLedger(db_path=db_path)
    global _DEFAULT_LEDGER
    with _DEFAULT_LEDGER_LOCK:
        if _DEFAULT_LEDGER is None:
            _DEFAULT_LEDGER = UsageLedger()
        return _DEFAULT_LEDGER


def _fmt_tokens(n: int) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _fmt_bytes(n: int) -> str:
    val = float(max(0, int(n or 0)))
    for unit in ("B", "KiB", "MiB", "GiB"):
        if val < 1024.0 or unit == "GiB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(n)} B"


def format_stats(st: Dict[str, Any]) -> str:
    lines = [
        "=== CLHUB LEDGER DATABASE STATS ===",
        f"Database        : {st['db_path']}" + ("" if st.get("exists") else " (not created)"),
        f"Total Events    : {st['total_events']}",
        f"Disk Usage      : {_fmt_bytes(st['total_size_bytes'])} (db={_fmt_bytes(st['db_size_bytes'])}, wal={_fmt_bytes(st['wal_size_bytes'])})",
        f"Distinct Scope  : providers={st['distinct_providers']}, models={st['distinct_models']}, tasks={st['distinct_tasks']}",
    ]
    if st.get("oldest_iso") and st.get("newest_iso"):
        lines.append(f"Time Span (UTC) : {st['oldest_iso']} -> {st['newest_iso']}")
    return "\n".join(lines)


def format_summary(data: Dict[str, Any], since_label: str = "7d") -> str:
    tot = data["totals"]
    hit_pct = float(tot.get("cache_hit_rate") or 0.0) * 100.0
    saved = float(tot.get("cache_savings_usd") or 0.0)
    spend_line = f"Estimated Spend : ${tot['cost_usd']:.4f} USD (avg_latency={tot['avg_latency_ms']}ms)"
    if saved > 0:
        spend_line += f" | cache_saved=${saved:.4f} USD"
    lines = [
        f"=== CLHUB USAGE & COST LEDGER (window={since_label}) ===",
        f"Database        : {data['db_path']}",
        f"Requests        : {tot['requests']} (ok={tot['ok_requests']}, err={tot['error_requests']}, paid_fallbacks={tot['paid_fallbacks']})",
        f"Tokens          : in={_fmt_tokens(tot['input_tokens'])} cache_read={_fmt_tokens(tot['cache_read_tokens'])} "
        f"out={_fmt_tokens(tot['output_tokens'])} (total={_fmt_tokens(tot['total_tokens'])}, cache_hit={hit_pct:.1f}%)",
        spend_line,
    ]
    if tot["requests"] == 0:
        lines.append("Status          : no recorded requests in this window.")
        return "\n".join(lines)

    def _append_table(title: str, rows: List[Dict[str, Any]], key_field: str) -> None:
        if not rows:
            return
        lines.append("")
        lines.append(title)
        lines.append(f"{'NAME':<28} {'REQS':>6} {'TOKENS':>10} {'CACHE':>7} {'COST(USD)':>11} {'LAT(ms)':>8}")
        lines.append("-" * 76)
        for r in rows:
            name = str(r.get(key_field) or "")
            if len(name) > 27:
                name = name[:24] + "..."
            lines.append(
                f"{name:<28} {r['requests']:>6} {_fmt_tokens(r['total_tokens']):>10} "
                f"{r['cache_hit_rate'] * 100:>6.1f}% ${r['cost_usd']:>10.4f} {r['avg_latency_ms']:>8}"
            )

    _append_table("By Provider:", data.get("by_provider") or [], "provider")
    _append_table("By Model:", data.get("by_model") or [], "model")
    _append_table("By Ingress Protocol:", data.get("by_ingress") or [], "ingress")
    _append_table("By Task (CLHUB_TASK_ID):", data.get("by_task") or [], "task_id")
    _append_table("By Worktree:", data.get("by_worktree") or [], "worktree")
    return "\n".join(lines)


def format_group_table(title: str, rows: List[Dict[str, Any]], key_field: str) -> str:
    lines = [f"=== {title} ==="]
    if not rows:
        lines.append("No recorded requests in this window.")
        return "\n".join(lines)
    lines.append(f"{'NAME':<32} {'REQS':>6} {'IN':>8} {'OUT':>8} {'CACHE':>7} {'COST(USD)':>11} {'FALLBACK':>8}")
    lines.append("-" * 86)
    for r in rows:
        name = str(r.get(key_field) or "")
        if len(name) > 31:
            name = name[:28] + "..."
        lines.append(
            f"{name:<32} {r['requests']:>6} {_fmt_tokens(r['input_tokens']):>8} "
            f"{_fmt_tokens(r['output_tokens']):>8} {r['cache_hit_rate'] * 100:>6.1f}% "
            f"${r['cost_usd']:>10.4f} {r['paid_fallbacks']:>8}"
        )
    return "\n".join(lines)


def format_reliability(rows: List[Dict[str, Any]], since_label: str = "7d") -> str:
    lines = [f"=== CLHUB PROVIDER RELIABILITY & LATENCY (window={since_label}) ==="]
    if not rows:
        lines.append("No recorded requests in this window.")
        return "\n".join(lines)
    lines.append(
        f"{'PROVIDER':<14} {'REQS':>6} {'SUCCESS':>8} {'ERR':>5} "
        f"{'P50(ms)':>8} {'P95(ms)':>8} {'AVG(ms)':>8} {'RETRIES':>8} {'ERROR_CODES'}"
    )
    lines.append("-" * 88)
    for r in rows:
        pid = str(r.get("provider") or "")[:13]
        sr = f"{float(r.get('success_rate') or 0.0) * 100.0:.1f}%"
        err_map = r.get("error_statuses") or {}
        err_str = ",".join(f"{k}:{v}" for k, v in err_map.items()) if err_map else "-"
        lines.append(
            f"{pid:<14} {int(r.get('requests') or 0):>6} {sr:>8} {int(r.get('error_requests') or 0):>5} "
            f"{int(r.get('p50_latency_ms') or 0):>8} {int(r.get('p95_latency_ms') or 0):>8} "
            f"{int(r.get('avg_latency_ms') or 0):>8} {int(r.get('total_retries') or 0):>8} {err_str}"
        )
    return "\n".join(lines)


def format_tail(rows: List[Dict[str, Any]]) -> str:
    lines = ["=== CLHUB LEDGER RECENT REQUESTS ==="]
    if not rows:
        lines.append("No recorded requests.")
        return "\n".join(lines)
    lines.append(f"{'TIME':<19} {'TASK':<14} {'WORKTREE':<18} {'PROVIDER':<10} {'INGRESS':<10} {'TOK(I/O)':<13} {'COST':>9} {'ST'}")
    lines.append("-" * 104)
    ingress_short = {
        "anthropic_messages": "anthropic",
        "openai_chat": "oai-chat",
        "openai_responses": "oai-resp",
    }
    for r in rows:
        t_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(r.get("ts") or 0)))
        task = str(r.get("task_id") or "unscoped")[:13]
        wt = (str(r.get("worktree") or "-") or "-")[:17]
        prov = str(r.get("provider") or "")[:9]
        ing = ingress_short.get(str(r.get("ingress") or ""), str(r.get("ingress") or ""))[:9]
        toks = f"{_fmt_tokens(r.get('input_tokens', 0))}/{_fmt_tokens(r.get('output_tokens', 0))}"
        cost = f"${float(r.get('cost_usd') or 0.0):.4f}"
        st = str(r.get("status") or "ok")[:6]
        lines.append(f"{t_str:<19} {task:<14} {wt:<18} {prov:<10} {ing:<10} {toks:<13} {cost:>9} {st}")
    return "\n".join(lines)


EXPORT_CSV_COLUMNS: Tuple[str, ...] = (
    "id",
    "ts",
    "ts_iso",
    "task_id",
    "worktree",
    "provider",
    "model",
    "ingress",
    "scenario",
    "input_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "output_tokens",
    "cost_usd",
    "latency_ms",
    "status",
    "paid_fallback",
    "retries",
    "http_status",
)


def format_export_rows(
    rows: List[Dict[str, Any]],
    *,
    fmt: str = "jsonl",
    window: str = "all",
) -> str:
    fmt_norm = (fmt or "jsonl").strip().lower()
    if fmt_norm == "jsonl":
        if not rows:
            return ""
        return "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
    if fmt_norm == "json":
        payload = {
            "window": window,
            "count": len(rows),
            "events": rows,
        }
        return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if fmt_norm == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=list(EXPORT_CSV_COLUMNS),
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        for row in rows:
            item = dict(row)
            ts_val = float(item.get("ts") or 0.0)
            item["ts_iso"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_val))
            writer.writerow(item)
        return buf.getvalue()
    raise ValueError(f"Unsupported export format: '{fmt}' (expected jsonl, json, or csv)")


def format_markdown_report(
    data: Dict[str, Any],
    *,
    since_label: str = "7d",
    budget_status: Optional[Dict[str, Any]] = None,
) -> str:
    """Render a compact Markdown cost & telemetry briefing for daily/weekly reviews."""
    tot = data["totals"]
    hit_pct = float(tot.get("cache_hit_rate") or 0.0) * 100.0
    saved = float(tot.get("cache_savings_usd") or 0.0)
    gen_iso = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime())
    lines = [
        f"# clhub Cost & Telemetry Report ({since_label})",
        "",
        f"- **Generated**: {gen_iso}",
        f"- **Requests**: {tot['requests']} (ok={tot['ok_requests']}, err={tot['error_requests']}, paid_fallbacks={tot['paid_fallbacks']})",
        f"- **Tokens**: {_fmt_tokens(tot['total_tokens'])} total (in={_fmt_tokens(tot['input_tokens'])}, cache_read={_fmt_tokens(tot['cache_read_tokens'])}, out={_fmt_tokens(tot['output_tokens'])}, cache_hit={hit_pct:.1f}%)",
        f"- **Estimated Spend**: `${tot['cost_usd']:.4f} USD` (avg latency: `{tot['avg_latency_ms']}ms`)",
        f"- **Prompt Cache Savings**: `${saved:.4f} USD`",
    ]

    def _md_table(heading: str, rows: List[Dict[str, Any]], key_field: str) -> None:
        if not rows:
            return
        lines.extend([
            "",
            f"## {heading}",
            "",
            "| Name | Requests | Tokens | Cache Hit | Cost (USD) | Avg Latency |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for r in rows:
            name = str(r.get(key_field) or "").replace("|", "\\|")
            lines.append(
                f"| `{name}` | {r['requests']} | {_fmt_tokens(r['total_tokens'])} | "
                f"{r['cache_hit_rate'] * 100:.1f}% | `${r['cost_usd']:.4f}` | {r['avg_latency_ms']}ms |"
            )

    if tot["requests"] == 0:
        lines.extend(["", "_No recorded requests in this window._"])
    else:
        _md_table("By Provider", data.get("by_provider") or [], "provider")
        _md_table("By Worktree", data.get("by_worktree") or [], "worktree")
        _md_table("By Model", data.get("by_model") or [], "model")
        _md_table("By Ingress Protocol", data.get("by_ingress") or [], "ingress")

    if isinstance(budget_status, dict):
        lines.extend(["", "## Budget Guardrails", ""])
        if not budget_status.get("active"):
            lines.append("- **Enforcement**: DISABLED (no caps configured)")
        else:
            daily_lim = budget_status.get("daily_usd")
            daily_spent = float(budget_status.get("daily_spent_24h_usd") or 0.0)
            daily_str = f"`${daily_spent:.4f} / ${float(daily_lim):.4f}`" if daily_lim is not None else f"unlimited (24h spend: `${daily_spent:.4f}`)"
            lines.append(
                f"- **Enforcement**: ACTIVE (default action: `{budget_status.get('action', 'downgrade')}`, "
                f"warn_pct: `{budget_status.get('warn_pct', 80.0):.0f}%`, daily cap: {daily_str})"
            )
            for section_label, items, key_field in (
                ("Task", budget_status.get("tasks") or [], "task_id"),
                ("Worktree", budget_status.get("worktrees") or [], "worktree"),
                ("Provider (24h)", budget_status.get("providers") or [], "provider"),
            ):
                for item in items:
                    state = "EXCEEDED" if item.get("exceeded") else ("WARN" if item.get("warning") else "OK")
                    lines.append(
                        f"- **{section_label} `{item.get(key_field, '')}`**: "
                        f"`${float(item.get('spent_usd') or 0.0):.4f} / ${float(item.get('limit_usd') or 0.0):.4f}` "
                        f"({float(item.get('pct_used') or 0.0):.1f}%, `{item.get('action', '')}`, **{state}**)"
                    )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub ledger",
        description="Inspect local per-task and per-worktree token usage, cost, and routing ledger.",
    )
    sub = parser.add_subparsers(dest="command")

    p_sum = sub.add_parser("summary", help="Show aggregated usage and estimated USD spend (default)")
    p_sum.add_argument("--since", default="7d", help="Time window: e.g. 24h, 7d, 30d, all (default: 7d)")
    p_sum.add_argument("--task", dest="task_id", help="Filter by task ID")
    p_sum.add_argument("--worktree", help="Filter by worktree name")
    p_sum.add_argument("--provider", help="Filter by provider ID")
    p_sum.add_argument("--json", action="store_true")

    p_tasks = sub.add_parser("tasks", help="Rank tasks by cost and token usage")
    p_tasks.add_argument("--since", default="7d")
    p_tasks.add_argument("--limit", type=int, default=25)
    p_tasks.add_argument("--json", action="store_true")

    p_wt = sub.add_parser("worktrees", help="Rank worktrees by cost and token usage")
    p_wt.add_argument("--since", default="7d")
    p_wt.add_argument("--limit", type=int, default=25)
    p_wt.add_argument("--json", action="store_true")

    p_models = sub.add_parser("models", help="Rank models by cost and token usage")
    p_models.add_argument("--since", default="7d")
    p_models.add_argument("--limit", type=int, default=25)
    p_models.add_argument("--json", action="store_true")

    p_proto = sub.add_parser("protocols", aliases=["ingress"], help="Rank ingress protocols by request volume and cost")
    p_proto.add_argument("--since", default="7d")
    p_proto.add_argument("--limit", type=int, default=25)
    p_proto.add_argument("--json", action="store_true")

    p_rel = sub.add_parser("reliability", help="Show per-provider success rate, P50/P95 latency, retries, and error statuses")
    p_rel.add_argument("--since", default="7d")
    p_rel.add_argument("--limit", type=int, default=25)
    p_rel.add_argument("--json", action="store_true")

    p_tail = sub.add_parser("tail", help="Show most recent recorded requests")
    p_tail.add_argument("--limit", type=int, default=20)
    p_tail.add_argument("--task", dest="task_id")
    p_tail.add_argument("--worktree")
    p_tail.add_argument("--provider")
    p_tail.add_argument("--json", action="store_true")

    p_exp = sub.add_parser("export", help="Export ledger events as JSONL, JSON, or CSV")
    p_exp.add_argument("--since", default="all")
    p_exp.add_argument("--task", dest="task_id")
    p_exp.add_argument("--worktree")
    p_exp.add_argument("--provider")
    p_exp.add_argument("--model", help="Filter by model name")
    p_exp.add_argument("--ingress", help="Filter by ingress protocol")
    p_exp.add_argument("--format", dest="fmt", choices=["jsonl", "json", "csv"], default="jsonl", help="Export format (default: jsonl)")
    p_exp.add_argument("-o", "--output", help="Write exported output to a file path (0o600 permissions)")

    p_rep = sub.add_parser("report", help="Generate a Markdown cost & telemetry briefing")
    p_rep.add_argument("--since", default="24h", help="Time window: e.g. 24h, 7d, 30d, all (default: 24h)")
    p_rep.add_argument("--task", dest="task_id", help="Filter by task ID")
    p_rep.add_argument("--worktree", help="Filter by worktree name")
    p_rep.add_argument("--provider", help="Filter by provider ID")
    p_rep.add_argument("-o", "--output", help="Write Markdown report to a file path (0o600 permissions)")
    p_rep.add_argument("--json", action="store_true")

    p_stats = sub.add_parser("stats", help="Show ledger SQLite database size, row counts, and retention span")
    p_stats.add_argument("--json", action="store_true")

    p_prune = sub.add_parser("prune", help="Delete old ledger events with optional dry-run and VACUUM")
    p_prune.add_argument("--keep-days", type=int, default=30, help="Keep events from the last N days (default: 30)")
    p_prune.add_argument("--older-than", dest="older_than", help="Duration threshold, e.g. 24h, 7d, 30d (overrides --keep-days)")
    p_prune.add_argument("--dry-run", action="store_true", help="Preview how many events would be deleted without modifying DB")
    p_prune.add_argument("--vacuum", action="store_true", help="Run WAL checkpoint + SQLite VACUUM to reclaim disk space")
    p_prune.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(argv) if argv is not None else sys.argv[1:]
    known_cmds = {"summary", "tasks", "worktrees", "models", "protocols", "ingress", "reliability", "tail", "export", "report", "stats", "prune", "-h", "--help"}
    if not args_list or (args_list[0] not in known_cmds):
        args_list = ["summary"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)
    cmd = args.command or "summary"
    ledger = get_ledger()

    if cmd == "summary":
        since_sec = parse_since_duration(args.since)
        data = ledger.summary(
            since_seconds=since_sec,
            task_id=args.task_id,
            worktree=args.worktree,
            provider=args.provider,
        )
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(format_summary(data, since_label=args.since))
        return 0

    if cmd == "tasks":
        since_sec = parse_since_duration(args.since)
        rows = ledger.group_breakdown("task_id", since_seconds=since_sec, limit=args.limit)
        if args.json:
            print(json.dumps({"window": args.since, "tasks": rows}, indent=2, ensure_ascii=False))
        else:
            print(format_group_table(f"CLHUB LEDGER BY TASK (window={args.since})", rows, "task_id"))
        return 0

    if cmd == "worktrees":
        since_sec = parse_since_duration(args.since)
        rows = ledger.group_breakdown("worktree", since_seconds=since_sec, limit=args.limit)
        if args.json:
            print(json.dumps({"window": args.since, "worktrees": rows}, indent=2, ensure_ascii=False))
        else:
            print(format_group_table(f"CLHUB LEDGER BY WORKTREE (window={args.since})", rows, "worktree"))
        return 0

    if cmd == "models":
        since_sec = parse_since_duration(args.since)
        rows = ledger.group_breakdown("model", since_seconds=since_sec, limit=args.limit)
        if args.json:
            print(json.dumps({"window": args.since, "models": rows}, indent=2, ensure_ascii=False))
        else:
            print(format_group_table(f"CLHUB LEDGER BY MODEL (window={args.since})", rows, "model"))
        return 0

    if cmd in ("protocols", "ingress"):
        since_sec = parse_since_duration(args.since)
        rows = ledger.group_breakdown("ingress", since_seconds=since_sec, limit=args.limit)
        if args.json:
            print(json.dumps({"window": args.since, "protocols": rows}, indent=2, ensure_ascii=False))
        else:
            print(format_group_table(f"CLHUB LEDGER BY INGRESS PROTOCOL (window={args.since})", rows, "ingress"))
        return 0

    if cmd == "reliability":
        since_sec = parse_since_duration(args.since)
        rows = ledger.provider_reliability(since_seconds=since_sec, limit=args.limit)
        if args.json:
            print(json.dumps({"window": args.since, "providers": rows}, indent=2, ensure_ascii=False))
        else:
            print(format_reliability(rows, since_label=args.since))
        return 0

    if cmd == "tail":
        rows = ledger.recent(
            limit=args.limit,
            task_id=args.task_id,
            worktree=args.worktree,
            provider=args.provider,
        )
        if args.json:
            print(json.dumps({"events": rows}, indent=2, ensure_ascii=False))
        else:
            print(format_tail(rows))
        return 0

    if cmd == "export":
        since_sec = parse_since_duration(args.since)
        rows = ledger.export_rows(
            since_seconds=since_sec,
            task_id=args.task_id,
            worktree=args.worktree,
            provider=args.provider,
            model=args.model,
            ingress=args.ingress,
        )
        rendered = format_export_rows(rows, fmt=args.fmt, window=args.since)
        if args.output:
            out_path = os.path.abspath(os.path.expanduser(args.output))
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            with open(out_path, "w", encoding="utf-8", newline="") as f:
                f.write(rendered)
            try:
                os.chmod(out_path, 0o600)
            except OSError:
                pass
            print(f"Exported {len(rows)} ledger event(s) ({args.fmt}) to {out_path}")
        else:
            sys.stdout.write(rendered)
        return 0

    if cmd == "report":
        since_sec = parse_since_duration(args.since)
        data = ledger.summary(
            since_seconds=since_sec,
            task_id=args.task_id,
            worktree=args.worktree,
            provider=args.provider,
        )
        budget_st = None
        try:
            from clhub_bridge.budget import collect_budget_status

            budget_st = collect_budget_status(ledger=ledger)
        except Exception:
            budget_st = None
        md = format_markdown_report(data, since_label=args.since, budget_status=budget_st)
        if args.output:
            out_path = os.path.abspath(os.path.expanduser(args.output))
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(md)
            try:
                os.chmod(out_path, 0o600)
            except OSError:
                pass
            if args.json:
                print(json.dumps({"window": args.since, "output": out_path, "totals": data["totals"]}, indent=2, ensure_ascii=False))
            else:
                print(f"Wrote Markdown report ({args.since}) to {out_path}")
        elif args.json:
            print(json.dumps({"window": args.since, "markdown": md, "summary": data, "budget": budget_st}, indent=2, ensure_ascii=False))
        else:
            sys.stdout.write(md)
        return 0

    if cmd == "stats":
        st = ledger.stats()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_stats(st))
        return 0

    if cmd == "prune":
        older_sec: Optional[float] = None
        if args.older_than:
            older_sec = parse_since_duration(args.older_than)
            if older_sec is None:
                print("clhub ledger prune error: --older-than must be a finite duration (e.g. 30d, 24h).", file=sys.stderr)
                return 2
        res = ledger.prune_events(
            older_than_seconds=older_sec,
            keep_days=args.keep_days,
            dry_run=args.dry_run,
            vacuum=args.vacuum,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif res.get("dry_run"):
            print(
                f"[DRY-RUN] Would prune {res['would_delete']} ledger event(s) older than {res['cutoff_iso']} "
                f"({res['remaining']} would remain, db={_fmt_bytes(res['size_before_bytes'])})."
            )
        else:
            vac_note = f", vacuumed (reclaimed {_fmt_bytes(res['reclaimed_bytes'])})" if res.get("vacuumed") else ""
            print(
                f"Pruned {res['deleted']} ledger event(s) older than {res['cutoff_iso']} "
                f"({res['remaining']} remaining, db={_fmt_bytes(res['size_after_bytes'])}{vac_note})."
            )
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
