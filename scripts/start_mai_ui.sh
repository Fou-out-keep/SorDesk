#!/usr/bin/env bash
set -euo pipefail

# Standalone launcher for local Vulkan GPU MAI-UI-8B OpenAI-compatible GUI Grounding server.
# Runs independently of recommend-hub. Configure in RustDesk AI Settings:
#   GUI Base URL: http://127.0.0.1:8007/v1
#   GUI Model:    MAI-UI-8B

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${GUI_HOST:-127.0.0.1}"
PORT="${GUI_PORT:-8007}"
MODEL_DIR="${GUI_MODEL_DIR:-$ROOT_DIR/data/models/mai-ui-8b}"
MODEL_FILE="$MODEL_DIR/MAI-UI-8B.Q4_K_M.gguf"
MMPROJ_FILE="$MODEL_DIR/MAI-UI-8B.mmproj-Q8_0.gguf"
if [[ ! -f "$MMPROJ_FILE" ]]; then
  MMPROJ_FILE="$MODEL_DIR/MAI-UI-8B.mmproj-f16.gguf"
fi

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
  echo "[ERROR] MAI-UI-8B weights missing under $MODEL_DIR" >&2
  exit 1
fi

export LD_LIBRARY_PATH="$(dirname "$SERVER_BIN"):${LD_LIBRARY_PATH:-}"
exec "$SERVER_BIN" \
  -m "$MODEL_FILE" \
  --mmproj "$MMPROJ_FILE" \
  --alias "MAI-UI-8B" \
  --host "$HOST" \
  --port "$PORT" \
  -c 6144 \
  --image-min-tokens 1024 \
  --image-max-tokens 2048 \
  -np 1 \
  -ngl 99 \
  -fa on \
  -t 8
