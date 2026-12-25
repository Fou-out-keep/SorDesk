# Recommend v2.6 — 一体化跨平台远程控屏与 AI 语音操控框架

> **一台手机，一个 App，同时搞定 60fps 低延迟远控 + 远程终端/TCP 端口隧道 + 免提自然语音控全机 + 人工随时接管。**  
> 将开源 **RustDesk 1.5.5** 端到端加密远控与「**内置零配置纯 CPU 底座 + 统一外部 OpenAI 兼容 API（主大脑 / 语音 / 图标定位）**」深度融合成单一原生软件：默认隐藏商业版「登录」与官方覆盖更新弹窗、默认仅监听 `127.0.0.1:8770` 本机回环、绝不私自拉起或强杀本机 GPU 进程；**完整支持 Linux (GNOME Wayland) 与 Windows 10/11 (DXGI + SendInput + UIA)**，既可 100% 离线连本地模型（Ollama / LM Studio / vLLM / llama.cpp / 聚合网关），也可直连任意云端 API（阿里云百炼 / OpenAI / 硅基流动 / Gemini）。

---

## 核心优势

| 痛点 | 传统方案 | Recommend v2.6 解决方案 |
| :--- | :--- | :--- |
| **软件割裂、界面冗余** | 远控和 AI 控屏分离，原版还带商业版登录和覆盖更新提示 | **单一原生定制客户端**：隐藏无用的 Pro 登录与官方覆盖更新弹窗，界面贴合浅色/深色主题，旧版网页台默认关闭（`ENABLE_WEB_UI=false`） |
| **配置冲突、手机与电脑不同步** | 手机存一套 URL、电脑存另一套，切设备就失效 | **单一事实源（Single Source of Truth）**：模型配置统一存在被控电脑，手机通过 `__RDAI__` 加密信道实时读写并即时生效 |
| **端口暴露风险** | 后台服务监听 `0.0.0.0` 易遭公网扫描 | **仅监听 `127.0.0.1:8770` 本机回环** + 零额外端口复用 RustDesk 端到端加密隧道；同时支持 RustDesk 原生 **远程终端 (CMD/Bash)** 与 **TCP 端口隧道（免公网映射 SSH / 本地引擎端口）** |
| **语音截断 & 英文项目名听错** | 固定静音 900ms 瞎切句；纯 ASR 不认识本地项目目录名 | **Silero VAD v5 + Smart Turn v3.2 语调判停** + **开口瞬间非阻塞视觉预热** + **零硬编码工作区热词与路径词典** + **SSE 流式进度条秒推** |
| **AI 瞎点、视频进度拖不准** | 盲目猜坐标点击隐藏进度条，卡死在 10 步循环 | **专用 `desktop_video_seek`（CDP 15ms 直跳 / OCR 校准连按）** + **屏外 3 级寻路（应用内搜索 / 本地滚屏找目标）** + **连续盲点熔断** + **160ms 语音插话防死锁急停** |
| **仅限 Linux / 打包困难** | 强绑定 Wayland、别人装不上 | **Linux + Windows 10/11 双平台原生驱动**（Wayland Portal + 单线程 AT-SPI / DXGI + SendInput + COM UIA）+ **GitHub Actions 三端自动编译发布** |

---

## 系统架构

