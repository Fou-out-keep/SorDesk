use super::{Tool, ToolContext};
use crate::llm::build_http_client;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::time::Duration;
use tokio_tungstenite::tungstenite::Message;

async fn fetch_cdp_pages(cdp_url: &str) -> Result<Vec<Value>> {
    let client = build_http_client(cdp_url, 4)?;
    let tabs: Vec<Value> = client.get(format!("{cdp_url}/json")).send().await?.json().await?;
    Ok(tabs
        .into_iter()
        .filter(|t| t["type"].as_str() == Some("page"))
        .collect())
}

fn pick_tab<'a>(tabs: &'a [Value], query: &str) -> Option<&'a Value> {
    let q = query.trim().to_lowercase();
    if !q.is_empty() {
        if let Some(hit) = tabs.iter().find(|t| {
            t["title"].as_str().unwrap_or("").to_lowercase().contains(&q)
                || t["url"].as_str().unwrap_or("").to_lowercase().contains(&q)
        }) {
            return Some(hit);
        }
    }
    tabs.first()
}

async fn cdp_eval_js(ws_url: &str, expression: &str) -> Result<Value> {
    let (mut ws, _) = tokio::time::timeout(
        Duration::from_secs(4),
        tokio_tungstenite::connect_async(ws_url),
    )
    .await??;
    let cmd = json!({
        "id": 1,
        "method": "Runtime.evaluate",
        "params": {
            "expression": expression,
            "returnByValue": true,
            "awaitPromise": true
        }
    });
    ws.send(Message::Text(cmd.to_string())).await?;
    let mut out = Value::Null;
    let deadline = tokio::time::Instant::now() + Duration::from_secs(4);
    while tokio::time::Instant::now() < deadline {
        match tokio::time::timeout(Duration::from_secs(2), ws.next()).await {
            Ok(Some(Ok(Message::Text(txt)))) => {
                if let Ok(v) = serde_json::from_str::<Value>(&txt) {
                    if v["id"] == 1 {
                        out = v["result"]["result"]["value"].clone();
                        break;
                    }
                }
            }
            _ => break,
        }
    }
    let _ = ws.close(None).await;
    Ok(out)
}

/// Directly seek HTML5 `<video>` inside an active Chrome CDP page (exact to the millisecond!).
pub async fn try_cdp_video_seek(
    cdp_url: &str,
    target_sec: Option<f64>,
    delta_sec: Option<f64>,
) -> Result<Value> {
    let tabs = fetch_cdp_pages(cdp_url).await?;
    let tab = tabs
        .iter()
        .find(|t| {
            let u = t["url"].as_str().unwrap_or("").to_lowercase();
            u.contains("bilibili") || u.contains("youtube") || u.contains("video")
        })
        .or_else(|| tabs.first())
        .ok_or_else(|| anyhow!("No active Chrome CDP page"))?;
    let ws_url = tab["webSocketDebuggerUrl"]
        .as_str()
        .ok_or_else(|| anyhow!("Missing CDP ws url"))?;

    let js = match (target_sec, delta_sec) {
        (Some(t), _) => format!(
            "(() => {{ const v = document.querySelector('video'); if (!v) return {{ok:false}}; v.currentTime = Math.max(0, Math.min(v.duration || 1e9, {t})); return {{ok:true, currentTime: v.currentTime, duration: v.duration}}; }})()"
        ),
        (None, Some(d)) => format!(
            "(() => {{ const v = document.querySelector('video'); if (!v) return {{ok:false}}; v.currentTime = Math.max(0, Math.min(v.duration || 1e9, v.currentTime + ({d}))); return {{ok:true, currentTime: v.currentTime, duration: v.duration}}; }})()"
        ),
        _ => return Err(anyhow!("Missing target_seconds or delta_seconds")),
    };
    let val = cdp_eval_js(ws_url, &js).await?;
    if val["ok"].as_bool() == Some(true) {
        Ok(json!({
            "ok": true,
            "method": "chrome_cdp_html5_video",
            "title": tab["title"],
            "current_seconds": val["currentTime"],
            "duration_seconds": val["duration"]
        }))
    } else {
        Err(anyhow!("No HTML5 <video> element in active tab"))
    }
}

pub struct BrowserListTabsTool;

