# Recommend v2.2 — RustDesk AI 开箱即用语音控屏一体框架

一体化远程控制与 **AI 语音控屏** 系统：将原生 **RustDesk 1.5.5** 低延迟远控与「**内置零配置 CPU 底座 + 标准化 OpenAI 可插拔大模型接口**」融合成单一软件，手机（Android）无需切换 App、无需暴露额外端口，直接通过 RustDesk 端到端加密通道完成「画面操控 + 免提 35B 直连连麦（Smart Turn v3.2 语调判停 + 随时开口打断）+ 微信式按住说话 + 高精度桌面执行」。

---

## v2.2 架构：零依赖内置底座 + 3 组可插拔 OpenAI 兼容接口

### 第 1 层：内置零配置底座（纯 CPU ~250 MB，无独显/无 KllmQ 装上即跑）
- **语调判停 & 语音插话**：`Silero VAD v5 + Pipecat Smart Turn v3.2`（10 MB INT8 ONNX，~18ms，520ms 停顿防切句）
- **屏幕文字定位 OCR**：内置 `RapidOCR (PP-OCRv4 CPU)`（~15 MB，零外部服务依赖；检测到外置侧车时亦可自动加速复用）
- **基础语音识别保底**：内置 `SenseVoice-Small`（~0.23B / 230 MB INT8 ONNX，~100ms 纯 CPU）
- **通用跨机工作区词典**：[workspace_index.py](app/workspace_index.py) 自动扫描 `$HOME` 项目与 VSCode/Antigravity/Cursor 最近目录，零路径硬编码

### 第 2 层：标准化可插拔模型接口（全部兼容 OpenAI `URL + Key + Model`，可在网页设置页一键配置与测速）
| 模块 | 必填 / 可选 | 留空默认行为 | 可接入示例 |
| :--- | :---: | :--- | :--- |
| **① 主大脑 VLM** | **必填（唯一）** | — | 本地 **Ollama** / **LM Studio** / **llama.cpp** / **KllmQ**，或云端 **阿里云百炼 Qwen-VL** / **OpenAI** / **豆包** / 任意中转站 |
| **② 高精度语音 ASR** | 可选增强 | 自动走本机 GPU `Qwen3-ASR-1.7B`（如有权重）→ 内置 CPU `SenseVoice` | 硅基流动 / OpenAI Whisper / 远端 `Qwen3-ASR-1.7B` |
| **③ 无文字图标定位 GUI** | 可选增强 | 自动走本机按需 `MAI-UI-8B`（如有权重）→ 主大脑看图兜底 | 远端或云端 `MAI-UI-8B` / `UI-TARS` |

---

## 目录结构

```text
recommend/
├── app/                         # 主机端 FastAPI + Wayland Portal + v2.2 通用控屏中枢
│   ├── main.py                  # HTTP + WebSocket (/ws/voice_stream, /api/settings/test, /api/providers/presets)
│   ├── ocr_service.py           # 内置 RapidOCR (PP-OCRv4 CPU 零依赖) + 可选外置 OCR 自动路由
│   ├── workspace_index.py       # 零硬编码通用工作区热词、IDE 最近项目与模糊路径词典
│   ├── asr_service.py           # 外部可插拔 ASR -> 本机 GPU Qwen3-ASR-1.7B -> KllmQ -> 内置 SenseVoice 四级链路
│   ├── gui_grounder.py          # 外部可插拔 GUI 定位 -> 本机按需 MAI-UI-8B -> 主大脑视觉降级
│   ├── model_manager.py         # 按需 GPU 引擎进程管理与 GTT 余量保护 (:8006 / :8005 / :8007)
│   ├── omni_front_brain.py      # 免提直连 (precision) 与可选 MiniCPM-o 4.5 (duplex + ASR 防吞词)
│   ├── turn_detector.py         # Silero VAD v5 + Pipecat Smart Turn v3.2 (0% GPU 语调判停 & 插话检测)
│   ├── llm_router.py            # 通用 OpenAI 兼容主大脑路由、路径映射注入、ask_user 反问与自动重试
│   ├── portal_desktop.py        # GNOME Wayland RemoteDesktop Portal 截图与键鼠注入
│   ├── system_ctl.py            # 应用启动、模糊目录解析、AT-SPI 焦点感知与安全命令校验
│   ├── browser_ctl.py           # Chrome CDP 标签页与对话接管
│   ├── static/                  # 可视化设置面板（一键厂商预设 + 实时连通性测试）
│   └── config.py                # 配置加载（读取本地未入库的 config.env 与 data/settings.json）
├── tests/                       # L1 单元 & 零依赖 RapidOCR / L3 全链路集成 / L5 压测脚本
├── rustdesk-ai-overlay/         # RustDesk 1.5.5 -> v2.1 定制改造补丁与新增源码
├── scripts/                     # 启停、Chrome CDP、双通道部署脚本
├── requirements.txt             # Python 一键依赖清单
├── config.example.env           # 配置模板（复制为 config.env 或直接在网页设置面板填写）
└── .gitignore                   # 忽略密钥、模型权重、编译引擎、工具链与构建产物
```

---

## 快速开始（任意 Linux 主机 3 步开箱即用）

### 1. 安装依赖并启动主机中枢
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.env config.env
bash scripts/start.sh --bg
```

### 2. 打开可视化设置面板填入主大脑（免改文件）
在浏览器打开 `http://127.0.0.1:8770`，点击右上角 **⚙ 设置**：
- 在 **① 主大脑 VLM** 点击预设模板（如 `Ollama`、`LM Studio`、`阿里云百炼`、`OpenAI / 中转` 或 `本机 KllmQ`），填入 `Base URL / Key / Model`；
- 点击 **「测试连通」** 变绿后保存即可立即使用（OCR、VAD 判停、基础语音均已内置开箱就绪；高精度 ASR 与图标定位可按需展开填选）。

### 3. 运行自动化验证套件
```bash
PYTHONPATH=. .venv/bin/python -c "import tests.test_v2_suite as s; [getattr(s, f)() for f in dir(s) if f.startswith('test_')]; print('L1 OK')"
PYTHONPATH=. .venv/bin/python tests/test_v2_l3_live.py
PYTHONPATH=. .venv/bin/python tests/test_v2_l5_soak.py
```
