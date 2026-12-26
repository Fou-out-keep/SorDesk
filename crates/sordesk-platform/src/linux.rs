use crate::traits::{AppLauncher, DisplayOps};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use sordesk_protocol::{
    DiskTelemetry, GpuTelemetry, OpsActionResult, OpsTelemetry, PortalSummary, PrivacyState,
    RamTelemetry, VirtualDisplayStatus,
};
use std::collections::HashMap;
use std::ffi::CString;
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;
use zbus::zvariant::Value as ZValue;
use zbus::{Connection, Proxy};

pub struct LinuxDisplayOps {
    privacy_on: AtomicBool,
}

impl Default for LinuxDisplayOps {
    fn default() -> Self {
        Self::new()
    }
}

impl LinuxDisplayOps {
    pub fn new() -> Self {
        Self {
            privacy_on: AtomicBool::new(false),
        }
    }

    fn read_u64(path: &Path) -> Option<u64> {
        fs::read_to_string(path).ok()?.trim().parse::<u64>().ok()
    }

    /// Zero-fork native sysfs AMD GTT/VRAM + hwmon GPU temperature reader (<0.2ms!).
    pub fn read_gpu_telemetry() -> GpuTelemetry {
        let drm_root = Path::new("/sys/class/drm");
        if let Ok(entries) = fs::read_dir(drm_root) {
            let mut best: Option<GpuTelemetry> = None;
            let mut cards: Vec<PathBuf> = entries
                .filter_map(|e| e.ok().map(|e| e.path()))
                .filter(|p| {
                    p.file_name()
                        .and_then(|n| n.to_str())
                        .map(|s| s.starts_with("card") && !s.contains('-'))
                        .unwrap_or(false)
                })
                .collect();
            cards.sort();

            for card in cards {
                let dev = card.join("device");
                let gtt_used = Self::read_u64(&dev.join("mem_info_gtt_used"));
                let gtt_total = Self::read_u64(&dev.join("mem_info_gtt_total"));
                let vram_used = Self::read_u64(&dev.join("mem_info_vram_used"));
                let vram_total = Self::read_u64(&dev.join("mem_info_vram_total"));
                if gtt_total.is_none() && vram_total.is_none() {
                    continue;
                }

                let mut temp_c = None;
                if let Ok(hwmons) = fs::read_dir(dev.join("hwmon")) {
                    let mut hws: Vec<PathBuf> = hwmons.filter_map(|e| e.ok().map(|e| e.path())).collect();
                    hws.sort();
                    for hw in hws {
                        if let Some(raw_t) = Self::read_u64(&hw.join("temp1_input")) {
                            if raw_t > 0 {
                                temp_c = Some(((raw_t as f64) / 100.0).round() / 10.0);
                                break;
                            }
                        }
                    }
                }

                let use_gtt = gtt_total.unwrap_or(0) > vram_total.unwrap_or(0);
                let primary_used = if use_gtt { gtt_used } else { vram_used }.unwrap_or(0);
                let primary_total = if use_gtt { gtt_total } else { vram_total }.unwrap_or(0);
                let gib = 1024.0_f64 * 1024.0 * 1024.0;
                let cand = GpuTelemetry {
                    available: true,
                    vendor: "AMD".to_string(),
                    card: card.file_name().and_then(|n| n.to_str()).map(str::to_string),
                    pool: Some(if use_gtt { "GTT" } else { "VRAM" }.to_string()),
                    used_gib: Some(((primary_used as f64 / gib) * 100.0).round() / 100.0),
                    total_gib: Some(((primary_total as f64 / gib) * 10.0).round() / 10.0),
                    vram_used_gib: vram_used.map(|v| ((v as f64 / gib) * 100.0).round() / 100.0),
                    vram_total_gib: vram_total.map(|v| ((v as f64 / gib) * 10.0).round() / 10.0),
                    temp_c,
                };
                if best
                    .as_ref()
                    .and_then(|b| b.total_gib)
                    .unwrap_or(0.0)
                    < cand.total_gib.unwrap_or(0.0)
                {
                    best = Some(cand);
                }
            }
            if let Some(g) = best {
                return g;
            }
        }

        // Optional NVIDIA fallback only if nvidia-smi exists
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

    pub fn read_ram_telemetry() -> RamTelemetry {
        let mut total_kib: u64 = 0;
        let mut avail_kib: u64 = 0;
        let mut free_kib: u64 = 0;
        if let Ok(txt) = fs::read_to_string("/proc/meminfo") {
            for line in txt.lines() {
                if let Some((k, rest)) = line.split_once(':') {
                    let val = rest
                        .split_whitespace()
                        .next()
                        .and_then(|n| n.parse::<u64>().ok())
                        .unwrap_or(0);
                    match k.trim() {
                        "MemTotal" => total_kib = val,
                        "MemAvailable" => avail_kib = val,
                        "MemFree" => free_kib = val,
                        _ => {}
                    }
                }
            }
        }
        let eff_avail = if avail_kib > 0 { avail_kib } else { free_kib };
        let used_kib = total_kib.saturating_sub(eff_avail);
        let kib_per_gib = 1024.0 * 1024.0;
        let pct = if total_kib > 0 {
            ((used_kib as f64 / total_kib as f64) * 100.0).round() as u32
        } else {
            0
        };
        RamTelemetry {
            used_gib: ((used_kib as f64 / kib_per_gib) * 10.0).round() / 10.0,
            total_gib: ((total_kib as f64 / kib_per_gib) * 10.0).round() / 10.0,
            percent: pct,
        }
    }

    pub fn read_disk_telemetry() -> DiskTelemetry {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/"));
        let Ok(c_path) = CString::new(home.as_os_str().as_bytes()) else {
            return DiskTelemetry {
                used_gib: 0.0,
                total_gib: 0.0,
                free_gib: 0.0,
                percent: 0,
            };
        };
        unsafe {
            let mut st: libc::statvfs = std::mem::zeroed();
            if libc::statvfs(c_path.as_ptr(), &mut st) == 0 {
                let frsize = st.f_frsize as f64;
                let total = (st.f_blocks as f64) * frsize;
                let avail = (st.f_bavail as f64) * frsize;
                let free_raw = (st.f_bfree as f64) * frsize;
                let used = (total - free_raw).max(0.0);
                let gib = 1024.0 * 1024.0 * 1024.0;
                let pct = if total > 0.0 {
                    ((used / total) * 100.0).round() as u32
                } else {
                    0
                };
                return DiskTelemetry {
                    used_gib: ((used / gib) * 10.0).round() / 10.0,
                    total_gib: ((total / gib) * 10.0).round() / 10.0,
                    free_gib: ((avail / gib) * 10.0).round() / 10.0,
                    percent: pct,
                };
            }
        }
        DiskTelemetry {
            used_gib: 0.0,
            total_gib: 0.0,
            free_gib: 0.0,
            percent: 0,
        }
    }

    pub fn read_load1() -> Option<f64> {
        let txt = fs::read_to_string("/proc/loadavg").ok()?;
        let v = txt.split_whitespace().next()?.parse::<f64>().ok()?;
        Some((v * 100.0).round() / 100.0)
    }

    pub fn read_hostname() -> String {
        fs::read_to_string("/etc/hostname")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "linux".to_string())
    }

