#!/usr/bin/env bash
# Recommend v2.3 — One-Command Environment & Built-in Base Models Bootstrap
# Usage:
#   bash scripts/setup.sh                  # Install venv + RapidOCR + 240MB CPU base models (VAD + Smart Turn + SenseVoice)
#   bash scripts/setup.sh --with-gpu-asr   # Also download optional standalone GPU Qwen3-ASR-1.7B (Q8_0, ~2.4GB)
#   HF_ENDPOINT=https://huggingface.co bash scripts/setup.sh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

WITH_GPU_ASR=0
for arg in "$@"; do
  case "$arg" in
    --with-gpu-asr) WITH_GPU_ASR=1 ;;
    -h|--help)
      echo "用法: bash scripts/setup.sh [--with-gpu-asr]"
      echo "  默认安装 Python 虚拟环境、内置 RapidOCR (15MB) 与 240MB 纯 CPU 基础底座模型 (VAD + Smart Turn + SenseVoice)。"
      echo "  --with-gpu-asr  额外下载 Vulkan GPU 版 Qwen3-ASR-1.7B (约 2.4GB，高配显卡推荐)。"
      exit 0
      ;;
  esac
done

HF_MIRROR="${HF_ENDPOINT:-https://huggingface.co}"
HF_MIRROR="${HF_MIRROR%/}"

echo "============================================================"
echo "  Recommend v2.3 — 主机端环境与内置基础底座一键部署"
echo "============================================================"

# 1. Check basic system tools
for cmd in python3 curl tar; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "[错误] 缺少系统命令: $cmd，请先安装后重试。"
    exit 1
  fi
done
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "[提示] 未检测到 ffmpeg（处理手机 .m4a 录音需要），建议执行: sudo apt-get install -y ffmpeg"
fi

# 2. Setup Python venv & dependencies (includes built-in RapidOCR PP-OCRv4 ~15MB)
if [ ! -x "$ROOT_DIR/.venv/bin/python" ]; then
  echo "[1/4] 创建 Python 虚拟环境 (.venv)..."
  python3 -m venv "$ROOT_DIR/.venv"
else
  echo "[1/4] 复用已有 Python 虚拟环境 (.venv)"
fi

echo "[2/4] 安装 Python 依赖 (含内置零依赖 RapidOCR)..."
"$ROOT_DIR/.venv/bin/pip" install -q --upgrade pip
"$ROOT_DIR/.venv/bin/pip" install -q -r "$ROOT_DIR/requirements.txt"

# 3. Download built-in CPU base models (~270MB total, 100% idempotent)
mkdir -p "$ROOT_DIR/data/models/smart-turn-v3" "$ROOT_DIR/data/models/sensevoice" "$ROOT_DIR/data/models/ppocr-v6" "$ROOT_DIR/logs"

download_file() {
  local url="$1"
  local dest="$2"
  if [ -s "$dest" ]; then
    echo "      ✓ 已存在，跳过: $(basename "$dest")"
    return 0
  fi
  echo "      ↓ 下载 $(basename "$dest") ..."
  local tmp="${dest}.part"
  curl -fL --retry 3 --connect-timeout 15 -o "$tmp" "$url"
  mv -f "$tmp" "$dest"
}

echo "[3/4] 校验并准备内置 CPU 基础底座模型 (~270 MB: VAD + Smart Turn + SenseVoice + PP-OCRv6 Small)..."
download_file \
  "https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx" \
  "$ROOT_DIR/data/models/smart-turn-v3/silero_vad.onnx"

download_file \
  "${HF_MIRROR}/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx" \
  "$ROOT_DIR/data/models/smart-turn-v3/smart-turn-v3.2-cpu.onnx"

download_file \
  "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/det/PP-OCRv6_det_small.onnx" \
  "$ROOT_DIR/data/models/ppocr-v6/PP-OCRv6_det_small.onnx"

download_file \
  "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/rec/PP-OCRv6_rec_small.onnx" \
  "$ROOT_DIR/data/models/ppocr-v6/PP-OCRv6_rec_small.onnx"

SV_DIR="$ROOT_DIR/data/models/sensevoice/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
if [ -s "$SV_DIR/model.int8.onnx" ] && [ -s "$SV_DIR/tokens.txt" ]; then
  echo "      ✓ 已存在，跳过: SenseVoice-Small (229 MB)"
else
  SV_TBZ="$ROOT_DIR/data/models/sensevoice/sensevoice.tar.bz2"
  download_file \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2" \
    "$SV_TBZ"
  echo "      ↳ 解压 SenseVoice-Small..."
  tar -xjf "$SV_TBZ" -C "$ROOT_DIR/data/models/sensevoice/"
  rm -f "$SV_TBZ"
fi

if [ "$WITH_GPU_ASR" -eq 1 ]; then
  echo "[可选] 下载 Vulkan GPU 版 Qwen3-ASR-1.7B-Q8_0 (~2.4 GB)..."
  mkdir -p "$ROOT_DIR/data/models/qwen3-asr-1.7b"
  download_file \
    "${HF_MIRROR}/ggml-org/Qwen3-ASR-1.7B-GGUF/resolve/main/Qwen3-ASR-1.7B-Q8_0.gguf" \
    "$ROOT_DIR/data/models/qwen3-asr-1.7b/Qwen3-ASR-1.7B-Q8_0.gguf"
  download_file \
    "${HF_MIRROR}/ggml-org/Qwen3-ASR-1.7B-GGUF/resolve/main/mmproj-Qwen3-ASR-1.7B-Q8_0.gguf" \
    "$ROOT_DIR/data/models/qwen3-asr-1.7b/mmproj-Qwen3-ASR-1.7B-Q8_0.gguf"
fi

# 4. Initialize config.env from template if absent
echo "[4/4] 初始化配置文件..."
if [ ! -f "$ROOT_DIR/config.env" ]; then
  cp "$ROOT_DIR/config.example.env" "$ROOT_DIR/config.env"
  echo "      ✓ 已从 config.example.env 创建 config.env"
else
  echo "      ✓ 保留已有 config.env"
fi

echo ""
echo "✅ 环境与内置底座已全部就绪！下一步："
echo "   1) 安装 dist/ 下的 RustDesk AI Linux 主机包与手机 APK"
echo "   2) 启动后台引擎：bash scripts/start.sh --bg（或直接打开桌面版 RustDesk AI 自动拉起）"
echo "   3) 在电脑端 RustDesk 首页左侧点「AI 控屏 → 模型配置」（或手机连上后点 AI 抽屉顶栏调参图标）填入主大脑 URL/Key 并测试连通"
echo "   4) （可选）若要启用独立本机 GPU 语音模型：bash scripts/start_qwen3_asr.sh 并在配置中填 http://127.0.0.1:8006/v1"
