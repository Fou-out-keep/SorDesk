#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

mkdir -p "$ROOT_DIR/logs" "$ROOT_DIR/data"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export DISPLAY="${DISPLAY:-:0}"
export HF_HOME="$ROOT_DIR/data/models/hf_cache"
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"

if [ "${1:-}" = "--bg" ]; then
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    if [ -f "$HOME/.config/systemd/user/recommend-hub.service" ]; then
      systemctl --user daemon-reload
      systemctl --user enable recommend-hub.service >/dev/null 2>&1 || true
      systemctl --user restart recommend-hub.service
      sleep 1.5
      echo "已通过常驻 systemd 用户服务重启 (recommend-hub.service, Restart=always)"
    else
      systemctl --user stop recommend-hub.service 2>/dev/null || true
      systemd-run --user --unit=recommend-hub --collect \
        --property=TimeoutStopSec=3 \
        --property=WorkingDirectory="$ROOT_DIR" \
        --property=Environment="XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR" \
        --property=Environment="DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS" \
        --property=Environment="WAYLAND_DISPLAY=$WAYLAND_DISPLAY" \
        --property=Environment="DISPLAY=$DISPLAY" \
        --property=Environment="HF_HOME=$HF_HOME" \
        --property=Environment="HF_ENDPOINT=$HF_ENDPOINT" \
        --property=StandardOutput=append:"$ROOT_DIR/logs/server.log" \
        --property=StandardError=append:"$ROOT_DIR/logs/server.log" \
        "$ROOT_DIR/.venv/bin/python" -m app.run_dual >/dev/null
      sleep 1.5
      echo "已通过 systemd 用户服务常驻启动 (recommend-hub.service)"
    fi
  else
    nohup "$ROOT_DIR/.venv/bin/python" -m app.run_dual \
      >>"$ROOT_DIR/logs/server.log" 2>&1 &
    sleep 1.5
    echo "已后台启动 Recommend AI 引擎"
  fi
  echo "本机 IPC 服务: http://127.0.0.1:8770（请在 RustDesk AI 客户端内使用与配置）"
else
  exec "$ROOT_DIR/.venv/bin/python" -m app.run_dual
fi
