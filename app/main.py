from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .asr_service import asr_service
from .browser_ctl import chrome_ctl
from .config import ROOT_DIR, config
from .gui_grounder import gui_grounder
from .llm_router import _cloud_proxy, _is_local_or_lan_url, orchestrator
from .model_manager import model_manager
from .ocr_service import ocr_service
from .omni_front_brain import is_barge_in_stop_phrase, omni_front_brain
from .portal_desktop import portal_desktop
from .system_ctl import open_app
from .tts_service import tts_service
from .tunnel_ctl import tunnel_mgr
from .turn_detector import StreamingTurnTracker, turn_detector_status
from .workspace_index import workspace_index

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("recommend.main")

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="Recommend AI Remote & Voice Control Hub", version="2.2.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


_portal_watchdog_task: asyncio.Task | None = None


async def _portal_watchdog() -> None:
    """Auto-recover Wayland Portal seamlessly after GNOME screen lock/unlock."""
    while True:
        await asyncio.sleep(15.0)
        try:
            st = portal_desktop.status()
            if st.get("state") in ("error", "idle") and st.get("has_restore_token"):
                # Only retry when GNOME lock screen is NOT active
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
                    res = await asyncio.to_thread(portal_desktop.start, False)
                    if res.get("active"):
                        logger.info("Wayland Portal auto-recovered after unlock (%dx%d)", res.get("width", 0), res.get("height", 0))
        except asyncio.CancelledError:
            break
        except Exception:
            pass


@app.on_event("startup")
async def _v2_startup() -> None:
    global _portal_watchdog_task
    model_manager.start_reaper()
    if _portal_watchdog_task is None or _portal_watchdog_task.done():
        _portal_watchdog_task = asyncio.create_task(_portal_watchdog())


@app.on_event("shutdown")
async def _v2_shutdown() -> None:
    global _portal_watchdog_task
    if _portal_watchdog_task and not _portal_watchdog_task.done():
        _portal_watchdog_task.cancel()
    await model_manager.stop_all()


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


import time
from collections import defaultdict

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
    """
    Only treat a request as passwordless local host access if:
      1) TCP peer is 127.0.0.1 / ::1
      2) NO reverse-proxy / tunnel forwarding headers are present (Tailscale Funnel/Serve, SSH tunnel, CF)
      3) Host header explicitly targets 127.0.0.1 or localhost
    """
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

    ts_ip = ""
    ts_dns = ""
    if shutil.which("tailscale"):
        try:
            r = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                ts_ip = r.stdout.strip().splitlines()[0]
            r2 = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=2)
            if r2.returncode == 0:
                import json

                st = json.loads(r2.stdout)
                ts_dns = (st.get("Self", {}).get("DNSName") or "").rstrip(".")
        except Exception:
            pass

    return {
        "lan_ip": lan_ip,
        "lan_url": f"http://{lan_ip}:{config.port}",
        "tailscale_installed": bool(shutil.which("tailscale")),
        "tailscale_ip": ts_ip,
        "tailscale_dns": ts_dns,
        "tailscale_url": f"https://{ts_dns}" if ts_dns else (f"http://{ts_ip}:{config.port}" if ts_ip else ""),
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


async def _check_local_ocr() -> dict[str, Any]:
    return await ocr_service.status()


# ---- Routes ----


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(str(STATIC_DIR / "manifest.webmanifest"), media_type="application/manifest+json")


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
        _check_local_ocr(),
        chrome_ctl.status(),
    )
    return {
        "portal": portal_desktop.status(),
        "local_llm": llm_st,
        "local_ocr": ocr_st,
        "chrome_cdp": cdp_st,
        "asr": asr_service.status(),
        "gui_grounder": gui_grounder.status(),
        "turn_detector": turn_detector_status(),
        "workspace": workspace_index.status(),
        "network": _detect_network_info(),
        "tunnel": tunnel_mgr.status(),
        "config": config.public_dict(),
        "history": orchestrator.history[:10],
    }


