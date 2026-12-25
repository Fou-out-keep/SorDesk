from __future__ import annotations

"""
Native Windows 10/11 Desktop Capture + Input Injection + Clipboard Controller.
Implements the exact same public interface as `PortalDesktopController` (Linux GNOME Wayland)
so the entire AI engine runs seamlessly on Windows with zero authorization popups:
  - 10fps screen capture via `mss` (DXGI/GDI) with PIL.ImageGrab fallback
  - DPI-aware Win32 `SendInput` mouse & keyboard injection (0 external EXE deps)
  - Native Win32 Unicode clipboard (`CF_UNICODETEXT`) for 100% reliable Chinese input
"""

import ctypes
from ctypes import wintypes
import io
import logging
import sys
import threading
import time
from typing import Any

from PIL import Image

logger = logging.getLogger("recommend.win_desktop")

# Win32 SendInput constants
_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1

_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_MOUSEEVENTF_ABSOLUTE = 0x8000

_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

# Map X11-style / cross-platform key names used by llm_router into Win32 Virtual-Key codes
WIN_VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "return": 0x0D,
    "enter": 0x0D,
    "shift_l": 0xA0,
    "shift": 0x10,
    "control_l": 0xA2,
    "control": 0x11,
    "ctrl": 0x11,
    "alt_l": 0xA4,
    "alt": 0x12,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    " ": 0x20,
    "page_up": 0x21,
    "pageup": 0x21,
    "page_down": 0x22,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "arrowleft": 0x25,
    "up": 0x26,
    "arrowup": 0x26,
    "right": 0x27,
    "arrowright": 0x27,
    "down": 0x28,
    "arrowdown": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "super_l": 0x5B,
    "meta": 0x5B,
    "win": 0x5B,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "plus": 0xBB,
    "equal": 0xBB,
    "=": 0xBB,
    "+": 0xBB,
    "minus": 0xBD,
    "-": 0xBD,
    "volumemute": 0xAD,
    "volumedown": 0xAE,
    "volumeup": 0xAF,
}

_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}


def key_to_win_vk(key: str) -> int | None:
    if not key:
        return None
    low = key.strip().lower()
    if low in WIN_VK_MAP:
        return WIN_VK_MAP[low]
    if len(key) == 1:
        ch = key.upper()
        cp = ord(ch)
        if ord("0") <= cp <= ord("9") or ord("A") <= cp <= ord("Z"):
            return cp
    return None


if sys.platform == "win32":
    ULONG_PTR = ctypes.POINTER(ctypes.c_ulong)

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


