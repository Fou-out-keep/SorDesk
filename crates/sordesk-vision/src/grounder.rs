use crate::frame::{parse_grounder_coordinate, smart_resize_dims};
use anyhow::{anyhow, Result};
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use image::{imageops::FilterType, DynamicImage, GenericImageView};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sordesk_protocol::AppConfig;
use std::collections::HashMap;
use std::io::Cursor;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

const STAGE1_SYSTEM_PROMPT: &str = r#"You are a sub-pixel accurate GUI visual grounding engine.
Given a desktop screenshot and a target UI instruction, begin your response IMMEDIATELY with <answer> and output ONLY the exact target point in normalized 0.0..1000.0 coordinates (x=0 left edge, x=1000 right edge; y=0 top edge, y=1000 bottom edge; decimals like 516.7 allowed), with ZERO prose before or after.
If the instruction specifies a start point, caret position inside parentheses, slider percentage (e.g. 30% or 70% along slider), or specific word edge, return THAT exact point rather than the whole widget center:
<answer>
{"coordinate": [x, y]}
</answer>"#;

const STAGE2_ZOOM_SYSTEM_PROMPT: &str = r#"You are a sub-pixel accurate GUI visual grounding engine inspecting a 1:1 native-resolution ZOOMED-IN crop of the target desktop region.
Begin your response IMMEDIATELY with <answer> and output ONLY the exact target point in normalized 0.0..1000.0 coordinates relative to THIS cropped image (decimals like 482.5 allowed), with ZERO prose before or after.
If the instruction specifies a start word edge, caret inside parentheses, or exact slider percentage, return that precise sub-pixel point:
<answer>
{"coordinate": [x, y]}
</answer>"#;

