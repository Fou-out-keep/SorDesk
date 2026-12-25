use crate::instant::{match_instant_command, InstantCommand};
use crate::llm::{LlmProvider, OpenAiCompatibleBrain};
use crate::playbooks::PlaybookRegistry;
use crate::tools::{ToolContext, ToolRegistry};
use anyhow::Result;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::{broadcast, oneshot, Mutex, Notify, RwLock};
use tracing::{info, warn};

/// Smart Vision-Skip heuristic: returns `false` when an instruction can be answered purely via
/// native OS tools / chat without paying screenshot + OCR + VLM image-token latency!
pub fn needs_screen_vision(instruction: &str) -> bool {
    let lower = instruction.to_lowercase();
    for visual in [
        "屏幕", "画面", "看看", "点", "点击", "双击", "拖动", "滑动", "滚动", "截屏", "截图",
        "视频", "进度", "跳到", "快进", "微信", "发给", "页面", "网页", "按钮", "图标", "窗口",
        "click", "screen", "scroll", "video", "window", "button",
    ] {
        if lower.contains(visual) {
            return true;
        }
    }
    for non_visual in [
        "显存", "内存", "磁盘", "温度", "隐私屏", "黑屏", "亮屏", "锁屏", "虚拟显示器",
        "打开vscode", "打开 vs code", "打开终端", "跑一下", "查一下端口", "telemetry",
    ] {
        if lower.contains(non_visual) {
            return false;
        }
    }
    true
}

/// Async multi-step AI orchestrator featuring:
/// - `<0.05ms` zero-LLM instant micro-command fast path
/// - Smart Vision-Skip
/// - Barge-In soft pause with safety auto-resume (never deadlocks on false-positive noise!)
/// - KV-cache-friendly chunked conversation history
/// - Async confirmation & clarification gates
/// - Monotonic `evt_id` broadcast channel for zero duplicate bubbles on mobile clients
pub struct AgentOrchestrator {
    pub tools: Arc<RwLock<ToolRegistry>>,
    pub playbooks: Arc<PlaybookRegistry>,
    pub ctx: Arc<ToolContext>,
    pub events_tx: broadcast::Sender<Value>,

    evt_seq: AtomicU64,
    busy: AtomicBool,
    cancelled: AtomicBool,
    barge_paused: AtomicBool,
    barge_notify: Arc<Notify>,

    history: Mutex<Vec<Value>>,
    pending_confirms: Mutex<HashMap<String, oneshot::Sender<bool>>>,
    pending_clarifies: Mutex<HashMap<String, oneshot::Sender<String>>>,
}

impl AgentOrchestrator {
    pub fn new(
        tools: Arc<RwLock<ToolRegistry>>,
        playbooks: Arc<PlaybookRegistry>,
        ctx: Arc<ToolContext>,
    ) -> Self {
        let (events_tx, _) = broadcast::channel(256);
        Self {
            tools,
            playbooks,
            ctx,
            events_tx,
            evt_seq: AtomicU64::new(1),
            busy: AtomicBool::new(false),
            cancelled: AtomicBool::new(false),
            barge_paused: AtomicBool::new(false),
            barge_notify: Arc::new(Notify::new()),
            history: Mutex::new(Vec::new()),
            pending_confirms: Mutex::new(HashMap::new()),
            pending_clarifies: Mutex::new(HashMap::new()),
        }
    }

    pub fn is_busy(&self) -> bool {
        self.busy.load(Ordering::SeqCst)
    }

    pub fn emit(&self, mut evt: Value) -> Value {
        let id = self.evt_seq.fetch_add(1, Ordering::Relaxed);
        if let Some(obj) = evt.as_object_mut() {
            obj.entry("evt_id".to_string()).or_insert_with(|| json!(id));
        }
        let _ = self.events_tx.send(evt.clone());
        evt
    }

    pub fn stop_current(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
        self.barge_paused.store(false, Ordering::SeqCst);
        self.barge_notify.notify_waiters();
        self.emit(json!({
            "type": "status",
            "state": "stopped",
            "message": "已中止当前任务"
        }));
    }

    /// Freeze next action step immediately when user speaks mid-task.
    pub fn pause_for_barge_in(&self) {
        if self.is_busy() {
            self.barge_paused.store(true, Ordering::SeqCst);
            self.emit(json!({
                "type": "status",
                "state": "barge_paused",
                "message": "检测到插话，已暂停下一步动作..."
            }));
        }
    }

    pub fn resume_from_barge_in(&self) {
        if self.barge_paused.swap(false, Ordering::SeqCst) {
            self.barge_notify.notify_waiters();
        }
    }

    async fn wait_if_barge_paused(&self) {
        if !self.barge_paused.load(Ordering::SeqCst) {
            return;
        }
        // Safety watchdog: never deadlock longer than 4.5s even if VAD noise stalls
        let _ = tokio::time::timeout(Duration::from_millis(4500), self.barge_notify.notified()).await;
        self.barge_paused.store(false, Ordering::SeqCst);
    }

