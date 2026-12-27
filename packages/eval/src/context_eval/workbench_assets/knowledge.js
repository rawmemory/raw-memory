// ==================== Human-Facing Knowledge Visual Cards & Search Back (REC-207 / REC-209) ====================
// Zero inline event handlers, zero hardcoded hex colors, strict XSS escaping, O(1) pure-SVG rendering.

const KN_STATE = {
  loaded: false,
  loading: false,
  status: null,
  listData: null,
  candidates: [],
  privateChannels: [],
  privateChannelsLoaded: false,
  selectedCardId: null,
  cardCache: {},
  egoCache: {},
  evidenceCache: {},
  diagramView: "mindtree", // mindtree | infographic | ego
  statusFilter: "all",     // all | draft | archived
  strengthFilter: "",      // "" | strong | weak
  sourceFilter: "",        // "" | ai_chat | voice | browser | clipboard
  query: "",
  collapsedBranches: {},
  selectedItemId: null,
  selectedPeerId: null,
  inspectorMode: "guide",  // guide | evidence | evolution | markdown
  showCandidates: false,
  showSettings: false,
  confirmClearDrafts: false,
  confirmUnbindVault: false,
  settingsDraftPrivateEnabled: null,
  settingsDraftAllowlist: null,
  settingsDraftExtraKeywords: "",
  syncToAiDraft: false,
  noteDraft: "",
  busyAction: "",
  // User-owned Wiki Vault & Editorial Monochrome Atlas state
  vaultAvailable: false,
  vaultOverview: null,
  vaultViewMode: "graph",     // graph | list
  vaultCategory: "all",       // all | concept | map | connection | logs (used in list view)
  vaultQuery: "",
  vaultSelectedTargets: {},
  vaultSelectedRawKeys: {},
  vaultOrganizing: null,      // { action, phase, phaseLabel, startedAt, targetPaths, rawKeys, runner }
  vaultStalledRunStartedAt: 0, // startedAt timestamp of server active_run marked stalled after max duration
  vaultLastResult: null,      // { ok, message, at }
  vaultSelectedPath: "",      // currently inspected wiki page or local note rel_path
  vaultReaderExpanded: false, // strictly read-only full Markdown reader expansion state
  vaultReaderViewMode: "preview", // preview | raw
  vaultReaderShowFrontmatter: false,
  markdownDrawerMode: "preview",  // preview | raw (for Knowledge Card .md drawer)
  vaultPageCache: {},         // rel_path -> full /api/v1/knowledge/vault/page payload
  vaultPageLoading: {},       // rel_path -> boolean
  vaultPageError: {},         // rel_path -> string
  vaultListScope: "structured", // structured | notes (REC-280: structured wiki pages vs all local notes / folders)
  vaultFolderFilter: "all",   // folder filter inside notes list scope
  vaultShowInbox: false,
  vaultExpandedPages: {},
  vaultShowLintDetails: false,
  vaultLintReport: null,
  vaultPathDraft: "",
  vaultTriggerModeDraft: "",
  vaultSettingsDraft: null,
};

// Persistent Canvas Physics & Camera State for the Editorial Monochrome Knowledge Atlas
const _KN_ATLAS = {
  dataKey: "",
  allPages: [],
  pages: [],
  totalPageCount: 0,
  truncatedCount: 0,
  edges: [],
  neighbors: [],
  nodes: [],
  remainingSettleIters: 0,
  settleFocus: null,
  scale: 1,
  targetScale: 1,
  panX: 0,
  targetPanX: 0,
  panY: 0,
  targetPanY: 0,
  hoverIdx: -1,
  dragIdx: -1,
  panning: false,
  lastX: 0,
  lastY: 0,
  moved: false,
  energy: 0,
  rafId: 0,
};

const _KN_VAULT_PAGE_CACHE_MAX = 60;
const _knVaultPageCacheOrder = [];
const _KN_ORG_MAX_STALL_MS = 10 * 60 * 1000;
const _KN_ATLAS_MAX_NODES = 160;
const _KN_ATLAS_SETTLE_BUDGET_MS = 24;
const _KN_ATLAS_SETTLE_MAX_ITERS = 180;
const _KN_ATLAS_FRAME_SETTLE_BUDGET_MS = 8;

let _knSearchTimer = null;
let _knOrgTickTimer = null;
let _knOrgPollTimer = null;
let _knOrgPollInFlight = false;
let _knOrgVisHandler = null;
let _knAtlasResizeBound = false;
let _knAtlasResizeObserver = null;
let _knAtlasObservedStage = null;
let _knAtlasResizeTimer = null;
let _knAtlasLastStageSize = { w: 0, h: 0 };

function _knVaultPageCacheTouch(rp) {
  const idx = _knVaultPageCacheOrder.indexOf(rp);
  if (idx >= 0) _knVaultPageCacheOrder.splice(idx, 1);
  _knVaultPageCacheOrder.push(rp);
}

function _knVaultPageCacheGet(rp) {
  if (!rp || !Object.prototype.hasOwnProperty.call(KN_STATE.vaultPageCache, rp)) return null;
  _knVaultPageCacheTouch(rp);
  return KN_STATE.vaultPageCache[rp];
}

function _knVaultPageCacheSet(rp, data) {
  if (!rp) return;
  KN_STATE.vaultPageCache[rp] = data;
  _knVaultPageCacheTouch(rp);
  while (_knVaultPageCacheOrder.length > _KN_VAULT_PAGE_CACHE_MAX) {
    const oldest = _knVaultPageCacheOrder.shift();
    if (oldest && oldest !== rp) {
      delete KN_STATE.vaultPageCache[oldest];
      delete KN_STATE.vaultPageError[oldest];
    }
  }
  const keys = Object.keys(KN_STATE.vaultPageCache);
  if (keys.length > _KN_VAULT_PAGE_CACHE_MAX) {
    for (let i = 0; i < keys.length; i += 1) {
      if (Object.keys(KN_STATE.vaultPageCache).length <= _KN_VAULT_PAGE_CACHE_MAX) break;
      const k = keys[i];
      if (k === rp) continue;
      delete KN_STATE.vaultPageCache[k];
      delete KN_STATE.vaultPageError[k];
      const ki = _knVaultPageCacheOrder.indexOf(k);
      if (ki >= 0) _knVaultPageCacheOrder.splice(ki, 1);
    }
  }
}

function _knVaultPageCacheClear() {
  KN_STATE.vaultPageCache = {};
  KN_STATE.vaultPageError = {};
  _knVaultPageCacheOrder.length = 0;
}

function _knResetAtlasState() {
  _KN_ATLAS.dataKey = "";
  _KN_ATLAS.allPages = [];
  _KN_ATLAS.pages = [];
  _KN_ATLAS.totalPageCount = 0;
  _KN_ATLAS.truncatedCount = 0;
  _KN_ATLAS.nodes = [];
  _KN_ATLAS.edges = [];
  _KN_ATLAS.neighbors = [];
  _KN_ATLAS.remainingSettleIters = 0;
  _KN_ATLAS.settleFocus = null;
}

function _knSourceDisplayLabel(rawLabel, rawSource) {
  const label = String(rawLabel || "").trim();
  const src = String(rawSource || "").trim();
  const candidates = [src, label].filter(Boolean);
  const channels = (typeof STATE !== "undefined" && STATE.channels && Array.isArray(STATE.channels.channels))
    ? STATE.channels.channels
    : [];
  const installedPlugins = (typeof STATE !== "undefined" && STATE.plugins && Array.isArray(STATE.plugins.installed))
    ? STATE.plugins.installed
    : [];
  for (let i = 0; i < candidates.length; i += 1) {
    const slug = candidates[i];
    const low = slug.toLowerCase();
    const matched = channels.find((c) => {
      if (!c) return false;
      const cSrc = String(c.source || "").toLowerCase();
      return cSrc === low || cSrc.split(".").pop() === low;
    });
    if (matched && typeof channelSidebarName === "function") {
      const mapped = channelSidebarName(matched);
      if (mapped) return mapped;
    }
    const matchedPlug = installedPlugins.find((p) => {
      if (!p) return false;
      const ns = String(p.source_namespace || "").toLowerCase();
      return ns === low || ns.split(".").pop() === low;
    });
    if (matchedPlug && typeof channelSidebarName === "function") {
      const mapped = channelSidebarName({
        source: matchedPlug.source_namespace || low,
        name: matchedPlug.name || "",
        product_name: matchedPlug.name || "",
        is_plugin: true,
      });
      if (mapped) return mapped;
    }
    if (typeof channelSidebarName === "function") {
      const probe = channelSidebarName({ source: low, is_plugin: false });
      if (probe && probe.toLowerCase() !== low) return probe;
    }
  }
  const fallbackMap = {
    comma: "Comma",
    ai_chat: "AI 对话",
    voice: "语音记录",
    browser: "浏览器",
    clipboard: "剪贴板",
    window: "窗口焦点",
    "notes.obsidian": "Obsidian 笔记",
    "calendar.local": "日历日程",
    "dev.github": "GitHub",
  };
  const srcLow = src.toLowerCase();
  if (srcLow && fallbackMap[srcLow]) return fallbackMap[srcLow];
  const lblLow = label.toLowerCase();
  if (lblLow && fallbackMap[lblLow]) return fallbackMap[lblLow];
  return label || src || "新素材";
}

function _knRenderInlineMd(txt) {
  const escaped = esc(txt);
  return typeof _mdInline === "function" ? _mdInline(escaped) : escaped;
}

const _KN_SVG = {
  close: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`,
  search: `<svg width="13.5" height="13.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7.5"/><path d="m20 20-3.8-3.8"/></svg>`,
};

function _knActorLabel(actor) {
  const raw = String(actor || "").trim();
  if (!raw) return "";
  const low = raw.toLowerCase();
  if (low === "self" || low === "owner" || low === "user" || low === "me") return "我";
  if (low === "assistant" || low === "ai" || low === "model" || low === "agent" || low === "bot") return "AI";
  if (low === "system") return "系统";
  return raw;
}

function _knTotalPendingCount(ov, stVault) {
  if (ov !== null && ov !== undefined) {
    if (!ov.configured) return 0;
    const rawLen = Array.isArray(ov.raw_candidates) ? ov.raw_candidates.length : 0;
    return Number(ov.pending_vault_total || 0) + rawLen;
  }
  if (stVault && stVault.configured) {
    return Number(stVault.pending_vault_total || 0) + Number(stVault.raw_candidates_count || 0);
  }
  return 0;
}

function _knFormatElapsedSec(startedAtMs) {
  const sec = Math.max(0, Math.floor((Date.now() - Number(startedAtMs || Date.now())) / 1000));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}m ${String(s).padStart(2, "0")}s`;
}

function _knRawCandidateKey(rc) {
  if (!rc) return "";
  return String(rc.source_key || rc.voice_cluster_id || rc.raw_id || rc.episode_id || "");
}

function _knGetActiveOrganizing(ov) {
  if (KN_STATE.vaultOrganizing) {
    return { ...KN_STATE.vaultOrganizing, isServerOnly: false };
  }
  const ar = ov && ov.active_run;
  if (!ar) return null;
  const startedAt = Number(ar.started_at || Date.now());
  if (KN_STATE.vaultStalledRunStartedAt && startedAt === KN_STATE.vaultStalledRunStartedAt) {
    return null;
  }
  const actMap = {
    ingest: "正在调用本机 Agent 整理归档…",
    compile: "正在刷新知识库索引…",
    lint: "正在检查断链与质量…",
  };
  return {
    action: ar.action || "ingest",
    phase: ar.phase || "running",
    phaseLabel: actMap[ar.action] || "正在调用本机 Agent 整理归档…",
    startedAt,
    targetPaths: Array.isArray(ar.target_paths) ? ar.target_paths : [],
    rawKeys: [],
    runner: String(ar.runner || ""),
    isServerOnly: true,
  };
}

function _knStopOrganizingTimers() {
  if (_knOrgTickTimer) {
    clearInterval(_knOrgTickTimer);
    _knOrgTickTimer = null;
  }
  if (_knOrgPollTimer) {
    clearInterval(_knOrgPollTimer);
    _knOrgPollTimer = null;
  }
  _knOrgPollInFlight = false;
  if (_knOrgVisHandler && typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", _knOrgVisHandler);
    _knOrgVisHandler = null;
  }
}

function _knHandleOrganizingStalled(cur) {
  _knStopOrganizingTimers();
  const startedAt = Number((cur && cur.startedAt) || Date.now());
  KN_STATE.vaultStalledRunStartedAt = startedAt;
  KN_STATE.vaultOrganizing = null;
  const msg = "整理任务已运行超过 10 分钟仍未返回，已暂停自动轮询，可点击「重新加载目录」查看最新状态。";
  KN_STATE.vaultLastResult = { ok: false, message: msg, canCopyPrompt: false, at: Date.now() };
  if (typeof showToast === "function") showToast(msg);
  if (STATE.tab === "knowledge") renderKnowledge();
}

function _knIsOrganizingStalled(cur) {
  if (!cur || !Number.isFinite(Number(cur.startedAt))) return false;
  return (Date.now() - Number(cur.startedAt)) >= _KN_ORG_MAX_STALL_MS;
}

function _knSyncOrganizingTimers(activeOrg) {
  if (!activeOrg || STATE.tab !== "knowledge") {
    _knStopOrganizingTimers();
    return;
  }
  if (_knIsOrganizingStalled(activeOrg)) {
    _knHandleOrganizingStalled(activeOrg);
    return;
  }
  const updateElapsedDom = () => {
    if (typeof document !== "undefined" && document.hidden) return;
    const cur = _knGetActiveOrganizing(KN_STATE.vaultOverview);
    if (!cur || STATE.tab !== "knowledge") {
      _knStopOrganizingTimers();
      return;
    }
    if (_knIsOrganizingStalled(cur)) {
      _knHandleOrganizingStalled(cur);
      return;
    }
    const elapsed = _knFormatElapsedSec(cur.startedAt);
    const btnText = document.getElementById("knOrgBtnText");
    if (btnText) btnText.textContent = `整理中 · ${elapsed}`;
    const popElapsed = document.getElementById("knOrgPopElapsed");
    if (popElapsed) popElapsed.textContent = `已用 ${elapsed}`;
  };
  const pollOnce = async () => {
    if (STATE.tab !== "knowledge") {
      _knStopOrganizingTimers();
      return;
    }
    if (typeof document !== "undefined" && document.hidden) return;
    const cur = _knGetActiveOrganizing(KN_STATE.vaultOverview);
    if (!cur || !cur.isServerOnly) {
      if (_knOrgPollTimer) {
        clearInterval(_knOrgPollTimer);
        _knOrgPollTimer = null;
      }
      return;
    }
    if (_knIsOrganizingStalled(cur)) {
      _knHandleOrganizingStalled(cur);
      return;
    }
    if (_knOrgPollInFlight) return;
    _knOrgPollInFlight = true;
    try {
      await loadKnowledgeVaultOverview();
    } finally {
      _knOrgPollInFlight = false;
    }
  };
  if (!_knOrgTickTimer) {
    _knOrgTickTimer = setInterval(updateElapsedDom, 1000);
  }
  if (activeOrg.isServerOnly) {
    if (!_knOrgPollTimer) {
      _knOrgPollTimer = setInterval(() => { pollOnce(); }, 2500);
    }
  } else if (_knOrgPollTimer) {
    clearInterval(_knOrgPollTimer);
    _knOrgPollTimer = null;
    _knOrgPollInFlight = false;
  }
  if (!_knOrgVisHandler && typeof document !== "undefined") {
    _knOrgVisHandler = () => {
      if (document.hidden || STATE.tab !== "knowledge") return;
      updateElapsedDom();
      const cur = _knGetActiveOrganizing(KN_STATE.vaultOverview);
      if (cur && cur.isServerOnly) pollOnce();
    };
    document.addEventListener("visibilitychange", _knOrgVisHandler);
  }
}

function _knOpenPillar(pillar) {
  if (pillar === "knowledge") {
    if (STATE.tab !== "knowledge" && typeof switchTab === "function") {
      switchTab("knowledge");
    }
    return;
  }
  if (typeof _maStateInit === "function") _maStateInit();
  STATE.maViewMode = "tree";
  STATE.maLensExplicit = true;
  STATE.maLens = pillar === "projects" ? "projects" : "about";
  if (pillar === "about") STATE.project = "";
  if (typeof switchTab === "function") switchTab("memory");
}

function renderMemoryPillarsBarHtml(activePillar, opts) {
  const options = opts || {};
  const st = KN_STATE.status || {};
  const ov = KN_STATE.vaultOverview || null;
  const stVault = (st && st.vault && typeof st.vault === "object") ? st.vault : null;
  const isVaultMode = Boolean(KN_STATE.vaultAvailable || stVault !== null);
  const vaultConfigured = ov !== null
    ? Boolean(ov.configured)
    : Boolean(stVault && stVault.configured);
  const pageCnt = (ov && ov.configured)
    ? Number((ov.counts && ov.counts.total) || 0)
    : (vaultConfigured && stVault ? Number(stVault.page_count || 0) : 0);
  const pendingVaultCnt = vaultConfigured ? _knTotalPendingCount(ov, stVault) : 0;
  const draftCnt = vaultConfigured
    ? pendingVaultCnt
    : (isVaultMode ? 0 : Number(st.draft_count || 0));
  const compact = Boolean(options.compact);
  const knSub = vaultConfigured
    ? (pendingVaultCnt > 0 ? `${fmtNum(pendingVaultCnt)} 篇待收录` : `${fmtNum(pageCnt)} 篇知识`)
    : (isVaultMode ? "绑定本地知识库" : (draftCnt > 0 ? `${draftCnt} 待收口` : "本地知识库"));
  const items = [
    { key: "about", label: "关于我", sub: "我是谁与偏好" },
    { key: "knowledge", label: "知识", sub: knSub, badge: draftCnt },
    { key: "projects", label: "活跃项目", sub: "推进进度" },
  ];
  return `
    <nav class="rm-pillars-bar ${compact ? "is-compact" : ""}" aria-label="个人记忆三支柱导航">
      ${items.map((it) => `
        <button
          type="button"
          class="rm-pillar-btn ${activePillar === it.key ? "on" : ""}"
          data-pillar-jump="${esc(it.key)}"
          aria-current="${activePillar === it.key ? "page" : "false"}"
        >
          <span class="rm-pillar-title">${esc(it.label)}</span>
          ${compact ? (it.badge > 0 ? `<span class="rm-pillar-dot tnum">${fmtNum(it.badge)}</span>` : "") : `<span class="rm-pillar-sub">${esc(it.sub)}</span>`}
        </button>
      `).join("")}
    </nav>
  `;
}

let _knStatusSeq = 0;
let _knVaultOverviewSeq = 0;
let _knVaultOverviewAbortCtrl = null;
let _knVaultOverviewInFlight = null;
let _knVaultPageSeq = 0;
let _knVaultPageAbortCtrl = null;
let _knLoadSeq = 0;
let _knLoadAbortCtrl = null;
let _knDetailSeq = 0;
let _knDetailAbortCtrl = null;
let _knEgoSeq = 0;
let _knEvidenceSeq = 0;
let _knEvidenceAbortCtrl = null;
let _knCandSeq = 0;
let _knPrivChanSeq = 0;

function _knErrMsg(err, fallback) {
  if (err && err.detail) return String(err.detail);
  if (err && err.message) return String(err.message);
  return fallback || "请求失败";
}

async function _knFetchJson(url, opts) {
  if (typeof fetchJsonChecked === "function") {
    return fetchJsonChecked(url, opts);
  }
  if (typeof fetch !== "function") {
    const err = new Error("fetch unavailable");
    err.status = 0;
    throw err;
  }
  const res = opts ? await fetch(url, opts) : await fetch(url);
  if (!res || !res.ok) {
    let body = null;
    try { if (res && typeof res.json === "function") body = await res.json(); } catch (_) {}
    const detail = (body && typeof body === "object" && (body.detail || body.error || body.message))
      ? String(body.detail || body.error || body.message)
      : "";
    const err = new Error(detail ? `HTTP ${res ? res.status : 0}: ${detail}` : `HTTP ${res ? res.status : 0}`);
    err.status = res ? Number(res.status || 0) : 0;
    err.detail = detail;
    err.body = body;
    throw err;
  }
  return res.json();
}

async function loadKnowledgeStatusBadge() {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const seq = ++_knStatusSeq;
  try {
    const data = await _knFetchJson("/api/v1/knowledge/status");
    if (seq !== _knStatusSeq || !data || typeof data !== "object") return;
    KN_STATE.status = data;
    const stVault = KN_STATE.status && KN_STATE.status.vault;
    if (stVault && typeof stVault.configured === "boolean") {
      KN_STATE.vaultAvailable = true;
    }
    const updateTodayRail = () => {
      if (STATE.tab === "today") {
        if (typeof renderTodayRailSlot === "function") {
          renderTodayRailSlot();
        }
      }
    };
    updateTodayRail();
    if (
      stVault
      && stVault.configured
      && !KN_STATE.vaultOverview
      && STATE.tab !== "knowledge"
      && !_knVaultOverviewInFlight
      && !_knVaultOverviewAbortCtrl
    ) {
      const ok = await loadKnowledgeVaultOverview({ skipRender: STATE.tab !== "knowledge", background: true });
      if (ok && seq === _knStatusSeq) {
        updateTodayRail();
        if (STATE.tab === "knowledge") renderKnowledge();
      }
    }
  } catch (_) {}
}

async function loadKnowledgeVaultOverview(opts) {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return false;
  const options = opts || {};
  const params = new URLSearchParams();
  params.set("category", "all");
  if (KN_STATE.vaultQuery && KN_STATE.vaultQuery.trim()) params.set("q", KN_STATE.vaultQuery.trim());
  const reqKey = params.toString();

  // Never let a background / skipRender prefetch abort an in-flight load for the same query.
  if (
    _knVaultOverviewInFlight
    && _knVaultOverviewInFlight.key === reqKey
    && (options.skipRender || options.background)
  ) {
    return _knVaultOverviewInFlight.promise;
  }

  const seq = ++_knVaultOverviewSeq;
  if (_knVaultOverviewAbortCtrl) {
    try { _knVaultOverviewAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _knVaultOverviewAbortCtrl = ctrl;

  const task = (async () => {
    try {
      const data = await _knFetchJson(
        "/api/v1/knowledge/vault/overview?" + reqKey,
        ctrl ? { signal: ctrl.signal } : {},
      );
      if (seq !== _knVaultOverviewSeq) return false;
      if (!data || typeof data.configured !== "boolean") return false;
      KN_STATE.vaultAvailable = true;
      KN_STATE.vaultOverview = data;
      if (!data.active_run || Number(data.active_run.started_at || 0) !== KN_STATE.vaultStalledRunStartedAt) {
        KN_STATE.vaultStalledRunStartedAt = 0;
      }
      _knVaultPageCacheClear();
      if (data.lint) KN_STATE.vaultLintReport = data.lint;
      else if (!data.configured) KN_STATE.vaultLintReport = null;
      if (KN_STATE.status && data.context_config) KN_STATE.status.config = data.context_config;
      if (!options.skipRender && STATE.tab === "knowledge") renderKnowledge();
      if (KN_STATE.vaultReaderExpanded && KN_STATE.vaultSelectedPath) {
        loadVaultPageFull(KN_STATE.vaultSelectedPath, { force: true });
      }
      return true;
    } catch (err) {
      if (err && err.name === "AbortError") return false;
      return false;
    } finally {
      if (_knVaultOverviewAbortCtrl === ctrl) {
        _knVaultOverviewAbortCtrl = null;
      }
      if (_knVaultOverviewInFlight && _knVaultOverviewInFlight.ctrl === ctrl) {
        _knVaultOverviewInFlight = null;
      }
    }
  })();

  _knVaultOverviewInFlight = { key: reqKey, ctrl, promise: task };
  return task;
}

async function openVaultInApp(relPath, mode) {
  try {
    const reqMode = mode || "auto";
    const data = await _knFetchJson("/api/v1/knowledge/vault/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rel_path: relPath || "", mode: reqMode }),
    });
    const eff = String((data && data.mode) || reqMode);
    const lbl = eff === "reveal" ? "已在 Finder 中定位" : (eff === "obsidian" ? "已打开原文件（Obsidian）" : "已打开原文件");
    showToast(lbl);
  } catch (err) {
    showToast("打开失败：" + _knErrMsg(err, "打开失败"));
  }
}

function _knFindAnyVaultItem(ov, relPath) {
  const rp = String(relPath || "").trim();
  if (!rp) return null;
  const atlasPages = _KN_ATLAS.pages.length ? _KN_ATLAS.pages : ((ov && Array.isArray(ov.pages)) ? ov.pages : []);
  const atlasIdx = atlasPages.findIndex((p) => p && p.rel_path === rp);
  if (atlasIdx >= 0) {
    return { item: atlasPages[atlasIdx], atlasIdx, isLocalOnlyNote: false };
  }
  const allPages = _KN_ATLAS.allPages.length ? _KN_ATLAS.allPages : ((ov && Array.isArray(ov.pages)) ? ov.pages : []);
  const allHit = allPages.find((p) => p && p.rel_path === rp);
  if (allHit) {
    return { item: allHit, atlasIdx: -1, isLocalOnlyNote: false };
  }
  const localNotes = (ov && Array.isArray(ov.local_notes)) ? ov.local_notes : [];
  const noteHit = localNotes.find((n) => n && n.rel_path === rp);
  if (noteHit) {
    return { item: noteHit, atlasIdx: -1, isLocalOnlyNote: true };
  }
  return null;
}

function _knBuildWikiTitleIndex(ov) {
  const map = new Map();
  const addEntry = (item) => {
    if (!item || !item.rel_path) return;
    const rel = String(item.rel_path || "").trim();
    const disp = String(item.display_path || rel).trim();
    const slug = String(item.slug || "").trim();
    const title = String(item.title || "").trim();
    const catPlural = { concept: "concepts", map: "maps", connection: "connections" }[String(item.category || "")] || "";
    const keys = [];
    if (rel) {
      const rcf = rel.toLowerCase();
      keys.push(rcf);
      if (rcf.endsWith(".md")) keys.push(rcf.slice(0, -3));
      if (rcf.startsWith("wiki/")) {
        const short = rcf.slice(5);
        keys.push(short);
        if (short.endsWith(".md")) keys.push(short.slice(0, -3));
      }
    }
    if (disp && disp !== rel) {
      const dcf = disp.toLowerCase();
      keys.push(dcf);
      if (dcf.endsWith(".md")) keys.push(dcf.slice(0, -3));
    }
    if (catPlural && slug) keys.push(`${catPlural}/${slug.toLowerCase()}`);
    if (slug) keys.push(slug.toLowerCase());
    if (title) keys.push(title.toLowerCase());
    keys.forEach((k) => {
      if (k && !map.has(k)) map.set(k, item);
    });
  };
  const pages = _KN_ATLAS.allPages.length
    ? _KN_ATLAS.allPages
    : (_KN_ATLAS.pages.length ? _KN_ATLAS.pages : ((ov && Array.isArray(ov.pages)) ? ov.pages : []));
  pages.forEach(addEntry);
  const localNotes = (ov && Array.isArray(ov.local_notes)) ? ov.local_notes : [];
  localNotes.forEach(addEntry);
  return map;
}

function _knResolveWikiLinkTarget(rawTarget) {
  const ov = KN_STATE.vaultOverview || {};
  const clean = String(rawTarget || "").split("|")[0].split("#")[0].trim();
  if (!clean) return null;
  const idx = _knBuildWikiTitleIndex(ov);
  const low = clean.toLowerCase();
  const noExt = low.endsWith(".md") ? low.slice(0, -3) : low;
  const base = noExt.includes("/") ? noExt.split("/").pop() : noExt;
  return idx.get(low) || idx.get(noExt) || idx.get(base) || null;
}

async function loadVaultPageFull(relPath, opts) {
  const rp = String(relPath || "").trim();
  if (!rp) return null;
  const options = opts || {};
  const cached = !options.force ? _knVaultPageCacheGet(rp) : null;
  if (cached && cached.full_loaded) {
    ++_knVaultPageSeq;
    if (_knVaultPageAbortCtrl) {
      try { _knVaultPageAbortCtrl.abort(); } catch (_) {}
      _knVaultPageAbortCtrl = null;
    }
    KN_STATE.vaultPageLoading = {};
    return cached;
  }
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return null;
  const seq = ++_knVaultPageSeq;
  if (_knVaultPageAbortCtrl) {
    try { _knVaultPageAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _knVaultPageAbortCtrl = ctrl;
  KN_STATE.vaultPageLoading = { [rp]: true };
  delete KN_STATE.vaultPageError[rp];
  _knRefreshAtlasInspectorOnly();
  try {
    const qs = new URLSearchParams({ path: rp, full: "1" });
    const data = await _knFetchJson(
      "/api/v1/knowledge/vault/page?" + qs.toString(),
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (seq !== _knVaultPageSeq) return null;
    _knVaultPageCacheSet(rp, data);
    return data;
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _knVaultPageSeq) return null;
    KN_STATE.vaultPageError[rp] = _knErrMsg(err, "加载全文失败");
    return null;
  } finally {
    if (seq === _knVaultPageSeq) {
      delete KN_STATE.vaultPageLoading[rp];
      if (_knVaultPageAbortCtrl === ctrl) _knVaultPageAbortCtrl = null;
      if (STATE.tab === "knowledge") _knRefreshAtlasInspectorOnly();
    }
  }
}

function copyVaultPageForAgent(relPath) {
  const ov = KN_STATE.vaultOverview || {};
  const found = _knFindAnyVaultItem(ov, relPath);
  const pg = found && found.item;
  if (!pg) return;
  const rootPath = (ov.storage && ov.storage.path) || (ov.config && ov.config.vault_path) || "";
  const disp = pg.display_path || pg.rel_path;
  const fullPath = (!String(pg.rel_path || "").startsWith("@ext/") && rootPath)
    ? `${String(rootPath).replace(/\/+$/, "")}/${disp}`
    : disp;
  const lines = [
    `请参考我个人知识库中的这篇笔记：${pg.title}`,
    `原文件路径：${fullPath}`,
    pg.summary ? `摘要：${pg.summary}` : "",
  ].filter(Boolean);
  const text = lines.join("\n");
  if (typeof copyTextVal === "function") {
    copyTextVal(text, "已复制知识引用与路径给 Agent");
  } else if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => showToast("已复制知识引用与路径给 Agent")).catch(() => {});
  } else {
    showToast("已复制知识引用与路径给 Agent");
  }
}

function _knFormatTriggerError(data) {
  const errCode = String((data && data.error) || "").trim();
  if (errCode === "no_cli_runner_available") {
    return {
      message: "未检测到可用的本机 Agent CLI（claude / codex / gemini / agy）。可点下方按钮复制整理指令贴给你的 AI 助手，或安装任一 CLI 后自动触发。",
      canCopyPrompt: true,
    };
  }
  if (errCode === "vault_not_configured") {
    return { message: "尚未绑定本地知识库目录，请先在设置中绑定或初始化", canCopyPrompt: false };
  }
  if (errCode === "trigger_already_running") {
    return { message: "已有整理任务正在进行中", canCopyPrompt: false };
  }
  return {
    message: (data && data.summary) || errCode || "本机 CLI 执行未成功",
    canCopyPrompt: false,
  };
}

function copyVaultOrganizePrompt(explicitTargets) {
  const ov = KN_STATE.vaultOverview || {};
  const rootPath = (ov.storage && ov.storage.path) || (ov.config && ov.config.vault_path) || "";
  const pendingFiles = Array.isArray(ov.pending_vault_files) ? ov.pending_vault_files : [];
  const selected = Array.isArray(explicitTargets) && explicitTargets.length
    ? explicitTargets
    : pendingFiles.map((pf) => pf.rel_path).filter((rp) => rp && KN_STATE.vaultSelectedTargets[rp]);
  const targets = selected.length ? selected : pendingFiles.slice(0, 5).map((pf) => pf.rel_path).filter(Boolean);
  const lines = [
    `请帮我整理本地知识库（目录：${rootPath || "我的本地知识库"}）。`,
    "先阅读目录内的 AGENTS.md（如存在），严格遵循增量合并、保留原文来源引用、不修改 raw/ 原文的规则。",
    targets.length
      ? `请优先收录并编入以下待整理素材：\n${targets.map((p) => `- ${p}`).join("\n")}`
      : "请检查 Clippings/、raw/Inbox/、raw/rawmemory/ 中尚未编入 wiki/_summaries.md 的新素材并增量整理。",
    "完成后同步更新 wiki/_summaries.md、wiki/_index.md 并在 wiki/log.md 追加记录。",
  ];
  const text = lines.join("\n");
  if (typeof copyTextVal === "function") {
    copyTextVal(text, "已复制整理指令，可直接粘贴给你的 AI Agent 执行");
  } else if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => showToast("已复制整理指令，可直接粘贴给你的 AI Agent 执行")).catch(() => {});
  } else {
    showToast("已复制整理指令，可直接粘贴给你的 AI Agent 执行");
  }
}

