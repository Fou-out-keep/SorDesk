#!/usr/bin/env bash
set -euo pipefail

if command -v systemctl >/dev/null 2>&1 && systemctl --user is-active --quiet recommend-hub.service 2>/dev/null; then
  systemctl --user stop recommend-hub.service
  echo "已停止 systemd 服务 recommend-hub.service"
fi

pkill -f "sordesk-hub" 2>/dev/null || true
echo "SorDesk AI Host Hub 已停止"
