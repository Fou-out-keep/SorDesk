use anyhow::Result;
use image::{imageops::FilterType, DynamicImage, GenericImageView, ImageFormat, Rgb};
use regex::Regex;
use serde::{Deserialize, Serialize};
use sordesk_protocol::OcrItem;
use std::collections::HashMap;
use std::io::Cursor;
use std::sync::OnceLock;

/// Read decoded image pixel dimensions `(width, height)` cleanly without re-exporting `image` crate.
pub fn image_dimensions(img_bytes: &[u8]) -> Option<(u32, u32)> {
    image::load_from_memory(img_bytes)
        .ok()
        .map(|im| im.dimensions())
}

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

pub const TILE_COLS: usize = 8;
pub const TILE_ROWS: usize = 6;
pub const TILE_COUNT: usize = TILE_COLS * TILE_ROWS;

/// 8x6 spatial tile signatures (`8x6` grayscale per tile = 48 bytes/tile, computed in <0.5ms).
/// Powers both Phase-1 Incremental Tile PP-OCRv6 (`325ms -> 25-65ms`) and Phase-3 VLM Dirty-Patch delta!
#[derive(Debug, Clone)]
pub struct TileGridSignature {
    pub width: u32,
    pub height: u32,
    pub tiles: Vec<Vec<u8>>, // len == TILE_COUNT (48)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DirtyRegion {
    pub nx1: f64,
    pub ny1: f64,
    pub nx2: f64,
    pub ny2: f64,
    pub dirty_tiles: usize,
    pub total_tiles: usize,
    pub dirty_fraction: f32,
    pub max_tile_diff: f32,
}

/// Compute 8x6 tile signatures directly from an already-decoded `DynamicImage` (zero extra JPEG decode!).
pub fn compute_tile_signatures_from_image(img: &DynamicImage) -> Option<TileGridSignature> {
    let (w, h) = img.dimensions();
    if w < 32 || h < 24 {
        return None;
    }
    const CELL_W: usize = 8;
    const CELL_H: usize = 6;
    let luma = img
        .resize_exact((TILE_COLS * CELL_W) as u32, (TILE_ROWS * CELL_H) as u32, FilterType::Triangle)
        .to_luma8();
    let mut tiles = Vec::with_capacity(TILE_COUNT);
    for r in 0..TILE_ROWS {
        for c in 0..TILE_COLS {
            let mut buf = Vec::with_capacity(CELL_W * CELL_H);
            for y in (r * CELL_H)..((r + 1) * CELL_H) {
                for x in (c * CELL_W)..((c + 1) * CELL_W) {
                    buf.push(luma.get_pixel(x as u32, y as u32)[0]);
                }
            }
            tiles.push(buf);
        }
    }
    Some(TileGridSignature {
        width: w,
        height: h,
        tiles,
    })
}

/// Compute 8x6 tile signatures from a screenshot JPEG/PNG in <0.5ms.
pub fn compute_tile_signatures(img_bytes: &[u8]) -> Option<TileGridSignature> {
    let img = image::load_from_memory(img_bytes).ok()?;
    compute_tile_signatures_from_image(&img)
}

/// Compare two 4x3 tile grids and return the union bounding box of dirty tiles (if any).
pub fn diff_tile_signatures(
    prev: &TileGridSignature,
    curr: &TileGridSignature,
    tile_thresh: f32,
) -> DirtyRegion {
    if prev.width != curr.width
        || prev.height != curr.height
        || prev.tiles.len() != TILE_COUNT
        || curr.tiles.len() != TILE_COUNT
    {
        return DirtyRegion {
            nx1: 0.0,
            ny1: 0.0,
            nx2: 1.0,
            ny2: 1.0,
            dirty_tiles: TILE_COUNT,
            total_tiles: TILE_COUNT,
            dirty_fraction: 1.0,
            max_tile_diff: 255.0,
        };
    }

    let mut dirty = 0usize;
    let mut max_diff = 0.0f32;
    let mut min_c = TILE_COLS;
    let mut min_r = TILE_ROWS;
    let mut max_c = 0usize;
    let mut max_r = 0usize;

    for r in 0..TILE_ROWS {
        for c in 0..TILE_COLS {
            let idx = r * TILE_COLS + c;
            let d = frame_diff_score(&prev.tiles[idx], &curr.tiles[idx]);
            if d > max_diff {
                max_diff = d;
            }
            if d >= tile_thresh {
                dirty += 1;
                min_c = min_c.min(c);
                min_r = min_r.min(r);
                max_c = max_c.max(c);
                max_r = max_r.max(r);
            }
        }
    }

    if dirty == 0 {
        return DirtyRegion {
            nx1: 0.0,
            ny1: 0.0,
            nx2: 0.0,
            ny2: 0.0,
            dirty_tiles: 0,
            total_tiles: TILE_COUNT,
            dirty_fraction: 0.0,
            max_tile_diff: max_diff,
        };
    }

    DirtyRegion {
        nx1: min_c as f64 / TILE_COLS as f64,
        ny1: min_r as f64 / TILE_ROWS as f64,
        nx2: (max_c + 1) as f64 / TILE_COLS as f64,
        ny2: (max_r + 1) as f64 / TILE_ROWS as f64,
        dirty_tiles: dirty,
        total_tiles: TILE_COUNT,
        dirty_fraction: dirty as f32 / TILE_COUNT as f32,
        max_tile_diff: max_diff,
    }
}