```mermaid
flowchart LR
    Phone["📱 手机 / 电脑客户端\nRustDesk AI v2.6\n(原生 Light/Dark UI · 60fps 远控 · 0ms 按住说话 · 免提直连)"]

    subgraph Tunnel["🔒 RustDesk 原生端到端加密信道 (0 额外端口 · P2P / 自建中继通用)"]
        Proto["__RDAI__: / __RDAI_EVT__:\n语音分片 · 16kHz PCM 流 · 远程读写主机配置 · 实时插话 · 歧义反问"]
    end

    subgraph Hub["🖥️ 主机端 Recommend AI 引擎 v2.6 (127.0.0.1 仅本机回环 · 0 GPU 子进程 · Linux/Windows)"]
        subgraph Base["第 1 层：内置零配置纯 CPU 底座 (~270 MB · 0% GPU · 随包即用)"]
            VAD["Silero VAD v5 + Smart Turn v3.2\n(10 MB · 语调判停 & 插话检测)"]
            ATSPI["Linux AT-SPI 原生控件树\n(8–35 ms · 65ms 硬超时 · 原生按钮直读)"]
            OCR["RapidOCR PP-OCRv6 Small\n(29.7 MB · 4并发+增量框缓存 · 热帧 ~222ms)"]
            SV["SenseVoice-Small\n(0.23B / 230 MB · 默认内置语音保底)"]
            WS["UniversalWorkspaceIndex\n(零硬编码扫描 $HOME 与 IDE 最近项目)"]
        end

        subgraph Pluggable["第 2 层：统一外部 OpenAI 兼容 API (URL + Key + Model，支持同网关复用)"]
            LLM["① 主大脑 VLM [唯一必填]\nOllama / LM Studio / vLLM / 阿里云百炼 / OpenAI / 聚合网关"]
            ASR["② 高精度 ASR [可选]\n全留空用内置 CPU SenseVoice；只填模型名自动复用主大脑网关；也可独立接硅基流动 / Whisper"]
            GUI["③ 无文字图标定位 [可选]\n全留空用主大脑看图定位；只填模型名自动复用主大脑网关；也可接独立 MAI-UI / UI-TARS"]
        end

        subgraph Exec["4 级精准控屏执行层"]
            E1["1. Chrome CDP 网页 DOM 精准接管 (<20ms)"]
            E2["2. Linux AT-SPI 原生控件树直点 (8–35ms)"]
            E3["3. 内置 PP-OCRv6 Small 文字像素居中点击 (冷帧 452ms / 热帧 222ms)"]
            E4["4. 外部 MAI-UI-8B 无文字图标精确定位 / Wayland Portal 键鼠注入"]
        end
    end

    Phone <--> Proto <--> Hub
    VAD --> ASR
    WS --> ASR
    WS --> LLM
    OCR --> LLM
    ASR --> LLM
    SV -.默认保底.-> ASR
    LLM --> GUI
    LLM --> Exec
```

---

## 各平台安装包下载与一键安装

> **源码仓库**：`https://gitee.com/keep__out/recommend`  
> **Release 发布页**：`https://gitee.com/keep__out/recommend/releases/tag/v2.6.0`  
> **分发规范**：Git 仓库仅存轻量源码与构建脚本（不把大体积安装包提交进 Git 历史）；成品安装包统一托管在 Releases，并可通过 `.github/workflows/release.yml` 推送 `v*` 标签自动并行编译发布三端安装包。

### 平台支持与安装包总览（`v2.6.0`）

| 适用环境 / 角色 | 文件名 | 状态 | 说明 |
| :--- | :--- | :---: | :--- |
| **Android 手机控制端**（ARM64） | `rustdesk-ai-v2.6.0-android-arm64.apk` | ✅ 已打包 | 隐藏多余 Pro 登录与官方更新弹窗；支持 0ms 按住说话、免提连麦、远程终端与文件传输 |
| **Ubuntu / Debian Linux 主机 & 控制端**（x86_64） | `rustdesk-ai-v2.6.0-linux-amd64.deb` | ✅ 已打包 | 首页原生「AI 控屏」入口、自动拉起 `recommend-hub`、Wayland Portal 10fps + 单线程 AT-SPI |
| **Windows 10/11 主机 & 控制端**（x64） | `recommend-ai-v2.6.0-windows-x64-setup.exe` | ✅ 已适配源码与 CI 打包 | 内置便携 Python + DXGI 10fps + Win32 SendInput + UIA 控件树 + 开机自启（推 Tag 由 GitHub Actions 自动出包，或在 Windows 运行 `scripts/build_windows_bundle.ps1` + Inno Setup） |
| **离线纯 CPU 底座模型包**（全平台通用） | `recommend-base-models-v2.3.0.tar.gz` | ✅ 已打包 | 含 `Silero VAD v5 + Smart Turn v3.2 + SenseVoice-Small + PP-OCRv6 Small`（189 MB），断网解压即用 |
| **校验清单** | `SHA256SUMS.txt` | ✅ 已生成 | 全安装包完整性校验 |

