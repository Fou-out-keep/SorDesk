from __future__ import annotations

import asyncio
import numpy as np

from app.gui_grounder import parse_mai_coordinate
from app.llm_router import AgentOrchestrator
from app.omni_front_brain import is_barge_in_stop_phrase, parse_omni_front_reply
from app.tts_service import split_tts_clauses, tts_service
from app.turn_detector import StreamingTurnTracker, predict_turn_complete, turn_detector_status


def test_parse_mai_coordinate_formats():
    # 1) Official MAI-UI <answer> JSON (0..999 scale)
    raw = '<grounding_think>locate gear icon</grounding_think>\n<answer>\n{"coordinate": [500, 250]}\n</answer>'
    parsed = parse_mai_coordinate(raw)
    assert parsed is not None
    (nx, ny), think = parsed
    assert abs(nx - 500 / 999.0) < 0.002
    assert abs(ny - 250 / 999.0) < 0.002
    assert "gear" in think

    # 2) Bbox 4-coord center fallback
    raw2 = '<answer>{"bbox": [100, 200, 300, 400]}</answer>'
    parsed2 = parse_mai_coordinate(raw2)
    assert parsed2 is not None
    (nx2, ny2), _ = parsed2
    assert abs(nx2 - 200 / 999.0) < 0.002
    assert abs(ny2 - 300 / 999.0) < 0.002


def test_omni_front_reply_parsing():
    assert is_barge_in_stop_phrase("停下")
    assert is_barge_in_stop_phrase("别点了！")
    assert not is_barge_in_stop_phrase("帮我打开微信")

    r1 = parse_omni_front_reply("[INTERRUPT]")
    assert r1["kind"] == "interrupt"

    r2 = parse_omni_front_reply("好的，我帮你打开微信。[DISPATCH:帮我打开微信]")
    assert r2["kind"] == "dispatch"
    assert r2["task_instruction"] == "帮我打开微信"
    assert "打开微信" in r2["spoken_reply"]

    r3 = parse_omni_front_reply("屏幕上显示的是 Antigravity 编辑器。")
    assert r3["kind"] == "direct_reply"


def test_tts_clause_splitting_and_synthesis():
    clauses = split_tts_clauses("好的，正在帮你打开微信。打开后请告诉我需要发给谁？")
    assert len(clauses) >= 2
    st = tts_service.status()
    assert st["ready"] is True
    pcm = tts_service.synthesize_clause_pcm16("你好，收到指令。")
    assert len(pcm) > 6400  # > 200ms 16kHz PCM16


def test_smart_turn_v3_and_streaming_tracker():
    st = turn_detector_status()
    assert st["smart_turn_ready"] is True
    assert st["silero_vad_ready"] is True

    # Synthesize a complete Chinese sentence via Kokoro TTS and feed it into Smart Turn v3.2 + StreamingTurnTracker
    pcm_complete = tts_service.synthesize_clause_pcm16("帮我打开微信。")
    f32_complete = np.frombuffer(pcm_complete, dtype=np.int16).astype(np.float32) / 32768.0
    res = predict_turn_complete(f32_complete)
    assert res["latency_ms"] < 250.0
    assert 0.0 <= res["probability"] <= 1.0

    # Feed speech + trailing silence in 200ms chunks into StreamingTurnTracker -> must detect speech & finish turn
    tracker = StreamingTurnTracker()
    silence = np.zeros(16000 * 2, dtype=np.int16).tobytes()
    stream_bytes = pcm_complete + silence
    got_barge = False
    got_utterance = None
    for off in range(0, len(stream_bytes), 6400):
        ev = tracker.feed_pcm16(stream_bytes[off : off + 6400])
        if ev["barge_in"]:
            got_barge = True
        if ev["utterance_f32"] is not None:
            got_utterance = ev["utterance_f32"]
            break
    assert got_barge is True
    assert got_utterance is not None and got_utterance.size > 4000

    # Quiet ambient room hiss (RMS ~0.003) must NOT falsely trigger utterance or barge-in
    rng = np.random.default_rng(42)
    hiss = (rng.normal(0.0, 0.003, size=16000 * 3).clip(-1.0, 1.0) * 32767).astype(np.int16).tobytes()
    t_noise = StreamingTurnTracker()
    for off in range(0, len(hiss), 6400):
        ev = t_noise.feed_pcm16(hiss[off : off + 6400])
        assert ev["barge_in"] is False
        assert ev["utterance_f32"] is None

    assert parse_omni_front_reply("[EMPTY]")["kind"] == "empty"
    assert parse_omni_front_reply("")["kind"] == "empty"


