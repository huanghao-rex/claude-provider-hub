#!/usr/bin/env bash
# clhub-statusline.sh — Unified statusLine for clhub profiles.
# Renders caveman token-saving badge (when active) + active AGY account status + current project name.

INPUT=""
if [ ! -t 0 ]; then
  INPUT=$(cat 2>/dev/null || true)
fi

CAVEMAN_PART=""
CAVEMAN_SCRIPT="$HOME/.claude/hooks/caveman-statusline.sh"
if [ -f "$CAVEMAN_SCRIPT" ]; then
  CAVEMAN_PART=$(printf '%s' "$INPUT" | bash "$CAVEMAN_SCRIPT" 2>/dev/null || true)
fi

STATUS_INFO=$(printf '%s' "$INPUT" | python3 -c '
import json, os, sys, time

raw = sys.stdin.read().strip()
data = {}
if raw:
    try:
        data = json.loads(raw)
    except Exception:
        data = {}

ws = data.get("workspace") or {}
path = ws.get("project_dir") or ws.get("current_dir") or data.get("cwd") or os.getcwd()
path = os.path.normpath(path)
project_name = os.path.basename(path) or path

cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR", "")
agy_badge = ""
if os.path.basename(os.path.normpath(cfg_dir)) == ".claude-agy":
    home = os.path.expanduser("~")
    acc_dir = os.environ.get("CLHUB_AGY_ACCOUNTS_DIR", os.path.join(home, ".clhub-agy-accounts"))
    quota_path = os.environ.get("CLHUB_AGY_STATE_FILE", os.path.join(cfg_dir, "quota.json"))

    accounts = ["default"]
    if os.path.isdir(acc_dir):
        for name in sorted(os.listdir(acc_dir)):
            if name.startswith("."):
                continue
            cli_dir = os.path.join(acc_dir, name, ".gemini", "antigravity-cli")
            if os.path.isdir(cli_dir):
                accounts.append(name)

    pref_path = os.environ.get("CLHUB_AGY_PREFERRED_FILE", os.path.join(cfg_dir, "preferred_account"))
    try:
        preferred = open(pref_path, encoding="utf-8").read().strip()
    except Exception:
        preferred = ""
    if preferred and preferred in accounts:
        accounts = [preferred] + [a for a in accounts if a != preferred]

    try:
        qdoc = json.load(open(quota_path, encoding="utf-8"))
    except Exception:
        qdoc = {}

    model_id = ""
    m = data.get("model")
    if isinstance(m, dict):
        model_id = m.get("id") or m.get("display_name") or ""
    elif isinstance(m, str):
        model_id = m

    now = time.time()

    def acct_cooldown(aid):
        acc_q = (qdoc.get("accounts") or {}).get(aid)
        if acc_q is None and aid == "default":
            acc_q = qdoc.get("models") or {}
        if not isinstance(acc_q, dict):
            return 0
        if model_id and model_id in acc_q and isinstance(acc_q[model_id], dict):
            rem = acc_q[model_id].get("reset_at", 0) - now
            return max(0, int(rem + 0.999))
        active = [int(v.get("reset_at", 0) - now + 0.999)
                  for v in acc_q.values()
                  if isinstance(v, dict) and v.get("reset_at", 0) > now]
        return min(active) if active else 0

    def fmt_rem(sec):
        if sec >= 3600:
            return f"{sec // 3600}h{(sec % 3600) // 60}m"
        if sec >= 60:
            return f"{sec // 60}m"
        return f"{sec}s"

    active_acct = None
    for aid in accounts:
        if acct_cooldown(aid) == 0:
            active_acct = aid
            break

    primary_id = accounts[0]
    prim_cd = acct_cooldown(primary_id)
    if active_acct == primary_id:
        agy_badge = f"\033[32m[AGY:{active_acct}]\033[0m"
    elif active_acct:
        agy_badge = f"\033[33m[AGY:{active_acct} ({primary_id}冷却 {fmt_rem(prim_cd)})]\033[0m"
    else:
        agy_badge = f"\033[31m[AGY:全部冷却 ({fmt_rem(prim_cd)})]\033[0m"

print(f"{agy_badge}\t\033[36m[{project_name}]\033[0m")
' 2>/dev/null || printf '\t[%s]' "$(basename "$PWD")")

AGY_PART="${STATUS_INFO%%$'\t'*}"
PROJ_PART="${STATUS_INFO#*$'\t'}"

OUT=""
for part in "$CAVEMAN_PART" "$AGY_PART" "$PROJ_PART"; do
  if [ -n "$part" ]; then
    if [ -n "$OUT" ]; then
      OUT="$OUT  $part"
    else
      OUT="$part"
    fi
  fi
done

printf '%s' "$OUT"
exit 0
