# 🏗️ SorDesk AI 系统架构与核心设计

<p align="center">
  <img src="assets/architecture.png" alt="SorDesk AI 端到端加密跨平台架构图" width="100%" />
</p>

---

## 0. 100% 纯 Rust 5-Crate 架构 (`crates/`, v2.9.0+)

为还原 RustDesk 原生高性能体验并彻底消除巨石单文件（原 `app/llm_router.py` 2,684 行）与 1.1 GB Python 虚拟环境包袱，SorDesk AI 主机中枢已全面迁移至模块化 **Cargo Workspace**：

```text
Cargo.toml (Workspace v2.9.0)
├── crates/sordesk-protocol/   # 配置读写 (config.env / settings.json) 与统一协议 DTO
├── crates/sordesk-platform/   # 编译期 OS Trait (DisplayOps / AppLauncher / DesktopController)
│   ├── linux.rs               # 零子进程 sysfs(AMD GTT/hwmon) + /proc + libc::statvfs + zbus 隐私屏/锁屏
│   ├── linux_portal.rs        # 纯 Rust zbus Wayland Portal(RemoteDesktop+ScreenCast) + PipeWire JPEG + arboard 剪贴板
│   └── windows.rs             # 纯 Rust windows-sys Win32 (GDI BitBlt截屏 / SendInput键鼠 / SC_MONITORPOWER / LockWorkStation)
├── crates/sordesk-vision/     # 音视频 DSP 与 ONNX Runtime 动态推理引擎 (ort load-dynamic)
│   ├── audio.rs               # <0.2ms 纯 Rust WAV 静音裁剪 + rustfft Whisper 80-mel 语谱图
│   ├── sensevoice.rs          # 40–57ms 纯 Rust 内置 CPU SenseVoice-Small (0.23B int8 ONNX, Kaldi Fbank+LFR+CMVN+CTC)
│   ├── turn.rs                # Silero VAD v5 + Pipecat Smart Turn v3.2 语调判停状态机
│   ├── frame.rs               # 160px 局部帧差 + Set-of-Mark 红框编号 + 视频时间码/MAI-UI 解析
│   ├── grounder.rs            # MAI-UI-8B / Qwen-VL 外部视觉定位（含 2 阶段 Zoom-In 放大精修）
│   └── ocr.rs                 # 内置 PP-OCRv6 Small ONNX 推理（直读模型元数据 18,710 字典）
├── crates/sordesk-agent/      # 可扩展 AI 编排大脑、31 项工具注册表与 MCP 网关
│   ├── playbooks.rs           # 运行时动态加载 playbooks/*.toml 声明式应用剧本（免重编）
│   ├── workspace.rs           # 跨平台工作区项目索引与 ASR 热词注入
│   ├── instant.rs             # <0.05ms 零 LLM 瞬时微指令路由（带复合句防误杀护栏）
│   ├── llm.rs                 # OpenAI 兼容 SSE 流式大脑（max_thinking_tokens=128 + 本地代理旁路 + chat_audio/whisper 双协议）
│   ├── tools/                 # 31 项工具实现 Tool Trait (ops / system / desktop 4级控屏+scroll_find+video_seek / browser_cdp)
│   ├── mcp.rs                 # 双向 Model Context Protocol (JSON-RPC 2.0) 桥接 (/api/mcp/rpc)
│   └── orchestrator.rs        # Smart Vision-Skip、after_reply 一步闭环、插话冻结与 4.5s 防死锁解冻、高危确认闸门
└── crates/sordesk-hub/        # ~10 MB 单二进制 Axum + Tokio 中枢服务（100% 兼容手机/桌面端 :8770 全部协议）
```

> **仓库内客户端组织方式**：保持轻量化补丁目录 `rustdesk-ai-overlay/`（基于上游 RustDesk 1.5.5），不将巨型上游仓库塞进主代码库，兼顾清晰 Git 历史与 AGPL-3.0 合规。

---

## 1. 零额外端口暴露的端到端加密通道

- **本机强回环隔离**：主机 AI 中枢默认仅绑定 `127.0.0.1:8770`，彻底杜绝公网 IPv4 / IPv6 扫描探测风险。
- **复用 RustDesk 加密隧道**：手机端与电脑端之间的语音分片、实时 PCM16 免提音频流、AI 控制指令、模型设置同步、以及极速运维遥测全部封装为 `__RDAI__:` / `__RDAI_EVT__:` JSON 帧，复用 RustDesk 原生端到端加密通道，**无需额外开放任何公网端口**，P2P 直连与自建中继均可无缝工作。
- **单源配置实时同步**：被控主机是唯一配置真源（Single Source of Truth）。无论你在电脑端左侧栏「SorDesk AI」还是手机端右上角配置图标修改主大脑 URL / Key，都实时读写被控主机并即时生效。

