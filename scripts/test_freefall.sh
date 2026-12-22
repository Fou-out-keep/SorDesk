#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="$ROOT_DIR/tools/freefall/Freefall-linux-x86_64.AppImage"

if [ ! -x "$APP" ]; then
  echo "未找到 Freefall AppImage: $APP" >&2
  exit 1
fi

echo "=== 1. 运行 Freefall 离线模拟桌面自检 (dry-run) ==="
"$APP" brain --provider fake:demo --decider local >"$ROOT_DIR/logs/freefall-demo-brain.log" 2>&1 &
BRAIN_PID=$!
trap 'kill "$BRAIN_PID" 2>/dev/null || true' EXIT

sleep 2.2
"$APP" client --fake --mode dry-run --yes --text "hi"
echo "=== 自检完成 ==="
