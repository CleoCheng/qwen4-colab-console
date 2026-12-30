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
        target_platform="win32",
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


def test_portable_token_roundtrip_and_multi_account_pool(console_server, tmp_path, monkeypatch) -> None:
    from app import backend as bk
    from app.accounts import AccountPoolManager

    # 1. Portable token encode / decode round-trip & malformed rejection
    sample_creds = {
        "client_id": "123456.apps.googleusercontent.com",
        "client_secret": "GOCSPX-fake-secret",
        "refresh_token": "1//0gFAKE_REFRESH_TOKEN",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    tok = bk.ka.encode_portable_token(sample_creds)
    assert tok.startswith("qwen4-auth-v1:")
    decoded = bk.ka.decode_portable_token(tok)
    assert decoded["type"] == "authorized_user"
    assert decoded["refresh_token"] == "1//0gFAKE_REFRESH_TOKEN"
    assert decoded["client_id"] == sample_creds["client_id"]

    # Non-token input (e.g. Google auth code) returns None cleanly
    assert bk.ka.decode_portable_token("4/0AbcdAuthCode") is None

    # 2. Isolated multi-account pool bind, export, update, per-account config & logs, delete
    port, token, ctrl = console_server
    hdr = {"X-App-Token": token}
    test_pool = AccountPoolManager(
        ka_mod=bk.ka,
        pv_mod=bk.pv,
        accounts_root=tmp_path / "accounts",
        build_worker_cmd=lambda w, s, a, d: ctrl._build_worker_cmd(w, s, a, detached=d),
        decode_output=bk._decode_subprocess_output,
    )
    monkeypatch.setattr(ctrl, "accounts", test_pool)

    def _fake_validate(cfg, creds_dict):
        rt = creds_dict["refresh_token"]
        email = "alpha@example.com" if "ALPHA" in rt else "beta@example.com"
        return {
            "ok": True,
            "credentials": bk.ka.normalize_authorized_user_creds(creds_dict),
            "account": {
                "email": email,
                "balance_cu": 2500.0 if "ALPHA" in rt else 320.5,
                "consumption_rate_hourly": 12.35,
                "eligible_gpus": ["H100", "G4"],
                "ineligible_gpus": [],
                "fetched_at": 1796868000.0,
            },
            "portable_token": bk.ka.encode_portable_token(creds_dict),
        }

    monkeypatch.setattr(bk.ka, "oauth_validate_credentials", _fake_validate)

    tok_a = bk.ka.encode_portable_token({**sample_creds, "refresh_token": "1//0gALPHA_TOKEN"})
    tok_b = bk.ka.encode_portable_token({**sample_creds, "refresh_token": "1//0gBETA_TOKEN"})

    st_a, _, raw_a = _req(
        port, "POST", "/api/accounts/bind", headers=hdr,
        body={"input": tok_a, "gpus": "G4, H100", "proxy": "http://127.0.0.1:7897", "label": "ultra-1"},
    )
    assert st_a == 200
    res_a = json.loads(raw_a)
    assert res_a["ok"] is True and res_a["mode"] == "portable_token"
    aid_a = res_a["profile"]["id"]

    st_b, _, raw_b = _req(
        port, "POST", "/api/accounts/bind", headers=hdr,
        body={"input": tok_b, "gpus": "G4", "proxy": "direct"},
    )
    assert st_b == 200
    aid_b = json.loads(raw_b)["profile"]["id"]
    assert aid_a != aid_b

    # Verify strict isolation in generated per-account colab_config.json
    cfg_a = json.loads((tmp_path / "accounts" / aid_a / "keepalive" / "colab_config.json").read_text(encoding="utf-8"))
    cfg_b = json.loads((tmp_path / "accounts" / aid_b / "keepalive" / "colab_config.json").read_text(encoding="utf-8"))
    assert cfg_a["colab_auth"] == "adc" and cfg_b["colab_auth"] == "adc"
    assert cfg_a["colab_home"] != cfg_b["colab_home"]
    assert cfg_a["colab_credentials_file"] != cfg_b["colab_credentials_file"]
    assert cfg_a["provisioner_state_dir"] != cfg_b["provisioner_state_dir"]
    assert cfg_a["provision"]["gpus"] == "G4, H100"
    assert cfg_b["provision"]["gpus"] == "G4"
    assert cfg_a["colab_proxy"] == "http://127.0.0.1:7897"
    assert cfg_b["colab_proxy"] == ""

    # Export portable token & check snapshot summary
    st_exp, _, raw_exp = _req(port, "POST", "/api/accounts/export", headers=hdr, body={"account_id": aid_a})
    assert st_exp == 200
    assert json.loads(raw_exp)["portable_token"] == tok_a

    st_sn, _, raw_sn = _req(port, "GET", "/api/snapshot", headers=hdr)
    snap = json.loads(raw_sn)
    assert snap["accounts_summary"]["total"] == 2
    assert snap["accounts_summary"]["total_balance_cu"] == 2820.5
    assert snap["accounts_summary"]["default_focus_id"] in (aid_a, aid_b)
    assert len(snap["accounts"][0]["workflow"]["stages"]) == 4

    # Per-account logs endpoint
    log_p = tmp_path / "accounts" / aid_a / "provisioner_state" / "provisioner.log"
    log_p.write_text("[2026-12-10] Attempt #1: requesting G4\n", encoding="utf-8")
    st_lg, _, raw_lg = _req(port, "GET", f"/api/logs?source=provisioner&account_id={aid_a}", headers=hdr)
    assert st_lg == 200
    assert "Attempt #1" in "\n".join(json.loads(raw_lg)["lines"])

    # Update & delete
    st_up, _, _ = _req(port, "POST", "/api/accounts/update", headers=hdr, body={"account_id": aid_b, "label": "node-b"})
    assert st_up == 200
    st_dl, _, _ = _req(port, "POST", "/api/accounts/delete", headers=hdr, body={"account_id": aid_b})
    assert st_dl == 200
    assert len(test_pool.list_profiles()) == 1


def test_keepalive_v210_never_self_kills_and_recovers_ghost_conns(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from app.backend import ka

    old_iso = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat().replace("+00:00", "Z")
    fresh_iso = (datetime.now(timezone.utc) - timedelta(seconds=15)).isoformat().replace("+00:00", "Z")

    killed, interrupted, attached = [], [], []
    monkeypatch.setattr(ka, "say", lambda _msg: None)
    monkeypatch.setattr(ka, "kill_stream", lambda: killed.append(1) or 999)
    monkeypatch.setattr(ka, "interrupt_remote_kernel", lambda _cfg: interrupted.append(1) or True)
    monkeypatch.setattr(ka, "attach_stream", lambda _cfg: (attached.append(1), (888, "mock"))[1])
    monkeypatch.setattr(ka, "STREAM_SETTLE", 0)
    monkeypatch.setattr(ka, "get_status", lambda _cfg, force_remote=False: ("BUSY", f"远端内核真实 BUSY (last_activity={fresh_iso}, conns=1)"))

    # Alive local stream + [本地标记已清除] -> MUST NOT kill own stream
    monkeypatch.setattr(ka, "stream_pid", lambda: 40778)
    monkeypatch.setattr(
        ka, "get_status_follow",
        lambda _cfg, force_remote=False: ("BUSY", f"远端内核真实 BUSY (last_activity={old_iso}, conns=1) [本地标记已清除]"),
    )
    st = {"idle_streak": 0, "ghost_busy_streak": 0}
    ka.kernel_keepalive({"session": "auto-g4"}, st)
    assert killed == [] and interrupted == [] and attached == []

    # Dead local stream + ghost conns=1 + stale last_activity -> round 1 observes, round 2 recovers
    monkeypatch.setattr(ka, "stream_pid", lambda: None)
    ka.kernel_keepalive({"session": "auto-g4"}, st)
    assert st["ghost_busy_streak"] == 1 and interrupted == []
    ka.kernel_keepalive({"session": "auto-g4"}, st)
    assert len(interrupted) == 1 and len(attached) == 1 and st["ghost_busy_streak"] == 0


def test_deploy_progress_parsing_and_stage_separation(tmp_path: Path, monkeypatch):
    """During deployment, Stage 1 must be DONE, Stage 2 must report real-time progress %,
    and batch provision_start_all must skip accounts that already have an active instance."""
    from app.accounts import AccountPoolManager
    from app.backend import ka, pv

    mgr = AccountPoolManager(
        ka_mod=ka,
        pv_mod=pv,
        accounts_root=tmp_path / "accounts",
        shared_prov_dir=tmp_path / "prov",
        build_worker_cmd=lambda _w, _s, _a, _d: ["python"],
        decode_output=lambda b: b.decode("utf-8", errors="replace"),
    )
    fake_creds = {
        "type": "authorized_user",
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "GOCSPX-test",
        "refresh_token": "1//test-refresh-token",
    }
    m1 = mgr.save_profile_credentials(fake_creds, {"email": "deploying@example.com", "balance_cu": 2500.0})
    m2 = mgr.save_profile_credentials(fake_creds, {"email": "idle@example.com", "balance_cu": 300.0})

    pstate1 = mgr.profile_dir(m1["id"]) / "provisioner_state"
    (pstate1 / "deploy.log").write_text(
        "=== [3/6] Building llama.cpp (llama-server) ===\n"
        "=== [4/6] Downloading Hugging Face weights ===\n"
        "Downloading OpenUncensored/Qwen4-35B-A3B-Uncensored-GGUF/Qwen4-35B-A3B-Uncensored-Q8_0.gguf ...\n"
        "Qwen4-35B-A3B-Uncensored-Q8_0.gguf:  50%|█████     | 29.7GB/59.4GB\n",
        encoding="utf-8",
    )
    (pstate1 / "pipeline_status.json").write_text(
        json.dumps({"phase": "deploying", "deploy_stage": "run_script", "deploy_started_at": time.time() - 95, "updated_at": "2026-12-10T13:15:00"}),
        encoding="utf-8",
    )
    mgr._runtime_cache[m1["id"]] = {
        "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": "gpu-g4-test"}],
        "kernel_state": "BUSY",
        "kernel_detail": "BUSY",
        "conns": 1,
        "account": {"email": "deploying@example.com", "balance_cu": 2500.0},
        "error": "",
        "updated_at": "2026-12-10 13:16:00",
    }

    snaps = {x["id"]: x for x in mgr.get_accounts_snapshot(gateway_enabled=True, gateway_nodes=[])}
    s1 = snaps[m1["id"]]
    assert s1["deploy"]["deploying"] is True
    assert s1["provision"]["provisioning"] is False
    assert s1["workflow"]["stages"][0]["state"] == "done"
    assert s1["workflow"]["stages"][1]["state"] == "running"
    assert s1["deploy"]["progress"]["step_tag"] == "2/4 · 4/6"
    assert 60 <= s1["deploy"]["progress"]["percent"] <= 76
    assert "50%" in s1["deploy"]["progress"]["detail"]

    # Smart batch provision_start_all must ONLY target idle@example.com and skip deploying@example.com
    called = []
    monkeypatch.setattr(mgr, "run_account_action", lambda aid, act: called.append((aid, act)) or {"ok": True, "message": "ok"})
    res = mgr.run_batch_action("provision_start_all")
    assert res["ok"] is True
    assert res["skipped"] == 1
    assert called == [(m2["id"], "provision_start")]


def test_gateway_poll_debounce_and_slots_throttle(tmp_path: Path, monkeypatch):
    """Transient gateway jitter (1-2 failures) must preserve last healthy snapshot without
    flashing red or wiping nodes; 3 consecutive failures mark unreachable; /slots is throttled."""
    from app import backend as b

    ctl = b.OpsController(start_pollers=False, accounts_root=tmp_path / "accts")
    monkeypatch.setattr(b.ka, "load_config", lambda: {"gateway_enabled": True, "api_key": "sk-test"})
    monkeypatch.setattr(b.pv, "_sg_fixed_url", lambda _cfg: "https://gateway.example.com/qwen")
    monkeypatch.setattr(b.urllib.request, "getproxies", lambda: {})

    calls: list[str] = []
    mode = {"ok": True}

    def fake_get(url, api_key="", timeout=10.0, **_kw):
        calls.append(url)
        if url.endswith("/_gateway/status"):
            if mode["ok"]:
                return 200, {
                    "status": "ok",
                    "uptime_s": 100,
                    "healthy_nodes": 2,
                    "total_discovered_nodes": 2,
                    "nodes": [{"id": "127.0.0.1:18080", "healthy": True, "slots_busy": 0, "slots_total": 3}],
                }
            return 0, "TimeoutError: timed out"
        if url.endswith("/slots"):
            return 200, [{"node": "127.0.0.1:18080", "slots": [{"id": 0, "is_processing": False, "n_ctx": 262144}]}]
        return 404, "not found"

    monkeypatch.setattr(b, "_http_get_json_direct", fake_get)

    # 1. Initial healthy poll fetches /status and /slots
    ctl._poll_gateway_once()
    assert ctl._gateway_cache["ok"] is True
    assert ctl._gateway_cache["healthy_nodes"] == 2
    assert sum(1 for u in calls if u.endswith("/slots")) == 1

    # 2. Second healthy poll immediately after throttles /slots (no redundant call)
    ctl._poll_gateway_once()
    assert sum(1 for u in calls if u.endswith("/slots")) == 1

    # 3. Transient failure #1 and #2 keep previous healthy nodes intact!
    mode["ok"] = False
    ctl._poll_gateway_once()
    assert ctl._gateway_cache["ok"] is True
    assert ctl._gateway_cache["healthy_nodes"] == 2
    assert "重试中" in ctl._gateway_cache.get("degraded_warning", "")

    ctl._poll_gateway_once()
    assert ctl._gateway_cache["ok"] is True
    assert ctl._gateway_cache["healthy_nodes"] == 2

    # 4. Consecutive failure #3 transitions cleanly to unreachable
    ctl._poll_gateway_once()
    assert ctl._gateway_cache["ok"] is False
    assert ctl._gateway_cache["status"] == "unreachable"

    # 5. Recovery resets fail streak
    mode["ok"] = True
    ctl._poll_gateway_once()
    assert ctl._gateway_cache["ok"] is True
    assert ctl._gw_fail_streak == 0


def test_rolling_scheduler_prewarm_handover_keepalive_and_drops(tmp_path: Path):
    """Verify rolling pre-warm (2h before 12h reclaim), max-runtime graceful handover
    preserving target_concurrent, auto-keepalive toggle, and drop auto-reprovision."""
    from app.scheduler import RollingScheduler

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path,
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )

    def _acct(aid, *, online=False, ep="gpu-1", prov=False, dep=False, ka=None, ka_stop=False):
        ka_running = online if ka is None else ka
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": ([{"name": "auto-g4", "hardware": "G4", "endpoint": ep}] if online else []),
            "provision": {"provisioning": prov, "running": prov or dep},
            "deploy": {"deploying": dep},
            "keepalive": {"running": ka_running, "manual_stopped": ka_stop},
        }

    # 1. Unlimited runtime (0h), default 12h reclaim, 2h lead -> pre-warm at 10h (serial rotation mode)
    sched.update_config({
        "enabled": True,
        "account_ids": ["a1", "a2", "a3"],
        "target_concurrent": 1,
        "max_runtime_hours": 0.0,
        "default_reclaim_hours": 12.0,
        "preempt_lead_hours": 2.0,
        "easy_window_enabled": False,
        "parallel_race_enabled": False,
        "auto_keepalive_enabled": True,
        "auto_reprovision_on_drop": True,
    })

    t0 = 1_700_000_000.0
    # At t0 all idle -> starts a1
    sched.tick([_acct("a1"), _acct("a2"), _acct("a3")], now=t0)
    assert dispatched == [("a1", "provision_start")]
    dispatched.clear()

    # a1 comes online at t0 + 300s (without keepalive yet) -> auto_keepalive kicks in, no a2 start
    sched.tick([_acct("a1", online=True, ep="ep-a1", ka=False), _acct("a2"), _acct("a3")], now=t0 + 300)
    assert dispatched == [("a1", "keepalive_start")]
    dispatched.clear()

    # At +9.5h: a1 healthy & not yet in 2h pre-warm window -> nothing dispatched
    sched.tick([_acct("a1", online=True, ep="ep-a1"), _acct("a2"), _acct("a3")], now=t0 + 300 + 9.5 * 3600)
    assert dispatched == []

    # At +10.1h (<=2h before 12h reclaim): pre-warm starts a2 while a1 keeps serving!
    sched.tick([_acct("a1", online=True, ep="ep-a1"), _acct("a2"), _acct("a3")], now=t0 + 300 + 10.1 * 3600)
    assert dispatched == [("a2", "provision_start")]
    dispatched.clear()

    # 2. Fixed max_runtime_hours=6h: must NOT retire a1 until replacement a2 is online!
    sched.update_config({"max_runtime_hours": 6.0, "preempt_lead_hours": 2.0})
    # a1 is 10.2h (>6h), a2 still provisioning -> keep a1 alive to guarantee target_concurrent=1
    sched.tick([_acct("a1", online=True, ep="ep-a1"), _acct("a2", prov=True), _acct("a3")], now=t0 + 300 + 10.2 * 3600)
    assert dispatched == []

    # Now a2 comes online -> a1 is gracefully stopped while a2 serves seamlessly!
    sched.tick([_acct("a1", online=True, ep="ep-a1"), _acct("a2", online=True, ep="ep-a2"), _acct("a3")], now=t0 + 300 + 10.3 * 3600)
    assert dispatched == [("a1", "stop_instance")]
    dispatched.clear()

    # 3. Standalone drop recovery (rolling OFF, auto_reprovision_on_drop ON)
    sched.update_config({"enabled": False, "auto_reprovision_on_drop": True, "auto_keepalive_enabled": False})
    # Observe a2 online, then a2 drops unexpectedly -> auto re-provisions a2
    sched.tick([_acct("a1"), _acct("a2", online=True, ep="ep-a2", ka=False)], now=t0 + 40000)
    assert dispatched == []  # auto_keepalive_enabled=False -> does NOT auto-start keepalive
    sched.tick([_acct("a1"), _acct("a2", online=False)], now=t0 + 40100)
    assert dispatched == [("a2", "provision_start")]
    dispatched.clear()

    # Intentional stop must NOT trigger drop recovery
    sched.tick([_acct("a3", online=True, ep="ep-a3")], now=t0 + 40200)
    sched.mark_intentional_stop("a3", now=t0 + 40250)
    sched.tick([_acct("a3", online=False)], now=t0 + 40260)
    assert dispatched == []


