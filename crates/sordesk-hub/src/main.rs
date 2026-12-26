use axum::{
    extract::{
        ws::{Message, WebSocket, WebSocketUpgrade},
        ConnectInfo, Multipart, Query, State,
    },
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{json, Value};
use sordesk_agent::{
    classify_partial_speech, execute_ptc_action, is_barge_in_stop_phrase, is_local_or_lan_url,
    is_service_tripped, probe_openai_endpoint, transcribe_audio_api, AgentOrchestrator,
    EarlyAction, EarlyDecisionSession, McpBridge, PlaybookRegistry, ToolContext, ToolRegistry,
    WorkspaceIndex,
};
use sordesk_platform::{
    create_app_launcher, create_desktop_controller, create_display_ops, AppLauncher,
    DesktopController, DisplayOps,
};
use sordesk_protocol::{default_provider_presets, AppConfig, SettingsPatch};
use sordesk_vision::{
    encode_wav_16k, ensure_wav_16k_bytes, init_ort_dynamic, GuiGrounder, OcrProvider,
    PpOcrV6Engine, SenseVoiceEngine, StreamingTurnTracker, TurnConfig,
};
use std::collections::HashMap;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Instant;
use tokio::sync::RwLock;
use tracing::{info, warn};

const BUILTIN_CANVAS_HTML: &str = include_str!("canvas.html");

#[derive(Default, Clone)]
struct CanvasState {
    strokes: usize,
    points: usize,
    width: u32,
    height: u32,
    png_bytes: Vec<u8>,
}

struct AppState {
    started_at: Instant,
    root_dir: PathBuf,
    config: Arc<RwLock<AppConfig>>,
    display_ops: Arc<dyn DisplayOps>,
    app_launcher: Arc<dyn AppLauncher>,
    desktop: Arc<dyn DesktopController>,
    workspace: Arc<RwLock<WorkspaceIndex>>,
    ocr: Arc<PpOcrV6Engine>,
    sensevoice: Arc<SenseVoiceEngine>,
    tools: Arc<RwLock<ToolRegistry>>,
    mcp: Arc<McpBridge>,
    orchestrator: Arc<AgentOrchestrator>,
    canvas: Arc<RwLock<CanvasState>>,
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
            if dir.join("data").is_dir() || dir.join("playbooks").is_dir() {
                return dir.to_path_buf();
            }
            if let Some(parent) = dir.parent().and_then(|p| p.parent()) {
                if parent.join("data").is_dir() || parent.join("playbooks").is_dir() {
                    return parent.to_path_buf();
                }
            }
            return dir.to_path_buf();
        }
    }
    PathBuf::from(".")
}

fn check_auth(
    addr: &SocketAddr,
    headers: &HeaderMap,
    query_token: Option<&str>,
    access_token: &str,
) -> Result<(), (StatusCode, Json<Value>)> {
    let forwarded = headers.contains_key("x-forwarded-for") || headers.contains_key("x-real-ip");
    if addr.ip().is_loopback() && !forwarded {
        return Ok(());
    }
    let header_tok = headers
        .get("x-auth-token")
        .or_else(|| headers.get("x-access-token"))
        .and_then(|v| v.to_str().ok())
        .or_else(|| {
            headers
                .get("authorization")
                .and_then(|v| v.to_str().ok())
                .and_then(|s| s.strip_prefix("Bearer "))
        })
        .or(query_token)
        .unwrap_or("");
    if !access_token.is_empty() && header_tok == access_token {
        Ok(())
    } else {
        Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({ "ok": false, "error": "Unauthorized: invalid auth token" })),
        ))
    }
}

/// Unified 2-tier ASR: tries configured External ASR API (`openai_audio` or `chat_audio`) first,
/// then falls back seamlessly to Built-in Pure-Rust CPU SenseVoice-Small (0.23B int8 ONNX)!
async fn transcribe_unified(
    st: &AppState,
    cfg: &AppConfig,
    wav_bytes: Vec<u8>,
) -> Result<(String, String, u64), String> {
    let t0 = Instant::now();
    let (asr_url, asr_key, asr_model, _) = cfg.resolved_asr_endpoint();
    let hint = st.workspace.read().await.hotwords_prompt_hint();

    let eff_asr_model = if asr_model.is_empty() {
        "whisper-1".to_string()
    } else {
        asr_model.clone()
    };
    let skip_external = !asr_url.is_empty()
        && is_local_or_lan_url(&asr_url)
        && is_service_tripped(&asr_url, "asr", &eff_asr_model);

    if !asr_url.is_empty() && !skip_external {
        match transcribe_audio_api(
            &asr_url,
            &asr_key,
            &asr_model,
            &cfg.asr_protocol,
            &cfg.asr_language,
            &hint,
            wav_bytes.clone(),
        )
        .await
        {
            Ok(txt) if !txt.is_empty() => {
                let engine = if asr_model.is_empty() {
                    "external-asr".to_string()
                } else {
                    asr_model
                };
                return Ok((txt, engine, t0.elapsed().as_millis() as u64));
            }
            Ok(_) => {}
            Err(e) => {
                warn!(error = %e, "External ASR unavailable, using built-in 45ms Rust SenseVoice-Small");
            }
        }
    }

    if st.sensevoice.is_ready() {
        let sv = st.sensevoice.clone();
        let lang = cfg.asr_language.clone();
        let res = tokio::task::spawn_blocking(move || sv.transcribe_wav(&wav_bytes, &lang))
            .await
            .map_err(|e| format!("SenseVoice task error: {e}"))?
            .map_err(|e| format!("SenseVoice 推理失败: {e}"))?;
        return Ok((res.text, "sensevoice-small-rust".to_string(), res.latency_ms));
    }

    Err("未配置外部 ASR 且内置 SenseVoice-Small 模型不可用".to_string())
}