### 一键安装指令

#### Ubuntu / Debian Linux 主机（一行命令装齐引擎 + 客户端 + 自启服务）
```bash
curl -fsSL https://gitee.com/keep__out/recommend/raw/main/scripts/install_linux.sh | bash
```

#### Windows 10/11 主机（PowerShell 一行命令安装或源码部署）
```powershell
irm https://gitee.com/keep__out/recommend/raw/main/scripts/install_windows.ps1 | iex
```

#### Android 手机控制端（直链下载或 USB 一键安装）
```bash
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.6.0/rustdesk-ai-v2.6.0-android-arm64.apk
# 或 USB 调试直装：
adb install -r dist/rustdesk-ai-v2.6.0-android-arm64.apk
```

### 附：内置远控开发者利器（无需额外开防火墙端口）
- **远程终端（CMD / PowerShell / Bash）**：在设备卡片点右上角 `⋮` → **「终端」**，手机和电脑均可直接打开加密原生 Shell，免配 SSH 22 端口。
- **TCP 端口隧道（映射 SSH / 本地 AI 引擎 / Web 服务）**：在电脑端设备卡片点 `⋮` → **「TCP 隧道 / 端口转发」**，可将远端电脑的 `127.0.0.1:22`（SSH）、`127.0.0.1:8731`（本地推理网关）或任意本地开发端口安全映射到本地端口直连。

---

## 快速搭建环境（一台全新电脑 3 分钟跑起来）

### 前置系统要求（被控主机）
- **操作系统**：Ubuntu 22.04 / 24.04（GNOME Wayland）或兼容 Debian 桌面发行版
- **基础工具**：`python3`（>=3.10）、`ffmpeg`、`curl`、`git`
  ```bash
  sudo apt-get update && sudo apt-get install -y python3 python3-venv ffmpeg curl git
  ```

### 第 1 步：一键安装主机 AI 引擎与内置纯 CPU 底座
```bash
git clone https://gitee.com/keep__out/recommend.git
cd recommend

# 一键安装虚拟环境、内置 RapidOCR (15MB) 并自动下载 240MB 纯 CPU 底座模型 (VAD + Smart Turn + SenseVoice)
bash scripts/setup.sh
```
> **无外网加速 / 离线新机替代方案**：直接把 `recommend-base-models-v2.3.0.tar.gz` 解压到 `data/models/`：
> ```bash
> mkdir -p data/models && tar -xzf recommend-base-models-v2.3.0.tar.gz -C data/models/
> ```

### 第 2 步：安装 RustDesk AI 主机包并在 App 内配好模型（无需开浏览器）
```bash
bash scripts/start.sh --bg
sudo dpkg -i dist/rustdesk-ai-v2.6.0-linux-amd64.deb
```
> 首次在 GNOME Wayland 启动时，桌面会弹出一次「屏幕共享授权」窗口，勾选「记住选择」并点共享，以后自动静默恢复。电脑端打开 RustDesk AI 时会自动检测并拉起本机 AI 引擎。

直接在 **电脑端 RustDesk 首页左侧点「AI 控屏 → 模型配置」**（或手机连上后点 AI 抽屉顶栏调参图标 `⚙`），填入 **主大脑 VLM** 并点 **「测试连通」**：

| 使用场景 | Base URL 示例 | Model 示例 | API Key |
| :--- | :--- | :--- | :--- |
| **本地 Ollama（免费离线）** | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b` / `qwen2.5vl:32b` | 留空 |
| **本地 LM Studio（免费离线）** | `http://127.0.0.1:1234/v1` | 已加载的视觉模型 ID | 留空 |
| **阿里云百炼（云端免显卡）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-max-latest` | 填百炼 `sk-...` |
| **OpenAI / 第三方中转站** | `https://api.openai.com/v1`（或中转 `/v1`） | `gpt-4o` | 填 `sk-...` |
| **自托管 vLLM / llama.cpp / 聚合网关** | `http://127.0.0.1:<端口>/v1`（或远端地址） | 已部署的视觉模型 ID | 按需填写 Key |

