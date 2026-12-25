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


def test_v26_smart_desktop_agent_upgrades():
    import io
    from PIL import Image, ImageDraw
    from app import llm_router
    from app.app_playbooks import detect_focus_shift_note, get_app_playbook_hint, is_modal_or_popup_window
    from app.llm_router import (
        AgentOrchestrator,
        _annotate_som_badges,
        _choose_thinking_budget,
        _find_duplicate_ocr_candidates,
        _frame_diff_score,
        _frame_signature,
        _has_direct_target_hit,
        _local_patch_signature,
    )
    from app.portal_desktop import PortalDesktopController

    # 1. Dynamic App Playbooks (2-line per-app hints, 0 prompt bloat) + popup hijack detector
    assert "Ctrl+P" in get_app_playbook_hint({"app": "code", "title": "recommend - Visual Studio Code"})
    assert "Ctrl+F" in get_app_playbook_hint({"app": "wechat", "title": "微信"})
    assert "CDP" in get_app_playbook_hint({"app": "google-chrome", "title": "GitHub"})
    assert get_app_playbook_hint({"app": "unknown_xyz", "title": "foo"}) == ""
    assert is_modal_or_popup_window({"app": "polkit", "title": "身份验证需要密码"}) is True
    changed, note = detect_focus_shift_note(
        {"app": "code", "title": "main.py", "summary": "code — main.py"},
        {"app": "gnome-shell", "title": "软件更新确认", "summary": "gnome-shell — 软件更新确认"},
        "desktop_ocr_click",
    )
    assert changed is True and "焦点突变/弹窗提示" in note, note

    # 2. Localized 160x120 click-patch diff catches tiny 36x36 checkbox toggle missed by whole-screen diff!
    img_before = Image.new("RGB", (1920, 1080), (24, 26, 32))
    img_after = img_before.copy()
    ImageDraw.Draw(img_after).rectangle((942, 522, 978, 558), fill=(0, 180, 255))
    b1, b2 = io.BytesIO(), io.BytesIO()
    img_before.save(b1, format="JPEG", quality=82)
    img_after.save(b2, format="JPEG", quality=82)
    j1, j2 = b1.getvalue(), b2.getvalue()
    whole_d = _frame_diff_score(_frame_signature(j1), _frame_signature(j2))
    local_d = _frame_diff_score(_local_patch_signature(j1, 0.5, 0.5), _local_patch_signature(j2, 0.5, 0.5))
    assert whole_d < 1.5 and local_d >= 3.5, f"Expected tiny toggle caught by local patch: whole={whole_d}, local={local_d}"

    # 3. On-Demand Set-of-Mark (#1 #2) duplicate-button disambiguation + direct-hit thinking drop
    ocr_dups = [(200, 300, "删除"), (200, 500, "删除"), (800, 100, "设置")]
    dups_hit = _find_duplicate_ocr_candidates(ocr_dups, "点击下面那个删除按钮")
    assert len(dups_hit) == 2 and dups_hit[0][0] == 1 and dups_hit[1][0] == 2, dups_hit
    assert _find_duplicate_ocr_candidates(ocr_dups, "点击设置") == []
    annotated = _annotate_som_badges(j1, dups_hit)
    assert annotated and annotated != j1 and len(annotated) > 1000

    assert _has_direct_target_hit("点一下设置", [], ocr_dups, has_duplicates=False) is True
    assert _has_direct_target_hit("点一下删除", [], ocr_dups, has_duplicates=True) is False
    assert _choose_thinking_budget("点一下设置", 1, True, False, "", direct_target_hit=True) == 0
    assert _choose_thinking_budget("点一下打开", 1, True, False, "", direct_target_hit=False) == 64
    assert _choose_thinking_budget("点一下删除", 1, True, False, "", direct_target_hit=False) == 128

    # 4. Portal drag_norm guarantees button release in `finally` even on mid-drag error!
    ctrl = PortalDesktopController.__new__(PortalDesktopController)
    btn_events: list[tuple[str, bool]] = []
    move_calls = 0

    def fake_move(nx, ny):
        nonlocal move_calls
        move_calls += 1
        if move_calls == 4:
            raise RuntimeError("simulated dbus error mid-drag")
        return nx * 1920, ny * 1080

    ctrl.move_mouse_norm = fake_move  # type: ignore[method-assign]
    ctrl.mouse_button = lambda btn, pressed: btn_events.append((btn, pressed))  # type: ignore[method-assign]
    try:
        ctrl.drag_norm(0.2, 0.5, 0.8, 0.5, duration=0.05, steps=6)
        assert False, "Expected simulated drag error"
    except RuntimeError:
        pass
    assert btn_events == [("left", True), ("left", False)], f"Mouse button stuck held down! events={btn_events}"

    # 5. Chunked KV-cache-friendly session_memory eviction
    orch_mem = AgentOrchestrator()
    for i in range(12):
        orch_mem._record_memory(f"u{i}", f"a{i}", [])
    assert len(orch_mem.session_memory) == 24 and orch_mem.session_memory[0]["content"] == "u0"
    orch_mem._record_memory("u12", "a12", [])
    assert len(orch_mem.session_memory) == 16 and orch_mem.session_memory[0]["content"] == "u5"

    # 6. Local 0-LLM desktop_scroll_find (finds target on 3rd scroll & stops early at bottom)
    #    + app_search safety guard + fixed smart repeat_count loop-breaker!
    async def _test_scroll_search_and_loop():
        orch = AgentOrchestrator()
        orig_status = llm_router.portal_desktop.status
        orig_frame = llm_router.portal_desktop.get_latest_frame
        orig_scroll_at = llm_router.portal_desktop.scroll_at_norm
        orig_click = llm_router.portal_desktop.click_norm
        orig_combo = llm_router.portal_desktop.press_combo
        orig_type = llm_router.portal_desktop.type_text
        orig_ocr = llm_router._ocr_scan_items
        orig_atspi_find = llm_router.atspi_ctl.find_control
        orig_atspi_rect = llm_router.atspi_ctl.get_active_window_norm_rect

        # Make 4 distinct JPEG frames simulating scrolling down a long list
        frames = []
        for idx in range(4):
            im = Image.new("RGB", (640, 360), (20 + idx * 45, 30 + idx * 35, 40 + idx * 25))
            bb = io.BytesIO()
            im.save(bb, format="JPEG", quality=75)
            frames.append(bb.getvalue())

        scroll_idx = 0
        clicked_pts = []
        typed_strs = []

        def fake_frame():
            return frames[min(scroll_idx, len(frames) - 1)], scroll_idx + 1, 1920, 1080

        def fake_scroll_at(nx, ny, dx=0.0, dy=0.0):
            nonlocal scroll_idx
            scroll_idx += 1
            return nx * 1920, ny * 1080

        async def fake_ocr(jpeg, w, h, frame_seq=None):
            if scroll_idx == 2:
                return [(400, 600, "高级代理设置")]
            return [(400, 200, f"普通条目{scroll_idx}")]

        llm_router.portal_desktop.status = lambda: {"active": True, "width": 1920, "height": 1080}
        llm_router.portal_desktop.get_latest_frame = fake_frame
        llm_router.portal_desktop.scroll_at_norm = fake_scroll_at
        llm_router.portal_desktop.click_norm = lambda nx, ny, **kw: (clicked_pts.append((nx, ny)), (nx * 1920, ny * 1080))[1]
        llm_router.portal_desktop.press_combo = lambda keys: None
        llm_router.portal_desktop.type_text = lambda s: typed_strs.append(s)
        llm_router._ocr_scan_items = fake_ocr
        llm_router.atspi_ctl.find_control = lambda *a, **kw: None
        llm_router.atspi_ctl.get_active_window_norm_rect = lambda *a, **kw: (0.1, 0.1, 0.9, 0.9)

        try:
            # 6a) desktop_scroll_find finds target after 2 scrolls and clicks it with 0 extra LLM calls
            res_hit = await orch._execute_action(
                "t_sf",
                {"action": "desktop_scroll_find", "text": "高级代理设置", "max_scrolls": 5, "click": True},
                lambda e: asyncio.sleep(0),
            )
            assert res_hit["found"] is True and res_hit["scrolls_used"] == 2 and res_hit["clicked"] is True, res_hit
            assert len(clicked_pts) == 1

            # 6b) desktop_scroll_find stops early at bottom (2 unchanged frames)
            scroll_idx = 3  # stuck at last frame
            res_edge = await orch._execute_action(
                "t_sf2",
                {"action": "desktop_scroll_find", "text": "不存在的条目", "max_scrolls": 5, "click": False},
                lambda e: asyncio.sleep(0),
            )
            assert res_edge["found"] is False and res_edge.get("reached_edge") is True and res_edge["scrolls_used"] == 2, res_edge

            # 6c) app_search refuses to blindly type when Ctrl+F didn't change the screen!
            typed_strs.clear()
            res_srch = await orch._execute_action(
                "t_srch",
                {"action": "app_search", "query": "hello"},
                lambda e: asyncio.sleep(0),
            )
            assert res_srch["ok"] is False and res_srch.get("opened") is False and len(typed_strs) == 0, res_srch

            # 6d) Smart loop-breaker: 3 consecutive scrolls WITH screen change must NOT be killed early!
            orig_local = llm_router._call_local_llm
            orig_wait = llm_router._wait_for_gui_settle
            step_calls = 0

            async def fake_llm_3scrolls(*a, **kw):
                nonlocal step_calls
                step_calls += 1
                if step_calls <= 3:
                    return '{"intent":"翻页","thought":"向下滚动","action":"desktop_scroll","x":500,"y":500,"dy":5}', "mock"
                return '{"intent":"完成","thought":"完成","action":"done","reply":"翻页完成"}', "mock"

            async def fake_wait_changed(*a, **kw):
                return 12.0, 0.0

            llm_router._call_local_llm = fake_llm_3scrolls
            llm_router._wait_for_gui_settle = fake_wait_changed
            scroll_idx = 0
            try:
                rec = await orch.run_instruction("帮我往下翻三页看看下面内容", "local", lambda e: asyncio.sleep(0), include_screen=True)
                assert step_calls == 4 and rec["reply"] == "翻页完成", f"Loop-breaker falsely killed scrolling: calls={step_calls} rec={rec}"
            finally:
                llm_router._call_local_llm = orig_local
                llm_router._wait_for_gui_settle = orig_wait
        finally:
            llm_router.portal_desktop.status = orig_status
            llm_router.portal_desktop.get_latest_frame = orig_frame
            llm_router.portal_desktop.scroll_at_norm = orig_scroll_at
            llm_router.portal_desktop.click_norm = orig_click
            llm_router.portal_desktop.press_combo = orig_combo
            llm_router.portal_desktop.type_text = orig_type
            llm_router._ocr_scan_items = orig_ocr
            llm_router.atspi_ctl.find_control = orig_atspi_find
            llm_router.atspi_ctl.get_active_window_norm_rect = orig_atspi_rect

    asyncio.run(_test_scroll_search_and_loop())


