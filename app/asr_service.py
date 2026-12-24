from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from .config import MODELS_DIR, config
from .workspace_index import workspace_index

logger = logging.getLogger("recommend.asr")

SENSEVOICE_DIR = MODELS_DIR / "sensevoice" / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"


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


def _is_wav_16k_mono_pcm16(audio_bytes: bytes) -> bool:
    if len(audio_bytes) < 44 or audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
        return False
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            return wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 16000
    except Exception:
        return False


def _trim_wav_silence_16k(wav_bytes: bytes, threshold: float = 0.006, pad_ms: int = 96) -> bytes:
    """
    <1ms leading/trailing silence trim on 16kHz mono PCM16 WAV (keeps 96ms head/tail safety pad
    so first/last syllables never clip, shrinking PTT audio 30-50% & cutting trailing noise hallucinations).
    """
    if not _is_wav_16k_mono_pcm16(wav_bytes):
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            frames = wf.readframes(wf.getnframes())
        if len(frames) < 6400:  # <200ms audio, keep untouched
            return wav_bytes
        pcm = np.frombuffer(frames, dtype=np.int16)
        amp = np.abs(pcm.astype(np.float32)) / 32768.0
        # Evaluate in 16ms (256-sample) windows for fast edge detection
        win = 256
        n_win = amp.size // win
        if n_win < 4:
            return wav_bytes
        win_peak = amp[: n_win * win].reshape(n_win, win).max(axis=1)
        active = np.flatnonzero(win_peak >= threshold)
        if active.size == 0:
            return wav_bytes
        pad_samples = int(16000 * pad_ms / 1000)
        start = max(0, int(active[0]) * win - pad_samples)
        end = min(pcm.size, (int(active[-1]) + 1) * win + pad_samples)
        if start == 0 and end >= pcm.size - win:
            return wav_bytes
        if (end - start) < 3200:
            return wav_bytes
        out_buf = io.BytesIO()
        with wave.open(out_buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm[start:end].tobytes())
        return out_buf.getvalue()
    except Exception:
        return wav_bytes


def _ensure_wav_16k_bytes(audio_bytes: bytes, suffix: str = ".webm") -> bytes:
    """Fast-path returns input unchanged if already 16kHz mono PCM16 WAV; else transcodes via ffmpeg, then trims silence."""
    if _is_wav_16k_mono_pcm16(audio_bytes):
        return _trim_wav_silence_16k(audio_bytes)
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
        return _trim_wav_silence_16k(wav.read_bytes())


def _clean_asr_text(raw: str) -> str:
    txt = (raw or "").strip()
    if "<asr_text>" in txt:
        txt = txt.split("<asr_text>", 1)[-1].strip()
    txt = re.sub(r"^language\s+[A-Za-z]+\s*", "", txt, flags=re.IGNORECASE).strip()
    return txt


