<p align="center">
  <img src="docs/assets/hero-banner.png" alt="SorDesk AI — AI 原生跨平台远程桌面与控屏引擎" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/Fou-out-keep/SorDesk/releases/latest"><img src="https://img.shields.io/badge/Version-v4.1.0-0ea5e9?style=for-the-badge" alt="Version v4.1.0" /></a>
  <a href="crates/"><img src="https://img.shields.io/badge/Host%20Hub-100%25%20Pure%20Rust-f97316?style=for-the-badge" alt="100% Pure Rust Host Hub" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0-10b981?style=for-the-badge" alt="AGPL-3.0" /></a>
  <a href="docs/download.md"><img src="https://img.shields.io/badge/Platform-Android%20%7C%20Windows%20%7C%20Linux-6366f1?style=for-the-badge" alt="Platforms" /></a>
  <a href="NOTICE"><img src="https://img.shields.io/badge/Based%20on-RustDesk%201.5.5-1e293b?style=for-the-badge" alt="Based on RustDesk 1.5.5" /></a>
</p>

<p align="center">
  <strong>
    <a href="docs/download.md">⬇️ 立即下载（下载中心）</a>
    &nbsp;&nbsp;·&nbsp;&nbsp;
    <a href="https://github.com/Fou-out-keep/SorDesk/releases">📦 GitHub Releases</a>
    &nbsp;&nbsp;·&nbsp;&nbsp;
    <a href="docs/architecture.md">🏗️ 系统架构与性能</a>
    &nbsp;&nbsp;·&nbsp;&nbsp;
    <a href="docs/development.md">🛠️ 源码构建与二次开发</a>
  </strong>
</p>

---