fn build_asr_status(cfg: &AppConfig, sv: &SenseVoiceEngine) -> Value {
    let (eff_url, _, eff_model, reused) = cfg.resolved_asr_endpoint();
    if !eff_url.is_empty() {
        let active_model = if eff_model.is_empty() {
            "external-asr".to_string()
        } else {
            eff_model.clone()
        };
        let suffix = if reused { "复用主大脑网关" } else { "外部语音 API" };
        json!({
            "loaded": true,
            "mode": if reused { "primary_gateway" } else { "external" },
            "model": active_model,
            "engine": format!("{active_model} ({suffix})"),
            "external_configured": true,
            "reused_primary_gateway": reused,
            "external_base_url": eff_url,
            "builtin_sensevoice_ready": sv.is_ready(),
            "ready_on_disk": true,
            "language": cfg.asr_language,
        })
    } else {
        json!({
            "loaded": sv.is_ready(),
            "mode": "builtin_cpu",
            "model": "sensevoice-small-int8",
            "engine": "SenseVoice-Small (内置纯CPU Rust · 0.23B)",
            "external_configured": false,
            "reused_primary_gateway": false,
            "external_base_url": "",
            "builtin_sensevoice_ready": sv.is_ready(),
            "ready_on_disk": sv.is_ready(),
            "language": cfg.asr_language,
        })
    }
}

async fn route_root(State(st): State<Arc<AppState>>) -> Json<Value> {
    let cfg = st.config.read().await;
    Json(json!({
        "service": "SorDesk AI Host Hub (100% Rust Native)",
        "version": env!("CARGO_PKG_VERSION"),
        "engine": "rust-axum-tokio",
        "uptime_sec": st.started_at.elapsed().as_secs(),
        "port": cfg.port,
        "web_ui": false,
        "portal": st.desktop.status_json(),
        "hint": "请在 SorDesk AI 手机端或电脑端客户端中连接管理"
    }))
}

async fn route_auth_check(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    match check_auth(&addr, &headers, q.get("token").map(String::as_str), &tok) {
        Ok(()) => Json(json!({ "ok": true, "authenticated": true, "local": addr.ip().is_loopback() }))
            .into_response(),
        Err(e) => e.into_response(),
    }
}

async fn route_status(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &cfg.access_token) {
        return e.into_response();
    }
    let tools_count = st.tools.read().await.len();
    let projects_count = st.workspace.read().await.projects.len();
    let ocr_st = st.ocr.status();
    let asr_st = build_asr_status(&cfg, &st.sensevoice);
    let gui_st = GuiGrounder::status(&cfg);
    let pub_cfg = cfg.public_dict();
    let history = st.orchestrator.recent_history(10).await;

    Json(json!({
        "ok": true,
        "engine": "sordesk-hub-rust",
        "runtime": "rust-native",
        "version": env!("CARGO_PKG_VERSION"),
        "uptime_sec": st.started_at.elapsed().as_secs(),
        "busy": st.orchestrator.is_busy(),
        "portal": st.desktop.status_json(),
        "local_llm": {
            "base_url": cfg.local_llm_base_url,
            "model": cfg.local_llm_model,
            "configured": !cfg.local_llm_base_url.is_empty(),
        },
        "local_ocr": ocr_st,
        "ocr": st.ocr.status(),
        "asr": asr_st,
        "gui_grounder": gui_st,
        "turn_detector": {
            "ready": st.root_dir.join("data/models/smart-turn-v3/smart-turn-v3.2-cpu.onnx").is_file(),
            "engine": "Silero VAD v5 + Smart Turn v3.2 (Rust ORT)",
            "silero_vad_exists": st.root_dir.join("data/models/smart-turn-v3/silero_vad.onnx").is_file(),
            "smart_turn_exists": st.root_dir.join("data/models/smart-turn-v3/smart-turn-v3.2-cpu.onnx").is_file(),
        },
        "workspace": {
            "projects_count": projects_count,
            "roots": cfg.workspace_roots,
        },
        "chrome_cdp": {
            "url": cfg.chrome_cdp_url,
        },
        "config": pub_cfg,
        "settings": cfg.public_dict(),
        "history": history,
        "tools_count": tools_count,
        "playbooks_count": st.orchestrator.playbooks.entries.len(),
    }))
    .into_response()
}

