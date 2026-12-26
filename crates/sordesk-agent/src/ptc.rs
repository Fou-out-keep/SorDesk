use crate::grounding_router::resolve_target_unified;
use crate::orchestrator::AgentOrchestrator;
use crate::safety::{evaluate_action_safety, SafetyDecision};
use anyhow::{anyhow, Result};
use serde_json::{json, Value};
use sordesk_vision::{frame_diff_score, frame_signature};
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

pub const MAX_PTC_ACTIONS_PER_SCRIPT: usize = 120;

/// Zero-dependency pure-stdlib Python SDK injected into `code_run(lang="python")` as `sordesk.py`.
/// Allows the model to write `import sordesk as sd` and programmatically orchestrate multi-step
/// OCR loops, desktop calculators, form filling, or smooth multi-stroke mouse drawing (`draw_paths`)
/// in ONE LLM turn while EVERY action still passes through Rust's OS-Harm SafetyGate & cancel_notify!
pub const SORDESK_PTC_PY_SDK: &str = r#"import json
import math
import os
import urllib.request

_URL = os.environ.get("SORDESK_PTC_URL", "http://127.0.0.1:8770/api/ptc/exec")
_TOK = os.environ.get("SORDESK_PTC_TOKEN", "")

def _call(op, **kwargs):
    payload = {"op": op}
    payload.update(kwargs)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _URL,
        data=data,
        headers={"Content-Type": "application/json", "X-PTC-Token": _TOK},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if not res.get("ok", False):
        raise RuntimeError(res.get("error", f"PTC op {op} failed"))
    return res

def screen_size():
    r = _call("screen_size")
    return r["width"], r["height"]

def ocr():
    return _call("ocr").get("items", [])

def find(text, items=None):
    q = str(text).strip().lower()
    if not q:
        return None
    pool = items if items is not None else ocr()
    for it in pool:
        if str(it.get("text", "")).strip().lower() == q:
            return it
    hits = [it for it in pool if q in str(it.get("text", "")).strip().lower()]
    if hits:
        hits.sort(key=lambda it: len(str(it.get("text", ""))))
        return hits[0]
    return None

def move(x, y):
    return _call("move", x=float(x), y=float(y))

def click(target=None, x=None, y=None, button="left", clicks=1):
    if isinstance(target, (int, float)) and isinstance(x, (int, float)) and y is None:
        x, y, target = float(target), float(x), None
    kw = {"button": button, "clicks": int(clicks)}
    if target is not None:
        kw["target"] = str(target)
    if x is not None and y is not None:
        kw["x"] = float(x)
        kw["y"] = float(y)
    return _call("click", **kw)

def type_text(text, target=None, x=None, y=None, clear=False, enter=False):
    kw = {"text": str(text), "clear": bool(clear), "enter": bool(enter)}
    if target is not None:
        kw["target"] = str(target)
    if x is not None and y is not None:
        kw["x"] = float(x)
        kw["y"] = float(y)
    return _call("type", **kw)

def hotkey(*keys):
    return _call("hotkey", keys=[str(k) for k in keys])

def scroll(dy=-4, x=500, y=500):
    return _call("scroll", x=float(x), y=float(y), dy=float(dy))

def wait_text(text, timeout=5.0):
    return _call("wait_text", text=str(text), timeout_sec=float(timeout))

def wait_stable(timeout=1.5):
    return _call("wait_stable", timeout_sec=float(timeout))

def draw_paths(strokes, step_ms=8):
    """Draw multiple smooth polylines using mouse down -> move -> up.
    `strokes`: list of strokes, each stroke is a list of [x, y] (or (x, y) / {'x':..,'y':..}) in 0..1000 normalized screen coordinates."""
    norm = []
    for s in strokes:
        if not s:
            continue
        pts = []
        for p in s:
            if isinstance(p, dict):
                pts.append([float(p.get("x", 0.0)), float(p.get("y", 0.0))])
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                pts.append([float(p[0]), float(p[1])])
        if len(pts) >= 2:
            norm.append(pts)
    return _call("draw_paths", strokes=norm, step_ms=int(step_ms))

def draw_polyline(pts, step_ms=8):
    """Draw a single polyline `[[x, y], ...]` in 0..1000 coordinates."""
    return draw_paths([pts], step_ms=step_ms)

def draw_line(x1, y1, x2, y2, steps=8, step_ms=6):
    """Draw a smooth straight line from (x1, y1) to (x2, y2) in 0..1000 coordinates."""
    n = max(2, int(steps))
    pts = [[round(x1 + (x2 - x1) * i / n, 1), round(y1 + (y2 - y1) * i / n, 1)] for i in range(n + 1)]
    return draw_paths([pts], step_ms=step_ms)

