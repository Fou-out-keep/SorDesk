use crate::frame::parse_mai_coordinate;
use anyhow::{anyhow, Result};
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use image::{imageops::FilterType, DynamicImage, GenericImageView, ImageFormat};
use reqwest::Client;
use serde_json::{json, Value};
use sordesk_protocol::AppConfig;
use std::io::Cursor;
use std::time::{Duration, Instant};

const MAI_SYSTEM_PROMPT: &str = r#"You are a GUI grounding agent. Output ONLY the exact coordinate in JSON inside <answer> tags, with NO explanation and NO thinking:
<answer>
{"coordinate": [x,y]}
</answer>"#;

fn is_local_url(url: &str) -> bool {
    let low = url.trim().to_lowercase();
    let stripped = low
        .strip_prefix("http://")
        .or_else(|| low.strip_prefix("https://"))
        .unwrap_or(&low);
    let host = stripped.split(&['/', ':'][..]).next().unwrap_or("");
    matches!(host, "127.0.0.1" | "localhost" | "::1")
        || host.starts_with("192.168.")
        || host.starts_with("10.")
        || host.starts_with("172.16.")
        || host.starts_with("172.17.")
}

fn encode_jpeg_max_w(img: &DynamicImage, max_w: u32) -> Result<Vec<u8>> {
    let (w, h) = img.dimensions();
    let resized = if w > max_w {
        let nh = ((h as f64) * (max_w as f64 / w as f64)).round().max(1.0) as u32;
        img.resize_exact(max_w, nh, FilterType::Triangle)
    } else {
        img.clone()
    };
    let mut cur = Cursor::new(Vec::new());
    resized.write_to(&mut cur, ImageFormat::Jpeg)?;
    Ok(cur.into_inner())
}

/// Pure-Rust External-API Visual GUI Icon Grounder (MAI-UI-8B / UI-TARS / Qwen-VL)
/// with 2-stage localized Zoom-In refinement for dense small desktop icons.
pub struct GuiGrounder;

impl GuiGrounder {
    pub fn status(cfg: &AppConfig) -> Value {
        let (eff_url, _, eff_model, reused) = cfg.resolved_gui_endpoint();
        if !eff_url.is_empty() {
            let mode = if reused { "primary_gateway" } else { "external" };
            let suffix = if reused { "复用主大脑网关" } else { "外部定位 API" };
            let m = if eff_model.is_empty() { "MAI-UI-8B" } else { &eff_model };
            json!({
                "available": true,
                "mode": mode,
                "engine": format!("{m} ({suffix})"),
                "external_configured": true,
                "reused_primary_gateway": reused,
                "external_base_url": eff_url,
                "model": eff_model,
            })
        } else {
            json!({
                "available": false,
                "mode": "main_brain_fallback",
                "engine": "未配置专用定位（自动由主大脑看图定位）",
                "external_configured": false,
                "reused_primary_gateway": false,
                "external_base_url": "",
                "model": "",
            })
        }
    }

    async fn query_once(
        base_url: &str,
        api_key: &str,
        model: &str,
        jpeg_bytes: &[u8],
        target_desc: &str,
    ) -> Result<(f64, f64)> {
        let mut builder = Client::builder().timeout(Duration::from_secs(35));
        if is_local_url(base_url) {
            builder = builder
                .no_proxy()
                .connect_timeout(Duration::from_millis(800));
        } else {
            builder = builder.connect_timeout(Duration::from_secs(10));
        }
        let client = builder.build()?;
        let url = format!("{}/chat/completions", base_url.trim_end_matches('/'));
        let b64 = B64_STD.encode(jpeg_bytes);
        let payload = json!({
            "model": model,
            "temperature": 0.0,
            "max_tokens": 64,
            "stream": false,
            "messages": [
                { "role": "system", "content": MAI_SYSTEM_PROMPT },
                {
                    "role": "user",
                    "content": [
                        { "type": "text", "text": target_desc },
                        { "type": "image_url", "image_url": { "url": format!("data:image/jpeg;base64,{b64}") } }
                    ]
                }
            ]
        });
        let mut req = client.post(&url).json(&payload);
        if !api_key.is_empty() {
            req = req.bearer_auth(api_key);
        }
        let resp = req.send().await?;
        if !resp.status().is_success() {
            let st = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(anyhow!("GUI Grounder HTTP {st}: {}", &body[..body.len().min(180)]));
        }
        let body: Value = resp.json().await?;
        let text = body["choices"][0]["message"]["content"]
            .as_str()
            .unwrap_or("");
        let (x1000, y1000) = parse_mai_coordinate(text)
            .ok_or_else(|| anyhow!("无法解析视觉定位坐标: {}", &text[..text.len().min(120)]))?;
        Ok(((x1000 / 1000.0).clamp(0.0, 1.0), (y1000 / 1000.0).clamp(0.0, 1.0)))
    }

    /// Locate `target_desc` on `screenshot_jpeg` returning normalized `(nx, ny)` in `[0.0, 1.0]`
    /// and elapsed ms. When `zoom_in = true`, crops a 40% high-res region around stage-1 hit
    /// for sub-pixel accuracy on tiny toolbar icons.
    pub async fn locate(
        cfg: &AppConfig,
        screenshot_jpeg: &[u8],
        target_desc: &str,
        zoom_in: bool,
    ) -> Result<(f64, f64, u64)> {
        let (eff_url, eff_key, eff_model, _) = cfg.resolved_gui_endpoint();
        if eff_url.is_empty() {
            return Err(anyhow!("未配置外部 GUI 视觉定位接口"));
        }
        let model = if eff_model.is_empty() {
            "MAI-UI-8B".to_string()
        } else {
            eff_model
        };
        let t0 = Instant::now();
        let dyn_img = image::load_from_memory(screenshot_jpeg)?;
        let stage1_jpg = encode_jpeg_max_w(&dyn_img, 1280)?;
        let (nx1, ny1) = Self::query_once(&eff_url, &eff_key, &model, &stage1_jpg, target_desc).await?;

        if !zoom_in {
            return Ok((nx1, ny1, t0.elapsed().as_millis() as u64));
        }

        // Stage 2: 40% localized crop centered on stage-1 coordinate
        let (w, h) = dyn_img.dimensions();
        let cw = ((w as f64 * 0.40).round() as u32).clamp(240, w);
        let ch = ((h as f64 * 0.40).round() as u32).clamp(180, h);
        let cx = (nx1 * w as f64).round() as i64;
        let cy = (ny1 * h as f64).round() as i64;
        let x0 = (cx - cw as i64 / 2).clamp(0, (w - cw) as i64) as u32;
        let y0 = (cy - ch as i64 / 2).clamp(0, (h - ch) as i64) as u32;
        let crop = dyn_img.crop_imm(x0, y0, cw, ch);
        if let Ok(crop_jpg) = encode_jpeg_max_w(&crop, 960) {
            if let Ok((rx, ry)) = Self::query_once(&eff_url, &eff_key, &model, &crop_jpg, target_desc).await {
                let final_nx = ((x0 as f64 + rx * cw as f64) / w as f64).clamp(0.0, 1.0);
                let final_ny = ((y0 as f64 + ry * ch as f64) / h as f64).clamp(0.0, 1.0);
                return Ok((final_nx, final_ny, t0.elapsed().as_millis() as u64));
            }
        }
        Ok((nx1, ny1, t0.elapsed().as_millis() as u64))
    }
}
