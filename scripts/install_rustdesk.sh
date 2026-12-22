#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUSTDESK_DEB="$ROOT_DIR/tools/rustdesk/rustdesk-1.5.5-x86_64.deb"

echo "=== 可选安装开源版 ToDesk: RustDesk 1.5.5 ==="
if [ ! -f "$RUSTDESK_DEB" ]; then
  echo "未找到安装包: $RUSTDESK_DEB" >&2
  exit 1
fi
sudo apt install -y "$RUSTDESK_DEB"
echo "安装完成！打开 RustDesk -> 设置 -> 安全 -> 开启「允许直接 IP 访问」，手机/Windows 端直接输入 Tailscale IP (100.64.100.68) 即可免中转直连。"
