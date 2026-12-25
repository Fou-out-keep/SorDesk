use crate::keymap::{key_to_x11_keysym, mouse_button_to_evdev};
use crate::linux::LinuxAppLauncher;
use crate::traits::{AppLauncher, DesktopController};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use futures_util::StreamExt;
use rand::RngCore;
use serde_json::{json, Value};
use sordesk_protocol::{ActiveWindowInfo, PortalSummary};
use std::collections::HashMap;
use std::fs;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex as StdMutex, RwLock as StdRwLock};
use std::time::{Duration, Instant};
use tokio::io::AsyncReadExt;
use tokio::process::Child;
use tokio::sync::Mutex as AsyncMutex;
use tracing::{info, warn};
use zbus::zvariant::{ObjectPath, OwnedFd as ZOwnedFd, OwnedValue, Value as ZValue};
use zbus::{Connection, MatchRule, MessageStream};

const PORTAL_BUS: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
const IFACE_REMOTE_DESKTOP: &str = "org.freedesktop.portal.RemoteDesktop";
const IFACE_SCREENCAST: &str = "org.freedesktop.portal.ScreenCast";
const IFACE_REQUEST: &str = "org.freedesktop.portal.Request";
const IFACE_SESSION: &str = "org.freedesktop.portal.Session";

#[derive(Default)]
struct FrameState {
    jpeg: Vec<u8>,
    seq: u64,
    updated_at: Option<Instant>,
}

struct PortalInner {
    state: String,
    error: String,
    width: u32,
    height: u32,
    stream_node: u32,
    session_handle: String,
    needs_reauth: bool,
    conn: Option<Connection>,
    pw_fd: Option<OwnedFd>,
    gst_child: Option<Child>,
}

impl Default for PortalInner {
    fn default() -> Self {
        Self {
            state: "idle".to_string(),
            error: String::new(),
            width: 1920,
            height: 1080,
            stream_node: 0,
            session_handle: String::new(),
            needs_reauth: false,
            conn: None,
            pw_fd: None,
            gst_child: None,
        }
    }
}

/// 100% Native Rust Linux Wayland Desktop Controller:
/// - Pure Rust `zbus` async D-Bus `org.freedesktop.portal.Desktop` (`RemoteDesktop` + `ScreenCast`)
/// - PipeWire 10fps 1280x720 JPEG frame stream (0% GPU encoder)
/// - Native `zbus` Pointer / Scroll / Keyboard Keysym injection (zero `sudo`, zero `xdotool`)
/// - Pure Rust `arboard` clipboard (XWayland / Wayland bridged)
pub struct LinuxPortalController {
    data_dir: PathBuf,
    inner: Arc<AsyncMutex<PortalInner>>,
    snapshot_meta: Arc<StdRwLock<(String, String, u32, u32, u32, bool)>>,
    frame: Arc<StdRwLock<FrameState>>,
    /// Keep `arboard::Clipboard` alive across calls so Linux X11/Wayland clipboard selection
    /// NEVER gets cleared on drop before Ctrl+V executes!
    clipboard: StdMutex<Option<arboard::Clipboard>>,
    last_activity: StdRwLock<Instant>,
    /// Lightweight fallback for Wayland windows where `_NET_ACTIVE_WINDOW` is unavailable (zero `libatspi`!).
    last_launched_app: StdRwLock<Option<(String, Instant)>>,
}

impl LinuxPortalController {
    pub fn new(data_dir: PathBuf) -> Self {
        Self {
            data_dir,
            inner: Arc::new(AsyncMutex::new(PortalInner::default())),
            snapshot_meta: Arc::new(StdRwLock::new((
                "idle".to_string(),
                String::new(),
                1920,
                1080,
                0,
                false,
            ))),
            frame: Arc::new(StdRwLock::new(FrameState::default())),
            clipboard: StdMutex::new(None),
            last_activity: StdRwLock::new(Instant::now()),
            last_launched_app: StdRwLock::new(None),
        }
    }

    fn touch_activity(&self) {
        if let Ok(mut t) = self.last_activity.write() {
            *t = Instant::now();
        }
    }

    fn restore_token_path(&self) -> PathBuf {
        self.data_dir.join("portal_restore_token.txt")
    }

