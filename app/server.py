#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local loopback HTTP API & static UI server for the Qwen4 Desktop Console.

Binds exclusively to 127.0.0.1 and enforces a per-launch random `X-App-Token`
header on all data/config/action/update API endpoints to prevent cross-site
localhost probing.
"""

from __future__ import annotations

import json
import mimetypes
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from app import paths as app_paths
from app.backend import OpsController
from app.version import APP_VERSION

UI_DIR = app_paths.ui_dir()


class ConsoleHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], controller: OpsController, app_token: str) -> None:
        self.controller = controller
        self.app_token = app_token
        super().__init__(server_address, ConsoleRequestHandler)


class ConsoleRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ConsoleHTTPServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _send_json(self, status: int, obj: Any) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _check_token(self) -> bool:
        got = (self.headers.get("X-App-Token") or "").strip()
        return bool(got) and secrets.compare_digest(got, self.server.app_token)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("Payload too large")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON object expected")
        return parsed

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json(200, {"status": "ok", "version": APP_VERSION})
            return

        if path.startswith("/api/"):
            if not self._check_token():
                self._send_json(403, {"ok": False, "error": "Invalid app token"})
                return

        if path == "/api/snapshot":
            self._send_json(200, self.server.controller.get_snapshot())
            return

        if path == "/api/logs":
            source = (qs.get("source") or ["keepalive"])[0]
            account_id = (qs.get("account_id") or [""])[0]
            try:
                lines = int((qs.get("lines") or ["120"])[0])
            except ValueError:
                lines = 120
            self._send_json(200, self.server.controller.get_logs(source, lines, account_id=account_id))
            return

        if path == "/api/config":
            self._send_json(200, self.server.controller.get_config())
            return

        if path == "/api/update/status":
            self._send_json(200, self.server.controller.get_update_status())
            return

        # Static UI assets
        ui_root = app_paths.ui_dir()
        if path in ("/", "/index.html"):
            index_file = ui_root / "index.html"
            if not index_file.exists():
                self._send_json(404, {"error": "UI index.html not found"})
                return
            html = index_file.read_text(encoding="utf-8")
            html = html.replace("__APP_TOKEN__", self.server.app_token)
            html = html.replace("__APP_VERSION__", APP_VERSION)
            self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
            return

        rel = path.lstrip("/")
        if ".." in rel or "\\" in rel:
            self._send_json(403, {"error": "Forbidden"})
            return
        asset = (ui_root / rel).resolve()
        try:
            asset.relative_to(ui_root.resolve())
        except ValueError:
            self._send_json(403, {"error": "Forbidden"})
            return
        if not asset.is_file():
            self._send_json(404, {"error": "Not found"})
            return
        ctype, _ = mimetypes.guess_type(str(asset))
        if asset.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif asset.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif not ctype:
            ctype = "application/octet-stream"
        self._send_bytes(200, ctype, asset.read_bytes())

    def do_POST(self) -> None:
        if not self._check_token():
            self._send_json(403, {"ok": False, "error": "Invalid app token"})
            return

        path = urlsplit(self.path).path
        if path == "/api/config":
            try:
                body = self._read_json_body()
                res = self.server.controller.save_config(body)
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/update/check":
            res = self.server.controller.check_update()
            self._send_json(200 if res.get("ok") else 502, res)
            return

        if path == "/api/update/install":
            res = self.server.controller.start_update_install()
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/colab/auth/url":
            res = self.server.controller.colab_auth_generate_url()
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/colab/auth/open":
            res = self.server.controller.colab_auth_open_browser()
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/colab/auth/exchange":
            try:
                body = self._read_json_body()
                res = self.server.controller.colab_auth_exchange_code(str(body.get("code") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/colab/auth/logout":
            res = self.server.controller.colab_auth_logout()
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/accounts/bind":
            try:
                body = self._read_json_body()
                res = self.server.controller.accounts_bind(
                    str(body.get("input") or body.get("code") or ""),
                    gpus=str(body.get("gpus") or ""),
                    proxy=str(body.get("proxy") or ""),
                    label=str(body.get("label") or ""),
                )
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/accounts/export":
            try:
                body = self._read_json_body()
                res = self.server.controller.accounts_export_token(str(body.get("account_id") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/accounts/update":
            try:
                body = self._read_json_body()
                res = self.server.controller.accounts_update(str(body.get("account_id") or ""), body)
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/accounts/delete":
            try:
                body = self._read_json_body()
                res = self.server.controller.accounts_delete(str(body.get("account_id") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/rolling/config":
            try:
                body = self._read_json_body()
                res = self.server.controller.rolling_update_config(body)
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/rolling/account":
            try:
                body = self._read_json_body()
                res = self.server.controller.rolling_toggle_account(
                    str(body.get("account_id") or ""),
                    bool(body.get("selected")),
                )
                self._send_json(200 if res.get("ok") else 400, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/api/accounts/action":
            try:
                body = self._read_json_body()
                res = self.server.controller.accounts_action(
                    str(body.get("account_id") or ""),
                    str(body.get("action") or ""),
                )
                self._send_json(200 if res.get("ok", True) else 400, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return

        if path.startswith("/api/action/"):
            action = path[len("/api/action/"):].strip("/")
            try:
                res = self.server.controller.run_action(action)
                self._send_json(200 if res.get("ok", True) else 400, res)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return

        self._send_json(404, {"ok": False, "error": "Unknown endpoint"})


def start_embedded_server(
    controller: OpsController,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    app_token: Optional[str] = None,
) -> tuple[ConsoleHTTPServer, threading.Thread, str, int]:
    token = app_token or secrets.token_hex(24)
    server = ConsoleHTTPServer((host, port), controller=controller, app_token=token)
    actual_port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, name="ops-http", daemon=True)
    thread.start()
    return server, thread, token, actual_port
