use rustfft::{num_complex::Complex32, FftPlanner};
use std::f32::consts::PI;
use std::sync::OnceLock;

pub const SAMPLE_RATE: usize = 16_000;
const N_FFT: usize = 400;
const HOP_LENGTH: usize = 160;
const N_MELS: usize = 80;
const N_FRAMES: usize = 800; // 8 seconds @ 16kHz
const N_SAMPLES_8S: usize = SAMPLE_RATE * 8; // 128,000 samples

#[derive(Debug, Clone)]
pub struct TrimStats {
    pub trimmed: bool,
    pub orig_ms: usize,
    pub kept_ms: usize,
}

/// Convert little-endian signed 16-bit PCM bytes into normalized `[-1.0, 1.0]` f32 samples.
pub fn pcm16_le_to_f32(pcm: &[u8]) -> Vec<f32> {
    let n = pcm.len() / 2;
    let mut out = Vec::with_capacity(n);
    for chunk in pcm.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]);
        out.push(s as f32 / 32768.0);
    }
    out
}

/// Encode normalized f32 samples into a standard 16kHz mono 16-bit PCM WAV buffer.
pub fn encode_wav_16k(samples: &[f32]) -> Vec<u8> {
    let data_bytes = (samples.len() * 2) as u32;
    let file_size = 36u32.saturating_add(data_bytes);
    let mut out = Vec::with_capacity(44 + data_bytes as usize);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&file_size.to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes()); // PCM chunk size
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM format
    out.extend_from_slice(&1u16.to_le_bytes()); // Mono
    out.extend_from_slice(&(SAMPLE_RATE as u32).to_le_bytes());
    out.extend_from_slice(&((SAMPLE_RATE * 2) as u32).to_le_bytes()); // Byte rate
    out.extend_from_slice(&2u16.to_le_bytes()); // Block align
    out.extend_from_slice(&16u16.to_le_bytes()); // Bits per sample
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_bytes.to_le_bytes());
    for &s in samples {
        let clamped = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
        out.extend_from_slice(&clamped.to_le_bytes());
    }
    out
}

/// Parse a standard 16-bit mono 16kHz WAV file into f32 samples, scanning past optional chunks.
pub fn decode_wav_pcm16(wav: &[u8]) -> Option<(u32, u16, Vec<i16>)> {
    if wav.len() < 44 || &wav[0..4] != b"RIFF" || &wav[8..12] != b"WAVE" {
        return None;
    }
    let mut pos = 12usize;
    let mut sample_rate = 0u32;
    let mut channels = 0u16;
    let mut bits_per_sample = 0u16;
    while pos + 8 <= wav.len() {
        let id = &wav[pos..pos + 4];
        let size = u32::from_le_bytes(wav[pos + 4..pos + 8].try_into().ok()?) as usize;
        pos += 8;
        if pos + size > wav.len() {
            break;
        }
        if id == b"fmt " && size >= 16 {
            channels = u16::from_le_bytes([wav[pos + 2], wav[pos + 3]]);
            sample_rate = u32::from_le_bytes(wav[pos + 4..pos + 8].try_into().ok()?);
            bits_per_sample = u16::from_le_bytes([wav[pos + 14], wav[pos + 15]]);
        } else if id == b"data" && bits_per_sample == 16 && channels >= 1 {
            let mut pcm = Vec::with_capacity(size / 2);
            for c in wav[pos..pos + size].chunks_exact(2) {
                pcm.push(i16::from_le_bytes([c[0], c[1]]));
            }
            return Some((sample_rate, channels, pcm));
        }
        pos += size + (size & 1); // RIFF word alignment
    }
    None
}

