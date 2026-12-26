# 🛠️ 开发、源码构建与发布指南

本仓库采用 **100% 纯 Rust 主机中枢 + 轻量 RustDesk 1.5.5 客户端补丁** 双层结构：
1. **100% 纯 Rust 主机 AI 与桌控中枢 (`crates/` + `playbooks/`, v2.9.0+)**：5-Crate Cargo Workspace（Axum + Tokio + `zbus` Wayland Portal / `windows-sys` Win32 + `ort` SenseVoice/PP-OCRv6/Smart Turn + 31 项工具 + 双向 MCP JSON-RPC 2.0），单文件 ~13 MB 二进制，与手机/桌面客户端 100% 协议兼容。
2. **RustDesk 1.5.5 开源客户端补丁层 (`rustdesk-ai-overlay/`)**：包含全部自定义 Kotlin / Dart 源码、SorDesk AI 全平台图标以及针对上游 `rustdesk` 1.5.5 的干净补丁 `rustdesk-ai.patch`。

---

## 1. Rust 原生中枢构建、测试与本地启动

```bash
git clone https://github.com/Fou-out-keep/SorDesk.git sordesk-ai
cd sordesk-ai

# 运行全部 5 个 Crate 的单元测试与 live ONNX / MCP / sysfs 集成测试
cargo test --workspace --release

# 一键编译优化版 release 单二进制 (bin/sordesk-hub, ~13 MB)
bash scripts/setup.sh

# 前台或后台（systemd 常驻）启动中枢（默认监听 127.0.0.1:8770）
bash scripts/start.sh --bg
```

### 扩展自定义应用剧本与 MCP 工具
- **新增应用操控捷径（免编译）**：直接在 [`playbooks/`](../playbooks/builtin.toml) 新增任意 `.toml` 文件即可实时生效。
- **新增 Rust 内置工具**：在 `crates/sordesk-agent/src/tools/` 实现 `Tool` Trait 并在 `ToolRegistry::with_builtins()` 注册，即自动同步暴露给 LLM 对话与 MCP 端点 `POST /api/mcp/rpc`。
- **外部 Agent 接入 SorDesk MCP**：向 `http://127.0.0.1:8770/api/mcp/rpc` 发送标准 JSON-RPC 2.0 请求（支持 `initialize` / `tools/list` / `tools/call`，自动执行高危操作拦截）。

---

## 2. 从上游 RustDesk 1.5.5 应用补丁并构建客户端

```bash
# 1. 拉取上游 RustDesk 1.5.5
git clone --depth 1 --branch 1.5.5 https://github.com/rustdesk/rustdesk.git rustdesk-ai

# 2. 一键打入 SorDesk AI 补丁、自定义模块与图标
bash rustdesk-ai-overlay/apply_overlay.sh rustdesk-ai

# 3. 构建 Android ARM64 APK
cd rustdesk-ai/flutter
flutter pub get
flutter build apk --release --target-platform=android-arm64 --split-per-abi --build-name=4.1.0 --build-number=4100

# 4. Windows 端：构建 Rust 中枢 + Flutter Windows 客户端并打入 Inno Setup 集成包
cargo build --release --bin sordesk-hub
flutter build windows --release --build-name=4.1.0
iscc /DAppVersion=4.1.0 ..\..\packaging\windows\recommend-ai.iss
```

---

## 3. 自动化测试与验证套件

### Rust 5-Crate 全量单元与实时 ONNX/MCP 测试
```bash
cargo test --workspace --release -- --nocapture
```
覆盖：
- `sordesk-protocol`：配置解析、主大脑网关复用
- `sordesk-platform`：零子进程 Linux `sysfs`/`zbus` 遥测、跨平台键码映射
- `sordesk-vision`：`<0.2ms` WAV 静音裁剪、Whisper 80-mel 语谱图、Silero VAD v5 + Smart Turn v3.2、PP-OCRv6 18,710 字典、40ms 纯 Rust SenseVoice-Small 中英实测、Set-of-Mark 与视频时间码解析
- `sordesk-agent`：`<0.05ms` 瞬时微指令护栏、TOML 剧本加载、SSE 流式思考、Smart Vision-Skip、MCP JSON-RPC 2.0 及高危 Shell 拦截

### Flutter UI 组件与加密 RPC 回归测试
```bash
cd rustdesk-ai/flutter
flutter test test/ai_voice_overlay_widget_test.dart
```

---

## 4. CI/CD 自动构建与发版

本仓库已配置 `.github/workflows/release.yml`：
- 推送 `v*` 标签（如 `git tag v4.1.0 && git push github v4.1.0`）或在 GitHub Actions 手动触发 `workflow_dispatch`，自动完成：
  1. Linux & Windows 双平台 `cargo test --workspace`；
  2. 编译 `sordesk-hub-v*-linux-amd64` 与 `sordesk-hub-v*-windows-x64.exe` 原生单二进制；
  3. 拉取 RustDesk 1.5.5 + 应用 `rustdesk-ai-overlay/` 构建 `sordesk-ai-v*-android-arm64.apk` 与 `sordesk-ai-v*-linux-amd64.deb`；
  4. 在 `windows-latest` 打包 `sordesk-hub.exe` + Flutter Windows 客户端 + 虚拟显示器驱动为 Inno Setup 集成安装包 `sordesk-ai-v*-windows-x64-setup.exe`；
  5. 自动生成 `SHA256SUMS.txt` 并发布 GitHub Release。

---

## 5. AGPL-3.0 开源合规说明

- 保留根目录 `LICENSE`（GNU AGPL v3.0）与 `NOTICE`（注明上游 RustDesk 1.5.5 版权归属）。
- 修改任何 `rustdesk-ai/` 上游源码后，需同步更新 `rustdesk-ai-overlay/rustdesk-ai.patch` 与 `rustdesk-ai-overlay/files/` 并一并开源提交。

---

<p align="center">
  <a href="../README.md">← 返回首页</a> · <a href="download.md">下载中心</a> · <a href="architecture.md">系统架构</a>
</p>
