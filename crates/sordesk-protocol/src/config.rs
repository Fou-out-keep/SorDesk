use anyhow::Result;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use rand::RngCore;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

/// Unified host runtime configuration — 100% compatible with existing
/// `config.env`, `data/settings.json`, and `data/auth_token.txt`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppConfig {
    #[serde(skip)]
    pub root_dir: PathBuf,
    #[serde(skip)]
    pub data_dir: PathBuf,
    #[serde(skip)]
    pub models_dir: PathBuf,

    pub host: String,
    pub port: u16,

    // 1. Primary Vision-Language Brain (OpenAI-compatible)
    pub local_llm_base_url: String,
    pub local_llm_api_key: String,
    pub local_llm_model: String,

    // 2. Optional High-Precision ASR API (blank -> built-in CPU SenseVoice)
    pub asr_base_url: String,
    pub asr_api_key: String,
    pub asr_model: String,
    pub asr_protocol: String,
    pub asr_language: String,

    // 3. Optional GUI Icon Grounding API (blank -> Primary VLM direct)
    pub gui_base_url: String,
    pub gui_api_key: String,
    pub gui_model: String,

    // 4. Built-in PP-OCRv6 Small/Tiny
    pub ocr_mode: String,
    pub ocr_profile: String,
    pub local_ocr_url: String,

    // 5. Secondary Cloud Brains
    pub openai_base_url: String,
    pub openai_api_key: String,
    pub openai_model: String,
    pub gemini_api_key: String,
    pub gemini_model: String,
    pub default_brain_mode: String,

    // 6. Browser CDP, Workspace, Voice Stream & External MCP Servers
    pub chrome_cdp_url: String,
    pub workspace_roots: String,
    pub omni_front_mode: String,
    pub short_thinking_enabled: bool,

    // 7. v3.0 Harness Policy, Grounder Protocol & OS-Harm Safety Controls
    pub agent_policy: String,
    pub gui_protocol: String,
    pub confirm_chat_send: bool,
    pub speculative_batch_enabled: bool,

    #[serde(skip)]
    pub access_token: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct SettingsPatch {
    pub local_llm_base_url: Option<String>,
    pub local_llm_api_key: Option<String>,
    pub local_llm_model: Option<String>,
    pub ocr_mode: Option<String>,
    pub ocr_profile: Option<String>,
    pub local_ocr_url: Option<String>,
    pub asr_base_url: Option<String>,
    pub asr_api_key: Option<String>,
    pub asr_model: Option<String>,
    pub asr_protocol: Option<String>,
    pub gui_base_url: Option<String>,
    pub gui_api_key: Option<String>,
    pub gui_model: Option<String>,
    pub openai_base_url: Option<String>,
    pub openai_api_key: Option<String>,
    pub openai_model: Option<String>,
    pub gemini_api_key: Option<String>,
    pub gemini_model: Option<String>,
    pub default_brain_mode: Option<String>,
    pub chrome_cdp_url: Option<String>,
    pub asr_language: Option<String>,
    pub workspace_roots: Option<String>,
    pub omni_front_mode: Option<String>,
    pub agent_policy: Option<String>,
    pub gui_protocol: Option<String>,
    pub confirm_chat_send: Option<bool>,
    pub speculative_batch_enabled: Option<bool>,
}

fn parse_env_file(path: &Path) -> HashMap<String, String> {
    let mut map = HashMap::new();
    let Ok(content) = fs::read_to_string(path) else {
        return map;
    };
    for raw in content.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            let clean_v = v
                .trim()
                .trim_matches('"')
                .trim_matches('\'')
                .trim()
                .to_string();
            map.insert(k.trim().to_string(), clean_v);
        }
    }
    map
}

fn clean_url(s: &str) -> String {
    s.trim()
        .trim_matches('"')
        .trim_matches('\'')
        .trim()
        .trim_end_matches('/')
        .to_string()
}

fn clean_str(s: &str) -> String {
    s.trim()
        .trim_matches('"')
        .trim_matches('\'')
        .trim()
        .to_string()
}

