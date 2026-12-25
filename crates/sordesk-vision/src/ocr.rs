use crate::turn::init_ort_dynamic;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use image::{imageops::FilterType, DynamicImage, GenericImageView};
use ndarray::Array4;
use ort::session::{builder::GraphOptimizationLevel, Session};
use ort::value::Tensor;
use serde_json::{json, Value};
use sordesk_protocol::OcrItem;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use tracing::{info, warn};

/// Pluggable OCR backend abstraction (Built-in PP-OCRv6 ONNX or external HTTP OCR).
#[async_trait]
pub trait OcrProvider: Send + Sync {
    async fn recognize(&self, image_bytes: &[u8]) -> Result<Vec<OcrItem>>;
    fn status(&self) -> Value;
}

/// Built-in PP-OCRv6 Small ONNX engine running directly in Rust via `ort`.
/// Reads the 18,708-character dictionary directly from `PP-OCRv6_rec_small.onnx` custom metadata!
pub struct PpOcrV6Engine {
    det_path: PathBuf,
    rec_path: PathBuf,
    det: Option<Mutex<Session>>,
    rec: Option<Mutex<Session>>,
    charset: Vec<String>,
}

impl PpOcrV6Engine {
    pub fn load(root_dir: &Path) -> Self {
        let env = init_ort_dynamic(root_dir);
        let dir = root_dir.join("data/models/ppocr-v6");
        let det_path = dir.join("PP-OCRv6_det_small.onnx");
        let rec_path = dir.join("PP-OCRv6_rec_small.onnx");

        let mut det = None;
        let mut rec = None;
        let mut charset = Vec::new();

        if let Some(ref env) = env {
            if det_path.is_file() && rec_path.is_file() {
                match Session::builder(env)
                    .map_err(|e| anyhow!("{e}"))
                    .and_then(|b| b.with_optimization_level(GraphOptimizationLevel::Level3).map_err(|e| anyhow!("{e}")))
                    .and_then(|b| b.with_intra_threads(4).map_err(|e| anyhow!("{e}")))
                    .and_then(|mut b| b.commit_from_file(&det_path).map_err(|e| anyhow!("{e}")))
                {
                    Ok(s) => det = Some(Mutex::new(s)),
                    Err(e) => warn!(error = %e, "Failed to load PP-OCRv6 det session"),
                }
                match Session::builder(env)
                    .map_err(|e| anyhow!("{e}"))
                    .and_then(|b| b.with_optimization_level(GraphOptimizationLevel::Level3).map_err(|e| anyhow!("{e}")))
                    .and_then(|b| b.with_intra_threads(4).map_err(|e| anyhow!("{e}")))
                    .and_then(|mut b| b.commit_from_file(&rec_path).map_err(|e| anyhow!("{e}")))
                {
                    Ok(s) => {
                        if let Ok(meta) = s.metadata() {
                            if let Some(chars_raw) = meta.custom("character") {
                                charset.push(String::new()); // index 0 = CTC blank
                                for line in chars_raw.lines() {
                                    charset.push(line.to_string());
                                }
                                charset.push(" ".to_string());
                            }
                        }
                        info!(
                            dict_size = charset.len(),
                            "Loaded built-in PP-OCRv6 Small ONNX engine in Rust"
                        );
                        rec = Some(Mutex::new(s));
                    }
                    Err(e) => warn!(error = %e, "Failed to load PP-OCRv6 rec session"),
                }
            }
        }

        Self {
            det_path,
            rec_path,
            det,
            rec,
            charset,
        }
    }

    pub fn is_ready(&self) -> bool {
        self.det.is_some() && self.rec.is_some() && self.charset.len() > 100
    }

