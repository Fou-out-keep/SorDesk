use crate::keymap::key_to_win_vk;
use crate::traits::{prune_ui_elements, AppLauncher, DesktopController, DisplayOps};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use image::{imageops::FilterType, DynamicImage, RgbImage};
use serde_json::{json, Value};
use sordesk_protocol::{
    ActiveWindowInfo, DiskTelemetry, GpuTelemetry, OpsActionResult, OpsTelemetry, PortalSummary,
    PrivacyState, RamTelemetry, UiElement, VirtualDisplayStatus,
};
use std::collections::HashMap;
use std::io::Cursor;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex as StdMutex, RwLock as StdRwLock};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{BOOL, HWND, LPARAM, POINT, RECT};
use windows_sys::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits,
    ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, SRCCOPY,
};
use windows_sys::Win32::System::Shutdown::LockWorkStation;
use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};
use windows_sys::Win32::UI::HiDpi::{
    SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    mouse_event, IsWindowEnabled, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE,
    KEYBDINPUT, KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_WHEEL, MOUSEINPUT,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GetClassNameW, GetCursorPos, GetForegroundWindow, GetSystemMetrics,
    GetWindowRect, GetWindowTextW, IsWindowVisible, SendMessageW, HWND_BROADCAST, SC_MONITORPOWER,
    SM_CXSCREEN, SM_CYSCREEN, WM_SYSCOMMAND,
};

pub struct WindowsDisplayOps {
    privacy_on: AtomicBool,
}

impl Default for WindowsDisplayOps {
    fn default() -> Self {
        Self::new()
    }
}

impl WindowsDisplayOps {
    pub fn new() -> Self {
        Self {
            privacy_on: AtomicBool::new(false),
        }
    }

    fn read_ram() -> RamTelemetry {
        unsafe {
            let mut st: MEMORYSTATUSEX = std::mem::zeroed();
            st.dwLength = std::mem::size_of::<MEMORYSTATUSEX>() as u32;
            if GlobalMemoryStatusEx(&mut st) != 0 {
                let gib = 1024.0 * 1024.0 * 1024.0;
                let total = st.ullTotalPhys as f64 / gib;
                let used = (st.ullTotalPhys.saturating_sub(st.ullAvailPhys)) as f64 / gib;
                return RamTelemetry {
                    used_gib: (used * 10.0).round() / 10.0,
                    total_gib: (total * 10.0).round() / 10.0,
                    percent: st.dwMemoryLoad,
                };
            }
        }
        RamTelemetry {
            used_gib: 0.0,
            total_gib: 0.0,
            percent: 0,
        }
    }