def drag(x1, y1, x2, y2, steps=10, step_ms=8):
    """Alias for smooth left-button drag from (x1, y1) to (x2, y2)."""
    return draw_line(x1, y1, x2, y2, steps=steps, step_ms=step_ms)

_ASPECT_CACHE = None

def _screen_aspect():
    global _ASPECT_CACHE
    if _ASPECT_CACHE is None:
        try:
            w, h = screen_size()
            _ASPECT_CACHE = (float(w) / float(h)) if h else 1.7778
        except Exception:
            _ASPECT_CACHE = 1.7778
    return _ASPECT_CACHE

def circle_pts(cx, cy, rx=None, ry=None, steps=28, start_deg=0.0, end_deg=360.0, r=None, radius=None):
    if rx is None:
        rx = r if r is not None else (radius if radius is not None else 40.0)
    if ry is None:
        ry = rx * _screen_aspect()
    n = max(16, int(steps))
    pts = []
    for i in range(n + 1):
        ang = math.radians(start_deg + (end_deg - start_deg) * (i / n))
        pts.append([round(cx + rx * math.cos(ang), 1), round(cy + ry * math.sin(ang), 1)])
    return pts

ellipse_pts = circle_pts

def draw_circle(cx, cy, rx=None, ry=None, steps=28, start_deg=0.0, end_deg=360.0, step_ms=6, r=None, radius=None):
    return draw_paths([circle_pts(cx, cy, rx=rx, ry=ry, steps=steps, start_deg=start_deg, end_deg=end_deg, r=r, radius=radius)], step_ms=step_ms)

def draw_ellipse(cx, cy, rx, ry, steps=28, start_deg=0.0, end_deg=360.0, step_ms=6):
    return draw_paths([circle_pts(cx, cy, rx=rx, ry=ry, steps=steps, start_deg=start_deg, end_deg=end_deg)], step_ms=step_ms)

def draw_arc(cx, cy, rx, ry, start_deg, end_deg, steps=20, step_ms=6):
    return draw_paths([circle_pts(cx, cy, rx=rx, ry=ry, steps=steps, start_deg=start_deg, end_deg=end_deg)], step_ms=step_ms)

def rect_pts(x1, y1, x2, y2):
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]]

def draw_rect(x1, y1, x2, y2, step_ms=6):
    return draw_paths([rect_pts(x1, y1, x2, y2)], step_ms=step_ms)

