#!/usr/bin/env bash
# agy-account-statusline.sh — Native Antigravity CLI statusLine script.
# Displays active AGY account ID, optional note, cached quota summary, and workspace name.
# Purely local cache read (<50ms), never spawns subprocesses or reads credentials.

INPUT=""
if [ ! -t 0 ]; then
  INPUT=$(cat 2>/dev/null || true)
fi

printf '%s' "$INPUT" | python3 -c '
import json, os, sys, time

raw = sys.stdin.read().strip()
data = {}
if raw:
    try:
        data = json.loads(raw)
    except Exception:
        data = {}

acct_id = (os.environ.get("CLHUB_AGY_ACTIVE_ACCOUNT") or "default").strip() or "default"
real_home = os.path.abspath(os.path.expanduser(os.environ.get("CLHUB_AGY_REAL_HOME") or "~"))
state_dir = os.path.dirname(
    os.path.abspath(os.path.expanduser(os.environ.get("CLHUB_AGY_STATE_FILE") or os.path.join(real_home, ".claude-agy", "quota.json")))
)
meta_file = os.path.abspath(os.path.expanduser(os.environ.get("CLHUB_AGY_META_FILE") or os.path.join(state_dir, "agy_accounts_meta.json")))
cache_file = os.path.abspath(os.path.expanduser(os.environ.get("CLHUB_AGY_USAGE_CACHE") or os.path.join(state_dir, "agy_usage_cache.json")))
quota_file = os.path.abspath(os.path.expanduser(os.environ.get("CLHUB_AGY_STATE_FILE") or os.path.join(state_dir, "quota.json")))

note = ""
try:
    mdoc = json.load(open(meta_file, encoding="utf-8"))
    entry = (mdoc.get("accounts") or {}).get(acct_id) or {}
    note = str(entry.get("note") or "").strip()
except Exception:
    pass

# Model name from agy statusLine stdin JSON
model_id = ""
m = data.get("model")
if isinstance(m, dict):
    model_id = str(m.get("id") or m.get("display_name") or "")
elif isinstance(m, str):
    model_id = m

# Cached usage summary (never invokes external process)
usage_parts = []
min_pct = None
try:
    cdoc = json.load(open(cache_file, encoding="utf-8"))
    acc_u = (cdoc.get("accounts") or {}).get(acct_id) or {}
    buckets = acc_u.get("buckets") or {}
    grp = "3p" if model_id.lower().startswith(("claude-", "gpt-")) else "gemini"
    for key, label in ((f"{grp}-5h", "5h"), (f"{grp}-weekly", "wk")):
        b = buckets.get(key)
        if isinstance(b, dict) and not b.get("disabled"):
            pct = int(round(float(b.get("remaining_fraction", 0.0)) * 100))
            usage_parts.append(f"{label} {pct}%")
            min_pct = pct if min_pct is None else min(min_pct, pct)
except Exception:
    pass

# Active cooldown check (scoped to active model group: 3p vs gemini)
now = time.time()
cooling_rem = 0
try:
    qdoc = json.load(open(quota_file, encoding="utf-8"))
    acc_q = (qdoc.get("accounts") or {}).get(acct_id)
    if acc_q is None and acct_id == "default":
        acc_q = qdoc.get("models") or {}
    if isinstance(acc_q, dict):
        is_3p_model = model_id.lower().startswith(("claude-", "gpt-"))
        active = []
        for mid, v in acc_q.items():
            if not isinstance(v, dict) or v.get("reset_at", 0) <= now:
                continue
            mid_is_3p = str(mid).lower().startswith(("claude-", "gpt-"))
            if mid_is_3p == is_3p_model:
                active.append(int(v.get("reset_at", 0) - now + 0.999))
        if active:
            cooling_rem = min(active)
except Exception:
    pass

label_txt = f"AGY:{acct_id}"
if note:
    label_txt += f"({note})"
if usage_parts:
    label_txt += " · " + " ".join(usage_parts)
if cooling_rem > 0:
    mins = max(1, (cooling_rem + 59) // 60)
    label_txt += f" · 冷却{mins}m"

if cooling_rem > 0 or (min_pct is not None and min_pct <= 5):
    color = "\033[31m"  # red
elif min_pct is not None and min_pct <= 20:
    color = "\033[33m"  # yellow
else:
    color = "\033[32m"  # green

ws = data.get("workspace") or {}
cwd = ws.get("project_dir") or ws.get("current_dir") or data.get("cwd") or os.getcwd()
proj = os.path.basename(os.path.normpath(cwd)) or cwd

print(f"{color}[{label_txt}]\033[0m  \033[36m[{proj}]\033[0m")
' 2>/dev/null || printf '[AGY:%s]' "${CLHUB_AGY_ACTIVE_ACCOUNT:-default}"
exit 0