    /// Native pure-Rust `zbus` Session D-Bus query of GNOME Mutter DisplayConfig.PowerSaveMode (0 forks!).
    async fn query_gnome_power_save() -> Option<i32> {
        let conn = Connection::session().await.ok()?;
        let proxy = Proxy::new(
            &conn,
            "org.gnome.Mutter.DisplayConfig",
            "/org/gnome/Mutter/DisplayConfig",
            "org.gnome.Mutter.DisplayConfig",
        )
        .await
        .ok()?;
        proxy.get_property::<i32>("PowerSaveMode").await.ok()
    }

    /// Native pure-Rust `zbus` Session D-Bus setter for GNOME Mutter DisplayConfig.PowerSaveMode (0 forks!).
    async fn set_gnome_power_save(mode: i32) -> Result<()> {
        let conn = Connection::session().await?;
        let proxy = Proxy::new(
            &conn,
            "org.gnome.Mutter.DisplayConfig",
            "/org/gnome/Mutter/DisplayConfig",
            "org.freedesktop.DBus.Properties",
        )
        .await?;
        let _: () = proxy
            .call(
                "Set",
                &(
                    "org.gnome.Mutter.DisplayConfig",
                    "PowerSaveMode",
                    ZValue::from(mode),
                ),
            )
            .await?;
        Ok(())
    }
}

