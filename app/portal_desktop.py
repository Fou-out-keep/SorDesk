from __future__ import annotations

import logging
import os
from pathlib import Path
import secrets
import struct
import subprocess
import sys
import threading
import time
from typing import Any

from .config import RESTORE_TOKEN_PATH, config

logger = logging.getLogger("recommend.portal")

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
IFACE_REMOTE_DESKTOP = "org.freedesktop.portal.RemoteDesktop"
IFACE_SCREENCAST = "org.freedesktop.portal.ScreenCast"
IFACE_REQUEST = "org.freedesktop.portal.Request"
IFACE_SESSION = "org.freedesktop.portal.Session"

# Linux evdev mouse buttons
BTN_MAP = {
    "left": 272,
    "right": 273,
    "middle": 274,
}

# Common X11 keysyms for NotifyKeyboardKeysym
KEYSYM_MAP: dict[str, int] = {
    "BackSpace": 0xFF08,
    "Backspace": 0xFF08,
    "Tab": 0xFF09,
    "Return": 0xFF0D,
    "Enter": 0xFF0D,
    "Escape": 0xFF1B,
    "Esc": 0xFF1B,
    "Delete": 0xFFFF,
    "Home": 0xFF50,
    "Left": 0xFF51,
    "ArrowLeft": 0xFF51,
    "Up": 0xFF52,
    "ArrowUp": 0xFF52,
    "Right": 0xFF53,
    "ArrowRight": 0xFF53,
    "Down": 0xFF54,
    "ArrowDown": 0xFF54,
    "Page_Up": 0xFF55,
    "PageUp": 0xFF55,
    "Page_Down": 0xFF56,
    "PageDown": 0xFF56,
    "End": 0xFF57,
    "Insert": 0xFF63,
    "Space": 0x0020,
    " ": 0x0020,
    "Shift_L": 0xFFE1,
    "Shift": 0xFFE1,
    "Control_L": 0xFFE3,
    "Control": 0xFFE3,
    "Ctrl": 0xFFE3,
    "Alt_L": 0xFFE9,
    "Alt": 0xFFE9,
    "Super_L": 0xFFEB,
    "Meta": 0xFFEB,
    "Win": 0xFFEB,
    "F1": 0xFFBE,
    "F2": 0xFFBF,
    "F3": 0xFFC0,
    "F4": 0xFFC1,
    "F5": 0xFFC2,
    "F6": 0xFFC3,
    "F7": 0xFFC4,
    "F8": 0xFFC5,
    "F9": 0xFFC6,
    "F10": 0xFFC7,
    "F11": 0xFFC8,
    "F12": 0xFFC9,
}


def key_to_keysym(key: str) -> int | None:
    if not key:
        return None
    if key in KEYSYM_MAP:
        return KEYSYM_MAP[key]
    if len(key) == 1:
        cp = ord(key)
        if 0x20 <= cp <= 0x7E:
            return cp
        return 0x01000000 | cp
    low = key.lower()
    for k, v in KEYSYM_MAP.items():
        if k.lower() == low:
            return v
    return None


def _mdat_has_idr(mdat_box: bytes) -> bool:
    """Check if an MP4 mdat box contains an H.264 IDR slice (NAL type 5)."""
    # mdat header is 8 bytes; payload consists of 4-byte BE length-prefixed NALUs
    pos = 8
    n = len(mdat_box)
    while pos + 5 <= n:
        nal_len = struct.unpack(">I", mdat_box[pos : pos + 4])[0]
        if nal_len == 0 or pos + 4 + nal_len > n:
            break
        nal_type = mdat_box[pos + 4] & 0x1F
        if nal_type == 5:
            return True
        pos += 4 + nal_len
    return False


def _extract_avc_mime(moov_box: bytes) -> str:
    idx = moov_box.find(b"avcC")
    if idx != -1 and idx + 8 <= len(moov_box):
        p, c, l = moov_box[idx + 5], moov_box[idx + 6], moov_box[idx + 7]
        return f'video/mp4; codecs="avc1.{p:02X}{c:02X}{l:02X}"'
    return 'video/mp4; codecs="avc1.42401F"'