class PortalStartReq(BaseModel):
    force_reprompt: bool = False


@app.post("/api/portal/start")
async def start_portal(request: Request, body: PortalStartReq | None = None):
    _check_http_auth(request)
    force = bool(body.force_reprompt) if body else False
    st = await asyncio.to_thread(portal_desktop.start, force)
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


@app.on_event("startup")
async def _on_startup():
    # Auto-restore screen portal if a saved restore_token exists (zero click needed on GNOME 46)
    if (ROOT_DIR / "data" / "portal_restore_token.txt").exists():
        asyncio.create_task(asyncio.to_thread(portal_desktop.start, False))
    # Pre-warm universal workspace index & check ASR backends
    asyncio.create_task(asyncio.to_thread(asr_service.preload))
    # Pre-warm GPU Qwen3-ASR-1.7B in background (~1.5s) unless an external ASR URL overrides it
    if not (config.asr_base_url or "").strip() and config.asr_gpu_enabled and asr_service._gpu_weights_ready():
        async def _prewarm_gpu_asr():
            try:
                await model_manager.ensure_started("qwen3_asr")
            except Exception as exc:
                logger.warning("Background GPU Qwen3-ASR-1.7B prewarm skipped: %s", exc)
        asyncio.create_task(_prewarm_gpu_asr())


@app.on_event("shutdown")
async def _on_shutdown():
    tunnel_mgr.stop()


@app.post("/api/tunnel/start")
async def start_tunnel(request: Request):
    _check_http_auth(request)
    st = await asyncio.to_thread(tunnel_mgr.start, config.port)
    await ws_hub.broadcast({"type": "tunnel_status", "tunnel": st})
    return st


@app.post("/api/tunnel/stop")
async def stop_tunnel(request: Request):
    _check_http_auth(request)
    st = await asyncio.to_thread(tunnel_mgr.stop)
    await ws_hub.broadcast({"type": "tunnel_status", "tunnel": st})
    return st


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


@app.websocket("/ws/frames")
async def ws_frames(ws: WebSocket):
    """
    Zero-black-screen, zero-buffer-lag binary JPEG frame stream with strict 1-in-flight ACK.
    Client sends 'n' (next) after painting each frame onto <canvas>; server immediately pushes
    the freshest frame so latency never accumulates and <canvas> never blanks to black.
    """
    if not _check_ws_auth(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    try:
        st = portal_desktop.status()
        await ws.send_json({"type": "meta", "width": st["width"], "height": st["height"]})
        last_seq = -1
        while True:
            # Wait for client ACK ('n' or 'f' for force immediate frame)
            req = await ws.receive_text()
            if portal_desktop.state != "active":
                await asyncio.sleep(0.25)
                continue
            if last_seq == -1 or req == "f":
                jpeg, seq, _, _ = portal_desktop.get_latest_frame()
                if jpeg:
                    last_seq = seq
                    await ws.send_bytes(jpeg)
                    continue
            jpeg, seq = await asyncio.to_thread(portal_desktop.wait_next_frame, last_seq, 0.5)
            if jpeg:
                last_seq = seq
                await ws.send_bytes(jpeg)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


@app.websocket("/ws/video")
async def ws_video(ws: WebSocket):
    """Low-latency AMD 8060S h264_vaapi fragmented MP4 stream over WebSocket."""
    if not _check_ws_auth(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    try:
        # Wait up to 4s for portal + fMP4 init
        init_seg, mime, gop, seq = await asyncio.to_thread(portal_desktop.get_fmp4_bootstrap, 4.0)
        if not init_seg:
            await ws.send_json({"type": "fallback", "reason": "h264_unavailable"})
            await ws.close()
            return
        st = portal_desktop.status()
        await ws.send_json(
            {
                "type": "init",
                "mime": mime,
                "width": st["width"],
                "height": st["height"],
                "fps": st["fps"],
                "codec": st["h264_codec"],
            }
        )
        await ws.send_bytes(init_seg)
        for chunk in gop:
            await ws.send_bytes(chunk)

        last_seq = seq
        while True:
            if portal_desktop.state != "active":
                await asyncio.sleep(0.4)
                continue
            chunks, new_seq = await asyncio.to_thread(portal_desktop.wait_next_fmp4, last_seq, 1.0)
            if chunks:
                last_seq = new_seq
                for chunk in chunks:
                    await ws.send_bytes(chunk)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


@app.get("/api/stream.mjpeg")
async def stream_mjpeg(request: Request):
    _check_http_auth(request)

    async def frame_generator():
        last_seq = -1
        while True:
            if await request.is_disconnected():
                break
            if portal_desktop.state != "active":
                await asyncio.sleep(0.5)
                continue
            if last_seq == -1:
                jpeg, seq, _, _ = portal_desktop.get_latest_frame()
                if jpeg:
                    last_seq = seq
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                        + jpeg
                        + b"\r\n"
                    )
                    continue
            jpeg, seq = await asyncio.to_thread(portal_desktop.wait_next_frame, last_seq, 1.0)
            if jpeg:
                last_seq = seq
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                    + jpeg
                    + b"\r\n"
                )

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"},
    )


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


