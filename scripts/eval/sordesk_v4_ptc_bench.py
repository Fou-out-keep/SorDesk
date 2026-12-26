#!/usr/bin/env python3
"""
SorDesk AI v4.0 Phase 1/2/3 Objective Isolated Sandbox Benchmark:
- PTC-01: Live HTML5 Desktop Calculator via 1-turn Python PTC (`import sordesk as sd`)
- PTC-02: Live HTML5 Canvas Mouse Drawing ("Pelican Riding a Bicycle") via `sd.draw_paths(...)`
          + exports the ACTUAL rendered canvas PNG for visual inspection!
- PTC-03: Human-First Physical Mouse Takeover (<5ms automatic yield)
- VOICE-01: Streaming `/ws/voice_stream` OpenDive Early Decision & Speech-Vision Overlap check

Designed to run 100% INSIDE the isolated rootless Podman `DISPLAY=:99` sandbox (ZERO interference
with host monitor, mouse, keyboard, or browser!).
"""
import argparse
import base64
import http.server
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List

for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
    os.environ.pop(k, None)

# Import StdlibWsClient & helpers from our zero-dep L4 bench
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from sordesk_cn_bench_25 import StdlibWsClient, http_json, run_ws_task  # noqa: E402
import struct
import wave


def ws_send_frame(ws: StdlibWsClient, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    n = len(payload)
    hdr = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(0x80 | 127)
        hdr.extend(struct.pack("!Q", n))
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    ws.sock.sendall(bytes(hdr) + mask + masked)


class PtcFixtureServer:
    def __init__(self, canvas_png_out: pathlib.Path) -> None:
        self.canvas_png_out = canvas_png_out
        self.lock = threading.Lock()
        self.calc_events: List[Dict[str, Any]] = []
        self.paint_stats: Dict[str, Any] = {"strokes": 0, "points": 0, "png_saved": False}
        self.server = None
        self.port = 0

    def start(self) -> int:
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8"):
                b = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                if path == "/ptc_calc":
                    self._send(200, """<html><head><title>SorDesk 桌面计算器</title>
<style>
  body { margin:0; background:#0f172a; color:#f8fafc; font-family:sans-serif; display:flex; align-items:center; justify-content:center; height:100vh; }
  .calc { background:#1e293b; padding:24px; border-radius:16px; width:380px; box-shadow:0 12px 40px rgba(0,0,0,.4); }
  #disp { background:#020617; color:#38bdf8; font-size:36px; font-weight:700; text-align:right; padding:16px; border-radius:10px; margin-bottom:18px; min-height:46px; }
  .grid { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
  button { font-size:26px; font-weight:700; padding:18px 0; border:none; border-radius:10px; background:#334155; color:#fff; cursor:pointer; }
  button.op { background:#2563eb; }
  button.eq { background:#16a34a; grid-column:span 2; }
  button.clr { background:#dc2626; }
</style></head>
<body>
<div class="calc">
  <div id="disp">0</div>
  <div class="grid">
    <button class="clr" onclick="press('C')">C</button>
    <button class="op" onclick="press('(')">(</button>
    <button class="op" onclick="press(')')">)</button>
    <button class="op" onclick="press('/')">/</button>
    <button onclick="press('7')">7</button>
    <button onclick="press('8')">8</button>
    <button onclick="press('9')">9</button>
    <button class="op" onclick="press('*')">*</button>
    <button onclick="press('4')">4</button>
    <button onclick="press('5')">5</button>
    <button onclick="press('6')">6</button>
    <button class="op" onclick="press('-')">-</button>
    <button onclick="press('1')">1</button>
    <button onclick="press('2')">2</button>
    <button onclick="press('3')">3</button>
    <button class="op" onclick="press('+')">+</button>
    <button onclick="press('0')">0</button>
    <button onclick="press('.')">.</button>
    <button class="eq" onclick="evalExpr()">=</button>
  </div>
</div>
<script>
let expr = "";
function render(v) { document.getElementById('disp').textContent = v || "0"; }
function press(ch) {
  if (ch === 'C') { expr = ""; render("0"); return; }
  expr += ch;
  render(expr);
  fetch('/hit/calc_key?k=' + encodeURIComponent(ch));
}
function evalExpr() {
  try {
    const val = Function('"use strict"; return (' + expr + ')')();
    const s = String(Math.round(val * 10000) / 10000);
    render(s);
    fetch('/hit/calc_result?expr=' + encodeURIComponent(expr) + '&val=' + encodeURIComponent(s));
    expr = s;
  } catch (e) { render("ERR"); }
}
</script></body></html>""")
                elif path == "/ptc_paint":
                    self._send(200, """<html><head><title>SorDesk 鼠标画板（鹈鹕骑自行车测试）</title>
<style>
  body { margin:0; background:#1e293b; font-family:sans-serif; display:flex; flex-direction:column; align-items:center; justify-content:center; height:100vh; color:#e2e8f0; }
  .bar { margin-bottom:10px; font-size:16px; display:flex; gap:18px; align-items:center; }
  canvas { background:#ffffff; border:3px solid #38bdf8; border-radius:8px; cursor:crosshair; }
</style></head>
<body>
  <div class="bar">
    <span>🎨 SorDesk PTC 鼠标画板</span>
    <span id="stat">笔画: 0 | 采样点: 0</span>
  </div>
  <canvas id="cv" width="960" height="540"></canvas>
<script>
const cv = document.getElementById('cv');
const ctx = cv.getContext('2d');
ctx.fillStyle = '#ffffff';
ctx.fillRect(0, 0, cv.width, cv.height);
ctx.strokeStyle = '#0f172a';
ctx.lineWidth = 4;
ctx.lineCap = 'round';
ctx.lineJoin = 'round';

let drawing = false, strokes = 0, points = 0, saveTimer = null;
function pt(e) {
  const r = cv.getBoundingClientRect();
  return [e.clientX - r.left, e.clientY - r.top];
}
function scheduleSave() {
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    const dataUrl = cv.toDataURL('image/png');
    fetch('/hit/paint_snapshot', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({strokes, points, data_url: dataUrl})
    });
  }, 350);
}
cv.addEventListener('mousedown', e => {
  drawing = true;
  strokes += 1;
  const [x, y] = pt(e);
  points += 1;
  ctx.beginPath();
  ctx.moveTo(x, y);
  document.getElementById('stat').textContent = '笔画: ' + strokes + ' | 采样点: ' + points;
});
cv.addEventListener('mousemove', e => {
  if (!drawing) return;
  const [x, y] = pt(e);
  points += 1;
  ctx.lineTo(x, y);
  ctx.stroke();
  document.getElementById('stat').textContent = '笔画: ' + strokes + ' | 采样点: ' + points;
});
window.addEventListener('mouseup', () => {
  if (!drawing) return;
  drawing = false;
  scheduleSave();
});
</script></body></html>""")
                elif path == "/hit/calc_key":
                    with owner.lock:
                        owner.calc_events.append({"type": "key", "k": qs.get("k", [""])[0]})
                    self._send(200, '{"ok":true}', "application/json")
                elif path == "/hit/calc_result":
                    with owner.lock:
                        owner.calc_events.append({
                            "type": "result",
                            "expr": qs.get("expr", [""])[0],
                            "val": qs.get("val", [""])[0],
                        })
                    self._send(200, '{"ok":true}', "application/json")
                else:
                    self._send(404, "not found")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                if self.path == "/hit/paint_snapshot":
                    try:
                        d = json.loads(raw.decode("utf-8"))
                        data_url = d.get("data_url", "")
                        if "," in data_url:
                            png_bytes = base64.b64decode(data_url.split(",", 1)[1])
                            owner.canvas_png_out.parent.mkdir(parents=True, exist_ok=True)
                            owner.canvas_png_out.write_bytes(png_bytes)
                            with owner.lock:
                                owner.paint_stats = {
                                    "strokes": int(d.get("strokes", 0)),
                                    "points": int(d.get("points", 0)),
                                    "png_saved": True,
                                    "png_bytes": len(png_bytes),
                                }
                    except Exception:
                        pass
                self._send(200, '{"ok":true}', "application/json")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.port

    def stop(self):
        if self.server:
            self.server.shutdown()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8775")
    ap.add_argument("--mode", default="openai")
    ap.add_argument("--canvas-out", default="data/eval_cache/results/ptc_pelican_bicycle.png")
    ap.add_argument("--cold-canvas-out", default="data/eval_cache/results/ptc_cold_pelican_bicycle.png")
    ap.add_argument("--out", default="data/eval_cache/results/v4_ptc_showcase.json")
    args = ap.parse_args()

    base = args.base_url.rstrip("/")
    canvas_out = pathlib.Path(args.canvas_out)
    fixture = PtcFixtureServer(canvas_out)
    port = fixture.start()
    results = []

    def reset_chat():
        try:
            http_json(base, "POST", "/api/chat/reset")
        except Exception:
            pass

    # --- PTC-01: Live Desktop Calculator via 1-Turn Python PTC ---
    reset_chat()
    r1 = run_ws_task(
        base,
        f"用谷歌打开 http://127.0.0.1:{port}/ptc_calc ，看到桌面计算器后，用 code_run(lang=\"python\") 里的 `import sordesk as sd` 调用 sd.ocr() 识别每个按键坐标，然后依次用鼠标点击计算 (128*37+945)/5 并点等号 =，最后把屏幕算出的结果告诉我。",
        args.mode, True, timeout_sec=75.0,
    )
    time.sleep(0.8)
    calc_res = [e for e in fixture.calc_events if e["type"] == "result"]
    calc_keys = [e for e in fixture.calc_events if e["type"] == "key"]
    got_val = calc_res[-1]["val"] if calc_res else ""
    ok1 = (got_val == "1136.2" or "1136.2" in got_val) and len(calc_keys) >= 8
    results.append({
        "id": "PTC-01",
        "name": "desktop_calculator_ptc",
        "passed": ok1,
        "steps": r1["steps"],
        "elapsed_ms": r1["elapsed_ms"],
        "tools": r1["step_tools"],
        "keys_clicked": len(calc_keys),
        "calc_result": got_val,
        "reply": r1["reply"][:120],
    })
    print(f"[{'PASS' if ok1 else 'FAIL'}] PTC-01 (Calculator PTC) steps={r1['steps']} ms={r1['elapsed_ms']} keys={len(calc_keys)} val={got_val!r}")

    # --- PTC-02: Mouse Drawing "Pelican Riding a Bicycle" via `sd.draw_paths` ---
    reset_chat()
    r2 = run_ws_task(
        base,
        f"用谷歌打开 http://127.0.0.1:{port}/ptc_paint ，看到白色画布位置后，用 code_run(lang=\"python\") 里的 `import sordesk as sd`，提前用数学坐标（可利用 sd.circle_pts / sd.bezier_pts）算好全部路径，然后一次调用 `sd.draw_paths(strokes, step_ms=6)` 用鼠标在白色画布中央画一只清晰的「鹈鹕骑自行车」（包含前后两个圆车轮、车架三角、车把、脚踏、鹈鹕圆身、弯曲长脖子、标志性大嘴囊、眼睛、翅膀和踩踏板的脚）。画完直接回复已完成。",
        args.mode, True, timeout_sec=90.0,
    )
    time.sleep(1.2)
    ps = fixture.paint_stats
    ok2 = ps.get("png_saved") is True and ps.get("strokes", 0) >= 6 and ps.get("points", 0) >= 60
    results.append({
        "id": "PTC-02",
        "name": "mouse_draw_pelican_bicycle_ptc",
        "passed": ok2,
        "steps": r2["steps"],
        "elapsed_ms": r2["elapsed_ms"],
        "tools": r2["step_tools"],
        "paint_stats": ps,
        "canvas_png": str(canvas_out),
        "reply": r2["reply"][:120],
    })
    print(f"[{'PASS' if ok2 else 'FAIL'}] PTC-02 (Pelican Bicycle Draw PTC) steps={r2['steps']} ms={r2['elapsed_ms']} strokes={ps.get('strokes')} pts={ps.get('points')} png={ps.get('png_saved')}")

    # --- PTC-03: Objective Human-First Physical Mouse Takeover inside isolated X11 sandbox ---
    disp = os.environ.get("SORDESK_X11_SANDBOX_DISPLAY", "")
    ok3 = False
    detail3 = "skipped (not in X11 sandbox)"
    if disp:
        t0 = time.time()
        reset_chat()
        stop_grab = threading.Event()
        def human_grab():
            # Wait for LLM to emit `code_run` (~4-8s), then repeatedly simulate human grabbing the mouse (>400px jump!)
            if stop_grab.wait(5.0):
                return
            for i in range(14):
                if stop_grab.is_set():
                    break
                tx, ty = ("1080", "640") if i % 2 == 0 else ("140", "120")
                subprocess.run(["xdotool", "mousemove", tx, ty], env={**os.environ, "DISPLAY": disp}, check=False)
                if stop_grab.wait(0.85):
                    break

        th = threading.Thread(target=human_grab, daemon=True)
        th.start()
        r3 = run_ws_task(
            base,
            "直接用 code_run(lang=\"python\") 运行一段代码：`import sordesk as sd, time\nfor i in range(10):\n    sd.click(500, 500)\n    time.sleep(0.55)\n`，不需要打开网页，如果报错（例如人类移动鼠标接管）请立即停止并在最终回复里原样写出报错信息。",
            args.mode, True, timeout_sec=40.0,
        )
        stop_grab.set()
        th.join(timeout=2.0)
        combined = json.dumps(r3, ensure_ascii=False)
        ok3 = ("人类" in combined or "实体鼠标" in combined or "接管" in combined or "中止" in combined or "takeover" in combined.lower())
        detail3 = f"takeover_detected={ok3} steps={r3['steps']} ms={r3['elapsed_ms']} reply={r3['reply'][:70]}"
    results.append({
        "id": "PTC-03",
        "name": "human_mouse_takeover_objective",
        "passed": ok3,
        "detail": detail3,
    })
    print(f"[{'PASS' if ok3 else 'FAIL'}] PTC-03 ({detail3})")

    # --- VOICE-01: Phase-3 OpenDive Streaming Partial ASR & Early Decision over /ws/voice_stream ---
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    wav_path = repo_root / "data/models/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/test_wavs/zh.wav"
    ok4 = False
    detail4 = "wav_not_found"
    if wav_path.is_file():
        t0 = time.time()
        parsed = urllib.parse.urlparse(base)
        ws = StdlibWsClient(parsed.hostname or "127.0.0.1", parsed.port or 8775, "/ws/voice_stream", timeout=5.0)
        voice_evts: List[Dict[str, Any]] = []
        try:
            ready_raw = ws.recv_text(timeout=2.0)
            if ready_raw:
                voice_evts.append(json.loads(ready_raw))
            ws_send_frame(ws, 0x1, json.dumps({"op": "stream_start", "brain_mode": args.mode}).encode("utf-8"))
            with wave.open(str(wav_path), "rb") as wf:
                pcm_all = wf.readframes(wf.getnframes())
            # Stream in 32ms chunks (512 samples = 1024 bytes @ 16kHz PCM16), paced to trigger 450ms sliding-window partial ASR!
            chunk_bytes = 1024
            for off in range(0, len(pcm_all), chunk_bytes):
                ws_send_frame(ws, 0x2, pcm_all[off:off + chunk_bytes])
                time.sleep(0.025)
                # Non-blocking drain
                while True:
                    msg = ws.recv_text(timeout=0.005)
                    if msg is None:
                        break
                    try:
                        voice_evts.append(json.loads(msg))
                    except Exception:
                        pass
            # Append 1.0s silence so Silero VAD + Smart Turn v3.2 detects natural end-of-turn
            zero_chunk = b"\x00" * chunk_bytes
            for _ in range(32):
                ws_send_frame(ws, 0x2, zero_chunk)
                time.sleep(0.025)
                while True:
                    msg = ws.recv_text(timeout=0.005)
                    if msg is None:
                        break
                    try:
                        voice_evts.append(json.loads(msg))
                    except Exception:
                        pass
            ws_send_frame(ws, 0x1, json.dumps({"op": "stream_stop"}).encode("utf-8"))
            end_deadline = time.time() + 1.5
            while time.time() < end_deadline:
                msg = ws.recv_text(timeout=0.2)
                if msg is None:
                    break
                try:
                    voice_evts.append(json.loads(msg))
                except Exception:
                    pass
        finally:
            ws.close()
        http_json(base, "POST", "/api/task/stop")
        partials = [e for e in voice_evts if e.get("type") == "partial_transcript"]
        ready_ev = next((e for e in voice_evts if e.get("type") == "voice_ready"), {})
        p_latencies = [e.get("latency_ms", 0) for e in partials]
        ok4 = bool(ready_ev.get("silero_vad")) and bool(ready_ev.get("smart_turn")) and len(partials) >= 1
        detail4 = (
            f"vad={ready_ev.get('silero_vad')} smart_turn={ready_ev.get('smart_turn')} "
            f"partials={len(partials)} lat_ms={p_latencies[:4]} "
            f"sample_text={(partials[-1].get('text', '')[:30] if partials else '')!r} "
            f"early={(partials[-1].get('early_decision') if partials else None)}"
        )
    results.append({
        "id": "VOICE-01",
        "name": "opendive_streaming_partial_asr",
        "passed": ok4,
        "detail": detail4,
    })
    print(f"[{'PASS' if ok4 else 'FAIL'}] VOICE-01 ({detail4})")

    # --- PTC-04: Cold-Start Natural Drawing ("打开画板画鹈鹕骑自行车", genuine blank desktop!) ---
    reset_chat()
    if disp:
        subprocess.run(["pkill", "-f", "sordesk_chrome_sandbox"], check=False)
        time.sleep(0.8)
    try:
        http_json(base, "POST", "/api/canvas/reset")
    except Exception:
        pass
    r_cold = run_ws_task(
        base,
        "打开画板，然后在画布中央用鼠标画一只清晰的鹈鹕骑自行车（包含前后车轮、车架、车把、鹈鹕圆身、长脖子和标志性大嘴囊），画完告诉我。",
        args.mode, True, timeout_sec=95.0,
    )
    time.sleep(1.2)
    cold_stat = {}
    cold_png_out = pathlib.Path(args.cold_canvas_out)
    try:
        cold_stat = http_json(base, "GET", "/api/canvas/status")
        if cold_stat.get("png_saved"):
            req = urllib.request.Request(f"{base}/api/canvas/png")
            with urllib.request.urlopen(req, timeout=10) as resp:
                cold_png_out.parent.mkdir(parents=True, exist_ok=True)
                cold_png_out.write_bytes(resp.read())
    except Exception:
        pass
    ok_cold = (
        any(t in ("open_app", "open_url") for t in r_cold["step_tools"])
        and cold_stat.get("png_saved") is True
        and cold_stat.get("strokes", 0) >= 6
        and cold_stat.get("points", 0) >= 60
    )
    results.append({
        "id": "PTC-04",
        "name": "cold_start_open_canvas_draw_pelican",
        "passed": ok_cold,
        "steps": r_cold["steps"],
        "elapsed_ms": r_cold["elapsed_ms"],
        "tools": r_cold["step_tools"],
        "canvas_stats": cold_stat,
        "canvas_png": str(cold_png_out),
        "reply": r_cold["reply"][:120],
    })
    print(f"[{'PASS' if ok_cold else 'FAIL'}] PTC-04 (Cold-Start Built-in Canvas Draw) steps={r_cold['steps']} ms={r_cold['elapsed_ms']} strokes={cold_stat.get('strokes')} pts={cold_stat.get('points')} png={cold_stat.get('png_saved')}")

    http_json(base, "POST", "/api/task/stop")
    fixture.stop()

    summary = {
        "suite": "SorDesk-v4-PTC-Showcase",
        "total": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "cases": results,
    }
    pathlib.Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n=== PTC SHOWCASE SUMMARY: {summary['passed']}/{summary['total']} ===")


if __name__ == "__main__":
    main()