class LocalASRService:
    """
    Recommend v2.3 Clean 2-Tier ASR (Zero Background GPU Process Spawning!):
      1. Configured External ASR API (`config.asr_base_url` + `asr_api_key` + `asr_model`):
         Supports BOTH OpenAI `/audio/transcriptions` (Whisper / SiliconFlow / DashScope)
         AND `/chat/completions` with `input_audio` (self-hosted GPU Qwen3-ASR-1.7B / Qwen-Omni),
         automatically injecting universal workspace hotwords + recent conversation context!
      2. Built-in Zero-Dependency CPU SenseVoice-Small (~230MB int8 ONNX, 0.23B, ~100ms):
         Used automatically whenever `asr_base_url` is left blank or the external endpoint is unreachable.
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
        self._http_cloud: httpx.Client | None = None
        self._http_cloud_proxy: str | None = None

    def _get_client(self, url: str) -> httpx.Client:
        if _is_local_host(url):
            return self._http
        proxy = _resolve_proxy()
        if self._http_cloud is None or self._http_cloud.is_closed or self._http_cloud_proxy != proxy:
            self._http_cloud_proxy = proxy
            self._http_cloud = httpx.Client(
                timeout=30.0,
                trust_env=False,
                proxy=proxy,
                limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
            )
        return self._http_cloud

    def _model_paths(self) -> tuple[Path, Path]:
        int8_path = SENSEVOICE_DIR / "model.int8.onnx"
        fp32_path = SENSEVOICE_DIR / "model.onnx"
        tokens_path = SENSEVOICE_DIR / "tokens.txt"
        model_file = int8_path if int8_path.exists() else fp32_path
        return model_file, tokens_path

    def status(self) -> dict[str, Any]:
        model_file, tokens_file = self._model_paths()
        builtin_ready = model_file.exists() and tokens_file.exists()
        eff_url, _, eff_model, reused_primary = config.resolved_asr_endpoint()

        if eff_url:
            active_model = eff_model or "external-asr"
            suffix = "复用主大脑网关" if reused_primary else "外部语音 API"
            engine_label = f"{active_model} ({suffix})"
            mode = "primary_gateway" if reused_primary else "external"
        else:
            active_model = "sensevoice-small-int8"
            engine_label = "SenseVoice-Small (内置纯CPU · 0.23B)"
            mode = "builtin_cpu"

        return {
            "loaded": bool(eff_url) or (self._recognizer is not None) or builtin_ready,
            "mode": mode,
            "model": active_model,
            "engine": engine_label,
            "external_configured": bool(eff_url),
            "reused_primary_gateway": reused_primary,
            "external_base_url": eff_url,
            "builtin_sensevoice_ready": builtin_ready,
            "ready_on_disk": bool(eff_url) or builtin_ready,
            "language": config.asr_language,
            "models_dir": str(SENSEVOICE_DIR),
            "error": self._last_error,
        }

    def _ensure_recognizer(self):
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            model_file, tokens_file = self._model_paths()
            if not (model_file.exists() and tokens_file.exists()):
                raise RuntimeError(f"未找到内置 SenseVoice-Small 模型 ({SENSEVOICE_DIR})")
            import sherpa_onnx

            logger.info("Loading built-in SenseVoice-Small CPU ONNX from %s", model_file)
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
        eff_url, _, _, reused = config.resolved_asr_endpoint()
        workspace_index.refresh()
        logger.info("ASR backend check: external=%s reused_primary=%s url=%s", bool(eff_url), reused, eff_url or "(none)")
        if not eff_url:
            try:
                self._ensure_recognizer()
            except Exception as exc:
                logger.warning("Built-in SenseVoice preload skipped: %s", exc)

    @staticmethod
    def _read_wav_float32_bytes(wav_bytes: bytes) -> tuple[np.ndarray, int]:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sr = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if not frames:
            return np.zeros(0, dtype=np.float32), sr
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        return samples, sr

    def _post_chat_audio(
        self,
        endpoint_url: str,
        api_key: str,
        model_name: str,
        wav_bytes: bytes,
        recent_context: str = "",
        screen_keywords: str = "",
        engine_label: str = "",
    ) -> dict[str, Any]:
        t0 = time.time()
        ctx_prompt = workspace_index.build_asr_context_prompt(
            screen_keywords=screen_keywords,
            recent_context=recent_context,
        )
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        payload = {
            "model": model_name,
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
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        client = self._get_client(endpoint_url)
        r = client.post(endpoint_url, headers=headers, json=payload, timeout=25.0)
        r.raise_for_status()
        data = r.json()
        msg = data["choices"][0]["message"]
        text = _clean_asr_text(str(msg.get("content") or ""))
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
            "model": model_name,
            "engine": engine_label or f"{model_name} (外部语音 API)",
        }

    def _post_openai_audio(
        self,
        base_url: str,
        api_key: str,
        model_name: str,
        audio_bytes: bytes,
        suffix: str,
        recent_context: str = "",
        screen_keywords: str = "",
        engine_label: str = "",
    ) -> dict[str, Any]:
        t0 = time.time()
        b = base_url.strip().rstrip("/")
        url = b if b.endswith("/audio/transcriptions") else f"{b}/audio/transcriptions"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        fname = f"voice{suffix if suffix.startswith('.') else '.' + (suffix or 'wav')}"
        files = {"file": (fname, audio_bytes, "application/octet-stream")}
        data: dict[str, str] = {"model": model_name}
        if config.asr_language and config.asr_language != "auto":
            data["language"] = config.asr_language
        hot_terms = workspace_index.build_asr_hotwords_list(
            screen_keywords=screen_keywords,
            recent_context=recent_context,
            max_terms=18,
        )
        if hot_terms:
            data["prompt"] = "常用词：" + ", ".join(hot_terms)
            data["hotwords"] = ",".join(hot_terms[:14])
        client = self._get_client(url)
        r = client.post(url, headers=headers, files=files, data=data, timeout=30.0)
        r.raise_for_status()
        res = r.json()
        text = _clean_asr_text(str(res.get("text") or ""))
        elapsed_ms = int((time.time() - t0) * 1000)
        return {
            "text": text,
            "intent": text,
            "ack": "",
            "language": str(res.get("language") or "zh/en"),
            "elapsed_ms": elapsed_ms,
            "latency_ms": elapsed_ms,
            "model": model_name,
            "engine": engine_label or f"{model_name} (外部语音 API)",
        }

    def _transcribe_external(
        self,
        audio_bytes: bytes,
        suffix: str,
        recent_context: str = "",
        screen_keywords: str = "",
    ) -> dict[str, Any]:
        base, key, model, reused_primary = config.resolved_asr_endpoint()
        proto = (config.asr_protocol or "auto").strip().lower()
        engine_tag = f"{model} ({'复用主大脑网关' if reused_primary else '外部语音 API'})"

        prefer_chat = (
            proto == "chat_audio"
            or base.endswith("/chat/completions")
            or (proto == "auto" and any(k in model.lower() for k in ("qwen3-asr", "omni", "audio-preview")))
        )
        chat_url = (
            base
            if base.endswith("/chat/completions")
            else (f"{base}/chat/completions" if re.search(r"/v\d+$", base) else f"{base}/v1/chat/completions")
        )

        if prefer_chat:
            wav_bytes = _ensure_wav_16k_bytes(audio_bytes, suffix=suffix)
            samples, _ = self._read_wav_float32_bytes(wav_bytes)
            if samples.size < 800:
                return {
                    "text": "",
                    "intent": "",
                    "ack": "",
                    "language": "auto",
                    "elapsed_ms": 0,
                    "latency_ms": 0,
                    "model": model,
                    "engine": engine_tag,
                }
            try:
                return self._post_chat_audio(
                    chat_url,
                    key,
                    model,
                    wav_bytes,
                    recent_context=recent_context,
                    screen_keywords=screen_keywords,
                    engine_label=engine_tag,
                )
            except Exception as exc:
                if proto == "chat_audio":
                    raise
                logger.warning("External ASR chat_audio failed (%s), trying /audio/transcriptions", exc)
                return self._post_openai_audio(
                    base, key, model, audio_bytes, suffix, recent_context, screen_keywords, engine_label=engine_tag
                )

        try:
            return self._post_openai_audio(
                base, key, model, audio_bytes, suffix, recent_context, screen_keywords, engine_label=engine_tag
            )
        except Exception as exc:
            if proto == "openai_audio":
                raise
            logger.warning("External ASR /audio/transcriptions failed (%s), trying chat_audio", exc)
            wav_bytes = _ensure_wav_16k_bytes(audio_bytes, suffix=suffix)
            return self._post_chat_audio(
                chat_url,
                key,
                model,
                wav_bytes,
                recent_context=recent_context,
                screen_keywords=screen_keywords,
                engine_label=engine_tag,
            )

    async def transcribe_bytes_async(
        self,
        audio_bytes: bytes,
        suffix: str = ".webm",
        recent_context: str = "",
        screen_keywords: str = "",
        use_gemma: bool = False,
    ) -> dict[str, Any]:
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

        # 1) Configured External High-Precision ASR API (explicit URL or auto-reused Primary Gateway)
        eff_url, _, _, _ = config.resolved_asr_endpoint()
        if eff_url:
            try:
                return self._transcribe_external(
                    audio_bytes,
                    suffix=suffix,
                    recent_context=recent_context,
                    screen_keywords=screen_keywords,
                )
            except Exception as exc:
                logger.warning("External ASR (%s) failed (%s); falling back to built-in SenseVoice", eff_url, exc)

        # 2) Built-in Zero-Dependency CPU SenseVoice-Small ONNX (~230MB, 0.23B, works on any computer!)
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
                "engine": "SenseVoice-Small (内置纯CPU)",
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
            "engine": "SenseVoice-Small (内置纯CPU)",
        }


asr_service = LocalASRService()
