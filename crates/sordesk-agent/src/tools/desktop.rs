use super::browser_cdp::try_cdp_video_seek;
use super::{Tool, ToolContext};
use anyhow::{anyhow, Result};
use async_trait::async_trait;
use serde_json::{json, Value};
use sordesk_protocol::OcrItem;
use sordesk_vision::{
    frame_diff_score, frame_signature, local_patch_signature, parse_video_timecode_from_ocr,
    GuiGrounder,
};
use std::time::Duration;

fn norm_coord(v: f64) -> f64 {
    if v > 1.0 {
        (v / 1000.0).clamp(0.0, 1.0)
    } else {
        v.clamp(0.0, 1.0)
    }
}

fn fuzzy_find_ocr<'a>(items: &'a [OcrItem], query: &str) -> Option<&'a OcrItem> {
    let q = query.trim().to_lowercase();
    if q.is_empty() {
        return None;
    }
    // 1. Exact case-insensitive match
    if let Some(hit) = items.iter().find(|it| it.text.trim().to_lowercase() == q) {
        return Some(hit);
    }
    // 2a. Full query contained in OCR item (favor tightest/shortest button label)
    let mut contains_q: Vec<&OcrItem> = items
        .iter()
        .filter(|it| it.text.trim().to_lowercase().contains(&q))
        .collect();
    contains_q.sort_by_key(|it| it.text.len());
    if let Some(hit) = contains_q.first() {
        return Some(*hit);
    }
    // 2b. OCR item contained inside a longer query (require >=50% query coverage & favor LONGEST match!)
    let q_char_len = q.chars().count();
    let min_cov = (q_char_len / 2).max(2);
    let mut covered_by_q: Vec<&OcrItem> = items
        .iter()
        .filter(|it| {
            let t = it.text.trim().to_lowercase();
            let tc = t.chars().count();
            tc >= min_cov && q.contains(&t)
        })
        .collect();
    covered_by_q.sort_by(|a, b| b.text.len().cmp(&a.text.len()));
    if let Some(hit) = covered_by_q.first() {
        return Some(*hit);
    }
    // 3. Character overlap ratio >= 0.65
    let q_chars: Vec<char> = q.chars().filter(|c| !c.is_whitespace()).collect();
    if q_chars.len() < 2 {
        return None;
    }
    let mut best: Option<(f32, &OcrItem)> = None;
    for it in items {
        let t = it.text.to_lowercase();
        let matched = q_chars.iter().filter(|&&c| t.contains(c)).count();
        let ratio = matched as f32 / q_chars.len() as f32;
        if ratio >= 0.65 && best.map(|(r, _)| ratio > r).unwrap_or(true) {
            best = Some((ratio, it));
        }
    }
    best.map(|(_, it)| it)
}

async fn run_ocr_on_latest(ctx: &ToolContext) -> Result<(Vec<u8>, Vec<OcrItem>)> {
    let (jpeg, _, _, _) = ctx
        .desktop
        .latest_frame()
        .ok_or_else(|| anyhow!("桌面控屏未开启或暂无画面，请先调用 enable_desktop_control"))?;
    let ocr = ctx.ocr.clone();
    let img_clone = jpeg.clone();
    let items = tokio::task::spawn_blocking(move || ocr.recognize_sync(&img_clone)).await??;
    Ok((jpeg, items))
}

async fn click_with_diff_check(
    ctx: &ToolContext,
    nx: f64,
    ny: f64,
    button: &str,
    clicks: u32,
) -> Result<(f32, f32)> {
    let before = ctx.desktop.latest_frame().map(|f| f.0);
    let before_global = before.as_deref().and_then(frame_signature);
    let before_local = before
        .as_deref()
        .and_then(|b| local_patch_signature(b, nx * 1000.0, ny * 1000.0));

    ctx.desktop.click_norm(nx, ny, button, clicks).await?;
    tokio::time::sleep(Duration::from_millis(240)).await;

    let after = ctx.desktop.latest_frame().map(|f| f.0);
    let global_diff = match (before_global.as_deref(), after.as_deref().and_then(frame_signature).as_deref()) {
        (Some(a), Some(b)) => frame_diff_score(a, b),
        _ => 10.0,
    };
    let local_diff = match (
        before_local.as_deref(),
        after
            .as_deref()
            .and_then(|b| local_patch_signature(b, nx * 1000.0, ny * 1000.0))
            .as_deref(),
    ) {
        (Some(a), Some(b)) => frame_diff_score(a, b),
        _ => 10.0,
    };
    Ok((global_diff, local_diff))
}

