"""End-to-end integration and unit tests for dreammeet-gateway."""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

GATEWAY_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GATEWAY_DIR))

import dreammeet_gateway as gw  # noqa: E402


class MockModelBackend:
    """Configurable mock LLM backend simulating llama-server / vLLM / Ollama."""

    def __init__(
        self,
        name: str,
        models: list[str],
        *,
        api_key: str = "",
        health_status: int = 200,
        slots_total: int = 4,
        support_slots: bool = True,
        fail_inference_status: int = 0,
        delay_s: float = 0.0,
    ) -> None:
        self.name = name
        self.models = models
        self.api_key = api_key
        self.health_status = health_status
        self.slots_total = slots_total
        self.support_slots = support_slots
        self.fail_inference_status = fail_inference_status
        self.delay_s = delay_s
        self.busy_slots = 0
        self.received_requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self.sse_emit_times: list[float] = []

        backend_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _check_auth(self) -> bool:
                if not backend_ref.api_key:
                    return True
                auth = (self.headers.get("Authorization") or "").strip()
                xkey = (self.headers.get("x-api-key") or "").strip()
                return auth == f"Bearer {backend_ref.api_key}" or xkey == backend_ref.api_key

            def _send_json(self, status: int, obj: Any) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()

            def do_GET(self) -> None:
                if self.path == "/health":
                    if backend_ref.health_status == 200:
                        self._send_json(200, {"status": "ok"})
                    elif backend_ref.health_status == 404:
                        self._send_json(404, {"error": "not found"})
                    else:
                        self._send_json(backend_ref.health_status, {"error": {"message": "Loading model"}})
                    return

                if not self._check_auth():
                    self._send_json(401, {"error": "unauthorized"})
                    return

                if self.path == "/v1/models":
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "data": [{"id": m, "object": "model"} for m in backend_ref.models],
                            "models": [{"name": m, "model": m} for m in backend_ref.models],
                        },
                    )
                    return

                if self.path == "/slots":
                    if not backend_ref.support_slots:
                        self._send_json(404, {"error": "no slots"})
                        return
                    with backend_ref._lock:
                        busy = backend_ref.busy_slots
                    slots = [
                        {"id": i, "is_processing": i < busy}
                        for i in range(backend_ref.slots_total)
                    ]
                    self._send_json(200, slots)
                    return

                if self.path == "/props":
                    if not backend_ref.support_slots:
                        self._send_json(404, {"error": "no props"})
                        return
                    self._send_json(
                        200,
                        {
                            "total_slots": backend_ref.slots_total,
                            "model_path": "/content/models/Qwen4-35B-A3B-Uncensored-Q8_0.gguf",
                            "default_generation_settings": {"n_ctx": 262144},
                            "modalities": {"vision": True, "audio": False},
                        },
                    )
                    return

                self._send_json(404, {"error": "unknown"})

            def do_POST(self) -> None:
                if not self._check_auth():
                    self._send_json(401, {"error": "unauthorized"})
                    return

                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))

                with backend_ref._lock:
                    backend_ref.received_requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "payload": payload,
                        }
                    )

                if backend_ref.fail_inference_status:
                    self._send_json(backend_ref.fail_inference_status, {"error": "simulated backend failure"})
                    return

                with backend_ref._lock:
                    backend_ref.busy_slots += 1
                try:
                    if payload.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        backend_ref.sse_emit_times.clear()
                        for idx in (1, 2, 3):
                            chunk = f'data: {{"backend": "{backend_ref.name}", "idx": {idx}}}\n\n'.encode("utf-8")
                            backend_ref.sse_emit_times.append(time.monotonic())
                            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                            self.wfile.flush()
                            if idx < 3:
                                time.sleep(0.22)
                        done = b"data: [DONE]\n\n"
                        self.wfile.write(f"{len(done):x}\r\n".encode("ascii") + done + b"\r\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                        return

                    if backend_ref.delay_s > 0:
                        time.sleep(backend_ref.delay_s)

                    self._send_json(
                        200,
                        {
                            "id": f"resp-{backend_ref.name}",
                            "backend": backend_ref.name,
                            "path": self.path,
                            "model": payload.get("model"),
                            "choices": [{"message": {"role": "assistant", "content": f"from-{backend_ref.name}"}}],
                        },
                    )
                finally:
                    with backend_ref._lock:
                        backend_ref.busy_slots = max(0, backend_ref.busy_slots - 1)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def start(self) -> "MockModelBackend":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    hdrs = dict(headers or {})
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8") if not isinstance(body, (bytes, str)) else (
            body.encode("utf-8") if isinstance(body, str) else body
        )
        hdrs.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(data.decode("utf-8")) if data else None
        except ValueError:
            parsed = data.decode("utf-8", errors="replace")
        return resp.status, resp_hdrs, parsed
    finally:
        conn.close()


