from __future__ import annotations

import asyncio
import base64
import io
import logging
import threading
import time
from typing import Any

import httpx
import numpy as np
from PIL import Image

from .config import config

logger = logging.getLogger("recommend.ocr")


class UniversalOCRService:
    """
    Recommend v2.2 Zero-Dependency Universal OCR Service:
      - `ocr_mode == "auto"` (default):
          1. If an external sidecar OCR endpoint (`config.local_ocr_url`, e.g. KllmQ :8002) is configured
             AND reachable, uses it transparently.
          2. Otherwise seamlessly uses built-in CPU `RapidOCR` (PP-OCRv4 ONNX, ~15MB bundled, 0% GPU,
             ZERO external dependencies!) so ANY machine works out of the box without KllmQ.
      - `ocr_mode == "builtin"`: always uses built-in CPU `RapidOCR`.
      - `ocr_mode == "external"`: only uses `config.local_ocr_url`.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rapid = None
        self._rapid_err: str = ""
        self._http = httpx.AsyncClient(
            timeout=6.0,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
        )
        self._cache_seq: int = -1
        self._cache_items: list[tuple[int, int, str]] = []
        self._ext_down_until: float = 0.0
        self._last_engine: str = "rapidocr-builtin"

    def _rapid_available(self) -> bool:
        try:
            import rapidocr_onnxruntime  # noqa: F401
            return True
        except Exception:
            return False

    def _ensure_rapid(self):
        with self._lock:
            if self._rapid is not None:
                return self._rapid
            from rapidocr_onnxruntime import RapidOCR

            logger.info("Loading built-in CPU RapidOCR (PP-OCRv4 ONNX, 0%% GPU, use_cls=False)...")
            self._rapid = RapidOCR(det_use_cuda=False, use_cls=False, intra_op_num_threads=8)
            self._rapid_err = ""
            return self._rapid

    def _scan_builtin_sync(self, jpeg_bytes: bytes, max_width: int = 1280) -> list[tuple[int, int, str]]:
        engine = self._ensure_rapid()
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            orig_w, orig_h = rgb.size
            if orig_w > max_width:
                nh = max(1, int(round(orig_h * (max_width / float(orig_w)))))
                rgb = rgb.resize((max_width, nh), Image.Resampling.BILINEAR)
            w, h = rgb.size
            arr = np.array(rgb)

        result, _ = engine(arr, use_det=True, use_cls=False, use_rec=True)
        out: list[tuple[int, int, str]] = []
        if not result:
            return out
        for row in result:
            if not row or len(row) < 2:
                continue
            poly, txt = row[0], str(row[1] or "").strip()
            if not txt or not poly:
                continue
            try:
                xs = [float(pt[0]) for pt in poly]
                ys = [float(pt[1]) for pt in poly]
                cx = sum(xs) / len(xs)
                cy = sum(ys) / len(ys)
                nx = max(0, min(1000, int(round(cx * 1000.0 / max(1, w)))))
                ny = max(0, min(1000, int(round(cy * 1000.0 / max(1, h)))))
                out.append((nx, ny, txt))
            except Exception:
                continue
        return out

    async def _scan_external(
        self,
        jpeg_bytes: bytes,
        width: int,
        height: int,
    ) -> list[tuple[int, int, str]] | None:
        url = (config.local_ocr_url or "").strip().rstrip("/")
        if not url:
            return None
        now = time.time()
        if now < self._ext_down_until:
            return None
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        try:
            r = await self._http.post(
                f"{url}/v1/ocr",
                json={"image": f"data:image/jpeg;base64,{b64}"},
                timeout=5.0,
            )
            if r.status_code != 200:
                self._ext_down_until = now + 30.0
                return None
            data = r.json()
            w = int(data.get("width") or width or 1280)
            h = int(data.get("height") or height or 720)
            items = data.get("lines") or data.get("boxes") or data.get("results") or data.get("items") or []
            out: list[tuple[int, int, str]] = []
            for it in items:
                txt = str(it.get("text") or it.get("label") or "").strip()
                if not txt:
                    continue
                box = it.get("box") or it.get("bbox") or it.get("poly")
                if isinstance(box, list) and len(box) >= 4:
                    if isinstance(box[0], (list, tuple)):
                        xs = [pt[0] for pt in box]
                        ys = [pt[1] for pt in box]
                        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
                    else:
                        cx = (box[0] + box[2]) / 2.0
                        cy = (box[1] + box[3]) / 2.0
                    nx = max(0, min(1000, int(round(cx * 1000.0 / max(1, w)))))
                    ny = max(0, min(1000, int(round(cy * 1000.0 / max(1, h)))))
                    out.append((nx, ny, txt))
            self._last_engine = "external-ocr"
            return out
        except Exception:
            self._ext_down_until = now + 30.0
            return None

    async def scan_items(
        self,
        jpeg_bytes: bytes,
        width: int = 1280,
        height: int = 720,
        frame_seq: int | None = None,
    ) -> list[tuple[int, int, str]]:
        """Return list of (nx_0_1000, ny_0_1000, text) with per-frame caching and zero-dependency fallback."""
        if not jpeg_bytes:
            return []
        if frame_seq is not None and frame_seq > 0 and frame_seq == self._cache_seq and self._cache_items:
            return self._cache_items

        mode = (getattr(config, "ocr_mode", "auto") or "auto").strip().lower()
        out: list[tuple[int, int, str]] | None = None

        if mode in ("auto", "external"):
            out = await self._scan_external(jpeg_bytes, width, height)

        if out is None and mode in ("auto", "builtin"):
            try:
                out = await asyncio.to_thread(self._scan_builtin_sync, jpeg_bytes)
                self._last_engine = "rapidocr-ppocrv4-cpu"
            except Exception as exc:
                self._rapid_err = str(exc)
                logger.warning("Built-in RapidOCR failed: %s", exc)
                out = []

        final = out or []
        if frame_seq is not None and frame_seq > 0 and final:
            self._cache_seq = frame_seq
            self._cache_items = final
        return final

    async def check_external_health(self) -> bool:
        url = (config.local_ocr_url or "").strip().rstrip("/")
        if not url:
            return False
        try:
            r = await self._http.get(f"{url}/health", timeout=1.2)
            return r.status_code == 200
        except Exception:
            return False

    async def status(self) -> dict[str, Any]:
        mode = (getattr(config, "ocr_mode", "auto") or "auto").strip().lower()
        ext_ok = await self.check_external_health() if mode != "builtin" else False
        builtin_ready = self._rapid_available()
        if mode == "builtin":
            engine = "RapidOCR PP-OCRv4 (内置纯CPU · 零依赖)"
        elif ext_ok:
            engine = "PP-OCRv4 侧车 (含内置 RapidOCR 兜底)"
        elif builtin_ready:
            engine = "RapidOCR PP-OCRv4 (内置纯CPU · 零依赖)"
        else:
            engine = "未就绪"
        return {
            "online": ext_ok or builtin_ready,
            "mode": mode,
            "engine": engine,
            "external_online": ext_ok,
            "builtin_ready": builtin_ready,
            "builtin_loaded": self._rapid is not None,
            "last_engine": self._last_engine,
            "error": self._rapid_err,
        }


ocr_service = UniversalOCRService()
