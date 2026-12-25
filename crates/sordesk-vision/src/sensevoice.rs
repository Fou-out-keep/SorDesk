use crate::audio::{decode_wav_pcm16, trim_wav_silence_16k, SAMPLE_RATE};
use crate::turn::init_ort_dynamic;
use anyhow::{anyhow, Result};
use ndarray::{Array1, Array3};
use ort::session::{builder::GraphOptimizationLevel, Session};
use ort::value::Tensor;
use rustfft::{num_complex::Complex32, FftPlanner};
use serde::Serialize;
use serde_json::{json, Value};
use std::f32::consts::PI;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, OnceLock};
use std::time::Instant;
use tracing::{info, warn};

const FRAME_LEN: usize = 400; // 25ms @ 16kHz
const FRAME_SHIFT: usize = 160; // 10ms @ 16kHz
const N_FFT: usize = 512;
const N_MELS: usize = 80;
const LFR_M: usize = 7;
const LFR_N: usize = 6;

#[derive(Debug, Clone, Serialize)]
pub struct SenseVoiceResult {
    pub text: String,
    pub language: String,
    pub emotion: String,
    pub event: String,
    pub latency_ms: u64,
}

struct KaldiFbankTables {
    hamming: Vec<f32>,
    mel_bins: Vec<(usize, Vec<f32>)>, // (start_bin, weights)
}

fn hz_to_htk_mel(hz: f32) -> f32 {
    1127.0 * (1.0 + hz / 700.0).ln()
}

fn kaldi_fbank_tables() -> &'static KaldiFbankTables {
    static TABLES: OnceLock<KaldiFbankTables> = OnceLock::new();
    TABLES.get_or_init(|| {
        let hamming: Vec<f32> = (0..FRAME_LEN)
            .map(|n| 0.54 - 0.46 * (2.0 * PI * n as f32 / (FRAME_LEN - 1) as f32).cos())
            .collect();

        let n_fft_bins = N_FFT / 2; // 256
        let fft_bin_width = SAMPLE_RATE as f32 / N_FFT as f32;
        let mel_low = hz_to_htk_mel(20.0);
        let mel_high = hz_to_htk_mel(SAMPLE_RATE as f32 / 2.0);
        let mel_delta = (mel_high - mel_low) / (N_MELS + 1) as f32;

        let mut mel_bins = Vec::with_capacity(N_MELS);
        for bin in 0..N_MELS {
            let left_mel = mel_low + (bin as f32) * mel_delta;
            let center_mel = mel_low + ((bin + 1) as f32) * mel_delta;
            let right_mel = mel_low + ((bin + 2) as f32) * mel_delta;
            let mut first_idx = None;
            let mut weights = Vec::new();
            for k in 0..n_fft_bins {
                let freq = fft_bin_width * k as f32;
                let mel = hz_to_htk_mel(freq);
                if mel > left_mel && mel < right_mel {
                    let w = if mel <= center_mel {
                        (mel - left_mel) / (center_mel - left_mel)
                    } else {
                        (right_mel - mel) / (right_mel - center_mel)
                    };
                    if first_idx.is_none() {
                        first_idx = Some(k);
                    }
                    weights.push(w);
                } else if first_idx.is_some() {
                    break;
                }
            }
            mel_bins.push((first_idx.unwrap_or(0), weights));
        }
        KaldiFbankTables { hamming, mel_bins }
    })
}

