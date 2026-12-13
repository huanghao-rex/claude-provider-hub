"""Zero-token provider reachability, auth, and latency prober (`clhub ping`).

Probes configured local and cloud AI providers concurrently using lightweight
read-only HTTP requests (no token spend, never prints or logs API keys).

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import shutil
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from clhub_bridge.endpoints import apply_endpoint_overrides

DEFAULT_BRIDGE_PORT = 58488


def default_providers_path() -> str:
    env_path = os.environ.get("CLHUB_PROVIDERS_FILE")
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "providers.json"))


def load_providers(providers_path: Optional[str] = None) -> List[Dict[str, Any]]:
    path = providers_path or default_providers_path()
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    return apply_endpoint_overrides(list(doc.get("providers") or []))


def resolve_provider_key(
    provider: Dict[str, Any],
    *,
    keys_dir: Optional[str] = None,
    legacy_keys_dir: Optional[str] = None,
) -> Tuple[Optional[str], str]:
    """Resolve API key strictly from env or ~/.config/clhub/keys/<id>."""
    pid = str(provider.get("id") or "")
    auth = str(provider.get("auth") or "")
    if auth in ("subscription", "local"):
        return None, auth

    key_env = str(provider.get("key_env") or "")
    alt_env = str(provider.get("alt_env") or "")
    if key_env and os.environ.get(key_env):
        return os.environ.get(key_env, "").strip(), f"env:{key_env}"
    if alt_env and os.environ.get(alt_env):
        return os.environ.get(alt_env, "").strip(), f"env:{alt_env}"

    kdir = keys_dir or os.path.expanduser("~/.config/clhub/keys")
    ldir = legacy_keys_dir or os.path.expanduser("~/.config/clagy/keys")
    for folder in (kdir, ldir):
        fpath = os.path.join(folder, pid)
        if os.path.isfile(fpath) and os.path.getsize(fpath) > 0:
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                if val:
                    return val, f"file:{fpath}"
            except OSError:
                pass
    return None, "missing"


def _http_probe(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 5.0,
    bypass_proxy: bool = False,
    opener: Optional[Any] = None,
) -> Tuple[int, Optional[bytes], Optional[str], int]:
    """Perform a GET probe and return (http_status, body_bytes, error_text, latency_ms)."""
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    t0 = time.monotonic()
    try:
        if opener is not None:
            resp_ctx = opener.open(req, timeout=timeout)
        elif bypass_proxy:
            no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_ctx = no_proxy.open(req, timeout=timeout)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout)
        with resp_ctx as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read(4096)
            lat = int(round((time.monotonic() - t0) * 1000.0))
            return status, body, None, lat
    except urllib.error.HTTPError as err:
        lat = int(round((time.monotonic() - t0) * 1000.0))
        return int(err.code), None, str(err.reason or f"HTTP {err.code}"), lat
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as err:
        lat = int(round((time.monotonic() - t0) * 1000.0))
        reason = getattr(err, "reason", err)
        return 0, None, str(reason), lat


def _probe_url_for_provider(provider: Dict[str, Any], bridge_port: int) -> Tuple[str, Dict[str, str], bool]:
    pid = str(provider.get("id") or "")
    proto = str(provider.get("protocol") or "")
    base_url = str(provider.get("base_url") or "").rstrip("/")

    if proto == "local-process" or pid == "agy":
        return f"http://127.0.0.1:{bridge_port}/health", {}, True
    if pid == "ollama":
        return f"{base_url}/api/tags", {}, True
    if proto == "anthropic":
        return f"{base_url}/v1/models", {"anthropic-version": "2023-06-01"}, False
    if proto == "openai-chat":
        return f"{base_url}/models", {}, False
    return base_url, {}, False


def probe_provider(
    provider: Dict[str, Any],
    *,
    timeout: float = 5.0,
    bridge_port: int = DEFAULT_BRIDGE_PORT,
    keys_dir: Optional[str] = None,
    legacy_keys_dir: Optional[str] = None,
    http_probe_fn: Optional[Callable[..., Tuple[int, Optional[bytes], Optional[str], int]]] = None,
) -> Dict[str, Any]:
    """Probe a single provider and return a structured status record."""
    pid = str(provider.get("id") or "")
    name = str(provider.get("name") or pid)
    proto = str(provider.get("protocol") or "")
    auth = str(provider.get("auth") or "")
    key, key_source = resolve_provider_key(provider, keys_dir=keys_dir, legacy_keys_dir=legacy_keys_dir)
    probe_fn = http_probe_fn or _http_probe

    base_rec: Dict[str, Any] = {
        "id": pid,
        "name": name,
        "alias": str(provider.get("alias") or ""),
        "protocol": proto,
        "auth": auth,
        "key_source": key_source,
        "configured": auth in ("subscription", "local") or bool(key),
        "status": "UNCONFIGURED",
        "http_status": None,
        "latency_ms": None,
        "endpoint": None,
        "detail": "",
    }

    if pid == "codex" and auth == "subscription":
        clcd_bin = shutil.which("clcd")
        codex_bin = shutil.which("codex")
        if clcd_bin or codex_bin:
            base_rec["status"] = "OK"
            base_rec["detail"] = f"cli ready ({os.path.basename(clcd_bin or codex_bin or '')})"
            return base_rec
        base_rec["configured"] = False
        base_rec["status"] = "UNCONFIGURED"
        base_rec["detail"] = "clcd/codex CLI not found on PATH"
        return base_rec

    if auth == "api" and not key:
        base_rec["status"] = "UNCONFIGURED"
        base_rec["detail"] = f"missing API key ({provider.get('key_env') or pid})"
        return base_rec

    url, headers, bypass_proxy = _probe_url_for_provider(provider, bridge_port)
    base_rec["endpoint"] = url

    if auth == "api" and key:
        if proto == "anthropic":
            headers["x-api-key"] = key
            headers["Authorization"] = f"Bearer {key}"
        else:
            headers["Authorization"] = f"Bearer {key}"

    http_code, body, err_msg, lat_ms = probe_fn(
        url,
        headers=headers,
        timeout=timeout,
        bypass_proxy=bypass_proxy,
    )
    base_rec["latency_ms"] = lat_ms
    base_rec["http_status"] = http_code if http_code > 0 else None

    if http_code == 0:
        base_rec["status"] = "UNREACHABLE"
        base_rec["detail"] = err_msg or "connection failed"
        return base_rec

    if 200 <= http_code < 300:
        base_rec["status"] = "OK"
        if pid == "agy" and body:
            try:
                doc = json.loads(body.decode("utf-8", errors="ignore"))
                ver = doc.get("version") or ""
                mode = doc.get("mode") or "bridge"
                base_rec["detail"] = f"{mode} v{ver}".strip()
            except Exception:
                base_rec["detail"] = f"HTTP {http_code}"
        elif pid == "ollama" and body:
            try:
                doc = json.loads(body.decode("utf-8", errors="ignore"))
                models = doc.get("models")
                if isinstance(models, list):
                    base_rec["detail"] = f"{len(models)} local model(s)"
                else:
                    base_rec["detail"] = f"HTTP {http_code}"
            except Exception:
                base_rec["detail"] = f"HTTP {http_code}"
        else:
            base_rec["detail"] = f"HTTP {http_code}"
        return base_rec

    if http_code in (401, 403):
        base_rec["status"] = "AUTH_ERROR"
        base_rec["detail"] = f"HTTP {http_code} (invalid or unauthorized key)"
        return base_rec

    if http_code == 429:
        base_rec["status"] = "RATE_LIMITED"
        base_rec["detail"] = "HTTP 429 (rate limited, endpoint reachable)"
        return base_rec

    if proto == "anthropic" and http_code in (404, 405):
        base_rec["status"] = "OK"
        base_rec["detail"] = f"reachable (HTTP {http_code} on /v1/models)"
        return base_rec

    base_rec["status"] = "ERROR"
    base_rec["detail"] = f"HTTP {http_code}" + (f" ({err_msg})" if err_msg else "")
    return base_rec


def ping_providers(
    target: Optional[str] = None,
    *,
    configured_only: bool = False,
    timeout: float = 5.0,
    bridge_port: int = DEFAULT_BRIDGE_PORT,
    providers_path: Optional[str] = None,
    keys_dir: Optional[str] = None,
    legacy_keys_dir: Optional[str] = None,
    http_probe_fn: Optional[Callable[..., Tuple[int, Optional[bytes], Optional[str], int]]] = None,
) -> Dict[str, Any]:
    """Probe one or all providers concurrently and return summary + per-provider results."""
    all_providers = load_providers(providers_path)
    selected: List[Dict[str, Any]]
    if target and target.strip().lower() not in ("all", "*"):
        t = target.strip().lower()
        match = [
            p for p in all_providers
            if str(p.get("id") or "").lower() == t or str(p.get("alias") or "").lower() == t
        ]
        if not match:
            raise ValueError(f"Unknown provider '{target}'.")
        selected = match
    else:
        selected = all_providers

    if configured_only:
        filtered: List[Dict[str, Any]] = []
        for p in selected:
            key, _ = resolve_provider_key(p, keys_dir=keys_dir, legacy_keys_dir=legacy_keys_dir)
            if p.get("auth") in ("subscription", "local") or bool(key):
                filtered.append(p)
        selected = filtered

    order = {str(p.get("id") or ""): idx for idx, p in enumerate(selected)}
    results: List[Dict[str, Any]] = []
    max_workers = max(1, min(6, len(selected)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(
                probe_provider,
                p,
                timeout=timeout,
                bridge_port=bridge_port,
                keys_dir=keys_dir,
                legacy_keys_dir=legacy_keys_dir,
                http_probe_fn=http_probe_fn,
            )
            for p in selected
        ]
        for fut in as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: order.get(str(r.get("id") or ""), 999))
    counts: Dict[str, int] = {}
    for r in results:
        st = str(r.get("status") or "ERROR")
        counts[st] = counts.get(st, 0) + 1

    return {
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "timeout_seconds": timeout,
        "total": len(results),
        "counts": counts,
        "results": results,
    }


def format_ping_results(data: Dict[str, Any]) -> str:
    results = data.get("results") or []
    counts = data.get("counts") or {}
    summary_parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    lines = [
        "=== CLHUB PROVIDER CONNECTIVITY & LATENCY PROBE ===",
        f"Checked         : {data.get('total', len(results))} provider(s) (timeout={data.get('timeout_seconds', 5.0)}s) | "
        + (", ".join(summary_parts) if summary_parts else "none"),
    ]
    if not results:
        lines.append("No matching providers.")
        return "\n".join(lines)
    lines.append("")
    lines.append(f"{'PROVIDER':<11} {'ALIAS':<7} {'STATUS':<13} {'LATENCY':>9}  {'DETAIL'}")
    lines.append("-" * 78)
    for r in results:
        lat = f"{int(r['latency_ms'])}ms" if r.get("latency_ms") is not None else "-"
        lines.append(
            f"{str(r.get('id') or ''):<11} {str(r.get('alias') or ''):<7} "
            f"{str(r.get('status') or ''):<13} {lat:>9}  {str(r.get('detail') or '')}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub ping",
        description="Zero-token reachability, auth, and latency probe for local and cloud providers.",
    )
    parser.add_argument("provider", nargs="?", default="all", help="Provider ID/alias or 'all' (default: all)")
    parser.add_argument("--all", dest="probe_all", action="store_true", help="Probe all providers")
    parser.add_argument("--configured-only", action="store_true", help="Only probe configured providers")
    parser.add_argument("--timeout", type=float, default=5.0, help="Per-provider timeout in seconds (default: 5.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT, help="Local bridge port (default: 58488)")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target = "all" if args.probe_all else args.provider
    try:
        data = ping_providers(
            target,
            configured_only=args.configured_only,
            timeout=max(0.5, float(args.timeout)),
            bridge_port=int(args.port),
        )
    except ValueError as err:
        print(f"clhub ping error: {err}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(format_ping_results(data))

    bad_statuses = {"AUTH_ERROR", "UNREACHABLE", "ERROR"}
    if target not in ("all", "*") and any(r.get("status") in bad_statuses for r in data["results"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