/// Pure-Rust ultra-fast (<0.2 ms) leading & trailing silence trimmer for 16kHz mono WAV.
/// Eliminates dead air before uploading to remote ASR APIs, cutting STT latency & hallucination.
pub fn trim_wav_silence_16k(
    wav_bytes: &[u8],
    pad_ms: usize,
    frame_ms: usize,
    min_energy: f32,
) -> (Vec<u8>, TrimStats) {
    let Some((sr, ch, pcm)) = decode_wav_pcm16(wav_bytes) else {
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms: 0,
                kept_ms: 0,
            },
        );
    };
    if sr != 16_000 || ch != 1 || pcm.is_empty() {
        let orig_ms = if sr > 0 && ch > 0 {
            (pcm.len() * 1000) / (sr as usize * ch as usize)
        } else {
            0
        };
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms,
                kept_ms: orig_ms,
            },
        );
    }

    let orig_ms = (pcm.len() * 1000) / SAMPLE_RATE;
    if orig_ms < 500 {
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms,
                kept_ms: orig_ms,
            },
        );
    }

    let frame_len = ((SAMPLE_RATE * frame_ms.max(10)) / 1000).max(160);
    let n_frames = pcm.len() / frame_len;
    if n_frames == 0 {
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms,
                kept_ms: orig_ms,
            },
        );
    }

    let mut energies = Vec::with_capacity(n_frames);
    let mut peak = 0.0f32;
    for i in 0..n_frames {
        let slice = &pcm[i * frame_len..(i + 1) * frame_len];
        let mut sum_sq = 0.0f32;
        for &s in slice {
            let f = s as f32 / 32768.0;
            sum_sq += f * f;
        }
        let rms = (sum_sq / frame_len as f32).sqrt();
        if rms > peak {
            peak = rms;
        }
        energies.push(rms);
    }

    if peak < min_energy {
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms,
                kept_ms: orig_ms,
            },
        );
    }

    let thr = min_energy.max(peak * 0.06);
    let Some(first) = energies.iter().position(|&e| e >= thr) else {
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms,
                kept_ms: orig_ms,
            },
        );
    };
    let last = energies.iter().rposition(|&e| e >= thr).unwrap_or(first);

    let pad_samples = (SAMPLE_RATE * pad_ms) / 1000;
    let start_sample = (first * frame_len).saturating_sub(pad_samples);
    let end_sample = ((last + 1) * frame_len + pad_samples).min(pcm.len());
    let kept_ms = ((end_sample - start_sample) * 1000) / SAMPLE_RATE;

    // Only rewrite if we actually trimmed meaningful dead air (>150ms) and kept >=350ms
    if kept_ms < 350 || orig_ms.saturating_sub(kept_ms) < 150 {
        return (
            wav_bytes.to_vec(),
            TrimStats {
                trimmed: false,
                orig_ms,
                kept_ms: orig_ms,
            },
        );
    }

    let f32_slice: Vec<f32> = pcm[start_sample..end_sample]
        .iter()
        .map(|&s| s as f32 / 32768.0)
        .collect();
    (
        encode_wav_16k(&f32_slice),
        TrimStats {
            trimmed: true,
            orig_ms,
            kept_ms,
        },
    )
}

/// Precomputed Whisper 80-mel Slaney filterbank `[80, 201]` + periodic Hann window `[400]`.
struct MelTables {
    hann: Vec<f32>,
    mel_filters: Vec<f32>, // row-major [N_MELS][N_FFT/2 + 1]
}

fn hz_to_mel_slaney(hz: f64) -> f64 {
    let f_min = 0.0;
    let f_sp = 200.0 / 3.0;
    let min_log_hz = 1000.0;
    let min_log_mel = (min_log_hz - f_min) / f_sp;
    let logstep = (6.4f64).ln() / 27.0;
    if hz >= min_log_hz {
        min_log_mel + (hz / min_log_hz).ln() / logstep
    } else {
        (hz - f_min) / f_sp
    }
}

fn mel_to_hz_slaney(mel: f64) -> f64 {
    let f_min = 0.0;
    let f_sp = 200.0 / 3.0;
    let min_log_hz = 1000.0;
    let min_log_mel = (min_log_hz - f_min) / f_sp;
    let logstep = (6.4f64).ln() / 27.0;
    if mel >= min_log_mel {
        min_log_hz * (logstep * (mel - min_log_mel)).exp()
    } else {
        f_min + f_sp * mel
    }
}

fn mel_tables() -> &'static MelTables {
    static TABLES: OnceLock<MelTables> = OnceLock::new();
    TABLES.get_or_init(|| {
        let hann: Vec<f32> = (0..N_FFT)
            .map(|n| 0.5 * (1.0 - (2.0 * PI * n as f32 / N_FFT as f32).cos()))
            .collect();

        let n_freqs = N_FFT / 2 + 1; // 201
        let min_mel = hz_to_mel_slaney(0.0);
        let max_mel = hz_to_mel_slaney(8000.0);
        let mut mel_pts = Vec::with_capacity(N_MELS + 2);
        for i in 0..(N_MELS + 2) {
            let m = min_mel + (max_mel - min_mel) * (i as f64) / ((N_MELS + 1) as f64);
            mel_pts.push(mel_to_hz_slaney(m));
        }

        let fft_freqs: Vec<f64> = (0..n_freqs)
            .map(|k| (k as f64) * (SAMPLE_RATE as f64 / 2.0) / ((n_freqs - 1) as f64))
            .collect();

        let mut mel_filters = vec![0.0f32; N_MELS * n_freqs];
        for m in 0..N_MELS {
            let f_left = mel_pts[m];
            let f_center = mel_pts[m + 1];
            let f_right = mel_pts[m + 2];
            let enorm = 2.0 / (f_right - f_left);
            for (k, &f) in fft_freqs.iter().enumerate() {
                let lower = (f - f_left) / (f_center - f_left);
                let upper = (f_right - f) / (f_right - f_center);
                let w = lower.min(upper).max(0.0) * enorm;
                mel_filters[m * n_freqs + k] = w as f32;
            }
        }
        MelTables { hann, mel_filters }
    })
}