/// Extract Kaldi-compatible 80-dim log-mel Fbank + LFR(m=7,n=6) + CMVN features `[1, T_lfr, 560]`
/// matching `sherpa-onnx` SenseVoice-Small exactly.
fn extract_sensevoice_features(
    samples_f32: &[f32],
    normalize_samples: bool,
    neg_mean: &[f32],
    inv_stddev: &[f32],
) -> Vec<f32> {
    if samples_f32.len() < FRAME_LEN {
        return Vec::new();
    }
    let tables = kaldi_fbank_tables();
    let scale = if normalize_samples { 1.0f32 } else { 32768.0f32 };
    let n_frames = 1 + (samples_f32.len() - FRAME_LEN) / FRAME_SHIFT;

    let mut planner = FftPlanner::<f32>::new();
    let fft = planner.plan_fft_forward(N_FFT);
    let mut fft_buf = vec![Complex32::new(0.0, 0.0); N_FFT];
    let mut fbanks = vec![0.0f32; n_frames * N_MELS];

    for t in 0..n_frames {
        let start = t * FRAME_SHIFT;
        let raw = &samples_f32[start..start + FRAME_LEN];

        // 1. Scale + remove DC offset
        let mut mean = 0.0f32;
        let mut frame = [0.0f32; FRAME_LEN];
        for i in 0..FRAME_LEN {
            let v = raw[i] * scale;
            frame[i] = v;
            mean += v;
        }
        mean /= FRAME_LEN as f32;
        for v in &mut frame {
            *v -= mean;
        }

        // 2. Preemphasis (0.97) + Hamming window + zero-pad to 512
        for i in (1..FRAME_LEN).rev() {
            frame[i] -= 0.97 * frame[i - 1];
        }
        frame[0] *= 1.0 - 0.97;

        for i in 0..FRAME_LEN {
            fft_buf[i] = Complex32::new(frame[i] * tables.hamming[i], 0.0);
        }
        for c in fft_buf.iter_mut().skip(FRAME_LEN) {
            *c = Complex32::new(0.0, 0.0);
        }

        fft.process(&mut fft_buf);

        // 3. Power spectrum + 80 HTK Mel bins
        let mut power = [0.0f32; N_FFT / 2];
        for k in 0..(N_FFT / 2) {
            power[k] = fft_buf[k].norm_sqr();
        }
        let out_row = &mut fbanks[t * N_MELS..(t + 1) * N_MELS];
        for (m, (start_k, weights)) in tables.mel_bins.iter().enumerate() {
            let mut acc = 0.0f32;
            for (offset, &w) in weights.iter().enumerate() {
                acc += w * power[*start_k + offset];
            }
            out_row[m] = acc.max(1.1920929e-7).ln();
        }
    }

    // 4. LFR stacking: replicate first frame left_pad=(LFR_M-1)/2=3 times, stride LFR_N=6
    let left_pad = (LFR_M - 1) / 2;
    let total_in = n_frames + left_pad;
    let t_lfr = ((n_frames as f32) / (LFR_N as f32)).ceil() as usize;
    let dim = LFR_M * N_MELS; // 560
    let mut lfr = vec![0.0f32; t_lfr * dim];

    for i in 0..t_lfr {
        let base = i * LFR_N;
        for m in 0..LFR_M {
            let padded_idx = base + m;
            let src_frame = if padded_idx < left_pad {
                0
            } else {
                (padded_idx - left_pad).min(n_frames - 1)
            };
            let src = &fbanks[src_frame * N_MELS..(src_frame + 1) * N_MELS];
            let dst = &mut lfr[i * dim + m * N_MELS..i * dim + (m + 1) * N_MELS];
            dst.copy_from_slice(src);
        }
        // Apply CMVN from model metadata
        if neg_mean.len() == dim && inv_stddev.len() == dim {
            let row = &mut lfr[i * dim..(i + 1) * dim];
            for d in 0..dim {
                row[d] = (row[d] + neg_mean[d]) * inv_stddev[d];
            }
        }
    }
    let _ = total_in;
    lfr
}

/// Pure-Rust Built-in CPU SenseVoice-Small (0.23B int8 ONNX) Speech Recognition Engine.
/// Zero Python / zero `sherpa-onnx` wrapper — runs directly via `ort` + `rustfft`!
pub struct SenseVoiceEngine {
    model_dir: PathBuf,
    model_path: PathBuf,
    tokens_path: PathBuf,
    session: Option<Mutex<Session>>,
    tokens: Vec<String>,
    neg_mean: Vec<f32>,
    inv_stddev: Vec<f32>,
    normalize_samples: bool,
    with_itn: i32,
}