/// Downscale a screenshot to a fast planning resolution (e.g. max width 960px, ~450 visual tokens)
/// while keeping 1:1 original resolution available for `ui_zoom` / Tier-3 localized grounding!
pub fn downscale_for_planning(img_bytes: &[u8], max_w: u32, quality: u8) -> Result<Vec<u8>> {
    let img = image::load_from_memory(img_bytes)?;
    let (w, h) = img.dimensions();
    let out_img = if w > max_w && max_w >= 320 {
        let nh = ((h as f64) * (max_w as f64 / w as f64)).round().max(28.0) as u32;
        let (rw, rh) = smart_resize_dims(max_w, nh, 28, 28 * 28 * 16, (max_w as u64) * (nh as u64));
        img.resize_exact(rw, rh, FilterType::Triangle)
    } else {
        img
    };
    let mut buf = Cursor::new(Vec::new());
    let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut buf, quality.clamp(50, 95));
    enc.encode_image(&out_img)?;
    Ok(buf.into_inner())
}

/// Crop ONLY the dirty region union (padded slightly for context) up to `max_side` (typically 384px, ~150 tokens)
/// so Phase-3 VLM steps append a tiny patch without invalidating the immutable Anchor Full-Frame KV-Cache!
pub fn crop_dirty_patch(img_bytes: &[u8], rect: &DirtyRegion, max_side: u32) -> Result<(Vec<u8>, [i32; 4])> {
    let pad = 0.03;
    let nx1 = (rect.nx1 - pad).clamp(0.0, 0.96);
    let ny1 = (rect.ny1 - pad).clamp(0.0, 0.96);
    let nx2 = (rect.nx2 + pad).clamp((nx1 + 0.04).min(1.0), 1.0);
    let ny2 = (rect.ny2 + pad).clamp((ny1 + 0.04).min(1.0), 1.0);
    let (jpg, _, _, _, _) = crop_region_hd(img_bytes, nx1, ny1, nx2, ny2, max_side)?;
    let norm_box = [
        (nx1 * 1000.0).round() as i32,
        (ny1 * 1000.0).round() as i32,
        (nx2 * 1000.0).round() as i32,
        (ny2 * 1000.0).round() as i32,
    ];
    Ok((jpg, norm_box))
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

/// Qwen-VL / UI-TARS `smart_resize`: align image dimensions to a multiple of `factor` (typically 28)
/// while clamping total pixels within `[min_pixels, max_pixels]` and preserving aspect ratio.
pub fn smart_resize_dims(
    w: u32,
    h: u32,
    factor: u32,
    min_pixels: u64,
    max_pixels: u64,
) -> (u32, u32) {
    let f = factor.max(1) as f64;
    let w_f = w.max(factor) as f64;
    let h_f = h.max(factor) as f64;
    let mut h_bar = ((h_f / f).round() * f).max(f);
    let mut w_bar = ((w_f / f).round() * f).max(f);
    let area = h_bar * w_bar;
    if area > max_pixels as f64 {
        let beta = (w_f * h_f / max_pixels as f64).sqrt();
        h_bar = ((h_f / beta / f).floor() * f).max(f);
        w_bar = ((w_f / beta / f).floor() * f).max(f);
    } else if area < min_pixels as f64 {
        let beta = (min_pixels as f64 / (w_f * h_f)).sqrt();
        h_bar = ((h_f * beta / f).ceil() * f).max(f);
        w_bar = ((w_f * beta / f).ceil() * f).max(f);
    }
    (w_bar as u32, h_bar as u32)
}

/// Crop a normalized `[x1, y1, x2, y2]` (`0.0..1.0`) region from a screenshot at native 1:1
/// resolution (up to `max_w`, factor-28 aligned) — powers Claude CUA-style `ui_zoom` & Zoom-In grounding.
/// Returns `(jpeg_bytes, crop_x0, crop_y0, crop_w, crop_h)` in original pixel space.
pub fn crop_region_hd(
    img_bytes: &[u8],
    x1_norm: f64,
    y1_norm: f64,
    x2_norm: f64,
    y2_norm: f64,
    max_w: u32,
) -> Result<(Vec<u8>, u32, u32, u32, u32)> {
    let img = image::load_from_memory(img_bytes)?;
    let (w, h) = img.dimensions();
    let nx1 = x1_norm.min(x2_norm).clamp(0.0, 0.98);
    let ny1 = y1_norm.min(y2_norm).clamp(0.0, 0.98);
    let nx2 = x1_norm.max(x2_norm).clamp((nx1 + 0.04).min(1.0), 1.0);
    let ny2 = y1_norm.max(y2_norm).clamp((ny1 + 0.04).min(1.0), 1.0);

    let x0 = ((nx1 * w as f64).floor() as u32).min(w.saturating_sub(2));
    let y0 = ((ny1 * h as f64).floor() as u32).min(h.saturating_sub(2));
    let x1 = ((nx2 * w as f64).ceil() as u32).clamp(x0 + 2, w);
    let y1 = ((ny2 * h as f64).ceil() as u32).clamp(y0 + 2, h);
    let cw = x1 - x0;
    let ch = y1 - y0;

    let crop = img.crop_imm(x0, y0, cw, ch);
    let out_img = if cw > max_w {
        let nh = ((ch as f64) * (max_w as f64 / cw as f64)).round().max(28.0) as u32;
        let (rw, rh) = smart_resize_dims(max_w, nh, 28, 28 * 28 * 4, (max_w as u64) * (nh as u64));
        crop.resize_exact(rw, rh, FilterType::CatmullRom)
    } else {
        crop
    };

    let mut buf = Cursor::new(Vec::new());
    let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut buf, 90);
    enc.encode_image(&out_img)?;
    Ok((buf.into_inner(), x0, y0, cw, ch))
}

