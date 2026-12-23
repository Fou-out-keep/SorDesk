from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import numpy as np
from PIL import Image

from .asr_service import asr_service
from .config import DATA_DIR, config
from .model_manager import model_manager

logger = logging.getLogger("recommend.omni")

EventEmit = Callable[[dict[str, Any]], Awaitable[None]]

OMNI_SYSTEM_PROMPT = (
    "你是运行在用户桌面主机上的全双工语音桌面助手。你直接听用户原声并能看到实时屏幕。\n"
    "请严格按下面 4 种情况之一用简洁中文回复：\n"
    "0. 如果音频只有环境噪音、静音、呼吸声、敲击声或听不清用户说什么：只输出 `[EMPTY]`，严禁臆造任何指令或文件名！\n"
    "1. 如果用户只是闲聊、打招呼、或让你看屏幕回答问题：直接自然回答即可。\n"
    "2. 如果用户说“停下/别点/取消/算了/等等”：只输出 `[INTERRUPT]`。\n"
    "3. 如果用户明确要操作电脑（打开软件、打开指定文件夹/项目、点击图标、发消息、查文件、写代码等）：\n"
    "   在末尾附上 `[DISPATCH:保留所有文件夹名、英文项目名、路径和参数细节的完整指令]`。\n"
    "   严禁省略或吞掉用户说出的文件夹名、英文项目名、文件名或发消息对象！\n"
    "   如果指令缺少关键信息（如没说发给谁），直接自然反问一句，不要加 `[DISPATCH:...]`。"
)

_STOP_PHRASE_RE = re.compile(
    r"^(停|停下|停止|别点了|别点|先别|不要点|取消|算了|等等|暂停|打住|stop|cancel)[，。！？!.\s]*$",
    flags=re.IGNORECASE,
)


def is_barge_in_stop_phrase(text: str) -> bool:
    return bool(_STOP_PHRASE_RE.match((text or "").strip()))


def parse_omni_front_reply(raw_text: str) -> dict[str, Any]:
    """
    Parse Fast-Brain output into structured routing decision:
      - kind: 'empty' | 'interrupt' | 'dispatch' | 'direct_reply'
      - spoken_reply: natural Chinese reply for immediate TTS playback
      - task_instruction: clean corrected instruction for Slow Brain (Qwen4 + MAI-UI)
    """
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


def _write_wav_16k(path: Path, samples_f32: np.ndarray) -> None:
    path.write_bytes(_encode_wav_16k_bytes(samples_f32))


def _resize_for_omni(jpeg_bytes: bytes | None, max_width: int = 768, quality: int = 70) -> bytes | None:
    """P0-6: Downscale desktop screenshot to 768px for Fast Brain (cuts vision prefill from ~3.0s to <0.9s)."""
    if not jpeg_bytes:
        return None
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as im:
            im = im.convert("RGB")
            if im.width > max_width:
                nh = max(1, int(im.height * (max_width / im.width)))
                im = im.resize((max_width, nh), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=False)
            return buf.getvalue()
    except Exception:
        return jpeg_bytes


def _omni_frame_sig(jpeg_bytes: bytes | None) -> list[int] | None:
    if not jpeg_bytes:
        return None
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as im:
            return list(im.convert("L").resize((16, 9), Image.Resampling.BILINEAR).getdata())
    except Exception:
        return None


def _omni_frame_diff(sig_a: list[int] | None, sig_b: list[int] | None) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 999.0
    return round(sum(abs(a - b) for a, b in zip(sig_a, sig_b)) / len(sig_a), 2)


