#!/usr/bin/env bash
set -euo pipefail

# Build macOS (.dmg installer + .tar.gz upgrade archive) and Linux (.deb + .rpm installers + .tar.gz upgrade archive)
# for Qwen4 GPU Operations Console.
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
  arm64|aarch64)
    ARCH_TAG="arm64"
    DEB_ARCH="arm64"
    RPM_ARCH="aarch64"
    ;;
  x86_64|amd64)
    ARCH_TAG="x86_64"
    DEB_ARCH="amd64"
    RPM_ARCH="x86_64"
    ;;
  *)
    ARCH_TAG="$ARCH_RAW"
    DEB_ARCH="$ARCH_RAW"
    RPM_ARCH="$ARCH_RAW"
    ;;
esac

echo "=== Building Qwen4Console v${VERSION} (${OS_TAG}-${ARCH_TAG}) ==="
rm -rf build dist
mkdir -p build dist/release

# 1. On macOS, generate native multi-resolution .icns icon from packaging/app_icon.png
if [[ "$OS_TAG" == "macos" && -f "packaging/app_icon.png" ]] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  echo "=== Generating macOS AppIcon.icns ==="
  ICONSET_DIR="${REPO_ROOT}/build/AppIcon.iconset"
  rm -rf "$ICONSET_DIR"
  mkdir -p "$ICONSET_DIR"
  for sz in 16 32 64 128 256; do
    sips -z "$sz" "$sz" "packaging/app_icon.png" --out "${ICONSET_DIR}/icon_${sz}x${sz}.png" >/dev/null
  done
  cp "${ICONSET_DIR}/icon_32x32.png" "${ICONSET_DIR}/icon_16x16@2x.png"
  mv "${ICONSET_DIR}/icon_64x64.png" "${ICONSET_DIR}/icon_32x32@2x.png"
  cp "${ICONSET_DIR}/icon_256x256.png" "${ICONSET_DIR}/icon_128x128@2x.png"
  sips -z 512 512 "packaging/app_icon.png" --out "${ICONSET_DIR}/icon_256x256@2x.png" >/dev/null
  sips -z 512 512 "packaging/app_icon.png" --out "${ICONSET_DIR}/icon_512x512.png" >/dev/null
  iconutil -c icns "$ICONSET_DIR" -o "${REPO_ROOT}/build/AppIcon.icns"
  ls -lh "${REPO_ROOT}/build/AppIcon.icns"
fi

# 2. Build PyInstaller bundle (produces dist/Qwen4Console and on macOS also dist/Qwen4Console.app)
python3 -m PyInstaller --clean --noconfirm packaging/qwen4_console.spec

if [[ "$OS_TAG" == "macos" ]]; then
  APP_BUNDLE="${REPO_ROOT}/dist/Qwen4Console.app"
  BIN_PATH="${APP_BUNDLE}/Contents/MacOS/Qwen4Console"
  if [[ ! -x "$BIN_PATH" ]]; then
    echo "ERROR: Built macOS .app executable missing: $BIN_PATH" >&2
    exit 1
  fi

  echo "=== Smoke test macOS .app (--version) ==="
  "$BIN_PATH" --version

  # Ensure ad-hoc signature so macOS Sequoia/Sonoma arm64 runs cleanly after removing quarantine
  if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - "$APP_BUNDLE" || true
  fi

  # 2a. Build macOS drag-to-Applications .dmg installer
  DMG_STAGE="${REPO_ROOT}/dist/dmg_stage"
  rm -rf "$DMG_STAGE"
  mkdir -p "$DMG_STAGE"
  cp -R "$APP_BUNDLE" "$DMG_STAGE/Qwen4Console.app"
  ln -s /Applications "$DMG_STAGE/Applications"
  cat > "$DMG_STAGE/安装与升级说明.txt" <<EOF
Qwen4 GPU 算力控制台 v${VERSION} (macOS ${ARCH_TAG})
===================================================

1. 安装 / 手动升级：
   将 Qwen4Console.app 拖入右侧 Applications（应用程序）文件夹即可。
   所有个人账号、API 密钥与日志均保存在 ~/Library/Application Support/Qwen4Console，
   覆盖升级不会丢失任何配置。

2. 首次启动若提示“无法验证开发者 / 已损坏”：
   打开「终端」执行一次以下命令即可：
   xattr -dr com.apple.quarantine /Applications/Qwen4Console.app

3. 应用内自动升级：
   后续版本发布后，直接在控制台右上角点击「检查更新 → 立即升级」即可自动校验并替换升级。