class PortalDesktopController:
    """
    Native Ubuntu 24.04 GNOME Wayland ScreenCast + RemoteDesktop controller.
    Dual-track video output:
      1) Hardware AMD Radeon 8060S h264_vaapi fragmented MP4 stream (30fps, ~60ms latency)
      2) JPEG snapshots for AI Vision / OCR and universal fallback
    Plus native GTK3 Wayland clipboard sync for 100% reliable Chinese input.
    """

    def __init__(self) -> None:
        uid = os.getuid()
        os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")

        self._lock = threading.RLock()
        self._frame_cond = threading.Condition()
        self._latest_jpeg: bytes = b""
        self._frame_seq: int = 0
        self._frame_ts: float = 0.0

        # Hardware H.264 fMP4 stream state
        self._video_cond = threading.Condition()
        self._fmp4_init: bytes = b""
        self._fmp4_mime: str = 'video/mp4; codecs="avc1.42401F"'
        self._fmp4_gop: list[bytes] = []  # frames starting from latest IDR keyframe
        self._fmp4_seq: int = 0
        self._fmp4_ts: float = 0.0
        self._fmp4_fps: float = 0.0
        self._fmp4_codec_name: str = "jpeg"
        self._ffmpeg_proc: subprocess.Popen | None = None
        self._enc_w: int = 1280
        self._enc_h: int = 720
        self._enc_fps: int = 30
        self._raw_frame_count: int = 0

        self.state: str = "idle"  # idle | authorizing | active | error
        self.error_message: str = ""
        self.width: int = 1920
        self.height: int = 1080
        self.stream_node: int = 0
        self.session_handle: str = ""

        self._bus = None
        self._pipeline = None
        self._pw_fd: int | None = None
        self._glib_loop = None
        self._glib_thread: threading.Thread | None = None
        self._gst_ready = False
        self._gtk_ready = False
        self._gi_error: str = ""
        self._retry_thread: threading.Thread | None = None
        self._needs_reauth: bool = False

        self._init_gi()

    def _schedule_inhibited_retry(self) -> None:
        """If GNOME inhibited session creation while screen was locked/blanked, auto-retry gently."""
        if self._retry_thread and self._retry_thread.is_alive():
            return

        def _worker() -> None:
            for _ in range(36):  # up to 6 minutes of gentle polling
                time.sleep(10.0)
                if self.state == "active":
                    return
                if not self._load_restore_token():
                    return
                st = self.start()
                if st.get("active"):
                    logger.info("Portal desktop auto-recovered after screen unlock")
                    return
                if "inhibited" not in str(st.get("error", "")).lower() and "code=2" not in str(st.get("error", "")):
                    return

        self._retry_thread = threading.Thread(target=_worker, name="portal-auto-retry", daemon=True)
        self._retry_thread.start()

    def _init_gi(self) -> None:
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gio, GLib, Gst  # noqa: F401

            Gst.init(None)
            self._gst_ready = Gst.ElementFactory.find("pipewiresrc") is not None
            if not self._gst_ready:
                self._gi_error = "GStreamer pipewiresrc 插件不可用"
        except Exception as exc:
            self._gi_error = f"PyGObject/GStreamer 初始化失败: {exc}"
            self._gst_ready = False

        self._ensure_glib_loop()

    def _ensure_glib_loop(self) -> None:
        from gi.repository import GLib

        if self._glib_thread and self._glib_thread.is_alive():
            return

        ready_evt = threading.Event()

        def _loop_runner() -> None:
            use_gtk_main = False
            try:
                import gi

                # MUST set GDK_BACKEND=x11 and live XAUTHORITY BEFORE importing Gdk/Gtk so PyGObject
                # attaches to XWayland (:0) and GNOME Mutter bridges clipboard seamlessly after reboot!
                os.environ["GDK_BACKEND"] = "x11"
                os.environ.setdefault("DISPLAY", ":0")
                rt_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                cur_xauth = os.environ.get("XAUTHORITY", "")
                if not cur_xauth or not Path(cur_xauth).exists():
                    cands = sorted(
                        rt_dir.glob(".mutter-Xwaylandauth.*"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if cands:
                        os.environ["XAUTHORITY"] = str(cands[0])
                gi.require_version("Gdk", "3.0")
                gi.require_version("Gtk", "3.0")
                from gi.repository import Gdk, Gtk

                ok, _ = Gtk.init_check([])
                disp = Gdk.Display.get_default()
                self._gtk_ready = bool(ok and disp is not None)
                use_gtk_main = self._gtk_ready
                logger.info("GTK3 clipboard ready=%s display=%s", self._gtk_ready, disp.get_name() if disp else None)
            except Exception as exc:
                logger.warning("GTK3 clipboard init skipped: %s", exc)
                self._gtk_ready = False
            finally:
                if not use_gtk_main:
                    self._glib_loop = GLib.MainLoop()
                ready_evt.set()
            if use_gtk_main:
                from gi.repository import Gtk

                Gtk.main()
            else:
                self._glib_loop.run()

        self._glib_thread = threading.Thread(
            target=_loop_runner,
            name="portal-glib-loop",
            daemon=True,
        )
        self._glib_thread.start()
        ready_evt.wait(timeout=3.0)

    def status(self) -> dict[str, Any]:
        with self._lock:
            h264_ready = bool(self._fmp4_init and self._fmp4_seq > 0)
            return {
                "state": self.state,
                "active": self.state == "active",
                "error": self.error_message or self._gi_error,
                "gst_ready": self._gst_ready,
                "gtk_clipboard": self._gtk_ready,
                "width": self.width,
                "height": self.height,
                "stream_node": self.stream_node,
                "frame_seq": self._frame_seq,
                "frame_age_ms": int((time.time() - self._frame_ts) * 1000) if self._frame_ts else None,
                "h264_ready": h264_ready,
                "h264_mime": self._fmp4_mime,
                "h264_codec": self._fmp4_codec_name,
                "h264_fps": round(self._fmp4_fps, 1),
                "h264_seq": self._fmp4_seq,
                "has_restore_token": RESTORE_TOKEN_PATH.exists(),
                "needs_reauth": self._needs_reauth,
                "fps": self._enc_fps,
                "quality": 75,
            }

    def _clear_restore_token(self) -> None:
        try:
            if RESTORE_TOKEN_PATH.exists():
                RESTORE_TOKEN_PATH.unlink()
        except Exception:
            pass

    def _load_restore_token(self) -> str:
        if RESTORE_TOKEN_PATH.exists():
            try:
                return RESTORE_TOKEN_PATH.read_text(encoding="utf-8").strip()
            except Exception:
                return ""
        return ""

    def _save_restore_token(self, token: str) -> None:
        if not token:
            return
        try:
            RESTORE_TOKEN_PATH.write_text(token + "\n", encoding="utf-8")
            os.chmod(RESTORE_TOKEN_PATH, 0o600)
        except Exception as exc:
            logger.warning("Failed to save restore token: %s", exc)

    def _portal_request(
        self,
        bus,
        iface: str,
        method: str,
        args_variant,
        handle_token: str,
        timeout: float = 90.0,
    ) -> tuple[int, dict[str, Any]]:
        from gi.repository import Gio

        unique = bus.get_unique_name().lstrip(":").replace(".", "_")
        req_path = f"{PORTAL_PATH}/request/{unique}/{handle_token}"

        done_evt = threading.Event()
        result_box: dict[str, Any] = {"code": -1, "results": {}}

        def _on_response(_conn, _sender, _obj_path, _iface_name, _sig_name, params):
            try:
                code, results = params.unpack()
                result_box["code"] = int(code)
                result_box["results"] = results if isinstance(results, dict) else {}
            finally:
                done_evt.set()

        sub_id = bus.signal_subscribe(
            PORTAL_BUS,
            IFACE_REQUEST,
            "Response",
            req_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            _on_response,
        )
        try:
            bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                iface,
                method,
                args_variant,
                None,
                Gio.DBusCallFlags.NONE,
                30000,
                None,
            )
            if not done_evt.wait(timeout):
                raise TimeoutError(f"Portal {iface}.{method} 等待授权超时 ({timeout}s)")
            return result_box["code"], result_box["results"]
        finally:
            bus.signal_unsubscribe(sub_id)

    def start(self, force_reprompt: bool = False, auto_reprompt_on_stale: bool = False) -> dict[str, Any]:
        if not self._gst_ready:
            with self._lock:
                self.state = "error"
                self.error_message = self._gi_error or "GStreamer PipeWire 不可用"
            return self.status()

        with self._lock:
            if self.state in ("active", "authorizing"):
                return self.status()
            self.state = "authorizing"
            self.error_message = ""

        used_restore_token = False
        stale_token_retry = False
        try:
            from gi.repository import Gio, GLib

            self._ensure_glib_loop()
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._bus = bus

            # 1. CreateSession
            ht1 = f"tr_cs_{secrets.token_hex(6)}"
            st1 = f"tr_sess_{secrets.token_hex(6)}"
            code, res = self._portal_request(
                bus,
                IFACE_REMOTE_DESKTOP,
                "CreateSession",
                GLib.Variant(
                    "(a{sv})",
                    (
                        {
                            "handle_token": GLib.Variant("s", ht1),
                            "session_handle_token": GLib.Variant("s", st1),
                        },
                    ),
                ),
                ht1,
                timeout=20.0,
            )
            if code != 0 or "session_handle" not in res:
                raise RuntimeError(f"CreateSession 失败 (code={code})")
            session_handle = str(res["session_handle"])
            # Register session_handle IMMEDIATELY so any subsequent error closes it cleanly (0 Mutter leaks!)
            with self._lock:
                self.session_handle = session_handle

            # 2. SelectDevices
            ht2 = f"tr_sd_{secrets.token_hex(6)}"
            dev_opts: dict[str, Any] = {
                "handle_token": GLib.Variant("s", ht2),
                "types": GLib.Variant("u", 3),
                "persist_mode": GLib.Variant("u", 2),
            }
            restore_token = "" if force_reprompt else self._load_restore_token()
            if restore_token:
                used_restore_token = True
                dev_opts["restore_token"] = GLib.Variant("s", restore_token)

            try:
                code, _ = self._portal_request(
                    bus,
                    IFACE_REMOTE_DESKTOP,
                    "SelectDevices",
                    GLib.Variant("(oa{sv})", (session_handle, dev_opts)),
                    ht2,
                    timeout=20.0,
                )
            except Exception:
                used_restore_token = False
                ht2_fb = f"tr_sd_{secrets.token_hex(6)}"
                code, _ = self._portal_request(
                    bus,
                    IFACE_REMOTE_DESKTOP,
                    "SelectDevices",
                    GLib.Variant(
                        "(oa{sv})",
                        (
                            session_handle,
                            {
                                "handle_token": GLib.Variant("s", ht2_fb),
                                "types": GLib.Variant("u", 3),
                            },
                        ),
                    ),
                    ht2_fb,
                    timeout=20.0,
                )
            if code != 0:
                raise RuntimeError(f"SelectDevices 失败 (code={code})")

            # 3. ScreenCast.SelectSources (never pass persist_mode here on GNOME 46)
            ht3 = f"tr_ss_{secrets.token_hex(6)}"
            src_opts: dict[str, Any] = {
                "handle_token": GLib.Variant("s", ht3),
                "types": GLib.Variant("u", 1),
                "multiple": GLib.Variant("b", False),
                "cursor_mode": GLib.Variant("u", 2),
            }

            code, _ = self._portal_request(
                bus,
                IFACE_SCREENCAST,
                "SelectSources",
                GLib.Variant("(oa{sv})", (session_handle, src_opts)),
                ht3,
                timeout=20.0,
            )
            if code != 0:
                raise RuntimeError(f"SelectSources 失败 (code={code})")

            # 4. RemoteDesktop.Start
            ht4 = f"tr_st_{secrets.token_hex(6)}"
            code, start_res = self._portal_request(
                bus,
                IFACE_REMOTE_DESKTOP,
                "Start",
                GLib.Variant(
                    "(osa{sv})",
                    (session_handle, "", {"handle_token": GLib.Variant("s", ht4)}),
                ),
                ht4,
                timeout=120.0,
            )
            if code != 0:
                if code == 1:
                    self._needs_reauth = True
                    raise RuntimeError("用户在 Ubuntu 桌面取消了屏幕共享授权弹窗")
                raise RuntimeError(f"RemoteDesktop.Start 失败 (code={code})")

            streams = start_res.get("streams") or []
            if not streams:
                if used_restore_token:
                    # GNOME 46 post-reboot / monitor-change stale token returns devices without streams!
                    # NEVER overwrite disk with a broken stream-less token; purge it and request fresh auth!
                    logger.warning("Portal restore_token returned 0 streams (stale post-reboot token); purging token")
                    self._clear_restore_token()
                    self._needs_reauth = True
                    if auto_reprompt_on_stale:
                        stale_token_retry = True
                raise RuntimeError("桌面屏幕共享授权已失效（系统重启后需重新点一次「共享」授权）")

            node_id, props = streams[0]
            node_id = int(node_id)
            size = props.get("size") if isinstance(props, dict) else None
            width, height = (int(size[0]), int(size[1])) if size and len(size) == 2 else (1920, 1080)

            # 5. OpenPipeWireRemote -> FD
            ret_val, fd_list = bus.call_with_unix_fd_list_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                IFACE_SCREENCAST,
                "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (session_handle, {})),
                GLib.VariantType("(h)"),
                Gio.DBusCallFlags.NONE,
                15000,
                None,
                None,
            )
            fd_index = int(ret_val.unpack()[0])
            raw_fd = fd_list.get(fd_index)
            pw_fd = os.dup(raw_fd)

            # Save restore_token ONLY AFTER verifying both streams AND PipeWire FD succeeded!
            new_token = start_res.get("restore_token")
            if isinstance(new_token, str) and new_token:
                self._save_restore_token(new_token)

            with self._lock:
                self.session_handle = session_handle
                self.stream_node = node_id
                self.width = width
                self.height = height
                self._pw_fd = pw_fd
                self._needs_reauth = False

            # 6. Start lightweight 10fps AI-snapshot GStreamer pipeline
            self._fmp4_codec_name = "jpeg-ondemand"
            self._start_gstreamer(pw_fd, node_id)

            with self._lock:
                self.state = "active"
                self.error_message = ""
            logger.info("Portal desktop active (low-overhead 10fps AI snapshot): node=%s size=%sx%s", node_id, width, height)
            return self.status()
        except Exception as exc:
            if not stale_token_retry:
                logger.exception("Failed to start portal desktop session")
            self.stop()
            if stale_token_retry:
                logger.info("Retrying portal start with fresh interactive authorization dialog")
                return self.start(force_reprompt=True, auto_reprompt_on_stale=False)
            err_s = str(exc)
            with self._lock:
                self.state = "error"
                self.error_message = err_s
            if "code=2" in err_s or "inhibited" in err_s.lower():
                self._schedule_inhibited_retry()
            return self.status()

    def _start_ffmpeg_h264(self) -> None:
        """Spawn persistent AMD Radeon 8060S h264_vaapi fragmented MP4 encoder."""
        self._stop_ffmpeg_h264()
        w, h, fps = self._enc_w, self._enc_h, self._enc_fps

        use_vaapi = os.path.exists("/dev/dri/renderD128")
        if use_vaapi:
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-init_hw_device",
                "vaapi=va:/dev/dri/renderD128",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "nv12",
                "-s",
                f"{w}x{h}",
                "-r",
                str(fps),
                "-i",
                "pipe:0",
                "-vf",
                "hwupload",
                "-c:v",
                "h264_vaapi",
                "-profile:v",
                "constrained_baseline",
                "-level",
                "31",
                "-bf",
                "0",
                "-g",
                "15",
                "-b:v",
                "3000k",
                "-maxrate",
                "4500k",
                "-bufsize",
                "1500k",
                "-movflags",
                "+frag_every_frame+empty_moov+default_base_moof+skip_trailer",
                "-f",
                "mp4",
                "pipe:1",
            ]
            codec_label = "h264_vaapi"
        else:
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "nv12",
                "-s",
                f"{w}x{h}",
                "-r",
                str(fps),
                "-i",
                "pipe:0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-profile:v",
                "baseline",
                "-bf",
                "0",
                "-g",
                str(fps),
                "-b:v",
                "2500k",
                "-movflags",
                "+frag_every_frame+empty_moov+default_base_moof+skip_trailer",
                "-f",
                "mp4",
                "pipe:1",
            ]
            codec_label = "libx264"

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            self._ffmpeg_proc = proc
            self._fmp4_codec_name = codec_label
            threading.Thread(
                target=self._read_fmp4_boxes,
                args=(proc,),
                name="fmp4-box-reader",
                daemon=True,
            ).start()
            threading.Thread(
                target=self._log_ffmpeg_stderr,
                args=(proc,),
                name="fmp4-stderr",
                daemon=True,
            ).start()
        except Exception as exc:
            logger.warning("Failed to start ffmpeg H.264 encoder, falling back to JPEG: %s", exc)
            self._ffmpeg_proc = None
            self._fmp4_codec_name = "jpeg"

    def _log_ffmpeg_stderr(self, proc: subprocess.Popen) -> None:
        if not proc.stderr:
            return
        try:
            for line in iter(proc.stderr.readline, b""):
                msg = line.decode("utf-8", "ignore").strip()
                if msg:
                    logger.warning("ffmpeg-h264: %s", msg)
        except Exception:
            pass

    def _read_exact(self, stream, size: int) -> bytes:
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                return b""
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_fmp4_boxes(self, proc: subprocess.Popen) -> None:
        """Parse MP4 boxes from ffmpeg stdout into init (ftyp+moov) and per-frame (moof+mdat) packets."""
        assert proc.stdout is not None
        ftyp_box = b""
        pending_moof = b""
        fps_t0 = time.monotonic()
        fps_frames = 0

        try:
            while True:
                hdr = self._read_exact(proc.stdout, 8)
                if len(hdr) < 8:
                    break
                box_size, box_type_raw = struct.unpack(">I4s", hdr)
                box_type = box_type_raw.decode("ascii", "ignore")
                if box_size < 8:
                    break
                body = self._read_exact(proc.stdout, box_size - 8)
                if len(body) < box_size - 8:
                    break
                box = hdr + body

                if box_type == "ftyp":
                    ftyp_box = box
                elif box_type == "moov":
                    init_seg = ftyp_box + box
                    mime = _extract_avc_mime(box)
                    with self._video_cond:
                        self._fmp4_init = init_seg
                        self._fmp4_mime = mime
                        self._video_cond.notify_all()
                    logger.info("fMP4 init ready (%d bytes, %s)", len(init_seg), mime)
                elif box_type == "moof":
                    pending_moof = box
                elif box_type == "mdat" and pending_moof:
                    frag = pending_moof + box
                    is_key = _mdat_has_idr(box)
                    pending_moof = b""

                    fps_frames += 1
                    now = time.monotonic()
                    if now - fps_t0 >= 1.5:
                        cur_fps = fps_frames / (now - fps_t0)
                        fps_t0 = now
                        fps_frames = 0
                    else:
                        cur_fps = None

                    with self._video_cond:
                        if is_key:
                            self._fmp4_gop = [frag]
                        else:
                            self._fmp4_gop.append(frag)
                            if len(self._fmp4_gop) > 90:
                                self._fmp4_gop = self._fmp4_gop[-90:]
                        self._fmp4_seq += 1
                        self._fmp4_ts = time.time()
                        if cur_fps is not None:
                            self._fmp4_fps = cur_fps
                        self._video_cond.notify_all()
        except Exception as exc:
            logger.warning("fMP4 reader stopped: %s", exc)

    def _stop_ffmpeg_h264(self) -> None:
        proc = self._ffmpeg_proc
        self._ffmpeg_proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        with self._video_cond:
            self._fmp4_init = b""
            self._fmp4_gop = []
            self._fmp4_seq = 0
            self._fmp4_fps = 0.0

    def _start_gstreamer(self, pw_fd: int, node_id: int) -> None:
        from gi.repository import Gst

        w, h = self._enc_w, self._enc_h

        # Single-track ultra-low-overhead 10fps 1280x720 JPEG pipeline for AI Vision / OCR:
        # 100ms frame freshness keeps settle-polling & desktop_scroll_find crisp while using 0% GPU encoder!
        pipe_desc = (
            f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true keepalive-time=250 ! "
            f"videorate drop-only=true ! video/x-raw,framerate=10/1 ! "
            f"videoscale ! video/x-raw,width={w},height={h} ! "
            f"videoconvert ! jpegenc quality=72 ! "
            f"appsink name=jpeg_sink emit-signals=true max-buffers=1 drop=true sync=false"
        )
        pipeline = Gst.parse_launch(pipe_desc)
        jpeg_sink = pipeline.get_by_name("jpeg_sink")

        def _on_jpeg_sample(appsink):
            sample = appsink.emit("pull-sample")
            if sample is None:
                return Gst.FlowReturn.OK
            buf = sample.get_buffer()
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    data = bytes(mapinfo.data)
                finally:
                    buf.unmap(mapinfo)
                with self._frame_cond:
                    self._latest_jpeg = data
                    self._frame_seq += 1
                    self._frame_ts = time.time()
                    self._frame_cond.notify_all()
            return Gst.FlowReturn.OK

        jpeg_sink.connect("new-sample", _on_jpeg_sample)
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("GStreamer PipeWire 推流管道启动失败")
        self._pipeline = pipeline

    def stop(self) -> dict[str, Any]:
        with self._lock:
            pipeline = self._pipeline
            self._pipeline = None
            bus = self._bus
            session_handle = self.session_handle
            self.session_handle = ""
            self.stream_node = 0
            pw_fd = self._pw_fd
            self._pw_fd = None
            self.state = "idle"

        if pipeline is not None:
            try:
                from gi.repository import Gst

                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
        self._stop_ffmpeg_h264()
        if pw_fd is not None:
            try:
                os.close(pw_fd)
            except OSError:
                pass
        if bus is not None and session_handle:
            try:
                from gi.repository import Gio

                bus.call_sync(
                    PORTAL_BUS,
                    session_handle,
                    IFACE_SESSION,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                )
            except Exception:
                pass
        return self.status()

    # ---- Video accessors ----

    def get_latest_frame(self) -> tuple[bytes, int, int, int]:
        with self._frame_cond:
            return self._latest_jpeg, self._frame_seq, self.width, self.height

    def wait_next_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[bytes, int]:
        with self._frame_cond:
            if self._frame_seq == last_seq:
                self._frame_cond.wait(timeout=timeout)
            return self._latest_jpeg, self._frame_seq

    def get_fmp4_bootstrap(self, timeout: float = 3.0) -> tuple[bytes, str, list[bytes], int]:
        """Return (init_seg, mime, current_gop_chunks, latest_seq)."""
        deadline = time.monotonic() + timeout
        with self._video_cond:
            while not (self._fmp4_init and self._fmp4_gop):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._video_cond.wait(timeout=rem)
            return self._fmp4_init, self._fmp4_mime, list(self._fmp4_gop), self._fmp4_seq

    def wait_next_fmp4(self, last_seq: int, timeout: float = 1.0) -> tuple[list[bytes], int]:
        """Return any newly arrived fMP4 fragments since last_seq."""
        with self._video_cond:
            if self._fmp4_seq == last_seq:
                self._video_cond.wait(timeout=timeout)
            if self._fmp4_seq <= last_seq or not self._fmp4_gop:
                return [], self._fmp4_seq
            delta = self._fmp4_seq - last_seq
            if delta >= len(self._fmp4_gop):
                # Missed a GOP boundary; send whole current GOP starting from keyframe
                return list(self._fmp4_gop), self._fmp4_seq
            return list(self._fmp4_gop[-delta:]), self._fmp4_seq

    # ---- Native GNOME Wayland Clipboard (GTK3 on GLib main loop) ----

    def set_clipboard(self, text: str) -> bool:
        if not self._gtk_ready:
            return False
        self._ensure_glib_loop()
        from gi.repository import Gdk, GLib, Gtk

        done = threading.Event()
        ok_box = {"ok": False}

        def _do():
            try:
                cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                cb.set_text(text, -1)
                cb.store()
                disp = Gdk.Display.get_default()
                if disp is not None:
                    disp.flush()
                ok_box["ok"] = True
            except Exception as exc:
                logger.warning("set_clipboard failed: %s", exc)
            finally:
                done.set()
            return False

        GLib.idle_add(_do)
        done.wait(timeout=2.0)
        return ok_box["ok"]

    def get_clipboard(self) -> str:
        if not self._gtk_ready:
            return ""
        self._ensure_glib_loop()
        from gi.repository import Gdk, GLib, Gtk

        done = threading.Event()
        box = {"text": ""}

        def _do():
            try:
                cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                val = cb.wait_for_text()
                box["text"] = val or ""
            except Exception as exc:
                logger.warning("get_clipboard failed: %s", exc)
            finally:
                done.set()
            return False

        GLib.idle_add(_do)
        done.wait(timeout=2.5)
        return box["text"]

    def paste_text(self, text: str, terminal_mode: bool = False, press_enter: bool = False) -> bool:
        """Write text to Wayland clipboard and paste into focused window (works for Chinese in all apps)."""
        if not text:
            return False
        if not self.set_clipboard(text):
            # Fallback to direct keysym typing if clipboard unavailable
            self._type_keysyms(text)
            if press_enter:
                self.tap_key("Return")
            return False
        time.sleep(0.05)
        if terminal_mode:
            self.press_combo(["Control_L", "Shift_L", "v"])
        else:
            self.press_combo(["Control_L", "v"])
        if press_enter:
            time.sleep(0.05)
            self.tap_key("Return")
        return True

    # ---- Input Injection via xdg-desktop-portal RemoteDesktop (Zero sudo) ----

    def _call_rd(self, method: str, variant) -> None:
        with self._lock:
            if self.state != "active" or not self._bus or not self.session_handle:
                raise RuntimeError("桌面共享尚未授权，请先点击「开启屏幕共享」")
            bus = self._bus
        from gi.repository import Gio

        bus.call_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            IFACE_REMOTE_DESKTOP,
            method,
            variant,
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
        )

    def move_mouse_norm(self, nx: float, ny: float) -> tuple[float, float]:
        from gi.repository import GLib

        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        x = nx * self.width
        y = ny * self.height
        self._call_rd(
            "NotifyPointerMotionAbsolute",
            GLib.Variant("(oa{sv}udd)", (self.session_handle, {}, self.stream_node, x, y)),
        )
        return x, y

    def move_mouse_rel(self, dx: float, dy: float) -> None:
        from gi.repository import GLib

        self._call_rd(
            "NotifyPointerMotion",
            GLib.Variant("(oa{sv}dd)", (self.session_handle, {}, float(dx), float(dy))),
        )

    def mouse_button(self, button: str, pressed: bool) -> None:
        from gi.repository import GLib

        code = BTN_MAP.get(button, 272)
        state = 1 if pressed else 0
        self._call_rd(
            "NotifyPointerButton",
            GLib.Variant("(oa{sv}iu)", (self.session_handle, {}, int(code), int(state))),
        )

    def click_norm(
        self,
        nx: float,
        ny: float,
        button: str = "left",
        double: bool = False,
        clicks: int | None = None,
    ) -> tuple[float, float]:
        x, y = self.move_mouse_norm(nx, ny)
        time.sleep(0.015)
        times = max(1, min(3, int(clicks))) if clicks is not None else (2 if double else 1)
        for i in range(times):
            self.mouse_button(button, True)
            time.sleep(0.025)
            self.mouse_button(button, False)
            if i < times - 1:
                time.sleep(0.055)
        return x, y

    def hover_norm(self, nx: float, ny: float) -> tuple[float, float]:
        """Move pointer to normalized (nx, ny) without clicking (reveals hover menus/tooltips)."""
        return self.move_mouse_norm(nx, ny)

    def drag_norm(
        self,
        nx1: float,
        ny1: float,
        nx2: float,
        ny2: float,
        button: str = "left",
        duration: float = 0.25,
        steps: int = 12,
    ) -> tuple[tuple[float, float], tuple[float, float]]:
        """
        Smooth pointer drag from (nx1, ny1) to (nx2, ny2) with guaranteed button release
        inside `finally` so the mouse can NEVER get stuck held down on error.
        """
        sx, sy = self.move_mouse_norm(nx1, ny1)
        time.sleep(0.03)
        n_steps = max(4, min(30, int(steps)))
        step_dt = max(0.008, min(0.04, float(duration) / float(n_steps)))
        ex, ey = sx, sy
        pressed = False
        try:
            self.mouse_button(button, True)
            pressed = True
            time.sleep(0.025)
            for i in range(1, n_steps + 1):
                t = i / float(n_steps)
                cx = nx1 + (nx2 - nx1) * t
                cy = ny1 + (ny2 - ny1) * t
                ex, ey = self.move_mouse_norm(cx, cy)
                time.sleep(step_dt)
            time.sleep(0.025)
        finally:
            if pressed:
                try:
                    self.mouse_button(button, False)
                except Exception:
                    pass
        return (sx, sy), (ex, ey)

    def scroll_at_norm(self, nx: float, ny: float, dx: float = 0.0, dy: float = 0.0) -> tuple[float, float]:
        """Move pointer to target pane (nx, ny) before scrolling so multi-pane apps always scroll the right pane."""
        x, y = self.move_mouse_norm(nx, ny)
        time.sleep(0.025)
        self.scroll(dx=dx, dy=dy)
        return x, y

    def click_here(self, button: str = "left", double: bool = False) -> None:
        times = 2 if double else 1
        for i in range(times):
            self.mouse_button(button, True)
            time.sleep(0.025)
            self.mouse_button(button, False)
            if i == 0 and double:
                time.sleep(0.06)

    def scroll(self, dx: float = 0.0, dy: float = 0.0) -> None:
        from gi.repository import GLib

        if abs(dy) >= 0.01:
            steps = int(round(dy))
            if steps == 0:
                steps = 1 if dy > 0 else -1
            self._call_rd(
                "NotifyPointerAxisDiscrete",
                GLib.Variant("(oa{sv}ui)", (self.session_handle, {}, 0, steps)),
            )
        if abs(dx) >= 0.01:
            steps = int(round(dx))
            if steps == 0:
                steps = 1 if dx > 0 else -1
            self._call_rd(
                "NotifyPointerAxisDiscrete",
                GLib.Variant("(oa{sv}ui)", (self.session_handle, {}, 1, steps)),
            )

    def key_event(self, key: str, pressed: bool) -> None:
        from gi.repository import GLib

        ks = key_to_keysym(key)
        if ks is None:
            return
        self._call_rd(
            "NotifyKeyboardKeysym",
            GLib.Variant("(oa{sv}iu)", (self.session_handle, {}, int(ks), 1 if pressed else 0)),
        )

    def tap_key(self, key: str) -> None:
        self.key_event(key, True)
        time.sleep(0.02)
        self.key_event(key, False)

    def press_combo(self, keys: list[str]) -> None:
        valid = [k for k in keys if key_to_keysym(k) is not None]
        for k in valid:
            self.key_event(k, True)
            time.sleep(0.02)
        for k in reversed(valid):
            self.key_event(k, False)
            time.sleep(0.015)

    def _type_keysyms(self, text: str) -> None:
        for ch in text:
            if ch == "\n":
                self.tap_key("Return")
            elif ch == "\t":
                self.tap_key("Tab")
            else:
                self.tap_key(ch)
            time.sleep(0.012)

    def type_text(self, text: str) -> None:
        """Type ASCII directly or paste via Wayland clipboard when non-ASCII/Chinese/multi-line."""
        if not text:
            return
        has_non_ascii = any(ord(ch) > 127 for ch in text)
        if has_non_ascii or len(text) > 12 or "\n" in text:
            self.paste_text(text, terminal_mode=False, press_enter=False)
        else:
            self._type_keysyms(text)


if sys.platform == "win32":
    from .windows_desktop import WindowsDesktopController

    portal_desktop: Any = WindowsDesktopController()
else:
    portal_desktop = PortalDesktopController()