def test_rolling_http_api_routes(tmp_path: Path, monkeypatch):
    """POST /api/rolling/account & /api/rolling/config persist and reflect in /api/snapshot."""
    from app import backend as b
    from app.server import start_embedded_server

    ctl = b.OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    fake_creds = {
        "type": "authorized_user",
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "GOCSPX-test",
        "refresh_token": "1//test-refresh-token",
    }
    m1 = ctl.accounts.save_profile_credentials(fake_creds, {"email": "r1@example.com", "balance_cu": 500.0})
    m2 = ctl.accounts.save_profile_credentials(fake_creds, {"email": "r2@example.com", "balance_cu": 800.0})

    srv, _th, token, port = start_embedded_server(ctl, host="127.0.0.1", port=0)
    hdr = {"X-App-Token": token, "Content-Type": "application/json"}
    try:
        st, _, raw = _req(port, "POST", "/api/rolling/account", body={"account_id": m1["id"], "selected": True}, headers=hdr)
        assert st == 200 and json.loads(raw)["config"]["account_ids"] == [m1["id"]]

        st2, _, raw2 = _req(
            port,
            "POST",
            "/api/rolling/config",
            body={
                "enabled": True,
                "account_ids": [m1["id"], m2["id"]],
                "target_concurrent": 2,
                "max_runtime_hours": 8,
                "default_reclaim_hours": 12,
                "preempt_lead_hours": 2,
                "auto_keepalive_enabled": True,
                "auto_reprovision_on_drop": True,
            },
            headers=hdr,
        )
        assert st2 == 200
        d2 = json.loads(raw2)
        assert d2["config"]["target_concurrent"] == 2
        assert d2["config"]["max_runtime_hours"] == 8.0

        st3, _, raw3 = _req(port, "GET", "/api/snapshot", headers={"X-App-Token": token})
        assert st3 == 200
        snap = json.loads(raw3)
        assert snap["rolling"]["pool_count"] == 2
        assert snap["rolling"]["config"]["enabled"] is True
        assert any(a["rolling"]["in_rolling"] and a["rolling"]["order"] == 1 for a in snap["accounts"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_updater_multi_os_installers_and_upgrade_script(tmp_path: Path):
    """Verify multi-OS / multi-arch release asset resolution and POSIX atomic upgrade script."""
    from app.updater import _build_unix_swap_script, parse_release_payload

    release_data = {
        "tag_name": "v1.2.2",
        "name": "Qwen4 GPU 算力控制台 v1.2.2",
        "body": "Multi-OS installers",
        "html_url": "https://github.com/CleoCheng/qwen4-colab-console/releases/tag/v1.2.2",
        "assets": [
            {"name": "Qwen4Console-Setup-v1.2.2.exe", "browser_download_url": "https://dl/win.exe", "size": 13_000_000},
            {"name": "Qwen4Console-Portable-v1.2.2-win64.zip", "browser_download_url": "https://dl/win.zip", "size": 14_000_000},
            {"name": "Qwen4Console-Setup-v1.2.2-macos-arm64.dmg", "browser_download_url": "https://dl/mac-arm.dmg", "size": 15_000_000},
            {"name": "Qwen4Console-v1.2.2-macos-arm64.tar.gz", "browser_download_url": "https://dl/mac-arm.tar.gz", "size": 13_500_000},
            {"name": "Qwen4Console-Setup-v1.2.2-macos-x86_64.dmg", "browser_download_url": "https://dl/mac-x64.dmg", "size": 16_000_000},
            {"name": "Qwen4Console-v1.2.2-macos-x86_64.tar.gz", "browser_download_url": "https://dl/mac-x64.tar.gz", "size": 14_500_000},
            {"name": "Qwen4Console-Setup-v1.2.2-linux-amd64.deb", "browser_download_url": "https://dl/lin-amd64.deb", "size": 24_000_000},
            {"name": "Qwen4Console-Setup-v1.2.2-linux-x86_64.rpm", "browser_download_url": "https://dl/lin-x64.rpm", "size": 24_500_000},
            {"name": "Qwen4Console-v1.2.2-linux-x86_64.tar.gz", "browser_download_url": "https://dl/lin-x64.tar.gz", "size": 25_000_000},
            {"name": "Qwen4Console-Setup-v1.2.2-linux-arm64.deb", "browser_download_url": "https://dl/lin-arm64.deb", "size": 23_000_000},
            {"name": "Qwen4Console-Setup-v1.2.2-linux-aarch64.rpm", "browser_download_url": "https://dl/lin-aarch64.rpm", "size": 23_500_000},
            {"name": "Qwen4Console-v1.2.2-linux-arm64.tar.gz", "browser_download_url": "https://dl/lin-arm64.tar.gz", "size": 24_000_000},
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://dl/SHA256SUMS.txt", "size": 900},
        ],
    }

    # 1. Windows frozen installer
    win_exe = tmp_path / "win_inst" / "Qwen4Console.exe"
    win_exe.parent.mkdir(parents=True)
    win_exe.write_text("", encoding="utf-8")
    r_win = parse_release_payload(
        release_data, "CleoCheng/qwen4-colab-console", current_version="1.2.1",
        target_platform="win32", target_arch="AMD64", frozen_override=True, exe_path_override=win_exe,
    )
    assert r_win["has_update"] is True
    assert r_win["can_auto_upgrade"] is True
    assert r_win["preferred_asset"]["name"] == "Qwen4Console-Setup-v1.2.2.exe"
    assert r_win["portable_asset"]["name"] == "Qwen4Console-Portable-v1.2.2-win64.zip"

    # 2. macOS Apple Silicon: writable .app prefers .tar.gz auto-upgrade, keeps .dmg as installer
    mac_bin = tmp_path / "Applications" / "Qwen4Console.app" / "Contents" / "MacOS" / "Qwen4Console"
    mac_bin.parent.mkdir(parents=True)
    mac_bin.write_text("", encoding="utf-8")
    r_mac_arm = parse_release_payload(
        release_data, "CleoCheng/qwen4-colab-console", current_version="1.2.1",
        target_platform="darwin", target_arch="arm64", frozen_override=True, exe_path_override=mac_bin,
    )
    assert r_mac_arm["can_auto_upgrade"] is True
    assert r_mac_arm["installer_asset"]["name"] == "Qwen4Console-Setup-v1.2.2-macos-arm64.dmg"
    assert r_mac_arm["preferred_asset"]["name"] == "Qwen4Console-v1.2.2-macos-arm64.tar.gz"

    # 3. macOS Intel (source / non-frozen): strictly picks x86_64 .dmg (never arm64)
    r_mac_x64 = parse_release_payload(
        release_data, "CleoCheng/qwen4-colab-console", current_version="1.2.1",
        target_platform="darwin", target_arch="x86_64", frozen_override=False,
    )
    assert r_mac_x64["can_auto_upgrade"] is False
    assert r_mac_x64["preferred_asset"]["name"] == "Qwen4Console-Setup-v1.2.2-macos-x86_64.dmg"
    assert r_mac_x64["portable_asset"]["name"] == "Qwen4Console-v1.2.2-macos-x86_64.tar.gz"

    # 4. Linux x86_64 Debian vs RPM vs writable user install
    r_deb = parse_release_payload(
        release_data, "CleoCheng/qwen4-colab-console", current_version="1.2.1",
        target_platform="linux", target_arch="x86_64", linux_pkg_mgr="deb", frozen_override=False,
    )
    assert r_deb["preferred_asset"]["name"] == "Qwen4Console-Setup-v1.2.2-linux-amd64.deb"

    r_rpm = parse_release_payload(
        release_data, "CleoCheng/qwen4-colab-console", current_version="1.2.1",
        target_platform="linux", target_arch="aarch64", linux_pkg_mgr="rpm", frozen_override=False,
    )
    assert r_rpm["preferred_asset"]["name"] == "Qwen4Console-Setup-v1.2.2-linux-aarch64.rpm"
    assert r_rpm["portable_asset"]["name"] == "Qwen4Console-v1.2.2-linux-arm64.tar.gz"

    lin_bin = tmp_path / "user_opt" / "Qwen4Console" / "Qwen4Console"
    lin_bin.parent.mkdir(parents=True)
    lin_bin.write_text("", encoding="utf-8")
    r_lin_auto = parse_release_payload(
        release_data, "CleoCheng/qwen4-colab-console", current_version="1.2.1",
        target_platform="linux", target_arch="x86_64", linux_pkg_mgr="deb",
        frozen_override=True, exe_path_override=lin_bin,
    )
    assert r_lin_auto["can_auto_upgrade"] is True
    assert r_lin_auto["preferred_asset"]["name"] == "Qwen4Console-v1.2.2-linux-x86_64.tar.gz"

    # 5. Atomic POSIX swap helper script includes rollback & quarantine cleanup
    script = _build_unix_swap_script(
        old_pid=4242,
        new_source=Path("/tmp/Qwen4Console.app"),
        target_dir=Path("/Applications/Qwen4Console.app"),
        relaunch_cmd=["open", "-n", "/Applications/Qwen4Console.app"],
        is_macos_app=True,
    )
    assert "OLD_PID=4242" in script
    assert "xattr -dr com.apple.quarantine" in script
    assert ".upgrade_bak" in script
    assert "nohup open -n /Applications/Qwen4Console.app" in script


def test_account_release_and_release_reprovision_actions(tmp_path: Path, monkeypatch):
    """Verify stop_instance (immediate release) and release_reprovision (release + re-provision)
    cleanly coordinate with AccountPoolManager and RollingScheduler."""
    from app import backend as b

    ctl = b.OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    fake_creds = {
        "type": "authorized_user",
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "GOCSPX-test",
        "refresh_token": "1//test-refresh-token",
    }
    meta = ctl.accounts.save_profile_credentials(fake_creds, {"email": "rel@example.com", "balance_cu": 900.0})
    aid = meta["id"]

    # Seed cached active session
    ctl.accounts._runtime_cache[aid] = {
        "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": "gpu-g4-test"}],
        "kernel_state": "BUSY",
        "account": {"email": "rel@example.com", "balance_cu": 900.0},
    }

    captured_cli: list[tuple[str, str, list[str]]] = []
    spawned_cli: list[tuple[str, str, list[str]]] = []

    monkeypatch.setattr(
        ctl.accounts,
        "_run_profile_cli_capture",
        lambda a_id, worker, _script, args, timeout=45: captured_cli.append((a_id, worker, list(args))) or (0, "[colab] Session terminated."),
    )
    monkeypatch.setattr(
        ctl.accounts,
        "_spawn_profile_detached",
        lambda a_id, worker, _script, args: spawned_cli.append((a_id, worker, list(args))) or 9876,
    )
    monkeypatch.setattr(
        ctl.accounts,
        "poll_account_once",
        lambda a_id, force_account_refresh=False: (
            ctl.accounts._runtime_cache.__setitem__(a_id, {"sessions": [], "kernel_state": "NONE", "account": {"email": "rel@example.com"}})
            or ctl.accounts._runtime_cache[a_id]
        ),
    )

    # 1. Immediate release (`stop_instance`) clears session & marks intentional stop
    res_rel = ctl.accounts_action(aid, "stop_instance")
    assert res_rel["ok"] is True
    assert captured_cli == [(aid, "provision", ["stop-instance"])]
    assert ctl.accounts._runtime_cache[aid]["sessions"] == []

    # 2. Release & immediate re-provision (`release_reprovision`) spawns detached `nightly`
    res_rec = ctl.accounts_action(aid, "release_reprovision")
    assert res_rec["ok"] is True
    assert "9876" in res_rec["message"]
    assert spawned_cli == [(aid, "provision", ["nightly"])]


def test_deploy_qwen4_no_pathlib_name_error():
    """Ensure deploy_qwen4.py compiles cleanly and never references unimported `pathlib.`."""
    import ast

    p = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "deploy_qwen4.py"
    src = p.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(p))
    imported_pathlib = any(
        isinstance(n, ast.Import) and any(a.name == "pathlib" for a in n.names)
        for n in ast.walk(tree)
    )
    if not imported_pathlib:
        assert "pathlib.Path(" not in src, "deploy_qwen4.py uses pathlib.Path without importing pathlib"


