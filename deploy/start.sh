#!/usr/bin/env bash
# IGNITION backend start (Linux). Used directly or as ExecStart of deploy/ignition.service.
# Checks: venv, data root + sentinel, frontend build, port free. Then exec's the backend so that
# SIGINT/SIGTERM from systemd or Ctrl+C reach Python directly (graceful drain + WAL checkpoint).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/backend/.venv/bin/python"
ENV_FILE="$ROOT/.env"

env_value() {  # env_value KEY DEFAULT -> value from .env (last wins), else DEFAULT
  local v=""
  [[ -f "$ENV_FILE" ]] && v="$(grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- | tr -d '"'"'"' \r')" || true
  echo "${v:-$2}"
}

PORT="$(env_value API_PORT 8765)"
DATA_ROOT="$(env_value DATA_ROOT data)"
[[ "$DATA_ROOT" = /* ]] || DATA_ROOT="$ROOT/$DATA_ROOT"

fail() { echo "[ERROR] $*" >&2; exit 1; }

[[ -x "$PY" ]] || fail "Python venv not found: $PY
  Create it: cd $ROOT/backend && python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt"

[[ -f "$ENV_FILE" ]] || echo "[WARN] $ENV_FILE not found - running on built-in defaults (copy .env.example to .env)."

[[ -f "$DATA_ROOT/.quant_volume_sentinel" && -d "$DATA_ROOT/db" && -d "$DATA_ROOT/lake" ]] || fail "data root incomplete: $DATA_ROOT
  Create it once: mkdir -p $DATA_ROOT/db $DATA_ROOT/lake && touch $DATA_ROOT/.quant_volume_sentinel"

[[ -f "$ROOT/frontend/dist/index.html" ]] || echo "[WARN] frontend/dist missing - the page at / will 404. Build: cd $ROOT/frontend && npm ci && npm run build"

if command -v ss >/dev/null 2>&1 && ss -ltnH "sport = :$PORT" | grep -q .; then
  fail "port $PORT is already in use - another backend running? (ss -ltnp 'sport = :$PORT')"
fi

echo "[IGNITION] starting backend on port $PORT (root $ROOT)"
cd "$ROOT/backend"
export PYTHONUTF8=1 PYTHONUNBUFFERED=1
exec "$PY" -m app