async fn route_v2_status(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &cfg.access_token) {
        return e.into_response();
    }
    Json(json!({
        "ok": true,
        "version": env!("CARGO_PKG_VERSION"),
        "runtime": "rust-native",
        "uptime_sec": st.started_at.elapsed().as_secs(),
        "busy": st.orchestrator.is_busy(),
        "portal": st.desktop.status_json(),
        "primary_brain": {
            "base_url": cfg.local_llm_base_url,
            "model": cfg.local_llm_model,
            "configured": !cfg.local_llm_base_url.is_empty(),
            "short_thinking": cfg.short_thinking_enabled,
        },
        "asr": build_asr_status(&cfg, &st.sensevoice),
        "gui_grounder": GuiGrounder::status(&cfg),
        "ocr": st.ocr.status(),
        "sensevoice": st.sensevoice.status(),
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
        "config": cfg.public_dict(),
        "settings": cfg.public_dict(),
    }))
    .into_response()
}

#[derive(Default, Deserialize)]
struct PortalStartReq {
    #[serde(default)]
    force_reprompt: bool,
}

async fn route_portal_start(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    body: Option<Json<PortalStartReq>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    let force = body.map(|b| b.force_reprompt).unwrap_or(false);
    match st.desktop.start(force).await {
        Ok(portal_st) => {
            st.orchestrator
                .emit(json!({ "type": "portal_status", "portal": portal_st }));
            Json(portal_st).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response(),
    }
}

async fn route_portal_stop(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    match st.desktop.stop().await {
        Ok(portal_st) => {
            st.orchestrator
                .emit(json!({ "type": "portal_status", "portal": portal_st }));
            Json(portal_st).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response(),
    }
}

async fn route_chrome_start(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    let res = st.app_launcher.open_app("chrome").unwrap_or_else(|e| e.to_string());
    let cdp_url = st.config.read().await.chrome_cdp_url.clone();
    Json(json!({ "ok": true, "launched": res, "chrome_cdp": { "url": cdp_url } })).into_response()
}

async fn route_screenshot(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    match st.desktop.latest_frame() {
        Some((jpeg, _, _, _)) => ([(header::CONTENT_TYPE, "image/jpeg")], jpeg).into_response(),
        None => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "ok": false, "detail": "桌面流未激活或暂无画面" })),
        )
            .into_response(),
    }
}

async fn route_get_clipboard(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    let desk = st.desktop.clone();
    let text = tokio::task::spawn_blocking(move || desk.get_clipboard().unwrap_or_default())
        .await
        .unwrap_or_default();
    Json(json!({ "text": text })).into_response()
}

#[derive(Deserialize)]
struct ClipboardReq {
    text: String,
    #[serde(default)]
    paste: bool,
    #[serde(default)]
    terminal: bool,
    #[serde(default)]
    press_enter: bool,
}

async fn route_set_clipboard(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<ClipboardReq>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    if body.paste {
        let ok = st
            .desktop
            .paste_text(&body.text, body.terminal, body.press_enter)
            .await
            .unwrap_or(false);
        return Json(json!({ "ok": ok, "pasted": true })).into_response();
    }
    let desk = st.desktop.clone();
    let txt = body.text;
    let ok = tokio::task::spawn_blocking(move || desk.set_clipboard(&txt).is_ok())
        .await
        .unwrap_or(false);
    Json(json!({ "ok": ok, "pasted": false })).into_response()
}

async fn route_ops_telemetry(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &cfg.access_token) {
        return e.into_response();
    }
    let asr_name = if cfg.asr_model.is_empty() {
        "SenseVoice-Small Rust"
    } else {
        &cfg.asr_model
    };
    let tel = st
        .display_ops
        .quick_telemetry(st.desktop.status(), &cfg.local_llm_model, asr_name)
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
    let cfg = st.config.read().await.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &cfg.access_token) {
        return e.into_response();
    }
    match body.action.as_str() {
        "telemetry" => {
            let asr_name = if cfg.asr_model.is_empty() {
                "SenseVoice-Small Rust"
            } else {
                &cfg.asr_model
            };
            let tel = st
                .display_ops
                .quick_telemetry(st.desktop.status(), &cfg.local_llm_model, asr_name)
                .await;
            Json(tel).into_response()
        }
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
        "portal_reauth" => {
            let _ = st.desktop.stop().await;
            match st.desktop.start(true).await {
                Ok(pst) => Json(json!({
                    "ok": pst["active"].as_bool().unwrap_or(false),
                    "portal": pst,
                    "message": if pst["active"].as_bool().unwrap_or(false) {
                        "桌面控屏授权已刷新"
                    } else {
                        "已在电脑端发起屏幕共享授权弹窗，请点击允许"
                    }
                }))
                .into_response(),
                Err(e) => Json(json!({ "ok": false, "error": e.to_string() })).into_response(),
            }
        }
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
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    let mut presets = default_provider_presets();
    if let Some(obj) = presets.as_object_mut() {
        obj.insert("ok".to_string(), json!(true));
    }
    Json(presets).into_response()
}

