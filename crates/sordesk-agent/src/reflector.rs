use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

/// Per-step structured observability span written to `logs/agent_trace.jsonl`
/// (OpenAI / Anthropic CUA production harness best practice).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StepTelemetry {
    pub ts_unix_ms: u128,
    pub task_id: String,
    pub step: usize,
    pub sub_index: usize,
    pub policy: String,
    pub brain_mode: String,
    pub action: String,
    pub target: String,
    pub tier: String,
    pub ok: bool,
    pub t_llm_ms: u64,
    pub t_exec_ms: u64,
    pub global_diff: Option<f64>,
    pub local_diff: Option<f64>,
    pub note: String,
}

/// Lightweight Trajectory Reflector & Anti-Loop State Machine (Agent S3 + UI-TARS Reflection):
/// tracks recent step outcomes, detects stagnation / repeated clicks / unexpected modals,
/// and emits crisp deterministic intervention directives without extra LLM calls.
#[derive(Debug, Default)]
pub struct StagnationReflector {
    pub records: Vec<StepTelemetry>,
    pub consecutive_unchanged: usize,
    pub consecutive_errors: usize,
    last_action_sig: String,
    repeat_count: usize,
}

impl StagnationReflector {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn record(&mut self, rec: StepTelemetry, trace_path: Option<&Path>) -> Option<String> {
        let unchanged = rec.global_diff.map(|d| d < 0.45).unwrap_or(false)
            && rec.local_diff.map(|d| d < 0.85).unwrap_or(false);
        if unchanged {
            self.consecutive_unchanged += 1;
        } else {
            self.consecutive_unchanged = 0;
        }

        if !rec.ok {
            self.consecutive_errors += 1;
        } else {
            self.consecutive_errors = 0;
        }

        let sig = format!("{}:{}", rec.action, rec.target.trim().to_lowercase());
        if !sig.ends_with(':') && sig == self.last_action_sig {
            self.repeat_count += 1;
        } else {
            self.last_action_sig = sig;
            self.repeat_count = 0;
        }

        if let Some(p) = trace_path {
            append_trace_jsonl(p, &rec);
        }
        self.records.push(rec);

        if self.consecutive_unchanged >= 2 {
            return Some(
                "⚠️ 反思拦截：已连续 2 步画面无变化！禁止再重复点击同一位置，请立刻切换手段：\
                 (1) 用 ui_zoom 放大局部高清确认，(2) 用 ui_scroll_find 滚动查找，(3) 改用快捷键/code_run，或 (4) 调用 ask_user 询问用户。"
                    .to_string(),
            );
        }
        if self.repeat_count >= 1 {
            return Some(
                "⚠️ 反思提醒：你刚重复执行了相同动作目标，若未生效请更换定位方式、使用 ui_zoom 或尝试快捷键/搜索栏。"
                    .to_string(),
            );
        }
        if unchanged {
            return Some(
                "⚠️ 画面几乎无变化：请核对目标是否被遮挡、需先滚动或需用 ui_zoom 精确定位。"
                    .to_string(),
            );
        }
        if self.consecutive_errors >= 2 {
            return Some(
                "⚠️ 连续两步工具执行失败：请检查参数名或改用其他通道（如 open_url / code_run / ui_click）。"
                    .to_string(),
            );
        }
        None
    }

    /// Compact 1-line-per-step trajectory digest kept after stripping older screenshots.
    pub fn compact_trajectory_summary(&self, max_lines: usize) -> String {
        if self.records.is_empty() {
            return String::new();
        }
        let start = self.records.len().saturating_sub(max_lines);
        let lines: Vec<String> = self.records[start..]
            .iter()
            .map(|r| {
                let status = if r.ok { "OK" } else { "FAIL" };
                let diff = match (r.global_diff, r.local_diff) {
                    (Some(g), Some(l)) => format!(" diff=({g:.1}/{l:.1})"),
                    _ => String::new(),
                };
                format!(
                    "S{}.{}: {}({}) [{}] -> {}{}",
                    r.step, r.sub_index, r.action, r.target, r.tier, status, diff
                )
            })
            .collect();
        lines.join("\n")
    }
}

/// Detect whether any modal/dialog cues from `playbooks.modal_cues` appeared on screen.
pub fn detect_modal_cue(screen_ocr_text: &str, modal_cues: &[String]) -> Option<String> {
    if screen_ocr_text.is_empty() || modal_cues.is_empty() {
        return None;
    }
    let low = screen_ocr_text.to_lowercase();
    for cue in modal_cues {
        let c = cue.trim().to_lowercase();
        if !c.is_empty() && low.contains(&c) {
            return Some(cue.clone());
        }
    }
    None
}

pub fn trace_file_path(root_dir: &Path) -> PathBuf {
    root_dir.join("logs").join("agent_trace.jsonl")
}

fn append_trace_jsonl(path: &Path, rec: &StepTelemetry) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    // Simple 2MB rotation so trace logs never bloat user disk
    if let Ok(meta) = fs::metadata(path) {
        if meta.len() > 2 * 1024 * 1024 {
            let backup = path.with_extension("jsonl.prev");
            let _ = fs::rename(path, backup);
        }
    }
    if let Ok(line) = serde_json::to_string(rec) {
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
            let _ = writeln!(f, "{line}");
        }
    }
}

pub fn extract_target_hint(args: &Value) -> String {
    for key in ["target", "text", "url", "name", "path", "command", "script", "op", "action", "keys"] {
        if let Some(s) = args.get(key).and_then(Value::as_str) {
            let clean = s.trim();
            if !clean.is_empty() {
                return clean.chars().take(48).collect();
            }
        }
    }
    String::new()
}
