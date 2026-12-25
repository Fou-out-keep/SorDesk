pub mod instant;
pub mod llm;
pub mod mcp;
pub mod orchestrator;
pub mod playbooks;
pub mod tools;
pub mod workspace;

pub use instant::{is_barge_in_stop_phrase, match_instant_command, InstantCommand};
pub use llm::{
    extract_streaming_thought, is_endpoint_tripped, is_local_or_lan_url, mark_endpoint_down,
    mark_endpoint_up, probe_openai_endpoint, shared_http_client, transcribe_audio_api,
    BrainResponse, LlmProvider, OpenAiCompatibleBrain,
};
pub use mcp::McpBridge;
pub use orchestrator::{needs_screen_vision, AgentOrchestrator};
pub use playbooks::PlaybookRegistry;
pub use tools::{Tool, ToolContext, ToolRegistry};
pub use workspace::WorkspaceIndex;
