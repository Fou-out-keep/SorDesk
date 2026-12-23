#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

mkdir -p "$ROOT_DIR/logs" "$ROOT_DIR/data/certs"
PID_FILE="$ROOT_DIR/data/server.pid"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export DISPLAY="${DISPLAY:-:0}"
export HF_HOME="$ROOT_DIR/data/models/hf_cache"
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"

LAN_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true)"
CERT_FILE="$ROOT_DIR/data/certs/cert.pem"
KEY_FILE="$ROOT_DIR/data/certs/key.pem"

# Generate self-signed LAN HTTPS cert inside recommend/data/certs so mobile browsers unlock microphone on LAN
if [ ! -f "$CERT_FILE" ] || [ ! -f "$KEY_FILE" ]; then
  SAN="IP:127.0.0.1,DNS:localhost"
  if [ -n "$LAN_IP" ]; then
    SAN="${SAN},IP:${LAN_IP}"
  fi
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "$KEY_FILE" -out "$CERT_FILE" -days 825 \
    -subj "/CN=amd395-voice-remote" \
    -addext "subjectAltName=${SAN}" >/dev/null 2>&1 || true
fi

if [ "${1:-}" = "--bg" ]; then
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    if [ -f "$HOME/.config/systemd/user/recommend-hub.service" ]; then
      systemctl --user daemon-reload
      systemctl --user enable recommend-hub.service >/dev/null 2>&1 || true
      systemctl --user restart recommend-hub.service
      sleep 1.5
      echo "已通过常驻开机自启服务重启 (recommend-hub.service, Restart=always)"
    else
      systemctl --user kill -s SIGKILL recommend-hub.service 2>/dev/null || true
      systemctl --user stop recommend-hub.service 2>/dev/null || true
      systemctl --user kill -s SIGKILL recommend-hub-https.service 2>/dev/null || true
      systemctl --user stop recommend-hub-https.service 2>/dev/null || true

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
    echo $! >"$PID_FILE"
    sleep 1.5
    echo "已后台启动 (PID=$(cat "$PID_FILE"))"
  fi
  echo "本机 HTTP:  http://127.0.0.1:8770"
  if [ -n "$LAN_IP" ]; then
    echo "局域网 HTTP:  http://${LAN_IP}:8770"
    echo "局域网 HTTPS(解锁手机麦克风+21fps零中转): https://${LAN_IP}:8771"
  fi
  if [ -f "$ROOT_DIR/data/auth_token.txt" ]; then
    echo "远程访问口令: $(cat "$ROOT_DIR/data/auth_token.txt")"
  fi
else
  exec "$ROOT_DIR/.venv/bin/python" -m app.run_dual
fi
