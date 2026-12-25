from __future__ import annotations

import concurrent.futures
from difflib import SequenceMatcher
import logging
import sys
import threading
import time
from typing import Any, Callable, TypeVar

logger = logging.getLogger("recommend.atspi")

T = TypeVar("T")

# Apps known to either represent shell chrome or hang/timeout on deep AT-SPI D-Bus traversal
_SKIP_ACTIVE_APPS = {"gnome-shell", "token-monitor", "xdg-desktop-portal-gnome"}
_SLOW_APP_BLACKLIST_DEFAULT = {"rustdesk"}
_SLOW_APP_UNTIL: dict[str, float] = {}

# CRITICAL: libatspi / libdbus-1 are NOT thread-safe!
# Every single Atspi.* call in the entire process MUST execute sequentially on ONE dedicated OS thread
# guarded by a mutex so concurrent asyncio.to_thread() calls can NEVER corrupt dbus_message_unref refcounts.
_ATSPI_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="atspi_dbus_serial",
)
_ATSPI_LOCK = threading.Lock()
_ATSPI_THREAD_ID: int | None = None


def _run_serialized(fn: Callable[[], T]) -> T:
    """Run `fn` strictly on the single dedicated AT-SPI OS thread, serialized with `_ATSPI_LOCK`."""
    global _ATSPI_THREAD_ID
    if _ATSPI_THREAD_ID is not None and threading.get_ident() == _ATSPI_THREAD_ID:
        return fn()

    def _wrapped() -> T:
        global _ATSPI_THREAD_ID
        _ATSPI_THREAD_ID = threading.get_ident()
        with _ATSPI_LOCK:
            return fn()

    return _ATSPI_EXECUTOR.submit(_wrapped).result()


def _match_score(query: str, label: str) -> float:
    q = (query or "").strip().lower()
    t = (label or "").strip().lower()
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    qs = q.replace(" ", "")
    ts = t.replace(" ", "")
    if qs and ts and qs == ts:
        return 0.98
    if q in t:
        return 0.85 + 0.12 * (len(q) / max(1, len(t)))
    if qs and ts and qs in ts:
        return 0.82 + 0.12 * (len(qs) / max(1, len(ts)))
    if t in q and len(t) >= 2:
        return 0.65 + 0.12 * (len(t) / max(1, len(q)))
    if qs and ts and len(qs) >= 2 and len(ts) >= 2:
        seq = SequenceMatcher(None, qs, ts).ratio()
        if seq >= 0.72:
            return round(seq * 0.82, 4)
    return 0.0


