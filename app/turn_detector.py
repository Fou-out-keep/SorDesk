from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
from faster_whisper.feature_extractor import FeatureExtractor

from .config import MODELS_DIR

logger = logging.getLogger("recommend.turn")

TURN_DIR = MODELS_DIR / "smart-turn-v3"
SMART_TURN_ONNX = TURN_DIR / "smart-turn-v3.2-cpu.onnx"
SILERO_VAD_ONNX = TURN_DIR / "silero_vad.onnx"

SAMPLE_RATE = 16000
MAX_TURN_SECONDS = 8
MAX_TURN_SAMPLES = SAMPLE_RATE * MAX_TURN_SECONDS
VAD_FRAME_SAMPLES = 512  # 32ms at 16kHz (required by Silero VAD v5)


class _SharedTurnModels:
    """Thread-safe singleton loader for CPU-only Silero VAD v5 + Pipecat Smart Turn v3.2 (~10MB total, 0% GPU)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turn_sess: ort.InferenceSession | None = None
        self._vad_sess: ort.InferenceSession | None = None
        self._fe: FeatureExtractor | None = None

    def ensure_loaded(self) -> tuple[ort.InferenceSession | None, ort.InferenceSession | None, FeatureExtractor]:
        with self._lock:
            if self._fe is None:
                self._fe = FeatureExtractor(
                    feature_size=80,
                    sampling_rate=SAMPLE_RATE,
                    hop_length=160,
                    chunk_length=MAX_TURN_SECONDS,
                    n_fft=400,
                )
            if self._turn_sess is None and SMART_TURN_ONNX.exists():
                so = ort.SessionOptions()
                so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                so.intra_op_num_threads = 4
                so.inter_op_num_threads = 1
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                self._turn_sess = ort.InferenceSession(
                    str(SMART_TURN_ONNX), sess_options=so, providers=["CPUExecutionProvider"]
                )
                logger.info("Loaded Pipecat Smart Turn v3.2 CPU ONNX (%s)", SMART_TURN_ONNX.name)
            if self._vad_sess is None and SILERO_VAD_ONNX.exists():
                so = ort.SessionOptions()
                so.intra_op_num_threads = 2
                so.inter_op_num_threads = 1
                self._vad_sess = ort.InferenceSession(
                    str(SILERO_VAD_ONNX), sess_options=so, providers=["CPUExecutionProvider"]
                )
                logger.info("Loaded Silero VAD v5 ONNX (%s)", SILERO_VAD_ONNX.name)
            return self._turn_sess, self._vad_sess, self._fe

    def status(self) -> dict[str, Any]:
        return {
            "smart_turn_ready": SMART_TURN_ONNX.exists(),
            "silero_vad_ready": SILERO_VAD_ONNX.exists(),
            "smart_turn_loaded": self._turn_sess is not None,
            "silero_vad_loaded": self._vad_sess is not None,
            "model": "smart-turn-v3.2-cpu + silero-vad-v5 (0% GPU)",
        }


_shared_models = _SharedTurnModels()


def predict_turn_complete(audio_f32_16k: np.ndarray, threshold: float = 0.50) -> dict[str, Any]:
    """
    Run Pipecat Smart Turn v3.2 on raw 16kHz float32 waveform (keeps last 8s, zero-pads front).
    Returns {"complete": bool, "probability": float, "latency_ms": float}.
    """
    turn_sess, _, fe = _shared_models.ensure_loaded()
    if turn_sess is None:
        return {"complete": True, "probability": 1.0, "latency_ms": 0.0, "fallback": True}

    t0 = time.perf_counter()
    samples = np.asarray(audio_f32_16k, dtype=np.float32).reshape(-1)
    if samples.size > MAX_TURN_SAMPLES:
        samples = samples[-MAX_TURN_SAMPLES:]
    elif samples.size < MAX_TURN_SAMPLES:
        # Left-pad silence so the end of utterance sits at the right edge (Smart Turn v3 training layout)
        pad = np.zeros(MAX_TURN_SAMPLES - samples.size, dtype=np.float32)
        samples = np.concatenate([pad, samples])

    # Normalize amplitude cleanly without boosting pure silence noise
    peak = float(np.max(np.abs(samples)))
    if peak > 1e-4:
        samples = samples / max(peak, 1.0)

    mel = fe(samples)  # (80, ~800)
    if mel.shape[1] < 800:
        mel = np.pad(mel, ((0, 0), (0, 800 - mel.shape[1])), mode="constant")
    else:
        mel = mel[:, :800]
    inp = mel[None, :, :].astype(np.float32)
    out = turn_sess.run(None, {"input_features": inp})[0]
    prob = float(out.reshape(-1)[0])
    # Smart Turn v3.2 outputs probability in [0, 1] directly; guard logits if out of range
    if prob < 0.0 or prob > 1.0:
        prob = float(1.0 / (1.0 + np.exp(-prob)))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "complete": prob >= threshold,
        "probability": round(prob, 4),
        "latency_ms": round(elapsed_ms, 2),
    }


class StreamingTurnTracker:
    """
    Stateful per-connection continuous speech tracker:
      1. Silero VAD v5 detects speech onset (barge-in) and silence pauses per 32ms frame.
      2. When speech pauses >= `min_pause_ms` (default 350ms), Smart Turn v3.2 checks intonation:
         - Complete (prob >= 0.55) -> emits finished utterance immediately!
         - Incomplete (user paused mid-sentence like '帮我打开...呃...') -> keeps listening up to `max_pause_ms`!
    """

    def __init__(
        self,
        vad_threshold: float = 0.55,
        barge_in_threshold: float = 0.72,
        min_frame_rms: float = 0.008,
        min_utterance_rms: float = 0.014,
        min_speech_ms: int = 280,
        min_pause_ms: int = 520,
        max_pause_ms: int = 2500,
        turn_threshold: float = 0.58,
        early_pause_ms: int = 384,
        early_turn_threshold: float = 0.84,
        recheck_interval_ms: int = 160,
    ) -> None:
        self.vad_threshold = vad_threshold
        self.barge_in_threshold = barge_in_threshold
        self.min_frame_rms = min_frame_rms
        self.min_utterance_rms = min_utterance_rms
        self.min_speech_ms = min_speech_ms
        self.min_pause_ms = min_pause_ms
        self.max_pause_ms = max_pause_ms
        self.turn_threshold = turn_threshold
        self.early_pause_ms = early_pause_ms
        self.early_turn_threshold = early_turn_threshold
        self.recheck_interval_ms = recheck_interval_ms

        self._vad_state = np.zeros((2, 1, 128), dtype=np.float32)
        self._vad_context = np.zeros((1, 64), dtype=np.float32)
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self._pcm_remainder = np.zeros(0, dtype=np.float32)

        self.in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._barge_in_streak = 0
        self._utterance_chunks: list[np.ndarray] = []
        self._pre_roll: list[np.ndarray] = []  # keep 320ms pre-speech audio so first syllable never clips
        self._last_turn_check_silence = 0

    def reset(self) -> None:
        self._vad_state.fill(0.0)
        self._vad_context.fill(0.0)
        self._pcm_remainder = np.zeros(0, dtype=np.float32)
        self.in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._barge_in_streak = 0
        self._utterance_chunks.clear()
        self._pre_roll.clear()
        self._last_turn_check_silence = 0

    def _vad_prob(self, frame_512: np.ndarray) -> float:
        _, vad_sess, _ = _shared_models.ensure_loaded()
        if vad_sess is None:
            # Energy fallback if silero_vad.onnx missing
            rms = float(np.sqrt(np.mean(frame_512 * frame_512) + 1e-12))
            return min(1.0, rms * 18.0)
        x = frame_512.reshape(1, VAD_FRAME_SAMPLES)
        inp = np.concatenate([self._vad_context, x], axis=1)
        out, new_state = vad_sess.run(
            None,
            {"input": inp, "state": self._vad_state, "sr": self._sr},
        )
        self._vad_state = new_state
        self._vad_context = x[:, -64:]
        return float(out.reshape(-1)[0])

    def feed_pcm16(self, pcm16_bytes: bytes) -> dict[str, Any]:
        """
        Feed raw 16kHz mono signed-int16 PCM bytes.
        Returns event dict:
          - barge_in: bool (True on sustained fresh speech onset -> caller stops TTS / task!)
          - speaking: bool (currently inside an utterance)
          - vad_prob: float (max frame speech prob in this chunk)
          - utterance_f32: np.ndarray | None (non-None when Smart Turn confirms end-of-turn!)
          - turn_info: dict | None (Smart Turn probability & latency when evaluated)
        """
        if not pcm16_bytes:
            return {
                "barge_in": False,
                "speaking": self.in_speech,
                "speech_discarded": False,
                "vad_prob": 0.0,
                "utterance_f32": None,
                "turn_info": None,
            }

        f32 = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        buf = np.concatenate([self._pcm_remainder, f32]) if self._pcm_remainder.size else f32
        n_frames = buf.size // VAD_FRAME_SAMPLES
        self._pcm_remainder = buf[n_frames * VAD_FRAME_SAMPLES :]

        max_prob = 0.0
        barge_in = False
        speech_discarded = False
        finished_audio: np.ndarray | None = None
        turn_info: dict[str, Any] | None = None

        for i in range(n_frames):
            frame = buf[i * VAD_FRAME_SAMPLES : (i + 1) * VAD_FRAME_SAMPLES]
            frame_rms = float(np.sqrt(np.mean(frame * frame) + 1e-12))
            prob = self._vad_prob(frame) if frame_rms >= self.min_frame_rms * 0.6 else 0.0
            if prob > max_prob:
                max_prob = prob

            if prob >= self.barge_in_threshold and frame_rms >= self.min_frame_rms:
                self._barge_in_streak += 1
                if self._barge_in_streak == 5:  # ~160ms sustained voice -> real user barge-in (ignores breaths/clicks)
                    barge_in = True
            else:
                self._barge_in_streak = 0

            is_voice = (prob >= self.vad_threshold) and (frame_rms >= self.min_frame_rms)
            if is_voice:
                if not self.in_speech:
                    self.in_speech = True
                    self._speech_frames = 0
                    self._silence_frames = 0
                    self._last_turn_check_silence = 0
                    self._utterance_chunks = list(self._pre_roll)
                self._speech_frames += 1
                self._silence_frames = 0
                self._utterance_chunks.append(frame)
                # Cap utterance length at 24s
                if len(self._utterance_chunks) > 750:
                    candidate = np.concatenate(self._utterance_chunks)
                    if float(np.sqrt(np.mean(candidate * candidate) + 1e-12)) >= self.min_utterance_rms:
                        finished_audio = candidate
                        turn_info = {"complete": True, "probability": 1.0, "reason": "max_length"}
                    else:
                        speech_discarded = True
                    self.in_speech = False
                    self._utterance_chunks.clear()
                    break
            else:
                if self.in_speech:
                    self._silence_frames += 1
                    self._utterance_chunks.append(frame)
                    silence_ms = self._silence_frames * 32
                    speech_ms = self._speech_frames * 32

                    if speech_ms < self.min_speech_ms and silence_ms >= 320:
                        # Short cough/click noise -> discard & signal caller to unfreeze any barge-in pause!
                        self.in_speech = False
                        self._utterance_chunks.clear()
                        speech_discarded = True
                        continue

                    if silence_ms >= self.max_pause_ms:
                        candidate = np.concatenate(self._utterance_chunks)
                        if float(np.sqrt(np.mean(candidate * candidate) + 1e-12)) >= self.min_utterance_rms:
                            finished_audio = candidate
                            turn_info = {"complete": True, "probability": 1.0, "reason": "max_pause"}
                        else:
                            speech_discarded = True
                        self.in_speech = False
                        self._utterance_chunks.clear()
                        break

                    # Two-stage Pipecat Smart Turn v3.2 gate:
                    # 1) Early high-confidence exit at 384ms (prob >= 0.84) -> crisp short commands finish ~160ms faster
                    # 2) Standard intonation exit at >=520ms (prob >= 0.58), rechecking every 160ms (never cuts hesitant speech)
                    should_check = False
                    active_thresh = self.turn_threshold
                    if speech_ms >= self.min_speech_ms:
                        if self.early_pause_ms <= silence_ms < self.min_pause_ms and self._last_turn_check_silence == 0:
                            should_check = True
                            active_thresh = self.early_turn_threshold
                        elif (
                            silence_ms >= self.min_pause_ms
                            and (silence_ms - self._last_turn_check_silence) >= self.recheck_interval_ms
                        ):
                            should_check = True
                            active_thresh = self.turn_threshold

                    if should_check:
                        self._last_turn_check_silence = silence_ms
                        candidate = np.concatenate(self._utterance_chunks)
                        if float(np.sqrt(np.mean(candidate * candidate) + 1e-12)) < self.min_utterance_rms:
                            self.in_speech = False
                            self._utterance_chunks.clear()
                            speech_discarded = True
                            continue
                        turn_info = predict_turn_complete(candidate, threshold=active_thresh)
                        if turn_info["complete"]:
                            finished_audio = candidate
                            self.in_speech = False
                            self._utterance_chunks.clear()
                            break
                else:
                    self._pre_roll.append(frame)
                    if len(self._pre_roll) > 10:  # 320ms pre-roll
                        self._pre_roll.pop(0)

        return {
            "barge_in": barge_in,
            "speaking": self.in_speech,
            "speech_discarded": speech_discarded,
            "vad_prob": round(max_prob, 3),
            "utterance_f32": finished_audio,
            "turn_info": turn_info,
        }


def turn_detector_status() -> dict[str, Any]:
    return _shared_models.status()
