"""Unit & integration tests for the Qwen4 Desktop Console backend, standalone mode,
node hardware/credential serialization, and GitHub Releases updater."""

from __future__ import annotations

import http.client
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.backend import OpsController, _build_standalone_node, _decode_subprocess_output  # noqa: E402
from app.server import start_embedded_server  # noqa: E402
from app.updater import is_newer_version, parse_release_payload, parse_semver, parse_sha256sums  # noqa: E402
from app.version import APP_VERSION  # noqa: E402


@pytest.fixture()
def console_server():
    ctrl = OpsController(start_pollers=False)
    server, _thread, token, port = start_embedded_server(ctrl, host="127.0.0.1", port=0)
    try:
        yield port, token, ctrl
    finally:
        ctrl.stop()
        server.shutdown()
        server.server_close()


def _req(port: int, method: str, path: str, *, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def test_static_ui_and_token_injection(console_server) -> None:
    port, token, _ = console_server
    st, _, raw = _req(port, "GET", "/")
    assert st == 200
    html = raw.decode("utf-8")
    assert token in html
    assert "__APP_TOKEN__" not in html
    assert APP_VERSION in html
    assert "__APP_VERSION__" not in html

    for asset in ("/styles.css", "/app.js"):
        st_a, _, raw_a = _req(port, "GET", asset)
        assert st_a == 200 and len(raw_a) > 500


def test_api_token_enforced_on_all_sensitive_routes(console_server) -> None:
    port, token, _ = console_server
    # /api/health is intentionally open
    st_h, _, raw_h = _req(port, "GET", "/api/health")
    assert st_h == 200
    assert json.loads(raw_h)["version"] == APP_VERSION

    # Without token -> 403 on all sensitive endpoints
    for method, path in (
        ("GET", "/api/snapshot"),
        ("GET", "/api/config"),
        ("GET", "/api/logs?source=keepalive"),
        ("GET", "/api/update/status"),
        ("POST", "/api/action/refresh"),
        ("POST", "/api/config"),
        ("POST", "/api/update/check"),
        ("POST", "/api/colab/auth/url"),
        ("POST", "/api/colab/auth/exchange"),
        ("POST", "/api/colab/auth/logout"),
    ):
        st, _, _ = _req(port, method, path, body={"min_interval": 300} if method == "POST" else None)
        assert st == 403, f"Expected 403 for {method} {path}, got {st}"

    # With valid token -> 200
    hdr = {"X-App-Token": token}
    st, _, raw = _req(port, "GET", "/api/config", headers=hdr)
    assert st == 200
    cfg = json.loads(raw)
    assert "provision" in cfg and "deploy" in cfg and "gateway_enabled" in cfg and "update_repo" in cfg


def test_snapshot_logs_and_node_access_structure(console_server) -> None:
    port, token, ctrl = console_server
    hdr = {"X-App-Token": token}

    # Inject a mock gateway node so test stays offline & deterministic
    ctrl._gateway_cache = {
        "ok": True,
        "gateway_enabled": True,
        "mode": "gateway",
        "url": "https://example.invalid/qwen",
        "openai_base_url": "https://example.invalid/qwen/v1",
        "anthropic_base_url": "https://example.invalid/qwen",
        "status": "ok",
        "uptime_s": 120.5,
        "discovery_mode": "proc_net_tcp",
        "healthy_nodes": 1,
        "total_discovered_nodes": 1,
        "models": {"Qwen4-35B-A3B-Uncensored": ["127.0.0.1:18199"]},
        "routing_stats": {"total_routed": 5, "total_failovers": 0, "affinity_hits": 4},
        "nodes": [
            {
                "id": "127.0.0.1:18199",
                "source": "tunnel",
                "healthy": True,
                "backend_kind": "llama-server",
                "models": ["Qwen4-35B-A3B-Uncensored"],
                "slots_busy": 1,
                "slots_total": 3,
                "inflight": 1,
                "latency_ms": 210.0,
                "uptime_s": 7200.0,
                "hardware": {
                    "gpu_name": "NVIDIA RTX PRO 6000 Blackwell",
                    "vram_total_gib": 95.6,
                    "vram_used_gib": 80.8,
                    "cpu_cores": 12,
                    "ram_total_gib": 176.9,
                },
                "runtime": {
                    "quant": "Q8_0",
                    "ctx_size": 786432,
                    "kv_type": "q8_0",
                    "cloudflare_url": "https://node-direct.trycloudflare.com",
                    "account": "owner@example.com",
                    "balance_cu": 950.5,
                },
            }
        ],
        "slots_by_node": {},
        "error": "",
        "updated_at": "2026-12-09 19:00:00",
    }

    st, _, raw = _req(port, "GET", "/api/snapshot", headers=hdr)
    assert st == 200
    snap = json.loads(raw)
    assert snap["app_version"] == APP_VERSION
    assert len(snap["workflow"]["stages"]) == 4
    assert "gateway" in snap and "keepalive" in snap and "provision" in snap and "colab" in snap
    if snap["gateway_enabled"]:
        n0 = snap["gateway"]["nodes"][0]
        assert n0["hardware"]["gpu_name"] == "NVIDIA RTX PRO 6000 Blackwell"
        assert n0["uptime_s"] == 7200.0
        assert n0["access"]["openai_base_url"] == "https://example.invalid/qwen/v1"
        assert n0["access"]["direct_openai_url"] == "https://node-direct.trycloudflare.com/v1"
        assert n0["access"]["account"] == "owner@example.com"

    for src in ("provisioner", "pipeline", "deploy", "keepalive", "stream"):
        st_l, _, raw_l = _req(port, "GET", f"/api/logs?source={src}&lines=20", headers=hdr)
        assert st_l == 200
        ldata = json.loads(raw_l)
        assert ldata["source"] == src
        assert isinstance(ldata["lines"], list)


def test_standalone_node_synthesis(tmp_path) -> None:
    dep_path = tmp_path / "deploy_result.json"
    started_at = time.time() - 5400.0
    deploy_res = {
        "started_at": started_at,
        "quant": "Q8_0",
        "ctx_size": 786432,
        "ctx_per_slot": 262144,
        "parallel": 3,
        "kv_type": "q8_0",
        "mtp_enabled": True,
        "vision_enabled": True,
        "model_alias": "Qwen4-35B-A3B-Uncensored",
        "api_key": "sk-qwen4-standalone-demo-key",
        "cloudflare_url": "https://solo-demo.trycloudflare.com",
        "openai_base_url": "https://solo-demo.trycloudflare.com/v1",
        "anthropic_base_url": "https://solo-demo.trycloudflare.com",
        "hardware": {
            "gpu_name": "NVIDIA RTX PRO 6000",
            "vram_total_gib": 95.6,
            "vram_used_gib": 80.2,
            "cpu_model": "Intel(R) Xeon(R) CPU @ 2.20GHz",
            "cpu_cores": 12,
            "ram_total_gib": 176.9,
            "disk_total_gib": 235.7,
            "disk_free_gib": 150.0,
        },
    }
    dep_path.write_text(json.dumps(deploy_res), encoding="utf-8")
    sessions = [{"name": "auto-g4", "hardware": "G4", "endpoint": "gpu-g4-s-demo"}]
    node = _build_standalone_node(
        {"session": "auto-g4", "api_key": ""},
        deploy_res,
        dep_path,
        sessions,
        account_info={"email": "solo-user@example.com", "balance_cu": 412.3},
    )
    assert node is not None
    assert node["source"] == "standalone"
    assert node["healthy"] is True
    assert node["hardware"]["gpu_name"] == "NVIDIA RTX PRO 6000"
    assert node["hardware"]["cpu_cores"] == 12
    assert 5395.0 <= node["uptime_s"] <= 5430.0
    assert node["access"]["openai_base_url"] == "https://solo-demo.trycloudflare.com/v1"
    assert node["access"]["anthropic_base_url"] == "https://solo-demo.trycloudflare.com"
    assert node["access"]["api_key"] == "sk-qwen4-standalone-demo-key"
    assert node["access"]["account"] == "solo-user@example.com"
    assert node["runtime"]["balance_cu"] == 412.3


def test_updater_semver_checksums_and_release_parsing() -> None:
    assert parse_semver("v1.2.3") == (1, 2, 3)
    assert parse_semver("1.0.0") == (1, 0, 0)
    assert is_newer_version("v1.0.1", "1.0.0") is True
    assert is_newer_version("v1.0.0", "1.0.0") is False
    assert is_newer_version("v0.9.9", "1.0.0") is False

    sums = parse_sha256sums(
        "a" * 64 + "  Qwen4Console-Setup-v1.1.0.exe\n"
        + "b" * 64 + " *dist/Qwen4Console-Portable-v1.1.0-win64.zip\n"
    )
    assert sums["Qwen4Console-Setup-v1.1.0.exe"] == "a" * 64
    assert sums["Qwen4Console-Portable-v1.1.0-win64.zip"] == "b" * 64

    rel = parse_release_payload(
        {
            "tag_name": "v1.1.0",
            "name": "v1.1.0",
            "body": "Added node hardware telemetry",
            "html_url": "https://github.com/CleoCheng/qwen4-colab-console/releases/tag/v1.1.0",
            "assets": [
                {
                    "name": "Qwen4Console-Setup-v1.1.0.exe",
                    "browser_download_url": "https://example.invalid/setup.exe",
                    "size": 25_000_000,
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
                    "size": 256,
                },
            ],
        },
        repo="CleoCheng/qwen4-colab-console",
        current_version="1.0.0",
    )
    assert rel["has_update"] is True
    assert rel["latest_version"] == "1.1.0"
    assert rel["installer_asset"]["name"] == "Qwen4Console-Setup-v1.1.0.exe"
    assert rel["checksums_asset"]["name"] == "SHA256SUMS.txt"


def test_config_validation_rejects_bad_values(console_server) -> None:
    port, token, _ = console_server
    st, _, raw = _req(
        port,
        "POST",
        "/api/config",
        headers={"X-App-Token": token},
        body={"deploy": {"kv_type": "invalid_quant"}},
    )
    assert st == 400
    assert "kv_type" in json.loads(raw).get("error", "")


def test_unknown_action_returns_400(console_server) -> None:
    port, token, _ = console_server
    st, _, _ = _req(port, "POST", "/api/action/nonexistent_cmd", headers={"X-App-Token": token})
    assert st == 400


def test_decode_subprocess_output_handles_utf8_and_gbk() -> None:
    msg = "已启动抢占流水线 (PID 12345)，轮询策略: G4。"
    assert _decode_subprocess_output(msg.encode("utf-8")) == msg
    assert _decode_subprocess_output(msg.encode("gbk")) == msg
    assert _decode_subprocess_output(b"") == ""


def test_oauth_code_extraction_and_validation(console_server) -> None:
    from app.backend import ka

    assert ka.extract_oauth_code("  4/0AbcXYZ123  ") == "4/0AbcXYZ123"
    assert ka.extract_oauth_code('"4/0AbcXYZ123"') == "4/0AbcXYZ123"
    assert (
        ka.extract_oauth_code("https://sdk.cloud.google.com/applicationdefaultauthcode.html?code=4/0TestCode99&scope=openid")
        == "4/0TestCode99"
    )
    assert ka.extract_oauth_code("") == ""

    port, token, _ = console_server
    hdr = {"X-App-Token": token}
    # Empty code -> 400
    st, _, raw = _req(port, "POST", "/api/colab/auth/exchange", headers=hdr, body={"code": ""})
    assert st == 400
    assert "授权码" in json.loads(raw).get("error", "")
    # Code submitted without generating PKCE URL first -> 400
    st2, _, raw2 = _req(port, "POST", "/api/colab/auth/exchange", headers=hdr, body={"code": "4/0FakeCode"})
    assert st2 == 400
    assert "生成授权链接" in json.loads(raw2).get("error", "")


def test_refresh_balance_action_and_gateway_backfill(console_server, monkeypatch) -> None:
    port, token, ctrl = console_server
    hdr = {"X-App-Token": token}
    pushed: list[tuple[str, dict]] = []

    from app import backend as bk

    orig_load = bk.ka.load_config

    def _gw_load_config():
        cfg = dict(orig_load())
        cfg["gateway_enabled"] = True
        cfg["sg_fixed_url"] = "https://gateway.example.invalid/qwen"
        cfg["base_url"] = "https://gateway.example.invalid/qwen/v1"
        cfg["api_key"] = "sk-test-balance"
        return cfg

    monkeypatch.setattr(bk.ka, "load_config", _gw_load_config)
    monkeypatch.setattr(
        bk.ka,
        "detect_colab_account",
        lambda cfg, force_refresh=False, ttl_s=60: {
            "email": "node-owner@example.com",
            "balance_cu": 1888.45,
            "consumption_rate_hourly": 12.35,
            "eligible_gpus": ["G4", "H100"],
            "ineligible_gpus": [],
            "fetched_at": 1796867000.0,
            "error": "",
        },
    )

    def _fake_post(url: str, payload: dict, api_key: str = "", timeout: float = 6.0):
        pushed.append((url, payload))
        return 200, {"ok": True}

    monkeypatch.setattr(bk, "_http_post_json_direct", _fake_post)
    monkeypatch.setattr(ctrl, "_poll_gateway_once", lambda: None)

    # Simulate a gateway node belonging to node-owner@example.com that hasn't yet received balance_cu
    with ctrl._lock:
        ctrl._gateway_cache = {
            "ok": True,
            "gateway_enabled": True,
            "mode": "gateway",
            "url": "https://gateway.example.invalid/qwen",
            "openai_base_url": "https://gateway.example.invalid/qwen/v1",
            "anthropic_base_url": "https://gateway.example.invalid/qwen",
            "status": "ok",
            "uptime_s": 100.0,
            "healthy_nodes": 1,
            "total_discovered_nodes": 1,
            "models": {"Qwen4-35B-A3B-Uncensored": ["127.0.0.1:18080"]},
            "routing_stats": {},
            "nodes": [
                {
                    "id": "127.0.0.1:18080",
                    "healthy": True,
                    "models": ["Qwen4-35B-A3B-Uncensored"],
                    "slots_busy": 0,
                    "slots_total": 3,
                    "runtime": {"account": "node-owner@example.com"},
                }
            ],
            "slots_by_node": {},
            "error": "",
            "updated_at": "2026-12-10 09:45:00",
        }

    st, _, raw = _req(port, "POST", "/api/action/refresh_balance", headers=hdr)
    assert st == 200
    body = json.loads(raw)
    assert body["ok"] is True
    assert "1888.45 CU" in body["message"]
    assert len(pushed) == 1
    assert pushed[0][0] == "https://gateway.example.invalid/qwen/_gateway/node_meta"
    assert pushed[0][1]["runtime"]["balance_cu"] == 1888.45
    assert pushed[0][1]["runtime"]["consumption_rate_hourly"] == 12.35

    # Snapshot must show backfilled live CU, burn rate, and timestamp on the matching gateway node
    st_s, _, snap_raw = _req(port, "GET", "/api/snapshot", headers=hdr)
    assert st_s == 200
    snap = json.loads(snap_raw)
    n0 = snap["gateway"]["nodes"][0]
    assert n0["runtime"]["balance_cu"] == 1888.45
    assert n0["runtime"]["consumption_rate_hourly"] == 12.35
    assert n0["runtime"]["balance_updated_at"] == 1796867000.0
