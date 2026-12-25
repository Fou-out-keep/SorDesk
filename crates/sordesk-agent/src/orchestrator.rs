use crate::instant::{match_instant_command, InstantCommand};
use crate::llm::{
    is_endpoint_tripped, is_local_or_lan_url, LlmProvider, OpenAiCompatibleBrain,
};
use crate::playbooks::PlaybookRegistry;
use crate::tools::{ToolContext, ToolRegistry};
use anyhow::Result;
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use serde_json::{json, Value};
use sordesk_vision::{annotate_som_badges, find_duplicate_ocr_candidates};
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
/// - `<0.05ms` zero-LLM instant micro-command execution directly on native `DesktopController` / `DisplayOps`
/// - Smart Vision-Skip + Live 10fps PipeWire/GDI screenshot + Built-in Rust PP-OCRv6 + Set-of-Mark `#1/#2` badges
/// - Barge-In soft pause with 4.5s safety auto-resume (never deadlocks on short noise)
/// - `after_reply` 1-step fast closure + KV-cache-friendly chunked session memory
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

    pub async fn recent_history(&self, limit: usize) -> Vec<Value> {
        let h = self.history.lock().await;
        h.iter().rev().take(limit).cloned().collect::<Vec<_>>().into_iter().rev().collect()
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
            "type": "task_stopped",
            "message": "已中止当前任务"
        }));
    }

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

    async fn build_visual_user_message(&self, instruction: &str, include_screen: bool) -> Value {
        let portal = self.ctx.desktop.status();
        let active_win = self.ctx.desktop.active_window();
        let playbook_hint = self.playbooks.hint_for_window(&active_win);
        let ws_hint = {
            let ws = self.ctx.workspace.read().await;
            let pairs: Vec<String> = ws
                .projects
                .iter()
                .take(25)
                .map(|(n, p)| format!("{n}={}", p.display()))
                .collect();
            pairs.join("; ")
        };

        let mut text_parts = vec![format!("用户指令：{instruction}")];
        text_parts.push(format!(
            "[桌面控屏状态] {}",
            if portal.active {
                format!("已开启 ({}x{})", portal.width, portal.height)
            } else {
                "未开启（需要操作画面时立刻调用 enable_desktop_control）".to_string()
            }
        ));
        if !active_win.summary.is_empty() {
            text_parts.push(format!("[当前活动窗口] {}", active_win.summary));
        }
        if let Some(hint) = playbook_hint {
            text_parts.push(format!("[应用捷径] {hint}"));
        }
        if !ws_hint.is_empty() {
            text_parts.push(format!("[本机工作区项目路径映射] {ws_hint}"));
        }

        if include_screen && portal.active && needs_screen_vision(instruction) {
            if let Some((jpeg, _, _, _)) = self.ctx.desktop.latest_frame() {
                let ocr = self.ctx.ocr.clone();
                let img_for_ocr = jpeg.clone();
                let ocr_items = tokio::task::spawn_blocking(move || {
                    ocr.recognize_sync(&img_for_ocr).unwrap_or_default()
                })
                .await
                .unwrap_or_default();

                if !ocr_items.is_empty() {
                    let ocr_lines: Vec<String> = ocr_items
                        .iter()
                        .take(55)
                        .map(|it| format!("({},{}) {}", it.nx, it.ny, it.text))
                        .collect();
                    text_parts.push(format!(
                        "[当前屏幕OCR精确坐标(0..1000)]\n{}",
                        ocr_lines.join(" | ")
                    ));
                }

                // On-demand Set-of-Mark disambiguation when duplicate labels exist
                let dups = find_duplicate_ocr_candidates(&ocr_items, 8);
                let final_img = if !dups.is_empty() {
                    let som_lines: Vec<String> = dups
                        .iter()
                        .map(|m| format!("#{} ({},{}) {}", m.id, m.nx, m.ny, m.text))
                        .collect();
                    text_parts.push(format!(
                        "[重名按钮已标注红框编号]\n{}",
                        som_lines.join(" | ")
                    ));
                    annotate_som_badges(&jpeg, &dups).unwrap_or(jpeg)
                } else {
                    jpeg
                };

                let b64 = B64_STD.encode(&final_img);
                return json!({
                    "role": "user",
                    "content": [
                        { "type": "text", "text": text_parts.join("\n") },
                        { "type": "image_url", "image_url": { "url": format!("data:image/jpeg;base64,{b64}") } }
                    ]
                });
            }
        }

        json!({ "role": "user", "content": text_parts.join("\n") })
    }

    /// Execute a user instruction end-to-end (Instant fast path -> Multi-step Tool/VLM Agent loop).
    pub async fn run_task(
        &self,
        instruction: String,
        mode: Option<String>,
        include_screen: bool,
    ) -> Result<Value> {
        let t0 = Instant::now();
        let trimmed = instruction.trim().to_string();
        if trimmed.is_empty() {
            return Ok(json!({ "ok": false, "reply": "指令为空" }));
        }

        // Fast path 1: <0.05ms zero-LLM deterministic micro-command execution
        if let Some(cmd) = match_instant_command(&trimmed) {
            match cmd {
                InstantCommand::OpsAction { action, label } => {
                    if action == "telemetry" {
                        let cfg = self.ctx.config.read().await;
                        let asr_name = if cfg.asr_model.is_empty() {
                            "SenseVoice-Small Rust"
                        } else {
                            &cfg.asr_model
                        };
                        let tel = self
                            .ctx
                            .display_ops
                            .quick_telemetry(self.ctx.desktop.status(), &cfg.local_llm_model, asr_name)
                            .await;
                        let out = json!({
                            "type": "task_done",
                            "ok": tel.ok,
                            "fast_path": true,
                            "brain_mode": "instant",
                            "elapsed_ms": t0.elapsed().as_millis(),
                            "reply": tel.summary,
                        });
                        self.emit(out.clone());
                        return Ok(out);
                    }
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
                        "brain_mode": "instant",
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": reply,
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
                InstantCommand::OpenApp { app, label } => {
                    let res = self.ctx.app_launcher.open_app(app);
                    let (ok, reply) = match res {
                        Ok(msg) => (true, format!("⚡ 已为你打开 {label}（{msg}）")),
                        Err(e) => (false, format!("打开 {label} 失败: {e}")),
                    };
                    let out = json!({
                        "type": "task_done",
                        "ok": ok,
                        "fast_path": true,
                        "brain_mode": "instant",
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": reply,
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
                InstantCommand::OpenVscode { label } => {
                    let res = self.ctx.app_launcher.open_vscode(None);
                    let (ok, reply) = match res {
                        Ok(msg) => (true, format!("⚡ 已为你打开 {label}（{msg}）")),
                        Err(e) => (false, format!("打开 {label} 失败: {e}")),
                    };
                    let out = json!({
                        "type": "task_done",
                        "ok": ok,
                        "fast_path": true,
                        "brain_mode": "instant",
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": reply,
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
                InstantCommand::KeyTap { key, label } => {
                    let ok = self.ctx.desktop.tap_key(key).await.is_ok();
                    let reply = if ok {
                        format!("⚡ 已执行: {label}")
                    } else {
                        format!("桌面控屏未开启，无法发送按键 {label}（请先开启屏幕共享）")
                    };
                    let out = json!({
                        "type": "task_done",
                        "ok": ok,
                        "fast_path": true,
                        "brain_mode": "instant",
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": reply,
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
                InstantCommand::KeyCombo { keys, label } => {
                    let ks: Vec<String> = keys.iter().map(|s| s.to_string()).collect();
                    let ok = self.ctx.desktop.press_combo(&ks).await.is_ok();
                    let reply = if ok {
                        format!("⚡ 已执行: {label}")
                    } else {
                        format!("桌面控屏未开启，无法发送组合键 {label}（请先开启屏幕共享）")
                    };
                    let out = json!({
                        "type": "task_done",
                        "ok": ok,
                        "fast_path": true,
                        "brain_mode": "instant",
                        "elapsed_ms": t0.elapsed().as_millis(),
                        "reply": reply,
                    });
                    self.emit(out.clone());
                    return Ok(out);
                }
            }
        }

        self.busy.store(true, Ordering::SeqCst);
        self.cancelled.store(false, Ordering::SeqCst);
        self.barge_paused.store(false, Ordering::SeqCst);

        let result = self
            .run_agent_loop(&trimmed, mode.as_deref(), include_screen, t0)
            .await;
        self.busy.store(false, Ordering::SeqCst);
        result
    }

    async fn run_agent_loop(
        &self,
        instruction: &str,
        mode: Option<&str>,
        include_screen: bool,
        t0: Instant,
    ) -> Result<Value> {
        // Build ordered failover chain based on selected brain mode:
        // - "openai" / "cloud" / "gpt" -> Cloud first, Local backup
        // - "local" / "hybrid" -> Local first (skip immediately if 30s circuit-breaker tripped!), Cloud auto-failover!
        let (mut candidates, mut eff_mode) = {
            let cfg = self.ctx.config.read().await;
            let raw_m = mode
                .unwrap_or(&cfg.default_brain_mode)
                .trim()
                .to_lowercase();
            let has_cloud =
                !cfg.openai_base_url.is_empty() && !cfg.openai_api_key.is_empty() && !cfg.openai_model.is_empty();
            let has_local = !cfg.local_llm_base_url.is_empty() && !cfg.local_llm_model.is_empty();

            let local_ep = (
                cfg.local_llm_base_url.clone(),
                cfg.local_llm_api_key.clone(),
                cfg.local_llm_model.clone(),
                cfg.short_thinking_enabled,
                "local".to_string(),
            );
            let cloud_ep = (
                cfg.openai_base_url.clone(),
                cfg.openai_api_key.clone(),
                cfg.openai_model.clone(),
                false,
                "openai".to_string(),
            );

            let mut list = Vec::new();
            let prefer_cloud = matches!(raw_m.as_str(), "openai" | "cloud" | "gpt");
            if prefer_cloud {
                if has_cloud {
                    list.push(cloud_ep);
                }
                if has_local {
                    list.push(local_ep);
                }
            } else {
                let local_down = is_local_or_lan_url(&cfg.local_llm_base_url)
                    && is_endpoint_tripped(&cfg.local_llm_base_url);
                if has_local && !local_down {
                    list.push(local_ep.clone());
                }
                if has_cloud {
                    list.push(cloud_ep);
                }
                if has_local && local_down {
                    // Keep as last resort if cloud wasn't configured
                    if list.is_empty() {
                        list.push(local_ep);
                    }
                }
            }
            let effective = list
                .first()
                .map(|c| c.4.clone())
                .unwrap_or_else(|| raw_m.clone());
            (list, effective)
        };

        if candidates.is_empty() {
            let err_evt = json!({
                "type": "task_error",
                "ok": false,
                "error": "未配置任何可用的本地或云端大模型 API，请点击右上角设置填入。",
                "elapsed_ms": t0.elapsed().as_millis(),
            });
            self.emit(err_evt.clone());
            return Ok(err_evt);
        }

        let mut active_idx = 0usize;
        let model = candidates[0].2.clone();
        let tool_catalog = self.tools.read().await.prompt_catalog();
        let vision_needed = include_screen && needs_screen_vision(instruction);

        self.emit(json!({
            "type": "task_start",
            "instruction": instruction,
            "model": model,
            "brain_mode": eff_mode,
            "vision_needed": vision_needed,
        }));

        let system_prompt = format!(
            "你是运行在用户桌面主机上的 SorDesk AI 语音控屏中枢。请严格输出单个合法 JSON 对象（不要在 JSON 外输出多余文字）：\n\
             - 调用工具: {{\"thought\":\"10~18字中文进度\",\"action\":\"工具名\",\"args\":{{...}},\"after_reply\":\"若仅需此一步即可完成则填写简洁中文回复，否则省略\"}}\n\
             - 追问确认: {{\"thought\":\"简短说明\",\"action\":\"ask_user\",\"question\":\"自然追问\",\"options\":[\"选项1\",\"选项2\"]}}\n\
             - 任务完成: {{\"thought\":\"整理回复\",\"action\":\"done\",\"reply\":\"简洁中文答复\"}}\n\
             关键规则：\n\
             1. 若桌面控屏未开启且需要看屏或点击，立即调用 enable_desktop_control。\n\
             2. 视频快进/退回/跳到指定秒数一律用 desktop_video_seek，严禁盲点进度条。\n\
             3. 有文字按钮优先 desktop_ocr_click / desktop_ocr_click_and_type；无文字小图标用 desktop_gui_click；屏外列表用 app_search 或 desktop_scroll_find。\n\
             4. 若工具返回 global_diff<0.8 且 local_diff<1.0 表示画面未变，禁止重复相同点击，应改用 desktop_gui_click / 滚屏 / 搜索。\n\n\
             可用工具列表:\n{tool_catalog}"
        );

        let mut messages = vec![json!({ "role": "system", "content": system_prompt })];
        {
            let hist = self.history.lock().await;
            let start = hist.len().saturating_sub(16);
            messages.extend(hist[start..].iter().cloned());
        }
        messages.push(
            self.build_visual_user_message(instruction, include_screen)
                .await,
        );

        let mut final_reply = String::new();
        for step in 1..=8 {
            if self.cancelled.load(Ordering::SeqCst) {
                return Ok(json!({ "type": "task_stopped", "ok": false, "reply": "任务已中止" }));
            }
            self.wait_if_barge_paused().await;

            // Call active brain with automatic seamless failover to next candidate (e.g. Local -> Cloud)!
            let mut resp_opt = None;
            let mut last_err = String::new();
            while active_idx < candidates.len() {
                let (ref url, ref key, ref mdl, short_think, ref label) = candidates[active_idx];
                let brain = OpenAiCompatibleBrain::new(url.clone(), key.clone(), mdl.clone());
                let tx = self.events_tx.clone();
                let base_evt_id = self.evt_seq.fetch_add(1, Ordering::Relaxed);
                match brain
                    .chat_stream(
                        messages.clone(),
                        short_think,
                        Box::new(move |thought| {
                            let _ = tx.send(json!({
                                "type": "step",
                                "evt_id": base_evt_id,
                                "step": step,
                                "action": "thinking",
                                "thought": thought,
                            }));
                        }),
                    )
                    .await
                {
                    Ok(r) => {
                        eff_mode = label.clone();
                        resp_opt = Some(r);
                        break;
                    }
                    Err(e) => {
                        last_err = e.to_string();
                        warn!(model = %mdl, error = %last_err, "Brain call failed; trying failover");
                        active_idx += 1;
                        if active_idx < candidates.len() {
                            let next_mdl = &candidates[active_idx].2;
                            let next_label = &candidates[active_idx].4;
                            eff_mode = next_label.clone();
                            self.emit(json!({
                                "type": "step",
                                "step": step,
                                "action": "failover",
                                "thought": format!("主模型未在线，已自动切换 {next_mdl}"),
                            }));
                        }
                    }
                }
            }

            let Some(resp) = resp_opt else {
                let err_evt = json!({
                    "type": "task_error",
                    "ok": false,
                    "error": format!("模型调用失败: {last_err}"),
                    "elapsed_ms": t0.elapsed().as_millis(),
                });
                self.emit(err_evt.clone());
                return Ok(err_evt);
            };
            let _ = &mut candidates;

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
                    let cid = format!("clr-{}", self.evt_seq.fetch_add(1, Ordering::Relaxed));
                    let q = parsed["question"]
                        .as_str()
                        .unwrap_or("请补充细节")
                        .to_string();
                    let opts = parsed
                        .get("options")
                        .cloned()
                        .unwrap_or_else(|| json!([]));
                    self.emit(json!({
                        "type": "ask_user",
                        "clarify_id": cid,
                        "question": q,
                        "options": opts,
                    }));
                    final_reply = q;
                    break;
                }
                "wait" => {
                    let secs = parsed["seconds"]
                        .as_f64()
                        .or_else(|| parsed["args"]["seconds"].as_f64())
                        .unwrap_or(1.0)
                        .clamp(0.2, 8.0);
                    tokio::time::sleep(Duration::from_secs_f64(secs)).await;
                    messages.push(json!({ "role": "assistant", "content": resp.raw_content }));
                    messages.push(
                        self.build_visual_user_message(
                            &format!("已等待 {secs:.1}s，请结合最新画面继续"),
                            include_screen,
                        )
                        .await,
                    );
                }
                _ => {
                    // Accept BOTH {"action":"tool","tool":"...","args":{...}} AND flat {"action":"desktop_ocr_click", ...}
                    let (tool_name, args) = if action == "tool" {
                        (
                            parsed["tool"].as_str().unwrap_or("").to_string(),
                            parsed.get("args").cloned().unwrap_or_else(|| json!({})),
                        )
                    } else {
                        let tool_args = if parsed.get("args").and_then(Value::as_object).is_some() {
                            parsed["args"].clone()
                        } else {
                            parsed.clone()
                        };
                        (action.to_string(), tool_args)
                    };

                    self.emit(json!({
                        "type": "step",
                        "step": step,
                        "action": tool_name,
                        "tool": tool_name,
                        "thought": thought,
                        "args": args,
                    }));

                    let tool_opt = self.tools.read().await.get(&tool_name);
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

                    // 1-step fast closure via `after_reply` when tool succeeded & screen actually changed
                    let after_reply = parsed["after_reply"]
                        .as_str()
                        .map(str::trim)
                        .filter(|s| !s.is_empty());
                    let tool_ok = tool_result["ok"].as_bool().unwrap_or(true);
                    let unchanged = tool_result["global_diff"].as_f64().map(|d| d < 0.45).unwrap_or(false)
                        && tool_result["local_diff"].as_f64().map(|d| d < 0.8).unwrap_or(false);

                    if let Some(reply) = after_reply {
                        if tool_ok && !unchanged {
                            final_reply = reply.to_string();
                            break;
                        }
                    }

                    messages.push(json!({ "role": "assistant", "content": resp.raw_content }));
                    let mut feedback = format!("工具 {tool_name} 执行结果: {tool_result}");
                    if unchanged {
                        feedback.push_str("\n⚠️ 画面几乎无变化，请勿重复相同点击，尝试更换定位方式或滚屏/搜索。");
                    }
                    messages.push(
                        self.build_visual_user_message(&feedback, include_screen)
                            .await,
                    );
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
            "brain": eff_mode,
            "brain_mode": eff_mode,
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
