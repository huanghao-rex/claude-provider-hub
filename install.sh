#!/usr/bin/env bash
# install.sh - Install clagy to ~/.local/bin
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"

mkdir -p "$BIN_DIR"

chmod +x "$DIR/clagy" "$DIR/bridge.py" "$DIR/test_clagy.py"
ln -sf "$DIR/clagy" "$BIN_DIR/clagy"

echo "=== clagy installed successfully ==="
echo "Symlink created: $BIN_DIR/clagy -> $DIR/clagy"
echo ""

# Check dependencies
echo "Checking prerequisites:"
if command -v agy >/dev/null 2>&1; then
    echo "  [OK] Google Antigravity CLI (agy) found: $(command -v agy)"
else
    echo "  [WARN] agy not found in PATH. Make sure ~/.local/bin is in your PATH."
fi

if command -v claude >/dev/null 2>&1; then
    echo "  [OK] Anthropic Claude Code CLI found: $(command -v claude)"
else
    echo "  [WARN] claude not found in PATH."
fi

if command -v python3 >/dev/null 2>&1; then
    echo "  [OK] Python 3 found: $(python3 --version)"
else
    echo "  [ERROR] python3 is required to run the local bridge."
    exit 1
fi

echo ""
echo "Usage:"
echo "  clagy                                # Start interactive Claude Code session"
echo "  clagy -p 'Your prompt'               # Non-interactive query"
echo "  python3 $DIR/bridge.py --status      # Check background bridge status"
echo "  python3 $DIR/bridge.py --stop        # Stop background bridge"
