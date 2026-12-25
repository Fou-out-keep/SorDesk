use super::{Tool, ToolContext};
use crate::grounding_router::resolve_target_unified;
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use base64::{engine::general_purpose::STANDARD as B64_STD, Engine};
use serde_json::{json, Value};
use sordesk_vision::{crop_region_hd, frame_diff_score, frame_signature, local_patch_signature};
use std::time::Duration;

fn norm_coord(v: f64) -> f64 {
    if v > 1.0 {
        (v / 1000.0).clamp(0.0, 1.0)
    } else {
        v.clamp(0.0, 1.0)
    }
}

async fn click_with_diff(
    ctx: &ToolContext,
    nx: f64,
    ny: f64,
    button: &str,
    clicks: u32,
) -> Result<(f64, f64, f32, f32)> {
    let before = ctx.desktop.latest_frame().map(|(j, _, _, _)| j);
    let b_global = before.as_deref().and_then(frame_signature);
    let b_local = before
        .as_deref()
        .and_then(|j| local_patch_signature(j, nx * 1000.0, ny * 1000.0));

    let (px, py) = ctx.desktop.click_norm(nx, ny, button, clicks).await?;
    // Phase-1 Adaptive settle: poll every 45ms up to 360ms, returning early once visual reaction settles!
    let mut g_diff = 10.0f32;
    let mut l_diff = 10.0f32;
    let mut saw_change = false;
    let mut prev_g = b_global.clone();
    for _ in 0..8 {
        tokio::time::sleep(Duration::from_millis(45)).await;
        let after = ctx.desktop.latest_frame().map(|(j, _, _, _)| j);
        let a_global = after.as_deref().and_then(frame_signature);
        let a_local = after
            .as_deref()
            .and_then(|j| local_patch_signature(j, nx * 1000.0, ny * 1000.0));
        g_diff = match (b_global.as_deref(), a_global.as_deref()) {
            (Some(a), Some(b)) => frame_diff_score(a, b),
            _ => 10.0,
        };
        l_diff = match (b_local.as_deref(), a_local.as_deref()) {
            (Some(a), Some(b)) => frame_diff_score(a, b),
            _ => 10.0,
        };
        if g_diff >= 0.8 || l_diff >= 1.2 {
            if saw_change {
                if let (Some(p), Some(cur)) = (prev_g.as_deref(), a_global.as_deref()) {
                    if frame_diff_score(p, cur) < 0.55 {
                        break;
                    }
                }
            }
            saw_change = true;
        }
        prev_g = a_global;
    }
    Ok((px, py, g_diff, l_diff))
}

async fn resolve_with_cached_perception(
    ctx: &ToolContext,
    target: &str,
    force_zoom: bool,
) -> Result<crate::grounding_router::ResolvedTarget> {
    let (jpeg, _, _, _) = ctx
        .desktop
        .latest_frame()
        .ok_or_else(|| anyhow!("尚无最新桌面截屏，请先启用桌面控屏"))?;
    let cfg = ctx.config.read().await.clone();
    let ui_elements = ctx.latest_ui_elements.read().await.clone();
    let som_marks = ctx.latest_som_marks.read().await.clone();
    let mut ocr_items = ctx.latest_ocr_items.read().await.clone();
    if ocr_items.is_empty() && !force_zoom {
        let ocr = ctx.ocr.clone();
        let img = jpeg.clone();
        ocr_items = tokio::task::spawn_blocking(move || {
            ocr.recognize_incremental(&img).map(|(items, _)| items).unwrap_or_default()
        })
        .await
        .unwrap_or_default();
    }
    resolve_target_unified(&cfg, target, &jpeg, &ui_elements, &ocr_items, &som_marks, force_zoom).await
}

/// Unified ACI Primitive #4 (`ui_click`):
/// Replaces 6 fragmented click tools with one clean semantic click primitive powered by
/// `UnifiedGroundingRouter` (Tier 0 DOM/UIA -> Tier 1 220ms OCR+SoM -> Tier 2 Grounder -> Auto Tier 3 Zoom-In retry!).
pub struct UiClickTool;