EOF

  DMG_NAME="Qwen4Console-Setup-v${VERSION}-macos-${ARCH_TAG}.dmg"
  echo "=== Creating macOS DMG installer: ${DMG_NAME} ==="
  hdiutil create \
    -volname "Qwen4Console v${VERSION}" \
    -srcfolder "$DMG_STAGE" \
    -ov \
    -format UDZO \
    "${REPO_ROOT}/dist/release/${DMG_NAME}"

  # 2b. Build macOS portable / in-app auto-upgrade .tar.gz (contains Qwen4Console.app + launcher)
  TAR_STAGE="${REPO_ROOT}/dist/stage_macos"
  rm -rf "$TAR_STAGE"
  mkdir -p "$TAR_STAGE"
  cp -R "$APP_BUNDLE" "$TAR_STAGE/Qwen4Console.app"
  cat > "$TAR_STAGE/start_console.command" <<'EOF'
#!/usr/bin/env bash
cd "$(dirname "$0")"
if [[ -d "./Qwen4Console.app" ]]; then
  exec "./Qwen4Console.app/Contents/MacOS/Qwen4Console" "$@"
fi
exec ./Qwen4Console "$@"
EOF
  chmod +x "$TAR_STAGE/start_console.command"

  ARCHIVE_NAME="Qwen4Console-v${VERSION}-macos-${ARCH_TAG}.tar.gz"
  tar -C "$TAR_STAGE" -czf "${REPO_ROOT}/dist/release/${ARCHIVE_NAME}" Qwen4Console.app start_console.command
  echo "=== Built macOS release packages ==="
  ls -lh "${REPO_ROOT}/dist/release/"
  exit 0
fi

# ==================== Linux (.deb + .rpm + .tar.gz) ====================
BIN_PATH="${REPO_ROOT}/dist/Qwen4Console/Qwen4Console"
if [[ ! -x "$BIN_PATH" ]]; then
  echo "ERROR: Built Linux executable missing: $BIN_PATH" >&2
  exit 1
fi

echo "=== Smoke test Linux binary (--version) ==="
"$BIN_PATH" --version

# Reusable launcher & desktop entry content
make_launcher_script() {
  local target_bin="$1"
  local out_file="$2"
  cat > "$out_file" <<EOF
#!/usr/bin/env bash
set -e
if [[ -z "\${DISPLAY:-}" && -z "\${WAYLAND_DISPLAY:-}" ]]; then
  for arg in "\$@"; do
    case "\$arg" in
      --version|--worker|--help|-h|--web)
        exec "${target_bin}" "\$@"
        ;;
    esac
  done
  exec "${target_bin}" --web --no-browser "\$@"
fi
exec "${target_bin}" "\$@"
EOF
  chmod +x "$out_file"
}

make_desktop_entry() {
  local exec_cmd="$1"
  local icon_ref="$2"
  local out_file="$3"
  cat > "$out_file" <<EOF
[Desktop Entry]
Type=Application
Name=Qwen4 GPU 算力控制台
GenericName=Colab GPU Console
Comment=Multi-account Google Colab GPU provisioner, rolling scheduler & Qwen4 gateway console
Exec=${exec_cmd}
Icon=${icon_ref}
Terminal=false
Categories=Development;Utility;System;
StartupWMClass=Qwen4Console
EOF
}

# 3a. Build Portable + In-App Upgrade .tar.gz (includes user-mode install.sh & uninstall.sh)
STAGE_DIR="${REPO_ROOT}/dist/stage_linux/Qwen4Console"
rm -rf "${REPO_ROOT}/dist/stage_linux"
mkdir -p "$STAGE_DIR"
cp -R "${REPO_ROOT}/dist/Qwen4Console/." "$STAGE_DIR/"
if [[ -f "packaging/app_icon.png" ]]; then
  cp "packaging/app_icon.png" "${STAGE_DIR}/qwen4-console.png"
fi

cat > "${STAGE_DIR}/start_console.sh" <<'EOF'
#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
  for arg in "$@"; do
    case "$arg" in
      --version|--worker|--help|-h|--web)
        exec "${DIR}/Qwen4Console" "$@"
        ;;
    esac
  done
  exec "${DIR}/Qwen4Console" --web --no-browser "$@"
fi
exec "${DIR}/Qwen4Console" "$@"
EOF
chmod +x "${STAGE_DIR}/start_console.sh"

cat > "${STAGE_DIR}/install.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
# Per-user installer (no sudo required). Pass --system with sudo for /opt/qwen4-console.
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${1:-}" == "--system" ]]; then
  INSTALL_DIR="/opt/qwen4-console"
  BIN_LINK="/usr/local/bin/qwen4-console"
  DESKTOP_DIR="/usr/share/applications"
  ICON_DIR="/usr/share/icons/hicolor/256x256/apps"
