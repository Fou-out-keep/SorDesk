use crate::ptc::SORDESK_PTC_PY_SDK;
use crate::safety::{evaluate_shell_safety, ShellSafetyTier};
use crate::tools::{Tool, ToolContext};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::process::Command;

/// RAII guard that guarantees the ephemeral PTC token is revoked and temp SDK dir is deleted
/// even if `tokio::select!` cancels `code_run` mid-flight (user Stop / barge-in / timeout)!
struct PtcSessionGuard<'a> {
    dir: Option<std::path::PathBuf>,
    token: Option<&'a tokio::sync::RwLock<String>>,
}

impl Drop for PtcSessionGuard<'_> {
    fn drop(&mut self) {
        if let Some(tok) = self.token {
            if let Ok(mut g) = tok.try_write() {
                g.clear();
            }
        }
        if let Some(ref d) = self.dir {
            let _ = std::fs::remove_dir_all(d);
        }
    }
}

/// Agent S3-inspired Bounded Code Execution Worker (`code_run` ACI primitive):
/// - Supports `bash`, `python`, and `powershell`
/// - Tiered OS-Harm SafetyGate: pure read-only queries run zero-friction; destructive/privilege/exfiltration scripts require phone confirmation!
/// - Bounded timeout, `.kill_on_drop(true)` subprocess cancellation, & output truncation so stdout/stderr cleanly feeds back into self-correction loops.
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
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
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
        let timeout_sec = args["timeout_sec"].as_u64().unwrap_or(25).clamp(1, 60);
        let tier = match evaluate_shell_safety(script) {
            ShellSafetyTier::ReadOnly => "tier_r_readonly",
            ShellSafetyTier::Standard => "tier_w_standard",
            ShellSafetyTier::HighRisk(_) => "tier_x_confirmed",
        };

        // Phase-2 Host-Guarded PTC: when running Python, mint an ephemeral per-script token,
        // reset action step counter, and inject `sordesk.py` (`import sordesk as sd`) into PYTHONPATH!
        let is_python = matches!(lang.as_str(), "python" | "python3" | "py");
        let mut _ptc_guard = PtcSessionGuard {
            dir: None,
            token: None,
        };
        let mut proc = if is_python {
            let port = ctx.config.read().await.port;
            let nonce = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let tok = format!("ptc-{nonce:x}");
            *ctx.ptc_token.write().await = tok.clone();
            ctx.ptc_step_counter.store(0, Ordering::SeqCst);

            let dir = std::env::temp_dir().join(format!("sordesk_ptc_{nonce:x}"));
            let _ = std::fs::create_dir_all(&dir);
            let _ = std::fs::write(dir.join("sordesk.py"), SORDESK_PTC_PY_SDK);
            let sep = if cfg!(windows) { ";" } else { ":" };
            let py_path = match std::env::var("PYTHONPATH") {
                Ok(old) if !old.is_empty() => format!("{}{sep}{old}", dir.display()),
                _ => dir.display().to_string(),
            };
            _ptc_guard = PtcSessionGuard {
                dir: Some(dir),
                token: Some(&ctx.ptc_token),
            };

            let bin = if cfg!(windows) { "python" } else { "python3" };
            let mut c = Command::new(bin);
            c.arg("-c")
                .arg(script)
                .env("PYTHONPATH", py_path)
                .env("SORDESK_PTC_URL", format!("http://127.0.0.1:{port}/api/ptc/exec"))
                .env("SORDESK_PTC_TOKEN", tok)
                .kill_on_drop(true);
            c
        } else if matches!(lang.as_str(), "powershell" | "ps" | "pwsh") {
            let mut c = Command::new("powershell");
            c.args(["-NoProfile", "-Command", script]).kill_on_drop(true);
            c
        } else {
            #[cfg(unix)]
            {
                let mut c = Command::new("bash");
                c.arg("-lc").arg(script).kill_on_drop(true);
                c
            }
            #[cfg(windows)]
            {
                let mut c = Command::new("powershell");
                c.args(["-NoProfile", "-Command", script]).kill_on_drop(true);
                c
            }
        };

        let out_res = tokio::time::timeout(Duration::from_secs(timeout_sec), proc.output()).await;
        // Explicitly revoke ephemeral PTC token before reading final counters (Drop guard also covers cancel!)
        if is_python {
            ctx.ptc_token.write().await.clear();
        }
        drop(_ptc_guard);
        let ptc_actions = if is_python {
            ctx.ptc_step_counter.load(Ordering::SeqCst)
        } else {
            0
        };
        let out = match out_res {
            Ok(Ok(o)) => o,
            Ok(Err(e)) => return Err(e.into()),
            Err(_) => {
                return Ok(json!({
                    "ok": false,
                    "lang": lang,
                    "tier": if ptc_actions > 0 { "ptc_guarded_gui" } else { tier },
                    "ptc_actions": ptc_actions,
                    "timed_out": true,
                    "error": format!("脚本执行超过 {timeout_sec}s 已强制终止"),
                    "elapsed_ms": t0.elapsed().as_millis(),
                }));
            }
        };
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
            "tier": if ptc_actions > 0 { "ptc_guarded_gui" } else { tier },
            "ptc_actions": ptc_actions,
            "exit_code": out.status.code().unwrap_or(-1),
            "stdout": stdout,
            "stderr": stderr,
            "elapsed_ms": t0.elapsed().as_millis(),
        }))
    }
}
