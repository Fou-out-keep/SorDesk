#!/usr/bin/env bash
set -euo pipefail

echo "================================================================"
echo "  AMD 395 双通道远程控屏配置助手（Tailscale + HTTPS + 原生 RDP）"
echo "================================================================"
echo ""
echo "【第 1 步】安装并登录 Tailscale（需要 sudo 密码 + 浏览器扫码登录）"
if command -v tailscale >/dev/null 2>&1; then
  echo "  ✅ Tailscale 已安装：$(tailscale version | head -n 1)"
else
  echo "  执行以下命令安装："
  echo "    curl -fsSL https://tailscale.com/install.sh | sh"
  echo "    sudo tailscale up"
fi
echo ""
echo "【第 2 步】将本机 8770 智控台发布为 Tailscale HTTPS（手机麦克风录音必需 HTTPS！）"
echo "  先在 https://login.tailscale.com/admin/dns 开启 MagicDNS 与 HTTPS Certificates，然后执行："
echo "    sudo tailscale serve --bg http://127.0.0.1:8770"
echo "  完成后，在手机和 Windows 浏览器直接打开："
echo "    https://<你的主机名>.ts.net"
echo "  （手机 Chrome 点「添加到主屏幕」，即变身全屏 PWA 控屏 App）"
echo ""
echo "【第 3 步】可选高帧率双通道（不开 AI 时独立全屏手操）"
echo "  方案 A（最省事，系统已自带 gnome-remote-desktop 46.3）："
echo "    打开 Ubuntu「设置 -> 系统 -> 远程桌面」，开启「桌面共享」或「远程登录」。"
echo "    - Windows：自带「远程桌面连接 (mstsc)」输入本机 Tailscale IP (100.x.y.z)"
echo "    - 安卓手机：安装微软官方「Windows App」输入本机 Tailscale IP"
echo ""
echo "  方案 B（60~120fps 硬件 HEVC 极低延迟）："
echo "    安装 Sunshine（https://github.com/LizardByte/Sunshine/releases 下载 Ubuntu 24.04 .deb）"
echo "    Windows 与安卓均安装 Moonlight 客户端，直接填 Tailscale IP 连接。"
echo ""
if command -v tailscale >/dev/null 2>&1; then
  echo "当前 Tailscale 状态："
  tailscale status || true
fi