def test_sync_ccswitch_syncs_claude_desktop_and_preserves_current(tmp_path, monkeypatch):
    """Ensure sync_ccswitch.py upserts claude, claude-desktop (proxy routes), and codex idempotently."""
    import importlib.util
    import sqlite3

    script_path = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "sync_ccswitch.py"
    spec = importlib.util.spec_from_file_location("sync_ccswitch_mod", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    db_path = tmp_path / "cc-switch.db"
    backup_dir = tmp_path / "backups"
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE providers (
                id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                name TEXT NOT NULL,
                settings_config TEXT NOT NULL,
                website_url TEXT,
                category TEXT,
                created_at INTEGER,
                sort_index INTEGER,
                notes TEXT,
                icon TEXT,
                icon_color TEXT,
                meta TEXT NOT NULL DEFAULT '{}',
                is_current BOOLEAN NOT NULL DEFAULT 0,
                in_failover_queue BOOLEAN NOT NULL DEFAULT 0,
                cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                PRIMARY KEY (id, app_type)
            );
            CREATE TABLE provider_endpoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                url TEXT NOT NULL,
                added_at INTEGER
            );
            INSERT INTO providers (id, app_type, name, settings_config, is_current)
            VALUES ('other', 'claude-desktop', 'Other', '{}', 1);
            """
        )

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"gateway_enabled": True, "sg_fixed_url": "https://example.invalid/qwen"}),
        encoding="utf-8",
    )
    deploy_path = tmp_path / "deploy_result.json"
    deploy_path.write_text(
        json.dumps(
            {
                "api_key": "sk-test-token-placeholder",
                "model_alias": "Qwen4-35B-A3B-Uncensored",
                "ctx_size": 786432,
                "ctx_per_slot": 262144,
                "parallel": 3,
                "kv_type": "q8_0",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(mod, "CONFIG_JSON", cfg_path)
    monkeypatch.setattr(mod, "DEPLOY_JSON", deploy_path)
    monkeypatch.setattr(mod, "DB_PATH", db_path)
    monkeypatch.setattr(mod, "BACKUP_DIR", backup_dir)

    assert mod.main() == 0
    assert mod.main() == 0  # idempotent update path

    with sqlite3.connect(str(db_path)) as conn:
        cur = conn.cursor()
        desktop_row = cur.execute(
            "SELECT name, website_url, is_current, settings_config, meta FROM providers "
            "WHERE id=? AND app_type='claude-desktop'",
            (mod.CLAUDE_DESKTOP_ID,),
        ).fetchone()
        assert desktop_row is not None
        name, site, is_cur, scfg_raw, meta_raw = desktop_row
        assert name == mod.DISPLAY_NAME
        assert site == "https://example.invalid/qwen"
        assert is_cur == 0
        scfg = json.loads(scfg_raw)
        assert scfg["env"]["ANTHROPIC_BASE_URL"] == "https://example.invalid/qwen"
        assert scfg["env"]["ANTHROPIC_MODEL"] == "Qwen4-35B-A3B-Uncensored"
        assert scfg["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "131072"
        meta = json.loads(meta_raw)
        assert meta["claudeDesktopMode"] == "proxy"
        assert meta["apiFormat"] == "anthropic"
        for slot in mod.CLAUDE_DESKTOP_SLOTS:
            assert meta["claudeDesktopModelRoutes"][slot] == {
                "model": "Qwen4-35B-A3B-Uncensored",
                "labelOverride": "Qwen4-35B-A3B-Uncensored",
                "supports1m": False,
            }
        other_cur = cur.execute(
            "SELECT is_current FROM providers WHERE id='other' AND app_type='claude-desktop'"
        ).fetchone()[0]
        assert other_cur == 1
        eps = [
            r[0]
            for r in cur.execute(
                "SELECT url FROM provider_endpoints WHERE provider_id=? AND app_type='claude-desktop'",
                (mod.CLAUDE_DESKTOP_ID,),
            ).fetchall()
        ]
        assert eps == ["https://example.invalid/qwen"]
        assert list(backup_dir.glob("cc-switch.pre-colab-qwen4-*.db"))


def test_provision_start_cleans_idle_keepalive_and_watchdog_skips(tmp_path, monkeypatch):
    """Ensure starting provisioning cleans stale keepalive + ENABLED marker without writing STOP,
    and watchdog cmd_ensure skips respawning keepalive while colab_provision.pid is alive."""
    import os
    from keepalive import colab_provision as pv

    ka = pv.ka

    ka_dir = tmp_path / "keepalive"
    pv_dir = tmp_path / "provisioner"
    ka_dir.mkdir(parents=True)
    pv_dir.mkdir(parents=True)
    (pv_dir / "colab_provisioner.py").write_text("# stub\n", encoding="utf-8")

    enabled_file = ka_dir / "colab_keepalive.ENABLED"
    pid_file = ka_dir / "colab_keepalive.pid"
    stop_file = ka_dir / "colab_keepalive.STOP"
    wrap_pid = ka_dir / "colab_provision.pid"
    enabled_file.write_text("2026-12-12T00:00:00\n", encoding="utf-8")
    pid_file.write_text("42424\n", encoding="utf-8")
    stop_file.write_text("stale\n", encoding="utf-8")

    monkeypatch.setattr(ka, "HERE", ka_dir)
    monkeypatch.setattr(ka, "PID_FILE", pid_file)
    monkeypatch.setattr(ka, "STOP_FILE", stop_file)
    monkeypatch.setattr(pv, "WORK_DIR", ka_dir)
    monkeypatch.setattr(pv, "WRAPPER_PID", wrap_pid)
    monkeypatch.setattr(pv, "WRAPPER_LOG", ka_dir / "colab_provision.log")

    killed: list[tuple[int, bool]] = []
    stream_killed: list[bool] = []
    monkeypatch.setattr(ka, "get_pid", lambda: 42424 if pid_file.exists() else None)
    monkeypatch.setattr(ka, "kill_pid", lambda pid, tree=False: killed.append((pid, tree)))
    monkeypatch.setattr(ka, "kill_stream", lambda: stream_killed.append(True) or 51515)

    # 1. _cleanup_keepalive_before_release stops loop & stream, removes ENABLED + PID + STOP
    pv._cleanup_keepalive_before_release(reason="provision")
    assert killed == [(42424, True)]
    assert stream_killed == [True]
    assert not enabled_file.exists()
    assert not pid_file.exists()
    assert not stop_file.exists()

    # 2. cmd_start invokes _cleanup_keepalive_before_release before spawning pipeline
    cleanup_reasons: list[str] = []
    monkeypatch.setattr(pv, "_cleanup_keepalive_before_release", lambda reason="release": cleanup_reasons.append(reason))
    monkeypatch.setattr(pv, "provisioner_pid", lambda cfg: None)
    monkeypatch.setattr(pv, "wrapper_pid", lambda: None)
    monkeypatch.setattr(pv, "resolve_provision_gpus", lambda cfg: ({"gpus": "G4"}, ["G4"], []))
    monkeypatch.setattr(ka, "list_sessions", lambda cfg: [])
    monkeypatch.setattr(pv, "sync_provisioner_config", lambda quiet=True: [])

    class _DummyProc:
        pid = 99999

    monkeypatch.setattr(pv.subprocess, "Popen", lambda *a, **kw: _DummyProc())
    cfg = {
        "provisioner_dir": str(pv_dir),
        "provision": {"gpus": "G4", "auto_deploy": True, "auto_keepalive": True},
    }
    pv.cmd_start(cfg)
    assert cleanup_reasons == ["provision"]
    assert wrap_pid.read_text(encoding="utf-8").strip() == "99999"

    # 3. Watchdog cmd_ensure skips respawning keepalive while colab_provision.pid is live
    spawned: list[bool] = []
    monkeypatch.setattr(ka, "pid_running", lambda pid, expected_names=None: pid == 99999)
    monkeypatch.setattr(ka, "get_pid", lambda: None)
    monkeypatch.setattr(ka, "_spawn_loop_process", lambda: spawned.append(True) or 11111)
    monkeypatch.setattr(ka, "_ensure_multi_account_profiles", lambda: None)
    assert ka._is_provisioning_active(ka_dir) is True
    ka.cmd_ensure()
    assert spawned == []


def test_anomaly_monitor_deploy_failed_unpooled_and_exhausted_stop_keepalive(tmp_path: Path):
    """Verify anomaly detection, gateway-unreachable safety guard, auto-redeploy cap (3),
    auto-keepalive suppression on broken VMs, and idle-keepalive cleanup."""
    from app.scheduler import RollingScheduler

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path,
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config({
        "enabled": False,
        "auto_keepalive_enabled": True,
        "auto_reprovision_on_drop": False,
        "auto_heal_anomalies": True,
    })

    def _acct(
        aid,
        *,
        online=True,
        ep="gpu-ep-1",
        gw_ok=False,
        prov=False,
        dep=False,
        dep_phase="done",
        deployed=True,
        dep_err="",
        ka=False,
    ):
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": ([{"name": "auto-g4", "hardware": "G4", "endpoint": ep}] if online else []),
            "gateway_healthy": gw_ok,
            "provision": {"provisioning": prov, "running": prov or dep, "phase": dep_phase},
            "deploy": {"deploying": dep, "deployed": deployed, "phase": dep_phase, "error": dep_err},
            "keepalive": {"running": ka, "manual_stopped": False},
        }

    t0 = 1_750_000_000.0

    # 1. deploy_failed_online: must NOT start keepalive; triggers deploy_now up to 3 attempts
    broken = _acct("a1", online=True, gw_ok=False, dep_phase="deploy_failed", deployed=False, dep_err="WebSocket closed", ka=False)
    sched.tick([broken], now=t0, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [("a1", "deploy_now")]
    dispatched.clear()

    # Cooldown prevents immediate duplicate retry
    sched.tick([broken], now=t0 + 60, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == []

    # Retries #2 and #3 after cooldown
    sched.tick([broken], now=t0 + 200, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [("a1", "deploy_now")]
    dispatched.clear()
    sched.tick([broken], now=t0 + 400, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [("a1", "deploy_now")]
    dispatched.clear()

    # Attempt #4 is exhausted -> NO more deploy_now; if keepalive is running on broken VM, stops it!
    broken_with_ka = _acct("a1", online=True, gw_ok=False, dep_phase="deploy_failed", deployed=False, ka=True)
    sched.tick([broken_with_ka], now=t0 + 700, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [("a1", "keepalive_cleanup")]
    dispatched.clear()

    snap_ex = sched.get_snapshot([broken_with_ka], now=t0 + 705, gateway_enabled=True, gateway_reachable=True)
    assert snap_ex["anomaly_count"] == 1
    assert snap_ex["anomalies"][0]["code"] == "deploy_failed_online"
    assert snap_ex["anomalies"][0]["exhausted"] is True
    assert snap_ex["anomalies"][0]["severity"] == "critical"

    # 2. online_not_in_pool: suppressed when gateway_reachable=False (emits gateway_unreachable warning only)
    unpooled = _acct("a2", online=True, ep="ep-a2", gw_ok=False, dep_phase="done", deployed=True, ka=True)
    sched.tick([unpooled], now=t0 + 1000, gateway_enabled=True, gateway_reachable=False)
    sched.tick([unpooled], now=t0 + 1300, gateway_enabled=True, gateway_reachable=False)
    assert dispatched == []
    snap_gw_down = sched.get_snapshot([unpooled], now=t0 + 1300, gateway_enabled=True, gateway_reachable=False)
    assert [x["code"] for x in snap_gw_down["anomalies"]] == ["gateway_unreachable"]

    # When gateway IS reachable: debounces 120s before triggering deploy_now
    sched.tick([unpooled], now=t0 + 2000, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == []  # first seen unpooled at t0+2000 (<120s)
    sched.tick([unpooled], now=t0 + 2130, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [("a2", "deploy_now")]
    dispatched.clear()

    # Once a2 becomes gateway_healthy -> anomaly & heal counters clear completely
    healthy_a2 = _acct("a2", online=True, ep="ep-a2", gw_ok=True, dep_phase="done", deployed=True, ka=True)
    sched.tick([healthy_a2], now=t0 + 2200, gateway_enabled=True, gateway_reachable=True)
    snap_ok = sched.get_snapshot([healthy_a2], now=t0 + 2205, gateway_enabled=True, gateway_reachable=True)
    assert snap_ok["anomaly_count"] == 0

    # 3. idle_keepalive_offline while provisioning -> cleaned up automatically
    idle_ka = _acct("a3", online=False, prov=True, dep_phase="provisioning", deployed=False, ka=True)
    sched.tick([idle_ka], now=t0 + 2300, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [("a3", "keepalive_cleanup")]
    dispatched.clear()

    # 4. auto_heal_anomalies=False -> still reports anomalies in snapshot but dispatches nothing
    sched.update_config({"auto_heal_anomalies": False})
    broken_a4 = _acct("a4", online=True, ep="ep-a4", gw_ok=False, dep_phase="deploy_failed", deployed=False, ka=False)
    sched.tick([broken_a4], now=t0 + 2400, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == []
    snap_no_heal = sched.get_snapshot([broken_a4], now=t0 + 2400, gateway_enabled=True, gateway_reachable=True)
    assert any(x["account_id"] == "a4" and x["code"] == "deploy_failed_online" for x in snap_no_heal["anomalies"])


def test_deploy_transient_websocket_retry(tmp_path: Path, monkeypatch):
    """Ensure run_deploy automatically retries when deploy_qwen4.py hits a transient WebSocket close."""
    import os
    from keepalive import colab_provision as pv

    ka = pv.ka
    ka_dir = tmp_path / "keepalive"
    pv_dir = tmp_path / "provisioner"
    st_dir = tmp_path / "state"
    ka_dir.mkdir(parents=True)
    pv_dir.mkdir(parents=True)
    st_dir.mkdir(parents=True)
    (pv_dir / "deploy_qwen4.py").write_text("print('ok')\n", encoding="utf-8")
    (pv_dir / "config.json").write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(ka, "HERE", ka_dir)
    monkeypatch.setattr(pv, "WORK_DIR", ka_dir)
    monkeypatch.setattr(pv, "WRAPPER_LOG", ka_dir / "colab_provision.log")
    monkeypatch.setattr(pv, "state_dir", lambda cfg: st_dir)
    monkeypatch.setattr(pv, "sync_provisioner_config", lambda quiet=True: [])
    monkeypatch.setattr(pv, "_resolve_deploy_session", lambda cfg, s: ("auto-g4", ""))
    monkeypatch.setattr(ka, "stream_pid", lambda: None)
    monkeypatch.setattr(ka, "get_remote_kernel_status", lambda cfg: ("IDLE", ""))
    monkeypatch.setattr(ka, "detect_colab_account", lambda cfg: {"email": "test@example.com"})
    monkeypatch.setattr(ka, "list_sessions", lambda cfg: [("auto-g4", "G4", "gpu-g4-1")])
    monkeypatch.setattr(ka, "run_colab", lambda args, cfg, timeout=60: (0, "ok"))
    monkeypatch.setattr(pv.time, "sleep", lambda _s: None)

    exec_calls: list[int] = []

    def fake_exec(cfg, session, deploy_script, deploy_log_path, echo=True, timeout=1200):
        exec_calls.append(len(exec_calls) + 1)
        if len(exec_calls) == 1:
            deploy_log_path.write_text("WebSocketConnectionClosedException: socket is already closed.\n", encoding="utf-8")
            return 1
        deploy_log_path.write_text("DEPLOY OK\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(pv, "_exec_deploy_script", fake_exec)

    cfg = {
        "provisioner_dir": str(pv_dir),
        "gateway_enabled": False,
        "api_key": "",
        "provision": {"auto_keepalive": False, "sync_ccswitch": False},
    }
    ok, _info = pv.run_deploy(cfg, session="auto-g4", auto_keepalive=False, sync_ccswitch=False, echo=False)
    assert ok is True
    assert exec_calls == [1, 2]


def test_oauth_refresh_respects_granted_scopes_and_surfaces_errors(tmp_path: Path, monkeypatch):
    """Ensure OAuth refresh preserves granted scopes (avoiding invalid_scope on minimal-scope
    tokens), retries without scopes on invalid_scope, and surfaces subprocess errors cleanly."""
    from keepalive import colab_keepalive as ka

    # 1. Execute _REFRESH_AUTH_USER_SNIPPET with a fake google-auth Credentials class
    calls: list[dict] = []

    class FakeCreds:
        def __init__(self, info):
            self.info = dict(info)
            self.scopes = info.get("scopes")

        @classmethod
        def from_authorized_user_info(cls, info, scopes=None):
            assert scopes is None, "must not force PUBLIC_SCOPES onto authorized_user credentials"
            return cls(info)

        def refresh(self, _req):
            calls.append(dict(self.info))
            if self.info.get("scopes") and "bad-scope" in self.info["scopes"]:
                raise RuntimeError("invalid_scope: Bad Request")

    ns = {"Credentials": FakeCreds, "Request": lambda: object()}
    exec(ka._REFRESH_AUTH_USER_SNIPPET, ns)
    refresh_fn = ns["_refresh_authorized_user"]

    # Minimal 3-scope credential refreshes directly with its own scopes (no quota_project_id)
    c1 = refresh_fn({
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rtok",
        "quota_project_id": "proj",
        "scopes": ["openid", "https://www.googleapis.com/auth/userinfo.email"],
    })
    assert "quota_project_id" not in c1.info
    assert c1.scopes == ["openid", "https://www.googleapis.com/auth/userinfo.email"]
    assert len(calls) == 1

    # Credential with an ungranted scope retries cleanly with scopes stripped
    calls.clear()
    c2 = refresh_fn({
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rtok",
        "scopes": ["openid", "bad-scope"],
    })
    assert len(calls) == 2
    assert "scopes" in calls[0]
    assert "scopes" not in calls[1]
    assert c2.scopes is None

    # 2. detect_colab_account captures stderr error when subprocess fails and preserves prior cache
    cache_file = tmp_path / "acct_cache.json"
    monkeypatch.setattr(ka, "_sibling_venv_python", lambda _cfg: "python")

    class FakeProc:
        def __init__(self, rc, stdout="", stderr=""):
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    captured_snippets: list[str] = []

    def fake_run_fail(cmd, **_kw):
        captured_snippets.append(cmd[2])
        return FakeProc(1, stdout="", stderr="Traceback...\nRefreshError: invalid_scope: Bad Request\n")

    monkeypatch.setattr(ka.subprocess, "run", fake_run_fail)
    res_err = ka.detect_colab_account({"colab_account": "user@example.com"}, force_refresh=True, cache_path=cache_file)
    assert res_err["balance_cu"] is None
    assert "invalid_scope" in res_err["error"]
    assert "scopes=ca.PUBLIC_SCOPES" not in captured_snippets[0]

    # Seed valid cache; subsequent transient failure keeps cached balance_cu & attaches error
    cache_file.write_text(
        json.dumps({"email": "user@example.com", "balance_cu": 2321.5, "consumption_rate_hourly": 12.35, "fetched_at": 100.0}),
        encoding="utf-8",
    )
    res_fallback = ka.detect_colab_account({"colab_account": "user@example.com"}, force_refresh=True, cache_path=cache_file)
    assert res_fallback["balance_cu"] == 2321.5
    assert "invalid_scope" in res_fallback["error"]
    # Cache file was not overwritten with None
    assert json.loads(cache_file.read_text(encoding="utf-8"))["balance_cu"] == 2321.5


def test_fast_startup_warm_cache_sync_flags_and_parallel_poll(tmp_path: Path, monkeypatch):
    """Ensure restarts warm-load runtime caches with synced=False/syncing=True, fast-path kernel
    checks skip `colab status` subprocess, multi-account polling skips legacy single-account poll,
    `refresh_soft` works, and static HTML action buttons start disabled."""
    from app import backend as bk

    orig_load = bk.ka.load_config
    monkeypatch.setattr(bk.ka, "load_config", lambda: {**orig_load(), "gateway_enabled": True})

    acct_root = tmp_path / "accounts"
    ctl = bk.OpsController(start_pollers=False, accounts_root=acct_root)
    fake_creds = {
        "type": "authorized_user",
        "client_id": "cid-sync",
        "client_secret": "csec-sync",
        "refresh_token": "rt-sync-1234567890",
    }
    meta = ctl.accounts.save_profile_credentials(fake_creds, {"email": "fast@example.com", "balance_cu": 500.0})
    aid = meta["id"]

    # 1. Fast-path poll uses get_remote_kernel_status directly (never spawning get_status_follow)
    follow_called: list[bool] = []
    monkeypatch.setattr(ctl.accounts._ka, "list_sessions", lambda cfg: [("auto-g4", "G4", "gpu-g4-fast")])
    monkeypatch.setattr(
        ctl.accounts._ka,
        "get_remote_kernel_status",
        lambda cfg: ("BUSY", "远端内核真实 BUSY (last_activity=2026-12-14T00:00:00Z, conns=1)"),
    )
    monkeypatch.setattr(
        ctl.accounts._ka,
        "get_status_follow",
        lambda cfg, force_remote=False: follow_called.append(True) or ("BUSY", "slow"),
    )
    monkeypatch.setattr(
        ctl.accounts._ka,
        "detect_colab_account",
        lambda cfg, force_refresh=False, ttl_s=60, cache_path=None: {
            "email": "fast@example.com",
            "balance_cu": 512.5,
            "consumption_rate_hourly": 12.35,
            "eligible_gpus": ["G4"],
            "ineligible_gpus": [],
            "fetched_at": 1797180000.0,
            "error": "",
        },
    )

    polled = ctl.accounts.poll_account_once(aid, force_account_refresh=False)
    assert polled["synced"] is True
    assert polled["kernel_state"] == "BUSY"
    assert polled["conns"] == 1
    assert follow_called == [], "fast path must skip redundant colab status subprocess when remote HTTP succeeds"

    # Also save a gateway warm cache to verify restart warm-loading of gateway_snapshot_cache.json
    ctl._save_disk_gateway_cache({
        "ok": True,
        "gateway_enabled": True,
        "mode": "gateway",
        "url": "https://gw.example.invalid/qwen",
        "status": "ok",
        "healthy_nodes": 1,
        "total_discovered_nodes": 1,
        "nodes": [{"id": "127.0.0.1:18162", "healthy": True, "runtime": {"account": "fast@example.com"}}],
        "slots_by_node": {},
        "updated_at": "2026-12-14 02:00:00",
    })

    # 2. Simulate app restart on same accounts_root: warm cache loads immediately with synced=False & syncing=True
    ctl2 = bk.OpsController(start_pollers=False, accounts_root=acct_root)
    snap_boot = ctl2.get_snapshot()
    assert snap_boot["gateway"]["from_cache"] is True
    assert snap_boot["gateway"]["healthy_nodes"] == 1
    assert snap_boot["sync"]["gateway_ready"] is False
    assert snap_boot["sync"]["accounts_ready"] is False
    assert snap_boot["sync"]["initial_ready"] is False
    assert snap_boot["sync"]["syncing_accounts"] == 1
    a0 = snap_boot["accounts"][0]
    assert a0["id"] == aid
    assert len(a0["sessions"]) == 1 and a0["sessions"][0]["endpoint"] == "gpu-g4-fast"
    assert a0["from_cache"] is True
    assert a0["synced"] is False
    assert a0["syncing"] is True

    # 3. _poll_colab_once skips legacy global ka.list_sessions when multi-account pool has profiles
    legacy_calls: list[bool] = []
    monkeypatch.setattr(bk.ka, "list_sessions", lambda cfg: legacy_calls.append(True) or [])
    monkeypatch.setattr(ctl2.accounts._ka, "list_sessions", lambda cfg: [("auto-g4", "G4", "gpu-g4-fast")])
    monkeypatch.setattr(ctl2.accounts._ka, "get_remote_kernel_status", lambda cfg: ("BUSY", "conns=1"))
    monkeypatch.setattr(
        ctl2.accounts._ka,
        "detect_colab_account",
        lambda cfg, force_refresh=False, ttl_s=60, cache_path=None: {
            "email": "fast@example.com",
            "balance_cu": 512.5,
            "fetched_at": 1797180000.0,
            "error": "",
        },
    )
    monkeypatch.setattr(ctl2, "_poll_gateway_once", lambda: setattr(ctl2, "_gw_ready", True))
    monkeypatch.setattr(ctl2, "_push_local_account_balance", lambda *a, **kw: None)

    ctl2._poll_colab_once()
    assert legacy_calls == [], "multi-account poll must skip slow legacy global keyring poll"
    res_soft = ctl2.run_action("refresh_soft")
    assert res_soft["ok"] is True

    snap_ready = ctl2.get_snapshot()
    assert snap_ready["sync"]["accounts_ready"] is True
    assert snap_ready["sync"]["initial_ready"] is True
    assert snap_ready["sync"]["syncing_accounts"] == 0
    assert snap_ready["accounts"][0]["synced"] is True
    assert snap_ready["accounts"][0]["syncing"] is False

    # 4. Static HTML buttons default to disabled to prevent pre-hydration misclicks
    html = (Path(__file__).resolve().parents[1] / "ui" / "index.html").read_text(encoding="utf-8")
    for btn_id in ("btn-refresh", "btn-batch-prov-start", "btn-prov-start", "btn-stop-instance", "sw-rolling-enabled"):
        assert f'id="{btn_id}"' in html
        line = next(ln for ln in html.splitlines() if f'id="{btn_id}"' in ln)
        assert "disabled" in line, f"{btn_id} should start disabled in index.html"


def test_dual_engine_basalt_resolution_config_and_progress(console_server, tmp_path: Path, monkeypatch):
    """Ensure Basalt Blackwell engine resolution, non-Blackwell llama.cpp fallback,
    backend config validation, and Basalt deploy progress parsing all work cleanly."""
    import importlib.util

    port, token, ctl = console_server
    hdr = {"X-App-Token": token}

    # 1. deploy_qwen4.py engine resolution & param selection
    dq_path = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "deploy_qwen4.py"
    spec = importlib.util.spec_from_file_location("deploy_qwen4_mod", dq_path)
    assert spec and spec.loader
    dq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dq)

    monkeypatch.setattr(dq, "ENGINE_REQUESTED", "auto")
    assert dq.resolve_engine({"cuda_arch": "120", "vram_gib": 95.6}) == "basalt"
    assert dq.resolve_engine({"cuda_arch": "90", "vram_gib": 80.0}) == "llama"
    monkeypatch.setattr(dq, "ENGINE_REQUESTED", "llama")
    assert dq.resolve_engine({"cuda_arch": "120", "vram_gib": 95.6}) == "llama"
    monkeypatch.setattr(dq, "ENGINE_REQUESTED", "basalt")
    assert dq.resolve_engine({"cuda_arch": "90", "vram_gib": 80.0}) == "llama"

    monkeypatch.setattr(dq, "BASALT_PACK_PRESET", "nvfp4_openuncensored")
    monkeypatch.setattr(dq, "KV_TYPE_OVERRIDE", "q8_0")
    monkeypatch.setattr(dq, "CTX_PER_SLOT_OVERRIDE", 524288)
    monkeypatch.setattr(dq, "PARALLEL_OVERRIDE", 2)
    bp = dq.select_basalt_params({"vram_gib": 95.6, "sys_ram_gib": 176.9, "disk_free_gib": 170.0})
    assert bp["engine"] == "basalt"
    assert bp["quant"] == "NVFP4"
    assert bp["ctx_candidates"][0] == 524288
    assert bp["parallel"] == 2
    assert bp["kv_type_candidates"][0] == "int8"
    assert bp["ple_io"] == "ram"
    assert bp["conv_cache_mib"] == 32768

    # Disk space fallback: if disk < 48 GiB, steps down from 43G pack to 32G nvfp4_abliterated
    bp_small_disk = dq.select_basalt_params({"vram_gib": 95.6, "sys_ram_gib": 64.0, "disk_free_gib": 40.0})
    assert bp_small_disk["basalt_pack"] == "nvfp4_abliterated"

    # 2. Backend /api/config validation for engine / basalt_pack / basalt_drafter / kv_type=nvfp4
    from app import backend as bk

    tmp_cfg = tmp_path / "colab_config.json"
    tmp_cfg.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(bk.ka, "CONFIG_FILE", tmp_cfg)
    monkeypatch.setattr(bk.pv, "sync_provisioner_config", lambda quiet=True: [])
    monkeypatch.setattr(ctl, "_poll_gateway_once", lambda: None)

    st_bad, _, _ = _req(port, "POST", "/api/config", headers=hdr, body={"deploy": {"engine": "invalid_eng"}})
    assert st_bad == 400
    st_bad2, _, _ = _req(port, "POST", "/api/config", headers=hdr, body={"deploy": {"basalt_pack": "nope"}})
    assert st_bad2 == 400

    st_ok, _, raw_ok = _req(
        port,
        "POST",
        "/api/config",
        headers=hdr,
        body={
            "deploy": {
                "engine": "basalt",
                "basalt_pack": "mxfp8_abliterated",
                "basalt_drafter": "dmtp",
                "kv_type": "nvfp4",
                "parallel": 2,
                "ctx_per_slot": 524288,
            }
        },
    )
    assert st_ok == 200
    cfg_after = json.loads(raw_ok)["config"]["deploy"]
    assert cfg_after["engine"] == "basalt"
    assert cfg_after["basalt_pack"] == "mxfp8_abliterated"
    assert cfg_after["basalt_drafter"] == "dmtp"
    assert cfg_after["kv_type"] == "nvfp4"

    # 3. _parse_deploy_progress recognizes Basalt stages & curl download progress
    pstate = tmp_path / "pstate"
    ka_dir = tmp_path / "ka"
    pstate.mkdir()
    ka_dir.mkdir()
    (pstate / "deploy.log").write_text(
        "=== [3/6] Installing Basalt (Blackwell native engine) ===\n"
        "Basalt version: v0.7.3\n"
        "=== [4/6] Downloading Basalt model pack (HF) ===\n"
        "Downloading sandpies/Qwen4-35B-A3B-OpenUncensored-Calib-NVFP4-Basalt/Qwen4-35B-A3B-OpenUncensored-Calib-NVFP4-Q8Dense-DFlash2.basalt ...\n"
        "  downloading Qwen4.basalt: 21.50 GiB (210.4 MiB/s, 100s)\n",
        encoding="utf-8",
    )
    prog = ctl.accounts._parse_deploy_progress(pstate, ka_dir, {"phase": "deploying", "deploy_stage": "run_script"})
    assert "Basalt" in prog["title"]
    assert "21.50 GiB" in prog["detail"]
    assert prog["percent"] >= 58


def test_detect_colab_account_401_missing_scopes_and_stale_cache(tmp_path: Path, monkeypatch):
    """Ensure HTTP 401 on ccu-info is never hidden by cached CU balance, missing colaboratory scope
    is surfaced, and subsequent HTTP 200 cleanly clears the unauthorized state."""
    from keepalive import colab_keepalive as ka

    cred_path = tmp_path / "credentials.json"
    cred_path.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rt",
                "scopes": [
                    "openid",
                    "https://www.googleapis.com/auth/userinfo.email",
                    "https://www.googleapis.com/auth/userinfo.profile",
                ],
            }
        ),
        encoding="utf-8",
    )
    cache_path = tmp_path / "colab_account_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "email": "user@example.com",
                "balance_cu": 2108.27,
                "fetched_at": 100.0,
                "error": "",
            }
        ),
        encoding="utf-8",
    )

    assert ka.inspect_credentials_file_scopes(cred_path) == ["colaboratory"]

    monkeypatch.setattr(ka, "_sibling_venv_python", lambda _cfg: sys.executable)

    class _Proc:
        def __init__(self, payload: dict):
            self.returncode = 0
            self.stdout = json.dumps(payload) + "\n"
            self.stderr = ""

    # 1. Live query returns HTTP 401 -> must preserve stale balance AND expose unauthorized + missing_scopes
    monkeypatch.setattr(
        ka.subprocess,
        "run",
        lambda *a, **kw: _Proc(
            {
                "email": "user@example.com",
                "balance_cu": None,
                "consumption_rate_hourly": None,
                "eligible_gpus": [],
                "ineligible_gpus": [],
                "http_status": 401,
                "error": "ccu-info HTTP 401",
            }
        ),
    )
    cfg = {
        "colab_account": "user@example.com",
        "colab_credentials_file": str(cred_path),
        "proxy_env": {},
    }
    res_401 = ka.detect_colab_account(cfg, force_refresh=True, cache_path=cache_path)
    assert res_401["balance_cu"] == 2108.27
    assert res_401["balance_stale"] is True
    assert res_401["auth_status"] == "unauthorized"
    assert res_401["http_status"] == 401
    assert res_401["error"] == "ccu-info HTTP 401"
    assert res_401["missing_scopes"] == ["colaboratory"]

    # Cache file itself persisted unauthorized status so restarts never hide it
    persisted = json.loads(cache_path.read_text(encoding="utf-8"))
    assert persisted["auth_status"] == "unauthorized"
    assert persisted["balance_stale"] is True

    # 2. User re-authorizes with full scopes and ccu-info returns 200 -> clears unauthorized & stale flags
    cred_path.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rt2",
                "scopes": [
                    "openid",
                    "https://www.googleapis.com/auth/userinfo.email",
                    "https://www.googleapis.com/auth/colaboratory",
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ka.subprocess,
        "run",
        lambda *a, **kw: _Proc(
            {
                "email": "user@example.com",
                "balance_cu": 2105.5,
                "consumption_rate_hourly": 0.0,
                "eligible_gpus": ["G4", "H100"],
                "ineligible_gpus": [],
                "http_status": 200,
                "error": "",
            }
        ),
    )
    res_ok = ka.detect_colab_account(cfg, force_refresh=True, cache_path=cache_path)
    assert res_ok["auth_status"] == "ok"
    assert res_ok["http_status"] == 200
    assert res_ok["balance_stale"] is False
    assert res_ok["error"] == ""
    assert res_ok["missing_scopes"] == []
    assert res_ok["balance_cu"] == 2105.5


def test_provisioner_401_log_detection_verify_and_pipe_drainer(tmp_path: Path, monkeypatch):
    """Verify colab_provisioner detects 401 in both stdout and colab.log, does not falsely recover
    when whoami succeeds but Colab API returns 401, and drains large output without pipe deadlock."""
    import importlib.util
    import io
    from datetime import datetime

    script_path = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "colab_provisioner.py"
    spec = importlib.util.spec_from_file_location("colab_provisioner_test_mod", script_path)
    assert spec and spec.loader
    cp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cp)

    # 1. Expanded AUTH_BLOCK_RE catches requests/colab-cli 401 patterns
    assert cp.AUTH_BLOCK_RE.search("requests.exceptions.HTTPError: 401 Client Error: Unauthorized for url")
    assert cp.AUTH_BLOCK_RE.search("Response: 401 Unauthorized")
    assert cp.AUTH_BLOCK_RE.search("<title>Error 401 (Unauthorized)!!1</title>")
    assert not cp.AUTH_BLOCK_RE.search("Backend returned HTTP 503 while allocating G4")

    # 2. _colab_log_recent_401 detects fresh 401, ignores stale 401, and clears on newer 200 OK
    clog = tmp_path / "colab.log"
    now_ts = time.time()
    old_str = datetime.fromtimestamp(now_ts - 600).strftime("%Y-%m-%d %H:%M:%S")
    cur_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    newer_str = datetime.fromtimestamp(now_ts + 2).strftime("%Y-%m-%d %H:%M:%S")

    clog.write_text(f"{old_str},100 - colab_cli.client - DEBUG - Response: 401 Unauthorized\n", encoding="utf-8")
    assert cp._colab_log_recent_401(now_ts - 10, log_path_override=clog) == ""

    clog.write_text(
        f"{old_str},100 - colab_cli.client - DEBUG - Response: 200 OK\n"
        f"{cur_str},200 - colab_cli.client - DEBUG - Response: 401 Unauthorized\n",
        encoding="utf-8",
    )
    hit = cp._colab_log_recent_401(now_ts - 5, log_path_override=clog)
    assert "401 Unauthorized" in hit

    clog.write_text(
        f"{cur_str},200 - colab_cli.client - DEBUG - Response: 401 Unauthorized\n"
        f"{newer_str},300 - colab_cli.client - DEBUG - Response: 200 OK\n",
        encoding="utf-8",
    )
    assert cp._colab_log_recent_401(now_ts - 5, log_path_override=clog) == ""

    # 3. verify_auth_recovered must NOT return True if whoami passes but `colab sessions` returns 401
    log_p = tmp_path / "provisioner.log"
    stop_p = tmp_path / "STOP"

    def _fake_quick_401(_exe, _auth, args, timeout_s=35.0, stdin_text=None):
        if args == ["whoami"]:
            return 0, "Email: user@example.com"
        return 1, "HTTPError: 401 Client Error: Unauthorized"

    monkeypatch.setattr(cp, "_run_quick_colab", _fake_quick_401)
    monkeypatch.setattr(cp, "_colab_log_recent_401", lambda _ts: "")
    rec_fail, diag_fail = cp.verify_auth_recovered("colab", "adc", log_p, stop_p, delays=(0.0, 0.0))
    assert rec_fail is False
    assert "401" in diag_fail

    def _fake_quick_ok(_exe, _auth, args, timeout_s=35.0, stdin_text=None):
        if args == ["whoami"]:
            return 0, "Email: user@example.com"
        return 0, "[colab] No active sessions found on server."

    monkeypatch.setattr(cp, "_run_quick_colab", _fake_quick_ok)
    rec_ok, _ = cp.verify_auth_recovered("colab", "adc", log_p, stop_p, delays=(0.0,))
    assert rec_ok is True

    # 4. _start_pipe_drainer handles >100KB output without losing tail exception text
    big_text = "HEAD_MARKER\n" + ("x" * 150000) + "\nTAIL_401_UNAUTHORIZED_MARKER"
    chunks, th = cp._start_pipe_drainer(io.StringIO(big_text), max_chars=4096)
    th.join(timeout=5.0)
    joined = "".join(chunks)
    assert "HEAD_MARKER" in joined
    assert "TAIL_401_UNAUTHORIZED_MARKER" in joined


def test_scheduler_401_autostop_skip_rolling_and_timeout_loop_anomaly(tmp_path: Path):
    """Verify RollingScheduler raises auth_unauthorized, auto-stops spinning 401 provisioners,
    excludes 401 accounts from rolling/drop recovery, and flags consecutive timeout loops."""
    from app.scheduler import RollingScheduler

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path,
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": ["a_401", "a_ok"],
            "target_concurrent": 1,
            "auto_keepalive_enabled": False,
            "auto_reprovision_on_drop": True,
            "auto_heal_anomalies": True,
        }
    )

    def _make(aid, *, auth_status="ok", prov=False, state="", consec_to=0, missing_scopes=None, online=False):
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": f"ep-{aid}"}] if online else [],
            "gateway_healthy": online,
            "account": {
                "email": f"{aid}@example.com",
                "auth_status": auth_status,
                "http_status": 401 if auth_status == "unauthorized" else 200,
                "error": "ccu-info HTTP 401" if auth_status == "unauthorized" else "",
                "missing_scopes": list(missing_scopes or []),
                "balance_cu": 2000.0,
            },
            "provision": {
                "provisioning": prov,
                "state": state,
                "consecutive_timeouts": consec_to,
                "last_error": "",
            },
            "deploy": {"deploying": False, "deployed": False, "phase": "idle", "error": ""},
            "keepalive": {"running": False, "manual_stopped": False},
        }

    # 1. a_401 is still provisioning -> scheduler flags auth_unauthorized, auto-stops a_401,
    #    and picks healthy a_ok in rolling pool instead of a_401!
    accts = [
        _make("a_401", auth_status="unauthorized", prov=True, missing_scopes=["colaboratory"]),
        _make("a_ok", auth_status="ok", prov=False),
    ]
    snap = sched.get_snapshot(accts, now=1000.0, gateway_enabled=True, gateway_reachable=True)
    anom_401 = snap["per_account"]["a_401"]["anomaly"]
    assert anom_401 is not None
    assert anom_401["code"] == "auth_unauthorized"
    assert anom_401["severity"] == "critical"
    assert "colaboratory" in anom_401["message"]

    sched.tick(accts, now=1000.0, gateway_enabled=True, gateway_reachable=True)
    assert ("a_401", "provision_stop") in dispatched
    assert ("a_ok", "provision_start") in dispatched

    # 2. Even when a_401 is idle (stopped), rolling scheduler NEVER picks a_401
    dispatched.clear()
    accts_idle_401 = [
        _make("a_401", auth_status="unauthorized", prov=False, state="blocked_auth"),
        _make("a_ok", auth_status="ok", prov=True, consec_to=3),
    ]
    snap2 = sched.get_snapshot(accts_idle_401, now=1200.0, gateway_enabled=True, gateway_reachable=True)
    anom_to = snap2["per_account"]["a_ok"]["anomaly"]
    assert anom_to is not None
    assert anom_to["code"] == "provision_timeout_loop"
    assert "3" in anom_to["title"]

    sched.tick(accts_idle_401, now=1200.0, gateway_enabled=True, gateway_reachable=True)
    assert all(aid != "a_401" for aid, _ in dispatched)


def test_account_reauth_clears_blocked_auth_and_batch_skips_401(tmp_path: Path, monkeypatch):
    """Verify batch provision_start_all skips 401 accounts and saving fresh credentials clears blocked_auth."""
    from app.backend import OpsController

    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    bad_creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-bad",
        "scopes": ["openid", "https://www.googleapis.com/auth/userinfo.email"],
    }
    good_creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-good",
        "scopes": [
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/colaboratory",
        ],
    }
    m1 = ctl.accounts.save_profile_credentials(
        bad_creds,
        {"email": "bad@example.com", "auth_status": "unauthorized", "http_status": 401, "error": "ccu-info HTTP 401"},
    )
    m2 = ctl.accounts.save_profile_credentials(
        good_creds,
        {"email": "good@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 500.0},
    )
    pstate1 = ctl.accounts.profile_dir(m1["id"]) / "provisioner_state"
    (pstate1 / "status.json").write_text(json.dumps({"state": "blocked_auth", "last_error": "HTTP 401"}), encoding="utf-8")
    (pstate1 / "pipeline_status.json").write_text(json.dumps({"phase": "blocked_auth"}), encoding="utf-8")

    started: list[str] = []
    monkeypatch.setattr(
        ctl.accounts,
        "run_account_action",
        lambda aid, act: started.append(f"{aid}:{act}") or {"ok": True, "message": "ok"},
    )
    res = ctl.accounts.run_batch_action("provision_start_all")
    assert res["ok"] is True
    assert started == [f"{m2['id']}:provision_start"]
    assert res["skipped"] == 1

    # Re-authorizing m1 with valid 6-scope creds clears blocked_auth in status.json & pipeline_status.json
    ctl.accounts.save_profile_credentials(
        good_creds,
        {"email": "bad@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 1200.0, "error": ""},
    )
    st_after = json.loads((pstate1 / "status.json").read_text(encoding="utf-8"))
    pipe_after = json.loads((pstate1 / "pipeline_status.json").read_text(encoding="utf-8"))
    assert st_after["state"] == "reauthorized"
    assert pipe_after["phase"] == "idle"
    snaps = {x["id"]: x for x in ctl.accounts.get_accounts_snapshot()}
    assert snaps[m1["id"]]["account"]["missing_scopes"] == []
    assert snaps[m1["id"]]["account"]["auth_status"] == "ok"


def test_keepalive_skips_during_active_deploy_and_exec_kills_zombie_ws_thread(tmp_path: Path, monkeypatch):
    """Verify:
    1. keepalive skips kernel_keepalive & watchdog cmd_ensure while pipeline_status.json phase=='deploying'.
    2. _exec_deploy_script uses non-blocking stdout pumping, detects a child that prints
       'RuntimeError: Connection was lost.' and leaks a thread without exiting, force-kills it
       within zombie_grace_s, and returns rc=-3 (classified as transient for auto-retry).
    3. _exec_deploy_script also catches total silent startup stall (rc=-4).
    """
    import os
    from keepalive import colab_provision as pv

    ka = pv.ka
    ka_dir = tmp_path / "keepalive"
    pstate = tmp_path / "provisioner_state"
    ka_dir.mkdir(parents=True)
    pstate.mkdir(parents=True)

    # 1. Active deploy blocks kernel_keepalive and _is_provisioning_active
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "deploying", "deploy_pid": os.getpid()}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ka, "HERE", ka_dir)
    monkeypatch.setattr(ka, "LOG_FILE", ka_dir / "colab_keepalive.log")
    monkeypatch.setattr(ka, "STREAM_PID", ka_dir / "colab_stream.pid")
    monkeypatch.setattr(ka, "pid_running", lambda pid, expected_names=None: pid == os.getpid())

    attached: list[bool] = []
    monkeypatch.setattr(ka, "attach_stream", lambda _cfg: attached.append(True) or (123, "ok"))
    monkeypatch.setattr(ka, "get_status_follow", lambda _cfg, force_remote=True: ("IDLE", "idle"))

    cfg_ka = {"provisioner_state_dir": str(pstate), "session": "auto-g4"}
    assert ka._is_deploying_active(ka_dir, cfg_ka) is True
    assert ka._is_provisioning_active(ka_dir) is True
    ka.kernel_keepalive(cfg_ka)
    assert attached == []

    # 2. _is_transient_deploy_error covers "Connection was lost" & watchdog/stall markers
    assert pv._is_transient_deploy_error("RuntimeError: Connection was lost.") is True
    assert pv._is_transient_deploy_error("[WATCHDOG] force-killed PID 123") is True
    assert pv._is_transient_deploy_error("[STALL] no startup banner") is True

    # 3. _exec_deploy_script kills zombie child that prints fatal error then hangs silently
    zombie_script = tmp_path / "zombie_cli.py"
    zombie_script.write_text(
        "import sys, time\n"
        "print('RuntimeError: Connection was lost.', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    silent_script = tmp_path / "silent_cli.py"
    silent_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    # Monkeypatch ka.base_args so _exec_deploy_script launches `sys.executable <helper_script>` directly
    monkeypatch.setattr(ka, "base_args", lambda _cfg: [str(zombie_script)])
    dep_log = pstate / "deploy_zombie.log"
    t0 = time.monotonic()
    rc_z = pv._exec_deploy_script(
        {"colab_exe": sys.executable, "proxy_env": {}},
        "auto-g4",
        zombie_script,
        dep_log,
        echo=False,
        timeout=20,
        zombie_grace_s=0.6,
        startup_stall_s=20.0,
    )
    elapsed_z = time.monotonic() - t0
    assert rc_z == -3
    assert elapsed_z < 8.0
    log_txt = dep_log.read_text(encoding="utf-8")
    assert "Connection was lost." in log_txt
    assert "[WATCHDOG]" in log_txt

    # 4. _exec_deploy_script kills totally silent hung child via startup_stall_s
    monkeypatch.setattr(ka, "base_args", lambda _cfg: [str(silent_script)])
    dep_log2 = pstate / "deploy_stall.log"
    t1 = time.monotonic()
    rc_s = pv._exec_deploy_script(
        {"colab_exe": sys.executable, "proxy_env": {}},
        "auto-g4",
        silent_script,
        dep_log2,
        echo=False,
        timeout=20,
        zombie_grace_s=5.0,
        startup_stall_s=1.0,
    )
    elapsed_s = time.monotonic() - t1
    assert rc_s == -4
    assert elapsed_s < 8.0
    assert "[STALL]" in dep_log2.read_text(encoding="utf-8")


def test_upgrade_resumes_deploy_and_dead_deploy_pid_heals_immediately(tmp_path: Path, monkeypatch):
    """Verify:
    1. collect_upgrade_resume_state distinguishes deploy vs provision; resume_after_upgrade calls deploy_now.
    2. Dead deploy_pid in pipeline_status.json turns phase into deploy_interrupted (never stale 'deploying'),
       ignores stale deploy_result.json older than success.json, and RollingScheduler immediately auto-heals
       via deploy_now without starting empty-VM keepalive.
    3. Even raw dict with deploy.deploying=False + phase='deploying' is not treated as actively deploying.
    """
    import os
    from app.backend import OpsController
    from app.scheduler import RollingScheduler

    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    meta = ctl.accounts.save_profile_credentials(
        creds,
        {"email": "up@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 1500.0},
    )
    aid = meta["id"]
    pdir = ctl.accounts.profile_dir(aid)
    pstate = pdir / "provisioner_state"

    # Seed active online session
    ctl.accounts._runtime_cache[aid] = {
        "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": "gpu-g4-fresh"}],
        "kernel_state": "IDLE",
        "account": {"email": "up@example.com", "auth_status": "ok", "balance_cu": 1500.0},
        "synced": True,
    }

    # 1. Active deploy (live deploy_pid) -> collect_upgrade_resume_state captures deploy=True, provision=False
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "deploying", "deploy_pid": os.getpid(), "updated_at": "2026-12-15T12:19:52"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ctl.accounts._ka, "pid_running", lambda pid, expected_names=None: pid == os.getpid())
    resume_entries = ctl.accounts.collect_upgrade_resume_state()
    assert resume_entries == [{"id": aid, "keepalive": False, "provision": False, "deploy": True}]

    ran_actions: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ctl.accounts,
        "run_account_action",
        lambda a_id, act: ran_actions.append((a_id, act)) or {"ok": True},
    )
    ctl.accounts.resume_after_upgrade(resume_entries)
    assert ran_actions == [(aid, "deploy_now")]

    # 2. Dead deploy_pid + stale deploy_result.json older than success.json -> deploy_interrupted & deployed=False
    old_dep = pstate / "deploy_result.json"
    old_dep.write_text(json.dumps({"engine": "basalt", "claimed_remote_port": 18169}), encoding="utf-8")
    os.utime(old_dep, (1_700_000_000, 1_700_000_000))
    new_succ = pstate / "success.json"
    new_succ.write_text(json.dumps({"succeeded_at": "2026-12-15T12:19:44+08:00"}), encoding="utf-8")
    os.utime(new_succ, (1_700_005_000, 1_700_005_000))

    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "deploying", "deploy_pid": 999999, "updated_at": "2026-12-15T12:19:52"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ctl.accounts._ka, "pid_running", lambda pid, expected_names=None: False)

    snaps = ctl.accounts.get_accounts_snapshot(gateway_enabled=True, gateway_nodes=[])
    acct_snap = snaps[0]
    assert acct_snap["deploy"]["deploying"] is False
    assert acct_snap["deploy"]["phase"] == "deploy_interrupted"
    assert acct_snap["deploy"]["deployed"] is False

    # 3. RollingScheduler immediately heals deploy_interrupted via deploy_now (and does NOT start keepalive)
    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched",
        action_runner=lambda a_id, act: dispatched.append((a_id, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": False,
            "auto_keepalive_enabled": True,
            "auto_reprovision_on_drop": False,
            "auto_heal_anomalies": True,
        }
    )
    sched.tick([acct_snap], now=1_750_000_000.0, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == [(aid, "deploy_now")]

    # 4. Raw stale phase='deploying' with deploying=False must also not fool _is_actively_deploying
    stale_raw = {
        "deploy": {"deploying": False, "phase": "deploying"},
        "provision": {"phase": "deploying"},
    }
    assert RollingScheduler._is_actively_deploying(stale_raw) is False


def test_network_outage_never_misclassified_as_blocked_auth_and_stale_block_autoclears(tmp_path: Path, monkeypatch):
    """Verify:
    1. colab_provisioner classifies 'No valid default credentials' + colab.log ConnectionResetError/SSLEOFError
       as transient_network (NOT blocked_auth), while genuine invalid_grant / 401 stays blocked_auth.
    2. keepalive._classify_auth_status returns 'network_error' (not 'unauthorized') on SSL/proxy/timeout errors.
    3. AccountPoolManager forces live refresh when status.json has blocked_auth and automatically clears
       stale blocked_auth on disk once HTTP 200 / auth_status='ok' is confirmed.
    """
    import importlib.util
    from datetime import datetime
    from app.backend import OpsController
    from app.scheduler import RollingScheduler
    from keepalive import colab_keepalive as ka

    script_path = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "colab_provisioner.py"
    spec = importlib.util.spec_from_file_location("colab_provisioner_net_mod", script_path)
    assert spec and spec.loader
    cp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cp)

    now_ts = time.time()
    cur_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    clog = tmp_path / "colab.log"
    misleading_cli = "No valid default credentials found. To authenticate, run:\n  gcloud auth application-default login"

    # 1a. Proxy/SSL reset during refresh -> classified as network, NOT auth!
    clog.write_text(
        f"{cur_str},114 - colab_cli.auth - WARNING - Failed to refresh token: "
        "('Connection aborted.', ConnectionResetError(10054, 'reset', None, 10054, None))\n",
        encoding="utf-8",
    )
    kind_net, detail_net = cp._classify_network_vs_auth(misleading_cli, now_ts - 5, log_path_override=clog)
    assert kind_net == "network"
    assert "ConnectionResetError" in detail_net

    # check_target_session returns transient_network instead of blocked_auth
    monkeypatch.setattr(cp, "_run_quick_colab", lambda *a, **kw: (1, misleading_cli))
    monkeypatch.setattr(cp, "_resolve_colab_cli_log_path", lambda override=None: override or clog)
    _m, _all, blk, _raw = cp.check_target_session("colab", "adc", {"G4"}, "auto")
    assert blk == "transient_network"

    # verify_auth_recovered flags TRANSIENT_NETWORK so caller retries instead of exiting with blocked_auth
    rec_n, diag_n = cp.verify_auth_recovered("colab", "adc", tmp_path / "pv.log", tmp_path / "STOP", delays=(0.0,))
    assert rec_n is False
    assert diag_n.startswith("TRANSIENT_NETWORK:")

    # 1b. Genuine invalid_grant in colab.log -> still classified as auth (blocked_auth)
    clog.write_text(
        f"{cur_str},200 - colab_cli.auth - WARNING - Failed to refresh token: "
        "('invalid_grant: Bad Request', {'error': 'invalid_grant'})\n",
        encoding="utf-8",
    )
    kind_auth, detail_auth = cp._classify_network_vs_auth(misleading_cli, now_ts - 5, log_path_override=clog)
    assert kind_auth == "auth"
    assert "invalid_grant" in detail_auth
    _m2, _all2, blk2, _raw2 = cp.check_target_session("colab", "adc", {"G4"}, "auto")
    assert blk2 == "blocked_auth"

    # 2. keepalive & scheduler never mark network errors as unauthorized
    assert ka._classify_auth_status(None, "SSLError: Max retries exceeded with url: /token") == "network_error"
    assert ka._classify_auth_status(None, "RefreshError: ('Connection aborted.', ConnectionResetError(10054))") == "network_error"
    assert ka._classify_auth_status(None, "RefreshError: ('invalid_grant: Token has been expired or revoked.')") == "unauthorized"
    assert RollingScheduler._is_auth_unauthorized(
        {"account": {"auth_status": "network_error", "error": "ConnectionResetError"}, "provision": {}}
    ) is False

    # 3. AccountPoolManager auto-clears stale blocked_auth once live poll returns HTTP 200
    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-valid",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    meta = ctl.accounts.save_profile_credentials(
        creds,
        {"email": "net@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 1500.0},
    )
    aid = meta["id"]
    pstate = ctl.accounts.profile_dir(aid) / "provisioner_state"
    (pstate / "status.json").write_text(
        json.dumps({"state": "blocked_auth", "updated_at": "2026-12-17T07:50:35+08:00", "last_error": "No valid default credentials"}),
        encoding="utf-8",
    )
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "blocked_auth", "error": "No valid default credentials"}),
        encoding="utf-8",
    )

    force_flags: list[bool] = []
    monkeypatch.setattr(ctl.accounts._ka, "list_sessions", lambda _cfg: [])
    monkeypatch.setattr(
        ctl.accounts._ka,
        "detect_colab_account",
        lambda _cfg, force_refresh=False, ttl_s=60, cache_path=None: (
            force_flags.append(bool(force_refresh))
            or {
                "email": "net@example.com",
                "balance_cu": 1500.0,
                "auth_status": "ok",
                "http_status": 200,
                "balance_stale": False,
                "checked_at": round(time.time(), 1),
                "error": "",
            }
        ),
    )

    ctl.accounts.poll_account_once(aid, force_account_refresh=False)
    assert force_flags == [True]
    st_after = json.loads((pstate / "status.json").read_text(encoding="utf-8"))
    pipe_after = json.loads((pstate / "pipeline_status.json").read_text(encoding="utf-8"))
    assert st_after["state"] == "idle"
    assert pipe_after["phase"] == "idle"

    snaps = ctl.accounts.get_accounts_snapshot(gateway_enabled=True, gateway_nodes=[])
    assert snaps[0]["provision"]["state"] == "idle"
    assert RollingScheduler._is_auth_unauthorized(snaps[0]) is False


def test_colab_exe_hardening_venv_lookup_provisioner_oserror_and_error_surfacing(tmp_path: Path, monkeypatch):
    """Verify v1.3.5 hardening against misconfigured/blocked colab_exe and silent provisioner crashes:
    1. normalize_colab_exe_path strips quotes, auto-resolves directory -> colab.exe, never accepts bare dirs.
    2. _sibling_venv_python supports standard Windows Python (Scripts/colab.exe -> ../python.exe) & uv tool dir.
    3. colab_provisioner._run_quick_colab catches OSError -> blocked_cli_error; main() logs crashes & CLI errors
       into provisioner.log and status.json instead of dying silently after 'Starting Colab GPU provisioner'.
    4. list_sessions & poll_account_once surface exact CLI OSError causes instead of generic proxy/creds text,
       and save_config auto-heals quoted/dir paths while rejecting nonexistent paths.
    """
    import importlib.util
    import os
    from app.backend import OpsController
    from keepalive import colab_keepalive as ka

    script_path = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "colab_provisioner.py"
    spec = importlib.util.spec_from_file_location("colab_provisioner_cli_mod", script_path)
    assert spec and spec.loader
    cp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cp)

    exe_name = "colab.exe" if os.name == "nt" else "colab"
    py_name = "python.exe" if os.name == "nt" else "python"

    # 1. Standard Python layout: PyDir/python(.exe) + PyDir/Scripts/colab(.exe)
    py_root = tmp_path / "Python312"
    scripts_dir = py_root / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    fake_py = py_root / py_name
    fake_py.write_text("", encoding="utf-8")
    fake_colab = scripts_dir / exe_name
    fake_colab.write_text("", encoding="utf-8")
    empty_dir = tmp_path / "empty_folder"
    empty_dir.mkdir()

    # Quoted path, directory path, and Python root directory all auto-resolve to the real executable file
    assert Path(ka.normalize_colab_exe_path(f'"{fake_colab}"')) == fake_colab
    assert Path(ka.normalize_colab_exe_path(str(scripts_dir))) == fake_colab
    assert Path(ka.normalize_colab_exe_path(str(py_root))) == fake_colab
    assert ka.normalize_colab_exe_path(str(empty_dir)) == ""
    assert ka.normalize_colab_exe_path(str(tmp_path / "nope" / exe_name)) == ""

    if os.name == "nt":
        # Extensionless `colab` next to `colab.exe` prefers `colab.exe`
        extless = scripts_dir / "colab"
        extless.write_text("", encoding="utf-8")
        assert Path(ka.normalize_colab_exe_path(str(extless))) == fake_colab

    # 2. _sibling_venv_python resolves parent python(.exe) for Scripts/colab(.exe)
    found_py = ka._sibling_venv_python({"colab_exe": str(fake_colab)})
    assert found_py is not None and Path(found_py) == fake_py

    # Also resolves uv tool venv python when colab executable is in a trampoline `bin/` directory
    local_bin = tmp_path / "local" / "bin"
    local_bin.mkdir(parents=True)
    trampoline = local_bin / exe_name
    trampoline.write_text("", encoding="utf-8")
    uv_root = tmp_path / "uv_tools"
    uv_py_dir = uv_root / "google-colab-cli" / ("Scripts" if os.name == "nt" else "bin")
    uv_py_dir.mkdir(parents=True)
    uv_py = uv_py_dir / py_name
    uv_py.write_text("", encoding="utf-8")
    monkeypatch.setenv("UV_TOOL_DIR", str(uv_root))
    found_uv_py = ka._sibling_venv_python({"colab_exe": str(trampoline)})
    assert found_uv_py is not None and Path(found_uv_py) == uv_py

    # 3a. provisioner _find_colab_exe resolves directory & strips quotes
    assert Path(cp._find_colab_exe(f'"{scripts_dir}"')) == fake_colab

    # 3b. provisioner _run_quick_colab catches OSError -> check_target_session returns blocked_cli_error
    def _raise_perm(*_a, **_kw):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(cp.subprocess, "run", _raise_perm)
    rc_q, out_q = cp._run_quick_colab(str(fake_colab), "adc", ["sessions"])
    assert rc_q == 127
    assert "PermissionError" in out_q
    _m, _all, blk, raw_b = cp.check_target_session(str(fake_colab), "adc", {"G4"}, "auto")
    assert blk == "blocked_cli_error"
    assert "PermissionError" in raw_b

    # 3c. provisioner main() logs STOPPED (blocked_cli_error) to provisioner.log & status.json (no silent exit!)
    st_dir_cli = tmp_path / "prov_cli_err"
    monkeypatch.setattr(
        cp.sys,
        "argv",
        ["colab_provisioner.py", "--gpus", "G4", "--auth", "adc", "--state-dir", str(st_dir_cli), "--colab-exe", str(fake_colab)],
    )
    rc_main_cli = cp.main()
    assert rc_main_cli == 2
    pv_log_cli = (st_dir_cli / "provisioner.log").read_text(encoding="utf-8")
    pv_st_cli = json.loads((st_dir_cli / "status.json").read_text(encoding="utf-8"))
    assert "STOPPED (blocked_cli_error):" in pv_log_cli
    assert "PermissionError" in pv_log_cli
    assert pv_st_cli["state"] == "blocked_cli_error"

    # 3d. provisioner main() catches unexpected runtime exceptions into provisioner.log & status.json
    st_dir_crash = tmp_path / "prov_crash"
    monkeypatch.setattr(cp, "check_target_session", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom-unexpected")))
    monkeypatch.setattr(
        cp.sys,
        "argv",
        ["colab_provisioner.py", "--gpus", "G4", "--auth", "adc", "--state-dir", str(st_dir_crash), "--colab-exe", str(fake_colab)],
    )
    rc_main_crash = cp.main()
    assert rc_main_crash == 1
    pv_log_crash = (st_dir_crash / "provisioner.log").read_text(encoding="utf-8")
    pv_st_crash = json.loads((st_dir_crash / "status.json").read_text(encoding="utf-8"))
    assert "CRASH (unhandled exception): RuntimeError: boom-unexpected" in pv_log_crash
    assert pv_st_crash["state"] == "crashed"

    # 4. list_sessions + poll_account_once + save_config surface real CLI errors cleanly
    monkeypatch.setattr(ka, "run_colab", lambda _args, _cfg, timeout=45: (-2, "PermissionError: [WinError 5] Access is denied"))
    cfg_err = {"colab_exe": str(scripts_dir)}
    assert ka.list_sessions(cfg_err) is None
    assert "文件夹" in cfg_err["_last_list_sessions_error"] or "无权限" in cfg_err["_last_list_sessions_error"]

    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-cli",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    meta = ctl.accounts.save_profile_credentials(
        creds,
        {"email": "cli@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 3991.09},
    )
    aid = meta["id"]
    pstate = ctl.accounts.profile_dir(aid) / "provisioner_state"
    (pstate / "status.json").write_text(
        json.dumps({"state": "blocked_cli_error", "last_error": "OSError launching colab CLI: PermissionError"}),
        encoding="utf-8",
    )
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "failed", "error": "OSError launching colab CLI: PermissionError"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ctl.accounts._ka,
        "detect_colab_account",
        lambda _cfg, force_refresh=False, ttl_s=60, cache_path=None: {
            "email": "cli@example.com",
            "balance_cu": 3991.09,
            "auth_status": "ok",
            "http_status": 200,
            "balance_stale": False,
        },
    )
    ctl.accounts.poll_account_once(aid)
    snaps = ctl.accounts.get_accounts_snapshot(gateway_enabled=False, gateway_nodes=[])
    assert "无法启动 colab CLI" in snaps[0]["error"]
    assert "Colab CLI 无法启动" in snaps[0]["workflow"]["stages"][0]["detail"]
    assert "PermissionError" in snaps[0]["workflow"]["stages"][0]["detail"]

    # save_config normalizes directory -> colab(.exe) and rejects empty dirs
    from app import backend as bk

    cfg_file = tmp_path / "ka_save" / "colab_config.json"
    monkeypatch.setattr(ka, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(bk.ka, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(bk.pv, "sync_provisioner_config", lambda quiet=True: [])
    monkeypatch.setattr(ctl, "_poll_gateway_once", lambda: None)
    monkeypatch.setattr(ctl, "trigger_remote_refresh", lambda: None)
    saved = ctl.save_config({"colab_exe": f'"{scripts_dir}"'})
    assert Path(saved["config"]["colab_exe"]) == fake_colab
    with pytest.raises(ValueError, match="不能填文件夹"):
        ctl.save_config({"colab_exe": str(empty_dir)})
    with pytest.raises(ValueError, match="不存在或无法执行"):
        ctl.save_config({"colab_exe": str(tmp_path / "does_not_exist" / exe_name)})


def test_scheduler_pauses_on_blocked_cli_error_and_resumes_after_autoclear(tmp_path: Path, monkeypatch):
    """Verify v1.3.6:
    1. RollingScheduler skips `blocked_cli_error` accounts in rolling fill & auto_reprovision_on_drop
       (preventing infinite ~81s crash loops) and emits a critical `cli_exec_error` anomaly.
    2. Saving a valid `colab_exe` via save_config OR a live `list_sessions` success automatically
       clears stale `blocked_cli_error` so RollingScheduler resumes immediately.
    """
    import os
    from app import backend as bk
    from app.backend import OpsController
    from app.scheduler import RollingScheduler
    from keepalive import colab_keepalive as ka

    exe_name = "colab.exe" if os.name == "nt" else "colab"
    fake_colab = tmp_path / "bin" / exe_name
    fake_colab.parent.mkdir(parents=True)
    fake_colab.write_text("", encoding="utf-8")

    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-sched-cli",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    meta = ctl.accounts.save_profile_credentials(
        creds,
        {"email": "cli-loop@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 3991.09},
    )
    aid = meta["id"]
    pstate = ctl.accounts.profile_dir(aid) / "provisioner_state"
    (pstate / "status.json").write_text(
        json.dumps({"state": "blocked_cli_error", "last_error": "OSError launching colab CLI: PermissionError: [WinError 5]"}),
        encoding="utf-8",
    )
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "blocked_cli_error", "error": "OSError launching colab CLI: PermissionError: [WinError 5]"}),
        encoding="utf-8",
    )
    ctl.accounts._runtime_cache[aid] = {
        "sessions": [],
        "kernel_state": "ERR",
        "kernel_detail": "无法启动 colab CLI（路径填成了文件夹、无权限或被杀毒软件拦截）",
        "account": {"email": "cli-loop@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 3991.09},
        "error": "无法启动 colab CLI（路径填成了文件夹、无权限或被杀毒软件拦截）",
        "synced": True,
    }

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched",
        action_runner=lambda a_id, act: dispatched.append((a_id, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": [aid],
            "target_concurrent": 1,
            "auto_keepalive_enabled": True,
            "auto_reprovision_on_drop": True,
            "auto_heal_anomalies": True,
        }
    )

    snaps_blocked = ctl.accounts.get_accounts_snapshot(gateway_enabled=False, gateway_nodes=[])
    assert RollingScheduler._is_cli_blocked(snaps_blocked[0]) is True

    # RollingScheduler MUST NOT dispatch provision_start while CLI is blocked, and MUST report cli_exec_error anomaly
    sched.tick(snaps_blocked, now=1_760_000_000.0, gateway_enabled=False, gateway_reachable=True)
    assert dispatched == []
    r_snap = sched.get_snapshot(snaps_blocked, gateway_enabled=False, gateway_reachable=True)
    assert any(a["code"] == "cli_exec_error" and a["account_id"] == aid for a in r_snap["anomalies"])

    # Also verify standalone drop auto-reprovision skips CLI-blocked accounts
    sched._known_online[aid] = "ep-old"
    sched.update_config({"enabled": False, "auto_reprovision_on_drop": True})
    sched.tick(snaps_blocked, now=1_760_000_100.0, gateway_enabled=False, gateway_reachable=True)
    assert dispatched == []

    # 2a. Fixing colab_exe via save_config immediately clears stale blocked_cli_error on disk & cache
    cfg_file = tmp_path / "ka_cfg" / "colab_config.json"
    monkeypatch.setattr(ka, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(bk.ka, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(bk.pv, "sync_provisioner_config", lambda quiet=True: [])
    monkeypatch.setattr(ctl, "_poll_gateway_once", lambda: None)
    monkeypatch.setattr(ctl, "trigger_remote_refresh", lambda: None)
    ctl.save_config({"colab_exe": str(fake_colab)})

    st_cleared = json.loads((pstate / "status.json").read_text(encoding="utf-8"))
    pipe_cleared = json.loads((pstate / "pipeline_status.json").read_text(encoding="utf-8"))
    assert st_cleared["state"] == "idle"
    assert pipe_cleared["phase"] == "idle"

    snaps_ok = ctl.accounts.get_accounts_snapshot(gateway_enabled=False, gateway_nodes=[])
    assert RollingScheduler._is_cli_blocked(snaps_ok[0]) is False

    # RollingScheduler immediately resumes dispatching provision_start once cleared!
    sched.update_config({"enabled": True, "account_ids": [aid], "target_concurrent": 1})
    sched.tick(snaps_ok, now=1_760_000_200.0, gateway_enabled=False, gateway_reachable=True)
    assert dispatched == [(aid, "provision_start")]

    # 2b. Re-seed blocked_cli_error and confirm live poll_account_once (`list_sessions` == []) also auto-clears it
    (pstate / "status.json").write_text(
        json.dumps({"state": "blocked_cli_error", "last_error": "OSError launching colab CLI: WinError 5"}),
        encoding="utf-8",
    )
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "blocked_cli_error", "error": "OSError launching colab CLI: WinError 5"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ctl.accounts._ka, "list_sessions", lambda _cfg: [])
    monkeypatch.setattr(
        ctl.accounts._ka,
        "detect_colab_account",
        lambda _cfg, force_refresh=False, ttl_s=60, cache_path=None: {
            "email": "cli-loop@example.com",
            "balance_cu": 3991.09,
            "auth_status": "ok",
            "http_status": 200,
            "balance_stale": False,
        },
    )
    ctl.accounts.poll_account_once(aid)
    assert json.loads((pstate / "status.json").read_text(encoding="utf-8"))["state"] == "idle"
    assert json.loads((pstate / "pipeline_status.json").read_text(encoding="utf-8"))["phase"] == "idle"


def test_standalone_multi_account_deploy_result_dns_retry_and_pipeline_status(tmp_path: Path, monkeypatch):
    """Verify v1.3.7 fixes for Standalone Mode (gateway_enabled=False):
    1. OpsController.get_snapshot reads per-account `accounts/<id>/provisioner_state/deploy_result.json`
       instead of empty legacy global state dir, populates healthy standalone node(s), Cloudflare URLs,
       API key, Basalt backend_kind, and ignores stale deploy_result.json older than success.json.
    2. deploy_qwen4.verify_endpoints retries Cloudflare DNS propagation (>10 attempts) and records a clear
       DNS propagation note if still resolving inside Colab VM.
    3. colab_provision.cmd_deploy writes standalone-specific pipeline_status.json fields without
       misleading gateway `node_registered=False, healthy_nodes=0` or `port=?`.
    """
    import importlib.util
    import os
    from app import backend as bk
    from app.backend import OpsController
    from keepalive import colab_provision as pv

    # 1. Multi-account standalone snapshot reads account-isolated deploy_result.json (NOT empty global dir!)
    global_ka = tmp_path / "global_ka"
    global_pv = tmp_path / "global_pv"
    global_ka.mkdir(parents=True)
    (global_pv / "state").mkdir(parents=True)
    global_cfg_file = global_ka / "colab_config.json"
    global_cfg_file.write_text(
        json.dumps(
            {
                "gateway_enabled": False,
                "provisioner_dir": str(global_pv),
                "api_key": "",
                "model": "",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(bk.ka, "CONFIG_FILE", global_cfg_file)
    monkeypatch.setattr(bk.ka, "PROVISIONER_DIR", global_pv)
    monkeypatch.setattr(bk.ka, "HERE", global_ka)
    monkeypatch.setattr(bk.ka, "GPU_CACHE", global_ka / "gpu_types_cache.json")

    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-standalone",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    meta = ctl.accounts.save_profile_credentials(
        creds,
        {"email": "solo@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 3991.09},
    )
    aid = meta["id"]
    pstate = ctl.accounts.profile_dir(aid) / "provisioner_state"
    dep_path = pstate / "deploy_result.json"
    dep_path.write_text(
        json.dumps(
            {
                "engine": "basalt",
                "drafter": "dflash2",
                "quant": "NVFP4",
                "ctx_size": 786432,
                "ctx_per_slot": 262144,
                "parallel": 3,
                "kv_type": "nvfp4",
                "model_alias": "Qwen4-35B-A3B-Uncensored",
                "cloudflare_url": "https://test-node.trycloudflare.com",
                "openai_base_url": "https://test-node.trycloudflare.com/v1",
                "anthropic_base_url": "https://test-node.trycloudflare.com",
                "api_key": "sk-standalone-secret",
                "account": "solo@example.com",
                "hardware": {"gpu_name": "NVIDIA RTX PRO 6000 Blackwell", "vram_total_gib": 95.6},
            }
        ),
        encoding="utf-8",
    )
    ctl.accounts._runtime_cache[aid] = {
        "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": "gpu-g4-solo"}],
        "kernel_state": "BUSY",
        "kernel_detail": "远端内核真实 BUSY (conns=1)",
        "account": {"email": "solo@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 3991.09},
        "error": "",
        "synced": True,
    }
    # Legacy global state dir has NO deploy_result.json!
    assert not (global_pv / "state" / "deploy_result.json").exists()

    snap = ctl.get_snapshot()
    assert snap["mode"] == "standalone"
    assert snap["gateway"]["healthy_nodes"] == 1
    assert snap["gateway"]["total_discovered_nodes"] == 1
    assert snap["gateway"]["openai_base_url"] == "https://test-node.trycloudflare.com/v1"
    assert snap["gateway"]["anthropic_base_url"] == "https://test-node.trycloudflare.com"
    assert snap["gateway"]["api_key"] == "sk-standalone-secret"
    assert snap["gateway"]["total_slots"] == 3
    node0 = snap["gateway"]["nodes"][0]
    assert node0["healthy"] is True
    assert node0["backend_kind"] == "basalt"
    assert node0["runtime"]["drafter"] == "dflash2"
    assert node0["access"]["api_key"] == "sk-standalone-secret"
    assert snap["accounts"][0]["gateway_healthy"] is True

    # Stale deploy_result.json older than fresh success.json (>10s) must be ignored
    succ_p = pstate / "success.json"
    succ_p.write_text(json.dumps({"succeeded_at": "2026-12-18T10:00:00+08:00"}), encoding="utf-8")
    os.utime(dep_path, (1_700_000_000, 1_700_000_000))
    os.utime(succ_p, (1_700_005_000, 1_700_005_000))
    snap_stale = ctl.get_snapshot()
    assert snap_stale["gateway"]["healthy_nodes"] == 0
    assert snap_stale["gateway"]["nodes"][0]["healthy"] is False

    # 2. deploy_qwen4.verify_endpoints waits past 10 DNS retries & adds clear note on persistent DNS delay
    dep_script = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "deploy_qwen4.py"
    spec = importlib.util.spec_from_file_location("deploy_qwen4_dns_mod", dep_script)
    assert spec and spec.loader
    dq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dq)
    monkeypatch.setattr(dq.time, "sleep", lambda _s: None)

    pub_calls = {"n": 0}

    def _fake_http_succeed_late(url, payload=None, headers=None, timeout=60):
        if "trycloudflare.com" in url:
            pub_calls["n"] += 1
            if pub_calls["n"] < 12:
                return 0, "<urlopen error [Errno -2] Name or service not known>"
            return 200, {"data": [{"id": "Qwen4-35B-A3B-Uncensored"}]}
        return 200, {"choices": [{"message": {"content": "OK"}}], "content": [{"text": "OK"}]}

    monkeypatch.setattr(dq, "_http_json", _fake_http_succeed_late)
    res_ok = dq.verify_endpoints("https://late-dns.trycloudflare.com", "sk-key")
    assert res_ok["public_tunnel_models"]["status"] == 200
    assert pub_calls["n"] == 12

    monkeypatch.setattr(
        dq,
        "_http_json",
        lambda url, payload=None, headers=None, timeout=60: (
            (0, "<urlopen error [Errno -2] Name or service not known>")
            if "trycloudflare.com" in url
            else (200, {"ok": True})
        ),
    )
    res_dns = dq.verify_endpoints("https://slow-dns.trycloudflare.com", "sk-key")
    assert res_dns["public_tunnel_models"]["status"] == 0
    assert "DNS 仍在传播" in res_dns["public_tunnel_models"].get("note", "")

    # 3. Standalone cmd_deploy writes mode='standalone' & cloudflare_url without misleading gateway fields
    st_out = tmp_path / "pipe_standalone"
    st_out.mkdir()
    monkeypatch.setattr(
        pv,
        "run_deploy",
        lambda *a, **kw: (
            True,
            {
                "session": "auto-g4",
                "mode": "standalone",
                "claimed_port": "",
                "node_registered": False,
                "healthy_nodes": 0,
                "cloudflare_url": "https://test-node.trycloudflare.com",
                "standalone_ready": True,
                "cc_synced": False,
            },
        ),
    )
    pv.cmd_deploy({"provisioner_state_dir": str(st_out), "gateway_enabled": False}, [])
    pipe_done = json.loads((st_out / "pipeline_status.json").read_text(encoding="utf-8"))
    assert pipe_done["phase"] == "done"
    assert pipe_done["mode"] == "standalone"
    assert pipe_done["cloudflare_url"] == "https://test-node.trycloudflare.com"
    assert pipe_done["standalone_ready"] is True
    assert "node_registered" not in pipe_done
    assert "healthy_nodes" not in pipe_done


def test_orphan_release_lock_fallback_412_block_and_fast_provisioner(tmp_path: Path, monkeypatch):
    """Verify v1.3.8 fixes & optimizations:
    1. cmd_stop_instance stops orphan `[?]` sessions using their `endpoint` (never `-s ?`),
       falls back to direct `/tun/m/unassign/<ep>` when CLI fails, and cmd_nightly aborts
       if the old session wasn't actually released (preventing 412 loops).
    2. _resolve_deploy_session adopts orphan `[?]` sessions instead of passing `-s ?`.
    3. ka.list_sessions falls back to direct read-only REST when Windows `settings.json.lock`
       hits `PermissionError: [WinError 5]`.
    4. colab_provisioner:
       - Clean long-queued 503 skips redundant post-503 `colab sessions` and uses short capacity jitter;
       - HTTP 412 with an occupying non-target session (e.g. A100) stops with `blocked_session_limit`;
       - _PersistentColabAssigner caches OAuth token across calls and parses 503 / 412 / 200 cleanly;
       - RollingScheduler skips `blocked_session_limit` and AccountPoolManager auto-clears it once released.
    """
    import importlib.util
    import os
    from app.backend import OpsController
    from app.scheduler import RollingScheduler
    from keepalive import colab_provision as pv
    ka = pv.ka

    # 1a. Orphan session `[?]` -> cmd_stop_instance passes endpoint, NOT "?"
    st_dir = tmp_path / "orphan_state"
    st_dir.mkdir()
    ka_dir = tmp_path / "orphan_ka"
    ka_dir.mkdir()
    monkeypatch.setattr(ka, "HERE", ka_dir)
    monkeypatch.setattr(ka, "PID_FILE", ka_dir / "colab_keepalive.pid")
    monkeypatch.setattr(ka, "STREAM_PID", ka_dir / "colab_stream.pid")
    monkeypatch.setattr(ka, "STOP_FILE", ka_dir / "colab_keepalive.STOP")
    monkeypatch.setattr(pv, "WRAPPER_LOG", ka_dir / "colab_provision.log")
    monkeypatch.setattr(ka, "get_pid", lambda: None)
    monkeypatch.setattr(ka, "kill_stream", lambda: None)

    orig_list_sessions = ka.list_sessions
    stop_cmds: list[list[str]] = []
    monkeypatch.setattr(ka, "list_sessions", lambda _cfg: [("?", "A100", "gpu-a100-ep1")])
    monkeypatch.setattr(
        ka,
        "run_colab",
        lambda args, _cfg, timeout=90: stop_cmds.append(list(args)) or (0, "[colab] Session terminated."),
    )
    cfg_orph = {"session": "auto-g4", "provisioner_state_dir": str(st_dir), "provision": {"session_prefix": "auto"}}
    rc_stop = pv.cmd_stop_instance(cfg_orph)
    assert rc_stop == 0
    assert stop_cmds == [["stop", "-s", "gpu-a100-ep1"]]

    # 1b. Direct `/tun/m/unassign/<ep>` fallback when `colab stop` fails (e.g. WinError 5 on .lock)
    direct_unassigned: list[str] = []
    monkeypatch.setattr(ka, "run_colab", lambda args, _cfg, timeout=90: (1, "PermissionError: [WinError 5] settings.json.lock"))
    monkeypatch.setattr(
        ka,
        "unassign_endpoint_via_direct_api",
        lambda _cfg, ep, timeout=30: direct_unassigned.append(ep) or (True, f"unassigned {ep}"),
    )
    rc_fb = pv.cmd_stop_instance(cfg_orph)
    assert rc_fb == 0
    assert direct_unassigned == ["gpu-a100-ep1"]

    # 1c. cmd_nightly aborts (does NOT call cmd_start) if session remains alive after release attempts
    started_after_nightly: list[bool] = []
    monkeypatch.setattr(pv.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ka, "unassign_endpoint_via_direct_api", lambda _cfg, ep, timeout=30: (False, "denied"))
    monkeypatch.setattr(pv, "cmd_start", lambda _cfg: started_after_nightly.append(True))
    with pytest.raises(SystemExit) as exc_n:
        pv.cmd_nightly(cfg_orph)
    assert exc_n.value.code == 1
    assert started_after_nightly == []

    # 2. _resolve_deploy_session adopts orphan `[?]` instead of returning "?"
    adopted_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ka,
        "adopt_orphan_session",
        lambda _cfg, ep, desired: adopted_calls.append((ep, desired)) or desired,
    )
    dep_sess, dep_err = pv._resolve_deploy_session(cfg_orph)
    assert dep_err == ""
    assert dep_sess == "auto-a100"
    assert adopted_calls == [("gpu-a100-ep1", "auto-a100")]

    # 3. ka.list_sessions falls back to direct API on Windows `settings.json.lock` WinError 5
    monkeypatch.setattr(ka, "list_sessions", orig_list_sessions)
    lock_tb = "PermissionError: [WinError 5] 拒绝访问。: 'C:\\\\Users\\\\x\\\\settings.json.lock'"
    monkeypatch.setattr(ka, "run_colab", lambda args, _cfg, timeout=45: (1, lock_tb))
    monkeypatch.setattr(
        ka,
        "list_sessions_via_direct_api",
        lambda _cfg, timeout=20: [("auto-g4", "G4", "gpu-g4-live")],
    )
    cfg_lock: dict = {"colab_exe": "colab"}
    sess_res = ka.list_sessions(cfg_lock)
    assert sess_res == [("auto-g4", "G4", "gpu-g4-live")]
    assert cfg_lock["_last_list_sessions_error"] == ""

    # If direct fallback fails too, error text clearly explains `.lock` conflict
    monkeypatch.setattr(ka, "list_sessions_via_direct_api", lambda _cfg, timeout=20: None)
    assert ka.list_sessions(cfg_lock) is None
    assert "锁文件权限冲突" in cfg_lock["_last_list_sessions_error"]

    # 4. colab_provisioner: clean 503 optimization, 412 blocked_session_limit & _PersistentColabAssigner
    script_path = Path(__file__).resolve().parents[2] / "colab-gpu-provisioner" / "colab_provisioner.py"
    spec = importlib.util.spec_from_file_location("colab_provisioner_v138_mod", script_path)
    assert spec and spec.loader
    cp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cp)

    # 4a. _PersistentColabAssigner caches token across calls & handles 503 / 412 / 200
    cred_f = tmp_path / "adc.json"
    cred_f.write_text(
        json.dumps({"type": "authorized_user", "client_id": "cid", "client_secret": "csec", "refresh_token": "rt"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cp, "_resolve_http_proxy_url", lambda: None)
    assigner = cp._PersistentColabAssigner(cred_f)
    assert assigner.available is True

    refresh_cnt = {"n": 0}

    def _fake_refresh(timeout=20.0):
        refresh_cnt["n"] += 1
        assigner._access_token = "tok-cached"
        assigner._token_expires_at = time.time() + 3000.0
        return "tok-cached"

    monkeypatch.setattr(assigner, "_refresh_token", _fake_refresh)
    req_seq = iter([
        (200, "OK", ")]}'\n{\"acc\":\"g4\",\"nbh\":\"x\",\"token\":\"xsrf1\",\"variant\":\"GPU\"}"),
        (503, "Service Unavailable", "Error 503"),
        (200, "OK", ")]}'\n{\"acc\":\"g4\",\"nbh\":\"y\",\"token\":\"xsrf2\",\"variant\":\"GPU\"}"),
        (412, "Precondition Failed", "Error 412"),
    ])

    def _fake_req(method, path, **kw):
        _ = assigner._get_token()
        return next(req_seq)

    monkeypatch.setattr(assigner, "_request_colab", _fake_req)
    rc1, out1, pay1 = assigner.assign("G4", "auto-g4")
    rc2, out2, pay2 = assigner.assign("G4", "auto-g4")
    assert refresh_cnt["n"] == 1
    assert rc1 == 1 and "HTTP 503" in out1 and pay1 is None
    assert cp._is_clean_capacity_rejection(rc1, False, out1) is True
    assert rc2 == 1 and "412" in out2 and pay2 is None
    assert cp.PRECONDITION_412_RE.search(out2) is not None

    # 4b. main() skips redundant post-503 check_target_session and uses short capacity jitter on >=15s 503
    exe_name = "colab.exe" if os.name == "nt" else "colab"
    fake_colab = tmp_path / "bin" / exe_name
    fake_colab.parent.mkdir(parents=True)
    fake_colab.write_text("", encoding="utf-8")

    st_fast = tmp_path / "pv_fast"
    check_calls = {"n": 0}

    def _fake_check_empty(*_a, **_kw):
        check_calls["n"] += 1
        return None, [], None, ""

    class _FakeAssigner503:
        available = True

        def __init__(self, _p):
            pass

        def assign(self, gpu, sess, high_mem=False, timeout_s=120.0):
            return 1, "[colab] Creating session 'auto-g4'...\n[colab] Backend returned HTTP 503 while allocating G4.", None

        def abort_inflight(self):
            pass

        def close(self):
            pass

    mono_vals = iter([100.0, 131.0, 200.0, 231.0])
    sleep_delays: list[float] = []
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(cred_f))
    monkeypatch.setattr(cp, "_PersistentColabAssigner", _FakeAssigner503)
    monkeypatch.setattr(cp, "check_target_session", _fake_check_empty)
    monkeypatch.setattr(cp.time, "monotonic", lambda: next(mono_vals, 300.0))
    monkeypatch.setattr(cp, "_interruptible_sleep", lambda s, _sf: sleep_delays.append(s) or False)
    monkeypatch.setattr(
        cp.sys,
        "argv",
        [
            "colab_provisioner.py",
            "--gpus", "G4",
            "--auth", "adc",
            "--max-attempts", "2",
            "--reconcile-every", "15",
            "--state-dir", str(st_fast),
            "--colab-exe", str(fake_colab),
        ],
    )
    rc_fast = cp.main()
    assert rc_fast == 1
    # Only 1 startup check_target_session (0 redundant post-503 checks across 2 clean 503 attempts!)
    assert check_calls["n"] == 1
    # Both 31s-queued 503s used short capacity delay (2.0-4.5s), NOT 10-20s fail delay!
    assert len(sleep_delays) == 2 and all(2.0 <= d <= 4.5 for d in sleep_delays)

    # 4c. main() stops immediately with blocked_session_limit on HTTP 412 with occupying A100 session
    st_412 = tmp_path / "pv_412"
    a100_sess = [{"name": "?", "endpoint": "gpu-a100-ep1", "hardware": "A100", "shape": "Standard", "variant": "GPU"}]

    class _FakeAssigner412:
        available = True

        def __init__(self, _p):
            pass

        def assign(self, gpu, sess, high_mem=False, timeout_s=120.0):
            return 1, "[colab] Creating session 'auto-g4'...\n[colab] Allocation refused (precondition failed): HTTP 412.", None

        def abort_inflight(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(cp, "_PersistentColabAssigner", _FakeAssigner412)
    monkeypatch.setattr(cp, "check_target_session", lambda *_a, **_kw: (None, a100_sess, None, "[?] gpu-a100-ep1"))
    monkeypatch.setattr(cp.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cp.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        cp.sys,
        "argv",
        ["colab_provisioner.py", "--gpus", "G4", "--auth", "adc", "--state-dir", str(st_412), "--colab-exe", str(fake_colab)],
    )
    rc_412 = cp.main()
    assert rc_412 == 2
    st_412_json = json.loads((st_412 / "status.json").read_text(encoding="utf-8"))
    assert st_412_json["state"] == "blocked_session_limit"
    assert "gpu-a100-ep1" in st_412_json["last_error"]

    # 4d. RollingScheduler skips blocked_session_limit & AccountPoolManager auto-clears it when sessions empty
    ctl = OpsController(start_pollers=False, accounts_root=tmp_path / "accounts")
    creds = {
        "type": "authorized_user",
        "client_id": "cid",
        "client_secret": "csec",
        "refresh_token": "rt-412",
        "scopes": ["openid", "https://www.googleapis.com/auth/colaboratory"],
    }
    meta = ctl.accounts.save_profile_credentials(
        creds,
        {"email": "orphan412@example.com", "auth_status": "ok", "http_status": 200, "balance_cu": 1999.0},
    )
    aid = meta["id"]
    pstate = ctl.accounts.profile_dir(aid) / "provisioner_state"
    (pstate / "status.json").write_text(
        json.dumps({"state": "blocked_session_limit", "last_error": "HTTP 412: A100(gpu-a100-ep1)"}),
        encoding="utf-8",
    )
    (pstate / "pipeline_status.json").write_text(
        json.dumps({"phase": "blocked_session_limit", "error": "HTTP 412: A100(gpu-a100-ep1)"}),
        encoding="utf-8",
    )
    snaps_412 = ctl.accounts.get_accounts_snapshot(gateway_enabled=True, gateway_nodes=[])
    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched412",
        action_runner=lambda a_id, act: dispatched.append((a_id, act)) or {"ok": True},
    )
    sched.update_config({"enabled": True, "account_ids": [aid], "target_concurrent": 1})
    sched.tick(snaps_412, now=1_770_000_000.0, gateway_enabled=True, gateway_reachable=True)
    assert dispatched == []
    rsnap = sched.get_snapshot(snaps_412, gateway_enabled=True, gateway_reachable=True)
    assert any(a["code"] == "session_limit_412" for a in rsnap["anomalies"])

    # Once live poll confirms 0 active sessions, blocked_session_limit auto-clears to idle
    monkeypatch.setattr(ctl.accounts._ka, "list_sessions", lambda _cfg: [])
    monkeypatch.setattr(
        ctl.accounts._ka,
        "detect_colab_account",
        lambda _cfg, force_refresh=False, ttl_s=60, cache_path=None: {
            "email": "orphan412@example.com",
            "balance_cu": 1999.0,
            "auth_status": "ok",
            "http_status": 200,
            "balance_stale": False,
        },
    )
    ctl.accounts.poll_account_once(aid)
    assert json.loads((pstate / "status.json").read_text(encoding="utf-8"))["state"] == "idle"
    assert json.loads((pstate / "pipeline_status.json").read_text(encoding="utf-8"))["phase"] == "idle"


def test_rolling_scheduler_auto_trims_surplus_provisioners_when_target_reached(tmp_path: Path):
    """Verify v1.3.9 surplus provisioner auto-trim:
    1. Below target (1 online, target=2): parallel racing provisioners are NOT stopped (faster first-N grab).
    2. Target secured via online+deploying (1 online + 1 deploying == 2): stops surplus in-pool provisioners,
       NEVER stops the deploying account, and NEVER touches out-of-pool manual accounts.
    3. Target met via 2 fresh online accounts: stops all remaining in-pool provisioners.
    4. Pre-warm window (1 fresh + 1 expiring >= 16h): secured_cnt=1 < 2 -> does NOT trim replacement provisioner.
    """
    from app.scheduler import RollingScheduler

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched_trim",
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4"],
            "target_concurrent": 2,
            "max_runtime_hours": 18.0,
            "default_reclaim_hours": 12.0,
            "preempt_lead_hours": 2.0,
            "easy_window_enabled": False,
            "auto_keepalive_enabled": False,
            "auto_reprovision_on_drop": True,
            "auto_heal_anomalies": False,
        }
    )

    def _acct(aid: str, *, online: bool = False, ep: str = "", prov: bool = False, dep: bool = False):
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": ep or f"ep-{aid}"}] if online else [],
            "provision": {"provisioning": prov, "state": "provisioning" if prov else "idle", "phase": "provisioning" if prov else "idle"},
            "deploy": {"deploying": dep, "deployed": online, "phase": "deploying" if dep else ("done" if online else "idle")},
            "keepalive": {"running": online, "manual_stopped": False},
            "gateway_healthy": online,
            "account": {"auth_status": "ok", "http_status": 200},
            "error": "",
        }

    t0 = 1_780_000_000.0

    # 1. Below target (1 online, 3 racing in-pool + 1 out-of-pool) -> DO NOT trim racers!
    sched.tick(
        [
            _acct("a1", online=True),
            _acct("a2", prov=True),
            _acct("a3", prov=True),
            _acct("a4", prov=True),
            _acct("ext1", prov=True),
        ],
        now=t0,
    )
    assert dispatched == []

    # 2. Target secured by 1 online + 1 deploying -> stop surplus a3 & a4, keep a2 deploying & ext1 out-of-pool!
    sched.tick(
        [
            _acct("a1", online=True),
            _acct("a2", dep=True),
            _acct("a3", prov=True),
            _acct("a4", prov=True),
            _acct("ext1", prov=True),
        ],
        now=t0 + 120.0,
    )
    assert dispatched == [("a3", "provision_stop"), ("a4", "provision_stop")]
    dispatched.clear()

    # 3. Both a1 & a2 fresh online, a3 still provisioning -> stop a3 (out-of-pool ext1 untouched)
    sched.tick(
        [
            _acct("a1", online=True),
            _acct("a2", online=True),
            _acct("a3", prov=True),
            _acct("a4"),
            _acct("ext1", prov=True),
        ],
        now=t0 + 300.0,
    )
    assert dispatched == [("a3", "provision_stop")]
    dispatched.clear()

    # 4. Advance 16.5h so a1 enters pre-warm window (18h - 2h = 16h):
    # a2 refreshed recently, a1 is at 16.5h -> secured=1 < target=2 -> a3 replacement MUST NOT be trimmed,
    # and under default parallel_race_enabled=True idle a4 also joins the race!
    sched._instance_starts["a2"]["started_at"] = t0 + 16.0 * 3600
    sched.tick(
        [
            _acct("a1", online=True),
            _acct("a2", online=True),
            _acct("a3", prov=True),
            _acct("a4"),
        ],
        now=t0 + 16.5 * 3600,
    )
    assert ("a3", "provision_stop") not in dispatched
    assert dispatched == [("a4", "provision_start")]


def test_rolling_scheduler_easy_window_rotation_and_timer_reset(tmp_path: Path):
    """Verify daily easy-window (05:00-09:00, 17:00-20:00) early rotation for >=10h online instances:
    1. Parser & matcher support standard, shorthand, Chinese comma, and overnight windows.
    2. Outside easy window (16:30), 11h instances stay untouched (< 16h normal pre-warm).
    3. Inside 17:00-20:00 (17:05), both >=10h instances trigger replacement grabs with distinct log attribution.
    4. Replacement still deploying does NOT retire the old node yet (zero-downtime handover).
    5. Once replacement finishes deploying, oldest >=10h node is retired and replacement keeps a fresh 0h timer.
    6. A replacement that finishes deploying right after 20:00 still cleanly retires the pending old node.
    7. If window ends without winning, surplus window grabber is auto-trimmed and stale markers cleared.
    8. Morning window (05:00-09:00) and solo self-rotate reset timer cleanly.
    """
    from datetime import datetime, timedelta, timezone
    from app.scheduler import RollingScheduler, match_easy_window, parse_easy_windows

    bj_tz = timezone(timedelta(hours=8))

    def _local_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
        return datetime(year, month, day, hour, minute, 0, tzinfo=bj_tz).timestamp()

    # 1. Window parsing & matching
    assert parse_easy_windows("5-9，17:00-20:00") == [(300, 540), (1020, 1200)]
    assert match_easy_window(_local_ts(2026, 12, 29, 5, 0), "05:00-09:00,17:00-20:00") == "05:00-09:00"
    assert match_easy_window(_local_ts(2026, 12, 29, 8, 59), "05:00-09:00,17:00-20:00") == "05:00-09:00"
    assert match_easy_window(_local_ts(2026, 12, 29, 9, 0), "05:00-09:00,17:00-20:00") == ""
    assert match_easy_window(_local_ts(2026, 12, 29, 17, 0), "05:00-09:00,17:00-20:00") == "17:00-20:00"
    assert match_easy_window(_local_ts(2026, 12, 29, 20, 0), "05:00-09:00,17:00-20:00") == ""
    assert match_easy_window(_local_ts(2026, 12, 29, 1, 30), "23:00-02:00") == "23:00-02:00"

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched_win",
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4"],
            "target_concurrent": 2,
            "max_runtime_hours": 18.0,
            "default_reclaim_hours": 24.0,
            "preempt_lead_hours": 2.0,
            "easy_window_enabled": True,
            "easy_windows": "05:00-09:00,17:00-20:00",
            "easy_window_min_hours": 10.0,
            "parallel_race_enabled": False,
            "auto_keepalive_enabled": False,
            "auto_reprovision_on_drop": True,
            "auto_heal_anomalies": False,
        }
    )

    def _acct(aid: str, *, online: bool = False, ep: str = "", prov: bool = False, dep: bool = False):
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": ep or f"ep-{aid}"}] if online else [],
            "provision": {"provisioning": prov, "state": "provisioning" if prov else "idle"},
            "deploy": {"deploying": dep, "deployed": online and not dep, "phase": "deploying" if dep else ("done" if online else "idle")},
            "keepalive": {"running": online, "manual_stopped": False},
            "gateway_healthy": online and not dep,
            "account": {"auth_status": "ok", "http_status": 200},
            "error": "",
        }

    # Seed a1 (started 05:30 -> 11h at 16:30) and a2 (started 06:00 -> 10.5h at 16:30)
    t_seed_a1 = _local_ts(2026, 12, 29, 5, 30)
    t_seed_a2 = _local_ts(2026, 12, 29, 6, 0)
    t_1630 = _local_ts(2026, 12, 29, 16, 30)
    sched._known_online = {"a1": "ep-a1", "a2": "ep-a2"}
    sched._instance_starts = {
        "a1": {"endpoint": "ep-a1", "started_at": t_seed_a1},
        "a2": {"endpoint": "ep-a2", "started_at": t_seed_a2},
    }

    # 2. At 16:30 (outside window): both < 16h normal pre-warm -> NO action
    sched.tick([_acct("a1", online=True), _acct("a2", online=True), _acct("a3"), _acct("a4")], now=t_1630)
    assert dispatched == []

    # 3. At 17:05 (inside 17:00-20:00): both >=10h -> immediately start a3 & a4, do NOT retire a1/a2 yet
    t_1705 = _local_ts(2026, 12, 29, 17, 5)
    ev_res = sched.tick([_acct("a1", online=True), _acct("a2", online=True), _acct("a3"), _acct("a4")], now=t_1705)
    assert dispatched == [("a3", "provision_start"), ("a4", "provision_start")]
    assert "a1@example.com" in ev_res[0]["reason"] and "17:00-20:00" in ev_res[0]["reason"]
    assert "a2@example.com" in ev_res[1]["reason"] and "17:00-20:00" in ev_res[1]["reason"]
    dispatched.clear()

    # Snapshot exposes active_easy_window & window_rotate_due
    rsnap = sched.get_snapshot([_acct("a1", online=True), _acct("a2", online=True), _acct("a3", prov=True), _acct("a4", prov=True)], now=t_1705)
    assert rsnap["active_easy_window"] == "17:00-20:00"
    assert rsnap["per_account"]["a1"]["window_rotate_due"] is True
    assert rsnap["per_account"]["a2"]["window_rotate_due"] is True

    # 4. At 17:15: a3 grabs G4 and is STILL deploying -> do NOT retire a1 yet, do NOT trim a4!
    t_1715 = _local_ts(2026, 12, 29, 17, 15)
    sched.tick(
        [_acct("a1", online=True), _acct("a2", online=True), _acct("a3", online=True, dep=True), _acct("a4", prov=True)],
        now=t_1715,
    )
    assert dispatched == []

    # 5. At 17:18: a3 finishes deploying -> ready_online=3 >= target+1 -> retire oldest a1, keep a2 until a4 finishes!
    t_1718 = _local_ts(2026, 12, 29, 17, 18)
    ev_ret1 = sched.tick(
        [_acct("a1", online=True), _acct("a2", online=True), _acct("a3", online=True, dep=False), _acct("a4", prov=True)],
        now=t_1718,
    )
    assert dispatched == [("a1", "stop_instance")]
    assert "易抢窗口轮换回收" in ev_ret1[0]["reason"]
    assert "a1" not in sched._instance_starts
    # a3 timer started fresh at 17:15 (~0.05h)
    assert abs(sched._instance_starts["a3"]["started_at"] - t_1715) < 5.0
    dispatched.clear()

    # 6. At 20:02 (2 min after window closes): a4 finishes deploying -> pending window-rotate still retires a2!
    t_2002 = _local_ts(2026, 12, 29, 20, 2)
    sched.tick(
        [_acct("a1"), _acct("a2", online=True), _acct("a3", online=True), _acct("a4", online=True, dep=False)],
        now=t_2002,
    )
    assert dispatched == [("a2", "stop_instance")]
    assert "a2" not in sched._window_rotate_pending
    dispatched.clear()

    # 7. Next morning 05:30 (inside 05:00-09:00): a3 has run 12.25h (>=10h), a4 only 9.47h (<10h) -> only 1 replacement!
    t_0530 = _local_ts(2026, 12, 30, 5, 30)
    ev_morn = sched.tick(
        [_acct("a1"), _acct("a2"), _acct("a3", online=True), _acct("a4", online=True)],
        now=t_0530,
    )
    assert len(dispatched) == 1 and dispatched[0][1] == "provision_start"
    assert "05:00-09:00" in ev_morn[0]["reason"] and "a3@example.com" in ev_morn[0]["reason"]
    picked_morn = dispatched[0][0]
    dispatched.clear()

    # If morning window ends at 09:05 without picked_morn winning (a3 is 15.8h < 16h): auto-trim picked_morn & clear pending
    t_0905 = _local_ts(2026, 12, 30, 9, 5)
    sched.tick(
        [
            _acct("a1", prov=(picked_morn == "a1")),
            _acct("a2", prov=(picked_morn == "a2")),
            _acct("a3", online=True),
            _acct("a4", online=True),
        ],
        now=t_0905,
    )
    assert dispatched == [(picked_morn, "provision_stop")]
    assert sched._window_rotate_pending == {}
    dispatched.clear()

    # 8. Solo pool (len(pool_ids) == target == 1): inside 17:00-20:00 with >=10h -> direct stop + re-provision & reset timer
    solo_dispatched: list[tuple[str, str]] = []
    solo = RollingScheduler(
        data_root=tmp_path / "sched_solo_win",
        action_runner=lambda aid, act: solo_dispatched.append((aid, act)) or {"ok": True},
    )
    solo.update_config(
        {
            "enabled": True,
            "account_ids": ["s1"],
            "target_concurrent": 1,
            "max_runtime_hours": 18.0,
            "easy_window_enabled": True,
            "easy_windows": "05:00-09:00,17:00-20:00",
            "easy_window_min_hours": 10.0,
            "parallel_race_enabled": False,
            "auto_keepalive_enabled": False,
        }
    )
    t_solo_start = _local_ts(2026, 12, 29, 7, 0)
    t_solo_1800 = _local_ts(2026, 12, 29, 18, 0)
    solo._known_online = {"s1": "ep-s1-old"}
    solo._instance_starts = {"s1": {"endpoint": "ep-s1-old", "started_at": t_solo_start}}
    solo.tick([_acct("s1", online=True, ep="ep-s1-old")], now=t_solo_1800)
    assert solo_dispatched == [("s1", "stop_instance"), ("s1", "provision_start")]
    assert "s1" not in solo._instance_starts


def test_rolling_scheduler_transient_poll_error_no_false_drop_and_config_event(tmp_path: Path):
    """Verify transient `list_sessions` poll errors NEVER trigger false drop recovery or wipe birth time,
    config parameter edits record an event, and sequential pre-warm logs attribute each due account accurately."""
    from datetime import datetime
    from app.scheduler import RollingScheduler

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched_err",
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4"],
            "target_concurrent": 1,
            "max_runtime_hours": 18.0,
            "preempt_lead_hours": 2.0,
            "easy_window_enabled": False,
            "parallel_race_enabled": False,
            "auto_keepalive_enabled": False,
            "auto_reprovision_on_drop": True,
            "auto_heal_anomalies": False,
        }
    )
    # Updating target_concurrent while staying enabled logs a `config` event
    sched.update_config({"target_concurrent": 2, "preempt_lead_hours": 3.0})
    assert any(ev["kind"] == "config" and "目标并发 2 台" in ev["message"] for ev in sched._events)

    def _acct(aid: str, *, online: bool = False, ep: str = "", prov: bool = False, error: str = "", synced: bool = True):
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": ep or f"ep-{aid}"}] if online else [],
            "provision": {"provisioning": prov},
            "deploy": {"deploying": False, "deployed": online, "phase": "done" if online else "idle"},
            "keepalive": {"running": online, "manual_stopped": False},
            "gateway_healthy": online,
            "account": {"auth_status": "ok", "http_status": 200},
            "error": error,
            "synced": synced,
        }

    t0 = datetime(2026, 12, 29, 10, 0, 0).timestamp()
    # Both a1 & a2 come online
    sched.tick([_acct("a1", online=True), _acct("a2", online=True), _acct("a3"), _acct("a4")], now=t0)
    assert dispatched == []
    a1_birth = sched._instance_starts["a1"]["started_at"]

    # Transient poll error on a1 -> must NOT fire drop recovery or wipe birth time!
    sched.tick(
        [_acct("a1", online=False, error="查询会话失败（检查代理或凭证）"), _acct("a2", online=True), _acct("a3"), _acct("a4")],
        now=t0 + 120,
    )
    assert dispatched == []
    assert "a1" in sched._known_online
    assert sched._instance_starts["a1"]["started_at"] == a1_birth

    # Unsynced boot frame on a2 -> also must NOT fire false drop!
    sched.tick(
        [_acct("a1", online=True), _acct("a2", online=False, synced=False), _acct("a3"), _acct("a4")],
        now=t0 + 180,
    )
    assert dispatched == []
    assert "a2" in sched._known_online

    # Real drop (error == "", synced == True, sessions == []) -> DOES trigger drop recovery!
    sched.tick(
        [_acct("a1", online=True), _acct("a2", online=False, error="", synced=True), _acct("a3"), _acct("a4")],
        now=t0 + 240,
    )
    assert len(dispatched) == 1 and dispatched[0][1] == "provision_start"
    dispatched.clear()

    # Sequential pre-warm log attribution: a1 hits 15.0h first, then a2 hits 15.0h -> 2nd log must name a2, not a1!
    sched2_dispatched: list[tuple[str, str]] = []
    sched2 = RollingScheduler(
        data_root=tmp_path / "sched_attr",
        action_runner=lambda aid, act: sched2_dispatched.append((aid, act)) or {"ok": True},
    )
    sched2.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4"],
            "target_concurrent": 2,
            "max_runtime_hours": 18.0,
            "preempt_lead_hours": 2.0,
            "easy_window_enabled": False,
            "parallel_race_enabled": False,
            "auto_keepalive_enabled": False,
        }
    )
    sched2._known_online = {"a1": "ep-a1", "a2": "ep-a2"}
    sched2._instance_starts = {
        "a1": {"endpoint": "ep-a1", "started_at": t0},
        "a2": {"endpoint": "ep-a2", "started_at": t0 + 1800},
    }
    res1 = sched2.tick(
        [_acct("a1", online=True), _acct("a2", online=True), _acct("a3"), _acct("a4")],
        now=t0 + 16.1 * 3600,
    )
    assert len(res1) == 1 and "a1@example.com" in res1[0]["reason"]
    picked1 = res1[0]["account_id"]

    res2 = sched2.tick(
        [
            _acct("a1", online=True),
            _acct("a2", online=True),
            _acct("a3", prov=(picked1 == "a3")),
            _acct("a4", prov=(picked1 == "a4")),
        ],
        now=t0 + 16.6 * 3600,
    )
    assert len(res2) == 1 and "a2@example.com" in res2[0]["reason"]


def test_rolling_scheduler_parallel_race_and_idle_keepalive_autoclean(tmp_path: Path):
    """Verify v1.3.11 fixes:
    1. Default `parallel_race_enabled=True`: whenever secured capacity < target, ALL eligible idle
       accounts in the rolling pool start racing in parallel (never leaving idle accounts unused),
       and auto-trim immediately stops surplus pollers once secured capacity reaches target.
    2. `idle_keepalive_offline` auto-cleans confirmed-offline idle keepalive EVEN when `provisioning=False`
       (after 120s debounce) AND immediately when provisioning, while ignoring transient poll errors.
    """
    from datetime import datetime
    from app.scheduler import RollingScheduler

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched_par",
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4", "a5"],
            "target_concurrent": 2,
            "max_runtime_hours": 18.0,
            "default_reclaim_hours": 24.0,
            "preempt_lead_hours": 2.0,
            "easy_window_enabled": False,
            "auto_keepalive_enabled": False,
            "auto_reprovision_on_drop": True,
            "auto_heal_anomalies": True,
        }
    )
    assert sched.get_config()["parallel_race_enabled"] is True

    def _acct(
        aid: str,
        *,
        online: bool = False,
        prov: bool = False,
        dep: bool = False,
        ka: bool = False,
        error: str = "",
    ):
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": f"ep-{aid}"}] if online else [],
            "provision": {"provisioning": prov},
            "deploy": {"deploying": dep, "deployed": online and not dep, "phase": "deploying" if dep else ("done" if online else "idle")},
            "keepalive": {"running": ka, "manual_stopped": False},
            "gateway_healthy": online and not dep,
            "account": {"auth_status": "ok", "http_status": 200},
            "error": error,
            "synced": True,
        }

    t0 = datetime(2026, 12, 29, 14, 0, 0).timestamp()
    # Exact live scenario: a3 is online (23.5h expiring), a1 & a5 already provisioning,
    # a2 is idle, and a4 is idle WITH a leftover keepalive running!
    sched._known_online = {"a3": "ep-a3"}
    sched._instance_starts = {"a3": {"endpoint": "ep-a3", "started_at": t0 - 23.5 * 3600}}
    sched.tick(
        [
            _acct("a1", prov=True),
            _acct("a2"),
            _acct("a3", online=True, ka=True),
            _acct("a4", ka=True),
            _acct("a5", prov=True),
        ],
        now=t0,
    )
    # BOTH a2 & a4 start racing in parallel AND a4's idle keepalive is cleaned immediately!
    assert ("a2", "provision_start") in dispatched
    assert ("a4", "provision_start") in dispatched
    assert ("a4", "keepalive_cleanup") in dispatched
    dispatched.clear()

    # a2 grabs a G4 and starts deploying -> secured=1 < 2 -> a1, a4, a5 keep racing!
    sched.tick(
        [
            _acct("a1", prov=True),
            _acct("a2", online=True, dep=True),
            _acct("a3", online=True, ka=True),
            _acct("a4", prov=True),
            _acct("a5", prov=True),
        ],
        now=t0 + 180,
    )
    assert dispatched == []

    # a2 finishes deploying & a1 grabs G4 (deploying) -> secured=2 >= target -> immediately stop a4 & a5!
    sched.tick(
        [
            _acct("a1", online=True, dep=True),
            _acct("a2", online=True, dep=False, ka=True),
            _acct("a3", online=True, ka=True),
            _acct("a4", prov=True),
            _acct("a5", prov=True),
        ],
        now=t0 + 360,
    )
    assert dispatched == [("a4", "provision_stop"), ("a5", "provision_stop")]
    dispatched.clear()

    # 2. Idle (non-provisioning) offline keepalive auto-cleanup after 120s confirmed-offline debounce
    idle_dispatched: list[tuple[str, str]] = []
    sched_idle = RollingScheduler(
        data_root=tmp_path / "sched_idle_ka",
        action_runner=lambda aid, act: idle_dispatched.append((aid, act)) or {"ok": True},
    )
    sched_idle.update_config({"enabled": False, "auto_heal_anomalies": True, "auto_keepalive_enabled": False})

    # Transient poll error must NOT start offline-keepalive timer or kill keepalive
    sched_idle.tick([_acct("b1", online=False, ka=True, error="查询会话失败")], now=t0)
    sched_idle.tick([_acct("b1", online=False, ka=True, error="查询会话失败")], now=t0 + 200)
    assert idle_dispatched == []

    # Clean confirmed-offline polls: starts timer at t0+300, NOT killed at +360 (<120s), AUTO-CLEANED at +425 (>=120s)!
    sched_idle.tick([_acct("b1", online=False, ka=True, error="")], now=t0 + 300)
    assert idle_dispatched == []
    sched_idle.tick([_acct("b1", online=False, ka=True, error="")], now=t0 + 360)
    assert idle_dispatched == []
    sched_idle.tick([_acct("b1", online=False, ka=True, error="")], now=t0 + 425)
    assert idle_dispatched == [("b1", "keepalive_cleanup")]


def test_rolling_scheduler_force_window_rotate_target_count_and_deploy_ready_gate(tmp_path: Path):
    """Verify v1.3.12 guarantees:
    1. Default easy_windows is '07:00-09:00,17:00-19:00', easy_window_target_count=0, easy_window_min_hours=0.0.
    2. Force-rotate (min_hours=0) rotates ANY instance started before the window began (even 2.5h old),
       while freshly grabbed instances inside the window NEVER trigger an infinite rotation loop.
    3. Strict serving-ready gate: old instance is NOT retired during the 7s allocation->deploy handoff
       (`sessions` non-empty + `provisioning=True`), NOT during `deploying=True`, and NOT while
       `gateway_healthy=False` in gateway mode — ONLY once the replacement is truly deployed & healthy!
    4. Configurable `easy_window_target_count=1` rotates only the oldest 1 node when target_concurrent=2.
    """
    from datetime import datetime, timedelta, timezone
    from app.scheduler import DEFAULT_ROLLING_CONFIG, RollingScheduler, sanitize_rolling_config

    assert DEFAULT_ROLLING_CONFIG["easy_window_timezone"] == "UTC+8"
    assert DEFAULT_ROLLING_CONFIG["easy_windows"] == "07:00-09:00,17:00-19:00"
    assert DEFAULT_ROLLING_CONFIG["easy_window_target_count"] == 0
    assert DEFAULT_ROLLING_CONFIG["easy_window_min_hours"] == 0.0
    san = sanitize_rolling_config({})
    assert san["easy_window_timezone"] == "UTC+8"
    assert san["easy_windows"] == "07:00-09:00,17:00-19:00"
    assert san["easy_window_target_count"] == 0
    assert san["easy_window_min_hours"] == 0.0

    bj_tz = timezone(timedelta(hours=8))

    def _ts(day: int, h: int, m: int = 0) -> float:
        return datetime(2026, 12, day, h, m, 0, tzinfo=bj_tz).timestamp()

    def _acct(
        aid: str,
        *,
        online: bool = False,
        prov: bool = False,
        dep: bool = False,
        deployed: bool = False,
        dep_phase: str = "",
        gw_ok: bool = False,
    ):
        phase = dep_phase or ("deploying" if dep else ("done" if deployed else ("provisioning" if prov else "idle")))
        return {
            "id": aid,
            "email": f"{aid}@example.com",
            "enabled": True,
            "sessions": [{"name": "auto-g4", "hardware": "G4", "endpoint": f"ep-{aid}"}] if online else [],
            "provision": {"provisioning": prov, "state": "provisioning" if prov else "idle"},
            "deploy": {"deploying": dep, "deployed": deployed, "phase": phase},
            "keepalive": {"running": online and deployed, "manual_stopped": False},
            "gateway_healthy": gw_ok,
            "account": {"auth_status": "ok", "http_status": 200},
            "error": "",
            "synced": True,
        }

    dispatched: list[tuple[str, str]] = []
    sched = RollingScheduler(
        data_root=tmp_path / "sched_v1312",
        action_runner=lambda aid, act: dispatched.append((aid, act)) or {"ok": True},
    )
    sched.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4"],
            "target_concurrent": 2,
            "max_runtime_hours": 18.0,
            "preempt_lead_hours": 2.0,
            "auto_keepalive_enabled": False,
            "auto_heal_anomalies": False,
        }
    )

    # Seed a1 (started 04:00 -> 3.1h old) and a2 (started 04:30 -> 2.6h old): BOTH < 10h, BOTH started before 07:00!
    sched._known_online = {"a1": "ep-a1", "a2": "ep-a2"}
    sched._instance_starts = {
        "a1": {"endpoint": "ep-a1", "started_at": _ts(30, 4, 0)},
        "a2": {"endpoint": "ep-a2", "started_at": _ts(30, 4, 30)},
    }

    # At 07:05 (inside default 07:00-09:00): force-rotates even though both are only ~3h old!
    sched.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3"),
            _acct("a4"),
        ],
        now=_ts(30, 7, 5),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == [("a3", "provision_start"), ("a4", "provision_start")]
    dispatched.clear()

    # Repro exact 08:59:50 7-second race: a3 JUST got Colab session, prov=True, dep=False, gw_ok=False!
    # Old a1 MUST NOT be retired yet, and a4 MUST NOT be trimmed!
    sched.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, prov=True, dep=False, deployed=False, gw_ok=False),
            _acct("a4", prov=True),
        ],
        now=_ts(30, 7, 20),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == []

    # During 8-min model deployment (`dep=True, gw_ok=False`): a1 STILL MUST NOT be retired!
    sched.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, prov=False, dep=True, deployed=False, gw_ok=False),
            _acct("a4", prov=True),
        ],
        now=_ts(30, 7, 24),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == []

    # Deploy just finished on VM, waiting 1 poll cycle for gateway_healthy=True -> STILL wait!
    sched.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, prov=False, dep=False, deployed=True, dep_phase="done", gw_ok=False),
            _acct("a4", prov=True),
        ],
        now=_ts(30, 7, 27),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == []

    # NOW a3 is truly healthy in gateway (`gw_ok=True`): retire oldest a1, keep a4 racing for a2!
    sched.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, prov=False, dep=False, deployed=True, dep_phase="done", gw_ok=True),
            _acct("a4", prov=True),
        ],
        now=_ts(30, 7, 28),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == [("a1", "stop_instance")]
    dispatched.clear()

    # Now a4 also grabs, deploys & becomes healthy -> retires a2!
    sched.tick(
        [
            _acct("a1"),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, deployed=True, gw_ok=True),
            _acct("a4", online=True, deployed=True, gw_ok=True),
        ],
        now=_ts(30, 7, 45),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == [("a2", "stop_instance")]
    dispatched.clear()

    # At 08:15 (still inside 07:00-09:00!): BOTH a3 (07:20) and a4 (07:45) started INSIDE this window -> ZERO re-rotation!
    sched.tick(
        [
            _acct("a1"),
            _acct("a2"),
            _acct("a3", online=True, deployed=True, gw_ok=True),
            _acct("a4", online=True, deployed=True, gw_ok=True),
        ],
        now=_ts(30, 8, 15),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched == []
    rsnap = sched.get_snapshot(
        [_acct("a1"), _acct("a2"), _acct("a3", online=True, deployed=True, gw_ok=True), _acct("a4", online=True, deployed=True, gw_ok=True)],
        now=_ts(30, 8, 15),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert rsnap["per_account"]["a3"]["window_rotate_due"] is False
    assert rsnap["per_account"]["a4"]["window_rotate_due"] is False

    # 4. Configurable `easy_window_target_count = 1` (with target_concurrent=2): rotates ONLY oldest 1 node!
    dispatched2: list[tuple[str, str]] = []
    sched_one = RollingScheduler(
        data_root=tmp_path / "sched_cnt1",
        action_runner=lambda aid, act: dispatched2.append((aid, act)) or {"ok": True},
    )
    sched_one.update_config(
        {
            "enabled": True,
            "account_ids": ["a1", "a2", "a3", "a4"],
            "target_concurrent": 2,
            "max_runtime_hours": 18.0,
            "easy_window_enabled": True,
            "easy_windows": "17:00-19:00",
            "easy_window_target_count": 1,
            "easy_window_min_hours": 0.0,
            "parallel_race_enabled": True,
            "auto_keepalive_enabled": False,
            "auto_heal_anomalies": False,
        }
    )
    sched_one._known_online = {"a1": "ep-a1", "a2": "ep-a2"}
    sched_one._instance_starts = {
        "a1": {"endpoint": "ep-a1", "started_at": _ts(30, 8, 0)},
        "a2": {"endpoint": "ep-a2", "started_at": _ts(30, 12, 0)},
    }
    # At 17:10: a1 (oldest) rotates; a3 & a4 race in parallel for the 1 replacement slot
    sched_one.tick(
        [_acct("a1", online=True, deployed=True, gw_ok=True), _acct("a2", online=True, deployed=True, gw_ok=True), _acct("a3"), _acct("a4")],
        now=_ts(30, 17, 10),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched2 == [("a3", "provision_start"), ("a4", "provision_start")]
    dispatched2.clear()

    # As soon as a3 grabs & starts deploying -> secured_cnt = a2(non-expiring) + a3(deploying) = 2 >= target -> stop a4!
    sched_one.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, dep=True, deployed=False, gw_ok=False),
            _acct("a4", prov=True),
        ],
        now=_ts(30, 17, 20),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched2 == [("a4", "provision_stop")]
    dispatched2.clear()

    # When a3 becomes healthy -> retire a1, keep a2 untouched (target_count=1 satisfied!)
    sched_one.tick(
        [
            _acct("a1", online=True, deployed=True, gw_ok=True),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, deployed=True, gw_ok=True),
            _acct("a4"),
        ],
        now=_ts(30, 17, 28),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched2 == [("a1", "stop_instance")]
    dispatched2.clear()

    # Next tick at 17:35: a2 (5.6h) stays untouched, NO further rotation!
    sched_one.tick(
        [
            _acct("a1"),
            _acct("a2", online=True, deployed=True, gw_ok=True),
            _acct("a3", online=True, deployed=True, gw_ok=True),
            _acct("a4"),
        ],
        now=_ts(30, 17, 35),
        gateway_enabled=True,
        gateway_reachable=True,
    )
    assert dispatched2 == []


def test_easy_window_timezone_conversion_and_cross_tz_matching(tmp_path: Path):
    """Verify v1.3.13 timezone support:
    1. Pure-stdlib timezone parsing/normalization (UTC+8 default, IANA aliases, fractional offsets, local).
    2. Lossless time-range shifting across timezones (including overnight wrap and midnight 24:00).
    3. Identical physical UTC instant matches equivalent windows across UTC+8, UTC+0, and UTC-5 with
       the exact same `win_start_ts`.
    4. `update_config` auto-shifts windows when only timezone changes, and never double-shifts when UI
       submits both new timezone and already-shifted windows.
    """
    from datetime import datetime, timezone
    from app.scheduler import (
        RollingScheduler,
        match_easy_window_info,
        normalize_easy_window_timezone,
        shift_easy_windows,
    )

    assert normalize_easy_window_timezone("Asia/Shanghai") == "UTC+8"
    assert normalize_easy_window_timezone("America/New_York") == "UTC-5"
    assert normalize_easy_window_timezone("Asia/Kolkata") == "UTC+5:30"
    assert normalize_easy_window_timezone("UTC") == "UTC+0"
    assert normalize_easy_window_timezone("local") == "local"
    assert normalize_easy_window_timezone("invalid-tz") == "UTC+8"

    # Lossless round-trip shifting across timezones (including overnight wrap & midnight 24:00 & half-hour TZ)
    bj_def = "07:00-09:00,17:00-19:00"
    as_utc = shift_easy_windows(bj_def, "UTC+8", "UTC+0")
    assert as_utc == "23:00-01:00,09:00-11:00"
    assert shift_easy_windows(as_utc, "UTC+0", "UTC+8") == bj_def

    as_ny = shift_easy_windows(bj_def, "UTC+8", "UTC-5")
    assert as_ny == "18:00-20:00,04:00-06:00"
    assert shift_easy_windows(as_ny, "UTC-5", "UTC+8") == bj_def

    as_ind = shift_easy_windows("07:00-09:00", "UTC+8", "UTC+5:30")
    assert as_ind == "04:30-06:30"
    assert shift_easy_windows(as_ind, "UTC+5:30", "UTC+8") == "07:00-09:00"

    as_mid = shift_easy_windows("05:00-09:00,17:00-20:00", "UTC+8", "UTC-1")
    assert as_mid == "20:00-24:00,08:00-11:00"
    assert shift_easy_windows(as_mid, "UTC-1", "UTC+8") == "05:00-09:00,17:00-20:00"

    # Same UTC instant: 2026-12-29T23:30:00Z == 2026-12-30 07:30 UTC+8 == 2026-12-29 18:30 UTC-5
    utc_instant = datetime(2026, 12, 29, 23, 30, 0, tzinfo=timezone.utc).timestamp()
    expected_start = datetime(2026, 12, 29, 23, 0, 0, tzinfo=timezone.utc).timestamp()
    m_bj = match_easy_window_info(utc_instant, bj_def, "UTC+8")
    m_utc = match_easy_window_info(utc_instant, as_utc, "UTC+0")
    m_ny = match_easy_window_info(utc_instant, as_ny, "UTC-5")
    assert m_bj == ("07:00-09:00", expected_start)
    assert m_utc == ("23:00-01:00", expected_start)
    assert m_ny == ("18:00-20:00", expected_start)

    # Second half of overnight UTC window: 2026-12-30T00:30:00Z == 2026-12-30 08:30 UTC+8
    utc_instant2 = datetime(2026, 12, 30, 0, 30, 0, tzinfo=timezone.utc).timestamp()
    m_bj2 = match_easy_window_info(utc_instant2, bj_def, "UTC+8")
    m_utc2 = match_easy_window_info(utc_instant2, as_utc, "UTC+0")
    assert m_bj2 == ("07:00-09:00", expected_start)
    assert m_utc2 == ("23:00-01:00", expected_start)

    # Backend update_config auto-shift when only timezone changes, no double-shift when both submitted
    sched = RollingScheduler(data_root=tmp_path / "sched_tz", action_runner=lambda aid, act: {"ok": True})
    cfg1 = sched.update_config({"easy_window_timezone": "UTC-5"})
    assert cfg1["easy_window_timezone"] == "UTC-5"
    assert cfg1["easy_windows"] == "18:00-20:00,04:00-06:00"

    # Explicit UI save with both timezone & already-shifted windows must NOT double-shift
    cfg2 = sched.update_config({"easy_window_timezone": "UTC+9", "easy_windows": "08:00-10:00,18:00-20:00"})
    assert cfg2["easy_window_timezone"] == "UTC+9"
    assert cfg2["easy_windows"] == "08:00-10:00,18:00-20:00"














