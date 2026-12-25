use super::{Tool, ToolContext};
use crate::llm::build_http_client;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use sordesk_protocol::UiElement;
use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;
use std::time::Duration;
use tokio::net::TcpStream;
use tokio::sync::Mutex;
use tokio_tungstenite::{tungstenite::Message, MaybeTlsStream, WebSocketStream};

type WsConn = WebSocketStream<MaybeTlsStream<TcpStream>>;

/// Persistent Chrome DevTools Protocol (CDP) WebSocket session pool (inspired by `browser-use`):
/// reuses live WS connections per tab instead of tearing down & re-handshaking on every tool call!
struct CdpPool {
    conns: HashMap<String, WsConn>,
    last_dom_keys: HashMap<String, HashSet<String>>,
}

fn cdp_pool() -> &'static Mutex<CdpPool> {
    static POOL: OnceLock<Mutex<CdpPool>> = OnceLock::new();
    POOL.get_or_init(|| {
        Mutex::new(CdpPool {
            conns: HashMap::new(),
            last_dom_keys: HashMap::new(),
        })
    })
}

static CDP_MSG_ID: AtomicU64 = AtomicU64::new(1);

async fn fetch_cdp_pages(cdp_url: &str) -> Result<Vec<Value>> {
    let client = build_http_client(cdp_url, 2)?;
    let tabs: Vec<Value> = tokio::time::timeout(
        Duration::from_millis(900),
        client.get(format!("{cdp_url}/json")).send(),
    )
    .await??
    .json()
    .await?;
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

async fn send_cdp_command(ws_url: &str, method: &str, params: Value) -> Result<Value> {
    let mut pool = cdp_pool().lock().await;
    for attempt in 0..2 {
        if !pool.conns.contains_key(ws_url) {
            let (ws, _) = tokio::time::timeout(
                Duration::from_secs(3),
                tokio_tungstenite::connect_async(ws_url),
            )
            .await??;
            pool.conns.insert(ws_url.to_string(), ws);
        }
        let id = CDP_MSG_ID.fetch_add(1, Ordering::Relaxed);
        let cmd = json!({ "id": id, "method": method, "params": params });
        let ws = pool.conns.get_mut(ws_url).unwrap();
        if ws.send(Message::Text(cmd.to_string())).await.is_err() {
            pool.conns.remove(ws_url);
            if attempt == 0 {
                continue;
            }
            return Err(anyhow!("CDP WebSocket send failed"));
        }

        let deadline = tokio::time::Instant::now() + Duration::from_secs(4);
        while tokio::time::Instant::now() < deadline {
            match tokio::time::timeout(Duration::from_secs(2), ws.next()).await {
                Ok(Some(Ok(Message::Text(txt)))) => {
                    if let Ok(v) = serde_json::from_str::<Value>(&txt) {
                        if v["id"].as_u64() == Some(id) {
                            return Ok(v["result"].clone());
                        }
                    }
                }
                Ok(Some(Ok(Message::Ping(_)))) | Ok(Some(Ok(Message::Pong(_)))) => continue,
                _ => {
                    pool.conns.remove(ws_url);
                    break;
                }
            }
        }
        if attempt == 0 {
            continue;
        }
    }
    Err(anyhow!("CDP command {method} timed out"))
}

async fn cdp_eval_js(ws_url: &str, expression: &str) -> Result<Value> {
    let res = send_cdp_command(
        ws_url,
        "Runtime.evaluate",
        json!({
            "expression": expression,
            "returnByValue": true,
            "awaitPromise": true
        }),
    )
    .await?;
    Ok(res["result"]["value"].clone())
}

/// Compact `buildDomTree.js` inspired by `browser-use` (stringifies inside V8 to eliminate IPC overhead!):
/// extracts up to 65 visible, viewport-bounded interactive DOM elements with normalized `[0..1]` coords
/// and tags them with `data-sordesk-id` for instant zero-drift click/type execution!
const BUILD_DOM_TREE_JS: &str = r#"(() => {
  const vw = window.innerWidth || 1, vh = window.innerHeight || 1;
  const sel = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="textbox"],[contenteditable="true"]';
  const nodes = document.querySelectorAll(sel);
  const out = [];
  let idx = 0;
  for (const el of nodes) {
    if (out.length >= 65) break;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) < 0.05) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 6 || r.height < 6) continue;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;
    const raw = (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
    if (!raw && el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') continue;
    el.setAttribute('data-sordesk-id', String(idx));
    out.push({
      id: idx,
      role: (el.getAttribute('role') || el.tagName.toLowerCase()),
      name: raw.slice(0, 48),
      nx: Math.max(0, Math.min(1, (r.left + r.width * 0.5) / vw)),
      ny: Math.max(0, Math.min(1, (r.top + r.height * 0.5) / vh)),
      bw: Math.max(0, Math.min(1, r.width / vw)),
      bh: Math.max(0, Math.min(1, r.height / vh))
    });
    idx++;
  }
  return JSON.stringify({ title: document.title, url: location.href, elements: out });
})()"#;

