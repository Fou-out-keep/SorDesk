use anyhow::{anyhow, Result};
use async_trait::async_trait;
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use futures_util::StreamExt;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};
use tracing::info;

/// Detect whether a URL targets loopback or RFC1918 LAN so we bypass system HTTP proxies!
pub fn is_local_or_lan_url(url: &str) -> bool {
    let lower = url.trim().to_lowercase();
    let without_scheme = lower
        .strip_prefix("http://")
        .or_else(|| lower.strip_prefix("https://"))
        .unwrap_or(&lower);
    let host = without_scheme.split(&['/', ':'][..]).next().unwrap_or("");
    matches!(host, "127.0.0.1" | "localhost" | "0.0.0.0" | "::1" | "[::1]")
        || host.starts_with("192.168.")
        || host.starts_with("10.")
        || host.starts_with("172.16.")
        || host.starts_with("172.17.")
        || host.starts_with("172.18.")
        || host.starts_with("172.19.")
        || host.starts_with("172.2")
        || host.starts_with("172.30.")
        || host.starts_with("172.31.")
}

fn endpoint_key(url: &str) -> String {
    let low = url.trim().to_lowercase();
    let no_scheme = low
        .strip_prefix("http://")
        .or_else(|| low.strip_prefix("https://"))
        .unwrap_or(&low);
    no_scheme.split('/').next().unwrap_or("").to_string()
}

fn scoped_endpoint_key(url: &str, scope: &str, model: &str) -> String {
    let host = endpoint_key(url);
    if host.is_empty() {
        return String::new();
    }
    let sc = scope.trim().to_lowercase();
    let mdl = model.trim().to_lowercase();
    format!("{host}::{sc}::{mdl}")
}

/// Fast per-service/model health circuit-breaker for offline local endpoints.
/// Keyed by `(host:port, service_scope, model)` so on unified multi-model gateways (KllmQ / OneAPI /
/// LiteLLM) an offline ASR or GUI sub-model NEVER trips or evicts a healthy primary LLM brain!
fn down_cache() -> &'static Mutex<HashMap<String, Instant>> {
    static CACHE: OnceLock<Mutex<HashMap<String, Instant>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

pub fn is_service_tripped(base_url: &str, scope: &str, model: &str) -> bool {
    let key = scoped_endpoint_key(base_url, scope, model);
    if key.is_empty() {
        return false;
    }
    if let Ok(mut map) = down_cache().lock() {
        if let Some(&until) = map.get(&key) {
            if Instant::now() < until {
                return true;
            }
            map.remove(&key);
        }
    }
    false
}

pub fn mark_service_down(base_url: &str, scope: &str, model: &str, cooldown_secs: u64) {
    let key = scoped_endpoint_key(base_url, scope, model);
    if key.is_empty() {
        return;
    }
    if let Ok(mut map) = down_cache().lock() {
        map.insert(key, Instant::now() + Duration::from_secs(cooldown_secs));
    }
}

pub fn mark_service_up(base_url: &str, scope: &str, model: &str) {
    let key = scoped_endpoint_key(base_url, scope, model);
    if key.is_empty() {
        return;
    }
    if let Ok(mut map) = down_cache().lock() {
        map.remove(&key);
    }
}

pub fn is_endpoint_tripped(base_url: &str) -> bool {
    is_service_tripped(base_url, "gateway", "")
}

pub fn mark_endpoint_down(base_url: &str, cooldown_secs: u64) {
    mark_service_down(base_url, "gateway", "", cooldown_secs)
}

pub fn mark_endpoint_up(base_url: &str) {
    mark_service_up(base_url, "gateway", "")
}

