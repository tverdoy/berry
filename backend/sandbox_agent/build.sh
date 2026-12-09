#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="${SCRIPT_DIR}/bin"
mkdir -p "${OUT_DIR}"

if [[ -n "${GO:-}" ]]; then
  GO_BIN="${GO}"
elif command -v go >/dev/null 2>&1; then
  GO_BIN="$(command -v go)"
elif [[ -x "/opt/homebrew/bin/go" ]]; then
  GO_BIN="/opt/homebrew/bin/go"
elif [[ -x "/usr/local/go/bin/go" ]]; then
  GO_BIN="/usr/local/go/bin/go"
else
  echo "error: go compiler not found in PATH or standard locations" >&2
  exit 1
fi

cd "${SCRIPT_DIR}"

for arch in amd64 arm64; do
  target="${OUT_DIR}/berry-sandbox-agent-linux-${arch}"
  echo "Building ${target} (CGO_ENABLED=0 GOOS=linux GOARCH=${arch})..."
  CGO_ENABLED=0 GOOS=linux GOARCH="${arch}" "${GO_BIN}" build \
    -trimpath \
    -ldflags="-s -w" \
    -o "${target}" \
    .
  chmod 0755 "${target}"
  ls -lh "${target}"
done

echo "Done: built linux/amd64 and linux/arm64 static binaries in ${OUT_DIR}"