impl AppConfig {
    pub fn load(root_dir: PathBuf) -> Result<Self> {
        let data_dir = root_dir.join("data");
        let models_dir = data_dir.join("models");
        let _ = fs::create_dir_all(&data_dir);
        let _ = fs::create_dir_all(&models_dir);

        let env_map = parse_env_file(&root_dir.join("config.env"));
        let get = |key: &str, default: &str| -> String {
            std::env::var(key)
                .ok()
                .or_else(|| env_map.get(key).cloned())
                .unwrap_or_else(|| default.to_string())
        };

        let host = get("HOST", "127.0.0.1");
        let port = get("PORT", "8770").parse::<u16>().unwrap_or(8770);

        let token_path = data_dir.join("auth_token.txt");
        let mut access_token = get("ACCESS_TOKEN", "").trim().to_string();
        if access_token.is_empty() {
            if let Ok(existing) = fs::read_to_string(&token_path) {
                access_token = existing.trim().to_string();
            }
            if access_token.is_empty() {
                let mut bytes = [0u8; 12];
                rand::thread_rng().fill_bytes(&mut bytes);
                access_token = URL_SAFE_NO_PAD.encode(bytes);
                let _ = fs::write(&token_path, format!("{access_token}\n"));
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let _ = fs::set_permissions(&token_path, fs::Permissions::from_mode(0o600));
                }
            }
        }

