#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
cd "$DIR"

if [ -x "$DIR/venv/bin/python" ]; then
    PYTHON_BIN="$DIR/venv/bin/python"
elif [ -x "$DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$DIR/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

if [ "${1:-}" = "--direct" ]; then
    exec "$PYTHON_BIN" "$DIR/main.py"
fi

exec "$PYTHON_BIN" "$DIR/server.py"