    fn load_restore_token(&self) -> Option<String> {
        fs::read_to_string(self.restore_token_path())
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
    }

    fn save_restore_token(&self, token: &str) {
        if token.is_empty() {
            return;
        }
        let path = self.restore_token_path();
        if fs::write(&path, format!("{token}\n")).is_ok() {
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
            }
        }
    }

    fn clear_restore_token(&self) {
        let _ = fs::remove_file(self.restore_token_path());
    }

    fn sync_meta(&self, st: &PortalInner) {
        if let Ok(mut g) = self.snapshot_meta.write() {
            *g = (
                st.state.clone(),
                st.error.clone(),
                st.width,
                st.height,
                st.stream_node,
                st.needs_reauth,
            );
        }
    }

    fn random_token(prefix: &str) -> String {
        let mut b = [0u8; 6];
        rand::thread_rng().fill_bytes(&mut b);
        let hex: String = b.iter().map(|x| format!("{x:02x}")).collect();
        format!("{prefix}_{hex}")
    }

    async fn portal_request<B>(
        conn: &Connection,
        iface: &str,
        method: &str,
        body: &B,
        handle_token: &str,
        timeout_secs: u64,
    ) -> Result<(u32, HashMap<String, OwnedValue>)>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        let unique = conn
            .unique_name()
            .ok_or_else(|| anyhow!("D-Bus connection has no unique name"))?
            .as_str()
            .trim_start_matches(':')
            .replace('.', "_");
        let req_path = format!("{PORTAL_PATH}/request/{unique}/{handle_token}");
        let rule = MatchRule::builder()
            .msg_type(zbus::message::Type::Signal)
            .sender(PORTAL_BUS)?
            .interface(IFACE_REQUEST)?
            .member("Response")?
            .path(req_path.as_str())?
            .build();

        let mut stream = MessageStream::for_match_rule(rule, conn, Some(4)).await?;

        let _reply = conn
            .call_method(Some(PORTAL_BUS), PORTAL_PATH, Some(iface), method, body)
            .await?;

        let msg_opt = tokio::time::timeout(Duration::from_secs(timeout_secs), stream.next()).await?;
        let msg = msg_opt
            .ok_or_else(|| anyhow!("D-Bus signal stream closed before Portal Response"))??;
        let (code, results): (u32, HashMap<String, OwnedValue>) = msg.body().deserialize()?;
        Ok((code, results))
    }

    fn spawn_pipewire_jpeg_reader(
        pw_raw_fd: i32,
        node_id: u32,
        frame_store: Arc<StdRwLock<FrameState>>,
    ) -> Result<Child> {
        // Spawn lightweight 10fps 1280x720 JPEG PipeWire capture using host gst-launch-1.0
        // (0% GPU encoder usage, zero C compile headers needed!).
        let dup_fd = unsafe { libc::dup(pw_raw_fd) };
        if dup_fd < 0 {
            return Err(anyhow!("Failed to dup PipeWire fd"));
        }
        // Clear FD_CLOEXEC so child inherits the PipeWire remote FD
        unsafe {
            let flags = libc::fcntl(dup_fd, libc::F_GETFD);
            if flags >= 0 {
                libc::fcntl(dup_fd, libc::F_SETFD, flags & !libc::FD_CLOEXEC);
            }
        }

        let mut std_cmd = std::process::Command::new("gst-launch-1.0");
        std_cmd
            .args([
                "-q",
                "pipewiresrc",
                &format!("fd={dup_fd}"),
                &format!("path={node_id}"),
                "do-timestamp=true",
                "keepalive-time=250",
                "!",
                "videorate",
                "drop-only=true",
                "!",
                "video/x-raw,framerate=10/1",
                "!",
                "videoscale",
                "!",
                "video/x-raw,width=1280,height=720",
                "!",
                "videoconvert",
                "!",
                "jpegenc",
                "quality=72",
                "!",
                "fdsink",
                "fd=1",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());

        // Ensure inherited fd remains open in child
        unsafe {
            std_cmd.pre_exec(move || {
                let flags = libc::fcntl(dup_fd, libc::F_GETFD);
                if flags >= 0 {
                    libc::fcntl(dup_fd, libc::F_SETFD, flags & !libc::FD_CLOEXEC);
                }
                Ok(())
            });
        }

        let mut child = tokio::process::Command::from(std_cmd).spawn()?;
        // Close our extra dup_fd in parent; child now owns its copy
        unsafe {
            libc::close(dup_fd);
        }

        if let Some(mut stdout) = child.stdout.take() {
            tokio::spawn(async move {
                let mut read_buf = vec![0u8; 65536];
                let mut acc = Vec::<u8>::with_capacity(262_144);
                loop {
                    match stdout.read(&mut read_buf).await {
                        Ok(0) => break,
                        Ok(n) => {
                            acc.extend_from_slice(&read_buf[..n]);
                            // Extract complete JPEG frames bounded by SOI (FF D8) .. EOI (FF D9)
                            loop {
                                let Some(soi) = find_marker(&acc, 0xFF, 0xD8, 0) else {
                                    if acc.len() > 2 {
                                        acc.clear();
                                    }
                                    break;
                                };
                                if soi > 0 {
                                    acc.drain(..soi);
                                }
                                let Some(eoi) = find_marker(&acc, 0xFF, 0xD9, 2) else {
                                    if acc.len() > 2 * 1024 * 1024 {
                                        acc.clear();
                                    }
                                    break;
                                };
                                let frame_bytes: Vec<u8> = acc.drain(..(eoi + 2)).collect();
                                if frame_bytes.len() > 1024 {
                                    if let Ok(mut f) = frame_store.write() {
                                        f.jpeg = frame_bytes;
                                        f.seq = f.seq.wrapping_add(1);
                                        f.updated_at = Some(Instant::now());
                                    }
                                }
                            }
                        }
                        Err(_) => break,
                    }
                }
            });
        }
        Ok(child)
    }

    async fn call_rd<B>(&self, method: &str, body: &B) -> Result<()>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        let (conn, active) = {
            let g = self.inner.lock().await;
            (g.conn.clone(), g.state == "active" && !g.session_handle.is_empty())
        };
        if !active {
            return Err(anyhow!("桌面控屏未激活，请先授权开启屏幕共享"));
        }
        let conn = conn.ok_or_else(|| anyhow!("Portal D-Bus session missing"))?;
        conn.call_method(Some(PORTAL_BUS), PORTAL_PATH, Some(IFACE_REMOTE_DESKTOP), method, body)
            .await?;
        Ok(())
    }

    async fn get_session_and_dims(&self) -> Result<(String, u32, u32, u32)> {
        let g = self.inner.lock().await;
        if g.state != "active" || g.session_handle.is_empty() {
            return Err(anyhow!("桌面控屏未激活，请先授权开启屏幕共享"));
        }
        Ok((g.session_handle.clone(), g.stream_node, g.width, g.height))
    }

    async fn mouse_button(&self, button: &str, pressed: bool) -> Result<()> {
        let (sess, _, _, _) = self.get_session_and_dims().await?;
        let obj = ObjectPath::try_from(sess.as_str())?;
        let opts: HashMap<&str, ZValue<'_>> = HashMap::new();
        let code = mouse_button_to_evdev(button);
        let state: u32 = if pressed { 1 } else { 0 };
        self.call_rd("NotifyPointerButton", &(obj, opts, code, state))
            .await
    }

    async fn key_event(&self, key: &str, pressed: bool) -> Result<()> {
        let Some(ks) = key_to_x11_keysym(key) else {
            return Ok(());
        };
        let (sess, _, _, _) = self.get_session_and_dims().await?;
        let obj = ObjectPath::try_from(sess.as_str())?;
        let opts: HashMap<&str, ZValue<'_>> = HashMap::new();
        let state: u32 = if pressed { 1 } else { 0 };
        self.call_rd("NotifyKeyboardKeysym", &(obj, opts, ks, state))
            .await
    }

    fn prime_clipboard_env() {
        let launcher = LinuxAppLauncher::new();
        let env = launcher.desktop_env();
        for k in ["DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"] {
            if let Some(v) = env.get(k) {
                if std::env::var(k).map(|s| s.is_empty()).unwrap_or(true) {
                    std::env::set_var(k, v);
                }
            }
        }
    }
}

