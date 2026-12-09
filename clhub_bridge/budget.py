"""Local budget guardrails & automatic free-tier downgrade (`clhub budget`).

Prevents runaway multi-agent worktrees or background tasks from burning through
paid API balances by enforcing optional rolling-24h and per-task USD caps inside
`clhub bridge`:
- `downgrade` (default): transparently re-route over-budget paid requests to a
  zero-cost provider (`agy`, `ollama`), failing closed (HTTP 402) if none is
  available.
- `block`: immediately fail closed with HTTP 402 (`budget_exceeded`).
- `warn`: allow the request and emit a warning log / header.

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from .ledger import ZERO_COST_PROVIDERS, UsageLedger, get_ledger

DEFAULT_BUDGET_FILE = os.path.expanduser("~/.config/clhub/budgets.json")
VALID_ACTIONS = ("downgrade", "block", "warn")
DEFAULT_DOWNGRADE_PROVIDERS: Tuple[str, ...] = ("agy", "ollama")
DEFAULT_WARN_PCT = 80.0


def budget_config_path(config_path: Optional[str] = None) -> str:
    return os.path.abspath(
        os.path.expanduser(config_path or os.environ.get("CLHUB_BUDGET_FILE") or DEFAULT_BUDGET_FILE)
    )


def default_budget_config() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "daily_usd": None,
        "default_task_usd": None,
        "default_worktree_usd": None,
        "warn_pct": DEFAULT_WARN_PCT,
        "action": "downgrade",
        "downgrade_providers": list(DEFAULT_DOWNGRADE_PROVIDERS),
        "tasks": {},
        "worktrees": {},
        "providers": {},
    }


def _clean_scoped_rules(raw_map: Any, *, lowercase_keys: bool = False) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(raw_map, dict):
        return out
    for key, entry in raw_map.items():
        if not isinstance(entry, dict) or entry.get("limit_usd") is None:
            continue
        k_str = str(key).strip()
        if lowercase_keys:
            k_str = k_str.lower()
        if not k_str:
            continue
        r_act = str(entry.get("action") or "").strip().lower()
        obj: Dict[str, Any] = {"limit_usd": max(0.0, float(entry["limit_usd"]))}
        if r_act in VALID_ACTIONS:
            obj["action"] = r_act
        out[k_str] = obj
    return out


def load_budget_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = budget_config_path(config_path)
    cfg = default_budget_config()
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return cfg
    except Exception:
        return cfg

    if raw.get("daily_usd") is not None:
        cfg["daily_usd"] = max(0.0, float(raw["daily_usd"]))
    if raw.get("default_task_usd") is not None:
        cfg["default_task_usd"] = max(0.0, float(raw["default_task_usd"]))
    if raw.get("default_worktree_usd") is not None:
        cfg["default_worktree_usd"] = max(0.0, float(raw["default_worktree_usd"]))
    if raw.get("warn_pct") is not None:
        try:
            wp = float(raw["warn_pct"])
            if 0.0 <= wp <= 100.0:
                cfg["warn_pct"] = round(wp, 2)
        except (TypeError, ValueError):
            pass
    act = str(raw.get("action") or "downgrade").strip().lower()
    if act in VALID_ACTIONS:
        cfg["action"] = act
    dp = raw.get("downgrade_providers")
    if isinstance(dp, list) and dp:
        cleaned = [str(p).strip().lower() for p in dp if str(p).strip()]
        if cleaned:
            cfg["downgrade_providers"] = cleaned
    cfg["tasks"] = _clean_scoped_rules(raw.get("tasks"))
    cfg["worktrees"] = _clean_scoped_rules(raw.get("worktrees"))
    cfg["providers"] = _clean_scoped_rules(raw.get("providers"), lowercase_keys=True)
    return cfg


def save_budget_config(cfg: Dict[str, Any], config_path: Optional[str] = None) -> str:
    path = budget_config_path(config_path)
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.exists(path):
        try:
            shutil.copy2(path, path + ".bak")
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(prefix=".budgets-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path


def has_active_limits(cfg: Dict[str, Any]) -> bool:
    return (
        cfg.get("daily_usd") is not None
        or cfg.get("default_task_usd") is not None
        or cfg.get("default_worktree_usd") is not None
        or bool(cfg.get("tasks"))
        or bool(cfg.get("worktrees"))
        or bool(cfg.get("providers"))
    )


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    exceeded: bool
    action: str
    scope: str
    spent_usd: float
    limit_usd: Optional[float]
    downgrade_providers: Tuple[str, ...]
    reason: str
    warning: bool = False
    pct_used: Optional[float] = None


def evaluate_budget(
    provider_id: str,
    task_id: Optional[str] = None,
    *,
    worktree: Optional[str] = None,
    ledger: Optional[UsageLedger] = None,
    config_path: Optional[str] = None,
) -> BudgetDecision:
    """Evaluate whether a request to `provider_id` under `task_id` / `worktree` exceeds budgets.

    Precedence: per-task (lifetime) -> per-worktree (lifetime) -> per-provider (rolling 24h) -> global daily (rolling 24h).
    Zero-cost providers (`agy`, `ollama`, `codex`) are never restricted by USD budgets.
    """
    pid = (provider_id or "").strip().lower()
    if pid in ZERO_COST_PROVIDERS:
        return BudgetDecision(
            allowed=True,
            exceeded=False,
            action="allow",
            scope="",
            spent_usd=0.0,
            limit_usd=None,
            downgrade_providers=(),
            reason="zero-cost provider",
        )

    cfg = load_budget_config(config_path)
    if not has_active_limits(cfg):
        return BudgetDecision(
            allowed=True,
            exceeded=False,
            action="allow",
            scope="",
            spent_usd=0.0,
            limit_usd=None,
            downgrade_providers=(),
            reason="no active budget limits",
        )

    lg = ledger or get_ledger()
    eff_task = (task_id or "").strip() or "unscoped"
    eff_wt = (worktree or "").strip()
    global_action = cfg.get("action") or "downgrade"
    warn_pct = float(cfg.get("warn_pct", DEFAULT_WARN_PCT) or 0.0)
    dp = tuple(cfg.get("downgrade_providers") or DEFAULT_DOWNGRADE_PROVIDERS)

    soft_warn_hit: Optional[BudgetDecision] = None
    first_active_limit: Optional[float] = None

    def _check_scope(
        scope: str,
        label: str,
        spent: float,
        limit: float,
        action: str,
    ) -> Optional[BudgetDecision]:
        nonlocal soft_warn_hit, first_active_limit
        if first_active_limit is None:
            first_active_limit = limit
        pct = round((spent / limit) * 100.0, 1) if limit > 0 else 100.0
        if spent >= limit:
            reason = f"{label} spend ${spent:.4f} reached limit ${limit:.4f} USD (action={action})"
            return BudgetDecision(
                allowed=(action == "warn"),
                exceeded=True,
                action=action,
                scope=scope,
                spent_usd=spent,
                limit_usd=limit,
                downgrade_providers=dp,
                reason=reason,
                warning=True,
                pct_used=pct,
            )
        if soft_warn_hit is None and warn_pct > 0 and pct >= warn_pct:
            soft_warn_hit = BudgetDecision(
                allowed=True,
                exceeded=False,
                action="allow",
                scope=scope,
                spent_usd=spent,
                limit_usd=limit,
                downgrade_providers=dp,
                reason=(
                    f"{label} spend ${spent:.4f} reached {pct:.1f}% of "
                    f"${limit:.4f} USD limit (soft warn at {warn_pct:.0f}%)"
                ),
                warning=True,
                pct_used=pct,
            )
        return None

    # 1. Per-task budget (explicit task rule or default_task_usd for scoped tasks)
    task_rule = (cfg.get("tasks") or {}).get(eff_task)
    task_limit: Optional[float] = None
    task_action = global_action
    if isinstance(task_rule, dict) and task_rule.get("limit_usd") is not None:
        task_limit = float(task_rule["limit_usd"])
        if task_rule.get("action") in VALID_ACTIONS:
            task_action = str(task_rule["action"])
    elif eff_task != "unscoped" and cfg.get("default_task_usd") is not None:
        task_limit = float(cfg["default_task_usd"])
    if task_limit is not None:
        task_spent = float(lg.summary(since_seconds=None, task_id=eff_task)["totals"]["cost_usd"])
        hit = _check_scope("task", f"Task '{eff_task}'", task_spent, task_limit, task_action)
        if hit is not None:
            return hit

    # 2. Per-worktree budget (explicit worktree rule or default_worktree_usd)
    if eff_wt:
        wt_rule = (cfg.get("worktrees") or {}).get(eff_wt)
        wt_limit: Optional[float] = None
        wt_action = global_action
        if isinstance(wt_rule, dict) and wt_rule.get("limit_usd") is not None:
            wt_limit = float(wt_rule["limit_usd"])
            if wt_rule.get("action") in VALID_ACTIONS:
                wt_action = str(wt_rule["action"])
        elif cfg.get("default_worktree_usd") is not None:
            wt_limit = float(cfg["default_worktree_usd"])
        if wt_limit is not None:
            wt_spent = float(lg.summary(since_seconds=None, worktree=eff_wt)["totals"]["cost_usd"])
            hit = _check_scope("worktree", f"Worktree '{eff_wt}'", wt_spent, wt_limit, wt_action)
            if hit is not None:
                return hit

    # 3. Per-provider rolling 24h budget
    prov_rule = (cfg.get("providers") or {}).get(pid)
    if isinstance(prov_rule, dict) and prov_rule.get("limit_usd") is not None:
        prov_limit = float(prov_rule["limit_usd"])
        prov_action = str(prov_rule["action"]) if prov_rule.get("action") in VALID_ACTIONS else global_action
        prov_spent = float(lg.summary(since_seconds=86400.0, provider=pid)["totals"]["cost_usd"])
        hit = _check_scope("provider", f"Provider '{pid}' (24h)", prov_spent, prov_limit, prov_action)
        if hit is not None:
            return hit

    # 4. Rolling 24h global daily budget
    if cfg.get("daily_usd") is not None:
        daily_limit = float(cfg["daily_usd"])
        daily_spent = float(lg.summary(since_seconds=86400.0)["totals"]["cost_usd"])
        hit = _check_scope("daily", "Rolling 24h", daily_spent, daily_limit, global_action)
        if hit is not None:
            return hit

    if soft_warn_hit is not None:
        return soft_warn_hit

    return BudgetDecision(
        allowed=True,
        exceeded=False,
        action="allow",
        scope="",
        spent_usd=0.0,
        limit_usd=first_active_limit,
        downgrade_providers=dp,
        reason="within budget",
    )


def collect_budget_status(
    *,
    ledger: Optional[UsageLedger] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = load_budget_config(config_path)
    lg = ledger or get_ledger()
    warn_pct = float(cfg.get("warn_pct", DEFAULT_WARN_PCT) or 0.0)
    daily_spent = float(lg.summary(since_seconds=86400.0)["totals"]["cost_usd"])
    daily_limit = cfg.get("daily_usd")
    daily_pct = round((daily_spent / daily_limit) * 100.0, 1) if (daily_limit and daily_limit > 0) else None
    daily_exceeded = daily_limit is not None and daily_spent >= float(daily_limit)
    daily_warning = (not daily_exceeded) and warn_pct > 0 and (daily_pct is not None and daily_pct >= warn_pct)

    task_statuses: List[Dict[str, Any]] = []
    for tid, rule in sorted((cfg.get("tasks") or {}).items()):
        t_spent = float(lg.summary(since_seconds=None, task_id=tid)["totals"]["cost_usd"])
        t_lim = float(rule["limit_usd"])
        t_pct = round((t_spent / t_lim) * 100.0, 1) if t_lim > 0 else 100.0
        t_exceeded = t_spent >= t_lim
        t_warning = (not t_exceeded) and warn_pct > 0 and t_pct >= warn_pct
        task_statuses.append({
            "task_id": tid,
            "spent_usd": round(t_spent, 6),
            "limit_usd": round(t_lim, 6),
            "pct_used": t_pct,
            "exceeded": t_exceeded,
            "warning": t_warning,
            "action": rule.get("action") or cfg.get("action") or "downgrade",
        })

    worktree_statuses: List[Dict[str, Any]] = []
    for wt, rule in sorted((cfg.get("worktrees") or {}).items()):
        w_spent = float(lg.summary(since_seconds=None, worktree=wt)["totals"]["cost_usd"])
        w_lim = float(rule["limit_usd"])
        w_pct = round((w_spent / w_lim) * 100.0, 1) if w_lim > 0 else 100.0
        w_exceeded = w_spent >= w_lim
        w_warning = (not w_exceeded) and warn_pct > 0 and w_pct >= warn_pct
        worktree_statuses.append({
            "worktree": wt,
            "spent_usd": round(w_spent, 6),
            "limit_usd": round(w_lim, 6),
            "pct_used": w_pct,
            "exceeded": w_exceeded,
            "warning": w_warning,
            "action": rule.get("action") or cfg.get("action") or "downgrade",
        })

    provider_statuses: List[Dict[str, Any]] = []
    for pid, rule in sorted((cfg.get("providers") or {}).items()):
        p_spent = float(lg.summary(since_seconds=86400.0, provider=pid)["totals"]["cost_usd"])
        p_lim = float(rule["limit_usd"])
        p_pct = round((p_spent / p_lim) * 100.0, 1) if p_lim > 0 else 100.0
        p_exceeded = p_spent >= p_lim
        p_warning = (not p_exceeded) and warn_pct > 0 and p_pct >= warn_pct
        provider_statuses.append({
            "provider": pid,
            "spent_usd": round(p_spent, 6),
            "limit_usd": round(p_lim, 6),
            "pct_used": p_pct,
            "exceeded": p_exceeded,
            "warning": p_warning,
            "action": rule.get("action") or cfg.get("action") or "downgrade",
        })

    return {
        "config_path": budget_config_path(config_path),
        "active": has_active_limits(cfg),
        "action": cfg.get("action") or "downgrade",
        "warn_pct": warn_pct,
        "downgrade_providers": cfg.get("downgrade_providers") or list(DEFAULT_DOWNGRADE_PROVIDERS),
        "daily_usd": daily_limit,
        "daily_spent_24h_usd": round(daily_spent, 6),
        "daily_pct_used": daily_pct,
        "daily_exceeded": daily_exceeded,
        "daily_warning": daily_warning,
        "default_task_usd": cfg.get("default_task_usd"),
        "default_worktree_usd": cfg.get("default_worktree_usd"),
        "tasks": task_statuses,
        "worktrees": worktree_statuses,
        "providers": provider_statuses,
    }


def format_budget_status(st: Dict[str, Any]) -> str:
    lines = ["=== CLHUB BUDGET GUARDRAILS ==="]
    lines.append(f"Config File     : {st['config_path']}")
    lines.append(f"Enforcement     : {'ACTIVE' if st['active'] else 'DISABLED (no limits configured)'}")
    warn_pct = float(st.get("warn_pct", DEFAULT_WARN_PCT) or 0.0)
    warn_txt = f"soft_warn={warn_pct:.0f}%" if warn_pct > 0 else "soft_warn=off"
    lines.append(f"Default Action  : {st['action']} (downgrade_to={','.join(st['downgrade_providers'])}, {warn_txt})")
    if st["daily_usd"] is not None:
        pct = f"{st['daily_pct_used']:.1f}%" if st["daily_pct_used"] is not None else "-"
        flag = " [EXCEEDED]" if st["daily_exceeded"] else (" [WARN]" if st.get("daily_warning") else "")
        lines.append(
            f"Daily Cap (24h) : ${st['daily_spent_24h_usd']:.4f} / ${float(st['daily_usd']):.4f} USD ({pct}){flag}"
        )
    else:
        lines.append(f"Daily Cap (24h) : unlimited (current 24h spend=${st['daily_spent_24h_usd']:.4f} USD)")

    if st["default_task_usd"] is not None:
        lines.append(f"Default Task Cap: ${float(st['default_task_usd']):.4f} USD")
    else:
        lines.append("Default Task Cap: unlimited")

    if st.get("default_worktree_usd") is not None:
        lines.append(f"Default WT Cap  : ${float(st['default_worktree_usd']):.4f} USD")
    else:
        lines.append("Default WT Cap  : unlimited")

    def _append_table(heading: str, col_name: str, rows: List[Dict[str, Any]], key_field: str) -> None:
        if not rows:
            return
        lines.append("")
        lines.append(heading)
        lines.append(f"{col_name:<22} {'SPENT':>10} {'LIMIT':>10} {'USED':>8} {'ACTION':<10} {'STATE'}")
        lines.append("-" * 74)
        for item in rows:
            state = "EXCEEDED" if item["exceeded"] else ("WARN" if item.get("warning") else "OK")
            lines.append(
                f"{str(item[key_field])[:21]:<22} ${item['spent_usd']:>9.4f} ${item['limit_usd']:>9.4f} "
                f"{item['pct_used']:>7.1f}% {item['action']:<10} {state}"
            )

    _append_table("Per-Task Overrides:", "TASK", st.get("tasks") or [], "task_id")
    _append_table("Per-Worktree Overrides:", "WORKTREE", st.get("worktrees") or [], "worktree")
    _append_table("Per-Provider Caps (24h):", "PROVIDER", st.get("providers") or [], "provider")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub budget",
        description="Configure and inspect local USD budget caps and automatic free-tier downgrade.",
    )
    sub = parser.add_subparsers(dest="command")

    p_st = sub.add_parser("status", help="Show active budget caps and live spend (default)")
    p_st.add_argument("--json", action="store_true")

    p_set = sub.add_parser("set", help="Set daily, task, worktree, or per-provider USD budget caps")
    p_set.add_argument("--daily", type=float, help="Rolling 24h global USD limit")
    p_set.add_argument("--default-task", type=float, dest="default_task", help="Default USD limit per scoped task")
    p_set.add_argument("--default-worktree", type=float, dest="default_worktree", help="Default USD limit per scoped worktree")
    p_set.add_argument("--task", dest="task_id", help="Specific task ID to set a cap for")
    p_set.add_argument("--worktree", dest="worktree", help="Specific worktree name to set a cap for")
    p_set.add_argument("--provider", dest="provider_id", help="Specific paid provider ID to set a 24h cap for")
    p_set.add_argument("--limit", type=float, dest="scoped_limit", help="USD limit for --task, --worktree, or --provider")
    p_set.add_argument("--action", choices=VALID_ACTIONS, help="Action when exceeded: downgrade, block, or warn")
    p_set.add_argument("--warn-pct", type=float, dest="warn_pct", help="Soft warning threshold percent (0-100, default 80; 0 disables)")
    p_set.add_argument("--downgrade", help="Comma-separated zero-cost fallback providers (e.g. agy,ollama)")
    p_set.add_argument("--json", action="store_true")

    p_clr = sub.add_parser("clear", help="Remove one or all budget caps")
    p_clr.add_argument("--daily", action="store_true")
    p_clr.add_argument("--default-task", action="store_true", dest="default_task")
    p_clr.add_argument("--default-worktree", action="store_true", dest="default_worktree")
    p_clr.add_argument("--task", dest="task_id")
    p_clr.add_argument("--worktree", dest="worktree")
    p_clr.add_argument("--provider", dest="provider_id")
    p_clr.add_argument("--all", action="store_true", dest="clear_all")
    p_clr.add_argument("--json", action="store_true")

    p_chk = sub.add_parser("check", help="Dry-run budget evaluation for a provider and optional task/worktree")
    p_chk.add_argument("provider", help="Provider ID (e.g. deepseek, qwen, agy)")
    p_chk.add_argument("--task", dest="task_id", help="Optional task ID")
    p_chk.add_argument("--worktree", dest="worktree", help="Optional worktree name")
    p_chk.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(argv) if argv is not None else sys.argv[1:]
    known = {"status", "set", "clear", "check", "-h", "--help"}
    if not args_list or (args_list[0] not in known):
        args_list = ["status"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)
    cmd = args.command or "status"

    if cmd == "status":
        st = collect_budget_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_budget_status(st))
        return 0

    if cmd == "set":
        cfg = load_budget_config()
        changed = False
        scoped_targets = sum(1 for x in (args.task_id, args.worktree, args.provider_id) if x)
        if scoped_targets > 1:
            print("clhub budget error: specify at most one of --task, --worktree, or --provider per set command", file=sys.stderr)
            return 2
        if args.daily is not None:
            if args.daily < 0:
                print("clhub budget error: --daily must be >= 0", file=sys.stderr)
                return 2
            cfg["daily_usd"] = round(float(args.daily), 6)
            changed = True
        if args.default_task is not None:
            if args.default_task < 0:
                print("clhub budget error: --default-task must be >= 0", file=sys.stderr)
                return 2
            cfg["default_task_usd"] = round(float(args.default_task), 6)
            changed = True
        if args.default_worktree is not None:
            if args.default_worktree < 0:
                print("clhub budget error: --default-worktree must be >= 0", file=sys.stderr)
                return 2
            cfg["default_worktree_usd"] = round(float(args.default_worktree), 6)
            changed = True
        if args.warn_pct is not None:
            if args.warn_pct < 0 or args.warn_pct > 100:
                print("clhub budget error: --warn-pct must be between 0 and 100", file=sys.stderr)
                return 2
            cfg["warn_pct"] = round(float(args.warn_pct), 2)
            changed = True
        if args.task_id:
            if args.scoped_limit is None or args.scoped_limit < 0:
                print("clhub budget error: --task requires --limit <usd> (>= 0)", file=sys.stderr)
                return 2
            entry: Dict[str, Any] = {"limit_usd": round(float(args.scoped_limit), 6)}
            if args.action:
                entry["action"] = args.action
            cfg.setdefault("tasks", {})[args.task_id.strip()] = entry
            changed = True
        elif args.worktree:
            if args.scoped_limit is None or args.scoped_limit < 0:
                print("clhub budget error: --worktree requires --limit <usd> (>= 0)", file=sys.stderr)
                return 2
            entry = {"limit_usd": round(float(args.scoped_limit), 6)}
            if args.action:
                entry["action"] = args.action
            cfg.setdefault("worktrees", {})[args.worktree.strip()] = entry
            changed = True
        elif args.provider_id:
            if args.scoped_limit is None or args.scoped_limit < 0:
                print("clhub budget error: --provider requires --limit <usd> (>= 0)", file=sys.stderr)
                return 2
            entry = {"limit_usd": round(float(args.scoped_limit), 6)}
            if args.action:
                entry["action"] = args.action
            cfg.setdefault("providers", {})[args.provider_id.strip().lower()] = entry
            changed = True
        elif args.action:
            cfg["action"] = args.action
            changed = True
        if args.downgrade:
            provs = [p.strip().lower() for p in args.downgrade.split(",") if p.strip()]
            if provs:
                cfg["downgrade_providers"] = provs
                changed = True
        if not changed:
            print("clhub budget set: specify at least one of --daily, --default-task, --default-worktree, --task/--worktree/--provider with --limit, --action, --warn-pct, or --downgrade", file=sys.stderr)
            return 2
        save_budget_config(cfg)
        st = collect_budget_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_budget_status(st))
        return 0

    if cmd == "clear":
        cfg = load_budget_config()
        if args.clear_all:
            cfg = default_budget_config()
        else:
            if args.daily:
                cfg["daily_usd"] = None
            if args.default_task:
                cfg["default_task_usd"] = None
            if args.default_worktree:
                cfg["default_worktree_usd"] = None
            if args.task_id:
                (cfg.get("tasks") or {}).pop(args.task_id.strip(), None)
            if args.worktree:
                (cfg.get("worktrees") or {}).pop(args.worktree.strip(), None)
            if args.provider_id:
                (cfg.get("providers") or {}).pop(args.provider_id.strip().lower(), None)
        save_budget_config(cfg)
        st = collect_budget_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_budget_status(st))
        return 0

    if cmd == "check":
        dec = evaluate_budget(args.provider, args.task_id, worktree=args.worktree)
        payload = {
            "provider": args.provider,
            "task_id": args.task_id or "unscoped",
            "worktree": args.worktree or "",
            "allowed": dec.allowed,
            "exceeded": dec.exceeded,
            "warning": dec.warning,
            "pct_used": dec.pct_used,
            "action": dec.action,
            "scope": dec.scope,
            "spent_usd": round(dec.spent_usd, 6),
            "limit_usd": round(dec.limit_usd, 6) if dec.limit_usd is not None else None,
            "downgrade_providers": list(dec.downgrade_providers),
            "reason": dec.reason,
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            verdict = "WARN" if (dec.allowed and dec.warning) else ("ALLOW" if dec.allowed else dec.action.upper())
            wt_part = f" worktree={payload['worktree']}" if payload["worktree"] else ""
            print(f"[{verdict}] provider={args.provider} task={payload['task_id']}{wt_part} -> {dec.reason}")
        return 0 if dec.allowed else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
