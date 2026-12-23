# Recommend v2.1 — RustDesk AI 免提语音控屏一体框架

面向 **Linux GNOME Wayland** 的一体化远程控制与 **AI 语音控屏** 系统：将原生 **RustDesk 1.5.5** 低延迟远控与本地/云端 AI 控制能力融合成单一软件，手机（Android）无需切换 App、无需暴露额外端口，直接通过 RustDesk 端到端加密通道完成「画面操控 + 免提 35B 直连连麦（Smart Turn v3.2 语调判停 + 随时开口打断）+ 微信式按住说话 + 高精度图标定位执行」。

---

## v2.1 核心架构（GPU Qwen3-ASR-1.7B + 通用工作区词典 + 35B 精准直连）

```text
手机 RustDesk AI v2.1 (Android 硬件降噪/AEC 采集 · 极简无语音播报界面)
   │  RustDesk 原生加密信道 (__RDAI__: / __RDAI_EVT__:) — 0 额外端口 / P2P & 中继通用
   ▼
主机 Recommend Hub v2.1 (FastAPI + WebSocket /ws/voice_stream)
   ├── 【0% GPU 语调判停 & 随时插话】Silero VAD v5 + Pipecat Smart Turn v3.2 (520ms 停顿保护, ~18ms)
   ├── 【通用跨机工作区热词与路径词典】app/workspace_index.py (零硬编码)
   │     └── 自动发现 $HOME 工作区、VSCode/Antigravity/Cursor 最近项目、已装 .desktop 应用与实时屏幕 OCR
   ├── 【上下文感知语音识别】Qwen3-ASR-1.7B-Q8_0 (Vulkan GPU llama-server :8006, ~350ms, ~2.6 GiB)
   │     └── 完整注入工作区热词 + 近期对话上下文 + 屏幕关键词；故障无缝降级 KllmQ 0.6B -> SenseVoice CPU
   ├── 【默认免提直连 (35B直连) / 可选 Omni 快脑】
   │     ├── 35B直连 (默认): 完整逐字原文直达 Qwen4-35B，绝不吞掉文件夹名、英文项目名与参数细节
   │     ├── 开口即刹 (Barge-In): 后台操屏期间一说话立刻冻结下一步动作，说“停/别点”毫秒级中止
   │     └── 可选 Omni 模式: MiniCPM-o 4.5 (ROCm HIP :8005) + 并行 Qwen3-ASR 细节兜底防吞词
   └── 【深度推理与多工具总控】Qwen4-35B-A3B (KllmQ :8731, 受控短思考 max_thinking_tokens=128 + ask_user)
         ├── 优先路径：通用路径词典模糊解析 / Shell / Chrome CDP / Wayland Portal / PP-OCRv4 / AT-SPI 焦点感知
         ├── 疑难纯图标兜底 (按需启停)：MAI-UI-8B (Vulkan :8007, 支持失败自动 Zoom-In 局部放大精修)
         └── 仅文字与桌面视觉反馈（默认关闭语音播报 TTS，界面清爽不抢手机音量）
```

---

## 核心特性

1. **深度改造 RustDesk AI v2.1 客户端（`rustdesk-ai-overlay/`）**
   - **零端口加密隧道**：复用 RustDesk 原生加密消息通道（`__RDAI__:` / `__RDAI_EVT__:`），同时承载分片按住说话与免提实时音频流（`stream_start` / `pcm_frame` / `barge_in` / `stream_stop`）。
   - **绿色电话默认 `35B直连` 免提连麦**：一键开启免提连麦，支持 `35B直连`（推荐默认）与 `Omni` 实时切换；移除冗余的语音播报开关与自动朗读，不劫持手机扬声器/媒体音量。
   - **歧义反问交互卡片（`ask_user`）与不可逆发消息确认**：遇到模糊指令自动弹出候选选项胶囊；聊天软件按回车发送前支持确认防误触。
   - **微信式 0ms 按住说话 + 精简软键盘模式**：原生 `Listener` 0ms 即录、顶部波形浮窗、上滑取消；键盘模式自动解锁软键盘与退格键，并折叠快捷卡片保持桌面可见。

