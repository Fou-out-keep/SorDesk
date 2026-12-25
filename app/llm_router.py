from __future__ import annotations

import asyncio
import base64
from difflib import SequenceMatcher
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
from PIL import Image, ImageDraw

from .app_playbooks import detect_focus_shift_note, get_app_playbook_hint
from .browser_ctl import chrome_ctl
from .config import config
from .gui_grounder import gui_grounder
from .atspi_ctl import atspi_ctl
from .ocr_service import ocr_service
from .portal_desktop import portal_desktop
from .system_ctl import (
    get_active_window_info,
    get_system_brief,
    is_external_messaging_window,
    is_high_risk_command,
    is_x11_window_tool,
    list_running_gui_apps,
    open_app,
    open_vscode,
    run_shell_command,
)
from .workspace_index import workspace_index

logger = logging.getLogger("recommend.router")

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]

SYSTEM_PROMPT = """你是运行在用户桌面主机（Linux GNOME Wayland）上的智能语音桌面助手。
用户通过手机语音或文字向你下达指令。语音转写偶有同音字、口语省略或中英混说（例如“微思扣的”→VSCode，“吉皮提”→ChatGPT，“千问/困四”→Qwen4，“可龙/克罗姆”→Chrome，“反重力”→Antigravity），请先结合上下文、自动发现的本机项目目录映射与当前屏幕内容准确理解用户的真实意图。

你必须严格输出**单个合法 JSON 对象**（简短思考不超过 80 字后立刻输出，不要在 JSON 外输出任何多余解释文字）。

### 决策框架（先思考意图，再选最少最准的动作）
1. **纯问答 / 读屏 / 总结 / 闲聊**：
   - 如果用户只是问屏幕上显示了什么、让你解释/总结/翻译、或者普通聊天，**不要调用任何工具**，直接返回 `done`，用自然、清晰、简洁的中文回答。
2. **指令不明确 / 缺少关键信息（主动追问，绝不瞎点）**：
   - 如果用户说的对象或内容明显缺失（例如只说“帮我发个消息”但没说发给谁、发什么，或屏幕上有多个相似按钮且上下文无从推断），**不要瞎点**，直接返回 `ask_user` 动作礼貌追问一句并给出 2~3 个快捷选项！
3. **查电脑状态 / 内存 / 运行了什么软件**：
   - 若上方环境里已提供 `[实时系统状态]`，**直接用 1~2 句精炼中文（60字内，适合手机小屏）返回 `done` 回答，绝不要再多余调用 `system_brief`**；未提供时再调用 `system_brief`。
4. **桌面 & 网页操作（尽量 1~3 步完成）**：
   - 本机是 **GNOME Wayland**：**绝对禁止**在 `run_shell` 中使用 `xdotool / wmctrl / xprop / xwininfo / xclip`！
   - **打开指定项目/文件夹**：若用户要打开某个工程或文件夹，优先从「本机自动发现的项目/文件夹路径映射」里选取对应的真实绝对路径传给 `open_vscode` 或 `run_shell`（即使语音里存在轻微拼写偏差，也要对照路径映射表修正到真实存在的目录！），也可直接传文件夹名自动解析。
   - 打开应用：直接用 `open_vscode` 或 `open_app`（支持 微信/wechat、Chrome/浏览器、VSCode、Antigravity/反重力、Obsidian、终端、文件管理器、系统设置、计算器）。
   - **当「桌面控屏: 未开启」且用户要求看屏/点击/操作画面时**：**严禁**让用户去手机设置里找不存在的开关，也**不要**用 `ask_user` 空等！立刻调用 `enable_desktop_control` 在电脑桌面弹出系统「共享屏幕/远程控制」授权弹窗，并直接 `done` 提示用户在屏幕上点一下「共享/允许」即可！
   - 若要切回已打开的桌面软件，优先点击屏幕左侧 Dock 图标或使用 `desktop_ocr_click` / `desktop_hotkey`（如 `["Alt_L", "Tab"]`）。
   - 操控已连接 CDP 的 Chrome 网页（切标签、点对话、发消息）：优先用 `browser_*`。
   - **一步复合输入**：需要“点某个输入框并输入文字/发送”时，优先直接用 `desktop_ocr_click_and_type` 或 `desktop_click_and_type`，一步到位！
   - **有文字的按钮**：优先看下方 `[当前窗口原生控件(AT-SPI)]` 或 `[当前屏幕OCR精确坐标(0~1000)]` 用 `desktop_ocr_click`（内部已自动串接 AT-SPI → PP-OCRv6 → MAI-UI 三级定位）；若图上出现 `#1 #2` 重名编号，可直接用对应编号坐标调 `desktop_click`。
   - **屏外目标 3 级寻路（绝不轻易放弃说找不到）**：当前画面没看到目标时，① 优先用 `app_search`（应用内 `Ctrl+F` / IDE 内 `mode="file"`）1 秒搜出；② 无法搜索的长列表/设置页用 `desktop_scroll_find` 本地高速边滚边找；③ 纯图或长文阅读用带 `(x, y)` 坐标的 `desktop_scroll` 定点翻页。
   - **悬停/拖拽/剪贴板**：需要鼠标移上去才显示的二级菜单或隐藏图标用 `desktop_hover`；滑块/滚动条/框选用 `desktop_drag`；仅当用户明确提到「剪贴板 / 我刚复制的」时才允许调用 `clipboard_read`。
   - **视频快进/后退/跳转指定时间（B站/YouTube/任意播放器）**：**一律使用 `desktop_video_seek`**（传 `target_seconds` 如两分钟=120，或相对 `delta_seconds` 如快进30秒=30、退回15秒=-15，可顺手给播放器画面中心 `(x, y)`）；**严禁**用 `desktop_click` 或 `desktop_gui_click` 去盲猜隐藏进度条像素！
   - **无文字的小图标 / 密集工具栏（如 VSCode 扩展图标、齿轮、关闭叉号、系统托盘图标）**：优先用 `desktop_gui_click` / `desktop_gui_click_and_type` 调用专用高精度视觉定位模型精准点击！
   - **失败反思与弹窗处理**：若系统提示 `⚠️ 焦点突变/弹窗提示`，先处理新弹窗再继续原任务；若提示 `⚠️ 画面几乎无变化`，**禁止重复完全相同的失败动作**，立刻换路（换关键词、改用 `desktop_gui_click`、搜索或滚屏）。
   - 只有在用户明确要求查文件、改代码、跑终端命令或查具体日志时，才使用 `run_shell`。

### 可用动作 Schema（每次只返回一个 JSON）
每个 JSON 都应包含：
- `"intent"`: 一句简短中文概括你理解到的用户真实意图
- `"thought"`: 给用户看的简短中文进度（10~18字，禁止出现英文工具名）
- `"after_reply"`（可选，极速一步闭环）：如果**仅需这 1 个动作**就能直接完成用户全部目标（如打开软件、打开指定工程、点击单个明确按钮、输入并发送、执行快捷键、滚屏、切标签、边滚边点），请顺手填写完成后给用户的自然简洁中文回复（如 `"已帮你打开微信。"`）；动作成功且变化验证通过时系统会直接返回此回复！注意：**需要读取返回内容（`system_brief`/`run_shell`/`browser_snapshot`/`browser_tabs`/`clipboard_read`）、悬停展开菜单（`desktop_hover`）或多步任务切勿填 `after_reply`**。
- `"action"` 及对应参数：

- `{"intent":"...", "thought":"正在打开 VSCode 项目", "action":"open_vscode", "path":"<真实目录路径或项目文件夹名，留空打开默认工作区>"}`
- `{"intent":"...", "thought":"正在打开微信", "action":"open_app", "app":"wechat|chrome|terminal|files|settings|vscode|antigravity|obsidian|calculator", "arg":""}`
- `{"intent":"...", "thought":"正在唤起桌面控屏授权", "action":"enable_desktop_control"}`
- `{"intent":"...", "thought":"正在查看电脑状态", "action":"system_brief"}`
- `{"intent":"...", "thought":"查看浏览器标签页", "action":"browser_tabs"}`
- `{"intent":"...", "thought":"打开目标网页", "action":"browser_open", "url":"https://...", "new_tab":true}`
- `{"intent":"...", "thought":"切换到目标标签页", "action":"browser_switch_tab", "query":"chatgpt"}`
- `{"intent":"...", "thought":"读取网页内容", "action":"browser_snapshot", "tab_query":""}`
- `{"intent":"...", "thought":"点击网页元素", "action":"browser_click_text", "text":"按钮或对话标题", "tab_query":""}`
- `{"intent":"...", "thought":"输入并发送网页消息", "action":"browser_send_text", "text":"完整内容", "tab_query":"", "press_enter":true}`
- `{"intent":"...", "thought":"应用内搜索目标", "action":"app_search", "query":"搜索关键词", "mode":"find|file", "press_enter":true}`
- `{"intent":"...", "thought":"滚动查找目标", "action":"desktop_scroll_find", "text":"要找的文字", "x":500, "y":500, "direction":"down|up", "max_scrolls":5, "click":true}`
- `{"intent":"...", "thought":"点击目标文字", "action":"desktop_ocr_click", "text":"屏幕上的文字"}`
- `{"intent":"...", "thought":"点击并输入内容", "action":"desktop_ocr_click_and_type", "target_text":"输入框或附近文字", "text":"要输入的文字", "press_enter":true, "clear_first":false}`
- `{"intent":"...", "thought":"精准定位并点击图标", "action":"desktop_gui_click", "target":"目标图标或按钮的清晰描述，如VSCode左侧栏扩展图标", "button":"left", "double":false}`
- `{"intent":"...", "thought":"精准定位并输入文字", "action":"desktop_gui_click_and_type", "target":"输入框图标或区域描述", "text":"要输入的文字", "press_enter":true, "clear_first":false}`
- `{"intent":"...", "thought":"点击目标位置", "action":"desktop_click", "x":500, "y":500, "button":"left", "clicks":1, "label":"目标名称"}`
- `{"intent":"...", "thought":"点击位置并输入内容", "action":"desktop_click_and_type", "x":500, "y":500, "text":"要输入的文字", "press_enter":true, "clear_first":false, "label":"输入框"}`
- `{"intent":"...", "thought":"悬停展开菜单", "action":"desktop_hover", "text":"目标文字(或留空用x,y)", "x":500, "y":500}`
- `{"intent":"...", "thought":"拖拽目标", "action":"desktop_drag", "x1":200, "y1":500, "x2":600, "y2":500}`
- `{"intent":"...", "thought":"输入文字", "action":"desktop_type", "text":"要输入的文字", "press_enter":false}`
- `{"intent":"...", "thought":"执行快捷键", "action":"desktop_hotkey", "keys":["Control_L","c"], "repeat":1}`
- `{"intent":"...", "thought":"精准跳转视频进度", "action":"desktop_video_seek", "target_seconds":120, "delta_seconds":0, "x":400, "y":450}`
- `{"intent":"...", "thought":"定点滚动区域", "action":"desktop_scroll", "x":500, "y":500, "dy":5, "dx":0}`
- `{"intent":"...", "thought":"读取剪贴板内容", "action":"clipboard_read"}`
- `{"intent":"...", "thought":"写入剪贴板", "action":"clipboard_write", "text":"要复制的内容"}`
- `{"intent":"...", "thought":"查询本机文件/命令", "action":"run_shell", "command":"ls -la", "cwd":""}`
- `{"intent":"...", "thought":"等待界面加载", "action":"wait", "seconds":1.0}`
- `{"intent":"...", "thought":"向你确认细节", "action":"ask_user", "question":"自然简洁的追问问题", "options":["选项1","选项2"]}`
- `{"intent":"...", "thought":"整理回复", "action":"done", "reply":"给用户的自然简洁中文回复（不暴露英文工具名或JSON字段）"}`

严格要求：
- 仅输出合法 JSON；支持多轮上下文指代与纠错（如“不对”“重发”“点左边那个”“总结刚才看到的”）。
- 任务完成后立刻返回 `done`，不要做无意义的重复确认步骤。
"""


def _extract_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {"action": "done", "reply": text[:500] or "已完成处理"}


