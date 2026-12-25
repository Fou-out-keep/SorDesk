use axum::{
    extract::{
        ws::{Message, WebSocket, WebSocketUpgrade},
        ConnectInfo, Multipart, State,
    },
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{json, Value};
use sordesk_agent::{
    is_barge_in_stop_phrase, probe_openai_endpoint, transcribe_audio_api, AgentOrchestrator,
    McpBridge, PlaybookRegistry, ToolContext, ToolRegistry, WorkspaceIndex,
};
use sordesk_platform::{create_app_launcher, create_display_ops, DisplayOps};
use sordesk_protocol::{default_provider_presets, AppConfig, PortalSummary, SettingsPatch};
use sordesk_vision::{
    encode_wav_16k, init_ort_dynamic, trim_wav_silence_16k, OcrProvider, PpOcrV6Engine,
    StreamingTurnTracker, TurnConfig,
};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Instant;
use tokio::sync::RwLock;
use tracing::{info, warn};

struct AppState {
    started_at: Instant,
    root_dir: PathBuf,
    config: Arc<RwLock<AppConfig>>,
    display_ops: Arc<dyn DisplayOps>,
    workspace: Arc<RwLock<WorkspaceIndex>>,
    ocr: Arc<PpOcrV6Engine>,
    tools: Arc<RwLock<ToolRegistry>>,
    mcp: Arc<McpBridge>,
    orchestrator: Arc<AgentOrchestrator>,
}

fn resolve_root_dir() -> PathBuf {
    if let Ok(p) = std::env::var("SORDESK_ROOT") {
        let pb = PathBuf::from(p);
        if pb.is_dir() {
            return pb;
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        if cwd.join("playbooks").is_dir() || cwd.join("data").is_dir() {
            return cwd;
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            return dir.to_path_buf();
        }
    }
    PathBuf::from(".")
}

fn check_auth(
    addr: &SocketAddr,
    headers: &HeaderMap,
    access_token: &str,
) -> Result<(), (StatusCode, Json<Value>)> {
    let forwarded = headers.contains_key("x-forwarded-for") || headers.contains_key("x-real-ip");
    if addr.ip().is_loopback() && !forwarded {
        return Ok(());
    }
    let header_tok = headers
        .get("x-access-token")
        .and_then(|v| v.to_str().ok())
        .or_else(|| {
            headers
                .get("authorization")
                .and_then(|v| v.to_str().ok())
                .and_then(|s| s.strip_prefix("Bearer "))
        })
        .unwrap_or("");
    if !access_token.is_empty() && header_tok == access_token {
        Ok(())
    } else {
        Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({ "ok": false, "error": "Unauthorized: invalid X-Access-Token" })),
        ))
    }
}

async fn route_root(State(st): State<Arc<AppState>>) -> Json<Value> {
    let cfg = st.config.read().await;
    Json(json!({
        "service": "SorDesk AI Host Hub (Rust Native)",
        "version": env!("CARGO_PKG_VERSION"),
        "engine": "rust-axum-tokio",
        "uptime_sec": st.started_at.elapsed().as_secs(),
        "port": cfg.port,
        "web_ui": false,
        "hint": "请在 SorDesk AI 手机端或电脑端客户端中连接管理"
    }))
}

async fn route_auth_check(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    match check_auth(&addr, &headers, &tok) {
        Ok(()) => Json(json!({ "ok": true, "authenticated": true })).into_response(),
        Err(e) => e.into_response(),
    }
}

async fn route_status(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, &cfg.access_token) {
        return e.into_response();
    }
    let tools_count = st.tools.read().await.len();
    let projects_count = st.workspace.read().await.projects.len();
    Json(json!({
        "ok": true,
        "engine": "sordesk-hub-rust",
        "version": env!("CARGO_PKG_VERSION"),
        "uptime_sec": st.started_at.elapsed().as_secs(),
        "busy": st.orchestrator.is_busy(),
        "settings": cfg.public_dict(),
        "ocr": st.ocr.status(),
        "tools_count": tools_count,
        "workspace_projects": projects_count,
        "playbooks_count": st.orchestrator.playbooks.entries.len(),
    }))
    .into_response()
}

