from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import subprocess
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
}

X11_WINDOW_TOOL_RE = re.compile(
    r"\b(xdotool|wmctrl|xprop|xwininfo|xclip|xsel|xte)\b",
    flags=re.IGNORECASE,
)


def is_x11_window_tool(command: str) -> bool:
    return bool(X11_WINDOW_TOOL_RE.search(command or ""))


def list_running_gui_apps() -> list[str]:
    """Wayland-safe, zero-subprocess scan of currently running desktop apps via /proc."""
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
    Lightweight (~15ms) Wayland-native active/focused window detector via GNOME AT-SPI.
    Returns {'app': ..., 'title': ..., 'summary': ...}; never raises if AT-SPI is unavailable.
    """
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        desktop = Atspi.get_desktop(0)
        if not desktop:
            return {"app": "", "title": "", "summary": ""}
        active_windows: list[tuple[str, str]] = []
        n_apps = min(desktop.get_child_count(), 64)
        for i in range(n_apps):
            app = desktop.get_child_at_index(i)
            if not app:
                continue
            app_name = (app.get_name() or "").strip()
            if app_name.lower() in ("gnome-shell", "token-monitor", "xdg-desktop-portal-gnome"):
                continue
            n_wins = min(app.get_child_count(), 16)
            for j in range(n_wins):
                win = app.get_child_at_index(j)
                if not win:
                    continue
                st = win.get_state_set()
                if st and st.contains(Atspi.StateType.ACTIVE):
                    win_title = (win.get_name() or "").strip()
                    active_windows.append((app_name, win_title))
        if active_windows:
            app_name, win_title = active_windows[0]
            summary = f"{app_name} | {win_title[:80]}" if win_title else app_name
            return {"app": app_name, "title": win_title[:120], "summary": summary}
    except Exception:
        pass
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
    """Fast structured system health snapshot (RAM, disk, running desktop apps)."""
    mem_total_gb = 0.0
    mem_avail_gb = 0.0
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
        st = shutil.disk_usage("/")
        disk_total_gb = round(st.total / (1024**3), 1)
        disk_free_gb = round(st.free / (1024**3), 1)
    except Exception:
        pass
    load_avg = ""
    try:
        load_avg = " ".join(Path("/proc/loadavg").read_text().split()[:3])
    except Exception:
        pass
    return {
        "memory_available_gib": mem_avail_gb,
        "memory_total_gib": mem_total_gb,
        "disk_root_free_gib": disk_free_gb,
        "disk_root_total_gib": disk_total_gb,
        "load_avg_1_5_15m": load_avg,
        "running_gui_apps": list_running_gui_apps(),
    }


def desktop_env() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("DISPLAY", ":0")
    # Detect active wayland socket if present
    rt = Path(env["XDG_RUNTIME_DIR"])
    if "WAYLAND_DISPLAY" not in env:
        for cand in ("wayland-0", "wayland-1"):
            if (rt / cand).exists():
                env["WAYLAND_DISPLAY"] = cand
                break
    return env


def is_high_risk_command(command: str) -> tuple[bool, str]:
    for pat in HIGH_RISK_PATTERNS:
        if re.search(pat, command, flags=re.IGNORECASE):
            return True, f"命中高危命令规则: {pat}"
    return False, ""


def open_vscode(target_path: str = "") -> dict[str, Any]:
    code_bin = shutil.which("code") or "/snap/bin/code"
    if not Path(code_bin).exists():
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
    subprocess.Popen(
        [code_bin, expanded],
        env=desktop_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"launched": "vscode", "path": expanded}


def open_app(app_name: str, arg: str = "") -> dict[str, Any]:
    key = app_name.strip().lower()
    if key in ("vscode", "vs code", "code"):
        return open_vscode(arg)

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
    exe = shutil.which(cmd_list[0])
    if not exe:
        raise RuntimeError(f"未找到应用 `{app_name}`")
    cmd = [exe] + cmd_list[1:]
    if arg:
        cmd.append(arg)
    subprocess.Popen(
        cmd,
        env=desktop_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"launched": app_name, "cmd": cmd}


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


async def run_freefall_task(
    text: str,
    brain_mode: str = "local",
    dry_run: bool = False,
    timeout: int = 90,
) -> dict[str, Any]:
    """
    Forward a natural language instruction directly to the downloaded Freefall Linux AppImage.
    Supports switching Freefall's planner between local AMD 395 (:8731) and cloud Gemini.
    """
    bin_path = Path(config.freefall_bin)
    if not bin_path.exists():
        raise RuntimeError(f"未找到 Freefall 可执行文件: {bin_path}")

    env = desktop_env()
    for pk in ("ALL_PROXY", "all_proxy"):
        if pk in env and env[pk].startswith("socks://"):
            env[pk] = "socks5://" + env[pk][len("socks://"):]
    if brain_mode == "gemini":
        if not config.gemini_api_key:
            raise RuntimeError("请先在设置里填写 Gemini API Key 再切换到 Gemini 模式")
        env["GEMINI_API_KEY"] = config.gemini_api_key
        provider = f"gemini:{config.gemini_model}"
    elif brain_mode == "openai":
        if not config.openai_api_key:
            raise RuntimeError("请先在设置里填写 OpenAI / 中转站 API Key")
        env["OPENAI_API_KEY"] = config.openai_api_key
        env["OPENAI_BASE_URL"] = config.openai_base_url
        provider = f"openai:{config.openai_model}"
    else:
        env["OPENAI_API_KEY"] = config.local_llm_api_key or "local"
        env["OPENAI_BASE_URL"] = config.local_llm_base_url
        provider = f"openai:{config.local_llm_model}"

    mode_flag = ["--mode", "dry-run"] if dry_run else []
    brain_log = LOGS_DIR / "freefall-brain.log"

    # Start a short-lived Freefall brain on 127.0.0.1:8765 if not already listening
    brain_proc = None
    try:
        r_check = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            "ss -ltn | grep -q ':8765 '",
        )
        await r_check.wait()
        need_brain = r_check.returncode != 0
    except Exception:
        need_brain = True

    if need_brain:
        lf = open(brain_log, "ab")
        brain_proc = await asyncio.create_subprocess_exec(
            str(bin_path),
            "brain",
            "--provider",
            provider,
            "--decider",
            "local",
            "--stt-language",
            "zh",
            env=env,
            stdout=lf,
            stderr=lf,
        )
        await asyncio.sleep(2.5)

    cmd = [
        str(bin_path),
        "client",
        "--brain",
        "ws://127.0.0.1:8765/v1/session",
        "--yes",
        *mode_flag,
        "--text",
        text,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return {
            "engine": "freefall",
            "provider": provider,
            "returncode": proc.returncode,
            "cmd": " ".join(shlex.quote(c) for c in cmd),
            "stdout": stdout.decode("utf-8", errors="replace")[:3000],
            "stderr": stderr.decode("utf-8", errors="replace")[:1500],
        }
    except asyncio.TimeoutError:
        proc.kill()
        return {
            "engine": "freefall",
            "provider": provider,
            "returncode": -1,
            "stdout": "",
            "stderr": f"Freefall 执行超时 ({timeout}s)",
        }
    finally:
        if brain_proc is not None and brain_proc.returncode is None:
            brain_proc.terminate()
            try:
                await asyncio.wait_for(brain_proc.wait(), timeout=3)
            except Exception:
                brain_proc.kill()
