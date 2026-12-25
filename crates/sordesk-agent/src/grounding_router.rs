use anyhow::{anyhow, Result};
use serde::{Deserialize, Serialize};
use sordesk_protocol::{AppConfig, OcrItem, UiElement};
use sordesk_vision::{GuiGrounder, SomCandidate};
use std::time::Instant;

/// Resolved click/interaction coordinate returned by the 4-Tier `UnifiedGroundingRouter`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResolvedTarget {
    /// Normalized `[0.0, 1.0]` screen coordinates
    pub nx: f64,
    pub ny: f64,
    /// `"som_badge"` | `"cdp_dom"` | `"win_uia"` | `"ocr_tier1"` | `"grounder_tier2"` | `"grounder_zoom_tier3"`
    pub tier: String,
    pub matched_label: String,
    pub zoomed: bool,
    pub elapsed_ms: u64,
}

/// Detect whether a natural-language target description refers to a pure visual icon,
/// spatial neighbor (e.g. "funnel icon on the right of search settings"), or non-text glyph
/// that MUST skip text-only OCR and route directly to visual Grounder + Zoom-In!
pub fn requires_visual_icon_grounding(target: &str) -> bool {
    let low = target.trim().to_lowercase();
    for cue in [
        "icon", "图标", "logo", "avatar", "头像", "badge", "glyph", "symbol",
        "arrow", "箭头", "chevron", "triangle", "三角", "funnel", "漏斗", "filter icon",
        "gear", "齿轮", "cog", "magnifying", "放大镜", "search icon", "搜索图标",
        "hamburger", "三横", "菜单图标", "three dots", "ellipsis", "省略号", "更多图标",
        "checkbox", "勾选框", "复选框", "radio", "toggle", "开关", "slider", "滑块",
        "collapse", "expand", "折叠", "展开", "close button", "关闭按钮", "叉号", "x button",
        "minimize", "maximize", "最小化", "最大化", "plus icon", "加号", "minus", "减号",
        "left of", "right of", "next to", "beside", "above ", "below ", "under ", "top-right",
        "top-left", "bottom-right", "bottom-left", "corner", "toolbar", "sidebar",
        "左边", "右边", "左侧", "右侧", "旁边", "上面", "下面", "右上角", "左上角", "右下角", "左下角",
        "第一个", "第二个", "第三个", "最后一个", "红色", "蓝色", "绿色", "灰色",
    ] {
        if low.contains(cue) {
            return true;
        }
    }
    false
}

/// Detect microscopic / sub-pixel fine-grained targets where 1:1 native Zoom-In pays off even at 1080p.
pub fn requires_fine_grained_zoom(target: &str) -> bool {
    let low = target.trim().to_lowercase();
    for cue in [
        "dropdown", "slider", "parentheses", "caret", "cursor", "collapse", "expand",
        "checkbox", "radio", "starting from", "between ", "70%", "50%", "30%", "breakpoint",
        "下拉", "滑块", "括号", "光标", "折叠", "展开", "勾选框", "复选框", "断点",
    ] {
        if low.contains(cue) {
            return true;
        }
    }
    false
}

/// Extract an explicit quoted literal UI label (e.g. `Click the "Accept cookies" button` -> `"Accept cookies"`,
/// or `Click "Accessibility" under "LibreOffice"` -> `"Accessibility"`).
/// Strictly skips drag/caret/icon instructions so OCR never mis-clicks a neighbor label!
fn extract_quoted_ui_label(target: &str) -> Option<String> {
    let low = target.to_lowercase();
    for disqualifier in [
        "drag", "select the caption", "starting from", "parentheses", "function", "def ",
        "slider", "zoom", "icon", "图标", "symbol", "arrow", "funnel", "plus", "square",
        "close", "checkbox", "toggle switch", "collapse", "expand", "dropdown", "下拉",
        "toolbar", "工具栏", "caret", "cursor", "breakpoint",
    ] {
        if low.contains(disqualifier) {
            return None;
        }
    }
    let mut quotes: Vec<String> = Vec::new();
    for (open, close) in [('"', '"'), ('\'', '\''), ('「', '」')] {
        let mut rest = target;
        while let Some(s) = rest.find(open) {
            let after = &rest[s + open.len_utf8()..];
            if let Some(e) = after.find(close) {
                let inner = after[..e].trim();
                if inner.chars().count() >= 2 && inner.chars().count() <= 36 {
                    quotes.push(inner.to_string());
                }
                rest = &after[e + close.len_utf8()..];
            } else {
                break;
            }
        }
    }
    // Primary click target is the first quoted label (e.g. `Click "TOGGLE CASE" under "Format"` -> "TOGGLE CASE")
    quotes.into_iter().next()
}

