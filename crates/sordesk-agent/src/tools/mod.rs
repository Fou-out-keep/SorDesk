pub mod browser_cdp;
pub mod ops;
pub mod system;

use crate::workspace::WorkspaceIndex;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use sordesk_platform::{AppLauncher, DisplayOps};
use sordesk_protocol::{AppConfig, PortalSummary, ToolSpec};
use std::collections::HashMap;
use std::sync::Arc;
use tokio::sync::RwLock;

/// Shared execution context injected into every SorDesk Tool.
pub struct ToolContext {
    pub config: Arc<RwLock<AppConfig>>,
    pub display_ops: Arc<dyn DisplayOps>,
    pub app_launcher: Arc<dyn AppLauncher>,
    pub workspace: Arc<RwLock<WorkspaceIndex>>,
}

impl ToolContext {
    pub fn portal_summary(&self) -> PortalSummary {
        PortalSummary {
            active: false,
            width: 0,
            height: 0,
            state: "rust_native".to_string(),
        }
    }
}

/// Core extensible Tool abstraction: every built-in tool, platform action, or external MCP tool
/// implements this single trait so `ToolRegistry` & `McpBridge` stay 100% decoupled.
#[async_trait]
pub trait Tool: Send + Sync {
    fn name(&self) -> &str;
    fn description(&self) -> &str;
    fn parameters_schema(&self) -> Value;
    fn requires_confirmation(&self, _args: &Value) -> Option<String> {
        None
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value>;
}

/// Dynamic Tool Registry powering both LLM tool routing and MCP JSON-RPC exposure.
#[derive(Default)]
pub struct ToolRegistry {
    tools: HashMap<String, Arc<dyn Tool>>,
    order: Vec<String>,
}

impl ToolRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Build the default SorDesk built-in toolset (Ops + System + Browser CDP).
    pub fn with_builtins() -> Self {
        let mut reg = Self::new();
        reg.register(Arc::new(ops::OpsTelemetryTool));
        reg.register(Arc::new(ops::OpsPrivacyScreenTool));
        reg.register(Arc::new(ops::OpsLockScreenTool));
        reg.register(Arc::new(ops::OpsVirtualDisplayTool));
        reg.register(Arc::new(system::OpenAppTool));
        reg.register(Arc::new(system::OpenVscodeTool));
        reg.register(Arc::new(system::RunShellTool));
        reg.register(Arc::new(browser_cdp::BrowserListTabsTool));
        reg.register(Arc::new(browser_cdp::BrowserOpenUrlTool));
        reg
    }

    pub fn register(&mut self, tool: Arc<dyn Tool>) {
        let name = tool.name().to_string();
        if !self.tools.contains_key(&name) {
            self.order.push(name.clone());
        }
        self.tools.insert(name, tool);
    }

    pub fn get(&self, name: &str) -> Option<Arc<dyn Tool>> {
        self.tools.get(name).cloned()
    }

    pub fn list_specs(&self) -> Vec<ToolSpec> {
        self.order
            .iter()
            .filter_map(|k| self.tools.get(k))
            .map(|t| ToolSpec {
                name: t.name().to_string(),
                description: t.description().to_string(),
                parameters_schema: t.parameters_schema(),
            })
            .collect()
    }

    pub fn len(&self) -> usize {
        self.tools.len()
    }

    pub fn is_empty(&self) -> bool {
        self.tools.is_empty()
    }

    pub async fn invoke(&self, name: &str, args: Value, ctx: &ToolContext) -> Result<Value> {
        let tool = self
            .tools
            .get(name)
            .ok_or_else(|| anyhow!("Unknown tool: {name}"))?;
        tool.execute(args, ctx).await
    }

    pub fn prompt_catalog(&self) -> String {
        let mut lines = Vec::with_capacity(self.order.len());
        for name in &self.order {
            if let Some(t) = self.tools.get(name) {
                lines.push(format!("- {}: {}", t.name(), t.description()));
            }
        }
        lines.join("\n")
    }

    pub fn mcp_tools_json(&self) -> Value {
        let list: Vec<Value> = self
            .list_specs()
            .into_iter()
            .map(|s| {
                json!({
                    "name": s.name,
                    "description": s.description,
                    "inputSchema": s.parameters_schema,
                })
            })
            .collect();
        json!({ "tools": list })
    }
}
