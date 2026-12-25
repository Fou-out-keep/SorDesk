use serde::Deserialize;
use sordesk_protocol::ActiveWindowInfo;
use std::fs;
use std::path::Path;
use tracing::{info, warn};

const BUILTIN_TOML: &str = include_str!("../../../playbooks/builtin.toml");

#[derive(Debug, Clone, Deserialize)]
pub struct PlaybookEntry {
    pub name: String,
    pub keywords: Vec<String>,
    pub hint: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct ModalDetection {
    #[serde(default)]
    pub cues: Vec<String>,
}

#[derive(Debug, Clone, Default, Deserialize)]
struct PlaybookFile {
    #[serde(default)]
    playbooks: Vec<PlaybookEntry>,
    #[serde(default)]
    modal_detection: ModalDetection,
}

/// Declarative App Playbook registry loaded dynamically from `playbooks/*.toml`
/// (zero recompilation needed for users adding custom desktop app workflows!).
#[derive(Debug, Clone)]
pub struct PlaybookRegistry {
    pub entries: Vec<PlaybookEntry>,
    pub modal_cues: Vec<String>,
}

impl PlaybookRegistry {
    pub fn load(root_dir: &Path) -> Self {
        let mut entries = Vec::new();
        let mut modal_cues = Vec::new();

        let dir = root_dir.join("playbooks");
        let mut loaded_from_disk = false;
        if let Ok(rd) = fs::read_dir(&dir) {
            let mut files: Vec<_> = rd
                .flatten()
                .map(|e| e.path())
                .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("toml"))
                .collect();
            files.sort();
            for path in files {
                match fs::read_to_string(&path).ok().and_then(|s| toml::from_str::<PlaybookFile>(&s).ok()) {
                    Some(pf) => {
                        entries.extend(pf.playbooks);
                        modal_cues.extend(pf.modal_detection.cues);
                        loaded_from_disk = true;
                    }
                    None => warn!(path = %path.display(), "Failed to parse playbook TOML"),
                }
            }
        }

        if !loaded_from_disk {
            if let Ok(pf) = toml::from_str::<PlaybookFile>(BUILTIN_TOML) {
                entries.extend(pf.playbooks);
                modal_cues.extend(pf.modal_detection.cues);
            }
        }

        info!(
            playbooks = entries.len(),
            modal_cues = modal_cues.len(),
            "Loaded declarative app playbooks"
        );
        Self {
            entries,
            modal_cues,
        }
    }

    pub fn hint_for_window(&self, win: &ActiveWindowInfo) -> Option<String> {
        let hay = format!("{} {}", win.app, win.title).to_lowercase();
        if hay.trim().is_empty() {
            return None;
        }
        for entry in &self.entries {
            if entry
                .keywords
                .iter()
                .any(|kw| !kw.is_empty() && hay.contains(&kw.to_lowercase()))
            {
                return Some(entry.hint.clone());
            }
        }
        None
    }

    pub fn is_modal_or_popup(&self, win: &ActiveWindowInfo) -> bool {
        let hay = format!("{} {}", win.app, win.title).to_lowercase();
        self.modal_cues
            .iter()
            .any(|cue| !cue.is_empty() && hay.contains(&cue.to_lowercase()))
    }

    /// Detect unexpected foreground focus hijacks between actions (e.g. UAC/Auth/Update popups).
    pub fn detect_focus_shift_note(
        &self,
        prev: &ActiveWindowInfo,
        curr: &ActiveWindowInfo,
    ) -> Option<String> {
        if prev.app.is_empty() || curr.app.is_empty() {
            return None;
        }
        if prev.app.eq_ignore_ascii_case(&curr.app) && prev.title == curr.title {
            return None;
        }
        if self.is_modal_or_popup(curr) {
            Some(format!(
                "⚠️ 焦点突变为弹窗/授权对话框 [{} - {}]，请先确认或关闭该弹窗再继续原任务。",
                curr.app, curr.title
            ))
        } else if !prev.app.eq_ignore_ascii_case(&curr.app) {
            Some(format!(
                "焦点窗口已从 [{}] 切换为 [{} - {}]。",
                prev.app, curr.app, curr.title
            ))
        } else {
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn test_playbooks_toml_matching() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf();
        let reg = PlaybookRegistry::load(&root);
        assert!(reg.entries.len() >= 7);

        let win = ActiveWindowInfo {
            app: "google-chrome".into(),
            title: "Bilibili - Video".into(),
            summary: String::new(),
        };
        let hint = reg.hint_for_window(&win).unwrap();
        assert!(hint.contains("desktop_video_seek"));

        let modal = ActiveWindowInfo {
            app: "polkit-gnome".into(),
            title: "Authentication Required".into(),
            summary: String::new(),
        };
        assert!(reg.is_modal_or_popup(&modal));
        let shift = reg.detect_focus_shift_note(&win, &modal).unwrap();
        assert!(shift.contains("弹窗"));
    }
}
