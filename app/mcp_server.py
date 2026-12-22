#!/usr/bin/env python3
"""
Standard MCP (Model Context Protocol) stdio server for full Ubuntu 24.04 desktop control.
Register into Google Antigravity so Voice Mode (Gemini Live) and Antigravity agents
can directly view/click/type on the whole desktop, control Chrome CDP tabs/chats,
launch VSCode/apps, or delegate to Freefall — 100% using your Antigravity subscription!
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.browser_ctl import chrome_ctl
from app.llm_router import _ocr_find_text_norm
from app.portal_desktop import portal_desktop
from app.system_ctl import open_app, open_vscode, run_freefall_task

TOOLS = [
    {
        "name": "desktop_screenshot",
        "description": "截取当前 Ubuntu 整个桌面的实时画面（会自动尝试复用已保存的 Wayland 共享授权）。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "desktop_click",
        "description": "在 Ubuntu 整个桌面上点击指定位置，坐标使用 0~1000 归一化（左上角 0,0，右下角 1000,1000）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "0~1000 水平坐标"},
                "y": {"type": "number", "description": "0~1000 垂直坐标"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "double": {"type": "boolean", "default": False},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "desktop_ocr_click",
        "description": "用本机零 GPU OCR 查找屏幕上的可见文字并精准点击其中心。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "屏幕按钮或菜单上的文字"}},
            "required": ["text"],
        },
    },
    {
        "name": "desktop_type",
        "description": "向当前焦点桌面窗口输入文字（支持中英文）并可选按回车。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "press_enter": {"type": "boolean", "default": False},
            },
            "required": ["text"],
        },
    },
    {
        "name": "desktop_hotkey",
        "description": "发送全局键盘快捷键，如 [\"Control_L\", \"c\"] 或 [\"Alt_L\", \"Tab\"]。",
        "inputSchema": {
            "type": "object",
            "properties": {"keys": {"type": "array", "items": {"type": "string"}}},
            "required": ["keys"],
        },
    },
    {
        "name": "desktop_scroll",
        "description": "在当前鼠标位置滚动滚轮（dy>0 向下滚，dy<0 向上滚）。",
        "inputSchema": {
            "type": "object",
            "properties": {"dy": {"type": "integer", "default": 3}},
            "required": ["dy"],
        },
    },
    {
        "name": "open_vscode",
        "description": "在桌面打开 VSCode 并定位到指定目录。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "default": "/home/cheng/WorkSpace"}},
        },
    },
    {
        "name": "open_app",
        "description": "打开桌面应用（chrome / vscode / terminal / files / settings 等）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string"},
                "arg": {"type": "string", "default": ""},
            },
            "required": ["app"],
        },
    },
    {
        "name": "chrome_list_tabs",
        "description": "列出本机已登录 Chrome (CDP :9222) 打开的所有网页标签页。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "chrome_switch_and_click",
        "description": "切换到匹配标题/URL 的 Chrome 标签页，并点击页面中包含指定文字的元素（例如切换 ChatGPT/Gemini 侧边栏对话）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_query": {"type": "string", "description": "标签页关键词，如 chatgpt / gemini"},
                "click_text": {"type": "string", "description": "可选：要点击的对话标题或按钮文字"},
            },
            "required": ["tab_query"],
        },
    },
    {
        "name": "chrome_send_text",
        "description": "在指定 Chrome 标签页的输入框里输入文字并回车发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "tab_query": {"type": "string", "default": ""},
                "press_enter": {"type": "boolean", "default": True},
            },
            "required": ["text"],
        },
    },
    {
        "name": "freefall_execute",
        "description": "调用本机下载的 Freefall 开源控屏引擎执行一条自然语言桌面任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "instruction": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["instruction"],
        },
    },
]


def _ensure_portal() -> None:
    if portal_desktop.state != "active":
        st = portal_desktop.start(force_reprompt=False)
        if not st.get("active"):
            raise RuntimeError(st.get("error") or "桌面共享未授权")


async def handle_tool(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    if name == "desktop_screenshot":
        await asyncio.to_thread(_ensure_portal)
        await asyncio.sleep(0.15)
        jpeg, _, w, h = portal_desktop.get_latest_frame()
        if not jpeg:
            return [{"type": "text", "text": "暂未获取到桌面画面帧，请稍后重试。"}]
        return [
            {"type": "text", "text": f"已截取桌面画面 ({w}x{h})"},
            {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"},
        ]

    if name == "desktop_click":
        await asyncio.to_thread(_ensure_portal)
        x, y = float(args["x"]), float(args["y"])
        nx = x / 1000.0 if x > 1.0 else x
        ny = y / 1000.0 if y > 1.0 else y
        px, py = portal_desktop.click_norm(nx, ny, str(args.get("button", "left")), bool(args.get("double", False)))
        return [{"type": "text", "text": f"已点击 ({px:.0f}, {py:.0f})"}]

    if name == "desktop_ocr_click":
        await asyncio.to_thread(_ensure_portal)
        jpeg, _, w, h = portal_desktop.get_latest_frame()
        hit = await _ocr_find_text_norm(str(args["text"]), jpeg, w, h)
        if not hit:
            return [{"type": "text", "text": f"OCR 未在屏幕上找到「{args['text']}」"}]
        nx, ny, matched = hit
        px, py = portal_desktop.click_norm(nx, ny)
        return [{"type": "text", "text": f"OCR 匹配「{matched}」并已点击 ({px:.0f}, {py:.0f})"}]

    if name == "desktop_type":
        await asyncio.to_thread(_ensure_portal)
        portal_desktop.type_text(str(args["text"]))
        if args.get("press_enter"):
            portal_desktop.tap_key("Return")
        return [{"type": "text", "text": f"已输入文字: {str(args['text'])[:80]}"}]

    if name == "desktop_hotkey":
        await asyncio.to_thread(_ensure_portal)
        keys = [str(k) for k in args.get("keys", [])]
        portal_desktop.press_combo(keys)
        return [{"type": "text", "text": f"已发送快捷键: {'+'.join(keys)}"}]

    if name == "desktop_scroll":
        await asyncio.to_thread(_ensure_portal)
        portal_desktop.scroll(0, int(args.get("dy", 3)))
        return [{"type": "text", "text": f"已滚动滚轮 dy={args.get('dy', 3)}"}]

    if name == "open_vscode":
        res = open_vscode(str(args.get("path", "/home/cheng/WorkSpace")))
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "open_app":
        res = open_app(str(args["app"]), str(args.get("arg", "")))
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "chrome_list_tabs":
        res = await chrome_ctl.list_tabs()
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "chrome_switch_and_click":
        tab_q = str(args.get("tab_query", ""))
        click_t = str(args.get("click_text", "")).strip()
        if click_t:
            res = await chrome_ctl.click_text(click_t, tab_q)
        else:
            res = await chrome_ctl.switch_tab(tab_q)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "chrome_send_text":
        res = await chrome_ctl.fill_and_send(
            str(args["text"]),
            str(args.get("tab_query", "")),
            bool(args.get("press_enter", True)),
        )
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "freefall_execute":
        res = await run_freefall_task(str(args["instruction"]), dry_run=bool(args.get("dry_run", False)))
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    raise ValueError(f"Unknown tool: {name}")


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


async def main() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        line = await reader.readline()
        if not line:
            break
        raw = line.decode("utf-8", errors="replace").strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except Exception:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "amd395-desktop-ctl", "version": "1.0.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                content = await handle_tool(tname, targs)
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"content": content, "isError": False}})
            except Exception as exc:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": f"工具执行失败: {exc}"}], "isError": True},
                    }
                )
        elif req_id is not None:
            _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    asyncio.run(main())
