from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .asr_service import asr_service
from .atspi_ctl import atspi_ctl
from .browser_ctl import chrome_ctl
from .config import ROOT_DIR, config
from .display_ctl import display_ops
from .gui_grounder import gui_grounder
from .llm_router import _cloud_proxy, _is_local_or_lan_url, orchestrator
from .ocr_service import ocr_service
from .omni_front_brain import is_barge_in_stop_phrase, omni_front_brain
from .portal_desktop import portal_desktop
from .system_ctl import open_app
from .turn_detector import StreamingTurnTracker, turn_detector_status
from .workspace_index import workspace_index

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("recommend.main")

app = FastAPI(title="SorDesk AI Remote & Voice Control Engine", version="2.7.1")

_portal_watchdog_task: asyncio.Task | None = None
_screen_kw_task: asyncio.Task | None = None


def _wayland_socket_ready() -> bool:
    if sys.platform == "win32":
        return True
    rt = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return (rt / "wayland-0").exists() or (rt / "wayland-1").exists()


async def _portal_watchdog() -> None:
    """
    Auto-recover Desktop Capture seamlessly (Linux Wayland unlock recovery | Windows auto-keepalive):
      - Windows: ensures DXGI capture stays running (zero dialogs).
      - Linux: only auto-retries silently when valid restore_token exists & needs_reauth is False.
    """
    consecutive_errors = 0
    while True:
        delay = min(120.0, 15.0 * (2 ** min(consecutive_errors, 3)))
        await asyncio.sleep(delay)
        try:
            st = portal_desktop.status()
            if st.get("active"):
                consecutive_errors = 0
                continue
            if sys.platform == "win32":
                res = await asyncio.to_thread(portal_desktop.start, False, False)
                consecutive_errors = 0 if res.get("active") else consecutive_errors + 1
                continue
            if st.get("state") in ("error", "idle") and st.get("has_restore_token") and not st.get("needs_reauth"):
                if not _wayland_socket_ready():
                    continue
                chk = await asyncio.to_thread(
                    subprocess.run,
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        "org.gnome.ScreenSaver",
                        "--object-path",
                        "/org/gnome/ScreenSaver",
                        "--method",
                        "org.gnome.ScreenSaver.GetActive",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if "true" not in (chk.stdout or "").lower():
                    res = await asyncio.to_thread(portal_desktop.start, False, False)
                    if res.get("active"):
                        consecutive_errors = 0
                        logger.info(
                            "Wayland Portal auto-recovered after unlock (%dx%d)",
                            res.get("width", 0),
                            res.get("height", 0),
                        )
                    else:
                        consecutive_errors += 1
        except asyncio.CancelledError:
            break
        except Exception:
            consecutive_errors += 1


async def _startup_portal_when_ready() -> None:
    """Start desktop capture cleanly on boot (Windows: immediate DXGI; Linux: wait for wayland-0)."""
    if sys.platform == "win32":
        await asyncio.to_thread(portal_desktop.start, False, False)
        return
    for _ in range(16):
        if _wayland_socket_ready():
            break
        await asyncio.sleep(0.5)
    if _wayland_socket_ready() and (ROOT_DIR / "data" / "portal_restore_token.txt").exists():
        await asyncio.to_thread(portal_desktop.start, False, False)


async def _screen_keywords_prewarmer() -> None:
    """
    Background idle loop that keeps fresh PP-OCRv6 screen hotwords cached in memory
    whenever the screen frame changes -> 0ms hotword lookup when user finishes speaking!
    """
    await asyncio.sleep(3.0)
    while True:
        try:
            await orchestrator.refresh_screen_keywords_if_changed(force=False)
        except asyncio.CancelledError:
            break
        except Exception:
            pass
        await asyncio.sleep(2.5)


@app.on_event("startup")
async def _on_startup() -> None:
    global _portal_watchdog_task, _screen_kw_task
    if sys.platform == "win32" or (ROOT_DIR / "data" / "portal_restore_token.txt").exists():
        asyncio.create_task(_startup_portal_when_ready())
    asyncio.create_task(asyncio.to_thread(asr_service.preload))
    if _portal_watchdog_task is None or _portal_watchdog_task.done():
        _portal_watchdog_task = asyncio.create_task(_portal_watchdog())
    if _screen_kw_task is None or _screen_kw_task.done():
        _screen_kw_task = asyncio.create_task(_screen_keywords_prewarmer())


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    global _portal_watchdog_task, _screen_kw_task
    for t in (_portal_watchdog_task, _screen_kw_task):
        if t and not t.done():
            t.cancel()


class ConnectionManager:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, event: dict[str, Any]) -> None:
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


ws_hub = ConnectionManager()

_LOGIN_FAILS: dict[str, list[float]] = defaultdict(list)
_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "tailscale-funnel-request",
    "tailscale-user-login",
    "cf-connecting-ip",
    "x-real-ip",
)


