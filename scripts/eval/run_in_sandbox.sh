#!/usr/bin/env bash
# Run SorDesk AI L4 (25-task SorDesk-CN-Bench) + Phase 2 PTC Showcase (Calculator & Pelican Drawing)
# 100% INSIDE an isolated rootless Podman Xvfb (:99) container — ZERO interference with host desktop!
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SANDBOX_PORT="${SANDBOX_PORT:-8775}"
BRAIN_MODE="${BRAIN_MODE:-local}" # local | openai
SUITE="${1:-all}" # all | l4 | ptc

CHROME_MOUNT=()
if [ -d "/opt/google/chrome" ]; then
  CHROME_MOUNT=(-v "/opt/google/chrome:/opt/google/chrome:ro")
fi

# Pass proxy env ONLY for outbound Cloud LLM calls (localhost inside sandbox bypasses proxy)
PROXY_ENV=()
for v in HTTP_PROXY HTTPS_PROXY http_proxy https_proxy; do
  if [ -n "${!v:-}" ]; then
    PROXY_ENV+=(-e "$v=${!v}")
  fi
done

echo "=== Launching 100% Isolated Rootless Podman Headless Desktop Sandbox (DISPLAY=:99) ==="
podman run --rm \
  --name "sordesk_sandbox_eval_$$" \
  --network=host \
  --shm-size=1g \
  -v "$REPO_ROOT:/workspace:rw" \
  "${CHROME_MOUNT[@]}" \
  "${PROXY_ENV[@]}" \
  -e "PORT=$SANDBOX_PORT" \
  -e "SORDESK_ROOT=/workspace" \
  -e "SORDESK_X11_SANDBOX_DISPLAY=:99" \
  -e "SORDESK_SANDBOX_WIDTH=1280" \
  -e "SORDESK_SANDBOX_HEIGHT=720" \
  sordesk-sandbox:latest \
  bash -lc '
    set -euo pipefail
    git config --global --add safe.directory /workspace || true
    mkdir -p /workspace/data/eval_cache/results

    # Wire isolated Chrome & harmless mock VSCode stub inside container only
    if [ -x /opt/google/chrome/chrome ]; then
      ln -sf /opt/google/chrome/chrome /usr/local/bin/google-chrome
    fi
    cat >/usr/local/bin/code <<"STUB"
#!/usr/bin/env bash
echo "$(date -Iseconds) mock-vscode $*" >> /tmp/sordesk_sandbox_vscode.log
exit 0
STUB
    chmod +x /usr/local/bin/code

    # Start virtual 1280x720 X11 display (:99) + lightweight Openbox WM
    Xvfb :99 -screen 0 1280x720x24 -ac +extension RANDR >/tmp/xvfb.log 2>&1 &
    XVFB_PID=$!
    sleep 0.6
    DISPLAY=:99 openbox >/tmp/openbox.log 2>&1 &
    OB_PID=$!
    sleep 0.4

    # Start SorDesk v4.0.0 Hub bound to isolated SANDBOX_PORT and DISPLAY=:99
    /workspace/target/release/sordesk-hub >/tmp/sordesk_sandbox_hub.log 2>&1 &
    HUB_PID=$!
    cleanup() {
      cp -f /tmp/sordesk_sandbox_hub.log /workspace/data/eval_cache/results/sordesk_sandbox_hub.log 2>/dev/null || true
      kill $HUB_PID $OB_PID $XVFB_PID 2>/dev/null || true
    }
    trap cleanup EXIT

    for _ in $(seq 1 40); do
      if env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY curl -sf "http://127.0.0.1:$PORT/api/status" >/dev/null 2>&1; then
        break
      fi
      sleep 0.3
    done
    env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY curl -s "http://127.0.0.1:$PORT/api/status" | jq "{version, backend: .portal.backend, display: .portal.display, ocr_ready: .ocr.ready, asr_ready: .asr.ready}"

    if [ "'"$SUITE"'" = "l4" ] || [ "'"$SUITE"'" = "all" ]; then
      python3 /workspace/scripts/eval/sordesk_cn_bench_25.py \
        --base-url "http://127.0.0.1:$PORT" \
        --mode "'"$BRAIN_MODE"'" \
        --out "/workspace/data/eval_cache/results/l4_cn_bench_sandbox_'"$BRAIN_MODE"'.json"
    fi

    if [ "'"$SUITE"'" = "ptc" ] || [ "'"$SUITE"'" = "all" ]; then
      python3 /workspace/scripts/eval/sordesk_v4_ptc_bench.py \
        --base-url "http://127.0.0.1:$PORT" \
        --mode "'"$BRAIN_MODE"'" \
        --canvas-out "/workspace/data/eval_cache/results/ptc_pelican_'"$BRAIN_MODE"'.png" \
        --cold-canvas-out "/workspace/data/eval_cache/results/ptc_cold_pelican_'"$BRAIN_MODE"'.png" \
        --out "/workspace/data/eval_cache/results/v4_ptc_showcase_'"$BRAIN_MODE"'.json"
    fi
  '
