#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
PORT="${PORT:-5003}"

if command -v ngrok >/dev/null 2>&1; then
  NGROK="$(command -v ngrok)"
elif [[ -x .tools/ngrok ]]; then
  NGROK="$(pwd)/.tools/ngrok"
else
  echo "ngrok is not installed. Install it and add your ngrok authtoken, then run this script again." >&2
  exit 1
fi

./run.sh &
server_pid=$!
cleanup() {
  kill "$server_pid" 2>/dev/null || true
  wait "$server_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 40); do
  if ! kill -0 "$server_pid" 2>/dev/null; then
    echo "The setter server exited before the tunnel started." >&2
    exit 1
  fi
  if (echo >"/dev/tcp/127.0.0.1/$PORT") >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

echo "Forwarding the local setter on port $PORT. Copy ngrok's HTTPS URL and register:"
echo "  <NGROK_HTTPS_URL>/auth/instagram/callback"
"$NGROK" http "$PORT"