#[async_trait]
impl Tool for UiClickTool {
    fn name(&self) -> &str {
        "ui_click"
    }
    fn description(&self) -> &str {
        "统一智能点击：传 target（文字/图标描述/#编号/[DOM编号]）由四级路由器自动精准定位并点击；点击无变化时自动触发 1:1 局部放大重击；也可直接传 x,y (0..1000)"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target": { "type": "string", "description": "语义目标（如 \"搜索\"、\"#2\"、\"[5]\"、\"右上角蓝色设置图标\"）" },
                "x": { "type": "number", "description": "可选归一化 X 坐标 (0..1000)" },
                "y": { "type": "number", "description": "可选归一化 Y 坐标 (0..1000)" },
                "button": { "type": "string", "default": "left" },
                "clicks": { "type": "integer", "default": 1 }
            }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let button = args["button"].as_str().unwrap_or("left");
        let clicks = args["clicks"].as_u64().unwrap_or(1) as u32;
        let target = args["target"]
            .as_str()
            .or_else(|| args["text"].as_str())
            .or_else(|| args["description"].as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty());

        if let Some(t) = target {
            let mut hit = resolve_with_cached_perception(ctx, t, false).await?;
            let (mut px, mut py, mut gd, mut ld) =
                click_with_diff(ctx, hit.nx, hit.ny, button, clicks).await?;

            // Self-healing Tier-3 auto Zoom-In retry if non-zoom click had zero visual reaction!
            let mut retried_zoom = false;
            if !hit.zoomed && gd < 0.45 && ld < 0.80 {
                if let Ok(z_hit) = resolve_with_cached_perception(ctx, t, true).await {
                    let dist = ((z_hit.nx - hit.nx).powi(2) + (z_hit.ny - hit.ny).powi(2)).sqrt();
                    if dist > 0.008 {
                        if let Ok((px2, py2, gd2, ld2)) =
                            click_with_diff(ctx, z_hit.nx, z_hit.ny, button, clicks).await
                        {
                            hit = z_hit;
                            px = px2;
                            py = py2;
                            gd = gd2;
                            ld = ld2;
                            retried_zoom = true;
                        }
                    }
                }
            }

            return Ok(json!({
                "ok": true,
                "target": t,
                "tier": hit.tier,
                "matched": hit.matched_label,
                "zoomed": hit.zoomed,
                "retried_zoom": retried_zoom,
                "nx": (hit.nx * 1000.0).round() as i32,
                "ny": (hit.ny * 1000.0).round() as i32,
                "x": px.round(),
                "y": py.round(),
                "global_diff": (gd * 100.0).round() / 100.0,
                "local_diff": (ld * 100.0).round() / 100.0,
                "ground_ms": hit.elapsed_ms,
            }));
        }

        if let (Some(x), Some(y)) = (args["x"].as_f64(), args["y"].as_f64()) {
            let nx = norm_coord(x);
            let ny = norm_coord(y);
            let (px, py, gd, ld) = click_with_diff(ctx, nx, ny, button, clicks).await?;
            return Ok(json!({
                "ok": true,
                "tier": "direct_coord",
                "x": px.round(),
                "y": py.round(),
                "global_diff": (gd * 100.0).round() / 100.0,
                "local_diff": (ld * 100.0).round() / 100.0,
            }));
        }

        Err(anyhow!("ui_click requires `target` or (`x`, `y`)"))
    }
}

/// Unified ACI Primitive #5 (`ui_type`):
/// Optional target focus (via 4-tier `UnifiedGroundingRouter`) + persistent clipboard paste + optional Enter.
pub struct UiTypeTool;

#[async_trait]
impl Tool for UiTypeTool {
    fn name(&self) -> &str {
        "ui_type"
    }
    fn description(&self) -> &str {
        "统一输入文本（支持中英文/网址，若传 target 自动先定位点击输入框再粘贴，enter=true 回车提交）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string", "description": "要输入的文本" },
                "target": { "type": "string", "description": "可选输入框语义目标（不传则直接向当前焦点输入）" },
                "clear": { "type": "boolean", "default": false, "description": "是否先 Ctrl+A 清空原内容" },
                "enter": { "type": "boolean", "default": false, "description": "输入后是否按回车" }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let text = args["text"].as_str().unwrap_or("");
        if text.is_empty() {
            return Err(anyhow!("Missing required field: text"));
        }
        let target = args["target"]
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let clear = args["clear"].as_bool().unwrap_or(false);
        let enter = args["enter"]
            .as_bool()
            .or_else(|| args["press_enter"].as_bool())
            .unwrap_or(false);

        let mut tier = "focused_input".to_string();
        if let Some(t) = target {
            let hit = resolve_with_cached_perception(ctx, t, false).await?;
            tier = hit.tier.clone();
            ctx.desktop.click_norm(hit.nx, hit.ny, "left", 1).await?;
            tokio::time::sleep(Duration::from_millis(120)).await;
        } else if let (Some(x), Some(y)) = (args["x"].as_f64(), args["y"].as_f64()) {
            tier = "direct_coord".to_string();
            ctx.desktop
                .click_norm(norm_coord(x), norm_coord(y), "left", 1)
                .await?;
            tokio::time::sleep(Duration::from_millis(120)).await;
        }

        if clear {
            let _ = ctx
                .desktop
                .press_combo(&["Control_L".into(), "a".into()])
                .await;
            tokio::time::sleep(Duration::from_millis(50)).await;
        }

        let pasted = ctx.desktop.paste_text(text, false, enter).await?;
        Ok(json!({
            "ok": true,
            "tier": tier,
            "pasted": pasted,
            "enter": enter,
            "chars": text.chars().count(),
        }))
    }
}