class WindowsDesktopController:
    """Native Windows 10/11 screen capture + SendInput + clipboard backend."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._frame_cond = threading.Condition()
        self._latest_jpeg: bytes = b""
        self._frame_seq: int = 0
        self._frame_ts: float = 0.0
        self._stop_evt = threading.Event()
        self._cap_thread: threading.Thread | None = None

        self._enc_w: int = 1280
        self._enc_h: int = 720
        self._enc_fps: int = 10
        self.width: int = 1920
        self.height: int = 1080
        self.state: str = "idle"
        self.error_message: str = ""
        self._needs_reauth: bool = False
        self._enable_dpi_awareness()
        self._refresh_screen_size()

    def _enable_dpi_awareness(self) -> None:
        if sys.platform != "win32":
            return
        try:
            # Per-Monitor V2 DPI awareness so mouse coords & screenshots match 1:1 on 125%/150%/200% displays!
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    def _refresh_screen_size(self) -> None:
        if sys.platform != "win32":
            return
        try:
            u32 = ctypes.windll.user32
            w = int(u32.GetSystemMetrics(0))
            h = int(u32.GetSystemMetrics(1))
            if w >= 320 and h >= 240:
                self.width = w
                self.height = h
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self.state,
                "active": self.state == "active",
                "platform": "windows",
                "error": self.error_message,
                "gst_ready": True,
                "gtk_clipboard": True,
                "width": self.width,
                "height": self.height,
                "stream_node": 1,
                "frame_seq": self._frame_seq,
                "frame_age_ms": int((time.time() - self._frame_ts) * 1000) if self._frame_ts else None,
                "h264_ready": False,
                "h264_mime": 'video/mp4; codecs="avc1.42401F"',
                "h264_codec": "jpeg-dxgi",
                "h264_fps": 0.0,
                "h264_seq": 0,
                "has_restore_token": True,
                "needs_reauth": False,
                "fps": self._enc_fps,
                "quality": 72,
            }

    def start(self, force_reprompt: bool = False, auto_reprompt_on_stale: bool = False) -> dict[str, Any]:
        del force_reprompt, auto_reprompt_on_stale
        with self._lock:
            if self.state == "active" and self._cap_thread and self._cap_thread.is_alive():
                return self.status()
            self._stop_evt.clear()
            self._refresh_screen_size()
            self.state = "active"
            self.error_message = ""
            self._cap_thread = threading.Thread(target=self._capture_loop, name="win-dxgi-capture", daemon=True)
            self._cap_thread.start()
        logger.info("Windows desktop capture active (10fps): %dx%d", self.width, self.height)
        return self.status()

    def stop(self) -> dict[str, Any]:
        self._stop_evt.set()
        t = self._cap_thread
        if t and t.is_alive():
            t.join(timeout=1.5)
        with self._lock:
            self._cap_thread = None
            self.state = "idle"
        return self.status()

    def _capture_loop(self) -> None:
        sct = None
        use_mss = False
        try:
            import mss  # type: ignore[import-not-found]

            sct = mss.mss()
            use_mss = True
        except Exception:
            use_mss = False

        interval = 1.0 / max(1, self._enc_fps)
        try:
            while not self._stop_evt.is_set():
                t0 = time.perf_counter()
                try:
                    if use_mss and sct is not None:
                        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                        raw = sct.grab(mon)
                        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                    else:
                        from PIL import ImageGrab

                        img = ImageGrab.grab().convert("RGB")
                    ow, oh = img.size
                    self.width, self.height = ow, oh
                    if ow > 1280:
                        nh = max(1, int(round(oh * (1280.0 / float(ow)))))
                        img = img.resize((1280, nh), Image.Resampling.BILINEAR)
                    self._enc_w, self._enc_h = img.size
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=72, optimize=False)
                    data = buf.getvalue()
                    with self._frame_cond:
                        self._latest_jpeg = data
                        self._frame_seq += 1
                        self._frame_ts = time.time()
                        self._frame_cond.notify_all()
                except Exception as exc:
                    self.error_message = str(exc)
                    time.sleep(0.4)
                    continue
                rem = interval - (time.perf_counter() - t0)
                if rem > 0.005:
                    self._stop_evt.wait(rem)
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass

    def get_latest_frame(self) -> tuple[bytes, int, int, int]:
        with self._frame_cond:
            return self._latest_jpeg, self._frame_seq, self.width, self.height

    def wait_next_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[bytes, int]:
        with self._frame_cond:
            if self._frame_seq == last_seq:
                self._frame_cond.wait(timeout=timeout)
            return self._latest_jpeg, self._frame_seq

    # ---- Win32 Clipboard ----

    def set_clipboard(self, text: str) -> bool:
        if sys.platform != "win32":
            return False
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        data = (text or "").encode("utf-16-le") + b"\x00\x00"
        if not u32.OpenClipboard(None):
            return False
        try:
            u32.EmptyClipboard()
            hmem = k32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not hmem:
                return False
            ptr = k32.GlobalLock(hmem)
            if not ptr:
                k32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                k32.GlobalUnlock(hmem)
            u32.SetClipboardData(_CF_UNICODETEXT, hmem)
            return True
        except Exception as exc:
            logger.warning("Windows set_clipboard failed: %s", exc)
            return False
        finally:
            u32.CloseClipboard()

    def get_clipboard(self) -> str:
        if sys.platform != "win32":
            return ""
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        if not u32.OpenClipboard(None):
            return ""
        try:
            hmem = u32.GetClipboardData(_CF_UNICODETEXT)
            if not hmem:
                return ""
            ptr = k32.GlobalLock(hmem)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr) or ""
            finally:
                k32.GlobalUnlock(hmem)
        except Exception as exc:
            logger.warning("Windows get_clipboard failed: %s", exc)
            return ""
        finally:
            u32.CloseClipboard()

    def paste_text(self, text: str, terminal_mode: bool = False, press_enter: bool = False) -> bool:
        if not text:
            return False
        if not self.set_clipboard(text):
            self._type_unicode(text)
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

    # ---- Win32 SendInput Mouse & Keyboard ----

    def _send_mouse(self, dx: int, dy: int, flags: int, mouse_data: int = 0) -> None:
        if sys.platform != "win32":
            return
        inp = _INPUT(
            type=_INPUT_MOUSE,
            union=_INPUT_UNION(mi=_MOUSEINPUT(dx=dx, dy=dy, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=None)),
        )
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def move_mouse_norm(self, nx: float, ny: float) -> tuple[float, float]:
        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        ax = int(round(nx * 65535.0))
        ay = int(round(ny * 65535.0))
        self._send_mouse(ax, ay, _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE)
        return nx * self.width, ny * self.height

    def move_mouse_rel(self, dx: float, dy: float) -> None:
        self._send_mouse(int(round(dx)), int(round(dy)), _MOUSEEVENTF_MOVE)

    def mouse_button(self, button: str, pressed: bool) -> None:
        b = (button or "left").lower()
        if b == "right":
            flag = _MOUSEEVENTF_RIGHTDOWN if pressed else _MOUSEEVENTF_RIGHTUP
        elif b == "middle":
            flag = _MOUSEEVENTF_MIDDLEDOWN if pressed else _MOUSEEVENTF_MIDDLEUP
        else:
            flag = _MOUSEEVENTF_LEFTDOWN if pressed else _MOUSEEVENTF_LEFTUP
        self._send_mouse(0, 0, flag)

    def click_norm(
        self,
        nx: float,
        ny: float,
        button: str = "left",
        double: bool = False,
        clicks: int | None = None,
    ) -> tuple[float, float]:
        px, py = self.move_mouse_norm(nx, ny)
        time.sleep(0.03)
        n = max(1, min(3, int(clicks))) if clicks is not None else (2 if double else 1)
        for i in range(n):
            self.mouse_button(button, True)
            time.sleep(0.025)
            self.mouse_button(button, False)
            if i + 1 < n:
                time.sleep(0.065)
        return px, py

    def click_here(self, button: str = "left", double: bool = False, clicks: int | None = None) -> None:
        n = max(1, min(3, int(clicks))) if clicks is not None else (2 if double else 1)
        for i in range(n):
            self.mouse_button(button, True)
            time.sleep(0.025)
            self.mouse_button(button, False)
            if i + 1 < n:
                time.sleep(0.065)

    def hover_norm(self, nx: float, ny: float) -> tuple[float, float]:
        return self.move_mouse_norm(nx, ny)

    def drag_norm(
        self,
        nx1: float,
        ny1: float,
        nx2: float,
        ny2: float,
        button: str = "left",
        duration: float = 0.28,
        steps: int = 12,
    ) -> tuple[tuple[float, float], tuple[float, float]]:
        steps = max(4, min(30, int(steps)))
        step_sleep = max(0.008, min(0.06, float(duration) / float(steps)))
        p_start = self.move_mouse_norm(nx1, ny1)
        time.sleep(0.04)
        self.mouse_button(button, True)
        p_end = p_start
        try:
            time.sleep(0.03)
            for i in range(1, steps + 1):
                t = i / float(steps)
                p_end = self.move_mouse_norm(nx1 + (nx2 - nx1) * t, ny1 + (ny2 - ny1) * t)
                time.sleep(step_sleep)
        finally:
            self.mouse_button(button, False)
        return p_start, p_end

    def scroll(self, dx: float = 0.0, dy: float = 0.0) -> None:
        # Portal convention: positive dy = scroll DOWN -> Win32 WHEEL_DELTA negative!
        if abs(dy) > 0.01:
            delta = int(round(-dy * 120))
            self._send_mouse(0, 0, _MOUSEEVENTF_WHEEL, mouse_data=delta & 0xFFFFFFFF)
        if abs(dx) > 0.01:
            delta_x = int(round(dx * 120))
            self._send_mouse(0, 0, _MOUSEEVENTF_HWHEEL, mouse_data=delta_x & 0xFFFFFFFF)

    def scroll_at_norm(self, nx: float, ny: float, dx: float = 0.0, dy: float = 0.0) -> tuple[float, float]:
        px, py = self.move_mouse_norm(nx, ny)
        time.sleep(0.025)
        self.scroll(dx=dx, dy=dy)
        return px, py

    def key_event(self, key: str, pressed: bool) -> None:
        if sys.platform != "win32":
            return
        vk = key_to_win_vk(key)
        if vk is None:
            return
        flags = (_KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0) | (0 if pressed else _KEYEVENTF_KEYUP)
        inp = _INPUT(
            type=_INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)),
        )
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def tap_key(self, key: str) -> None:
        self.key_event(key, True)
        time.sleep(0.02)
        self.key_event(key, False)

    def press_combo(self, keys: list[str]) -> None:
        valid = [k for k in keys if key_to_win_vk(k) is not None]
        for k in valid:
            self.key_event(k, True)
            time.sleep(0.02)
        for k in reversed(valid):
            self.key_event(k, False)
            time.sleep(0.015)

    def _type_unicode(self, text: str) -> None:
        if sys.platform != "win32":
            return
        for ch in text:
            if ch == "\n":
                self.tap_key("Return")
                continue
            if ch == "\t":
                self.tap_key("Tab")
                continue
            code = ord(ch)
            for flag in (_KEYEVENTF_UNICODE, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP):
                inp = _INPUT(
                    type=_INPUT_KEYBOARD,
                    union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=flag, time=0, dwExtraInfo=None)),
                )
                ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
            time.sleep(0.01)

    def type_text(self, text: str) -> None:
        if not text:
            return
        has_non_ascii = any(ord(ch) > 127 for ch in text)
        if has_non_ascii or len(text) > 12 or "\n" in text:
            self.paste_text(text, terminal_mode=False, press_enter=False)
        else:
            self._type_unicode(text)