function _knCaptureVaultSettingsDraft() {
  const draft = { ...(KN_STATE.vaultSettingsDraft || {}) };
  const setVal = (id, key) => {
    const el = document.getElementById(id);
    if (el) draft[key] = el.value;
  };
  const setChk = (id, key) => {
    const el = document.getElementById(id);
    if (el) draft[key] = Boolean(el.checked);
  };
  setVal("knVaultCfgPath", "vault_path");
  setVal("knVaultCfgExtraPaths", "extra_note_paths_text");
  setChk("knVaultCfgMcp", "mcp_recall_enabled");
  setVal("knVaultCfgMode", "trigger_mode");
  setVal("knVaultCfgOpenMode", "open_mode");
  setVal("knVaultCfgHour", "schedule_hour");
  setVal("knVaultCfgMin", "schedule_minute");
  setVal("knVaultCfgWeekday", "schedule_weekday");
  setVal("knVaultCfgIdleMin", "idle_min_items");
  setVal("knVaultCfgBudget", "daily_llm_budget");
  setVal("knVaultCfgRunner", "runner_mode");
  setChk("knCfgVoice", "include_voice_clusters");
  setChk("knCfgBrowser", "include_browser_reads");
  setChk("knCfgAiChat", "include_ai_chat");
  KN_STATE.vaultSettingsDraft = draft;
  return draft;
}

async function unbindVault() {
  if (KN_STATE.busyAction) return;
  KN_STATE.confirmUnbindVault = false;
  KN_STATE.busyAction = "vault-unbind";
  renderKnowledge();
  try {
    await _knFetchJson("/api/v1/knowledge/vault/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ vault_path: "" }),
    });
    KN_STATE.showSettings = false;
    KN_STATE.vaultShowInbox = false;
    KN_STATE.vaultShowLintDetails = false;
    KN_STATE.vaultLintReport = null;
    KN_STATE.vaultSelectedPath = "";
    KN_STATE.vaultSelectedTargets = {};
    KN_STATE.vaultSelectedRawKeys = {};
    KN_STATE.vaultTriggerModeDraft = "";
    KN_STATE.vaultSettingsDraft = null;
    KN_STATE.vaultPathDraft = "";
    KN_STATE.vaultQuery = "";
    KN_STATE.vaultStalledRunStartedAt = 0;
    _knVaultPageCacheClear();
    if (KN_STATE.status && KN_STATE.status.vault) {
      KN_STATE.status.vault = {
        ...KN_STATE.status.vault,
        configured: false,
        vault_path: "",
        page_count: 0,
        pending_vault_total: 0,
        raw_candidates_count: 0,
      };
    }
    if (KN_STATE.vaultOverview) {
      KN_STATE.vaultOverview = {
        ...KN_STATE.vaultOverview,
        configured: false,
        counts: { concepts: 0, maps: 0, connections: 0, total: 0 },
        pages: [],
        pending_vault_total: 0,
        pending_vault_files: [],
        raw_candidates: [],
      };
    }
    _knResetAtlasState();
    showToast("已解除本地知识库目录绑定（本地文件未受影响）");
    await loadKnowledgeVaultOverview();
    loadKnowledgeStatusBadge();
  } catch (err) {
    showToast("解除绑定失败：" + _knErrMsg(err, "解除绑定失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function runVaultFastLint() {
  if (KN_STATE.busyAction || _knGetActiveOrganizing(KN_STATE.vaultOverview)) return;
  _knCaptureVaultSettingsDraft();
  KN_STATE.busyAction = "trigger-lint";
  renderKnowledge();
  try {
    const data = await _knFetchJson("/api/v1/knowledge/vault/trigger", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "lint",
        trigger_source: "manual",
        dry_run: true,
      }),
    });
    const lint = data.lint || (KN_STATE.vaultOverview && KN_STATE.vaultOverview.lint) || null;
    if (lint) {
      KN_STATE.vaultLintReport = lint;
      KN_STATE.vaultShowLintDetails = true;
      const bl = Number(lint.broken_links_count || 0);
      const op = Number(lint.orphan_pages_count || 0);
      const summary = bl === 0 && op === 0
        ? "本地快速检查通过（不消耗 AI 额度）：未发现断链或未索引页面"
        : `本地快速检查完成（不消耗 AI 额度）：发现 ${fmtNum(bl)} 条断链、${fmtNum(op)} 篇未索引页`;
      showToast(summary);
    } else {
      showToast("本地快速检查完成（不消耗 AI 额度）：暂无异常");
    }
  } catch (err) {
    showToast("断链检查失败：" + _knErrMsg(err, "断链检查失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function bindOrInitVault(pathStr, isInit) {
  const clean = String(pathStr || "").trim();
  if (!clean) {
    showToast("请输入本地知识库目录路径（支持 GitHub / iCloud / Obsidian 目录）");
    return;
  }
  KN_STATE.busyAction = isInit ? "vault-init" : "vault-bind";
  renderKnowledge();
  try {
    const endpoint = isInit ? "/api/v1/knowledge/vault/init" : "/api/v1/knowledge/vault/config";
    const body = isInit ? { target_dir: clean } : { vault_path: clean };
    await _knFetchJson(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    KN_STATE.vaultPathDraft = "";
    KN_STATE.showSettings = false;
    showToast(isInit ? "已创建标准知识库结构并绑定" : "已绑定你的本地知识库目录");
    await loadKnowledgeVaultOverview();
    loadKnowledgeStatusBadge();
  } catch (err) {
    showToast("操作失败：" + _knErrMsg(err, "配置失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function stageRawCandidateToVault(opts) {
  if (KN_STATE.busyAction || KN_STATE.vaultOrganizing) return;
  const options = opts || {};
  const payload = { trigger_ingest: Boolean(options.triggerIngest) };
  if (options.voiceClusterId) payload.voice_cluster_id = options.voiceClusterId;
  else if (options.rawId) payload.raw_id = options.rawId;
  else if (options.episodeId) payload.episode_id = options.episodeId;
  else return;

  const rk = String(options.sourceKey || options.voiceClusterId || options.rawId || options.episodeId || "");
  KN_STATE.vaultLastResult = null;
  KN_STATE.vaultStalledRunStartedAt = 0;
  KN_STATE.busyAction = options.triggerIngest ? "trigger-ingest" : "vault-stage";
  KN_STATE.vaultOrganizing = {
    action: options.triggerIngest ? "ingest" : "stage",
    phase: "staging",
    phaseLabel: options.triggerIngest ? "正在写入素材并调用 Agent 整理…" : "正在写入素材到 raw/rawmemory/…",
    startedAt: Date.now(),
    targetPaths: [],
    rawKeys: rk ? [rk] : [],
    runner: "",
  };
  renderKnowledge();
  showToast(options.triggerIngest ? "正在写入素材并调用本机 Agent 整理归档…" : "正在将素材保存到本地知识库 raw/rawmemory/…");
  try {
    const data = await _knFetchJson("/api/v1/knowledge/vault/stage", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (options.triggerIngest && data.trigger) {
      const tr = data.trigger;
      const changed = (tr.files_added || []).length + (tr.files_modified || []).length;
      if (tr.ok) {
        const msg = `收录编译完成（${tr.runner || "Agent"}，改动 ${fmtNum(changed)} 个文件）`;
        KN_STATE.vaultLastResult = { ok: true, message: msg, canCopyPrompt: false, at: Date.now() };
        showToast(msg);
      } else {
        const errInfo = _knFormatTriggerError(tr);
        KN_STATE.vaultLastResult = { ok: false, message: errInfo.message, canCopyPrompt: errInfo.canCopyPrompt, at: Date.now() };
        showToast(errInfo.message);
      }
    } else {
      const dest = data.staged && data.staged.rel_path ? data.staged.rel_path : "raw/rawmemory/";
      const msg = `已存入 ${dest}，可勾选后统一整理`;
      KN_STATE.vaultLastResult = { ok: true, message: msg, at: Date.now() };
      showToast(msg);
    }
    if (rk && KN_STATE.vaultSelectedRawKeys[rk]) delete KN_STATE.vaultSelectedRawKeys[rk];
    KN_STATE.busyAction = "";
    KN_STATE.vaultOrganizing = null;
    await loadKnowledgeVaultOverview();
  } catch (err) {
    const msg = "投递失败：" + _knErrMsg(err, "投递失败");
    KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
    showToast(msg);
  } finally {
    KN_STATE.busyAction = "";
    KN_STATE.vaultOrganizing = null;
    renderKnowledge();
  }
}

async function organizeSelectedInboxItems() {
  const ov = KN_STATE.vaultOverview || {};
  if (KN_STATE.busyAction || _knGetActiveOrganizing(ov)) return;

  const pendingFiles = Array.isArray(ov.pending_vault_files) ? ov.pending_vault_files : [];
  const rawCands = Array.isArray(ov.raw_candidates) ? ov.raw_candidates : [];
  const selectedVault = pendingFiles
    .map((pf) => pf.rel_path)
    .filter((rp) => rp && KN_STATE.vaultSelectedTargets[rp]);
  const selectedRaw = rawCands.filter((rc) => {
    const k = _knRawCandidateKey(rc);
    return k && KN_STATE.vaultSelectedRawKeys[k];
  });

  if (!pendingFiles.length && !rawCands.length) return;

  // When nothing is explicitly checked: organize pending Vault items first, or top 3 Raw items if Vault inbox is empty
  let rawToStage = selectedRaw;
  let vaultTargets = selectedVault;
  if (!selectedVault.length && !selectedRaw.length && !pendingFiles.length && rawCands.length) {
    rawToStage = rawCands.slice(0, 3);
  }

  const rawKeys = rawToStage.map((rc) => _knRawCandidateKey(rc)).filter(Boolean);
  KN_STATE.vaultLastResult = null;
  KN_STATE.vaultStalledRunStartedAt = 0;
  KN_STATE.busyAction = "trigger-ingest";
  KN_STATE.vaultOrganizing = {
    action: "ingest",
    phase: rawToStage.length ? "staging" : "running",
    phaseLabel: rawToStage.length
      ? `正在写入 ${fmtNum(rawToStage.length)} 条素材到 raw/…`
      : "正在调用本机 Agent 整理归档…",
    startedAt: Date.now(),
    targetPaths: [...vaultTargets],
    rawKeys,
    runner: "",
  };
  renderKnowledge();
  showToast(rawToStage.length ? "正在写入素材并调用本机 Agent 整理归档…" : "正在调用本机 Agent 整理归档…");

  try {
    const combinedTargets = [...vaultTargets];
    for (let i = 0; i < rawToStage.length; i += 1) {
      const rc = rawToStage[i];
      if (KN_STATE.vaultOrganizing) {
        KN_STATE.vaultOrganizing.phaseLabel = `正在写入第 ${fmtNum(i + 1)}/${fmtNum(rawToStage.length)} 条素材到 raw/…`;
        renderKnowledge();
      }
      const payload = { trigger_ingest: false };
      if (rc.voice_cluster_id) payload.voice_cluster_id = rc.voice_cluster_id;
      else if (rc.raw_id) payload.raw_id = rc.raw_id;
      else if (rc.episode_id) payload.episode_id = rc.episode_id;
      else continue;

      const sData = await _knFetchJson("/api/v1/knowledge/vault/stage", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (sData.staged && sData.staged.rel_path) {
        combinedTargets.push(sData.staged.rel_path);
      }
    }

    if (KN_STATE.vaultOrganizing) {
      KN_STATE.vaultOrganizing.phase = "running";
      KN_STATE.vaultOrganizing.phaseLabel = "正在调用本机 Agent 整理归档…";
      KN_STATE.vaultOrganizing.targetPaths = [...combinedTargets];
      renderKnowledge();
    }

    const data = await _knFetchJson("/api/v1/knowledge/vault/trigger", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "ingest",
        target_paths: combinedTargets.length ? combinedTargets : null,
        trigger_source: "manual",
      }),
    });
    if (data.busy) {
      const msg = "已有整理任务正在进行中";
      KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
      showToast(msg);
    } else if (data.skipped) {
      const msg = data.reason === "daily_budget_reached" ? "今日 Agent 触发配额已用完" : "已跳过本次整理";
      KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
      showToast(msg);
    } else if (data.ok) {
      const added = (data.files_added || []).length;
      const mod = (data.files_modified || []).length;
      KN_STATE.vaultSelectedTargets = {};
      KN_STATE.vaultSelectedRawKeys = {};
      const msg = `整理完成（${data.runner || "Agent"}，+${fmtNum(added)} / ~${fmtNum(mod)} 文件）`;
      KN_STATE.vaultLastResult = { ok: true, message: msg, canCopyPrompt: false, at: Date.now() };
      showToast(msg);
    } else {
      const errInfo = _knFormatTriggerError(data);
      KN_STATE.vaultLastResult = { ok: false, message: errInfo.message, canCopyPrompt: errInfo.canCopyPrompt, at: Date.now() };
      showToast(errInfo.message);
    }
    KN_STATE.busyAction = "";
    KN_STATE.vaultOrganizing = null;
    await loadKnowledgeVaultOverview();
  } catch (err) {
    const msg = "整理失败：" + _knErrMsg(err, "触发整理失败");
    KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
    showToast(msg);
  } finally {
    KN_STATE.busyAction = "";
    KN_STATE.vaultOrganizing = null;
    renderKnowledge();
  }
}

async function runVaultAgentTrigger(action, explicitTargets) {
  if (KN_STATE.busyAction || _knGetActiveOrganizing(KN_STATE.vaultOverview)) return;
  const selected = Array.isArray(explicitTargets)
    ? explicitTargets
    : Object.keys(KN_STATE.vaultSelectedTargets || {}).filter((k) => KN_STATE.vaultSelectedTargets[k]);
  const labelMap = { ingest: "收录新素材", compile: "增量更新索引", lint: "检查断链与未索引页面" };
  const phaseMap = { ingest: "正在调用本机 Agent 整理归档…", compile: "正在刷新知识库索引…", lint: "正在检查断链与质量…" };
  KN_STATE.vaultLastResult = null;
  KN_STATE.vaultStalledRunStartedAt = 0;
  KN_STATE.busyAction = `trigger-${action}`;
  KN_STATE.vaultOrganizing = {
    action,
    phase: "running",
    phaseLabel: phaseMap[action] || "正在调用本机 Agent 执行…",
    startedAt: Date.now(),
    targetPaths: action === "ingest" ? selected : [],
    rawKeys: [],
    runner: "",
  };
  renderKnowledge();
  showToast(`正在调用本机 Agent 执行 ${labelMap[action] || action}…`);
  try {
    const data = await _knFetchJson("/api/v1/knowledge/vault/trigger", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action,
        target_paths: action === "ingest" && selected.length ? selected : null,
        trigger_source: "manual",
      }),
    });
    if (data.busy) {
      const msg = "已有整理任务正在进行中";
      KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
      showToast(msg);
    } else if (data.skipped) {
      const msg = data.reason === "daily_budget_reached" ? "今日 Agent 触发配额已用完" : "已跳过触发";
      KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
      showToast(msg);
    } else if (data.ok) {
      const added = (data.files_added || []).length;
      const mod = (data.files_modified || []).length;
      if (action === "ingest") KN_STATE.vaultSelectedTargets = {};
      const msg = action === "lint"
        ? `质量巡检完成：${data.summary || "未发现严重问题"}`
        : `${labelMap[action]} 完成（+${fmtNum(added)} / ~${fmtNum(mod)} 文件）`;
      KN_STATE.vaultLastResult = { ok: true, message: msg, canCopyPrompt: false, at: Date.now() };
      showToast(msg);
    } else if (action === "lint" && data.lint) {
      KN_STATE.vaultLintReport = data.lint;
      KN_STATE.vaultShowLintDetails = true;
      const bl = Number(data.lint.broken_links_count || 0);
      const op = Number(data.lint.orphan_pages_count || 0);
      const msg = bl === 0 && op === 0
        ? "本地快速检查通过（不消耗 AI 额度）：未发现断链或未索引页面"
        : `本地快速检查完成（不消耗 AI 额度）：发现 ${fmtNum(bl)} 条断链、${fmtNum(op)} 篇未索引页`;
      KN_STATE.vaultLastResult = { ok: true, message: msg, canCopyPrompt: false, at: Date.now() };
      showToast(msg);
    } else {
      const errInfo = _knFormatTriggerError(data);
      KN_STATE.vaultLastResult = { ok: false, message: errInfo.message, canCopyPrompt: errInfo.canCopyPrompt, at: Date.now() };
      showToast(errInfo.message);
    }
    KN_STATE.busyAction = "";
    KN_STATE.vaultOrganizing = null;
    await loadKnowledgeVaultOverview();
  } catch (err) {
    const msg = "触发失败：" + _knErrMsg(err, "触发失败");
    KN_STATE.vaultLastResult = { ok: false, message: msg, at: Date.now() };
    showToast(msg);
  } finally {
    KN_STATE.busyAction = "";
    KN_STATE.vaultOrganizing = null;
    renderKnowledge();
  }
}

async function saveVaultTriggerAndContextSettings() {
  const pathEl = document.getElementById("knVaultCfgPath");
  const extraPathsEl = document.getElementById("knVaultCfgExtraPaths");
  const modeEl = document.getElementById("knVaultCfgMode");
  const hourEl = document.getElementById("knVaultCfgHour");
  const minEl = document.getElementById("knVaultCfgMin");
  const wkEl = document.getElementById("knVaultCfgWeekday");
  const idleMinEl = document.getElementById("knVaultCfgIdleMin");
  const runnerEl = document.getElementById("knVaultCfgRunner");
  const budgetEl = document.getElementById("knVaultCfgBudget");
  const mcpEl = document.getElementById("knVaultCfgMcp");
  const openModeEl = document.getElementById("knVaultCfgOpenMode");

  const aiChatEl = document.getElementById("knCfgAiChat");
  const voiceEl = document.getElementById("knCfgVoice");
  const browserEl = document.getElementById("knCfgBrowser");

  const ov = KN_STATE.vaultOverview || {};
  const vcfg = ov.config || {};
  const ccfg = ov.context_config || {};
  const vd = KN_STATE.vaultSettingsDraft || {};

  const _numOr = (el, draftVal, cfgVal, defVal) => {
    if (el && String(el.value).trim() !== "") {
      const n = Number(el.value);
      if (Number.isFinite(n)) return n;
    }
    if (draftVal !== undefined && draftVal !== null && String(draftVal).trim() !== "") {
      const n = Number(draftVal);
      if (Number.isFinite(n)) return n;
    }
    if (cfgVal !== undefined && cfgVal !== null && Number.isFinite(Number(cfgVal))) {
      return Number(cfgVal);
    }
    return defVal;
  };
  const _boolOr = (el, draftVal, cfgVal, defVal) => {
    if (el) return Boolean(el.checked);
    if (typeof draftVal === "boolean") return draftVal;
    if (typeof cfgVal === "boolean") return cfgVal;
    return defVal;
  };

  const vaultPatch = {
    trigger_mode: modeEl ? String(modeEl.value || "manual") : String(vd.trigger_mode || vcfg.trigger_mode || "manual"),
    schedule_hour: _numOr(hourEl, vd.schedule_hour, vcfg.schedule_hour, 23),
    schedule_minute: _numOr(minEl, vd.schedule_minute, vcfg.schedule_minute, 30),
    schedule_weekday: _numOr(wkEl, vd.schedule_weekday, vcfg.schedule_weekday, 6),
    idle_min_items: _numOr(idleMinEl, vd.idle_min_items, vcfg.idle_min_items, 3),
    runner_mode: runnerEl ? String(runnerEl.value || "auto") : String(vd.runner_mode || vcfg.runner_mode || "auto"),
    daily_llm_budget: _numOr(budgetEl, vd.daily_llm_budget, vcfg.daily_llm_budget, 3),
    mcp_recall_enabled: _boolOr(mcpEl, vd.mcp_recall_enabled, vcfg.mcp_recall_enabled, true),
    open_mode: openModeEl ? String(openModeEl.value || "default") : String(vd.open_mode || vcfg.open_mode || "default"),
  };
  const isUnbinding = Boolean(pathEl && !pathEl.value.trim() && String(vcfg.vault_path || "").trim());
  if (pathEl) {
    vaultPatch.vault_path = pathEl.value.trim();
  }
  if (extraPathsEl) {
    vaultPatch.extra_note_paths = String(extraPathsEl.value || "")
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
  }
  const ctxPatch = {
    include_ai_chat: _boolOr(aiChatEl, vd.include_ai_chat, ccfg.include_ai_chat, false),
    include_voice_clusters: _boolOr(voiceEl, vd.include_voice_clusters, ccfg.include_voice_clusters, true),
    include_browser_reads: _boolOr(browserEl, vd.include_browser_reads, ccfg.include_browser_reads, true),
  };

  try {
    await Promise.all([
      _knFetchJson("/api/v1/knowledge/vault/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(vaultPatch),
      }),
      _knFetchJson("/api/v1/knowledge/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(ctxPatch),
      }),
    ]);
    KN_STATE.showSettings = false;
    KN_STATE.confirmUnbindVault = false;
    KN_STATE.vaultTriggerModeDraft = "";
    KN_STATE.vaultSettingsDraft = null;
    KN_STATE.settingsDraftPrivateEnabled = null;
    KN_STATE.settingsDraftAllowlist = null;
    KN_STATE.settingsDraftExtraKeywords = "";
    if (isUnbinding) {
      KN_STATE.vaultSelectedPath = "";
      KN_STATE.vaultSelectedTargets = {};
      KN_STATE.vaultSelectedRawKeys = {};
      KN_STATE.vaultShowInbox = false;
      KN_STATE.vaultShowLintDetails = false;
      KN_STATE.vaultLintReport = null;
      KN_STATE.vaultQuery = "";
      KN_STATE.vaultStalledRunStartedAt = 0;
      _knVaultPageCacheClear();
      if (KN_STATE.status && KN_STATE.status.vault) {
        KN_STATE.status.vault = {
          ...KN_STATE.status.vault,
          configured: false,
          vault_path: "",
          page_count: 0,
          pending_vault_total: 0,
          raw_candidates_count: 0,
        };
      }
      if (KN_STATE.vaultOverview) {
        KN_STATE.vaultOverview = {
          ...KN_STATE.vaultOverview,
          configured: false,
          counts: { concepts: 0, maps: 0, connections: 0, total: 0 },
          pages: [],
          pending_vault_total: 0,
          pending_vault_files: [],
          raw_candidates: [],
        };
      }
      _knResetAtlasState();
    }
    showToast(isUnbinding ? "已解除本地知识库目录绑定（本地文件未受影响）" : "已保存本地知识库、定时整理与采集来源设置");
    await loadKnowledgeVaultOverview();
    loadKnowledgeStatusBadge();
  } catch (err) {
    showToast("保存失败：" + _knErrMsg(err, "设置保存失败"));
  }
}

