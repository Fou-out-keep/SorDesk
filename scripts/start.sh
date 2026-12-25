#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

mkdir -p "$ROOT_DIR/logs" "$ROOT_DIR/data"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export DISPLAY="${DISPLAY:-:0}"
export SORDESK_ROOT="$ROOT_DIR"

# Prefer native Rust sordesk-hub binary; fall back to legacy Python only if unavailable
RUST_BIN=""
for cand in \
  "$ROOT_DIR/bin/sordesk-hub" \
  "$ROOT_DIR/target/release/sordesk-hub" \
  "$ROOT_DIR/dist/sordesk-hub-linux-amd64"; do
  if [ -x "$cand" ]; then
    RUST_BIN="$cand"
    break
  fi
done

if [ -n "$RUST_BIN" ]; then
  EXEC_CMD=("$RUST_BIN")
else
  echo "[SorDesk] 未找到 bin/sordesk-hub，正在编译纯 Rust 中枢..."
  bash "$ROOT_DIR/scripts/setup.sh"
  EXEC_CMD=("$ROOT_DIR/bin/sordesk-hub")
fi

if [ "${1:-}" = "--bg" ]; then
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    if [ -f "$HOME/.config/systemd/user/recommend-hub.service" ]; then
      systemctl --user daemon-reload
      systemctl --user enable recommend-hub.service >/dev/null 2>&1 || true
      systemctl --user restart recommend-hub.service
      sleep 1
      echo "已通过常驻 systemd 用户服务重启 SorDesk AI 中枢 (recommend-hub.service)"
    else
      systemctl --user stop recommend-hub.service 2>/dev/null || true
      systemd-run --user --unit=recommend-hub --collect \
        --property=TimeoutStopSec=3 \
        --property=WorkingDirectory="$ROOT_DIR" \
        --property=Environment="XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR" \
        --property=Environment="DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS" \
        --property=Environment="WAYLAND_DISPLAY=$WAYLAND_DISPLAY" \
        --property=Environment="DISPLAY=$DISPLAY" \
        --property=Environment="SORDESK_ROOT=$ROOT_DIR" \
        --property=StandardOutput=append:"$ROOT_DIR/logs/server.log" \
        --property=StandardError=append:"$ROOT_DIR/logs/server.log" \
        "${EXEC_CMD[@]}" >/dev/null
      sleep 1
      echo "已通过 systemd 用户服务启动 SorDesk AI 中枢 (${EXEC_CMD[*]})"
    fi
  else
    nohup "${EXEC_CMD[@]}" >>"$ROOT_DIR/logs/server.log" 2>&1 &
    sleep 1
    echo "已后台启动 SorDesk AI 中枢 (${EXEC_CMD[*]})"
  fi
  echo "本机 IPC 服务: http://127.0.0.1:8770（请在 SorDesk AI 客户端内使用与配置）"
else
  exec "${EXEC_CMD[@]}"
fi