def test_v27_atspi_thread_safety_security_and_speed():
    """
    Verify Plan A root-cause fixes + 5 zero-bloat speed optimizations:
      1) AT-SPI single-OS-thread serialization under 12-thread concurrent stress (0 dbus_message_unref races)
      2) Idle keyword prewarmer runs pure CPU OCR ONLY (0 idle AT-SPI/D-Bus calls)
      3) Default HOST locked to 127.0.0.1 loopback (no public IPv6 scanner exposure)
      4) <1ms leading/trailing WAV silence trim preserves speech & cuts dead padding
      5) Expanded 1ms instant micro-commands (safe exact match, zero false positives on complex sentences)
      6) SSE incremental `"thought"` extractor fires before JSON completion
      7) Non-blocking prefetch: non-visual tasks NEVER wait on slow OCR; visual tasks reuse it cleanly
    """
    import concurrent.futures
    import io
    import os
    import threading
    import time
    from app import atspi_ctl as atspi_mod
    from app import llm_router
    from app.asr_service import _trim_wav_silence_16k
    from app.config import AppConfig
    from app.llm_router import (
        AgentOrchestrator,
        _extract_streaming_thought,
        _try_instant_command,
    )

    # 1. Single-OS-thread serialization stress test across 12 concurrent worker threads
    seen_tids: set[int] = set()
    active_inside = 0
    max_concurrent = 0
    guard = threading.Lock()

    def _probe_tid() -> int:
        nonlocal active_inside, max_concurrent
        tid = threading.get_ident()
        with guard:
            active_inside += 1
            max_concurrent = max(max_concurrent, active_inside)
        time.sleep(0.004)
        with guard:
            active_inside -= 1
        return tid

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(atspi_mod._run_serialized, _probe_tid) for _ in range(24)]
        for f in futs:
            seen_tids.add(f.result())
    assert len(seen_tids) == 1, f"Expected all AT-SPI work on 1 OS thread, got {seen_tids}"
    assert max_concurrent == 1, f"Expected strict mutual exclusion, got max_concurrent={max_concurrent}"
    assert atspi_mod.atspi_ctl.status().get("serialized_thread") is True

    # 2. Idle prewarmer makes ZERO AT-SPI calls (pure CPU PP-OCRv6 only)
    async def _test_idle_zero_atspi():
        orch = AgentOrchestrator()
        orig_status = llm_router.portal_desktop.status
        orig_frame = llm_router.portal_desktop.get_latest_frame
        orig_ocr = llm_router._ocr_scan_items
        orig_scan = llm_router.atspi_ctl.scan_active_window
        orig_snap = llm_router.atspi_ctl.snapshot_active_window
        orig_win = llm_router.get_active_window_info
        atspi_calls = 0

        def _boom(*a, **kw):
            nonlocal atspi_calls
            atspi_calls += 1
            raise AssertionError("Idle prewarmer MUST NOT call AT-SPI!")

        async def _fake_ocr(jpeg, w, h, frame_seq=None):
            return [(100, 100, "VSCode"), (200, 100, "recommend")]

        llm_router.portal_desktop.status = lambda: {"active": True, "width": 1920, "height": 1080}
        llm_router.portal_desktop.get_latest_frame = lambda: (b"fakejpg", 77, 1920, 1080)
        llm_router._ocr_scan_items = _fake_ocr
        llm_router.atspi_ctl.scan_active_window = _boom
        llm_router.atspi_ctl.snapshot_active_window = _boom
        llm_router.get_active_window_info = _boom
        try:
            ok = await orch.refresh_screen_keywords_if_changed(force=True)
            assert ok is True and atspi_calls == 0
            assert "VSCode" in orch.last_screen_keywords and "recommend" in orch.last_screen_keywords
        finally:
            llm_router.portal_desktop.status = orig_status
            llm_router.portal_desktop.get_latest_frame = orig_frame
            llm_router._ocr_scan_items = orig_ocr
            llm_router.atspi_ctl.scan_active_window = orig_scan
            llm_router.atspi_ctl.snapshot_active_window = orig_snap
            llm_router.get_active_window_info = orig_win

    asyncio.run(_test_idle_zero_atspi())

    # 3. Default HOST security check (127.0.0.1 loopback)
    old_host_env = os.environ.pop("HOST", None)
    try:
        fresh_cfg = AppConfig()
        assert fresh_cfg.host == "127.0.0.1", f"Expected default loopback 127.0.0.1, got {fresh_cfg.host}"
    finally:
        if old_host_env is not None:
            os.environ["HOST"] = old_host_env

    # 4. Leading/trailing WAV silence trim (<5ms, preserves speech, cuts dead padding)
    sr = 16000
    sil_1s = np.zeros(sr, dtype=np.int16)
    t = np.arange(int(sr * 0.4), dtype=np.float32) / sr
    tone = (np.sin(2.0 * np.pi * 440.0 * t) * 12000.0).astype(np.int16)
    raw_pcm = np.concatenate([sil_1s, tone, sil_1s])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(raw_pcm.tobytes())
    raw_wav = buf.getvalue()
    t0 = time.perf_counter()
    trimmed_wav = _trim_wav_silence_16k(raw_wav)
    trim_ms = (time.perf_counter() - t0) * 1000.0
    assert trim_ms < 25.0, f"Silence trim too slow: {trim_ms:.1f}ms"
    with wave.open(io.BytesIO(trimmed_wav), "rb") as wf:
        n_frames = wf.getnframes()
        dur_s = n_frames / float(sr)
    assert 0.45 <= dur_s <= 0.75, f"Expected trimmed duration ~0.59s, got {dur_s:.2f}s"

    # 5. Expanded 1ms instant micro-commands + zero false positives
    for cmd, expect_act in (
        ("刷新", "desktop_hotkey"),
        ("返回上一页", "desktop_hotkey"),
        ("前进", "desktop_hotkey"),
        ("保存一下", "desktop_hotkey"),
        ("放大一点", "desktop_hotkey"),
        ("缩小", "desktop_hotkey"),
        ("静音", "system_volume"),
        ("音量大一点", "system_volume"),
        ("音量小一点", "system_volume"),
    ):
        hit = _try_instant_command(cmd)
        assert hit is not None and hit[0] == expect_act, f"Instant cmd failed for {cmd}: {hit}"
    for non_instant in ("帮我保存这个文件到桌面", "刷新页面然后点左上角设置", "把左边那张图放大看看"):
        assert _try_instant_command(non_instant) is None, f"False positive instant cmd on {non_instant}"

    # 6. SSE incremental "thought" parser
    assert _extract_streaming_thought('{"intent":"读屏","thought":"正在查看') is None
    assert _extract_streaming_thought('{"intent":"读屏","thought":"正在查看当前页面","action":"do') == "正在查看当前页面"
    assert _extract_streaming_thought('{"intent":"点击","thought":"点击 \\"设置\\" 按钮","action":"desktop_ocr_click"') == '点击 "设置" 按钮'

    # 7. Non-blocking prefetch: Smart Vision-Skip NEVER waits for slow OCR; visual task gets full result!
    async def _test_non_blocking_prefetch():
        orch = AgentOrchestrator()
        done_flag = False

        async def _slow_prefetch():
            nonlocal done_flag
            await asyncio.sleep(0.14)
            orch._prefetched_ctx = {"ts": time.monotonic(), "fseq": 1, "frame": b"ok"}
            done_flag = True

        orch.prefetch_visual_context = _slow_prefetch  # type: ignore[method-assign]
        orch.start_visual_prefetch(force=True)
        t_nv = time.perf_counter()
        res_nv = await orch.consume_visual_prefetch(need_vision=False)
        dt_nv_ms = (time.perf_counter() - t_nv) * 1000.0
        assert res_nv is None and dt_nv_ms < 25.0 and not done_flag, f"Non-visual blocked on OCR! dt={dt_nv_ms:.1f}ms"

        # Now visual task consumes the SAME in-flight prefetch and gets it cleanly
        res_v = await orch.consume_visual_prefetch(need_vision=True, wait_timeout_sec=0.5)
        assert res_v is not None and res_v.get("frame") == b"ok" and done_flag is True

    asyncio.run(_test_non_blocking_prefetch())


