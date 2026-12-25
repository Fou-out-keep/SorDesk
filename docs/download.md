# ⬇️ SorDesk AI 下载中心 (v2.9.0)

> 💡 也可直接打开 **[自动识别系统的交互式下载页 (`docs/index.html`)](index.html)**，或访问 **[GitHub Releases 发布页](https://github.com/Fou-out-keep/SorDesk/releases)** 获取全部历史版本。

---

## 1. 全平台安装包总览

| 平台 | 架构 | 文件名 | 说明 | 下载入口 |
| :--- | :--- | :--- | :--- | :--- |
| **Android 手机端** | ARM64 (`arm64-v8a`) | `sordesk-ai-v2.9.0-android-arm64.apk` | 含微信手感按住说话、免提直连、极速运维卡、会话内远程终端与远程配置主机模型 | [下载 APK](https://github.com/Fou-out-keep/SorDesk/releases/download/v2.9.0/sordesk-ai-v2.9.0-android-arm64.apk) |
| **Windows 10 / 11** | x64 (`amd64`) | `sordesk-ai-v2.9.0-windows-x64-setup.exe` | **一体化安装向导**：内置 SorDesk AI 桌面端 + **100% 纯 Rust `sordesk-hub.exe`** + 开机自启（零 Python 依赖） | [下载 EXE](https://github.com/Fou-out-keep/SorDesk/releases/download/v2.9.0/sordesk-ai-v2.9.0-windows-x64-setup.exe) |
| **Linux (Ubuntu / Debian)** | x64 (`amd64`) | `sordesk-ai-v2.9.0-linux-amd64.deb` + `sordesk-hub-v2.9.0-linux-amd64` | 原生桌面客户端 + ~13 MB 纯 Rust 主机中枢（Wayland Portal + Mutter 隐私息屏 + VKMS） | [下载 DEB](https://github.com/Fou-out-keep/SorDesk/releases/download/v2.9.0/sordesk-ai-v2.9.0-linux-amd64.deb) |
| **校验文件** | 全平台 | `SHA256SUMS.txt` | 所有安装包的 SHA-256 完整性校验值 | [查看校验值](https://github.com/Fou-out-keep/SorDesk/releases/download/v2.9.0/SHA256SUMS.txt) |

---

## 2. 各平台极速安装指南

### 📱 Android 手机端（控制端）

1. 下载 `sordesk-ai-v2.9.0-android-arm64.apk` 并点击安装（首次安装允许“未知来源应用”）。
2. 如已安装旧版（v2.x），直接覆盖安装即可无缝升级，已保存的设备列表与密码不会丢失。
3. 电脑端也可以通过 ADB 安装：
   ```bash
   adb install -r sordesk-ai-v2.9.0-android-arm64.apk
   ```

---

### 🪟 Windows 10 / 11（被控主机 / 桌面控制端）

**方式 A：图形化安装向导（推荐）**  
直接下载并双击运行 `sordesk-ai-v2.9.0-windows-x64-setup.exe`，下一步即可完成安装（纯 Rust 原生中枢，零 Python 依赖）。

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

**方式 A：终端一键安装（自动部署纯 Rust `sordesk-hub` + DEB 客户端 + systemd 自启）**
```bash
curl -fsSL https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_linux.sh | bash
```

**方式 B：手动安装 DEB 包**
```bash
sudo apt install -y ./sordesk-ai-v2.9.0-linux-amd64.deb
```

**无头虚拟显示器（可选）**：启用 Linux 内核 `vkms` 虚拟显示器（配合隐私息屏使用）：
```bash
bash scripts/enable_linux_virtual_display.sh --persist
```

---

## 3. 内置纯 CPU 零配置 ONNX 底座说明（由 Rust `ort` 原生驱动）

所有基础能力 0% 显存占用、无需独立显卡，开箱即用：

| 组件 | 体积 | 实测耗时 (Rust CPU) | 作用 |
| :--- | :---: | :---: | :--- |
| **Silero VAD v5** | ~2 MB | `< 1 ms` | 实时人声活动检测，毫秒级语音插话打断 |
| **Pipecat Smart Turn v3.2** | ~8 MB | `~15 ms` | 语调级语义判停，思考停顿不误切句 |
| **PP-OCRv6 Small** | ~30 MB | `~200 ms` | 全屏文字极速精准定位（内嵌 18,710 字典） |
| **SenseVoice-Small (0.23B int8)** | ~230 MB | **`40–57 ms`** | 中英粤日韩多语种纯 CPU 保底语音识别 |

---

## 4. 完整性校验 (SHA-256)

Linux / macOS：
```bash
sha256sum -c SHA256SUMS.txt
```

Windows (PowerShell)：
```powershell
Get-FileHash .\sordesk-ai-v2.9.0-windows-x64-setup.exe -Algorithm SHA256
```

---

<p align="center">
  <a href="../README.md">← 返回首页</a> · <a href="architecture.md">查看系统架构 →</a>
</p>