async fn route_update_settings(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(patch): Json<SettingsPatch>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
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
        if let Ok(idx) = tokio::task::spawn_blocking(move || WorkspaceIndex::build(&new_roots)).await {
            *ws.write().await = idx;
        }
    }
    Json(json!({ "ok": true, "config": public, "settings": public })).into_response()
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
    if let Err(e) = check_auth(&addr, &headers, None, &cfg.access_token) {
        return e.into_response();
    }

    if body.target == "ocr" {
        return Json(json!({
            "ok": st.ocr.is_ready(),
            "detail": if st.ocr.is_ready() { "内置 Rust PP-OCRv6 Small 就绪" } else { "PP-OCRv6 模型未就绪" },
            "ocr": st.ocr.status(),
        }))
        .into_response();
    }

    let (default_url, default_key, default_model) = match body.target.as_str() {
        "asr" => {
            let (u, k, m, _) = cfg.resolved_asr_endpoint();
            if u.is_empty() && body.base_url.as_deref().unwrap_or("").trim().is_empty() {
                return Json(json!({
                    "ok": st.sensevoice.is_ready(),
                    "detail": if st.sensevoice.is_ready() {
                        "已启用内置 Rust CPU SenseVoice-Small (0.23B)"
                    } else {
                        "内置 SenseVoice 模型未下载"
                    }
                }))
                .into_response();
            }
            (u, k, m)
        }
        "gui" => {
            let (u, k, m, _) = cfg.resolved_gui_endpoint();
            if u.is_empty() && body.base_url.as_deref().unwrap_or("").trim().is_empty() {
                return Json(json!({
                    "ok": true,
                    "detail": "留空模式：自动由主大脑看图定位"
                }))
                .into_response();
            }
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

    let mut res = probe_openai_endpoint(&url, &key, &model).await;
    if let Some(obj) = res.as_object_mut() {
        let detail = obj
            .get("message")
            .or_else(|| obj.get("error"))
            .cloned()
            .unwrap_or_else(|| json!(""));
        obj.insert("detail".to_string(), detail);
    }
    Json(res).into_response()
}

async fn route_tools(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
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
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    let resp = st.mcp.handle_rpc(body, &st.orchestrator.ctx).await;
    Json(resp).into_response()
}

/// Phase-2 Host-Guarded Programmatic Tool Calling (PTC) localhost endpoint:
/// Accepts actions exclusively from loopback with the ephemeral per-script `X-PTC-Token`,
/// enforcing OS-Harm SafetyGate (Option A), step budget (<=80), cancel_notify, and physical mouse yield!
async fn route_ptc_exec(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<Value>,
) -> Response {
    if !addr.ip().is_loopback() {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({ "ok": false, "error": "PTC endpoint is loopback-only" })),
        )
            .into_response();
    }
    let provided = headers
        .get("x-ptc-token")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let expected = st.orchestrator.ctx.ptc_token.read().await.clone();
    if expected.is_empty() || provided != expected {
        return (
            StatusCode::UNAUTHORIZED,
            Json(json!({ "ok": false, "error": "Invalid or expired PTC session token" })),
        )
            .into_response();
    }
    match execute_ptc_action(&st.orchestrator, body).await {
        Ok(res) => Json(res).into_response(),
        Err(e) => (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response(),
    }
}

#[derive(Deserialize)]
struct TaskReq {
    #[serde(alias = "text", alias = "prompt")]
    instruction: String,
    #[serde(default, alias = "brain_mode")]
    mode: Option<String>,
    #[serde(default = "default_true")]
    include_screen: bool,
}

fn default_true() -> bool {
    true
}

