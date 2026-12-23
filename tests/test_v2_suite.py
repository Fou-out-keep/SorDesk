from __future__ import annotations

import asyncio
import wave
from pathlib import Path
import numpy as np

from app.gui_grounder import parse_mai_coordinate
from app.llm_router import AgentOrchestrator
from app.omni_front_brain import is_barge_in_stop_phrase, parse_omni_front_reply
from app.turn_detector import StreamingTurnTracker, predict_turn_complete, turn_detector_status

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _load_fixture_pcm16(name: str) -> bytes:
    with wave.open(str(FIXTURES_DIR / name), "rb") as wf:
        return wf.readframes(wf.getnframes())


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


def test_smart_turn_v3_and_streaming_tracker():
    st = turn_detector_status()
    assert st["smart_turn_ready"] is True
    assert st["silero_vad_ready"] is True

    # Load static Chinese test speech fixture and feed into Smart Turn v3.2 + StreamingTurnTracker
    pcm_complete = _load_fixture_pcm16("cmd_complete_zh.wav")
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
    from app.omni_front_brain import omni_front_brain
    from app.system_ctl import get_active_window_info, is_external_messaging_window

    # P1-3: Active window & external messaging confirmation guard
    win = get_active_window_info()
    assert isinstance(win, dict) and "app" in win
    assert is_external_messaging_window("wechat", "微信") is True
    assert is_external_messaging_window("gnome-terminal", "bash") is False

    # Slow-brain memory feedback ring buffer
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


def test_v23_pure_external_api_and_workspace():
    import os
    from pathlib import Path
    from app.asr_service import asr_service
    from app.config import ROOT_DIR, config
    from app.workspace_index import workspace_index

    # 1. Clean v2.4: ZERO legacy model_manager, tts_service, tunnel_ctl, or static web UI!
    assert config.omni_front_mode == "precision"
    assert config.ocr_mode == "builtin"
    for removed in ("app/model_manager.py", "app/tts_service.py", "app/tunnel_ctl.py", "app/static"):
        assert not (ROOT_DIR / removed).exists(), f"Legacy artifact still present: {removed}"

    # 1b. Verify 0ms background screen-keyword cache path
    async def _test_kw_cache():
        import time
        orch = AgentOrchestrator()
        orch.last_screen_keywords = "VSCode llamcpp Settings"
        orch._kw_cache_ts = time.monotonic()
        t0 = time.perf_counter()
        kw = await orch.get_live_screen_keywords()
        ms = (time.perf_counter() - t0) * 1000.0
        assert "llamcpp" in kw and ms < 5.0, f"Expected 0ms cached lookup, got {ms}ms"

    asyncio.run(_test_kw_cache())

    # 2. Obsolete hardcoded-port standalone scripts removed (pure universal OpenAI-compatible APIs only!)
    for removed_script in ("scripts/start_qwen3_asr.sh", "scripts/start_mai_ui.sh"):
        assert not (ROOT_DIR / removed_script).exists(), f"Obsolete hardcoded-port script still present: {removed_script}"

    # 3. Universal zero-hardcode workspace index discovers roots, IDE recent projects & resolves folders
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
    assert asr_service.status()["builtin_sensevoice_ready"] is True