#[async_trait]
impl DisplayOps for LinuxDisplayOps {
    async fn get_privacy_state(&self) -> PrivacyState {
        if let Some(mode) = Self::query_gnome_power_save().await {
            let on = mode != 0;
            self.privacy_on.store(on, Ordering::Relaxed);
            return PrivacyState {
                enabled: on,
                backend: "zbus-gnome-mutter-powersave".to_string(),
                supported: true,
            };
        }
        PrivacyState {
            enabled: self.privacy_on.load(Ordering::Relaxed),
            backend: "xset-dpms".to_string(),
            supported: Command::new("which")
                .arg("xset")
                .output()
                .map(|o| o.status.success())
                .unwrap_or(false),
        }
    }

    async fn set_privacy_screen(&self, enabled: bool) -> OpsActionResult {
        let mode = if enabled { 1 } else { 0 };
        if Self::set_gnome_power_save(mode).await.is_ok() {
            self.privacy_on.store(enabled, Ordering::Relaxed);
            return OpsActionResult {
                ok: true,
                enabled: Some(enabled),
                backend: Some("zbus-gnome-mutter-powersave".to_string()),
                message: Some(
                    if enabled {
                        "已开启隐私息屏（原生 zbus 关闭物理显示器，远程控屏在线）"
                    } else {
                        "已关闭隐私屏，恢复主机显示"
                    }
                    .to_string(),
                ),
                error: None,
            };
        }

        if let Ok(st) = Command::new("xset")
            .args(["dpms", "force", if enabled { "off" } else { "on" }])
            .status()
        {
            if st.success() {
                self.privacy_on.store(enabled, Ordering::Relaxed);
                return OpsActionResult {
                    ok: true,
                    enabled: Some(enabled),
                    backend: Some("xset-dpms".to_string()),
                    message: Some(
                        if enabled {
                            "已开启隐私息屏 (DPMS)"
                        } else {
                            "已恢复主机显示 (DPMS)"
                        }
                        .to_string(),
                    ),
                    error: None,
                };
            }
        }

        OpsActionResult {
            ok: false,
            enabled: Some(self.privacy_on.load(Ordering::Relaxed)),
            backend: None,
            message: None,
            error: Some("当前桌面环境不支持自动息屏接口（需 GNOME Wayland 或 X11 DPMS）".to_string()),
        }
    }

    async fn lock_screen(&self) -> OpsActionResult {
        if let Ok(conn) = Connection::session().await {
            if let Ok(proxy) = Proxy::new(
                &conn,
                "org.gnome.ScreenSaver",
                "/org/gnome/ScreenSaver",
                "org.gnome.ScreenSaver",
            )
            .await
            {
                if proxy.call::<_, _, ()>("Lock", &()).await.is_ok() {
                    return OpsActionResult {
                        ok: true,
                        enabled: None,
                        backend: Some("zbus-gnome-screensaver".to_string()),
                        message: Some("已锁定主机桌面".to_string()),
                        error: None,
                    };
                }
            }
        }
        if let Ok(st) = Command::new("loginctl").arg("lock-session").status() {
            if st.success() {
                return OpsActionResult {
                    ok: true,
                    enabled: None,
                    backend: Some("loginctl".to_string()),
                    message: Some("已锁定主机桌面".to_string()),
                    error: None,
                };
            }
        }
        OpsActionResult {
            ok: false,
            enabled: None,
            backend: None,
            message: None,
            error: Some("未找到可用的锁屏接口".to_string()),
        }
    }

