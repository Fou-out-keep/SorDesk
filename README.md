# Recommend v2.0 — RustDesk AI 全双工快慢双脑语音控屏一体框架

面向 **Ubuntu 24.04 GNOME Wayland (AMD Ryzen AI Max+ 395)** 的一体化远程控制与 **全双工 AI 语音控屏** 系统：将原生 **RustDesk 1.5.5** 低延迟远控与本地/云端 **快慢双脑解耦架构** 融合成单一软件，手机（Android）无需切换 App、无需暴露额外端口、无需部署 LiveKit，直接通过 RustDesk 端到端加密通道完成「画面操控 + 原生全双工实时通话（硬件回声消除 AEC + 毫秒级随时打断）+ 微信式按住说话 + 高精度图标定位执行」。

---

## v2.0 核心架构（快慢双脑解耦 + 按需显存治理）

```text
手机 RustDesk AI v2.0 (Android 硬件 AEC/NS/AGC + AudioTrack 同 Session 播放)
   │  RustDesk 原生加密信道 (__RDAI__: / __RDAI_EVT__:) — 0 额外端口 / P2P & 中继通用
   ▼
主机 Recommend Hub v2.0 (FastAPI + WebSocket /ws/voice_stream)
   ├── 【0% GPU 语调判停 & 随时插话】Silero VAD v5 + Pipecat Smart Turn v3.2 (8.68MB INT8 ONNX, ~16ms)
   ├── 【快脑：原生全双工前台 (按需启停)】MiniCPM-o 4.5 (9B Q4_K_M, ROCm HIP gfx1151 llama-omni-server :8005)
   │     ├── 纯聊天/看屏问答/歧义追问 → 绕过 ASR 直接听原声 + 看桌面回复
   │     ├── 中途插话打断 → 毫秒级停播并中止后台动作
   │     └── 清晰操控指令 → 语音秒回 + 异步派单慢脑
   ├── 【慢脑：深度推理与多工具总控】Qwen4-35B-A3B (KllmQ Halo-HIP :8731, 受控短思考 + 歧义反问 ask_user)
   │     ├── 优先路径：Shell / Chrome CDP / Wayland Portal / PP-OCRv4
   │     ├── 疑难纯图标兜底 (按需启停)：MAI-UI-8B (Q4_K_M + mmproj-Q8_0, Vulkan :8007, 像素级精准点击)
   │     └── 故障无感降级：本地 502/离线时自动切换云端 OpenAI / 备用本机多模态引擎
   └── 【0% GPU 流式中文语音播报】Kokoro v1.1 中文神经网络流式 TTS (200ms PCM16 分片, RTF≈0.18, 可选外接 Qwen3-TTS)
```

---

## 核心特性

1. **深度改造 RustDesk AI v2.0 客户端（`rustdesk-ai-overlay/`）**
   - **零端口加密隧道**：复用 RustDesk 原生加密消息通道（`__RDAI__:` / `__RDAI_EVT__:`），同时承载分片按住说话与全双工实时音频流（`stream_start` / `pcm_frame` / `tts_chunk` / `barge_in` / `stream_stop`）。
   - **一键全双工免提通话 + 硬件回声消除**：Android 原生 `AudioRecord(VOICE_COMMUNICATION)` 绑定 `AcousticEchoCanceler` + `NoiseSuppressor` + `AutomaticGainControl`，与 `AudioTrack` 共享 `audioSessionId` 实现外放不自触发，支持 `Omni` / `轻量` 一键切换与毫秒级打断。
   - **歧义反问交互卡片（`ask_user`）**：遇到模糊指令（如「发消息给小王」）自动弹出候选选项胶囊，点击即刻恢复后台任务继续执行。
   - **微信式 0ms 按住说话 + 精简软键盘模式**：原生 `Listener` 0ms 即录、顶部波形浮窗、上滑取消；键盘模式自动解锁 `FLAG_ALT_FOCUSABLE_IM` 与 `RawKeyFocusScope` 退格键，并折叠快捷卡片保持桌面可见。

