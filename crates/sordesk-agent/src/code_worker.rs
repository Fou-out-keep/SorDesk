use crate::safety::{evaluate_shell_safety, ShellSafetyTier};
use crate::tools::{Tool, ToolContext};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use std::time::{Duration, Instant};
use tokio::process::Command;

/// Agent S3-inspired Bounded Code Execution Worker (`code_run` ACI primitive):
/// - Supports `bash`, `python`, and `powershell`
/// - Tiered OS-Harm SafetyGate: pure read-only queries run zero-friction; destructive/privilege/exfiltration scripts require phone confirmation!
/// - Bounded timeout & output truncation so stdout/stderr cleanly feeds back into self-correction loops.
pub struct CodeRunTool;

#[async_trait]
impl Tool for CodeRunTool {
    fn name(&self) -> &str {
        "code_run"
    }
    fn description(&self) -> &str {
        "在宿主机执行受控脚本（优先用极简单行 bash 如 find/ss/uptime/wc，复杂计算或 JSON 处理再用 python；纯只读免确认，高危自动安全拦截）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "lang": { "type": "string", "description": "脚本语言：bash（默认）/ python / powershell" },
                "script": { "type": "string", "description": "要执行的脚本或单行命令" },
                "timeout_sec": { "type": "integer", "description": "超时秒数，默认 15，最大 45" }
            },
            "required": ["script"]
        })
    }
    fn requires_confirmation(&self, args: &Value) -> Option<String> {
        let script = args["script"]
            .as_str()
            .or_else(|| args["command"].as_str())
            .unwrap_or("");
        match evaluate_shell_safety(script) {
            ShellSafetyTier::HighRisk(desc) => Some(format!(
                "🛡️ 安全拦截（{desc}）：是否允许执行脚本？\n{}",
                &script[..script.len().min(220)]
            )),
            _ => None,
        }
    }
    async fn execute(&self, args: Value, _ctx: &ToolContext) -> Result<Value> {
        let t0 = Instant::now();
        let script = args["script"]
            .as_str()
            .or_else(|| args["command"].as_str())
            .unwrap_or("")
            .trim();
        if script.is_empty() {
            return Err(anyhow!("Missing required field: script"));
        }
        let lang = args["lang"]
            .as_str()
            .unwrap_or(if cfg!(windows) { "powershell" } else { "bash" })
            .trim()
            .to_lowercase();
        let timeout_sec = args["timeout_sec"].as_u64().unwrap_or(15).clamp(1, 45);
        let tier = match evaluate_shell_safety(script) {
            ShellSafetyTier::ReadOnly => "tier_r_readonly",
            ShellSafetyTier::Standard => "tier_w_standard",
            ShellSafetyTier::HighRisk(_) => "tier_x_confirmed",
        };

        let mut proc = match lang.as_str() {
            "python" | "python3" | "py" => {
                let bin = if cfg!(windows) { "python" } else { "python3" };
                let mut c = Command::new(bin);
                c.arg("-c").arg(script);
                c
            }
            "powershell" | "ps" | "pwsh" => {
                let mut c = Command::new("powershell");
                c.args(["-NoProfile", "-Command", script]);
                c
            }
            _ => {
                #[cfg(unix)]
                {
                    let mut c = Command::new("bash");
                    c.arg("-lc").arg(script);
                    c
                }
                #[cfg(windows)]
                {
                    let mut c = Command::new("powershell");
                    c.args(["-NoProfile", "-Command", script]);
                    c
                }
            }
        };

        let out = tokio::time::timeout(Duration::from_secs(timeout_sec), proc.output()).await??;
        let stdout: String = String::from_utf8_lossy(&out.stdout)
            .chars()
            .take(4000)
            .collect();
        let stderr: String = String::from_utf8_lossy(&out.stderr)
            .chars()
            .take(2000)
            .collect();

        Ok(json!({
            "ok": out.status.success(),
            "lang": lang,
            "tier": tier,
            "exit_code": out.status.code().unwrap_or(-1),
            "stdout": stdout,
            "stderr": stderr,
            "elapsed_ms": t0.elapsed().as_millis(),
        }))
    }
}
