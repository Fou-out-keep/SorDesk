#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUNSHINE_DEB="$ROOT_DIR/tools/sunshine/sunshine_ubuntu24.04_amd64.deb"

echo "====================================================================="
echo "  方案 1 一键部署向导：Tailscale + 专业远控 (Sunshine/RDP) + 语音遥控"
echo "====================================================================="
echo ""
echo "将按顺序完成："
echo "  1) 安装并登录 Tailscale（加密 P2P 内网，免公网 IP）"
echo "  2) 通过 Tailscale Serve 将 8770 语音遥控台发布为 HTTPS（解锁手机麦克风）"
echo "  3) 可选安装已下载好的 Sunshine 硬件 HEVC 远控服务端（供手机/Win Moonlight 连接）"
echo "  4) 如需同局域网直接访问 8770，顺手放行本地 Wi-Fi 防火墙"
echo ""

if [ "${1:-}" != "--apply" ]; then
  echo "预览模式：确认要执行以上 sudo 安装步骤，请运行："
  echo "  bash $0 --apply"
  echo ""
  echo "或者你也可以手动逐行执行："
  echo "  # 1. 安装并登录 Tailscale"
  echo "  curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up"
  echo "  # 2. 发布 8770 为 HTTPS（需在 Tailscale 控制台 DNS 页开启 MagicDNS + HTTPS）"
  echo "  sudo tailscale serve --bg http://127.0.0.1:8770"
  echo "  # 3. 安装 Sunshine（已预先下载到 recommend/tools/sunshine/）"
  echo "  sudo apt install -y \"$SUNSHINE_DEB\""
  echo "  systemctl --user enable --now sunshine"
  echo "  # 4. 放行局域网 8770（如只在 Tailscale 内用则无需放行）"
  echo "  sudo ufw allow in on wlp195s0 to any port 8770 proto tcp"
  exit 0
fi

# Step 1: Tailscale
if ! command -v tailscale >/dev/null 2>&1; then
  echo "[1/4] 正在安装 Tailscale..."
  curl -fsSL https://tailscale.com/install.sh | sh
else
  echo "[1/4] Tailscale 已安装，跳过下载"
fi
echo "请按提示完成 Tailscale 登录授权（如果已登录会直接跳过）："
sudo tailscale up

# Step 2: Tailscale Serve HTTPS -> 8770
echo "[2/4] 配置 Tailscale Serve HTTPS -> 127.0.0.1:8770..."
sudo tailscale serve --bg http://127.0.0.1:8770 || echo "提示：请确认已在 https://login.tailscale.com/admin/dns 开启 HTTPS Certificates 后再重试本行。"

# Step 3: Sunshine (pre-downloaded in recommend/tools/sunshine/)
if ! command -v sunshine >/dev/null 2>&1 && [ -f "$SUNSHINE_DEB" ]; then
  echo "[3/4] 正在安装已下载的 Sunshine Ubuntu 24.04 硬件串流服务端..."
  sudo apt install -y "$SUNSHINE_DEB"
  # Allow Wayland KMS capture on AMD Radeon 8060S
  SUN_BIN="$(readlink -f "$(command -v sunshine)")"
  sudo setcap cap_sys_admin+p "$SUN_BIN" || true
  systemctl --user enable --now sunshine || true
  echo "Sunshine 控制台地址：https://127.0.0.1:47990（首次打开设置账号密码后，手机/Win 用 Moonlight 配对）"
else
  echo "[3/4] Sunshine 已安装或包不存在，跳过"
fi

# Step 4: Allow LAN 8770/8771 and tailscale0 interface in ufw
echo "[4/4] 放行局域网 8770/8771 与 Tailscale 虚拟网卡防火墙..."
sudo ufw allow in on wlp195s0 to any port 8770 proto tcp || true
sudo ufw allow in on wlp195s0 to any port 8771 proto tcp || true
sudo ufw allow in on tailscale0 || true

echo ""
echo "====================================================================="
echo "配置完成！当前连接信息："
tailscale ip -4 2>/dev/null | sed 's/^/  Tailscale IP (Moonlight / RDP 填这个): /' || true
echo "  语音遥控台口令: $(cat "$ROOT_DIR/data/auth_token.txt" 2>/dev/null || echo '-')"
echo "====================================================================="