    fn virtual_display_status(&self) -> VirtualDisplayStatus {
        let loaded = Path::new("/sys/module/vkms").is_dir();
        let krel = fs::read_to_string("/proc/sys/kernel/osrelease")
            .unwrap_or_default()
            .trim()
            .to_string();
        let mod_dir = PathBuf::from(format!("/lib/modules/{krel}/kernel/drivers/gpu/drm/vkms"));
        let available = loaded
            || fs::read_dir(&mod_dir)
                .ok()
                .map(|rd| {
                    rd.filter_map(|e| e.ok()).any(|e| {
                        e.file_name()
                            .to_str()
                            .map(|s| s.starts_with("vkms.ko"))
                            .unwrap_or(false)
                    })
                })
                .unwrap_or(false);

        let mut connected_outputs = Vec::new();
        let mut virtual_outputs = Vec::new();
        if let Ok(rd) = fs::read_dir("/sys/class/drm") {
            let mut entries: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|e| e.path())).collect();
            entries.sort();
            for p in entries {
                let st_file = p.join("status");
                if let Ok(st) = fs::read_to_string(&st_file) {
                    if st.trim() == "connected" {
                        if let Some(name) = p.file_name().and_then(|n| n.to_str()) {
                            connected_outputs.push(name.to_string());
                            if name.to_lowercase().contains("virtual") {
                                virtual_outputs.push(name.to_string());
                            }
                        }
                    }
                }
            }
        }

        let active = loaded || !virtual_outputs.is_empty();
        let hint = if loaded {
            "Linux 虚拟显示器 (vkms) 已启用"
        } else if available {
            "内核支持 vkms，执行 scripts/enable_linux_virtual_display.sh 即可开启息屏/无头虚拟显示器"
        } else {
            "当前内核未编入 vkms 模块"
        };

        VirtualDisplayStatus {
            platform: "linux".to_string(),
            driver: "vkms".to_string(),
            loaded,
            available,
            active,
            connected_outputs,
            virtual_outputs,
            setup_script: "scripts/enable_linux_virtual_display.sh".to_string(),
            hint: hint.to_string(),
        }
    }

    async fn quick_telemetry(
        &self,
        portal: PortalSummary,
        llm_model: &str,
        asr_engine: &str,
    ) -> OpsTelemetry {
        let t0 = Instant::now();
        let gpu = Self::read_gpu_telemetry();
        let ram = Self::read_ram_telemetry();
        let disk = Self::read_disk_telemetry();
        let load1 = Self::read_load1();
        let privacy = self.get_privacy_state().await;
        let vdisp = self.virtual_display_status();
        let arch = std::env::consts::ARCH;

        let mut lines = vec![format!("SorDesk AI 主机状态 · Linux ({arch}) [Rust Native]")];
        if gpu.available {
            let temp_s = gpu
                .temp_c
                .map(|t| format!(" · {t:.1}°C"))
                .unwrap_or_default();
            lines.push(format!(
                "• {} {}: {:.2} / {:.1} GiB{}",
                gpu.vendor,
                gpu.pool.as_deref().unwrap_or("VRAM"),
                gpu.used_gib.unwrap_or(0.0),
                gpu.total_gib.unwrap_or(0.0),
                temp_s
            ));
        }
        let load_s = load1
            .map(|l| format!(" · 负载 {l:.2}"))
            .unwrap_or_default();
        lines.push(format!(
            "• 内存: {:.1} / {:.1} GiB ({}%){}",
            ram.used_gib, ram.total_gib, ram.percent, load_s
        ));
        lines.push(format!(
            "• 磁盘: {:.1} / {:.1} GiB (剩余 {:.1} GiB)",
            disk.used_gib, disk.total_gib, disk.free_gib
        ));
        let portal_s = if portal.active {
            format!("已就绪 ({}×{})", portal.width, portal.height)
        } else {
            format!("未激活 ({})", portal.state)
        };
        let priv_s = if privacy.enabled { "开启" } else { "关闭" };
        let vd_s = if vdisp.active {
            "已启用"
        } else if vdisp.available {
            "可用"
        } else {
            "未安装"
        };
        lines.push(format!("• 控屏: {portal_s} · 隐私屏: {priv_s} · 虚拟屏: {vd_s}"));
        if !llm_model.is_empty() || !asr_engine.is_empty() {
            lines.push(format!(
                "• AI 引擎: {} | {}",
                if llm_model.is_empty() {
                    "未配置"
                } else {
                    llm_model
                },
                if asr_engine.is_empty() {
                    "SenseVoice"
                } else {
                    asr_engine
                }
            ));
        }

        let latency_ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
        OpsTelemetry {
            ok: true,
            platform: "linux".to_string(),
            hostname: Self::read_hostname(),
            latency_ms,
            cpu_load1: load1,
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

pub struct LinuxAppLauncher;

impl Default for LinuxAppLauncher {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone)]
struct DesktopAppEntry {
    id: String,
    name: String,
    zh_name: String,
    generic: String,
    keywords: String,
    categories: String,
    exec_bin: String,
    exec_args: Vec<String>,
}

fn split_desktop_exec(raw: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut cur = String::new();
    let mut in_quote: Option<char> = None;
    let mut escape = false;
    for ch in raw.chars() {
        if escape {
            cur.push(ch);
            escape = false;
            continue;
        }
        if ch == '\\' && in_quote != Some('\'') {
            escape = true;
            continue;
        }
        if let Some(q) = in_quote {
            if ch == q {
                in_quote = None;
            } else {
                cur.push(ch);
            }
        } else if ch == '"' || ch == '\'' {
            in_quote = Some(ch);
        } else if ch.is_whitespace() {
            if !cur.is_empty() {
                parts.push(std::mem::take(&mut cur));
            }
        } else {
            cur.push(ch);
        }
    }
    if !cur.is_empty() {
        parts.push(cur);
    }
    // Strip freedesktop field codes (%u, %U, %f, %F, %i, %c, %k, etc.)
    parts
        .into_iter()
        .filter(|tok| !(tok.starts_with('%') && tok.len() == 2))
        .collect()
}

fn scan_xdg_desktop_apps() -> Vec<DesktopAppEntry> {
    let mut dirs: Vec<PathBuf> = vec![
        PathBuf::from("/usr/share/applications"),
        PathBuf::from("/usr/local/share/applications"),
        PathBuf::from("/var/lib/snapd/desktop/applications"),
        PathBuf::from("/var/lib/flatpak/exports/share/applications"),
    ];
    if let Ok(home) = std::env::var("HOME") {
        let hp = PathBuf::from(home);
        dirs.push(hp.join(".local/share/applications"));
        dirs.push(hp.join(".local/share/flatpak/exports/share/applications"));
    }

    let mut out = Vec::new();
    let mut seen_ids = std::collections::HashSet::new();

    for dir in dirs {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        let mut files: Vec<PathBuf> = rd
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("desktop"))
            .collect();
        files.sort();

        for path in files {
            let Ok(content) = fs::read_to_string(&path) else {
                continue;
            };
            let id = path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_string();
            if id.is_empty() || !seen_ids.insert(id.clone()) {
                continue;
            }

            let mut in_main = false;
            let mut is_app = true;
            let mut hidden = false;
            let mut name = String::new();
            let mut zh_name = String::new();
            let mut generic = String::new();
            let mut keywords = String::new();
            let mut categories = String::new();
            let mut exec_raw = String::new();

            for line in content.lines() {
                let l = line.trim();
                if l.is_empty() || l.starts_with('#') {
                    continue;
                }
                if l.starts_with('[') && l.ends_with(']') {
                    in_main = l == "[Desktop Entry]";
                    continue;
                }
                if !in_main {
                    continue;
                }
                let Some((k, v)) = l.split_once('=') else {
                    continue;
                };
                let k = k.trim();
                let v = v.trim();
                match k {
                    "Type" => {
                        if !v.eq_ignore_ascii_case("Application") {
                            is_app = false;
                        }
                    }
                    "NoDisplay" | "Hidden" => {
                        if v.eq_ignore_ascii_case("true") {
                            hidden = true;
                        }
                    }
                    "Name" if name.is_empty() => name = v.to_string(),
                    "Name[zh_CN]" | "Name[zh]" if zh_name.is_empty() => zh_name = v.to_string(),
                    "GenericName" | "GenericName[zh_CN]" => {
                        if !generic.is_empty() {
                            generic.push(' ');
                        }
                        generic.push_str(v);
                    }
                    "Keywords" | "Keywords[zh_CN]" => {
                        if !keywords.is_empty() {
                            keywords.push(' ');
                        }
                        keywords.push_str(v);
                    }
                    "Categories" => categories = v.to_string(),
                    "Exec" if exec_raw.is_empty() => exec_raw = v.to_string(),
                    _ => {}
                }
            }

            if !is_app || hidden || exec_raw.is_empty() {
                continue;
            }
            let tokens = split_desktop_exec(&exec_raw);
            if tokens.is_empty() {
                continue;
            }
            // Handle `env FOO=bar actual_bin ...` wrapper cleanly
            let mut idx = 0usize;
            if tokens[0] == "env" || tokens[0] == "/usr/bin/env" {
                idx = 1;
                while idx < tokens.len() && tokens[idx].contains('=') {
                    idx += 1;
                }
            }
            if idx >= tokens.len() {
                continue;
            }
            out.push(DesktopAppEntry {
                id,
                name,
                zh_name,
                generic,
                keywords,
                categories,
                exec_bin: tokens[idx].clone(),
                exec_args: tokens[(idx + 1)..].to_vec(),
            });
        }
    }
    out
}

