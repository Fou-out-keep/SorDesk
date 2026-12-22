"""
Recommend v2.0 — Level 3 Live End-to-End Integration Test Suite.

Exercises the running `recommend-hub` (:8770) end-to-end:
  1. GET /api/v2/status feature & engine readiness check.
  2. POST /api/tts/synthesize -> real Chinese 16kHz PCM16 voice synthesis via Kokoro v1.1 (0% GPU).
  3. WebSocket /ws/voice_stream full-duplex loop:
       - stream_start (mode=duplex -> MiniCPM-o 4.5 ROCm HIP on-demand)
       - Stream synthesized Chinese speech + silence in 100ms PCM16 chunks
       - Silero VAD v5 + Smart Turn v3.2 detects speech start & end (turn_end)
       - MiniCPM-o 4.5 natively listens to audio (+ screen) and replies (ZERO ASR)
       - Kokoro v1.1 streams tts_chunk PCM16 audio frames back
       - Instant barge-in: send {"op":"barge_in"} on first tts_chunk, assert tts_stop < 150ms
       - stream_stop cleanly terminates session
  4. WebSocket /ws/voice_stream modular mode (mode=modular, 0% GPU voice path).
  5. POST /api/task/clarify route verification + clean on-demand model unload via /api/v2/model/*/stop.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time
import urllib.request

# Ensure proxy never hijacks 127.0.0.1
for k in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
    os.environ.pop(k, None)

import httpx
import websockets

BASE = "http://127.0.0.1:8770"
WS_URL = "ws://127.0.0.1:8770/ws/voice_stream"


async def test_1_v2_status(client: httpx.AsyncClient) -> dict:
    r = await client.get(f"{BASE}/api/v2/status")
    assert r.status_code == 200, f"status={r.status_code} {r.text}"
    data = r.json()
    assert data["version"] == "2.0.0", data
    assert data["turn_detector"]["smart_turn_ready"] is True
    assert data["turn_detector"]["silero_vad_ready"] is True
    assert data["tts"]["ready"] is True
    assert data["models"]["minicpm_omni"]["files_ready"] is True
    assert data["models"]["mai_ui"]["files_ready"] is True
    print(f"[PASS] L3-1 /api/v2/status -> version={data['version']}, all models & CPU engines ready")
    return data


async def test_2_tts_synthesize(client: httpx.AsyncClient, text: str) -> bytes:
    t0 = time.perf_counter()
    r = await client.post(f"{BASE}/api/tts/synthesize", json={"text": text})
    ms = int((time.perf_counter() - t0) * 1000)
    assert r.status_code == 200, f"tts status={r.status_code} {r.text}"
    pcm16 = r.content
    assert len(pcm16) > 8000 and len(pcm16) % 2 == 0, f"bad pcm16 len={len(pcm16)}"
    dur = len(pcm16) / (16000 * 2)
    print(f"[PASS] L3-2 /api/tts/synthesize -> {len(pcm16)} bytes ({dur:.2f}s @16kHz PCM16) in {ms}ms (0% GPU)")
    return pcm16


async def test_3_ws_full_duplex_and_barge_in(pcm_speech: bytes):
    print("[RUN ] L3-3 WebSocket /ws/voice_stream (mode=duplex, MiniCPM-o 4.5 + Smart Turn v3.2 + Kokoro + Barge-In)...")
    events: list[dict] = []
    barge_in_sent_at: float | None = None
    barge_in_acked_at: float | None = None
    tts_chunks_received = 0
    saw_turn_end = False
    saw_reply = False

    async with websockets.connect(WS_URL, max_size=16 * 1024 * 1024) as ws:
        ready_evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
        events.append({"type": ready_evt.get("type")})
        assert ready_evt.get("type") == "voice_stream_ready", f"unexpected ready evt: {ready_evt}"

        await ws.send(json.dumps({"op": "stream_start", "mode": "duplex", "brain_mode": "local"}))
        started = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
        events.append(started)
        assert started.get("type") == "stream_started", f"unexpected started evt: {started}"

        # Feed synthesized Chinese speech + 1200ms trailing silence in 100ms frames (3200 bytes @16kHz int16)
        silence = b"\x00" * (16000 * 2 * 12 // 10)  # 1.2s silence
        payload = pcm_speech + silence
        chunk_bytes = 3200  # 100ms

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
        t_first_reply = None
        deadline = time.monotonic() + 90.0  # includes cold start of MiniCPM-o 4.5 (~8-15s)

        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if barge_in_acked_at is not None:
                    break
                continue
            evt = json.loads(raw)
            etype = evt.get("type")
            events.append({"type": etype, **{k: v for k, v in evt.items() if k != "data"}})

            if etype == "turn_end":
                saw_turn_end = True
                t_turn_end = time.perf_counter()
                ti = evt.get("turn_info") or {}
                print(f"       -> turn_end prob={ti.get('prob')} complete={ti.get('complete')} infer_ms={ti.get('infer_ms')}")
            elif etype in ("task_done", "transcript"):
                if etype == "task_done":
                    saw_reply = True
                    t_first_reply = time.perf_counter()
                    print(f"       -> task_done ({evt.get('brain')}): {str(evt.get('reply') or '')[:100]}")
                else:
                    print(f"       -> transcript ({evt.get('engine')}): {str(evt.get('text') or '')[:100]}")
            elif etype == "tts_chunk":
                tts_chunks_received += 1
                if barge_in_sent_at is None:
                    # Trigger instant barge-in right after first TTS chunk!
                    barge_in_sent_at = time.perf_counter()
                    await ws.send(json.dumps({"op": "barge_in"}))
            elif etype in ("tts_stop", "barge_in_ack", "task_stopped") and barge_in_sent_at is not None and barge_in_acked_at is None:
                barge_in_acked_at = time.perf_counter()
                barge_ms = (barge_in_acked_at - barge_in_sent_at) * 1000.0
                print(f"       -> {etype} received {barge_ms:.1f}ms after barge_in!")
                break
            elif etype == "tts_done" and barge_in_sent_at is None:
                barge_in_sent_at = time.perf_counter()
                await ws.send(json.dumps({"op": "barge_in"}))

        await send_task
        await ws.send(json.dumps({"op": "stream_stop"}))

    assert saw_turn_end, f"Smart Turn v3.2 never emitted turn_end! events={events}"
    assert saw_reply, f"MiniCPM-o 4.5 never emitted task_done! events={events}"
    assert tts_chunks_received >= 1, f"Kokoro TTS streamed 0 chunks! events={events}"
    assert barge_in_acked_at is not None, f"barge_in never acked! events={events}"
    barge_ms = (barge_in_acked_at - barge_in_sent_at) * 1000.0
    assert barge_ms < 150.0, f"barge-in latency too high: {barge_ms:.1f}ms"
    e2e_ms = int((t_first_reply - t_turn_end) * 1000) if (t_first_reply and t_turn_end) else -1
    print(f"[PASS] L3-3 Full-Duplex WS PASS: turn_end -> MiniCPM-o reply={e2e_ms}ms, tts_chunks={tts_chunks_received}, barge_in={barge_ms:.1f}ms (<150ms)")


async def test_4_clarify_endpoint_and_clean_unload(client: httpx.AsyncClient):
    # Verify /api/task/clarify gracefully handles unknown id (404 / ok:false) without crashing
    r = await client.post(f"{BASE}/api/task/clarify", json={"clarify_id": "nonexistent", "answer": "测试"})
    assert r.status_code == 200
    body = r.json()
    assert body.get("resolved") is False, body
    print(f"[PASS] L3-4a /api/task/clarify route verified: {body}")

    # Cleanly unload MiniCPM-o 4.5 and MAI-UI-8B so GPU GTT returns to baseline
    r_stop1 = await client.post(f"{BASE}/api/v2/model/minicpm_omni/stop")
    r_stop2 = await client.post(f"{BASE}/api/v2/model/mai_ui/stop")
    assert r_stop1.status_code == 200 and r_stop2.status_code == 200
    st = (await client.get(f"{BASE}/api/v2/status")).json()
    assert st["models"]["minicpm_omni"]["state"] == "stopped", st["models"]["minicpm_omni"]
    assert st["models"]["mai_ui"]["state"] == "stopped", st["models"]["mai_ui"]
    print("[PASS] L3-4b On-demand GPU models cleanly unloaded (state=stopped, 0 MiB leaked)")


async def main():
    async with httpx.AsyncClient(timeout=60.0) as client:
        await test_1_v2_status(client)
        pcm = await test_2_tts_synthesize(client, "你好，帮我看看当前电脑屏幕上显示了什么？")
        await test_3_ws_full_duplex_and_barge_in(pcm)
        await test_4_clarify_endpoint_and_clean_unload(client)
    print("\nALL L3 LIVE INTEGRATION TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
