#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

HOST="${EVALTRACE_HOST:-127.0.0.1}"
PORT="${EVALTRACE_PORT:-8000}"

pick_python() {
  for bin in python3.12 python3.11 python3.13 python3; do
    if command -v "$bin" >/dev/null 2>&1; then
      echo "$bin"
      return 0
    fi
  done
  echo "Error: Python 3.11+ not found." >&2
  exit 1
}

if [ ! -x "backend/.venv/bin/python" ]; then
  PY_BIN="$(pick_python)"
  echo "[EvalTrace] Creating Python virtualenv with $PY_BIN..."
  "$PY_BIN" -m venv backend/.venv
  backend/.venv/bin/pip install --upgrade pip >/dev/null
  backend/.venv/bin/pip install -r backend/requirements.txt
fi

if [ ! -f "frontend/dist/index.html" ]; then
  if command -v npm >/dev/null 2>&1; then
    echo "[EvalTrace] Building frontend dashboard..."
    (cd frontend && ([ -d node_modules ] || npm install --no-audit --no-fund) && npm run build)
  else
    echo "[EvalTrace] Warning: npm not found; API will run without built static UI." >&2
  fi
fi

echo ""
echo "  EvalTrace v1.0 Studio running at: http://${HOST}:${PORT}"
echo "  Press Ctrl+C to stop."
echo ""

exec env PYTHONPATH="$ROOT_DIR" backend/.venv/bin/uvicorn backend.app.main:app --host "$HOST" --port "$PORT"
