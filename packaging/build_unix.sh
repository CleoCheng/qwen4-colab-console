#!/usr/bin/env bash
set -euo pipefail

# Build macOS / Linux standalone PyInstaller bundle + launcher scripts for Qwen4 GPU Operations Console.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

VERSION="${1:-}"
if [[ -z "$VERSION" ]]; then
  VERSION="$(python3 -c "import sys; sys.path.insert(0, '.'); from app.version import APP_VERSION; print(APP_VERSION)")"
fi
VERSION="${VERSION#v}"

OS_RAW="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH_RAW="$(uname -m)"
case "$OS_RAW" in
  darwin) OS_TAG="macos" ;;
  linux)  OS_TAG="linux" ;;
  *)      OS_TAG="$OS_RAW" ;;
esac
case "$ARCH_RAW" in
  arm64|aarch64) ARCH_TAG="arm64" ;;
  x86_64|amd64)  ARCH_TAG="x86_64" ;;
  *)             ARCH_TAG="$ARCH_RAW" ;;
esac

echo "=== Building Qwen4Console v${VERSION} (${OS_TAG}-${ARCH_TAG}) ==="
rm -rf build dist
mkdir -p dist/release

python3 -m PyInstaller --clean --noconfirm packaging/qwen4_console.spec

BIN_PATH="${REPO_ROOT}/dist/Qwen4Console/Qwen4Console"
if [[ ! -x "$BIN_PATH" ]]; then
  echo "ERROR: Built executable missing: $BIN_PATH" >&2
  exit 1
fi

echo "=== Smoke test (--version) ==="
"$BIN_PATH" --version

STAGE_DIR="${REPO_ROOT}/dist/stage/Qwen4Console"
rm -rf "${REPO_ROOT}/dist/stage"
mkdir -p "$STAGE_DIR"
cp -R "${REPO_ROOT}/dist/Qwen4Console/." "$STAGE_DIR/"

if [[ "$OS_TAG" == "macos" ]]; then
  cat > "${STAGE_DIR}/start_console.command" <<'EOF'
#!/usr/bin/env bash
cd "$(dirname "$0")"
exec ./Qwen4Console "$@"
EOF
  chmod +x "${STAGE_DIR}/start_console.command"
else
  cat > "${STAGE_DIR}/start_console.sh" <<'EOF'
#!/usr/bin/env bash
cd "$(dirname "$0")"
if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
  exec ./Qwen4Console --web --no-browser "$@"
fi
exec ./Qwen4Console "$@"
EOF
  chmod +x "${STAGE_DIR}/start_console.sh"
fi

ARCHIVE_NAME="Qwen4Console-v${VERSION}-${OS_TAG}-${ARCH_TAG}.tar.gz"
tar -C "${REPO_ROOT}/dist/stage" -czf "${REPO_ROOT}/dist/release/${ARCHIVE_NAME}" Qwen4Console
echo "=== Built ${ARCHIVE_NAME} ==="
ls -lh "${REPO_ROOT}/dist/release/${ARCHIVE_NAME}"
