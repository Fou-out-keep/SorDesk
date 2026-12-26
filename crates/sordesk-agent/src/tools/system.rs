use super::{Tool, ToolContext};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use std::time::Duration;
use tokio::process::Command;

pub struct OpenAppTool;

#[async_trait]
impl Tool for OpenAppTool {
    fn name(&self) -> &str {
        "open_app"
    }
    fn description(&self) -> &str {
        "在宿主机桌面打开任意已安装软件或 IDE 项目（自动扫描系统应用列表/快捷方式，支持中英文名如 Chrome/VSCode/微信/飞书/Obsidian/Inkscape/画图/计算器/终端/文件管理器；传 name=\"list\" 可列出本机已安装桌面应用；传 path 自动解析工作区目录；传 url 直接打开网页）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "name": { "type": "string", "description": "应用名或别名（如 chrome / vscode / wechat / feishu / inkscape / mspaint / calculator / terminal / files，或传 list 列出本机已安装应用）" },
                "path": { "type": "string", "description": "可选工作区目录或项目名（配合 vscode/code）" },
                "url": { "type": "string", "description": "可选网址（配合浏览器）" }
            },
            "required": ["name"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let name = args["name"]
            .as_str()
            .or_else(|| args["app"].as_str())
            .unwrap_or("")
            .trim();
        let url = args["url"]
            .as_str()
            .or_else(|| args["arg"].as_str())
            .map(str::trim)
            .filter(|s| s.starts_with("http://") || s.starts_with("https://") || s.contains(".com") || s.contains(".cn") || s.contains(".org"));

        if let Some(u) = url {
            let browser = if name.is_empty() { None } else { Some(name) };
            let msg = ctx.app_launcher.open_url(u, browser)?;
            ctx.desktop.record_launched_app(browser.unwrap_or("chrome"));
            return Ok(json!({ "ok": true, "url": u, "message": msg }));
        }
        let low = name.to_lowercase();
        if matches!(low.as_str(), "list" | "list_apps" | "installed") {
            let apps = ctx.app_launcher.list_installed_apps();
            return Ok(json!({
                "ok": true,
                "count": apps.len(),
                "installed_apps": apps,
            }));
        }
        let path_arg = args["path"].as_str().map(str::trim).filter(|s| !s.is_empty());
        if matches!(low.as_str(), "vscode" | "vs code" | "code") || (name.is_empty() && path_arg.is_some()) {
            let resolved = if let Some(q) = path_arg {
                if std::path::Path::new(q).exists() {
                    Some(q.to_string())
                } else {
                    let idx = ctx.workspace.read().await;
                    idx.resolve_project(q)
                        .map(|p| p.to_string_lossy().to_string())
                        .or_else(|| Some(q.to_string()))
                }
            } else {
                None
            };
            let msg = ctx.app_launcher.open_vscode(resolved.as_deref())?;
            ctx.desktop.record_launched_app("vscode");
            return Ok(json!({ "ok": true, "path": resolved, "message": msg }));
        }
        if name.is_empty() {
            return Err(anyhow!("Missing required field: name"));
        }
        match ctx.app_launcher.open_app(name) {
            Ok(msg) => {
                ctx.desktop.record_launched_app(name);
                Ok(json!({ "ok": true, "message": msg }))
            }
            Err(e) => {
                let sample: Vec<String> = ctx
                    .app_launcher
                    .list_installed_apps()
                    .into_iter()
                    .take(35)
                    .collect();
                Ok(json!({
                    "ok": false,
                    "error": e.to_string(),
                    "installed_apps_sample": sample,
                }))
            }
        }
    }
}

pub struct OpenVscodeTool;

#[async_trait]
impl Tool for OpenVscodeTool {
    fn name(&self) -> &str {
        "open_vscode"
    }
    fn description(&self) -> &str {
        "在 VS Code 中打开指定目录或工作区项目名（自动模糊解析本机工作区路径）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "path": { "type": "string", "description": "目录路径或项目文件夹名称（可选）" }
            }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let raw = args["path"].as_str().map(str::trim).filter(|s| !s.is_empty());
        let resolved = if let Some(q) = raw {
            if std::path::Path::new(q).exists() {
                Some(q.to_string())
            } else {
                let idx = ctx.workspace.read().await;
                idx.resolve_project(q)
                    .map(|p| p.to_string_lossy().to_string())
                    .or_else(|| Some(q.to_string()))
            }
        } else {
            None
        };
        let msg = ctx.app_launcher.open_vscode(resolved.as_deref())?;
        Ok(json!({ "ok": true, "path": resolved, "message": msg }))
    }
}

pub struct RunShellTool;

fn is_dangerous_shell_command(cmd: &str) -> bool {
    let lower = cmd.to_lowercase();
    for danger in [
        "rm -rf",
        "rm -fr",
        "mkfs",
        "dd if=",
        "shutdown",
        "reboot",
        "poweroff",
        ":(){",
        "chmod -r 777 /",
        "chown -r ",
        "> /dev/sd",
        "format ",
        "del /f /s /q",
    ] {
        if lower.contains(danger) {
            return true;
        }
    }
    false
}

#[async_trait]
impl Tool for RunShellTool {
    fn name(&self) -> &str {
        "run_shell"
    }
    fn description(&self) -> &str {
        "在宿主机执行本地 Shell 命令获取系统信息、文件列表、日志或执行自动化脚本（高危命令自动拦截确认）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "command": { "type": "string", "description": "要执行的 Shell 命令" },
                "timeout_sec": { "type": "integer", "description": "超时秒数，默认 15" }
            },
            "required": ["command"]
        })
    }
    fn requires_confirmation(&self, args: &Value) -> Option<String> {
        let cmd = args["command"].as_str().unwrap_or("");
        if is_dangerous_shell_command(cmd) {
            Some(format!("检测到高危 Shell 命令，是否确认执行？\n{cmd}"))
        } else {
            None
        }
    }
    async fn execute(&self, args: Value, _ctx: &ToolContext) -> Result<Value> {
        let cmd = args["command"].as_str().unwrap_or("").trim();
        if cmd.is_empty() {
            return Err(anyhow!("Missing required field: command"));
        }
        let timeout_sec = args["timeout_sec"].as_u64().unwrap_or(15).clamp(1, 60);

        #[cfg(unix)]
        let mut proc = {
            let mut c = Command::new("bash");
            c.arg("-lc").arg(cmd);
            c
        };
        #[cfg(windows)]
        let mut proc = {
            let mut c = Command::new("powershell");
            c.args(["-NoProfile", "-Command", cmd]);
            c
        };

        let out = tokio::time::timeout(Duration::from_secs(timeout_sec), proc.output()).await??;
        let stdout = String::from_utf8_lossy(&out.stdout).to_string();
        let stderr = String::from_utf8_lossy(&out.stderr).to_string();
        Ok(json!({
            "ok": out.status.success(),
            "exit_code": out.status.code().unwrap_or(-1),
            "stdout": stdout.chars().take(4000).collect::<String>(),
            "stderr": stderr.chars().take(2000).collect::<String>(),
        }))
    }
}
