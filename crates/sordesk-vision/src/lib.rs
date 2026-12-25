pub mod audio;
pub mod frame;
pub mod grounder;
pub mod ocr;
pub mod sensevoice;
pub mod turn;

pub use audio::{
    decode_wav_pcm16, encode_wav_16k, pcm16_le_to_f32, trim_wav_silence_16k,
    whisper_log_mel_80x800, TrimStats,
};
pub use frame::{
    annotate_som_badges, compute_tile_signatures, compute_tile_signatures_from_image,
    crop_dirty_patch, crop_region_hd, diff_tile_signatures, downscale_for_planning,
    find_duplicate_ocr_candidates, frame_diff_score, frame_signature, image_dimensions,
    local_patch_signature, parse_grounder_coordinate, parse_mai_coordinate,
    parse_video_timecode_from_ocr, smart_resize_dims, DirtyRegion, SomCandidate,
    TileGridSignature, TILE_COUNT,
};
pub use grounder::{GrounderHit, GuiGrounder};
pub use ocr::{OcrCacheStats, OcrProvider, PpOcrV6Engine};
pub use sensevoice::{ensure_wav_16k_bytes, SenseVoiceEngine, SenseVoiceResult};
pub use turn::{
    discover_ort_dylib, init_ort_dynamic, SileroVad, SmartTurnV3, StreamingTurnTracker,
    TurnConfig, TurnEvent,
};
