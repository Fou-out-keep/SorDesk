/// Cross-platform key name mapper for both Linux X11 KeySyms (Wayland Portal `NotifyKeyboardKeysym`)
/// and Windows Win32 Virtual-Key codes (`SendInput`).

/// Convert a cross-platform key name into a Linux evdev mouse button code.
pub fn mouse_button_to_evdev(button: &str) -> i32 {
    match button.trim().to_lowercase().as_str() {
        "right" | "secondary" => 273,
        "middle" => 274,
        _ => 272, // BTN_LEFT
    }
}

/// Convert a cross-platform key name (or single Unicode char) to an X11 keysym for
/// `org.freedesktop.portal.RemoteDesktop.NotifyKeyboardKeysym`.
pub fn key_to_x11_keysym(key: &str) -> Option<i32> {
    let trimmed = key.trim();
    if trimmed.is_empty() {
        return None;
    }
    let ks = match trimmed.to_lowercase().as_str() {
        "backspace" => 0xFF08,
        "tab" => 0xFF09,
        "return" | "enter" => 0xFF0D,
        "escape" | "esc" => 0xFF1B,
        "delete" | "del" => 0xFFFF,
        "home" => 0xFF50,
        "left" | "arrowleft" => 0xFF51,
        "up" | "arrowup" => 0xFF52,
        "right" | "arrowright" => 0xFF53,
        "down" | "arrowdown" => 0xFF54,
        "page_up" | "pageup" => 0xFF55,
        "page_down" | "pagedown" => 0xFF56,
        "end" => 0xFF57,
        "insert" => 0xFF63,
        "space" => 0x0020,
        "shift_l" | "shift" => 0xFFE1,
        "shift_r" => 0xFFE2,
        "control_l" | "control" | "ctrl" => 0xFFE3,
        "control_r" => 0xFFE4,
        "alt_l" | "alt" => 0xFFE9,
        "alt_r" => 0xFFEA,
        "super_l" | "meta" | "win" | "super" => 0xFFEB,
        "f1" => 0xFFBE,
        "f2" => 0xFFBF,
        "f3" => 0xFFC0,
        "f4" => 0xFFC1,
        "f5" => 0xFFC2,
        "f6" => 0xFFC3,
        "f7" => 0xFFC4,
        "f8" => 0xFFC5,
        "f9" => 0xFFC6,
        "f10" => 0xFFC7,
        "f11" => 0xFFC8,
        "f12" => 0xFFC9,
        "plus" | "+" => 0x002B,
        "equal" | "=" => 0x003D,
        "minus" | "-" => 0x002D,
        "xf86audiomute" | "volumemute" => 0x1008FF12,
        "xf86audiolowervolume" | "volumedown" => 0x1008FF11,
        "xf86audioraisevolume" | "volumeup" => 0x1008FF13,
        "xf86audioplay" | "mediaplaypause" => 0x1008FF14,
        _ => {
            let mut chars = trimmed.chars();
            let ch = chars.next()?;
            if chars.next().is_some() {
                return None;
            }
            let cp = ch as u32;
            if (0x20..=0x7E).contains(&cp) {
                cp as i32
            } else {
                (0x0100_0000 | cp) as i32
            }
        }
    };
    Some(ks)
}

/// Convert a cross-platform key name to a Win32 Virtual-Key code (`VK_*`).
pub fn key_to_win_vk(key: &str) -> Option<u16> {
    let low = key.trim().to_lowercase();
    if low.is_empty() {
        return None;
    }
    let vk = match low.as_str() {
        "backspace" => 0x08,
        "tab" => 0x09,
        "return" | "enter" => 0x0D,
        "shift_l" => 0xA0,
        "shift" => 0x10,
        "control_l" => 0xA2,
        "control" | "ctrl" => 0x11,
        "alt_l" => 0xA4,
        "alt" => 0x12,
        "escape" | "esc" => 0x1B,
        "space" => 0x20,
        "page_up" | "pageup" => 0x21,
        "page_down" | "pagedown" => 0x22,
        "end" => 0x23,
        "home" => 0x24,
        "left" | "arrowleft" => 0x25,
        "up" | "arrowup" => 0x26,
        "right" | "arrowright" => 0x27,
        "down" | "arrowdown" => 0x28,
        "insert" => 0x2D,
        "delete" | "del" => 0x2E,
        "super_l" | "meta" | "win" | "super" => 0x5B,
        "f1" => 0x70,
        "f2" => 0x71,
        "f3" => 0x72,
        "f4" => 0x73,
        "f5" => 0x74,
        "f6" => 0x75,
        "f7" => 0x76,
        "f8" => 0x77,
        "f9" => 0x78,
        "f10" => 0x79,
        "f11" => 0x7A,
        "f12" => 0x7B,
        "plus" | "equal" | "=" | "+" => 0xBB,
        "minus" | "-" => 0xBD,
        "xf86audiomute" | "volumemute" => 0xAD,
        "xf86audiolowervolume" | "volumedown" => 0xAE,
        "xf86audioraisevolume" | "volumeup" => 0xAF,
        _ => {
            if key.len() == 1 {
                let b = key.as_bytes()[0].to_ascii_uppercase();
                if b.is_ascii_alphanumeric() {
                    b as u16
                } else {
                    return None;
                }
            } else {
                return None;
            }
        }
    };
    Some(vk)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_win_vk_and_x11_keysym_mapping() {
        assert_eq!(key_to_win_vk("Return"), Some(0x0D));
        assert_eq!(key_to_win_vk("ctrl"), Some(0x11));
        assert_eq!(key_to_win_vk("c"), Some(b'C' as u16));
        assert_eq!(key_to_win_vk("XF86AudioMute"), Some(0xAD));
        assert_eq!(key_to_x11_keysym("Return"), Some(0xFF0D));
        assert_eq!(key_to_x11_keysym("Control_L"), Some(0xFFE3));
        assert_eq!(key_to_x11_keysym("space"), Some(0x0020));
        assert_eq!(key_to_x11_keysym("XF86AudioMute"), Some(0x1008FF12));
        assert_eq!(mouse_button_to_evdev("right"), 273);
    }
}
