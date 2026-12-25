use crate::traits::DesktopController;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use sordesk_protocol::{ActiveWindowInfo, PortalSummary};
use std::io::{BufReader, Read, Write};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, RwLock as StdRwLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::sync::Mutex;
use tracing::{info, warn};

struct FrameState {
    jpeg: Vec<u8>,
    seq: u64,
    width: u32,
    height: u32,
}

/// Isolated Headless X11 / Xvfb Sandbox Desktop Driver (activated ONLY when
/// `SORDESK_X11_SANDBOX_DISPLAY` is set, e.g. `:99` inside rootless Podman/Docker).
/// Allows full L4 GUI & PTC benchmarks (Calculator, Canvas "Pelican on a Bicycle", Scroll, Paste)
/// to run with 100% isolation and ZERO interference to the host user's real desktop!
pub struct LinuxX11SandboxDesktop {
    display: String,
    width: u32,
    height: u32,
    active: AtomicBool,
    frame: Arc<StdRwLock<FrameState>>,
    capture_child: Mutex<Option<Child>>,
    last_activity_unix: AtomicU64,
    last_ai_pos: StdRwLock<Option<(f64, f64)>>,
    last_launched_app: StdRwLock<String>,
}

impl LinuxX11SandboxDesktop {
    pub fn new(display: String) -> Self {
        let width = std::env::var("SORDESK_SANDBOX_WIDTH")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(1280);
        let height = std::env::var("SORDESK_SANDBOX_HEIGHT")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(720);
        Self {
            display,
            width,
            height,
            active: AtomicBool::new(false),
            frame: Arc::new(StdRwLock::new(FrameState {
                jpeg: Vec::new(),
                seq: 0,
                width,
                height,
            })),
            capture_child: Mutex::new(None),
            last_activity_unix: AtomicU64::new(0),
            last_ai_pos: StdRwLock::new(None),
            last_launched_app: StdRwLock::new(String::new()),
        }
    }

    fn touch_activity(&self) {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        self.last_activity_unix.store(now, Ordering::Relaxed);
    }

    fn xdotool_cmd(&self) -> Command {
        let mut c = Command::new("xdotool");
        c.env("DISPLAY", &self.display)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        c
    }

    fn map_x11_key(key: &str) -> String {
        match key.trim().to_lowercase().as_str() {
            "control_l" | "ctrl" | "control" => "Control_L".into(),
            "shift_l" | "shift" => "Shift_L".into(),
            "alt_l" | "alt" => "Alt_L".into(),
            "super_l" | "super" | "meta" | "win" => "Super_L".into(),
            "return" | "enter" => "Return".into(),
            "escape" | "esc" => "Escape".into(),
            "backspace" => "BackSpace".into(),
            "tab" => "Tab".into(),
            "space" => "space".into(),
            "up" => "Up".into(),
            "down" => "Down".into(),
            "left" => "Left".into(),
            "right" => "Right".into(),
            "page_down" | "pagedown" => "Page_Down".into(),
            "page_up" | "pageup" => "Page_Up".into(),
            other => other.to_string(),
        }
    }

    fn spawn_mjpeg_capture(&self) -> Result<Child> {
        let mut child = Command::new("ffmpeg")
            .args([
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "x11grab",
                "-framerate",
                "10",
                "-video_size",
                &format!("{}x{}", self.width, self.height),
                "-i",
                &self.display,
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "5",
                "pipe:1",
            ])
            .env("DISPLAY", &self.display)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("ffmpeg x11grab stdout unavailable"))?;
        let store = self.frame.clone();
        let w = self.width;
        let h = self.height;