/// Detect desktop HTTP/HTTPS proxy from env OR Linux GNOME gsettings (critical when running under systemd!).
fn detect_system_proxy() -> Option<String> {
    for var in ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"] {
        if let Ok(val) = std::env::var(var) {
            let clean = val.trim();
            if !clean.is_empty() {
                if let Some(rest) = clean.strip_prefix("socks://") {
                    return Some(format!("socks5://{rest}"));
                }
                return Some(clean.to_string());
            }
        }
    }
    #[cfg(unix)]
    {
        if let Ok(out) = std::process::Command::new("gsettings")
            .args(["get", "org.gnome.system.proxy", "mode"])
            .output()
        {
            let mode = String::from_utf8_lossy(&out.stdout);
            if mode.contains("manual") {
                let host = std::process::Command::new("gsettings")
                    .args(["get", "org.gnome.system.proxy.http", "host"])
                    .output()
                    .ok()
                    .map(|o| {
                        String::from_utf8_lossy(&o.stdout)
                            .trim()
                            .trim_matches('\'')
                            .to_string()
                    })
                    .unwrap_or_default();
                let port = std::process::Command::new("gsettings")
                    .args(["get", "org.gnome.system.proxy.http", "port"])
                    .output()
                    .ok()
                    .and_then(|o| String::from_utf8_lossy(&o.stdout).trim().parse::<u16>().ok())
                    .unwrap_or(0);
                if !host.is_empty() && port > 0 {
                    let proxy_url = format!("http://{host}:{port}");
                    info!(proxy = %proxy_url, "Auto-detected GNOME desktop proxy for cloud APIs");
                    return Some(proxy_url);
                }
            }
        }
    }
    None
}

/// Shared pooled HTTP clients (keep-alive + TLS session reuse -> saves 300-600ms per cloud turn!).
pub fn shared_http_client(base_url: &str) -> Result<Client> {
    if is_local_or_lan_url(base_url) {
        static LOCAL: OnceLock<Client> = OnceLock::new();
        let c = LOCAL.get_or_init(|| {
            Client::builder()
                .no_proxy()
                .connect_timeout(Duration::from_millis(800))
                .pool_max_idle_per_host(6)
                .tcp_nodelay(true)
                .build()
                .expect("local reqwest client")
        });
        return Ok(c.clone());
    }

    static CLOUD: OnceLock<Client> = OnceLock::new();
    let c = CLOUD.get_or_init(|| {
        let mut b = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            .pool_max_idle_per_host(6)
            .tcp_nodelay(true)
            .user_agent("SorDesk/2.9");
        if let Some(proxy_str) = detect_system_proxy() {
            if let Ok(proxy) = reqwest::Proxy::all(&proxy_str) {
                b = b.proxy(proxy);
            }
        }
        b.build().expect("cloud reqwest client")
    });
    Ok(c.clone())
}

pub fn build_http_client(base_url: &str, timeout_secs: u64) -> Result<Client> {
    let _ = timeout_secs;
    shared_http_client(base_url)
}

/// Extract live incremental `"thought"` preview text from a streaming partial JSON buffer
/// before the closing quote arrives, powering real-time mobile AI thinking HUD.
pub fn extract_streaming_thought(buf: &str) -> Option<String> {
    let key = "\"thought\"";
    let start = buf.find(key)?;
    let rest = &buf[start + key.len()..];
    let colon = rest.find(':')?;
    let after_colon = rest[colon + 1..].trim_start();
    let content = after_colon.strip_prefix('"')?;

    let mut out = String::new();
    let mut chars = content.chars();
    while let Some(c) = chars.next() {
        match c {
            '\\' => match chars.next() {
                Some('n') => out.push(' '),
                Some('t') => out.push(' '),
                Some('"') => out.push('"'),
                Some('\\') => out.push('\\'),
                Some(other) => out.push(other),
                None => break,
            },
            '"' => break,
            other => out.push(other),
        }
    }
    let clean = out.trim().to_string();
    if clean.chars().count() >= 3 {
        Some(clean)
    } else {
        None
    }
}

