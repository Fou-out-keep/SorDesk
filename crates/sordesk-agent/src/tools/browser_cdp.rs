use super::{Tool, ToolContext};
use crate::llm::build_http_client;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tokio_tungstenite::tungstenite::Message;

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
        json!({
            "type": "object",
            "properties": {},
            "additionalProperties": false
        })
    }
    async fn execute(&self, _args: Value, ctx: &ToolContext) -> Result<Value> {
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let client = build_http_client(&cdp_url, 4)?;
        let resp = client.get(format!("{cdp_url}/json")).send().await?;
        let tabs: Vec<Value> = resp.json().await?;
        let compact: Vec<Value> = tabs
            .into_iter()
            .filter(|t| t["type"].as_str() == Some("page"))
            .map(|t| {
                json!({
                    "id": t["id"],
                    "title": t["title"],
                    "url": t["url"],
                })
            })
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
        "在 Chrome CDP 浏览器当前标签页或新标签页直接打开目标网址"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "url": { "type": "string", "description": "要打开的 http/https URL" }
            },
            "required": ["url"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let raw_url = args["url"].as_str().unwrap_or("").trim();
        if raw_url.is_empty() {
            return Err(anyhow!("Missing required field: url"));
        }
        let target_url = if raw_url.starts_with("http://") || raw_url.starts_with("https://") {
            raw_url.to_string()
        } else {
            format!("https://{raw_url}")
        };
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        let client = build_http_client(&cdp_url, 5)?;
        let tabs: Vec<Value> = client.get(format!("{cdp_url}/json")).send().await?.json().await?;
        let ws_url = tabs
            .iter()
            .find(|t| t["type"].as_str() == Some("page"))
            .and_then(|t| t["webSocketDebuggerUrl"].as_str())
            .ok_or_else(|| anyhow!("No active Chrome CDP page target found"))?;

        let (mut ws, _) = tokio_tungstenite::connect_async(ws_url).await?;
        let cmd = json!({
            "id": 1,
            "method": "Page.navigate",
            "params": { "url": target_url }
        });
        ws.send(Message::Text(cmd.to_string())).await?;
        let _ = tokio::time::timeout(std::time::Duration::from_secs(3), ws.next()).await;
        let _ = ws.close(None).await;
        Ok(json!({ "ok": true, "url": target_url }))
    }
}
