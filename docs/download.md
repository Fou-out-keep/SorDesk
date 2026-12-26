# ⬇️ SorDesk AI 下载中心 (v4.1.0)

> 💡 也可直接打开 **[自动识别系统的交互式下载页 (`docs/index.html`)](index.html)**，或访问 **[GitHub Releases 发布页](https://github.com/Fou-out-keep/SorDesk/releases/latest)** 获取最新全平台构建包。

---

## 1. 全平台安装包总览

| 平台 | 架构 | 文件名 | 说明 | 直接下载 |
| :--- | :--- | :--- | :--- | :--- |
| **Android 手机端** | ARM64 (`arm64-v8a`) | `sordesk-ai-v4.1.0-android-arm64.apk` | 含微信手感按住说话、免提连麦、极速运维卡、会话内远程终端与远程配置主机模型 | [下载 APK](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-android-arm64.apk) |
| **Windows 10 / 11** | x64 (`amd64`) | `sordesk-ai-v4.1.0-windows-x64-setup.exe` | **一体化安装向导**：内置 SorDesk AI 桌面端 + 虚拟显示器驱动 + **100% 纯 Rust `sordesk-hub.exe`** + 开机自启（零 Python 依赖） | [下载 Windows 安装包](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-windows-x64-setup.exe) |
| **Linux (Ubuntu / Debian)** | x64 (`amd64`) | `sordesk-ai-v4.1.0-linux-amd64.deb` | **一体化 DEB 安装包**：原生桌面客户端 + 内置纯 Rust `sordesk-hub`（Wayland Portal + Mutter 隐私息屏 + DRM/VKMS 无头虚拟屏） | [下载 Linux DEB](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-linux-amd64.deb) |
| **独立主机引擎 (Windows)** | x64 (`amd64`) | `sordesk-hub-v4.1.0-windows-x64.exe` | 仅升级/独立部署纯 Rust 主机 AI 控屏引擎单二进制 | [下载 Windows Hub](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-hub-v4.1.0-windows-x64.exe) |
| **独立主机引擎 (Linux)** | x64 (`amd64`) | `sordesk-hub-v4.1.0-linux-amd64` | 仅升级/独立部署纯 Rust 主机 AI 控屏引擎单二进制 | [下载 Linux Hub](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-hub-v4.1.0-linux-amd64) |
| **完整性校验** | 全平台 | `SHA256SUMS.txt` | 所有安装包的 SHA-256 完整性校验值 | [查看 SHA256SUMS](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/SHA256SUMS.txt) |

---

## 2. 各平台极速安装指南

### 📱 Android 手机端（控制端）

1. 下载 [`sordesk-ai-v4.1.0-android-arm64.apk`](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-android-arm64.apk) 并点击安装（首次安装允许“未知来源应用”）。
2. 如已安装旧版且签名不同，先卸载旧版再安装；相同签名直接覆盖即可。
3. 电脑端也可以通过 ADB 安装：
   ```bash
   adb install -r sordesk-ai-v4.1.0-android-arm64.apk
   ```

---

### 🪟 Windows 10 / 11（被控主机 / 桌面控制端）

**方式 A：图形化安装向导（推荐）**  
直接下载并双击运行 [`sordesk-ai-v4.1.0-windows-x64-setup.exe`](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-windows-x64-setup.exe)，下一步即可完成安装（内置纯 Rust 原生中枢 `sordesk-hub.exe` 与虚拟显示器驱动，零 Python 依赖）。

**方式 B：PowerShell 一键安装命令**
```powershell
irm https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_windows.ps1 | iex
```

**无头虚拟显示器（可选）**：如需在拔掉物理显示器时继续远程控制，以管理员身份运行：
```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_windows_virtual_display.ps1
```

---

### 🐧 Linux Ubuntu 22.04 / 24.04 / Debian（被控主机 / 桌面控制端）

**方式 A：终端一键安装（自动部署 DEB 客户端 + 纯 Rust `sordesk-hub` + systemd 自启）**
```bash
curl -fsSL https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_linux.sh | bash
```

**方式 B：手动安装 DEB 包**
```bash
sudo apt install -y ./sordesk-ai-v4.1.0-linux-amd64.deb
```

**无头虚拟显示器（无物理显示器也能连接）**：
```bash
# 1) 查看当前显卡接口、vkms 与无头开机自启就绪状态
bash scripts/enable_linux_virtual_display.sh --status

# 2) 【最推荐 · 硬件 GPU 加速】强制启用空闲 HDMI/DP 口作为 1080p 虚拟显示器（支持重启后无显示器直连）
sudo bash scripts/enable_linux_virtual_display.sh --drm-force

# 3) 【免重启热启用】立刻加载内核 vkms 虚拟显示器并设为开机自启
sudo bash scripts/enable_linux_virtual_display.sh --vkms --persist
```

---

## 3. 内置纯 CPU 零配置 ONNX 底座说明（由 Rust `ort` 原生驱动）

所有基础能力 0% 显存占用、无需独立显卡，开箱即用：

| 组件 | 体积 | 实测耗时 (Rust CPU) | 作用 |
| :--- | :---: | :---: | :--- |
| **Silero VAD v5** | ~2 MB | `< 1 ms` | 实时人声活动检测，毫秒级语音插话打断 |
| **Pipecat Smart Turn v3.2** | ~8 MB | `~15 ms` | 语调级语义判停，思考停顿不误切句 |
| **PP-OCRv6 Small (8×6 分块增量)** | ~30 MB | **`7–41 ms` (局部变化)** | 全屏文字极速精准定位（内嵌 18,710 字典） |
| **SenseVoice-Small (0.23B int8)** | ~230 MB | **`40–57 ms`** | 中英粤日韩多语种纯 CPU 保底语音识别 |

---

## 4. 完整性校验 (SHA-256)

Linux / macOS：
```bash
sha256sum -c SHA256SUMS.txt
```

Windows (PowerShell)：
```powershell
Get-FileHash .\sordesk-ai-v4.1.0-windows-x64-setup.exe -Algorithm SHA256
```

---

<p align="center">
  <a href="../README.md">← 返回首页</a> · <a href="architecture.md">查看系统架构 →</a>
</p>