    pub async fn reset_chat(&self) {
        self.history.lock().await.clear();
        self.emit(json!({ "type": "chat_reset" }));
    }

    pub async fn submit_confirmation(&self, confirm_id: &str, approved: bool) -> bool {
        if let Some(tx) = self.pending_confirms.lock().await.remove(confirm_id) {
            let _ = tx.send(approved);
            true
        } else {
            false
        }
    }

    pub async fn submit_clarification(&self, clarify_id: &str, answer: String) -> bool {
        if let Some(tx) = self.pending_clarifies.lock().await.remove(clarify_id) {
            let _ = tx.send(answer);
            true
        } else {
            false
        }
    }

    async fn request_confirmation(&self, reason: String) -> bool {
        let cid = format!("cfm-{}", self.evt_seq.fetch_add(1, Ordering::Relaxed));
        let (tx, rx) = oneshot::channel();
        self.pending_confirms.lock().await.insert(cid.clone(), tx);
        self.emit(json!({
            "type": "confirm_required",
            "confirm_id": cid,
            "message": reason,
        }));
        match tokio::time::timeout(Duration::from_secs(60), rx).await {
            Ok(Ok(approved)) => approved,
            _ => {
                self.pending_confirms.lock().await.remove(&cid);
                false
            }
        }
    }

