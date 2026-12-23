from __future__ import annotations

from difflib import SequenceMatcher
import logging
import time
from typing import Any

logger = logging.getLogger("recommend.atspi")

# Apps known to either represent shell chrome or hang/timeout on deep AT-SPI D-Bus traversal
_SKIP_ACTIVE_APPS = {"gnome-shell", "token-monitor", "xdg-desktop-portal-gnome"}
_SLOW_APP_BLACKLIST_DEFAULT = {"rustdesk"}
_SLOW_APP_UNTIL: dict[str, float] = {}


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
    Tier-2 Ultra-Fast Native Desktop Control Tree Scanner (Linux GNOME Wayland AT-SPI):
      - Scans ONLY the active foreground window's visible interactive widgets (buttons, inputs,
        tabs, menus, list items) in 8–35 ms with ZERO screenshot/GPU/OCR cost.
      - Enforces a strict wall-clock time budget (`budget_ms=65`) + per-app slow blacklist so
        problematic Flutter/Electron D-Bus trees (e.g., rustdesk) NEVER block the pipeline.
      - Returns controls with normalized 0..1000 screen coordinates directly usable by Wayland Portal.
    """

    def __init__(self) -> None:
        self._available: bool | None = None
        self._last_app: str = ""
        self._last_ms: float = 0.0
        self._last_count: int = 0
        self._cache_ts: float = 0.0
        self._cache_items: list[dict[str, Any]] = []
        self._last_win_norm_rect: tuple[float, float, float, float] | None = None
        self._last_win_rect_ts: float = 0.0

    def _check_binding(self) -> bool:
        if self._available is not None:
            return self._available
        try:
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi

            try:
                # Cap individual D-Bus calls so no misbehaving app can ever stall for seconds
                Atspi.set_timeout(120, 250)
            except Exception:
                pass
            self._available = True
        except Exception:
            self._available = False
        return self._available

    def scan_active_window(
        self,
        screen_w: int = 1920,
        screen_h: int = 1080,
        budget_ms: float = 65.0,
        max_nodes: int = 900,
        max_controls: int = 75,
        cache_ttl_sec: float = 0.35,
    ) -> list[dict[str, Any]]:
        """
        Scan interactive controls in the currently active window.
        Each item: {'nx': 0..1000, 'ny': 0..1000, 'role': str, 'name': str, 'app': str}.
        """
        now = time.monotonic()
        if (now - self._cache_ts) < cache_ttl_sec and self._cache_items:
            return self._cache_items

        if not self._check_binding():
            return []

        t0 = time.perf_counter()
        deadline = t0 + (budget_ms / 1000.0)
        sw = max(1, int(screen_w or 1920))
        sh = max(1, int(screen_h or 1080))

        try:
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi

            desktop = Atspi.get_desktop(0)
            if not desktop:
                return []

            active_win = None
            active_app = ""
            n_apps = min(desktop.get_child_count(), 64)
            for i in range(n_apps):
                if time.perf_counter() > deadline:
                    break
                app = desktop.get_child_at_index(i)
                if not app:
                    continue
                aname = (app.get_name() or "").strip()
                alow = aname.lower()
                if alow in _SKIP_ACTIVE_APPS:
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
                        break
                if active_win is not None:
                    break

            self._last_app = active_app
            if active_win is None:
                self._last_ms = (time.perf_counter() - t0) * 1000.0
                self._last_count = 0
                self._last_win_norm_rect = None
                return []

            # Capture active window screen rectangle (0.2ms) for MAI-UI-8B high-DPI ROI cropping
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
                            self._last_win_rect_ts = time.monotonic()
            except Exception:
                pass

            alow = active_app.lower()
            if alow in _SLOW_APP_BLACKLIST_DEFAULT or time.time() < _SLOW_APP_UNTIL.get(alow, 0.0):
                self._last_ms = (time.perf_counter() - t0) * 1000.0
                self._last_count = 0
                return []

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
                # Auto-blacklist apps whose D-Bus tree stalls with zero useful controls
                _SLOW_APP_UNTIL[alow] = time.time() + 300.0
                logger.warning("AT-SPI auto-blacklisted slow app '%s' (%.1fms, 0 controls)", active_app, elapsed_ms)

            self._last_ms = round(elapsed_ms, 1)
            self._last_count = len(controls)
            self._cache_ts = time.monotonic()
            self._cache_items = controls
            return controls
        except Exception as exc:
            logger.debug("AT-SPI scan skipped: %s", exc)
            self._last_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._last_count = 0
            return []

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
        MAI-UI-8B active-window ROI cropping. Reuses recent cached rect in 0ms when fresh.
        """
        if self._last_win_norm_rect is not None and (time.monotonic() - self._last_win_rect_ts) <= max_age_sec:
            return self._last_win_norm_rect
        if not self._check_binding():
            return None
        sw = max(1, int(screen_w or 1920))
        sh = max(1, int(screen_h or 1080))
        try:
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi

            desktop = Atspi.get_desktop(0)
            if not desktop:
                return None
            deadline = time.perf_counter() + 0.03
            for i in range(min(desktop.get_child_count(), 64)):
                if time.perf_counter() > deadline:
                    break
                app = desktop.get_child_at_index(i)
                if not app:
                    continue
                alow = (app.get_name() or "").strip().lower()
                if alow in _SKIP_ACTIVE_APPS:
                    continue
                for j in range(min(app.get_child_count(), 12)):
                    win = app.get_child_at_index(j)
                    if not win:
                        continue
                    st = win.get_state_set()
                    if st and st.contains(Atspi.StateType.ACTIVE):
                        wcomp = win.get_component_iface()
                        if wcomp:
                            wext = wcomp.get_extents(Atspi.CoordType.SCREEN)
                            if wext.width >= 200 and wext.height >= 150:
                                nx0 = max(0.0, min(1.0, wext.x / float(sw)))
                                ny0 = max(0.0, min(1.0, wext.y / float(sh)))
                                nx1 = max(0.0, min(1.0, (wext.x + wext.width) / float(sw)))
                                ny1 = max(0.0, min(1.0, (wext.y + wext.height) / float(sh)))
                                if (nx1 - nx0) >= 0.15 and (ny1 - ny0) >= 0.15:
                                    self._last_win_norm_rect = (nx0, ny0, nx1, ny1)
                                    self._last_win_rect_ts = time.monotonic()
                                    return self._last_win_norm_rect
                        return None
        except Exception:
            return None
        return None

    def format_compact(self, controls: list[dict[str, Any]], limit: int = 32) -> str:
        if not controls:
            return ""
        parts = []
        for c in controls[:limit]:
            role_short = c.get("role", "").replace("push ", "").replace("menu ", "m:")[:10]
            parts.append(f"[{c['nx']},{c['ny']}]{c['name'][:22]}({role_short})")
        return " | ".join(parts)

    def status(self) -> dict[str, Any]:
        ok = self._check_binding()
        return {
            "available": ok,
            "engine": "Linux AT-SPI 原生控件树 (10–35ms · 0% GPU)" if ok else "未启用 (非 Linux AT-SPI 环境)",
            "last_app": self._last_app,
            "last_ms": self._last_ms,
            "last_controls": self._last_count,
        }


atspi_ctl = AtspiControlScanner()
