#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dreammeet-gateway: Lightweight multi-model LLM reverse-proxy & load balancer.

Designed for Debian 12 VPS (behind Nginx HTTPS termination) using Python 3
standard library only (zero external dependencies).

Key capabilities:
1. Automatic loopback SSH tunnel discovery via Linux `/proc/net/tcp[6]`
   (default: legacy port 18080 + dynamic pool 18100-18199) plus optional
   explicit static backends (`http://host:port`).
2. Active background probing:
   - `GET /health` (with 404 fallback to `/v1/models` for Ollama/custom servers)
   - `GET /v1/models` -> automatic multi-model discovery & aggregation
   - `GET /slots` (optional, llama-server) -> real-time slot capacity & load
3. LLM-aware routing for OpenAI (`/v1/chat/completions`, `/v1/responses`,
   `/v1/completions`, `/v1/embeddings`) and Anthropic (`/v1/messages`,
   `/v1/messages/count_tokens`):
   - Routes by requested `model` field across healthy nodes serving that model
   - Prefix-cache affinity (sticky routing by `X-Session-Id` or conversation
     system+first-user prefix hash) to preserve llama-server RAM KV cache
   - Overflow / cold routing by lowest `(effective_load, latency)` with
     consistent-hash tie-breaking
   - Pre-stream automatic failover (never retries after bytes reach client)
4. Zero-buffering SSE streaming (`HTTPResponse.read1` + `TCP_NODELAY` + flush)
   with immediate upstream socket cancellation on client disconnect.
5. Unified API key validation at gateway + automatic per-node backend key
   selection (supports Bearer and Anthropic x-api-key).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

LOGGER = logging.getLogger("dreammeet.gateway")

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

DEFAULT_CONFIG: dict[str, Any] = {
    "listen_host": "127.0.0.1",
    "listen_port": 18000,
    "discovery_mode": "auto",  # auto (/proc/net/tcp on Linux, probe elsewhere) | proc_net_tcp | probe
    "legacy_ports": [18080],
    "port_pool_start": 18100,
    "port_pool_end": 18199,
    "static_backends": [],  # e.g. ["http://127.0.0.1:19001"]
    "gateway_api_keys": [],  # empty = passthrough client auth; non-empty = enforce at gateway
    "backend_api_keys": [],  # keys tried when probing/forwarding to backends (first matching wins)
    "status_require_auth": True,
    "probe_interval_s": 5.0,
    "probe_timeout_s": 2.5,
    "unhealthy_threshold": 2,
    "connect_timeout_s": 5.0,
    "read_timeout_s": 600.0,
    "max_body_bytes": 67108864,  # 64 MiB
    "default_node_capacity": 4,
    "affinity_ttl_s": 1800.0,
    "affinity_max_entries": 4096,
    "affinity_overflow_delta": 0.5,
    "max_failover_attempts": 2,
    "default_model": "",
    "meta_state_file": "",
    "log_level": "INFO",
}


def parse_port_range(start: int, end: int) -> list[int]:
    if start <= 0 or end <= 0 or end < start:
        return []
    return list(range(start, end + 1))


def parse_proc_net_tcp_lines(lines: list[str], ipv6: bool = False) -> set[int]:
    """Extract listening TCP ports (state 0x0A) bound on loopback or wildcard."""
    ports: set[int] = set()
    for raw in lines[1:]:
        parts = raw.split()
        if len(parts) < 4:
            continue
        state = parts[3].upper()
        if state != "0A":  # TCP_LISTEN
            continue
        local_addr = parts[1]
        if ":" not in local_addr:
            continue
        ip_hex, port_hex = local_addr.rsplit(":", 1)
        ip_u = ip_hex.upper()
        if not ipv6:
            # 127.0.0.1 -> 0100007F (little-endian), 0.0.0.0 -> 00000000
            if ip_u not in ("0100007F", "00000000") and not ip_u.endswith("7F"):
                continue
        else:
            # ::1 -> 00000000000000000000000001000000
            # :: -> 00000000000000000000000000000000
            # ::ffff:127.0.0.1 -> 0000000000000000FFFF00000100007F
            if ip_u not in (
                "00000000000000000000000001000000",
                "00000000000000000000000000000000",
                "0000000000000000FFFF00000100007F",
            ):
                continue
        try:
            ports.add(int(port_hex, 16))
        except ValueError:
            continue
    return ports


def discover_listening_loopback_ports(candidate_ports: set[int]) -> set[int]:
    """Read /proc/net/tcp and /proc/net/tcp6 to find listening ports in O(1)."""
    found: set[int] = set()
    for path_str, is_v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        p = Path(path_str)
        if not p.exists():
            continue
        try:
            lines = p.read_text(encoding="ascii", errors="ignore").splitlines()
            found |= parse_proc_net_tcp_lines(lines, ipv6=is_v6)
        except OSError:
            continue
    return found & candidate_ports


def _extract_text_snippet(value: Any, limit: int = 2048) -> str:
    """Safely extract bounded text from string/list/dict message content (skips base64 blobs)."""
    if isinstance(value, str):
        if len(value) > 4096 and value.startswith("data:image/"):
            return "<image>"
        return value[:limit]
    if isinstance(value, list):
        chunks: list[str] = []
        used = 0
        for item in value:
            if used >= limit:
                break
            if isinstance(item, str):
                part = item[: limit - used]
                chunks.append(part)
                used += len(part)
            elif isinstance(item, dict):
                itype = str(item.get("type") or "")
                if itype in ("image", "image_url", "input_image"):
                    chunks.append("<img:" + hashlib.blake2b(str(item)[:256].encode("utf-8", "ignore"), digest_size=6).hexdigest() + ">")
                    used += 18
                else:
                    text = item.get("text") or item.get("content") or ""
                    if isinstance(text, str):
                        part = text[: limit - used]
                        chunks.append(part)
                        used += len(part)
        return "\n".join(chunks)
    if isinstance(value, dict):
        return _extract_text_snippet(value.get("text") or value.get("content") or "", limit=limit)
    return ""


def compute_affinity_key(
    headers: dict[str, str],
    payload: Optional[dict[str, Any]],
    model: str,
) -> Optional[str]:
    """Compute a stable prefix-cache affinity key for sticky LLM routing.

    Priority:
    1. Explicit sticky header (`X-Session-Id` or `X-Affinity-Key`)
    2. Conversation stable prefix (model + system/instructions + first user turn)
    """
    for hname in ("x-session-id", "x-affinity-key", "x-conversation-id"):
        val = headers.get(hname, "").strip()
        if val:
            return hashlib.blake2b(f"hdr:{model}:{val}".encode("utf-8"), digest_size=16).hexdigest()

    if not isinstance(payload, dict):
        return None

    parts: list[str] = [f"m:{model}"]

    # Anthropic top-level `system` or OpenAI Responses `instructions`
    for sys_key in ("system", "instructions"):
        if sys_key in payload and payload[sys_key]:
            parts.append("sys:" + _extract_text_snippet(payload[sys_key], limit=2048))

    # OpenAI / Anthropic `messages`
    msgs = payload.get("messages")
    if isinstance(msgs, list) and msgs:
        sys_parts: list[str] = []
        first_user = ""
        for msg in msgs[:10]:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "").lower()
            if role in ("system", "developer"):
                sys_parts.append(_extract_text_snippet(msg.get("content"), limit=1024))
            elif role == "user" and not first_user:
                first_user = _extract_text_snippet(msg.get("content"), limit=1024)
        if sys_parts:
            parts.append("msys:" + "\n".join(sys_parts)[:2048])
        if first_user:
            parts.append("u0:" + first_user)

    # OpenAI Responses `input`
    inp = payload.get("input")
    if inp is not None and not msgs:
        if isinstance(inp, str):
            parts.append("in:" + inp[:1024])
        elif isinstance(inp, list):
            for item in inp[:4]:
                if isinstance(item, dict):
                    role = str(item.get("role") or "").lower()
                    parts.append(f"in:{role}:" + _extract_text_snippet(item.get("content"), limit=1024))
                    if role == "user":
                        break
                elif isinstance(item, str):
                    parts.append("in:" + item[:1024])
                    break

    # OpenAI legacy `prompt`
    prompt = payload.get("prompt")
    if prompt is not None and len(parts) == 1:
        parts.append("p:" + _extract_text_snippet(prompt, limit=1024))

    if len(parts) <= 1:
        return None
    raw = "\x1f".join(parts).encode("utf-8", errors="ignore")
    return hashlib.blake2b(raw, digest_size=16).hexdigest()


_ANTHROPIC_MESSAGE_PATHS = frozenset({"/v1/messages", "/v1/messages/count_tokens"})