async fn route_v2_status(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, &cfg.access_token) {
        return e.into_response();
    }
    let (asr_url, _, asr_model, asr_reused) = cfg.resolved_asr_endpoint();
    let (gui_url, _, gui_model, gui_reused) = cfg.resolved_gui_endpoint();
    let asr_active = if !asr_url.is_empty() {
        format!("external_api ({asr_model})")
    } else {
        "builtin_cpu_sensevoice".to_string()
    };
    let gui_active = if !gui_url.is_empty() {
        format!("external_api ({gui_model})")
    } else {
        "primary_vlm_direct".to_string()
    };

    Json(json!({
        "ok": true,
        "version": env!("CARGO_PKG_VERSION"),
        "runtime": "rust-native",
        "uptime_sec": st.started_at.elapsed().as_secs(),
        "busy": st.orchestrator.is_busy(),
        "primary_brain": {
            "base_url": cfg.local_llm_base_url,
            "model": cfg.local_llm_model,
            "configured": !cfg.local_llm_base_url.is_empty(),
            "short_thinking": cfg.short_thinking_enabled,
        },
        "asr": {
            "active": asr_active,
            "base_url": asr_url,
            "model": asr_model,
            "reused_primary": asr_reused,
        },
        "gui_grounder": {
            "active": gui_active,
            "base_url": gui_url,
            "model": gui_model,
            "reused_primary": gui_reused,
        },
        "ocr": st.ocr.status(),
        "turn_detector": {
            "engine": "rust-ort-silero-vad-v5+smart-turn-v3.2",
            "silero_vad_exists": st.root_dir.join("data/models/smart-turn-v3/silero_vad.onnx").is_file(),
            "smart_turn_exists": st.root_dir.join("data/models/smart-turn-v3/smart-turn-v3.2-cpu.onnx").is_file(),
        },
        "mcp": {
            "enabled": true,
            "endpoint": "/api/mcp/rpc",
            "tools_exposed": st.tools.read().await.len(),
            "external_servers": st.mcp.configured_servers.len(),
        },
        "settings": cfg.public_dict(),
    }))
    .into_response()
}

async fn route_ops_telemetry(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, &cfg.access_token) {
        return e.into_response();
    }
    let asr_name = if cfg.asr_model.is_empty() {
        "builtin-cpu"
    } else {
        &cfg.asr_model
    };
    let portal = PortalSummary {
        active: true,
        width: 0,
        height: 0,
        state: "rust_native_zero_fork".to_string(),
    };
    let tel = st
        .display_ops
        .quick_telemetry(portal, &cfg.local_llm_model, asr_name)
        .await;
    Json(tel).into_response()
}

#[derive(Deserialize)]
struct OpsActionReq {
    action: String,
    #[serde(default)]
    enabled: Option<bool>,
}

async fn route_ops_action(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<OpsActionReq>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    match body.action.as_str() {
        "privacy_on" => Json(st.display_ops.set_privacy_screen(true).await).into_response(),
        "privacy_off" => Json(st.display_ops.set_privacy_screen(false).await).into_response(),
        "privacy_toggle" => {
            let next = if let Some(en) = body.enabled {
                en
            } else {
                !st.display_ops.get_privacy_state().await.enabled
            };
            Json(st.display_ops.set_privacy_screen(next).await).into_response()
        }
        "lock_screen" => Json(st.display_ops.lock_screen().await).into_response(),
        "virtual_display_status" => Json(json!({
            "ok": true,
            "virtual_display": st.display_ops.virtual_display_status()
        }))
        .into_response(),
        other => (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": format!("Unsupported ops action: {other}") })),
        )
            .into_response(),
    }
}

async fn route_presets(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    Json(json!({ "ok": true, "presets": default_provider_presets() })).into_response()
}

async fn route_update_settings(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(patch): Json<SettingsPatch>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    let mut cfg = st.config.write().await;
    let roots_changed = patch.workspace_roots.is_some();
    if let Err(e) = cfg.update_runtime_overrides(patch) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response();
    }
    let public = cfg.public_dict();
    let new_roots = cfg.workspace_roots.clone();
    drop(cfg);

    if roots_changed {
        let ws = st.workspace.clone();
        tokio::task::spawn_blocking(move || WorkspaceIndex::build(&new_roots))
            .await
            .ok()
            .map(|idx| async move {
                *ws.write().await = idx;
            });
    }
    Json(json!({ "ok": true, "settings": public })).into_response()
}

#[derive(Deserialize)]
struct TestConnReq {
    #[serde(default)]
    target: String,
    #[serde(default)]
    base_url: Option<String>,
    #[serde(default)]
    api_key: Option<String>,
    #[serde(default)]
    model: Option<String>,
}