    /// Synchronous PP-OCRv6 detection + connected-component box extraction + CTC recognition.
    pub fn recognize_sync(&self, image_bytes: &[u8]) -> Result<Vec<OcrItem>> {
        let (Some(ref det_mtx), Some(ref rec_mtx)) = (&self.det, &self.rec) else {
            return Err(anyhow!("PP-OCRv6 ONNX engine not initialized"));
        };
        let dyn_img = image::load_from_memory(image_bytes)?;
        let (orig_w, orig_h) = dyn_img.dimensions();
        if orig_w < 8 || orig_h < 8 {
            return Ok(Vec::new());
        }

        // 1. Resize to multiple of 32 (max side 960px for fast <120ms CPU detection)
        let max_side = 960.0f32;
        let scale = (max_side / orig_w.max(orig_h) as f32).min(1.0);
        let det_w = (((orig_w as f32 * scale) / 32.0).round().max(1.0) as u32) * 32;
        let det_h = (((orig_h as f32 * scale) / 32.0).round().max(1.0) as u32) * 32;

        let resized = dyn_img.resize_exact(det_w, det_h, FilterType::Triangle).to_rgb8();
        let mean = [0.485f32, 0.456, 0.406];
        let std = [0.229f32, 0.224, 0.225];
        let mut det_in = Array4::<f32>::zeros((1, 3, det_h as usize, det_w as usize));
        for y in 0..det_h as usize {
            for x in 0..det_w as usize {
                let p = resized.get_pixel(x as u32, y as u32);
                det_in[[0, 0, y, x]] = (p[0] as f32 / 255.0 - mean[0]) / std[0];
                det_in[[0, 1, y, x]] = (p[1] as f32 / 255.0 - mean[1]) / std[1];
                det_in[[0, 2, y, x]] = (p[2] as f32 / 255.0 - mean[2]) / std[2];
            }
        }

        let det_tensor = Tensor::from_array(det_in)?;
        let prob_map: Vec<f32> = {
            let mut det_sess = det_mtx.lock().map_err(|_| anyhow!("det lock poisoned"))?;
            let outputs = det_sess.run(ort::inputs!["x" => det_tensor])?;
            let (_, slice) = outputs[0].try_extract_tensor::<f32>()?;
            slice.to_vec()
        };

        // 2. Fast connected-component text-box extraction on probability map
        let boxes = extract_text_boxes(&prob_map, det_w as usize, det_h as usize, 0.30);
        if boxes.is_empty() {
            return Ok(Vec::new());
        }

        // 3. Recognize each cropped line with PP-OCRv6 rec (height = 48)
        let mut items = Vec::with_capacity(boxes.len().min(80));
        let mut rec_sess = rec_mtx.lock().map_err(|_| anyhow!("rec lock poisoned"))?;

        for (bx0, by0, bx1, by1) in boxes.into_iter().take(80) {
            let pad_x = ((bx1 - bx0) as f32 * 0.06).max(3.0);
            let pad_y = ((by1 - by0) as f32 * 0.28).max(3.0);
            let x0 = (((bx0 as f32 - pad_x) / det_w as f32) * orig_w as f32).clamp(0.0, orig_w as f32 - 2.0) as u32;
            let y0 = (((by0 as f32 - pad_y) / det_h as f32) * orig_h as f32).clamp(0.0, orig_h as f32 - 2.0) as u32;
            let x1 = (((bx1 as f32 + pad_x) / det_w as f32) * orig_w as f32).clamp(x0 as f32 + 2.0, orig_w as f32) as u32;
            let y1 = (((by1 as f32 + pad_y) / det_h as f32) * orig_h as f32).clamp(y0 as f32 + 2.0, orig_h as f32) as u32;

            let crop = dyn_img.crop_imm(x0, y0, x1 - x0, y1 - y0);
            if let Ok((text, score)) = self.recognize_crop(&mut rec_sess, &crop) {
                let clean = text.trim().to_string();
                if !clean.is_empty() && score >= 0.45 {
                    let nx = (((x0 + x1) as f32 * 0.5 / orig_w as f32) * 1000.0).round() as i32;
                    let ny = (((y0 + y1) as f32 * 0.5 / orig_h as f32) * 1000.0).round() as i32;
                    items.push(OcrItem {
                        nx: nx.clamp(0, 1000),
                        ny: ny.clamp(0, 1000),
                        text: clean,
                        score,
                    });
                }
            }
        }
        items.sort_by_key(|it| (it.ny / 20, it.nx));
        Ok(items)
    }