class AtspiControlScanner:
    """
    Tier-2 Thread-Safe Single-Threaded Native Desktop Control Tree Scanner (Linux GNOME Wayland AT-SPI):
      - All libatspi/libdbus calls are serialized onto ONE dedicated OS thread (`_ATSPI_EXECUTOR`)
        to guarantee zero `dbus_message_unref` multi-thread crashes and minimal D-Bus load on gnome-shell.
      - Unified single-pass `snapshot_active_window()` returns active window info + normalized bounds +
        interactive controls in one 8-35ms pass (no duplicate desktop walks!).
      - Enforces a strict wall-clock time budget (`budget_ms=65`) + per-app slow blacklist.
    """

    def __init__(self) -> None:
        self._available: bool | None = None
        self._last_app: str = ""
        self._last_ms: float = 0.0
        self._last_count: int = 0
        self._cache_ts: float = 0.0
        self._cache_items: list[dict[str, Any]] = []
        self._win_info_ts: float = 0.0
        self._win_info_cache: dict[str, str] = {"app": "", "title": "", "summary": ""}
        self._last_win_norm_rect: tuple[float, float, float, float] | None = None
        self._last_win_rect_ts: float = 0.0

    def _check_binding_locked(self) -> bool:
        if self._available is not None:
            return self._available
        if sys.platform == "win32":
            self._available = True
            return True
        try:
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi

            try:
                Atspi.set_timeout(120, 250)
            except Exception:
                pass
            self._available = True
        except Exception:
            self._available = False
        return self._available

    def _win_snapshot_locked(
        self,
        screen_w: int,
        screen_h: int,
        scan_controls: bool,
        budget_ms: float,
        max_controls: int,
    ) -> tuple[dict[str, str], list[dict[str, Any]]]:
        """Single-thread COM STA Windows foreground window + UI Automation (UIA) scanner."""
        import ctypes
        from ctypes import wintypes

        t0 = time.perf_counter()
        sw = max(1, int(screen_w or 1920))
        sh = max(1, int(screen_h or 1080))
        empty_info = {"app": "", "title": "", "summary": ""}
        try:
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            hwnd = u32.GetForegroundWindow()
            if not hwnd:
                return empty_info, []

            length = u32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(max(1, length + 1))
            u32.GetWindowTextW(hwnd, buf, length + 1)
            title = (buf.value or "").strip()[:120]

            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            app_name = ""
            if pid.value:
                hproc = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                if hproc:
                    try:
                        pbuf = ctypes.create_unicode_buffer(260)
                        psz = wintypes.DWORD(260)
                        if k32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psz)):
                            app_name = pbuf.value.rsplit("\\", 1)[-1].rsplit(".", 1)[0]
                    finally:
                        k32.CloseHandle(hproc)

            rect = wintypes.RECT()
            now = time.monotonic()
            if u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                rw = rect.right - rect.left
                rh = rect.bottom - rect.top
                if rw >= 200 and rh >= 150:
                    nx0 = max(0.0, min(1.0, rect.left / float(sw)))
                    ny0 = max(0.0, min(1.0, rect.top / float(sh)))
                    nx1 = max(0.0, min(1.0, rect.right / float(sw)))
                    ny1 = max(0.0, min(1.0, rect.bottom / float(sh)))
                    if (nx1 - nx0) >= 0.15 and (ny1 - ny0) >= 0.15:
                        self._last_win_norm_rect = (nx0, ny0, nx1, ny1)
                        self._last_win_rect_ts = now

            summary = f"{app_name} | {title[:80]}" if (app_name and title) else (app_name or title)
            info = {"app": app_name, "title": title, "summary": summary}
            self._last_app = app_name
            self._win_info_cache = info
            self._win_info_ts = now

            controls: list[dict[str, Any]] = []
            if scan_controls:
                try:
                    import uiautomation as auto  # type: ignore[import-not-found]

                    deadline = t0 + (budget_ms / 1000.0)
                    interactive_types = {
                        "ButtonControl",
                        "EditControl",
                        "MenuItemControl",
                        "TabItemControl",
                        "CheckBoxControl",
                        "RadioButtonControl",
                        "HyperlinkControl",
                        "ListItemControl",
                        "TreeItemControl",
                        "ComboBoxControl",
                    }
                    seen_keys: set[tuple[int, int, str]] = set()
                    with auto.UIAutomationInitializerInThread():
                        root = auto.ControlFromHandle(hwnd)
                        stack = [(root, 0)] if root else []
                        visited = 0
                        while stack and visited < 500 and len(controls) < max_controls:
                            if time.perf_counter() > deadline:
                                break
                            node, depth = stack.pop()
                            visited += 1
                            if depth > 10:
                                continue
                            try:
                                ctype = node.ControlTypeName
                                nm = (node.Name or "").strip()
                                if ctype in interactive_types and nm:
                                    br = node.BoundingRectangle
                                    if br and br.width() >= 6 and br.height() >= 6:
                                        cx = (br.left + br.right) / 2.0
                                        cy = (br.top + br.bottom) / 2.0
                                        if 0 <= cx <= sw and 0 <= cy <= sh:
                                            nx = max(0, min(1000, int(round(cx * 1000.0 / sw))))
                                            ny = max(0, min(1000, int(round(cy * 1000.0 / sh))))
                                            clean = nm.replace("\n", " ")[:48]
                                            dk = (nx // 8, ny // 8, clean.lower())
                                            if dk not in seen_keys:
                                                seen_keys.add(dk)
                                                controls.append(
                                                    {
                                                        "nx": nx,
                                                        "ny": ny,
                                                        "role": ctype.replace("Control", "").lower(),
                                                        "name": clean,
                                                        "app": app_name,
                                                    }
                                                )
                                ch = node.GetFirstChildControl()
                                sibs = []
                                cnt = 0
                                while ch is not None and cnt < 50:
                                    sibs.append(ch)
                                    ch = ch.GetNextSiblingControl()
                                    cnt += 1
                                for snode in reversed(sibs):
                                    stack.append((snode, depth + 1))
                            except Exception:
                                continue
                except Exception:
                    pass

            self._last_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._last_count = len(controls)
            self._cache_items = controls
            self._cache_ts = time.monotonic()
            return dict(info), list(controls)
        except Exception as exc:
            logger.debug("Windows UIA snapshot skipped: %s", exc)
            return empty_info, []

    def _find_active_window_locked(
        self,
        deadline: float,
        sw: int,
        sh: int,
    ) -> tuple[Any | None, dict[str, str]]:
        """Must run inside `_run_serialized`! Finds first ACTIVE non-shell window and caches its info & rect."""
        from gi.repository import Atspi

        empty_info = {"app": "", "title": "", "summary": ""}
        desktop = Atspi.get_desktop(0)
        if not desktop:
            return None, empty_info

        active_win = None
        active_app = ""
        active_title = ""
        n_apps = min(desktop.get_child_count(), 64)
        for i in range(n_apps):
            if time.perf_counter() > deadline:
                break
            app = desktop.get_child_at_index(i)
            if not app:
                continue
            aname = (app.get_name() or "").strip()
            if aname.lower() in _SKIP_ACTIVE_APPS:
                continue
            n_wins = min(app.get_child_count(), 12)
            for j in range(n_wins):
                win = app.get_child_at_index(j)
                if not win:
                    continue
                st = win.get_state_set()
                if st and st.contains(Atspi.StateType.ACTIVE):
                    active_win = win
                    active_app = aname
                    active_title = (win.get_name() or "").strip()[:120]
                    break
            if active_win is not None:
                break

        now = time.monotonic()
        self._last_app = active_app
        if active_win is None:
            self._win_info_cache = empty_info
            self._win_info_ts = now
            self._last_win_norm_rect = None
            return None, empty_info

        summary = f"{active_app} | {active_title[:80]}" if active_title else active_app
        info = {"app": active_app, "title": active_title, "summary": summary}
        self._win_info_cache = info
        self._win_info_ts = now

        # Capture active window screen rectangle (~0.2ms) for MAI-UI-8B ROI cropping & default scroll center
        try:
            wcomp = active_win.get_component_iface()
            if wcomp:
                wext = wcomp.get_extents(Atspi.CoordType.SCREEN)
                if wext.width >= 200 and wext.height >= 150:
                    nx0 = max(0.0, min(1.0, wext.x / float(sw)))
                    ny0 = max(0.0, min(1.0, wext.y / float(sh)))
                    nx1 = max(0.0, min(1.0, (wext.x + wext.width) / float(sw)))
                    ny1 = max(0.0, min(1.0, (wext.y + wext.height) / float(sh)))
                    if (nx1 - nx0) >= 0.15 and (ny1 - ny0) >= 0.15:
                        self._last_win_norm_rect = (nx0, ny0, nx1, ny1)
                        self._last_win_rect_ts = now
        except Exception:
            pass

        return active_win, info

    def get_active_window_info(
        self,
        screen_w: int = 1920,
        screen_h: int = 1080,
        cache_ttl_sec: float = 0.25,
    ) -> dict[str, str]:
        """Thread-safe active window detector (shares single AT-SPI thread & 0.25s cache)."""
        if (time.monotonic() - self._win_info_ts) < cache_ttl_sec:
            return dict(self._win_info_cache)

        def _work() -> dict[str, str]:
            if (time.monotonic() - self._win_info_ts) < cache_ttl_sec:
                return dict(self._win_info_cache)
            if sys.platform == "win32":
                info, _ = self._win_snapshot_locked(screen_w, screen_h, False, 45.0, 0)
                return info
            if not self._check_binding_locked():
                return {"app": "", "title": "", "summary": ""}
            try:
                _, info = self._find_active_window_locked(
                    deadline=time.perf_counter() + 0.045,
                    sw=max(1, int(screen_w or 1920)),
                    sh=max(1, int(screen_h or 1080)),
                )
                return dict(info)
            except Exception as exc:
                logger.debug("AT-SPI active window lookup skipped: %s", exc)
                return {"app": "", "title": "", "summary": ""}

        return _run_serialized(_work)

    def snapshot_active_window(
        self,
        screen_w: int = 1920,
        screen_h: int = 1080,
        scan_controls: bool = True,
        budget_ms: float = 65.0,
        max_nodes: int = 900,
        max_controls: int = 75,
        cache_ttl_sec: float = 0.35,
    ) -> tuple[dict[str, str], list[dict[str, Any]]]:
        """
        Single-pass serialized AT-SPI snapshot: returns (active_win_info, interactive_controls)
        in ONE D-Bus pass instead of two separate desktop walks!
        """
        now = time.monotonic()
        if not scan_controls:
            return self.get_active_window_info(screen_w, screen_h, cache_ttl_sec=cache_ttl_sec), []
        if (now - self._cache_ts) < cache_ttl_sec and (now - self._win_info_ts) < cache_ttl_sec:
            return dict(self._win_info_cache), list(self._cache_items)

        def _work() -> tuple[dict[str, str], list[dict[str, Any]]]:
            n_now = time.monotonic()
            if (n_now - self._cache_ts) < cache_ttl_sec and (n_now - self._win_info_ts) < cache_ttl_sec:
                return dict(self._win_info_cache), list(self._cache_items)
            if sys.platform == "win32":
                return self._win_snapshot_locked(screen_w, screen_h, True, budget_ms, max_controls)
            if not self._check_binding_locked():
                return {"app": "", "title": "", "summary": ""}, []

            t0 = time.perf_counter()
            deadline = t0 + (budget_ms / 1000.0)
            sw = max(1, int(screen_w or 1920))
            sh = max(1, int(screen_h or 1080))
            try:
                from gi.repository import Atspi

                active_win, info = self._find_active_window_locked(deadline=deadline, sw=sw, sh=sh)
                active_app = info.get("app", "")
                if active_win is None:
                    self._last_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self._last_count = 0
                    self._cache_items = []
                    self._cache_ts = time.monotonic()
                    return dict(info), []

                alow = active_app.lower()
                if alow in _SLOW_APP_BLACKLIST_DEFAULT or time.time() < _SLOW_APP_UNTIL.get(alow, 0.0):
                    self._last_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self._last_count = 0
                    self._cache_items = []
                    self._cache_ts = time.monotonic()
                    return dict(info), []

                interactive_roles = {
                    Atspi.Role.PUSH_BUTTON,
                    Atspi.Role.TOGGLE_BUTTON,
                    Atspi.Role.MENU_ITEM,
                    Atspi.Role.CHECK_MENU_ITEM,
                    Atspi.Role.RADIO_MENU_ITEM,
                    Atspi.Role.CHECK_BOX,
                    Atspi.Role.RADIO_BUTTON,
                    Atspi.Role.PAGE_TAB,
                    Atspi.Role.LINK,
                    Atspi.Role.TEXT,
                    Atspi.Role.ENTRY,
                    Atspi.Role.PASSWORD_TEXT,
                    Atspi.Role.COMBO_BOX,
                    Atspi.Role.LIST_ITEM,
                    Atspi.Role.TREE_ITEM,
                    Atspi.Role.ICON,
                    Atspi.Role.MENU,
                    Atspi.Role.SPIN_BUTTON,
                }

                controls: list[dict[str, Any]] = []
                seen_keys: set[tuple[int, int, str]] = set()
                stack = [(active_win, 0)]
                visited = 0
                timed_out = False

                while stack and visited < max_nodes and len(controls) < max_controls:
                    if time.perf_counter() > deadline:
                        timed_out = True
                        break
                    node, depth = stack.pop()
                    visited += 1
                    if depth > 14:
                        continue
                    try:
                        st = node.get_state_set()
                        if st and (not st.contains(Atspi.StateType.VISIBLE) or not st.contains(Atspi.StateType.SHOWING)):
                            continue
                        role = node.get_role()
                        name = (node.get_name() or "").strip()
                        if role in interactive_roles and name:
                            comp = node.get_component_iface()
                            if comp:
                                ext = comp.get_extents(Atspi.CoordType.SCREEN)
                                if ext.width >= 6 and ext.height >= 6 and ext.x >= 0 and ext.y >= 0:
                                    cx = ext.x + ext.width / 2.0
                                    cy = ext.y + ext.height / 2.0
                                    if cx <= sw and cy <= sh:
                                        nx = max(0, min(1000, int(round(cx * 1000.0 / sw))))
                                        ny = max(0, min(1000, int(round(cy * 1000.0 / sh))))
                                        clean_name = name.replace("\n", " ")[:48]
                                        dedup_k = (nx // 8, ny // 8, clean_name.lower())
                                        if dedup_k not in seen_keys:
                                            seen_keys.add(dedup_k)
                                            controls.append(
                                                {
                                                    "nx": nx,
                                                    "ny": ny,
                                                    "role": (node.get_role_name() or "").strip(),
                                                    "name": clean_name,
                                                    "app": active_app,
                                                }
                                            )
                        n_ch = min(node.get_child_count(), 70)
                        for k in range(n_ch - 1, -1, -1):
                            ch = node.get_child_at_index(k)
                            if ch is not None:
                                stack.append((ch, depth + 1))
                    except Exception:
                        continue

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if timed_out and len(controls) == 0 and elapsed_ms > budget_ms * 1.8:
                    _SLOW_APP_UNTIL[alow] = time.time() + 300.0
                    logger.warning("AT-SPI auto-blacklisted slow app '%s' (%.1fms, 0 controls)", active_app, elapsed_ms)

                self._last_ms = round(elapsed_ms, 1)
                self._last_count = len(controls)
                self._cache_ts = time.monotonic()
                self._cache_items = controls
                return dict(info), list(controls)
            except Exception as exc:
                logger.debug("AT-SPI scan skipped: %s", exc)
                self._last_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                self._last_count = 0
                return {"app": "", "title": "", "summary": ""}, []

        return _run_serialized(_work)

    def scan_active_window(
        self,
        screen_w: int = 1920,
        screen_h: int = 1080,
        budget_ms: float = 65.0,
        max_nodes: int = 900,
        max_controls: int = 75,
        cache_ttl_sec: float = 0.35,
    ) -> list[dict[str, Any]]:
        """Scan interactive controls in the currently active window (serialized single-thread)."""
        _, controls = self.snapshot_active_window(
            screen_w=screen_w,
            screen_h=screen_h,
            scan_controls=True,
            budget_ms=budget_ms,
            max_nodes=max_nodes,
            max_controls=max_controls,
            cache_ttl_sec=cache_ttl_sec,
        )
        return controls

    def find_control(
        self,
        target_text: str,
        screen_w: int = 1920,
        screen_h: int = 1080,
        min_score: float = 0.72,
    ) -> dict[str, Any] | None:
        """Fast 10–35ms native UI button/input lookup in the active window."""
        controls = self.scan_active_window(screen_w=screen_w, screen_h=screen_h)
        best: dict[str, Any] | None = None
        best_sc = 0.0
        for c in controls:
            sc = _match_score(target_text, c["name"])
            if sc > best_sc:
                best_sc = sc
                best = c
        if best and best_sc >= min_score:
            return {**best, "score": round(best_sc, 3)}
        return None

    def get_active_window_norm_rect(
        self,
        screen_w: int = 1920,
        screen_h: int = 1080,
        max_age_sec: float = 3.0,
    ) -> tuple[float, float, float, float] | None:
        """
        Return normalized (nx0, ny0, nx1, ny1) bounds of the active foreground window for
        MAI-UI-8B ROI cropping & default scroll targeting. Reuses cached rect in 0ms when fresh.
        """
        if self._last_win_norm_rect is not None and (time.monotonic() - self._last_win_rect_ts) <= max_age_sec:
            return self._last_win_norm_rect
        self.get_active_window_info(screen_w=screen_w, screen_h=screen_h, cache_ttl_sec=0.0)
        return self._last_win_norm_rect

    def format_compact(self, controls: list[dict[str, Any]], limit: int = 32) -> str:
        if not controls:
            return ""
        parts = []
        for c in controls[:limit]:
            role_short = c.get("role", "").replace("push ", "").replace("menu ", "m:")[:10]
            parts.append(f"[{c['nx']},{c['ny']}]{c['name'][:22]}({role_short})")
        return " | ".join(parts)

    def status(self) -> dict[str, Any]:
        ok = _run_serialized(self._check_binding_locked)
        if sys.platform == "win32":
            eng = "Windows UI Automation 原生控件树 (单线程 COM STA · 10–35ms · 0% GPU)"
        else:
            eng = "Linux AT-SPI 原生控件树 (单线程串行 · 10–35ms · 0% GPU)" if ok else "未启用 (非 Linux AT-SPI 环境)"
        return {
            "available": ok,
            "serialized_thread": True,
            "engine": eng,
            "last_app": self._last_app,
            "last_ms": self._last_ms,
            "last_controls": self._last_count,
        }


atspi_ctl = AtspiControlScanner()