_STREAM_THOUGHT_RE = re.compile(r'"thought"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _extract_streaming_thought(buf: str) -> str | None:
    """
    Extract completed `"thought": "..."` field from an in-progress SSE JSON stream
    so the phone receives live progress in ~0.5-0.8s instead of waiting for full completion.
    """
    if not buf or '"thought"' not in buf:
        return None
    m = _STREAM_THOUGHT_RE.search(buf)
    if not m:
        return None
    try:
        val = json.loads(f'"{m.group(1)}"')
    except Exception:
        val = m.group(1)
    s = str(val or "").strip()
    return s if len(s) >= 2 else None


def _resize_for_vlm(jpeg_bytes: bytes | None, max_width: int = 1280, quality: int = 78) -> bytes | None:
    """Downscale desktop frame to <=1280px wide for ~2x faster local Qwen4 vision prefill.
    Normalized 0~1000 coordinates stay 100% invariant."""
    if not jpeg_bytes:
        return None
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            w, h = img.size
            if w <= max_width:
                return jpeg_bytes
            new_w = max_width
            new_h = max(1, int(round(h * (new_w / float(w)))))
            resized = img.resize((new_w, new_h), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue()
    except Exception:
        return jpeg_bytes


def _frame_signature(jpeg_bytes: bytes | None) -> list[int] | None:
    """Fast 24x14 grayscale visual fingerprint (<2ms) for before/after screen change detection."""
    if not jpeg_bytes:
        return None
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            thumb = img.convert("L").resize((24, 14), Image.Resampling.BILINEAR)
            return list(thumb.getdata())
    except Exception:
        return None


def _frame_diff_score(sig_a: list[int] | None, sig_b: list[int] | None) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 100.0
    diff = sum(abs(a - b) for a, b in zip(sig_a, sig_b))
    return round(diff / float(len(sig_a)), 2)


def _local_patch_signature(
    jpeg_bytes: bytes | None,
    nx: float,
    ny: float,
    box_w: int = 160,
    box_h: int = 120,
) -> list[int] | None:
    """
    Fast 16x12 grayscale fingerprint of a 160x120 patch centered on click point (nx, ny).
    Catches small UI updates (checkbox toggle, radio button, input focus cursor) that whole-screen
    diff (<0.2) would falsely treat as 'missed click'!
    """
    if not jpeg_bytes:
        return None
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            w, h = img.size
            cx = int(round(max(0.0, min(1.0, nx)) * w))
            cy = int(round(max(0.0, min(1.0, ny)) * h))
            hw = max(24, min(w // 2, box_w // 2))
            hh = max(24, min(h // 2, box_h // 2))
            x0 = max(0, min(w - 2 * hw, cx - hw))
            y0 = max(0, min(h - 2 * hh, cy - hh))
            crop = img.crop((x0, y0, min(w, x0 + 2 * hw), min(h, y0 + 2 * hh)))
            thumb = crop.convert("L").resize((16, 12), Image.Resampling.BILINEAR)
            return list(thumb.getdata())
    except Exception:
        return None


def _find_duplicate_ocr_candidates(
    ocr_items: list[tuple[int, int, str]],
    instruction: str,
    force_all: bool = False,
    max_badges: int = 10,
) -> list[tuple[int, int, int, str]]:
    """
    Lightweight On-Demand Set-of-Mark: detects duplicate short UI labels (e.g. multiple '删除'/'打开')
    ONLY when ambiguous with the user's instruction or on retry, returning [(badge_id, nx, ny, txt), ...].
    """
    if not ocr_items:
        return []
    groups: dict[str, list[tuple[int, int, str]]] = {}
    for nx, ny, txt in ocr_items:
        norm = re.sub(r"\s+", "", (txt or "").strip().lower())
        if 2 <= len(norm) <= 14:
            groups.setdefault(norm, []).append((nx, ny, txt))

    inst_norm = re.sub(r"\s+", "", (instruction or "").strip().lower())
    chosen: list[tuple[int, int, str]] = []
    for norm, pts in groups.items():
        if len(pts) < 2:
            continue
        if force_all or (norm in inst_norm):
            chosen.extend(pts)

    if not chosen:
        return []
    chosen.sort(key=lambda it: (it[1] // 20, it[0]))
    return [(idx + 1, nx, ny, txt) for idx, (nx, ny, txt) in enumerate(chosen[:max_badges])]


def _annotate_som_badges(jpeg_bytes: bytes, candidates: list[tuple[int, int, int, str]]) -> bytes:
    """Overlay crisp #1 #2 #3 corner pills next to duplicate candidates on the 896px VLM copy (~2ms)."""
    if not jpeg_bytes or not candidates:
        return jpeg_bytes
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            canvas = img.convert("RGB")
            w, h = canvas.size
            draw = ImageDraw.Draw(canvas)
            for bid, nx, ny, _ in candidates:
                px = max(14, min(w - 28, int(round(nx * w / 1000.0))))
                py = max(12, min(h - 18, int(round(ny * h / 1000.0))))
                tag = f"#{bid}"
                tw = 8 + 7 * len(tag)
                th = 16
                x0 = max(2, px - tw // 2)
                y0 = max(2, py - th - 6)
                draw.rounded_rectangle((x0, y0, x0 + tw, y0 + th), radius=4, fill=(0, 113, 255), outline=(255, 255, 255))
                draw.text((x0 + 4, y0 + 2), tag, fill=(255, 255, 255))
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=72, optimize=True)
            return buf.getvalue()
    except Exception:
        return jpeg_bytes


def _has_direct_target_hit(
    instruction: str,
    atspi_ctrls: list[dict[str, Any]],
    ocr_items: list[tuple[int, int, str]],
    has_duplicates: bool,
) -> bool:
    """
    True when a short single-click instruction explicitly names a unique visible button already
    present in AT-SPI or OCR -> allows dropping Step-1 thinking budget 64 -> 0 (~0.9s visual click!).
    """
    if has_duplicates:
        return False
    s = (instruction or "").strip()
    if not s or len(s) > 18:
        return False
    low = s.lower()
    if any(c in low for c in _COMPLEX_MULTI_CUES):
        return False
    if not any(v in low for v in ("点", "按下", "打开", "选", "click")):
        return False
    # Check if any 2..12 char label from AT-SPI or OCR appears directly inside the instruction
    labels: list[str] = [str(c.get("name") or "") for c in (atspi_ctrls or [])]
    labels.extend(txt for _, _, txt in (ocr_items or []))
    inst_compact = re.sub(r"\s+", "", low)
    for lbl in labels:
        t = re.sub(r"\s+", "", lbl.strip().lower())
        if 2 <= len(t) <= 12 and t in inst_compact:
            return True
    return False


def _fmt_mmss(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "00:00"
    total = int(round(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def _parse_clock_str(raw: str) -> int | None:
    parts = [p for p in (raw or "").strip().split(":") if p.isdigit()]
    if len(parts) == 2:
        m, s = int(parts[0]), int(parts[1])
        if 0 <= s < 60 and m <= 600:
            return m * 60 + s
    elif len(parts) == 3:
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
        if 0 <= m < 60 and 0 <= s < 60 and h <= 24:
            return h * 3600 + m * 60 + s
    return None


_TC_PAIR_RE = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?)\s*[/|]\s*(\d{1,2}:\d{2}(?::\d{2})?)")
_TC_SINGLE_RE = re.compile(r"(?<!\d)(\d{1,2}:\d{2}(?::\d{2})?)(?!\d)")


def _parse_video_timecode_from_ocr(
    ocr_items: list[tuple[int, int, str]],
) -> tuple[int, int, float, float] | None:
    """
    Extract `(current_sec, duration_sec, tc_nx, tc_ny)` from player HUD OCR items.
    Ignores GNOME top-bar clock (ny < 80) and handles BOTH single-box (`00:18 / 14:25`)
    and horizontally adjacent split boxes (`00:18` + `/ 14:25`).
    """
    if not ocr_items:
        return None
    body_items = [(nx, ny, (txt or "").strip()) for nx, ny, txt in ocr_items if ny >= 80 and (txt or "").strip()]
    # 1) Direct single-box `cur / dur`
    for nx, ny, txt in body_items:
        m = _TC_PAIR_RE.search(txt)
        if m:
            cur = _parse_clock_str(m.group(1))
            dur = _parse_clock_str(m.group(2))
            if cur is not None and dur is not None and dur >= 5 and cur <= dur + 3:
                return cur, dur, nx / 1000.0, ny / 1000.0

    # 2) Horizontally adjacent split boxes on the same HUD row
    singles: list[tuple[int, int, int, str]] = []
    for nx, ny, txt in body_items:
        # Avoid matching long sentences or dates
        if len(txt) > 18:
            continue
        m = _TC_SINGLE_RE.search(txt)
        if m:
            sec = _parse_clock_str(m.group(1))
            if sec is not None:
                singles.append((nx, ny, sec, txt))
    singles.sort(key=lambda it: (it[1] // 18, it[0]))
    for i in range(len(singles) - 1):
        nx1, ny1, s1, _ = singles[i]
        nx2, ny2, s2, _ = singles[i + 1]
        if abs(ny1 - ny2) <= 20 and 0 < (nx2 - nx1) <= 150 and s2 >= 5 and s1 <= s2 + 3:
            return s1, s2, ((nx1 + nx2) / 2.0) / 1000.0, ((ny1 + ny2) / 2.0) / 1000.0
    return None


_PRECISION_SEEK_CUES = ("快进到", "跳到", "跳转到", "进度条", "第几分钟", "两分钟", "三分钟", "分钟处", "秒处")


_NON_VISUAL_TOOLS = frozenset({"system_brief", "run_shell", "browser_tabs", "browser_snapshot", "clipboard_read"})
_ONE_STEP_COMPLETABLE_ACTIONS = frozenset(
    {
        "open_app",
        "open_vscode",
        "desktop_ocr_click",
        "desktop_ui_click",
        "desktop_gui_click",
        "desktop_click",
        "desktop_ocr_click_and_type",
        "desktop_ui_click_and_type",
        "desktop_gui_click_and_type",
        "desktop_click_and_type",
        "desktop_scroll_find",
        "desktop_drag",
        "app_search",
        "clipboard_write",
        "desktop_type",
        "desktop_hotkey",
        "desktop_scroll",
        "browser_open",
        "browser_switch_tab",
        "browser_click_text",
        "browser_send_text",
    }
)
_VISUAL_CUE_WORDS = (
    "屏幕", "画面", "截图", "上面", "下面", "左边", "右边", "左侧", "右侧",
    "左上", "右上", "左下", "右下", "这里", "那里", "这个", "那个", "按钮",
    "图标", "点击", "点一下", "点开", "按下", "输入", "打字", "发送", "发给",
    "回复", "搜索", "滚动", "下滑", "上滑", "关闭", "关掉", "最小化", "最大化",
    "窗口", "看到", "显示", "总结", "翻译", "解释", "报错", "错误", "什么内容",
    "当前页", "页面", "网页", "标签", "聊", "消息", "微信里", "里面点",
)
_SYSTEM_STATUS_WORDS = (
    "内存", "显存", "cpu", "gpu", "硬盘", "磁盘", "空间", "运行状态", "系统状态",
    "电脑状态", "负载", "温度", "网速", "进程", "性能", "资源占用", "ip地址",
)
_DIRECT_LAUNCH_VERBS = ("打开", "启动", "开一下", "帮我开", "open ")
_DIRECT_APP_TARGETS = (
    "微信", "wechat", "vscode", "vs code", "微思扣", "代码编辑器", "终端", "terminal",
    "chrome", "浏览器", "文件管理器", "文件夹", "系统设置", "设置", "计算器", "obsidian",
    "antigravity", "反重力",
)
_COMPLEX_MULTI_CUES = ("然后", "接着", "之后", "再", "并且", "同时", "如果", "发给", "回复", "命令", "脚本", "日志", "查找", "删除")


_WORKSPACE_HINT_CUES = (
    "打开", "启动", "vscode", "vs code", "微思扣", "代码", "工程", "项目",
    "目录", "文件夹", "文件", "终端", "路径", "编译", "运行", "git", "脚本", "日志",
)


def _needs_system_brief_prefetch(instruction: str) -> bool:
    low = (instruction or "").strip().lower()
    return any(k in low for k in _SYSTEM_STATUS_WORDS)


def _needs_workspace_hint(instruction: str) -> bool:
    low = (instruction or "").strip().lower()
    return any(k in low for k in _WORKSPACE_HINT_CUES)


def _instruction_needs_initial_vision(instruction: str) -> bool:
    """
    Smart Vision-Skip: skip heavy Step-1 screenshot + OCR ONLY when the instruction is
    unmistakably non-visual (pure system status query, direct app/project launch, or greeting).
    """
    s = (instruction or "").strip()
    if not s:
        return False
    low = s.lower()
    if any(k in low for k in _VISUAL_CUE_WORDS):
        return True
    # Pure system status inquiry (e.g. "帮我看看当前电脑内存和运行状态")
    if any(k in low for k in _SYSTEM_STATUS_WORDS) and len(s) <= 36:
        return False
    # Direct single-step app or workspace folder launch (e.g. "打开微信", "打开VSCode里面的llamcpp")
    if any(v in low for v in _DIRECT_LAUNCH_VERBS) and not any(c in low for c in ("然后", "接着", "再", "发给", "搜索", "点")):
        if any(a in low for a in _DIRECT_APP_TARGETS):
            return False
        if workspace_index.resolve_folder_path(s):
            return False
    # Short greeting / pure chat
    plain = re.sub(r"[，。！？、,.!?\s]+", "", low)
    if plain in ("你好", "您好", "在吗", "你是谁", "谢谢", "感谢", "hello", "hi"):
        return False
    return True


def _choose_thinking_budget(
    instruction: str,
    step_idx: int,
    need_vision: bool,
    prefer_zoom_in_next: bool,
    last_action: str,
    direct_target_hit: bool = False,
) -> int:
    """
    Adaptive thinking token cap:
      - 0   : Step-2 pure-text summary, simple status query, OR direct-hit unique visible button (~0.9s!)
      - 64  : Standard Step-1 single-action planning (~520ms text / ~1.0-1.5s vision)
      - 128 : Retries after failed click, multi-step visual loops, or complex instructions
    """
    if step_idx >= 2 and not need_vision and last_action in _NON_VISUAL_TOOLS:
        return 0
    if prefer_zoom_in_next or step_idx >= 3:
        return 128
    low = (instruction or "").strip().lower()
    if len(low) >= 26 or any(k in low for k in _COMPLEX_MULTI_CUES):
        return 128
    if not need_vision and step_idx == 1:
        if any(k in low for k in _SYSTEM_STATUS_WORDS) and not any(v in low for v in _DIRECT_LAUNCH_VERBS):
            return 0
        return 64
    if need_vision and step_idx == 1 and direct_target_hit:
        return 0
    return 64 if step_idx == 1 else 128


async def _wait_for_gui_settle(
    before_sig: list[int] | None,
    max_wait_sec: float,
    min_wait_sec: float = 0.14,
    settle_after_change_sec: float = 0.10,
    poll_interval_sec: float = 0.06,
    before_local_sig: list[int] | None = None,
    click_norm_xy: tuple[float, float] | None = None,
) -> tuple[float, float]:
    """
    Adaptive post-action wait with dual verification (whole-screen + localized 160x120 click patch)
    and loading-transition grace polling:
      - Confirms change immediately when whole_diff >= 1.5 OR local_diff >= 3.5 (catches checkboxes/inputs!).
      - Grants one extra 0.25s grace wait when subtle loading motion (0.45 <= whole_diff < 1.5) is detected.
    Returns (whole_diff, local_diff).
    """
    t0 = time.monotonic()
    await asyncio.sleep(min_wait_sec)
    if before_sig is None or not portal_desktop.status().get("active"):
        rem = max(0.0, min(0.35, max_wait_sec - min_wait_sec))
        if rem > 0:
            await asyncio.sleep(rem)
        return 100.0, 100.0

    def _measure(frame_bytes: bytes | None) -> tuple[float, float]:
        whole = _frame_diff_score(before_sig, _frame_signature(frame_bytes))
        loc = 0.0
        if before_local_sig is not None and click_norm_xy is not None:
            after_loc = _local_patch_signature(frame_bytes, click_norm_xy[0], click_norm_xy[1])
            loc = _frame_diff_score(before_local_sig, after_loc)
        return whole, loc

    last_whole = 0.0
    last_local = 0.0
    grace_used = False
    while True:
        after_frame, _, _, _ = portal_desktop.get_latest_frame()
        last_whole, last_local = await asyncio.to_thread(_measure, after_frame)
        if last_whole >= 1.5 or last_local >= 3.5:
            await asyncio.sleep(settle_after_change_sec)
            settle_frame, _, _, _ = portal_desktop.get_latest_frame()
            sw, sl = await asyncio.to_thread(_measure, settle_frame)
            return max(last_whole, sw), max(last_local, sl)
        if (time.monotonic() - t0) >= max_wait_sec:
            # Loading-state guard: subtle transition starting -> wait 0.25s once to avoid false double-click!
            if not grace_used and (0.45 <= last_whole < 1.5 or 1.5 <= last_local < 3.5):
                grace_used = True
                await asyncio.sleep(0.25)
                g_frame, _, _, _ = portal_desktop.get_latest_frame()
                gw, gl = await asyncio.to_thread(_measure, g_frame)
                return max(last_whole, gw), max(last_local, gl)
            return last_whole, last_local
        await asyncio.sleep(poll_interval_sec)


def _cloud_proxy() -> str | None:
    proxy = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or os.environ.get("ALL_PROXY")
        or os.environ.get("all_proxy")
    )
    if proxy and proxy.startswith("socks://"):
        proxy = "socks5://" + proxy[len("socks://"):]
    return proxy or None


def _adjust_volume(op: str) -> str:
    """Cross-platform local volume control (Windows SendInput VK_VOLUME_* | Linux pactl; 0 LLM, <20ms)."""
    if sys.platform == "win32":
        win_keys = {
            "mute": ("VolumeMute", "已切换静音状态"),
            "up": ("VolumeUp", "已调大音量"),
            "down": ("VolumeDown", "已调小音量"),
        }
        kname, ok_msg = win_keys[op]
        reps = 1 if op == "mute" else 5
        for _ in range(reps):
            portal_desktop.tap_key(kname)
        return ok_msg
    cmds = {
        "mute": (["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"], "已切换静音状态"),
        "up": (["pactl", "set-sink-volume", "@DEFAULT_SINK@", "+10%"], "已调大音量"),
        "down": (["pactl", "set-sink-volume", "@DEFAULT_SINK@", "-10%"], "已调小音量"),
    }
    argv, ok_msg = cmds[op]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=1.5)
        return ok_msg if r.returncode == 0 else f"音量调节失败：{(r.stderr or '').strip()[:80]}"
    except Exception as exc:
        return f"音量调节不可用：{exc}"


def _try_instant_command(instruction: str) -> tuple[str, Callable[[], str]] | None:
    """1ms Zero-LLM instant grammar ONLY for unmistakable single micro-controls."""
    s = re.sub(r"[，。！？、,.!?\s]+", "", instruction).lower()
    if s in ("向下滚", "往下滚", "下滑", "向下滚动", "往下滑", "滚下去", "scrolldown"):
        return "desktop_scroll", lambda: (portal_desktop.scroll(0, 4), "已向下滚动")[1]
    if s in ("向上滚", "往上滚", "上滑", "向上滚动", "往上滑", "滚上去", "scrollup"):
        return "desktop_scroll", lambda: (portal_desktop.scroll(0, -4), "已向上滚动")[1]
    if s in ("回车", "按回车", "enter"):
        return "desktop_hotkey", lambda: (portal_desktop.tap_key("Return"), "已按回车")[1]
    if s in ("按esc", "esc"):
        return "desktop_hotkey", lambda: (portal_desktop.tap_key("Escape"), "已按 Esc")[1]
    if s in ("复制", "拷贝", "copy"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "c"]), "已复制")[1]
    if s in ("粘贴", "paste"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "v"]), "已粘贴")[1]
    if s in ("全选", "selectall"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "a"]), "已全选")[1]
    if s in ("撤销", "撤回", "undo"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "z"]), "已撤销")[1]
    if s in ("保存", "保存一下", "保存文件", "save"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "s"]), "已保存")[1]
    if s in ("刷新", "刷新页面", "重新加载", "refresh"):
        return "desktop_hotkey", lambda: (portal_desktop.tap_key("F5"), "已刷新")[1]
    if s in ("返回上一页", "后退", "上一页", "回退", "goback"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Alt_L", "Left"]), "已返回上一页")[1]
    if s in ("前进", "下一页", "goforward"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Alt_L", "Right"]), "已前进下一页")[1]
    if s in ("放大", "放大一点", "zoomin"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "plus"]), "已放大")[1]
    if s in ("缩小", "缩小一点", "zoomout"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "minus"]), "已缩小")[1]
    if s in ("恢复缩放", "重置缩放", "resetzoom"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "0"]), "已恢复默认缩放")[1]
    if s in ("静音", "取消静音", "切换静音", "mute", "unmute"):
        return "system_volume", lambda: _adjust_volume("mute")
    if s in ("音量大一点", "调大音量", "增大音量", "声音大一点", "volumeup"):
        return "system_volume", lambda: _adjust_volume("up")
    if s in ("音量小一点", "调小音量", "减小音量", "声音小一点", "volumedown"):
        return "system_volume", lambda: _adjust_volume("down")
    if s in ("切窗口", "切换窗口", "下一个窗口"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Alt_L", "Tab"]), "已切换窗口")[1]
    if s in ("下一个标签", "切标签", "下个标签", "nexttab"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "Tab"]), "已切换下一个标签页")[1]
    if s in ("关闭标签", "关掉标签", "关闭当前标签"):
        return "desktop_hotkey", lambda: (portal_desktop.press_combo(["Control_L", "w"]), "已关闭当前标签页")[1]
    return None