pub struct EnableDesktopControlTool;

#[async_trait]
impl Tool for EnableDesktopControlTool {
    fn name(&self) -> &str {
        "enable_desktop_control"
    }
    fn description(&self) -> &str {
        "启动宿主机桌面画面捕获与键鼠注入授权（Linux Wayland Portal / Windows Win32）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": { "force_reprompt": { "type": "boolean" } }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let force = args["force_reprompt"].as_bool().unwrap_or(false);
        ctx.desktop.start(force).await
    }
}

pub struct DesktopClickTool;

#[async_trait]
impl Tool for DesktopClickTool {
    fn name(&self) -> &str {
        "desktop_click"
    }
    fn description(&self) -> &str {
        "按 0..1000 归一化坐标点击屏幕指定位置并检测画面变化"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "x": { "type": "number" },
                "y": { "type": "number" },
                "button": { "type": "string", "default": "left" },
                "clicks": { "type": "integer", "default": 1 }
            },
            "required": ["x", "y"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let nx = norm_coord(args["x"].as_f64().unwrap_or(500.0));
        let ny = norm_coord(args["y"].as_f64().unwrap_or(500.0));
        let btn = args["button"].as_str().unwrap_or("left");
        let clicks = args["clicks"].as_u64().unwrap_or(1) as u32;
        let (gd, ld) = click_with_diff_check(ctx, nx, ny, btn, clicks).await?;
        Ok(json!({ "ok": true, "nx": (nx * 1000.0).round(), "ny": (ny * 1000.0).round(), "global_diff": gd, "local_diff": ld }))
    }
}

pub struct DesktopClickAndTypeTool;

#[async_trait]
impl Tool for DesktopClickAndTypeTool {
    fn name(&self) -> &str {
        "desktop_click_and_type"
    }
    fn description(&self) -> &str {
        "一步到位：点击指定坐标 (0..1000) 并输入/粘贴文字（可选清空与回车）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "x": { "type": "number" },
                "y": { "type": "number" },
                "text": { "type": "string" },
                "clear_first": { "type": "boolean" },
                "press_enter": { "type": "boolean" }
            },
            "required": ["x", "y", "text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let nx = norm_coord(args["x"].as_f64().unwrap_or(500.0));
        let ny = norm_coord(args["y"].as_f64().unwrap_or(500.0));
        let text = args["text"].as_str().unwrap_or("");
        let clear = args["clear_first"].as_bool().unwrap_or(false);
        let enter = args["press_enter"].as_bool().unwrap_or(false);
        ctx.desktop.click_norm(nx, ny, "left", 1).await?;
        tokio::time::sleep(Duration::from_millis(80)).await;
        if clear {
            ctx.desktop
                .press_combo(&["Control_L".into(), "a".into()])
                .await?;
            tokio::time::sleep(Duration::from_millis(40)).await;
            ctx.desktop.tap_key("BackSpace").await?;
        }
        ctx.desktop.paste_text(text, false, enter).await?;
        Ok(json!({ "ok": true, "typed": text, "enter": enter }))
    }
}

pub struct DesktopOcrClickTool;