fn model_patch_factor(model: &str) -> u32 {
    let low = model.trim().to_lowercase();
    // Qwen3-VL / Qwen4-VL / MAI-UI use patch_size=16, merge=2 -> factor=32; Qwen2.5-VL / UI-TARS use 28.
    if low.contains("qwen3") || low.contains("qwen4") || low.contains("mai-ui") {
        32
    } else {
        28
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GrounderHit {
    pub nx: f64,
    pub ny: f64,
    pub stage1_nx: f64,
    pub stage1_ny: f64,
    pub zoomed: bool,
    pub model: String,
    pub elapsed_ms: u64,
}

fn is_local_url(url: &str) -> bool {
    let low = url.trim().to_lowercase();
    let stripped = low
        .strip_prefix("http://")
        .or_else(|| low.strip_prefix("https://"))
        .unwrap_or(&low);
    let host = stripped.split(&['/', ':'][..]).next().unwrap_or("");
    matches!(host, "127.0.0.1" | "localhost" | "0.0.0.0" | "::1" | "[::1]")
        || host.starts_with("192.168.")
        || host.starts_with("10.")
        || host.starts_with("172.16.")
        || host.starts_with("172.17.")
}

fn endpoint_model_key(url: &str, model: &str) -> String {
    let low = url.trim().to_lowercase();
    let stripped = low
        .strip_prefix("http://")
        .or_else(|| low.strip_prefix("https://"))
        .unwrap_or(&low);
    let host = stripped.split('/').next().unwrap_or("");
    if host.is_empty() {
        String::new()
    } else {
        format!("{host}::{}", model.trim().to_lowercase())
    }
}

fn grounder_down_cache() -> &'static Mutex<HashMap<String, Instant>> {
    static CACHE: OnceLock<Mutex<HashMap<String, Instant>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn is_tripped(base_url: &str, model: &str) -> bool {
    let key = endpoint_model_key(base_url, model);
    if key.is_empty() {
        return false;
    }
    if let Ok(mut map) = grounder_down_cache().lock() {
        if let Some(&until) = map.get(&key) {
            if Instant::now() < until {
                return true;
            }
            map.remove(&key);
        }
    }
    false
}

fn mark_down(base_url: &str, model: &str, secs: u64) {
    let key = endpoint_model_key(base_url, model);
    if !key.is_empty() {
        if let Ok(mut map) = grounder_down_cache().lock() {
            map.insert(key, Instant::now() + Duration::from_secs(secs));
        }
    }
}

fn mark_up(base_url: &str, model: &str) {
    let key = endpoint_model_key(base_url, model);
    if !key.is_empty() {
        if let Ok(mut map) = grounder_down_cache().lock() {
            map.remove(&key);
        }
    }
}

fn detect_proxy() -> Option<String> {
    for var in ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"] {
        if let Ok(val) = std::env::var(var) {
            let clean = val.trim();
            if !clean.is_empty() {
                if let Some(rest) = clean.strip_prefix("socks://") {
                    return Some(format!("socks5://{rest}"));
                }
                return Some(clean.to_string());
            }
        }
    }
    #[cfg(unix)]
    {
        if let Ok(out) = std::process::Command::new("gsettings")
            .args(["get", "org.gnome.system.proxy", "mode"])
            .output()
        {
            if String::from_utf8_lossy(&out.stdout).contains("manual") {
                let host = std::process::Command::new("gsettings")
                    .args(["get", "org.gnome.system.proxy.http", "host"])
                    .output()
                    .ok()
                    .map(|o| {
                        String::from_utf8_lossy(&o.stdout)
                            .trim()
                            .trim_matches('\'')
                            .to_string()
                    })
                    .unwrap_or_default();
                let port = std::process::Command::new("gsettings")
                    .args(["get", "org.gnome.system.proxy.http", "port"])
                    .output()
                    .ok()
                    .and_then(|o| String::from_utf8_lossy(&o.stdout).trim().parse::<u16>().ok())
                    .unwrap_or(0);
                if !host.is_empty() && port > 0 {
                    return Some(format!("http://{host}:{port}"));
                }
            }
        }
    }
    None
}

fn pooled_grounder_client(base_url: &str) -> Result<Client> {
    if is_local_url(base_url) {
        static LOCAL: OnceLock<Client> = OnceLock::new();
        return Ok(LOCAL
            .get_or_init(|| {
                Client::builder()
                    .no_proxy()
                    .connect_timeout(Duration::from_millis(800))
                    .pool_max_idle_per_host(6)
                    .tcp_nodelay(true)
                    .build()
                    .expect("local grounder http client")
            })
            .clone());
    }
    static CLOUD: OnceLock<Client> = OnceLock::new();
    Ok(CLOUD
        .get_or_init(|| {
            let mut b = Client::builder()
                .connect_timeout(Duration::from_secs(10))
                .pool_max_idle_per_host(6)
                .tcp_nodelay(true)
                .user_agent("SorDesk/3.0");
            if let Some(p) = detect_proxy() {
                if let Ok(proxy) = reqwest::Proxy::all(&p) {
                    b = b.proxy(proxy);
                }
            }
            b.build().expect("cloud grounder http client")
        })
        .clone())
}

/// Encode image aligned to Qwen-VL / UI-TARS patch grid (factor=32 for Qwen3/4/MAI-UI, 28 for Qwen2.5-VL).
fn encode_smart_jpeg(
    img: &DynamicImage,
    factor: u32,
    max_pixels: u64,
    quality: u8,
) -> Result<(Vec<u8>, u32, u32)> {
    let (w, h) = img.dimensions();
    let min_px = (factor as u64) * (factor as u64) * 16;
    let (rw, rh) = smart_resize_dims(w, h, factor, min_px, max_pixels);
    let resized = if rw != w || rh != h {
        img.resize_exact(rw, rh, FilterType::CatmullRom)
    } else {
        img.clone()
    };
    let mut cur = Cursor::new(Vec::new());
    let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut cur, quality);
    enc.encode_image(&resized)?;
    Ok((cur.into_inner(), rw, rh))
}