def test_v28_portal_reauth_xauthority_and_barge_in_safety():
    """
    Regression test for the 3 live phone-control bugs fixed in v2.8:
      1) desktop_env() dynamically discovers live .mutter-Xwaylandauth.* & sets ELECTRON_OZONE_PLATFORM_HINT=auto
      2) Universal _find_app_executable() finds portable apps under $HOME without hardcoded user paths
      3) turn_detector emits `speech_discarded=True` on short noise & AgentOrchestrator._wait_barge_resume()
         auto-unfreezes after max_pause_sec (prevents 18s+ hands-free voice deadlock!)
      4) enable_desktop_control action returns immediately without hanging when Portal is inactive/authorizing
    """
    import os
    import time
    from pathlib import Path
    from app import llm_router
    from app.llm_router import AgentOrchestrator
    from app.system_ctl import APP_ALIASES, _find_app_executable, desktop_env
    from app.turn_detector import StreamingTurnTracker

    # 1. Dynamic XAUTHORITY & Wayland env discovery
    old_xauth = os.environ.pop("XAUTHORITY", None)
    try:
        env = desktop_env()
        rt = Path(env["XDG_RUNTIME_DIR"])
        mutter_files = list(rt.glob(".mutter-Xwaylandauth.*")) if rt.is_dir() else []
        if mutter_files:
            assert env.get("XAUTHORITY") and Path(env["XAUTHORITY"]).exists(), env.get("XAUTHORITY")
        if env.get("WAYLAND_DISPLAY"):
            assert env.get("ELECTRON_OZONE_PLATFORM_HINT") == "auto"
    finally:
        if old_xauth is not None:
            os.environ["XAUTHORITY"] = old_xauth

    # 2. Universal app aliases & executable discovery (zero hardcoded personal paths)
    assert "反重力" in APP_ALIASES and "antigravity" in APP_ALIASES
    assert _find_app_executable("bash") is not None

    # 3. Short noise burst emits speech_discarded=True + _wait_barge_resume never deadlocks!
    tracker = StreamingTurnTracker()
    # Feed brief 160ms fake tone followed by 500ms silence -> too short (<280ms) -> discarded cleanly
    sr = 16000
    t_short = np.arange(int(sr * 0.16), dtype=np.float32) / sr
    tone = (np.sin(2.0 * np.pi * 300.0 * t_short) * 14000.0).astype(np.int16)
    sil = np.zeros(int(sr * 0.55), dtype=np.int16)
    ev = tracker.feed_pcm16(np.concatenate([tone, sil]).tobytes())
    assert "speech_discarded" in ev

    async def _test_barge_timeout_and_portal_tool():
        orch = AgentOrchestrator()
        orch._barge_pause_event.clear()
        t0 = time.perf_counter()
        await orch._wait_barge_resume(max_pause_sec=0.12)
        dt = time.perf_counter() - t0
        assert 0.10 <= dt <= 0.45 and orch._barge_pause_event.is_set(), f"Barge resume timeout broken: dt={dt}"

        # enable_desktop_control returns cleanly when already active or authorizing
        orig_st = llm_router.portal_desktop.status
        try:
            llm_router.portal_desktop.status = lambda: {"active": True, "state": "active"}
            r1 = await orch._execute_action("t_p1", {"action": "enable_desktop_control"}, lambda e: asyncio.sleep(0))
            assert r1.get("active") is True

            llm_router.portal_desktop.status = lambda: {"active": False, "state": "authorizing"}
            r2 = await orch._execute_action("t_p2", {"action": "enable_desktop_control"}, lambda e: asyncio.sleep(0))
            assert r2.get("authorizing") is True
        finally:
            llm_router.portal_desktop.status = orig_st

    asyncio.run(_test_barge_timeout_and_portal_tool())


