from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import time
import urllib.parse
from typing import Any

import httpx
from PIL import Image

from .config import config

logger = logging.getLogger("recommend.grounder")

# Fast direct-coordinate prompt (eliminates ~55 wasted <grounding_think> tokens -> ~2.8x faster with 1-2px error!)
MAI_SCALE_FACTOR = 999.0
MAI_GROUNDING_SYS_PROMPT = (
    'You are a GUI grounding agent. Output ONLY the exact coordinate in JSON inside <answer> tags, '
    'with NO explanation and NO thinking:\n<answer>\n{"coordinate": [x,y]}\n</answer>'
)


def _is_local_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1") or host.startswith(("10.", "192.168.", "172.16.", "172.17.", "100."))


def _resolve_proxy() -> str | None:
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


def _chat_completions_url(base_url: str) -> str:
    b = base_url.strip().rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    if b.endswith("/v1") or re.search(r"/v\d+$", b):
        return f"{b}/chat/completions"
    return f"{b}/v1/chat/completions"


def parse_mai_coordinate(raw_text: str) -> tuple[tuple[float, float], str] | None:
    """
    Parse GUI grounding response into normalized (nx, ny) in [0.0, 1.0] plus reasoning.
    Supports official <answer>{"coordinate":[x,y]}</answer> (0..999) as well as fallback JSON/brackets.
    """
    text = (raw_text or "").strip()
    think = ""
    tm = re.search(r"<grounding_think>(.*?)</grounding_think>", text, flags=re.DOTALL)
    if tm:
        think = tm.group(1).strip()

    # 1) Official <answer> JSON block
    am = re.search(r"<answer>(.*?)</answer>", text, flags=re.DOTALL)
    if am:
        ans_body = am.group(1).strip()
        try:
            obj = json.loads(ans_body)
            coords = obj.get("coordinate") or obj.get("point") or obj.get("bbox")
            if isinstance(coords, list) and len(coords) >= 2:
                if len(coords) == 4:
                    cx = (float(coords[0]) + float(coords[2])) / 2.0
                    cy = (float(coords[1]) + float(coords[3])) / 2.0
                else:
                    cx, cy = float(coords[0]), float(coords[1])
                return _normalize_coord(cx, cy), think
        except Exception:
            pass

    # 2) Fallback: coordinate array anywhere in response
    cm = re.search(r'"coordinate"\s*:\s*\[\s*([0-9.]+)\s*,\s*([0-9.]+)\s*\]', text)
    if cm:
        nx, ny = _normalize_coord(float(cm.group(1)), float(cm.group(2)))
        return (nx, ny), think

    bm = re.search(r"\[\s*([0-9.]+)\s*,\s*([0-9.]+)\s*\]", text)
    if bm:
        nx, ny = _normalize_coord(float(bm.group(1)), float(bm.group(2)))
        return (nx, ny), think

    return None


def _normalize_coord(x: float, y: float) -> tuple[float, float]:
    if x <= 1.0 and y <= 1.0:
        return (max(0.0, min(1.0, x)), max(0.0, min(1.0, y)))
    return (
        max(0.0, min(1.0, x / MAI_SCALE_FACTOR)),
        max(0.0, min(1.0, y / MAI_SCALE_FACTOR)),
    )