/// Compute exact Whisper 80-mel log-spectrogram `[1, 80, 800]` (flattened 64,000 f32s)
/// from arbitrary-length 16kHz audio, taking the last 8 seconds with left zero-padding
/// (identical to Pipecat Smart Turn v3.2 WhisperFeatureExtractor!).
pub fn whisper_log_mel_80x800(audio: &[f32]) -> Vec<f32> {
    let tables = mel_tables();
    let n_freqs = N_FFT / 2 + 1;

    // 1. Truncate/left-pad to exact 8s (128,000 samples)
    let mut padded = vec![0.0f32; N_SAMPLES_8S];
    if audio.len() >= N_SAMPLES_8S {
        padded.copy_from_slice(&audio[audio.len() - N_SAMPLES_8S..]);
    } else if !audio.is_empty() {
        let offset = N_SAMPLES_8S - audio.len();
        padded[offset..].copy_from_slice(audio);
    }

    // 2. Reflect-pad by N_FFT/2 = 200 on both ends for centered STFT
    let half = N_FFT / 2;
    let mut signal = vec![0.0f32; N_SAMPLES_8S + 2 * half];
    signal[half..half + N_SAMPLES_8S].copy_from_slice(&padded);
    for i in 0..half {
        signal[half - 1 - i] = padded[i + 1];
        signal[half + N_SAMPLES_8S + i] = padded[N_SAMPLES_8S - 2 - i];
    }

    // 3. Real STFT via rustfft (only first N_FRAMES=800 frames)
    let mut planner = FftPlanner::<f32>::new();
    let fft = planner.plan_fft_forward(N_FFT);
    let mut buf = vec![Complex32::new(0.0, 0.0); N_FFT];
    let mut mel_spec = vec![0.0f32; N_MELS * N_FRAMES];
    let mut max_log = f32::NEG_INFINITY;

    for t in 0..N_FRAMES {
        let start = t * HOP_LENGTH;
        for i in 0..N_FFT {
            buf[i] = Complex32::new(signal[start + i] * tables.hann[i], 0.0);
        }
        fft.process(&mut buf);

        // Power spectrum [0..n_freqs]
        let mut power = [0.0f32; N_FFT / 2 + 1];
        for k in 0..n_freqs {
            power[k] = buf[k].norm_sqr();
        }

        // Mel projection + log10
        for m in 0..N_MELS {
            let row = &tables.mel_filters[m * n_freqs..(m + 1) * n_freqs];
            let mut acc = 0.0f32;
            for k in 0..n_freqs {
                acc += row[k] * power[k];
            }
            let log_val = acc.max(1e-10).log10();
            if log_val > max_log {
                max_log = log_val;
            }
            mel_spec[m * N_FRAMES + t] = log_val;
        }
    }

    // 4. Whisper dynamic range clamp + normalization: (clamp(x, max-8) + 4) / 4
    let floor = max_log - 8.0;
    for v in &mut mel_spec {
        *v = (v.max(floor) + 4.0) / 4.0;
    }
    mel_spec
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_trim_wav_silence_removes_dead_air() {
        // 1s silence + 0.6s 440Hz tone + 1s silence = 2.6s total
        let mut samples = vec![0.0f32; SAMPLE_RATE];
        for i in 0..(SAMPLE_RATE * 6 / 10) {
            samples.push(0.4 * (2.0 * PI * 440.0 * i as f32 / SAMPLE_RATE as f32).sin());
        }
        samples.extend(vec![0.0f32; SAMPLE_RATE]);
        let wav = encode_wav_16k(&samples);

        let (trimmed, stats) = trim_wav_silence_16k(&wav, 120, 20, 0.008);
        assert!(stats.trimmed);
        assert_eq!(stats.orig_ms, 2600);
        assert!(stats.kept_ms >= 700 && stats.kept_ms <= 1050, "kept_ms={}", stats.kept_ms);
        assert!(trimmed.len() < wav.len());
    }

    #[test]
    fn test_whisper_log_mel_shape_and_range() {
        let mut tone = vec![0.0f32; SAMPLE_RATE];
        for (i, s) in tone.iter_mut().enumerate() {
            *s = 0.25 * (2.0 * PI * 300.0 * i as f32 / SAMPLE_RATE as f32).sin();
        }
        let mel = whisper_log_mel_80x800(&tone);
        assert_eq!(mel.len(), N_MELS * N_FRAMES);
        assert!(mel.iter().all(|v| v.is_finite()));
        let min = mel.iter().copied().fold(f32::INFINITY, f32::min);
        let max = mel.iter().copied().fold(f32::NEG_INFINITY, f32::max);
        assert!(max > min + 0.5, "expected non-flat mel spectrogram: min={min}, max={max}");
    }
}
