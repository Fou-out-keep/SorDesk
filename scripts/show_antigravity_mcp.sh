#!/usr/bin/env bash
set -euo pipefail
# Print the exact Antigravity MCP configuration for registering amd395-desktop-ctl
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MCP_BIN="$ROOT_DIR/scripts/desktop_mcp.sh"

cat <<EOF
在 Antigravity（反重力）中接入整机控制 MCP Server 的配置：

方法 1：在 Antigravity 左侧栏 -> Customizations -> MCP Servers -> Add Server (stdio)
  Name:    amd395-desktop
  Command: $MCP_BIN

方法 2：如果安装了 Antigravity CLI (agy)，终端执行一行即可注册：
  agy mcp add amd395-desktop -- "$MCP_BIN"

注册完成后，在反重力开启 Voice Mode (Gemini Live) 或任意对话，即可直接调用：
  desktop_screenshot / desktop_click / desktop_ocr_click / desktop_type /
  desktop_hotkey / open_vscode / chrome_switch_and_click / chrome_send_text / freefall_execute
EOF