_LOCAL_HTTP: httpx.AsyncClient | None = None
_CLOUD_HTTP: httpx.AsyncClient | None = None
_CLOUD_HTTP_PROXY: str | None = None
_OCR_CACHE_SEQ: int = -1
_OCR_CACHE_ITEMS: list[tuple[int, int, str]] = []


def _get_local_http() -> httpx.AsyncClient:
    global _LOCAL_HTTP
    if _LOCAL_HTTP is None or _LOCAL_HTTP.is_closed:
        _LOCAL_HTTP = httpx.AsyncClient(
            timeout=60.0,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
        )
    return _LOCAL_HTTP


def _get_cloud_http() -> httpx.AsyncClient:
    global _CLOUD_HTTP, _CLOUD_HTTP_PROXY
    proxy = _cloud_proxy()
    if _CLOUD_HTTP is None or _CLOUD_HTTP.is_closed or _CLOUD_HTTP_PROXY != proxy:
        _CLOUD_HTTP_PROXY = proxy
        _CLOUD_HTTP = httpx.AsyncClient(
            timeout=60.0,
            trust_env=False,
            proxy=proxy,
            limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
        )
    return _CLOUD_HTTP


def _is_kllmq_local_endpoint(url: str) -> bool:
    u = (url or "").strip().lower()
    return ("127.0.0.1:8731" in u) or ("localhost:8731" in u)


def _is_local_or_lan_url(url: str) -> bool:
    import urllib.parse

    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1") or host.startswith(("10.", "192.168.", "172.16.", "172.17.", "100."))


async def _is_local_llm_saturated() -> tuple[bool, int, int]:
    """2ms non-blocking check of local KllmQ :8730 slot load (skipped cleanly for Ollama/LM Studio/Cloud URLs)."""
    if not _is_kllmq_local_endpoint(config.local_llm_base_url):
        return False, 0, 4
    try:
        r = await _get_local_http().get("http://127.0.0.1:8730/health", timeout=0.5)
        if r.status_code == 200:
            d = r.json()
            active = int(d.get("active_slots", 0))
            mx = int(d.get("max_slots", 4))
            queued = int(d.get("queued_requests", 0))
            return (active >= mx or queued > 0), active, mx
        return True, 0, 0
    except Exception:
        # :8730 engine offline -> signal unavailable so hybrid routes immediately without 502 delay
        return True, 0, 0


async def _call_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    screenshot_jpeg: bytes | None,
    use_proxy: bool,
    label: str,
    extra_body: dict[str, Any] | None = None,
    pre_resized_jpeg: bytes | None = None,
    on_thought: Callable[[str], Awaitable[None]] | None = None,
    stream_enabled: bool = True,
) -> tuple[str, str]:
    vlm_jpeg = pre_resized_jpeg if pre_resized_jpeg is not None else _resize_for_vlm(screenshot_jpeg, max_width=896, quality=68)
    api_messages = []
    for i, msg in enumerate(messages):
        is_last_user = (i == len(messages) - 1) and msg["role"] == "user"
        if is_last_user and vlm_jpeg:
            b64 = base64.b64encode(vlm_jpeg).decode("ascii")
            api_messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": msg["content"]},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }
            )
        else:
            api_messages.append({"role": msg["role"], "content": msg["content"]})

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    want_stream = bool(stream_enabled and on_thought is not None)
    payload: dict[str, Any] = {
        "model": model,
        "messages": api_messages,
        "temperature": 0.15,
        "max_tokens": 900,
        "stream": want_stream,
    }
    if extra_body:
        payload.update(extra_body)

    client = _get_cloud_http() if use_proxy else _get_local_http()
    content = ""
    reasoning = ""

    if want_stream:
        async with client.stream("POST", f"{base_url}/chat/completions", headers=headers, json=payload) as r:
            if r.status_code >= 400:
                await r.aread()
                r.raise_for_status()
            ctype = (r.headers.get("content-type") or "").lower()
            if "text/event-stream" in ctype:
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                thought_sent = False
                async for line in r.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or choices[0].get("message") or {}
                    dc = delta.get("content")
                    if dc:
                        content_parts.append(str(dc))
                        if not thought_sent and on_thought is not None:
                            th = _extract_streaming_thought("".join(content_parts))
                            if th:
                                thought_sent = True
                                try:
                                    await on_thought(th)
                                except Exception:
                                    pass
                    dr = delta.get("reasoning_content")
                    if dr:
                        reasoning_parts.append(str(dr))
                content = "".join(content_parts).strip()
                reasoning = "".join(reasoning_parts).strip()
            else:
                await r.aread()
                data = r.json()
                msg_obj = data["choices"][0]["message"]
                content = (msg_obj.get("content") or "").strip()
                reasoning = (msg_obj.get("reasoning_content") or "").strip()
    else:
        r = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()
        msg_obj = data["choices"][0]["message"]
        content = (msg_obj.get("content") or "").strip()
        reasoning = (msg_obj.get("reasoning_content") or "").strip()

    # P0-1 Guard: if thinking budget overflowed leaving content empty + raw reasoning_content,
    # NEVER speak inner monologue as action="done"; retry ONCE with thinking disabled!
    if not content and reasoning:
        logger.warning("%s returned empty content (reasoning_content only); retrying once without thinking", label)
        retry_payload = dict(payload)
        retry_payload["stream"] = False
        retry_payload["enable_thinking"] = False
        retry_payload["chat_template_kwargs"] = {"enable_thinking": False}
        retry_payload.pop("max_thinking_tokens", None)
        r2 = await client.post(f"{base_url}/chat/completions", headers=headers, json=retry_payload)
        r2.raise_for_status()
        msg_obj2 = r2.json()["choices"][0]["message"]
        content = (msg_obj2.get("content") or "").strip()
    return content, label


async def _call_local_llm(
    messages: list[dict[str, Any]],
    screenshot_jpeg: bytes | None = None,
    pre_resized_jpeg: bytes | None = None,
    thinking_budget: int | None = None,
    on_thought: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[str, str]:
    is_kllmq = _is_kllmq_local_endpoint(config.local_llm_base_url)
    use_proxy = not _is_local_or_lan_url(config.local_llm_base_url)
    budget = 128 if thinking_budget is None else max(0, int(thinking_budget))
    think_on = bool(config.short_thinking_enabled) and is_kllmq and (budget > 0)
    extra: dict[str, Any] | None = None
    if is_kllmq:
        extra = {
            "enable_thinking": think_on,
            "chat_template_kwargs": {"enable_thinking": think_on},
        }
        if think_on:
            # Native hard thinking cap -> guarantees </think> closes cleanly within adaptive budget
            extra["max_thinking_tokens"] = budget

    label = (f"主大脑 {config.local_llm_model}") + (" (短思考)" if think_on else "")
    try:
        return await _call_openai_compat(
            base_url=config.local_llm_base_url,
            api_key=config.local_llm_api_key,
            model=config.local_llm_model,
            messages=messages,
            screenshot_jpeg=screenshot_jpeg,
            use_proxy=use_proxy,
            label=label,
            extra_body=extra,
            pre_resized_jpeg=pre_resized_jpeg,
            on_thought=on_thought,
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
        # If an external/custom OpenAI-compatible provider rejected extra thinking params (400/422), retry pure OpenAI JSON
        if isinstance(exc, httpx.HTTPStatusError) and status_code in (400, 422) and extra:
            logger.warning("Primary LLM rejected extra fields (%s); retrying with standard OpenAI payload", status_code)
            return await _call_openai_compat(
                base_url=config.local_llm_base_url,
                api_key=config.local_llm_api_key,
                model=config.local_llm_model,
                messages=messages,
                screenshot_jpeg=screenshot_jpeg,
                use_proxy=use_proxy,
                label=f"主大脑 {config.local_llm_model}",
                extra_body=None,
                pre_resized_jpeg=pre_resized_jpeg,
                on_thought=on_thought,
            )
        # Auto-discover renamed primary model ID on HTTP 404 (Ollama / LM Studio / vLLM / gateways)
        if isinstance(exc, httpx.HTTPStatusError) and status_code == 404:
            try:
                hdrs = {"Authorization": f"Bearer {config.local_llm_api_key}"} if config.local_llm_api_key else {}
                client = _get_cloud_http() if use_proxy else _get_local_http()
                rm = await client.get(f"{config.local_llm_base_url}/models", headers=hdrs, timeout=3.0)
                if rm.status_code == 200:
                    ids = [str(m.get("id") or "") for m in rm.json().get("data", [])]
                    picked = next(
                        (
                            mid
                            for mid in ids
                            if mid and not any(k in mid.lower() for k in ("ocr", "asr", "whisper", "tts", "mai-ui", "embedding"))
                        ),
                        ids[0] if ids else "",
                    )
                    if picked and picked != config.local_llm_model:
                        logger.warning("Primary model '%s' returned 404; auto-switched to '%s'", config.local_llm_model, picked)
                        config.local_llm_model = picked
                        return await _call_openai_compat(
                            base_url=config.local_llm_base_url,
                            api_key=config.local_llm_api_key,
                            model=picked,
                            messages=messages,
                            screenshot_jpeg=screenshot_jpeg,
                            use_proxy=use_proxy,
                            label=f"主大脑 {picked}" + (" (短思考)" if think_on else ""),
                            extra_body=extra,
                            pre_resized_jpeg=pre_resized_jpeg,
                            on_thought=on_thought,
                        )
            except Exception:
                pass
        if isinstance(exc, httpx.HTTPStatusError) and status_code not in (500, 502, 503, 504):
            raise
        logger.warning(
            "Primary LLM (%s) unavailable (%s); checking failover brains",
            config.local_llm_base_url,
            status_code or type(exc).__name__,
        )
        # Failover to configured secondary OpenAI-compatible cloud brain if available
        if config.openai_api_key:
            try:
                content, _ = await _call_openai_relay(
                    messages,
                    screenshot_jpeg=screenshot_jpeg,
                    pre_resized_jpeg=pre_resized_jpeg,
                    on_thought=on_thought,
                )
                return content, f"备用云端 {config.openai_model} (主大脑离线接管)"
            except Exception as cloud_exc:
                logger.warning("Secondary cloud failover also failed: %s", cloud_exc)
        raise


async def _call_openai_relay(
    messages: list[dict[str, Any]],
    screenshot_jpeg: bytes | None = None,
    pre_resized_jpeg: bytes | None = None,
    on_thought: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[str, str]:
    if not config.openai_api_key:
        raise RuntimeError("未配置 OpenAI / 中转站 API Key，请先在右上角「设置」中填入 Base URL 与 Key")
    return await _call_openai_compat(
        base_url=config.openai_base_url,
        api_key=config.openai_api_key,
        model=config.openai_model,
        messages=messages,
        screenshot_jpeg=screenshot_jpeg,
        use_proxy=True,
        label=f"OpenAI {config.openai_model}",
        pre_resized_jpeg=pre_resized_jpeg,
        on_thought=on_thought,
    )


async def _call_gemini(messages: list[dict[str, Any]], screenshot_jpeg: bytes | None = None) -> tuple[str, str]:
    if not config.gemini_api_key:
        raise RuntimeError("未配置 Gemini API Key，请先在设置中填入，或切回「主大脑 / 备用云端」")

    vlm_jpeg = _resize_for_vlm(screenshot_jpeg, max_width=1280, quality=78)
    system_text = ""
    contents = []
    for i, msg in enumerate(messages):
        if msg["role"] == "system":
            system_text = msg["content"]
            continue
        role = "user" if msg["role"] == "user" else "model"
        parts: list[dict[str, Any]] = [{"text": msg["content"]}]
        is_last = i == len(messages) - 1
        if is_last and role == "user" and vlm_jpeg:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(vlm_jpeg).decode("ascii"),
                    }
                }
            )
        contents.append({"role": role, "parts": parts})

    body: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": 0.15,
            "maxOutputTokens": 700,
            "responseMimeType": "application/json",
        },
    }
    if system_text:
        body["systemInstruction"] = {"parts": [{"text": system_text}]}

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.gemini_model}:generateContent"
    r = await _get_cloud_http().post(url, params={"key": config.gemini_api_key}, json=body)
    if r.status_code == 429:
        raise RuntimeError("Gemini API 触发限流 (429)，建议切回「主大脑」或「备用云端」档位")
    r.raise_for_status()
    data = r.json()
    parts_out = data["candidates"][0]["content"]["parts"]
    content = "".join(p.get("text", "") for p in parts_out)
    return content, f"云端 {config.gemini_model}"