def test_v22_standalone_rapidocr_and_pluggable_tiers():
    import io
    from PIL import Image, ImageDraw
    from app.asr_service import asr_service
    from app.config import config
    from app.gui_grounder import gui_grounder
    from app.llm_router import _is_kllmq_local_endpoint, _is_local_llm_saturated
    from app.ocr_service import ocr_service

    # 1. Built-in PP-OCRv6 Small works with ZERO KllmQ dependency, parallel rec & incremental box cache
    img = Image.new("RGB", (800, 300), color=(24, 25, 30))
    draw = ImageDraw.Draw(img)
    draw.text((80, 90), "Recommend v2.3 MAI-UI-8B", fill=(230, 236, 244))
    draw.text((80, 180), "Open VSCode Workspace", fill=(230, 236, 244))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    jpeg_bytes = buf.getvalue()

    orig_ocr_mode = config.ocr_mode
    try:
        config.ocr_mode = "builtin"
        items = asyncio.run(ocr_service.scan_items(jpeg_bytes, 800, 300))
        st_ocr = asyncio.run(ocr_service.status())
        assert st_ocr["online"] is True and st_ocr["builtin_ready"] is True, st_ocr
        assert "PP-OCRv6" in st_ocr["engine"], st_ocr
        joined = " ".join(t for _, _, t in items).lower()
        assert "vscode" in joined or "recommend" in joined or "mai-ui" in joined, f"PP-OCRv6 missed text: {items}"
        # Second scan on identical image must hit incremental box-crop cache (cache_hit_ratio >= 0.8)
        items2 = asyncio.run(ocr_service.scan_items(jpeg_bytes, 800, 300))
        st_ocr2 = asyncio.run(ocr_service.status())
        assert len(items2) == len(items) and st_ocr2["last_cache_hit_ratio"] >= 0.8, st_ocr2
    finally:
        config.ocr_mode = orig_ocr_mode

    # 1b. Linux AT-SPI control tree scanner respects time budget and matches UI labels
    from app.atspi_ctl import _match_score, atspi_ctl
    assert _match_score("首页", "首 页") >= 0.9
    assert _match_score("关闭", "关闭窗口") >= 0.8
    atspi_st = atspi_ctl.status()
    assert "available" in atspi_st
    ctrls = atspi_ctl.scan_active_window(1920, 1080, budget_ms=65.0)
    assert isinstance(ctrls, list) and atspi_ctl._last_ms < 400.0, atspi_ctl.status()

    # 2. Non-KllmQ URLs (Ollama / DashScope / Remote) NEVER falsely probe :8730
    orig_llm_url = config.local_llm_base_url
    try:
        config.local_llm_base_url = "http://127.0.0.1:11434/v1"
        assert _is_kllmq_local_endpoint(config.local_llm_base_url) is False
        busy, active, mx = asyncio.run(_is_local_llm_saturated())
        assert busy is False and mx >= 1
    finally:
        config.local_llm_base_url = orig_llm_url

    # 3. Universal 3-mode ASR: explicit external URL | reuse Primary Gateway (blank URL + model) | built-in CPU SenseVoice
    orig_asr_url, orig_asr_model, orig_asr_key = config.asr_base_url, config.asr_model, config.asr_api_key
    orig_prim_url, orig_prim_key = config.local_llm_base_url, config.local_llm_api_key
    try:
        config.local_llm_base_url = "https://gateway.example.com/v1"
        config.local_llm_api_key = "sk-primary-test"
        # 3a) Explicit external ASR API
        config.asr_base_url = "https://api.siliconflow.cn/v1"
        config.asr_model = "FunAudioLLM/SenseVoiceSmall"
        config.asr_api_key = ""
        st_ext = asr_service.status()
        assert st_ext["external_configured"] is True and st_ext["mode"] == "external", st_ext
        # 3b) Blank URL + filled model -> automatically reuses Primary Brain URL & API Key!
        config.asr_base_url = ""
        config.asr_model = "Qwen3-ASR-1.7B"
        eff_u, eff_k, eff_m, reused = config.resolved_asr_endpoint()
        assert reused is True and eff_u == "https://gateway.example.com/v1" and eff_k == "sk-primary-test" and eff_m == "Qwen3-ASR-1.7B"
        st_reuse = asr_service.status()
        assert st_reuse["mode"] == "primary_gateway" and "复用主大脑网关" in st_reuse["engine"], st_reuse
        # 3c) Both blank -> built-in pure CPU SenseVoice-Small
        config.asr_base_url = ""
        config.asr_model = ""
        st_def = asr_service.status()
        assert st_def["external_configured"] is False and st_def["mode"] == "builtin_cpu" and st_def["builtin_sensevoice_ready"] is True, st_def
    finally:
        config.asr_base_url, config.asr_model, config.asr_api_key = orig_asr_url, orig_asr_model, orig_asr_key
        config.local_llm_base_url, config.local_llm_api_key = orig_prim_url, orig_prim_key

    # 4. Universal 3-mode GUI Grounder: explicit URL | reuse Primary Gateway | Main Brain direct vision
    orig_gui_url, orig_gui_model, orig_gui_key = config.gui_base_url, config.gui_model, config.gui_api_key
    orig_prim_url2, orig_prim_key2 = config.local_llm_base_url, config.local_llm_api_key
    try:
        config.local_llm_base_url = "https://gateway.example.com/v1"
        config.local_llm_api_key = "sk-primary-test"
        config.gui_base_url = "http://127.0.0.1:8000/v1"
        config.gui_model = "MAI-UI-8B"
        st_g1 = gui_grounder.status()
        assert st_g1["mode"] == "external" and st_g1["available"] is True, st_g1
        # Blank URL + model -> automatically reuses Primary Brain URL & Key!
        config.gui_base_url = ""
        config.gui_model = "MAI-UI-8B"
        config.gui_api_key = ""
        gu, gk, gm, greused = config.resolved_gui_endpoint()
        assert greused is True and gu == "https://gateway.example.com/v1" and gk == "sk-primary-test" and gm == "MAI-UI-8B"
        st_gr = gui_grounder.status()
        assert st_gr["mode"] == "primary_gateway" and st_gr["available"] is True and "复用主大脑网关" in st_gr["engine"], st_gr
        # Both blank -> Main Brain direct vision fallback
        config.gui_base_url = ""
        config.gui_model = ""
        st_g2 = gui_grounder.status()
        assert st_g2["mode"] == "main_brain_fallback" and st_g2["available"] is False, st_g2
    finally:
        config.gui_base_url, config.gui_model, config.gui_api_key = orig_gui_url, orig_gui_model, orig_gui_key
        config.local_llm_base_url, config.local_llm_api_key = orig_prim_url2, orig_prim_key2