def _encode_jpeg(img: Image.Image, max_width: int = 1280, quality: int = 84) -> bytes:
    w, h = img.size
    if w > max_width:
        new_h = max(1, int(round(h * (max_width / float(w)))))
        img = img.resize((max_width, new_h), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


_GLOBAL_CHROME_HINTS = (
    "dock",
    "任务栏",
    "顶栏",
    "状态栏",
    "系统托盘",
    "托盘",
    "桌面",
    "左上角",
    "右上角",
    "左下角",
    "右下角",
    "顶部栏",
    "左侧栏",
)


def _should_use_window_roi(target_desc: str, roi_norm: tuple[float, float, float, float] | None) -> bool:
    """Use active-window ROI crop when target is inside a non-fullscreen foreground window."""
    if not roi_norm or len(roi_norm) != 4:
        return False
    x0, y0, x1, y1 = roi_norm
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    # Skip if window is nearly fullscreen (>82% area, full frame already optimal) or tiny popup (<12%)
    if area < 0.12 or area > 0.82:
        return False
    low = (target_desc or "").lower()
    if any(k in low for k in _GLOBAL_CHROME_HINTS):
        return False
    return True


class GuiGrounder:
    """
    Recommend v2.3 Pure External-API GUI Icon Grounder (Zero Background GPU Process Spawning!):
      1. If external `config.gui_base_url` is configured -> calls OpenAI-compatible vision endpoint
         (self-hosted or cloud MAI-UI-8B / UI-TARS, with 2-stage Zoom-In refinement).
      2. If `config.gui_base_url` is left blank -> reports unavailable so the Primary VLM Brain
         uses its own vision coordinates directly.
    """

    def __init__(self) -> None:
        self._http_local = httpx.AsyncClient(timeout=45.0, trust_env=False)
        self._http_cloud: httpx.AsyncClient | None = None
        self._http_cloud_proxy: str | None = None

    def _get_client(self, url: str) -> httpx.AsyncClient:
        if _is_local_host(url):
            return self._http_local
        proxy = _resolve_proxy()
        if self._http_cloud is None or self._http_cloud.is_closed or self._http_cloud_proxy != proxy:
            self._http_cloud_proxy = proxy
            self._http_cloud = httpx.AsyncClient(timeout=45.0, trust_env=False, proxy=proxy)
        return self._http_cloud

    def is_available(self) -> bool:
        eff_url, _, _, _ = config.resolved_gui_endpoint()
        return bool(eff_url)

    def status(self) -> dict[str, Any]:
        eff_url, _, eff_model, reused_primary = config.resolved_gui_endpoint()
        if eff_url:
            mode = "primary_gateway" if reused_primary else "external"
            suffix = "复用主大脑网关" if reused_primary else "外部定位 API"
            engine = f"{eff_model or 'MAI-UI-8B'} ({suffix})"
        else:
            mode = "main_brain_fallback"
            engine = "未配置专用定位（自动由主大脑看图定位）"
        return {
            "available": bool(eff_url),
            "mode": mode,
            "engine": engine,
            "external_configured": bool(eff_url),
            "reused_primary_gateway": reused_primary,
            "external_base_url": eff_url,
            "model": eff_model,
        }

    async def _query_endpoint(
        self,
        endpoint_url: str,
        api_key: str,
        model_name: str,
        jpeg_bytes: bytes,
        target_desc: str,
    ) -> tuple[float, float, str]:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": MAI_GROUNDING_SYS_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": target_desc},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
            "temperature": 0.0,
            "max_tokens": 64,
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        client = self._get_client(endpoint_url)
        r = await client.post(endpoint_url, headers=headers, json=payload)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        parsed = parse_mai_coordinate(content)
        if not parsed:
            raise RuntimeError(f"图标定位模型 ({model_name}) 未返回有效坐标: {content[:200]}")
        (nx, ny), think = parsed
        return nx, ny, think

    async def locate(
        self,
        screenshot_jpeg: bytes,
        target_desc: str,
        zoom_in: bool = False,
        zoom_crop_ratio: float = 0.42,
        roi_norm: tuple[float, float, float, float] | None = None,
    ) -> dict[str, Any]:
        """Locate `target_desc` on `screenshot_jpeg` via configured external GUI grounding API."""
        t0 = time.time()
        ext_url, api_key, model_name, _ = config.resolved_gui_endpoint()
        if not ext_url:
            raise RuntimeError("未配置外部图标定位 API，请改用主大脑视觉坐标")

        endpoint_url = _chat_completions_url(ext_url)
        model_name = model_name or "MAI-UI-8B"

        with Image.open(io.BytesIO(screenshot_jpeg)) as full_img:
            orig_w, orig_h = full_img.size

            use_roi = _should_use_window_roi(target_desc, roi_norm)
            if use_roi and roi_norm is not None:
                rx0, ry0, rx1, ry1 = roi_norm
                # Add subtle 2% margin so window titlebar/border icons are never clipped
                px0 = max(0, int((rx0 - 0.02) * orig_w))
                py0 = max(0, int((ry0 - 0.02) * orig_h))
                px1 = min(orig_w, int((rx1 + 0.02) * orig_w))
                py1 = min(orig_h, int((ry1 + 0.02) * orig_h))
                win_crop = full_img.crop((px0, py0, px1, py1))
                stage1_bytes = _encode_jpeg(win_crop, max_width=960, quality=82)
                rx_loc, ry_loc, think1 = await self._query_endpoint(
                    endpoint_url, api_key, model_name, stage1_bytes, target_desc
                )
                nx1 = max(0.0, min(1.0, (px0 + rx_loc * max(1, px1 - px0)) / float(orig_w)))
                ny1 = max(0.0, min(1.0, (py0 + ry_loc * max(1, py1 - py0)) / float(orig_h)))
                stage = "window_roi"
            else:
                stage1_bytes = _encode_jpeg(full_img, max_width=960, quality=80)
                nx1, ny1, think1 = await self._query_endpoint(
                    endpoint_url, api_key, model_name, stage1_bytes, target_desc
                )
                stage = "full"

            final_nx, final_ny = nx1, ny1
            final_think = think1

            if zoom_in and orig_w >= 1000:
                try:
                    crop_w = max(320, int(orig_w * zoom_crop_ratio))
                    crop_h = max(240, int(orig_h * zoom_crop_ratio))
                    cx_px = int(nx1 * orig_w)
                    cy_px = int(ny1 * orig_h)
                    x0 = max(0, min(orig_w - crop_w, cx_px - crop_w // 2))
                    y0 = max(0, min(orig_h - crop_h, cy_px - crop_h // 2))
                    roi = full_img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
                    roi_bytes = _encode_jpeg(roi, max_width=768, quality=84)
                    rx, ry, think2 = await self._query_endpoint(endpoint_url, api_key, model_name, roi_bytes, target_desc)
                    final_nx = max(0.0, min(1.0, (x0 + rx * crop_w) / float(orig_w)))
                    final_ny = max(0.0, min(1.0, (y0 + ry * crop_h) / float(orig_h)))
                    if think2:
                        final_think = think2
                    stage = f"{stage}+zoom_in" if stage != "full" else "zoom_in"
                except Exception as exc:
                    logger.warning("GUI zoom-in refinement skipped: %s", exc)

        elapsed_ms = int((time.time() - t0) * 1000)
        return {
            "nx": round(final_nx, 4),
            "ny": round(final_ny, 4),
            "x_norm_1000": int(round(final_nx * 1000)),
            "y_norm_1000": int(round(final_ny * 1000)),
            "px": int(round(final_nx * orig_w)),
            "py": int(round(final_ny * orig_h)),
            "stage": stage,
            "latency_ms": elapsed_ms,
            "think": final_think[:200],
            "model": model_name,
        }


gui_grounder = GuiGrounder()
