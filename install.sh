#!/usr/bin/env bash
# install.sh - Install clhub and universal provider aliases to ~/.local/bin
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"

mkdir -p "$BIN_DIR"

chmod +x "$DIR/clhub" "$DIR/bridge.py" "$DIR/upgrade.py" "$DIR/test_hub.py" 2>/dev/null || chmod +x "$DIR/clhub" "$DIR/bridge.py" "$DIR/upgrade.py"

# Master launcher
ln -sf "$DIR/clhub" "$BIN_DIR/clhub"
echo "  [OK] Master Hub CLI: $BIN_DIR/clhub -> $DIR/clhub"

# clagy alias (for Google Antigravity)
ln -sf "$DIR/clhub" "$BIN_DIR/clagy"
echo "  [OK] Alias: $BIN_DIR/clagy -> clhub"

# Universal provider aliases
ALIASES=(clds clza clki clqw clgr clmi clmm clol clge clpool)
for alias in "${ALIASES[@]}"; do
  ln -sf "$DIR/clhub" "$BIN_DIR/$alias"
  echo "  [OK] Alias: $BIN_DIR/$alias -> clhub"
done

# clcd (Codex / ChatGPT subscription)
# Do NOT symlink clcd -> clhub because clhub delegates codex to clcd, which would cause an infinite loop!
if [ -e "$BIN_DIR/clcd" ]; then
  CLCD_REAL=$(python3 -c "import os, sys; print(os.path.realpath(sys.argv[1]))" "$BIN_DIR/clcd" 2>/dev/null || true)
  CLHUB_REAL=$(python3 -c "import os, sys; print(os.path.realpath(sys.argv[1]))" "$DIR/clhub" 2>/dev/null || true)
  if [ "$CLCD_REAL" = "$CLHUB_REAL" ]; then
    rm -f "$BIN_DIR/clcd"
    echo "  [CLEAN] Removed self-referential clcd -> clhub symlink"
  else
    echo "  [OK] Preserving independent Codex subscription bridge at $BIN_DIR/clcd"
  fi
else
  echo "  [INFO] Independent clcd bridge not found. (Install separately if using ChatGPT subscription)"
fi

# Sync macOS launcher app bundle to /Applications/clhub.app when present
if [ "$(uname -s)" = "Darwin" ] && [ "${CLHUB_SKIP_APP_SYNC:-0}" != "1" ]; then
  APP_SRC="$DIR/dist/clhub.app"
  APP_DST="/Applications/clhub.app"
  if [ -d "$APP_SRC" ]; then
    if [ -w "/Applications" ] && ( [ ! -e "$APP_DST" ] || [ -w "$APP_DST" ] ); then
      APP_WAS_RUNNING=0
      if pgrep -x clhub-dial >/dev/null 2>&1; then
        APP_WAS_RUNNING=1
        pkill -x clhub-dial >/dev/null 2>&1 || true
        sleep 0.3
      fi
      rm -rf "$APP_DST"
      ditto "$APP_SRC" "$APP_DST"
      echo "  [OK] Synced macOS launcher: $APP_DST"
      if [ "$APP_WAS_RUNNING" -eq 1 ]; then
        open "$APP_DST" >/dev/null 2>&1 || true
        echo "  [OK] Restarted running clhub.app"
      fi
    else
      echo "  [WARN] /Applications is not writable; skipping clhub.app sync."
      echo "         Run manually: pkill -x clhub-dial; rm -rf \"$APP_DST\" && ditto \"$APP_SRC\" \"$APP_DST\" && open \"$APP_DST\""
    fi
  fi
fi

echo ""
echo "=== claude-provider-hub (clhub) installed successfully ==="
echo ""
echo "Checking prerequisites:"
if command -v agy >/dev/null 2>&1; then
    echo "  [OK] Google Antigravity CLI (agy): $(command -v agy)"
else
    echo "  [WARN] agy not found in PATH."
fi

if command -v claude >/dev/null 2>&1; then
    echo "  [OK] Anthropic Claude Code CLI (claude): $(command -v claude)"
else
    echo "  [WARN] claude not found in PATH."
fi

if command -v python3 >/dev/null 2>&1; then
    echo "  [OK] Python 3: $(python3 --version)"
else
    echo "  [ERROR] python3 is required."
    exit 1
fi

echo ""
echo "Quick Commands:"
echo "  clhub list                           # View all 10+ providers and key status"
echo "  clhub check <provider>               # Test connectivity to provider"
echo "  clhub key set <provider>             # Configure provider API key"
echo "  clhub compat                         # Check clhub & Claude CLI compatibility"
echo "  clhub upgrade                        # Upgrade clhub & verified Claude CLI"
echo "  clhub [provider] [claude args...]    # Run with provider (default: agy)"
echo "  clds -p 'Hello'                      # Direct run DeepSeek via alias"
echo "  clcd                                 # Direct run Codex / ChatGPT subscription"
echo "  clagy -p 'Hello'                     # Direct run Google Antigravity"
