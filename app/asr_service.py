from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from .config import MODELS_DIR, config
from .model_manager import model_manager
from .workspace_index import workspace_index

logger = logging.getLogger("recommend.asr")

SENSEVOICE_DIR = MODELS_DIR / "sensevoice" / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
QWEN3_ASR_17B_DIR = MODELS_DIR / "qwen3-asr-1.7b"
KLLMQ_ASR_MODEL = "qwen3-asr-0.6b"
GPU_ASR_MODEL = "Qwen3-ASR-1.7B"


def _is_wav_16k_mono_pcm16(audio_bytes: bytes) -> bool:
    if len(audio_bytes) < 44 or audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
        return False
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            return wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 16000
    except Exception:
        return False


def _ensure_wav_16k_bytes(audio_bytes: bytes, suffix: str = ".webm") -> bytes:
    """Fast-path returns input unchanged if already 16kHz mono PCM16 WAV; else transcodes via ffmpeg."""
    if _is_wav_16k_mono_pcm16(audio_bytes):
        return audio_bytes
    with tempfile.TemporaryDirectory(prefix="rec_asr_") as td:
        src = Path(td) / f"in{suffix if suffix.startswith('.') else '.' + (suffix or 'webm')}"
        wav = Path(td) / "out.wav"
        src.write_bytes(audio_bytes)
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-sample_fmt",
                "s16",
                str(wav),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0 or not wav.exists():
            raise RuntimeError(f"音频解码失败: {proc.stderr.strip()}")
        return wav.read_bytes()


def _clean_qwen3_asr_text(raw: str) -> str:
    txt = (raw or "").strip()
    if "<asr_text>" in txt:
        txt = txt.split("<asr_text>", 1)[-1].strip()
    txt = re.sub(r"^language\s+[A-Za-z]+\s*", "", txt, flags=re.IGNORECASE).strip()
    return txt