        std::thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut buf = Vec::with_capacity(256 * 1024);
            let mut chunk = [0u8; 32768];
            loop {
                match reader.read(&mut chunk) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        buf.extend_from_slice(&chunk[..n]);
                        loop {
                            let Some(soi) = buf.windows(2).position(|p| p == [0xFF, 0xD8]) else {
                                if buf.len() > 2 * 1024 * 1024 {
                                    buf.clear();
                                }
                                break;
                            };
                            if soi > 0 {
                                buf.drain(..soi);
                            }
                            let Some(eoi_rel) = buf[2..].windows(2).position(|p| p == [0xFF, 0xD9]) else {
                                break;
                            };
                            let end = 2 + eoi_rel + 2;
                            let frame_bytes = buf[..end].to_vec();
                            buf.drain(..end);
                            if let Ok(mut g) = store.write() {
                                g.jpeg = frame_bytes;
                                g.seq = g.seq.wrapping_add(1);
                                g.width = w;
                                g.height = h;
                            }
                        }
                    }
                }
            }
        });
        Ok(child)
    }

    fn query_cursor_px(&self) -> Option<(f64, f64)> {
        let out = self
            .xdotool_cmd()
            .args(["getmouselocation", "--shell"])
            .output()
            .ok()?;
        let txt = String::from_utf8_lossy(&out.stdout);
        let mut x = None;
        let mut y = None;
        for line in txt.lines() {
            if let Some(v) = line.strip_prefix("X=") {
                x = v.trim().parse::<f64>().ok();
            } else if let Some(v) = line.strip_prefix("Y=") {
                y = v.trim().parse::<f64>().ok();
            }
        }
        Some((x?, y?))
    }
}

