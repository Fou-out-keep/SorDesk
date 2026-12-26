#!/usr/bin/env bash
# SorDesk AI v4.1.0 — One-Line Ubuntu / Debian Linux Installer (100% Pure Rust Hub!)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_linux.sh | bash
set -euo pipefail

VERSION="${SORDESK_VERSION:-v4.1.0}"
REPO_URL="${SORDESK_REPO_URL:-https://github.com/Fou-out-keep/SorDesk}"
INSTALL_DIR="${SORDESK_DIR:-$HOME/sordesk-ai}"

echo "============================================================"
echo "  SorDesk AI ${VERSION} — Ubuntu / Debian Rust 原生一键安装"
echo "============================================================"

if [ ! -d "$INSTALL_DIR/.git" ]; then
  echo "[1/4] 克隆项目源码至 $INSTALL_DIR ..."
  git clone --depth 1 "$REPO_URL.git" "$INSTALL_DIR"
else
  echo "[1/4] 更新已有源码目录 $INSTALL_DIR ..."
  git -C "$INSTALL_DIR" pull --ff-only || true
fi

mkdir -p "$INSTALL_DIR/bin" "$INSTALL_DIR/logs" "$INSTALL_DIR/data"

echo "[2/4] 获取纯 Rust 主机中枢二进制 (sordesk-hub, ~10 MB) ..."
HUB_BIN="$INSTALL_DIR/bin/sordesk-hub"
HUB_URL="${REPO_URL}/releases/download/${VERSION}/sordesk-hub-${VERSION}-linux-amd64"
if curl -fL "$HUB_URL" -o "$HUB_BIN"; then
  chmod +x "$HUB_BIN"
elif command -v cargo >/dev/null 2>&1; then
  echo "    本地使用 Cargo 编译 Rust 原生中枢 ..."
  (cd "$INSTALL_DIR" && cargo build --release --bin sordesk-hub && cp target/release/sordesk-hub "$HUB_BIN")
else
  echo "⚠️ 未下载到预编译二进制且未安装 Rust，回退到 Python 底座安装 ..."
  bash "$INSTALL_DIR/scripts/setup.sh"
fi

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

EXEC_LINE="$INSTALL_DIR/.venv/bin/python -m app.run_dual"
if [ -x "$HUB_BIN" ]; then
  EXEC_LINE="$HUB_BIN"
fi

echo "[4/4] 注册并启动 systemd 用户后台引擎 (recommend-hub.service) ..."
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/recommend-hub.service" <<EOF
[Unit]
Description=SorDesk AI Native Rust Host Hub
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
Environment=SORDESK_ROOT=$INSTALL_DIR
ExecStart=$EXEC_LINE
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
echo "✅ SorDesk AI ${VERSION} (Rust 原生引擎) 安装完成！"
echo "   下一步：打开桌面端 SorDesk AI → 左侧栏「SorDesk AI」→ 填入主大脑 API URL/Key 即可使用。"