#[async_trait]
impl Tool for DesktopOcrClickTool {
    fn name(&self) -> &str {
        "desktop_ocr_click"
    }
    fn description(&self) -> &str {
        "通过内置 PP-OCRv6 定位屏幕文字并精准点击（未命中自动回退至外部视觉定位）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "button": { "type": "string", "default": "left" },
                "clicks": { "type": "integer", "default": 1 }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let query = args["target"]
            .as_str()
            .or_else(|| args["text"].as_str())
            .unwrap_or("")
            .trim();
        let btn = args["button"].as_str().unwrap_or("left");
        let clicks = args["clicks"].as_u64().unwrap_or(1) as u32;
        let (jpeg, items) = run_ocr_on_latest(ctx).await?;
        if let Some(hit) = fuzzy_find_ocr(&items, query) {
            let nx = hit.nx as f64 / 1000.0;
            let ny = hit.ny as f64 / 1000.0;
            let (gd, ld) = click_with_diff_check(ctx, nx, ny, btn, clicks).await?;
            return Ok(json!({
                "ok": true,
                "method": "ppocrv6",
                "matched_text": hit.text,
                "nx": hit.nx,
                "ny": hit.ny,
                "global_diff": gd,
                "local_diff": ld
            }));
        }
        // Fallback to external MAI-UI GUI Grounder if configured
        let cfg = ctx.config.read().await.clone();
        if let Ok((nx, ny, ms)) = GuiGrounder::locate(&cfg, &jpeg, query, false).await {
            let (gd, ld) = click_with_diff_check(ctx, nx, ny, btn, clicks).await?;
            return Ok(json!({
                "ok": true,
                "method": "gui_grounder_fallback",
                "nx": (nx * 1000.0).round(),
                "ny": (ny * 1000.0).round(),
                "ground_ms": ms,
                "global_diff": gd,
                "local_diff": ld
            }));
        }
        Ok(json!({ "ok": false, "error": format!("屏幕上未找到文字: {query}") }))
    }
}

pub struct DesktopOcrClickAndTypeTool;

#[async_trait]
impl Tool for DesktopOcrClickAndTypeTool {
    fn name(&self) -> &str {
        "desktop_ocr_click_and_type"
    }
    fn description(&self) -> &str {
        "OCR 定位文字输入框并一步完成点击、输入与回车"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target_text": { "type": "string" },
                "text": { "type": "string" },
                "clear_first": { "type": "boolean" },
                "press_enter": { "type": "boolean" }
            },
            "required": ["target_text", "text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let target = args["target_text"].as_str().unwrap_or("").trim();
        let text = args["text"].as_str().unwrap_or("");
        let clear = args["clear_first"].as_bool().unwrap_or(false);
        let enter = args["press_enter"].as_bool().unwrap_or(false);
        let (jpeg, items) = run_ocr_on_latest(ctx).await?;
        let coords = if let Some(hit) = fuzzy_find_ocr(&items, target) {
            Some((hit.nx as f64 / 1000.0, hit.ny as f64 / 1000.0))
        } else {
            let cfg = ctx.config.read().await.clone();
            GuiGrounder::locate(&cfg, &jpeg, target, false)
                .await
                .ok()
                .map(|(x, y, _)| (x, y))
        };
        let Some((nx, ny)) = coords else {
            return Ok(json!({ "ok": false, "error": format!("未定位到输入框: {target}") }));
        };
        ctx.desktop.click_norm(nx, ny, "left", 1).await?;
        tokio::time::sleep(Duration::from_millis(80)).await;
        if clear {
            ctx.desktop
                .press_combo(&["Control_L".into(), "a".into()])
                .await?;
            ctx.desktop.tap_key("BackSpace").await?;
        }
        ctx.desktop.paste_text(text, false, enter).await?;
        Ok(json!({ "ok": true, "target": target, "typed": text, "enter": enter }))
    }
}

pub struct DesktopGuiClickTool;