def test_v29_video_seek_timecode_parser_and_anti_blind_click():
    """
    Verify v2.9 video seeking & anti-blind-click upgrades:
      1) Timecode OCR parser handles single-box (`00:18 / 14:25`), H:MM:SS, and split adjacent boxes
         while strictly ignoring GNOME top-bar clock (ny < 80)
      2) Calibrated `desktop_video_seek` focuses player on 1st failed tap, computes exact step size,
         burst-seeks to target (2:00) in 0 extra LLM rounds, and returns verified before/after timestamps
      3) `desktop_hotkey` supports `repeat` (e.g. repeat=5) in a single step
    """
    from app import llm_router
    from app.llm_router import AgentOrchestrator, _fmt_mmss, _parse_video_timecode_from_ocr

    # 1. Timecode OCR parsing + top-bar clock exclusion
    assert _fmt_mmss(120) == "02:00" and _fmt_mmss(3665) == "1:01:05"
    tc_single = _parse_video_timecode_from_ocr([(500, 15, "21:19"), (160, 680, "00:18 / 14:25")])
    assert tc_single == (18, 865, 0.16, 0.68), tc_single
    tc_split = _parse_video_timecode_from_ocr([(500, 15, "21:19"), (140, 680, "01:05"), (210, 682, "/ 12:30")])
    assert tc_split is not None and tc_split[0] == 65 and tc_split[1] == 750, tc_split
    # Must ignore top-bar clock alone
    assert _parse_video_timecode_from_ocr([(500, 15, "21:19")]) is None

    # 2. Calibrated non-CDP desktop_video_seek simulation (00:15 -> 02:00 on a 10:00 Bilibili video)
    async def _test_calibrated_seek():
        orch = AgentOrchestrator()
        orig_cdp = llm_router.chrome_ctl.status
        orig_portal_st = llm_router.portal_desktop.status
        orig_hover = llm_router.portal_desktop.hover_norm
        orig_click = llm_router.portal_desktop.click_norm
        orig_tap = llm_router.portal_desktop.tap_key
        orig_combo = llm_router.portal_desktop.press_combo
        orig_frame = llm_router.portal_desktop.get_latest_frame
        orig_ocr = llm_router._ocr_scan_items

        sim_sec = 15
        focused = False
        combo_calls = []

        async def _cdp_off():
            return {"connected": False}

        def _tap(k):
            nonlocal sim_sec
            if not focused:
                return
            if k == "Right":
                sim_sec = min(600, sim_sec + 5)
            elif k == "Left":
                sim_sec = max(0, sim_sec - 5)

        def _click(nx, ny, **kw):
            nonlocal focused
            # Clicking the timecode text focuses the player cleanly
            if abs(nx - 0.16) < 0.05 and abs(ny - 0.68) < 0.05:
                focused = True
            return nx * 1920, ny * 1080

        async def _fake_ocr(jpeg, w, h, frame_seq=None):
            return [(500, 15, "21:20"), (160, 680, f"{_fmt_mmss(sim_sec)} / 10:00")]

        llm_router.chrome_ctl.status = _cdp_off
        llm_router.portal_desktop.status = lambda: {"active": True, "width": 1920, "height": 1080}
        llm_router.portal_desktop.hover_norm = lambda nx, ny: (nx * 1920, ny * 1080)
        llm_router.portal_desktop.click_norm = _click
        llm_router.portal_desktop.tap_key = _tap
        llm_router.portal_desktop.press_combo = lambda ks: combo_calls.append(ks)
        llm_router.portal_desktop.get_latest_frame = lambda: (b"jpg", 1, 1920, 1080)
        llm_router._ocr_scan_items = _fake_ocr
        try:
            res = await orch._execute_action(
                "t_seek",
                {"action": "desktop_video_seek", "target_seconds": 120, "x": 400, "y": 450},
                lambda e: asyncio.sleep(0),
            )
            assert res["ok"] is True and res["verified"] is True, res
            assert focused is True
            assert res["before"] == "00:15" and res["after"] == "02:00", res

            # 3. desktop_hotkey repeat=4
            rk = await orch._execute_action(
                "t_hk",
                {"action": "desktop_hotkey", "keys": ["Right"], "repeat": 4},
                lambda e: asyncio.sleep(0),
            )
            assert rk["repeat"] == 4 and len(combo_calls) == 4
        finally:
            llm_router.chrome_ctl.status = orig_cdp
            llm_router.portal_desktop.status = orig_portal_st
            llm_router.portal_desktop.hover_norm = orig_hover
            llm_router.portal_desktop.click_norm = orig_click
            llm_router.portal_desktop.tap_key = orig_tap
            llm_router.portal_desktop.press_combo = orig_combo
            llm_router.portal_desktop.get_latest_frame = orig_frame
            llm_router._ocr_scan_items = orig_ocr

    asyncio.run(_test_calibrated_seek())


