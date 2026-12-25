use anyhow::{anyhow, Result};
use async_trait::async_trait;
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use futures_util::StreamExt;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

/// Detect whether a URL targets loopback or RFC1918 LAN so we bypass system HTTP proxies!
pub fn is_local_or_lan_url(url: &str) -> bool {
    let lower = url.trim().to_lowercase();
    let without_scheme = lower
        .strip_prefix("http://")
        .or_else(|| lower.strip_prefix("https://"))
        .unwrap_or(&lower);
    let host = without_scheme
        .split(&['/', ':'][..])
        .next()
        .unwrap_or("");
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

pub fn build_http_client(base_url: &str, timeout_secs: u64) -> Result<Client> {
    let mut builder = Client::builder().timeout(Duration::from_secs(timeout_secs));
    if is_local_or_lan_url(base_url) {
        builder = builder.no_proxy();
    }
    Ok(builder.build()?)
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
    pub elapsed_ms: u64,
}

#[async_trait]
pub trait LlmProvider: Send + Sync {
    async fn chat_stream(
        &self,
        messages: Vec<Value>,
        short_thinking: bool,
        on_thought: Box<dyn Fn(String) + Send + Sync>,
    ) -> Result<BrainResponse>;
}

/// OpenAI-compatible Vision-Language Brain supporting live SSE streaming,
/// controlled short-thinking (`max_thinking_tokens: 128`), and local/LAN proxy bypass.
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
        short_thinking: bool,
        on_thought: Box<dyn Fn(String) + Send + Sync>,
    ) -> Result<BrainResponse> {
        if self.base_url.is_empty() || self.model.is_empty() {
            return Err(anyhow!("LLM base_url or model is not configured"));
        }
        let client = build_http_client(&self.base_url, 90)?;
        let url = format!("{}/chat/completions", self.base_url);

        let mut payload = json!({
            "model": self.model,
            "messages": messages,
            "temperature": 0.15,
            "max_tokens": 768,
            "stream": true,
        });
        if short_thinking && is_local_or_lan_url(&self.base_url) {
            payload["enable_thinking"] = json!(true);
            payload["max_thinking_tokens"] = json!(128);
            payload["chat_template_kwargs"] = json!({"enable_thinking": true});
        }

        let mut req = client.post(&url).json(&payload);
        if !self.api_key.is_empty() {
            req = req.bearer_auth(&self.api_key);
        }

        let t0 = Instant::now();
        let resp = req.send().await?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(anyhow!("LLM HTTP {}: {}", status.as_u16(), &body[..body.len().min(240)]));
        }

        let mut content = String::new();
        let mut reasoning = String::new();
        let mut last_thought = String::new();
        let mut sse_buf = String::new();
        let mut stream = resp.bytes_stream();

        while let Some(chunk) = stream.next().await {
            let bytes = chunk?;
            sse_buf.push_str(&String::from_utf8_lossy(&bytes));
            while let Some(nl) = sse_buf.find('\n') {
                let line = sse_buf[..nl].trim().to_string();
                sse_buf.drain(..=nl);
                let Some(data) = line.strip_prefix("data:") else {
                    continue;
                };
                let data = data.trim();
                if data.is_empty() || data == "[DONE]" {
                    continue;
                }
                if let Ok(val) = serde_json::from_str::<Value>(data) {
                    if let Some(delta) = val["choices"][0]["delta"].as_object() {
                        if let Some(r) = delta.get("reasoning_content").and_then(Value::as_str) {
                            reasoning.push_str(r);
                        }
                        if let Some(c) = delta.get("content").and_then(Value::as_str) {
                            content.push_str(c);
                            if let Some(thought) = extract_streaming_thought(&content) {
                                if thought != last_thought && thought.len() >= last_thought.len() + 3 {
                                    last_thought = thought.clone();
                                    on_thought(thought);
                                }
                            }
                        }
                    }
                }
            }
        }

        let parsed = extract_json_object(&content).or_else(|| extract_json_object(&reasoning));
        Ok(BrainResponse {
            raw_content: content,
            reasoning,
            parsed,
            elapsed_ms: t0.elapsed().as_millis() as u64,
        })
    }
}

/// Probe an OpenAI-compatible gateway (`/models`) for connectivity & model verification.
pub async fn probe_openai_endpoint(base_url: &str, api_key: &str, model: &str) -> Value {
    let base = base_url.trim().trim_end_matches('/');
    if base.is_empty() {
        return json!({"ok": false, "error": "URL 不能为空"});
    }
    let Ok(client) = build_http_client(base, 8) else {
        return json!({"ok": false, "error": "HTTP 客户端初始化失败"});
    };
    let t0 = Instant::now();
    let mut req = client.get(format!("{base}/models"));
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    match req.send().await {
        Ok(resp) => {
            let status = resp.status().as_u16();
            let ms = t0.elapsed().as_millis() as u64;
            if status == 200 {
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
                json!({
                    "ok": false,
                    "status": status,
                    "latency_ms": ms,
                    "error": format!("HTTP {status}")
                })
            }
        }
        Err(e) => json!({
            "ok": false,
            "error": format!("无法连接: {e}")
        }),
    }
}

/// Transcribe 16kHz WAV audio via an external ASR API.
/// Supports both `openai_audio` (`/audio/transcriptions` multipart) and
/// `chat_audio` (`/chat/completions` with base64 `input_audio` for Qwen3-ASR / KllmQ / Omni),
/// with automatic protocol fallback in `auto` mode.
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

    if proto == "chat_audio" {
        return transcribe_via_chat_audio(base, api_key, eff_model, prompt_hint, &wav_bytes).await;
    }

    match transcribe_via_openai_multipart(base, api_key, eff_model, language, prompt_hint, wav_bytes.clone()).await {
        Ok(txt) => Ok(txt),
        Err(err) if proto == "auto" || proto.is_empty() => {
            transcribe_via_chat_audio(base, api_key, eff_model, prompt_hint, &wav_bytes)
                .await
                .map_err(|e2| anyhow!("ASR failed (multipart: {err}; chat_audio: {e2})"))
        }
        Err(err) => Err(err),
    }
}

async fn transcribe_via_openai_multipart(
    base: &str,
    api_key: &str,
    model: &str,
    language: &str,
    prompt_hint: &str,
    wav_bytes: Vec<u8>,
) -> Result<String> {
    let client = build_http_client(base, 30)?;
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

    let mut req = client.post(format!("{base}/audio/transcriptions")).multipart(form);
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    let resp = req.send().await?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!("ASR HTTP {}: {}", status.as_u16(), &txt[..txt.len().min(200)]));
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
    let client = build_http_client(base, 30)?;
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
    let mut req = client.post(format!("{base}/chat/completions")).json(&payload);
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    let resp = req.send().await?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!("Chat-Audio ASR HTTP {}: {}", status.as_u16(), &txt[..txt.len().min(200)]));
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
}