    fn recognize_crop(&self, rec_sess: &mut Session, crop: &DynamicImage) -> Result<(String, f32)> {
        let (cw, ch) = crop.dimensions();
        if cw < 2 || ch < 2 {
            return Ok((String::new(), 0.0));
        }
        let target_h = 48u32;
        let target_w = (((cw as f32 / ch as f32) * target_h as f32).round() as u32).clamp(16, 640);
        let resized = crop.resize_exact(target_w, target_h, FilterType::Triangle).to_rgb8();

        let mut rec_in = Array4::<f32>::zeros((1, 3, target_h as usize, target_w as usize));
        for y in 0..target_h as usize {
            for x in 0..target_w as usize {
                let p = resized.get_pixel(x as u32, y as u32);
                // PaddleOCR rec normalization: (x/255 - 0.5) / 0.5
                rec_in[[0, 0, y, x]] = p[0] as f32 / 127.5 - 1.0;
                rec_in[[0, 1, y, x]] = p[1] as f32 / 127.5 - 1.0;
                rec_in[[0, 2, y, x]] = p[2] as f32 / 127.5 - 1.0;
            }
        }

        let rec_tensor = Tensor::from_array(rec_in)?;
        let outputs = rec_sess.run(ort::inputs!["x" => rec_tensor])?;
        let (shape, logits) = outputs[0].try_extract_tensor::<f32>()?;
        let dims: Vec<usize> = shape.iter().map(|&d| d as usize).collect();
        if dims.len() != 3 || dims[2] == 0 {
            return Ok((String::new(), 0.0));
        }
        let steps = dims[1];
        let classes = dims[2];

        // CTC greedy decoding
        let mut out = String::new();
        let mut prev_idx = 0usize;
        let mut score_sum = 0.0f32;
        let mut score_cnt = 0u32;

        for t in 0..steps {
            let row = &logits[t * classes..(t + 1) * classes];
            let mut best_idx = 0usize;
            let mut best_val = f32::NEG_INFINITY;
            for (c, &v) in row.iter().enumerate() {
                if v > best_val {
                    best_val = v;
                    best_idx = c;
                }
            }
            if best_idx != 0 && best_idx != prev_idx {
                if let Some(ch) = self.charset.get(best_idx) {
                    out.push_str(ch);
                    score_sum += best_val.clamp(0.0, 1.0);
                    score_cnt += 1;
                }
            }
            prev_idx = best_idx;
        }
        let avg_score = if score_cnt > 0 {
            score_sum / score_cnt as f32
        } else {
            0.0
        };
        Ok((out, avg_score))
    }
}

/// Fast 4-connected component bounding-box extractor over the DBNet probability map.
fn extract_text_boxes(
    prob: &[f32],
    w: usize,
    h: usize,
    thresh: f32,
) -> Vec<(usize, usize, usize, usize)> {
    let mut visited = vec![false; w * h];
    let mut boxes = Vec::new();
    let mut stack = Vec::with_capacity(256);

    for y in 0..h {
        for x in 0..w {
            let idx = y * w + x;
            if visited[idx] || prob.get(idx).copied().unwrap_or(0.0) < thresh {
                continue;
            }
            visited[idx] = true;
            stack.push((x, y));
            let (mut x0, mut y0, mut x1, mut y1) = (x, y, x, y);
            let mut area = 0usize;

            while let Some((cx, cy)) = stack.pop() {
                area += 1;
                x0 = x0.min(cx);
                y0 = y0.min(cy);
                x1 = x1.max(cx);
                y1 = y1.max(cy);

                let neighbors = [
                    (cx.wrapping_sub(1), cy),
                    (cx + 1, cy),
                    (cx, cy.wrapping_sub(1)),
                    (cx, cy + 1),
                ];
                for (nx, ny) in neighbors {
                    if nx < w && ny < h {
                        let nidx = ny * w + nx;
                        if !visited[nidx] && prob.get(nidx).copied().unwrap_or(0.0) >= thresh {
                            visited[nidx] = true;
                            stack.push((nx, ny));
                        }
                    }
                }
            }

            let bw = x1 - x0 + 1;
            let bh = y1 - y0 + 1;
            if area >= 12 && bw >= 6 && bh >= 4 {
                boxes.push((x0, y0, x1, y1));
            }
        }
    }
    boxes.sort_by_key(|b| (b.1 / 12, b.0));
    boxes
}

#[async_trait]
impl OcrProvider for PpOcrV6Engine {
    async fn recognize(&self, image_bytes: &[u8]) -> Result<Vec<OcrItem>> {
        self.recognize_sync(image_bytes)
    }

    fn status(&self) -> Value {
        json!({
            "mode": "builtin",
            "profile": "small",
            "engine": "rust_ort_ppocrv6",
            "ready": self.is_ready(),
            "dict_chars": self.charset.len(),
            "det_exists": self.det_path.is_file(),
            "rec_exists": self.rec_path.is_file(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::turn::discover_ort_dylib;

    #[test]
    fn test_live_ppocrv6_onnx_metadata_loaded_if_present() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf();
        let engine = PpOcrV6Engine::load(&root);
        let det_exists = root.join("data/models/ppocr-v6/PP-OCRv6_det_small.onnx").is_file();
        if det_exists && discover_ort_dylib(&root).is_some() {
            assert!(engine.is_ready(), "expected PP-OCRv6 ONNX engine ready: {}", engine.status());
            assert!(
                engine.charset.len() > 15_000,
                "expected 18,708 embedded dict chars, got {}",
                engine.charset.len()
            );
        }
    }
}