    fn read_gpu() -> GpuTelemetry {
        if let Ok(out) = Command::new("nvidia-smi")
            .args([
                "--query-gpu=name,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ])
            .output()
        {
            if out.status.success() {
                if let Ok(s) = String::from_utf8(out.stdout) {
                    if let Some(first) = s.lines().next() {
                        let parts: Vec<&str> = first.split(',').map(str::trim).collect();
                        if parts.len() >= 4 {
                            let used = parts[1].parse::<f64>().unwrap_or(0.0) / 1024.0;
                            let total = parts[2].parse::<f64>().unwrap_or(0.0) / 1024.0;
                            let temp = parts[3].parse::<f64>().ok();
                            return GpuTelemetry {
                                available: true,
                                vendor: "NVIDIA".to_string(),
                                card: Some(parts[0].to_string()),
                                pool: Some("VRAM".to_string()),
                                used_gib: Some((used * 100.0).round() / 100.0),
                                total_gib: Some((total * 10.0).round() / 10.0),
                                vram_used_gib: None,
                                vram_total_gib: None,
                                temp_c: temp,
                            };
                        }
                    }
                }
            }
        }
        GpuTelemetry {
            available: false,
            vendor: "unknown".to_string(),
            card: None,
            pool: None,
            used_gib: None,
            total_gib: None,
            vram_used_gib: None,
            vram_total_gib: None,
            temp_c: None,
        }
    }
}

#[async_trait]
impl DisplayOps for WindowsDisplayOps {
    async fn get_privacy_state(&self) -> PrivacyState {
        PrivacyState {
            enabled: self.privacy_on.load(Ordering::Relaxed),
            backend: "win32-monitorpower".to_string(),
            supported: true,
        }
    }

    async fn set_privacy_screen(&self, enabled: bool) -> OpsActionResult {
        unsafe {
            let lparam: isize = if enabled { 2 } else { -1 };
            SendMessageW(
                HWND_BROADCAST,
                WM_SYSCOMMAND,
                SC_MONITORPOWER as usize,
                lparam,
            );
            if !enabled {
                mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0);
            }
        }
        self.privacy_on.store(enabled, Ordering::Relaxed);
        OpsActionResult {
            ok: true,
            enabled: Some(enabled),
            backend: Some("win32-monitorpower".to_string()),
            message: Some(
                if enabled {
                    "已开启本地隐私息屏（远程控制保持在线）"
                } else {
                    "已恢复本地显示器画面"
                }
                .to_string(),
            ),
            error: None,
        }
    }

    async fn lock_screen(&self) -> OpsActionResult {
        let ok = unsafe { LockWorkStation() != 0 };
        OpsActionResult {
            ok,
            enabled: None,
            backend: Some("win32-lockworkstation".to_string()),
            message: if ok {
                Some("已锁定 Windows 桌面".to_string())
            } else {
                None
            },
            error: if ok {
                None
            } else {
                Some("LockWorkStation 调用失败".to_string())
            },
        }
    }

    fn virtual_display_status(&self) -> VirtualDisplayStatus {
        let installed = Command::new("pnputil")
            .arg("/enum-drivers")
            .output()
            .ok()
            .and_then(|o| String::from_utf8(o.stdout).ok())
            .map(|s| {
                let l = s.to_lowercase();
                l.contains("rustdeskidd") || l.contains("amyuni") || l.contains("parsec")
            })
            .unwrap_or(false);
        VirtualDisplayStatus {
            platform: "windows".to_string(),
            driver: "RustDeskIddDriver / Amyuni IDD".to_string(),
            loaded: installed,
            available: true,
            active: installed,
            connected_outputs: vec![],
            virtual_outputs: vec![],
            setup_script: "scripts/setup_windows_virtual_display.ps1".to_string(),
            hint: "Windows 端已在远程工具栏内置虚拟显示器驱动，或运行 scripts/setup_windows_virtual_display.ps1 一键配置无头模式。".to_string(),
        }
    }

    async fn quick_telemetry(
        &self,
        portal: PortalSummary,
        llm_model: &str,
        asr_engine: &str,
    ) -> OpsTelemetry {
        let t0 = Instant::now();
        let gpu = Self::read_gpu();
        let ram = Self::read_ram();
        let disk = DiskTelemetry {
            used_gib: 0.0,
            total_gib: 0.0,
            free_gib: 0.0,
            percent: 0,
        };
        let privacy = self.get_privacy_state().await;
        let vdisp = self.virtual_display_status();
        let mut lines = vec!["SorDesk AI 主机状态 · Windows [Rust Native]".to_string()];
        if gpu.available {
            lines.push(format!(
                "• {} VRAM: {:.2} / {:.1} GiB",
                gpu.vendor,
                gpu.used_gib.unwrap_or(0.0),
                gpu.total_gib.unwrap_or(0.0)
            ));
        }
        lines.push(format!(
            "• 内存: {:.1} / {:.1} GiB ({}%)",
            ram.used_gib, ram.total_gib, ram.percent
        ));
        if !llm_model.is_empty() || !asr_engine.is_empty() {
            lines.push(format!("• AI 引擎: {llm_model} | {asr_engine}"));
        }
        OpsTelemetry {
            ok: true,
            platform: "windows".to_string(),
            hostname: std::env::var("COMPUTERNAME").unwrap_or_else(|_| "windows".to_string()),
            latency_ms: (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0,
            cpu_load1: None,
            gpu,
            ram,
            disk,
            portal,
            privacy,
            virtual_display: vdisp,
            summary: lines.join("\n"),
        }
    }
}

pub struct WindowsAppLauncher;

impl Default for WindowsAppLauncher {
    fn default() -> Self {
        Self::new()
    }
}

impl WindowsAppLauncher {
    pub fn new() -> Self {
        Self
    }
}

fn scan_windows_start_menu_shortcuts() -> Vec<(String, PathBuf)> {
    let mut roots = Vec::new();
    if let Ok(pd) = std::env::var("ProgramData") {
        roots.push(PathBuf::from(pd).join(r"Microsoft\Windows\Start Menu\Programs"));
    }
    if let Ok(ad) = std::env::var("APPDATA") {
        roots.push(PathBuf::from(ad).join(r"Microsoft\Windows\Start Menu\Programs"));
    }
    let mut out = Vec::new();
    let mut stack = roots;
    let mut visited = 0usize;
    while let Some(dir) = stack.pop() {
        if visited > 600 {
            break;
        }
        let Ok(rd) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in rd.flatten() {
            visited += 1;
            let p = entry.path();
            if p.is_dir() {
                stack.push(p);
            } else if p
                .extension()
                .and_then(|s| s.to_str())
                .map(|s| s.eq_ignore_ascii_case("lnk"))
                .unwrap_or(false)
            {
                if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
                    let clean = stem.trim().to_string();
                    if !clean.is_empty() && !clean.to_lowercase().contains("uninstall") {
                        out.push((clean, p));
                    }
                }
            }
        }
    }
    out
}

impl AppLauncher for WindowsAppLauncher {
    fn desktop_env(&self) -> HashMap<String, String> {
        std::env::vars().collect()
    }

