#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Desktop application & bundled worker entrypoint for Qwen4 GPU Operations Console.

Dual-mode design:
1. Worker subcommand mode (used transparently by PyInstaller builds & Task Scheduler):
     Qwen4Console.exe --worker keepalive <args...>
     Qwen4Console.exe --worker provision <args...>
     Qwen4Console.exe --worker provisioner <args...>
     Qwen4Console.exe --worker sync_ccswitch <args...>
2. Desktop UI mode (default):
   - Native desktop window via `pywebview` (Windows WebView2)
   - Fallback to Edge / Chrome `--app=<url>` desktop window
   - Fallback to default web browser (`--web`)

Closing the desktop window cleanly stops ONLY the local UI server and NEVER
touches any running keepalive, provisioning, deployment, or Colab GPU processes.
"""

from __future__ import annotations

import argparse
import os
import runpy
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import paths as app_paths  # noqa: E402
from app.version import APP_NAME, APP_VERSION  # noqa: E402


def _force_utf8_stdio() -> None:
    """Force UTF-8 on piped stdout/stderr in frozen Windows GUI builds (prevents GBK mojibake)."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _dispatch_worker(worker: str, worker_args: list[str]) -> int:
    _force_utf8_stdio()
    app_paths.ensure_user_data_seeded()
    bundle = app_paths.bundle_root()
    ka_code = bundle / "Qwen4保活"
    if not ka_code.exists():
        ka_code = bundle / "keepalive"
    if str(ka_code) not in sys.path:
        sys.path.insert(0, str(ka_code))

    if worker == "keepalive":
        import colab_keepalive as ka

        sys.argv = ["colab_keepalive.py"] + worker_args
        ka.main()
        return 0

    if worker == "provision":
        import colab_provision as pv

        sys.argv = ["colab_provision.py"] + worker_args
        pv.main()
        return 0

    if worker == "provisioner":
        pv_dir = app_paths.provisioner_dir()
        script = pv_dir / "colab_provisioner.py"
        if not script.exists():
            script = bundle / "colab-gpu-provisioner" / "colab_provisioner.py"
        sys.argv = [str(script)] + worker_args
        runpy.run_path(str(script), run_name="__main__")
        return 0

    if worker == "sync_ccswitch":
        pv_dir = app_paths.provisioner_dir()
        script = pv_dir / "sync_ccswitch.py"
        if not script.exists():
            script = bundle / "colab-gpu-provisioner" / "sync_ccswitch.py"
        sys.argv = [str(script)] + worker_args
        runpy.run_path(str(script), run_name="__main__")
        return 0

    print(f"Unknown worker: {worker}", file=sys.stderr)
    return 2


def _find_chromium_app_browser() -> str | None:
    if os.name == "nt":
        candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:
        candidates = []
    for path in candidates:
        if Path(path).exists():
            return path
    for name in ("msedge", "microsoft-edge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def main() -> int:
    # Fast-path worker dispatch BEFORE argparse so worker flags pass through untouched.
    # Catch all exceptions here so headless `--worker` invocations NEVER trigger a
    # PyInstaller `--windowed` Win32 popup dialog on error.
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        try:
            return _dispatch_worker(sys.argv[2], sys.argv[3:])
        except SystemExit as exc:
            code = exc.code
            return code if isinstance(code, int) else (1 if code else 0)
        except Exception:
            import traceback

            traceback.print_exc(file=sys.stderr)
            return 1

    parser = argparse.ArgumentParser(description=f"{APP_NAME} v{APP_VERSION}")
    parser.add_argument("--port", type=int, default=0, help="Local loopback port (0 = ephemeral)")
    parser.add_argument("--web", action="store_true", help="Run as local web server without pywebview")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser in --web mode")
    parser.add_argument("--width", type=int, default=1340)
    parser.add_argument("--height", type=int, default=860)
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    args = parser.parse_args()

    if args.version:
        print(f"{APP_NAME} v{APP_VERSION}")
        return 0

    from app.backend import OpsController
    from app.server import start_embedded_server

    window_ref: list = []

    def _request_exit() -> None:
        try:
            if window_ref and window_ref[0] is not None:
                window_ref[0].destroy()
                return
        except Exception:
            pass
        os._exit(0)

    controller = OpsController(start_pollers=True, on_request_exit=_request_exit)
    controller.resume_post_upgrade_workers()
    server, _thread, _token, port = start_embedded_server(controller, host="127.0.0.1", port=args.port)
    url = f"http://127.0.0.1:{port}/"
    title = f"{APP_NAME} v{APP_VERSION}"

    try:
        if not args.web:
            try:
                import webview  # type: ignore

                win = webview.create_window(
                    title=title,
                    url=url,
                    width=args.width,
                    height=args.height,
                    min_size=(1020, 680),
                    background_color="#0b1120",
                )
                window_ref.append(win)
                webview.start(debug=False)
                return 0
            except Exception:
                pass

            # Fallback to Edge/Chrome --app desktop window
            browser = _find_chromium_app_browser()
            if browser:
                profile_dir = app_paths.app_profile_dir()
                profile_dir.mkdir(parents=True, exist_ok=True)
                proc = subprocess.Popen(
                    [
                        browser,
                        f"--app={url}",
                        f"--window-size={args.width},{args.height}",
                        f"--user-data-dir={profile_dir}",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                proc.wait()
                return 0

        print(f"{title} 已启动: {url}", flush=True)
        print("按 Ctrl+C 退出控制台（不会影响任何后台保活或抢占任务）。", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        controller.stop()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