impl SenseVoiceEngine {
    pub fn load(root_dir: &Path) -> Self {
        let env = init_ort_dynamic(root_dir);
        let model_dir = root_dir
            .join("data/models/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17");
        let int8_path = model_dir.join("model.int8.onnx");
        let fp32_path = model_dir.join("model.onnx");
        let model_path = if int8_path.is_file() { int8_path } else { fp32_path };
        let tokens_path = model_dir.join("tokens.txt");

        let mut session = None;
        let mut tokens = Vec::new();
        let mut neg_mean = Vec::new();
        let mut inv_stddev = Vec::new();
        let mut normalize_samples = false;
        let mut with_itn = 14i32;

        if tokens_path.is_file() {
            if let Ok(raw) = fs::read_to_string(&tokens_path) {
                for line in raw.lines() {
                    let parts: Vec<&str> = line.split_whitespace().collect();
                    if parts.len() >= 2 {
                        if let Ok(idx) = parts[1].parse::<usize>() {
                            if tokens.len() <= idx {
                                tokens.resize(idx + 1, String::new());
                            }
                            tokens[idx] = parts[0].to_string();
                        }
                    }
                }
            }
        }

        if let Some(ref env) = env {
            if model_path.is_file() && !tokens.is_empty() {
                match Session::builder(env)
                    .map_err(|e| anyhow!("{e}"))
                    .and_then(|b| {
                        b.with_optimization_level(GraphOptimizationLevel::Level3)
                            .map_err(|e| anyhow!("{e}"))
                    })
                    .and_then(|b| b.with_intra_threads(4).map_err(|e| anyhow!("{e}")))
                    .and_then(|mut b| b.commit_from_file(&model_path).map_err(|e| anyhow!("{e}")))
                {
                    Ok(s) => {
                        if let Ok(meta) = s.metadata() {
                            if let Some(nm) = meta.custom("neg_mean") {
                                neg_mean = nm
                                    .split(',')
                                    .filter_map(|x| x.trim().parse::<f32>().ok())
                                    .collect();
                            }
                            if let Some(isd) = meta.custom("inv_stddev") {
                                inv_stddev = isd
                                    .split(',')
                                    .filter_map(|x| x.trim().parse::<f32>().ok())
                                    .collect();
                            }
                            if let Some(ns) = meta.custom("normalize_samples") {
                                normalize_samples = ns.trim() == "1";
                            }
                            if let Some(itn) = meta.custom("with_itn") {
                                if let Ok(v) = itn.trim().parse::<i32>() {
                                    with_itn = v;
                                }
                            }
                        }
                        info!(
                            tokens = tokens.len(),
                            cmvn_dim = neg_mean.len(),
                            "Loaded built-in SenseVoice-Small CPU ONNX engine in Rust"
                        );
                        session = Some(Mutex::new(s));
                    }
                    Err(e) => warn!(error = %e, "Failed to load SenseVoice-Small ONNX"),
                }
            }
        }

        Self {
            model_dir,
            model_path,
            tokens_path,
            session,
            tokens,
            neg_mean,
            inv_stddev,
            normalize_samples,
            with_itn,
        }
    }

    pub fn is_ready(&self) -> bool {
        self.session.is_some() && !self.tokens.is_empty()
    }

    pub fn status(&self) -> Value {
        json!({
            "ready": self.is_ready(),
            "engine": "SenseVoice-Small (Rust ORT · 0.23B CPU)",
            "model_exists": self.model_path.is_file(),
            "tokens_exists": self.tokens_path.is_file(),
            "vocab_size": self.tokens.len(),
            "models_dir": self.model_dir.to_string_lossy(),
        })
    }

    fn language_id(lang: &str) -> i32 {
        match lang.trim().to_lowercase().as_str() {
            "zh" | "cn" => 3,
            "en" => 4,
            "yue" => 7,
            "ja" => 11,
            "ko" => 12,
            _ => 0, // auto
        }
    }