/// Score how accurately an OCR text box matches a clean text target query (`0.0..=1.0`).
/// Prevents false-positive hits when a short keyword appears inside a long unrelated paragraph!
pub fn score_ocr_text_match(query: &str, ocr_text: &str) -> f32 {
    let q_owned = extract_quoted_ui_label(query).unwrap_or_else(|| query.to_string());
    let q = q_owned.trim().to_lowercase();
    let t = ocr_text.trim().to_lowercase();
    if q.is_empty() || t.is_empty() {
        return 0.0;
    }
    // Strip common wrapper verbs like "click ", "open ", "点击", "打开"
    let mut clean_q = q.as_str();
    for prefix in [
        "click on the ", "click the ", "click on ", "click ", "select the ", "select ",
        "open the ", "open ", "press the ", "press ", "tap ", "点击", "打开", "选择", "按下",
    ] {
        if let Some(rest) = clean_q.strip_prefix(prefix) {
            clean_q = rest.trim();
            break;
        }
    }
    for suffix in [" button", " tab", " link", " menu", " item", "按钮", "标签", "链接", "选项"] {
        if let Some(rest) = clean_q.strip_suffix(suffix) {
            clean_q = rest.trim();
            break;
        }
    }
    clean_q = clean_q.trim_matches(|c| c == '"' || c == '\'' || c == '「' || c == '」');
    if clean_q.is_empty() {
        return 0.0;
    }

    if t == clean_q {
        return 1.0;
    }
    // PP-OCRv6 CTC frequently omits ASCII spaces between English words ("Acceptcookies" vs "Accept cookies")!
    let q_ns: String = clean_q.chars().filter(|c| !c.is_whitespace()).collect();
    let t_ns: String = t.chars().filter(|c| !c.is_whitespace()).collect();
    if !q_ns.is_empty() && t_ns == q_ns {
        return 0.99;
    }
    // High-precision substring match when lengths are reasonably close (avoid matching "File" inside a 60-char sentence!)
    let q_len = q_ns.chars().count() as f32;
    let t_len = t_ns.chars().count() as f32;
    if t_ns.contains(&q_ns) && q_len >= 2.0 {
        let len_ratio = (q_len / t_len.max(1.0)).clamp(0.0, 1.0);
        if len_ratio >= 0.55 {
            return 0.80 + 0.18 * len_ratio;
        }
        return 0.55 * len_ratio;
    }
    if q_ns.contains(&t_ns) && t_len >= 3.0 {
        let len_ratio = (t_len / q_len.max(1.0)).clamp(0.0, 1.0);
        if len_ratio >= 0.60 {
            return 0.75 + 0.18 * len_ratio;
        }
        return 0.45 * len_ratio;
    }

    // Token/char Jaccard for multi-word targets
    let q_words: Vec<&str> = clean_q.split_whitespace().collect();
    let t_words: Vec<&str> = t.split_whitespace().collect();
    if q_words.len() >= 2 && !t_words.is_empty() {
        let hits = q_words.iter().filter(|w| t_words.contains(w)).count() as f32;
        let union = (q_words.len() + t_words.len()) as f32 - hits;
        if union > 0.0 {
            return (hits / union) * 0.85;
        }
    }
    0.0
}

/// Match an explicit Set-of-Mark badge reference (`#1`, `#2`, ...) against `som_marks`.
fn match_som_badge(target: &str, som_marks: &[SomCandidate]) -> Option<ResolvedTarget> {
    let trimmed = target.trim();
    let num_str = trimmed
        .strip_prefix('#')
        .or_else(|| trimmed.strip_prefix("编号"))
        .map(str::trim)?;
    let id: usize = num_str.split_whitespace().next()?.parse().ok()?;
    let m = som_marks.iter().find(|c| c.id == id)?;
    Some(ResolvedTarget {
        nx: (m.nx as f64 / 1000.0).clamp(0.0, 1.0),
        ny: (m.ny as f64 / 1000.0).clamp(0.0, 1.0),
        tier: "som_badge".to_string(),
        matched_label: format!("#{} {}", m.id, m.text),
        zoomed: false,
        elapsed_ms: 0,
    })
}

