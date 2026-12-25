use crate::tools::{ToolContext, ToolRegistry};
use serde_json::{json, Value};
use sordesk_protocol::McpServerConfig;
use std::fs;
use std::path::Path;
use std::sync::Arc;
use tokio::sync::RwLock;

/// Bidirectional Model Context Protocol (MCP) JSON-RPC 2.0 bridge.
/// - Server mode: exposes every registered SorDesk Tool (`ops_*`, `open_app`, `browser_*`, etc.)
///   over `POST /api/mcp/rpc` so Claude Desktop, Cursor, OpenClaw, or external agents can control SorDesk.
/// - Client config registry: reads optional external MCP server definitions from `data/mcp_servers.json`.
pub struct McpBridge {
    pub registry: Arc<RwLock<ToolRegistry>>,
    pub configured_servers: Vec<McpServerConfig>,
}

impl McpBridge {
    pub fn new(root_dir: &Path, registry: Arc<RwLock<ToolRegistry>>) -> Self {
        let cfg_path = root_dir.join("data/mcp_servers.json");
        let configured_servers = fs::read_to_string(&cfg_path)
            .ok()
            .and_then(|s| serde_json::from_str::<Vec<McpServerConfig>>(&s).ok())
            .unwrap_or_default();
        Self {
            registry,
            configured_servers,
        }
    }

    pub fn server_info(&self) -> Value {
        json!({
            "protocolVersion": "2024-11-05",
            "serverInfo": {
                "name": "sordesk-hub",
                "version": env!("CARGO_PKG_VERSION"),
            },
            "capabilities": {
                "tools": { "listChanged": false }
            }
        })
    }

    /// Handle a standard MCP JSON-RPC 2.0 request (`initialize`, `ping`, `tools/list`, `tools/call`).
    pub async fn handle_rpc(&self, req: Value, ctx: &ToolContext) -> Value {
        let id = req.get("id").cloned().unwrap_or(Value::Null);
        let method = req["method"].as_str().unwrap_or("");
        let params = req.get("params").cloned().unwrap_or_else(|| json!({}));

        match method {
            "initialize" => json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": self.server_info(),
            }),
            "ping" => json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": {},
            }),
            "tools/list" => {
                let reg = self.registry.read().await;
                json!({
                    "jsonrpc": "2.0",
                    "id": id,
                    "result": reg.mcp_tools_json(),
                })
            }
            "tools/call" => {
                let tool_name = params["name"].as_str().unwrap_or("");
                let args = params.get("arguments").cloned().unwrap_or_else(|| json!({}));
                let reg = self.registry.read().await;
                let Some(tool) = reg.get(tool_name) else {
                    return json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "error": { "code": -32601, "message": format!("Unknown MCP tool: {tool_name}") }
                    });
                };
                if let Some(reason) = tool.requires_confirmation(&args) {
                    return json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {
                            "isError": true,
                            "content": [{ "type": "text", "text": format!("Confirmation required: {reason}") }]
                        }
                    });
                }
                match tool.execute(args, ctx).await {
                    Ok(val) => json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {
                            "content": [{
                                "type": "text",
                                "text": serde_json::to_string_pretty(&val).unwrap_or_else(|_| val.to_string())
                            }]
                        }
                    }),
                    Err(e) => json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {
                            "isError": true,
                            "content": [{ "type": "text", "text": format!("Tool error: {e}") }]
                        }
                    }),
                }
            }
            _ => json!({
                "jsonrpc": "2.0",
                "id": id,
                "error": { "code": -32601, "message": format!("Method not found: {method}") }
            }),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::workspace::WorkspaceIndex;
    use sordesk_platform::{create_app_launcher, create_desktop_controller, create_display_ops};
    use sordesk_protocol::AppConfig;
    use sordesk_vision::PpOcrV6Engine;

    #[tokio::test]
    async fn test_mcp_rpc_initialize_list_and_telemetry_call() {
        let dir = std::env::temp_dir().join("sordesk_mcp_test");
        let _ = fs::remove_dir_all(&dir);
        let cfg = Arc::new(RwLock::new(AppConfig::load(dir.clone()).unwrap()));
        let reg = Arc::new(RwLock::new(ToolRegistry::with_builtins()));
        let bridge = McpBridge::new(&dir, reg.clone());
        let ctx = ToolContext {
            config: cfg,
            display_ops: create_display_ops(),
            app_launcher: create_app_launcher(),
            desktop: create_desktop_controller(dir.join("data")),
            ocr: Arc::new(PpOcrV6Engine::load(&dir)),
            workspace: Arc::new(RwLock::new(WorkspaceIndex::default())),
            latest_ui_elements: RwLock::new(Vec::new()),
            latest_ocr_items: RwLock::new(Vec::new()),
            latest_som_marks: RwLock::new(Vec::new()),
            ptc_token: RwLock::new(String::new()),
            ptc_step_counter: std::sync::atomic::AtomicUsize::new(0),
        };

        let init = bridge
            .handle_rpc(json!({"jsonrpc":"2.0","id":1,"method":"initialize"}), &ctx)
            .await;
        assert_eq!(init["result"]["serverInfo"]["name"], "sordesk-hub");

        let list = bridge
            .handle_rpc(json!({"jsonrpc":"2.0","id":2,"method":"tools/list"}), &ctx)
            .await;
        let tools = list["result"]["tools"].as_array().unwrap();
        assert!(tools.len() >= 9, "expected >=9 builtin MCP tools");

        let call = bridge
            .handle_rpc(
                json!({"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ops_telemetry","arguments":{}}}),
                &ctx,
            )
            .await;
        assert!(call["result"]["isError"].is_null());
        let txt = call["result"]["content"][0]["text"].as_str().unwrap();
        assert!(txt.contains("\"ok\": true"));

        // Verify destructive shell command is blocked by confirmation gate over MCP!
        let blocked = bridge
            .handle_rpc(
                json!({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"run_shell","arguments":{"command":"rm -rf /tmp/nonexistent"}}}),
                &ctx,
            )
            .await;
        assert_eq!(blocked["result"]["isError"], true);

        let _ = fs::remove_dir_all(&dir);
    }
}
