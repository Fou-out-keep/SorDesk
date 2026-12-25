pub mod aci;
pub mod browser_cdp;
pub mod desktop;
pub mod ops;
pub mod system;

use crate::code_worker::CodeRunTool;
use crate::workspace::WorkspaceIndex;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use sordesk_platform::{AppLauncher, DesktopController, DisplayOps};
use sordesk_protocol::{AppConfig, OcrItem, PortalSummary, ToolSpec, UiElement};
use sordesk_vision::{PpOcrV6Engine, SomCandidate};
use std::collections::HashMap;
use std::sync::atomic::AtomicUsize;
use std::sync::Arc;
use tokio::sync::RwLock;

/// Shared execution context injected into every SorDesk Tool.
/// Caches latest Tier-0 structural elements (CDP DOM / Win UIA) + Tier-1 PP-OCRv6 + SoM marks
/// so `ui_click` / `ui_type` reuse the step observation with ZERO duplicate OCR inference,
/// and holds ephemeral per-task PTC credentials for host-guarded `code_run` GUI scripting!
pub struct ToolContext {
    pub config: Arc<RwLock<AppConfig>>,
    pub display_ops: Arc<dyn DisplayOps>,
    pub app_launcher: Arc<dyn AppLauncher>,
    pub desktop: Arc<dyn DesktopController>,
    pub ocr: Arc<PpOcrV6Engine>,
    pub workspace: Arc<RwLock<WorkspaceIndex>>,
    pub latest_ui_elements: RwLock<Vec<UiElement>>,
    pub latest_ocr_items: RwLock<Vec<OcrItem>>,
    pub latest_som_marks: RwLock<Vec<SomCandidate>>,
    pub ptc_token: RwLock<String>,
    pub ptc_step_counter: AtomicUsize,
}

impl ToolContext {
    pub fn portal_summary(&self) -> PortalSummary {
        self.desktop.status()
    }
}

/// Core extensible Tool abstraction: every built-in ACI primitive, legacy shim, or external MCP tool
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

/// Two-layer Tool Registry (v3.0):
/// - `aci_order`: exposes ONLY the 12 clean, orthogonal ACI primitives in LLM prompts (-55% prompt bloat!)
/// - `tools` + `aliases`: resolves all 12 ACI primitives, external MCP tools, AND all legacy v2 tool names transparently!
#[derive(Default)]
pub struct ToolRegistry {
    tools: HashMap<String, Arc<dyn Tool>>,
    order: Vec<String>,
    aci_order: Vec<String>,
    aliases: HashMap<String, String>,
}

