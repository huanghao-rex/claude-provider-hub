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


def budget_config_path(config_path: Optional[str] = None) -> str:
    return os.path.abspath(
        os.path.expanduser(config_path or os.environ.get("CLHUB_BUDGET_FILE") or DEFAULT_BUDGET_FILE)
    )


def default_budget_config() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "daily_usd": None,
        "default_task_usd": None,
        "action": "downgrade",
        "downgrade_providers": list(DEFAULT_DOWNGRADE_PROVIDERS),
        "tasks": {},
    }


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
    act = str(raw.get("action") or "downgrade").strip().lower()
    if act in VALID_ACTIONS:
        cfg["action"] = act
    dp = raw.get("downgrade_providers")
    if isinstance(dp, list) and dp:
        cleaned = [str(p).strip().lower() for p in dp if str(p).strip()]
        if cleaned:
            cfg["downgrade_providers"] = cleaned
    tasks = raw.get("tasks")
    if isinstance(tasks, dict):
        clean_tasks: Dict[str, Dict[str, Any]] = {}
        for tid, entry in tasks.items():
            if not isinstance(entry, dict) or entry.get("limit_usd") is None:
                continue
            t_act = str(entry.get("action") or "").strip().lower()
            t_obj: Dict[str, Any] = {"limit_usd": max(0.0, float(entry["limit_usd"]))}
            if t_act in VALID_ACTIONS:
                t_obj["action"] = t_act
            clean_tasks[str(tid).strip()] = t_obj
        cfg["tasks"] = clean_tasks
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
        or bool(cfg.get("tasks"))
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


