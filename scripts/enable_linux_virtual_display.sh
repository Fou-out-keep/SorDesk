#!/usr/bin/env bash
# SorDesk AI — Enable Linux Headless Virtual Display (kernel VKMS)
# Allows remote desktop control + privacy screen even with no physical HDMI/DP monitor attached.
# Usage:
#   bash scripts/enable_linux_virtual_display.sh           # enable for current boot
#   bash scripts/enable_linux_virtual_display.sh --persist # also auto-load on reboot
set -euo pipefail

PERSIST=0
if [[ "${1:-}" == "--persist" ]]; then
  PERSIST=1
fi

echo "============================================================"
echo "  SorDesk AI — Linux 虚拟显示器 (VKMS) 配置向导"
echo "============================================================"

if [[ -d /sys/module/vkms ]]; then
  echo "✅ vkms 虚拟显示内核模块已加载。"
else
  if ! modinfo vkms >/dev/null 2>&1; then
    echo "❌ 当前内核 ($(uname -r)) 未包含 vkms 模块，请升级至标准 Ubuntu/Debian generic 内核。"
    exit 1
  fi
  echo "[1/2] 正在加载内核 vkms 虚拟显示器模块 (需要 sudo 权限) ..."
  sudo modprobe vkms
  echo "✅ vkms 加载成功！"
fi

if [[ "$PERSIST" -eq 1 ]]; then
  echo "[2/2] 写入开机自启配置 /etc/modules-load.d/sordesk-vkms.conf ..."
  echo "vkms" | sudo tee /etc/modules-load.d/sordesk-vkms.conf >/dev/null
  echo "✅ 已配置开机自动加载虚拟显示器。"
fi

echo ""
echo "当前已连接的 DRM 显示输出："
for f in /sys/class/drm/card*-*/status; do
  [[ -e "$f" ]] || continue
  st="$(cat "$f" 2>/dev/null || true)"
  if [[ "$st" == "connected" ]]; then
    echo "  • $(basename "$(dirname "$f")") : $st"
  fi
done

echo ""
echo "提示：开启虚拟显示器后，在 GNOME「设置 -> 显示器」可将其设为独立扩展屏或无头主屏，"
echo "      搭配 SorDesk AI 手机端「隐私屏」按钮即可在关闭实体显示器时流畅远程操作。"