fn encode_legacy_jpeg(img: &DynamicImage, max_w: u32) -> Result<(Vec<u8>, u32, u32)> {
    let (w, h) = img.dimensions();
    let (rw, rh) = if w > max_w {
        let nh = ((h as f64) * (max_w as f64 / w as f64)).round().max(1.0) as u32;
        (max_w, nh)
    } else {
        (w, h)
    };
    let resized = if rw != w || rh != h {
        img.resize_exact(rw, rh, FilterType::Triangle)
    } else {
        img.clone()
    };
    let mut cur = Cursor::new(Vec::new());
    resized.write_to(&mut cur, image::ImageFormat::Jpeg)?;
    Ok((cur.into_inner(), rw, rh))
}

/// Pure-Rust Multi-Protocol Visual GUI Grounder (v3.0):
/// - Pooled keep-alive HTTP client + GNOME desktop proxy + 30s local circuit breaker
/// - Automatic Local Grounder -> Cloud VLM Failover (zero dead-port stalls!)
/// - UI-TARS / Qwen-VL `smartResize` (factor=28) + Multi-Protocol Parser (MAI-UI / UI-TARS / Qwen-VL / JSON)
/// - 2-Stage 1:1 Native-Resolution Localized Zoom-In Cascade for tiny 4K toolbar icons
pub struct GuiGrounder;

impl GuiGrounder {
    pub fn status(cfg: &AppConfig) -> Value {
        let (eff_url, _, eff_model, reused) = cfg.resolved_gui_endpoint();
        let has_cloud_fallback = !cfg.openai_base_url.is_empty()
            && !cfg.openai_api_key.is_empty()
            && !cfg.openai_model.is_empty();
        if !eff_url.is_empty() {
            let mode = if reused { "primary_gateway" } else { "external" };
            let suffix = if reused { "复用主大脑网关" } else { "外部定位 API" };
            let m = if eff_model.is_empty() { "MAI-UI-8B" } else { &eff_model };
            json!({
                "available": true,
                "mode": mode,
                "engine": format!("{m} ({suffix})"),
                "protocol": cfg.gui_protocol,
                "cloud_failover_ready": has_cloud_fallback,
                "external_configured": true,
                "reused_primary_gateway": reused,
                "external_base_url": eff_url,
                "model": eff_model,
            })
        } else if !cfg.local_llm_base_url.is_empty() && !cfg.local_llm_model.is_empty() {
            json!({
                "available": true,
                "mode": "primary_vlm_direct",
                "engine": format!("{} (主大脑直连 · 2-Stage Zoom)", cfg.local_llm_model),
                "protocol": cfg.gui_protocol,
                "cloud_failover_ready": has_cloud_fallback,
                "external_configured": false,
                "reused_primary_gateway": true,
                "external_base_url": cfg.local_llm_base_url,
                "model": cfg.local_llm_model,
            })
        } else if has_cloud_fallback {
            json!({
                "available": true,
                "mode": "cloud_vlm_fallback",
                "engine": format!("{} (云端视觉定位兜底)", cfg.openai_model),
                "protocol": cfg.gui_protocol,
                "cloud_failover_ready": true,
                "external_configured": false,
                "reused_primary_gateway": false,
                "external_base_url": cfg.openai_base_url,
                "model": cfg.openai_model,
            })
        } else {
            json!({
                "available": false,
                "mode": "main_brain_fallback",
                "engine": "未配置专用定位（自动由主大脑看图定位）",
                "protocol": cfg.gui_protocol,
                "cloud_failover_ready": false,
                "external_configured": false,
                "reused_primary_gateway": false,
                "external_base_url": "",
                "model": "",
            })
        }
    }

