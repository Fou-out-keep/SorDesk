# Recommend v2.2 — 一体化远程控屏与 AI 语音操控框架

> **一台手机，一个 App，同时搞定 60fps 低延迟远控 + 免提自然语音控全机 + 人工随时接管。**  
> 将开源 **RustDesk 1.5.5** 端到端加密远控与「**内置零配置纯 CPU 底座 + 标准化 OpenAI 可插拔大模型接口**」深度融合成单一软件，无需额外端口、无需切换多软件，既支持 100% 离线本地模型（Ollama / LM Studio / llama.cpp / KllmQ），也支持任意云端视觉大模型 API（阿里云百炼 / OpenAI / 豆包 / Gemini）。

---

## 核心优势

| 痛点 | 传统方案 | Recommend v2.2 解决方案 |
| :--- | :--- | :--- |
| **软件割裂** | 远控用 ToDesk/RustDesk，AI 控屏再开网页或另一套工具 | **单一 RustDesk AI 客户端**：60fps 远程桌面 + 同屏悬浮 AI 球，随时手动点屏幕或让 AI 接管 |
| **穿网复杂、多开端口** | 语音流/控屏流要单独开 WebSocket/LiveKit 端口、配 HTTPS 证书 | **零额外端口**：全链路复用 RustDesk 原生端到端加密消息通道（`__RDAI__:`），P2P 局域网与自建中继全通 |
| **语音截断 & 英文项目名听错** | 固定静音 900ms 瞎切句；纯 ASR 不认识本地项目目录名 | **Silero VAD v5 + Smart Turn v3.2 语调判停**（520ms 换气保护）+ **通用零硬编码工作区热词与路径词典** + **35B 逐字直连不吞词** |
| **AI 瞎点时刹不住车** | 指令发出后只能干看着 AI 乱点完 | **毫秒级语音插话急停（Barge-In）**：后台操屏期间一开口立刻冻结下一步键鼠点击，说“停/别点” `<1ms` 中止 |
| **环境强耦合、别人装不上** | 写死本机路径、强依赖特定后端引擎 | **内置 250 MB 纯 CPU 零依赖底座**（VAD + Smart Turn + RapidOCR + SenseVoice）+ **唯一必填主大脑 OpenAI 协议接口**，任意机器装上即用 |
| **外放播报吵闹、抢手机音量** | 强制朗读回复、劫持手机通话扬声器 | 默认纯文字气泡 + 桌面视觉反馈，不劫持手机媒体/蓝牙音量 |

---

## 系统架构

```mermaid
flowchart LR
    Phone["📱 手机 / 电脑客户端\nRustDesk AI v2.2\n(60fps 画面 + 0ms 按住说话 + 免提 35B 直连)"]

    subgraph Tunnel["🔒 RustDesk 原生端到端加密信道 (0 额外端口 · P2P / 自建中继通用)"]
        Proto["__RDAI__: / __RDAI_EVT__:\n语音分片 · 16kHz PCM 流 · 实时插话 · 歧义反问 · 安全确认"]
    end

    subgraph Hub["🖥️ 主机端 Recommend Hub v2.2 (FastAPI + WebSocket)"]
        subgraph Base["第 1 层：内置零配置纯 CPU 底座 (~250 MB · 0% GPU · 开箱即用)"]
            VAD["Silero VAD v5 + Smart Turn v3.2\n(10 MB · 语调判停 & 插话检测)"]
            OCR["RapidOCR PP-OCRv4\n(15 MB · 1080p ~545ms 屏幕文字定位)"]
            SV["SenseVoice-Small\n(0.23B / 230 MB · 保底语音识别)"]
            WS["UniversalWorkspaceIndex\n(零硬编码扫描 $HOME 与 IDE 最近项目)"]
        end

        subgraph Pluggable["第 2 层：标准化可插拔 OpenAI 兼容接口 (URL + Key + Model)"]
            LLM["① 主大脑 VLM [唯一必填]\nOllama / LM Studio / KllmQ / 阿里云百炼 / OpenAI"]
            ASR["② 高精度 ASR [可选增强]\n本机 GPU Qwen3-ASR-1.7B / 云端 Whisper / 硅基流动"]
            GUI["③ 无文字图标定位 [可选增强]\n本机按需 MAI-UI-8B / 远端 UI-TARS / 主大脑兜底"]
        end

        subgraph Exec["4 级精准控屏执行层"]
            E1["1. 路径词典 + 系统应用启动 / Shell"]
            E2["2. Chrome CDP 网页 DOM 精准接管"]
            E3["3. OCR 屏幕文字像素居中点击"]
            E4["4. GUI 图标定位 / Wayland Portal 键鼠注入 + AT-SPI 焦点感知"]
        end
    end

    Phone <--> Proto <--> Hub
    VAD --> ASR
    WS --> ASR
    WS --> LLM
    OCR --> LLM
    ASR --> LLM
    SV -.保底.-> ASR
    LLM --> GUI
    LLM --> Exec
```