def evaluate_budget(
    provider_id: str,
    task_id: Optional[str] = None,
    *,
    ledger: Optional[UsageLedger] = None,
    config_path: Optional[str] = None,
) -> BudgetDecision:
    """Evaluate whether a request to `provider_id` under `task_id` exceeds configured budgets.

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
    global_action = cfg.get("action") or "downgrade"
    dp = tuple(cfg.get("downgrade_providers") or DEFAULT_DOWNGRADE_PROVIDERS)

    # 1. Check per-task budget first (explicit task rule or default_task_usd for scoped tasks)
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
        if task_spent >= task_limit:
            reason = (
                f"Task '{eff_task}' spend ${task_spent:.4f} reached limit ${task_limit:.4f} USD "
                f"(action={task_action})"
            )
            return BudgetDecision(
                allowed=(task_action == "warn"),
                exceeded=True,
                action=task_action,
                scope="task",
                spent_usd=task_spent,
                limit_usd=task_limit,
                downgrade_providers=dp,
                reason=reason,
            )

    # 2. Check rolling 24h global daily budget
    if cfg.get("daily_usd") is not None:
        daily_limit = float(cfg["daily_usd"])
        daily_spent = float(lg.summary(since_seconds=86400.0)["totals"]["cost_usd"])
        if daily_spent >= daily_limit:
            reason = (
                f"Rolling 24h spend ${daily_spent:.4f} reached daily limit ${daily_limit:.4f} USD "
                f"(action={global_action})"
            )
            return BudgetDecision(
                allowed=(global_action == "warn"),
                exceeded=True,
                action=global_action,
                scope="daily",
                spent_usd=daily_spent,
                limit_usd=daily_limit,
                downgrade_providers=dp,
                reason=reason,
            )

    return BudgetDecision(
        allowed=True,
        exceeded=False,
        action="allow",
        scope="",
        spent_usd=0.0,
        limit_usd=task_limit if task_limit is not None else cfg.get("daily_usd"),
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
    daily_spent = float(lg.summary(since_seconds=86400.0)["totals"]["cost_usd"])
    daily_limit = cfg.get("daily_usd")
    daily_pct = round((daily_spent / daily_limit) * 100.0, 1) if (daily_limit and daily_limit > 0) else None

    task_statuses: List[Dict[str, Any]] = []
    for tid, rule in sorted((cfg.get("tasks") or {}).items()):
        t_spent = float(lg.summary(since_seconds=None, task_id=tid)["totals"]["cost_usd"])
        t_lim = float(rule["limit_usd"])
        task_statuses.append({
            "task_id": tid,
            "spent_usd": round(t_spent, 6),
            "limit_usd": round(t_lim, 6),
            "pct_used": round((t_spent / t_lim) * 100.0, 1) if t_lim > 0 else 100.0,
            "exceeded": t_spent >= t_lim,
            "action": rule.get("action") or cfg.get("action") or "downgrade",
        })

    return {
        "config_path": budget_config_path(config_path),
        "active": has_active_limits(cfg),
        "action": cfg.get("action") or "downgrade",
        "downgrade_providers": cfg.get("downgrade_providers") or list(DEFAULT_DOWNGRADE_PROVIDERS),
        "daily_usd": daily_limit,
        "daily_spent_24h_usd": round(daily_spent, 6),
        "daily_pct_used": daily_pct,
        "daily_exceeded": (daily_limit is not None and daily_spent >= float(daily_limit)),
        "default_task_usd": cfg.get("default_task_usd"),
        "tasks": task_statuses,
    }


def format_budget_status(st: Dict[str, Any]) -> str:
    lines = ["=== CLHUB BUDGET GUARDRAILS ==="]
    lines.append(f"Config File     : {st['config_path']}")
    lines.append(f"Enforcement     : {'ACTIVE' if st['active'] else 'DISABLED (no limits configured)'}")
    lines.append(f"Default Action  : {st['action']} (downgrade_to={','.join(st['downgrade_providers'])})")
    if st["daily_usd"] is not None:
        pct = f"{st['daily_pct_used']:.1f}%" if st["daily_pct_used"] is not None else "-"
        flag = " [EXCEEDED]" if st["daily_exceeded"] else ""
        lines.append(
            f"Daily Cap (24h) : ${st['daily_spent_24h_usd']:.4f} / ${float(st['daily_usd']):.4f} USD ({pct}){flag}"
        )
    else:
        lines.append(f"Daily Cap (24h) : unlimited (current 24h spend=${st['daily_spent_24h_usd']:.4f} USD)")

    if st["default_task_usd"] is not None:
        lines.append(f"Default Task Cap: ${float(st['default_task_usd']):.4f} USD")
    else:
        lines.append("Default Task Cap: unlimited")

    if st["tasks"]:
        lines.append("")
        lines.append("Per-Task Overrides:")
        lines.append(f"{'TASK':<22} {'SPENT':>10} {'LIMIT':>10} {'USED':>8} {'ACTION':<10} {'STATE'}")
        lines.append("-" * 74)
        for t in st["tasks"]:
            state = "EXCEEDED" if t["exceeded"] else "OK"
            lines.append(
                f"{t['task_id'][:21]:<22} ${t['spent_usd']:>9.4f} ${t['limit_usd']:>9.4f} "
                f"{t['pct_used']:>7.1f}% {t['action']:<10} {state}"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub budget",
        description="Configure and inspect local USD budget caps and automatic free-tier downgrade.",
    )
    sub = parser.add_subparsers(dest="command")

    p_st = sub.add_parser("status", help="Show active budget caps and live spend (default)")
    p_st.add_argument("--json", action="store_true")

    p_set = sub.add_parser("set", help="Set daily, default-task, or per-task USD budget caps")
    p_set.add_argument("--daily", type=float, help="Rolling 24h global USD limit")
    p_set.add_argument("--default-task", type=float, dest="default_task", help="Default USD limit per scoped task")
    p_set.add_argument("--task", dest="task_id", help="Specific task ID to set a cap for")
    p_set.add_argument("--limit", type=float, dest="task_limit", help="USD limit for --task")
    p_set.add_argument("--action", choices=VALID_ACTIONS, help="Action when exceeded: downgrade, block, or warn")
    p_set.add_argument("--downgrade", help="Comma-separated zero-cost fallback providers (e.g. agy,ollama)")
    p_set.add_argument("--json", action="store_true")

    p_clr = sub.add_parser("clear", help="Remove one or all budget caps")
    p_clr.add_argument("--daily", action="store_true")
    p_clr.add_argument("--default-task", action="store_true", dest="default_task")
    p_clr.add_argument("--task", dest="task_id")
    p_clr.add_argument("--all", action="store_true", dest="clear_all")
    p_clr.add_argument("--json", action="store_true")

    p_chk = sub.add_parser("check", help="Dry-run budget evaluation for a provider and optional task")
    p_chk.add_argument("provider", help="Provider ID (e.g. deepseek, qwen, agy)")
    p_chk.add_argument("--task", dest="task_id", help="Optional task ID")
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
        if args.task_id:
            if args.task_limit is None or args.task_limit < 0:
                print("clhub budget error: --task requires --limit <usd> (>= 0)", file=sys.stderr)
                return 2
            entry: Dict[str, Any] = {"limit_usd": round(float(args.task_limit), 6)}
            if args.action:
                entry["action"] = args.action
            cfg.setdefault("tasks", {})[args.task_id.strip()] = entry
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
            print("clhub budget set: specify at least one of --daily, --default-task, --task/--limit, --action, or --downgrade", file=sys.stderr)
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
            if args.task_id:
                (cfg.get("tasks") or {}).pop(args.task_id.strip(), None)
        save_budget_config(cfg)
        st = collect_budget_status()
        if args.json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(format_budget_status(st))
        return 0

    if cmd == "check":
        dec = evaluate_budget(args.provider, args.task_id)
        payload = {
            "provider": args.provider,
            "task_id": args.task_id or "unscoped",
            "allowed": dec.allowed,
            "exceeded": dec.exceeded,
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
            verdict = "ALLOW" if dec.allowed else dec.action.upper()
            print(f"[{verdict}] provider={args.provider} task={payload['task_id']} -> {dec.reason}")
        return 0 if dec.allowed else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
