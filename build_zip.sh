#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAW_OUT_ZIP="${1:-$ROOT_DIR/function.zip}"
if [[ "$RAW_OUT_ZIP" = /* ]]; then
  OUT_ZIP="$RAW_OUT_ZIP"
else
  OUT_ZIP="$PWD/$RAW_OUT_ZIP"
fi
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

python3 -m pip install \
  --platform manylinux2014_x86_64 \
  --platform manylinux_2_17_x86_64 \
  --platform manylinux_2_28_x86_64 \
  --platform manylinux_2_34_x86_64 \
  --implementation cp \
  --python-version 3.13 \
  --only-binary=:all: \
  --upgrade \
  --no-cache-dir \
  --target "$BUILD_DIR" \
  -r "$ROOT_DIR/requirements.txt"

cp "$ROOT_DIR/app.py" "$ROOT_DIR/payload.json" "$BUILD_DIR/"
find "$BUILD_DIR" -type d -name "__pycache__" -exec rm -rf {} +
find "$BUILD_DIR" -type f -name "*.pyc" -delete

rm -f "$OUT_ZIP"
(cd "$BUILD_DIR" && zip -qr "$OUT_ZIP" .)
ls -lh "$OUT_ZIP"
