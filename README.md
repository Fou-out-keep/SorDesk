# Recommend v2.3 — 一体化远程控屏与 AI 语音操控框架

> **一台手机，一个 App，同时搞定 60fps 低延迟远控 + 免提自然语音控全机 + 人工随时接管。**  
> 将开源 **RustDesk 1.5.5** 端到端加密远控与「**内置零配置纯 CPU 底座 + 统一外部 OpenAI 兼容 API（主大脑 / 语音 / 图标定位）**」深度融合成单一原生软件：默认关闭旧版网页调试台、绝不私自拉起或强杀本机 GPU 进程，界面与交互完全贴合原版 RustDesk 浅色/深色主题，既支持 100% 离线本地模型（Ollama / LM Studio / llama.cpp / KllmQ），也支持任意云端 API（阿里云百炼 / OpenAI / 硅基流动 / Gemini）。

---

## 核心优势

| 痛点 | 传统方案 | Recommend v2.3 解决方案 |
| :--- | :--- | :--- |
| **软件割裂、还要开网页配置** | 远控用 RustDesk，AI 控屏或配参数还要另开网页 | **单一原生 RustDesk AI 客户端**：桌面端首页侧栏与手机端全屏设置页均原生适配 RustDesk 主题；旧版浏览器网页路由默认关闭（`ENABLE_WEB_UI=false`） |
| **配置冲突、手机与电脑不同步** | 手机存一套 URL、电脑存另一套，切设备就失效 | **单一事实源（Single Source of Truth）**：所有模型配置统一保存在被控电脑，手机通过 `__RDAI__` 加密信道实时读写并即时生效 |
| **后台偷偷拉起/强杀 GPU 进程** | 软件私自扫磁盘权重并启停本地 GPU 模型，抢占显存不可控 | **纯外部 API 架构**：主大脑 VLM、高精度 ASR、图标定位 GUI 全部统一为标准化外部 `URL + Key + Model` 接口；`recommend-hub` 自身 0 GPU 进程、仅 ~95 MB 内存 |
| **穿网复杂、多开端口** | 语音流/控屏流要单独开 WebSocket/LiveKit 端口、配 HTTPS | **零额外端口**：全链路复用 RustDesk 原生端到端加密消息通道（`__RDAI__:`），P2P 局域网与自建中继全通 |
| **语音截断 & 英文项目名听错** | 固定静音 900ms 瞎切句；纯 ASR 不认识本地项目目录名 | **Silero VAD v5 + Smart Turn v3.2 语调判停**（520ms 换气保护）+ **零硬编码工作区热词与路径词典** + **逐字直连主大脑不吞词** |
| **AI 瞎点时刹不住车** | 指令发出后只能干看着 AI 乱点完 | **毫秒级语音插话急停（Barge-In）**：后台操屏期间一开口立刻冻结下一步键鼠点击，说“停/别点” `<1ms` 中止 |
| **环境强耦合、别人装不上** | 写死本机路径、强依赖特定后端引擎 | **内置 250 MB 纯 CPU 零依赖底座**（VAD + Smart Turn + RapidOCR + SenseVoice-Small 0.23B），任意电脑安装后只需填一个主大脑 API 即可开箱即用 |

---

## 系统架构

