use crate::instant::is_barge_in_stop_phrase;
use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicU64, Ordering};

/// Phase-3 OpenDive-inspired 3-Tier Speculative Early Decision action emitted from streaming
/// partial ASR (`450ms` sliding window via built-in 45ms CPU SenseVoice-Small!).
/// Strictly separates 0ms safe abort & zero-side-effect perception prefetch from final execution
/// so partial transcripts can NEVER misfire an irreversible click/send/delete!
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "tier", rename_all = "snake_case")]
pub enum EarlyAction {
    /// E0: Immediate 0ms cancellation when user utters stop/cancel/don't-send mid-sentence!
    AbortNow { matched_cue: String },
    /// E1: Zero-side-effect screen/OCR/DOM/Portal prefetch while user is still finishing the sentence!
    PrefetchScreen { cue: String },
    /// Continue buffering speech without side effects.
    KeepListening,
}

/// Evaluate a streaming partial transcript (`partial_text`) during `in_speech == true`.
pub fn classify_partial_speech(partial_text: &str, agent_is_busy: bool) -> EarlyAction {
    let trimmed = partial_text.trim();
    if trimmed.is_empty() {
        return EarlyAction::KeepListening;
    }
    let low = trimmed.to_lowercase();

    // E0: Ultra-fast mid-speech barge-in abort — ONLY when an agent task is actively running!
    // Never wipe the user's speech buffer while idle (e.g. starting a sentence with "等一下帮我打开...").
    if agent_is_busy {
        if is_barge_in_stop_phrase(trimmed) {
            return EarlyAction::AbortNow {
                matched_cue: trimmed.to_string(),
            };
        }
        for urgent_stop in ["别发", "别点", "快停", "停下来", "算了别", "不要发", "取消操作", "stop now", "abort"] {
            if low.contains(urgent_stop) {
                return EarlyAction::AbortNow {
                    matched_cue: urgent_stop.to_string(),
                };
            }
        }
    }

    // E1: Zero-side-effect visual perception prefetch cues (wake PipeWire + warm Incremental Tile OCR + CDP DOM!)
    for visual_cue in [
        "点击", "点一下", "帮我点", "打开", "搜索", "搜一下", "滚动", "往下滑", "输入", "粘贴",
        "画一", "画个", "计算器", "视频", "跳到", "快进", "屏幕上", "看看", "按钮", "图标", "窗口",
        "click", "open", "search", "scroll", "draw", "type",
    ] {
        if low.contains(visual_cue) {
            return EarlyAction::PrefetchScreen {
                cue: visual_cue.to_string(),
            };
        }
    }

    EarlyAction::KeepListening
}

/// Tracks speculative generation IDs across streaming partial transcripts and final `turn_end` commits
/// so revised speech instantly supersedes stale speculative work (`<5ms` via `cancel_notify`).
#[derive(Debug, Default)]
pub struct EarlyDecisionSession {
    generation: AtomicU64,
}

impl EarlyDecisionSession {
    pub fn new() -> Self {
        Self {
            generation: AtomicU64::new(0),
        }
    }

    pub fn next_generation(&self) -> u64 {
        self.generation.fetch_add(1, Ordering::SeqCst) + 1
    }

    pub fn current_generation(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    pub fn is_stale(&self, gen_id: u64) -> bool {
        self.generation.load(Ordering::SeqCst) != gen_id
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_early_decision_tiers_and_safety() {
        assert!(matches!(
            classify_partial_speech("别发！停下", true),
            EarlyAction::AbortNow { .. }
        ));
        assert!(matches!(
            classify_partial_speech("停", true),
            EarlyAction::AbortNow { .. }
        ));
        // When idle, "等一下" / "停" MUST NOT wipe the growing utterance buffer mid-sentence!
        assert_eq!(
            classify_partial_speech("等一下", false),
            EarlyAction::KeepListening
        );
        assert_eq!(
            classify_partial_speech("停", false),
            EarlyAction::KeepListening
        );
        assert!(matches!(
            classify_partial_speech("帮我打开画图软件画一只鹈鹕", false),
            EarlyAction::PrefetchScreen { .. }
        ));
        assert_eq!(
            classify_partial_speech("嗯那个我想一下", false),
            EarlyAction::KeepListening
        );

        let sess = EarlyDecisionSession::new();
        let g1 = sess.next_generation();
        assert!(!sess.is_stale(g1));
        let g2 = sess.next_generation();
        assert!(sess.is_stale(g1));
        assert!(!sess.is_stale(g2));
    }
}
