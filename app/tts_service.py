from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import numpy as np

from .config import MODELS_DIR

logger = logging.getLogger("recommend.tts")

KOKORO_DIR = MODELS_DIR / "tts" / "kokoro-multi-lang-v1_1"
OUT_SAMPLE_RATE = 16000
CHUNK_MS = 200
CHUNK_SAMPLES = OUT_SAMPLE_RATE * CHUNK_MS // 1000  # 3200 samples = 6400 bytes PCM16

_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？；\n.!?;])\s*")


def split_tts_clauses(text: str) -> list[str]:
    """Split reply into natural short clauses so the first audio packet plays in < 150ms."""
    cleaned = re.sub(r"[`*_#\[\]]+", "", (text or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return []
    raw_parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(cleaned) if p.strip()]
    merged: list[str] = []
    for part in raw_parts:
        # Merge ultra-short fragments (< 5 chars) into previous clause for smooth prosody
        if merged and len(part) < 5 and len(merged[-1]) < 24:
            merged[-1] += part
        else:
            # Cap very long clauses at ~42 chars by splitting on Chinese comma
            if len(part) > 45 and "，" in part:
                sub = [s.strip() for s in part.split("，") if s.strip()]
                merged.extend(sub)
            else:
                merged.append(part)
    return merged


def _resample_f32(samples: np.ndarray, src_sr: int, dst_sr: int = OUT_SAMPLE_RATE) -> np.ndarray:
    if src_sr == dst_sr or samples.size == 0:
        return samples
    n_out = max(1, int(round(samples.size * (dst_sr / float(src_sr)))))
    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def f32_to_pcm16_bytes(samples: np.ndarray) -> bytes:
    clipped = np.clip(samples, -1.0, 1.0)
    return (clipped * 32767.0).astype("<i2").tobytes()


class StreamingTTSService:
    """
    Pure-CPU (0% GPU) streaming natural Chinese/English neural TTS.
    - Primary: sherpa-onnx Kokoro v1.1 (multi-lang zh/en, ~80-150ms first packet, RTF < 0.35 on CPU).
    - Optional external backend: QWEN3_TTS_URL (OpenAI-compatible /v1/audio/speech) if configured.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tts = None
        self._speaker_id = int(os.environ.get("TTS_SPEAKER_ID", "45"))  # zf_xiaoxiao natural Chinese
        self._speed = float(os.environ.get("TTS_SPEED", "1.12"))
        self._last_error = ""

    def _ensure_kokoro(self):
        with self._lock:
            if self._tts is not None:
                return self._tts
            if not (KOKORO_DIR / "model.onnx").exists():
                raise RuntimeError(f"未找到 Kokoro TTS 模型: {KOKORO_DIR}")
            import sherpa_onnx

            cfg = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                        model=str(KOKORO_DIR / "model.onnx"),
                        voices=str(KOKORO_DIR / "voices.bin"),
                        tokens=str(KOKORO_DIR / "tokens.txt"),
                        data_dir=str(KOKORO_DIR / "espeak-ng-data"),
                        dict_dir=str(KOKORO_DIR / "dict"),
                        lexicon=f"{KOKORO_DIR / 'lexicon-us-en.txt'},{KOKORO_DIR / 'lexicon-zh.txt'}",
                    ),
                    provider="cpu",
                    num_threads=4,
                ),
                rule_fsts=f"{KOKORO_DIR / 'phone-zh.fst'},{KOKORO_DIR / 'date-zh.fst'},{KOKORO_DIR / 'number-zh.fst'}",
            )
            self._tts = sherpa_onnx.OfflineTts(cfg)
            self._last_error = ""
            logger.info("Loaded Kokoro v1.1 CPU neural TTS (sid=%d, 0%% GPU)", self._speaker_id)
            return self._tts

    def status(self) -> dict[str, Any]:
        ext_url = os.environ.get("QWEN3_TTS_URL", "").strip()
        return {
            "ready": (KOKORO_DIR / "model.onnx").exists() or bool(ext_url),
            "loaded": self._tts is not None,
            "engine": "qwen3-tts-http" if ext_url else "kokoro-v1.1-zh-cpu (0% GPU)",
            "sample_rate": OUT_SAMPLE_RATE,
            "speaker_id": self._speaker_id,
            "error": self._last_error,
        }

    def synthesize_clause_pcm16(self, clause: str) -> bytes:
        ext_url = os.environ.get("QWEN3_TTS_URL", "").strip()
        if ext_url:
            try:
                with httpx.Client(trust_env=False, timeout=15.0) as c:
                    r = c.post(
                        f"{ext_url.rstrip('/')}/v1/audio/speech",
                        json={"model": "qwen3-tts-0.6b", "input": clause, "voice": "Vivian", "response_format": "pcm"},
                    )
                    if r.status_code == 200 and r.content:
                        return r.content
            except Exception as exc:
                logger.warning("External Qwen3-TTS failed (%s), falling back to local Kokoro CPU", exc)

        tts = self._ensure_kokoro()
        audio = tts.generate(clause, sid=self._speaker_id, speed=self._speed)
        samples = np.asarray(audio.samples, dtype=np.float32)
        resampled = _resample_f32(samples, int(audio.sample_rate), OUT_SAMPLE_RATE)
        return f32_to_pcm16_bytes(resampled)

    async def stream_pcm16(
        self,
        text: str,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[tuple[int, bytes]]:
        """
        Yield (seq_idx, pcm16_200ms_bytes) clauses streamingly.
        Stops immediately when `cancel_event` is set (barge-in interrupt).
        """
        clauses = split_tts_clauses(text)
        if not clauses:
            return
        seq = 0
        chunk_bytes = CHUNK_SAMPLES * 2
        for clause in clauses:
            if cancel_event and cancel_event.is_set():
                return
            try:
                pcm = await asyncio.to_thread(self.synthesize_clause_pcm16, clause)
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("TTS synthesis failed for clause '%s': %s", clause[:24], exc)
                return
            for off in range(0, len(pcm), chunk_bytes):
                if cancel_event and cancel_event.is_set():
                    return
                yield seq, pcm[off : off + chunk_bytes]
                seq += 1


tts_service = StreamingTTSService()