        let mut cfg = Self {
            root_dir,
            data_dir,
            models_dir,
            host,
            port,
            local_llm_base_url: clean_url(&get("LOCAL_LLM_BASE_URL", "http://127.0.0.1:11434/v1")),
            local_llm_api_key: clean_str(&get("LOCAL_LLM_API_KEY", "")),
            local_llm_model: clean_str(&get("LOCAL_LLM_MODEL", "qwen2.5vl:7b")),
            asr_base_url: clean_url(&get("ASR_BASE_URL", "")),
            asr_api_key: clean_str(&get("ASR_API_KEY", "")),
            asr_model: clean_str(&get("ASR_MODEL", "")),
            asr_protocol: clean_str(&get("ASR_PROTOCOL", "auto")),
            asr_language: clean_str(&get("ASR_LANGUAGE", "zh")),
            gui_base_url: clean_url(&get("GUI_BASE_URL", "")),
            gui_api_key: clean_str(&get("GUI_API_KEY", "")),
            gui_model: clean_str(&get("GUI_MODEL", "")),
            ocr_mode: clean_str(&get("OCR_MODE", "builtin")),
            ocr_profile: clean_str(&get("OCR_PROFILE", "small")),
            local_ocr_url: clean_url(&get("LOCAL_OCR_URL", "")),
            openai_base_url: clean_url(&get("OPENAI_BASE_URL", "https://api.openai.com/v1")),
            openai_api_key: clean_str(&get("OPENAI_API_KEY", "")),
            openai_model: clean_str(&get("OPENAI_MODEL", "gpt-4o")),
            gemini_api_key: clean_str(&get("GEMINI_API_KEY", "")),
            gemini_model: clean_str(&get("GEMINI_MODEL", "gemini-2.5-flash")),
            default_brain_mode: clean_str(&get("DEFAULT_BRAIN_MODE", "local")),
            chrome_cdp_url: clean_url(&get("CHROME_CDP_URL", "http://127.0.0.1:9222")),
            workspace_roots: clean_str(&get("WORKSPACE_ROOTS", "")),
            omni_front_mode: clean_str(&get("OMNI_FRONT_MODE", "precision")),
            short_thinking_enabled: matches!(
                get("SHORT_THINKING_ENABLED", "true").to_lowercase().as_str(),
                "1" | "true" | "yes"
            ),
            agent_policy: clean_str(&get("AGENT_POLICY", "hybrid_aci")),
            gui_protocol: clean_str(&get("GUI_PROTOCOL", "auto")),
            confirm_chat_send: matches!(
                get("CONFIRM_CHAT_SEND", "true").to_lowercase().as_str(),
                "1" | "true" | "yes"
            ),
            speculative_batch_enabled: matches!(
                get("SPECULATIVE_BATCH_ENABLED", "true").to_lowercase().as_str(),
                "1" | "true" | "yes"
            ),
            access_token,
        };
        cfg.load_runtime_overrides();
        Ok(cfg)
    }

    pub fn settings_json_path(&self) -> PathBuf {
        self.data_dir.join("settings.json")
    }

    fn load_runtime_overrides(&mut self) {
        let Ok(raw) = fs::read_to_string(self.settings_json_path()) else {
            return;
        };
        let Ok(val) = serde_json::from_str::<Value>(&raw) else {
            return;
        };
        let Some(obj) = val.as_object() else {
            return;
        };
        let apply_url = |dst: &mut String, key: &str| {
            if let Some(s) = obj.get(key).and_then(Value::as_str) {
                *dst = clean_url(s);
            }
        };
        let apply_str = |dst: &mut String, key: &str| {
            if let Some(s) = obj.get(key).and_then(Value::as_str) {
                *dst = clean_str(s);
            }
        };
        apply_url(&mut self.local_llm_base_url, "local_llm_base_url");
        apply_str(&mut self.local_llm_api_key, "local_llm_api_key");
        apply_str(&mut self.local_llm_model, "local_llm_model");
        apply_str(&mut self.ocr_mode, "ocr_mode");
        apply_str(&mut self.ocr_profile, "ocr_profile");
        apply_url(&mut self.local_ocr_url, "local_ocr_url");
        apply_url(&mut self.asr_base_url, "asr_base_url");
        apply_str(&mut self.asr_api_key, "asr_api_key");
        apply_str(&mut self.asr_model, "asr_model");
        apply_str(&mut self.asr_protocol, "asr_protocol");
        apply_url(&mut self.gui_base_url, "gui_base_url");
        apply_str(&mut self.gui_api_key, "gui_api_key");
        apply_str(&mut self.gui_model, "gui_model");
        apply_url(&mut self.openai_base_url, "openai_base_url");
        apply_str(&mut self.openai_api_key, "openai_api_key");
        apply_str(&mut self.openai_model, "openai_model");
        apply_str(&mut self.gemini_api_key, "gemini_api_key");
        apply_str(&mut self.gemini_model, "gemini_model");
        apply_str(&mut self.default_brain_mode, "default_brain_mode");
        apply_url(&mut self.chrome_cdp_url, "chrome_cdp_url");
        apply_str(&mut self.asr_language, "asr_language");
        apply_str(&mut self.workspace_roots, "workspace_roots");
        apply_str(&mut self.omni_front_mode, "omni_front_mode");
        apply_str(&mut self.agent_policy, "agent_policy");
        apply_str(&mut self.gui_protocol, "gui_protocol");
        if let Some(b) = obj.get("confirm_chat_send").and_then(Value::as_bool) {
            self.confirm_chat_send = b;
        }
        if let Some(b) = obj.get("speculative_batch_enabled").and_then(Value::as_bool) {
            self.speculative_batch_enabled = b;
        }
    }

    pub fn update_runtime_overrides(&mut self, patch: SettingsPatch) -> Result<()> {
        let mut existing: Map<String, Value> = fs::read_to_string(self.settings_json_path())
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default();

        macro_rules! set_url {
            ($field:ident) => {
                if let Some(v) = patch.$field {
                    let c = clean_url(&v);
                    self.$field = c.clone();
                    existing.insert(stringify!($field).to_string(), Value::String(c));
                }
            };
        }
        macro_rules! set_str {
            ($field:ident) => {
                if let Some(v) = patch.$field {
                    let c = clean_str(&v);
                    self.$field = c.clone();
                    existing.insert(stringify!($field).to_string(), Value::String(c));
                }
            };
        }
        macro_rules! set_secret {
            ($field:ident) => {
                if let Some(v) = patch.$field {
                    let c = clean_str(&v);
                    if c != "__KEEP__" {
                        self.$field = c.clone();
                        existing.insert(stringify!($field).to_string(), Value::String(c));
                    }
                }
            };
        }

        set_url!(local_llm_base_url);
        set_secret!(local_llm_api_key);
        set_str!(local_llm_model);
        set_str!(ocr_mode);
        set_str!(ocr_profile);
        set_url!(local_ocr_url);
        set_url!(asr_base_url);
        set_secret!(asr_api_key);
        set_str!(asr_model);
        set_str!(asr_protocol);
        set_url!(gui_base_url);
        set_secret!(gui_api_key);
        set_str!(gui_model);
        set_url!(openai_base_url);
        set_secret!(openai_api_key);
        set_str!(openai_model);
        set_secret!(gemini_api_key);
        set_str!(gemini_model);
        set_str!(default_brain_mode);
        set_url!(chrome_cdp_url);
        set_str!(asr_language);
        set_str!(workspace_roots);
        set_str!(omni_front_mode);
        set_str!(agent_policy);
        set_str!(gui_protocol);
        if let Some(v) = patch.confirm_chat_send {
            self.confirm_chat_send = v;
            existing.insert("confirm_chat_send".to_string(), Value::Bool(v));
        }
        if let Some(v) = patch.speculative_batch_enabled {
            self.speculative_batch_enabled = v;
            existing.insert("speculative_batch_enabled".to_string(), Value::Bool(v));
        }

        for dead in [
            "asr_gpu_enabled",
            "mai_ui_enabled",
            "tts_enabled",
            "stream_fps",
            "stream_quality",
        ] {
            existing.remove(dead);
        }

        let path = self.settings_json_path();
        let formatted = serde_json::to_string_pretty(&existing)?;
        fs::write(&path, format!("{formatted}\n"))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
        }
        Ok(())
    }

    /// Resolve effective ASR endpoint: `(base_url, api_key, model, reused_primary)`.
    pub fn resolved_asr_endpoint(&self) -> (String, String, String, bool) {
        let raw_url = clean_url(&self.asr_base_url);
        let raw_key = clean_str(&self.asr_api_key);
        let raw_model = clean_str(&self.asr_model);
        let p_url = clean_url(&self.local_llm_base_url);
        let p_key = clean_str(&self.local_llm_api_key);

        if !raw_url.is_empty() {
            let eff_key = if !raw_key.is_empty() {
                raw_key
            } else if raw_url == p_url {
                p_key
            } else {
                String::new()
            };
            let eff_model = if raw_model.is_empty() {
                "whisper-1".to_string()
            } else {
                raw_model
            };
            return (raw_url, eff_key, eff_model, false);
        }
        if !raw_model.is_empty() && !p_url.is_empty() {
            let eff_key = if !raw_key.is_empty() { raw_key } else { p_key };
            return (p_url, eff_key, raw_model, true);
        }
        (String::new(), String::new(), String::new(), false)
    }

    /// Resolve effective GUI grounding endpoint: `(base_url, api_key, model, reused_primary)`.
    pub fn resolved_gui_endpoint(&self) -> (String, String, String, bool) {
        let raw_url = clean_url(&self.gui_base_url);
        let raw_key = clean_str(&self.gui_api_key);
        let raw_model = clean_str(&self.gui_model);
        let p_url = clean_url(&self.local_llm_base_url);
        let p_key = clean_str(&self.local_llm_api_key);

        if !raw_url.is_empty() {
            let eff_key = if !raw_key.is_empty() {
                raw_key
            } else if raw_url == p_url {
                p_key
            } else {
                String::new()
            };
            let eff_model = if raw_model.is_empty() {
                "MAI-UI-8B".to_string()
            } else {
                raw_model
            };
            return (raw_url, eff_key, eff_model, false);
        }
        if !raw_model.is_empty() && !p_url.is_empty() {
            let eff_key = if !raw_key.is_empty() { raw_key } else { p_key };
            return (p_url, eff_key, raw_model, true);
        }
        (String::new(), String::new(), String::new(), false)
    }

    pub fn public_dict(&self) -> Value {
        json!({
            "host": self.host,
            "port": self.port,
            "local_llm_base_url": self.local_llm_base_url,
            "local_llm_configured": !self.local_llm_api_key.is_empty(),
            "local_llm_model": self.local_llm_model,
            "ocr_mode": self.ocr_mode,
            "ocr_profile": self.ocr_profile,
            "local_ocr_url": self.local_ocr_url,
            "asr_base_url": self.asr_base_url,
            "asr_configured": !self.asr_api_key.is_empty(),
            "asr_model": self.asr_model,
            "asr_protocol": self.asr_protocol,
            "gui_base_url": self.gui_base_url,
            "gui_configured": !self.gui_api_key.is_empty(),
            "gui_model": self.gui_model,
            "openai_base_url": self.openai_base_url,
            "openai_configured": !self.openai_api_key.is_empty(),
            "openai_model": self.openai_model,
            "gemini_configured": !self.gemini_api_key.is_empty(),
            "gemini_model": self.gemini_model,
            "default_brain_mode": self.default_brain_mode,
            "chrome_cdp_url": self.chrome_cdp_url,
            "asr_language": self.asr_language,
            "workspace_roots": self.workspace_roots,
            "omni_front_mode": self.omni_front_mode,
            "agent_policy": self.agent_policy,
            "gui_protocol": self.gui_protocol,
            "confirm_chat_send": self.confirm_chat_send,
            "speculative_batch_enabled": self.speculative_batch_enabled,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_gateway_reuse_resolution() {
        let dir = std::env::temp_dir().join("sordesk_cfg_test");
        let _ = fs::remove_dir_all(&dir);
        let mut cfg = AppConfig::load(dir.clone()).unwrap();
        assert_eq!(cfg.host, "127.0.0.1");
        cfg.local_llm_base_url = "http://127.0.0.1:11434/v1".into();
        cfg.local_llm_api_key = "secret-primary".into();
        cfg.asr_base_url.clear();
        cfg.asr_model = "Qwen3-ASR-1.7B".into();
        let (url, key, model, reused) = cfg.resolved_asr_endpoint();
        assert_eq!(url, "http://127.0.0.1:11434/v1");
        assert_eq!(key, "secret-primary");
        assert_eq!(model, "Qwen3-ASR-1.7B");
        assert!(reused);
        let _ = fs::remove_dir_all(&dir);
    }
}