def _normalize_anthropic_content_blocks(blocks: list[Any]) -> tuple[list[Any], int]:
    """Convert unsupported `tool_reference` blocks into plain `text` blocks without mutating input."""
    replaced = 0
    out: list[Any] = []
    for item in blocks:
        if not isinstance(item, dict):
            out.append(item)
            continue
        if item.get("type") == "tool_reference":
            tool_name = str(item.get("tool_name") or "").strip()
            converted: dict[str, Any] = {
                "type": "text",
                "text": f"Loaded tool: {tool_name}" if tool_name else "Loaded tool",
            }
            if "cache_control" in item:
                converted["cache_control"] = item["cache_control"]
            out.append(converted)
            replaced += 1
            continue
        nested = item.get("content")
        if isinstance(nested, list):
            new_nested, n_rep = _normalize_anthropic_content_blocks(nested)
            if n_rep:
                cloned = dict(item)
                cloned["content"] = new_nested
                out.append(cloned)
                replaced += n_rep
                continue
        out.append(item)
    return (out if replaced else blocks), replaced


def normalize_anthropic_request_body(
    path_only: str,
    body: bytes,
    payload: Optional[dict[str, Any]],
) -> tuple[bytes, Optional[dict[str, Any]], int]:
    """Downgrade Anthropic `tool_reference` content parts to `text` for Jinja-strict backends.

    Returns the original `body` bytes untouched whenever no rewrite is needed so
    non-Anthropic routes and upstream prompt prefix serialization remain byte-identical.
    """
    if path_only not in _ANTHROPIC_MESSAGE_PATHS or not isinstance(payload, dict):
        return body, payload, 0
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return body, payload, 0

    total_replaced = 0
    new_messages: list[Any] = []
    for msg in messages:
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            new_content, n_rep = _normalize_anthropic_content_blocks(msg["content"])
            if n_rep:
                cloned_msg = dict(msg)
                cloned_msg["content"] = new_content
                new_messages.append(cloned_msg)
                total_replaced += n_rep
                continue
        new_messages.append(msg)

    if total_replaced == 0:
        return body, payload, 0

    new_payload = dict(payload)
    new_payload["messages"] = new_messages
    new_body = json.dumps(new_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return new_body, new_payload, total_replaced


def extract_model_ids(models_payload: Any) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse `/v1/models` JSON from llama-server, vLLM, SGLang, Ollama, or OpenAI-compatible servers."""
    ids: list[str] = []
    seen: set[str] = set()
    data_objs: list[dict[str, Any]] = []
    legacy_objs: list[dict[str, Any]] = []

    if not isinstance(models_payload, dict):
        return ids, data_objs, legacy_objs

    raw_data = models_payload.get("data")
    if isinstance(raw_data, list):
        for item in raw_data:
            if isinstance(item, dict):
                mid = str(item.get("id") or "").strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    ids.append(mid)
                    data_objs.append(item)

    raw_models = models_payload.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, dict):
                mid = str(item.get("model") or item.get("name") or item.get("id") or "").strip()
                if mid:
                    legacy_objs.append(item)
                    if mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
                        data_objs.append(
                            {
                                "id": mid,
                                "object": "model",
                                "created": int(time.time()),
                                "owned_by": "dreammeet-gateway",
                            }
                        )
    return ids, data_objs, legacy_objs


_QUANT_RE = re.compile(r"(NVFP4|MXFP8|FP8|Q8_0|Q6_K|Q5_K_M|Q4_K_M|Q4_K_S|IQ4_XS|BF16|F16)", re.IGNORECASE)


def _slot_is_busy(slot: Any) -> bool:
    """Return True if a /slots entry (llama-server int state or Basalt string state) is actively busy."""
    if not isinstance(slot, dict):
        return False
    if slot.get("is_processing"):
        return True
    st = slot.get("state", 0)
    if isinstance(st, str):
        return st.strip().lower() not in ("", "idle", "0", "false", "none")
    return bool(st)


def _extract_props_info(body: Any) -> dict[str, Any]:
    """Extract lightweight runtime specs from llama-server or Basalt `GET /props`."""
    if not isinstance(body, dict):
        return {}
    info: dict[str, Any] = {}
    if isinstance(body.get("basalt"), dict) or str(body.get("build_info") or "").lower().startswith("basalt"):
        info["engine"] = "basalt"
    dgs = body.get("default_generation_settings")
    if isinstance(dgs, dict) and dgs.get("n_ctx"):
        try:
            info["ctx_per_slot"] = int(dgs["n_ctx"])
        except (TypeError, ValueError):
            pass
    if body.get("total_slots"):
        try:
            info["total_slots"] = int(body["total_slots"])
        except (TypeError, ValueError):
            pass
    model_path = str(body.get("model_path") or body.get("model_alias") or "").strip()
    if model_path:
        info["model_path"] = model_path
        m = _QUANT_RE.search(model_path)
        if m:
            info["quant"] = m.group(1).upper()
    modalities = body.get("modalities")
    if isinstance(modalities, dict):
        if "vision" in modalities:
            info["vision_enabled"] = bool(modalities.get("vision"))
        if "audio" in modalities:
            info["audio_enabled"] = bool(modalities.get("audio"))
    return info


def _parse_epoch_ts(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if fval > 1_000_000_000 else None
    s = str(val).strip()
    if not s:
        return None
    try:
        fval = float(s)
        return fval if fval > 1_000_000_000 else None
    except ValueError:
        pass
    try:
        from datetime import datetime

        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _sanitize_meta_dict(src: Any, allowed_keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(src, dict):
        return {}
    out: dict[str, Any] = {}
    for k in allowed_keys:
        if k not in src or src[k] is None:
            continue
        v = src[k]
        if isinstance(v, (bool, int, float)):
            out[k] = v
        elif isinstance(v, str):
            sv = v.strip()
            if sv:
                out[k] = sv[:240]
    return out


_HW_META_KEYS = (
    "gpu_name",
    "vram_total_gib",
    "vram_used_gib",
    "gpu_util_pct",
    "cpu_model",
    "cpu_cores",
    "cpu_util_pct",
    "ram_total_gib",
    "ram_used_gib",
    "disk_total_gib",
    "disk_free_gib",
    "hostname",
    "instance_type",
    "endpoint",
    "driver_version",
    "compute_cap",
    "region",
)

_RT_META_KEYS = (
    "engine",
    "drafter",
    "quant",
    "ctx_size",
    "ctx_per_slot",
    "kv_type",
    "parallel",
    "mtp_enabled",
    "vision_enabled",
    "gpu_ple_resident",
    "cache_ram_mib",
    "cloudflare_url",
    "label",
    "session",
    "account",
    "balance_cu",
    "consumption_rate_hourly",
    "balance_updated_at",
)


@dataclass
class BackendNode:
    node_id: str  # e.g. "127.0.0.1:18100"
    host: str
    port: int
    source: str  # "tunnel" | "static"
    healthy: bool = False
    consecutive_failures: int = 0
    models: list[str] = field(default_factory=list)
    raw_data_models: dict[str, dict[str, Any]] = field(default_factory=dict)
    raw_legacy_models: dict[str, dict[str, Any]] = field(default_factory=dict)
    total_slots: int = 0
    busy_slots: int = 0
    inflight: int = 0
    latency_ms: float = 0.0
    working_api_key: Optional[str] = None
    backend_kind: str = "unknown"  # llama-server | generic
    last_checked: float = 0.0
    last_healthy: float = 0.0
    connected_at: float = 0.0
    props_checked_at: float = 0.0
    props_info: dict[str, Any] = field(default_factory=dict)
    node_meta: dict[str, Any] = field(default_factory=dict)
    last_error: str = ""
    total_requests: int = 0
    total_errors: int = 0

    def effective_capacity(self, default_capacity: int) -> int:
        return self.total_slots if self.total_slots > 0 else max(1, default_capacity)

    def effective_busy(self) -> int:
        # Take max of gateway-observed inflight and backend-reported busy slots
        # so requests arriving via other paths (e.g. direct CF tunnel) are also respected.
        return max(self.inflight, self.busy_slots)

    def load_ratio(self, default_capacity: int) -> float:
        return self.effective_busy() / float(self.effective_capacity(default_capacity))

    def to_status_dict(
        self,
        default_capacity: int,
        account_balances: Optional[dict[str, dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        meta = self.node_meta if isinstance(self.node_meta, dict) else {}
        hw = dict(meta.get("hardware") or {}) if isinstance(meta.get("hardware"), dict) else {}
        rt = dict(meta.get("runtime") or {}) if isinstance(meta.get("runtime"), dict) else {}

        # Overlay latest account-level live CU balance if newer or missing on this node
        acct_key = str(rt.get("account") or "").strip().lower()
        if acct_key and isinstance(account_balances, dict):
            bal_info = account_balances.get(acct_key)
            if isinstance(bal_info, dict) and bal_info.get("balance_cu") is not None:
                cur_ts = float(rt.get("balance_updated_at") or 0.0)
                new_ts = float(bal_info.get("balance_updated_at") or 0.0)
                if rt.get("balance_cu") is None or new_ts >= cur_ts:
                    rt["balance_cu"] = bal_info["balance_cu"]
                    if bal_info.get("consumption_rate_hourly") is not None:
                        rt["consumption_rate_hourly"] = bal_info["consumption_rate_hourly"]
                    if bal_info.get("balance_updated_at") is not None:
                        rt["balance_updated_at"] = bal_info["balance_updated_at"]

        # Backfill runtime details from llama-server / Basalt /props when push telemetry is absent
        if self.props_info:
            if not rt.get("engine") and self.props_info.get("engine"):
                rt["engine"] = self.props_info["engine"]
            if not rt.get("ctx_per_slot") and self.props_info.get("ctx_per_slot"):
                rt["ctx_per_slot"] = self.props_info["ctx_per_slot"]
            if not rt.get("quant") and self.props_info.get("quant"):
                rt["quant"] = self.props_info["quant"]
            if "vision_enabled" not in rt and "vision_enabled" in self.props_info:
                rt["vision_enabled"] = self.props_info["vision_enabled"]
            if not rt.get("ctx_size") and self.props_info.get("ctx_per_slot"):
                slots_n = self.total_slots or self.props_info.get("total_slots") or 1
                rt["ctx_size"] = int(self.props_info["ctx_per_slot"]) * int(slots_n)
        if not rt.get("parallel") and self.total_slots > 0:
            rt["parallel"] = self.total_slots
        if meta.get("updated_at"):
            rt["meta_updated_at"] = meta["updated_at"]

        # Resolve real node running uptime (prefers reported server started_at -> vm_uptime_s -> connected_at)
        started_ts = _parse_epoch_ts(meta.get("started_at"))
        vm_up = meta.get("vm_uptime_s")
        meta_ts = float(meta.get("updated_at") or 0.0)
        connected_uptime_s = round(max(0.0, now - self.connected_at), 1) if self.connected_at else 0.0
        if started_ts is not None:
            uptime_s = round(max(0.0, now - started_ts), 1)
            uptime_source = "started_at"
        elif isinstance(vm_up, (int, float)) and vm_up >= 0 and meta_ts > 0:
            uptime_s = round(max(0.0, float(vm_up) + max(0.0, now - meta_ts)), 1)
            started_ts = round(now - uptime_s, 1)
            uptime_source = "vm_uptime"
        elif self.connected_at:
            uptime_s = connected_uptime_s
            started_ts = round(self.connected_at, 1)
            uptime_source = "gateway_connected"
        else:
            uptime_s = 0.0
            started_ts = None
            uptime_source = "unknown"

        return {
            "id": self.node_id,
            "source": self.source,
            "healthy": self.healthy,
            "backend_kind": self.backend_kind,
            "models": list(self.models),
            "inflight": self.inflight,
            "slots_busy": self.busy_slots,
            "slots_total": self.total_slots,
            "capacity": self.effective_capacity(default_capacity),
            "load_ratio": round(self.load_ratio(default_capacity), 3),
            "latency_ms": round(self.latency_ms, 1),
            "consecutive_failures": self.consecutive_failures,
            "total_requests": self.total_requests,
            "total_errors": self.total_errors,
            "connected_at": round(self.connected_at, 1) if self.connected_at else None,
            "connected_uptime_s": connected_uptime_s,
            "started_at": round(started_ts, 1) if started_ts else None,
            "uptime_s": uptime_s,
            "uptime_source": uptime_source,
            "hardware": hw,
            "runtime": rt,
            "last_checked_age_s": round(max(0.0, now - self.last_checked), 1) if self.last_checked else None,
            "last_error": self.last_error[:160] if self.last_error else "",
        }


class AffinityTable:
    """Thread-safe bounded LRU+TTL table mapping conversation prefix hash -> node_id."""

    def __init__(self, ttl_s: float, max_entries: int) -> None:
        self._ttl_s = max(10.0, float(ttl_s))
        self._max_entries = max(64, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            node_id, ts = item
            if now - ts > self._ttl_s:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return node_id

    def put(self, key: str, node_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries[key] = (node_id, now)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def record_hit(self) -> None:
        with self._lock:
            self.hits += 1

    def record_miss(self) -> None:
        with self._lock:
            self.misses += 1

    def size(self) -> int:
        with self._lock:
            return len(self._entries)


def _probe_http_json(
    host: str,
    port: int,
    path: str,
    timeout_s: float,
    api_key: Optional[str] = None,
) -> tuple[int, Any, float, str]:
    """Perform a fast loopback HTTP GET and parse JSON if possible."""
    t0 = time.perf_counter()
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    headers = {"Accept": "application/json", "Connection": "close"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024)
        ms = (time.perf_counter() - t0) * 1000.0
        txt = raw.decode("utf-8", errors="replace")
        try:
            body = json.loads(txt) if txt.strip() else {}
        except ValueError:
            body = txt
        return resp.status, body, ms, ""
    except Exception as exc:
        ms = (time.perf_counter() - t0) * 1000.0
        return 0, None, ms, f"{type(exc).__name__}: {exc}"
    finally:
        try:
            conn.close()
        except Exception:
            pass


class BackendRegistry:
    """Manages backend discovery, background probing, and LLM-aware node selection."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self._lock = threading.RLock()
        self._nodes: dict[str, BackendNode] = {}
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = time.time()
        self.affinity = AffinityTable(
            ttl_s=float(cfg.get("affinity_ttl_s", 1800.0)),
            max_entries=int(cfg.get("affinity_max_entries", 4096)),
        )
        self.total_routed = 0
        self.total_failovers = 0
        self._meta_store: dict[str, dict[str, Any]] = {}
        self._account_balances: dict[str, dict[str, Any]] = {}
        self._meta_state_file: Optional[Path] = (
            Path(str(cfg["meta_state_file"])) if str(cfg.get("meta_state_file") or "").strip() else None
        )
        self._load_meta_store()

        legacy = [int(p) for p in (cfg.get("legacy_ports") or []) if int(p) > 0]
        pool = parse_port_range(
            int(cfg.get("port_pool_start", 18100)),
            int(cfg.get("port_pool_end", 18199)),
        )
        self._candidate_ports: set[int] = set(legacy) | set(pool)
        self._static_targets: list[tuple[str, int]] = []
        for raw_url in cfg.get("static_backends") or []:
            parsed = urlsplit(str(raw_url).strip())
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            self._static_targets.append((host, port))

        # Candidate keys for probing upstream backends.
        # Try keyless ("") FIRST so we never send backend secrets to keyless
        # servers (e.g. Ollama / keyless vLLM); keyed servers return 401 and
        # immediately fall through to configured backend/gateway keys.
        probe_keys: list[str] = [""]
        for k in list(cfg.get("backend_api_keys") or []) + list(cfg.get("gateway_api_keys") or []):
            ks = str(k).strip()
            if ks and ks not in probe_keys:
                probe_keys.append(ks)
        self._probe_keys: list[str] = probe_keys

    def _load_meta_store(self) -> None:
        if self._meta_state_file is None or not self._meta_state_file.exists():
            return
        try:
            raw = json.loads(self._meta_state_file.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                acct_bals = raw.get("__account_balances__")
                if isinstance(acct_bals, dict):
                    for acct_k, bal_v in acct_bals.items():
                        if isinstance(acct_k, str) and isinstance(bal_v, dict):
                            self._account_balances[acct_k.strip().lower()] = dict(bal_v)
                for nid, entry in raw.items():
                    if nid == "__account_balances__":
                        continue
                    if isinstance(nid, str) and isinstance(entry, dict):
                        self._meta_store[nid] = entry
        except (OSError, ValueError) as exc:
            LOGGER.warning("Could not load node_meta state file %s: %s", self._meta_state_file, exc)

    def _save_meta_store(self) -> None:
        if self._meta_state_file is None:
            return
        try:
            self._meta_state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._meta_state_file.with_suffix(".tmp")
            out_data: dict[str, Any] = dict(self._meta_store)
            if self._account_balances:
                out_data["__account_balances__"] = dict(self._account_balances)
            tmp.write_text(json.dumps(out_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._meta_state_file)
        except OSError as exc:
            LOGGER.warning("Could not save node_meta state file %s: %s", self._meta_state_file, exc)

    def _propagate_account_balance_locked(self, acct_low: str, bal_entry: dict[str, Any]) -> list[str]:
        """Propagate live account CU balance into all cached & active nodes belonging to acct_low."""
        updated_nids: list[str] = []
        for nid, entry in self._meta_store.items():
            rt = entry.get("runtime")
            if isinstance(rt, dict) and str(rt.get("account") or "").strip().lower() == acct_low:
                rt["balance_cu"] = bal_entry["balance_cu"]
                if bal_entry.get("consumption_rate_hourly") is not None:
                    rt["consumption_rate_hourly"] = bal_entry["consumption_rate_hourly"]
                if bal_entry.get("balance_updated_at") is not None:
                    rt["balance_updated_at"] = bal_entry["balance_updated_at"]
                node = self._nodes.get(nid)
                if node is not None:
                    node.node_meta = dict(entry)
                updated_nids.append(nid)
        return updated_nids

    def update_node_meta(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")

        hw_in = _sanitize_meta_dict(payload.get("hardware"), _HW_META_KEYS)
        rt_in = _sanitize_meta_dict(payload.get("runtime"), _RT_META_KEYS)
        # Allow flat convenience keys too (e.g., cloudflare_url / label / endpoint / account / balance_cu)
        for k in _HW_META_KEYS:
            if k in payload and k not in hw_in and payload[k] is not None:
                hw_in.update(_sanitize_meta_dict({k: payload[k]}, (k,)))
        for k in _RT_META_KEYS:
            if k in payload and k not in rt_in and payload[k] is not None:
                rt_in.update(_sanitize_meta_dict({k: payload[k]}, (k,)))

        now = time.time()
        raw_nid = str(payload.get("node_id") or "").strip()
        port_val = payload.get("port")
        if not raw_nid and port_val is not None:
            port_num = int(port_val)
            if not (1 <= port_num <= 65535):
                raise ValueError("Invalid port number")
            host = str(payload.get("host") or "127.0.0.1").strip() or "127.0.0.1"
            raw_nid = f"{host}:{port_num}"

        # Account-only live balance update mode (matches any online node belonging to this account)
        if not raw_nid:
            acct_str = str(rt_in.get("account") or "").strip()
            if not acct_str:
                raise ValueError("Missing required 'node_id', 'port', or 'account'")
            if rt_in.get("balance_cu") is None:
                raise ValueError("Missing 'balance_cu' for account balance update")
            acct_low = acct_str.lower()
            bal_ts = _parse_epoch_ts(rt_in.get("balance_updated_at"))
            bal_entry: dict[str, Any] = {
                "account": acct_str,
                "balance_cu": round(float(rt_in["balance_cu"]), 2),
                "balance_updated_at": round(bal_ts if bal_ts is not None else now, 1),
            }
            if rt_in.get("consumption_rate_hourly") is not None:
                bal_entry["consumption_rate_hourly"] = round(float(rt_in["consumption_rate_hourly"]), 2)
            with self._lock:
                self._account_balances[acct_low] = bal_entry
                matched_nids = self._propagate_account_balance_locked(acct_low, bal_entry)
                self._save_meta_store()
                return f"account:{acct_low}", {**bal_entry, "matched_nodes": matched_nids}

        with self._lock:
            existing = dict(self._meta_store.get(raw_nid) or {})
            merged_hw = dict(existing.get("hardware") or {})
            merged_hw.update(hw_in)
            merged_rt = dict(existing.get("runtime") or {})
            merged_rt.update(rt_in)

            # Record or backfill account-level live CU balance
            acct_str = str(merged_rt.get("account") or "").strip()
            acct_low = acct_str.lower()
            if acct_low:
                if rt_in.get("balance_cu") is not None:
                    bal_ts = _parse_epoch_ts(rt_in.get("balance_updated_at"))
                    bal_entry = {
                        "account": acct_str,
                        "balance_cu": round(float(rt_in["balance_cu"]), 2),
                        "balance_updated_at": round(bal_ts if bal_ts is not None else now, 1),
                    }
                    if rt_in.get("consumption_rate_hourly") is not None:
                        bal_entry["consumption_rate_hourly"] = round(float(rt_in["consumption_rate_hourly"]), 2)
                    elif merged_rt.get("consumption_rate_hourly") is not None:
                        bal_entry["consumption_rate_hourly"] = round(float(merged_rt["consumption_rate_hourly"]), 2)
                    merged_rt["balance_cu"] = bal_entry["balance_cu"]
                    merged_rt["balance_updated_at"] = bal_entry["balance_updated_at"]
                    if "consumption_rate_hourly" in bal_entry:
                        merged_rt["consumption_rate_hourly"] = bal_entry["consumption_rate_hourly"]
                    self._account_balances[acct_low] = bal_entry
                elif acct_low in self._account_balances:
                    cached_bal = self._account_balances[acct_low]
                    cur_ts = float(merged_rt.get("balance_updated_at") or 0.0)
                    new_ts = float(cached_bal.get("balance_updated_at") or 0.0)
                    if merged_rt.get("balance_cu") is None or new_ts >= cur_ts:
                        merged_rt["balance_cu"] = cached_bal["balance_cu"]
                        if cached_bal.get("consumption_rate_hourly") is not None:
                            merged_rt["consumption_rate_hourly"] = cached_bal["consumption_rate_hourly"]
                        if cached_bal.get("balance_updated_at") is not None:
                            merged_rt["balance_updated_at"] = cached_bal["balance_updated_at"]

            entry: dict[str, Any] = {
                "hardware": merged_hw,
                "runtime": merged_rt,
                "updated_at": round(now, 1),
            }
            started_ts = _parse_epoch_ts(payload.get("started_at"))
            if started_ts is not None:
                entry["started_at"] = round(started_ts, 1)
            elif existing.get("started_at"):
                entry["started_at"] = existing["started_at"]

            if payload.get("vm_uptime_s") is not None:
                try:
                    vm_up = float(payload["vm_uptime_s"])
                    if vm_up >= 0:
                        entry["vm_uptime_s"] = round(vm_up, 1)
                except (TypeError, ValueError):
                    pass
            elif existing.get("vm_uptime_s") is not None:
                entry["vm_uptime_s"] = existing["vm_uptime_s"]

            self._meta_store[raw_nid] = entry
            node = self._nodes.get(raw_nid)
            if node is not None:
                node.node_meta = dict(entry)
            if acct_low and rt_in.get("balance_cu") is not None:
                self._propagate_account_balance_locked(acct_low, self._account_balances[acct_low])
            self._save_meta_store()
            return raw_nid, entry

    def _effective_discovery_mode(self) -> str:
        mode = str(self.cfg.get("discovery_mode") or "auto").strip().lower()
        if mode == "auto":
            return "proc_net_tcp" if Path("/proc/net/tcp").exists() else "probe"
        return mode

    def _discover_targets(self) -> list[tuple[str, int, str]]:
        targets: list[tuple[str, int, str]] = []
        seen: set[str] = set()

        for host, port in self._static_targets:
            nid = f"{host}:{port}"
            if nid not in seen:
                seen.add(nid)
                targets.append((host, port, "static"))

        if self._candidate_ports:
            mode = self._effective_discovery_mode()
            if mode == "proc_net_tcp":
                active_ports = discover_listening_loopback_ports(self._candidate_ports)
            else:
                active_ports = set(self._candidate_ports)
            for port in sorted(active_ports):
                nid = f"127.0.0.1:{port}"
                if nid not in seen:
                    seen.add(nid)
                    targets.append(("127.0.0.1", port, "tunnel"))
        return targets

    def _probe_one(
        self,
        host: str,
        port: int,
        source: str,
        prev_key: Optional[str],
        need_props: bool = True,
    ) -> dict[str, Any]:
        timeout_s = float(self.cfg.get("probe_timeout_s", 2.5))
        # 1. Health check
        st_h, body_h, lat_h, err_h = _probe_http_json(host, port, "/health", timeout_s)
        health_ok = False
        is_basalt_health = isinstance(body_h, dict) and str(body_h.get("service") or "").lower() == "basalt"
        if st_h == 200:
            if isinstance(body_h, dict):
                if str(body_h.get("status", "")).lower() in ("loading", "error", "unhealthy"):
                    return {"ok": False, "error": f"/health status={body_h.get('status')}", "latency_ms": lat_h}
                if body_h.get("loaded") is False:
                    return {"ok": False, "error": "/health loaded=false", "latency_ms": lat_h}
            health_ok = True
        elif st_h == 404:
            # Ollama or custom OpenAI server without /health: verify via /v1/models below
            health_ok = True
        else:
            err_msg = err_h or f"/health HTTP {st_h}"
            return {"ok": False, "error": err_msg, "latency_ms": lat_h}

        # 2. Discover models (try remembered working key first)
        keys_to_try: list[str] = []
        if prev_key is not None:
            keys_to_try.append(prev_key)
        for k in self._probe_keys:
            if k not in keys_to_try:
                keys_to_try.append(k)

        models_ids: list[str] = []
        data_objs: list[dict[str, Any]] = []
        legacy_objs: list[dict[str, Any]] = []
        working_key: Optional[str] = None
        last_m_err = ""
        lat_m = lat_h

        for k in keys_to_try:
            st_m, body_m, lm, em = _probe_http_json(host, port, "/v1/models", timeout_s, api_key=k or None)
            lat_m = lm
            if st_m == 200:
                models_ids, data_objs, legacy_objs = extract_model_ids(body_m)
                working_key = k
                break
            if st_m in (401, 403):
                last_m_err = f"/v1/models HTTP {st_m}"
                continue
            last_m_err = em or f"/v1/models HTTP {st_m}"
            break

        if working_key is None or not models_ids:
            return {
                "ok": False,
                "error": last_m_err or "No models returned by /v1/models",
                "latency_ms": lat_m,
            }

        # 3. Optional llama-server / Basalt /slots & /props inspection
        total_slots = 0
        busy_slots = 0
        backend_kind = "basalt" if is_basalt_health else "generic"
        props_info: Optional[dict[str, Any]] = None
        st_s, body_s, _, _ = _probe_http_json(host, port, "/slots", min(timeout_s, 1.5), api_key=working_key or None)
        if st_s == 200 and isinstance(body_s, list):
            if backend_kind != "basalt":
                backend_kind = "llama-server"
            total_slots = len(body_s)
            busy_slots = sum(1 for slot in body_s if _slot_is_busy(slot))
        elif st_h == 200 and isinstance(body_h, dict) and body_h.get("status") == "ok":
            if backend_kind != "basalt":
                backend_kind = "llama-server"

        if need_props and backend_kind in ("llama-server", "basalt"):
            st_p, body_p, _, _ = _probe_http_json(host, port, "/props", min(timeout_s, 1.5), api_key=working_key or None)
            if st_p == 200 and isinstance(body_p, dict):
                props_info = _extract_props_info(body_p)
                if props_info.get("engine") == "basalt":
                    backend_kind = "basalt"

        return {
            "ok": health_ok and bool(models_ids),
            "models": models_ids,
            "raw_data_models": {str(d["id"]): d for d in data_objs if isinstance(d, dict) and d.get("id")},
            "raw_legacy_models": {
                str(m.get("model") or m.get("name")): m
                for m in legacy_objs
                if isinstance(m, dict) and (m.get("model") or m.get("name"))
            },
            "total_slots": total_slots,
            "busy_slots": busy_slots,
            "props_info": props_info,
            "latency_ms": (lat_h + lat_m) / 2.0 if st_h == 200 else lat_m,
            "working_api_key": working_key,
            "backend_kind": backend_kind,
            "error": "",
        }

    def poll_once(self) -> None:
        targets = self._discover_targets()
        active_ids = {f"{h}:{p}" for h, p, _ in targets}
        threshold = max(1, int(self.cfg.get("unhealthy_threshold", 2)))
        now = time.time()

        prev_keys: dict[str, Optional[str]] = {}
        need_props_map: dict[str, bool] = {}
        with self._lock:
            # Remove tunnel ports that are no longer listening at OS level
            meta_changed = False
            for nid in list(self._nodes.keys()):
                if nid not in active_ids:
                    node = self._nodes[nid]
                    if node.source == "tunnel":
                        LOGGER.info("Tunnel node disappeared (port closed): %s", nid)
                        self._nodes.pop(nid, None)
            # Prune stale metadata for inactive nodes older than 180s
            for nid in list(self._meta_store.keys()):
                if nid not in active_ids:
                    upd = float(self._meta_store[nid].get("updated_at") or 0.0)
                    if upd and (now - upd) > 180.0:
                        self._meta_store.pop(nid, None)
                        meta_changed = True
            if meta_changed:
                self._save_meta_store()
            for nid, node in self._nodes.items():
                prev_keys[nid] = node.working_api_key
                need_props_map[nid] = (not node.props_info) or ((now - node.props_checked_at) >= 60.0)

        if not targets:
            return

        max_workers = min(16, max(1, len(targets)))
        results: dict[str, tuple[str, int, str, dict[str, Any]]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(
                    self._probe_one,
                    h,
                    p,
                    src,
                    prev_keys.get(f"{h}:{p}"),
                    need_props_map.get(f"{h}:{p}", True),
                ): (h, p, src)
                for h, p, src in targets
            }
            for fut in concurrent.futures.as_completed(fut_map):
                h, p, src = fut_map[fut]
                nid = f"{h}:{p}"
                try:
                    res = fut.result()
                except Exception as exc:
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "latency_ms": 0.0}
                results[nid] = (h, p, src, res)

        with self._lock:
            for nid, (h, p, src, res) in results.items():
                node = self._nodes.get(nid)
                if node is None:
                    node = BackendNode(
                        node_id=nid,
                        host=h,
                        port=p,
                        source=src,
                        node_meta=dict(self._meta_store.get(nid) or {}),
                    )
                    self._nodes[nid] = node
                elif nid in self._meta_store and not node.node_meta:
                    node.node_meta = dict(self._meta_store[nid])
                was_healthy = node.healthy
                node.last_checked = now
                node.latency_ms = float(res.get("latency_ms", 0.0))
                if res.get("ok"):
                    node.healthy = True
                    node.consecutive_failures = 0
                    node.models = list(res["models"])
                    node.raw_data_models = dict(res["raw_data_models"])
                    node.raw_legacy_models = dict(res["raw_legacy_models"])
                    node.total_slots = int(res["total_slots"])
                    node.busy_slots = int(res["busy_slots"])
                    node.working_api_key = res["working_api_key"]
                    node.backend_kind = str(res["backend_kind"])
                    if res.get("props_info") is not None:
                        node.props_info = dict(res["props_info"])
                        node.props_checked_at = now
                    if not node.connected_at:
                        node.connected_at = now
                    node.last_healthy = now
                    node.last_error = ""
                    if not was_healthy:
                        LOGGER.info(
                            "Node UP: %s (%s) models=%s slots=%s latency=%.1fms",
                            nid,
                            node.backend_kind,
                            node.models,
                            node.total_slots or "auto",
                            node.latency_ms,
                        )
                else:
                    node.consecutive_failures += 1
                    node.last_error = str(res.get("error") or "probe failed")
                    if node.consecutive_failures >= threshold:
                        node.healthy = False
                        if was_healthy:
                            LOGGER.warning("Node DOWN: %s (%s)", nid, node.last_error)

    def start_background_poller(self) -> None:
        self.poll_once()
        interval = max(1.0, float(self.cfg.get("probe_interval_s", 5.0)))

        def _loop() -> None:
            while not self._stop_event.wait(interval):
                try:
                    self.poll_once()
                except Exception:
                    LOGGER.exception("Unhandled error in background prober")

        self._thread = threading.Thread(target=_loop, name="gateway-prober", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def healthy_nodes(self) -> list[BackendNode]:
        with self._lock:
            return [n for n in self._nodes.values() if n.healthy]

    def _match_model_nodes(self, requested_model: str) -> tuple[str, list[BackendNode]]:
        """Return (resolved_model, matching_healthy_nodes)."""
        with self._lock:
            healthy = [n for n in self._nodes.values() if n.healthy]
            if not healthy:
                return requested_model, []

            req = requested_model.strip()
            if req:
                # 1. Exact match
                exact = [n for n in healthy if req in n.models]
                if exact:
                    return req, exact
                # 2. Case-insensitive match
                req_low = req.lower()
                ci_nodes: list[BackendNode] = []
                resolved_name = req
                for n in healthy:
                    for m in n.models:
                        if m.lower() == req_low:
                            ci_nodes.append(n)
                            resolved_name = m
                            break
                if ci_nodes:
                    return resolved_name, ci_nodes
                return req, []

            # No model specified: try configured default_model or all healthy nodes
            def_m = str(self.cfg.get("default_model") or "").strip()
            if def_m:
                matched = [n for n in healthy if def_m in n.models]
                if matched:
                    return def_m, matched
            first_model = healthy[0].models[0] if healthy[0].models else ""
            return first_model, healthy

    def select_and_acquire(
        self,
        requested_model: str,
        affinity_key: Optional[str],
        exclude_ids: Optional[set[str]] = None,
    ) -> tuple[Optional[BackendNode], str, str]:
        """Atomically select best node and increment its inflight counter.

        Returns `(node, resolved_model, routing_reason)`.
        """
        default_cap = int(self.cfg.get("default_node_capacity", 4))
        overflow_delta = float(self.cfg.get("affinity_overflow_delta", 0.5))
        excluded = exclude_ids or set()

        with self._lock:
            resolved_model, candidates = self._match_model_nodes(requested_model)
            candidates = [n for n in candidates if n.node_id not in excluded]
            if not candidates:
                return None, resolved_model, "no_candidates"

            # Compute lowest load ratio among candidates
            loads = {n.node_id: n.load_ratio(default_cap) for n in candidates}
            min_load = min(loads.values())

            chosen: Optional[BackendNode] = None
            reason = "load_balance"

            # 1. Try prefix-cache sticky node first
            if affinity_key and not excluded:
                sticky_id = self.affinity.get(affinity_key)
                if sticky_id:
                    sticky_node = next((n for n in candidates if n.node_id == sticky_id), None)
                    if sticky_node is not None:
                        sticky_load = loads[sticky_node.node_id]
                        sticky_cap = sticky_node.effective_capacity(default_cap)
                        has_headroom = sticky_node.effective_busy() < sticky_cap
                        within_delta = (sticky_load - min_load) <= overflow_delta
                        if has_headroom and within_delta:
                            chosen = sticky_node
                            reason = "affinity"
                            self.affinity.record_hit()
                        else:
                            self.affinity.record_miss()
                    else:
                        self.affinity.record_miss()

            # 2. Least-load selection with deterministic consistent-hash tie-breaker
            if chosen is None:
                if excluded:
                    reason = "failover"
                    self.total_failovers += 1

                def _rank(n: BackendNode) -> tuple[float, int, float, str]:
                    # Tie-break cold conversations smoothly across nodes by prefix hash
                    if affinity_key:
                        tie = hashlib.blake2b(f"{affinity_key}:{n.node_id}".encode("utf-8"), digest_size=8).hexdigest()
                    else:
                        tie = f"{n.total_requests:012d}:{n.node_id}"
                    return (
                        round(loads[n.node_id], 4),
                        n.effective_busy(),
                        round(n.latency_ms / 50.0, 2),  # coarse 50ms latency bucket
                        tie,
                    )

                chosen = min(candidates, key=_rank)

            chosen.inflight += 1
            chosen.total_requests += 1
            self.total_routed += 1
            return chosen, resolved_model, reason

    def release(self, node: BackendNode, *, failed: bool = False, err: str = "") -> None:
        with self._lock:
            node.inflight = max(0, node.inflight - 1)
            if failed:
                node.total_errors += 1
                node.consecutive_failures += 1
                node.last_error = err[:200]
                threshold = max(1, int(self.cfg.get("unhealthy_threshold", 2)))
                if node.consecutive_failures >= threshold:
                    node.healthy = False
                    LOGGER.warning("Marked node DOWN on live request failure: %s (%s)", node.node_id, err[:160])

    def aggregated_models_response(self) -> dict[str, Any]:
        with self._lock:
            data_by_id: dict[str, dict[str, Any]] = {}
            legacy_by_id: dict[str, dict[str, Any]] = {}
            counts: dict[str, int] = {}
            for n in self._nodes.values():
                if not n.healthy:
                    continue
                for mid in n.models:
                    counts[mid] = counts.get(mid, 0) + 1
                    if mid not in data_by_id:
                        base = dict(
                            n.raw_data_models.get(mid)
                            or {
                                "id": mid,
                                "object": "model",
                                "created": int(self._started_at),
                                "owned_by": "dreammeet-gateway",
                            }
                        )
                        data_by_id[mid] = base
                    if mid not in legacy_by_id:
                        leg = dict(
                            n.raw_legacy_models.get(mid)
                            or {"name": mid, "model": mid}
                        )
                        legacy_by_id[mid] = leg

            data_list = []
            for mid in sorted(data_by_id.keys()):
                item = dict(data_by_id[mid])
                item["active_backends"] = counts[mid]
                data_list.append(item)
            legacy_list = [legacy_by_id[mid] for mid in sorted(legacy_by_id.keys())]
            return {
                "object": "list",
                "data": data_list,
                "models": legacy_list,
            }

    def aggregated_slots(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        nodes = self.healthy_nodes()
        timeout_s = float(self.cfg.get("probe_timeout_s", 2.5))
        for n in nodes:
            st, body, _, _ = _probe_http_json(n.host, n.port, "/slots", min(timeout_s, 2.0), api_key=n.working_api_key or None)
            if st == 200 and isinstance(body, list):
                out.append({"node": n.node_id, "models": n.models, "slots": body})
        return out

    def status_snapshot(self) -> dict[str, Any]:
        default_cap = int(self.cfg.get("default_node_capacity", 4))
        with self._lock:
            nodes_sorted = sorted(self._nodes.values(), key=lambda n: (not n.healthy, n.node_id))
            model_map: dict[str, list[str]] = {}
            for n in nodes_sorted:
                if n.healthy:
                    for m in n.models:
                        model_map.setdefault(m, []).append(n.node_id)
            return {
                "status": "ok" if any(n.healthy for n in nodes_sorted) else "degraded",
                "uptime_s": round(time.time() - self._started_at, 1),
                "discovery_mode": self._effective_discovery_mode(),
                "healthy_nodes": sum(1 for n in nodes_sorted if n.healthy),
                "total_discovered_nodes": len(nodes_sorted),
                "models": model_map,
                "routing_stats": {
                    "total_routed": self.total_routed,
                    "total_failovers": self.total_failovers,
                    "affinity_entries": self.affinity.size(),
                    "affinity_hits": self.affinity.hits,
                    "affinity_misses": self.affinity.misses,
                },
                "nodes": [n.to_status_dict(default_cap, account_balances=self._account_balances) for n in nodes_sorted],
            }


def _extract_client_api_key(headers: dict[str, str]) -> str:
    auth = headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    xkey = headers.get("x-api-key", "").strip()
    if xkey:
        return xkey
    return ""


class _IncompleteRequestBodyError(Exception):
    """Raised when the client closes or truncates a request body before completion."""


class _DownstreamWriteError(Exception):
    """Raised when writing/flushing response bytes to the downstream client/Nginx fails."""

    def __init__(self, message: str, bytes_sent: int = 0) -> None:
        super().__init__(message)
        self.bytes_sent = bytes_sent


class _UpstreamStreamError(Exception):
    """Raised when reading the response body stream from the upstream backend fails."""

    def __init__(self, message: str, bytes_sent: int = 0) -> None:
        super().__init__(message)
        self.bytes_sent = bytes_sent


def _read_exact(rfile: Any, length: int) -> bytes:
    """Read exactly `length` bytes or raise _IncompleteRequestBodyError on early EOF."""
    buf = bytearray()
    remaining = length
    while remaining > 0:
        chunk = rfile.read(remaining)
        if not chunk:
            raise _IncompleteRequestBodyError(
                f"Incomplete request body: expected {length} bytes, received {len(buf)}"
            )
        buf.extend(chunk)
        remaining -= len(chunk)
    return bytes(buf)


def _read_chunked_request_body(rfile: Any, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        line = rfile.readline(65536)
        if not line:
            raise _IncompleteRequestBodyError("Client closed before chunked request body terminator")
        size_token = line.split(b";", 1)[0].strip()
        if not size_token:
            raise ValueError("Invalid chunk size")
        chunk_size = int(size_token, 16)
        if chunk_size < 0:
            raise ValueError("Invalid negative chunk size")
        if chunk_size == 0:
            # Consume trailing headers until blank line
            while True:
                trailer = rfile.readline(65536)
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        if len(buf) + chunk_size > max_bytes:
            raise ValueError("Payload Too Large")
        data = _read_exact(rfile, chunk_size)
        buf.extend(data)
        # Consume CRLF after chunk
        crlf = rfile.readline(64)
        if not crlf:
            raise _IncompleteRequestBodyError("Client closed before chunk CRLF")
    return bytes(buf)


class GatewayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: tuple[str, int], registry: BackendRegistry, cfg: dict[str, Any]) -> None:
        self.registry = registry
        self.cfg = cfg
        self.gateway_keys: set[str] = {str(k).strip() for k in (cfg.get("gateway_api_keys") or []) if str(k).strip()}
        super().__init__(server_address, GatewayRequestHandler)

    def get_request(self) -> tuple[socket.socket, Any]:
        sock, addr = super().get_request()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return sock, addr


class GatewayRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: GatewayHTTPServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), fmt % args)

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError) as exc:
            self.close_connection = True
            LOGGER.debug("Peer closed connection cleanly/abruptly during request read (%s)", exc)

    def _client_label(self, lheaders: dict[str, str]) -> str:
        real_ip = (lheaders.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        xff = (lheaders.get("x-forwarded-for") or "").split(",", 1)[0].strip()
        if xff:
            return xff
        return self.address_string()

    def _lower_headers(self) -> dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def _check_gateway_auth(self, lheaders: dict[str, str], *, is_status: bool = False) -> bool:
        keys = self.server.gateway_keys
        if not keys:
            return True
        if is_status and not bool(self.server.cfg.get("status_require_auth", True)):
            return True
        client_key = _extract_client_api_key(lheaders)
        if not client_key:
            return False
        return any(secrets.compare_digest(client_key, k) for k in keys)

    def _send_json(self, status: int, obj: Any, extra_headers: Optional[dict[str, str]] = None) -> None:
        self.close_connection = True
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _send_error_json(self, status: int, message: str, err_type: str = "gateway_error") -> None:
        self._send_json(status, {"error": {"message": message, "type": err_type, "code": status}})

    def _read_request_body(self, lheaders: dict[str, str]) -> bytes:
        max_bytes = int(self.server.cfg.get("max_body_bytes", 67108864))
        te = lheaders.get("transfer-encoding", "").lower()
        if "chunked" in te:
            return _read_chunked_request_body(self.rfile, max_bytes)
        cl_raw = lheaders.get("content-length")
        if not cl_raw:
            return b""
        length = int(cl_raw)
        if length < 0:
            raise ValueError("Invalid Content-Length")
        if length > max_bytes:
            raise ValueError("Payload Too Large")
        if length == 0:
            return b""
        return _read_exact(self.rfile, length)

    def _build_upstream_headers(self, node: BackendNode) -> dict[str, str]:
        conn_tokens = {
            t.strip().lower()
            for t in self.headers.get("Connection", "").split(",")
            if t.strip()
        }
        skip = HOP_BY_HOP_HEADERS | conn_tokens | {"host", "content-length", "accept-encoding"}
        out: dict[str, str] = {}
        has_x_api_key = False
        has_auth = False
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in skip:
                continue
            if kl == "authorization":
                has_auth = True
            elif kl == "x-api-key":
                has_x_api_key = True
            out[k] = v

        # Translate / inject backend API key when gateway manages keys or backend needs a specific key
        if node.working_api_key is not None and (self.server.gateway_keys or node.working_api_key):
            if node.working_api_key:
                # Preserve Anthropic x-api-key vs Bearer style
                if has_x_api_key and not has_auth:
                    out["x-api-key"] = node.working_api_key
                else:
                    out["Authorization"] = f"Bearer {node.working_api_key}"
                    if has_x_api_key:
                        out["x-api-key"] = node.working_api_key
            else:
                # Keyless backend (e.g. Ollama): remove gateway auth headers
                for k in list(out.keys()):
                    if k.lower() in ("authorization", "x-api-key"):
                        out.pop(k, None)

        out["Host"] = f"{node.host}:{node.port}"
        out["Accept-Encoding"] = "identity"
        out["Connection"] = "close"
        return out

    def _proxy_request(self, method: str) -> None:
        lheaders = self._lower_headers()
        path_only = urlsplit(self.path).path

        # 1. Built-in gateway endpoints (always served locally)
        if method == "OPTIONS" and lheaders.get("access-control-request-method"):
            self.close_connection = True
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", lheaders.get("origin") or "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                lheaders.get("access-control-request-headers")
                or "Authorization, Content-Type, x-api-key, anthropic-version, X-Session-Id",
            )
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            return

        if method == "GET" and path_only == "/_gateway/health":
            self._send_json(200, {"status": "ok"})
            return

        if method == "GET" and path_only == "/_gateway/status":
            if not self._check_gateway_auth(lheaders, is_status=True):
                self._send_error_json(401, "Unauthorized", "authentication_error")
                return
            self._send_json(200, self.server.registry.status_snapshot())
            return

        if method == "GET" and path_only == "/health":
            healthy = self.server.registry.healthy_nodes()
            if healthy:
                models = sorted({m for n in healthy for m in n.models})
                self._send_json(200, {"status": "ok", "healthy_nodes": len(healthy), "models": models})
            else:
                self._send_json(503, {"status": "no_healthy_backends", "healthy_nodes": 0, "models": []})
            return

        # 2. Enforce gateway API key for API routes
        if not self._check_gateway_auth(lheaders):
            self._send_error_json(401, "Invalid API key", "authentication_error")
            return

        if method == "GET" and path_only in ("/v1/models", "/models"):
            self._send_json(200, self.server.registry.aggregated_models_response())
            return

        if method == "GET" and path_only == "/slots":
            self._send_json(200, self.server.registry.aggregated_slots())
            return

        if method == "POST" and path_only == "/_gateway/node_meta":
            try:
                raw_meta = self._read_request_body(lheaders)
                meta_payload = json.loads(raw_meta.decode("utf-8")) if raw_meta else {}
                nid, saved = self.server.registry.update_node_meta(meta_payload)
                self._send_json(200, {"ok": True, "node_id": nid, "meta": saved})
            except Exception as exc:
                self._send_error_json(400, f"Invalid node_meta payload: {exc}", "invalid_request_error")
            return

        client_label = self._client_label(lheaders)

        # 3. Read request body & extract routing metadata (model + prefix affinity)
        try:
            body = self._read_request_body(lheaders)
        except (_IncompleteRequestBodyError, BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout) as exc:
            self.close_connection = True
            LOGGER.warning("Incomplete request body from %s on %s %s: %s", client_label, method, path_only, exc)
            try:
                self._send_error_json(408, str(exc), "request_timeout")
            except OSError:
                pass
            return
        except ValueError as exc:
            code = 413 if "Large" in str(exc) else 400
            self._send_error_json(code, str(exc), "invalid_request_error")
            return

        payload: Optional[dict[str, Any]] = None
        requested_model = ""
        ct = lheaders.get("content-type", "").lower()
        if body and ("json" in ct or body.lstrip()[:1] == b"{"):
            try:
                parsed = json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
                    if isinstance(parsed.get("model"), str):
                        requested_model = parsed["model"].strip()
            except (UnicodeDecodeError, ValueError):
                payload = None

        body, payload, norm_tool_refs = normalize_anthropic_request_body(path_only, body, payload)
        if norm_tool_refs:
            LOGGER.info(
                "Normalized %d Anthropic tool_reference block(s) for %s (client=%s)",
                norm_tool_refs,
                path_only,
                client_label,
            )

        affinity_key = compute_affinity_key(lheaders, payload, requested_model)

        # 4. Select backend with pre-stream automatic failover
        max_attempts = max(1, int(self.server.cfg.get("max_failover_attempts", 2)))
        connect_timeout = float(self.server.cfg.get("connect_timeout_s", 5.0))
        read_timeout = float(self.server.cfg.get("read_timeout_s", 600.0))
        tried_ids: set[str] = set()
        last_err = ""
        last_status = 503

        for attempt in range(max_attempts):
            node, resolved_model, routing_reason = self.server.registry.select_and_acquire(
                requested_model,
                affinity_key,
                exclude_ids=tried_ids,
            )
            if node is None:
                if attempt == 0:
                    healthy_cnt = len(self.server.registry.healthy_nodes())
                    if healthy_cnt == 0:
                        self._send_error_json(503, "No healthy model backends connected to dreammeet gateway.", "service_unavailable")
                    else:
                        avail = sorted({m for n in self.server.registry.healthy_nodes() for m in n.models})
                        self._send_error_json(
                            404,
                            f"Model '{requested_model}' is not served by any active backend. Available: {avail}",
                            "model_not_found",
                        )
                    return
                break

            tried_ids.add(node.node_id)
            conn: Optional[http.client.HTTPConnection] = None
            stream_started = False
            stream_t0 = time.monotonic()
            failed = False
            fail_err = ""
            try:
                up_headers = self._build_upstream_headers(node)
                if body:
                    up_headers["Content-Length"] = str(len(body))
                elif method in ("POST", "PUT", "PATCH"):
                    up_headers["Content-Length"] = "0"

                conn = http.client.HTTPConnection(node.host, node.port, timeout=connect_timeout)
                conn.connect()
                if conn.sock is not None:
                    try:
                        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    conn.sock.settimeout(read_timeout)

                conn.request(method, self.path, body=body if body else None, headers=up_headers)
                resp = conn.getresponse()

                # Pre-stream retry on transient upstream 502/503/504
                if resp.status in (502, 503, 504) and attempt + 1 < max_attempts:
                    err_preview = resp.read(512).decode("utf-8", errors="replace").strip()
                    last_status = resp.status
                    last_err = f"Backend {node.node_id} returned HTTP {resp.status}: {err_preview}"
                    failed = True
                    fail_err = last_err
                    LOGGER.warning("Failover triggered (attempt %d/%d): %s", attempt + 1, max_attempts, last_err)
                    continue

                # Record sticky affinity once backend accepted the request cleanly
                if affinity_key and resp.status < 500:
                    self.server.registry.affinity.put(affinity_key, node.node_id)

                # Forward response headers & stream body
                stream_started = True
                stream_t0 = time.monotonic()
                self._forward_upstream_response(
                    resp,
                    node,
                    resolved_model or requested_model,
                    routing_reason,
                    client_label=client_label,
                    req_bytes=len(body),
                    started_at=stream_t0,
                )
                return

            except _DownstreamWriteError as exc:
                # Downstream client/Nginx disconnected mid-stream; not a backend fault.
                self.close_connection = True
                dt = time.monotonic() - stream_t0
                LOGGER.warning(
                    "Downstream disconnected mid-stream (client=%s %s %s -> %s, req=%dB, sent=%dB in %.1fs): %s",
                    client_label,
                    method,
                    path_only,
                    node.node_id,
                    len(body),
                    exc.bytes_sent,
                    dt,
                    exc,
                )
                return
            except _UpstreamStreamError as exc:
                self.close_connection = True
                dt = time.monotonic() - stream_t0
                failed = True
                fail_err = f"Upstream stream aborted: {exc}"
                LOGGER.warning(
                    "Upstream stream aborted (client=%s %s %s -> %s, req=%dB, sent=%dB in %.1fs): %s",
                    client_label,
                    method,
                    path_only,
                    node.node_id,
                    len(body),
                    exc.bytes_sent,
                    dt,
                    exc,
                )
                return
            except (BrokenPipeError, ConnectionResetError) as exc:
                if stream_started:
                    self.close_connection = True
                    LOGGER.warning("Stream reset on %s (client=%s %s %s): %s", node.node_id, client_label, method, path_only, exc)
                    return
                failed = True
                fail_err = f"{type(exc).__name__}: {exc}"
                last_status = 502
                last_err = f"Backend {node.node_id} connection error: {fail_err}"
                LOGGER.warning("Pre-stream failover (attempt %d/%d): %s", attempt + 1, max_attempts, last_err)
            except Exception as exc:
                if stream_started:
                    self.close_connection = True
                    LOGGER.warning("Stream interrupted on %s (client=%s %s %s): %s", node.node_id, client_label, method, path_only, exc)
                    return
                failed = True
                fail_err = f"{type(exc).__name__}: {exc}"
                last_status = 504 if isinstance(exc, (socket.timeout, TimeoutError)) else 502
                last_err = f"Backend {node.node_id} failed: {fail_err}"
                LOGGER.warning("Pre-stream failover (attempt %d/%d): %s", attempt + 1, max_attempts, last_err)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self.server.registry.release(node, failed=failed, err=fail_err)

        self._send_error_json(last_status, last_err or "All candidate backends failed.", "bad_gateway")

    def _forward_upstream_response(
        self,
        resp: http.client.HTTPResponse,
        node: BackendNode,
        model_label: str,
        routing_reason: str,
        *,
        client_label: str = "-",
        req_bytes: int = 0,
        started_at: Optional[float] = None,
    ) -> None:
        self.close_connection = True
        t0 = started_at if started_at is not None else time.monotonic()
        resp_headers = resp.getheaders()
        conn_tokens = {
            t.strip().lower()
            for k, v in resp_headers
            if k.lower() == "connection"
            for t in v.split(",")
            if t.strip()
        }
        skip = HOP_BY_HOP_HEADERS | conn_tokens

        content_length: Optional[str] = None
        is_sse = False
        filtered: list[tuple[str, str]] = []
        for k, v in resp_headers:
            kl = k.lower()
            if kl in skip:
                continue
            if kl == "content-length":
                content_length = v.strip()
                continue
            if kl == "content-type" and "text/event-stream" in v.lower():
                is_sse = True
            filtered.append((k, v))

        use_chunked = is_sse or resp.chunked or (content_length is None)

        try:
            self.send_response(resp.status, resp.reason)
            for k, v in filtered:
                self.send_header(k, v)
            if use_chunked:
                self.send_header("Transfer-Encoding", "chunked")
                if is_sse:
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Cache-Control", "no-cache")
            else:
                self.send_header("Content-Length", content_length or "0")

            self.send_header("Connection", "close")
            self.send_header("X-Dreammeet-Backend", node.node_id)
            if model_label:
                self.send_header("X-Dreammeet-Model", model_label)
            self.send_header("X-Dreammeet-Routing", routing_reason)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise _DownstreamWriteError(f"header write failed: {type(exc).__name__}: {exc}", bytes_sent=0) from exc

        if self.command == "HEAD" or resp.status in (204, 304):
            try:
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise _DownstreamWriteError(f"head flush failed: {type(exc).__name__}: {exc}", bytes_sent=0) from exc
            return

        bytes_sent = 0
        if use_chunked:
            while True:
                try:
                    chunk = resp.read1(8192)
                except (
                    http.client.HTTPException,
                    BrokenPipeError,
                    ConnectionResetError,
                    TimeoutError,
                    socket.timeout,
                    OSError,
                ) as exc:
                    raise _UpstreamStreamError(f"{type(exc).__name__}: {exc}", bytes_sent=bytes_sent) from exc
                if not chunk:
                    break
                frame = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
                try:
                    self.wfile.write(frame)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    raise _DownstreamWriteError(f"{type(exc).__name__}: {exc}", bytes_sent=bytes_sent) from exc
                bytes_sent += len(chunk)
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise _DownstreamWriteError(f"terminator flush failed: {type(exc).__name__}: {exc}", bytes_sent=bytes_sent) from exc
        else:
            while True:
                try:
                    chunk = resp.read(65536)
                except (
                    http.client.HTTPException,
                    BrokenPipeError,
                    ConnectionResetError,
                    TimeoutError,
                    socket.timeout,
                    OSError,
                ) as exc:
                    raise _UpstreamStreamError(f"{type(exc).__name__}: {exc}", bytes_sent=bytes_sent) from exc
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    raise _DownstreamWriteError(f"{type(exc).__name__}: {exc}", bytes_sent=bytes_sent) from exc
                bytes_sent += len(chunk)
            try:
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise _DownstreamWriteError(f"flush failed: {type(exc).__name__}: {exc}", bytes_sent=bytes_sent) from exc

        if is_sse or use_chunked:
            dt = time.monotonic() - t0
            LOGGER.info(
                "Stream completed (client=%s %s %s -> %s, status=%d, req=%dB, sent=%dB in %.1fs)",
                client_label,
                self.command,
                urlsplit(self.path).path,
                node.node_id,
                resp.status,
                req_bytes,
                bytes_sent,
                dt,
            )

    def do_GET(self) -> None:
        self._proxy_request("GET")

    def do_POST(self) -> None:
        self._proxy_request("POST")

    def do_PUT(self) -> None:
        self._proxy_request("PUT")

    def do_PATCH(self) -> None:
        self._proxy_request("PATCH")

    def do_DELETE(self) -> None:
        self._proxy_request("DELETE")

    def do_HEAD(self) -> None:
        self._proxy_request("HEAD")

    def do_OPTIONS(self) -> None:
        self._proxy_request("OPTIONS")


def load_gateway_config(path: Optional[str]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if path:
        p = Path(path)
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if not k.startswith("_"):
                        cfg[k] = v
    # Optional env overrides for quick container/systemd overrides
    if os.environ.get("DREAMMEET_GATEWAY_PORT"):
        cfg["listen_port"] = int(os.environ["DREAMMEET_GATEWAY_PORT"])
    if os.environ.get("DREAMMEET_GATEWAY_API_KEY"):
        key = os.environ["DREAMMEET_GATEWAY_API_KEY"].strip()
        if key:
            cfg.setdefault("gateway_api_keys", [])
            if key not in cfg["gateway_api_keys"]:
                cfg["gateway_api_keys"].append(key)
            cfg.setdefault("backend_api_keys", [])
            if key not in cfg["backend_api_keys"]:
                cfg["backend_api_keys"].append(key)
    return cfg


def create_gateway(cfg: dict[str, Any]) -> tuple[GatewayHTTPServer, BackendRegistry]:
    registry = BackendRegistry(cfg)
    server = GatewayHTTPServer(
        (str(cfg["listen_host"]), int(cfg["listen_port"])),
        registry=registry,
        cfg=cfg,
    )
    return server, registry


def main() -> int:
    parser = argparse.ArgumentParser(description="dreammeet multi-model LLM gateway & load balancer")
    parser.add_argument("--config", "-c", default="/etc/dreammeet-gateway/config.json", help="Path to JSON config")
    parser.add_argument("--host", default=None, help="Override listen host")
    parser.add_argument("--port", type=int, default=None, help="Override listen port")
    args = parser.parse_args()

    cfg_path = args.config if Path(args.config).exists() else None
    cfg = load_gateway_config(cfg_path)
    if args.host:
        cfg["listen_host"] = args.host
    if args.port:
        cfg["listen_port"] = args.port

    level_name = str(cfg.get("log_level") or "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    server, registry = create_gateway(cfg)
    registry.start_background_poller()

    def _handle_shutdown(signum: int, _frame: Any) -> None:
        LOGGER.info("Received signal %s; shutting down cleanly...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    LOGGER.info(
        "dreammeet-gateway listening on http://%s:%s | discovery=%s | legacy=%s | pool=%s-%s | auth=%s",
        cfg["listen_host"],
        cfg["listen_port"],
        registry._effective_discovery_mode(),
        cfg.get("legacy_ports"),
        cfg.get("port_pool_start"),
        cfg.get("port_pool_end"),
        "enforced" if server.gateway_keys else "passthrough",
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        registry.stop()
        server.server_close()
        LOGGER.info("dreammeet-gateway stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