else
  INSTALL_DIR="${HOME}/.local/opt/Qwen4Console"
  BIN_LINK="${HOME}/.local/bin/qwen4-console"
  DESKTOP_DIR="${HOME}/.local/share/applications"
  ICON_DIR="${HOME}/.local/share/icons/hicolor/256x256/apps"
fi

echo "Installing Qwen4 GPU 算力控制台 to ${INSTALL_DIR}..."
mkdir -p "$(dirname "$INSTALL_DIR")" "$(dirname "$BIN_LINK")" "$DESKTOP_DIR" "$ICON_DIR"
TMP_DIR="${INSTALL_DIR}.new.$$"
rm -rf "$TMP_DIR"
mkdir -p "$TMP_DIR"
cp -R "${SRC_DIR}/." "$TMP_DIR/"
rm -rf "$INSTALL_DIR"
mv "$TMP_DIR" "$INSTALL_DIR"
ln -sf "${INSTALL_DIR}/start_console.sh" "$BIN_LINK"

if [[ -f "${INSTALL_DIR}/qwen4-console.png" ]]; then
  cp "${INSTALL_DIR}/qwen4-console.png" "${ICON_DIR}/qwen4-console.png"
fi
cat > "${DESKTOP_DIR}/qwen4-console.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Qwen4 GPU 算力控制台
Comment=Multi-account Google Colab GPU provisioner & Qwen4 gateway console
Exec=${INSTALL_DIR}/start_console.sh
Icon=qwen4-console
Terminal=false
Categories=Development;Utility;System;
StartupWMClass=Qwen4Console
DESK
chmod +x "${DESKTOP_DIR}/qwen4-console.desktop" || true
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true

echo "Done! Launch via: ${BIN_LINK}"
echo "User data is preserved safely at: \${XDG_DATA_HOME:-\$HOME/.local/share}/Qwen4Console"
EOF
chmod +x "${STAGE_DIR}/install.sh"

cat > "${STAGE_DIR}/uninstall.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
# Removes program binaries and launcher while preserving user data in ~/.local/share/Qwen4Console.
rm -rf "${HOME}/.local/opt/Qwen4Console" \
       "${HOME}/.local/bin/qwen4-console" \
       "${HOME}/.local/share/applications/qwen4-console.desktop" \
       "${HOME}/.local/share/icons/hicolor/256x256/apps/qwen4-console.png"
echo "Uninstalled Qwen4Console (user data preserved in ~/.local/share/Qwen4Console)."
EOF
chmod +x "${STAGE_DIR}/uninstall.sh"

ARCHIVE_NAME="Qwen4Console-v${VERSION}-linux-${ARCH_TAG}.tar.gz"
tar -C "${REPO_ROOT}/dist/stage_linux" -czf "${REPO_ROOT}/dist/release/${ARCHIVE_NAME}" Qwen4Console

# 3b. Build Debian / Ubuntu .deb Installer
if command -v dpkg-deb >/dev/null 2>&1; then
  DEB_ROOT="${REPO_ROOT}/dist/deb_stage"
  rm -rf "$DEB_ROOT"
  mkdir -p \
    "${DEB_ROOT}/DEBIAN" \
    "${DEB_ROOT}/opt/qwen4-console" \
    "${DEB_ROOT}/usr/bin" \
    "${DEB_ROOT}/usr/share/applications" \
    "${DEB_ROOT}/usr/share/icons/hicolor/256x256/apps"

  cp -R "${REPO_ROOT}/dist/Qwen4Console/." "${DEB_ROOT}/opt/qwen4-console/"
  make_launcher_script "/opt/qwen4-console/Qwen4Console" "${DEB_ROOT}/usr/bin/qwen4-console"
  make_desktop_entry "/usr/bin/qwen4-console" "qwen4-console" "${DEB_ROOT}/usr/share/applications/qwen4-console.desktop"
  if [[ -f "packaging/app_icon.png" ]]; then
    cp "packaging/app_icon.png" "${DEB_ROOT}/usr/share/icons/hicolor/256x256/apps/qwen4-console.png"
  fi

  INSTALLED_KB="$(du -sk "${DEB_ROOT}/opt/qwen4-console" | awk '{print $1}')"
  cat > "${DEB_ROOT}/DEBIAN/control" <<EOF
