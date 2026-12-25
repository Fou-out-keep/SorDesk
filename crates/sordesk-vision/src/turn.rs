use crate::audio::{pcm16_le_to_f32, whisper_log_mel_80x800, SAMPLE_RATE};
use anyhow::{anyhow, Result};
use ndarray::{Array1, Array2, Array3, ArrayD};
use ort::environment::Environment;
use ort::session::{builder::GraphOptimizationLevel, Session};
use ort::value::Tensor;
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use tracing::{info, warn};

const VAD_FRAME_SAMPLES: usize = 512; // 32ms @ 16kHz
const VAD_CONTEXT_SAMPLES: usize = 64;

static ORT_ENV: OnceLock<Option<Environment>> = OnceLock::new();

/// Auto-discover `libonnxruntime.so` / `onnxruntime.dll` without requiring system C `-dev` headers.
pub fn discover_ort_dylib(root_dir: &Path) -> Option<PathBuf> {
    if let Ok(p) = std::env::var("ORT_DYLIB_PATH") {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            return Some(pb);
        }
    }

    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("libonnxruntime.so"));
            candidates.push(dir.join("onnxruntime.dll"));
        }
    }

    // Check bundled data/models or repo .venv site-packages
    for lib_glob in [
        root_dir.join("data/lib/libonnxruntime.so"),
        root_dir.join("data/lib/onnxruntime.dll"),
        root_dir.join(".venv/lib/python3.12/site-packages/sherpa_onnx/lib/libonnxruntime.so"),
        root_dir.join(".venv/lib/python3.11/site-packages/sherpa_onnx/lib/libonnxruntime.so"),
        PathBuf::from("/usr/lib/libonnxruntime.so"),
        PathBuf::from("/usr/local/lib/libonnxruntime.so"),
    ] {
        candidates.push(lib_glob);
    }

    // Also scan `.venv/lib/python*/site-packages/onnxruntime/capi/libonnxruntime.so*`
    let venv_lib = root_dir.join(".venv/lib");
    if let Ok(entries) = std::fs::read_dir(&venv_lib) {
        for ent in entries.flatten() {
            let capi = ent.path().join("site-packages/onnxruntime/capi");
            if let Ok(files) = std::fs::read_dir(&capi) {
                for f in files.flatten() {
                    let name = f.file_name().to_string_lossy().to_string();
                    if name.starts_with("libonnxruntime.so") || name == "onnxruntime.dll" {
                        candidates.push(f.path());
                    }
                }
            }
        }
    }

    candidates.into_iter().find(|p| p.is_file())
}

/// Initialize ONNX Runtime dynamic library once per process and return the shared `Environment`.
pub fn init_ort_dynamic(root_dir: &Path) -> Option<Environment> {
    ORT_ENV
        .get_or_init(|| {
            let dylib = discover_ort_dylib(root_dir)?;
            match ort::init_from(&dylib)
                .map_err(|e| anyhow!("{e}"))
                .and_then(|b| b.build().map_err(|e| anyhow!("{e}")))
            {
                Ok(env) => {
                    info!(path = %dylib.display(), "Initialized ONNX Runtime dynamic library");
                    Some(env)
                }
                Err(e) => {
                    warn!(path = %dylib.display(), error = %e, "Failed to initialize ORT dynamic library");
                    None
                }
            }
        })
        .clone()
}

/// Native Silero VAD v5 ONNX runner (`[1, 576]` + `[2, 1, 128]` recurrent state).
pub struct SileroVad {
    session: Mutex<Session>,
    state: Mutex<Array3<f32>>,
    context: Mutex<Vec<f32>>,
}

impl SileroVad {
    pub fn load(env: &Environment, model_path: &Path) -> Result<Self> {
        if !model_path.is_file() {
            return Err(anyhow!("Silero VAD model missing: {}", model_path.display()));
        }
        let session = Session::builder(env)
            .map_err(|e| anyhow!("{e}"))?
            .with_optimization_level(GraphOptimizationLevel::Level3)
            .map_err(|e| anyhow!("{e}"))?
            .with_intra_threads(1)
            .map_err(|e| anyhow!("{e}"))?
            .commit_from_file(model_path)
            .map_err(|e| anyhow!("{e}"))?;
        Ok(Self {
            session: Mutex::new(session),
            state: Mutex::new(Array3::<f32>::zeros((2, 1, 128))),
            context: Mutex::new(vec![0.0f32; VAD_CONTEXT_SAMPLES]),
        })
    }

    pub fn reset(&self) {
        if let Ok(mut st) = self.state.lock() {
            st.fill(0.0);
        }
        if let Ok(mut ctx) = self.context.lock() {
            ctx.fill(0.0);
        }
    }