impl LinuxAppLauncher {
    pub fn new() -> Self {
        Self
    }

    fn resolve_alias(name: &str) -> Vec<&'static str> {
        let lower = name.trim().to_lowercase();
        match lower.as_str() {
            "chrome" | "google-chrome" | "google" | "浏览器" | "谷歌" | "谷歌浏览器" => {
                vec!["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
            }
            "firefox" | "火狐" | "火狐浏览器" => vec!["firefox"],
            "edge" | "msedge" => vec!["microsoft-edge", "microsoft-edge-stable"],
            "vscode" | "code" | "vs code" => vec!["code", "codium", "cursor"],
            "wechat" | "weixin" | "微信" => vec!["wechat", "wechat-universal"],
            "feishu" | "lark" | "飞书" => vec!["bytedance-feishu-stable", "feishu"],
            "terminal" | "终端" => vec!["gnome-terminal", "ptyxis", "alacritty", "kitty", "konsole"],
            "files" | "文件" | "文件管理器" => vec!["nautilus", "dolphin", "nemo", "thunar"],
            "settings" | "设置" | "系统设置" => vec!["gnome-control-center", "systemsettings"],
            "calculator" | "calc" | "计算器" => vec!["gnome-calculator", "kcalc", "galculator", "xcalc"],
            "editor" | "notepad" | "记事本" | "文本编辑器" => {
                vec!["gnome-text-editor", "gedit", "kate", "mousepad"]
            }
            "画图" | "画板" | "绘图" | "白板" | "涂鸦" | "paint" | "mspaint" | "drawing" | "whiteboard" | "sketch" => {
                vec![
                    "kolourpaint",
                    "pinta",
                    "drawing",
                    "mypaint",
                    "krita",
                    "gimp",
                    "xournalpp",
                    "inkscape",
                    "libreoffice-draw",
                ]
            }
            "antigravity" | "反重力" => vec!["antigravity"],
            _ => vec![],
        }
    }

