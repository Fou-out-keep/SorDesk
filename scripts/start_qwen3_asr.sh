#!/usr/bin/env bash
set -euo pipefail

# Standalone launcher for local Vulkan GPU Qwen3-ASR-1.7B OpenAI-compatible API server.
# Runs independently of recommend-hub (just like KllmQ / Ollama). Configure in RustDesk AI Settings:
#   ASR Base URL: http://127.0.0.1:8006/v1
#   ASR Model:    Qwen3-ASR-1.7B

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${ASR_HOST:-127.0.0.1}"
PORT="${ASR_PORT:-8006}"
MODEL_DIR="${ASR_MODEL_DIR:-$ROOT_DIR/data/models/qwen3-asr-1.7b}"
MODEL_FILE="$MODEL_DIR/Qwen3-ASR-1.7B-Q8_0.gguf"
MMPROJ_FILE="$MODEL_DIR/mmproj-Qwen3-ASR-1.7B-Q8_0.gguf"

SERVER_BIN="${LLAMA_SERVER_BIN:-}"
if [[ -z "$SERVER_BIN" ]]; then
  if [[ -x "$ROOT_DIR/engines/llama-vulkan/llama-server" ]]; then
    SERVER_BIN="$ROOT_DIR/engines/llama-vulkan/llama-server"
  elif command -v llama-server >/dev/null 2>&1; then
    SERVER_BIN="$(command -v llama-server)"
  fi
fi

if [[ -z "$SERVER_BIN" || ! -x "$SERVER_BIN" ]]; then
  echo "[ERROR] llama-server executable not found. Set LLAMA_SERVER_BIN or place it under engines/llama-vulkan/llama-server." >&2
  exit 1
fi

if [[ ! -f "$MODEL_FILE" || ! -f "$MMPROJ_FILE" ]]; then
  echo "[ERROR] Qwen3-ASR-1.7B weights missing under $MODEL_DIR" >&2
  exit 1
fi

export LD_LIBRARY_PATH="$(dirname "$SERVER_BIN"):${LD_LIBRARY_PATH:-}"
exec "$SERVER_BIN" \
  -m "$MODEL_FILE" \
  --mmproj "$MMPROJ_FILE" \
  --alias "Qwen3-ASR-1.7B" \
  --host "$HOST" \
  --port "$PORT" \
  -c 4096 \
  -np 1 \
  -ngl 99 \
  -fa on \
  -t 8