2. **跨机器零硬编码 & 按需显存治理（`app/` & `tests/`）**
   - **通用工作区索引**（[workspace_index.py](app/workspace_index.py)）：不写死任何个人路径，支持 `WORKSPACE_ROOTS` 与 `data/custom_hotwords.txt` 扩展，任意 Linux 主机开箱即自动建立项目热词与路径映射。
   - **按需 GPU 生命周期管理**（[model_manager.py](app/model_manager.py)）：`Qwen3-ASR-1.7B`（:8006，按需秒启 / 30 分钟空闲卸载）、`MiniCPM-o 4.5`（:8005，空闲 300s 卸载）与 `MAI-UI-8B`（:8007，空闲 180s 卸载）带 AMD GTT 显存余量保护，绝不挤爆主模型。
   - **完整 L1–L5 自动化测试套件**（`tests/`）：覆盖单元测试（`test_v2_suite.py`）、实时免提 WebSocket + PTT 集成测试（`test_v2_l3_live.py`）、5 轮打断与生命周期压测（`test_v2_l5_soak.py`）以及 Flutter Widget + Dart Host E2E 测试。

---

## 目录结构

```text
recommend/
├── app/                         # 主机端 FastAPI + Wayland Portal + v2.1 智能控屏中枢
│   ├── main.py                  # HTTP + WebSocket (/ws/voice_stream, /api/voice, /api/v2/*)
│   ├── workspace_index.py       # 零硬编码通用工作区热词、IDE 最近项目与模糊路径词典
│   ├── asr_service.py           # GPU Qwen3-ASR-1.7B (上下文+热词) -> KllmQ 0.6B -> SenseVoice 三级兜底
│   ├── model_manager.py         # 按需 GPU 引擎进程管理与 GTT 余量保护 (:8006 / :8005 / :8007)
│   ├── omni_front_brain.py      # 免提直连 (precision) 与可选 MiniCPM-o 4.5 (duplex + ASR 防吞词)
│   ├── turn_detector.py         # Silero VAD v5 + Pipecat Smart Turn v3.2 (0% GPU 语调判停 & 插话检测)
│   ├── gui_grounder.py          # MAI-UI-8B 高精度图标坐标定位与 Zoom-In 局部精修
│   ├── llm_router.py            # Qwen4 受控短思考、路径映射注入、ask_user 反问与自动降级路由
│   ├── portal_desktop.py        # GNOME Wayland RemoteDesktop Portal 截图与键鼠注入
│   ├── system_ctl.py            # 应用启动、模糊目录解析、AT-SPI 焦点感知与安全命令校验
│   ├── browser_ctl.py           # Chrome CDP 标签页与对话接管
│   ├── mcp_server.py            # MCP 工具暴露接口
│   └── config.py                # 配置加载（读取本地未入库的 config.env）
├── tests/                       # L1 单元 / L3 免提实时集成 / L5 稳定性压测脚本
├── rustdesk-ai-overlay/         # RustDesk 1.5.5 -> v2.1 定制改造补丁与新增源码
│   ├── UPSTREAM_BASE.txt        # 上游基线 commit (rustdesk/rustdesk @ c8fcee5)
│   ├── rustdesk-ai.patch        # 对上游文件的最小化增量补丁
│   ├── apply_overlay.sh         # 一键将补丁和新增源码合入上游 RustDesk 仓库
│   └── files/                   # 新增 Kotlin 硬件降噪/AEC 插件、Dart AI 桥接、悬浮球抽屉与测试
├── scripts/                     # 启停、Chrome CDP、双通道部署脚本
├── config.example.env           # 配置模板（复制为 config.env 填写密钥）
└── .gitignore                   # 忽略密钥、模型权重、编译引擎、工具链与构建产物
```

---

## 快速开始

### 1. 配置并启动主机 AI 中枢
```bash
cp config.example.env config.env
# 按需编辑 config.env 填写 LOCAL_LLM_API_KEY / WORKSPACE_ROOTS 等

bash scripts/start.sh --bg
curl http://127.0.0.1:8770/api/v2/status
```

### 2. 运行自动化验证套件
```bash
PYTHONPATH=. .venv/bin/python -c "import tests.test_v2_suite as s; [getattr(s, f)() for f in dir(s) if f.startswith('test_')]; print('L1 OK')"
PYTHONPATH=. .venv/bin/python tests/test_v2_l3_live.py
PYTHONPATH=. .venv/bin/python tests/test_v2_l5_soak.py
```

### 3. 复现构建 RustDesk AI v2.1 客户端与主机端
```bash
git clone https://github.com/rustdesk/rustdesk.git rustdesk-ai
cd rustdesk-ai && git checkout c8fcee5
cd ..
bash rustdesk-ai-overlay/apply_overlay.sh ./rustdesk-ai
# 之后在 rustdesk-ai/flutter 下运行 flutter test、flutter build apk 或 flutter assemble (linux-x64)
```