async fn route_test_settings(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<TestConnReq>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, &cfg.access_token) {
        return e.into_response();
    }

    let (default_url, default_key, default_model) = match body.target.as_str() {
        "asr" => {
            let (u, k, m, _) = cfg.resolved_asr_endpoint();
            (u, k, m)
        }
        "gui" => {
            let (u, k, m, _) = cfg.resolved_gui_endpoint();
            (u, k, m)
        }
        "cloud" | "openai" => (
            cfg.openai_base_url.clone(),
            cfg.openai_api_key.clone(),
            cfg.openai_model.clone(),
        ),
        _ => (
            cfg.local_llm_base_url.clone(),
            cfg.local_llm_api_key.clone(),
            cfg.local_llm_model.clone(),
        ),
    };

    let url = body
        .base_url
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(default_url);
    let key = body
        .api_key
        .filter(|s| s != "__KEEP__")
        .unwrap_or(default_key);
    let model = body
        .model
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(default_model);

    let res = probe_openai_endpoint(&url, &key, &model).await;
    Json(res).into_response()
}

async fn route_tools(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    let specs = st.tools.read().await.list_specs();
    Json(json!({ "ok": true, "count": specs.len(), "tools": specs })).into_response()
}

async fn route_mcp_rpc(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<Value>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    let resp = st.mcp.handle_rpc(body, &st.orchestrator.ctx).await;
    Json(resp).into_response()
}

#[derive(Deserialize)]
struct TaskReq {
    #[serde(alias = "text", alias = "prompt")]
    instruction: String,
    #[serde(default)]
    mode: Option<String>,
}

async fn route_task(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<TaskReq>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    let orch = st.orchestrator.clone();
    let instr = body.instruction.clone();
    let mode = body.mode.clone();
    tokio::spawn(async move {
        if let Err(e) = orch.run_task(instr, mode).await {
            warn!(error = %e, "Background task failed");
        }
    });
    Json(json!({ "ok": true, "accepted": true })).into_response()
}

async fn route_task_stop(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    st.orchestrator.stop_current();
    Json(json!({ "ok": true })).into_response()
}

#[derive(Deserialize)]
struct ConfirmReq {
    confirm_id: String,
    approved: bool,
}

async fn route_task_confirm(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<ConfirmReq>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    let matched = st
        .orchestrator
        .submit_confirmation(&body.confirm_id, body.approved)
        .await;
    Json(json!({ "ok": matched })).into_response()
}

#[derive(Deserialize)]
struct ClarifyReq {
    clarify_id: String,
    answer: String,
}

async fn route_task_clarify(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<ClarifyReq>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    let matched = st
        .orchestrator
        .submit_clarification(&body.clarify_id, body.answer)
        .await;
    Json(json!({ "ok": matched })).into_response()
}

async fn route_chat_reset(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    st.orchestrator.reset_chat().await;
    Json(json!({ "ok": true })).into_response()
}

async fn route_voice(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    mut multipart: Multipart,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, &cfg.access_token) {
        return e.into_response();
    }

    let mut audio_bytes: Option<Vec<u8>> = None;
    let mut mode: Option<String> = None;

    while let Ok(Some(field)) = multipart.next_field().await {
        let name = field.name().unwrap_or("").to_string();
        if name == "file" || name == "audio" {
            if let Ok(b) = field.bytes().await {
                audio_bytes = Some(b.to_vec());
            }
        } else if name == "mode" {
            if let Ok(t) = field.text().await {
                mode = Some(t);
            }
        }
    }

    let Some(raw_wav) = audio_bytes else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "Missing multipart audio file" })),
        )
            .into_response();
    };

    let (trimmed_wav, trim_stats) = trim_wav_silence_16k(&raw_wav, 140, 20, 0.008);
    let (asr_url, asr_key, asr_model, _) = cfg.resolved_asr_endpoint();
    if asr_url.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({
                "ok": false,
                "error": "未配置外部高精度 ASR 接口（请在客户端模型设置中填入 ASR 模型或接口地址）",
                "trim": { "trimmed": trim_stats.trimmed, "orig_ms": trim_stats.orig_ms, "kept_ms": trim_stats.kept_ms }
            })),
        )
            .into_response();
    }

    let hint = st.workspace.read().await.hotwords_prompt_hint();
    match transcribe_audio_api(
        &asr_url,
        &asr_key,
        &asr_model,
        &cfg.asr_protocol,
        &cfg.asr_language,
        &hint,
        trimmed_wav,
    )
    .await
    {
        Ok(text) => {
            if !text.is_empty() {
                let orch = st.orchestrator.clone();
                let t = text.clone();
                tokio::spawn(async move {
                    let _ = orch.run_task(t, mode).await;
                });
            }
            Json(json!({
                "ok": true,
                "text": text,
                "trim": { "trimmed": trim_stats.trimmed, "orig_ms": trim_stats.orig_ms, "kept_ms": trim_stats.kept_ms }
            }))
            .into_response()
        }
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response(),
    }
}

