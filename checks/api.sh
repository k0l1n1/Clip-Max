#!/usr/bin/env bash
# Exercise the API in a disposable studio, including its parent media directory.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
cleanup() {
    if [[ -n "${pid:-}" ]]; then
        kill "$pid" 2>/dev/null || true
        wait "$pid" || true
    fi
    rm -rf -- "$tmp"
}
trap cleanup EXIT
mkdir "$tmp/app"
cp ./*.py checks/offline_server.py checks/test_source.py "$tmp/app/"
cp -r static "$tmp/app/"
cd "$tmp/app"
echo "raise ImportError('No Whisper model in offline integration checks')" >whisper.py
port=$(python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
export CLIP_MAX_TEST_URL="http://127.0.0.1:$port"
python offline_server.py --no-browser --port "$port" >"$tmp/server.log" 2>&1 &
pid=$!
for i in {1..40}; do
    kill -0 "$pid" || exit 1
    if curl -sf "$CLIP_MAX_TEST_URL/" >/dev/null; then
        python test_api_integration.py
        exit
    fi
    sleep 1
done
echo 'Studio startup timed out' >&2
exit 1
