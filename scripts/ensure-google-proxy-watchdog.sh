#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
WATCHDOG_SCRIPT="${ROOT_DIR}/scripts/google-proxy-watchdog.py"
PID_FILE="${ROOT_DIR}/var/run/google-proxy-watchdog.pid"
LOG_FILE="${ROOT_DIR}/var/log/google-proxy-watchdog.log"

mkdir -p "$(dirname "$PID_FILE")" "$(dirname "$LOG_FILE")"

ACTION="${1:-start}"

is_running() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || return 1
  local cmd
  cmd="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"
  [[ "$cmd" == *"google-proxy-watchdog.py"* ]]
}

stop_existing() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(tr -d '[:space:]' <"$PID_FILE")"
    if is_running "$pid"; then
      echo "Stopping google-proxy-watchdog (pid ${pid})..."
      kill -TERM "$pid" 2>/dev/null || true
      for _ in {1..10}; do
        is_running "$pid" || break
        sleep 0.5
      done
      if is_running "$pid"; then
        kill -KILL "$pid" 2>/dev/null || true
      fi
    fi
    rm -f "$PID_FILE"
  fi
}

case "$ACTION" in
  --stop-only|stop)
    stop_existing
    echo "google-proxy-watchdog stopped."
    exit 0
    ;;
  --status|status)
    if [[ -f "$PID_FILE" ]] && is_running "$(tr -d '[:space:]' <"$PID_FILE")"; then
      echo "google-proxy-watchdog is running (pid $(tr -d '[:space:]' <"$PID_FILE"))."
    else
      echo "google-proxy-watchdog is not running."
    fi
    exec "$PYTHON_BIN" "$WATCHDOG_SCRIPT" --status
    ;;
  start|restart)
    stop_existing
    setsid "$PYTHON_BIN" "$WATCHDOG_SCRIPT" >>"$LOG_FILE" 2>&1 < /dev/null &
    pid="$!"
    echo "$pid" >"$PID_FILE"
    sleep 1
    if ! is_running "$pid"; then
      echo "google-proxy-watchdog failed to start. Recent log:" >&2
      tail -n 30 "$LOG_FILE" >&2 || true
      exit 1
    fi
    echo "google-proxy-watchdog started (pid ${pid}). Log: ${LOG_FILE}"
    ;;
  *)
    echo "Usage: $0 [start|restart|stop|status]" >&2
    exit 2
    ;;
esac
