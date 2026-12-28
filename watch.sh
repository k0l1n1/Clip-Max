#!/usr/bin/env bash
set -eu
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for interpreter in "${PYTHON:-}" python3 python py; do
    if [[ -n "$interpreter" ]] && command -v "$interpreter" >/dev/null 2>&1; then
        exec "$interpreter" -u "$root/clip_watcher.py" "$@"
    fi
done
echo "Install Python 3.10 or newer, or set PYTHON to the interpreter path." >&2
exit 1
