use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GpuTelemetry {
    pub available: bool,
    pub vendor: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub card: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pool: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub used_gib: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_gib: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub vram_used_gib: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub vram_total_gib: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub temp_c: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RamTelemetry {
    pub used_gib: f64,
    pub total_gib: f64,
    pub percent: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DiskTelemetry {
    pub used_gib: f64,
    pub total_gib: f64,
    pub free_gib: f64,
    pub percent: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PrivacyState {
    pub enabled: bool,
    pub backend: String,
    pub supported: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VirtualDisplayStatus {
    pub platform: String,
    pub driver: String,
    pub loaded: bool,
    pub available: bool,
    pub active: bool,
    pub connected_outputs: Vec<String>,
    pub virtual_outputs: Vec<String>,
    pub setup_script: String,
    pub hint: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PortalSummary {
    pub active: bool,
    pub width: u32,
    pub height: u32,
    pub state: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OpsTelemetry {
    pub ok: bool,
    pub platform: String,
    pub hostname: String,
    pub latency_ms: f64,
    pub cpu_load1: Option<f64>,
    pub gpu: GpuTelemetry,
    pub ram: RamTelemetry,
    pub disk: DiskTelemetry,
    pub portal: PortalSummary,
    pub privacy: PrivacyState,
    pub virtual_display: VirtualDisplayStatus,
    pub summary: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OpsActionResult {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub backend: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ActiveWindowInfo {
    pub app: String,
    pub title: String,
    pub summary: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OcrItem {
    /// Normalized 0..1000 center coordinates
    pub nx: i32,
    pub ny: i32,
    pub text: String,
    pub score: f32,
}

/// Unified interactive UI element descriptor produced by Tier-0 structural perception
/// (Chrome CDP `buildDomTree.js` or Windows Win32 UI Automation / UFO² pruned tree).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UiElement {
    pub id: usize,
    pub role: String,
    pub name: String,
    /// Normalized `[0.0, 1.0]` center coordinates & box dimensions
    pub nx: f64,
    pub ny: f64,
    pub bw: f64,
    pub bh: f64,
    /// Origin channel: `"cdp_dom"` | `"win_uia"` | `"ocr"`
    pub source: String,
    #[serde(default)]
    pub is_new: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolSpec {
    pub name: String,
    pub description: String,
    pub parameters_schema: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct McpServerConfig {
    pub name: String,
    pub command: String,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub enabled: bool,
}

pub fn default_provider_presets() -> Value {
    json!({
        "llm": [
            {"id": "ollama", "label": "Ollama (本地)", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5vl:7b", "need_key": false},
            {"id": "lmstudio", "label": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "model": "qwen2.5-vl-7b-instruct", "need_key": false},
            {"id": "dashscope", "label": "阿里云百炼 (Qwen-VL)", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-vl-max-latest", "need_key": true},
            {"id": "openai", "label": "OpenAI", "base_url": "https://api.openai.com/v1", "model": "gpt-4o", "need_key": true},
            {"id": "custom_gateway", "label": "自定义 / 聚合网关", "base_url": "http://127.0.0.1:8000/v1", "model": "", "need_key": false},
        ],
        "asr": [
            {"id": "builtin", "label": "内置 CPU SenseVoice (留空)", "base_url": "", "model": "", "protocol": "auto"},
            {"id": "reuse_primary", "label": "复用主大脑网关", "base_url": "", "model": "Qwen3-ASR-1.7B", "protocol": "auto"},
            {"id": "siliconflow", "label": "硅基流动 (SenseVoice)", "base_url": "https://api.siliconflow.cn/v1", "model": "FunAudioLLM/SenseVoiceSmall", "protocol": "openai_audio"},
            {"id": "openai_whisper", "label": "OpenAI Whisper", "base_url": "https://api.openai.com/v1", "model": "whisper-1", "protocol": "openai_audio"},
        ],
        "gui": [
            {"id": "builtin", "label": "主大脑直连 (留空)", "base_url": "", "model": ""},
            {"id": "reuse_primary", "label": "复用主大脑网关", "base_url": "", "model": "MAI-UI-8B"},
            {"id": "custom_gui", "label": "独立视觉接口", "base_url": "http://127.0.0.1:8000/v1", "model": "MAI-UI-8B"},
        ],
    })
}