    fn open_app(&self, name: &str) -> Result<String> {
        let trimmed = name.trim();
        let low = trimmed.to_lowercase();
        let builtin = match low.as_str() {
            "chrome" | "google" | "google-chrome" | "谷歌" | "谷歌浏览器" | "浏览器" => Some("chrome"),
            "edge" | "msedge" => Some("msedge"),
            "firefox" | "火狐" => Some("firefox"),
            "vscode" | "code" | "vs code" => Some("code"),
            "terminal" | "终端" => Some("wt"),
            "files" | "文件" | "文件管理器" | "资源管理器" => Some("explorer"),
            "画图" | "画板" | "绘图" | "白板" | "paint" | "mspaint" => Some("mspaint"),
            "计算器" | "calc" | "calculator" => Some("calc"),
            "记事本" | "文本编辑器" | "notepad" => Some("notepad"),
            "设置" | "系统设置" | "settings" => Some("ms-settings:"),
            _ => None,
        };
        if let Some(target) = builtin {
            Command::new("cmd")
                .args(["/C", "start", "", target])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| anyhow!("启动失败 {trimmed}: {e}"))?;
            return Ok(format!("已启动 {target}"));
        }

        // Universal Start Menu `.lnk` shortcut discovery (WeChat, Feishu, Obsidian, Krita, GIMP, etc.)
        let shortcuts = scan_windows_start_menu_shortcuts();
        let matched = shortcuts
            .iter()
            .find(|(n, _)| n.eq_ignore_ascii_case(trimmed))
            .or_else(|| {
                shortcuts
                    .iter()
                    .find(|(n, _)| n.to_lowercase().contains(&low))
            });
        if let Some((label, lnk)) = matched {
            let lnk_str = lnk.to_string_lossy().to_string();
            Command::new("cmd")
                .args(["/C", "start", "", &lnk_str])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| anyhow!("启动失败 {label}: {e}"))?;
            return Ok(format!("已启动 {label}"));
        }