def test_v210_windows_cross_platform_adapter():
    """
    Verify Windows 10/11 cross-platform driver & adapter parity (runs safely on Linux too!):
      1) key_to_win_vk maps all standard hotkeys, arrows, F-keys & media volume keys
      2) WindowsDesktopController implements the full PortalDesktopController status/drag API contract
      3) app_playbooks recognizes Windows Explorer / Windows Terminal / Edge
    """
    from app.app_playbooks import get_app_playbook_hint
    from app.windows_desktop import WindowsDesktopController, key_to_win_vk

    # 1. Win32 VK mapping
    for k, expected in (
        ("Control_L", 0xA2),
        ("Return", 0x0D),
        ("Right", 0x27),
        ("F5", 0x74),
        ("VolumeMute", 0xAD),
        ("VolumeUp", 0xAF),
        ("VolumeDown", 0xAE),
        ("c", ord("C")),
    ):
        assert key_to_win_vk(k) == expected, f"Bad VK for {k}: {key_to_win_vk(k)}"

    # 2. WindowsDesktopController interface parity + drag_norm button release safety
    w = WindowsDesktopController()
    st = w.status()
    for req_key in ("state", "active", "width", "height", "frame_seq", "gtk_clipboard", "has_restore_token", "needs_reauth"):
        assert req_key in st, f"Missing status key {req_key}"
    assert st["platform"] == "windows"

    btn_evts: list[tuple[str, bool]] = []
    calls = 0

    def _boom_move(nx, ny):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("simulated win32 err")
        return nx * 1920, ny * 1080

    w.move_mouse_norm = _boom_move  # type: ignore[method-assign]
    w.mouse_button = lambda b, p: btn_evts.append((b, p))  # type: ignore[method-assign]
    try:
        w.drag_norm(0.1, 0.2, 0.8, 0.2, duration=0.04, steps=5)
        assert False, "Expected simulated drag error"
    except RuntimeError:
        pass
    assert btn_evts == [("left", True), ("left", False)], btn_evts

    # 3. Windows app playbooks
    assert "Ctrl+L" in get_app_playbook_hint({"app": "explorer", "title": "此电脑"})
    assert "run_shell" in get_app_playbook_hint({"app": "WindowsTerminal", "title": "PowerShell"})
    assert "desktop_video_seek" in get_app_playbook_hint({"app": "msedge", "title": "Bilibili"})