```mermaid
flowchart LR
    Phone["📱 手机 / 电脑客户端\nRustDesk AI v2.3\n(原生 Light/Dark UI · 60fps 远控 · 0ms 按住说话 · 免提直连)"]

    subgraph Tunnel["🔒 RustDesk 原生端到端加密信道 (0 额外端口 · P2P / 自建中继通用)"]
        Proto["__RDAI__: / __RDAI_EVT__:\n语音分片 · 16kHz PCM 流 · 远程读写主机配置 · 实时插话 · 歧义反问"]
    end

    subgraph Hub["🖥️ 主机端 Recommend AI 引擎 v2.3 (纯 IPC 后台服务 · 0 GPU 子进程)"]
        subgraph Base["第 1 层：内置零配置纯 CPU 底座 (~270 MB · 0% GPU · 随包即用)"]
            VAD["Silero VAD v5 + Smart Turn v3.2\n(10 MB · 语调判停 & 插话检测)"]
            ATSPI["Linux AT-SPI 原生控件树\n(8–35 ms · 65ms 硬超时 · 原生按钮直读)"]
            OCR["RapidOCR PP-OCRv6 Small\n(29.7 MB · 4并发+增量框缓存 · 热帧 ~222ms)"]
            SV["SenseVoice-Small\n(0.23B / 230 MB · 默认内置语音保底)"]
            WS["UniversalWorkspaceIndex\n(零硬编码扫描 $HOME 与 IDE 最近项目)"]
        end

        subgraph Pluggable["第 2 层：统一外部 OpenAI 兼容 API (URL + Key + Model)"]
            LLM["① 主大脑 VLM [唯一必填]\nOllama / LM Studio / KllmQ / 阿里云百炼 / OpenAI"]
            ASR["② 高精度 ASR [可选外部 API]\n留空用内置 CPU SenseVoice；可接独立 Qwen3-ASR / Whisper / 硅基流动"]
            GUI["③ 无文字图标定位 [可选外部 API]\n留空用主大脑看图定位；可接独立 MAI-UI-8B / UI-TARS"]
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

## 各平台安装包下载与快速获取指令

> **仓库地址**：`https://gitee.com/keep__out/recommend`  
> **Release 发布页**：`https://gitee.com/keep__out/recommend/releases/tag/v2.3.0`

### 平台支持与安装包总览（`v2.3.0`）