/// Multi-protocol coordinate parser supporting:
/// - MAI-UI: `<answer>{"coordinate": [x, y]}</answer>`
/// - UI-TARS: `start_box='(x,y)'` / `<|box_start|>(x,y)<|box_end|>` / `point=[x,y]`
/// - Qwen-VL / Generic: `[x1, y1, x2, y2]` bbox center, `{"x":..., "y":...}`, `(x, y)`
/// Auto-normalizes `[0..1]`, `[0..1000]`, or pixel space `(resized_w, resized_h)` to `[0.0, 1.0]`.
pub fn parse_grounder_coordinate(text: &str, resized_w: u32, resized_h: u32) -> Option<(f64, f64)> {
    let normalize = |x: f64, y: f64| -> (f64, f64) {
        if x <= 1.0 && y <= 1.0 && x >= 0.0 && y >= 0.0 {
            (x, y)
        } else if x <= 1000.0 && y <= 1000.0 && x >= 0.0 && y >= 0.0 {
            (x / 1000.0, y / 1000.0)
        } else {
            let rw = (resized_w.max(1)) as f64;
            let rh = (resized_h.max(1)) as f64;
            ((x / rw).clamp(0.0, 1.0), (y / rh).clamp(0.0, 1.0))
        }
    };

    // Strip any `<think>...</think>` or `<thinking>...</thinking>` prefix so reasoning numbers never confuse regex
    let body = if let Some(idx) = text.rfind("</think>") {
        &text[idx + 8..]
    } else if let Some(idx) = text.rfind("</thinking>") {
        &text[idx + 11..]
    } else {
        text
    };

    // 1. UI-TARS `start_box='(x1,y1,x2,y2)'` or `start_box='(x,y)'`
    static RE_UITARS_BOX: OnceLock<Regex> = OnceLock::new();
    let re_uitars_box = RE_UITARS_BOX.get_or_init(|| {
        Regex::new(r"start_box\s*=\s*['\x22]?(?:<\|box_start\|>)?\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)(?:\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?))?\s*\)").unwrap()
    });
    if let Some(c) = re_uitars_box.captures(body) {
        let x1: f64 = c[1].parse().ok()?;
        let y1: f64 = c[2].parse().ok()?;
        if let (Some(mx2), Some(my2)) = (c.get(3), c.get(4)) {
            let x2: f64 = mx2.as_str().parse().ok()?;
            let y2: f64 = my2.as_str().parse().ok()?;
            return Some(normalize((x1 + x2) * 0.5, (y1 + y2) * 0.5));
        }
        return Some(normalize(x1, y1));
    }

    // 2. Named JSON pair: `"coordinate": [x, y]` / `"point": [x, y]` / `"bbox": [x1,y1,x2,y2]`
    static RE_PAIR: OnceLock<Regex> = OnceLock::new();
    let re_pair = RE_PAIR.get_or_init(|| {
        Regex::new(r#"(?:"coordinate"|"point"|"center")\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]"#).unwrap()
    });
    if let Some(c) = re_pair.captures(body) {
        return Some(normalize(c[1].parse().ok()?, c[2].parse().ok()?));
    }

    // 3. Explicit JSON object `{"x": ..., "y": ...}`
    static RE_XY_OBJ: OnceLock<Regex> = OnceLock::new();
    let re_xy_obj = RE_XY_OBJ.get_or_init(|| {
        Regex::new(r#""x"\s*:\s*(-?\d+(?:\.\d+)?)\s*,\s*"y"\s*:\s*(-?\d+(?:\.\d+)?)"#).unwrap()
    });
    if let Some(c) = re_xy_obj.captures(body) {
        return Some(normalize(c[1].parse().ok()?, c[2].parse().ok()?));
    }

    // 4. 4-number bbox `[x1, y1, x2, y2]`
    static RE_BBOX: OnceLock<Regex> = OnceLock::new();
    let re_bbox = RE_BBOX.get_or_init(|| {
        Regex::new(r"\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]").unwrap()
    });
    if let Some(c) = re_bbox.captures(body) {
        let x1: f64 = c[1].parse().ok()?;
        let y1: f64 = c[2].parse().ok()?;
        let x2: f64 = c[3].parse().ok()?;
        let y2: f64 = c[4].parse().ok()?;
        return Some(normalize((x1 + x2) * 0.5, (y1 + y2) * 0.5));
    }

    // 5. Simple `[x, y]` or `(x, y)`
    static RE_SIMPLE: OnceLock<Regex> = OnceLock::new();
    let re_simple = RE_SIMPLE.get_or_init(|| {
        Regex::new(r"[\[\(]\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*[\]\)]").unwrap()
    });
    if let Some(c) = re_simple.captures(body) {
        return Some(normalize(c[1].parse().ok()?, c[2].parse().ok()?));
    }
    None
}

/// Legacy wrapper kept for backward compatibility (returns `0..1000` pair).
pub fn parse_mai_coordinate(text: &str) -> Option<(f64, f64)> {
    parse_grounder_coordinate(text, 1000, 1000).map(|(nx, ny)| (nx * 1000.0, ny * 1000.0))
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

    #[test]
    fn test_tile_grid_dirty_region_and_patch() {
        let mut rgb = image::RgbImage::from_pixel(320, 180, Rgb([240, 240, 240]));
        let mut b1 = Cursor::new(Vec::new());
        DynamicImage::ImageRgb8(rgb.clone()).write_to(&mut b1, ImageFormat::Jpeg).unwrap();
        let bytes1 = b1.into_inner();

        // Modify ONLY top-left tile (x: 0..38, y: 0..28 on 320x180 -> tile (0,0) in 8x6 grid)
        for y in 0..28 {
            for x in 0..38 {
                rgb.put_pixel(x, y, Rgb([20, 40, 220]));
            }
        }
        let mut b2 = Cursor::new(Vec::new());
        DynamicImage::ImageRgb8(rgb).write_to(&mut b2, ImageFormat::Jpeg).unwrap();
        let bytes2 = b2.into_inner();

        let t1 = compute_tile_signatures(&bytes1).unwrap();
        let t2 = compute_tile_signatures(&bytes2).unwrap();
        let same = diff_tile_signatures(&t1, &t1, 1.8);
        assert_eq!(same.dirty_tiles, 0);

        let dirty = diff_tile_signatures(&t1, &t2, 1.8);
        assert_eq!(dirty.dirty_tiles, 1, "expected exactly 1 dirty tile, got {:?}", dirty);
        assert!(dirty.dirty_fraction < 0.05);
        let (patch_jpg, box_norm) = crop_dirty_patch(&bytes2, &dirty, 384).unwrap();
        assert!(!patch_jpg.is_empty());
        assert!(box_norm[2] <= 200 && box_norm[3] <= 250);
    }
}
