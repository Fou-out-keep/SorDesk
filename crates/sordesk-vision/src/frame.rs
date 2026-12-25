use anyhow::Result;
use image::{imageops::FilterType, DynamicImage, GenericImageView, ImageFormat, Rgb};
use regex::Regex;
use serde::{Deserialize, Serialize};
use sordesk_protocol::OcrItem;
use std::collections::HashMap;
use std::io::Cursor;
use std::sync::OnceLock;

/// Downsample a JPEG/PNG screenshot to a 64x36 grayscale signature for ultra-fast frame-diffing.
pub fn frame_signature(img_bytes: &[u8]) -> Option<Vec<u8>> {
    let img = image::load_from_memory(img_bytes).ok()?;
    let small = img.resize_exact(64, 36, FilterType::Nearest).to_luma8();
    Some(small.into_raw())
}

/// Crop a 160x120 normalized patch around `(nx, ny)` in `0..1000` and downsample to 32x24 grayscale.
/// Detects localized UI changes (button highlight, menu popup, toast) even when global frame diff < 0.8.
pub fn local_patch_signature(img_bytes: &[u8], nx: f64, ny: f64) -> Option<Vec<u8>> {
    let img = image::load_from_memory(img_bytes).ok()?;
    let (w, h) = img.dimensions();
    if w < 16 || h < 16 {
        return None;
    }
    let cx = ((nx.clamp(0.0, 1000.0) / 1000.0) * w as f64).round() as i64;
    let cy = ((ny.clamp(0.0, 1000.0) / 1000.0) * h as f64).round() as i64;
    let half_w = 80i64;
    let half_h = 60i64;
    let x0 = (cx - half_w).clamp(0, (w as i64) - 1) as u32;
    let y0 = (cy - half_h).clamp(0, (h as i64) - 1) as u32;
    let x1 = (cx + half_w).clamp(x0 as i64 + 1, w as i64) as u32;
    let y1 = (cy + half_h).clamp(y0 as i64 + 1, h as i64) as u32;
    let patch = img.crop_imm(x0, y0, x1 - x0, y1 - y0);
    let small = patch.resize_exact(32, 24, FilterType::Nearest).to_luma8();
    Some(small.into_raw())
}

/// Mean absolute pixel difference (`0.0..255.0`) between two equal-length grayscale signatures.
pub fn frame_diff_score(a: &[u8], b: &[u8]) -> f32 {
    if a.is_empty() || a.len() != b.len() {
        return 255.0;
    }
    let sum: u64 = a
        .iter()
        .zip(b.iter())
        .map(|(&x, &y)| x.abs_diff(y) as u64)
        .sum();
    sum as f32 / a.len() as f32
}