        Command::new("cmd")
            .args(["/C", "start", "", trimmed])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| anyhow!("启动失败 {trimmed}: {e}"))?;
        Ok(format!("已启动 {trimmed}"))
    }

    fn list_installed_apps(&self) -> Vec<String> {
        let mut apps: Vec<String> = vec![
            "mspaint (画图)".into(),
            "calc (计算器)".into(),
            "notepad (记事本)".into(),
            "explorer (文件资源管理器)".into(),
            "wt (Windows Terminal)".into(),
        ];
        for (name, _) in scan_windows_start_menu_shortcuts() {
            apps.push(name);
        }
        apps.sort();
        apps.dedup();
        apps
    }

    fn open_vscode(&self, path: Option<&str>) -> Result<String> {
        let mut cmd = Command::new("cmd");
        cmd.args(["/C", "code"]);
        if let Some(p) = path {
            if !p.trim().is_empty() {
                cmd.arg(p.trim());
            }
        }
        cmd.spawn()?;
        Ok("已启动 VSCode".to_string())
    }

    fn open_url(&self, url: &str, browser: Option<&str>) -> Result<String> {
        let target = if url.starts_with("http://") || url.starts_with("https://") {
            url.to_string()
        } else {
            format!("https://{url}")
        };
        let mut cmd = Command::new("cmd");
        match browser.map(|b| b.trim().to_lowercase()).as_deref() {
            Some("chrome" | "google" | "google-chrome" | "谷歌" | "谷歌浏览器") => {
                cmd.args(["/C", "start", "", "chrome", &target]);
            }
            Some("edge" | "msedge") => {
                cmd.args(["/C", "start", "", "msedge", &target]);
            }
            _ => {
                cmd.args(["/C", "start", "", &target]);
            }
        }
        cmd.stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()?;
        Ok(format!("已在浏览器打开 {target}"))
    }
}

/// Native Win32 Desktop Controller (GDI screen capture + SendInput injection + arboard clipboard + physical mouse yield).
pub struct WindowsDesktopController {
    active: Arc<AtomicBool>,
    seq: Arc<AtomicU64>,
    frame: Arc<StdRwLock<(Vec<u8>, u32, u32)>>,
    clip_lock: StdMutex<()>,
    last_ai_pos: StdRwLock<Option<(i32, i32)>>,
}

impl Default for WindowsDesktopController {
    fn default() -> Self {
        Self::new()
    }
}

impl WindowsDesktopController {
    pub fn new() -> Self {
        unsafe {
            let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        }
        Self {
            active: Arc::new(AtomicBool::new(false)),
            seq: Arc::new(AtomicU64::new(0)),
            frame: Arc::new(StdRwLock::new((Vec::new(), 1920, 1080))),
            clip_lock: StdMutex::new(()),
            last_ai_pos: StdRwLock::new(None),
        }
    }

    fn query_cursor_px() -> Option<(i32, i32)> {
        unsafe {
            let mut pt = POINT { x: 0, y: 0 };
            if GetCursorPos(&mut pt) != 0 {
                Some((pt.x, pt.y))
            } else {
                None
            }
        }
    }

    fn record_ai_cursor(&self, px: i32, py: i32) {
        if let Ok(mut g) = self.last_ai_pos.write() {
            *g = Some((px, py));
        }
    }