async function loadKnowledge(opts) {
  const options = opts || {};
  const seq = ++_knLoadSeq;
  if (_knLoadAbortCtrl) {
    try { _knLoadAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _knLoadAbortCtrl = ctrl;
  const sigOpts = ctrl ? { signal: ctrl.signal } : {};
  if (!options.silent) KN_STATE.loading = true;
  if (STATE.tab === "knowledge") renderKnowledge();
  try {
    const [stData, initialVaultOk] = await Promise.all([
      _knFetchJson("/api/v1/knowledge/status", sigOpts).catch((err) => {
        if (err && err.name === "AbortError") throw err;
        return null;
      }),
      loadKnowledgeVaultOverview({ skipRender: true }),
    ]);
    if (seq !== _knLoadSeq) return;
    if (stData) {
      KN_STATE.status = stData;
      const stVault = stData.vault;
      if (stVault && typeof stVault.configured === "boolean") {
        KN_STATE.vaultAvailable = true;
      }
    }
    let vaultOk = initialVaultOk;
    if (!vaultOk && _knVaultOverviewInFlight && _knVaultOverviewInFlight.promise) {
      vaultOk = await _knVaultOverviewInFlight.promise;
      if (seq !== _knLoadSeq) return;
    }
    if (vaultOk || (KN_STATE.vaultAvailable && KN_STATE.vaultOverview)) {
      KN_STATE.loaded = true;
      KN_STATE.loading = false;
      if (STATE.tab === "knowledge") renderKnowledge();
      return;
    }

    const params = new URLSearchParams({
      status: KN_STATE.statusFilter || "all",
      limit: "80",
    });
    if (KN_STATE.query && KN_STATE.query.trim()) params.set("q", KN_STATE.query.trim());
    if (STATE.project) params.set("project", STATE.project);
    if (KN_STATE.sourceFilter) params.set("source", KN_STATE.sourceFilter);
    if (KN_STATE.strengthFilter) params.set("strength", KN_STATE.strengthFilter);

    const listData = await _knFetchJson("/api/v1/knowledge/search?" + params.toString(), sigOpts).catch((err) => {
      if (err && err.name === "AbortError") throw err;
      return null;
    });
    if (seq !== _knLoadSeq) return;
    if (listData) KN_STATE.listData = listData;
    KN_STATE.loaded = true;
    KN_STATE.loading = false;

    const listItems = (KN_STATE.listData && KN_STATE.listData.items) || [];
    const wanted = options.selectCardId || KN_STATE.selectedCardId;
    if (wanted && listItems.some((x) => x.id === wanted)) {
      KN_STATE.selectedCardId = wanted;
    } else if (!wanted && listItems.length) {
      KN_STATE.selectedCardId = listItems[0].id;
    } else if (wanted && !KN_STATE.cardCache[wanted] && listItems.length) {
      KN_STATE.selectedCardId = listItems[0].id;
    }

    if (KN_STATE.selectedCardId) {
      await loadKnowledgeCardDetail(KN_STATE.selectedCardId, { force: Boolean(options.forceDetail) });
    } else {
      await loadKnowledgeCandidates();
      if (seq !== _knLoadSeq) return;
      if (STATE.tab === "knowledge") renderKnowledge();
    }
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _knLoadSeq) return;
    KN_STATE.loading = false;
    if (STATE.tab === "knowledge") renderKnowledge();
    showToast("加载知识页失败：" + String((err && err.message) || err));
  }
}

async function loadKnowledgeCandidates() {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const seq = ++_knCandSeq;
  try {
    const data = await _knFetchJson("/api/v1/knowledge/candidates?limit=24&include_drafted=false");
    if (seq !== _knCandSeq) return;
    KN_STATE.candidates = Array.isArray(data && data.items) ? data.items : [];
  } catch (_) {}
}

async function loadKnowledgePrivateChannels(force) {
  if (KN_STATE.privateChannelsLoaded && !force) return;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const seq = ++_knPrivChanSeq;
  try {
    const data = await _knFetchJson("/api/v1/knowledge/private-channels?lookback_days=14&limit=40");
    if (seq !== _knPrivChanSeq) return;
    KN_STATE.privateChannels = Array.isArray(data && data.items) ? data.items : [];
    KN_STATE.privateChannelsLoaded = true;
  } catch (_) {}
}

async function loadKnowledgeCardDetail(cardId, opts) {
  if (!cardId) return;
  const options = opts || {};
  const seq = ++_knDetailSeq;
  if (_knDetailAbortCtrl) {
    try { _knDetailAbortCtrl.abort(); } catch (_) {}
    _knDetailAbortCtrl = null;
  }
  if (!options.force && KN_STATE.cardCache[cardId]) {
    KN_STATE.selectedCardId = cardId;
    const cached = KN_STATE.cardCache[cardId];
    KN_STATE.noteDraft = cached.user_note || "";
    KN_STATE.syncToAiDraft = Boolean(cached.synced_to_ai);
    if (KN_STATE.diagramView === "ego" && !KN_STATE.egoCache[cardId]) {
      await loadKnowledgeEgo(cardId);
      if (seq !== _knDetailSeq) return;
    }
    if (STATE.tab === "knowledge") renderKnowledge();
    return;
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _knDetailAbortCtrl = ctrl;
  try {
    const data = await _knFetchJson(
      `/api/v1/knowledge/cards/${encodeURIComponent(cardId)}`,
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (seq !== _knDetailSeq) return;
    if (data && data.card) {
      KN_STATE.cardCache[cardId] = data.card;
      KN_STATE.selectedCardId = cardId;
      KN_STATE.noteDraft = data.card.user_note || "";
      KN_STATE.syncToAiDraft = Boolean(data.card.synced_to_ai);
      if (KN_STATE.diagramView === "ego") {
        await loadKnowledgeEgo(cardId, { force: true });
        if (seq !== _knDetailSeq) return;
      }
    }
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _knDetailSeq) return;
  }
  if (seq === _knDetailSeq && STATE.tab === "knowledge") renderKnowledge();
}

async function loadKnowledgeEgo(cardId, opts) {
  if (!cardId) return;
  if (!(opts && opts.force) && KN_STATE.egoCache[cardId]) return;
  const seq = ++_knEgoSeq;
  try {
    const data = await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/ego?max_per_side=4`);
    if (seq !== _knEgoSeq) return;
    KN_STATE.egoCache[cardId] = data;
  } catch (_) {}
}

async function loadKnowledgeEvidence(cardId, itemId) {
  const key = `${cardId}:${itemId}`;
  const seq = ++_knEvidenceSeq;
  if (_knEvidenceAbortCtrl) {
    try { _knEvidenceAbortCtrl.abort(); } catch (_) {}
    _knEvidenceAbortCtrl = null;
  }
  KN_STATE.selectedItemId = itemId;
  KN_STATE.inspectorMode = "evidence";
  if (STATE.tab === "knowledge") renderKnowledge();
  if (KN_STATE.evidenceCache[key]) return;
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _knEvidenceAbortCtrl = ctrl;
  try {
    const data = await _knFetchJson(
      `/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/evidence/${encodeURIComponent(itemId)}`,
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (seq !== _knEvidenceSeq) return;
    KN_STATE.evidenceCache[key] = data;
    if (KN_STATE.selectedItemId === itemId && STATE.tab === "knowledge") renderKnowledge();
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _knEvidenceSeq) return;
  }
}

async function openKnowledgeForSession(sessionId) {
  if (!sessionId) return;
  KN_STATE.busyAction = "generate";
  try {
    if (!KN_STATE.vaultAvailable || !KN_STATE.vaultOverview) {
      await loadKnowledgeVaultOverview({ skipRender: true });
    }
    if (typeof switchTab === "function") switchTab("knowledge");

    if (KN_STATE.vaultAvailable) {
      const ov = KN_STATE.vaultOverview;
      if (!ov || !ov.configured) {
        showToast("请先绑定或初始化本地知识库目录，即可将此对话投递并编入 Wiki");
        if (STATE.tab === "knowledge") renderKnowledge();
        return;
      }
      const data = await _knFetchJson("/api/v1/knowledge/vault/stage", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sessionId,
          trigger_ingest: false,
        }),
      });
      if (!data || !data.staged) throw new Error((data && data.detail) || "该会话暂无可投递内容");
      const relPath = String(data.staged.rel_path || "");
      if (relPath) KN_STATE.vaultSelectedTargets[relPath] = true;
      KN_STATE.vaultShowInbox = true;
      KN_STATE.showSettings = false;
      KN_STATE.vaultSelectedPath = "";
      const msg = data.staged.reused
        ? `该对话已在待整理队列（${relPath || "raw/rawmemory/"}），已为你勾选，可直接整理编入知识库`
        : `已将该对话投递至 ${relPath || "raw/rawmemory/"}，已为你勾选，可直接点「整理已选」编入知识库`;
      KN_STATE.vaultLastResult = { ok: true, message: msg, canCopyPrompt: false, at: Date.now() };
      showToast(msg);
      await loadKnowledgeVaultOverview();
      loadKnowledgeStatusBadge();
      return;
    }

    const data = await _knFetchJson("/api/v1/knowledge/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId, trigger_reason: "manual", use_runner: true }),
    });
    if (!data || !data.card) throw new Error((data && data.detail) || "该会话暂无可提炼内容");
    KN_STATE.cardCache[data.card.id] = data.card;
    KN_STATE.selectedCardId = data.card.id;
    KN_STATE.showCandidates = false;
    KN_STATE.inspectorMode = "guide";
    showToast("已生成重点知识图卡，点图即可勾选收纳");
    await loadKnowledge({ silent: true, selectCardId: data.card.id, forceDetail: true });
  } catch (err) {
    showToast("操作失败：" + _knErrMsg(err, "操作失败"));
  } finally {
    KN_STATE.busyAction = "";
    if (STATE.tab === "knowledge") renderKnowledge();
  }
}

async function openKnowledgeForCandidate(opts) {
  const options = opts || {};
  const payload = { trigger_reason: "manual", use_runner: true };
  if (options.voiceClusterId) payload.voice_cluster_id = options.voiceClusterId;
  else if (options.rawId) payload.raw_id = options.rawId;
  else if (options.episodeId) payload.episode_id = options.episodeId;
  else if (options.sessionId) payload.session_id = options.sessionId;
  else return;

  KN_STATE.busyAction = "generate";
  if (STATE.tab === "knowledge") renderKnowledge();
  try {
    const data = await _knFetchJson("/api/v1/knowledge/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!data || !data.card) throw new Error((data && data.detail) || "该上下文暂无足够信号");
    KN_STATE.cardCache[data.card.id] = data.card;
    KN_STATE.selectedCardId = data.card.id;
    KN_STATE.showCandidates = false;
    KN_STATE.inspectorMode = "guide";
    showToast("已生成重点知识草稿图");
    await loadKnowledge({ silent: true, selectCardId: data.card.id, forceDetail: true });
  } catch (err) {
    showToast("生成失败：" + _knErrMsg(err, "生成失败"));
  } finally {
    KN_STATE.busyAction = "";
    if (STATE.tab === "knowledge") renderKnowledge();
  }
}

async function openKnowledgeForEpisode(episodeId) {
  return openKnowledgeForCandidate({ episodeId });
}

async function triggerKnowledgeScan(reason) {
  if (KN_STATE.busyAction) return;
  KN_STATE.busyAction = "scan";
  renderKnowledge();
  showToast("正在执行本地快速筛选（不消耗 AI 额度）并合批提炼重点图…");
  try {
    const cfg = (KN_STATE.status && KN_STATE.status.config) || {};
    const batchMax = Math.max(1, Math.min(6, Number(cfg.batch_size || 4)));
    const data = await _knFetchJson("/api/v1/knowledge/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ trigger_reason: reason || "idle_timeout", use_runner: true, max_cards: batchMax }),
    });
    if (KN_STATE.status && data.budget) KN_STATE.status.budget = data.budget;
    if (data.skipped && data.reason === "disabled") {
      showToast("自动提炼已暂停，可在「收口设置」开启，或点「+ 选取上下文」手动生成");
      return;
    }
    if (data.skipped && data.reason === "daily_budget_reached") {
      showToast("今日 AI 提炼次数已达上限，可在「收口设置」调整每日配额");
      return;
    }
    if (data.skipped && data.reason === "draft_cap_reached") {
      showToast("待收口草稿已达上限，先收纳或忽略几张再扫描");
      return;
    }
    const createdCnt = (data.created || []).length;
    const updatedCnt = (data.updated || []).length;
    if (createdCnt || updatedCnt) {
      if (data.mode === "batched_ai" && Number(data.llm_calls || 0) > 0) {
        showToast(
          `单次合批提炼完成（仅耗 ${fmtNum(data.llm_calls)} 次调用）：新生成 ${fmtNum(createdCnt)} 张知识图卡${updatedCnt ? `，更新 ${fmtNum(updatedCnt)} 张` : ""}`,
        );
      } else {
        showToast(`已收口 ${fmtNum(createdCnt)} 张新草稿${updatedCnt ? `，增量更新 ${fmtNum(updatedCnt)} 张` : ""}`);
      }
      const firstId = (data.created && data.created[0]) || (data.updated && data.updated[0]) || KN_STATE.selectedCardId;
      await loadKnowledge({ silent: true, selectCardId: firstId, forceDetail: true });
    } else {
      await loadKnowledgeCandidates();
      showToast("暂无新的静默收口上下文，可在下方手动挑选生成");
      KN_STATE.showCandidates = true;
    }
  } catch (err) {
    showToast("扫描失败：" + _knErrMsg(err, "扫描失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function toggleKnowledgeItemState(cardId, itemId) {
  const card = KN_STATE.cardCache[cardId];
  if (!card || card.status !== "draft") return;
  const item = (card.items || []).find((x) => x.id === itemId);
  if (!item) return;
  const nextState = item.state === "accepted" ? "dismissed" : "accepted";
  item.state = nextState;
  card.accepted_count = (card.items || []).filter((x) => x.state === "accepted").length;
  renderKnowledge();
  try {
    const data = await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/items`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_states: { [itemId]: nextState } }),
    });
    if (data && data.card) KN_STATE.cardCache[cardId] = data.card;
  } catch (_) {}
}