    /// Build ordered candidate endpoints:
    /// - Local mode: Dedicated GUI Grounder (if set & healthy) -> Primary Local VLM ("主大脑直连") -> Cloud VLM failover.
    /// - Cloud mode: Cloud VLM -> Dedicated GUI Grounder -> Primary Local VLM.
    fn resolve_candidates(cfg: &AppConfig) -> Vec<(String, String, String)> {
        let mut out = Vec::new();
        let (eff_url, eff_key, eff_model, _) = cfg.resolved_gui_endpoint();
        let local_llm_ready = !cfg.local_llm_base_url.is_empty() && !cfg.local_llm_model.is_empty();
        let cloud_ready = !cfg.openai_base_url.is_empty()
            && !cfg.openai_api_key.is_empty()
            && !cfg.openai_model.is_empty();
        let prefer_cloud = matches!(
            cfg.default_brain_mode.trim().to_lowercase().as_str(),
            "openai" | "cloud" | "gpt"
        );

        let gui_ep = if !eff_url.is_empty() {
            let mdl = if eff_model.is_empty() {
                "MAI-UI-8B".to_string()
            } else {
                eff_model
            };
            Some((eff_url.clone(), eff_key, mdl))
        } else {
            None
        };
        let primary_ep = if local_llm_ready {
            Some((
                cfg.local_llm_base_url.clone(),
                cfg.local_llm_api_key.clone(),
                cfg.local_llm_model.clone(),
            ))
        } else {
            None
        };
        let cloud_ep = if cloud_ready {
            Some((
                cfg.openai_base_url.clone(),
                cfg.openai_api_key.clone(),
                cfg.openai_model.clone(),
            ))
        } else {
            None
        };

        fn push_unique(out: &mut Vec<(String, String, String)>, ep: (String, String, String)) {
            if !out.iter().any(|e| e.0 == ep.0 && e.2 == ep.2) {
                out.push(ep);
            }
        }

        if prefer_cloud {
            if let Some(cep) = cloud_ep {
                push_unique(&mut out, cep);
            }
            if let Some(ep) = gui_ep {
                if !(is_local_url(&ep.0) && is_tripped(&ep.0, &ep.2)) || out.is_empty() {
                    push_unique(&mut out, ep);
                }
            }
            if let Some(pep) = primary_ep {
                if !(is_local_url(&pep.0) && is_tripped(&pep.0, &pep.2)) || out.is_empty() {
                    push_unique(&mut out, pep);
                }
            }
        } else {
            if let Some(ep) = gui_ep {
                if !(is_local_url(&ep.0) && is_tripped(&ep.0, &ep.2)) {
                    push_unique(&mut out, ep);
                }
            }
            if let Some(pep) = primary_ep {
                if !(is_local_url(&pep.0) && is_tripped(&pep.0, &pep.2)) || out.is_empty() {
                    push_unique(&mut out, pep);
                }
            }
            if let Some(cep) = cloud_ep {
                push_unique(&mut out, cep);
            }
        }
        out
    }