def test_v25_pipeline_speed_and_accuracy():
    from app import llm_router
    from app.gui_grounder import _should_use_window_roi
    from app.llm_router import (
        _choose_thinking_budget,
        _instruction_needs_initial_vision,
        _rank_ocr_match,
    )

    # 1. Smart Vision-Skip: pure status / direct launch skips Step-1 vision; visual cues keep vision
    assert _instruction_needs_initial_vision("帮我看看当前电脑内存和运行状态") is False
    assert _instruction_needs_initial_vision("打开微信") is False
    assert _instruction_needs_initial_vision("打开 VSCode 里面的 recommend 文件夹") is False
    assert _instruction_needs_initial_vision("帮我点击屏幕右上角的设置按钮") is True
    assert _instruction_needs_initial_vision("看看屏幕上显示了什么") is True
    assert _instruction_needs_initial_vision("打开微信然后发给张三你好") is True

    # 2. Adaptive Thinking Budget: 0 for pure-text wrap-up/status, 64 for fast Step-1, 128 for retries/complex
    assert _choose_thinking_budget("帮我看看当前电脑内存和运行状态", 1, False, False, "") == 0
    assert _choose_thinking_budget("帮我看看当前电脑内存和运行状态", 2, False, False, "system_brief") == 0
    assert _choose_thinking_budget("打开微信", 1, False, False, "") == 64
    assert _choose_thinking_budget("点击确定", 1, True, False, "") == 64
    assert _choose_thinking_budget("点击确定", 2, True, True, "desktop_ocr_click") == 128

    # 3. Scored + Adjacent-Box-Merged OCR ranking: exact button beats long body sentence!
    items = [
        (300, 200, "请在系统设置中开启语音控制选项"),
        (820, 90, "设置"),
        (120, 420, "文件"),
        (195, 422, "传输助手"),
    ]
    hit_btn = _rank_ocr_match("设置", items)
    assert hit_btn is not None and abs(hit_btn[0] - 0.82) < 0.01 and hit_btn[2] == "设置", hit_btn

    hit_merged = _rank_ocr_match("文件传输助手", items)
    assert hit_merged is not None and 0.14 <= hit_merged[0] <= 0.17, hit_merged

    # 4. Active-window ROI gating for MAI-UI-8B
    assert _should_use_window_roi("VSCode 扩展图标", (0.15, 0.10, 0.75, 0.85)) is True
    assert _should_use_window_roi("右上角电源图标", (0.15, 0.10, 0.75, 0.85)) is False
    assert _should_use_window_roi("扩展图标", (0.0, 0.0, 0.99, 0.98)) is False

    # 5. Single-step `after_reply` skips redundant Step-2 VLM call when action succeeds,
    #    and falls through to Step-2 if action fails!
    async def _test_after_reply():
        orch = AgentOrchestrator()
        call_count = 0
        orig_local = llm_router._call_local_llm
        orig_exec = orch._execute_action

        async def fake_local_ok(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return (
                '{"intent":"打开微信","thought":"正在打开微信","action":"open_app","app":"wechat","after_reply":"已帮你打开微信。"}',
                "mock-local",
            )

        async def fake_exec_ok(task_id, plan, emit):
            return {"ok": True, "started": True, "pid": 12345}

        llm_router._call_local_llm = fake_local_ok
        orch._execute_action = fake_exec_ok
        try:
            rec = await orch.run_instruction("打开微信", "local", lambda e: asyncio.sleep(0), include_screen=False)
        finally:
            llm_router._call_local_llm = orig_local
            orch._execute_action = orig_exec
        assert call_count == 1, f"Expected 1 LLM round with after_reply, got {call_count}"
        assert rec["reply"] == "已帮你打开微信。", rec

        # When action fails (found=False), must NOT short-circuit and MUST enter Step-2 reflection
        call_count2 = 0

        async def fake_local_retry(*args, **kwargs):
            nonlocal call_count2
            call_count2 += 1
            if call_count2 == 1:
                return (
                    '{"intent":"点设置","thought":"点击设置","action":"desktop_ocr_click","text":"设置","after_reply":"已点击设置"}',
                    "mock-local",
                )
            return ('{"intent":"汇报","thought":"汇报","action":"done","reply":"未找到设置按钮"}', "mock-local")

        async def fake_exec_fail(task_id, plan, emit):
            return {"found": False, "message": "未找到"}

        llm_router._call_local_llm = fake_local_retry
        orch._execute_action = fake_exec_fail
        try:
            rec2 = await orch.run_instruction("点击设置", "local", lambda e: asyncio.sleep(0), include_screen=False)
        finally:
            llm_router._call_local_llm = orig_local
            orch._execute_action = orig_exec
        assert call_count2 == 2, f"Expected 2 LLM rounds on failed action, got {call_count2}"
        assert "未找到" in rec2["reply"], rec2

    asyncio.run(_test_after_reply())

    # 6. Smart Turn two-stage early-exit settings
    tr = StreamingTurnTracker()
    assert tr.early_pause_ms == 384 and tr.min_pause_ms == 520 and tr.recheck_interval_ms == 160
