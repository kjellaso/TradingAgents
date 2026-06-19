#!/usr/bin/env bash
#
# start_all.sh — bring up the whole TradingAgents system in one command.
#
# Three processes, one shared SQLite DB:
#   1. Backend JSON API (FastAPI/uvicorn, NO LLM)            — background
#   2. Frontend dashboard (Vite dev server)                 — background
#   3. The interactive `claude` trade-loop session          — FOREGROUND
#
# Why bash + why the loop is foreground (plan R1, load-bearing):
#   The LLM analysis runs ONLY inside an interactive, human-started `claude`
#   session on your subscription (no ANTHROPIC_API_KEY, real TTY). It must own
#   the terminal, so the API + frontend are launched as background daemons (logs
#   to .omc/logs/) and the loop takes the foreground. Quitting the loop (Ctrl-C
#   or /exit) tears the background daemons down too.
#
# Usage:
#   ./scripts/start_all.sh
#
# Environment (all optional):
#   TRADINGAGENTS_DB         shared SQLite path (default ~/.tradingagents/tradingagents.db)
#   TRADINGAGENTS_WATCHLIST  comma-separated fallback tickers (used when no themes selected)
#   API_HOST / API_PORT      backend bind (default 127.0.0.1 / 8000)
#   FRONTEND_PORT            vite dev port (default 3000)
#   CLAUDE_BIN               path to the claude CLI (default: `claude` on PATH)
#   NO_LOOP=1                bring up API + frontend only, skip the claude loop
#                            (handy for running the loop in a separate terminal)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# ── Config ───────────────────────────────────────────────────────────────────
API_HOST="${API_HOST:-127.0.0.1}"
API_PORT="${API_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-3000}"
CLAUDE_BIN="${CLAUDE_BIN:-claude}"
DEFAULT_DB="$HOME/.tradingagents/tradingagents.db"
export TRADINGAGENTS_DB="${TRADINGAGENTS_DB:-$DEFAULT_DB}"
API_BASE="http://${API_HOST}:${API_PORT}"
LOG_DIR="$REPO_ROOT/.omc/logs"
VENV_PY="$REPO_ROOT/.venv/bin/python"

mkdir -p "$LOG_DIR" "$(dirname "$TRADINGAGENTS_DB")"

# Put the project venv first on PATH so the claude session's shell-outs
# (`python -m app.rebalance_apply`, the trade-screen helpers) use the right
# interpreter with `app` importable.
export PATH="$REPO_ROOT/.venv/bin:$PATH"

# ── Preflight ────────────────────────────────────────────────────────────────
if [[ ! -x "$VENV_PY" ]]; then
  echo "ERROR: $VENV_PY not found. Create the venv first (e.g. python -m venv .venv && .venv/bin/pip install -e '.[dev,ui,mcp]')." >&2
  exit 1
fi
if [[ ! -d "$REPO_ROOT/frontend/node_modules" ]]; then
  echo "frontend/node_modules missing — installing (first run only)…"
  (cd "$REPO_ROOT/frontend" && npm install)
fi

# ── Teardown ─────────────────────────────────────────────────────────────────
API_PID=""
FRONTEND_PID=""
cleanup() {
  echo
  echo "Shutting down…"
  [[ -n "$FRONTEND_PID" ]] && kill "$FRONTEND_PID" 2>/dev/null || true
  [[ -n "$API_PID" ]] && kill "$API_PID" 2>/dev/null || true
  wait 2>/dev/null || true
  echo "Stopped API + frontend."
}
trap cleanup EXIT INT TERM

# ── 1. Backend API (no-LLM) ──────────────────────────────────────────────────
echo "Starting backend API on ${API_BASE} (db: $TRADINGAGENTS_DB)…"
"$VENV_PY" -m uvicorn app.api:app --host "$API_HOST" --port "$API_PORT" \
  >"$LOG_DIR/api.log" 2>&1 &
API_PID=$!

# Wait until the API answers (it owns the schema the frontend + loop rely on).
echo -n "Waiting for the API to be ready"
for _ in $(seq 1 40); do
  if curl -fs "${API_BASE}/queue" >/dev/null 2>&1; then
    echo " — ready."
    break
  fi
  if ! kill -0 "$API_PID" 2>/dev/null; then
    echo
    echo "ERROR: API process exited during startup. Last log lines:" >&2
    tail -n 20 "$LOG_DIR/api.log" >&2
    exit 1
  fi
  echo -n "."
  sleep 0.5
done
if ! curl -fs "${API_BASE}/queue" >/dev/null 2>&1; then
  echo
  echo "ERROR: API did not become ready within ~20s. See $LOG_DIR/api.log" >&2
  exit 1
fi

# ── 2. Frontend dashboard ────────────────────────────────────────────────────
echo "Starting frontend dev server on http://localhost:${FRONTEND_PORT} …"
(cd "$REPO_ROOT/frontend" && VITE_API_BASE_URL="$API_BASE" npm run dev -- --port "$FRONTEND_PORT" \
  >"$LOG_DIR/frontend.log" 2>&1) &
FRONTEND_PID=$!

echo
echo "──────────────────────────────────────────────────────────────"
echo "  API       : ${API_BASE}        (log: $LOG_DIR/api.log)"
echo "  Dashboard : http://localhost:${FRONTEND_PORT}   (log: $LOG_DIR/frontend.log)"
echo "  DB        : $TRADINGAGENTS_DB"
echo "──────────────────────────────────────────────────────────────"

# ── 3. Interactive trade-loop (foreground; the only LLM part) ────────────────
if [[ "${NO_LOOP:-0}" == "1" ]]; then
  echo
  echo "NO_LOOP=1 — API + frontend are up. Run the loop yourself with:"
  echo "    TRADINGAGENTS_DB=$TRADINGAGENTS_DB ./scripts/run_loop.sh"
  echo "Press Ctrl-C here to stop the API + frontend."
  # Block until interrupted so the daemons keep running.
  while kill -0 "$API_PID" 2>/dev/null && kill -0 "$FRONTEND_PID" 2>/dev/null; do
    sleep 1
  done
  exit 0
fi

echo
echo "Launching the interactive trade-loop (subscription session, no API key)."
echo "Press the Analyze button in the dashboard to queue work; this session runs it."
echo "Quit the loop (Ctrl-C / /exit) to shut the whole system down."
echo

# run_loop.sh enforces the R1 guardrails (TTY required, refuses if
# ANTHROPIC_API_KEY is set) and supervises/restarts the interactive session.
CLAUDE_BIN="$CLAUDE_BIN" "$REPO_ROOT/scripts/run_loop.sh"