async function bulkSelectKnowledgeItems(cardId, mode) {
  const card = KN_STATE.cardCache[cardId];
  if (!card || card.status !== "draft") return;
  const patch = {};
  (card.items || []).forEach((it) => {
    const st = mode === "smart"
      ? (it.default_selected ? "accepted" : "pending")
      : (mode === "all" ? "accepted" : "dismissed");
    it.state = st;
    patch[it.id] = st;
  });
  card.accepted_count = (card.items || []).filter((x) => x.state === "accepted").length;
  renderKnowledge();
  try {
    const data = await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/items`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_states: patch }),
    });
    if (data && data.card) KN_STATE.cardCache[cardId] = data.card;
  } catch (_) {}
}

async function archiveActiveKnowledgeCard(cardId) {
  const card = KN_STATE.cardCache[cardId];
  if (!card || KN_STATE.busyAction) return;
  const acceptedIds = (card.items || []).filter((x) => x.state === "accepted").map((x) => x.id);
  const dismissedIds = (card.items || []).filter((x) => x.state !== "accepted").map((x) => x.id);
  if (!acceptedIds.length) {
    showToast("请至少勾选 1 条认可的重点后再收纳");
    return;
  }
  KN_STATE.busyAction = "archive";
  renderKnowledge();
  try {
    const data = await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/archive`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        accepted_item_ids: acceptedIds,
        dismissed_item_ids: dismissedIds,
        user_note: KN_STATE.noteDraft,
        sync_to_ai: Boolean(KN_STATE.syncToAiDraft),
      }),
    });
    if (data && data.card) {
      KN_STATE.cardCache[cardId] = data.card;
      delete KN_STATE.egoCache[cardId];
      KN_STATE.inspectorMode = "markdown";
    }
    const mdInfo = data.markdown || {};
    showToast(
      mdInfo.git_committed
        ? "已收纳生成重点图，并自动归档至本地 Markdown + Git"
        : "已收纳生成重点图，并保存独立 Markdown 档案",
    );
    await loadKnowledge({ silent: true, selectCardId: cardId, forceDetail: true });
    loadKnowledgeStatusBadge();
  } catch (err) {
    showToast("收纳失败：" + _knErrMsg(err, "收纳失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function resynthesizeActiveKnowledgeCard(cardId) {
  if (!cardId || KN_STATE.busyAction) return;
  KN_STATE.busyAction = "resynth";
  renderKnowledge();
  showToast("正在调用本机 AI 重新提炼这张图卡…");
  try {
    const data = await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/resynthesize`, {
      method: "POST",
    });
    if (!data || !data.card) throw new Error((data && data.detail) || "重新提炼失败");
    KN_STATE.cardCache[cardId] = data.card;
    showToast(`已由 ${data.card.extractor || "AI"} 重新提炼为清晰重点图`);
    await loadKnowledge({ silent: true, selectCardId: cardId, forceDetail: true });
  } catch (err) {
    showToast("重新提炼失败：" + _knErrMsg(err, "重新提炼失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function reopenActiveKnowledgeCard(cardId) {
  if (!cardId || KN_STATE.busyAction) return;
  KN_STATE.busyAction = "reopen";
  renderKnowledge();
  try {
    const data = await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}/reopen`, {
      method: "POST",
    });
    if (data && data.card) KN_STATE.cardCache[cardId] = data.card;
    showToast("已切回草稿态，可重新调整勾选");
    await loadKnowledge({ silent: true, selectCardId: cardId, forceDetail: true });
  } catch (err) {
    showToast("操作失败：" + _knErrMsg(err, "切换失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function dismissActiveKnowledgeCard(cardId) {
  if (!cardId || KN_STATE.busyAction) return;
  KN_STATE.busyAction = "dismiss";
  renderKnowledge();
  try {
    await _knFetchJson(`/api/v1/knowledge/cards/${encodeURIComponent(cardId)}`, {
      method: "DELETE",
    });
    delete KN_STATE.cardCache[cardId];
    delete KN_STATE.egoCache[cardId];
    KN_STATE.selectedCardId = null;
    showToast("已忽略该草稿");
    await loadKnowledge({ silent: true });
    loadKnowledgeStatusBadge();
  } catch (err) {
    showToast("操作失败：" + _knErrMsg(err, "忽略失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function clearAllKnowledgeDrafts() {
  if (KN_STATE.busyAction) return;
  KN_STATE.busyAction = "clear-drafts";
  KN_STATE.confirmClearDrafts = false;
  renderKnowledge();
  try {
    const data = await _knFetchJson("/api/v1/knowledge/prune-drafts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ drop_all_drafts: true }),
    });
    KN_STATE.cardCache = {};
    KN_STATE.egoCache = {};
    KN_STATE.selectedCardId = null;
    KN_STATE.showSettings = false;
    showToast(`已清空 ${fmtNum((data && data.removed_count) || 0)} 张待收口草稿（已收纳图卡不受影响）`);
    await loadKnowledge({ silent: true });
    loadKnowledgeStatusBadge();
  } catch (err) {
    showToast("清空失败：" + _knErrMsg(err, "清空失败"));
  } finally {
    KN_STATE.busyAction = "";
    renderKnowledge();
  }
}

async function saveKnowledgeSettingsForm() {
  const enabledEl = document.getElementById("knCfgEnabled");
  const idleEl = document.getElementById("knCfgIdle");
  const hourEl = document.getElementById("knCfgHour");
  const minEl = document.getElementById("knCfgMin");
  const budgetEl = document.getElementById("knCfgDailyBudget");
  const batchEl = document.getElementById("knCfgBatchSize");
  const aiChatEl = document.getElementById("knCfgAiChat");
  const voiceEl = document.getElementById("knCfgVoice");
  const browserEl = document.getElementById("knCfgBrowser");
  const gitEl = document.getElementById("knCfgGit");
  const runnerEl = document.getElementById("knCfgRunner");

  const patch = {
    enabled: enabledEl ? Boolean(enabledEl.checked) : true,
    idle_minutes: idleEl ? Number(idleEl.value || 20) : 20,
    nightly_hour: hourEl ? Number(hourEl.value || 23) : 23,
    nightly_minute: minEl ? Number(minEl.value || 30) : 30,
    daily_llm_budget: budgetEl ? Number(budgetEl.value || 4) : 4,
    batch_size: batchEl ? Number(batchEl.value || 4) : 4,
    include_ai_chat: aiChatEl ? Boolean(aiChatEl.checked) : true,
    include_voice_clusters: voiceEl ? Boolean(voiceEl.checked) : true,
    include_browser_reads: browserEl ? Boolean(browserEl.checked) : true,
    git_auto_commit: gitEl ? Boolean(gitEl.checked) : true,
    runner_mode: runnerEl ? String(runnerEl.value || "auto") : "auto",
  };
  try {
    const data = await _knFetchJson("/api/v1/knowledge/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (KN_STATE.status && data && data.config) KN_STATE.status.config = data.config;
    KN_STATE.showSettings = false;
    KN_STATE.settingsDraftPrivateEnabled = null;
    KN_STATE.settingsDraftAllowlist = null;
    KN_STATE.settingsDraftExtraKeywords = "";
    showToast("已保存自动收口、合批配额与输入渠道设置");
    await loadKnowledgeStatusBadge();
    if (KN_STATE.showCandidates) await loadKnowledgeCandidates();
    renderKnowledge();
  } catch (err) {
    showToast("保存设置失败：" + _knErrMsg(err, "保存失败"));
  }
}

function _knRenderOverlayDrawerHtml(card) {
  if (!card) return "";

  if (KN_STATE.inspectorMode === "evidence" && KN_STATE.selectedItemId) {
    const item = (card.items || []).find((x) => x.id === KN_STATE.selectedItemId);
    const evKey = `${card.id}:${KN_STATE.selectedItemId}`;
    const ev = KN_STATE.evidenceCache[evKey] || null;
    const records = (ev && Array.isArray(ev.records)) ? ev.records : [];
    return `
      <section class="kn-inspector is-drawer" aria-label="原始来源溯源">
        <div class="kn-insp-head">
          <div class="kn-insp-title-row">
            <span class="kn-pill-tag">${esc((item && item.source_label) || "原始溯源")}</span>
            <strong>${esc((item && item.title) || "原话摘录")}</strong>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="close-inspector">收起</button>
        </div>
        <div class="kn-insp-body">
          ${item && item.detail ? `
            <div class="kn-ev-card is-detail">
              <div class="kn-ev-meta">补充细节与出处</div>
              <div class="kn-ev-text md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(item.detail, { compact: true, enableWikiLinks: true }) : esc(item.detail)}</div>
            </div>
          ` : ""}
          ${records.length ? records.map((r) => `
            <div class="kn-ev-card">
              <div class="kn-ev-meta">${esc(r.source_label || r.source)}${r.actor ? ` · ${esc(_knActorLabel(r.actor))}` : ""} · ${esc(r.date || "")} ${esc(r.time || "")}</div>
              <div class="kn-ev-text md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(r.body_text || r.title || "", { compact: true, enableWikiLinks: true }) : esc(r.body_text || r.title || "")}</div>
            </div>
          `).join("") : `
            <div class="kn-ev-card">
              <div class="kn-ev-meta">${esc((item && item.source_label) || "摘录")}</div>
              <div class="kn-ev-text md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown((item && item.evidence_quote) || "正在读取原始上下文…", { compact: true, enableWikiLinks: true }) : esc((item && item.evidence_quote) || "正在读取原始上下文…")}</div>
            </div>
          `}
        </div>
      </section>
    `;
  }

  if (KN_STATE.inspectorMode === "evolution" && KN_STATE.selectedPeerId) {
    const lk = (card.links || []).find((x) => x.peer_card_id === KN_STATE.selectedPeerId);
    if (lk) {
      const olderDate = lk.is_peer_older ? lk.peer_date : card.date;
      const newerDate = lk.is_peer_older ? card.date : lk.peer_date;
      return `
        <section class="kn-inspector is-drawer" aria-label="跨上下文观点演进对比">
          <div class="kn-insp-head">
            <div class="kn-insp-title-row">
              <span class="kn-pill-tag ${lk.strength === "strong" ? "is-accent" : ""}">${lk.strength === "strong" ? "强关联" : "弱关联"} · ${esc(lk.relation_label)}</span>
              <strong>${esc(lk.peer_title)}</strong>
            </div>
            <div class="kn-insp-acts">
              <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-kn-action="jump-peer-ego" data-peer-id="${esc(lk.peer_card_id)}">以此为中心继续跳 →</button>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="open-peer-card" data-peer-id="${esc(lk.peer_card_id)}">打开该图卡</button>
              <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="close-inspector">收起</button>
            </div>
          </div>
          <div class="kn-insp-body">
            <div class="kn-evo-grid">
              <div class="kn-evo-col">
                <div class="kn-evo-lbl">当时观点（${esc(olderDate || "")}）</div>
                <div class="kn-evo-txt md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(lk.before_summary || lk.peer_conclusion || "—", { compact: true, enableWikiLinks: true }) : esc(lk.before_summary || lk.peer_conclusion || "—")}</div>
              </div>
              <div class="kn-evo-col is-new">
                <div class="kn-evo-lbl">演进后结论（${esc(newerDate || "")}）</div>
                <div class="kn-evo-txt md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(lk.after_summary || card.conclusion || "—", { compact: true, enableWikiLinks: true }) : esc(lk.after_summary || card.conclusion || "—")}</div>
              </div>
            </div>
            ${lk.explanation ? `<div class="kn-insp-foot">关联依据：${esc(lk.explanation)}</div>` : ""}
          </div>
        </section>
      `;
    }
  }

  if (KN_STATE.inspectorMode === "markdown") {
    const mdMode = KN_STATE.markdownDrawerMode === "raw" ? "raw" : "preview";
    const mdRaw = card.markdown_preview || "";
    return `
      <section class="kn-inspector is-drawer" aria-label="本地独立 Markdown 档案">
        <div class="kn-insp-head">
          <div class="kn-insp-title-row">
            <span class="kn-pill-tag">独立本地档案</span>
            <strong class="mono">${esc(card.markdown_path || "收纳后自动生成 .md 档案")}</strong>
            ${card.markdown_conflict ? `<span class="chip amber">已保留你在外部编辑器的修改</span>` : ""}
          </div>
          <div class="kn-insp-acts">
            ${mdRaw ? `
              <div class="md-seg md-editor-seg" role="tablist" aria-label="Markdown 视图切换">
                <button type="button" class="md-seg-btn ${mdMode !== "raw" ? "on" : ""}" role="tab" aria-selected="${mdMode !== "raw" ? "true" : "false"}" data-kn-action="set-md-drawer-mode" data-mode="preview">预览</button>
                <button type="button" class="md-seg-btn ${mdMode === "raw" ? "on" : ""}" role="tab" aria-selected="${mdMode === "raw" ? "true" : "false"}" data-kn-action="set-md-drawer-mode" data-mode="raw">原文</button>
              </div>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="copy-markdown">复制 Markdown</button>
            ` : ""}
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="close-inspector">收起</button>
          </div>
        </div>
        <div class="kn-insp-body">
          ${mdRaw
            ? (mdMode === "raw"
                ? `<pre class="kn-md-pre">${esc(mdRaw)}</pre>`
                : `<div class="kn-md-rendered md-prose">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(mdRaw, { enableWikiLinks: true }) : `<pre class="kn-md-pre">${esc(mdRaw)}</pre>`}</div>`)
            : `<pre class="kn-md-pre">点击「收纳并生成纯净重点图」后，将自动落盘一份干净的独立 Markdown 文件，并支持 Git 自动留历史版本。</pre>`}
        </div>
      </section>
    `;
  }

  return "";
}

function _knRenderQuietFooterHtml(card) {
  if (!card) return "";
  const strongLinks = (card.links || []).filter((l) => l.strength === "strong");
  const weakLinks = (card.links || []).filter((l) => l.strength === "weak");
  if (!strongLinks.length && !weakLinks.length) {
    return `
      <section class="kn-inspector is-quiet">
        <div class="kn-insp-quiet-txt">
          ${card.status === "draft"
            ? "提示：点左侧勾选框切换保留/去噪，点节点正文查看原话出处（键盘 ↑/↓ 移动、Space 切换、⌘Enter 一键收纳）。"
            : "已收纳纯净图卡。点击图中任意节点可浮层查看原话出处，或点右上角导出高清 PNG / SVG。"}
        </div>
      </section>
    `;
  }

  return `
    <section class="kn-inspector is-quiet" aria-label="知识库关联条">
      <div class="kn-link-strip">
        <span class="kn-link-strip-lbl">关联演化：</span>
        ${strongLinks.slice(0, 3).map((lk) => `
          <button type="button" class="kn-link-chip is-strong" data-kn-action="click-link" data-peer-id="${esc(lk.peer_card_id)}">
            <span>● ${esc(lk.relation_label)}</span>
            <span>${esc(lk.peer_title)}</span>
          </button>
        `).join("")}
        ${weakLinks.slice(0, 2).map((lk) => `
          <button type="button" class="kn-link-chip is-weak" data-kn-action="click-link" data-peer-id="${esc(lk.peer_card_id)}">
            <span>○ ${esc(lk.relation_label)}</span>
            <span>${esc(lk.peer_title)}</span>
          </button>
        `).join("")}
      </div>
    </section>
  `;
}

function _knAtlasShortTitle(raw) {
  const s = String(raw || "").split("（")[0].replace(/\s*\([^)]*\)$/, "").trim();
  return s.length > 20 ? `${s.slice(0, 19)}…` : s;
}

function _knAtlasDisambiguateShortTitles(pages) {
  const groups = new Map();
  pages.forEach((p, i) => {
    const key = String(p._short || "").trim();
    if (!key) return;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(i);
  });
  const catSuffix = { map: "主题", connection: "关联", concept: "概念" };
  const rawFolderOf = (relPath) => {
    const parts = String(relPath || "").split("/").filter(Boolean);
    return parts.length >= 2 ? parts[parts.length - 2] : "";
  };
  const prettyFolderOf = (relPath) => {
    const parent = rawFolderOf(relPath);
    if (!parent) return "";
    if (parent === "maps") return "主题";
    if (parent === "connections") return "关联";
    if (parent === "concepts") return "概念";
    return parent;
  };
  groups.forEach((idxs, baseShort) => {
    if (idxs.length <= 1) return;
    const baseStem = baseShort.replace(/…+$/, "").trim();
    const catQuals = idxs.map((i) => {
      const p = pages[i];
      return catSuffix[p.category] || prettyFolderOf(p.rel_path) || p.category_label || "";
    });
    if (catQuals.every(Boolean) && new Set(catQuals).size === idxs.length) {
      idxs.forEach((i, k) => {
        pages[i]._short = `${baseStem} · ${catQuals[k]}`;
      });
      return;
    }
    const folderQuals = idxs.map((i) => rawFolderOf(pages[i].rel_path));
    if (folderQuals.every(Boolean) && new Set(folderQuals).size === idxs.length) {
      idxs.forEach((i, k) => {
        pages[i]._short = `${baseStem} · ${folderQuals[k]}`;
      });
      return;
    }
    const fullTitles = idxs.map((i) => String(pages[i].title || "").split("（")[0].replace(/\s*\([^)]*\)$/, "").trim());
    let prefLen = 0;
    const minLen = Math.min(...fullTitles.map((t) => t.length));
    while (prefLen < minLen && fullTitles.every((t) => t[prefLen] === fullTitles[0][prefLen])) {
      prefLen += 1;
    }
    const used = new Set();
    idxs.forEach((i, k) => {
      const tail = fullTitles[k].slice(prefLen).replace(/^[\s→\-–—:：/·]+/, "").trim();
      const rawFolder = folderQuals[k];
      let qual = "";
      if (tail) {
        qual = tail.length > 8 ? `${tail.slice(0, 7).trim()}…` : tail;
      } else if (rawFolder) {
        qual = rawFolder;
      } else {
        qual = String(k + 1);
      }
      let cand = `${baseStem} · ${qual}`;
      if (used.has(cand)) cand = `${baseStem} · ${rawFolder || qual} #${k + 1}`;
      used.add(cand);
      pages[i]._short = cand;
    });
  });
}

function _knAtlasPalette() {
  const cs = typeof getComputedStyle === "function" ? getComputedStyle(document.documentElement) : null;
  const getVar = (name, fb) => {
    const v = cs ? cs.getPropertyValue(name).trim() : "";
    return v || fb;
  };
  const isDark = (() => {
    const attr = document.documentElement ? document.documentElement.getAttribute("data-theme") : "";
    if (attr === "dark") return true;
    if (attr === "light") return false;
    return Boolean(typeof window !== "undefined" && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  })();
  const bg = getVar("--md-sys-color-surface-base", isDark ? "rgb(19, 19, 20)" : "rgb(244, 244, 245)");
  const fg = getVar("--md-sys-color-on-surface", isDark ? "rgb(227, 227, 227)" : "rgb(31, 31, 31)");
  const muted = getVar("--md-sys-color-on-surface-muted", isDark ? "rgb(142, 145, 143)" : "rgb(116, 119, 117)");
  const accent = getVar("--md-sys-color-warn", isDark ? "rgb(217, 160, 91)" : "rgb(154, 91, 19)");
  return {
    isDark,
    bg,
    fg,
    muted,
    accent,
    nodeConcept: isDark ? "rgb(122, 128, 140)" : "rgb(138, 142, 150)",
    nodeHub: fg,
    edgeBase: isDark ? "rgba(255, 255, 255, 0.085)" : "rgba(0, 0, 0, 0.09)",
    edgeHub: isDark ? "rgba(255, 255, 255, 0.145)" : "rgba(0, 0, 0, 0.16)",
    edgeLit: isDark ? "rgba(246, 200, 115, 0.85)" : "rgba(154, 91, 19, 0.84)",
    edgePeerLit: isDark ? "rgba(227, 227, 227, 0.72)" : "rgba(31, 31, 31, 0.65)",
  };
}

function _knAtlasResolveEdges(pages, rawEdges) {
  if (Array.isArray(rawEdges) && rawEdges.length) {
    return rawEdges.filter((e) => Array.isArray(e) && e.length === 2 && e[0] >= 0 && e[1] >= 0 && e[0] < pages.length && e[1] < pages.length);
  }
  const slugMap = {};
  pages.forEach((p, idx) => {
    const plural = p.category === "concept" ? "concepts" : (p.category === "map" ? "maps" : (p.category === "connection" ? "connections" : ""));
    const sl = String(p.slug || "").toLowerCase();
    if (plural && sl) slugMap[`${plural}/${sl}`] = idx;
    if (sl && slugMap[sl] === undefined) slugMap[sl] = idx;
  });
  const seen = new Set();
  const edges = [];
  pages.forEach((p, idx) => {
    (p.links || []).forEach((lkRaw) => {
      const lk = String(lkRaw || "").split("|")[0].split("#")[0].trim().toLowerCase();
      if (!lk) return;
      let tgt = slugMap[lk];
      if (tgt === undefined && lk.includes("/")) tgt = slugMap[lk.split("/").pop()];
      if (tgt !== undefined && tgt !== idx) {
        const a = Math.min(idx, tgt);
        const b = Math.max(idx, tgt);
        const key = `${a}:${b}`;
        if (!seen.has(key)) {
          seen.add(key);
          edges.push([a, b]);
        }
      }
    });
  });
  return edges;
}

function _knAtlasStepPhysics(damping) {
  const nodes = _KN_ATLAS.nodes;
  const pages = _KN_ATLAS.pages;
  const edges = _KN_ATLAS.edges;
  const nLen = nodes.length;
  for (let i = 0; i < nLen; i += 1) {
    const a = nodes[i];
    const pa = pages[i];
    a.vx += -a.x * 0.0085;
    a.vy += -a.y * 0.0135;
    for (let j = i + 1; j < nLen; j += 1) {
      const b = nodes[j];
      const pb = pages[j];
      const dx = a.x - b.x;
      const dy = a.y - b.y;
      const d2 = dx * dx + dy * dy + 24;
      const d = Math.sqrt(d2);
      const degFactor = Math.sqrt(((pa._deg || 0) + 2) * ((pb._deg || 0) + 2));
      const mapSpread = pa.category === "map" && pb.category === "map" ? 1.85 : 1.0;
      const rep = (2450 * degFactor * mapSpread) / d2;
      const minSep = pa.category === "map" || pb.category === "map" ? 64 : 40;
      const coll = d < minSep ? (minSep - d) * 0.14 : 0;
      const f = rep + coll;
      const fx = (dx / d) * f;
      const fy = (dy / d) * f;
      a.vx += fx;
      a.vy += fy;
      b.vx -= fx;
      b.vy -= fy;
    }
  }
  for (let k = 0; k < edges.length; k += 1) {
    const ia = edges[k][0];
    const ib = edges[k][1];
    const a = nodes[ia];
    const b = nodes[ib];
    const pa = pages[ia];
    const pb = pages[ib];
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const d = Math.sqrt(dx * dx + dy * dy) || 1;
    const ideal = pa.category === "map" || pb.category === "map" ? 126 : 105;
    const strength = (pa._deg || 0) > 12 && (pb._deg || 0) > 12 ? 0.008 : 0.014;
    const f = (d - ideal) * strength;
    const fx = (dx / d) * f;
    const fy = (dy / d) * f;
    a.vx += fx;
    a.vy += fy;
    b.vx -= fx;
    b.vy -= fy;
  }
  for (let i = 0; i < nLen; i += 1) {
    if (i === _KN_ATLAS.dragIdx) continue;
    const a = nodes[i];
    a.vx *= damping;
    a.vy *= damping;
    a.x += Math.max(-16, Math.min(16, a.vx));
    a.y += Math.max(-16, Math.min(16, a.vy));
  }
}

function _knAtlasFitAll(canvas, immediate) {
  _KN_ATLAS.settleFocus = null;
  if (!_KN_ATLAS.nodes.length) return;
  const rect = canvas && canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { width: 1080, height: 660 };
  const w = rect.width > 40 ? rect.width : 1080;
  const h = rect.height > 40 ? rect.height : 660;
  const stageEl = canvas && canvas.closest ? canvas.closest(".kn-atlas-stage") : null;
  const hudEl = stageEl ? stageEl.querySelector(".kn-atlas-title-hud") : null;
  const dockEl = stageEl ? stageEl.querySelector(".kn-atlas-dock-wrap") : null;
  const hudH = hudEl && hudEl.getBoundingClientRect ? hudEl.getBoundingClientRect().height : 0;
  const dockH = dockEl && dockEl.getBoundingClientRect ? dockEl.getBoundingClientRect().height : 0;
  const topInset = Math.max(72, Math.ceil(hudH + 34));
  const bottomInset = Math.max(76, Math.ceil(dockH + 34));
  const availH = Math.max(200, h - topInset - bottomInset);
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  _KN_ATLAS.nodes.forEach((n) => {
    if (n.x < minX) minX = n.x;
    if (n.x > maxX) maxX = n.x;
    if (n.y < minY) minY = n.y;
    if (n.y > maxY) maxY = n.y;
  });
  const sx = w / Math.max(360, maxX - minX + 380);
  const sy = availH / Math.max(280, maxY - minY + 120);
  const s = Math.max(0.45, Math.min(1.18, Math.min(sx, sy)));
  _KN_ATLAS.targetScale = s;
  _KN_ATLAS.targetPanX = -((minX + maxX) / 2) * s;
  _KN_ATLAS.targetPanY = -((minY + maxY) / 2) * s + (topInset - bottomInset) / 2;
  if (immediate) {
    _KN_ATLAS.scale = s;
    _KN_ATLAS.panX = _KN_ATLAS.targetPanX;
    _KN_ATLAS.panY = _KN_ATLAS.targetPanY;
  } else {
    _knAtlasStartLoop();
  }
}

function _knAtlasFlyTo(idx) {
  const n = _KN_ATLAS.nodes[idx];
  if (!n) return;
  const canvas = document.getElementById("knAtlasCanvas");
  const rect = canvas && canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { width: 1080 };
  const w = rect.width > 40 ? rect.width : 1080;
  const inspEl = document.querySelector("#knAtlasInspectorSlot .kn-atlas-inspector");
  const preview = inspEl?.getBoundingClientRect?.();
  const inspW = preview?.width || 0;
  let offset = 0;
  let offsetY = 0;
  if (inspW > w * 0.75 && preview.height > 0 && rect.height > 0) {
    // On narrow screens the preview sits above the bottom controls. Aim
    // between its top and the title, not at the covered canvas midpoint.
    const header = canvas.closest(".kn-atlas-stage")?.querySelector(".kn-atlas-title-hud");
    const top = Math.max(0, (header?.getBoundingClientRect().bottom || rect.top) - rect.top);
    const bottom = Math.max(top, preview.top - rect.top);
    offsetY = Math.round((top + bottom - rect.height) / 2);
  } else if (w > 540) {
    const effectiveInspW = inspW > 0 ? inspW + 20 : (w > 960 ? 380 : 336);
    offset = -Math.round(Math.min(effectiveInspW / 2, w * 0.34));
  }
  _KN_ATLAS.targetScale = Math.max(1.22, Math.min(1.55, _KN_ATLAS.targetScale < 1.15 ? 1.32 : _KN_ATLAS.targetScale));
  _KN_ATLAS.settleFocus = _KN_ATLAS.remainingSettleIters > 0 ? { idx, offset, offsetY } : null;
  _KN_ATLAS.targetPanX = -n.x * _KN_ATLAS.targetScale + offset;
  _KN_ATLAS.targetPanY = -n.y * _KN_ATLAS.targetScale + offsetY;
  _knAtlasStartLoop();
}

function _knAtlasNowMs() {
  return typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now();
}

function _knAtlasCenterNodes() {
  if (!_KN_ATLAS.nodes.length) return;
  let mx = 0;
  let my = 0;
  _KN_ATLAS.nodes.forEach((n) => { mx += n.x; my += n.y; });
  mx /= _KN_ATLAS.nodes.length;
  my /= _KN_ATLAS.nodes.length;
  _KN_ATLAS.nodes.forEach((n) => {
    n.x -= mx;
    n.y -= my;
    n.vx = 0;
    n.vy = 0;
  });
}

function _knAtlasSyncData(ov) {
  const pages = Array.isArray(ov && ov.pages) ? ov.pages : [];
  const rawEdges = (ov && ov.graph && Array.isArray(ov.graph.edges)) ? ov.graph.edges : [];
  const allEdges = _knAtlasResolveEdges(pages, rawEdges);
  const vPath = (ov && ov.storage && ov.storage.path) || (ov && ov.config && ov.config.vault_path) || "";
  const isTruncatedInput = pages.length > _KN_ATLAS_MAX_NODES;
  const focusedRel = isTruncatedInput ? String(KN_STATE.vaultSelectedPath || "").trim() : "";
  // Selection is a view concern. Rebuild only if the new focus lies outside
  // the current slice or the actual graph data changed, even at equal counts.
  const dataKey = JSON.stringify([vPath, pages.map((p) => [
    p.rel_path, p.category, p.title, p.mtime_ms, p.privacy_tier,
  ]), allEdges]);
  const expectedVisibleLen = Math.min(pages.length, _KN_ATLAS_MAX_NODES);
  if (_KN_ATLAS.dataKey === dataKey && _KN_ATLAS.nodes.length === expectedVisibleLen &&
      (!focusedRel || _KN_ATLAS.pages.some((p) => p.rel_path === focusedRel) ||
       !pages.some((p) => p.rel_path === focusedRel))) {
    return false;
  }

  const allNeighbors = pages.map(() => []);
  allEdges.forEach((e) => {
    allNeighbors[e[0]].push(e[1]);
    allNeighbors[e[1]].push(e[0]);
  });
  const allEnriched = pages.map((p, idx) => ({
    ...p,
    _idx: idx,
    _short: _knAtlasShortTitle(p.title),
    _deg: allNeighbors[idx].length,
  }));
  _knAtlasDisambiguateShortTitles(allEnriched);

  let visibleOrigIndices = allEnriched.map((_p, i) => i);
  if (allEnriched.length > _KN_ATLAS_MAX_NODES) {
    const focusOrigIdx = focusedRel
      ? allEnriched.findIndex((p) => p && p.rel_path === focusedRel)
      : -1;
    const focusNbSet = new Set(focusOrigIdx >= 0 ? (allNeighbors[focusOrigIdx] || []) : []);
    const rankedIndices = allEnriched.map((_p, i) => i).sort((ia, ib) => {
      if (ia === focusOrigIdx) return -1;
      if (ib === focusOrigIdx) return 1;
      const aNear = focusNbSet.has(ia);
      const bNear = focusNbSet.has(ib);
      if (aNear !== bNear) return aNear ? -1 : 1;
      const pa = allEnriched[ia];
      const pb = allEnriched[ib];
      const aHubScore = (pa._deg || 0) + (pa.category === "map" ? 1000 : 0);
      const bHubScore = (pb._deg || 0) + (pb.category === "map" ? 1000 : 0);
      if (aHubScore !== bHubScore) return bHubScore - aHubScore;
      if ((pa._deg || 0) !== (pb._deg || 0)) return (pb._deg || 0) - (pa._deg || 0);
      return ia - ib;
    });
    visibleOrigIndices = rankedIndices.slice(0, _KN_ATLAS_MAX_NODES).sort((a, b) => a - b);
  }

  const oldToNew = new Map();
  const visiblePages = visibleOrigIndices.map((origIdx, newIdx) => {
    oldToNew.set(origIdx, newIdx);
    return { ...allEnriched[origIdx], _idx: newIdx };
  });
  const visibleEdges = [];
  allEdges.forEach((e) => {
    const na = oldToNew.get(e[0]);
    const nb = oldToNew.get(e[1]);
    if (na !== undefined && nb !== undefined && na !== nb) {
      visibleEdges.push([na, nb]);
    }
  });
  const visibleNeighbors = visiblePages.map(() => []);
  visibleEdges.forEach((e) => {
    visibleNeighbors[e[0]].push(e[1]);
    visibleNeighbors[e[1]].push(e[0]);
  });

  _KN_ATLAS.settleFocus = null;
  _KN_ATLAS.dataKey = dataKey;
  _KN_ATLAS.allPages = allEnriched;
  _KN_ATLAS.pages = visiblePages;
  _KN_ATLAS.totalPageCount = allEnriched.length;
  _KN_ATLAS.truncatedCount = Math.max(0, allEnriched.length - visiblePages.length);
  _KN_ATLAS.edges = visibleEdges;
  _KN_ATLAS.neighbors = visibleNeighbors;
  _KN_ATLAS.hoverIdx = -1;
  _KN_ATLAS.dragIdx = -1;
  _KN_ATLAS.nodes = visiblePages.map((p, i) => {
    const a = i * 2.3999632;
    const r = p.category === "map" ? 132 + (i % 5) * 28 : 72 + Math.sqrt(i + 1) * 42;
    return {
      idx: i,
      x: Math.cos(a) * r * 1.28,
      y: Math.sin(a) * r * 0.9,
      vx: 0,
      vy: 0,
      r: p.category === "map" ? 6.8 : Math.max(2.8, Math.min(7.2, 2.4 + Math.pow(p._deg || 0, 0.52) * 1.15)),
      alpha: 1,
    };
  });

  // Time-sliced pre-paint ForceAtlas2 settling (<= 24ms sync budget; remainder settles smoothly in rAF)
  const targetIters = visiblePages.length > 100 ? 120 : _KN_ATLAS_SETTLE_MAX_ITERS;
  const settleStart = _knAtlasNowMs();
  let doneIters = 0;
  for (let it = 0; it < targetIters; it += 1) {
    _knAtlasStepPhysics(it < Math.floor(targetIters * 0.55) ? 0.86 : 0.72);
    doneIters += 1;
    if ((_knAtlasNowMs() - settleStart) >= _KN_ATLAS_SETTLE_BUDGET_MS) {
      break;
    }
  }
  _KN_ATLAS.remainingSettleIters = Math.max(0, targetIters - doneIters);
  _knAtlasCenterNodes();
  return true;
}

function _knAtlasDrawFrame() {
  if (STATE.tab !== "knowledge" || KN_STATE.vaultViewMode !== "graph") return false;
  const canvas = document.getElementById("knAtlasCanvas");
  if (!canvas || typeof canvas.getContext !== "function") return false;
  const ctx = canvas.getContext("2d");
  if (!ctx) return false;
  const rect = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { width: 0, height: 0 };
  if (rect.width < 10 || rect.height < 10) return false;

  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const tw = Math.round(rect.width * dpr);
  const th = Math.round(rect.height * dpr);
  if (canvas.width !== tw || canvas.height !== th) {
    canvas.width = tw;
    canvas.height = th;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const W = rect.width;
  const H = rect.height;
  const P = _knAtlasPalette();

  let needsMore = false;
  if (!_KN_ATLAS.panning && _KN_ATLAS.dragIdx < 0) {
    const dScale = _KN_ATLAS.targetScale - _KN_ATLAS.scale;
    const dPanX = _KN_ATLAS.targetPanX - _KN_ATLAS.panX;
    const dPanY = _KN_ATLAS.targetPanY - _KN_ATLAS.panY;
    if (Math.abs(dScale) > 0.0008 || Math.abs(dPanX) > 0.2 || Math.abs(dPanY) > 0.2) {
      _KN_ATLAS.scale += dScale * 0.14;
      _KN_ATLAS.panX += dPanX * 0.14;
      _KN_ATLAS.panY += dPanY * 0.14;
      needsMore = true;
    } else {
      _KN_ATLAS.scale = _KN_ATLAS.targetScale;
      _KN_ATLAS.panX = _KN_ATLAS.targetPanX;
      _KN_ATLAS.panY = _KN_ATLAS.targetPanY;
    }
  } else {
    needsMore = true;
  }
  if (_KN_ATLAS.remainingSettleIters > 0) {
    const frameStart = _knAtlasNowMs();
    let steps = 0;
    while (_KN_ATLAS.remainingSettleIters > 0 && steps < 4) {
      _knAtlasStepPhysics(0.74);
      _KN_ATLAS.remainingSettleIters -= 1;
      steps += 1;
      if ((_knAtlasNowMs() - frameStart) >= _KN_ATLAS_FRAME_SETTLE_BUDGET_MS) break;
    }
    if (_KN_ATLAS.remainingSettleIters === 0) {
      _knAtlasCenterNodes();
    } else {
      needsMore = true;
    }
    // Follow the selected node through the final recenter. A pointer or
    // wheel gesture gives control back to the user immediately.
    const focus = _KN_ATLAS.settleFocus;
    if (focus) {
      const node = _KN_ATLAS.nodes[focus.idx];
      _KN_ATLAS.targetPanX = -node.x * _KN_ATLAS.targetScale + focus.offset;
      _KN_ATLAS.targetPanY = -node.y * _KN_ATLAS.targetScale + focus.offsetY;
      needsMore = true;
      if (!_KN_ATLAS.remainingSettleIters) _KN_ATLAS.settleFocus = null;
    }
  }
  if (_KN_ATLAS.energy > 0.02) {
    _knAtlasStepPhysics(0.76);
    _KN_ATLAS.energy *= 0.91;
    if (_KN_ATLAS.energy > 0.02) needsMore = true;
    else _KN_ATLAS.energy = 0;
  }

  ctx.fillStyle = P.bg;
  ctx.fillRect(0, 0, W, H);

  const pages = _KN_ATLAS.pages;
  const nodes = _KN_ATLAS.nodes;
  const edges = _KN_ATLAS.edges;
  if (!nodes.length) return false;

  const selectedIdx = KN_STATE.vaultSelectedPath
    ? pages.findIndex((p) => p.rel_path === KN_STATE.vaultSelectedPath)
    : -1;
  const focusIdx = _KN_ATLAS.hoverIdx >= 0 ? _KN_ATLAS.hoverIdx : selectedIdx;
  const focusSet = new Set();
  if (focusIdx >= 0) {
    focusSet.add(focusIdx);
    (_KN_ATLAS.neighbors[focusIdx] || []).forEach((nb) => focusSet.add(nb));
  }

  for (let i = 0; i < nodes.length; i += 1) {
    const goal = focusIdx >= 0 ? (focusSet.has(i) ? 1 : 0.13) : 1;
    const diff = goal - nodes[i].alpha;
    if (Math.abs(diff) > 0.004) {
      nodes[i].alpha += diff * 0.16;
      needsMore = true;
    } else {
      nodes[i].alpha = goal;
    }
  }

  const toScreen = (wx, wy) => [
    W / 2 + _KN_ATLAS.panX + wx * _KN_ATLAS.scale,
    H / 2 + _KN_ATLAS.panY + wy * _KN_ATLAS.scale,
  ];

  // 1. Hairline straight architectural links
  ctx.lineCap = "round";
  for (let i = 0; i < edges.length; i += 1) {
    const ia = edges[i][0];
    const ib = edges[i][1];
    const pa = pages[ia];
    const pb = pages[ib];
    const isLit = focusIdx >= 0 && (ia === focusIdx || ib === focusIdx);
    if (!isLit && focusIdx < 0 && _KN_ATLAS.scale < 0.95 && pa.category !== "map" && pb.category !== "map" && (pa._deg || 0) < 11 && (pb._deg || 0) < 11) {
      continue;
    }
    const p1 = toScreen(nodes[ia].x, nodes[ia].y);
    const p2 = toScreen(nodes[ib].x, nodes[ib].y);
    ctx.beginPath();
    ctx.moveTo(p1[0], p1[1]);
    ctx.lineTo(p2[0], p2[1]);
    if (isLit) {
      ctx.strokeStyle = P.edgeLit;
      ctx.lineWidth = 1.25;
      ctx.globalAlpha = 1;
    } else {
      const isHubLink = pa.category === "map" || pb.category === "map";
      ctx.strokeStyle = isHubLink ? P.edgeHub : P.edgeBase;
      ctx.lineWidth = isHubLink ? 0.85 : 0.65;
      ctx.globalAlpha = focusIdx >= 0 ? 0.2 : 1;
    }
    ctx.stroke();
  }
  ctx.globalAlpha = 1;

  // 2. Pure circular editorial precision nodes (Direction 2 geometry x Direction 1 monochrome)
  const isOrganizing = Boolean(_knGetActiveOrganizing(KN_STATE.vaultOverview));
  const orgNow = isOrganizing ? Date.now() * 0.0032 : 0;
  const occupiedNodeBoxes = [];
  for (let i = 0; i < nodes.length; i += 1) {
    const p = pages[i];
    const n = nodes[i];
    const pt = toScreen(n.x, n.y);
    const sx = pt[0];
    const sy = pt[1];
    const isFocus = i === focusIdx;
    const isMap = p.category === "map";
    const isHub = isMap || (p._deg || 0) >= 13;
    const sr = Math.max(2.7, Math.min(9.0, n.r * Math.max(0.84, Math.min(1.15, _KN_ATLAS.scale))));
    occupiedNodeBoxes.push({ idx: i, x1: sx - sr - 4, y1: sy - sr - 4, x2: sx + sr + 4, y2: sy + sr + 4 });
    ctx.globalAlpha = n.alpha;

    // Subtle outer hairline orbit on focused node, top theme maps, or calm breathing pulse while organizing
    if (isFocus || isMap) {
      ctx.beginPath();
      ctx.arc(sx, sy, sr + (isFocus ? 4.8 : 3.8), 0, Math.PI * 2);
      ctx.strokeStyle = isFocus ? P.accent : P.muted;
      ctx.lineWidth = isFocus ? 1.3 : 0.85;
      ctx.globalAlpha = n.alpha * (isFocus ? 0.88 : 0.36);
      ctx.stroke();
      ctx.globalAlpha = n.alpha;
    }
    if (isOrganizing && isHub && !isFocus) {
      const pulse = 0.5 + 0.5 * Math.sin(orgNow + i * 0.7);
      ctx.beginPath();
      ctx.arc(sx, sy, sr + 4.2 + pulse * 3.8, 0, Math.PI * 2);
      ctx.strokeStyle = P.accent;
      ctx.lineWidth = 0.95;
      ctx.globalAlpha = n.alpha * (0.14 + pulse * 0.32);
      ctx.stroke();
      ctx.globalAlpha = n.alpha;
    }

    ctx.beginPath();
    ctx.arc(sx, sy, sr, 0, Math.PI * 2);
    ctx.fillStyle = isFocus ? P.accent : (isHub ? P.nodeHub : P.nodeConcept);
    ctx.fill();
  }
  ctx.globalAlpha = 1;

  // 3. Editorial serif typography with 4-slot strict zero-collision placement
  const placedLabels = [];
  const outOfBounds = (box) => box.x1 < 10 || box.x2 > W - 10 || box.y1 < 56 || box.y2 > H - 62;
  const collides = (box, selfIdx, checkBounds) => {
    if (checkBounds && outOfBounds(box)) return true;
    for (let k = 0; k < placedLabels.length; k += 1) {
      const b = placedLabels[k];
      if (!(box.x2 < b.x1 || box.x1 > b.x2 || box.y2 < b.y1 || box.y1 > b.y2)) return true;
    }
    for (let k = 0; k < occupiedNodeBoxes.length; k += 1) {
      const nb = occupiedNodeBoxes[k];
      if (nb.idx === selfIdx) continue;
      if (focusIdx >= 0 && !focusSet.has(nb.idx)) continue;
      if (!(box.x2 < nb.x1 || box.x1 > nb.x2 || box.y2 < nb.y1 || box.y1 > nb.y2)) return true;
    }
    return false;
  };

  const order = pages.map((p, i) => {
    const pt = toScreen(nodes[i].x, nodes[i].y);
    const isFocus = i === focusIdx;
    const isNb = focusIdx >= 0 && focusSet.has(i);
    let pri = (p._deg || 0) + (p.category === "map" ? 14 : 0);
    if (isFocus) pri += 1000;
    else if (isNb) pri += 300;
    return { p, i, sx: pt[0], sy: pt[1], isFocus, isNb, pri };
  }).sort((a, b) => b.pri - a.pri);

  const isSmallOrMediumVault = pages.length <= 24;
  const serifFont = 'Georgia, "Songti SC", "STSong", "Noto Serif SC", serif';
  order.forEach((c) => {
    if (c.sx < -40 || c.sx > W + 40 || c.sy < 54 || c.sy > H - 62) return;
    const must = c.isFocus || c.isNb;
    const restShow =
      isSmallOrMediumVault ||
      _KN_ATLAS.scale >= 1.38 ||
      (_KN_ATLAS.scale >= 1.05 && ((c.p._deg || 0) >= 9 || c.p.category === "map")) ||
      ((c.p._deg || 0) >= 12 || (c.p.category === "map" && (c.p._deg || 0) >= 4));
    if (!must && !restShow) return;
    if (focusIdx >= 0 && !c.isFocus && !c.isNb) return;

    const fSize = c.isFocus ? 13.5 : (c.p.category === "map" ? 12.5 : 12);
    ctx.font = `${c.isFocus ? "600" : "400"} ${fSize}px ${serifFont}`;
    const text = c.p._short || c.p.title || "";
    const tw = ctx.measureText(text).width;
    const sr = Math.max(4, nodes[c.i].r * _KN_ATLAS.scale);

    const slots = [
      { x: c.sx + sr + 8, y: c.sy, align: "left", x1: c.sx + sr + 5, x2: c.sx + sr + 11 + tw, y1: c.sy - 8, y2: c.sy + 8 },
      { x: c.sx, y: c.sy + sr + 13, align: "center", x1: c.sx - tw / 2 - 3, x2: c.sx + tw / 2 + 3, y1: c.sy + sr + 4, y2: c.sy + sr + 21 },
      { x: c.sx - sr - 8, y: c.sy, align: "right", x1: c.sx - sr - 11 - tw, x2: c.sx - sr - 5, y1: c.sy - 8, y2: c.sy + 8 },
      { x: c.sx, y: c.sy - sr - 13, align: "center", x1: c.sx - tw / 2 - 3, x2: c.sx + tw / 2 + 3, y1: c.sy - sr - 21, y2: c.sy - sr - 4 },
    ];
    let chosen = null;
    for (let sIdx = 0; sIdx < slots.length; sIdx += 1) {
      if (!collides(slots[sIdx], c.i, true)) {
        chosen = slots[sIdx];
        break;
      }
    }
    if (!chosen) {
      if (!c.isFocus) return;
      for (let sIdx = 0; sIdx < slots.length; sIdx += 1) {
        if (!outOfBounds(slots[sIdx])) {
          chosen = slots[sIdx];
          break;
        }
      }
      if (!chosen) chosen = slots[1];
    }
    placedLabels.push(chosen);

    ctx.globalAlpha = nodes[c.i].alpha * (c.isFocus ? 1 : (c.isNb ? 0.94 : 0.78));
    ctx.textAlign = chosen.align;
    ctx.textBaseline = "middle";
    ctx.strokeStyle = P.bg;
    ctx.lineWidth = 3.5;
    ctx.lineJoin = "round";
    ctx.strokeText(text, chosen.x, chosen.y);
    ctx.fillStyle = c.isFocus ? P.accent : P.fg;
    ctx.fillText(text, chosen.x, chosen.y);
  });
  ctx.globalAlpha = 1;
  return Boolean(needsMore || isOrganizing);
}

function _knAtlasStopLoop() {
  if (_KN_ATLAS.rafId && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(_KN_ATLAS.rafId);
  }
  _KN_ATLAS.rafId = 0;
}

function _knAtlasStartLoop() {
  if (_KN_ATLAS.rafId || typeof requestAnimationFrame !== "function") return;
  if (STATE.tab !== "knowledge" || KN_STATE.vaultViewMode !== "graph") return;
  if (!_KN_ATLAS.nodes.length) return;
  const step = () => {
    _KN_ATLAS.rafId = 0;
    if (STATE.tab !== "knowledge" || KN_STATE.vaultViewMode !== "graph" || !_KN_ATLAS.nodes.length) {
      return;
    }
    const keepGoing = _knAtlasDrawFrame();
    if (keepGoing) {
      _KN_ATLAS.rafId = requestAnimationFrame(step);
    }
  };
  _KN_ATLAS.rafId = requestAnimationFrame(step);
}

function _knAtlasRenderInspectorHtml(ov) {
  if (!KN_STATE.vaultSelectedPath) return "";
  const found = _knFindAnyVaultItem(ov, KN_STATE.vaultSelectedPath);
  if (!found || !found.item) return "";
  const pg = found.item;
  const pages = _KN_ATLAS.pages.length ? _KN_ATLAS.pages : ((ov && Array.isArray(ov.pages)) ? ov.pages : []);
  const nbs = found.atlasIdx >= 0
    ? (_KN_ATLAS.neighbors[found.atlasIdx] || []).slice(0, 8).map((nbIdx) => pages[nbIdx]).filter(Boolean)
    : [];
  const deg = Number(pg._deg ?? pg.degree ?? (pg.links ? pg.links.length : 0) ?? pg.link_count ?? 0);
  const expanded = Boolean(KN_STATE.vaultReaderExpanded);
  const fullData = _knVaultPageCacheGet(pg.rel_path) || null;
  const isLoadingFull = Boolean(KN_STATE.vaultPageLoading[pg.rel_path]);
  const loadErr = KN_STATE.vaultPageError[pg.rel_path] || "";
  const catLabel = pg.category_label
    || (pg.is_daily_note ? "每日笔记" : (pg.is_structured_wiki === false ? "本地笔记" : "笔记"));
  const wikiIdx = expanded ? _knBuildWikiTitleIndex(ov) : null;
  const resolveWikiLabel = (rawT) => {
    if (!wikiIdx) return "";
    const low = String(rawT || "").trim().toLowerCase();
    const noExt = low.endsWith(".md") ? low.slice(0, -3) : low;
    const base = noExt.includes("/") ? noExt.split("/").pop() : noExt;
    const hit = wikiIdx.get(low) || wikiIdx.get(noExt) || wikiIdx.get(base);
    return hit && hit.title ? hit.title : "";
  };

  let readerBodyHtml = "";
  if (expanded) {
    if (isLoadingFull && !fullData) {
      readerBodyHtml = `<div class="kn-reader-status">正在加载完整只读正文…</div>`;
    } else if (loadErr && !fullData) {
      readerBodyHtml = `
        <div class="kn-reader-status is-err">
          <span>无法读取全文：${esc(loadErr)}</span>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-reload-reader" data-rel-path="${esc(pg.rel_path)}">重试</button>
        </div>`;
    } else if (fullData) {
      const mdSrc = fullData.markdown !== undefined ? fullData.markdown : (fullData.excerpt_markdown || "");
      const fmParsed = typeof _parseYamlFrontmatter === "function" ? _parseYamlFrontmatter(mdSrc) : { entries: [] };
      const fmCount = Array.isArray(fmParsed.entries) ? fmParsed.entries.length : 0;
      const viewMode = KN_STATE.vaultReaderViewMode === "raw" ? "raw" : "preview";
      const showFm = Boolean(KN_STATE.vaultReaderShowFrontmatter);
      const rendered = typeof renderSafeMarkdown === "function"
        ? renderSafeMarkdown(mdSrc, {
            stripFrontmatter: true,
            showFrontmatter: showFm,
            enableWikiLinks: true,
            resolveWikiLabel,
          })
        : `<pre>${esc(mdSrc)}</pre>`;
      readerBodyHtml = `
        <div class="kn-reader-bar">
          <span class="kn-reader-ro-badge">只读 Markdown 预览</span>
          ${fullData.vault_name ? `<span class="kn-reader-meta-chip">${esc(fullData.vault_name)}</span>` : ""}
          ${fullData.total_chars ? `<span class="kn-reader-meta-chip tnum">${fmtNum(fullData.total_chars)} 字</span>` : ""}
          ${fmCount > 0 && viewMode !== "raw" ? `
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-toggle-frontmatter" aria-pressed="${showFm ? "true" : "false"}">${showFm ? "隐藏元信息" : `元信息 (${fmCount})`}</button>
          ` : ""}
          <div class="kn-reader-bar-r">
            <div class="md-seg md-editor-seg" role="tablist" aria-label="知识页视图切换">
              <button type="button" class="md-seg-btn ${viewMode !== "raw" ? "on" : ""}" role="tab" aria-selected="${viewMode !== "raw" ? "true" : "false"}" data-kn-action="vault-reader-mode" data-mode="preview">预览</button>
              <button type="button" class="md-seg-btn ${viewMode === "raw" ? "on" : ""}" role="tab" aria-selected="${viewMode === "raw" ? "true" : "false"}" data-kn-action="vault-reader-mode" data-mode="raw">源码</button>
            </div>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-copy-markdown" data-rel-path="${esc(pg.rel_path)}">复制 Markdown</button>
          </div>
        </div>
        ${fullData.truncated ? `
          <div class="kn-reader-trunc-note tnum">全文共 ${fmtNum(fullData.total_chars || 0)} 字，当前已只读展示前 ${fmtNum(fullData.max_chars || 0)} 字；如需编辑或阅读超长原文，请点击下方在 Obsidian 中打开。</div>
        ` : ""}
        ${viewMode === "raw"
          ? `<pre class="kn-md-pre kn-reader-raw" data-readonly-reader="1">${esc(mdSrc)}</pre>`
          : `<div class="kn-reader-prose md-prose" data-readonly-reader="1">${rendered}</div>`}
      `;
    } else {
      readerBodyHtml = `
        <div class="kn-reader-status">
          <span>正在准备只读全文…</span>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-reload-reader" data-rel-path="${esc(pg.rel_path)}">加载全文</button>
        </div>`;
    }
  }

  return `
    <aside class="kn-atlas-inspector ${expanded ? "is-reader-expanded" : ""}" data-reader-mode="readonly" aria-label="知识只读预览">
      <div class="kn-atlas-inspector-body">
        <div class="kn-atlas-inspector-head">
          <div style="min-width:0">
            <div class="kn-atlas-inspector-meta tnum">${esc(catLabel)}${pg.folder ? ` · ${esc(pg.folder)}` : ""} · ${fmtNum(deg)} 条关联${pg.updated_date ? ` · ${esc(pg.updated_date)}` : ""}</div>
            <h2 class="kn-atlas-serif kn-atlas-inspector-title">${esc(pg.title)}</h2>
          </div>
          <div class="kn-atlas-head-acts">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-toggle-reader" data-rel-path="${esc(pg.rel_path)}" aria-expanded="${expanded ? "true" : "false"}">${expanded ? "收起全文" : "展开全文阅读"}</button>
            <button type="button" class="md-icon-btn" data-kn-action="vault-close-inspector" aria-label="关闭预览">${_KN_SVG.close}</button>
          </div>
        </div>

        ${expanded ? readerBodyHtml : `
          ${pg.summary ? `<p class="kn-atlas-inspector-summary">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(pg.summary, 320) : pg.summary)}</p>` : ""}

          ${(pg.bullets || []).length ? `
            <div>
              <div class="kn-atlas-sec-lbl">核心要点</div>
              <ul class="kn-atlas-bullets">
                ${(pg.bullets || []).slice(0, 4).map((b) => `<li>${_knRenderInlineMd(b)}</li>`).join("")}
              </ul>
            </div>
          ` : ""}
        `}

        ${nbs.length ? `
          <div>
            <div class="kn-atlas-sec-lbl">直接关联</div>
            <div class="kn-atlas-nb-wrap">
              ${nbs.map((nb) => `
                <button type="button" class="kn-atlas-serif kn-atlas-nb-pill" data-kn-action="vault-select-page" data-rel-path="${esc(nb.rel_path)}">${esc(nb._short || _knAtlasShortTitle(nb.title))}</button>
              `).join("")}
            </div>
          </div>
        ` : ""}
      </div>
      <div class="kn-atlas-inspector-foot">
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="vault-open" data-rel-path="${esc(pg.rel_path)}" data-open-mode="auto">打开原文件</button>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-open" data-rel-path="${esc(pg.rel_path)}" data-open-mode="obsidian">在 Obsidian 中打开 ↗</button>
        ${expanded ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-open" data-rel-path="${esc(pg.rel_path)}" data-open-mode="default">默认编辑器打开</button>` : ""}
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-copy-agent" data-rel-path="${esc(pg.rel_path)}">复制给 Agent</button>
      </div>
    </aside>
  `;
}

function _knRefreshAtlasInspectorOnly() {
  const slot = document.getElementById("knAtlasInspectorSlot");
  if (!slot) {
    renderKnowledge();
    return;
  }
  const inspHtml = _knAtlasRenderInspectorHtml(KN_STATE.vaultOverview);
  slot.innerHTML = inspHtml;
  const listStage = document.querySelector("#tab-knowledge .kn-atlas-list-stage");
  if (listStage) {
    listStage.classList.toggle("has-inspector", Boolean(inspHtml));
  }
}

function _knAtlasDisconnectResizeObserver() {
  if (_knAtlasResizeTimer) {
    clearTimeout(_knAtlasResizeTimer);
    _knAtlasResizeTimer = null;
  }
  if (_knAtlasResizeObserver) {
    try { _knAtlasResizeObserver.disconnect(); } catch (_) {}
    _knAtlasResizeObserver = null;
  }
  _knAtlasObservedStage = null;
}

function _knAtlasAttachResizeObserver(canvas) {
  const stage = (canvas && canvas.closest) ? canvas.closest(".kn-atlas-stage") : canvas;
  if (!stage || typeof ResizeObserver !== "function") return;
  if (_knAtlasResizeObserver && _knAtlasObservedStage === stage) return;
  _knAtlasDisconnectResizeObserver();
  const initRect = stage.getBoundingClientRect ? stage.getBoundingClientRect() : { width: 0, height: 0 };
  _knAtlasLastStageSize = {
    w: Math.round(initRect.width || 0),
    h: Math.round(initRect.height || 0),
  };
  _knAtlasResizeObserver = new ResizeObserver((entries) => {
    if (!stage.isConnected) {
      _knAtlasDisconnectResizeObserver();
      return;
    }
    if (STATE.tab !== "knowledge" || KN_STATE.vaultViewMode !== "graph" || !_KN_ATLAS.nodes.length) return;
    const entry = entries && entries[entries.length - 1];
    const cr = (entry && entry.contentRect) || (stage.getBoundingClientRect ? stage.getBoundingClientRect() : null);
    if (!cr) return;
    const w = Math.round(cr.width || 0);
    const h = Math.round(cr.height || 0);
    if (w < 40 || h < 40) return;
    if (Math.abs(w - _knAtlasLastStageSize.w) < 2 && Math.abs(h - _knAtlasLastStageSize.h) < 2) return;
    _knAtlasLastStageSize = { w, h };
    if (_knAtlasResizeTimer) clearTimeout(_knAtlasResizeTimer);
    _knAtlasResizeTimer = setTimeout(() => {
      _knAtlasResizeTimer = null;
      if (STATE.tab !== "knowledge" || KN_STATE.vaultViewMode !== "graph" || !_KN_ATLAS.nodes.length) return;
      const curCanvas = document.getElementById("knAtlasCanvas");
      if (!curCanvas) return;
      if (KN_STATE.vaultSelectedPath) {
        const selIdx = _KN_ATLAS.pages.findIndex((p) => p.rel_path === KN_STATE.vaultSelectedPath);
        if (selIdx >= 0) {
          _knAtlasFlyTo(selIdx);
          return;
        }
      }
      _knAtlasFitAll(curCanvas, true);
      if (_knAtlasDrawFrame()) _knAtlasStartLoop();
    }, 90);
  });
  _knAtlasResizeObserver.observe(stage);
  _knAtlasObservedStage = stage;
}

function _knAtlasBindCanvas() {
  const canvas = document.getElementById("knAtlasCanvas");
  if (!canvas || canvas.dataset.atlasBound === "1") return;
  canvas.dataset.atlasBound = "1";

  const hitTest = (cx, cy) => {
    const r = canvas.getBoundingClientRect();
    const sx0 = cx - r.left;
    const sy0 = cy - r.top;
    for (let i = _KN_ATLAS.nodes.length - 1; i >= 0; i -= 1) {
      const n = _KN_ATLAS.nodes[i];
      const sx = r.width / 2 + _KN_ATLAS.panX + n.x * _KN_ATLAS.scale;
      const sy = r.height / 2 + _KN_ATLAS.panY + n.y * _KN_ATLAS.scale;
      if (Math.hypot(sx0 - sx, sy0 - sy) <= Math.max(11, n.r * _KN_ATLAS.scale + 7)) return i;
    }
    return -1;
  };

  canvas.addEventListener("pointerdown", (e) => {
    _KN_ATLAS.settleFocus = null;
    if (typeof canvas.setPointerCapture === "function") {
      try { canvas.setPointerCapture(e.pointerId); } catch (_) {}
    }
    const hit = hitTest(e.clientX, e.clientY);
    _KN_ATLAS.lastX = e.clientX;
    _KN_ATLAS.lastY = e.clientY;
    _KN_ATLAS.moved = false;
    if (hit >= 0) {
      _KN_ATLAS.dragIdx = hit;
    } else {
      _KN_ATLAS.panning = true;
      canvas.style.cursor = "grabbing";
    }
  });

  canvas.addEventListener("pointermove", (e) => {
    const r = canvas.getBoundingClientRect();
    if (_KN_ATLAS.dragIdx >= 0) {
      if (Math.hypot(e.clientX - _KN_ATLAS.lastX, e.clientY - _KN_ATLAS.lastY) > 3) _KN_ATLAS.moved = true;
      _KN_ATLAS.nodes[_KN_ATLAS.dragIdx].x = (e.clientX - r.left - r.width / 2 - _KN_ATLAS.panX) / _KN_ATLAS.scale;
      _KN_ATLAS.nodes[_KN_ATLAS.dragIdx].y = (e.clientY - r.top - r.height / 2 - _KN_ATLAS.panY) / _KN_ATLAS.scale;
      _KN_ATLAS.energy = 1;
      _knAtlasStartLoop();
    } else if (_KN_ATLAS.panning) {
      const dx = e.clientX - _KN_ATLAS.lastX;
      const dy = e.clientY - _KN_ATLAS.lastY;
      _KN_ATLAS.panX += dx;
      _KN_ATLAS.panY += dy;
      _KN_ATLAS.targetPanX = _KN_ATLAS.panX;
      _KN_ATLAS.targetPanY = _KN_ATLAS.panY;
      _KN_ATLAS.lastX = e.clientX;
      _KN_ATLAS.lastY = e.clientY;
      if (Math.hypot(dx, dy) > 1) _KN_ATLAS.moved = true;
      _knAtlasStartLoop();
    } else {
      const hit = hitTest(e.clientX, e.clientY);
      if (hit !== _KN_ATLAS.hoverIdx) {
        _KN_ATLAS.hoverIdx = hit;
        _knAtlasStartLoop();
      }
      canvas.style.cursor = hit >= 0 ? "pointer" : "grab";
    }
  });

  canvas.addEventListener("pointerleave", () => {
    if (_KN_ATLAS.hoverIdx >= 0) {
      _KN_ATLAS.hoverIdx = -1;
      _knAtlasStartLoop();
    }
  });

  canvas.addEventListener("pointerup", () => {
    const clicked = !_KN_ATLAS.moved ? _KN_ATLAS.dragIdx : -1;
    const clickedBg = !_KN_ATLAS.moved && _KN_ATLAS.panning;
    _KN_ATLAS.dragIdx = -1;
    _KN_ATLAS.panning = false;
    canvas.style.cursor = _KN_ATLAS.hoverIdx >= 0 ? "pointer" : "grab";
    if (clicked >= 0 && _KN_ATLAS.pages[clicked]) {
      const nextRp = _KN_ATLAS.pages[clicked].rel_path;
      KN_STATE.vaultSelectedPath = nextRp;
      KN_STATE.vaultShowInbox = false;
      KN_STATE.showSettings = false;
      _knRefreshAtlasInspectorOnly();
      _knAtlasFlyTo(clicked);
      if (KN_STATE.vaultReaderExpanded) loadVaultPageFull(nextRp);
    } else if (clickedBg && KN_STATE.vaultSelectedPath) {
      KN_STATE.vaultSelectedPath = "";
      _knRefreshAtlasInspectorOnly();
      _knAtlasStartLoop();
    } else {
      _knAtlasStartLoop();
    }
  });

  canvas.addEventListener("wheel", (e) => {
    _KN_ATLAS.settleFocus = null;
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    _KN_ATLAS.targetScale = Math.max(0.45, Math.min(2.5, _KN_ATLAS.targetScale * factor));
    _knAtlasStartLoop();
  }, { passive: false });

  if (!_knAtlasResizeBound && typeof window !== "undefined" && typeof ResizeObserver !== "function") {
    _knAtlasResizeBound = true;
    window.addEventListener("resize", () => {
      if (STATE.tab === "knowledge" && KN_STATE.vaultViewMode === "graph" && _KN_ATLAS.nodes.length) {
        const curCanvas = document.getElementById("knAtlasCanvas");
        if (curCanvas && !KN_STATE.vaultSelectedPath) _knAtlasFitAll(curCanvas, true);
        if (_knAtlasDrawFrame()) _knAtlasStartLoop();
      }
    });
  }
}

if (typeof window !== "undefined" && !window.__rmKnThemeListenerBound) {
  window.__rmKnThemeListenerBound = true;
  window.addEventListener("rm:themechange", () => {
    if (STATE.tab === "knowledge" && KN_STATE.vaultViewMode === "graph") {
      requestAnimationFrame(() => {
        if (_knAtlasDrawFrame()) _knAtlasStartLoop();
      });
    }
  });
}

function renderKnowledgeVaultView(el) {
  const ov = KN_STATE.vaultOverview || { configured: false, counts: {}, pages: [], graph: { edges: [] }, logs: [], pending_vault_files: [], raw_candidates: [], trigger_runs: [] };
  const vcfg = ov.config || { trigger_mode: "manual", schedule_hour: 23, schedule_minute: 30, schedule_weekday: 6, idle_min_items: 3, runner_mode: "auto", daily_llm_budget: 3, mcp_recall_enabled: true, open_mode: "default" };
  const ccfg = ov.context_config || {};
  const storage = ov.storage || null;
  const counts = ov.counts || { concepts: 0, maps: 0, connections: 0, total: 0 };
  const pendingFiles = Array.isArray(ov.pending_vault_files) ? ov.pending_vault_files : [];
  const rawCands = Array.isArray(ov.raw_candidates) ? ov.raw_candidates : [];
  const pages = Array.isArray(ov.pages) ? ov.pages : [];
  const logs = Array.isArray(ov.logs) ? ov.logs : [];
  const totalPending = _knTotalPendingCount(ov, null);
  const selectedTargets = pendingFiles
    .map((pf) => pf.rel_path)
    .filter((rp) => rp && KN_STATE.vaultSelectedTargets[rp]);
  const selectedRawKeys = rawCands
    .map((rc) => _knRawCandidateKey(rc))
    .filter((rk) => rk && KN_STATE.vaultSelectedRawKeys[rk]);
  const selectedTotal = selectedTargets.length + selectedRawKeys.length;
  const allVaultSelected = pendingFiles.length > 0 && selectedTargets.length === pendingFiles.length;
  const allRawSelected = rawCands.length > 0 && selectedRawKeys.length === rawCands.length;

  const activeOrg = _knGetActiveOrganizing(ov);
  const isOrg = Boolean(activeOrg);
  const orgElapsedText = isOrg ? _knFormatElapsedSec(activeOrg.startedAt) : "";
  const activeTargetSet = new Set((activeOrg && Array.isArray(activeOrg.targetPaths) ? activeOrg.targetPaths : []).filter(Boolean));
  const activeRawSet = new Set((activeOrg && Array.isArray(activeOrg.rawKeys) ? activeOrg.rawKeys : []).filter(Boolean));
  const isVaultItemOrganizing = (pf, idx) => {
    if (!isOrg || activeOrg.action === "lint" || activeOrg.action === "compile") return false;
    if (activeTargetSet.size > 0) return activeTargetSet.has(pf.rel_path);
    if (activeRawSet.size === 0) return idx < 3;
    return false;
  };
  const isRawItemOrganizing = (rk) => {
    if (!isOrg || !rk) return false;
    return activeRawSet.has(rk);
  };

  const vd = KN_STATE.vaultSettingsDraft || {};
  const pathValDraft = vd.vault_path !== undefined ? String(vd.vault_path) : String(vcfg.vault_path || "");
  const extraPathsDraft = vd.extra_note_paths_text !== undefined
    ? String(vd.extra_note_paths_text)
    : (Array.isArray(vcfg.extra_note_paths) ? vcfg.extra_note_paths.join("\n") : "");
  const mcpDraft = vd.mcp_recall_enabled !== undefined ? Boolean(vd.mcp_recall_enabled) : (vcfg.mcp_recall_enabled !== false);
  const openModeDraft = vd.open_mode !== undefined ? String(vd.open_mode) : String(vcfg.open_mode || "default");
  const hourDraft = vd.schedule_hour !== undefined ? vd.schedule_hour : (vcfg.schedule_hour ?? 23);
  const minDraft = vd.schedule_minute !== undefined ? vd.schedule_minute : (vcfg.schedule_minute ?? 30);
  const weekdayDraft = vd.schedule_weekday !== undefined ? Number(vd.schedule_weekday) : Number(vcfg.schedule_weekday ?? 6);
  const budgetDraft = vd.daily_llm_budget !== undefined ? vd.daily_llm_budget : (vcfg.daily_llm_budget ?? 3);
  const idleMinDraft = vd.idle_min_items !== undefined ? vd.idle_min_items : (vcfg.idle_min_items ?? 3);
  const runnerDraft = vd.runner_mode !== undefined ? String(vd.runner_mode) : String(vcfg.runner_mode || "auto");
  const voiceDraft = vd.include_voice_clusters !== undefined ? Boolean(vd.include_voice_clusters) : (ccfg.include_voice_clusters !== false);
  const browserDraft = vd.include_browser_reads !== undefined ? Boolean(vd.include_browser_reads) : (ccfg.include_browser_reads !== false);
  const aiChatDraft = vd.include_ai_chat !== undefined ? Boolean(vd.include_ai_chat) : (ccfg.include_ai_chat !== false);
  const trigModeDraft = vd.trigger_mode !== undefined
    ? String(vd.trigger_mode || "manual")
    : (KN_STATE.vaultTriggerModeDraft || String(vcfg.trigger_mode || "manual"));
  const lintReport = KN_STATE.vaultLintReport || ov.lint || null;

  const isGraphMode = KN_STATE.vaultViewMode !== "list";
  const headerHtml = `
    <header class="ma-topbar kn-topbar">
      <div class="kn-header-inner">
        <div class="kn-header-l">
          <div class="mv2-title-group">
            <h1 class="mv2-title" style="margin:0;">知识库</h1>
          </div>
        </div>
        <div class="kn-header-r">
          ${ov.configured ? `
            <div class="pop-wrap">
              <button
                type="button"
                class="md-btn ${isOrg ? "md-btn--outlined kn-btn-organizing" : (totalPending > 0 ? "md-btn--filled" : "md-btn--outlined")} md-btn--compact"
                data-kn-action="vault-toggle-inbox"
                aria-expanded="${KN_STATE.vaultShowInbox ? "true" : "false"}"
                aria-busy="${isOrg ? "true" : "false"}"
              >${isOrg
                ? `<span class="kn-live-dot" aria-hidden="true"></span><span id="knOrgBtnText" class="tnum">整理中 · ${esc(orgElapsedText)}</span>`
                : (totalPending > 0 ? `待整理 ${fmtNum(totalPending)}` : "待整理")}</button>
              ${KN_STATE.vaultShowInbox ? `
                <div class="pop-menu kn-inbox-pop" role="dialog" aria-label="待整理新素材队列" tabindex="-1">
                  <div class="kn-pop-title">待整理新素材</div>
                  ${isOrg ? `
                    <div class="kn-org-banner" role="status" aria-live="polite">
                      <div class="kn-org-banner-top">
                        <span class="kn-org-banner-left">
                          <span class="kn-live-dot" aria-hidden="true"></span>
                          <span>${esc(activeOrg.phaseLabel || "正在调用本机 Agent 整理归档…")}</span>
                        </span>
                        <span id="knOrgPopElapsed" class="kn-org-elapsed tnum">已用 ${esc(orgElapsedText)}</span>
                      </div>
                      <div class="kn-live-track" aria-hidden="true"><div class="kn-live-bar"></div></div>
                    </div>
                  ` : (KN_STATE.vaultLastResult ? `
                    <div class="kn-org-result ${KN_STATE.vaultLastResult.ok ? "is-ok" : "is-err"}" role="status">
                      <div class="kn-org-result-main">
                        <span>${esc(KN_STATE.vaultLastResult.message || "")}</span>
                        ${KN_STATE.vaultLastResult.canCopyPrompt ? `
                          <div class="kn-org-result-acts">
                            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-copy-organize-prompt">复制整理指令给 Agent</button>
                          </div>
                        ` : ""}
                      </div>
                      <button type="button" class="md-icon-btn" data-kn-action="vault-dismiss-result" aria-label="关闭提示">${_KN_SVG.close}</button>
                    </div>
                  ` : "")}
                  <div class="kn-staging-list">
                    <div class="kn-inbox-sec-head" data-kn-inbox-sec="vault">
                      <span>本地知识库待收录 (${fmtNum(ov.pending_vault_total || pendingFiles.length)})</span>
                      ${pendingFiles.length ? `
                        <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-select-all-sec" data-sec="vault" ${isOrg ? "disabled" : ""}>${allVaultSelected ? "取消全选" : "全选"}</button>
                      ` : ""}
                    </div>
                    ${pendingFiles.length ? pendingFiles.map((pf, idx) => {
                      const itemOrg = isVaultItemOrganizing(pf, idx);
                      return `
                        <div class="kn-stage-item ${itemOrg ? "is-organizing" : ""}">
                          <div class="kn-stage-item-top">
                            <input type="checkbox" data-kn-vault-target="${esc(pf.rel_path)}" ${KN_STATE.vaultSelectedTargets[pf.rel_path] ? "checked" : ""} ${isOrg ? "disabled" : ""} aria-label="选择 ${esc(pf.title)}" />
                            <div class="kn-stage-item-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(pf.title || "", 120) : (pf.title || ""))}</div>
                            ${itemOrg ? `<span class="kn-stage-status-pill"><span class="kn-live-dot" aria-hidden="true"></span>整理中…</span>` : ""}
                          </div>
                          <div class="kn-stage-item-sub">${esc(pf.folder)} · ${esc(pf.date)} · ${fmtNum(pf.char_len)} 字</div>
                          <div class="kn-stage-item-acts">
                            <span></span>
                            <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-open" data-rel-path="${esc(pf.rel_path)}" data-open-mode="auto">打开原文件</button>
                          </div>
                        </div>
                      `;
                    }).join("") : `<div class="kn-inbox-sec-empty">当前没有待收录的本地剪藏或报告。</div>`}

                    <div class="kn-inbox-sec-head" data-kn-inbox-sec="raw">
                      <span>Raw Memory 新采集 (${fmtNum(rawCands.length)})</span>
                      ${rawCands.length ? `
                        <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-select-all-sec" data-sec="raw" ${isOrg ? "disabled" : ""}>${allRawSelected ? "取消全选" : "全选"}</button>
                      ` : ""}
                    </div>
                    ${rawCands.length ? rawCands.map((rc) => {
                      const rk = _knRawCandidateKey(rc);
                      const itemOrg = isRawItemOrganizing(rk);
                      return `
                        <div class="kn-stage-item ${itemOrg ? "is-organizing" : ""}">
                          <div class="kn-stage-item-top">
                            <input type="checkbox" data-kn-raw-target="${esc(rk)}" ${rk && KN_STATE.vaultSelectedRawKeys[rk] ? "checked" : ""} ${isOrg ? "disabled" : ""} aria-label="选择 ${esc(rc.title)}" />
                            <span class="kn-pill-tag">${esc(_knSourceDisplayLabel(rc.source_label, rc.source))}</span>
                            <div class="kn-stage-item-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(rc.title || "", 120) : (rc.title || ""))}</div>
                            ${itemOrg ? `<span class="kn-stage-status-pill"><span class="kn-live-dot" aria-hidden="true"></span>整理中…</span>` : ""}
                          </div>
                          <div class="kn-stage-item-sub">${rc.project ? `${esc(rc.project)} · ` : ""}${fmtNum(rc.event_count)} 条记录</div>
                          <div class="kn-stage-item-acts">
                            <span></span>
                            <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-stage-raw" data-source-key="${esc(rk)}" data-episode-id="${esc(rc.episode_id || "")}" data-voice-cluster-id="${esc(rc.voice_cluster_id || "")}" data-raw-id="${esc(rc.raw_id || "")}" data-trigger-ingest="0" ${isOrg || KN_STATE.busyAction ? "disabled" : ""}>仅保存原文素材</button>
                          </div>
                        </div>
                      `;
                    }).join("") : `<div class="kn-inbox-sec-empty">暂无新的 Raw Memory 高信号采集素材。</div>`}
                  </div>
                  <div class="kn-inbox-foot">
                    <span class="tnum">${selectedTotal > 0 ? `已选 ${fmtNum(selectedTotal)} 项` : `共 ${fmtNum(totalPending)} 项待整理`}</span>
                    <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="vault-organize-inbox" ${isOrg || KN_STATE.busyAction || totalPending === 0 ? "disabled" : ""}>${isOrg ? "整理中…" : (selectedTotal > 0 ? `整理已选 (${fmtNum(selectedTotal)})` : "整理全部新内容")}</button>
                  </div>
                </div>
              ` : ""}
            </div>
          ` : ""}
          <div class="pop-wrap">
            <button type="button" class="md-btn ${KN_STATE.showSettings ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-kn-action="toggle-settings" aria-expanded="${KN_STATE.showSettings ? "true" : "false"}">设置</button>
            ${KN_STATE.showSettings ? `
              <div class="pop-menu kn-settings-pop" role="dialog" aria-label="知识库与定时整理设置" tabindex="-1">
                <div class="kn-pop-title">知识库与定时整理设置</div>
                <label class="kn-pop-field">
                  <span>主知识库目录（支持 Obsidian Vault / GitHub / iCloud 本地目录）</span>
                  <input id="knVaultCfgPath" type="text" value="${esc(pathValDraft)}" title="${esc(pathValDraft)}" placeholder="/Users/.../MyKnowledge" />
                </label>
                <label class="kn-pop-field">
                  <span>附加只读本地笔记目录（可选 · 双库挂载，每行一个路径；同路径自动去重）</span>
                  <textarea id="knVaultCfgExtraPaths" class="kn-pop-textarea" rows="2" placeholder="/Users/.../MyObsidianVault">${esc(extraPathsDraft)}</textarea>
                </label>
                <label class="kn-pop-check">
                  <input id="knVaultCfgMcp" type="checkbox" ${mcpDraft ? "checked" : ""} />
                  <span><strong>允许本地 Agent 想起此知识库</strong>（自动按需检索此知识库内容）</span>
                </label>
                <div class="kn-pop-row2">
                  <label class="kn-pop-field">
                    <span>整理触发方式</span>
                    <select id="knVaultCfgMode">
                      <option value="manual" ${trigModeDraft === "manual" ? "selected" : ""}>仅手动触发</option>
                      <option value="daily" ${trigModeDraft === "daily" ? "selected" : ""}>每日定时整理</option>
                      <option value="weekly" ${trigModeDraft === "weekly" ? "selected" : ""}>每周定时整理</option>
                      <option value="idle" ${trigModeDraft === "idle" ? "selected" : ""}>累计素材自动整理</option>
                    </select>
                  </label>
                  <label class="kn-pop-field">
                    <span>打开原文件方式</span>
                    <select id="knVaultCfgOpenMode">
                      <option value="default" ${openModeDraft === "default" ? "selected" : ""}>系统默认应用</option>
                      <option value="obsidian" ${openModeDraft === "obsidian" ? "selected" : ""}>Obsidian</option>
                      <option value="reveal" ${openModeDraft === "reveal" ? "selected" : ""}>在 Finder 定位</option>
                    </select>
                  </label>
                </div>
                ${trigModeDraft === "daily" || trigModeDraft === "weekly" ? `
                  <div class="kn-pop-row3">
                    <label class="kn-pop-field">
                      <span>时</span>
                      <input id="knVaultCfgHour" type="number" min="0" max="23" value="${esc(hourDraft)}" />
                    </label>
                    <label class="kn-pop-field">
                      <span>分</span>
                      <input id="knVaultCfgMin" type="number" min="0" max="59" value="${esc(minDraft)}" />
                    </label>
                    ${trigModeDraft === "weekly" ? `
                      <label class="kn-pop-field">
                        <span>星期</span>
                        <select id="knVaultCfgWeekday">
                          <option value="0" ${weekdayDraft === 0 ? "selected" : ""}>周一</option>
                          <option value="1" ${weekdayDraft === 1 ? "selected" : ""}>周二</option>
                          <option value="2" ${weekdayDraft === 2 ? "selected" : ""}>周三</option>
                          <option value="3" ${weekdayDraft === 3 ? "selected" : ""}>周四</option>
                          <option value="4" ${weekdayDraft === 4 ? "selected" : ""}>周五</option>
                          <option value="5" ${weekdayDraft === 5 ? "selected" : ""}>周六</option>
                          <option value="6" ${weekdayDraft === 6 ? "selected" : ""}>周日</option>
                        </select>
                      </label>
                    ` : `
                      <label class="kn-pop-field">
                        <span>每日上限</span>
                        <input id="knVaultCfgBudget" type="number" min="1" max="20" value="${esc(budgetDraft)}" />
                      </label>
                    `}
                  </div>
                ` : (trigModeDraft === "idle" ? `
                  <div class="kn-pop-row2">
                    <label class="kn-pop-field">
                      <span>每日自动上限（次）</span>
                      <input id="knVaultCfgBudget" type="number" min="1" max="20" value="${esc(budgetDraft)}" />
                    </label>
                    <label class="kn-pop-field">
                      <span>累计触发门槛（篇）</span>
                      <input id="knVaultCfgIdleMin" type="number" min="1" max="30" value="${esc(idleMinDraft)}" />
                    </label>
                  </div>
                ` : "")}
                <label class="kn-pop-field">
                  <span>整理使用的 AI 工具</span>
                  <select id="knVaultCfgRunner">
                    <option value="auto" ${runnerDraft === "auto" ? "selected" : ""}>自动选择可用 AI 工具</option>
                    <option value="agy" ${runnerDraft === "agy" ? "selected" : ""}>Antigravity (agy)</option>
                    <option value="claude" ${runnerDraft === "claude" ? "selected" : ""}>Claude Code</option>
                    <option value="codex" ${runnerDraft === "codex" ? "selected" : ""}>Codex CLI</option>
                    <option value="gemini" ${runnerDraft === "gemini" ? "selected" : ""}>Gemini CLI</option>
                  </select>
                </label>
                <div class="kn-pop-sec">采集来源</div>
                <label class="kn-pop-check">
                  <input id="knCfgVoice" type="checkbox" ${voiceDraft ? "checked" : ""} />
                  <span>语音录音聚类（15 分钟分段）</span>
                </label>
                <label class="kn-pop-check">
                  <input id="knCfgBrowser" type="checkbox" ${browserDraft ? "checked" : ""} />
                  <span>网页精读长文（≥${fmtNum(ccfg.browser_min_chars || 500)} 字）</span>
                </label>
                <label class="kn-pop-check">
                  <input id="knCfgAiChat" type="checkbox" ${aiChatDraft ? "checked" : ""} />
                  <span>AI 对话（含编程/研究会话）</span>
                </label>
                ${ov.configured ? `
                  <div class="kn-pop-maint">
                    <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-open" data-rel-path="" data-open-mode="reveal">打开目录</button>
                    <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-trigger" data-trigger-action="compile" ${isOrg || KN_STATE.busyAction ? "disabled" : ""}>刷新索引</button>
                    <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="vault-fast-lint" ${isOrg || KN_STATE.busyAction ? "disabled" : ""}>${KN_STATE.busyAction === "trigger-lint" ? "检查中…" : "检查断链"}</button>
                  </div>
                  ${KN_STATE.vaultShowLintDetails && lintReport ? `
                    <div class="kn-lint-box ${lintReport.status === "healthy" ? "is-ok" : "is-warn"}" role="status">
                      <div class="kn-lint-head">
                        <span class="tnum">${Number(lintReport.broken_links_count || 0) === 0 && Number(lintReport.orphan_pages_count || 0) === 0
                          ? "本地快速检查通过（不消耗 AI 额度 · 0 断链 · 0 未索引页）"
                          : `发现 ${fmtNum(lintReport.broken_links_count || 0)} 条断链 · ${fmtNum(lintReport.orphan_pages_count || 0)} 篇未索引`}</span>
                        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-toggle-lint" aria-label="收起断链报告">收起</button>
                      </div>
                      ${(lintReport.issues || []).length ? `
                        <div class="kn-lint-list">
                          ${(lintReport.issues || []).slice(0, 8).map((iss) => `
                            <div class="kn-lint-item">
                              <span class="kn-lint-detail">${esc(iss.detail || "")}</span>
                              ${iss.page && iss.kind !== "pending_inbox" ? `
                                <button type="button" class="md-btn md-btn--text md-btn--compact kn-lint-open-btn" title="${esc(iss.page)}" data-kn-action="vault-open" data-rel-path="${esc(iss.page)}" data-open-mode="auto">${esc(iss.page)}</button>
                              ` : ""}
                            </div>
                          `).join("")}
                        </div>
                      ` : ""}
                    </div>
                  ` : ""}
                  ${KN_STATE.vaultLastResult && !KN_STATE.vaultLastResult.ok && KN_STATE.vaultLastResult.canCopyPrompt ? `
                    <div class="kn-org-result is-err" role="status">
                      <div class="kn-org-result-main">
                        <span>${esc(KN_STATE.vaultLastResult.message || "")}</span>
                        <div class="kn-org-result-acts">
                          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-copy-organize-prompt">复制整理指令给 Agent</button>
                        </div>
                      </div>
                      <button type="button" class="md-icon-btn" data-kn-action="vault-dismiss-result" aria-label="关闭提示">${_KN_SVG.close}</button>
                    </div>
                  ` : ""}
                ` : ""}
                <div class="kn-pop-acts">
                  ${ov.configured ? `
                    <button type="button" class="md-btn md-btn--danger md-btn--compact" style="margin-right:auto;" data-kn-action="vault-unbind" ${isOrg || KN_STATE.busyAction ? "disabled" : ""}>${KN_STATE.confirmUnbindVault ? "确认解除绑定" : "解除绑定"}</button>
                  ` : ""}
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-refresh">重新加载目录</button>
                  <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="vault-save-settings">保存</button>
                </div>
              </div>
            ` : ""}
          </div>
        </div>
      </div>
    </header>
  `;

  let bodyHtml = "";
  if (!ov.configured) {
    bodyHtml = `
      <div class="kn-main-scroll">
        <div class="kn-v-onboard">
          <h2 class="kn-atlas-serif">绑定你的本地知识库</h2>
          <p>存储完全归你（GitHub 仓库、iCloud 或任意本地文件夹）。Raw Memory 帮你持续采集高价值记录、按手动或定时节奏触发本机 Agent 整理，并让你的本地 Agent 自动想起这些沉淀。</p>
          <div class="kn-v-path-row">
            <input id="knVaultPathOnboard" class="kn-v-path-input" type="text" value="${esc(KN_STATE.vaultPathDraft || "")}" placeholder="输入本地目录路径，例如 ~/Documents/MyKnowledge" />
          </div>
          <div class="kn-empty-acts">
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="vault-bind-onboard" ${KN_STATE.busyAction ? "disabled" : ""}>绑定已有目录</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-init-onboard" ${KN_STATE.busyAction ? "disabled" : ""}>创建标准知识库结构</button>
          </div>
        </div>
      </div>
    `;
  } else {
    const dataChanged = _knAtlasSyncData(ov);
    const edgeCount = _KN_ATLAS.edges.length;
    const vaultTitle = (storage && storage.name) || "本地知识库";
    const totalPagesCnt = Number(counts.total || pages.length || 0);
    const freshnessLabel = (() => {
      if (ov.days_since_update == null) return "";
      const d = Number(ov.days_since_update);
      if (d <= 0) return totalPagesCnt === 0 ? " · 刚初始化" : " · 今日已整理";
      return ` · ${fmtNum(d)} 天未整理`;
    })();
    const hudMetaHtml = `${fmtNum(totalPagesCnt)} 篇知识 · ${fmtNum(edgeCount)} 条关联${freshnessLabel}${vcfg.mcp_recall_enabled !== false ? " · Agent 已接入" : ""}${isOrg ? ` · <span class="kn-atlas-meta-live"><span class="kn-live-dot" aria-hidden="true"></span>正在整理</span>` : ""}`;
    const listSourcePages = _KN_ATLAS.allPages.length ? _KN_ATLAS.allPages : _KN_ATLAS.pages;
    const listFiltered = KN_STATE.vaultCategory === "logs"
      ? []
      : listSourcePages.filter((p) => KN_STATE.vaultCategory === "all" || p.category === KN_STATE.vaultCategory)
          .slice()
          .sort((a, b) => (b._deg || 0) - (a._deg || 0));
    const localNotes = Array.isArray(ov.local_notes) ? ov.local_notes : [];
    const noteFolders = Array.isArray(ov.folders) ? ov.folders : [];
    const mountedVaults = Array.isArray(ov.mounted_vaults) ? ov.mounted_vaults : [];
    const vaultModeLabel = ov.vault_mode === "dual"
      ? `双库挂载模式 · ${fmtNum(mountedVaults.length || 2)} 个目录`
      : "单库统一模式";
    const listScope = KN_STATE.vaultListScope === "notes" ? "notes" : "structured";
    const activeFolder = KN_STATE.vaultFolderFilter || "all";
    const localNotesFiltered = activeFolder === "all"
      ? localNotes
      : localNotes.filter((n) => String(n.folder || "根目录") === activeFolder);

    const hasInspector = Boolean(
      KN_STATE.vaultSelectedPath &&
      _knFindAnyVaultItem(ov, KN_STATE.vaultSelectedPath)
    );
    const listStageHtml = !isGraphMode ? `
      <div class="kn-atlas-list-stage ${hasInspector ? "has-inspector" : ""}" aria-label="知识列表">
        <div class="kn-atlas-list-inner">
          <div class="kn-atlas-list-head" style="display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:14px;">
            <div class="kn-atlas-title-row">
              <h1 class="kn-atlas-serif kn-atlas-name">${esc(vaultTitle)}</h1>
              <span class="kn-atlas-meta tnum">${hudMetaHtml}</span>
            </div>
            <div class="mv2-search-pill kn-search-pill" style="min-width:210px;max-width:280px;flex:0 1 240px;">
              <span class="mv2-search-ic">${_KN_SVG.search}</span>
              <input
                id="knVaultSearchInput"
                class="mv2-search-input"
                type="search"
                value="${esc(KN_STATE.vaultQuery || "")}"
                placeholder="搜索本地知识库…"
                aria-label="搜索本地知识库"
              />
              ${KN_STATE.vaultQuery ? `<button type="button" class="mv2-search-clear" data-kn-action="vault-clear-search" aria-label="清空搜索">×</button>` : ""}
            </div>
          </div>
          <div class="kn-scope-bar">
            <div class="kn-scope-seg" role="tablist" aria-label="知识浏览范围">
              <button type="button" class="kn-atlas-dock-btn ${listScope === "structured" ? "on" : ""}" role="tab" aria-selected="${listScope === "structured"}" data-kn-action="vault-list-scope" data-scope="structured">结构化知识页 <span class="tnum">${fmtNum(counts.structured_total ?? counts.total ?? pages.length)}</span></button>
              <button type="button" class="kn-atlas-dock-btn ${listScope === "notes" ? "on" : ""}" role="tab" aria-selected="${listScope === "notes"}" data-kn-action="vault-list-scope" data-scope="notes">全部本地笔记 / 目录浏览 <span class="tnum">${fmtNum(counts.local_notes_total ?? localNotes.length)}</span></button>
            </div>
            <span class="kn-vault-mode-pill tnum" data-vault-mode="${esc(ov.vault_mode || "unified")}">${esc(vaultModeLabel)}</span>
          </div>
          ${listScope === "structured" ? `
            <div class="kn-atlas-list-tabs" role="tablist">
              <button type="button" class="kn-atlas-dock-btn ${KN_STATE.vaultCategory === "all" ? "on" : ""}" data-kn-action="vault-cat" data-cat="all">全部 ${fmtNum(counts.total || pages.length)}</button>
              <button type="button" class="kn-atlas-dock-btn ${KN_STATE.vaultCategory === "map" ? "on" : ""}" data-kn-action="vault-cat" data-cat="map">主题地图 ${fmtNum(counts.maps || 0)}</button>
              <button type="button" class="kn-atlas-dock-btn ${KN_STATE.vaultCategory === "concept" ? "on" : ""}" data-kn-action="vault-cat" data-cat="concept">概念 ${fmtNum(counts.concepts || 0)}</button>
              <button type="button" class="kn-atlas-dock-btn ${KN_STATE.vaultCategory === "connection" ? "on" : ""}" data-kn-action="vault-cat" data-cat="connection">关联 ${fmtNum(counts.connections || 0)}</button>
              <button type="button" class="kn-atlas-dock-btn ${KN_STATE.vaultCategory === "logs" ? "on" : ""}" data-kn-action="vault-cat" data-cat="logs">更新日志</button>
            </div>
            ${KN_STATE.vaultCategory === "logs" ? (
              logs.length ? logs.map((lg) => `
                <article class="kn-log-card">
                  <div class="kn-log-head">
                    <strong class="kn-atlas-serif">${_knRenderInlineMd(lg.title)}</strong>
                    <span class="kn-atlas-meta tnum">${esc(lg.date)}</span>
                  </div>
                  ${lg.finding ? `<div class="kn-stage-item-sub">${_knRenderInlineMd(lg.finding)}</div>` : ""}
                </article>
              `).join("") : `<div class="kn-rail-empty">暂无更新日志。</div>`
            ) : (
              listFiltered.length ? listFiltered.map((pg) => `
                <div class="kn-atlas-list-row" data-kn-action="vault-select-page" data-rel-path="${esc(pg.rel_path)}">
                  <div class="kn-atlas-list-main">
                    <div class="kn-atlas-list-title-wrap">
                      <span class="kn-atlas-dot ${pg.category === "map" || (pg._deg || 0) >= 13 ? "is-hub" : "is-concept"}"></span>
                      <span class="kn-atlas-serif kn-atlas-list-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(pg.title || "", 120) : (pg.title || ""))}</span>
                    </div>
                    <span class="kn-atlas-list-sum">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(pg.summary || "", 180) : (pg.summary || ""))}</span>
                  </div>
                  <div class="kn-atlas-list-right tnum">
                    <button type="button" class="md-btn md-btn--outlined md-btn--compact kn-atlas-list-open" data-kn-action="vault-open" data-rel-path="${esc(pg.rel_path)}" data-open-mode="auto">打开原文件</button>
                    <span>${fmtNum(pg._deg || 0)} 条关联</span>
                  </div>
                </div>
              `).join("") : `<div class="kn-rail-empty">
                <div>${KN_STATE.vaultQuery ? `没有找到与「${esc(KN_STATE.vaultQuery)}」匹配的知识笔记。` : "当前分类暂无知识笔记。"}</div>
                ${KN_STATE.vaultQuery ? `<div style="margin-top:10px;"><button type="button" class="md-btn md-btn--tonal md-btn--compact" data-kn-action="vault-clear-search">清空搜索</button></div>` : ""}
              </div>`
            )}
          ` : `
            <div class="kn-folder-strip" role="tablist" aria-label="本地目录筛选">
              <button type="button" class="kn-atlas-dock-btn ${activeFolder === "all" ? "on" : ""}" data-kn-action="vault-folder-filter" data-folder="all">全部目录 ${fmtNum(localNotes.length)}</button>
              ${noteFolders.map((fld) => `
                <button type="button" class="kn-atlas-dock-btn ${activeFolder === fld.folder ? "on" : ""}" data-kn-action="vault-folder-filter" data-folder="${esc(fld.folder)}">${esc(fld.folder)} <span class="tnum">${fmtNum(fld.count || 0)}</span></button>
              `).join("")}
            </div>
            ${localNotesFiltered.length ? localNotesFiltered.map((nt) => `
              <div class="kn-atlas-list-row kn-note-list-row ${KN_STATE.vaultSelectedPath === nt.rel_path ? "is-selected" : ""}" data-kn-action="vault-select-page" data-rel-path="${esc(nt.rel_path)}">
                <div class="kn-atlas-list-main">
                  <div class="kn-atlas-list-title-wrap">
                    <span class="kn-atlas-dot ${nt.is_structured_wiki ? "is-hub" : "is-concept"}"></span>
                    <span class="kn-atlas-serif kn-atlas-list-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(nt.title || "", 120) : (nt.title || ""))}</span>
                  </div>
                  <div class="kn-note-meta-line">
                    <span class="kn-note-folder-chip">${esc(nt.folder || "根目录")}</span>
                    ${nt.is_daily_note ? `<span class="kn-note-tag-chip">每日笔记</span>` : ""}
                    ${nt.source_vault_id && nt.source_vault_id !== "primary" ? `<span class="kn-note-tag-chip">只读挂载 · ${esc(nt.source_vault_name || "")}</span>` : ""}
                    <span class="kn-atlas-list-sum">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(nt.summary || nt.display_path || "", 180) : (nt.summary || nt.display_path || ""))}</span>
                  </div>
                </div>
                <div class="kn-atlas-list-right tnum">
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact kn-atlas-list-open" data-kn-action="vault-open" data-rel-path="${esc(nt.rel_path)}" data-open-mode="obsidian">在 Obsidian 中打开 ↗</button>
                  <span>${esc(nt.updated_date || "")}</span>
                </div>
              </div>
            `).join("") : `<div class="kn-rail-empty">
              <div>${KN_STATE.vaultQuery ? `没有找到与「${esc(KN_STATE.vaultQuery)}」匹配的本地笔记。` : "当前目录下暂无可读的本地 Markdown 笔记。可在右上角「设置」中挂载额外 Obsidian 笔记目录。"}</div>
            </div>`}
          `}
        </div>
      </div>
    ` : "";

    const emptyAtlasCtaHtml = (isGraphMode && pages.length === 0) ? `
      <div class="kn-atlas-empty-wrap">
        <div class="kn-atlas-empty-card">
          <h2 class="kn-atlas-serif">${KN_STATE.vaultQuery ? `没有找到与「${esc(KN_STATE.vaultQuery)}」匹配的知识笔记` : "知识库已就绪，还没有知识笔记"}</h2>
          <p>${KN_STATE.vaultQuery
            ? "试试换个关键词，或清空当前搜索词查看完整知识星图。"
            : (totalPending > 0
                ? `已检测到 ${fmtNum(totalPending)} 项待整理新素材，可一键整理编入知识库，或直接在本地目录写入 Markdown 笔记。`
                : "把笔记放进本地目录（支持标准 Obsidian / Markdown 目录结构），或等待语音与网页精读自动采集后在右上角「待整理」中编入。")}</p>
          <div class="kn-empty-acts">
            ${KN_STATE.vaultQuery
              ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-kn-action="vault-clear-search">清空搜索</button>`
              : (totalPending > 0
                  ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-kn-action="vault-toggle-inbox">查看待整理 (${fmtNum(totalPending)})</button>`
                  : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="vault-open" data-rel-path="" data-open-mode="reveal">打开本地目录</button>`)}
            ${KN_STATE.vaultQuery
              ? ""
              : (totalPending > 0
                  ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-open" data-rel-path="" data-open-mode="reveal">打开本地目录</button>`
                  : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="vault-refresh">重新扫描</button>`)}
          </div>
        </div>
      </div>
    ` : "";

    bodyHtml = `
      <section class="kn-atlas-stage" aria-label="个人知识星图">
        <canvas id="knAtlasCanvas" class="kn-atlas-canvas ${isGraphMode ? "" : "is-hidden"}"></canvas>
        ${emptyAtlasCtaHtml}
        ${listStageHtml}

        ${isGraphMode ? `
          <div class="kn-atlas-title-hud">
            <div class="kn-atlas-title-row">
              <h1 class="kn-atlas-serif kn-atlas-name">${esc(vaultTitle)}</h1>
              <span class="kn-atlas-meta tnum">${hudMetaHtml}</span>
              ${_KN_ATLAS.truncatedCount > 0 ? `<span class="kn-atlas-overflow-badge tnum" data-kn-overflow-badge="1" title="星图优先展示核心高关联节点，完整内容可在列表查看">星图展示核心 ${fmtNum(_KN_ATLAS.pages.length)} / ${fmtNum(_KN_ATLAS.totalPageCount)} 篇</span>` : ""}
              ${KN_STATE.vaultQuery ? `<button type="button" class="ma-active-chip" style="pointer-events:auto;" data-kn-action="vault-clear-search" title="清空知识库搜索筛选"><span>筛选：${esc(KN_STATE.vaultQuery)}</span><span aria-hidden="true">×</span></button>` : ""}
            </div>
          </div>
        ` : ""}

        ${isGraphMode && pages.length > 0 ? `
          <div class="kn-atlas-legend" aria-hidden="true">
            <span class="kn-atlas-legend-item"><span class="kn-atlas-dot is-hub"></span>主题 / 枢纽</span>
            <span class="kn-atlas-legend-item"><span class="kn-atlas-dot is-concept"></span>概念</span>
            <span class="kn-atlas-legend-item"><span class="kn-atlas-dot is-focus"></span>当前焦点</span>
          </div>
        ` : ""}

        <div class="kn-atlas-dock-wrap">
          <div class="kn-atlas-dock" role="tablist" aria-label="视图切换">
            <button type="button" class="kn-atlas-dock-btn ${isGraphMode ? "on" : ""}" role="tab" aria-selected="${isGraphMode}" data-kn-action="vault-mode" data-view-mode="graph">星图</button>
            <button type="button" class="kn-atlas-dock-btn ${!isGraphMode ? "on" : ""}" role="tab" aria-selected="${!isGraphMode}" data-kn-action="vault-mode" data-view-mode="list">列表</button>
            ${isGraphMode && pages.length > 0 ? `
              <span class="kn-atlas-dock-sep" aria-hidden="true"></span>
              <button type="button" class="kn-atlas-dock-btn" data-kn-action="vault-recenter">居中</button>
            ` : ""}
          </div>
        </div>

        <div id="knAtlasInspectorSlot">${_knAtlasRenderInspectorHtml(ov)}</div>
      </section>
    `;

    // Post-mount Canvas setup scheduled synchronously after DOM patch below
    el.__knAtlasNeedFit = dataChanged;
  }

  const html = `<div class="kn-shell">${headerHtml}${bodyHtml}</div>`;
  if (typeof patchInnerHtmlPreservingState === "function") {
    patchInnerHtmlPreservingState(el, html);
  } else {
    el.innerHTML = html;
  }
  _knBindEvents(el);
  _knSyncOrganizingTimers(activeOrg);

  if (ov.configured && isGraphMode) {
    const canvas = document.getElementById("knAtlasCanvas");
    if (canvas) {
      if (!_KN_ATLAS.nodes.length) {
        _knAtlasStopLoop();
        _knAtlasDisconnectResizeObserver();
        _knAtlasDrawFrame();
      } else {
        if (el.__knAtlasNeedFit || (_KN_ATLAS.scale === 1 && _KN_ATLAS.panX === 0 && _KN_ATLAS.panY === 0)) {
          _knAtlasFitAll(canvas, true);
          el.__knAtlasNeedFit = false;
        }
        _knAtlasBindCanvas();
        _knAtlasAttachResizeObserver(canvas);
        const needsMore = _knAtlasDrawFrame();
        if (needsMore) _knAtlasStartLoop();
      }
    }
  } else {
    _knAtlasStopLoop();
    _knAtlasDisconnectResizeObserver();
  }
}

function renderKnowledge() {
  const el = document.getElementById("tab-knowledge");
  if (!el) return;
  if (KN_STATE.vaultAvailable && KN_STATE.vaultOverview) {
    renderKnowledgeVaultView(el);
    return;
  }
  _knAtlasStopLoop();
  _knAtlasDisconnectResizeObserver();

  const st = KN_STATE.status || {};
  const cfg = st.config || {
    idle_minutes: 20,
    nightly_hour: 23,
    nightly_minute: 30,
    daily_llm_budget: 4,
    batch_size: 4,
    include_voice_clusters: true,
    include_browser_reads: true,
    browser_min_chars: 500,
    git_auto_commit: true,
    runner_mode: "auto",
  };
  const budget = st.budget || {
    used_today: 0,
    daily_limit: Number(cfg.daily_llm_budget || 4),
    remaining: Number(cfg.daily_llm_budget || 4),
    batch_size: Number(cfg.batch_size || 4),
  };
  const listData = KN_STATE.listData || { items: [], draft_count: 0, archived_count: 0, total: 0 };
  const listItems = Array.isArray(listData.items) ? listData.items : [];
  const card = KN_STATE.selectedCardId ? (KN_STATE.cardCache[KN_STATE.selectedCardId] || null) : null;
  const isDraft = Boolean(card && card.status === "draft");

  // Render active pure-SVG diagram
  let diagramRes = { svg: "", nodeCount: 0 };
  if (card && window.RawKnowledgeDiagram) {
    if (KN_STATE.diagramView === "infographic") {
      diagramRes = window.RawKnowledgeDiagram.renderInfographic(card, {
        mode: isDraft ? "draft" : "final",
        query: KN_STATE.query,
        selectedItemId: KN_STATE.selectedItemId,
      });
    } else if (KN_STATE.diagramView === "ego") {
      const egoData = KN_STATE.egoCache[card.id] || {
        center: card,
        strong: (card.links || []).filter((l) => l.strength === "strong").slice(0, 4),
        weak: (card.links || []).filter((l) => l.strength === "weak").slice(0, 4),
      };
      diagramRes = window.RawKnowledgeDiagram.renderEgoGraph(egoData, {
        query: KN_STATE.query,
        selectedPeerId: KN_STATE.selectedPeerId,
      });
    } else {
      diagramRes = window.RawKnowledgeDiagram.renderMindTree(card, {
        mode: isDraft ? "draft" : "final",
        collapsedBranches: KN_STATE.collapsedBranches,
        query: KN_STATE.query,
        selectedItemId: KN_STATE.selectedItemId,
      });
    }
  }

  const headerHtml = `
    <header class="ma-topbar kn-topbar">
      <div class="kn-header-inner">
        <div class="kn-header-l">
          <div class="mv2-title-group">
            <h1 class="mv2-title" style="margin:0;">知识库</h1>
          </div>
          <div class="md-seg kn-view-seg" role="tablist" aria-label="知识图视图">
            <button type="button" class="md-seg-btn ${KN_STATE.diagramView === "mindtree" ? "on" : ""}" role="tab" aria-selected="${KN_STATE.diagramView === "mindtree"}" data-kn-action="set-diagram" data-diagram="mindtree">思维脉络图</button>
            <button type="button" class="md-seg-btn ${KN_STATE.diagramView === "infographic" ? "on" : ""}" role="tab" aria-selected="${KN_STATE.diagramView === "infographic"}" data-kn-action="set-diagram" data-diagram="infographic">因果信息图</button>
            <button type="button" class="md-seg-btn ${KN_STATE.diagramView === "ego" ? "on" : ""}" role="tab" aria-selected="${KN_STATE.diagramView === "ego"}" data-kn-action="set-diagram" data-diagram="ego">关联演化</button>
          </div>
        </div>

        <div class="kn-header-r">
          <div class="mv2-search-pill kn-search-pill">
            <span class="mv2-search-ic">${_KN_SVG.search}</span>
            <input
              id="knSearchInput"
              class="mv2-search-input"
              type="search"
              value="${esc(KN_STATE.query || "")}"
              placeholder="搜索知识结论、课题或观点…"
              aria-label="搜索知识图卡"
            />
            ${KN_STATE.query ? `<button type="button" class="mv2-search-clear" data-kn-action="clear-search" aria-label="清空搜索">×</button>` : ""}
          </div>
          <button type="button" class="md-btn ${KN_STATE.showCandidates ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-kn-action="toggle-candidates">+ 选取上下文</button>
          <div class="pop-wrap">
            <button type="button" class="md-btn ${KN_STATE.showSettings ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-kn-action="toggle-settings" aria-expanded="${KN_STATE.showSettings ? "true" : "false"}">${cfg.enabled === false ? "自动整理 · 已暂停" : `自动整理 · ${fmtNum(cfg.idle_minutes || 20)} 分钟`}</button>
            ${KN_STATE.showSettings ? `
              <div class="pop-menu kn-settings-pop" role="dialog" aria-label="知识自动收口设置" tabindex="-1">
                <div class="kn-pop-title">自动收口、省流合批与输入范围</div>
                <label class="kn-pop-check">
                  <input id="knCfgEnabled" type="checkbox" ${cfg.enabled !== false ? "checked" : ""} />
                  <span><strong>开启自动后台提炼</strong>（关闭后仅手动触发）</span>
                </label>
                <div class="kn-budget-pill tnum">
                  <span>今日 AI 合批：<strong>${fmtNum(budget.used_today || 0)} / ${fmtNum(budget.daily_limit || cfg.daily_llm_budget || 4)}</strong> 次</span>
                  <span>剩余 ${fmtNum(budget.remaining ?? 0)} 次</span>
                </div>
                <div class="kn-pop-row2">
                  <label class="kn-pop-field">
                    <span>每日 AI 上限（次）</span>
                    <input id="knCfgDailyBudget" type="number" min="1" max="30" value="${esc(cfg.daily_llm_budget ?? 4)}" />
                  </label>
                  <label class="kn-pop-field">
                    <span>单次合批条数</span>
                    <input id="knCfgBatchSize" type="number" min="1" max="6" value="${esc(cfg.batch_size ?? 4)}" />
                  </label>
                </div>
                <div class="kn-pop-row3">
                  <label class="kn-pop-field">
                    <span>静默（分）</span>
                    <input id="knCfgIdle" type="number" min="5" max="180" value="${esc(cfg.idle_minutes || 20)}" />
                  </label>
                  <label class="kn-pop-field">
                    <span>兜底（时）</span>
                    <input id="knCfgHour" type="number" min="0" max="23" value="${esc(cfg.nightly_hour ?? 23)}" />
                  </label>
                  <label class="kn-pop-field">
                    <span>分</span>
                    <input id="knCfgMin" type="number" min="0" max="59" value="${esc(cfg.nightly_minute ?? 30)}" />
                  </label>
                </div>
                <div class="kn-pop-sec">输入渠道范围</div>
                <label class="kn-pop-check">
                  <input id="knCfgAiChat" type="checkbox" ${cfg.include_ai_chat !== false ? "checked" : ""} />
                  <span>AI 对话（含编程/任务会话）</span>
                </label>
                <label class="kn-pop-check">
                  <input id="knCfgVoice" type="checkbox" ${cfg.include_voice_clusters !== false ? "checked" : ""} />
                  <span>语音录音独立成卡（15 分钟聚类）</span>
                </label>
                <label class="kn-pop-check">
                  <input id="knCfgBrowser" type="checkbox" ${cfg.include_browser_reads !== false ? "checked" : ""} />
                  <span>网页精读长文独立成卡（≥${fmtNum(cfg.browser_min_chars || 500)} 字）</span>
                </label>
                <label class="kn-pop-field">
                  <span>提炼模式</span>
                  <select id="knCfgRunner">
                    <option value="auto" ${cfg.runner_mode === "auto" ? "selected" : ""}>自动（本机 AI 工具合批省流）</option>
                    <option value="deterministic" ${cfg.runner_mode === "deterministic" ? "selected" : ""}>本地快速规则提取（不消耗 AI 额度）</option>
                    <option value="claude" ${cfg.runner_mode === "claude" ? "selected" : ""}>Claude 后台静默整理</option>
                    <option value="codex" ${cfg.runner_mode === "codex" ? "selected" : ""}>Codex 后台静默整理</option>
                    <option value="gemini" ${cfg.runner_mode === "gemini" ? "selected" : ""}>Gemini 后台静默整理</option>
                    <option value="agy" ${cfg.runner_mode === "agy" ? "selected" : ""}>Antigravity 后台静默整理</option>
                  </select>
                </label>
                <label class="kn-pop-check">
                  <input id="knCfgGit" type="checkbox" ${cfg.git_auto_commit ? "checked" : ""} />
                  <span>归档后自动提交 Git 记录</span>
                </label>
                ${st.skill && st.skill.source_path ? `
                  <button type="button" class="kn-skill-row" data-kn-action="copy-skill-path" data-skill-path="${esc(st.skill.source_path)}" title="点击复制本地 SKILL.md 路径，可直接编辑自定义提炼口味">
                    <span>提炼规范：<code>raw-memory-knowledge/SKILL.md</code></span>
                    <span class="kn-skill-copy">复制路径</span>
                  </button>
                ` : ""}
                <div class="kn-pop-acts">
                  ${Number(listData.draft_count || 0) > 0 ? `
                    <button type="button" class="md-btn md-btn--danger md-btn--compact" data-kn-action="clear-drafts" ${KN_STATE.busyAction ? "disabled" : ""}>${KN_STATE.confirmClearDrafts ? `确认清空 ${fmtNum(listData.draft_count)} 张草稿` : `清空草稿 (${fmtNum(listData.draft_count)})`}</button>
                  ` : ""}
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="scan-now" ${KN_STATE.busyAction ? "disabled" : ""}>立即扫描</button>
                  <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="save-settings">保存</button>
                </div>
              </div>
            ` : ""}
          </div>
          ${card && !isDraft ? `
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="export-png">导出 PNG</button>
          ` : `
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-kn-action="scan-now" ${KN_STATE.busyAction ? "disabled" : ""}>${KN_STATE.busyAction === "scan" ? "扫描中…" : "扫描收口"}</button>
          `}
        </div>
      </div>
    </header>
  `;

  const leftRailHtml = `
    <aside class="kn-rail" aria-label="知识卡片索引">
      <div class="kn-rail-filters">
        <div class="md-seg kn-status-seg" role="tablist">
          <button type="button" class="md-seg-btn ${KN_STATE.statusFilter === "all" ? "on" : ""}" data-kn-action="set-status" data-status="all">全部 ${fmtNum((listData.draft_count || 0) + (listData.archived_count || 0))}</button>
          <button type="button" class="md-seg-btn ${KN_STATE.statusFilter === "draft" ? "on" : ""}" data-kn-action="set-status" data-status="draft">待收口 ${fmtNum(listData.draft_count || 0)}</button>
          <button type="button" class="md-seg-btn ${KN_STATE.statusFilter === "archived" ? "on" : ""}" data-kn-action="set-status" data-status="archived">已收纳 ${fmtNum(listData.archived_count || 0)}</button>
        </div>
        <div class="kn-chip-row">
          <button type="button" class="md-chip ${KN_STATE.strengthFilter === "strong" ? "on" : ""}" data-kn-action="toggle-strength" data-strength="strong">强关联</button>
          <button type="button" class="md-chip ${KN_STATE.strengthFilter === "weak" ? "on" : ""}" data-kn-action="toggle-strength" data-strength="weak">弱关联</button>
          <button type="button" class="md-chip ${KN_STATE.sourceFilter === "ai_chat" ? "on" : ""}" data-kn-action="toggle-source" data-source="ai_chat">AI 对话</button>
          <button type="button" class="md-chip ${KN_STATE.sourceFilter === "voice" ? "on" : ""}" data-kn-action="toggle-source" data-source="voice">语音</button>
          <button type="button" class="md-chip ${KN_STATE.sourceFilter === "browser" ? "on" : ""}" data-kn-action="toggle-source" data-source="browser">网页</button>
        </div>
      </div>

      <div class="kn-rail-scroll">
        ${KN_STATE.loading && !listItems.length
          ? `<div class="kn-rail-empty">正在加载知识索引…</div>`
          : (listItems.length
              ? listItems.map((it) => {
                  const isOn = card && card.id === it.id && !KN_STATE.showCandidates;
                  return `
                    <button type="button" class="kn-rail-item ${isOn ? "on" : ""}" data-kn-action="select-card" data-card-id="${esc(it.id)}">
                      <div class="kn-rail-item-top">
                        <span class="kn-rail-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(it.title || "", 100) : (it.title || ""))}</span>
                        <span class="kn-state-dot ${it.status === "draft" ? "is-draft" : "is-archived"}" title="${it.status === "draft" ? "待勾选收口" : "已收纳"}"></span>
                      </div>
                      <div class="kn-rail-conc">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(it.conclusion || "", 140) : (it.conclusion || ""))}</div>
                      <div class="kn-rail-meta">
                        <span>${it.card_type_label ? `${esc(it.card_type_label)} · ` : ""}${esc((it.source_labels || []).slice(0, 2).join(" · ") || "上下文")}${it.project ? ` · ${esc(it.project)}` : ""}</span>
                        <span class="tnum">${it.strong_count > 0 ? `强 ${it.strong_count} · ` : ""}${esc(it.date || "")}</span>
                      </div>
                    </button>
                  `;
                }).join("")
              : `<div class="kn-rail-empty">
                   <strong>${KN_STATE.query ? "没有搜到匹配的知识图卡" : "还没有知识图卡"}</strong>
                   <p>${KN_STATE.query ? "试试换个关键词，或清空上方筛选条件。" : "点「扫描收口」自动发现静默超过 20 分钟的多源上下文，或直接挑选近期上下文生成。"}</p>
                 </div>`)}
      </div>
    </aside>
  `;

  let mainStageHtml = "";
  if (KN_STATE.showCandidates) {
    const cands = KN_STATE.candidates || [];
    mainStageHtml = `
      <div class="kn-stage-card kn-cand-panel">
        <div class="kn-stage-head">
          <div>
            <h2 class="kn-stage-title">从全部采集来源选取生成知识图卡</h2>
            <div class="kn-stage-sub">覆盖 AI 对话、语音录音、网页阅读、剪贴板与连接器上下文 · 默认静默 20 分钟自动生成，也可随时手动触发</div>
          </div>
          <div class="kn-stage-acts">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="scan-now" ${KN_STATE.busyAction ? "disabled" : ""}>自动扫描已静默</button>
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="toggle-candidates">返回图卡</button>
          </div>
        </div>
        <div class="kn-cand-list">
          ${cands.length ? cands.map((c) => `
            <div class="kn-cand-row">
              <div class="kn-cand-info">
                <div class="kn-cand-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(c.title || "", 120) : (c.title || ""))}</div>
                <div class="kn-cand-meta">${esc(_knSourceDisplayLabel(c.source_label, c.source))}${c.project ? ` · ${esc(c.project)}` : ""} · ${fmtNum(c.event_count)} 条记录 · ${c.idle_ready ? `已静默 ${fmtNum(c.idle_minutes_ago)} 分钟` : "近期活跃"}</div>
              </div>
              <button
                type="button"
                class="md-btn md-btn--tonal md-btn--compact"
                data-kn-action="gen-candidate"
                data-episode-id="${esc(c.episode_id || "")}"
                data-voice-cluster-id="${esc(c.voice_cluster_id || "")}"
                data-raw-id="${esc(c.raw_id || "")}"
                ${KN_STATE.busyAction ? "disabled" : ""}
              >生成重点图</button>
            </div>
          `).join("") : `<div class="kn-empty-stage">近 72 小时暂无未整理的上下文候选。与 AI 对话、录音或精读文章后，静默 20 分钟将自动出现在这里。</div>`}
        </div>
      </div>
    `;
  } else if (card) {
    const accCnt = (card.items || []).filter((x) => x.state === "accepted").length;
    mainStageHtml = `
      <div class="kn-stage-card">
        <div class="kn-stage-head">
          <div class="kn-stage-head-l">
            <div class="kn-stage-title-row">
              <h2 class="kn-stage-title" title="${esc(card.title)}">${esc(card.title)}</h2>
              <span class="kn-pill-tag ${isDraft ? "is-warn" : "is-ok"}">${isDraft ? "待勾选收口" : "已收纳"}</span>
              ${card.card_type_label ? `<span class="kn-pill-tag is-accent">${esc(card.card_type_label)}</span>` : ""}
              ${card.project ? `<span class="kn-pill-tag">${esc(card.project)}</span>` : ""}
              ${(card.source_labels || []).map((s) => `<span class="kn-pill-tag">${esc(s)}</span>`).join("")}
            </div>
            <div class="kn-stage-sub tnum">
              ${esc(card.date)} · 已选 ${fmtNum(accCnt)}/${fmtNum((card.items || []).length)} 条要点 · ${card.extractor && card.extractor !== "deterministic" ? `AI 提炼 (${esc(card.extractor)})` : "本地规则提取"}
            </div>
          </div>
          <div class="kn-stage-acts">
            ${isDraft ? `<button type="button" class="md-btn ${card.extractor === "deterministic" ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-kn-action="resynthesize-card" data-card-id="${esc(card.id)}" ${KN_STATE.busyAction ? "disabled" : ""}>${KN_STATE.busyAction === "resynth" ? "提炼中…" : "AI 提炼"}</button>` : ""}
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="toggle-markdown">本地 .md</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="export-svg">SVG</button>
            ${isDraft ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="export-png">PNG</button>` : ""}
            ${!isDraft ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="reopen-card" data-card-id="${esc(card.id)}">调整勾选</button>` : ""}
          </div>
        </div>

        <div class="kn-canvas-stage">
          <div class="kn-svg-viewport" id="knSvgViewport" data-kn-backdrop="1">
            ${diagramRes.svg}
          </div>
          ${_knRenderOverlayDrawerHtml(card)}
        </div>

        ${isDraft ? `
          <div class="kn-draft-bar">
            <div class="kn-draft-bar-l">
              <input id="knNoteInput" class="kn-note-input" type="text" value="${esc(KN_STATE.noteDraft || "")}" placeholder="顺手补一句个人思考或批注（可选）…" aria-label="个人批注" />
              <label class="kn-sync-check">
                <input id="knSyncAiCheck" type="checkbox" ${KN_STATE.syncToAiDraft ? "checked" : ""} />
                <span>顺便同步给 AI 记住</span>
              </label>
            </div>
            <div class="kn-draft-bar-r">
              <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="bulk-select" data-mode="smart">预选核心</button>
              <button type="button" class="md-btn md-btn--text md-btn--compact" data-kn-action="bulk-select" data-mode="none">清空</button>
              <button type="button" class="md-btn md-btn--danger md-btn--compact" data-kn-action="dismiss-card" data-card-id="${esc(card.id)}" ${KN_STATE.busyAction ? "disabled" : ""}>忽略</button>
              <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="archive-card" data-card-id="${esc(card.id)}" ${KN_STATE.busyAction || accCnt === 0 ? "disabled" : ""}>${KN_STATE.busyAction === "archive" ? "收纳中…" : `收纳并生成重点图 (${fmtNum(accCnt)}) ✓`}</button>
            </div>
          </div>
        ` : ""}

        ${_knRenderQuietFooterHtml(card)}
      </div>
    `;
  } else {
    mainStageHtml = `
      <div class="kn-stage-card kn-empty-hero">
        <h2>「知识」—— 面向你的认知沉淀与检索回顾</h2>
        <p>自动剥离杂乱的项目流水账与工程日志，把分散在 AI 讨论、语音思考和深度阅读里的概念、底层机理、可复用原则与个人感受，提炼成清晰可勾选的纯矢量知识图卡，沉淀进本地独立 Markdown 与关联认知演化网。</p>
        <div class="kn-empty-acts">
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-kn-action="scan-now" ${KN_STATE.busyAction ? "disabled" : ""}>扫描并生成近期图卡</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-kn-action="toggle-candidates">手动选取上下文</button>
        </div>
      </div>
    `;
  }

  const html = `
    <div class="kn-shell">
      ${headerHtml}
      <div class="kn-body">
        ${leftRailHtml}
        <div class="kn-main-col">
          <div class="kn-main-scroll">${mainStageHtml}</div>
        </div>
      </div>
    </div>
  `;

  if (typeof patchInnerHtmlPreservingState === "function") {
    patchInnerHtmlPreservingState(el, html);
  } else {
    el.innerHTML = html;
  }
  _knBindEvents(el);
}

function _knDismissOpenPopovers(restoreFocus = true) {
  if (!KN_STATE.vaultShowInbox && !KN_STATE.showSettings) return false;
  const restoreSel = KN_STATE.vaultShowInbox
    ? '[data-kn-action="vault-toggle-inbox"]'
    : '[data-kn-action="toggle-settings"]';
  KN_STATE.vaultShowInbox = false;
  KN_STATE.showSettings = false;
  KN_STATE.confirmClearDrafts = false;
  KN_STATE.confirmUnbindVault = false;
  renderKnowledge();
  if (restoreFocus && typeof document !== "undefined") {
    const tabEl = document.getElementById("tab-knowledge");
    const triggerBtn = tabEl ? tabEl.querySelector(restoreSel) : null;
    if (triggerBtn && typeof triggerBtn.focus === "function") {
      try { triggerBtn.focus(); } catch (_) {}
    }
  }
  return true;
}

function _knBindEvents(host) {
  if (typeof document !== "undefined" && !document.__knPopoverEscBound) {
    document.__knPopoverEscBound = true;
    document.addEventListener("keydown", (ev) => {
      if (STATE.tab !== "knowledge" || ev.key !== "Escape") return;
      if (KN_STATE.vaultShowInbox || KN_STATE.showSettings) {
        ev.preventDefault();
        ev.stopPropagation();
        _knDismissOpenPopovers(true);
      }
    });
  }
  if (!host || host.dataset.knBound === "1") return;
  host.dataset.knBound = "1";

  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (t.id === "knSearchInput") {
      KN_STATE.query = t.value;
      clearTimeout(_knSearchTimer);
      _knSearchTimer = setTimeout(() => loadKnowledge({ silent: true }), 180);
    } else if (t.id === "knVaultSearchInput") {
      KN_STATE.vaultQuery = t.value;
      clearTimeout(_knSearchTimer);
      _knSearchTimer = setTimeout(() => loadKnowledgeVaultOverview(), 160);
    } else if (t.id === "knVaultPathOnboard") {
      KN_STATE.vaultPathDraft = t.value;
    } else if (t.id === "knVaultCfgPath" || t.id === "knVaultCfgHour" || t.id === "knVaultCfgMin" || t.id === "knVaultCfgBudget" || t.id === "knVaultCfgIdleMin") {
      _knCaptureVaultSettingsDraft();
    } else if (t.id === "knNoteInput") {
      KN_STATE.noteDraft = t.value;
    } else if (t.id === "knCfgAllowlistExtra") {
      KN_STATE.settingsDraftExtraKeywords = t.value;
    }
  });

  host.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (t.id === "knSyncAiCheck") {
      KN_STATE.syncToAiDraft = Boolean(t.checked);
    } else if (t.id === "knVaultCfgMode") {
      _knCaptureVaultSettingsDraft();
      KN_STATE.vaultTriggerModeDraft = String(t.value || "manual");
      if (KN_STATE.vaultSettingsDraft) KN_STATE.vaultSettingsDraft.trigger_mode = KN_STATE.vaultTriggerModeDraft;
      renderKnowledge();
    } else if (
      t.id === "knVaultCfgMcp" ||
      t.id === "knVaultCfgOpenMode" ||
      t.id === "knVaultCfgWeekday" ||
      t.id === "knVaultCfgRunner" ||
      t.id === "knCfgVoice" ||
      t.id === "knCfgBrowser" ||
      t.id === "knCfgAiChat"
    ) {
      _knCaptureVaultSettingsDraft();
    } else if (t.hasAttribute("data-kn-vault-target")) {
      const rp = String(t.getAttribute("data-kn-vault-target") || "");
      if (rp) {
        KN_STATE.vaultSelectedTargets[rp] = Boolean(t.checked);
        renderKnowledge();
      }
    } else if (t.hasAttribute("data-kn-raw-target")) {
      const rk = String(t.getAttribute("data-kn-raw-target") || "");
      if (rk) {
        KN_STATE.vaultSelectedRawKeys[rk] = Boolean(t.checked);
        renderKnowledge();
      }
    }
  });

  host.addEventListener("keydown", (ev) => {
    if (STATE.tab !== "knowledge") return;
    if (ev.key === "Escape" && (KN_STATE.vaultShowInbox || KN_STATE.showSettings)) {
      ev.preventDefault();
      ev.stopPropagation();
      _knDismissOpenPopovers(true);
      return;
    }
    const t = ev.target;
    if (t instanceof Element && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT")) {
      if (t.id === "knNoteInput" && (ev.metaKey || ev.ctrlKey) && ev.key === "Enter" && KN_STATE.selectedCardId) {
        ev.preventDefault();
        archiveActiveKnowledgeCard(KN_STATE.selectedCardId);
      }
      return;
    }
    const card = KN_STATE.selectedCardId ? KN_STATE.cardCache[KN_STATE.selectedCardId] : null;
    if (!card || !Array.isArray(card.items) || !card.items.length) return;
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const idx = card.items.findIndex((x) => x.id === KN_STATE.selectedItemId);
      const nextIdx = ev.key === "ArrowDown"
        ? (idx < 0 ? 0 : (idx + 1) % card.items.length)
        : (idx <= 0 ? card.items.length - 1 : idx - 1);
      KN_STATE.selectedItemId = card.items[nextIdx].id;
      renderKnowledge();
    } else if (ev.key === " " && card.status === "draft" && KN_STATE.selectedItemId) {
      ev.preventDefault();
      toggleKnowledgeItemState(card.id, KN_STATE.selectedItemId);
    } else if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter" && card.status === "draft") {
      ev.preventDefault();
      archiveActiveKnowledgeCard(card.id);
    }
  });

  host.addEventListener("click", (ev) => {
    const target = ev.target;
    if (!(target instanceof Element)) return;

    const pillarBtn = target.closest("[data-pillar-jump]");
    if (pillarBtn && host.contains(pillarBtn)) {
      _knOpenPillar(pillarBtn.dataset.pillarJump || "knowledge");
      return;
    }

    const actEl = target.closest("[data-kn-action]");
    if (!actEl || !host.contains(actEl)) {
      // Clicking empty canvas backdrop closes open floating inspector drawer cleanly without shifting SVG
      if (KN_STATE.inspectorMode !== "guide" && target.closest("[data-kn-backdrop='1']")) {
        KN_STATE.inspectorMode = "guide";
        KN_STATE.selectedItemId = null;
        KN_STATE.selectedPeerId = null;
        renderKnowledge();
      }
      return;
    }
    const act = actEl.dataset.knAction;

    if (act === "set-diagram") {
      KN_STATE.diagramView = actEl.dataset.diagram || "mindtree";
      KN_STATE.showCandidates = false;
      if (KN_STATE.diagramView === "ego" && KN_STATE.selectedCardId) {
        loadKnowledgeEgo(KN_STATE.selectedCardId).then(() => renderKnowledge());
      } else {
        renderKnowledge();
      }
    } else if (act === "set-status") {
      KN_STATE.statusFilter = actEl.dataset.status || "all";
      loadKnowledge({ silent: true });
    } else if (act === "toggle-strength") {
      const val = actEl.dataset.strength || "";
      KN_STATE.strengthFilter = KN_STATE.strengthFilter === val ? "" : val;
      loadKnowledge({ silent: true });
    } else if (act === "toggle-source") {
      const val = actEl.dataset.source || "";
      KN_STATE.sourceFilter = KN_STATE.sourceFilter === val ? "" : val;
      loadKnowledge({ silent: true });
    } else if (act === "clear-search") {
      KN_STATE.query = "";
      loadKnowledge({ silent: true });
    } else if (act === "select-card") {
      const cid = actEl.dataset.cardId || "";
      KN_STATE.showCandidates = false;
      KN_STATE.selectedItemId = null;
      KN_STATE.selectedPeerId = null;
      KN_STATE.inspectorMode = "guide";
      loadKnowledgeCardDetail(cid);
    } else if (act === "toggle-branch") {
      const bid = actEl.dataset.branchId || "";
      if (bid) {
        KN_STATE.collapsedBranches[bid] = !KN_STATE.collapsedBranches[bid];
        renderKnowledge();
      }
    } else if (act === "toggle-item") {
      ev.stopPropagation();
      const iid = actEl.dataset.itemId || "";
      if (KN_STATE.selectedCardId && iid) {
        toggleKnowledgeItemState(KN_STATE.selectedCardId, iid);
      }
    } else if (act === "click-node") {
      const iid = actEl.dataset.itemId || "";
      const card = KN_STATE.selectedCardId ? KN_STATE.cardCache[KN_STATE.selectedCardId] : null;
      if (card && iid) {
        if (KN_STATE.inspectorMode === "evidence" && KN_STATE.selectedItemId === iid) {
          KN_STATE.inspectorMode = "guide";
          KN_STATE.selectedItemId = null;
          renderKnowledge();
        } else {
          loadKnowledgeEvidence(card.id, iid);
        }
      }
    } else if (act === "click-link") {
      const pid = actEl.dataset.peerId || "";
      if (pid) {
        KN_STATE.selectedPeerId = pid;
        KN_STATE.inspectorMode = "evolution";
        renderKnowledge();
      }
    } else if (act === "jump-peer-ego") {
      const pid = actEl.dataset.peerId || "";
      if (pid) {
        KN_STATE.diagramView = "ego";
        KN_STATE.selectedPeerId = null;
        KN_STATE.inspectorMode = "guide";
        loadKnowledgeCardDetail(pid, { force: true });
      }
    } else if (act === "open-peer-card") {
      const pid = actEl.dataset.peerId || "";
      if (pid) {
        KN_STATE.diagramView = "mindtree";
        KN_STATE.selectedPeerId = null;
        KN_STATE.inspectorMode = "guide";
        loadKnowledgeCardDetail(pid, { force: true });
      }
    } else if (act === "toggle-candidates") {
      KN_STATE.showCandidates = !KN_STATE.showCandidates;
      if (KN_STATE.showCandidates) {
        loadKnowledgeCandidates().then(() => renderKnowledge());
      } else {
        renderKnowledge();
      }
    } else if (act === "toggle-settings") {
      KN_STATE.showSettings = !KN_STATE.showSettings;
      if (KN_STATE.showSettings) KN_STATE.vaultShowInbox = false;
      KN_STATE.confirmClearDrafts = false;
      KN_STATE.confirmUnbindVault = false;
      if (KN_STATE.showSettings) {
        KN_STATE.vaultSettingsDraft = null;
        KN_STATE.vaultTriggerModeDraft = "";
        KN_STATE.settingsDraftPrivateEnabled = null;
        KN_STATE.settingsDraftAllowlist = null;
        KN_STATE.settingsDraftExtraKeywords = "";
      } else {
        KN_STATE.vaultSettingsDraft = null;
        KN_STATE.vaultTriggerModeDraft = "";
        KN_STATE.settingsDraftPrivateEnabled = null;
        KN_STATE.settingsDraftAllowlist = null;
        KN_STATE.settingsDraftExtraKeywords = "";
      }
      renderKnowledge();
    } else if (act === "vault-toggle-inbox") {
      KN_STATE.vaultShowInbox = !KN_STATE.vaultShowInbox;
      if (KN_STATE.vaultShowInbox) {
        KN_STATE.showSettings = false;
        KN_STATE.vaultSelectedPath = "";
      }
      renderKnowledge();
    } else if (act === "vault-mode") {
      const prevMode = KN_STATE.vaultViewMode;
      const m = actEl.dataset.viewMode === "list" ? "list" : "graph";
      KN_STATE.vaultViewMode = m;
      KN_STATE.vaultShowInbox = false;
      if (m === "list") KN_STATE.vaultSelectedPath = "";
      renderKnowledge();
      if (m === "graph" && prevMode === "list" && KN_STATE.vaultSelectedPath) {
        const idx = _KN_ATLAS.pages.findIndex((p) => p.rel_path === KN_STATE.vaultSelectedPath);
        if (idx >= 0) _knAtlasFlyTo(idx);
      }
    } else if (act === "vault-recenter") {
      KN_STATE.vaultSelectedPath = "";
      const canvas = document.getElementById("knAtlasCanvas");
      _knAtlasFitAll(canvas, false);
      _knRefreshAtlasInspectorOnly();
    } else if (act === "vault-select-page") {
      ev.stopPropagation();
      const rp = actEl.dataset.relPath || "";
      if (rp) {
        KN_STATE.vaultSelectedPath = rp;
        KN_STATE.vaultReaderViewMode = "preview";
        KN_STATE.vaultReaderShowFrontmatter = false;
        KN_STATE.vaultShowInbox = false;
        KN_STATE.showSettings = false;
        const idx = _KN_ATLAS.pages.findIndex((p) => p.rel_path === rp);
        if (KN_STATE.vaultViewMode === "graph" && idx >= 0) {
          _knRefreshAtlasInspectorOnly();
          _knAtlasFlyTo(idx);
        } else {
          renderKnowledge();
          if (KN_STATE.vaultViewMode === "graph") {
            const nextIdx = _KN_ATLAS.pages.findIndex((p) => p.rel_path === rp);
            if (nextIdx >= 0) _knAtlasFlyTo(nextIdx);
          }
        }
        if (KN_STATE.vaultReaderExpanded) {
          loadVaultPageFull(rp);
        }
      }
    } else if (act === "vault-toggle-reader") {
      ev.stopPropagation();
      const rp = actEl.dataset.relPath || KN_STATE.vaultSelectedPath || "";
      KN_STATE.vaultReaderExpanded = !KN_STATE.vaultReaderExpanded;
      KN_STATE.vaultReaderViewMode = "preview";
      KN_STATE.vaultReaderShowFrontmatter = false;
      _knRefreshAtlasInspectorOnly();
      if (KN_STATE.vaultReaderExpanded && rp) {
        loadVaultPageFull(rp);
      }
    } else if (act === "vault-reader-mode") {
      ev.stopPropagation();
      KN_STATE.vaultReaderViewMode = actEl.dataset.mode === "raw" ? "raw" : "preview";
      _knRefreshAtlasInspectorOnly();
    } else if (act === "vault-toggle-frontmatter") {
      ev.stopPropagation();
      KN_STATE.vaultReaderShowFrontmatter = !KN_STATE.vaultReaderShowFrontmatter;
      _knRefreshAtlasInspectorOnly();
    } else if (act === "vault-copy-markdown") {
      ev.stopPropagation();
      const rp = actEl.dataset.relPath || KN_STATE.vaultSelectedPath || "";
      const fullData = rp ? _knVaultPageCacheGet(rp) : null;
      const mdSrc = fullData ? (fullData.markdown !== undefined ? fullData.markdown : (fullData.excerpt_markdown || "")) : "";
      if (mdSrc) {
        if (typeof copyTextVal === "function") copyTextVal(mdSrc, "已复制 Markdown 原文");
        else if (navigator.clipboard) navigator.clipboard.writeText(mdSrc).then(() => showToast("已复制 Markdown 原文")).catch(() => {});
      } else if (rp) {
        copyVaultPageForAgent(rp);
      }
    } else if (act === "vault-reload-reader") {
      ev.stopPropagation();
      const rp = actEl.dataset.relPath || KN_STATE.vaultSelectedPath || "";
      if (rp) loadVaultPageFull(rp, { force: true });
    } else if (act === "vault-wikilink") {
      ev.stopPropagation();
      const rawTarget = actEl.dataset.wikiTarget || "";
      const hit = _knResolveWikiLinkTarget(rawTarget);
      if (hit && hit.rel_path) {
        KN_STATE.vaultSelectedPath = hit.rel_path;
        KN_STATE.vaultShowInbox = false;
        KN_STATE.showSettings = false;
        const idx = _KN_ATLAS.pages.findIndex((p) => p.rel_path === hit.rel_path);
        if (KN_STATE.vaultViewMode === "graph" && idx >= 0) {
          _knRefreshAtlasInspectorOnly();
          _knAtlasFlyTo(idx);
        } else {
          renderKnowledge();
          if (KN_STATE.vaultViewMode === "graph") {
            const nextIdx = _KN_ATLAS.pages.findIndex((p) => p.rel_path === hit.rel_path);
            if (nextIdx >= 0) _knAtlasFlyTo(nextIdx);
          }
        }
        if (KN_STATE.vaultReaderExpanded) {
          loadVaultPageFull(hit.rel_path);
        }
      } else if (rawTarget) {
        showToast(`未在当前知识库中找到「${rawTarget}」`);
      }
    } else if (act === "vault-list-scope") {
      const nextScope = actEl.dataset.scope === "notes" ? "notes" : "structured";
      KN_STATE.vaultListScope = nextScope;
      KN_STATE.vaultFolderFilter = "all";
      renderKnowledge();
    } else if (act === "vault-folder-filter") {
      KN_STATE.vaultFolderFilter = actEl.dataset.folder || "all";
      renderKnowledge();
    } else if (act === "vault-close-inspector") {
      KN_STATE.vaultSelectedPath = "";
      KN_STATE.vaultReaderExpanded = false;
      KN_STATE.vaultReaderViewMode = "preview";
      KN_STATE.vaultReaderShowFrontmatter = false;
      if (KN_STATE.vaultViewMode === "graph") {
        _knRefreshAtlasInspectorOnly();
        _knAtlasStartLoop();
      } else {
        renderKnowledge();
      }
    } else if (act === "vault-copy-agent") {
      ev.stopPropagation();
      copyVaultPageForAgent(actEl.dataset.relPath || "");
    } else if (act === "vault-copy-organize-prompt") {
      ev.stopPropagation();
      copyVaultOrganizePrompt();
    } else if (act === "vault-fast-lint") {
      runVaultFastLint();
    } else if (act === "vault-unbind") {
      _knCaptureVaultSettingsDraft();
      if (!KN_STATE.confirmUnbindVault) {
        KN_STATE.confirmUnbindVault = true;
        renderKnowledge();
      } else {
        unbindVault();
      }
    } else if (act === "vault-cat") {
      KN_STATE.vaultCategory = actEl.dataset.cat || "all";
      renderKnowledge();
    } else if (act === "vault-clear-search") {
      KN_STATE.vaultQuery = "";
      loadKnowledgeVaultOverview();
    } else if (act === "vault-jump-term") {
      KN_STATE.vaultCategory = "all";
      KN_STATE.vaultQuery = actEl.dataset.term || "";
      loadKnowledgeVaultOverview();
    } else if (act === "vault-open") {
      ev.stopPropagation();
      openVaultInApp(actEl.dataset.relPath || "", actEl.dataset.openMode || "auto");
    } else if (act === "vault-bind-onboard") {
      const inp = document.getElementById("knVaultPathOnboard");
      bindOrInitVault(inp ? inp.value : KN_STATE.vaultPathDraft, false);
    } else if (act === "vault-init-onboard") {
      const inp = document.getElementById("knVaultPathOnboard");
      bindOrInitVault(inp ? inp.value : KN_STATE.vaultPathDraft, true);
    } else if (act === "vault-toggle-lint") {
      _knCaptureVaultSettingsDraft();
      KN_STATE.vaultShowLintDetails = !KN_STATE.vaultShowLintDetails;
      renderKnowledge();
    } else if (act === "vault-toggle-expand") {
      const rp = actEl.dataset.relPath || "";
      if (rp) {
        KN_STATE.vaultExpandedPages[rp] = !KN_STATE.vaultExpandedPages[rp];
        renderKnowledge();
      }
    } else if (act === "vault-organize-inbox") {
      organizeSelectedInboxItems();
    } else if (act === "vault-dismiss-result") {
      KN_STATE.vaultLastResult = null;
      renderKnowledge();
    } else if (act === "vault-select-all-sec") {
      const sec = actEl.dataset.sec || "";
      const ovCur = KN_STATE.vaultOverview || {};
      if (sec === "vault") {
        const list = Array.isArray(ovCur.pending_vault_files) ? ovCur.pending_vault_files : [];
        const allOn = list.length > 0 && list.every((pf) => KN_STATE.vaultSelectedTargets[pf.rel_path]);
        KN_STATE.vaultSelectedTargets = {};
        if (!allOn) list.forEach((pf) => { if (pf.rel_path) KN_STATE.vaultSelectedTargets[pf.rel_path] = true; });
        renderKnowledge();
      } else if (sec === "raw") {
        const list = Array.isArray(ovCur.raw_candidates) ? ovCur.raw_candidates : [];
        const keys = list.map((rc) => _knRawCandidateKey(rc)).filter(Boolean);
        const allOn = keys.length > 0 && keys.every((k) => KN_STATE.vaultSelectedRawKeys[k]);
        KN_STATE.vaultSelectedRawKeys = {};
        if (!allOn) keys.forEach((k) => { KN_STATE.vaultSelectedRawKeys[k] = true; });
        renderKnowledge();
      }
    } else if (act === "vault-stage-raw") {
      stageRawCandidateToVault({
        sourceKey: actEl.dataset.sourceKey || "",
        episodeId: actEl.dataset.episodeId || "",
        voiceClusterId: actEl.dataset.voiceClusterId || "",
        rawId: actEl.dataset.rawId || "",
        triggerIngest: actEl.dataset.triggerIngest === "1",
      });
    } else if (act === "vault-trigger") {
      runVaultAgentTrigger(actEl.dataset.triggerAction || "ingest");
    } else if (act === "vault-save-settings") {
      saveVaultTriggerAndContextSettings();
    } else if (act === "vault-refresh") {
      loadKnowledgeVaultOverview();
    } else if (act === "save-settings") {
      saveKnowledgeSettingsForm();
    } else if (act === "clear-drafts") {
      if (!KN_STATE.confirmClearDrafts) {
        KN_STATE.confirmClearDrafts = true;
        renderKnowledge();
      } else {
        clearAllKnowledgeDrafts();
      }
    } else if (act === "scan-now") {
      triggerKnowledgeScan("idle_timeout");
    } else if (act === "gen-candidate") {
      openKnowledgeForCandidate({
        episodeId: actEl.dataset.episodeId || "",
        voiceClusterId: actEl.dataset.voiceClusterId || "",
        rawId: actEl.dataset.rawId || "",
      });
    } else if (act === "gen-episode") {
      openKnowledgeForEpisode(actEl.dataset.episodeId || "");
    } else if (act === "bulk-select") {
      if (KN_STATE.selectedCardId) bulkSelectKnowledgeItems(KN_STATE.selectedCardId, actEl.dataset.mode || "smart");
    } else if (act === "archive-card") {
      archiveActiveKnowledgeCard(actEl.dataset.cardId || KN_STATE.selectedCardId || "");
    } else if (act === "resynthesize-card") {
      resynthesizeActiveKnowledgeCard(actEl.dataset.cardId || KN_STATE.selectedCardId || "");
    } else if (act === "reopen-card") {
      reopenActiveKnowledgeCard(actEl.dataset.cardId || KN_STATE.selectedCardId || "");
    } else if (act === "dismiss-card") {
      dismissActiveKnowledgeCard(actEl.dataset.cardId || KN_STATE.selectedCardId || "");
    } else if (act === "toggle-markdown") {
      KN_STATE.inspectorMode = KN_STATE.inspectorMode === "markdown" ? "guide" : "markdown";
      KN_STATE.markdownDrawerMode = "preview";
      renderKnowledge();
    } else if (act === "set-md-drawer-mode") {
      KN_STATE.markdownDrawerMode = actEl.dataset.mode === "raw" ? "raw" : "preview";
      renderKnowledge();
    } else if (act === "copy-markdown") {
      const card = KN_STATE.selectedCardId ? KN_STATE.cardCache[KN_STATE.selectedCardId] : null;
      if (card && card.markdown_preview) {
        if (typeof copyTextVal === "function") copyTextVal(card.markdown_preview, "已复制 Markdown 档案");
        else if (navigator.clipboard) navigator.clipboard.writeText(card.markdown_preview).then(() => showToast("已复制 Markdown 档案")).catch(() => {});
      }
    } else if (act === "close-inspector") {
      KN_STATE.inspectorMode = "guide";
      KN_STATE.selectedItemId = null;
      KN_STATE.selectedPeerId = null;
      renderKnowledge();
    } else if (act === "copy-skill-path") {
      const sp = actEl.dataset.skillPath || "";
      if (sp) {
        if (typeof copyTextVal === "function") copyTextVal(sp, "已复制本地 SKILL.md 路径");
        else if (navigator.clipboard) navigator.clipboard.writeText(sp).then(() => showToast("已复制本地 SKILL.md 路径")).catch(() => {});
      }
    } else if (act === "export-png" || act === "export-svg") {
      const svgEl = host.querySelector("#knSvgViewport svg");
      const card = KN_STATE.selectedCardId ? KN_STATE.cardCache[KN_STATE.selectedCardId] : null;
      if (svgEl && window.RawKnowledgeDiagram) {
        window.RawKnowledgeDiagram.exportDiagram(
          svgEl,
          act === "export-svg" ? "svg" : "png",
          (card && card.title) || "knowledge-map",
        );
        showToast(act === "export-svg" ? "已导出矢量 SVG" : "已导出高清 2x PNG 图片");
      }
    }
  });
}
