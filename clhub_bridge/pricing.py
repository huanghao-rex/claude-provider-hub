"""Custom model pricing manager for clhub (`clhub pricing`).

Manages per-model USD / 1M token overrides in `~/.config/clhub/pricing.json`
(or `CLHUB_PRICING_FILE`) layered on top of `DEFAULT_PRICING_PER_1M` in
`clhub_bridge/ledger.py`.

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from .ledger import (
    CUSTOM_PRICING_FILE,
    DEFAULT_PRICING_PER_1M,
    ZERO_COST_PROVIDERS,
    _load_custom_pricing,
)


def pricing_file_path(path: Optional[str] = None) -> str:
    return os.path.abspath(
        os.path.expanduser(path or os.environ.get("CLHUB_PRICING_FILE") or CUSTOM_PRICING_FILE)
    )


def _read_raw_custom_pricing(path: Optional[str] = None) -> Dict[str, Dict[str, float]]:
    cfg_path = pricing_file_path(path)
    if not os.path.isfile(cfg_path):
        return {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        out: Dict[str, Dict[str, float]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if not key:
                continue
            if isinstance(v, dict):
                inp = float(v.get("input", 0.0))
                out[key] = {
                    "input": inp,
                    "cache_read": float(v.get("cache_read", inp * 0.25)),
                    "cache_creation": float(v.get("cache_creation", inp)),
                    "output": float(v.get("output", 0.0)),
                }
            elif isinstance(v, (list, tuple)) and len(v) == 4:
                out[key] = {
                    "input": float(v[0]),
                    "cache_read": float(v[1]),
                    "cache_creation": float(v[2]),
                    "output": float(v[3]),
                }
        return out
    except Exception:
        return {}


def save_custom_pricing(data: Dict[str, Dict[str, float]], path: Optional[str] = None) -> str:
    """Atomically persist custom pricing map with 0o600 permissions."""
    cfg_path = pricing_file_path(path)
    parent = os.path.dirname(cfg_path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    normalized = {k: data[k] for k in sorted(data.keys())}
    fd, tmp_path = tempfile.mkstemp(prefix=".pricing-", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(normalized, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, cfg_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return cfg_path


def set_model_pricing(
    model: str,
    *,
    input_rate: float,
    output_rate: float,
    cache_read_rate: Optional[float] = None,
    cache_creation_rate: Optional[float] = None,
    path: Optional[str] = None,
) -> Dict[str, Any]:
    mkey = (model or "").strip().lower()
    if not mkey:
        raise ValueError("Model name must not be empty.")
    inp = float(input_rate)
    outp = float(output_rate)
    cr = round(inp * 0.25, 6) if cache_read_rate is None else float(cache_read_rate)
    cc = inp if cache_creation_rate is None else float(cache_creation_rate)
    for name, val in (("input", inp), ("output", outp), ("cache_read", cr), ("cache_creation", cc)):
        if val < 0:
            raise ValueError(f"Rate '{name}' must be >= 0 (got {val}).")

    data = _read_raw_custom_pricing(path)
    entry = {
        "input": round(inp, 6),
        "cache_read": round(cr, 6),
        "cache_creation": round(cc, 6),
        "output": round(outp, 6),
    }
    data[mkey] = entry
    saved_path = save_custom_pricing(data, path)
    return {
        "ok": True,
        "model": mkey,
        "rates_per_1m_usd": entry,
        "pricing_file": saved_path,
    }


def reset_model_pricing(
    model: Optional[str] = None,
    *,
    reset_all: bool = False,
    path: Optional[str] = None,
) -> Dict[str, Any]:
    cfg_path = pricing_file_path(path)
    data = _read_raw_custom_pricing(cfg_path)
    if reset_all:
        removed = sorted(data.keys())
        if os.path.isfile(cfg_path):
            save_custom_pricing({}, cfg_path)
        return {
            "ok": True,
            "reset_all": True,
            "removed": removed,
            "pricing_file": cfg_path,
        }

    mkey = (model or "").strip().lower()
    if not mkey:
        raise ValueError("Provide a model name or pass --all.")
    existed = mkey in data
    if existed:
        del data[mkey]
        save_custom_pricing(data, cfg_path)
    return {
        "ok": True,
        "model": mkey,
        "removed": [mkey] if existed else [],
        "existed": existed,
        "pricing_file": cfg_path,
    }


def collect_pricing_table(
    *,
    custom_only: bool = False,
    model_filter: Optional[str] = None,
    path: Optional[str] = None,
) -> Dict[str, Any]:
    cfg_path = pricing_file_path(path)
    custom: Dict[str, Tuple[float, float, float, float]] = _load_custom_pricing(cfg_path)
    filt = (model_filter or "").strip().lower()

    keys = sorted(custom.keys()) if custom_only else sorted(set(DEFAULT_PRICING_PER_1M.keys()) | set(custom.keys()))
    rows: List[Dict[str, Any]] = []
    for mkey in keys:
        if filt and filt not in mkey:
            continue
        is_custom = mkey in custom
        rates = custom[mkey] if is_custom else DEFAULT_PRICING_PER_1M[mkey]
        rows.append(
            {
                "model": mkey,
                "source": "custom" if is_custom else "builtin",
                "input": rates[0],
                "cache_read": rates[1],
                "cache_creation": rates[2],
                "output": rates[3],
                "overrides_builtin": is_custom and (mkey in DEFAULT_PRICING_PER_1M),
            }
        )
    return {
        "pricing_file": cfg_path,
        "pricing_file_exists": os.path.isfile(cfg_path),
        "zero_cost_providers": sorted(ZERO_COST_PROVIDERS),
        "custom_count": len(custom),
        "builtin_count": len(DEFAULT_PRICING_PER_1M),
        "models": rows,
    }


def format_pricing_table(data: Dict[str, Any]) -> str:
    lines = [
        "=== CLHUB MODEL PRICING TABLE (USD per 1M tokens) ===",
        f"Custom File         : {data['pricing_file']}"
        + (" (present)" if data.get("pricing_file_exists") else " (not created)"),
        f"Zero-Cost Providers : {', '.join(data.get('zero_cost_providers') or [])}",
        f"Entries             : {len(data.get('models') or [])} shown "
        f"(builtin={data.get('builtin_count', 0)}, custom={data.get('custom_count', 0)})",
    ]
    rows = data.get("models") or []
    if not rows:
        lines.append("No matching model pricing entries.")
        return "\n".join(lines)
    lines.append("")
    lines.append(f"{'MODEL':<30} {'INPUT':>8} {'CACHE_R':>8} {'CACHE_W':>8} {'OUTPUT':>8}  {'SOURCE'}")
    lines.append("-" * 78)
    for r in rows:
        src = "custom*" if r.get("overrides_builtin") else str(r.get("source") or "")
        lines.append(
            f"{str(r['model']):<30} {r['input']:>8.3f} {r['cache_read']:>8.3f} "
            f"{r['cache_creation']:>8.3f} {r['output']:>8.3f}  {src}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub pricing",
        description="Inspect or override per-model USD/1M token pricing used by the local ledger.",
    )
    sub = parser.add_subparsers(dest="command")

    p_show = sub.add_parser("show", help="Show effective built-in + custom model pricing table (default)")
    p_show.add_argument("--custom-only", action="store_true", help="Only show custom overrides")
    p_show.add_argument("--model", help="Filter models by substring")
    p_show.add_argument("--json", action="store_true")

    p_set = sub.add_parser("set", help="Set or override USD/1M token rates for a model")
    p_set.add_argument("model", help="Model name or prefix (stored lowercase)")
    p_set.add_argument("--input", dest="input_rate", type=float, required=True, help="Input USD per 1M tokens")
    p_set.add_argument("--output", dest="output_rate", type=float, required=True, help="Output USD per 1M tokens")
    p_set.add_argument("--cache-read", dest="cache_read_rate", type=float, default=None, help="Cache read USD/1M (default: 25%% of input)")
    p_set.add_argument("--cache-creation", dest="cache_creation_rate", type=float, default=None, help="Cache creation USD/1M (default: input)")
    p_set.add_argument("--json", action="store_true")

    p_reset = sub.add_parser("reset", help="Remove custom pricing override for a model or all models")
    p_reset.add_argument("model", nargs="?", help="Model name to reset")
    p_reset.add_argument("--all", dest="reset_all", action="store_true", help="Reset all custom overrides")
    p_reset.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(argv) if argv is not None else sys.argv[1:]
    known = {"show", "set", "reset", "-h", "--help"}
    if not args_list or (args_list[0] not in known):
        args_list = ["show"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)
    cmd = args.command or "show"

    try:
        if cmd == "show":
            data = collect_pricing_table(custom_only=args.custom_only, model_filter=args.model)
            if args.json:
                print(json.dumps(data, indent=2, ensure_ascii=False))
            else:
                print(format_pricing_table(data))
            return 0

        if cmd == "set":
            res = set_model_pricing(
                args.model,
                input_rate=args.input_rate,
                output_rate=args.output_rate,
                cache_read_rate=args.cache_read_rate,
                cache_creation_rate=args.cache_creation_rate,
            )
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                r = res["rates_per_1m_usd"]
                print(
                    f"Saved pricing for '{res['model']}': "
                    f"in=${r['input']:.3f} cache_r=${r['cache_read']:.3f} "
                    f"cache_w=${r['cache_creation']:.3f} out=${r['output']:.3f} / 1M "
                    f"({res['pricing_file']})"
                )
            return 0

        if cmd == "reset":
            res = reset_model_pricing(args.model, reset_all=args.reset_all)
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                if res.get("reset_all"):
                    print(f"Cleared {len(res['removed'])} custom pricing override(s) in {res['pricing_file']}.")
                elif res.get("existed"):
                    print(f"Removed custom pricing override for '{res['model']}'.")
                else:
                    print(f"No custom pricing override found for '{res['model']}'.")
            return 0
    except ValueError as err:
        print(f"clhub pricing error: {err}", file=sys.stderr)
        return 2

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