    fn capture_once_jpeg() -> Option<(Vec<u8>, u32, u32)> {
        unsafe {
            let w = GetSystemMetrics(SM_CXSCREEN);
            let h = GetSystemMetrics(SM_CYSCREEN);
            if w <= 0 || h <= 0 {
                return None;
            }
            let hdc_screen = GetDC(std::ptr::null_mut());
            if hdc_screen.is_null() {
                return None;
            }
            let hdc_mem = CreateCompatibleDC(hdc_screen);
            let hbm = CreateCompatibleBitmap(hdc_screen, w, h);
            let old = SelectObject(hdc_mem, hbm as _);
            let ok = BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, 0, 0, SRCCOPY) != 0;

            let mut bgra = vec![0u8; (w as usize) * (h as usize) * 4];
            if ok {
                let mut bi: BITMAPINFO = std::mem::zeroed();
                bi.bmiHeader.biSize = std::mem::size_of::<BITMAPINFOHEADER>() as u32;
                bi.bmiHeader.biWidth = w;
                bi.bmiHeader.biHeight = -h; // top-down DIB
                bi.bmiHeader.biPlanes = 1;
                bi.bmiHeader.biBitCount = 32;
                bi.bmiHeader.biCompression = BI_RGB;
                GetDIBits(
                    hdc_mem,
                    hbm,
                    0,
                    h as u32,
                    bgra.as_mut_ptr() as *mut _,
                    &mut bi,
                    DIB_RGB_COLORS,
                );
            }
            SelectObject(hdc_mem, old);
            DeleteObject(hbm as _);
            DeleteDC(hdc_mem);
            ReleaseDC(std::ptr::null_mut(), hdc_screen);

            if !ok {
                return None;
            }

            let mut rgb = Vec::with_capacity((w as usize) * (h as usize) * 3);
            for px in bgra.chunks_exact(4) {
                rgb.push(px[2]);
                rgb.push(px[1]);
                rgb.push(px[0]);
            }
            let img = RgbImage::from_raw(w as u32, h as u32, rgb)?;
            let mut dyn_img = DynamicImage::ImageRgb8(img);
            // Preserve native sharpness up to 1920px wide so PP-OCRv6 and 1:1 ui_zoom stay crisp!
            if w > 1920 {
                let nh = ((h as f64) * (1920.0 / w as f64)).round().max(1.0) as u32;
                dyn_img = dyn_img.resize_exact(1920, nh, FilterType::Triangle);
            }
            let mut cur = Cursor::new(Vec::new());
            let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut cur, 80);
            enc.encode_image(&dyn_img).ok()?;
            Some((cur.into_inner(), w as u32, h as u32))
        }
    }

    fn send_mouse(dx: i32, dy: i32, data: u32, flags: u32) {
        unsafe {
            let inp = INPUT {
                r#type: INPUT_MOUSE,
                Anonymous: INPUT_0 {
                    mi: MOUSEINPUT {
                        dx,
                        dy,
                        mouseData: data,
                        dwFlags: flags,
                        time: 0,
                        dwExtraInfo: 0,
                    },
                },
            };
            SendInput(1, &inp, std::mem::size_of::<INPUT>() as i32);
        }
    }

    fn send_vk(vk: u16, up: bool) {
        let mut flags = if up { KEYEVENTF_KEYUP } else { 0 };
        if matches!(
            vk,
            0x21 | 0x22 | 0x23 | 0x24 | 0x25 | 0x26 | 0x27 | 0x28 | 0x2D | 0x2E | 0x5B
        ) {
            flags |= KEYEVENTF_EXTENDEDKEY;
        }
        unsafe {
            let inp = INPUT {
                r#type: INPUT_KEYBOARD,
                Anonymous: INPUT_0 {
                    ki: KEYBDINPUT {
                        wVk: vk,
                        wScan: 0,
                        dwFlags: flags,
                        time: 0,
                        dwExtraInfo: 0,
                    },
                },
            };
            SendInput(1, &inp, std::mem::size_of::<INPUT>() as i32);
        }
    }
}

#[async_trait]
impl DesktopController for WindowsDesktopController {
    async fn start(&self, _force_reprompt: bool) -> Result<Value> {
        if !self.active.swap(true, Ordering::SeqCst) {
            let active = self.active.clone();
            let seq = self.seq.clone();
            let frame = self.frame.clone();
            std::thread::spawn(move || {
                while active.load(Ordering::Relaxed) {
                    if let Some((jpeg, w, h)) = Self::capture_once_jpeg() {
                        if let Ok(mut g) = frame.write() {
                            *g = (jpeg, w, h);
                        }
                        seq.fetch_add(1, Ordering::Relaxed);
                    }
                    std::thread::sleep(Duration::from_millis(120));
                }
            });
        }
        Ok(self.status_json())
    }

    async fn stop(&self) -> Result<Value> {
        self.active.store(false, Ordering::SeqCst);
        Ok(self.status_json())
    }

