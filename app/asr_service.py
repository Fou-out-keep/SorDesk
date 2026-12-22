from __future__ import annotations

import logging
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

logger = logging.getLogger("recommend.asr")

SENSEVOICE_DIR = MODELS_DIR / "sensevoice" / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
KLLMQ_ASR_MODEL = "qwen3-asr-0.6b"


class LocalASRService:
    """
    Primary: KllmQ Gateway / NPU-CCD1 Sidecar Qwen3-ASR-0.6B (LLM semantic correction,
    Chinese+English code-switching + 22 dialects + hotwords, 0% GPU contention).
    Fallback: local SenseVoice-Small int8 ONNX (~100ms).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._recognizer = None
        self._engine_name: str = "qwen3-asr-0.6b (kllmq)"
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
        kllmq_ready = self._check_kllmq_asr()
        return {
            "loaded": kllmq_ready or (self._recognizer is not None),
            "engine": f"{KLLMQ_ASR_MODEL} (KllmQ 侧车 · 语义纠错)" if kllmq_ready else "sensevoice-small-int8",
            "kllmq_asr_ready": kllmq_ready,
            "ready_on_disk": kllmq_ready or (model_file.exists() and tokens_file.exists()),
            "language": config.asr_language,
            "models_dir": "/home/cheng/WorkSpace/engine/kllmq/models/qwen3-asr-0.6b",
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
        kllmq_ok = self._check_kllmq_asr()
        logger.info("ASR backend check: kllmq qwen3-asr-0.6b ready=%s", kllmq_ok)
        if not kllmq_ok:
            try:
                self._ensure_recognizer()
            except Exception as exc:
                logger.warning("SenseVoice fallback preload skipped: %s", exc)

    @staticmethod
    def _read_wav_float32(wav_path: Path) -> tuple[np.ndarray, int]:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if not frames:
            return np.zeros(0, dtype=np.float32), sr
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        return samples, sr

    def transcribe_bytes(
        self,
        audio_bytes: bytes,
        suffix: str = ".webm",
        recent_context: str = "",
        screen_keywords: str = "",
        use_gemma: bool = False,
    ) -> dict[str, Any]:
        del recent_context, use_gemma
        t0 = time.time()

        # 1) Primary: KllmQ Gateway (:8731) -> Qwen3-ASR-0.6B (LLM semantic correction, 0% GPU)
        try:
            headers = {}
            if config.local_llm_api_key:
                headers["Authorization"] = f"Bearer {config.local_llm_api_key}"
            fname = f"voice{suffix if suffix.startswith('.') else '.' + suffix}"
            files = {"file": (fname, audio_bytes, "application/octet-stream")}
            data = {"model": KLLMQ_ASR_MODEL}
            if screen_keywords:
                # Pass top short screen tokens as hotwords (bounded so Qwen3-ASR prompt stays compact)
                kw = ",".join(w for w in screen_keywords.split()[:8] if 2 <= len(w) <= 12)
                if kw:
                    data["hotwords"] = kw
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
                    "model": KLLMQ_ASR_MODEL,
                }
            logger.warning("KllmQ ASR returned HTTP %s: %s", r.status_code, r.text[:200])
        except Exception as exc:
            logger.warning("KllmQ ASR unreachable, falling back to SenseVoice: %s", exc)

        # 2) Fallback: local SenseVoice-Small ONNX (~100ms)
        with tempfile.TemporaryDirectory(prefix="rec_sv_") as td:
            src = Path(td) / f"in{suffix or '.webm'}"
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

            samples, sr = self._read_wav_float32(wav)
            if samples.size < 800:
                return {
                    "text": "",
                    "intent": "",
                    "ack": "",
                    "language": "auto",
                    "elapsed_ms": int((time.time() - t0) * 1000),
                    "model": "sensevoice-small-int8",
                }

            rec = self._ensure_recognizer()
            stream = rec.create_stream()
            stream.accept_waveform(sr, samples)
            rec.decode_stream(stream)
            text = (stream.result.text or "").strip()
            raw_emo = str(getattr(stream.result, "emotion", "") or "").strip("<|>")
            raw_evt = str(getattr(stream.result, "event", "") or "").strip("<|>")
            raw_lang = str(getattr(stream.result, "lang", "") or "zh/en").strip("<|>")
            # P1-1: Drop pure background non-speech events (BGM/Applause/Cough) with no real words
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
                "model": "sensevoice-small-int8",
            }


asr_service = LocalASRService()