#[async_trait]
impl Tool for DesktopGuiClickTool {
    fn name(&self) -> &str {
        "desktop_gui_click"
    }
    fn description(&self) -> &str {
        "使用外部高精度视觉定位模型（如 MAI-UI-8B）定位无文字图标并点击，未命中自动开启 2 阶段 Zoom-In 放大精修"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target": { "type": "string" },
                "button": { "type": "string", "default": "left" },
                "double": { "type": "boolean", "default": false },
                "zoom_in": { "type": "boolean", "default": false }
            },
            "required": ["target"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let target = args["target"].as_str().unwrap_or("").trim();
        let btn = args["button"].as_str().unwrap_or("left");
        let clicks = if args["double"].as_bool().unwrap_or(false) { 2 } else { 1 };
        let zoom_req = args["zoom_in"].as_bool().unwrap_or(false);
        let (jpeg, _, _, _) = ctx
            .desktop
            .latest_frame()
            .ok_or_else(|| anyhow!("桌面流未激活"))?;
        let cfg = ctx.config.read().await.clone();
        let (mut nx, mut ny, mut ms) = GuiGrounder::locate(&cfg, &jpeg, target, zoom_req).await?;
        let (mut gd, mut ld) = click_with_diff_check(ctx, nx, ny, btn, clicks).await?;
        let mut retried_zoom = false;
        // Auto-retry with 2-stage Zoom-In if stage-1 click produced negligible visual change!
        if !zoom_req && gd < 1.0 && ld < 1.2 {
            if let Ok((zx, zy, zms)) = GuiGrounder::locate(&cfg, &jpeg, target, true).await {
                let (gd2, ld2) = click_with_diff_check(ctx, zx, zy, btn, clicks).await?;
                nx = zx;
                ny = zy;
                ms += zms;
                gd = gd2;
                ld = ld2;
                retried_zoom = true;
            }
        }
        Ok(json!({
            "ok": true,
            "target": target,
            "nx": (nx * 1000.0).round(),
            "ny": (ny * 1000.0).round(),
            "ground_ms": ms,
            "retried_zoom_in": retried_zoom,
            "global_diff": gd,
            "local_diff": ld
        }))
    }
}

pub struct DesktopGuiClickAndTypeTool;

#[async_trait]
impl Tool for DesktopGuiClickAndTypeTool {
    fn name(&self) -> &str {
        "desktop_gui_click_and_type"
    }
    fn description(&self) -> &str {
        "视觉定位无文字输入框并一步完成点击、输入与回车"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target": { "type": "string" },
                "text": { "type": "string" },
                "clear_first": { "type": "boolean" },
                "press_enter": { "type": "boolean" }
            },
            "required": ["target", "text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let target = args["target"].as_str().unwrap_or("").trim();
        let text = args["text"].as_str().unwrap_or("");
        let clear = args["clear_first"].as_bool().unwrap_or(false);
        let enter = args["press_enter"].as_bool().unwrap_or(false);
        let (jpeg, _, _, _) = ctx
            .desktop
            .latest_frame()
            .ok_or_else(|| anyhow!("桌面流未激活"))?;
        let cfg = ctx.config.read().await.clone();
        let (nx, ny, ms) = GuiGrounder::locate(&cfg, &jpeg, target, true).await?;
        ctx.desktop.click_norm(nx, ny, "left", 1).await?;
        tokio::time::sleep(Duration::from_millis(80)).await;
        if clear {
            ctx.desktop
                .press_combo(&["Control_L".into(), "a".into()])
                .await?;
            ctx.desktop.tap_key("BackSpace").await?;
        }
        ctx.desktop.paste_text(text, false, enter).await?;
        Ok(json!({ "ok": true, "target": target, "typed": text, "ground_ms": ms }))
    }
}

pub struct DesktopScrollFindTool;