    /// Evaluate a single 512-sample (32ms @ 16kHz) frame and return speech probability `[0..1]`.
    pub fn speech_prob(&self, frame_512: &[f32]) -> Result<f32> {
        if frame_512.len() != VAD_FRAME_SAMPLES {
            return Err(anyhow!(
                "Silero VAD expects 512 samples, got {}",
                frame_512.len()
            ));
        }
        let mut ctx = self.context.lock().map_err(|_| anyhow!("ctx lock poisoned"))?;
        let mut input_vec = Vec::with_capacity(VAD_CONTEXT_SAMPLES + VAD_FRAME_SAMPLES);
        input_vec.extend_from_slice(&ctx);
        input_vec.extend_from_slice(frame_512);
        ctx.copy_from_slice(&frame_512[VAD_FRAME_SAMPLES - VAD_CONTEXT_SAMPLES..]);
        drop(ctx);

        let input_arr = Array2::from_shape_vec((1, VAD_CONTEXT_SAMPLES + VAD_FRAME_SAMPLES), input_vec)?;
        let sr_arr = Array1::from_vec(vec![SAMPLE_RATE as i64]);
        let mut st = self.state.lock().map_err(|_| anyhow!("state lock poisoned"))?;

        let input_val = Tensor::from_array(input_arr)?;
        let state_val = Tensor::from_array(st.clone())?;
        let sr_val = Tensor::from_array(sr_arr.into_dyn())?;

        let mut sess = self.session.lock().map_err(|_| anyhow!("sess lock poisoned"))?;
        let outputs = sess.run(ort::inputs![
            "input" => input_val,
            "state" => state_val,
            "sr" => sr_val,
        ])?;

        let (_, prob_slice) = outputs["output"].try_extract_tensor::<f32>()?;
        let prob = prob_slice.first().copied().unwrap_or(0.0);

        let (_, next_state_slice) = outputs["stateN"].try_extract_tensor::<f32>()?;
        if next_state_slice.len() == 2 * 128 {
            if let Ok(next_arr) = Array3::from_shape_vec((2, 1, 128), next_state_slice.to_vec()) {
                *st = next_arr;
            }
        }
        Ok(prob.clamp(0.0, 1.0))
    }
}

/// Native Pipecat Smart Turn v3.2 semantic end-of-turn detector (`input_features: [1, 80, 800]`).
pub struct SmartTurnV3 {
    session: Mutex<Session>,
}

impl SmartTurnV3 {
    pub fn load(env: &Environment, model_path: &Path) -> Result<Self> {
        if !model_path.is_file() {
            return Err(anyhow!(
                "Smart Turn v3.2 model missing: {}",
                model_path.display()
            ));
        }
        let session = Session::builder(env)
            .map_err(|e| anyhow!("{e}"))?
            .with_optimization_level(GraphOptimizationLevel::Level3)
            .map_err(|e| anyhow!("{e}"))?
            .with_intra_threads(2)
            .map_err(|e| anyhow!("{e}"))?
            .commit_from_file(model_path)
            .map_err(|e| anyhow!("{e}"))?;
        Ok(Self {
            session: Mutex::new(session),
        })
    }

    /// Predict end-of-turn completion probability `[0..1]` directly from raw 16kHz audio.
    pub fn predict_endpoint_prob(&self, audio_16k: &[f32]) -> Result<f32> {
        let mel = whisper_log_mel_80x800(audio_16k);
        let arr: ArrayD<f32> = Array3::from_shape_vec((1, 80, 800), mel)?.into_dyn();
        let input_val = Tensor::from_array(arr)?;
        let mut sess = self.session.lock().map_err(|_| anyhow!("sess lock poisoned"))?;
        let outputs = sess.run(ort::inputs![
            "input_features" => input_val,
        ])?;
        let (_, logits) = outputs["logits"].try_extract_tensor::<f32>()?;
        let raw = logits.first().copied().unwrap_or(0.5);
        // Smart Turn v3.2 outputs probability in [0,1]; apply sigmoid if raw logit is outside [0,1]
        let prob = if (0.0..=1.0).contains(&raw) {
            raw
        } else {
            1.0 / (1.0 + (-raw).exp())
        };
        Ok(prob.clamp(0.0, 1.0))
    }
}

#[derive(Debug, Clone)]
pub struct TurnConfig {
    pub vad_threshold: f32,
    pub stop_ms: u32,
    pub hard_stop_ms: u32,
    pub smart_turn_threshold: f32,
    pub min_speech_ms: u32,
    pub max_utterance_ms: u32,
}

