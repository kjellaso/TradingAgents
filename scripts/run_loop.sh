#!/usr/bin/env bash
#
# run_loop.sh — supervisor for the TradingAgents analysis loop.
#
# This (re)starts the long-running, INTERACTIVE `claude` session that runs the
# `trade-loop` skill. If the session exits (crash, context limit, manual quit),
# the supervisor restarts it after a short backoff so the forever-loop survives.
#
# ─────────────────────────────────────────────────────────────────────────────
# CRITICAL — ToS-clean, cost-free path (plan risk R1)
#
# The loop MUST run inside a single, human-started, INTERACTIVE `claude` session
# on the user's Claude subscription, with NO ANTHROPIC_API_KEY set. We do NOT run
# `claude -p` / headless / Agent SDK here: those route work to the programmatic
# credit pool at full API rates and enter a ToS gray area, defeating the goal.
#
# A human runs this script in their own terminal; it launches an interactive
# session they remain logged into. It is NOT meant for cron / systemd / CI.
# ─────────────────────────────────────────────────────────────────────────────
#
# Usage:
#   ./scripts/run_loop.sh
#
# Environment:
#   TRADINGAGENTS_QUEUE_ROOT   Optional queue root (default ~/.tradingagents/queue)
#   TRADING_LOOP_BACKOFF       Seconds to wait before restart (default 5)
#   CLAUDE_BIN                 Path to the claude CLI (default: `claude` on PATH)

set -euo pipefail

CLAUDE_BIN="${CLAUDE_BIN:-claude}"
BACKOFF="${TRADING_LOOP_BACKOFF:-5}"

# The instruction handed to the interactive session: start the loop skill.
LOOP_PROMPT="Run the trade-loop skill: reclaim interrupted jobs, then endlessly claim one pending job from the store, run the trade-orchestrate debate in fresh context, write the decision, and poll again. Do not stop."

# --- Guard rails -------------------------------------------------------------

# 1. Refuse to run if an API key is set — that is the paid, ToS-gray path.
if [[ -n "${ANTHROPIC_API_KEY:-}" ]]; then
  echo "ERROR: ANTHROPIC_API_KEY is set." >&2
  echo "The loop must run on your interactive Claude *subscription*, not the API." >&2
  echo "Unset it first:  unset ANTHROPIC_API_KEY" >&2
  exit 1
fi

# 2. Require the claude CLI to be present.
if ! command -v "${CLAUDE_BIN}" >/dev/null 2>&1; then
  echo "ERROR: '${CLAUDE_BIN}' not found on PATH." >&2
  echo "Install the Claude Code CLI and log in (interactive) first." >&2
  exit 1
fi

# 3. Refuse to run non-interactively (cron/systemd/CI have no TTY). The loop is
#    only ToS-clean as a human-started interactive session.
if [[ ! -t 0 || ! -t 1 ]]; then
  echo "ERROR: no interactive terminal (TTY) detected." >&2
  echo "This supervisor must be launched by a human in an interactive shell," >&2
  echo "not from cron / systemd / CI. Aborting." >&2
  exit 1
fi

# Ctrl-C stops the SUPERVISOR (not just the inner session). Without this trap a
# human pressing Ctrl-C would only kill the current claude session and the loop
# would relaunch it — surprising. The trap makes Ctrl-C exit cleanly.
trap 'echo; echo "Supervisor stopped by user."; exit 0' INT TERM

# Rapid-crash detection: if a session dies in under this many seconds it is
# treated as a crash (bad auth, broken prompt, etc.) rather than a human quit,
# and the backoff grows so a flapping session does not busy-loop. After this
# many consecutive rapid crashes, abort with a clear error instead of spinning.
MIN_HEALTHY_SECONDS="${TRADING_LOOP_MIN_HEALTHY:-30}"
MAX_RAPID_CRASHES="${TRADING_LOOP_MAX_CRASHES:-5}"

echo "Starting TradingAgents analysis loop supervisor."
echo "  claude binary  : ${CLAUDE_BIN}"
echo "  queue root     : ${TRADINGAGENTS_QUEUE_ROOT:-~/.tradingagents/queue}"
echo "  restart backoff: ${BACKOFF}s (grows on rapid crashes)"
echo "  (interactive subscription session — no API key; Ctrl-C to stop)"
echo

# --- Supervise ---------------------------------------------------------------

attempt=0
rapid_crashes=0
while true; do
  attempt=$((attempt + 1))
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] launching claude session (attempt #${attempt})"

  start=$(date +%s)
  # Launch an INTERACTIVE session seeded with the loop prompt. No `-p`/`--print`,
  # no headless flags — the human stays attached to this session.
  "${CLAUDE_BIN}" "${LOOP_PROMPT}" || true
  ran_for=$(( $(date +%s) - start ))

  if (( ran_for < MIN_HEALTHY_SECONDS )); then
    rapid_crashes=$(( rapid_crashes + 1 ))
    if (( rapid_crashes >= MAX_RAPID_CRASHES )); then
      echo "ERROR: ${rapid_crashes} rapid crashes in a row (each < ${MIN_HEALTHY_SECONDS}s)." >&2
      echo "The claude session keeps exiting immediately — check login/auth and the prompt." >&2
      exit 1
    fi
    # Exponential-ish backoff capped at 5 minutes. Use an if-block rather than
    # `(( ... )) && ...`: under `set -e` a false `(( ))` exits non-zero and would
    # kill the supervisor.
    wait=$(( BACKOFF * rapid_crashes ))
    if (( wait > 300 )); then
      wait=300
    fi
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] session exited after ${ran_for}s (rapid crash #${rapid_crashes}); restarting in ${wait}s"
  else
    # A healthy run that ended (context limit, manual /exit) resets the counter.
    rapid_crashes=0
    wait="${BACKOFF}"
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] session exited after ${ran_for}s; restarting in ${wait}s (Ctrl-C to stop)"
  fi
  sleep "${wait}"
done