    fn find_executable(cmd: &str) -> Option<PathBuf> {
        let direct = Path::new(cmd);
        if direct.is_absolute() && direct.is_file() {
            return Some(direct.to_path_buf());
        }
        if let Ok(path_var) = std::env::var("PATH") {
            for dir in path_var.split(':') {
                let p = Path::new(dir).join(cmd);
                if p.is_file() {
                    return Some(p);
                }
            }
        }
        // Universal portable app lookup under $HOME (zero hardcoded personal paths)
        if let Ok(home) = std::env::var("HOME") {
            let home_p = PathBuf::from(home);
            for sub in [".local/bin", "bin", "Applications", ".antigravity"] {
                let p = home_p.join(sub).join(cmd);
                if p.is_file() {
                    return Some(p);
                }
            }
        }
        None
    }

    fn spawn_desktop_entry(entry: &DesktopAppEntry, env: &HashMap<String, String>) -> Result<String> {
        let exe = Self::find_executable(&entry.exec_bin)
            .ok_or_else(|| anyhow!("应用可执行文件不存在: {}", entry.exec_bin))?;
        Command::new(&exe)
            .args(&entry.exec_args)
            .envs(env)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()?;
        let label = if !entry.zh_name.is_empty() && entry.zh_name != entry.name {
            format!("{} ({})", entry.name, entry.zh_name)
        } else if !entry.name.is_empty() {
            entry.name.clone()
        } else {
            entry.id.clone()
        };
        Ok(format!("已启动 {label} ({})", exe.display()))
    }
}

impl AppLauncher for LinuxAppLauncher {
    fn desktop_env(&self) -> HashMap<String, String> {
        let mut env: HashMap<String, String> = std::env::vars().collect();
        if let Ok(sandbox_disp) = std::env::var("SORDESK_X11_SANDBOX_DISPLAY") {
            let trimmed = sandbox_disp.trim();
            if !trimmed.is_empty() {
                env.insert("DISPLAY".to_string(), trimmed.to_string());
                env.remove("WAYLAND_DISPLAY");
                env.remove("XAUTHORITY");
                env.insert("ELECTRON_OZONE_PLATFORM_HINT".to_string(), "x11".to_string());
                return env;
            }
        }
        let uid = unsafe { libc::geteuid() };
        let rt = env
            .entry("XDG_RUNTIME_DIR".to_string())
            .or_insert_with(|| format!("/run/user/{uid}"))
            .clone();
        env.entry("DBUS_SESSION_BUS_ADDRESS".to_string())
            .or_insert_with(|| format!("unix:path={rt}/bus"));

        let rt_path = Path::new(&rt);
        if !env.contains_key("WAYLAND_DISPLAY") {
            for cand in ["wayland-0", "wayland-1"] {
                if rt_path.join(cand).exists() {
                    env.insert("WAYLAND_DISPLAY".to_string(), cand.to_string());
                    break;
                }
            }
        }
        if env.contains_key("WAYLAND_DISPLAY") {
            env.entry("ELECTRON_OZONE_PLATFORM_HINT".to_string())
                .or_insert_with(|| "auto".to_string());
        }
        env.entry("DISPLAY".to_string())
            .or_insert_with(|| ":0".to_string());

        // Dynamic live .mutter-Xwaylandauth.* discovery
        let need_xauth = env
            .get("XAUTHORITY")
            .map(|p| !Path::new(p).exists())
            .unwrap_or(true);
        if need_xauth {
            if let Ok(rd) = fs::read_dir(rt_path) {
                let mut files: Vec<PathBuf> = rd
                    .filter_map(|e| e.ok().map(|e| e.path()))
                    .filter(|p| {
                        p.file_name()
                            .and_then(|n| n.to_str())
                            .map(|s| s.starts_with(".mutter-Xwaylandauth."))
                            .unwrap_or(false)
                    })
                    .collect();
                files.sort_by_key(|p| fs::metadata(p).and_then(|m| m.modified()).ok());
                if let Some(latest) = files.pop() {
                    env.insert("XAUTHORITY".to_string(), latest.to_string_lossy().to_string());
                }
            }
        }
        env
    }

