/// Cross-platform key name -> Win32 Virtual-Key (VK) mapping (tested on Linux & Windows CI).
pub fn key_to_win_vk(key: &str) -> Option<u16> {
    let k = key.trim();
    match k {
        "Control_L" | "ctrl" | "Ctrl" | "Control" => Some(0xA2),
        "Control_R" => Some(0xA3),
        "Shift_L" | "shift" | "Shift" => Some(0xA0),
        "Shift_R" => Some(0xA1),
        "Alt_L" | "alt" | "Alt" => Some(0xA4),
        "Alt_R" => Some(0xA5),
        "Super_L" | "Meta_L" | "Win" | "win" => Some(0x5B),
        "Return" | "Enter" | "enter" => Some(0x0D),
        "Escape" | "Esc" | "esc" => Some(0x1B),
        "BackSpace" | "Backspace" => Some(0x08),
        "Tab" | "tab" => Some(0x09),
        "space" | "Space" | " " => Some(0x20),
        "Delete" | "Del" => Some(0x2E),
        "Home" => Some(0x24),
        "End" => Some(0x23),
        "Page_Up" | "PageUp" => Some(0x21),
        "Page_Down" | "PageDown" => Some(0x22),
        "Left" => Some(0x25),
        "Up" => Some(0x26),
        "Right" => Some(0x27),
        "Down" => Some(0x28),
        "F1" => Some(0x70),
        "F2" => Some(0x71),
        "F3" => Some(0x72),
        "F4" => Some(0x73),
        "F5" => Some(0x74),
        "F6" => Some(0x75),
        "F7" => Some(0x76),
        "F8" => Some(0x77),
        "F9" => Some(0x78),
        "F10" => Some(0x79),
        "F11" => Some(0x7A),
        "F12" => Some(0x7B),
        "VolumeMute" | "XF86AudioMute" => Some(0xAD),
        "VolumeDown" | "XF86AudioLowerVolume" => Some(0xAE),
        "VolumeUp" | "XF86AudioRaiseVolume" => Some(0xAF),
        "plus" | "equal" | "+" | "=" => Some(0xBB),
        "minus" | "-" => Some(0xBD),
        "grave" | "`" => Some(0xC0),
        _ => {
            let mut chars = k.chars();
            if let (Some(ch), None) = (chars.next(), chars.next()) {
                let up = ch.to_ascii_uppercase();
                if up.is_ascii_alphanumeric() {
                    return Some(up as u16);
                }
            }
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_win_vk_mapping() {
        assert_eq!(key_to_win_vk("Control_L"), Some(0xA2));
        assert_eq!(key_to_win_vk("Return"), Some(0x0D));
        assert_eq!(key_to_win_vk("Right"), Some(0x27));
        assert_eq!(key_to_win_vk("F5"), Some(0x74));
        assert_eq!(key_to_win_vk("VolumeMute"), Some(0xAD));
        assert_eq!(key_to_win_vk("VolumeUp"), Some(0xAF));
        assert_eq!(key_to_win_vk("VolumeDown"), Some(0xAE));
        assert_eq!(key_to_win_vk("c"), Some(b'C' as u16));
    }
}