#[async_trait]
impl Tool for BrowserListTabsTool {
    fn name(&self) -> &str {
        "browser_list_tabs"
    }
    fn description(&self) -> &str {
        "通过 Chrome DevTools Protocol (CDP) 列出宿主机浏览器当前打开的标签页与 URL"
    }
    fn parameters_schema(&self) -> Value {
        json!({ "type": "object", "properties": {}, "additionalProperties": false })
    }
    async fn execute(&self, _args: Value, ctx: &ToolContext) -> Result<Value> {
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let tabs = fetch_cdp_pages(&cdp_url).await?;
        let compact: Vec<Value> = tabs
            .into_iter()
            .map(|t| json!({ "id": t["id"], "title": t["title"], "url": t["url"] }))
            .collect();
        Ok(json!({ "ok": true, "tabs": compact }))
    }
}

pub struct BrowserOpenUrlTool;

#[async_trait]
impl Tool for BrowserOpenUrlTool {
    fn name(&self) -> &str {
        "browser_open_url"
    }
    fn description(&self) -> &str {
        "在谷歌/Chrome 或指定浏览器中直接打开目标网址（优先 CDP，未开调试端口时自动调用系统浏览器新标签打开，无需接管鼠标）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "url": { "type": "string", "description": "要打开的网址，如 https://www.bilibili.com" },
                "browser": { "type": "string", "description": "可选浏览器名，如 chrome / firefox / edge" }
            },
            "required": ["url"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let raw_url = args["url"]
            .as_str()
            .or_else(|| args["target_url"].as_str())
            .unwrap_or("")
            .trim();
        if raw_url.is_empty() {
            return Err(anyhow!("Missing required field: url"));
        }
        let target_url = if raw_url.starts_with("http://") || raw_url.starts_with("https://") {
            raw_url.to_string()
        } else {
            format!("https://{raw_url}")
        };
        let browser = args["browser"].as_str().or_else(|| args["app"].as_str());

        // 1. Try active Chrome CDP if available (fast <20ms)
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        if let Ok(tabs) = fetch_cdp_pages(&cdp_url).await {
            if let Some(ws_url) = tabs.first().and_then(|t| t["webSocketDebuggerUrl"].as_str()) {
                if let Ok((mut ws, _)) = tokio_tungstenite::connect_async(ws_url).await {
                    let cmd = json!({
                        "id": 1,
                        "method": "Page.navigate",
                        "params": { "url": target_url }
                    });
                    if ws.send(Message::Text(cmd.to_string())).await.is_ok() {
                        let _ = tokio::time::timeout(Duration::from_secs(2), ws.next()).await;
                        let _ = ws.close(None).await;
                        return Ok(json!({ "ok": true, "method": "chrome_cdp", "url": target_url }));
                    }
                }
            }
        }

        // 2. Fallback: directly launch native Chrome / system browser with URL (0 mouse takeover!)
        let msg = ctx.app_launcher.open_url(&target_url, browser)?;
        Ok(json!({ "ok": true, "method": "native_browser_launch", "url": target_url, "message": msg }))
    }
}

pub struct BrowserSwitchTabTool;