2. **主机端按需显存治理与全链路验证（`app/` & `tests/`）**
   - **按需 GPU 生命周期管理**（[model_manager.py](app/model_manager.py)）：`MiniCPM-o 4.5`（空闲 300s 卸载）与 `MAI-UI-8B`（空闲 180s 卸载）按需拉起与自动释放，与常驻 `Qwen4-35B` 错峰共享统一内存。
   - **完整 L1–L5 自动化测试套件**（`tests/`）：覆盖单元测试（`test_v2_suite.py`）、实时全双工 WebSocket 集成测试（`test_v2_l3_live.py`）、5 轮压力与防切句测试（`test_v2_l5_soak.py`）以及 Flutter Widget + Dart-to-Hub 全双工 E2E 测试。

---

## 目录结构

```text
recommend/
├── app/                         # 主机端 FastAPI + Wayland Portal + v2.0 双脑编排中枢
│   ├── main.py                  # HTTP + WebSocket (/ws/voice_stream, /api/v2/*, /api/task/clarify, /api/tts/synthesize)
│   ├── model_manager.py         # 按需 GPU 引擎进程管理与空闲自动卸载 (MiniCPM-o 4.5 :8005 / MAI-UI-8B :8007)
│   ├── omni_front_brain.py      # 全双工前台适配 (MiniCPM-o 4.5 / 模块化轻量 / 可选云端 Realtime)
│   ├── turn_detector.py         # Silero VAD v5 + Pipecat Smart Turn v3.2 (0% GPU 语调判停 & 插话检测)
│   ├── tts_service.py           # Kokoro v1.1 流式中文 CPU TTS (200ms PCM16 分片 + 即时打断)
│   ├── gui_grounder.py          # MAI-UI-8B 高精度图标坐标定位工具
│   ├── llm_router.py            # Qwen4 受控短思考、ask_user 歧义反问、desktop_gui_click 与自动降级路由
│   ├── asr_service.py           # Qwen3-ASR-0.6B 语音识别与 SenseVoice 兜底
│   ├── portal_desktop.py        # GNOME Wayland RemoteDesktop Portal 截图与键鼠注入
│   ├── system_ctl.py            # 应用启动、系统状态快照、安全命令校验与 Freefall 封装
│   ├── browser_ctl.py           # Chrome CDP 标签页与对话接管
│   ├── mcp_server.py            # MCP 工具暴露接口
│   └── config.py                # 配置加载（读取本地未入库的 config.env）
├── tests/                       # L1 单元 / L3 全双工实时集成 / L5 稳定性压测脚本
├── rustdesk-ai-overlay/         # RustDesk 1.5.5 -> v2.0 定制改造补丁与新增源码
│   ├── UPSTREAM_BASE.txt        # 上游基线 commit (rustdesk/rustdesk @ c8fcee5)
│   ├── rustdesk-ai.patch        # 对上游文件的最小化增量补丁
│   ├── apply_overlay.sh         # 一键将补丁和新增源码合入上游 RustDesk 仓库
│   └── files/                   # 新增 Kotlin AEC/双工音频插件、Dart AI 桥接、悬浮球抽屉与测试
├── scripts/                     # 启停、Chrome CDP、双通道部署脚本
├── config.example.env           # 配置模板（复制为 config.env 填写密钥）
└── .gitignore                   # 忽略密钥、模型权重、编译引擎、工具链与构建产物
```

---

## 快速开始

### 1. 配置并启动主机 AI 中枢
```bash
cp config.example.env config.env
# 按需编辑 config.env 填写 LOCAL_LLM_API_KEY / OPENAI_API_KEY 等

bash scripts/start.sh --bg
curl http://127.0.0.1:8770/api/v2/status
```

### 2. 运行自动化验证套件
```bash
PYTHONPATH=. .venv/bin/python tests/test_v2_suite.py
PYTHONPATH=. .venv/bin/python tests/test_v2_l3_live.py
PYTHONPATH=. .venv/bin/python tests/test_v2_l5_soak.py
```

### 3. 复现构建 RustDesk AI v2.0 客户端与主机端
```bash
git clone https://github.com/rustdesk/rustdesk.git rustdesk-ai
cd rustdesk-ai && git checkout c8fcee5
cd ..
bash rustdesk-ai-overlay/apply_overlay.sh ./rustdesk-ai
# 之后在 rustdesk-ai/flutter 下运行 flutter test、flutter build apk 或 flutter assemble (linux-x64)
```