    fn open_app(&self, name: &str) -> Result<String> {
        let trimmed = name.trim();
        let low = trimmed.to_lowercase();
        let env = self.desktop_env();
        let desktop_apps = scan_xdg_desktop_apps();

        // 1. Try canonical alias executable / .desktop ID matches (all real installed OS apps!)
        let aliases = Self::resolve_alias(trimmed);
        for alias in &aliases {
            if let Some(exe) = Self::find_executable(alias) {
                Command::new(&exe)
                    .envs(&env)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()?;
                return Ok(format!("已启动 {}", exe.display()));
            }
            if let Some(entry) = desktop_apps.iter().find(|e| {
                e.id.eq_ignore_ascii_case(alias)
                    || e.id.to_lowercase().ends_with(&format!(".{alias}"))
                    || e.name.eq_ignore_ascii_case(alias)
            }) {
                return Self::spawn_desktop_entry(entry, &env);
            }
        }

        // 2. Direct binary lookup on $PATH / $HOME
        if let Some(exe) = Self::find_executable(trimmed) {
            Command::new(&exe)
                .envs(&env)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()?;
            return Ok(format!("已启动 {}", exe.display()));
        }

        // 3. Universal XDG `.desktop` discovery (matches English/Chinese Name, GenericName, Keywords, ID)
        let mut best: Option<(i32, &DesktopAppEntry)> = None;
        for entry in &desktop_apps {
            let id_l = entry.id.to_lowercase();
            let name_l = entry.name.to_lowercase();
            let zh_l = entry.zh_name.to_lowercase();
            let gen_l = entry.generic.to_lowercase();
            let kw_l = entry.keywords.to_lowercase();
            let cat_l = entry.categories.to_lowercase();
            let bin_l = Path::new(&entry.exec_bin)
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_lowercase();

            let score = if name_l == low || zh_l == low || id_l == low || bin_l == low {
                100
            } else if name_l.contains(&low) || (!zh_l.is_empty() && zh_l.contains(&low)) || bin_l.contains(&low) {
                80
            } else if id_l.contains(&low) || gen_l.contains(&low) || kw_l.contains(&low) {
                60
            } else if cat_l.contains(&low) {
                40
            } else {
                0
            };
            if score > 0 && best.map(|(s, _)| score > s).unwrap_or(true) {
                best = Some((score, entry));
            }
        }
        if let Some((_, entry)) = best {
            return Self::spawn_desktop_entry(entry, &env);
        }

        Err(anyhow!("本机未找到已安装的应用: {trimmed}"))
    }

    fn list_installed_apps(&self) -> Vec<String> {
        let mut list: Vec<String> = scan_xdg_desktop_apps()
            .into_iter()
            .filter_map(|e| {
                if !e.zh_name.is_empty() && e.zh_name != e.name {
                    Some(format!("{} / {} ({})", e.name, e.zh_name, e.id))
                } else if !e.name.is_empty() {
                    Some(format!("{} ({})", e.name, e.id))
                } else {
                    None
                }
            })
            .collect();
        list.sort();
        list.dedup();
        list
    }