def _is_direct_loopback(client_host: str | None, headers) -> bool:
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        return False
    for h in _PROXY_HEADERS:
        if headers.get(h):
            return False
    host_hdr = (headers.get("host") or "").split(":")[0].strip().lower()
    return host_hdr in ("127.0.0.1", "localhost", "[::1]")


def _client_key(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or (request.client.host if request.client else "unknown")


def _token_ok(candidate: str | None) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip(), config.access_token)


def _check_http_auth(request: Request) -> None:
    if _is_direct_loopback(request.client.host if request.client else None, request.headers):
        return
    tok = (
        request.headers.get("X-Access-Token")
        or request.query_params.get("token")
        or request.cookies.get("rec_token")
    )
    if not _token_ok(tok):
        raise HTTPException(status_code=401, detail="需要访问口令 (Access Token)")


def _check_ws_auth(ws: WebSocket) -> bool:
    if _is_direct_loopback(ws.client.host if ws.client else None, ws.headers):
        return True
    tok = ws.query_params.get("token") or ws.cookies.get("rec_token")
    return _token_ok(tok)


def _detect_network_info() -> dict[str, Any]:
    lan_ip = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    return {
        "lan_ip": lan_ip,
        "lan_url": f"http://{lan_ip}:{config.port}",
        "tailscale_installed": bool(shutil.which("tailscale")),
    }


async def _check_local_llm() -> dict[str, Any]:
    headers = {}
    if config.local_llm_api_key:
        headers["Authorization"] = f"Bearer {config.local_llm_api_key}"
    base = (config.local_llm_base_url or "").strip().rstrip("/")
    if not base:
        return {"online": False, "error": "未配置主大脑 URL"}
    proxy = None if _is_local_or_lan_url(base) else _cloud_proxy()
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, proxy=proxy) as client:
            r = await client.get(f"{base}/models", headers=headers)
            if r.status_code == 200:
                models = [m.get("id") for m in r.json().get("data", [])]
                return {"online": True, "models": models[:6]}
            return {"online": False, "error": f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"online": False, "error": str(exc)}


# ---- Routes ----


@app.get("/")
async def index():
    return JSONResponse(
        {
            "service": "sordesk-ai-engine",
            "version": "2.7.1",
            "status": "running",
            "web_ui": False,
            "note": "请在 SorDesk AI 手机端或电脑端原生界面内使用与配置。",
        }
    )


@app.get("/dist")
async def list_dist():
    dist_dir = (ROOT_DIR / "dist").resolve()
    items = []
    if dist_dir.is_dir():
        for p in sorted(dist_dir.iterdir()):
            if p.is_file() and p.name.endswith((".apk", ".deb", ".tar.gz", ".txt")):
                items.append({"name": p.name, "size_bytes": p.stat().st_size, "url": f"/dist/{p.name}"})
    return {"files": items}


@app.get("/dist/{filename}")
async def download_dist(filename: str):
    if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith((".apk", ".deb", ".tar.gz", ".txt")):
        raise HTTPException(status_code=400, detail="非法文件名")
    fpath = (ROOT_DIR / "dist" / filename).resolve()
    if not fpath.exists() or fpath.parent != (ROOT_DIR / "dist").resolve():
        raise HTTPException(status_code=404, detail="安装包不存在")
    if filename.endswith(".apk"):
        media = "application/vnd.android.package-archive"
    elif filename.endswith(".deb"):
        media = "application/vnd.debian.binary-package"
    elif filename.endswith(".tar.gz"):
        media = "application/gzip"
    else:
        media = "text/plain; charset=utf-8"
    return FileResponse(str(fpath), media_type=media, filename=filename)


class LoginReq(BaseModel):
    token: str


@app.post("/api/auth/login")
async def login(body: LoginReq, request: Request, response: Response):
    ckey = _client_key(request)
    now = time.time()
    recent = [t for t in _LOGIN_FAILS[ckey] if now - t < 300]
    _LOGIN_FAILS[ckey] = recent
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="口令错误次数过多，请 5 分钟后再试")
    if not _token_ok(body.token):
        _LOGIN_FAILS[ckey].append(now)
        raise HTTPException(status_code=401, detail="口令错误")
    _LOGIN_FAILS.pop(ckey, None)
    is_https = (request.headers.get("x-forwarded-proto") == "https") or (request.url.scheme == "https")
    response.set_cookie(
        key="rec_token",
        value=config.access_token,
        httponly=True,
        secure=is_https,
        samesite="lax",
        max_age=30 * 86400,
    )
    return {"ok": True}


@app.get("/api/auth/check")
async def auth_check(request: Request):
    is_local = _is_direct_loopback(request.client.host if request.client else None, request.headers)
    if is_local:
        return {"authenticated": True, "local": True}
    tok = request.headers.get("X-Access-Token") or request.cookies.get("rec_token") or request.query_params.get("token")
    return {"authenticated": _token_ok(tok), "local": False}


