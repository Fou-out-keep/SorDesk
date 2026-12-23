from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import wave
from typing import Any

import numpy as np

from .asr_service import asr_service
from .config import config

logger = logging.getLogger("recommend.omni")

_STOP_PHRASE_RE = re.compile(
    r"^(停|停下|停止|别点了|别点|先别|不要点|取消|算了|等等|暂停|打住|stop|cancel)[，。！？!.\s]*$",
    flags=re.IGNORECASE,
)


def is_barge_in_stop_phrase(text: str) -> bool:
    return bool(_STOP_PHRASE_RE.match((text or "").strip()))


def parse_omni_front_reply(raw_text: str) -> dict[str, Any]:
    """Parse structured fast-front reply into empty / interrupt / dispatch / direct_reply."""
    text = (raw_text or "").strip()
    if not text or "[EMPTY]" in text.upper():
        return {"kind": "empty", "spoken_reply": "", "task_instruction": ""}
    if "[INTERRUPT]" in text or is_barge_in_stop_phrase(text):
        return {"kind": "interrupt", "spoken_reply": "好的，已停止。", "task_instruction": ""}

    m = re.search(r"\[DISPATCH\s*:\s*(.+?)\]", text, flags=re.DOTALL)
    if m:
        inst = m.group(1).strip()
        spoken = re.sub(r"\[DISPATCH\s*:.*?\]", "", text, flags=re.DOTALL).strip()
        if not spoken:
            spoken = "好的，马上处理。"
        return {"kind": "dispatch", "spoken_reply": spoken, "task_instruction": inst}

    return {"kind": "direct_reply", "spoken_reply": text, "task_instruction": ""}


def _encode_wav_16k_bytes(samples_f32: np.ndarray) -> bytes:
    pcm = (np.clip(samples_f32, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


class OmniFrontBrain:
    """
    Recommend v2.3 Hands-Free Precision Voice Router (Zero Background GPU Spawning):
      Silero VAD v5 + Smart Turn v3.2 -> Configured External ASR API (or built-in CPU SenseVoice-Small)
      -> Instant voice barge-in stop check -> 100% verbatim dispatch to Primary VLM Brain!
    """

    def __init__(self) -> None:
        self._pending_slow_notes: list[str] = []

    def record_slow_brain_outcome(self, instruction: str, reply: str) -> None:
        inst = (instruction or "").strip()[:80]
        rep = (reply or "").strip()[:140]
        if not rep:
            return
        note = f"后台刚完成「{inst}」→ {rep}" if inst else f"后台结果：{rep}"
        self._pending_slow_notes.append(note)
        if len(self._pending_slow_notes) > 3:
            self._pending_slow_notes = self._pending_slow_notes[-3:]

    async def reset_session(self) -> None:
        self._pending_slow_notes.clear()

    async def process_turn_precision(
        self,
        audio_f32_16k: np.ndarray,
        screen_keywords: str = "",
        recent_context: str = "",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        wav_bytes = _encode_wav_16k_bytes(audio_f32_16k)
        tr = await asr_service.transcribe_bytes_async(
            wav_bytes,
            ".wav",
            recent_context=recent_context,
            screen_keywords=screen_keywords,
        )
        text = str(tr.get("text") or "").strip()
        latency_ms = int((time.perf_counter() - t0) * 1000)
        engine = str(tr.get("engine") or tr.get("model") or "sensevoice-small")
        if not text:
            return {
                "kind": "empty",
                "spoken_reply": "",
                "task_instruction": "",
                "transcript": "",
                "engine": engine,
                "latency_ms": latency_ms,
            }
        if is_barge_in_stop_phrase(text):
            return {
                "kind": "interrupt",
                "spoken_reply": "",
                "task_instruction": "",
                "transcript": text,
                "engine": engine,
                "latency_ms": latency_ms,
            }
        return {
            "kind": "dispatch",
            "spoken_reply": "",
            "task_instruction": text,
            "transcript": text,
            "engine": engine,
            "latency_ms": latency_ms,
        }

    async def process_turn(
        self,
        audio_f32_16k: np.ndarray,
        screenshot_jpeg: bytes | None = None,
        screen_keywords: str = "",
        recent_context: str = "",
        mode: str = "precision",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        del screenshot_jpeg, cancel_event
        if mode == "cloud_realtime" and config.cloud_realtime_enabled and config.openai_api_key:
            res = await self.process_turn_precision(
                audio_f32_16k,
                screen_keywords=screen_keywords,
                recent_context=recent_context,
            )
            res["prefer_brain"] = "openai"
            return res
        return await self.process_turn_precision(
            audio_f32_16k,
            screen_keywords=screen_keywords,
            recent_context=recent_context,
        )

    def status(self) -> dict[str, Any]:
        return {
            "mode": "precision",
            "default_mode": config.omni_front_mode or "precision",
            "cloud_realtime_enabled": config.cloud_realtime_enabled,
        }


omni_front_brain = OmniFrontBrain()