### （可选）接入高精度语音 ASR 与无文字图标定位 GUI
`recommend-hub` 自身 **绝不私自启停任何 GPU 模型进程**，支持三种灵活配置方式：
1. **零配置保底（默认）**：ASR 与 GUI 的 URL 和模型名全部留空 → 自动使用内置纯 CPU `SenseVoice-Small (0.23B)` 识别语音，并由主大脑 VLM 直接看图定位坐标。
2. **复用主大脑统一网关（最省事）**：如果你的 OpenAI / 聚合网关 / 本地推理服务同时提供语音模型（如 `Qwen3-ASR-1.7B`、`whisper-1`）或图标定位模型（如 `MAI-UI-8B`、`UI-TARS`），在设置页点 **「复用主大脑网关」**（URL 与 Key 留空、只填模型名）即可自动沿用主大脑地址与 Key。
3. **独立外部 API**：分别填入硅基流动、OpenAI Whisper 或自托管服务的独立 `Base URL + API Key + Model`。

### 第 3 步：手机端安装并连接
1. 安装 `rustdesk-ai-v2.6.0-android-arm64.apk`（USB 调试可一键 `adb install -r dist/rustdesk-ai-v2.6.0-android-arm64.apk`）；
2. 在电脑端和手机端填入相同的自建中继服务器（或留空用公共服务器），手机输入电脑 **9 位设备 ID** 与密码进入桌面；
3. 右下角 RustDesk 蓝色 **AI 悬浮球亮绿点** 即表示通道就绪：
   - **微信式按住说话**：0ms 即录、松开发送、上滑取消；
   - **绿色电话（免提直连）**：语调判停防切句，支持随时开口打断后台操屏；
   - **顶栏调参图标（`⚙`）**：全屏原生设置页，远程修改并测试主机模型配置。

---

## 目录结构