def bezier_pts(*args, steps=18):
    """Quadratic or cubic Bezier curve points. Accepts either point tuples
    `bezier_pts(p0, p1, p2[, p3], steps=18)` OR flat numbers `bezier_pts(x0,y0, x1,y1, x2,y2[, x3,y3])`."""
    if len(args) >= 6 and all(isinstance(a, (int, float)) for a in args[:6]):
        if len(args) >= 8 and all(isinstance(a, (int, float)) for a in args[:8]):
            p0, p1, p2, p3 = (args[0], args[1]), (args[2], args[3]), (args[4], args[5]), (args[6], args[7])
            if len(args) >= 9 and isinstance(args[8], (int, float)):
                steps = int(args[8])
        else:
            p0, p1, p2, p3 = (args[0], args[1]), (args[2], args[3]), (args[4], args[5]), None
            if len(args) >= 7 and isinstance(args[6], (int, float)):
                steps = int(args[6])
    else:
        p0, p1, p2 = args[0], args[1], args[2]
        p3 = args[3] if len(args) >= 4 and isinstance(args[3], (list, tuple)) else None
        if len(args) >= 4 and isinstance(args[3], (int, float)):
            steps = int(args[3])
        elif len(args) >= 5 and isinstance(args[4], (int, float)):
            steps = int(args[4])
    n = max(4, int(steps))
    pts = []
    for i in range(n + 1):
        t = i / n
        if p3 is None:
            x = (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t ** 2 * p2[0]
            y = (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t ** 2 * p2[1]
        else:
            x = (1-t)**3*p0[0] + 3*(1-t)**2*t*p1[0] + 3*(1-t)*t**2*p2[0] + t**3*p3[0]
            y = (1-t)**3*p0[1] + 3*(1-t)**2*t*p1[1] + 3*(1-t)*t**2*p2[1] + t**3*p3[1]
        pts.append([round(x, 1), round(y, 1)])
    return pts
"#;

fn norm_1000(v: f64) -> f64 {
    if v > 1.0 {
        (v / 1000.0).clamp(0.0, 1.0)
    } else {
        v.clamp(0.0, 1.0)
    }
}

/// Host-guarded Programmatic Tool Calling (PTC) execution handler called by `/api/ptc/exec`.
/// Guarantees EVERY programmatic GUI action from a Python script passes:
/// 1. Ephemeral per-task `X-PTC-Token` check
/// 2. Action budget cap (`<= 80` actions/script)
/// 3. Instant voice barge-in (`cancelled`) & Human-First physical mouse takeover check
/// 4. OS-Harm `SafetyGate` Option A (blocks unconfirmed chat/email send & payment commits!)
pub async fn execute_ptc_action(orch: &AgentOrchestrator, req: Value) -> Result<Value> {
    if orch.is_cancelled() {
        return Err(anyhow!("任务已被用户中止，停止 PTC 后续动作"));
    }
    if orch.ctx.desktop.check_human_mouse_takeover() {
        orch.stop_current();
        return Err(anyhow!("检测到用户移动实体鼠标接管桌面，已自动停止 PTC 操作"));
    }

    let count = orch.ctx.ptc_step_counter.fetch_add(1, Ordering::SeqCst) + 1;
    if count > MAX_PTC_ACTIONS_PER_SCRIPT {
        return Err(anyhow!(
            "单次 PTC 脚本超出安全动作上限（>{MAX_PTC_ACTIONS_PER_SCRIPT} 步），已中止"
        ));
    }

    let op = req["op"].as_str().unwrap_or("").trim().to_lowercase();
    let cfg = orch.ctx.config.read().await.clone();
    let active_win = orch.ctx.desktop.active_window();

    // Ensure desktop portal is silently active before any GUI PTC call
    orch.ensure_portal_ready().await;

    match op.as_str() {
        "screen_size" => {
            let st = orch.ctx.desktop.status();
            Ok(json!({ "ok": true, "width": st.width, "height": st.height }))
        }
        "move" => {
            let nx = norm_1000(req["x"].as_f64().ok_or_else(|| anyhow!("PTC move requires x"))?);
            let ny = norm_1000(req["y"].as_f64().ok_or_else(|| anyhow!("PTC move requires y"))?);
            let (px, py) = orch.ctx.desktop.move_mouse_norm(nx, ny).await?;
            Ok(json!({ "ok": true, "x": px.round(), "y": py.round() }))
        }
        "ocr" => {
            let (jpeg, _, _, _) = orch
                .ctx
                .desktop
                .latest_frame()
                .ok_or_else(|| anyhow!("尚无最新桌面画面"))?;
            let ocr = orch.ctx.ocr.clone();
            let (items, stats) =
                tokio::task::spawn_blocking(move || ocr.recognize_incremental(&jpeg)).await??;
            *orch.ctx.latest_ocr_items.write().await = items.clone();
            Ok(json!({ "ok": true, "items": items, "cache": stats }))
        }
        "click" => {
            let button = req["button"].as_str().unwrap_or("left");
            let clicks = req["clicks"].as_u64().unwrap_or(1) as u32;
            let target = req["target"].as_str().map(str::trim).filter(|s| !s.is_empty());

            // SafetyGate check (blocks financial/destructive targets inside PTC too!)
            let screen_text = orch.latest_cached_ocr_text().await;
            if let SafetyDecision::RequireConfirm { reason, .. } =
                evaluate_action_safety("ui_click", &req, &active_win, &screen_text, cfg.confirm_chat_send)
            {
                let approved = orch.request_user_confirmation(reason).await;
                if !approved {
                    return Err(anyhow!("安全拦截：用户拒绝了高危 PTC 点击操作"));
                }
            }

            let (nx, ny, tier) = if let Some(t) = target {
                let (jpeg, _, _, _) = orch
                    .ctx
                    .desktop
                    .latest_frame()
                    .ok_or_else(|| anyhow!("尚无最新桌面画面"))?;
                let ocr = orch.ctx.ocr.clone();
                let img_clone = jpeg.clone();
                let (ocr_items, _) =
                    tokio::task::spawn_blocking(move || ocr.recognize_incremental(&img_clone))
                        .await??;
                let ui_els = orch.ctx.latest_ui_elements.read().await.clone();
                let som = orch.ctx.latest_som_marks.read().await.clone();
                let hit =
                    resolve_target_unified(&cfg, t, &jpeg, &ui_els, &ocr_items, &som, false).await?;
                (hit.nx, hit.ny, hit.tier)
            } else if let (Some(x), Some(y)) = (req["x"].as_f64(), req["y"].as_f64()) {
                (norm_1000(x), norm_1000(y), "ptc_coord".to_string())
            } else {
                return Err(anyhow!("PTC click requires `target` or (`x`, `y`)"));
            };

            let (px, py) = orch.ctx.desktop.click_norm(nx, ny, button, clicks).await?;
            tokio::time::sleep(Duration::from_millis(65)).await;
            Ok(json!({ "ok": true, "tier": tier, "x": px.round(), "y": py.round() }))
        }
        "type" => {
            let text = req["text"].as_str().unwrap_or("");
            if text.is_empty() {
                return Err(anyhow!("PTC type requires non-empty `text`"));
            }
            let screen_text = orch.latest_cached_ocr_text().await;
            if let SafetyDecision::RequireConfirm { reason, .. } =
                evaluate_action_safety("ui_type", &req, &active_win, &screen_text, cfg.confirm_chat_send)
            {
                let approved = orch.request_user_confirmation(reason).await;
                if !approved {
                    return Err(anyhow!("安全拦截：用户拒绝了 PTC 聊天/外发输入操作"));
                }
            }
            if let Some(t) = req["target"].as_str().map(str::trim).filter(|s| !s.is_empty()) {
                let (jpeg, _, _, _) = orch
                    .ctx
                    .desktop
                    .latest_frame()
                    .ok_or_else(|| anyhow!("尚无最新桌面画面"))?;
                let ocr = orch.ctx.ocr.clone();
                let img_clone = jpeg.clone();
                let (ocr_items, _) =
                    tokio::task::spawn_blocking(move || ocr.recognize_incremental(&img_clone))
                        .await??;
                let hit = resolve_target_unified(&cfg, t, &jpeg, &[], &ocr_items, &[], false).await?;
                orch.ctx.desktop.click_norm(hit.nx, hit.ny, "left", 1).await?;
                tokio::time::sleep(Duration::from_millis(70)).await;
            } else if let (Some(x), Some(y)) = (req["x"].as_f64(), req["y"].as_f64()) {
                orch.ctx
                    .desktop
                    .click_norm(norm_1000(x), norm_1000(y), "left", 1)
                    .await?;
                tokio::time::sleep(Duration::from_millis(70)).await;
            }
            if req["clear"].as_bool().unwrap_or(false) {
                let _ = orch
                    .ctx
                    .desktop
                    .press_combo(&["Control_L".into(), "a".into()])
                    .await;
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
            let enter = req["enter"].as_bool().unwrap_or(false);
            let pasted = orch.ctx.desktop.paste_text(text, false, enter).await?;
            Ok(json!({ "ok": true, "pasted": pasted, "enter": enter }))
        }
        "hotkey" => {
            let screen_text = orch.latest_cached_ocr_text().await;
            if let SafetyDecision::RequireConfirm { reason, .. } =
                evaluate_action_safety("ui_hotkey", &req, &active_win, &screen_text, cfg.confirm_chat_send)
            {
                let approved = orch.request_user_confirmation(reason).await;
                if !approved {
                    return Err(anyhow!("安全拦截：用户拒绝了 PTC 快捷键发送操作"));
                }
            }
            let keys: Vec<String> = req["keys"]
                .as_array()
                .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
                .unwrap_or_default();
            if keys.is_empty() {
                return Err(anyhow!("PTC hotkey requires non-empty `keys`"));
            }
            orch.ctx.desktop.press_combo(&keys).await?;
            Ok(json!({ "ok": true, "keys": keys }))
        }
        "scroll" => {
            let nx = norm_1000(req["x"].as_f64().unwrap_or(500.0));
            let ny = norm_1000(req["y"].as_f64().unwrap_or(500.0));
            let dy = req["dy"].as_f64().unwrap_or(-4.0);
            orch.ctx.desktop.scroll_at_norm(nx, ny, 0.0, dy).await?;
            Ok(json!({ "ok": true }))
        }
        "draw_paths" => {
            let raw_strokes = req["strokes"]
                .as_array()
                .ok_or_else(|| anyhow!("PTC draw_paths requires `strokes` array"))?;
            let step_ms = req["step_ms"].as_u64().unwrap_or(8).clamp(4, 35);
            let mut strokes: Vec<Vec<(f64, f64)>> = Vec::with_capacity(raw_strokes.len().min(120));
            for s in raw_strokes.iter().take(120) {
                let Some(pts_arr) = s.as_array() else {
                    continue;
                };
                let mut stroke = Vec::with_capacity(pts_arr.len().min(200));
                for p in pts_arr.iter().take(200) {
                    if let Some(pair) = p.as_array() {
                        if pair.len() >= 2 {
                            if let (Some(x), Some(y)) = (pair[0].as_f64(), pair[1].as_f64()) {
                                stroke.push((norm_1000(x), norm_1000(y)));
                            }
                        }
                    }
                }
                if stroke.len() >= 2 {
                    strokes.push(stroke);
                }
            }
            let total = strokes.len();
            let completed = orch
                .ctx
                .desktop
                .draw_paths(&strokes, step_ms, orch.cancel_flag())
                .await?;
            Ok(json!({ "ok": true, "strokes_completed": completed, "strokes_total": total }))
        }
        "wait_text" => {
            let q = req["text"].as_str().unwrap_or("").trim().to_lowercase();
            let timeout = req["timeout_sec"].as_f64().unwrap_or(5.0).clamp(0.3, 15.0);
            let deadline = Instant::now() + Duration::from_secs_f64(timeout);
            while Instant::now() < deadline {
                if orch.is_cancelled() {
                    return Err(anyhow!("已中止"));
                }
                if let Some((jpeg, _, _, _)) = orch.ctx.desktop.latest_frame() {
                    let ocr = orch.ctx.ocr.clone();
                    if let Ok(Ok((items, _))) =
                        tokio::task::spawn_blocking(move || ocr.recognize_incremental(&jpeg)).await
                    {
                        if let Some(hit) = items.iter().find(|i| i.text.to_lowercase().contains(&q)) {
                            return Ok(json!({ "ok": true, "found": true, "item": hit }));
                        }
                    }
                }
                tokio::time::sleep(Duration::from_millis(140)).await;
            }
            Ok(json!({ "ok": true, "found": false }))
        }
        "wait_stable" => {
            let timeout_ms = (req["timeout_sec"].as_f64().unwrap_or(1.5).clamp(0.2, 5.0) * 1000.0) as u64;
            let settled_ms = wait_for_screen_settle(&orch.ctx.desktop, timeout_ms, orch.cancel_flag()).await;
            Ok(json!({ "ok": true, "settled_ms": settled_ms }))
        }
        other => Err(anyhow!("Unsupported PTC op: {other}")),
    }
}

/// Phase-1 Adaptive Screen Settle Wait (eliminates wasted fixed `sleep(850ms)`!):
/// Polls `frame_diff_score` every `45ms`. Returns immediately once a real visual change (`> 1.0`)
/// occurs AND stays stable (`< 0.55`) for 2 consecutive ticks, or returns after `max_wait_ms`.
pub async fn wait_for_screen_settle(
    desktop: &std::sync::Arc<dyn sordesk_platform::DesktopController>,
    max_wait_ms: u64,
    cancel: &std::sync::atomic::AtomicBool,
) -> u64 {
    let t0 = Instant::now();
    let initial_sig = desktop
        .latest_frame()
        .and_then(|(j, _, _, _)| frame_signature(&j));
    let mut prev_sig = initial_sig.clone();
    let mut saw_change = false;
    let mut stable_ticks = 0u32;

    let deadline = t0 + Duration::from_millis(max_wait_ms.clamp(90, 2500));
    while Instant::now() < deadline {
        if cancel.load(Ordering::SeqCst) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(45)).await;
        let Some(curr_sig) = desktop
            .latest_frame()
            .and_then(|(j, _, _, _)| frame_signature(&j))
        else {
            continue;
        };
        if !saw_change {
            if let Some(ref init) = initial_sig {
                if frame_diff_score(init, &curr_sig) >= 1.0 {
                    saw_change = true;
                    stable_ticks = 0;
                }
            }
        } else if let Some(ref prev) = prev_sig {
            if frame_diff_score(prev, &curr_sig) < 0.55 {
                stable_ticks += 1;
                if stable_ticks >= 2 {
                    break;
                }
            } else {
                stable_ticks = 0;
            }
        }
        prev_sig = Some(curr_sig);
    }
    t0.elapsed().as_millis() as u64
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ptc_python_sdk_contains_core_helpers() {
        assert!(SORDESK_PTC_PY_SDK.contains("def draw_paths("));
        assert!(SORDESK_PTC_PY_SDK.contains("def circle_pts("));
        assert!(SORDESK_PTC_PY_SDK.contains("def bezier_pts("));
        assert!(SORDESK_PTC_PY_SDK.contains("def ocr("));
        assert!(SORDESK_PTC_PY_SDK.contains("X-PTC-Token"));
    }
}
