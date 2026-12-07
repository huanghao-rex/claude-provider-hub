#!/usr/bin/env bash
# clhub-statusline.sh — Unified statusLine for clhub profiles.
# Renders caveman token-saving badge (when active) + active AGY account/quota status + current project name.
# Purely local cache read (<50ms), never spawns subprocesses or reads credentials.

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
    quota_path = os.path.abspath(
        os.path.expanduser(os.environ.get("CLHUB_AGY_STATE_FILE") or os.path.join(cfg_dir, "quota.json"))
    )
    state_dir = os.path.dirname(quota_path)
    meta_file = os.path.abspath(
        os.path.expanduser(os.environ.get("CLHUB_AGY_META_FILE") or os.path.join(state_dir, "agy_accounts_meta.json"))
    )
    snap_file = os.path.abspath(
        os.path.expanduser(os.environ.get("CLHUB_AGY_SNAPSHOT_FILE") or os.path.join(state_dir, "usage-snapshot.json"))
    )
    cache_file = os.path.abspath(
        os.path.expanduser(os.environ.get("CLHUB_AGY_USAGE_CACHE") or os.path.join(state_dir, "agy_usage_cache.json"))
    )
    rules_file = os.path.abspath(
        os.path.expanduser(os.environ.get("CLHUB_AGY_ROTATION_RULES_FILE") or os.path.join(state_dir, "rotation-rules.json"))
    )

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

    meta_accounts = {}
    try:
        mdoc = json.load(open(meta_file, encoding="utf-8"))
        if isinstance(mdoc, dict) and isinstance(mdoc.get("accounts"), dict):
            meta_accounts = mdoc["accounts"]
    except Exception:
        pass

    enabled_accounts = [
        a for a in accounts
        if not (isinstance(meta_accounts.get(a), dict) and meta_accounts[a].get("disabled"))
    ]
    if enabled_accounts:
        accounts = enabled_accounts

    try:
        qdoc = json.load(open(quota_path, encoding="utf-8"))
    except Exception:
        qdoc = {}

    model_id = ""
    m = data.get("model")
    if isinstance(m, dict):
        model_id = str(m.get("id") or m.get("display_name") or "")
    elif isinstance(m, str):
        model_id = m
    if not model_id:
        model_id = str(os.environ.get("ANTHROPIC_MODEL") or "")

    is_3p_model = model_id.lower().startswith(("claude-", "gpt-"))
    grp = "3p" if is_3p_model else "gemini"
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
        active = []
        for mid, v in acc_q.items():
            if not isinstance(v, dict) or v.get("reset_at", 0) <= now:
                continue
            mid_is_3p = str(mid).lower().startswith(("claude-", "gpt-"))
            if mid_is_3p == is_3p_model:
                active.append(int(v.get("reset_at", 0) - now + 0.999))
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
    display_acct = active_acct or primary_id

    note = ""
    entry = meta_accounts.get(display_acct)
    if isinstance(entry, dict):
        note = str(entry.get("note") or "").strip()

    # Unified snapshot first, fallback to legacy cache (never invokes external process)
    snap_doc = None
    buckets = {}
    best_ts = -1.0
    for p in (snap_file, cache_file):
        try:
            cdoc = json.load(open(p, encoding="utf-8"))
            if p == snap_file and isinstance(cdoc, dict) and isinstance(cdoc.get("accounts"), dict):
                snap_doc = cdoc
            acc_u = (cdoc.get("accounts") or {}).get(display_acct) or {}
            b_map = acc_u.get("buckets") or {}
            ts = float(acc_u.get("fetched_at") or 0.0)
            if b_map and (not buckets or ts > best_ts):
                buckets = b_map
                best_ts = ts
        except Exception:
            continue

    usage_parts = []
    min_pct = None
    for key, label in ((f"{grp}-5h", "5h"), (f"{grp}-weekly", "wk")):
        b = buckets.get(key)
        if isinstance(b, dict) and not b.get("disabled"):
            pct = int(round(float(b.get("remaining_fraction", 0.0)) * 100))
            usage_parts.append(f"{label} {pct}%")
            min_pct = pct if min_pct is None else min(min_pct, pct)

    usage_suffix = (" · " + " ".join(usage_parts)) if usage_parts else ""

    # Pending rotation hint from local rules + unified snapshot (zero I/O overhead)
    swap_hint = ""
    if active_acct and snap_doc and os.path.isfile(rules_file):
        try:
            rdoc = json.load(open(rules_file, encoding="utf-8"))
            for rule in rdoc.get("rules") or []:
                if not isinstance(rule, dict) or not rule.get("enabled", True):
                    continue
                rgrp = rule.get("group", "gemini")
                if rgrp not in (grp, "any"):
                    continue
                trig = int(rule.get("trigger_remaining_lte", 15))
                tfloor = int(rule.get("target_remaining_gte", 25))
                if min_pct is not None and min_pct <= trig:
                    best_alt = None
                    for cid, csnap in sorted((snap_doc.get("accounts") or {}).items()):
                        if cid == display_acct or csnap.get("disabled") or csnap.get("status") != "ok":
                            continue
                        cb = csnap.get("buckets") or {}
                        cvals = [
                            int(round(float(cb[k].get("remaining_fraction", 0.0)) * 100))
                            for k in (f"{grp}-5h", f"{grp}-weekly")
                            if isinstance(cb.get(k), dict) and not cb[k].get("disabled")
                        ]
                        if cvals and min(cvals) >= tfloor:
                            cand = (min(cvals), cid)
                            if best_alt is None or cand[0] > best_alt[0]:
                                best_alt = cand
                    if best_alt:
                        swap_hint = f" · 建议切→{best_alt[1]}"
                        break
        except Exception:
            pass

    note_suffix = f"({note})" if note else ""
    if active_acct == primary_id:
        if min_pct is not None and min_pct <= 5:
            color = "\033[31m"
        elif swap_hint or (min_pct is not None and min_pct <= 20):
            color = "\033[33m"
        else:
            color = "\033[32m"
        agy_badge = f"{color}[AGY:{active_acct}{note_suffix}{usage_suffix}{swap_hint}]\033[0m"
    elif active_acct:
        color = "\033[31m" if (min_pct is not None and min_pct <= 5) else "\033[33m"
        agy_badge = f"{color}[AGY:{active_acct}{note_suffix} ({primary_id}冷却 {fmt_rem(prim_cd)}){usage_suffix}{swap_hint}]\033[0m"
    else:
        agy_badge = f"\033[31m[AGY:全部冷却 ({fmt_rem(prim_cd)}){usage_suffix}]\033[0m"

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
