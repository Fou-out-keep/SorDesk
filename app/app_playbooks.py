from __future__ import annotations

"""
Lightweight dynamic App Playbooks (~30 tokens per turn, injected ONLY for the current
foreground app so SYSTEM_PROMPT KV-Cache stays 100% intact and zero prompt bloat!).
Also detects unexpected modal/popup window titles for focus-hijack awareness.
"""

from typing import Any

_APP_PLAYBOOKS: list[tuple[tuple[str, ...], str]] = [
    (
        ("code", "vscode", "cursor", "vscodium", "antigravity"),
        "IDE捷径：找文件优先 app_search(mode='file') 或 Ctrl+P；调命令面板用 Ctrl+Shift+P；切终端 Ctrl+`；左侧文件树滚轮坐标约(130,500)，右侧代码区约(620,500)。",
    ),
    (
        ("wechat", "weixin", "微信"),
        "微信捷径：找联系人/群优先用 app_search(Ctrl+F) 搜索；左侧会话列表滚轮坐标约(200,500)，右侧聊天区约(650,500)；发送前确认对象正确。",
    ),
    (
        ("chrome", "chromium", "google-chrome", "brave", "edge", "firefox"),
        "浏览器捷径：已连 CDP 时优先 browser_* 工具；无 CDP 时用 app_search(Ctrl+F) 搜页内文字，Ctrl+L 输网址，长页面用 desktop_scroll_find；视频快进/退回/跳转指定分钟秒数一律用 desktop_video_seek（自动读进度并校准，严禁盲点进度条！）。",
    ),
    (
        ("nautilus", "files", "nemo", "dolphin", "thunar", "explorer", "文件", "资源管理器"),
        "文件管理器捷径：跳转目录优先 Ctrl+L 输入路径回车；搜当前目录用 app_search(Ctrl+F)；长列表用 desktop_scroll_find。",
    ),
    (
        ("gnome-terminal", "terminal", "alacritty", "kitty", "wezterm", "konsole", "ptyxis", "windowsterminal", "powershell", "cmd"),
        "终端捷径：查文件/进程/日志优先直接用 run_shell 一步获取结果；终端内复制粘贴用 Ctrl+Shift+C / Ctrl+Shift+V。",
    ),
    (
        ("obsidian",),
        "Obsidian捷径：搜笔记优先 Ctrl+O（快速切换）或 Ctrl+Shift+F（全局搜索）；左栏目录树滚轮约(150,500)，正文区约(620,500)。",
    ),
    (
        ("gnome-control-center", "settings", "系统设置"),
        "系统设置捷径：找具体设置项优先用 app_search(Ctrl+F) 或对右侧内容区(650,500)调用 desktop_scroll_find。",
    ),
]

_MODAL_POPUP_CUES = (
    "另存为",
    "打开文件",
    "选择文件",
    "选择文件夹",
    "权限",
    "授权",
    "认证",
    "身份验证",
    "更新",
    "软件更新",
    "提示",
    "警告",
    "确认",
    "登录",
    "密码",
    "save as",
    "open file",
    "authenticate",
    "authentication",
    "permission",
    "software updater",
    "confirm",
    "sign in",
    "password",
)


def get_app_playbook_hint(active_win: dict[str, Any] | None) -> str:
    """Return a crisp 1-line pro shortcut hint matching ONLY the current foreground app (0 prompt bloat)."""
    if not active_win:
        return ""
    hay = f"{active_win.get('app', '')} {active_win.get('title', '')}".strip().lower()
    if not hay:
        return ""
    for keys, hint in _APP_PLAYBOOKS:
        if any(k in hay for k in keys):
            return hint
    return ""


def is_modal_or_popup_window(win_info: dict[str, Any] | None) -> bool:
    if not win_info:
        return False
    hay = f"{win_info.get('app', '')} {win_info.get('title', '')}".strip().lower()
    if not hay:
        return False
    return any(k in hay for k in _MODAL_POPUP_CUES)


def detect_focus_shift_note(
    prev_win: dict[str, Any] | None,
    cur_win: dict[str, Any] | None,
    action: str,
) -> tuple[bool, str]:
    """
    Compare before/after foreground window to detect unexpected modal dialogs or focus hijacks.
    Returns (focus_changed, warning_or_info_note).
    """
    prev_sum = str((prev_win or {}).get("summary") or "").strip()
    cur_sum = str((cur_win or {}).get("summary") or "").strip()
    if not cur_sum:
        return False, ""
    focus_changed = bool(prev_sum) and (cur_sum != prev_sum)
    if not focus_changed:
        return False, f"\n[当前焦点窗口]: {cur_sum}"

    is_expected_switch = action in ("open_app", "open_vscode", "desktop_hotkey", "browser_open", "browser_switch_tab")
    if is_modal_or_popup_window(cur_win) and not is_expected_switch:
        return (
            True,
            f"\n[⚠️ 焦点突变/弹窗提示]: 焦点窗口已切换为 `{cur_sum}`（疑似弹出对话框/权限或确认框），请先根据最新画面处理该弹窗，切勿盲目继续点击原窗口坐标！",
        )
    if not is_expected_switch:
        prev_app = str((prev_win or {}).get("app") or "").strip().lower()
        cur_app = str((cur_win or {}).get("app") or "").strip().lower()
        if prev_app and cur_app and prev_app != cur_app:
            return (
                True,
                f"\n[⚠️ 焦点切换]: 前台应用由 `{prev_sum}` 变为 `{cur_sum}`，请先确认是否需要处理新窗口。",
            )
    return True, f"\n[当前焦点窗口(已切换)]: {cur_sum}"