    /// Transcribe normalized 16kHz f32 audio directly on CPU in pure Rust.
    pub fn transcribe_f32(&self, samples: &[f32], language: &str) -> Result<SenseVoiceResult> {
        let Some(ref sess_mtx) = self.session else {
            return Err(anyhow!("SenseVoice-Small ONNX engine not initialized"));
        };
        let t0 = Instant::now();
        let dim = LFR_M * N_MELS;
        let feats = extract_sensevoice_features(
            samples,
            self.normalize_samples,
            &self.neg_mean,
            &self.inv_stddev,
        );
        let t_lfr = feats.len() / dim;
        if t_lfr == 0 {
            return Ok(SenseVoiceResult {
                text: String::new(),
                language: language.to_string(),
                emotion: "NEUTRAL".to_string(),
                event: "Speech".to_string(),
                latency_ms: t0.elapsed().as_millis() as u64,
            });
        }

        let x_arr = Array3::from_shape_vec((1, t_lfr, dim), feats)?;
        let len_arr = Array1::from_vec(vec![t_lfr as i32]);
        let lang_arr = Array1::from_vec(vec![Self::language_id(language)]);
        let norm_arr = Array1::from_vec(vec![self.with_itn]);

        let x_val = Tensor::from_array(x_arr)?;
        let len_val = Tensor::from_array(len_arr)?;
        let lang_val = Tensor::from_array(lang_arr)?;
        let norm_val = Tensor::from_array(norm_arr)?;

        let mut sess = sess_mtx.lock().map_err(|_| anyhow!("sensevoice lock"))?;
        let outputs = sess.run(ort::inputs![
            "x" => x_val,
            "x_length" => len_val,
            "language" => lang_val,
            "text_norm" => norm_val,
        ])?;

        let (shape, logits) = outputs["logits"].try_extract_tensor::<f32>()?;
        let dims: Vec<usize> = shape.iter().map(|&d| d as usize).collect();
        if dims.len() != 3 || dims[2] == 0 {
            return Err(anyhow!("Unexpected SenseVoice output shape: {dims:?}"));
        }
        let steps = dims[1];
        let vocab = dims[2];

        // CTC greedy decode (blank = 0)
        let mut raw_tokens: Vec<&str> = Vec::new();
        let mut prev_id = 0usize;
        for t in 0..steps {
            let row = &logits[t * vocab..(t + 1) * vocab];
            let mut best_id = 0usize;
            let mut best_v = f32::NEG_INFINITY;
            for (c, &v) in row.iter().enumerate() {
                if v > best_v {
                    best_v = v;
                    best_id = c;
                }
            }
            if best_id != 0 && best_id != prev_id {
                if let Some(tok) = self.tokens.get(best_id) {
                    raw_tokens.push(tok.as_str());
                }
            }
            prev_id = best_id;
        }

        let mut detected_lang = language.to_string();
        let mut emotion = "NEUTRAL".to_string();
        let mut event = "Speech".to_string();
        let mut text_buf = String::new();

        for tok in raw_tokens {
            if tok.starts_with("<|") && tok.ends_with("|>") {
                let inner = &tok[2..tok.len() - 2];
                match inner {
                    "zh" | "en" | "ja" | "ko" | "yue" | "nospeech" => detected_lang = inner.to_string(),
                    "HAPPY" | "SAD" | "ANGRY" | "NEUTRAL" | "FEARFUL" | "DISGUSTED" | "SURPRISED" => {
                        emotion = inner.to_string();
                    }
                    "Speech" | "BGM" | "Applause" | "Laughter" | "Crying" | "Sneeze" | "Cough" => {
                        event = inner.to_string();
                    }
                    _ => {}
                }
            } else if matches!(tok, "<unk>" | "<s>" | "</s>") {
                continue;
            } else {
                text_buf.push_str(&tok.replace('▁', " "));
            }
        }

        let cleaned = text_buf.trim().to_string();
        // Filter out SenseVoice `<|nospeech|>` / non-speech noise hallucinations (cough/BGM/mic clicks)
        let meaningful_chars = cleaned
            .chars()
            .filter(|c| c.is_alphanumeric() || ('\u{4e00}'..='\u{9fff}').contains(c))
            .count();
        let filtered_text = if detected_lang == "nospeech"
            || meaningful_chars == 0
            || (event != "Speech" && meaningful_chars <= 2)
        {
            String::new()
        } else {
            cleaned
        };

        Ok(SenseVoiceResult {
            text: filtered_text,
            language: detected_lang,
            emotion,
            event,
            latency_ms: t0.elapsed().as_millis() as u64,
        })
    }