    async fn query_once(
        base_url: &str,
        api_key: &str,
        model: &str,
        jpeg_bytes: &[u8],
        resized_w: u32,
        resized_h: u32,
        target_desc: &str,
        system_prompt: &str,
    ) -> Result<(f64, f64)> {
        let client = pooled_grounder_client(base_url)?;
        let url = format!("{}/chat/completions", base_url.trim_end_matches('/'));
        let b64 = B64_STD.encode(jpeg_bytes);
        let user_text = format!(
            "Target UI element to click: {target_desc}\nImage dimensions: {resized_w}x{resized_h}. Output ONLY <answer>{{\"coordinate\": [x, y]}}</answer>."
        );
        let mut payload = json!({
            "model": model,
            "temperature": 0.0,
            "max_tokens": 256,
            "stream": false,
            "messages": [
                { "role": "system", "content": system_prompt },
                {
                    "role": "user",
                    "content": [
                        { "type": "text", "text": user_text },
                        { "type": "image_url", "image_url": { "url": format!("data:image/jpeg;base64,{b64}") } }
                    ]
                }
            ]
        });
        if is_local_url(base_url) {
            // Fast deterministic grounding on local VLMs (Qwen4-35B-A3B / MAI-UI-8B):
            // 1. Disable long thinking traces (3x faster, prevents token truncation!)
            // 2. cache_prompt=false so one-shot zoom crops NEVER evict the main Agent's multi-turn KV-Cache!
            payload["enable_thinking"] = json!(false);
            payload["chat_template_kwargs"] = json!({"enable_thinking": false});
            payload["cache_prompt"] = json!(false);
        }
        let mut req = client
            .post(&url)
            .timeout(Duration::from_secs(35))
            .json(&payload);
        if !api_key.is_empty() {
            req = req.bearer_auth(api_key);
        }
        let resp = match req.send().await {
            Ok(r) => r,
            Err(e) => {
                if is_local_url(base_url) {
                    mark_down(base_url, model, 20);
                }
                return Err(e.into());
            }
        };
        if !resp.status().is_success() {
            let st = resp.status().as_u16();
            if is_local_url(base_url) && matches!(st, 502 | 503 | 504) {
                mark_down(base_url, model, 20);
            }
            let body = resp.text().await.unwrap_or_default();
            return Err(anyhow!(
                "GUI Grounder HTTP {st}: {}",
                &body[..body.len().min(180)]
            ));
        }
        mark_up(base_url, model);
        let body: Value = resp.json().await?;
        let text = body["choices"][0]["message"]["content"]
            .as_str()
            .unwrap_or("");
        parse_grounder_coordinate(text, resized_w, resized_h).ok_or_else(|| {
            anyhow!(
                "无法解析视觉定位坐标: {}",
                &text[..text.len().min(140)]
            )
        })
    }

    async fn query_with_failover(
        candidates: &[(String, String, String)],
        jpeg_bytes: &[u8],
        resized_w: u32,
        resized_h: u32,
        target_desc: &str,
        system_prompt: &str,
    ) -> Result<(f64, f64, String)> {
        let mut last_err = String::from("无可用 GUI 视觉定位接口");
        for (url, key, model) in candidates {
            if is_local_url(url) && is_tripped(url, model) && candidates.len() > 1 {
                continue;
            }
            match Self::query_once(
                url,
                key,
                model,
                jpeg_bytes,
                resized_w,
                resized_h,
                target_desc,
                system_prompt,
            )
            .await
            {
                Ok((nx, ny)) => return Ok((nx, ny, model.clone())),
                Err(e) => {
                    last_err = e.to_string();
                }
            }
        }
        Err(anyhow!("{last_err}"))
    }

    /// Legacy v2.9.3 single-pass 1280px downscale baseline (retained for exact A/B benchmarking!).
    pub async fn locate_legacy_single_pass(
        cfg: &AppConfig,
        screenshot_bytes: &[u8],
        target_desc: &str,
    ) -> Result<GrounderHit> {
        let candidates = Self::resolve_candidates(cfg);
        if candidates.is_empty() {
            return Err(anyhow!("未配置任何 GUI 视觉定位或云端 VLM 接口"));
        }
        let t0 = Instant::now();
        let dyn_img = image::load_from_memory(screenshot_bytes)?;
        let (jpg, rw, rh) = encode_legacy_jpeg(&dyn_img, 1280)?;
        let (nx, ny, model) = Self::query_with_failover(
            &candidates,
            &jpg,
            rw,
            rh,
            target_desc,
            STAGE1_SYSTEM_PROMPT,
        )
        .await?;
        Ok(GrounderHit {
            nx,
            ny,
            stage1_nx: nx,
            stage1_ny: ny,
            zoomed: false,
            model,
            elapsed_ms: t0.elapsed().as_millis() as u64,
        })
    }