    fn status(&self) -> PortalSummary {
        let (_, w, h) = self.frame.read().map(|g| ((), g.1, g.2)).unwrap_or(((), 1920, 1080));
        let act = self.active.load(Ordering::Relaxed);
        PortalSummary {
            active: act,
            width: w,
            height: h,
            state: if act { "active" } else { "idle" }.to_string(),
        }
    }

    fn status_json(&self) -> Value {
        let s = self.status();
        json!({
            "state": s.state,
            "active": s.active,
            "engine": "rust_win32_gdi_sendinput",
            "width": s.width,
            "height": s.height,
            "frame_seq": self.seq.load(Ordering::Relaxed),
            "fps": 8,
            "needs_reauth": false,
        })
    }

    fn latest_frame(&self) -> Option<(Vec<u8>, u64, u32, u32)> {
        let g = self.frame.read().ok()?;
        if !g.0.is_empty() {
            return Some((g.0.clone(), self.seq.load(Ordering::Relaxed), g.1, g.2));
        }
        drop(g);
        let (jpeg, w, h) = Self::capture_once_jpeg()?;
        Some((jpeg, 1, w, h))
    }

    async fn move_mouse_norm(&self, nx: f64, ny: f64) -> Result<(f64, f64)> {
        let cx = nx.clamp(0.0, 1.0);
        let cy = ny.clamp(0.0, 1.0);
        let dx = (cx * 65535.0).round() as i32;
        let dy = (cy * 65535.0).round() as i32;
        Self::send_mouse(dx, dy, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE);
        let s = self.status();
        let px = cx * s.width as f64;
        let py = cy * s.height as f64;
        self.record_ai_cursor(px.round() as i32, py.round() as i32);
        Ok((px, py))
    }

