#!/usr/bin/env bash
# install.sh - Install clagy and universal provider aliases to ~/.local/bin
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"

mkdir -p "$BIN_DIR"

chmod +x "$DIR/clagy" "$DIR/bridge.py" "$DIR/test_clagy.py"

# Master launcher
ln -sf "$DIR/clagy" "$BIN_DIR/clagy"
echo "  [OK] Master CLI: $BIN_DIR/clagy -> $DIR/clagy"

# Universal provider aliases
ALIASES=(clds clza clki clqw clgr clmi clmm clol)
for alias in "${ALIASES[@]}"; do
  ln -sf "$DIR/clagy" "$BIN_DIR/$alias"
  echo "  [OK] Alias: $BIN_DIR/$alias -> clagy"
done

# clcd (Codex / ChatGPT subscription)
if [ ! -f "$BIN_DIR/clcd" ]; then
  ln -sf "$DIR/clagy" "$BIN_DIR/clcd"
  echo "  [OK] Alias: $BIN_DIR/clcd -> clagy"
else
  echo "  [OK] Preserving existing Codex subscription bridge at $BIN_DIR/clcd"
fi

echo ""
echo "=== clagy Universal AI Provider Hub installed successfully ==="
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
echo "  clagy list                           # View all 10+ providers and key status"
echo "  clagy check <provider>               # Test connectivity to provider"
echo "  clagy key set <provider>             # Configure provider API key"
echo "  clagy [provider] [claude args...]    # Run with provider (default: agy)"
echo "  clds -p 'Hello'                      # Direct run DeepSeek via alias"
echo "  clcd                                 # Direct run Codex / ChatGPT subscription"