def test_orchestrator_clarify_resume():
    async def _run():
        orch = AgentOrchestrator()
        events = []

        async def emit(e):
            events.append(e)

        task = asyncio.create_task(orch._request_clarify("t1", "发给谁？", ["文件传输助手", "张三"], emit))
        await asyncio.sleep(0.05)
        assert orch.has_pending_clarify() is True
        assert events[-1]["type"] == "ask_user"
        cid = events[-1]["clarify_id"]
        assert orch.resolve_clarify("文件传输助手", clarify_id=cid) is True
        ans = await task
        assert ans == "文件传输助手"
        assert orch.has_pending_clarify() is False

    asyncio.run(_run())


def test_p0_p1_fixes_regression():
    from app.model_manager import model_manager, read_gtt_memory_gb
    from app.omni_front_brain import _omni_frame_diff, _omni_frame_sig, _resize_for_omni, omni_front_brain
    from app.system_ctl import get_active_window_info, is_external_messaging_window

    # P0-2: MAI-UI-8B command guarantees >= 1024 image tokens and 6144 context
    cmd, _, _ = model_manager._build_mai_ui_cmd()
    assert "--image-min-tokens" in cmd and "1024" in cmd
    assert "-c" in cmd and "6144" in cmd

    # P1-2: GTT sysfs headroom reader
    tot, used, free = read_gtt_memory_gb()
    assert tot > 10.0 and free >= 0.0

    # P1-3: Active window & external messaging confirmation guard
    win = get_active_window_info()
    assert isinstance(win, dict) and "app" in win
    assert is_external_messaging_window("wechat", "微信") is True
    assert is_external_messaging_window("gnome-terminal", "bash") is False

    # P0-6: Omni slow-brain memory feedback & 768px static-frame diff
    omni_front_brain.record_slow_brain_outcome("打开微信", "已打开微信窗口")
    assert len(omni_front_brain._pending_slow_notes) >= 1
    omni_front_brain._pending_slow_notes.clear()

    # P0-4: Slow Brain barge-in pause & resume gate
    async def _test_pause():
        orch = AgentOrchestrator()
        orch._active_task = asyncio.create_task(asyncio.sleep(5))
        orch.pause_for_barge_in()
        assert not orch._barge_pause_event.is_set()
        orch.resume_after_barge_in()
        assert orch._barge_pause_event.is_set()
        orch._active_task.cancel()
        try:
            await orch._active_task
        except asyncio.CancelledError:
            pass

    asyncio.run(_test_pause())

    # Regression: run_instruction emit_dedup must NEVER recurse on itself and must stamp evt_id!
    async def _test_emit_dedup():
        from app import llm_router

        orch = AgentOrchestrator()
        seen = []

        async def fake_emit(e):
            seen.append(e)

        orig_local = llm_router._call_local_llm

        async def fake_local(*args, **kwargs):
            return '{"action":"done","reply":"ok"}', "mock-local"

        llm_router._call_local_llm = fake_local
        try:
            rec = await orch.run_instruction("测试回复", "local", fake_emit, include_screen=False)
        finally:
            llm_router._call_local_llm = orig_local
        assert any(e.get("type") == "task_start" and e.get("evt_id") for e in seen), seen
        assert any(e.get("type") == "task_done" and e.get("evt_id") for e in seen), seen
        assert rec.get("reply") == "ok"

    asyncio.run(_test_emit_dedup())