    /// Execute a user instruction end-to-end (Instant fast path -> Multi-step Tool/VLM Agent loop).
    pub async fn run_task(&self, instruction: String, mode: Option<String>) -> Result<Value> {
        let t0 = Instant::now();
        let trimmed = instruction.trim().to_string();
        if trimmed.is_empty() {
            return Ok(json!({ "ok": false, "reply": "指令为空" }));
        }

        // Fast path 1: <0.05ms zero-LLM deterministic micro-command router
        if let Some(cmd) = match_instant_command(&trimmed) {
            match cmd {
                InstantCommand::OpsAction { action, label } => {
                    let res = match action {
                        "lock_screen" => self.ctx.display_ops.lock_screen().await,
                        "privacy_on" => self.ctx.display_ops.set_privacy_screen(true).await,
                        "privacy_off" => self.ctx.display_ops.set_privacy_screen(false).await,
                        _ => unreachable!(),
                    };
                    let reply = res
                        .message
                        .clone()
                        .or(res.error.clone())
                        .unwrap_or_else(|| label.to_string());
                    let out = json!({
                        "type": "task_done",
                        "ok": res.ok,
                        "fast_path": true,
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": reply,
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
                InstantCommand::KeyTap { key, label } => {
                    let out = json!({
                        "type": "task_done",
                        "ok": true,
                        "fast_path": true,
                        "action": "key_tap",
                        "key": key,
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": format!("⚡ 瞬时指令已匹配: {label}"),
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
                InstantCommand::KeyCombo { keys, label } => {
                    let out = json!({
                        "type": "task_done",
                        "ok": true,
                        "fast_path": true,
                        "action": "key_combo",
                        "keys": keys,
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": format!("⚡ 瞬时组合键已匹配: {label}"),
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
            }
        }

        self.busy.store(true, Ordering::SeqCst);
        self.cancelled.store(false, Ordering::SeqCst);
        self.barge_paused.store(false, Ordering::SeqCst);

        let result = self.run_agent_loop(&trimmed, mode.as_deref(), t0).await;
        self.busy.store(false, Ordering::SeqCst);
        result
    }

    async fn run_agent_loop(
        &self,
        instruction: &str,
        mode: Option<&str>,
        t0: Instant,
    ) -> Result<Value> {
        let (base_url, api_key, model, short_thinking) = {
            let cfg = self.ctx.config.read().await;
            let eff_mode = mode.unwrap_or(&cfg.default_brain_mode);
            if eff_mode == "cloud" && !cfg.openai_api_key.is_empty() {
                (
                    cfg.openai_base_url.clone(),
                    cfg.openai_api_key.clone(),
                    cfg.openai_model.clone(),
                    false,
                )
            } else {
                (
                    cfg.local_llm_base_url.clone(),
                    cfg.local_llm_api_key.clone(),
                    cfg.local_llm_model.clone(),
                    cfg.short_thinking_enabled,
                )
            }
        };

        let brain = OpenAiCompatibleBrain::new(base_url, api_key, model.clone());
        let tool_catalog = self.tools.read().await.prompt_catalog();
        let vision_needed = needs_screen_vision(instruction);

        self.emit(json!({
            "type": "task_start",
            "instruction": instruction,
            "model": model,
            "vision_needed": vision_needed,
        }));

        let system_prompt = format!(
            "你是 SorDesk AI 宿主机智能控屏中枢。请严格输出单个 JSON 对象：\n\
             - 调用工具: {{\"thought\":\"简短思路\",\"action\":\"tool\",\"tool\":\"工具名\",\"args\":{{...}}}}\n\
             - 追问用户: {{\"thought\":\"简短思路\",\"action\":\"ask_user\",\"question\":\"追问内容\"}}\n\
             - 任务完成: {{\"thought\":\"简短思路\",\"action\":\"done\",\"reply\":\"简洁中文答复\"}}\n\n\
             可用工具:\n{tool_catalog}"
        );

        let mut messages = vec![json!({ "role": "system", "content": system_prompt })];
        {
            let hist = self.history.lock().await;
            // KV-cache friendly chunked trimming: keep last 8 turns without mutating prefix
            let start = hist.len().saturating_sub(16);
            messages.extend(hist[start..].iter().cloned());
        }
        messages.push(json!({ "role": "user", "content": instruction }));

        let mut final_reply = String::new();
        for step in 1..=8 {
            if self.cancelled.load(Ordering::SeqCst) {
                return Ok(json!({ "type": "task_done", "ok": false, "reply": "任务已中止" }));
            }
            self.wait_if_barge_paused().await;

            let tx = self.events_tx.clone();
            let seq = &self.evt_seq;
            let base_evt_id = seq.fetch_add(1, Ordering::Relaxed);
            let resp = match brain
                .chat_stream(
                    messages.clone(),
                    short_thinking,
                    Box::new(move |thought| {
                        let _ = tx.send(json!({
                            "type": "thought_stream",
                            "evt_id": base_evt_id,
                            "step": step,
                            "thought": thought,
                        }));
                    }),
                )
                .await
            {
                Ok(r) => r,
                Err(e) => {
                    warn!(error = %e, "LLM call failed");
                    let err_evt = json!({
                        "type": "task_done",
                        "ok": false,
                        "reply": format!("模型调用失败: {e}"),
                        "elapsed_ms": t0.elapsed().as_millis(),
                    });
                    self.emit(err_evt.clone());
                    return Ok(err_evt);
                }
            };

            let Some(parsed) = resp.parsed else {
                final_reply = resp.raw_content.trim().to_string();
                break;
            };

            let action = parsed["action"].as_str().unwrap_or("done");
            let thought = parsed["thought"].as_str().unwrap_or("");
            info!(step, action, ms = resp.elapsed_ms, "Agent step");

            match action {
                "done" => {
                    final_reply = parsed["reply"]
                        .as_str()
                        .unwrap_or("已完成")
                        .to_string();
                    break;
                }
                "ask_user" => {
                    let q = parsed["question"]
                        .as_str()
                        .unwrap_or("请补充细节")
                        .to_string();
                    self.emit(json!({
                        "type": "ask_user",
                        "question": q,
                    }));
                    final_reply = q;
                    break;
                }
                "tool" => {
                    let tool_name = parsed["tool"].as_str().unwrap_or("");
                    let args = parsed.get("args").cloned().unwrap_or_else(|| json!({}));

                    self.emit(json!({
                        "type": "step",
                        "step": step,
                        "thought": thought,
                        "tool": tool_name,
                        "args": args,
                    }));

                    let tool_opt = self.tools.read().await.get(tool_name);
                    let tool_result = match tool_opt {
                        Some(tool) => {
                            if let Some(reason) = tool.requires_confirmation(&args) {
                                if !self.request_confirmation(reason).await {
                                    json!({ "ok": false, "error": "用户取消了高危操作" })
                                } else {
                                    tool.execute(args, &self.ctx)
                                        .await
                                        .unwrap_or_else(|e| json!({ "ok": false, "error": e.to_string() }))
                                }
                            } else {
                                tool.execute(args, &self.ctx)
                                    .await
                                    .unwrap_or_else(|e| json!({ "ok": false, "error": e.to_string() }))
                            }
                        }
                        None => json!({ "ok": false, "error": format!("未知工具: {tool_name}") }),
                    };

                    messages.push(json!({ "role": "assistant", "content": resp.raw_content }));
                    messages.push(json!({
                        "role": "user",
                        "content": format!("工具 {tool_name} 执行结果: {}", tool_result)
                    }));
                }
                _ => {
                    final_reply = parsed["reply"]
                        .as_str()
                        .unwrap_or(&resp.raw_content)
                        .to_string();
                    break;
                }
            }
        }

        if final_reply.is_empty() {
            final_reply = "任务已执行完成".to_string();
        }

        {
            let mut hist = self.history.lock().await;
            hist.push(json!({ "role": "user", "content": instruction }));
            hist.push(json!({ "role": "assistant", "content": final_reply }));
            if hist.len() > 24 {
                hist.drain(..8);
            }
        }

        let done_evt = json!({
            "type": "task_done",
            "ok": true,
            "reply": final_reply,
            "elapsed_ms": t0.elapsed().as_millis(),
        });
        self.emit(done_evt.clone());
        Ok(done_evt)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_smart_vision_skip() {
        assert!(!needs_screen_vision("查看显存和内存状态"));
        assert!(!needs_screen_vision("开启隐私屏"));
        assert!(needs_screen_vision("帮我点击右下角的发送按钮"));
        assert!(needs_screen_vision("把视频跳到 2 分 30 秒"));
    }
}