# ---------- UNIT TESTS ----------


def test_parse_proc_net_tcp_lines() -> None:
    v4_sample = [
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode",
        "   0: 0100007F:46A0 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1001        0 12345",  # 127.0.0.1:18080 LISTEN
        "   1: 00000000:46B4 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1001        0 12346",  # 0.0.0.0:18100 LISTEN
        "   2: 0100007F:46B5 0100007F:D431 01 00000000:00000000 00:00000000 00000000  1001        0 12347",  # ESTABLISHED (ignore)
        "   3: 0A00A8C0:46B6 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1001        0 12348",  # 192.168.0.10 (ignore)
    ]
    assert gw.parse_proc_net_tcp_lines(v4_sample, ipv6=False) == {18080, 18100}

    v6_sample = [
        "  sl  local_address                         remote_address                        st",
        "   0: 00000000000000000000000001000000:46B7 00000000000000000000000000000000:0000 0A",  # [::1]:18103
        "   1: 0000000000000000FFFF00000100007F:46B8 00000000000000000000000000000000:0000 0A",  # [::ffff:127.0.0.1]:18104
    ]
    assert gw.parse_proc_net_tcp_lines(v6_sample, ipv6=True) == {18103, 18104}


def test_affinity_key_consistency_across_turns() -> None:
    turn1 = {
        "model": "Qwen4-35B-A3B-Uncensored",
        "messages": [
            {"role": "system", "content": "You are a helpful coding assistant."},
            {"role": "user", "content": "Explain how B-trees work in databases."},
        ],
    }
    turn2 = {
        "model": "Qwen4-35B-A3B-Uncensored",
        "messages": [
            {"role": "system", "content": "You are a helpful coding assistant."},
            {"role": "user", "content": "Explain how B-trees work in databases."},
            {"role": "assistant", "content": "B-trees keep keys sorted..."},
            {"role": "user", "content": "Now compare with LSM-trees."},
        ],
    }
    k1 = gw.compute_affinity_key({}, turn1, "Qwen4-35B-A3B-Uncensored")
    k2 = gw.compute_affinity_key({}, turn2, "Qwen4-35B-A3B-Uncensored")
    assert k1 is not None and k1 == k2

    # Anthropic format consistency across turns
    ant1 = {
        "model": "Qwen4-35B-A3B-Uncensored",
        "system": [{"type": "text", "text": "Act as a reviewer."}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Review this diff."}]}],
    }
    ant2 = {
        "model": "Qwen4-35B-A3B-Uncensored",
        "system": [{"type": "text", "text": "Act as a reviewer."}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Review this diff."}]},
            {"role": "assistant", "content": "Looks clean."},
            {"role": "user", "content": "Check edge cases."},
        ],
    }
    assert gw.compute_affinity_key({}, ant1, "Qwen4-35B-A3B-Uncensored") == gw.compute_affinity_key(
        {}, ant2, "Qwen4-35B-A3B-Uncensored"
    )

    # Explicit header override
    h_k = gw.compute_affinity_key({"x-session-id": "sess-42"}, turn1, "Qwen4-35B-A3B-Uncensored")
    assert h_k != k1


# ---------- LIVE INTEGRATION TESTS ----------


@pytest.fixture()
def live_cluster():
    b_qwen1 = MockModelBackend("qwen-1", ["Qwen4-35B-A3B-Uncensored"], api_key="sk-backend-secret", slots_total=2).start()
    b_qwen2 = MockModelBackend("qwen-2", ["Qwen4-35B-A3B-Uncensored"], api_key="sk-backend-secret", slots_total=2).start()
    b_ds = MockModelBackend(
        "deepseek-ollama",
        ["DeepSeek-R1-32B"],
        api_key="",  # keyless backend
        health_status=404,  # simulates Ollama without /health
        support_slots=False,
    ).start()

    cfg = dict(gw.DEFAULT_CONFIG)
    cfg.update(
        {
            "listen_host": "127.0.0.1",
            "listen_port": 0,
            "discovery_mode": "probe",
            "legacy_ports": [b_qwen1.port, b_qwen2.port, b_ds.port],
            "port_pool_start": 0,
            "port_pool_end": 0,
            "gateway_api_keys": ["sk-gateway-client"],
            "backend_api_keys": ["sk-backend-secret"],
            "probe_interval_s": 60.0,
            "probe_timeout_s": 2.0,
            "unhealthy_threshold": 1,
            "max_failover_attempts": 2,
        }
    )
    server, registry = gw.create_gateway(cfg)
    registry.poll_once()
    gw_port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()

    try:
        yield gw_port, registry, b_qwen1, b_qwen2, b_ds
    finally:
        server.shutdown()
        registry.stop()
        server.server_close()
        b_qwen1.stop()
        b_qwen2.stop()
        b_ds.stop()


def test_discovery_auth_models_cors_and_status(live_cluster) -> None:
    gw_port, _, _, _, _ = live_cluster
    auth = {"Authorization": "Bearer sk-gateway-client"}

    # Public /health
    st, _, body = _http_req(gw_port, "GET", "/health")
    assert st == 200
    assert body["healthy_nodes"] == 3
    assert set(body["models"]) == {"Qwen4-35B-A3B-Uncensored", "DeepSeek-R1-32B"}

    # CORS preflight without auth
    st, hdrs, _ = _http_req(
        gw_port,
        "OPTIONS",
        "/v1/chat/completions",
        headers={"Origin": "https://example.com", "Access-Control-Request-Method": "POST"},
    )
    assert st == 204
    assert hdrs.get("access-control-allow-origin") == "https://example.com"

    # Auth required on /v1/models & /_gateway/status
    st, _, _ = _http_req(gw_port, "GET", "/v1/models")
    assert st == 401
    st, _, _ = _http_req(gw_port, "GET", "/_gateway/status")
    assert st == 401

    # Aggregated /v1/models
    st, _, body = _http_req(gw_port, "GET", "/v1/models", headers=auth)
    assert st == 200
    by_id = {m["id"]: m for m in body["data"]}
    assert by_id["Qwen4-35B-A3B-Uncensored"]["active_backends"] == 2
    assert by_id["DeepSeek-R1-32B"]["active_backends"] == 1
    assert len(body["models"]) == 2

    # /_gateway/status
    st, _, status_obj = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    assert st == 200
    assert status_obj["healthy_nodes"] == 3
    assert len(status_obj["models"]["Qwen4-35B-A3B-Uncensored"]) == 2


def test_multi_model_openai_anthropic_responses_and_key_translation(live_cluster) -> None:
    gw_port, _, b_qwen1, b_qwen2, b_ds = live_cluster

    # 1. Route DeepSeek-R1-32B strictly to keyless backend (gateway strips auth header)
    st, hdrs, body = _http_req(
        gw_port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer sk-gateway-client"},
        body={"model": "DeepSeek-R1-32B", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert st == 200
    assert body["backend"] == "deepseek-ollama"
    assert hdrs["x-dreammeet-backend"] == f"127.0.0.1:{b_ds.port}"
    assert "authorization" not in b_ds.received_requests[-1]["headers"]

    # 2. Anthropic /v1/messages with x-api-key translates to backend key
    st, _, body = _http_req(
        gw_port,
        "POST",
        "/v1/messages",
        headers={"x-api-key": "sk-gateway-client", "anthropic-version": "2023-06-01"},
        body={"model": "Qwen4-35B-A3B-Uncensored", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert st == 200
    assert body["backend"] in ("qwen-1", "qwen-2")


def test_node_meta_telemetry_props_fallback_and_uptime(live_cluster, tmp_path) -> None:
    gw_port, registry, b_qwen1, b_qwen2, _ = live_cluster
    auth = {"Authorization": "Bearer sk-gateway-client"}

    # 1. Even without push metadata, /props fallback populates quant, ctx_per_slot, vision_enabled & connected uptime
    st, _, status_before = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    assert st == 200
    n1 = next(n for n in status_before["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1["runtime"]["quant"] == "Q8_0"
    assert n1["runtime"]["ctx_per_slot"] == 262144
    assert n1["runtime"]["ctx_size"] == 262144 * 2
    assert n1["runtime"]["vision_enabled"] is True
    assert n1["uptime_source"] == "gateway_connected"
    assert n1["uptime_s"] >= 0.0

    # 2. Unauthorized POST /_gateway/node_meta must be rejected
    st_u, _, _ = _http_req(gw_port, "POST", "/_gateway/node_meta", body={"port": b_qwen1.port})
    assert st_u == 401

    # 3. Authorized POST /_gateway/node_meta stores GPU/CPU/RAM/Disk & real started_at uptime
    started_at = time.time() - 3720.0  # 1h 2m ago
    meta_payload = {
        "port": b_qwen1.port,
        "started_at": started_at,
        "hardware": {
            "gpu_name": "NVIDIA RTX PRO 6000 Blackwell Server Edition",
            "vram_total_gib": 95.6,
            "vram_used_gib": 82.7,
            "cpu_model": "Intel(R) Xeon(R) CPU @ 2.20GHz",
            "cpu_cores": 12,
            "ram_total_gib": 176.9,
            "ram_used_gib": 24.5,
            "disk_total_gib": 235.7,
            "disk_free_gib": 140.2,
            "instance_type": "Colab G4",
        },
        "runtime": {
            "kv_type": "q8_0",
            "mtp_enabled": True,
            "cloudflare_url": "https://demo-node.trycloudflare.com",
            "label": "seoul-g4",
            "account": "demo-owner@example.com",
            "balance_cu": 1234.5,
        },
    }
    st_m, _, res_m = _http_req(gw_port, "POST", "/_gateway/node_meta", headers=auth, body=meta_payload)
    assert st_m == 200
    assert res_m["ok"] is True
    assert res_m["node_id"] == f"127.0.0.1:{b_qwen1.port}"

    # Verify status_snapshot reflects merged hardware, runtime, and real started_at uptime (~3720s)
    st2, _, status_after = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    assert st2 == 200
    n1_after = next(n for n in status_after["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1_after["hardware"]["gpu_name"] == "NVIDIA RTX PRO 6000 Blackwell Server Edition"
    assert n1_after["hardware"]["cpu_cores"] == 12
    assert n1_after["hardware"]["ram_total_gib"] == 176.9
    assert n1_after["runtime"]["kv_type"] == "q8_0"
    assert n1_after["runtime"]["mtp_enabled"] is True
    assert n1_after["runtime"]["cloudflare_url"] == "https://demo-node.trycloudflare.com"
    assert n1_after["runtime"]["account"] == "demo-owner@example.com"
    assert n1_after["runtime"]["balance_cu"] == 1234.5
    assert n1_after["uptime_source"] == "started_at"
    assert 3715.0 <= n1_after["uptime_s"] <= 3760.0

    # 4. Partial update preserves earlier fields (e.g. updating vram_used_gib keeps cpu_model & started_at)
    st_p, _, _ = _http_req(
        gw_port,
        "POST",
        "/_gateway/node_meta",
        headers=auth,
        body={"port": b_qwen1.port, "hardware": {"vram_used_gib": 84.1}},
    )
    assert st_p == 200
    st3, _, status_partial = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    n1_p = next(n for n in status_partial["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1_p["hardware"]["vram_used_gib"] == 84.1
    assert n1_p["hardware"]["cpu_model"] == "Intel(R) Xeon(R) CPU @ 2.20GHz"
    assert n1_p["uptime_source"] == "started_at"

    # 5. Account-level live balance update (without port) propagates to matching nodes and survives hardware-only refreshes
    st_bal, _, res_bal = _http_req(
        gw_port,
        "POST",
        "/_gateway/node_meta",
        headers=auth,
        body={
            "account": "DEMO-OWNER@example.com",
            "balance_cu": 2127.92,
            "consumption_rate_hourly": 12.35,
        },
    )
    assert st_bal == 200
    assert res_bal["ok"] is True
    assert f"127.0.0.1:{b_qwen1.port}" in res_bal["meta"]["matched_nodes"]

    # Hardware-only update from VM tunnel must NOT wipe balance_cu / consumption_rate_hourly
    st_hw2, _, _ = _http_req(
        gw_port,
        "POST",
        "/_gateway/node_meta",
        headers=auth,
        body={"port": b_qwen1.port, "hardware": {"vram_used_gib": 85.0}, "runtime": {"account": "demo-owner@example.com"}},
    )
    assert st_hw2 == 200
    st4, _, status_bal = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    n1_b = next(n for n in status_bal["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1_b["hardware"]["vram_used_gib"] == 85.0
    assert n1_b["runtime"]["balance_cu"] == 2127.92
    assert n1_b["runtime"]["consumption_rate_hourly"] == 12.35
    assert n1_b["runtime"]["balance_updated_at"] > 0

    # 6. Persistence via meta_state_file across registry restart (including account balances)
    meta_file = tmp_path / "node_meta.json"
    cfg_p = dict(gw.DEFAULT_CONFIG)
    cfg_p["meta_state_file"] = str(meta_file)
    reg_a = gw.BackendRegistry(cfg_p)
    reg_a.update_node_meta({"port": 18199, "hardware": {"gpu_name": "H100"}, "runtime": {"account": "owner@example.com"}, "started_at": started_at})
    reg_a.update_node_meta({"account": "owner@example.com", "balance_cu": 999.5, "consumption_rate_hourly": 10.0})
    assert meta_file.exists()
    reg_b = gw.BackendRegistry(cfg_p)
    assert reg_b._meta_store["127.0.0.1:18199"]["hardware"]["gpu_name"] == "H100"
    assert reg_b._account_balances["owner@example.com"]["balance_cu"] == 999.5
    target = b_qwen1 if body["backend"] == "qwen-1" else b_qwen2
    assert target.received_requests[-1]["headers"]["x-api-key"] == "sk-backend-secret"

    # 3. OpenAI /v1/responses
    st, _, body = _http_req(
        gw_port,
        "POST",
        "/v1/responses",
        headers={"Authorization": "Bearer sk-gateway-client"},
        body={"model": "Qwen4-35B-A3B-Uncensored", "input": "ping"},
    )
    assert st == 200
    assert body["path"] == "/v1/responses"

    # 4. Unknown model returns 404 with available list
    st, _, body = _http_req(
        gw_port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer sk-gateway-client"},
        body={"model": "NonExistent-Model", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert st == 404
    assert "NonExistent-Model" in body["error"]["message"]


def test_prefix_cache_affinity_and_load_overflow(live_cluster) -> None:
    gw_port, _, b_qwen1, b_qwen2, _ = live_cluster
    auth = {"Authorization": "Bearer sk-gateway-client"}

    # Turn 1 establishes sticky backend
    st1, h1, body1 = _http_req(
        gw_port,
        "POST",
        "/v1/chat/completions",
        headers=auth,
        body={
            "model": "Qwen4-35B-A3B-Uncensored",
            "messages": [
                {"role": "system", "content": "Long reusable prefix."},
                {"role": "user", "content": "Question one."},
            ],
        },
    )
    assert st1 == 200
    sticky_backend = body1["backend"]
    sticky_addr = h1["x-dreammeet-backend"]

    # Turn 2 & Turn 3 must stick to the exact same backend via prefix affinity
    for q in ("Follow-up two.", "Follow-up three."):
        st, hdrs, body = _http_req(
            gw_port,
            "POST",
            "/v1/chat/completions",
            headers=auth,
            body={
                "model": "Qwen4-35B-A3B-Uncensored",
                "messages": [
                    {"role": "system", "content": "Long reusable prefix."},
                    {"role": "user", "content": "Question one."},
                    {"role": "assistant", "content": "Answer one."},
                    {"role": "user", "content": q},
                ],
            },
        )
        assert st == 200
        assert body["backend"] == sticky_backend
        assert hdrs["x-dreammeet-backend"] == sticky_addr
        assert hdrs["x-dreammeet-routing"] == "affinity"

    # Now saturate the sticky backend (slots_total=2) with 2 slow concurrent requests,
    # and confirm a 3rd concurrent request overflows to the OTHER healthy backend!
    sticky_obj = b_qwen1 if sticky_backend == "qwen-1" else b_qwen2
    other_name = "qwen-2" if sticky_backend == "qwen-1" else "qwen-1"
    sticky_obj.delay_s = 0.6
    try:
        def _send_sticky(tag: str):
            return _http_req(
                gw_port,
                "POST",
                "/v1/chat/completions",
                headers=auth,
                body={
                    "model": "Qwen4-35B-A3B-Uncensored",
                    "messages": [
                        {"role": "system", "content": "Long reusable prefix."},
                        {"role": "user", "content": "Question one."},
                        {"role": "user", "content": tag},
                    ],
                },
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            f1 = ex.submit(_send_sticky, "slow-1")
            time.sleep(0.08)
            f2 = ex.submit(_send_sticky, "slow-2")
            time.sleep(0.08)
            f3 = ex.submit(_send_sticky, "overflow-3")
            results = [f.result() for f in (f1, f2, f3)]
        backends_used = [r[2]["backend"] for r in results]
        assert other_name in backends_used, f"Expected overflow to {other_name}, got {backends_used}"
    finally:
        sticky_obj.delay_s = 0.0


def test_zero_buffering_sse_streaming(live_cluster) -> None:
    gw_port, _, b_qwen1, b_qwen2, _ = live_cluster
    conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
    payload = json.dumps(
        {
            "model": "Qwen4-35B-A3B-Uncensored",
            "stream": True,
            "messages": [{"role": "user", "content": "stream test"}],
        }
    ).encode("utf-8")
    try:
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=payload,
            headers={"Authorization": "Bearer sk-gateway-client", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "").lower()
        assert resp.getheader("X-Accel-Buffering") == "no"
        backend_hdr = resp.getheader("X-Dreammeet-Backend") or ""
        backend_obj = b_qwen1 if str(b_qwen1.port) in backend_hdr else b_qwen2

        received_events: list[tuple[float, str]] = []
        buf = b""
        while True:
            piece = resp.read1(1024)
            if not piece:
                break
            now = time.monotonic()
            buf += piece
            while b"\n\n" in buf:
                ev, buf = buf.split(b"\n\n", 1)
                received_events.append((now, ev.decode("utf-8")))

        assert len(received_events) == 4  # 3 data chunks + [DONE]
        assert "[DONE]" in received_events[-1][1]
        # Prove zero-buffering: first chunk reached client BEFORE backend even emitted chunk #3!
        first_recv_ts = received_events[0][0]
        third_emit_ts = backend_obj.sse_emit_times[2]
        assert first_recv_ts < third_emit_ts, (
            f"Streaming appeared buffered: first_recv={first_recv_ts:.3f} >= third_emit={third_emit_ts:.3f}"
        )
    finally:
        conn.close()


def test_pre_stream_failover_and_chunked_request_body(live_cluster) -> None:
    gw_port, registry, b_qwen1, b_qwen2, _ = live_cluster
    auth = {"Authorization": "Bearer sk-gateway-client"}

    # Force qwen-1 to fail with 503 on inference; gateway must seamlessly fail over to qwen-2
    b_qwen1.fail_inference_status = 503
    try:
        for i in range(4):
            st, hdrs, body = _http_req(
                gw_port,
                "POST",
                "/v1/chat/completions",
                headers={**auth, "X-Session-Id": f"failover-{i}"},
                body={"model": "Qwen4-35B-A3B-Uncensored", "messages": [{"role": "user", "content": f"msg {i}"}]},
            )
            assert st == 200
            assert body["backend"] == "qwen-2"
    finally:
        b_qwen1.fail_inference_status = 0
        registry.poll_once()

    # Chunked request body forwarding
    body_bytes = json.dumps(
        {"model": "DeepSeek-R1-32B", "messages": [{"role": "user", "content": "chunked-req"}]}
    ).encode("utf-8")
    p1, p2 = body_bytes[:20], body_bytes[20:]
    raw_chunked = (
        f"{len(p1):x}\r\n".encode("ascii")
        + p1
        + b"\r\n"
        + f"{len(p2):x}\r\n".encode("ascii")
        + p2
        + b"\r\n0\r\n\r\n"
    )
    conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
    try:
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=raw_chunked,
            headers={
                "Authorization": "Bearer sk-gateway-client",
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
            },
        )
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert data["backend"] == "deepseek-ollama"
    finally:
        conn.close()


def test_connection_close_and_accept_encoding_identity(live_cluster) -> None:
    gw_port, _, _, _, b_ds = live_cluster
    st, hdrs, body = _http_req(
        gw_port,
        "POST",
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer sk-gateway-client",
            "Accept-Encoding": "zstd, br, gzip, deflate",
        },
        body={"model": "DeepSeek-R1-32B", "messages": [{"role": "user", "content": "enc-check"}]},
    )
    assert st == 200
    assert body["backend"] == "deepseek-ollama"
    assert hdrs.get("connection", "").lower() == "close"
    assert b_ds.received_requests[-1]["headers"].get("accept-encoding") == "identity"


def test_truncated_request_body_rejected_without_forwarding(live_cluster) -> None:
    gw_port, _, _, _, b_ds = live_cluster
    before_cnt = len(b_ds.received_requests)

    raw_req = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: gateway.example.com\r\n"
        b"Authorization: Bearer sk-gateway-client\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: 500\r\n"
        b"\r\n"
        b'{"model":"DeepSeek-R1-32B","messages":[{"role":"user"'
    )
    with socket.create_connection(("127.0.0.1", gw_port), timeout=5) as sock:
        sock.sendall(raw_req)
        sock.shutdown(socket.SHUT_WR)
        resp_raw = sock.recv(4096)

    assert b"408" in resp_raw
    # Backend must never have received truncated JSON!
    assert len(b_ds.received_requests) == before_cnt


def test_mid_stream_client_disconnect_keeps_backend_healthy(live_cluster) -> None:
    gw_port, registry, _, _, _ = live_cluster
    payload = json.dumps(
        {
            "model": "Qwen4-35B-A3B-Uncensored",
            "stream": True,
            "messages": [{"role": "user", "content": "disconnect mid-stream"}],
        }
    ).encode("utf-8")
    raw_req = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: gateway.example.com\r\n"
        b"Authorization: Bearer sk-gateway-client\r\n"
        b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
        + payload
    )
    with socket.create_connection(("127.0.0.1", gw_port), timeout=5) as sock:
        sock.sendall(raw_req)
        first = sock.recv(1024)
        assert b"200 OK" in first
    # Wait briefly for gateway thread to observe downstream disconnect and release slot
    time.sleep(0.35)
    assert len(registry.healthy_nodes()) == 3
    st, _, body = _http_req(
        gw_port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer sk-gateway-client"},
        body={"model": "Qwen4-35B-A3B-Uncensored", "messages": [{"role": "user", "content": "after disconnect"}]},
    )
    assert st == 200
    assert body["backend"] in ("qwen-1", "qwen-2")


def test_node_meta_telemetry_props_fallback_and_uptime(live_cluster, tmp_path) -> None:
    gw_port, registry, b_qwen1, b_qwen2, _ = live_cluster
    auth = {"Authorization": "Bearer sk-gateway-client"}

    # 1. Even without push metadata, /props fallback populates quant, ctx_per_slot, vision_enabled & connected uptime
    st, _, status_before = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    assert st == 200
    n1 = next(n for n in status_before["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1["runtime"]["quant"] == "Q8_0"
    assert n1["runtime"]["ctx_per_slot"] == 262144
    assert n1["runtime"]["ctx_size"] == 262144 * 2
    assert n1["runtime"]["vision_enabled"] is True
    assert n1["uptime_source"] == "gateway_connected"
    assert n1["uptime_s"] >= 0.0

    # 2. Unauthorized POST /_gateway/node_meta must be rejected
    st_u, _, _ = _http_req(gw_port, "POST", "/_gateway/node_meta", body={"port": b_qwen1.port})
    assert st_u == 401

    # 3. Authorized POST /_gateway/node_meta stores GPU/CPU/RAM/Disk & real started_at uptime
    started_at = time.time() - 3720.0  # 1h 2m ago
    meta_payload = {
        "port": b_qwen1.port,
        "started_at": started_at,
        "hardware": {
            "gpu_name": "NVIDIA RTX PRO 6000 Blackwell Server Edition",
            "vram_total_gib": 95.6,
            "vram_used_gib": 82.7,
            "cpu_model": "Intel(R) Xeon(R) CPU @ 2.20GHz",
            "cpu_cores": 12,
            "ram_total_gib": 176.9,
            "ram_used_gib": 24.5,
            "disk_total_gib": 235.7,
            "disk_free_gib": 140.2,
            "instance_type": "Colab G4",
        },
        "runtime": {
            "kv_type": "q8_0",
            "mtp_enabled": True,
            "cloudflare_url": "https://demo-node.trycloudflare.com",
            "label": "seoul-g4",
            "account": "demo-owner@example.com",
            "balance_cu": 1234.5,
        },
    }
    st_m, _, res_m = _http_req(gw_port, "POST", "/_gateway/node_meta", headers=auth, body=meta_payload)
    assert st_m == 200
    assert res_m["ok"] is True
    assert res_m["node_id"] == f"127.0.0.1:{b_qwen1.port}"

    # Verify status_snapshot reflects merged hardware, runtime, and real started_at uptime (~3720s)
    st2, _, status_after = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    assert st2 == 200
    n1_after = next(n for n in status_after["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1_after["hardware"]["gpu_name"] == "NVIDIA RTX PRO 6000 Blackwell Server Edition"
    assert n1_after["hardware"]["cpu_cores"] == 12
    assert n1_after["hardware"]["ram_total_gib"] == 176.9
    assert n1_after["runtime"]["kv_type"] == "q8_0"
    assert n1_after["runtime"]["mtp_enabled"] is True
    assert n1_after["runtime"]["cloudflare_url"] == "https://demo-node.trycloudflare.com"
    assert n1_after["runtime"]["account"] == "demo-owner@example.com"
    assert n1_after["runtime"]["balance_cu"] == 1234.5
    assert n1_after["uptime_source"] == "started_at"
    assert 3715.0 <= n1_after["uptime_s"] <= 3760.0

    # 4. Partial update preserves earlier fields (e.g. updating vram_used_gib keeps cpu_model & started_at)
    st_p, _, _ = _http_req(
        gw_port,
        "POST",
        "/_gateway/node_meta",
        headers=auth,
        body={"port": b_qwen1.port, "hardware": {"vram_used_gib": 84.1}},
    )
    assert st_p == 200
    st3, _, status_partial = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    n1_p = next(n for n in status_partial["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1_p["hardware"]["vram_used_gib"] == 84.1
    assert n1_p["hardware"]["cpu_model"] == "Intel(R) Xeon(R) CPU @ 2.20GHz"
    assert n1_p["uptime_source"] == "started_at"

    # 5. Account-level live balance update (without port) propagates to matching nodes and survives hardware-only refreshes
    st_bal, _, res_bal = _http_req(
        gw_port,
        "POST",
        "/_gateway/node_meta",
        headers=auth,
        body={
            "account": "DEMO-OWNER@example.com",
            "balance_cu": 2127.92,
            "consumption_rate_hourly": 12.35,
        },
    )
    assert st_bal == 200
    assert res_bal["ok"] is True
    assert f"127.0.0.1:{b_qwen1.port}" in res_bal["meta"]["matched_nodes"]

    # Hardware-only update from VM tunnel must NOT wipe balance_cu / consumption_rate_hourly
    st_hw2, _, _ = _http_req(
        gw_port,
        "POST",
        "/_gateway/node_meta",
        headers=auth,
        body={"port": b_qwen1.port, "hardware": {"vram_used_gib": 85.0}, "runtime": {"account": "demo-owner@example.com"}},
    )
    assert st_hw2 == 200
    st4, _, status_bal = _http_req(gw_port, "GET", "/_gateway/status", headers=auth)
    n1_b = next(n for n in status_bal["nodes"] if n["id"] == f"127.0.0.1:{b_qwen1.port}")
    assert n1_b["hardware"]["vram_used_gib"] == 85.0
    assert n1_b["runtime"]["balance_cu"] == 2127.92
    assert n1_b["runtime"]["consumption_rate_hourly"] == 12.35
    assert n1_b["runtime"]["balance_updated_at"] > 0

    # 6. Persistence via meta_state_file across registry restart (including account balances)
    meta_file = tmp_path / "node_meta.json"
    cfg_p = dict(gw.DEFAULT_CONFIG)
    cfg_p["meta_state_file"] = str(meta_file)
    reg_a = gw.BackendRegistry(cfg_p)
    reg_a.update_node_meta({"port": 18199, "hardware": {"gpu_name": "H100"}, "runtime": {"account": "owner@example.com"}, "started_at": started_at})
    reg_a.update_node_meta({"account": "owner@example.com", "balance_cu": 999.5, "consumption_rate_hourly": 10.0})
    assert meta_file.exists()
    reg_b = gw.BackendRegistry(cfg_p)
    assert reg_b._meta_store["127.0.0.1:18199"]["hardware"]["gpu_name"] == "H100"
    assert reg_b._account_balances["owner@example.com"]["balance_cu"] == 999.5


def test_basalt_slot_state_and_props_detection() -> None:
    """Ensure Basalt's string slot states ('idle' / 'decoding' / 'prefill'), /health loaded flag,
    and /props metadata (NVFP4/MXFP8 + basalt engine tag) are handled accurately."""
    assert gw._slot_is_busy({"id": 0, "is_processing": False, "state": "idle"}) is False
    assert gw._slot_is_busy({"id": 1, "is_processing": True, "state": "decoding"}) is True
    assert gw._slot_is_busy({"id": 2, "is_processing": False, "state": "prefill"}) is True
    assert gw._slot_is_busy({"id": 3, "is_processing": False, "state": 0}) is False
    assert gw._slot_is_busy({"id": 4, "is_processing": False, "state": 1}) is True

    props_basalt = {
        "default_generation_settings": {"n_ctx": 524288},
        "total_slots": 4,
        "model_path": "/content/models/Qwen4-35B-A3B-OpenUncensored-Calib-NVFP4-Q8Dense-DFlash2.basalt",
        "modalities": {"vision": True},
        "build_info": "basalt 0.7.3",
        "basalt": {"version": "0.7.3", "capabilities": ["answer_now"]},
    }
    info = gw._extract_props_info(props_basalt)
    assert info["engine"] == "basalt"
    assert info["quant"] == "NVFP4"
    assert info["ctx_per_slot"] == 524288
    assert info["total_slots"] == 4
    assert info["vision_enabled"] is True

    import http.server

    state_box = {"loaded": True, "busy": False}

    class MockBasaltHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, obj: Any):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "service": "basalt", "loaded": state_box["loaded"]})
            elif self.path == "/v1/models":
                self._send(200, {"data": [{"id": "Qwen4-35B-A3B-Uncensored"}]})
            elif self.path == "/slots":
                self._send(200, [
                    {"id": 0, "n_ctx": 524288, "is_processing": state_box["busy"], "state": "decoding" if state_box["busy"] else "idle"},
                    {"id": 1, "n_ctx": 524288, "is_processing": False, "state": "idle"},
                ])
            elif self.path == "/props":
                self._send(200, props_basalt)
            else:
                self._send(404, {"error": "not found"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockBasaltHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        reg = gw.BackendRegistry(dict(gw.DEFAULT_CONFIG))
        r1 = reg._probe_one("127.0.0.1", port, "static", None, need_props=True)
        assert r1["ok"] is True
        assert r1["backend_kind"] == "basalt"
        assert r1["total_slots"] == 2
        assert r1["busy_slots"] == 0, "Basalt state='idle' must NOT be treated as busy"
        assert r1["props_info"]["engine"] == "basalt"
        assert r1["props_info"]["quant"] == "NVFP4"

        state_box["busy"] = True
        r2 = reg._probe_one("127.0.0.1", port, "static", None, need_props=False)
        assert r2["busy_slots"] == 1

        state_box["loaded"] = False
        r3 = reg._probe_one("127.0.0.1", port, "static", None, need_props=False)
        assert r3["ok"] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_normalize_anthropic_tool_reference_blocks() -> None:
    """Ensure Anthropic tool_reference blocks (including nested inside tool_result) downgrade to text
    while leaving non-matching requests byte-identical."""
    orig_payload = {
        "model": "Qwen4-35B-A3B-Uncensored",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "tool_reference", "tool_name": "Bash", "cache_control": {"type": "ephemeral"}}],
                    }
                ],
            }
        ],
    }
    raw = json.dumps(orig_payload).encode("utf-8")
    new_body, new_payload, cnt = gw.normalize_anthropic_request_body("/v1/messages", raw, orig_payload)
    assert cnt == 1
    inner = new_payload["messages"][0]["content"][0]["content"][0]
    assert inner == {"type": "text", "text": "Loaded tool: Bash", "cache_control": {"type": "ephemeral"}}
    assert b"Loaded tool: Bash" in new_body

    # Non-Anthropic route returns exact original bytes untouched
    same_body, _, cnt2 = gw.normalize_anthropic_request_body("/v1/chat/completions", raw, orig_payload)
    assert cnt2 == 0 and same_body is raw
