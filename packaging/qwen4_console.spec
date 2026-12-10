# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Qwen4 GPU Operations Console (Windows / macOS / Linux).

- Windows: onedir GUI build wrapped inside Inno Setup (.exe) + Portable (.zip)
- macOS:   native .app BUNDLE wrapped inside .dmg installer + .tar.gz upgrade archive
- Linux:   onedir build wrapped inside .deb / .rpm installers + .tar.gz upgrade archive
"""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from app.version import APP_VERSION
except Exception:
    APP_VERSION = "1.2.2"

KA_DIR = ROOT / "keepalive" if (ROOT / "keepalive").exists() else (ROOT / "Qwen4保活")
PV_DIR = ROOT / "colab-gpu-provisioner"
ICON_ICO = ROOT / "packaging" / "app_icon.ico"
ICON_ICNS = ROOT / "build" / "AppIcon.icns"

datas = [
    (str(ROOT / "app" / "ui"), "app/ui"),
]
for fname in ("colab_provisioner.py", "deploy_qwen4.py", "start_sg_tunnel.sh", "sync_ccswitch.py"):
    fpath = PV_DIR / fname
    if fpath.exists():
        datas.append((str(fpath), "colab-gpu-provisioner"))

binaries = []
hiddenimports = [
    "sqlite3",
    "_sqlite3",
    "colab_keepalive",
    "colab_provision",
    "app",
    "app.accounts",
    "app.backend",
    "app.paths",
    "app.scheduler",
    "app.server",
    "app.updater",
    "app.version",
]

# Bundle pywebview + WebView2/Cocoa interop if installed in the build environment
try:
    wv_datas, wv_bins, wv_hidden = collect_all("webview")
    datas += wv_datas
    binaries += wv_bins
    hiddenimports += wv_hidden
except Exception:
    pass

a = Analysis(
    [str(ROOT / "app" / "desktop_app.py")],
    pathex=[str(ROOT), str(KA_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "scipy", "pandas", "PIL"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Qwen4Console",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON_ICO) if (sys.platform == "win32" and ICON_ICO.exists()) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Qwen4Console",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="Qwen4Console.app",
        icon=str(ICON_ICNS) if ICON_ICNS.exists() else None,
        bundle_identifier="io.github.cleocheng.qwen4console",
        info_plist={
            "CFBundleDisplayName": "Qwen4 算力控制台",
            "CFBundleName": "Qwen4Console",
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": APP_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.0",
        },
    )