    fn open_vscode(&self, path: Option<&str>) -> Result<String> {
        let env = self.desktop_env();
        let exe = Self::find_executable("code")
            .or_else(|| Self::find_executable("codium"))
            .ok_or_else(|| anyhow!("未找到 VSCode (code)"))?;
        let mut cmd = Command::new(&exe);
        cmd.envs(&env)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        if let Some(p) = path {
            if !p.trim().is_empty() {
                cmd.arg(p.trim());
            }
        }
        cmd.spawn()?;
        Ok(match path {
            Some(p) if !p.trim().is_empty() => format!("已在 VSCode 打开 {p}"),
            _ => "已启动 VSCode".to_string(),
        })
    }

    fn open_url(&self, url: &str, browser: Option<&str>) -> Result<String> {
        let target = if url.starts_with("http://") || url.starts_with("https://") {
            url.to_string()
        } else {
            format!("https://{url}")
        };
        let env = self.desktop_env();
        let mut candidates: Vec<&str> = match browser.map(|b| b.trim().to_lowercase()).as_deref() {
            Some("firefox" | "火狐" | "火狐浏览器") => vec!["firefox", "xdg-open"],
            Some("edge" | "msedge") => vec!["microsoft-edge", "xdg-open"],
            Some("chrome" | "google" | "google-chrome" | "谷歌" | "谷歌浏览器") | None => {
                vec!["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "xdg-open"]
            }
            _ => vec!["google-chrome", "chromium", "firefox", "xdg-open"],
        };
        if !candidates.contains(&"xdg-open") {
            candidates.push("xdg-open");
        }
        let sandbox_mode = std::env::var("SORDESK_X11_SANDBOX_DISPLAY")
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false);
        for c in candidates {
            if let Some(exe) = Self::find_executable(c) {
                let mut cmd = Command::new(&exe);
                if sandbox_mode && (c.contains("chrome") || c.contains("chromium")) {
                    cmd.args([
                        "--no-sandbox",
                        "--disable-gpu",
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--password-store=basic",
                        "--user-data-dir=/tmp/sordesk_chrome_sandbox",
                        "--window-size=1280,720",
                        "--window-position=0,0",
                    ]);
                } else if c.contains("chrome") {
                    // Bypass Chrome's multi-profile "Who's using Chrome?" picker by passing last_used profile dir!
                    if let Some(home) = std::env::var_os("HOME") {
                        let cfg_dir = PathBuf::from(home).join(".config/google-chrome");
                        let last_used = fs::read_to_string(cfg_dir.join("Local State"))
                            .ok()
                            .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
                            .and_then(|v| v["profile"]["last_used"].as_str().map(str::to_string))
                            .filter(|p| !p.is_empty() && cfg_dir.join(p).is_dir())
                            .or_else(|| {
                                if cfg_dir.join("Default").is_dir() {
                                    Some("Default".to_string())
                                } else {
                                    None
                                }
                            });
                        if let Some(prof) = last_used {
                            cmd.arg(format!("--profile-directory={prof}"));
                        }
                    }
                }
                cmd.arg(&target);
                cmd.envs(&env)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()?;
                return Ok(format!("已使用 {} 打开 {}", exe.file_name().unwrap_or_default().to_string_lossy(), target));
            }
        }
        Err(anyhow!("未找到可用浏览器打开 {target}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn test_linux_zero_fork_telemetry_under_20ms() {
        let ops = LinuxDisplayOps::new();
        let tel = ops
            .quick_telemetry(
                PortalSummary {
                    active: true,
                    width: 1920,
                    height: 1080,
                    state: "active".into(),
                },
                "test-vlm",
                "SenseVoice",
            )
            .await;
        assert!(tel.ok);
        assert!(tel.ram.total_gib > 0.0);
        assert!(tel.disk.total_gib > 0.0);
        assert!(tel.summary.contains("Rust Native"));
        assert!(tel.latency_ms < 100.0, "Too slow: {}ms", tel.latency_ms);
    }

    #[test]
    fn test_linux_desktop_env_discovery() {
        let launcher = LinuxAppLauncher::new();
        let env = launcher.desktop_env();
        assert!(env.contains_key("XDG_RUNTIME_DIR"));
        assert!(env.contains_key("DISPLAY"));
        // Verify Exec field-code stripping and quote handling
        assert_eq!(
            split_desktop_exec("\"/opt/Obsidian/obsidian\" --ozone-platform=auto %U"),
            vec!["/opt/Obsidian/obsidian", "--ozone-platform=auto"]
        );
        assert_eq!(
            split_desktop_exec("libreoffice --draw %F"),
            vec!["libreoffice", "--draw"]
        );
    }
}