---

## 2. 4 级精准桌面控屏路由

SorDesk AI 摒弃“每步都全屏截图让大模型瞎猜像素坐标”的低效方式，采用 **4 级快慢分层精准路由**：

| 级别 | 适用场景 | 执行引擎 | 典型延迟 | 核心优势 |
| :---: | :--- | :--- | :---: | :--- |
| **L1** | 浏览器内网页 | **Chrome CDP DOM 直控** | `< 20 ms` | 精确读取网页 DOM、点击文本/按钮、精确控制 HTML5 `<video>` 播放进度 |
| **L2** | 原生桌面软件 | **Windows COM STA UIA / Linux 单线程 AT-SPI** | `10–30 ms` | 读取真实系统控件边界框；Linux 端严格单 OS 线程串行调用，彻底根除 `libdbus` 多线程竞态 |
| **L3** | 通用带文字界面 | **内置 PP-OCRv6 Small + 局部 160px 帧差校验** | `~280 ms` | 纯 CPU 0 显存；含 `0-LLM desktop_scroll_find` 自动滚动找目标与校准式视频时间码跳转 |
| **L4** | 无文字纯小图标 | **外部 GUI 视觉定位 API（如 MAI-UI-8B）或主大脑兜底** | 按需触发 | 仅在找不到文字控件时按需调用，支持 2 阶段局部放大精修 |

---

## 3. 语音识别与免提全双工链路

- **按住说话（Push-to-Talk）**：Android 原生 `Listener` 0ms 瞬时起录 → `<1ms` 首尾静音裁剪 → 内置 CPU SenseVoice-Small (0.23B) 或外部高精度 ASR API（如 Qwen3-ASR / Whisper / 硅基流动）并行识别 + 后台非阻塞视觉预热。
- **免提直连（绿色电话）**：Android 硬件 AEC 回声消除 → 实时 16kHz PCM16 流 → **Silero VAD v5** 毫秒级人声检测 + **Pipecat Smart Turn v3.2** 语调级判停（思考停顿 1 秒不瞎切句）→ 开口插话瞬间冻结慢脑下一步点击，短咳噪声自动解冻防死锁。
- **0ms 后台热词与工作区索引**：后台每 2.5 秒纯 CPU 增量刷新屏幕热词（零 AT-SPI 压力），并自动扫描常见代码工作区目录名与 IDE 最近项目，大幅提升中英文混合软件/文件夹识别率。

---

## 4. 极速运维、隐私息屏与虚拟显示器 (`app/display_ctl.py`)

| 功能 | Linux 实现 | Windows 实现 | 耗时 |
| :--- | :--- | :--- | :---: |
| **极速硬件遥测** | `/sys/class/drm/card*/device/mem_info_gtt_*` + `hwmon` 温度 + `/proc/meminfo` + `nvidia-smi` 兜底 | `GlobalMemoryStatusEx` + `shutil.disk_usage` + `nvidia-smi` | `< 25 ms` (0 LLM) |
| **本地隐私息屏** | GNOME Wayland `org.gnome.Mutter.DisplayConfig.PowerSaveMode`（保留 PipeWire 控屏流）/ X11 DPMS | `Win32 SendMessageW(SC_MONITORPOWER, 2)` 息屏 + 唤醒 | `< 40 ms` |
| **一键锁屏** | `org.gnome.ScreenSaver.Lock` / `loginctl lock-session` | `Win32 LockWorkStation()` | `< 40 ms` |
| **无头虚拟显示器** | 内核 `vkms` 模块（`scripts/enable_linux_virtual_display.sh`） | 内置 `RustDeskIddDriver / Amyuni IDD`（`scripts/setup_windows_virtual_display.ps1`） | 开机持久化 |

---

## 5. 实测性能与稳定性基线

- **内置纯 CPU 底座总占用**：约 `250 MB` 磁盘空间，`0 MiB` GPU 显存。
- **1ms 极速微指令直通**：暂停/继续、刷新、返回/前进、保存、放大/缩小、静音/音量调节等高频操作直接 0-LLM 本地执行。
- **SSE 实时流式思考回显**：主大脑推理首个 `thought` 字段生成瞬间即推送到手机端进度条，消除黑盒等待焦虑。
- **智能视觉跳过 (Smart Vision-Skip)**：纯问答、查显存、打开软件、终端查询等非视觉指令跳过截图编码，响应提速 2–3 倍。

---

<p align="center">
  <a href="../README.md">← 返回首页</a> · <a href="download.md">下载中心</a> · <a href="development.md">源码构建与开发 →</a>
</p>