#[async_trait]
impl Tool for DesktopScrollFindTool {
    fn name(&self) -> &str {
        "desktop_scroll_find"
    }
    fn description(&self) -> &str {
        "0-LLM 高速边滚动边 OCR 寻找屏外目标文字，到底自动停止，找到后可选直接点击"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "x": { "type": "number", "default": 500 },
                "y": { "type": "number", "default": 500 },
                "direction": { "type": "string", "default": "down" },
                "max_scrolls": { "type": "integer", "default": 5 },
                "click": { "type": "boolean", "default": true }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let query = args["target"]
            .as_str()
            .or_else(|| args["text"].as_str())
            .unwrap_or("")
            .trim();
        let nx = norm_coord(args["x"].as_f64().unwrap_or(500.0));
        let ny = norm_coord(args["y"].as_f64().unwrap_or(500.0));
        let dir = args["direction"].as_str().unwrap_or("down");
        let dy = if dir.eq_ignore_ascii_case("up") { -6.0 } else { 6.0 };
        let max_scrolls = args["max_scrolls"].as_u64().unwrap_or(8).clamp(1, 12);
        let do_click = args["click"].as_bool().unwrap_or(true);

        let mut prev_sig: Option<Vec<u8>> = None;
        for step in 0..=max_scrolls {
            let (jpeg, items) = run_ocr_on_latest(ctx).await?;
            if let Some(hit) = fuzzy_find_ocr(&items, query) {
                tracing::info!(
                    query = %query,
                    matched = %hit.text,
                    nx = hit.nx,
                    ny = hit.ny,
                    scrolls = step,
                    "ui_scroll_find matched target"
                );
                if do_click {
                    let _ = click_with_diff_check(
                        ctx,
                        hit.nx as f64 / 1000.0,
                        hit.ny as f64 / 1000.0,
                        "left",
                        1,
                    )
                    .await;
                }
                return Ok(json!({
                    "ok": true,
                    "found": true,
                    "scrolls": step,
                    "clicked": do_click,
                    "matched_text": hit.text,
                    "nx": hit.nx,
                    "ny": hit.ny
                }));
            }
            let sig = frame_signature(&jpeg);
            if let (Some(a), Some(b)) = (prev_sig.as_deref(), sig.as_deref()) {
                if frame_diff_score(a, b) < 0.35 {
                    return Ok(json!({
                        "ok": false,
                        "found": false,
                        "reached_end": true,
                        "scrolls": step,
                        "message": "已滚动到底部/顶部，未发现目标文字"
                    }));
                }
            }
            prev_sig = sig;
            if step < max_scrolls {
                ctx.desktop.scroll_at_norm(nx, ny, 0.0, dy).await?;
                // Adaptive scroll-settle wait: wait for browser smooth-scroll deceleration to stop
                // BEFORE measuring OCR coordinates so we NEVER click a moving button!
                tokio::time::sleep(Duration::from_millis(240)).await;
                let mut settle_prev = ctx
                    .desktop
                    .latest_frame()
                    .and_then(|(b, _, _, _)| frame_signature(&b));
                for _ in 0..5 {
                    tokio::time::sleep(Duration::from_millis(90)).await;
                    let curr = ctx
                        .desktop
                        .latest_frame()
                        .and_then(|(b, _, _, _)| frame_signature(&b));
                    if let (Some(a), Some(b)) = (settle_prev.as_deref(), curr.as_deref()) {
                        if frame_diff_score(a, b) < 0.6 {
                            break;
                        }
                    }
                    settle_prev = curr;
                }
            }
        }
        Ok(json!({ "ok": false, "found": false, "scrolls": max_scrolls }))
    }
}

pub struct DesktopVideoSeekTool;

#[async_trait]
impl Tool for DesktopVideoSeekTool {
    fn name(&self) -> &str {
        "desktop_video_seek"
    }
    fn description(&self) -> &str {
        "精准视频进度跳转（优先 Chrome CDP 直设 HTML5 video.currentTime，否则 OCR 读取视频时间码校准键盘快进/后退，绝不盲点进度条）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target_seconds": { "type": "number" },
                "delta_seconds": { "type": "number" },
                "x": { "type": "number", "default": 450 },
                "y": { "type": "number", "default": 450 }
            }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let target_sec = args["target_seconds"].as_f64();
        let delta_sec = args["delta_seconds"].as_f64();
        let nx = norm_coord(args["x"].as_f64().unwrap_or(450.0));
        let ny = norm_coord(args["y"].as_f64().unwrap_or(450.0));

        // 1. Prefer instant exact HTML5 <video> seek via Chrome CDP when available!
        let cdp_url = ctx.config.read().await.chrome_cdp_url.clone();
        if let Ok(res) = try_cdp_video_seek(&cdp_url, target_sec, delta_sec).await {
            return Ok(res);
        }

        // 2. Desktop player calibrated seek via OCR timecode + Right/Left keys (5s/step)
        let _ = ctx.desktop.move_mouse_norm(nx, ny).await;
        tokio::time::sleep(Duration::from_millis(180)).await;
        let (_, items) = run_ocr_on_latest(ctx).await?;
        let current_tc = parse_video_timecode_from_ocr(&items);

        let effective_delta = if let Some(d) = delta_sec.filter(|v| v.abs() > 0.5) {
            d
        } else if let (Some(tgt), Some((cur, _tot))) = (target_sec, current_tc) {
            tgt - cur as f64
        } else {
            return Ok(json!({
                "ok": false,
                "error": "未检测到 Chrome HTML5 视频或屏幕上可见的播放时间码，请先悬停唤出播放器进度条"
            }));
        };