Package: qwen4-console
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${DEB_ARCH}
Installed-Size: ${INSTALLED_KB}
Maintainer: CleoCheng <noreply@users.noreply.github.com>
Homepage: https://github.com/CleoCheng/qwen4-colab-console
Description: Qwen4 GPU Operations Console (Multi-Account Colab GPU & Gateway)
 Desktop & headless Web console for multi-account Google Colab GPU provisioning,
 rolling scheduling, keepalive watchdog, and Qwen4-35B-A3B inference management.
 User data is stored under ~/.local/share/Qwen4Console and preserved on upgrades.
EOF

  cat > "${DEB_ROOT}/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q /usr/share/icons/hicolor >/dev/null 2>&1 || true
exit 0
EOF
  chmod 0755 "${DEB_ROOT}/DEBIAN/postinst"

  DEB_NAME="Qwen4Console-Setup-v${VERSION}-linux-${DEB_ARCH}.deb"
  echo "=== Building Debian/Ubuntu installer: ${DEB_NAME} ==="
  dpkg-deb --build --root-owner-group "$DEB_ROOT" "${REPO_ROOT}/dist/release/${DEB_NAME}"
fi

# 3c. Build RHEL / CentOS / Fedora / Rocky .rpm Installer (if rpmbuild installed)
if command -v rpmbuild >/dev/null 2>&1; then
  RPM_TOP="${REPO_ROOT}/dist/rpmbuild"
  rm -rf "$RPM_TOP"
  mkdir -p "${RPM_TOP}"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}

  RPM_SRC="${RPM_TOP}/SOURCES/qwen4-console-${VERSION}"
  mkdir -p \
    "${RPM_SRC}/opt/qwen4-console" \
    "${RPM_SRC}/usr/bin" \
    "${RPM_SRC}/usr/share/applications" \
    "${RPM_SRC}/usr/share/icons/hicolor/256x256/apps"
  cp -R "${REPO_ROOT}/dist/Qwen4Console/." "${RPM_SRC}/opt/qwen4-console/"
  make_launcher_script "/opt/qwen4-console/Qwen4Console" "${RPM_SRC}/usr/bin/qwen4-console"
  make_desktop_entry "/usr/bin/qwen4-console" "qwen4-console" "${RPM_SRC}/usr/share/applications/qwen4-console.desktop"
  if [[ -f "packaging/app_icon.png" ]]; then
    cp "packaging/app_icon.png" "${RPM_SRC}/usr/share/icons/hicolor/256x256/apps/qwen4-console.png"
  fi

  cat > "${RPM_TOP}/SPECS/qwen4-console.spec" <<EOF
%global debug_package %{nil}
%global __strip /bin/true
%global __brp_check_rpaths %{nil}
%global __os_install_post %{nil}

Name:           qwen4-console
Version:        ${VERSION}
Release:        1
Summary:        Qwen4 GPU Operations Console (Multi-Account Colab GPU & Gateway)
License:        PolyForm-Noncommercial-1.0.0
URL:            https://github.com/CleoCheng/qwen4-colab-console
AutoReqProv:    no

%description
Desktop & headless Web console for multi-account Google Colab GPU provisioning,
rolling scheduling, keepalive watchdog, and Qwen4-35B-A3B inference management.
User data is stored under ~/.local/share/Qwen4Console and preserved on upgrades.

%install
rm -rf %{buildroot}
mkdir -p %{buildroot}
cp -a "${RPM_SRC}/." %{buildroot}/

%files
%defattr(-,root,root,-)
/opt/qwen4-console
/usr/bin/qwen4-console
/usr/share/applications/qwen4-console.desktop
/usr/share/icons/hicolor/256x256/apps/qwen4-console.png

%post
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q /usr/share/icons/hicolor >/dev/null 2>&1 || true
exit 0
EOF

  echo "=== Building RPM installer (${RPM_ARCH}) ==="
  rpmbuild --define "_topdir ${RPM_TOP}" --target "${RPM_ARCH}" -bb "${RPM_TOP}/SPECS/qwen4-console.spec"
  BUILT_RPM="$(find "${RPM_TOP}/RPMS" -name '*.rpm' | head -n 1)"
  if [[ -n "$BUILT_RPM" && -f "$BUILT_RPM" ]]; then
    RPM_NAME="Qwen4Console-Setup-v${VERSION}-linux-${RPM_ARCH}.rpm"
    cp "$BUILT_RPM" "${REPO_ROOT}/dist/release/${RPM_NAME}"
    echo "=== Built ${RPM_NAME} ==="
  fi
fi

echo "=== Built Linux release packages ==="
ls -lh "${REPO_ROOT}/dist/release/"