async fn route_ws_control(
    ws: WebSocketUpgrade,
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    ws.on_upgrade(move |socket| handle_ws_control(socket, st))
}

async fn handle_ws_control(socket: WebSocket, st: Arc<AppState>) {
    let (mut sender, mut receiver) = socket.split();
    let mut rx = st.orchestrator.events_tx.subscribe();

    let send_task = tokio::spawn(async move {
        while let Ok(evt) = rx.recv().await {
            if sender.send(Message::Text(evt.to_string())).await.is_err() {
                break;
            }
        }
    });

    while let Some(Ok(msg)) = receiver.next().await {
        if let Message::Text(txt) = msg {
            if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                match val["op"].as_str().or_else(|| val["type"].as_str()).unwrap_or("") {
                    "task" => {
                        let instr = val["instruction"]
                            .as_str()
                            .or_else(|| val["text"].as_str())
                            .unwrap_or("")
                            .to_string();
                        let mode = val["mode"].as_str().map(str::to_string);
                        let orch = st.orchestrator.clone();
                        tokio::spawn(async move {
                            let _ = orch.run_task(instr, mode).await;
                        });
                    }
                    "stop" | "barge_in" => st.orchestrator.stop_current(),
                    "reset" => st.orchestrator.reset_chat().await,
                    "confirm" => {
                        let cid = val["confirm_id"].as_str().unwrap_or("");
                        let ok = val["approved"].as_bool().unwrap_or(false);
                        st.orchestrator.submit_confirmation(cid, ok).await;
                    }
                    "clarify" => {
                        let cid = val["clarify_id"].as_str().unwrap_or("");
                        let ans = val["answer"].as_str().unwrap_or("").to_string();
                        st.orchestrator.submit_clarification(cid, ans).await;
                    }
                    _ => {}
                }
            }
        }
    }
    send_task.abort();
}

async fn route_ws_voice_stream(
    ws: WebSocketUpgrade,
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, &tok) {
        return e.into_response();
    }
    ws.on_upgrade(move |socket| handle_ws_voice_stream(socket, st))
}

async fn handle_ws_voice_stream(mut socket: WebSocket, st: Arc<AppState>) {
    let root = st.root_dir.clone();
    let tracker = Arc::new(StdMutex::new(StreamingTurnTracker::new(
        &root,
        TurnConfig::default(),
    )));
    let (has_vad, has_turn) = tracker.lock().map(|t| t.has_onnx_models()).unwrap_or((false, false));
    let _ = socket
        .send(Message::Text(
            json!({
                "type": "voice_ready",
                "engine": "rust-ort",
                "silero_vad": has_vad,
                "smart_turn": has_turn,
            })
            .to_string(),
        ))
        .await;

    while let Some(Ok(msg)) = socket.next().await {
        match msg {
            Message::Binary(pcm) => {
                let tr = tracker.clone();
                let pcm_vec = pcm.to_vec();
                let Ok(ev) = tokio::task::spawn_blocking(move || {
                    tr.lock().unwrap().feed_pcm16(&pcm_vec)
                })
                .await
                else {
                    continue;
                };

                if ev.barge_in {
                    st.orchestrator.pause_for_barge_in();
                    let _ = socket
                        .send(Message::Text(json!({ "type": "barge_in" }).to_string()))
                        .await;
                }
                if ev.speech_discarded {
                    st.orchestrator.resume_from_barge_in();
                }

                if let Some(audio) = ev.complete_audio {
                    let wav = encode_wav_16k(&audio);
                    let cfg = st.config.read().await.clone();
                    let (asr_url, asr_key, asr_model, _) = cfg.resolved_asr_endpoint();
                    let hint = st.workspace.read().await.hotwords_prompt_hint();

                    if !asr_url.is_empty() {
                        match transcribe_audio_api(
                            &asr_url,
                            &asr_key,
                            &asr_model,
                            &cfg.asr_protocol,
                            &cfg.asr_language,
                            &hint,
                            wav,
                        )
                        .await
                        {
                            Ok(text) if !text.is_empty() => {
                                let _ = socket
                                    .send(Message::Text(
                                        json!({
                                            "type": "transcript",
                                            "text": text,
                                            "reason": ev.complete_reason,
                                            "turn_prob": ev.turn_prob,
                                        })
                                        .to_string(),
                                    ))
                                    .await;

                                if is_barge_in_stop_phrase(&text) {
                                    st.orchestrator.stop_current();
                                } else {
                                    st.orchestrator.resume_from_barge_in();
                                    let orch = st.orchestrator.clone();
                                    tokio::spawn(async move {
                                        let _ = orch.run_task(text, None).await;
                                    });
                                }
                            }
                            _ => st.orchestrator.resume_from_barge_in(),
                        }
                    } else {
                        st.orchestrator.resume_from_barge_in();
                    }
                }
            }
            Message::Text(txt) => {
                if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                    if val["op"].as_str() == Some("barge_in") {
                        st.orchestrator.stop_current();
                    } else if val["op"].as_str() == Some("flush") {
                        let tr = tracker.clone();
                        let _ = tokio::task::spawn_blocking(move || tr.lock().unwrap().force_flush()).await;
                    }
                }
            }
            Message::Close(_) => break,
            _ => {}
        }
    }
    st.orchestrator.resume_from_barge_in();
}

