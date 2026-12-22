#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$ROOT_DIR/data/server.pid"

if systemctl --user is-active recommend-hub.service >/dev/null 2>&1; then
  systemctl --user stop recommend-hub.service
  echo "已停止 recommend-hub.service"
fi
if systemctl --user is-active recommend-hub-https.service >/dev/null 2>&1; then
  systemctl --user stop recommend-hub-https.service
  echo "已停止 recommend-hub-https.service"
fi

if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE")"
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    sleep 0.5
    kill -9 "$PID" 2>/dev/null || true
    echo "已停止服务 (PID=$PID)"
  fi
  rm -f "$PID_FILE"
fi
pkill -f "uvicorn app.main:app --host 0.0.0.0 --port 8770" 2>/dev/null || true