class TtsReq(BaseModel):
    text: str


@app.post("/api/tts/synthesize")
async def synthesize_tts(request: Request, body: TtsReq):
    _check_http_auth(request)
    txt = body.text.strip()
    if not txt:
        raise HTTPException(status_code=400, detail="文本不能为空")
    pcm = await asyncio.to_thread(tts_service.synthesize_clause_pcm16, txt)
    return Response(content=pcm, media_type="application/octet-stream", headers={"X-Sample-Rate": "16000"})


@app.get("/api/v2/status")
async def v2_status(request: Request):
    _check_http_auth(request)
    return {
        "version": "2.2.0",
        "models": await model_manager.status(),
        "ocr": await ocr_service.status(),
        "asr": asr_service.status(),
        "gui_grounder": gui_grounder.status(),
        "workspace": workspace_index.status(),
        "turn_detector": turn_detector_status(),
        "tts": tts_service.status(),
        "omni_front": omni_front_brain.status(),
        "features": {
            "ocr_mode": config.ocr_mode,
            "asr_gpu_enabled": config.asr_gpu_enabled,
            "asr_external_configured": bool((config.asr_base_url or "").strip()),
            "gui_external_configured": bool((config.gui_base_url or "").strip()),
            "omni_front_mode": config.omni_front_mode,
            "short_thinking_enabled": config.short_thinking_enabled,
            "mai_ui_enabled": config.mai_ui_enabled,
            "tts_enabled": config.tts_enabled,
            "cloud_realtime_enabled": config.cloud_realtime_enabled,
        },
    }


@app.post("/api/v2/model/{name}/start")
async def v2_model_start(request: Request, name: str):
    _check_http_auth(request)
    try:
        url = await model_manager.ensure_started(name)
        return {"ok": True, "name": name, "url": url}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/v2/model/{name}/stop")
async def v2_model_stop(request: Request, name: str):
    _check_http_auth(request)
    await model_manager.stop(name)
    return {"ok": True, "name": name}