    async fn click_norm(&self, nx: f64, ny: f64, button: &str, clicks: u32) -> Result<(f64, f64)> {
        let pos = self.move_mouse_norm(nx, ny).await?;
        let (down, up) = match button.trim().to_lowercase().as_str() {
            "right" => (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle" => (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
            _ => (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        };
        for i in 0..clicks.clamp(1, 3) {
            Self::send_mouse(0, 0, 0, down);
            tokio::time::sleep(Duration::from_millis(24)).await;
            Self::send_mouse(0, 0, 0, up);
            if i + 1 < clicks {
                tokio::time::sleep(Duration::from_millis(55)).await;
            }
        }
        Ok(pos)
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
        let (down, up) = match button.trim().to_lowercase().as_str() {
            "right" => (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            _ => (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        };
        self.move_mouse_norm(x1, y1).await?;
        Self::send_mouse(0, 0, 0, down);
        let steps = 12u64;
        let step_ms = (duration_ms / steps).clamp(8, 40);
        for i in 1..=steps {
            let t = i as f64 / steps as f64;
            let _ = self
                .move_mouse_norm(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
                .await;
            tokio::time::sleep(Duration::from_millis(step_ms)).await;
        }
        Self::send_mouse(0, 0, 0, up);
        Ok(())
    }

    async fn draw_paths(
        &self,
        strokes: &[Vec<(f64, f64)>],
        step_ms: u64,
        cancel: &std::sync::atomic::AtomicBool,
    ) -> Result<usize> {
        let mut completed = 0usize;
        let pause = Duration::from_millis(step_ms.clamp(5, 30));
        for stroke in strokes {
            if cancel.load(std::sync::atomic::Ordering::SeqCst) || self.check_human_mouse_takeover() {
                break;
            }
            if stroke.len() < 2 {
                continue;
            }
            self.move_mouse_norm(stroke[0].0, stroke[0].1).await?;
            tokio::time::sleep(Duration::from_millis(12)).await;
            Self::send_mouse(0, 0, 0, MOUSEEVENTF_LEFTDOWN);
            for &(nx, ny) in &stroke[1..] {
                if cancel.load(std::sync::atomic::Ordering::SeqCst) {
                    break;
                }
                let _ = self.move_mouse_norm(nx, ny).await;
                tokio::time::sleep(pause).await;
            }
            Self::send_mouse(0, 0, 0, MOUSEEVENTF_LEFTUP);
            if cancel.load(std::sync::atomic::Ordering::SeqCst) || self.check_human_mouse_takeover() {
                break;
            }
            completed += 1;
            tokio::time::sleep(Duration::from_millis(16)).await;
        }
        Ok(completed)
    }

    async fn scroll_at_norm(&self, nx: f64, ny: f64, dx: f64, dy: f64) -> Result<(f64, f64)> {
        let pos = self.move_mouse_norm(nx, ny).await?;
        if dy.abs() >= 0.01 {
            // Win32 WHEEL_DELTA = 120; positive dy = scroll down -> negative wheel delta
            let delta = (-(dy * 120.0).round() as i32) as u32;
            Self::send_mouse(0, 0, delta, MOUSEEVENTF_WHEEL);
        }
        if dx.abs() >= 0.01 {
            let delta = ((dx * 120.0).round() as i32) as u32;
            Self::send_mouse(0, 0, delta, MOUSEEVENTF_HWHEEL);
        }
        Ok(pos)
    }

    async fn tap_key(&self, key: &str) -> Result<()> {
        if let Some(vk) = key_to_win_vk(key) {
            Self::send_vk(vk, false);
            tokio::time::sleep(Duration::from_millis(18)).await;
            Self::send_vk(vk, true);
        }
        Ok(())
    }

    async fn press_combo(&self, keys: &[String]) -> Result<()> {
        let vks: Vec<u16> = keys.iter().filter_map(|k| key_to_win_vk(k)).collect();
        for &vk in &vks {
            Self::send_vk(vk, false);
            tokio::time::sleep(Duration::from_millis(18)).await;
        }
        for &vk in vks.iter().rev() {
            Self::send_vk(vk, true);
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
        Ok(())
    }

    async fn type_text(&self, text: &str) -> Result<()> {
        for u in text.encode_utf16() {
            unsafe {
                let down = INPUT {
                    r#type: INPUT_KEYBOARD,
                    Anonymous: INPUT_0 {
                        ki: KEYBDINPUT {
                            wVk: 0,
                            wScan: u,
                            dwFlags: KEYEVENTF_UNICODE,
                            time: 0,
                            dwExtraInfo: 0,
                        },
                    },
                };
                let up = INPUT {
                    r#type: INPUT_KEYBOARD,
                    Anonymous: INPUT_0 {
                        ki: KEYBDINPUT {
                            wVk: 0,
                            wScan: u,
                            dwFlags: KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                            time: 0,
                            dwExtraInfo: 0,
                        },
                    },
                };
                SendInput(1, &down, std::mem::size_of::<INPUT>() as i32);
                SendInput(1, &up, std::mem::size_of::<INPUT>() as i32);
            }
        }
        Ok(())
    }

    async fn paste_text(&self, text: &str, _terminal_mode: bool, press_enter: bool) -> Result<bool> {
        if self.set_clipboard(text).is_ok() {
            tokio::time::sleep(Duration::from_millis(40)).await;
            self.press_combo(&["ctrl".into(), "v".into()]).await?;
        } else {
            self.type_text(text).await?;
        }
        if press_enter {
            tokio::time::sleep(Duration::from_millis(40)).await;
            self.tap_key("Return").await?;
        }
        Ok(true)
    }

    fn get_clipboard(&self) -> Result<String> {
        let _g = self.clip_lock.lock().map_err(|_| anyhow!("clip lock"))?;
        let mut cb = arboard::Clipboard::new()?;
        Ok(cb.get_text().unwrap_or_default())
    }

    fn set_clipboard(&self, text: &str) -> Result<()> {
        let _g = self.clip_lock.lock().map_err(|_| anyhow!("clip lock"))?;
        let mut cb = arboard::Clipboard::new()?;
        cb.set_text(text.to_string())?;
        Ok(())
    }

    fn active_window(&self) -> ActiveWindowInfo {
        unsafe {
            let hwnd = GetForegroundWindow();
            if hwnd.is_null() {
                return ActiveWindowInfo::default();
            }
            let mut buf = [0u16; 256];
            let n = GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32);
            let title = if n > 0 {
                String::from_utf16_lossy(&buf[..n as usize])
            } else {
                String::new()
            };
            let mut cls = [0u16; 128];
            let cn = GetClassNameW(hwnd, cls.as_mut_ptr(), cls.len() as i32);
            let app = if cn > 0 {
                String::from_utf16_lossy(&cls[..cn as usize])
            } else {
                String::new()
            };
            ActiveWindowInfo {
                app,
                title: title.clone(),
                summary: title,
            }
        }
    }

    /// UFO²-inspired Tier-0 Windows foreground control tree probe (<15ms, zero external deps).
    async fn inspect_ui_elements(&self) -> Vec<UiElement> {
        tokio::task::spawn_blocking(|| {
            struct Collector {
                sw: f64,
                sh: f64,
                items: Vec<UiElement>,
            }
            unsafe extern "system" fn enum_cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
                let col = &mut *(lparam as *mut Collector);
                if col.items.len() >= 180 {
                    return 0;
                }
                if IsWindowVisible(hwnd) == 0 || IsWindowEnabled(hwnd) == 0 {
                    return 1;
                }
                let mut rect: RECT = std::mem::zeroed();
                if GetWindowRect(hwnd, &mut rect) == 0 {
                    return 1;
                }
                let w = (rect.right - rect.left) as f64;
                let h = (rect.bottom - rect.top) as f64;
                if w < 6.0 || h < 6.0 {
                    return 1;
                }
                let mut tbuf = [0u16; 128];
                let tn = GetWindowTextW(hwnd, tbuf.as_mut_ptr(), tbuf.len() as i32);
                let name = if tn > 0 {
                    String::from_utf16_lossy(&tbuf[..tn as usize]).trim().to_string()
                } else {
                    String::new()
                };
                let mut cbuf = [0u16; 64];
                let cn = GetClassNameW(hwnd, cbuf.as_mut_ptr(), cbuf.len() as i32);
                let role = if cn > 0 {
                    String::from_utf16_lossy(&cbuf[..cn as usize]).trim().to_string()
                } else {
                    "control".to_string()
                };
                if name.is_empty() && !matches!(role.to_lowercase().as_str(), "edit" | "richedit" | "button" | "combobox") {
                    return 1;
                }
                col.items.push(UiElement {
                    id: col.items.len(),
                    role,
                    name,
                    nx: ((rect.left as f64 + w * 0.5) / col.sw).clamp(0.0, 1.0),
                    ny: ((rect.top as f64 + h * 0.5) / col.sh).clamp(0.0, 1.0),
                    bw: (w / col.sw).clamp(0.0, 1.0),
                    bh: (h / col.sh).clamp(0.0, 1.0),
                    source: "win_uia".to_string(),
                    is_new: false,
                });
                1
            }

            unsafe {
                let fg = GetForegroundWindow();
                if fg.is_null() {
                    return Vec::new();
                }
                let sw = GetSystemMetrics(SM_CXSCREEN).max(1) as f64;
                let sh = GetSystemMetrics(SM_CYSCREEN).max(1) as f64;
                let mut col = Collector {
                    sw,
                    sh,
                    items: Vec::new(),
                };
                EnumChildWindows(fg, Some(enum_cb), (&mut col as *mut Collector) as LPARAM);
                prune_ui_elements(col.items, 55)
            }
        })
        .await
        .unwrap_or_default()
    }

    fn check_human_mouse_takeover(&self) -> bool {
        let Some((last_x, last_y)) = self.last_ai_pos.read().ok().and_then(|g| *g) else {
            return false;
        };
        let Some((cur_x, cur_y)) = Self::query_cursor_px() else {
            return false;
        };
        let dist = (((cur_x - last_x) as f64).powi(2) + ((cur_y - last_y) as f64).powi(2)).sqrt();
        dist > 56.0
    }

    fn reset_mouse_takeover_baseline(&self) {
        if let Ok(mut g) = self.last_ai_pos.write() {
            *g = None;
        }
    }
}
