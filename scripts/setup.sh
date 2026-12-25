#!/usr/bin/env bash
# SorDesk AI v2.9.0 — Pure Rust Environment & Built-in CPU ONNX Models Bootstrap
# Usage:
#   bash scripts/setup.sh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export PATH="$HOME/.cargo/bin:$PATH"
MODELS_DIR="$ROOT_DIR/data/models"
mkdir -p "$MODELS_DIR" "$ROOT_DIR/data/lib" "$ROOT_DIR/bin" "$ROOT_DIR/logs"

echo "[1/3] Checking Rust toolchain..."
if ! command -v cargo >/dev/null 2>&1; then
  echo "Rust toolchain not found. Install via: curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh" >&2
  exit 1
fi

echo "[2/3] Verifying built-in 270 MB CPU ONNX base models (PP-OCRv6 / SenseVoice / Smart Turn v3.2)..."
for req in \
  "$MODELS_DIR/ppocr-v6/PP-OCRv6_det_small.onnx" \
  "$MODELS_DIR/ppocr-v6/PP-OCRv6_rec_small.onnx" \
  "$MODELS_DIR/smart-turn-v3/silero_vad.onnx" \
  "$MODELS_DIR/smart-turn-v3/smart-turn-v3.2-cpu.onnx" \
  "$MODELS_DIR/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/model.int8.onnx"; do
  if [ -f "$req" ]; then
    echo "  ✓ $(basename "$req")"
  else
    echo "  ! Missing optional built-in model: $req (download from GitHub Releases or HF mirror)"
  fi
done

echo "[3/3] Building 100% pure-Rust sordesk-hub release binary..."
cargo build --release --bin sordesk-hub
install -m 755 target/release/sordesk-hub bin/sordesk-hub
ls -lh bin/sordesk-hub
echo "✅ Setup complete! Start with: bash scripts/start.sh --bg"