/// Extract the first JSON object from an LLM response (handling markdown fences or `<think>` tags).
pub fn extract_json_object(raw: &str) -> Option<Value> {
    let cleaned = if let Some(idx) = raw.rfind("</think>") {
        &raw[idx + 8..]
    } else {
        raw
    };
    if let Ok(v) = serde_json::from_str::<Value>(cleaned.trim()) {
        if v.is_object() {
            return Some(v);
        }
    }
    let start = cleaned.find('{')?;
    let end = cleaned.rfind('}')?;
    if end > start {
        if let Ok(v) = serde_json::from_str::<Value>(&cleaned[start..=end]) {
            if v.is_object() {
                return Some(v);
            }
        }
    }
    None
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BrainResponse {
    pub raw_content: String,
    pub reasoning: String,
    pub parsed: Option<Value>,
    pub finish_reason: String,
    pub elapsed_ms: u64,
}

#[derive(Debug, Clone, Copy)]
pub struct ChatOptions {
    pub max_tokens: u32,
    /// `Some(0)` -> explicitly disable thinking (`enable_thinking: false`);
    /// `Some(n)` (`n > 0`) -> short bounded thinking (`max_thinking_tokens: n`);
    /// `None` -> let provider default apply.
    pub thinking_budget: Option<u32>,
}

impl Default for ChatOptions {
    fn default() -> Self {
        Self {
            max_tokens: 2048,
            thinking_budget: Some(128),
        }
    }
}

#[async_trait]
pub trait LlmProvider: Send + Sync {
    async fn chat_stream(
        &self,
        messages: Vec<Value>,
        opts: ChatOptions,
        on_thought: Box<dyn Fn(String) + Send + Sync>,
    ) -> Result<BrainResponse>;
}

/// OpenAI-compatible Vision-Language Brain supporting live SSE streaming,
/// controlled short-thinking (`max_thinking_tokens: 128`), pooled TLS keep-alive, and auto-proxy.
#[derive(Debug, Clone)]
pub struct OpenAiCompatibleBrain {
    pub base_url: String,
    pub api_key: String,
    pub model: String,
}

impl OpenAiCompatibleBrain {
    pub fn new(base_url: String, api_key: String, model: String) -> Self {
        Self {
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key,
            model,
        }
    }
}

#[async_trait]
impl LlmProvider for OpenAiCompatibleBrain {
    async fn chat_stream(
        &self,
        messages: Vec<Value>,
        opts: ChatOptions,
        on_thought: Box<dyn Fn(String) + Send + Sync>,
    ) -> Result<BrainResponse> {
        if self.base_url.is_empty() || self.model.is_empty() {
            return Err(anyhow!("LLM base_url or model is not configured"));
        }
        let client = shared_http_client(&self.base_url)?;
        let url = format!("{}/chat/completions", self.base_url);

        let mut payload = json!({
            "model": self.model,
            "messages": messages,
            "temperature": 0.15,
            "max_tokens": opts.max_tokens.clamp(256, 8192),
            "stream": true,
        });
        if is_local_or_lan_url(&self.base_url) {
            // Phase-1 Native KV-Cache Prefix Reuse on llama.cpp / KllmQ (zero engine patch!
            // Intentionally omits `id_slot` so llama-server's LCP scheduler auto-picks the best slot
            // without evicting concurrent chat/IDE clients!)
            payload["cache_prompt"] = json!(true);
            match opts.thinking_budget {
                Some(0) => {
                    payload["enable_thinking"] = json!(false);
                    payload["chat_template_kwargs"] = json!({"enable_thinking": false});
                }
                Some(budget) => {
                    payload["enable_thinking"] = json!(true);
                    payload["max_thinking_tokens"] = json!(budget);
                    payload["chat_template_kwargs"] = json!({"enable_thinking": true});
                }
                None => {}
            }
        }

        let mut req = client
            .post(&url)
            .timeout(Duration::from_secs(75))
            .json(&payload);
        if !self.api_key.is_empty() {
            req = req.bearer_auth(&self.api_key);
        }

        let t0 = Instant::now();
        let resp = match req.send().await {
            Ok(r) => r,
            Err(e) => {
                if is_local_or_lan_url(&self.base_url) {
                    mark_service_down(&self.base_url, "llm", &self.model, 20);
                }
                return Err(e.into());
            }
        };
        let status = resp.status();
        if !status.is_success() {
            let code = status.as_u16();
            if is_local_or_lan_url(&self.base_url) && matches!(code, 502 | 503 | 504) {
                mark_service_down(&self.base_url, "llm", &self.model, 20);
            }
            let body = resp.text().await.unwrap_or_default();
            return Err(anyhow!(
                "LLM HTTP {}: {}",
                code,
                &body[..body.len().min(240)]
            ));
        }
        mark_service_up(&self.base_url, "llm", &self.model);

        let mut content = String::new();
        let mut reasoning = String::new();
        let mut finish_reason = String::new();
        let mut last_thought = String::new();
        // Buffer raw bytes and split on `\n` (0x0A) BEFORE UTF-8 decoding so a multi-byte
        // Chinese character split across TCP chunks is NEVER corrupted into U+FFFD!
        let mut raw_buf: Vec<u8> = Vec::with_capacity(4096);
        let mut stream = resp.bytes_stream();

        while let Some(chunk) = stream.next().await {
            let bytes = chunk?;
            raw_buf.extend_from_slice(&bytes);
            while let Some(nl) = raw_buf.iter().position(|&b| b == b'\n') {
                let line_bytes: Vec<u8> = raw_buf.drain(..=nl).collect();
                let line = String::from_utf8_lossy(&line_bytes).trim().to_string();
                let Some(data) = line.strip_prefix("data:") else {
                    continue;
                };
                let data = data.trim();
                if data.is_empty() || data == "[DONE]" {
                    continue;
                }
                if let Ok(val) = serde_json::from_str::<Value>(data) {
                    if let Some(fr) = val["choices"][0]["finish_reason"].as_str() {
                        if !fr.is_empty() {
                            finish_reason = fr.to_string();
                        }
                    }
                    if let Some(delta) = val["choices"][0]["delta"].as_object() {
                        if let Some(r) = delta.get("reasoning_content").and_then(Value::as_str) {
                            reasoning.push_str(r);
                        }
                        if let Some(c) = delta.get("content").and_then(Value::as_str) {
                            content.push_str(c);
                            if let Some(thought) = extract_streaming_thought(&content) {
                                if thought != last_thought
                                    && thought.len() >= last_thought.len() + 3
                                {
                                    last_thought = thought.clone();
                                    on_thought(thought);
                                }
                            }
                        }
                    }
                }
            }
        }

        // Some third-party gateways return non-SSE JSON even when stream=true; parse gracefully!
        if content.is_empty() && !raw_buf.is_empty() {
            let tail = String::from_utf8_lossy(&raw_buf);
            if let Ok(v) = serde_json::from_str::<Value>(tail.trim()) {
                if let Some(c) = v["choices"][0]["message"]["content"].as_str() {
                    content.push_str(c);
                }
                if let Some(fr) = v["choices"][0]["finish_reason"].as_str() {
                    finish_reason = fr.to_string();
                }
            }
        }

        let parsed = extract_json_object(&content).or_else(|| extract_json_object(&reasoning));
        Ok(BrainResponse {
            raw_content: content,
            reasoning,
            parsed,
            finish_reason,
            elapsed_ms: t0.elapsed().as_millis() as u64,
        })
    }
}

/// Probe an OpenAI-compatible gateway (`/models`, with chat fallback for relay gateways that disable `/models`).
pub async fn probe_openai_endpoint(base_url: &str, api_key: &str, model: &str) -> Value {
    let base = base_url.trim().trim_end_matches('/');
    if base.is_empty() {
        return json!({"ok": false, "error": "URL 不能为空"});
    }
    let Ok(client) = shared_http_client(base) else {
        return json!({"ok": false, "error": "HTTP 客户端初始化失败"});
    };
    let t0 = Instant::now();
    let mut req = client.get(format!("{base}/models")).timeout(Duration::from_secs(8));
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    match req.send().await {
        Ok(resp) => {
            let status = resp.status().as_u16();
            let ms = t0.elapsed().as_millis() as u64;
            if status == 200 {
                mark_endpoint_up(base);
                let body: Value = resp.json().await.unwrap_or_default();
                let models: Vec<String> = body["data"]
                    .as_array()
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|m| m["id"].as_str().map(str::to_string))
                            .collect()
                    })
                    .unwrap_or_default();
                let matched = model.is_empty() || models.iter().any(|m| m == model);
                json!({
                    "ok": true,
                    "latency_ms": ms,
                    "models_count": models.len(),
                    "model_matched": matched,
                    "available_models": models.into_iter().take(12).collect::<Vec<_>>(),
                    "message": if matched {
                        format!("连接成功 ({ms} ms)")
                    } else {
                        format!("网关在线 ({ms} ms)，但未在 /models 列表中找到 {model}")
                    }
                })
            } else {
                // Relay gateways sometimes return 404/403 on /models while /chat/completions works!
                let mut creq = client
                    .post(format!("{base}/chat/completions"))
                    .timeout(Duration::from_secs(10))
                    .json(&json!({
                        "model": if model.is_empty() { "gpt-4o-mini" } else { model },
                        "messages": [{"role": "user", "content": "ping"}],
                        "max_tokens": 4,
                        "stream": false
                    }));
                if !api_key.is_empty() {
                    creq = creq.bearer_auth(api_key);
                }
                if let Ok(cresp) = creq.send().await {
                    if cresp.status().is_success() {
                        let cms = t0.elapsed().as_millis() as u64;
                        mark_endpoint_up(base);
                        return json!({
                            "ok": true,
                            "latency_ms": cms,
                            "model_matched": true,
                            "message": format!("对话接口连通 ({cms} ms)")
                        });
                    }
                }
                json!({
                    "ok": false,
                    "status": status,
                    "latency_ms": ms,
                    "error": format!("HTTP {status}")
                })
            }
        }
        Err(e) => {
            if is_local_or_lan_url(base) {
                mark_endpoint_down(base, 30);
            }
            json!({
                "ok": false,
                "error": format!("无法连接: {e}")
            })
        }
    }
}

