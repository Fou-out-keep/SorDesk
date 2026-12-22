from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
from typing import Any

import httpx
from PIL import Image

from .model_manager import model_manager

logger = logging.getLogger("recommend.grounder")

# Official Tongyi-MAI/MAI-UI grounding system prompt & 0..999 coordinate scale
MAI_SCALE_FACTOR = 999.0
MAI_GROUNDING_SYS_PROMPT = """You are a GUI grounding agent.
## Task
Given a screenshot and the user's grounding instruction. Your task is to accurately locate a UI element based on the user's instructions.
First, you should carefully examine the screenshot and analyze the user's instructions, translate the user's instruction into an effective reasoning process, and then provide the final coordinate.
## Output Format
Return a json object with a reasoning process in <grounding_think></grounding_think> tags, a [x,y] format coordinate within <answer></answer> XML tags:
<grounding_think>...</grounding_think>
<answer>
{"coordinate": [x,y]}
</answer>""".strip()


def parse_mai_coordinate(raw_text: str) -> tuple[float, float, str] | None:
    """
    Parse MAI-UI-8B grounding response into normalized (nx, ny) in [0.0, 1.0] plus reasoning.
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


class GuiGrounder:
    """
    Dedicated high-precision GUI icon & small-target locator backed by Tongyi MAI-UI-8B (GGUF).
    Supports 2-stage Zoom-In refinement for dense desktop toolbars (VSCode, tray icons, Chrome).
    """

    def __init__(self) -> None:
        self._http = httpx.AsyncClient(timeout=45.0, trust_env=False)

    async def _query_mai(self, base_url: str, jpeg_bytes: bytes, target_desc: str) -> tuple[float, float, str]:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": "MAI-UI-8B",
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
            "max_tokens": 384,
            "stream": False,
        }
        r = await self._http.post(f"{base_url}/v1/chat/completions", json=payload)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        parsed = parse_mai_coordinate(content)
        if not parsed:
            raise RuntimeError(f"MAI-UI-8B 未返回有效坐标: {content[:200]}")
        (nx, ny), think = parsed
        return nx, ny, think

    async def locate(
        self,
        screenshot_jpeg: bytes,
        target_desc: str,
        zoom_in: bool = True,
        zoom_crop_ratio: float = 0.42,
    ) -> dict[str, Any]:
        """
        Locate `target_desc` on `screenshot_jpeg`.
        Returns {"x_norm_1000": int, "y_norm_1000": int, "nx": float, "ny": float,
                 "px": int, "py": int, "stage": str, "latency_ms": int, "think": str}.
        """
        t0 = time.time()
        base_url = await model_manager.ensure_started("mai_ui")
        model_manager.touch("mai_ui")

        with Image.open(io.BytesIO(screenshot_jpeg)) as full_img:
            orig_w, orig_h = full_img.size
            # Stage 1: Full-screen coarse grounding
            stage1_bytes = _encode_jpeg(full_img, max_width=1280, quality=82)
            nx1, ny1, think1 = await self._query_mai(base_url, stage1_bytes, target_desc)

            final_nx, final_ny = nx1, ny1
            final_think = think1
            stage = "full"

            # Stage 2: High-res local Zoom-In refinement for dense desktop icons
            if zoom_in and orig_w >= 1000:
                try:
                    crop_w = max(320, int(orig_w * zoom_crop_ratio))
                    crop_h = max(240, int(orig_h * zoom_crop_ratio))
                    cx_px = int(nx1 * orig_w)
                    cy_px = int(ny1 * orig_h)
                    x0 = max(0, min(orig_w - crop_w, cx_px - crop_w // 2))
                    y0 = max(0, min(orig_h - crop_h, cy_px - crop_h // 2))
                    roi = full_img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
                    roi_bytes = _encode_jpeg(roi, max_width=1024, quality=88)
                    rx, ry, think2 = await self._query_mai(base_url, roi_bytes, target_desc)
                    final_nx = max(0.0, min(1.0, (x0 + rx * crop_w) / float(orig_w)))
                    final_ny = max(0.0, min(1.0, (y0 + ry * crop_h) / float(orig_h)))
                    if think2:
                        final_think = think2
                    stage = "zoom_in"
                except Exception as exc:
                    logger.warning("MAI-UI-8B zoom-in refinement skipped: %s", exc)

        model_manager.touch("mai_ui")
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
            "model": "MAI-UI-8B",
        }


gui_grounder = GuiGrounder()