async fn route_task(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
    Json(body): Json<TaskReq>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    let orch = st.orchestrator.clone();
    let instr = body.instruction.clone();
    let mode = body.mode.clone();
    let inc = body.include_screen;
    tokio::spawn(async move {
        if let Err(e) = orch.run_task(instr, mode, inc).await {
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
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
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
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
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
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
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
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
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
    if let Err(e) = check_auth(&addr, &headers, None, &cfg.access_token) {
        return e.into_response();
    }

    let mut audio_bytes: Option<Vec<u8>> = None;
    let mut suffix = ".wav".to_string();
    let mut mode: Option<String> = None;
    let mut auto_run = true;

    while let Ok(Some(field)) = multipart.next_field().await {
        let name = field.name().unwrap_or("").to_string();
        if name == "file" || name == "audio" {
            if let Some(fname) = field.file_name() {
                if let Some(dot) = fname.rfind('.') {
                    suffix = fname[dot..].to_string();
                }
            }
            if let Ok(b) = field.bytes().await {
                audio_bytes = Some(b.to_vec());
            }
        } else if name == "mode" || name == "brain_mode" {
            if let Ok(t) = field.text().await {
                mode = Some(t);
            }
        } else if name == "auto_run" {
            if let Ok(t) = field.text().await {
                auto_run = !matches!(t.to_lowercase().as_str(), "0" | "false" | "no");
            }
        }
    }

    let Some(raw_audio) = audio_bytes else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "Missing multipart audio file" })),
        )
            .into_response();
    };

    let wav_res = tokio::task::spawn_blocking(move || ensure_wav_16k_bytes(&raw_audio, &suffix))
        .await
        .map_err(|e| e.to_string())
        .and_then(|r| r.map_err(|e| e.to_string()));

    let wav_16k = match wav_res {
        Ok(w) => w,
        Err(e) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "ok": false, "error": e })),
            )
                .into_response();
        }
    };

    match transcribe_unified(&st, &cfg, wav_16k).await {
        Ok((text, engine, latency_ms)) => {
            info!(
                route = "api_voice",
                engine = %engine,
                latency_ms,
                text = %text.chars().take(120).collect::<String>(),
                "Voice transcribed"
            );
            if auto_run && !text.is_empty() {
                let orch = st.orchestrator.clone();
                let t = text.clone();
                tokio::spawn(async move {
                    let _ = orch.run_task(t, mode, true).await;
                });
            }
            Json(json!({
                "ok": true,
                "text": text,
                "transcript": {
                    "text": text,
                    "intent": text,
                    "latency_ms": latency_ms,
                    "engine": engine,
                }
            }))
            .into_response()
        }
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({ "ok": false, "error": e })),
        )
            .into_response(),
    }
}

async fn route_ws_control(
    ws: WebSocketUpgrade,
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &tok) {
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
                        let mode = val["brain_mode"]
                            .as_str()
                            .or_else(|| val["mode"].as_str())
                            .map(str::to_string);
                        let orch = st.orchestrator.clone();
                        tokio::spawn(async move {
                            let _ = orch.run_task(instr, mode, true).await;
                        });
                    }
                    "stop" | "barge_in" => st.orchestrator.stop_current(),
                    "reset" => st.orchestrator.reset_chat().await,
                    "confirm" => {
                        let cid = val["confirm_id"].as_str().unwrap_or("");
                        let ok = val["approved"].as_bool().unwrap_or(false);
                        st.orchestrator.submit_confirmation(cid, ok).await;
                    }
                    "clarify" | "clarify_reply" => {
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
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &tok) {
        return e.into_response();
    }
    ws.on_upgrade(move |socket| handle_ws_voice_stream(socket, st))
}

