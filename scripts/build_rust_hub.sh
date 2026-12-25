#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export PATH="$HOME/.cargo/bin:$PATH"

if ! command -v cargo >/dev/null 2>&1; then
  echo "[SorDesk] Rust toolchain not found. Install via https://rustup.rs" >&2
  exit 1
fi

echo "[SorDesk] Running Rust workspace test suite..."
cargo test --workspace --release

echo "[SorDesk] Building optimized release binary: sordesk-hub..."
cargo build --release --bin sordesk-hub

mkdir -p dist
cp target/release/sordesk-hub dist/sordesk-hub-linux-amd64
ls -lh dist/sordesk-hub-linux-amd64
echo "[SorDesk] Done! Start with: ./dist/sordesk-hub-linux-amd64"