/// Transcribe 16kHz WAV audio via an external ASR API.
/// Supports both `openai_audio` (`/audio/transcriptions`) and `chat_audio` (`/chat/completions`)
/// with automatic bidirectional protocol fallback AND per-model circuit-breaker isolation so an
/// offline ASR sub-model on a shared gateway (e.g. KllmQ) NEVER trips the primary LLM brain!
pub async fn transcribe_audio_api(
    base_url: &str,
    api_key: &str,
    model: &str,
    protocol: &str,
    language: &str,
    prompt_hint: &str,
    wav_bytes: Vec<u8>,
) -> Result<String> {
    let base = base_url.trim().trim_end_matches('/');
    if base.is_empty() {
        return Err(anyhow!("ASR base_url not configured"));
    }
    let proto = protocol.trim().to_lowercase();
    let eff_model = if model.is_empty() { "whisper-1" } else { model };
    if is_local_or_lan_url(base) && is_service_tripped(base, "asr", eff_model) {
        return Err(anyhow!("Local ASR model '{eff_model}' in 20s offline cooldown"));
    }

    let res = if proto == "chat_audio" {
        match transcribe_via_chat_audio(base, api_key, eff_model, prompt_hint, &wav_bytes).await {
            Ok(txt) => Ok(txt),
            Err(err) => {
                let es = err.to_string();
                // Auto-recover when gateway explicitly requires OpenAI `/audio/transcriptions`!
                if es.contains("HTTP 400")
                    || es.contains("HTTP 404")
                    || es.contains("HTTP 405")
                    || es.contains("audio/transcriptions")
                {
                    transcribe_via_openai_multipart(
                        base,
                        api_key,
                        eff_model,
                        language,
                        prompt_hint,
                        wav_bytes,
                    )
                    .await
                    .map_err(|e2| anyhow!("ASR failed (chat_audio: {err}; multipart_retry: {e2})"))
                } else {
                    Err(err)
                }
            }
        }
    } else {
        match transcribe_via_openai_multipart(
            base,
            api_key,
            eff_model,
            language,
            prompt_hint,
            wav_bytes.clone(),
        )
        .await
        {
            Ok(txt) => Ok(txt),
            Err(err) if proto == "auto" || proto.is_empty() => {
                let es = err.to_string();
                // Only fall back to chat_audio if multipart endpoint itself is unsupported (not 502 upstream down)
                if es.contains("HTTP 404") || es.contains("HTTP 405") || es.contains("HTTP 400") {
                    transcribe_via_chat_audio(base, api_key, eff_model, prompt_hint, &wav_bytes)
                        .await
                        .map_err(|e2| anyhow!("ASR failed (multipart: {err}; chat_audio: {e2})"))
                } else {
                    Err(err)
                }
            }
            Err(err) => Err(err),
        }
    };

    if res.is_err() && is_local_or_lan_url(base) {
        // Isolate cooldown strictly to `("asr", eff_model)` so primary LLM on the same port stays 100% untouched!
        mark_service_down(base, "asr", eff_model, 20);
    } else if res.is_ok() {
        mark_service_up(base, "asr", eff_model);
    }
    res
}