async fn handle_ws_voice_stream(socket: WebSocket, st: Arc<AppState>) {
    let (ws_tx, mut ws_rx) = socket.split();
    let ws_tx = Arc::new(tokio::sync::Mutex::new(ws_tx));

    let root = st.root_dir.clone();
    let tracker = Arc::new(StdMutex::new(StreamingTurnTracker::new(
        &root,
        TurnConfig::default(),
    )));
    let (has_vad, has_turn) = tracker.lock().map(|t| t.has_onnx_models()).unwrap_or((false, false));
    {
        let mut s = ws_tx.lock().await;
        let _ = s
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
    }

    // Forward orchestrator dialog events directly over voice_stream (matching ai_bridge.dart dedup)
    let mut evt_rx = st.orchestrator.events_tx.subscribe();
    let ws_tx_fwd = ws_tx.clone();
    let fwd_task = tokio::spawn(async move {
        while let Ok(evt) = evt_rx.recv().await {
            let t = evt["type"].as_str().unwrap_or("");
            if matches!(
                t,
                "task_start" | "step" | "task_done" | "task_stopped" | "confirm_required" | "ask_user"
            ) {
                let mut s = ws_tx_fwd.lock().await;
                if s.send(Message::Text(evt.to_string())).await.is_err() {
                    break;
                }
            }
        }
    });

    let mut brain_mode: Option<String> = None;
    let early_sess = Arc::new(EarlyDecisionSession::new());
    let mut last_partial_at = Instant::now() - std::time::Duration::from_secs(5);
    let mut prefetched_this_turn = false;
    let mut was_in_speech = false;

    while let Some(Ok(msg)) = ws_rx.next().await {
        let mut pcm_bytes: Option<Vec<u8>> = None;
        let mut flushed_audio: Option<Vec<f32>> = None;

        match msg {
            Message::Binary(pcm) => {
                pcm_bytes = Some(pcm.to_vec());
            }
            Message::Text(txt) => {
                if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                    match val["op"].as_str().unwrap_or("") {
                        "stream_start" => {
                            if let Some(bm) = val["brain_mode"]
                                .as_str()
                                .or_else(|| val["brain"].as_str())
                            {
                                if !bm.trim().is_empty() {
                                    brain_mode = Some(bm.trim().to_string());
                                }
                            }
                            if let Ok(mut tr) = tracker.lock() {
                                tr.reset();
                            }
                            prefetched_this_turn = false;
                            was_in_speech = false;
                        }
                        "pcm_frame" => {
                            if let Some(b64) = val["data"].as_str() {
                                if let Ok(raw) = B64_STD.decode(b64) {
                                    pcm_bytes = Some(raw);
                                }
                            }
                        }
                        "barge_in" => {
                            early_sess.next_generation();
                            st.orchestrator.stop_current();
                            let mut s = ws_tx.lock().await;
                            let _ = s
                                .send(Message::Text(json!({ "type": "barge_in_ack" }).to_string()))
                                .await;
                        }
                        "stream_stop" => break,
                        "flush" => {
                            let tr = tracker.clone();
                            if let Ok(Some(audio)) =
                                tokio::task::spawn_blocking(move || tr.lock().unwrap().force_flush())
                                    .await
                            {
                                flushed_audio = Some(audio);
                            }
                        }
                        _ => {}
                    }
                }
            }
            Message::Close(_) => break,
            _ => {}
        }

        let mut ready_turn: Option<(Vec<f32>, Option<String>, Option<f32>)> =
            flushed_audio.map(|a| (a, Some("manual_flush".to_string()), None));

        if let Some(pcm_vec) = pcm_bytes {
            let tr = tracker.clone();
            let Ok(ev) = tokio::task::spawn_blocking(move || tr.lock().unwrap().feed_pcm16(&pcm_vec)).await
            else {
                continue;
            };

            // Phase-1 Speech-Vision Overlap: the instant user starts speaking (`in_speech` onset),
            // warm DesktopStateCache (PipeWire + Incremental Tile OCR + CDP DOM) in background!
            if ev.in_speech && !was_in_speech {
                was_in_speech = true;
                prefetched_this_turn = false;
                let orch_pre = st.orchestrator.clone();
                tokio::spawn(async move {
                    // Only pre-warm without waking portal if idle (respects Wayland indicator privacy!)
                    orch_pre.prefetch_perception(false).await;
                });
            }

            if ev.barge_in {
                st.orchestrator.pause_for_barge_in();
                let mut s = ws_tx.lock().await;
                let _ = s
                    .send(Message::Text(json!({ "type": "barge_in_ack" }).to_string()))
                    .await;
            }
            if ev.speech_discarded {
                was_in_speech = false;
                prefetched_this_turn = false;
                st.orchestrator.resume_from_barge_in();
            }

            // Phase-3 OpenDive Streaming Early Decision:
            // Every 450ms during active speech, run built-in 45ms CPU SenseVoice-Small on the growing buffer:
            // - E0 AbortNow ("停/别发/取消"): 0ms immediate stop_current() (1.5-2.5s faster than waiting for turn_end!)
            // - E1 PrefetchScreen ("打开/点/画/算..."): wake portal & warm Incremental Tile OCR + DOM before user finishes!
            if ev.in_speech
                && ev.complete_audio.is_none()
                && st.sensevoice.is_ready()
                && last_partial_at.elapsed() >= std::time::Duration::from_millis(450)
            {
                let snap_opt = tracker.lock().ok().and_then(|t| t.snapshot_utterance(420));
                if let Some((samples, speech_ms)) = snap_opt {
                    last_partial_at = Instant::now();
                    let sv = st.sensevoice.clone();
                    let lang = st.config.read().await.asr_language.clone();
                    let wav = encode_wav_16k(&samples);
                    if let Ok(Ok(res)) =
                        tokio::task::spawn_blocking(move || sv.transcribe_wav(&wav, &lang)).await
                    {
                        let ptxt = res.text.trim().to_string();
                        if !ptxt.is_empty() {
                            let early = classify_partial_speech(&ptxt, st.orchestrator.is_busy());
                            {
                                let mut s = ws_tx.lock().await;
                                let _ = s
                                    .send(Message::Text(
                                        json!({
                                            "type": "partial_transcript",
                                            "text": ptxt,
                                            "speech_ms": speech_ms,
                                            "latency_ms": res.latency_ms,
                                            "early_decision": early,
                                        })
                                        .to_string(),
                                    ))
                                    .await;
                            }
                            match early {
                                EarlyAction::AbortNow { .. } => {
                                    early_sess.next_generation();
                                    st.orchestrator.stop_current();
                                    if let Ok(mut tr) = tracker.lock() {
                                        tr.reset();
                                    }
                                    was_in_speech = false;
                                    prefetched_this_turn = false;
                                }
                                EarlyAction::PrefetchScreen { .. } if !prefetched_this_turn => {
                                    prefetched_this_turn = true;
                                    let orch_pre = st.orchestrator.clone();
                                    tokio::spawn(async move {
                                        orch_pre.prefetch_perception(true).await;
                                    });
                                }
                                _ => {}
                            }
                        }
                    }
                }
            }

            if let Some(audio) = ev.complete_audio {
                ready_turn = Some((audio, ev.complete_reason, ev.turn_prob));
            }
        }

        if let Some((audio, complete_reason, turn_prob)) = ready_turn {
            was_in_speech = false;
            prefetched_this_turn = false;
            let gen_id = early_sess.next_generation();
            let wav = encode_wav_16k(&audio);
            let cfg = st.config.read().await.clone();
            {
                let mut s = ws_tx.lock().await;
                let _ = s
                    .send(Message::Text(
                        json!({
                            "type": "turn_end",
                            "generation_id": gen_id,
                            "reason": complete_reason,
                            "turn_prob": turn_prob,
                        })
                        .to_string(),
                    ))
                    .await;
            }
            match transcribe_unified(&st, &cfg, wav).await {
                Ok((text, engine, latency_ms)) if !text.is_empty() => {
                    info!(
                        route = "ws_voice_stream",
                        engine = %engine,
                        latency_ms,
                        text = %text.chars().take(120).collect::<String>(),
                        "Voice transcribed"
                    );
                    if early_sess.is_stale(gen_id) {
                        continue;
                    }
                    {
                        let mut s = ws_tx.lock().await;
                        let _ = s
                            .send(Message::Text(
                                json!({
                                    "type": "transcript",
                                    "generation_id": gen_id,
                                    "text": text,
                                    "raw": text,
                                    "engine": engine,
                                    "latency_ms": latency_ms,
                                })
                                .to_string(),
                            ))
                            .await;
                    }
                    if is_barge_in_stop_phrase(&text)
                        && (st.orchestrator.is_busy() || st.desktop.status().active)
                    {
                        st.orchestrator.stop_current();
                    } else {
                        st.orchestrator.resume_from_barge_in();
                        let orch = st.orchestrator.clone();
                        let bm = brain_mode.clone();
                        tokio::spawn(async move {
                            let _ = orch.run_task(text, bm, true).await;
                        });
                    }
                }
                _ => st.orchestrator.resume_from_barge_in(),
            }
        }
    }

    fwd_task.abort();
    st.orchestrator.resume_from_barge_in();
}

