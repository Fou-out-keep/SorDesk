#!/usr/bin/env bash
set -euo pipefail
TARGET="${1:?Usage: apply_overlay.sh <path-to-rustdesk-repo>}"
DIR="$(cd "$(dirname "$0")" && pwd)"
echo "[1/2] Applying rustdesk-ai.patch to $TARGET ..."
git -C "$TARGET" apply --check "$DIR/rustdesk-ai.patch"
git -C "$TARGET" apply "$DIR/rustdesk-ai.patch"
echo "[2/2] Copying custom AI Kotlin/Dart/Test files ..."
cp -r "$DIR/files/." "$TARGET/"
echo "Done! Overlay applied cleanly."