#[async_trait]
impl DesktopController for LinuxX11SandboxDesktop {
    async fn start(&self, _force_reprompt: bool) -> Result<Value> {
        if self.active.load(Ordering::SeqCst) {
            return Ok(self.status_json());
        }
        let child = self.spawn_mjpeg_capture()?;
        *self.capture_child.lock().await = Some(child);
        self.active.store(true, Ordering::SeqCst);
        self.touch_activity();

        // Wait up to 1200ms for ffmpeg x11grab Frame #1
        for _ in 0..24 {
            if self.frame.read().map(|f| f.seq > 0).unwrap_or(false) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        info!(
            display = %self.display,
            width = self.width,
            height = self.height,
            "Isolated X11 Sandbox Desktop active (0 host interference)"
        );
        Ok(self.status_json())
    }

    async fn stop(&self) -> Result<Value> {
        self.active.store(false, Ordering::SeqCst);
        if let Some(mut child) = self.capture_child.lock().await.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
        if let Ok(mut f) = self.frame.write() {
            f.jpeg.clear();
        }
        Ok(self.status_json())
    }

    fn status(&self) -> PortalSummary {
        let active = self.active.load(Ordering::SeqCst);
        PortalSummary {
            active,
            width: self.width,
            height: self.height,
            state: if active { "active".into() } else { "idle".into() },
        }
    }

    fn status_json(&self) -> Value {
        let active = self.active.load(Ordering::SeqCst);
        let seq = self.frame.read().map(|f| f.seq).unwrap_or(0);
        json!({
            "active": active,
            "state": if active { "active" } else { "idle" },
            "backend": "x11_sandbox",
            "display": self.display,
            "width": self.width,
            "height": self.height,
            "frame_seq": seq,
            "has_restore_token": true,
            "needs_reauth": false,
        })
    }

    fn latest_frame(&self) -> Option<(Vec<u8>, u64, u32, u32)> {
        let g = self.frame.read().ok()?;
        if g.jpeg.is_empty() {
            None
        } else {
            Some((g.jpeg.clone(), g.seq, g.width, g.height))
        }
    }

    async fn move_mouse_norm(&self, nx: f64, ny: f64) -> Result<(f64, f64)> {
        self.touch_activity();
        let px = (nx.clamp(0.0, 1.0) * self.width as f64).round();
        let py = (ny.clamp(0.0, 1.0) * self.height as f64).round();
        // NOTE: Do NOT pass `--sync` to `xdotool mousemove`! Under Xvfb, moving to the
        // cursor's current coordinates emits no MotionNotify and `--sync` blocks forever!
        let _ = self
            .xdotool_cmd()
            .args(["mousemove", &format!("{}", px as i32), &format!("{}", py as i32)])
            .status();
        if let Ok(mut g) = self.last_ai_pos.write() {
            *g = Some((px, py));
        }
        Ok((px, py))
    }

    async fn click_norm(&self, nx: f64, ny: f64, button: &str, clicks: u32) -> Result<(f64, f64)> {
        self.touch_activity();
        let px = (nx.clamp(0.0, 1.0) * self.width as f64).round();
        let py = (ny.clamp(0.0, 1.0) * self.height as f64).round();
        let btn = match button.trim().to_lowercase().as_str() {
            "right" => "3",
            "middle" => "2",
            _ => "1",
        };
        let n = clicks.clamp(1, 3).to_string();
        let _ = self
            .xdotool_cmd()
            .args([
                "mousemove",
                &format!("{}", px as i32),
                &format!("{}", py as i32),
                "click",
                "--repeat",
                &n,
                "--delay",
                "45",
                btn,
            ])
            .status();
        if let Ok(mut g) = self.last_ai_pos.write() {
            *g = Some((px, py));
        }
        Ok((px, py))
    }

    async fn drag_norm(
        &self,
        x1: f64,
        y1: f64,
        x2: f64,
        y2: f64,
        button: &str,
        duration_ms: u64,
    ) -> Result<()> {
        let cancel = AtomicBool::new(false);
        let steps = 10usize;
        let mut pts = Vec::with_capacity(steps + 1);
        for i in 0..=steps {
            let t = i as f64 / steps as f64;
            pts.push((x1 + (x2 - x1) * t, y1 + (y2 - y1) * t));
        }
        let _ = button;
        let _ = self
            .draw_paths(&[pts], (duration_ms / steps as u64).clamp(6, 25), &cancel)
            .await?;
        Ok(())
    }

    async fn draw_paths(
        &self,
        strokes: &[Vec<(f64, f64)>],
        step_ms: u64,
        cancel: &AtomicBool,
    ) -> Result<usize> {
        self.touch_activity();
        let delay_sec = (step_ms.clamp(4, 30) as f64) / 1000.0;
        let mut completed = 0usize;

        for stroke in strokes {
            if cancel.load(Ordering::SeqCst) || self.check_human_mouse_takeover() {
                break;
            }
            if stroke.len() < 2 {
                continue;
            }
            // Build one batched xdotool command stream per stroke -> crisp 60-120Hz smooth curves!
            let mut script = String::with_capacity(stroke.len() * 48);
            let p0x = (stroke[0].0.clamp(0.0, 1.0) * self.width as f64).round() as i32;
            let p0y = (stroke[0].1.clamp(0.0, 1.0) * self.height as f64).round() as i32;
            script.push_str(&format!("mousemove {p0x} {p0y}\nsleep 0.015\nmousedown 1\nsleep 0.012\n"));
            let mut last_px = (p0x as f64, p0y as f64);
            for &(nx, ny) in &stroke[1..] {
                let px = (nx.clamp(0.0, 1.0) * self.width as f64).round() as i32;
                let py = (ny.clamp(0.0, 1.0) * self.height as f64).round() as i32;
                script.push_str(&format!("mousemove {px} {py}\nsleep {delay_sec:.4}\n"));
                last_px = (px as f64, py as f64);
            }
            script.push_str("mouseup 1\nsleep 0.015\n");

            let mut child = Command::new("xdotool")
                .arg("-")
                .env("DISPLAY", &self.display)
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()?;
            if let Some(mut stdin) = child.stdin.take() {
                let _ = stdin.write_all(script.as_bytes());
            }
            let _ = child.wait();
            if let Ok(mut g) = self.last_ai_pos.write() {
                *g = Some(last_px);
            }
            completed += 1;
        }
        Ok(completed)
    }

    async fn scroll_at_norm(&self, nx: f64, ny: f64, _dx: f64, dy: f64) -> Result<(f64, f64)> {
        let pos = self.move_mouse_norm(nx, ny).await?;
        let btn = if dy >= 0.0 { "5" } else { "4" };
        let clicks = (dy.abs().round() as u32).clamp(1, 15).to_string();
        let _ = self
            .xdotool_cmd()
            .args(["click", "--repeat", &clicks, "--delay", "25", btn])
            .status();
        Ok(pos)
    }

    async fn tap_key(&self, key: &str) -> Result<()> {
        self.touch_activity();
        let mapped = Self::map_x11_key(key);
        let _ = self.xdotool_cmd().args(["key", &mapped]).status();
        Ok(())
    }

    async fn press_combo(&self, keys: &[String]) -> Result<()> {
        self.touch_activity();
        let mapped: Vec<String> = keys.iter().map(|k| Self::map_x11_key(k)).collect();
        let combo = mapped.join("+");
        let _ = self.xdotool_cmd().args(["key", "--clearmodifiers", &combo]).status();
        Ok(())
    }

    async fn type_text(&self, text: &str) -> Result<()> {
        if text.is_empty() {
            return Ok(());
        }
        let _ = self.paste_text(text, false, false).await?;
        Ok(())
    }

    async fn paste_text(&self, text: &str, terminal_mode: bool, press_enter: bool) -> Result<bool> {
        self.touch_activity();
        self.set_clipboard(text)?;
        tokio::time::sleep(Duration::from_millis(60)).await;
        if terminal_mode {
            self.press_combo(&["Control_L".into(), "Shift_L".into(), "v".into()])
                .await?;
        } else {
            self.press_combo(&["Control_L".into(), "v".into()]).await?;
        }
        if press_enter {
            tokio::time::sleep(Duration::from_millis(60)).await;
            self.tap_key("Return").await?;
        }
        Ok(true)
    }

    fn get_clipboard(&self) -> Result<String> {
        let out = Command::new("xclip")
            .args(["-selection", "clipboard", "-o"])
            .env("DISPLAY", &self.display)
            .output()?;
        Ok(String::from_utf8_lossy(&out.stdout).to_string())
    }

    fn set_clipboard(&self, text: &str) -> Result<()> {
        let mut child = Command::new("xclip")
            .args(["-selection", "clipboard", "-i"])
            .env("DISPLAY", &self.display)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()?;
        if let Some(mut stdin) = child.stdin.take() {
            stdin.write_all(text.as_bytes())?;
        }
        let _ = child.wait();
        Ok(())
    }

    fn active_window(&self) -> ActiveWindowInfo {
        let title = self
            .xdotool_cmd()
            .args(["getactivewindow", "getwindowname"])
            .output()
            .ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
            .unwrap_or_default();
        let app = self
            .last_launched_app
            .read()
            .map(|g| g.clone())
            .unwrap_or_default();
        let summary = if !title.is_empty() {
            format!("{} ({})", title, if app.is_empty() { "x11_sandbox" } else { &app })
        } else {
            app.clone()
        };
        ActiveWindowInfo {
            app,
            title,
            summary,
        }
    }

    fn record_launched_app(&self, app: &str) {
        if let Ok(mut g) = self.last_launched_app.write() {
            *g = app.to_string();
        }
    }

    fn idle_secs(&self) -> u64 {
        let last = self.last_activity_unix.load(Ordering::Relaxed);
        if last == 0 {
            return 0;
        }
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        now.saturating_sub(last)
    }

    fn check_human_mouse_takeover(&self) -> bool {
        let Some((last_x, last_y)) = self.last_ai_pos.read().ok().and_then(|g| *g) else {
            return false;
        };
        let Some((cur_x, cur_y)) = self.query_cursor_px() else {
            return false;
        };
        let dist = ((cur_x - last_x).powi(2) + (cur_y - last_y).powi(2)).sqrt();
        if dist > 48.0 {
            warn!(dist = dist.round(), "Human mouse takeover detected in X11 sandbox");
            true
        } else {
            false
        }
    }

    fn reset_mouse_takeover_baseline(&self) {
        if let Ok(mut g) = self.last_ai_pos.write() {
            *g = None;
        }
    }
}
