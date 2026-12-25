# 🛠️ 开发、源码构建与发布指南

本仓库同时维护：
1. **100% 纯 Rust 主机 AI 与桌控中枢 (`crates/` + `playbooks/`, v2.9.0+ 默认主引擎)**：5-Crate Cargo Workspace（Axum + Tokio + `zbus` Wayland Portal / `windows-sys` Win32 + `ort` SenseVoice/PP-OCRv6/Smart Turn + 31 项工具 + 双向 MCP JSON-RPC 2.0），单文件 ~13 MB 二进制，与手机/桌面客户端 100% 协议兼容。
2. **RustDesk 1.5.5 开源客户端补丁层 (`rustdesk-ai-overlay/`)**：包含全部自定义 Kotlin / Dart 源码、SorDesk AI 全平台图标以及针对上游 `rustdesk` 1.5.5 的干净补丁 `rustdesk-ai.patch`。
3. **Python 旧版参考归档 (`app/`)**：保留作历史对照与旧环境回退，生产部署默认运行纯 Rust `sordesk-hub`。

---

## 0. Rust 原生中枢构建、测试与扩展开发

```bash
# 运行全部 5 个 Crate 的单元测试与 live ONNX / MCP / sysfs 集成测试
cargo test --workspace

# 一键编译优化版 release 单二进制 (target/release/sordesk-hub, ~9.5 MB)
bash scripts/build_rust_hub.sh

# 启动 Rust 原生中枢（默认监听 127.0.0.1:8770，与手机/桌面客户端无缝兼容）
./target/release/sordesk-hub
```

### 扩展自定义应用剧本与 MCP 工具
- **新增应用操控捷径（免编译）**：直接在 [`playbooks/`](../playbooks/builtin.toml) 新增任意 `.toml` 文件即可实时生效。
- **新增 Rust 内置工具**：在 `crates/sordesk-agent/src/tools/` 实现 `Tool` Trait 并在 `ToolRegistry::with_builtins()` 注册，即自动同步暴露给 LLM 对话与 MCP 端点 `POST /api/mcp/rpc`。
- **外部 Agent 接入 SorDesk MCP**：向 `http://127.0.0.1:8770/api/mcp/rpc` 发送标准 JSON-RPC 2.0 请求（支持 `initialize` / `tools/list` / `tools/call`，自动执行高危操作拦截）。

---

## 1. 本地开发环境启动

### Linux (Ubuntu / Debian)
```bash
git clone https://github.com/Fou-out-keep/SorDesk.git sordesk-ai
cd sordesk-ai
bash scripts/setup.sh
.venv/bin/python -m app.run_dual
```

### Windows 10 / 11 (PowerShell)
```powershell
git clone https://github.com/Fou-out-keep/SorDesk.git sordesk-ai
cd sordesk-ai
powershell -ExecutionPolicy Bypass -File scripts\build_windows_bundle.ps1 -OutDir build\win_bundle -DownloadModels
.\build\win_bundle\hub\python\python.exe -m app.run_dual
```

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
flutter build apk --release --target-platform=android-arm64 --build-name=2.7.0 --build-number=2090

# 4. Windows 端：构建 Flutter Windows 客户端并打入 Inno Setup 集成包
flutter build windows --release --build-name=2.7.0
iscc /DAppVersion=2.7.0 ..\..\packaging\windows\recommend-ai.iss
```

---

## 3. 自动化测试与验证套件

### Python 后端 L1 单元测试 + L5 稳定性压测
```bash
# 语法编译检查
.venv/bin/python -m py_compile app/*.py tests/*.py

# 运行全套 L1 单元测试（含多级控屏、AT-SPI 并发锁、跨平台 Windows 驱动、极速运维与隐私屏）
PYTHONPATH=. .venv/bin/python -c "import inspect, tests.test_v2_suite as m; [f() for n, f in inspect.getmembers(m, inspect.isfunction) if n.startswith('test_')]; print('ALL L1 PASSED')"

# 运行 L5 端到端稳定性回归（需主机引擎在线）
PYTHONPATH=. .venv/bin/python tests/test_v2_l5_soak.py --rounds 3
```

### Flutter UI 组件与加密 RPC 回归测试
```bash
cd rustdesk-ai/flutter
flutter test test/ai_voice_overlay_widget_test.dart
```

---

## 4. CI/CD 自动构建与发版

本仓库已配置 `.github/workflows/release.yml`：
- 推送 `v*` 标签（如 `git tag v2.7.0 && git push origin v2.7.0`）或在 GitHub Actions 手动触发 `workflow_dispatch`，自动完成：
  1. Linux & Windows 双平台 Python 后端编译与依赖测试；
  2. 拉取 RustDesk 1.5.5 + 应用 `rustdesk-ai-overlay/` 构建 `sordesk-ai-v*-android-arm64.apk`；
  3. 在 `windows-latest` 构建嵌入式 Python + 250 MB CPU 底座 + Inno Setup 集成安装包 `sordesk-ai-v*-windows-x64-setup.exe`；
  4. 自动生成 `SHA256SUMS.txt` 并发布 Release。
- GitHub 仓库发布时，只需在 Gitee「发行版 (Releases)」页面新建对应 Tag 并上传 `dist/` 目录下的安装包与 `SHA256SUMS.txt` 即可（安装包二进制文件已加入 `.gitignore`，不会污染 Git 源码历史）。

---

## 5. AGPL-3.0 开源合规说明

- 保留根目录 `LICENSE`（GNU AGPL v3.0）与 `NOTICE`（注明上游 RustDesk 1.5.5 版权归属）。
- 修改任何 `rustdesk-ai/` 上游源码后，需同步更新 `rustdesk-ai-overlay/rustdesk-ai.patch` 与 `rustdesk-ai-overlay/files/` 并一并开源提交。

---

<p align="center">
  <a href="../README.md">← 返回首页</a> · <a href="download.md">下载中心</a> · <a href="architecture.md">系统架构</a>
</p>