impl Default for TurnConfig {
    fn default() -> Self {
        Self {
            vad_threshold: 0.45,
            stop_ms: 680,
            hard_stop_ms: 1650,
            smart_turn_threshold: 0.68,
            min_speech_ms: 320,
            max_utterance_ms: 16_000,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct TurnEvent {
    pub barge_in: bool,
    pub in_speech: bool,
    pub speech_discarded: bool,
    pub vad_prob: f32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub turn_prob: Option<f32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub complete_reason: Option<String>,
    #[serde(skip)]
    pub complete_audio: Option<Vec<f32>>,
}

/// Real-time streaming utterance & turn-end tracker backed by Silero VAD v5 + Smart Turn v3.2,
/// with automatic RMS energy fallback when ONNX models are unavailable.
pub struct StreamingTurnTracker {
    cfg: TurnConfig,
    vad: Option<SileroVad>,
    turn: Option<SmartTurnV3>,
    pending_pcm: Vec<f32>,
    preroll: Vec<f32>,
    utterance: Vec<f32>,
    in_speech: bool,
    speech_ms: u32,
    silence_ms: u32,
    consecutive_speech_frames: u32,
    last_turn_check_ms: u32,
}

impl StreamingTurnTracker {
    pub fn new(root_dir: &Path, cfg: TurnConfig) -> Self {
        let env = init_ort_dynamic(root_dir);
        let dir = root_dir.join("data/models/smart-turn-v3");
        let vad = env
            .as_ref()
            .and_then(|e| SileroVad::load(e, &dir.join("silero_vad.onnx")).ok());
        let turn = env
            .as_ref()
            .and_then(|e| SmartTurnV3::load(e, &dir.join("smart-turn-v3.2-cpu.onnx")).ok());
        if vad.is_some() && turn.is_some() {
            info!("StreamingTurnTracker ready: Silero VAD v5 + Smart Turn v3.2 ONNX");
        } else {
            info!("StreamingTurnTracker running in lightweight RMS fallback mode");
        }
        Self {
            cfg,
            vad,
            turn,
            pending_pcm: Vec::with_capacity(2048),
            preroll: Vec::with_capacity(SAMPLE_RATE / 4),
            utterance: Vec::with_capacity(SAMPLE_RATE * 4),
            in_speech: false,
            speech_ms: 0,
            silence_ms: 0,
            consecutive_speech_frames: 0,
            last_turn_check_ms: 0,
        }
    }

    pub fn has_onnx_models(&self) -> (bool, bool) {
        (self.vad.is_some(), self.turn.is_some())
    }

    pub fn reset(&mut self) {
        if let Some(ref v) = self.vad {
            v.reset();
        }
        self.pending_pcm.clear();
        self.preroll.clear();
        self.utterance.clear();
        self.in_speech = false;
        self.speech_ms = 0;
        self.silence_ms = 0;
        self.consecutive_speech_frames = 0;
        self.last_turn_check_ms = 0;
    }

    fn frame_vad_prob(&self, frame: &[f32]) -> f32 {
        if let Some(ref v) = self.vad {
            if let Ok(p) = v.speech_prob(frame) {
                return p;
            }
        }
        // Pure-Rust RMS energy fallback
        let rms = (frame.iter().map(|s| s * s).sum::<f32>() / frame.len().max(1) as f32).sqrt();
        (rms * 14.0).clamp(0.0, 1.0)
    }

    /// Feed raw 16kHz mono PCM16 bytes (from WebSocket `/ws/voice_stream`) and emit turn state.
    pub fn feed_pcm16(&mut self, pcm_bytes: &[u8]) -> TurnEvent {
        let samples = pcm16_le_to_f32(pcm_bytes);
        self.feed_f32(&samples)
    }

    pub fn feed_f32(&mut self, samples: &[f32]) -> TurnEvent {
        self.pending_pcm.extend_from_slice(samples);
        let mut evt = TurnEvent {
            barge_in: false,
            in_speech: self.in_speech,
            speech_discarded: false,
            vad_prob: 0.0,
            turn_prob: None,
            complete_reason: None,
            complete_audio: None,
        };

        let preroll_cap = SAMPLE_RATE / 4; // 250ms pre-roll
        let frame_ms = 32u32;

        while self.pending_pcm.len() >= VAD_FRAME_SAMPLES {
            let frame: Vec<f32> = self.pending_pcm.drain(..VAD_FRAME_SAMPLES).collect();
            let prob = self.frame_vad_prob(&frame);
            evt.vad_prob = prob;

            if prob >= self.cfg.vad_threshold {
                self.consecutive_speech_frames += 1;
                self.silence_ms = 0;
                if !self.in_speech && self.consecutive_speech_frames >= 2 {
                    self.in_speech = true;
                    self.speech_ms = frame_ms * self.consecutive_speech_frames;
                    self.utterance.clear();
                    self.utterance.extend_from_slice(&self.preroll);
                    evt.barge_in = true;
                }
                if self.in_speech {
                    self.utterance.extend_from_slice(&frame);
                    self.speech_ms = self.speech_ms.saturating_add(frame_ms);
                } else {
                    self.preroll.extend_from_slice(&frame);
                    if self.preroll.len() > preroll_cap {
                        let excess = self.preroll.len() - preroll_cap;
                        self.preroll.drain(..excess);
                    }
                }
            } else {
                self.consecutive_speech_frames = 0;
                if self.in_speech {
                    self.utterance.extend_from_slice(&frame);
                    self.silence_ms = self.silence_ms.saturating_add(frame_ms);
                } else {
                    self.preroll.extend_from_slice(&frame);
                    if self.preroll.len() > preroll_cap {
                        let excess = self.preroll.len() - preroll_cap;
                        self.preroll.drain(..excess);
                    }
                }
            }

            if self.in_speech {
                let utt_ms = (self.utterance.len() * 1000 / SAMPLE_RATE) as u32;
                let mut should_finish: Option<String> = None;

                if utt_ms >= self.cfg.max_utterance_ms {
                    should_finish = Some("max_duration".to_string());
                } else if self.silence_ms >= self.cfg.hard_stop_ms {
                    should_finish = Some("hard_silence".to_string());
                } else if self.silence_ms >= self.cfg.stop_ms
                    && self.silence_ms.saturating_sub(self.last_turn_check_ms) >= 220
                {
                    self.last_turn_check_ms = self.silence_ms;
                    if let Some(ref st) = self.turn {
                        if let Ok(tp) = st.predict_endpoint_prob(&self.utterance) {
                            evt.turn_prob = Some(tp);
                            if tp >= self.cfg.smart_turn_threshold {
                                should_finish = Some(format!("smart_turn({tp:.2})"));
                            }
                        }
                    } else {
                        should_finish = Some("vad_silence".to_string());
                    }
                }

                if let Some(reason) = should_finish {
                    let speech_ms = self.speech_ms;
                    let completed = std::mem::take(&mut self.utterance);
                    self.in_speech = false;
                    self.speech_ms = 0;
                    self.silence_ms = 0;
                    self.last_turn_check_ms = 0;
                    if speech_ms < self.cfg.min_speech_ms {
                        evt.speech_discarded = true;
                    } else {
                        evt.complete_reason = Some(reason);
                        evt.complete_audio = Some(completed);
                        break;
                    }
                }
            }
        }

        evt.in_speech = self.in_speech;
        evt
    }

    /// Non-destructively snapshot the growing speech utterance during `in_speech` (OpenDive Early Decision).
    /// Returns `(samples_16k, speech_ms)` when active speech is >= `min_speech_ms`.
    pub fn snapshot_utterance(&self, min_ms: u32) -> Option<(Vec<f32>, u32)> {
        if !self.in_speech || self.speech_ms < min_ms || self.utterance.is_empty() {
            return None;
        }
        Some((self.utterance.clone(), self.speech_ms))
    }

    /// Force-flush whatever speech has been buffered so far (e.g. when user taps stop).
    pub fn force_flush(&mut self) -> Option<Vec<f32>> {
        if !self.in_speech || self.speech_ms < self.cfg.min_speech_ms {
            self.reset();
            return None;
        }
        let audio = std::mem::take(&mut self.utterance);
        self.reset();
        Some(audio)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_live_onnx_vad_and_smart_turn_if_models_present() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf();
        let tracker = StreamingTurnTracker::new(&root, TurnConfig::default());
        let (has_vad, has_turn) = tracker.has_onnx_models();
        let model_exists = root
            .join("data/models/smart-turn-v3/smart-turn-v3.2-cpu.onnx")
            .is_file();
        if model_exists && discover_ort_dylib(&root).is_some() {
            assert!(has_vad, "expected Silero VAD ONNX to load");
            assert!(has_turn, "expected Smart Turn v3.2 ONNX to load");
            let silence = vec![0.0f32; SAMPLE_RATE];
            let p = tracker
                .turn
                .as_ref()
                .unwrap()
                .predict_endpoint_prob(&silence)
                .unwrap();
            assert!((0.0..=1.0).contains(&p), "invalid smart turn prob: {p}");
        }
    }
}