class LocalASRService:
    """
    Recommend v2.1 3-Tier Context-Aware Local ASR:
      1. Primary (GPU Vulkan): Qwen3-ASR-1.7B-Q8_0 via local llama-server (:8006, ~350ms, ~2.6 GiB GTT)
         - Receives universal workspace folder/app hotwords + recent conversation context + live screen OCR
           directly in its Audio-LLM `system` prompt!
      2. Automatic Fallback: KllmQ Sidecar Qwen3-ASR-0.6B (:8731, 0% GPU) with workspace hotwords CSV.
      3. Offline CPU Fallback: SenseVoice-Small int8 ONNX (~100ms, drops pure BGM/cough events).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._recognizer = None
        self._last_error: str = ""
        self._http = httpx.Client(
            timeout=30.0,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
        )

    def _model_paths(self) -> tuple[Path, Path]:
        int8_path = SENSEVOICE_DIR / "model.int8.onnx"
        fp32_path = SENSEVOICE_DIR / "model.onnx"
        tokens_path = SENSEVOICE_DIR / "tokens.txt"
        model_file = int8_path if int8_path.exists() else fp32_path
        return model_file, tokens_path

    def _gpu_weights_ready(self) -> bool:
        return (
            (QWEN3_ASR_17B_DIR / "Qwen3-ASR-1.7B-Q8_0.gguf").is_file()
            and (QWEN3_ASR_17B_DIR / "mmproj-Qwen3-ASR-1.7B-Q8_0.gguf").is_file()
        )

    def _check_gpu_asr(self) -> bool:
        if not config.asr_gpu_enabled:
            return False
        try:
            r = self._http.get(f"http://127.0.0.1:{config.asr_gpu_port}/health", timeout=0.8)
            return r.status_code == 200
        except Exception:
            return False

    def _check_kllmq_asr(self) -> bool:
        try:
            r = self._http.get(f"{config.local_ocr_url}/health", timeout=1.0)
            if r.status_code == 200:
                return bool(r.json().get("asr_ready"))
        except Exception:
            pass
        return False

    def status(self) -> dict[str, Any]:
        model_file, tokens_file = self._model_paths()
        gpu_weights = self._gpu_weights_ready()
        gpu_ready = self._check_gpu_asr()
        kllmq_ready = self._check_kllmq_asr()
        if gpu_ready:
            engine_label = "qwen3-asr-1.7b (Vulkan GPU · 上下文热词)"
            active_model = "qwen3-asr-1.7b"
        elif config.asr_gpu_enabled and gpu_weights:
            engine_label = "qwen3-asr-1.7b (Vulkan GPU · 按需秒启)"
            active_model = "qwen3-asr-1.7b"
        elif kllmq_ready:
            engine_label = f"{KLLMQ_ASR_MODEL} (KllmQ 侧车 · 热词)"
            active_model = KLLMQ_ASR_MODEL
        else:
            engine_label = "sensevoice-small-int8"
            active_model = "sensevoice-small-int8"

        return {
            "loaded": gpu_ready or kllmq_ready or (self._recognizer is not None),
            "model": active_model,
            "engine": engine_label,
            "gpu_asr_enabled": config.asr_gpu_enabled,
            "gpu_asr_ready": gpu_ready,
            "gpu_asr_weights_ready": gpu_weights,
            "gpu_asr_port": config.asr_gpu_port,
            "kllmq_asr_ready": kllmq_ready,
            "ready_on_disk": gpu_weights or kllmq_ready or (model_file.exists() and tokens_file.exists()),
            "language": config.asr_language,
            "models_dir": str(QWEN3_ASR_17B_DIR),
            "error": self._last_error,
        }

    def _ensure_recognizer(self):
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            model_file, tokens_file = self._model_paths()
            if not (model_file.exists() and tokens_file.exists()):
                raise RuntimeError(f"未找到 SenseVoice-Small 兜底模型 ({SENSEVOICE_DIR})")
            import sherpa_onnx

            logger.info("Loading SenseVoice-Small fallback ONNX from %s", model_file)
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_file),
                tokens=str(tokens_file),
                num_threads=8,
                use_itn=True,
                language="auto",
                provider="cpu",
            )
            self._last_error = ""
            return self._recognizer

    def preload(self) -> None:
        gpu_weights = self._gpu_weights_ready()
        kllmq_ok = self._check_kllmq_asr()
        workspace_index.refresh()
        logger.info(
            "ASR backend check: gpu_qwen3_1.7b_weights=%s kllmq_0.6b_ready=%s",
            gpu_weights,
            kllmq_ok,
        )
        if not gpu_weights and not kllmq_ok:
            try:
                self._ensure_recognizer()
            except Exception as exc:
                logger.warning("SenseVoice fallback preload skipped: %s", exc)

    @staticmethod
    def _read_wav_float32_bytes(wav_bytes: bytes) -> tuple[np.ndarray, int]:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sr = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if not frames:
            return np.zeros(0, dtype=np.float32), sr
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        return samples, sr

    def _transcribe_gpu_qwen3_17b(
        self,
        wav_bytes: bytes,
        recent_context: str = "",
        screen_keywords: str = "",
    ) -> dict[str, Any]:
        t0 = time.time()
        ctx_prompt = workspace_index.build_asr_context_prompt(
            screen_keywords=screen_keywords,
            recent_context=recent_context,
        )
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        payload = {
            "model": GPU_ASR_MODEL,
            "messages": [
                {"role": "system", "content": ctx_prompt},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": b64, "format": "wav"},
                        }
                    ],
                },
            ],
            "temperature": 0.0,
            "max_tokens": 256,
        }
        r = self._http.post(
            f"http://127.0.0.1:{config.asr_gpu_port}/v1/chat/completions",
            json=payload,
            timeout=25.0,
        )
        r.raise_for_status()
        model_manager.touch("qwen3_asr")
        data = r.json()
        msg = data["choices"][0]["message"]
        text = _clean_qwen3_asr_text(str(msg.get("content") or ""))
        reasoning = str(msg.get("reasoning_content") or "").strip()
        lang = "zh/en"
        if reasoning.lower().startswith("language "):
            lang = reasoning.split(" ", 1)[1].strip() or "zh/en"
        elapsed_ms = int((time.time() - t0) * 1000)
        return {
            "text": text,
            "intent": text,
            "ack": "",
            "language": lang,
            "elapsed_ms": elapsed_ms,
            "latency_ms": elapsed_ms,
            "model": "qwen3-asr-1.7b",
            "engine": "qwen3-asr-1.7b (GPU)",
        }

    async def transcribe_bytes_async(
        self,
        audio_bytes: bytes,
        suffix: str = ".webm",
        recent_context: str = "",
        screen_keywords: str = "",
        use_gemma: bool = False,
    ) -> dict[str, Any]:
        """Async entry point: auto-boots GPU Qwen3-ASR-1.7B on demand (~1.5s cold / ~350ms warm)."""
        if config.asr_gpu_enabled and self._gpu_weights_ready():
            try:
                await model_manager.ensure_started("qwen3_asr")
            except Exception as exc:
                logger.warning("On-demand GPU Qwen3-ASR-1.7B start skipped (%s); falling back cleanly", exc)
        return await asyncio.to_thread(
            self.transcribe_bytes,
            audio_bytes,
            suffix,
            recent_context,
            screen_keywords,
            use_gemma,
        )

    def transcribe_bytes(
        self,
        audio_bytes: bytes,
        suffix: str = ".webm",
        recent_context: str = "",
        screen_keywords: str = "",
        use_gemma: bool = False,
    ) -> dict[str, Any]:
        del use_gemma
        t0 = time.time()
        wav_bytes: bytes | None = None

        # 1) Primary: GPU Vulkan Qwen3-ASR-1.7B (:8006) with full workspace + conversation + screen context!
        if config.asr_gpu_enabled and self._check_gpu_asr():
            try:
                wav_bytes = _ensure_wav_16k_bytes(audio_bytes, suffix=suffix)
                samples, _ = self._read_wav_float32_bytes(wav_bytes)
                if samples.size < 800:
                    return {
                        "text": "",
                        "intent": "",
                        "ack": "",
                        "language": "auto",
                        "elapsed_ms": int((time.time() - t0) * 1000),
                        "latency_ms": int((time.time() - t0) * 1000),
                        "model": "qwen3-asr-1.7b",
                        "engine": "qwen3-asr-1.7b (GPU)",
                    }
                return self._transcribe_gpu_qwen3_17b(
                    wav_bytes,
                    recent_context=recent_context,
                    screen_keywords=screen_keywords,
                )
            except Exception as exc:
                logger.warning("GPU Qwen3-ASR-1.7B failed (%s), falling back to KllmQ 0.6B", exc)

        # 2) Fallback: KllmQ Gateway (:8731) -> Qwen3-ASR-0.6B with universal workspace hotwords CSV
        try:
            headers = {}
            if config.local_llm_api_key:
                headers["Authorization"] = f"Bearer {config.local_llm_api_key}"
            fname = f"voice{suffix if suffix.startswith('.') else '.' + suffix}"
            files = {"file": (fname, audio_bytes, "application/octet-stream")}
            data: dict[str, str] = {"model": KLLMQ_ASR_MODEL}
            hot_terms = workspace_index.build_asr_hotwords_list(
                screen_keywords=screen_keywords,
                recent_context=recent_context,
                max_terms=14,
            )
            if hot_terms:
                data["hotwords"] = ",".join(hot_terms)
            r = self._http.post(
                f"{config.local_llm_base_url.rstrip('/')}/audio/transcriptions",
                headers=headers,
                files=files,
                data=data,
                timeout=30.0,
            )
            if r.status_code == 200:
                res = r.json()
                text = str(res.get("text") or "").strip()
                elapsed_ms = int((time.time() - t0) * 1000)
                return {
                    "text": text,
                    "intent": text,
                    "ack": "",
                    "language": "zh/en",
                    "elapsed_ms": elapsed_ms,
                    "latency_ms": elapsed_ms,
                    "model": KLLMQ_ASR_MODEL,
                    "engine": f"{KLLMQ_ASR_MODEL} (KllmQ)",
                }
            logger.warning("KllmQ ASR returned HTTP %s: %s", r.status_code, r.text[:200])
        except Exception as exc:
            logger.warning("KllmQ ASR unreachable, falling back to SenseVoice: %s", exc)

        # 3) Offline CPU Fallback: local SenseVoice-Small ONNX (~100ms)
        if wav_bytes is None:
            wav_bytes = _ensure_wav_16k_bytes(audio_bytes, suffix=suffix)
        samples, sr = self._read_wav_float32_bytes(wav_bytes)
        if samples.size < 800:
            return {
                "text": "",
                "intent": "",
                "ack": "",
                "language": "auto",
                "elapsed_ms": int((time.time() - t0) * 1000),
                "latency_ms": int((time.time() - t0) * 1000),
                "model": "sensevoice-small-int8",
                "engine": "sensevoice-small-int8",
            }

        rec = self._ensure_recognizer()
        stream = rec.create_stream()
        stream.accept_waveform(sr, samples)
        rec.decode_stream(stream)
        text = (stream.result.text or "").strip()
        raw_emo = str(getattr(stream.result, "emotion", "") or "").strip("<|>")
        raw_evt = str(getattr(stream.result, "event", "") or "").strip("<|>")
        raw_lang = str(getattr(stream.result, "lang", "") or "zh/en").strip("<|>")
        if raw_evt in ("BGM", "Applause", "Cough", "Sneeze") and len(text) <= 1:
            text = ""
        elapsed_ms = int((time.time() - t0) * 1000)
        return {
            "text": text,
            "intent": text,
            "ack": "",
            "language": raw_lang or "zh/en",
            "emotion": raw_emo,
            "event": raw_evt,
            "elapsed_ms": elapsed_ms,
            "latency_ms": elapsed_ms,
            "model": "sensevoice-small-int8",
            "engine": "sensevoice-small-int8",
        }


asr_service = LocalASRService()
