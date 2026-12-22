# Recommend — RustDesk AI 远控 + 语音控屏一体框架

面向 **Ubuntu 24.04 GNOME Wayland (AMD Ryzen AI Max+ 395)** 的一体化远程控制与 AI 语音操控系统：将原生 **RustDesk 1.5.5** 低延迟远控与本地/云端多大脑 **AI 视觉语音控屏** 融合成单一软件，手机（Android）无需切换 App、无需暴露额外端口，直接通过 RustDesk 端到端加密通道完成「画面操控 + 微信式按住说话 + 多模型视觉反思执行」。

---

## 核心特性

1. **深度改造 RustDesk AI 客户端（`rustdesk-ai-overlay/`）**
   - **零端口加密隧道**：复用 RustDesk 原生加密消息通道（`__RDAI__:` / `__RDAI_EVT__:`），P2P 与自建中继均可用，自动分片传输语音。
   - **微信式 0ms 按住说话**：采用原生 `Listener` 消除手势竞技场冲突，按下 0ms 即录、顶部实时麦克风音量波形浮窗、上滑 `>60px` 取消发送、空语音/短按明确提示。
   - **精简软键盘模式 & 退格键修复**：点 AI 抽屉键盘按钮自动解锁 `FLAG_ALT_FOCUSABLE_IM` 并关闭 `RawKeyFocusScope` 按键抢占（退格删除正常），同时收起快捷卡片保持上方远程桌面可见。
   - **边缘吸附悬浮球 + 半透明控制抽屉**：支持 `Qwen4 本地` / `GPT 云端` / `智能混合` 一键切换与语音播报开关。

2. **主机端低开销 AI 控屏编排中枢（`app/`）**
   - **GNOME Wayland 原生 Portal 截图与键鼠注入**（[portal_desktop.py](app/portal_desktop.py)）：4fps 低开销按需 JPEG 帧采样，不与 RustDesk 抢 VAAPI 硬件编码器。
   - **零 GPU 语音识别与屏幕 OCR 协同**（[asr_service.py](app/asr_service.py)）：接入 KllmQ 侧车 `Qwen3-ASR-0.6B`（支持当前屏幕热词纠错）+ `PP-OCRv4`（带 `frame_seq` 帧级缓存）。
   - **多大脑智能路由与自动降级**（[llm_router.py](app/llm_router.py)）：
     - 默认 `Qwen4 本地`；当本地引擎满载或离线（`502`/连接失败）时自动无感降级至云端 OpenAI 或本机常驻多模态备用引擎（如 `Gemma-4-E2B`）。
     - 支持 1024px 视觉缩放、并行 OCR/缩放/帧指纹、画面变化检测防死循环（Loop Breaker）、敏感命令确认弹窗与多轮上下文反思。
   - **Chrome CDP 精准网页接管**（[browser_ctl.py](app/browser_ctl.py)）与 **MCP Server**（[mcp_server.py](app/mcp_server.py)）。

---

## 目录结构

```text
recommend/
├── app/                     # 主机端 FastAPI + Wayland Portal + 多模型 AI 编排中枢
│   ├── main.py              # HTTP / WebSocket 接口 (/api/voice, /api/task, /ws/control)
│   ├── llm_router.py        # 多大脑视觉规划、反思、防死循环与自动降级路由
│   ├── asr_service.py       # Qwen3-ASR-0.6B 语音识别与 SenseVoice 兜底
│   ├── portal_desktop.py    # GNOME Wayland RemoteDesktop Portal 截图与键鼠注入
│   ├── system_ctl.py        # 应用启动、系统状态快照、安全命令校验与 Freefall 封装
│   ├── browser_ctl.py       # Chrome CDP 标签页与对话接管
│   ├── mcp_server.py        # MCP 工具暴露接口
│   ├── tunnel_ctl.py        # 外网 HTTPS 隧道控制
│   ├── config.py            # 配置加载（读取本地未入库的 config.env）
│   └── static/              # Web 调试与 PWA 控制台前端
├── rustdesk-ai-overlay/     # RustDesk 1.5.5 定制改造补丁与新增源码
│   ├── UPSTREAM_BASE.txt    # 上游基线 commit (rustdesk/rustdesk @ c8fcee5)
│   ├── rustdesk-ai.patch    # 对上游 7 个文件的最小化增量补丁
│   ├── apply_overlay.sh     # 一键将补丁和新增源码合入上游 RustDesk 仓库
│   └── files/               # 新增 Kotlin 录音插件、Dart AI 桥接、悬浮球抽屉与单测
├── scripts/                 # 启停、Chrome CDP、双通道部署脚本
├── config.example.env       # 配置模板（复制为 config.env 填写密钥）
└── .gitignore               # 忽略密钥、模型权重、工具链与构建产物
```

---

## 快速开始

### 1. 配置并启动主机 AI 中枢
```bash
cp config.example.env config.env
# 按需编辑 config.env 填写 LOCAL_LLM_API_KEY / OPENAI_API_KEY 等

bash scripts/start.sh --bg
```

### 2. 复现构建 RustDesk AI 客户端
```bash
git clone https://github.com/rustdesk/rustdesk.git rustdesk-ai
cd rustdesk-ai && git checkout c8fcee5
cd ..
bash rustdesk-ai-overlay/apply_overlay.sh ./rustdesk-ai
# 之后在 rustdesk-ai/flutter 下运行 flutter test 与 flutter build apk
```
