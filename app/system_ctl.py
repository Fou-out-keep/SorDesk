from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import LOGS_DIR, ROOT_DIR, config
from .workspace_index import workspace_index

HIGH_RISK_PATTERNS = [
    r"\brm\s+-[^\n]*r",
    r"\brm\s+-[^\n]*f",
    r"\bsudo\b",
    r"\bmkfs\b",
    r"\bdd\s+if=",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bpoweroff\b",
    r"\bsystemctl\s+(stop|disable|mask)\b",
    r"\bkillall\b",
    r"\bpkill\s+-9\b",
    r"\bchmod\s+-R\b",
    r"\bchown\s+-R\b",
    r"curl[^\n]*\|\s*(ba)?sh",
    r"wget[^\n]*\|\s*(ba)?sh",
    r"\bgit\s+push\s+--force\b",
    r"\bgit\s+reset\s+--hard\b",
]

APP_ALIASES: dict[str, list[str]] = {
    "vscode": ["code"],
    "code": ["code"],
    "微思扣的": ["code"],
    "chrome": ["google-chrome"],
    "google-chrome": ["google-chrome"],
    "browser": ["google-chrome"],
    "浏览器": ["google-chrome"],
    "谷歌浏览器": ["google-chrome"],
    "chromium": ["chromium"],
    "files": ["nautilus"],
    "文件": ["nautilus"],
    "文件管理器": ["nautilus"],
    "nautilus": ["nautilus"],
    "terminal": ["gnome-terminal"],
    "终端": ["gnome-terminal"],
    "命令行": ["gnome-terminal"],
    "settings": ["gnome-control-center"],
    "设置": ["gnome-control-center"],
    "系统设置": ["gnome-control-center"],
    "calculator": ["gnome-calculator"],
    "计算器": ["gnome-calculator"],
    "wechat": ["wechat"],
    "微信": ["wechat"],
    "obsidian": ["obsidian"],
    "笔记": ["obsidian"],
    "rustdesk": ["rustdesk"],
    "antigravity": ["antigravity"],
    "反重力": ["antigravity"],
}

X11_WINDOW_TOOL_RE = re.compile(
    r"\b(xdotool|wmctrl|xprop|xwininfo|xclip|xsel|xte)\b",
    flags=re.IGNORECASE,
)


def is_x11_window_tool(command: str) -> bool:
    return bool(X11_WINDOW_TOOL_RE.search(command or ""))