fn build_router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/", get(route_root))
        .route("/api/auth/check", get(route_auth_check))
        .route("/api/status", get(route_status))
        .route("/api/v2/status", get(route_v2_status))
        .route("/api/ops/telemetry", get(route_ops_telemetry))
        .route("/api/ops/action", post(route_ops_action))
        .route("/api/providers/presets", get(route_presets))
        .route("/api/settings", post(route_update_settings))
        .route("/api/settings/test", post(route_test_settings))
        .route("/api/tools", get(route_tools))
        .route("/api/mcp/rpc", post(route_mcp_rpc))
        .route("/api/task", post(route_task))
        .route("/api/task/stop", post(route_task_stop))
        .route("/api/task/confirm", post(route_task_confirm))
        .route("/api/task/clarify", post(route_task_clarify))
        .route("/api/chat/reset", post(route_chat_reset))
        .route("/api/voice", post(route_voice))
        .route("/ws/control", get(route_ws_control))
        .route("/ws/voice_stream", get(route_ws_voice_stream))
        .with_state(state)
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "sordesk_hub=info,sordesk_agent=info,sordesk_vision=info".into()),
        )
        .init();

    let started_at = Instant::now();
    let root_dir = resolve_root_dir();
    let cfg = AppConfig::load(root_dir.clone())?;
    let bind_addr: SocketAddr = format!("{}:{}", cfg.host, cfg.port).parse()?;
    let ws_roots = cfg.workspace_roots.clone();

    let _ = init_ort_dynamic(&root_dir);
    let display_ops = create_display_ops();
    let app_launcher = create_app_launcher();
    let workspace = Arc::new(RwLock::new(WorkspaceIndex::build(&ws_roots)));
    let ocr = Arc::new(PpOcrV6Engine::load(&root_dir));
    let playbooks = Arc::new(PlaybookRegistry::load(&root_dir));
    let tools = Arc::new(RwLock::new(ToolRegistry::with_builtins()));
    let config = Arc::new(RwLock::new(cfg));

    let tool_ctx = Arc::new(ToolContext {
        config: config.clone(),
        display_ops: display_ops.clone(),
        app_launcher,
        workspace: workspace.clone(),
    });
    let mcp = Arc::new(McpBridge::new(&root_dir, tools.clone()));
    let orchestrator = Arc::new(AgentOrchestrator::new(tools.clone(), playbooks, tool_ctx));

    let state = Arc::new(AppState {
        started_at,
        root_dir: root_dir.clone(),
        config,
        display_ops,
        workspace,
        ocr,
        tools,
        mcp,
        orchestrator,
    });

    let app = build_router(state);
    let listener = tokio::net::TcpListener::bind(bind_addr).await?;
    info!(
        addr = %bind_addr,
        root = %root_dir.display(),
        boot_ms = started_at.elapsed().as_millis(),
        "SorDesk AI Rust Hub online"
    );

    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .await?;
    Ok(())
}
