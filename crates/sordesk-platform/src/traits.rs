use anyhow::Result;
use async_trait::async_trait;
use sordesk_protocol::{OpsActionResult, OpsTelemetry, PortalSummary, PrivacyState, VirtualDisplayStatus};
use std::collections::HashMap;

/// Compile-time OS abstraction for instant (<1ms) hardware telemetry,
/// local physical privacy screen, lock screen, and virtual display detection.
#[async_trait]
pub trait DisplayOps: Send + Sync {
    async fn quick_telemetry(
        &self,
        portal: PortalSummary,
        llm_model: &str,
        asr_engine: &str,
    ) -> OpsTelemetry;

    async fn get_privacy_state(&self) -> PrivacyState;
    async fn set_privacy_screen(&self, enabled: bool) -> OpsActionResult;
    async fn lock_screen(&self) -> OpsActionResult;
    fn virtual_display_status(&self) -> VirtualDisplayStatus;
}

/// Compile-time OS abstraction for launching desktop applications and IDEs
/// with clean Wayland/X11/Windows session environment inheritance.
pub trait AppLauncher: Send + Sync {
    fn desktop_env(&self) -> HashMap<String, String>;
    fn open_app(&self, name: &str) -> Result<String>;
    fn open_vscode(&self, path: Option<&str>) -> Result<String>;
}

/// Compile-time OS abstraction for screen capture and mouse/keyboard injection.
pub trait DesktopController: Send + Sync {
    fn status(&self) -> PortalSummary;
    fn latest_frame(&self) -> Option<(Vec<u8>, u64, u32, u32)>;
    fn click_norm(&self, nx: f64, ny: f64, button: &str, double: bool) -> Result<(f64, f64)>;
    fn move_mouse_norm(&self, nx: f64, ny: f64) -> Result<(f64, f64)>;
    fn drag_norm(&self, x1: f64, y1: f64, x2: f64, y2: f64, duration_ms: u64) -> Result<()>;
    fn scroll_at_norm(&self, nx: f64, ny: f64, dx: f64, dy: f64) -> Result<(f64, f64)>;
    fn tap_key(&self, key: &str) -> Result<()>;
    fn press_combo(&self, keys: &[String]) -> Result<()>;
    fn type_text(&self, text: &str) -> Result<()>;
}