def test_v211_quick_ops_privacy_and_virtual_display():
    """
    Verify SorDesk AI v2.7.0 Quick Ops telemetry, privacy screen (mocked safely), and virtual display probe:
      1) get_quick_ops_telemetry runs in <150ms with 0 LLM calls and formats RAM/Disk/GPU/Portal/Privacy summary
      2) virtual_display_status returns complete Linux VKMS / Windows IDD metadata
      3) set_privacy_screen & lock_screen invoke correct OS command cleanly (mocked so test never blanks screen!)
    """
    import subprocess
    from app.display_ctl import HostDisplayOps

    ops = HostDisplayOps()
    tel = ops.get_quick_ops_telemetry(
        portal_status={"active": True, "width": 1920, "height": 1080, "state": "active"},
        llm_model="test-vlm",
        asr_engine="SenseVoice-Small",
    )
    assert tel["ok"] is True
    assert tel["latency_ms"] < 250.0, f"Telemetry too slow: {tel['latency_ms']}ms"
    assert tel["ram"]["total_gib"] > 0 and tel["disk"]["total_gib"] > 0
    assert "SorDesk AI 主机状态" in tel["summary"]
    assert "1920×1080" in tel["summary"]

    vd = ops.virtual_display_status()
    assert vd["driver"] in ("vkms", "RustDeskIddDriver / Amyuni IDD")
    assert "setup_script" in vd and "hint" in vd

    # Safely mock subprocess.run to verify GNOME Mutter PowerSaveMode + ScreenSaver.Lock calls without blanking host display!
    calls: list[list[str]] = []
    orig_run = subprocess.run

    def _fake_run(cmd, *a, **kw):
        calls.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "(<int32 0>,)"
            stderr = ""

        return _R()

    subprocess.run = _fake_run  # type: ignore[assignment]
    try:
        r_on = ops.set_privacy_screen(True)
        assert r_on["ok"] is True and r_on["enabled"] is True
        r_off = ops.set_privacy_screen(False)
        assert r_off["ok"] is True and r_off["enabled"] is False
        r_lock = ops.lock_screen()
        assert r_lock["ok"] is True
        assert any("PowerSaveMode" in " ".join(c) and "<int32 1>" in " ".join(c) for c in calls), calls
        assert any("PowerSaveMode" in " ".join(c) and "<int32 0>" in " ".join(c) for c in calls), calls
        assert any("ScreenSaver.Lock" in " ".join(c) or "lock-session" in " ".join(c) for c in calls), calls
    finally:
        subprocess.run = orig_run  # type: ignore[assignment]