impl ToolRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Build the full SorDesk v3.0 Toolset:
    /// 12 Orthogonal ACI Primitives + full backward-compatible legacy & MCP shims.
    pub fn with_builtins() -> Self {
        let mut reg = Self::new();

        // === 12 Primary Orthogonal ACI Primitives (Agent S3 + UFO² + browser-use + Claude CUA) ===
        reg.register_aci("open_url", Arc::new(browser_cdp::BrowserOpenUrlTool));
        reg.register_aci("open_app", Arc::new(system::OpenAppTool));
        reg.register_aci("code_run", Arc::new(CodeRunTool));
        reg.register_aci("ui_click", Arc::new(aci::UiClickTool));
        reg.register_aci("ui_type", Arc::new(aci::UiTypeTool));
        reg.register_aci("ui_scroll_find", Arc::new(desktop::DesktopScrollFindTool));
        reg.register_aci("ui_hotkey", Arc::new(desktop::DesktopHotkeyTool));
        reg.register_aci("ui_drag", Arc::new(desktop::DesktopDragTool));
        reg.register_aci("ui_zoom", Arc::new(aci::UiZoomTool));
        reg.register_aci("media_seek", Arc::new(desktop::DesktopVideoSeekTool));
        reg.register_aci("browser_dom", Arc::new(browser_cdp::BrowserDomTool));
        reg.register_aci("host_ops", Arc::new(aci::HostOpsTool));

        // === Backward-Compatible Legacy Tools & MCP Shims (never clutter main LLM prompt!) ===
        reg.register_legacy(Arc::new(ops::OpsTelemetryTool));
        reg.register_legacy(Arc::new(ops::OpsPrivacyScreenTool));
        reg.register_legacy(Arc::new(ops::OpsLockScreenTool));
        reg.register_legacy(Arc::new(ops::OpsVirtualDisplayTool));
        reg.register_legacy(Arc::new(system::OpenVscodeTool));
        reg.register_legacy(Arc::new(system::RunShellTool));
        reg.register_legacy(Arc::new(desktop::EnableDesktopControlTool));
        reg.register_legacy(Arc::new(desktop::DesktopHoverTool));
        reg.register_legacy(Arc::new(desktop::DesktopScrollTool));
        reg.register_legacy(Arc::new(desktop::AppSearchTool));
        reg.register_legacy(Arc::new(desktop::ClipboardReadTool));
        reg.register_legacy(Arc::new(desktop::ClipboardWriteTool));
        reg.register_legacy(Arc::new(browser_cdp::BrowserListTabsTool));
        reg.register_legacy(Arc::new(browser_cdp::BrowserSwitchTabTool));
        reg.register_legacy(Arc::new(browser_cdp::BrowserSnapshotTool));
        reg.register_legacy(Arc::new(browser_cdp::BrowserClickTextTool));
        reg.register_legacy(Arc::new(browser_cdp::BrowserSendTextTool));
        reg.register_legacy(Arc::new(browser_cdp::BrowserVideoSeekTool));

        // Transparent aliases so legacy callers or models emitting old tool names route into v3.0 ACI!
        for (alias, target) in [
            ("browser_open_url", "open_url"),
            ("desktop_click", "ui_click"),
            ("desktop_ocr_click", "ui_click"),
            ("desktop_gui_click", "ui_click"),
            ("desktop_type", "ui_type"),
            ("desktop_click_and_type", "ui_type"),
            ("desktop_ocr_click_and_type", "ui_type"),
            ("desktop_gui_click_and_type", "ui_type"),
            ("desktop_scroll_find", "ui_scroll_find"),
            ("desktop_hotkey", "ui_hotkey"),
            ("desktop_drag", "ui_drag"),
            ("desktop_video_seek", "media_seek"),
            ("desktop_zoom", "ui_zoom"),
        ] {
            reg.aliases.insert(alias.to_string(), target.to_string());
        }
        reg
    }

    fn register_aci(&mut self, canonical_name: &str, tool: Arc<dyn Tool>) {
        let name = canonical_name.to_string();
        if !self.tools.contains_key(&name) {
            self.order.push(name.clone());
            self.aci_order.push(name.clone());
        }
        self.tools.insert(name, tool);
    }

    fn register_legacy(&mut self, tool: Arc<dyn Tool>) {
        let name = tool.name().to_string();
        if !self.tools.contains_key(&name) {
            self.order.push(name.clone());
        }
        self.tools.insert(name, tool);
    }

    /// Register external dynamic tools (e.g. MCP servers) into BOTH lookup and active LLM catalog.
    pub fn register(&mut self, tool: Arc<dyn Tool>) {
        let name = tool.name().to_string();
        if !self.tools.contains_key(&name) {
            self.order.push(name.clone());
            self.aci_order.push(name.clone());
        }
        self.tools.insert(name, tool);
    }

    pub fn get(&self, name: &str) -> Option<Arc<dyn Tool>> {
        if let Some(t) = self.tools.get(name) {
            return Some(t.clone());
        }
        if let Some(mapped) = self.aliases.get(name) {
            return self.tools.get(mapped).cloned();
        }
        None
    }

    pub fn list_specs(&self) -> Vec<ToolSpec> {
        self.order
            .iter()
            .filter_map(|k| self.tools.get(k).map(|t| (k, t)))
            .map(|(k, t)| ToolSpec {
                name: k.clone(),
                description: t.description().to_string(),
                parameters_schema: t.parameters_schema(),
            })
            .collect()
    }

    pub fn len(&self) -> usize {
        self.tools.len()
    }

    pub fn aci_len(&self) -> usize {
        self.aci_order.len()
    }

    pub fn is_empty(&self) -> bool {
        self.tools.is_empty()
    }

    pub async fn invoke(&self, name: &str, args: Value, ctx: &ToolContext) -> Result<Value> {
        let tool = self
            .get(name)
            .ok_or_else(|| anyhow!("Unknown tool: {name}"))?;
        tool.execute(args, ctx).await
    }

    /// Crisp 12-Primitive ACI catalog (+ any external MCP tools) shown to the LLM brain.
    pub fn prompt_catalog(&self) -> String {
        let mut lines = Vec::with_capacity(self.aci_order.len());
        for name in &self.aci_order {
            if let Some(t) = self.tools.get(name) {
                let schema = t.parameters_schema();
                let params: Vec<String> = schema["properties"]
                    .as_object()
                    .map(|m| m.keys().cloned().collect())
                    .unwrap_or_default();
                let sig = if params.is_empty() {
                    format!("{name}()")
                } else {
                    format!("{name}({})", params.join(", "))
                };
                lines.push(format!("- {sig}: {}", t.description()));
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
