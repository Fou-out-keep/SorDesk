pub mod instant;
pub mod llm;
pub mod mcp;
pub mod orchestrator;
pub mod playbooks;
pub mod tools;
pub mod workspace;

pub use instant::{is_barge_in_stop_phrase, match_instant_command, InstantCommand};
pub use llm::{
    extract_streaming_thought, is_local_or_lan_url, probe_openai_endpoint, transcribe_audio_api,
    BrainResponse, LlmProvider, OpenAiCompatibleBrain,
};
pub use mcp::McpBridge;
pub use orchestrator::{needs_screen_vision, AgentOrchestrator};
pub use playbooks::PlaybookRegistry;
pub use tools::{Tool, ToolContext, ToolRegistry};
pub use workspace::WorkspaceIndex;