---

## 各平台安装包下载与快速获取指令

> **仓库地址**：`https://gitee.com/keep__out/recommend`  
> **Release 发布页**：`https://gitee.com/keep__out/recommend/releases/tag/v2.2.0`

### 平台支持与安装包总览（`v2.2.0`）

| 适用环境 / 角色 | 文件名 | 体积 | 状态 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| **Android 手机控制端**（ARM64） | `rustdesk-ai-v2.2.0-android-arm64.apk` | `29 MB` | ✅ 已打包 | 内置 AI 悬浮球、0ms 微信式按住说话、`35B直连` 免提连麦、硬件降噪/AEC |
| **Ubuntu / Debian Linux 主机 & 控制端**（x86_64） | `rustdesk-ai-v2.2.0-linux-amd64.deb` | `27 MB` | ✅ 已打包 | 安装在被控 Linux 电脑上，通过原生加密信道无缝桥接本机 AI 中枢 |
| **离线纯 CPU 底座模型包**（全平台通用） | `recommend-base-models-v2.2.0.tar.gz` | `162 MB` | ✅ 已打包 | 含 `Silero VAD v5 + Smart Turn v3.2 + SenseVoice-Small`，新机断网也能一键解压即用 |
| **校验清单** | `SHA256SUMS.txt` | `<1 KB` | ✅ 已生成 | 安装包完整性校验 |
| **Windows / macOS 控制端**（去控 Linux 主机） | 原版 [RustDesk 客户端](https://github.com/rustdesk/rustdesk/releases) 或浏览器 | — | ✅ 可用 | 填同一中继服务器即可高速远控画面；或直接用浏览器访问主机控制页 |
| **Windows / macOS 被控主机 AI 中枢** | — | — | 🚧 规划中 | 阶段 2 路线图：抽象跨平台截屏与键鼠驱动（DXGI/SendInput + ScreenCaptureKit） |

### 快速下载指令

#### 方式 1：从 Gitee Release 直接下载（公网通用）
> 将本地 `dist/` 下 4 个文件上传至 Gitee Release `v2.2.0` 后即可全球直链下载：
```bash
# 下载 Android 手机控制端 APK
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.2.0/rustdesk-ai-v2.2.0-android-arm64.apk

# 下载 Ubuntu / Debian Linux 主机端 .deb
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.2.0/rustdesk-ai-v2.2.0-linux-amd64.deb

# （可选）下载离线 CPU 底座模型包（免外网拉取模型）
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.2.0/recommend-base-models-v2.2.0.tar.gz

# 校验完整性
curl -fLO https://gitee.com/keep__out/recommend/releases/download/v2.2.0/SHA256SUMS.txt
sha256sum -c --ignore-missing SHA256SUMS.txt
```

#### 方式 2：从已运行的主机局域网极速下载（免上传外网、秒传给手机/新电脑）
主机启动 `recommend-hub` 后，内置了 `/dist` 文件分发接口（查看文件列表：`http://<主机IP>:8770/dist`）：
```bash
# 替换 <HOST_IP> 为你主机的局域网或 Tailscale IP
curl -fLO http://<HOST_IP>:8770/dist/rustdesk-ai-v2.2.0-android-arm64.apk
curl -fLO http://<HOST_IP>:8770/dist/rustdesk-ai-v2.2.0-linux-amd64.deb
curl -fLO http://<HOST_IP>:8770/dist/recommend-base-models-v2.2.0.tar.gz
```
手机浏览器直接打开 `http://<HOST_IP>:8770/dist/rustdesk-ai-v2.2.0-android-arm64.apk` 即可点击下载安装！

#### 本地 `dist/` 文件 SHA-256 校验码（`v2.2.0`）
```text
46bfaf5e4a3c51eac9dd0de434a38879d45be7ea34a7c1d577bd8cf8f69fe357  rustdesk-ai-v2.2.0-android-arm64.apk
4040abad0cb2798554e8965f5660598f22d864041f860835015cb28631f62dcc  rustdesk-ai-v2.2.0-linux-amd64.deb
91ab187069e6d77d5bc693f1a9ee27673f86e8b14a618d9a568e359f159a2bb9  recommend-base-models-v2.2.0.tar.gz
```

---

## 快速搭建环境（一台全新电脑 3 分钟跑起来）

### 前置系统要求（被控主机）
- **操作系统**：Ubuntu 22.04 / 24.04（GNOME Wayland）或兼容 Debian 桌面发行版
- **基础工具**：`python3`（>=3.10）、`ffmpeg`、`curl`、`git`
  ```bash
  sudo apt-get update && sudo apt-get install -y python3 python3-venv ffmpeg curl git
  ```

### 第 1 步：一键安装主机 AI 中枢与内置基础底座
```bash
git clone https://gitee.com/keep__out/recommend.git
cd recommend

# 一键安装虚拟环境、内置 RapidOCR (15MB) 并自动下载 240MB CPU 底座模型 (VAD + Smart Turn + SenseVoice)
bash scripts/setup.sh

# 若主机有独显 / AMD 395 大内存，希望启用高精度 GPU 版 Qwen3-ASR-1.7B (~2.4GB)：
# bash scripts/setup.sh --with-gpu-asr
```
> **无外网加速 / 离线新机替代方案**：直接把 `recommend-base-models-v2.2.0.tar.gz` 解压到 `data/models/`：
> ```bash
> mkdir -p data/models && tar -xzf recommend-base-models-v2.2.0.tar.gz -C data/models/
> ```

### 第 2 步：启动中枢并在 RustDesk AI 客户端内直接配好主大脑（无需开浏览器）
```bash
bash scripts/start.sh --bg
sudo dpkg -i dist/rustdesk-ai-v2.2.0-linux-amd64.deb
```
> 首次在 GNOME Wayland 启动时，桌面会弹出一次「屏幕共享授权」窗口，勾选「记住选择」并点共享，以后自动静默恢复。电脑端打开 RustDesk AI 时会自动检测并拉起本机 AI 中枢。

现在 **无需打开任何网页**，直接在 **电脑端 RustDesk AI 左侧点击「AI 模型配置」**（或手机连上后点 AI 抽屉顶栏调参图标），在 **① 主大脑 VLM** 选择你手头的任意模型源并点 **「测试连通」**（所有配置统一保存于被控电脑，手机与电脑实时同步、零冲突）：

| 使用场景 | Base URL 示例 | Model 示例 | API Key |
| :--- | :--- | :--- | :--- |
| **本地 Ollama（免费离线）** | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b` / `qwen2.5vl:32b` | 留空 |
| **本地 LM Studio（免费离线）** | `http://127.0.0.1:1234/v1` | 已加载的视觉模型 ID | 留空 |
| **阿里云百炼（云端免显卡）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-max-latest` | 填百炼 `sk-...` |
| **OpenAI / 第三方中转站** | `https://api.openai.com/v1`（或中转 `/v1`） | `gpt-4o` | 填 `sk-...` |
| **本机 KllmQ / 远端映射算力** | `http://127.0.0.1:8731/v1`（或远端地址） | `kllmq-qwen4-35b-a3b` | 填对应 Key |

> **② 可选增强接口（默认留空即可正常使用）**：
> - **高精度语音 ASR**：留空自动使用本机 GPU `Qwen3-ASR-1.7B`（如有权重）或内置 CPU `SenseVoice`；也可填硅基流动 / OpenAI Whisper / 远端 `Qwen3-ASR-1.7B` 地址。
> - **无文字图标定位 GUI**：留空自动使用本机按需 `MAI-UI-8B`（如有权重）或主大脑看图定位；也可填远端 `MAI-UI-8B` / `UI-TARS` 接口。
> - **自定义工作区热词**：留空自动发现 `$HOME` 与 VSCode/Antigravity/Cursor 最近打开的项目目录；亦可填 `WORKSPACE_ROOTS` 或在 `data/custom_hotwords.txt` 追加专有名词。

### 第 3 步：安装 RustDesk AI 主机端与手机端并连接
1. **被控主机安装定制 RustDesk AI**：
   ```bash
   sudo dpkg -i dist/rustdesk-ai-v2.2.0-linux-amd64.deb
   ```
   打开主机 RustDesk → 设置 → 网络 → 填入你的自建中继服务器 IP/域名与 Key（或留空使用公共服务器），记下首页 **9 位设备 ID** 并设置固定密码。
2. **手机端安装并免密连控**：
   - 安装 `rustdesk-ai-v2.2.0-android-arm64.apk`（USB 调试可一键 `adb install -r dist/rustdesk-ai-v2.2.0-android-arm64.apk`）；
   - 设置相同中继服务器 → 输入 **9 位设备 ID** 与密码（勾选记住密码）进入桌面；
   - 右下角蓝色 **AI 悬浮球亮绿点** 即表示已打通加密语音控屏通道：
     - **微信式按住说话**：0ms 即录、松开发送、上滑取消；
     - **绿色电话（默认 `35B直连`）**：免提连续对话，支持随时开口打断后台操屏。

---

## 目录结构

```text
recommend/
├── app/                         # 主机端 FastAPI + Wayland Portal + v2.2 通用控屏中枢
│   ├── main.py                  # HTTP/WS 路由、/dist 包分发、/api/settings/test 测速、/api/providers/presets
│   ├── ocr_service.py           # 内置 RapidOCR PP-OCRv4 (CPU ~545ms 零依赖) + 外置侧车自动路由
│   ├── workspace_index.py       # 零硬编码跨机工作区热词、IDE 最近项目发现与模糊路径解析
│   ├── asr_service.py           # 外部 ASR -> 本机 GPU Qwen3-ASR-1.7B -> KllmQ -> 内置 SenseVoice 四级链路
│   ├── gui_grounder.py          # 外部 GUI 定位 -> 本机按需 MAI-UI-8B -> 主大脑视觉降级
│   ├── model_manager.py         # 按需 GPU 进程生命周期管理与显存余量保护 (:8006 / :8005 / :8007)
│   ├── omni_front_brain.py      # 免提 35B 直连 (precision) 与可选 MiniCPM-o 4.5 (duplex + ASR 防吞词)
│   ├── turn_detector.py         # Silero VAD v5 + Pipecat Smart Turn v3.2 (0% GPU 语调判停)
│   ├── llm_router.py            # 通用 OpenAI 兼容主大脑调度、路径注入、ask_user 反问与自动降级
│   ├── portal_desktop.py        # GNOME Wayland RemoteDesktop Portal 截图与键鼠注入
│   ├── system_ctl.py            # 应用启动、模糊目录解析、AT-SPI 焦点窗口感知与高危命令拦截
│   ├── browser_ctl.py           # Chrome CDP 标签页与对话接管
│   ├── static/                  # 主机本地可视化配置与测速面板
│   └── config.py                # 配置加载（data/settings.json > 环境变量 > config.env）
├── scripts/
│   ├── setup.sh                 # 一键创建 venv、装依赖并下载内置 CPU 底座模型
│   ├── start.sh / stop.sh       # 后台常驻启停（自动适配 systemd 用户服务）
│   └── start_chrome_cdp.sh      # 启动带 CDP 接管的 Chrome
├── tests/                       # L1 单元 & 零依赖测试 / L3 实时全链路集成 / L5 稳定性压测
├── rustdesk-ai-overlay/         # RustDesk 1.5.5 -> AI 定制增量补丁与新增源码（AGPL-3.0 合规）
├── dist/                        # 打包好的 v2.2.0 APK / DEB / 离线底座包 / SHA256SUMS（已入 .gitignore）
├── requirements.txt             # Python 完整依赖清单
├── config.example.env           # 全配置项注释模板
└── .gitignore                   # 严格排除密钥、运行日志、权重与构建大文件
```

---

## 自动化测试与源码复现

### 运行完整验证套件
```bash
# L1 单元测试（含无 KllmQ 内置 RapidOCR、三组可插拔接口、路径词典、Smart Turn）
PYTHONPATH=. .venv/bin/python -c "import tests.test_v2_suite as s; [getattr(s, f)() for f in sorted(dir(s)) if f.startswith('test_')]; print('L1 ALL PASS')"

# L3 实时端到端集成测试（/api/v2/status、/api/settings/test、免提 WS、PTT、0 TTS、打断耗时）
PYTHONPATH=. .venv/bin/python tests/test_v2_l3_live.py

# L5 5 轮稳定性、防切句与显存生命周期压测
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
flutter build apk --release --target-platform android-arm64 --build-name=2.2.0-ai1 --build-number=2085
```

---

## 开源协议与说明
- `rustdesk-ai-overlay/` 基于上游 [rustdesk/rustdesk](https://github.com/rustdesk/rustdesk)（commit `c8fcee5`）改造，遵循 **AGPL-3.0** 协议完整公开补丁与新增客户端源码。
- 后续路线图：
  1. 补齐 Windows / macOS 被控主机端控屏驱动（DXGI/SendInput、ScreenCaptureKit）与单文件一键安装器；
  2. 支持更多桌面应用快捷编排与多主机云端预设同步。