/// Claude Computer Use-inspired ACI Primitive #9 (`ui_zoom`):
/// Crops a 1:1 native-resolution HD region `[x1, y1, x2, y2]` (`0..1000`) from the live screen
/// so the brain can inspect tiny toolbar icons, dense tables, or small error messages.
pub struct UiZoomTool;

#[async_trait]
impl Tool for UiZoomTool {
    fn name(&self) -> &str {
        "ui_zoom"
    }
    fn description(&self) -> &str {
        "局部高清放大镜：裁剪屏幕 [x1,y1,x2,y2] (0..1000) 区域以 1:1 原始清晰度返回给下一轮精读小图标或小字"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "x1": { "type": "number", "description": "左上角 X (0..1000)" },
                "y1": { "type": "number", "description": "左上角 Y (0..1000)" },
                "x2": { "type": "number", "description": "右下角 X (0..1000)" },
                "y2": { "type": "number", "description": "右下角 Y (0..1000)" }
            },
            "required": ["x1", "y1", "x2", "y2"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let (jpeg, _, w, h) = ctx
            .desktop
            .latest_frame()
            .ok_or_else(|| anyhow!("尚无最新桌面截屏"))?;
        let x1 = norm_coord(args["x1"].as_f64().unwrap_or(200.0));
        let y1 = norm_coord(args["y1"].as_f64().unwrap_or(200.0));
        let x2 = norm_coord(args["x2"].as_f64().unwrap_or(800.0));
        let y2 = norm_coord(args["y2"].as_f64().unwrap_or(800.0));
        let (crop_jpg, px0, py0, cw, ch) = crop_region_hd(&jpeg, x1, y1, x2, y2, 1008)?;
        let b64 = B64_STD.encode(&crop_jpg);
        Ok(json!({
            "ok": true,
            "screen_size": [w, h],
            "crop_px": [px0, py0, cw, ch],
            "region_norm_1000": [
                (x1 * 1000.0).round() as i32,
                (y1 * 1000.0).round() as i32,
                (x2 * 1000.0).round() as i32,
                (y2 * 1000.0).round() as i32
            ],
            "__zoom_image_b64": b64,
        }))
    }
}

/// Unified ACI Primitive #12 (`host_ops`):
/// Consolidates telemetry, privacy screen, lock screen, virtual display, release mouse takeover, and clipboard.
pub struct HostOpsTool;

#[async_trait]
impl Tool for HostOpsTool {
    fn name(&self) -> &str {
        "host_ops"
    }
    fn description(&self) -> &str {
        "宿主机运维与剪贴板：op 支持 telemetry(显存内存状态)/privacy_on/privacy_off/lock/virtual_display/enable_portal(弹出控屏授权)/release_mouse/clipboard_read/clipboard_write"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "op": { "type": "string", "description": "操作名：telemetry / privacy_on / privacy_off / lock / virtual_display / enable_portal / release_mouse / clipboard_read / clipboard_write" },
                "text": { "type": "string", "description": "clipboard_write 时写入的文本" }
            },
            "required": ["op"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let op = args["op"]
            .as_str()
            .or_else(|| args["action"].as_str())
            .unwrap_or("telemetry")
            .trim()
            .to_lowercase();
        match op.as_str() {
            "telemetry" | "status" => {
                let cfg = ctx.config.read().await;
                let asr = if cfg.asr_model.is_empty() {
                    "SenseVoice-Small Rust"
                } else {
                    &cfg.asr_model
                };
                let tel = ctx
                    .display_ops
                    .quick_telemetry(ctx.portal_summary(), &cfg.local_llm_model, asr)
                    .await;
                Ok(serde_json::to_value(tel)?)
            }
            "privacy_on" => Ok(serde_json::to_value(ctx.display_ops.set_privacy_screen(true).await)?),
            "privacy_off" => Ok(serde_json::to_value(ctx.display_ops.set_privacy_screen(false).await)?),
            "lock" | "lock_screen" => Ok(serde_json::to_value(ctx.display_ops.lock_screen().await)?),
            "virtual_display" => Ok(serde_json::to_value(ctx.display_ops.virtual_display_status())?),
            "enable_portal" | "enable_desktop_control" | "start_portal" => {
                let st = ctx.desktop.start(false).await?;
                Ok(json!({ "ok": st["active"].as_bool().unwrap_or(false), "portal": st }))
            }
            "release_mouse" | "stop_portal" => {
                let st = ctx.desktop.stop().await?;
                Ok(json!({ "ok": true, "message": "已释放桌面与鼠标接管", "portal": st }))
            }
            "clipboard_read" => {
                let txt = ctx.desktop.get_clipboard()?;
                Ok(json!({ "ok": true, "text": txt }))
            }
            "clipboard_write" => {
                let txt = args["text"].as_str().unwrap_or("");
                ctx.desktop.set_clipboard(txt)?;
                Ok(json!({ "ok": true, "chars": txt.chars().count() }))
            }
            other => Err(anyhow!("Unsupported host_ops op: {other}")),
        }
    }
}