@app.get("/api/status")
async def get_status(request: Request):
    _check_http_auth(request)
    llm_st, ocr_st, cdp_st = await asyncio.gather(
        _check_local_llm(),
        ocr_service.status(),
        chrome_ctl.status(),
    )
    return {
        "portal": portal_desktop.status(),
        "local_llm": llm_st,
        "local_ocr": ocr_st,
        "atspi": atspi_ctl.status(),
        "chrome_cdp": cdp_st,
        "asr": asr_service.status(),
        "gui_grounder": gui_grounder.status(),
        "turn_detector": turn_detector_status(),
        "workspace": workspace_index.status(),
        "network": _detect_network_info(),
        "config": config.public_dict(),
        "history": orchestrator.history[:10],
    }


class PortalStartReq(BaseModel):
    force_reprompt: bool = False


@app.post("/api/portal/start")
async def start_portal(request: Request, body: PortalStartReq | None = None):
    _check_http_auth(request)
    force = bool(body.force_reprompt) if body else False
    st = await asyncio.to_thread(portal_desktop.start, force, True)
    await ws_hub.broadcast({"type": "portal_status", "portal": st})
    return st


@app.post("/api/portal/stop")
async def stop_portal(request: Request):
    _check_http_auth(request)
    st = await asyncio.to_thread(portal_desktop.stop)
    await ws_hub.broadcast({"type": "portal_status", "portal": st})
    return st


@app.post("/api/chrome/start")
async def start_chrome(request: Request):
    _check_http_auth(request)
    res = open_app("chrome")
    await asyncio.sleep(1.2)
    st = await chrome_ctl.status()
    return {"launched": res, "chrome_cdp": st}


class ClipboardReq(BaseModel):
    text: str
    paste: bool = False
    terminal: bool = False
    press_enter: bool = False


@app.get("/api/clipboard")
async def get_clipboard(request: Request):
    _check_http_auth(request)
    text = await asyncio.to_thread(portal_desktop.get_clipboard)
    return {"text": text}


@app.post("/api/clipboard")
async def set_clipboard(request: Request, body: ClipboardReq):
    _check_http_auth(request)
    if body.paste:
        ok = await asyncio.to_thread(
            portal_desktop.paste_text,
            body.text,
            body.terminal,
            body.press_enter,
        )
        return {"ok": ok, "pasted": True}
    ok = await asyncio.to_thread(portal_desktop.set_clipboard, body.text)
    return {"ok": ok, "pasted": False}


@app.get("/api/screenshot")
async def screenshot(request: Request):
    _check_http_auth(request)
    jpeg, _, _, _ = portal_desktop.get_latest_frame()
    if not jpeg:
        raise HTTPException(status_code=503, detail="桌面流未激活或暂无画面")
    return Response(content=jpeg, media_type="image/jpeg")


class TaskReq(BaseModel):
    instruction: str
    brain_mode: str | None = None
    include_screen: bool = True


@app.post("/api/task")
async def run_task(request: Request, body: TaskReq):
    _check_http_auth(request)
    text = body.instruction.strip()
    if not text:
        raise HTTPException(status_code=400, detail="指令不能为空")
    if orchestrator.has_pending_clarify():
        orchestrator.resolve_clarify(text)
        return {"accepted": True, "clarified": True, "instruction": text}
    mode = (body.brain_mode or config.default_brain_mode or "local").strip()

    async def _bg():
        await orchestrator.run_instruction(text, mode, ws_hub.broadcast, include_screen=body.include_screen)

    orchestrator.stop_current()
    orchestrator._active_task = asyncio.create_task(_bg())
    return {"accepted": True, "instruction": text, "brain_mode": mode}