async fn route_canvas_page(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &tok) {
        return e.into_response();
    }
    (
        [(header::CONTENT_TYPE, "text/html; charset=utf-8")],
        BUILTIN_CANVAS_HTML,
    )
        .into_response()
}

#[derive(Deserialize)]
struct CanvasSnapshotReq {
    #[serde(default)]
    strokes: usize,
    #[serde(default)]
    points: usize,
    #[serde(default)]
    width: u32,
    #[serde(default)]
    height: u32,
    #[serde(default)]
    data_url: String,
}

async fn route_canvas_snapshot(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    State(st): State<Arc<AppState>>,
    Json(body): Json<CanvasSnapshotReq>,
) -> Response {
    if !addr.ip().is_loopback() {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({ "ok": false, "error": "Canvas snapshot is loopback-only" })),
        )
            .into_response();
    }
    let png_bytes = body
        .data_url
        .split_once(',')
        .and_then(|(_, b64)| B64_STD.decode(b64).ok())
        .unwrap_or_default();
    let mut c = st.canvas.write().await;
    c.strokes = body.strokes;
    c.points = body.points;
    c.width = body.width;
    c.height = body.height;
    if !png_bytes.is_empty() {
        c.png_bytes = png_bytes;
    }
    Json(json!({
        "ok": true,
        "strokes": c.strokes,
        "points": c.points,
        "png_bytes": c.png_bytes.len(),
    }))
    .into_response()
}

async fn route_canvas_status(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &tok) {
        return e.into_response();
    }
    let c = st.canvas.read().await;
    Json(json!({
        "ok": true,
        "strokes": c.strokes,
        "points": c.points,
        "width": c.width,
        "height": c.height,
        "png_saved": !c.png_bytes.is_empty(),
        "png_bytes": c.png_bytes.len(),
    }))
    .into_response()
}

async fn route_canvas_png(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, q.get("token").map(String::as_str), &tok) {
        return e.into_response();
    }
    let bytes = st.canvas.read().await.png_bytes.clone();
    if bytes.is_empty() {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "ok": false, "error": "尚无画板快照" })),
        )
            .into_response();
    }
    ([(header::CONTENT_TYPE, "image/png")], bytes).into_response()
}

async fn route_canvas_reset(
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    State(st): State<Arc<AppState>>,
) -> Response {
    let tok = st.config.read().await.access_token.clone();
    if let Err(e) = check_auth(&addr, &headers, None, &tok) {
        return e.into_response();
    }
    *st.canvas.write().await = CanvasState::default();
    Json(json!({ "ok": true })).into_response()
}

