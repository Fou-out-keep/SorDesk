from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("recommend.display_ctl")


class HostDisplayOps:
    """
    Cross-platform (<25ms, 0-LLM) host quick-ops controller for SorDesk AI:
      - Instant hardware telemetry (RAM, Disk, CPU load, AMD/NVIDIA GPU VRAM/GTT + Temp)
      - Privacy screen (blank physical display while preserving remote session)
      - Instant screen lock
      - Virtual display (headless mode) capability detection for Linux VKMS & Windows IDD
    """

    def __init__(self) -> None:
        self._privacy_on: bool = False
        self._last_privacy_ts: float = 0.0

    # ---- Hardware Telemetry ----

    @staticmethod
    def _read_int_file(path: Path) -> int | None:
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except Exception:
            return None

    def read_gpu_telemetry(self) -> dict[str, Any]:
        """Read GPU VRAM / unified GTT usage and temperature without stalling."""
        if sys.platform != "win32":
            drm_root = Path("/sys/class/drm")
            if drm_root.is_dir():
                best: dict[str, Any] | None = None
                for card_dir in sorted(drm_root.glob("card[0-9]*")):
                    if "-" in card_dir.name:
                        continue
                    dev = card_dir / "device"
                    gtt_used = self._read_int_file(dev / "mem_info_gtt_used")
                    gtt_total = self._read_int_file(dev / "mem_info_gtt_total")
                    vram_used = self._read_int_file(dev / "mem_info_vram_used")
                    vram_total = self._read_int_file(dev / "mem_info_vram_total")
                    if gtt_total is None and vram_total is None:
                        continue
                    temp_c: float | None = None
                    for hw in sorted((dev / "hwmon").glob("hwmon*")) if (dev / "hwmon").is_dir() else []:
                        raw_t = self._read_int_file(hw / "temp1_input")
                        if raw_t is not None and raw_t > 0:
                            temp_c = round(raw_t / 1000.0, 1)
                            break
                    # Prefer unified GTT when it's larger than dedicated VRAM (e.g. AMD Strix Halo APU)
                    use_gtt = (gtt_total or 0) > (vram_total or 0)
                    primary_used = gtt_used if use_gtt else vram_used
                    primary_total = gtt_total if use_gtt else vram_total
                    cand = {
                        "available": True,
                        "vendor": "AMD",
                        "card": card_dir.name,
                        "pool": "GTT" if use_gtt else "VRAM",
                        "used_gib": round((primary_used or 0) / (1024**3), 2),
                        "total_gib": round((primary_total or 0) / (1024**3), 1),
                        "vram_used_gib": round((vram_used or 0) / (1024**3), 2) if vram_used is not None else None,
                        "vram_total_gib": round((vram_total or 0) / (1024**3), 1) if vram_total is not None else None,
                        "temp_c": temp_c,
                    }
                    if best is None or cand["total_gib"] > best["total_gib"]:
                        best = cand
                if best is not None:
                    return best

        # Fallback: NVIDIA nvidia-smi (Linux & Windows)
        nvsmi = shutil.which("nvidia-smi")
        if nvsmi:
            try:
                r = subprocess.run(
                    [
                        nvsmi,
                        "--query-gpu=name,memory.used,memory.total,temperature.gpu",
                        "--format=csv,noheader,nounits",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=1.2,
                )
                if r.returncode == 0 and r.stdout.strip():
                    parts = [p.strip() for p in r.stdout.strip().splitlines()[0].split(",")]
                    if len(parts) >= 4:
                        used_gib = round(float(parts[1]) / 1024.0, 2)
                        total_gib = round(float(parts[2]) / 1024.0, 1)
                        temp_c = round(float(parts[3]), 1)
                        return {
                            "available": True,
                            "vendor": "NVIDIA",
                            "card": parts[0],
                            "pool": "VRAM",
                            "used_gib": used_gib,
                            "total_gib": total_gib,
                            "temp_c": temp_c,
                        }
            except Exception:
                pass

        return {"available": False, "vendor": "unknown"}

    @staticmethod
    def read_ram_telemetry() -> dict[str, Any]:
        if sys.platform == "win32":
            try:
                import ctypes

                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                    ]

                st = MEMORYSTATUSEX()
                st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
                total = st.ullTotalPhys / (1024**3)
                used = (st.ullTotalPhys - st.ullAvailPhys) / (1024**3)
                return {
                    "used_gib": round(used, 1),
                    "total_gib": round(total, 1),
                    "percent": int(st.dwMemoryLoad),
                }
            except Exception:
                return {"used_gib": 0.0, "total_gib": 0.0, "percent": 0}

        try:
            mem: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                toks = v.strip().split()
                if toks and toks[0].isdigit():
                    mem[k.strip()] = int(toks[0]) * 1024
            total_b = mem.get("MemTotal", 0)
            avail_b = mem.get("MemAvailable", mem.get("MemFree", 0))
            used_b = max(0, total_b - avail_b)
            pct = int(round((used_b / total_b) * 100)) if total_b else 0
            return {
                "used_gib": round(used_b / (1024**3), 1),
                "total_gib": round(total_b / (1024**3), 1),
                "percent": pct,
            }
        except Exception:
            return {"used_gib": 0.0, "total_gib": 0.0, "percent": 0}

    @staticmethod
    def read_disk_telemetry() -> dict[str, Any]:
        try:
            u = shutil.disk_usage(str(Path.home()))
            pct = int(round((u.used / u.total) * 100)) if u.total else 0
            return {
                "used_gib": round(u.used / (1024**3), 1),
                "total_gib": round(u.total / (1024**3), 1),
                "free_gib": round(u.free / (1024**3), 1),
                "percent": pct,
            }
        except Exception:
            return {"used_gib": 0.0, "total_gib": 0.0, "free_gib": 0.0, "percent": 0}

    # ---- Virtual Display (Headless Mode) ----

    def virtual_display_status(self) -> dict[str, Any]:
        if sys.platform == "win32":
            driver_installed = False
            driver_name = "RustDeskIddDriver / Amyuni IDD"
            try:
                r = subprocess.run(
                    ["pnputil", "/enum-drivers"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                out = (r.stdout or "").lower()
                if "rustdeskidd" in out or "amyuni" in out or "iddsampledriver" in out or "parsec" in out:
                    driver_installed = True
            except Exception:
                pass
            return {
                "platform": "windows",
                "driver": driver_name,
                "active": driver_installed,
                "available": True,
                "setup_script": "scripts/setup_windows_virtual_display.ps1",
                "hint": "Windows 端已在远程工具栏内置虚拟显示器驱动，或运行 scripts/setup_windows_virtual_display.ps1 一键配置无头模式。",
            }

        loaded = Path("/sys/module/vkms").is_dir()
        krel = platform.release()
        mod_dir = Path(f"/lib/modules/{krel}/kernel/drivers/gpu/drm/vkms")
        available = loaded or (mod_dir.is_dir() and any(mod_dir.glob("vkms.ko*")))
        outputs: list[str] = []
        virtual_outputs: list[str] = []
        drm_root = Path("/sys/class/drm")
        if drm_root.is_dir():
            for st_file in sorted(drm_root.glob("card*-*/status")):
                try:
                    if st_file.read_text(encoding="utf-8").strip() == "connected":
                        name = st_file.parent.name
                        outputs.append(name)
                        if "virtual" in name.lower():
                            virtual_outputs.append(name)
                except Exception:
                    continue
        return {
            "platform": "linux",
            "driver": "vkms",
            "loaded": loaded,
            "available": available,
            "active": bool(loaded or virtual_outputs),
            "connected_outputs": outputs,
            "virtual_outputs": virtual_outputs,
            "setup_script": "scripts/enable_linux_virtual_display.sh",
            "hint": (
                "Linux 虚拟显示器 (vkms) 已启用"
                if loaded
                else ("内核支持 vkms，执行 scripts/enable_linux_virtual_display.sh 即可开启息屏/无头虚拟显示器" if available else "当前内核未编入 vkms 模块")
            ),
        }

    # ---- Privacy Screen (Local Physical Monitor Blanking) ----

    def _query_gnome_power_save(self) -> int | None:
        if sys.platform == "win32" or not shutil.which("gdbus"):
            return None
        try:
            r = subprocess.run(
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    "org.gnome.Mutter.DisplayConfig",
                    "--object-path",
                    "/org/gnome/Mutter/DisplayConfig",
                    "--method",
                    "org.freedesktop.DBus.Properties.Get",
                    "org.gnome.Mutter.DisplayConfig",
                    "PowerSaveMode",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if r.returncode == 0:
                txt = (r.stdout or "").strip()
                if "1" in txt or "2" in txt or "3" in txt:
                    return 1
                if "0" in txt:
                    return 0
        except Exception:
            pass
        return None

    def get_privacy_state(self) -> dict[str, Any]:
        if sys.platform != "win32":
            ps = self._query_gnome_power_save()
            if ps is not None:
                self._privacy_on = ps != 0
                return {"enabled": self._privacy_on, "backend": "gnome-mutter-powersave", "supported": True}
            return {"enabled": self._privacy_on, "backend": "xset-dpms", "supported": bool(shutil.which("xset"))}
        return {"enabled": self._privacy_on, "backend": "win32-monitorpower", "supported": True}

    def set_privacy_screen(self, enabled: bool) -> dict[str, Any]:
        """
        Toggle local physical monitor blanking while keeping the remote desktop session live.
        """
        if sys.platform == "win32":
            try:
                import ctypes

                HWND_BROADCAST = 0xFFFF
                WM_SYSCOMMAND = 0x0112
                SC_MONITORPOWER = 0xF170
                power_arg = 2 if enabled else -1
                ctypes.windll.user32.SendMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, power_arg)
                if not enabled:
                    # Gentle 0-pixel mouse move wakes monitor immediately on Windows 10/11
                    ctypes.windll.user32.mouse_event(0x0001, 0, 0, 0, 0)
                self._privacy_on = enabled
                self._last_privacy_ts = time.time()
                return {
                    "ok": True,
                    "enabled": enabled,
                    "backend": "win32-monitorpower",
                    "message": "已开启本地隐私息屏（远程控制保持在线）" if enabled else "已恢复本地显示器画面",
                }
            except Exception as exc:
                return {"ok": False, "enabled": self._privacy_on, "error": str(exc)}

        # Linux GNOME Wayland: Mutter DisplayConfig.PowerSaveMode blanks physical display cleanly
        if shutil.which("gdbus"):
            val = "<int32 1>" if enabled else "<int32 0>"
            try:
                r = subprocess.run(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        "org.gnome.Mutter.DisplayConfig",
                        "--object-path",
                        "/org/gnome/Mutter/DisplayConfig",
                        "--method",
                        "org.freedesktop.DBus.Properties.Set",
                        "org.gnome.Mutter.DisplayConfig",
                        "PowerSaveMode",
                        val,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.5,
                )
                if r.returncode == 0:
                    self._privacy_on = enabled
                    self._last_privacy_ts = time.time()
                    return {
                        "ok": True,
                        "enabled": enabled,
                        "backend": "gnome-mutter-powersave",
                        "message": "已开启隐私息屏（主机物理显示器已关闭，远程控屏继续运行）" if enabled else "已关闭隐私屏，恢复主机显示",
                    }
            except Exception as exc:
                logger.warning("GNOME PowerSaveMode toggle failed: %s", exc)

        # Fallback: X11 xset dpms
        if shutil.which("xset"):
            try:
                r = subprocess.run(
                    ["xset", "dpms", "force", "off" if enabled else "on"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                if r.returncode == 0:
                    self._privacy_on = enabled
                    self._last_privacy_ts = time.time()
                    return {
                        "ok": True,
                        "enabled": enabled,
                        "backend": "xset-dpms",
                        "message": "已开启隐私息屏 (DPMS)" if enabled else "已恢复主机显示 (DPMS)",
                    }
            except Exception as exc:
                return {"ok": False, "enabled": self._privacy_on, "error": str(exc)}

        return {
            "ok": False,
            "enabled": self._privacy_on,
            "error": "当前桌面环境不支持自动息屏接口（需 GNOME Wayland 或 X11 DPMS）",
        }

    # ---- Instant Lock Screen ----

    def lock_screen(self) -> dict[str, Any]:
        if sys.platform == "win32":
            try:
                import ctypes

                ok = bool(ctypes.windll.user32.LockWorkStation())
                return {"ok": ok, "message": "已锁定 Windows 桌面" if ok else "锁屏调用失败"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if shutil.which("gdbus"):
            try:
                r = subprocess.run(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        "org.gnome.ScreenSaver",
                        "--object-path",
                        "/org/gnome/ScreenSaver",
                        "--method",
                        "org.gnome.ScreenSaver.Lock",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.5,
                )
                if r.returncode == 0:
                    return {"ok": True, "backend": "gnome-screensaver", "message": "已锁定主机桌面"}
            except Exception:
                pass

        if shutil.which("loginctl"):
            try:
                r = subprocess.run(["loginctl", "lock-session"], capture_output=True, text=True, timeout=2.5)
                if r.returncode == 0:
                    return {"ok": True, "backend": "loginctl", "message": "已锁定主机桌面"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        return {"ok": False, "error": "未找到可用的锁屏接口"}

    # ---- Aggregated Instant Telemetry (<25ms, 0-LLM) ----

    def get_quick_ops_telemetry(
        self,
        portal_status: dict[str, Any] | None = None,
        llm_model: str = "",
        asr_engine: str = "",
        ocr_engine: str = "",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        gpu = self.read_gpu_telemetry()
        ram = self.read_ram_telemetry()
        disk = self.read_disk_telemetry()
        privacy = self.get_privacy_state()
        vdisp = self.virtual_display_status()
        load1 = None
        try:
            if hasattr(os, "getloadavg"):
                load1 = round(os.getloadavg()[0], 2)
        except Exception:
            pass

        os_label = "Windows" if sys.platform == "win32" else f"Linux ({platform.machine()})"
        lines = [f"SorDesk AI 主机状态 · {os_label}"]
        if gpu.get("available"):
            temp_s = f" · {gpu['temp_c']}°C" if gpu.get("temp_c") is not None else ""
            lines.append(f"• {gpu.get('vendor', 'GPU')} {gpu.get('pool', 'VRAM')}: {gpu['used_gib']} / {gpu['total_gib']} GiB{temp_s}")
        load_s = f" · 负载 {load1}" if load1 is not None else ""
        lines.append(f"• 内存: {ram['used_gib']} / {ram['total_gib']} GiB ({ram['percent']}%){load_s}")
        lines.append(f"• 磁盘: {disk['used_gib']} / {disk['total_gib']} GiB (剩余 {disk['free_gib']} GiB)")

        p_st = portal_status or {}
        if p_st.get("active"):
            portal_s = f"已就绪 ({p_st.get('width', 0)}×{p_st.get('height', 0)})"
        else:
            portal_s = f"未激活 ({p_st.get('state', 'idle')})"
        priv_s = "开启" if privacy.get("enabled") else "关闭"
        vd_s = "已启用" if vdisp.get("active") else ("可用" if vdisp.get("available") else "未安装")
        lines.append(f"• 控屏: {portal_s} · 隐私屏: {priv_s} · 虚拟屏: {vd_s}")
        if llm_model or asr_engine:
            lines.append(f"• AI 引擎: {llm_model or '未配置'} | {asr_engine or 'SenseVoice'}")

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "platform": sys.platform,
            "hostname": platform.node(),
            "latency_ms": latency_ms,
            "cpu_load1": load1,
            "gpu": gpu,
            "ram": ram,
            "disk": disk,
            "portal": {
                "active": bool(p_st.get("active")),
                "width": int(p_st.get("width") or 0),
                "height": int(p_st.get("height") or 0),
                "state": str(p_st.get("state") or "idle"),
            },
            "privacy": privacy,
            "virtual_display": vdisp,
            "summary": "\n".join(lines),
        }


display_ops = HostDisplayOps()