/// Tier-0 Browser DOM perception: fetches numbered interactive elements from active Chrome CDP tab
/// and annotates newly-appeared elements with `is_new = true` (`browser-use` DOM diffing!).
pub async fn fetch_cdp_dom_elements(cdp_url: &str, tab_query: &str) -> Result<(String, String, Vec<UiElement>)> {
    let tabs = fetch_cdp_pages(cdp_url).await?;
    let tab = pick_tab(&tabs, tab_query).ok_or_else(|| anyhow!("No active CDP tab"))?;
    let ws_url = tab["webSocketDebuggerUrl"]
        .as_str()
        .ok_or_else(|| anyhow!("Missing CDP ws url"))?;

    let raw_str = cdp_eval_js(ws_url, BUILD_DOM_TREE_JS)
        .await?
        .as_str()
        .unwrap_or("")
        .to_string();
    let parsed: Value = serde_json::from_str(&raw_str)?;
    let title = parsed["title"].as_str().unwrap_or("").to_string();
    let url = parsed["url"].as_str().unwrap_or("").to_string();

    let mut cur_keys = HashSet::new();
    let mut elements = Vec::new();
    let prev_keys = {
        let pool = cdp_pool().lock().await;
        pool.last_dom_keys.get(ws_url).cloned().unwrap_or_default()
    };

    if let Some(arr) = parsed["elements"].as_array() {
        for item in arr {
            let id = item["id"].as_u64().unwrap_or(0) as usize;
            let role = item["role"].as_str().unwrap_or("el").to_string();
            let name = item["name"].as_str().unwrap_or("").to_string();
            let key = format!("{role}:{name}");
            let is_new = !prev_keys.is_empty() && !prev_keys.contains(&key);
            cur_keys.insert(key);
            elements.push(UiElement {
                id,
                role,
                name,
                nx: item["nx"].as_f64().unwrap_or(0.5),
                ny: item["ny"].as_f64().unwrap_or(0.5),
                bw: item["bw"].as_f64().unwrap_or(0.05),
                bh: item["bh"].as_f64().unwrap_or(0.03),
                source: "cdp_dom".to_string(),
                is_new,
            });
        }
    }

    {
        let mut pool = cdp_pool().lock().await;
        pool.last_dom_keys.insert(ws_url.to_string(), cur_keys);
    }

    Ok((title, url, elements))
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

/// Unified ACI Primitive #11 (`browser_dom`, inspired by `browser-use`):
/// Persistent CDP WebSocket pool + `buildDomTree.js` numbered interactive elements + `[NEW]` DOM diffing!
pub struct BrowserDomTool;

#[async_trait]
impl Tool for BrowserDomTool {
    fn name(&self) -> &str {
        "browser_dom"
    }
    fn description(&self) -> &str {
        "通过持久 Chrome CDP 操控网页 DOM：action 支持 snapshot(提取编号元素与[NEW]变化)/click(按id或文字点击)/type(按id填表并可选回车)/list_tabs/switch_tab"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": { "type": "string", "description": "snapshot / click / type / list_tabs / switch_tab" },
                "id": { "type": "integer", "description": "DOM 元素编号 [id]" },
                "text": { "type": "string", "description": "按文字点击或 type 时要填入的文本" },
                "enter": { "type": "boolean", "default": false },
                "tab_query": { "type": "string", "description": "可选标签页标题/URL 匹配关键词" }
            },
            "required": ["action"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let act = args["action"].as_str().unwrap_or("snapshot").trim().to_lowercase();
        let tab_q = args["tab_query"].as_str().unwrap_or("");
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();

        match act.as_str() {
            "list_tabs" => {
                let tabs = fetch_cdp_pages(&cdp_url).await?;
                let list: Vec<Value> = tabs
                    .iter()
                    .enumerate()
                    .map(|(i, t)| json!({"index": i, "title": t["title"], "url": t["url"]}))
                    .collect();
                Ok(json!({ "ok": true, "tabs": list }))
            }
            "switch_tab" => {
                let tabs = fetch_cdp_pages(&cdp_url).await?;
                let q = args["tab_query"].as_str().or_else(|| args["text"].as_str()).unwrap_or("");
                let tab = pick_tab(&tabs, q).ok_or_else(|| anyhow!("No matching tab"))?;
                let id = tab["id"].as_str().ok_or_else(|| anyhow!("Missing tab id"))?;
                let client = build_http_client(&cdp_url, 3)?;
                let _ = client.get(format!("{cdp_url}/json/activate/{id}")).send().await;
                Ok(json!({ "ok": true, "title": tab["title"], "url": tab["url"] }))
            }
            "snapshot" => {
                let (title, url, elements) = fetch_cdp_dom_elements(&cdp_url, tab_q).await?;
                *ctx.latest_ui_elements.write().await = elements.clone();
                let summary: Vec<String> = elements
                    .iter()
                    .map(|e| {
                        let tag = if e.is_new { "[NEW] " } else { "" };
                        format!("{tag}[{}] <{}> {}", e.id, e.role, e.name)
                    })
                    .collect();
                Ok(json!({
                    "ok": true,
                    "title": title,
                    "url": url,
                    "count": elements.len(),
                    "dom": summary.join(" | "),
                }))
            }
            "click" => {
                let tabs = fetch_cdp_pages(&cdp_url).await?;
                let tab = pick_tab(&tabs, tab_q).ok_or_else(|| anyhow!("No active CDP tab"))?;
                let ws_url = tab["webSocketDebuggerUrl"].as_str().ok_or_else(|| anyhow!("No ws url"))?;
                if let Some(id) = args["id"].as_u64() {
                    let js = format!(
                        "(() => {{ const el = document.querySelector('[data-sordesk-id=\"{id}\"]'); if (!el) return {{ok:false, error:'id not found'}}; el.scrollIntoView({{block:'center'}}); el.click(); return {{ok:true, tag:el.tagName, text:(el.innerText||'').slice(0,40)}}; }})()"
                    );
                    return cdp_eval_js(ws_url, &js).await;
                }
                let q = args["text"].as_str().or_else(|| args["target"].as_str()).unwrap_or("");
                let q_json = serde_json::to_string(&q.to_lowercase())?;
                let js = format!(
                    "(() => {{ const q = {q_json}; const els = Array.from(document.querySelectorAll('a,button,input,[role=button],[role=tab],[role=link]')); const hit = els.find(e => ((e.innerText||e.value||e.getAttribute('aria-label')||'').toLowerCase()).includes(q)); if (!hit) return {{ok:false, error:'not found'}}; hit.scrollIntoView({{block:'center'}}); hit.click(); return {{ok:true, text:(hit.innerText||hit.value||'').slice(0,50)}}; }})()"
                );
                cdp_eval_js(ws_url, &js).await
            }
            "type" => {
                let tabs = fetch_cdp_pages(&cdp_url).await?;
                let tab = pick_tab(&tabs, tab_q).ok_or_else(|| anyhow!("No active CDP tab"))?;
                let ws_url = tab["webSocketDebuggerUrl"].as_str().ok_or_else(|| anyhow!("No ws url"))?;
                let text = args["text"].as_str().unwrap_or("");
                let enter = args["enter"].as_bool().unwrap_or(false);
                let t_json = serde_json::to_string(text)?;
                let sel_expr = if let Some(id) = args["id"].as_u64() {
                    format!("document.querySelector('[data-sordesk-id=\"{id}\"]')")
                } else {
                    "document.activeElement || document.querySelector('textarea,input[type=text],input[type=search],[contenteditable=true]')".to_string()
                };
                let js = format!(
                    "(() => {{ const el = {sel_expr}; if (!el) return {{ok:false, error:'input not found'}}; el.focus(); if ('value' in el) {{ el.value = {t_json}; el.dispatchEvent(new Event('input', {{bubbles:true}})); }} else {{ el.innerText = {t_json}; }} if ({enter}) {{ el.dispatchEvent(new KeyboardEvent('keydown', {{key:'Enter', code:'Enter', keyCode:13, bubbles:true}})); if (el.form) el.form.requestSubmit?.(); }} return {{ok:true}}; }})()"
                );
                cdp_eval_js(ws_url, &js).await
            }
            other => Err(anyhow!("Unsupported browser_dom action: {other}")),
        }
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
        let list: Vec<Value> = tabs
            .iter()
            .enumerate()
            .map(|(i, t)| {
                json!({
                    "index": i,
                    "id": t["id"],
                    "title": t["title"],
                    "url": t["url"],
                })
            })
            .collect();
        Ok(json!({ "ok": true, "tabs": list }))
    }
}

pub struct BrowserOpenUrlTool;

#[async_trait]
impl Tool for BrowserOpenUrlTool {
    fn name(&self) -> &str {
        "open_url"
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

        // 1. Try active Chrome CDP if available (fast <20ms via persistent pool!)
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        if let Ok(tabs) = fetch_cdp_pages(&cdp_url).await {
            if let Some(ws_url) = tabs.first().and_then(|t| t["webSocketDebuggerUrl"].as_str()) {
                if send_cdp_command(ws_url, "Page.navigate", json!({ "url": target_url }))
                    .await
                    .is_ok()
                {
                    ctx.desktop.record_launched_app("chrome");
                    return Ok(json!({ "ok": true, "method": "chrome_cdp", "url": target_url }));
                }
            }
        }

        // 2. Fallback: directly launch native Chrome / system browser with URL (0 mouse takeover!)
        let msg = ctx.app_launcher.open_url(&target_url, browser)?;
        ctx.desktop.record_launched_app(browser.unwrap_or("chrome"));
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
        "按标题或 URL 关键词切换到指定 Chrome 标签页"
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
        let tab = pick_tab(&tabs, query).ok_or_else(|| anyhow!("No matching tab"))?;
        let id = tab["id"].as_str().ok_or_else(|| anyhow!("Missing tab id"))?;
        let client = build_http_client(&cdp_url, 3)?;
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
        "抓取当前 Chrome CDP 网页标题、URL 与可点击交互元素快照"
    }
    fn parameters_schema(&self) -> Value {
        json!({ "type": "object", "properties": { "query": { "type": "string" } } })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        BrowserDomTool
            .execute(json!({ "action": "snapshot", "tab_query": args["query"] }), ctx)
            .await
    }
}

pub struct BrowserClickTextTool;

#[async_trait]
impl Tool for BrowserClickTextTool {
    fn name(&self) -> &str {
        "browser_click_text"
    }
    fn description(&self) -> &str {
        "通过 Chrome CDP 直接点击页面上包含指定文字的按钮/链接/标签"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": { "text": { "type": "string" }, "query": { "type": "string" } },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        BrowserDomTool
            .execute(
                json!({ "action": "click", "text": args["text"], "tab_query": args["query"] }),
                ctx,
            )
            .await
    }
}

pub struct BrowserSendTextTool;

#[async_trait]
impl Tool for BrowserSendTextTool {
    fn name(&self) -> &str {
        "browser_send_text"
    }
    fn description(&self) -> &str {
        "向当前 Chrome CDP 网页聚焦输入框写入文本并可选回车提交"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "press_enter": { "type": "boolean", "default": true }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        BrowserDomTool
            .execute(
                json!({ "action": "type", "text": args["text"], "enter": args["press_enter"].as_bool().unwrap_or(true) }),
                ctx,
            )
            .await
    }
}

pub struct BrowserVideoSeekTool;

#[async_trait]
impl Tool for BrowserVideoSeekTool {
    fn name(&self) -> &str {
        "browser_video_seek"
    }
    fn description(&self) -> &str {
        "通过 Chrome CDP 直接操作 HTML5 video.currentTime 精准跳转视频进度（毫秒级）"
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