def list_running_gui_apps() -> list[str]:
    """Cross-platform zero-subprocess scan of currently running desktop apps (Linux /proc | Windows EnumWindows)."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        win_patterns: list[tuple[str, str]] = [
            ("wechat", "微信"),
            ("weixin", "微信"),
            ("chrome", "Chrome 浏览器"),
            ("msedge", "Edge 浏览器"),
            ("antigravity", "Antigravity"),
            ("obsidian", "Obsidian"),
            ("code", "VSCode"),
            ("windowsterminal", "终端"),
            ("powershell", "终端"),
            ("explorer", "资源管理器"),
            ("systemsettings", "系统设置"),
            ("calculator", "计算器"),
            ("rustdesk", "RustDesk"),
        ]
        found_w: list[str] = []
        seen_w: set[str] = set()
        try:
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd, _lp):
                if not u32.IsWindowVisible(hwnd) or u32.GetWindowTextLengthW(hwnd) <= 0:
                    return True
                pid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if not pid.value:
                    return True
                hproc = k32.OpenProcess(0x1000, False, pid.value)
                if not hproc:
                    return True
                try:
                    pbuf = ctypes.create_unicode_buffer(260)
                    psz = wintypes.DWORD(260)
                    if k32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psz)):
                        exe_low = pbuf.value.rsplit("\\", 1)[-1].lower()
                        for needle, label in win_patterns:
                            if label not in seen_w and needle in exe_low:
                                seen_w.add(label)
                                found_w.append(label)
                finally:
                    k32.CloseHandle(hproc)
                return True

            u32.EnumWindows(WNDENUMPROC(_cb), 0)
        except Exception:
            pass
        return found_w

    patterns: list[tuple[str, str]] = [
        ("wechat", "微信"),
        ("google-chrome", "Chrome 浏览器"),
        ("chrome", "Chrome 浏览器"),
        ("antigravity", "Antigravity"),
        ("obsidian", "Obsidian"),
        ("/code", "VSCode"),
        ("code --", "VSCode"),
        ("gnome-terminal", "终端"),
        ("nautilus", "文件管理器"),
        ("gnome-control-center", "系统设置"),
        ("rustdesk", "RustDesk"),
    ]
    found: list[str] = []
    seen: set[str] = set()
    proc_root = Path("/proc")
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
                if not raw:
                    continue
                cmd = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
                for needle, label in patterns:
                    if label not in seen and needle in cmd:
                        seen.add(label)
                        found.append(label)
            except Exception:
                continue
    except Exception:
        pass
    return found


def get_active_window_info() -> dict[str, str]:
    """
    Thread-safe Wayland-native active/focused window detector via serialized GNOME AT-SPI.
    Delegates to `atspi_ctl` so libatspi/libdbus is NEVER accessed from multiple threads.
    """
    try:
        from .atspi_ctl import atspi_ctl

        return atspi_ctl.get_active_window_info()
    except Exception:
        return {"app": "", "title": "", "summary": ""}


_MESSAGING_WINDOW_RE = re.compile(
    r"(微信|wechat|weixin|qq|钉钉|dingtalk|飞书|feishu|lark|telegram|slack|discord|whatsapp|企业微信|mail|邮件|gmail)",
    flags=re.IGNORECASE,
)


def is_external_messaging_window(app_name: str, win_title: str = "") -> bool:
    """Detect whether the current focused window is an external messaging/chat/email app."""
    hay = f"{app_name} {win_title}".strip()
    return bool(hay and _MESSAGING_WINDOW_RE.search(hay))


def get_system_brief() -> dict[str, Any]:
    """Cross-platform structured system health snapshot (RAM, disk, running desktop apps)."""
    mem_total_gb = 0.0
    mem_avail_gb = 0.0
    if sys.platform == "win32":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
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

            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                mem_total_gb = round(ms.ullTotalPhys / (1024**3), 1)
                mem_avail_gb = round(ms.ullAvailPhys / (1024**3), 1)
        except Exception:
            pass
    else:
        try:
            meminfo = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
            for line in meminfo.splitlines():
                if line.startswith("MemTotal:"):
                    mem_total_gb = round(int(line.split()[1]) / (1024 * 1024), 1)
                elif line.startswith("MemAvailable:"):
                    mem_avail_gb = round(int(line.split()[1]) / (1024 * 1024), 1)
        except Exception:
            pass
    disk_free_gb = 0.0
    disk_total_gb = 0.0
    try:
        disk_root = os.environ.get("SystemDrive", "C:") + "\\" if sys.platform == "win32" else "/"
        st = shutil.disk_usage(disk_root)
        disk_total_gb = round(st.total / (1024**3), 1)
        disk_free_gb = round(st.free / (1024**3), 1)
    except Exception:
        pass
    load_avg = ""
    if sys.platform != "win32":
        try:
            load_avg = " ".join(Path("/proc/loadavg").read_text().split()[:3])
        except Exception:
            pass
    return {
        "platform": "windows" if sys.platform == "win32" else "linux",
        "memory_available_gib": mem_avail_gb,
        "memory_total_gib": mem_total_gb,
        "disk_root_free_gib": disk_free_gb,
        "disk_root_total_gib": disk_total_gb,
        "load_avg_1_5_15m": load_avg,
        "running_gui_apps": list_running_gui_apps(),
    }


def desktop_env() -> dict[str, str]:
    """
    Build a complete live desktop launch environment dynamically on every launch:
      - Windows: inherits current user desktop environment cleanly.
      - Linux GNOME Wayland: auto-discovers per-boot `/run/user/$UID/.mutter-Xwaylandauth.*`
        and sets `ELECTRON_OZONE_PLATFORM_HINT=auto`.
    """
    env = os.environ.copy()
    if sys.platform == "win32":
        return env
    uid = os.getuid()
    rt_str = env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("DISPLAY", ":0")
    rt = Path(rt_str)

    # Refresh WAYLAND_DISPLAY if missing or stale
    cur_wl = env.get("WAYLAND_DISPLAY", "")
    if not cur_wl or not (rt / cur_wl).exists():
        for cand in ("wayland-0", "wayland-1"):
            if (rt / cand).exists():
                env["WAYLAND_DISPLAY"] = cand
                break
    if env.get("WAYLAND_DISPLAY"):
        env.setdefault("XDG_SESSION_TYPE", "wayland")
        env.setdefault("ELECTRON_OZONE_PLATFORM_HINT", "auto")

    # Dynamically discover live Mutter XWayland XAUTHORITY cookie (changes on every reboot!)
    cur_xauth = env.get("XAUTHORITY", "")
    if not cur_xauth or not Path(cur_xauth).exists():
        try:
            cands = sorted(
                rt.glob(".mutter-Xwaylandauth.*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if cands:
                env["XAUTHORITY"] = str(cands[0])
        except Exception:
            pass
    return env


def _find_app_executable(name: str) -> str | None:
    """
    Universal executable resolver (zero hardcoded personal paths):
      1) Standard $PATH via shutil.which
      2) Standard .desktop Exec entries (/usr/share/applications, ~/.local/share/applications, snap)
      3) Portable user app directories under $HOME (~/Applications, ~/Downloads, ~/下载, ~/.local/bin, /opt; depth<=2)
    """
    raw = (name or "").strip()
    if not raw:
        return None
    direct = shutil.which(raw)
    if direct:
        return direct
    low = raw.lower()

    # 2. Check .desktop launchers
    desktop_dirs = (
        Path.home() / ".local" / "share" / "applications",
        Path("/usr/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
    )
    for ddir in desktop_dirs:
        if not ddir.is_dir():
            continue
        try:
            for df in ddir.glob("*.desktop"):
                stem = df.stem.lower()
                if low not in stem:
                    continue
                for line in df.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("Exec="):
                        parts = shlex.split(line[5:].strip())
                        if parts:
                            cand = shutil.which(parts[0]) or (parts[0] if os.access(parts[0], os.X_OK) else None)
                            if cand:
                                return cand
                        break
        except Exception:
            continue

    # 3. Scan standard portable app roots relative to user home (depth <= 2)
    home = Path.home()
    search_roots = (
        home / ".local" / "bin",
        home / "Applications",
        home / "Downloads",
        home / "下载",
        Path("/opt"),
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            # Depth 1
            p1 = root / raw
            if p1.is_file() and os.access(p1, os.X_OK):
                return str(p1)
            # Depth 2 (e.g. ~/Downloads/App-x64/app)
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                if low in child.name.lower():
                    for cand_name in (raw, low):
                        p2 = child / cand_name
                        if p2.is_file() and os.access(p2, os.X_OK):
                            return str(p2)
                    p2_bin = child / "bin" / low
                    if p2_bin.is_file() and os.access(p2_bin, os.X_OK):
                        return str(p2_bin)
        except Exception:
            continue
    return None


def is_high_risk_command(command: str) -> tuple[bool, str]:
    for pat in HIGH_RISK_PATTERNS:
        if re.search(pat, command, flags=re.IGNORECASE):
            return True, f"命中高危命令规则: {pat}"
    return False, ""


def open_vscode(target_path: str = "") -> dict[str, Any]:
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        cands = [
            shutil.which("code"),
            shutil.which("code.cmd"),
            str(local_app / "Programs" / "Microsoft VS Code" / "Code.exe"),
            r"C:\Program Files\Microsoft VS Code\Code.exe",
        ]
        code_bin = next((c for c in cands if c and Path(c).exists()), "")
    else:
        code_bin = shutil.which("code") or "/snap/bin/code"
    if not code_bin or not Path(code_bin).exists():
        raise RuntimeError("未找到 VSCode (`code`) 可执行文件")
    raw = (target_path or "").strip()
    if not raw:
        expanded = workspace_index.default_workspace_dir()
    else:
        p = Path(raw).expanduser()
        if p.exists():
            expanded = str(p.resolve())
        else:
            # Fuzzy-resolve shorthand or slightly misspelled folder names via universal workspace index
            resolved = workspace_index.resolve_folder_path(raw)
            expanded = resolved or str(p)
    popen_kw: dict[str, Any] = {
        "env": desktop_env(),
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        popen_kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kw["start_new_session"] = True
    subprocess.Popen([code_bin, expanded], **popen_kw)
    return {"launched": "vscode", "path": expanded, "started": True}


def _open_app_windows(app_name: str, arg: str = "") -> dict[str, Any]:
    key = app_name.strip().lower()
    if key in ("settings", "设置", "系统设置"):
        os.startfile("ms-settings:")  # type: ignore[attr-defined]
        return {"launched": app_name, "started": True}
    if key in ("files", "文件", "文件管理器", "资源管理器", "explorer"):
        subprocess.Popen(["explorer.exe", arg or workspace_index.default_workspace_dir()])
        return {"launched": app_name, "started": True}
    if key in ("calculator", "计算器", "calc"):
        subprocess.Popen(["calc.exe"])
        return {"launched": app_name, "started": True}
    if key in ("terminal", "终端", "命令行", "powershell", "cmd"):
        term = shutil.which("wt.exe") or shutil.which("powershell.exe") or "cmd.exe"
        subprocess.Popen([term])
        return {"launched": app_name, "cmd": [term], "started": True}

    win_candidates: dict[str, list[str]] = {
        "chrome": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        ],
        "edge": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ],
        "wechat": [
            r"C:\Program Files\Tencent\WeChat\WeChat.exe",
            r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
            r"D:\Program Files\Tencent\WeChat\WeChat.exe",
        ],
        "obsidian": [
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Obsidian" / "Obsidian.exe"),
        ],
        "antigravity": [
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Antigravity" / "Antigravity.exe"),
        ],
    }
    alias_map = {
        "google-chrome": "chrome",
        "browser": "chrome",
        "浏览器": "chrome",
        "谷歌浏览器": "chrome",
        "msedge": "edge",
        "微信": "wechat",
        "笔记": "obsidian",
        "反重力": "antigravity",
    }
    canon = alias_map.get(key, key)
    exe = shutil.which(canon) or shutil.which(f"{canon}.exe")
    if not exe:
        for p_str in win_candidates.get(canon, []):
            if p_str and Path(p_str).is_file():
                exe = p_str
                break
    if not exe:
        # Fallback: scan Start Menu .lnk shortcuts matching app_name
        start_dirs = [
            Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        ]
        for sd in start_dirs:
            if sd.is_dir():
                for lnk in sd.rglob("*.lnk"):
                    if canon in lnk.stem.lower() or key in lnk.stem.lower():
                        os.startfile(str(lnk))  # type: ignore[attr-defined]
                        return {"launched": app_name, "shortcut": str(lnk), "started": True}
        raise RuntimeError(f"未在 Windows 找到应用 `{app_name}`")
    cmd = [exe] + ([arg] if arg else [])
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"launched": app_name, "cmd": cmd, "started": True}


def open_app(app_name: str, arg: str = "") -> dict[str, Any]:
    key = app_name.strip().lower()
    if key in ("vscode", "vs code", "code"):
        return open_vscode(arg)
    if sys.platform == "win32":
        return _open_app_windows(app_name, arg)

    if key in ("chrome", "google-chrome", "browser") and not arg:
        # Prefer starting CDP-enabled Chrome script if available
        cdp_script = ROOT_DIR / "scripts" / "start_chrome_cdp.sh"
        if cdp_script.exists():
            subprocess.Popen(
                ["bash", str(cdp_script)],
                env=desktop_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return {"launched": "chrome-cdp", "cdp_url": config.chrome_cdp_url}

    cmd_list = list(APP_ALIASES.get(key, [app_name.strip()]))
    exe = _find_app_executable(cmd_list[0])
    if not exe:
        raise RuntimeError(f"未找到应用 `{app_name}`")
    cmd = [exe] + cmd_list[1:]
    if arg:
        cmd.append(arg)
    env = desktop_env()
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    # Quick 0.35s health check: catch immediate X11/Wayland launch crash and auto-retry with native Wayland!
    try:
        _, err_bytes = proc.communicate(timeout=0.35)
        if proc.returncode not in (0, None):
            err_txt = (err_bytes or b"").decode("utf-8", errors="ignore").strip()
            if env.get("WAYLAND_DISPLAY") and "--ozone-platform=wayland" not in cmd:
                retry_cmd = [exe, "--ozone-platform=wayland"] + cmd_list[1:] + ([arg] if arg else [])
                proc2 = subprocess.Popen(
                    retry_cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return {
                    "launched": app_name,
                    "cmd": retry_cmd,
                    "pid": proc2.pid,
                    "started": True,
                    "wayland_fallback": True,
                }
            return {
                "launched": app_name,
                "cmd": cmd,
                "ok": False,
                "returncode": proc.returncode,
                "error": err_txt[:300] or f"进程立即退出 (code={proc.returncode})",
            }
    except subprocess.TimeoutExpired:
        # Still running after 0.35s -> GUI process successfully spawned!
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
    return {"launched": app_name, "cmd": cmd, "pid": proc.pid, "started": True}


async def run_shell_command(command: str, cwd: str = "", timeout: int = 20) -> dict[str, Any]:
    raw_cwd = (cwd or "").strip()
    if not raw_cwd:
        target_cwd = workspace_index.default_workspace_dir()
    else:
        p = Path(raw_cwd).expanduser()
        if p.is_dir():
            target_cwd = str(p.resolve())
        else:
            target_cwd = workspace_index.resolve_folder_path(raw_cwd) or str(ROOT_DIR)
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=target_cwd,
        env=desktop_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return {"returncode": -1, "stdout": "", "stderr": f"命令超时 ({timeout}s)"}

    return {
        "returncode": proc.returncode,
        "stdout": stdout.decode("utf-8", errors="replace")[:3000],
        "stderr": stderr.decode("utf-8", errors="replace")[:1500],
    }