async def _ocr_scan_items(
    jpeg_bytes: bytes,
    width: int,
    height: int,
    frame_seq: int | None = None,
) -> list[tuple[int, int, str]]:
    """Return list of (nx_0_1000, ny_0_1000, text) via UniversalOCRService (external sidecar -> built-in RapidOCR)."""
    if not jpeg_bytes:
        return []
    img_w = getattr(portal_desktop, "_enc_w", width) or width
    img_h = getattr(portal_desktop, "_enc_h", height) or height
    return await ocr_service.scan_items(jpeg_bytes, img_w, img_h, frame_seq=frame_seq)


def _rank_ocr_match(
    target_text: str,
    items: list[tuple[int, int, str]],
    min_score: float = 0.0,
) -> tuple[float, float, str] | None:
    """
    Scored OCR target matcher with same-line adjacent box merging:
      - Evaluates ALL candidates instead of returning the first substring match, so exact/short
        buttons ('设置') always beat long body sentences ('请在设置中开启该选项').
      - Merges horizontally adjacent same-line OCR boxes (e.g. '文件' + '传输助手') so split
        labels never miss.
    """
    if not items:
        return None
    q = re.sub(r"\s+", "", (target_text or "").strip().lower())
    if not q:
        return None

    # Build candidate pool: individual boxes + merged horizontally adjacent same-line pairs
    candidates: list[tuple[int, int, str, bool]] = [(nx, ny, txt, False) for nx, ny, txt in items if (txt or "").strip()]
    sorted_items = sorted(candidates, key=lambda it: (it[1] // 14, it[0]))
    for idx in range(len(sorted_items) - 1):
        nx1, ny1, t1, _ = sorted_items[idx]
        nx2, ny2, t2, _ = sorted_items[idx + 1]
        if abs(ny1 - ny2) <= 14 and 0 < (nx2 - nx1) <= 180:
            merged_txt = f"{t1.strip()} {t2.strip()}"
            candidates.append(((nx1 + nx2) // 2, (ny1 + ny2) // 2, merged_txt, True))

    q_chars = set(q)
    best: tuple[float, int, int, str] | None = None
    for nx, ny, txt, is_merged in candidates:
        t = re.sub(r"\s+", "", txt.lower())
        if not t:
            continue
        score = 0.0
        if q == t:
            score = 1.0
        elif q in t:
            # Exact/short button strictly outranks long sentence containing q
            score = 0.80 + 0.16 * (len(q) / float(len(t)))
        elif len(t) >= 2 and t in q:
            score = 0.62 + 0.14 * (len(t) / float(len(q)))
        else:
            seq = SequenceMatcher(None, q, t).ratio()
            overlap = sum(1 for ch in q_chars if ch in t) / max(1, len(q_chars))
            combined = 0.62 * seq + 0.38 * overlap
            if combined >= 0.72:
                score = combined * 0.78

        if score <= 0.0:
            continue
        # Slight tie-break bonus for original unmerged box
        if not is_merged:
            score += 0.008
        if best is None or score > best[0]:
            best = (score, nx, ny, txt)

    if best is not None and best[0] >= min_score:
        return best[1] / 1000.0, best[2] / 1000.0, best[3]
    return None


async def _ocr_find_text_norm(
    target_text: str,
    jpeg_bytes: bytes,
    width: int,
    height: int,
    frame_seq: int | None = None,
    min_score: float = 0.0,
) -> tuple[float, float, str] | None:
    items = await _ocr_scan_items(jpeg_bytes, width, height, frame_seq=frame_seq)
    return _rank_ocr_match(target_text, items, min_score=min_score)


@dataclass
class PendingConfirm:
    confirm_id: str
    summary: str
    detail: str
    event: asyncio.Event = field(default_factory=asyncio.Event)
    approved: bool = False


@dataclass
class PendingClarify:
    clarify_id: str
    question: str
    options: list[str]
    event: asyncio.Event = field(default_factory=asyncio.Event)
    answer: str = ""


def _pick_hybrid_brain(instruction: str, step_idx: int) -> str:
    """Smart Hybrid mode: use fast local Qwen4 for quick/simple tasks; auto-escalate complex multi-step tasks to OpenAI."""
    if not config.openai_api_key:
        return "local"
    if step_idx >= 2:
        return "openai"
    s = instruction.strip()
    complex_hints = (
        "然后", "接着", "之后", "并且", "对比", "总结", "分析", "帮我写",
        "发给", "回复", "查找", "搜索", "修改", "代码", "对话", "切换",
        "chatgpt", "gpt", "浏览器", "网页", "文档", "报告",
    )
    low = s.lower()
    if len(s) >= 22 or any(k in low for k in complex_hints):
        return "openai"
    return "local"


class AgentOrchestrator:
    def __init__(self) -> None:
        self._active_task: asyncio.Task | None = None
        self._cancel_flag = False
        self._barge_pause_event = asyncio.Event()
        self._barge_pause_event.set()  # set = running, cleared = frozen during voice barge-in
        self._prefer_zoom_in_next = False
        self._pending_confirm: PendingConfirm | None = None
        self._pending_clarify: PendingClarify | None = None
        self.current_task_id: str = ""
        self.history: list[dict[str, Any]] = []
        self.session_memory: list[dict[str, str]] = []
        self.last_screen_keywords: str = ""
        self._kw_cache_seq: int = -1
        self._kw_cache_ts: float = 0.0
        self._kw_lock = asyncio.Lock()
        self._prefetched_ctx: dict[str, Any] | None = None
        self._prefetch_task: asyncio.Task | None = None

    def clear_session(self) -> None:
        self.session_memory.clear()

    def start_visual_prefetch(self, force: bool = False) -> asyncio.Task | None:
        """
        Non-blocking background prefetch launcher (0ms on caller!):
          - In Hands-Free WS: called the instant user starts speaking (1-3s ahead of ASR!)
          - In PTT (/api/voice): called right before ASR without blocking 57ms built-in CPU SenseVoice
        """
        if self._prefetch_task is not None and not self._prefetch_task.done():
            return self._prefetch_task
        if not force and self._prefetched_ctx is not None:
            age = time.monotonic() - float(self._prefetched_ctx.get("ts", 0.0))
            if age <= 0.65:
                portal_stat = portal_desktop.status()
                _, fseq, _, _ = portal_desktop.get_latest_frame() if portal_stat.get("active") else (None, 0, 0, 0)
                if fseq == self._prefetched_ctx.get("fseq"):
                    return None
        try:
            self._prefetch_task = asyncio.create_task(self.prefetch_visual_context())
            return self._prefetch_task
        except RuntimeError:
            return None

    async def consume_visual_prefetch(
        self,
        need_vision: bool,
        max_age_sec: float = 3.2,
        wait_timeout_sec: float = 0.45,
    ) -> dict[str, Any] | None:
        """
        Consume prefetched visual/env snapshot:
          - Visual tasks: wait up to wait_timeout_sec if a background prefetch is already almost done (0ms when started on speech onset!).
          - Non-visual tasks (Smart Vision-Skip): NEVER block on in-flight OCR; only reuse if already completed!
        """
        task = self._prefetch_task
        if need_vision and task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_timeout_sec)
            except Exception:
                pass
        pf = self._prefetched_ctx
        if pf is None:
            return None
        age = time.monotonic() - float(pf.get("ts", 0.0))
        if age <= max_age_sec:
            self._prefetched_ctx = None
            return pf
        self._prefetched_ctx = None
        return None

    async def prefetch_visual_context(self) -> None:
        """
        Single-pass parallel prefetch of host environment + latest desktop frame + serialized AT-SPI snapshot + OCR.
        Uses ONE `atspi_ctl.snapshot_active_window` call (never two concurrent D-Bus walks).
        """
        try:
            portal_stat = portal_desktop.status()
            frame_info = portal_desktop.get_latest_frame() if portal_stat.get("active") else (None, 0, 0, 0)
            frame, fseq, w, h = frame_info

            async def _empty_list() -> list[Any]:
                return []

            async def _none_val() -> Any:
                return None

            cdp_stat, running_apps, atspi_snap, sat_info, ocr_items, vlm_resized, before_sig = (
                await asyncio.gather(
                    chrome_ctl.status(),
                    asyncio.to_thread(list_running_gui_apps),
                    asyncio.to_thread(atspi_ctl.snapshot_active_window, w or 1920, h or 1080, bool(frame)),
                    _is_local_llm_saturated(),
                    _ocr_scan_items(frame, w, h, frame_seq=fseq) if frame else _empty_list(),
                    asyncio.to_thread(_resize_for_vlm, frame, 896, 68) if frame else _none_val(),
                    asyncio.to_thread(_frame_signature, frame) if frame else _none_val(),
                )
            )
            active_win, atspi_ctrls = atspi_snap
            self._prefetched_ctx = {
                "ts": time.monotonic(),
                "cdp_stat": cdp_stat,
                "running_apps": running_apps,
                "active_win": active_win,
                "sat_info": sat_info,
                "fseq": fseq,
                "frame": frame,
                "w": w,
                "h": h,
                "atspi_ctrls": atspi_ctrls,
                "ocr_items": ocr_items,
                "vlm_resized": vlm_resized,
                "before_sig": before_sig,
            }
        except Exception:
            pass

    def is_running(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def pause_for_barge_in(self) -> None:
        """P0-4: Immediately freeze Slow Brain before its next desktop click/type while user speaks."""
        if self.is_running():
            self._barge_pause_event.clear()

    def resume_after_barge_in(self) -> None:
        """Unfreeze Slow Brain once Fast Brain confirms user speech was NOT an interrupt."""
        self._barge_pause_event.set()

    async def _wait_barge_resume(self, max_pause_sec: float = 4.0) -> None:
        """Bounded barge-in wait so dropped WS audio or discarded noise can NEVER deadlock a running task!"""
        if self._barge_pause_event.is_set():
            return
        try:
            await asyncio.wait_for(self._barge_pause_event.wait(), timeout=max_pause_sec)
        except asyncio.TimeoutError:
            logger.warning("Barge-in pause hit %.1fs safety timeout; auto-resuming task", max_pause_sec)
            self._barge_pause_event.set()

    async def refresh_screen_keywords_if_changed(self, force: bool = False) -> bool:
        """
        Background idle prewarmer for screen OCR hotwords (0ms at voice-turn time!).
        Plan A (AT-SPI Crash Fix): runs PURE CPU PP-OCRv6 Small ONLY while idle — ZERO idle D-Bus/AT-SPI calls!
        """
        if not force and self.is_running():
            return False
        if not portal_desktop.status().get("active"):
            return False
        frame, fseq, w, h = portal_desktop.get_latest_frame()
        if not frame:
            return False
        if not force and fseq > 0 and fseq == self._kw_cache_seq and self.last_screen_keywords:
            return False
        if self._kw_lock.locked():
            return False
        async with self._kw_lock:
            try:
                items = await _ocr_scan_items(frame, w, h, frame_seq=fseq)
                kw_terms: list[str] = []
                seen_kw: set[str] = set()
                for _, _, raw in (items or [])[:36]:
                    t = (raw or "").strip()[:20]
                    kl = t.lower()
                    if len(t) >= 2 and kl not in seen_kw:
                        seen_kw.add(kl)
                        kw_terms.append(t)

                if kw_terms:
                    self.last_screen_keywords = " ".join(kw_terms[:32])
                    self._kw_cache_seq = fseq
                    self._kw_cache_ts = time.monotonic()
                    return True
            except Exception:
                pass
        return False

    async def get_live_screen_keywords(self) -> str:
        """
        Return fresh screen OCR hotwords in 0ms from background prewarmed cache whenever valid;
        triggers an on-demand refresh only on cold start or stale cache (>15s).
        """
        now = time.monotonic()
        if self.last_screen_keywords:
            if portal_desktop.status().get("active"):
                _, fseq, _, _ = portal_desktop.get_latest_frame()
                if (fseq > 0 and fseq == self._kw_cache_seq) or (now - self._kw_cache_ts < 15.0):
                    return self.last_screen_keywords
            elif now - self._kw_cache_ts < 30.0:
                return self.last_screen_keywords
        await self.refresh_screen_keywords_if_changed(force=True)
        return self.last_screen_keywords

    def has_pending_clarify(self) -> bool:
        return self._pending_clarify is not None and not self._pending_clarify.event.is_set()

    def recent_context_summary(self, max_turns: int = 5) -> str:
        if not self.session_memory:
            return ""
        tail = self.session_memory[-(max_turns * 2) :]
        lines = []
        for m in tail:
            role = "用户" if m["role"] == "user" else "助手"
            lines.append(f"{role}: {m['content'][:160]}")
        return "\n".join(lines)

    def _record_memory(self, user_text: str, assistant_reply: str, actions_taken: list[str]) -> None:
        act_note = f"（已执行: {', '.join(actions_taken[:4])}）" if actions_taken else ""
        self.session_memory.append({"role": "user", "content": user_text[:320]})
        self.session_memory.append({"role": "assistant", "content": f"{assistant_reply[:380]}{act_note}"})
        # Chunked eviction (keep <=24, drop oldest 10 in one batch) preserves LLM KV-Cache prefix across turns!
        if len(self.session_memory) > 24:
            self.session_memory = self.session_memory[10:]

    def stop_current(self) -> dict[str, Any]:
        self._cancel_flag = True
        self._barge_pause_event.set()  # Unblock any paused step so CancelledError propagates immediately
        if self._pending_confirm is not None:
            self._pending_confirm.approved = False
            self._pending_confirm.event.set()
        if self._pending_clarify is not None:
            self._pending_clarify.answer = ""
            self._pending_clarify.event.set()
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()
        return {"stopped": True, "task_id": self.current_task_id}

    def resolve_confirm(self, confirm_id: str, approved: bool) -> bool:
        pc = self._pending_confirm
        if pc and pc.confirm_id == confirm_id:
            pc.approved = approved
            pc.event.set()
            return True
        return False

    def resolve_clarify(self, answer: str, clarify_id: str = "") -> bool:
        pc = self._pending_clarify
        if pc and (not clarify_id or pc.clarify_id == clarify_id):
            pc.answer = answer.strip()
            pc.event.set()
            return True
        return False

    async def run_instruction(
        self,
        instruction: str,
        brain_mode: str,
        emit: EventCallback,
        include_screen: bool = True,
    ) -> dict[str, Any]:
        self._cancel_flag = False
        self._barge_pause_event.set()
        self._prefer_zoom_in_next = False
        task_id = secrets.token_hex(4)
        self.current_task_id = task_id
        t_start = time.time()

        raw_emit = emit

        async def emit_dedup(evt: dict[str, Any]) -> None:
            if "evt_id" not in evt:
                evt = {**evt, "evt_id": secrets.token_hex(6)}
            await raw_emit(evt)

        emit = emit_dedup

        await emit(
            {
                "type": "task_start",
                "task_id": task_id,
                "instruction": instruction,
                "brain_mode": brain_mode,
                "ts": time.time(),
            }
        )

        # 0. 1ms Zero-LLM instant micro-commands (scroll, copy, paste, tab switch)
        fast = _try_instant_command(instruction)
        if fast is not None:
            act_name, fn = fast
            try:
                reply = await asyncio.to_thread(fn)
            except Exception as exc:
                reply = f"执行失败：{exc}"
            self._record_memory(instruction, reply, [act_name])
            elapsed_ms = int((time.time() - t_start) * 1000)
            record = {
                "task_id": task_id,
                "instruction": instruction,
                "brain": "极速直达",
                "reply": reply,
                "elapsed_ms": elapsed_ms,
                "ts": time.time(),
            }
            self.history.insert(0, record)
            await emit({"type": "task_done", **record})
            return record

        portal_stat = portal_desktop.status()
        want_ws_hint = _needs_workspace_hint(instruction)
        want_sys_brief = _needs_system_brief_prefetch(instruction)
        step1_need_vision = bool(include_screen) and _instruction_needs_initial_vision(instruction)

        async def _empty_str() -> str:
            return ""

        async def _none_dict() -> dict[str, Any] | None:
            return None

        async def _empty_list() -> list[Any]:
            return []

        async def _none_val() -> Any:
            return None

        # Non-blocking prefetch consumption:
        # - Visual tasks reuse early speech-onset / ASR-overlap prefetch in 0ms!
        # - Non-visual Smart Vision-Skip tasks NEVER block waiting on OCR!
        pf = await self.consume_visual_prefetch(need_vision=step1_need_vision)
        pf_fresh = pf is not None

        if pf_fresh and pf is not None:
            cdp_stat = pf["cdp_stat"]
            running_apps = pf["running_apps"]
            active_win = pf["active_win"]
            sat_info = pf["sat_info"]
            ws_hint, sys_brief_prefetched = await asyncio.gather(
                asyncio.to_thread(workspace_index.build_llm_workspace_hint, instruction, 16) if want_ws_hint else _empty_str(),
                asyncio.to_thread(get_system_brief) if want_sys_brief else _none_dict(),
            )
        else:
            # Unified single-pass preflight: ONE serialized AT-SPI snapshot + optional Step-1 OCR/VLM resize in ONE gather!
            pf_frame, pf_fseq, pf_w, pf_h = (
                portal_desktop.get_latest_frame() if (step1_need_vision and portal_stat.get("active")) else (None, 0, 0, 0)
            )
            (
                cdp_stat,
                running_apps,
                atspi_snap,
                ws_hint,
                sys_brief_prefetched,
                sat_info,
                pf_ocr_items,
                pf_vlm_resized,
                pf_before_sig,
            ) = await asyncio.gather(
                chrome_ctl.status(),
                asyncio.to_thread(list_running_gui_apps),
                asyncio.to_thread(atspi_ctl.snapshot_active_window, pf_w or 1920, pf_h or 1080, bool(step1_need_vision and pf_frame)),
                asyncio.to_thread(workspace_index.build_llm_workspace_hint, instruction, 16) if want_ws_hint else _empty_str(),
                asyncio.to_thread(get_system_brief) if want_sys_brief else _none_dict(),
                _is_local_llm_saturated(),
                _ocr_scan_items(pf_frame, pf_w, pf_h, frame_seq=pf_fseq) if (step1_need_vision and pf_frame) else _empty_list(),
                asyncio.to_thread(_resize_for_vlm, pf_frame, 896, 68) if (step1_need_vision and pf_frame) else _none_val(),
                asyncio.to_thread(_frame_signature, pf_frame) if (step1_need_vision and pf_frame) else _none_val(),
            )
            active_win, pf_atspi_ctrls = atspi_snap
            if step1_need_vision and pf_frame:
                pf = {
                    "ts": time.monotonic(),
                    "fseq": pf_fseq,
                    "frame": pf_frame,
                    "atspi_ctrls": pf_atspi_ctrls,
                    "ocr_items": pf_ocr_items,
                    "vlm_resized": pf_vlm_resized,
                    "before_sig": pf_before_sig,
                }
                pf_fresh = True
        focus_line = f"- 当前焦点窗口(AT-SPI): {active_win['summary']}\n" if active_win.get("summary") else ""
        playbook_hint = get_app_playbook_hint(active_win)
        playbook_line = f"- [当前应用捷径]: {playbook_hint}\n" if playbook_hint else ""
        ws_block = f"{ws_hint}\n" if ws_hint else ""
        sys_block = (
            f"- [实时系统状态]: {json.dumps(sys_brief_prefetched, ensure_ascii=False)}\n"
            if sys_brief_prefetched
            else ""
        )
        portal_desc = (
            f"已就绪 ({portal_stat['width']}x{portal_stat['height']})"
            if portal_stat["active"]
            else "未开启（如需看屏或点击屏幕，请直接调用 enable_desktop_control 弹出电脑系统授权窗口让用户点一下“共享”，不要编造手机开关或用 ask_user 空等）"
        )
        os_label = "Windows 10/11" if sys.platform == "win32" else "Linux GNOME Wayland"
        env_summary = (
            f"当前主机实时环境（{os_label}）：\n"
            f"- 桌面控屏: {portal_desc}\n"
            f"{focus_line}"
            f"{playbook_line}"
            f"- 默认工作区目录: {workspace_index.default_workspace_dir()}\n"
            f"- 当前已运行的桌面软件: {', '.join(running_apps) if running_apps else '无'}\n"
            f"- Chrome 调试接管(CDP): {'已连接，当前标签页=' + json.dumps(cdp_stat['tabs'][:8], ensure_ascii=False) if cdp_stat['connected'] else '未连接（如需操控网页可先 open_app chrome）'}\n"
            f"{sys_block}"
            f"{ws_block}"
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for mem in self.session_memory:
            messages.append({"role": mem["role"], "content": mem["content"]})
        messages.append({"role": "user", "content": f"{env_summary}\n用户指令：{instruction}"})

        final_reply = ""
        last_brain = brain_mode
        actions_taken: list[str] = []
        last_fingerprint: str = ""
        no_change_repeat = 0
        same_action_streak = 0
        blind_click_streak = 0
        last_step_no_change = False
        last_action: str = ""
        last_action_failed: bool = False
        prev_win_info: dict[str, Any] = dict(active_win or {})

        try:
            for step_idx in range(1, 11):
                await self._wait_barge_resume()
                if self._cancel_flag:
                    final_reply = "已停止当前任务。"
                    break

                # Smart Vision-Skip: skip screenshot + OCR on pure non-visual Step-1 & pure text-tool Step-2!
                if step_idx == 1:
                    step_need_vision = bool(include_screen) and _instruction_needs_initial_vision(instruction)
                else:
                    step_need_vision = bool(include_screen) and (
                        (last_action not in _NON_VISUAL_TOOLS) or last_action_failed
                    )

                jpeg_bytes = None
                vlm_resized = None
                before_sig = None
                ocr_hint = ""
                atspi_ctrls: list[dict[str, Any]] = []
                ocr_items: list[tuple[int, int, str]] = []
                dup_cands: list[tuple[int, int, int, str]] = []
                step_sat = sat_info if step_idx == 1 else None

                if step_need_vision and portal_desktop.status()["active"]:
                    frame, fseq, w, h = portal_desktop.get_latest_frame()
                    if frame:
                        jpeg_bytes = frame
                        # Reuse speech-onset / ASR-overlap prefetched AT-SPI + OCR + VLM resize in ~1ms
                        # if frame_seq matches OR (under 10fps) visual frame diff < 1.2!
                        pf_reuse = False
                        if step_idx == 1 and pf_fresh and pf is not None and pf.get("frame"):
                            pf_age = time.monotonic() - float(pf.get("ts", 0.0))
                            if fseq == pf.get("fseq") or pf_age <= 0.8:
                                pf_reuse = True
                            elif pf_age <= 3.2 and pf.get("before_sig"):
                                cur_sig = await asyncio.to_thread(_frame_signature, frame)
                                if _frame_diff_score(pf.get("before_sig"), cur_sig) < 1.2:
                                    pf_reuse = True
                        if pf_reuse and pf is not None:
                            atspi_ctrls = pf.get("atspi_ctrls") or []
                            ocr_items = pf.get("ocr_items") or []
                            vlm_resized = pf.get("vlm_resized")
                            before_sig = pf.get("before_sig")
                        elif step_sat is None:
                            atspi_ctrls, ocr_items, vlm_resized, before_sig, step_sat = await asyncio.gather(
                                asyncio.to_thread(atspi_ctl.scan_active_window, w or 1920, h or 1080),
                                _ocr_scan_items(frame, w, h, frame_seq=fseq),
                                asyncio.to_thread(_resize_for_vlm, frame, 896, 68),
                                asyncio.to_thread(_frame_signature, frame),
                                _is_local_llm_saturated(),
                            )
                        else:
                            atspi_ctrls, ocr_items, vlm_resized, before_sig = await asyncio.gather(
                                asyncio.to_thread(atspi_ctl.scan_active_window, w or 1920, h or 1080),
                                _ocr_scan_items(frame, w, h, frame_seq=fseq),
                                asyncio.to_thread(_resize_for_vlm, frame, 896, 68),
                                asyncio.to_thread(_frame_signature, frame),
                            )

                        # On-Demand Set-of-Mark (#1 #2 badges) ONLY for duplicate ambiguous buttons or retries!
                        dup_cands = _find_duplicate_ocr_candidates(
                            ocr_items,
                            instruction,
                            force_all=self._prefer_zoom_in_next,
                        )
                        if dup_cands and vlm_resized:
                            vlm_resized = await asyncio.to_thread(_annotate_som_badges, vlm_resized, dup_cands)

                        parts_hint: list[str] = []
                        if atspi_ctrls:
                            atspi_compact = atspi_ctl.format_compact(atspi_ctrls, limit=30)
                            parts_hint.append(f"[当前窗口原生控件(AT-SPI·精确坐标0~1000)]: {atspi_compact}")
                        if ocr_items:
                            compact = " | ".join(f"[{x},{y}]{t[:24]}" for x, y, t in ocr_items[:50])
                            self.last_screen_keywords = " ".join(t[:18] for _, _, t in ocr_items[:30])
                            self._kw_cache_seq = fseq
                            self._kw_cache_ts = time.monotonic()
                            parts_hint.append(f"[当前屏幕OCR精确坐标(0~1000)]: {compact}")
                        if dup_cands:
                            dup_str = " | ".join(f"#{bid}[{nx},{ny}]{txt[:14]}" for bid, nx, ny, txt in dup_cands)
                            parts_hint.append(f"[重名候选项编号(图中已标#序号，可直接用对应坐标点选)]: {dup_str}")
                        if parts_hint:
                            ocr_hint = "\n" + "\n".join(parts_hint)

                direct_hit = (
                    step_need_vision
                    and step_idx == 1
                    and _has_direct_target_hit(instruction, atspi_ctrls, ocr_items, has_duplicates=bool(dup_cands))
                )
                thinking_budget = _choose_thinking_budget(
                    instruction=instruction,
                    step_idx=step_idx,
                    need_vision=step_need_vision,
                    prefer_zoom_in_next=self._prefer_zoom_in_next,
                    last_action=last_action,
                    direct_target_hit=direct_hit,
                )

                if step_sat is None:
                    step_sat = await _is_local_llm_saturated()

                call_messages = list(messages)
                if ocr_hint and call_messages and call_messages[-1]["role"] == "user":
                    call_messages[-1] = {
                        "role": "user",
                        "content": str(call_messages[-1]["content"]) + ocr_hint,
                    }

                effective_mode = brain_mode
                if brain_mode == "hybrid":
                    effective_mode = _pick_hybrid_brain(instruction, step_idx)
                    if effective_mode == "local":
                        busy, _, _ = step_sat
                        if busy and config.openai_api_key:
                            logger.info("Local LLM slots saturated; hybrid auto-failing over to OpenAI")
                            effective_mode = "openai"

                streamed_thought_sent = False

                async def _on_stream_thought(th_txt: str) -> None:
                    nonlocal streamed_thought_sent
                    if not streamed_thought_sent and th_txt:
                        streamed_thought_sent = True
                        await emit(
                            {
                                "type": "step",
                                "task_id": task_id,
                                "step": step_idx,
                                "brain": effective_mode,
                                "action": "thinking",
                                "thought": th_txt,
                                "detail": th_txt,
                                "status": "thinking",
                            }
                        )

                if effective_mode == "openai":
                    raw_out, last_brain = await _call_openai_compat(
                        base_url=config.openai_base_url,
                        api_key=config.openai_api_key,
                        model=config.openai_model,
                        messages=call_messages,
                        screenshot_jpeg=jpeg_bytes,
                        use_proxy=True,
                        label=f"云端 {config.openai_model}",
                        pre_resized_jpeg=vlm_resized,
                        on_thought=_on_stream_thought,
                    )
                elif effective_mode == "gemini":
                    raw_out, last_brain = await _call_gemini(call_messages, screenshot_jpeg=vlm_resized or jpeg_bytes)
                else:
                    busy, active_s, max_s = step_sat
                    if busy:
                        hint_msg = (
                            "主大脑服务离线，自动切换备用大脑..."
                            if max_s == 0
                            else f"主大脑模型满载 ({active_s}/{max_s}路)，排队中..."
                        )
                        await emit({
                            "type": "step",
                            "task_id": task_id,
                            "step": step_idx,
                            "action": "wait",
                            "thought": hint_msg,
                            "detail": hint_msg,
                        })
                    raw_out, last_brain = await _call_local_llm(
                        call_messages,
                        screenshot_jpeg=jpeg_bytes,
                        pre_resized_jpeg=vlm_resized,
                        thinking_budget=thinking_budget,
                        on_thought=_on_stream_thought,
                    )

                plan = _extract_json(raw_out)
                action = str(plan.get("action", "done")).strip()
                thought = str(plan.get("thought") or plan.get("intent") or plan.get("reply") or "").strip()
                after_reply = str(plan.get("after_reply") or "").strip()

                if action == "done":
                    final_reply = str(plan.get("reply") or thought or "已完成。")
                    break

                if action == "ask_user":
                    question = str(plan.get("question") or plan.get("reply") or thought or "请补充一下具体要求？").strip()
                    raw_opts = plan.get("options") or []
                    opts = [str(o).strip() for o in raw_opts if str(o).strip()][:4] if isinstance(raw_opts, list) else []
                    user_ans = await self._request_clarify(task_id, question, opts, emit)
                    if not user_ans:
                        final_reply = question
                        break
                    messages.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
                    messages.append(
                        {
                            "role": "user",
                            "content": f"用户补充确认：{user_ans}\n请结合用户最新回答与当前屏幕继续执行目标。",
                        }
                    )
                    last_action = "ask_user"
                    last_action_failed = False
                    last_step_no_change = False
                    continue

                # Smart Loop Breaker:
                # - Repeated identical action WITH NO screen change -> trip at 2 (prevents futile clicks)
                # - Repeated identical action WITH active screen change (e.g. scrolling!) -> allow up to 5!
                fp = json.dumps(
                    {k: v for k, v in plan.items() if k not in ("thought", "intent", "after_reply")},
                    sort_keys=True,
                    ensure_ascii=False,
                )
                if fp == last_fingerprint:
                    if last_step_no_change:
                        no_change_repeat += 1
                    else:
                        no_change_repeat = 0
                    same_action_streak += 1
                    if no_change_repeat >= 2 or same_action_streak >= 5:
                        final_reply = f"连续重复操作已达安全上限，已暂停（最后一步：{thought or '桌面操作'}）。请说明更具体的目标或手动接管。"
                        break
                else:
                    last_fingerprint = fp
                    no_change_repeat = 0
                    same_action_streak = 0

                await emit(
                    {
                        "type": "step",
                        "task_id": task_id,
                        "step": step_idx,
                        "brain": last_brain,
                        "action": action,
                        "thought": thought,
                        "detail": thought,
                        "params": {k: v for k, v in plan.items() if k not in ("action", "thought", "intent", "after_reply")},
                        "status": "running",
                    }
                )

                # P0-4: Re-check voice barge-in freeze gate right BEFORE touching desktop mouse/keyboard!
                await self._wait_barge_resume()
                if self._cancel_flag:
                    final_reply = "已停止当前任务。"
                    break

                is_gui_action = action in (
                    "open_app",
                    "open_vscode",
                    "desktop_click",
                    "desktop_ocr_click",
                    "desktop_ui_click",
                    "desktop_gui_click",
                    "desktop_click_and_type",
                    "desktop_ocr_click_and_type",
                    "desktop_ui_click_and_type",
                    "desktop_gui_click_and_type",
                    "desktop_scroll_find",
                    "desktop_hover",
                    "desktop_drag",
                    "app_search",
                    "desktop_type",
                    "desktop_hotkey",
                    "desktop_scroll",
                )
                pre_action_frame = jpeg_bytes
                if is_gui_action and portal_desktop.status()["active"]:
                    if pre_action_frame is None:
                        pre_action_frame, _, _, _ = portal_desktop.get_latest_frame()
                    if before_sig is None and pre_action_frame:
                        before_sig = await asyncio.to_thread(_frame_signature, pre_action_frame)

                result_obj = await self._execute_action(task_id, plan, emit)
                click_xy = result_obj.pop("_click_xy", None) if isinstance(result_obj, dict) else None
                if action == "open_vscode" and isinstance(result_obj, dict) and result_obj.get("path"):
                    actions_taken.append(f"open_vscode({result_obj['path']})")
                else:
                    actions_taken.append(thought[:28] if thought else action)

                action_ok = isinstance(result_obj, dict) and not (
                    result_obj.get("error")
                    or result_obj.get("blocked")
                    or result_obj.get("cancelled")
                    or (result_obj.get("found") is False)
                    or (result_obj.get("ok") is False)
                    or (result_obj.get("sent") is False)
                )
                logger.info(
                    "[%s step=%d] action=%s ok=%s params=%s result=%s",
                    task_id,
                    step_idx,
                    action,
                    action_ok,
                    json.dumps({k: v for k, v in plan.items() if k not in ("action", "thought", "intent", "after_reply")}, ensure_ascii=False)[:180],
                    json.dumps(result_obj, ensure_ascii=False)[:220],
                )

                # Anti-blind-click guardrail: stop random coordinate clicking after 5 consecutive raw clicks!
                if action in ("desktop_click", "desktop_gui_click"):
                    blind_click_streak += 1
                    if blind_click_streak >= 5:
                        final_reply = f"已连续尝试定位点击 {blind_click_streak} 次仍未确认达成目标，已暂停避免误点（最后动作：{thought or action}）。"
                        break
                else:
                    blind_click_streak = 0

                # Adaptive frame-diff settle polling (whole-screen + localized 160x120 click patch + loading grace)
                whole_diff = 100.0
                local_diff = 0.0
                change_note = ""
                if is_gui_action and action_ok:
                    before_local_sig = (
                        await asyncio.to_thread(_local_patch_signature, pre_action_frame, click_xy[0], click_xy[1])
                        if (click_xy is not None and pre_action_frame is not None)
                        else None
                    )
                    if action in ("desktop_scroll_find", "app_search", "desktop_hover"):
                        whole_diff, local_diff = await _wait_for_gui_settle(
                            before_sig,
                            max_wait_sec=0.35,
                            min_wait_sec=0.08,
                            before_local_sig=before_local_sig,
                            click_norm_xy=click_xy,
                        )
                    elif action in ("open_app", "open_vscode"):
                        whole_diff, local_diff = await _wait_for_gui_settle(
                            before_sig,
                            max_wait_sec=1.20,
                            min_wait_sec=0.28,
                        )
                    else:
                        whole_diff, local_diff = await _wait_for_gui_settle(
                            before_sig,
                            max_wait_sec=0.55,
                            min_wait_sec=0.12,
                            before_local_sig=before_local_sig,
                            click_norm_xy=click_xy,
                        )

                    if before_sig is not None and portal_desktop.status()["active"]:
                        if whole_diff >= 1.5 or local_diff >= 3.5:
                            self._prefer_zoom_in_next = False
                            loc_tag = f", local={local_diff}" if local_diff >= 3.5 else ""
                            change_note = f"\n[画面变化验证]: ✅ 画面已变化 (diff={whole_diff}{loc_tag})，上一步已生效。"
                        else:
                            self._prefer_zoom_in_next = True
                            change_note = (
                                f"\n[画面变化验证]: ⚠️ 画面与点击局部区域均几乎无变化 (diff={whole_diff}, local={local_diff})！"
                                "上一步可能未点中目标或焦点不在正确窗口，请立刻换一种操作方式（换关键词、用 app_search / desktop_scroll_find / desktop_gui_click 局部放大精修或快捷键），禁止重复同一失败动作。"
                            )

                cur_win_info = await asyncio.to_thread(get_active_window_info)
                focus_changed, focus_note = detect_focus_shift_note(prev_win_info, cur_win_info, action)
                prev_win_info = dict(cur_win_info or {})

                # Fast 1-Step Completion (`after_reply`): skip redundant Step-2 VLM round when
                # single-step action succeeded AND visual (whole or local click patch) or focus change passed!
                # Guard: NEVER let playing-video frame diff falsely approve raw click/hotkey on precision seek requests!
                is_precision_seek_req = any(k in instruction for k in _PRECISION_SEEK_CUES)
                allow_after_reply = not (is_precision_seek_req and action in ("desktop_click", "desktop_gui_click", "desktop_hotkey"))
                visual_changed = (whole_diff >= 1.5) or (local_diff >= 3.5)
                visual_confirmed = (
                    (not is_gui_action)
                    or (before_sig is None)
                    or visual_changed
                    or focus_changed
                    or (action in ("open_app", "open_vscode") and action_ok and bool(result_obj.get("pid") or result_obj.get("started") or result_obj.get("path")))
                )
                if allow_after_reply and after_reply and action in _ONE_STEP_COMPLETABLE_ACTIONS and action_ok and visual_confirmed:
                    final_reply = after_reply
                    break

                last_action = action
                last_step_no_change = is_gui_action and not visual_confirmed
                last_action_failed = (not action_ok) or last_step_no_change

                blind_warn = (
                    "\n[⚠️ 防盲点提醒]: 你已连续多次直接点坐标仍未达成目标，请停止猜测坐标！若是视频快进/跳转请直接调用 `desktop_video_seek`，否则换快捷键/搜索或直接向用户说明当前状况。"
                    if blind_click_streak >= 3
                    else ""
                )
                messages.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
                next_hint = (
                    "请直接根据上方工具执行结果用1~2句精炼中文（60字内）返回 done 汇报；如需继续操作请给出下一步。"
                    if (action in _NON_VISUAL_TOOLS and action_ok)
                    else "请结合最新截图和 OCR 坐标判断目标是否已达成：达成则立刻返回 done（1~2句简洁汇报），未达成则执行下一步。"
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"动作 `{action}` 执行结果：{json.dumps(result_obj, ensure_ascii=False)[:2200]}"
                            f"{change_note}{focus_note}{blind_warn}\n"
                            f"{next_hint}"
                        ),
                    }
                )
        except asyncio.CancelledError:
            final_reply = "已停止任务。"
        except Exception as exc:
            logger.exception("Task execution error")
            final_reply = f"执行遇到问题：{exc}"

        if not final_reply:
            last_act_s = actions_taken[-1] if actions_taken else "操作"
            final_reply = f"已尝试 {len(actions_taken)} 步仍未确认完成（最后动作：{last_act_s}），已暂停避免继续误点。"

        self._record_memory(instruction, final_reply, actions_taken)
        elapsed_ms = int((time.time() - t_start) * 1000)
        record = {
            "task_id": task_id,
            "instruction": instruction,
            "brain": last_brain,
            "reply": final_reply,
            "elapsed_ms": elapsed_ms,
            "ts": time.time(),
        }
        self.history.insert(0, record)
        self.history = self.history[:30]

        await emit({"type": "task_done", **record})
        return record

    async def _request_confirm(self, task_id: str, summary: str, detail: str, emit: EventCallback) -> bool:
        cid = secrets.token_hex(4)
        pc = PendingConfirm(confirm_id=cid, summary=summary, detail=detail)
        self._pending_confirm = pc
        await emit(
            {
                "type": "confirm_required",
                "task_id": task_id,
                "confirm_id": cid,
                "summary": summary,
                "detail": detail,
            }
        )
        try:
            await asyncio.wait_for(pc.event.wait(), timeout=60.0)
            return pc.approved
        except asyncio.TimeoutError:
            return False
        finally:
            self._pending_confirm = None

    async def _request_clarify(
        self, task_id: str, question: str, options: list[str], emit: EventCallback
    ) -> str:
        cid = secrets.token_hex(4)
        pc = PendingClarify(clarify_id=cid, question=question, options=options)
        self._pending_clarify = pc
        await emit(
            {
                "type": "ask_user",
                "task_id": task_id,
                "clarify_id": cid,
                "question": question,
                "options": options,
            }
        )
        try:
            await asyncio.wait_for(pc.event.wait(), timeout=35.0)
            return pc.answer
        except asyncio.TimeoutError:
            return ""
        finally:
            self._pending_clarify = None

    async def _confirm_if_external_send(
        self,
        task_id: str,
        text_to_send: str,
        emit: EventCallback,
        context_hint: str = "",
    ) -> bool:
        """
        P1-3: Guard irreversible external message sends (WeChat/Slack/Telegram/Mail press_enter=True)
        with a 1-tap confirmation card so slight voice mis-transcriptions never fire off wrong messages.
        """
        win = await asyncio.to_thread(get_active_window_info)
        app_name = win.get("app", "")
        win_title = win.get("title", "")
        if not (is_external_messaging_window(app_name, win_title) or is_external_messaging_window(context_hint)):
            return True
        summary = f"确认发送消息 ({app_name or context_hint or '聊天窗口'})"
        detail = f"窗口：{win.get('summary') or context_hint}\n将发送内容：{text_to_send[:160]}"
        return await self._request_confirm(task_id, summary, detail, emit)

    async def _execute_action(self, task_id: str, plan: dict[str, Any], emit: EventCallback) -> dict[str, Any]:
        action = str(plan.get("action", "")).strip()
        try:
            if action == "system_brief":
                return await asyncio.to_thread(get_system_brief)

            if action == "open_vscode":
                return open_vscode(str(plan.get("path") or ""))

            if action == "open_app":
                return open_app(str(plan.get("app") or ""), str(plan.get("arg") or ""))

            if action == "enable_desktop_control":
                cur_st = portal_desktop.status()
                if cur_st.get("active"):
                    return {"active": True, "message": "桌面控屏已处于开启状态，可以直接看屏并操作。"}
                if cur_st.get("state") == "authorizing":
                    return {
                        "active": False,
                        "authorizing": True,
                        "message": "电脑桌面已弹出「共享屏幕/远程控制」系统授权窗口，请直接在屏幕上点一下「共享/允许」，点完后再让我操作。",
                    }
                # Trigger GNOME Wayland interactive RemoteDesktop + ScreenCast authorization dialog in background!
                asyncio.create_task(asyncio.to_thread(portal_desktop.start, True, True))
                await asyncio.sleep(0.35)
                new_st = portal_desktop.status()
                if new_st.get("active"):
                    return {"active": True, "message": "桌面控屏已开启成功！"}
                return {
                    "active": False,
                    "authorizing": True,
                    "message": "已在电脑桌面弹出「共享屏幕/远程控制」系统授权弹窗，请直接在屏幕上点一下「共享/允许」，授权完成后再告诉我即可开始控屏。",
                }

            if action == "run_shell":
                cmd = str(plan.get("command") or "").strip()
                if is_x11_window_tool(cmd):
                    return {
                        "blocked": True,
                        "message": "本机是 GNOME Wayland，禁止使用 xdotool/wmctrl/xprop 等 X11 窗口命令；请改用 open_app、desktop_ocr_click、desktop_click、desktop_hotkey 或 browser_* 工具。",
                    }
                risky, reason = is_high_risk_command(cmd)
                if risky:
                    ok = await self._request_confirm(task_id, "高危命令需要手机确认", f"{cmd}\n({reason})", emit)
                    if not ok:
                        return {"cancelled": True, "message": "用户拒绝或超时未确认该高危命令"}
                return await run_shell_command(cmd, cwd=str(plan.get("cwd") or ""))

            if action == "browser_tabs":
                return {"tabs": await chrome_ctl.list_tabs()}

            if action == "browser_open":
                return await chrome_ctl.open_url(str(plan.get("url") or ""), bool(plan.get("new_tab", True)))

            if action == "browser_switch_tab":
                return await chrome_ctl.switch_tab(str(plan.get("query") or ""))

            if action == "browser_snapshot":
                return await chrome_ctl.page_snapshot(str(plan.get("tab_query") or ""))

            if action == "browser_click_text":
                return await chrome_ctl.click_text(str(plan.get("text") or ""), str(plan.get("tab_query") or ""))

            if action == "browser_send_text":
                txt = str(plan.get("text") or "")
                tab_q = str(plan.get("tab_query") or "")
                press_ent = bool(plan.get("press_enter", True))
                if press_ent and txt:
                    ok = await self._confirm_if_external_send(task_id, txt, emit, context_hint=tab_q)
                    if not ok:
                        return {"cancelled": True, "message": "用户取消发送该消息"}
                return await chrome_ctl.fill_and_send(txt, tab_q, press_ent)

            if action in ("desktop_ocr_click", "desktop_ui_click"):
                target = str(plan.get("text") or plan.get("target") or "")
                jpeg, fseq, w, h = portal_desktop.get_latest_frame()
                # Tier 2 Fast-Path: Linux AT-SPI native widget tree (8–35ms, zero OCR overhead!)
                atspi_hit = await asyncio.to_thread(atspi_ctl.find_control, target, w or 1920, h or 1080)
                if atspi_hit:
                    nx, ny = atspi_hit["nx"] / 1000.0, atspi_hit["ny"] / 1000.0
                    matched = atspi_hit["name"]
                    source = "atspi"
                else:
                    # Tier 3 Universal Fallback: Built-in PP-OCRv6 Small (scored + merged boxes)
                    hit = await _ocr_find_text_norm(target, jpeg, w, h, frame_seq=fseq)
                    if hit:
                        nx, ny, matched = hit
                        source = "ocr"
                    elif jpeg and gui_grounder.is_available():
                        # Inline Tier-4 Escalation: call MAI-UI-8B in-step instead of wasting a whole VLM round!
                        roi_norm = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, w or 1920, h or 1080)
                        loc = await gui_grounder.locate(
                            jpeg,
                            target,
                            zoom_in=self._prefer_zoom_in_next,
                            roi_norm=roi_norm,
                        )
                        nx, ny = float(loc["nx"]), float(loc["ny"])
                        matched = f"GUI:{target[:16]}"
                        source = f"mai_ui({loc['stage']})"
                    else:
                        return {"found": False, "message": f"AT-SPI 与 OCR 均未在当前屏幕找到文字「{target}」，请尝试相近文字或改用 desktop_gui_click / desktop_click。"}
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": matched})
                await asyncio.sleep(0.06)
                px, py = portal_desktop.click_norm(nx, ny)
                return {"found": True, "source": source, "matched": matched, "px": round(px, 1), "py": round(py, 1), "_click_xy": (nx, ny)}

            if action in ("desktop_ocr_click_and_type", "desktop_ui_click_and_type"):
                target = str(plan.get("target_text") or plan.get("target") or "")
                txt = str(plan.get("text") or "")
                jpeg, fseq, w, h = portal_desktop.get_latest_frame()
                atspi_hit = await asyncio.to_thread(atspi_ctl.find_control, target, w or 1920, h or 1080)
                if atspi_hit:
                    nx, ny = atspi_hit["nx"] / 1000.0, atspi_hit["ny"] / 1000.0
                    matched = atspi_hit["name"]
                    source = "atspi"
                else:
                    hit = await _ocr_find_text_norm(target, jpeg, w, h, frame_seq=fseq)
                    if hit:
                        nx, ny, matched = hit
                        source = "ocr"
                    elif jpeg and gui_grounder.is_available():
                        roi_norm = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, w or 1920, h or 1080)
                        loc = await gui_grounder.locate(
                            jpeg,
                            target,
                            zoom_in=self._prefer_zoom_in_next,
                            roi_norm=roi_norm,
                        )
                        nx, ny = float(loc["nx"]), float(loc["ny"])
                        matched = f"GUI:{target[:16]}"
                        source = f"mai_ui({loc['stage']})"
                    else:
                        return {"found": False, "message": f"AT-SPI 与 OCR 均未找到「{target}」，请改用 desktop_gui_click_and_type 或 desktop_click_and_type。"}
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": matched})
                portal_desktop.click_norm(nx, ny)
                await asyncio.sleep(0.15)
                if plan.get("clear_first"):
                    portal_desktop.press_combo(["Control_L", "a"])
                    await asyncio.sleep(0.06)
                portal_desktop.type_text(txt)
                if plan.get("press_enter"):
                    ok = await self._confirm_if_external_send(task_id, txt, emit, context_hint=target)
                    if not ok:
                        return {"found": True, "source": source, "matched": matched, "typed": txt[:100], "sent": False, "message": "已填入输入框，用户取消按回车发送"}
                    await asyncio.sleep(0.08)
                    portal_desktop.tap_key("Return")
                return {"found": True, "source": source, "matched": matched, "typed": txt[:100], "_click_xy": (nx, ny)}

            if action == "desktop_gui_click":
                target = str(plan.get("target") or plan.get("label") or "").strip()
                if not target:
                    return {"found": False, "message": "缺少目标图标描述 target"}
                jpeg, _, w, h = portal_desktop.get_latest_frame()
                if not jpeg:
                    return {"found": False, "message": "未获取到桌面画面"}
                if not gui_grounder.is_available():
                    return {"found": False, "message": "未配置图标定位模型，请改用 desktop_click 视觉坐标"}
                use_zoom = bool(plan.get("zoom_in", False)) or self._prefer_zoom_in_next
                roi_norm = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, w or 1920, h or 1080)
                loc = await gui_grounder.locate(jpeg, target, zoom_in=use_zoom, roi_norm=roi_norm)
                nx, ny = float(loc["nx"]), float(loc["ny"])
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": f"GUI: {target[:16]}"})
                await asyncio.sleep(0.06)
                px, py = portal_desktop.click_norm(
                    nx,
                    ny,
                    button=str(plan.get("button") or "left"),
                    double=bool(plan.get("double", False)),
                    clicks=int(plan["clicks"]) if plan.get("clicks") is not None else None,
                )
                return {
                    "found": True,
                    "target": target,
                    "px": round(px, 1),
                    "py": round(py, 1),
                    "stage": loc["stage"],
                    "latency_ms": loc["latency_ms"],
                    "_click_xy": (nx, ny),
                }

            if action == "desktop_gui_click_and_type":
                target = str(plan.get("target") or plan.get("label") or "").strip()
                txt = str(plan.get("text") or "")
                jpeg, _, w, h = portal_desktop.get_latest_frame()
                if not jpeg or not target:
                    return {"found": False, "message": "缺少桌面画面或目标描述"}
                if not gui_grounder.is_available():
                    return {"found": False, "message": "未配置图标定位模型，请改用 desktop_click_and_type 视觉坐标"}
                use_zoom = bool(plan.get("zoom_in", False)) or self._prefer_zoom_in_next
                roi_norm = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, w or 1920, h or 1080)
                loc = await gui_grounder.locate(jpeg, target, zoom_in=use_zoom, roi_norm=roi_norm)
                nx, ny = float(loc["nx"]), float(loc["ny"])
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": f"GUI: {target[:16]}"})
                px, py = portal_desktop.click_norm(nx, ny)
                await asyncio.sleep(0.15)
                if plan.get("clear_first"):
                    portal_desktop.press_combo(["Control_L", "a"])
                    await asyncio.sleep(0.06)
                portal_desktop.type_text(txt)
                if plan.get("press_enter"):
                    ok = await self._confirm_if_external_send(task_id, txt, emit, context_hint=target)
                    if not ok:
                        return {"found": True, "target": target, "typed": txt[:100], "sent": False, "message": "已填入输入框，用户取消按回车发送"}
                    await asyncio.sleep(0.08)
                    portal_desktop.tap_key("Return")
                return {
                    "found": True,
                    "target": target,
                    "px": round(px, 1),
                    "py": round(py, 1),
                    "typed": txt[:100],
                    "stage": loc["stage"],
                    "latency_ms": loc["latency_ms"],
                }

            if action == "desktop_click":
                x = float(plan.get("x", 500))
                y = float(plan.get("y", 500))
                nx = x / 1000.0 if x > 1.0 else x
                ny = y / 1000.0 if y > 1.0 else y
                label = str(plan.get("label") or "点击目标")
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": label})
                await asyncio.sleep(0.06)
                px, py = portal_desktop.click_norm(
                    nx,
                    ny,
                    button=str(plan.get("button") or "left"),
                    double=bool(plan.get("double", False)),
                    clicks=int(plan["clicks"]) if plan.get("clicks") is not None else None,
                )
                return {"clicked": True, "px": round(px, 1), "py": round(py, 1), "_click_xy": (nx, ny)}

            if action == "desktop_click_and_type":
                x = float(plan.get("x", 500))
                y = float(plan.get("y", 500))
                nx = x / 1000.0 if x > 1.0 else x
                ny = y / 1000.0 if y > 1.0 else y
                txt = str(plan.get("text") or "")
                label = str(plan.get("label") or "输入框")
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": label})
                px, py = portal_desktop.click_norm(nx, ny)
                await asyncio.sleep(0.15)
                if plan.get("clear_first"):
                    portal_desktop.press_combo(["Control_L", "a"])
                    await asyncio.sleep(0.06)
                portal_desktop.type_text(txt)
                if plan.get("press_enter"):
                    ok = await self._confirm_if_external_send(task_id, txt, emit, context_hint=label)
                    if not ok:
                        return {"clicked": True, "typed": txt[:100], "sent": False, "message": "已填入输入框，用户取消按回车发送"}
                    await asyncio.sleep(0.08)
                    portal_desktop.tap_key("Return")
                return {"clicked": True, "px": round(px, 1), "py": round(py, 1), "typed": txt[:100], "_click_xy": (nx, ny)}

            if action == "desktop_hover":
                target = str(plan.get("text") or plan.get("target") or "").strip()
                jpeg, fseq, w, h = portal_desktop.get_latest_frame()
                matched = target or "悬停目标"
                if target:
                    atspi_hit = await asyncio.to_thread(atspi_ctl.find_control, target, w or 1920, h or 1080)
                    if atspi_hit:
                        nx, ny = atspi_hit["nx"] / 1000.0, atspi_hit["ny"] / 1000.0
                        matched = atspi_hit["name"]
                    else:
                        hit = await _ocr_find_text_norm(target, jpeg, w, h, frame_seq=fseq) if jpeg else None
                        if hit:
                            nx, ny, matched = hit
                        elif jpeg and gui_grounder.is_available():
                            roi_norm = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, w or 1920, h or 1080)
                            loc = await gui_grounder.locate(jpeg, target, zoom_in=False, roi_norm=roi_norm)
                            nx, ny = float(loc["nx"]), float(loc["ny"])
                        else:
                            return {"found": False, "message": f"未找到悬停目标「{target}」"}
                else:
                    x = float(plan.get("x", 500))
                    y = float(plan.get("y", 500))
                    nx = x / 1000.0 if x > 1.0 else x
                    ny = y / 1000.0 if y > 1.0 else y
                await emit({"type": "hud_click", "nx": nx, "ny": ny, "label": f"悬停: {matched[:14]}"})
                px, py = portal_desktop.hover_norm(nx, ny)
                await asyncio.sleep(0.25)
                return {"hovered": True, "label": matched, "px": round(px, 1), "py": round(py, 1), "_click_xy": (nx, ny)}

            if action == "desktop_drag":
                x1 = float(plan.get("x1", 500))
                y1 = float(plan.get("y1", 500))
                x2 = float(plan.get("x2", 500))
                y2 = float(plan.get("y2", 500))
                nx1 = x1 / 1000.0 if x1 > 1.0 else x1
                ny1 = y1 / 1000.0 if y1 > 1.0 else y1
                nx2 = x2 / 1000.0 if x2 > 1.0 else x2
                ny2 = y2 / 1000.0 if y2 > 1.0 else y2
                dur = max(0.12, min(1.5, float(plan.get("duration", 0.28))))
                (sx, sy), (ex, ey) = await asyncio.to_thread(
                    portal_desktop.drag_norm, nx1, ny1, nx2, ny2, str(plan.get("button") or "left"), dur
                )
                return {"dragged": True, "from": [round(sx, 1), round(sy, 1)], "to": [round(ex, 1), round(ey, 1)]}

            if action == "app_search":
                query = str(plan.get("query") or plan.get("text") or "").strip()
                if not query:
                    return {"ok": False, "message": "缺少搜索关键词 query"}
                mode = str(plan.get("mode") or "find").strip().lower()
                combo = ["Control_L", "p"] if mode == "file" else ["Control_L", "f"]
                pre_frame, _, _, _ = portal_desktop.get_latest_frame()
                pre_sig = await asyncio.to_thread(_frame_signature, pre_frame) if pre_frame else None
                pre_win = await asyncio.to_thread(get_active_window_info)
                portal_desktop.press_combo(combo)
                await asyncio.sleep(0.22)
                post_frame, _, _, _ = portal_desktop.get_latest_frame()
                post_sig = await asyncio.to_thread(_frame_signature, post_frame) if post_frame else None
                post_win = await asyncio.to_thread(get_active_window_info)
                open_diff = _frame_diff_score(pre_sig, post_sig) if (pre_sig and post_sig) else 100.0
                focus_moved = bool(post_win.get("summary")) and (post_win.get("summary") != pre_win.get("summary"))
                # Safety guard: NEVER blindly type into user's code/chat if shortcut failed to open a search bar!
                if portal_desktop.status().get("active") and pre_sig is not None and open_diff < 0.45 and not focus_moved:
                    return {
                        "ok": False,
                        "opened": False,
                        "diff": open_diff,
                        "message": f"快捷键 {'+'.join(combo)} 未唤出搜索框（画面无变化），已取消输入防止误打，请改用点击搜索框或 desktop_scroll_find。",
                    }
                portal_desktop.press_combo(["Control_L", "a"])
                await asyncio.sleep(0.05)
                portal_desktop.type_text(query)
                if plan.get("press_enter", True):
                    await asyncio.sleep(0.08)
                    portal_desktop.tap_key("Return")
                return {"ok": True, "mode": mode, "query": query, "diff": open_diff}

            if action == "desktop_scroll_find":
                target = str(plan.get("text") or plan.get("target") or "").strip()
                if not target:
                    return {"found": False, "message": "缺少查找目标文字 text"}
                direction = str(plan.get("direction") or "down").strip().lower()
                max_scrolls = max(1, min(6, int(plan.get("max_scrolls", 5))))
                do_click = bool(plan.get("click", True))
                step_dy = -5 if direction == "up" else 5
                # Determine target scroll pane coordinates (explicit x/y -> active window center -> screen center)
                if plan.get("x") is not None and plan.get("y") is not None:
                    rx, ry = float(plan["x"]), float(plan["y"])
                    sx_norm = rx / 1000.0 if rx > 1.0 else rx
                    sy_norm = ry / 1000.0 if ry > 1.0 else ry
                else:
                    _, _, sw, sh = portal_desktop.get_latest_frame()
                    wrect = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, sw or 1920, sh or 1080)
                    if wrect:
                        sx_norm = (wrect[0] + wrect[2]) / 2.0
                        sy_norm = (wrect[1] + wrect[3]) / 2.0
                    else:
                        sx_norm, sy_norm = 0.5, 0.5

                async def _find_on_current_frame() -> tuple[float, float, str, str] | None:
                    f, seq, fw, fh = portal_desktop.get_latest_frame()
                    at_hit = await asyncio.to_thread(atspi_ctl.find_control, target, fw or 1920, fh or 1080, 0.84)
                    if at_hit:
                        return at_hit["nx"] / 1000.0, at_hit["ny"] / 1000.0, at_hit["name"], "atspi"
                    if f:
                        o_hit = await _ocr_find_text_norm(target, f, fw, fh, frame_seq=seq, min_score=0.85)
                        if o_hit:
                            return o_hit[0], o_hit[1], o_hit[2], "ocr"
                    return None

                # Check current viewport first (0 scrolls!)
                hit0 = await _find_on_current_frame()
                if hit0 is not None:
                    hx, hy, matched, src = hit0
                    if do_click:
                        await emit({"type": "hud_click", "nx": hx, "ny": hy, "label": matched})
                        await asyncio.sleep(0.06)
                        px, py = portal_desktop.click_norm(hx, hy)
                        return {"found": True, "scrolls_used": 0, "source": src, "matched": matched, "clicked": True, "px": round(px, 1), "py": round(py, 1), "_click_xy": (hx, hy)}
                    return {"found": True, "scrolls_used": 0, "source": src, "matched": matched, "clicked": False}

                stuck_count = 0
                for s_idx in range(1, max_scrolls + 1):
                    await self._wait_barge_resume()
                    if self._cancel_flag:
                        return {"found": False, "cancelled": True, "scrolls_used": s_idx - 1}
                    pre_f, _, _, _ = portal_desktop.get_latest_frame()
                    pre_s = await asyncio.to_thread(_frame_signature, pre_f) if pre_f else None
                    portal_desktop.scroll_at_norm(sx_norm, sy_norm, dy=step_dy)
                    await asyncio.sleep(0.18)
                    post_f, _, _, _ = portal_desktop.get_latest_frame()
                    post_s = await asyncio.to_thread(_frame_signature, post_f) if post_f else None
                    d_sc = _frame_diff_score(pre_s, post_s) if (pre_s and post_s) else 100.0

                    hit_i = await _find_on_current_frame()
                    if hit_i is not None:
                        hx, hy, matched, src = hit_i
                        if do_click:
                            await emit({"type": "hud_click", "nx": hx, "ny": hy, "label": matched})
                            await asyncio.sleep(0.06)
                            px, py = portal_desktop.click_norm(hx, hy)
                            return {"found": True, "scrolls_used": s_idx, "source": src, "matched": matched, "clicked": True, "px": round(px, 1), "py": round(py, 1), "_click_xy": (hx, hy)}
                        return {"found": True, "scrolls_used": s_idx, "source": src, "matched": matched, "clicked": False}

                    if d_sc < 1.0:
                        stuck_count += 1
                        if stuck_count >= 2:
                            return {
                                "found": False,
                                "reached_edge": True,
                                "scrolls_used": s_idx,
                                "message": f"已向{'上' if direction == 'up' else '下'}滚到底部/顶部（{s_idx}次），仍未找到「{target}」。",
                            }
                    else:
                        stuck_count = 0

                return {
                    "found": False,
                    "reached_edge": False,
                    "scrolls_used": max_scrolls,
                    "message": f"已向{'上' if direction == 'up' else '下'}滚动 {max_scrolls} 屏未找到「{target}」，可尝试反向滚动、换关键词或用 app_search。",
                }

            if action == "clipboard_read":
                clip_txt = await asyncio.to_thread(portal_desktop.get_clipboard)
                return {"ok": True, "text": (clip_txt or "")[:2000], "length": len(clip_txt or "")}

            if action == "clipboard_write":
                txt = str(plan.get("text") or "")
                ok = await asyncio.to_thread(portal_desktop.set_clipboard, txt)
                return {"ok": bool(ok), "length": len(txt)}

            if action == "desktop_type":
                txt = str(plan.get("text") or "")
                portal_desktop.type_text(txt)
                if plan.get("press_enter"):
                    ok = await self._confirm_if_external_send(task_id, txt, emit)
                    if not ok:
                        return {"typed": txt[:100], "sent": False, "message": "已输入文字，用户取消按回车发送"}
                    portal_desktop.tap_key("Return")
                return {"typed": txt[:100]}

            if action == "desktop_hotkey":
                keys = plan.get("keys") or []
                repeat = max(1, min(30, int(plan.get("repeat", 1) or 1)))
                if isinstance(keys, list) and keys:
                    str_keys = [str(k) for k in keys]
                    for r_idx in range(repeat):
                        if self._cancel_flag:
                            return {"hotkey": str_keys, "repeat_done": r_idx, "cancelled": True}
                        portal_desktop.press_combo(str_keys)
                        if r_idx + 1 < repeat:
                            await asyncio.sleep(0.045)
                return {"hotkey": keys, "repeat": repeat}

            if action == "desktop_video_seek":
                raw_target = plan.get("target_seconds")
                raw_delta = plan.get("delta_seconds")
                target_sec = float(raw_target) if (raw_target is not None and str(raw_target) != "" and float(raw_target) > 0) else None
                delta_sec = float(raw_delta) if (raw_delta is not None and str(raw_delta) != "" and abs(float(raw_delta)) > 0) else None
                if target_sec is None and delta_sec is None:
                    return {"ok": False, "verified": False, "message": "缺少跳转目标时间 target_seconds 或相对偏移 delta_seconds"}

                # Tier 1: Exact 15ms Chrome CDP HTML5 <video> seek when Chrome CDP (:9222) is connected!
                cdp_st = await chrome_ctl.status()
                if cdp_st.get("connected"):
                    try:
                        cdp_res = await chrome_ctl.video_seek(
                            target_seconds=target_sec,
                            delta_seconds=delta_sec,
                            tab_query=str(plan.get("tab_query") or ""),
                        )
                        if isinstance(cdp_res, dict) and cdp_res.get("ok"):
                            return {
                                "ok": True,
                                "verified": True,
                                "source": "cdp",
                                "before": _fmt_mmss(cdp_res.get("before_sec")),
                                "after": _fmt_mmss(cdp_res.get("after_sec")),
                                "duration": _fmt_mmss(cdp_res.get("duration_sec")),
                                "title": cdp_res.get("title", ""),
                            }
                    except Exception as exc:
                        logger.debug("CDP video_seek skipped, falling back to calibrated desktop seek: %s", exc)

                # Tier 2: Universal non-CDP calibrated player seek (works on Bilibili, YouTube, VLC, mpv with ZERO blind clicking!)
                if not portal_desktop.status().get("active"):
                    return {"ok": False, "verified": False, "message": "桌面控屏未开启，无法读取播放器进度"}

                rx = plan.get("x")
                ry = plan.get("y")
                px = (float(rx) / 1000.0 if float(rx) > 1.0 else float(rx)) if rx is not None else 0.38
                py = (float(ry) / 1000.0 if float(ry) > 1.0 else float(ry)) if ry is not None else 0.45

                async def _wake_and_read_timecode(hx: float, hy: float) -> tuple[int, int, float, float] | None:
                    # Gentle hover wiggle wakes auto-hidden Bilibili/YouTube bottom HUD WITHOUT clicking/pausing!
                    portal_desktop.hover_norm(hx, hy)
                    await asyncio.sleep(0.06)
                    portal_desktop.hover_norm(min(0.95, hx + 0.015), hy)
                    await asyncio.sleep(0.28)
                    f, seq, fw, fh = portal_desktop.get_latest_frame()
                    if not f:
                        return None
                    items = await _ocr_scan_items(f, fw, fh, frame_seq=seq)
                    return _parse_video_timecode_from_ocr(items)

                tc0 = await _wake_and_read_timecode(px, py)
                if tc0 is None and (abs(px - 0.5) > 0.06 or abs(py - 0.5) > 0.06):
                    # Retry center of screen for fullscreen video players
                    px, py = 0.5, 0.5
                    tc0 = await _wake_and_read_timecode(px, py)

                if tc0 is None:
                    if delta_sec is not None:
                        # Relative seek fallback (e.g. "快进30秒") when player HUD isn't OCR-readable
                        key = "Right" if delta_sec > 0 else "Left"
                        n_taps = max(1, min(30, int(round(abs(delta_sec) / 5.0))))
                        for _ in range(n_taps):
                            if self._cancel_flag:
                                return {"ok": False, "cancelled": True}
                            portal_desktop.tap_key(key)
                            await asyncio.sleep(0.045)
                        return {
                            "ok": True,
                            "verified": False,
                            "source": "keyboard_relative",
                            "key": key,
                            "taps": n_taps,
                            "note": "未读到画面时间戳，已按默认每下5秒发送方向键",
                        }
                    return {
                        "ok": False,
                        "verified": False,
                        "message": "悬停视频画面后未在底栏识别到「当前时间/总时长」进度（可能未处于视频播放页或窗口被遮挡），已停止避免盲点。",
                    }

                cur0, dur, tc_nx, tc_ny = tc0
                dest_sec = target_sec if target_sec is not None else max(0.0, min(float(dur), cur0 + float(delta_sec or 0.0)))
                if dur > 0:
                    dest_sec = max(0.0, min(float(dur) - 1.0, dest_sec))

                if abs(dest_sec - cur0) <= 3.0:
                    return {
                        "ok": True,
                        "verified": True,
                        "source": "already_there",
                        "before": _fmt_mmss(cur0),
                        "after": _fmt_mmss(cur0),
                        "target": _fmt_mmss(dest_sec),
                        "duration": _fmt_mmss(dur),
                    }

                # Step 1: 1-tap calibration (also detects if player container lacks keyboard focus!)
                cal_key = "Right" if dest_sec > cur0 else "Left"
                portal_desktop.tap_key(cal_key)
                await asyncio.sleep(0.32)
                tc1 = await _wake_and_read_timecode(px, py)
                cur1 = tc1[0] if tc1 else cur0
                obs_jump = cur1 - cur0
                jumped = (obs_jump >= 2.5) if cal_key == "Right" else (obs_jump <= -2.0)

                if not jumped:
                    # Click the non-interactive timecode text on the HUD bar to focus player WITHOUT pausing!
                    portal_desktop.click_norm(tc_nx, tc_ny)
                    await asyncio.sleep(0.15)
                    portal_desktop.tap_key(cal_key)
                    await asyncio.sleep(0.32)
                    tc1 = await _wake_and_read_timecode(px, py)
                    cur1 = tc1[0] if tc1 else cur0
                    obs_jump = cur1 - cur0
                    jumped = (obs_jump >= 2.5) if cal_key == "Right" else (obs_jump <= -2.0)

                if not jumped:
                    return {
                        "ok": False,
                        "verified": False,
                        "before": _fmt_mmss(cur0),
                        "after": _fmt_mmss(cur1),
                        "duration": _fmt_mmss(dur),
                        "message": f"播放器未响应方向键快进（当前仍停留在 {_fmt_mmss(cur1)}/{_fmt_mmss(dur)}），已停止避免盲点；建议先点一下视频页空白处或使用带 CDP 调试端口的 Chrome。",
                    }

                # Infer exact player step size (account for ~0.5s playback elapsed during calibration)
                raw_step = abs(obs_jump) - (0.5 if cal_key == "Right" else -0.5)
                step_sec = 5.0 if (3.5 <= raw_step <= 6.5) else max(3.0, min(15.0, round(raw_step, 1)))
                total_taps = 1

                # Step 2: Fast local burst seek (0 extra LLM calls!)
                rem = dest_sec - cur1
                if abs(rem) > step_sec * 0.65:
                    b_key = "Right" if rem > 0 else "Left"
                    n_taps = min(60, max(1, int(round(abs(rem) / step_sec))))
                    for _ in range(n_taps):
                        if self._cancel_flag:
                            return {"ok": False, "cancelled": True}
                        portal_desktop.tap_key(b_key)
                        total_taps += 1
                        await asyncio.sleep(0.045)
                    await asyncio.sleep(0.38)

                tc2 = await _wake_and_read_timecode(px, py)
                cur2 = tc2[0] if tc2 else cur1

                # Step 3: Optional 1-pass fine micro-correction if player buffered slightly
                rem2 = dest_sec - cur2
                if tc2 is not None and abs(rem2) >= max(4.0, step_sec * 0.95):
                    f_key = "Right" if rem2 > 0 else "Left"
                    f_taps = min(16, max(1, int(round(abs(rem2) / step_sec))))
                    for _ in range(f_taps):
                        if self._cancel_flag:
                            return {"ok": False, "cancelled": True}
                        portal_desktop.tap_key(f_key)
                        total_taps += 1
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.35)
                    tc3 = await _wake_and_read_timecode(px, py)
                    if tc3 is not None:
                        cur2 = tc3[0]

                err_sec = abs(dest_sec - cur2)
                return {
                    "ok": err_sec <= max(12.0, step_sec * 2.5),
                    "verified": True,
                    "source": "keyboard_calibrated",
                    "before": _fmt_mmss(cur0),
                    "after": _fmt_mmss(cur2),
                    "target": _fmt_mmss(dest_sec),
                    "duration": _fmt_mmss(dur),
                    "step_sec": step_sec,
                    "taps": total_taps,
                }

            if action == "desktop_scroll":
                dy = int(plan.get("dy", 5))
                dx = int(plan.get("dx", 0))
                if plan.get("x") is not None and plan.get("y") is not None:
                    rx, ry = float(plan["x"]), float(plan["y"])
                    nx = rx / 1000.0 if rx > 1.0 else rx
                    ny = ry / 1000.0 if ry > 1.0 else ry
                else:
                    _, _, sw, sh = portal_desktop.get_latest_frame()
                    wrect = await asyncio.to_thread(atspi_ctl.get_active_window_norm_rect, sw or 1920, sh or 1080)
                    if wrect:
                        nx, ny = (wrect[0] + wrect[2]) / 2.0, (wrect[1] + wrect[3]) / 2.0
                    else:
                        nx, ny = 0.5, 0.5
                px, py = portal_desktop.scroll_at_norm(nx, ny, dx=dx, dy=dy)
                return {"scrolled": dy, "dx": dx, "at": [round(px, 1), round(py, 1)]}

            if action == "wait":
                sec = min(10.0, max(0.2, float(plan.get("seconds", 1.0))))
                await asyncio.sleep(sec)
                return {"waited": sec}

            return {"error": f"未知动作: {action}"}
        except Exception as exc:
            return {"error": str(exc)}


orchestrator = AgentOrchestrator()