fn build_router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/", get(route_root))
        .route("/canvas", get(route_canvas_page))
        .route("/api/canvas/snapshot", post(route_canvas_snapshot))
        .route("/api/canvas/status", get(route_canvas_status))
        .route("/api/canvas/png", get(route_canvas_png))
        .route("/api/canvas/reset", post(route_canvas_reset))
        .route("/api/auth/check", get(route_auth_check))
        .route("/api/status", get(route_status))
        .route("/api/v2/status", get(route_v2_status))
        .route("/api/portal/start", post(route_portal_start))
        .route("/api/portal/stop", post(route_portal_stop))
        .route("/api/chrome/start", post(route_chrome_start))
        .route("/api/screenshot", get(route_screenshot))
        .route("/api/clipboard", get(route_get_clipboard).post(route_set_clipboard))
        .route("/api/ops/telemetry", get(route_ops_telemetry))
        .route("/api/ops/action", post(route_ops_action))
        .route("/api/providers/presets", get(route_presets))
        .route("/api/settings", post(route_update_settings))
        .route("/api/settings/test", post(route_test_settings))
        .route("/api/tools", get(route_tools))
        .route("/api/mcp/rpc", post(route_mcp_rpc))
        .route("/api/ptc/exec", post(route_ptc_exec))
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
                .unwrap_or_else(|_| "sordesk_hub=info,sordesk_agent=info,sordesk_vision=info,sordesk_platform=info".into()),
        )
        .init();

    let started_at = Instant::now();
    let root_dir = resolve_root_dir();
    let cfg = AppConfig::load(root_dir.clone())?;
    let bind_addr: SocketAddr = format!("{}:{}", cfg.host, cfg.port).parse()?;
    let ws_roots = cfg.workspace_roots.clone();
    let data_dir = cfg.data_dir.clone();

    let _ = init_ort_dynamic(&root_dir);
    let display_ops = create_display_ops();
    let app_launcher = create_app_launcher();
    let desktop = create_desktop_controller(data_dir.clone());
    let workspace = Arc::new(RwLock::new(WorkspaceIndex::build(&ws_roots)));
    let ocr = Arc::new(PpOcrV6Engine::load(&root_dir));
    let sensevoice = Arc::new(SenseVoiceEngine::load(&root_dir));
    let playbooks = Arc::new(PlaybookRegistry::load(&root_dir));
    let tools = Arc::new(RwLock::new(ToolRegistry::with_builtins()));
    let config = Arc::new(RwLock::new(cfg));

    let tool_ctx = Arc::new(ToolContext {
        config: config.clone(),
        display_ops: display_ops.clone(),
        app_launcher: app_launcher.clone(),
        desktop: desktop.clone(),
        ocr: ocr.clone(),
        workspace: workspace.clone(),
        latest_ui_elements: RwLock::new(Vec::new()),
        latest_ocr_items: RwLock::new(Vec::new()),
        latest_som_marks: RwLock::new(Vec::new()),
        ptc_token: RwLock::new(String::new()),
        ptc_step_counter: std::sync::atomic::AtomicUsize::new(0),
    });
    let mcp = Arc::new(McpBridge::new(&root_dir, tools.clone()));
    let orchestrator = Arc::new(AgentOrchestrator::new(tools.clone(), playbooks, tool_ctx));

    // On Windows capture is silent & lightweight; on Linux Wayland keep Portal released at boot
    // (on-demand silent activation via restore_token!) and auto-release after 20s idle so GNOME's
    // orange mouse/screen takeover indicator ALWAYS exits cleanly once AI finishes!
    if cfg!(windows) {
        let desk = desktop.clone();
        tokio::spawn(async move {
            let _ = desk.start(false).await;
        });
    } else {
        let desk_reaper = desktop.clone();
        let orch_reaper = orchestrator.clone();
        tokio::spawn(async move {
            let mut interval = tokio::time::interval(std::time::Duration::from_secs(5));
            loop {
                interval.tick().await;
                if !orch_reaper.is_busy()
                    && desk_reaper.status().active
                    && desk_reaper.idle_secs() >= 20
                {
                    info!("Auto-releasing idle Wayland desktop takeover after 20s inactivity");
                    let _ = desk_reaper.stop().await;
                }
            }
        });
    }

    let tools_count = tools.read().await.len();
    let sv_ready = sensevoice.is_ready();

    let state = Arc::new(AppState {
        started_at,
        root_dir: root_dir.clone(),
        config,
        display_ops,
        app_launcher,
        desktop,
        workspace,
        ocr,
        sensevoice,
        tools,
        mcp,
        orchestrator,
        canvas: Arc::new(RwLock::new(CanvasState::default())),
    });

    let app = build_router(state);
    let listener = tokio::net::TcpListener::bind(bind_addr).await?;
    info!(
        addr = %bind_addr,
        root = %root_dir.display(),
        tools = tools_count,
        sensevoice_ready = sv_ready,
        boot_ms = started_at.elapsed().as_millis(),
        "SorDesk AI 100% Rust Native Hub online"
    );

    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .await?;
    Ok(())
}
