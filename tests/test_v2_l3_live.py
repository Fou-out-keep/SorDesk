"""
Recommend v2.1 — Level 3 Live End-to-End Integration Test Suite.

Exercises the running `recommend-hub` (:8770) end-to-end:
  1. GET /api/v2/status feature, Primary Gateway / external ASR, universal workspace index & TTS=off check.
  2. POST /api/tts/synthesize -> generates test Chinese 16kHz PCM16 speech fixture (dev-only test input).
  3. WebSocket /ws/voice_stream v2.1 default hands-free precision direct loop:
       - stream_start (mode=precision -> Smart Turn v3.2 + GPU Qwen3-ASR-1.7B + Qwen4-35B)
       - Stream synthesized Chinese speech + 1.4s silence in 100ms PCM16 chunks
       - Silero VAD v5 + Smart Turn v3.2 detects speech start & end (turn_end)
       - GPU Qwen3-ASR-1.7B transcribes with universal workspace hotwords + recent context
       - Qwen4-35B executes and returns task_done
       - Verify ZERO `tts_chunk` voice frames emitted (TTS cleanly removed!)
       - Instant barge-in: send {"op":"barge_in"} -> assert task_stopped < 150ms
       - stream_stop cleanly terminates session
  4. POST /api/voice (PTT) live test via GPU Qwen3-ASR-1.7B + context hotwords.
  5. POST /api/task/clarify route verification & ensure heavy optional models (minicpm_omni / mai_ui) stay stopped.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import time
import wave

# Ensure proxy never hijacks 127.0.0.1
for k in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
    os.environ.pop(k, None)

import httpx
import websockets

BASE = "http://127.0.0.1:8770"
WS_URL = "ws://127.0.0.1:8770/ws/voice_stream"


def _pcm16_to_wav(pcm16: bytes, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16)
    return buf.getvalue()


async def test_1_v2_status(client: httpx.AsyncClient) -> dict:
    # 0. Verify GET / returns clean JSON (no legacy browser HTML)
    r_root = await client.get(f"{BASE}/")
    assert r_root.status_code == 200 and r_root.headers.get("content-type", "").startswith("application/json"), r_root.text
    root_json = r_root.json()
    assert root_json.get("web_ui") is False and root_json.get("version") == "2.4.0", root_json

    r = await client.get(f"{BASE}/api/v2/status")
    assert r.status_code == 200, f"status={r.status_code} {r.text}"
    data = r.json()
    assert data["version"] == "2.4.0", data
    assert data["architecture"] == "external_api_plus_cpu_base", data
    assert data["features"]["tts_enabled"] is False, data["features"]
    assert data["features"]["omni_front_mode"] == "precision", data["features"]
    assert data["ocr"]["online"] is True and data["ocr"]["builtin_ready"] is True, data["ocr"]
    assert "PP-OCRv6" in data["ocr"]["engine"], data["ocr"]
    assert "atspi" in data and "available" in data["atspi"], data
    assert data["asr"]["mode"] in ("external", "primary_gateway") and data["asr"]["external_configured"] is True, data["asr"]
    assert data["gui_grounder"]["mode"] in ("external", "primary_gateway", "main_brain_fallback"), data["gui_grounder"]
    assert data["workspace"]["total_indexed_folders"] >= 5, data["workspace"]
    assert data["turn_detector"]["smart_turn_ready"] is True
    assert data["turn_detector"]["silero_vad_ready"] is True
    print(
        f"[PASS] L3-1 / (JSON web_ui=False) & /api/v2/status -> v{data['version']}, "
        f"ASR={data['asr']['engine']}, OCR={data['ocr']['engine']}, GUI={data['gui_grounder']['mode']}"
    )
    return data


async def test_2_load_fixture() -> bytes:
    from pathlib import Path
    wav_path = Path(__file__).resolve().parent / "fixtures" / "cmd_status_zh.wav"
    with wave.open(str(wav_path), "rb") as wf:
        pcm16 = wf.readframes(wf.getnframes())
    assert len(pcm16) > 8000 and len(pcm16) % 2 == 0
    dur = len(pcm16) / (16000 * 2)
    print(f"[PASS] L3-2 Static Chinese speech fixture loaded ({dur:.2f}s @16kHz PCM16, 0 TTS dependency)")
    return pcm16


async def test_3_ws_precision_direct_and_barge_in(pcm_speech: bytes):
    print("[RUN ] L3-3 WebSocket /ws/voice_stream (v2.1 default mode=precision: Smart Turn v3.2 + GPU Qwen3-ASR-1.7B + Qwen4-35B, ZERO TTS)...")
    events: list[dict] = []
    tts_chunks_received = 0
    saw_turn_end = False
    saw_transcript = ""
    transcript_engine = ""
    saw_reply = False

    async with websockets.connect(WS_URL, max_size=16 * 1024 * 1024) as ws:
        ready_evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
        events.append({"type": ready_evt.get("type")})
        assert ready_evt.get("type") == "voice_stream_ready", f"unexpected ready evt: {ready_evt}"

        await ws.send(json.dumps({"op": "stream_start", "mode": "precision", "brain_mode": "local"}))
        started = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
        events.append(started)
        assert started.get("type") == "stream_started" and started.get("mode") == "precision", started

        # Feed speech + 1.5s trailing silence in 100ms frames
        silence = b"\x00" * (16000 * 2 * 15 // 10)
        payload = pcm_speech + silence
        chunk_bytes = 3200

        async def sender():
            for off in range(0, len(payload), chunk_bytes):
                frame = payload[off : off + chunk_bytes]
                await ws.send(json.dumps({
                    "op": "pcm_frame",
                    "data": base64.b64encode(frame).decode("ascii"),
                }))
                await asyncio.sleep(0.015)

        send_task = asyncio.create_task(sender())
        t_turn_end = None
        t_transcript = None
        t_reply = None
        deadline = time.monotonic() + 60.0

        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if saw_reply:
                    break
                continue
            evt = json.loads(raw)
            etype = evt.get("type")
            events.append({"type": etype, **{k: v for k, v in evt.items() if k != "data"}})

            if etype == "turn_end":
                saw_turn_end = True
                t_turn_end = time.perf_counter()
                ti = evt.get("turn_info") or {}
                print(f"       -> turn_end prob={ti.get('probability')} complete={ti.get('complete')} infer_ms={ti.get('latency_ms')}")
            elif etype == "transcript":
                saw_transcript = str(evt.get("text") or "")
                transcript_engine = str(evt.get("engine") or "")
                t_transcript = time.perf_counter()
                print(f"       -> transcript ({transcript_engine}): {saw_transcript}")
            elif etype == "tts_chunk":
                tts_chunks_received += 1
            elif etype == "task_done":
                saw_reply = True
                t_reply = time.perf_counter()
                print(f"       -> task_done ({evt.get('brain')}): {str(evt.get('reply') or '')[:100]}")
                break

        await send_task

        # Verify instant barge-in latency (<150ms)
        t_bi0 = time.perf_counter()
        await ws.send(json.dumps({"op": "barge_in"}))
        barge_ms = None
        while time.perf_counter() - t_bi0 < 3.0:
            evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            if evt.get("type") == "task_stopped":
                barge_ms = (time.perf_counter() - t_bi0) * 1000.0
                break
        await ws.send(json.dumps({"op": "stream_stop"}))

    assert saw_turn_end, f"Smart Turn v3.2 never emitted turn_end! events={events}"
    assert saw_transcript, f"GPU Qwen3-ASR-1.7B returned empty transcript! events={events}"
    assert "1.7b" in transcript_engine.lower(), f"Expected GPU Qwen3-ASR-1.7B, got {transcript_engine}"
    assert saw_reply, f"Qwen4-35B never emitted task_done! events={events}"
    assert tts_chunks_received == 0, f"Expected ZERO tts_chunk when TTS is disabled, got {tts_chunks_received}"
    assert barge_ms is not None and barge_ms < 150.0, f"barge-in latency too high: {barge_ms}"

    asr_ms = int((t_transcript - t_turn_end) * 1000) if (t_transcript and t_turn_end) else -1
    e2e_ms = int((t_reply - t_turn_end) * 1000) if (t_reply and t_turn_end) else -1
    print(
        f"[PASS] L3-3 Precision Hands-Free PASS: turn_end -> GPU ASR={asr_ms}ms ({transcript_engine}), "
        f"E2E Qwen4={e2e_ms}ms, tts_chunks=0, barge_in={barge_ms:.1f}ms (<150ms)"
    )


async def test_4_ptt_voice_gpu_asr(client: httpx.AsyncClient, pcm_speech: bytes):
    wav_bytes = _pcm16_to_wav(pcm_speech, sr=16000)
    t0 = time.perf_counter()
    r = await client.post(
        f"{BASE}/api/voice",
        files={"audio": ("test.wav", wav_bytes, "audio/wav")},
        data={"brain_mode": "local", "auto_run": "false"},
    )
    ms = int((time.perf_counter() - t0) * 1000)
    assert r.status_code == 200, f"/api/voice failed: {r.status_code} {r.text}"
    tr = r.json()["transcript"]
    assert "qwen3-asr-1.7b" in str(tr.get("model") or "").lower(), tr
    assert tr.get("text"), tr
    print(f"[PASS] L3-4 POST /api/voice (PTT) -> {tr['engine']} in {ms}ms: {tr['text']!r}")


async def test_5_clarify_and_no_gpu_spawn(client: httpx.AsyncClient):
    r = await client.post(f"{BASE}/api/task/clarify", json={"clarify_id": "nonexistent", "answer": "测试"})
    assert r.status_code == 200 and r.json().get("resolved") is False
    # Verify legacy /api/v2/model/*/start auto-spawn route is completely removed (404)
    r_old = await client.post(f"{BASE}/api/v2/model/mai_ui/start")
    assert r_old.status_code == 404, f"Old auto-spawn endpoint should be removed, got {r_old.status_code}"
    print("[PASS] L3-5 /api/task/clarify verified & legacy /api/v2/model/*/start auto-spawn route removed (404)")


async def test_6_presets_and_connectivity_api(client: httpx.AsyncClient):
    rp = await client.get(f"{BASE}/api/providers/presets")
    assert rp.status_code == 200, rp.text
    presets = rp.json()
    presets_raw = json.dumps(presets, ensure_ascii=False).lower()
    for banned in (":8006", ":8007", ":8731", "kllmq"):
        assert banned not in presets_raw, f"Non-universal preset leaked: {banned}"
    assert len(presets.get("llm", [])) >= 4 and len(presets.get("asr", [])) >= 3, presets

    rt = await client.post(f"{BASE}/api/settings/test", json={"target": "all"})
    assert rt.status_code == 200, rt.text
    res = rt.json()
    assert res["ok"] is True, res
    assert res["llm"]["ok"] is True and res["ocr"]["ok"] is True and res["asr"]["ok"] is True, res
    print(f"[PASS] L3-6 /api/providers/presets & /api/settings/test(all) -> llm={res['llm']['detail']} | ocr={res['ocr']['detail']}")


async def main():
    async with httpx.AsyncClient(timeout=60.0) as client:
        await test_1_v2_status(client)
        pcm = await test_2_load_fixture()
        await test_3_ws_precision_direct_and_barge_in(pcm)
        await test_4_ptt_voice_gpu_asr(client, pcm)
        await test_5_clarify_and_no_gpu_spawn(client)
        await test_6_presets_and_connectivity_api(client)
    print("\nALL L3 v2.4 LIVE INTEGRATION TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