async fn transcribe_via_openai_multipart(
    base: &str,
    api_key: &str,
    model: &str,
    language: &str,
    prompt_hint: &str,
    wav_bytes: Vec<u8>,
) -> Result<String> {
    let client = shared_http_client(base)?;
    let part = reqwest::multipart::Part::bytes(wav_bytes)
        .file_name("speech.wav")
        .mime_str("audio/wav")?;
    let mut form = reqwest::multipart::Form::new()
        .part("file", part)
        .text("model", model.to_string())
        .text("response_format", "json");
    if !language.is_empty() {
        form = form.text("language", language.to_string());
    }
    if !prompt_hint.is_empty() {
        form = form.text("prompt", prompt_hint.to_string());
    }

    let mut req = client
        .post(format!("{base}/audio/transcriptions"))
        .timeout(Duration::from_secs(20))
        .multipart(form);
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    let resp = req.send().await?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!(
            "ASR HTTP {}: {}",
            status.as_u16(),
            &txt[..txt.len().min(200)]
        ));
    }
    let body: Value = resp.json().await?;
    Ok(body["text"].as_str().unwrap_or("").trim().to_string())
}

async fn transcribe_via_chat_audio(
    base: &str,
    api_key: &str,
    model: &str,
    prompt_hint: &str,
    wav_bytes: &[u8],
) -> Result<String> {
    let client = shared_http_client(base)?;
    let b64 = B64_STD.encode(wav_bytes);
    let prompt_text = if prompt_hint.is_empty() {
        "请准确转写这段语音内容，仅输出转写文字本身，不要解释。".to_string()
    } else {
        format!("请准确转写这段语音内容，仅输出转写文字本身。参考词表: {prompt_hint}")
    };
    let payload = json!({
        "model": model,
        "temperature": 0.0,
        "max_tokens": 256,
        "messages": [{
            "role": "user",
            "content": [
                { "type": "input_audio", "input_audio": { "data": b64, "format": "wav" } },
                { "type": "text", "text": prompt_text }
            ]
        }]
    });
    let mut req = client
        .post(format!("{base}/chat/completions"))
        .timeout(Duration::from_secs(20))
        .json(&payload);
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    let resp = req.send().await?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!(
            "Chat-Audio ASR HTTP {}: {}",
            status.as_u16(),
            &txt[..txt.len().min(200)]
        ));
    }
    let body: Value = resp.json().await?;
    let raw = body["choices"][0]["message"]["content"]
        .as_str()
        .unwrap_or("")
        .trim();
    let cleaned = if let Some(idx) = raw.rfind("</think>") {
        raw[idx + 8..].trim()
    } else {
        raw
    };
    Ok(cleaned.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_streaming_thought_and_json_extract() {
        let partial = r#"{"thought": "先看屏幕右下角的播放进度条"#;
        assert_eq!(
            extract_streaming_thought(partial).as_deref(),
            Some("先看屏幕右下角的播放进度条")
        );
        let full = "<think>short reasoning</think>\n```json\n{\"action\":\"done\",\"reply\":\"完成\"}\n```";
        let obj = extract_json_object(full).unwrap();
        assert_eq!(obj["action"], "done");
        assert!(is_local_or_lan_url("http://127.0.0.1:11434/v1"));
        assert!(is_local_or_lan_url("http://192.168.1.20:8000/v1"));
        assert!(!is_local_or_lan_url("https://api.openai.com/v1"));
    }

    #[test]
    fn test_circuit_breaker_isolates_asr_from_primary_llm_on_shared_gateway() {
        let gw = "http://127.0.0.1:8731/v1";
        mark_service_up(gw, "llm", "kllmq-qwen4-35b-a3b");
        mark_service_up(gw, "asr", "Qwen3-ASR-1.7B");

        // Tripping an offline ASR sub-model on the unified gateway MUST NOT trip the healthy LLM brain!
        mark_service_down(gw, "asr", "Qwen3-ASR-1.7B", 20);
        assert!(is_service_tripped(gw, "asr", "Qwen3-ASR-1.7B"));
        assert!(
            !is_service_tripped(gw, "llm", "kllmq-qwen4-35b-a3b"),
            "ASR failure must NEVER trip primary LLM on shared gateway!"
        );

        mark_service_up(gw, "asr", "Qwen3-ASR-1.7B");
        assert!(!is_service_tripped(gw, "asr", "Qwen3-ASR-1.7B"));
    }
}
