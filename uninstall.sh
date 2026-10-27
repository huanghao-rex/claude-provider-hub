#!/usr/bin/env bash
# uninstall.sh - Uninstall clagy from ~/.local/bin
set -euo pipefail

BIN_DIR="$HOME/.local/bin"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Stop background bridge if running
if python3 "$DIR/bridge.py" --status >/dev/null 2>&1; then
    echo "Stopping background bridge daemon..."
    python3 "$DIR/bridge.py" --stop || true
fi

# Remove symlink
if [ -L "$BIN_DIR/clagy" ]; then
    rm -f "$BIN_DIR/clagy"
    echo "Removed symlink: $BIN_DIR/clagy"
fi

echo "=== clagy uninstalled successfully ==="
echo "Note: The repository files at $DIR and profile ~/.claude-agy were kept intact."