    /// v3.0 High-Precision Grounder with `smartResize` (factor=28) + optional 1:1 native-resolution
    /// localized Zoom-In Stage-2 refinement + automatic Local->Cloud failover.
    pub async fn locate_detailed(
        cfg: &AppConfig,
        screenshot_bytes: &[u8],
        target_desc: &str,
        zoom_in: bool,
    ) -> Result<GrounderHit> {
        let candidates = Self::resolve_candidates(cfg);
        if candidates.is_empty() {
            return Err(anyhow!("未配置任何 GUI 视觉定位或云端 VLM 接口"));
        }
        let t0 = Instant::now();
        let dyn_img = image::load_from_memory(screenshot_bytes)?;
        let (w, h) = dyn_img.dimensions();

        let factor = candidates
            .first()
            .map(|c| model_patch_factor(&c.2))
            .unwrap_or(28);
        // Stage 1: patch-aligned smartResize (~1.55M px, crisp JPEG q=90)
        let (stage1_jpg, rw1, rh1) = encode_smart_jpeg(&dyn_img, factor, 1_550_000, 90)?;
        let (nx1, ny1, model) = Self::query_with_failover(
            &candidates,
            &stage1_jpg,
            rw1,
            rh1,
            target_desc,
            STAGE1_SYSTEM_PROMPT,
        )
        .await?;

        if !zoom_in {
            return Ok(GrounderHit {
                nx: nx1,
                ny: ny1,
                stage1_nx: nx1,
                stage1_ny: ny1,
                zoomed: false,
                model,
                elapsed_ms: t0.elapsed().as_millis() as u64,
            });
        }

        // Stage 2: 34% 1:1 native-resolution crop centered on Stage-1 hit!
        // Preserves microscopic 18x23px icons on 3.5K/4K/5K screens without blur.
        let cw = ((w as f64 * 0.34).round() as u32).clamp(448.min(w), 1288.min(w));
        let ch = ((h as f64 * 0.34).round() as u32).clamp(336.min(h), 952.min(h));
        let cx = (nx1 * w as f64).round() as i64;
        let cy = (ny1 * h as f64).round() as i64;
        let x0 = (cx - cw as i64 / 2).clamp(0, (w - cw) as i64) as u32;
        let y0 = (cy - ch as i64 / 2).clamp(0, (h - ch) as i64) as u32;
        let crop = dyn_img.crop_imm(x0, y0, cw, ch);

        let factor2 = model_patch_factor(&model);
        if let Ok((crop_jpg, rw2, rh2)) = encode_smart_jpeg(&crop, factor2, 1_150_000, 92) {
            if let Ok((rx, ry, m2)) = Self::query_with_failover(
                &candidates,
                &crop_jpg,
                rw2,
                rh2,
                target_desc,
                STAGE2_ZOOM_SYSTEM_PROMPT,
            )
            .await
            {
                let final_nx = ((x0 as f64 + rx * cw as f64) / w as f64).clamp(0.0, 1.0);
                let final_ny = ((y0 as f64 + ry * ch as f64) / h as f64).clamp(0.0, 1.0);
                return Ok(GrounderHit {
                    nx: final_nx,
                    ny: final_ny,
                    stage1_nx: nx1,
                    stage1_ny: ny1,
                    zoomed: true,
                    model: m2,
                    elapsed_ms: t0.elapsed().as_millis() as u64,
                });
            }
        }

        Ok(GrounderHit {
            nx: nx1,
            ny: ny1,
            stage1_nx: nx1,
            stage1_ny: ny1,
            zoomed: false,
            model,
            elapsed_ms: t0.elapsed().as_millis() as u64,
        })
    }

    /// Locate `target_desc` on `screenshot_jpeg` returning normalized `(nx, ny)` in `[0.0, 1.0]` and elapsed ms.
    pub async fn locate(
        cfg: &AppConfig,
        screenshot_jpeg: &[u8],
        target_desc: &str,
        zoom_in: bool,
    ) -> Result<(f64, f64, u64)> {
        let hit = Self::locate_detailed(cfg, screenshot_jpeg, target_desc, zoom_in).await?;
        Ok((hit.nx, hit.ny, hit.elapsed_ms))
    }
}
