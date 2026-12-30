#!/usr/bin/env bash
# clip-watcher Studio Bash Launcher: ./web.sh [--port N] [--host H]

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

CANDIDATES=()
[ -n "${VIRTUAL_ENV:-}" ] && CANDIDATES+=("$VIRTUAL_ENV/bin/python" "$VIRTUAL_ENV/Scripts/python.exe")
CANDIDATES+=(
    "$SCRIPT_DIR/.venv/bin/python"
    "$SCRIPT_DIR/.venv/Scripts/python.exe"
    "python3"
    "python"
)
[ -n "${LOCALAPPDATA:-}" ] && CANDIDATES+=(
    "$LOCALAPPDATA/Programs/Python/Python312/python.exe"
    "$LOCALAPPDATA/Programs/Python/Python311/python.exe"
    "$LOCALAPPDATA/Programs/Python/Python310/python.exe"
)

PYTHON_BIN=""
for cand in "${CANDIDATES[@]}"; do
    if [ -n "$cand" ] && "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >/dev/null 2>&1; then
        PYTHON_BIN="$cand"
        break
    fi
done

if [ -z "$PYTHON_BIN" ]; then
    echo "[Error] Python 3.10+ not found in PATH or virtual environment."
    exit 1
fi

PY_DIR="$(dirname "$PYTHON_BIN")"
export PATH="$PY_DIR:$PY_DIR/Scripts:$PATH"
export PYTHONUNBUFFERED=1

echo "Starting Clip Max Studio ..."
exec "$PYTHON_BIN" "$SCRIPT_DIR/server.py" "$@"