fn find_marker(buf: &[u8], b0: u8, b1: u8, start: usize) -> Option<usize> {
    if buf.len() < start + 2 {
        return None;
    }
    for i in start..(buf.len() - 1) {
        if buf[i] == b0 && buf[i + 1] == b1 {
            return Some(i);
        }
    }
    None
}

fn extract_stream_info(results: &HashMap<String, OwnedValue>) -> Option<(u32, u32, u32)> {
    let streams_val = results.get("streams")?;
    let streams: Vec<(u32, HashMap<String, OwnedValue>)> =
        streams_val.try_clone().ok()?.try_into().ok()?;
    let (node_id, props) = streams.into_iter().next()?;
    let (mut w, mut h) = (1920u32, 1080u32);
    if let Some(sz_val) = props.get("size") {
        if let Ok((sw, sh)) = <(i32, i32)>::try_from(sz_val.try_clone().ok()?) {
            if sw > 0 && sh > 0 {
                w = sw as u32;
                h = sh as u32;
            }
        }
    }
    Some((node_id, w, h))
}

#[async_trait]
impl DesktopController for LinuxPortalController {
    async fn start(&self, force_reprompt: bool) -> Result<Value> {
        {
            let mut g = self.inner.lock().await;
            if g.state == "active" || g.state == "authorizing" {
                return Ok(self.status_json());
            }
            g.state = "authorizing".to_string();
            g.error.clear();
            self.sync_meta(&g);
        }

        let start_res: Result<()> = async {
            let conn = Connection::session().await?;

            // 1. RemoteDesktop.CreateSession
            let ht1 = Self::random_token("sd_cs");
            let st1 = Self::random_token("sd_sess");
            let mut opts1: HashMap<&str, ZValue<'_>> = HashMap::new();
            opts1.insert("handle_token", ZValue::from(ht1.as_str()));
            opts1.insert("session_handle_token", ZValue::from(st1.as_str()));
            let (code1, res1) = Self::portal_request(
                &conn,
                IFACE_REMOTE_DESKTOP,
                "CreateSession",
                &(opts1,),
                &ht1,
                20,
            )
            .await?;
            if code1 != 0 {
                return Err(anyhow!("CreateSession 失败 (code={code1})"));
            }
            let session_handle = res1
                .get("session_handle")
                .and_then(|v| String::try_from(v.try_clone().ok()?).ok())
                .ok_or_else(|| anyhow!("CreateSession 未返回 session_handle"))?;

            {
                let mut g = self.inner.lock().await;
                g.conn = Some(conn.clone());
                g.session_handle = session_handle.clone();
            }

            let sess_obj = ObjectPath::try_from(session_handle.as_str())?;

            // 2. RemoteDesktop.SelectDevices
            let ht2 = Self::random_token("sd_sd");
            let restore_tok = if force_reprompt {
                None
            } else {
                self.load_restore_token()
            };
            let used_restore = restore_tok.is_some();
            let mut opts2: HashMap<&str, ZValue<'_>> = HashMap::new();
            opts2.insert("handle_token", ZValue::from(ht2.as_str()));
            opts2.insert("types", ZValue::from(3u32)); // keyboard + pointer
            opts2.insert("persist_mode", ZValue::from(2u32));
            if let Some(ref rt) = restore_tok {
                opts2.insert("restore_token", ZValue::from(rt.as_str()));
            }
            let (code2, _) = Self::portal_request(
                &conn,
                IFACE_REMOTE_DESKTOP,
                "SelectDevices",
                &(sess_obj.clone(), opts2),
                &ht2,
                20,
            )
            .await?;
            if code2 != 0 {
                return Err(anyhow!("SelectDevices 失败 (code={code2})"));
            }

            // 3. ScreenCast.SelectSources (never pass persist_mode here on GNOME 46)
            let ht3 = Self::random_token("sd_ss");
            let mut opts3: HashMap<&str, ZValue<'_>> = HashMap::new();
            opts3.insert("handle_token", ZValue::from(ht3.as_str()));
            opts3.insert("types", ZValue::from(1u32)); // monitor
            opts3.insert("multiple", ZValue::from(false));
            opts3.insert("cursor_mode", ZValue::from(2u32));
            let (code3, _) = Self::portal_request(
                &conn,
                IFACE_SCREENCAST,
                "SelectSources",
                &(sess_obj.clone(), opts3),
                &ht3,
                20,
            )
            .await?;
            if code3 != 0 {
                return Err(anyhow!("SelectSources 失败 (code={code3})"));
            }

            // 4. RemoteDesktop.Start
            let ht4 = Self::random_token("sd_st");
            let mut opts4: HashMap<&str, ZValue<'_>> = HashMap::new();
            opts4.insert("handle_token", ZValue::from(ht4.as_str()));
            let (code4, res4) = Self::portal_request(
                &conn,
                IFACE_REMOTE_DESKTOP,
                "Start",
                &(sess_obj.clone(), "", opts4),
                &ht4,
                120,
            )
            .await?;
            if code4 != 0 {
                if code4 == 1 {
                    let mut g = self.inner.lock().await;
                    g.needs_reauth = true;
                    return Err(anyhow!("用户在桌面取消了屏幕共享授权弹窗"));
                }
                return Err(anyhow!("RemoteDesktop.Start 失败 (code={code4})"));
            }

            let Some((node_id, width, height)) = extract_stream_info(&res4) else {
                if used_restore {
                    warn!("Portal restore_token returned 0 streams (stale post-reboot token); purging");
                    self.clear_restore_token();
                    let mut g = self.inner.lock().await;
                    g.needs_reauth = true;
                }
                return Err(anyhow!("桌面屏幕共享授权已失效（请重新授权开启共享）"));
            };

            // 5. ScreenCast.OpenPipeWireRemote -> OwnedFd
            let empty_opts: HashMap<&str, ZValue<'_>> = HashMap::new();
            let reply = conn
                .call_method(
                    Some(PORTAL_BUS),
                    PORTAL_PATH,
                    Some(IFACE_SCREENCAST),
                    "OpenPipeWireRemote",
                    &(sess_obj, empty_opts),
                )
                .await?;
            let zfd: ZOwnedFd = reply.body().deserialize()?;
            let std_fd: OwnedFd = zfd.into();

            // Persist restore_token ONLY after streams + PipeWire FD succeed
            if let Some(new_tok) = res4
                .get("restore_token")
                .and_then(|v| String::try_from(v.try_clone().ok()?).ok())
            {
                self.save_restore_token(&new_tok);
            }

            let child =
                Self::spawn_pipewire_jpeg_reader(std_fd.as_raw_fd(), node_id, self.frame.clone())?;

            let mut g = self.inner.lock().await;
            g.stream_node = node_id;
            g.width = width;
            g.height = height;
            g.pw_fd = Some(std_fd);
            g.gst_child = Some(child);
            g.state = "active".to_string();
            g.error.clear();
            g.needs_reauth = false;
            self.sync_meta(&g);
            self.touch_activity();
            drop(g);
            // Wait up to 1200ms for PipeWire/gst-launch-1.0 to emit Frame #1 on cold start (fast warm returns in ~120ms)
            for _ in 0..24 {
                if self.frame.read().map(|f| f.seq > 0).unwrap_or(false) {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            info!(node = node_id, width, height, "Rust Wayland Portal active (10fps PipeWire JPEG)");
            Ok(())
        }
        .await;

        if let Err(err) = start_res {
            let msg = err.to_string();
            warn!(error = %msg, "Wayland Portal start failed");
            let _ = self.stop().await;
            let mut g = self.inner.lock().await;
            g.state = "error".to_string();
            g.error = msg;
            self.sync_meta(&g);
        }
        Ok(self.status_json())
    }

    async fn stop(&self) -> Result<Value> {
        let (conn, sess, child) = {
            let mut g = self.inner.lock().await;
            let conn = g.conn.take();
            let sess = std::mem::take(&mut g.session_handle);
            let child = g.gst_child.take();
            g.pw_fd = None;
            g.stream_node = 0;
            g.state = "idle".to_string();
            self.sync_meta(&g);
            (conn, sess, child)
        };
        if let Ok(mut f) = self.frame.write() {
            f.jpeg.clear();
            f.updated_at = None;
        }
        if let Some(mut c) = child {
            let _ = c.kill().await;
        }
        if let (Some(conn), false) = (conn, sess.is_empty()) {
            if let Ok(path) = ObjectPath::try_from(sess.as_str()) {
                let _ = conn
                    .call_method(Some(PORTAL_BUS), path, Some(IFACE_SESSION), "Close", &())
                    .await;
            }
        }
        info!("Wayland Portal stopped & desktop/mouse takeover released");
        Ok(self.status_json())
    }

    fn status(&self) -> PortalSummary {
        let g = self.snapshot_meta.read().unwrap();
        PortalSummary {
            active: g.0 == "active",
            width: g.2,
            height: g.3,
            state: g.0.clone(),
        }
    }

    fn status_json(&self) -> Value {
        let g = self.snapshot_meta.read().unwrap();
        let (seq, age_ms) = {
            let f = self.frame.read().unwrap();
            (
                f.seq,
                f.updated_at.map(|t| t.elapsed().as_millis() as u64),
            )
        };
        json!({
            "state": g.0,
            "active": g.0 == "active",
            "error": g.1,
            "engine": "rust_zbus_wayland_portal",
            "gst_ready": Path::new("/usr/bin/gst-launch-1.0").exists(),
            "width": g.2,
            "height": g.3,
            "stream_node": g.4,
            "frame_seq": seq,
            "frame_age_ms": age_ms,
            "has_restore_token": self.restore_token_path().is_file(),
            "needs_reauth": g.5,
            "fps": 10,
            "quality": 72,
        })
    }

    fn latest_frame(&self) -> Option<(Vec<u8>, u64, u32, u32)> {
        let f = self.frame.read().ok()?;
        if f.jpeg.is_empty() {
            return None;
        }
        let meta = self.snapshot_meta.read().ok()?;
        Some((f.jpeg.clone(), f.seq, meta.2, meta.3))
    }

    async fn move_mouse_norm(&self, nx: f64, ny: f64) -> Result<(f64, f64)> {
        self.touch_activity();
        let (sess, node, w, h) = self.get_session_and_dims().await?;
        let x = nx.clamp(0.0, 1.0) * w as f64;
        let y = ny.clamp(0.0, 1.0) * h as f64;
        let obj = ObjectPath::try_from(sess.as_str())?;
        let opts: HashMap<&str, ZValue<'_>> = HashMap::new();
        self.call_rd("NotifyPointerMotionAbsolute", &(obj, opts, node, x, y))
            .await?;
        Ok((x, y))
    }

    async fn click_norm(&self, nx: f64, ny: f64, button: &str, clicks: u32) -> Result<(f64, f64)> {
        let pos = self.move_mouse_norm(nx, ny).await?;
        tokio::time::sleep(Duration::from_millis(16)).await;
        let n = clicks.clamp(1, 3);
        for i in 0..n {
            self.mouse_button(button, true).await?;
            tokio::time::sleep(Duration::from_millis(24)).await;
            self.mouse_button(button, false).await?;
            if i + 1 < n {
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
        self.move_mouse_norm(x1, y1).await?;
        tokio::time::sleep(Duration::from_millis(30)).await;
        let steps = 12u64;
        let step_ms = (duration_ms / steps).clamp(8, 40);
        self.mouse_button(button, true).await?;
        let drag_res: Result<()> = async {
            tokio::time::sleep(Duration::from_millis(25)).await;
            for i in 1..=steps {
                let t = i as f64 / steps as f64;
                let cx = x1 + (x2 - x1) * t;
                let cy = y1 + (y2 - y1) * t;
                self.move_mouse_norm(cx, cy).await?;
                tokio::time::sleep(Duration::from_millis(step_ms)).await;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
            Ok(())
        }
        .await;
        // Always release mouse button so pointer can never stick held down
        let _ = self.mouse_button(button, false).await;
        drag_res
    }

    async fn draw_paths(
        &self,
        strokes: &[Vec<(f64, f64)>],
        step_ms: u64,
        cancel: &std::sync::atomic::AtomicBool,
    ) -> Result<usize> {
        let mut completed = 0usize;
        let pause = Duration::from_millis(step_ms.clamp(6, 35));
        for stroke in strokes {
            if cancel.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            if stroke.len() < 2 {
                continue;
            }
            self.move_mouse_norm(stroke[0].0, stroke[0].1).await?;
            tokio::time::sleep(Duration::from_millis(16)).await;
            self.mouse_button("left", true).await?;
            let draw_res: Result<()> = async {
                tokio::time::sleep(Duration::from_millis(12)).await;
                for &(nx, ny) in &stroke[1..] {
                    if cancel.load(std::sync::atomic::Ordering::SeqCst) {
                        return Ok(());
                    }
                    self.move_mouse_norm(nx, ny).await?;
                    tokio::time::sleep(pause).await;
                }
                tokio::time::sleep(Duration::from_millis(12)).await;
                Ok(())
            }
            .await;
            let _ = self.mouse_button("left", false).await;
            draw_res?;
            if cancel.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            completed += 1;
            tokio::time::sleep(Duration::from_millis(18)).await;
        }
        Ok(completed)
    }

    async fn scroll_at_norm(&self, nx: f64, ny: f64, dx: f64, dy: f64) -> Result<(f64, f64)> {
        let pos = self.move_mouse_norm(nx, ny).await?;
        tokio::time::sleep(Duration::from_millis(24)).await;
        let (sess, _, _, _) = self.get_session_and_dims().await?;
        let obj = ObjectPath::try_from(sess.as_str())?;
        let opts: HashMap<&str, ZValue<'_>> = HashMap::new();
        if dy.abs() >= 0.01 {
            let mut steps = dy.round() as i32;
            if steps == 0 {
                steps = if dy > 0.0 { 1 } else { -1 };
            }
            self.call_rd("NotifyPointerAxisDiscrete", &(obj.clone(), opts.clone(), 0u32, steps))
                .await?;
        }
        if dx.abs() >= 0.01 {
            let mut steps = dx.round() as i32;
            if steps == 0 {
                steps = if dx > 0.0 { 1 } else { -1 };
            }
            self.call_rd("NotifyPointerAxisDiscrete", &(obj, opts, 1u32, steps))
                .await?;
        }
        Ok(pos)
    }

    async fn tap_key(&self, key: &str) -> Result<()> {
        self.touch_activity();
        self.key_event(key, true).await?;
        tokio::time::sleep(Duration::from_millis(20)).await;
        self.key_event(key, false).await
    }

    async fn press_combo(&self, keys: &[String]) -> Result<()> {
        self.touch_activity();
        let valid: Vec<&str> = keys
            .iter()
            .map(String::as_str)
            .filter(|k| key_to_x11_keysym(k).is_some())
            .collect();
        for k in &valid {
            self.key_event(k, true).await?;
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        for k in valid.iter().rev() {
            self.key_event(k, false).await?;
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
        Ok(())
    }

    async fn type_text(&self, text: &str) -> Result<()> {
        if text.is_empty() {
            return Ok(());
        }
        let non_ascii = text.chars().any(|c| !c.is_ascii());
        if non_ascii || text.len() > 12 || text.contains('\n') {
            let _ = self.paste_text(text, false, false).await?;
            return Ok(());
        }
        for ch in text.chars() {
            let s = ch.to_string();
            self.tap_key(&s).await?;
            tokio::time::sleep(Duration::from_millis(12)).await;
        }
        Ok(())
    }

    async fn paste_text(&self, text: &str, terminal_mode: bool, press_enter: bool) -> Result<bool> {
        if text.is_empty() {
            return Ok(false);
        }
        if self.set_clipboard(text).is_err() {
            for ch in text.chars() {
                let _ = self.tap_key(&ch.to_string()).await;
            }
            if press_enter {
                let _ = self.tap_key("Return").await;
            }
            return Ok(false);
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
        if terminal_mode {
            self.press_combo(&["Control_L".into(), "Shift_L".into(), "v".into()])
                .await?;
        } else {
            self.press_combo(&["Control_L".into(), "v".into()]).await?;
        }
        if press_enter {
            tokio::time::sleep(Duration::from_millis(50)).await;
            self.tap_key("Return").await?;
        }
        Ok(true)
    }

    fn get_clipboard(&self) -> Result<String> {
        let mut guard = self.clipboard.lock().map_err(|_| anyhow!("clip lock"))?;
        Self::prime_clipboard_env();
        if guard.is_none() {
            *guard = Some(arboard::Clipboard::new()?);
        }
        match guard.as_mut().unwrap().get_text() {
            Ok(t) => Ok(t),
            Err(_) => {
                *guard = Some(arboard::Clipboard::new()?);
                Ok(guard.as_mut().unwrap().get_text().unwrap_or_default())
            }
        }
    }

    fn set_clipboard(&self, text: &str) -> Result<()> {
        let mut guard = self.clipboard.lock().map_err(|_| anyhow!("clip lock"))?;
        Self::prime_clipboard_env();
        if guard.is_none() {
            *guard = Some(arboard::Clipboard::new()?);
        }
        if guard.as_mut().unwrap().set_text(text.to_string()).is_err() {
            *guard = Some(arboard::Clipboard::new()?);
            guard.as_mut().unwrap().set_text(text.to_string())?;
        }
        Ok(())
    }

    fn active_window(&self) -> ActiveWindowInfo {
        // Zero-libatspi active window probe:
        // 1) Try XWayland / X11 `_NET_ACTIVE_WINDOW` via `xprop` (~3ms, 0% GNOME D-Bus crash risk)
        if let Some(info) = probe_x11_active_window() {
            return info;
        }
        // 2) Fallback to recently launched app (keeps Wayland playbooks active!)
        if let Ok(g) = self.last_launched_app.read() {
            if let Some((ref app, ts)) = *g {
                if ts.elapsed().as_secs() < 600 && !app.is_empty() {
                    return ActiveWindowInfo {
                        app: app.clone(),
                        title: app.clone(),
                        summary: format!("{app} (recent)"),
                    };
                }
            }
        }
        ActiveWindowInfo::default()
    }

    fn record_launched_app(&self, app: &str) {
        let clean = app.trim().to_string();
        if !clean.is_empty() {
            if let Ok(mut g) = self.last_launched_app.write() {
                *g = Some((clean, Instant::now()));
            }
        }
    }

    fn idle_secs(&self) -> u64 {
        self.last_activity
            .read()
            .map(|t| t.elapsed().as_secs())
            .unwrap_or(0)
    }
}

/// Safe zero-libatspi X11/XWayland active window probe using `xprop` + `/proc/<pid>/comm`.
fn probe_x11_active_window() -> Option<ActiveWindowInfo> {
    let launcher = LinuxAppLauncher::new();
    let env = launcher.desktop_env();
    let display = env.get("DISPLAY")?;

    let root_out = std::process::Command::new("xprop")
        .env("DISPLAY", display)
        .args(["-root", "_NET_ACTIVE_WINDOW"])
        .output()
        .ok()?;
    if !root_out.status.success() {
        return None;
    }
    let root_txt = String::from_utf8_lossy(&root_out.stdout);
    let wid = root_txt
        .split_whitespace()
        .find(|tok| tok.starts_with("0x"))?
        .trim_end_matches(',');
    if wid == "0x0" || wid.len() < 3 {
        return None;
    }

    let win_out = std::process::Command::new("xprop")
        .env("DISPLAY", display)
        .args(["-id", wid, "_NET_WM_NAME", "WM_CLASS", "_NET_WM_PID"])
        .output()
        .ok()?;
    if !win_out.status.success() {
        return None;
    }
    let win_txt = String::from_utf8_lossy(&win_out.stdout);
    let mut title = String::new();
    let mut app = String::new();
    for line in win_txt.lines() {
        if line.contains("_NET_WM_NAME") {
            if let Some((_, rhs)) = line.split_once('=') {
                title = rhs.trim().trim_matches('"').to_string();
            }
        } else if line.contains("WM_CLASS") {
            if let Some((_, rhs)) = line.split_once('=') {
                let last = rhs.split(',').last().unwrap_or(rhs);
                app = last.trim().trim_matches('"').to_string();
            }
        } else if app.is_empty() && line.contains("_NET_WM_PID") {
            if let Some((_, rhs)) = line.split_once('=') {
                if let Ok(pid) = rhs.trim().parse::<u32>() {
                    if let Ok(comm) = fs::read_to_string(format!("/proc/{pid}/comm")) {
                        app = comm.trim().to_string();
                    }
                }
            }
        }
    }
    if app.is_empty() && title.is_empty() {
        return None;
    }
    let summary = if !app.is_empty() && !title.is_empty() {
        format!("{app} — {title}")
    } else if !title.is_empty() {
        title.clone()
    } else {
        app.clone()
    };
    Some(ActiveWindowInfo { app, title, summary })
}
