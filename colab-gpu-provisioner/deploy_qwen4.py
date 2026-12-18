"""Headless optimized deployment script for OpenUncensored/Qwen4-35B-A3B-Uncensored-GGUF on Colab.

Designed to be executed via `colab exec -s <session> -f deploy_qwen4.py`.
Improvements over Qwen4_35B_A3B_Colab.ipynb:
1. Headless-safe: skips blocking `google.colab.output.eval_js(...)` and launches
   `llama-server` + `cloudflared` in detached sessions (`start_new_session=True`).
2. CUDA arch detection: verifies `nvcc --list-gpu-arch` supports detected `sm_XX`
   (e.g. H100=90, G4 RTX PRO 6000 Blackwell=120) with graceful fallback.
3. Faster lean build: compiles only `llama-server` with FlashAttention for all KV quants
   (`-DGGML_CUDA_FA_ALL_QUANTS=ON`), tests/examples disabled.
4. CC Switch / Claude Code / Codex context sizing: uses `--parallel 1` (no slot splitting!)
   with 131072 ctx on >= 75 GiB GPUs (auto-fallback 65536 -> 32768 if startup OOMs).
5. Optional MTP speculative decoding sidecar (`mtp-Qwen4-35B-A3B-Uncensored-Q8_0.gguf`,
   1.88 GiB) detected automatically against compiled `llama-server --help`, with
   graceful fallback to standard decoding if unsupported.
6. Official Qwen4 sampling defaults (thinking on: temp=1.0, top_p=0.95, top_k=20).
7. End-to-end health + OpenAI `/v1/chat/completions` + Anthropic `/v1/messages` +
   public Cloudflare Tunnel verification, saving `/content/deploy_result.json`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _load_local_cfg() -> dict:
    candidates = [Path("/content/config.json"), Path.cwd() / "config.json"]
    if "__file__" in globals():
        candidates.insert(0, Path(__file__).resolve().parent / "config.json")
    for candidate in candidates:
        if candidate.exists():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
    return {}


_CFG = _load_local_cfg()
_DEPLOY_CFG = _CFG.get("deploy") if isinstance(_CFG.get("deploy"), dict) else {}


def _cfg_int(env_key: str, cfg_key: str, default: int) -> int:
    if env_key in os.environ and os.environ[env_key].strip() != "":
        return int(os.environ[env_key])
    val = _DEPLOY_CFG.get(cfg_key)
    return int(val) if val is not None and str(val).strip() != "" else default


def _cfg_str(env_key: str, cfg_key: str, default: str) -> str:
    if env_key in os.environ and os.environ[env_key].strip() != "":
        return os.environ[env_key].strip()
    val = _DEPLOY_CFG.get(cfg_key)
    return str(val).strip() if val is not None and str(val).strip() != "" else default


def _cfg_bool(env_key: str, cfg_key: str, default: bool) -> bool:
    if env_key in os.environ and os.environ[env_key].strip() != "":
        return os.environ[env_key].strip().lower() not in ("0", "false", "no", "off")
    val = _DEPLOY_CFG.get(cfg_key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() not in ("0", "false", "no", "off")


HF_REPO = os.environ.get("QWEN4_HF_REPO") or _CFG.get("hf_repo", "OpenUncensored/Qwen4-35B-A3B-Uncensored-GGUF")
MODEL_ALIAS = os.environ.get("QWEN4_MODEL_ALIAS") or _CFG.get("model_alias", "Qwen4-35B-A3B-Uncensored")
ENGINE_REQUESTED = _cfg_str("QWEN4_ENGINE", "engine", "auto").lower()  # auto | basalt | llama
BASALT_PACK_PRESET = _cfg_str("QWEN4_BASALT_PACK", "basalt_pack", "nvfp4_openuncensored").lower()
BASALT_REPO_OVERRIDE = _cfg_str("QWEN4_BASALT_REPO", "basalt_repo", "")
BASALT_FILE_OVERRIDE = _cfg_str("QWEN4_BASALT_FILE", "basalt_file", "")
BASALT_DRAFTER = _cfg_str("QWEN4_BASALT_DRAFTER", "basalt_drafter", "auto").lower()  # auto | dflash2 | dmtp | mtp | off
BASALT_RELEASE_TAG = _cfg_str("QWEN4_BASALT_VERSION", "basalt_version", "v0.7.3")
QUANT = _cfg_str("QWEN4_QUANT", "quant", "auto")  # auto | Q8_0 | Q6_K | Q4_K_M
ENABLE_VISION = _cfg_bool("QWEN4_ENABLE_VISION", "enable_vision", True)
ENABLE_MTP = _cfg_bool("QWEN4_ENABLE_MTP", "enable_mtp", True)
ENABLE_CLOUDFLARE_TUNNEL = _cfg_bool("QWEN4_ENABLE_TUNNEL", "enable_tunnel", True)
CTX_OVERRIDE = _cfg_int("QWEN4_CTX_SIZE", "ctx_size", 0)
CTX_PER_SLOT_OVERRIDE = _cfg_int("QWEN4_CTX_PER_SLOT", "ctx_per_slot", 0)
PARALLEL_OVERRIDE = _cfg_int("QWEN4_PARALLEL", "parallel", 0)  # 0 = auto (3 on >=90G, 2 on >=75G, 1 otherwise)
KV_TYPE_OVERRIDE = _cfg_str("QWEN4_KV_TYPE", "kv_type", "auto")  # auto (q8_0/int8) | q8_0 | nvfp4 | f16 | bf16
SAFE_KV_POOL = _cfg_bool("QWEN4_SAFE_KV_POOL", "safe_kv_pool", True)  # enforce parallel * ctx_per_slot <= ctx_size
GPU_PLE_OVERRIDE = _cfg_str("QWEN4_GPU_PLE", "gpu_ple", "auto")  # auto | 1 | 0
CACHE_RAM_OVERRIDE = _cfg_int("QWEN4_CACHE_RAM", "cache_ram_mib", 0)  # MiB; 0 = auto (up to 65536)
REASONING_MODE = _cfg_str("QWEN4_REASONING", "reasoning", "on")  # on | off
PORT = int(os.environ.get("QWEN4_PORT") or _CFG.get("local_port", 18080))
SG_FIXED_URL = (os.environ.get("SG_TUNNEL_PUBLIC_URL") or _CFG.get("sg_fixed_url", "")).rstrip("/")
_RAW_GW_EN = _CFG.get("gateway_enabled")
GATEWAY_ENABLED = _cfg_bool(
    "QWEN4_ENABLE_SG_TUNNEL",
    "gateway_enabled",
    True if _RAW_GW_EN is None else bool(_RAW_GW_EN),
)
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
COLAB_ACCOUNT = (os.environ.get("COLAB_ACCOUNT") or _CFG.get("colab_account") or "").strip()
NODE_LABEL = (os.environ.get("NODE_LABEL") or _CFG.get("node_label") or "").strip()

MMPROJ_FILE = "mmproj-Qwen4-35B-A3B-Uncensored-BF16.gguf"
MODEL_DIR = "/content/models"
LLAMA_DIR = "/content/llama.cpp"
LLAMA_SERVER_BIN = f"{LLAMA_DIR}/build/bin/llama-server"
BASALT_DIR = "/content/basalt"
BASALT_BIN = f"{BASALT_DIR}/bin/basalt"
API_KEY_FILE = "/content/qwen4_api_key.txt"
LLAMA_LOG = "/content/llama-server.log"
BASALT_LOG = "/content/basalt-server.log"
CF_LOG = "/content/cloudflared.log"
RESULT_JSON = "/content/deploy_result.json"

BASALT_PACK_CATALOG: dict[str, dict] = {
    "nvfp4_openuncensored": {
        "repo": "sandpies/Qwen4-35B-A3B-OpenUncensored-Calib-NVFP4-Basalt",
        "file": "Qwen4-35B-A3B-OpenUncensored-Calib-NVFP4-Q8Dense-DFlash2.basalt",
        "quant": "NVFP4",
        "min_disk_gib": 48,
    },
    "nvfp4_abliterated": {
        "repo": "SC117/Qwen4-35B-A3B-abliterated-Basalt",
        "file": "Qwen4-35B-A3B-abliterated-NVFP4.basalt",
        "quant": "NVFP4",
        "min_disk_gib": 36,
    },
    "mxfp8_abliterated": {
        "repo": "SC117/Qwen4-35B-A3B-abliterated-Basalt",
        "file": "Qwen4-35B-A3B-abliterated-MXFP8.basalt",
        "quant": "MXFP8",
        "min_disk_gib": 64,
    },
    "nvfp4_official": {
        "repo": "jesdga/Qwen4-35B-A3B-Basalt",
        "file": "Qwen4-35B-A3B-NVFP4.basalt",
        "quant": "NVFP4",
        "min_disk_gib": 36,
    },
}


def run_out(cmd: str) -> str:
    return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.STDOUT).strip()


def run_step(cmd: str) -> None:
    print(f"$ {cmd}", flush=True)
    subprocess.run(cmd, shell=True, check=True)


def _infer_instance_type(gpu_name: str) -> str:
    g = gpu_name.upper()
    if "PRO 6000" in g or "BLACKWELL" in g:
        return "Colab G4"
    if "H100" in g:
        return "Colab H100"
    if "A100" in g:
        return "Colab A100"
    if "L4" in g:
        return "Colab L4"
    if "T4" in g:
        return "Colab T4"
    return "GPU Server"


def detect_hardware() -> dict:
    gpu_line = run_out(
        "nvidia-smi --query-gpu=name,memory.total,memory.used,compute_cap,driver_version --format=csv,noheader"
    ).splitlines()[0]
    parts = [x.strip() for x in gpu_line.split(",")]
    gpu_name, mem_str, mem_used_str, cap_str, drv_ver = parts[:5]
    vram_gib = float(mem_str.split()[0]) / 1024.0
    vram_used_gib = float(mem_used_str.split()[0]) / 1024.0
    cuda_arch = cap_str.replace(".", "")

    disk_total, _, disk_free = shutil.disk_usage("/content")
    free_gib = disk_free / (1024**3)
    total_gib = disk_total / (1024**3)

    mem_total_gib = 0.0
    mem_avail_gib = 0.0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_total_gib = int(line.split()[1]) / (1024**2)
                elif line.startswith("MemAvailable:"):
                    mem_avail_gib = int(line.split()[1]) / (1024**2)
    except OSError:
        pass
    mem_used_gib = max(0.0, mem_total_gib - mem_avail_gib) if mem_avail_gib > 0 else 0.0

    cpu_model = ""
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    cpu_model = line.split(":", 1)[-1].strip()
                    break
    except OSError:
        pass
    cpu_cores = int(os.cpu_count() or 0)

    vm_uptime_s = 0.0
    try:
        vm_uptime_s = float(open("/proc/uptime", encoding="utf-8").read().split()[0])
    except (OSError, ValueError, IndexError):
        pass

    info = {
        "gpu_name": gpu_name,
        "instance_type": _infer_instance_type(gpu_name),
        "vram_gib": round(vram_gib, 1),
        "vram_total_gib": round(vram_gib, 1),
        "vram_used_gib": round(vram_used_gib, 1),
        "compute_cap": cap_str,
        "cuda_arch": cuda_arch,
        "driver_version": drv_ver,
        "cpu_model": cpu_model,
        "cpu_cores": cpu_cores,
        "sys_ram_gib": round(mem_total_gib, 1),
        "ram_total_gib": round(mem_total_gib, 1),
        "ram_used_gib": round(mem_used_gib, 1),
        "disk_free_gib": round(free_gib, 1),
        "disk_total_gib": round(total_gib, 1),
        "hostname": socket.gethostname(),
        "vm_uptime_s": round(vm_uptime_s, 1),
    }
    print("=== [1/6] Hardware ===", flush=True)
    print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
    return info


def pick_cmake_cuda_arch(detected_arch: str) -> str:
    try:
        supported_raw = run_out("nvcc --list-gpu-arch")
        supported = sorted(
            {int(m) for m in re.findall(r"compute_(\d+)", supported_raw)},
            reverse=True,
        )
        nvcc_ver = run_out("nvcc --version | tail -n 1")
        print(f"nvcc: {nvcc_ver} | supported compute arches: {supported[:8]}", flush=True)
        target = int(detected_arch)
        if target in supported:
            return str(target)
        # Pick highest supported arch <= target (PTX forward-compatible via JIT).
        lower = [a for a in supported if a <= target]
        if lower:
            chosen = f"{lower[0]}-virtual"
            print(
                f"[WARN] nvcc lacks native sm_{target}; falling back to {chosen} (PTX JIT).",
                flush=True,
            )
            return str(lower[0])
    except Exception as exc:
        print(f"[WARN] Could not query nvcc architectures ({exc}); using {detected_arch}.", flush=True)
    return detected_arch


def select_model_params(hw: dict) -> dict:
    vram = hw["vram_gib"]
    disk_free = hw["disk_free_gib"]

    if QUANT == "auto":
        if vram >= 75 and disk_free >= 72:
            sel_quant = "Q8_0"
        elif vram >= 55 and disk_free >= 62:
            sel_quant = "Q6_K"
        else:
            sel_quant = "Q4_K_M"
    else:
        sel_quant = QUANT

    quant_file = f"Qwen4-35B-A3B-Uncensored-{sel_quant}.gguf"
    if sel_quant == "Q8_0":
        mtp_file = "mtp-Qwen4-35B-A3B-Uncensored-Q8_0.gguf"
    elif sel_quant == "Q6_K":
        mtp_file = "mtp-Qwen4-35B-A3B-Uncensored-Q8_0.gguf"
    else:
        mtp_file = "mtp-Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"

    sys_ram = hw.get("sys_ram_gib", 0.0)
    if CTX_OVERRIDE > 0:
        ctx_candidates = [CTX_OVERRIDE]
    elif vram >= 90:
        # With q8_0 KV cache (~50% less VRAM than f16), 768K fits comfortably on 96GB G4
        # and guarantees 3 x 256K slots can NEVER overflow the shared KV pool.
        ctx_candidates = [786432, 655360, 524288, 393216, 262144, 131072]
    elif vram >= 75:
        ctx_candidates = [524288, 393216, 262144, 131072, 65536]
    elif vram >= 38:
        ctx_candidates = [16384, 8192]
    else:
        ctx_candidates = [4096]

    if PARALLEL_OVERRIDE > 0:
        parallel = PARALLEL_OVERRIDE
    elif vram >= 90:
        parallel = 3
    elif vram >= 75:
        parallel = 2
    else:
        parallel = 1

    if CTX_PER_SLOT_OVERRIDE > 0:
        ctx_per_slot = CTX_PER_SLOT_OVERRIDE
    elif vram >= 75:
        ctx_per_slot = 262144
    else:
        ctx_per_slot = 0

    if KV_TYPE_OVERRIDE != "auto":
        kv_type_candidates = ["q8_0"] if KV_TYPE_OVERRIDE.lower() == "nvfp4" else [KV_TYPE_OVERRIDE]
    else:
        # Default to q8_0 KV across all tiers: halves KV VRAM vs f16 so 768K fits on G4
        # and 512K fits on H100, eliminating multi-session shared KV pool exhaustion.
        kv_type_candidates = ["q8_0"]

    if GPU_PLE_OVERRIDE == "1":
        gpu_ple_candidates = [True, False]
    elif GPU_PLE_OVERRIDE == "0":
        gpu_ple_candidates = [False]
    else:
        gpu_ple_candidates = [True, False] if vram >= 90 else [False]

    if CACHE_RAM_OVERRIDE > 0:
        cache_ram_mib = CACHE_RAM_OVERRIDE
    elif sys_ram >= 120:
        cache_ram_mib = 65536
    elif sys_ram >= 64:
        cache_ram_mib = 32768
    else:
        cache_ram_mib = 8192

    batch_size = 4096 if vram >= 75 else 2048
    ubatch_size = 1024 if vram >= 75 else 512

    ngl = 999
    if vram < 38 and sel_quant == "Q4_K_M":
        ngl = 24
    elif vram < 60 and sel_quant == "Q8_0":
        ngl = 32

    params = {
        "quant": sel_quant,
        "quant_file": quant_file,
        "mmproj_file": MMPROJ_FILE if ENABLE_VISION else None,
        "mtp_file": mtp_file if ENABLE_MTP else None,
        "ctx_candidates": ctx_candidates,
        "ctx_per_slot": ctx_per_slot,
        "parallel": parallel,
        "kv_type_candidates": kv_type_candidates,
        "gpu_ple_candidates": gpu_ple_candidates,
        "cache_ram_mib": cache_ram_mib,
        "batch_size": batch_size,
        "ubatch_size": ubatch_size,
        "ngl": ngl,
        "reasoning": REASONING_MODE,
    }
    print("=== [2/6] Model Params ===", flush=True)
    print(json.dumps(params, ensure_ascii=False, indent=2), flush=True)
    return params


def resolve_engine(hw: dict) -> str:
    """Resolve effective inference engine ('basalt' | 'llama') for detected GPU hardware.
    Basalt requires NVIDIA Blackwell (sm_120 / sm_121); non-Blackwell GPUs cleanly fall back to llama.cpp."""
    req = str(ENGINE_REQUESTED or "auto").strip().lower()
    if req in ("llama", "llama.cpp", "llama-server"):
        return "llama"
    cuda_arch = str(hw.get("cuda_arch") or "").strip()
    vram_gib = float(hw.get("vram_gib") or 0.0)
    is_blackwell = cuda_arch in ("120", "121")
    if is_blackwell and vram_gib >= 20.0:
        return "basalt"
    print(
        f"[INFO] Engine '{req}' prefers Basalt on Blackwell sm_120/121 (detected sm_{cuda_arch or '?'}, "
        f"{vram_gib:.1f} GiB VRAM); automatically falling back to llama.cpp.",
        flush=True,
    )
    return "llama"


def select_basalt_params(hw: dict) -> dict:
    vram = float(hw.get("vram_gib") or 0.0)
    sys_ram = float(hw.get("sys_ram_gib") or 0.0)
    disk_free = float(hw.get("disk_free_gib") or 0.0)

    preset_key = BASALT_PACK_PRESET if BASALT_PACK_PRESET in BASALT_PACK_CATALOG else "nvfp4_openuncensored"
    preset = dict(BASALT_PACK_CATALOG[preset_key])
    # If requested pack won't fit on disk and a smaller NVFP4 abliterated pack fits, fall back cleanly
    if not (BASALT_REPO_OVERRIDE and BASALT_FILE_OVERRIDE) and disk_free > 0 and disk_free < preset["min_disk_gib"]:
        alt = BASALT_PACK_CATALOG["nvfp4_abliterated"]
        if disk_free >= alt["min_disk_gib"]:
            print(
                f"[WARN] Disk free ({disk_free:.1f} GiB) < {preset['min_disk_gib']} GiB for {preset_key}; "
                "switching to lighter nvfp4_abliterated pack (32 GiB).",
                flush=True,
            )
            preset_key = "nvfp4_abliterated"
            preset = dict(alt)

    repo = BASALT_REPO_OVERRIDE or preset["repo"]
    fname = BASALT_FILE_OVERRIDE or preset["file"]
    quant = "MXFP8" if "mxfp8" in fname.lower() else ("NVFP4" if "nvfp4" in fname.lower() else preset["quant"])

    # In Basalt, --max-context is PER-SLOT max context (up to 1M) backed by an elastic shared KV pool
    if CTX_PER_SLOT_OVERRIDE > 0:
        per_slot_candidates = [min(1048576, CTX_PER_SLOT_OVERRIDE)]
        for step in (524288, 393216, 262144, 131072):
            if step < per_slot_candidates[0]:
                per_slot_candidates.append(step)
    elif CTX_OVERRIDE > 0:
        per_slot_candidates = [min(1048576, CTX_OVERRIDE), 262144, 131072]
    elif vram >= 90:
        per_slot_candidates = [524288, 393216, 262144, 131072]
    elif vram >= 45:
        per_slot_candidates = [262144, 131072, 65536]
    else:
        per_slot_candidates = [131072, 65536, 32768]

    # Deduplicate preserving order
    seen_c: set[int] = set()
    ctx_candidates = [c for c in per_slot_candidates if not (c in seen_c or seen_c.add(c))]

    if PARALLEL_OVERRIDE > 0:
        parallel = max(1, min(16, PARALLEL_OVERRIDE))
    elif vram >= 90:
        parallel = 3
    elif vram >= 45:
        parallel = 2
    else:
        parallel = 1

    raw_kv = KV_TYPE_OVERRIDE.lower()
    if raw_kv == "nvfp4":
        kv_candidates = ["nvfp4", "int8"]
    elif raw_kv in ("f16", "bf16", "fp16"):
        kv_candidates = ["fp16", "int8"]
    else:
        # Default: Basalt recommended int8 KV (near-lossless), stepping to nvfp4 only if OOM
        kv_candidates = ["int8", "nvfp4"]

    if CACHE_RAM_OVERRIDE > 0:
        conv_cache_mib = min(65536, CACHE_RAM_OVERRIDE)
    elif sys_ram >= 120:
        conv_cache_mib = 32768
    elif sys_ram >= 64:
        conv_cache_mib = 16384
    else:
        conv_cache_mib = 0

    drafter = BASALT_DRAFTER if BASALT_DRAFTER in ("auto", "dflash2", "dmtp", "mtp", "off") else "auto"
    if not ENABLE_MTP and drafter == "auto":
        drafter = "off"

    params = {
        "engine": "basalt",
        "basalt_pack": preset_key,
        "basalt_repo": repo,
        "basalt_file": fname,
        "quant": quant,
        "ctx_candidates": ctx_candidates,
        "parallel": parallel,
        "kv_type_candidates": kv_candidates,
        "ple_io": "ram" if sys_ram >= 48 else "direct",
        "conv_cache_mib": conv_cache_mib,
        "drafter": drafter,
        "reasoning": REASONING_MODE,
    }
    print("=== [2/6] Model Params (Basalt Blackwell Native) ===", flush=True)
    print(json.dumps(params, ensure_ascii=False, indent=2), flush=True)
    return params


def _detect_glibc_version() -> tuple[int, int]:
    try:
        out = run_out("ldd --version | head -n 1")
        m = re.search(r"(\d+)\.(\d+)\s*$", out)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return (0, 0)


def install_basalt(hw: dict) -> tuple[str, str, str]:
    """Install Basalt (prefers prebuilt Linux x64 release archive on glibc >= 2.38 -> ~5s,
    falling back cleanly to single-model source build if needed)."""
    print("=== [3/6] Installing Basalt (Blackwell native engine) ===", flush=True)
    os.makedirs(BASALT_DIR, exist_ok=True)
    if not os.path.exists(BASALT_BIN):
        glibc = _detect_glibc_version()
        prebuilt_ok = False
        if glibc >= (2, 38):
            tar_url = (
                f"https://github.com/jesdga95/basalt/releases/download/"
                f"{BASALT_RELEASE_TAG}/basalt-{BASALT_RELEASE_TAG}-linux-x64.tar.gz"
            )
            print(f"Downloading prebuilt Basalt {BASALT_RELEASE_TAG} (glibc {glibc[0]}.{glibc[1]}) ...", flush=True)
            try:
                run_step(
                    f"curl -fSL '{tar_url}' -o /tmp/basalt.tar.gz "
                    f"&& tar -xzf /tmp/basalt.tar.gz --strip-components=1 -C {BASALT_DIR} "
                    f"&& rm -f /tmp/basalt.tar.gz"
                )
                rc_v = subprocess.run([BASALT_BIN, "--version"], capture_output=True).returncode
                prebuilt_ok = rc_v == 0
            except Exception as exc:
                print(f"[WARN] Prebuilt Basalt install failed ({exc}); will try source build.", flush=True)
                prebuilt_ok = False
        if not prebuilt_ok:
            print("Building Basalt from source (-DBASALT_MODELS=qwen4exp) ...", flush=True)
            run_step(
                "apt-get update -qq && DEBIAN_FRONTEND=noninteractive "
                "apt-get install -y -qq ninja-build cmake"
            )
            if not os.path.exists(f"{BASALT_DIR}/.git"):
                shutil.rmtree(BASALT_DIR, ignore_errors=True)
                run_step(f"git clone --depth 1 https://github.com/jesdga95/basalt.git {BASALT_DIR}")
            run_step(f"cd {BASALT_DIR} && cmake --preset release -DBASALT_MODELS=qwen4exp && cmake --build --preset release")
    else:
        print(f"Reusing existing Basalt binary: {BASALT_BIN}", flush=True)

    # Install Python server dependencies (v0.7.3 uses requirements.txt; newer main uses uv.lock/pyproject.toml)
    req_txt = os.path.join(BASALT_DIR, "requirements.txt")
    pyproj = os.path.join(BASALT_DIR, "pyproject.toml")
    if os.path.exists(req_txt):
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", req_txt], check=True)
    elif os.path.exists(pyproj) and shutil.which("uv"):
        run_step(f"cd {BASALT_DIR} && uv sync")

    ver = run_out(f"{BASALT_BIN} --version")
    print(f"Basalt version: {ver}", flush=True)
    serve_help = run_out(f"{BASALT_BIN} serve --help || true")
    eng_help = run_out(f"{BASALT_BIN} --help || true")
    return serve_help, eng_help, ver


def _download_via_curl(repo_id: str, filename: str, dest_dir: str) -> str:
    """Resume-safe direct HTTPS download from Hugging Face (bypasses Xet CDN 429 rate limits
    and emits periodic progress lines so colab exec never hits idle timeout)."""
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, filename)
    url = f"https://huggingface.co/{repo_id}/resolve/main/{filename}"
    cmd = ["curl", "-fSL", "-C", "-", "-o", dest]
    if HF_TOKEN:
        cmd.extend(["-H", f"Authorization: Bearer {HF_TOKEN}"])
    cmd.append(url)

    t0 = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    last_sz = os.path.getsize(dest) if os.path.exists(dest) else 0
    while proc.poll() is None:
        time.sleep(6)
        sz = os.path.getsize(dest) if os.path.exists(dest) else 0
        dt = time.time() - t0
        spd = max(0.0, (sz - last_sz) / (6.0 * 1024**2))
        last_sz = sz
        print(f"  downloading {filename}: {sz / (1024**3):.2f} GiB ({spd:.1f} MiB/s, {dt:.0f}s)", flush=True)
    if proc.returncode != 0:
        err = (proc.stderr.read() or b"").decode("utf-8", errors="replace")
        raise RuntimeError(f"curl download failed (rc={proc.returncode}): {err[-400:]}")
    gib = os.path.getsize(dest) / (1024**3)
    dt = time.time() - t0
    print(f"  OK: {dest} ({gib:.2f} GiB in {dt:.1f}s)", flush=True)
    return dest


def download_basalt_pack(params: dict) -> str:
    print("=== [4/6] Downloading Basalt model pack (HF) ===", flush=True)
    os.makedirs(MODEL_DIR, exist_ok=True)
    repo = params["basalt_repo"]
    fname = params["basalt_file"]
    candidate = os.path.join(MODEL_DIR, fname)
    # Require >= 20 GiB so partial/aborted downloads are resumed via curl -C -
    if os.path.exists(candidate) and os.path.getsize(candidate) > 20 * 1024**3:
        gib = os.path.getsize(candidate) / (1024**3)
        print(f"  CACHED: {candidate} ({gib:.2f} GiB)", flush=True)
        return candidate
    print(f"Downloading {repo}/{fname} ...", flush=True)
    return _download_via_curl(repo, fname, MODEL_DIR)


def _stop_all_inference_servers() -> None:
    _stop_existing("llama-server")
    _stop_existing("/content/basalt/bin/basalt")
    _stop_existing("serve/server.py")


def _try_launch_basalt(
    model_path: str,
    serve_help: str,
    eng_help: str,
    per_slot_ctx: int,
    kv_type: str,
    parallel: int,
    params: dict,
    api_key: str,
) -> tuple[bool, list[str], str, str, int]:
    _stop_all_inference_servers()
    time.sleep(1.5)

    eff_parallel = max(1, int(parallel))
    cmd = [
        BASALT_BIN,
        "serve",
        model_path,
        "--python", sys.executable,
        "--alias", MODEL_ALIAS,
        "--host", "0.0.0.0",
        "--port", str(PORT),
        "--api-key-file", API_KEY_FILE,
        "--max-context", str(per_slot_ctx),
        "--kv", kv_type,
        "--max-running", str(eff_parallel),
    ]

    if "--allowed-host" in serve_help:
        cmd.extend(["--allowed-host", "*"])
    if "--fit-max-tokens" in serve_help:
        cmd.append("--fit-max-tokens")
    if "--health-loading" in serve_help:
        cmd.extend(["--health-loading", "503"])
    if "--kv-pool" in serve_help:
        cmd.append("--kv-pool")

    if ENABLE_VISION and "--vision" in serve_help:
        cmd.extend(["--vision", "dynamic"])
        if "--media-cache" in serve_help:
            cmd.append("--media-cache")

    ple_io = str(params.get("ple_io") or "direct")
    if ple_io == "ram" and "--ple-io" in eng_help:
        cmd.extend(["--ple-io", "ram"])

    conv_mib = int(params.get("conv_cache_mib") or 0)
    if conv_mib > 0 and "--conversation-cache-mib" in eng_help:
        cmd.extend(["--conversation-cache-mib", str(conv_mib)])

    drafter = str(params.get("drafter") or "auto")
    active_drafter = "dflash2"
    if drafter == "off":
        if "--spec" in eng_help:
            cmd.extend(["--spec", "0"])
        active_drafter = "off"
    elif drafter in ("dflash2", "dmtp", "mtp"):
        if "--drafter" in eng_help:
            cmd.extend(["--drafter", drafter])
        active_drafter = drafter

    if params.get("reasoning") == "off" and "--reasoning-effort" in serve_help:
        cmd.extend(["--reasoning-effort", "none"])

    print(
        f"Launching basalt (ctx_per_slot={per_slot_ctx}, max_running={eff_parallel}, "
        f"kv={kv_type}, ple_io={ple_io}, drafter={active_drafter}, vision={ENABLE_VISION}): "
        + " ".join(cmd),
        flush=True,
    )
    log_fp = open(BASALT_LOG, "w", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        cwd=BASALT_DIR,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )

    for _ in range(180):
        if proc.poll() is not None:
            tail = run_out(f"tail -n 60 {BASALT_LOG}")
            return False, cmd, tail, active_drafter, eff_parallel
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as resp:
                body_raw = resp.read().decode("utf-8", errors="replace")
                if resp.status == 200:
                    try:
                        hb = json.loads(body_raw)
                        if hb.get("loaded") is not False:
                            return True, cmd, "", active_drafter, eff_parallel
                    except Exception:
                        return True, cmd, "", active_drafter, eff_parallel
        except Exception:
            pass
        time.sleep(2)

    _stop_all_inference_servers()
    tail = run_out(f"tail -n 60 {BASALT_LOG}")
    return False, cmd, f"Timeout waiting for Basalt /health.\n{tail}", active_drafter, eff_parallel


def build_llama_server(hw: dict) -> str:
    print("=== [3/6] Building llama.cpp (llama-server) ===", flush=True)
    if not os.path.exists(LLAMA_SERVER_BIN):
        cmake_arch = pick_cmake_cuda_arch(hw["cuda_arch"])
        run_step(
            "apt-get update -qq && DEBIAN_FRONTEND=noninteractive "
            "apt-get install -y -qq ninja-build libcurl4-openssl-dev ccache"
        )
        if not os.path.exists(LLAMA_DIR):
            run_step(f"git clone --depth 1 https://github.com/ggml-org/llama.cpp.git {LLAMA_DIR}")
        run_step(
            f"cmake -S {LLAMA_DIR} -B {LLAMA_DIR}/build -G Ninja "
            f"-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES={cmake_arch} "
            f"-DGGML_CUDA_FA_ALL_QUANTS=ON "
            f"-DLLAMA_CURL=ON -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF "
            f"-DCMAKE_BUILD_TYPE=Release"
        )
        run_step(f"cmake --build {LLAMA_DIR}/build --target llama-server -j$(nproc)")
    else:
        print(f"Reusing existing binary: {LLAMA_SERVER_BIN}", flush=True)

    ver = run_out(f"{LLAMA_SERVER_BIN} --version")
    print(f"llama-server version: {ver}", flush=True)
    return run_out(f"{LLAMA_SERVER_BIN} --help")


def download_weights(params: dict) -> dict[str, str]:
    print("=== [4/6] Downloading Hugging Face weights ===", flush=True)
    os.makedirs(MODEL_DIR, exist_ok=True)
    files = [params["quant_file"]]
    if params["mmproj_file"]:
        files.append(params["mmproj_file"])
    if params["mtp_file"]:
        files.append(params["mtp_file"])

    paths: dict[str, str] = {}
    missing: list[str] = []
    for fname in files:
        candidate = os.path.join(MODEL_DIR, fname)
        if os.path.exists(candidate) and os.path.getsize(candidate) > 100 * 1024 * 1024:
            gib = os.path.getsize(candidate) / (1024**3)
            print(f"  CACHED: {candidate} ({gib:.2f} GiB)", flush=True)
            paths[fname] = candidate
        else:
            missing.append(fname)

    if not missing:
        return paths

    rc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "-U", "huggingface_hub[hf_xet]"]
    ).returncode
    if rc != 0:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-U", "huggingface_hub"],
            check=True,
        )

    os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
    if HF_TOKEN:
        os.environ["HF_TOKEN"] = HF_TOKEN

    from huggingface_hub import hf_hub_download

    for fname in missing:
        t0 = time.time()
        print(f"Downloading {HF_REPO}/{fname} ...", flush=True)
        try:
            lp = hf_hub_download(repo_id=HF_REPO, filename=fname, local_dir=MODEL_DIR)
            gib = os.path.getsize(lp) / (1024**3)
            dt = time.time() - t0
            print(f"  OK: {lp} ({gib:.2f} GiB in {dt:.1f}s)", flush=True)
            paths[fname] = lp
        except Exception as exc:
            print(f"[WARN] hf_hub_download failed ({exc}); retrying via direct HTTPS curl ...", flush=True)
            paths[fname] = _download_via_curl(HF_REPO, fname, MODEL_DIR)
    return paths


def _get_or_create_api_key() -> str:
    if os.path.exists(API_KEY_FILE):
        key = open(API_KEY_FILE, encoding="utf-8").read().strip()
        if key:
            return key
    key = "sk-qwen4-" + secrets.token_hex(20)
    with open(API_KEY_FILE, "w", encoding="utf-8") as fh:
        fh.write(key)
    os.chmod(API_KEY_FILE, 0o600)
    return key


def _stop_existing(pattern: str) -> None:
    subprocess.run(f"pkill -f '{pattern}' || true", shell=True)


def _resolve_safe_slot_layout(ctx_size: int, parallel: int, ctx_per_slot: int) -> tuple[int, int]:
    """Enforce `eff_parallel * eff_ctx_per_slot <= ctx_size` when SAFE_KV_POOL is enabled.

    Prevents concurrent long-context requests (e.g. multiple 200K Codex sessions) from
    collectively exceeding `--ctx-size` and triggering a `Context size has been exceeded`
    avalanche that cancels every active slot at once; extra requests queue safely instead.
    """
    eff_parallel = max(1, int(parallel))
    eff_cps = min(int(ctx_per_slot), ctx_size) if ctx_per_slot > 0 else ctx_size
    if SAFE_KV_POOL and eff_parallel > 1:
        if ctx_per_slot > 0 and ctx_size >= eff_cps:
            eff_parallel = min(eff_parallel, max(1, ctx_size // eff_cps))
        else:
            eff_cps = max(4096, ctx_size // eff_parallel)
    return eff_parallel, eff_cps


def _try_launch_server(
    model_path: str,
    mmproj_path: str | None,
    mtp_path: str | None,
    help_text: str,
    ctx_size: int,
    kv_type: str,
    gpu_ple: bool,
    params: dict,
    api_key: str,
) -> tuple[bool, list[str], str, bool, int, int]:
    _stop_all_inference_servers()
    time.sleep(1.5)

    eff_parallel, eff_cps = _resolve_safe_slot_layout(
        ctx_size, params["parallel"], params.get("ctx_per_slot", 0)
    )

    cmd = [
        LLAMA_SERVER_BIN,
        "--model", model_path,
        "--alias", MODEL_ALIAS,
        "--host", "0.0.0.0",
        "--port", str(PORT),
        "--api-key", api_key,
        "--n-gpu-layers", str(params["ngl"]),
        "--ctx-size", str(ctx_size),
        "--parallel", str(eff_parallel),
        "--batch-size", str(params["batch_size"]),
        "--ubatch-size", str(params["ubatch_size"]),
        "--flash-attn", "on",
        "--cache-type-k", kv_type,
        "--cache-type-v", kv_type,
        "--jinja",
        "--metrics",
    ]

    if "--kv-unified" in help_text and eff_parallel > 1:
        cmd.append("--kv-unified")
        if eff_cps and eff_cps < ctx_size and "--kv-unified-per-slot" in help_text:
            cmd.extend(["--kv-unified-per-slot", str(eff_cps)])

    if "--cache-ram" in help_text and params.get("cache_ram_mib", 0) > 0:
        cmd.extend(["--cache-ram", str(params["cache_ram_mib"])])
    if "--cache-idle-slots" in help_text:
        cmd.append("--cache-idle-slots")
    if "--ctx-checkpoints" in help_text:
        cmd.extend(["--ctx-checkpoints", "64"])
    if "--checkpoint-min-step" in help_text:
        cmd.extend(["--checkpoint-min-step", "4096"])

    if gpu_ple and "--lazy-mode" in help_text and "--override-tensor" in help_text:
        cmd.extend(["--lazy-mode", "off", "--override-tensor", r"per_layer_token_embd\.weight=CUDA0"])

    if params["reasoning"] == "off":
        if "--reasoning" in help_text:
            cmd.extend(["--reasoning", "off"])
        cmd.extend(["--temp", "0.7", "--top-p", "0.8", "--top-k", "20", "--presence-penalty", "1.5"])
    else:
        cmd.extend(["--temp", "1.0", "--top-p", "0.95", "--top-k", "20"])

    if mmproj_path:
        cmd.extend(["--mmproj", mmproj_path])

    mtp_active = False
    if mtp_path:
        if "--spec-draft-model" in help_text and "--spec-type" in help_text:
            cmd.extend([
                "--spec-draft-model", mtp_path,
                "--spec-draft-ngl", "999",
                "--spec-type", "draft-mtp",
                "--spec-draft-n-max", "3",
            ])
            mtp_active = True
        elif "--model-draft" in help_text and "--spec-type" in help_text:
            cmd.extend([
                "--model-draft", mtp_path,
                "--n-gpu-layers-draft", "999",
                "--spec-type", "draft-mtp",
                "--spec-draft-n-max", "3",
            ])
            mtp_active = True
        else:
            print("[INFO] MTP sidecar flag not recognized in --help; skipping MTP.", flush=True)

    print(
        f"Launching llama-server (ctx={ctx_size}, parallel={eff_parallel}, per_slot={eff_cps}, "
        f"kv={kv_type}, gpu_ple={gpu_ple}, mtp={mtp_active}, safe_kv_pool={SAFE_KV_POOL}): "
        + " ".join(cmd).replace(api_key, "***"),
        flush=True,
    )
    log_fp = open(LLAMA_LOG, "w", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )

    for _ in range(180):
        if proc.poll() is not None:
            tail = run_out(f"tail -n 50 {LLAMA_LOG}")
            return False, cmd, tail, mtp_active, eff_parallel, eff_cps
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as resp:
                if resp.status == 200:
                    return True, cmd, "", mtp_active, eff_parallel, eff_cps
        except Exception:
            pass
        time.sleep(2)

    _stop_existing("llama-server")
    tail = run_out(f"tail -n 50 {LLAMA_LOG}")
    return False, cmd, f"Timeout waiting for /health.\n{tail}", mtp_active, eff_parallel, eff_cps


def start_sg_reverse_tunnel(api_key: str = "") -> str | None:
    """Start auto-reconnecting SSH reverse tunnel to VPS gateway if enabled & assets exist."""
    if not GATEWAY_ENABLED:
        print("[INFO] gateway_enabled=false (standalone mode); skipping reverse tunnel.", flush=True)
        return None
    key_file = "/content/.colab_sg_tunnel_ed25519"
    script_file = "/content/start_sg_tunnel.sh"
    if not (os.path.exists(key_file) and os.path.exists(script_file)):
        return None
    try:
        subprocess.run(
            "command -v ssh >/dev/null || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-client)",
            shell=True,
            check=True,
        )
        raw_sh = Path(script_file).read_bytes()
        if b"\r\n" in raw_sh:
            Path(script_file).write_bytes(raw_sh.replace(b"\r\n", b"\n"))
        os.chmod(script_file, 0o700)
        env = os.environ.copy()
        if _CFG.get("sg_tunnel_host"):
            env.setdefault("SG_TUNNEL_HOST", str(_CFG["sg_tunnel_host"]))
        if _CFG.get("sg_tunnel_user"):
            env.setdefault("SG_TUNNEL_USER", str(_CFG["sg_tunnel_user"]))
        if _CFG.get("sg_tunnel_port"):
            env.setdefault("SG_TUNNEL_REMOTE_PORT", str(_CFG["sg_tunnel_port"]))
        if _CFG.get("sg_tunnel_port_pool"):
            env.setdefault("SG_TUNNEL_PORT_POOL", str(_CFG["sg_tunnel_port_pool"]))
        if SG_FIXED_URL:
            env.setdefault("SG_TUNNEL_PUBLIC_URL", SG_FIXED_URL)
        if api_key:
            env.setdefault("QWEN4_API_KEY", api_key)
        env.setdefault("QWEN4_PORT", str(PORT))
        subprocess.run(["bash", script_file], check=True, env=env)
        return SG_FIXED_URL or None
    except Exception as exc:
        print(f"[WARN] Failed to start SG reverse tunnel: {exc}", flush=True)
        return None


def report_node_meta(result: dict, api_key: str) -> None:
    """Best-effort push of hardware specs & real server started_at to gateway `/_gateway/node_meta`."""
    gw_url = (result.get("sg_fixed_url") or SG_FIXED_URL or "").rstrip("/")
    port_raw = result.get("claimed_remote_port")
    if not gw_url or not port_raw:
        return
    try:
        port_num = int(port_raw)
    except (TypeError, ValueError):
        return
    hw = result.get("hardware") or {}
    payload = {
        "port": port_num,
        "started_at": result.get("started_at"),
        "vm_uptime_s": hw.get("vm_uptime_s"),
        "hardware": {
            "gpu_name": hw.get("gpu_name"),
            "instance_type": hw.get("instance_type"),
            "vram_total_gib": hw.get("vram_total_gib") or hw.get("vram_gib"),
            "vram_used_gib": hw.get("vram_used_gib"),
            "gpu_util_pct": hw.get("gpu_util_pct"),
            "cpu_model": hw.get("cpu_model"),
            "cpu_cores": hw.get("cpu_cores"),
            "ram_total_gib": hw.get("ram_total_gib") or hw.get("sys_ram_gib"),
            "ram_used_gib": hw.get("ram_used_gib"),
            "disk_total_gib": hw.get("disk_total_gib"),
            "disk_free_gib": hw.get("disk_free_gib"),
            "hostname": hw.get("hostname"),
            "driver_version": hw.get("driver_version"),
            "compute_cap": hw.get("compute_cap"),
        },
        "runtime": {
            "engine": result.get("engine"),
            "drafter": result.get("drafter"),
            "quant": result.get("quant"),
            "ctx_size": result.get("ctx_size"),
            "ctx_per_slot": result.get("ctx_per_slot"),
            "kv_type": result.get("kv_type"),
            "parallel": result.get("parallel"),
            "mtp_enabled": result.get("mtp_enabled"),
            "vision_enabled": result.get("vision_enabled"),
            "gpu_ple_resident": result.get("gpu_ple_resident"),
            "cache_ram_mib": result.get("cache_ram_mib"),
            "cloudflare_url": result.get("cloudflare_url"),
            "account": result.get("account") or COLAB_ACCOUNT,
            "label": result.get("node_label") or NODE_LABEL,
        },
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    st, body = _http_json(f"{gw_url}/_gateway/node_meta", payload, headers, timeout=10)
    print(f"[INFO] Gateway node_meta push (port={port_num}) -> HTTP {st}: {str(body)[:160]}", flush=True)


def start_cloudflare_tunnel() -> str | None:
    if not ENABLE_CLOUDFLARE_TUNNEL:
        return None
    _stop_existing("cloudflared")
    time.sleep(1)
    cf_bin = "/usr/local/bin/cloudflared"
    if not os.path.exists(cf_bin):
        run_step(
            f"wget -qO {cf_bin} "
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 "
            f"&& chmod +x {cf_bin}"
        )
    cf_fp = open(CF_LOG, "w", encoding="utf-8")
    subprocess.Popen(
        [cf_bin, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{PORT}"],
        stdout=cf_fp,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(35):
        time.sleep(1)
        if os.path.exists(CF_LOG):
            txt = open(CF_LOG, encoding="utf-8", errors="replace").read()
            m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", txt)
            if m:
                return m.group(0)
    return None


def _http_json(url: str, payload: dict | None, headers: dict[str, str], timeout: int = 90) -> tuple[int, dict | str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(body)
            except json.JSONDecodeError:
                return resp.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, body[:600]
    except Exception as exc:
        return 0, str(exc)


def verify_endpoints(public_url: str | None, api_key: str) -> dict:
    print("=== [6/6] Verifying OpenAI & Anthropic APIs ===", flush=True)
    local_base = f"http://127.0.0.1:{PORT}"
    results: dict = {}

    # 1. Local OpenAI /v1/chat/completions
    t0 = time.time()
    st_oai, body_oai = _http_json(
        f"{local_base}/v1/chat/completions",
        {
            "model": MODEL_ALIAS,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "max_tokens": 32,
            "reasoning_effort": "none",
        },
        {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    results["local_openai_chat"] = {
        "status": st_oai,
        "latency_s": round(time.time() - t0, 2),
        "timings": body_oai.get("timings") if isinstance(body_oai, dict) else None,
        "preview": (
            body_oai["choices"][0]["message"].get("content", "")
            if isinstance(body_oai, dict) and body_oai.get("choices")
            else str(body_oai)[:300]
        ),
    }

    # 2. Local Anthropic /v1/messages (Claude Code native)
    st_ant, body_ant = _http_json(
        f"{local_base}/v1/messages",
        {
            "model": MODEL_ALIAS,
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
        },
        {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
    )
    results["local_anthropic_messages"] = {
        "status": st_ant,
        "preview": str(body_ant.get("content", body_ant))[:300] if isinstance(body_ant, dict) else str(body_ant)[:300],
    }

    # 2b. Local Anthropic /v1/messages with Authorization: Bearer (ANTHROPIC_AUTH_TOKEN)
    st_ant_b, body_ant_b = _http_json(
        f"{local_base}/v1/messages",
        {
            "model": MODEL_ALIAS,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "OK"}],
        },
        {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "anthropic-version": "2023-06-01",
        },
    )
    results["local_anthropic_bearer"] = {"status": st_ant_b}

    # 3. Local OpenAI /v1/responses (Codex wire_api probe)
    st_rsp, body_rsp = _http_json(
        f"{local_base}/v1/responses",
        {"model": MODEL_ALIAS, "input": "Reply with exactly: OK", "max_output_tokens": 32},
        {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    results["local_openai_responses"] = {
        "status": st_rsp,
        "preview": str(body_rsp)[:200],
    }

    # 4. Public Cloudflare Tunnel /v1/models check (retry for DNS propagation)
    if public_url:
        # Brief initial settle so Colab VM's GCE DNS resolver doesn't negatively cache brand-new *.trycloudflare.com
        time.sleep(4)
        pub_status, pub_body = 0, ""
        for attempt_idx in range(18):
            pub_status, pub_body = _http_json(
                f"{public_url}/v1/models",
                None,
                {"Authorization": f"Bearer {api_key}"},
                timeout=15,
            )
            if pub_status == 200:
                break
            if attempt_idx < 17:
                time.sleep(3)
        pub_preview = str(pub_body)[:300]
        pub_entry: dict = {"status": pub_status, "preview": pub_preview}
        if pub_status == 0 and any(
            k in pub_preview.lower()
            for k in ("name or service not known", "temporary failure in name resolution", "nodename nor servname")
        ):
            pub_entry["note"] = (
                "Cloudflare 临时域名 DNS 仍在传播中（Colab 内部解析延迟），"
                "公网隧道已正常运行，通常 30-60 秒内即可外部正常访问"
            )
        results["public_tunnel_models"] = pub_entry

    return results


def _deploy_basalt(hw: dict, api_key: str) -> dict:
    params = select_basalt_params(hw)
    serve_help, eng_help, basalt_ver = install_basalt(hw)
    model_path = download_basalt_pack(params)

    print("=== [5/6] Starting Basalt server ===", flush=True)
    launched = False
    chosen_cps = 0
    chosen_parallel = params["parallel"]
    chosen_kv = params["kv_type_candidates"][0]
    chosen_drafter = params["drafter"]
    used_cmd: list[str] = []
    last_err = ""

    par_candidates = [params["parallel"]]
    if params["parallel"] > 1:
        par_candidates.append(1)

    for try_cps in params["ctx_candidates"]:
        for try_kv in params["kv_type_candidates"]:
            for try_par in par_candidates:
                ok, cmd, err, act_draft, eff_par = _try_launch_basalt(
                    model_path, serve_help, eng_help, try_cps, try_kv, try_par, params, api_key
                )
                if ok:
                    launched = True
                    chosen_cps = try_cps
                    chosen_parallel = eff_par
                    chosen_kv = try_kv
                    chosen_drafter = act_draft
                    used_cmd = cmd
                    break
                last_err = err
                print(
                    f"[WARN] Basalt start failed (ctx_per_slot={try_cps}, max_running={try_par}, kv={try_kv}):\n{err[-600:]}",
                    flush=True,
                )
            if launched:
                break
        if launched:
            break

    if not launched:
        raise RuntimeError(f"Failed to start Basalt across all candidates.\n{last_err}")

    return {
        "engine": "basalt",
        "engine_version": basalt_ver,
        "basalt_pack": params["basalt_pack"],
        "quant": params["quant"],
        "ctx_size": chosen_cps * chosen_parallel,
        "ctx_per_slot": chosen_cps,
        "parallel": chosen_parallel,
        "kv_type": chosen_kv,
        "gpu_ple_resident": params["ple_io"] == "ram",
        "cache_ram_mib": params["conv_cache_mib"],
        "batch_size": 0,
        "ubatch_size": 0,
        "vision_enabled": ENABLE_VISION,
        "mtp_enabled": chosen_drafter != "off",
        "drafter": chosen_drafter,
        "launch_cmd": " ".join(used_cmd).replace(api_key, "***"),
    }


def _deploy_llama(hw: dict, api_key: str) -> dict:
    params = select_model_params(hw)
    help_text = build_llama_server(hw)
    paths = download_weights(params)

    model_path = paths[params["quant_file"]]
    mmproj_path = paths.get(params["mmproj_file"]) if params["mmproj_file"] else None
    mtp_path = paths.get(params["mtp_file"]) if params["mtp_file"] else None

    print("=== [5/6] Starting llama-server ===", flush=True)
    launched = False
    chosen_ctx = 0
    chosen_parallel = params["parallel"]
    chosen_ctx_per_slot = params.get("ctx_per_slot", 0)
    chosen_kv = "q8_0"
    chosen_ple = False
    used_mtp = False
    used_cmd: list[str] = []
    last_err = ""

    # Try GPU-resident PLE + q8_0 KV + largest overflow-safe ctx + MTP first, stepping down cleanly on OOM.
    mtp_modes = [mtp_path, None] if mtp_path else [None]
    for try_ctx in params["ctx_candidates"]:
        for try_ple in params["gpu_ple_candidates"]:
            for try_kv in params["kv_type_candidates"]:
                for try_mtp in mtp_modes:
                    ok, cmd, err, mtp_active, eff_par, eff_cps = _try_launch_server(
                        model_path, mmproj_path, try_mtp, help_text, try_ctx, try_kv, try_ple, params, api_key
                    )
                    if ok:
                        launched = True
                        chosen_ctx = try_ctx
                        chosen_parallel = eff_par
                        chosen_ctx_per_slot = eff_cps
                        chosen_kv = try_kv
                        chosen_ple = try_ple
                        used_mtp = mtp_active
                        used_cmd = cmd
                        break
                    last_err = err
                    print(
                        f"[WARN] Start failed (ctx={try_ctx}, parallel={eff_par}, kv={try_kv}, ple={try_ple}, mtp={mtp_active}):\n{err[-600:]}",
                        flush=True,
                    )
                    if try_mtp is not None and not mtp_active:
                        break
                if launched:
                    break
            if launched:
                break
        if launched:
            break

    if not launched:
        raise RuntimeError(f"Failed to start llama-server across all candidates.\n{last_err}")

    return {
        "engine": "llama-server",
        "quant": params["quant"],
        "ctx_size": chosen_ctx,
        "ctx_per_slot": chosen_ctx_per_slot,
        "parallel": chosen_parallel,
        "kv_type": chosen_kv,
        "gpu_ple_resident": chosen_ple,
        "cache_ram_mib": params["cache_ram_mib"],
        "batch_size": params["batch_size"],
        "ubatch_size": params["ubatch_size"],
        "vision_enabled": mmproj_path is not None,
        "mtp_enabled": used_mtp,
        "drafter": "mtp" if used_mtp else "off",
        "launch_cmd": " ".join(used_cmd).replace(api_key, "***"),
    }


def main() -> int:
    hw = detect_hardware()
    api_key = _get_or_create_api_key()
    target_engine = resolve_engine(hw)
    if target_engine == "basalt":
        try:
            dep_info = _deploy_basalt(hw, api_key)
        except Exception as exc:
            if ENGINE_REQUESTED == "auto":
                print(
                    f"[WARN] Basalt deployment failed ({exc}); ENGINE=auto falling back cleanly to llama.cpp.",
                    flush=True,
                )
                dep_info = _deploy_llama(hw, api_key)
            else:
                raise
    else:
        dep_info = _deploy_llama(hw, api_key)

    started_at = round(time.time(), 1)
    sg_url = start_sg_reverse_tunnel(api_key=api_key)
    public_url = sg_url or start_cloudflare_tunnel()
    cf_url = start_cloudflare_tunnel() if (sg_url and ENABLE_CLOUDFLARE_TUNNEL) else (None if sg_url else public_url)
    checks = verify_endpoints(public_url, api_key)
    vram_after = run_out(
        "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv"
    )
    try:
        v_line = run_out("nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv,noheader").splitlines()[0]
        v_parts = [x.strip() for x in v_line.split(",")]
        hw["vram_used_gib"] = round(float(v_parts[0].split()[0]) / 1024.0, 1)
        if len(v_parts) > 1:
            hw["gpu_util_pct"] = int(float(v_parts[1].replace("%", "").strip()))
    except Exception:
        pass

    claimed_port = None
    if sg_url and os.path.exists("/content/sg-tunnel.port"):
        try:
            claimed_port = int(open("/content/sg-tunnel.port", encoding="utf-8").read().strip())
        except (OSError, ValueError):
            claimed_port = None

    result = {
        "started_at": started_at,
        "claimed_remote_port": claimed_port,
        "account": COLAB_ACCOUNT,
        "node_label": NODE_LABEL,
        "hardware": hw,
        "engine": dep_info["engine"],
        "engine_version": dep_info.get("engine_version", ""),
        "basalt_pack": dep_info.get("basalt_pack", ""),
        "drafter": dep_info.get("drafter", ""),
        "quant": dep_info["quant"],
        "model_alias": MODEL_ALIAS,
        "ctx_size": dep_info["ctx_size"],
        "ctx_per_slot": dep_info["ctx_per_slot"],
        "parallel": dep_info["parallel"],
        "safe_kv_pool": SAFE_KV_POOL,
        "kv_type": dep_info["kv_type"],
        "gpu_ple_resident": dep_info["gpu_ple_resident"],
        "cache_ram_mib": dep_info["cache_ram_mib"],
        "batch_size": dep_info["batch_size"],
        "ubatch_size": dep_info["ubatch_size"],
        "vision_enabled": dep_info["vision_enabled"],
        "mtp_enabled": dep_info["mtp_enabled"],
        "api_key": api_key,
        "public_url": public_url,
        "sg_fixed_url": sg_url,
        "cloudflare_url": cf_url,
        "openai_base_url": f"{public_url}/v1" if public_url else None,
        "anthropic_base_url": public_url,
        "vram_after_load": vram_after,
        "checks": checks,
        "launch_cmd": dep_info["launch_cmd"],
    }
    with open(RESULT_JSON, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    os.chmod(RESULT_JSON, 0o600)
    report_node_meta(result, api_key)

    print("\n=== DEPLOY_RESULT_JSON_BEGIN ===", flush=True)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    print("=== DEPLOY_RESULT_JSON_END ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
