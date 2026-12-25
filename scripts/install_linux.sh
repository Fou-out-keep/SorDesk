#!/usr/bin/env bash
# SorDesk AI — One-Line Ubuntu / Debian Linux Installer
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_linux.sh | bash
set -euo pipefail

VERSION="${SORDESK_VERSION:-v2.7.2}"
REPO_URL="${SORDESK_REPO_URL:-https://github.com/Fou-out-keep/SorDesk}"
INSTALL_DIR="${SORDESK_DIR:-$HOME/sordesk-ai}"

echo "============================================================"
echo "  SorDesk AI ${VERSION} — Ubuntu / Debian 一键安装"
echo "============================================================"

if [ ! -d "$INSTALL_DIR/.git" ]; then
  echo "[1/4] 克隆项目源码至 $INSTALL_DIR ..."
  git clone --depth 1 "$REPO_URL.git" "$INSTALL_DIR"
else
  echo "[1/4] 更新已有源码目录 $INSTALL_DIR ..."
  git -C "$INSTALL_DIR" pull --ff-only || true
fi

echo "[2/4] 安装 Python 虚拟环境与 250 MB 纯 CPU 零配置底座 ..."
bash "$INSTALL_DIR/scripts/setup.sh"

echo "[3/4] 下载并安装 SorDesk AI Linux 客户端 (.deb) ..."
DEB_NAME="sordesk-ai-${VERSION}-linux-amd64.deb"
DEB_URL="${REPO_URL}/releases/download/${VERSION}/${DEB_NAME}"
TMP_DEB="/tmp/${DEB_NAME}"
if curl -fL "$DEB_URL" -o "$TMP_DEB"; then
  sudo apt-get install -y "$TMP_DEB" || sudo dpkg -i "$TMP_DEB"
  rm -f "$TMP_DEB"
else
  echo "⚠️ 暂未从 Release 拉取到 $DEB_NAME，请手动从 ${REPO_URL}/releases 下载安装。"
fi

echo "[4/4] 注册并启动 systemd 用户后台引擎 (recommend-hub.service) ..."
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/recommend-hub.service" <<EOF
[Unit]
Description=SorDesk AI Voice & Desktop Control Hub
After=graphical-session.target xdg-desktop-portal.service network-online.target
PartOf=graphical-session.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
Environment=XDG_RUNTIME_DIR=%t
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus
Environment=WAYLAND_DISPLAY=wayland-0
Environment=DISPLAY=:0
Environment=XDG_SESSION_TYPE=wayland
Environment=ELECTRON_OZONE_PLATFORM_HINT=auto
Environment=HF_HOME=$INSTALL_DIR/data/models/hf_cache
Environment=HF_ENDPOINT=https://hf-mirror.com
ExecStart=$INSTALL_DIR/.venv/bin/python -m app.run_dual
Restart=always
RestartSec=3
TimeoutStopSec=5
StandardOutput=append:$INSTALL_DIR/logs/server.log
StandardError=append:$INSTALL_DIR/logs/server.log

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now recommend-hub.service

echo ""
echo "✅ SorDesk AI ${VERSION} 安装完成！"
echo "   下一步：打开桌面端 SorDesk AI → 左侧栏「SorDesk AI」→ 填入主大脑 API URL/Key 即可使用。"