        let key = if effective_delta >= 0.0 { "Right" } else { "Left" };
        let presses = ((effective_delta.abs() / 5.0).round() as usize).clamp(1, 24);
        for _ in 0..presses {
            ctx.desktop.tap_key(key).await?;
            tokio::time::sleep(Duration::from_millis(75)).await;
        }
        Ok(json!({
            "ok": true,
            "method": "calibrated_keyboard_seek",
            "initial_timecode": current_tc,
            "delta_seconds": effective_delta,
            "key": key,
            "presses": presses
        }))
    }
}

pub struct DesktopHoverTool;

#[async_trait]
impl Tool for DesktopHoverTool {
    fn name(&self) -> &str {
        "desktop_hover"
    }
    fn description(&self) -> &str {
        "移动鼠标悬停到指定坐标或 OCR 文字处（用于展开悬停菜单、工具提示或视频控制栏）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "x": { "type": "number" },
                "y": { "type": "number" }
            }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let mut nx = norm_coord(args["x"].as_f64().unwrap_or(500.0));
        let mut ny = norm_coord(args["y"].as_f64().unwrap_or(500.0));
        if let Some(q) = args["text"].as_str().map(str::trim).filter(|s| !s.is_empty()) {
            if let Ok((_, items)) = run_ocr_on_latest(ctx).await {
                if let Some(hit) = fuzzy_find_ocr(&items, q) {
                    nx = hit.nx as f64 / 1000.0;
                    ny = hit.ny as f64 / 1000.0;
                }
            }
        }
        ctx.desktop.move_mouse_norm(nx, ny).await?;
        Ok(json!({ "ok": true, "nx": (nx * 1000.0).round(), "ny": (ny * 1000.0).round() }))
    }
}

pub struct DesktopDragTool;

#[async_trait]
impl Tool for DesktopDragTool {
    fn name(&self) -> &str {
        "desktop_drag"
    }
    fn description(&self) -> &str {
        "平滑拖拽鼠标从 (x1, y1) 到 (x2, y2)（0..1000 坐标）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "x1": { "type": "number" },
                "y1": { "type": "number" },
                "x2": { "type": "number" },
                "y2": { "type": "number" },
                "button": { "type": "string", "default": "left" },
                "duration_ms": { "type": "integer", "default": 260 }
            },
            "required": ["x1", "y1", "x2", "y2"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let x1 = norm_coord(args["x1"].as_f64().unwrap_or(200.0));
        let y1 = norm_coord(args["y1"].as_f64().unwrap_or(500.0));
        let x2 = norm_coord(args["x2"].as_f64().unwrap_or(600.0));
        let y2 = norm_coord(args["y2"].as_f64().unwrap_or(500.0));
        let btn = args["button"].as_str().unwrap_or("left");
        let dur = args["duration_ms"].as_u64().unwrap_or(260);
        ctx.desktop.drag_norm(x1, y1, x2, y2, btn, dur).await?;
        Ok(json!({ "ok": true }))
    }
}

pub struct DesktopScrollTool;

#[async_trait]
impl Tool for DesktopScrollTool {
    fn name(&self) -> &str {
        "desktop_scroll"
    }
    fn description(&self) -> &str {
        "在指定区域坐标 (x, y) 滚动鼠标滚轮（dy>0 向下滚，dy<0 向上滚）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "x": { "type": "number", "default": 500 },
                "y": { "type": "number", "default": 500 },
                "dx": { "type": "number", "default": 0 },
                "dy": { "type": "number", "default": 5 }
            }
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let nx = norm_coord(args["x"].as_f64().unwrap_or(500.0));
        let ny = norm_coord(args["y"].as_f64().unwrap_or(500.0));
        let dx = args["dx"].as_f64().unwrap_or(0.0);
        let dy = args["dy"].as_f64().unwrap_or(5.0);
        ctx.desktop.scroll_at_norm(nx, ny, dx, dy).await?;
        Ok(json!({ "ok": true, "dx": dx, "dy": dy }))
    }
}