@app.post("/api/voice")
async def upload_voice(
    request: Request,
    audio: UploadFile = File(...),
    brain_mode: str = Form(default="local"),
    auto_run: bool = Form(default=True),
):
    _check_http_auth(request)
    data = await audio.read()
    if len(data) < 200:
        raise HTTPException(status_code=400, detail="录音内容过短")
    suffix = Path(audio.filename or "voice.webm").suffix or ".webm"
    recent_ctx = orchestrator.recent_context_summary(max_turns=5)
    screen_kw = await orchestrator.get_live_screen_keywords()
    try:
        # Non-blocking background visual prefetch: NEVER blocks fast 57ms built-in CPU SenseVoice
        # or Smart Vision-Skip non-visual tasks, while still warming OCR/AT-SPI for visual commands!
        if auto_run:
            orchestrator.start_visual_prefetch()
        tr = await asr_service.transcribe_bytes_async(
            data,
            suffix,
            recent_ctx,
            screen_kw,
            False,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    intent = (tr.get("intent") or tr.get("text") or "").strip()
    if auto_run and intent:
        if is_barge_in_stop_phrase(intent):
            res = orchestrator.stop_current()
            await ws_hub.broadcast({"type": "task_stopped", **res})
            return {"transcript": tr, "auto_run": False, "stopped": True}
        if orchestrator.has_pending_clarify():
            orchestrator.resolve_clarify(intent)
            return {"transcript": tr, "auto_run": True, "clarified": True}
        orchestrator.stop_current()

        async def _bg():
            await orchestrator.run_instruction(intent, brain_mode, ws_hub.broadcast, include_screen=True)

        orchestrator._active_task = asyncio.create_task(_bg())

    return {"transcript": tr, "auto_run": bool(auto_run and intent)}


@app.post("/api/chat/reset")
async def reset_chat(request: Request):
    _check_http_auth(request)
    orchestrator.clear_session()
    return {"ok": True}


@app.post("/api/task/stop")
async def stop_task(request: Request):
    _check_http_auth(request)
    res = orchestrator.stop_current()
    await ws_hub.broadcast({"type": "task_stopped", **res})
    return res


class ConfirmReq(BaseModel):
    confirm_id: str
    approved: bool


@app.post("/api/task/confirm")
async def confirm_task(request: Request, body: ConfirmReq):
    _check_http_auth(request)
    ok = orchestrator.resolve_confirm(body.confirm_id, body.approved)
    return {"resolved": ok}


class ClarifyReq(BaseModel):
    clarify_id: str = ""
    answer: str


@app.post("/api/task/clarify")
async def clarify_task(request: Request, body: ClarifyReq):
    _check_http_auth(request)
    ok = orchestrator.resolve_clarify(body.answer, clarify_id=body.clarify_id)
    return {"resolved": ok}


@app.get("/api/v2/status")
async def v2_status(request: Request):
    _check_http_auth(request)
    return {
        "version": "2.7.1",
        "architecture": "external_api_plus_cpu_base",
        "web_ui_enabled": False,
        "ocr": await ocr_service.status(),
        "atspi": atspi_ctl.status(),
        "asr": asr_service.status(),
        "gui_grounder": gui_grounder.status(),
        "workspace": workspace_index.status(),
        "turn_detector": turn_detector_status(),
        "omni_front": omni_front_brain.status(),
        "privacy": display_ops.get_privacy_state(),
        "virtual_display": display_ops.virtual_display_status(),
        "features": {
            "ocr_mode": config.ocr_mode,
            "ocr_profile": config.ocr_profile,
            "asr_external_configured": bool((config.asr_base_url or "").strip()),
            "gui_external_configured": bool((config.gui_base_url or "").strip()),
            "omni_front_mode": config.omni_front_mode,
            "short_thinking_enabled": config.short_thinking_enabled,
            "tts_enabled": False,
            "bg_keyword_cache": bool(orchestrator.last_screen_keywords),
        },
    }


class OpsActionReq(BaseModel):
    action: str  # telemetry | privacy_on | privacy_off | privacy_toggle | lock_screen | portal_reauth | virtual_display_status


@app.get("/api/ops/telemetry")
async def ops_telemetry(request: Request):
    _check_http_auth(request)
    asr_st = asr_service.status()
    return await asyncio.to_thread(
        display_ops.get_quick_ops_telemetry,
        portal_desktop.status(),
        config.local_llm_model or "",
        str(asr_st.get("engine") or ""),
        "",
    )


@app.post("/api/ops/action")
async def ops_action(request: Request, body: OpsActionReq):
    _check_http_auth(request)
    act = (body.action or "").strip().lower()
    if act == "telemetry":
        asr_st = asr_service.status()
        res = await asyncio.to_thread(
            display_ops.get_quick_ops_telemetry,
            portal_desktop.status(),
            config.local_llm_model or "",
            str(asr_st.get("engine") or ""),
            "",
        )
        return {"action": act, **res}
    if act in ("privacy_on", "privacy_off", "privacy_toggle"):
        if act == "privacy_toggle":
            cur = await asyncio.to_thread(display_ops.get_privacy_state)
            target = not bool(cur.get("enabled"))
        else:
            target = act == "privacy_on"
        res = await asyncio.to_thread(display_ops.set_privacy_screen, target)
        return {"action": act, **res}
    if act == "lock_screen":
        res = await asyncio.to_thread(display_ops.lock_screen)
        return {"action": act, **res}
    if act == "portal_reauth":
        st = await asyncio.to_thread(portal_desktop.start, True, True)
        await ws_hub.broadcast({"type": "portal_status", "portal": st})
        ok = bool(st.get("active"))
        return {
            "action": act,
            "ok": ok,
            "portal": st,
            "message": (
                f"桌面控屏已重新授权 ({st.get('width', 0)}×{st.get('height', 0)})"
                if ok
                else "已在电脑端弹出 Wayland 控屏授权框，请点击「共享」确认"
            ),
        }
    if act == "virtual_display_status":
        vd = await asyncio.to_thread(display_ops.virtual_display_status)
        return {"action": act, "ok": True, "virtual_display": vd, "message": vd.get("hint", "")}
    raise HTTPException(status_code=400, detail=f"未知运维指令: {act}")


@app.websocket("/ws/voice_stream")
async def ws_voice_stream(ws: WebSocket):
    """
    Hands-Free Precision Streaming Voice WebSocket:
      - Uplink: 16kHz mono PCM16 frames (base64) -> Silero VAD v5 + Pipecat Smart Turn v3.2 (0% GPU)
      - Barge-in: sustained voice immediately freezes active desktop action before next click/type
      - ASR: configured external API (e.g. GPU Qwen3-ASR-1.7B) or built-in CPU SenseVoice-Small (0.23B)
        with 0ms background-prewarmed screen hotwords + universal workspace index
      - Downlink: text transcript + live step/clarify/confirm/done events (zero TTS audio spam)
    """
    if not _check_ws_auth(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    tracker = StreamingTurnTracker()
    turn_cancel = asyncio.Event()
    stream_mode = config.omni_front_mode or "precision"
    brain_mode = config.default_brain_mode or "local"

    async def safe_send(obj: dict[str, Any]) -> None:
        try:
            await ws.send_json(obj)
        except Exception:
            pass

    async def handle_complete_utterance(audio_f32: np.ndarray, turn_info: dict[str, Any] | None) -> None:
        turn_cancel.clear()
        await safe_send({"type": "turn_end", "turn_info": turn_info or {}})
        jpeg, _, _, _ = portal_desktop.get_latest_frame()
        live_kw = await orchestrator.get_live_screen_keywords()
        recent_ctx = orchestrator.recent_context_summary(max_turns=5)
        # Ensure non-blocking background visual prefetch is warmed (already launched on speech onset!)
        # without ever blocking fast built-in CPU SenseVoice behind OCR!
        orchestrator.start_visual_prefetch()
        decision = await omni_front_brain.process_turn(
            audio_f32,
            screenshot_jpeg=jpeg,
            screen_keywords=live_kw,
            recent_context=recent_ctx,
            mode=stream_mode,
            cancel_event=turn_cancel,
        )
        kind = decision.get("kind", "empty")
        transcript = str(decision.get("transcript") or decision.get("task_instruction") or "").strip()

        if kind == "empty":
            orchestrator.resume_after_barge_in()
            await safe_send({"type": "transcript", "text": ""})
            return

        if kind == "interrupt":
            orchestrator.stop_current()
            await safe_send({"type": "task_stopped", "stopped": True})
            return

        if transcript:
            await safe_send({"type": "transcript", "text": transcript, "engine": decision.get("engine", "")})

        inst = str(decision.get("task_instruction") or transcript).strip()
        if orchestrator.has_pending_clarify() and inst:
            orchestrator.resume_after_barge_in()
            orchestrator.resolve_clarify(inst)
            return

        effective_brain = str(decision.get("prefer_brain") or brain_mode)
        orchestrator.stop_current()

        async def _emit_both(evt: dict[str, Any]) -> None:
            await ws_hub.broadcast(evt)
            await safe_send(evt)
            if evt.get("type") == "task_done":
                reply_txt = str(evt.get("reply") or "").strip()
                if reply_txt:
                    omni_front_brain.record_slow_brain_outcome(inst, reply_txt)

        async def _bg():
            await orchestrator.run_instruction(inst, effective_brain, _emit_both, include_screen=True)

        orchestrator._active_task = asyncio.create_task(_bg())

    utterance_task: asyncio.Task | None = None
    feed_lock = asyncio.Lock()
    was_speaking = False
    last_onset_prefetch_ts = 0.0
    try:
        await safe_send({"type": "voice_stream_ready", "turn_detector": turn_detector_status()})
        while True:
            msg = await ws.receive_json()
            op = str(msg.get("op") or "").strip()

            if op == "stream_start":
                stream_mode = str(msg.get("mode") or config.omni_front_mode or "precision")
                brain_mode = str(msg.get("brain_mode") or config.default_brain_mode or "local")
                tracker.reset()
                was_speaking = False
                orchestrator.resume_after_barge_in()
                await safe_send({"type": "stream_started", "mode": stream_mode, "brain_mode": brain_mode})

            elif op == "pcm_frame":
                b64 = str(msg.get("data") or "")
                if not b64:
                    continue
                pcm_bytes = base64.b64decode(b64)
                async with feed_lock:
                    ev = await asyncio.to_thread(tracker.feed_pcm16, pcm_bytes)
                now_speaking = bool(ev.get("speaking"))
                now_mono = time.monotonic()
                if ((now_speaking and not was_speaking) or ev["barge_in"]) and portal_desktop.status().get("active"):
                    # Debounced speech-onset visual prefetch (at most once per 2.5s, only when Portal active!)
                    if (now_mono - last_onset_prefetch_ts) >= 2.5:
                        last_onset_prefetch_ts = now_mono
                        orchestrator.start_visual_prefetch()
                if ev["barge_in"]:
                    turn_cancel.set()
                    orchestrator.pause_for_barge_in()
                    await safe_send({"type": "barge_in_ack"})
                if ev["utterance_f32"] is not None:
                    was_speaking = False
                    if utterance_task and not utterance_task.done():
                        turn_cancel.set()
                        utterance_task.cancel()
                    utterance_task = asyncio.create_task(
                        handle_complete_utterance(ev["utterance_f32"], ev["turn_info"])
                    )
                elif ev.get("speech_discarded") or (was_speaking and not now_speaking):
                    # CRITICAL DEADLOCK FIX: short cough/breath triggered barge_in then got discarded ->
                    # IMMEDIATELY unfreeze Slow Brain instead of leaving it paused forever!
                    orchestrator.resume_after_barge_in()
                was_speaking = now_speaking

            elif op == "barge_in":
                turn_cancel.set()
                orchestrator.stop_current()
                tracker.reset()
                await safe_send({"type": "task_stopped", "stopped": True})

            elif op == "clarify_reply":
                ans = str(msg.get("answer") or "").strip()
                cid = str(msg.get("clarify_id") or "")
                if ans:
                    orchestrator.resume_after_barge_in()
                    orchestrator.resolve_clarify(ans, clarify_id=cid)

            elif op == "stream_stop":
                turn_cancel.set()
                if utterance_task and not utterance_task.done():
                    utterance_task.cancel()
                orchestrator.resume_after_barge_in()
                tracker.reset()
                await safe_send({"type": "stream_stopped"})

    except WebSocketDisconnect:
        pass
    except RuntimeError as exc:
        if "not connected" not in str(exc).lower():
            logger.warning("ws_voice_stream runtime err: %s", exc)
    except Exception as exc:
        logger.warning("ws_voice_stream closed with err: %s", exc)
    finally:
        turn_cancel.set()
        orchestrator.resume_after_barge_in()
        if utterance_task and not utterance_task.done():
            utterance_task.cancel()


class SettingsPatch(BaseModel):
    local_llm_base_url: str | None = None
    local_llm_api_key: str | None = None
    local_llm_model: str | None = None
    ocr_mode: str | None = None
    ocr_profile: str | None = None
    local_ocr_url: str | None = None
    asr_base_url: str | None = None
    asr_api_key: str | None = None
    asr_model: str | None = None
    asr_protocol: str | None = None
    gui_base_url: str | None = None
    gui_api_key: str | None = None
    gui_model: str | None = None
    openai_base_url: str | None = None
    openai_api_key: str | None = None
    openai_model: str | None = None
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    default_brain_mode: str | None = None
    chrome_cdp_url: str | None = None
    asr_language: str | None = None
    workspace_roots: str | None = None
    omni_front_mode: str | None = None


@app.get("/api/providers/presets")
async def get_provider_presets(request: Request):
    _check_http_auth(request)
    return {
        "llm": [
            {"id": "ollama", "label": "Ollama (本地)", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5vl:7b", "need_key": False},
            {"id": "lmstudio", "label": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "model": "qwen2.5-vl-7b-instruct", "need_key": False},
            {"id": "dashscope", "label": "阿里云百炼 (Qwen-VL)", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-vl-max-latest", "need_key": True},
            {"id": "openai", "label": "OpenAI", "base_url": "https://api.openai.com/v1", "model": "gpt-4o", "need_key": True},
            {"id": "custom_gateway", "label": "自定义 / 聚合网关", "base_url": "http://127.0.0.1:8000/v1", "model": "", "need_key": False},
        ],
        "asr": [
            {"id": "builtin", "label": "内置 CPU SenseVoice (留空)", "base_url": "", "model": "", "protocol": "auto"},
            {"id": "reuse_primary", "label": "复用主大脑网关", "base_url": "", "model": "Qwen3-ASR-1.7B", "protocol": "auto"},
            {"id": "siliconflow", "label": "硅基流动 (SenseVoice)", "base_url": "https://api.siliconflow.cn/v1", "model": "FunAudioLLM/SenseVoiceSmall", "protocol": "openai_audio"},
            {"id": "openai_whisper", "label": "OpenAI Whisper", "base_url": "https://api.openai.com/v1", "model": "whisper-1", "protocol": "openai_audio"},
        ],
        "gui": [
            {"id": "builtin", "label": "主大脑直连 (留空)", "base_url": "", "model": ""},
            {"id": "reuse_primary", "label": "复用主大脑网关", "base_url": "", "model": "MAI-UI-8B"},
            {"id": "custom_gui", "label": "独立视觉接口", "base_url": "http://127.0.0.1:8000/v1", "model": "MAI-UI-8B"},
        ],
    }


class TestConnReq(BaseModel):
    target: str = "llm"  # llm | asr | gui | ocr | all
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    primary_base_url: str | None = None
    primary_api_key: str | None = None


async def _probe_openai_endpoint(base_url: str, api_key: str, model: str, allow_chat_fallback: bool = True) -> dict[str, Any]:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "latency_ms": 0, "detail": "未填写接口地址 (Base URL)"}
    t0 = time.perf_counter()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    proxy = None if _is_local_or_lan_url(base) else _cloud_proxy()
    models_url = (
        base[: -len("/chat/completions")] + "/models"
        if base.endswith("/chat/completions")
        else (f"{base}/models" if base.endswith("/v1") or "/v1" in base else f"{base}/v1/models")
    )
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, proxy=proxy) as client:
            r = await client.get(models_url, headers=headers)
            ms = int((time.perf_counter() - t0) * 1000)
            if r.status_code == 200:
                ids = []
                try:
                    ids = [str(m.get("id") or "") for m in r.json().get("data", []) if m.get("id")]
                except Exception:
                    pass
                hit = (not model) or (model in ids)
                note = f"连通正常 ({ms}ms)" + (f"，发现 {len(ids)} 个模型" if ids else "")
                if model and ids and not hit:
                    note += f"（提示：列表中未见 {model}，可用如 {ids[0]}）"
                return {"ok": True, "latency_ms": ms, "detail": note, "models": ids[:10]}
            if r.status_code in (401, 403):
                return {"ok": False, "latency_ms": ms, "detail": f"鉴权失败 (HTTP {r.status_code})，请检查 API Key"}
            if allow_chat_fallback and model:
                chat_url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
                r2 = await client.post(
                    chat_url,
                    headers=headers,
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4},
                )
                ms2 = int((time.perf_counter() - t0) * 1000)
                if r2.status_code == 200:
                    return {"ok": True, "latency_ms": ms2, "detail": f"对话接口连通正常 ({ms2}ms)"}
                return {"ok": False, "latency_ms": ms2, "detail": f"HTTP {r2.status_code}: {r2.text[:140]}"}
            return {"ok": False, "latency_ms": ms, "detail": f"HTTP {r.status_code}: {r.text[:140]}"}
    except Exception as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": False, "latency_ms": ms, "detail": f"无法连接: {exc}"}


@app.post("/api/settings/test")
async def test_settings_connectivity(request: Request, body: TestConnReq):
    _check_http_auth(request)
    target = (body.target or "llm").strip().lower()

    if target == "ocr":
        t0 = time.perf_counter()
        st = await ocr_service.status()
        ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": bool(st["online"]), "target": "ocr", "latency_ms": ms, "detail": st["engine"], "status": st}

    if target == "llm":
        base = body.base_url if body.base_url is not None else config.local_llm_base_url
        key = body.api_key if (body.api_key is not None and body.api_key != "") else config.local_llm_api_key
        model = body.model if body.model is not None else config.local_llm_model
        res = await _probe_openai_endpoint(base, key, model, allow_chat_fallback=True)
        return {"target": "llm", **res}

    if target == "asr":
        raw_base = (body.base_url if body.base_url is not None else config.asr_base_url).strip().rstrip("/")
        raw_model = (body.model if body.model is not None else config.asr_model).strip()
        raw_key = body.api_key if (body.api_key is not None and body.api_key != "") else config.asr_api_key
        primary_url = (body.primary_base_url if body.primary_base_url is not None else config.local_llm_base_url).strip().rstrip("/")
        primary_key = (body.primary_api_key if (body.primary_api_key is not None and body.primary_api_key != "") else config.local_llm_api_key).strip()

        reused = False
        eff_base = raw_base
        eff_key = raw_key
        if not eff_base and raw_model and primary_url:
            eff_base = primary_url
            eff_key = raw_key or primary_key
            reused = True
        elif eff_base and not eff_key and eff_base == primary_url:
            eff_key = primary_key

        if eff_base:
            res = await _probe_openai_endpoint(eff_base, eff_key, raw_model, allow_chat_fallback=False)
            if reused and res.get("ok"):
                res["detail"] = f"复用主大脑网关 · {res['detail']}"
            return {"target": "asr", **res}
        st = asr_service.status()
        return {
            "ok": bool(st["ready_on_disk"] or st["loaded"]),
            "target": "asr",
            "latency_ms": 1,
            "detail": f"当前使用：{st['engine']}",
            "status": st,
        }

    if target == "gui":
        raw_base = (body.base_url if body.base_url is not None else config.gui_base_url).strip().rstrip("/")
        raw_model = (body.model if body.model is not None else config.gui_model).strip()
        raw_key = body.api_key if (body.api_key is not None and body.api_key != "") else config.gui_api_key
        primary_url = (body.primary_base_url if body.primary_base_url is not None else config.local_llm_base_url).strip().rstrip("/")
        primary_key = (body.primary_api_key if (body.primary_api_key is not None and body.primary_api_key != "") else config.local_llm_api_key).strip()

        reused = False
        eff_base = raw_base
        eff_key = raw_key
        if not eff_base and raw_model and primary_url:
            eff_base = primary_url
            eff_key = raw_key or primary_key
            reused = True
        elif eff_base and not eff_key and eff_base == primary_url:
            eff_key = primary_key

        if eff_base:
            res = await _probe_openai_endpoint(eff_base, eff_key, raw_model, allow_chat_fallback=False)
            if reused and res.get("ok"):
                res["detail"] = f"复用主大脑网关 · {res['detail']}"
            return {"target": "gui", **res}
        st = gui_grounder.status()
        return {
            "ok": True,
            "target": "gui",
            "latency_ms": 1,
            "detail": st["engine"],
            "status": st,
        }

    if target == "all":
        llm_res, ocr_st = await asyncio.gather(
            _probe_openai_endpoint(config.local_llm_base_url, config.local_llm_api_key, config.local_llm_model),
            ocr_service.status(),
        )
        asr_st = asr_service.status()
        gui_st = gui_grounder.status()
        return {
            "ok": bool(llm_res["ok"] and ocr_st["online"] and asr_st["ready_on_disk"]),
            "target": "all",
            "llm": llm_res,
            "ocr": {"ok": ocr_st["online"], "detail": ocr_st["engine"]},
            "asr": {"ok": bool(asr_st["ready_on_disk"]), "detail": asr_st["engine"]},
            "gui": {"ok": True, "detail": gui_st["engine"]},
        }

    raise HTTPException(status_code=400, detail=f"未知测试目标: {target}")


@app.post("/api/settings")
async def update_settings(request: Request, body: SettingsPatch):
    _check_http_auth(request)
    patch = body.model_dump(exclude_none=True)
    for k in (
        "local_llm_base_url",
        "local_llm_api_key",
        "local_llm_model",
        "local_ocr_url",
        "asr_base_url",
        "asr_api_key",
        "asr_model",
        "gui_base_url",
        "gui_api_key",
        "gui_model",
        "openai_base_url",
        "openai_api_key",
        "openai_model",
        "gemini_api_key",
        "gemini_model",
        "chrome_cdp_url",
        "workspace_roots",
    ):
        if k in patch and isinstance(patch[k], str):
            patch[k] = patch[k].strip().strip('"').strip("'").strip()
    for secret_k in ("local_llm_api_key", "asr_api_key", "gui_api_key", "openai_api_key", "gemini_api_key"):
        if secret_k in patch and patch[secret_k] == "__KEEP__":
            patch.pop(secret_k)
    config.update_runtime_overrides(patch)
    if "workspace_roots" in patch:
        workspace_index.refresh(force=True)
    return {"ok": True, "config": config.public_dict()}


@app.websocket("/ws/control")
async def ws_control(ws: WebSocket):
    if not _check_ws_auth(ws):
        await ws.close(code=4401)
        return
    await ws_hub.connect(ws)
    try:
        await ws.send_json({"type": "portal_status", "portal": portal_desktop.status()})
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")
            try:
                if mtype == "mouse_move":
                    portal_desktop.move_mouse_norm(msg["nx"], msg["ny"])
                elif mtype == "mouse_rel":
                    portal_desktop.move_mouse_rel(msg.get("dx", 0), msg.get("dy", 0))
                elif mtype == "mouse_down":
                    if "nx" in msg and "ny" in msg:
                        portal_desktop.move_mouse_norm(msg["nx"], msg["ny"])
                    portal_desktop.mouse_button(msg.get("button", "left"), True)
                elif mtype == "mouse_up":
                    portal_desktop.mouse_button(msg.get("button", "left"), False)
                elif mtype == "mouse_click":
                    portal_desktop.click_norm(
                        msg["nx"],
                        msg["ny"],
                        button=msg.get("button", "left"),
                        double=bool(msg.get("double", False)),
                    )
                elif mtype == "click_here":
                    portal_desktop.click_here(
                        button=msg.get("button", "left"),
                        double=bool(msg.get("double", False)),
                    )
                elif mtype == "scroll":
                    portal_desktop.scroll(msg.get("dx", 0), msg.get("dy", 0))
                elif mtype == "key_down":
                    portal_desktop.key_event(str(msg.get("key", "")), True)
                elif mtype == "key_up":
                    portal_desktop.key_event(str(msg.get("key", "")), False)
                elif mtype == "key_tap":
                    portal_desktop.tap_key(str(msg.get("key", "")))
                elif mtype == "hotkey":
                    keys = msg.get("keys") or []
                    portal_desktop.press_combo([str(k) for k in keys])
                elif mtype == "type_text":
                    portal_desktop.type_text(str(msg.get("text", "")))
                elif mtype == "paste_text":
                    portal_desktop.paste_text(
                        str(msg.get("text", "")),
                        terminal_mode=bool(msg.get("terminal", False)),
                        press_enter=bool(msg.get("press_enter", False)),
                    )
                elif mtype == "ping":
                    await ws.send_json({"type": "pong"})
            except Exception as exc:
                await ws.send_json({"type": "control_error", "error": str(exc)})
    except WebSocketDisconnect:
        ws_hub.disconnect(ws)
    except Exception:
        ws_hub.disconnect(ws)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=config.host, port=config.port)