**SorDesk AI** 是基于开源 [RustDesk 1.5.5](https://github.com/rustdesk/rustdesk)（AGPL-3.0）深度打造的 **AI 原生跨平台远程桌面与极速运维客户端**。无需暴露公网端口、无需折腾网页后台，安装后在手机上动口就能精准操控家里的 Linux / Windows 电脑，并支持一键查显存、进远程终端、隐私息屏与 TCP 端口隧道。

<p align="center">
  <img src="docs/assets/showcase.png" alt="SorDesk AI 桌面端与手机端界面预览" width="100%" />
</p>

---

## 🦀 v4.0 100% 纯 Rust 原生主机引擎 (`crates/`)

SorDesk AI 现已将主机 AI 中枢、桌控驱动、剪贴板、8×6 分块增量视觉/OCR、OpenDive 边说边决策、PTC 批量轨迹规划及 31 项工具**全面重构为纯 Rust 6-Crate Workspace**（`sordesk-protocol` / `sordesk-platform` / `sordesk-vision` / `sordesk-agent` / `sordesk-hub` / `sordesk-eval`），彻底告别 1.1 GB Python 虚拟环境：

| 实测指标（同机 AMD Linux 实测） | 旧 Python 引擎 (`app/`) | **v4.0 纯 Rust 引擎 (`sordesk-hub`)** | 提升 |
| :--- | :---: | :---: | :---: |
| **可执行产物体积** | `~1.1 GB` (`.venv`) | **`~10 MB` 单二进制** | **110× 精简** |
| **内置 CPU SenseVoice-Small (0.23B) 识别** | `~100 ms` (`sherpa-onnx`) | **`40–57 ms`（纯 Rust `rustfft` + `ort`）** | **2.5× 提速** |
| **实时硬件遥测 `/api/ops/telemetry`** | `3.62 ms` | **`0.76 ms`（零子进程 `sysfs`/`zbus`）** | **4.7× 提速** |
| **桌面捕获与键鼠注入** | PyGObject / Python mss | **纯 Rust `zbus` Wayland Portal + PipeWire / Win32 GDI + `SendInput` + `arboard`** | **零 Python 依赖** |
| **内置工具与插件生态** | 单文件硬编码 | **31 项内置工具 + `playbooks/*.toml` + 双向 MCP JSON-RPC 2.0** | **热插拔扩展** |

---

## ⚡ 立即获取安装包

> 不知道该下哪个？直接前往 **[⬇️ 全平台下载中心](docs/download.md)** 或打开 **[🌐 自动识别系统下载页 (`docs/index.html`)](docs/index.html)**。

| 平台 | 推荐安装包 | 快速安装 / 直接下载 |
| :--- | :--- | :--- |
| **Android 手机端** | `sordesk-ai-v4.1.0-android-arm64.apk` | [直接下载 APK](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-android-arm64.apk)（安装即用） |
| **Windows 10 / 11** | `sordesk-ai-v4.1.0-windows-x64-setup.exe` | [直接下载集成安装包 (.exe)](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-windows-x64-setup.exe) 或 PowerShell 一键安装：<br>`irm https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_windows.ps1 \| iex` |
| **Linux (Ubuntu / Debian)** | `sordesk-ai-v4.1.0-linux-amd64.deb` | [直接下载 DEB 包](https://github.com/Fou-out-keep/SorDesk/releases/download/v4.1.0/sordesk-ai-v4.1.0-linux-amd64.deb) 或终端一键安装：<br>`curl -fsSL https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_linux.sh \| bash` |

---

## ✨ 核心亮点

<table>
  <tr>
    <td width="50%">
      <h3>🎙️ 语音控屏 · 微信手感 & 免提直连</h3>
      <ul>
        <li><strong>按住说话（0ms 响应）</strong>：原指针监听，松开发送、上滑取消，带实时声波 HUD</li>
        <li><strong>免提全双工连麦</strong>：内置 Silero VAD v5 + Pipecat Smart Turn v3.2 语调判停，随时开口插话打断</li>
        <li><strong>像素级 4 级控屏</strong>：Chrome CDP DOM → 系统无障碍树 (UIA/AT-SPI) → 内置 PP-OCRv6 → 视觉定位兜底</li>
      </ul>
    </td>
    <td width="50%">
      <h3>⚡ 手机端极速运维 & 隐私屏 / 虚拟屏</h3>
      <ul>
        <li><strong>&lt;25ms 0-LLM 运维卡</strong>：抽屉顶部一键查看 AMD/NVIDIA 显存与温度、内存、磁盘、控屏状态</li>
        <li><strong>本地隐私息屏</strong>：Linux (GNOME Mutter) & Windows 一键关闭实体显示器，远程操作不中断</li>
        <li><strong>无头虚拟显示器</strong>：提供 Linux <code>vkms</code> 与 Windows <code>IDD</code> 一键启用脚本，无物理显示器也能控屏</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h3>💻 原生远程终端 & TCP 端口隧道</h3>
      <ul>
        <li><strong>会话内直开终端</strong>：手机控屏界面一键弹出加密 Bash / PowerShell / CMD 命令行，免开 SSH 22 端口</li>
        <li><strong>TCP 加密隧道</strong>：桌面端右键设备卡片即可将远端 SSH、KllmQ / Ollama 大模型端口加密映射到本机</li>
        <li><strong>零额外端口暴露</strong>：所有 AI 语音、控制、配置流量复用 RustDesk 端到端加密通道，本机仅监听 <code>127.0.0.1</code></li>
      </ul>
    </td>
    <td width="50%">
      <h3>🔌 开箱即用 · 任意大模型即插即用</h3>
      <ul>
        <li><strong>内置 250 MB 纯 CPU 底座</strong>：SenseVoice-Small (0.23B) + PP-OCRv6 Small + Smart Turn，0 显存占用</li>
        <li><strong>单源配置实时同步</strong>：只需在电脑端或手机端填入任意 OpenAI 兼容主大脑 URL/Key（Ollama / LM Studio / 百炼 / OpenAI / 聚合网关）</li>
        <li><strong>纯净专注</strong>：已移除商业 Pro 账号弹窗与官方覆盖更新提示，专注个人私有自托管体验</li>
      </ul>
    </td>
  </tr>
</table>

---

## 🚀 3 步快速上手

1. **安装客户端与主机引擎**：在被控电脑（Windows / Linux）与手机（Android）安装 [SorDesk AI v4.1.0](docs/download.md)。
2. **填入一个大模型 API**：打开电脑端左侧栏 **「SorDesk AI」**（或手机连上后点 AI 抽屉右上角配置图标），选择预设（Ollama / LM Studio / 阿里云百炼 / OpenAI / 自定义网关）填入 Base URL 与 Key，点击 **「测试」** 通过后保存。
3. **开始控屏与运维**：在手机端连接电脑，点击底部栏 ✦ 图标或悬浮球——直接**按住说话**、点绿色电话**免提连麦**，或点击顶部快捷栏**一键看显存 / 进终端 / 开隐私屏**。

---

## 📚 详细文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| **[⬇️ 下载中心 (`docs/download.md`)](docs/download.md)** | 全平台安装包直链、一键安装命令、250 MB 离线 CPU 底座包与 SHA-256 校验 |
| **[🌐 交互式下载页 (`docs/index.html`)](docs/index.html)** | 自动识别访问者操作系统（Android / Windows / Linux）并高亮推荐下载按钮（支持 Gitee / GitHub Pages） |
| **[🏗️ 系统架构 (`docs/architecture.md`)](docs/architecture.md)** | 端到端加密架构图、4 级控屏路由原理、隐私屏/虚拟显示器机制与实测延迟数据 |
| **[🛠️ 开发与构建 (`docs/development.md`)](docs/development.md)** | 基于上游 RustDesk 1.5.5 源码补丁重建 APK / DEB / EXE、自动化测试套件与 CI/CD 发布指南 |

---

## 📄 开源协议与致谢

本项目遵循 **[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)** 开源发布。  
桌面与移动端核心远程协议与框架基于开源项目 **[RustDesk](https://github.com/rustdesk/rustdesk) (v1.5.5)** 构建，详见 [NOTICE](NOTICE) 与完整源码补丁目录 [`rustdesk-ai-overlay/`](rustdesk-ai-overlay/)。