/// Parse video player playback timecode (`current_sec, total_sec`) from OCR items.
/// Strictly ignores OS top-bar wall clocks (`ny < 80`) to prevent misreading e.g. `14:25`.
pub fn parse_video_timecode_from_ocr(items: &[OcrItem]) -> Option<(u32, u32)> {
    static RE_SLASH: OnceLock<Regex> = OnceLock::new();
    static RE_SINGLE: OnceLock<Regex> = OnceLock::new();
    let re_slash = RE_SLASH.get_or_init(|| {
        Regex::new(r"(?x)(\d{1,2}):(\d{2})(?::(\d{2}))?\s*/\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
            .unwrap()
    });
    let re_single = RE_SINGLE.get_or_init(|| Regex::new(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$").unwrap());

    let to_sec = |a: &str, b: &str, c: Option<&str>| -> Option<u32> {
        let v1: u32 = a.parse().ok()?;
        let v2: u32 = b.parse().ok()?;
        if let Some(s3) = c {
            let v3: u32 = s3.parse().ok()?;
            if v2 < 60 && v3 < 60 {
                return Some(v1 * 3600 + v2 * 60 + v3);
            }
            return None;
        }
        if v2 < 60 {
            Some(v1 * 60 + v2)
        } else {
            None
        }
    };

    // Priority 1: explicit `MM:SS / MM:SS` player HUD
    for it in items {
        if it.ny < 80 {
            continue;
        }
        if let Some(caps) = re_slash.captures(&it.text) {
            let cur = to_sec(&caps[1], &caps[2], caps.get(3).map(|m| m.as_str()));
            let tot = to_sec(&caps[4], &caps[5], caps.get(6).map(|m| m.as_str()));
            if let (Some(c), Some(t)) = (cur, tot) {
                if t >= 10 && c <= t + 2 {
                    return Some((c, t));
                }
            }
        }
    }

    // Priority 2: two adjacent timecodes on the same bottom progress bar row (`ny >= 650`)
    let mut singles: Vec<(i32, i32, u32)> = Vec::new();
    for it in items {
        if it.ny < 650 {
            continue;
        }
        if let Some(caps) = re_single.captures(&it.text) {
            if let Some(sec) = to_sec(&caps[1], &caps[2], caps.get(3).map(|m| m.as_str())) {
                singles.push((it.nx, it.ny, sec));
            }
        }
    }
    singles.sort_by_key(|x| x.0);
    for i in 0..singles.len() {
        for j in (i + 1)..singles.len() {
            if (singles[i].1 - singles[j].1).abs() <= 40 && singles[j].2 >= 10 && singles[i].2 <= singles[j].2 {
                return Some((singles[i].2, singles[j].2));
            }
        }
    }
    None
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SomCandidate {
    pub id: usize,
    pub nx: i32,
    pub ny: i32,
    pub text: String,
}

/// Detect ambiguous/duplicate OCR text buttons (e.g. multiple "确定" / "打开" / "发送" labels)
/// for Set-of-Mark `#1/#2/...` visual disambiguation.
pub fn find_duplicate_ocr_candidates(items: &[OcrItem], max_marks: usize) -> Vec<SomCandidate> {
    let mut groups: HashMap<String, Vec<&OcrItem>> = HashMap::new();
    for it in items {
        let norm = it.text.trim().to_lowercase();
        if norm.is_empty() || norm.chars().count() > 14 {
            continue;
        }
        groups.entry(norm).or_default().push(it);
    }
    let mut out = Vec::new();
    let mut id = 1usize;
    let mut keys: Vec<String> = groups
        .iter()
        .filter(|(_, v)| v.len() >= 2)
        .map(|(k, _)| k.clone())
        .collect();
    keys.sort();

    for key in keys {
        if let Some(list) = groups.get(&key) {
            for it in list {
                if out.len() >= max_marks {
                    return out;
                }
                out.push(SomCandidate {
                    id,
                    nx: it.nx,
                    ny: it.ny,
                    text: it.text.clone(),
                });
                id += 1;
            }
        }
    }
    out
}

/// Paint high-contrast Set-of-Mark target badges onto a screenshot copy without external font deps.
/// Draws a crisp crimson marker ring + numbered crosshair box so the VLM can select `#id` unambiguously.
pub fn annotate_som_badges(img_bytes: &[u8], marks: &[SomCandidate]) -> Result<Vec<u8>> {
    if marks.is_empty() {
        return Ok(img_bytes.to_vec());
    }
    let dyn_img: DynamicImage = image::load_from_memory(img_bytes)?;
    let mut rgb = dyn_img.to_rgb8();
    let (w, h) = rgb.dimensions();

    for m in marks {
        let cx = ((m.nx.clamp(0, 1000) as f32 / 1000.0) * w as f32) as i32;
        let cy = ((m.ny.clamp(0, 1000) as f32 / 1000.0) * h as f32) as i32;
        let r = 14i32;

        // Draw vivid red rectangle badge + white inner frame
        for dy in -r..=r {
            for dx in -r..=r {
                let px = cx + dx;
                let py = cy + dy;
                if px < 0 || py < 0 || px >= w as i32 || py >= h as i32 {
                    continue;
                }
                let border = dx.abs() >= r - 2 || dy.abs() >= r - 2;
                let inner = dx.abs() == r - 3 || dy.abs() == r - 3;
                if border {
                    rgb.put_pixel(px as u32, py as u32, Rgb([239, 68, 68]));
                } else if inner {
                    rgb.put_pixel(px as u32, py as u32, Rgb([255, 255, 255]));
                }
            }
        }
        // Paint tiny 3x5 bitmap digit(s) for mark id inside badge
        draw_tiny_number(&mut rgb, cx, cy, m.id, Rgb([255, 255, 255]), Rgb([220, 38, 38]));
    }

    let mut out = Cursor::new(Vec::new());
    DynamicImage::ImageRgb8(rgb).write_to(&mut out, ImageFormat::Jpeg)?;
    Ok(out.into_inner())
}

const DIGITS_3X5: [[u8; 5]; 10] = [
    [0b111, 0b101, 0b101, 0b101, 0b111], // 0
    [0b010, 0b110, 0b010, 0b010, 0b111], // 1
    [0b111, 0b001, 0b111, 0b100, 0b111], // 2
    [0b111, 0b001, 0b111, 0b001, 0b111], // 3
    [0b101, 0b101, 0b111, 0b001, 0b001], // 4
    [0b111, 0b100, 0b111, 0b001, 0b111], // 5
    [0b111, 0b100, 0b111, 0b101, 0b111], // 6
    [0b111, 0b001, 0b010, 0b010, 0b010], // 7
    [0b111, 0b101, 0b111, 0b101, 0b111], // 8
    [0b111, 0b101, 0b111, 0b001, 0b111], // 9
];

fn draw_tiny_number(img: &mut image::RgbImage, cx: i32, cy: i32, num: usize, fg: Rgb<u8>, bg: Rgb<u8>) {
    let s = num.to_string();
    let (w, h) = img.dimensions();
    let total_w = (s.len() as i32) * 8 - 2;
    let start_x = cx - total_w / 2;
    let start_y = cy - 5;

    for dy in -2..12 {
        for dx in -2..(total_w + 2) {
            let px = start_x + dx;
            let py = start_y + dy;
            if px >= 0 && py >= 0 && px < w as i32 && py < h as i32 {
                img.put_pixel(px as u32, py as u32, bg);
            }
        }
    }

    for (idx, ch) in s.chars().enumerate() {
        let Some(d) = ch.to_digit(10) else { continue };
        let glyph = DIGITS_3X5[d as usize];
        let ox = start_x + (idx as i32) * 8;
        for (row, &bits) in glyph.iter().enumerate() {
            for col in 0..3 {
                if (bits >> (2 - col)) & 1 == 1 {
                    for sy in 0..2 {
                        for sx in 0..2 {
                            let px = ox + col * 2 + sx;
                            let py = start_y + (row as i32) * 2 + sy;
                            if px >= 0 && py >= 0 && px < w as i32 && py < h as i32 {
                                img.put_pixel(px as u32, py as u32, fg);
                            }
                        }
                    }
                }
            }
        }
    }
}

/// Parse MAI-UI / Qwen-VL coordinate formats:
/// - `<answer>{"coordinate": [x, y]}</answer>`
/// - `{"point": [x, y]}` or `[x, y]` or `[x1, y1, x2, y2]` (normalized 0..1000).
pub fn parse_mai_coordinate(text: &str) -> Option<(f64, f64)> {
    static RE_PAIR: OnceLock<Regex> = OnceLock::new();
    static RE_BBOX: OnceLock<Regex> = OnceLock::new();
    let re_pair = RE_PAIR.get_or_init(|| {
        Regex::new(r#"(?:"coordinate"|"point")\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]"#).unwrap()
    });
    let re_bbox = RE_BBOX.get_or_init(|| {
        Regex::new(r"\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]").unwrap()
    });

    if let Some(c) = re_pair.captures(text) {
        let x: f64 = c[1].parse().ok()?;
        let y: f64 = c[2].parse().ok()?;
        return Some((x.clamp(0.0, 1000.0), y.clamp(0.0, 1000.0)));
    }
    if let Some(c) = re_bbox.captures(text) {
        let x1: f64 = c[1].parse().ok()?;
        let y1: f64 = c[2].parse().ok()?;
        let x2: f64 = c[3].parse().ok()?;
        let y2: f64 = c[4].parse().ok()?;
        return Some((((x1 + x2) * 0.5).clamp(0.0, 1000.0), ((y1 + y2) * 0.5).clamp(0.0, 1000.0)));
    }
    static RE_SIMPLE: OnceLock<Regex> = OnceLock::new();
    let re_simple = RE_SIMPLE.get_or_init(|| Regex::new(r"\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]").unwrap());
    if let Some(c) = re_simple.captures(text) {
        let x: f64 = c[1].parse().ok()?;
        let y: f64 = c[2].parse().ok()?;
        return Some((x.clamp(0.0, 1000.0), y.clamp(0.0, 1000.0)));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_timecode_ignores_top_bar_clock() {
        let items = vec![
            OcrItem { nx: 500, ny: 18, text: "14:25".into(), score: 0.99 },
            OcrItem { nx: 140, ny: 910, text: "01:12 / 05:30".into(), score: 0.98 },
        ];
        assert_eq!(parse_video_timecode_from_ocr(&items), Some((72, 330)));
    }

    #[test]
    fn test_mai_coordinate_parser() {
        assert_eq!(
            parse_mai_coordinate(r#"<think>icon</think><answer>{"coordinate": [642, 185]}</answer>"#),
            Some((642.0, 185.0))
        );
        assert_eq!(parse_mai_coordinate("bbox: [100, 200, 300, 400]"), Some((200.0, 300.0)));
    }

    #[test]
    fn test_duplicate_som_and_badge_drawing() {
        let img = DynamicImage::new_rgb8(200, 120);
        let mut buf = Cursor::new(Vec::new());
        img.write_to(&mut buf, ImageFormat::Jpeg).unwrap();
        let raw = buf.into_inner();

        let items = vec![
            OcrItem { nx: 200, ny: 500, text: "确认".into(), score: 0.95 },
            OcrItem { nx: 800, ny: 500, text: "确认".into(), score: 0.95 },
            OcrItem { nx: 500, ny: 100, text: "唯一标题".into(), score: 0.95 },
        ];
        let dups = find_duplicate_ocr_candidates(&items, 6);
        assert_eq!(dups.len(), 2);

        let annotated = annotate_som_badges(&raw, &dups).unwrap();
        let sig_before = frame_signature(&raw).unwrap();
        let sig_after = frame_signature(&annotated).unwrap();
        assert!(frame_diff_score(&sig_before, &sig_after) > 0.5);
    }
}