class OmniFrontBrain:
    """
    Fast Brain front-end for Recommend v2.0:
      - Primary local full-duplex mode: MiniCPM-o 4.5 via llama-omni-server (:8005, ROCm HIP gfx1151, on-demand).
      - Fast modular local mode: Qwen3-ASR-0.6B (with live screen hotwords) -> direct Qwen4 slow brain.
      - Optional cloud realtime switch: OpenAI Realtime / Gemini Live (disabled by default; 100% local first).
    """

    def __init__(self) -> None:
        self._http = httpx.AsyncClient(timeout=45.0, trust_env=False)
        self._omni_initialized = False
        self._omni_server_pid: int | None = None
        self._round_idx = 0
        self._last_screen_sig: list[int] | None = None
        self._pending_slow_notes: list[str] = []
        self._work_dir = DATA_DIR / "omni_tmp"
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def record_slow_brain_outcome(self, instruction: str, reply: str) -> None:
        """P0-6: Feed Slow Brain (Qwen4/MAI-UI) completion outcome back into Fast Brain's next turn context."""
        inst = (instruction or "").strip()[:80]
        rep = (reply or "").strip()[:140]
        if not rep:
            return
        note = f"后台刚完成「{inst}」→ {rep}" if inst else f"后台结果：{rep}"
        self._pending_slow_notes.append(note)
        if len(self._pending_slow_notes) > 3:
            self._pending_slow_notes = self._pending_slow_notes[-3:]

    async def _ensure_omni_session(self, base_url: str, force: bool = False) -> None:
        cur_pid = model_manager.get_pid("minicpm_omni")
        if not force and self._omni_initialized and cur_pid == self._omni_server_pid:
            return
        self._omni_initialized = False
        self._round_idx = 0
        self._last_screen_sig = None
        payload = {
            "media_type": 2,  # Omni (audio + vision)
            "use_tts": False,  # We stream voice via zero-GPU Kokoro/Qwen3-TTS for instant barge-in control
            "duplex_mode": False,
            "tts_gpu_layers": 0,
            "token2wav_device": "cpu",
            "output_dir": str(self._work_dir / "out"),
            "assistant_prompt": OMNI_SYSTEM_PROMPT,
        }
        r = await self._http.post(f"{base_url}/v1/stream/omni_init", json=payload, timeout=60.0)
        if r.status_code != 200:
            raise RuntimeError(f"omni_init 失败 ({r.status_code}): {r.text[:240]}")
        self._omni_initialized = True
        self._omni_server_pid = cur_pid
        self._round_idx = 0
        logger.info("MiniCPM-o 4.5 omni session initialized on %s (pid=%s)", base_url, cur_pid)

    async def reset_session(self) -> None:
        self._omni_initialized = False
        self._omni_server_pid = None
        self._round_idx = 0
        self._last_screen_sig = None
        self._pending_slow_notes.clear()

    async def process_turn_minicpm(
        self,
        audio_f32_16k: np.ndarray,
        screenshot_jpeg: bytes | None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """
        Feed raw 16kHz audio + current desktop JPEG directly into MiniCPM-o 4.5 (no intermediate ASR!).
        Returns parsed Fast-Brain decision dict with latency metrics.
        """
        t0 = time.perf_counter()
        async with self._lock:
            base_url = await model_manager.ensure_started("minicpm_omni")
            model_manager.touch("minicpm_omni")
            await self._ensure_omni_session(base_url)

            # Initialize system prompt once with cnt=0 (per llama-omni-server stream_prefill protocol)
            if self._round_idx == 0:
                rp0 = await self._http.post(
                    f"{base_url}/v1/stream/prefill",
                    json={"audio_path_prefix": "", "img_path_prefix": "", "cnt": 0, "max_slice_nums": 1},
                    timeout=30.0,
                )
                if rp0.status_code != 200:
                    self._omni_initialized = False
                    raise RuntimeError(f"stream_prefill(cnt=0) 失败 ({rp0.status_code}): {rp0.text[:240]}")

            # Slice audio into 1-second chunks and feed exact file paths (cnt = 1..n_chunks)
            turn_dir = Path(tempfile.mkdtemp(prefix="turn_", dir=str(self._work_dir)))
            try:
                sr = 16000
                total_samples = max(sr, int(audio_f32_16k.size))
                n_chunks = max(1, min(12, (total_samples + sr - 1) // sr))
                img_file = ""
                skipped_static_img = False
                if screenshot_jpeg:
                    cur_sig = await asyncio.to_thread(_omni_frame_sig, screenshot_jpeg)
                    screen_diff = _omni_frame_diff(self._last_screen_sig, cur_sig)
                    if self._round_idx == 0 or screen_diff >= 1.5:
                        small_jpg = await asyncio.to_thread(_resize_for_omni, screenshot_jpeg, 768, 70)
                        if small_jpg:
                            img_p = turn_dir / "screen.jpg"
                            img_p.write_bytes(small_jpg)
                            img_file = str(img_p)
                            self._last_screen_sig = cur_sig
                    else:
                        skipped_static_img = True

                # P0-6: Drain any Slow-Brain completion notes into the first chunk's native `text` field
                slow_memo = ""
                if self._pending_slow_notes:
                    slow_memo = "[系统同步：" + "；".join(self._pending_slow_notes) + "]"
                    self._pending_slow_notes.clear()

                for idx in range(n_chunks):
                    seg = audio_f32_16k[idx * sr : (idx + 1) * sr]
                    if seg.size < sr:
                        seg = np.pad(seg, (0, sr - seg.size), mode="constant")
                    aud_p = turn_dir / f"audio_{idx}.wav"
                    _write_wav_16k(aud_p, seg)
                    # Attach 768px screenshot (max_slice_nums=1) ONLY on chunk 0 when screen changed!
                    prefill_req: dict[str, Any] = {
                        "audio_path_prefix": str(aud_p),
                        "img_path_prefix": img_file if idx == 0 else "",
                        "cnt": idx + 1,
                        "max_slice_nums": 1,
                    }
                    if idx == 0 and slow_memo:
                        prefill_req["text"] = slow_memo
                    rp = await self._http.post(f"{base_url}/v1/stream/prefill", json=prefill_req, timeout=30.0)
                    if rp.status_code != 200 and "not initialized" in rp.text.lower():
                        # Server restarted externally -> transparently re-init session & cnt=0 once
                        await self._ensure_omni_session(base_url, force=True)
                        await self._http.post(
                            f"{base_url}/v1/stream/prefill",
                            json={"audio_path_prefix": "", "img_path_prefix": "", "cnt": 0, "max_slice_nums": 1},
                            timeout=30.0,
                        )
                        rp = await self._http.post(f"{base_url}/v1/stream/prefill", json=prefill_req, timeout=30.0)
                    if rp.status_code != 200:
                        self._omni_initialized = False
                        raise RuntimeError(f"stream_prefill({idx+1}) 失败 ({rp.status_code}): {rp.text[:240]}")

                # Stream SSE text tokens from /v1/stream/decode
                text_parts: list[str] = []
                ttft_ms: int | None = None
                async with self._http.stream(
                    "POST",
                    f"{base_url}/v1/stream/decode",
                    json={"stream": True, "round_idx": self._round_idx, "debug_dir": str(turn_dir)},
                    timeout=35.0,
                ) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"stream_decode 失败 ({resp.status_code})")
                    async for line in resp.aiter_lines():
                        if cancel_event and cancel_event.is_set():
                            break
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw or raw == "[DONE]":
                            break
                        try:
                            ev = json.loads(raw)
                        except Exception:
                            continue
                        frag = str(ev.get("content") or "")
                        if frag:
                            if ttft_ms is None:
                                ttft_ms = int((time.perf_counter() - t0) * 1000)
                            text_parts.append(frag)
                        if ev.get("stop") or ev.get("end_of_turn"):
                            break

                self._round_idx += 1
                # Prevent 9B KV cache template-copy lock-in across long multi-turn calls
                if self._round_idx >= 4:
                    self._omni_initialized = False
                    self._round_idx = 0
                model_manager.touch("minicpm_omni")
                raw_reply = "".join(text_parts).strip()
                decision = parse_omni_front_reply(raw_reply)
                decision.update(
                    {
                        "engine": "MiniCPM-o 4.5 (本地全双工)",
                        "raw": raw_reply,
                        "ttft_ms": ttft_ms or int((time.perf_counter() - t0) * 1000),
                        "latency_ms": int((time.perf_counter() - t0) * 1000),
                    }
                )
                return decision
            finally:
                # Keep scratch tidy
                try:
                    for p in turn_dir.glob("*"):
                        p.unlink(missing_ok=True)
                    turn_dir.rmdir()
                except Exception:
                    pass

    async def process_turn_precision(
        self,
        audio_f32_16k: np.ndarray,
        screen_keywords: str = "",
        recent_context: str = "",
    ) -> dict[str, Any]:
        """
        Recommend v2.1 Default Hands-Free Direct Mode ('precision'):
          Silero VAD v5 + Smart Turn v3.2 -> GPU Qwen3-ASR-1.7B (with universal workspace hotwords +
          recent conversation context + live screen OCR) -> 100% verbatim dispatch to Qwen4-35B Slow Brain.
        Zero detail loss, ~350ms ASR latency, instant voice barge-in stop!
        """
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
        engine = str(tr.get("engine") or tr.get("model") or "qwen3-asr-1.7b")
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

    async def process_turn_modular(
        self,
        audio_f32_16k: np.ndarray,
        screen_keywords: str = "",
        recent_context: str = "",
    ) -> dict[str, Any]:
        """Alias to precision direct lane for backward compatibility."""
        return await self.process_turn_precision(
            audio_f32_16k,
            screen_keywords=screen_keywords,
            recent_context=recent_context,
        )

    async def process_turn(
        self,
        audio_f32_16k: np.ndarray,
        screenshot_jpeg: bytes | None = None,
        screen_keywords: str = "",
        recent_context: str = "",
        mode: str = "precision",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """
        Unified Fast-Brain entry point (Recommend v2.1):
          - mode == 'precision' (default): Smart Turn v3.2 + GPU Qwen3-ASR-1.7B (full context/hotwords) -> Qwen4-35B verbatim.
          - mode == 'duplex': MiniCPM-o 4.5 native audio+vision + parallel Qwen3-ASR detail guard (never drops folder/code names!).
          - mode == 'cloud_realtime': routes to configured cloud realtime provider if enabled, else falls back cleanly.
        """
        if mode == "duplex":
            try:
                wav_bytes = _encode_wav_16k_bytes(audio_f32_16k)
                # Run MiniCPM-o and GPU Qwen3-ASR in parallel so [DISPATCH] never loses folder names/English terms
                omni_task = asyncio.create_task(
                    self.process_turn_minicpm(audio_f32_16k, screenshot_jpeg, cancel_event=cancel_event)
                )
                asr_task = asyncio.create_task(
                    asr_service.transcribe_bytes_async(
                        wav_bytes,
                        ".wav",
                        recent_context=recent_context,
                        screen_keywords=screen_keywords,
                    )
                )
                decision = await omni_task
                asr_text = ""
                try:
                    asr_res = await asyncio.wait_for(asr_task, timeout=2.5)
                    asr_text = str(asr_res.get("text") or "").strip()
                except Exception:
                    asr_task.cancel()

                if asr_text:
                    decision["transcript"] = asr_text
                    if is_barge_in_stop_phrase(asr_text):
                        decision["kind"] = "interrupt"
                        decision["task_instruction"] = ""
                    elif decision.get("kind") == "dispatch":
                        omni_inst = str(decision.get("task_instruction") or "").strip()
                        # If MiniCPM dropped details (shorter or missing ASCII tokens), preserve verbatim ASR text!
                        asr_ascii = set(re.findall(r"[A-Za-z0-9._-]{2,}", asr_text.lower()))
                        omni_ascii = set(re.findall(r"[A-Za-z0-9._-]{2,}", omni_inst.lower()))
                        if len(asr_text) >= len(omni_inst) + 3 or (asr_ascii - omni_ascii):
                            decision["task_instruction"] = asr_text
                    elif decision.get("kind") == "empty" and len(asr_text) >= 2:
                        decision["kind"] = "dispatch"
                        decision["task_instruction"] = asr_text
                return decision
            except Exception as exc:
                logger.warning("MiniCPM-o 4.5 unavailable (%s); seamlessly falling back to precision lane", exc)
        elif mode == "cloud_realtime":
            if config.cloud_realtime_enabled and config.openai_api_key:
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
            "omni_initialized": self._omni_initialized,
            "round_idx": self._round_idx,
            "default_mode": config.omni_front_mode,
            "cloud_realtime_enabled": config.cloud_realtime_enabled,
        }


omni_front_brain = OmniFrontBrain()