| 适用环境 / 角色 | 文件名 | 体积 | 状态 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| **Android 手机控制端**（ARM64） | `rustdesk-ai-v2.3.0-android-arm64.apk` | `29 MB` | ✅ 已打包 | 原生 RustDesk 浅色/深色全屏 AI 配置页、0ms 微信式按住说话、免提直连、硬件降噪/AEC |
| **Ubuntu / Debian Linux 主机 & 控制端**（x86_64） | `rustdesk-ai-v2.3.0-linux-amd64.deb` | `27 MB` | ✅ 已打包 | 首页左侧原生风格「AI 控屏」配置入口，自动拉起本机 AI 引擎并向手机加密转发配置与语音 |
| **离线纯 CPU 底座模型包**（全平台通用） | `recommend-base-models-v2.3.0.tar.gz` | `189 MB` | ✅ 已打包 | 含 `Silero VAD v5 + Smart Turn v3.2 + SenseVoice-Small + PP-OCRv6 Small`，新机断网也能一键解压即用 |
| **校验清单** | `SHA256SUMS.txt` | `<1 KB` | ✅ 已生成 | 安装包完整性校验 |
| **Windows / macOS 控制端**（去控 Linux 主机） | 原版 [RustDesk 客户端](https://github.com/rustdesk/rustdesk/releases) | — | ✅ 可用 | 填同一中继服务器即可高速远控画面 |
| **Windows / macOS 被控主机 AI 引擎** | — | — | 🚧 规划中 | 阶段 2 路线图：抽象跨平台截屏与键鼠驱动（DXGI/SendInput + ScreenCaptureKit） |

### 快速下载指令

#### 方式 1：从 Gitee Release 直接下载（公网通用）
> 将本地 `dist/` 下 4 个文件上传至 Gitee Release `v2.3.0` 后即可全球直链下载：
```bash
# 下载 Android 手机控制端 APK
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.3.0/rustdesk-ai-v2.3.0-android-arm64.apk

# 下载 Ubuntu / Debian Linux 主机端 .deb
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.3.0/rustdesk-ai-v2.3.0-linux-amd64.deb

# （可选）下载离线 CPU 底座模型包（免外网拉取模型）
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.3.0/recommend-base-models-v2.3.0.tar.gz

# 校验完整性
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.3.0/SHA256SUMS.txt
sha256sum -c --ignore-missing SHA256SUMS.txt
```

#### 方式 2：从已运行的主机局域网极速下载（秒传给手机/新电脑）
主机启动 `recommend-hub` 后，内置了 `/dist` 文件分发接口（查看文件列表：`http://<主机IP>:8770/dist`）：
```bash
# 替换 <HOST_IP> 为你主机的局域网或 Tailscale IP
curl -fLO http://<HOST_IP>:8770/dist/rustdesk-ai-v2.3.0-android-arm64.apk
curl -fLO http://<HOST_IP>:8770/dist/rustdesk-ai-v2.3.0-linux-amd64.deb
curl -fLO http://<HOST_IP>:8770/dist/recommend-base-models-v2.3.0.tar.gz
```
手机浏览器直接打开 `http://<HOST_IP>:8770/dist/rustdesk-ai-v2.3.0-android-arm64.apk` 即可点击下载安装。

#### 本地 `dist/` 文件 SHA-256 校验码（`v2.3.0`）
```text
276e1af6d4b24a3e7140dbab3d6f4109307ca668bf4c11315d71845267814888  rustdesk-ai-v2.3.0-android-arm64.apk
d0dd999c2de5bd7a7bc30107e1f13f52daa4d2bff031cdf2c4fd4d234a2c5243  rustdesk-ai-v2.3.0-linux-amd64.deb
881454fdeb41b8ef24eebce7bc2e5ea655adf185cbec21bd1500b3da17f4ddfd  recommend-base-models-v2.3.0.tar.gz
```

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
sudo dpkg -i dist/rustdesk-ai-v2.3.0-linux-amd64.deb
```
> 首次在 GNOME Wayland 启动时，桌面会弹出一次「屏幕共享授权」窗口，勾选「记住选择」并点共享，以后自动静默恢复。电脑端打开 RustDesk AI 时会自动检测并拉起本机 AI 引擎。

直接在 **电脑端 RustDesk 首页左侧点「AI 控屏 → 模型配置」**（或手机连上后点 AI 抽屉顶栏调参图标 `⚙`），填入 **主大脑 VLM** 并点 **「测试连通」**：

| 使用场景 | Base URL 示例 | Model 示例 | API Key |
| :--- | :--- | :--- | :--- |
| **本地 Ollama（免费离线）** | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b` / `qwen2.5vl:32b` | 留空 |
| **本地 LM Studio（免费离线）** | `http://127.0.0.1:1234/v1` | 已加载的视觉模型 ID | 留空 |
| **阿里云百炼（云端免显卡）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-max-latest` | 填百炼 `sk-...` |
| **OpenAI / 第三方中转站** | `https://api.openai.com/v1`（或中转 `/v1`） | `gpt-4o` | 填 `sk-...` |
| **本机 KllmQ / 远端自托管算力** | `http://127.0.0.1:8731/v1`（或远端地址） | `kllmq-qwen4-35b-a3b` | 填对应 Key |

### （可选）独立自托管高精度 GPU 语音 / 图标定位服务
`recommend-hub` 自身 **绝不私自启停 GPU 模型进程**；如果你有本地独显或大内存主机，可以像启动 Ollama/KllmQ 一样独立运行本地语音或图标定位服务，再把地址填进 App 设置页即可：
```bash
# 独立启动 Vulkan GPU 版 Qwen3-ASR-1.7B (:8006) —— 在 App 设置页 ASR URL 填 http://127.0.0.1:8006/v1
bash scripts/start_qwen3_asr.sh

# 独立启动 Vulkan GPU 版 MAI-UI-8B (:8007) —— 在 App 设置页 GUI URL 填 http://127.0.0.1:8007/v1
bash scripts/start_mai_ui.sh
```
若不部署、直接留空，系统自动使用内置纯 CPU `SenseVoice-Small (0.23B)` 识别语音，并由主大脑 VLM 直接看图定位坐标。

### 第 3 步：手机端安装并连接
1. 安装 `rustdesk-ai-v2.3.0-android-arm64.apk`（USB 调试可一键 `adb install -r dist/rustdesk-ai-v2.3.0-android-arm64.apk`）；
2. 在电脑端和手机端填入相同的自建中继服务器（或留空用公共服务器），手机输入电脑 **9 位设备 ID** 与密码进入桌面；
3. 右下角 RustDesk 蓝色 **AI 悬浮球亮绿点** 即表示通道就绪：
   - **微信式按住说话**：0ms 即录、松开发送、上滑取消；
   - **绿色电话（免提直连）**：语调判停防切句，支持随时开口打断后台操屏；
   - **顶栏调参图标（`⚙`）**：全屏原生设置页，远程修改并测试主机模型配置。

---

## 目录结构

```text
recommend/
├── app/                         # 主机端 FastAPI + Wayland Portal + v2.3 后台 IPC 引擎
│   ├── main.py                  # 内部 IPC 路由 (/api/task, /api/voice, /api/settings, /ws/*)、默认关闭 Web UI
│   ├── atspi_ctl.py             # Linux AT-SPI 原生控件树扫描直点 (8–35ms · 65ms 硬超时 · 慢应用黑名单)
│   ├── ocr_service.py           # 内置 PP-OCRv6 Small (CPU 4并发+增量框缓存，热帧 ~222ms，零 KllmQ 依赖)
│   ├── workspace_index.py       # 零硬编码跨机工作区热词、IDE 最近项目发现与模糊路径解析
│   ├── asr_service.py           # 纯两级 ASR：外部 OpenAI/Audio-LLM API -> 内置 CPU SenseVoice-Small
│   ├── gui_grounder.py          # 纯两级图标定位：外部 Vision API (2 阶段 Zoom-In) -> 主大脑视觉兜底
│   ├── omni_front_brain.py      # 免提精准语音直连路由与实时口令打断检测
│   ├── turn_detector.py         # Silero VAD v5 + Pipecat Smart Turn v3.2 (0% GPU 语调判停)
│   ├── llm_router.py            # 通用 OpenAI 兼容主大脑调度、路径注入、ask_user 反问与自动降级
│   ├── portal_desktop.py        # GNOME Wayland RemoteDesktop Portal 截图与键鼠注入
│   ├── system_ctl.py            # 应用启动、模糊目录解析、AT-SPI 焦点窗口感知与高危命令拦截
│   ├── browser_ctl.py           # Chrome CDP 标签页与对话接管
│   └── config.py                # 配置加载（data/settings.json > 环境变量 > config.env；ENABLE_WEB_UI=false）
├── scripts/
│   ├── setup.sh                 # 一键创建 venv、装依赖并下载内置纯 CPU 底座模型
│   ├── start.sh / stop.sh       # 后台常驻启停（自动适配 systemd 用户服务）
│   ├── start_qwen3_asr.sh       # （可选）独立启动本地 GPU Qwen3-ASR-1.7B API 服务 (:8006)
│   ├── start_mai_ui.sh          # （可选）独立启动本地 GPU MAI-UI-8B API 服务 (:8007)
│   └── start_chrome_cdp.sh      # 启动带 CDP 接管的 Chrome
├── tests/                       # L1 单元 & 零依赖测试 / L3 实时全链路集成 / L5 稳定性与隔离压测
├── rustdesk-ai-overlay/         # RustDesk 1.5.5 -> AI 定制增量补丁与新增源码（AGPL-3.0 合规）
├── dist/                        # 打包好的 v2.3.0 APK / DEB / 离线底座包 / SHA256SUMS（已入 .gitignore）
├── requirements.txt             # Python 完整依赖清单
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
