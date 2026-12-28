// ==================== View 3: Memory v2 · Low-Cognitive-Load 3-Layer Memory Architecture (REC-205) ====================

const ATLAS_KIND_CATALOG = [
  { key: "decision", label: "决策", desc: "带取代链与明确结论的拍板" },
  { key: "preference", label: "偏好", desc: "个人习惯、审美与长期约束" },
  { key: "fact", label: "事实", desc: "项目、环境与稳定背景知识" },
  { key: "workflow", label: "工作流", desc: "常用步骤、操作惯例" },
  { key: "procedure", label: "常驻原则", desc: "长期固定生效的工作原则与步骤" },
  { key: "commitment", label: "承诺", desc: "约定、待办与带期限的事项" },
  { key: "person", label: "人物", desc: "联系人、角色与协作关系" },
  { key: "episode_note", label: "要点", desc: "单次讨论或调研的浓缩要点" },
  { key: "manual", label: "备忘", desc: "手工写下的硬规则或备忘" },
];

const ATLAS_KIND_MAP = Object.fromEntries(ATLAS_KIND_CATALOG.map((k) => [k.key, k]));
const MA_GROUP_BY_OPTIONS = [
  { key: "time", label: "按时间" },
  { key: "kind", label: "按类型" },
  { key: "heat", label: "按 AI 热度" },
];
const MA_TIME_BUCKETS = [
  { key: "today", label: "今天" },
  { key: "week", label: "近 7 天" },
  { key: "month", label: "近 30 天" },
  { key: "older", label: "更早" },
];
const MA_KIND_BUCKETS = [
  { key: "principles", label: "原则与偏好" },
  { key: "decisions", label: "重要决策" },
  { key: "workflows", label: "工作流与承诺" },
  { key: "facts", label: "事实与人物" },
];
const MA_HEAT_BUCKETS = [
  { key: "hot", label: "高频生效" },
  { key: "recalled", label: "近期被召回" },
  { key: "unused", label: "尚未被 AI 用到" },
];
const MA_HIGH_HEAT_USAGE_THRESHOLD = 3;
const MA_GROUP_BATCH_SIZE = 50;
const MA_WINDOWING_TOTAL_THRESHOLD = 200;
const MA_VISIBLE_EVIDENCE_CAP = 3;
const MA_PRIMARY_PROJECT_PILLS = 5;
const _MA_CACHE_MAX = 60;
const _maProvCacheOrder = [];
const _maFullTextCacheOrder = [];

function _maErrMsg(err, fallback) {
  if (err && err.detail) return String(err.detail);
  if (err && err.message) return String(err.message);
  return fallback || "请求失败";
}

async function _maFetchJson(url, opts) {
  if (typeof fetch !== "function") {
    const err = new Error("fetch unavailable");
    err.status = 0;
    throw err;
  }
  if (typeof fetchJsonChecked === "function") {
    return fetchJsonChecked(url, opts);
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

function _maLruTouch(order, key) {
  const k = String(key);
  const idx = order.indexOf(k);
  if (idx >= 0) order.splice(idx, 1);
  order.push(k);
}

function _maLruGet(cacheObj, order, key) {
  const k = String(key);
  if (!cacheObj || !Object.prototype.hasOwnProperty.call(cacheObj, k)) return undefined;
  _maLruTouch(order, k);
  return cacheObj[k];
}

function _maLruSet(cacheObj, order, key, val) {
  const k = String(key);
  for (let i = order.length - 1; i >= 0; i--) {
    if (!Object.prototype.hasOwnProperty.call(cacheObj, order[i])) {
      order.splice(i, 1);
    }
  }
  cacheObj[k] = val;
  _maLruTouch(order, k);
  while (order.length > _MA_CACHE_MAX) {
    const oldest = order.shift();
    if (oldest !== undefined) delete cacheObj[oldest];
  }
  const allKeys = Object.keys(cacheObj);
  if (allKeys.length > _MA_CACHE_MAX) {
    for (const ek of allKeys) {
      if (Object.keys(cacheObj).length <= _MA_CACHE_MAX) break;
      if (ek !== k) {
        delete cacheObj[ek];
        const oi = order.indexOf(ek);
        if (oi >= 0) order.splice(oi, 1);
      }
    }
  }
}

function _maClearProvCache() {
  STATE.maProvenanceCache = {};
  _maProvCacheOrder.length = 0;
}

const _MA_SVG = {
  search: `<svg width="13.5" height="13.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7.5"/><path d="m20 20-3.8-3.8"/></svg>`,
  graph: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><line x1="8.3" y1="10.9" x2="15.7" y2="7.1"/><line x1="8.3" y1="13.1" x2="15.7" y2="16.9"/></svg>`,
  moreDots: `<svg class="ma-more-ico" width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.75"/><circle cx="12" cy="12" r="1.75"/><circle cx="19" cy="12" r="1.75"/></svg>`,
  check: `<svg class="ma-pop-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`,
  copy: `<svg class="ma-pop-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
  flag: `<svg class="ma-pop-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><line x1="4" y1="22" x2="4" y2="15"/></svg>`,
  archive: `<svg class="ma-pop-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4" width="20" height="5" rx="1.5"/><path d="M4 9v9a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9"/><line x1="10" y1="13.5" x2="14" y2="13.5"/></svg>`,
  restore: `<svg class="ma-pop-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>`,
  chevronRight: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 6 15 12 9 18"/></svg>`,
  chevronDown: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`,
  evChevron: `<svg class="ma-ev-ico ma-ev-ico-chev" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`,
  evLink: `<svg class="ma-ev-ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><line x1="8.3" y1="10.9" x2="15.7" y2="7.1"/><line x1="8.3" y1="13.1" x2="15.7" y2="16.9"/></svg>`,
  evArrowRight: `<svg class="ma-ev-ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="13 6 19 12 13 18"/></svg>`,
  closeX: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`,
};

function _maStateInit() {
  if (!STATE.maLens) STATE.maLens = "about";
  if (typeof STATE.maLensExplicit !== "boolean") STATE.maLensExplicit = false;
  if (typeof STATE.maActiveProject !== "string") STATE.maActiveProject = "";
  if (typeof STATE.maProjectPopOpen !== "boolean") STATE.maProjectPopOpen = false;
  if (!STATE.maHistoryFilter) STATE.maHistoryFilter = "all";
  if (STATE.maHistoryExpandedKey === undefined) STATE.maHistoryExpandedKey = null;
  if (!STATE.maEvidenceOpen || typeof STATE.maEvidenceOpen !== "object") STATE.maEvidenceOpen = {};
  if (!STATE.maFeedbackOpen || typeof STATE.maFeedbackOpen !== "object") STATE.maFeedbackOpen = {};
  if (STATE.maSelectedProfileKey === undefined) STATE.maSelectedProfileKey = null;
  if (typeof STATE.maWakingId !== "string") STATE.maWakingId = "";

  if (!["time", "kind", "heat"].includes(STATE.maGroupBy)) STATE.maGroupBy = "time";
  if (!["recent", "heat"].includes(STATE.maSortBy)) STATE.maSortBy = "recent";
  if (STATE.maAboutProfileOpen !== null && typeof STATE.maAboutProfileOpen !== "boolean") {
    STATE.maAboutProfileOpen = null;
  }
  if (!["all", "agent"].includes(STATE.maPrivacy)) STATE.maPrivacy = "all";
  if (typeof STATE.maRedactPreview !== "boolean") STATE.maRedactPreview = false;
  if (typeof STATE.maIncludeInactive !== "boolean") STATE.maIncludeInactive = false;
  if (!STATE.maKind) STATE.maKind = "all";
  if (typeof STATE.maQuery !== "string") STATE.maQuery = "";
  if (typeof STATE.maProfileOpen !== "boolean") STATE.maProfileOpen = false;
  STATE.maProfileCollapsed = !STATE.maProfileOpen;
  if (typeof STATE.maFilterPopoverOpen !== "boolean") STATE.maFilterPopoverOpen = false;
  if (typeof STATE.maMoreMenuOpen !== "boolean") STATE.maMoreMenuOpen = false;
  if (!STATE.maCollapsedGroups || typeof STATE.maCollapsedGroups !== "object") STATE.maCollapsedGroups = {};
  if (!STATE.maGroupVisibleLimits || typeof STATE.maGroupVisibleLimits !== "object") STATE.maGroupVisibleLimits = {};
  if (typeof STATE.maLoadingMore !== "boolean") STATE.maLoadingMore = false;
  if (!STATE.maProvenanceCache || typeof STATE.maProvenanceCache !== "object") STATE.maProvenanceCache = {};
  if (!STATE.maExpandedWindows || typeof STATE.maExpandedWindows !== "object") STATE.maExpandedWindows = {};
  if (!STATE.maExpandedExcerpts || typeof STATE.maExpandedExcerpts !== "object") STATE.maExpandedExcerpts = {};
  if (!STATE.maShowAllEvidence || typeof STATE.maShowAllEvidence !== "object") STATE.maShowAllEvidence = {};
  if (!STATE.maFullTextCache || typeof STATE.maFullTextCache !== "object") STATE.maFullTextCache = {};
  if (!STATE.maFullTextLoading || typeof STATE.maFullTextLoading !== "object") STATE.maFullTextLoading = {};
  if (typeof STATE.maExplicitSelection !== "boolean") STATE.maExplicitSelection = false;
  if (!Array.isArray(STATE.maHistory)) STATE.maHistory = [];
  if (!STATE.maComposeType) STATE.maComposeType = "preference";
  if (!STATE.maViewMode) STATE.maViewMode = "tree";
  if (!STATE.maGraphMode) STATE.maGraphMode = "ego";
  if (STATE.maGraphFocusId === undefined) STATE.maGraphFocusId = null;
  if (typeof STATE.maGraphPinnedGlobal !== "boolean") STATE.maGraphPinnedGlobal = false;
  if (typeof STATE.maGraphEdgePopOpen !== "boolean") STATE.maGraphEdgePopOpen = false;
  if (!Array.isArray(STATE.maGraphBreadcrumbs)) STATE.maGraphBreadcrumbs = [];
  if (typeof STATE.maGraphEntities !== "boolean") STATE.maGraphEntities = false;
  if (typeof STATE.maGraphL1Links !== "boolean") STATE.maGraphL1Links = false;
  if (typeof STATE.maGraphLoading !== "boolean") STATE.maGraphLoading = false;
  if (typeof STATE.maGraphError !== "string") STATE.maGraphError = "";
  if (typeof STATE.maGraphZoomPct !== "number") STATE.maGraphZoomPct = 100;
  if (STATE.maSelectedEpisodeNode === undefined) STATE.maSelectedEpisodeNode = null;
  if (STATE.maPendingSelectTarget === undefined) STATE.maPendingSelectTarget = null;
  if (STATE.maEditPreviewMode !== "preview") STATE.maEditPreviewMode = "edit";
  if (STATE.maComposePreviewMode !== "preview") STATE.maComposePreviewMode = "edit";
  if (typeof STATE.maFbPreviewOpen !== "boolean") STATE.maFbPreviewOpen = false;
  if (typeof STATE.maFbNoteDraft !== "string") STATE.maFbNoteDraft = "";
  if (typeof STATE.maMdOnly !== "boolean") STATE.maMdOnly = false;
  if (typeof STATE.maMdProbeDisabled !== "boolean") STATE.maMdProbeDisabled = false;
  if (STATE.maMdReadMode !== "source") STATE.maMdReadMode = "rendered";
  if (STATE.maMdEditTab !== "preview") STATE.maMdEditTab = "edit";
  if (STATE.maMdCreateTab !== "preview") STATE.maMdCreateTab = "edit";
  if (STATE.maMdFilterStatus !== "needs_review") STATE.maMdFilterStatus = "all";
}

function _maSourceLabel(src) {
  const s = String(src || "").trim();
  if (!s || s === "manual") return "手动记录";
  const srvLabels = STATE.memAtlas && STATE.memAtlas.source_labels;
  if (srvLabels && srvLabels[s]) return String(srvLabels[s]);
  if (typeof CHANNEL_LABELS !== "undefined" && CHANNEL_LABELS[s]) return CHANNEL_LABELS[s];
  if (s.startsWith("dev.")) return `开发 · ${s.slice(4)}`;
  if (s.startsWith("notes.")) return `笔记 · ${s.slice(6)}`;
  if (s.startsWith("im.")) return `连接器 · ${s.slice(3)}`;
  return s;
}

const _MA_PROVIDER_LABELS = {
  antigravity: "Antigravity",
  "antigravity-cli": "Antigravity CLI",
  codex: "Codex",
  claude: "Claude",
  claude_code: "Claude",
  "claude-code": "Claude",
  cursor: "Cursor",
  opencode: "OpenCode",
  gemini: "Gemini",
  gemini_cli: "Gemini",
  "gemini-cli": "Gemini",
  deepseek: "DeepSeek",
  openai: "ChatGPT",
  chatgpt: "ChatGPT",
  copilot: "Copilot",
  windsurf: "Windsurf",
  workbuddy: "WorkBuddy",
};

function _maActorLabel(actor) {
  const raw = String(actor || "").trim();
  if (!raw) return "";
  const low = raw.toLowerCase();
  if (low === "self" || low === "owner" || low === "user" || low === "me") return "我";
  if (low === "assistant" || low === "ai" || low === "model" || low === "agent" || low === "bot") return "AI";
  if (low === "system") return "系统";
  if (_MA_PROVIDER_LABELS[low]) return _MA_PROVIDER_LABELS[low];
  if (/^[a-z][a-z0-9_-]*$/.test(raw)) {
    return raw
      .split(/[_-]+/)
      .filter(Boolean)
      .map((p) => p.charAt(0).toUpperCase() + p.slice(1))
      .join(" ");
  }
  return raw;
}

function _maFormatApiError(detail, fallback) {
  const fb = fallback || "操作失败";
  if (!detail) return fb;
  if (typeof detail === "string") return detail.trim() || fb;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (item && typeof item === "object") {
          const msg = String(item.msg || item.message || "").trim();
          const loc = Array.isArray(item.loc)
            ? item.loc.filter((x) => x !== "body" && x !== "query").join(".")
            : "";
          return loc && msg ? `${loc}: ${msg}` : msg;
        }
        return "";
      })
      .filter(Boolean);
    return parts.length ? parts.join("；") : fb;
  }
  if (typeof detail === "object") {
    return String(detail.message || detail.error || detail.msg || "").trim() || fb;
  }
  return String(detail).trim() || fb;
}

function _maComputeGraphMountKey(gData) {
  if (!gData || !Array.isArray(gData.nodes) || !gData.nodes.length) return "";
  return JSON.stringify([
    gData.mode,
    gData.focus_id,
    gData.nodes.length,
    (gData.edges || []).length,
    gData.nodes.map((n) => n.id).join(","),
  ]);
}

function _maHumanizeGraphSublabel(node, projectProfiles) {
  if (!node || typeof node !== "object") return "";
  const rawSub = String(node.sublabel || "").trim();
  const projSlug = String(node.project || "").trim();
  const projDisplay = projSlug ? _maProjectDisplayName(projSlug, projectProfiles) : "";
  if (!rawSub) return projDisplay;
  const parts = rawSub.split(/\s*·\s*/).map((seg, idx) => {
    const s = String(seg || "").trim();
    if (!s) return "";
    if (idx === 0 && node.node_kind === "memory" && node.kind === "procedure") {
      return (ATLAS_KIND_MAP.procedure && ATLAS_KIND_MAP.procedure.label) || "常驻原则";
    }
    if (projSlug && s === projSlug) return projDisplay;
    if (projectProfiles && projectProfiles[s] && projectProfiles[s].display_name) {
      return String(projectProfiles[s].display_name);
    }
    const mappedActor = _maActorLabel(s);
    if (mappedActor !== s) return mappedActor;
    return s;
  }).filter(Boolean);
  return parts.join(" · ");
}

function _maFmtDateRange(startMs, endMs) {
  const a = startMs ? fmtTimeShort(startMs) : "";
  const b = endMs ? fmtTimeShort(endMs) : "";
  if (a && b && Math.abs(Number(endMs) - Number(startMs)) > 120000) return `${a} – ${b}`;
  return b || a;
}

function _maFmtShortDate(tsMs) {
  const n = Number(tsMs || 0);
  if (!n) return "";
  const d = new Date(n);
  if (isNaN(d.getTime())) return "";
  const now = new Date();
  const pad = (x) => String(x).padStart(2, "0");
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const itemStart = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diffDays = Math.round((todayStart - itemStart) / 86400000);
  if (diffDays === 0) return `今天 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (diffDays === 1) return "昨天";
  return `${pad(d.getMonth() + 1)}/${pad(d.getDate())}`;
}

function _maExpiryLabel(expiresAt) {
  if (!expiresAt) return "";
  const remDays = (Number(expiresAt) - Date.now()) / 86400000;
  if (remDays <= 0) return "已到期";
  if (remDays < 1) return "24h 内到期";
  return `剩 ${Math.ceil(remDays)} 天`;
}

function _maReadableTitle(rawTitle, body) {
  const s = String(rawTitle || "").trim();
  if (typeof formatReadableTitle === "function") {
    return formatReadableTitle(s, body);
  }
  return s;
}

function _maCompactUrl(rawUrl) {
  const s = String(rawUrl || "").trim();
  if (!s) return "";
  if (/^file:\/\//i.test(s)) {
    const noHash = s.replace(/^file:\/\//i, "").split(/[?#]/)[0];
    let decoded = noHash;
    try { decoded = decodeURIComponent(noHash); } catch (_) {}
    const parts = decoded.split("/").filter(Boolean);
    return parts.length ? parts[parts.length - 1] : "本地文件";
  }
  if (/^https?:\/\//i.test(s)) {
    if (s.length <= 44) return s;
    try {
      const u = new URL(s);
      const segs = (u.pathname || "").split("/").filter(Boolean);
      const tail = segs.length ? `/${segs[0]}${segs.length > 1 ? "/…" : ""}` : "";
      return `${u.hostname}${tail}`;
    } catch (_) {
      return s.slice(0, 38) + "…";
    }
  }
  return s;
}

const _MA_CJK_STOP = "\\u3000-\\u303F\\uFF00-\\uFFEF";
const _MA_FILE_TARGET =
  "file:\\/\\/[^()\\r\\n]{1,512}(?:\\([^()\\r\\n]{0,120}\\)[^()\\r\\n]{0,512}){0,4}";
const _MA_HTTP_TARGET =
  "https?:\\/\\/[^\\s()\\r\\n]{1,512}(?:\\([^\\s()\\r\\n]{0,120}\\)[^\\s()\\r\\n]{0,512}){0,4}";
const _MA_REL_TARGET =
  "(?:mailto:|obsidian:|vscode:|\\.{1,2}\\/|\\/(?!\\/)|[A-Za-z0-9_.-]+\\/)[^\\s()\\r\\n]{1,512}(?:\\([^\\s()\\r\\n]{0,120}\\)[^\\s()\\r\\n]{0,512}){0,2}";
const _MA_MD_IMG_RE = new RegExp(
  `!\\[([^\\]\\n]{0,240})\\]\\((?:${_MA_FILE_TARGET}|${_MA_HTTP_TARGET}|${_MA_REL_TARGET})\\)`,
  "gi",
);
const _MA_MD_LINK_RE = new RegExp(
  `(^|[^A-Za-z0-9_$])\\[([^\\]\\n]{1,240})\\]\\((?:${_MA_FILE_TARGET}|${_MA_HTTP_TARGET}|${_MA_REL_TARGET})\\)`,
  "gi",
);
const _MA_BARE_FILE_RE = new RegExp(`file:\\/\\/[^\\s<>'"\\)\\]${_MA_CJK_STOP}]+`, "gi");
const _MA_BARE_HTTP_RE = new RegExp(`https?:\\/\\/[^\\s<>'"\\)\\]${_MA_CJK_STOP}]+`, "gi");
const _MA_BARE_LOCAL_PATH_RE = new RegExp(
  `(^|[\\s（(「【:：])\\/(?:Users|home|private\\/var|Volumes)\\/[^\\s<>'"\\)\\]${_MA_CJK_STOP}]{24,}`,
  "g",
);

function _maStripMarkdownLinks(rawText) {
  return String(rawText || "")
    .replace(/\r\n?/g, "\n")
    // Images ![alt](url) -> alt
    .replace(_MA_MD_IMG_RE, (_, alt) => String(alt || "").trim())
    // Links [label](url) -> label (preserves code `handlers[k](x)` and bracketed prose `[tag](注)`)
    .replace(_MA_MD_LINK_RE, (_, pre, label) => `${pre}${String(label || "").trim()}`)
    // Autolinks <file://...> / <https://...>
    .replace(/<((?:file|https?):\/\/[^>\s]+)>/gi, (_, url) => _maCompactUrl(url))
    // Bare file:// URLs -> basename (stops cleanly before CJK punctuation)
    .replace(_MA_BARE_FILE_RE, (m) => _maCompactUrl(m))
    // Bare long https?:// URLs -> compact host/… (stops cleanly before CJK punctuation)
    .replace(_MA_BARE_HTTP_RE, (m) => _maCompactUrl(m))
    // Long bare absolute local paths (/Users/.../file.ext) -> basename
    .replace(_MA_BARE_LOCAL_PATH_RE, (m, pre) => {
      const rawPath = m.slice(pre.length);
      const segs = rawPath.split("/").filter(Boolean);
      const leaf = segs.length ? segs[segs.length - 1] : rawPath;
      return `${pre}${leaf}`;
    });
}

function _maCleanMarkdownPlain(text) {
  if (typeof stripMarkdownForPreview === "function") {
    return stripMarkdownForPreview(text, 0, { preserveNewlines: true });
  }
  return _maStripMarkdownLinks(text)
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/\s+(?:-{3,}|\*{3,})\s+(?:#{1,6}\s+)?/g, " · ")
    .replace(/(?:^|\s)#{1,6}\s+/g, " ")
    .replace(/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/gm, "")
    .replace(/^\s*>\s?/gm, "")
    .replace(/\*\*(.+?)\*\*/g, "$1")
    .replace(/__(.+?)__/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function _maCleanMarkdownHtml(text) {
  if (typeof renderSafeMarkdown === "function") {
    return renderSafeMarkdown(text, { compact: true, enableWikiLinks: true, emptyText: "" });
  }
  const escaped = esc(_maStripMarkdownLinks(text));
  return escaped
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/\s+(?:-{3,}|\*{3,})\s+(?:#{1,6}\s+)?/g, " · ")
    .replace(/(?:^|\s)#{1,6}\s+/g, " ")
    .replace(/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/gm, "")
    .replace(/^\s*&gt;\s?/gm, "")
    .replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_\n]+?)__/g, "<strong>$1</strong>")
    .replace(/`([^`\n]+?)`/g, "<code>$1</code>")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function _maIsDuplicateTitleBody(title, body) {
  const norm = (s) => _maCleanMarkdownPlain(String(s || "").replace(/^\[[^\]]{1,24}\]\s*/, ""))
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
  const nt = norm(title);
  const nb = norm(body);
  if (!nt) return true;
  if (!nb) return false;
  if (nb === nt || nb.startsWith(nt)) return true;
  if (nt.length >= 8 && nb.slice(0, nt.length + 24).includes(nt)) return true;
  const prefix = nt.slice(0, 24);
  return prefix.length >= 12 && nb.startsWith(prefix);
}

function _maParseTsMs(v) {
  if (v === null || v === undefined || v === "" || typeof v === "boolean") return 0;
  if (typeof v === "number") return Number.isFinite(v) && v > 0 ? v : 0;
  const s = String(v).trim();
  if (!s) return 0;
  const num = Number(s);
  if (Number.isFinite(num)) return num > 0 ? num : 0;
  const parsed = Date.parse(s);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

function _maNormalizeArtifact(raw, artifactType) {
  const isDec = artifactType === "decision" || raw.artifact_type === "decision" || raw.target_kind === "decision";
  const type = isDec ? "decision" : "memory";
  const kind = isDec ? "decision" : String(raw.kind || raw.memory_kind || "fact");
  const project = String(raw.project || (raw.effective_scope && raw.effective_scope.project) || "").trim();
  const cleanProj = project && project !== "unassigned" ? project : "";
  const scopeRaw = String(raw.scope || (raw.effective_scope && raw.effective_scope.scope_type) || "").trim().toLowerCase();
  const expiresAt = raw.expires_at ?? (raw.effective_scope && raw.effective_scope.expires_at) ?? null;
  let scopeType = scopeRaw;
  if (!scopeType) {
    if (expiresAt) scopeType = "ephemeral";
    else scopeType = cleanProj ? "project" : "global";
  }
  const privacyTier = String(raw.privacy_tier || (raw.effective_scope && raw.effective_scope.privacy_tier) || "shareable");
  const status = String(
    raw.status || (raw.effective_scope && raw.effective_scope.status) || (raw.deleted ? "deleted" : "active"),
  );
  const isExpired = Boolean(raw.expired || (expiresAt && Number(expiresAt) <= Date.now()));
  const isInactive = Boolean(
    raw.active === false
    || raw.deleted
    || raw.dismissed
    || raw.decayed
    || isExpired
    || status === "superseded"
    || status === "retracted"
    || status === "deleted"
    || status === "archived",
  );
  const sourcesRaw = Array.isArray(raw.evidence_sources)
    ? raw.evidence_sources
    : (Array.isArray(raw.sources) ? raw.sources : []);
  const evidenceSources = sourcesRaw
    .map((s) => (typeof s === "string" ? s : String((s && s.source) || "")))
    .filter(Boolean);
  const uniqSources = Array.from(new Set(evidenceSources));
  const tags = Array.isArray(raw.tags) ? raw.tags.map((t) => String(t).trim()).filter(Boolean) : [];
  const episodeIds = Array.isArray(raw.episode_ids) ? raw.episode_ids.map(String) : [];
  const rawTitle = String(isDec ? (raw.topic || raw.title || "决策记录") : (raw.title || "记忆条目"));
  const bodyStr = String(isDec ? (raw.statement || raw.body || "") : (raw.body || ""));

  const createdAt = _maParseTsMs(raw.created_at) || _maParseTsMs(raw.valid_at) || _maParseTsMs(raw.t_ms) || _maParseTsMs(raw.updated_at);
  const updatedAt = _maParseTsMs(raw.updated_at) || _maParseTsMs(raw.created_at) || _maParseTsMs(raw.valid_at) || _maParseTsMs(raw.t_ms);
  const lastUsedAt = _maParseTsMs(raw.last_used_at) || null;
  const isProcedural = Boolean(raw.procedural || kind === "procedure");
  const refTs = Math.max(lastUsedAt || 0, updatedAt || 0, createdAt || 0);
  const fallbackDaysUnused = refTs > 0 ? Math.max(0, Math.floor((Date.now() - refTs) / 86400000)) : 0;
  const daysUnused = raw.days_unused != null ? Math.max(0, Number(raw.days_unused)) : fallbackDaysUnused;
  const isDormant = Boolean(raw.is_dormant) && !isInactive;

  return {
    key: `${type}:${raw.id}`,
    id: String(raw.id || ""),
    artifact_type: type,
    kind,
    kind_label: String((ATLAS_KIND_MAP[kind] && ATLAS_KIND_MAP[kind].label) || raw.kind_label || kind),
    raw_title: rawTitle,
    title: _maReadableTitle(rawTitle, bodyStr),
    body: bodyStr,
    project: cleanProj,
    scope: scopeType,
    privacy_tier: privacyTier,
    trust_level: String(raw.trust_level || (raw.effective_scope && raw.effective_scope.trust_level) || ""),
    curated_by: String(raw.curated_by || ""),
    status,
    status_label: String(raw.status_label || ""),
    authority: String(raw.authority || ""),
    confidence: raw.confidence != null ? Number(raw.confidence) : null,
    superseded_by: raw.superseded_by || null,
    valid_at: raw.valid_at || null,
    invalid_at: raw.invalid_at || null,
    expires_at: expiresAt,
    is_expired: isExpired,
    usage_count: Math.max(0, Number(raw.usage_count || 0) || 0),
    last_used_at: lastUsedAt,
    days_unused: daysUnused,
    is_dormant: isDormant,
    decayed: Boolean(raw.decayed),
    decay_reason: String(raw.decay_reason || ""),
    procedural: isProcedural,
    sha256: String(raw.sha256 || ""),
    needs_review: Boolean(raw.needs_review),
    manual_edited: Boolean(raw.manual_edited),
    deleted: Boolean(raw.deleted),
    inactive: isInactive,
    redacted: Boolean(raw.redacted),
    tags,
    evidence_count: Math.max(0, Number(raw.evidence_count || 0) || 0),
    evidence_sources: uniqSources,
    shared_evidence_count: Number(raw.shared_evidence_count || 0),
    shared_artifact_count: Number(raw.shared_artifact_count || 0),
    episode_ids: episodeIds,
    created_at: createdAt,
    updated_at: updatedAt,
    feedback: raw.feedback || null,
    dismiss_reason: String(raw.dismiss_reason || ""),
  };
}

function _maNormalizeProjectProfiles(rawProfiles) {
  const out = {};
  if (!rawProfiles) return out;
  if (Array.isArray(rawProfiles)) {
    rawProfiles.forEach((p) => {
      if (p && p.project) out[String(p.project)] = p;
    });
    return out;
  }
  if (typeof rawProfiles === "object") {
    Object.entries(rawProfiles).forEach(([slug, val]) => {
      if (val && typeof val === "object") out[String(val.project || slug)] = val;
    });
  }
  return out;
}

function _maProjectDisplayName(slug, projectProfiles) {
  const clean = String(slug || "").trim();
  if (!clean) return "全局";
  const prof = projectProfiles && projectProfiles[clean];
  return (prof && prof.display_name) ? String(prof.display_name) : clean;
}

function _maPersistRailPrefs() {
  try {
    if (typeof localStorage === "undefined") return;
    if (["time", "kind", "heat"].includes(STATE.maGroupBy)) {
      localStorage.setItem("rm_atlas_group_by", STATE.maGroupBy);
    }
    if (["recent", "heat"].includes(STATE.maSortBy)) {
      localStorage.setItem("rm_atlas_sort_by", STATE.maSortBy);
    }
    if (STATE.maCollapsedGroups && typeof STATE.maCollapsedGroups === "object") {
      localStorage.setItem("rm_atlas_collapsed_groups", JSON.stringify(STATE.maCollapsedGroups));
    }
  } catch (_) {}
}

function _maCompareByHeat(a, b, opts) {
  const aProc = Boolean(a && (a.procedural || a.kind === "procedure")) ? 1 : 0;
  const bProc = Boolean(b && (b.procedural || b.kind === "procedure")) ? 1 : 0;
  if (bProc !== aProc) return bProc - aProc;
  const aUse = Math.max(0, Number(a && a.usage_count) || 0);
  const bUse = Math.max(0, Number(b && b.usage_count) || 0);
  if (bUse !== aUse) return bUse - aUse;
  if (opts && opts.includeLastUsed) {
    const luDiff = _maParseTsMs(b && b.last_used_at) - _maParseTsMs(a && a.last_used_at);
    if (luDiff !== 0) return luDiff;
  }
  const aUpd = _maParseTsMs(a && a.updated_at) || _maParseTsMs(a && a.created_at);
  const bUpd = _maParseTsMs(b && b.updated_at) || _maParseTsMs(b && b.created_at);
  if (bUpd !== aUpd) return bUpd - aUpd;
  return String((a && a.id) || "").localeCompare(String((b && b.id) || ""));
}

function _maCompareByRecent(a, b) {
  const aUpd = _maParseTsMs(a && a.updated_at) || _maParseTsMs(a && a.created_at);
  const bUpd = _maParseTsMs(b && b.updated_at) || _maParseTsMs(b && b.created_at);
  if (bUpd !== aUpd) return bUpd - aUpd;
  return _maCompareByHeat(a, b, { includeLastUsed: false });
}

function _maClassifyTimeBucket(item, nowMs) {
  const ts = _maParseTsMs(item && item.updated_at) || _maParseTsMs(item && item.created_at) || _maParseTsMs(item && item.valid_at);
  if (!ts) return "older";
  const refNow = _maParseTsMs(nowMs) || Date.now();
  const dNow = new Date(refNow);
  const todayStart = new Date(dNow.getFullYear(), dNow.getMonth(), dNow.getDate()).getTime();
  if (ts >= todayStart) return "today";
  const ageMs = refNow - ts;
  if (ageMs <= 7 * 86400000) return "week";
  if (ageMs <= 30 * 86400000) return "month";
  return "older";
}

function _maClassifyKindBucket(item) {
  const kind = String((item && (item.artifact_type === "decision" ? "decision" : item.kind)) || "").toLowerCase();
  if (kind === "procedure" || kind === "preference" || kind === "manual") return "principles";
  if (kind === "decision") return "decisions";
  if (kind === "workflow" || kind === "commitment") return "workflows";
  return "facts";
}

function _maClassifyHeatBucket(item) {
  const isProc = Boolean(item && (item.procedural || item.kind === "procedure"));
  const usage = Math.max(0, Number((item && item.usage_count) || 0) || 0);
  const lastUsed = _maParseTsMs(item && item.last_used_at);
  if (isProc || usage >= MA_HIGH_HEAT_USAGE_THRESHOLD) return "hot";
  if (usage >= 1 || lastUsed > 0) return "recalled";
  return "unused";
}

function _maUncollapseBucketForItem(item) {
  if (!item || item.inactive || item.is_dormant) return false;
  const scopeKey = item.project ? `project:${item.project}` : "about";
  const gb = ["time", "kind", "heat"].includes(STATE.maGroupBy) ? STATE.maGroupBy : "time";
  const bk = gb === "kind"
    ? _maClassifyKindBucket(item)
    : (gb === "heat" ? _maClassifyHeatBucket(item) : _maClassifyTimeBucket(item));
  const bid = `${scopeKey}:${gb}:${bk}`;
  if (STATE.maCollapsedGroups && STATE.maCollapsedGroups[bid]) {
    const nextCollapsed = { ...STATE.maCollapsedGroups };
    delete nextCollapsed[bid];
    STATE.maCollapsedGroups = nextCollapsed;
    _maPersistRailPrefs();
    return true;
  }
  return false;
}

function _maBuildRailGroups(items, scopeKey, opts) {
  const list = Array.isArray(items) ? items : [];
  const rawGroupBy = (opts && opts.groupBy) || STATE.maGroupBy;
  const groupBy = ["time", "kind", "heat"].includes(rawGroupBy) ? rawGroupBy : "time";
  const rawSortBy = (opts && opts.sortBy) || STATE.maSortBy;
  const sortBy = ["recent", "heat"].includes(rawSortBy) ? rawSortBy : "recent";
  const nowMs = (opts && opts.nowMs) || Date.now();

  const bucketDefs = groupBy === "kind"
    ? MA_KIND_BUCKETS
    : (groupBy === "heat" ? MA_HEAT_BUCKETS : MA_TIME_BUCKETS);

  const map = new Map(bucketDefs.map((b) => [b.key, []]));
  list.forEach((it) => {
    const bKey = groupBy === "kind"
      ? _maClassifyKindBucket(it)
      : (groupBy === "heat" ? _maClassifyHeatBucket(it) : _maClassifyTimeBucket(it, nowMs));
    if (!map.has(bKey)) map.set(bKey, []);
    map.get(bKey).push(it);
  });

  const effectiveSort = groupBy === "heat" ? "heat" : sortBy;
  const cmp = effectiveSort === "heat"
    ? (a, b) => _maCompareByHeat(a, b, { includeLastUsed: groupBy === "heat" })
    : _maCompareByRecent;

  const groups = [];
  bucketDefs.forEach((def) => {
    const arr = map.get(def.key) || [];
    if (!arr.length) return;
    groups.push({
      key: def.key,
      bucketId: `${scopeKey}:${groupBy}:${def.key}`,
      label: def.label,
      groupBy,
      items: [...arr].sort(cmp),
    });
  });
  return groups;
}

function _maOrderedLensItems(effectiveLens, part, activeProj) {
  if (effectiveLens === "about") {
    const aboutItems = [...part.aboutHabits, ...part.aboutEphemeral];
    return _maBuildRailGroups(aboutItems, "about").flatMap((g) => g.items);
  }
  if (effectiveLens === "projects") {
    const projItems = activeProj ? activeProj.items : [];
    const scopeKey = activeProj ? `project:${activeProj.slug}` : "project";
    return _maBuildRailGroups(projItems, scopeKey).flatMap((g) => g.items);
  }
  return part.historyFiltered;
}

function _maAllItemsFromAtlas(atlas) {
  if (!atlas || typeof atlas !== "object") return [];
  const mems = Array.isArray(atlas.memories) ? atlas.memories.map((m) => _maNormalizeArtifact(m, "memory")) : [];
  const decs = Array.isArray(atlas.decisions) ? atlas.decisions.map((d) => _maNormalizeArtifact(d, "decision")) : [];
  if (!mems.length && !decs.length && Array.isArray(atlas.items)) {
    return atlas.items
      .filter((x) => x && (x.artifact_type === "memory" || x.artifact_type === "decision"))
      .map((x) => _maNormalizeArtifact(x, x.artifact_type));
  }
  return [...mems, ...decs].sort((a, b) => _maCompareByHeat(a, b, { includeLastUsed: false }));
}

function _maScopeLabel(item, projectProfiles) {
  if (item.scope === "ephemeral" || item.expires_at) {
    const exp = _maExpiryLabel(item.expires_at);
    const base = item.project ? `短期 · ${_maProjectDisplayName(item.project, projectProfiles)}` : "短期生效";
    return exp ? `${base}（${exp}）` : base;
  }
  if (!item.project || item.scope === "global") {
    return item.project ? _maProjectDisplayName(item.project, projectProfiles) : "全局生效";
  }
  return _maProjectDisplayName(item.project, projectProfiles);
}

function _maPrivacyMeta(tier) {
  if (tier === "local_only") return { label: "旧版受限记录", dotCls: "amber", chipCls: "amber" };
  if (tier === "redacted") return { label: "脱敏可见", dotCls: "accent", chipCls: "accent" };
  return { label: "Agent 可用", dotCls: "ok", chipCls: "ok" };
}

function _maProvCacheKey(targetKind, targetId) {
  return `${targetKind}:${targetId}:${STATE.maPrivacy || "all"}:${STATE.maRedactPreview ? "1" : "0"}`;
}

let _maSearchTimer = null;
let _maSearchReloading = false;
let _maAtlasReqSeq = 0;
let _maProvReqSeq = 0;
let _maPendingNarrowDetailScrollKey = "";

function _maConsumeNarrowDetailScrollIfReady(expectedKey) {
  if (!_maPendingNarrowDetailScrollKey) return;
  if (typeof window === "undefined" || window.innerWidth > 1020) {
    _maPendingNarrowDetailScrollKey = "";
    return;
  }
  if (STATE.tab !== "memory") {
    _maPendingNarrowDetailScrollKey = "";
    return;
  }
  if (STATE.maProvenanceLoading) return;
  const curKey = String(STATE.maSelectedKey || "");
  if (!curKey || curKey !== _maPendingNarrowDetailScrollKey) return;
  if (expectedKey && expectedKey !== curKey) return;
  _maPendingNarrowDetailScrollKey = "";
  const scrollToDetail = () => {
    const detailWrap = document.querySelector("#tab-memory .mv2-detail-wrap");
    if (detailWrap && typeof detailWrap.scrollIntoView === "function") {
      detailWrap.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(scrollToDetail);
  else scrollToDetail();
}
let _maGraphReqSeq = 0;
let _maGraphController = null;
let _maGraphMountKey = "";
let _maGraphSavedTransform = null;
let _maPendingFocusHashId = null;
let _maInitialFocusConsumed = false;
let _maSkipNextLibraryFocusRefresh = null;
let _maLastSidebarProject = "";

function _maInferKindFromId(id) {
  const s = String(id || "");
  if (s.startsWith("dec_")) return "decision";
  if (s.startsWith("ev_")) return "raw";
  if (s.startsWith("ep_")) return "episode";
  if (s.startsWith("src:") || s.startsWith("src_")) return "source";
  return "memory";
}

function _maParseFocusHash(rawHash) {
  try {
    const cleaned = String(rawHash || "").replace(/^#\/?/, "").trim();
    const pathPart = cleaned.split("?")[0];
    const parts = pathPart.split("/");
    if (decodeURIComponent(parts[0] || "") !== "memory") return null;
    if (decodeURIComponent(parts[1] || "") !== "focus") return null;
    const focusId = decodeURIComponent(parts.slice(2).join("/") || "").trim();
    return focusId || null;
  } catch (_) {
    return null;
  }
}

function _maSyncFocusHash() {
  try {
    if (STATE.tab !== "memory") return;
    if (STATE.maViewMode === "graph" && STATE.maGraphMode === "ego" && STATE.maGraphFocusId) {
      const targetHash = `#memory/focus/${encodeURIComponent(STATE.maGraphFocusId)}`;
      if (location.hash !== targetHash) history.replaceState(null, "", targetHash);
    } else if (location.hash && location.hash.startsWith("#memory/focus/")) {
      history.replaceState(null, "", "#memory");
    }
  } catch (_) {}
}

function _maClearSidebarProjectFilter() {
  if (!STATE.project) return false;
  STATE.project = "";
  _maLastSidebarProject = "";
  const sel = document.getElementById("projectSel");
  if (sel) sel.value = "";
  if (typeof renderSidebar === "function") renderSidebar();
  return true;
}

function _maApplyPrivacyAndQuery(allItems, opts) {
  const q = (opts && opts.ignoreQuery) ? "" : (STATE.maQuery || "").trim().toLowerCase();
  const agentOnly = STATE.maPrivacy === "agent" || Boolean(STATE.maRedactPreview);
  return allItems.filter((it) => {
    if (STATE.maKind && STATE.maKind !== "all" && it.kind !== STATE.maKind) return false;
    if (agentOnly && (it.privacy_tier === "local_only" || it.needs_review)) return false;
    if (q) {
      const hay = `${it.title} ${it.raw_title} ${it.body} ${it.project} ${it.tags.join(" ")} ${it.evidence_sources.join(" ")}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function _maFilterItems(allItems) {
  const filtered = _maApplyPrivacyAndQuery(allItems);
  return filtered.filter((it) => (STATE.maIncludeInactive ? true : !it.inactive));
}

function _maPartitionData(atlas, allItems, projectProfiles) {
  const q = (STATE.maQuery || "").trim().toLowerCase();
  const baseItems = _maApplyPrivacyAndQuery(allItems, { ignoreQuery: true });
  const queryItems = q ? _maApplyPrivacyAndQuery(allItems) : baseItems;

  const activeAll = baseItems.filter((it) => !it.inactive && !it.is_dormant);
  const activeFiltered = queryItems.filter((it) => !it.inactive && !it.is_dormant);

  const historyAll = baseItems
    .filter((it) => it.inactive || it.is_dormant)
    .sort((a, b) => {
      if (a.is_dormant !== b.is_dormant) return a.is_dormant ? -1 : 1;
      return Number(b.updated_at || 0) - Number(a.updated_at || 0);
    });
  const historyFiltered = queryItems
    .filter((it) => it.inactive || it.is_dormant)
    .sort((a, b) => {
      if (a.is_dormant !== b.is_dormant) return a.is_dormant ? -1 : 1;
      return Number(b.updated_at || 0) - Number(a.updated_at || 0);
    });

  const userProfile = (atlas && atlas.user_profile && typeof atlas.user_profile === "object") ? atlas.user_profile : {};
  const rawTraits = !userProfile.needs_review && Array.isArray(userProfile.static_traits) ? userProfile.static_traits.filter(Boolean) : [];
  const rawFocus = !userProfile.needs_review && Array.isArray(userProfile.dynamic_focus) ? userProfile.dynamic_focus.filter((f) => f && f.text) : [];

  const aboutHabitsAll = activeAll.filter((it) => !it.project && it.scope !== "ephemeral" && !it.expires_at);
  const aboutHabits = activeFiltered.filter((it) => !it.project && it.scope !== "ephemeral" && !it.expires_at);
  const aboutEphemeralAll = activeAll.filter((it) => !it.project && (it.scope === "ephemeral" || Boolean(it.expires_at)));
  const aboutEphemeral = activeFiltered.filter((it) => !it.project && (it.scope === "ephemeral" || Boolean(it.expires_at)));

  const profileTraits = rawTraits
    .map((txt, idx) => {
      const s = String(txt || "").trim();
      return {
        key: `trait:${idx}`,
        profile_kind: "trait",
        kind_label: "长期画像",
        title: _maReadableTitle(s, s),
        body: s,
        scope: "全局生效 · 个人长期画像",
      };
    })
    .filter((t) => !q || `${t.title} ${t.body}`.toLowerCase().includes(q));

  const profileFocus = rawFocus
    .map((f, idx) => {
      const projSlug = String(f.project || "").trim();
      const projName = projSlug ? _maProjectDisplayName(projSlug, projectProfiles) : "";
      const txt = String(f.text || "").trim();
      const label = projName ? `${projName} · ${txt}` : txt;
      return {
        key: `focus:${idx}`,
        profile_kind: "focus",
        kind_label: "近期焦点",
        project: projSlug,
        project_display: projName,
        title: label,
        body: txt,
        expires_at: f.expires_at || null,
        remain: _maExpiryLabel(f.expires_at),
        scope: "近期焦点 · 自动衰减",
      };
    })
    .filter((f) => !q || `${f.title} ${f.body} ${f.project}`.toLowerCase().includes(q));

  // Build project buckets from ALL active non-dormant items so project pills stay stable while searching
  const projMap = new Map();
  activeAll.forEach((it) => {
    if (!it.project) return;
    if (!projMap.has(it.project)) {
      projMap.set(it.project, {
        slug: it.project,
        displayName: _maProjectDisplayName(it.project, projectProfiles),
        profile: projectProfiles[it.project] || null,
        allItems: [],
        items: [],
        maxUpdatedAt: 0,
      });
    }
    const bucket = projMap.get(it.project);
    bucket.allItems.push(it);
    bucket.maxUpdatedAt = Math.max(bucket.maxUpdatedAt, Number(it.updated_at || 0));
  });
  activeFiltered.forEach((it) => {
    if (!it.project || !projMap.has(it.project)) return;
    projMap.get(it.project).items.push(it);
  });

  const sortedBuckets = Array.from(projMap.values()).sort(
    (a, b) => b.allItems.length - a.allItems.length || b.maxUpdatedAt - a.maxUpdatedAt || a.slug.localeCompare(b.slug),
  );
  const presentSlugs = new Set(sortedBuckets.map((b) => b.slug));
  const childByParent = new Map();
  const rootBuckets = [];
  sortedBuckets.forEach((b) => {
    const parentSlug = b.profile && b.profile.parent_project ? String(b.profile.parent_project) : "";
    b.parentProject = parentSlug || null;
    if (parentSlug && parentSlug !== b.slug && presentSlugs.has(parentSlug)) {
      if (!childByParent.has(parentSlug)) childByParent.set(parentSlug, []);
      childByParent.get(parentSlug).push(b);
    } else {
      rootBuckets.push(b);
    }
  });
  const projects = [];
  rootBuckets.forEach((b) => {
    projects.push(b);
    const children = childByParent.get(b.slug) || [];
    children.forEach((cb) => {
      cb.isChildProject = true;
      cb.parentDisplayName = b.displayName;
      projects.push(cb);
    });
  });

  const hasAnyAboutUnfiltered = Boolean(aboutHabitsAll.length || aboutEphemeralAll.length || rawTraits.length || rawFocus.length);

  return {
    activeAll,
    activeFiltered,
    aboutHabits,
    aboutEphemeral,
    profileTraits,
    profileFocus,
    projects,
    historyAll,
    historyFiltered,
    hasAnyAboutUnfiltered,
  };
}

function _maResolveEffectiveLens(part) {
  if (STATE.project) return "projects";
  if (STATE.maLens === "markdown") return "markdown";
  if (STATE.maLens === "history") return "history";
  if (STATE.maLens === "projects") return "projects";
  if (!STATE.maLensExplicit && !part.hasAnyAboutUnfiltered && part.projects.length > 0) {
    return "projects";
  }
  return "about";
}

function _maResolveSelectedItem(allItems, visibleList) {
  const key = STATE.maSelectedKey || "";
  if (key) {
    const colonIdx = key.indexOf(":");
    const selKind = colonIdx > 0 ? key.slice(0, colonIdx) : "memory";
    const selId = colonIdx > 0 ? key.slice(colonIdx + 1) : key;
    const hitVisible = visibleList.find((x) => x.key === key || x.id === selId);
    if (hitVisible) return hitVisible;
    if (STATE.maExplicitSelection) {
      const hitAll = allItems.find((x) => x.key === key || x.id === selId);
      if (hitAll) return hitAll;
      const ck = _maProvCacheKey(selKind, selId);
      const cached = STATE.maProvenanceCache[ck];
      if (cached && cached.target) {
        return _maNormalizeArtifact(cached.target, cached.target_kind || selKind);
      }
      return null;
    }
  }
  return visibleList[0] || null;
}

function _maResolveActiveFocusTarget() {
  if (STATE.maReverseRawId) {
    const rid = String(STATE.maReverseRawId);
    const cached = STATE.maProvenanceCache[_maProvCacheKey("raw", rid)];
    const title = (cached && cached.target && cached.target.title) || rid;
    return { id: rid, kind: "raw", label: String(title) };
  }
  if (STATE.maSelectedEpisodeNode && STATE.maSelectedEpisodeNode.id) {
    const ep = STATE.maSelectedEpisodeNode;
    const isSynthetic = ep.node_kind === "source" || Boolean(ep.meta && ep.meta.synthetic);
    if (!isSynthetic) {
      return { id: String(ep.id), kind: String(ep.node_kind || "episode"), label: String(ep.label || ep.id) };
    }
  }
  const allItems = _maAllItemsFromAtlas(STATE.memAtlas);
  const visible = _maFilterItems(allItems);
  const selected = _maResolveSelectedItem(allItems, visible);
  if (selected && selected.id) {
    return { id: String(selected.id), kind: String(selected.artifact_type || "memory"), label: String(selected.title || selected.id) };
  }
  if (STATE.memSelectedId) {
    const sid = String(STATE.memSelectedId);
    const hit = allItems.find((x) => x.id === sid);
    if (hit) {
      return { id: hit.id, kind: String(hit.artifact_type || "memory"), label: String(hit.title || hit.id) };
    }
    return { id: sid, kind: _maInferKindFromId(sid), label: sid };
  }
  const first = visible[0] || allItems[0] || null;
  if (first && first.id) {
    return { id: String(first.id), kind: String(first.artifact_type || "memory"), label: String(first.title || first.id) };
  }
  return null;
}

function _maApplyPreferredGraphFocus(opts) {
  _maStateInit();
  if (STATE.maGraphPinnedGlobal === true) {
    STATE.maGraphMode = "flow";
    STATE.maGraphFocusId = null;
    return false;
  }
  const target = _maResolveActiveFocusTarget();
  if (!target || !target.id) {
    STATE.maGraphMode = "flow";
    STATE.maGraphFocusId = null;
    STATE.maGraphBreadcrumbs = [];
    return false;
  }
  const changed = STATE.maGraphMode !== "ego" || String(STATE.maGraphFocusId || "") !== String(target.id);
  STATE.maGraphMode = "ego";
  STATE.maGraphFocusId = String(target.id);
  const preserveCrumbs = Boolean(opts && opts.preserveBreadcrumbs);
  if (!preserveCrumbs || !STATE.maGraphBreadcrumbs.length || STATE.maGraphBreadcrumbs[STATE.maGraphBreadcrumbs.length - 1].id !== target.id) {
    STATE.maGraphBreadcrumbs = [target];
  }
  if (changed) {
    _maGraphSavedTransform = null;
    _maGraphMountKey = "";
  }
  return true;
}

function _maRenderCenterActionBtn(kind, id, label) {
  const isAlreadyCenter = Boolean(
    STATE.maViewMode === "graph"
    && STATE.maGraphMode === "ego"
    && STATE.maGraphFocusId
    && String(STATE.maGraphFocusId) === String(id),
  );
  if (isAlreadyCenter) {
    return `<span class="ma-center-tag" aria-current="true">当前中心</span>`;
  }
  if (STATE.maViewMode === "graph") {
    return `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="open-graph-ego" data-kind="${esc(kind)}" data-id="${esc(id)}" data-label="${esc(label)}">设为中心</button>`;
  }
  return `<button type="button" class="md-btn md-btn--text md-btn--compact mv2-util-btn" data-ma-action="open-graph-ego" data-kind="${esc(kind)}" data-id="${esc(id)}" data-label="${esc(label)}">${_MA_SVG.graph}<span>关系图</span></button>`;
}

function _maOpenGraphEgo(focusId, nodeKind, label, opts) {
  _maStateInit();
  if (!focusId) return;
  const kind = nodeKind || _maInferKindFromId(focusId);
  const keepCrumbs = Boolean(opts && opts.fromBreadcrumb);
  STATE.maViewMode = "graph";
  STATE.maGraphPinnedGlobal = false;
  STATE.maGraphMode = "ego";
  STATE.maGraphFocusId = String(focusId);
  STATE.maGraphEdgePopOpen = false;
  STATE.maProjectPopOpen = false;
  STATE.maShowCompose = false;
  STATE.maEditingId = null;

  if (!keepCrumbs) {
    const entry = { id: String(focusId), kind, label: String(label || focusId) };
    const existingIdx = STATE.maGraphBreadcrumbs.findIndex((b) => b.id === entry.id);
    if (existingIdx >= 0) {
      STATE.maGraphBreadcrumbs = STATE.maGraphBreadcrumbs.slice(0, existingIdx + 1);
      if (label) STATE.maGraphBreadcrumbs[existingIdx].label = String(label);
    } else {
      STATE.maGraphBreadcrumbs = [...STATE.maGraphBreadcrumbs, entry].slice(-8);
    }
  }

  _maSyncSelectionForGraphNode({ id: String(focusId), node_kind: kind, label: String(label || focusId) }, { silentRender: true });
  _maSyncFocusHash();
  _maGraphSavedTransform = null;
  _maGraphMountKey = "";
  renderMemory();
  loadMemoryGraph();
}

function _maSyncSelectionForGraphNode(node, opts) {
  if (!node || !node.id) return;
  const nid = String(node.id);
  const nk = String(node.node_kind || _maInferKindFromId(nid));
  const silent = Boolean(opts && opts.silentRender);
  STATE.maShowCompose = false;
  STATE.maEditingId = null;
  STATE.maSelectedProfileKey = null;
  if (nk === "raw") {
    STATE.maSelectedEpisodeNode = null;
    STATE.maReverseRawId = nid;
    if (!silent) renderMemory();
    loadMemoryProvenance("raw", nid);
  } else if (nk === "episode" || nk === "source") {
    STATE.maReverseRawId = null;
    STATE.maSelectedEpisodeNode = node;
    if (!silent) renderMemory();
  } else {
    const artKind = nk === "decision" ? "decision" : "memory";
    STATE.maSelectedEpisodeNode = null;
    STATE.maReverseRawId = null;
    STATE.maSelectedKey = `${artKind}:${nid}`;
    STATE.memSelectedId = nid;
    STATE.maExplicitSelection = true;
    const ck = _maProvCacheKey(artKind, nid);
    if (!STATE.maProvenanceCache[ck]) STATE.maProvenanceLoading = true;
    if (!silent) renderMemory();
    loadMemoryProvenance(artKind, nid);
  }
}

async function loadMemoryGraph(opts) {
  _maStateInit();
  const seq = ++_maGraphReqSeq;
  const silent = Boolean(opts && opts.silent);
  if (!silent) STATE.maGraphLoading = true;
  STATE.maGraphError = "";
  if (STATE.tab === "memory" && STATE.maViewMode === "graph") renderMemory();
  try {
    const mode = STATE.maGraphMode === "ego" && STATE.maGraphFocusId ? "ego" : "flow";
    const params = new URLSearchParams({
      mode,
      privacy: STATE.maPrivacy || "all",
      include_superseded: "true",
      include_dismissed: STATE.maIncludeInactive ? "true" : "false",
      include_entities: STATE.maGraphEntities ? "true" : "false",
      include_l1_links: STATE.maGraphL1Links ? "true" : "false",
      max_nodes: "80",
    });
    if (mode === "ego" && STATE.maGraphFocusId) {
      params.set("focus_id", STATE.maGraphFocusId);
    }
    if (STATE.project) params.set("project", STATE.project);
    if (STATE.maKind && STATE.maKind !== "all") params.set("kind", STATE.maKind);
    if (STATE.maRedactPreview) params.set("redact_preview", "true");
    if (STATE.maQuery && STATE.maQuery.trim()) params.set("q", STATE.maQuery.trim());

    let data;
    try {
      data = await _maFetchJson("/api/memory/graph?" + params.toString());
    } catch (err) {
      if (err && err.status === 404 && mode === "ego") {
        throw new Error("当前隐私或筛选条件下该聚焦节点不可见，可切换为全局流查看");
      }
      throw err;
    }
    if (seq !== _maGraphReqSeq) return;
    if (data && Array.isArray(data.nodes)) {
      const atlasById = new Map(_maAllItemsFromAtlas(STATE.memAtlas).map((x) => [x.id, x]));
      const projectProfiles = _maNormalizeProjectProfiles(STATE.memAtlas && STATE.memAtlas.project_profiles);
      data.nodes.forEach((n) => {
        if (!n || !n.id) return;
        const art = atlasById.get(String(n.id));
        if (art && art.title) {
          n.label = art.title;
        } else if (n.label) {
          n.label = _maReadableTitle(n.label, n.sublabel || (n.meta && n.meta.summary) || "");
        }
        if (n.project) {
          n.project_display = _maProjectDisplayName(n.project, projectProfiles);
        }
        n.sublabel = _maHumanizeGraphSublabel(n, projectProfiles);
      });
    }
    STATE.maGraphData = data;
    STATE.maGraphLoading = false;
    STATE.maGraphError = "";
    _maGraphSavedTransform = null;
    _maGraphMountKey = "";

    if (data && data.focus_id && Array.isArray(data.nodes)) {
      const fNode = data.nodes.find((n) => String(n.id) === String(data.focus_id));
      if (fNode) {
        const idx = STATE.maGraphBreadcrumbs.findIndex((b) => b.id === String(data.focus_id));
        if (idx >= 0) {
          STATE.maGraphBreadcrumbs[idx].label = String(fNode.label || fNode.id);
          STATE.maGraphBreadcrumbs[idx].kind = String(fNode.node_kind || STATE.maGraphBreadcrumbs[idx].kind);
        }
        if ((fNode.node_kind === "episode" || fNode.node_kind === "source") && STATE.maSelectedEpisodeNode && STATE.maSelectedEpisodeNode.id === fNode.id) {
          STATE.maSelectedEpisodeNode = fNode;
        }
      }
    }
    if (STATE.tab === "memory" && STATE.maViewMode === "graph") {
      renderMemory();
    }
  } catch (err) {
    if (seq !== _maGraphReqSeq) return;
    STATE.maGraphLoading = false;
    STATE.maGraphData = null;
    _maGraphSavedTransform = null;
    _maGraphMountKey = "";
    STATE.maGraphError = String((err && err.message) || err || "加载关系图失败");
    if (STATE.tab === "memory" && STATE.maViewMode === "graph") renderMemory();
  }
}

function _maMountGraphCanvas() {
  if (STATE.maViewMode !== "graph") {
    if (_maGraphController) {
      _maGraphController.destroy();
      _maGraphController = null;
    }
    return;
  }
  const host = document.getElementById("maGraphCanvas");
  const gData = STATE.maGraphData;
  if (!host || !gData || !Array.isArray(gData.nodes) || !gData.nodes.length) {
    if (_maGraphController) {
      _maGraphController.destroy();
      _maGraphController = null;
    }
    return;
  }
  if (typeof window === "undefined" || !window.RawMemoryGraph) return;

  const newKey = _maComputeGraphMountKey(gData);
  const currentSelId = STATE.maReverseRawId
    || (STATE.maSelectedEpisodeNode && STATE.maSelectedEpisodeNode.id)
    || (STATE.maSelectedKey ? STATE.maSelectedKey.slice(STATE.maSelectedKey.indexOf(":") + 1) : "")
    || gData.focus_id
    || "";

  // Preserve the mounted SVG DOM across selection changes so native browser dblclick fires reliably.
  if (newKey && newKey === _maGraphMountKey && _maGraphController && host.querySelector("svg.mg-svg")) {
    if (typeof _maGraphController.setSelected === "function") {
      _maGraphController.setSelected(currentSelId);
    }
    return;
  }

  const reuseTf = newKey === _maGraphMountKey ? _maGraphSavedTransform : null;

  if (_maGraphController) {
    _maGraphController.destroy();
    _maGraphController = null;
  }

  _maGraphController = window.RawMemoryGraph.mount(host, gData, {
    selectedId: currentSelId,
    initialTransform: reuseTf,
    onZoomChange(pct) {
      STATE.maGraphZoomPct = pct;
      if (_maGraphController && typeof _maGraphController.getTransform === "function") {
        _maGraphSavedTransform = _maGraphController.getTransform();
      }
      const badge = document.getElementById("maGraphZoomReadout");
      if (badge) badge.textContent = `${pct}%`;
    },
    onSelectNode(node) {
      if (_maGraphController && typeof _maGraphController.getTransform === "function") {
        _maGraphSavedTransform = _maGraphController.getTransform();
      }
      _maSyncSelectionForGraphNode(node);
    },
    onFocusNode(node) {
      if (node.node_kind === "source" || (node.meta && node.meta.synthetic)) {
        _maSyncSelectionForGraphNode(node);
        return;
      }
      _maOpenGraphEgo(node.id, node.node_kind, node.label);
    },
  });
  _maGraphMountKey = newKey;
  if (_maGraphController && typeof _maGraphController.getTransform === "function") {
    _maGraphSavedTransform = _maGraphController.getTransform();
  }
}

function _maScrollSelectedItemIntoView(targetId) {
  if (typeof document === "undefined") return;
  const run = () => {
    const root = document.getElementById("tab-memory");
    if (!root) return;
    const id = String(targetId || "");
    let el = null;
    if (id) {
      const items = root.querySelectorAll(".mv2-rail-item[data-id], .mv2-history-item[data-history-id]");
      for (const node of items) {
        if (node.getAttribute("data-id") === id || node.getAttribute("data-history-id") === id) {
          el = node;
          break;
        }
      }
    }
    if (!el) {
      el = root.querySelector(".mv2-rail-item.is-selected, .mv2-rail-item.on, .mv2-history-item.is-open");
    }
    if (el && typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  };
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(run);
  } else {
    setTimeout(run, 0);
  }
}

function _maApplySelectedTargetFromAtlas(target) {
  if (!target || !target.id || !STATE.memAtlas) return null;
  const id = String(target.id).trim();
  if (!id) return null;
  const allItems = _maAllItemsFromAtlas(STATE.memAtlas);
  const found = allItems.find((x) => x.id === id) || null;
  if (!found) return null;

  STATE.maSelectedKey = found.key;
  STATE.memSelectedId = found.id;
  STATE.maExplicitSelection = true;
  STATE.maSelectedProfileKey = null;
  STATE.maReverseRawId = null;
  STATE.maSelectedEpisodeNode = null;
  STATE.maShowCompose = false;
  STATE.maEditingId = null;

  if (STATE.maQuery && STATE.maQuery.trim()) {
    STATE.maQuery = "";
  }
  if (STATE.project && STATE.project !== (found.project || "")) {
    _maClearSidebarProjectFilter();
  }
  if (STATE.maPrivacy === "agent" && found.privacy_tier === "local_only") {
    STATE.maPrivacy = "all";
  }

  if (found.inactive || found.is_dormant) {
    STATE.maLens = "history";
    STATE.maLensExplicit = true;
    STATE.maHistoryExpandedKey = found.key;
    STATE.maHistoryFilter = "all";
  } else if (found.project) {
    STATE.maLens = "projects";
    STATE.maLensExplicit = true;
    STATE.maActiveProject = found.project;
    _maUncollapseBucketForItem(found);
  } else {
    STATE.maLens = "about";
    STATE.maLensExplicit = true;
    _maUncollapseBucketForItem(found);
  }

  if (target.expandEvidence) {
    STATE.maEvidenceOpen[found.id] = true;
  }
  STATE.maPendingSelectTarget = null;
  return found;
}

function navigateToMemoryItem(itemId, artifactKind, opts) {
  _maStateInit();
  if (STATE.maMdOffline) {
    if (STATE.tab !== "memory" && typeof switchTab === "function") switchTab("memory");
    else renderMemory();
    return;
  }
  const id = String(itemId || "").trim();
  if (!id) return;
  if (STATE.maMdOnly && _maMdDirty() && !window.confirm("离开会丢弃还没保存的内容。确定放弃草稿吗？")) return;
  const kind = artifactKind === "decision" || id.startsWith("dec_") ? "decision" : "memory";
  const expandEvidence = Boolean(opts && opts.expandEvidence);

  STATE.maViewMode = "tree";
  STATE.maReverseRawId = null;
  STATE.maSelectedEpisodeNode = null;
  STATE.maSelectedProfileKey = null;
  STATE.maShowCompose = false;
  STATE.maEditingId = null;
  STATE.maEditDraft = null;
  STATE.maEditPreviewMode = "edit";
  STATE.maComposePreviewMode = "edit";
  STATE.maFbPreviewOpen = false;
  STATE.maFbNoteDraft = "";
  STATE.maMoreMenuOpen = false;
  STATE.maProjectPopOpen = false;
  STATE.maSelectedKey = `${kind}:${id}`;
  STATE.memSelectedId = id;
  STATE.maExplicitSelection = true;
  if (expandEvidence) {
    STATE.maEvidenceOpen[id] = true;
  }

  const target = { id, kind, expandEvidence };
  STATE.maPendingSelectTarget = target;

  if (STATE.maMdOnly && STATE.maMdIndex && STATE.maMdIndex.enabled) {
    const allMd = _maFlattenMdCards(STATE.maMdIndex);
    const hit = allMd.find((c) => c.id === id || c.rel_path === id);
    if (hit) {
      STATE.maPendingSelectTarget = null;
      STATE.maMdSelectedPath = hit.rel_path;
      STATE.maMdShowCreate = false;
      STATE.maMdEditing = false;
      STATE.maMdEditDraft = null;
      STATE.maMdFilterStatus = "all";
      if (STATE.project && hit.project !== STATE.project) _maClearSidebarProjectFilter();
      if (STATE.tab !== "memory" && typeof switchTab === "function") {
        switchTab("memory");
      } else {
        renderMemory();
        _maLoadMdCard(hit.rel_path);
      }
      return;
    }
    if (STATE.tab !== "memory" && typeof switchTab === "function") {
      switchTab("memory");
    } else {
      loadMemoryLibrary({ silent: true });
    }
    return;
  }

  const applied = _maApplySelectedTargetFromAtlas(target);
  if (!applied) {
    if (STATE.maQuery && STATE.maQuery.trim()) STATE.maQuery = "";
    if (STATE.project) _maClearSidebarProjectFilter();
  }

  if (STATE.tab !== "memory" && typeof switchTab === "function") {
    switchTab("memory");
    if (applied) {
      renderMemory();
      loadMemoryProvenance(applied.artifact_type || kind, applied.id);
      _maScrollSelectedItemIntoView(applied.id);
    }
  } else if (!STATE.memAtlas) {
    if (!STATE.maLoading) loadMemoryLibrary();
  } else if (!applied) {
    if (!STATE.maLoading) loadMemoryLibrary({ silent: true });
    renderMemory();
  } else {
    renderMemory();
    loadMemoryProvenance(applied.artifact_type || kind, applied.id);
    _maScrollSelectedItemIntoView(applied.id);
  }
}

function navigateToMemoryFocus(focusId, nodeKind, label) {
  _maStateInit();
  const fid = String(focusId || "").trim();
  if (!fid) return;
  if (STATE.maMdOnly) {
    navigateToMemoryItem(fid, nodeKind);
    return;
  }
  const kind = String(nodeKind || _maInferKindFromId(fid));
  const title = String(label || fid);

  _maPendingFocusHashId = null;
  STATE.maViewMode = "graph";
  STATE.maGraphPinnedGlobal = false;
  STATE.maGraphMode = "ego";
  STATE.maGraphFocusId = fid;
  STATE.maGraphEdgePopOpen = false;
  STATE.maShowCompose = false;
  STATE.maEditingId = null;
  STATE.maSelectedProfileKey = null;
  STATE.maGraphData = null;
  STATE.maGraphError = "";
  _maGraphSavedTransform = null;
  _maGraphMountKey = "";

  const entry = { id: fid, kind, label: title };
  const existingIdx = STATE.maGraphBreadcrumbs.findIndex((b) => b.id === entry.id);
  if (existingIdx >= 0) {
    STATE.maGraphBreadcrumbs = STATE.maGraphBreadcrumbs.slice(0, existingIdx + 1);
    if (label) STATE.maGraphBreadcrumbs[existingIdx].label = title;
  } else {
    STATE.maGraphBreadcrumbs = [...STATE.maGraphBreadcrumbs, entry].slice(-8);
  }

  _maSyncSelectionForGraphNode({ id: fid, node_kind: kind, label: title }, { silentRender: true });

  if (STATE.tab !== "memory" && typeof switchTab === "function") {
    _maSkipNextLibraryFocusRefresh = fid;
    switchTab("memory");
  } else if (!STATE.memAtlas && !STATE.maLoading) {
    _maSkipNextLibraryFocusRefresh = fid;
    loadMemoryLibrary();
  }

  _maSyncFocusHash();
  renderMemory();
  loadMemoryGraph();
}

if (typeof window !== "undefined") {
  window.navigateToMemoryFocus = navigateToMemoryFocus;
  window.navigateToMemoryItem = navigateToMemoryItem;
}

if (typeof window !== "undefined" && !window.__rmAtlasFocusHashBound) {
  window.__rmAtlasFocusHashBound = true;
  window.addEventListener("hashchange", (ev) => {
    const rawNew = (ev && ev.newURL && ev.newURL.includes("#"))
      ? ev.newURL.slice(ev.newURL.indexOf("#"))
      : (typeof location !== "undefined" ? location.hash : "");
    const fid = _maParseFocusHash(rawNew);
    if (!fid) return;
    _maPendingFocusHashId = fid;
    if (STATE.tab === "memory") {
      _maPendingFocusHashId = null;
      if (STATE.maMdOnly) {
        navigateToMemoryItem(fid);
      } else {
        _maOpenGraphEgo(fid, _maInferKindFromId(fid), fid);
      }
    }
  }, true);
}

function _maBuildAtlasQueryParams(opts) {
  const params = new URLSearchParams({
    privacy: STATE.maPrivacy || "all",
    limit: String((opts && opts.limit) || 500),
  });
  if (opts && opts.offset != null && Number(opts.offset) > 0) {
    params.set("offset", String(Number(opts.offset)));
  }
  if (STATE.maRedactPreview) params.set("redact_preview", "true");
  if (STATE.maIncludeInactive || STATE.maLens === "history" || Boolean(STATE.maPendingSelectTarget)) {
    params.set("include_inactive", "true");
  }
  if (STATE.project) params.set("project", STATE.project);
  if (STATE.maQuery && STATE.maQuery.trim()) params.set("q", STATE.maQuery.trim());
  return params;
}

function _maMergeAtlasPage(prevAtlas, nextPage) {
  if (!prevAtlas || typeof prevAtlas !== "object") return nextPage;
  const dedupeById = (baseList, addList) => {
    const seen = new Set();
    const out = [];
    (baseList || []).forEach((x) => {
      if (x && x.id && !seen.has(String(x.id))) {
        seen.add(String(x.id));
        out.push(x);
      }
    });
    (addList || []).forEach((x) => {
      if (x && x.id && !seen.has(String(x.id))) {
        seen.add(String(x.id));
        out.push(x);
      }
    });
    return out;
  };
  const mergedMems = dedupeById(prevAtlas.memories, nextPage.memories);
  const mergedDecs = dedupeById(prevAtlas.decisions, nextPage.decisions);
  const mergedProj = (!Array.isArray(prevAtlas.project_profiles) && !Array.isArray(nextPage.project_profiles))
    ? { ...(prevAtlas.project_profiles || {}), ...(nextPage.project_profiles || {}) }
    : (nextPage.project_profiles || prevAtlas.project_profiles);
  return {
    ...prevAtlas,
    ...nextPage,
    user_profile: nextPage.user_profile || prevAtlas.user_profile,
    project_profiles: mergedProj,
    source_labels: { ...(prevAtlas.source_labels || {}), ...(nextPage.source_labels || {}) },
    evidence_index: (prevAtlas.evidence_index || nextPage.evidence_index)
      ? { ...(prevAtlas.evidence_index || {}), ...(nextPage.evidence_index || {}) }
      : undefined,
    episodes_index: (prevAtlas.episodes_index || nextPage.episodes_index)
      ? { ...(prevAtlas.episodes_index || {}), ...(nextPage.episodes_index || {}) }
      : undefined,
    memories: mergedMems,
    decisions: mergedDecs,
    summary: {
      ...(prevAtlas.summary || {}),
      ...(nextPage.summary || {}),
      total_memories: mergedMems.length,
      total_decisions: mergedDecs.length,
      total_artifacts: mergedMems.length + mergedDecs.length,
    },
    pagination: nextPage.pagination || prevAtlas.pagination || null,
  };
}

function _maSyncGlobalSidebarCaches(atlas) {
  if (!atlas || typeof atlas !== "object") return;
  if (STATE.project) return;
  if (STATE.maQuery && STATE.maQuery.trim()) return;
  if ((STATE.maPrivacy || "all") !== "all" || STATE.maRedactPreview) return;
  const counts = {};
  [...(Array.isArray(atlas.memories) ? atlas.memories : []), ...(Array.isArray(atlas.decisions) ? atlas.decisions : [])]
    .forEach((item) => {
      const p = String((item && (item.project || (item.effective_scope && item.effective_scope.project))) || "").trim();
      if (p && p !== "unassigned") counts[p] = (counts[p] || 0) + 1;
    });
  STATE.memAtlasGlobalCounts = counts;
  const rawProfs = atlas.project_profiles;
  const profSlugs = [];
  if (Array.isArray(rawProfs)) {
    rawProfs.forEach((p) => { if (p && (p.project || p.slug)) profSlugs.push(String(p.project || p.slug)); });
  } else if (rawProfs && typeof rawProfs === "object") {
    Object.keys(rawProfs).forEach((k) => { if (k && k !== "unassigned") profSlugs.push(k); });
  }
  STATE.memAtlasGlobalProfiles = profSlugs;
  const summary = atlas.summary || {};
  const allItems = _maAllItemsFromAtlas(atlas);
  const memCnt = summary.active_memories != null
    ? Number(summary.active_memories)
    : (summary.memories_active != null
        ? Number(summary.memories_active)
        : allItems.filter((x) => x.artifact_type === "memory" && !x.inactive).length);
  const decCnt = summary.active_decisions != null
    ? Number(summary.active_decisions)
    : (summary.decisions_active != null
        ? Number(summary.decisions_active)
        : allItems.filter((x) => x.artifact_type === "decision" && !x.inactive).length);
  STATE.memAtlasGlobalActiveTotal = memCnt + decCnt;
}

async function loadMoreMemoryAtlas() {
  _maStateInit();
  const atlas = STATE.memAtlas;
  if (!atlas || STATE.maLoadingMore || STATE.maLoading) return;
  const pag = atlas.pagination || null;
  if (!pag || !pag.has_more) return;

  const seq = _maAtlasReqSeq;
  const loadedCount = (Array.isArray(atlas.memories) ? atlas.memories.length : 0)
    + (Array.isArray(atlas.decisions) ? atlas.decisions.length : 0);
  const pageLimit = Math.max(1, Number(pag.limit || 100));
  const nextOffset = (pag.offset != null && pag.limit != null)
    ? (Number(pag.offset) + Number(pag.limit))
    : loadedCount;

  STATE.maLoadingMore = true;
  renderMemory();
  try {
    const params = _maBuildAtlasQueryParams({ limit: pageLimit, offset: nextOffset });
    const pageData = await _maFetchJson("/api/memory/atlas?" + params.toString());
    if (seq !== _maAtlasReqSeq) return;
    STATE.memAtlas = _maMergeAtlasPage(STATE.memAtlas, pageData);
    STATE.memLibrary = STATE.memAtlas;
    _maSyncGlobalSidebarCaches(STATE.memAtlas);
  } catch (err) {
    console.error("loadMoreMemoryAtlas failed:", err);
    if (typeof showToast === "function") showToast("加载更多记忆失败");
  } finally {
    if (seq === _maAtlasReqSeq) {
      STATE.maLoadingMore = false;
      if (STATE.tab === "memory") renderMemory();
    }
  }
}

async function loadMemoryLibrary(opts) {
  _maStateInit();
  if (STATE.maMdOffline) {
    if (STATE.tab === "memory" && !document.querySelector("#tab-memory .mdm-offline")) renderMemory();
    return;
  }
  if (!_maInitialFocusConsumed && typeof location !== "undefined") {
    const initFid = _maParseFocusHash(location.hash);
    if (initFid) {
      _maPendingFocusHashId = initFid;
    }
    _maInitialFocusConsumed = true;
  }

  const seq = ++_maAtlasReqSeq;
  const silent = Boolean(opts && opts.silent);

  // Markdown-First Single-Source Detection: when `<data_dir>/memory/` is active,
  // Memory tab operates exclusively on pure Markdown files (zero SQLite atlas clutter).
  // Cache negative probes so legacy atlas actions stay synchronous without extra round-trips.
  const shouldProbeMd = STATE.maMdOnly || !STATE.maMdProbeDisabled || Boolean(opts && opts.reprobeMd);
  if (shouldProbeMd) {
    try {
      const mdIdx = await _maFetchJson("/api/v2/md-memory/index?include_archived=true", { cache: "no-store" });
      if (seq !== _maAtlasReqSeq) return;
      if (mdIdx && typeof mdIdx.enabled === "boolean") {
        if (_maMdDisconnected(mdIdx)) return _maMdSuspend(mdIdx);
        if (mdIdx && mdIdx.enabled === true) {
          if (_maMdDraftChangedOnDisk(mdIdx)) return _maMdSuspend(mdIdx, false, true);
          STATE.maMigrationAvailable = false;
          STATE.maMdProbeDisabled = false;
          STATE.maMdOnly = true;
          STATE.maMdIndex = mdIdx;
          STATE.maMdError = "";
          STATE.maMdLoading = false;
          STATE.maLoading = false;
          STATE.maLens = "markdown";
          STATE.maViewMode = "tree";
          _maSyncSidebarFromMdIndex(mdIdx);
          if (_maMdDirty()) {
            // A silent refresh must not redirect an in-progress draft to a different project.
            if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
            return;
          }
          if (
            STATE.maMdFilterStatus === "needs_review"
            && Number((mdIdx.counts && mdIdx.counts.pending_review) || 0) === 0
          ) {
            STATE.maMdFilterStatus = "all";
          }

          const prevPath = STATE.maMdSelectedPath || "";
          // Resolve optional focus target (from Today / sidebar project click / hash)
          const allMdCards = _maFlattenMdCards(mdIdx);
          if (STATE.maPendingSelectTarget) {
            const targetId = String(STATE.maPendingSelectTarget.id || "");
            STATE.maPendingSelectTarget = null;
            const found = targetId ? allMdCards.find((c) => c.id === targetId || c.rel_path === targetId) : null;
            if (found) {
              STATE.maMdSelectedPath = found.rel_path;
              STATE.maMdFilterStatus = "all";
            }
          } else if (_maPendingFocusHashId) {
            const fid = _maPendingFocusHashId;
            _maPendingFocusHashId = null;
            const found = allMdCards.find((c) => c.id === fid || c.rel_path === fid);
            if (found) {
              STATE.maMdSelectedPath = found.rel_path;
              STATE.maMdFilterStatus = "all";
            }
          } else if (STATE.project && STATE.project !== _maLastSidebarProject) {
            _maLastSidebarProject = STATE.project;
            const projReadme = allMdCards.find(
              (c) => c.project === STATE.project && c.kind === "project",
            ) || allMdCards.find((c) => c.project === STATE.project);
            if (projReadme) STATE.maMdSelectedPath = projReadme.rel_path;
          } else if (!STATE.project && _maLastSidebarProject) {
            _maLastSidebarProject = "";
          }

          if (!STATE.maMdSelectedPath) STATE.maMdSelectedPath = "MEMORY.md";
          if (
            STATE.maMdSelectedPath !== "MEMORY.md"
            && !allMdCards.some((c) => c.rel_path === STATE.maMdSelectedPath)
          ) {
            STATE.maMdSelectedPath = "MEMORY.md";
            STATE.maMdCardDetail = null;
          }
          const pathChanged = Boolean(prevPath && prevPath !== STATE.maMdSelectedPath);
          if (pathChanged) {
            _maResetMdEditState();
            STATE.maMdCardDetail = null;
          }
          if (STATE.tab === "memory") renderMemory();
          if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
          else if (typeof renderSidebar === "function") renderSidebar();
          if (STATE.maMdSelectedPath && STATE.maMdSelectedPath !== "MEMORY.md") {
            const editingSameCard = !pathChanged && (STATE.maMdEditing || STATE.maMdShowCreate);
            if (!editingSameCard) {
              const keepInPlace = Boolean(
                silent
                && !pathChanged
                && STATE.maMdCardDetail
                && STATE.maMdCardDetail.card
                && STATE.maMdCardDetail.card.rel_path === STATE.maMdSelectedPath,
              );
              await _maLoadMdCard(STATE.maMdSelectedPath, { silent: keepInPlace });
            }
          }
          return;
        }
        // Valid non-enabled response: disable future probes for legacy sessions
        STATE.maMigrationAvailable = mdIdx?.enabled === false && mdIdx.migration_available === true;
        STATE.maMdProbeDisabled = true;
      } else return _maMdSuspend(null, true);
    } catch (_) {
      if (seq === _maAtlasReqSeq) _maMdSuspend(null, true);
      return;
    }
    if (seq !== _maAtlasReqSeq) return;
    if (STATE.maMdOnly) return _maMdSuspend(null, true);
  }

  STATE.maMdOnly = false;
  if (STATE.maLens === "markdown" && !STATE.maLensExplicit) STATE.maLens = "about";

  // Sync sidebar project selection into Lens 2 (活跃项目)
  if (STATE.project && STATE.project !== _maLastSidebarProject) {
    _maLastSidebarProject = STATE.project;
    STATE.maLens = "projects";
    STATE.maLensExplicit = true;
    STATE.maActiveProject = STATE.project;
    STATE.maViewMode = "tree";
    STATE.maSelectedProfileKey = null;
    STATE.maShowCompose = false;
  } else if (!STATE.project && _maLastSidebarProject) {
    _maLastSidebarProject = "";
  }

  STATE.maLoadingMore = false;
  STATE.maGroupVisibleLimits = {};
  if (!silent) STATE.maLoading = true;
  if (STATE.tab === "memory" && !STATE.memAtlas) renderMemory();
  try {
    const params = _maBuildAtlasQueryParams({ limit: 500 });
    const data = await _maFetchJson("/api/memory/atlas?" + params.toString());
    if (seq !== _maAtlasReqSeq) return;
    _maSearchReloading = false;
    STATE.memAtlas = data;
    STATE.memLibrary = data;
    _maSyncGlobalSidebarCaches(data);
    STATE.maLoading = false;

    const skipFocusId = _maSkipNextLibraryFocusRefresh;
    _maSkipNextLibraryFocusRefresh = null;

    let appliedPendingTarget = null;
    if (STATE.maPendingSelectTarget) {
      const pending = STATE.maPendingSelectTarget;
      appliedPendingTarget = _maApplySelectedTargetFromAtlas(pending);
      STATE.maPendingSelectTarget = null;
    }

    if (STATE.tab === "memory" && _maPendingFocusHashId) {
      const fid = _maPendingFocusHashId;
      _maPendingFocusHashId = null;
      const allItemsForHash = _maAllItemsFromAtlas(data);
      const foundArt = allItemsForHash.find((x) => x.id === fid);
      _maOpenGraphEgo(
        fid,
        foundArt ? foundArt.artifact_type : _maInferKindFromId(fid),
        foundArt ? foundArt.title : fid,
      );
      if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
      else if (typeof renderSidebar === "function") renderSidebar();
      return;
    }

    const allItems = _maAllItemsFromAtlas(data);
    const projectProfiles = _maNormalizeProjectProfiles(data.project_profiles);
    const part = _maPartitionData(data, allItems, projectProfiles);
    const effectiveLens = _maResolveEffectiveLens(part);

    // Determine visible items in the active lens for default selection
    const activeProjForSel = effectiveLens === "projects" ? _maResolveActiveProject(part.projects) : null;
    const lensItems = _maOrderedLensItems(effectiveLens, part, activeProjForSel);

    const keepExplicit = Boolean(
      STATE.maExplicitSelection
      && STATE.maSelectedKey
      && !STATE.maRedactPreview
      && STATE.maPrivacy === "all"
      && !(STATE.maQuery && STATE.maQuery.trim()),
    );
    if (
      !STATE.maReverseRawId
      && !STATE.maSelectedEpisodeNode
      && !STATE.maSelectedProfileKey
      && !keepExplicit
      && (!STATE.maSelectedKey || !lensItems.some((x) => x.key === STATE.maSelectedKey))
    ) {
      const first = lensItems[0] || null;
      STATE.maSelectedKey = first ? first.key : null;
      STATE.memSelectedId = first ? first.id : null;
      STATE.maExplicitSelection = false;
      if (!first && effectiveLens === "about") {
        const firstProf = part.profileTraits[0] || part.profileFocus[0] || null;
        STATE.maSelectedProfileKey = firstProf ? firstProf.key : null;
      }
    }

    if (STATE.tab === "memory") {
      const skipDupFocus = Boolean(skipFocusId && STATE.maGraphFocusId === skipFocusId);
      if (STATE.maViewMode === "graph" && !skipDupFocus && !STATE.maGraphPinnedGlobal) {
        const visibleAll = _maFilterItems(allItems);
        const focusStillVisible = STATE.maGraphFocusId && (
          STATE.maReverseRawId === STATE.maGraphFocusId
          || (STATE.maSelectedEpisodeNode && STATE.maSelectedEpisodeNode.id === STATE.maGraphFocusId)
          || visibleAll.some((x) => x.id === STATE.maGraphFocusId)
        );
        if (!focusStillVisible) {
          _maApplyPreferredGraphFocus();
          _maSyncFocusHash();
        }
      }
      renderMemory();
      if (appliedPendingTarget) {
        _maScrollSelectedItemIntoView(appliedPendingTarget.id);
      }
      if (STATE.maViewMode === "graph" && !skipDupFocus) {
        loadMemoryGraph({ silent: Boolean(STATE.maGraphData) });
      }
      if (!skipDupFocus) {
        if (STATE.maReverseRawId) {
          loadMemoryProvenance("raw", STATE.maReverseRawId);
        } else if (!STATE.maSelectedEpisodeNode && !STATE.maSelectedProfileKey && STATE.maSelectedKey && !STATE.maShowCompose) {
          const [selKind, selId] = STATE.maSelectedKey.split(":");
          if (selKind && selId) loadMemoryProvenance(selKind, selId);
        }
      }
    }
    if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
    else if (typeof renderSidebar === "function") renderSidebar();
  } catch (err) {
    if (seq !== _maAtlasReqSeq) return;
    _maSearchReloading = false;
    STATE.maLoading = false;
    console.error("loadMemoryLibrary failed:", err);
    if (STATE.tab === "memory") renderMemory();
  }
}

async function loadMemoryProvenance(targetKind, targetId, opts) {
  _maStateInit();
  if (!targetId) return;
  const force = Boolean(opts && opts.force);
  const cacheKey = _maProvCacheKey(targetKind, targetId);
  if (!STATE.maProvenanceCache || typeof STATE.maProvenanceCache !== "object") {
    STATE.maProvenanceCache = {};
  }
  if (!force && _maLruGet(STATE.maProvenanceCache, _maProvCacheOrder, cacheKey)) {
    STATE.maProvenanceLoading = false;
    STATE.maProvenanceError = "";
    renderMemory();
    _maConsumeNarrowDetailScrollIfReady(`${targetKind}:${targetId}`);
    return;
  }
  const seq = ++_maProvReqSeq;
  STATE.maProvenanceLoading = true;
  STATE.maProvenanceError = "";
  renderMemory();
  try {
    const params = new URLSearchParams({
      target_kind: targetKind,
      privacy: STATE.maPrivacy || "all",
      context_window: "1",
      evidence_limit: "20",
    });
    if (STATE.maRedactPreview) params.set("redact_preview", "true");
    const data = await _maFetchJson(`/api/memory/provenance/${encodeURIComponent(targetId)}?${params.toString()}`);
    if (seq !== _maProvReqSeq) return;
    if (!STATE.maProvenanceCache || typeof STATE.maProvenanceCache !== "object") {
      STATE.maProvenanceCache = {};
    }
    _maLruSet(STATE.maProvenanceCache, _maProvCacheOrder, cacheKey, data);
    STATE.maProvenanceLoading = false;
    STATE.maProvenanceError = "";
    renderMemory();
    _maConsumeNarrowDetailScrollIfReady(`${targetKind}:${targetId}`);
  } catch (err) {
    if (seq !== _maProvReqSeq) return;
    STATE.maProvenanceLoading = false;
    STATE.maProvenanceError = String((err && err.message) || err || "加载原文失败");
    if (STATE.maExplicitSelection && !STATE.maReverseRawId) {
      STATE.maExplicitSelection = false;
    }
    renderMemory();
    _maConsumeNarrowDetailScrollIfReady(`${targetKind}:${targetId}`);
  }
}

function _maResolveActiveProject(projects) {
  if (!projects || !projects.length) return null;
  if (STATE.project) {
    const hitSb = projects.find((p) => p.slug === STATE.project);
    if (hitSb) {
      STATE.maActiveProject = hitSb.slug;
      return hitSb;
    }
  }
  if (STATE.maActiveProject) {
    const hit = projects.find((p) => p.slug === STATE.maActiveProject);
    if (hit) return hit;
  }
  STATE.maActiveProject = projects[0].slug;
  return projects[0];
}

function _maNormalizeEpisodes(provData) {
  if (!provData || typeof provData !== "object") return [];
  const rawList = Array.isArray(provData.evidence_groups)
    ? provData.evidence_groups
    : (Array.isArray(provData.episodes)
        ? provData.episodes
        : (Array.isArray(provData.episode_groups) ? provData.episode_groups : []));

  return rawList.map((ep, idx) => {
    const evsRaw = Array.isArray(ep.events)
      ? ep.events
      : (Array.isArray(ep.evidence) ? ep.evidence : (Array.isArray(ep.items) ? ep.items : []));
    const events = evsRaw.map((ev) => {
      const winRaw = Array.isArray(ev.exchange_window)
        ? ev.exchange_window
        : (Array.isArray(ev.context_window) ? ev.context_window : (Array.isArray(ev.turns) ? ev.turns : []));
      const exchangeWindow = winRaw.map((t) => ({
        id: String(t.raw_id || t.id || ""),
        role: String(t.role || (t.is_cited ? "cited" : "context")),
        actor: String(t.actor || t.turn_role || ""),
        source: String(t.source || ev.source || ""),
        source_label: String(t.source_label || ""),
        t_start: t.t_start || 0,
        text: String(t.quote || t.snippet || t.body_preview || t.body_text || t.text || ""),
      }));
      return {
        id: String(ev.raw_id || ev.id || ""),
        source: String(ev.source || ep.primary_source || ""),
        source_label: String(ev.source_label || ""),
        connector: String(ev.connector || ""),
        session_id: String(ev.session_id || ""),
        title: String(ev.title || ""),
        snippet: String(ev.body_preview || ev.snippet || ev.quote || ev.body_text || ev.text || ""),
        actor: String(ev.actor || ev.turn_role || ""),
        t_start: ev.t_start || 0,
        privacy_tier: String(ev.privacy_tier || "shareable"),
        shared_by_count: Number(ev.shared_by_count || 0),
        body_truncated: Boolean(ev.truncated || ev.has_blob || ev.body_truncated || (ev.body_char_len && ev.body_char_len > 240)),
        transcript_status: String(ev.transcript_status || ""),
        transcript_status_label: String(ev.transcript_status_label || ""),
        asr_engine: String(ev.asr_engine || ""),
        exchange_window: exchangeWindow,
      };
    });
    return {
      id: String(ep.episode_id || ep.id || `ep_${idx}`),
      title: String(ep.title || "相关对话片段"),
      summary: String(ep.summary || ""),
      status: String(ep.status || ""),
      status_label: String(ep.status_label || ""),
      project: String(ep.project || ""),
      primary_source: String(ep.primary_source || (events[0] && events[0].source) || ""),
      primary_source_label: String(ep.primary_source_label || ""),
      t_start: ep.t_start || 0,
      t_end: ep.t_end || 0,
      events,
    };
  });
}

function _maVoiceVerificationChip(item) {
  if (!item || String(item.source || "") !== "voice") return "";
  const statusRaw = String(item.transcript_status || "").trim().toLowerCase();
  const eng = String(item.asr_engine || "").trim();
  const isVerified = statusRaw === "human_verified";
  if (isVerified) {
    return `<span class="chip ok" data-ma-voice-status="human_verified" style="height:18px;padding:0 6px;font-size:10.5px;">✓ 已人工校对</span>`;
  }
  const tip = eng ? `机器语音转写（${eng}），可能存在同音误识` : "未经人工校对的机器语音转写";
  return `<span class="chip amber" data-ma-voice-status="machine_asr" style="height:18px;padding:0 6px;font-size:10.5px;" title="${esc(tip)}">机器转写 · ASR</span>`;
}

function _maNormalizeSharedArtifacts(provData) {
  if (!provData || typeof provData !== "object") return [];
  const raw = Array.isArray(provData.shared_artifacts)
    ? provData.shared_artifacts
    : (Array.isArray(provData.related_artifacts) ? provData.related_artifacts : []);
  return raw.map((it) => {
    const type = (it.artifact_type === "decision" || it.target_kind === "decision" || it.kind === "decision")
      ? "decision"
      : "memory";
    const kind = type === "decision" ? "decision" : String(it.kind || it.memory_kind || "fact");
    const sharedRawCnt = Array.isArray(it.shared_raw_ids)
      ? it.shared_raw_ids.length
      : Number(it.shared_raw_count || it.shared_count || 0);
    const sharedEpCnt = Array.isArray(it.shared_episode_ids)
      ? it.shared_episode_ids.length
      : Number(it.shared_episode_count || 0);
    return {
      id: String(it.id || it.target_id || ""),
      artifact_type: type,
      kind,
      kind_label: String((ATLAS_KIND_MAP[kind] && ATLAS_KIND_MAP[kind].label) || it.kind_label || kind),
      title: _maReadableTitle(it.title || it.topic || "关联记忆", it.body || it.statement || it.snippet || ""),
      project: String(it.project || ""),
      privacy_tier: String(it.privacy_tier || "shareable"),
      match_type: String(it.match_type || ""),
      shared_raw_count: sharedRawCnt,
      shared_episode_count: sharedEpCnt,
      reason: String(it.reason || ""),
    };
  }).filter((x) => x.id);
}

function _maNormalizeSupersessionChain(provData, currentId) {
  if (!provData || typeof provData !== "object" || !Array.isArray(provData.supersession_chain)) return [];
  return provData.supersession_chain.map((d) => ({
    id: String(d.id || ""),
    title: _maReadableTitle(d.topic || d.title || "决策版本", d.statement || d.body || ""),
    body: String(d.statement || d.body || ""),
    status: String(d.status || "active"),
    status_label: String(d.status_label || ""),
    valid_at: d.valid_at || d.created_at || 0,
    superseded_by: d.superseded_by || null,
    relation: String(d.relation || ""),
    is_current: Boolean(d.is_current || d.relation === "current" || (currentId && d.id === currentId)),
  })).filter((x) => x.id);
}

// ==================== Left Scannable Editorial Rail Renderers (REC-256) ====================

function _maRailPreview(it) {
  const raw = typeof stripMarkdownForPreview === "function"
    ? stripMarkdownForPreview(it && it.body ? it.body : "", 0)
    : _maCleanMarkdownPlain(it && it.body ? it.body : "").replace(/\s+/g, " ").trim();
  if (!raw || _maIsDuplicateTitleBody(it && it.title, raw)) return "";
  return typeof stripMarkdownForPreview === "function"
    ? stripMarkdownForPreview(raw, 68)
    : (raw.length > 68 ? `${raw.slice(0, 66)}…` : raw);
}

function _maRenderRailRow(it, isSelected, opts) {
  const showHeatMeta = Boolean(opts && opts.showHeatMeta);
  const rightMeta = (opts && opts.rightMeta != null)
    ? opts.rightMeta
    : _maFmtShortDate(it.updated_at);
  const isPrivate = it.privacy_tier === "local_only";
  const kindLbl = String(it.kind_label || (it.artifact_type === "decision" ? "决策" : "记忆"));
  const isProc = Boolean(it.procedural || it.kind === "procedure");
  const showProcMarker = Boolean(it.procedural && it.kind !== "procedure");
  const preview = _maRailPreview(it);
  const needsRev = Boolean(it.needs_review);
  const usageCnt = Math.max(0, Number(it.usage_count || 0) || 0);
  const isHeatZero = Boolean(showHeatMeta && usageCnt === 0 && !(_maParseTsMs(it.last_used_at) > 0));

  return `
    <button
      type="button"
      class="mv2-rail-item ma-leaf ${isSelected ? "on is-selected" : ""}${isProc ? " is-procedural" : ""}"
      role="treeitem"
      aria-selected="${isSelected ? "true" : "false"}"
      data-ma-action="select-item"
      data-from-tree="1"
      data-kind="${esc(it.artifact_type)}"
      data-id="${esc(it.id)}"
      data-usage-count="${usageCnt}"
      data-procedural="${isProc ? "1" : "0"}"
      title="${esc(it.title)}"
    >
      <span class="mv2-rail-title ma-leaf-title">${esc(it.title)}</span>
      ${preview ? `<span class="mv2-rail-excerpt">${esc(preview)}</span>` : ""}
      <span class="mv2-rail-foot">
        <span class="mv2-rail-foot-l">
          <span class="mv2-rail-kind${it.kind === "procedure" ? " is-proc" : ""}">${esc(kindLbl)}</span>
          ${showProcMarker ? `<span class="mv2-rail-proc">常驻原则</span>` : ""}
          ${isPrivate ? `<span class="ma-ev-priv-amber">旧版受限记录</span>` : ""}
          ${needsRev ? `<span class="mv2-rail-review">待核对</span>` : ""}
        </span>
        ${rightMeta ? `<span class="mv2-rail-meta${showHeatMeta ? " is-heat" : ""}${isHeatZero ? " is-zero" : ""} tnum">${esc(rightMeta)}</span>` : ""}
      </span>
    </button>
  `;
}

function _maRenderBatchedRailList(bucketId, items, selectedKey, opts) {
  const list = Array.isArray(items) ? items : [];
  const totalCount = Number((opts && opts.totalCount) || list.length);
  const shouldWindow = totalCount > MA_WINDOWING_TOTAL_THRESHOLD || list.length > MA_GROUP_BATCH_SIZE;
  let visibleLimit = shouldWindow
    ? Math.max(MA_GROUP_BATCH_SIZE, Number((STATE.maGroupVisibleLimits || {})[bucketId] || MA_GROUP_BATCH_SIZE))
    : list.length;
  if (shouldWindow && STATE.maExplicitSelection && selectedKey) {
    const selIdx = list.findIndex((it) => it && it.key === selectedKey);
    if (selIdx >= visibleLimit) visibleLimit = selIdx + 1;
  }
  const slice = list.length > visibleLimit ? list.slice(0, visibleLimit) : list;
  const remaining = Math.max(0, list.length - slice.length);
  const isActive = (it) => !STATE.maShowCompose && !STATE.maReverseRawId && !STATE.maSelectedProfileKey && it.key === selectedKey;

  return `
    <div class="mv2-rail-list ma-leaf-list">
      ${slice.map((it) => _maRenderRailRow(it, isActive(it), {
        showKind: Boolean(opts && opts.showKind),
        showHeatMeta: Boolean(opts && opts.showHeatMeta),
        rightMeta: opts && opts.getMeta ? opts.getMeta(it) : undefined,
      })).join("")}
      ${remaining > 0 ? `
        <button
          type="button"
          class="md-btn md-btn--outlined md-btn--compact ma-show-more-btn"
          data-ma-action="show-more-group"
          data-bucket-id="${esc(bucketId)}"
          data-rendered-count="${slice.length}"
          data-total="${list.length}"
        >显示更多 (剩余 ${fmtNum(remaining)} 条)</button>
      ` : ""}
    </div>
  `;
}

function _maRenderRailToolbar() {
  const groupBy = ["time", "kind", "heat"].includes(STATE.maGroupBy) ? STATE.maGroupBy : "time";
  const sortBy = STATE.maSortBy === "heat" ? "heat" : "recent";
  const showSortToggle = groupBy !== "heat";
  const nextSort = sortBy === "heat" ? "recent" : "heat";
  const sortLabel = sortBy === "heat" ? "组内：高频" : "组内：最新";

  return `
    <div class="mv2-rail-toolbar" role="toolbar" aria-label="记忆分组与排序">
      <div class="mv2-rail-seg" role="tablist" aria-label="分组维度">
        ${MA_GROUP_BY_OPTIONS.map((opt) => `
          <button
            type="button"
            class="mv2-rail-seg-btn ${groupBy === opt.key ? "on" : ""}"
            role="tab"
            aria-selected="${groupBy === opt.key ? "true" : "false"}"
            data-ma-action="set-group-by"
            data-value="${esc(opt.key)}"
          >${esc(opt.label)}</button>
        `).join("")}
      </div>
      ${showSortToggle ? `
        <button
          type="button"
          class="mv2-rail-sort-btn ${sortBy === "heat" ? "is-heat" : ""}"
          data-ma-action="toggle-sort-by"
          data-value="${esc(nextSort)}"
          aria-pressed="${sortBy === "heat" ? "true" : "false"}"
          title="${sortBy === "heat" ? "当前按常驻原则与 AI 调用频次排序，点击切回最新更新" : "当前按最新更新时间排序，点击切换为按高频使用排序"}"
        >${esc(sortLabel)}</button>
      ` : ""}
    </div>
  `;
}

function _maRenderAboutProfileStrip(part, memoryCount) {
  const traits = part.profileTraits || [];
  const focus = part.profileFocus || [];
  const total = traits.length + focus.length;
  if (!total) return "";

  const isOpen = typeof STATE.maAboutProfileOpen === "boolean"
    ? STATE.maAboutProfileOpen
    : (memoryCount === 0);

  let titleText = "长期画像 / 近期焦点";
  let metaText = `画像 ${fmtNum(traits.length)} · 焦点 ${fmtNum(focus.length)}`;
  if (traits.length > 0 && focus.length === 0) {
    titleText = "长期画像";
    metaText = `${fmtNum(traits.length)} 条`;
  } else if (traits.length === 0 && focus.length > 0) {
    titleText = "近期焦点";
    metaText = `${fmtNum(focus.length)} 条`;
  }

  return `
    <div class="mv2-prof-strip ${isOpen ? "is-open" : ""}" data-ma-profile-strip="1">
      <button
        type="button"
        class="mv2-prof-strip-head"
        data-ma-action="toggle-about-profile"
        aria-expanded="${isOpen ? "true" : "false"}"
      >
        <span class="mv2-prof-strip-lead">
          <span class="mv2-grp-chev ${isOpen ? "is-open" : ""}">${_MA_SVG.chevronRight}</span>
          <span class="mv2-prof-strip-title">${esc(titleText)}</span>
        </span>
        <span class="mv2-prof-strip-meta tnum">${esc(metaText)}</span>
      </button>
      ${isOpen ? `
        <div class="mv2-prof-strip-body">
          <div class="mv2-rail-list">
            ${traits.map((tr) => `
              <button
                type="button"
                class="mv2-rail-item mv2-prof-item ${!STATE.maShowCompose && STATE.maSelectedProfileKey === tr.key ? "on is-selected" : ""}"
                role="treeitem"
                aria-selected="${!STATE.maShowCompose && STATE.maSelectedProfileKey === tr.key ? "true" : "false"}"
                data-ma-action="select-profile-item"
                data-profile-key="${esc(tr.key)}"
                title="${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(tr.title, 100) : tr.title)}"
              >
                <span class="mv2-rail-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(tr.title, 90) : tr.title)}</span>
                <span class="mv2-rail-foot">
                  <span class="mv2-rail-foot-l"><span class="mv2-rail-kind">${esc(tr.kind_label || "长期画像")}</span></span>
                </span>
              </button>
            `).join("")}
            ${focus.map((fc) => `
              <button
                type="button"
                class="mv2-rail-item mv2-prof-item ${!STATE.maShowCompose && STATE.maSelectedProfileKey === fc.key ? "on is-selected" : ""}"
                role="treeitem"
                aria-selected="${!STATE.maShowCompose && STATE.maSelectedProfileKey === fc.key ? "true" : "false"}"
                data-ma-action="select-profile-item"
                data-profile-key="${esc(fc.key)}"
                title="${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(fc.title, 100) : fc.title)}"
              >
                <span class="mv2-rail-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(fc.title, 90) : fc.title)}</span>
                <span class="mv2-rail-foot">
                  <span class="mv2-rail-foot-l"><span class="mv2-rail-kind">${esc(fc.project_display || "近期焦点")}</span></span>
                  ${fc.remain ? `<span class="mv2-rail-meta tnum">${esc(fc.remain)}</span>` : ""}
                </span>
              </button>
            `).join("")}
          </div>
        </div>
      ` : ""}
    </div>
  `;
}

function _maRenderGroupedRail(groups, selectedKey, opts) {
  const totalCount = Number((opts && opts.totalCount) || 0);
  const groupBy = (opts && opts.groupBy) || STATE.maGroupBy || "time";
  const sortBy = (opts && opts.sortBy) || STATE.maSortBy || "recent";
  const isHeatDisplay = groupBy === "heat" || sortBy === "heat";

  return groups.map((grp, idx) => {
    const collapsed = Boolean(STATE.maCollapsedGroups && STATE.maCollapsedGroups[grp.bucketId]);
    return `
      <section class="mv2-rail-group ${collapsed ? "is-collapsed" : ""}" data-group-bucket="${esc(grp.bucketId)}" data-group-key="${esc(grp.key)}">
        ${idx > 0 ? `<div class="mv2-rail-sep"></div>` : ""}
        <button
          type="button"
          class="mv2-rail-head mv2-rail-group-toggle"
          data-ma-action="toggle-group"
          data-bucket-id="${esc(grp.bucketId)}"
          aria-expanded="${collapsed ? "false" : "true"}"
        >
          <span class="mv2-rail-head-l">
            <span class="mv2-grp-chev ${collapsed ? "" : "is-open"}">${_MA_SVG.chevronRight}</span>
            <span>${esc(grp.label)}</span>
          </span>
          <span class="mv2-rail-cnt tnum">${fmtNum(grp.items.length)}</span>
        </button>
        ${collapsed ? "" : _maRenderBatchedRailList(grp.bucketId, grp.items, selectedKey, {
          totalCount: totalCount || grp.items.length,
          showHeatMeta: isHeatDisplay,
          getMeta: (it) => {
            if (isHeatDisplay) {
              const cnt = Math.max(0, Number(it.usage_count || 0) || 0);
              if (cnt > 0) return `用过 ${fmtNum(cnt)} 次`;
              if (_maParseTsMs(it.last_used_at) > 0) return "近期召回";
              return "0 次";
            }
            if (it.scope === "ephemeral" || it.expires_at) {
              const exp = _maExpiryLabel(it.expires_at);
              if (exp) return exp;
            }
            return _maFmtShortDate(it.updated_at);
          },
        })}
      </section>
    `;
  }).join("");
}

function _maRenderSharedGroupedRailPane(opts) {
  const items = Array.isArray(opts.items) ? opts.items : [];
  const scopeKey = String(opts.scopeKey || "about");
  const ariaLabel = String(opts.ariaLabel || "记忆列表");
  const topStripHtml = String(opts.topStripHtml || "");
  const emptyHtml = String(opts.emptyHtml || "");
  const selectedKey = opts.selectedKey || null;
  const totalCount = Number(opts.totalCount || items.length);
  const atlas = opts.atlas || null;
  const groupBy = ["time", "kind", "heat"].includes(STATE.maGroupBy) ? STATE.maGroupBy : "time";
  const sortBy = STATE.maSortBy === "heat" ? "heat" : "recent";
  const groups = items.length ? _maBuildRailGroups(items, scopeKey, { groupBy, sortBy }) : [];

  return `
    <nav class="mv2-rail" role="tree" aria-label="${esc(ariaLabel)}">
      ${topStripHtml}
      ${items.length > 0 ? `
        ${_maRenderRailToolbar()}
        ${_maRenderGroupedRail(groups, selectedKey, { totalCount, groupBy, sortBy })}
      ` : (topStripHtml ? "" : emptyHtml)}
      ${_maRenderPaginationFooter(atlas, totalCount)}
    </nav>
  `;
}

function _maRenderPaginationFooter(atlas, loadedTotal) {
  if (!atlas || !atlas.pagination || !atlas.pagination.has_more) return "";
  return `
    <div class="ma-load-more-bar mv2-load-more">
      <span class="ma-load-more-meta tnum">已加载 ${fmtNum(loadedTotal)} / ${fmtNum(atlas.pagination.total || loadedTotal)} 条</span>
      <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="load-more-atlas" ${STATE.maLoadingMore ? "disabled" : ""}>
        ${STATE.maLoadingMore ? "加载中…" : "加载更多记忆"}
      </button>
    </div>
  `;
}

// ==================== Right Editorial Index Card & Studio Drawers ====================

function _maRenderComposeDrawer(defaultLens, activeProject) {
  const activeMeta = ATLAS_KIND_MAP[STATE.maComposeType] || ATLAS_KIND_CATALOG[1];
  const defaultScope = defaultLens === "projects" && activeProject ? "project" : "global";
  const defaultProj = defaultLens === "projects" ? (activeProject || STATE.project || "") : (STATE.project || "");
  const dr = STATE.maComposeDraft || {
    title: "",
    body: "",
    scope: defaultScope,
    project: defaultProj,
    tags: "",
  };
  const projDisabled = dr.scope !== "project";
  const composeMode = STATE.maComposePreviewMode === "preview" ? "preview" : "edit";
  return `
    <div class="mv2-sheet ma-sheet ma-form-sheet">
      <div class="mv2-sheet-util">
        <span class="mv2-sheet-heading">记一条新记忆</span>
        <button type="button" class="md-icon-btn" data-ma-action="close-compose" aria-label="关闭" title="关闭">${_MA_SVG.closeX}</button>
      </div>
      <div class="ma-form-block">
        <div class="ma-field-lbl">类型</div>
        <div class="fb-chip-row">
          ${ATLAS_KIND_CATALOG.map((t) => `
            <button type="button" class="md-chip fb-chip ${STATE.maComposeType === t.key ? "on" : ""}" data-ma-action="set-compose-type" data-value="${esc(t.key)}">
              ${esc(t.label)}
            </button>
          `).join("")}
        </div>
        <div class="ma-hint-sm">${esc(activeMeta.desc)}</div>
      </div>
      <div class="edit-grid ma-form-grid">
        <div class="edit-field full"><label for="ma_new_title">标题</label><input id="ma_new_title" type="text" data-ma-draft="title" value="${esc(dr.title)}" placeholder="用一句话概括这条记忆或决策…" /></div>
        <div class="edit-field full">
          <div class="md-editor-bar">
            <label for="ma_new_body">详细说明（支持 Markdown）</label>
            <div class="md-seg md-editor-seg" role="tablist" aria-label="新记忆编辑与预览">
              <button type="button" class="md-seg-btn ${composeMode !== "preview" ? "on" : ""}" role="tab" aria-selected="${composeMode !== "preview" ? "true" : "false"}" data-ma-action="set-compose-mode" data-mode="edit">编辑</button>
              <button type="button" class="md-seg-btn ${composeMode === "preview" ? "on" : ""}" role="tab" aria-selected="${composeMode === "preview" ? "true" : "false"}" data-ma-action="set-compose-mode" data-mode="preview">预览</button>
            </div>
          </div>
          <textarea id="ma_new_body" class="${composeMode === "preview" ? "hidden" : ""}" style="min-height:112px;" data-ma-draft="body" placeholder="写明约束条件、理由、偏好细节或操作步骤…">${esc(dr.body)}</textarea>
          ${composeMode === "preview" ? `
            <div class="md-editor-preview md-prose">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(dr.body, { enableWikiLinks: true, emptyText: "（输入 Markdown 后可在此实时预览）" }) : esc(dr.body)}</div>
          ` : ""}
        </div>
        <div class="edit-field"><label for="ma_new_scope">生效范围</label><select id="ma_new_scope" data-ma-draft="scope"><option value="global" ${dr.scope === "global" ? "selected" : ""}>全局生效</option><option value="project" ${dr.scope === "project" ? "selected" : ""}>仅指定项目</option><option value="ephemeral" ${dr.scope === "ephemeral" ? "selected" : ""}>短期生效（7 天）</option></select></div>
        <div class="edit-field" id="ma_new_proj_field" style="${projDisabled ? "opacity:0.55;" : ""}"><label for="ma_new_proj">归属项目</label><input id="ma_new_proj" type="text" data-ma-draft="project" value="${esc(projDisabled ? "" : dr.project)}" placeholder="${projDisabled ? "仅指定项目时可填写" : "输入项目名，如 raw-memory"}" ${projDisabled ? "disabled" : ""} /></div>
        <div class="edit-field full"><label for="ma_new_tags">标签</label><input id="ma_new_tags" type="text" data-ma-draft="tags" value="${esc(dr.tags)}" placeholder="空格或逗号分隔" /></div>
      </div>
      <div class="ma-row-end ma-form-actions">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="close-compose">取消</button>
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ma-action="create-submit" ${STATE.maBusyAction ? "disabled" : ""}>${STATE.maBusyAction === "create" ? "保存中…" : "保存并生效"}</button>
      </div>
    </div>
  `;
}

function _maRenderProfileCard(profItem) {
  if (!profItem) return "";
  const isFocus = profItem.profile_kind === "focus";
  const rawTitleTxt = isFocus && profItem.body ? profItem.body : profItem.title;
  const displayTitle = typeof stripMarkdownForPreview === "function"
    ? stripMarkdownForPreview(rawTitleTxt, 120, { keepHtmlTags: true })
    : rawTitleTxt;
  const metaLine = isFocus && profItem.project_display
    ? `${profItem.project_display} · ${profItem.scope}`
    : profItem.scope;
  const showBody = Boolean(
    profItem.body
    && !_maIsDuplicateTitleBody(displayTitle, profItem.body)
    && !_maIsDuplicateTitleBody(profItem.body, displayTitle),
  );
  return `
    <section class="mv2-sheet ma-sheet" aria-label="个人画像详情">
      <div class="mv2-sheet-util">
        <div class="mv2-sheet-util-l">
          <span class="mv2-kind-pill">${esc(profItem.kind_label)}</span>
          ${isFocus && profItem.remain ? `<span class="mv2-util-muted tnum">${esc(profItem.remain)}</span>` : ""}
        </div>
        <div class="ma-detail-actions">
          ${isFocus && profItem.project ? `
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="open-project-lens" data-project="${esc(profItem.project)}">查看「${esc(profItem.project_display || profItem.project)}」→</button>
          ` : ""}
        </div>
      </div>
      <h2 class="ma-sheet-title mv2-sheet-title">${esc(displayTitle)}</h2>
      <div class="mv2-sheet-meta">${esc(metaLine)}</div>
      ${showBody ? `<div class="ma-sheet-body mv2-sheet-body md-prose">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(profItem.body, { enableWikiLinks: true }) : `<p>${esc(profItem.body)}</p>`}</div>` : ""}
      <div class="mv2-evidence-sec">
        <div class="mv2-ev-static">${isFocus ? "近期焦点由日常对话自动汇总，到期后自动衰减，无需手动维护。" : "来自你的长期个人画像，手动连接的助手可以在协作时参考。"}</div>
      </div>
    </section>
  `;
}

function _maRenderEvidenceDisclosure(cur, prov) {
  const episodes = _maNormalizeEpisodes(prov);
  const allEventCount = episodes.reduce((acc, ep) => acc + ep.events.length, 0);
  const totalEv = allEventCount || cur.evidence_count;
  const shared = _maNormalizeSharedArtifacts(prov);
  const isOpen = Boolean(STATE.maEvidenceOpen && STATE.maEvidenceOpen[cur.id]);

  if (totalEv === 0 && !shared.length && !STATE.maProvenanceLoading) {
    return `
      <div class="mv2-evidence-sec">
        <div class="mv2-ev-static">手动记下 · 无关联对话原话</div>
      </div>
    `;
  }

  let bodyHtml = "";
  if (isOpen) {
    if (STATE.maProvenanceLoading && !prov) {
      bodyHtml = `<div class="mv2-ev-body"><div class="ma-hint-sm">正在加载来源原话…</div></div>`;
    } else if (STATE.maProvenanceError && !prov) {
      bodyHtml = `<div class="mv2-ev-body"><div class="ma-err-box">加载原文失败：${esc(STATE.maProvenanceError)}</div></div>`;
    } else {
      const showAllEv = Boolean(STATE.maShowAllEvidence && STATE.maShowAllEvidence[cur.id]);
      const hiddenEvCount = !showAllEv && allEventCount > MA_VISIBLE_EVIDENCE_CAP
        ? (allEventCount - MA_VISIBLE_EVIDENCE_CAP)
        : 0;

      let remainingQuota = showAllEv ? Infinity : MA_VISIBLE_EVIDENCE_CAP;
      const visibleEpisodes = [];
      for (const ep of episodes) {
        if (remainingQuota <= 0) break;
        if (!ep.events.length) continue;
        const take = ep.events.slice(0, remainingQuota);
        remainingQuota -= take.length;
        visibleEpisodes.push({ ...ep, events: take });
      }

      const evRowsHtml = visibleEpisodes.length
        ? `<div class="ma-ep-stack">
            ${visibleEpisodes.map((ep) => {
              const epRange = _maFmtDateRange(ep.t_start, ep.t_end);
              const epMeta = [
                ep.primary_source_label || _maSourceLabel(ep.primary_source),
                epRange,
              ].filter(Boolean).join(" · ");
              const epSummaryClean = _maCleanMarkdownPlain(ep.summary);
              const showEpSummary = epSummaryClean && !_maIsDuplicateTitleBody(ep.title, epSummaryClean);
              return `
                <div class="ma-ep-block">
                  <div class="ma-ep-head">
                    <strong class="ma-ep-title">${esc(ep.title)}</strong>
                    ${epMeta ? `<span class="ma-ep-time">${esc(epMeta)}</span>` : ""}
                  </div>
                  ${showEpSummary ? `<div class="ma-ep-summary">${esc(epSummaryClean)}</div>` : ""}
                  <div class="ma-ev-list">
                    ${ep.events.map((ev) => {
                      const hasWin = ev.exchange_window.length > 1;
                      const winOpen = Boolean(STATE.maExpandedWindows[ev.id]);
                      const fullTxt = STATE.maRedactPreview ? null : STATE.maFullTextCache[ev.id];
                      const fullBusy = Boolean(STATE.maFullTextLoading[ev.id]);
                      const rawBody = fullTxt || ev.snippet || "（无正文摘录）";
                      const cleanPlain = _maCleanMarkdownPlain(rawBody);
                      const showTitle = Boolean(
                        ev.title
                        && !_maIsDuplicateTitleBody(ev.title, rawBody)
                        && !_maIsDuplicateTitleBody(ev.title, ep.title)
                        && !_maIsDuplicateTitleBody(ep.title, ev.title),
                      );
                      const isExpanded = Boolean(STATE.maExpandedExcerpts && STATE.maExpandedExcerpts[ev.id]);
                      const isLong = cleanPlain.length > 110 || cleanPlain.split("\n").length > 3;
                      const canFetchFull = !STATE.maRedactPreview && ev.body_truncated && !fullTxt;
                      const evMeta = [
                        ev.source_label || _maSourceLabel(ev.source),
                        _maActorLabel(ev.actor),
                        ev.t_start ? fmtTimeShort(ev.t_start) : "",
                      ].filter(Boolean).join(" · ");
                      return `
                        <div class="ma-ev-quote">
                          ${showTitle ? `<div class="ma-ev-title">${esc(_maCleanMarkdownPlain(ev.title))}</div>` : ""}
                          ${winOpen && hasWin ? `
                            <div class="ma-exchange">
                              ${ev.exchange_window.map((t) => {
                                const isCited = t.role === "cited" || t.id === ev.id;
                                const roleLbl = isCited ? "命中" : (t.role === "prev_context" || t.role === "prev" ? "上文" : "下文");
                                const turnRaw = isCited && fullTxt ? fullTxt : t.text;
                                const turnActor = _maActorLabel(t.actor);
                                return `
                                  <div class="ma-turn ${isCited ? "is-cited" : ""}">
                                    <div class="ma-turn-meta">
                                      <span class="ma-turn-role">${esc(roleLbl)}</span>
                                      ${turnActor ? `<span>· ${esc(turnActor)}</span>` : ""}
                                      ${t.t_start ? `<span class="mono">· ${esc(fmtTimeShort(t.t_start))}</span>` : ""}
                                    </div>
                                    <div class="ma-turn-body md-prose md-prose--compact ${isCited ? "" : "is-ctx-clamped"}">${_maCleanMarkdownHtml(turnRaw)}</div>
                                  </div>
                                `;
                              }).join("")}
                            </div>
                          ` : `
                            <div class="ma-ev-body md-prose md-prose--compact ${isExpanded ? "" : "is-clamped"}">${_maCleanMarkdownHtml(rawBody)}</div>
                          `}
                          <div class="ma-ev-foot">
                            <div class="ma-ev-meta">
                              ${evMeta ? `<span class="ma-ev-time">${esc(evMeta)}</span>` : ""}
                              ${_maVoiceVerificationChip(ev)}
                              ${ev.privacy_tier === "local_only" ? `<span class="ma-ev-priv-amber">旧版受限记录</span>` : (ev.privacy_tier === "redacted" ? `<span class="ma-ev-time">脱敏可见</span>` : "")}
                            </div>
                            <div class="ma-ev-acts">
                              ${canFetchFull ? `
                                <button type="button" class="ma-ev-btn" data-ma-action="load-raw-full" data-raw-id="${esc(ev.id)}" ${fullBusy ? "disabled" : ""}>
                                  <span>${fullBusy ? "读取中…" : "展开全文"}</span>${fullBusy ? "" : _MA_SVG.evChevron}
                                </button>
                              ` : ((!winOpen && (isLong || isExpanded)) ? `
                                <button type="button" class="ma-ev-btn ${isExpanded ? "is-open" : ""}" data-ma-action="toggle-excerpt" data-raw-id="${esc(ev.id)}" aria-expanded="${isExpanded ? "true" : "false"}">
                                  <span>${isExpanded ? "收起全文" : "展开全文"}</span>${_MA_SVG.evChevron}
                                </button>
                              ` : "")}
                              ${hasWin ? `
                                <button type="button" class="ma-ev-btn ${winOpen ? "is-open" : ""}" data-ma-action="toggle-window" data-raw-id="${esc(ev.id)}" aria-expanded="${winOpen ? "true" : "false"}">
                                  <span>${winOpen ? "收起上下文" : "展开上下文"}</span>${_MA_SVG.evChevron}
                                </button>
                              ` : ""}
                              ${ev.shared_by_count > 0 ? `
                                <button type="button" class="ma-ev-btn" data-ma-action="inspect-raw" data-raw-id="${esc(ev.id)}" title="${esc(`查看同时引用这条原文的 ${fmtNum(ev.shared_by_count)} 条其他记忆与决策`)}">
                                  ${_MA_SVG.evLink}<span>查看关联 (${fmtNum(ev.shared_by_count)})</span>
                                </button>
                              ` : ""}
                              ${ev.source ? `
                                <button type="button" class="ma-ev-btn" data-action="jump-source" data-source="${esc(ev.source)}" data-event-id="${esc(ev.id)}" data-session-id="${esc(ev.session_id || "")}" title="跳转到对应原始记录所在会话与位置">
                                  <span>打开来源</span>${_MA_SVG.evArrowRight}
                                </button>
                              ` : ""}
                            </div>
                          </div>
                        </div>
                      `;
                    }).join("")}
                  </div>
                </div>
              `;
            }).join("")}
            ${(hiddenEvCount > 0 || (showAllEv && allEventCount > MA_VISIBLE_EVIDENCE_CAP)) ? `
              <div class="ma-ev-more-wrap">
                <button type="button" class="ma-ev-btn ${showAllEv ? "is-open" : ""}" data-ma-action="toggle-all-evidence" data-item-id="${esc(cur.id)}" aria-expanded="${showAllEv ? "true" : "false"}">
                  <span>${showAllEv ? "收起多余出处" : `查看其余 ${fmtNum(hiddenEvCount)} 条出处`}</span>${_MA_SVG.evChevron}
                </button>
              </div>
            ` : ""}
          </div>`
        : `<div class="ma-hint-sm">已关联 ${fmtNum(totalEv)} 条原文（当前可见范围下暂不可见，可在「历史」中切回「全部」查看）。</div>`;

      const sharedHtml = shared.length
        ? `<div class="ma-sheet-section mv2-shared-sub" aria-label="共享同一原文的记忆">
             <div class="ma-sec-title">共享同一原文的记忆（${shared.length}）</div>
             <div class="ma-related-list ma-flat-rows">
               ${shared.map((it) => {
                 const reasonTxt = it.shared_raw_count > 0
                   ? `共享 ${it.shared_raw_count} 条原文`
                   : (it.shared_episode_count > 0 ? `同属 ${it.shared_episode_count} 个情景` : (it.reason || "同源关联"));
                 return `
                   <button type="button" class="ma-related-row" data-ma-action="select-item" data-kind="${esc(it.artifact_type)}" data-id="${esc(it.id)}">
                     <span class="ma-leaf-kind">${esc(it.kind_label)}</span>
                     <span class="ma-related-title">${esc(it.title)}</span>
                     <span class="ma-ev-time">${esc(reasonTxt)}</span>
                     <span class="ma-chev">→</span>
                   </button>
                 `;
               }).join("")}
             </div>
           </div>`
        : "";

      bodyHtml = `<div class="mv2-ev-body">${evRowsHtml}${sharedHtml}</div>`;
    }
  }

  const allLoadedEvents = episodes.flatMap((ep) => ep.events || []);
  const evSources = allLoadedEvents.length
    ? Array.from(new Set(allLoadedEvents.map((ev) => String(ev.source || "").trim()).filter(Boolean)))
    : (Array.isArray(cur.evidence_sources) ? cur.evidence_sources.filter(Boolean) : []);
  const allManualEv = evSources.length > 0 && evSources.every((s) => s === "notes.manual" || s === "manual");
  const allChatEv = evSources.length > 0 && evSources.every((s) => s === "ai_chat" || s === "chat" || s.startsWith("im."));
  const verb = isOpen ? "收起" : "查看";
  const toggleEvLabel = allManualEv
    ? (totalEv > 1 ? `${verb} ${fmtNum(totalEv)} 条手动记录` : `${verb}手动记录`)
    : (allChatEv
        ? `${verb} ${fmtNum(totalEv)} 条对话原话`
        : `${verb} ${fmtNum(totalEv)} 条来源原话`);

  return `
    <div class="mv2-evidence-sec" aria-label="原文溯源">
      <div class="mv2-ev-bar">
        <button
          type="button"
          class="mv2-ev-toggle"
          data-ma-action="toggle-evidence"
          data-item-id="${esc(cur.id)}"
          data-kind="${esc(cur.artifact_type)}"
          aria-expanded="${isOpen ? "true" : "false"}"
        >
          <span class="mv2-ev-chev ${isOpen ? "open" : ""}">${_MA_SVG.chevronRight}</span>
          <span>${toggleEvLabel}</span>
        </button>
        ${STATE.maRedactPreview ? `<span class="chip accent">已启用脱敏预览</span>` : ""}
      </div>
      ${bodyHtml}
    </div>
  `;
}

function _maRenderSupersessionSection(cur, prov) {
  if (cur.artifact_type !== "decision") return "";
  const chain = _maNormalizeSupersessionChain(prov, cur.id);
  if (chain.length <= 1 && !cur.superseded_by) return "";
  return `
    <section class="ma-sheet-section mv2-chain-sec" aria-label="决策演进链">
      <div class="ma-sec-title">决策演进链（${chain.length || 2} 个版本）</div>
      <div class="ma-chain ma-flat-rows">
        ${chain.map((step, idx) => `
          <button
            type="button"
            class="ma-chain-step ${step.is_current ? "on" : ""}"
            data-ma-action="select-item"
            data-kind="decision"
            data-id="${esc(step.id)}"
          >
            <span class="ma-chain-idx">${idx + 1}</span>
            <span class="ma-chain-body">
              <span class="ma-chain-top">
                <strong>${esc(step.title)}</strong>
                <span class="ma-leaf-kind">${step.is_current ? "当前查看" : (step.status === "active" ? "生效中" : (step.status === "superseded" ? "已被取代" : esc(step.status)))}</span>
                ${step.valid_at ? `<span class="mono ma-ev-time">${esc(fmtTimeShort(step.valid_at))}</span>` : ""}
              </span>
              ${step.body ? `<span class="ma-chain-excerpt">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(step.body, 140) : step.body.slice(0, 140))}</span>` : ""}
            </span>
          </button>
        `).join("")}
      </div>
    </section>
  `;
}

const _MA_EXT_AGENT_LABELS = {
  claude_code: "Claude Code",
  codex: "Codex",
  antigravity: "Antigravity",
  "antigravity-cli": "Antigravity CLI",
  cursor: "Cursor",
  windsurf: "Windsurf",
  gemini_cli: "Gemini CLI",
  opencode: "OpenCode",
  workbuddy: "WorkBuddy",
  deepseek_harness: "DeepSeek Harness",
};

function _maExternalAgentChipHtml(cur, isVerified) {
  if (!cur) return "";
  let aid = "";
  const cb = String(cur.curated_by || "");
  if (cb.startsWith("agent-import:")) {
    aid = cb.slice("agent-import:".length).trim();
  }
  if (!aid && Array.isArray(cur.tags)) {
    const tag = cur.tags.find((t) => String(t || "").startsWith("agent:"));
    if (tag) aid = String(tag).slice("agent:".length).trim();
  }
  if (!aid) return "";
  const lbl = _MA_EXT_AGENT_LABELS[aid] || aid;
  if (isVerified) {
    return `<span class="chip" data-ma-external-agent="${esc(aid)}" title="导入自其他 Agent，已由本人核验">来自 ${esc(lbl)}</span>`;
  }
  return `<span class="chip amber" data-ma-external-agent="${esc(aid)}" title="来自其他 Agent 的历史推断，未自动视为本人确认">来自 ${esc(lbl)} · 未核验</span>`;
}

function _maRenderArtifactDrawer(cur, projectProfiles) {
  const isEditing = STATE.maEditingId === cur.id;
  const proposal = cur.needs_review && (cur.tags || []).some((tag) => tag.toLowerCase() === "tentative");
  const isVerified = !cur.needs_review && (cur.trust_level === "user_direct" || (cur.feedback && cur.feedback.verdict === "accurate"));
  const cacheKey = _maProvCacheKey(cur.artifact_type, cur.id);
  const prov = STATE.maProvenanceCache[cacheKey] || null;
  const canBack = STATE.maHistory.length > 0;
  const moreOpen = Boolean(STATE.maMoreMenuOpen);
  const fbOpen = Boolean(STATE.maFeedbackOpen && STATE.maFeedbackOpen[cur.id]);
  const updatedLbl = _maFmtShortDate(cur.updated_at);
  const metaParts = [_maScopeLabel(cur, projectProfiles)];
  if (cur.inactive) metaParts.push(cur.dismiss_reason || (cur.status === "superseded" ? "已被取代" : "已归档"));
  else if (cur.is_dormant && cur.days_unused > 0) metaParts.push(`${cur.days_unused} 天未用`);
  if (updatedLbl) metaParts.push(`更新于 ${updatedLbl}`);

  return `
    <section class="mv2-sheet ma-sheet" aria-label="记忆详情">
      <div class="mv2-sheet-util">
        <div class="mv2-sheet-util-l">
          ${canBack ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="nav-back" title="返回上一查看项">← 返回</button>` : ""}
          <span class="mv2-kind-pill">${esc(cur.kind_label)}</span>
          ${cur.usage_count > 0 ? `<span class="mv2-util-muted tnum">用过 ${fmtNum(cur.usage_count)} 次</span>` : ""}
          ${isVerified ? `<span class="chip ok">✓ 已核验</span>` : ""}
          ${_maExternalAgentChipHtml(cur, isVerified)}
          ${cur.procedural && cur.kind !== "procedure" ? `<span class="chip accent">常驻记忆</span>` : ""}
          ${cur.needs_review ? `<span class="chip amber">⚠ 待复核</span>` : ""}
          ${cur.status === "superseded" ? `<span class="ma-leaf-kind">已被新版取代</span>` : ""}
        </div>

        <div class="ma-detail-actions">
          ${proposal ? _maReviewProposalBtn(cur.id) : `
          ${isEditing ? "" : `
            ${_maRenderCenterActionBtn(cur.artifact_type, cur.id, cur.title)}
            <button type="button" class="md-btn md-btn--text md-btn--compact mv2-util-btn" data-ma-action="copy-markdown" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}" title="复制 Markdown 原文">复制 Markdown</button>
            <button type="button" class="md-btn md-btn--text md-btn--compact mv2-util-btn" data-ma-action="toggle-edit" data-id="${esc(cur.id)}">编辑</button>
            ${cur.privacy_tier === "local_only" ? `<span class="chip amber">旧版受限记录</span>` : ""}
          `}
          <div class="pop-wrap">
            <button
              type="button"
              class="md-icon-btn ma-more-btn ${moreOpen ? "is-open" : ""}"
              data-ma-action="toggle-more-menu"
              aria-haspopup="menu"
              aria-expanded="${moreOpen ? "true" : "false"}"
              aria-label="更多操作"
              title="更多操作"
            >${_MA_SVG.moreDots}</button>
            ${moreOpen ? `
              <div class="pop-menu ma-more-pop" role="menu">
                ${!isVerified && !cur.inactive ? `<button type="button" class="pop-item" role="menuitem" data-ma-action="verify-accurate" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}">${_MA_SVG.check}<span>确认准确</span></button>` : ""}
                <button type="button" class="pop-item" role="menuitem" data-ma-action="copy-artifact" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}">${_MA_SVG.copy}<span>复制给 AI</span></button>
                <button type="button" class="pop-item" role="menuitem" data-ma-action="toggle-feedback-box" data-id="${esc(cur.id)}">${_MA_SVG.flag}<span>批注或标记过时</span></button>
                <div class="pop-sep" role="separator"></div>
                ${cur.status === "superseded" && cur.superseded_by
                  ? `<button type="button" class="pop-item" role="menuitem" data-ma-action="jump-superseded-by" data-id="${esc(cur.superseded_by)}">${_MA_SVG.evArrowRight}<span>查看新版 →</span></button>`
                  : (cur.inactive || cur.is_dormant
                      ? `<button type="button" class="pop-item ma-pop-restore-item" role="menuitem" data-ma-action="wake-item" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}">${_MA_SVG.restore}<span>恢复生效</span></button>`
                      : `<button type="button" class="pop-item md-btn--danger ma-pop-danger-item" role="menuitem" data-ma-action="archive-item" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}">${_MA_SVG.archive}<span>归档</span></button>`)}
              </div>
            ` : ""}
          </div>
          `}
        </div>
      </div>

      ${isEditing ? (() => {
        const draft = (STATE.maEditDraft && STATE.maEditDraft.id === cur.id) ? STATE.maEditDraft : {
          id: cur.id,
          title: cur.raw_title || cur.title,
          body: cur.body || "",
          kind: cur.kind,
          scope: cur.scope,
          project: cur.project || "",
          tags: (cur.tags || []).join(", "),
        };
        const edProjDisabled = draft.scope !== "project";
        const editMode = STATE.maEditPreviewMode === "preview" ? "preview" : "edit";
        return `
        <div class="ma-edit-panel ma-form-sheet">
          <div class="ma-sec-title">编辑${cur.artifact_type === "decision" ? "决策" : "记忆"}</div>
          <div class="edit-grid ma-form-grid">
            <div class="edit-field full"><label for="ma_ed_title">标题</label><input id="ma_ed_title" type="text" data-ma-ed-draft="title" value="${esc(draft.title)}" /></div>
            <div class="edit-field full">
              <div class="md-editor-bar">
                <label for="ma_ed_body">详细说明（支持 Markdown）</label>
                <div class="md-seg md-editor-seg" role="tablist" aria-label="编辑与预览切换">
                  <button type="button" class="md-seg-btn ${editMode !== "preview" ? "on" : ""}" role="tab" aria-selected="${editMode !== "preview" ? "true" : "false"}" data-ma-action="set-edit-mode" data-mode="edit">编辑</button>
                  <button type="button" class="md-seg-btn ${editMode === "preview" ? "on" : ""}" role="tab" aria-selected="${editMode === "preview" ? "true" : "false"}" data-ma-action="set-edit-mode" data-mode="preview">预览</button>
                </div>
              </div>
              <textarea id="ma_ed_body" class="${editMode === "preview" ? "hidden" : ""}" data-ma-ed-draft="body" style="min-height:120px;">${esc(draft.body)}</textarea>
              ${editMode === "preview" ? `
                <div class="md-editor-preview md-prose">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(draft.body, { enableWikiLinks: true, emptyText: "（暂无正文预览）" }) : esc(draft.body)}</div>
              ` : ""}
            </div>
            ${cur.artifact_type === "memory" ? `
              <div class="edit-field"><label for="ma_ed_kind">记忆类型</label><select id="ma_ed_kind" data-ma-ed-draft="kind">${ATLAS_KIND_CATALOG.filter((t) => t.key !== "decision").map((t) => `<option value="${esc(t.key)}" ${draft.kind === t.key ? "selected" : ""}>${esc(t.label)}</option>`).join("")}</select></div>
              <div class="edit-field"><label for="ma_ed_scope">生效范围</label><select id="ma_ed_scope" data-ma-ed-draft="scope"><option value="global" ${draft.scope === "global" ? "selected" : ""}>全局生效</option><option value="project" ${draft.scope === "project" ? "selected" : ""}>仅指定项目</option><option value="ephemeral" ${draft.scope === "ephemeral" ? "selected" : ""}>短期生效（7 天）</option></select></div>
              <div class="edit-field" id="ma_ed_proj_field" style="${edProjDisabled ? "opacity:0.55;" : ""}"><label for="ma_ed_proj">归属项目</label><input id="ma_ed_proj" type="text" data-ma-ed-draft="project" value="${esc(edProjDisabled ? "" : draft.project)}" placeholder="${edProjDisabled ? "仅指定项目时可填写" : "输入项目名，如 raw-memory"}" ${edProjDisabled ? "disabled" : ""} /></div>
              <div class="edit-field full"><label for="ma_ed_tags">标签</label><input id="ma_ed_tags" type="text" data-ma-ed-draft="tags" value="${esc(draft.tags)}" placeholder="空格或逗号分隔" /></div>
            ` : `
              <div class="edit-field"><label for="ma_ed_scope">生效范围</label><select id="ma_ed_scope" data-ma-ed-draft="scope"><option value="global" ${draft.scope === "global" ? "selected" : ""}>全局生效</option><option value="project" ${draft.scope === "project" ? "selected" : ""}>仅指定项目</option><option value="ephemeral" ${draft.scope === "ephemeral" ? "selected" : ""}>短期生效（7 天）</option></select></div>
              <div class="edit-field" id="ma_ed_proj_field" style="${edProjDisabled ? "opacity:0.55;" : ""}"><label for="ma_ed_proj">归属项目</label><input id="ma_ed_proj" type="text" data-ma-ed-draft="project" value="${esc(edProjDisabled ? "" : draft.project)}" placeholder="${edProjDisabled ? "仅指定项目时可填写" : "输入项目名，如 raw-memory"}" ${edProjDisabled ? "disabled" : ""} /></div>
            `}
          </div>
          <div class="ma-row-end ma-form-actions">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="cancel-edit">取消</button>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ma-action="save-edit" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}" ${STATE.maBusyAction ? "disabled" : ""}>${STATE.maBusyAction === "save" ? "保存中…" : "保存修改"}</button>
          </div>
        </div>
      `;
      })() : (() => {
        const rawBodyText = String(cur.body || "").trim();
        let detailBodyText = rawBodyText;
        const cleanBodyPlain = _maCleanMarkdownPlain(rawBodyText);
        const normEq = (s) => _maCleanMarkdownPlain(String(s || "")).replace(/\s+/g, " ").trim().toLowerCase();
        if (detailBodyText && normEq(detailBodyText) === normEq(cur.title)) {
          detailBodyText = "";
        } else if (
          detailBodyText
          && typeof isSnakeCaseTitle === "function"
          && isSnakeCaseTitle(cur.raw_title)
          && cur.title
        ) {
          const titleNoEllipsis = cur.title.replace(/…$/, "").trim();
          if (titleNoEllipsis && rawBodyText.startsWith(titleNoEllipsis) && !cur.title.endsWith("…")) {
            const rest = rawBodyText.slice(titleNoEllipsis.length).replace(/^[：:，,。！？!?；;—–\-\s]+/, "").trim();
            if (rest.length >= 10) detailBodyText = rest;
            else if (!rest) detailBodyText = "";
          } else if (cleanBodyPlain && cleanBodyPlain === cur.title) {
            detailBodyText = "";
          }
        }
        const showDetailBody = Boolean(detailBodyText) || !rawBodyText;
        const finalBodySrc = rawBodyText ? detailBodyText : "（暂无详细正文）";
        return `
        <article class="mv2-sheet-hero">
          <h2 class="ma-sheet-title mv2-sheet-title">${esc(cur.title)}</h2>
          <div class="mv2-sheet-meta">${esc(metaParts.join(" · "))}</div>
          ${showDetailBody ? `<div class="ma-sheet-body mv2-sheet-body md-prose">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(finalBodySrc, { enableWikiLinks: true }) : esc(finalBodySrc)}</div>` : ""}
        </article>
      `;
      })()}

      ${fbOpen ? `
        <div class="mv2-fb-inline">
          <div class="md-editor-bar">
            <span class="md-editor-hint">支持 Markdown 批注</span>
            <button type="button" class="ma-ev-btn ${STATE.maFbPreviewOpen ? "is-open" : ""}" data-ma-action="toggle-fb-preview">${STATE.maFbPreviewOpen ? "返回编辑" : "预览"}</button>
          </div>
          <input id="ma_fb_note" type="text" class="ma-fb-input ${STATE.maFbPreviewOpen ? "hidden" : ""}" value="${esc(STATE.maFbNoteDraft || "")}" placeholder="写下批注或纠偏说明（如：补充边界条件、已经过时、限定某个项目…）" />
          ${STATE.maFbPreviewOpen ? `
            <div class="md-editor-preview md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(STATE.maFbNoteDraft || "", { compact: true, emptyText: "（输入批注后可预览效果）" }) : esc(STATE.maFbNoteDraft || "")}</div>
          ` : ""}
          <div class="ma-fb-acts">
            <div class="ma-fb-btns">
              <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="feedback-submit" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}" data-verdict="annotated">保存批注</button>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="feedback-submit" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}" data-verdict="over_extrapolated">不准确 / 暂停给 AI</button>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="feedback-submit" data-kind="${esc(cur.artifact_type)}" data-id="${esc(cur.id)}" data-verdict="stale">标记过时</button>
            </div>
            <button type="button" class="ma-ev-btn" data-ma-action="toggle-feedback-box" data-id="${esc(cur.id)}">收起</button>
          </div>
        </div>
      ` : ""}

      ${_maRenderSupersessionSection(cur, prov)}
      ${_maRenderEvidenceDisclosure(cur, prov)}
    </section>
  `;
}

function _maRenderReverseRawDrawer(rawId) {
  const cacheKey = _maProvCacheKey("raw", rawId);
  const prov = STATE.maProvenanceCache[cacheKey] || null;
  const target = (prov && (prov.target || prov.raw_event || prov.item)) || null;
  const derivedRaw = (prov && (prov.derived_artifacts || prov.derived || prov.shared_artifacts)) || [];
  const derivedMems = (prov && Array.isArray(prov.derived_memories)) ? prov.derived_memories : [];
  const derivedDecs = (prov && Array.isArray(prov.derived_decisions)) ? prov.derived_decisions : [];
  const derived = (derivedMems.length || derivedDecs.length)
    ? [
        ...derivedDecs.map((d) => ({ ...d, artifact_type: "decision" })),
        ...derivedMems.map((m) => ({ ...m, artifact_type: "memory" })),
      ]
    : derivedRaw;
  const parentEp = (prov && (prov.episode || (Array.isArray(prov.episodes) && prov.episodes[0]))) || null;
  const rawWin = (prov && Array.isArray(prov.exchange_window)) ? prov.exchange_window : [];
  const l1Links = (prov && Array.isArray(prov.l1_links)) ? prov.l1_links : [];
  const rawSrc = String((target && target.source) || "");
  const rawSessionId = String((target && target.session_id) || "");
  const rawSrcLabel = String((target && target.source_label) || _maSourceLabel(rawSrc));
  const rawTruncated = Boolean(target && (target.truncated || target.has_blob));
  const rawFullTxt = STATE.maRedactPreview ? null : STATE.maFullTextCache[rawId];
  const priv = _maPrivacyMeta(String((target && target.privacy_tier) || "shareable"));
  const projectProfiles = _maNormalizeProjectProfiles(STATE.memAtlas && STATE.memAtlas.project_profiles);
  const rawTitle = (target && target.title) || rawId;
  const parentEpTitle = parentEp ? String(parentEp.title || parentEp.episode_id || parentEp.id || "").trim() : "";
  const showParentEp = Boolean(
    parentEpTitle
    && !_maIsDuplicateTitleBody(parentEpTitle, rawTitle)
    && !_maIsDuplicateTitleBody(rawTitle, parentEpTitle),
  );

  return `
    <section class="mv2-sheet ma-sheet" aria-label="原话与关联记忆">
      <div class="mv2-sheet-util">
        <div class="mv2-sheet-util-l">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="nav-back">← 返回</button>
          <span class="mv2-kind-pill">原话与关联记忆</span>
          <span class="chip ${priv.chipCls}">${esc(priv.label)}</span>
        </div>
        <div class="ma-detail-actions">
          ${_maRenderCenterActionBtn("raw", rawId, rawTitle)}
          ${!STATE.maRedactPreview && rawTruncated && !rawFullTxt ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="load-raw-full" data-raw-id="${esc(rawId)}" ${STATE.maFullTextLoading[rawId] ? "disabled" : ""}>${STATE.maFullTextLoading[rawId] ? "读取中…" : "展开全文"}</button>` : ""}
          ${rawSrc ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="jump-source" data-source="${esc(rawSrc)}" data-event-id="${esc(rawId)}" data-session-id="${esc(rawSessionId)}"><span>打开来源</span>${_MA_SVG.evArrowRight}</button>` : ""}
        </div>
      </div>

      <div class="mv2-sheet-hero">
        <h2 class="ma-sheet-title mv2-sheet-title">${esc(rawTitle)}</h2>
        <div class="mv2-sheet-meta" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          ${rawSrc ? `<span>${esc(rawSrcLabel)}</span>` : ""}
          ${target && rawSrc === "voice" ? _maVoiceVerificationChip(target) : ""}
          ${target && target.t_start ? `<span>·</span><span>${esc(fmtTimeShort(target.t_start))}</span>` : ""}
          ${showParentEp ? `<span>·</span><span>${esc(`所属情景：${parentEpTitle}`)}</span>` : ""}
        </div>
      </div>

      ${STATE.maProvenanceLoading && !prov ? `<div class="ma-hint-sm" style="margin-top:16px;">正在查询该原文衍生的记忆与决策…</div>` : ""}
      ${STATE.maProvenanceError ? `<div class="ma-err-box" style="margin-top:16px;">查询失败：${esc(STATE.maProvenanceError)}</div>` : ""}
      ${target ? `
        <section class="ma-sheet-section">
          <div class="ma-sec-title">原始记录内容</div>
          <div class="ma-ev-quote">
            ${rawWin.length > 1 ? `
              <div class="ma-exchange">
                ${rawWin.map((t) => {
                  const isCited = t.role === "cited" || String(t.raw_id || "") === rawId;
                  const roleLbl = isCited ? "当前原文" : (t.role === "prev_context" ? "上文" : "下文");
                  const turnActor = _maActorLabel(t.actor);
                  return `
                    <div class="ma-turn ${isCited ? "is-cited" : ""}">
                      <div class="ma-turn-meta">
                        <span class="ma-turn-role">${esc(roleLbl)}</span>
                        ${turnActor ? `<span>· ${esc(turnActor)}</span>` : ""}
                        ${t.t_start ? `<span class="mono">· ${esc(fmtTimeShort(t.t_start))}</span>` : ""}
                      </div>
                      <div class="ma-turn-body md-prose md-prose--compact">${_maCleanMarkdownHtml(isCited && rawFullTxt ? rawFullTxt : (t.quote || ""))}</div>
                    </div>
                  `;
                }).join("")}
              </div>
            ` : `<div class="ma-ev-body md-prose md-prose--compact">${_maCleanMarkdownHtml(rawFullTxt || target.body_preview || target.body_text || target.snippet || target.text || "（无正文摘录）")}</div>`}
          </div>
        </section>
      ` : ""}
      <section class="ma-sheet-section">
        <div class="ma-sec-title">由此原文衍生出的记忆与决策（${derived.length}）</div>
        ${derived.length ? `
          <div class="ma-related-list ma-flat-rows">
            ${derived.map((d) => {
              const dk = (d.artifact_type === "decision" || d.target_kind === "decision" || d.kind === "decision") ? "decision" : "memory";
              const kName = dk === "decision" ? "decision" : String(d.kind || "fact");
              const kLbl = String((ATLAS_KIND_MAP[kName] && ATLAS_KIND_MAP[kName].label) || d.kind_label || kName);
              const projName = d.project ? _maProjectDisplayName(d.project, projectProfiles) : "";
              return `
                <button type="button" class="ma-related-row" data-ma-action="select-item" data-kind="${esc(dk)}" data-id="${esc(d.id || d.target_id || "")}">
                  <span class="ma-leaf-kind">${esc(kLbl)}</span>
                  <span class="ma-related-title">${esc(_maReadableTitle(d.title || d.topic || d.id, d.body || d.statement || d.snippet || ""))}</span>
                  ${projName ? `<span class="ma-ev-time">${esc(projName)}</span>` : ""}
                  <span class="ma-chev">→</span>
                </button>
              `;
            }).join("")}
          </div>
        ` : `<div class="ma-hint-sm">当前隐私视角下暂无由此原文衍生的其它记忆。</div>`}
      </section>
      ${l1Links.length ? `
        <section class="ma-sheet-section">
          <div class="ma-sec-title">相邻原始关联（${l1Links.length}）</div>
          <div class="ma-related-list ma-flat-rows">
            ${l1Links.map((lk) => `
              <button type="button" class="ma-related-row" data-ma-action="inspect-raw" data-raw-id="${esc(lk.peer_raw_id || "")}">
                <span class="ma-leaf-kind">${esc(lk.peer_source_label || _maSourceLabel(lk.peer_source))}</span>
                <span class="ma-related-title">${esc(typeof stripMarkdownForPreview === "function" ? stripMarkdownForPreview(lk.peer_title || lk.peer_snippet || lk.peer_raw_id || "", 120) : (lk.peer_title || lk.peer_snippet || lk.peer_raw_id || ""))}</span>
                <span class="ma-chev">→</span>
              </button>
            `).join("")}
          </div>
        </section>
      ` : ""}
    </section>
  `;
}

function _maRenderEpisodeDrawer(epNode) {
  const gData = STATE.maGraphData || { nodes: [], edges: [] };
  const nodeMap = new Map((gData.nodes || []).map((n) => [String(n.id), n]));
  const rawPeers = [];
  const artPeers = [];
  const rawSet = new Set();
  const artSet = new Set();

  (gData.edges || []).forEach((e) => {
    if (String(e.src) === String(epNode.id) || String(e.dst) === String(epNode.id)) {
      const peerId = String(e.src) === String(epNode.id) ? String(e.dst) : String(e.src);
      const pn = nodeMap.get(peerId);
      if (pn && pn.node_kind === "raw" && !rawSet.has(peerId)) {
        rawSet.add(peerId);
        rawPeers.push(pn);
      } else if (pn && (pn.node_kind === "memory" || pn.node_kind === "decision") && !artSet.has(peerId)) {
        artSet.add(peerId);
        artPeers.push(pn);
      }
    }
  });
  (gData.edges || []).forEach((e) => {
    const s = String(e.src);
    const d = String(e.dst);
    if (rawSet.has(s) && nodeMap.has(d)) {
      const pn = nodeMap.get(d);
      if ((pn.node_kind === "memory" || pn.node_kind === "decision") && !artSet.has(d)) {
        artSet.add(d);
        artPeers.push(pn);
      }
    } else if (rawSet.has(d) && nodeMap.has(s)) {
      const pn = nodeMap.get(s);
      if ((pn.node_kind === "memory" || pn.node_kind === "decision") && !artSet.has(s)) {
        artSet.add(s);
        artPeers.push(pn);
      }
    }
  });

  const meta = epNode.meta || {};
  const isSourceCluster = epNode.node_kind === "source" || Boolean(meta.synthetic);
  const priv = _maPrivacyMeta(String(epNode.privacy_tier || "shareable"));
  const rangeTxt = _maFmtDateRange(meta.t_start, meta.t_end);

  return `
    <section class="mv2-sheet ma-sheet" aria-label="情景节点详情">
      <div class="mv2-sheet-util">
        <div class="mv2-sheet-util-l">
          <span class="mv2-kind-pill">${isSourceCluster ? "来源聚类" : "情景节点"}</span>
          <span class="chip ${priv.chipCls}">${esc(priv.label)}</span>
        </div>
        <div class="ma-detail-actions">
          ${isSourceCluster ? "" : _maRenderCenterActionBtn("episode", epNode.id, epNode.label || epNode.id)}
        </div>
      </div>
      <div class="mv2-sheet-hero">
        <h2 class="ma-sheet-title mv2-sheet-title">${esc(epNode.label || epNode.id)}</h2>
        <div class="mv2-sheet-meta">${[epNode.project || "", rangeTxt || ""].filter(Boolean).map(esc).join(" · ")}</div>
        ${meta.summary || epNode.sublabel ? `<div class="ma-sheet-body mv2-sheet-body md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(meta.summary || epNode.sublabel || "", { compact: true, enableWikiLinks: true }) : esc(meta.summary || epNode.sublabel || "")}</div>` : ""}
      </div>
      <section class="ma-sheet-section">
        <div class="ma-sec-title">该情景衍生的记忆与决策（${artPeers.length}）</div>
        ${artPeers.length ? `
          <div class="ma-related-list ma-flat-rows">
            ${artPeers.map((a) => `
              <button type="button" class="ma-related-row" data-ma-action="select-item" data-kind="${esc(a.node_kind === "decision" ? "decision" : "memory")}" data-id="${esc(a.id)}">
                <span class="ma-leaf-kind">${esc((ATLAS_KIND_MAP[a.kind] && ATLAS_KIND_MAP[a.kind].label) || (a.node_kind === "decision" ? "决策" : "记忆"))}</span>
                <span class="ma-related-title">${esc(_maReadableTitle(a.label, (a.meta && (a.meta.statement || a.meta.body || a.meta.snippet)) || a.sublabel || ""))}</span>
                <span class="ma-chev">→</span>
              </button>
            `).join("")}
          </div>
        ` : `<div class="ma-hint-sm">当前图视图下暂无关联记忆。</div>`}
      </section>
      <section class="ma-sheet-section">
        <div class="ma-sec-title">关联原始记录（${rawPeers.length}）</div>
        ${rawPeers.length ? `
          <div class="ma-related-list ma-flat-rows">
            ${rawPeers.map((r) => `
              <button type="button" class="ma-related-row" data-ma-action="inspect-raw" data-raw-id="${esc(r.id)}">
                <span class="ma-leaf-kind">${esc((r.meta && r.meta.source_label) || _maSourceLabel(r.kind))}</span>
                <span class="ma-related-title">${esc(r.label)}</span>
                <span class="ma-chev">→</span>
              </button>
            `).join("")}
          </div>
        ` : `<div class="ma-hint-sm">当前图视图下暂无原始记录节点。</div>`}
      </section>
    </section>
  `;
}

// ==================== Provenance Graph Pane (REC-150 / REC-194) ====================

function _maRenderGraphToolbarHtml() {
  const gData = STATE.maGraphData;
  const isEgo = STATE.maGraphMode === "ego" && Boolean(STATE.maGraphFocusId);
  const stats = (gData && gData.stats) || {};
  const nodes = (gData && Array.isArray(gData.nodes)) ? gData.nodes : [];
  const edges = (gData && Array.isArray(gData.edges)) ? gData.edges : [];
  const crumbs = STATE.maGraphBreadcrumbs || [];
  const edgePopOpen = Boolean(STATE.maGraphEdgePopOpen);
  const extraEdgeCount = (STATE.maGraphEntities ? 1 : 0) + (STATE.maGraphL1Links ? 1 : 0);

  const nodeCount = Number(stats.total_nodes || nodes.length || 0);
  const edgeCount = Number(stats.total_edges || edges.length || 0);
  const statLabel = (nodeCount || edgeCount) ? `${fmtNum(nodeCount)} 节点 · ${fmtNum(edgeCount)} 连线` : "";

  return `
    <div class="mg-toolbar">
      <div class="mg-toolbar-left">
        <div class="md-seg mg-mode-seg" role="tablist" aria-label="关系图模式">
          <button type="button" class="md-seg-btn ${isEgo ? "on" : ""}" role="tab" aria-selected="${isEgo ? "true" : "false"}" data-ma-action="graph-focus-ego">聚焦</button>
          <button type="button" class="md-seg-btn ${!isEgo ? "on" : ""}" role="tab" aria-selected="${!isEgo ? "true" : "false"}" data-ma-action="graph-flow">全局</button>
        </div>
        ${isEgo && crumbs.length > 1 ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact mg-back-btn" data-ma-action="graph-back" title="返回上一个聚焦节点">← 返回</button>` : ""}
        ${statLabel ? `<span class="mg-stat-txt">${esc(statLabel)}</span>` : ""}
      </div>

      <div class="mg-toolbar-right">
        <div class="pop-wrap">
          <button
            type="button"
            class="md-btn ${extraEdgeCount || edgePopOpen ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact"
            data-ma-action="toggle-graph-edge-pop"
            aria-haspopup="dialog"
            aria-expanded="${edgePopOpen ? "true" : "false"}"
          ><span>连线${extraEdgeCount ? ` · ${extraEdgeCount}` : ""}</span>${_MA_SVG.chevronDown}</button>
          ${edgePopOpen ? `
            <div class="pop-menu mg-edge-pop" role="dialog" aria-label="关系连线层">
              <div class="ma-pop-lbl">扩展连线层</div>
              <div class="ma-pop-row mg-edge-opt">
                <span>共享实体</span>
                <button type="button" class="md-switch ${STATE.maGraphEntities ? "on" : ""}" role="switch" aria-checked="${STATE.maGraphEntities ? "true" : "false"}" aria-label="显示共享实体连线" data-ma-action="toggle-graph-entities"></button>
              </div>
              <div class="ma-pop-row mg-edge-opt">
                <span>原文锚点</span>
                <button type="button" class="md-switch ${STATE.maGraphL1Links ? "on" : ""}" role="switch" aria-checked="${STATE.maGraphL1Links ? "true" : "false"}" aria-label="显示原文锚点连线" data-ma-action="toggle-graph-l1"></button>
              </div>
            </div>
          ` : ""}
        </div>
        <div class="mg-zoom-group" aria-label="缩放控制">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact mg-zoom-btn" data-ma-action="graph-zoom-out" title="缩小">−</button>
          <span id="maGraphZoomReadout" class="mg-zoom-readout">${Math.round(STATE.maGraphZoomPct || 100)}%</span>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact mg-zoom-btn" data-ma-action="graph-zoom-in" title="放大">+</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact mg-zoom-btn" data-ma-action="graph-fit" title="重置视图">适应</button>
        </div>
      </div>
    </div>
  `;
}

function _maRenderGraphLegendHtml() {
  return `
    <div class="mg-legend" aria-label="图例说明">
      <span class="mg-leg-item"><span class="mg-leg-line is-grounded solid"></span>引自原文</span>
      <span class="mg-leg-item"><span class="mg-leg-line is-shared dashed"></span>同源记忆</span>
      <span class="mg-leg-item"><span class="mg-leg-line is-supersedes supersedes"></span>决策取代</span>
      ${STATE.maGraphEntities ? `<span class="mg-leg-item"><span class="mg-leg-line is-entity entity"></span>共享实体</span>` : ""}
      ${STATE.maGraphL1Links ? `<span class="mg-leg-item"><span class="mg-leg-line is-l1 l1"></span>原文锚点</span>` : ""}
      <span class="mg-leg-item"><span class="mg-leg-dot amber"></span>旧版受限记录</span>
    </div>
  `;
}

function _maRenderGraphPane() {
  const gData = STATE.maGraphData;
  const isEgo = STATE.maGraphMode === "ego" && Boolean(STATE.maGraphFocusId);
  const nodes = (gData && Array.isArray(gData.nodes)) ? gData.nodes : [];

  let stageHtml = "";
  if (STATE.maGraphLoading && !nodes.length) {
    stageHtml = `<div class="mg-stage-empty"><div class="ma-loading-box">正在构建记忆关系图…</div></div>`;
  } else if (STATE.maGraphError) {
    stageHtml = `
      <div class="mg-stage-empty">
        <div class="ma-err-box">${esc(STATE.maGraphError)}</div>
        <div class="ma-empty-acts">
          ${isEgo ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="graph-flow">切换全局</button>` : ""}
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="set-view-mode" data-value="tree">返回记忆</button>
        </div>
      </div>
    `;
  } else if (!nodes.length) {
    stageHtml = `
      <div class="mg-stage-empty">
        <div class="empty">
          <strong>当前筛选下暂无可展示的关系节点</strong>
          可放宽筛选条件，或返回记忆列表查看。
          <div class="ma-empty-acts">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="graph-reset-filters">重置筛选</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="set-view-mode" data-value="tree">返回记忆</button>
          </div>
        </div>
      </div>
    `;
  } else {
    stageHtml = `<div id="maGraphCanvas" class="mg-canvas" aria-label="交互式溯源图画布"></div>`;
  }

  return `
    <div class="ma-graph-col">
      ${_maRenderGraphToolbarHtml()}
      ${stageHtml}
      ${_maRenderGraphLegendHtml()}
    </div>
  `;
}

// ==================== Lens 1 / 2 / 3 Views ====================

function _maRenderAboutView(atlas, part, allItems, projectProfiles, rightHtml, selectedKey) {
  const aboutItems = [...part.aboutHabits, ...part.aboutEphemeral];
  const profileStripHtml = _maRenderAboutProfileStrip(part, aboutItems.length);
  const emptyHtml = `
    <div class="mv2-rail-empty">
      <div class="mv2-rail-empty-title">${STATE.maQuery ? "没有找到匹配的个人记忆" : "还没有个人全局记忆"}</div>
      <div class="mv2-rail-empty-sub">${STATE.maQuery ? "试试换个关键词，或切到「活跃项目」或「历史」查看。" : "点击右上角「+ 记一条」，或先去「活跃项目」看看。"}</div>
      ${STATE.maQuery
        ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="clear-search">清空搜索</button>`
        : (part.projects.length ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="set-lens" data-value="projects">查看活跃项目 →</button>` : "")}
    </div>
  `;

  return `
    <div class="mv2-stage">
      <div class="mv2-split">
        ${_maRenderSharedGroupedRailPane({
          items: aboutItems,
          scopeKey: "about",
          ariaLabel: "关于我记忆列表",
          topStripHtml: profileStripHtml,
          emptyHtml,
          selectedKey,
          totalCount: allItems.length,
          atlas,
        })}
        <div class="mv2-detail-wrap ma-detail-col">${rightHtml}</div>
      </div>
    </div>
  `;
}

function _maRenderProjectsView(atlas, part, allItems, rightHtml, selectedKey) {
  const projects = part.projects;
  if (!projects.length) {
    return `
      <div class="mv2-stage">
        <div class="mv2-empty-card">
          <strong>暂无活跃项目记忆</strong>
          <p>在日常对话或工具协作中沉淀的项目决策与规范，会自动按项目归类到这里。</p>
          <div class="ma-empty-acts">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="open-compose">+ 记一条</button>
            ${STATE.project
              ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="clear-sidebar-project">× 查看全部项目</button>`
              : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="set-lens" data-value="about">回到关于我</button>`}
          </div>
        </div>
      </div>
    `;
  }

  const activeProj = _maResolveActiveProject(projects);
  let primaryProjs = projects.slice(0, MA_PRIMARY_PROJECT_PILLS);
  let extraProjs = projects.slice(MA_PRIMARY_PROJECT_PILLS);
  if (activeProj && !primaryProjs.some((p) => p.slug === activeProj.slug)) {
    primaryProjs = [...projects.slice(0, Math.max(1, MA_PRIMARY_PROJECT_PILLS - 1)), activeProj];
    extraProjs = projects.filter((p) => !primaryProjs.some((pp) => pp.slug === p.slug));
  }
  const popOpen = Boolean(STATE.maProjectPopOpen);
  const items = activeProj ? activeProj.items : [];
  const projEmptyHtml = `
    <div class="mv2-rail-empty">
      <div class="mv2-rail-empty-title">当前项目下没有匹配记忆</div>
      <div class="mv2-rail-empty-sub">试试清空搜索关键词，或切换到其他项目查看。</div>
      ${STATE.maQuery ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="clear-search">清空搜索</button>` : ""}
    </div>
  `;

  return `
    <div class="mv2-stage">
      <div class="mv2-proj-strip" role="tablist" aria-label="活跃项目切换">
        ${primaryProjs.map((p) => `
          <button
            type="button"
            class="mv2-proj-pill ${activeProj && p.slug === activeProj.slug ? "on" : ""}"
            role="tab"
            aria-selected="${activeProj && p.slug === activeProj.slug ? "true" : "false"}"
            data-ma-action="select-project"
            data-project="${esc(p.slug)}"
          >
            <span>${esc(p.displayName)}</span>
            <span class="mv2-proj-cnt tnum">${fmtNum(p.allItems.length)}</span>
          </button>
        `).join("")}

        ${STATE.project ? `
          <button type="button" class="ma-active-chip" data-ma-action="clear-sidebar-project" title="清除项目筛选，查看全部项目">
            <span aria-hidden="true">×</span>
            <span>查看全部项目</span>
          </button>
        ` : ""}

        ${extraProjs.length ? `
          <div class="pop-wrap mv2-more-proj-wrap">
            <button
              type="button"
              class="mv2-proj-pill ${popOpen ? "on" : ""}"
              data-ma-action="toggle-project-pop"
              aria-haspopup="menu"
              aria-expanded="${popOpen ? "true" : "false"}"
            >
              <span>更多项目</span>
              ${_MA_SVG.chevronDown}
            </button>
            ${popOpen ? `
              <div class="pop-menu mv2-proj-pop" role="menu" aria-label="更多活跃项目">
                ${extraProjs.map((ep) => `
                  <button
                    type="button"
                    class="pop-item mv2-proj-pop-item"
                    role="menuitem"
                    data-ma-action="select-project"
                    data-project="${esc(ep.slug)}"
                  >
                    <span class="mv2-proj-pop-name">${esc(ep.displayName)}</span>
                    <span class="mv2-proj-cnt tnum">${fmtNum(ep.allItems.length)}</span>
                  </button>
                `).join("")}
              </div>
            ` : ""}
          </div>
        ` : ""}

        ${activeProj && activeProj.profile ? `
          <button type="button" class="ma-link-subtle mv2-proj-prof-link" data-ma-action="open-profiles">项目档案 →</button>
        ` : ""}
      </div>

      <div class="mv2-split is-proj">
        ${_maRenderSharedGroupedRailPane({
          items,
          scopeKey: `project:${activeProj ? activeProj.slug : ""}`,
          ariaLabel: `${activeProj ? activeProj.displayName : "项目"} 记忆列表`,
          emptyHtml: projEmptyHtml,
          selectedKey,
          totalCount: allItems.length,
          atlas,
        })}
        <div class="mv2-detail-wrap ma-detail-col">${rightHtml}</div>
      </div>
    </div>
  `;
}

function _maRenderHistoryView(atlas, part, projectProfiles) {
  const allHist = part.historyAll;
  const filteredByFilter = part.historyFiltered.filter((it) => {
    if (STATE.maHistoryFilter === "dormant") return Boolean(it.is_dormant && !it.inactive);
    if (STATE.maHistoryFilter === "archived") return Boolean(it.inactive);
    return true;
  });

  const dormantCnt = allHist.filter((it) => it.is_dormant && !it.inactive).length;
  const archivedCnt = allHist.filter((it) => it.inactive).length;

  return `
    <div class="mv2-stage">
      <div class="mv2-history-wrap">
        <div class="mv2-history-search">
          <span class="mv2-search-ic">${_MA_SVG.search}</span>
          <input
            id="maHistorySearchInput"
            class="mv2-history-input"
            type="search"
            value="${esc(STATE.maQuery || "")}"
            placeholder="${allHist.length ? `在 ${fmtNum(allHist.length)} 条历史与沉睡记忆中搜索…` : "搜索沉睡或已归档的历史记忆…"}"
            aria-label="搜索历史记忆"
          />
          ${STATE.maQuery ? `<button type="button" class="mv2-search-clear" data-ma-action="clear-search" aria-label="清空搜索">×</button>` : ""}
        </div>

        <div class="mv2-history-bar">
          <div class="mv2-history-pills" role="tablist" aria-label="历史状态筛选">
            <button type="button" class="mv2-filter-pill ${STATE.maHistoryFilter === "all" ? "on" : ""}" data-ma-action="set-history-filter" data-value="all">全部${allHist.length ? ` ${fmtNum(allHist.length)}` : ""}</button>
            <button type="button" class="mv2-filter-pill ${STATE.maHistoryFilter === "dormant" ? "on" : ""}" data-ma-action="set-history-filter" data-value="dormant">已沉睡 · 30天未用${dormantCnt ? ` ${fmtNum(dormantCnt)}` : ""}</button>
            <button type="button" class="mv2-filter-pill ${STATE.maHistoryFilter === "archived" ? "on" : ""}" data-ma-action="set-history-filter" data-value="archived">已归档 / 已取代${archivedCnt ? ` ${fmtNum(archivedCnt)}` : ""}</button>
          </div>

          <div class="mv2-history-right-ctrls">
            <div class="md-seg mv2-mini-seg" aria-label="筛选记录">
              <button type="button" class="md-seg-btn ${STATE.maPrivacy === "all" ? "on" : ""}" data-ma-action="set-privacy" data-value="all">全部</button>
              <button type="button" class="md-seg-btn ${STATE.maPrivacy === "agent" ? "on" : ""}" data-ma-action="set-privacy" data-value="agent">Agent 可用</button>
            </div>
            <label class="md-switch-wrap mv2-redact-toggle">
              <span class="mv2-priv-lbl">Agent 脱敏视角</span>
              <button
                type="button"
                class="md-switch ${STATE.maRedactPreview ? "on" : ""}"
                role="switch"
                aria-checked="${STATE.maRedactPreview ? "true" : "false"}"
                aria-label="Agent 脱敏视角"
                data-ma-action="toggle-redact"
              ></button>
            </label>
          </div>
        </div>

        <div class="mv2-list-card">
          ${filteredByFilter.length === 0 ? `
            <div class="mv2-history-empty">
              ${allHist.length === 0 && !STATE.maQuery && STATE.maPrivacy === "all" && !STATE.maRedactPreview
                ? `<span>暂无沉睡或归档的历史记忆 · 长期未用的记忆会自动沉淀到这里</span>`
                : `<span>没有匹配的历史记忆</span>
                   <button type="button" class="md-btn md-btn--text md-btn--compact" data-ma-action="reset-filters">重置筛选</button>`}
            </div>
          ` : filteredByFilter.map((it) => {
            const isExpanded = STATE.maHistoryExpandedKey === it.key;
            const projLabel = it.project ? _maProjectDisplayName(it.project, projectProfiles) : "全局";
            const statusText = it.inactive
              ? (it.status === "superseded" ? "已取代" : `已归档${it.updated_at ? ` · ${_maFmtShortDate(it.updated_at)}` : ""}`)
              : `${Math.max(30, Number(it.days_unused || 30))} 天未用`;
            const isWaking = STATE.maWakingId === it.id;
            const prov = STATE.maProvenanceCache[_maProvCacheKey(it.artifact_type, it.id)] || null;

            return `
              <div class="mv2-history-item ${isExpanded ? "is-open" : ""}" data-history-id="${esc(it.id)}">
                <div class="mv2-history-row">
                  <button
                    type="button"
                    class="mv2-history-row-l"
                    data-ma-action="toggle-history-row"
                    data-kind="${esc(it.artifact_type)}"
                    data-id="${esc(it.id)}"
                    aria-expanded="${isExpanded ? "true" : "false"}"
                  >
                    <span class="mv2-history-title">${esc(it.title)}</span>
                    <span class="mv2-history-proj">${esc(projLabel)}</span>
                    ${it.privacy_tier === "local_only" ? `<span class="ma-ev-priv-amber">旧版受限记录</span>` : ""}
                  </button>
                  <div class="mv2-history-row-r">
                    <span class="mv2-history-age tnum">${esc(statusText)}</span>
                    ${it.status === "superseded"
                      ? (it.superseded_by
                          ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="jump-superseded-by" data-id="${esc(it.superseded_by)}">查看新版 →</button>`
                          : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="toggle-history-row" data-kind="${esc(it.artifact_type)}" data-id="${esc(it.id)}">查看详情</button>`)
                      : `<button
                          type="button"
                          class="md-btn md-btn--tonal md-btn--compact"
                          data-ma-action="wake-item"
                          data-kind="${esc(it.artifact_type)}"
                          data-id="${esc(it.id)}"
                          ${isWaking ? "disabled" : ""}
                        >${isWaking ? "恢复中…" : "恢复"}</button>`}
                  </div>
                </div>
                ${isExpanded ? `
                  <div class="mv2-history-expand">
                    <div class="mv2-history-expand-meta">
                      <span class="mv2-kind-pill">${esc(it.kind_label)}</span>
                      <span>${esc(projLabel)} · ${esc(statusText)}</span>
                      <button type="button" class="md-btn md-btn--text md-btn--compact mv2-util-btn" data-ma-action="copy-markdown" data-kind="${esc(it.artifact_type)}" data-id="${esc(it.id)}" title="复制 Markdown 原文">复制 Markdown</button>
                      <button type="button" class="md-btn md-btn--text md-btn--compact mv2-util-btn" data-ma-action="open-graph-ego" data-kind="${esc(it.artifact_type)}" data-id="${esc(it.id)}" data-label="${esc(it.title)}">${_MA_SVG.graph}<span>关系图</span></button>
                    </div>
                    <div class="ma-sheet-body mv2-sheet-body md-prose">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(it.body || "（暂无详细正文）", { enableWikiLinks: true }) : esc(it.body || "（暂无详细正文）")}</div>
                    ${_maRenderSupersessionSection(it, prov)}
                    ${_maRenderEvidenceDisclosure(it, prov)}
                  </div>
                ` : ""}
              </div>
            `;
          }).join("")}
        </div>

        ${_maRenderPaginationFooter(atlas, allHist.length)}
      </div>
    </div>
  `;
}

// ==================== Main Entry Renderer ====================

function memoryProjectPicker({ showProfiles = true } = {}) {
  const options = memoryProjectNames().map(name =>
    `<option value="${esc(name)}" ${STATE.project === name ? "selected" : ""}>${esc(name)}</option>`).join("");
  return `<div class="ma-project-picker">
    <select id="projectSel" aria-label="按项目筛选" title="切换项目范围">
      <option value="">全部项目</option>${options}
    </select>
    ${showProfiles ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-ma-action="project-profiles">项目档案</button>` : ""}
  </div>`;
}

function renderMemory() {
  _maStateInit();
  const el = document.getElementById("tab-memory");
  if (!el) return;

  if (STATE.maMdOffline) return _maRenderMdOffline(el, STATE.maMdOffline);
  if (STATE.maMdOnly) {
    _maRenderMarkdownOnlyPage(el);
    return;
  }

  const atlas = STATE.memAtlas;
  if (!atlas) {
    el.innerHTML = `<div class="ma-loading-center"><div class="empty">${STATE.maLoading ? "正在加载记忆…" : "正在准备记忆…"}</div></div>`;
    return;
  }

  const allItems = _maAllItemsFromAtlas(atlas);
  const projectProfiles = _maNormalizeProjectProfiles(atlas.project_profiles);
  const part = _maPartitionData(atlas, allItems, projectProfiles);
  const effectiveLens = _maResolveEffectiveLens(part);
  const isGraph = STATE.maViewMode === "graph";

  // Count active items for header badge
  const summary = atlas.summary || {};
  const memCnt = summary.active_memories != null
    ? Number(summary.active_memories)
    : (summary.memories_active != null
        ? Number(summary.memories_active)
        : allItems.filter((x) => x.artifact_type === "memory" && !x.inactive).length);
  const decCnt = summary.active_decisions != null
    ? Number(summary.active_decisions)
    : (summary.decisions_active != null
        ? Number(summary.decisions_active)
        : allItems.filter((x) => x.artifact_type === "decision" && !x.inactive).length);
  const activeTotal = memCnt + decCnt;
  const scopedCount = allItems.filter((x) => !x.inactive).length;
  const globalCount = STATE.memAtlasGlobalActiveTotal != null
    ? Math.max(Number(STATE.memAtlasGlobalActiveTotal), activeTotal)
    : activeTotal;
  const headerCountText = STATE.project
    ? (globalCount > scopedCount
        ? `${fmtNum(scopedCount)} 条生效 · 全部 ${fmtNum(globalCount)}`
        : `${fmtNum(scopedCount)} 条生效`)
    : `${fmtNum(activeTotal)} 条生效`;

  // Determine lens-visible items & active selection
  const activeProj = effectiveLens === "projects" ? _maResolveActiveProject(part.projects) : null;
  const visibleItems = isGraph
    ? _maFilterItems(allItems)
    : _maOrderedLensItems(effectiveLens, part, activeProj);

  // Resolve selected profile item (Lens 1 only)
  const allProfileItems = [...part.profileTraits, ...part.profileFocus];
  let selectedProfile = null;
  if (!isGraph && effectiveLens === "about" && STATE.maSelectedProfileKey) {
    selectedProfile = allProfileItems.find((p) => p.key === STATE.maSelectedProfileKey) || null;
    if (!selectedProfile) STATE.maSelectedProfileKey = null;
  }

  let cur = (STATE.maReverseRawId || selectedProfile) ? null : _maResolveSelectedItem(allItems, visibleItems);
  const waitingExplicitTarget = Boolean(
    !STATE.maReverseRawId
    && !selectedProfile
    && !cur
    && STATE.maExplicitSelection
    && STATE.maSelectedKey
    && STATE.maProvenanceLoading,
  );
  if (!STATE.maReverseRawId && !selectedProfile && !cur && !waitingExplicitTarget) {
    const first = visibleItems[0] || null;
    if (first) {
      STATE.maSelectedKey = first.key;
      STATE.memSelectedId = first.id;
      STATE.maExplicitSelection = false;
      cur = first;
    } else if (!isGraph && effectiveLens === "about" && !_maSearchReloading && allProfileItems.length) {
      selectedProfile = allProfileItems[0];
      STATE.maSelectedProfileKey = selectedProfile.key;
    }
  } else if (cur && STATE.maSelectedKey !== cur.key) {
    STATE.maSelectedKey = cur.key;
    STATE.memSelectedId = cur.id;
  }

  // Build right column / detail card HTML
  let rightHtml = "";
  if (STATE.maShowCompose) {
    rightHtml = _maRenderComposeDrawer(effectiveLens, activeProj ? activeProj.slug : "");
  } else if (STATE.maReverseRawId) {
    rightHtml = _maRenderReverseRawDrawer(STATE.maReverseRawId);
  } else if (STATE.maSelectedEpisodeNode) {
    rightHtml = _maRenderEpisodeDrawer(STATE.maSelectedEpisodeNode);
  } else if (selectedProfile) {
    rightHtml = _maRenderProfileCard(selectedProfile);
  } else if (cur) {
    rightHtml = _maRenderArtifactDrawer(cur, projectProfiles);
  } else if (waitingExplicitTarget || _maSearchReloading) {
    rightHtml = `
      <section class="mv2-sheet ma-sheet">
        <div class="ma-loading-box">${_maSearchReloading ? "正在刷新记忆列表…" : "正在加载记忆详情…"}</div>
      </section>
    `;
  } else if (STATE.maQuery) {
    rightHtml = `
      <section class="mv2-sheet ma-sheet mv2-sheet-empty">
        <strong>没有找到与「${esc(STATE.maQuery)}」匹配的记忆</strong>
        <p>试试换个关键词、清空当前搜索，或切换到「活跃项目」「历史」继续查找。</p>
        <div class="ma-empty-acts">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="clear-search">清空搜索</button>
          ${effectiveLens !== "projects" && part.projects.length ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="set-lens" data-value="projects">查看活跃项目</button>` : ""}
        </div>
      </section>
    `;
  } else {
    rightHtml = `
      <section class="mv2-sheet ma-sheet mv2-sheet-empty">
        <strong>当前分类还没有记忆</strong>
        <p>在日常对话中沉淀的习惯与决策会自动出现在这里，也可以随时手动记下。</p>
        <div class="ma-empty-acts">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="open-compose">+ 记一条</button>
        </div>
      </section>
    `;
  }

  // Graph-mode compact privacy/perspective popover
  const graphFilterOpen = Boolean(isGraph && STATE.maFilterPopoverOpen);
  const graphFilterCnt = (STATE.maPrivacy !== "all" ? 1 : 0) + (STATE.maRedactPreview ? 1 : 0);

  const headerHtml = `
    <header class="ma-topbar mv2-topbar ${isGraph ? "is-graph" : ""}">
      <div class="mv2-header-inner ${isGraph ? "is-wide" : ""}">
        <div class="mv2-header-l">
          ${isGraph ? `
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="set-view-mode" data-value="tree">← 返回记忆</button>
          ` : ""}
          <div class="mv2-title-group">
            <h1 class="mv2-title">${isGraph ? "关系图" : "记忆"}</h1>
            <span class="mv2-count tnum">${esc(headerCountText)}</span>
          </div>
          ${!isGraph ? `
            ${memoryProjectPicker()}
            <div class="md-seg mv2-lens-seg" role="tablist" aria-label="记忆层级">
              <button type="button" class="md-seg-btn ${effectiveLens === "about" ? "on" : ""}" role="tab" aria-selected="${effectiveLens === "about" ? "true" : "false"}" data-ma-action="set-lens" data-value="about">关于我</button>
              <button type="button" class="md-seg-btn ${effectiveLens === "projects" ? "on" : ""}" role="tab" aria-selected="${effectiveLens === "projects" ? "true" : "false"}" data-ma-action="set-lens" data-value="projects">活跃项目</button>
              <button type="button" class="md-seg-btn ${effectiveLens === "history" ? "on" : ""}" role="tab" aria-selected="${effectiveLens === "history" ? "true" : "false"}" data-ma-action="set-lens" data-value="history">历史</button>
            </div>
          ` : ""}
        </div>

        <div class="mv2-header-r">
          ${!isGraph ? '<button type="button" class="md-btn md-btn--text md-btn--compact" data-ma-action="memory-review">记忆动态</button>' : ""}
          ${!isGraph && STATE.maRedactPreview && effectiveLens !== "history" ? `
            <button type="button" class="ma-active-chip" data-ma-action="clear-filter" data-filter="redact" title="退出 Agent 脱敏视角">
              <span>Agent 脱敏视角</span>
              <span aria-hidden="true">×</span>
            </button>
          ` : ""}
          ${isGraph ? `
            <div class="pop-wrap">
              <button
                type="button"
                class="md-btn ${graphFilterCnt || graphFilterOpen ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact"
                data-ma-action="toggle-filter-popover"
                aria-haspopup="dialog"
                aria-expanded="${graphFilterOpen ? "true" : "false"}"
              ><span>视角${graphFilterCnt ? ` · ${graphFilterCnt}` : ""}</span>${_MA_SVG.chevronDown}</button>
              ${graphFilterOpen ? `
                <div class="pop-menu ma-filter-pop" role="dialog" aria-label="隐私与视角筛选">
                  <div class="ma-pop-sec">
                    <div class="ma-pop-lbl">可见范围</div>
                    <div class="md-seg ma-pop-seg" aria-label="筛选记录">
                      <button type="button" class="md-seg-btn ${STATE.maPrivacy === "all" ? "on" : ""}" data-ma-action="set-privacy" data-value="all">全部</button>
                      <button type="button" class="md-seg-btn ${STATE.maPrivacy === "agent" ? "on" : ""}" data-ma-action="set-privacy" data-value="agent">Agent 可用</button>
                    </div>
                  </div>
                  <div class="ma-pop-sec">
                    <div class="ma-pop-row">
                      <span>Agent 脱敏视角</span>
                      <button type="button" class="md-switch ${STATE.maRedactPreview ? "on" : ""}" role="switch" aria-checked="${STATE.maRedactPreview ? "true" : "false"}" aria-label="Agent 脱敏视角" data-ma-action="toggle-redact"></button>
                    </div>
                  </div>
                </div>
              ` : ""}
            </div>
          ` : ""}
          ${(isGraph || effectiveLens !== "history") ? `
            <div class="mv2-search-pill">
              <span class="mv2-search-ic">${_MA_SVG.search}</span>
              <input
                id="maSearchInput"
                class="mv2-search-input"
                type="search"
                value="${esc(STATE.maQuery || "")}"
                placeholder="搜记忆…"
                aria-label="搜记忆"
              />
              ${STATE.maQuery
                ? `<button type="button" class="mv2-search-clear" data-ma-action="clear-search" aria-label="清空搜索">×</button>`
                : ""}
            </div>
          ` : ""}
          ${STATE.maMigrationAvailable ? `
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="md-preview-migration"
              aria-haspopup="dialog" title="先预览旧记忆和来源，确认后再迁移">预览 Markdown 迁移</button>
          ` : !isGraph ? `
            <button
              type="button"
              class="md-btn ${effectiveLens === "markdown" ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact"
              data-ma-action="set-lens"
              data-value="markdown"
              aria-pressed="${effectiveLens === "markdown" ? "true" : "false"}"
              title="直接浏览与编辑本地 memory/ 纯 Markdown 源目录"
            >Markdown</button>
          ` : ""}
          <button
            type="button"
            class="md-btn ${STATE.maShowCompose || STATE.maEditingId || (effectiveLens === "markdown" && STATE.maMdShowCreate) ? "md-btn--tonal" : "md-btn--filled"} md-btn--compact"
            data-ma-action="${effectiveLens === "markdown" ? "md-open-create" : "toggle-compose"}"
            aria-pressed="${effectiveLens === "markdown" ? (STATE.maMdShowCreate ? "true" : "false") : (STATE.maShowCompose ? "true" : "false")}"
          >+ 记一条</button>
        </div>
      </div>
    </header>
  `;

  // Fast-path in-place patch when Graph SVG is already mounted for the same graph key:
  // keeps #maGraphCanvas + <svg class="mg-svg"> connected in the live DOM so double-click works reliably.
  const canPreserveGraphSvg = Boolean(
    isGraph
    && !STATE.maGraphError
    && STATE.maGraphData
    && Array.isArray(STATE.maGraphData.nodes)
    && STATE.maGraphData.nodes.length
    && _maGraphController
    && _maGraphMountKey
    && _maComputeGraphMountKey(STATE.maGraphData) === _maGraphMountKey
    && el.querySelector(".ma-shell.is-graph #maGraphCanvas svg.mg-svg"),
  );

  if (canPreserveGraphSvg) {
    const curHeader = el.querySelector(".ma-shell.is-graph > .ma-topbar");
    const curToolbar = el.querySelector(".ma-graph-col > .mg-toolbar");
    const curLegend = el.querySelector(".ma-graph-col > .mg-legend");
    const curDetail = el.querySelector(".mv2-graph-detail-scroll");
    if (curHeader && curToolbar && curLegend && curDetail) {
      const replaceNode = (oldNode, markup) => {
        const tpl = document.createElement("template");
        tpl.innerHTML = markup.trim();
        const nextNode = tpl.content.firstElementChild;
        if (nextNode && oldNode.parentNode) oldNode.parentNode.replaceChild(nextNode, oldNode);
      };
      const activeEl = document.activeElement;
      const keepSearchFocus = Boolean(activeEl && activeEl.id === "maSearchInput");
      const selStart = keepSearchFocus && typeof activeEl.selectionStart === "number" ? activeEl.selectionStart : null;
      const selEnd = keepSearchFocus && typeof activeEl.selectionEnd === "number" ? activeEl.selectionEnd : null;
      replaceNode(curHeader, headerHtml);
      replaceNode(curToolbar, _maRenderGraphToolbarHtml());
      replaceNode(curLegend, _maRenderGraphLegendHtml());
      if (typeof patchInnerHtmlPreservingState === "function") {
        patchInnerHtmlPreservingState(curDetail, rightHtml);
      } else {
        curDetail.innerHTML = rightHtml;
      }
      if (keepSearchFocus) {
        const nextSearch = document.getElementById("maSearchInput");
        if (nextSearch && typeof nextSearch.focus === "function") {
          nextSearch.focus();
          if (selStart != null && selEnd != null && typeof nextSearch.setSelectionRange === "function") {
            try { nextSearch.setSelectionRange(selStart, selEnd); } catch (_) {}
          }
        }
      }
      _maBindEvents(el);
      _maMountGraphCanvas();
      return;
    }
  }

  const pendingStripHtml = isGraph ? "" : _maRenderPendingReviewStrip(atlas, projectProfiles);
  let bodyHtml = "";
  if (isGraph) {
    bodyHtml = `
      <div class="ma-body is-graph">
        ${_maRenderGraphPane()}
        <div class="detail-col ma-detail-col">
          <div class="detail-scroll ma-detail-scroll mv2-graph-detail-scroll">${rightHtml}</div>
        </div>
      </div>
    `;
  } else if (effectiveLens === "markdown") {
    bodyHtml = `
      <div class="mv2-canvas-scroll">
        ${_maRenderMarkdownView()}
      </div>
    `;
  } else if (effectiveLens === "history") {
    bodyHtml = `
      <div class="mv2-canvas-scroll">
        ${pendingStripHtml}
        ${STATE.maShowCompose
          ? `<div class="mv2-stage"><div class="mv2-history-wrap">${rightHtml}</div></div>`
          : _maRenderHistoryView(atlas, part, projectProfiles)}
      </div>
    `;
  } else if (effectiveLens === "projects") {
    bodyHtml = `
      <div class="mv2-canvas-scroll">
        ${pendingStripHtml}
        ${_maRenderProjectsView(atlas, part, allItems, rightHtml, STATE.maSelectedKey)}
      </div>
    `;
  } else {
    bodyHtml = `
      <div class="mv2-canvas-scroll">
        ${pendingStripHtml}
        ${_maRenderAboutView(atlas, part, allItems, projectProfiles, rightHtml, STATE.maSelectedKey)}
      </div>
    `;
  }

  const html = `
    <div class="ma-shell mv2-shell ${isGraph ? "is-graph" : ""}">
      ${headerHtml}
      ${bodyHtml}
    </div>
  `;

  if (typeof patchInnerHtmlPreservingState === "function") {
    patchInnerHtmlPreservingState(el, html);
  } else {
    el.innerHTML = html;
  }
  _maBindEvents(el);
  _maMountGraphCanvas();
}

// ==================== Interactions & API Mutations ====================

function _maCaptureComposeDraft() {
  const titleEl = document.getElementById("ma_new_title");
  if (!titleEl) return;
  STATE.maComposeDraft = {
    title: titleEl.value || "",
    body: document.getElementById("ma_new_body")?.value || "",
    scope: document.getElementById("ma_new_scope")?.value || "global",
    project: document.getElementById("ma_new_proj")?.value ?? (STATE.maActiveProject || STATE.project || ""),
    tags: document.getElementById("ma_new_tags")?.value || "",
  };
}

function _maCaptureEditDraft() {
  const titleEl = document.getElementById("ma_ed_title");
  if (!titleEl || !STATE.maEditingId) return;
  const prev = (STATE.maEditDraft && STATE.maEditDraft.id === STATE.maEditingId) ? STATE.maEditDraft : {};
  STATE.maEditDraft = {
    id: STATE.maEditingId,
    title: titleEl.value || "",
    body: document.getElementById("ma_ed_body")?.value || "",
    kind: document.getElementById("ma_ed_kind")?.value || prev.kind || "fact",
    scope: document.getElementById("ma_ed_scope")?.value || prev.scope || "global",
    project: document.getElementById("ma_ed_proj")?.value ?? prev.project ?? "",
    tags: document.getElementById("ma_ed_tags")?.value ?? prev.tags ?? "",
  };
}

function _maSelectItem(kind, id, opts) {
  if (!id) return;
  const fromTree = Boolean(opts && opts.fromTree);
  const pushHist = !(opts && opts.skipHistory) && !fromTree;
  if (fromTree) {
    STATE.maHistory = [];
  } else if (pushHist) {
    if (STATE.maReverseRawId) {
      STATE.maHistory.push({ kind: "raw", id: STATE.maReverseRawId });
    } else if (STATE.maSelectedKey) {
      const [prevK, prevId] = STATE.maSelectedKey.split(":");
      if (prevId && (prevK !== kind || prevId !== id)) {
        STATE.maHistory.push({ kind: prevK, id: prevId });
      }
    }
    if (STATE.maHistory.length > 20) STATE.maHistory.shift();
  }
  STATE.maReverseRawId = null;
  STATE.maSelectedEpisodeNode = null;
  STATE.maSelectedProfileKey = null;
  STATE.maShowCompose = false;
  STATE.maEditingId = null;
  STATE.maEditDraft = null;
  STATE.maEditPreviewMode = "edit";
  STATE.maComposePreviewMode = "edit";
  STATE.maFbPreviewOpen = false;
  STATE.maFbNoteDraft = "";
  STATE.maMoreMenuOpen = false;
  STATE.maProjectPopOpen = false;
  STATE.maSelectedKey = `${kind}:${id}`;
  STATE.memSelectedId = id;
  STATE.maExplicitSelection = true;
  const cacheKey = _maProvCacheKey(kind, id);
  if (!STATE.maProvenanceCache[cacheKey]) {
    STATE.maProvenanceLoading = true;
  }
  renderMemory();
  loadMemoryProvenance(kind, id);
}

function _maSyncTodayAfterMutation() {
  if (typeof TODAY_PULSE_STATE !== "undefined" && TODAY_PULSE_STATE) {
    TODAY_PULSE_STATE.loaded = false;
  }
  if (typeof FEED_DIFF_STATE !== "undefined" && FEED_DIFF_STATE) {
    FEED_DIFF_STATE.loaded = false;
  }
  if (typeof loadTodayPulse === "function") loadTodayPulse(true);
  if (typeof loadFeedMemoryDiffs === "function") loadFeedMemoryDiffs(true);
  if (typeof loadTimeline === "function") loadTimeline();
}

async function _maSaveStudioEdit(id, artifactType) {
  const title = (document.getElementById("ma_ed_title")?.value || "").trim();
  const body = (document.getElementById("ma_ed_body")?.value || "").trim();
  const scope = document.getElementById("ma_ed_scope")?.value || "global";
  const project = (document.getElementById("ma_ed_proj")?.value || "").trim();
  const kind = document.getElementById("ma_ed_kind")?.value;
  const tagsRaw = document.getElementById("ma_ed_tags")?.value || "";
  if (!title || !body) {
    showToast("标题和正文不能为空");
    return;
  }

  // Preserve REC-100 partial-update semantics: only send scope/project when changed
  const allItems = _maAllItemsFromAtlas(STATE.memAtlas);
  const orig = allItems.find((x) => x.id === id && x.artifact_type === artifactType) || null;
  const origScope = orig ? orig.scope : null;
  const origProj = orig ? orig.project : "";

  const payload = {
    artifact_type: artifactType,
    target_id: id,
    title,
    body,

    expected_sha256: orig?.sha256 || undefined,
    trust_level: "user_direct",
    needs_review: false,
  };
  if (!orig || scope !== origScope) {
    payload.scope = scope;
  }
  if (!orig || project !== origProj || scope !== origScope) {
    payload.project = scope !== "project" ? "" : project;
  }
  if (artifactType === "memory") {
    if (kind) payload.kind = kind;
    payload.tags = tagsRaw.split(/[,，\s]+/).map((s) => s.replace(/^#/, "").trim()).filter(Boolean);
  }

  STATE.maBusyAction = "save";
  renderMemory();
  try {
    let d;
    try {
      d = await _maFetchJson("/api/timeline/memory/annotate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    } catch (err) {
      const errBody = err && err.body && typeof err.body === "object" ? err.body : {};
      showToast(_maFormatApiError(errBody.detail || errBody.error || (err && err.detail), "保存失败"));
      return;
    }
    STATE.maEditingId = null;
    STATE.maEditDraft = null;
    STATE.maEditPreviewMode = "edit";
    STATE.maProvenanceCache = {};
    if (d.id && d.id !== id && artifactType === "decision") {
      STATE.maSelectedKey = `decision:${d.id}`;
      STATE.memSelectedId = d.id;
    }
    showToast(d.superseded_from ? "已保存新版决策" : "已保存修改");
    await loadMemoryLibrary({ silent: true });
    _maSyncTodayAfterMutation();
  } finally {
    STATE.maBusyAction = "";
    renderMemory();
  }
}

async function _maCreateStudioItem() {
  const title = (document.getElementById("ma_new_title")?.value || "").trim();
  const body = (document.getElementById("ma_new_body")?.value || "").trim();
  const scope = document.getElementById("ma_new_scope")?.value || "global";
  const project = (document.getElementById("ma_new_proj")?.value || "").trim();
  const tagsRaw = document.getElementById("ma_new_tags")?.value || "";
  if (!title || !body) {
    showToast("请填写标题和详细内容");
    return;
  }
  const targetType = STATE.maComposeType || "preference";
  STATE.maBusyAction = "create";
  renderMemory();
  try {
    let d;
    try {
      d = await _maFetchJson("/api/timeline/memory/create", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_type: targetType,
          title,
          body,
          scope,
          project: scope !== "project" ? null : (project || null),
          tags: tagsRaw.split(/[,，\s]+/).map((s) => s.replace(/^#/, "").trim()).filter(Boolean),
        }),
      });
    } catch (err) {
      const errBody = err && err.body && typeof err.body === "object" ? err.body : {};
      showToast(_maFormatApiError(errBody.detail || errBody.error || (err && err.detail), "创建失败"));
      return;
    }
    STATE.maShowCompose = false;
    STATE.maComposeDraft = null;
    STATE.maSelectedProfileKey = null;
    _maClearProvCache();
    const createdProj = (scope !== "global" && project) ? project : "";
    if (createdProj) {
      STATE.maLens = "projects";
      STATE.maLensExplicit = true;
      STATE.maActiveProject = createdProj;
    } else {
      STATE.maLens = "about";
      STATE.maLensExplicit = true;
    }
    if (d.id) {
      const createdKind = targetType === "decision" ? "decision" : "memory";
      STATE.maSelectedKey = `${createdKind}:${d.id}`;
      STATE.memSelectedId = d.id;
      STATE.maExplicitSelection = true;
      const nowCreate = Date.now();
      _maUncollapseBucketForItem({
        artifact_type: createdKind,
        kind: targetType,
        project: createdProj,
        procedural: targetType === "procedure",
        usage_count: 0,
        last_used_at: null,
        created_at: nowCreate,
        updated_at: nowCreate,
      });
    }
    showToast("已记住并即时生效");
    await loadMemoryLibrary({ silent: true });
    if (d.id && STATE.memAtlas) {
      const createdLoaded = _maAllItemsFromAtlas(STATE.memAtlas).find((x) => x.id === String(d.id));
      if (createdLoaded) _maUncollapseBucketForItem(createdLoaded);
    }
    _maSyncTodayAfterMutation();
  } finally {
    STATE.maBusyAction = "";
    renderMemory();
  }
}

function _maExpectedVersion(id) {
  return _maAllItemsFromAtlas(STATE.memAtlas).find((item) => item.id === id)?.sha256 || undefined;
}

async function _maSubmitFeedback(id, artifactType, verdict, note) {
  const cleanNote = String(note || "").trim();
  if (verdict === "annotated" && !cleanNote) {
    showToast("请先输入批注内容");
    const inp = document.getElementById("ma_fb_note");
    if (inp && typeof inp.focus === "function") inp.focus();
    return;
  }
  try {
    await _maFetchJson("/api/timeline/memory/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        artifact_type: artifactType,
        target_id: id,
        verdict,
        note: cleanNote,
        expected_sha256: _maExpectedVersion(id),
        apply_action: true,
      }),
    });
  } catch (err) {
    const errBody = err && err.body && typeof err.body === "object" ? err.body : {};
    showToast(_maFormatApiError(errBody.detail || errBody.error || (err && err.detail), "操作失败"));
    return;
  }
  _maClearProvCache();
  if (STATE.maFeedbackOpen) delete STATE.maFeedbackOpen[id];
  const labels = {
    accurate: "已确认准确",
    annotated: "已保存批注",
    over_extrapolated: "已暂停给 AI 参考",
    stale: "已标记过时并移入历史",
    noise: "已归档到历史",
  };
  showToast(labels[verdict] || "已更新");
  await loadMemoryLibrary({ silent: true });
  _maSyncTodayAfterMutation();
}

async function _maWakeItem(id, artifactType) {
  if (!id || STATE.maWakingId) return;
  STATE.maWakingId = id;
  renderMemory();
  try {
    try {
      await _maFetchJson(`/api/memory/${encodeURIComponent(id)}/wake`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ artifact_type: artifactType || _maInferKindFromId(id), target_id: id, expected_sha256: _maExpectedVersion(id) }),
      });
    } catch (err) {
      if (err && (err.status === 404 || err.status === 405)) {
        await _maFetchJson("/api/timeline/memory/restore", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ artifact_type: artifactType || _maInferKindFromId(id), target_id: id }),
        });
      } else {
        throw err;
      }
    }
    _maClearProvCache();
    if (STATE.maHistoryExpandedKey === `${artifactType}:${id}`) {
      STATE.maHistoryExpandedKey = null;
    }
    showToast("已恢复到活跃记忆");
    await loadMemoryLibrary({ silent: true });
    _maSyncTodayAfterMutation();
  } catch (err) {
    const errBody = err && err.body && typeof err.body === "object" ? err.body : {};
    showToast(_maFormatApiError(errBody.detail || errBody.error || (err && err.detail), "恢复失败"));
  } finally {
    STATE.maWakingId = "";
    renderMemory();
  }
}

async function _maRestoreItem(id, artifactType) {
  return _maWakeItem(id, artifactType);
}

async function _maLoadRawFullText(rawId) {
  if (!rawId || STATE.maRedactPreview || STATE.maFullTextLoading[rawId]) return;
  if (!STATE.maFullTextCache || typeof STATE.maFullTextCache !== "object") {
    STATE.maFullTextCache = {};
  }
  const existing = _maLruGet(STATE.maFullTextCache, _maFullTextCacheOrder, rawId);
  if (existing !== undefined) {
    if (!STATE.maExpandedExcerpts) STATE.maExpandedExcerpts = {};
    STATE.maExpandedExcerpts[rawId] = true;
    renderMemory();
    return;
  }
  STATE.maFullTextLoading[rawId] = true;
  renderMemory();
  try {
    const data = await _maFetchJson(`/api/channels/source/event/${encodeURIComponent(rawId)}/full`);
    if (STATE.maRedactPreview) return;
    if (data && typeof data.text === "string") {
      if (!STATE.maFullTextCache || typeof STATE.maFullTextCache !== "object") {
        STATE.maFullTextCache = {};
      }
      _maLruSet(STATE.maFullTextCache, _maFullTextCacheOrder, rawId, data.text);
      if (!STATE.maExpandedExcerpts) STATE.maExpandedExcerpts = {};
      STATE.maExpandedExcerpts[rawId] = true;
    } else {
      showToast("未能读取完整原文");
    }
  } catch (_) {
    showToast("读取完整原文失败");
  } finally {
    delete STATE.maFullTextLoading[rawId];
    renderMemory();
  }
}


function _maCjkLatinSpace(label) {
  return /^[A-Za-z0-9]/.test(String(label || "").trim()) ? " " : "";
}

function _maFmtNum(n) {
  return typeof fmtNum === "function" ? fmtNum(n) : String(Number(n || 0));
}

function _maReviewProposalBtn(key, count) {
  if (STATE.maRedactPreview || STATE.maPrivacy === "agent") return "";
  const label = Number(count || 0) > 0 ? `核对记忆 (${_maFmtNum(count)})` : "核对记忆";
  return `<button type="button" class="mv2-pending-pill"
    data-ma-action="review-proposal" data-kind="memory" data-key="${esc(key)}">${esc(label)}</button>`;
}

function _maProposalNotice(atlas) {
  const proposal = atlas.proposal_review;
  if (!proposal || !proposal.ids?.length || STATE.maRedactPreview || STATE.maPrivacy === "agent") return "";
  return `<aside class="ma-review-notice" aria-label="待核对的记忆">
    <span>${Number(proposal.count)} 条记忆待核对，确认前 Agent 不会使用</span>
    <div>${_maReviewProposalBtn(proposal.ids[0], proposal.count)}</div>
  </aside>`;
}

// A withheld profile is only available to the owner in this dedicated review.
function _maCollectPendingProfiles(atlas, profiles) {
  const items = [];
  if (atlas && atlas.user_profile && atlas.user_profile.needs_review && !STATE.project) {
    items.push({ kind: "self", key: "self", label: "个人画像" });
  }
  Object.entries(profiles || {}).forEach(([key, p]) => {
    if (p && p.needs_review) items.push({ kind: "project", key, label: p.display_name || key });
  });
  return items;
}

function _maReviewNotice(atlas, profiles) {
  if (STATE.maRedactPreview || STATE.maPrivacy === "agent") return "";
  const items = _maCollectPendingProfiles(atlas, profiles);
  if (!items.length) return "";
  return `<aside class="ma-review-notice" aria-label="待复核档案">
    <span>原文有更新，${items.length} 份档案已暂停给 Agent 使用</span>
    <div>${items.map((item) => {
      const sp = _maCjkLatinSpace(item.label);
      const txt = `复核${sp}${item.label}`;
      return `<button type="button" class="mv2-pending-pill"
        data-ma-action="review-profile" data-kind="${item.kind}" data-key="${esc(item.key)}"
        title="${esc(txt)}">${esc(txt)}</button>`;
    }).join("")}</div>
  </aside>`;
}

// Single-row compact pending review strip (replaces stacked dual full-width banners · REC-256)
function _maRenderPendingReviewStrip(atlas, profiles) {
  if (!atlas || STATE.maRedactPreview || STATE.maPrivacy === "agent") return "";
  const proposal = atlas.proposal_review;
  const hasProposal = Boolean(proposal && proposal.ids && proposal.ids.length);
  const pendingProfiles = _maCollectPendingProfiles(atlas, profiles);
  if (!hasProposal && !pendingProfiles.length) return "";
  const summaryParts = [];
  if (hasProposal) summaryParts.push(`${_maFmtNum(Number(proposal.count || proposal.ids.length))} 条待核对记忆`);
  if (pendingProfiles.length) summaryParts.push(`${_maFmtNum(pendingProfiles.length)} 份待复核档案`);
  return `
    <div class="mv2-pending-wrap">
      <div class="mv2-pending-strip" role="region" aria-label="待核对与复核事项">
        <span class="mv2-pending-lead">
          <span class="mv2-pending-dot" aria-hidden="true"></span>
          <span>待确认：${esc(summaryParts.join(" · "))}</span>
          <span class="mv2-pending-hint">确认前暂不提供给 Agent</span>
        </span>
        <div class="mv2-pending-acts">
          ${hasProposal ? _maReviewProposalBtn(proposal.ids[0], proposal.count) : ""}
          ${pendingProfiles.map((item) => {
            const sp = _maCjkLatinSpace(item.label);
            const txt = `复核${sp}${item.label}`;
            return `<button type="button" class="mv2-pending-pill"
              data-ma-action="review-profile" data-kind="${esc(item.kind)}" data-key="${esc(item.key)}"
              title="${esc(txt)}">${esc(txt)}</button>`;
          }).join("")}
        </div>
      </div>
    </div>
  `;
}

async function _maOpenProfileReview(btn, nextKey) {
  if (STATE.maRedactPreview || STATE.maPrivacy === "agent") return;
  const kind = btn.dataset.kind;
  const key = nextKey || btn.dataset.key;
  const proposal = kind === "memory";
  const queue = proposal ? STATE.memAtlas?.proposal_review?.ids || [] : [];
  const pos = queue.indexOf(key);
  const browse = queue.length > 1 && pos >= 0;
  const subject = proposal ? "记忆" : (kind === "self" ? "个人画像" : "项目档案");
  const url = proposal ? "/api/memory/proposal-review" : "/api/memory/profile-review";
  const modal = document.createElement("dialog");
  modal.className = "ma-review-dialog";
  modal.setAttribute("aria-labelledby", "ma-review-title");
  modal.innerHTML = `<form>
    <header>
      <h2 id="ma-review-title">复核${subject}${browse ? ` · ${pos + 1}/${queue.length}` : ""}</h2>
      <div class="ma-review-head-actions">
        ${browse ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-next>下一条</button>` : ""}
        <button type="button" class="md-btn md-btn--text ma-review-close-btn" data-close aria-label="关闭">${_MA_SVG.closeX}</button>
      </div>
    </header>
    <div class="ma-review-content" aria-live="polite">正在核对最新原文…</div>
    <div class="ma-review-consent" hidden></div>
    <div class="ma-review-error" role="alert"></div>
    <footer>
      ${proposal ? `<button type="button" class="md-btn md-btn--text md-btn--danger" data-discard hidden>放弃建议</button>` : ""}
      <button type="button" class="md-btn md-btn--text ma-review-later-btn" data-close>稍后处理</button>
      <button type="submit" class="md-btn md-btn--filled" disabled hidden>保存并允许 Agent 读取</button>
    </footer>
  </form>`;
  const form = modal.querySelector("form");
  const area = modal.querySelector(".ma-review-content");
  const consentBox = modal.querySelector(".ma-review-consent");
  const error = modal.querySelector(".ma-review-error");
  const send = modal.querySelector('[type="submit"]');
  const discard = modal.querySelector("[data-discard]");
  const cancel = modal.querySelectorAll("[data-close]");
  let saving = false;
  const next = modal.querySelector("[data-next]");
  if (next) next.addEventListener("click", () => {
    if (saving || next.disabled) return;
    modal.close();
    _maOpenProfileReview(btn, queue[(pos + 1) % queue.length]);
  });
  cancel.forEach((el) => el.addEventListener("click", () => { if (!saving) modal.close(); }));
  modal.addEventListener("cancel", (e) => { if (saving) e.preventDefault(); });
  modal.addEventListener("keydown", (e) => e.stopPropagation());
  modal.addEventListener("close", () => {
    modal.remove();
    if (btn.isConnected) btn.focus();
  }, { once: true });
  document.body.appendChild(modal);
  modal.showModal();
  try {
    let data = null;
    let responseOk = true;
    let responseStatus = 200;
    try {
      data = await _maFetchJson(url + "?" + new URLSearchParams(proposal ? { key } : { kind, key }), { cache: "no-store" });
    } catch (err) {
      if (!err || !err.status) throw err;
      responseOk = false;
      responseStatus = Number(err.status || 0);
      data = (err.body && typeof err.body === "object")
        ? err.body
        : { detail: err.detail || "" };
    }
    if (!modal.open) return;
    const safeData = (data && typeof data === "object") ? data : {};
    const missing = proposal && safeData.reason === "missing";
    const changed = missing || (proposal && safeData.reason === "changed");
    const dropLabel = changed ? "移除旧记忆" : "放弃建议";
    if (proposal && responseOk && safeData.fingerprint) {
      discard.textContent = dropLabel;
      discard.hidden = false;
      discard.addEventListener("click", async () => {
        if (saving) return;
        if (discard.dataset.ready !== "yes") {
          discard.dataset.ready = "yes";
          discard.textContent = changed ? "确认移除旧记忆" : "确认放弃，保留原文";
          return;
        }
        saving = true;
        Array.from(form.elements).forEach((el) => { el.disabled = true; });
        try {
          await _maFetchJson(url, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key, confirmed: false, dismiss: true, fingerprint: safeData.fingerprint }),
          });
          modal.close();
          showToast(changed ? "已移除旧记忆。" : "已放弃建议，原文仍保留。");
          await loadMemoryLibrary({ silent: true });
          _maSyncTodayAfterMutation();
        } catch (err) {
          modal.close();
          if (err && err.status > 0) {
            showToast("记忆已更新，请重新核对。");
            await loadMemoryLibrary({ silent: true });
          } else {
            showToast("操作结果未确认，请重新打开记忆库查看。");
          }
        }
      });
    }
    if (!responseOk || !safeData.can_confirm) {
      area.textContent = safeData.message || safeData.detail || (
        responseStatus >= 500
          ? "未能加载当前原文，稍后可重新打开核对。"
          : "档案已更新，请关闭后重新核对。"
      );
      if (responseStatus === 409) loadMemoryLibrary({ silent: true });
      return;
    }
    data = safeData;
    area.innerHTML = `
      <p class="ma-review-help">${proposal
        ? (changed
          ? "原文有更正，这条记忆已暂停使用。请按最新原文修改，或移除原来的记忆。"
          : "这是一条待确认的推测。请对照原文修改，或放弃这条建议。")
        : "对照原文修改档案。确认后，自动整理会保留你保存的版本。"}</p>
      ${proposal && (data.relative_dates?.length || data.project_mismatch) ? `
        <aside class="ma-review-advice" aria-label="核对提示">
          ${data.relative_dates?.length ? `<p>建议里有“${esc(data.relative_dates.join("”“"))}”。请对照原文时间，必要时改成具体日期。</p>` : ""}
          ${data.project_mismatch ? "<p>建议与原文的项目不同，请核对这条记忆在哪个项目生效。</p>" : ""}
        </aside>` : ""}
      <div class="ma-review-compare">
      <section class="ma-review-evidence"><h3>当前原文摘录</h3>
      ${data.evidence.map((ev) => `<blockquote>
        <div>${esc([_maSourceLabel(ev.source), _maActorLabel(ev.actor),
          new Date(ev.time).toLocaleString("zh-CN"), proposal && ev.project].filter(Boolean).join(" · "))}</div>
        <p>${esc(ev.text)}</p>
      </blockquote>`).join("")}
      </section>
      <section><h3>${subject}${kind === "project" ? ` · ${esc(key)}` : ""}</h3>
      ${proposal && data.project_choices?.length ? `
        <label class="ma-review-field">
          <span>生效项目</span>
          <select data-review-project>${data.project_choices.map((project) =>
            `<option value="${esc(project)}"${project === data.project ? " selected" : ""}>${esc(project)}</option>`
          ).join("")}</select>
        </label>` : (proposal ? `<p>生效范围 · ${data.scope === "ephemeral" ? "临时" : (data.project ? esc(data.project) : "全局")}</p>` : "")}
      ${data.parent ? `<p>所属项目 · ${esc(data.parent)}</p>` : ""}
      ${data.fields.map((v) => `<label class="ma-review-field">
        <span>${esc(v.label)}</span><textarea rows="${Math.min(6, Math.max(2, Math.ceil(v.value.length / 32)))}"
          spellcheck="false">${esc(v.value)}</textarea>
      </label>`).join("")}
      </section>
      </div>`;
    consentBox.innerHTML = `<label class="ma-review-agree"><input type="checkbox" required>
        <span>我已核对，允许已连接的 Agent 读取以上${proposal ? "记忆" : "档案"}</span></label>`;
    consentBox.hidden = false;
    modal.classList.add("ma-review-open");
    const consent = consentBox.querySelector('input[type="checkbox"]');
    send.hidden = false;
    consent.addEventListener("change", () => { send.disabled = !consent.checked; });
    area.addEventListener("input", (evt) => {
      if (discard) {
        delete discard.dataset.ready;
        discard.textContent = dropLabel;
      }
      if (evt.target === consent) return;
      if (next) {
        next.disabled = true;
        next.title = "内容已修改，请先保存或关闭核对窗口";
      }
      consent.checked = false;
      send.disabled = true;
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!consent.checked || saving || send.disabled) return;
      saving = true;
      send.disabled = true;
      const values = [...area.querySelectorAll("textarea")].map((el) => el.value);
      const selection = area.querySelector("[data-review-project]");
      const target = selection ? { project: selection.value } : {};
      Array.from(form.elements).forEach((el) => { el.disabled = true; });
      error.textContent = "";
      try {
        await _maFetchJson(url, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ...(proposal ? target : { kind }), key, confirmed: true, fingerprint: data.fingerprint, values }),
        });
        modal.close();
        showToast(proposal ? "记忆已确认，Agent 可以读取。" : "档案已保存，Agent 可以读取更新后的版本。");
        await loadMemoryLibrary({ silent: true });
        _maSyncTodayAfterMutation();
      } catch (err) {
        if (err && typeof err.status === "number" && err.status > 0) {
          const result = (err.body && typeof err.body === "object") ? err.body : {};
          const detailStr = typeof result.detail === "string"
            ? result.detail
            : (typeof err.detail === "string" && err.detail ? err.detail : "");
          if (err.status === 403 || err.status === 409) {
            modal.classList.remove("ma-review-open");
            area.textContent = detailStr || "原文已变化，请重新核对。";
            consentBox.hidden = true;
            consentBox.innerHTML = "";
            send.hidden = true;
            if (discard) discard.hidden = true;
            loadMemoryLibrary({ silent: true });
          } else if (err.status >= 500) {
            error.textContent = detailStr || "服务暂时不可用，请稍后重试。";
          } else {
            error.textContent = detailStr || "请检查各项内容。";
          }
        } else {
          error.textContent = "保存结果未确认，请重新打开核对。";
        }
      } finally {
        saving = false;
        Array.from(form.elements).forEach((el) => { el.disabled = false; });
        if (next && next.title) next.disabled = true;
        consent.checked = false;
        send.disabled = true;
      }
    });
  } catch (_) {
    area.textContent = "未能加载当前原文，稍后可重新打开核对。";
  }
}

function _maReviewLegacyNotes(trigger) {
  if (document.getElementById("maLegacyNotes") || !STATE.maMdOnly || STATE.maMdOffline) return;
  const english = _maIsEnglishUi();
  const lang = (zh, en) => english ? en : zh;
  if (_maMdDirty() || STATE.maMdEditing || STATE.maMdShowCreate) {
    showToast(lang("请先保存或取消当前编辑。", "Finish your edit before reviewing older notes."));
    return;
  }
  const dialog = document.createElement("dialog");
  dialog.id = "maLegacyNotes";
  dialog.className = "ma-review-dialog ma-migration";
  dialog.setAttribute("aria-labelledby", "maLegacyTitle");
  dialog.innerHTML = `<form>
    <header><h2 id="maLegacyTitle">${lang("核对旧版手记", "Review earlier notes")}</h2>
      <button type="button" class="md-btn md-btn--text md-btn--compact" data-close autofocus>${lang("关闭", "Close")}</button>
    </header>
    <div class="ma-review-content">
      <p tabindex="-1" role="status" aria-live="polite"></p>
      <div data-note hidden>
        <h3 dir="auto"></h3><div class="ma-review-help" data-meta></div>
        <blockquote><p dir="auto" data-body></p></blockquote>
        <p class="ma-review-help">${lang("旧版中未存入 Markdown 和曾被手动移除的手记都可能出现在这里。只保存你仍希望助手使用的内容。", "These notes may have been left out of Markdown or removed on purpose. Save only what you still want connected agents to use.")}</p>
        <fieldset><legend>${lang("如何处理这条原文", "What should happen to this note?")}</legend>
          <label><input type="radio" name="decision" value="save"> ${lang("存为 Markdown 记忆，供已连接的助手检索", "Save as Markdown for connected agents")}</label>
          <label><input type="radio" name="decision" value="dismiss"> ${lang("保留原文，以后不再提示这条手记", "Keep the original and stop suggesting this note")}</label>
        </fieldset>
      </div>
    </div>
    <footer>
      <button type="button" class="md-btn md-btn--text md-btn--compact" data-prev hidden>${lang("上一条", "Previous")}</button>
      <button type="button" class="md-btn md-btn--text md-btn--compact" data-next hidden>${lang("下一条", "Next")}</button>
      <button type="submit" class="md-btn md-btn--filled md-btn--compact" disabled>${lang("确认", "Confirm")}</button>
    </footer>
  </form>`;
  const one = q => dialog.querySelector(q);
  const status = one("[role=status]");
  const pane = one("[data-note]");
  const submit = one("[type=submit]");
  const prev = one("[data-prev]");
  const next = one("[data-next]");
  const close = one("[data-close]");
  const confirmLabel = submit.textContent;
  let offset = 0, items = [], at = 0, more = false, busy = false, changed = false, done = false;
  const previousPages = [];
  const detach = () => {
    if (!dialog.isConnected) return;
    items = [];
    dialog.remove();
    if (trigger?.isConnected) trigger.focus({preventScroll:true});
    if (changed && !busy) _maLoadMdIndex();
  };
  const finish = () => {
    if (busy && !STATE.maMdOffline) return;
    dialog.close();
    detach();
  };
  const post = async (path, payload = {}) => {
    const response = await _maMdRequest("/api/v2/md-memory/legacy-notes/" + path, {
      method:"POST", cache:"no-store", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload),
    });
    if (!response?.res.ok || !dialog.isConnected) throw new Error();
    return response.data;
  };
  const reset = text => {
    status.textContent = text;
    status.focus({preventScroll:true});
    one(".ma-review-content").scrollTop = 0;
    pane.hidden = prev.hidden = next.hidden = true;
    one("form").reset();
    one("h3").textContent = one("[data-meta]").textContent = one("[data-body]").textContent = "";
    submit.disabled = true;
    submit.textContent = confirmLabel;
  };
  const show = () => {
    const note = items[at];
    const kinds = {preference:"偏好", workflow:"工作流", decision:"决策", fact:"事实", commitment:"承诺"};
    const date = ms => new Date(ms).toLocaleDateString(english ? "en" : "zh-CN");
    reset(lang("原始手记 · 第 " + (offset+at+1) + " 条", "Original note " + (offset+at+1)));
    one("h3").textContent = note.title;
    one("[data-meta]").textContent = [
      date(note.created_at), english ? note.kind : (kinds[note.kind] || "记忆"),
      note.project || lang("通用", "Global"),
      note.expires_at ? lang("有效至 ", "Expires ") + date(note.expires_at) : "",
      ...(note.tags || []).map(tag => "#" + tag),
    ].filter(Boolean).join(" · ");
    one("[data-body]").textContent = note.body;
    pane.hidden = false;
    prev.hidden = at + offset === 0;
    next.hidden = at === items.length - 1 && !more;
  };
  const message = (text, label) => {
    items = [];
    reset(text);
    submit.textContent = label;
    submit.disabled = false;
  };
  const load = async (start, goBack = false) => {
    items = [];
    if (!start) previousPages.length = 0;
    reset(lang("正在核对来源与权限…", "Checking sources and access…"));
    try {
      const data = await post("preview?offset=" + start);
      if (!dialog.isConnected) return;
      if (!Array.isArray(data.items)) throw new Error();
      if (!data.items.length && start) return load(0);
      if (!data.items.length) {
        done = true;
        changed = true;
        message(lang("没有符合条件的手记。受限、已撤回或无法核对的记录不会列出。", "No eligible notes. Restricted, withdrawn or unverifiable records are excluded."), lang("完成", "Done"));
        return;
      }
      items = data.items;
      more = data.more === true;
      offset = start;
      at = goBack ? items.length-1 : 0;
      show();
    } catch (_) {
      if (dialog.isConnected) message(lang("暂时无法核对，请确认记忆文件夹在线。", "Check that your memory folder is available."), lang("重试", "Retry"));
    }
  };
  dialog.addEventListener("cancel", ev => { ev.preventDefault(); finish(); });
  // The browser can force a native close on a repeated Escape during a write.
  dialog.addEventListener("close", detach);
  close.addEventListener("click", finish);
  prev.addEventListener("click", () => {
    if (at > 0) { at--; show(); } else load(previousPages.pop() || 0, true);
  });
  next.addEventListener("click", () => {
    if (at+1 < items.length) { at++; show(); }
    else {
      previousPages.push(offset);
      load(offset+items.length);
    }
  });
  one("fieldset").addEventListener("change", () => {
    submit.disabled = false;
    submit.textContent = one("input:checked")?.value === "save"
      ? lang("确认保存", "Save note") : lang("确认不再提示", "Dismiss note");
  });
  one("form").addEventListener("submit", async ev => {
    ev.preventDefault();
    if (busy || submit.disabled) return;
    if (!items.length) {
      if (done) finish();
      else load(0);
      return;
    }
    const selected = one("input:checked")?.value;
    if (!selected || !items[at]) return;
    const id = items[at].preview_id;
    busy = close.disabled = true;
    items = [];
    reset(lang("正在复核这条原文…", "Rechecking the original…"));
    try {
      const response = await post("confirm", {action:selected, preview_id:id, confirm:true});
      if (!response.ok || response.saved !== (selected === "save")) throw new Error();
      changed = true;
      message(response.saved
        ? lang("已存为 Markdown 记忆，原文仍可回查。", "Saved as Markdown with a link to the original.")
        : lang("不再提示这条手记，原文未修改。", "Dismissed. The original is unchanged."),
        lang("继续核对", "Review more"));
    } catch (_) {
      changed = true;
      message(lang("未能确认结果。原文、权限或目录可能已变化，请重新核对。", "Could not confirm the result. Check the note, access and folder again."), lang("重新核对", "Review again"));
    } finally {
      busy = close.disabled = false;
      if (!dialog.isConnected) _maLoadMdIndex();
    }
  });
  document.body.appendChild(dialog);
  dialog.showModal();
  load(0);
}

function _maOpenMigration(trigger) {
  if (document.getElementById("maMigration") || STATE.maMdOnly) return;
  if (STATE.maShowCompose || STATE.maEditingId || STATE.maFbNoteDraft?.trim() || _maMdDirty()) {
    showToast("请先保存或取消当前编辑，再预览迁移。");
    return;
  }
  const dialog = document.createElement("dialog");
  dialog.id = "maMigration";
  dialog.className = "ma-review-dialog ma-migration";
  dialog.setAttribute("aria-labelledby", "maMigrationTitle");
  dialog.setAttribute("aria-describedby", "maMigrationStatus");
  dialog.innerHTML = `<form>
    <header><h2 id="maMigrationTitle">迁移到 Markdown</h2></header>
    <div class="ma-review-content">
      <p id="maMigrationStatus" role="status" aria-live="polite" tabindex="-1"></p>
      <div data-plan></div>
    </div>
    <div class="ma-review-consent" hidden>
      <label class="ma-review-agree"><input type="checkbox"><span></span></label>
    </div>
    <footer>
      <button type="button" class="md-btn md-btn--text" data-cancel autofocus>暂不迁移</button>
      <button type="submit" class="md-btn md-btn--filled" hidden>确认迁移</button>
    </footer>
  </form>`;
  const one = sel => dialog.querySelector(sel);
  const status = one("[role=status]");
  const plan = one("[data-plan]");
  const consent = one(".ma-review-consent");
  const check = one("input");
  const cancel = one("[data-cancel]");
  const submit = one("[type=submit]");
  const post = async (action, payload) => {
    const data = await _maFetchJson(`/api/v2/md-memory/migration/${action}`, {
      maxRetries: 0, method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload || {}),
    }).catch(error => { throw new Error(error?.body?.detail?.code || "unknown"); });
    if (data?.ok !== true) throw new Error(data?.detail?.code || "unknown");
    return data;
  };
  let phase = "preview";
  let preview = null;
  const revoke = data => {
    if (data?.preview_id) post("cancel", {preview_id:data.preview_id}).catch(() => {});
  };
  const detach = () => {
    if (!dialog.isConnected) return;
    revoke(preview);
    preview = null;
    dialog.remove();
    if (trigger?.isConnected) trigger.focus({preventScroll:true});
    else document.querySelector("#tab-memory [data-ma-action=md-open-create]")?.focus({preventScroll:true});
  };
  const close = () => {
    if (phase === "saving") return;
    dialog.close();
    detach();
  };
  const fail = (code, confirming) => {
    if (!dialog.isConnected) return;
    // Another window may have completed the migration while this preview was open.
    if (code === "memory_unavailable" || code === "already_enabled") {
      phase = "done";
      close();
      _maMdSuspend({ reason: code });
      return _maRetryMdLibrary();
    }
    const messages = {
      busy:"正在整理或保存其他修改。请稍后重新预览。",
      preview_changed:"预览后旧记忆或来源已变化。请重新预览，核对最新数量。",
      preview_expired:"预览已失效。请重新预览，再确认迁移。",
      database_unavailable:"无法读取旧记忆。请确认本机资料目录可用后重试。",
      folder_conflict:"memory 文件夹已有其他资料或链接。为避免覆盖，请先备份并核对目录，再重新预览。",
      ambiguous_records:"旧记录中有重复标识或项目归属冲突。请先核对并修正旧记忆。",
      storage_unavailable:"无法写入文件。请检查磁盘空间与目录权限后重新预览。",
      verification_failed:"内容或来源未通过校验。请核对旧记忆的原文和项目归属后再试。",
      empty_library:"旧库里没有需要迁移的记忆。请刷新页面。",
    };
    const unknown = !Object.hasOwn(messages, code);
    phase = confirming && unknown ? "reload" : "retry";
    status.textContent = unknown
      ? (confirming ? "连接中断，暂时无法确认结果。请重新加载记忆，核对当前状态。" : "无法预览。请检查连接后重试。")
      : messages[code];
    plan.replaceChildren();
    consent.hidden = true;
    cancel.disabled = false;
    cancel.textContent = "关闭";
    submit.hidden = submit.disabled = false;
    submit.textContent = phase === "reload" ? "重新加载" : "重新预览";
    status.focus();
  };
  async function inspect() {
    phase = "preview";
    status.textContent = "正在核对旧记忆及其来源，尚未写入文件。";
    submit.hidden = true;
    cancel.textContent = "暂不迁移";
    check.checked = false;
    try {
      const data = await post("preview");
      if (!dialog.isConnected) return revoke(data);
      const n = data.counts;
      if (!/^[a-zA-Z0-9_-]{32}$/.test(data.preview_id) || !n || !Object.values(n).every(v => Number.isSafeInteger(v) && v >= 0)
          || n.cards + n.left_in_place !== n.source_rows) throw new Error("unknown");
      const rows = [
        ["记忆", n.global_memories + n.project_memories],
        ["决策", n.global_decisions + n.project_decisions],
        ["个人与项目档案", n.user_profile + n.projects],
        ["待核对", n.pending_review_memories + n.pending_review_decisions],
        ["历史归档", n.archived_decisions],
      ];
      if (rows.reduce((sum, row) => sum + row[1], 0) !== n.cards) throw new Error("unknown");
      preview = data;
      phase = "ready";
      status.textContent = n.cards
        ? `旧库共 ${fmtNum(n.source_rows)} 条记录，可迁移为 ${fmtNum(n.cards)} 张 Markdown 卡片。`
        : "旧库没有符合条件的记录。继续将创建空的 Markdown 记忆库。";
      plan.innerHTML = `<dl class="ma-migration-counts">${rows.map(([label, count]) =>
        `<div><dt>${label}</dt><dd>${fmtNum(count)}</dd></div>`).join("")}</dl>
        ${n.left_in_place ? `<div class="ma-review-advice">${fmtNum(n.left_in_place)} 条记录只留在旧库，包括受限、失效或缺少可用来源的记录。迁移后，记忆页不再显示这些记录。</div>` : ""}
        <p class="ma-review-help">原 SQLite 数据库会保留。新文件保存在本机 memory 文件夹，可用 Finder 或 Obsidian 打开。这里不提供切回旧版的操作。</p>`;
      one(".ma-review-agree span").textContent = n.cards
        ? "我确认迁移，以后新增、编辑和整理的记忆只写入 Markdown。"
        : "我确认从空库开始，旧记录保留在原数据库。";
      consent.hidden = false;
      submit.textContent = n.cards ? "确认迁移" : "创建空库";
      submit.hidden = false;
      submit.disabled = true;
      check.focus({preventScroll:true});
    } catch (err) { fail(err.message, false); }
  }
  check.addEventListener("change", () => { submit.disabled = !check.checked; });
  dialog.addEventListener("cancel", ev => { ev.preventDefault(); close(); });
  dialog.addEventListener("close", detach);
  cancel.addEventListener("click", close);
  one("form").addEventListener("submit", async ev => {
    ev.preventDefault();
    if (phase === "retry") return inspect();
    if (phase === "reload") {
      close();
      return loadMemoryLibrary({reprobeMd:true});
    }
    if (phase === "done") return close();
    if (phase !== "ready" || !preview || !check.checked) return;
    phase = "saving";
    const accepted = preview;
    preview = null;
    cancel.disabled = submit.disabled = true;
    consent.hidden = true;
    status.textContent = "正在生成文件并校验原文。请保持工作台打开。";
    status.focus();
    submit.textContent = "正在迁移…";
    try {
      const data = await post("confirm", {preview_id:accepted.preview_id, confirm:true, allow_empty:!accepted.counts.cards});
      if (data.enabled !== true || data.counts?.cards !== accepted.counts.cards) throw new Error("unknown");
    } catch (err) {
      if (!dialog.isConnected) return loadMemoryLibrary({reprobeMd:true});
      fail(err.message, true);
      return;
    }
    Object.assign(STATE, {
      maMdOnly:true, maMigrationAvailable:false, maMdProbeDisabled:false, maMdIndex:null,
      maMdSelectedPath:"MEMORY.md", maMdCardDetail:null, maMdFilterStatus:"all", maQuery:"",
      maLens:"markdown", memAtlas:null, memLibrary:null, maProvenanceCache:{},
    });
    phase = "done";
    one("h2").textContent = "已切换到 Markdown";
    status.textContent = `已校验并写入 ${fmtNum(accepted.counts.cards)} 张卡片。旧数据库已保留。`;
    plan.replaceChildren();
    cancel.hidden = true;
    submit.disabled = false;
    submit.textContent = "查看记忆";
    submit.focus();
    await loadMemoryLibrary({reprobeMd:true});
  });
  document.body.append(dialog);
  dialog.showModal();
  inspect();
}

// Map the browser's text caret back into the original Markdown. Walk in reading
// order so repeated labels work, without serializing or editing the rendered DOM.
function _maMdClickOffset(ev, surface, source, title) {
  const raw = String(source || "").replace(/\r\n?/g, "\n");
  const isTitle = surface.classList.contains("mdm-doc-title");
  const shown = isTitle ? raw : _maStripDuplicateLeadingH1(raw, title);
  let offset = raw.length - shown.length;
  if (!ev.detail) return offset;
  const caret = document.caretPositionFromPoint?.(ev.clientX, ev.clientY);
  const range = caret ? null : document.caretRangeFromPoint?.(ev.clientX, ev.clientY);
  const target = caret?.offsetNode || range?.startContainer;
  if (target?.nodeType !== Node.TEXT_NODE || !surface.contains(target)) return offset;
  const walker = document.createTreeWalker(surface, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.parentElement === surface || node.parentElement.closest(".md-code-head, .md-empty")) continue;
    const start = raw.indexOf(node.data, offset);
    if (start < 0) {
      if (node === target) return offset;
      continue;
    }
    if (node === target) return start + (caret?.offset ?? range.startOffset);
    offset = start + node.length;
    // Hidden link destinations may contain the same words as the next paragraph.
    if (node.parentElement.closest("a, .md-blocked-link") && raw.startsWith("](", offset)) {
      const suffix = raw.slice(offset, offset + 1027).match(/^\]\((?:[^()\n]|\([^()\n]*\))*\)/);
      if (suffix) offset += suffix[0].length;
    }
  }
  return offset;
}

function _maStartMdEdit(ev, surface) {
  const card = STATE.maMdCardDetail?.card;
  if (!card || card.rel_path !== STATE.maMdSelectedPath || _maMdBindingMissing(card)
      || STATE.maMdConfirmDeletePath || STATE.maMdBusy || STATE.maMdOffline) return;
  if (ev.target.closest("a, button, summary, input, select, textarea, [data-md-action]")
      || ev.shiftKey || ev.ctrlKey || ev.altKey || ev.metaKey
      || (ev.detail && window.getSelection()?.isCollapsed === false)) return;
  const draft = STATE.maMdEditing && STATE.maMdEditDraft ? STATE.maMdEditDraft : card;
  const isTitle = surface.classList.contains("mdm-doc-title");
  const offset = _maMdClickOffset(ev, surface, isTitle ? draft.title : draft.body, draft.title);
  STATE.maMdEditing = true;
  STATE.maMdReadMode = "rendered";
  STATE.maMdEditTab = "edit";
  renderMemory();
  const field = document.getElementById(isTitle ? "ma_md_ed_title" : "ma_md_ed_body");
  if (field) {
    field.setSelectionRange(offset, offset);
    field.focus();
  }
}

function _maBindEvents(host) {
  if (!host || host.dataset.maBound === "1") return;
  host.dataset.maBound = "1";
  window.addEventListener("focus", _maCheckMdOnFocus);
  window.addEventListener("beforeunload", (ev) => {
    if (!host.isConnected || !_maMdDirty()) return;
    ev.preventDefault();
    ev.returnValue = "";
  });
  host.addEventListener("focusout", (ev) => {
    const extra = ev.target.closest?.(".mdm-extra[open]");
    if (extra && ev.relatedTarget && !extra.contains(ev.relatedTarget)) extra.open = false;
  });

  host.addEventListener("click", (ev) => {
    const menu = host.querySelector(".mdm-extra[open]");
    if (menu && !menu.contains(ev.target)) menu.open = false;
    const btn = ev.target && ev.target.closest ? ev.target.closest("[data-ma-action]") : null;
    if (!btn) {
      if (
        (STATE.maFilterPopoverOpen || STATE.maMoreMenuOpen || STATE.maGraphEdgePopOpen || STATE.maProjectPopOpen)
        && !(ev.target && ev.target.closest && ev.target.closest(".pop-wrap"))
      ) {
        STATE.maFilterPopoverOpen = false;
        STATE.maMoreMenuOpen = false;
        STATE.maGraphEdgePopOpen = false;
        STATE.maProjectPopOpen = false;
        renderMemory();
      }
      return;
    }
    const act = btn.dataset.maAction || "";
    if (act === "memory-review") {
      const menu = btn.closest("details");
      if (menu) menu.open = false;
      switchTab("memory-review");
      return;
    }
    if (STATE.maMdOffline) {
      if (act === "md-retry-library") _maRetryMdLibrary();
      if (act === "md-discard-held") _maRetryMdLibrary(true);
      if (act === "md-copy-location") _maCopyOfflineText("path", btn);
      if (act === "md-backup-draft") _maCopyOfflineText("draft", btn);
      return;
    }
    const extra = btn.closest(".mdm-extra");
    if (extra) extra.open = false;
    if (act === "md-preview-migration") {
      _maOpenMigration(btn);
      return;
    }
    if (act === "md-toggle-files") {
      STATE.maMdBrowsing = !STATE.maMdBrowsing;
      renderMemory();
      host.querySelector(STATE.maMdBrowsing ? ".mdm-item.on, .mdm-list button" : ".mdm-browse")?.focus({preventScroll:true});
      return;
    }
    if (act === "md-expand-evidence") {
      const detail = STATE.maMdCardDetail;
      if (!detail?.card || !btn.dataset.rawId || btn.disabled) return;
      btn.disabled = true;
      btn.textContent = "正在读取…";
      const params = new URLSearchParams({
        path: detail.card.rel_path, expected_sha256: detail.card.sha256, expand_evidence: btn.dataset.rawId,
      });
      _maMdRequest(`/api/v2/md-memory/card?${params}`).then(result => {
        if (!result) return;
        if (!result.res.ok) throw new Error();
        const refreshed = result.data;
        if (STATE.maMdCardDetail !== detail || STATE.maMdSelectedPath !== detail.card.rel_path) return;
        STATE.maMdCardDetail = refreshed;
        renderMemory();
      }).catch(() => {
        if (STATE.maMdCardDetail === detail) {
          btn.disabled = false;
          btn.textContent = "重新读取";
          showToast("依据或文件有变动，请刷新后再核对。");
        }
      });
      return;
    }
    if (act === "md-copy-draft") {
      _maCaptureMdEditDraft();
      const draft = STATE.maMdEditDraft || {};
      const text = [draft.title, draft.body].filter(Boolean).join("\n\n");
      if (text && navigator.clipboard) {
        navigator.clipboard.writeText(text).then(
          () => showToast("草稿已复制"),
          () => showToast("请选中草稿，手动复制"),
        );
      }
      return;
    }
    if (["md-select-file", "md-open-create", "md-toggle-pending-filter", "md-reload-card",
         "md-cancel-edit", "md-cancel-create"].includes(act) && _maMdDirty()
         && typeof window.confirm === "function"
         && !window.confirm("离开会丢弃还没保存的内容。确定放弃草稿吗？")) return;
    if (STATE.maMdBusy && ["md-submit-create", "md-save-edit", "md-delete-card",
        "md-archive-card", "md-approve-card", "md-restore-card", "md-start-edit"].includes(act)) return;

    if (act === "review-profile" || act === "review-proposal") {
      _maOpenProfileReview(btn);
      return;
    }
    if (act === "set-lens") {
      const nextLens = btn.dataset.value || "about";
      if (nextLens === "knowledge") {
        if (typeof switchTab === "function") switchTab("knowledge");
        return;
      }
      const prevLens = STATE.maLens;
      STATE.maLens = nextLens;
      STATE.maLensExplicit = true;
      STATE.maViewMode = "tree";
      STATE.maShowCompose = false;
      STATE.maEditingId = null;
      STATE.maReverseRawId = null;
      STATE.maSelectedEpisodeNode = null;
      STATE.maSelectedProfileKey = null;
      STATE.maMoreMenuOpen = false;
      STATE.maProjectPopOpen = false;
      STATE.maFilterPopoverOpen = false;
      STATE.maExplicitSelection = false;
      STATE.maSelectedKey = null;
      const clearedSidebarProj = nextLens !== "projects" ? _maClearSidebarProjectFilter() : false;
      _maSyncFocusHash();
      if (nextLens === "markdown") {
        renderMemory();
        _maLoadMdIndex();
      } else if (clearedSidebarProj || (nextLens === "history" && prevLens !== "history")) {
        renderMemory();
        loadMemoryLibrary({ silent: true });
      } else {
        renderMemory();
        if (STATE.maSelectedKey && !STATE.maSelectedProfileKey && nextLens !== "history") {
          const [sk, sid] = STATE.maSelectedKey.split(":");
          if (sk && sid && !STATE.maProvenanceCache[_maProvCacheKey(sk, sid)]) {
            loadMemoryProvenance(sk, sid);
          }
        }
      }
    } else if (act === "select-project") {
      const slug = btn.dataset.project || "";
      if (slug) {
        STATE.maActiveProject = slug;
        STATE.maLens = "projects";
        STATE.maLensExplicit = true;
        STATE.maProjectPopOpen = false;
        STATE.maShowCompose = false;
        STATE.maEditingId = null;
        STATE.maReverseRawId = null;
        STATE.maSelectedProfileKey = null;
        STATE.maExplicitSelection = false;
        STATE.maSelectedKey = null;
        const clearedSidebarProj = (STATE.project && STATE.project !== slug) ? _maClearSidebarProjectFilter() : false;
        if (clearedSidebarProj) {
          renderMemory();
          loadMemoryLibrary({ silent: true });
        } else {
          renderMemory();
          if (STATE.maSelectedKey) {
            const [sk, sid] = STATE.maSelectedKey.split(":");
            if (sk && sid) loadMemoryProvenance(sk, sid);
          }
        }
      }
    } else if (act === "project-profiles") {
      switchTab("profiles");
    } else if (act === "clear-sidebar-project") {
      if (typeof selectSidebarProject === "function") {
        selectSidebarProject("");
      } else {
        _maClearSidebarProjectFilter();
        loadMemoryLibrary({ silent: true });
      }
    } else if (act === "open-project-lens") {
      const slug = btn.dataset.project || "";
      if (slug) {
        STATE.maLens = "projects";
        STATE.maLensExplicit = true;
        STATE.maActiveProject = slug;
        STATE.maSelectedProfileKey = null;
        STATE.maExplicitSelection = false;
        STATE.maSelectedKey = null;
        renderMemory();
        if (STATE.maSelectedKey) {
          const [sk, sid] = STATE.maSelectedKey.split(":");
          if (sk && sid && !STATE.maProvenanceCache[_maProvCacheKey(sk, sid)]) {
            loadMemoryProvenance(sk, sid);
          }
        }
      }
    } else if (act === "toggle-project-pop") {
      STATE.maProjectPopOpen = !STATE.maProjectPopOpen;
      STATE.maMoreMenuOpen = false;
      STATE.maFilterPopoverOpen = false;
      renderMemory();
    } else if (act === "select-profile-item") {
      const pk = btn.dataset.profileKey || "";
      STATE.maSelectedProfileKey = pk || null;
      STATE.maSelectedKey = null;
      STATE.maReverseRawId = null;
      STATE.maShowCompose = false;
      STATE.maEditingId = null;
      STATE.maMoreMenuOpen = false;
      STATE.maHistory = [];
      renderMemory();
    } else if (act === "toggle-evidence") {
      const iid = btn.dataset.itemId || "";
      const kind = btn.dataset.kind || "memory";
      if (iid) {
        const nextOpen = !STATE.maEvidenceOpen[iid];
        STATE.maEvidenceOpen[iid] = nextOpen;
        renderMemory();
        if (nextOpen && !STATE.maProvenanceCache[_maProvCacheKey(kind, iid)]) {
          loadMemoryProvenance(kind, iid);
        }
      }
    } else if (act === "set-history-filter") {
      STATE.maHistoryFilter = btn.dataset.value || "all";
      renderMemory();
    } else if (act === "toggle-history-row") {
      const kind = btn.dataset.kind || "memory";
      const id = btn.dataset.id || "";
      const key = `${kind}:${id}`;
      STATE.maHistoryExpandedKey = STATE.maHistoryExpandedKey === key ? null : key;
      renderMemory();
      if (STATE.maHistoryExpandedKey === key && !STATE.maProvenanceCache[_maProvCacheKey(kind, id)]) {
        loadMemoryProvenance(kind, id);
      }
    } else if (act === "wake-item") {
      ev.stopPropagation();
      STATE.maMoreMenuOpen = false;
      _maWakeItem(btn.dataset.id || "", btn.dataset.kind || "memory");
    } else if (act === "jump-superseded-by") {
      ev.stopPropagation();
      const nextId = btn.dataset.id || "";
      STATE.maMoreMenuOpen = false;
      if (nextId) {
        if (STATE.maViewMode === "graph") {
          _maSelectItem("decision", nextId);
        } else {
          navigateToMemoryItem(nextId, "decision");
        }
      }
    } else if (act === "clear-search") {
      clearTimeout(_maSearchTimer);
      clearTimeout(_maMdSearchTimer);
      ++_maMdSearchSeq;
      STATE.maQuery = "";
      STATE.maMdSearchHits = null;
      if (STATE.maMdOnly || STATE.maLens === "markdown") {
        renderMemory();
        return;
      }
      STATE.maSelectedProfileKey = null;
      STATE.maSelectedKey = null;
      STATE.memSelectedId = null;
      STATE.maExplicitSelection = false;
      STATE.maGroupVisibleLimits = {};
      _maSearchReloading = true;
      renderMemory();
      loadMemoryLibrary({ silent: true });
    } else if (act === "toggle-feedback-box") {
      ev.stopPropagation();
      const iid = btn.dataset.id || "";
      STATE.maMoreMenuOpen = false;
      if (iid) {
        const nextOpen = !STATE.maFeedbackOpen[iid];
        STATE.maFeedbackOpen[iid] = nextOpen;
        renderMemory();
        if (nextOpen && typeof requestAnimationFrame === "function") {
          requestAnimationFrame(() => {
            const inp = document.getElementById("ma_fb_note");
            if (inp && typeof inp.focus === "function") {
              inp.focus({ preventScroll: false });
            }
          });
        }
      }
    } else if (act === "toggle-filter-popover") {
      STATE.maFilterPopoverOpen = !STATE.maFilterPopoverOpen;
      STATE.maMoreMenuOpen = false;
      STATE.maGraphEdgePopOpen = false;
      STATE.maProjectPopOpen = false;
      renderMemory();
    } else if (act === "toggle-more-menu") {
      ev.stopPropagation();
      STATE.maMoreMenuOpen = !STATE.maMoreMenuOpen;
      STATE.maFilterPopoverOpen = false;
      STATE.maGraphEdgePopOpen = false;
      STATE.maProjectPopOpen = false;
      renderMemory();
    } else if (act === "toggle-graph-edge-pop") {
      STATE.maGraphEdgePopOpen = !STATE.maGraphEdgePopOpen;
      STATE.maFilterPopoverOpen = false;
      STATE.maMoreMenuOpen = false;
      STATE.maProjectPopOpen = false;
      renderMemory();
    } else if (act === "clear-filter") {
      const fk = btn.dataset.filter || "";
      if (fk === "privacy") {
        STATE.maPrivacy = "all";
        STATE.maProvenanceCache = {};
        STATE.maGraphData = null;
        loadMemoryLibrary({ silent: true });
      } else if (fk === "redact") {
        STATE.maRedactPreview = false;
        STATE.maProvenanceCache = {};
        STATE.maFullTextCache = {};
        STATE.maGraphData = null;
        loadMemoryLibrary({ silent: true });
      }
    } else if (act === "reset-filters") {
      STATE.maKind = "all";
      STATE.maQuery = "";
      STATE.maHistoryFilter = "all";
      STATE.maPrivacy = "all";
      STATE.maRedactPreview = false;
      STATE.maFilterPopoverOpen = false;
      STATE.maProvenanceCache = {};
      STATE.maFullTextCache = {};
      STATE.maGraphData = null;
      loadMemoryLibrary({ silent: true });
    } else if (act === "set-view-mode") {
      const nextMode = btn.dataset.value === "graph" ? "graph" : "tree";
      if (STATE.maViewMode !== nextMode) {
        STATE.maViewMode = nextMode;
        STATE.maFilterPopoverOpen = false;
        STATE.maMoreMenuOpen = false;
        STATE.maGraphEdgePopOpen = false;
        STATE.maProjectPopOpen = false;
        if (nextMode === "tree") {
          STATE.maSelectedEpisodeNode = null;
          STATE.maReverseRawId = null;
        } else {
          _maApplyPreferredGraphFocus();
        }
        _maSyncFocusHash();
        renderMemory();
        if (nextMode === "graph") {
          loadMemoryGraph();
        }
      }
    } else if (act === "open-graph-ego") {
      ev.stopPropagation();
      STATE.maFilterPopoverOpen = false;
      STATE.maMoreMenuOpen = false;
      STATE.maGraphEdgePopOpen = false;
      STATE.maProjectPopOpen = false;
      _maOpenGraphEgo(btn.dataset.id || "", btn.dataset.kind || "", btn.dataset.label || "");
    } else if (act === "graph-focus-ego") {
      STATE.maViewMode = "graph";
      STATE.maGraphPinnedGlobal = false;
      STATE.maGraphEdgePopOpen = false;
      const focused = _maApplyPreferredGraphFocus();
      _maSyncFocusHash();
      renderMemory();
      if (focused) {
        loadMemoryGraph();
      } else if (typeof showToast === "function") {
        showToast("暂无可聚焦的记忆节点");
      }
    } else if (act === "graph-flow") {
      STATE.maViewMode = "graph";
      STATE.maGraphPinnedGlobal = true;
      STATE.maGraphMode = "flow";
      STATE.maGraphFocusId = null;
      STATE.maGraphBreadcrumbs = [];
      STATE.maGraphEdgePopOpen = false;
      STATE.maSelectedEpisodeNode = null;
      _maGraphSavedTransform = null;
      _maGraphMountKey = "";
      _maSyncFocusHash();
      renderMemory();
      loadMemoryGraph();
    } else if (act === "graph-back") {
      if (STATE.maGraphBreadcrumbs.length > 1) {
        STATE.maGraphBreadcrumbs = STATE.maGraphBreadcrumbs.slice(0, -1);
        const prev = STATE.maGraphBreadcrumbs[STATE.maGraphBreadcrumbs.length - 1];
        _maOpenGraphEgo(prev.id, prev.kind, prev.label, { fromBreadcrumb: true });
      }
    } else if (act === "graph-crumb") {
      const idx = Number(btn.dataset.index);
      if (Number.isInteger(idx) && idx >= 0 && idx < STATE.maGraphBreadcrumbs.length) {
        STATE.maGraphBreadcrumbs = STATE.maGraphBreadcrumbs.slice(0, idx + 1);
        const target = STATE.maGraphBreadcrumbs[idx];
        _maOpenGraphEgo(target.id, target.kind, target.label, { fromBreadcrumb: true });
      }
    } else if (act === "toggle-graph-entities") {
      STATE.maGraphEntities = !STATE.maGraphEntities;
      renderMemory();
      loadMemoryGraph();
    } else if (act === "toggle-graph-l1") {
      STATE.maGraphL1Links = !STATE.maGraphL1Links;
      renderMemory();
      loadMemoryGraph();
    } else if (act === "graph-zoom-in") {
      if (_maGraphController) _maGraphController.zoomBy(1.18);
    } else if (act === "graph-zoom-out") {
      if (_maGraphController) _maGraphController.zoomBy(0.84);
    } else if (act === "graph-fit") {
      if (_maGraphController) _maGraphController.fitToView();
    } else if (act === "graph-reset-filters") {
      STATE.maKind = "all";
      STATE.maQuery = "";
      STATE.maPrivacy = "all";
      STATE.maRedactPreview = false;
      STATE.maGraphPinnedGlobal = false;
      STATE.maGraphMode = "ego";
      STATE.maGraphFocusId = null;
      STATE.maGraphBreadcrumbs = [];
      STATE.maGraphEdgePopOpen = false;
      STATE.maSelectedEpisodeNode = null;
      _maSyncFocusHash();
      loadMemoryLibrary({ silent: true });
    } else if (act === "set-group-by") {
      const nextGroup = btn.dataset.value || "time";
      if (["time", "kind", "heat"].includes(nextGroup) && STATE.maGroupBy !== nextGroup) {
        STATE.maGroupBy = nextGroup;
        STATE.maGroupVisibleLimits = {};
        _maPersistRailPrefs();
        renderMemory();
      }
    } else if (act === "toggle-sort-by") {
      const explicit = btn.dataset.value;
      const nextSort = (explicit === "heat" || explicit === "recent")
        ? explicit
        : (STATE.maSortBy === "heat" ? "recent" : "heat");
      if (STATE.maSortBy !== nextSort) {
        STATE.maSortBy = nextSort;
        STATE.maGroupVisibleLimits = {};
        _maPersistRailPrefs();
        renderMemory();
      }
    } else if (act === "toggle-group") {
      const bid = btn.dataset.bucketId || "";
      if (bid) {
        const nextCollapsed = { ...(STATE.maCollapsedGroups || {}) };
        if (nextCollapsed[bid]) delete nextCollapsed[bid];
        else nextCollapsed[bid] = true;
        STATE.maCollapsedGroups = nextCollapsed;
        _maPersistRailPrefs();
        renderMemory();
      }
    } else if (act === "toggle-about-profile") {
      const curOpen = btn.getAttribute("aria-expanded") === "true";
      STATE.maAboutProfileOpen = !curOpen;
      renderMemory();
    } else if (act === "show-more-group") {
      const bid = btn.dataset.bucketId || "";
      if (bid) {
        const curLim = Number((STATE.maGroupVisibleLimits || {})[bid] || MA_GROUP_BATCH_SIZE);
        const renderedAttr = Number(btn.dataset.renderedCount || 0);
        const listEl = btn.closest ? btn.closest(".mv2-rail-list") : null;
        const renderedDom = listEl ? listEl.querySelectorAll(".mv2-rail-item").length : 0;
        const baseCount = Math.max(curLim, renderedAttr, renderedDom, MA_GROUP_BATCH_SIZE);
        STATE.maGroupVisibleLimits = {
          ...(STATE.maGroupVisibleLimits || {}),
          [bid]: baseCount + MA_GROUP_BATCH_SIZE,
        };
        renderMemory();
      }
    } else if (act === "load-more-atlas") {
      loadMoreMemoryAtlas();
    } else if (act === "set-privacy") {
      STATE.maPrivacy = btn.dataset.value === "agent" ? "agent" : "all";
      STATE.maExplicitSelection = false;
      STATE.maSelectedEpisodeNode = null;
      STATE.maProvenanceCache = {};
      STATE.maFullTextCache = {};
      STATE.maFullTextLoading = {};
      STATE.maGraphData = null;
      STATE.maGraphError = "";
      _maGraphSavedTransform = null;
      _maGraphMountKey = "";
      if (STATE.maViewMode === "graph") {
        STATE.maGraphLoading = true;
        renderMemory();
      }
      loadMemoryLibrary({ silent: true });
    } else if (act === "toggle-redact") {
      STATE.maRedactPreview = !STATE.maRedactPreview;
      STATE.maExplicitSelection = false;
      STATE.maSelectedEpisodeNode = null;
      STATE.maProvenanceCache = {};
      STATE.maFullTextCache = {};
      STATE.maFullTextLoading = {};
      STATE.maGraphData = null;
      STATE.maGraphError = "";
      _maGraphSavedTransform = null;
      _maGraphMountKey = "";
      if (STATE.maViewMode === "graph") {
        STATE.maGraphLoading = true;
        renderMemory();
      }
      loadMemoryLibrary({ silent: true });
    } else if (act === "select-item") {
      const fromTree = btn.dataset.fromTree === "1";
      const selKind = btn.dataset.kind || "memory";
      const selId = btn.dataset.id || "";
      if (fromTree && selId && typeof window !== "undefined" && window.innerWidth <= 1020) {
        _maPendingNarrowDetailScrollKey = `${selKind}:${selId}`;
      } else {
        _maPendingNarrowDetailScrollKey = "";
      }
      _maSelectItem(selKind, selId, { fromTree });
    } else if (act === "inspect-raw") {
      const rid = btn.dataset.rawId || "";
      if (rid) {
        if (STATE.maSelectedKey) {
          const [pk, pid] = STATE.maSelectedKey.split(":");
          if (pid) STATE.maHistory.push({ kind: pk, id: pid });
        }
        STATE.maSelectedEpisodeNode = null;
        STATE.maSelectedProfileKey = null;
        STATE.maReverseRawId = rid;
        STATE.maShowCompose = false;
        STATE.maEditingId = null;
        renderMemory();
        loadMemoryProvenance("raw", rid);
      }
    } else if (act === "nav-back") {
      STATE.maSelectedEpisodeNode = null;
      const prev = STATE.maHistory.pop();
      if (prev && prev.kind === "raw") {
        STATE.maReverseRawId = prev.id;
        renderMemory();
        loadMemoryProvenance("raw", prev.id);
      } else if (prev && prev.id) {
        _maSelectItem(prev.kind || "memory", prev.id, { skipHistory: true });
      } else {
        STATE.maReverseRawId = null;
        renderMemory();
      }
    } else if (act === "toggle-window") {
      const rid = btn.dataset.rawId || "";
      if (rid) {
        STATE.maExpandedWindows[rid] = !STATE.maExpandedWindows[rid];
        renderMemory();
      }
    } else if (act === "toggle-excerpt") {
      const rid = btn.dataset.rawId || "";
      if (rid) {
        if (!STATE.maExpandedExcerpts) STATE.maExpandedExcerpts = {};
        STATE.maExpandedExcerpts[rid] = !STATE.maExpandedExcerpts[rid];
        renderMemory();
      }
    } else if (act === "toggle-all-evidence") {
      const iid = btn.dataset.itemId || "";
      if (iid) {
        if (!STATE.maShowAllEvidence) STATE.maShowAllEvidence = {};
        STATE.maShowAllEvidence[iid] = !STATE.maShowAllEvidence[iid];
        renderMemory();
      }
    } else if (act === "load-raw-full") {
      _maLoadRawFullText(btn.dataset.rawId || "");
    } else if (act === "toggle-compose") {
      STATE.maShowCompose = !STATE.maShowCompose;
      STATE.maEditingId = null;
      STATE.maEditDraft = null;
      STATE.maEditPreviewMode = "edit";
      STATE.maComposePreviewMode = "edit";
      STATE.maReverseRawId = null;
      STATE.maSelectedEpisodeNode = null;
      STATE.maMoreMenuOpen = false;
      STATE.maProjectPopOpen = false;
      if (!STATE.maShowCompose) STATE.maComposeDraft = null;
      renderMemory();
    } else if (act === "open-compose") {
      STATE.maShowCompose = true;
      STATE.maEditingId = null;
      STATE.maEditDraft = null;
      STATE.maEditPreviewMode = "edit";
      STATE.maComposePreviewMode = "edit";
      STATE.maReverseRawId = null;
      STATE.maSelectedEpisodeNode = null;
      STATE.maMoreMenuOpen = false;
      STATE.maProjectPopOpen = false;
      renderMemory();
    } else if (act === "close-compose") {
      STATE.maShowCompose = false;
      STATE.maComposeDraft = null;
      STATE.maComposePreviewMode = "edit";
      renderMemory();
    } else if (act === "set-compose-type") {
      _maCaptureComposeDraft();
      STATE.maComposeType = btn.dataset.value || "preference";
      renderMemory();
    } else if (act === "set-compose-mode") {
      _maCaptureComposeDraft();
      STATE.maComposePreviewMode = btn.dataset.mode === "preview" ? "preview" : "edit";
      renderMemory();
    } else if (act === "create-submit") {
      _maCreateStudioItem();
    } else if (act === "toggle-edit") {
      ev.stopPropagation();
      const id = btn.dataset.id || "";
      STATE.maMoreMenuOpen = false;
      STATE.maEditingId = STATE.maEditingId === id ? null : id;
      STATE.maEditDraft = null;
      STATE.maEditPreviewMode = "edit";
      renderMemory();
    } else if (act === "set-edit-mode") {
      _maCaptureEditDraft();
      STATE.maEditPreviewMode = btn.dataset.mode === "preview" ? "preview" : "edit";
      renderMemory();
    } else if (act === "cancel-edit") {
      STATE.maEditingId = null;
      STATE.maEditDraft = null;
      STATE.maEditPreviewMode = "edit";
      renderMemory();
    } else if (act === "save-edit") {
      _maSaveStudioEdit(btn.dataset.id || "", btn.dataset.kind || "memory");
    } else if (act === "toggle-fb-preview") {
      const noteEl = document.getElementById("ma_fb_note");
      if (noteEl) STATE.maFbNoteDraft = noteEl.value || "";
      STATE.maFbPreviewOpen = !STATE.maFbPreviewOpen;
      renderMemory();
    } else if (act === "verify-accurate") {
      ev.stopPropagation();
      const id = btn.dataset.id || "";
      const kind = btn.dataset.kind || "memory";
      STATE.maMoreMenuOpen = false;
      renderMemory();
      _maSubmitFeedback(id, kind, "accurate", "");
    } else if (act === "archive-item") {
      ev.stopPropagation();
      const id = btn.dataset.id || "";
      const kind = btn.dataset.kind || "memory";
      STATE.maMoreMenuOpen = false;
      renderMemory();
      _maSubmitFeedback(id, kind, "noise", "");
    } else if (act === "restore-item") {
      ev.stopPropagation();
      const id = btn.dataset.id || "";
      const kind = btn.dataset.kind || "memory";
      STATE.maMoreMenuOpen = false;
      renderMemory();
      _maRestoreItem(id, kind);
    } else if (act === "feedback-submit") {
      const note = (document.getElementById("ma_fb_note")?.value || STATE.maFbNoteDraft || "").trim();
      STATE.maFbPreviewOpen = false;
      STATE.maFbNoteDraft = "";
      _maSubmitFeedback(btn.dataset.id || "", btn.dataset.kind || "memory", btn.dataset.verdict || "annotated", note);
    } else if (act === "copy-markdown") {
      ev.stopPropagation();
      const id = btn.dataset.id || "";
      const kind = btn.dataset.kind || "memory";
      const allItems = _maAllItemsFromAtlas(STATE.memAtlas);
      let cur = allItems.find((x) => x.id === id && x.artifact_type === kind);
      if (!cur) {
        const cached = STATE.maProvenanceCache[_maProvCacheKey(kind, id)];
        if (cached && cached.target) cur = _maNormalizeArtifact(cached.target, kind);
      }
      if (cur) {
        const rawBody = String(cur.body || "").trim();
        const rawTitle = String(cur.raw_title || cur.title || "").trim();
        const mdPayload = rawBody && /^(?:---|#\s)/.test(rawBody)
          ? rawBody
          : (rawTitle ? `# ${rawTitle}\n\n${rawBody}` : rawBody);
        if (typeof copyTextVal === "function") {
          copyTextVal(mdPayload, "已复制 Markdown 原文");
        } else if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          navigator.clipboard.writeText(mdPayload).then(() => showToast("已复制 Markdown 原文")).catch(() => {});
        }
      }
    } else if (act === "copy-artifact") {
      ev.stopPropagation();
      const id = btn.dataset.id || "";
      const kind = btn.dataset.kind || "memory";
      const allItems = _maAllItemsFromAtlas(STATE.memAtlas);
      let cur = allItems.find((x) => x.id === id && x.artifact_type === kind);
      if (!cur) {
        const cached = STATE.maProvenanceCache[_maProvCacheKey(kind, id)];
        if (cached && cached.target) cur = _maNormalizeArtifact(cached.target, kind);
      }
      if (cur && typeof copyTextVal === "function") {
        copyTextVal(`[${cur.kind_label}] ${cur.title}\n\n${cur.body || ""}`, "已复制记忆内容到剪贴板");
      }
      STATE.maMoreMenuOpen = false;
      renderMemory();
    } else if (act === "open-profiles") {
      if (typeof switchTab === "function") switchTab("profiles");
    } else if (act === "goto-today") {
      if (typeof switchTab === "function") switchTab("today");
    } else if (act === "md-select-file") {
      ev.preventDefault();
      const rel = btn.dataset.path || "MEMORY.md";
      STATE.maMdSelectedPath = rel;
      STATE.maMdBrowsing = false;
      _maResetMdEditState();
      if (rel === "MEMORY.md") {
        ++_maMdCardReqSeq;
        STATE.maMdCardLoading = false;
        renderMemory();
      } else {
        _maLoadMdCard(rel);
      }
      const canvasScroll = host.querySelector(".mv2-canvas-scroll");
      if (canvasScroll && typeof canvasScroll.scrollTo === "function") {
        canvasScroll.scrollTo({ top: 0, behavior: "instant" });
      }
    } else if (act === "md-set-read-mode") {
      STATE.maMdReadMode = btn.dataset.value === "source" ? "source" : "rendered";
      renderMemory();
      host.querySelector('.mdm-sheet [data-value="rendered"], .mdm-sheet .mdm-extra summary')?.focus();
    } else if (act === "md-set-edit-tab") {
      _maCaptureMdEditDraft();
      STATE.maMdEditTab = btn.dataset.value === "preview" ? "preview" : "edit";
      renderMemory();
      host.querySelector('article[data-ma-action="md-start-edit"], #ma_md_ed_body')?.focus();
    } else if (act === "md-set-create-tab") {
      _maCaptureMdCreateDraft();
      STATE.maMdCreateTab = btn.dataset.value === "preview" ? "preview" : "edit";
      renderMemory();
    } else if (act === "md-clear-pending-filter") {
      STATE.maMdFilterStatus = "all";
      renderMemory();
    } else if (act === "md-toggle-pending-filter") {
      const nextFilter = STATE.maMdFilterStatus === "needs_review" ? "all" : "needs_review";
      if (nextFilter === "needs_review") STATE.maQuery = "";
      STATE.maMdFilterStatus = nextFilter;
      STATE.maMdBrowsing = false;
      _maResetMdEditState();
      let autoLoadPath = "";
      if (nextFilter === "needs_review" && STATE.maMdIndex) {
        const projFilter = String(STATE.project || "").trim();
        const pendingCards = _maFlattenMdCards(STATE.maMdIndex).filter((c) => (
          _maMdPending(c)
          && (!projFilter || String(c.project || "").trim() === projFilter)
        ));
        const curStillPending = pendingCards.some((c) => c.rel_path === STATE.maMdSelectedPath);
        if (!curStillPending && pendingCards.length) {
          STATE.maMdSelectedPath = pendingCards[0].rel_path;
          autoLoadPath = pendingCards[0].rel_path;
        }
      }
      if (autoLoadPath) {
        _maLoadMdCard(autoLoadPath);
      } else {
        renderMemory();
      }
    } else if (act === "md-approve-card") {
      _maSetMdCardStatus(btn.dataset.path || "", "active");
    } else if (act === "md-restore-card") {
      _maSetMdCardStatus(btn.dataset.path || "", "active");
    } else if (act === "md-reveal") {
      const rel = btn.dataset.path || "";
      const mode = btn.dataset.mode || "finder";
      _maRevealMdPath(rel || null, mode);
    } else if (act === "md-review-legacy") {
      _maReviewLegacyNotes(btn);
    } else if (act === "md-reindex") {
      _maReindexMdMemory();
    } else if (act === "md-reload-index") {
      _maLoadMdIndex();
    } else if (act === "md-reload-card") {
      STATE.maMdEditing = false;
      STATE.maMdEditDraft = null;
      STATE.maMdEditTab = "edit";
      STATE.maMdConflictMsg = "";
      _maLoadMdCard(STATE.maMdSelectedPath || "");
    } else if (act === "md-start-edit") {
      _maStartMdEdit(ev, btn);
    } else if (act === "md-cancel-edit") {
      STATE.maMdEditing = false;
      STATE.maMdEditDraft = null;
      STATE.maMdEditTab = "edit";
      STATE.maMdConflictMsg = "";
      renderMemory();
      host.querySelector('article[data-ma-action="md-start-edit"]')?.focus({ preventScroll: true });
    } else if (act === "md-save-edit") {
      _maCaptureMdEditDraft();
      _maSaveMdCardEdit();
    } else if (act === "md-archive-card") {
      STATE.maMdConfirmDeletePath = "";
      _maArchiveMdCard(btn.dataset.path || "");
    } else if (act === "md-delete-card") {
      const p = btn.dataset.path || "";
      if (STATE.maMdConfirmDeletePath === p) {
        STATE.maMdConfirmDeletePath = "";
        _maDeleteMdCard(p);
      } else {
        STATE.maMdConfirmDeletePath = p;
        renderMemory();
        host.querySelector('[data-ma-action="md-cancel-delete"]')?.focus();
      }
    } else if (act === "md-cancel-delete") {
      STATE.maMdConfirmDeletePath = "";
      renderMemory();
    } else if (act === "md-open-create") {
      const opening = !STATE.maMdShowCreate;
      _maResetMdEditState();
      STATE.maMdShowCreate = opening;
      STATE.maMdBrowsing = false;
      STATE.maMdCreateTab = "edit";
      STATE.maMdConfirmDeletePath = "";
      renderMemory();
      if (opening) document.getElementById("ma_md_new_title")?.focus();
    } else if (act === "md-cancel-create") {
      STATE.maMdShowCreate = false;
      STATE.maMdCreateDraft = null;
      STATE.maMdCreateTab = "edit";
      renderMemory();
    } else if (act === "md-submit-create") {
      _maCaptureMdCreateDraft();
      _maCreateMdCard();
    } else if (act === "md-copy-raw") {
      const txt = STATE.maMdSelectedPath === "MEMORY.md"
        ? String((STATE.maMdIndex && STATE.maMdIndex.memory_md) || "")
        : String(
          (STATE.maMdCardDetail && (STATE.maMdCardDetail.markdown_raw || (STATE.maMdCardDetail.card && STATE.maMdCardDetail.card.body)))
          || "",
        );
      if (txt && typeof copyTextVal === "function") copyTextVal(txt, "已复制 Markdown 内容");
    }
  });

  let _maSearchComposing = false;
  host.addEventListener("compositionstart", (ev) => {
    const t = ev.target;
    if (t && (t.id === "maSearchInput" || t.id === "maHistorySearchInput")) {
      _maSearchComposing = true;
    }
  });
  host.addEventListener("compositionend", (ev) => {
    const t = ev.target;
    if (t && (t.id === "maSearchInput" || t.id === "maHistorySearchInput")) {
      _maSearchComposing = false;
      STATE.maQuery = t.value || "";
      if (STATE.maMdOnly || STATE.maLens === "markdown") {
        clearTimeout(_maMdSearchTimer);
        ++_maMdSearchSeq;
        STATE.maMdSearchHits = null;
        STATE.maMdBrowsing = Boolean(STATE.maQuery);
        renderMemory();
        _maScheduleMdBodySearch(STATE.maQuery);
      } else {
        renderMemory();
        clearTimeout(_maSearchTimer);
        _maSearchTimer = setTimeout(() => loadMemoryLibrary({ silent: true }), 220);
      }
    }
  });

  host.addEventListener("keydown", (ev) => {
    if (ev.isComposing) return;
    if (ev.key === "Enter" && !ev.ctrlKey && !ev.metaKey && !ev.altKey && !ev.shiftKey
        && ev.target.matches('[data-ma-action="md-start-edit"]')) {
      ev.preventDefault();
      ev.target.click();
      return;
    }
    if (!ev.target.closest(".mdm-only-shell")) return;
    const menu = host.querySelector(".mdm-extra[open]");
    if (menu && ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      menu.open = false;
      menu.querySelector("summary")?.focus();
      return;
    }
    const current = ev.target.closest(".mdm-item, .mdm-view-seg [role='tab']");
    if (current && ["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Home", "End"].includes(ev.key)) {
      const isTab = current.getAttribute("role") === "tab";
      const group = current.closest(isTab ? ".mdm-view-seg" : ".mdm-list");
      if (!group) return;
      const items = Array.from(group.querySelectorAll(isTab ? "[role='tab']" : ".mdm-item"));
      const delta = ["ArrowDown", "ArrowRight"].includes(ev.key) ? 1 : -1;
      const next = ev.key === "Home" ? 0 : ev.key === "End" ? items.length - 1
        : (items.indexOf(current) + delta + items.length) % items.length;
      ev.preventDefault();
      items[next]?.focus();
      if (isTab) {
        const action = items[next]?.dataset.maAction;
        items[next]?.click();
        host.querySelector(`[data-ma-action="${action}"][aria-selected="true"]`)?.focus();
      }
      return;
    }
    if ((ev.metaKey || ev.ctrlKey) && ["s", "Enter"].includes(ev.key) && (STATE.maMdEditing || STATE.maMdShowCreate)) {
      ev.preventDefault();
      host.querySelector(STATE.maMdEditing ? '[data-ma-action="md-save-edit"]' : '[data-ma-action="md-submit-create"]')?.click();
    }
    if (ev.key === "Escape") {
      const sel = STATE.maMdEditing ? "md-cancel-edit" : STATE.maMdShowCreate ? "md-cancel-create"
        : STATE.maMdConfirmDeletePath ? "md-cancel-delete" : STATE.maMdBrowsing ? "md-toggle-files" : "";
      if (sel) {
        ev.preventDefault();
        ev.stopPropagation();
        host.querySelector(`[data-ma-action="${sel}"]`)?.click();
      }
    }
  });

  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!t) return;
    if (t.id === "maSearchInput" || t.id === "maHistorySearchInput") {
      STATE.maQuery = t.value || "";
      if (_maSearchComposing) return;
      STATE.maGroupVisibleLimits = {};
      STATE.maExplicitSelection = false;
      STATE.maSelectedProfileKey = null;
      STATE.maReverseRawId = null;
      STATE.maSelectedEpisodeNode = null;
      if (STATE.maMdOnly || STATE.maLens === "markdown") {
        clearTimeout(_maMdSearchTimer);
        ++_maMdSearchSeq;
        STATE.maMdSearchHits = null;
        STATE.maMdBrowsing = Boolean(STATE.maQuery);
        renderMemory();
        _maScheduleMdBodySearch(STATE.maQuery);
        return;
      }
      if (!STATE.maQuery) {
        STATE.maSelectedKey = null;
        STATE.memSelectedId = null;
        _maSearchReloading = true;
      }
      renderMemory();
      clearTimeout(_maSearchTimer);
      _maSearchTimer = setTimeout(() => {
        loadMemoryLibrary({ silent: true });
      }, 220);
    } else if (t.id === "ma_md_ed_title" || t.id === "ma_md_ed_body") {
      _maCaptureMdEditDraft();
    } else if (t.id === "ma_md_new_title" || t.id === "ma_md_new_body" || t.id === "ma_md_new_kind" || t.id === "ma_md_new_proj") {
      _maCaptureMdCreateDraft();
    } else if (t.dataset && t.dataset.maDraft) {
      _maCaptureComposeDraft();
    } else if (t.dataset && t.dataset.maEdDraft) {
      _maCaptureEditDraft();
    } else if (t.id === "ma_fb_note") {
      STATE.maFbNoteDraft = t.value || "";
    }
  });

  host.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!t) return;
    if (t.id === "projectSel") {
      if (STATE.project !== t.value) selectSidebarProject(t.value);
      return;
    }
    if (t.id === "ma_new_scope") {
      const projInp = document.getElementById("ma_new_proj");
      const projField = document.getElementById("ma_new_proj_field");
      const isProj = t.value === "project";
      if (projInp) {
        projInp.disabled = !isProj;
        projInp.placeholder = isProj ? "输入项目名，如 raw-memory" : "仅指定项目时可填写";
        if (!isProj) projInp.value = "";
      }
      if (projField) projField.style.opacity = isProj ? "" : "0.55";
      _maCaptureComposeDraft();
    } else if (t.id === "ma_ed_scope") {
      const projInp = document.getElementById("ma_ed_proj");
      const projField = document.getElementById("ma_ed_proj_field");
      const isProj = t.value === "project";
      if (projInp) {
        projInp.disabled = !isProj;
        projInp.placeholder = isProj ? "输入项目名，如 raw-memory" : "仅指定项目时可填写";
        if (!isProj) projInp.value = "";
      }
      if (projField) projField.style.opacity = isProj ? "" : "0.55";
      _maCaptureEditDraft();
    } else if (t.id === "ma_md_new_kind" || t.id === "ma_md_new_proj") {
      _maCaptureMdCreateDraft();
    } else if (t.dataset && t.dataset.maDraft) {
      _maCaptureComposeDraft();
    } else if (t.dataset && t.dataset.maEdDraft) {
      _maCaptureEditDraft();
    }
  });

  host.addEventListener("keydown", (ev) => {
    const row = ev.target && ev.target.closest ? ev.target.closest(".mv2-rail-item[role='treeitem']") : null;
    if (!row) return;
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const rows = Array.from(host.querySelectorAll(".mv2-rail-item[role='treeitem']"));
      const idx = rows.indexOf(row);
      const next = rows[ev.key === "ArrowDown" ? idx + 1 : idx - 1];
      if (next) next.focus();
    }
  });
}

if (typeof document !== "undefined" && !document.__rmAtlasPopCloseBound) {
  document.__rmAtlasPopCloseBound = true;
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (typeof STATE === "undefined" || STATE.tab !== "memory") return;
    if (STATE.maFilterPopoverOpen || STATE.maMoreMenuOpen || STATE.maGraphEdgePopOpen || STATE.maProjectPopOpen) {
      ev.preventDefault();
      STATE.maFilterPopoverOpen = false;
      STATE.maMoreMenuOpen = false;
      STATE.maGraphEdgePopOpen = false;
      STATE.maProjectPopOpen = false;
      renderMemory();
    }
  });
  document.addEventListener("click", (ev) => {
    if (typeof STATE === "undefined" || STATE.tab !== "memory") return;
    if (!(STATE.maFilterPopoverOpen || STATE.maMoreMenuOpen || STATE.maGraphEdgePopOpen || STATE.maProjectPopOpen)) return;
    const t = ev.target;
    if (t && typeof t.closest === "function" && t.closest(".pop-wrap")) return;
    STATE.maFilterPopoverOpen = false;
    STATE.maMoreMenuOpen = false;
    STATE.maGraphEdgePopOpen = false;
    STATE.maProjectPopOpen = false;
    renderMemory();
  });
}

const loadMemoryAtlas = loadMemoryLibrary;
const renderMemoryAtlas = renderMemory;

// ==================== Pure-Markdown Memory View (Markdown-First Single Source) ====================

let _maMdCardReqSeq = 0;
let _maMdSearchSeq = 0;
let _maMdSearchTimer = null;

// Keep interrupted edits in this window only. Never render the old library while it is offline.
let _maMdGeneration = 0;

function _maMdMissing(data) {
  return data?.unavailable === true || data?.reason === "memory_unavailable"
    || data?.detail?.code === "memory_unavailable"
    || (typeof data?.detail === "string" && data.detail.startsWith("记忆目录暂不可用"));
}

function _maMdDisconnected(index) {
  const root = STATE.maMdIndex?.root;
  return _maMdMissing(index) || (STATE.maMdOnly && (index?.enabled === false
    || (root && index?.root && index.root !== root)));
}

function _maMdBindingMissing(card, index = STATE.maMdIndex) {
  // Index and detail are fetched separately. An older response must not re-enable writes.
  return Boolean(card && (card.binding_missing || _maFlattenMdCards(index).some(
    item => item.rel_path === card.rel_path && item.binding_missing,
  )));
}

function _maMdPending(card) {
  return card.status === "needs_review" && !card.binding_missing;
}

function _maMdSameRevision(card, original) {
  return Boolean(card && original?.id && original?.sha256 && card.id === original.id
    && card.rel_path === original.rel_path && card.sha256 === original.sha256
    && Boolean(card.expired) === Boolean(original.expired)
    && Boolean(card.binding_missing) === Boolean(original.binding_missing)
    && Boolean(card.evidence_withheld) === Boolean(original.evidence_withheld));
}

function _maMdDraftChangedOnDisk(index) {
  // A background refresh can see a moved file before the owner notices a brief disconnection.
  const edited = STATE.maMdCardDetail?.card;
  if (!STATE.maMdEditing || !edited) return false;
  if (_maMdDirty()) return !_maFlattenMdCards(index).some(c => _maMdSameRevision(c, edited));
  if (_maMdBindingMissing(edited, index)) _maResetMdEditState();
  return false;
}

function _maMdSuspend(index, connection = false, conflict = false) {
  if (STATE.maMdOffline) return;
  const card = STATE.maMdCardDetail?.card;
  const selected = card && {
    id: card.id, rel_path: card.rel_path, sha256: card.sha256,
    evidence_withheld: card.evidence_withheld, binding_missing: card.binding_missing, expired: card.expired,
  };
  const dirty = _maMdDirty();
  let draft = null;
  if (STATE.maMdEditing && dirty) draft = { edit: true, ...STATE.maMdEditDraft };
  if (STATE.maMdShowCreate && dirty) draft = { edit: false, ...STATE.maMdCreateDraft };
  const root = String(STATE.maMdIndex?.root || index?.root || "");
  const unknown = connection && !STATE.maMdOnly;
  const outage = { selected, draft, root, connection, unknown, checking: false, conflict, message: "" };
  ++_maMdGeneration;
  ++_maAtlasReqSeq;
  ++_maMdCardReqSeq;
  ++_maMdSearchSeq;
  clearTimeout(_maMdSearchTimer);
  clearTimeout(_maSearchTimer);
  _maPendingFocusHashId = null;
  _maResetMdEditState();
  Object.assign(STATE, {
    maMdOnly: true, maMigrationAvailable: false, maMdProbeDisabled: false,
    maMdOffline: outage, maMdIndex: null, maMdCardDetail: null, maMdSelectedPath: "",
    maMdCardLoading: false, maMdLoading: false, maMdError: "", maMdSearchHits: null,
    maMdBrowsing: false, maMdFilterStatus: "all", maPendingSelectTarget: null,
    maQuery: "", maLens: "markdown", maLoading: false, maLoadingMore: false,
    memAtlas: null, memLibrary: null, maProvenanceCache: {},
    memAtlasGlobalCounts: {}, memAtlasGlobalProfiles: [], memAtlasGlobalActiveTotal: null,
  });
  const host = document.getElementById("tab-memory");
  const wasInside = host?.contains(document.activeElement);
  document.querySelector("#maMigration[open]")?.dispatchEvent(new Event("cancel", { cancelable: true }));
  document.querySelector("#maLegacyNotes[open]")?.dispatchEvent(new Event("cancel", { cancelable: true }));
  if (STATE.tab === "memory" && typeof dismissNonErrorToast === "function") dismissNonErrorToast();
  renderMemory();
  if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
  if (wasInside) host.querySelector('[data-ma-action="md-retry-library"]')?.focus();
}

// File actions need status codes for conflict and missing-root handling.
async function _maMdResult(url, options) {
  try {
    const data = await _maFetchJson(url, { cache: "no-store", maxRetries: 0, ...options });
    return { res: { ok: true, status: 200 }, data };
  } catch (error) {
    if (!(error?.status >= 400)) throw error;
    return { res: { ok: false, status: error.status }, data: error.body || {} };
  }
}

// Gate late reads and writes from a previous generation, including a delayed response
// arriving after the owner has already restored the folder.
async function _maMdRequest(url, options) {
  if (STATE.maMdOffline) return null;
  const generation = _maMdGeneration;
  try {
    const { res, data } = await _maMdResult(url, options);
    if (generation !== _maMdGeneration) return null;
    if (_maMdMissing(data)) {
      _maMdSuspend(data);
      return null;
    }
    return { res, data };
  } catch (error) {
    if (generation !== _maMdGeneration) return null;
    if (!STATE.maMdOnly) throw error;
    _maMdSuspend(null, true);
    return null;
  }
}

let _maMdFocusProbe = null;
async function _maCheckMdOnFocus() {
  if (STATE.tab !== "memory" || !STATE.maMdOnly || STATE.maMdOffline || STATE.maMdLoading) return;
  const generation = _maMdGeneration;
  if (_maMdFocusProbe === generation) return;
  _maMdFocusProbe = generation;
  try {
    const result = await _maMdRequest("/api/v2/md-memory/status?health_only=true");
    if (!result) return;
    if (!result.res.ok) return _maMdSuspend(null, true);
    if (_maMdDisconnected(result.data)) _maMdSuspend(result.data);
  } finally {
    if (_maMdFocusProbe === generation) _maMdFocusProbe = null;
  }
}

async function _maCopyOfflineText(kind, button) {
  const outage = STATE.maMdOffline;
  if (!outage) return;
  const text = kind === "path" ? outage.root
    : [outage.draft?.title, outage.draft?.body].filter(Boolean).join("\n\n");
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    if (STATE.maMdOffline === outage) showToast(kind === "path" ? "路径已复制" : "草稿已复制");
  } catch (_) {
    if (STATE.maMdOffline !== outage || !button.isConnected) return;
    const field = document.getElementById("maMdOfflineCopy");
    if (!field) return;
    field.value = text;
    field.hidden = false;
    field.focus();
    field.select();
    showToast("已选中文本，请手动复制。");
  }
}

async function _maRetryMdLibrary(discard = false) {
  const outage = STATE.maMdOffline;
  if (!outage || outage.checking) return;
  if (discard && (!outage.conflict || !window.confirm("确定放弃这份草稿并回到记忆目录？未复制的内容将丢失。"))) return;
  outage.checking = true;
  outage.message = "";
  renderMemory();
  const seq = ++_maAtlasReqSeq;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 12000);
  const options = { cache: "no-store", signal: controller.signal };
  try {
    const index = await _maFetchJson("/api/v2/md-memory/index?include_archived=true", options);
    if (seq !== _maAtlasReqSeq || STATE.maMdOffline !== outage) return;
    // Only an interrupted first probe may discover a legacy library on retry.
    if (outage.unknown && index?.enabled === false && !_maMdMissing(index)) {
      ++_maMdGeneration;
      Object.assign(STATE, {
        maMdOffline: null, maMdOnly: false, maMdProbeDisabled: true,
        maMigrationAvailable: index.migration_available === true, maLens: "about",
      });
      return loadMemoryLibrary();
    }
    if (index?.enabled === true || _maMdMissing(index)) outage.unknown = false;
    if (index?.root && !outage.root) outage.root = index.root;
    if (!index?.enabled || _maMdMissing(index) || !index.groups || (outage.root && index.root !== outage.root)) {
      outage.connection = false;
      outage.conflict = false;
      outage.message = "仍无法读取原目录，请核对位置和文件是否完整。";
      return;
    }
    const held = !discard && outage.draft;
    let detail = null;
    if (held?.edit) {
      // Verify both fresh index and file. Do not rebase a draft onto a new SHA.
      const hit = _maFlattenMdCards(index).find(c => _maMdSameRevision(c, outage.selected));
      if (hit) {
        const { res, data: body } = await _maMdResult(
          `/api/v2/md-memory/card?path=${encodeURIComponent(hit.rel_path)}`, options,
        );
        if (seq !== _maAtlasReqSeq || STATE.maMdOffline !== outage) return;
        if (_maMdMissing(body)) {
          outage.connection = false;
          outage.conflict = false;
          outage.message = "目录暂时无法读取，请检查后重试。";
          return;
        }
        if (!res.ok && ![404, 409].includes(res.status)) throw new Error();
        if (res.ok && _maMdSameRevision(body.card, outage.selected)) detail = body;
      }
      if (!detail) {
        outage.conflict = true;
        return;
      }
    }
    ++_maMdGeneration;
    STATE.maMdOffline = null;
    STATE.maMdIndex = index;
    STATE.maMdCardDetail = detail;
    STATE.maMdSelectedPath = detail ? detail.card.rel_path : "MEMORY.md";
    STATE.maMdEditing = Boolean(held?.edit);
    STATE.maMdShowCreate = Boolean(held && !held.edit);
    if (held?.edit) STATE.maMdEditDraft = { title: held.title, body: held.body };
    if (STATE.maMdShowCreate) STATE.maMdCreateDraft = { ...held };
    _maSyncSidebarFromMdIndex(index);
    if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
    renderMemory();
    if (STATE.tab === "memory") {
      const target = held ? held.edit ? "#ma_md_ed_body" : "#ma_md_new_title" : "#maSearchInput";
      document.querySelector(target)?.focus({ preventScroll: true });
      showToast(held ? "草稿已恢复，请核对后再保存。" : "记忆目录已恢复");
    }
  } catch (_) {
    outage.message = "暂时无法连接工作台，请稍后重试。";
  } finally {
    clearTimeout(timer);
    if (STATE.maMdOffline === outage) {
      outage.checking = false;
      renderMemory();
      if (STATE.tab === "memory") document.querySelector('[data-ma-action="md-retry-library"]')?.focus();
    }
  }
}

function _maRenderMdOffline(el, outage) {
  const { connection, checking, conflict, root, draft } = outage;
  const title = conflict ? "原文件有变化，草稿已保留" : connection ? "暂时无法连接工作台" : "记忆文件夹暂不可用";
  const note = conflict ? "文件已修改、移动、删除或状态有变。草稿没有写回，请先复制草稿，再回到目录核对。"
    : connection ? "已暂停读取和保存。请检查本机工作台是否正在运行，然后重试。"
    : "请把原来的 memory 文件夹和隐藏的索引文件一起放回原位置。";
  el.innerHTML = `
    <div class="ma-shell mv2-shell mdm-only-shell">
      <header class="ma-topbar mv2-topbar mdm-topbar"><div class="mv2-header-inner">
        <div class="mv2-title-group"><h1 class="mv2-title">记忆</h1></div>
      </div></header>
      <div class="mv2-canvas-scroll mdm-offline-stage">
        <section class="mdm-offline" aria-labelledby="maMdOfflineTitle">
          <svg class="mdm-offline-icon" width="48" height="40" viewBox="0 0 48 40" fill="none"
               stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M5 15V8a3 3 0 0 1 3-3h10l5 5h15a3 3 0 0 1 3 3v2M24 34H8a3 3 0 0 1-3-3L3 18a3 3 0 0 1 3-3h35a3 3 0 0 1 3 3l-.6 4"/>
            <circle cx="35" cy="30" r="8"/><path d="M35 26v5m0 3h.01"/>
          </svg>
          <h2 id="maMdOfflineTitle">${title}</h2>
          <p id="maMdOfflineNote">${note}</p>
          ${root ? `<div class="mdm-offline-path"><div><span>原位置</span><code dir="ltr">${esc(root)}</code></div>
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ma-action="md-copy-location">复制路径</button></div>` : ""}
          ${draft ? `<div class="mdm-offline-draft">
            <span id="maMdOfflineDraft">草稿暂存在本窗口。关闭前请先复制。</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-backup-draft">复制草稿</button>
          </div>` : ""}
          <textarea id="maMdOfflineCopy" hidden readonly rows="4" aria-label="手动复制文本"></textarea>
          <div class="mdm-offline-actions">
            <button type="button" class="md-btn md-btn--filled" data-ma-action="md-retry-library"
              aria-describedby="maMdOfflineNote${draft ? " maMdOfflineDraft" : ""} maMdOfflineResponse"
              aria-busy="${checking}" ${checking ? "disabled" : ""}>${checking ? "正在检查…" : conflict ? "再次检查原文件" : "重新检查"}</button>
            ${conflict ? `<button type="button" class="md-btn md-btn--text" data-ma-action="md-discard-held" ${checking ? "disabled" : ""}>放弃草稿并返回目录</button>` : ""}
          </div>
          <div id="maMdOfflineResponse" class="mdm-offline-response" role="status" aria-live="polite">${esc(outage.message)}</div>
        </section>
      </div>
    </div>`;
  _maBindEvents(el);
}


const _MD_KIND_LABELS = {
  user_profile: "个人档案",
  project: "项目总览",
  decision: "决策",
  preference: "偏好",
  workflow: "工作流",
  fact: "事实",
  commitment: "承诺",
  note: "笔记",
};

const _MD_STATUS_LABELS = {
  active: "生效中",
  needs_review: "等你确认",
  archived: "已归档",
  superseded: "已取代",
  retracted: "已撤回",
};

function _maFlattenMdCards(idx) {
  const g = (idx && idx.groups) || {};
  return [
    ...(g.projects || []),
    ...(g.user || []),
    ...(g.decisions || []),
    ...(g.archive || []),
  ];
}

function _maSyncSidebarFromMdIndex(idx) {
  if (!idx || !idx.enabled) return;
  const groups = idx.groups || {};
  const counts = {};
  const profSlugs = [];
  (groups.projects || []).forEach((c) => {
    const p = String(c.project || "").trim();
    if (!p) return;
    counts[p] = (counts[p] || 0) + 1;
    if (c.kind === "project" && !profSlugs.includes(p)) profSlugs.push(p);
  });
  STATE.memAtlasGlobalCounts = counts;
  STATE.memAtlasGlobalProfiles = profSlugs;
  STATE.memAtlasGlobalActiveTotal = Number((idx.counts && idx.counts.active) || 0);
}

function _maResetMdEditState() {
  STATE.maMdReadMode = "rendered";
  STATE.maMdEditing = false;
  STATE.maMdEditDraft = null;
  STATE.maMdEditTab = "edit";
  STATE.maMdShowCreate = false;
  STATE.maMdCreateDraft = null;
  STATE.maMdCreateTab = "edit";
  STATE.maMdConflictMsg = "";
  STATE.maMdConfirmDeletePath = "";
}

function _maStripDuplicateLeadingH1(body, title) {
  let raw = String(body || "").replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
  if (typeof _parseYamlFrontmatter === "function") {
    raw = _parseYamlFrontmatter(raw).body;
  }
  const cleanTitle = String(title || "").trim().toLowerCase();
  if (!cleanTitle) return raw;
  const lines = raw.split("\n");
  let firstIdx = 0;
  while (firstIdx < lines.length && !lines[firstIdx].trim()) firstIdx++;
  if (firstIdx >= lines.length) return raw;
  const m = lines[firstIdx].match(/^[ \t]{0,3}#[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$/);
  if (m && m[1].trim().toLowerCase() === cleanTitle) {
    return lines.slice(firstIdx + 1).join("\n").replace(/^\n+/, "");
  }
  return raw;
}

function _maRenderMdProse(rawMd, opts) {
  const options = opts || {};
  if (typeof renderSafeMarkdown === "function") {
    return renderSafeMarkdown(rawMd || "", {
      stripFrontmatter: options.stripFrontmatter !== false,
      showFrontmatter: Boolean(options.showFrontmatter),
      resolveRelativeMdLink: options.resolveRelativeMdLink !== false,
      enableWikiLinks: false,
      emptyText: options.emptyText != null ? options.emptyText : "（暂无正文内容）",
    });
  }
  return `<pre class="mdm-pre">${esc(rawMd || "")}</pre>`;
}

function _maMdDirty() {
  if (STATE.maMdOffline?.draft) return true;
  if (STATE.maMdEditing) {
    _maCaptureMdEditDraft();
    const d = STATE.maMdEditDraft;
    const c = STATE.maMdCardDetail?.card;
    return Boolean(d && c && (d.title !== c.title || d.body !== String(c.body || "").replace(/\r\n?/g, "\n")));
  }
  if (STATE.maMdShowCreate) {
    _maCaptureMdCreateDraft();
    const d = STATE.maMdCreateDraft;
    return Boolean(d && (d.title || d.body || d.project || (d.kind && d.kind !== "preference")));
  }
  return false;
}

function _maCaptureMdEditDraft() {
  const titleEl = document.getElementById("ma_md_ed_title");
  const bodyEl = document.getElementById("ma_md_ed_body");
  if (!titleEl && !bodyEl) return;
  const prev = STATE.maMdEditDraft || {};
  STATE.maMdEditDraft = {
    title: titleEl ? titleEl.value : (prev.title || ""),
    body: bodyEl ? bodyEl.value : (prev.body || ""),
  };
}

function _maCaptureMdCreateDraft() {
  const titleEl = document.getElementById("ma_md_new_title");
  const bodyEl = document.getElementById("ma_md_new_body");
  const kindEl = document.getElementById("ma_md_new_kind");
  const projEl = document.getElementById("ma_md_new_proj");
  if (!titleEl && !bodyEl && !kindEl && !projEl) return;
  const prev = STATE.maMdCreateDraft || {};
  STATE.maMdCreateDraft = {
    title: titleEl ? titleEl.value : (prev.title || ""),
    body: bodyEl ? bodyEl.value : (prev.body || ""),
    kind: kindEl ? kindEl.value : (prev.kind || "preference"),
    project: projEl ? projEl.value : (prev.project || ""),
  };
}

function _maScheduleMdBodySearch(rawQuery) {
  clearTimeout(_maMdSearchTimer);
  const q = String(rawQuery || "").trim();
  if (q.length < 2) {
    STATE.maMdSearchHits = null;
    return;
  }
  const seq = ++_maMdSearchSeq;
  _maMdSearchTimer = setTimeout(async () => {
    try {
      const result = await _maMdRequest(
        `/api/v2/md-memory/cards?q=${encodeURIComponent(q)}&include_archived=true&limit=100`,
      );
      if (!result?.res.ok || seq !== _maMdSearchSeq) return;
      const data = result.data;
      if (seq !== _maMdSearchSeq || String(STATE.maQuery || "").trim() !== q) return;
      STATE.maMdSearchHits = new Set((data.items || []).map((it) => String(it.rel_path || "")));
      renderMemory();
    } catch (_) {}
  }, 180);
}

async function _maLoadMdIndex(opts = {}) {
  if (STATE.maMdOffline) return;
  const seq = ++_maAtlasReqSeq;
  STATE.maMdLoading = true;
  STATE.maMdError = "";
  if (!opts.silent) renderMemory();
  try {
    const nextIndex = await _maFetchJson("/api/v2/md-memory/index?include_archived=true", { cache: "no-store" });
    if (seq !== _maAtlasReqSeq) return;
    if (_maMdDisconnected(nextIndex)) return _maMdSuspend(nextIndex);
    if (!nextIndex || !nextIndex.enabled) throw new Error("暂时找不到本机记忆目录，请确认文件夹仍在原处。");
    if (_maMdDraftChangedOnDisk(nextIndex)) return _maMdSuspend(nextIndex, false, true);
    STATE.maMdIndex = nextIndex;
    STATE.maMdError = "";
    if (STATE.maMdIndex && STATE.maMdIndex.enabled) {
      STATE.maMdProbeDisabled = false;
      _maSyncSidebarFromMdIndex(STATE.maMdIndex);
      if (STATE.maMdFilterStatus === "needs_review" && !STATE.maMdEditing && !STATE.maMdShowCreate) {
        const pending = _maFlattenMdCards(STATE.maMdIndex).filter(c => _maMdPending(c)
          && (!STATE.project || STATE.project === c.project));
        if (!pending.length) {
          STATE.maMdFilterStatus = "all";
        } else if (!pending.some(c => c.rel_path === STATE.maMdSelectedPath)) {
          STATE.maMdSelectedPath = pending[0].rel_path;
          STATE.maMdCardDetail = null;
          STATE.maMdCardLoading = true;
        }
      }
      if (typeof scheduleSidebarRender === "function") scheduleSidebarRender();
      else if (typeof renderSidebar === "function") renderSidebar();
    }
    if (!STATE.maMdSelectedPath) STATE.maMdSelectedPath = "MEMORY.md";
  } catch (err) {
    if (seq !== _maAtlasReqSeq) return;
    if (STATE.maMdOnly) return _maMdSuspend(null, true);
    STATE.maMdError = String((err && err.message) || err || "加载 Markdown 记忆失败");
  } finally {
    if (seq === _maAtlasReqSeq) {
      STATE.maMdLoading = false;
      renderMemory();
    }
  }
  if (seq !== _maAtlasReqSeq || STATE.maMdEditing || STATE.maMdShowCreate) return;
  if (!STATE.maMdError && STATE.maMdSelectedPath && STATE.maMdSelectedPath !== "MEMORY.md") {
    const same = STATE.maMdCardDetail?.card?.rel_path === STATE.maMdSelectedPath;
    await _maLoadMdCard(STATE.maMdSelectedPath, { silent: Boolean(same && opts && opts.silent) });
  }
}

async function _maLoadMdCard(relPath, opts) {
  if (!relPath || relPath === "MEMORY.md" || STATE.maMdOffline) return;
  const silent = Boolean(opts && opts.silent);
  const seq = ++_maMdCardReqSeq;
  if (!silent) {
    STATE.maMdCardLoading = true;
    STATE.maMdCardDetail = null;
    renderMemory();
  }
  try {
    const result = await _maMdRequest(`/api/v2/md-memory/card?path=${encodeURIComponent(relPath)}`);
    if (!result) return;
    const { res, data } = result;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    if (seq !== _maMdCardReqSeq || STATE.maMdSelectedPath !== relPath || STATE.maMdEditing) return;
    STATE.maMdCardDetail = data;
  } catch (err) {
    if (seq !== _maMdCardReqSeq || STATE.maMdSelectedPath !== relPath || STATE.maMdEditing) return;
    STATE.maMdCardDetail = { error: String((err && err.message) || err || "读取卡片失败") };
  } finally {
    if (seq === _maMdCardReqSeq) {
      STATE.maMdCardLoading = false;
      renderMemory();
    }
  }
}

async function _maRevealMdPath(relPath, mode = "finder") {
  try {
    const result = await _maMdRequest("/api/v2/md-memory/reveal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rel_path: relPath || null, mode }),
    });
    if (!result) return;
    const { res, data } = result;
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    if (typeof showToast === "function") {
      showToast(mode === "editor" ? "已在默认编辑器打开文件" : "已在 Finder 中显示");
    }
  } catch (err) {
    if (typeof showToast === "function") showToast(`打开失败：${_maErrMsg(err, "打开失败")}`);
  }
}

async function _maReindexMdMemory() {
  try {
    const result = await _maMdRequest("/api/v2/md-memory/reindex", { method: "POST" });
    if (!result) return;
    const { res, data } = result;
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    if (typeof showToast === "function") {
      showToast(`已重建 MEMORY.md（${data.memory_md_lines || 0} 行）`);
    }
    await _maLoadMdIndex({ silent: true });
  } catch (err) {
    if (typeof showToast === "function") showToast(`重建失败：${_maErrMsg(err, "重建失败")}`);
  }
}

async function _maSaveMdCardEdit() {
  const detail = STATE.maMdCardDetail;
  if (!detail?.card || detail.card.rel_path !== STATE.maMdSelectedPath) return;
  if (_maMdBindingMissing(detail.card)) return;
  const titleEl = document.getElementById("ma_md_ed_title");
  const bodyEl = document.getElementById("ma_md_ed_body");
  const draft = STATE.maMdEditDraft || {};
  const title = String((titleEl ? titleEl.value : draft.title) || "").trim();
  const body = String((bodyEl ? bodyEl.value : draft.body) || "").trim();
  if (!title || !body) {
    if (typeof showToast === "function") showToast("标题和正文不能为空");
    return;
  }
  if (STATE.maMdBusy) return;
  STATE.maMdBusy = true;
  try {
    const result = await _maMdRequest("/api/v2/md-memory/card", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        card_id: detail.card.id,
        rel_path: detail.card.rel_path,
        title,
        body,
        expected_sha256: detail.card.sha256,
      }),
    });
    if (!result) return;
    const { res, data } = result;
    if (STATE.maMdSelectedPath !== detail.card.rel_path || STATE.maMdCardDetail?.card?.sha256 !== detail.card.sha256) {
      if (res.ok) await _maLoadMdIndex({ silent: true });
      return;
    }
    if (res.status === 409 || res.status === 404) {
      STATE.maMdEditDraft = { title, body };
      STATE.maMdEditTab = "edit";
      STATE.maMdConflictMsg = "文件已被修改或移动。你的草稿还在，请先复制，再重新加载文件。";
      renderMemory();
      return;
    }
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    STATE.maMdSelectedPath = data.card?.rel_path || detail.card.rel_path;
    STATE.maMdEditing = false;
    STATE.maMdEditDraft = null;
    STATE.maMdEditTab = "edit";
    STATE.maMdConflictMsg = "";
    if (typeof showToast === "function") showToast("已保存 Markdown 文件");
    await _maLoadMdIndex({ silent: true });
    _maSyncTodayAfterMutation();
  } catch (err) {
    if (typeof showToast === "function") showToast(`保存失败：${err.message || err}`);
  } finally {
    STATE.maMdBusy = false;
  }
}

async function _maSetMdCardStatus(relPath, nextStatus) {
  const detail = STATE.maMdCardDetail;
  if (!relPath || !detail || !detail.card || detail.card.rel_path !== relPath || STATE.maMdSelectedPath !== relPath) return;
  const c = detail.card;
  if (STATE.maMdBusy || _maMdBindingMissing(c)) return;
  STATE.maMdBusy = true;
  try {
    const result = await _maMdRequest("/api/v2/md-memory/card", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        card_id: c.id,
        rel_path: c.rel_path,
        title: c.title,
        body: c.body,
        status: nextStatus,
        expected_sha256: c.sha256,
      }),
    });
    if (!result) return;
    const { res, data } = result;
    if (STATE.maMdSelectedPath !== detail.card.rel_path || STATE.maMdCardDetail?.card?.sha256 !== detail.card.sha256) {
      if (res.ok) await _maLoadMdIndex({ silent: true });
      return;
    }
    if (res.status === 409 || res.status === 404) {
      STATE.maMdConfirmDeletePath = "";
      if (typeof showToast === "function") showToast("文件已经更新。已重新读取，请核对后再操作。");
      await _maLoadMdIndex({ silent: true });
      return;
    }
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    _maResetMdEditState();
    if (data.card && data.card.rel_path) {
      STATE.maMdSelectedPath = data.card.rel_path;
    }
    if (typeof showToast === "function") {
      showToast(nextStatus === "active" ? "这条记忆已生效" : "已更新状态");
    }
    await _maLoadMdIndex({ silent: true });
    _maSyncTodayAfterMutation();
  } catch (err) {
    if (typeof showToast === "function") showToast(`状态更新失败：${err.message || err}`);
  } finally {
    STATE.maMdBusy = false;
  }
}

async function _maCreateMdCard() {
  const titleEl = document.getElementById("ma_md_new_title");
  const bodyEl = document.getElementById("ma_md_new_body");
  const kindEl = document.getElementById("ma_md_new_kind");
  const projEl = document.getElementById("ma_md_new_proj");
  const draft = STATE.maMdCreateDraft || {};
  const title = String((titleEl ? titleEl.value : draft.title) || "").trim();
  const body = String((bodyEl ? bodyEl.value : draft.body) || "").trim();
  const kind = String((kindEl ? kindEl.value : draft.kind) || "preference").trim();
  const project = String((projEl ? projEl.value : draft.project) || "").trim() || null;
  if (!title || !body) {
    if (typeof showToast === "function") showToast("标题和正文不能为空");
    return;
  }
  if (STATE.maMdBusy) return;
  STATE.maMdBusy = true;
  try {
    const result = await _maMdRequest("/api/v2/md-memory/cards", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, body, kind, project }),
    });
    if (!result) return;
    const { res, data } = result;
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    if (!STATE.maMdShowCreate) {
      await _maLoadMdIndex({ silent: true });
      return;
    }
    STATE.maMdShowCreate = false;
    STATE.maMdCreateDraft = null;
    STATE.maMdCreateTab = "edit";
    STATE.maMdSelectedPath = (data.card && data.card.rel_path) || "MEMORY.md";
    if (typeof showToast === "function") showToast("记忆已保存到本机");
    await _maLoadMdIndex({ silent: true });
    _maSyncTodayAfterMutation();
  } catch (err) {
    if (typeof showToast === "function") showToast(`创建失败：${err.message || err}`);
  } finally {
    STATE.maMdBusy = false;
  }
}

async function _maArchiveMdCard(relPath) {
  const detail = STATE.maMdCardDetail;
  if (!relPath || !detail?.card || detail.card.rel_path !== relPath || STATE.maMdSelectedPath !== relPath) return;
  if (STATE.maMdBusy || _maMdBindingMissing(detail.card)) return;
  STATE.maMdBusy = true;
  try {
    const result = await _maMdRequest("/api/v2/md-memory/card/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        card_id_or_path: relPath,
        status: "archived",
        expected_sha256: detail.card.sha256,
      }),
    });
    if (!result) return;
    const { res, data } = result;
    if (STATE.maMdSelectedPath !== detail.card.rel_path || STATE.maMdCardDetail?.card?.sha256 !== detail.card.sha256) {
      if (res.ok) await _maLoadMdIndex({ silent: true });
      return;
    }
    if (res.status === 409 || res.status === 404) {
      STATE.maMdConfirmDeletePath = "";
      if (typeof showToast === "function") showToast("文件已经更新。已重新读取，请核对后再操作。");
      await _maLoadMdIndex({ silent: true });
      return;
    }
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    _maResetMdEditState();
    STATE.maMdSelectedPath = (data.card && data.card.rel_path) || "MEMORY.md";
    if (typeof showToast === "function") showToast("已归档，Agent 将不再使用这条记忆");
    await _maLoadMdIndex({ silent: true });
    _maSyncTodayAfterMutation();
  } catch (err) {
    if (typeof showToast === "function") showToast(`归档失败：${err.message || err}`);
  } finally {
    STATE.maMdBusy = false;
  }
}

async function _maDeleteMdCard(relPath) {
  const detail = STATE.maMdCardDetail;
  if (!relPath || !detail?.card || detail.card.rel_path !== relPath || STATE.maMdSelectedPath !== relPath) return;
  if (STATE.maMdBusy) return;
  STATE.maMdBusy = true;
  try {
    const result = await _maMdRequest("/api/v2/md-memory/card", {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        card_id_or_path: relPath,
        expected_sha256: detail.card.sha256,
      }),
    });
    if (!result) return;
    const { res, data } = result;
    if (STATE.maMdSelectedPath !== detail.card.rel_path || STATE.maMdCardDetail?.card?.sha256 !== detail.card.sha256) {
      if (res.ok) await _maLoadMdIndex({ silent: true });
      return;
    }
    if (res.status === 409 || res.status === 404) {
      STATE.maMdConfirmDeletePath = "";
      if (typeof showToast === "function") showToast("文件已经更新。已重新读取，请核对后再操作。");
      await _maLoadMdIndex({ silent: true });
      return;
    }
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    _maResetMdEditState();
    STATE.maMdSelectedPath = "MEMORY.md";
    STATE.maMdCardDetail = null;
    if (typeof showToast === "function") showToast("已删除 Markdown 文件");
    await _maLoadMdIndex({ silent: true });
    _maSyncTodayAfterMutation();
  } catch (err) {
    if (typeof showToast === "function") showToast(`删除失败：${err.message || err}`);
  } finally {
    STATE.maMdBusy = false;
  }
}

function _maIsEnglishUi() {
  try {
    const lang = String(
      (typeof STATE !== "undefined" && STATE && STATE.lang)
      || (typeof document !== "undefined" && document.documentElement && document.documentElement.lang)
      || "",
    ).trim().toLowerCase();
    return lang === "en" || lang.startsWith("en-");
  } catch (_) {
    return false;
  }
}

function _maLocalizeTocBody(tocBody) {
  const src = String(tocBody || "");
  if (!src) return "";
  const isEn = _maIsEnglishUi();
  const intro = isEn
    ? "Local Markdown memory index. Open any entry to see its sources or edit the file."
    : "打开一条记忆，查看原始依据或直接编辑本地文件。";
  const headings = {
    "Projects": "项目总览", "User & Rules": "偏好与规则", "Decisions": "已确认的决策",
    "Other": "其他记忆", "Preferences": "偏好", "Workflows": "工作流程",
  };
  return src.replace(/^>\s*Shared Markdown memory index\b[^\n]*$/m, intro)
    .replace(/^## (.+)$/gm, (all, title) => !isEn && headings[title] ? "## " + headings[title] : all)
    .replace(/^>\s*\d+ pending review\..*$/gm, "")
    .trim();
}

function _maRenderMarkdownOnlyPage(el) {
  const idx = STATE.maMdIndex || {};
  const counts = idx.counts || {};
  const scoped = STATE.project ? _maFlattenMdCards(idx).filter(c => c.project === STATE.project) : null;
  const activeCnt = scoped ? scoped.filter(c => c.status === "active" && c.agent_visible !== false).length : Number(counts.active || 0);
  const pendingCnt = scoped ? scoped.filter(_maMdPending).length : Number(counts.pending_review || 0);
  const countText = `${fmtNum(activeCnt)} 条生效`;

  const headerHtml = `
    <header class="ma-topbar mv2-topbar mdm-topbar">
      <div class="mv2-header-inner">
        <div class="mv2-header-l">
          <div class="mv2-title-group">
            <h1 class="mv2-title">记忆</h1>
            <span class="mv2-count tnum">${esc(countText)}</span>
          </div>
          ${memoryProjectPicker({ showProfiles: false })}
          ${pendingCnt > 0 || STATE.maMdFilterStatus === "needs_review" ? `
            <button
              type="button"
              class="mdm-pending-chip ${STATE.maMdFilterStatus === "needs_review" ? "on" : ""}"
              data-ma-action="md-toggle-pending-filter"
              aria-pressed="${STATE.maMdFilterStatus === "needs_review" ? "true" : "false"}"
              title="只看等你确认的记忆"
            >等你确认 ${pendingCnt}</button>
          ` : ""}
        </div>

        <div class="mv2-header-r">
          <div class="mv2-search-pill">
            <span class="mv2-search-ic">${_MA_SVG.search}</span>
            <input
              id="maSearchInput"
              class="mv2-search-input"
              type="search"
              value="${esc(STATE.maQuery || "")}"
              placeholder="搜索标题、正文或项目"
              aria-label="搜 Markdown 记忆"
            />
            ${STATE.maQuery
              ? `<button type="button" class="mv2-search-clear" data-ma-action="clear-search" aria-label="清空搜索">×</button>`
              : ""}
          </div>
          <div class="mv2-header-acts">
            <button
              type="button"
              class="md-btn ${STATE.maMdShowCreate ? "md-btn--tonal" : "md-btn--filled"} md-btn--compact"
              data-ma-action="md-open-create"
              aria-pressed="${STATE.maMdShowCreate ? "true" : "false"}"
            >+ 记一条</button>
            <details class="mdm-extra mdm-tools">
              <summary class="md-icon-btn" aria-label="记忆工具" title="记忆工具">
                <svg aria-hidden="true" width="20" height="20" viewBox="0 0 20 20" fill="currentColor">
                  <circle cx="4" cy="10" r="1.5"/><circle cx="10" cy="10" r="1.5"/><circle cx="16" cy="10" r="1.5"/>
                </svg>
              </summary>
              <div class="mdm-extra-choices">
                <button type="button" data-ma-action="memory-review">记忆动态</button>
                <button type="button" data-ma-action="project-profiles">项目档案</button>
                <button type="button" data-ma-action="md-reveal" data-mode="finder">在 Finder 中打开</button>
                <button type="button" data-ma-action="md-reindex" title="扫描外部修改并重新生成 MEMORY.md">刷新目录</button>
              </div>
            </details>
          </div>
        </div>
      </div>
    </header>
  `;

  const html = `
    <div class="ma-shell mv2-shell mdm-only-shell">
      ${headerHtml}
      <div class="mv2-canvas-scroll">
        ${_maRenderMarkdownView({ hideRailBar: true })}
      </div>
    </div>
  `;

  if (typeof patchInnerHtmlPreservingState === "function") {
    patchInnerHtmlPreservingState(el, html);
  } else {
    el.innerHTML = html;
  }
  _maBindEvents(el);
}

function _maRenderMarkdownView(opts) {
  const hideRailBar = Boolean(opts && opts.hideRailBar);
  const idx = STATE.maMdIndex;
  if (STATE.maMdLoading && !idx) {
    return `<div class="mv2-stage"><div class="ma-loading-box">正在加载纯 Markdown 记忆目录…</div></div>`;
  }
  if (STATE.maMdError) {
    return `
      <div class="mv2-stage">
        <section class="mv2-sheet ma-sheet mv2-sheet-empty">
          <strong>加载纯 Markdown 记忆目录失败</strong>
          <p>${esc(STATE.maMdError)}</p>
          <div class="ma-empty-acts">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="md-reload-index">重试</button>
          </div>
        </section>
      </div>
    `;
  }
  if (!idx || !idx.enabled) {
    return `
      <div class="mv2-stage">
        <section class="mv2-sheet ma-sheet mv2-sheet-empty">
          <strong>尚未初始化纯 Markdown 记忆目录</strong>
          <p>请先核对可迁移的记录。确认后，记忆将保存在本机 Markdown 文件夹。</p>
          ${STATE.maMigrationAvailable ? `<button type="button" class="md-btn md-btn--tonal" data-ma-action="md-preview-migration" aria-haspopup="dialog">预览迁移</button>` : ""}
        </section>
      </div>
    `;
  }

  const q = String(STATE.maQuery || "").trim().toLowerCase();
  const bodyHits = STATE.maMdSearchHits instanceof Set ? STATE.maMdSearchHits : null;
  const projFilter = String(STATE.project || "").trim();
  const statusFilter = STATE.maMdFilterStatus === "needs_review" ? "needs_review" : "all";
  const selPath = STATE.maMdSelectedPath || "MEMORY.md";
  const readMode = STATE.maMdReadMode === "source" ? "source" : "rendered";
  const groups = idx.groups || { user: [], projects: [], decisions: [], archive: [] };
  const isEnUi = _maIsEnglishUi();
  const unlinkedLabel = isEnUi ? "Unlinked" : "依据未关联";
  const detailCard = STATE.maMdCardDetail?.card;
  const isUnlinked = c => c.binding_missing || (detailCard?.binding_missing && c.rel_path === detailCard.rel_path);
  const unlinkedNote = isEnUi
    ? "No matching evidence manifest was found. You can still read this memory, but you can’t edit or archive it, and agents can’t use it. Back up your current data, then restore the original library from one complete backup."
    : "找不到与这条记忆匹配的依据清单。你仍可阅读，暂时无法编辑或归档，Agent 也无法使用。请先备份当前资料，再从同一份完整备份恢复原资料库。";

  const matchCard = (c) => {
    if (statusFilter === "needs_review" && !_maMdPending(c)) return false;
    if (projFilter && String(c.project || "").trim() !== projFilter) return false;
    if (!q) return true;
    if (bodyHits && bodyHits.has(String(c.rel_path || ""))) return true;
    return (
      String(c.title || "").toLowerCase().includes(q)
      || String(c.summary || "").toLowerCase().includes(q)
      || String(c.rel_path || "").toLowerCase().includes(q)
      || String(c.project || "").toLowerCase().includes(q)
      || (Array.isArray(c.tags) && c.tags.some((t) => String(t).toLowerCase().includes(q)))
    );
  };

  const typeIcon = (card) => {
    const strokes = {
      project: "M3 6h6l2 2h10v11H3z M3 9h18",
      decision: "M12 3 2.5 12 12 21 21.5 12Z M8.5 12l2.4 2.4 4.5-5",
      preference: "M6 3h12v18l-6-4-6 4Z",
      workflow: "M3 6h5v5H3z M16 13h5v5h-5z M8 8.5h7a3.5 3.5 0 0 1 3.5 3.5v1 M8 8.5v4.4a3 3 0 0 0 3 3h5",
      commitment: "M5 3h14v18H5Z M8 12l3 3 5-6",
      archive: "M3 4h18v4H3Z M5 8v12h14V8 M10 12h4",
      default: "M5 3h10l4 4v14H5Z M14 3v5h5 M9 12h6 M9 16h4",
    };
    const path = String(card.rel_path || "").startsWith("archive/") ? strokes.archive : strokes[card.kind];
    return `<svg aria-hidden="true" class="mdm-file-ico" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d="${esc(path || strokes.default)}"/></svg>`;
  };
  const infoLine = (c) => {
    const kind = _MD_KIND_LABELS[c.kind] || "笔记";
    const scope = c.project || (c.status === "active" || isUnlinked(c) ? "通用" : _MD_STATUS_LABELS[c.status]);
    return [kind, scope, c.evidence_count && !isUnlinked(c) ? `${c.evidence_count} 条依据` : ""].filter(Boolean).join(" · ");
  };
  const reviewFlag = (c) => isUnlinked(c) ? unlinkedLabel : c.status === "needs_review" ? _MD_STATUS_LABELS.needs_review
    : c.expired ? "已过期" : c.evidence_withheld ? "依据受限" : "";
  const renderGroup = (label, items) => {
    const filtered = (items || []).filter(matchCard);
    if (!filtered.length) return "";
    return `
      <div class="mdm-group">
        <div class="mdm-group-hd"><span>${esc(label)}</span><span class="tnum">${filtered.length}</span></div>
        ${filtered.map((c) => `
          <button type="button" class="mdm-item ${selPath === c.rel_path ? "on" : ""}" data-ma-action="md-select-file" data-path="${esc(c.rel_path)}"
            title="${esc(c.rel_path)}" aria-current="${selPath === c.rel_path ? "page" : "false"}">
            ${typeIcon(c)}
            <span class="mdm-file-labels">
              <span class="mdm-item-title">${esc(c.title || c.rel_path)}</span>
              <span class="mdm-item-meta">${esc(infoLine(c))}</span>
            </span>
            ${reviewFlag(c) ? `<span class="mdm-file-flag">${esc(reviewFlag(c))}</span>` : ""}
          </button>
        `).join("")}
      </div>
    `;
  };

  const groupsHtml = [
    renderGroup("项目记忆", groups.projects),
    renderGroup("个人与规则", groups.user),
    renderGroup("跨项目决策", groups.decisions),
    renderGroup("历史归档", groups.archive),
  ].join("");

  const railHtml = `
    <aside class="mdm-rail ${STATE.maMdBrowsing ? "mdm-browsing" : ""}" aria-label="记忆文件">
      <button type="button" class="mdm-browse" data-ma-action="md-toggle-files" aria-controls="mdm-folder-list" aria-expanded="${Boolean(STATE.maMdBrowsing)}">
        ${typeIcon({kind:"project"})}
        <span>${STATE.maMdBrowsing ? "收起列表" : "浏览记忆"}</span>
        <span class="tnum">${q ? "找到 " : ""}${_maFlattenMdCards(idx).filter(matchCard).length} 条</span>
        ${STATE.maMdBrowsing ? _MA_SVG.chevronDown : _MA_SVG.chevronRight}
      </button>
      ${!hideRailBar ? `
        <div class="mdm-rail-bar">
          <span class="mdm-badge tnum">MEMORY.md · ${idx.memory_md_lines || 0}/${idx.memory_md_cap || 200} 行</span>
          <div class="mdm-rail-acts">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-reveal" data-mode="finder">Finder</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-reindex">刷新目录</button>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="md-open-create">+ 卡片</button>
          </div>
        </div>
      ` : ""}
      <div class="mdm-list" id="mdm-folder-list">
        ${statusFilter === "all" && !projFilter && !q ? `
          <button type="button" class="mdm-item mdm-item--toc ${selPath === "MEMORY.md" ? "on" : ""}" data-ma-action="md-select-file" data-path="MEMORY.md">
            <svg class="mdm-file-ico" aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round"><path d="M3 4h7v7H3z M14 4h7v7h-7z M3 15h7v6H3z M14 15h7v6h-7z"/></svg>
            <span class="mdm-file-labels"><span class="mdm-item-title">记忆目录</span><span class="mdm-item-meta">MEMORY.md</span></span>
          </button>
        ` : ""}
        ${groupsHtml || `
          <div class="mdm-rail-empty">
            <div>${q || projFilter || statusFilter !== "all" ? "没有匹配的记忆" : "保存后，文件会显示在这里"}</div>
            ${q ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="clear-search">清空搜索</button>` : ""}
            ${statusFilter === "needs_review" ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="md-clear-pending-filter">显示全部文件</button>` : ""}
          </div>
        `}
      </div>
    </aside>
  `;

  const sourceButton = readMode === "source" ? "" : `
    <button type="button" data-ma-action="md-set-read-mode" data-value="source">${isEnUi ? "View source" : "查看源码"}</button>`;
  const backToReading = readMode !== "source" ? "" : `
    <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-set-read-mode" data-value="rendered">${isEnUi ? "Back to text" : "返回正文"}</button>`;

  let detailHtml = "";
  if (STATE.maMdShowCreate) {
    const draft = STATE.maMdCreateDraft || {
      title: "",
      body: "",
      kind: "preference",
      project: projFilter || "",
    };
    const createTab = STATE.maMdCreateTab === "preview" ? "preview" : "edit";
    detailHtml = `
      <section class="mv2-sheet ma-sheet mdm-sheet">
        <div class="mdm-sheet-hd">
          <div>
            <h2 class="mdm-doc-title">记一条</h2>
            <p class="mdm-caption">保存为 Markdown 文件。生效后，手动连接的本机 Agent 可以引用它。</p>
          </div>
          <div class="mdm-sheet-acts">
            <div class="md-seg mdm-view-seg" role="tablist" aria-label="新建编辑与预览">
              <button type="button" class="md-seg-btn ${createTab === "edit" ? "on" : ""}" role="tab" aria-selected="${createTab === "edit" ? "true" : "false"}" data-ma-action="md-set-create-tab" data-value="edit">编辑</button>
              <button type="button" class="md-seg-btn ${createTab === "preview" ? "on" : ""}" role="tab" aria-selected="${createTab === "preview" ? "true" : "false"}" data-ma-action="md-set-create-tab" data-value="preview">预览</button>
            </div>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-cancel-create">取消</button>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ma-action="md-submit-create">保存记忆</button>
          </div>
        </div>
        ${createTab === "preview" ? `
          <article class="md-prose mdm-prose">
            ${draft.title ? `<h1>${esc(draft.title)}</h1>` : ""}
            ${_maRenderMdProse(_maStripDuplicateLeadingH1(draft.body, draft.title), {
              resolveRelativeMdLink: false,
              emptyText: "先在「编辑」里写下正文，再到这里预览。",
            })}
          </article>
        ` : `
          <div class="mdm-form">
            <input id="ma_md_new_title" class="mdm-input" type="text" value="${esc(draft.title || "")}" aria-label="记忆标题" placeholder="标题，例如「周报先写结论」" maxlength="200" />
            <div class="mdm-form-row">
              <select id="ma_md_new_kind" aria-label="记忆类型" class="mdm-input">
                <option value="preference" ${draft.kind === "preference" ? "selected" : ""}>偏好</option>
                <option value="workflow" ${draft.kind === "workflow" ? "selected" : ""}>工作流</option>
                <option value="decision" ${draft.kind === "decision" ? "selected" : ""}>决策</option>
                <option value="fact" ${draft.kind === "fact" ? "selected" : ""}>事实</option>
                <option value="commitment" ${draft.kind === "commitment" ? "selected" : ""}>承诺</option>
              </select>
              <input id="ma_md_new_proj" class="mdm-input" type="text" value="${esc(draft.project || "")}" aria-label="所属项目" placeholder="项目名，留空则通用" />
            </div>
            <textarea id="ma_md_new_body" class="mdm-textarea" aria-label="记忆正文" rows="12" placeholder="写下要记住的内容。支持 Markdown 标题、列表、引用和链接。">${esc(draft.body || "")}</textarea>
          </div>
        `}
      </section>
    `;
  } else if (selPath === "MEMORY.md") {
    const strippedToc = typeof _parseYamlFrontmatter === "function"
      ? _parseYamlFrontmatter(idx.memory_md || "").body
      : String(idx.memory_md || "").replace(/^\uFEFF?---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, "");
    const tocBody = _maLocalizeTocBody(_maStripDuplicateLeadingH1(strippedToc, "Memory"));
    const layoutChipLabel = isEnUi ? "Markdown Index" : "纯 Markdown 目录";
    const scoped = _maFlattenMdCards(idx).filter(card => !projFilter || card.project === projFilter);
    const unlinked = scoped.filter(card => card.binding_missing);
    const pending = scoped.filter(_maMdPending);
    const first = pending[0];
    const empty = !_maFlattenMdCards(idx).some((card) => card.status === "active" && card.agent_visible !== false);
    detailHtml = `
      <section class="mv2-sheet ma-sheet mdm-sheet mdm-overview">
        <div class="mdm-sheet-hd">
          <div class="mdm-hd-main">
            <h2 class="mdm-doc-title">${isEnUi ? "Memory index" : "记忆目录"}</h2>
            <div class="mdm-meta-chips">
              <span class="mdm-chip">${esc(layoutChipLabel)}</span>
              <span class="mdm-chip tnum">${idx.memory_md_lines || 0}/${idx.memory_md_cap || 200} 行</span>
              <span class="mdm-path" title="${esc(idx.root || "")}/MEMORY.md">MEMORY.md</span>
            </div>
          </div>
          <div class="mdm-sheet-acts">
            ${backToReading}
            <details class="mdm-extra">
              <summary class="md-btn md-btn--outlined md-btn--compact">更多 ${_MA_SVG.chevronDown}</summary>
              <div class="mdm-extra-choices">
                ${sourceButton}
                <button type="button" data-ma-action="md-copy-raw">复制 Markdown</button>
                <button type="button" data-ma-action="md-reveal" data-path="MEMORY.md" data-mode="editor">用编辑器打开</button>
              </div>
            </details>
          </div>
        </div>
        ${idx.legacy_notes_available && readMode !== "source" ? `
          <button type="button" class="mdm-checkline" data-ma-action="md-review-legacy" aria-haspopup="dialog">
            <span><b>${isEnUi ? "Review earlier notes" : "核对旧版手记"}</b>
            <small>${isEnUi ? "Compare original notes one at a time before saving to Markdown." : "逐条查看未关联的原文，由你决定是否存为 Markdown。"}</small></span>
            <span aria-hidden="true">›</span>
          </button>` : ""}
        ${readMode === "source"
          ? `<pre class="mdm-pre">${esc(idx.memory_md || "")}</pre>`
          : `${unlinked.length ? `
              <button type="button" class="mdm-checkline" data-ma-action="md-select-file" data-path="${esc(unlinked[0].rel_path)}">
                <span><b>${isEnUi ? `Memories with unlinked evidence · ${unlinked.length}` : `${unlinked.length} 条记忆未关联到原始依据`}</b>
                <small>${isEnUi ? "You can read them, but agents can’t use them." : "你仍可阅读，Agent 暂时无法使用。"}</small></span>
                <strong>${isEnUi ? "How to restore" : "查看恢复方法"} ${_MA_SVG.chevronRight}</strong>
              </button>` : ""}
              ${first ? `<button type="button" class="mdm-checkline" data-ma-action="md-select-file" data-path="${esc(first.rel_path)}">
                <svg aria-hidden="true" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v6m0 4h.01"/></svg>
                <span><b>${pending.length} 条记忆等你确认</b><small>${esc(first.title || first.rel_path)} · 确认前 Agent 不会使用</small></span>
                <strong>看看 ${_MA_SVG.chevronRight}</strong>
              </button>` : ""}
              ${empty && unlinked.length ? "" : empty ? `<div class="mdm-blank">
                ${typeIcon({kind:"preference"})}
                <h3>${pending.length ? "你确认后，记忆会出现在这里" : "写下第一条记忆"}</h3>
                <p>把常用偏好、项目决定或工作步骤写成 Markdown。文件保存在这台 Mac 上，可随时编辑。</p>
                <button type="button" class="md-btn md-btn--filled" data-ma-action="md-open-create">记一条</button>
              </div>` : `<article class="md-prose mdm-prose mdm-toc-prose">${_maRenderMdProse(tocBody, { stripFrontmatter: false, emptyText: "目录暂无条目。刷新目录后重试。" })}</article>`}`}
      </section>
    `;
  } else if (STATE.maMdCardLoading) {
    detailHtml = `<section class="mv2-sheet ma-sheet"><div class="ma-loading-box">正在读取 ${esc(selPath)}…</div></section>`;
  } else if (STATE.maMdCardDetail && STATE.maMdCardDetail.error) {
    detailHtml = `
      <section class="mv2-sheet ma-sheet mv2-sheet-empty">
        <strong>读取 ${esc(selPath)} 失败</strong>
        <p>${esc(STATE.maMdCardDetail.error)}</p>
        <div class="ma-empty-acts">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="md-reload-card">重试</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-select-file" data-path="MEMORY.md">返回 MEMORY.md</button>
        </div>
      </section>
    `;
  } else if (STATE.maMdCardDetail && STATE.maMdCardDetail.card) {
    const c = STATE.maMdCardDetail.card;
    const unlinked = _maMdBindingMissing(c, idx);
    const evs = unlinked ? [] : STATE.maMdCardDetail.evidence || [];
    const inArchive = String(c.rel_path || "").startsWith("archive/");
    const draftTitle = STATE.maMdEditDraft ? STATE.maMdEditDraft.title : (c.title || "");
    const draftBody = STATE.maMdEditDraft ? STATE.maMdEditDraft.body : (c.body || "");
    const confirmDel = STATE.maMdConfirmDeletePath === c.rel_path;
    const kindLbl = _MD_KIND_LABELS[c.kind] || c.kind || "记忆";
    const review = c.status === "needs_review";
    const canActivate = !unlinked && c.can_activate !== false && !c.evidence_withheld && !c.expired;
    const statusLbl = unlinked ? unlinkedLabel : c.expired ? "已过期" : c.evidence_withheld ? "依据受限"
      : _MD_STATUS_LABELS[c.status] || c.status || "生效中";
    const actionNote = unlinked ? unlinkedNote : !canActivate
      ? (c.evidence_withheld ? "原始依据已撤回或受限，Agent 无法使用。" : "这条记忆已过期、尚未生效或受限，Agent 无法使用。")
      : inArchive ? "归档后 Agent 不再使用。恢复后会重新加入记忆目录。"
      : review ? "记得对吗？你确认后，已连接的 Agent 才能用这条记忆。" : "";
    const editable = unlinked || confirmDel ? "" : 'data-ma-action="md-start-edit" tabindex="0" aria-keyshortcuts="Enter"';
    const editBody = editable ? `${editable} aria-label="${isEnUi ? "Click or press Enter to edit the text" : "点击或按回车编辑正文"}"` : "";
    const editTitle = editable ? `${editable} title="${isEnUi ? "Click or press Enter to edit the title" : "点击或按回车编辑标题"}"` : "";
    if (STATE.maMdEditing && !unlinked) {
      const editTab = STATE.maMdEditTab === "preview" ? "preview" : "edit";
      const liveTitle = draftTitle || c.title || c.rel_path;
      detailHtml = `
        <section class="mv2-sheet ma-sheet mdm-sheet">
          <div class="mdm-sheet-hd">
            <div class="mdm-hd-main">
              ${editTab === "preview" ? `<h2 class="mdm-doc-title" ${editTitle}>${esc(liveTitle)}</h2>`
                : `<input id="ma_md_ed_title" aria-label="记忆标题" class="mdm-doc-title" type="text" value="${esc(draftTitle)}" />`}
            </div>
            <div class="mdm-sheet-acts">
              ${editTab === "preview" ? "" : `<button type="button" class="md-btn md-btn--text md-btn--compact" data-ma-action="md-set-edit-tab" data-value="preview">预览</button>`}
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-cancel-edit">取消</button>
              <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ma-action="md-save-edit">保存</button>
            </div>
          </div>
          ${STATE.maMdConflictMsg ? `<div class="mdm-conflict" role="alert">
            <p>${esc(STATE.maMdConflictMsg)}</p>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ma-action="md-copy-draft">复制草稿</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-reload-card">重新加载最新版</button>
          </div>` : ""}
          ${editTab === "preview" ? `
            <article class="md-prose mdm-prose" ${editBody}>
              ${_maRenderMdProse(_maStripDuplicateLeadingH1(draftBody, liveTitle), { resolveRelativeMdLink: false })}
            </article>
          ` : `
            <div class="mdm-form">
              <textarea id="ma_md_ed_body" aria-label="记忆正文" class="mdm-textarea" rows="16">${esc(draftBody)}</textarea>
            </div>
          `}
          <div class="mdm-path">${esc(c.rel_path)} · SHA-256 ${esc(String(c.sha256 || "").slice(0, 12))}</div>
        </section>
      `;
    } else {
      const displayBody = _maStripDuplicateLeadingH1(c.body || "", c.title || "");
      const rawSource = String(STATE.maMdCardDetail.markdown_raw || c.body || "");
      detailHtml = `
        <section class="mv2-sheet ma-sheet mdm-sheet">
          <div class="mdm-sheet-hd">
            <div class="mdm-hd-main">
              <h2 class="mdm-doc-title" ${editTitle}>${esc(c.title || c.rel_path)}</h2>
              <div class="mdm-meta-chips">
                <span class="mdm-chip">${esc(kindLbl)}</span>
                <span class="mdm-chip ${review || unlinked ? "mdm-chip--warn" : ""}">${esc(statusLbl)}</span>
                ${c.project ? `<span class="mdm-chip">${esc(c.project)}</span>` : ""}
                ${c.as_of ? `<span class="mdm-chip tnum">${esc(c.as_of)}</span>` : ""}
              </div>
            </div>
            <div class="mdm-sheet-acts">
              ${backToReading}
              <details class="mdm-extra" ${confirmDel ? "hidden" : ""}>
                <summary class="md-btn md-btn--outlined md-btn--compact">更多 ${_MA_SVG.chevronDown}</summary>
                <div class="mdm-extra-choices">
                  ${sourceButton}
                  <button type="button" data-ma-action="md-copy-raw">复制 Markdown</button>
                  ${unlinked ? "" : `<button type="button" data-ma-action="md-reveal" data-path="${esc(c.rel_path)}" data-mode="editor">用编辑器打开</button>`}
                  ${!unlinked && !inArchive && !review ? `<button type="button" data-ma-action="md-archive-card" data-path="${esc(c.rel_path)}">归档</button>` : ""}
                  <button type="button" class="mdm-remove" data-ma-action="md-delete-card" data-path="${esc(c.rel_path)}">删除文件…</button>
                </div>
              </details>
            </div>
          </div>
          ${confirmDel ? `<div role="alert" class="mdm-action-note mdm-action-note--danger">
            <span>永久删除这条记忆及对应的 Markdown 文件？此操作无法撤销。</span>
            <div>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-cancel-delete">取消</button>
              <button type="button" class="md-btn md-btn--danger md-btn--compact" data-ma-action="md-delete-card" data-path="${esc(c.rel_path)}">确认删除</button>
            </div>
          </div>` : actionNote ? `<div class="mdm-action-note">
            <span>${esc(actionNote)}</span>
            <div>
              ${unlinked ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-reload-index">${isEnUi ? "Check again" : "重新检查"}</button>` : ""}
              ${!unlinked && review && !inArchive ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ma-action="md-archive-card" data-path="${esc(c.rel_path)}">归档</button>` : ""}
              ${canActivate && (review || inArchive) ? `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-ma-action="${inArchive ? "md-restore-card" : "md-approve-card"}" data-path="${esc(c.rel_path)}">${inArchive ? "恢复生效" : "没错，记住它"}</button>` : ""}
            </div>
          </div>` : ""}
          ${readMode === "source"
            ? `<pre class="mdm-pre">${esc(rawSource)}</pre>`
            : `<article class="md-prose mdm-prose" ${editBody}>${_maRenderMdProse(displayBody)}</article>`}
          ${unlinked ? "" : evs.length ? `
            <details class="mdm-ev-box" ${review || evs.some(e => e.expanded) ? "open" : ""}>
              <summary>原始依据 · ${evs.length} 条${c.evidence_ids?.length > evs.length ? "（前 12 条）" : ""}</summary>
              <ol class="mdm-ev-list">
                ${evs.map((e) => {
                  const withheld = e.restricted || e.deleted || e.missing;
                  const date = e.t_start ? new Date(Number(e.t_start)).toLocaleString("zh-CN", { hour12: false }) : "";
                  const note = e.deleted ? "原文已删除" : e.missing ? "没有找到这条原文"
                    : e.restricted ? "这条原文的访问权限已更改" : String(e.snippet || e.title || "");
                  return `<li class="mdm-ev-row">
                    <div class="mdm-ev-meta">${withheld ? "依据不可用" : esc([_maSourceLabel(e.source || "unknown"), date].filter(Boolean).join(" · "))}</div>
                    <div class="mdm-ev-snip">${esc(note)}</div>
                    ${!withheld && e.truncated && !e.expanded ? `<button type="button" class="mdm-expand" data-ma-action="md-expand-evidence" data-raw-id="${esc(e.id)}">展开原文</button>` : ""}
                    ${e.expanded && e.truncated ? `<span class="mdm-caption">仅显示前 12,000 字。</span>` : ""}
                  </li>`;
                }).join("")}
              </ol>
            </details>
          ` : `<div class="mdm-caption">${c.author === "owner" || c.author === "manual" ? "手动记录" : "本地文件"} · 没有关联的原始依据</div>`}
          <div class="mdm-path">${esc(c.rel_path)}</div>
        </section>
      `;
    }
  } else {
    detailHtml = `<section class="mv2-sheet ma-sheet"><div class="ma-loading-box">从左侧选择一个 Markdown 文件查看或编辑。</div></section>`;
  }

  return `<div class="mv2-stage mdm-stage">${railHtml}<div class="mdm-detail">${detailHtml}</div></div>`;
}
