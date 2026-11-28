#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export PORT="${PORT:-5003}"
UVICORN_ARGS=(asgi:app --host 127.0.0.1 --port "$PORT")

# This app is being run locally behind ngrok. Reload when application code or
# prompts change so edits do not require a manual stop/start cycle. Set
# UVICORN_RELOAD=0 for a stable process when debugging reload behavior.
if [[ "${UVICORN_RELOAD:-1}" != "0" ]]; then
  UVICORN_ARGS+=(--reload --reload-dir . --reload-include '.env' --reload-exclude '.venv/*' --reload-exclude '.tools/*' --reload-exclude '*.sqlite3*' --reload-exclude 'state.json')
fi

if [[ -x .venv/bin/python ]]; then
  exec .venv/bin/python -m uvicorn "${UVICORN_ARGS[@]}"
fi
exec python3 -m uvicorn "${UVICORN_ARGS[@]}"
