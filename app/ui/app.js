(() => {
  const APP_TOKEN = document.querySelector('meta[name="app-token"]')?.content || "";

  const state = {
    activeView: "overview",
    ovLogMode: "auto",
    fullLogSource: "provisioner",
    fullLogAccountId: "",
    focusedAccountId: "",
    lastSnapshot: null,
    lastSnapshotAt: 0,
    lastHiddenAt: 0,
    configLoaded: false,
    busyAction: false,
    busyAccountId: "",
    resumingSync: false,
    resumeGuardUntil: 0,
    snapshotInFlight: false,
    pollTimer: null,
    guardTimer: null,
    privacyMode: true,
    revealedKeys: new Set(),
    revealedAccounts: new Set(),
    topKeyRevealed: false,
    updatePollTimer: null,
    lastBoundPortableToken: "",
  };

  const VIEW_TITLES = {
    overview: "总览与业务流水线",
    gateway: "节点配置与 API 接入",
    logs: "实时日志中心",
    config: "参数与调优配置",
  };

  const STAGE_LABELS = {
    done: "已完成",
    running: "进行中",
    warn: "需关注",
    error: "异常",
    idle: "待命",
  };

  // ---------- Helpers ----------

  function escHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function maskSecret(key) {
    const s = String(key || "").trim();
    if (!s) return "未配置";
    if (s.length <= 12) return "••••••••";
    return `${s.slice(0, 8)}••••••••••••${s.slice(-4)}`;
  }

  function maskAccount(acct) {
    const s = String(acct || "").trim();
    if (!s) return "未上报";
    const at = s.indexOf("@");
    if (at > 0) {
      const local = s.slice(0, at);
      const domain = s.slice(at);
      if (local.length <= 2) return `${local[0]}***${domain}`;
      if (local.length <= 5) return `${local.slice(0, 2)}***${domain}`;
      return `${local.slice(0, 2)}***${local.slice(-2)}${domain}`;
    }
    if (s.length <= 4) return `${s[0]}***`;
    return `${s.slice(0, 2)}***${s.slice(-2)}`;
  }

  function updatePrivacyButton() {
    const btn = document.getElementById("btn-privacy-toggle");
    if (!btn) return;
    if (state.privacyMode) {
      btn.classList.remove("privacy-off");
      btn.classList.add("privacy-on");
      btn.textContent = "🔒 脱敏: 开";
    } else {
      btn.classList.remove("privacy-on");
      btn.classList.add("privacy-off");
      btn.textContent = "🔓 脱敏: 关";
    }
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${s % 60}s`;
    return `${s}s`;
  }

  function formatEpochTime(ts) {
    if (!ts) return "";
    try {
      const d = new Date(Number(ts) * 1000);
      const pad = (x) => String(x).padStart(2, "0");
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    } catch (_) {
      return "";
    }
  }

  function formatAgeShort(ts) {
    if (!ts) return "";
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - Number(ts)));
    if (diff < 15) return "刚刚";
    if (diff < 60) return `${diff}s前`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m前`;
    return `${Math.floor(diff / 3600)}h前`;
  }

  function formatCu(val) {
    const num = Number(val);
    if (!Number.isFinite(num)) return "--";
    return num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function shortCpuName(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    return s.replace(/\(R\)|\(TM\)|CPU\s+/gi, "").replace(/\s+/g, " ").trim();
  }

  function colorizeLogLines(lines, filterText = "") {
    const needle = filterText.trim().toLowerCase();
    const filtered = needle
      ? lines.filter((l) => l.toLowerCase().includes(needle))
      : lines;
    if (!filtered.length) {
      return '<span style="color:#64748b">(暂无匹配日志)</span>';
    }
    return filtered
      .map((line) => {
        const escaped = escHtml(line);
        if (/\b(ERR|ERROR|FAIL|FAILED|Exception|Traceback)\b/i.test(line)) {
          return `<span class="log-line-err">${escaped}</span>`;
        }
        if (/\b(WARN|WARNING|注意|HTTP 503|408)\b/i.test(line)) {
          return `<span class="log-line-warn">${escaped}</span>`;
        }
        if (/\b(OK|SUCCESS|已上线|completed|BUSY)\b/.test(line)) {
          return `<span class="log-line-ok">${escaped}</span>`;
        }
        return escaped;
      })
      .join("\n");
  }

  function showToast(msg, kind = "ok") {
    const stack = document.getElementById("toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 220);
    }, 3600);
  }

  async function copyText(text, label = "") {
    const val = String(text || "").trim();
    if (!val || val === "--" || val === "未配置") {
      showToast("当前项为空，无可复制内容", "err");
      return;
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(val);
      } else {
        const ta = document.createElement("textarea");
        ta.value = val;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      const preview = label ? `${label} ` : "";
      showToast(`已复制 ${preview}(${val.length > 48 ? val.slice(0, 45) + "..." : val})`, "ok");
    } catch (_) {
      showToast("复制失败，请手动选中复制", "err");
    }
  }

  async function apiFetch(url, options = {}) {
    const headers = Object.assign({ "X-App-Token": APP_TOKEN }, options.headers || {});
    if (options.body && typeof options.body === "object") {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const resp = await fetch(url, Object.assign({}, options, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  // ---------- Modal Confirm ----------

  let modalResolve = null;
  function askConfirm(bodyText, title = "确认执行操作") {
    return new Promise((resolve) => {
      modalResolve = resolve;
      document.getElementById("modal-title").textContent = title;
      document.getElementById("modal-body").textContent = bodyText;
      document.getElementById("confirm-modal").style.display = "flex";
    });
  }

  function closeModal(result) {
    document.getElementById("confirm-modal").style.display = "none";
    if (modalResolve) {
      const fn = modalResolve;
      modalResolve = null;
      fn(result);
    }
  }

  document.getElementById("modal-cancel").addEventListener("click", () => closeModal(false));
  document.getElementById("modal-ok").addEventListener("click", () => closeModal(true));
  document.getElementById("confirm-modal").addEventListener("click", (e) => {
    if (e.target.id === "confirm-modal") closeModal(false);
  });

  // ---------- Sync & Anti-Misclick Lock Helpers ----------

  const SYNC_LOCK_TIP = "正在同步最新状态，暂屏蔽操作按钮以防误点击";

  function isSnapshotHydrating(snap = state.lastSnapshot) {
    if (!snap) return true;
    const sync = snap.sync || null;
    if (!sync || sync.pollers_started === false) return false;
    return !sync.initial_ready;
  }

  function isGatewaySyncing(snap = state.lastSnapshot) {
    if (!snap) return true;
    const sync = snap.sync || null;
    if (!sync || sync.pollers_started === false) return false;
    return !sync.gateway_ready && snap.gateway_enabled !== false;
  }

  function isAccountSyncing(acct, snap = state.lastSnapshot) {
    if (!snap || !acct) return true;
    const sync = snap.sync || null;
    if (!sync || sync.pollers_started === false) return false;
    return Boolean(acct.syncing) || acct.synced === false;
  }

  function isGlobalActionLocked(snap = state.lastSnapshot) {
    return Boolean(
      !snap ||
      state.resumingSync ||
      state.busyAction ||
      Date.now() < state.resumeGuardUntil ||
      isGatewaySyncing(snap)
    );
  }

  function isPoolBatchLocked(snap = state.lastSnapshot) {
    if (isGlobalActionLocked(snap)) return true;
    if (isSnapshotHydrating(snap)) return true;
    const accts = Array.isArray(snap?.accounts) ? snap.accounts : [];
    return accts.some((a) => isAccountSyncing(a, snap));
  }

  function isAccountActionLocked(acct, snap = state.lastSnapshot) {
    if (isGlobalActionLocked(snap)) return true;
    if (isAccountSyncing(acct, snap)) return true;
    if (state.busyAccountId && (state.busyAccountId === "all" || state.busyAccountId === acct?.id)) {
      return true;
    }
    return false;
  }

  function applyTransientLocks(reasonText = "↻ 正在同步最新状态...") {
    // Synchronously lock all state-mutating controls in the live DOM before any async fetch
    // so clicks landing right after Alt-Tab/focus or action start can never misfire.
    const ids = [
      "btn-refresh",
      "btn-batch-prov-start",
      "btn-batch-prov-stop",
      "btn-batch-ka-start",
      "btn-batch-refresh",
      "btn-open-rolling-modal",
      "sw-rolling-enabled",
      "sw-auto-keepalive",
      "sw-auto-reprovision",
      "sw-auto-heal",
      "btn-prov-start",
      "btn-prov-stop",
      "btn-deploy-now",
      "btn-nightly",
      "btn-ka-start",
      "btn-ka-stop",
      "btn-ka-now",
      "btn-stop-instance",
    ];
    for (const id of ids) {
      const el = document.getElementById(id);
      if (el) el.disabled = true;
    }
    document.getElementById("rolling-switches-wrap")?.classList.add("is-locked");
    document
      .querySelectorAll("[data-acct-act], [data-acct-batch], [data-acct-del], [data-roll-chk]")
      .forEach((el) => {
        el.disabled = true;
      });
    document.querySelectorAll(".acct-card").forEach((c) => c.classList.add("is-syncing"));
    const refreshBtn = document.getElementById("btn-refresh");
    if (refreshBtn) refreshBtn.textContent = "↻ 同步中...";
    if (state.resumingSync) {
      const pill = document.getElementById("cluster-pill");
      if (pill) {
        pill.className = "cluster-pill pill-syncing";
        pill.textContent = reasonText;
      }
    }
  }

  function armPostSyncGuard(ms = 260) {
    state.resumeGuardUntil = Math.max(state.resumeGuardUntil, Date.now() + ms);
    if (state.guardTimer) clearTimeout(state.guardTimer);
    state.guardTimer = setTimeout(() => {
      state.guardTimer = null;
      if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
    }, ms + 15);
  }

  // ---------- Navigation ----------

  function switchView(viewName) {
    const prevView = state.activeView;
    state.activeView = viewName;
    document.querySelectorAll(".nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    document.getElementById("topbar-title").textContent = VIEW_TITLES[viewName] || viewName;
    if (viewName === "logs") refreshFullLogs();
    if (viewName === "config" && !state.configLoaded) loadConfigForm();
    if (viewName === "overview" && prevView !== "overview") {
      const staleMs = state.lastSnapshotAt ? Date.now() - state.lastSnapshotAt : 99999;
      if (staleMs >= 1600) {
        syncOnAppResume({ softRefreshIfStale: false, guardMs: 200 });
      }
    }
  }

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  document.querySelectorAll("[data-nav-jump]").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.navJump));
  });

  // ---------- Node Card Rendering (Hardware Specs + Real Uptime + Copyable API) ----------

  function renderNodeCard(n, slotsList = null, detailed = false) {
    const busy = Number(n.slots_busy || 0);
    const total = Number(n.slots_total || 0);
    const pct = total > 0 ? Math.min(100, Math.round((busy / total) * 100)) : 0;
    const high = pct >= 85;
    const pillClass = n.healthy ? "pill-ok" : "pill-err";
    const pillText = n.healthy ? "ONLINE" : "DOWN";
    const models = (n.models || []).join(", ") || "-";
    const lat = Math.round(Number(n.latency_ms || 0));

    const hw = n.hardware || {};
    const rt = n.runtime || {};
    const acc = n.access || {};

    // Real running uptime & live CU balance badge
    const upSec = Number(n.uptime_s || 0);
    const startedStr = formatEpochTime(n.started_at);
    const uptimeTitle = startedStr ? `实际启动于 ${startedStr} (来源: ${n.uptime_source || "gateway"})` : "节点实际运行时长";
    const uptimeBadge = upSec > 0
      ? `<span class="uptime-pill" title="${escHtml(uptimeTitle)}">⏱ 运行 ${formatDuration(upSec)}</span>`
      : "";

    const hasBalance = rt.balance_cu != null && Number.isFinite(Number(rt.balance_cu));
    const balNum = hasBalance ? Number(rt.balance_cu) : null;
    const rateNum = rt.consumption_rate_hourly != null && Number.isFinite(Number(rt.consumption_rate_hourly))
      ? Number(rt.consumption_rate_hourly)
      : null;
    const cuLevel = !hasBalance ? "" : balNum <= 0 ? "cu-zero" : balNum < 20 ? "cu-low" : balNum < 100 ? "cu-warn" : "cu-ok";
    const etaHours = hasBalance && rateNum && rateNum > 0 ? balNum / rateNum : null;
    const balAge = rt.balance_updated_at ? formatAgeShort(rt.balance_updated_at) : "";
    const balUpdatedStr = rt.balance_updated_at ? formatEpochTime(rt.balance_updated_at) : "";
    const cuTooltipParts = [];
    if (hasBalance) cuTooltipParts.push(`账号剩余积分: ${formatCu(balNum)} CU`);
    if (rateNum != null && rateNum > 0) cuTooltipParts.push(`当前消耗速率: ${rateNum.toFixed(2)} CU/h`);
    if (etaHours != null) cuTooltipParts.push(`按当前速率预计可用: ~${etaHours >= 24 ? `${(etaHours / 24).toFixed(1)} 天 (${etaHours.toFixed(0)}h)` : `${etaHours.toFixed(1)} 小时`}`);
    if (balUpdatedStr) cuTooltipParts.push(`最近刷新: ${balUpdatedStr} (${balAge})`);
    const cuBadge = hasBalance
      ? `<span class="cu-pill ${cuLevel}" title="${escHtml(cuTooltipParts.join(" | "))}"><span class="cu-bolt">⚡</span><strong class="cu-num">${formatCu(balNum)}</strong><span class="cu-unit">CU</span></span>`
      : "";
    const topPillsHtml = (cuBadge || uptimeBadge)
      ? `<div class="node-top-pills">${cuBadge}${uptimeBadge}</div>`
      : "";

    const instBadge = hw.instance_type
      ? `<span class="inst-badge">${escHtml(hw.instance_type)}</span>`
      : "";
    const labelTxt = rt.label ? `<span>${escHtml(rt.label)}</span>` : "";

    // Hardware metrics with crisp SVG icons & color-coded usage progress bars
    const gpuName = hw.gpu_name || "待节点上报 GPU";
    const shortGpu = gpuName.replace(/^NVIDIA\s+/i, "").replace(/\s+Server Edition$/i, "").trim();
    const vramTot = Number(hw.vram_total_gib || 0);
    const vramUsed = hw.vram_used_gib != null ? Number(hw.vram_used_gib) : null;
    const vramPct = vramTot > 0 && vramUsed != null ? Math.min(100, Math.max(0, Math.round((vramUsed / vramTot) * 100))) : null;
    const vramStr = vramTot > 0
      ? (vramUsed != null ? `${vramUsed.toFixed(1)} / ${vramTot.toFixed(1)} GiB` : `${vramTot.toFixed(1)} GiB`)
      : "--";
    const gpuCoreTxt = hw.gpu_util_pct != null ? `GPU ${Math.round(Number(hw.gpu_util_pct))}%` : "";

    const cpuModel = shortCpuName(hw.cpu_model);
    const cpuSpec = hw.cpu_cores
      ? (cpuModel ? `${hw.cpu_cores}核 · ${cpuModel}` : `${hw.cpu_cores} 核`)
      : (cpuModel || "--");
    const cpuPct = hw.cpu_util_pct != null && Number.isFinite(Number(hw.cpu_util_pct))
      ? Math.min(100, Math.max(0, Math.round(Number(hw.cpu_util_pct))))
      : null;

    const ramTot = Number(hw.ram_total_gib || 0);
    const ramUsed = hw.ram_used_gib != null ? Number(hw.ram_used_gib) : null;
    const ramPct = ramTot > 0 && ramUsed != null ? Math.min(100, Math.max(0, Math.round((ramUsed / ramTot) * 100))) : null;
    const ramStr = ramTot > 0
      ? (ramUsed != null ? `${ramUsed.toFixed(1)} / ${ramTot.toFixed(1)} GiB` : `${ramTot.toFixed(1)} GiB`)
      : "--";

    const diskTot = Number(hw.disk_total_gib || 0);
    const diskFree = hw.disk_free_gib != null ? Number(hw.disk_free_gib) : null;
    const diskUsed = diskTot > 0 && diskFree != null ? Math.max(0, diskTot - diskFree) : null;
    const diskPct = diskTot > 0 && diskUsed != null ? Math.min(100, Math.max(0, Math.round((diskUsed / diskTot) * 100))) : null;
    const diskStr = diskTot > 0 && diskUsed != null
      ? `${diskUsed.toFixed(1)} / ${diskTot.toFixed(1)} GiB`
      : (diskTot > 0 ? `${diskTot.toFixed(1)} GiB` : "--");

    const barLvl = (p) => (p == null ? "bar-dim" : p >= 88 ? "bar-crit" : p >= 70 ? "bar-warn" : "bar-ok");
    const renderMeter = (iconSvg, title, subText, valText, pctVal, tooltip = "") => `
      <div class="hw-meter" title="${escHtml(tooltip || `${title}: ${subText} (${valText})`)}">
        <div class="hw-meter-head">
          <span class="hw-meter-title">
            <span class="hw-icon">${iconSvg}</span>
            <span>${escHtml(title)}</span>
          </span>
          <span class="hw-meter-pct ${barLvl(pctVal)}">${pctVal != null ? `${pctVal}%` : "--"}</span>
        </div>
        <div class="hw-bar">
          <div class="hw-bar-fill ${barLvl(pctVal)}" style="width:${pctVal != null ? pctVal : 0}%"></div>
        </div>
        <div class="hw-meter-foot">
          <span class="hw-meter-sub" title="${escHtml(subText)}">${escHtml(subText)}</span>
          <span class="hw-meter-val">${escHtml(valText)}</span>
        </div>
      </div>
    `;

    const icoGpu = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="6" width="18" height="12" rx="2"/><circle cx="9" cy="12" r="2.2"/><path d="M15 9.5h3M15 12h3M15 14.5h2"/></svg>`;
    const icoCpu = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/></svg>`;
    const icoRam = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="7" width="18" height="10" rx="1.5"/><path d="M7 11v2M11 11v2M15 11v2M19 11v2M6 17v3M10 17v3M14 17v3M18 17v3"/></svg>`;
    const icoDisk = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.66 3.58 3 8 3s8-1.34 8-3V6"/><path d="M4 12v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6"/></svg>`;

    const hasHw = Boolean(hw.gpu_name || hw.vram_total_gib || hw.cpu_cores || hw.ram_total_gib || hw.disk_total_gib);
    const hwGridHtml = hasHw
      ? `
        <div class="hw-grid">
          ${renderMeter(icoGpu, "显存 (VRAM)", shortGpu + (gpuCoreTxt ? ` · ${gpuCoreTxt}` : ""), vramStr, vramPct, `${gpuName} | 显存 ${vramStr}${gpuCoreTxt ? ` | 核心负载 ${gpuCoreTxt}` : ""}`)}
          ${renderMeter(icoCpu, "CPU 占用", cpuSpec, cpuPct != null ? `负载 ${cpuPct}%` : "下次部署上报%", cpuPct, `CPU: ${cpuSpec}${cpuPct != null ? ` | 当前占用 ${cpuPct}%` : " (重部署新隧道后自动采集实时 CPU%)"}`)}
          ${renderMeter(icoRam, "系统内存", ramTot > 0 ? `总计 ${ramTot.toFixed(0)} GiB` : "--", ramStr, ramPct, `系统内存已用 ${ramStr}`)}
          ${renderMeter(icoDisk, "磁盘占用", diskFree != null ? `剩余 ${diskFree.toFixed(1)} GiB` : (hw.endpoint || "--"), diskStr, diskPct, `磁盘已用 ${diskStr}${diskFree != null ? ` | 剩余可用 ${diskFree.toFixed(1)} GiB` : ""}`)}
        </div>
      `
      : "";

    // Runtime badges
    const tags = [];
    const engName = rt.engine || (n.backend_kind === "basalt" ? "basalt" : "");
    if (engName === "basalt") {
      tags.push(`<span class="rt-tag accent">⚡ Basalt</span>`);
    }
    if (rt.quant) tags.push(`<span class="rt-tag accent">${escHtml(rt.quant)}</span>`);
    if (rt.ctx_size) {
      const ctxK = Math.round(Number(rt.ctx_size) / 1024);
      const cpsK = rt.ctx_per_slot ? Math.round(Number(rt.ctx_per_slot) / 1024) : 0;
      const par = rt.parallel || total || 1;
      tags.push(`<span class="rt-tag">Ctx ${ctxK}K${cpsK ? ` (${par}×${cpsK}K)` : ""}</span>`);
    }
    if (rt.kv_type) tags.push(`<span class="rt-tag">KV ${escHtml(rt.kv_type)}</span>`);
    if (rt.drafter && rt.drafter !== "off") {
      tags.push(`<span class="rt-tag accent">${escHtml(String(rt.drafter).toUpperCase())} 加速</span>`);
    } else if (rt.mtp_enabled) {
      tags.push(`<span class="rt-tag accent">MTP 加速</span>`);
    }
    if (rt.vision_enabled) tags.push(`<span class="rt-tag">Vision 视觉</span>`);
    if (n.backend_kind && n.backend_kind !== "basalt") tags.push(`<span class="rt-tag">${escHtml(n.backend_kind)}</span>`);
    const rtTagsHtml = tags.length ? `<div class="rt-tags">${tags.join("")}</div>` : "";

    // Slot chips (detailed view)
    let slotChipsHtml = "";
    if (detailed && Array.isArray(slotsList) && slotsList.length) {
      slotChipsHtml = `<div class="slot-chips">${slotsList
        .map((s) => {
          const ctxK = s.n_ctx ? `${Math.round(s.n_ctx / 1024)}K` : "";
          return `<span class="slot-chip ${s.busy ? "busy" : ""}">Slot ${escHtml(s.id)} · ${ctxK} · ${
            s.busy ? "推理中" : "空闲"
          }</span>`;
        })
        .join("")}</div>`;
    }

    // Per-node copyable API credentials & owning account strip (masked by default)
    const nodeKey = String(n.id || "node");
    const keyRevealed = !state.privacyMode || state.revealedKeys.has(nodeKey);
    const acctRevealed = !state.privacyMode || state.revealedAccounts.has(nodeKey);
    const rawKey = acc.api_key || "";
    const keyDisplay = keyRevealed ? (rawKey || "未配置") : maskSecret(rawKey);
    const rawAcct = String(rt.account || acc.account || "").trim();
    const acctDisplay = rawAcct ? (acctRevealed ? rawAcct : maskAccount(rawAcct)) : "";
    const rateHtmlPart = rateNum != null && rateNum > 0
      ? `<span class="cu-rate-num">${rateNum.toFixed(2)}</span><span class="cu-rate-unit">CU/h</span>`
      : "";
    const etaHtmlPart = etaHours != null
      ? `<span class="cu-eta">约 ${etaHours >= 48 ? `${(etaHours / 24).toFixed(1)}天` : `${etaHours.toFixed(0)}h`}</span>`
      : "";
    const metaHtmlParts = [rateHtmlPart, etaHtmlPart].filter(Boolean).join(`<span class="cu-sep">·</span>`);
    const agePart = balAge ? `<span class="cu-age">(${escHtml(balAge)})</span>` : "";
    const inlineCuHtml = hasBalance && metaHtmlParts
      ? `<span class="cu-inline ${cuLevel}" title="${escHtml(cuTooltipParts.join(" | "))}">${metaHtmlParts}</span>${agePart}`
      : (hasBalance ? agePart : "");
    const showDirect = Boolean(acc.direct_openai_url && acc.direct_openai_url !== acc.openai_base_url);

    let credsHtml = "";
    if (rawAcct || hasBalance || acc.openai_base_url || acc.direct_openai_url || rawKey) {
      const rows = [];
      if (rawAcct || hasBalance) {
        rows.push(`
          <div class="cred-row">
            <span class="cred-label">所属账号 &amp; 积分</span>
            <span class="cred-val account" title="${acctRevealed ? escHtml(rawAcct) : "已脱敏显示，点击显示查看完整账号"}">${rawAcct ? escHtml(acctDisplay) : "<span style=\"color:#64748b\">未上报账号</span>"}${inlineCuHtml ? " " + inlineCuHtml : ""}</span>
            ${rawAcct ? `
            <div class="cred-actions">
              <button type="button" class="btn btn-ghost btn-xs" data-toggle-node-acct="${escHtml(nodeKey)}">${acctRevealed ? "隐藏" : "显示"}</button>
              <button type="button" class="btn btn-ghost btn-xs" data-copy-val="${escHtml(rawAcct)}" data-copy-lbl="所属账号">复制</button>
            </div>` : ""}
          </div>
        `);
      }
      if (acc.openai_base_url) {
        rows.push(`
          <div class="cred-row">
            <span class="cred-label">OpenAI API</span>
            <span class="cred-val" title="${escHtml(acc.openai_base_url)}">${escHtml(acc.openai_base_url)}</span>
            <div class="cred-actions">
              <button type="button" class="btn btn-ghost btn-xs" data-copy-val="${escHtml(acc.openai_base_url)}" data-copy-lbl="OpenAI URL">复制</button>
            </div>
          </div>
        `);
      }
      if (detailed && acc.anthropic_base_url) {
        rows.push(`
          <div class="cred-row">
            <span class="cred-label">Anthropic API</span>
            <span class="cred-val" title="${escHtml(acc.anthropic_base_url)}">${escHtml(acc.anthropic_base_url)}</span>
            <div class="cred-actions">
              <button type="button" class="btn btn-ghost btn-xs" data-copy-val="${escHtml(acc.anthropic_base_url)}" data-copy-lbl="Anthropic URL">复制</button>
            </div>
          </div>
        `);
      }
      if (showDirect) {
        rows.push(`
          <div class="cred-row">
            <span class="cred-label">节点直连 URL</span>
            <span class="cred-val" title="${escHtml(acc.direct_openai_url)}">${escHtml(acc.direct_openai_url)}</span>
            <div class="cred-actions">
              <button type="button" class="btn btn-ghost btn-xs" data-copy-val="${escHtml(acc.direct_openai_url)}" data-copy-lbl="节点直连 URL">复制</button>
            </div>
          </div>
        `);
      }
      if (rawKey) {
        rows.push(`
          <div class="cred-row">
            <span class="cred-label">API Key</span>
            <span class="cred-val secret">${escHtml(keyDisplay)}</span>
            <div class="cred-actions">
              <button type="button" class="btn btn-ghost btn-xs" data-toggle-node-key="${escHtml(nodeKey)}">${keyRevealed ? "隐藏" : "显示"}</button>
              <button type="button" class="btn btn-ghost btn-xs" data-copy-val="${escHtml(rawKey)}" data-copy-lbl="API Key">复制</button>
            </div>
          </div>
        `);
      }
      if (detailed && acc.model) {
        rows.push(`
          <div class="cred-row">
            <span class="cred-label">模型名称</span>
            <span class="cred-val" style="color:#e2e8f0;">${escHtml(acc.model)}</span>
            <div class="cred-actions">
              <button type="button" class="btn btn-ghost btn-xs" data-copy-val="${escHtml(acc.model)}" data-copy-lbl="模型名称">复制</button>
            </div>
          </div>
        `);
      }
      credsHtml = `<div class="node-creds">${rows.join("")}</div>`;
    }

    return `
      <div class="node-row">
        <div class="node-top">
          <div class="node-title-wrap">
            <div class="node-id">
              <span>${escHtml(n.id)}</span>
              <span class="cluster-pill ${pillClass}">${pillText}</span>
              ${instBadge}
            </div>
            <div class="node-subline">
              ${labelTxt}
              <span>模型: ${escHtml(models)}</span>
              ${startedStr && detailed ? `<span>启动: ${escHtml(startedStr)}</span>` : ""}
            </div>
          </div>
          ${topPillsHtml}
        </div>
        ${hwGridHtml}
        ${rtTagsHtml}
        <div class="slot-bar-wrap">
          <div class="slot-bar">
            <div class="slot-bar-fill ${high ? "high" : ""}" style="width:${pct}%"></div>
          </div>
          <span style="font-family:var(--font-mono);font-size:11.5px;color:#cbd5e1">槽位 ${busy}/${total || "-"}</span>
        </div>
        <div class="node-metrics">
          <span>并发: ${n.inflight || 0}</span>
          ${lat > 0 ? `<span>延迟: ${lat}ms</span>` : ""}
          ${n.source !== "standalone" ? `<span>累计: ${n.total_requests || 0} 请求 / ${n.total_errors || 0} 错</span>` : ""}
          ${n.last_error ? `<span style="color:#fca5a5;">${escHtml(n.last_error)}</span>` : ""}
        </div>
        ${slotChipsHtml}
        ${credsHtml}
      </div>
    `;
  }

  function renderSnapshot(snap) {
    state.lastSnapshot = snap;
    const gw = snap.gateway || {};
    const cb = snap.colab || {};
    const ka = snap.keepalive || {};
    const pv = snap.provision || {};
    const wf = snap.workflow || {};
    const isStandalone = snap.gateway_enabled === false || snap.mode === "standalone";

    // Topbar & Sidebar sync
    document.getElementById("topbar-clock").textContent = (snap.timestamp || "").slice(11) || "--:--:--";
    document.getElementById("sidebar-sync-time").textContent = `最后更新 ${snap.timestamp || "--"}`;
    document.getElementById("brand-mode-sub").textContent = isStandalone
      ? "单机直连模式 · 免 VPS"
      : "Colab GPU · 多节点网关";

    const updBtn = document.getElementById("btn-check-update");
    const lastChk = snap.update_status?.last_check;
    if (lastChk?.has_update) {
      updBtn.classList.add("has-update");
      updBtn.textContent = `v${snap.app_version} → 发现 v${lastChk.latest_version}`;
    } else {
      updBtn.classList.remove("has-update");
      updBtn.textContent = `v${snap.app_version || "1.0.0"} · 检查更新`;
    }

    const healthy = Number(gw.healthy_nodes || 0);
    const totalN = Number(gw.total_discovered_nodes || 0);
    document.getElementById("nav-nodes-badge").textContent = isStandalone
      ? (healthy ? "直连" : "待命")
      : `${healthy}/${totalN}`;

    const pill = document.getElementById("cluster-pill");
    const gwSyncing = isGatewaySyncing(snap);
    const poolSyncing = isPoolBatchLocked(snap);
    const refreshBtn = document.getElementById("btn-refresh");
    if (refreshBtn) {
      refreshBtn.disabled = poolSyncing;
      refreshBtn.textContent = poolSyncing ? "↻ 同步中..." : "↻ 刷新远端";
    }
    pill.title = gw.degraded_warning ? `网关状态提示: ${gw.degraded_warning}` : "";
    if (state.resumingSync || gwSyncing) {
      pill.className = "cluster-pill pill-syncing";
      pill.textContent = state.resumingSync ? "↻ 正在同步最新状态..." : "↻ 正在连接并核验节点状态...";
    } else if (isStandalone) {
      if (healthy >= 1) {
        pill.className = "cluster-pill pill-ok";
        pill.textContent = healthy > 1
          ? `● 单机直连模式运行中 (${healthy} 台 · 免 VPS)`
          : "● 单机直连模式运行中（免 VPS）";
      } else {
        pill.className = "cluster-pill pill-idle";
        pill.textContent = "● 单机直连模式（待部署实例）";
      }
    } else if (!gw.ok) {
      pill.className = "cluster-pill pill-err";
      pill.textContent = "● 网关连接异常";
      pill.title = gw.error || "连续 3 次探活失败";
    } else if (healthy >= 2) {
      pill.className = "cluster-pill pill-ok";
      pill.textContent = `● 多节点集群在线 (${healthy} 台 · 空闲 ${gw.free_slots}/${gw.total_slots} 槽)`;
    } else if (healthy === 1) {
      pill.className = "cluster-pill pill-warn";
      pill.textContent = `● 单节点兜底在线 (1 台 · 空闲 ${gw.free_slots}/${gw.total_slots} 槽)`;
    } else {
      pill.className = "cluster-pill pill-err";
      pill.textContent = "● 网关无活跃模型节点";
    }

    // KPI 1: Gateway / Standalone
    const rs = gw.routing_stats || {};
    const kpiGw = document.getElementById("kpi-gw-nodes");
    document.getElementById("kpi-gw-label").textContent = isStandalone ? "单机推理节点" : "网关集群节点";
    if (isStandalone) {
      kpiGw.textContent = healthy >= 1 ? (healthy > 1 ? `直连在线 (${healthy}台)` : "直连在线") : "未部署";
      kpiGw.className = `kpi-value ${healthy >= 1 ? "text-emerald" : "text-amber"}`;
      document.getElementById("kpi-gw-sub").textContent = gw.openai_base_url || "抢占并部署后自动生成公网 API";
    } else {
      kpiGw.textContent = `${healthy} / ${totalN} 台`;
      kpiGw.className = `kpi-value ${healthy >= 2 ? "text-emerald" : healthy === 1 ? "text-amber" : "text-rose"}`;
      document.getElementById("kpi-gw-sub").textContent =
        `空闲槽位 ${gw.free_slots ?? 0}/${gw.total_slots ?? 0} · 路由 ${rs.total_routed ?? 0} · 切换 ${rs.total_failovers ?? 0}`;
    }

    // Resolve multi-account pool & focused account
    const accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
    const acctSum = snap.accounts_summary || {};
    if (accounts.length) {
      if (!state.focusedAccountId || !accounts.some((a) => a.id === state.focusedAccountId)) {
        state.focusedAccountId = acctSum.default_focus_id || accounts[0].id;
      }
    } else {
      state.focusedAccountId = "";
    }
    const focused = accounts.find((a) => a.id === state.focusedAccountId) || null;

    // KPI 2: Multi-Account Pool Summary
    const kpiCb = document.getElementById("kpi-colab-state");
    const kpiCbSub = document.getElementById("kpi-colab-sub");
    const acctEl = document.getElementById("kpi-colab-acct");
    if (accounts.length > 0) {
      const onlineSess = Number(acctSum.active_sessions || 0);
      kpiCb.textContent = `已绑 ${accounts.length} 个账号`;
      kpiCb.className = `kpi-value ${onlineSess > 0 ? "text-emerald" : "text-sky"}`;
      const cuHtml = acctSum.total_balance_cu != null
        ? `合计 <span class="cu-sum-num">${escHtml(formatCu(acctSum.total_balance_cu))}</span><span class="cu-sum-unit">CU</span>`
        : "积分查询中";
      kpiCbSub.innerHTML = `${escHtml(`${onlineSess} 台实例在线 · `)}${cuHtml}`;
      if (acctEl) {
        const fullList = accounts.map((a) => {
          const em = state.privacyMode ? maskAccount(a.email) : a.email;
          const b = a.account?.balance_cu != null ? ` (${formatCu(a.account.balance_cu)} CU)` : "";
          return `${em}${b}`;
        });
        const shortList = accounts.slice(0, 3).map((a) => {
          const em = state.privacyMode ? maskAccount(a.email) : a.email;
          return em.split("@")[0];
        });
        if (accounts.length > 3) shortList.push(`+${accounts.length - 3}`);
        acctEl.textContent = shortList.join(" · ");
        acctEl.title = fullList.join(" | ");
      }
    } else {
      kpiCb.textContent = "未绑定账号";
      kpiCb.className = "kpi-value text-amber";
      kpiCbSub.textContent = "点击右上角「+ 绑定账号」开始使用";
      if (acctEl) acctEl.textContent = "";
    }
    refreshAuthModalAccountBox();

    // KPI 3: Parallel Provisioning & Deployment (Aggregated across all accounts)
    const kpiPv = document.getElementById("kpi-pv-state");
    const kpiPvSub = document.getElementById("kpi-pv-sub");
    const phaseMap = {
      provisioning: ["抢占轮询中", "text-sky"],
      deploying: ["自动部署中", "text-sky"],
      done: ["流水线就绪", "text-emerald"],
      stopped: ["已停止", ""],
      failed: ["抢占异常", "text-rose"],
      deploy_failed: ["部署失败", "text-rose"],
      running: ["正常运行", "text-emerald"],
      idle: ["空闲待命", ""],
    };
    const runningProvs = accounts.filter((a) => Boolean(a.provision?.provisioning));
    const deployingAccts = accounts.filter((a) => Boolean(a.deploy?.deploying || a.provision?.phase === "deploying"));
    if (deployingAccts.length > 0 && runningProvs.length > 0) {
      kpiPv.textContent = `${deployingAccts.length} 部署 · ${runningProvs.length} 抢占`;
      kpiPv.className = "kpi-value text-sky";
      const d0 = deployingAccts[0];
      const dp = d0.deploy?.progress;
      const dEm = state.privacyMode ? maskAccount(d0.email) : d0.email;
      kpiPvSub.textContent = dp
        ? `${dEm} [${dp.step_tag}] ${dp.title} (${dp.percent}%)`
        : `${dEm} 正在部署模型...`;
    } else if (deployingAccts.length > 0) {
      kpiPv.textContent = `${deployingAccts.length} 路部署中`;
      kpiPv.className = "kpi-value text-sky";
      kpiPvSub.textContent = deployingAccts
        .map((a) => {
          const em = state.privacyMode ? maskAccount(a.email) : a.email;
          const dp = a.deploy?.progress;
          return dp ? `${em} ${dp.title} (${dp.percent}%)` : em;
        })
        .join(" · ");
    } else if (runningProvs.length > 0) {
      kpiPv.textContent = `${runningProvs.length} 路抢占中`;
      kpiPv.className = "kpi-value text-sky";
      kpiPvSub.textContent = runningProvs
        .map((a) => {
          const em = state.privacyMode ? maskAccount(a.email) : a.email;
          const att = a.provision?.attempt ? `#${a.provision.attempt}` : "";
          const cg = a.provision?.current_gpu ? ` ${a.provision.current_gpu}` : "";
          return `${em} ${att}${cg}`.trim();
        })
        .join(" · ");
    } else if ((acctSum.active_sessions || 0) > 0) {
      kpiPv.textContent = `${acctSum.active_sessions} 台运行中`;
      kpiPv.className = "kpi-value text-emerald";
      kpiPvSub.textContent = isStandalone
        ? `单机直连就绪 ${healthy} 台`
        : `网关健康入池 ${acctSum.gateway_online || 0} 台`;
    } else {
      kpiPv.textContent = "全员待命";
      kpiPv.className = "kpi-value";
      kpiPvSub.textContent = accounts.length ? "点「▶ 抢占空闲」或单账号「▶ 抢占」启动" : "请先绑定至少一个账号";
    }

    // KPI 4: Multi-Account Keepalive & Watchdog
    const kpiKa = document.getElementById("kpi-ka-state");
    const kpiKaSub = document.getElementById("kpi-ka-sub");
    const kaRunningCnt = Number(acctSum.keepalive_running || 0);
    const wdInstalled = Boolean(ka.watchdog?.installed);
    if (accounts.length > 0) {
      if (kaRunningCnt > 0) {
        kpiKa.textContent = `${kaRunningCnt} / ${accounts.length} 路保活中`;
        kpiKa.className = "kpi-value text-emerald";
      } else {
        kpiKa.textContent = `0 / ${accounts.length} 路保活`;
        kpiKa.className = "kpi-value text-amber";
      }
      kpiKaSub.textContent = wdInstalled
        ? "全局多账号守护已启用 (每 2 分钟巡检)"
        : "部署完成后自动启动保活并启用守护";
    } else {
      kpiKa.textContent = "未启用";
      kpiKa.className = "kpi-value";
      kpiKaSub.textContent = wdInstalled ? "守护任务已注册" : "绑定账号后自动托管";
    }

    // Focused Account 4-Stage Workflow Stepper & Action Bar
    const wfTabsEl = document.getElementById("wf-account-tabs");
    if (wfTabsEl) {
      wfTabsEl.innerHTML = accounts
        .map((a) => {
          const isFocus = focused && a.id === focused.id;
          const em = state.privacyMode ? maskAccount(a.email) : a.email;
          const dotCls = (a.sessions || []).length
            ? "dot-emerald"
            : a.provision?.running
            ? "dot-sky"
            : "dot-dim";
          return `<button type="button" class="wf-acct-tab ${isFocus ? "active" : ""}" data-focus-acct="${escHtml(a.id)}"><span class="dot ${dotCls}"></span>${escHtml(em)}</button>`;
        })
        .join("");
    }

    const activeWf = focused?.workflow || wf;
    const activePhase = activeWf.phase || "idle";
    const [pLabel] = phaseMap[activePhase] || [activePhase || "待命", ""];
    document.getElementById("workflow-phase-tag").textContent = focused
      ? `${state.privacyMode ? maskAccount(focused.email) : focused.email} · ${pLabel}`
      : "未绑定账号";
    document.getElementById("btn-deploy-now").textContent = isStandalone ? "一键单机部署" : "一键部署并入池";

    const stepperEl = document.getElementById("workflow-stepper");
    if (focused) {
      stepperEl.innerHTML = (activeWf.stages || [])
        .map((st) => {
          const hasPct = st.state === "running" && st.percent != null && Number.isFinite(Number(st.percent));
          const pctNum = hasPct ? Math.min(100, Math.max(0, Math.round(Number(st.percent)))) : 0;
          const elapTxt = hasPct && st.elapsed_s ? ` · 已耗时 ${formatDuration(st.elapsed_s)}` : "";
          const badgeTxt = hasPct ? `${pctNum}%` : (STAGE_LABELS[st.state] || st.state);
          const barHtml = hasPct
            ? `<div class="step-progress"><div class="dp-bar"><div class="dp-bar-fill" style="width:${pctNum}%"></div></div><span class="step-progress-meta">${pctNum}%${escHtml(elapTxt)}</span></div>`
            : "";
          return `
          <div class="step-box state-${escHtml(st.state)}">
            <div class="step-top">
              <span class="step-title">${escHtml(st.title)}</span>
              <span class="step-badge state-${escHtml(st.state)}">${escHtml(badgeTxt)}</span>
            </div>
            <div class="step-detail" title="${escHtml(st.detail)}">${escHtml(st.detail)}</div>
            ${barHtml}
          </div>
        `;
        })
        .join("");
    } else {
      stepperEl.innerHTML = `<div class="empty-hint" style="grid-column:1/-1;">尚未绑定 Google Colab 账号，点击上方「+ 绑定账号 / 导入令牌」即可启用多账号自动化流水线。</div>`;
    }

    const wfActBar = document.getElementById("wf-actions-bar");
    if (wfActBar) {
      wfActBar.style.display = focused ? "flex" : "none";
    }
    const fHasSess = Boolean((focused?.sessions || []).length > 0);
    const fIsDep = Boolean(focused?.deploy?.deploying || activePhase === "deploying");
    const fIsProv = Boolean(focused?.provision?.provisioning);
    const fIsAuthErr = Boolean(focused && isAccountAuthErr(focused));
    const fIsDeployed = Boolean(focused?.deploy?.deployed || focused?.gateway_healthy);
    const fNeedsDeploy = fHasSess && !fIsDep && (!fIsDeployed || (!isStandalone && !focused?.gateway_healthy));
    const fKaRun = Boolean(focused?.keepalive?.running);
    const fDpPct = focused?.deploy?.progress?.percent;
    const fLocked = !focused || isAccountActionLocked(focused, snap);
    const fSyncing = Boolean(focused && isAccountSyncing(focused, snap));

    const btnProvStart = document.getElementById("btn-prov-start");
    const btnProvStop = document.getElementById("btn-prov-stop");
    if (fIsProv) {
      btnProvStart.style.display = "none";
      btnProvStop.style.display = "inline-flex";
      btnProvStop.disabled = fLocked;
      btnProvStop.title = fLocked ? SYNC_LOCK_TIP : "停止当前账号的抢占轮询";
    } else {
      btnProvStart.style.display = "inline-flex";
      btnProvStop.style.display = "none";
      btnProvStop.disabled = true;
      if (fSyncing) {
        btnProvStart.disabled = true;
        btnProvStart.className = "btn btn-secondary btn-xs";
        btnProvStart.textContent = "↻ 同步中...";
        btnProvStart.title = SYNC_LOCK_TIP;
      } else if (fIsDep) {
        btnProvStart.disabled = true;
        btnProvStart.className = "btn btn-deploying btn-xs";
        btnProvStart.textContent = fDpPct != null ? `⏳ 部署中 (${fDpPct}%)` : "⏳ 部署中...";
        btnProvStart.title = focused?.deploy?.progress?.title || "实例已分配，正在部署模型";
      } else if (fHasSess) {
        btnProvStart.disabled = true;
        btnProvStart.className = "btn btn-online-done btn-xs";
        btnProvStart.textContent = "✓ 已有实例";
        btnProvStart.title = "当前账号已持有在线 GPU 实例，无需重复抢占；如需换机请使用「停旧抢新」";
      } else if (fIsAuthErr) {
        btnProvStart.disabled = true;
        btnProvStart.className = "btn btn-danger-outline btn-xs";
        btnProvStart.textContent = "🔒 鉴权失效 (401)";
        btnProvStart.title = "该账号 Colab 鉴权已失效 (HTTP 401)，请在左侧账号卡片点击「🔑 重授权」重新绑定";
      } else {
        btnProvStart.disabled = fLocked;
        btnProvStart.className = "btn btn-primary btn-xs";
        btnProvStart.textContent = "▶ 启动抢占";
        btnProvStart.title = fLocked ? SYNC_LOCK_TIP : "为当前聚焦账号启动抢占 → 自动部署 → 自动保活全流水线";
      }
    }

    const btnDeployNow = document.getElementById("btn-deploy-now");
    if (btnDeployNow) {
      if (fIsDep) {
        btnDeployNow.disabled = true;
        btnDeployNow.className = "btn btn-deploying btn-xs";
        btnDeployNow.textContent = fDpPct != null ? `⏳ 部署中 (${fDpPct}%)` : "⏳ 部署中...";
        btnDeployNow.dataset.confirm = "";
        btnDeployNow.title = focused?.deploy?.progress?.detail || "模型部署进行中";
      } else if (!fHasSess) {
        btnDeployNow.disabled = true;
        btnDeployNow.className = "btn btn-secondary btn-xs";
        btnDeployNow.textContent = isStandalone ? "单机部署" : "部署入池";
        btnDeployNow.dataset.confirm = "";
        btnDeployNow.title = fLocked ? SYNC_LOCK_TIP : "当前账号暂无在线 GPU 实例，请先启动抢占";
      } else if (fNeedsDeploy) {
        btnDeployNow.disabled = fLocked;
        btnDeployNow.className = "btn btn-primary btn-xs";
        btnDeployNow.textContent = isStandalone ? "🚀 单机部署" : "🚀 部署入池";
        btnDeployNow.dataset.confirm = "";
        btnDeployNow.title = fLocked ? SYNC_LOCK_TIP : "在当前在线实例上部署模型并接入公网入口";
      } else {
        btnDeployNow.disabled = fLocked;
        btnDeployNow.className = "btn btn-secondary btn-xs";
        btnDeployNow.textContent = "↻ 重部署";
        btnDeployNow.dataset.confirm = "当前聚焦账号的模型服务已在运行，确认重新部署模型与隧道？（将短暂停顿约 15-30 秒）";
        btnDeployNow.title = fLocked ? SYNC_LOCK_TIP : "重新拉起模型服务与反向隧道（会短暂重启模型）";
      }
    }

    const btnNightly = document.getElementById("btn-nightly");
    if (btnNightly) {
      btnNightly.disabled = Boolean(fLocked || !fHasSess || fIsDep);
      btnNightly.title = fLocked ? SYNC_LOCK_TIP : (!fHasSess ? "当前无在线实例，直接点「启动抢占」即可" : (fIsDep ? "部署进行中，暂不可释放重抢" : "立即释放当前 GPU 实例并马上重启抢占"));
    }
    const btnKaStart = document.getElementById("btn-ka-start");
    if (btnKaStart) {
      btnKaStart.disabled = Boolean(fLocked || !fHasSess || fIsDep || fKaRun);
      btnKaStart.textContent = fKaRun ? "✓ 保活中" : "启动保活";
      btnKaStart.title = fLocked ? SYNC_LOCK_TIP : (fKaRun ? "该账号保活守护已在运行中" : (!fHasSess ? "暂无在线实例，部署后会自动启动保活" : (fIsDep ? "部署完成后将自动启动保活" : "启动该账号的持久化保活与守护")));
    }
    const btnKaStop = document.getElementById("btn-ka-stop");
    if (btnKaStop) {
      btnKaStop.disabled = Boolean(fLocked || !fKaRun);
      btnKaStop.title = fLocked ? SYNC_LOCK_TIP : (fKaRun ? "手动停止保活并暂停该账号自动守护" : "当前账号未运行保活");
    }
    const btnKaNow = document.getElementById("btn-ka-now");
    if (btnKaNow) {
      btnKaNow.disabled = Boolean(fLocked || !fHasSess || fIsDep);
      btnKaNow.title = fLocked ? SYNC_LOCK_TIP : (!fHasSess ? "暂无在线实例" : (fIsDep ? "部署进行中，请稍候" : "立即触发一次心跳与模型 Hello 探活"));
    }
    const btnStopInst = document.getElementById("btn-stop-instance");
    if (btnStopInst) {
      btnStopInst.disabled = Boolean(fLocked || !fHasSess || fIsDep);
      btnStopInst.title = fLocked ? SYNC_LOCK_TIP : (!fHasSess ? "当前无在线 GPU 实例" : (fIsDep ? "部署进行中，请稍候" : "立即销毁并释放该账号的 Colab GPU 实例"));
    }

    // Overview Nodes (Quick Drawer Tab)
    const nodesTabCnt = document.getElementById("ov-nodes-tab-cnt");
    if (nodesTabCnt) {
      nodesTabCnt.textContent = String((gw.nodes || []).length);
    }

    // Overview Nodes
    document.getElementById("ov-gw-url").textContent = isStandalone
      ? (gw.openai_base_url ? `单机直连入口: ${gw.openai_base_url}` : "单机直连模式（部署后自动显示公网 API 与 Key）")
      : (gw.url ? `多节点统一入口: ${gw.url}` : "入口未配置");
    const nodes = gw.nodes || [];
    const ovNodesEl = document.getElementById("ov-node-list");
    ovNodesEl.innerHTML = nodes.length
      ? nodes.map((n) => renderNodeCard(n, gw.slots_by_node?.[n.id], false)).join("")
      : `<div class="empty-hint">${escHtml(gw.error || (isStandalone ? "当前暂无在线实例，可在上方多账号池启动抢占" : "当前暂无在线节点"))}</div>`;

    // Overview Live Log (follows focused account!)
    const ovLogBadge = document.getElementById("ov-log-acct-badge");
    if (ovLogBadge) {
      ovLogBadge.textContent = focused
        ? `${state.privacyMode ? maskAccount(focused.email) : focused.email} · ${activeWf.recommended_log || "auto"}`
        : "未选择账号";
    }
    if (state.ovLogMode === "auto") {
      const box = document.getElementById("ov-log-box");
      const lines = focused ? (activeWf.activity_lines || []) : (wf.activity_lines || []);
      box.innerHTML = colorizeLogLines(lines);
      box.scrollTop = box.scrollHeight;
    }

    // View 2: Gateway / Standalone Access Detail
    document.getElementById("gw-access-title").textContent = isStandalone
      ? "单机直连 API 接入凭证（免 VPS 模式）"
      : "多节点负载均衡统一接入凭证";
    document.getElementById("ep-openai").textContent = gw.openai_base_url || "--";
    document.getElementById("ep-anthropic").textContent = gw.anthropic_base_url || "--";
    document.getElementById("ep-model").textContent = gw.model || "--";
    const showTopKey = !state.privacyMode || state.topKeyRevealed;
    document.getElementById("ep-apikey").textContent = showTopKey
      ? (gw.api_key || "未配置")
      : maskSecret(gw.api_key);
    document.getElementById("btn-ep-key-toggle").textContent = showTopKey ? "隐藏" : "显示";

    document.getElementById("gw-uptime-tag").textContent = isStandalone
      ? "单机直连模式"
      : `网关已运行 ${formatDuration(gw.uptime_s)}`;
    const totalR = Number(rs.total_routed || 0);
    const hits = Number(rs.affinity_hits || 0);
    const hitRate = totalR > 0 ? ((hits / totalR) * 100).toFixed(1) : "0.0";
    document.getElementById("gw-routing-stats").textContent = isStandalone
      ? "直连 Cloudflare Quick Tunnel（无需 VPS；可在设置中随时开启多节点负载均衡）"
      : `总路由 ${totalR} · 故障切换 ${rs.total_failovers || 0} · KV亲和命中 ${hitRate}%`;

    const gwDetailEl = document.getElementById("gw-nodes-detail");
    gwDetailEl.innerHTML = nodes.length
      ? nodes.map((n) => renderNodeCard(n, gw.slots_by_node?.[n.id], true)).join("")
      : `<div class="empty-hint">${escHtml(gw.error || "当前暂无已发现节点")}</div>`;

    renderAccountsPool(snap);
  }

  function isAccountAuthErr(a) {
    if (!a) return false;
    const acct = a.account || {};
    const pvInfo = a.provision || {};
    const anom = a.rolling?.anomaly || null;
    if (acct.auth_status === "unauthorized" || acct.http_status === 401 || acct.http_status === 403) return true;
    if (pvInfo.state === "blocked_auth" || pvInfo.phase === "blocked_auth") return true;
    if (anom && anom.code === "auth_unauthorized") return true;
    if (acct.auth_status === "ok" || acct.auth_status === "network_error" || acct.http_status === 200) return false;
    const errTxt = `${acct.error || ""} ${pvInfo.last_error || ""}`.toLowerCase();
    return /http\s*401|401\s+unauthorized|invalid_grant|unauthorized_client/.test(errTxt);
  }

  function renderAccountsPool(snap) {
    const accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
    const summary = snap.accounts_summary || {};
    const isStandalone = snap.gateway_enabled === false || snap.mode === "standalone";
    const poolLocked = isPoolBatchLocked(snap);
    const syncingCount = accounts.filter((a) => isAccountSyncing(a, snap)).length;
    const sumEl = document.getElementById("accounts-pool-summary");
    if (sumEl) {
      if (!accounts.length) {
        sumEl.textContent = "尚未绑定账号";
      } else {
        const bits = [escHtml(`${accounts.length} 账号`)];
        if (syncingCount > 0 || state.resumingSync) {
          const sTxt = syncingCount > 0 ? `↻ 同步中 (${syncingCount}/${accounts.length})` : "↻ 同步中...";
          bits.push(`<span class="sync-sum-badge" title="${escHtml(SYNC_LOCK_TIP)}">${escHtml(sTxt)}</span>`);
        }
        if (summary.deploying > 0) bits.push(escHtml(`${summary.deploying} 部署中`));
        if (summary.provisioning > 0) bits.push(escHtml(`${summary.provisioning} 抢占中`));
        bits.push(escHtml(`${summary.active_sessions || 0} 在线`));
        if (summary.total_balance_cu != null) {
          bits.push(`<span class="cu-sum-wrap"><span class="cu-sum-num">${escHtml(formatCu(summary.total_balance_cu))}</span><span class="cu-sum-unit">CU</span></span>`);
        }
        const anomalies = Array.isArray(snap.anomalies) ? snap.anomalies : (Array.isArray(snap.rolling?.anomalies) ? snap.rolling.anomalies : []);
        if (anomalies.length > 0 && syncingCount === 0 && !state.resumingSync) {
          const anomTip = anomalies.map((x) => `${x.email ? `[${x.email}] ` : ""}${x.title}: ${x.message}`).join("\n");
          bits.push(`<span class="anom-sum-badge" title="${escHtml(anomTip)}">⚠ ${anomalies.length} 异常</span>`);
        }
        sumEl.innerHTML = bits.join(`<span class="cu-sum-sep">·</span>`);
      }
    }

    // Update top batch toolbar buttons cleanly based on actual account pool states
    const idleCount = accounts.filter(
      (a) =>
        a.enabled !== false &&
        !isAccountAuthErr(a) &&
        !(a.sessions || []).length &&
        !a.provision?.provisioning &&
        !(a.deploy?.deploying || a.provision?.phase === "deploying")
    ).length;
    const provCount = accounts.filter((a) => Boolean(a.provision?.provisioning)).length;
    const onlineCount = accounts.filter((a) => (a.sessions || []).length > 0).length;
    const needKaCount = accounts.filter(
      (a) => (a.sessions || []).length > 0 && !a.keepalive?.running && !(a.deploy?.deploying || a.provision?.phase === "deploying")
    ).length;

    const bProvStart = document.getElementById("btn-batch-prov-start");
    if (bProvStart) {
      bProvStart.disabled = poolLocked || idleCount === 0;
      bProvStart.textContent = poolLocked
        ? "↻ 同步中..."
        : (idleCount > 0 ? `▶ 抢占空闲 (${idleCount})` : (accounts.length ? "✓ 无空闲可抢" : "▶ 全部抢占"));
      bProvStart.title = poolLocked
        ? SYNC_LOCK_TIP
        : (idleCount > 0
            ? `仅对 ${idleCount} 个空闲无实例账号启动抢占（自动跳过已在线/部署中账号）`
            : "所有已绑定账号均已在线或在抢占/部署中");
    }
    const bProvStop = document.getElementById("btn-batch-prov-stop");
    if (bProvStop) {
      bProvStop.disabled = poolLocked || provCount === 0;
      bProvStop.textContent = provCount > 0 ? `■ 停抢 (${provCount})` : "■ 全部停抢";
      bProvStop.title = poolLocked ? SYNC_LOCK_TIP : (provCount > 0 ? `停止正在抢占轮询的 ${provCount} 路任务` : "当前没有进行中的抢占任务");
    }
    const bKaStart = document.getElementById("btn-batch-ka-start");
    if (bKaStart) {
      bKaStart.disabled = poolLocked || needKaCount === 0;
      bKaStart.textContent = needKaCount > 0
        ? `▶ 保活在线 (${needKaCount})`
        : (onlineCount > 0 ? "✓ 在线均已保活" : "全部保活");
      bKaStart.title = poolLocked
        ? SYNC_LOCK_TIP
        : (needKaCount > 0
            ? `为 ${needKaCount} 台未开启保活的在线实例启动持久保活`
            : (onlineCount > 0 ? "所有在线实例均已处于保活守护状态" : "当前暂无在线实例"));
    }
    const bRefresh = document.getElementById("btn-batch-refresh");
    if (bRefresh) {
      bRefresh.disabled = poolLocked || accounts.length === 0;
      bRefresh.textContent = poolLocked ? "↻ 同步中" : "↻ 刷新";
    }

    // Keep Log Center account dropdown synced (bound accounts first!)
    const sel = document.getElementById("log-account-select");
    if (sel) {
      if (!state.fullLogAccountId && state.focusedAccountId) {
        state.fullLogAccountId = state.focusedAccountId;
      }
      const curVal = state.fullLogAccountId || "";
      const desired = [
        ...accounts.map((a) => {
          const em = state.privacyMode ? maskAccount(a.email) : a.email;
          const lbl = a.label ? `${a.label} (${em})` : em;
          return `<option value="${escHtml(a.id)}">${escHtml(lbl)}</option>`;
        }),
        `<option value="">旧版全局日志 (兼容)</option>`,
      ].join("");
      if (sel.innerHTML !== desired) {
        sel.innerHTML = desired;
        sel.value = accounts.some((a) => a.id === curVal) ? curVal : (accounts[0]?.id || "");
        state.fullLogAccountId = sel.value;
      }
    }

    const listEl = document.getElementById("ov-accounts-list");
    if (!listEl) return;
    if (!accounts.length) {
      listEl.innerHTML = `
        <div class="empty-hint" style="padding:18px 12px;">
          账号池暂为空。点击右上角「<strong>+ 绑定账号 / 导入令牌</strong>」即可绑定一个或多个 Google Colab 账号，实现多路并行抢占与自动入池。
        </div>
      `;
      return;
    }

    listEl.innerHTML = accounts
      .map((a) => {
        const aid = String(a.id || "");
        const acct = a.account || {};
        const pvInfo = a.provision || {};
        const depInfo = a.deploy || {};
        const kaInfo = a.keepalive || {};
        const sess = Array.isArray(a.sessions) ? a.sessions : [];
        const hasSess = sess.length > 0;
        const isDeploying = Boolean(depInfo.deploying || pvInfo.phase === "deploying");
        const isProvisioning = Boolean(pvInfo.provisioning);
        const isDeployed = Boolean(depInfo.deployed || a.gateway_healthy);
        const dp = depInfo.progress || null;
        const revKey = `pool:${aid}`;
        const revealed = !state.privacyMode || state.revealedAccounts.has(revKey);
        const shownEmail = revealed ? (a.email || aid) : maskAccount(a.email || aid);

        const acctSyncing = isAccountSyncing(a, snap);
        const acctLocked = isAccountActionLocked(a, snap);
        const lockAttr = acctLocked ? "disabled" : "";
        const anom = acctSyncing ? null : (a.rolling?.anomaly || null);
        const isAuthErr = !acctSyncing && isAccountAuthErr(a);
        const missingScopes = Array.isArray(acct.missing_scopes) ? acct.missing_scopes : [];
        const consecTimeouts = Number(pvInfo.consecutive_timeouts || 0);
        const isTimeoutLoop = !acctSyncing && !isAuthErr && isProvisioning && (consecTimeouts >= 3 || anom?.code === "provision_timeout_loop");

        const hasBal = acct.balance_cu != null && Number.isFinite(Number(acct.balance_cu));
        const balNum = hasBal ? Number(acct.balance_cu) : null;
        const rateNum = acct.consumption_rate_hourly != null ? Number(acct.consumption_rate_hourly) : null;
        const cuLvl = !hasBal ? "" : balNum <= 0 ? "cu-zero" : balNum < 20 ? "cu-low" : balNum < 100 ? "cu-warn" : "cu-ok";
        const rateTxt = rateNum && rateNum > 0 ? ` · ${rateNum.toFixed(2)} CU/h` : "";
        const rateHtml = rateNum && rateNum > 0
          ? `<span class="cu-rate"><span class="cu-sep">·</span><span class="cu-rate-num">${rateNum.toFixed(1)}</span><span class="cu-rate-unit">/h</span></span>`
          : "";
        let cuPill = "";
        const isNetErr = !acctSyncing && !isAuthErr && acct.auth_status === "network_error";
        if (isAuthErr) {
          const errHint = acct.error || pvInfo.last_error || "Colab 接口返回 HTTP 401 未授权";
          const staleCu = hasBal
            ? `<span class="cu-pill cu-stale" title="上次缓存积分（当前 401 未授权，余额已停止更新）"><span class="cu-bolt">⚡</span><strong class="cu-num">${formatCu(balNum)}</strong><span class="cu-unit">CU</span></span>`
            : "";
          cuPill = `${staleCu}<span class="rt-tag rt-tag-err" title="${escHtml(errHint)}">⚠ 401 未授权</span>`;
        } else if (hasBal) {
          const netWarn = isNetErr
            ? `<span class="rt-tag rt-tag-warn" title="代理/网络暂时波动，令牌仍有效，恢复后自动刷新: ${escHtml(acct.error || "")}">⚠ 网络波动</span>`
            : "";
          const scopeWarn = missingScopes.length > 0
            ? `<span class="rt-tag rt-tag-warn" title="当前 OAuth 令牌缺少 ${escHtml(missingScopes.join(", "))} 权限，可能随时触发 401；建议点击「重授权」并勾选全部权限复选框">⚠ 缺权限</span>`
            : "";
          cuPill = `<span class="cu-pill ${cuLvl}" title="实时剩余积分: ${formatCu(balNum)} CU${escHtml(rateTxt)}"><span class="cu-bolt">⚡</span><strong class="cu-num">${formatCu(balNum)}</strong><span class="cu-unit">CU</span>${rateHtml}</span>${netWarn}${scopeWarn}`;
        } else {
          cuPill = isNetErr
            ? `<span class="rt-tag rt-tag-warn" title="代理/网络暂时中断，令牌正常: ${escHtml(acct.error || "")}">⚠ 网络波动</span>`
            : (acct.error
                ? `<span class="rt-tag rt-tag-err" title="${escHtml(acct.error)}">⚠ 积分查询失败</span>`
                : `<span class="rt-tag">积分查询中</span>`);
        }

        const gpusElig = Array.isArray(acct.eligible_gpus) && acct.eligible_gpus.length
          ? `<span class="rt-tag">${escHtml(acct.eligible_gpus.join("/"))}</span>`
          : "";

        let statusBadge = `<span class="cluster-pill pill-idle">待命</span>`;
        if (acctSyncing) {
          const hintTxt = isDeploying
            ? "部署中"
            : hasSess
            ? `在线 ${sess[0].hardware || "GPU"}`
            : isProvisioning
            ? "抢占中"
            : "";
          statusBadge = `<span class="cluster-pill pill-syncing" title="${escHtml(SYNC_LOCK_TIP)}">↻ 同步中${hintTxt ? ` · ${escHtml(hintTxt)}` : "..."}</span>`;
        } else if (isAuthErr && !hasSess) {
          const authTip = anom?.message || acct.error || pvInfo.last_error || "Colab 鉴权失效 (HTTP 401)，请重新授权并勾选全部权限";
          statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(authTip)}">🔒 鉴权失效 (401)</span>`;
        } else if (isDeploying) {
          const pctTxt = dp?.percent != null ? ` ${dp.percent}%` : "";
          statusBadge = `<span class="cluster-pill pill-deploying">⚙ 部署中${escHtml(pctTxt)}</span>`;
        } else if (hasSess) {
          const s0 = sess[0];
          const hwTxt = s0.hardware || "GPU";
          if (isAuthErr) {
            statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(anom?.message || "Colab 鉴权失效 (401)")}">⚠ 在线 · 鉴权异常 (401)</span>`;
          } else if (anom && anom.code === "deploy_failed_online") {
            statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(anom.message)}">⚠ 部署失败 (空机)</span>`;
          } else if (!isStandalone && !a.gateway_healthy) {
            const cls = anom && anom.exhausted ? "pill-err" : "pill-warn";
            statusBadge = `<span class="cluster-pill ${cls}" title="${escHtml(anom?.message || "实例在线但尚未接入网关")}">在线 · ${escHtml(hwTxt)} (未入池)</span>`;
          } else {
            statusBadge = `<span class="cluster-pill pill-ok">在线 · ${escHtml(hwTxt)} (${escHtml(a.kernel_state || "OK")})</span>`;
          }
        } else if (isProvisioning) {
          const att = pvInfo.attempt ? `#${pvInfo.attempt}` : "";
          const cg = pvInfo.current_gpu ? ` ${pvInfo.current_gpu}` : "";
          if (pvInfo.state === "waiting_network") {
            const netTip = pvInfo.last_error || pvInfo.last_event || "代理/网络暂时中断，等待自动恢复后继续抢占（令牌正常，无需重授权）";
            statusBadge = `<span class="cluster-pill pill-warn" title="${escHtml(netTip)}">⚠ 网络波动 · 等待重连</span>`;
          } else if (isTimeoutLoop) {
            statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(anom?.message || `连续 ${consecTimeouts} 次抢占超时`)}">⚠ 抢占超时 (${consecTimeouts}次)</span>`;
          } else {
            statusBadge = `<span class="cluster-pill pill-warn">抢占中 ${escHtml(att)}${escHtml(cg)}</span>`;
          }
        } else if (pvInfo.phase === "deploy_failed") {
          statusBadge = `<span class="cluster-pill pill-err">部署失败</span>`;
        } else if (pvInfo.state === "blocked_cli_error" || pvInfo.phase === "blocked_cli_error") {
          statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(pvInfo.last_error || "Colab CLI 无法启动，请检查设置中的 Colab CLI 路径")}">⚠ CLI 异常</span>`;
        } else if (pvInfo.state === "blocked_session_limit" || pvInfo.phase === "blocked_session_limit") {
          statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(pvInfo.last_error || "已有其他活跃实例占坑 (HTTP 412)，请先释放旧实例")}">⚠ 会话占坑 (412)</span>`;
        } else if (a.error) {
          statusBadge = `<span class="cluster-pill pill-err" title="${escHtml(a.error)}">异常</span>`;
        }

        const gpuPolicy = a.gpus ? `GPU: ${a.gpus}` : "GPU: 跟随全局";
        const proxyPolicy = a.proxy ? `代理: ${a.proxy}` : "代理: 跟随全局";
        const kaTxt = kaInfo.running
          ? `保活中 (PID ${kaInfo.pid})`
          : (kaInfo.manual_stopped ? "保活已手动停" : "保活未启动");

        let detailBlockHtml = "";
        if (isDeploying && dp) {
          const pct = Math.min(100, Math.max(5, Number(dp.percent || 10)));
          const elap = dp.elapsed_s ? ` · 已耗时 ${formatDuration(dp.elapsed_s)}` : "";
          detailBlockHtml = `
            <div class="deploy-progress-box">
              <div class="dp-head">
                <span class="dp-step" title="${escHtml(dp.title)}">[${escHtml(dp.step_tag || "部署中")}] ${escHtml(dp.title || "正在部署模型...")}</span>
                <span class="dp-meta">${pct}%${escHtml(elap)}</span>
              </div>
              <div class="dp-bar"><div class="dp-bar-fill" style="width:${pct}%"></div></div>
              <div class="dp-sub" title="${escHtml(dp.detail || dp.last_line || "")}">${escHtml(dp.detail || dp.last_line || "部署脚本运行中...")}</div>
            </div>
          `;
        } else {
          const gwTag = hasSess
            ? (isStandalone
                ? (depInfo.cloudflare_url || a.gateway_healthy ? " · 直连就绪" : "")
                : (a.gateway_node_id ? ` · 网关 ${a.gateway_node_id}` : ""))
            : "";
          const cacheNote = acctSyncing && a.from_cache ? "（核验中）" : "";
          const cliErrLine = (
            pvInfo.state === "blocked_cli_error" ||
            pvInfo.phase === "blocked_cli_error" ||
            pvInfo.state === "blocked_session_limit" ||
            pvInfo.phase === "blocked_session_limit" ||
            pvInfo.state === "crashed"
          ) ? (pvInfo.last_error || pvInfo.last_event || "") : "";
          const s0Disp = hasSess
            ? ((sess[0].name && sess[0].name !== "?") ? `${sess[0].name} (${sess[0].endpoint})` : `孤儿实例 (${sess[0].endpoint})`)
            : "";
          const detailLine = hasSess
            ? `实例: ${s0Disp}${gwTag}${cacheNote}`
            : (isProvisioning && pvInfo.last_event ? pvInfo.last_event : (acctSyncing ? "正在核验远端 Colab 会话与余额..." : (a.error || cliErrLine || `${gpuPolicy} · ${proxyPolicy}`)));
          detailBlockHtml = `<div class="acct-detail-line" title="${escHtml(detailLine)}">${escHtml(detailLine)}</div>`;
          if (anom) {
            const sev = anom.severity === "critical" ? "critical" : (anom.severity === "error" ? "error" : "warn");
            const anomLine = `${anom.exhausted ? "🚨" : "⚠"} ${anom.title} · ${anom.message}`;
            detailBlockHtml += `<div class="acct-anomaly-line sev-${sev}" title="${escHtml(anomLine)}">${escHtml(anomLine)}</div>`;
          }
        }

        // Strict state-machine buttons for this account card (locked while syncing/resuming/busy)
        const s0Name = hasSess ? ((sess[0].name && sess[0].name !== "?") ? sess[0].name : (sess[0].endpoint || "实例")) : "";
        const s0Hw = hasSess ? (sess[0].hardware || "GPU") : "";
        let btnSlot1 = "";
        if (isProvisioning) {
          btnSlot1 = `<button type="button" class="btn btn-warn btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="provision_stop" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "停止抢占")}">■ 停抢</button>`;
        } else if (isDeploying) {
          btnSlot1 = `<button type="button" class="btn btn-online-done btn-xs" disabled title="实例已分配，模型正在自动部署中">✓ 已抢到</button>`;
        } else if (hasSess) {
          btnSlot1 = `<button type="button" class="btn btn-warn-outline btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="release_reprovision" data-acct-confirm="确认立即释放 ${escHtml(shownEmail)} 当前的 ${escHtml(s0Hw)} 实例 (${escHtml(s0Name)}) 并立刻重新抢占？（会先停保活、释放旧实例并马上启动新一轮抢占与部署）" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "快到期时一键释放当前实例并立即重启抢占")}">↻ 释放重抢</button>`;
        } else if (isAuthErr) {
          btnSlot1 = `<button type="button" class="btn btn-danger btn-xs" data-reauth-acct="${escHtml(a.email || aid)}" title="Colab 鉴权失效 (401)：点击重新生成 Google 授权链接并绑定，请勾选全部权限复选框">🔑 重授权</button>`;
        } else {
          btnSlot1 = `<button type="button" class="btn btn-primary btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="provision_start" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "启动抢占")}">▶ 抢占</button>`;
        }
        const btnReauthExtra =
          !acctSyncing && !isDeploying && ((isAuthErr && (isProvisioning || hasSess)) || (!isAuthErr && missingScopes.length > 0))
            ? `<button type="button" class="btn ${isAuthErr ? "btn-danger" : "btn-warn-outline"} btn-xs" data-reauth-acct="${escHtml(a.email || aid)}" title="重新生成 Google 授权链接并勾选全部权限复选框（包含 Google Colaboratory）">🔑 重授权</button>`
            : "";

        let btnSlot2 = "";
        if (isDeploying) {
          const pctS = dp?.percent != null ? ` ${dp.percent}%` : "";
          btnSlot2 = `<button type="button" class="btn btn-deploying btn-xs" disabled title="${escHtml(dp?.title || "正在部署模型...")}">⏳ 部署中${escHtml(pctS)}</button>`;
        } else if (!hasSess) {
          btnSlot2 = `<button type="button" class="btn btn-secondary btn-xs" disabled title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "请先抢占到 GPU 实例后再部署")}">部署</button>`;
        } else if (!isDeployed || (!isStandalone && !a.gateway_healthy)) {
          btnSlot2 = `<button type="button" class="btn btn-primary btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="deploy_now" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "立即在当前实例上部署模型并接入网关")}">🚀 ${isStandalone ? "部署" : "部署入池"}</button>`;
        } else {
          btnSlot2 = `<button type="button" class="btn btn-secondary btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="deploy_now" data-acct-confirm="该账号模型服务已在运行，确认重新部署模型与隧道？（将短暂停顿约 15-30 秒）" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "重新部署模型与隧道")}">重部署</button>`;
        }

        let btnSlot3 = "";
        if (kaInfo.running) {
          btnSlot3 = `<button type="button" class="btn btn-ghost btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="keepalive_stop" data-acct-confirm="确认手动停止 ${escHtml(shownEmail)} 的保活？停止后全局守护将暂停自动拉起。" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "手动停止该账号保活守护")}">停保活</button>`;
        } else if (hasSess && !isDeploying) {
          btnSlot3 = `<button type="button" class="btn btn-emerald btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="keepalive_start" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "启动持久保活与自动守护")}">▶ 保活</button>`;
        } else {
          btnSlot3 = `<button type="button" class="btn btn-ghost btn-xs" disabled title="${isDeploying ? "部署完成后将自动启动保活" : (acctLocked ? SYNC_LOCK_TIP : "暂无在线实例，部署完成后会自动启动保活")}">保活</button>`;
        }

        const btnRelease = (hasSess && !isDeploying)
          ? `<button type="button" class="btn btn-danger-outline btn-xs" ${lockAttr} data-acct-id="${escHtml(aid)}" data-acct-act="stop_instance" data-acct-confirm="确认立即释放 ${escHtml(shownEmail)} 的在线 ${escHtml(s0Hw)} 实例 (${escHtml(s0Name)})？（将停止保活并销毁远端实例，不会自动重抢；如需立刻重抢请点「释放重抢」）" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "立即释放当前 Colab GPU 实例")}">⏏ 释放</button>`
          : "";

        const recLogTab = isDeploying ? "deploy" : (isProvisioning ? "provisioner" : "keepalive");
        const isFocused = aid === state.focusedAccountId;
        const rollInfo = a.rolling || {};
        const inRoll = Boolean(rollInfo.in_rolling);
        const rollOrder = Number(rollInfo.order || 0);
        const rtSec = Number(rollInfo.runtime_s || 0);
        const rollTag = inRoll
          ? `<span class="roll-order-tag" title="已加入滚动抢占队列（顺位 #${rollOrder}）">#${rollOrder}</span>`
          : "";
        let ageChip = "";
        if (hasSess && rtSec > 0) {
          if (rollInfo.hard_expired) {
            ageChip = `<span class="roll-age-chip warn" title="已达单账号时长上限，等待替代节点上线后回收">⏱ ${formatDuration(rtSec)} · 待轮换</span>`;
          } else if (rollInfo.preempt_due) {
            ageChip = `<span class="roll-age-chip sky" title="已进入提前预热窗口，正在提前抢占下一账号">⏱ ${formatDuration(rtSec)} · 预热窗</span>`;
          } else {
            const remTxt = rollInfo.limit_in_s != null ? ` (距上限 ${formatDuration(rollInfo.limit_in_s)})` : "";
            ageChip = `<span class="roll-age-chip" title="本次实例已运行 ${formatDuration(rtSec)}${remTxt}">⏱ ${formatDuration(rtSec)}</span>`;
          }
        }
        const compactMeta = [
          Array.isArray(acct.eligible_gpus) && acct.eligible_gpus.length ? acct.eligible_gpus.slice(0, 3).join("/") : "",
          a.gpus ? `策略:${a.gpus}` : "",
          a.proxy ? `代理:${a.proxy}` : "",
          kaTxt,
        ].filter(Boolean);
        const cardStateCls = [
          isFocused ? "focused" : "",
          acctSyncing || state.resumingSync ? "is-syncing" : "",
          isAuthErr ? "is-auth-err" : (isTimeoutLoop ? "is-timeout-warn" : ""),
        ].filter(Boolean).join(" ");
        return `
          <div class="acct-card ${cardStateCls}" data-select-acct-card="${escHtml(aid)}">
            <div class="acct-card-top">
              <div class="acct-id-wrap">
                <input type="checkbox" class="acct-roll-chk" data-roll-chk="${escHtml(aid)}" ${inRoll ? "checked" : ""} ${lockAttr} title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "勾选加入滚动抢占队列")}" />
                ${isFocused ? `<span class="acct-focus-dot" title="当前聚焦账号"></span>` : ""}
                ${rollTag}
                <span class="acct-email" title="${revealed ? escHtml(a.email) : "已脱敏显示"}">${escHtml(shownEmail)}</span>
                ${a.label ? `<span class="inst-badge">${escHtml(a.label)}</span>` : ""}
                <button type="button" class="btn btn-ghost btn-xxs" data-toggle-node-acct="${escHtml(revKey)}">${revealed ? "隐" : "显"}</button>
              </div>
              <div class="node-top-pills">
                ${cuPill}
                ${statusBadge}
              </div>
            </div>
            ${detailBlockHtml}
            <div class="acct-foot-row">
              <div class="acct-actions">
                ${btnSlot1}
                ${btnReauthExtra}
                ${btnSlot2}
                ${btnSlot3}
                ${btnRelease}
                <button type="button" class="btn btn-ghost btn-xs" data-acct-export="${escHtml(aid)}" title="导出可跨设备免登录复用的长效同步令牌">${hasSess ? "令牌" : "📋 令牌"}</button>
                <button type="button" class="btn btn-ghost btn-xs" data-acct-edit="${escHtml(aid)}" title="${escHtml(compactMeta.join(" · "))}">${hasSess ? "策略" : "⚙ 策略"}</button>
                <button type="button" class="btn btn-ghost btn-xs" data-acct-logs="${escHtml(aid)}" data-acct-log-src="${escHtml(recLogTab)}">日志</button>
                <button type="button" class="btn btn-danger-outline btn-xs" ${lockAttr} data-acct-del="${escHtml(aid)}" data-acct-email="${escHtml(a.email || aid)}" data-acct-online="${hasSess ? "1" : "0"}" title="${escHtml(acctLocked ? SYNC_LOCK_TIP : "移除账号")}">移除</button>
              </div>
              <div class="acct-foot-meta">
                ${ageChip}
                <span class="acct-ka-mini ${kaInfo.running ? "on" : ""}" title="${escHtml(compactMeta.join(" · "))}">${escHtml(kaInfo.running ? `保活 PID ${kaInfo.pid}` : (kaInfo.manual_stopped ? "已停保活" : "未保活"))}</span>
              </div>
            </div>
          </div>
        `;
      })
      .join("");
    renderRollingStrip(snap);
  }

  function renderRollingStrip(snap) {
    const r = snap?.rolling || {};
    const rc = r.config || {};
    const locked = isPoolBatchLocked(snap);
    const swRoll = document.getElementById("sw-rolling-enabled");
    const swKa = document.getElementById("sw-auto-keepalive");
    const swRe = document.getElementById("sw-auto-reprovision");
    const swHeal = document.getElementById("sw-auto-heal");
    const swWrap = document.getElementById("rolling-switches-wrap");
    const btnOpenRoll = document.getElementById("btn-open-rolling-modal");
    if (swWrap) swWrap.classList.toggle("is-locked", locked);
    if (btnOpenRoll) btnOpenRoll.disabled = locked;
    if (swRoll) {
      swRoll.checked = Boolean(rc.enabled);
      swRoll.disabled = locked;
      document.getElementById("lbl-sw-rolling")?.classList.toggle("on", Boolean(rc.enabled));
    }
    if (swKa) {
      swKa.checked = rc.auto_keepalive_enabled !== false;
      swKa.disabled = locked;
      document.getElementById("lbl-sw-autoka")?.classList.toggle("on", rc.auto_keepalive_enabled !== false);
    }
    if (swRe) {
      swRe.checked = rc.auto_reprovision_on_drop !== false;
      swRe.disabled = locked;
      document.getElementById("lbl-sw-autoreprov")?.classList.toggle("on", rc.auto_reprovision_on_drop !== false);
    }
    if (swHeal) {
      swHeal.checked = rc.auto_heal_anomalies !== false;
      swHeal.disabled = locked;
      document.getElementById("lbl-sw-autoheal")?.classList.toggle("on", rc.auto_heal_anomalies !== false);
    }
    const mini = document.getElementById("rolling-status-mini");
    if (mini) {
      const cnt = Number(r.pool_count || 0);
      const tgt = Number(rc.target_concurrent || 1);
      const maxH = Number(rc.max_runtime_hours || 0);
      const effH = Number(r.effective_limit_h || rc.default_reclaim_hours || 12);
      const leadH = Number(r.effective_lead_h || rc.preempt_lead_hours || 2);
      const capTxt = maxH > 0 ? `限${maxH}h` : `默认${effH}h`;
      const easyTag = r.active_easy_window ? ` · 易抢时段` : "";
      mini.textContent = cnt > 0
        ? `已选${cnt} · 并发${tgt}台 · ${capTxt}/提前${leadH}h${easyTag}`
        : `勾选账号后可开启滚动`;
      mini.title = r.events?.length ? `最近调度: ${r.events[r.events.length - 1].message}` : mini.textContent;
    }
  }

  // ---------- Polling Loops & App-Resume Fast Sync ----------

  function scheduleNextPoll(delayMs = null) {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    const fast = !state.lastSnapshot || isPoolBatchLocked(state.lastSnapshot) || state.resumingSync;
    const ms = delayMs != null ? delayMs : (fast ? 420 : 2000);
    state.pollTimer = setTimeout(async () => {
      state.pollTimer = null;
      await pollSnapshot();
      scheduleNextPoll();
    }, ms);
  }

  async function pollSnapshot() {
    if (state.snapshotInFlight) return state.lastSnapshot;
    state.snapshotInFlight = true;
    try {
      const snap = await apiFetch("/api/snapshot");
      state.lastSnapshotAt = Date.now();
      renderSnapshot(snap);
      return snap;
    } catch (err) {
      const pill = document.getElementById("cluster-pill");
      pill.className = "cluster-pill pill-err";
      pill.textContent = "● 本地服务未响应";
      return null;
    } finally {
      state.snapshotInFlight = false;
    }
  }

  let resumeSyncPromise = null;
  async function syncOnAppResume({ softRefreshIfStale = true, guardMs = 260 } = {}) {
    if (resumeSyncPromise) return resumeSyncPromise;
    // Lock controls synchronously BEFORE first await so clicks landing during focus return are blocked
    state.resumingSync = true;
    applyTransientLocks("↻ 正在同步最新状态...");
    resumeSyncPromise = (async () => {
      try {
        // Wait briefly if another snapshot fetch is already mid-flight, then pull fresh local snapshot
        while (state.snapshotInFlight) {
          await new Promise((r) => setTimeout(r, 40));
        }
        let snap = await pollSnapshot();
        const sync = snap?.sync || null;
        if (softRefreshIfStale && sync && sync.pollers_started !== false) {
          const colabAge = sync.colab_age_s;
          if (!sync.colab_polling && colabAge != null && colabAge >= 15) {
            // Backend cache is older than 15s -> run fast concurrent soft refresh (~1.5-2s)
            try {
              await apiFetch("/api/action/refresh_soft", { method: "POST" });
              snap = await pollSnapshot();
            } catch (_) {}
          } else if (sync.colab_polling || sync.gateway_polling) {
            // Wait up to 4.5s for in-flight background poll to settle so DOM doesn't jump mid-click
            const deadline = Date.now() + 4500;
            while (Date.now() < deadline) {
              await new Promise((r) => setTimeout(r, 320));
              snap = await pollSnapshot();
              if (!snap?.sync?.colab_polling && !snap?.sync?.gateway_polling) break;
            }
          }
        }
      } finally {
        state.resumingSync = false;
        armPostSyncGuard(guardMs);
        if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
        scheduleNextPoll();
        resumeSyncPromise = null;
      }
    })();
    return resumeSyncPromise;
  }

  function handleWindowReturn() {
    if (document.hidden) return;
    const now = Date.now();
    const awayMs = state.lastHiddenAt ? (now - state.lastHiddenAt) : 0;
    const staleMs = state.lastSnapshotAt ? (now - state.lastSnapshotAt) : 99999;
    state.lastHiddenAt = 0;
    // Trigger instant anti-misclick sync lock whenever returning from another app/tab (>1.5s away or >2.5s stale)
    if (awayMs >= 1500 || staleMs >= 2500) {
      syncOnAppResume({ softRefreshIfStale: awayMs >= 5000 || staleMs >= 15000, guardMs: 260 });
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      state.lastHiddenAt = Date.now();
    } else {
      handleWindowReturn();
    }
  });
  window.addEventListener("blur", () => {
    if (!state.lastHiddenAt) state.lastHiddenAt = Date.now();
  });
  window.addEventListener("focus", () => {
    handleWindowReturn();
  });

  async function refreshOverviewManualLog() {
    if (state.activeView !== "overview" || state.ovLogMode === "auto") return;
    try {
      const acctQ = state.focusedAccountId ? `&account_id=${encodeURIComponent(state.focusedAccountId)}` : "";
      const data = await apiFetch(`/api/logs?source=${encodeURIComponent(state.ovLogMode)}&lines=24${acctQ}`);
      const box = document.getElementById("ov-log-box");
      box.innerHTML = colorizeLogLines(data.lines || []);
      box.scrollTop = box.scrollHeight;
    } catch (_) {}
  }

  async function refreshFullLogs() {
    if (state.activeView !== "logs") return;
    const lines = document.getElementById("log-lines").value || "200";
    const filter = document.getElementById("log-filter").value || "";
    const autoScroll = document.getElementById("log-autoscroll").checked;
    try {
      const acctQ = state.fullLogAccountId ? `&account_id=${encodeURIComponent(state.fullLogAccountId)}` : "";
      const data = await apiFetch(
        `/api/logs?source=${encodeURIComponent(state.fullLogSource)}&lines=${encodeURIComponent(lines)}${acctQ}`
      );
      document.getElementById("full-log-path").textContent = `${data.label || data.source} · ${data.path || "--"}`;
      document.getElementById("full-log-updated").textContent = data.updated_at
        ? `文件修改时间: ${data.updated_at}`
        : "文件尚未生成";
      const box = document.getElementById("full-log-box");
      box.innerHTML = colorizeLogLines(data.lines || [], filter);
      if (autoScroll) box.scrollTop = box.scrollHeight;
    } catch (_) {}
  }

  // ---------- Delegated Click Handlers (Dynamic Node Cards + Copy + Secret Toggle) ----------

  document.addEventListener("click", (e) => {
    const copyBtn = e.target.closest("[data-copy-val]");
    if (copyBtn) {
      copyText(copyBtn.dataset.copyVal, copyBtn.dataset.copyLbl || "");
      return;
    }
    const toggleBtn = e.target.closest("[data-toggle-node-key]");
    if (toggleBtn) {
      const nid = toggleBtn.dataset.toggleNodeKey;
      if (state.revealedKeys.has(nid)) {
        state.revealedKeys.delete(nid);
      } else {
        state.revealedKeys.add(nid);
      }
      if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
      return;
    }
    const acctBtn = e.target.closest("[data-toggle-node-acct]");
    if (acctBtn) {
      const nid = acctBtn.dataset.toggleNodeAcct;
      if (state.revealedAccounts.has(nid)) {
        state.revealedAccounts.delete(nid);
      } else {
        state.revealedAccounts.add(nid);
      }
      if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
      return;
    }
    const acctActBtn = e.target.closest("[data-acct-act]");
    if (acctActBtn) {
      if (acctActBtn.disabled) return;
      const aid = acctActBtn.dataset.acctId;
      const acctObj = (state.lastSnapshot?.accounts || []).find((a) => a.id === aid);
      if (isAccountActionLocked(acctObj, state.lastSnapshot)) return;
      const confirmMsg = acctActBtn.dataset.acctConfirm || "";
      if (confirmMsg) {
        askConfirm(confirmMsg).then((ok) => {
          if (ok) executeAccountAction(aid, acctActBtn.dataset.acctAct);
        });
      } else {
        executeAccountAction(aid, acctActBtn.dataset.acctAct);
      }
      return;
    }
    const batchBtn = e.target.closest("[data-acct-batch]");
    if (batchBtn) {
      if (batchBtn.disabled || isPoolBatchLocked(state.lastSnapshot)) return;
      executeAccountAction("all", batchBtn.dataset.acctBatch);
      return;
    }
    const reauthBtn = e.target.closest("[data-reauth-acct]");
    if (reauthBtn) {
      openColabAuthModal(reauthBtn.dataset.reauthAcct || "");
      return;
    }
    const expBtn = e.target.closest("[data-acct-export]");
    if (expBtn) {
      exportAccountPortableToken(expBtn.dataset.acctExport);
      return;
    }
    const editBtn = e.target.closest("[data-acct-edit]");
    if (editBtn) {
      openAccountEditModal(editBtn.dataset.acctEdit);
      return;
    }
    const logBtn = e.target.closest("[data-acct-logs]");
    if (logBtn) {
      state.fullLogAccountId = logBtn.dataset.acctLogs;
      const targetSrc = logBtn.dataset.acctLogSrc || "";
      if (targetSrc) {
        state.fullLogSource = targetSrc;
        document.querySelectorAll("[data-full-log]").forEach((b) =>
          b.classList.toggle("active", b.dataset.fullLog === targetSrc)
        );
      }
      const sel = document.getElementById("log-account-select");
      if (sel) sel.value = state.fullLogAccountId;
      switchView("logs");
      return;
    }
    const delBtn = e.target.closest("[data-acct-del]");
    if (delBtn) {
      if (delBtn.disabled || isGlobalActionLocked(state.lastSnapshot)) return;
      deleteAccountProfile(
        delBtn.dataset.acctDel,
        delBtn.dataset.acctEmail || delBtn.dataset.acctDel,
        delBtn.dataset.acctOnline === "1"
      );
      return;
    }
    const focusTab = e.target.closest("[data-focus-acct]");
    if (focusTab) {
      setFocusedAccount(focusTab.dataset.focusAcct);
      return;
    }
    const cardEl = e.target.closest("[data-select-acct-card]");
    if (cardEl && !e.target.closest("button, a, input, select, label")) {
      setFocusedAccount(cardEl.dataset.selectAcctCard);
    }
  });

  document.addEventListener("change", async (e) => {
    const chk = e.target.closest("[data-roll-chk]");
    if (chk) {
      const aid = chk.dataset.rollChk;
      const selected = Boolean(chk.checked);
      if (chk.disabled || isPoolBatchLocked(state.lastSnapshot)) {
        chk.checked = !selected;
        return;
      }
      try {
        const res = await apiFetch("/api/rolling/account", {
          method: "POST",
          body: { account_id: aid, selected },
        });
        showToast(res.message || "滚动队列已更新", "ok");
        await pollSnapshot();
      } catch (err) {
        chk.checked = !selected;
        showToast(`更新滚动队列失败: ${err.message}`, "err");
      }
    }
  });

  function setFocusedAccount(accountId) {
    if (!accountId || state.focusedAccountId === accountId) return;
    state.focusedAccountId = accountId;
    if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
    refreshOverviewManualLog();
  }

  document.querySelectorAll("[data-focused-act]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const focusedObj = (state.lastSnapshot?.accounts || []).find((a) => a.id === state.focusedAccountId);
      if (isAccountActionLocked(focusedObj, state.lastSnapshot)) return;
      if (!state.focusedAccountId) {
        showToast("请先绑定并选择一个 Google 账号", "err");
        return;
      }
      const confirmMsg = btn.dataset.confirm || "";
      if (confirmMsg) {
        const ok = await askConfirm(confirmMsg);
        if (!ok) return;
      }
      await executeAccountAction(state.focusedAccountId, btn.dataset.focusedAct);
    });
  });

  document.getElementById("btn-ov-open-full-logs")?.addEventListener("click", () => {
    if (state.focusedAccountId) {
      state.fullLogAccountId = state.focusedAccountId;
      const sel = document.getElementById("log-account-select");
      if (sel) sel.value = state.fullLogAccountId;
    }
    switchView("logs");
  });

  document.getElementById("btn-privacy-toggle")?.addEventListener("click", () => {
    state.privacyMode = !state.privacyMode;
    if (state.privacyMode) {
      state.revealedKeys.clear();
      state.revealedAccounts.clear();
      state.topKeyRevealed = false;
    }
    updatePrivacyButton();
    if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
    showToast(state.privacyMode ? "已开启全局脱敏保护（账号与密钥已隐藏）" : "已关闭脱敏保护（显示完整账号与密钥）", "ok");
  });

  document.getElementById("btn-ep-key-toggle").addEventListener("click", () => {
    state.topKeyRevealed = !state.topKeyRevealed;
    if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
  });

  document.getElementById("btn-ep-key-copy").addEventListener("click", () => {
    const k = state.lastSnapshot?.gateway?.api_key || "";
    copyText(k, "API Key");
  });

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const text = document.getElementById(btn.dataset.copy)?.textContent || "";
      copyText(text);
    });
  });

  // ---------- Actions ----------

  async function executeAction(actionName, confirmMsg = "") {
    if (state.busyAction || state.resumingSync || Date.now() < state.resumeGuardUntil) return;
    if (confirmMsg) {
      const ok = await askConfirm(confirmMsg);
      if (!ok) return;
    }
    state.busyAction = true;
    applyTransientLocks("↻ 正在执行操作并同步...");
    try {
      const res = await apiFetch(`/api/action/${encodeURIComponent(actionName)}`, { method: "POST" });
      showToast(res.message || "操作已执行", res.ok === false ? "err" : "ok");
      await pollSnapshot();
      refreshOverviewManualLog();
      refreshFullLogs();
    } catch (err) {
      showToast(`操作失败: ${err.message}`, "err");
    } finally {
      state.busyAction = false;
      if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
      scheduleNextPoll();
    }
  }

  document.querySelectorAll("[data-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      executeAction(btn.dataset.action, btn.dataset.confirm || "");
    });
  });

  document.getElementById("btn-refresh").addEventListener("click", () => executeAction("refresh"));

  // Overview right-pane drawer tabs (Live Logs | Quick Online Nodes)
  document.querySelectorAll("[data-ov-drawer]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.ovDrawer;
      document.querySelectorAll("[data-ov-drawer]").forEach((b) =>
        b.classList.toggle("active", b === btn)
      );
      document.getElementById("ov-drawer-logs-pane")?.classList.toggle("active", target === "logs");
      document.getElementById("ov-drawer-nodes-pane")?.classList.toggle("active", target === "nodes");
      const logTools = document.getElementById("ov-drawer-logs-tools");
      const nodeTools = document.getElementById("ov-drawer-nodes-tools");
      if (logTools) logTools.style.display = target === "logs" ? "flex" : "none";
      if (nodeTools) nodeTools.style.display = target === "nodes" ? "flex" : "none";
    });
  });

  // Config page sub-tabs (Compute/KV Tuning | Gateway/System)
  document.querySelectorAll("[data-cfg-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.cfgTab;
      document.querySelectorAll("[data-cfg-tab]").forEach((b) =>
        b.classList.toggle("active", b === btn)
      );
      document.getElementById("cfg-pane-compute")?.classList.toggle("active", target === "compute");
      document.getElementById("cfg-pane-network")?.classList.toggle("active", target === "network");
    });
  });

  // Overview log tabs
  document.querySelectorAll("[data-ov-log]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.ovLogMode = btn.dataset.ovLog;
      document.querySelectorAll("[data-ov-log]").forEach((b) =>
        b.classList.toggle("active", b === btn)
      );
      if (state.ovLogMode === "auto" && state.lastSnapshot) {
        renderSnapshot(state.lastSnapshot);
      } else {
        refreshOverviewManualLog();
      }
    });
  });

  // Full log tabs & controls
  document.querySelectorAll("[data-full-log]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.fullLogSource = btn.dataset.fullLog;
      document.querySelectorAll("[data-full-log]").forEach((b) =>
        b.classList.toggle("active", b === btn)
      );
      refreshFullLogs();
    });
  });
  document.getElementById("log-account-select")?.addEventListener("change", (e) => {
    state.fullLogAccountId = e.target.value || "";
    refreshFullLogs();
  });
  document.getElementById("log-filter").addEventListener("input", refreshFullLogs);
  document.getElementById("log-lines").addEventListener("change", refreshFullLogs);

  // ---------- Multi-Account Pool Actions & Edit Modal ----------

  async function executeAccountAction(accountId, actionName) {
    if (state.busyAction || state.resumingSync || Date.now() < state.resumeGuardUntil) return;
    state.busyAction = true;
    state.busyAccountId = accountId || "all";
    applyTransientLocks("↻ 正在执行操作并同步...");
    try {
      const res = await apiFetch("/api/accounts/action", {
        method: "POST",
        body: { account_id: accountId, action: actionName },
      });
      showToast(res.message || "账号操作已执行", res.ok === false ? "err" : "ok");
      await pollSnapshot();
    } catch (err) {
      showToast(`账号操作失败: ${err.message}`, "err");
    } finally {
      state.busyAction = false;
      state.busyAccountId = "";
      if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
      scheduleNextPoll();
    }
  }

  async function exportAccountPortableToken(accountId) {
    try {
      const res = await apiFetch("/api/accounts/export", {
        method: "POST",
        body: { account_id: accountId },
      });
      if (res.portable_token) {
        await copyText(res.portable_token, "跨设备同步令牌 (可粘贴到其他设备免登录绑定)");
      }
    } catch (err) {
      showToast(`导出令牌失败: ${err.message}`, "err");
    }
  }

  async function deleteAccountProfile(accountId, email, isOnline = false) {
    const shown = state.privacyMode ? maskAccount(email) : email;
    const onlineWarn = isOnline
      ? "⚠ 注意：该账号当前有在线 GPU 实例，移除会停止本机保活（实例可能因空闲被回收），但不会直接销毁云端实例。"
      : "这会停止该账号的本机抢占与保活进程（不影响其他账号）。";
    const ok = await askConfirm(
      `确认从多账号池移除 ${shown}？${onlineWarn}`,
      "移除绑定账号"
    );
    if (!ok) return;
    try {
      await apiFetch("/api/accounts/delete", {
        method: "POST",
        body: { account_id: accountId },
      });
      showToast(`已移除账号 ${shown}`, "ok");
      await pollSnapshot();
    } catch (err) {
      showToast(`移除失败: ${err.message}`, "err");
    }
  }

  function openAccountEditModal(accountId) {
    const accounts = state.lastSnapshot?.accounts || [];
    const item = accounts.find((a) => a.id === accountId);
    if (!item) return;
    document.getElementById("acct-edit-id").value = item.id;
    document.getElementById("acct-edit-title").textContent = `⚙ 账号独立策略 (${state.privacyMode ? maskAccount(item.email) : item.email})`;
    document.getElementById("acct-edit-label").value = item.label || "";
    document.getElementById("acct-edit-gpus").value = item.gpus || "";
    document.getElementById("acct-edit-proxy").value = item.proxy || "";
    document.getElementById("account-edit-modal").style.display = "flex";
  }

  function closeAccountEditModal() {
    document.getElementById("account-edit-modal").style.display = "none";
  }

  document.getElementById("btn-acct-edit-cancel")?.addEventListener("click", closeAccountEditModal);
  document.getElementById("account-edit-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "account-edit-modal") closeAccountEditModal();
  });
  document.getElementById("btn-acct-edit-save")?.addEventListener("click", async () => {
    const account_id = document.getElementById("acct-edit-id").value;
    const label = document.getElementById("acct-edit-label").value.trim();
    const gpus = document.getElementById("acct-edit-gpus").value.trim();
    const proxy = document.getElementById("acct-edit-proxy").value.trim();
    try {
      await apiFetch("/api/accounts/update", {
        method: "POST",
        body: { account_id, label, gpus, proxy },
      });
      closeAccountEditModal();
      showToast("账号独立策略已保存并同步", "ok");
      await pollSnapshot();
    } catch (err) {
      showToast(`保存失败: ${err.message}`, "err");
    }
  });

  // ---------- Colab OAuth2 Authorization Modal ----------

  function refreshAuthModalAccountBox() {
    const box = document.getElementById("auth-modal-current");
    if (!box) return;
    const pool = state.lastSnapshot?.accounts || [];
    const sum = state.lastSnapshot?.accounts_summary || {};
    if (pool.length) {
      const cuTxt = sum.total_balance_cu != null ? ` · 合计 ${formatCu(sum.total_balance_cu)} CU` : "";
      box.textContent = `当前账号池已绑定 ${pool.length} 个账号${cuTxt}（继续授权或粘贴令牌可追加更多账号）`;
    } else {
      box.textContent = "当前尚未绑定账号：粘贴 Google 授权码 (4/0A...) 或跨设备同步令牌 (qwen4-auth-v1:...) 即可绑定";
    }
  }

  function setAuthFeedback(msg, kind = "ok") {
    const el = document.getElementById("auth-modal-feedback");
    if (!el) return;
    if (!msg) {
      el.style.display = "none";
      return;
    }
    el.className = `auth-feedback ${kind}`;
    el.textContent = msg;
    el.style.display = "block";
  }

  async function generateColabAuthUrl() {
    const urlBox = document.getElementById("auth-url-box");
    const genBtn = document.getElementById("btn-auth-gen");
    urlBox.value = "正在生成 Google OAuth2 授权链接...";
    genBtn.disabled = true;
    setAuthFeedback("");
    try {
      const res = await apiFetch("/api/colab/auth/url", { method: "POST" });
      urlBox.value = res.auth_url || "";
      showToast("已生成新的 Google Colab 授权链接，请复制或在浏览器打开", "ok");
    } catch (err) {
      urlBox.value = "";
      setAuthFeedback(`生成授权链接失败: ${err.message}`, "err");
    } finally {
      genBtn.disabled = false;
    }
  }

  async function openColabAuthModal(reauthEmail = "") {
    const modal = document.getElementById("colab-auth-modal");
    const codeInp = document.getElementById("auth-code-input");
    codeInp.value = "";
    codeInp.type = "password";
    document.getElementById("btn-auth-toggle-code").textContent = "显示";
    const gpuInp = document.getElementById("auth-acct-gpus");
    const prxInp = document.getElementById("auth-acct-proxy");
    if (gpuInp) gpuInp.value = "";
    if (prxInp) prxInp.value = "";
    const expBox = document.getElementById("auth-portable-result");
    if (expBox) expBox.style.display = "none";
    state.lastBoundPortableToken = "";
    const targetEmail = typeof reauthEmail === "string" ? reauthEmail.trim() : "";
    if (targetEmail) {
      const shownTarget = state.privacyMode ? maskAccount(targetEmail) : targetEmail;
      setAuthFeedback(
        `正在为 ${shownTarget} 重新授权：请在浏览器登录该 Google 账号后，务必勾选「全部权限复选框」（包含 Google Colaboratory）再复制授权码回来绑定。`,
        "ok"
      );
    } else {
      setAuthFeedback("");
    }
    refreshAuthModalAccountBox();
    modal.style.display = "flex";
    if (targetEmail || !document.getElementById("auth-url-box").value.startsWith("https://")) {
      await generateColabAuthUrl();
      if (targetEmail) {
        const shownTarget = state.privacyMode ? maskAccount(targetEmail) : targetEmail;
        setAuthFeedback(
          `正在为 ${shownTarget} 重新授权：请在浏览器登录该 Google 账号后，务必勾选「全部权限复选框」（包含 Google Colaboratory）再复制授权码回来绑定。`,
          "ok"
        );
      }
    }
  }

  function closeColabAuthModal() {
    document.getElementById("colab-auth-modal").style.display = "none";
  }

  document.querySelectorAll("[data-open-auth-modal]").forEach((btn) => {
    btn.addEventListener("click", () => openColabAuthModal(""));
  });
  document.getElementById("btn-auth-close")?.addEventListener("click", closeColabAuthModal);
  document.getElementById("colab-auth-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "colab-auth-modal") closeColabAuthModal();
  });
  document.getElementById("btn-auth-gen")?.addEventListener("click", generateColabAuthUrl);
  document.getElementById("btn-auth-copy-url")?.addEventListener("click", () => {
    const url = document.getElementById("auth-url-box").value.trim();
    if (!url.startsWith("https://")) {
      showToast("请先点击「重新生成链接」", "err");
      return;
    }
    copyText(url, "Google 授权链接");
  });
  document.getElementById("btn-auth-open-browser")?.addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/colab/auth/open", { method: "POST" });
      if (res.auth_url) document.getElementById("auth-url-box").value = res.auth_url;
      showToast(res.message || "已在默认浏览器打开授权链接", "ok");
    } catch (err) {
      showToast(`打开浏览器失败: ${err.message}`, "err");
    }
  });
  document.getElementById("btn-auth-toggle-code")?.addEventListener("click", (e) => {
    const inp = document.getElementById("auth-code-input");
    const showing = inp.type === "text";
    inp.type = showing ? "password" : "text";
    e.target.textContent = showing ? "显示" : "隐藏";
  });
  document.getElementById("btn-auth-copy-portable")?.addEventListener("click", () => {
    if (state.lastBoundPortableToken) {
      copyText(state.lastBoundPortableToken, "跨设备同步令牌");
    }
  });
  document.getElementById("btn-auth-submit")?.addEventListener("click", async () => {
    const codeInp = document.getElementById("auth-code-input");
    const btn = document.getElementById("btn-auth-submit");
    const rawInput = codeInp.value.trim();
    const gpus = document.getElementById("auth-acct-gpus")?.value.trim() || "";
    const proxy = document.getElementById("auth-acct-proxy")?.value.trim() || "";
    if (!rawInput) {
      setAuthFeedback("请粘贴 Google 授权码（4/0A...）或跨设备同步令牌（qwen4-auth-v1:...）", "err");
      return;
    }
    btn.disabled = true;
    btn.textContent = rawInput.startsWith("qwen4-auth-v1:") || rawInput.startsWith("{")
      ? "正在验证跨设备同步令牌..."
      : "正在交换 Google 授权凭据...";
    setAuthFeedback("");
    const expBox = document.getElementById("auth-portable-result");
    if (expBox) expBox.style.display = "none";
    try {
      const res = await apiFetch("/api/accounts/bind", {
        method: "POST",
        body: { input: rawInput, gpus, proxy },
      });
      codeInp.value = "";
      if (res.mode === "auth_code") {
        document.getElementById("auth-url-box").value = "";
      }
      if (res.profile?.id) {
        state.focusedAccountId = res.profile.id;
      }
      closeColabAuthModal();
      showToast(res.message || "账号绑定成功！", res.warning ? "err" : "ok");
      await pollSnapshot();
      refreshAuthModalAccountBox();
    } catch (err) {
      setAuthFeedback(`绑定失败: ${err.message}`, "err");
      showToast(`绑定失败: ${err.message}`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "✓ 绑定到多账号池";
    }
  });
  document.getElementById("btn-auth-logout")?.addEventListener("click", async () => {
    const ok = await askConfirm("确认清除本机已保存的 Google Colab 授权凭据？清除后需要重新粘贴授权码才能继续抢占或保活。", "清除当前授权");
    if (!ok) return;
    try {
      const res = await apiFetch("/api/colab/auth/logout", { method: "POST" });
      document.getElementById("auth-url-box").value = "";
      setAuthFeedback(res.message || "已清除当前授权", "ok");
      showToast(res.message || "已清除当前授权", "ok");
      await pollSnapshot();
      refreshAuthModalAccountBox();
    } catch (err) {
      setAuthFeedback(`清除失败: ${err.message}`, "err");
      showToast(`清除失败: ${err.message}`, "err");
    }
  });

  // ---------- Auto-Update Modal ----------

  function closeUpdateModal() {
    document.getElementById("update-modal").style.display = "none";
    if (state.updatePollTimer) {
      clearInterval(state.updatePollTimer);
      state.updatePollTimer = null;
    }
  }

  document.getElementById("upd-close").addEventListener("click", closeUpdateModal);
  document.getElementById("update-modal").addEventListener("click", (e) => {
    if (e.target.id === "update-modal") closeUpdateModal();
  });

  async function openUpdateCheck() {
    const modal = document.getElementById("update-modal");
    const titleEl = document.getElementById("upd-title");
    const sumEl = document.getElementById("upd-summary");
    const notesEl = document.getElementById("upd-notes");
    const progWrap = document.getElementById("upd-progress-wrap");
    const instBtn = document.getElementById("upd-install-btn");
    const relLink = document.getElementById("upd-release-link");

    titleEl.textContent = "检查 GitHub Release 更新";
    sumEl.textContent = "正在连接 GitHub Releases API 查询最新版本...";
    notesEl.style.display = "none";
    progWrap.style.display = "none";
    instBtn.style.display = "none";
    relLink.style.display = "none";
    modal.style.display = "flex";

    try {
      const res = await apiFetch("/api/update/check", { method: "POST" });
      if (res.html_url) {
        relLink.href = res.html_url;
        relLink.style.display = "inline-flex";
      }
      const platStr = res.platform_label ? ` · ${res.platform_label}` : "";
      const chosenAsset = res.preferred_asset || res.installer_asset || res.portable_asset;
      if (res.has_update) {
        titleEl.textContent = `发现新版本 v${res.latest_version}${platStr}`;
        const assetTip = chosenAsset ? `匹配安装包：${chosenAsset.name}。` : "";
        sumEl.textContent = `当前版本 v${res.current_version} → 最新版本 v${res.latest_version}（仓库 ${res.repo}）。${assetTip}升级将保留你的全部账号、配置、密钥与日志。`;
        if (res.release_notes) {
          notesEl.textContent = res.release_notes;
          notesEl.style.display = "block";
        }
        if (chosenAsset) {
          const mb = chosenAsset.size ? ` (${(chosenAsset.size / 1048576).toFixed(1)} MB)` : "";
          instBtn.textContent = res.can_auto_upgrade
            ? `立即下载并自动升级${mb}`
            : `下载 ${res.platform_label || "本机"} 安装包${mb}`;
          instBtn.disabled = false;
          instBtn.style.display = "inline-flex";
        }
      } else {
        titleEl.textContent = `当前已是最新版本 (v${res.current_version}${platStr})`;
        sumEl.textContent = `仓库 ${res.repo} 最新发版为 v${res.latest_version}，无需升级。`;
        if (res.release_notes) {
          notesEl.textContent = res.release_notes;
          notesEl.style.display = "block";
        }
        if (chosenAsset) {
          instBtn.textContent = `重新下载当前版 (${chosenAsset.name})`;
          instBtn.disabled = false;
          instBtn.style.display = "inline-flex";
        }
      }
    } catch (err) {
      titleEl.textContent = "检查更新失败";
      sumEl.textContent = err.message;
    }
  }

  document.getElementById("btn-check-update").addEventListener("click", openUpdateCheck);

  document.getElementById("upd-install-btn").addEventListener("click", async () => {
    const instBtn = document.getElementById("upd-install-btn");
    const progWrap = document.getElementById("upd-progress-wrap");
    const progFill = document.getElementById("upd-progress-fill");
    const progText = document.getElementById("upd-progress-text");

    instBtn.disabled = true;
    progWrap.style.display = "block";
    progFill.style.width = "2%";
    progText.textContent = "正在启动下载任务...";

    try {
      const res = await apiFetch("/api/update/install", { method: "POST" });
      showToast(res.message || "开始下载更新包", "ok");
      if (state.updatePollTimer) clearInterval(state.updatePollTimer);
      state.updatePollTimer = setInterval(async () => {
        try {
          const st = await apiFetch("/api/update/status");
          progFill.style.width = `${Math.max(2, Number(st.percent || 0))}%`;
          const mbDone = ((st.downloaded_bytes || 0) / 1048576).toFixed(1);
          const mbTot = st.total_bytes ? ` / ${(st.total_bytes / 1048576).toFixed(1)} MB` : "";
          progText.textContent =
            st.phase === "downloading"
              ? `${st.message} (${st.percent || 0}% · ${mbDone}${mbTot})`
              : (st.message || st.phase);
          if (st.phase === "ready" || st.phase === "error" || st.phase === "launching") {
            clearInterval(state.updatePollTimer);
            state.updatePollTimer = null;
            if (st.phase === "error") {
              instBtn.disabled = false;
              showToast(st.message, "err");
            }
          }
        } catch (_) {}
      }, 600);
    } catch (err) {
      instBtn.disabled = false;
      progText.textContent = `启动失败: ${err.message}`;
      showToast(err.message, "err");
    }
  });

  // ---------- Config Editor ----------

  function setFormValue(form, name, val) {
    const el = form.elements.namedItem(name);
    if (!el) return;
    if (el.type === "checkbox") {
      el.checked = Boolean(val);
    } else {
      el.value = val ?? "";
    }
  }

  function syncGatewayFieldsUI() {
    const enabled = document.getElementById("cfg-gw-enabled").checked;
    document.getElementById("standalone-callout").style.display = enabled ? "none" : "block";
    document.getElementById("gw-fields-wrap").classList.toggle("gw-fields-dim", !enabled);
  }

  function syncEngineFieldsUI() {
    const eng = document.getElementById("cfg-deploy-engine")?.value || "auto";
    const isLlamaOnly = eng === "llama";
    document.getElementById("cfg-basalt-pack-field")?.classList.toggle("gw-fields-dim", isLlamaOnly);
    document.getElementById("cfg-basalt-drafter-field")?.classList.toggle("gw-fields-dim", isLlamaOnly);
  }

  document.getElementById("cfg-gw-enabled").addEventListener("change", syncGatewayFieldsUI);
  document.getElementById("cfg-deploy-engine")?.addEventListener("change", syncEngineFieldsUI);

  async function loadConfigForm() {
    const form = document.getElementById("config-form");
    try {
      const cfg = await apiFetch("/api/config");
      setFormValue(form, "gateway_enabled", cfg.gateway_enabled);
      setFormValue(form, "colab_exe", cfg.colab_exe);
      setFormValue(form, "colab_account", cfg.colab_account);
      setFormValue(form, "node_label", cfg.node_label);
      setFormValue(form, "colab_proxy", cfg.colab_proxy);
      setFormValue(form, "sg_fixed_url", cfg.sg_fixed_url);
      setFormValue(form, "sg_tunnel_host", cfg.sg_tunnel_host);
      setFormValue(form, "sg_tunnel_port_pool", cfg.sg_tunnel_port_pool);
      setFormValue(form, "model", cfg.model);
      setFormValue(form, "api_key", cfg.api_key);
      setFormValue(form, "min_interval", cfg.min_interval);
      setFormValue(form, "max_interval", cfg.max_interval);
      setFormValue(form, "idle_restart_rounds", cfg.idle_restart_rounds);
      setFormValue(form, "update_repo", cfg.update_repo);
      setFormValue(form, "github_token", cfg.github_token);

      const p = cfg.provision || {};
      setFormValue(form, "provision.gpus", p.gpus);
      setFormValue(form, "provision.g4_rounds", p.g4_rounds);
      setFormValue(form, "provision.h100_rounds", p.h100_rounds);
      setFormValue(form, "provision.min_timeout", p.min_timeout);
      setFormValue(form, "provision.max_timeout", p.max_timeout);
      setFormValue(form, "provision.auto_deploy", p.auto_deploy);
      setFormValue(form, "provision.auto_keepalive", p.auto_keepalive);
      setFormValue(form, "provision.sync_ccswitch", p.sync_ccswitch);

      const d = cfg.deploy || {};
      setFormValue(form, "deploy.engine", d.engine || "auto");
      setFormValue(form, "deploy.basalt_pack", d.basalt_pack || "nvfp4_openuncensored");
      setFormValue(form, "deploy.basalt_drafter", d.basalt_drafter || "auto");
      setFormValue(form, "deploy.kv_type", d.kv_type);
      setFormValue(form, "deploy.parallel", d.parallel);
      setFormValue(form, "deploy.ctx_size", d.ctx_size);
      setFormValue(form, "deploy.ctx_per_slot", d.ctx_per_slot);
      setFormValue(form, "deploy.codex_auto_compact_limit", d.codex_auto_compact_limit);
      setFormValue(form, "deploy.safe_kv_pool", d.safe_kv_pool);

      syncGatewayFieldsUI();
      syncEngineFieldsUI();
      document.getElementById("cfg-file-path").textContent = `配置文件: ${cfg.config_path}`;
      state.configLoaded = true;
    } catch (err) {
      showToast(`读取配置失败: ${err.message}`, "err");
    }
  }

  document.getElementById("btn-reload-cfg").addEventListener("click", async () => {
    await loadConfigForm();
    showToast("已从磁盘重新加载配置", "ok");
  });

  document.getElementById("btn-toggle-key").addEventListener("click", (e) => {
    const inp = document.getElementById("cfg-api-key");
    const showing = inp.type === "text";
    inp.type = showing ? "password" : "text";
    e.target.textContent = showing ? "显示" : "隐藏";
  });

  document.getElementById("config-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    const val = (name) => f.elements.namedItem(name)?.value ?? "";
    const chk = (name) => Boolean(f.elements.namedItem(name)?.checked);
    const num = (name) => Number(val(name) || 0);

    const fixedUrl = val("sg_fixed_url").trim().replace(/\/+$/, "");
    const payload = {
      gateway_enabled: chk("gateway_enabled"),
      colab_exe: val("colab_exe").trim(),
      node_label: val("node_label").trim(),
      colab_proxy: val("colab_proxy").trim(),
      sg_fixed_url: fixedUrl,
      sg_openai_base_url: fixedUrl ? `${fixedUrl}/v1` : "",
      sg_tunnel_host: val("sg_tunnel_host").trim(),
      sg_tunnel_port_pool: val("sg_tunnel_port_pool").trim(),
      model: val("model").trim(),
      api_key: val("api_key").trim(),
      min_interval: num("min_interval"),
      max_interval: num("max_interval"),
      idle_restart_rounds: num("idle_restart_rounds"),
      update_repo: val("update_repo").trim(),
      github_token: val("github_token").trim(),
      provision: {
        gpus: val("provision.gpus").trim(),
        g4_rounds: num("provision.g4_rounds"),
        h100_rounds: num("provision.h100_rounds"),
        min_timeout: num("provision.min_timeout"),
        max_timeout: num("provision.max_timeout"),
        auto_deploy: chk("provision.auto_deploy"),
        auto_keepalive: chk("provision.auto_keepalive"),
        sync_ccswitch: chk("provision.sync_ccswitch"),
      },
      deploy: {
        engine: val("deploy.engine") || "auto",
        basalt_pack: val("deploy.basalt_pack") || "nvfp4_openuncensored",
        basalt_drafter: val("deploy.basalt_drafter") || "auto",
        kv_type: val("deploy.kv_type"),
        parallel: num("deploy.parallel"),
        ctx_size: num("deploy.ctx_size"),
        ctx_per_slot: num("deploy.ctx_per_slot"),
        codex_auto_compact_limit: num("deploy.codex_auto_compact_limit"),
        safe_kv_pool: chk("deploy.safe_kv_pool"),
      },
    };

    try {
      await apiFetch("/api/config", { method: "POST", body: payload });
      showToast("配置已保存并同步！", "ok");
      await pollSnapshot();
    } catch (err) {
      showToast(`保存失败: ${err.message}`, "err");
    }
  });

  // ---------- Rolling Provisioning Quick Switches & Modal ----------

  let rollingModalOrder = [];
  let rollingEasyWinPrevTz = "UTC+8";

  function formatUtcOffsetLabel(offsetMin) {
    const sign = offsetMin >= 0 ? "+" : "-";
    const a = Math.abs(Math.round(offsetMin));
    const h = Math.floor(a / 60);
    const m = a % 60;
    return m === 0 ? `UTC${sign}${h}` : `UTC${sign}${h}:${String(m).padStart(2, "0")}`;
  }

  function getTzOffsetMinutes(tzSpec) {
    const raw = String(tzSpec || "UTC+8").trim();
    if (raw.toLowerCase() === "local") {
      // JS getTimezoneOffset() returns UTC - local (opposite sign!)
      return -new Date().getTimezoneOffset();
    }
    const m = /^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$/i.exec(raw);
    if (m) {
      const sign = m[1] === "+" ? 1 : -1;
      const h = Number(m[2]);
      const mins = Number(m[3] || 0);
      return sign * (h * 60 + mins);
    }
    return 480; // Default UTC+8 Beijing
  }

  function shiftEasyWindowsSpec(spec, fromTz, toTz) {
    const raw = String(spec || "").trim();
    if (!raw) return raw;
    const delta = getTzOffsetMinutes(toTz) - getTzOffsetMinutes(fromTz);
    const tokens = raw.split(/[,;，；]+/).map((s) => s.trim()).filter(Boolean);
    const rangeRe = /^(\d{1,2})(?::(\d{2}))?\s*[-~～]\s*(\d{1,2})(?::(\d{2}))?$/;
    const out = [];
    for (const tok of tokens) {
      const m = rangeRe.exec(tok);
      if (!m) {
        out.push(tok);
        continue;
      }
      const sh = Number(m[1]), sm = Number(m[2] || 0);
      const eh = Number(m[3]), em = Number(m[4] || 0);
      if (sh > 23 || sm > 59 || eh > 24 || em > 59 || (eh === 24 && em !== 0)) {
        out.push(tok);
        continue;
      }
      const sMin = sh * 60 + sm;
      const eMin = eh * 60 + em;
      if (sMin === eMin) continue;
      const ns = ((sMin + delta) % 1440 + 1440) % 1440;
      let ne = ((eMin + delta) % 1440 + 1440) % 1440;
      if (ne === 0 && ns > 0) ne = 1440;
      const fmt = (mins) => `${String(Math.floor(mins / 60)).padStart(2, "0")}:${String(mins % 60).padStart(2, "0")}`;
      out.push(`${fmt(ns)}-${fmt(ne)}`);
    }
    return out.length ? out.join(",") : raw;
  }

  function describeEasyTz(tzSpec) {
    if (String(tzSpec || "").toLowerCase() === "local") {
      return `本机时区 (${formatUtcOffsetLabel(getTzOffsetMinutes("local"))})`;
    }
    return tzSpec === "UTC+8" ? "北京时间 UTC+8" : String(tzSpec || "UTC+8");
  }

  async function saveRollingPartial(partial) {
    if (isPoolBatchLocked(state.lastSnapshot)) {
      if (state.lastSnapshot) renderRollingStrip(state.lastSnapshot);
      return;
    }
    state.busyAction = true;
    applyTransientLocks("↻ 正在保存策略...");
    try {
      const res = await apiFetch("/api/rolling/config", { method: "POST", body: partial });
      showToast(res.message || "滚动策略已更新", "ok");
      await pollSnapshot();
    } catch (err) {
      showToast(`保存失败: ${err.message}`, "err");
      if (state.lastSnapshot) renderRollingStrip(state.lastSnapshot);
    } finally {
      state.busyAction = false;
      if (state.lastSnapshot) renderSnapshot(state.lastSnapshot);
    }
  }

  document.getElementById("sw-rolling-enabled")?.addEventListener("change", async (e) => {
    if (isPoolBatchLocked(state.lastSnapshot)) {
      if (state.lastSnapshot) renderRollingStrip(state.lastSnapshot);
      return;
    }
    const wantOn = Boolean(e.target.checked);
    const snap = state.lastSnapshot || {};
    const curIds = snap.rolling?.config?.account_ids || [];
    const accounts = snap.accounts || [];
    if (wantOn && curIds.length === 0) {
      if (!accounts.length) {
        e.target.checked = false;
        showToast("请先绑定至少一个 Google 账号", "err");
        return;
      }
      // Auto-select all accounts when user flips rolling ON with empty selection
      await saveRollingPartial({ enabled: true, account_ids: accounts.map((a) => a.id) });
      return;
    }
    await saveRollingPartial({ enabled: wantOn });
  });

  document.getElementById("sw-auto-keepalive")?.addEventListener("change", async (e) => {
    if (isPoolBatchLocked(state.lastSnapshot)) {
      if (state.lastSnapshot) renderRollingStrip(state.lastSnapshot);
      return;
    }
    await saveRollingPartial({ auto_keepalive_enabled: Boolean(e.target.checked) });
  });

  document.getElementById("sw-auto-reprovision")?.addEventListener("change", async (e) => {
    if (isPoolBatchLocked(state.lastSnapshot)) {
      if (state.lastSnapshot) renderRollingStrip(state.lastSnapshot);
      return;
    }
    await saveRollingPartial({ auto_reprovision_on_drop: Boolean(e.target.checked) });
  });

  document.getElementById("sw-auto-heal")?.addEventListener("change", async (e) => {
    if (isPoolBatchLocked(state.lastSnapshot)) {
      if (state.lastSnapshot) renderRollingStrip(state.lastSnapshot);
      return;
    }
    await saveRollingPartial({ auto_heal_anomalies: Boolean(e.target.checked) });
  });

  function updateRollingFormulaHint() {
    const maxH = Number(document.getElementById("rm-max-hours")?.value || 0);
    const recH = Number(document.getElementById("rm-reclaim-hours")?.value || 12);
    const leadH = Number(document.getElementById("rm-lead-hours")?.value || 2);
    const tgt = Number(document.getElementById("rm-target")?.value || 1);
    const easyChk = document.getElementById("rm-easy-win-enabled");
    const easyTzSel = document.getElementById("rm-easy-win-tz");
    const easyWinInput = document.getElementById("rm-easy-windows");
    const easyCntInput = document.getElementById("rm-easy-win-count");
    const easyHrsInput = document.getElementById("rm-easy-win-hours");
    const parRaceOn = Boolean(document.getElementById("rm-parallel-race")?.checked ?? true);
    const easyOn = Boolean(easyChk?.checked);
    const easyTz = String(easyTzSel?.value || "UTC+8");
    const easyWin = String(easyWinInput?.value || "").trim();
    const easyCnt = Math.max(0, Number(easyCntInput?.value || 0));
    const easyH = Math.max(0, Number(easyHrsInput?.value || 0));
    if (easyTzSel) easyTzSel.disabled = !easyOn;
    if (easyWinInput) easyWinInput.disabled = !easyOn;
    if (easyCntInput) easyCntInput.disabled = !easyOn;
    if (easyHrsInput) easyHrsInput.disabled = !easyOn;
    const eff = maxH > 0 ? maxH : recH;
    const effLead = Math.min(leadH, eff * 0.5);
    const preAt = Math.max(0, eff - effLead).toFixed(1).replace(/\.0$/, "");
    const el = document.getElementById("rm-formula-hint");
    if (el) {
      const raceTxt = parRaceOn ? "未达标时全池空闲账号并行抢占，达标自动停多余抢占；" : "按队列顺位逐个补位；";
      const baseTxt = maxH > 0
        ? `当前规则：至少保持 ${tgt} 台在线（${raceTxt}单账号满 ${preAt}h 开始预热，满 ${maxH}h 且替代实例部署就绪后自动回收轮换）。`
        : `当前规则：至少保持 ${tgt} 台在线（${raceTxt}不限单账号时长、默认 ${recH}h 回收，运行满 ${preAt}h 自动提前抢占）。`;
      const effWinCnt = easyCnt > 0 ? Math.min(tgt, easyCnt) : tgt;
      const winAgeTxt = easyH > 0 ? `在线满 ${easyH}h ` : "强制";
      let bjEquiv = "";
      if (easyOn && easyWin && getTzOffsetMinutes(easyTz) !== 480) {
        const bjWin = shiftEasyWindowsSpec(easyWin, easyTz, "UTC+8");
        bjEquiv = `，对应北京时间 ${bjWin}`;
      }
      const winTxt = easyOn && easyWin
        ? ` 每日 ${easyWin}（${describeEasyTz(easyTz)}${bjEquiv}）易抢时段内${winAgeTxt}换新 ${effWinCnt} 台（新机部署入池后自动释放旧机并重新计时）。`
        : "";
      el.textContent = baseTxt + winTxt;
    }
  }

  function renderRollingModalList() {
    const listEl = document.getElementById("rm-acct-list");
    if (!listEl) return;
    const accounts = state.lastSnapshot?.accounts || [];
    const byId = new Map(accounts.map((a) => [a.id, a]));
    // Keep checked accounts in explicit rotation order, followed by unchecked accounts
    const ordered = [
      ...rollingModalOrder.filter((id) => byId.has(id)).map((id) => ({ a: byId.get(id), checked: true })),
      ...accounts.filter((a) => !rollingModalOrder.includes(a.id)).map((a) => ({ a, checked: false })),
    ];
    if (!ordered.length) {
      listEl.innerHTML = `<div class="empty-hint" style="padding:10px;">暂无已绑定账号，请先在主界面点击「+ 绑定账号」。</div>`;
      return;
    }
    listEl.innerHTML = ordered
      .map(({ a, checked }, idx) => {
        const em = state.privacyMode ? maskAccount(a.email) : a.email;
        const bal = a.account?.balance_cu;
        const balNum = bal != null && Number.isFinite(Number(bal)) ? Number(bal) : null;
        const balLvl = balNum == null ? "cu-zero" : balNum <= 0 ? "cu-zero" : balNum < 20 ? "cu-low" : balNum < 100 ? "cu-warn" : "";
        const balHtml = balNum != null
          ? `<strong class="cu-num">${escHtml(formatCu(balNum))}</strong><span class="cu-unit">CU</span>`
          : `<span class="cu-unit">--</span>`;
        const orderPos = checked ? rollingModalOrder.indexOf(a.id) : -1;
        return `
          <div class="roll-acct-row ${checked ? "selected" : ""}">
            <label class="roll-acct-left">
              <input type="checkbox" data-rm-chk="${escHtml(a.id)}" ${checked ? "checked" : ""} />
              ${checked ? `<span class="roll-order-tag">#${orderPos + 1}</span>` : ""}
              <span class="roll-acct-email">${escHtml(em)}</span>
              ${a.label ? `<span class="inst-badge">${escHtml(a.label)}</span>` : ""}
            </label>
            <div class="roll-acct-right">
              <span class="cu-inline ${balLvl}">${balHtml}</span>
              ${checked ? `
                <button type="button" class="btn btn-ghost btn-xxs" data-rm-move="${escHtml(a.id)}" data-rm-dir="-1" ${orderPos === 0 ? "disabled" : ""} title="上移顺位">↑</button>
                <button type="button" class="btn btn-ghost btn-xxs" data-rm-move="${escHtml(a.id)}" data-rm-dir="1" ${orderPos === rollingModalOrder.length - 1 ? "disabled" : ""} title="下移顺位">↓</button>
              ` : ""}
            </div>
          </div>
        `;
      })
      .join("");
  }

  function openRollingModal() {
    const r = state.lastSnapshot?.rolling || {};
    const rc = r.config || {};
    rollingModalOrder = Array.isArray(rc.account_ids) ? [...rc.account_ids] : [];
    document.getElementById("rm-enabled").checked = Boolean(rc.enabled);
    document.getElementById("rm-auto-ka").checked = rc.auto_keepalive_enabled !== false;
    document.getElementById("rm-auto-reprov").checked = rc.auto_reprovision_on_drop !== false;
    const rmHeal = document.getElementById("rm-auto-heal");
    if (rmHeal) rmHeal.checked = rc.auto_heal_anomalies !== false;
    document.getElementById("rm-target").value = String(rc.target_concurrent || 1);
    document.getElementById("rm-max-hours").value = String(rc.max_runtime_hours ?? 0);
    document.getElementById("rm-reclaim-hours").value = String(rc.default_reclaim_hours ?? 12);
    document.getElementById("rm-lead-hours").value = String(rc.preempt_lead_hours ?? 2);
    const rmParRace = document.getElementById("rm-parallel-race");
    const rmEasyOn = document.getElementById("rm-easy-win-enabled");
    const rmEasyTz = document.getElementById("rm-easy-win-tz");
    const rmEasyTzLocal = document.getElementById("rm-easy-tz-local");
    const rmEasyWin = document.getElementById("rm-easy-windows");
    const rmEasyCnt = document.getElementById("rm-easy-win-count");
    const rmEasyH = document.getElementById("rm-easy-win-hours");
    if (rmEasyTzLocal) {
      rmEasyTzLocal.textContent = `本机系统时区 (${formatUtcOffsetLabel(getTzOffsetMinutes("local"))})`;
    }
    const curTz = String(rc.easy_window_timezone || "UTC+8");
    if (rmEasyTz) {
      if (![...rmEasyTz.options].some((o) => o.value === curTz)) {
        const opt = document.createElement("option");
        opt.value = curTz;
        opt.textContent = curTz;
        rmEasyTz.appendChild(opt);
      }
      rmEasyTz.value = curTz;
    }
    rollingEasyWinPrevTz = curTz;
    if (rmParRace) rmParRace.checked = rc.parallel_race_enabled !== false;
    if (rmEasyOn) rmEasyOn.checked = rc.easy_window_enabled !== false;
    if (rmEasyWin) rmEasyWin.value = String(rc.easy_windows ?? "07:00-09:00,17:00-19:00");
    if (rmEasyCnt) rmEasyCnt.value = String(rc.easy_window_target_count ?? 0);
    if (rmEasyH) rmEasyH.value = String(rc.easy_window_min_hours ?? 0);
    updateRollingFormulaHint();
    renderRollingModalList();
    const evEl = document.getElementById("rm-events-box");
    const evs = Array.isArray(r.events) ? r.events : [];
    if (evEl) {
      evEl.textContent = evs.length
        ? [...evs].slice(-15).reverse().map((ev) => `[${ev.time}] ${ev.message}`).join("\n")
        : "(暂无滚动调度记录)";
      evEl.scrollTop = 0;
    }
    document.getElementById("rolling-modal").style.display = "flex";
  }

  function closeRollingModal() {
    document.getElementById("rolling-modal").style.display = "none";
  }

  document.getElementById("btn-open-rolling-modal")?.addEventListener("click", openRollingModal);
  document.getElementById("btn-rm-cancel")?.addEventListener("click", closeRollingModal);
  document.getElementById("rolling-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "rolling-modal") closeRollingModal();
  });
  ["rm-target", "rm-max-hours", "rm-reclaim-hours", "rm-lead-hours", "rm-easy-windows", "rm-easy-win-count", "rm-easy-win-hours"].forEach((id) => {
    document.getElementById(id)?.addEventListener("input", updateRollingFormulaHint);
  });
  document.getElementById("rm-easy-win-enabled")?.addEventListener("change", updateRollingFormulaHint);
  document.getElementById("rm-parallel-race")?.addEventListener("change", updateRollingFormulaHint);
  document.getElementById("rm-easy-win-tz")?.addEventListener("change", (e) => {
    const newTz = String(e.target.value || "UTC+8");
    const winInput = document.getElementById("rm-easy-windows");
    if (winInput && winInput.value.trim()) {
      winInput.value = shiftEasyWindowsSpec(winInput.value, rollingEasyWinPrevTz, newTz);
    }
    rollingEasyWinPrevTz = newTz;
    updateRollingFormulaHint();
  });
  document.getElementById("rm-acct-list")?.addEventListener("change", (e) => {
    const chk = e.target.closest("[data-rm-chk]");
    if (!chk) return;
    const aid = chk.dataset.rmChk;
    if (chk.checked) {
      if (!rollingModalOrder.includes(aid)) rollingModalOrder.push(aid);
    } else {
      rollingModalOrder = rollingModalOrder.filter((x) => x !== aid);
    }
    renderRollingModalList();
  });
  document.getElementById("rm-acct-list")?.addEventListener("click", (e) => {
    const mv = e.target.closest("[data-rm-move]");
    if (!mv || mv.disabled) return;
    const aid = mv.dataset.rmMove;
    const dir = Number(mv.dataset.rmDir || 0);
    const idx = rollingModalOrder.indexOf(aid);
    const nxt = idx + dir;
    if (idx >= 0 && nxt >= 0 && nxt < rollingModalOrder.length) {
      const tmp = rollingModalOrder[idx];
      rollingModalOrder[idx] = rollingModalOrder[nxt];
      rollingModalOrder[nxt] = tmp;
      renderRollingModalList();
    }
  });
  document.getElementById("rm-sel-all")?.addEventListener("click", () => {
    rollingModalOrder = (state.lastSnapshot?.accounts || []).map((a) => a.id);
    renderRollingModalList();
  });
  document.getElementById("rm-sel-cu")?.addEventListener("click", () => {
    rollingModalOrder = (state.lastSnapshot?.accounts || [])
      .filter((a) => Number(a.account?.balance_cu || 0) > 0)
      .map((a) => a.id);
    renderRollingModalList();
  });
  document.getElementById("rm-sel-none")?.addEventListener("click", () => {
    rollingModalOrder = [];
    renderRollingModalList();
  });
  document.getElementById("btn-rm-save")?.addEventListener("click", async () => {
    const payload = {
      enabled: Boolean(document.getElementById("rm-enabled").checked),
      auto_keepalive_enabled: Boolean(document.getElementById("rm-auto-ka").checked),
      auto_reprovision_on_drop: Boolean(document.getElementById("rm-auto-reprov").checked),
      auto_heal_anomalies: Boolean(document.getElementById("rm-auto-heal")?.checked ?? true),
      target_concurrent: Number(document.getElementById("rm-target").value || 1),
      max_runtime_hours: Number(document.getElementById("rm-max-hours").value || 0),
      default_reclaim_hours: Number(document.getElementById("rm-reclaim-hours").value || 12),
      preempt_lead_hours: Number(document.getElementById("rm-lead-hours").value || 2),
      parallel_race_enabled: Boolean(document.getElementById("rm-parallel-race")?.checked ?? true),
      easy_window_enabled: Boolean(document.getElementById("rm-easy-win-enabled")?.checked ?? true),
      easy_window_timezone: String(document.getElementById("rm-easy-win-tz")?.value || "UTC+8"),
      easy_windows: String(document.getElementById("rm-easy-windows")?.value || "").trim(),
      easy_window_target_count: Number(document.getElementById("rm-easy-win-count")?.value || 0),
      easy_window_min_hours: Number(document.getElementById("rm-easy-win-hours")?.value || 0),
      account_ids: rollingModalOrder,
    };
    if (payload.enabled && payload.account_ids.length === 0) {
      showToast("启用滚动抢占前，请至少勾选 1 个账号", "err");
      return;
    }
    await saveRollingPartial(payload);
    closeRollingModal();
  });

  // ---------- Boot ----------
  updatePrivacyButton();
  pollSnapshot().finally(() => scheduleNextPoll());
  setInterval(refreshOverviewManualLog, 2500);
  setInterval(refreshFullLogs, 2500);
})();