```text
recommend/
├── app/                         # 主机端跨平台 FastAPI + AI 语音控屏后台引擎 (Linux + Windows)
│   ├── main.py                  # 仅监听 127.0.0.1:8770 的 IPC 路由 (/api/task, /api/voice, /api/settings, /ws/*)
│   ├── portal_desktop.py        # Linux GNOME Wayland Portal 10fps 截图与键鼠注入（自动在 Windows 切换至 windows_desktop）
│   ├── windows_desktop.py       # Windows 10/11 DXGI/mss 10fps 截图 + DPI 感知 Win32 SendInput + Unicode 剪贴板
│   ├── atspi_ctl.py             # 单线程串行原生控件树（Linux AT-SPI / Windows COM UI Automation）
│   ├── ocr_service.py           # 内置 PP-OCRv6 Small (CPU 4并发+全帧指纹/增量框缓存，静屏 8.8ms，零外部依赖)
│   ├── workspace_index.py       # 跨平台零硬编码工作区热词、IDE 最近项目发现与模糊路径解析
│   ├── asr_service.py           # 通用语音引擎（含 <1ms 首尾静音裁剪）：外部 API / 复用主大脑网关 -> 内置 CPU SenseVoice
│   ├── gui_grounder.py          # 通用图标定位：外部 API / 复用主大脑网关 (窗口 ROI + Zoom-In) -> 主大脑视觉兜底
│   ├── omni_front_brain.py      # 免提精准语音直连路由与实时口令打断检测
│   ├── turn_detector.py         # Silero VAD v5 + Pipecat Smart Turn v3.2 (语调判停 + 160ms 插话防误触，0% GPU)
│   ├── app_playbooks.py         # 动态轻量应用捷径（VSCode/微信/Chrome/Edge/终端/资源管理器/弹窗检测）
│   ├── llm_router.py            # 通用 OpenAI 兼容主大脑调度（SSE 流式进度、非阻塞预热、精准视频跳进度、滚屏找目标）
│   ├── system_ctl.py            # 跨平台应用发现/启动（含 Linux 动态 XAUTHORITY 注入）、焦点感知与高危命令拦截
│   ├── browser_ctl.py           # Chrome CDP 标签页、对话与 HTML5 视频 15ms 精准控播
│   └── config.py                # 配置加载（data/settings.json > 环境变量 > config.env；默认 127.0.0.1）
├── packaging/windows/
│   └── recommend-ai.iss         # Windows x64 Inno Setup 6 一键安装器脚本（客户端 + 嵌入式 Python 引擎 + 开机自启）
├── .github/workflows/
│   └── release.yml              # 推送 v* 标签自动跨平台编译发布 Android APK + Windows Setup + SHA256SUMS
├── scripts/
│   ├── install_linux.sh         # Ubuntu/Debian 一行命令全自动安装脚本
│   ├── install_windows.ps1      # Windows PowerShell 一行命令全自动安装脚本
│   ├── build_windows_bundle.ps1 # Windows 便携 Python + 底座模型打包脚本
│   ├── setup.sh                 # 一键创建 venv、装依赖并下载内置纯 CPU 底座模型
│   ├── start.sh / stop.sh       # 后台常驻启停（自动适配 systemd 用户服务）
│   └── start_chrome_cdp.sh      # 启动带 CDP 接管的 Chrome
├── tests/                       # L1 单元测试 (13项) / L3 实时集成 / L5 稳定性与隔离压测
├── rustdesk-ai-overlay/         # RustDesk 1.5.5 -> AI 定制增量补丁与新增源码（AGPL-3.0 合规）
├── dist/                        # 本地构建产物 v2.6.0 APK / DEB / 离线底座包 / SHA256SUMS（已入 .gitignore）
├── requirements.txt             # Linux/通用 Python 依赖清单
├── requirements-windows.txt     # Windows 附加依赖清单（mss + uiautomation）
├── config.example.env           # 全配置项注释模板
└── .gitignore                   # 严格排除密钥、运行日志、权重与构建大文件
```

---

## 自动化测试与源码复现

### 运行完整验证套件
```bash
# L1 单元测试（内置 RapidOCR、两级外部 API / CPU 底座、路径词典、Smart Turn、零 model_manager 校验）
PYTHONPATH=. .venv/bin/python -c "import tests.test_v2_suite as s; [getattr(s, f)() for f in sorted(dir(s)) if f.startswith('test_')]; print('L1 ALL PASS')"

# L3 实时端到端集成测试（GET / 默认关网页、/api/v2/status、/api/settings/test、免提 WS、PTT、0 TTS、打断耗时）
PYTHONPATH=. .venv/bin/python tests/test_v2_l3_live.py

# L5 5 轮稳定性、防切句与零子 GPU 进程隔离压测
PYTHONPATH=. .venv/bin/python tests/test_v2_l5_soak.py
```

### 从上游源码复现编译 RustDesk AI 客户端
```bash
git clone https://github.com/rustdesk/rustdesk.git rustdesk-ai
cd rustdesk-ai && git checkout c8fcee5
cd ..
bash rustdesk-ai-overlay/apply_overlay.sh ./rustdesk-ai
cd rustdesk-ai/flutter
flutter test test/ai_voice_overlay_widget_test.dart
flutter build apk --release --target-platform android-arm64 --build-name=2.3.0-ai1 --build-number=2086
```

---

## 开源协议与说明
- `rustdesk-ai-overlay/` 基于上游 [rustdesk/rustdesk](https://github.com/rustdesk/rustdesk)（commit `c8fcee5`）改造，遵循 **AGPL-3.0** 协议完整公开补丁与新增客户端源码。
- 后续路线图：
  1. 补齐 Windows / macOS 被控主机端控屏驱动（DXGI/SendInput、ScreenCaptureKit）与单文件一键安装器；
  2. 支持更多桌面应用快捷编排与多主机云端预设同步。