#[async_trait]
impl Tool for BrowserSwitchTabTool {
    fn name(&self) -> &str {
        "browser_switch_tab"
    }
    fn description(&self) -> &str {
        "按标题或 URL 关键词切换到已打开的 Chrome 标签页"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": { "query": { "type": "string" } },
            "required": ["query"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let query = args["query"].as_str().unwrap_or("");
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let tabs = fetch_cdp_pages(&cdp_url).await?;
        let Some(tab) = pick_tab(&tabs, query) else {
            return Ok(json!({ "ok": false, "error": "未找到匹配标签页" }));
        };
        let id = tab["id"].as_str().unwrap_or("");
        let client = build_http_client(&cdp_url, 4)?;
        let _ = client.get(format!("{cdp_url}/json/activate/{id}")).send().await;
        Ok(json!({ "ok": true, "title": tab["title"], "url": tab["url"] }))
    }
}

pub struct BrowserSnapshotTool;

#[async_trait]
impl Tool for BrowserSnapshotTool {
    fn name(&self) -> &str {
        "browser_snapshot"
    }
    fn description(&self) -> &str {
        "直接通过 Chrome CDP 读取当前网页文本摘要与可点击元素（<20ms，无需截屏）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": { "tab_query": { "type": "string" } }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let q = args["tab_query"].as_str().unwrap_or("");
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let tabs = fetch_cdp_pages(&cdp_url).await?;
        let tab = pick_tab(&tabs, q).ok_or_else(|| anyhow!("No Chrome CDP tab"))?;
        let ws_url = tab["webSocketDebuggerUrl"]
            .as_str()
            .ok_or_else(|| anyhow!("Missing ws url"))?;
        let js = "(() => ({ title: document.title, url: location.href, text: (document.body?.innerText || '').slice(0, 2600) }))()";
        let val = cdp_eval_js(ws_url, js).await?;
        Ok(json!({ "ok": true, "snapshot": val }))
    }
}

pub struct BrowserClickTextTool;

#[async_trait]
impl Tool for BrowserClickTextTool {
    fn name(&self) -> &str {
        "browser_click_text"
    }
    fn description(&self) -> &str {
        "通过 Chrome CDP 直接在 DOM 中按文字精准点击网页按钮或链接"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "tab_query": { "type": "string" }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let target = args["text"].as_str().unwrap_or("").trim();
        let q = args["tab_query"].as_str().unwrap_or("");
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let tabs = fetch_cdp_pages(&cdp_url).await?;
        let tab = pick_tab(&tabs, q).ok_or_else(|| anyhow!("No Chrome CDP tab"))?;
        let ws_url = tab["webSocketDebuggerUrl"]
            .as_str()
            .ok_or_else(|| anyhow!("Missing ws url"))?;
        let escaped = serde_json::to_string(target)?;
        let js = format!(
            "(() => {{ const q = ({escaped}).toLowerCase(); const els = [...document.querySelectorAll('a,button,[role=button],input[type=submit],span,div')]; const hit = els.find(e => (e.innerText || e.value || '').trim().toLowerCase().includes(q) && e.offsetParent !== null); if (!hit) return {{ok:false}}; hit.scrollIntoView({{block:'center'}}); hit.click(); return {{ok:true, clicked:(hit.innerText||hit.value||'').trim().slice(0,60)}}; }})()"
        );
        let val = cdp_eval_js(ws_url, &js).await?;
        Ok(val)
    }
}

pub struct BrowserSendTextTool;

#[async_trait]
impl Tool for BrowserSendTextTool {
    fn name(&self) -> &str {
        "browser_send_text"
    }
    fn description(&self) -> &str {
        "通过 Chrome CDP 向网页输入框填写文本并可选提交回车"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "tab_query": { "type": "string" },
                "press_enter": { "type": "boolean", "default": true }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let text = args["text"].as_str().unwrap_or("");
        let q = args["tab_query"].as_str().unwrap_or("");
        let enter = args["press_enter"].as_bool().unwrap_or(true);
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let tabs = fetch_cdp_pages(&cdp_url).await?;
        let tab = pick_tab(&tabs, q).ok_or_else(|| anyhow!("No Chrome CDP tab"))?;
        let ws_url = tab["webSocketDebuggerUrl"]
            .as_str()
            .ok_or_else(|| anyhow!("Missing ws url"))?;
        let escaped = serde_json::to_string(text)?;
        let js = format!(
            "(() => {{ const el = document.querySelector('textarea, [contenteditable=\"true\"], input[type=\"text\"], input[type=\"search\"]'); if (!el) return {{ok:false}}; el.focus(); if (el.isContentEditable) {{ el.innerText = {escaped}; }} else {{ el.value = {escaped}; el.dispatchEvent(new Event('input', {{bubbles:true}})); }} if ({enter}) {{ el.dispatchEvent(new KeyboardEvent('keydown', {{key:'Enter', code:'Enter', keyCode:13, bubbles:true}})); }} return {{ok:true}}; }})()"
        );
        let val = cdp_eval_js(ws_url, &js).await?;
        Ok(val)
    }
}

pub struct BrowserVideoSeekTool;

#[async_trait]
impl Tool for BrowserVideoSeekTool {
    fn name(&self) -> &str {
        "browser_video_seek"
    }
    fn description(&self) -> &str {
        "通过 Chrome CDP 精确控制网页 HTML5 视频播放进度"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target_seconds": { "type": "number" },
                "delta_seconds": { "type": "number" }
            }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        try_cdp_video_seek(
            &cdp_url,
            args["target_seconds"].as_f64(),
            args["delta_seconds"].as_f64(),
        )
        .await
    }
}
