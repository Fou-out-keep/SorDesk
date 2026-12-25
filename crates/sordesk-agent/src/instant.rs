/// Instant (<0.05ms) zero-LLM micro-command router for deterministic OS/media actions.
/// Includes a strict false-positive guard: complex multi-clause sentences always fall through to the VLM.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InstantCommand {
    KeyTap { key: &'static str, label: &'static str },
    KeyCombo { keys: &'static [&'static str], label: &'static str },
    OpsAction { action: &'static str, label: &'static str },
}

fn normalize_cmd(raw: &str) -> String {
    let trimmed = raw
        .trim()
        .trim_matches(|c: char| {
            matches!(
                c,
                '。' | '，' | '！' | '？' | '.' | ',' | '!' | '?' | ' ' | '\t' | '\n'
            )
        })
        .to_lowercase();
    for prefix in ["帮我", "请帮我", "请", "麻烦", "给我", "赶紧", "立刻", "马上"] {
        if let Some(rest) = trimmed.strip_prefix(prefix) {
            return rest.trim().to_string();
        }
    }
    trimmed
}

/// Detect explicit user stop / abort phrases during voice barge-in.
pub fn is_barge_in_stop_phrase(text: &str) -> bool {
    let t = normalize_cmd(text);
    if t.is_empty() || t.chars().count() > 14 {
        return false;
    }
    matches!(
        t.as_str(),
        "停" | "停下"
            | "停止"
            | "别动"
            | "别点"
            | "别点了"
            | "别发"
            | "别发了"
            | "取消"
            | "算了"
            | "等一下"
            | "等等"
            | "先停"
            | "先停一下"
            | "住手"
            | "stop"
            | "cancel"
            | "abort"
            | "wait"
    )
}

/// Match deterministic zero-LLM instant commands.
/// Returns `None` if the utterance looks complex (>12 chars or contains multi-step connectors).
pub fn match_instant_command(raw: &str) -> Option<InstantCommand> {
    let t = normalize_cmd(raw);
    if t.is_empty() || t.chars().count() > 12 {
        return None;
    }
    // Never intercept compound or conditional instructions
    for connector in ["然后", "并且", "再去", "顺便", "如果", "把", "搜索", "打开", "发给"] {
        if t.contains(connector) {
            return None;
        }
    }

    match t.as_str() {
        "暂停" | "继续播放" | "播放" | "暂停播放" | "暂停一下" | "play" | "pause" => {
            Some(InstantCommand::KeyTap {
                key: "space",
                label: "播放 / 暂停 (Space)",
            })
        }
        "静音" | "取消静音" | "mute" => Some(InstantCommand::KeyTap {
            key: "XF86AudioMute",
            label: "静音切换",
        }),
        "声音大一点" | "调大音量" | "音量加" | "大声点" | "volume up" => {
            Some(InstantCommand::KeyTap {
                key: "XF86AudioRaiseVolume",
                label: "调高音量",
            })
        }
        "声音小一点" | "调小音量" | "音量减" | "小声点" | "volume down" => {
            Some(InstantCommand::KeyTap {
                key: "XF86AudioLowerVolume",
                label: "调低音量",
            })
        }
        "全屏" | "退出全屏" => Some(InstantCommand::KeyTap {
            key: "f",
            label: "切换全屏 (F)",
        }),
        "刷新" | "刷新页面" | "refresh" => Some(InstantCommand::KeyCombo {
            keys: &["ctrl", "r"],
            label: "刷新页面 (Ctrl+R)",
        }),
        "关闭标签" | "关闭标签页" | "关掉这个标签" | "close tab" => {
            Some(InstantCommand::KeyCombo {
                keys: &["ctrl", "w"],
                label: "关闭标签页 (Ctrl+W)",
            })
        }
        "复制" | "copy" => Some(InstantCommand::KeyCombo {
            keys: &["ctrl", "c"],
            label: "复制 (Ctrl+C)",
        }),
        "粘贴" | "paste" => Some(InstantCommand::KeyCombo {
            keys: &["ctrl", "v"],
            label: "粘贴 (Ctrl+V)",
        }),
        "撤销" | "撤回" | "undo" => Some(InstantCommand::KeyCombo {
            keys: &["ctrl", "z"],
            label: "撤销 (Ctrl+Z)",
        }),
        "返回上一页" | "后退" => Some(InstantCommand::KeyCombo {
            keys: &["alt", "Left"],
            label: "后退 (Alt+Left)",
        }),
        "锁屏" | "锁定屏幕" | "lock screen" => Some(InstantCommand::OpsAction {
            action: "lock_screen",
            label: "锁定宿主屏幕",
        }),
        "开启隐私屏" | "黑屏" | "隐藏屏幕" => Some(InstantCommand::OpsAction {
            action: "privacy_on",
            label: "开启本地物理隐私屏",
        }),
        "关闭隐私屏" | "亮屏" | "恢复屏幕" => Some(InstantCommand::OpsAction {
            action: "privacy_off",
            label: "关闭本地物理隐私屏",
        }),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_instant_command_guard() {
        assert_eq!(
            match_instant_command("请帮我暂停播放。"),
            Some(InstantCommand::KeyTap {
                key: "space",
                label: "播放 / 暂停 (Space)"
            })
        );
        assert_eq!(
            match_instant_command("开启隐私屏"),
            Some(InstantCommand::OpsAction {
                action: "privacy_on",
                label: "开启本地物理隐私屏"
            })
        );
        // Compound instruction MUST fall through to VLM
        assert_eq!(match_instant_command("暂停视频然后打开终端"), None);
        assert_eq!(match_instant_command("把微信发给张三"), None);
        assert!(is_barge_in_stop_phrase("别点了！"));
        assert!(!is_barge_in_stop_phrase("停一下然后帮我打开浏览器搜索天气"));
    }
}
