# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Qwen4 GPU Operations Console (Windows onedir GUI build).

Using `onedir` (wrapped inside Inno Setup) gives instant <100ms startup for both
the desktop console window AND background `--worker` invocations (keepalive loop,
Task Scheduler `ensure` watchdog, provision pipeline) with zero temp extraction.
"""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve().parent
KA_DIR = ROOT / "keepalive" if (ROOT / "keepalive").exists() else (ROOT / "Qwen4保活")
PV_DIR = ROOT / "colab-gpu-provisioner"
ICON_PATH = ROOT / "packaging" / "app_icon.ico"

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

# Bundle pywebview + WebView2 interop DLLs if installed in the build environment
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
    icon=str(ICON_PATH) if (sys.platform == "win32" and ICON_PATH.exists()) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Qwen4Console",
)
