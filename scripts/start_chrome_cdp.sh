#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE_DIR="$ROOT_DIR/data/chrome-cdp-profile"
mkdir -p "$PROFILE_DIR"

if curl -fsS http://127.0.0.1:9222/json/version >/dev/null 2>&1; then
  echo "Chrome CDP (127.0.0.1:9222) 已在线"
  exit 0
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
export DISPLAY="${DISPLAY:-:0}"

CHROME_BIN="$(command -v google-chrome || command -v chromium || true)"
if [ -z "$CHROME_BIN" ]; then
  echo "未找到 google-chrome 或 chromium" >&2
  exit 1
fi

nohup "$CHROME_BIN" \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --user-data-dir="$PROFILE_DIR" \
  --no-first-run \
  >"$ROOT_DIR/logs/chrome-cdp.log" 2>&1 &

echo "已启动专用调试 Chrome (仅监听本机 127.0.0.1:9222)"
echo "请在打开的窗口里登录一次你的 GPT / Gemini 网页账号，之后 AI 即可高准确率切换对话并输入。"