def test_v21_workspace_gpu_asr_and_no_tts():
    from app.asr_service import asr_service
    from app.config import config
    from app.model_manager import find_llama_server_bin, model_manager
    from app.workspace_index import workspace_index

    # 1. Defaults: TTS disabled, hands-free precision mode enabled, GPU Qwen3-ASR-1.7B enabled
    assert config.tts_enabled is False
    assert config.omni_front_mode == "precision"
    assert config.asr_gpu_enabled is True

    # 2. Self-contained Vulkan llama-server + Qwen3-ASR-1.7B model spec ready
    srv = find_llama_server_bin()
    assert srv is not None and srv.exists()
    cmd, _, _ = model_manager._build_qwen3_asr_cmd()
    assert "--alias" in cmd and "Qwen3-ASR-1.7B" in cmd
    asr_st = asr_service.status()
    assert asr_st["gpu_asr_weights_ready"] is True

    # 3. Universal zero-hardcode workspace index discovers roots, IDE recent projects & resolves folders
    from pathlib import Path
    repo_root = str(Path(__file__).resolve().parent.parent)
    workspace_index.refresh(force=True)
    ws = workspace_index.status()
    assert ws["total_indexed_folders"] >= 5
    assert workspace_index.resolve_folder_path("recommend") == repo_root
    sibling_llamcpp = Path(repo_root).parent / "llamcpp"
    if sibling_llamcpp.is_dir():
        assert workspace_index.resolve_folder_path("llamcpp") == str(sibling_llamcpp.resolve())
        prompt = workspace_index.build_asr_context_prompt(screen_keywords="VSCode", recent_context="用户: 打开 VSCode")
        assert "VSCode" in prompt
        hint = workspace_index.build_llm_workspace_hint("帮我打开 VSCode 里面的 llamcpp 文件夹")
        assert str(sibling_llamcpp.resolve()) in hint

    # 4. Smart Turn v3.2 relaxed pause threshold (520ms) prevents mid-command breath cutoff
    tr = StreamingTurnTracker()
    assert tr.min_pause_ms >= 500


def test_v22_standalone_rapidocr_and_pluggable_tiers():
    import io
    from PIL import Image, ImageDraw
    from app.asr_service import asr_service
    from app.config import config
    from app.gui_grounder import gui_grounder
    from app.llm_router import _is_kllmq_local_endpoint, _is_local_llm_saturated
    from app.ocr_service import ocr_service

    # 1. Built-in RapidOCR works with ZERO KllmQ dependency (force ocr_mode='builtin')
    img = Image.new("RGB", (800, 300), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((80, 90), "Recommend v2.2 Settings", fill=(0, 0, 0))
    draw.text((80, 180), "Open VSCode Workspace", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    jpeg_bytes = buf.getvalue()

    orig_ocr_mode = config.ocr_mode
    try:
        config.ocr_mode = "builtin"
        items = asyncio.run(ocr_service.scan_items(jpeg_bytes, 800, 300))
        st_ocr = asyncio.run(ocr_service.status())
        assert st_ocr["online"] is True and st_ocr["builtin_ready"] is True, st_ocr
        joined = " ".join(t for _, _, t in items).lower()
        assert "vscode" in joined or "recommend" in joined, f"RapidOCR missed text: {items}"
    finally:
        config.ocr_mode = orig_ocr_mode

    # 2. Non-KllmQ URLs (Ollama / DashScope / Remote) NEVER falsely probe :8730
    orig_llm_url = config.local_llm_base_url
    try:
        config.local_llm_base_url = "http://127.0.0.1:11434/v1"
        assert _is_kllmq_local_endpoint(config.local_llm_base_url) is False
        busy, active, mx = asyncio.run(_is_local_llm_saturated())
        assert busy is False and mx >= 1
    finally:
        config.local_llm_base_url = orig_llm_url

    # 3. Pluggable ASR external override + built-in SenseVoice fallback status
    orig_asr_url, orig_asr_model = config.asr_base_url, config.asr_model
    try:
        config.asr_base_url = "https://api.siliconflow.cn/v1"
        config.asr_model = "FunAudioLLM/SenseVoiceSmall"
        st_ext = asr_service.status()
        assert st_ext["external_configured"] is True and "外部" in st_ext["engine"], st_ext
        config.asr_base_url = ""
        st_def = asr_service.status()
        assert st_def["external_configured"] is False and st_def["builtin_sensevoice_ready"] is True, st_def
    finally:
        config.asr_base_url, config.asr_model = orig_asr_url, orig_asr_model

    # 4. Pluggable GUI Grounder: external override vs graceful main_brain_fallback when disabled
    orig_gui_url, orig_mai = config.gui_base_url, config.mai_ui_enabled
    try:
        config.gui_base_url = "http://127.0.0.1:8007/v1"
        st_g1 = gui_grounder.status()
        assert st_g1["mode"] == "external" and st_g1["available"] is True, st_g1
        config.gui_base_url = ""
        config.mai_ui_enabled = False
        st_g2 = gui_grounder.status()
        assert st_g2["mode"] == "main_brain_fallback" and st_g2["available"] is False, st_g2
    finally:
        config.gui_base_url, config.mai_ui_enabled = orig_gui_url, orig_mai