@app.websocket("/ws/voice_stream")
async def ws_voice_stream(ws: WebSocket):
    """
    Recommend v2.0 Full-Duplex Bidirectional Streaming Voice WebSocket:
      - Uplink: 16kHz mono PCM16 frames (base64) -> Silero VAD v5 + Pipecat Smart Turn v3.2
      - Barge-in: sustained human voice immediately stops streaming TTS & notifies phone AudioTrack.flush()
      - Fast Brain: MiniCPM-o 4.5 (duplex mode) or Qwen3-ASR + Qwen4 short-thinking (modular mode)
      - Downlink: streaming 16kHz PCM16 200ms TTS chunks (Kokoro v1.1 / Qwen3-TTS, 0% GPU) + status/clarify events
    """
    if not _check_ws_auth(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    tracker = StreamingTurnTracker()
    tts_cancel = asyncio.Event()
    tts_task: asyncio.Task | None = None
    turn_cancel = asyncio.Event()
    stream_mode = config.omni_front_mode or "precision"  # precision | duplex | modular | cloud_realtime
    brain_mode = config.default_brain_mode or "local"

    async def safe_send(obj: dict[str, Any]) -> None:
        try:
            await ws.send_json(obj)
        except Exception:
            pass

    async def stop_tts(notify: bool = True) -> None:
        nonlocal tts_task
        tts_cancel.set()
        if tts_task and not tts_task.done():
            tts_task.cancel()
            try:
                await tts_task
            except BaseException:
                pass
        tts_task = None
        if notify:
            await safe_send({"type": "tts_stop"})

    async def speak_streaming(text: str) -> None:
        nonlocal tts_task
        if not config.tts_enabled or not text.strip():
            return
        await stop_tts(notify=False)
        tts_cancel.clear()

        async def _run_tts():
            try:
                async for seq, chunk in tts_service.stream_pcm16(text, cancel_event=tts_cancel):
                    await safe_send(
                        {
                            "type": "tts_chunk",
                            "seq": seq,
                            "sr": 16000,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                if not tts_cancel.is_set():
                    await safe_send({"type": "tts_done"})
            except asyncio.CancelledError:
                pass

        tts_task = asyncio.create_task(_run_tts())

    async def handle_complete_utterance(audio_f32: np.ndarray, turn_info: dict[str, Any] | None) -> None:
        turn_cancel.clear()
        await safe_send({"type": "turn_end", "turn_info": turn_info or {}})
        jpeg, _, _, _ = portal_desktop.get_latest_frame()
        live_kw = await orchestrator.get_live_screen_keywords()
        recent_ctx = orchestrator.recent_context_summary(max_turns=5)
        decision = await omni_front_brain.process_turn(
            audio_f32,
            screenshot_jpeg=jpeg,
            screen_keywords=live_kw,
            recent_context=recent_ctx,
            mode=stream_mode,
            cancel_event=turn_cancel,
        )
        kind = decision.get("kind", "empty")
        spoken = str(decision.get("spoken_reply") or "").strip()
        transcript = str(decision.get("transcript") or decision.get("task_instruction") or "").strip()

        if kind == "empty":
            orchestrator.resume_after_barge_in()
            await safe_send({"type": "transcript", "text": ""})
            return

        if kind == "interrupt":
            await stop_tts(notify=False)
            orchestrator.stop_current()
            await safe_send({"type": "task_stopped", "stopped": True})
            if config.tts_enabled and spoken:
                await speak_streaming(spoken)
            return

        if transcript:
            await safe_send({"type": "transcript", "text": transcript, "engine": decision.get("engine", "")})

        if kind == "direct_reply":
            orchestrator.resume_after_barge_in()
            await safe_send(
                {
                    "type": "task_done",
                    "evt_id": f"omni_{int(time.time() * 1000)}",
                    "ok": True,
                    "reply": spoken,
                    "brain": decision.get("engine", "MiniCPM-o 4.5"),
                }
            )
            if config.tts_enabled and spoken:
                await speak_streaming(spoken)
            return

        # kind == 'dispatch': dispatch verbatim instruction to Slow Brain (Qwen4-35B) asynchronously!
        inst = str(decision.get("task_instruction") or transcript).strip()
        if orchestrator.has_pending_clarify() and inst:
            orchestrator.resume_after_barge_in()
            orchestrator.resolve_clarify(inst)
            return
        if config.tts_enabled and spoken:
            await speak_streaming(spoken)

        effective_brain = str(decision.get("prefer_brain") or brain_mode)
        orchestrator.stop_current()

        async def _emit_both(evt: dict[str, Any]) -> None:
            await ws_hub.broadcast(evt)
            await safe_send(evt)
            etype = evt.get("type")
            if etype == "task_done":
                reply_txt = str(evt.get("reply") or "").strip()
                if reply_txt:
                    omni_front_brain.record_slow_brain_outcome(inst, reply_txt)
                    if config.tts_enabled:
                        await speak_streaming(reply_txt)
            elif etype == "ask_user":
                q_txt = str(evt.get("question") or "").strip()
                if config.tts_enabled and q_txt:
                    await speak_streaming(q_txt)

        async def _bg():
            await orchestrator.run_instruction(inst, effective_brain, _emit_both, include_screen=True)

        orchestrator._active_task = asyncio.create_task(_bg())

    utterance_task: asyncio.Task | None = None
    feed_lock = asyncio.Lock()
    try:
        await safe_send({"type": "voice_stream_ready", "turn_detector": turn_detector_status(), "tts": tts_service.status()})
        while True:
            msg = await ws.receive_json()
            op = str(msg.get("op") or "").strip()

            if op == "stream_start":
                stream_mode = str(msg.get("mode") or config.omni_front_mode or "precision")
                brain_mode = str(msg.get("brain_mode") or config.default_brain_mode or "local")
                tracker.reset()
                orchestrator.resume_after_barge_in()
                await stop_tts(notify=False)
                await safe_send({"type": "stream_started", "mode": stream_mode, "brain_mode": brain_mode})

            elif op == "pcm_frame":
                b64 = str(msg.get("data") or "")
                if not b64:
                    continue
                pcm_bytes = base64.b64decode(b64)
                # P0-4: Offload Silero VAD + Smart Turn v3.2 ONNX to worker thread (never stalls asyncio event loop!)
                async with feed_lock:
                    ev = await asyncio.to_thread(tracker.feed_pcm16, pcm_bytes)
                if ev["barge_in"]:
                    turn_cancel.set()
                    # P0-4: Immediately freeze Slow Brain before next GUI click/type until speech intent is decoded!
                    orchestrator.pause_for_barge_in()
                    await stop_tts(notify=True)
                    await safe_send({"type": "barge_in_ack"})
                if ev["utterance_f32"] is not None:
                    if utterance_task and not utterance_task.done():
                        turn_cancel.set()
                        utterance_task.cancel()
                    utterance_task = asyncio.create_task(
                        handle_complete_utterance(ev["utterance_f32"], ev["turn_info"])
                    )

            elif op == "barge_in":
                turn_cancel.set()
                await stop_tts(notify=True)
                orchestrator.stop_current()
                tracker.reset()
                await safe_send({"type": "task_stopped", "stopped": True})

            elif op == "clarify_reply":
                ans = str(msg.get("answer") or "").strip()
                cid = str(msg.get("clarify_id") or "")
                if ans:
                    orchestrator.resume_after_barge_in()
                    orchestrator.resolve_clarify(ans, clarify_id=cid)

            elif op == "speak":
                txt = str(msg.get("text") or "").strip()
                if txt:
                    await speak_streaming(txt)

            elif op == "stream_stop":
                turn_cancel.set()
                if utterance_task and not utterance_task.done():
                    utterance_task.cancel()
                # Hanging up the voice call stops mic/TTS and unfreezes any already-dispatched task!
                orchestrator.resume_after_barge_in()
                await stop_tts(notify=True)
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
        await stop_tts(notify=False)
        if utterance_task and not utterance_task.done():
            utterance_task.cancel()


class SettingsPatch(BaseModel):
    local_llm_base_url: str | None = None
    local_llm_api_key: str | None = None
    local_llm_model: str | None = None
    ocr_mode: str | None = None
    local_ocr_url: str | None = None
    asr_base_url: str | None = None
    asr_api_key: str | None = None
    asr_model: str | None = None
    asr_protocol: str | None = None
    gui_base_url: str | None = None
    gui_api_key: str | None = None
    gui_model: str | None = None
    mai_ui_enabled: bool | None = None
    openai_base_url: str | None = None
    openai_api_key: str | None = None
    openai_model: str | None = None
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    default_brain_mode: str | None = None
    chrome_cdp_url: str | None = None
    asr_language: str | None = None
    asr_gpu_enabled: bool | None = None
    workspace_roots: str | None = None
    omni_front_mode: str | None = None
    tts_enabled: bool | None = None
    stream_fps: int | None = None
    stream_quality: int | None = None


@app.get("/api/providers/presets")
async def get_provider_presets(request: Request):
    _check_http_auth(request)
    return {
        "llm": [
            {"id": "kllmq", "label": "本机 KllmQ", "base_url": "http://127.0.0.1:8731/v1", "model": "kllmq-qwen4-35b-a3b", "need_key": False},
            {"id": "ollama", "label": "Ollama (本地)", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5vl:7b", "need_key": False},
            {"id": "lmstudio", "label": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "model": "qwen2.5-vl-7b-instruct", "need_key": False},
            {"id": "dashscope", "label": "阿里云百炼 (Qwen-VL)", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-vl-max-latest", "need_key": True},
            {"id": "openai", "label": "OpenAI / 中转", "base_url": "https://api.openai.com/v1", "model": "gpt-4o", "need_key": True},
        ],
        "asr": [
            {"id": "builtin", "label": "内置保底 / 本机 GPU (留空)", "base_url": "", "model": "", "protocol": "auto"},
            {"id": "siliconflow", "label": "硅基流动 (SenseVoice)", "base_url": "https://api.siliconflow.cn/v1", "model": "FunAudioLLM/SenseVoiceSmall", "protocol": "openai_audio"},
            {"id": "openai_whisper", "label": "OpenAI Whisper", "base_url": "https://api.openai.com/v1", "model": "whisper-1", "protocol": "openai_audio"},
            {"id": "remote_qwen3", "label": "远端 Qwen3-ASR-1.7B", "base_url": "http://127.0.0.1:8006/v1", "model": "Qwen3-ASR-1.7B", "protocol": "chat_audio"},
        ],
        "gui": [
            {"id": "builtin", "label": "默认 (本机 MAI-UI 或主大脑)", "base_url": "", "model": "MAI-UI-8B"},
            {"id": "remote_mai", "label": "远端 MAI-UI-8B", "base_url": "http://127.0.0.1:8007/v1", "model": "MAI-UI-8B"},
        ],
    }


class TestConnReq(BaseModel):
    target: str = "llm"  # llm | asr | gui | ocr | all
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None


async def _probe_openai_endpoint(base_url: str, api_key: str, model: str, allow_chat_fallback: bool = True) -> dict[str, Any]:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "latency_ms": 0, "detail": "未填写接口地址 (Base URL)"}
    t0 = time.perf_counter()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    proxy = None if _is_local_or_lan_url(base) else _cloud_proxy()
    # Normalize root for /models vs /health check
    models_url = base[:-len("/chat/completions")] + "/models" if base.endswith("/chat/completions") else (f"{base}/models" if base.endswith("/v1") or "/v1" in base else f"{base}/v1/models")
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
            # Some providers don't implement /models -> fallback to minimal chat ping if allowed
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
        base = (body.base_url if body.base_url is not None else config.asr_base_url).strip()
        key = body.api_key if (body.api_key is not None and body.api_key != "") else config.asr_api_key
        model = (body.model if body.model is not None else config.asr_model).strip()
        if base:
            res = await _probe_openai_endpoint(base, key, model, allow_chat_fallback=False)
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
        base = (body.base_url if body.base_url is not None else config.gui_base_url).strip()
        key = body.api_key if (body.api_key is not None and body.api_key != "") else config.gui_api_key
        model = (body.model if body.model is not None else config.gui_model).strip()
        if base:
            res = await _probe_openai_endpoint(base, key, model, allow_chat_fallback=False)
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
    # Strip accidental whitespace or surrounding quotes when users paste keys/models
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

    uvicorn.run("app.main:app", host=config.host, port=config.port, log_level="info")
