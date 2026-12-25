use crate::traits::{AppLauncher, DisplayOps};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use sordesk_protocol::{
    DiskTelemetry, GpuTelemetry, OpsActionResult, OpsTelemetry, PortalSummary, PrivacyState,
    RamTelemetry, VirtualDisplayStatus,
};
use std::collections::HashMap;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;
use windows_sys::Win32::System::Shutdown::LockWorkStation;
use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{mouse_event, MOUSEEVENTF_MOVE};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    SendMessageW, HWND_BROADCAST, SC_MONITORPOWER, WM_SYSCOMMAND,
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

impl AppLauncher for WindowsAppLauncher {
    fn desktop_env(&self) -> HashMap<String, String> {
        std::env::vars().collect()
    }

    fn open_app(&self, name: &str) -> Result<String> {
        let target = match name.trim().to_lowercase().as_str() {
            "chrome" | "浏览器" => "chrome",
            "edge" => "msedge",
            "vscode" | "code" => "code",
            "terminal" | "终端" => "wt",
            "files" | "文件" => "explorer",
            _ => name.trim(),
        };
        Command::new("cmd")
            .args(["/C", "start", "", target])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| anyhow!("启动失败 {name}: {e}"))?;
        Ok(format!("已启动 {target}"))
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
}
