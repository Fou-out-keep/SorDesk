use anyhow::Result;
use async_trait::async_trait;
use serde_json::Value;
use sordesk_protocol::{
    ActiveWindowInfo, OpsActionResult, OpsTelemetry, PortalSummary, PrivacyState,
    VirtualDisplayStatus,
};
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
    fn open_url(&self, url: &str, browser: Option<&str>) -> Result<String>;
}

/// Compile-time OS abstraction for screen capture, clipboard, active-window inspection,
/// and mouse/keyboard injection (Linux xdg-desktop-portal + PipeWire / Windows Win32 GDI + SendInput).
#[async_trait]
pub trait DesktopController: Send + Sync {
    async fn start(&self, force_reprompt: bool) -> Result<Value>;
    async fn stop(&self) -> Result<Value>;
    fn status(&self) -> PortalSummary;
    fn status_json(&self) -> Value;
    fn latest_frame(&self) -> Option<(Vec<u8>, u64, u32, u32)>;

    async fn move_mouse_norm(&self, nx: f64, ny: f64) -> Result<(f64, f64)>;
    async fn click_norm(&self, nx: f64, ny: f64, button: &str, clicks: u32) -> Result<(f64, f64)>;
    async fn drag_norm(
        &self,
        x1: f64,
        y1: f64,
        x2: f64,
        y2: f64,
        button: &str,
        duration_ms: u64,
    ) -> Result<()>;
    async fn scroll_at_norm(&self, nx: f64, ny: f64, dx: f64, dy: f64) -> Result<(f64, f64)>;
    async fn tap_key(&self, key: &str) -> Result<()>;
    async fn press_combo(&self, keys: &[String]) -> Result<()>;
    async fn type_text(&self, text: &str) -> Result<()>;
    async fn paste_text(&self, text: &str, terminal_mode: bool, press_enter: bool) -> Result<bool>;

    fn get_clipboard(&self) -> Result<String>;
    fn set_clipboard(&self, text: &str) -> Result<()>;
    fn active_window(&self) -> ActiveWindowInfo;
    fn idle_secs(&self) -> u64 {
        0
    }
}