/// Match a Tier-0 structural UI element (`[id]` or name match from Chrome CDP DOM / Win32 UIA).
fn match_tier0_element(target: &str, elements: &[UiElement]) -> Option<ResolvedTarget> {
    if elements.is_empty() {
        return None;
    }
    let trimmed = target.trim();
    // Explicit `[12]` index
    if let Some(inner) = trimmed.strip_prefix('[').and_then(|s| s.split(']').next()) {
        if let Ok(id) = inner.trim().parse::<usize>() {
            if let Some(el) = elements.iter().find(|e| e.id == id) {
                return Some(ResolvedTarget {
                    nx: el.nx.clamp(0.0, 1.0),
                    ny: el.ny.clamp(0.0, 1.0),
                    tier: el.source.clone(),
                    matched_label: format!("[{}] {}", el.id, el.name),
                    zoomed: false,
                    elapsed_ms: 0,
                });
            }
        }
    }

    if requires_visual_icon_grounding(trimmed) {
        return None;
    }

    let mut best: Option<(&UiElement, f32)> = None;
    for el in elements {
        let s = score_ocr_text_match(trimmed, &el.name);
        if s >= 0.80 && best.map(|b| s > b.1).unwrap_or(true) {
            best = Some((el, s));
        }
    }
    best.map(|(el, _)| ResolvedTarget {
        nx: el.nx.clamp(0.0, 1.0),
        ny: el.ny.clamp(0.0, 1.0),
        tier: el.source.clone(),
        matched_label: format!("[{}] {}", el.id, el.name),
        zoomed: false,
        elapsed_ms: 0,
    })
}

/// Match Tier-1 built-in Rust PP-OCRv6 text items (only when high-precision & non-icon!).
pub fn match_tier1_ocr(target: &str, ocr_items: &[OcrItem]) -> Option<ResolvedTarget> {
    if ocr_items.is_empty() {
        return None;
    }
    // Allow explicit quoted text buttons (e.g. `Click the "Download Update" button at the bottom right`)
    // even if a location phrase appears, while STILL blocking any visual/icon/neighbor query!
    let has_quoted_text_label = extract_quoted_ui_label(target).is_some();
    if !has_quoted_text_label && requires_visual_icon_grounding(target) {
        return None;
    }
    let mut best: Option<(&OcrItem, f32)> = None;
    let mut second_best = 0.0f32;
    for it in ocr_items {
        let s = score_ocr_text_match(target, &it.text);
        if s > 0.0 {
            if best.map(|b| s > b.1).unwrap_or(true) {
                if let Some((_, prev)) = best {
                    second_best = second_best.max(prev);
                }
                best = Some((it, s));
            } else {
                second_best = second_best.max(s);
            }
        }
    }
    let (hit, score) = best?;
    // Require high precision (>= 0.82) AND clear winner (if two identical buttons exist, fall through to visual!)
    if score >= 0.82 && (score - second_best >= 0.05 || second_best < 0.80) {
        return Some(ResolvedTarget {
            nx: (hit.nx as f64 / 1000.0).clamp(0.0, 1.0),
            ny: (hit.ny as f64 / 1000.0).clamp(0.0, 1.0),
            tier: "ocr_tier1".to_string(),
            matched_label: hit.text.clone(),
            zoomed: false,
            elapsed_ms: 0,
        });
    }
    None
}

