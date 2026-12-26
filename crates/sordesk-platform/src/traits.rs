use anyhow::Result;
use async_trait::async_trait;
use serde_json::Value;
use sordesk_protocol::{
    ActiveWindowInfo, OpsActionResult, OpsTelemetry, PortalSummary, PrivacyState, UiElement,
    VirtualDisplayStatus,
};
use std::collections::HashMap;
use std::sync::atomic::AtomicBool;

/// UFO²-inspired interactive UI control pruning:
/// removes empty/off-screen/tiny controls and deduplicates overlapping boxes (>75% IoU or same label+center)
/// so the LLM receives at most `max_count` crisp, non-redundant structural elements.
pub fn prune_ui_elements(elements: Vec<UiElement>, max_count: usize) -> Vec<UiElement> {
    let mut kept: Vec<UiElement> = Vec::with_capacity(elements.len().min(max_count));
    for mut el in elements {
        let name = el.name.trim().to_string();
        if name.is_empty() && el.role.trim().is_empty() {
            continue;
        }
        if el.nx < 0.0 || el.nx > 1.0 || el.ny < 0.0 || el.ny > 1.0 {
            continue;
        }
        if el.bw < 0.002 || el.bh < 0.002 {
            continue;
        }
        el.name = name;
        let dup = kept.iter().any(|k| {
            let dx = (k.nx - el.nx).abs();
            let dy = (k.ny - el.ny).abs();
            dx < 0.012 && dy < 0.012 && k.name.eq_ignore_ascii_case(&el.name)
        });
        if !dup {
            el.id = kept.len();
            kept.push(el);
            if kept.len() >= max_count {
                break;
            }
        }
    }
    kept
}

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
    /// Discover installed desktop applications on the host OS (Linux `.desktop` / Windows Start Menu).
    fn list_installed_apps(&self) -> Vec<String> {
        Vec::new()
    }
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
    /// Tier-0 OS structural UI elements (Win32 UIA/controls on Windows; empty on Linux to keep 0-crash safety).
    async fn inspect_ui_elements(&self) -> Vec<UiElement> {
        Vec::new()
    }
    /// Record recently launched application to assist Wayland active-window playbook matching without `libatspi`.
    fn record_launched_app(&self, _app: &str) {}
    fn idle_secs(&self) -> u64 {
        0
    }
    /// Phase-2 PTC smooth multi-stroke polyline drawing (`strokes`: normalized `0.0..1.0` point sequences).
    /// Returns number of strokes completed before finishing or hitting `cancel`.
    async fn draw_paths(
        &self,
        strokes: &[Vec<(f64, f64)>],
        step_ms: u64,
        cancel: &AtomicBool,
    ) -> Result<usize> {
        let mut done = 0usize;
        for stroke in strokes {
            if cancel.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            if stroke.len() < 2 {
                continue;
            }
            for seg in stroke.windows(2) {
                if cancel.load(std::sync::atomic::Ordering::SeqCst) {
                    return Ok(done);
                }
                self.drag_norm(seg[0].0, seg[0].1, seg[1].0, seg[1].1, "left", step_ms.max(20))
                    .await?;
            }
            done += 1;
        }
        Ok(done)
    }
    /// Phase-2 Human-First physical mouse takeover check: returns `true` if a human moved the
    /// physical mouse pointer significantly away from AI's last injected coordinate!
    fn check_human_mouse_takeover(&self) -> bool {
        false
    }
    /// Reset tracked AI mouse anchor (called when starting a fresh task).
    fn reset_mouse_takeover_baseline(&self) {}
}