pub struct DesktopHotkeyTool;

#[async_trait]
impl Tool for DesktopHotkeyTool {
    fn name(&self) -> &str {
        "desktop_hotkey"
    }
    fn description(&self) -> &str {
        "执行键盘快捷键组合（例如 [\"Control_L\", \"c\"] 或 [\"Alt_L\", \"Tab\"]）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "keys": { "type": "array", "items": { "type": "string" } },
                "repeat": { "type": "integer", "default": 1 }
            },
            "required": ["keys"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let mut keys: Vec<String> = args["keys"]
            .as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        if keys.is_empty() {
            if let Some(s) = args["keys"].as_str().or_else(|| args["key"].as_str()) {
                keys = s
                    .split(&['+', ' '][..])
                    .map(str::trim)
                    .filter(|p| !p.is_empty())
                    .map(str::to_string)
                    .collect();
            }
        }
        if keys.is_empty() {
            return Err(anyhow!("keys 不能为空"));
        }
        let repeat = args["repeat"].as_u64().unwrap_or(1).clamp(1, 20);
        for _ in 0..repeat {
            ctx.desktop.press_combo(&keys).await?;
            if repeat > 1 {
                tokio::time::sleep(Duration::from_millis(60)).await;
            }
        }
        Ok(json!({ "ok": true, "keys": keys, "repeat": repeat }))
    }
}

pub struct DesktopTypeTool;

#[async_trait]
impl Tool for DesktopTypeTool {
    fn name(&self) -> &str {
        "desktop_type"
    }
    fn description(&self) -> &str {
        "向当前聚焦窗口输入或剪贴板粘贴中英文文字（可选自动回车）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": { "type": "string" },
                "press_enter": { "type": "boolean", "default": false }
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let text = args["text"].as_str().unwrap_or("");
        let enter = args["press_enter"].as_bool().unwrap_or(false);
        ctx.desktop.paste_text(text, false, enter).await?;
        Ok(json!({ "ok": true, "typed": text, "enter": enter }))
    }
}

pub struct AppSearchTool;

#[async_trait]
impl Tool for AppSearchTool {
    fn name(&self) -> &str {
        "app_search"
    }
    fn description(&self) -> &str {
        "调用应用内快速搜索（find=Ctrl+F，file=Ctrl+P）并输入关键词"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "query": { "type": "string" },
                "mode": { "type": "string", "default": "find" },
                "press_enter": { "type": "boolean", "default": true }
            },
            "required": ["query"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let query = args["query"].as_str().unwrap_or("").trim();
        let mode = args["mode"].as_str().unwrap_or("find");
        let enter = args["press_enter"].as_bool().unwrap_or(true);
        let key = if mode.eq_ignore_ascii_case("file") { "p" } else { "f" };
        ctx.desktop
            .press_combo(&["Control_L".into(), key.into()])
            .await?;
        tokio::time::sleep(Duration::from_millis(140)).await;
        ctx.desktop.paste_text(query, false, enter).await?;
        Ok(json!({ "ok": true, "mode": mode, "query": query }))
    }
}

pub struct ClipboardReadTool;

#[async_trait]
impl Tool for ClipboardReadTool {
    fn name(&self) -> &str {
        "clipboard_read"
    }
    fn description(&self) -> &str {
        "读取宿主机系统剪贴板文本内容"
    }
    fn parameters_schema(&self) -> Value {
        json!({ "type": "object", "properties": {} })
    }
    async fn execute(&self, _args: Value, ctx: &ToolContext) -> Result<Value> {
        let text = ctx.desktop.get_clipboard()?;
        Ok(json!({ "ok": true, "text": text.chars().take(4000).collect::<String>() }))
    }
}

pub struct ClipboardWriteTool;

#[async_trait]
impl Tool for ClipboardWriteTool {
    fn name(&self) -> &str {
        "clipboard_write"
    }
    fn description(&self) -> &str {
        "将文本写入宿主机系统剪贴板"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": { "text": { "type": "string" } },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let text = args["text"].as_str().unwrap_or("");
        ctx.desktop.set_clipboard(text)?;
        Ok(json!({ "ok": true, "length": text.len() }))
    }
}