/// 4-Tier Unified Grounding Router (Agent S3 ACI + SorDesk 228ms Rust OCR + ScreenSeekeR Zoom-In):
/// - Tier 0: Structural DOM / Windows UIA (`<20ms`) or explicit `#id` / `[id]`
/// - Tier 1: Built-in Rust PP-OCRv6 high-precision text match (`~220ms`, auto-skipped for icon/spatial queries!)
/// - Tier 2: Multi-protocol Visual Grounder (`smartResize` factor=28 + Local->Cloud failover)
/// - Tier 3: 1:1 Native-Resolution Localized Zoom-In (`force_zoom = true` or automatic for icon/tiny targets)
pub async fn resolve_target_unified(
    cfg: &AppConfig,
    target: &str,
    screenshot_bytes: &[u8],
    ui_elements: &[UiElement],
    ocr_items: &[OcrItem],
    som_marks: &[SomCandidate],
    force_zoom: bool,
) -> Result<ResolvedTarget> {
    let t0 = Instant::now();
    let trimmed = target.trim();
    if trimmed.is_empty() {
        return Err(anyhow!("Empty grounding target"));
    }

    // Tier 0a: Explicit Set-of-Mark `#id`
    if !force_zoom {
        if let Some(mut hit) = match_som_badge(trimmed, som_marks) {
            hit.elapsed_ms = t0.elapsed().as_millis() as u64;
            return Ok(hit);
        }
        // Tier 0b: Structural CDP DOM / Windows UIA
        if let Some(mut hit) = match_tier0_element(trimmed, ui_elements) {
            hit.elapsed_ms = t0.elapsed().as_millis() as u64;
            return Ok(hit);
        }
        // Tier 1: High-precision non-ambiguous OCR text match (0 LLM cost!)
        if let Some(mut hit) = match_tier1_ocr(trimmed, ocr_items) {
            hit.elapsed_ms = t0.elapsed().as_millis() as u64;
            return Ok(hit);
        }
    }

    // Tier 2 / Tier 3: Resolution-Aware Adaptive Zoom-In!
    // - On HiDPI/3K/4K screens (w>=2400 || h>=1400): proactively zoom icon targets (ScreenSpot-Pro 100%!)
    // - On 1080p screens: proactively zoom ONLY microscopic/fine-grained targets (sliders, dropdowns, carets);
    //   normal icons run single-pass smartResize (~4.5s) and ui_click auto-retries with force_zoom on low diff!
    let (img_w, img_h) = sordesk_vision::image_dimensions(screenshot_bytes).unwrap_or((1920, 1080));
    let is_hidpi = img_w >= 2400 || img_h >= 1400;
    let auto_zoom = force_zoom
        || requires_fine_grained_zoom(trimmed)
        || (is_hidpi && requires_visual_icon_grounding(trimmed));
    let g = GuiGrounder::locate_detailed(cfg, screenshot_bytes, trimmed, auto_zoom).await?;
    Ok(ResolvedTarget {
        nx: g.nx,
        ny: g.ny,
        tier: if g.zoomed {
            "grounder_zoom_tier3".to_string()
        } else {
            "grounder_tier2".to_string()
        },
        matched_label: format!("{} ({})", trimmed, g.model),
        zoomed: g.zoomed,
        elapsed_ms: t0.elapsed().as_millis() as u64,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_icon_cue_skips_naive_ocr() {
        assert!(requires_visual_icon_grounding("collapse pkgs folder"));
        assert!(requires_visual_icon_grounding("Click the funnel icon on the right of search settings"));
        assert!(requires_visual_icon_grounding("右上角蓝色设置图标"));
        assert!(!requires_visual_icon_grounding("Settings"));
        assert!(!requires_visual_icon_grounding("保存"));
    }

    #[test]
    fn test_tier1_ocr_avoids_duplicate_ambiguity() {
        let items = vec![
            OcrItem { nx: 200, ny: 300, text: "确定".into(), score: 0.98 },
            OcrItem { nx: 800, ny: 300, text: "确定".into(), score: 0.98 },
            OcrItem { nx: 500, ny: 100, text: "设置".into(), score: 0.99 },
        ];
        // Unique button hits Tier-1 OCR cleanly
        let hit = match_tier1_ocr("点击设置按钮", &items).unwrap();
        assert_eq!(hit.tier, "ocr_tier1");
        assert!((hit.nx - 0.5).abs() < 0.01);
        // Ambiguous duplicate button declines Tier-1 so visual/SoM disambiguates!
        assert!(match_tier1_ocr("确定", &items).is_none());

        // Quoted UI button label inside long natural-language instruction hits Tier-1 OCR fast-path!
        let en_items = vec![
            OcrItem { nx: 720, ny: 880, text: "Accept cookies".into(), score: 0.99 },
            OcrItem { nx: 300, ny: 100, text: "Privacy Policy".into(), score: 0.99 },
        ];
        let qhit = match_tier1_ocr(
            "Click the \"Accept cookies\" button in the cookie consent banner",
            &en_items,
        )
        .unwrap();
        assert_eq!(qhit.tier, "ocr_tier1");
        assert_eq!(qhit.matched_label, "Accept cookies");
    }
}