    pub fn transcribe_wav(&self, wav_bytes: &[u8], language: &str) -> Result<SenseVoiceResult> {
        let Some((sr, ch, pcm)) = decode_wav_pcm16(wav_bytes) else {
            return Err(anyhow!("Invalid 16kHz mono PCM16 WAV input"));
        };
        if sr != 16_000 || ch != 1 {
            return Err(anyhow!("Expected 16kHz mono WAV, got {sr}Hz {ch}ch"));
        }
        let samples: Vec<f32> = pcm.into_iter().map(|s| s as f32 / 32768.0).collect();
        self.transcribe_f32(&samples, language)
    }
}

/// Fast-path returns 16kHz mono PCM16 WAV unchanged (after `<0.2ms` silence trim);
/// converts `.m4a`/`.webm`/`.ogg` Android recordings via `ffmpeg` when needed.
pub fn ensure_wav_16k_bytes(audio_bytes: &[u8], suffix: &str) -> Result<Vec<u8>> {
    if let Some((16_000, 1, _)) = decode_wav_pcm16(audio_bytes) {
        let (trimmed, _) = trim_wav_silence_16k(audio_bytes, 110, 20, 0.007);
        return Ok(trimmed);
    }
    let ext = if suffix.starts_with('.') {
        suffix.to_string()
    } else if suffix.is_empty() {
        ".m4a".to_string()
    } else {
        format!(".{suffix}")
    };
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp_dir = std::env::temp_dir().join(format!("sordesk_asr_{nonce}"));
    fs::create_dir_all(&tmp_dir)?;
    let in_path = tmp_dir.join(format!("in{ext}"));
    let out_path = tmp_dir.join("out.wav");
    fs::write(&in_path, audio_bytes)?;

    let out = Command::new("ffmpeg")
        .args([
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            in_path.to_str().unwrap_or(""),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            out_path.to_str().unwrap_or(""),
        ])
        .output();

    let wav_res = match out {
        Ok(o) if o.status.success() && out_path.is_file() => fs::read(&out_path).map_err(Into::into),
        Ok(o) => Err(anyhow!(
            "ffmpeg 音频解码失败: {}",
            String::from_utf8_lossy(&o.stderr).trim()
        )),
        Err(e) => Err(anyhow!("未找到 ffmpeg 用于解码 {ext} 音频: {e}")),
    };
    let _ = fs::remove_dir_all(&tmp_dir);
    let raw_wav = wav_res?;
    let (trimmed, _) = trim_wav_silence_16k(&raw_wav, 110, 20, 0.007);
    Ok(trimmed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::turn::discover_ort_dylib;

    #[test]
    fn test_live_sensevoice_onnx_loads_and_infers() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf();
        let eng = SenseVoiceEngine::load(&root);
        let model_exists = root
            .join("data/models/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/model.int8.onnx")
            .is_file();
        if model_exists && discover_ort_dylib(&root).is_some() {
            assert!(eng.is_ready(), "expected SenseVoice-Small Rust ONNX ready");
            let silence = vec![0.0f32; SAMPLE_RATE];
            let res = eng.transcribe_f32(&silence, "zh").unwrap();
            assert!(res.latency_ms < 2000, "unexpectedly slow: {}ms", res.latency_ms);

            for (name, rel, lang) in [
                (
                    "zh.wav",
                    "data/models/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/test_wavs/zh.wav",
                    "zh",
                ),
                (
                    "en.wav",
                    "data/models/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/test_wavs/en.wav",
                    "en",
                ),
                ("cmd_status_zh.wav", "tests/fixtures/cmd_status_zh.wav", "zh"),
            ] {
                let p = root.join(rel);
                if p.is_file() {
                    let wav = fs::read(&p).unwrap();
                    let out = eng.transcribe_wav(&wav, lang).unwrap();
                    println!(
                        "[Rust SenseVoice] {name}: text={:?} lang={} emo={} ms={}",
                        out.text, out.language, out.emotion, out.latency_ms
                    );
                    assert!(
                        !out.text.trim().is_empty(),
                        "expected non-empty transcription for {name}"
                    );
                }
            }
        }
    }
}
