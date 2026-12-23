(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const isLoopback = ["127.0.0.1", "localhost", "::1"].includes(location.hostname);
  const isTouchDevice = matchMedia("(pointer: coarse)").matches || "ontouchstart" in window;

  const state = {
    authenticated: false,
    brain: localStorage.getItem("rec_brain") || "local",
    touchMode: isTouchDevice ? "trackpad" : "direct", // trackpad | direct
    videoMode: "canvas", // canvas (zero-black-screen WS ACK) | h264 (MSE) | mjpeg
    mirrorBypass: !isLoopback,
    portalActive: false,
    screenW: 1920,
    screenH: 1080,
    wsCtrl: null,
    wsVideo: null,
    wsFrames: null,
    framesPaused: false,
    mse: null,
    sb: null,
    sbInitSeg: null,
    sbInitAppended: false,
    sbQueue: [],
    sbMime: "",
    videoWatchdog: null,
    zoom: 1,
    panX: 0,
    panY: 0,
    lockedMods: new Set(),
    terminalPaste: false,
    recording: false,
    vadEnabled: false,
    vadStream: null,
    vadCtx: null,
    vadAnalyser: null,
    vadRecorder: null,
    vadChunks: [],
    vadSpeaking: false,
    vadSilenceSince: 0,
    vadTimer: null,
    mediaRecorder: null,
    recChunks: [],
    pendingConfirmId: null,
    lastStatus: null,
  };

  // ---- Helpers ----
  async function api(url, opts = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      ...opts,
    });
    if (res.status === 401) {
      showAuth(true);
      throw new Error("未认证");
    }
    const ct = res.headers.get("content-type") || "";
    const data = ct.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      throw new Error((data && data.detail) || `HTTP ${res.status}`);
    }
    return data;
  }

  function wsUrl(path) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}${path}`;
  }

  function showToast(text, autoHideMs = 0) {
    const el = $("voiceToast");
    $("voiceToastText").textContent = text;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    if (autoHideMs > 0) {
      el._t = setTimeout(() => el.classList.add("hidden"), autoHideMs);
    }
  }
  function hideToast() {
    $("voiceToast").classList.add("hidden");
  }

  function showRipple(clientX, clientY) {
    const r = $("tapRipple");
    r.classList.add("hidden");
    void r.offsetWidth;
    r.style.left = `${clientX}px`;
    r.style.top = `${clientY}px`;
    r.classList.remove("hidden");
    clearTimeout(r._t);
    r._t = setTimeout(() => r.classList.add("hidden"), 360);
  }

  function speak(text) {
    if (!$("ttsChk").checked || !text || !("speechSynthesis" in window)) return;
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text.slice(0, 140));
      u.lang = "zh-CN";
      u.rate = 1.1;
      window.speechSynthesis.speak(u);
    } catch (_) {}
  }

  function stopSpeaking() {
    try {
      if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    } catch (_) {}
  }

  // ---- Auth ----
  function showAuth(show) {
    $("authModal").classList.toggle("hidden", !show);
    if (show) setTimeout(() => $("tokenInput").focus(), 50);
  }

  async function doLogin() {
    const token = $("tokenInput").value.trim();
    if (!token) return;
    $("authErr").textContent = "";
    try {
      await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token }),
      }).then(async (r) => {
        if (!r.ok) {
          const d = await r.json().catch(() => ({}));
          throw new Error(d.detail || "口令错误");
        }
      });
      state.authenticated = true;
      showAuth(false);
      await boot();
    } catch (e) {
      $("authErr").textContent = e.message;
    }
  }

  // ---- Control WebSocket ----
  function connectControlWS() {
    if (state.wsCtrl && state.wsCtrl.readyState <= 1) return;
    const ws = new WebSocket(wsUrl("/ws/control"));
    state.wsCtrl = ws;

    ws.onopen = () => {
      $("connDot").className = "dot ok";
    };
    ws.onclose = () => {
      $("connDot").className = "dot err";
      if (state.authenticated) {
        setTimeout(connectControlWS, 1800);
      }
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        handleServerEvent(msg);
      } catch (_) {}
    };
  }

  function sendCtrl(payload) {
    if (state.wsCtrl && state.wsCtrl.readyState === 1) {
      state.wsCtrl.send(JSON.stringify(payload));
    }
  }

  // ---- Low-Latency AMD H.264 fMP4 WebSocket Stream (with MSE / ManagedMediaSource + MJPEG fallback) ----
  function getMSEClass() {
    return window.ManagedMediaSource || window.MediaSource || null;
  }

  function stopVideoStream() {
    clearTimeout(state.videoWatchdog);
    state.videoWatchdog = null;
    if (state.wsFrames) {
      try { state.wsFrames.close(); } catch (_) {}
      state.wsFrames = null;
    }
    if (state.wsVideo) {
      try { state.wsVideo.close(); } catch (_) {}
      state.wsVideo = null;
    }
    state.sb = null;
    state.sbInitSeg = null;
    state.sbInitAppended = false;
    state.sbQueue = [];
    if (state.mse) {
      try {
        const v = $("screenVideo");
        v.pause();
        v.removeAttribute("src");
        v.load();
      } catch (_) {}
      state.mse = null;
    }
    $("screenMjpeg").removeAttribute("src");
    $("screenCanvas").classList.add("hidden");
    $("screenVideo").classList.add("hidden");
    $("screenMjpeg").classList.add("hidden");
  }

  function startVideoStream() {
    stopVideoStream();
    if (!state.portalActive || !state.mirrorBypass) return;

    if (state.videoMode === "canvas") {
      startCanvasAckStream();
      return;
    }
    const MSE = getMSEClass();
    if (state.videoMode === "h264" && MSE) {
      startH264Stream(MSE);
    } else {
      startMjpegStream();
    }
  }

  // Zero-black-screen, zero-buffer-lag 1-in-flight ACK binary frame stream onto <canvas>
  function startCanvasAckStream() {
    const canvas = $("screenCanvas");
    const ctx = canvas.getContext("2d", { alpha: false, desynchronized: true });
    canvas.classList.remove("hidden");
    $("screenVideo").classList.add("hidden");
    $("screenMjpeg").classList.add("hidden");
    $("codecChip").textContent = "极速流";
    $("fpsLabel").textContent = "连接中…";

    const ws = new WebSocket(wsUrl("/ws/frames"));
    ws.binaryType = "blob";
    state.wsFrames = ws;

    let frames = 0;
    let fpsT0 = performance.now();
    let reqSentAt = 0;

    const requestNext = (force = false) => {
      if (state.wsFrames !== ws || ws.readyState !== 1) return;
      if (state.framesPaused) {
        setTimeout(() => requestNext(force), 80);
        return;
      }
      reqSentAt = performance.now();
      ws.send(force ? "f" : "n");
    };

    ws.onopen = () => requestNext(true);

    ws.onmessage = async (ev) => {
      if (state.wsFrames !== ws) return;
      if (typeof ev.data === "string") {
        try {
          const meta = JSON.parse(ev.data);
          if (meta.width) state.screenW = meta.width;
          if (meta.height) state.screenH = meta.height;
        } catch (_) {}
        return;
      }
      try {
        if (window.createImageBitmap) {
          const bmp = await createImageBitmap(ev.data);
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          bmp.close();
        } else {
          const url = URL.createObjectURL(ev.data);
          await new Promise((resolve) => {
            const img = new Image();
            img.onload = () => {
              if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
                canvas.width = img.naturalWidth;
                canvas.height = img.naturalHeight;
              }
              ctx.drawImage(img, 0, 0);
              URL.revokeObjectURL(url);
              resolve();
            };
            img.onerror = () => { URL.revokeObjectURL(url); resolve(); };
            img.src = url;
          });
        }
      } catch (_) {}

      frames += 1;
      const now = performance.now();
      if (now - fpsT0 >= 1200) {
        const fps = Math.round((frames * 1000) / (now - fpsT0));
        const rtt = Math.max(1, Math.round(now - reqSentAt));
        $("fpsLabel").textContent = `${fps}fps·${rtt}ms`;
        frames = 0;
        fpsT0 = now;
      }
      requestNext(false);
    };

    ws.onclose = () => {
      if (state.wsFrames === ws && state.portalActive && state.mirrorBypass && state.videoMode === "canvas") {
        $("fpsLabel").textContent = "重连中…";
        setTimeout(() => {
          if (state.wsFrames === ws) startCanvasAckStream();
        }, 900);
      }
    };
  }

  function startMjpegStream() {
    clearTimeout(state.videoWatchdog);
    $("codecChip").textContent = "JPEG";
    $("fpsLabel").textContent = "兼容流";
    const img = $("screenMjpeg");
    img.src = `/api/stream.mjpeg?t=${Date.now()}`;
    img.classList.remove("hidden");
    $("screenCanvas").classList.add("hidden");
    $("screenVideo").classList.add("hidden");
  }

  function flushSB() {
    const sb = state.sb;
    if (!sb || sb.updating) return;

    // 1) ALWAYS append ftyp+moov init segment first (never drop it!)
    if (!state.sbInitAppended) {
      if (!state.sbInitSeg) return;
      state.sbInitAppended = true;
      try {
        sb.appendBuffer(state.sbInitSeg);
      } catch (e) {
        state.videoMode = "mjpeg";
        startMjpegStream();
      }
      return;
    }

    if (state.sbQueue.length === 0) return;

    // 2) If queue grows too large AFTER init, wait/drop oldest P-frames only when >45
    if (state.sbQueue.length > 45) {
      // Keep the most recent burst intact or reconnect cleanly for fresh IDR
      state.sbQueue = [];
      startVideoStream();
      return;
    }

    // Batch small queued chunks into a single appendBuffer for lower overhead
    let payload;
    if (state.sbQueue.length === 1) {
      payload = state.sbQueue.shift();
    } else {
      const batch = state.sbQueue.splice(0, Math.min(state.sbQueue.length, 6));
      const total = batch.reduce((s, a) => s + a.byteLength, 0);
      payload = new Uint8Array(total);
      let off = 0;
      for (const a of batch) {
        payload.set(a, off);
        off += a.byteLength;
      }
    }

    try {
      sb.appendBuffer(payload);
    } catch (e) {
      try {
        const v = $("screenVideo");
        if (v.buffered.length > 0 && !sb.updating) {
          const end = v.buffered.end(v.buffered.length - 1);
          if (end > 2) sb.remove(0, end - 0.5);
        }
      } catch (_) {
        state.videoMode = "mjpeg";
        startMjpegStream();
      }
    }
  }

  function startH264Stream(MSE) {
    const video = $("screenVideo");
    video.muted = true;
    video.playsInline = true;
    video.classList.remove("hidden");
    $("screenMjpeg").classList.add("hidden");
    $("codecChip").textContent = "H264";
    $("fpsLabel").textContent = "连接中…";

    // Auto-fallback watchdog: if mobile browser fails to decode H.264 within 4s, switch to JPEG seamlessly
    clearTimeout(state.videoWatchdog);
    state.videoWatchdog = setTimeout(() => {
      if (state.videoMode === "h264" && (video.videoWidth === 0 || video.readyState < 2)) {
        state.videoMode = "mjpeg";
        startMjpegStream();
        showToast("已自动切换兼容画面流", 2000);
      }
    }, 4000);

    const ws = new WebSocket(wsUrl("/ws/video"));
    ws.binaryType = "arraybuffer";
    state.wsVideo = ws;

    let frames = 0;
    let fpsT0 = performance.now();
    let gotInitSeg = false;

    ws.onmessage = (ev) => {
      if (state.wsVideo !== ws) return;
      if (typeof ev.data === "string") {
        const msg = JSON.parse(ev.data);
        if (msg.type === "fallback") {
          state.videoMode = "mjpeg";
          startMjpegStream();
          return;
        }
        if (msg.type === "init") {
          const mime = msg.mime || 'video/mp4; codecs="avc1.42401F"';
          if (MSE.isTypeSupported && !MSE.isTypeSupported(mime)) {
            state.videoMode = "mjpeg";
            startMjpegStream();
            return;
          }
          state.sbMime = mime;
          state.screenW = msg.width || 1920;
          state.screenH = msg.height || 1080;
          $("codecChip").textContent = (msg.codec || "H264").includes("vaapi") ? "H264 硬编" : "H264";

          const mse = new MSE();
          state.mse = mse;
          if ("srcObject" in video && MSE === window.ManagedMediaSource) {
            video.disableRemotePlayback = true;
            video.srcObject = mse;
          } else {
            video.src = URL.createObjectURL(mse);
          }

          mse.addEventListener("sourceopen", () => {
            if (state.mse !== mse) return;
            try {
              const sb = mse.addSourceBuffer(mime);
              // Use sequence mode so live join timestamps always start cleanly at 0.0s!
              try { sb.mode = "sequence"; } catch (_) {}
              state.sb = sb;
              sb.addEventListener("error", () => {
                if (state.videoMode === "h264") {
                  state.videoMode = "mjpeg";
                  startMjpegStream();
                }
              });
              sb.addEventListener("updateend", () => {
                try {
                  if (video.buffered.length > 0) {
                    const start = video.buffered.start(0);
                    const end = video.buffered.end(video.buffered.length - 1);
                    if (video.currentTime < start || end - video.currentTime > 0.22) {
                      video.currentTime = Math.max(start, end - 0.05);
                    }
                    if (video.paused) {
                      video.play().catch(() => {});
                    }
                    if (video.videoWidth > 0) {
                      clearTimeout(state.videoWatchdog);
                    }
                    if (end - start > 8 && !sb.updating) {
                      sb.remove(start, end - 1.5);
                      return;
                    }
                  }
                } catch (_) {}
                flushSB();
              });
              flushSB();
            } catch (e) {
              state.videoMode = "mjpeg";
              startMjpegStream();
            }
          });
        }
        return;
      }

      // First binary message is ALWAYS the ftyp+moov init segment
      const u8 = new Uint8Array(ev.data);
      if (!gotInitSeg) {
        gotInitSeg = true;
        state.sbInitSeg = u8;
        flushSB();
        return;
      }

      state.sbQueue.push(u8);
      flushSB();

      frames += 1;
      const now = performance.now();
      if (now - fpsT0 >= 1200) {
        const fps = Math.round((frames * 1000) / (now - fpsT0));
        $("fpsLabel").textContent = `${fps}fps`;
        frames = 0;
        fpsT0 = now;
      }
    };

    ws.onclose = () => {
      if (state.wsVideo === ws && state.portalActive && state.mirrorBypass && state.videoMode === "h264") {
        setTimeout(() => {
          if (state.wsVideo === ws) startVideoStream();
        }, 1200);
      }
    };
  }

  // ---- Coordinate Mapping for Video/Image inside Stage ----
  function getRenderedMediaRect() {
    const media = state.videoMode === "canvas" ? $("screenCanvas") : (state.videoMode === "h264" ? $("screenVideo") : $("screenMjpeg"));
    const box = media.getBoundingClientRect();
    const natW = (media.width || media.videoWidth || media.naturalWidth || state.screenW || 1920);
    const natH = (media.height || media.videoHeight || media.naturalHeight || state.screenH || 1080);
    const boxAspect = box.width / Math.max(1, box.height);
    const natAspect = natW / Math.max(1, natH);
    let rw = box.width, rh = box.height, rx = box.left, ry = box.top;
    if (natAspect > boxAspect) {
      rh = box.width / natAspect;
      ry = box.top + (box.height - rh) / 2;
    } else {
      rw = box.height * natAspect;
      rx = box.left + (box.width - rw) / 2;
    }
    return { left: rx, top: ry, width: rw, height: rh };
  }

  function clientToNorm(cx, cy) {
    const r = getRenderedMediaRect();
    const nx = (cx - r.left) / Math.max(1, r.width);
    const ny = (cy - r.top) / Math.max(1, r.height);
    return {
      nx: Math.max(0, Math.min(1, nx)),
      ny: Math.max(0, Math.min(1, ny)),
    };
  }

  function applyZoom() {
    state.zoom = Math.max(1, Math.min(3.2, state.zoom));
    if (state.zoom <= 1.02) {
      state.zoom = 1;
      state.panX = 0;
      state.panY = 0;
    } else {
      const maxX = (window.innerWidth * (state.zoom - 1)) / 2;
      const maxY = (window.innerHeight * (state.zoom - 1)) / 2;
      state.panX = Math.max(-maxX, Math.min(maxX, state.panX));
      state.panY = Math.max(-maxY, Math.min(maxY, state.panY));
    }
    $("viewport").style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoom})`;
    const zBtn = $("zoomResetBtn");
    if (state.zoom > 1.02) {
      zBtn.textContent = `${state.zoom.toFixed(1)}×`;
      zBtn.classList.remove("hidden");
    } else {
      zBtn.classList.add("hidden");
    }
  }

  // ---- ToDesk-Grade Touch & Desktop Pointer Handler ----
  function setupStageInput() {
    const stage = $("stage");

    // 1) Desktop Mouse + Wheel + Keyboard
    let mouseDown = false;
    stage.addEventListener("mousedown", (e) => {
      if (e.target.closest(".overlay-card")) return;
      stage.focus();
      mouseDown = true;
      const { nx, ny } = clientToNorm(e.clientX, e.clientY);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      sendCtrl({ type: "mouse_down", nx, ny, button: btn });
    });
    stage.addEventListener("mousemove", (e) => {
      if (!state.portalActive) return;
      const { nx, ny } = clientToNorm(e.clientX, e.clientY);
      if (mouseDown || e.buttons === 0) {
        sendCtrl({ type: "mouse_move", nx, ny });
      }
    });
    window.addEventListener("mouseup", (e) => {
      if (!mouseDown) return;
      mouseDown = false;
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      sendCtrl({ type: "mouse_up", button: btn });
    });
    stage.addEventListener("contextmenu", (e) => e.preventDefault());
    stage.addEventListener("wheel", (e) => {
      if (!state.portalActive) return;
      e.preventDefault();
      const dy = e.deltaY > 0 ? 1 : e.deltaY < 0 ? -1 : 0;
      const dx = e.deltaX > 0 ? 1 : e.deltaX < 0 ? -1 : 0;
      sendCtrl({ type: "scroll", dx, dy });
    }, { passive: false });

    // Direct hardware keyboard forwarding on Windows/PC browser
    stage.addEventListener("keydown", (e) => {
      if (!state.portalActive) return;
      if (["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
      e.preventDefault();
      sendCtrl({ type: "key_down", key: e.key });
    });
    stage.addEventListener("keyup", (e) => {
      if (!state.portalActive) return;
      if (["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
      e.preventDefault();
      sendCtrl({ type: "key_up", key: e.key });
    });

    // 2) Mobile Touch Gestures (Trackpad + Direct Touch + Pinch Zoom + 2-Finger Scroll/RightClick)
    let tStartTime = 0;
    let tLastTap = 0;
    let tMoved = false;
    let tMaxFingers = 0;
    let tPrevX = 0, tPrevY = 0;
    let tStartX = 0, tStartY = 0;
    let pinchStartDist = 0, pinchStartZoom = 1;
    let twoPrevY = 0, twoPrevX = 0;
    let scrollAcc = 0;
    let longPressTimer = null;
    let longPressFired = false;

    const dist = (a, b) => Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);

    stage.addEventListener("touchstart", (e) => {
      if (e.target.closest(".overlay-card")) return;
      if (!state.portalActive) return;
      e.preventDefault();
      clearTimeout(longPressTimer);
      longPressFired = false;

      const touches = e.touches;
      tMaxFingers = Math.max(tMaxFingers, touches.length);

      if (touches.length === 1) {
        tStartTime = performance.now();
        tMoved = false;
        tStartX = tPrevX = touches[0].clientX;
        tStartY = tPrevY = touches[0].clientY;

        if (state.touchMode === "direct") {
          longPressTimer = setTimeout(() => {
            if (!tMoved && tMaxFingers === 1) {
              longPressFired = true;
              const { nx, ny } = clientToNorm(tStartX, tStartY);
              sendCtrl({ type: "mouse_click", nx, ny, button: "right" });
              showRipple(tStartX, tStartY);
              if (navigator.vibrate) navigator.vibrate(25);
            }
          }, 420);
        }
      } else if (touches.length === 2) {
        pinchStartDist = dist(touches[0], touches[1]);
        pinchStartZoom = state.zoom;
        twoPrevX = (touches[0].clientX + touches[1].clientX) / 2;
        twoPrevY = (touches[0].clientY + touches[1].clientY) / 2;
        scrollAcc = 0;
      }
    }, { passive: false });

    stage.addEventListener("touchmove", (e) => {
      if (e.target.closest(".overlay-card")) return;
      if (!state.portalActive) return;
      e.preventDefault();

      const touches = e.touches;
      if (touches.length === 1 && tMaxFingers === 1) {
        const dx = touches[0].clientX - tPrevX;
        const dy = touches[0].clientY - tPrevY;
        if (Math.hypot(touches[0].clientX - tStartX, touches[0].clientY - tStartY) > 7) {
          tMoved = true;
          clearTimeout(longPressTimer);
        }
        tPrevX = touches[0].clientX;
        tPrevY = touches[0].clientY;

        if (state.touchMode === "trackpad" && tMoved) {
          // Smooth pointer acceleration like MacBook/ToDesk trackpad
          const speed = Math.hypot(dx, dy);
          const gain = speed > 14 ? 2.4 : speed > 5 ? 1.7 : 1.15;
          sendCtrl({ type: "mouse_rel", dx: dx * gain, dy: dy * gain });
        } else if (state.touchMode === "direct" && state.zoom > 1.05 && tMoved) {
          // Pan zoomed canvas
          state.panX += dx;
          state.panY += dy;
          applyZoom();
        }
      } else if (touches.length === 2) {
        tMoved = true;
        const curDist = dist(touches[0], touches[1]);
        const ratio = curDist / Math.max(10, pinchStartDist);
        const midX = (touches[0].clientX + touches[1].clientX) / 2;
        const midY = (touches[0].clientY + touches[1].clientY) / 2;

        // If fingers spread/pinch significantly -> zoom; otherwise -> 2-finger scroll
        if (Math.abs(ratio - 1) > 0.14) {
          state.zoom = pinchStartZoom * ratio;
          state.panX += midX - twoPrevX;
          state.panY += midY - twoPrevY;
          applyZoom();
        } else {
          scrollAcc += midY - twoPrevY;
          if (Math.abs(scrollAcc) >= 18) {
            const steps = scrollAcc > 0 ? -1 : 1;
            sendCtrl({ type: "scroll", dx: 0, dy: steps });
            scrollAcc = 0;
          }
        }
        twoPrevX = midX;
        twoPrevY = midY;
      }
    }, { passive: false });

    stage.addEventListener("touchend", (e) => {
      if (e.target.closest(".overlay-card")) return;
      if (!state.portalActive) return;
      clearTimeout(longPressTimer);

      if (e.touches.length === 0) {
        const dt = performance.now() - tStartTime;
        if (!tMoved && !longPressFired && dt < 320) {
          if (tMaxFingers === 2) {
            // 2-finger tap = right click
            sendCtrl({ type: "click_here", button: "right" });
            showRipple(tStartX, tStartY);
          } else if (tMaxFingers === 1) {
            const now = performance.now();
            const isDouble = now - tLastTap < 270;
            tLastTap = now;
            if (state.touchMode === "trackpad") {
              sendCtrl({ type: "click_here", button: "left", double: isDouble });
            } else {
              const { nx, ny } = clientToNorm(tStartX, tStartY);
              sendCtrl({ type: "mouse_click", nx, ny, button: "left", double: isDouble });
              showRipple(tStartX, tStartY);
            }
          }
        }
        tMaxFingers = 0;
      }
    });
  }

  // ---- Chinese Input + Shortcuts + Clipboard ----
  function setupKeyboardDock() {
    const dock = $("kbdDock");
    $("kbdToggleBtn").addEventListener("click", () => {
      const opening = dock.classList.contains("hidden");
      dock.classList.toggle("hidden", !opening);
      $("kbdToggleBtn").classList.toggle("active", opening);
      $("aiOrb").classList.toggle("shifted", opening);
      if (opening) {
        $("aiSheet").classList.add("hidden");
        setTimeout(() => $("cnInput").focus(), 80);
      }
    });

    // Modifier toggles & instant keys
    dock.querySelectorAll(".k-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mod = btn.dataset.mod;
        const key = btn.dataset.key;
        const combo = btn.dataset.combo;
        const click = btn.dataset.click;

        if (mod) {
          if (state.lockedMods.has(mod)) {
            state.lockedMods.delete(mod);
            btn.classList.remove("locked");
          } else {
            state.lockedMods.add(mod);
            btn.classList.add("locked");
          }
          return;
        }
        if (combo) {
          sendCtrl({ type: "hotkey", keys: combo.split(",") });
          return;
        }
        if (click === "right") {
          sendCtrl({ type: "click_here", button: "right" });
          return;
        }
        if (click === "double") {
          sendCtrl({ type: "click_here", button: "left", double: true });
          return;
        }
        if (key) {
          if (state.lockedMods.size > 0) {
            const keys = [...state.lockedMods, key];
            sendCtrl({ type: "hotkey", keys });
            state.lockedMods.clear();
            dock.querySelectorAll(".k-btn.mod").forEach((b) => b.classList.remove("locked"));
          } else {
            sendCtrl({ type: "key_tap", key });
          }
        }
      });
    });

    $("termModeBtn").addEventListener("click", () => {
      state.terminalPaste = !state.terminalPaste;
      $("termModeBtn").classList.toggle("active", state.terminalPaste);
      showToast(state.terminalPaste ? "已切换终端粘贴 (Ctrl+Shift+V)" : "已切换普通粘贴 (Ctrl+V)", 1600);
    });

    async function sendChineseText(pressEnter) {
      const inp = $("cnInput");
      const text = inp.value;
      if (!text) {
        if (pressEnter) sendCtrl({ type: "key_tap", key: "Return" });
        return;
      }
      inp.value = "";
      try {
        await api("/api/clipboard", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            text,
            paste: true,
            terminal: state.terminalPaste,
            press_enter: pressEnter,
          }),
        });
      } catch (e) {
        sendCtrl({ type: "paste_text", text, terminal: state.terminalPaste, press_enter: pressEnter });
      }
    }

    $("cnSendBtn").addEventListener("click", () => sendChineseText(false));
    $("cnSendEnterBtn").addEventListener("click", () => sendChineseText(true));
    $("cnInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        sendChineseText(false);
      }
    });

    $("pullClipBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/clipboard");
        const txt = res.text || "";
        if (!txt) {
          showToast("电脑剪贴板为空", 1500);
          return;
        }
        $("cnInput").value = txt;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(txt).catch(() => {});
        }
        showToast("已拉取电脑剪贴板", 1600);
      } catch (e) {
        showToast(`读取剪贴板失败: ${e.message}`, 2000);
      }
    });
  }

  // ---- AI Feed, Brain Switcher, PTT & Continuous Call (VAD) ----
  const BRAIN_LABELS = { local: "Qwen4", openai: "GPT", gemini: "Gemini", freefall: "FF" };

  function setBrain(b, persist = true) {
    state.brain = b;
    if (persist) {
      try { localStorage.setItem("rec_brain", b); } catch (_) {}
    }
    $("aiOrbTag").textContent = BRAIN_LABELS[b] || b;
    document.querySelectorAll(".brain-tab").forEach((el) => {
      el.classList.toggle("active", el.dataset.brain === b);
    });
  }

  function appendFeed(kind, text, meta = "") {
    const feed = $("aiFeed");
    const empty = feed.querySelector(".feed-empty");
    if (empty) empty.remove();
    const div = document.createElement("div");
    div.className = `msg-card ${kind}`;
    if (meta) {
      const m = document.createElement("div");
      m.className = "msg-meta";
      m.textContent = meta;
      div.appendChild(m);
    }
    const body = document.createElement("div");
    body.textContent = text;
    div.appendChild(body);
    feed.appendChild(div);
    feed.scrollTop = feed.scrollHeight;
  }

  async function submitAiText(text) {
    const t = text.trim();
    if (!t) return;
    stopSpeaking();
    appendFeed("user", t, `指令 · ${BRAIN_LABELS[state.brain] || state.brain}`);
    $("stopAiBtn").classList.remove("hidden");
    try {
      await api("/api/task", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ instruction: t, brain_mode: state.brain, include_screen: true }),
      });
    } catch (e) {
      appendFeed("err", e.message, "错误");
      $("stopAiBtn").classList.add("hidden");
    }
  }

  async function uploadAudioBlob(blob, filename = "voice.webm") {
    if (!blob || blob.size < 400) return;
    showToast("语音识别中…");
    state.framesPaused = true;
    const fd = new FormData();
    fd.append("audio", blob, filename);
    fd.append("brain_mode", state.brain);
    fd.append("auto_run", "true");
    try {
      const res = await api("/api/voice", { method: "POST", body: fd });
      const tr = res.transcript || {};
      const txt = (tr.text || "").trim();
      const intent = (tr.intent || "").trim();
      const ack = (tr.ack || "").trim();
      hideToast();
      if (!txt && !intent) {
        showToast("未识别到有效语音", 1500);
        return;
      }
      const display = (intent && intent !== txt) ? `${txt} → 理解：${intent}` : txt;
      appendFeed("user", display, `${tr.model || "语音"} (${tr.elapsed_ms || 0}ms) · ${BRAIN_LABELS[state.brain]}`);
      if (ack) {
        appendFeed("step", ack, "即时回应");
        speak(ack);
      }
      $("stopAiBtn").classList.remove("hidden");
    } catch (e) {
      hideToast();
      appendFeed("err", e.message, "识别失败");
    } finally {
      state.framesPaused = false;
    }
  }

  function ensureMicAllowed() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      if (location.protocol !== "https:" && !isLoopback) {
        const lanHttps = `https://${location.hostname}:8771`;
        const hint = `浏览器禁止在 http:// 下调用麦克风。请改打开局域网 HTTPS：${lanHttps}（点一次「高级 → 继续访问」即可极速直连并解锁麦克风），或直接使用手机输入法语音打字。`;
        appendFeed("err", hint, "需切换 HTTPS");
        showToast(`请改打开 ${lanHttps} 解锁局域网麦克风`, 3600);
      } else {
        appendFeed("err", "当前浏览器不支持麦克风录音", "麦克风受限");
      }
      return false;
    }
    return true;
  }

  async function startPTT() {
    if (state.recording) return;
    if (!ensureMicAllowed()) return;
    stopSpeaking();
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      let mr;
      try {
        mr = new MediaRecorder(stream, { audioBitsPerSecond: 24000 });
      } catch (_) {
        mr = new MediaRecorder(stream);
      }
      state.mediaRecorder = mr;
      state.recChunks = [];
      state.recording = true;
      $("pttBtn").classList.add("active");
      $("pttLabel").textContent = "松开发送…";
      $("aiOrb").classList.add("listening");
      showToast("正在听，请说话…");

      mr.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) state.recChunks.push(ev.data);
      };
      mr.onstop = () => {
        stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(state.recChunks, { type: mr.mimeType || "audio/webm" });
        state.recording = false;
        $("pttBtn").classList.remove("active");
        $("pttLabel").textContent = "按住说话";
        $("aiOrb").classList.remove("listening");
        uploadAudioBlob(blob);
      };
      mr.start();
    } catch (e) {
      state.recording = false;
      appendFeed("err", `无法开启麦克风: ${e.message}`, "权限");
    }
  }

  function stopPTT() {
    if (!state.recording || !state.mediaRecorder) return;
    try { state.mediaRecorder.stop(); } catch (_) {}
  }

  // Hands-free Continuous Call Mode (Web Audio VAD + Barge-In)
  async function toggleVAD() {
    if (state.vadEnabled) {
      stopVAD();
      return;
    }
    if (!ensureMicAllowed()) return;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const ctx = new AudioCtx();
      const src = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      src.connect(analyser);

      state.vadEnabled = true;
      state.vadStream = stream;
      state.vadCtx = ctx;
      state.vadAnalyser = analyser;
      state.vadSpeaking = false;
      state.vadSilenceSince = 0;

      $("vadBtn").classList.add("active");
      $("aiOrb").classList.add("vad-on");
      showToast("连续通话已开启，直接说话即可", 2200);

      const buf = new Uint8Array(analyser.fftSize);
      const THRESH = 0.022;
      const SILENCE_MS = 950;

      const tick = () => {
        if (!state.vadEnabled) return;
        analyser.getByteTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i++) {
          const v = (buf[i] - 128) / 128;
          sum += v * v;
        }
        const rms = Math.sqrt(sum / buf.length);
        const now = performance.now();

        if (rms > THRESH) {
          state.vadSilenceSince = 0;
          if (!state.vadSpeaking) {
            state.vadSpeaking = true;
            stopSpeaking(); // Barge-in interrupt TTS immediately
            $("aiOrb").classList.add("listening");
            showToast("检测到说话…");
            state.vadChunks = [];
            let rec;
            try {
              rec = new MediaRecorder(stream, { audioBitsPerSecond: 24000 });
            } catch (_) {
              rec = new MediaRecorder(stream);
            }
            state.vadRecorder = rec;
            rec.ondataavailable = (ev) => {
              if (ev.data && ev.data.size > 0) state.vadChunks.push(ev.data);
            };
            rec.onstop = () => {
              const blob = new Blob(state.vadChunks, { type: rec.mimeType || "audio/webm" });
              $("aiOrb").classList.remove("listening");
              if (blob.size > 1500) uploadAudioBlob(blob);
              else hideToast();
            };
            rec.start();
          }
        } else if (state.vadSpeaking) {
          if (!state.vadSilenceSince) state.vadSilenceSince = now;
          else if (now - state.vadSilenceSince > SILENCE_MS) {
            state.vadSpeaking = false;
            state.vadSilenceSince = 0;
            try { state.vadRecorder && state.vadRecorder.stop(); } catch (_) {}
          }
        }
        state.vadTimer = requestAnimationFrame(tick);
      };
      state.vadTimer = requestAnimationFrame(tick);
    } catch (e) {
      appendFeed("err", `开启连续通话失败: ${e.message}`, "VAD");
    }
  }

  function stopVAD() {
    state.vadEnabled = false;
    cancelAnimationFrame(state.vadTimer);
    try { state.vadRecorder && state.vadRecorder.stop(); } catch (_) {}
    if (state.vadStream) state.vadStream.getTracks().forEach((t) => t.stop());
    if (state.vadCtx) state.vadCtx.close().catch(() => {});
    state.vadStream = null;
    state.vadCtx = null;
    state.vadSpeaking = false;
    $("vadBtn").classList.remove("active");
    $("aiOrb").classList.remove("vad-on", "listening");
    hideToast();
  }

  function setupAiControls() {
    const orb = $("aiOrb");
    const sheet = $("aiSheet");
    let orbHoldTimer = null;
    let orbHolding = false;

    // Tap orb -> toggle AI overlay sheet; Long-press orb -> instant push-to-talk without opening sheet!
    orb.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      orbHolding = false;
      orbHoldTimer = setTimeout(() => {
        orbHolding = true;
        startPTT();
      }, 260);
    });
    const endOrb = () => {
      clearTimeout(orbHoldTimer);
      if (orbHolding) {
        orbHolding = false;
        stopPTT();
      } else {
        const opening = sheet.classList.contains("hidden");
        sheet.classList.toggle("hidden", !opening);
        if (opening) {
          $("kbdDock").classList.add("hidden");
          $("kbdToggleBtn").classList.remove("active");
          orb.classList.remove("shifted");
        }
      }
    };
    orb.addEventListener("pointerup", endOrb);
    orb.addEventListener("pointercancel", () => {
      clearTimeout(orbHoldTimer);
      if (orbHolding) stopPTT();
    });

    $("closeAiBtn").addEventListener("click", () => sheet.classList.add("hidden"));

    document.querySelectorAll(".brain-tab").forEach((btn) => {
      btn.addEventListener("click", () => setBrain(btn.dataset.brain));
    });

    // PTT button inside sheet
    const ptt = $("pttBtn");
    ptt.addEventListener("pointerdown", (e) => { e.preventDefault(); startPTT(); });
    ptt.addEventListener("pointerup", stopPTT);
    ptt.addEventListener("pointercancel", stopPTT);

    $("vadBtn").addEventListener("click", toggleVAD);

    $("aiSendBtn").addEventListener("click", () => {
      const v = $("aiPromptInput").value;
      $("aiPromptInput").value = "";
      submitAiText(v);
    });
    $("aiPromptInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        const v = $("aiPromptInput").value;
        $("aiPromptInput").value = "";
        submitAiText(v);
      }
    });

    $("stopAiBtn").addEventListener("click", async () => {
      await api("/api/task/stop", { method: "POST" }).catch(() => {});
      $("stopAiBtn").classList.add("hidden");
      stopSpeaking();
    });

    $("resetChatBtn").addEventListener("click", async () => {
      await api("/api/chat/reset", { method: "POST" }).catch(() => {});
      $("aiFeed").innerHTML = '<div class="feed-empty muted">已开启新对话，记忆已清空。直接说话或打字即可。</div>';
      showToast("已开启新对话", 1500);
    });
  }

  // ---- Server Events ----
  function handleServerEvent(msg) {
    const t = msg.type;
    if (t === "portal_status" && msg.portal) {
      applyPortalStatus(msg.portal);
    } else if (t === "tunnel_status" && msg.tunnel) {
      applyTunnelStatus(msg.tunnel);
    } else if (t === "step" || t === "task_step") {
      const label = msg.step ? `第${msg.step}步 · ${msg.action || "执行"}` : (msg.action || "步骤");
      appendFeed("step", msg.thought || msg.detail || JSON.stringify(msg.params || {}), label);
    } else if (t === "task_done") {
      $("stopAiBtn").classList.add("hidden");
      const reply = msg.reply || "执行完成";
      appendFeed("", reply, `完成 · ${msg.elapsed_ms ? msg.elapsed_ms + "ms" : ""}`);
      speak(reply);
      showToast(reply.slice(0, 36), 2400);
    } else if (t === "task_error") {
      $("stopAiBtn").classList.add("hidden");
      appendFeed("err", msg.error || "执行失败", "错误");
    } else if (t === "task_stopped") {
      $("stopAiBtn").classList.add("hidden");
      appendFeed("step", "任务已停止", "系统");
    } else if (t === "confirm_required") {
      state.pendingConfirmId = msg.confirm_id;
      $("confirmDesc").textContent = msg.description || "AI 请求执行敏感操作，是否允许？";
      $("confirmModal").classList.remove("hidden");
    }
  }

  function applyPortalStatus(p) {
    const wasActive = state.portalActive;
    state.portalActive = Boolean(p.active);
    state.screenW = p.width || 1920;
    state.screenH = p.height || 1080;

    if (!state.mirrorBypass) {
      $("mirrorGuard").classList.remove("hidden");
      $("portalOverlay").classList.add("hidden");
      stopVideoStream();
      return;
    }

    $("mirrorGuard").classList.add("hidden");
    if (state.portalActive) {
      $("portalOverlay").classList.add("hidden");
      if (!wasActive || (!state.wsFrames && !state.wsVideo && $("screenMjpeg").classList.contains("hidden"))) {
        startVideoStream();
      }
    } else {
      stopVideoStream();
      $("portalOverlay").classList.remove("hidden");
      $("portalTitle").textContent = p.state === "authorizing" ? "请在 Ubuntu 桌面点击「共享」" : "屏幕共享未开启";
      $("portalHint").textContent = p.error || "点击下方按钮一键恢复 Wayland 桌面画面与控制";
    }
  }

  function applyTunnelStatus(t) {
    const btn = $("tunnelToggleBtn");
    const row = $("tunnelUrlRow");
    const inp = $("tunnelUrlInput");
    const gBtn = $("guardTunnelBtn");

    if (t && t.active && t.url) {
      btn.textContent = "关闭外网隧道";
      btn.className = "btn-danger small-btn";
      inp.value = t.url;
      row.classList.remove("hidden");
      $("tunnelHint").textContent = "已打通！手机开梯子/5G 均可直接打开上方 HTTPS 网址并开启麦克风";
      if (gBtn) gBtn.textContent = "外网隧道已运行 ✓";
    } else {
      btn.textContent = t && t.state === "starting" ? "启动中…" : "开启外网隧道";
      btn.className = "btn-primary small-btn";
      row.classList.add("hidden");
      $("tunnelHint").textContent = (t && t.error) || "开启后生成全球 HTTPS 地址，5G / 开梯子都能直接控屏并解锁网页麦克风";
      if (gBtn) gBtn.textContent = "开启外网 HTTPS 隧道";
    }
    renderGuardUrls();
  }

  function renderGuardUrls() {
    const st = state.lastStatus;
    if (!st) return;
    const box = $("guardUrls");
    const items = [];
    if (st.tunnel && st.tunnel.active && st.tunnel.url) {
      items.push(["外网 HTTPS（推荐·不冲突梯子）", st.tunnel.url]);
    }
    if (st.network && st.network.lan_url) {
      items.push(["局域网 / 手机热点", st.network.lan_url]);
    }
    if (st.network && st.network.tailscale_url) {
      items.push(["Tailscale 专线", st.network.tailscale_url]);
    }
    box.innerHTML = items.map(([k, v]) =>
      `<div class="guard-url-item"><span>${k}</span><code>${v}</code></div>`
    ).join("");
  }

  async function refreshStatus() {
    const st = await api("/api/status");
    state.lastStatus = st;
    applyPortalStatus(st.portal || {});
    applyTunnelStatus(st.tunnel || {});

    const net = st.network || {};
    $("infoLan").textContent = net.lan_url || "-";
    $("infoTs").textContent = net.tailscale_url || "未开启";
    $("infoLlm").textContent = st.local_llm?.online ? `在线 (${st.config?.local_llm_model || "主大脑"})` : `离线 (${st.local_llm?.error || "请检查URL/Key"})`;
    if ($("infoOcr")) $("infoOcr").textContent = st.local_ocr?.engine || (st.local_ocr?.online ? "就绪" : "未就绪");
    $("infoAsr").textContent = st.asr?.engine || "SenseVoice-Small (内置)";
    if ($("infoGui")) $("infoGui").textContent = st.gui_grounder?.engine || "主大脑兜底";
    if ($("infoTurn")) $("infoTurn").textContent = st.turn_detector?.model || "Silero VAD + Smart Turn v3.2";
    if ($("infoWs")) {
      const ws = st.workspace || {};
      $("infoWs").textContent = `已索引 ${ws.total_indexed_folders || 0} 目录 / ${ws.recent_ide_folders || 0} 个最近项目`;
    }
    $("infoCdp").textContent = st.chrome_cdp?.connected ? `已连接 (${st.chrome_cdp.tab_count} 标签)` : "未启动";

    const cfg = st.config || {};
    $("setLocalUrl").value = cfg.local_llm_base_url || "";
    $("setLocalModel").value = cfg.local_llm_model || "";
    if ($("setLocalKey")) $("setLocalKey").placeholder = cfg.local_llm_configured ? "已配置（留空保持不变）" : "sk-... 或留空";
    if ($("setAsrUrl")) $("setAsrUrl").value = cfg.asr_base_url || "";
    if ($("setAsrModel")) $("setAsrModel").value = cfg.asr_model || "";
    if ($("setAsrKey")) $("setAsrKey").placeholder = cfg.asr_configured ? "已配置（留空保持不变）" : "留空或 sk-...";
    if ($("setAsrGpu")) $("setAsrGpu").checked = cfg.asr_gpu_enabled !== false;
    if ($("setGuiUrl")) $("setGuiUrl").value = cfg.gui_base_url || "";
    if ($("setGuiModel")) $("setGuiModel").value = cfg.gui_model || "MAI-UI-8B";
    if ($("setGuiKey")) $("setGuiKey").placeholder = cfg.gui_configured ? "已配置（留空保持不变）" : "留空或 sk-...";
    if ($("setMaiUi")) $("setMaiUi").checked = cfg.mai_ui_enabled !== false;
    if ($("setWorkspaceRoots")) $("setWorkspaceRoots").value = cfg.workspace_roots || "";
    $("setOpenaiBase").value = cfg.openai_base_url || "https://api.openai.com/v1";
    $("setOpenaiModel").value = cfg.openai_model || "gpt-4o";
    $("setOpenaiKey").placeholder = cfg.openai_configured ? "已配置（留空保持不变）" : "sk-...";
    $("setGeminiModel").value = cfg.gemini_model || "gemini-2.5-flash";
    $("setGeminiKey").placeholder = cfg.gemini_configured ? "已配置（留空保持不变）" : "AIza...";

    // Default to local Qwen4 unless user explicitly switched and saved another brain
    const saved = localStorage.getItem("rec_brain");
    const chosen = saved || "local";
    setBrain(chosen, false);
    const gptTab = document.querySelector('.brain-tab[data-brain="openai"]');
    if (gptTab) {
      gptTab.textContent = cfg.openai_configured ? `GPT (${cfg.openai_model || "已配置"})` : "GPT (未填Key)";
    }
    renderGuardUrls();
  }

  // ---- Top Bar & Settings Bindings ----
  function setupChrome() {
    $("loginBtn").addEventListener("click", doLogin);
    $("tokenInput").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });

    const updateTouchBtn = () => {
      const b = $("touchModeBtn");
      b.textContent = state.touchMode === "trackpad" ? "触控板" : "直点";
      b.classList.toggle("active", state.touchMode === "trackpad");
    };
    updateTouchBtn();
    $("touchModeBtn").addEventListener("click", () => {
      state.touchMode = state.touchMode === "trackpad" ? "direct" : "trackpad";
      updateTouchBtn();
      showToast(state.touchMode === "trackpad" ? "触控板模式：单指移光标，单点左键，双指右键/滚轮" : "直点模式：点哪按哪，长按右键", 2200);
    });

    $("codecChip").addEventListener("click", () => {
      state.videoMode = state.videoMode === "canvas" ? "h264" : "canvas";
      startVideoStream();
      showToast(state.videoMode === "canvas" ? "已切回零黑屏极速帧流 (Canvas)" : "已切换 H264 硬件流 (实验)", 1800);
    });

    // Auto-recover video & control sockets when mobile phone unlocks or switches back to tab
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && state.authenticated) {
        connectControlWS();
        if (state.portalActive && state.mirrorBypass && (!state.wsFrames || state.wsFrames.readyState > 1)) {
          startVideoStream();
        }
      }
    });

    $("zoomResetBtn").addEventListener("click", () => {
      state.zoom = 1;
      applyZoom();
    });

    $("barCollapseBtn").addEventListener("click", () => {
      $("topBar").classList.add("hidden");
      $("barExpandBtn").classList.remove("hidden");
    });
    $("barExpandBtn").addEventListener("click", () => {
      $("barExpandBtn").classList.add("hidden");
      $("topBar").classList.remove("hidden");
    });

    $("fsBtn").addEventListener("click", () => {
      if (!document.fullscreenElement) {
        document.documentElement.requestFullscreen?.().catch(() => {});
      } else {
        document.exitFullscreen?.().catch(() => {});
      }
    });

    $("guardShowBtn").addEventListener("click", () => {
      state.mirrorBypass = true;
      applyPortalStatus(state.lastStatus?.portal || { active: state.portalActive });
    });

    async function toggleTunnel() {
      const active = state.lastStatus?.tunnel?.active;
      $("tunnelToggleBtn").textContent = active ? "关闭中…" : "建立中…";
      try {
        const t = await api(active ? "/api/tunnel/stop" : "/api/tunnel/start", { method: "POST" });
        if (state.lastStatus) state.lastStatus.tunnel = t;
        applyTunnelStatus(t);
      } catch (e) {
        showToast(`隧道操作失败: ${e.message}`, 2400);
      }
    }
    $("tunnelToggleBtn").addEventListener("click", toggleTunnel);
    $("guardTunnelBtn").addEventListener("click", toggleTunnel);

    $("copyTunnelBtn").addEventListener("click", () => {
      const v = $("tunnelUrlInput").value;
      if (v && navigator.clipboard) {
        navigator.clipboard.writeText(v).then(() => showToast("已复制外网 HTTPS 地址", 1600));
      }
    });

    $("startPortalBtn").addEventListener("click", async () => {
      $("portalTitle").textContent = "正在启动屏幕共享…";
      const p = await api("/api/portal/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ force_reprompt: false }) });
      applyPortalStatus(p);
    });

    $("reauthPortalBtn").addEventListener("click", async () => {
      $("settingsModal").classList.add("hidden");
      const p = await api("/api/portal/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ force_reprompt: true }) });
      applyPortalStatus(p);
    });

    $("settingsBtn").addEventListener("click", () => {
      $("settingsMsg").textContent = "";
      $("settingsModal").classList.remove("hidden");
      refreshStatus().catch(() => {});
    });
    $("closeSettingsBtn").addEventListener("click", () => $("settingsModal").classList.add("hidden"));

    $("launchChromeBtn").addEventListener("click", async () => {
      const r = await api("/api/chrome/start", { method: "POST" });
      $("infoCdp").textContent = r.chrome_cdp?.connected ? `已连接 (${r.chrome_cdp.tab_count} 标签)` : "启动中";
    });

    // One-click LLM preset pills (KllmQ / Ollama / LM Studio / DashScope / OpenAI)
    document.querySelectorAll("#llmPresets .preset-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("setLocalUrl").value = btn.dataset.url || "";
        $("setLocalModel").value = btn.dataset.model || "";
        if ($("testLlmMsg")) $("testLlmMsg").textContent = `已填入「${btn.textContent}」模板，请补充 Key（如有）并点「测试连通」`;
      });
    });

    async function runConnTest(target, msgEl, payload) {
      if (!msgEl) return;
      msgEl.style.color = "#94a3b8";
      msgEl.textContent = "正在探测连通性…";
      try {
        const res = await api("/api/settings/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ target, ...payload }),
        });
        msgEl.style.color = res.ok ? "#4ade80" : "#f87171";
        msgEl.textContent = (res.ok ? "✓ " : "✕ ") + (res.detail || (res.ok ? "连通正常" : "连接失败"));
      } catch (e) {
        msgEl.style.color = "#f87171";
        msgEl.textContent = `✕ 测试异常: ${e.message}`;
      }
    }

    if ($("testLlmBtn")) {
      $("testLlmBtn").addEventListener("click", () =>
        runConnTest("llm", $("testLlmMsg"), {
          base_url: $("setLocalUrl").value.trim(),
          api_key: $("setLocalKey") ? $("setLocalKey").value.trim() : "",
          model: $("setLocalModel").value.trim(),
        })
      );
    }
    if ($("testAsrBtn")) {
      $("testAsrBtn").addEventListener("click", () =>
        runConnTest("asr", $("testAsrMsg"), {
          base_url: $("setAsrUrl").value.trim(),
          api_key: $("setAsrKey").value.trim(),
          model: $("setAsrModel").value.trim(),
        })
      );
    }
    if ($("testGuiBtn")) {
      $("testGuiBtn").addEventListener("click", () =>
        runConnTest("gui", $("testGuiMsg"), {
          base_url: $("setGuiUrl").value.trim(),
          api_key: $("setGuiKey").value.trim(),
          model: $("setGuiModel").value.trim(),
        })
      );
    }

    $("saveSettingsBtn").addEventListener("click", async () => {
      const patch = {
        local_llm_base_url: $("setLocalUrl").value.trim(),
        local_llm_model: $("setLocalModel").value.trim(),
        asr_base_url: $("setAsrUrl") ? $("setAsrUrl").value.trim() : "",
        asr_model: $("setAsrModel") ? $("setAsrModel").value.trim() : "",
        asr_gpu_enabled: $("setAsrGpu") ? $("setAsrGpu").checked : true,
        gui_base_url: $("setGuiUrl") ? $("setGuiUrl").value.trim() : "",
        gui_model: $("setGuiModel") ? $("setGuiModel").value.trim() : "MAI-UI-8B",
        mai_ui_enabled: $("setMaiUi") ? $("setMaiUi").checked : true,
        workspace_roots: $("setWorkspaceRoots") ? $("setWorkspaceRoots").value.trim() : "",
        openai_base_url: $("setOpenaiBase").value.trim(),
        openai_model: $("setOpenaiModel").value.trim(),
        gemini_model: $("setGeminiModel").value.trim(),
        default_brain_mode: state.brain,
      };
      if ($("setLocalKey") && $("setLocalKey").value.trim()) patch.local_llm_api_key = $("setLocalKey").value.trim();
      if ($("setAsrKey") && $("setAsrKey").value.trim()) patch.asr_api_key = $("setAsrKey").value.trim();
      if ($("setGuiKey") && $("setGuiKey").value.trim()) patch.gui_api_key = $("setGuiKey").value.trim();
      if ($("setOpenaiKey").value.trim()) patch.openai_api_key = $("setOpenaiKey").value.trim();
      if ($("setGeminiKey").value.trim()) patch.gemini_api_key = $("setGeminiKey").value.trim();
      try {
        await api("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patch),
        });
        if ($("setLocalKey")) $("setLocalKey").value = "";
        if ($("setAsrKey")) $("setAsrKey").value = "";
        if ($("setGuiKey")) $("setGuiKey").value = "";
        $("setOpenaiKey").value = "";
        $("setGeminiKey").value = "";
        $("settingsMsg").textContent = "已保存并立即生效 ✓";
        await refreshStatus();
      } catch (e) {
        $("settingsMsg").textContent = `保存失败: ${e.message}`;
      }
    });

    $("confirmApproveBtn").addEventListener("click", async () => {
      $("confirmModal").classList.add("hidden");
      if (state.pendingConfirmId) {
        await api("/api/task/confirm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_id: state.pendingConfirmId, approved: true }),
        }).catch(() => {});
        state.pendingConfirmId = null;
      }
    });
    $("confirmRejectBtn").addEventListener("click", async () => {
      $("confirmModal").classList.add("hidden");
      if (state.pendingConfirmId) {
        await api("/api/task/confirm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_id: state.pendingConfirmId, approved: false }),
        }).catch(() => {});
        state.pendingConfirmId = null;
      }
    });
  }

  // ---- Boot ----
  async function boot() {
    connectControlWS();
    await refreshStatus();
  }

  async function init() {
    setupChrome();
    setupStageInput();
    setupKeyboardDock();
    setupAiControls();

    try {
      const ck = await fetch("/api/auth/check", { credentials: "same-origin" }).then((r) => r.json());
      if (ck.authenticated) {
        state.authenticated = true;
        await boot();
      } else {
        showAuth(true);
      }
    } catch (_) {
      showAuth(true);
    }
  }

  init();
})();
