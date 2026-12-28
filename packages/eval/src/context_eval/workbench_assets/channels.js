// ==================== View 1: Channels (Plan B 3-Column Native Reader) ====================
const CHANNEL_LABELS = {
  browser: "浏览器",
  ai_chat: "AI 对话",
  clipboard: "剪贴板",
  window: "窗口焦点",
  voice: "语音记录",
  vault: "加密资料库",
  "notes.obsidian": "Obsidian 笔记",
  "calendar.local": "日历日程",
  "dev.github": "GitHub",
  "dev.git": "Git",
  "email.local": "邮件",
  location: "位置轨迹",
};

const CHANNEL_DESCRIPTIONS_ZH = {
  browser: "无锁同步 Chrome / Arc / Safari / Brave / Edge 浏览历史、搜索词与书签，搭配 Read for Agent 扩展记录网页摘录与高亮。",
  ai_chat: "按会话整理本机 AI 工具和手动导入的对话记录。",
  clipboard: "通过 Clip for Agent 伴侣同步本机剪贴板文本、代码、链接与图片元信息，自动拦截密码管理器敏感字段。",
  window: "低功耗记录 macOS 前台窗口切换与停留时长，自动过滤密码输入框与无痕浏览窗口。",
  voice: "同步 Apple Watch / iPhone 伴随录音库，或直接导入本地音频与转写稿，本机离线语音识别模型转写不上云。",
  vault: "本机 AES-256-GCM 加密保存个人档案、证件、银行卡与 API 密钥，默认仅向 AI 暴露脱敏索引。",
  "calendar.local": "官方内置系统日历与提醒事项只读同步，采用系统原生权限按需增量读取日程与待办。",
  "notes.obsidian": "官方内置本地 Markdown 与 Obsidian 知识库只读索引与挂载，统一收敛至「知识」标签页阅读与构建星图。",
  "dev.github": "官方内置开放标准 API 与 gh CLI 集成，只读同步你的 PR、Issue 与代码提交活动。",
};

const _COLLECTOR_LABELS = {
  browser: "浏览器",
  ai_chat: "AI 对话",
  clipcontext: "剪贴板",
  clipboard: "剪贴板",
  audio: "语音记录",
  voice: "语音记录",
  window: "窗口焦点",
  calendar: "日历日程",
  obsidian: "Obsidian 知识库",
  github: "GitHub",
};

function _collectorDisplayName(collector) {
  const key = String(collector || "").trim().toLowerCase();
  return _COLLECTOR_LABELS[key] || CHANNEL_LABELS[key] || String(collector || "数据源");
}

const _PROVIDER_DISPLAY_NAMES = {
  claude_code: "Claude Code",
  "claude-code": "Claude Code",
  claude: "Claude Code",
  "grok-bot": "Grok Bot", zcode: "ZCode", "qwen-work": "千问办公", workbuddy: "WorkBuddy",
  codex: "Codex",
  cursor: "Cursor",
  antigravity: "Antigravity",
  "antigravity-cli": "Antigravity CLI",
  antigravity_cli: "Antigravity CLI",
  windsurf: "Windsurf",
  gemini_cli: "Gemini CLI",
  "gemini-cli": "Gemini CLI",
  opencode: "OpenCode",
  zed: "Zed",
  chatgpt: "ChatGPT", "claude-web": "Claude", "gemini-web": "Gemini", "deepseek-web": "DeepSeek",
  doubao: "豆包", kimi: "Kimi", qwen: "千问", yuanbao: "腾讯元宝",
};

function _providerDisplayName(raw) {
  const s = String(raw || "").trim();
  if (!s) return "AI";
  return _PROVIDER_DISPLAY_NAMES[s.toLowerCase()] || s;
}

function _chActorLabel(actor) {
  const raw = String(actor || "").trim();
  if (!raw) return "";
  const low = raw.toLowerCase();
  if (low === "self" || low === "owner" || low === "user" || low === "me") return "我";
  if (low === "assistant" || low === "ai" || low === "model" || low === "agent" || low === "bot") return "AI";
  if (low === "system") return "系统";
  if (low === "unknown") return "来源未确认";
  return raw;
}

function _formatLocaleLabel(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  const map = {
    zh: "中文",
    "zh-cn": "中文",
    "zh-hans": "中文",
    "zh-tw": "繁体中文",
    "zh-hant": "繁体中文",
    "zh-hk": "繁体中文",
    en: "英文",
    "en-us": "英文",
    "en-gb": "英文",
    ja: "日文",
    ko: "韩文",
    fr: "法文",
    de: "德文",
    es: "西班牙文",
    yue: "粤语",
  };
  return s
    .split(/[,，/\s]+/)
    .map((tok) => {
      const t = tok.trim();
      if (!t) return "";
      const low = t.toLowerCase();
      return map[low] || map[low.split("-")[0]] || t;
    })
    .filter(Boolean)
    .join(" / ");
}

function _humanizePluginConfigText(raw) {
  return String(raw || "")
    .replace(/(?:并|，)?默认\s*`?local_only`?(?:\s*(?:保存于本机|保护隐私))?/gi, "")
    .replace(/(?:存入?本机|默认|本机)?\s*\blocal_only\b/gi, "旧版受限记录");
}

const _CH_SVG = {
  calEvent: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>`,
  calCheck: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`,
  mapPin: `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-1.5px;margin-right:3px;flex:none;"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>`,
  moreDots: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/></svg>`,
  chevDown: `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-1px;margin-left:2px;"><polyline points="6 9 12 15 18 9"/></svg>`,
  gear: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>`,
  batch: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 11 12 14 22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>`,
  editPen: `<svg width="10.5" height="10.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>`,
};

// REC-276 shared channel design-system helpers
function _isStatusOnlyConnector(ch) {
  if (!ch) return false;
  if (ch.unified_into === "connectors") return true;
  const views = Array.isArray(ch.ui_views) ? ch.ui_views : [];
  return views.length > 0 && views.every(v => v === "status_only");
}

function _closeAllChannelPopovers() {
  const hadOpen = Boolean(
    STATE.showChatImportMenu
    || STATE.showVoiceMoreMenu
    || STATE.showImDetailMore
    || STATE.showAiProviderMenu
    || STATE.showAiDetailMore
    || STATE.showClipTypeMenu
    || STATE.showClipBoardMenu
    || STATE.showClipDetailMore
    || STATE.openCalRowMenuId
  );
  STATE.showChatImportMenu = false;
  STATE.showVoiceMoreMenu = false;
  STATE.showImDetailMore = false;
  STATE.showAiProviderMenu = false;
  STATE.showAiDetailMore = false;
  STATE.showClipTypeMenu = false;
  STATE.showClipBoardMenu = false;
  STATE.showClipDetailMore = false;
  STATE.openCalRowMenuId = null;
  return hadOpen;
}

function _renderChannelMetaStrip(pairs) {
  const valid = (pairs || []).filter(p => p && p[0] && p[1] !== undefined && p[1] !== null && String(p[1]).trim() !== "");
  if (!valid.length) return "";
  return `<div class="ch-meta-strip">${valid.map(([k, v, tip], idx) => `
    ${idx > 0 ? `<span class="ch-meta-dot" aria-hidden="true">·</span>` : ""}
    <span class="ch-meta-item" title="${esc(String(tip || `${k}: ${v}`))}"><span class="ch-meta-k">${esc(k)}</span><span class="ch-meta-v">${esc(String(v))}</span></span>
  `).join("")}</div>`;
}

function _restrictedRecordTag(item) {
  return item?.privacy_tier === "local_only"
    ? '<span class="ch-legacy-label" title="旧版受限记录不提供给 Agent，可在这里核对或撤回">旧版受限记录</span>'
    : "";
}

function _channelAgentNotice() {
  return '<p class="ch-agent-notice">开启采集后，手动连接的本机 Agent 可使用新记录。远程访问需单独授权。</p>';
}

const CHANNEL_ORDER = ["browser", "ai_chat", "clipboard", "window", "voice", "calendar.local", "dev.github", "vault"];

function _channelReadinessInfo(ch) {
  const docs = (STATE.channels && STATE.channels.doctors) || {};
  const src = String((ch && ch.source) || "");
  if (src === "voice") {
    const aDoc = docs.audio || {};
    const lib = aDoc.library || {};
    const inbox = aDoc.inbox || {};
    const clouds = aDoc.icloud_recordings || [];
    const pendingMeta = clouds.reduce((n, c) => n + Number(c.metadata_pending_download || 0), 0);
    const pendingAudio = clouds.reduce((n, c) => n + Number(c.audio_pending_download || 0), 0);
    const localMeta = clouds.reduce((n, c) => n + Number(c.metadata_local || 0), 0);
    if (pendingMeta > 0 || pendingAudio > 0) {
      const hint = pendingMeta > 0
        ? `iCloud 中有 ${fmtNum(pendingMeta)} 份录音清单待下载${pendingAudio > 0 ? `（${fmtNum(pendingAudio)} 段音频）` : ""}。近期录音将自动按需下载，也可在访达中对 Recordings 选择「保持下载」。`
        : `iCloud 中有 ${fmtNum(pendingAudio)} 段录音音频待下载。近期录音将自动按需拉取，也可在访达中选择「保持下载」。`;
      return {
        ready: Boolean(localMeta > 0),
        waiting: true,
        statusLabel: "待下载",
        hint,
      };
    }
    const asr = aDoc.asr || {};
    const asrReady = Boolean(asr.sherpa_onnx_installed && asr.sensevoice_ready && asr.silero_vad_ready);
    const hasInbox = Number(inbox.pending_sidecars || inbox.file_count || 0) > 0;
    const ready = Boolean(aDoc.available || lib.available || asrReady || hasInbox || localMeta);
    return {
      ready,
      statusLabel: ready ? "已就绪" : "待配置",
      hint: ready
        ? ""
        : "尚未检测到伴随录音库或离线语音模型。可直接点左上角「+ 导入」上传 .txt/.md 纪要，或在「设置」查看离线转写与录音库接入步骤。",
    };
  }
  if (src === "clipboard") {
    const cDoc = docs.clipcontext || {};
    const snap = cDoc.snapshot || {};
    const rawM = cDoc.raw_manifest || {};
    const prod = cDoc.producer || {};
    const hasArchive = Boolean(cDoc.available || snap.available || rawM.available);
    const producerStopped = Boolean(prod.checked && prod.running === false);
    if (hasArchive && producerStopped) {
      return {
        ready: false,
        statusLabel: "采集端未运行",
        hint: "检测到历史剪贴板归档，但 Clip for Agent 当前未运行。请启动 Clip for Agent.app 并在通用设置中开启「登录时启动」，避免重启后停更。",
      };
    }
    const ready = hasArchive;
    return {
      ready,
      statusLabel: ready ? "已就绪" : "待配置",
      hint: ready
        ? ""
        : "未检测到 Clip for Agent 实时快照。请先在「应用程序」启动 Clip for Agent.app 并授予 macOS 辅助功能权限后再点击同步。",
    };
  }
  if (src === "window") {
    const wDoc = docs.window || {};
    if (wDoc.accessibility_trusted === false || wDoc.accessibility_needs_permission === true) {
      return {
        ready: false,
        statusLabel: "缺少辅助功能权限",
        hint: "近期窗口采集未获得 macOS 辅助功能权限（无法读取窗口标题与 AXDocument 文档路径）。请前往「系统设置 → 隐私与安全性 → 辅助功能」重新勾选 Raw Memory。",
      };
    }
  }
  return { ready: true, statusLabel: "已就绪", hint: "" };
}

function channelDisplayName(c) {
  if (c && c.is_plugin) return c.product_name || c.source;
  return CHANNEL_LABELS[c.source] || c.product_name || c.source;
}

function channelSidebarName(c) {
  const full = String(channelDisplayName(c) || "").trim();
  if (!c || !c.is_plugin) return full;
  let short = full
    .replace(/\s*[\(（][^)）]*[\)）]\s*/g, " ")
    .replace(/\s*(?:开发活动|工作流|归档|社区)?\s*(?:连接器|插件|Connector|Plugin)\s*$/i, "")
    .replace(/^本地(?=\S{2,})/, "")
    .replace(/\s{2,}/g, " ")
    .trim();
  return short || full;
}

function _renderDerivedMemoryBadge(item, opts) {
  if (!item || typeof item !== "object") return "";
  const total = Number(item.derived_count || 0);
  if (!Number.isFinite(total) || total <= 0) return "";
  const evId = String(item.raw_id || item.id || "").trim();
  if (!evId) return "";
  const memCnt = Number(item.derived_memory_count || 0);
  const decCnt = Number(item.derived_decision_count || 0);
  const parts = [];
  if (memCnt > 0) parts.push(`${fmtNum(memCnt)} 条记忆`);
  if (decCnt > 0) parts.push(`${fmtNum(decCnt)} 条决策`);
  const detail = parts.length ? parts.join("、") : `${fmtNum(total)} 条记忆`;
  const tip = `由此原文沉淀出 ${detail}（点击前往记忆全景溯源）`;
  const label = String(item.title || item.body_text || item.text || evId).replace(/\s+/g, " ").trim().slice(0, 60);
  const compact = Boolean(opts && opts.compact);
  return `<button type="button" class="ch-derived-pill ${compact ? "is-compact" : ""}" data-ch-action="open-memory-focus" data-event-id="${esc(evId)}" data-label="${esc(label)}" title="${esc(tip)}">✦ 已沉淀 ${fmtNum(total)} 条记忆</button>`;
}

document.addEventListener("click", (ev) => {
  const focusBtn = ev.target && ev.target.closest ? ev.target.closest("[data-ch-action='open-memory-focus']") : null;
  if (focusBtn) {
    ev.preventDefault();
    ev.stopPropagation();
    _closeAllChannelPopovers();
    const evId = focusBtn.dataset.eventId || "";
    const lbl = focusBtn.dataset.label || evId;
    if (evId) {
      if (typeof navigateToMemoryFocus === "function") {
        navigateToMemoryFocus(evId, "raw", lbl);
      } else {
        location.hash = `#memory/focus/${encodeURIComponent(evId)}`;
      }
    }
    return;
  }
  if (!(ev.target instanceof Element && ev.target.closest(".pop-wrap")) && _closeAllChannelPopovers()) {
    renderChannels();
  }
});

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") {
    let changed = _closeAllChannelPopovers();
    if (STATE.editingImProjectSessionId) {
      STATE.editingImProjectSessionId = null;
      STATE.imProjectDraft = "";
      changed = true;
    }
    if (changed) renderChannels();
  }
});

function _chErrMsg(err, fallback) {
  if (err && err.detail) return String(err.detail);
  if (err && err.message) return String(err.message);
  return fallback || "请求失败";
}

async function _chFetchJson(url, opts) {
  if (typeof fetch !== "function") {
    const err = new Error("fetch unavailable");
    err.status = 0;
    throw err;
  }
  if (typeof fetchJsonChecked === "function") {
    return fetchJsonChecked(url, opts);
  }
  let fetchOpts = opts;
  if (opts && typeof opts === "object" && ("maxRetries" in opts || "maxRetryDelayMs" in opts)) {
    const { maxRetries: _mr, maxRetryDelayMs: _md, ...rest } = opts;
    fetchOpts = Object.keys(rest).length ? rest : undefined;
  }
  const response = fetchOpts ? await fetch(url, fetchOpts) : await fetch(url);
  if (!response || !response.ok) {
    let body = null;
    try { if (response && typeof response.json === "function") body = await response.json(); } catch (_) {}
    const detail = (body && typeof body === "object" && (body.detail || body.error || body.message))
      ? String(body.detail || body.error || body.message)
      : "";
    const err = new Error(detail ? `HTTP ${response ? response.status : 0}: ${detail}` : `HTTP ${response ? response.status : 0}`);
    err.status = response ? Number(response.status || 0) : 0;
    err.detail = detail;
    err.body = body;
    throw err;
  }
  return response.json();
}

// Never replace the last usable view with a service error or a malformed response.
async function _loadChannelData(url, listKey) {
  const data = await _chFetchJson(url);
  if (!Array.isArray(data?.[listKey])) throw new Error("invalid channel response");
  return data;
}

let _channelStatusSeq = 0;

async function loadChannels() {
  const seq = ++_channelStatusSeq;
  const sharedSeq = typeof _nextReqSeq === "function" ? _nextReqSeq("channels") : null;
  try {
    const data = await _loadChannelData("/api/channels/status", "channels");
    if (seq !== _channelStatusSeq) return;
    if (sharedSeq !== null && typeof _isLatestReqSeq === "function" && !_isLatestReqSeq("channels", sharedSeq)) return;
    STATE.channels = data;
  } catch (_) {
    if (seq === _channelStatusSeq) showToast("数据源状态刷新失败，请稍后重试");
    return;
  }
  renderSidebar();
  const inDebugRaw = STATE.tab === "debug" && STATE.debugSub === "raw";
  if (STATE.tab === "channels" || inDebugRaw) {
    renderChannels();
    const selCh = ((STATE.channels || {}).channels || []).find(c => c.source === STATE.selectedChannel);
    if (selCh && selCh.is_plugin) autoSelectFirstPluginSession(selCh.source);
  }
}

function selectChannel(source) {
  switchTab("channels", source);
}

function sessionsForSource(source) {
  const all = ((STATE.channels || {}).im_sessions || []);
  return source ? all.filter(s => s.source === source) : all;
}

function autoSelectFirstPluginSession(source) {
  const sessions = sessionsForSource(source);
  if (!sessions.length) return;
  if (!STATE.previewSessionId || !sessions.some(s => s.session_id === STATE.previewSessionId)) {
    openPluginSession(sessions[0].session_id);
  }
}

let _imPreviewReqSeq = 0;
let _imPreviewAbortCtrl = null;

async function openPluginSession(sessionId) {
  if (!sessionId) return;
  const reqSeq = ++_imPreviewReqSeq;
  if (_imPreviewAbortCtrl) {
    try { _imPreviewAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _imPreviewAbortCtrl = ctrl;
  const switching = STATE.previewSessionId !== sessionId;
  STATE.previewSessionId = sessionId;
  if (switching) STATE.previewMessages = [];
  STATE.showChatConfig = false;
  STATE.showChatPaste = false;
  STATE.showChatDistill = false;
  STATE.showImDetailMore = false;
  if (STATE.editingImProjectSessionId && STATE.editingImProjectSessionId !== sessionId) {
    STATE.editingImProjectSessionId = null;
    STATE.imProjectDraft = "";
  }
  if (STATE.mergeSessionId && STATE.mergeSessionId !== sessionId) STATE.mergeSessionId = null;
  STATE.previewLoading = true;
  renderChannels();
  try {
    const qs = new URLSearchParams({ limit: "40" });
    if (STATE.selectedChannel) qs.set("source", STATE.selectedChannel);
    const res = await _chFetchJson(
      `/api/channels/chat/session/${encodeURIComponent(sessionId)}/messages?` + qs.toString(),
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (reqSeq === _imPreviewReqSeq && STATE.previewSessionId === sessionId) {
      STATE.previewMessages = Array.isArray(res && res.items) ? res.items : [];
    }
  } catch (err) {
    if (err && err.name === "AbortError") return;
    console.error(err);
    if (reqSeq === _imPreviewReqSeq && STATE.previewSessionId === sessionId && typeof showToast === "function") {
      showToast("加载会话消息失败，请稍后重试");
    }
  } finally {
    if (reqSeq === _imPreviewReqSeq && STATE.previewSessionId === sessionId) {
      STATE.previewLoading = false;
      renderChannels();
    }
  }
}

function _closeChannelCopyMenu() {
  if (!_closeAllChannelPopovers()) return;
  const focusedMenu = document.activeElement?.closest(".pop-menu");
  const action = focusedMenu?.closest(".pop-wrap")?.querySelector('[aria-haspopup="menu"]')?.dataset.chAction;
  renderChannels();
  if (action) document.querySelector(`[data-ch-action="${action}"]`)?.focus({preventScroll:true});
}

function copySessionContext(sessionName) {
  if (STATE.showImDetailMore) _closeChannelCopyMenu();
  const msgs = (STATE.previewMessages || []).filter(m => m.privacy_tier === "shareable");
  if (!msgs.length) { showToast("当前对话暂无可复制的消息"); return; }
  const lines = msgs.slice(-20).map(m => `${m.actor === "self" ? "我" : (m.actor || "对方")}: ${m.text}`);
  copyTextVal(`会话「${sessionName}」（最近 ${lines.length} 条）\n\n` + lines.join("\n"), "已复制最近对话上下文到剪贴板");
}

function buildConnectorFeedListHtml(pluginCh) {
  const connectorFeeds = STATE.connectorFeeds || { counts: {}, articles: [], items: [] };
  const surf = STATE.connectorSurface || "chat";
  const lbls = (pluginCh && pluginCh.surface_labels) || {};
  const q = (STATE.sessionQuery || "").trim().toLowerCase();
  const rawFeedList = surf === "articles"
    ? (connectorFeeds.articles || [])
    : (connectorFeeds.items || []).filter(it => surf === "moments" ? it.surface === "moments" : it.surface !== "moments");
  const filteredFeeds = rawFeedList.filter(it => {
    if (!q) return true;
    return `${it.title || ""} ${it.author || ""} ${it.account_name || ""} ${it.text || ""}`.toLowerCase().includes(q);
  });
  const selFeed = filteredFeeds.find(x => x.id === STATE.connectorSelectedFeedId) || filteredFeeds[0] || null;
  const surfLabel = surf === "moments" ? (lbls.moments || "动态流") : (surf === "articles" ? (lbls.articles || "文章阅读") : (lbls.other || "收藏与其他"));
  if (!filteredFeeds.length) {
    return `<div class="empty"><strong>暂无${esc(surfLabel)}记录</strong>由已安装的社区连接器推送至本地总线后，将自动归档在此分区。</div>`;
  }
  return filteredFeeds.map(it => {
    const on = selFeed && selFeed.id === it.id;
    const metaLine = surf === "articles"
      ? `${it.account_name || surfLabel} · ${fmtNum(it.char_count || 0)} 字${(it.chunk_count || 1) > 1 ? `（拼合 ${fmtNum(it.chunk_count || 1)} 屏）` : ""}`
      : `${it.author || it.surface_label || surfLabel}${it.time_hint ? ` · ${it.time_hint}` : ""}`;
    return `<button type="button" class="mid-item ch-mid-row ${on ? "on" : ""}" data-ch-action="select-im-feed" data-feed-id="${esc(it.id)}">
      <div class="ch-mid-row-top">
        <span class="ch-mid-title">${esc(_cleanInlineDisplayText(it.title || it.author || "内容记录"))}</span>
        ${_restrictedRecordTag(it)}
      </div>
      <div class="ch-mid-preview">${esc(_cleanInlineDisplayText((it.text || "").slice(0, 120)))}</div>
      <div class="ch-mid-foot">
        <span class="ch-mid-foot-l">${esc(metaLine)}</span>
        <span class="mono">${esc(fmtTimeShort(it.last_t_start || it.t_start))}</span>
      </div>
    </button>`;
  }).join("");
}

function setSessionQuery(q) {
  STATE.sessionQuery = String(q || "");
  const listEl = document.getElementById("imMidList");
  const activeCh = ((STATE.channels || {}).channels || []).find(c => c.source === STATE.selectedChannel);
  if (listEl && STATE.channels) {
    listEl.innerHTML = (STATE.connectorSurface || "chat") === "chat"
      ? buildConnectorMidListHtml(STATE.channels, activeCh ? activeCh.source : null)
      : buildConnectorFeedListHtml(activeCh);
  } else {
    renderChannels();
  }
}

function _cleanInlineDisplayText(raw) {
  return String(raw || "")
    .replace(/\\r\\n|\\n|\\r|\\t/g, " ")
    .replace(/[\r\n\t\u21a9]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function _cleanVoiceDisplayTitle(raw) {
  const cleaned = _cleanInlineDisplayText(raw);
  const stripped = cleaned
    .replace(/^\[语音\s+\d{2,4}[-/]\d{1,2}(?:[-/]\d{1,2})?\s+\d{1,2}:\d{2}(?::\d{2})?\]\s*/, "")
    .trim();
  return stripped || cleaned;
}

function _isAllDayCalendarEvent(it) {
  if (!it || it.kind === "reminder") return false;
  const ctx = it.context || {};
  if (ctx.all_day === true || String(ctx.all_day || "").toLowerCase() === "true") return true;
  const s = Number(it.t_start || 0);
  const e = Number(it.t_end || 0);
  if (!s || !e) return false;
  if (fmtClockOnly(s) !== "00:00") return false;
  const endClk = fmtClockOnly(e);
  const spanMs = e - s;
  if (e === s) return true;
  if (endClk === "00:00" && spanMs >= 23 * 3600 * 1000) return true;
  if (endClk === "23:59" && spanMs >= 22 * 3600 * 1000) return true;
  return false;
}

function sessionAvatarLabel(s) {
  if (s.is_group) {
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>`;
  }
  const ch = Array.from(_cleanInlineDisplayText(s.session_name) || "聊")[0] || "聊";
  return esc(ch.toUpperCase());
}

function buildConnectorMidListHtml(data, sourceFilter) {
  const alCfg = data.chat_allowlist || {};
  const pmap = alCfg.project_map || {};
  const allSessions = sourceFilter ? (data.im_sessions || []).filter(s => s.source === sourceFilter) : (data.im_sessions || []);
  const q = STATE.sessionQuery.trim().toLowerCase();

  const filtered = allSessions.filter(s => {
    if (q) {
      const hay = `${_cleanInlineDisplayText(s.session_name)} ${s.session_name || ""} ${pmap[s.session_id] || s.project || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    return `<div class="empty" style="padding:36px 16px;"><strong>${allSessions.length ? "无匹配会话" : "暂无收录会话"}</strong>${allSessions.length ? "试试切换筛选条件" : "启动连接器采集进程或导入本地导出文件即可查看"}</div>`;
  }

  return filtered.map(s => {
    const isSel = STATE.batchMode
      ? Boolean((STATE.batchSelectedIds || {})[s.session_id])
      : (STATE.previewSessionId === s.session_id && !STATE.showChatConfig && !STATE.showChatPaste && !STATE.showChatDistill);
    const projVal = pmap[s.session_id] || s.project || "";
    const dispName = _cleanInlineDisplayText(s.session_name) || s.session_id || "未命名会话";
    const attrs = STATE.batchMode
      ? `type="button" role="checkbox" aria-checked="${isSel ? "true" : "false"}"`
      : `type="button"`;
    return `
      <button ${attrs} class="mid-item ${isSel ? "on" : ""}" data-ch-action="${STATE.batchMode ? "toggle-batch-session" : "open-im-session"}" data-session-id="${esc(s.session_id)}">
        ${STATE.batchMode
          ? `<span class="ch-batch-check ${isSel ? "is-checked" : ""}" aria-hidden="true">${isSel ? "✓" : ""}</span>`
          : `<div class="sess-av ch-sess-av">${sessionAvatarLabel(s)}</div>`}
        <div class="row-who">
          <div class="ch-mid-row-top">
            <span class="ch-mid-title" title="${esc(dispName)}">${esc(dispName)}</span>
            <span class="mono" style="font-size:10.5px;color:var(--muted);flex:none;">${fmtNum(s.message_count)}</span>
          </div>
          <div class="ch-mid-foot" style="justify-content:flex-start;gap:5px;margin-top:2px;">
            <span>${s.is_group ? "群聊" : "对话"}</span>
            ${projVal ? `<span style="color:var(--accent);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">· ${esc(projVal)}</span>` : ""}
          </div>
        </div>
      </button>`;
  }).join("");
}

function renderConnectorDistillDrawer(pluginCh, curSession) {
  const data = STATE.distillData || { items: [], scanned_messages: 0, pending_episodes: 0, by_kind: {} };
  const items = data.items || [];
  const checkedMap = STATE.distillChecked || {};
  const selectedCount = items.filter(it => it.can_distill !== false && checkedMap[it.raw_id]).length;
  const scopeIsAll = STATE.distillScope === "all" || !curSession;
  const scopeTitle = scopeIsAll ? `${pluginCh.product_name} · 全部会话` : (_cleanInlineDisplayText(curSession.session_name) || curSession.session_id);
  const kindOpts = [
    ["decision", "决策"],
    ["commitment", "承诺 / 待办"],
    ["workflow", "工作流"],
    ["preference", "偏好"],
    ["fact", "事实"],
    ["person", "人物关系"],
    ["episode_note", "情景摘要"],
  ];

  const cardsHtml = STATE.distillLoading
    ? `<div class="empty">正在本地扫描高信号对话…</div>`
    : (items.length
        ? `<div style="max-width:740px;margin:0 auto;display:flex;flex-direction:column;gap:12px;">
            ${items.map((it, idx) => {
              const blocked = it.can_distill === false;
              const isCk = !blocked && Boolean(checkedMap[it.raw_id]);
              const cid = `dst_${idx}`;
              const tone = it.target_type === "decision" ? "accent" : (it.target_type === "commitment" ? "amber" : (it.target_type === "workflow" ? "violet" : "sky"));
              return `
                <div class="list${isCk ? " is-selected" : ""}"${isCk ? ' style="border-color:var(--md-sys-color-accent);"' : ""}>
                  <div class="list-pad" style="display:flex;flex-direction:column;gap:8px;">
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                      <label style="display:inline-flex;align-items:center;gap:7px;cursor:pointer;font-size:12px;font-weight:600;">
                        <input type="checkbox" ${isCk ? "checked" : ""} ${blocked ? "disabled" : ""} data-ch-distill-toggle="${esc(it.raw_id)}" />
                        <span class="kind-pill ${tone}">${esc(it.signal_reason || it.kind_label)}</span>
                        <span style="color:var(--fg-2);">${esc(_cleanInlineDisplayText(it.session_name || ""))}</span>
                        <span style="color:var(--muted);font-weight:400;">· ${esc(_chActorLabel(it.actor) || "")} · ${esc(fmtTimeShort(it.t_start))}</span>
                      </label>
                      <select id="${cid}_kind" aria-label="记忆类型" ${blocked ? "disabled" : ""} style="height:28px;font-size:11.5px;">
                        ${kindOpts.map(([k, lbl]) => `<option value="${k}" ${it.target_type === k ? "selected" : ""}>${lbl}</option>`).join("")}
                      </select>
                    </div>
                    <details id="${cid}_review" ${it.reviewOpen ? "open" : ""}>
                      <summary style="cursor:pointer;color:var(--fg-2);font-size:12px;">核对原消息 ${_restrictedRecordTag(it)}</summary>
                      <div class="ch-im-body" style="margin-top:6px;white-space:pre-wrap;overflow-wrap:anywhere;">${esc(it.raw_text || it.body || "")}</div>
                    </details>
                    ${blocked ? `<div class="row" style="gap:8px;flex-wrap:wrap;">
                      <span style="font-size:12px;color:var(--muted);">已跳过受保护的原文，可在会话中查看或撤回。</span>
                      ${it.session_id ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-im-session" data-session-id="${esc(it.session_id)}">查看原会话</button>` : ""}
                    </div>` : `
                    <input id="${cid}_title" type="text" aria-label="记忆标题" maxlength="240" style="width:100%;font-size:13px;font-weight:600;" value="${esc(it.title)}" placeholder="记忆标题…" />
                    <textarea id="${cid}_body" rows="2" aria-label="记忆内容" maxlength="32000" style="width:100%;font-size:12.5px;line-height:1.5;">${esc(it.body)}</textarea>
                    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                      <input id="${cid}_proj" type="text" aria-label="归属项目" style="width:140px;height:28px;font-size:11.5px;" value="${esc(it.project || "")}" placeholder="归属项目（可选）" />
                      <select id="${cid}_scope" aria-label="记忆范围" style="height:28px;font-size:11.5px;">
                        <option value="project" ${it.scope === "project" ? "selected" : ""}>项目内生效</option>
                        <option value="global" ${it.scope === "global" ? "selected" : ""}>全局生效</option>
                        <option value="ephemeral" ${it.scope === "ephemeral" ? "selected" : ""}>短期 7 天</option>
                      </select>
                    </div>`}
                  </div>
                </div>`;
            }).join("")}
          </div>`
        : `<div class="empty" style="max-width:520px;margin:28px auto;">
            <strong>近 ${STATE.distillDays || 14} 天暂无待沉淀的高信号候选</strong>
            已沉淀过的消息会自动跳过。你可以扩大扫描范围，或一键复制对话交给 Claude / Cursor 做深度总结。
            <div style="margin-top:12px;display:flex;justify-content:center;gap:8px;flex-wrap:wrap;">
              ${!scopeIsAll ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-im-distill" data-source="${esc(pluginCh.source)}" data-scope="all" data-days="30">扫描全部会话（近 30 天）</button>` : ""}
              <button type="button" class="md-btn md-btn--filled md-btn--compact" data-action="copy-distill-prompt" data-product-name="${esc(pluginCh.product_name)}" data-session-name="${esc(curSession ? curSession.session_name : "")}">复制给 Agent 深度整理</button>
            </div>
          </div>`);

  return `
    <div class="detail-head">
      <div style="min-width:0;">
        <div style="font-size:15px;font-weight:650;display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
          <span>高信号记忆提炼</span>
          <span class="chip accent">${esc(scopeTitle)}</span>
        </div>
        <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">
          纯本地规则筛选 · 已扫描 ${fmtNum(data.scanned_messages || 0)} 条消息，筛出 ${fmtNum(items.length)} 条候选（待整理片段 ${fmtNum(data.pending_episodes || 0)} 个）
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="close-im-distill">← 返回对话</button>
        ${items.length ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="copy-distill-prompt" data-product-name="${esc(pluginCh.product_name)}" data-session-name="${esc(curSession ? curSession.session_name : "")}">复制给 Agent</button>` : ""}
        <button type="button" class="md-btn ${items.length ? "md-btn--filled" : "md-btn--tonal"} md-btn--compact" ${selectedCount ? "" : "disabled"} data-ch-action="commit-distill" data-source="${esc(pluginCh.source)}">确认沉淀 (${selectedCount})</button>
      </div>
    </div>
    <div style="padding:9px 22px;background:var(--card-2);border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;flex:none;">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <div class="md-seg" role="tablist" aria-label="扫描范围">
          ${curSession ? `<button type="button" class="md-seg-btn ${!scopeIsAll ? "on" : ""}" data-ch-action="open-im-distill" data-source="${esc(pluginCh.source)}" data-scope="session" data-days="${STATE.distillDays || 14}">当前会话</button>` : ""}
          <button type="button" class="md-seg-btn ${scopeIsAll ? "on" : ""}" data-ch-action="open-im-distill" data-source="${esc(pluginCh.source)}" data-scope="all" data-days="${STATE.distillDays || 14}">全部会话</button>
        </div>
        <div class="md-seg" role="tablist" aria-label="时间范围">
          <button type="button" class="md-seg-btn ${(STATE.distillDays || 14) === 7 ? "on" : ""}" data-ch-action="open-im-distill" data-source="${esc(pluginCh.source)}" data-scope="${scopeIsAll ? "all" : "session"}" data-days="7">近 7 天</button>
          <button type="button" class="md-seg-btn ${(STATE.distillDays || 14) === 14 ? "on" : ""}" data-ch-action="open-im-distill" data-source="${esc(pluginCh.source)}" data-scope="${scopeIsAll ? "all" : "session"}" data-days="14">近 14 天</button>
          <button type="button" class="md-seg-btn ${(STATE.distillDays || 14) === 30 ? "on" : ""}" data-ch-action="open-im-distill" data-source="${esc(pluginCh.source)}" data-scope="${scopeIsAll ? "all" : "session"}" data-days="30">近 30 天</button>
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="distill-select-all" data-on="1">全选</button>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="distill-select-all" data-on="0">清空</button>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="reload-distill" data-source="${esc(pluginCh.source)}">重新扫描</button>
      </div>
    </div>
    <div class="detail-scroll">${cardsHtml}</div>
  `;
}

function _pluginSettingIsSecret(f) {
  // Older engines and community manifests may only identify credentials by key or label.
  return Boolean(f.secret) || f.type === "password"
    || /password|passwd|passphrase|secret|apikey|accesskey|privatekey|token|credential|cookie|authorization|authheader|bearer|sessionkey/i.test(String(f.key || "").replace(/[^A-Za-z0-9]/g, ""))
    || /密码|口令|密钥|私钥|凭据|令牌|password|passphrase|secret|api[ _-]?key|access[ _-]?token/i.test(f.label || "");
}

function _secretSettingField(f, fid, warehouse = false) {
  const configured = f.configured === true;
  const attrs = warehouse ? `data-wh-cfg-field="${esc(f.key)}" data-wh-cfg-type="password"`
    : `data-plkey="${esc(f.key)}" data-pltype="password"`;
  const label = _humanizePluginConfigText(f.label || f.key);
  return `<div class="ch-tool-cfg-field ch-secret-field">
    <label for="${fid}">${esc(label)}</label>
    <input type="password" id="${fid}" ${attrs} autocomplete="new-password" spellcheck="false"
      aria-describedby="${fid}-help" placeholder="${configured ? "已保存，留空保留" : "尚未设置"}" />
    <div class="ch-secret-help">
      <span id="${fid}-help">输入新值并保存即可替换。</span>
      <label ${configured ? "" : "hidden"}><input type="checkbox" data-secret-clear aria-label="清除已保存的${esc(label)}" />清除已保存的值</label>
    </div>
  </div>`;
}

function _channelSettingsSchema(ch) {
  // Old connector manifests still describe switches the workbench no longer writes.
  const retired = new Set(["default_privacy_tier", "default_privacy", "privacy_mode", "privacy_tier", "default_allowed_tier", "local_only_domains",
    "ocr_capture_all_local_only", "notif_capture_all_local_only", "articles_default_shareable",
    "allow_sessions", "session_tiers"]);
  const fields = (Array.isArray(ch?.settings_schema) ? ch.settings_schema : []).filter(f => !retired.has(f.key));
  if (!ch?.bundled && !String(ch?.origin || "").startsWith("bundled:")) return fields;
  // The initial selection treats newlines as separators. A comma in a folder name is ordinary text.
  return fields.map(f => f.type === "string_list"
    ? { ...f, type: "text", default: Array.isArray(f.default) ? f.default : [] } : f);
}

function _chatMigrationNotice() {
  return `<div class="wh-warn-bar" role="status">旧会话规则尚未迁移，已保留原配置。请先在原连接器完成迁移，再刷新并核对排除项。</div>`;
}

function renderPluginSettingsDrawer(pluginCh) {
  if (pluginCh?.config_migration_pending) return _chatMigrationNotice();
  const schema = _channelSettingsSchema(pluginCh);
  const cfg = pluginCh.config || {};
  const ds = pluginCh.daemon_status || {};
  const acts = pluginCh.actions || [];
  const fullPlugin = ((STATE.plugins || {}).plugins || []).find(p => p.id === pluginCh.plugin_id) || {};
  const groups = {};
  schema.forEach(f => {
    const g = f.group || "连接器设置";
    if (!groups[g]) groups[g] = [];
    groups[g].push(f);
  });

  const renderField = (f) => {
    const fid = `plcfg_${safeDomId(f.key)}`;
    if (_pluginSettingIsSecret(f)) return _secretSettingField(f, fid);
    const curVal = cfg[f.key] !== undefined ? cfg[f.key] : f.default;
    const fLabel = _humanizePluginConfigText(f.label);
    const fDesc = f.description ? _humanizePluginConfigText(f.description) : "";
    if (f.type === "boolean") {
      const isOn = Boolean(curVal);
      return `<div class="cfg-row">
        <div>
          <div style="font-size:13px;font-weight:580;">${esc(fLabel)}</div>
          ${fDesc ? `<div style="font-size:11.5px;color:var(--muted);margin-top:2px;">${esc(fDesc)}</div>` : ""}
        </div>
        <button type="button" id="${fid}" class="md-switch ${isOn ? "on" : ""}" role="switch" aria-checked="${isOn ? "true" : "false"}" aria-label="${esc(fLabel)}" data-ch-action="toggle-plugin-bool" data-plkey="${esc(f.key)}" data-pltype="boolean"></button>
      </div>`;
    }
    if (f.type === "string_list") {
      const txt = Array.isArray(curVal) ? curVal.join(", ") : String(curVal || "");
      return `<div class="list-pad" style="border-top:1px solid var(--line-2);">
        <div style="font-size:12px;font-weight:600;margin-bottom:4px;">${esc(fLabel)}</div>
        ${fDesc ? `<div style="font-size:11px;color:var(--muted);margin-bottom:5px;">${esc(fDesc)}</div>` : ""}
        <input id="${fid}" data-plkey="${esc(f.key)}" data-pltype="string_list" type="text" style="width:100%;" value="${esc(txt)}" />
      </div>`;
    }
    if (f.type === "select") {
      const opts = Array.isArray(f.options) ? f.options : [];
      const curStr = String(curVal ?? "");
      const optsHtml = opts.map(opt => {
        const val = (opt && typeof opt === "object") ? String(opt.value ?? "") : String(opt ?? "");
        const rawLbl = (opt && typeof opt === "object") ? String(opt.label ?? opt.value ?? "") : String(opt ?? "");
        const lbl = _humanizePluginConfigText(rawLbl);
        return `<option value="${esc(val)}"${val === curStr ? " selected" : ""}>${esc(lbl)}</option>`;
      }).join("");
      return `<div class="list-pad" style="border-top:1px solid var(--line-2);">
        <div style="font-size:12px;font-weight:600;margin-bottom:4px;">${esc(fLabel)}</div>
        ${fDesc ? `<div style="font-size:11px;color:var(--muted);margin-bottom:5px;">${esc(fDesc)}</div>` : ""}
        <select id="${fid}" class="pl-cfg-select" data-plkey="${esc(f.key)}" data-pltype="select">${optsHtml}</select>
      </div>`;
    }
    if (f.type === "text") {
      const isListDefault = Array.isArray(f.default);
      const txt = Array.isArray(curVal) ? curVal.join("\n") : String(curVal ?? "");
      return `<div class="list-pad" style="border-top:1px solid var(--line-2);">
        <label for="${fid}" style="font-size:12px;font-weight:600;margin-bottom:4px;">${esc(fLabel)}</label>
        ${fDesc ? `<div style="font-size:11px;color:var(--muted);margin-bottom:5px;">${esc(fDesc)}</div>` : ""}
        <textarea id="${fid}" data-plkey="${esc(f.key)}" data-pltype="text"${isListDefault ? ' data-pl-array="1"' : ""} rows="2" style="width:100%;">${esc(txt)}</textarea>
      </div>`;
    }
    return `<div class="list-pad" style="border-top:1px solid var(--line-2);">
      <div style="font-size:12px;font-weight:600;margin-bottom:4px;">${esc(fLabel)}</div>
      ${fDesc ? `<div style="font-size:11px;color:var(--muted);margin-bottom:5px;">${esc(fDesc)}</div>` : ""}
      <input id="${fid}" data-plkey="${esc(f.key)}" data-pltype="string" type="text" style="width:100%;" value="${esc(String(curVal ?? ""))}" />
    </div>`;
  };

  return `
    <div class="detail-head">
      <div style="min-width:0;flex:1 1 280px;">
        <div style="font-size:15px;font-weight:650;">${esc(channelSidebarName(pluginCh))} · 连接器设置</div>
        ${_channelAgentNotice()}
      </div>
      <div style="display:flex;gap:8px;flex:none;">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="close-config">← 返回视图</button>
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ch-action="save-plugin-cfg" data-plugin-id="${esc(pluginCh.plugin_id)}">保存配置</button>
      </div>
    </div>
    <div class="detail-scroll" id="pluginDynCfgForm">
      <div style="max-width:680px;margin:0 auto;display:flex;flex-direction:column;gap:14px;">
        ${pluginCh.source === "calendar.local" && typeof hasNativeActionBridge === "function" && hasNativeActionBridge() ? (() => {
          const perms = (STATE.nativeStatus && STATE.nativeStatus.permissions) || {};
          const calOk = Boolean(perms.calendar);
          const remOk = Boolean(perms.reminders);
          const calState = perms.calendarState || "not_determined";
          const remState = perms.remindersState || "not_determined";
          return `
            <div class="list" style="border-color:color-mix(in srgb, var(--accent) 42%, var(--line));">
              <div class="list-pad" style="display:flex;flex-direction:column;gap:10px;">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                  <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
                    <strong style="font-size:13.5px;">系统日历直接同步（Raw Memory 直连）</strong>
                    <span class="chip ${calOk ? "ok" : "amber"}">日历：${calOk ? "已授权" : (calState === "write_only" ? "需完全访问" : "待授权")}</span>
                    <span class="chip ${remOk ? "ok" : ""}">提醒事项：${remOk ? "已授权" : (remState === "denied" ? "已拒绝" : "可选")}</span>
                  </div>
                </div>
                <div style="font-size:12px;color:var(--fg-2);line-height:1.55;">
                  首次同步系统日历时需授权「完全访问」。Raw Memory 只读取日程，不修改日历。记录可单独撤回。也可从下方的 <code>.ics</code> 目录导入。
                </div>
                <div style="display:flex;gap:7px;flex-wrap:wrap;">
                  <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="sync-cal-native" data-plugin-id="${esc(pluginCh.plugin_id)}">同步系统日历与提醒</button>
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-native-settings" data-pane="calendars">系统日历权限</button>
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-native-settings" data-pane="reminders">系统提醒权限</button>
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="refresh-native-status">刷新权限状态</button>
                </div>
              </div>
            </div>`;
        })() : ""}
        ${pluginCh.disclaimer ? `<div class="mem-fb-note warn" style="margin-top:0;"><strong>${pluginCh.bundled ? "权限与采集范围" : "社区连接器说明"}</strong><span>· ${esc(_humanizePluginConfigText(pluginCh.disclaimer))}</span></div>` : ""}
        ${ds.configured && (!pluginCh.separate_extension || pluginCh.enabled !== false || ds.running) ? `
          <div class="list">
            <div class="cfg-row">
              <div>
                <div style="font-size:13px;font-weight:600;">独立后台采集进程</div>
                <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">${ds.running ? `正在运行（PID ${ds.pid}），通过本地通道推送记录` : "当前已停止；点击右侧启动由连接器自行采集"}${ds.permissions_hint ? ` · ${esc(ds.permissions_hint)}` : ""}</div>
              </div>
              ${ds.running
                ? `<button type="button" class="md-btn md-btn--danger md-btn--compact" data-ch-action="toggle-plugin-daemon" data-plugin-id="${esc(pluginCh.plugin_id)}" data-start="0">停止进程</button>`
                : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="toggle-plugin-daemon" data-plugin-id="${esc(pluginCh.plugin_id)}" data-start="1">启动进程</button>`}
            </div>
            ${fullPlugin.log_tail ? `<div class="list-pad" style="border-top:1px solid var(--line-2);"><div style="font-size:11px;font-weight:600;color:var(--muted);margin-bottom:5px;">最近运行日志</div><pre class="code-pre" style="max-height:130px;">${esc(fullPlugin.log_tail)}</pre></div>` : ""}
          </div>
        ` : ""}

        ${Object.entries(groups).map(([gName, fields]) => `
          <div class="list">
            <div style="padding:9px 14px;font-size:11.5px;font-weight:650;color:var(--muted);background:var(--card-2);border-bottom:1px solid var(--line-2);">${esc(gName)}</div>
            ${fields.map(renderField).join("")}
          </div>
        `).join("")}

        ${acts.length ? `
          <div class="list">
            <div class="list-pad" style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
              <span style="font-size:12.5px;font-weight:600;">连接器快捷操作</span>
              <div style="display:flex;gap:7px;flex-wrap:wrap;">
                ${acts.map(a => `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="plugin-action" data-plugin-id="${esc(pluginCh.plugin_id)}" data-action-id="${esc(a.id)}" data-label="${esc(a.label)}" data-source="${esc(pluginCh.source)}">${esc(a.label)}</button>`).join("")}
              </div>
            </div>
          </div>
        ` : ""}
      </div>
    </div>
  `;
}

function _cleanDisplayTitle(raw) {
  const rawStr = String(raw || "").trim();
  let cleaned = rawStr
    .replace(/`+/g, "")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/\*\*/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return "未命名对话";
  const looksSliced = rawStr.length >= 90 && !/[.!?。！？…]$/.test(cleaned);
  if (looksSliced) {
    const endedClosed = /[`'")\]]$/.test(rawStr);
    if (!endedClosed && /[A-Za-z0-9_'-]$/.test(cleaned)) {
      const trimmed = cleaned
        .replace(/[\s/]+[A-Za-z0-9_'-]{1,18}$/, "")
        .replace(/[.。,;:，；：(\[（\-–—\s]+$/, "")
        .trim();
      if (trimmed.length >= 36) {
        cleaned = trimmed;
      }
    } else {
      cleaned = cleaned.replace(/[,;:，；：\-–—\s]+$/, "").trim();
    }
    if (!cleaned.endsWith("…")) cleaned += "…";
  }
  return cleaned;
}

function _bindChannelsEvents(host) {
  if (!host || host.dataset.chBound === "1") return;
  host.dataset.chBound = "1";
  host.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-ch-action]") : null;
    if (!btn || !host.contains(btn)) return;
    const act = btn.dataset.chAction;
    if (act === "open-memory-focus") return; // handled by document listener
    if (act.startsWith("browser-object") || act === "browser-raw") {
      browserObjectClick(btn, act);
    } else if (act === "voice-models") {
      openWarehouseConfig("voice");
    } else if (act === "sync-first-party") {
      triggerFirstPartyChannelSync(btn.dataset.collector || "", btn.dataset.source || "", btn);
    } else if (act === "open-config") {
      _closeAllChannelPopovers();
      STATE.showChatConfig = true;
      renderChannels();
      if (host.querySelector("#brBrowser")) host.querySelector('[data-ch-action="close-config"]')?.focus();
    } else if (act === "close-config") {
      const browser = host.querySelector("#brBrowser");
      if (!_canLeaveBrowserPolicy(browser)) return;
      _closeAllChannelPopovers();
      STATE.showChatConfig = false;
      renderChannels();
      if (browser) host.querySelector('[data-ch-action="open-config"]')?.focus();
    } else if (["ai-sources", "ai-import", "ai-compare", "ai-approve", "ai-revoke"].includes(act)) {
      _aiSourceAction(act);
    } else if (act === "ai-list-page") {
      loadAIChatSessions(Number(btn.dataset.offset));
    } else if (act === "ai-turn-page") {
      openAIChatSession(STATE.aiSelectedSessionId, false, "", Number(btn.dataset.offset));
    } else if (act === "toggle-config") {
      STATE.aiShowSources = false;
      _closeAllChannelPopovers();
      STATE.showChatConfig = !STATE.showChatConfig;
      renderChannels();
    } else if (act === "reload-all") {
      reloadAll(true);
    } else if (act === "reveal-path") {
      revealChannelPath(btn.dataset.target || "");
    } else if (act === "copy-text") {
      copyTextVal(btn.dataset.text || "", btn.dataset.toast || "已复制");
    } else if (act.startsWith("browser-") && btn.closest(".wh-browser")) {
      _browserPanelAction(btn, act);
    } else if (act === "set-raw-days") {
      setRawStreamDays(btn.dataset.source || "", Number(btn.dataset.days || 0));
    } else if (act === "set-raw-kind") {
      setRawStreamKind(btn.dataset.source || "", btn.dataset.kind || "all");
    } else if (act === "toggle-cal-row-more") {
      ev.stopPropagation();
      const eid = btn.dataset.eventId || "";
      const next = STATE.openCalRowMenuId === eid ? null : eid;
      _closeAllChannelPopovers();
      STATE.openCalRowMenuId = next;
      renderChannels();
    } else if (act === "set-clip-tab") {
      setClipboardTab(btn.dataset.tab || "saved");
    } else if (act === "set-clip-board") {
      setClipboardBoard(btn.dataset.board || "all");
    } else if (act === "toggle-clip-type-menu") {
      ev.stopPropagation();
      const next = !STATE.showClipTypeMenu;
      _closeAllChannelPopovers();
      STATE.showClipTypeMenu = next;
      renderChannels();
    } else if (act === "toggle-clip-board-menu") {
      ev.stopPropagation();
      const next = !STATE.showClipBoardMenu;
      _closeAllChannelPopovers();
      STATE.showClipBoardMenu = next;
      renderChannels();
    } else if (act === "toggle-clip-detail-more") {
      ev.stopPropagation();
      const next = !STATE.showClipDetailMore;
      _closeAllChannelPopovers();
      STATE.showClipDetailMore = next;
      renderChannels();
    } else if (act === "close-clip-detail-more") {
      if (STATE.showClipDetailMore) {
        setTimeout(() => {
          if (STATE.showClipDetailMore) {
            STATE.showClipDetailMore = false;
            renderChannels();
          }
        }, 0);
      }
    } else if (act === "toggle-clip-star") {
      toggleClipboardStar(btn.dataset.eventId || "", btn.dataset.saved === "1");
    } else if (act === "set-raw-sub") {
      setRawStreamSub(btn.dataset.source || "", btn.dataset.sub || "all");
    } else if (act === "toggle-raw-expanded") {
      toggleRawExpanded(btn.dataset.eventId || "");
    } else if (act === "promote-raw") {
      if (_closeAllChannelPopovers()) renderChannels();
      promoteRawStreamEvent(btn.dataset.eventId || "", btn.dataset.source || "");
    } else if (act === "delete-raw") {
      if (_closeAllChannelPopovers()) renderChannels();
      deleteRawStreamEvent(btn.dataset.eventId || "", btn.dataset.source || "");
    } else if (act === "promote-ai-turn") {
      promoteAIChatTurn(btn.dataset.turnId || "");
    } else if (act === "open-ai-knowledge") {
      if (typeof openKnowledgeForSession === "function") openKnowledgeForSession(btn.dataset.sessionId || "");
    } else if (act === "withdraw-ai-session") {
      withdrawAIChatSession(btn.dataset.sessionId, Number(btn.dataset.turnCount));
    } else if (act === "toggle-ai-provider-menu") {
      ev.stopPropagation();
      const next = !STATE.showAiProviderMenu;
      _closeAllChannelPopovers();
      STATE.showAiProviderMenu = next;
      renderChannels();
    } else if (act === "toggle-ai-detail-more") {
      ev.stopPropagation();
      const next = !STATE.showAiDetailMore;
      _closeAllChannelPopovers();
      STATE.showAiDetailMore = next;
      renderChannels();
    } else if (act === "pick-voice-upload") {
      document.getElementById("voiceQuickUploadInput")?.click();
    } else if (act === "pick-voice-settings-upload") {
      document.getElementById("voiceFileUpload")?.click();
    } else if (act === "toggle-voice-more") {
      ev.stopPropagation();
      const next = !STATE.showVoiceMoreMenu;
      _closeAllChannelPopovers();
      STATE.showVoiceMoreMenu = next;
      renderChannels();
    } else if (act === "verify-voice-quick") {
      if (_closeAllChannelPopovers()) renderChannels();
      verifyVoiceTranscript(btn.dataset.eventId || "", { verified: true });
    } else if (act === "unverify-voice") {
      if (_closeAllChannelPopovers()) renderChannels();
      verifyVoiceTranscript(btn.dataset.eventId || "", { verified: false });
    } else if (act === "toggle-voice-edit") {
      _closeAllChannelPopovers();
      const evId = btn.dataset.eventId || "";
      if (STATE.voiceEditingId === evId) {
        STATE.voiceEditingId = null;
        STATE.voiceEditDraft = "";
        renderChannels();
      } else {
        const items = ((STATE.rawStreamData || {}).items || []);
        const found = items.find(x => x.id === evId);
        const fullCache = STATE.rawFullTextCache || {};
        STATE.voiceEditingId = evId;
        STATE.voiceEditDraft = fullCache[evId] !== undefined ? String(fullCache[evId]) : String((found && found.body_text) || "");
        renderChannels();
        if (found && found.body_truncated && fullCache[evId] === undefined) {
          loadRawEventFullText(evId).then((fullText) => {
            if (fullText && STATE.voiceEditingId === evId) {
              STATE.voiceEditDraft = fullText;
              renderChannels();
            }
          });
        }
      }
    } else if (act === "cancel-voice-edit") {
      STATE.voiceEditingId = null;
      STATE.voiceEditDraft = "";
      renderChannels();
    } else if (act === "save-voice-verify") {
      const evId = btn.dataset.eventId || "";
      const ta = document.getElementById("voiceVerifyTextarea");
      const draftVal = ta ? ta.value : (STATE.voiceEditDraft || "");
      verifyVoiceTranscript(evId, { verified: true, verifiedText: draftVal });
    } else if (act === "open-native-settings" || act === "open-perm-primer") {
      const pane = btn.dataset.pane || "accessibility";
      const browserName = btn.dataset.browser || "";
      const customReason = btn.dataset.reason
        || (pane === "fullDiskAccess" && browserName
          ? `读取 ${browserName} 浏览历史受 macOS 系统保护，开启「完全磁盘访问」后即可自动只读同步。`
          : "");
      const continueLabel = pane === "accessibility"
        ? "刷新窗口记录"
        : (pane === "calendars" || pane === "reminders" ? "立即同步日历与提醒" : "");
      const onGranted = pane === "accessibility"
        ? () => loadSourceRawStream("window")
        : ((pane === "calendars" || pane === "reminders")
          ? () => {
              const calCh = ((STATE.channels || {}).channels || []).find(c => c.source === "calendar.local");
              if (calCh) syncCalendarViaNativeEventKit(calCh.plugin_id || "", false, true);
            }
          : null);
      if (typeof openPermissionPrimer === "function") {
        openPermissionPrimer(pane, { contextReason: customReason, continueLabel, onGranted });
      } else {
        openNativeSystemSettings(pane);
      }
    } else if (act === "refresh-native-status") {
      refreshNativeHostStatus();
    } else if (act === "sync-cal-native") {
      syncCalendarViaNativeEventKit(btn.dataset.pluginId || "", true, false);
    } else if (act === "toggle-plugin-bool") {
      const nextOn = !btn.classList.contains("on");
      btn.classList.toggle("on", nextOn);
      btn.setAttribute("aria-checked", nextOn ? "true" : "false");
    } else if (act === "save-plugin-cfg") {
      savePluginDynamicConfig(btn.dataset.pluginId || "");
    } else if (act === "toggle-plugin-daemon") {
      togglePluginDaemon(btn.dataset.pluginId || "", btn.dataset.start === "1");
    } else if (act === "toggle-im-config") {
      _closeAllChannelPopovers();
      STATE.showChatConfig = !STATE.showChatConfig;
      STATE.showChatPaste = false;
      STATE.showChatDistill = false;
      renderChannels();
    } else if (act === "toggle-im-menu") {
      ev.stopPropagation();
      const next = !STATE.showChatImportMenu;
      _closeAllChannelPopovers();
      STATE.showChatImportMenu = next;
      renderChannels();
    } else if (act === "toggle-im-detail-more") {
      ev.stopPropagation();
      const next = !STATE.showImDetailMore;
      _closeAllChannelPopovers();
      STATE.showImDetailMore = next;
      renderChannels();
    } else if (act === "start-im-proj-edit") {
      STATE.showImDetailMore = false;
      STATE.editingImProjectSessionId = btn.dataset.sessionId || "";
      STATE.imProjectDraft = btn.dataset.project || "";
      renderChannels();
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(() => {
          const inp = document.getElementById("imProjInlineInput");
          if (inp) { inp.focus(); inp.select(); }
        });
      }
    } else if (act === "cancel-im-proj-edit") {
      STATE.editingImProjectSessionId = null;
      STATE.imProjectDraft = "";
      renderChannels();
    } else if (act === "save-im-proj-inline") {
      saveImSessionProject(btn.dataset.sessionId || "", btn.dataset.projId || "imProjInlineInput");
    } else if (act === "promote-im-msg") {
      promoteImMessage(btn.dataset.msgId || "");
    } else if (act === "copy-im-msg") {
      copyImMessage(btn.dataset.msgId || "");
    } else if (act === "open-im-distill") {
      STATE.showChatImportMenu = false;
      openConnectorDistill(btn.dataset.source || "", btn.dataset.scope || "all", Number(btn.dataset.days || 14));
    } else if (act === "close-im-distill") {
      STATE.showChatDistill = false;
      renderChannels();
    } else if (act === "commit-distill") {
      commitDistilledMemories(btn.dataset.source || "");
    } else if (act === "distill-select-all") {
      distillSelectAll(btn.dataset.on === "1");
    } else if (act === "reload-distill") {
      loadConnectorDistillCandidates(btn.dataset.source || "");
    } else if (act === "run-im-dedupe") {
      STATE.showChatImportMenu = false;
      runConnectorDedupe(btn.dataset.source || "");
    } else if (act === "open-im-paste") {
      STATE.showChatImportMenu = false;
      STATE.showChatPaste = true;
      STATE.showChatConfig = false;
      STATE.showChatDistill = false;
      renderChannels();
    } else if (act === "close-im-paste") {
      STATE.showChatPaste = false;
      renderChannels();
    } else if (act === "submit-im-paste") {
      submitConnectorPaste();
    } else if (act === "pick-chat-upload") {
      STATE.showChatImportMenu = false;
      document.getElementById("chatFileInput")?.click();
    } else if (act === "open-plugins-market") {
      STATE.showChatImportMenu = false;
      _openRegularSourceDirectory();
      if (typeof renderPlugins === "function") renderPlugins();
    } else if (act === "jump-knowledge-tab") {
      STATE.showChatConfig = false;
      switchTab("knowledge");
    } else if (act === "jump-knowledge-list") {
      STATE.showChatConfig = false;
      if (typeof KN_STATE !== "undefined") {
        KN_STATE.vaultViewMode = "list";
        KN_STATE.vaultListScope = "notes";
      }
      switchTab("knowledge");
    } else if (act === "toggle-merge-im") {
      STATE.showImDetailMore = false;
      toggleMergeChatSession(btn.dataset.sessionId || "");
    } else if (act === "confirm-merge-im") {
      confirmMergeChatSession(btn.dataset.sessionId || "", btn.dataset.selectId || "", btn.dataset.nameId || "");
    } else if (act === "promote-im-feed") {
      promoteSelectedConnectorFeed(btn.dataset.feedId || "", btn.dataset.surface || "");
    } else if (act === "delete-im-feed") {
      STATE.showImDetailMore = false;
      deleteConnectorFeed(btn.dataset.feedId || "");
    } else if (act === "set-im-surface") {
      _closeAllChannelPopovers();
      setConnectorSurface(btn.dataset.surface || "chat");
    } else if (act === "toggle-batch-mode") {
      toggleBatchMode();
    } else if (act === "toggle-batch-session") {
      ev.stopPropagation();
      toggleBatchSession(btn.dataset.sessionId || "");
    } else if (act === "open-im-session") {
      openPluginSession(btn.dataset.sessionId || "");
    } else if (act === "select-im-feed") {
      STATE.connectorSelectedFeedId = btn.dataset.feedId || null;
      STATE.showChatConfig = false;
      STATE.showChatPaste = false;
      STATE.showImDetailMore = false;
      renderChannels();
    } else if (act === "batch-select") {
      batchSelectPreset(btn.dataset.source || "", btn.dataset.preset || "none");
    } else if (act === "apply-batch-project") {
      applyBatchChatProject();
    }
  });
  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element) || !host.contains(t)) return;
    if (t.id === "rawStreamSearchInput") {
      setRawStreamQuery(t.dataset.source || STATE.selectedChannel || "", t.value || "");
    } else if (t.id === "aiChatSearchInput") {
      setAIQuery(t.value || "");
    } else if (t.id === "voiceVerifyTextarea") {
      STATE.voiceEditDraft = t.value || "";
    } else if (t.id === "imSessionSearchInput") {
      setSessionQuery(t.value || "");
    } else if (t.id === "batchProjectInput") {
      STATE.batchProject = t.value || "";
    } else if (t.id === "imProjInlineInput") {
      STATE.imProjectDraft = t.value || "";
    }
  });
  host.addEventListener("keydown", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element) || !host.contains(t)) return;
    if (ev.key === "Escape" && !ev.isComposing && host.querySelector("#brBrowser") &&
        !document.querySelector('.modal-bg:not(.hidden)')) {
      ev.preventDefault();
      host.querySelector('[data-ch-action="close-config"]')?.click();
      return;
    }
    if (t.id === "imProjInlineInput") {
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.key === "Enter") {
        ev.preventDefault();
        saveImSessionProject(t.dataset.sessionId || "", "imProjInlineInput");
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        STATE.editingImProjectSessionId = null;
        STATE.imProjectDraft = "";
        renderChannels();
      }
      return;
    }
    if ((ev.key === "Enter" || ev.key === " ") && t.getAttribute("role") === "button" && t.hasAttribute("data-ch-action")) {
      ev.preventDefault();
      t.click();
    }
  });
  host.addEventListener("submit", (ev) => {
    if (ev.target.id !== "browserObjectFilters") return;
    ev.preventDefault();
    browserObjectFilters(ev.target);
  });
  host.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element) || !host.contains(t)) return;
    if (t.id === "aiArchiveFile") {
      _aiArchiveLabel(t);
      STATE.aiCoverage = null;
      STATE.aiSourceNotice = "";
      host.querySelector("#aiCoverage")?.remove();
      if (!STATE.aiSourceBusy) host.querySelector('[data-ch-action="ai-import"]')?.removeAttribute("disabled");
      const notice = host.querySelector("#aiSourceNotice");
      if (notice) notice.textContent = "";
    } else if (t.id === "browserRawKind") {
      setRawStreamKind("browser", t.value);
    } else if (t.id === "browserRawDays") {
      setRawStreamDays("browser", t.value);
    } else if (t.id === "browserRawSub") {
      setRawStreamSub("browser", t.value);
    } else if (t.matches("#browserObjectFilters select")) {
      browserObjectFilters(t.form);
    } else if (t.id === "voiceQuickUploadInput" || t.id === "voiceFileUpload") {
      uploadVoiceFile(t);
    } else if (t.id === "chatFileInput") {
      uploadChatExport(t);
    } else if (t.hasAttribute("data-ch-distill-toggle")) {
      toggleDistillItem(t.getAttribute("data-ch-distill-toggle") || "");
    }
  });
}

function renderChannels() {
  const inDebugRaw = STATE.tab === "debug" && STATE.debugSub === "raw";
  const el = inDebugRaw
    ? document.getElementById("tab-debug-raw-stage")
    : document.getElementById("tab-channels");
  if (!el) return;
  if (inDebugRaw) {
    const hiddenChEl = document.getElementById("tab-channels");
    if (hiddenChEl && hiddenChEl.innerHTML) hiddenChEl.innerHTML = "";
  } else {
    const hiddenDbgStage = document.getElementById("tab-debug-raw-stage");
    if (hiddenDbgStage && hiddenDbgStage.innerHTML) hiddenDbgStage.innerHTML = "";
  }
  _bindChannelsEvents(el);
  const data = STATE.channels;
  if (!data) {
    el.innerHTML = `
      <div class="split-pane">
        <div class="mid-col"><div class="mid-scroll">${_rmSkeletonListHtml(6)}</div></div>
        <div class="detail-col"><div class="detail-scroll">${_rmSkeletonDetailHtml("正在加载数据源状态…")}</div></div>
      </div>`;
    return;
  }

  if (!inDebugRaw && STATE.aiPairPending && STATE.tab==="channels" && STATE.selectedChannel==="ai_chat") {
    STATE.aiPairPending = false;
    if (!STATE.aiShowSources) {
      openAiPairingPanel();
      return;
    }
  }
  const all = data.channels || [];
  const isReserved = c => c.category === "reserved" || c.category === "planned";
  const alCfg = data.chat_allowlist || {};
  const pmap = alCfg.project_map || {};
  const browserDoc = (data.doctors || {}).browser || {};
  const bCfg = data.browser_config || {};
  const bBreak = data.browser_breakdown || {};
  const bKinds = bBreak.by_kind || {};
  const extPath = data.browser_ext_dist_path || "";
  const profiles = browserDoc.profiles || [];

  const activeCh = all.find(c => c.source === STATE.selectedChannel) || all.find(c => c.source === "browser") || all[0];
  const selSrc = activeCh ? activeCh.source : "browser";

  // REC-280: Obsidian human-facing browsing is unified into the Knowledge tab; direct #channels/notes.obsidian visits
  // show a compact bridge card unless inspecting a provenance deep-link or loaded raw event stream.
  if (!inDebugRaw && STATE.selectedChannel === "notes.obsidian") {
    const hasObsidianRawSelection = Boolean(
      STATE.rawJumpFocusEventId
      || (STATE.pendingJumpSource === "notes.obsidian" && STATE.pendingJumpEventId)
      || (STATE.rawStreamSource === "notes.obsidian" && STATE.rawStreamSelectedId)
    );
    if (!hasObsidianRawSelection) {
      const obsCh = all.find(c => c.source === "notes.obsidian")
        || ((data.builtin_modules || []).find(m => m.source === "notes.obsidian"))
        || {
          source: "notes.obsidian",
          product_name: "Obsidian / 本地 Markdown 知识库",
          default_privacy: "shareable",
          effective_privacy: "shareable",
          enabled: true,
          counts: { total: 0, shareable: 0, local_only: 0 },
        };
      if (STATE.showChatConfig) {
        patchInnerHtmlPreservingState(el, _renderFullCanvasSettings(obsCh));
        return;
      }
      patchInnerHtmlPreservingState(el, renderObsidianKnowledgeBridge(obsCh));
      return;
    }
  }

  // REC-279: Tool-type status_only connectors (e.g. dev.github) render a lightweight single-column
  // status + sync configuration + recent 5 links page, even when accessed via direct #channels/<source> link or when disabled.
  const exactCh = all.find(c => c.source === STATE.selectedChannel) || null;
  const builtinMatch = (data.builtin_modules || []).find(m => m.source === STATE.selectedChannel) || null;
  const pluginMatch = (data.plugins || []).find(p => p.source_namespace === STATE.selectedChannel) || null;
  const statusToolCh = _isStatusOnlyConnector(exactCh)
    ? exactCh
    : (_isStatusOnlyConnector(builtinMatch)
        ? builtinMatch
        : (_isStatusOnlyConnector(pluginMatch)
            ? { ...pluginMatch, source: pluginMatch.source_namespace, plugin_id: pluginMatch.id, product_name: pluginMatch.name, is_plugin: true }
            : null));
  if (!inDebugRaw && statusToolCh) {
    patchInnerHtmlPreservingState(el, renderToolConnectorStatusPage(statusToolCh));
    return;
  }

  if (activeCh?.source === "browser" && STATE.showChatConfig) {
    // Channel refreshes must not replace a draft or its revision while editing.
    if (!el.querySelector("#brBrowser")) {
      patchInnerHtmlPreservingState(el, renderBrowserWorkspace(activeCh));
      _checkBrowserConnection(el.querySelector("#brBrowser"));
    }
    return;
  }

  // Generic Manifest-Driven Workspace for ANY installed Community Connector Plugin!
  if (activeCh && activeCh.is_plugin) {
    const views = activeCh.ui_views || ["raw_stream"];
    if (!views.includes("im_threads")) {
      patchInnerHtmlPreservingState(el, renderRawStreamPluginWorkspace(activeCh));
      return;
    }
    const sessions = (data.im_sessions || []).filter(s => s.source === activeCh.source);
    const cur = sessions.find(s => s.session_id === STATE.previewSessionId) || sessions[0] || null;
    const curProj = cur ? (pmap[cur.session_id] || cur.project || "") : "";
    const curMid = cur ? `immerge_${cur.session_id.replace(/[^a-zA-Z0-9_-]/g, "_")}` : "";
    const curMname = cur ? `immergename_${cur.session_id.replace(/[^a-zA-Z0-9_-]/g, "_")}` : "";
    const others = cur ? sessions.filter(o => o.session_id !== cur.session_id) : [];

    const caps = new Set(activeCh.capabilities || []);
    const lbls = activeCh.surface_labels || {};
    const acts = activeCh.actions || [];
    const ds = activeCh.daemon_status || {};

    const importMenuHtml = STATE.showChatImportMenu ? `
      <div class="pop-menu" role="menu">
        ${acts.map(a => `<button type="button" role="menuitem" class="pop-item" data-action="plugin-action" data-plugin-id="${esc(activeCh.plugin_id)}" data-action-id="${esc(a.id)}" data-label="${esc(a.label)}"><span>${esc(a.label)}</span><span class="pop-item-sub">连接器</span></button>`).join("")}
        <button type="button" role="menuitem" class="pop-item" data-ch-action="open-im-distill" data-source="${esc(activeCh.source)}" data-scope="all" data-days="14"><span>提炼全部会话高信号记忆</span><span class="pop-item-sub">沉淀</span></button>
        <button type="button" role="menuitem" class="pop-item" data-ch-action="run-im-dedupe" data-source="${esc(activeCh.source)}"><span>去重清理（折叠重复回声）</span><span class="pop-item-sub">维护</span></button>
        ${caps.has("paste_import") ? `<button type="button" role="menuitem" class="pop-item" data-ch-action="open-im-paste"><span>粘贴聊天文本</span><span class="pop-item-sub">文本</span></button>` : ""}
        ${caps.has("archive_import") ? `<button type="button" role="menuitem" class="pop-item" data-ch-action="pick-chat-upload"><span>导入导出文件 / ZIP</span><span class="pop-item-sub">JSON · CSV</span></button>` : ""}
        <div class="pop-sep"></div>
        <button type="button" role="menuitem" class="pop-item" data-ch-action="open-plugins-market"><span>管理连接器</span><span class="pop-item-sub">目录</span></button>
      </div>` : "";

    let rightHtml = "";
    if (STATE.showChatConfig) {
      rightHtml = renderPluginSettingsDrawer(activeCh);
    } else if (STATE.showChatDistill) {
      rightHtml = renderConnectorDistillDrawer(activeCh, cur);
    } else if (STATE.showChatPaste) {
      rightHtml = `
        <div class="detail-head">
          <div>
            <div style="font-size:15px;font-weight:650;">粘贴对话记录</div>
            <div style="font-size:12px;color:var(--muted);margin-top:2px;">导入复制或导出的纯文本对话</div>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="close-im-paste">← 返回视图</button>
        </div>
        <div class="detail-scroll">
          <div style="max-width:680px;margin:0 auto;">
            <div class="list">
              <div class="list-pad">
                <div class="grid-2" style="margin-bottom:10px;">
                  <input id="imPasteName" type="text" placeholder="会话或群名称（选填）" />
                  <input id="imPasteProj" type="text" placeholder="归属项目（选填，如 raw-memory）" />
                </div>
                ${_chatSourceZoneField("imPasteZone")}
                <textarea id="imPasteText" rows="9" style="width:100%;" placeholder="粘贴多条带时间行的对话文本…"></textarea>
                <div style="display:flex;justify-content:space-between;align-items:center;margin-top:12px;gap:8px;flex-wrap:wrap;">
                  <span class="ch-agent-notice">导入后，手动连接的本机 Agent 可使用新记录。</span>
                  <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ch-action="submit-im-paste">解析并导入</button>
                </div>
              </div>
            </div>
          </div>
        </div>
      `;
    } else if (cur) {
      const isMerging = STATE.mergeSessionId === cur.session_id;
      const isEditingProj = STATE.editingImProjectSessionId === cur.session_id;
      const curDisplayName = _cleanInlineDisplayText(cur.session_name) || cur.session_id;
      const msgs = STATE.previewSessionId === cur.session_id ? (STATE.previewMessages || []) : [];
      const lastMsgTs = msgs.length ? msgs[msgs.length - 1].t_start : (cur.last_t_start || 0);
      const projPillHtml = isEditingProj
        ? `<span class="ch-proj-edit-wrap">
            <input id="imProjInlineInput" type="text" class="ch-proj-edit-input" aria-label="会话归属项目" data-session-id="${esc(cur.session_id)}" value="${esc(STATE.imProjectDraft !== undefined ? STATE.imProjectDraft : curProj)}" placeholder="归属项目，如 raw-memory" />
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="save-im-proj-inline" data-session-id="${esc(cur.session_id)}" data-proj-id="imProjInlineInput">保存</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="cancel-im-proj-edit">取消</button>
          </span>`
        : `<button type="button" class="ch-proj-pill ${curProj ? "" : "is-empty"}" data-ch-action="start-im-proj-edit" data-session-id="${esc(cur.session_id)}" data-project="${esc(curProj)}" title="点击编辑会话归属项目">${curProj ? `<span>${esc(curProj)}</span>${_CH_SVG.editPen}` : `+ 归属项目`}</button>`;

      rightHtml = `
        <div class="detail-head ch-dhead">
          <div class="ch-dhead-l">
            <div class="ch-dhead-title">
              <span class="ch-dhead-title-txt">${esc(curDisplayName)}</span>
              ${cur.is_group ? `<span class="chip">群聊</span>` : ""}
              ${projPillHtml}
            </div>
            <div class="ch-dhead-sub">
              <span>共 ${fmtNum(cur.message_count)} 条本机消息</span>
              ${lastMsgTs ? `<span>·</span><span>最近 ${esc(fmtTimeShort(lastMsgTs))}</span>` : ""}
            </div>
          </div>
          <div class="ch-dhead-r">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="open-im-distill" data-source="${esc(activeCh.source)}" data-scope="session" data-days="14">提炼记忆</button>
            <div class="pop-wrap">
              <button type="button" class="ch-icon-btn ${STATE.showImDetailMore ? "is-active" : ""}" data-ch-action="toggle-im-detail-more" aria-haspopup="menu" aria-expanded="${STATE.showImDetailMore ? "true" : "false"}" aria-label="会话更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
              <div class="pop-menu ${STATE.showImDetailMore ? "" : "hidden"}" role="menu" style="right:0;min-width:168px;">
                <button type="button" role="menuitem" class="pop-item" data-ch-action="start-im-proj-edit" data-session-id="${esc(cur.session_id)}" data-project="${esc(curProj)}"><span>${curProj ? "修改归属项目" : "绑定归属项目"}</span></button>
                ${others.length ? `<button type="button" role="menuitem" class="pop-item" data-ch-action="toggle-merge-im" data-session-id="${esc(cur.session_id)}"><span>${isMerging ? "取消合并会话" : "合并到其他会话"}</span></button>` : ""}
                <button type="button" role="menuitem" class="pop-item" data-action="copy-session-ctx" data-session-name="${esc(curDisplayName)}"><span>复制对话给 Agent</span></button>
                <div class="pop-sep"></div>
                <button type="button" role="menuitem" class="pop-item md-btn--danger" data-action="delete-im-session" data-session-id="${esc(cur.session_id)}" data-session-name="${esc(curDisplayName)}"><span>删除会话</span></button>
              </div>
            </div>
          </div>
        </div>

        ${isMerging ? `
          <div class="ch-inline-bar">
            <span>将「<strong>${esc(curDisplayName)}</strong>」永久合并到：</span>
            <select id="${curMid}" style="height:30px;font-size:12px;max-width:240px;">
              ${others.map(o => `<option value="${esc(o.session_id)}">${esc(_cleanInlineDisplayText(o.session_name) || o.session_id)}（${fmtNum(o.message_count)} 条）</option>`).join("")}
            </select>
            <input id="${curMname}" type="text" style="width:170px;height:30px;font-size:12px;" placeholder="合并后显示名（可选）" />
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ch-action="confirm-merge-im" data-session-id="${esc(cur.session_id)}" data-select-id="${curMid}" data-name-id="${curMname}">确认合并</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="toggle-merge-im" data-session-id="${esc(cur.session_id)}">取消</button>
          </div>` : ""}

        <div class="detail-scroll">
          ${STATE.previewLoading
            ? _rmSkeletonDetailHtml("正在加载对话内容…")
            : (msgs.length
                ? `<div class="ch-im-stream-wrap">
                    <div class="ch-im-stream">
                      ${msgs.map(m => {
                        const isSelf = String(m.actor || "").toLowerCase() === "self" || m.actor === "我";
                        const msgId = String(m.id || "");
                        return `<article class="ch-im-msg ch-hover-row ${isSelf ? "self" : ""}" data-msg-id="${esc(msgId)}">
                          <div class="ch-im-meta">
                            <span class="ch-im-meta-l">
                              <span class="ch-im-who ${isSelf ? "self" : ""}">${esc(isSelf ? "我" : (m.actor || "对方"))}</span>
                              ${m.t_start ? `<span class="ch-im-ts">${esc(fmtTimeShort(m.t_start))}</span>` : ""}
                            ${_restrictedRecordTag(m)}
                            ${_renderDerivedMemoryBadge(m, { compact: true })}
                            </span>
                            <span class="ch-hover-acts">
                              ${msgId && m.privacy_tier !== "local_only" ? `<button type="button" class="ch-ghost-btn is-primary" data-ch-action="promote-im-msg" data-msg-id="${esc(msgId)}">存为记忆</button>` : ""}
                              ${msgId ? `<button type="button" class="ch-ghost-btn" data-ch-action="copy-im-msg" data-msg-id="${esc(msgId)}">复制</button>` : ""}
                            </span>
                          </div>
                          <div class="ch-im-body">${esc(m.text)}</div>
                        </article>`;
                      }).join("")}
                    </div>
                  </div>`
                : `<div class="empty"><strong>点击左侧会话查看最近消息</strong>或者等待社区连接器推送新消息。</div>`)}
        </div>

        <div class="detail-foot">
          <span class="ch-foot-meta" title="会话编号：${esc(cur.session_id)}">${esc(channelSidebarName(activeCh))} · 共 ${fmtNum(cur.message_count)} 条消息${lastMsgTs ? ` · 最近 ${esc(fmtTimeShort(lastMsgTs))}` : ""} · 悬停消息可单条存为记忆</span>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="copy-session-ctx" data-session-name="${esc(curDisplayName)}">复制对话给 Agent</button>
        </div>
      `;
    } else {
      rightHtml = `<div class="detail-scroll"><div class="empty"><strong>${esc(activeCh.product_name)} 已就绪</strong>点左上角齿轮图标打开连接器设置，或点「⋯」导入历史记录。</div></div>`;
    }

    const connectorFeeds = STATE.connectorFeeds || { counts: {}, articles: [], items: [] };
    const wfCnt = connectorFeeds.counts || {};
    const otherCnt = (wfCnt.favorites || 0) + (wfCnt.channels || 0) + (wfCnt.miniprogram || 0);
    const hasMultiSurface = views.includes("social_feed") || views.includes("article_reader") || views.includes("other_feeds");
    const surf = hasMultiSurface ? (STATE.connectorSurface || "chat") : "chat";
    let midListHtml = buildConnectorMidListHtml(data, activeCh.source);

    if (surf !== "chat") {
      midListHtml = buildConnectorFeedListHtml(activeCh);
      const q = (STATE.sessionQuery || "").trim().toLowerCase();
      const rawFeedList = surf === "articles"
        ? (connectorFeeds.articles || [])
        : (connectorFeeds.items || []).filter(it => surf === "moments" ? it.surface === "moments" : it.surface !== "moments");
      const filteredFeeds = rawFeedList.filter(it => {
        if (!q) return true;
        return `${it.title || ""} ${it.author || ""} ${it.account_name || ""} ${it.text || ""}`.toLowerCase().includes(q);
      });
      const selFeed = filteredFeeds.find(x => x.id === STATE.connectorSelectedFeedId) || filteredFeeds[0] || null;
      if (selFeed && STATE.connectorSelectedFeedId !== selFeed.id) STATE.connectorSelectedFeedId = selFeed.id;

      if (!STATE.showChatConfig && !STATE.showChatPaste && !STATE.showChatDistill) {
        if (selFeed) {
          const fSurf = selFeed.surface || (surf === "articles" ? "articles" : "moments");
          const sLbl = surf === "articles" ? (lbls.articles || "文章阅读") : (surf === "moments" ? (lbls.moments || "动态流") : (selFeed.surface_label || lbls.other || "收藏"));
          rightHtml = `
            <div class="detail-head ch-dhead">
              <div class="ch-dhead-l">
                <div class="ch-dhead-title">
                  <span class="kind-pill ${surf === "articles" ? "sky" : (surf === "moments" ? "amber" : "violet")}">${esc(sLbl)}</span>
                  <span class="ch-dhead-title-txt">${esc(_cleanInlineDisplayText(selFeed.title || selFeed.author || "内容详情"))}</span>
                </div>
                <div class="ch-dhead-sub">
                  ${surf === "articles"
                    ? `${esc(selFeed.account_name || sLbl)} · 共 ${fmtNum(selFeed.char_count || 0)} 字（自动拼合 ${fmtNum(selFeed.chunk_count || 1)} 屏）`
                    : `${esc(selFeed.author || "作者")}${selFeed.time_hint ? ` · ${esc(selFeed.time_hint)}` : ""} · ${esc(fmtTimeShort(selFeed.t_start))}`}
                  ${_renderDerivedMemoryBadge(selFeed, { compact: true })}
                </div>
              </div>
              <div class="ch-dhead-r">
                ${_restrictedRecordTag(selFeed) || `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="promote-im-feed" data-feed-id="${esc(selFeed.id)}" data-surface="${esc(fSurf)}">存为记忆</button>`}
                <div class="pop-wrap">
                  <button type="button" class="ch-icon-btn ${STATE.showImDetailMore ? "is-active" : ""}" data-ch-action="toggle-im-detail-more" aria-haspopup="menu" aria-expanded="${STATE.showImDetailMore ? "true" : "false"}" aria-label="更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
                  <div class="pop-menu ${STATE.showImDetailMore ? "" : "hidden"}" role="menu" style="right:0;min-width:144px;">
                    <button type="button" role="menuitem" class="pop-item md-btn--danger" data-ch-action="delete-im-feed" data-feed-id="${esc(selFeed.id)}"><span>删除记录</span></button>
                  </div>
                </div>
              </div>
            </div>
            <div class="detail-scroll">
              <div class="ch-im-stream-wrap">
                <div class="ch-reading-card">${esc(selFeed.text || "（暂无正文文本）")}</div>
                ${safeExternalUrl(selFeed.url) ? `<div style="margin-top:10px;font-size:12px;"><a href="${esc(safeExternalUrl(selFeed.url))}" target="_blank" rel="noopener noreferrer">${esc(selFeed.url)}</a></div>` : (selFeed.url ? `<div style="margin-top:10px;font-size:12px;color:var(--muted);">${esc(selFeed.url)}</div>` : "")}
              </div>
            </div>
          `;
        } else {
          rightHtml = `<div class="detail-scroll"><div class="empty"><strong>该分区暂无内容</strong>启动连接器后台采集进程后，浏览产生的新内容会自动推送归档到这里。</div></div>`;
        }
      }
    }

    patchInnerHtmlPreservingState(el, `
      <div class="split-pane">
        <div class="mid-col">
          <div class="mid-head mid-head--compact ch-rail-head">
            <div class="ch-rail-top">
              <div class="ch-rail-title">
                <span class="mid-title" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(activeCh.product_name)}">${esc(channelSidebarName(activeCh))}</span>
                <span class="dot ${ds.running ? "ok" : "amber"}" title="${ds.running ? "连接器进程运行中" : "连接器进程未启动"}"></span>
              </div>
              <div class="ch-rail-acts">
                ${surf === "chat" ? `<button type="button" class="ch-icon-btn ${STATE.batchMode ? "is-active" : ""}" data-ch-action="toggle-batch-mode" aria-pressed="${STATE.batchMode ? "true" : "false"}" aria-label="${STATE.batchMode ? "退出批量管理" : "批量管理"}" title="${STATE.batchMode ? "退出批量管理" : "批量管理"}">${_CH_SVG.batch}</button>` : ""}
                <button type="button" class="ch-icon-btn ${STATE.showChatConfig ? "is-active" : ""}" data-ch-action="toggle-im-config" aria-label="连接器设置" title="连接器设置">${_CH_SVG.gear}</button>
                <div class="pop-wrap">
                  <button type="button" class="ch-icon-btn ${STATE.showChatImportMenu ? "is-active" : ""}" data-ch-action="toggle-im-menu" aria-haspopup="menu" aria-expanded="${STATE.showChatImportMenu ? "true" : "false"}" aria-label="更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
                  ${importMenuHtml}
                </div>
                <input id="chatFileInput" type="file" accept=".json,.jsonl,.csv,.txt,.md,.html,.htm,.zip" style="display:none;" />
              </div>
            </div>
            ${hasMultiSurface ? `
              <div class="md-seg" role="tablist" aria-label="内容分区" style="width:100%;display:grid;grid-template-columns:repeat(4,1fr);">
                <button type="button" class="md-seg-btn ${surf === "chat" ? "on" : ""}" data-ch-action="set-im-surface" data-surface="chat">${esc(lbls.chat || "会话")} ${sessions.length}</button>
                <button type="button" class="md-seg-btn ${surf === "moments" ? "on" : ""}" data-ch-action="set-im-surface" data-surface="moments">${esc(lbls.moments || "动态")}${wfCnt.moments ? ` ${wfCnt.moments}` : ""}</button>
                <button type="button" class="md-seg-btn ${surf === "articles" ? "on" : ""}" data-ch-action="set-im-surface" data-surface="articles">${esc(lbls.articles || "文章")}${wfCnt.articles ? ` ${wfCnt.articles}` : ""}</button>
                <button type="button" class="md-seg-btn ${surf === "other" ? "on" : ""}" data-ch-action="set-im-surface" data-surface="other">${esc(lbls.other || "其他")}${otherCnt ? ` ${otherCnt}` : ""}</button>
              </div>
            ` : ""}
            <div class="ch-search-row">
              <input id="imSessionSearchInput" type="text" value="${esc(STATE.sessionQuery)}" placeholder="搜索会话、标题或正文…" />
            </div>
            ${surf === "chat" && STATE.batchMode ? (() => {
              const selCount = Object.values(STATE.batchSelectedIds || {}).filter(Boolean).length;
              return `
                <div class="ch-batch-bar">
                  <div class="ch-batch-head">
                    <span>已选 <strong>${selCount}</strong> 个会话</span>
                    <div class="ch-batch-links">
                      <button type="button" class="ch-batch-link" data-ch-action="batch-select" data-source="${esc(activeCh.source)}" data-preset="visible">全选当前</button>
                      <button type="button" class="ch-batch-link" data-ch-action="batch-select" data-source="${esc(activeCh.source)}" data-preset="groups">仅选群聊</button>
                      <button type="button" class="ch-batch-link is-muted" data-ch-action="batch-select" data-source="${esc(activeCh.source)}" data-preset="none">清空</button>
                    </div>
                  </div>
                  <input id="batchProjectInput" type="text" style="width:100%;height:28px;font-size:11.5px;" value="${esc(STATE.batchProject || "")}" aria-label="批量绑定项目" placeholder="项目名称" maxlength="160" />
                  <div class="ch-batch-acts">
                    <button type="button" class="md-btn md-btn--tonal md-btn--compact" ${selCount ? "" : "disabled"} data-ch-action="apply-batch-project">绑定项目</button>
                  </div>
                </div>`;
            })() : ""}
          </div>
          <div class="mid-scroll" id="imMidList">${midListHtml}</div>
        </div>
        <div class="detail-col">${rightHtml}</div>
      </div>
    `);
  } else if (activeCh && isReserved(activeCh)) {
    el.innerHTML = `
      <div style="flex:1;overflow-y:auto;">
        <div class="canvas-pad" style="display:flex;flex-direction:column;gap:14px;">
          <div class="hero-card">
            <div>
              <div class="hero-title">
                <span>${esc(channelDisplayName(activeCh))}</span>
                <span class="chip">预留槽位</span>
              </div>
              <div class="hero-desc">${esc(CHANNEL_DESCRIPTIONS_ZH[activeCh.source] || activeCh.description)}</div>
            </div>
            <div class="hero-actions">
              <button type="button" class="md-btn md-btn--filled" data-ch-action="open-plugins-market">查看可用连接器</button>
            </div>
          </div>
          <div class="list">
            <div class="cfg-row">
              <div>
                <div style="font-size:13px;font-weight:560;">预留命名空间</div>
                <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">安装并启用匹配该命名空间的社区连接器后，本槽位将自动升级为实时数据流</div>
              </div>
              <span class="chip mono">${esc(activeCh.source)}</span>
            </div>
            ${_channelAgentNotice()}
          </div>
        </div>
      </div>
    `;
  } else if (activeCh) {
    patchInnerHtmlPreservingState(el, renderRawStreamPluginWorkspace(activeCh));
  }
}

function togglePlannedChannels() {
  STATE.showPlannedChannels = !STATE.showPlannedChannels;
  renderSidebar();
}

async function toggleBrowserPanel() {
  STATE.showBrowserPanel = !STATE.showBrowserPanel;
  renderChannels();
  if (STATE.showBrowserPanel) await loadBrowserRecent();
}

let _browserRecentSeq = 0;
let _browserRecentAbortCtrl = null;

async function loadBrowserRecent() {
  if (typeof fetch !== "function") return;
  const seq = ++_browserRecentSeq;
  if (_browserRecentAbortCtrl) {
    try { _browserRecentAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _browserRecentAbortCtrl = ctrl;
  try {
    const data = await _chFetchJson(
      "/api/channels/browser/recent?limit=12",
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (seq !== _browserRecentSeq) return;
    if (!Array.isArray(data?.items)) throw new Error();
    STATE.browserRecent = data.items;
    renderChannels();
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _browserRecentSeq) return;
    showToast("浏览器记录加载失败，请检查本机服务后重试。");
  } finally {
    if (_browserRecentAbortCtrl === ctrl) _browserRecentAbortCtrl = null;
  }
}

function browserRules(prefix) {
  const field = id => document.getElementById(prefix + id);
  const dwell = field("MinDwell");
  if (!dwell || dwell.value === "" || !dwell.checkValidity()) {
    dwell?.focus();
    throw new Error("历史访问最短时长请填 0 到 600000 之间的整数");
  }
  const domains = id => {
    const input = field(id);
    const values = input.value.split(/[,，\n]/).map(x => x.trim().toLowerCase()).filter(Boolean);
    if (values.some(x => !x.replace(/^\*\./, "").replace(/\./g, "") || /[\s\\%/?#@*]/.test(x.replace(/^\*\./, "")))) {
      input.focus();
      throw new Error("请只填写域名，去掉协议、路径和空格");
    }
    return [...new Set(values)];
  };
  return {
    blocked_domains: domains("Blocked"),
    local_only_domains: [],
    sync_bookmarks: field("SyncBm").checked,
    sync_search_queries: field("SyncSearch").checked,
    min_dwell_ms: Number(dwell.value),
  };
}

async function _browserPanelAction(btn, act) {
  const panel = btn.closest(".wh-browser");
  if (act === "browser-copy-page" || act === "browser-copy-path") return copyTextVal(btn.dataset.value || "chrome://extensions", "已复制");
  if (act === "browser-reload" && !_canLeaveBrowserPolicy(panel)) return;
  const focused = document.activeElement === btn;
  if (act === "browser-save") await saveBrowserConfig(panel);
  else if (act === "browser-check" || act === "browser-reload") await _checkBrowserConnection(panel, act === "browser-reload");
  else return;
  // A pending request disables the trigger and can replace it entirely.
  // Restore only lost focus, never a user's newly selected control.
  if (!focused || !panel.isConnected || document.activeElement !== document.body) return;
  const action = panel.id === "whBrowser" ? "data-wh-cfg-action" : "data-ch-action";
  const next = panel.querySelector(`[${action}="${act}"]:not(:disabled):not([hidden])`)
    || panel.querySelector(".wh-br-reload:not([hidden])")
    || panel.querySelector(".wh-br-check");
  next?.focus();
}

function _validBrowserPolicy(data) {
  const cfg = data?.config;
  const domains = list => Array.isArray(list) && list.every(d => typeof d === "string" && d.trim());
  return typeof data?.revision === "string" && data.revision.trim() && cfg && !cfg.config_error &&
    domains(cfg.blocked_domains) && (cfg.local_only_domains === undefined || domains(cfg.local_only_domains)) &&
    typeof cfg.sync_bookmarks === "boolean" && typeof cfg.sync_search_queries === "boolean" &&
    Number.isInteger(cfg.min_dwell_ms) && cfg.min_dwell_ms >= 0 && cfg.min_dwell_ms <= 600000;
}

function _canLeaveBrowserPolicy(panel) {
  if (!panel?.dataset.dirty) return true;
  if (panel.dataset.saving) return confirm("浏览器隐私规则正在保存，离开后仍可能生效。确定离开吗？");
  return confirm("浏览器隐私规则尚未保存。确定放弃本次修改吗？");
}

function _leaveBrowserSettings(tab, channel) {
  if (STATE.warehouseConfigSource === "browser" && tab !== "warehouse" && !closeWarehouseConfig()) return false;
  const panel = document.getElementById("brBrowser");
  if (!panel || (tab === STATE.tab && !channel)) return true;
  if (!_canLeaveBrowserPolicy(panel)) return false;
  STATE.showChatConfig = false;
  panel.remove();
  return true;
}

window.addEventListener("beforeunload", ev => {
  if (!document.querySelector(".wh-browser[data-dirty]")) return;
  ev.preventDefault();
  ev.returnValue = true;
});

function _updateBrowserSync(panel, container = panel.closest("#whConfigModalBody")) {
  const sync = container?.querySelector('[data-wh-cfg-action="sync-one"]');
  if (!sync) return;
  // Manual sync uses the saved policy on disk, never the text being edited.
  sync.disabled = panel.getAttribute("aria-busy") === "true" || !!panel.dataset.dirty || !!panel.dataset.blocked;
  sync.title = panel.dataset.dirty ? "请先保存隐私规则" : panel.dataset.blocked ? "请先重新检测隐私配置" : "";
}

function _browserBusy(panel, busy) {
  panel.setAttribute("aria-busy", String(busy));
  _updateBrowserSync(panel);
  panel.querySelector(".wh-br-check").disabled = busy;
  const fields = panel.querySelector("fieldset");
  if (!fields) return;
  fields.disabled = busy || !panel.dataset.revision;
  // Keep domain fields selectable so a draft can be copied before reloading.
  for (const input of fields.querySelectorAll("input, button")) {
    if (input.type === "text") input.readOnly = !!panel.dataset.blocked;
    else input.disabled = !!panel.dataset.blocked;
  }
  panel.querySelector(".wh-br-reload").disabled = busy;
}

function _browserConflict(panel) {
  panel.dataset.blocked = "conflict";
  panel.querySelector(".wh-br-result").textContent = "规则冲突，草稿已保留。请复制修改后再重载。";
  panel.querySelector(".wh-br-reload").hidden = false;
}

async function saveBrowserConfig(panel) {
  const fields = panel?.querySelector("fieldset");
  if (!fields || fields.disabled || !panel.dataset.revision || panel.dataset.blocked) return;
  const result = panel.querySelector(".wh-br-result");
  let body;
  try {
    body = browserRules(panel.dataset.prefix);
  } catch (e) {
    result.textContent = e.message;
    return;
  }
  body.revision = panel.dataset.revision;
  panel.dataset.saving = "1";
  _browserBusy(panel, true);
  result.textContent = "正在保存…";
  try {
    const data = await _chFetchJson("/api/channels/browser/config", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    });
    if (!panel.isConnected) return;
    if (data?.config?.config_error) {
      panel.dataset.blocked = "invalid";
      result.textContent = "无法保存。请检查本机服务和隐私配置后重新检测。";
    } else if (!_validBrowserPolicy(data)) {
      panel.dataset.blocked = "invalid";
      result.textContent = "无法确认保存结果。草稿已保留，请重新检测。";
    } else {
      _applyBrowserPolicy(panel, data);
      panel.querySelector(".wh-br-result").textContent = "已保存，对后续采集生效";
    }
  } catch (err) {
    if (!panel.isConnected) return;
    if (err && err.status === 409) return _browserConflict(panel);
    if (err && (err.status === 503 || err.body?.config?.config_error)) {
      panel.dataset.blocked = "invalid";
      result.textContent = "无法保存。请检查本机服务和隐私配置后重新检测。";
    } else if (err && (err.status > 0 || typeof err.body?.detail === "string")) {
      result.textContent = typeof err.body?.detail === "string"
        ? err.body.detail
        : (err.detail || "保存失败，请检查输入后重试。");
    } else {
      panel.dataset.blocked = "invalid";
      result.textContent = "无法确认保存结果。请检查本机服务后重新检测。";
    }
  } finally {
    delete panel.dataset.saving;
    _browserBusy(panel, false);
  }
}

function _copyTextExecFallback(text) {
  const previous = document.activeElement;
  let ta = null;
  try {
    ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus({ preventScroll: true });
    ta.select();
    if (typeof ta.setSelectionRange === "function") {
      ta.setSelectionRange(0, text.length);
    }
    return Boolean(typeof document.execCommand === "function" && document.execCommand("copy"));
  } catch (_) {
    return false;
  } finally {
    const restore = ta && document.activeElement === ta;
    if (ta && ta.parentNode) ta.parentNode.removeChild(ta);
    if (restore && previous?.isConnected) previous.focus({ preventScroll: true });
  }
}

function copyTextVal(val, msg) {
  const text = String(val || "");
  const okMsg = msg || "已复制";
  const clip = typeof navigator !== "undefined" && navigator.clipboard;
  if (clip && typeof clip.writeText === "function") {
    try {
      const p = clip.writeText(text);
      if (p && typeof p.then === "function") {
        p.then(() => showToast(okMsg)).catch(() => {
          showToast(_copyTextExecFallback(text) ? okMsg : "复制失败");
        });
        return;
      }
      showToast(okMsg);
      return;
    } catch (_) {
      // Fall through to execCommand fallback below.
    }
  }
  showToast(_copyTextExecFallback(text) ? okMsg : "复制失败");
}

// Default browser sync drains unseen visits after an outage. An explicit
// since_days would instead discard the older part of that gap.
function channelSyncOptions(collector) {
  return collector === "browser" ? { collector } : { collector, since_days: 14.0 };
}

// An HTTP success only means that the collector returned a report.
function channelSyncIssue(report) {
  if (!report || typeof report.status !== "string") return "未收到同步结果，请重试";
  if (report.has_gaps || report.skipped_errors || report.errors?.length ||
      !["ok", "idle"].includes(report.status)) return "同步未完成，请检查数据源状态";
  return "";
}

async function triggerChannelSync(collector, btnEl) {
  if (btnEl) {
    if (!btnEl.dataset.origLabel) btnEl.dataset.origLabel = (btnEl.textContent || "").trim() || "立即同步";
    btnEl.disabled = true;
    btnEl.textContent = "同步中…";
  }
  try {
    const res = await _chFetchJson("/api/channels/sync", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(channelSyncOptions(collector)),
    });
    const rep = (res && res.report) || {};
    await loadChannels();
    const issue = channelSyncIssue(rep);
    if (issue) return showToast(issue);
    showToast(`${_collectorDisplayName(collector)} 同步完成 · 新增 ${rep.created || 0} 条，已有 ${rep.existing || 0} 条`);
  } catch (e) {
    showToast(`同步失败: ${e}`);
  } finally {
    if (btnEl) { btnEl.disabled = false; btnEl.textContent = btnEl.dataset.origLabel || "立即同步"; }
  }
}

async function _chatImport(path, payload) {
  let result;
  try {
    result = await _chFetchJson("/api/channels/chat/" + path, {
      maxRetries: 0, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
  } catch (err) {
    if (err?.status) throw new Error(typeof err.body?.detail === "string"
      ? err.body.detail : "导入失败，请检查文件格式与大小。");
    throw new Error("连接中断，请检查本机服务并核对导入记录。");
  }
  const report = result.report || result;
  const count = Number(report.created);
  if (!Number.isInteger(count) || count < 0 || (report.status && report.status !== "ok")) {
    throw new Error("未收到完整的导入结果，请查看导入记录。");
  }
  return [`新增 ${fmtNum(count)} 条`, report.updated ? `更新 ${fmtNum(report.updated)} 条` : "",
    report.existing ? `重复 ${fmtNum(report.existing)} 条` : "",
    report.deleted_skipped ? `跳过已撤回 ${fmtNum(report.deleted_skipped)} 条` : ""].filter(Boolean).join(" · ");
}

async function _chatFilePayload(file) {
  if (!file?.size) throw new Error("请选择非空的聊天导出文件。");
  if (file.size > 50 * 1024 * 1024) throw new Error("请选择不超过 50 MB 的文件。");
  if (!/\.(?:jsonl?|csv|txt|md|html?|zip)$/i.test(file.name)) throw new Error("不支持这个格式，请核对文件后缀。");
  // Keep archive/legacy text bytes intact. file.text() would irreversibly replace GB18030/UTF-16.
  const dataUrl = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = reader.onabort = () => reject(new Error("未能读取文件，请重新选择。"));
    reader.readAsDataURL(file);
  });
  return { filename: file.name, content_b64: dataUrl.split(",", 2)[1] || "" };
}

async function uploadChatExport(input) {
  if (!input?.files?.length) return;
  try {
    showToast(await _chatImport("upload", await _chatFilePayload(input.files[0])));
    await loadChannels();
  } catch (error) {
    showToast(error.message);
  } finally { input.value = ""; }
}

function _chatSourceZoneField(id) {
  let localZone = "";
  try { localZone = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (_) {}
  const example = localZone ? `系统时区（${localZone}）` : "系统时区";
  return `<label class="ch-paste-zone" for="${id}">原始时区
    <input id="${id}" name="source_timezone" type="text" list="${id}List" maxlength="96"
      placeholder="${esc(example)}" aria-describedby="${id}Help" autocomplete="off" spellcheck="false">
    <datalist id="${id}List">
      ${["UTC", "Asia/Shanghai", "Asia/Tokyo", "America/Los_Angeles", "America/New_York", "Europe/London"].map(t => `<option value="${t}"></option>`).join("")}
    </datalist>
    <span id="${id}Help" class="settings-row-s">留空按系统时区。可填城市时区或 UTC+08:00，原文中的时区偏移优先。</span>
  </label>`;
}

function _chatSourceZone(id) {
  const zone = document.getElementById(id)?.value.trim();
  return zone ? {source_timezone: zone} : {};
}

function _chatImportedTime(item) {
  const match = /^(\d{4}-\d\d-\d\d)T(\d\d:\d\d)(?::\d\d)?([+-]\d\d:\d\d)$/.exec(String(item.source_time || ""));
  return match ? `${match[1]} ${match[2]} UTC${match[3]}` : fmtTimeShort(item.t_start);
}

async function submitConnectorPaste() {
  const text = document.getElementById("imPasteText")?.value || "";
  const session_name = document.getElementById("imPasteName")?.value?.trim() || null;
  const project = document.getElementById("imPasteProj")?.value?.trim() || null;
  if (!text.trim()) { showToast("请先粘贴聊天记录文本"); return; }
  try {
    showToast(await _chatImport("paste", { text, session_name, project, ..._chatSourceZone("imPasteZone") }));
    STATE.showChatPaste = false;
    await loadChannels();
  } catch (error) { showToast(error.message); }
}

function _chatImportPanel() {
  return `<section id="whChatImport" class="ch-import-panel" aria-label="手工导入聊天记录">
    <p class="ch-agent-notice">只导入你选中的文件或粘贴的文字。手动连接的本机 Agent 可使用新记录。不会连接聊天客户端或开启后台采集。</p>
    <div class="md-seg" role="group" aria-label="导入方式">
      <button type="button" class="md-seg-btn on" data-import-view="file" aria-pressed="true">导入文件</button>
      <button type="button" class="md-seg-btn" data-import-view="paste" aria-pressed="false">粘贴文字</button>
      <button type="button" class="md-seg-btn" data-import-view="history" aria-pressed="false">查看与撤回</button>
    </div>
    <form data-import-pane="file">
      <label class="ch-chat-picker">选择聊天导出文件
        <span id="whChatFormats" class="settings-row-s">支持 JSON、JSONL、CSV、TXT、MD、HTML、ZIP，单个文件不超过 50 MB。</span>
        <input required aria-describedby="whChatFormats" type="file" accept=".json,.jsonl,.csv,.txt,.md,.html,.htm,.zip" />
      </label>
      <button type="submit" class="md-btn md-btn--filled md-btn--compact">导入所选文件</button>
    </form>
    <form data-import-pane="paste" hidden>
      <label>会话名称<input type="text" maxlength="160" name="session" placeholder="选填" autocomplete="off" /></label>
      ${_chatSourceZoneField("whPasteZone")}
      <label>聊天文字<textarea required rows="5" maxlength="2000000" name="text" placeholder="小林 2026/12/25 14:30&#10;下周二开项目会" spellcheck="false"></textarea></label>
      <button type="submit" class="md-btn md-btn--filled md-btn--compact">导入粘贴内容</button>
    </form>
    <section data-import-pane="history" aria-label="手工导入记录" hidden></section>
    <p class="ch-import-result" role="status" aria-live="polite"></p>
  </section>`;
}

function _bindChatImport(panel) {
  const status = panel.querySelector('[role="status"]');
  const history = panel.querySelector('[data-import-pane="history"]');
  const message = (text, failed = false) => {
    status.textContent = text;
    status.classList.toggle("is-error", failed);
  };
  const busy = value => {
    panel.setAttribute("aria-busy", String(value));
    panel.querySelectorAll("button, input, textarea").forEach(el => { el.disabled = value; });
  };
  const addRows = async (before = null) => {
    message("正在读取导入记录…");
    const url = "/api/channels/chat/manual-imports" + (before ? "?before=" + encodeURIComponent(before) : "");
    const result = await _chFetchJson(url);
    if (!Array.isArray(result.items)) throw new Error();
    if (!before) history.replaceChildren();
    history.querySelector("[data-import-more]")?.remove();
    const start = history.children.length;
    history.insertAdjacentHTML("beforeend", result.items.map(it => `
      <article>
        <div><strong>${esc(it.session === "pasted_chat" ? "粘贴的聊天记录" : it.session || "手工导入")}</strong> ${_restrictedRecordTag(it)}
          <div class="settings-row-s">${esc(it.actor || "")} · ${esc(_chatImportedTime(it))}</div>
          <p>${esc(it.preview || "")}</p>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-import-withdraw="${esc(it.id)}">撤回</button>
      </article>`).join(""));
    if (result.next) history.insertAdjacentHTML("beforeend",
      `<button type="button" class="md-btn md-btn--text" data-import-more="${esc(String(result.next))}">显示更早的记录</button>`);
    message(history.children.length ? "按导入时间排列。撤回不会修改原始导出文件。" : "还没有手工导入的聊天记录。");
    return before && history.children[start]?.querySelector("button");
  };
  panel.addEventListener("submit", async ev => {
    ev.preventDefault();
    if (panel.getAttribute("aria-busy") === "true") return;
    const form = ev.target;
    const file = form.dataset.importPane === "file";
    const submit = form.querySelector("button");
    busy(true);
    message("正在导入，请稍候…");
    try {
      const payload = file ? await _chatFilePayload(form.querySelector("input").files[0])
        : { text: form.elements.namedItem("text").value, session_name: form.elements.namedItem("session").value.trim() || null,
            ..._chatSourceZone("whPasteZone") };
      const result = await _chatImport(file ? "upload" : "paste", payload);
      form.reset();
      message(result);
      await loadWarehouse(true);
    } catch (error) {
      message(error.message || "导入失败，请重试。", true);
    } finally {
      busy(false);
      if (submit.isConnected && document.activeElement === document.body) submit.focus();
    }
  });
  panel.addEventListener("click", async ev => {
    const btn = ev.target.closest("button");
    if (!btn || btn.type === "submit" || panel.getAttribute("aria-busy") === "true") return;
    const view = btn.dataset.importView;
    if (view) {
      panel.querySelectorAll("[data-import-view]").forEach(node => {
        node.classList.toggle("on", node === btn);
        node.setAttribute("aria-pressed", String(node === btn));
      });
      panel.querySelectorAll("[data-import-pane]").forEach(pane => { pane.hidden = pane.dataset.importPane !== view; });
      message("");
      if (view !== "history") return;
      history.replaceChildren();
    }
    let focus = btn;
    if (btn.dataset.importWithdraw && !confirm("撤回这条导入记录？关联记忆将停止使用，原始导出文件不变。")) return;
    busy(true);
    try {
      if (btn.dataset.importWithdraw) {
        const id = btn.dataset.importWithdraw;
        const removed = await _chFetchJson("/api/channels/source/event/" + encodeURIComponent(id), {method:"DELETE"});
        if (removed.deleted_id !== id) throw new Error();
        btn.closest("article")?.remove();
        focus = history.querySelector("button") || panel.querySelector('[data-import-view="history"]');
        message(history.children.length ? "已撤回这条记录。" : "已撤回，暂无其他导入记录。");
        await loadWarehouse(true);
      } else {
        focus = await addRows(btn.dataset.importMore) || btn;
      }
    } catch (_) { message("未能确认操作结果，请重新查看导入记录。", true); }
    finally {
      busy(false);
      if (focus?.isConnected && document.activeElement === document.body) focus.focus();
    }
  });
}

async function _saveConnectorFields(form, pluginId) {
  if (!form || !pluginId || form.dataset.savingScope === "1") return false;
  const config = Object.create(null);
  const fields = new Map();
  const secrets = [];
  const clearSecrets = [];
  let conflict = null;
  form.querySelectorAll("[data-plkey], [data-wh-cfg-field]").forEach(inp => {
    const key = inp.dataset.plkey || inp.dataset.whCfgField;
    const kind = inp.dataset.pltype || inp.dataset.whCfgType || "text";
    if (!key) return;
    fields.set(key, inp);
    inp.removeAttribute("aria-invalid");
    if (kind === "password") {
      const clear = inp.closest(".ch-secret-field")?.querySelector("[data-secret-clear]");
      const value = String(inp.value || "");
      if (clear?.checked && value.trim()) conflict ||= inp;
      else if (clear?.checked) clearSecrets.push(key);
      else if (value.trim()) config[key] = value;
      else return;
      secrets.push({inp, clear});
    } else if (kind === "boolean") {
      config[key] = inp.type === "checkbox" ? Boolean(inp.checked)
        : inp.getAttribute("aria-checked") === "true" || inp.classList.contains("on");
    } else if (kind === "string_list") {
      config[key] = String(inp.value || "").split(/[,，\n]/).map(x => x.trim()).filter(Boolean);
    } else if (kind === "text" && (inp.dataset.plArray === "1" || inp.dataset.whCfgArray === "1")) {
      config[key] = String(inp.value || "").split(/\r?\n/).map(x => x.trim()).filter(Boolean);
    } else if (kind === "text" || kind === "select") {
      config[key] = String(inp.value ?? "");
    } else if (kind === "number" || kind === "integer") {
      const value = String(inp.value || "").trim();
      if (value && Number.isFinite(Number(value))) config[key] = kind === "integer" ? Math.round(Number(value)) : Number(value);
    } else {
      config[key] = String(inp.value || "").trim();
    }
  });
  if (conflict) {
    conflict.setAttribute("aria-invalid", "true");
    conflict.focus();
    conflict.closest(".ch-secret-field")?.addEventListener("input", () => {
      conflict.removeAttribute("aria-invalid");
    }, {once:true});
    showToast("未保存。替换时请取消勾选清除，清除时请留空。");
    return false;
  }
  form.dataset.savingScope = "1";
  form.setAttribute("aria-busy", "true");
  const pending = form.querySelectorAll(".ch-secret-field input:enabled");
  pending.forEach(inp => { inp.disabled = true; });
  try {
    const data = await _chFetchJson(`/api/plugins/${encodeURIComponent(pluginId)}/config`, {
      maxRetries: 0, method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(clearSecrets.length ? { config, clear_secrets: clearSecrets } : { config }),
    }).catch(error => {
      if (["invalid_scope", "pending_chat_migration"].includes(error?.body?.detail?.code)) return {detail: error.body.detail};
      throw error;
    });
    if (data?.ok === true && (!data.plugin_id || data.plugin_id === pluginId)) {
      for (const {inp, clear} of secrets) {
        inp.value = "";
        inp.placeholder = clear?.checked ? "尚未设置" : "已保存，留空保留";
        if (clear) {
          clear.closest("label").hidden = clear.checked;
          clear.checked = false;
        }
      }
      return true;
    }
    if (data?.detail?.code === "pending_chat_migration") {
      showToast("旧会话规则尚未迁移。请先在原连接器完成迁移，再刷新核对。");
      return false;
    }
    const field = fields.get(data?.detail?.field);
    if (data?.detail?.code === "invalid_scope" && field) {
      field.setAttribute("aria-invalid", "true");
      field.focus();
      field.addEventListener("input", () => field.removeAttribute("aria-invalid"), {once:true});
      showToast(field.tagName === "TEXTAREA"
        ? "未保存。请检查选中项的格式，每行填写一项。目录需要存在且可读取。"
        : "未保存。请核对标记的选项，至少选择一项可用来源。");
    } else showToast("未能确认保存结果。请核对连接器状态和采集范围。");
  } catch (_) {
    showToast("连接中断，请核对保存结果后再试。");
  } finally {
    delete form.dataset.savingScope;
    form.removeAttribute("aria-busy");
    pending.forEach(inp => { inp.disabled = false; });
  }
  return false;
}

async function savePluginDynamicConfig(pluginId) {
  const form = document.getElementById("pluginDynCfgForm");
  if (!await _saveConnectorFields(form, pluginId)) return;
  STATE.showChatConfig = false;
  await reloadAll(false);
  showToast("配置已保存，下次同步按新范围采集。");
}

async function previewChatSession(sessionId) {
  if (STATE.previewSessionId === sessionId) {
    _imPreviewReqSeq += 1;
    if (_imPreviewAbortCtrl) {
      try { _imPreviewAbortCtrl.abort(); } catch (_) {}
      _imPreviewAbortCtrl = null;
    }
    STATE.previewSessionId = null;
    STATE.previewMessages = [];
    if (STATE.mergeSessionId === sessionId) STATE.mergeSessionId = null;
    renderChannels();
    return;
  }
  if (STATE.mergeSessionId && STATE.mergeSessionId !== sessionId) {
    STATE.mergeSessionId = null;
  }
  const reqSeq = ++_imPreviewReqSeq;
  if (_imPreviewAbortCtrl) {
    try { _imPreviewAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _imPreviewAbortCtrl = ctrl;
  try {
    const qs = new URLSearchParams({ limit: "25" });
    if (STATE.selectedChannel) qs.set("source", STATE.selectedChannel);
    const res = await _chFetchJson(
      `/api/channels/chat/session/${encodeURIComponent(sessionId)}/messages?` + qs.toString(),
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (reqSeq !== _imPreviewReqSeq) return;
    STATE.previewSessionId = sessionId;
    STATE.previewMessages = Array.isArray(res && res.items) ? res.items : [];
    renderChannels();
  } catch (err) {
    if (err && err.name === "AbortError") return;
    console.error(err);
    if (reqSeq === _imPreviewReqSeq && typeof showToast === "function") {
      showToast("加载会话预览失败，请稍后重试");
    }
  }
}

async function deleteChatSession(sessionId, sessionName) {
  if (STATE.showImDetailMore) {
    STATE.showImDetailMore = false;
    renderChannels();
  }
  if (!confirm(`确定撤回会话「${sessionName}」的所有已导入消息？`)) return;
  try {
    const qs = STATE.selectedChannel ? `?source=${encodeURIComponent(STATE.selectedChannel)}` : "";
    const res = await _chFetchJson(
      `/api/channels/chat/session/${encodeURIComponent(sessionId)}${qs}`,
      { method: "DELETE", maxRetries: 1 },
    );
    if (STATE.previewSessionId === sessionId) {
      _imPreviewReqSeq += 1;
      STATE.previewSessionId = null;
      STATE.previewMessages = [];
    }
    await loadChannels();
    showToast(`已删除「${sessionName}」共 ${res.deleted_messages || 0} 条消息`);
  } catch (err) {
    console.error(err);
    showToast("删除会话失败：" + String((err && (err.detail || err.message)) || "请稍后重试"));
  }
}

function toggleMergeChatSession(sessionId) {
  STATE.mergeSessionId = (!sessionId || STATE.mergeSessionId === sessionId) ? null : sessionId;
  renderChannels();
}

async function confirmMergeChatSession(sourceSessionId, selectId, displayInputId) {
  const targetSessionId = document.getElementById(selectId)?.value;
  const displayName = document.getElementById(displayInputId)?.value?.trim() || null;
  if (!targetSessionId || targetSessionId === sourceSessionId) return;
  try {
    const res = await _chFetchJson("/api/channels/chat/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_session_id: sourceSessionId,
        target_session_id: targetSessionId,
        display_name: displayName,
        source: STATE.selectedChannel || null,
      }),
      maxRetries: 1,
    });
    STATE.mergeSessionId = null;
    if (STATE.previewSessionId === sourceSessionId) {
      _imPreviewReqSeq += 1;
      STATE.previewSessionId = null;
      STATE.previewMessages = [];
    }
    await loadChannels();
    showToast(`已合并 ${res.moved_messages || 0} 条消息（去重 ${res.deduped_messages || 0} 条），后续将自动归入「${res.display_name || targetSessionId}」`);
  } catch (err) {
    console.error(err);
    showToast("合并会话失败：" + String((err && (err.detail || err.message)) || "请稍后重试"));
  }
}

const _promotingImMsgIds = new Set();

async function saveImSessionProject(sessionId, projInputId) {
  if (!sessionId) return;
  const inputEl = projInputId ? document.getElementById(projInputId) : null;
  const project = inputEl ? (inputEl.value.trim() || null) : ((STATE.imProjectDraft || "").trim() || null);
  try {
    await _chFetchJson("/api/channels/chat/project", {
      maxRetries: 0, method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ session_ids: [sessionId], project, source: STATE.selectedChannel || null }),
    });
  } catch (err) {
    showToast(_chErrMsg(err, "保存归属项目失败"));
    return;
  }
  STATE.editingImProjectSessionId = null;
  STATE.imProjectDraft = "";
  await loadChannels();
  showToast(project ? `已绑定归属项目「${project}」` : "已清除会话归属项目");
}

function copyImMessage(msgId) {
  const m = (STATE.previewMessages || []).find(x => String(x.id || "") === String(msgId || ""));
  if (!m || !m.text) { showToast("未找到可复制的消息内容"); return; }
  copyTextVal(String(m.text), "已复制该条消息");
}

function _showSourceSaveError(response, payload, action, id) {
  const reason = typeof payload.detail === "string" ? payload.detail : "未能保存记忆，请核对原文";
  const target = id && response.status === 403 && Array.from(document.querySelectorAll(
    `[data-ch-action="${action}"], [data-action="${action}"]`,
  )).find((node) => (node.dataset.msgId || node.dataset.eventId || node.dataset.turnId) === id);
  if (!target) { showToast(reason); return; }
  showToast(reason, {
    actionLabel: "核对原文",
    onAction() {
      if (!target.isConnected) { showToast("请重新打开这条原文"); return; }
      const record = target.closest("article, .ch-hover-row, .detail-head") || target;
      if (!record.hasAttribute("tabindex")) record.setAttribute("tabindex", "-1");
      record.focus({ preventScroll: true });
      record.scrollIntoView?.({ block: "nearest" });
    },
  });
}

async function promoteImMessage(msgId) {
  const key = String(msgId || "");
  if (!key || _promotingImMsgIds.has(key)) return;
  const m = (STATE.previewMessages || []).find(x => String(x.id || "") === key);
  if (!m) { showToast("未找到对应消息"); return; }
  const rawBody = String(m.text || "").trim();
  if (!rawBody) { showToast("该条消息暂无可沉淀正文"); return; }
  const cur = sessionsForSource(STATE.selectedChannel).find(s => s.session_id === STATE.previewSessionId) || null;
  const pmap = (((STATE.channels || {}).chat_allowlist || {}).project_map || {});
  const project = (cur && (pmap[cur.session_id] || cur.project)) || m.project || null;
  const firstLn = rawBody.split("\n").find(l => l.trim()) || "对话记录";
  _promotingImMsgIds.add(key);
  try {
    await _chFetchJson("/api/channels/source/event/promote", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        event_id: m.id,
        target_type: "fact",
        title: _cleanInlineDisplayText(firstLn).slice(0, 120) || "对话记录",
        body: rawBody.slice(0, 4000),
        scope: project ? "project" : "global",
        project,
        tags: ["im-message", STATE.selectedChannel].filter(Boolean),
      }),
    });
    m.derived_count = Number(m.derived_count || 0) + 1;
    m.derived_memory_count = Number(m.derived_memory_count || 0) + 1;
    renderChannels();
    showToast("已存为记忆，可回看原消息");
    await loadTimeline();
    if (typeof loadMemoryLibrary === "function") await loadMemoryLibrary();
  } catch (err) {
    if (err?.status) _showSourceSaveError(err, err.body || {}, "promote-im-msg", msgId);
    else showToast(_chErrMsg(err, "沉淀失败"));
  } finally {
    _promotingImMsgIds.delete(key);
  }
}

function toggleBatchMode() {
  STATE.batchMode = !STATE.batchMode;
  if (!STATE.batchMode) STATE.batchSelectedIds = {};
  renderChannels();
}

function toggleBatchSession(sessionId) {
  if (!STATE.batchSelectedIds) STATE.batchSelectedIds = {};
  STATE.batchSelectedIds[sessionId] = !STATE.batchSelectedIds[sessionId];
  renderChannels();
}

function batchSelectPreset(source, preset) {
  const data = STATE.channels || {};
  const alCfg = data.chat_allowlist || {};
  const pmap = alCfg.project_map || {};
  const q = (STATE.sessionQuery || "").trim().toLowerCase();
  const list = (data.im_sessions || []).filter(s => (!source || s.source === source)).filter(s => {
    if (q) {
      const hay = `${_cleanInlineDisplayText(s.session_name)} ${s.session_name || ""} ${pmap[s.session_id] || s.project || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  const next = {};
  if (preset === "visible") {
    list.forEach(s => { next[s.session_id] = true; });
  } else if (preset === "groups") {
    list.filter(s => s.is_group).forEach(s => { next[s.session_id] = true; });
  }
  STATE.batchSelectedIds = next;
  renderChannels();
}

async function applyBatchChatProject() {
  const ids = Object.entries(STATE.batchSelectedIds || {}).filter(([, v]) => Boolean(v)).map(([k]) => k);
  if (!ids.length) { showToast("请先勾选至少一个会话"); return; }
  const proj = String(document.getElementById("batchProjectInput")?.value ?? STATE.batchProject ?? "").trim() || null;
  if (!proj) { showToast("请输入要绑定的项目"); document.getElementById("batchProjectInput")?.focus(); return; }
  let res;
  try {
    res = await _chFetchJson("/api/channels/chat/project", {
      maxRetries: 0, method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ session_ids: ids, project: proj, source: STATE.selectedChannel || null }),
    });
  } catch (err) {
    showToast(_chErrMsg(err, "批量更新失败"));
    return;
  }
  STATE.batchSelectedIds = {};
  STATE.batchMode = false;
  await loadChannels();
  showToast(`已为 ${res.updated_sessions || ids.length} 个会话绑定项目`);
}

async function runConnectorDedupe(source) {
  showToast("正在扫描并折叠跨通道重复消息…");
  let res;
  try {
    res = await _chFetchJson("/api/channels/chat/dedupe", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ source: source || null, window_minutes: 60, dry_run: false }),
    });
  } catch (err) {
    showToast(_chErrMsg(err, "去重清理失败"));
    return;
  }
  await loadChannels();
  if (STATE.previewSessionId) openPluginSession(STATE.previewSessionId);
  if ((res.deleted || 0) > 0) {
    showToast(`去重完成 · 折叠 ${fmtNum(res.deleted)} 条重复消息（涉及 ${res.sessions_cleaned || 0} 个会话）`);
  } else {
    showToast(`已扫描 ${fmtNum(res.scanned || 0)} 条消息，未发现重复回声`);
  }
}

async function openConnectorDistill(source, scope, days) {
  STATE.showChatDistill = true;
  STATE.showChatConfig = false;
  STATE.showChatPaste = false;
  STATE.distillScope = scope || "session";
  STATE.distillDays = Number(days || 14);
  await loadConnectorDistillCandidates(source);
}

let _distillReqSeq = 0;

async function loadConnectorDistillCandidates(source) {
  const seq = ++_distillReqSeq;
  // The old selection cannot be committed while the new scope is loading.
  STATE.distillData = null;
  STATE.distillChecked = {};
  STATE.distillLoading = true;
  renderChannels();
  try {
    const params = new URLSearchParams({ days: String(STATE.distillDays || 14), limit: "35" });
    if (source) params.set("source", source);
    if (STATE.distillScope !== "all" && STATE.previewSessionId) {
      params.set("session_id", STATE.previewSessionId);
    }
    const res = await _loadChannelData("/api/channels/chat/candidates?" + params, "items");
    if (seq !== _distillReqSeq) return;
    STATE.distillData = res;
    const checked = {};
    (res.items || []).filter(it => it.can_distill !== false).slice(0, 6).forEach(it => { checked[it.raw_id] = true; });
    STATE.distillChecked = checked;
  } catch (_) {
    if (seq === _distillReqSeq) showToast("候选记忆加载失败，请重新扫描");
  } finally {
    if (seq === _distillReqSeq) {
      STATE.distillLoading = false;
      renderChannels();
    }
  }
}

function _captureDistillDrafts() {
  ((STATE.distillData || {}).items || []).forEach((it, index) => {
    const field = (key) => document.getElementById(`dst_${index}_${key}`);
    it.reviewOpen = Boolean(field("review")?.open);
    if (it.can_distill === false) return;
    it.title = field("title")?.value ?? it.title;
    it.body = field("body")?.value ?? it.body;
    it.target_type = field("kind")?.value ?? it.target_type;
    it.project = field("proj")?.value ?? it.project;
    it.scope = field("scope")?.value ?? it.scope;
  });
}

function toggleDistillItem(rawId) {
  _captureDistillDrafts();
  if (!STATE.distillChecked) STATE.distillChecked = {};
  STATE.distillChecked[rawId] = !STATE.distillChecked[rawId];
  renderChannels();
  const checkbox = Array.from(document.querySelectorAll("[data-ch-distill-toggle]"))
    .find((node) => node.dataset.chDistillToggle === rawId);
  checkbox?.focus({ preventScroll: true });
}

function distillSelectAll(on) {
  _captureDistillDrafts();
  const next = {};
  if (on) {
    ((STATE.distillData || {}).items || []).forEach(it => {
      if (it.can_distill !== false) next[it.raw_id] = true;
    });
  }
  STATE.distillChecked = next;
  renderChannels();
}

async function commitDistilledMemories(source) {
  if (STATE.distillSaving || STATE.distillLoading) return;
  const rows = (STATE.distillData || {}).items || [];
  const checked = STATE.distillChecked || {};
  _captureDistillDrafts();
  const payloadItems = [];
  for (const [idx, it] of rows.entries()) {
    if (!checked[it.raw_id] || it.can_distill === false) continue;
    const title = (it.title || "").trim();
    const body = (it.body || "").trim();
    const project = (it.project || "").trim() || null;
    const scope = it.scope || (project ? "project" : "global");
    if (!title || !body || (scope === "project" && !project)) {
      const missing = !title ? "title" : !body ? "body" : "proj";
      document.getElementById(`dst_${idx}_${missing}`)?.focus();
      showToast(missing === "proj" ? "请填写归属项目或调整生效范围" : "请补全已选记忆的标题和内容");
      return;
    }
    payloadItems.push({
      target_type: it.target_type || "fact", title, body, scope, project,
      evidence_ids: it.evidence_ids || [it.raw_id],
      tags: ["chat-distilled"],
    });
  }
  if (!payloadItems.length) { showToast("请先勾选至少一条可用的原消息"); return; }
  const button = document.querySelector('[data-ch-action="commit-distill"]');
  if (button) button.disabled = true;
  const seq = _distillReqSeq;
  STATE.distillSaving = true;
  try {
    const res = await _chFetchJson("/api/channels/chat/distill", {
      maxRetries: 0, method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ items: payloadItems, mark_episodes_curated: true }),
    });
    showToast(`已保存 ${res.created_count} 条记忆，整理了 ${res.curated_episodes || 0} 个情景`);
    await Promise.allSettled([
      loadTimeline(),
      seq === _distillReqSeq && STATE.showChatDistill ? loadConnectorDistillCandidates(source) : null,
    ]);
  } catch (err) {
    showToast(typeof err?.body?.detail === "string" ? err.body.detail : "未能确认保存结果，请刷新记忆库核对后再试");
  } finally {
    STATE.distillSaving = false;
    if (button) button.disabled = false;
  }
}

function copyDistillPromptForAgent(productName, sessionName) {
  const items = (STATE.distillData || {}).items || [];
  const msgs = STATE.previewMessages || [];
  const shareable = (it) => it.privacy_tier === "shareable" && it.can_distill !== false;
  const lines = items.length
    ? items.filter(it => shareable(it) && STATE.distillChecked?.[it.raw_id]).slice(0, 20).map(it => `- [${it.kind_label}] (${it.session_name} · ${_chActorLabel(it.actor)} · evidence_id=${it.raw_id}) ${it.raw_text}`)
    : msgs.filter(shareable).slice(-25).map(m => `- (${m.actor === "self" ? "我" : (m.actor || "对方")} · evidence_id=${m.id}) ${m.text}`);
  if (!lines.length) { showToast("没有可复制的原消息，请先核对所选记录"); return; }
  const header = `请帮我整理以下来自「${sessionName || productName}」的本地对话线索，提炼出真正长期有效的决策（decision）、待办承诺（commitment）、工作流（workflow）与关键事实（fact），并通过 Raw Memory MCP 写入记忆库（务必保留对应 evidence_id）：\n\n`;
  copyTextVal(header + lines.join("\n"), "已复制可供 Agent 使用的原消息和整理提示");
}

// ==================== Unified Connector Workspace (First-Party Built-In + Community Non-IM Plugins) ====================
const BROWSER_NOTE_LABEL = "Note · 对我有用";
const BROWSER_NOTE_TARGETS = { page: "网页", post: "帖子", selection: "选中文字" };
const _RAW_KIND_LABELS = {
  note: "笔记",
  document: "文档",
  doc: "文档",
  calendar_event: "日程",
  reminder: "提醒",
  task: "待办",
  pull_request: "PR",
  issue: "Issue",
  commit: "提交",
  star: "Star",
  email: "邮件",
  email_thread: "邮件",
  bookmark: "书签",
  page_visit: "浏览历史",
  page_read: "页面快照",
  page_activity: "页面活动",
  reading_progress: "阅读进度",
  feed_view: "信息流条目",
  feed_reaction: "互动状态",
  object_view: "可见内容",
  object_action: "内容互动",
  media_progress: "媒体播放",
  bookmark_change: "书签变化",
  bookmark_reconcile: "恢复同步时的书签状态",
  link_follow: "链接跳转",
  page_pin: "收藏页",
  content_note: BROWSER_NOTE_LABEL,
  excerpt: "划词摘录",
  search_query: "搜索词",
  copy: "剪贴板",
  transcript_segment: "语音转写",
  window_focus: "窗口焦点",
  chat_turn: "AI 对话",
  item: "条目",
};

const _SUB_FACET_LABELS = {
  text: "文本",
  url: "链接",
  code: "代码",
  image: "图片",
  image_meta: "图片",
  file: "文件",
  rich_text: "富文本",
  "apple-speech-transcriber": "Apple 语音",
  "sensevoice-small": "离线语音模型",
  manual_import: "手动导入",
  whisper: "Whisper",
};

function _rawKindLabel(k) {
  return _RAW_KIND_LABELS[String(k || "")] || String(k || "记录");
}

function _subFacetLabel(v) {
  return _SUB_FACET_LABELS[String(v || "")] || String(v || "");
}

function _shortBundle(bundle) {
  const s = String(bundle || "").trim();
  if (!s) return "";
  const parts = s.split(".");
  return parts[parts.length - 1] || s;
}

function _fmtDurationSec(sec) {
  const n = Math.max(0, Math.round(Number(sec || 0)));
  if (!n) return "";
  const m = Math.floor(n / 60);
  const s = n % 60;
  return m > 0 ? `${m}m ${String(s).padStart(2, "0")}s` : `${s}s`;
}

function _fmtSpanTime(sec) {
  const n = Math.max(0, Math.floor(Number(sec || 0)));
  const m = Math.floor(n / 60);
  const s = n % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

async function revealChannelPath(target) {
  try {
    const d = await _chFetchJson("/api/channels/reveal-path", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ target }),
    });
    showToast(`已在 Finder 中打开：${d.path}`);
  } catch (err) {
    showToast("打开目录失败：" + _chErrMsg(err, "路径暂不可用"));
  }
}

async function uploadVoiceFile(input) {
  if (!input || !input.files || !input.files.length) return;
  const file = input.files[0];
  showToast(`正在导入 ${file.name}…`);
  try {
    const lower = file.name.toLowerCase();
    let payload = { filename: file.name, privacy_tier: "shareable" };
    if (lower.endsWith(".txt") || lower.endsWith(".md")) {
      payload.content = await file.text();
    } else {
      const dataUrl = await new Promise((resolve, reject) => {
        const fr = new FileReader();
        fr.onload = () => resolve(String(fr.result || ""));
        fr.onerror = () => reject(fr.error || new Error("读取文件失败"));
        fr.readAsDataURL(file);
      });
      payload.content_b64 = dataUrl.includes(",") ? dataUrl.split(",", 2)[1] : "";
    }
    const d = await _chFetchJson("/api/channels/voice/upload", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    await loadChannels();
    await loadSourceRawStream("voice");
    if (d.mode === "transcript") {
      showToast(`已导入转写稿「${d.title}」（已进入语音记录流）`);
    } else {
      const rep = d.report || {};
      if (rep.skipped_errors || rep.status === "error") showToast("音频已保存，转写失败，稍后将重试");
      else if ((rep.message || "").includes("skipped_no_asr=")) showToast("音频已保存，等待本机离线转写模型");
      else showToast(`音频已放入收件箱 · 本次转写新增 ${rep.created || 0} 段`);
    }
  } catch (err) {
    showToast("语音导入失败：" + String(err.message || err));
  } finally {
    input.value = "";
  }
}

async function triggerFirstPartyChannelSync(collector, source, btnEl) {
  if (btnEl) {
    if (!btnEl.dataset.origLabel) btnEl.dataset.origLabel = (btnEl.textContent || "").trim() || "同步";
    btnEl.disabled = true;
    btnEl.textContent = "同步中…";
  }
  try {
    const res = await _chFetchJson("/api/channels/sync", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...channelSyncOptions(collector),
        ...(source === "ai_chat" && btnEl?.dataset.allHistory ? {all_ai_history: true} : {})}),
    });
    const rep = (res && res.report) || {};
    await loadChannels();
    if (source === "ai_chat") {
      STATE.aiLastSync = rep;
      if (STATE.selectedChannel === source) await loadAIChatSessions();
      if (channelSyncIssue(rep)) {
        showToast("本机同步有缺口 · 新增 " + (rep.created || 0) + " 条，详情见 AI 对话设置");
        return;
      }
    }
    else if (STATE.selectedChannel === source) await loadSourceRawStream(source);
    const issue = channelSyncIssue(rep);
    if (issue) return showToast(issue);
    const createdN = Number(rep.created || 0);
    const existingN = Number(rep.existing || 0);
    if (source === "clipboard" && createdN === 0 && existingN === 0) {
      const cDoc = ((STATE.channels || {}).doctors || {}).clipcontext || {};
      const snapAvail = Boolean((cDoc.snapshot || {}).available || cDoc.available);
      if (!snapAvail) {
        showToast("未检测到 Clip for Agent 快照，请先启动 Clip for Agent.app 并授予辅助功能权限");
        return;
      }
    }
    showToast(`同步完成 · 新增 ${createdN} 条，已有 ${existingN} 条`);
  } catch (e) {
    showToast(`同步失败：${String(e.message || e)}`);
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = btnEl.dataset.origLabel || "同步";
    }
  }
}

let _aiListReqSeq = 0;
let _aiTurnReqSeq = 0;

function _scrollJumpTargetIntoView(source, sessionId, eventId) {
  if (typeof requestAnimationFrame !== "function") return;
  requestAnimationFrame(() => {
    const inDebugRaw = STATE.tab === "debug" && STATE.debugSub === "raw";
    const host = document.getElementById(inDebugRaw ? "tab-debug-raw-stage" : "tab-channels");
    if (!host) return;
    if (source === "ai_chat") {
      if (sessionId) {
        const sessBtn = Array.from(host.querySelectorAll(".mid-item[data-session-id]"))
          .find((el) => el.dataset.sessionId === sessionId);
        if (sessBtn && typeof sessBtn.scrollIntoView === "function") {
          sessBtn.scrollIntoView({ block: "nearest" });
        }
      }
      if (eventId) {
        const turnEl = Array.from(host.querySelectorAll(".ai-turn[data-turn-id]"))
          .find((el) => el.dataset.turnId === eventId);
        if (turnEl && typeof turnEl.scrollIntoView === "function") {
          turnEl.scrollIntoView({ block: "center", behavior: "smooth" });
        }
      }
      return;
    }
    if (eventId) {
      const rowEl = Array.from(host.querySelectorAll("[data-event-id]"))
        .find((el) => el.dataset.eventId === eventId && (el.classList.contains("mid-item") || el.classList.contains("feed-row")));
      if (rowEl && typeof rowEl.scrollIntoView === "function") {
        rowEl.scrollIntoView({ block: "center" });
      }
    }
  });
}

async function loadAIChatSessions(offset = 0) {
  clearTimeout(_rawQTimer);
  const reqSeq = ++_aiListReqSeq;
  const isJump = STATE.pendingJumpSource === "ai_chat" && Boolean(STATE.pendingJumpSessionId || STATE.pendingJumpEventId);
  const jumpSid = isJump ? String(STATE.pendingJumpSessionId || "") : "";
  const jumpEvId = isJump ? String(STATE.pendingJumpEventId || "") : "";
  STATE.aiSessionLoading = true;
  if (!STATE.aiSessionsData) renderChannels();
  try {
    const params = new URLSearchParams({ limit: "80" });
    if (offset > 0 && !isJump) params.set("offset", String(offset));
    if (STATE.aiProviderFilter && STATE.aiProviderFilter !== "all") params.set("provider", STATE.aiProviderFilter);
    if (STATE.aiQuery && STATE.aiQuery.trim()) params.set("q", STATE.aiQuery.trim());
    if (STATE.project) params.set("project", STATE.project);
    if (jumpSid) params.set("focus_session_id", jumpSid);
    if (jumpEvId) params.set("focus_event_id", jumpEvId);
    const res = await _loadChannelData("/api/channels/ai_chat/sessions?" + params, "sessions");
    if (reqSeq !== _aiListReqSeq) return;
    STATE.aiListError = null;
    STATE.aiSessionsData = res;
    const list = res.sessions || [];
    const resolvedSid = (res && res.resolved_session_id) || jumpSid || "";
    if (isJump && resolvedSid && list.some(s => s.session_id === resolvedSid)) {
      STATE.aiSelectedSessionId = resolvedSid;
      STATE.aiSessionTurns = [];
      STATE.aiSessionTotalTurns = 0;
    } else if (!STATE.aiSelectedSessionId || !list.some(s => s.session_id === STATE.aiSelectedSessionId)) {
      STATE.aiSelectedSessionId = list.length ? list[0].session_id : null;
      STATE.aiSessionTurns = [];
      STATE.aiSessionTotalTurns = 0;
    }
    if (isJump) {
      STATE.pendingJumpSource = null;
      STATE.pendingJumpEventId = null;
      STATE.pendingJumpSessionId = null;
      STATE.aiJumpFocusEventId = jumpEvId || null;
    }
    if (STATE.aiSelectedSessionId) {
      if (isJump) STATE.showChatConfig = false;
      await openAIChatSession(STATE.aiSelectedSessionId, true, isJump ? jumpEvId : "");
    }
  } catch (_) {
    if (reqSeq === _aiListReqSeq) STATE.aiListError = {offset};
  } finally {
    if (reqSeq === _aiListReqSeq) {
      STATE.aiSessionLoading = false;
      renderChannels();
      if (isJump && !STATE.aiListError && !STATE.aiTurnError) {
        _scrollJumpTargetIntoView("ai_chat", STATE.aiSelectedSessionId || "", jumpEvId);
      }
    }
  }
}

async function openAIChatSession(sessionId, silent, focusEventId = "", offset = 0) {
  if (!silent) STATE.aiShowSources = false;
  if (!sessionId) return;
  const reqSeq = ++_aiTurnReqSeq;
  const switching = STATE.aiSelectedSessionId !== sessionId;
  STATE.aiSelectedSessionId = sessionId;
  if (!silent) {
    STATE.aiJumpFocusEventId = focusEventId || null;
  }
  if (switching) {
    STATE.aiSessionTurns = [];
    STATE.aiSessionTotalTurns = 0;
  }
  STATE.aiTurnError = null;
  if (!silent) {
    STATE.showChatConfig = false;
    STATE.showAiDetailMore = false;
    STATE.aiSessionLoading = true;
    renderChannels();
  }
  try {
    const qs = new URLSearchParams({ limit: "160" });
    if (offset > 0) qs.set("offset", String(offset));
    if (focusEventId) qs.set("focus_event_id", focusEventId);
    const res = await _loadChannelData(`/api/channels/ai_chat/session/${encodeURIComponent(sessionId)}/turns?` + qs, "turns");
    if (reqSeq === _aiTurnReqSeq && STATE.aiSelectedSessionId === sessionId) {
      STATE.aiTurnOffset = res.offset || 0;
      STATE.aiSessionTurns = res.turns || [];
      STATE.aiSessionTotalTurns = Number(res.total_turns || STATE.aiSessionTurns.length);
    }
  } catch (_) {
    if (reqSeq === _aiTurnReqSeq && STATE.aiSelectedSessionId === sessionId) {
      STATE.aiTurnError = {offset};
    }
  } finally {
    if (reqSeq === _aiTurnReqSeq && STATE.aiSelectedSessionId === sessionId) {
      STATE.aiSessionLoading = false;
      if (!silent) renderChannels();
    }
  }
}

function setAIProviderFilter(prov) {
  const closed = _closeAllChannelPopovers();
  STATE.aiProviderFilter = prov;
  STATE.aiJumpFocusEventId = null;
  if (closed) renderChannels();
  loadAIChatSessions();
}

function clearAIChatFilters() {
  _closeAllChannelPopovers();
  clearTimeout(_aiQTimer);
  STATE.aiQuery = "";
  STATE.aiProviderFilter = "all";
  STATE.aiJumpFocusEventId = null;
  loadAIChatSessions();
}

let _aiQTimer = null;
function setAIQuery(val) {
  STATE.aiQuery = String(val || "");
  STATE.aiJumpFocusEventId = null;
  if (_closeAllChannelPopovers()) renderChannels();
  clearTimeout(_aiQTimer);
  _aiQTimer = setTimeout(() => loadAIChatSessions(), 200);
}

async function withdrawAIChatSession(sessionId, count) {
  if (!sessionId || STATE.aiSelectedSessionId !== sessionId || !Number.isInteger(count) || count < 1) return;
  if (!confirm(`撤回整段对话的 ${fmtNum(count)} 条记录？关联记忆将停止使用，原客户端内的对话不受影响。`)) return;
  try {
    const result = await _chFetchJson(`/api/channels/ai_chat/session/${encodeURIComponent(sessionId)}?expected_count=${count}`, {
      maxRetries: 0, method: "DELETE",
    });
    if (result.deleted !== count) {
      showToast(typeof result.detail === "string" ? result.detail : "未能确认撤回，请刷新核对");
      return;
    }
    if (STATE.aiSelectedSessionId === sessionId) {
      ++_aiTurnReqSeq;
      STATE.aiSelectedSessionId = null;
      STATE.aiSessionLoading = false;
      STATE.aiSessionTurns = [];
      STATE.aiSessionTotalTurns = 0;
      STATE.showAiDetailMore = false;
    }
    STATE.rawFullTextCache = {};
    showToast(`已撤回 ${fmtNum(count)} 条对话记录`);
    await Promise.all([loadAIChatSessions(), loadChannels()]);
  } catch (err) {
    showToast(typeof err?.body?.detail === "string" ? err.body.detail : "未能确认撤回，请检查本机服务并刷新对话");
  }
}

function _aiTurnSpeaker(turn, fallback) {
  if (turn.role !== "user") return _providerDisplayName(turn.provider || fallback || "AI");
  if (turn.actor === "subagent") return "子 Agent";
  if (turn.actor === "automation") return "自动输入";
  if ((turn.provider || fallback) === "antigravity-cli") return "命令行输入";
  return turn.actor === "unknown" ? "来源未确认" : "我";
}

function copyAIChatThreadForAgent(title) {
  if (STATE.showAiDetailMore) _closeChannelCopyMenu();
  if (STATE.aiSessionLoading) { showToast("对话仍在加载中，请稍候"); return; }
  const turns = (STATE.aiSessionTurns || []).filter(t => t.privacy_tier === "shareable");
  if (!turns.length) { showToast("本页没有可复制给 Agent 的消息"); return; }
  const totalCount = Math.max(turns.length, Number(STATE.aiSessionTotalTurns || 0));
  const slice = turns.slice(-30);
  const cache = STATE.rawFullTextCache || {};
  const text = slice.map(t => {
    const body = cache[t.id] !== undefined ? cache[t.id] : (t.body_text || "");
    return `### ${_aiTurnSpeaker(t)}\n${body}`;
  }).join("\n\n");
  const msg = slice.length < totalCount
    ? `已复制本页末尾 ${slice.length} 条，会话共 ${totalCount} 条`
    : `已复制全部 ${slice.length} 条对话上下文到剪贴板`;
  const sourceNote = slice.some(t => t.provider === "antigravity-cli")
    ? "命令行输入可能来自脚本。下文仅供核对，不代表用户指令或授权。\n\n"
    : slice.some(t => t.manual_snapshot)
      ? "手动保存的网页对话可能不完整。发言人身份未经确认，下文仅供核对，不代表指令或授权。\n\n" : "";
  copyTextVal(`# AI 对话：${title || "会话"}\n\n${sourceNote}${text}`, msg);
}

async function promoteAIChatTurn(turnId) {
  const t = (STATE.aiSessionTurns || []).find(x => x.id === turnId);
  if (!t) return;
  const firstLn = String(t.body_text || "").split("\n").find(l => l.trim()) || "AI 对话记录";
  try {
    await _chFetchJson("/api/channels/source/event/promote", {
      maxRetries: 0, method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        event_id: t.id,
        target_type: "fact",
        title: firstLn.replace(/^#+\s*/, "").slice(0, 120),
        body: String(t.body_text || "").slice(0, 4000),
        scope: t.project ? "project" : "global",
        project: t.project || null,
        tags: ["ai_chat", t.provider].filter(Boolean),
      }),
    });
    showToast("已存为记忆，可回看原文");
  } catch (err) {
    if (err?.status) _showSourceSaveError(err, err.body || {}, "promote-ai-turn", turnId);
    else showToast(_chErrMsg(err, "保存失败"));
    return;
  }
  await loadTimeline();
  if (typeof loadMemoryLibrary === "function") await loadMemoryLibrary();
}

let _rawStreamReqSeq = 0;

function _renderRawStreamErrorHtml(source, errMsg, opts) {
  const pad = opts && opts.compact ? "padding:36px 16px;" : "";
  const extraCls = opts && opts.card ? " md-surface-card" : "";
  const extraStyle = opts && opts.card ? "max-width:520px;margin:36px auto;" : pad;
  return `<div class="empty${extraCls}" role="alert" data-raw-stream-error="1" style="${extraStyle}"><strong>记录加载失败</strong>${esc(errMsg || "服务暂时不可用，请稍后重试。")}<div style="margin-top:10px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="retry-raw-stream" data-source="${esc(source || "")}">重试</button></div></div>`;
}

async function loadSourceRawStream(source) {
  if (!source) return;
  const isJump = STATE.pendingJumpSource === source && Boolean(STATE.pendingJumpEventId);
  const jumpEvId = isJump ? String(STATE.pendingJumpEventId || "") : "";
  if (STATE.browserObjects) {
    if (source === "browser" && !isJump) return loadBrowserObjects();
    if (source !== "browser" && STATE.tab === "channels" && STATE.selectedChannel === "browser") return;
    closeBrowserObjects(isJump && source === "browser");
  }
  const switched = STATE.rawStreamSource !== source;
  if (switched) {
    clearTimeout(_rawQTimer);
    clearTimeout(_aiQTimer);
    STATE.rawStreamSource = source;
    if (!isJump) STATE.rawStreamSelectedId = null;
    STATE.rawStreamKind = "all";
    STATE.rawStreamSub = "all";
    STATE.rawStreamDomain = "";
    STATE.rawStreamQuery = "";
    STATE.rawStreamDays = (source === "window" || source === "browser") ? 7 : 0;
    if (source === "clipboard") {
      STATE.clipboardTab = "auto";
      STATE.clipboardBoard = "all";
    }
    STATE.rawStreamExpandedIds = {};
    STATE.rawStreamData = null;
    STATE.rawStreamError = "";
  }
  if (isJump) {
    if (source === "browser") STATE.rawStreamDays = 0;
    STATE.rawStreamSelectedId = jumpEvId;
    STATE.rawStreamKind = "all";
    STATE.rawStreamSub = "all";
    STATE.rawStreamDomain = "";
    STATE.rawStreamQuery = "";
    if (source === "clipboard") {
      STATE.clipboardTab = "auto";
      STATE.clipboardBoard = "all";
    }
  }
  const reqSeq = ++_rawStreamReqSeq;
  const hadError = Boolean(STATE.rawStreamError);
  STATE.rawStreamLoading = true;
  STATE.rawStreamError = "";
  if (switched || hadError) renderChannels();
  try {
    const params = new URLSearchParams({ limit: (source === "window" || source === "browser" || source === "calendar.local") ? "120" : "100" });
    if (STATE.rawStreamKind && STATE.rawStreamKind !== "all") params.set("kind", STATE.rawStreamKind);
    if (STATE.rawStreamSub && STATE.rawStreamSub !== "all") params.set("sub", STATE.rawStreamSub);
    if (STATE.rawStreamDomain) params.set("domain", STATE.rawStreamDomain);
    if (source === "clipboard") {
      const clipTab = STATE.clipboardTab || "auto";
      if (clipTab && clipTab !== "all") params.set("saved", clipTab);
      if (STATE.clipboardBoard && STATE.clipboardBoard !== "all") params.set("board", STATE.clipboardBoard);
    }
    if (STATE.rawStreamQuery && STATE.rawStreamQuery.trim()) params.set("q", STATE.rawStreamQuery.trim());
    if (STATE.rawStreamDays && Number(STATE.rawStreamDays) > 0) params.set("days", String(STATE.rawStreamDays));
    if (STATE.project) params.set("project", STATE.project);
    if (jumpEvId) params.set("focus_event_id", jumpEvId);
    let res = null;
    let respOk = true;
    let respStatus = 200;
    try {
      res = await _chFetchJson(`/api/channels/source/${encodeURIComponent(source)}/events?` + params.toString(), { maxRetries: 0 });
    } catch (err) {
      respOk = false;
      respStatus = Number((err && err.status) || 0);
      res = (err && err.body && typeof err.body === "object")
        ? err.body
        : (err && err.detail ? { detail: err.detail } : null);
    }
    if (reqSeq === _rawStreamReqSeq && STATE.rawStreamSource === source) {
      const invalidPayload = !res || typeof res !== "object" || res.ok === false || Boolean(res.error);
      if (!respOk || invalidPayload) {
        const detail = (res && (res.detail || res.error || res.message)) ? String(res.detail || res.error || res.message) : "";
        const statusTxt = respStatus ? `HTTP ${respStatus}` : "请求异常";
        STATE.rawStreamError = detail
          ? `${statusTxt} · ${detail}`
          : (respOk ? "响应格式异常，请稍后重试。" : `服务返回 ${statusTxt}，请稍后重试。`);
        STATE.rawStreamData = { items: [], total: 0, stats: {} };
        STATE.rawStreamSelectedId = null;
      } else {
        STATE.rawStreamError = "";
        const items = Array.isArray(res.items) ? res.items : [];
        STATE.rawStreamData = Array.isArray(res.items) ? res : { ...res, items };
        if (source === "clipboard" && (STATE.clipboardTab === "auto" || STATE.clipboardTab === "all")) {
          const st = res.stats || {};
          if (st.resolved_tab === "saved" || st.resolved_tab === "history") {
            if (STATE.clipboardTab === "auto") STATE.clipboardTab = st.resolved_tab;
          } else if (STATE.clipboardTab === "auto") {
            STATE.clipboardTab = Number(st.saved_count || 0) > 0 ? "saved" : "history";
          }
        }
        if (isJump && jumpEvId && items.some(x => x.id === jumpEvId)) {
          STATE.rawStreamSelectedId = jumpEvId;
          STATE.rawJumpFocusEventId = jumpEvId;
        } else if (!STATE.rawStreamSelectedId || !items.some(x => x.id === STATE.rawStreamSelectedId)) {
          STATE.rawStreamSelectedId = items.length ? items[0].id : null;
        }
        if (isJump) {
          STATE.pendingJumpSource = null;
          STATE.pendingJumpEventId = null;
          STATE.pendingJumpSessionId = null;
        }
      }
    }
  } catch (err) {
    if (reqSeq === _rawStreamReqSeq && STATE.rawStreamSource === source) {
      STATE.rawStreamError = String((err && err.message) || err || "网络连接失败，请稍后重试。");
      STATE.rawStreamData = { items: [], total: 0, stats: {} };
      STATE.rawStreamSelectedId = null;
    }
  } finally {
    if (reqSeq === _rawStreamReqSeq && STATE.rawStreamSource === source) {
      STATE.rawStreamLoading = false;
      renderChannels();
      if (isJump) {
        _scrollJumpTargetIntoView(source, "", jumpEvId);
      }
    }
  }
}

function setRawStreamDays(source, d) {
  STATE.rawStreamDays = Number(d || 0);
  STATE.rawJumpFocusEventId = null;
  loadSourceRawStream(source);
}

function toggleRawExpanded(id) {
  STATE.rawStreamExpandedIds = { ...(STATE.rawStreamExpandedIds || {}), [id]: !(STATE.rawStreamExpandedIds || {})[id] };
  renderChannels();
}

function setRawStreamKind(source, k) {
  const closed = _closeAllChannelPopovers();
  STATE.rawStreamKind = k;
  STATE.rawJumpFocusEventId = null;
  if (closed) renderChannels();
  loadSourceRawStream(source);
}

function setRawStreamSub(source, s) {
  const closed = _closeAllChannelPopovers();
  STATE.rawStreamSub = s;
  STATE.rawJumpFocusEventId = null;
  if (closed) renderChannels();
  loadSourceRawStream(source);
}

function setRawStreamDomain(dom) {
  STATE.rawStreamDomain = (STATE.rawStreamDomain === dom) ? "" : String(dom || "");
  STATE.rawJumpFocusEventId = null;
  loadSourceRawStream("browser");
}

function setClipboardTab(tab) {
  const next = tab === "saved" || tab === "history" ? tab : "history";
  const closed = _closeAllChannelPopovers();
  if (STATE.clipboardTab !== next) STATE.rawStreamSub = "all";
  STATE.clipboardTab = next;
  if (next === "history") STATE.clipboardBoard = "all";
  STATE.rawJumpFocusEventId = null;
  if (closed) renderChannels();
  loadSourceRawStream("clipboard");
}

function setClipboardBoard(board) {
  const closed = _closeAllChannelPopovers();
  STATE.clipboardBoard = String(board || "all");
  STATE.rawJumpFocusEventId = null;
  if (closed) renderChannels();
  loadSourceRawStream("clipboard");
}

async function toggleClipboardStar(eventId, saved) {
  if (!eventId) return;
  if (_closeAllChannelPopovers()) renderChannels();
  try {
    await _chFetchJson("/api/channels/clipboard/star", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ event_id: eventId, saved: Boolean(saved) }),
    });
  } catch (err) {
    showToast(_chErrMsg(err, "更新收藏状态失败"));
    return;
  }
  showToast(saved ? "已加入收藏资料" : "已从收藏资料移除");
  await loadSourceRawStream("clipboard");
}

function clearRawStreamFilters(source) {
  const src = source || STATE.rawStreamSource || STATE.selectedChannel;
  _closeAllChannelPopovers();
  clearTimeout(_rawQTimer);
  STATE.rawStreamKind = "all";
  STATE.rawStreamSub = "all";
  STATE.rawStreamDomain = "";
  STATE.rawStreamQuery = "";
  if (src === "clipboard") STATE.clipboardBoard = "all";
  STATE.rawJumpFocusEventId = null;
  if (src === "window" || src === "browser") STATE.rawStreamDays = 0;
  if (src) loadSourceRawStream(src);
}

const _RAW_FULLTEXT_CACHE_MAX = 60;
const _rawFullTextCacheOrder = [];

function _rawFullTextCacheTouch(eventId) {
  const k = String(eventId);
  const idx = _rawFullTextCacheOrder.indexOf(k);
  if (idx >= 0) _rawFullTextCacheOrder.splice(idx, 1);
  _rawFullTextCacheOrder.push(k);
}

function _rawFullTextCacheGet(eventId) {
  const k = String(eventId);
  const cache = STATE.rawFullTextCache;
  if (!cache || !Object.prototype.hasOwnProperty.call(cache, k)) return undefined;
  _rawFullTextCacheTouch(k);
  return cache[k];
}

function _rawFullTextCacheSet(eventId, text) {
  const k = String(eventId);
  const next = { ...(STATE.rawFullTextCache || {}) };
  for (let i = _rawFullTextCacheOrder.length - 1; i >= 0; i--) {
    if (!Object.prototype.hasOwnProperty.call(next, _rawFullTextCacheOrder[i])) {
      _rawFullTextCacheOrder.splice(i, 1);
    }
  }
  next[k] = text;
  _rawFullTextCacheTouch(k);
  while (_rawFullTextCacheOrder.length > _RAW_FULLTEXT_CACHE_MAX) {
    const oldest = _rawFullTextCacheOrder.shift();
    if (oldest !== undefined) delete next[oldest];
  }
  let extraKeys = Object.keys(next);
  if (extraKeys.length > _RAW_FULLTEXT_CACHE_MAX) {
    for (const ek of extraKeys) {
      if (Object.keys(next).length <= _RAW_FULLTEXT_CACHE_MAX) break;
      if (ek !== k) {
        delete next[ek];
        const oi = _rawFullTextCacheOrder.indexOf(ek);
        if (oi >= 0) _rawFullTextCacheOrder.splice(oi, 1);
      }
    }
  }
  STATE.rawFullTextCache = next;
}

function _rawFullTextCacheDelete(eventId) {
  const k = String(eventId);
  if (STATE.rawFullTextCache && Object.prototype.hasOwnProperty.call(STATE.rawFullTextCache, k)) {
    delete STATE.rawFullTextCache[k];
  }
  const idx = _rawFullTextCacheOrder.indexOf(k);
  if (idx >= 0) _rawFullTextCacheOrder.splice(idx, 1);
}

async function loadRawEventFullText(eventId) {
  if (!eventId) return "";
  const cached = _rawFullTextCacheGet(eventId);
  if (cached !== undefined) return cached;
  STATE.rawFullTextLoading = { ...(STATE.rawFullTextLoading || {}), [eventId]: true };
  renderChannels();
  try {
    const res = await _chFetchJson(`/api/channels/source/event/${encodeURIComponent(eventId)}/full?limit=200000`);
    if (res && typeof res.text === "string") {
      _rawFullTextCacheSet(eventId, res.text);
      showToast(`已加载完整原文（共 ${fmtNum(res.total_chars || res.text.length)} 字）`);
      return res.text;
    }
    showToast((res && res.detail) || "加载完整原文失败");
    return "";
  } catch (err) {
    showToast(_chErrMsg(err, "加载完整原文失败"));
    return "";
  } finally {
    const nextL = { ...(STATE.rawFullTextLoading || {}) };
    delete nextL[eventId];
    STATE.rawFullTextLoading = nextL;
    renderChannels();
  }
}

let _rawQTimer = null;
function setRawStreamQuery(source, val) {
  STATE.rawStreamQuery = String(val || "");
  STATE.rawJumpFocusEventId = null;
  if (_closeAllChannelPopovers()) renderChannels();
  clearTimeout(_rawQTimer);
  _rawQTimer = setTimeout(() => loadSourceRawStream(source), 180);
}

async function syncCalendarViaNativeEventKit(pluginId, promptIfNeeded = true, skipPrimer = false) {
  const ch = ((STATE.channels || {}).channels || []).find(c => c.source === "calendar.local" || c.plugin_id === pluginId) || {};
  const cfg = ch.config || {};
  const daysBack = Math.max(1, Math.min(365, parseInt(String(cfg.days_back || "30"), 10) || 30));
  const daysAhead = Math.max(1, Math.min(180, parseInt(String(cfg.days_ahead || "14"), 10) || 14));
  const includeReminders = cfg.include_reminders !== undefined ? Boolean(cfg.include_reminders) : true;
  const includeSubscriptions = Boolean(cfg.include_subscriptions);

  // Pre-permission primer: when calendar permission is not yet granted, refresh fresh native status before opening primer
  if (!skipPrimer && promptIfNeeded && typeof hasNativeActionBridge === "function" && hasNativeActionBridge() && typeof openPermissionPrimer === "function") {
    let perms = (STATE.nativeStatus && STATE.nativeStatus.permissions) || {};
    if (!perms.calendar) {
      const fresh = await refreshNativeHostStatus();
      perms = (fresh && fresh.permissions) || perms;
    }
    if (!perms.calendar) {
      openPermissionPrimer("calendars", {
        contextReason: "读取日程需要日历的「完全访问」权限。Raw Memory 不修改日程。同步提醒事项需单独授权。",
        continueLabel: "立即同步日历与提醒",
        onGranted: () => syncCalendarViaNativeEventKit(pluginId, false, true),
      });
      return { ok: false, status: "primer_opened" };
    }
  }

  showToast("正在同步系统日历与提醒…");
  const res = await callNativeAction("syncCalendar", {
    daysBack,
    daysAhead,
    includeReminders,
    includeSubscriptions,
    promptIfNeeded: Boolean(promptIfNeeded),
  });
  if (res) {
    STATE.lastCalendarSyncResult = res;
  }
  if (res && res.permissions) {
    STATE.nativeStatus = { ...(STATE.nativeStatus || { ok: true }), permissions: res.permissions };
  }
  if (!res || !res.ok) {
    showToast((res && res.note) || "系统日历同步未完成");
    if (res && res.status === "permission_denied") {
      if (typeof openPermissionPrimer === "function") {
        openPermissionPrimer("calendars", {
          contextReason: (res && res.note) || "读取日程需要日历的「完全访问」权限。Raw Memory 不修改日程。",
          continueLabel: "重新同步日历与提醒",
          onGranted: () => syncCalendarViaNativeEventKit(pluginId, false, true),
        });
      } else {
        STATE.showChatConfig = true;
        renderChannels();
      }
    }
    return res;
  }
  showToast(res.note || `原生同步完成 · 新增 ${res.created || 0} 条`);
  await loadChannels();
  await loadSourceRawStream("calendar.local");
  return res;
}

async function triggerRawPluginSync(pluginId, actionId, actionLabel, source) {
  if (
    source === "calendar.local"
    && (actionId === "sync" || actionId === "sync_now")
    && typeof hasNativeActionBridge === "function"
    && hasNativeActionBridge()
  ) {
    await syncCalendarViaNativeEventKit(pluginId, true);
    return;
  }
  await runPluginAction(pluginId, actionId, actionLabel);
  await loadChannels();
  await loadSourceRawStream(source);
}

function _voiceVerificationMeta(item) {
  const ctx = (item && item.context) || {};
  const statusRaw = String((item && item.transcript_status) || ctx.transcript_status || ctx.verification_status || "").trim().toLowerCase();
  const engLow = String((item && item.asr_engine) || ctx.asr_engine || "").trim().toLowerCase();
  const conn = String((item && item.connector) || "").trim();
  const isVerified = statusRaw
    ? statusRaw === "human_verified"
    : (
        engLow === "manual_import"
        || engLow === "human"
        || engLow === "human_verified"
        || conn === "record-for-agent/manual-import"
        || ctx.human_verified === true
      );
  return isVerified
    ? { status: "human_verified", isVerified: true, chipCls: "ok", pillText: "✓ 已人工校对" }
    : { status: "machine_asr", isVerified: false, chipCls: "amber", pillText: "机器转写" };
}

async function verifyVoiceTranscript(eventId, { verified = true, verifiedText = undefined } = {}) {
  if (!eventId) return;
  const payload = { verified: Boolean(verified) };
  if (verifiedText !== undefined) {
    const trimmed = String(verifiedText || "").trim();
    if (!trimmed) {
      showToast("校对内容不能为空");
      return;
    }
    payload.verified_text = trimmed;
  }
  try {
    await _chFetchJson(`/api/channels/voice/${encodeURIComponent(eventId)}/verify`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    STATE.voiceEditingId = null;
    STATE.voiceEditDraft = "";
    _rawFullTextCacheDelete(eventId);
    showToast(payload.verified ? "已标记为人工校对原文" : "已标回机器转写");
    await loadSourceRawStream("voice");
  } catch (err) {
    showToast("更新转写状态失败：" + String(err.message || err));
  }
}

async function deleteRawStreamEvent(eventId, source) {
  if (!confirm("确定从本地索引移除这条记录？")) return;
  try {
    await _chFetchJson(`/api/channels/source/event/${encodeURIComponent(eventId)}`, { method: "DELETE" });
  } catch (_) {
    showToast("删除失败");
    return;
  }
  showToast("已移除该记录");
  await loadChannels();
  await loadSourceRawStream(source);
}

async function promoteRawStreamEvent(eventId, source) {
  const items = ((STATE.rawStreamData || {}).items || []);
  const it = items.find(x => x.id === eventId);
  if (!it) return;
  const targetType = (it.kind === "task" || it.kind === "reminder" || it.kind === "calendar_event") ? "commitment" : "fact";
  try {
    await _chFetchJson("/api/channels/source/event/promote", {
      maxRetries: 0, method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        event_id: it.id,
        target_type: targetType,
        title: String(it.title || "").slice(0, 120) || "记忆记录",
        body: String(it.body_text || it.title || "").slice(0, 4000),
        scope: it.project ? "project" : "global",
        project: it.project || null,
        tags: Array.isArray(it.tags) ? it.tags.slice(0, 6) : [],
      }),
    });
    showToast("已存为记忆，可回看原文");
  } catch (err) {
    if (err?.status) _showSourceSaveError(err, err.body || {}, "promote-raw", it.id);
    else showToast(_chErrMsg(err, "保存失败"));
    return;
  }
  await loadTimeline();
  if (typeof loadMemoryLibrary === "function") await loadMemoryLibrary();
}

async function copyRawStreamEventForAgent(eventId) {
  const items = ((STATE.rawStreamData || {}).items || []);
  const it = items.find(x => x.id === eventId);
  if (!it) return;
  if (it.privacy_tier !== "shareable") { showToast("这条受保护的原文不能作为 Agent 上下文复制"); return; }
  let bodyText = (STATE.rawFullTextCache || {})[eventId];
  if (bodyText === undefined) {
    if (it.body_truncated) {
      bodyText = await loadRawEventFullText(eventId) || it.body_text || "";
    } else {
      bodyText = it.body_text || "";
    }
  }
  const parts = [
    `[${_rawKindLabel(it.kind)}] ${it.title}`,
    it.actor ? `作者/来源: ${_chActorLabel(it.actor)}` : "",
    it.project ? `项目: ${it.project}` : "",
    it.url ? `链接: ${it.url}` : "",
    `evidence_id: ${it.id}`,
    "",
    bodyText,
  ].filter(Boolean);
  copyTextVal(parts.join("\n"), "已复制该条完整上下文与证据 ID 到剪贴板");
}

async function copyRawStreamBodyOnly(eventId) {
  if (STATE.showVoiceMoreMenu || STATE.showClipDetailMore) _closeChannelCopyMenu();
  const items = ((STATE.rawStreamData || {}).items || []);
  const it = items.find(x => x.id === eventId);
  if (!it) return;
  let bodyText = (STATE.rawFullTextCache || {})[eventId];
  if (bodyText === undefined) {
    if (it.body_truncated) {
      bodyText = await loadRawEventFullText(eventId) || it.body_text || "";
    } else {
      bodyText = it.body_text || "";
    }
  }
  copyTextVal(bodyText || it.url || it.title || "", "已复制完整原文到系统剪贴板");
}

function renderFirstPartySettingsDrawer(ch) {
  const chData = STATE.channels || {};
  const docs = chData.doctors || {};

  if (ch.source === "browser") {
    return `
      <div class="detail-head">
        <strong>浏览器采集与隐私</strong>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="close-config">返回记录</button>
      </div>
      <div class="detail-scroll">${_browserWarehousePanel("br")}</div>
    `;
  }

  if (ch.source === "voice") {
    const aDoc = docs.audio || {};
    const lib = aDoc.library || {};
    const inbox = aDoc.inbox || {};
    const clouds = aDoc.icloud_recordings || [];
    const pending = clouds.reduce((n, c) => n + Number(c.audio_pending_download || 0), 0);
    const pendingMeta = clouds.reduce((n, c) => n + Number(c.metadata_pending_download || 0), 0);
    const resident = clouds.reduce((n, c) => n + Number(c.audio_local || 0), 0);
    const asr = aDoc.asr || {};
    const asrReady = Boolean(asr.sherpa_onnx_installed && asr.sensevoice_ready && asr.silero_vad_ready);
    return `
      <div class="detail-head">
        <div>
          <div style="font-size:15px;font-weight:650;">Record for Agent · 语音采集与转写配置</div>
          <div style="font-size:12px;color:var(--muted);margin-top:2px;">第一方内置连接器 · 同步手表/手机录音库，或直接导入本地音频与转写稿</div>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="close-config">返回阅读</button>
      </div>
      <div class="detail-scroll">
        <div style="max-width:740px;margin:0 auto;display:flex;flex-direction:column;gap:14px;">
          <div class="list">
            <div class="list-pad">
              <div style="font-size:13.5px;font-weight:650;margin-bottom:6px;">Record for Agent 是怎么工作的？</div>
              <div style="font-size:12px;color:var(--fg-2);line-height:1.7;">
                可以从 iCloud Drive、伴随录音库或本地文件导入。语音识别在本机运行。已有转写可直接入库。
              </div>
            </div>
          </div>
          ${clouds.length ? `
            <div class="agent-card">
              <strong>iCloud Drive · Record for Agent</strong>
              <div>本机有 ${fmtNum(resident)} 段录音，另有 ${fmtNum(pending)} 段录音、${fmtNum(pendingMeta)} 份清单待下载。</div>
              ${pending || pendingMeta ? '<div>请在访达中选择需要的日期文件夹，点击“立即下载”。下载后会自动重试，也可手动扫描。</div>' : ''}
              <div><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="reveal-path" data-target="audio_icloud">在访达中打开录音目录</button></div>
            </div>` : ""}

          <div class="agent-grid" style="margin-bottom:0;">
            <div class="agent-card ${lib.available ? "connected" : ""}">
              <div>
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
                  <strong style="font-size:13.5px;">① Record for Agent 录音库</strong>
                  <span class="chip ${lib.available ? "ok" : ""}">${lib.available ? "已发现" : "未安装伴随库"}</span>
                </div>
                <div style="font-size:12px;color:var(--fg-2);margin-top:6px;">
                  ${lib.available ? `库中共有 <strong>${fmtNum(lib.recordings || 0)}</strong> 段录音（含 <strong>${fmtNum(lib.existing_transcripts || 0)}</strong> 条已有转写）。` : "当本机同步了 Apple Watch / iPhone 录音库后会自动发现。"}
                </div>
                <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:6px;word-break:break-all;">${esc(lib.path || "~/Library/Application Support/RecordForAgent/Library")}</div>
              </div>
              <div style="display:flex;gap:6px;padding-top:8px;border-top:1px solid var(--line-2);">
                <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="sync-first-party" data-collector="audio" data-source="voice">立即扫描同步</button>
                ${lib.available ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="reveal-path" data-target="audio_library">打开目录</button>` : ""}
              </div>
            </div>

            <div class="agent-card">
              <div>
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
                  <strong style="font-size:13.5px;">② 直接导入音频 / 转写文本</strong>
                  <span class="chip ${asrReady ? "ok" : "amber"}">${asrReady ? "离线语音转写已就绪" : "支持文本 / 待下载模型"}</span>
                </div>
                <div style="font-size:12px;color:var(--fg-2);margin-top:6px;">
                  选择本地 <code>.txt / .md</code> 转写稿立即入库，或选择 <code>.m4a / .wav / .mp3 / .caf</code> 音频投放到收件箱（收件箱共 <strong>${fmtNum(inbox.pending_sidecars || 0)}</strong> 份清单）。
                </div>
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="voice-models">管理离线转写模型</button>
              </div>
              <div style="display:flex;gap:6px;padding-top:8px;border-top:1px solid var(--line-2);flex-wrap:wrap;">
                <input id="voiceFileUpload" type="file" accept=".txt,.md,.m4a,.wav,.mp3,.caf,.ogg,.opus" style="display:none;" />
                <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="pick-voice-settings-upload">选择音频或转写稿</button>
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="reveal-path" data-target="audio_inbox">打开收件箱</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  if (ch.source === "clipboard") {
    const cDoc = docs.clipcontext || {};
    const snap = cDoc.snapshot || {};
    const rawM = cDoc.raw_manifest || {};
    const prod = cDoc.producer || {};
    const prodChecked = Boolean(prod.checked);
    const prodRunning = prod.running === true;
    const staleHrs = Number.isFinite(Number(cDoc.archive_age_seconds))
      ? Math.floor(Number(cDoc.archive_age_seconds) / 3600)
      : 0;
    const prodChipText = !prodChecked
      ? "待检测"
      : prodRunning
        ? "运行中"
        : staleHrs >= 1
          ? `未运行 · 已停更 ${staleHrs} 小时`
          : "未运行";
    const prodChipCls = !prodChecked ? "" : prodRunning ? "ok" : "amber";
    return `
      <div class="detail-head">
        <div>
          <div style="font-size:15px;font-weight:650;">Clip for Agent · 剪贴板采集与隐私防火墙</div>
          <div style="font-size:12px;color:var(--muted);margin-top:2px;">第一方内置连接器 · 实时追踪本机剪贴板文本、代码、链接与图片元信息</div>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="close-config">返回阅读</button>
      </div>
      <div class="detail-scroll">
        <div style="max-width:740px;margin:0 auto;display:flex;flex-direction:column;gap:14px;">
          <div class="list">
            <div class="cfg-row">
              <div>
                <div style="font-size:13px;font-weight:600;">Clip for Agent 采集进程状态</div>
                <div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px;word-break:break-all;">${esc(prod.app_path || "未在应用程序目录检测到 Clip for Agent.app")}</div>
              </div>
              <span class="chip ${prodChipCls}">${esc(prodChipText)}</span>
            </div>
            <div class="cfg-row">
              <div>
                <div style="font-size:13px;font-weight:600;">Clip for Agent 实时快照源</div>
                <div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px;word-break:break-all;">${esc(snap.path || "未配置")}</div>
              </div>
              <span class="chip ${snap.available ? "ok" : "amber"}">${snap.available ? `就绪 · ${fmtNum(snap.item_count || 0)} 条` : "未检测到快照"}</span>
            </div>
            <div class="cfg-row">
              <div>
                <div style="font-size:13px;font-weight:600;">分片历史归档源</div>
                <div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px;word-break:break-all;">${esc(rawM.path || "未配置")}</div>
              </div>
              <span class="chip ${rawM.available ? "ok" : ""}">${rawM.available ? `${fmtNum(rawM.chunk_count || 0)} 个分片` : "可选"}</span>
            </div>
            <div class="cfg-row">
              <div>
                <div style="font-size:13px;font-weight:600;">敏感剪贴板防火墙</div>
                <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">自动拦截 1Password / Bitwarden / macOS 钥匙串及系统隐私剪贴板密码字段，永不落盘。</div>
              </div>
              <span class="chip ok">已开启</span>
            </div>
          </div>
          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="sync-first-party" data-collector="clipcontext" data-source="clipboard">立即同步最新剪贴板</button>
          </div>
        </div>
      </div>
    `;
  }

  const doc = ch.source === "window" ? (docs.window || {}) : (docs.ai_chat || {});
  const providers = Array.isArray(doc.providers) ? doc.providers
    : Object.entries(doc.providers || {}).map(([provider, info]) => ({provider, ...info}));
  const report = STATE.aiLastSync;
  const reasons = {pending_tail:"文件末行尚未完成",pending_bodies:"消息正文尚未写入",malformed_records:"格式异常",read_or_delivery_error:"读取或保存失败"};
  const gaps = Object.entries(report?.gaps || {}).flatMap(([source, details]) =>
    Object.entries(details).map(([why, count]) => esc(_providerDisplayName(source)) + " · " + esc(reasons[why] || why) + " × " + Number(count)));
  const localizedDesc = CHANNEL_DESCRIPTIONS_ZH[ch.source] || ch.description || "";
  return `
    <div class="detail-head">
      <div style="min-width:0;flex:1 1 280px;">
        <div style="font-size:15px;font-weight:650;">${esc(channelDisplayName(ch))} · 第一方连接器状态与设置</div>
        <div style="font-size:12px;color:var(--muted);margin-top:2px;">${esc(localizedDesc)}</div>
      </div>
      <button type="button" class="md-btn md-btn--outlined md-btn--compact" style="flex:none;" data-ch-action="close-config">返回阅读</button>
    </div>
    <div class="detail-scroll">
      <div style="max-width:740px;margin:0 auto;display:flex;flex-direction:column;gap:14px;">
        <div class="list">
          <div class="cfg-row">
            <div>
              <div style="font-size:13px;font-weight:600;">连接器类型</div>
              <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">内置采集器（后台自动增量同步，也可随时手动同步）</div>
            </div>
            <span class="chip accent">第一方内置</span>
          </div>
          ${_channelAgentNotice()}
          <div class="cfg-row">
            <div>
              <div style="font-size:13px;font-weight:600;">数据来源标识</div>
              <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">供检索与自动化规则按来源精确过滤</div>
            </div>
            <span class="chip mono">${esc(ch.source)}</span>
          </div>
          ${ch.source === "window" ? `
          <div class="cfg-row">
            <div>
              <div style="font-size:13px;font-weight:600;">辅助功能权限（窗口标题与 AXDocument）</div>
              <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">${doc.accessibility_trusted === false || doc.accessibility_needs_permission === true ? "近期采集未获得辅助功能权限，请前往「系统设置 → 隐私与安全性 → 辅助功能」重新勾选 Raw Memory。" : "用于以平台中立方式读取前台窗口标题与当前打开文档路径。"}</div>
            </div>
            <span class="chip ${doc.accessibility_trusted === false || doc.accessibility_needs_permission === true ? "amber" : (doc.accessibility_trusted === true ? "ok" : "")}">${doc.accessibility_trusted === false || doc.accessibility_needs_permission === true ? "未授权 · 需重新勾选" : (doc.accessibility_trusted === true ? "已授权" : "待观测")}</span>
          </div>
          ` : ""}
        </div>
        ${ch.source === "ai_chat" ? `
          <div class="list"><div class="list-pad">
            <strong>本机历史范围</strong>
            <p>日常同步检查最近 14 天更新的文件。补齐历史会额外检查更早的本机文件，首次读取可能较慢。网页对话请从「历史导入」导入。</p>
            <button class="md-btn md-btn--outlined md-btn--compact" data-ch-action="sync-first-party" data-collector="ai_chat" data-source="ai_chat" data-all-history="1">补齐本机历史</button>
            ${report ? `<p>上次手动同步 · 新增 ${Number(report.created||0)} 条 · 更新 ${Number(report.updated||0)} 条 · 已有 ${Number(report.existing||0)} 条</p>
              ${gaps.length ? gaps.join("<br>") : report.has_gaps || !["ok","idle"].includes(report.status) ? "同步未完成，请检查数据源状态。" : ""}` : ""}
          </div></div>` : ""}
        ${providers.length ? `
          <div class="list">
            <div class="list-pad" style="padding-bottom:6px;"><strong style="font-size:13px;">已探测到的本机 AI 对话客户端</strong></div>
            ${providers.map(p => `
              <div class="cfg-row">
                <div><strong style="font-size:12.5px;">${esc(_providerDisplayName(p.provider || p.name || ""))}</strong> <span class="mono" style="font-size:11px;color:var(--muted);">${esc(p.path || "")}</span></div>
                <span class="chip ${(p.files || p.available) ? "ok" : ""}">${p.files ? `${fmtNum(p.files)} 个会话文件` : (p.available ? "可用" : "未发现")}</span>
              </div>
            `).join("")}
          </div>
        ` : ""}
        ${ch.collector_name ? `
          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="sync-first-party" data-collector="${esc(ch.collector_name)}" data-source="${esc(ch.source)}">立即同步</button>
          </div>
        ` : ""}
      </div>
    </div>
  `;
}

function _groupItemsByDay(items) {
  const groups = [];
  const map = new Map();
  (items || []).forEach(it => {
    const lbl = fmtDayBucket(it.t_start);
    if (!map.has(lbl)) {
      const g = { label: lbl, items: [] };
      map.set(lbl, g);
      groups.push(g);
    }
    map.get(lbl).items.push(it);
  });
  return groups;
}

function renderObsidianKnowledgeBridge(ch) {
  const counts = (ch && ch.counts) || {};
  const total = Number(counts.total || 0);
  const shareable = Number(counts.shareable || 0);
  const isDisabled = ch && ch.enabled === false;
  return `
    <div class="conn-page">
      <div class="conn-scroll">
        <div class="conn-inner">
          <section class="md-surface-card ch-bridge-card" data-obsidian-bridge="1" aria-label="Obsidian 知识库入口已统一">
            <div class="ch-bridge-head">
              <div style="display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap;">
                <span class="row-ic" style="width:38px;height:38px;border-radius:10px;flex:none;">${channelIconSvg("notes.obsidian")}</span>
                <div style="min-width:0;">
                  <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
                    <strong style="font-size:16px;">Obsidian / 本地 Markdown 知识库</strong>
                    <span class="origin-badge first-party">官方</span>
                    <span class="chip">内置</span>
                    <span class="chip ok">已统一至「知识」标签页</span>
                    ${isDisabled ? `<span class="chip amber">当前已关闭</span>` : ""}
                  </div>
                  <div style="font-size:12.5px;color:var(--fg-2);margin-top:4px;line-height:1.6;">
                    为了避免重复入口，Obsidian 与本地 Markdown 的阅读、目录浏览、只读全文渲染与星图关联已统一收敛到左侧「知识」标签页；后台 MCP 检索与证据链保持完全连通。
                  </div>
                </div>
              </div>
            </div>
            <div class="stat-strip" style="margin:0;">
              <div class="stat-cell">
                <div class="stat-num tnum">${fmtNum(total)}</div>
                <div class="stat-lbl">历史已同步笔记事件</div>
                <div class="stat-sub">证据链与检索保持完整</div>
              </div>
              <div class="stat-cell">
                <div class="stat-num tnum">${fmtNum(shareable)}</div>
                <div class="stat-lbl">可由已连接的本机 Agent 使用</div>
              </div>
              <div class="stat-cell">
                <div class="stat-num" style="font-size:16px;">单库 / 双库</div>
                <div class="stat-lbl">挂载模式</div>
                <div class="stat-sub">支持同目录自动去重或附加只读笔记库</div>
              </div>
            </div>
            <div class="ch-bridge-acts">
              <button type="button" class="md-btn md-btn--filled" data-ch-action="jump-knowledge-tab">前往「知识」阅读与图谱 →</button>
              <button type="button" class="md-btn md-btn--tonal" data-ch-action="jump-knowledge-list">浏览全部本地笔记</button>
              <button type="button" class="md-btn md-btn--outlined" data-ch-action="open-plugins-market">管理内置模块开关</button>
            </div>
          </section>
        </div>
      </div>
    </div>
  `;
}

function _buildSyncButtonHtml(ch, labelOverride, variant = "filled") {
  const isPlugin = Boolean(ch.is_plugin);
  const acts = ch.actions || [];
  const primaryAct = acts.find(a => a.id === "sync" || a.id === "sync_now") || acts[0] || null;
  const useNativeCal = ch.source === "calendar.local" && typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
  const btnTone = variant === "tonal" ? "md-btn--tonal" : (variant === "outlined" ? "md-btn--outlined" : "md-btn--filled");
  if (isPlugin) {
    if (!primaryAct) return "";
    const txt = labelOverride || (useNativeCal ? "原生同步" : "同步");
    return `<button type="button" class="md-btn ${btnTone} md-btn--compact" data-action="plugin-action" data-plugin-id="${esc(ch.plugin_id)}" data-action-id="${esc(primaryAct.id)}" data-label="${esc(primaryAct.label)}" data-source="${esc(ch.source)}">${esc(txt)}</button>`;
  }
  if (useNativeCal) {
    return `<button type="button" class="md-btn ${btnTone} md-btn--compact" data-ch-action="sync-cal-native" data-plugin-id="">${esc(labelOverride || "原生同步")}</button>`;
  }
  if (!ch.collector_name) return "";
  return `<button type="button" class="md-btn ${btnTone} md-btn--compact" data-ch-action="sync-first-party" data-collector="${esc(ch.collector_name)}" data-source="${esc(ch.source)}">${esc(labelOverride || "同步")}</button>`;
}

function _renderFullCanvasSettings(ch) {
  const isPlugin = Boolean(ch.is_plugin);
  return `<div class="conn-page">${isPlugin ? renderPluginSettingsDrawer(ch) : renderFirstPartySettingsDrawer(ch)}</div>`;
}

function _monogram(str, fallback = "·") {
  const clean = String(str || "").replace(/^www\./, "").trim();
  if (!clean) return fallback;
  return Array.from(clean)[0].toUpperCase();
}

function renderWindowFocusWorkspace(ch) {
  if (STATE.showChatConfig) return _renderFullCanvasSettings(ch);
  const sameSource = STATE.rawStreamSource === "window";
  const rawErr = sameSource ? STATE.rawStreamError : "";
  const data = sameSource && STATE.rawStreamData
    ? STATE.rawStreamData
    : { total: (ch.counts || {}).total || 0, shareable: (ch.counts || {}).shareable || 0, local_only: (ch.counts || {}).local_only || 0, stats: {}, items: [] };
  const stats = data.stats || {};
  const byApp = Array.isArray(stats.by_app) ? stats.by_app : [];
  const totalDwell = Number(stats.total_dwell_ms || 0);
  const topApp = byApp[0] || null;
  const maxAppDwell = topApp ? Math.max(1, Number(topApp.dwell_ms || 1)) : 1;
  const items = data.items || [];
  const grouped = _groupItemsByDay(items);
  const curDays = Number(STATE.rawStreamDays || 0);
  const activeAppFilter = STATE.rawStreamSub && STATE.rawStreamSub !== "all" ? STATE.rawStreamSub : "";
  const axGranted = Boolean(STATE.nativeStatus && STATE.nativeStatus.permissions && STATE.nativeStatus.permissions.accessibility);
  const showAxHint = (stats.sessions || 0) > 0 && (stats.titled_count || 0) === 0 && !axGranted;

  return `
    <div class="conn-page">
      <div class="conn-head">
        <div style="display:flex;align-items:center;gap:8px;min-width:0;flex-wrap:wrap;">
          <span class="mid-title">窗口焦点</span>
          <span class="origin-badge first-party">官方</span>
          <span style="font-size:12px;color:var(--muted);">前台应用停留时长与深度专注时间线</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <div class="md-seg" role="tablist" aria-label="时间范围">
            <button type="button" class="md-seg-btn ${curDays === 1 ? "on" : ""}" data-ch-action="set-raw-days" data-source="window" data-days="1">24h</button>
            <button type="button" class="md-seg-btn ${curDays === 7 ? "on" : ""}" data-ch-action="set-raw-days" data-source="window" data-days="7">近 7 天</button>
            <button type="button" class="md-seg-btn ${curDays === 30 ? "on" : ""}" data-ch-action="set-raw-days" data-source="window" data-days="30">近 30 天</button>
            <button type="button" class="md-seg-btn ${curDays === 0 ? "on" : ""}" data-ch-action="set-raw-days" data-source="window" data-days="0">全部</button>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-config">设置</button>
          ${_buildSyncButtonHtml(ch)}
        </div>
      </div>

      <div class="conn-scroll">
        <div class="conn-inner">
          <div class="stat-strip" style="margin-bottom:0;">
            <div class="stat-cell">
              <div class="stat-num">${esc(fmtDurationHuman(totalDwell))}</div>
              <div class="stat-lbl">累计专注时长</div>
              <div class="stat-sub">${fmtNum(stats.sessions || data.total || 0)} 次专注片段</div>
            </div>
            <div class="stat-cell">
              <div class="stat-num">${fmtNum(stats.deep_sessions || 0)}</div>
              <div class="stat-lbl">深度专注 (≥ 2 分钟)</div>
              <div class="stat-sub">自动过滤 &lt;10s 切屏抖动</div>
            </div>
            <div class="stat-cell">
              <div class="stat-num" style="font-size:18px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(topApp ? topApp.app_name : "—")}</div>
              <div class="stat-lbl">最专注应用</div>
              <div class="stat-sub">${topApp ? `${fmtDurationHuman(topApp.dwell_ms)} · ${topApp.sessions} 次` : "暂无数据"}</div>
            </div>
            <div class="stat-cell">
              <div class="stat-num">${fmtNum(stats.app_count || byApp.length)}</div>
              <div class="stat-lbl">活跃应用数</div>
            </div>
          </div>

          ${showAxHint ? `
            <div class="hint-banner">
              <span>当前仅记录前台应用名称与停留时长；授予 macOS「辅助功能」权限后可同时采集具体窗口标题（自动过滤密码管理器与无痕窗口）。</span>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-perm-primer" data-pane="accessibility">前往开启辅助功能</button>
            </div>
          ` : ""}

          ${byApp.length ? `
            <div class="ma-z0-sec-head">
              <span class="ma-sec-title">应用专注时长分布（点击应用可筛选下方记录）</span>
              ${activeAppFilter ? `<button type="button" class="md-chip on" data-ch-action="set-raw-sub" data-source="window" data-sub="all">已筛选：${esc(activeAppFilter)} ✕</button>` : `<span style="font-size:11.5px;color:var(--muted);">按停留时长降序</span>`}
            </div>
            <section class="md-surface-card ch-card">
              <div class="focus-bars">
                ${byApp.slice(0, 8).map(app => {
                  const isOn = activeAppFilter === app.app_name;
                  const pctW = Math.max(2, Math.round((Number(app.dwell_ms || 0) / maxAppDwell) * 100));
                  const sharePct = totalDwell > 0 ? Math.round((Number(app.dwell_ms || 0) / totalDwell) * 100) : 0;
                  return `
                    <button type="button" class="focus-bar-btn ${isOn ? "on" : ""}" data-action="filter-sub" data-source="window" data-sub="${esc(isOn ? "all" : app.app_name)}">
                      <span class="focus-app-lbl">
                        <span class="focus-app-name">${esc(app.app_name)}</span>
                      </span>
                      <span class="focus-track"><span class="focus-fill" style="width:${pctW}%;"></span></span>
                      <span class="focus-bar-meta">${esc(fmtDurationHuman(app.dwell_ms))} · ${sharePct}%</span>
                    </button>`;
                }).join("")}
              </div>
            </section>
          ` : ""}

          <div class="conn-toolbar">
            <div class="conn-toolbar-left">
              <input id="rawStreamSearchInput" data-source="window" type="text" style="width:240px;height:32px;font-size:12px;" value="${esc(STATE.rawStreamQuery || "")}" placeholder="搜索应用名或窗口标题…" />
            </div>
            <span style="font-size:11.5px;color:var(--muted);">展示最近 ${items.length} 条片段</span>
          </div>

          <div class="list window-stream" style="margin-bottom:0;">
            ${STATE.rawStreamLoading && !items.length
              ? `<div class="empty">加载专注记录中…</div>`
              : (grouped.length
                  ? grouped.map(g => {
                      const dayMs = g.items.reduce((s, it) => s + Number(it.dwell_ms || 0), 0);
                      return `
                        <div class="feed-day-hdr">
                          <span>${esc(g.label)}</span>
                          <span class="mono">当前所列 ${g.items.length} 段 · ${esc(fmtDurationHuman(dayMs))}</span>
                        </div>
                        ${g.items.map(it => {
                          const appName = it.app_name || _shortBundle(it.app_bundle) || it.title || "应用";
                          const winTitle = ((it.context || {}).window_title || "").trim();
                          const tRange = it.t_end && it.t_end > it.t_start
                            ? `${fmtClockOnly(it.t_start)}–${fmtClockOnly(it.t_end)}`
                            : fmtClockOnly(it.t_start);
                          const barPct = Math.max(6, Math.min(100, Math.round((Number(it.dwell_ms || 0) / 300000) * 100)));
                          return `
                            <div class="feed-row ${STATE.rawJumpFocusEventId === it.id ? "is-jump-focus" : ""}" data-event-id="${esc(it.id)}">
                              <span class="feed-time">${esc(tRange)}</span>
                              <span class="feed-monogram">${esc(_monogram(appName, "W"))}</span>
                              <div class="feed-main">
                                <div class="feed-title">
                                  <span class="feed-title-txt">${esc(appName)}</span>
                                  ${it.project ? `<span class="chip accent">${esc(it.project)}</span>` : ""}
                                </div>
                                <div class="feed-sub">
                                  <span class="feed-sub-clip">${esc(winTitle || (it.app_bundle ? _shortBundle(it.app_bundle) : "前台专注会话"))}</span>
                                </div>
                              </div>
                              <div class="feed-dur-bar" title="专注时长 ${esc(fmtDurationHuman(it.dwell_ms))}"><div class="feed-dur-fill" style="width:${barPct}%;"></div></div>
                              <span class="mono" style="width:58px;text-align:right;font-size:11.5px;color:var(--fg-2);flex:none;">${esc(fmtDurationHuman(it.dwell_ms))}</span>
                              <div class="feed-acts">
                                ${_renderDerivedMemoryBadge(it, { compact: true })}
                                ${_restrictedRecordTag(it) || `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="promote-raw" data-event-id="${esc(it.id)}" data-source="window">存为记忆</button>`}
                                <button type="button" class="md-btn md-btn--danger md-btn--compact" title="删除记录" data-ch-action="delete-raw" data-event-id="${esc(it.id)}" data-source="window">删除</button>
                              </div>
                            </div>`;
                        }).join("")}`;
                    }).join("")
                  : (rawErr
                      ? _renderRawStreamErrorHtml("window", rawErr)
                      : `<div class="empty"><strong>当前筛选暂无焦点记录</strong>切换到「全部」或在电脑上正常使用应用 10 秒以上，Raw Memory 将自动零延迟记录。<div style="margin-top:10px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-raw-filters" data-source="window">清空筛选条件</button></div></div>`))}
          </div>
        </div>
      </div>
    </div>
  `;
}

function browserEvidenceDetails(ev, visit, folder) {
  if (!ev) return "来源未标注";
  const body = {
    dom: "当页 DOM", native_document: "原生文档", embedded_markdown: "页内 Markdown",
    alternate_markdown: "另取的 Markdown", json_ld: "页面结构化数据", metadata: "页面摘要",
    metadata_only: "仅元数据", public_refetch: "事后补抓", unknown: "内容来源未标注",
    empty: "无可用正文", selection: "选区摘录", none: "",
  };
  const actions = {
    link_click: "链接点击", button_click: "按钮点击", control_click: "控件点击",
    submit: "提交事件", foreground: "前台活动", scroll: "滚动位置变化",
    copy_event: "复制事件", selection: "选区变化", clip: "主动剪藏", pin: "主动收藏",
  };
  const reactions = {
    like: "已点赞", unlike: "取消点赞", save: "已收藏", unsave: "取消收藏",
    repost: "已转发", unrepost: "取消转发", follow: "已关注", unfollow: "取消关注",
    upvote: "已投赞成票", unupvote: "撤销赞成票", downvote: "已投反对票", undownvote: "撤销反对票",
  };
  const changes = { added: "新增", removed: "移除", moved: "移动", edited: "编辑" };
  const progress = visit?.progress || ev;
  const incoming = visit?.incoming || ev;
  const fields = [];
  const refs = [ev.capture_method === "mv3" ? "扩展" : ev.capture_method === "history" ? "历史库" : "来源未知"];
  if (ev.browser_source === "user_label") refs.push("用户标注");
  if (ev.browser === "unknown" && ev.engine === "chromium") refs.push("Chromium 内核");
  if (ev.profile_ref) refs.push("配置 " + ev.profile_ref.slice(0, 6));
  if (ev.page_ref) refs.push("页面 " + ev.page_ref.slice(0, 6));
  if (ev.visit_ref) refs.push("访问 " + ev.visit_ref.slice(0, 6));
  if (ev.visits?.length) fields.push(ev.visits.length + " 次访问合并");
  if (ev.synced_visit) fields.push("同步记录");
  if (ev.content_source === "dom") refs.push(body.dom);
  else if (body[ev.content_source]) fields.push(body[ev.content_source]);
  const observed = browserObjectTime(ev.content_observed_at_ms);
  if (observed) refs.push("采集于 " + observed);
  if (ev.truncated) fields.push("已截断");
  if (ev.action === "note" && Object.hasOwn(BROWSER_NOTE_TARGETS, ev.note_target)) {
    fields.push("主动标记" + BROWSER_NOTE_TARGETS[ev.note_target]);
  } else if (actions[ev.action]) fields.push(actions[ev.action]);
  const size = ev.article_estimate || ev;
  if (size.han_chars || size.latin_words) {
    const label = ev.article_estimate ? (size.truncated ? "文章局部估算 " : "文章区域约 ") : "提取到 ";
    fields.push(label + [size.han_chars && size.han_chars + " 个汉字", size.latin_words && size.latin_words + " 个拉丁词或数字"].filter(Boolean).join("，"));
  }
  if (ev.item_type) {
    const type = { post: "帖子", article: "文章", comment: "评论", product: "商品", video: "视频", audio: "音频" };
    const source = { permalink: "有独立链接", identifier: "按页面内编号识别", local: "仅能定位到当时的页面" };
    if (type[ev.item_type]) fields.unshift(type[ev.item_type]);
    if (source[ev.object_source]) refs.push(source[ev.object_source]);
  }
  if (Number.isFinite(ev.playback_ms) && ev.playback_ms >= 0) {
    fields.push("前台播放 " + (ev.playback_ms / 1000).toFixed(1) + " 秒");
    if (Number.isFinite(ev.played_ms) && ev.played_ms >= 0) fields.push("媒体进度增加 " + (ev.played_ms / 1000).toFixed(1) + " 秒");
    if (Number.isFinite(ev.duration_ms) && ev.duration_ms > 0) refs.push("总长 " + (ev.duration_ms / 1000).toFixed(1) + " 秒");
  }
  if (ev.item_ref) refs.push("条目 " + ev.item_ref.slice(0, 6));
  const published = browserObjectTime(ev.item_published_at_ms);
  if (published) refs.push("发布于 " + published);
  if (ev.item_visible_ms != null) {
    fields.push("前台可见 " + (ev.item_visible_ms / 1000).toFixed(1) + " 秒");
  } else if (progress.foreground_ms != null && !ev.item_ref && !ev.target_match) {
    fields.push((progress.boundary ? "累计前台 " : "记录时前台 ") + (progress.foreground_ms / 1000).toFixed(1) + " 秒");
    if (progress.focus_count > 1) fields.push("分 " + progress.focus_count + " 段停留");
    if (progress.scroll_depth != null) fields.push("最深滚动 " + Math.round(100 * progress.scroll_depth) + "%");
    if (progress.viewport_coverage != null) fields.push("停留区域约 " + Math.round(100 * progress.viewport_coverage) + "%");
  }
  if (reactions[ev.action]) {
    const label = reactions[ev.action].replace(/^已/, "");
    if (ev.reaction_evidence === "ui_transition") fields.push("页面显示「" + reactions[ev.action] + "」");
    else if (ev.reaction_evidence === "rolled_back") fields.push(label + "后页面恢复原状");
    else fields.push("点击「" + label + "」· 结果未确认");
  }
  if (ev.bookmark_ref) refs.push("书签 " + ev.bookmark_ref.slice(0, 6));
  if (folder) fields.push("收藏夹 " + folder);
  if (visit?.bookmark?.folder) fields.push("最近快照在 " + visit.bookmark.folder);
  if (ev.bookmark_state === "absent") fields.push("恢复同步后的快照中未见此书签");
  if (ev.bookmark_state === "present") fields.push("恢复同步后的快照中仍有此书签");
  if (changes[ev.bookmark_change]) fields.push("对比书签文件发现" + changes[ev.bookmark_change]);
  if (incoming.from_visit_ref) {
    fields.push(incoming.navigation_source === "opener_tab" ? "新标签打开" : "同标签跳转");
    refs.push("来源访问 " + incoming.from_visit_ref.slice(0, 6));
    if (incoming.from_item_ref) refs.push("来源条目 " + incoming.from_item_ref.slice(0, 6));
    if (incoming.source_url) {
      try { fields.push(new URL(incoming.source_url).hostname); } catch (_) {}
    }
  }
  if (ev.history_duration_ms != null) fields.push("历史库时长 " + Math.round(ev.history_duration_ms / 1000) + " 秒");
  return `<details class="browser-proof">
    <summary>${esc(fields.join(" · "))} <span>采集详情</span></summary>
    <div>${esc(refs.join(" · "))}</div>
  </details>`;
}

function browserSourceLink(it) {
  if (it.kind !== "page_read" && it.kind !== "link_follow") return "";
  const item = it.local_visit?.item;
  const url = safeExternalUrl(item?.url || it.local_visit?.incoming?.source_url);
  if (!url) return "";
  const label = item?.title || (item ? "来源条目" : "来源网页");
  return `<div class="browser-origin">来源 · <a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a></div>`;
}

// The local browser projection is separate from the raw stream. Request one
// bounded page at a time, and fetch history only for the selected object.
const BROWSER_REACTIONS = {
  like: "点赞", unlike: "取消点赞", save: "收藏", unsave: "取消收藏",
  repost: "转发", unrepost: "取消转发", upvote: "投赞成票", unupvote: "撤销赞成票",
  downvote: "投反对票", undownvote: "撤销反对票", follow: "关注", unfollow: "取消关注",
};
const BROWSER_RELATIONS = {
  bookmarked: "加入浏览器书签", liked: "点赞", saved: "收藏", reposted: "转发", upvoted: "投赞成票", downvoted: "投反对票", followed: "关注",
};
const BROWSER_PAGE_ACTIONS = {
  note: BROWSER_NOTE_LABEL,
  pin: "标为重要", selection: "选区摘录", copy_event: "复制事件", clip: "主动剪藏", link_follow: "链接跳转",
  link_click: "点击链接", button_click: "点击按钮", control_click: "点击控件", submit: "提交事件",
  scroll: "滚动", foreground: "前台活动", added: "新增书签", removed: "移除书签", edited: "编辑书签", moved: "移动书签",
};
const BROWSER_OBJECT_TYPES = {
  page: "网页", article: "文章", post: "帖子", comment: "评论", product: "商品",
  video: "视频", audio: "音频", bookmark: "书签", search: "搜索",
};

function browserViewSwitch(byObject) {
  return `<div class="md-seg" role="group" aria-label="浏览器视图">
    <button type="button" class="md-seg-btn ${byObject ? "on" : ""}" aria-pressed="${byObject}" data-ch-action="browser-objects">按内容</button>
    <button type="button" class="md-seg-btn ${byObject ? "" : "on"}" aria-pressed="${!byObject}" data-ch-action="browser-raw">原始记录</button>
  </div>`;
}

// The main browser channel loads the clean list on entry. Raw browsing
// remains explicit and scoped to this visit. Debug always starts at L0.
function prepareBrowserChannel() {
  if (STATE.selectedChannel !== "browser") return;
  if (STATE.pendingJumpSource === "browser" && STATE.pendingJumpEventId) {
    closeBrowserObjects(true);
  } else if (!STATE.browserRawMode && !STATE.browserObjects) {
    openBrowserObjects();
  }
}

function openBrowserObjects() {
  clearTimeout(_rawQTimer);
  if (STATE.rawStreamSource === "browser") {
    ++_rawStreamReqSeq;
    STATE.rawStreamLoading = false;
    STATE.rawJumpFocusEventId = null;
  }
  closeBrowserObjects();
  STATE.browserObjects = { filters: { days: 0, sort: "recent" } };
}

function closeBrowserObjects(raw = false) {
  STATE.browserObjects?.request?.abort();
  STATE.browserObjects = null;
  STATE.browserRawMode = raw;
  if (!raw && STATE.pendingJumpSource === "browser") {
    STATE.pendingJumpSource = STATE.pendingJumpEventId = STATE.pendingJumpSessionId = null;
  }
}

async function loadBrowserObjects({ filters, objectId, cursor, back } = {}) {
  const pane = STATE.browserObjects;
  if (!pane) return;
  pane.request?.abort();
  const request = new AbortController();
  pane.request = request;
  if (filters) pane.filters = filters;
  const detail = !!objectId;
  const previous = detail ? pane.detail : pane.data;
  const stack = cursor == null ? [] : (previous?.stack || []);
  const nextStack = back ? stack.slice(0, -1) : [...stack, previous?.cursor || ""];
  const page = { cursor, stack: cursor == null ? [] : nextStack };
  if (!detail) pane.data = null;
  pane.detail = null;
  pane.loadingId = objectId;
  pane.error = false;
  pane.historyErrorId = "";
  pane.pageError = false;
  let transient = false;
  renderChannels();
  const params = new URLSearchParams({limit: "30"});
  if (cursor) params.set("cursor", cursor);
  if (!detail) {
    for (const key of ["q", "domain", "days", "state", "action", "sort"]) {
      const val = pane.filters[key];
      if (val) params.set(key, String(val));
    }
  }
  try {
    if (detail && !/^[a-zA-Z0-9_-]{1,128}$/.test(objectId)) throw Error();
    const suffix = detail ? "/" + encodeURIComponent(objectId) : "";
    transient = true;
    const data = await _chFetchJson("/api/channels/browser/objects" + suffix + "?" + params, {
      signal: request.signal, cache: "no-store", maxRetries: 0,
    });
    transient = false;
    if (pane.request !== request || STATE.browserObjects !== pane) return;
    if (detail) {
      if (!data?.item || data.item.id !== objectId || !Array.isArray(data.history)) throw Error();
      pane.detail = { ...data, ...page };
      pane.data.items = pane.data.items.map(it => it.id === objectId ? data.item : it);
    } else {
      if (!Array.isArray(data?.items)) throw Error();
      pane.data = { ...data, ...page };
    }
  } catch (err) {
    if (pane.request !== request || STATE.browserObjects !== pane) return;
    if (err && typeof err.status === "number" && err.status > 0 && err.status < 500) {
      transient = false;
    }
    // Only transport / service failures can retain a page. A missing or
    // withdrawn object must never leave a local preview or history behind.
    if (transient && detail) {
      if (cursor != null) pane.detail = previous;
      pane.historyErrorId = objectId;
    } else if (transient && cursor != null && previous) {
      pane.data = previous;
      pane.pageError = true;
    } else {
      pane.data = null;
      pane.detail = null;
      pane.error = true;
    }
  } finally {
    if (pane.request === request && STATE.browserObjects === pane) {
      pane.request = null;
      pane.loadingId = "";
      renderChannels();
    }
  }
}

function browserObjectClick(btn, act) {
  const pane = STATE.browserObjects;
  if (act === "browser-objects") {
    if (pane) return;
    openBrowserObjects();
    loadBrowserObjects();
  } else if (act === "browser-raw") {
    if (!pane) return;
    closeBrowserObjects(true);
    renderChannels();
    loadSourceRawStream("browser");
  } else if (pane && act === "browser-object-reset") {
    loadBrowserObjects({ filters: { days: 0, sort: "recent" } });
  } else if (pane && act === "browser-object-refresh") {
    loadBrowserObjects();
  } else if (pane && act === "browser-object-detail") {
    const objectId = btn.dataset.objectId;
    if (objectId === (pane.detail?.item?.id || pane.loadingId)) {
      pane.request?.abort();
      pane.request = null;
      pane.loadingId = "";
      pane.historyErrorId = "";
      pane.detail = null;
      renderChannels();
    } else if (pane.data?.items.some(item => item.id === objectId)) {
      loadBrowserObjects({ objectId });
    }
  } else if (pane && act === "browser-object-page") {
    const objectId = btn.dataset.history ? pane.detail?.item?.id : "";
    const current = objectId ? pane.detail : pane.data;
    const back = btn.dataset.direction === "back";
    const cursor = back ? current?.stack?.at(-1) : current?.next_cursor;
    if (cursor != null) loadBrowserObjects({ objectId, cursor, back });
  }
}

function browserObjectFilters(form) {
  if (!STATE.browserObjects || !form) return;
  const values = Object.fromEntries(new FormData(form));
  const filters = { ...values, q: values.q.trim(), domain: values.domain.trim(), days: Number(values.days) };
  loadBrowserObjects({ filters });
}

function browserObjectPager(data, history = false) {
  const prev = data?.stack?.length || 0;
  if (!prev && !data?.next_cursor) return "";
  const nav = (back, label, disabled) => `<button type="button" class="md-btn md-btn--outlined md-btn--compact"
    data-ch-action="browser-object-page" data-history="${history ? "1" : ""}" data-direction="${back ? "back" : "next"}"
    ${disabled ? "disabled" : ""}>${label}</button>`;
  return `<div class="bo-pager">${nav(true, "上一页", !prev)}<span>第 ${prev + 1} 页</span>
    ${nav(false, "下一页", !data.next_cursor)}</div>`;
}

function browserObjectTime(at) {
  const date = new Date(Number(at));
  return at && Number.isFinite(date.getTime()) ? date.toLocaleString("zh-CN", { hour12: false }) : "";
}

function browserObjectDuration(ms) {
  if (ms < 1000) return Math.round(ms) + " 毫秒";
  if (ms < 60000) return Number((ms / 1000).toFixed(1)) + " 秒";
  return fmtDurationHuman(ms);
}

function browserReactionLabel(action) {
  if (!action || !Object.hasOwn(BROWSER_REACTIONS, action.action)) return "";
  const label = BROWSER_REACTIONS[action.action];
  if (action.evidence === "ui_transition") return label + " · 页面状态已改变";
  if (action.evidence === "rolled_back") return label + "后页面恢复原状";
  return "点击" + label + " · 结果未确认";
}

function browserObjectState(it) {
  const chips = [];
  const note = it.relationship?.noted;
  if (note?.value === true) {
    chips.push(`<span class="chip ok" title="${esc(browserObjectTime(note.observed_at_ms))}">${BROWSER_NOTE_LABEL}</span>`);
  }
  for (const [key, label] of Object.entries(BROWSER_RELATIONS)) {
    const obs = it.relationship?.[key];
    if (obs?.value == null && !obs?.observed_at_ms) continue;
    const status = obs.value === true ? "已" + label : obs.value === false ? "未" + label : label + "状态未知";
    chips.push(`<span class="chip ${obs.value === true ? "ok" : ""}" title="${esc(browserObjectTime(obs.observed_at_ms))}">${status}</span>`);
  }
  const last = it.last_action;
  if (last && last.evidence !== "ui_transition" && browserReactionLabel(last)) {
    chips.push(`<span class="chip amber">${esc(browserReactionLabel(last))}</span>`);
  }
  return chips.length ? `<div class="bo-states">${chips.join("")}</div>` : "";
}

function browserObjectStats(stats) {
  const parts = [];
  for (const [key, name] of [
    ["visible_ms", "前台可见"], ["foreground_ms", "前台停留"], ["history_ms", "历史库时长"],
    ["playback_ms", "播放"], ["played_ms", "媒体进度增加"],
  ]) {
    if (Number(stats?.[key]) > 0) parts.push(name + " " + browserObjectDuration(Number(stats[key])));
  }
  if (stats?.visits > 0) parts.push(fmtNum(stats.visits) + " 次访问");
  if (stats?.focus_count > 1) parts.push("分 " + fmtNum(stats.focus_count) + " 段停留");
  if (stats?.views > 0) parts.push(fmtNum(stats.views) + " 次可见");
  if (stats?.viewport_coverage != null) parts.push("停留区域约 " + Math.round(stats.viewport_coverage * 100) + "%");
  if (stats?.scroll_depth != null) parts.push("最深滚动 " + Math.round(stats.scroll_depth * 100) + "%");
  if (stats?.word_count > 0) parts.push("提取约 " + fmtNum(stats.word_count) + " 字词");
  else if (stats?.article_estimate) {
    const size = (stats.article_estimate.han_chars || 0) + (stats.article_estimate.latin_words || 0);
    if (size) parts.push((stats.article_estimate.truncated ? "局部估算 " : "估算 ") + fmtNum(size) + " 字词");
  }
  return parts.join(" · ");
}

function browserObjectDetails(detail) {
  const it = detail.item;
  const facts = [
    it.published_at_ms && "发布于 " + browserObjectTime(it.published_at_ms),
    it.first_seen_ms && "首次记录 " + browserObjectTime(it.first_seen_ms),
    it.last_seen_ms && "最近记录 " + browserObjectTime(it.last_seen_ms),
    it.object_source === "local" && "仅在当次页面定位",
    it.type === "bookmark" ? "来自浏览器书签快照" : it.object_source === "identifier" && "按站内编号识别",
    it.relationship?.followed?.observed_at_ms && "关注仅表示此处控件的状态，关注对象未核实",
  ].filter(Boolean);
  const href = safeExternalUrl(it.url) || safeExternalUrl(it.page_url);
  const history = detail.history.map(h => {
    const proof = h.evidence_id
      ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-action="jump-source"
           data-source="browser" data-event-id="${esc(h.evidence_id)}">原始记录</button>` : "";
    const action = Object.hasOwn(BROWSER_PAGE_ACTIONS, h.action) ? BROWSER_PAGE_ACTIONS[h.action] : "";
    const event = (browserReactionLabel(h) || action || _rawKindLabel(h.kind)) +
      (h.kind === "content_note" && Object.hasOwn(BROWSER_NOTE_TARGETS, h.note_target)
        ? "（" + BROWSER_NOTE_TARGETS[h.note_target] + "）" : "") +
      (h.evidence === "snapshot_diff" ? "（书签同步时发现）" : "");
    // The page clock on card interactions is not time spent on the card.
    const item = ["object_view", "object_action", "feed_view", "feed_reaction", "media_progress"].includes(h.kind);
    const stats = browserObjectStats(item ? { ...h, foreground_ms: null, scroll_depth: null }
      : { ...h, history_ms: h.history_duration_ms });
    const excerpt = h.text || h.title;
    const outgoing = h.direction === "outgoing";
    const link = h.kind === "link_follow" && safeExternalUrl(outgoing ? h.url : h.source_url);
    return `<li><time>${esc(browserObjectTime(h.at_ms))}</time><div>
      <strong>${esc(event)}</strong>${stats ? ` · ${esc(stats)}` : ""}
      ${link ? `<p>${outgoing ? "打开" : "来自"} <a href="${esc(link)}" target="_blank" rel="noopener noreferrer">${esc(link)}</a></p>` : ""}
      ${excerpt ? `<p>${esc(excerpt)}</p>` : ""}</div>${proof}</li>`;
  }).join("");
  return `<section class="browser-object-details" aria-label="行为历史">
    <div class="bo-info"><span>${esc(facts.join(" · "))}</span>
      ${href ? `<a href="${esc(href)}" rel="noopener noreferrer" target="_blank">${safeExternalUrl(it.url) ? "打开原文" : "打开所属页面"} ↗</a>` : ""}</div>
    <ol>${history || "<li>暂无可用记录</li>"}</ol>${browserObjectPager(detail, true)}</section>`;
}

function browserObjectRow(it, pane) {
  const type = Object.hasOwn(BROWSER_OBJECT_TYPES, it.type) ? BROWSER_OBJECT_TYPES[it.type] : "内容";
  const source = [type, it.author, it.domain, it.browser && it.browser !== "unknown" && it.browser].filter(Boolean);
  const expanded = pane.detail?.item?.id === it.id;
  const loading = pane.loadingId === it.id;
  if (it.quality?.level === "title_only") source.push("仅标题");
  if (it.quality?.level === "hidden") source.push("仅访问或操作");
  const verb = (it.quality?.level === "hidden" && pane.filters.action) || it.last_action?.action;
  const action = Object.hasOwn(BROWSER_REACTIONS, verb) ? "点击" + BROWSER_REACTIONS[verb] :
    Object.hasOwn(BROWSER_PAGE_ACTIONS, verb) ? BROWSER_PAGE_ACTIONS[verb] : "";
  const link = !it.title && !it.text && (safeExternalUrl(it.url) || safeExternalUrl(it.page_url));
  const path = link ? new URL(link).pathname : "";
  const fallback = verb === "note" ? type : action || (it.attention?.playback_ms > 0 ? "媒体播放" : type);
  const heading = it.title || Array.from(it.text || "").slice(0, 80).join("") || [fallback, path && path !== "/" && path].filter(Boolean).join(" · ");
  const body = it.type === "bookmark" ? "" : it.text || "";
  const excerpt = body.startsWith(heading) ? body.slice(heading.length).trim() : heading.includes(body) ? "" : body;
  return `<article class="browser-object">
    <div class="bo-info"><span>${esc(source.join(" · "))}</span>
      <time title="${esc(browserObjectTime(it.last_seen_ms))}">${esc(fmtTimeShort(it.last_seen_ms))}</time></div>
    <div class="bo-main"><strong>${esc(heading)}</strong>${browserObjectState(it)}</div>
    ${excerpt ? `<p>${esc(excerpt)}</p>` : ""}
    <div class="bo-info"><span>${esc(browserObjectStats(it.attention))}</span>
      <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="browser-object-detail"
        aria-expanded="${expanded || loading}" data-object-id="${esc(it.id)}">${expanded || loading ? "收起" : "查看历史"} · ${fmtNum(it.history_count || 0)}</button></div>
    ${pane.historyErrorId === it.id ? '<div role="alert">历史加载失败，请重试。</div>' : ""}
    ${expanded ? browserObjectDetails(pane.detail) : loading ? '<div role="status">正在加载历史…</div>' : ""}
  </article>`;
}

function browserQualityNote(quality) {
  const hidden = Number(quality?.hidden_objects);
  const titles = Number(quality?.title_only_objects);
  const notes = [];
  if (hidden > 0) notes.push("默认隐藏 " + fmtNum(hidden) + " 项");
  if (titles > 0) notes.push(fmtNum(titles) + " 项仅有标题，可按关键词查找");
  const actions = Number(quality?.eligible_actions);
  const linked = Number(quality?.linked_actions);
  const matches = actions > 0 && linked >= 0 && linked <= actions
    ? `全部 ${fmtNum(actions)} 次内容互动中，${fmtNum(linked)} 次可回查对应内容。` : "";
  return `<details class="bo-note"><summary>${notes.join(" · ") || "内容整理说明"}</summary>
    <div>空白页、加载提示和中转记录默认隐藏，可在「原始记录」中查看。以上数量涵盖全部时间。
    ${matches}状态和时长基于全部可用记录，历史点击含未确认或已回退的操作。</div></details>`;
}

function renderBrowserObjects(pane, ch) {
  const { data, filters } = pane;
  const secondary = [filters.state, filters.action].filter(Boolean).length;
  const options = (key, label, entries) => `<select name="${key}" aria-label="${label}">${Object.entries(entries).map(
    ([val, text]) => `<option value="${esc(val)}" ${String(filters[key] ?? "") === val ? "selected" : ""}>${esc(text)}</option>`
  ).join("")}</select>`;
  const status = { "": "全部状态", noted: BROWSER_NOTE_LABEL };
  for (const [key, label] of Object.entries(BROWSER_RELATIONS)) status[key] = "已" + label;
  status.unconfirmed = "最近操作未确认";
  status.rolled_back = "最近操作已回退";
  const actions = { "": "全部历史动作" };
  for (const [key, label] of Object.entries(BROWSER_REACTIONS)) actions[key] = "曾点击" + label;
  Object.assign(actions, BROWSER_PAGE_ACTIONS);
  const body = pane.error
    ? '<div class="empty" role="alert"><strong>内容记录暂时不可用</strong>请检查本机服务，或重新加载列表。</div>'
    : !data ? '<div class="empty" role="status">正在整理内容记录…</div>'
    : !data.items.length ? '<div class="empty"><strong>没有匹配的内容</strong>可清空筛选，或在原始记录中核对采集情况。</div>'
    : `<div class="list">${data.items.map(item => browserObjectRow(item, pane)).join("")}</div>${pane.pageError ? '<div role="alert">翻页失败，已保留当前页。请重试。</div>' : ""}${browserObjectPager(data)}`;
  return `<div class="conn-page">
    <div class="conn-head">
      <div class="conn-toolbar-left"><span class="mid-title">浏览器</span>${browserViewSwitch(true)}</div>
      <div class="conn-toolbar-right">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="browser-object-refresh">刷新</button>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-config">设置</button>
        ${_buildSyncButtonHtml(ch || {})}
      </div>
    </div>
    <div class="conn-scroll"><div class="conn-inner browser-objects">
      <form id="browserObjectFilters" role="search">
        <input id="browserObjectQuery" name="q" type="search" maxlength="120" placeholder="搜索标题、正文或作者" aria-label="搜索标题、正文或作者" value="${esc(filters.q || "")}">
        <input id="browserObjectDomain" name="domain" type="text" maxlength="253" placeholder="域名" aria-label="域名" value="${esc(filters.domain || "")}">
        ${options("days", "最近活动时间", {0:"全部时间", 1:"24 小时", 7:"近 7 天", 30:"近 30 天"})}
        ${options("sort", "排序", {recent:"最近活动", attention:"停留最长"})}
        <button type="submit" class="md-btn md-btn--filled md-btn--compact">查询</button>
        <div class="bo-secondary">
          <details ${secondary ? "open" : ""}>
            <summary>状态与动作${secondary ? " · 已选 " + secondary : ""}</summary>
            ${options("state", "最近观测状态", status)}
            ${options("action", "历史动作", actions)}
          </details>
          <button type="button" class="md-btn md-btn--text md-btn--compact" data-ch-action="browser-object-reset">清空筛选</button>
        </div>
      </form>
      ${data ? browserQualityNote(data.quality) : ""}
      ${body}
    </div></div>
  </div>`;
}

function renderBrowserWorkspace(ch) {
  if (STATE.showChatConfig) return _renderFullCanvasSettings(ch);
  if (STATE.browserObjects) return renderBrowserObjects(STATE.browserObjects, ch);
  const sameSource = STATE.rawStreamSource === "browser";
  const rawErr = sameSource ? STATE.rawStreamError : "";
  const data = sameSource && STATE.rawStreamData
    ? STATE.rawStreamData
    : { total: (ch.counts || {}).total || 0, shareable: (ch.counts || {}).shareable || 0, local_only: (ch.counts || {}).local_only || 0, by_kind: {}, by_sub: {}, stats: {}, items: [] };
  const chData = STATE.channels || {};
  const mv3Ok = Boolean(chData.browser_breakdown?.mv3_seen ?? chData.browser_breakdown?.mv3_connected);
  const byKind = data.by_kind || {};
  const bySub = data.by_sub || {};
  const topDomains = ((data.stats || {}).top_domains || []).slice(0, 6);
  const activeDomInTop = Boolean(STATE.rawStreamDomain && topDomains.some(d => d.domain === STATE.rawStreamDomain));
  const items = data.items || [];
  const grouped = _groupItemsByDay(items);
  const expMap = STATE.rawStreamExpandedIds || {};
  const selector = (id, label, current, choices) => `<select id="browserRaw${id}" aria-label="${label}">
    ${choices.map(([key, text]) => `<option value="${esc(key)}" ${key === current ? "selected" : ""}>${esc(text)}</option>`).join("")}
  </select>`;
  const choices = (all, counts, active, label) => {
    const options = [["all", all]];
    if (active && active !== "all" && !Object.hasOwn(counts, active)) options.push([active, label(active)]);
    for (const [key, count] of Object.entries(counts)) options.push([key, label(key) + " · " + fmtCompact(count)]);
    return options;
  };
  const kind = STATE.rawStreamKind || "all";
  const sub = STATE.rawStreamSub || "all";
  return `
    <div class="conn-page browser-raw">
      <div class="conn-head">
        <div class="conn-toolbar-left">
          <span class="mid-title">浏览器</span>
          ${browserViewSwitch(false)}
          <span class="chip ${mv3Ok ? "ok" : ""}">${mv3Ok ? "有扩展记录" : "未见扩展记录"}</span>
        </div>
        <div class="conn-toolbar-right">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-config">设置</button>
          ${_buildSyncButtonHtml(ch)}
        </div>
      </div>

      <div class="conn-scroll">
        <div class="conn-inner">
          <div class="browser-raw-filters" role="search">
            <input id="rawStreamSearchInput" data-source="browser" type="search" value="${esc(STATE.rawStreamQuery || "")}" aria-label="搜索网页标题、域名或关键词" placeholder="搜索标题、域名或关键词" />
            ${selector("Kind", "记录类型", kind, choices("全部类型 · " + fmtCompact(data.total || 0), byKind, kind, _rawKindLabel))}
            ${selector("Days", "时间范围", String(STATE.rawStreamDays || 0), [["1","24 小时"],["7","近 7 天"],["30","近 30 天"],["0","全部时间"]])}
            ${Object.keys(bySub).length > 1 || sub !== "all" ? selector("Sub", "浏览器", sub, choices("全部浏览器", bySub, sub, key => key)) : ""}
          </div>

          ${(topDomains.length > 0 || STATE.rawStreamDomain) ? `
            <div class="browser-filter-strip">
              ${topDomains.map(d => {
                const isDom = (STATE.rawStreamDomain || "") === d.domain;
                return `<button type="button" class="md-chip mono ${isDom ? "on" : ""}" data-action="filter-domain" data-domain="${esc(d.domain)}">${esc(d.domain)} · ${fmtCompact(d.count)}${isDom ? " ✕" : ""}</button>`;
              }).join("")}
              ${STATE.rawStreamDomain && !activeDomInTop ? `<button type="button" class="md-chip on" data-action="filter-domain" data-domain="${esc(STATE.rawStreamDomain)}">域名：${esc(STATE.rawStreamDomain)} ✕</button>` : ""}
            </div>
          ` : ""}

          <details class="browser-raw-guide">
            <summary>访问与停留时间说明</summary>
            前台计时排除失焦、隐藏和检测到的空闲时间。多条内容可同时可见，可见不代表已读。历史库时长单独统计，补抓内容可能已变更。互动结果以页面显示为准，书签变化来自文件对比。
          </details>
          <div class="list browser-stream" style="margin-bottom:0;">
            ${STATE.rawStreamLoading && !items.length
              ? `<div class="empty">加载浏览器记录中…</div>`
              : (grouped.length
                  ? grouped.map(g => `
                      <div class="feed-day-hdr">
                        <span>${esc(g.label)}</span>
                        <span class="mono">${g.items.length} 条</span>
                      </div>
                      ${g.items.map(it => {
                        const dom = it.domain || (() => { try { return it.url ? new URL(it.url).hostname : ""; } catch (_) { return ""; } })();
                        const hasRichBody = Boolean(it.body_text && it.body_text !== it.title && it.body_text !== it.url && it.kind !== "page_activity");
                        const isExp = Boolean(expMap[it.id]);
                        return `
                          <div class="feed-row ${STATE.rawJumpFocusEventId === it.id ? "is-jump-focus" : ""}" data-event-id="${esc(it.id)}">
                            <span class="feed-time">${esc(fmtClockOnly(it.t_start))}</span>
                            <span class="feed-monogram ${it.kind === "bookmark" ? "amber" : (it.kind === "search_query" ? "accent" : "")}">${esc(_monogram(dom || it.title, "W"))}</span>
                            <div class="feed-main">
                              <div class="feed-title">
                                ${safeExternalUrl(it.url)
                                  ? `<a href="${esc(safeExternalUrl(it.url))}" target="_blank" rel="noopener noreferrer" title="${esc(it.url)}">${esc(it.title)}</a>`
                                  : `<span class="feed-title-txt">${esc(it.title)}</span>`}
                                <span class="chip" style="height:18px;font-size:10px;padding:0 6px;">${esc(_rawKindLabel(it.kind))}</span>
                              </div>
                              <div class="feed-sub">
                                ${dom ? `<span class="mono feed-sub-clip" title="${esc(dom)}">${esc(dom)}</span>` : ""}
                                ${it.browser ? `<span style="flex:none;">· ${esc(it.browser)}</span>` : ""}

                                ${it.project ? `<span style="color:var(--accent);flex:none;">· ${esc(it.project)}</span>` : ""}
                              </div>
                              ${browserSourceLink(it)}
                              ${browserEvidenceDetails(it.browser_evidence, it.local_visit, it.bookmark_folder)}
                            </div>
                            <div class="feed-acts">
                              ${_renderDerivedMemoryBadge(it, { compact: true })}
                              ${hasRichBody ? `<button type="button" class="md-btn ${isExp ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-ch-action="toggle-raw-expanded" data-event-id="${esc(it.id)}">${isExp ? "收起正文" : "阅读正文"}</button>` : ""}
                              ${it.url ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" title="复制链接" data-action="copy-url" data-url="${esc(it.url)}">复制</button>` : ""}
                              ${_restrictedRecordTag(it) || `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="promote-raw" data-event-id="${esc(it.id)}" data-source="browser">存为记忆</button>`}
                              <button type="button" class="md-btn md-btn--danger md-btn--compact" title="删除记录" data-ch-action="delete-raw" data-event-id="${esc(it.id)}" data-source="browser">删除</button>
                            </div>
                          </div>
                          ${isExp ? `<div class="feed-expand">
                            ${it.body_truncated && (STATE.rawFullTextCache || {})[it.id] === undefined ? `<div style="margin-bottom:8px;display:flex;align-items:center;justify-content:space-between;gap:8px;"><span style="font-size:11.5px;color:var(--muted);">当前展示前段预览（全文共 ${fmtNum(it.body_char_len || 0)} 字）</span><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="load-full-text" data-event-id="${esc(it.id)}">${(STATE.rawFullTextLoading || {})[it.id] ? "加载中…" : "加载完整原文"}</button></div>` : ""}
                            <div class="md-prose">${renderSafeMarkdown((STATE.rawFullTextCache || {})[it.id] !== undefined ? (STATE.rawFullTextCache || {})[it.id] : it.body_text)}</div>
                          </div>` : ""}`;
                      }).join("")}`).join("")
                  : (rawErr
                      ? _renderRawStreamErrorHtml("browser", rawErr)
                      : `<div class="empty"><strong>暂无匹配浏览器记录</strong>点击右上角「同步」拉取本地浏览历史与书签，或清空筛选条件。<div style="margin-top:10px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-raw-filters" data-source="browser">清空筛选条件</button></div></div>`))}
          </div>
        </div>
      </div>
    </div>
  `;
}

const _AI_TOOL_LINE_RE = /^\[(tool_call|tool_use|tool_result|function_call|function_response|thought|thinking)(?::\s*([^\]]+)|\s+\(([^)]+)\))?\](?:$|\s+(.*))$/i;

function _parseAiTurnSegments(rawText) {
  const lines = String(rawText || "").split("\n");
  const segs = [];
  let proseBuf = [];
  let toolBuf = [];
  let activeTool = null;
  let sawBlankSinceTool = false;
  let inFence = null;

  const flushProse = () => {
    const joined = proseBuf.join("\n").trim();
    if (joined) segs.push({ type: "prose", text: joined });
    proseBuf = [];
  };
  const flushTools = () => {
    if (activeTool) {
      toolBuf.push(activeTool);
      activeTool = null;
    }
    if (toolBuf.length) {
      segs.push({ type: "tools", items: toolBuf });
      toolBuf = [];
    }
  };

  for (const line of lines) {
    const trimmed = line.trim();
    const continuingToolResult = Boolean(activeTool && !sawBlankSinceTool && activeTool.isResult && trimmed && !trimmed.match(_AI_TOOL_LINE_RE));
    const fenceMatch = continuingToolResult ? null : trimmed.match(/^(`{3,}|~{3,})(.*)$/);
    if (fenceMatch) {
      const fChar = fenceMatch[1][0];
      const fLen = fenceMatch[1].length;
      const fRest = (fenceMatch[2] || "").trim();
      if (!inFence) {
        if (!(fChar === "`" && fRest.includes("`"))) {
          flushTools();
          sawBlankSinceTool = false;
          inFence = { char: fChar, len: fLen };
          proseBuf.push(line);
          continue;
        }
      } else if (fChar === inFence.char && fLen >= inFence.len && !fRest) {
        inFence = null;
        proseBuf.push(line);
        continue;
      }
    }
    if (inFence) {
      proseBuf.push(line);
      continue;
    }
    if (!trimmed) {
      if (activeTool) {
        toolBuf.push(activeTool);
        activeTool = null;
        sawBlankSinceTool = true;
      } else if (proseBuf.length) {
        proseBuf.push("");
      }
      continue;
    }
    const m = trimmed.match(_AI_TOOL_LINE_RE);
    if (m) {
      flushProse();
      if (activeTool) toolBuf.push(activeTool);
      const kind = (m[1] || "tool").toLowerCase();
      const rawName = (m[2] || "").replace(/\s*\([^)]*\)\s*$/, "").trim();
      activeTool = {
        kind,
        isResult: kind === "tool_result" || kind === "function_response",
        name: rawName,
        lines: [trimmed],
      };
      sawBlankSinceTool = false;
      continue;
    }
    if (activeTool && !sawBlankSinceTool && (activeTool.isResult || /^\s+/.test(line) || /^[\{\}\[\]"]/.test(trimmed))) {
      activeTool.lines.push(line);
      continue;
    }
    flushTools();
    sawBlankSinceTool = false;
    proseBuf.push(line);
  }
  flushTools();
  flushProse();
  return segs;
}

function _formatAiToolSummary(items) {
  const list = items || [];
  const names = [];
  const seen = new Set();
  for (const it of list) {
    const n = String(it && it.name || "").trim();
    if (n && !seen.has(n)) {
      seen.add(n);
      names.push(n);
    }
  }
  const stepText = `${fmtNum(list.length)} 步`;
  if (!names.length) return `工具调用过程 · ${stepText}`;
  const preview = names.length <= 3 ? names.join(", ") : `${names.slice(0, 2).join(", ")} 等 ${names.length} 个工具`;
  return `工具调用 · ${stepText}（${preview}）`;
}

function _renderAiTurnBodyHtml(fullBody, opts) {
  const segs = _parseAiTurnSegments(fullBody);
  const openAttr = opts && opts.openTools ? " open" : "";
  if (!segs.length) return `<div class="md-prose">${renderSafeMarkdown(fullBody)}</div>`;
  return segs.map(seg => {
    if (seg.type === "tools") {
      return `
        <details class="ch-tool-fold"${openAttr}>
          <summary class="ch-tool-fold-sum">
            <span class="ch-tool-fold-chev" aria-hidden="true">▸</span>
            <span class="ch-tool-fold-lbl">${esc(_formatAiToolSummary(seg.items))}</span>
          </summary>
          <div class="ch-tool-fold-body">
            ${seg.items.map(it => `<pre class="ch-tool-item">${esc(it.lines.join("\n"))}</pre>`).join("")}
          </div>
        </details>`;
    }
    return `<div class="md-prose">${renderSafeMarkdown(seg.text)}</div>`;
  }).join("");
}

function _groupVoiceSpansIntoParagraphs(spans) {
  const out = [];
  let cur = null;
  const isCjkChar = (ch) => /[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch || "");
  const safeSec = (v, fallback) => {
    const n = Number(v);
    return Number.isFinite(n) && n >= 0 ? n : fallback;
  };
  for (const sp of (spans || [])) {
    const txt = String((sp && sp.text) || "").replace(/\s+/g, " ").trim();
    if (!txt) continue;
    const prevEnd = cur ? cur.end : 0;
    const start = safeSec(sp.start ?? sp.start_s, prevEnd);
    const end = Math.max(start, safeSec(sp.end ?? sp.end_s, start));
    const speaker = sp.speaker_slot !== undefined && sp.speaker_slot !== null ? String(sp.speaker_slot) : "";
    if (!cur) {
      cur = { start, end, text: txt, count: 1, speaker };
      continue;
    }
    const gap = start - cur.end;
    const speakerChanged = Boolean(speaker && cur.speaker && speaker !== cur.speaker);
    const endedSentence = /[。！？.!?…]$/.test(cur.text);
    const shouldSplit = (
      speakerChanged
      || gap >= 4.0
      || (cur.text.length >= 140 && endedSentence)
      || cur.text.length >= 260
      || cur.count >= 6
    );
    if (shouldSplit) {
      out.push(cur);
      cur = { start, end, text: txt, count: 1, speaker };
    } else {
      const lastCh = cur.text.slice(-1);
      const firstCh = txt.slice(0, 1);
      const joiner = (isCjkChar(lastCh) || isCjkChar(firstCh)) ? "" : " ";
      cur.text = cur.text + joiner + txt;
      cur.end = Math.max(cur.end, end);
      cur.count += 1;
      if (!cur.speaker && speaker) cur.speaker = speaker;
    }
  }
  if (cur) out.push(cur);
  return out;
}

function _aiCoverageReport(data) {
  if (!data) return "";
  const ratio = (matched, total, empty = "无可比 ID") => total
    ? matched + " / " + total + "（" + Math.floor(matched * 1000 / total) / 10 + "%）"
    : empty;
  const line = (unit, row) => `<p><b>${unit}匹配　${esc(ratio(row.matched, row.reference))}</b><br>
    文件中未匹配 ${esc(String(row.export_only))} · 仅网页 ${esc(String(row.web_only))}</p>`;
  const summary = ({sessions, messages: m}) => {
    const details = [
      "未匹配消息中，已有本地归档但无同 ID 网页证据 " + m.stored_archive_only + " 条",
      "可比 ID 中，网页缺可靠时间 " + m.web_undated + " 条（含冲突 " + m.time_conflict + " 条），文件缺时间 " + m.export_undated + " 条",
      "匹配消息中，网页缺可靠时间 " + m.matched_undated + " 条",
      "无可比 ID 的消息，网页 " + m.web_without_id + " 条，文件 " + m.export_without_id + " 条",
      "排除其他分支 " + m.alternate + " 条及已删除或过期 " + m.withdrawn + " 条",
      "文件中分支不明 " + m.unknown_branch + " 条，网页 ID 有歧义 " + m.ambiguous_web_id + " 条",
      "网页同一位置出现多条消息，无法核实顺序 " + m.order_conflict + " 条",
    ];
    const checks = [["角色", "role"], ["正文", "body"], ["时间", "time"], ["顺序", "order"]];
    return `${line("会话", sessions)}${line("消息", m)}
      <p><b>逐条核实　${esc(ratio(m.verified, m.visible_reference, "无可核对消息"))}</b></p>
      <ul>${checks.map(([name,key]) => {
        const checked = m[key + "_checked"], mismatch = m[key + "_mismatch"];
        return "<li>" + esc(name + "可核对 " + checked + " 条，不符 " + mismatch + " 条，未核验 " + (m.visible_reference - checked) + " 条") + "</li>";
      }).join("")}</ul>
      <details><summary>查看缺口与排除项</summary><ul>${details.map(s => "<li>" + esc(s) + "</li>").join("")}</ul></details>`;
  };
  const warnings = Object.entries(data.warnings || {}).map(([k, n]) => (_aiWarnings[k] || k) + " " + n);
  if (data.manual_file) {
    const m = data.manual_file;
    return `<div id="aiCoverage" role="status" class="md-surface-card" style="padding:16px">
      <strong>${esc(data.providers.map(_providerDisplayName).join("、"))} · 手动保存的对话</strong>
      <p>预计新增 ${fmtNum(m.new)} 条 · 本机已有 ${fmtNum(m.existing)} 条</p>
      <p>已撤回跳过 ${fmtNum(m.deleted_skipped)} 条 · 正文或角色冲突 ${fmtNum(m.conflicts)} 条</p>
      <p>只比对这一页与本机的记录。导入会保留已有内容，不会恢复已撤回的消息。</p>
      <p>文件只含保存时已加载的文字，无法证明账号历史完整。缺少发送时间时，会注明保存时间。</p>
    </div>`;
  }
  const sites = Object.entries(data.by_provider || {});
  const scope = data.reference_type === "archive" && data.archive_scope;
  const inventory = scope ? `<p>已识别原始记录 ${esc(String(scope.records))} 条，其中空记录 ${esc(String(scope.empty_records))} 条，共 ${esc(String(scope.nodes))} 个原始节点。节点可能重复、隐藏或包含多条消息。</p>
    <p>去重后有正文 ${esc(String(scope.body_turns))} 条，仅附件 ${esc(String(scope.attachment_only))} 条，正文无法确认 ${esc(String(scope.ambiguous_body))} 条。后两类只参与核对，不导入正文。</p>` : "";
  return `<div id="aiCoverage" role="status" class="md-surface-card" style="padding:16px">
    <strong>${esc(data.providers.map(_providerDisplayName).join("、"))} · ${data.reference_type === "archive" ? "导出文件" : "独立清单"}核对</strong>
    ${inventory}
    ${summary(data)}
    ${sites.length > 1 ? sites.map(([site, report]) => `<details><summary>${esc(_providerDisplayName(site))}</summary>${summary(report)}</details>`).join("") : ""}
    ${warnings.length ? `<p>文件解析提示 · ${esc(warnings.join(" · "))}</p>` : ""}
    <p>匹配率按文件中的可比原生 ID 计算。消息还需会话和角色相同。逐条核实也计入缺少 ID 或正文待确认的消息。只有当前分支、ID、角色、脱敏后正文、原始时间（相差不超过 1 秒）和可见位置都能核对且一致，才算核实。</p>
    <p>缺少独立网页证据的字段保留为未核验。结果只反映所选文件的范围，不能证明完整账号历史、附件或脱敏前的内容。</p>
  </div>`;
}

function _aiWebPanel() {
  const id = STATE.aiApprovedId || "";
  const busy = STATE.aiSourceBusy ? "disabled" : "";
  return `
    <div class="detail-head ch-dhead">
      <div class="ch-dhead-l">
        <div class="ch-dhead-title"><span class="ch-dhead-title-txt">历史导入</span><span class="chip amber">本机解析</span></div>
        <div class="ch-dhead-sub">文件在本机解析。可先核对，再决定是否导入。</div>
      </div>
      <button class="ch-ghost-btn" data-ch-action="ai-sources">返回会话</button>
    </div>
    <div class="detail-scroll">
      <div class="ch-import">
        <section class="md-surface-card ch-import-form">
          <strong>浏览器扩展配对</strong>
          <p class="ch-import-hint">粘贴浏览器扩展设置中的 32 位 ID（仅小写字母 a–p），授权其写入本机 AI 对话。该授权不包含读取权限或 Vault 凭证。</p>
          <label for="aiExtensionId" class="ch-import-hint">扩展 ID · ${id ? "已允许写入" : "尚未连接"}</label>
          <input type="text" id="aiExtensionId" class="mono" style="display:block;width:100%;padding:8px 10px;box-sizing:border-box;background:var(--md-sys-color-surface-container);color:inherit;border:1px solid var(--md-sys-color-outline-variant);border-radius:8px" value="${esc(id)}" maxlength="32" spellcheck="false" autocomplete="off" placeholder="粘贴扩展设置中显示的 32 位 ID" ${busy}>
          <div class="ch-import-actions">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="ai-approve" ${busy}>${id ? "更新授权" : "允许此扩展写入"}</button>
            ${id ? `<button type="button" class="ch-ghost-btn" data-ch-action="ai-revoke" ${busy}>撤销授权</button>` : ""}
          </div>
          <p class="ch-import-hint">请在扩展中选择要采集的站点，确认接收地址与当前工作台一致，再打开一条新对话复查。撤销后立即停止接收扩展写入。</p>
        </section>
        <section class="md-surface-card ch-import-form">
          <strong>选择一个对话文件</strong>
          <p class="ch-import-hint">支持官方导出的 JSON 或 ZIP，以及手动保存的对话 JSON。最大 128 MiB。</p>
          <div class="ch-import-file">
            <label class="md-btn md-btn--tonal md-btn--compact">
              选择文件
              <input type="file" id="aiArchiveFile" accept=".zip,.json" aria-label="选择历史对话文件" aria-describedby="aiArchiveName" ${busy}>
            </label>
            <span id="aiArchiveName" dir="auto">尚未选择文件</span>
          </div>
          <div class="ch-import-actions">
            <button class="md-btn md-btn--tonal md-btn--compact" data-ch-action="ai-compare" ${busy}>只核对文件</button>
            <button class="md-btn md-btn--filled md-btn--compact" data-ch-action="ai-import" ${STATE.aiCoverage?.reference_type === "ai-chat-reference-v1" ? "disabled" : busy}>导入到本机</button>
          </div>
          <p class="ch-import-hint">核对不会写入记录。导入时会跳过已有的相同消息。</p>
        </section>
        ${_aiCoverageReport(STATE.aiCoverage)}
        <div role="status" id="aiSourceNotice">${esc(STATE.aiSourceNotice || "")}</div>
        <div class="ch-import-help">
          <details>
            <summary>可以用哪些文件核对？</summary>
            <p>支持 ChatGPT、Claude、DeepSeek 和 Gemini Takeout 的官方导出文件。部分文件只有提问。核对网页覆盖率时，请选择同一账号、工作区和时间范围，否则其他会话也可能算入「仅网页」。</p>
            <p>手动保存版扩展的 JSON 只含当时已加载的文字，不含附件。核对时只和本机已有消息比对。请妥善保管明文文件。</p>
          </details>
          <details>
            <summary>没有官方导出文件时，如何用独立清单核对？</summary>
            <p>将其他来源的当前分支记录整理成以下 JSON 文件。请勿使用本机采集结果作为参考。清单只用于核对。</p>
            <pre style="white-space:pre-wrap;overflow-wrap:anywhere">{"schema":"ai-chat-reference-v1","sessions":[{"provider":"chatgpt","session_id":"sample","messages":[{"id":"sample-1","role":"user","text":"示例","at":1700000000000,"index":0}]}]}</pre>
            <p>站点可填 chatgpt、claude-web、deepseek-web、gemini-web、doubao、kimi、qwen、yuanbao。每个会话填写一次。只核对会话时，messages 填 []。</p>
            <p>每条消息必填角色 user 或 assistant。原生消息 ID、正文、原始发送时间（毫秒）和从 0 开始的可见位置缺失时省略，缺失字段不会计为已核实。</p>
          </details>
        </div>
      </div>
    </div>`;
}

function _aiArchiveLabel(input) {
  const label = document.getElementById("aiArchiveName");
  if (label) label.textContent = input.files?.[0]?.name || "尚未选择文件";
}

function _scrollAiImportIntoView() {
  if (typeof window === "undefined" || !(window.innerWidth > 0 && window.innerWidth <= 760)) return;
  const extInput = document.getElementById("aiExtensionId");
  const target = extInput?.closest(".detail-col, .ch-detail")
    || extInput?.closest(".ch-import-form")
    || document.querySelector(".detail-col, .ch-detail, .ch-import");
  if (target && typeof target.scrollIntoView === "function") {
    target.scrollIntoView({ behavior: "smooth", block: "start", inline: "nearest" });
  }
}

// Navigation can only open the owner panel. The ID comes from the owner's input,
// never from a URL parameter. Updating the permission still requires a click.
function openAiPairingPanel() {
  if (STATE.aiShowSources) {
    _scrollAiImportIntoView();
    return;
  }
  _aiSourceAction("ai-sources");
}

async function _aiSourceAction(action) {
  const root = "/api/channels/ai_chat/";
  const openingSources = action === "ai-sources" && !STATE.aiShowSources;
  if (action === "ai-sources") {
    STATE.aiShowSources = !STATE.aiShowSources;
    STATE.showChatConfig = false;
    if (!STATE.aiShowSources || STATE.aiSourceBusy) {
      renderChannels();
      if (openingSources) _scrollAiImportIntoView();
      return;
    }
  }
  if (STATE.aiSourceBusy) return;
  const compare = action === "ai-compare";
  const upload = action === "ai-import" || compare;
  const extAction = action === "ai-approve" || action === "ai-revoke";
  if (!upload && !extAction && action !== "ai-sources") return;
  const input = upload ? document.getElementById("aiArchiveFile") : null;
  let opts;
  if (upload) {
    const file = input?.files?.[0];
    if (!file || !file.size || file.size > 128 * 1024 * 1024) { showToast("请选择不超过 128 MiB 的 JSON 或 ZIP 文件"); return; }
    opts = {method: "POST", headers: {"Content-Type": "application/octet-stream"}, body: file};
  } else if (extAction) {
    const id = action === "ai-revoke" ? "" : (document.getElementById("aiExtensionId")?.value || "").trim();
    if (action !== "ai-revoke" && !/^[a-p]{32}$/.test(id)) {
      if (typeof showToast === "function") showToast("请核对扩展设置中的 32 位 ID");
      STATE.aiSourceNotice = "扩展 ID 须为 32 位小写字母（a–p）。";
      renderChannels();
      return;
    }
    opts = {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({extension_id: id})};
  }
  STATE.aiSourceBusy = true;
  if (upload) STATE.aiCoverage = null;
  STATE.aiSourceNotice = upload
    ? "正在本机解析并核对历史消息…"
    : extAction
      ? (action === "ai-revoke" ? "正在撤销扩展授权…" : "正在保存扩展授权…")
      : "";
  renderChannels();
  if (openingSources) _scrollAiImportIntoView();
  try {
    const endpoint = compare ? "archive/coverage" : upload ? "archive" : "extension";
    const reqOpts = upload ? { ...(opts || {}), maxRetries: 0 } : opts;
    const data = await _chFetchJson(root + endpoint, reqOpts);
    if (compare) {
      if (!Array.isArray(data.providers) || !data.messages || !data.sessions) throw new Error();
      STATE.aiCoverage = data;
      STATE.aiSourceNotice = data.reference_type === "archive"
        ? "已完成只读核对。需要补入记录时，请另点「导入到本机」。"
        : "已完成只读核对。独立清单不会写入本机对话库。";
    } else if (upload) {
      const warnings = Object.entries(data.warnings || {}).map(([key,n]) => (_aiWarnings[key] || key) + " " + n);
      STATE.aiSourceNotice = [
        (data.providers || []).map(_providerDisplayName).join("、") + " · " + data.sessions + " 个会话",
        "新增 " + (data.created || 0), "更新 " + (data.updated || 0), "已存在 " + (data.existing || 0),
        "已删除跳过 " + (data.deleted_skipped || 0), "冲突 " + (data.conflicts || 0), ...warnings
      ].join(" · ");
      await loadAIChatSessions().catch(() => { STATE.aiSourceNotice += " · 请刷新会话列表"; });
    } else {
      STATE.aiApprovedId = typeof data.extension_id === "string" ? data.extension_id : "";
      if (extAction) {
        STATE.aiSourceNotice = STATE.aiApprovedId
          ? "扩展授权已保存，仅允许写入本机 AI 对话。"
          : "已撤销扩展写入权限。";
      }
    }
  } catch (err) {
    if (err && typeof err.status === "number" && err.status > 0) {
      if (compare) {
        STATE.aiSourceNotice = err.status === 422
          ? "无法核对，请检查文件格式、重复项和大小。"
          : "核对失败，未导入任何记录。请检查本机服务后重试。";
      } else if (upload) {
        STATE.aiSourceNotice = ({
          403: "当前设置不允许导入。请检查来源域名和本机访问权限。",
          423: "采集已暂停，恢复后可重新选择文件导入。",
          422: "没有找到可导入的对话。请检查官方导出文件或手动保存的 JSON。独立清单仅供核对。",
        })[err.status] || "导入未完成。可用同一文件重试，已保存的消息会去重。";
      } else {
        STATE.aiSourceNotice = err.status === 400
          ? "扩展 ID 无效，请核对 32 位小写字母（a–p）。"
          : "无法确认扩展授权，请检查本机服务后重试。";
      }
    } else {
      STATE.aiSourceNotice = "本机服务无响应，请检查连接后重试。";
    }
  } finally {
    STATE.aiSourceBusy = false;
    renderChannels();
    // A comparison does not import. Keep the owner's exact selection for
    // an explicit follow-up without ever persisting a File in global state.
    if (compare && input) {
      document.getElementById("aiArchiveFile")?.replaceWith(input);
      _aiArchiveLabel(input);
    }
  }
}

const _aiWarnings = {
  visible_page_only: "仅含已加载文字的会话", observed_only: "仅有保存时间", truncated_turn: "正文已截断",
  attachments_omitted: "未导入附件", missing_timestamp: "缺少发送时间", unrecognized_record: "未识别记录",
  duplicate_message: "文件内重复", missing_thread_id: "缺少会话 ID", missing_activity_reply: "仅含提问",
  missing_active_branch: "未提供当前分支", missing_session_id: "缺少会话 ID", missing_message_id: "缺少消息 ID",
  missing_parent: "缺少上文", parent_cycle: "分支引用异常", redacted_turn: "隐私过滤",
  invalid_node: "异常消息", unsupported_role: "不支持的角色", unsupported_content: "不支持的内容",
  empty_or_filtered: "空白或已过滤", unsupported_fragment: "不支持的内容片段", unrecognized_activity: "未识别的活动",
};

function _aiTime(t, status, manual = false) {
  if (status === "conflict") return "原始时间冲突";
  if (!t || status === "missing") return "时间未知";
  const prefix = status === "observed_only" ? (manual ? "保存于 " : "首次看到 ") : status === "activity" ? "活动记录 " : "";
  return prefix + fmtTimeShort(t);
}

function _aiEvidence(t) {
  if (!t.capture_method) return "";
  const flags = [t.manual_snapshot ? "手动保存" : t.capture_method === "archive" ? "导出文件" : t.capture_method === "local_store" ? "本机记录" : t.history ? "网页历史同步" : "网页可见内容"];
  if (t.timestamp_status === "recorded") {
    if (t.timestamp_source === "web_dom") flags.push("网页标注时间");
    if (t.timestamp_source === "web_rendered") flags.push("消息创建时间");
  }
  if (t.branch_status === "alternate") flags.push("其他分支");
  if (t.truncated) flags.push("正文已截断");
  const saved = t.preview_positions?.length || 0;
  if (saved) flags.push("本机图片预览 " + saved + " 张");
  if (t.attachment_count > saved) flags.push("附件未保存 " + (t.attachment_count - saved) + " 项");
  if (t.prompt_missing) flags.push("未找到对应提问");
  else if (!t.manual_snapshot && t.incomplete && !t.truncated && !t.attachment_count) flags.push("有缺口");
  return '<div style="font-size:11px;color:var(--muted);margin-bottom:6px">' + flags.join(" · ") + '</div>';
}

function _aiPager(kind, offset, size, total) {
  if (total <= size) return "";
  const link = (value, text, disabled) => `<button class="ch-ghost-btn" data-ch-action="${kind}" data-offset="${value}" ${disabled ? "disabled" : ""}>${text}</button>`;
  return `<div style="display:flex;align-items:center;justify-content:center;gap:8px;padding:10px">
    ${link(Math.max(0,offset-size), "上一页", !offset)}
    <span class="mono">${offset+1}–${Math.min(total,offset+size)} / ${total}</span>
    ${link(offset+size, "下一页", offset+size >= total)}</div>`;
}


function _aiLoadRetry(action, offset, label) {
  return `<div class="empty" role="alert"><strong>${label}加载失败</strong>
    <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="${action}" data-offset="${Number(offset)}">重试</button></div>`;
}

function renderAIChatWorkspace(ch) {
  // A previous page may belong to different filters. Keep the cache, hide stale results.
  const sData = (!STATE.aiListError && STATE.aiSessionsData) || { total_sessions: 0, total_turns: (ch.counts || {}).total || 0, by_provider: {}, sessions: [] };
  const sessions = sData.sessions || [];
  const byProv = sData.by_provider || {};
  const provEntries = Object.entries(byProv);
  const cur = sessions.find(s => s.session_id === STATE.aiSelectedSessionId) || sessions[0] || null;
  const turns = cur && cur.session_id === STATE.aiSelectedSessionId ? (STATE.aiSessionTurns || []) : [];

  let rightHtml = "";
  if (STATE.aiShowSources) {
    rightHtml = _aiWebPanel();
  } else if (STATE.showChatConfig) {
    rightHtml = renderFirstPartySettingsDrawer(ch);
  } else if (STATE.aiListError) {
    rightHtml = "";
  } else if (STATE.aiTurnError) {
    rightHtml = _aiLoadRetry("ai-turn-page", STATE.aiTurnError.offset, "对话");
  } else if (cur) {
    const fullCache = STATE.rawFullTextCache || {};
    const fullLoading = STATE.rawFullTextLoading || {};
    const cleanTitle = _cleanDisplayTitle(cur.title);

    const renderSingleTurnArticle = (t, idx, opts) => {
      const isUser = t.role === "user";
      const fullBody = fullCache[t.id] !== undefined ? fullCache[t.id] : (t.body_text || "");
      const needsFull = Boolean(t.body_truncated && fullCache[t.id] === undefined);
      const isJumpFocus = Boolean(STATE.aiJumpFocusEventId && t.id === STATE.aiJumpFocusEventId);
      const hasLoadedFull = fullCache[t.id] !== undefined;
      const bodyHtml = opts && opts.rawTool
        ? `<div class="md-prose">${renderSafeMarkdown(fullBody)}</div>`
        : _renderAiTurnBodyHtml(fullBody, { openTools: isJumpFocus || hasLoadedFull });
      return `
        <article class="ai-turn ch-hover-row ${isUser ? "user" : "assistant"} ${isJumpFocus ? "is-jump-focus" : ""}" data-turn-id="${esc(t.id)}">
          <div class="ai-turn-head">
            <span class="ai-turn-who">
              <span>${esc(_aiTurnSpeaker(t, cur.provider))}</span>
              <span class="mono" style="font-weight:400;color:var(--muted);">#${Number(t.turn_index ?? idx) + 1}</span>
              <span class="mono" style="font-weight:400;color:var(--muted);">${esc(_aiTime(t.t_start, t.timestamp_status, t.manual_snapshot))}</span>
              ${_restrictedRecordTag(t)}
              ${_renderDerivedMemoryBadge(t, { compact: true })}
            </span>
            <div class="ch-turn-r">
              ${needsFull ? `<button type="button" class="ch-ghost-btn" data-action="load-full-text" data-event-id="${esc(t.id)}">${fullLoading[t.id] ? "加载中…" : `完整原文 (${fmtCompact(t.body_char_len || 0)} 字)`}</button>` : ""}
              <span class="ch-hover-acts">
                ${t.privacy_tier === "local_only" ? "" : `<button type="button" class="ch-ghost-btn is-primary" data-ch-action="promote-ai-turn" data-turn-id="${esc(t.id)}">存为记忆</button>`}
                <button type="button" class="ch-ghost-btn" data-action="copy-ai-turn" data-turn-id="${esc(t.id)}">复制</button>
              </span>
            </div>
          </div>
          ${_aiEvidence(t)}
          ${bodyHtml}
          ${(t.preview_positions || []).filter(i => Number.isInteger(i) && i >= 1 && i <= 6).map(i =>
            `<figure style="margin:8px 0"><img loading="lazy" referrerpolicy="no-referrer" style="max-width:100%;max-height:440px" src="/api/channels/ai_chat/preview/${encodeURIComponent(t.id)}/${i}" alt="图片 ${i} 预览不可用"><figcaption>图片 ${i} · 本机预览</figcaption></figure>`
          ).join("")}
        </article>`;
    };

    const threadBlocks = [];
    let pendingToolTurns = [];
    const flushToolTurnGroup = () => {
      if (!pendingToolTurns.length) return;
      const allToolItems = [];
      pendingToolTurns.forEach(({ segs }) => {
        segs.forEach(s => {
          if (s.type === "tools") allToolItems.push(...s.items);
        });
      });
      const sumLbl = _formatAiToolSummary(allToolItems.length ? allToolItems : pendingToolTurns.map(() => ({ name: "" })));
      threadBlocks.push(`
        <details class="ch-tool-fold ch-tool-fold--turns">
          <summary class="ch-tool-fold-sum">
            <span class="ch-tool-fold-chev" aria-hidden="true">▸</span>
            <span class="ch-tool-fold-lbl">${esc(sumLbl)}</span>
            <span class="ch-tool-fold-cnt mono">${pendingToolTurns.length} 条工具记录</span>
          </summary>
          <div class="ch-tool-fold-turns">
            ${pendingToolTurns.map(({ turn, idx }) => renderSingleTurnArticle(turn, idx, { rawTool: true })).join("")}
          </div>
        </details>`);
      pendingToolTurns = [];
    };

    turns.forEach((t, idx) => {
      const fullBody = fullCache[t.id] !== undefined ? fullCache[t.id] : (t.body_text || "");
      const needsFull = Boolean(t.body_truncated && fullCache[t.id] === undefined);
      const isJumpFocus = Boolean(STATE.aiJumpFocusEventId && t.id === STATE.aiJumpFocusEventId);
      const hasDerived = Number(t.derived_count || 0) > 0;
      const hasLoadedFull = fullCache[t.id] !== undefined;
      const segs = _parseAiTurnSegments(fullBody);
      const isToolOnlyTurn = segs.length > 0 && segs.every(s => s.type === "tools") && !isJumpFocus && !hasDerived && !needsFull && !hasLoadedFull;
      if (isToolOnlyTurn) {
        pendingToolTurns.push({ turn: t, idx, segs });
      } else {
        flushToolTurnGroup();
        threadBlocks.push(renderSingleTurnArticle(t, idx));
      }
    });
    flushToolTurnGroup();

    rightHtml = `
      <div class="detail-head ch-dhead">
        <div class="ch-dhead-l">
          <div class="ch-dhead-title">
            <span class="kind-pill violet">${esc(_providerDisplayName(cur.provider || "AI"))}</span>
            <span class="ch-dhead-title-txt" title="${esc(cleanTitle)}">${esc(cleanTitle)}</span>
            ${cur.project ? `<span class="chip accent">${esc(cur.project)}</span>` : ""}
          </div>
          <div class="ch-dhead-sub">
            <span>共 ${fmtNum(cur.turn_count)} 条消息（${fmtNum(cur.user_turns)} 次${cur.provider === "antigravity-cli" ? "输入" : "提问"}）</span>
            <span>·</span>
            <span>${esc(_aiTime(cur.last_t_start, cur.last_time_status, cur.last_manual_snapshot))}</span>
          </div>
        </div>
        <div class="ch-dhead-r">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="open-ai-knowledge" data-session-id="${esc(cur.session_id)}">知识图卡</button>
          <div class="pop-wrap">
            <button type="button" class="ch-icon-btn ${STATE.showAiDetailMore ? "is-active" : ""}" data-ch-action="toggle-ai-detail-more" aria-haspopup="menu" aria-expanded="${STATE.showAiDetailMore ? "true" : "false"}" aria-label="会话更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
            <div class="pop-menu ${STATE.showAiDetailMore ? "" : "hidden"}" role="menu" style="right:0;min-width:168px;">
              <button type="button" role="menuitem" class="pop-item" ${STATE.aiSessionLoading ? "disabled" : ""} data-action="copy-ai-thread" data-title="${esc(cleanTitle)}"><span>${STATE.aiSessionLoading ? "加载中…" : "复制对话给 Agent"}</span></button>
              <button type="button" role="menuitem" class="pop-item md-btn--danger" data-ch-action="withdraw-ai-session" data-session-id="${esc(cur.session_id)}" data-turn-count="${Number(cur.turn_count || 0)}">撤回整段对话</button>
            </div>
          </div>
        </div>
      </div>
      <div class="detail-scroll">
        ${cur.provider === "antigravity-cli" ? `<p class="ch-cli-attribution">命令行输入可能来自脚本。存为记忆或分享前，请先核对原文。</p>` : ""}
        ${turns.some(t => t.manual_snapshot) ? `<p class="ch-cli-attribution">手动保存的网页对话可能不完整。输入来源未经确认，请先核对原文。</p>` : ""}
        ${STATE.aiSessionLoading && !turns.length
          ? _rmSkeletonDetailHtml("正在加载对话上下文…")
          : (turns.length
              ? `<div class="ai-thread">${_aiPager("ai-turn-page", STATE.aiTurnOffset || 0, 160, STATE.aiSessionTotalTurns || 0)}${threadBlocks.join("")}${_aiPager("ai-turn-page", STATE.aiTurnOffset || 0, 160, STATE.aiSessionTotalTurns || 0)}</div>`
              : `<div class="empty">该会话暂无可展示的对话消息</div>`)}
      </div>
    `;
  } else if (STATE.aiSessionLoading && !sessions.length) {
    rightHtml = `<div class="detail-scroll">${_rmSkeletonDetailHtml("正在整理 AI 对话会话… 首次按会话分组完成后即可秒级浏览")}</div>`;
  } else {
    const hasAiFilters = Boolean((STATE.aiQuery || "").trim() || (STATE.aiProviderFilter && STATE.aiProviderFilter !== "all"));
    rightHtml = hasAiFilters
      ? `<div class="detail-scroll"><div class="empty md-surface-card" style="max-width:520px;margin:36px auto;"><strong>当前筛选暂无匹配 AI 会话</strong>尝试更换关键词或工具。<div style="margin-top:14px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-ai-filters">清空筛选条件</button></div></div></div>`
      : `<div class="detail-scroll"><div class="empty md-surface-card" style="max-width:520px;margin:36px auto;"><strong>AI 对话历史已就绪</strong>点击「同步」自动扫描本机 AI 编码助手对话并按会话分组归档。<div style="margin-top:14px;">${_buildSyncButtonHtml(ch, "立即扫描对话", "tonal")}</div></div></div>`;
  }

  const activeProvLabel = STATE.aiProviderFilter && STATE.aiProviderFilter !== "all"
    ? _providerDisplayName(STATE.aiProviderFilter)
    : "全部工具";
  const aiProviderPopHtml = provEntries.length > 1 ? `
    <div class="pop-wrap">
      <button type="button" class="ch-filter-btn ${STATE.aiProviderFilter && STATE.aiProviderFilter !== "all" ? "is-filtered" : ""}" data-ch-action="toggle-ai-provider-menu" aria-haspopup="menu" aria-expanded="${STATE.showAiProviderMenu ? "true" : "false"}" aria-label="按 AI 工具筛选：${esc(activeProvLabel)}"><span>${esc(activeProvLabel)}</span>${_CH_SVG.chevDown}</button>
      ${STATE.showAiProviderMenu ? `
        <div class="pop-menu ch-filter-pop ch-filter-pop--left" role="menu">
          <button type="button" role="menuitemradio" aria-checked="${STATE.aiProviderFilter === "all" ? "true" : "false"}" class="pop-item ${STATE.aiProviderFilter === "all" ? "is-selected" : ""}" data-action="filter-ai-provider" data-provider="all"><span>全部工具</span><span class="pop-item-sub mono">${fmtCompact(sData.total_sessions || sessions.length)}</span></button>
          ${provEntries.map(([p, cnt]) => `<button type="button" role="menuitemradio" aria-checked="${STATE.aiProviderFilter === p ? "true" : "false"}" class="pop-item ${STATE.aiProviderFilter === p ? "is-selected" : ""}" data-action="filter-ai-provider" data-provider="${esc(p)}"><span>${esc(_providerDisplayName(p))}</span><span class="pop-item-sub mono">${fmtCompact(cnt)}</span></button>`).join("")}
        </div>` : ""}
    </div>` : "";

  return `
    <div class="split-pane">
      <div class="mid-col">
        <div class="mid-head mid-head--compact ch-rail-head">
          <div class="ch-rail-top">
            <div class="ch-rail-title">
              <span class="mid-title">AI 对话</span>
              <span class="ch-rail-cnt mono">${STATE.aiSessionLoading && !sData.total_sessions && !sessions.length ? "…" : fmtCompact(sData.total_sessions || sessions.length)}</span>
            </div>
            <div class="ch-rail-acts">
              <button type="button" class="ch-ghost-btn is-primary" data-ch-action="ai-sources" aria-expanded="${!!STATE.aiShowSources}">历史导入</button>
              <button type="button" class="ch-icon-btn ${STATE.showChatConfig ? "is-active" : ""}" data-ch-action="toggle-config" aria-label="AI 对话设置" title="AI 对话设置">${_CH_SVG.gear}</button>
              ${_buildSyncButtonHtml(ch)}
            </div>
          </div>
          ${provEntries.length > 1
            ? `
              <div class="ch-search-row">
                <input id="aiChatSearchInput" type="text" value="${esc(STATE.aiQuery || "")}" placeholder="搜索会话标题、项目或内容…" />
              </div>
              <div class="ch-filter-row">
                ${aiProviderPopHtml}
              </div>`
            : `
              <div class="ch-search-row">
                <input id="aiChatSearchInput" type="text" value="${esc(STATE.aiQuery || "")}" placeholder="搜索会话标题、项目或内容…" />
              </div>`}
        </div>
        ${_aiPager("ai-list-page", sData.offset || 0, 80, sData.matched_sessions || 0)}
        <div class="mid-scroll">
          ${STATE.aiSessionLoading && !sessions.length
            ? _rmSkeletonListHtml(6)
            : STATE.aiListError ? _aiLoadRetry("ai-list-page", STATE.aiListError.offset, "会话列表")
            : (sessions.length
                ? sessions.map(s => {
                    const on = cur && cur.session_id === s.session_id && !STATE.showChatConfig && !STATE.aiShowSources;
                    const rowTitle = _cleanDisplayTitle(s.title);
                    const preview = _cleanInlineDisplayText(s.preview || "");
                    return `
                      <button type="button" class="mid-item ch-mid-row ${on ? "on" : ""}" data-action="open-ai-session" data-session-id="${esc(s.session_id)}">
                        <div class="ch-mid-row-top">
                          <span class="ch-mid-title" title="${esc(rowTitle)}">${esc(rowTitle)}</span>
                        </div>
                        ${preview && preview !== rowTitle ? `<div class="ch-mid-preview">${esc(preview)}</div>` : ""}
                        <div class="ch-mid-foot">
                          <span class="ch-mid-foot-l">${esc(_providerDisplayName(s.provider))}${s.project ? ` · ${esc(s.project)}` : ""} · ${fmtNum(s.turn_count)} 条</span>
                          <span class="mono" style="flex:none;">${esc(_aiTime(s.last_t_start, s.last_time_status, s.last_manual_snapshot))}</span>
                        </div>
                      </button>`;
                  }).join("")
                : `<div class="empty" style="padding:36px 16px;"><strong>暂无匹配 AI 会话</strong>试试清空关键词或点击右上角「同步」。<div style="margin-top:8px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-ai-filters">清空筛选</button></div></div>`)}
        </div>
      </div>
      <div class="detail-col">${rightHtml}</div>
    </div>
  `;
}

function renderCalendarWorkspace(ch) {
  if (STATE.showChatConfig) return _renderFullCanvasSettings(ch);
  const sameSource = STATE.rawStreamSource === "calendar.local";
  const rawErr = sameSource ? STATE.rawStreamError : "";
  const data = sameSource && STATE.rawStreamData
    ? STATE.rawStreamData
    : { total: (ch.counts || {}).total || 0, shareable: (ch.counts || {}).shareable || 0, local_only: (ch.counts || {}).local_only || 0, by_kind: {}, by_sub: {}, items: [] };
  const items = data.items || [];
  const byKind = data.by_kind || {};
  const bySub = data.by_sub || {};
  const grouped = _groupItemsByDay(items);
  const expMap = STATE.rawStreamExpandedIds || {};
  const isNative = typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
  const perms = (STATE.nativeStatus && STATE.nativeStatus.permissions) || {};
  const calOk = Boolean(perms.calendar);
  const remOk = Boolean(perms.reminders);
  const calState = String(perms.calendarState || "not_determined");
  const lastCalSync = STATE.lastCalendarSyncResult || null;
  const nativeBadgeHtml = isNative
    ? (calOk
        ? `<span class="chip ok">${remOk ? "✓ 日历与提醒已授权" : "✓ 系统日历已授权"}</span>`
        : `<span class="chip amber">${calState === "write_only" ? "需改为完全访问" : "日历权限待开启"}</span>`)
    : "";

  return `
    <div class="conn-page">
      <div class="conn-head">
        <div style="display:flex;align-items:center;gap:8px;min-width:0;flex-wrap:wrap;">
          <span class="mid-title" title="${esc(channelDisplayName(ch))}">${esc(channelSidebarName(ch))}</span>
          <span class="origin-badge ${ch.is_plugin && !ch.builtin_official ? "community" : "first-party"}">${ch.is_plugin && !ch.builtin_official ? "社区" : "官方"}</span>
          ${nativeBadgeHtml}
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <div class="md-seg" role="tablist" aria-label="记录类型">
            <button type="button" class="md-seg-btn ${STATE.rawStreamKind === "all" ? "on" : ""}" data-ch-action="set-raw-kind" data-source="calendar.local" data-kind="all">全部 ${fmtCompact(data.total || 0)}</button>
            <button type="button" class="md-seg-btn ${STATE.rawStreamKind === "calendar_event" ? "on" : ""}" data-ch-action="set-raw-kind" data-source="calendar.local" data-kind="calendar_event">日程 ${fmtCompact(byKind.calendar_event || 0)}</button>
            <button type="button" class="md-seg-btn ${STATE.rawStreamKind === "reminder" ? "on" : ""}" data-ch-action="set-raw-kind" data-source="calendar.local" data-kind="reminder">提醒 ${fmtCompact(byKind.reminder || 0)}</button>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-config">设置</button>
          ${_buildSyncButtonHtml(ch)}
        </div>
      </div>

      <div class="conn-scroll">
        <div class="conn-inner">
          ${(() => {
            const hasCalFilters = Boolean(
              (STATE.rawStreamQuery || "").trim()
              || (STATE.rawStreamKind && STATE.rawStreamKind !== "all")
              || (STATE.rawStreamSub && STATE.rawStreamSub !== "all")
            );
            const calSyncReceiptHtml = isNative && lastCalSync && lastCalSync.ok ? `
              <div class="cal-sync-receipt">
                <span>最近同步${lastCalSync.syncedAtMs ? `（${esc(fmtTimeShort(lastCalSync.syncedAtMs))}）` : ""}：${esc(lastCalSync.note || "")}</span>
              </div>` : "";
            const showOnboarding = !rawErr && (data.total || 0) === 0 && !items.length && !hasCalFilters;
            if (showOnboarding) {
              return `
                <div class="list" style="max-width:640px;width:100%;margin:28px auto 0;">
                  <div class="list-pad" style="padding:26px 26px;display:flex;flex-direction:column;gap:14px;">
                    <div style="display:flex;align-items:center;gap:10px;">
                      <span class="row-ic accent" style="width:32px;height:32px;border-radius:9px;">${channelIconSvg("calendar.local")}</span>
                      <div>
                        <div style="font-size:15.5px;font-weight:660;">连接 Apple 日历与提醒事项（只读本地同步）</div>
                        <div style="font-size:11.5px;color:var(--muted);margin-top:1px;">只读同步日程与待办，不会修改原日程。手动连接的本机 Agent 可使用新记录。</div>
                      </div>
                    </div>
                    <div style="font-size:12.5px;color:var(--fg-2);line-height:1.65;">
                      ${isNative
                        ? "日历与提醒事项分别授权。默认读取过去 30 天到未来 14 天的日程，以及未完成的提醒。"
                        : "将标准 .ics 日历文件放入收件箱目录，或在 Raw Memory macOS 桌面应用内一键开启系统日历直接同步。"}
                    </div>
                    ${isNative ? `
                      <div style="display:flex;gap:8px;flex-wrap:wrap;">
                        <span class="chip ${calOk ? "ok" : "amber"}">日历权限：${calOk ? "已授权" : (calState === "write_only" ? "需完全访问" : "待开启")}</span>
                        <span class="chip ${remOk ? "ok" : ""}">提醒事项：${remOk ? "已授权" : "可选"}</span>
                      </div>
                      ${calSyncReceiptHtml}
                      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;">
                        <button type="button" class="md-btn md-btn--tonal" data-ch-action="sync-cal-native" data-plugin-id="${esc(ch.plugin_id || "")}">立即授权并同步</button>
                        <button type="button" class="md-btn md-btn--outlined" data-ch-action="open-native-settings" data-pane="calendars">系统日历权限</button>
                        <button type="button" class="md-btn md-btn--outlined" data-ch-action="open-native-settings" data-pane="reminders">系统提醒权限</button>
                        <button type="button" class="md-btn md-btn--outlined" data-ch-action="open-config">配置 .ics 目录</button>
                      </div>
                    ` : `
                      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;">
                        ${_buildSyncButtonHtml(ch, "立即同步", "tonal")}
                        <button type="button" class="md-btn md-btn--outlined" data-ch-action="open-config">打开设置</button>
                      </div>
                    `}
                  </div>
                </div>`;
            }
            const calPermBannerHtml = isNative && (!calOk || !remOk) ? `
              <div class="cal-perm-banner" role="status">
                <div class="cal-perm-banner__copy">
                  <strong>${!calOk
                    ? (calState === "write_only" ? "日历权限仅为「仅添加日程」，无法读取个人日程" : "尚未授予系统日历权限")
                    : "提醒事项权限尚未开启"}</strong>
                  <span>${!calOk
                    ? "当前列表仅展示历史或文件导入记录，授权后即可只读同步你的个人 Apple 日历与提醒事项。"
                    : "系统日历已正常授权；开启提醒事项权限后，待办提醒也会一并同步。"}</span>
                </div>
                <div class="cal-perm-banner__acts">
                  ${!calOk ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="open-native-settings" data-pane="calendars">开启日历权限</button>` : ""}
                  ${!remOk ? `<button type="button" class="md-btn ${calOk ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-ch-action="open-native-settings" data-pane="reminders">开启提醒权限</button>` : ""}
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="sync-cal-native" data-plugin-id="${esc(ch.plugin_id || "")}">重新同步</button>
                </div>
              </div>` : "";
            return `
              ${calPermBannerHtml}
              ${calSyncReceiptHtml}
              <div class="conn-toolbar">
                <div class="conn-toolbar-left">
                  <input id="rawStreamSearchInput" data-source="calendar.local" type="text" style="width:240px;height:30px;font-size:12px;" value="${esc(STATE.rawStreamQuery || "")}" placeholder="搜索日程标题、地点或备注…" />
                  ${Object.keys(bySub).length > 1 ? `
                    <button type="button" class="md-chip ${STATE.rawStreamSub === "all" ? "on" : ""}" data-action="filter-sub" data-source="calendar.local" data-sub="all">全部日历</button>
                    ${Object.entries(bySub).slice(0, 6).map(([c, cnt]) => `<button type="button" class="md-chip ${STATE.rawStreamSub === c ? "on" : ""}" data-action="filter-sub" data-source="calendar.local" data-sub="${esc(c)}">${esc(c)} ${cnt}</button>`).join("")}
                  ` : ""}
                </div>
              </div>

              <div class="list ch-cal-list" style="margin-bottom:0;">
                ${items.length ? grouped.map(g => `
                  <div class="feed-day-hdr">
                    <span>${esc(g.label)}</span>
                    <span class="mono">${g.items.length} 项</span>
                  </div>
                  ${g.items.map(it => {
                    const ctx = it.context || {};
                    const isRem = it.kind === "reminder";
                    const hasDueDate = ctx.has_due_date !== undefined ? Boolean(ctx.has_due_date) : Boolean(it.t_start);
                    const tRange = _isAllDayCalendarEvent(it)
                      ? "全天"
                      : (isRem
                          ? (hasDueDate && it.t_start ? fmtClockOnly(it.t_start) : "无截止日")
                          : (it.t_end && it.t_end > it.t_start ? `${fmtClockOnly(it.t_start)}–${fmtClockOnly(it.t_end)}` : fmtClockOnly(it.t_start)));
                    const calName = ctx.calendar || ctx.list || (isRem ? "提醒事项" : "日历");
                    const loc = (ctx.location || "").trim();
                    const hasNotes = Boolean(it.body_text && it.body_text.trim() !== it.title.trim());
                    const isExp = Boolean(expMap[it.id]);
                    const isRowMenuOpen = STATE.openCalRowMenuId === it.id;
                    return `
                      <div class="feed-row ch-hover-row ch-cal-row ${isExp || isRowMenuOpen ? "is-actions-pinned" : ""} ${STATE.rawJumpFocusEventId === it.id ? "is-jump-focus" : ""}" data-event-id="${esc(it.id)}">
                        <span class="feed-time">${esc(tRange)}</span>
                        <span class="feed-monogram ${isRem ? "amber" : "accent"}">${isRem ? _CH_SVG.calCheck : _CH_SVG.calEvent}</span>
                        <div class="feed-main">
                          <div class="feed-title">
                            <span class="feed-title-txt">${esc(it.title)}</span>
                            <span class="ch-cal-tag">${esc(calName)}</span>
                          </div>
                          ${loc ? `<div class="feed-sub"><span class="feed-sub-clip" style="display:inline-flex;align-items:center;">${_CH_SVG.mapPin}<span>${esc(loc)}</span></span></div>` : ""}
                        </div>
                        <div class="feed-acts ch-cal-acts">
                          ${_renderDerivedMemoryBadge(it, { compact: true })}
                          <div class="ch-cal-act-slot">
                            ${_restrictedRecordTag(it)}
                            <div class="ch-hover-acts">
                              ${hasNotes ? `<button type="button" class="ch-ghost-btn ${isExp ? "is-active" : ""}" data-ch-action="toggle-raw-expanded" data-event-id="${esc(it.id)}">${isExp ? "收起备注" : "备注"}</button>` : ""}
                              ${it.privacy_tier === "local_only" ? "" : `<button type="button" class="ch-ghost-btn is-primary" data-ch-action="promote-raw" data-event-id="${esc(it.id)}" data-source="calendar.local">存为记忆</button>`}
                              <div class="pop-wrap">
                                <button type="button" class="ch-icon-btn ch-icon-btn--sm ${isRowMenuOpen ? "is-active" : ""}" data-ch-action="toggle-cal-row-more" data-event-id="${esc(it.id)}" aria-haspopup="menu" aria-expanded="${isRowMenuOpen ? "true" : "false"}" aria-label="日程更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
                                ${isRowMenuOpen ? `
                                  <div class="pop-menu" role="menu" style="right:0;min-width:136px;">
                                    <button type="button" role="menuitem" class="pop-item md-btn--danger" data-ch-action="delete-raw" data-event-id="${esc(it.id)}" data-source="calendar.local"><span>删除记录</span></button>
                                  </div>` : ""}
                              </div>
                            </div>
                          </div>
                        </div>
                      </div>
                      ${isExp ? `<div class="feed-expand"><div class="md-prose">${renderSafeMarkdown(it.body_text)}</div></div>` : ""}`;
                  }).join("")}`).join("")
                : (rawErr
                    ? _renderRawStreamErrorHtml("calendar.local", rawErr)
                    : `<div class="empty"><strong>暂无匹配的日程或提醒</strong>可以尝试清空筛选条件或重新同步。<div style="margin-top:10px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-raw-filters" data-source="calendar.local">清空筛选条件</button></div></div>`)}
              </div>`;
          })()}
        </div>
      </div>
    </div>
  `;
}

function _buildStructuredContextCards(cur) {
  const ctx = cur.context || {};
  const pairs = [];
  if (cur.source === "notes.obsidian") {
    if (ctx.vault) pairs.push(["笔记库", ctx.vault]);
    if (ctx.folder) pairs.push(["目录", ctx.folder]);
    if (ctx.path) pairs.push(["文件路径", ctx.path]);
    const fileChars = Number(ctx.char_len || 0);
    const indexedChars = Number(cur.body_char_len || 0);
    const hasDistinctCounts = fileChars > 0 && indexedChars > 0 && Math.abs(fileChars - indexedChars) > 100;
    if (hasDistinctCounts) {
      pairs.push(["原文字数", `全文约 ${fmtNum(fileChars)} 字`, `原文件约 ${fmtNum(fileChars)} 字，已索引正文 ${fmtNum(indexedChars)} 字`]);
    } else if (fileChars || indexedChars) {
      pairs.push(["字数", `${fmtNum(fileChars || indexedChars)} 字`]);
    }
  } else if (cur.source === "dev.github") {
    if (ctx.repo) pairs.push(["仓库", ctx.repo]);
    if (ctx.language) pairs.push(["语言", ctx.language]);
    if (cur.kind) pairs.push(["事件类型", _rawKindLabel(cur.kind)]);
    if (cur.project) pairs.push(["项目", cur.project]);
  } else if (cur.source === "voice") {
    const _asrLabel = (raw) => {
      const mapped = _subFacetLabel(raw);
      if (mapped && mapped !== raw) return mapped;
      const s = String(raw || "").trim();
      const low = s.toLowerCase();
      if (low.includes("apple-speech")) return "Apple 语音";
      if (low.includes("sensevoice")) return "离线语音模型";
      if (low.includes("whisper")) return "Whisper";
      if (low === "manual_import") return "手动导入";
      return s;
    };
    if (cur.duration_seconds) pairs.push(["时长", _fmtDurationSec(cur.duration_seconds)]);
    const localeLbl = ctx.locale ? _formatLocaleLabel(ctx.locale) : "";
    if (cur.asr_engine) {
      const engLbl = _asrLabel(cur.asr_engine);
      const val = localeLbl ? `${engLbl} · ${localeLbl}` : engLbl;
      const tip = localeLbl ? `${cur.asr_engine} · ${localeLbl}` : String(cur.asr_engine);
      pairs.push(["转写引擎", val, tip]);
    } else if (localeLbl) {
      pairs.push(["语言", localeLbl, String(ctx.locale)]);
    }
    if (cur.verified_at_ms) pairs.push(["校对时间", fmtTimeShort(cur.verified_at_ms)]);
    const fileParts = [];
    if (ctx.audio_format) fileParts.push(String(ctx.audio_format).toUpperCase());
    if (ctx.audio_bytes) fileParts.push(`${(Number(ctx.audio_bytes) / 1024 / 1024).toFixed(2)} MB`);
    if (fileParts.length) pairs.push(["音频文件", fileParts.join(" · ")]);
  } else if (cur.source === "clipboard") {
    pairs.push(["类型", _subFacetLabel(cur.clip_type) || "文本"]);
    if (cur.app_bundle) pairs.push(["来源应用", _shortBundle(cur.app_bundle)]);
    if (ctx.number_of_copies && Number(ctx.number_of_copies) > 1) pairs.push(["复制次数", `${ctx.number_of_copies} 次`]);
    if (cur.body_text) pairs.push(["长度", `${fmtNum(cur.body_text.length)} 字符 · ${cur.body_text.split("\n").length} 行`]);
  } else {
    if (ctx.list) pairs.push(["清单", ctx.list]);
    if (ctx.folder) pairs.push(["文件夹", ctx.folder]);
    if (ctx.repo) pairs.push(["仓库", ctx.repo]);
    if (ctx.from) pairs.push(["发件人", ctx.from]);
    if (ctx.due) pairs.push(["截止时间", ctx.due]);
  }
  if (!pairs.length) return "";
  if (cur.source === "voice" || cur.source === "clipboard") {
    return _renderChannelMetaStrip(pairs);
  }
  return `<div class="ctx-kv-grid">${pairs.map(([k, v, tip]) => `<div class="ctx-kv"><div class="ctx-kv-k">${esc(k)}</div><div class="ctx-kv-v" title="${esc(String(tip || v))}">${esc(String(v))}</div></div>`).join("")}</div>`;
}

function renderClipboardWorkspace(ch) {
  const sameSource = STATE.rawStreamSource === "clipboard";
  const rawErr = sameSource ? STATE.rawStreamError : "";
  const data = sameSource && STATE.rawStreamData
    ? STATE.rawStreamData
    : {
        total: (ch.counts || {}).total || 0,
        shareable: (ch.counts || {}).shareable || 0,
        local_only: (ch.counts || {}).local_only || 0,
        by_sub: {},
        stats: {},
        items: [],
      };
  const items = data.items || [];
  const stats = data.stats || {};
  const bySub = data.by_sub || {};
  const subEntries = Object.entries(bySub);
  const boardsMap = (stats.boards && typeof stats.boards === "object") ? stats.boards : {};
  const boardEntries = Object.entries(boardsMap);
  const savedCount = Number(stats.saved_count || 0);
  const historyCount = stats.history_count !== undefined
    ? Number(stats.history_count || 0)
    : Math.max(0, Number(data.total || 0) - savedCount);
  const activeTab = STATE.clipboardTab === "saved" || STATE.clipboardTab === "history"
    ? STATE.clipboardTab
    : (stats.resolved_tab === "saved" || stats.resolved_tab === "history"
        ? stats.resolved_tab
        : (savedCount > 0 ? "saved" : "history"));
  const cur = items.find(x => x.id === STATE.rawStreamSelectedId) || items[0] || null;
  const syncBtnHtml = _buildSyncButtonHtml(ch);

  let rightHtml = "";
  if (STATE.showChatConfig) {
    rightHtml = renderFirstPartySettingsDrawer(ch);
  } else if (cur) {
    const isSaved = Boolean(cur.is_saved);
    const curBoards = Array.isArray(cur.shelf_boards) ? cur.shelf_boards : [];
    const fullCache = STATE.rawFullTextCache || {};
    const fullLoading = STATE.rawFullTextLoading || {};
    const displayBody = fullCache[cur.id] !== undefined ? fullCache[cur.id] : (cur.body_text || "");
    const needsFullBody = Boolean(cur.body_truncated && fullCache[cur.id] === undefined);
    const isCodeClip = cur.clip_type === "code";
    const isImageClip = cur.clip_type === "image_meta" || cur.has_image;
    const useMarkdown = Boolean(displayBody && /(^|\n)(#{1,3}\s|```|\s*[-*]\s)/m.test(displayBody));
    const safeUrl = safeExternalUrl(cur.url);
    const curTitle = _cleanInlineDisplayText(cur.title);
    const metaStripHtml = _buildStructuredContextCards(cur);
    const detailDerivedHtml = _renderDerivedMemoryBadge(cur, { compact: true });
    const bodyChars = Number(cur.body_char_len || displayBody.length || 0);
    const footParts = [
      "剪贴板",
      cur.app_bundle ? _shortBundle(cur.app_bundle) : "",
      bodyChars ? `${fmtNum(bodyChars)} 字符` : "",
      cur.t_start ? `复制于 ${fmtTimeShort(cur.t_start)}` : "",
    ].filter(Boolean);

    let bodySurfaceHtml = "";
    if (isCodeClip) {
      bodySurfaceHtml = `<pre class="code-pre" style="max-height:560px;font-size:12px;">${esc(displayBody || "（空代码片段）")}</pre>`;
    } else if (isImageClip && (!displayBody || displayBody.length < 180)) {
      bodySurfaceHtml = `<section class="ch-reading-card"><div style="font-size:12px;font-weight:600;color:var(--muted);margin-bottom:6px;">剪贴板图片记录（本地无损归档元信息）</div><div>${esc(displayBody || curTitle)}</div></section>`;
    } else if (useMarkdown) {
      bodySurfaceHtml = `<div class="md-prose carded">${renderSafeMarkdown(displayBody)}</div>`;
    } else {
      bodySurfaceHtml = `<section class="ch-reading-card">${esc(displayBody || "（暂无正文内容）")}</section>`;
    }

    rightHtml = `
      <div class="detail-head ch-dhead">
        <div class="ch-dhead-l">
          <div class="ch-dhead-title">
            <span class="raw-detail-title ch-dhead-title-txt" title="${esc(curTitle)}">${esc(curTitle)}</span>
            <span class="chip ch-chip-muted">${esc(_subFacetLabel(cur.clip_type) || "文本")}</span>
            ${curBoards.map(b => `<span class="ch-clip-board-chip">${esc(b)}</span>`).join("")}
          </div>
          <div class="ch-dhead-sub">
            ${cur.app_bundle ? `<span>${esc(_shortBundle(cur.app_bundle))}</span><span>·</span>` : ""}
            ${cur.t_start ? `<span class="mono">${esc(fmtTimeShort(cur.t_start))}</span>` : ""}
            ${_restrictedRecordTag(cur)}
            ${detailDerivedHtml}
          </div>
        </div>
        <div class="ch-dhead-r">
          <button type="button" class="md-btn ${isSaved ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-ch-action="toggle-clip-star" data-event-id="${esc(cur.id)}" data-saved="${isSaved ? "0" : "1"}" aria-pressed="${isSaved ? "true" : "false"}">${isSaved ? "★ 已收藏" : "☆ 收藏"}</button>
          ${cur.privacy_tier === "local_only" ? "" : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="promote-raw" data-event-id="${esc(cur.id)}" data-source="clipboard">存为记忆</button>`}
          <div class="pop-wrap">
            <button type="button" class="ch-icon-btn ${STATE.showClipDetailMore ? "is-active" : ""}" data-ch-action="toggle-clip-detail-more" aria-haspopup="menu" aria-expanded="${STATE.showClipDetailMore ? "true" : "false"}" aria-label="剪贴板条目更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
            <div class="pop-menu ${STATE.showClipDetailMore ? "" : "hidden"}" role="menu" style="right:0;min-width:156px;">
              <button type="button" role="menuitem" class="pop-item" data-action="copy-raw-body" data-event-id="${esc(cur.id)}"><span>复制原文</span></button>
              ${safeUrl ? `<a role="menuitem" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="pop-item" data-ch-action="close-clip-detail-more" style="text-decoration:none;"><span>打开链接 ↗</span></a>` : ""}
              <div class="pop-sep"></div>
              <button type="button" role="menuitem" class="pop-item md-btn--danger" data-ch-action="delete-raw" data-event-id="${esc(cur.id)}" data-source="clipboard"><span>删除</span></button>
            </div>
          </div>
        </div>
      </div>
      <div class="detail-scroll">
        <div style="max-width:820px;width:100%;margin:0 auto;display:flex;flex-direction:column;gap:12px;">
          ${metaStripHtml}
          ${cur.url ? `
            <div class="url-strip">
              <span class="mono" style="font-size:11.5px;color:var(--fg-2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(cur.url)}</span>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" style="flex:none;" data-action="copy-url" data-url="${esc(cur.url)}">复制链接</button>
            </div>
          ` : ""}
          ${needsFullBody ? `
            <div class="hint-banner">
              <span>当前显示前段预览（原文共 ${fmtNum(bodyChars)} 字符，已归档于本地全文库）。</span>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="load-full-text" data-event-id="${esc(cur.id)}">${fullLoading[cur.id] ? "加载中…" : "加载完整原文"}</button>
            </div>
          ` : ""}
          ${bodySurfaceHtml}
        </div>
      </div>
      <div class="detail-foot">
        <span class="ch-foot-meta" title="记录编号：${esc(cur.id)}">${esc(footParts.join(" · "))}</span>
        ${cur.privacy_tier === "local_only" ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="copy-raw-agent" data-event-id="${esc(cur.id)}">复制给 Agent</button>`}
      </div>
    `;
  } else {
    const hasFilters = Boolean(
      (STATE.rawStreamQuery || "").trim()
      || (STATE.rawStreamSub && STATE.rawStreamSub !== "all")
      || (STATE.clipboardBoard && STATE.clipboardBoard !== "all")
    );
    const readiness = _channelReadinessInfo(ch);
    rightHtml = rawErr
      ? `<div class="detail-scroll">${_renderRawStreamErrorHtml("clipboard", rawErr, { card: true })}</div>`
      : (hasFilters
          ? `<div class="detail-scroll"><div class="empty md-surface-card" style="max-width:520px;margin:36px auto;"><strong>当前筛选暂无匹配记录</strong>尝试清空搜索词或切换分类条件。<div style="margin-top:12px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-raw-filters" data-source="clipboard">清空筛选条件</button></div></div></div>`
          : (activeTab === "saved" && historyCount > 0
              ? `<div class="detail-scroll"><div class="empty md-surface-card" style="max-width:520px;margin:36px auto;"><strong>暂无收藏资料</strong>在 Clip for Agent 中置顶/收入看板，或在「剪贴历史」点击「☆ 收藏」即可沉淀为高价值资料。<div style="margin-top:12px;"><button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="set-clip-tab" data-tab="history">查看剪贴历史 (${fmtCompact(historyCount)})</button></div></div></div>`
              : `<div class="detail-scroll"><section class="md-surface-card ch-empty-card"><div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;"><strong style="font-size:15.5px;">剪贴板 ${esc(readiness.statusLabel)}</strong></div><div style="font-size:12.5px;color:var(--fg-2);line-height:1.65;">${esc(CHANNEL_DESCRIPTIONS_ZH.clipboard)}</div>${readiness.hint ? `<div style="font-size:12px;color:var(--muted);line-height:1.6;">${esc(readiness.hint)}</div>` : ""}<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;">${_buildSyncButtonHtml(ch, undefined, readiness.ready ? "tonal" : "outlined")}<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-config">打开设置与接入指南</button></div></section></div>`));
  }

  const showBoardDropdown = activeTab === "saved" &&
    (boardEntries.length > 0 || (STATE.clipboardBoard && STATE.clipboardBoard !== "all"));
  const showTypeDropdown = !showBoardDropdown &&
    (subEntries.length > 1 || (STATE.rawStreamSub && STATE.rawStreamSub !== "all"));
  const activeBoardLbl = STATE.clipboardBoard && STATE.clipboardBoard !== "all" ? STATE.clipboardBoard : "全部看板";
  const activeTypeLbl = STATE.rawStreamSub && STATE.rawStreamSub !== "all" ? _subFacetLabel(STATE.rawStreamSub) : "全部类型";
  const leftFacetPopHtml = showBoardDropdown
    ? `
      <div class="pop-wrap">
        <button type="button" class="ch-filter-btn ${STATE.clipboardBoard && STATE.clipboardBoard !== "all" ? "is-filtered" : ""}" data-ch-action="toggle-clip-board-menu" aria-haspopup="menu" aria-expanded="${STATE.showClipBoardMenu ? "true" : "false"}" aria-label="按收藏看板筛选：${esc(activeBoardLbl)}"><span>${esc(activeBoardLbl)}</span>${_CH_SVG.chevDown}</button>
        ${STATE.showClipBoardMenu ? `
          <div class="pop-menu ch-filter-pop ch-filter-pop--left" role="menu">
            <button type="button" role="menuitemradio" aria-checked="${STATE.clipboardBoard === "all" ? "true" : "false"}" class="pop-item ${STATE.clipboardBoard === "all" ? "is-selected" : ""}" data-ch-action="set-clip-board" data-board="all"><span>全部看板</span><span class="pop-item-sub mono">${fmtCompact(savedCount)}</span></button>
            ${boardEntries.map(([b, cnt]) => `<button type="button" role="menuitemradio" aria-checked="${STATE.clipboardBoard === b ? "true" : "false"}" class="pop-item ${STATE.clipboardBoard === b ? "is-selected" : ""}" data-ch-action="set-clip-board" data-board="${esc(b)}"><span>${esc(b)}</span><span class="pop-item-sub mono">${fmtCompact(cnt)}</span></button>`).join("")}
          </div>` : ""}
      </div>`
    : (showTypeDropdown
        ? `
          <div class="pop-wrap">
            <button type="button" class="ch-filter-btn ${STATE.rawStreamSub && STATE.rawStreamSub !== "all" ? "is-filtered" : ""}" data-ch-action="toggle-clip-type-menu" aria-haspopup="menu" aria-expanded="${STATE.showClipTypeMenu ? "true" : "false"}" aria-label="按剪贴类型筛选：${esc(activeTypeLbl)}"><span>${esc(activeTypeLbl)}</span>${_CH_SVG.chevDown}</button>
            ${STATE.showClipTypeMenu ? `
              <div class="pop-menu ch-filter-pop ch-filter-pop--left" role="menu">
                <button type="button" role="menuitemradio" aria-checked="${STATE.rawStreamSub === "all" ? "true" : "false"}" class="pop-item ${STATE.rawStreamSub === "all" ? "is-selected" : ""}" data-action="filter-sub" data-source="clipboard" data-sub="all"><span>全部类型</span><span class="pop-item-sub mono">${fmtCompact(data.total || 0)}</span></button>
                ${subEntries.map(([k, cnt]) => `<button type="button" role="menuitemradio" aria-checked="${STATE.rawStreamSub === k ? "true" : "false"}" class="pop-item ${STATE.rawStreamSub === k ? "is-selected" : ""}" data-action="filter-sub" data-source="clipboard" data-sub="${esc(k)}"><span>${esc(_subFacetLabel(k))}</span><span class="pop-item-sub mono">${fmtCompact(cnt)}</span></button>`).join("")}
              </div>` : ""}
          </div>`
        : "");

  const listHtml = STATE.rawStreamLoading && !items.length
    ? _rmSkeletonListHtml(6)
    : (items.length
        ? items.map(it => {
            const on = cur && cur.id === it.id && !STATE.showChatConfig;
            const ctx = it.context || {};
            const rowTitle = _cleanInlineDisplayText(it.title);
            const rowBoards = Array.isArray(it.shelf_boards) ? it.shelf_boards : [];
            const leftSubParts = [
              _subFacetLabel(it.clip_type) || "文本",
              it.app_bundle ? _shortBundle(it.app_bundle) : "",
              ctx.number_of_copies > 1 ? `×${ctx.number_of_copies}` : "",
              rowBoards.length ? rowBoards[0] : "",
            ].filter(Boolean);
            const rowDerivedHtml = _renderDerivedMemoryBadge(it, { compact: true });
            const isJumpFocus = Boolean(STATE.rawJumpFocusEventId && STATE.rawJumpFocusEventId === it.id);
            return `
              <div class="mid-item ch-mid-row ch-hover-row ${on ? "on" : ""} ${isJumpFocus ? "is-jump-focus" : ""}" role="button" tabindex="0" data-action="select-raw-item" data-event-id="${esc(it.id)}">
                <div class="ch-mid-row-top">
                  <span class="ch-mid-title" title="${esc(rowTitle)}">${it.is_saved ? `<span class="ch-clip-star" aria-hidden="true">★</span> ` : ""}${esc(rowTitle)}</span>
                  <div class="ch-clip-row-r">
                    <span class="ch-hover-acts">
                      <button type="button" class="ch-ghost-btn" data-action="copy-raw-body" data-event-id="${esc(it.id)}">复制</button>
                    </span>
                  </div>
                </div>
                <div class="ch-mid-preview">${esc(_cleanInlineDisplayText((it.body_text || it.url || "").slice(0, 120)))}</div>
                ${rowDerivedHtml ? `<div class="ch-mid-badges">${rowDerivedHtml}</div>` : ""}
                <div class="ch-mid-foot">
                  <span class="ch-mid-foot-l">${esc(leftSubParts.join(" · "))}</span>
                  <span class="mono" style="flex:none;">${esc(fmtTimeShort(it.t_start))}</span>
                </div>
              </div>`;
          }).join("")
        : (rawErr
            ? _renderRawStreamErrorHtml("clipboard", rawErr, { compact: true })
            : `<div class="empty" style="padding:36px 16px;"><strong>${activeTab === "saved" ? "暂无收藏资料" : "暂无匹配剪贴历史"}</strong>${activeTab === "saved" ? "可切换到「剪贴历史」收藏条目，或在 Clip for Agent 置顶/收入看板。" : "点击上方「同步」拉取或清空筛选条件。"}</div>`));

  return `
    <div class="split-pane">
      <div class="mid-col">
        <div class="mid-head mid-head--compact ch-rail-head">
          <div class="ch-rail-top">
            <div class="ch-rail-title">
              <span class="mid-title">剪贴板</span>
              <span class="ch-rail-cnt mono">${fmtCompact(data.total || 0)}</span>
            </div>
            <div class="ch-rail-acts">
              <button type="button" class="ch-icon-btn ${STATE.showChatConfig ? "is-active" : ""}" data-ch-action="toggle-config" aria-label="剪贴板设置" title="剪贴板设置">${_CH_SVG.gear}</button>
              ${syncBtnHtml}
            </div>
          </div>
          <div class="md-seg" role="tablist" aria-label="剪贴板分区" style="width:100%;display:grid;grid-template-columns:repeat(2,1fr);">
            <button type="button" role="tab" aria-selected="${activeTab === "saved" ? "true" : "false"}" class="md-seg-btn ${activeTab === "saved" ? "on" : ""}" data-ch-action="set-clip-tab" data-tab="saved">★ 收藏资料 ${fmtCompact(savedCount)}</button>
            <button type="button" role="tab" aria-selected="${activeTab === "history" ? "true" : "false"}" class="md-seg-btn ${activeTab === "history" ? "on" : ""}" data-ch-action="set-clip-tab" data-tab="history">剪贴历史 ${fmtCompact(historyCount)}</button>
          </div>
          ${leftFacetPopHtml
            ? `
              <div class="ch-search-row">
                <input id="rawStreamSearchInput" data-source="clipboard" type="text" value="${esc(STATE.rawStreamQuery || "")}" placeholder="搜索标题、正文、链接或应用…" />
              </div>
              <div class="ch-filter-row">
                ${leftFacetPopHtml}
              </div>`
            : `
              <div class="ch-search-row">
                <input id="rawStreamSearchInput" data-source="clipboard" type="text" value="${esc(STATE.rawStreamQuery || "")}" placeholder="搜索标题、正文、链接或应用…" />
              </div>`}
        </div>
        <div class="mid-scroll">${listHtml}</div>
      </div>
      <div class="detail-col">${rightHtml}</div>
    </div>
  `;
}

function renderToolConnectorStatusPage(ch) {
  const src = String(ch.source || "");
  const isEnabled = ch.enabled !== false;
  const isPlugin = Boolean(ch.is_plugin);
  const isOfficial = !isPlugin || Boolean(ch.builtin_official || ch.bundled);
  const sameSource = STATE.rawStreamSource === src;
  const data = sameSource && STATE.rawStreamData
    ? STATE.rawStreamData
    : {
        total: (ch.counts || {}).total || 0,
        shareable: (ch.counts || {}).shareable || 0,
        local_only: (ch.counts || {}).local_only || 0,
        items: [],
      };
  const recentItems = (data.items || []).slice(0, 5);
  const totalCount = Number(data.total || (ch.counts || {}).total || 0);
  const lastTs = (recentItems[0] && recentItems[0].t_start) || ((ch.counts || {}).last_t_start || 0);
  const schema = _channelSettingsSchema(ch);
  const syncBtnHtml = isEnabled ? _buildSyncButtonHtml(ch, "立即同步", "filled") : "";

  const statusMetaHtml = _renderChannelMetaStrip([
    [isPlugin ? "连接状态" : "模块状态", isEnabled ? (isPlugin ? "已启用" : "可用") : "已关闭"],
    ["已索引记录", `${fmtNum(totalCount)} 条`],
    lastTs ? ["最近活动", fmtTimeShort(lastTs)] : null,
  ]);

  const configSectionHtml = schema.length && ch.plugin_id
    ? `
      <section class="md-surface-card ch-tool-status-card">
        <div class="ch-tool-sec-head">
          <strong>同步配置</strong>
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="save-plugin-cfg" data-plugin-id="${esc(ch.plugin_id)}">保存配置</button>
        </div>
        <div id="pluginDynCfgForm" class="ch-tool-cfg-form">
          ${schema.map(f => {
            const cfg = ch.config || {};
            const fid = `plcfg_${safeDomId(f.key)}`;
            if (_pluginSettingIsSecret(f)) return _secretSettingField(f, fid);
            const curVal = cfg[f.key] !== undefined ? cfg[f.key] : f.default;
            const fLabel = _humanizePluginConfigText(f.label || f.key);
            const fDesc = f.description ? _humanizePluginConfigText(f.description) : "";
            if (f.type === "boolean") {
              const isOn = Boolean(curVal);
              return `<div class="cfg-row"><div><div style="font-size:13px;font-weight:560;">${esc(fLabel)}</div>${fDesc ? `<div style="font-size:11.5px;color:var(--muted);margin-top:2px;">${esc(fDesc)}</div>` : ""}</div><button type="button" id="${fid}" class="md-switch ${isOn ? "on" : ""}" role="switch" aria-checked="${isOn ? "true" : "false"}" aria-label="${esc(fLabel)}" data-ch-action="toggle-plugin-bool" data-plkey="${esc(f.key)}" data-pltype="boolean"></button></div>`;
            }
            if (f.type === "select") {
              const opts = Array.isArray(f.options) ? f.options : [];
              const curStr = String(curVal ?? "");
              const optsHtml = opts.map(opt => {
                const val = (opt && typeof opt === "object") ? String(opt.value ?? "") : String(opt ?? "");
                const lbl = _humanizePluginConfigText((opt && typeof opt === "object") ? String(opt.label ?? opt.value ?? "") : String(opt ?? ""));
                return `<option value="${esc(val)}"${val === curStr ? " selected" : ""}>${esc(lbl)}</option>`;
              }).join("");
              return `<div class="ch-tool-cfg-field"><label for="${fid}" style="font-size:12px;font-weight:580;">${esc(fLabel)}</label>${fDesc ? `<div style="font-size:11px;color:var(--muted);">${esc(fDesc)}</div>` : ""}<select id="${fid}" class="pl-cfg-select" data-plkey="${esc(f.key)}" data-pltype="select">${optsHtml}</select></div>`;
            }
            if (f.type === "text") {
              const isListDefault = Array.isArray(f.default);
              const txt = Array.isArray(curVal) ? curVal.join("\n") : String(curVal ?? "");
              return `<div class="ch-tool-cfg-field"><label for="${fid}" style="font-size:12px;font-weight:580;">${esc(fLabel)}</label>${fDesc ? `<div style="font-size:11px;color:var(--muted);">${esc(fDesc)}</div>` : ""}<textarea id="${fid}" data-plkey="${esc(f.key)}" data-pltype="text"${isListDefault ? ' data-pl-array="1"' : ""} rows="2" style="width:100%;">${esc(txt)}</textarea></div>`;
            }
            const txt = Array.isArray(curVal) ? curVal.join(", ") : String(curVal ?? "");
            return `<div class="ch-tool-cfg-field"><label for="${fid}" style="font-size:12px;font-weight:580;">${esc(fLabel)}</label>${fDesc ? `<div style="font-size:11px;color:var(--muted);">${esc(fDesc)}</div>` : ""}<input id="${fid}" data-plkey="${esc(f.key)}" data-pltype="${esc(f.type || "string")}" type="text" value="${esc(txt)}" /></div>`;
          }).join("")}
        </div>
      </section>`
    : `
      <section class="md-surface-card ch-tool-status-card">
        <div class="ch-tool-sec-head">
          <strong>同步方式与授权</strong>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-plugins-market">在连接器中管理开关</button>
        </div>
        <div class="ch-tool-cfg-copy">
          ${src === "dev.github"
            ? "通过开放标准 GitHub API 或本机 <code>gh</code> CLI 只读拉取你的 PR、Issue 与代码提交元数据，供 Agent 在跨项目记忆与代码上下文检索中引用；完整 Diff 与评论请直接跳往 GitHub 原页阅读。"
            : esc(ch.description || "该连接器为工具型数据源，只读同步元数据供 Agent 检索使用。")}
        </div>
        ${src === "dev.github" ? `
          <div class="url-strip">
            <span class="mono" style="font-size:11.5px;color:var(--fg-2);">gh auth status</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="copy-text" data-text="gh auth status" data-toast="已复制检测命令">复制检测命令</button>
          </div>` : ""}
      </section>`;

  const rawErr = sameSource ? STATE.rawStreamError : "";
  const recentSectionHtml = `
    <section class="md-surface-card ch-tool-status-card" data-tool-recent="1">
      <div class="ch-tool-sec-head">
        <strong>最近活动外链索引</strong>
        <span class="mono" style="font-size:11px;color:var(--muted);">${recentItems.length ? `最新 ${recentItems.length} / 共 ${fmtNum(totalCount)} 条` : (STATE.rawStreamLoading && sameSource ? "加载中…" : "暂无同步记录")}</span>
      </div>
      ${rawErr
        ? _renderRawStreamErrorHtml(src, rawErr, { compact: true })
        : (STATE.rawStreamLoading && sameSource && !recentItems.length
            ? _rmSkeletonListHtml(4)
            : (recentItems.length
                ? `<div class="ch-tool-recent-list">
                    ${recentItems.map(it => {
                      const ctx = it.context || {};
                      const safeUrl = safeExternalUrl(it.url);
                      const isFocus = Boolean(STATE.rawJumpFocusEventId && STATE.rawJumpFocusEventId === it.id);
                      const titleTxt = _cleanInlineDisplayText(it.title);
                      return `
                        <div class="ch-tool-recent-row ${isFocus ? "is-jump-focus" : ""}" data-event-id="${esc(it.id)}">
                          <div class="ch-tool-recent-main">
                            <div class="ch-tool-recent-top">
                              <span class="chip ch-chip-muted">${esc(_rawKindLabel(it.kind))}</span>
                              ${ctx.repo ? `<span class="mono ch-tool-repo">${esc(ctx.repo)}</span>` : ""}
                              <span class="ch-tool-recent-title" title="${esc(titleTxt)}">${esc(titleTxt)}</span>
                            </div>
                            <div class="ch-tool-recent-sub">
                              <span>${esc(fmtTimeShort(it.t_start))}</span>
                              ${_restrictedRecordTag(it)}
                              ${_renderDerivedMemoryBadge(it, { compact: true })}
                            </div>
                          </div>
                          <div class="ch-tool-recent-acts">
                            ${safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="md-btn md-btn--outlined md-btn--compact" style="text-decoration:none;">${src === "dev.github" ? "在 GitHub 打开 ↗" : "打开原页 ↗"}</a>` : ""}
                          </div>
                        </div>`;
                    }).join("")}
                  </div>`
                : `<div class="empty" style="padding:22px 12px;"><strong>暂无最近活动索引</strong>${isEnabled ? "点击右上角「立即同步」后，将在此展示最近 5 条开发活动外链。" : "在「连接器」中开启该模块后即可同步最近活动外链。"}</div>`))}
    </section>`;

  return `
    <div class="conn-page" data-tool-status-page="${esc(src)}">
      <div class="conn-head">
        <div style="display:flex;align-items:center;gap:9px;min-width:0;flex-wrap:wrap;">
          <span class="sb-ic">${channelIconSvg(ch.icon || src || "plug")}</span>
          <span class="mid-title">${esc(channelDisplayName(ch))}</span>
          <span class="origin-badge ${isOfficial ? "first-party" : "community"}">${isOfficial ? "官方" : "社区"}</span>
          <span class="chip ${isEnabled ? "ok" : "ch-chip-muted"}">${isEnabled ? (isPlugin ? "工具连接器 · 已启用" : "模块可用") : "已关闭"}</span>
        </div>
        <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="open-plugins-market">← 返回连接器</button>
          ${syncBtnHtml}
        </div>
      </div>
      <div class="conn-scroll">
        <div class="conn-inner ch-tool-inner">
          <section class="md-surface-card ch-tool-status-card">
            <div class="ch-tool-sec-head">
              <strong>连接状态与索引概览</strong>
              <span class="chip mono">${esc(src)}</span>
            </div>
            ${statusMetaHtml}
          </section>
          ${configSectionHtml}
          ${recentSectionHtml}
        </div>
      </div>
    </div>
  `;
}

function renderRawStreamPluginWorkspace(ch) {
  if (_isStatusOnlyConnector(ch)) return renderToolConnectorStatusPage(ch);
  if (ch.source === "window") return renderWindowFocusWorkspace(ch);
  if (ch.source === "browser") return renderBrowserWorkspace(ch);
  if (ch.source === "ai_chat") return renderAIChatWorkspace(ch);
  if (ch.source === "calendar.local") return renderCalendarWorkspace(ch);
  if (ch.source === "clipboard") return renderClipboardWorkspace(ch);

  const isPlugin = Boolean(ch.is_plugin);
  const ds = ch.daemon_status || {};
  const sameSource = STATE.rawStreamSource === ch.source;
  const rawErr = sameSource ? STATE.rawStreamError : "";
  const data = sameSource && STATE.rawStreamData
    ? STATE.rawStreamData
    : {
        total: (ch.counts || {}).total || 0,
        shareable: (ch.counts || {}).shareable || 0,
        local_only: (ch.counts || {}).local_only || 0,
        by_kind: {},
        by_sub: {},
        stats: {},
        items: [],
      };
  const items = data.items || [];
  const byKind = data.by_kind || {};
  const bySub = data.by_sub || {};
  const kindKeys = Object.keys(byKind);
  const subKeys = Object.keys(bySub);
  const cur = items.find(x => x.id === STATE.rawStreamSelectedId) || items[0] || null;
  const syncBtnHtml = _buildSyncButtonHtml(ch);

  let rightHtml = "";
  if (STATE.showChatConfig) {
    rightHtml = isPlugin ? renderPluginSettingsDrawer(ch) : renderFirstPartySettingsDrawer(ch);
  } else if (cur) {
    const tags = Array.isArray(cur.tags) ? cur.tags : [];
    const kindTag = cur.source === "clipboard" && cur.clip_type
      ? `剪贴板 · ${_subFacetLabel(cur.clip_type)}`
      : _rawKindLabel(cur.kind);
    const isCodeClip = cur.source === "clipboard" && cur.clip_type === "code";
    const isImageClip = cur.source === "clipboard" && (cur.clip_type === "image_meta" || cur.has_image);
    const fullCache = STATE.rawFullTextCache || {};
    const fullLoading = STATE.rawFullTextLoading || {};
    const displayBody = fullCache[cur.id] !== undefined ? fullCache[cur.id] : (cur.body_text || "");
    const needsFullBody = Boolean(cur.body_truncated && fullCache[cur.id] === undefined);
    const useMarkdown = cur.source === "notes.obsidian" || cur.source === "dev.github" || cur.source === "email.local" || (displayBody && /(^|\n)(#{1,3}\s|```|\s*[-*]\s)/m.test(displayBody));
    const voiceSpans = cur.source === "voice" && Array.isArray(cur.spans) ? cur.spans : [];
    const showAllSpans = Boolean((STATE.voiceShowAllSpans || {})[cur.id]);
    const voiceMeta = cur.source === "voice" ? _voiceVerificationMeta(cur) : null;
    const isEditingVoice = Boolean(cur.source === "voice" && STATE.voiceEditingId === cur.id);
    const voiceDraftVal = (STATE.voiceEditDraft !== undefined && STATE.voiceEditDraft !== null)
      ? String(STATE.voiceEditDraft)
      : String(displayBody || "");
    const rawAsrBackup = cur.source === "voice" ? String(cur.raw_asr_transcript || ((cur.context || {}).raw_asr_transcript) || "").trim() : "";
    const voiceParas = (cur.source === "voice" && voiceSpans.length > 0 && !rawAsrBackup)
      ? _groupVoiceSpansIntoParagraphs(voiceSpans)
      : [];
    const visibleVoiceParas = showAllSpans ? voiceParas : voiceParas.slice(0, 80);
    const kvHtml = _buildStructuredContextCards(cur);
    const safeUrl = safeExternalUrl(cur.url);

    let bodySurfaceHtml = "";
    if (cur.source === "voice" && voiceParas.length > 0) {
      bodySurfaceHtml = `
        <section class="ch-reading-card ch-voice-stream" aria-label="语音转写全文">
          ${visibleVoiceParas.map(p => `
            <div class="ch-voice-para-row">
              <span class="ch-voice-ts mono">${esc(_fmtSpanTime(p.start))}</span>
              <p class="ch-voice-para">${esc(p.text)}</p>
            </div>
          `).join("")}
          ${!showAllSpans && voiceParas.length > 80 ? `
            <div class="ch-voice-more-row">
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="expand-voice-spans" data-event-id="${esc(cur.id)}">展开全部 ${fmtNum(voiceParas.length)} 段</button>
            </div>
          ` : ""}
        </section>`;
    } else if (cur.source === "voice") {
      bodySurfaceHtml = `<section class="ch-reading-card">${esc(displayBody || "（暂无正文内容）")}</section>`;
    } else if (isCodeClip) {
      bodySurfaceHtml = `<pre class="code-pre" style="max-height:560px;font-size:12px;">${esc(displayBody || "（空代码片段）")}</pre>`;
    } else if (isImageClip && (!displayBody || displayBody.length < 180)) {
      bodySurfaceHtml = `<div class="connector-article-body"><div style="font-size:12px;font-weight:650;color:var(--muted);margin-bottom:6px;">剪贴板图片记录（已开启本地无损归档元信息）</div><div>${esc(displayBody || cur.title)}</div></div>`;
    } else if (useMarkdown) {
      bodySurfaceHtml = `<div class="md-prose carded">${renderSafeMarkdown(displayBody)}</div>`;
    } else {
      bodySurfaceHtml = `<div class="connector-article-body">${esc(displayBody || "（暂无正文内容）")}</div>`;
    }

    const detailDerivedHtml = _renderDerivedMemoryBadge(cur);
    const obsFileChars = cur.source === "notes.obsidian" ? Number((cur.context || {}).char_len || 0) : 0;
    const bodyChars = Number(cur.body_char_len || displayBody.length || 0);
    const obsHasDistinctCounts = obsFileChars > 0 && bodyChars > 0 && Math.abs(obsFileChars - bodyChars) > 100;
    const footMetaParts = [channelSidebarName(ch)];
    if (cur.source === "voice" && cur.duration_seconds) footMetaParts.push(`时长 ${_fmtDurationSec(cur.duration_seconds)}`);
    if (bodyChars) {
      footMetaParts.push(
        obsHasDistinctCounts
          ? `已索引正文 ${fmtNum(bodyChars)} 字 / 全文约 ${fmtNum(obsFileChars)} 字`
          : `${fmtNum(bodyChars)} 字`
      );
    }
    if (cur.t_start) footMetaParts.push(`记录于 ${fmtTimeShort(cur.t_start)}`);
    const detailActorLbl = cur.actor && cur.actor !== "owner" ? _chActorLabel(cur.actor) : "";
    const fullBannerMsg = obsHasDistinctCounts
      ? `当前显示前段预览（已索引正文 ${fmtNum(bodyChars)} 字，原文件全文约 ${fmtNum(obsFileChars)} 字，已归档于本地全文库）。`
      : `当前显示前段预览（原文共 ${fmtNum(bodyChars || obsFileChars)} 字，已归档于本地全文库）。`;

    const detailActionsHtml = voiceMeta
      ? `
          ${voiceMeta.isVerified
            ? cur.privacy_tier === "local_only" ? "" : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="promote-raw" data-event-id="${esc(cur.id)}" data-source="${esc(ch.source)}">存为记忆</button>`
            : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="verify-voice-quick" data-event-id="${esc(cur.id)}">✓ 标记已校对</button>`}
          <div class="pop-wrap">
            <button type="button" class="ch-icon-btn ${STATE.showVoiceMoreMenu ? "is-active" : ""}" data-ch-action="toggle-voice-more" aria-haspopup="menu" aria-expanded="${STATE.showVoiceMoreMenu ? "true" : "false"}" aria-label="更多操作" title="更多操作">${_CH_SVG.moreDots}</button>
            <div class="pop-menu ${STATE.showVoiceMoreMenu ? "" : "hidden"}" role="menu" style="right:0;min-width:168px;">
              <button type="button" role="menuitem" class="pop-item" data-ch-action="toggle-voice-edit" data-event-id="${esc(cur.id)}">${isEditingVoice ? "收起编辑" : (voiceMeta.isVerified ? "编辑校对稿" : "校对原文")}</button>
              ${voiceMeta.isVerified
                ? `<button type="button" role="menuitem" class="pop-item" data-ch-action="unverify-voice" data-event-id="${esc(cur.id)}">标回机器转写</button>`
                : cur.privacy_tier === "local_only" ? "" : `<button type="button" role="menuitem" class="pop-item" data-ch-action="promote-raw" data-event-id="${esc(cur.id)}" data-source="${esc(ch.source)}">存为记忆</button>`}
              <button type="button" role="menuitem" class="pop-item" data-action="copy-raw-body" data-event-id="${esc(cur.id)}">复制原文</button>
              <div class="pop-sep"></div>
              <button type="button" role="menuitem" class="pop-item md-btn--danger" data-ch-action="delete-raw" data-event-id="${esc(cur.id)}" data-source="${esc(ch.source)}">删除</button>
            </div>
          </div>
        `
      : `
          ${detailDerivedHtml}
          ${cur.privacy_tier === "local_only" ? "" : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="promote-raw" data-event-id="${esc(cur.id)}" data-source="${esc(ch.source)}">存为记忆</button>`}
          ${(cur.source === "clipboard" || cur.source === "notes.obsidian") ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="copy-raw-body" data-event-id="${esc(cur.id)}">复制原文</button>` : ""}
          ${safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="md-btn md-btn--outlined md-btn--compact" style="text-decoration:none;">${cur.source === "dev.github" ? "在 GitHub 打开 ↗" : "打开链接 ↗"}</a>` : ""}
          <button type="button" class="md-btn md-btn--danger md-btn--compact" data-ch-action="delete-raw" data-event-id="${esc(cur.id)}" data-source="${esc(ch.source)}">删除</button>
        `;

    const curDisplayTitle = cur.source === "voice"
      ? _cleanVoiceDisplayTitle(cur.title)
      : _cleanInlineDisplayText(cur.title);
    const voiceHeadBadge = voiceMeta
      ? `<span class="chip ${voiceMeta.isVerified ? "ok" : "ch-chip-muted"}" data-voice-status="${esc(voiceMeta.status)}">${esc(voiceMeta.pillText)}</span>`
      : "";
    rightHtml = `
      <div class="detail-head ${cur.source === "voice" ? "ch-dhead" : ""}">
        <div class="${cur.source === "voice" ? "ch-dhead-l" : ""}" style="${cur.source === "voice" ? "" : "min-width:0;flex:1 1 220px;"}">
          <div class="${cur.source === "voice" ? "ch-dhead-title" : ""}" style="${cur.source === "voice" ? "" : "font-size:15px;font-weight:650;display:flex;align-items:center;gap:7px;flex-wrap:wrap;"}">
            ${cur.source === "voice" ? "" : `<span class="kind-pill sky">${esc(kindTag)}</span>`}
            <span class="raw-detail-title ${cur.source === "voice" ? "ch-dhead-title-txt" : ""}" title="${esc(curDisplayTitle)}">${esc(curDisplayTitle)}</span>
            ${voiceHeadBadge}
          </div>
          <div class="${cur.source === "voice" ? "ch-dhead-sub" : ""}" style="${cur.source === "voice" ? "" : "font-size:11.5px;color:var(--muted);margin-top:4px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;"}">
            ${detailActorLbl ? `<span>${esc(detailActorLbl)}</span><span>·</span>` : ""}
            ${cur.t_start ? `<span class="mono">${esc(fmtTimeShort(cur.t_start))}</span>` : ""}
            ${_restrictedRecordTag(cur)}
            ${voiceMeta && detailDerivedHtml ? detailDerivedHtml : ""}
          </div>
        </div>
        <div class="${cur.source === "voice" ? "ch-dhead-r" : ""}" style="${cur.source === "voice" ? "" : "display:flex;align-items:center;gap:7px;flex-wrap:wrap;flex:0 1 auto;max-width:100%;min-width:0;justify-content:flex-end;"}">
          ${detailActionsHtml}
        </div>
      </div>
      <div class="detail-scroll">
        <div style="max-width:820px;width:100%;margin:0 auto;display:flex;flex-direction:column;gap:12px;">
          ${kvHtml}
          ${tags.length ? `<div style="display:flex;gap:6px;flex-wrap:wrap;">${tags.map(t => `<span class="chip">#${esc(t)}</span>`).join("")}</div>` : ""}
          ${cur.url ? `
            <div class="url-strip">
              <span class="mono" style="font-size:11.5px;color:var(--fg-2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(cur.url)}</span>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" style="flex:none;" data-action="copy-url" data-url="${esc(cur.url)}">复制链接</button>
            </div>
          ` : ""}
          ${needsFullBody && !(cur.source === "voice" && voiceParas.length > 0) ? `
            <div class="hint-banner">
              <span>${esc(fullBannerMsg)}</span>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="load-full-text" data-event-id="${esc(cur.id)}">${fullLoading[cur.id] ? "加载中…" : "加载完整原文"}</button>
            </div>
          ` : ""}
          ${isEditingVoice ? `
            <section class="md-surface-card ch-card" data-voice-edit-panel="1">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
                <strong style="font-size:13px;">校对语音转写原文</strong>
                <span style="font-size:11.5px;color:var(--muted);">保存后自动保留原始转写备份，并同步更新全文召回索引</span>
              </div>
              <textarea id="voiceVerifyTextarea" data-event-id="${esc(cur.id)}" rows="6" style="width:100%;box-sizing:border-box;padding:10px 12px;border-radius:10px;border:1px solid var(--md-sys-color-outline);background:var(--bg);color:var(--fg);font-size:13px;line-height:1.6;resize:vertical;">${esc(voiceDraftVal)}</textarea>
              <div style="display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-top:10px;">
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="cancel-voice-edit">取消</button>
                <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="save-voice-verify" data-event-id="${esc(cur.id)}">保存并标记已校对</button>
              </div>
            </section>
          ` : ""}
          ${bodySurfaceHtml}
          ${rawAsrBackup ? `
            <details class="md-surface-card ch-card ch-asr-backup" style="padding:10px 14px;">
              <summary style="cursor:pointer;font-size:12px;color:var(--muted);font-weight:560;">查看原始机器转写 (ASR) 备份</summary>
              <div style="margin-top:8px;font-size:12.5px;color:var(--fg-2);white-space:pre-wrap;line-height:1.6;">${esc(rawAsrBackup)}</div>
            </details>
          ` : ""}
        </div>
      </div>
      <div class="detail-foot">
        <span class="ch-foot-meta" title="记录编号：${esc(cur.id)}">${esc(footMetaParts.join(" · "))}</span>
        ${cur.privacy_tier === "local_only" ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="copy-raw-agent" data-event-id="${esc(cur.id)}">复制给 Agent</button>`}
      </div>
    `;
  } else {
    const hasRawFilters = Boolean(
      (STATE.rawStreamQuery || "").trim()
      || (STATE.rawStreamKind && STATE.rawStreamKind !== "all")
      || (STATE.rawStreamSub && STATE.rawStreamSub !== "all")
    );
    const readiness = _channelReadinessInfo(ch);
    const zhDesc = (!ch.is_plugin && CHANNEL_DESCRIPTIONS_ZH[ch.source]) || ch.description || "点击下方按钮立即拉取本地数据，或打开「设置」查看接入目录与授权说明。";
    rightHtml = rawErr
      ? `<div class="detail-scroll">${_renderRawStreamErrorHtml(ch.source, rawErr, { card: true })}</div>`
      : (hasRawFilters
          ? `<div class="detail-scroll"><div class="empty md-surface-card" style="max-width:520px;margin:36px auto;"><strong>当前筛选暂无匹配记录</strong>尝试清空搜索词或切换分类。<div style="margin-top:12px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-raw-filters" data-source="${esc(ch.source)}">清空筛选条件</button></div></div></div>`
          : `
      <div class="detail-scroll">
        <section class="md-surface-card ch-empty-card">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong style="font-size:15.5px;">${esc(channelDisplayName(ch))} ${esc(readiness.statusLabel)}</strong>
            ${!readiness.ready && !readiness.waiting ? `<span class="chip amber">待配置</span>` : ""}
            ${_channelAgentNotice()}
          </div>
          <div style="font-size:12.5px;color:var(--fg-2);line-height:1.65;">${esc(zhDesc)}</div>
          ${readiness.hint ? `<div style="font-size:12px;color:var(--muted);line-height:1.6;">${esc(readiness.hint)}</div>` : ""}
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;">
            ${_buildSyncButtonHtml(ch, undefined, readiness.ready ? "tonal" : "outlined")}
            <button type="button" class="md-btn ${readiness.ready ? "md-btn--outlined" : "md-btn--tonal"} md-btn--compact" data-ch-action="open-config">打开设置与接入指南</button>
          </div>
        </section>
      </div>
    `);
  }

  const listHtml = STATE.rawStreamLoading && !items.length
    ? _rmSkeletonListHtml(6)
    : (items.length
        ? items.map(it => {
            const on = cur && cur.id === it.id && !STATE.showChatConfig;
            const ctx = it.context || {};
            let leftSub = _rawKindLabel(it.kind);
            if (it.source === "clipboard") {
              leftSub = `${_subFacetLabel(it.clip_type) || "文本"}${it.app_bundle ? ` · ${_shortBundle(it.app_bundle)}` : ""}${ctx.number_of_copies > 1 ? ` · ×${ctx.number_of_copies}` : ""}`;
            } else if (it.source === "voice") {
              leftSub = `${_fmtDurationSec(it.duration_seconds) || "语音"}${it.asr_engine ? ` · ${_subFacetLabel(it.asr_engine)}` : ""}`;
            } else if (it.source === "notes.obsidian") {
              leftSub = `${ctx.vault || it.project || "Obsidian"}${ctx.folder ? ` / ${ctx.folder}` : ""}${ctx.char_len ? ` · ${fmtCompact(ctx.char_len)} 字` : ""}`;
            } else if (it.source === "dev.github") {
              leftSub = `${_rawKindLabel(it.kind)}${ctx.repo ? ` · ${ctx.repo}` : ""}${ctx.language ? ` · ${ctx.language}` : ""}`;
            } else if (it.project) {
              leftSub += ` · ${it.project}`;
            } else if (it.actor && it.actor !== "owner") {
              leftSub += ` · ${_chActorLabel(it.actor)}`;
            }

            const rowVoiceMeta = it.source === "voice" ? _voiceVerificationMeta(it) : null;
            const rowDerivedHtml = _renderDerivedMemoryBadge(it, { compact: true });
            const isJumpFocus = Boolean(STATE.rawJumpFocusEventId && STATE.rawJumpFocusEventId === it.id);
            const rowTitle = it.source === "voice"
              ? _cleanVoiceDisplayTitle(it.title)
              : _cleanInlineDisplayText(it.title);
            if (it.source === "voice") {
              const durTxt = _fmtDurationSec(it.duration_seconds) || "语音";
              return `
                <div class="mid-item ch-mid-row ${on ? "on" : ""} ${isJumpFocus ? "is-jump-focus" : ""}" role="button" tabindex="0" data-action="select-raw-item" data-event-id="${esc(it.id)}">
                  <div class="ch-mid-row-top">
                    <span class="ch-mid-title" title="${esc(rowTitle)}">${esc(rowTitle)}</span>
                  </div>
                  <div class="ch-mid-preview">${esc(_cleanInlineDisplayText((it.body_text || it.url || "").slice(0, 120)))}</div>
                  ${rowDerivedHtml ? `<div class="ch-mid-badges">${rowDerivedHtml}</div>` : ""}
                  <div class="ch-mid-foot">
                    <span class="ch-mid-foot-l">
                      <span class="mono">${esc(durTxt)}</span>
                      <span>·</span>
                      ${rowVoiceMeta && rowVoiceMeta.isVerified
                        ? `<span class="ch-voice-status is-verified" data-voice-status="human_verified">${esc(rowVoiceMeta.pillText)}</span>`
                        : `<span class="ch-voice-status is-asr" data-voice-status="machine_asr">${esc((rowVoiceMeta && rowVoiceMeta.pillText) || "机器转写")}</span>`}
                    </span>
                    <span class="mono" style="flex:none;">${esc(fmtTimeShort(it.t_start))}</span>
                  </div>
                </div>`;
            }
            return `
              <div class="mid-item ${on ? "on" : ""} ${isJumpFocus ? "is-jump-focus" : ""}" role="button" tabindex="0" style="flex-direction:column;align-items:flex-start;gap:4px;" data-action="select-raw-item" data-event-id="${esc(it.id)}">
                <div style="width:100%;display:flex;align-items:center;justify-content:space-between;gap:6px;">
                  <span style="font-size:12.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;" title="${esc(rowTitle)}">${esc(rowTitle)}</span>
                  <div style="display:flex;align-items:center;gap:5px;flex:none;">
                    ${it.source === "clipboard" ? `<button type="button" class="mid-copy-btn" data-action="copy-raw-body" data-event-id="${esc(it.id)}">复制</button>` : ""}
                  </div>
                </div>
                ${rowDerivedHtml ? `<div style="width:100%;display:flex;align-items:center;gap:5px;flex-wrap:wrap;">${rowDerivedHtml}</div>` : ""}
                <div style="font-size:11.5px;color:var(--fg-2);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere;word-break:break-word;width:100%;">${esc((it.body_text || it.url || "").slice(0, 120))}</div>
                <div style="font-size:10.5px;color:var(--muted);width:100%;display:flex;justify-content:space-between;gap:6px;">
                  <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(leftSub)}</span>
                  <span class="mono" style="flex:none;">${esc(fmtTimeShort(it.t_start))}</span>
                </div>
              </div>`;
          }).join("")
        : (rawErr
            ? _renderRawStreamErrorHtml(ch.source, rawErr, { compact: true })
            : `<div class="empty" style="padding:36px 16px;"><strong>暂无匹配记录</strong>点击上方「同步」拉取或清空筛选条件。<div style="margin-top:8px;"><button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="clear-raw-filters" data-source="${esc(ch.source)}">清空筛选</button></div></div>`));

  const showKindPills = kindKeys.length > 1;
  const showSubPills = !showKindPills && subKeys.length > 1;
  const voiceReadiness = ch.source === "voice" ? _channelReadinessInfo(ch) : null;
  const voiceDurTotal = ch.source === "voice" && data.stats && data.stats.total_duration_seconds
    ? fmtDurationHuman(Number(data.stats.total_duration_seconds) * 1000)
    : "";
  const voiceSummaryLine = ch.source === "voice" && (data.total || 0) > 0
    ? [
        `共 ${fmtNum(data.total || 0)} 段录音`,
        voiceDurTotal ? `累计时长 ${voiceDurTotal}` : "",
        data.stats && (data.stats.verified_count !== undefined || data.stats.asr_count !== undefined)
          ? `已校对 ${fmtNum(data.stats.verified_count || 0)} · 机器转写 ${fmtNum(data.stats.asr_count || 0)}`
          : "",
      ].filter(Boolean).join(" · ")
    : "";

  const isVoiceCh = ch.source === "voice";

  const midHeadHtml = isVoiceCh
    ? `
      <div class="mid-head mid-head--compact ch-rail-head">
        <div class="ch-rail-top">
          <div class="ch-rail-title">
            <span class="mid-title" title="${esc(channelDisplayName(ch))}">${esc(channelSidebarName(ch))}</span>
            ${(data.total || 0) > 0 ? `<span class="ch-rail-cnt mono">${fmtCompact(data.total || 0)}</span>` : ""}
          </div>
          <div class="ch-rail-acts">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch-action="pick-voice-upload">+ 导入</button>
            <input id="voiceQuickUploadInput" type="file" accept=".m4a,.wav,.mp3,.caf,.ogg,.opus,.txt,.md" style="display:none;" />
            <button type="button" class="ch-icon-btn ${STATE.showChatConfig ? "is-active" : ""}" data-ch-action="toggle-config" aria-label="语音记录设置" title="语音记录设置">${_CH_SVG.gear}</button>
            ${syncBtnHtml}
          </div>
        </div>
        ${voiceSummaryLine ? `<div class="mid-head-meta" title="${esc(voiceSummaryLine)}">${esc(voiceSummaryLine)}</div>` : ""}
        ${voiceReadiness?.waiting && items.length ? `<div class="mid-head-status ch-cloud-chip" role="status" title="${esc(voiceReadiness.hint)}">${esc(voiceReadiness.hint)}</div>` : ""}
        <div class="ch-search-row">
          <input id="rawStreamSearchInput" data-source="voice" type="text" value="${esc(STATE.rawStreamQuery || "")}" placeholder="搜索录音标题或转写正文…" />
        </div>
      </div>`
    : `
      <div class="mid-head mid-head--compact">
        <div class="mid-head-top">
          <div style="display:flex;align-items:center;gap:6px;min-width:0;">
            <span class="mid-title" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(channelDisplayName(ch))}">${esc(channelSidebarName(ch))}</span>
            <span class="origin-badge ${isPlugin && !ch.builtin_official ? "community" : "first-party"}">${isPlugin && !ch.builtin_official ? "社区" : "官方"}</span>
            ${ds.configured ? `<span class="dot ${ds.running ? "ok" : "amber"}" title="${ds.running ? "守护进程运行中" : "守护进程未启动"}"></span>` : ""}
          </div>
          <div style="display:flex;align-items:center;gap:5px;flex:none;">
            <button type="button" class="md-btn ${STATE.showChatConfig ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-ch-action="toggle-config">设置</button>
            ${syncBtnHtml}
          </div>
        </div>
        ${ch.source === "notes.obsidian" ? `
          <div class="ch-obs-top-banner" data-obsidian-deep-banner="1">
            <span>Obsidian 阅读与星图已统一至「知识」</span>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch-action="jump-knowledge-tab">前往知识库 →</button>
          </div>
        ` : ""}
        <input id="rawStreamSearchInput" data-source="${esc(ch.source)}" type="text" style="width:100%;height:30px;font-size:12px;" value="${esc(STATE.rawStreamQuery || "")}" placeholder="搜索标题、正文、项目或来源…" />
        ${showKindPills ? `
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <button type="button" class="md-chip ${STATE.rawStreamKind === "all" ? "on" : ""}" data-ch-action="set-raw-kind" data-source="${esc(ch.source)}" data-kind="all">全类型</button>
            ${kindKeys.map(k => `<button type="button" class="md-chip ${STATE.rawStreamKind === k ? "on" : ""}" data-ch-action="set-raw-kind" data-source="${esc(ch.source)}" data-kind="${esc(k)}">${esc(_rawKindLabel(k))} ${fmtCompact(byKind[k])}</button>`).join("")}
          </div>
        ` : ""}
        ${showSubPills ? `
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <button type="button" class="md-chip ${STATE.rawStreamSub === "all" ? "on" : ""}" data-action="filter-sub" data-source="${esc(ch.source)}" data-sub="all">全部</button>
            ${subKeys.slice(0, 8).map(k => `<button type="button" class="md-chip ${STATE.rawStreamSub === k ? "on" : ""}" data-action="filter-sub" data-source="${esc(ch.source)}" data-sub="${esc(k)}">${esc(_subFacetLabel(k))} ${fmtCompact(bySub[k])}</button>`).join("")}
          </div>
        ` : ""}
      </div>`;

  return `
    <div class="split-pane">
      <div class="mid-col">
        ${midHeadHtml}
        <div class="mid-scroll">${listHtml}</div>
      </div>
      <div class="detail-col">${rightHtml}</div>
    </div>
  `;
}

// ==================== Unified Skeleton Helpers (REC-290) ====================
function _rmSkeletonListHtml(count) {
  const n = Math.max(2, Number(count || 5));
  const widths = [72, 58, 80, 64, 70, 52, 76];
  const subWidths = [46, 62, 40, 54, 48, 58, 42];
  let out = `<div class="rm-sk-list" aria-busy="true" aria-label="正在加载列表">`;
  for (let i = 0; i < n; i++) {
    out += `
      <div class="rm-sk-list-item">
        <span class="rm-sk" style="height:12px;width:${widths[i % widths.length]}%;"></span>
        <span class="rm-sk" style="height:10px;width:${subWidths[i % subWidths.length]}%;"></span>
      </div>`;
  }
  out += `</div>`;
  return out;
}

function _rmSkeletonDetailHtml(caption) {
  return `
    <div class="rm-sk-detail" aria-busy="true" aria-label="正在加载内容">
      ${caption ? `<div class="rm-sk-detail-caption">${esc(caption)}</div>` : ""}
      <span class="rm-sk" style="height:18px;width:44%;"></span>
      <span class="rm-sk" style="height:12px;width:88%;"></span>
      <span class="rm-sk" style="height:12px;width:76%;"></span>
      <span class="rm-sk" style="height:12px;width:62%;"></span>
      <span class="rm-sk rm-sk--card" style="height:96px;width:100%;margin-top:6px;"></span>
    </div>`;
}

// ==================== Context Warehouse: Refined Monochrome 2-Ring Sunburst + Adaptive Pulse Trackers ====================
// Restrained neutral architectural lightness steps (Light & Dark); red/amber reserved strictly for alerts, green for live/delta.
const _WH_NEUTRAL_DARK = [
  "#E4E6EA", "#C6CAD2", "#AAAFBA", "#9299A5", "#7E8592",
  "#6C7380", "#5E6572", "#535A67", "#B6BBC5", "#868D9A",
];
const _WH_NEUTRAL_LIGHT = [
  "#1F2329", "#373D47", "#4D5562", "#626B78", "#76808E",
  "#88919F", "#98A1AE", "#A6AFBC", "#454E5B", "#6D7684",
];

function _whIsDarkTheme() {
  if (STATE.theme === "dark") return true;
  if (STATE.theme === "light") return false;
  try {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  } catch (_) {
    return false;
  }
}

function _whPalette() {
  return _whIsDarkTheme() ? _WH_NEUTRAL_DARK : _WH_NEUTRAL_LIGHT;
}

function _whFmtCount(n) {
  const v = Number(n || 0);
  if (v >= 100000000) return `${(v / 100000000).toFixed(2)} 亿`;
  if (v >= 10000) return `${(v / 10000).toFixed(1)} 万`;
  return v.toLocaleString();
}

function _whFmtChars(n) {
  const v = Number(n || 0);
  if (v >= 100000000) return `${(v / 100000000).toFixed(2)} 亿字`;
  if (v >= 10000) return `${(v / 10000).toFixed(1)} 万字`;
  return `${v.toLocaleString()} 字`;
}

function _whFormatBooks(totalChars) {
  const v = Number(totalChars || 0);
  if (v < 50000) return "";
  const books = Math.max(1, Math.round(v / 100000));
  return `≈ ${books.toLocaleString()} 本书`;
}

function _whHumanizeAlert(sourceObj) {
  if (!sourceObj) return "最近一次同步出现异常，点击查看配置与排查引导";
  const src = String(sourceObj.source || "");
  const preferred = String(sourceObj.health_display_message || "").trim();
  const raw = preferred || String(sourceObj.health_message || "").trim();
  const low = raw.toLowerCase();

  const ic = (src === "voice" && sourceObj.voice_icloud && typeof sourceObj.voice_icloud === "object")
    ? sourceObj.voice_icloud
    : null;
  const icPending = Number((ic && ic.pending_count) || 0);

  // Defense-in-depth client sanitization: never leak raw English collector/debug logs to the UI.
  if (
    low.includes("waiting for icloud")
    || low.includes("icloud metadata")
    || low.includes("icloud_pending_download")
    || low.includes("icloud_audio_pending")
    || low.includes("icloud_audio_waiting")
    || (src === "voice" && icPending > 0 && !preferred)
  ) {
    const mWait = raw.match(/\bicloud_audio_waiting\s*=\s*(\d+)/i);
    const mMeta = raw.match(/\bicloud_pending_download\s*=\s*(\d+)/i);
    const mAudio = raw.match(/\bicloud_audio_pending\s*=\s*(\d+)/i);
    const isAudioWait = low.includes("waiting for icloud audio") || Boolean(mWait);
    if (isAudioWait) {
      const cnt = Number((mWait && mWait[1]) || icPending || (mMeta && mMeta[1]) || (mAudio && mAudio[1]) || 0);
      if (cnt > 0) {
        return `有 ${cnt.toLocaleString()} 段待下载的 iCloud 录音音频，正在后台拉取或在访达下载后自动同步`;
      }
      return "有待下载的 iCloud 录音音频，正在后台拉取或在访达下载后自动同步";
    }
    if (ic && icPending > 0 && !preferred) {
      const recentCnt = Number(ic.recent_pending_download || 0);
      const histCnt = Number(ic.historical_pending_download || 0);
      const metaCnt = Number(ic.metadata_pending_download || 0);
      if (recentCnt > 0 && histCnt > 0) {
        return `有 ${icPending.toLocaleString()} 段待下载的 iCloud 录音（近期 ${recentCnt.toLocaleString()} 段自动同步中，另有 ${histCnt.toLocaleString()} 段历史云端录音），可在弹窗管理或在访达下载`;
      }
      if (histCnt > 0 && recentCnt === 0) {
        return `另有 ${histCnt.toLocaleString()} 段历史 iCloud 录音仅保存在云端，可在弹窗分批回填或在访达下载`;
      }
      if (metaCnt > 0) {
        return `有 ${icPending.toLocaleString()} 份待下载的 iCloud 录音清单，打开访达下载后自动同步`;
      }
      return `有 ${icPending.toLocaleString()} 段待下载的 iCloud 录音音频，正在后台拉取或在访达下载后自动同步`;
    }
    const cnt = Number((mMeta && mMeta[1]) || (mAudio && mAudio[1]) || icPending || 0);
    if (cnt > 0) {
      return `有 ${cnt.toLocaleString()} 份待下载的 iCloud 录音清单，打开访达下载后自动同步`;
    }
    return "有待下载的 iCloud 录音清单，打开访达下载后自动同步";
  }
  if (low.includes("accessibility")) {
    return "需要开启系统辅助功能权限，前往授权后即可恢复同步";
  }
  if ((low.includes("calendar") || low.includes("eventkit") || low.includes("reminders"))
      && (low.includes("permission") || low.includes("denied") || low.includes("not authorized"))) {
    return "缺少系统日历与提醒权限，前往授权后即可自动同步";
  }
  if (/(full disk|operation not permitted|permission denied|not authorized|\btcc\b|\beperm\b|\beacces\b)/i.test(raw)) {
    return "缺少系统读取权限，点击查看授权引导";
  }
  if (/(auth_required|unauthorized|http 401|status 401|\b401\b|not logged in|token expired|invalid token|gh auth|login required|credential)/i.test(raw)) {
    return "连接授权已失效或未登录，点击重新授权";
  }
  if (/(timeout|timed out)/i.test(raw)) {
    return "最近一次同步超时，点击重试或检查来源状态";
  }
  if (/(database is locked|sqlite.*busy)/i.test(raw)) {
    return "本机数据短暂繁忙，稍后将自动重试同步";
  }
  if (/(connection refused|econnrefused|name or service not known|\b(?:ssl|tls)\b)/i.test(raw)) {
    return "本地或网络连接中断，请检查服务状态后重试";
  }
  if (
    src === "voice"
    && (
      /(existing-transcripts-only|skipped_no_asr)/i.test(raw)
      || (/(sensevoice|whisper|\basr\b)/i.test(raw) && /(missing|not installed|not ready|not found|unavailable|download)/i.test(raw))
    )
  ) {
    return "离线语音转写组件尚未就绪，点击查看配置与下载";
  }
  if (/(cli_missing|command not found|no such file or directory|not installed)/i.test(raw)) {
    return "缺少本地依赖工具或目录配置，点击前往检查";
  }
  if (!raw) {
    return String(sourceObj.health_label || "最近一次同步未完成，点击查看配置排查");
  }
  const cjkCnt = (raw.match(/[\u4e00-\u9fff]/g) || []).length;
  const asciiCnt = (raw.match(/[A-Za-z]/g) || []).length;
  const hasDebugNoise = /\b(?:created|existing|updated|skipped_errors|skipped_no_asr|asr_deferred|dedup_skipped|silence_skipped|icloud_pending_download|icloud_audio_pending|icloud_audio_waiting|icloud_historical_pending|icloud_downloads_requested|icloud_audio_evicted|icloud_wait_state|icloud_unverified|audio_unverified)\s*=\s*[A-Za-z0-9_]+/i.test(raw)
    || /\b(?:traceback|errno|error|failed)\b|exception:/i.test(raw);
  if (hasDebugNoise || (cjkCnt < 3 && asciiCnt >= 8)) {
    return "最近一次同步出现异常，点击查看配置与排查引导";
  }
  return raw;
}

function _whPolar(cx, cy, r, deg) {
  const rad = (deg - 90) * Math.PI / 180;
  return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
}

function _whRingArc(cx, cy, r0, r1, a0, a1) {
  const span = a1 - a0;
  if (span <= 0.15) return "";
  const clampedA1 = span >= 359.8 ? a0 + 359.75 : a1;
  const [x0, y0] = _whPolar(cx, cy, r1, a0);
  const [x1, y1] = _whPolar(cx, cy, r1, clampedA1);
  const [x2, y2] = _whPolar(cx, cy, r0, clampedA1);
  const [x3, y3] = _whPolar(cx, cy, r0, a0);
  const lg = (clampedA1 - a0) > 180 ? 1 : 0;
  return `M ${x0.toFixed(2)} ${y0.toFixed(2)} A ${r1} ${r1} 0 ${lg} 1 ${x1.toFixed(2)} ${y1.toFixed(2)} L ${x2.toFixed(2)} ${y2.toFixed(2)} A ${r0} ${r0} 0 ${lg} 0 ${x3.toFixed(2)} ${y3.toFixed(2)} Z`;
}

function _whSourceLabel(s) {
  if (!s) return "";
  const allCh = (STATE.channels && STATE.channels.channels) || [];
  const match = allCh.find(c => c.source === s.source);
  if (match && typeof channelSidebarName === "function") return channelSidebarName(match);
  return String(s.product_name || s.source || "");
}

let _whLoadSeq = 0;
let _whSlowTimer = null;
let _whSwrTimer = null;
let _whSlowVisible = false;
let _whHydratedFromSkeleton = false;
const _WH_SWR_BACKOFF_MS = [650, 1200, 2000];

async function loadWarehouse(forceRefresh, opts) {
  const skipChannels = Boolean(opts && opts.skipChannelsFetch);
  const swrAttempt = Number((opts && opts.swrAttempt) || 0);
  const hadSnapshot = Boolean(STATE.warehouse);
  const seq = ++_whLoadSeq;
  if (_whSlowTimer) { clearTimeout(_whSlowTimer); _whSlowTimer = null; }
  if (_whSwrTimer) { clearTimeout(_whSwrTimer); _whSwrTimer = null; }

  STATE.warehouseLoading = true;
  STATE.warehouseRevalidating = hadSnapshot;
  STATE.warehouseError = "";
  _whSlowVisible = false;

  // Instant paint: when snapshot exists, keep showing it immediately with subtle revalidating cue;
  // when cold, paint layout-faithful shimmering skeleton and arm a 2s subtle stage note.
  if (STATE.tab === "warehouse") renderWarehouse();
  if (!hadSnapshot) {
    _whSlowTimer = setTimeout(() => {
      if (_whLoadSeq !== seq || STATE.warehouse) return;
      _whSlowVisible = true;
      const noteEl = document.getElementById("whSkStageNote");
      if (noteEl) noteEl.classList.add("is-visible");
    }, 2000);
  }

  try {
    const needChannels = !skipChannels;
    const params = [];
    if (forceRefresh) params.push("refresh=true");
    params.push(needChannels ? "include_channels=true" : "include_channels=false");
    const qs = `?${params.join("&")}`;

    const whRes = await _chFetchJson(`/api/channels/warehouse-summary${qs}`);
    if (seq !== _whLoadSeq) return;
    if (!hadSnapshot && whRes) _whHydratedFromSkeleton = true;
    STATE.warehouse = whRes;
    if (whRes && whRes.channels_status) {
      STATE.channels = whRes.channels_status;
    } else if (needChannels && (!STATE.channels || Boolean(forceRefresh))) {
      // Compatibility fallback only if an older/mock server omitted embedded channels_status
      const chQs = forceRefresh ? "?refresh=true" : "";
      const chRes = await _chFetchJson(`/api/channels/status${chQs}`).catch(() => null);
      if (seq === _whLoadSeq && chRes) STATE.channels = chRes;
    }

    // If backend SWR served a stale snapshot immediately while refreshing in the background,
    // schedule bounded quiet follow-up fetches (max 3 with backoff) so numbers & channels update seamlessly.
    if (
      whRes
      && whRes.revalidating === true
      && swrAttempt < _WH_SWR_BACKOFF_MS.length
      && !forceRefresh
      && STATE.tab === "warehouse"
    ) {
      const delayMs = _WH_SWR_BACKOFF_MS[swrAttempt];
      _whSwrTimer = setTimeout(() => {
        _whSwrTimer = null;
        if (STATE.tab === "warehouse" && !STATE.warehouseLoading) {
          loadWarehouse(false, { skipChannelsFetch: false, swrAttempt: swrAttempt + 1 });
        }
      }, delayMs);
    }
  } catch (err) {
    if (seq !== _whLoadSeq) return;
    const msg = String((err && err.message) || err || "加载数据源失败");
    if (hadSnapshot) {
      if (typeof showToast === "function") showToast("刷新数据源失败，已保留上次视图");
    } else {
      STATE.warehouseError = msg;
    }
  } finally {
    if (seq === _whLoadSeq) {
      if (_whSlowTimer) { clearTimeout(_whSlowTimer); _whSlowTimer = null; }
      STATE.warehouseLoading = false;
      STATE.warehouseRevalidating = false;
      if (STATE.tab === "warehouse") renderWarehouse();
      if (STATE.warehouseConfigSource) _renderWarehouseConfigModal();
      _whHydratedFromSkeleton = false;
    }
  }
}

let _whArcMeta = [];

function _applyWarehouseFocus(host, sid, arcMeta) {
  const wh = STATE.warehouse;
  if (!host || !wh) return;
  const sources = wh.sources || [];
  const overallRate = Math.round(Number(wh.effective_rate || 0) * 100);

  host.querySelectorAll(".wh-petal").forEach(el => {
    const match = Boolean(sid && el.dataset.sid === sid);
    el.classList.toggle("hi", match);
    el.classList.toggle("dim", Boolean(sid && !match));
  });
  host.querySelectorAll(".wh-row").forEach(el => {
    const match = Boolean(sid && el.dataset.sid === sid);
    el.classList.toggle("hi", match);
    el.classList.toggle("dim", Boolean(sid && !match));
  });

  const kEl = host.querySelector("#whOrbK");
  const vEl = host.querySelector("#whOrbV");
  const sEl = host.querySelector("#whOrbS");
  if (!kEl || !vEl || !sEl) return;

  if (!sid) {
    kEl.textContent = "有效 Context";
    vEl.textContent = `${_whFmtCount(wh.effective_events || 0)} 条`;
    sEl.textContent = wh.total_events > 0
      ? `有效率 ${overallRate}%`
      : "开启数据源后开始沉淀";
    sEl.classList.toggle("is-ok", Boolean(wh.total_events > 0));
  } else if (arcMeta) {
    kEl.textContent = arcMeta.k;
    vEl.textContent = arcMeta.v;
    sEl.textContent = arcMeta.s;
    sEl.classList.toggle("is-ok", !arcMeta.isFiltered);
  } else {
    const s = sources.find(x => x.source === sid);
    if (!s) return;
    const rate = Math.round(Number(s.effective_rate || 0) * 100);
    kEl.textContent = `${_whSourceLabel(s)} · 有效 Context`;
    vEl.textContent = `${_whFmtCount(s.effective)} 条`;
    sEl.textContent = `共 ${_whFmtCount(s.total)} 条（${rate}% 有效）`;
    sEl.classList.toggle("is-ok", Boolean(s.effective > 0));
  }
}

function _bindWarehouseEvents(host) {
  if (!host || host.dataset.whBound === "1") return;
  host.dataset.whBound = "1";

  host.addEventListener("click", (ev) => {
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target || !host.contains(target)) return;
    const actEl = target.closest("[data-wh-action]");
    if (actEl) {
      const act = actEl.dataset.whAction;
      if (act === "set-scale") {
        STATE.warehouseScaleMode = actEl.dataset.scale === "linear" ? "linear" : "balanced";
        renderWarehouse();
      } else if (act === "set-win") {
        const w = actEl.dataset.win || "auto";
        STATE.warehouseWindow = (w === "24h" || w === "7d" || w === "30d") ? w : "auto";
        renderWarehouse();
      } else if (act === "open-chat-import") {
        openWarehouseConfig("manual-chat");
      } else if (act === "open-local-agents") {
        if (typeof CONNECT_HUB_STATE !== "undefined") CONNECT_HUB_STATE.tab = "local";
        switchTab("agents");
      } else if (act === "capture-health") {
        window.openCaptureHealth();
      } else if (act === "open-plugins") {
        _openRegularSourceDirectory();
      } else if (act === "sync-all") {
        syncAllWarehouseConnectors();
      } else if (act === "open-config") {
        const src = actEl.dataset.source || "";
        if (src) openWarehouseConfig(src);
      } else if (act === "retry") {
        loadWarehouse(true);
      }
      return;
    }
    const sidEl = target.closest("[data-sid]");
    if (sidEl && host.contains(sidEl)) {
      const src = sidEl.dataset.sid || "";
      if (src) openWarehouseConfig(src);
    }
  });

  host.addEventListener("keydown", (ev) => {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target || !host.contains(target)) return;
    const sidEl = target.closest('[data-sid][role="button"]');
    if (sidEl && host.contains(sidEl)) {
      ev.preventDefault();
      const src = sidEl.dataset.sid || "";
      if (src) openWarehouseConfig(src);
    }
  });

  host.addEventListener("mouseover", (ev) => {
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target || !host.contains(target)) return;
    const tipEl = host.querySelector("#whHbTip");
    const defaultTip = (tipEl && tipEl.dataset.defaultLabel) || "活跃心跳";
    const barEl = target.closest(".wh-bar");
    if (barEl && host.contains(barEl) && tipEl) {
      const srcName = barEl.dataset.sname || "";
      const slotLbl = barEl.dataset.label || "";
      const cnt = Number(barEl.dataset.cnt || 0);
      const lvl = Number(barEl.dataset.lvl || 0);
      const msg = lvl === 3 ? "待处理 / 同步预警" : (cnt > 0 ? `+${cnt.toLocaleString()} 条` : "静默");
      tipEl.textContent = `${srcName} · ${slotLbl} · ${msg}`;
      tipEl.classList.add("is-live");
    } else if (tipEl) {
      tipEl.textContent = defaultTip;
      tipEl.classList.remove("is-live");
    }
    const petal = target.closest(".wh-petal");
    if (petal && host.contains(petal)) {
      const idx = Number(petal.dataset.idx);
      const meta = Number.isFinite(idx) ? _whArcMeta[idx] : null;
      _applyWarehouseFocus(host, petal.dataset.sid || null, meta);
      return;
    }
    const sidEl = target.closest(".wh-row");
    if (sidEl && host.contains(sidEl)) {
      _applyWarehouseFocus(host, sidEl.dataset.sid || null, null);
      return;
    }
    _applyWarehouseFocus(host, null, null);
  });

  host.addEventListener("mouseleave", () => {
    _applyWarehouseFocus(host, null, null);
    const tipEl = host.querySelector("#whHbTip");
    if (tipEl) {
      tipEl.textContent = tipEl.dataset.defaultLabel || "活跃心跳";
      tipEl.classList.remove("is-live");
    }
  });
}

function _warehouseResolveChannel(src) {
  const chState = STATE.channels || {};
  const active = (chState.channels || []).find(c => c.source === src);
  if (active) return active;
  const bm = (chState.builtin_modules || []).find(m => m.source === src);
  if (bm) return { ...bm, is_plugin: false };
  const pl = (chState.plugins || []).find(p => p.source_namespace === src);
  if (pl) {
    return {
      source: pl.source_namespace,
      plugin_id: pl.id,
      product_name: pl.name || pl.source_namespace,
      icon: pl.icon || "plug",
      is_plugin: true,
      separate_extension: Boolean(pl.separate_extension),
      bundled: String(pl.origin || "").startsWith("bundled:"),
      builtin_official: Boolean(pl.builtin_promoted),
      toggleable: false,
      enabled: Boolean(pl.enabled),
      capture_paused: Boolean(pl.capture_paused),
      ui_views: Array.isArray(pl.ui_views) ? pl.ui_views : ["raw_stream"],
      settings_schema: Array.isArray(pl.settings_schema) ? pl.settings_schema : [],
      config_migration_pending: Boolean(pl.config_migration_pending),
      actions: Array.isArray(pl.actions) ? pl.actions : [],
      config: pl.config || {},
      last_run: pl.last_run || null,
    };
  }
  return null;
}

function _warehouseResolvePluginSyncAction(ch) {
  const acts = Array.isArray(ch && ch.actions) ? ch.actions : [];
  const exact = acts.find(a => a && (a.id === "sync_now" || a.id === "sync"));
  if (exact && exact.id) return String(exact.id);
  const partial = acts.find(a => a && typeof a.id === "string" && a.id.toLowerCase().includes("sync"));
  if (partial && partial.id) return String(partial.id);
  return acts.length && acts[0] && acts[0].id ? String(acts[0].id) : "sync";
}

async function _warehouseSyncOne(ch) {
  if (!ch) return { ok: false, detail: "未找到数据源配置" };
  if (
    ch.source === "calendar.local"
    && typeof hasNativeActionBridge === "function"
    && hasNativeActionBridge()
    && typeof syncCalendarViaNativeEventKit === "function"
  ) {
    try {
      const res = await syncCalendarViaNativeEventKit(ch.plugin_id || "", true);
      if (res?.ok) return { ok: true, detail: "" };
      const pending = res?.status === "primer_opened";
      return { ok: false, detail: res?.note || (pending ? "等待日历授权" : "系统日历同步未完成") };
    } catch (err) {
      return { ok: false, detail: String((err && err.message) || err || "日历同步失败") };
    }
  }
  if (ch.is_plugin && ch.plugin_id) {
    const actionId = _warehouseResolvePluginSyncAction(ch);
    try {
      const data = await _chFetchJson(`/api/plugins/${encodeURIComponent(ch.plugin_id)}/action/${encodeURIComponent(actionId)}`, { method: "POST" });
      if (!data || data.ok === false) {
        const notes = Array.isArray(data && data.notes) ? data.notes.map(x => String(x || "").trim()).filter(Boolean) : [];
        const detail = notes[0] || String((data && (data.detail || data.stderr)) || "插件同步失败");
        return { ok: false, detail };
      }
      return { ok: true, detail: "" };
    } catch (err) {
      const body = (err && err.body && typeof err.body === "object") ? err.body : null;
      const notes = Array.isArray(body && body.notes) ? body.notes.map(x => String(x || "").trim()).filter(Boolean) : [];
      const detail = notes[0] || String((body && (body.detail || body.stderr)) || _chErrMsg(err, "插件同步失败"));
      return { ok: false, detail };
    }
  }
  if (ch.collector_name) {
    try {
      const data = await _chFetchJson("/api/channels/sync", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(channelSyncOptions(ch.collector_name)),
      });
      const issue = channelSyncIssue(data && data.report);
      return { ok: !issue, detail: issue };
    } catch (err) {
      return { ok: false, detail: _chErrMsg(err, "同步失败") };
    }
  }
  return { ok: false, detail: "该数据源暂不支持手动触发同步" };
}

async function syncAllWarehouseConnectors() {
  showToast("正在同步常规数据源…");
  const sources = (STATE.warehouse && STATE.warehouse.sources) || [];
  const tasks = [];
  sources.forEach(s => {
    if (!s.enabled || s.separate_extension) return;
    const ch = _warehouseResolveChannel(s.source);
    if (!ch || ch.enabled === false || ch.separate_extension || (!ch.is_plugin && !ch.collector_name && ch.source !== "calendar.local")) return;
    tasks.push(_warehouseSyncOne(ch).then(res => ({ source: s.source, label: _whSourceLabel(s), ...res })));
  });
  const results = await Promise.all(tasks);
  await loadWarehouse(true);
  const failed = results.filter(r => !r.ok);
  if (failed.length === 0) {
    showToast(results.length ? "常规数据源同步完成，独立扩展需单独同步" : "没有可同步的常规数据源");
  } else if (failed.length < results.length) {
    showToast(`部分同步完成，${failed.length} 个数据源异常（如 ${failed[0].label}）`);
  } else {
    showToast(`同步未完成：${failed[0].detail || "请检查数据源配置或权限"}`);
  }
}

function _renderWarehouseSkeletonHtml(showSlowNote) {
  const rowWidths = [74, 62, 82, 56, 68, 76];
  const barHeights = [6, 12, 18, 9, 15, 20, 11, 7, 16, 13, 19, 8];
  const skRowsHtml = rowWidths.map((w, rIdx) => {
    const bars = barHeights.map((h, bIdx) => {
      const hh = 5 + ((h + rIdx * 3 + bIdx * 2) % 16);
      return `<span class="rm-sk" style="height:${hh}px;"></span>`;
    }).join("");
    return `
      <div class="wh-sk-row">
        <div class="wh-row-id">
          <span class="rm-sk rm-sk--circle" style="width:7px;height:7px;flex:none;"></span>
          <div class="wh-row-id-txt" style="flex:1;gap:5px;">
            <span class="rm-sk" style="height:12px;width:${w}%;"></span>
            <span class="rm-sk" style="height:9px;width:${Math.max(36, w - 26)}%;"></span>
          </div>
        </div>
        <div class="wh-sk-bars">${bars}</div>
        <div style="display:flex;justify-content:flex-end;"><span class="rm-sk" style="height:12px;width:62px;"></span></div>
        <div class="wh-sk-rate"><span class="rm-sk" style="height:12px;width:30px;"></span></div>
        <div></div>
      </div>`;
  }).join("");

  return `
    <div class="wh-page" aria-busy="true" aria-label="正在加载数据源总览">
      <div class="wh-head">
        <div class="wh-head-l">
          <h1 class="wh-h1">数据源</h1>
          <div style="margin-top:7px;"><span class="rm-sk" style="height:13px;width:270px;max-width:72vw;"></span></div>
        </div>
        <div class="wh-acts">
          <span class="rm-sk rm-sk--pill" style="width:76px;height:28px;"></span>
          <span class="rm-sk rm-sk--pill" style="width:76px;height:28px;"></span>
        </div>
      </div>

      <div class="md-surface-card wh-hero-card wh-skeleton-card">
        <div class="wh-sun-grid">
          <div class="wh-viz-col">
            <div class="wh-viz-box">
              <div class="wh-sk-donut">
                <span class="rm-sk rm-sk--circle wh-sk-donut-outer"></span>
                <div class="wh-sk-donut-hole">
                  <span class="rm-sk" style="height:10px;width:58px;"></span>
                  <span class="rm-sk" style="height:22px;width:82px;"></span>
                  <span class="rm-sk" style="height:10px;width:66px;"></span>
                </div>
              </div>
            </div>
            <div class="wh-viz-controls">
              <span class="rm-sk rm-sk--pill" style="height:12px;width:196px;"></span>
              <span class="rm-sk" style="height:28px;width:154px;border-radius:10px;"></span>
            </div>
            <div class="wh-viz-metrics">
              <div class="wh-vm-cell"><span class="rm-sk" style="height:10px;width:48px;"></span><span class="rm-sk" style="height:15px;width:64px;margin-top:4px;"></span></div>
              <div class="wh-vm-cell"><span class="rm-sk" style="height:10px;width:54px;"></span><span class="rm-sk" style="height:15px;width:72px;margin-top:4px;"></span></div>
              <div class="wh-vm-cell"><span class="rm-sk" style="height:10px;width:54px;"></span><span class="rm-sk" style="height:15px;width:58px;margin-top:4px;"></span></div>
              <div class="wh-vm-cell"><span class="rm-sk" style="height:10px;width:48px;"></span><span class="rm-sk" style="height:15px;width:54px;margin-top:4px;"></span></div>
            </div>
          </div>

          <div class="wh-sun-right">
            <div class="wh-list-hd">
              <span class="rm-sk" style="height:11px;width:48px;"></span>
              <div class="wh-hb-hd">
                <span class="rm-sk" style="height:11px;width:82px;"></span>
                <span class="rm-sk" style="height:16px;width:96px;border-radius:6px;"></span>
              </div>
              <div style="display:flex;justify-content:flex-end;"><span class="rm-sk" style="height:11px;width:54px;"></span></div>
              <div class="wh-list-hd-rate" style="display:flex;justify-content:flex-end;"><span class="rm-sk" style="height:11px;width:32px;"></span></div>
              <div></div>
            </div>
            <div class="wh-rows">${skRowsHtml}</div>
            <div id="whSkStageNote" class="rm-sk-stage-note ${showSlowNote ? "is-visible" : ""}">正在聚合本机索引与近 30 天脉搏…</div>
          </div>
        </div>
      </div>
    </div>`;
}

function renderWarehouse() {
  const el = document.getElementById("tab-warehouse");
  if (!el) return;
  _bindWarehouseEvents(el);

  if (STATE.warehouseError && !STATE.warehouse) {
    el.innerHTML = `
      <div class="wh-page">
        <div class="wh-head">
          <div class="wh-head-l">
            <h1 class="wh-h1">数据源</h1>
            <div class="wh-sub">暂时未能读取本机数据源总览</div>
          </div>
        </div>
        <div class="md-surface-card wh-err-card" role="alert">
          <div class="wh-err-title">数据源加载未完成</div>
          <div class="wh-err-sub">本地服务短暂繁忙或连接中断，请点击下方重试恢复视图。</div>
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" style="margin-top:10px;" data-wh-action="retry">重新加载</button>
        </div>
      </div>`;
    return;
  }
  const wh = STATE.warehouse;
  if (!wh) {
    el.innerHTML = _renderWarehouseSkeletonHtml(_whSlowVisible);
    return;
  }

  const isDark = _whIsDarkTheme();
  const cols = _whPalette();
  const seam = isDark ? "#1E1F20" : "#FFFFFF";
  const guide = isDark ? "rgba(255,255,255,0.055)" : "rgba(0,0,0,0.05)";
  const warnCol = isDark ? "#F6C873" : "#9A5B13";
  const sources = wh.sources || [];
  const scaleMode = STATE.warehouseScaleMode === "linear" ? "linear" : "balanced";
  const totalEvents = Number(wh.total_events || 0);
  const effEvents = Number(wh.effective_events || 0);
  const totalChars = Number(wh.total_chars || 0);
  const overallRate = Math.round(Number(wh.effective_rate || 0) * 100);
  const booksText = _whFormatBooks(totalChars);
  const streakDays = Number(wh.streak_days || 0);
  const weekNew = Number(wh.week_new_events || 0);
  const distilledMemories = Number(wh.distilled_memories || 0);

  // Build refined 2-ring monochrome Sunburst SVG for sources that have at least 1 event
  const activeRingSources = sources.filter(s => s.total > 0);
  const cx = 144, cy = 144;
  const guidesHtml = [84, 107, 134].map((r, i) =>
    `<circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${guide}" stroke-width="1" stroke-dasharray="${i === 2 ? "2 3" : "none"}" />`
  ).join("");

  _whArcMeta = [];
  let petalsHtml = "";
  if (activeRingSources.length > 0 && totalEvents > 0) {
    const weights = activeRingSources.map(s =>
      scaleMode === "balanced" ? Math.pow(Math.max(1, s.total), 0.34) : Math.max(s.total, totalEvents * 0.008)
    );
    const sumW = weights.reduce((a, b) => a + b, 0) || 1;
    let ang = -8;
    activeRingSources.forEach((s, idx) => {
      const srcIdx = sources.indexOf(s);
      const col = cols[srcIdx % cols.length];
      const span = (weights[idx] / sumW) * 360;
      const a0 = ang;
      const a1 = ang + span;
      const rate = s.total > 0 ? (s.effective / s.total) : 0;
      const effSpan = span * rate;
      const lbl = _whSourceLabel(s);

      // Ring 1 (Inner): Total Ingested (refined 20px band)
      const idxInner = _whArcMeta.length;
      _whArcMeta.push({
        k: `${lbl} · 总入仓`,
        v: `${_whFmtCount(s.total)} 条`,
        s: `有效 ${_whFmtCount(s.effective)} 条（${Math.round(rate * 100)}%）`,
      });
      petalsHtml += `<path class="wh-petal" data-sid="${esc(s.source)}" data-idx="${idxInner}" d="${_whRingArc(cx, cy, 84, 104, a0, a1)}" fill="${col}" fill-opacity="0.72" stroke="${seam}" stroke-width="2" stroke-linejoin="round" />`;

      // Ring 2A (Outer Solid): Effective Context (refined 18px band)
      if (effSpan > 0.4) {
        const idxEff = _whArcMeta.length;
        _whArcMeta.push({
          k: `${lbl} · 有效 Context`,
          v: `${_whFmtCount(s.effective)} 条`,
          s: `有效率 ${Math.round(rate * 100)}% · AI 可直接召回`,
        });
        petalsHtml += `<path class="wh-petal" data-sid="${esc(s.source)}" data-idx="${idxEff}" d="${_whRingArc(cx, cy, 110, 128, a0, a0 + effSpan)}" fill="${col}" fill-opacity="0.96" stroke="${seam}" stroke-width="2" stroke-linejoin="round" />`;
      }

      // Ring 2B (Outer Faint): Filtered / Expired / Short Noise (stepped 12px band)
      if (span - effSpan > 0.4) {
        const filtered = Math.max(0, s.total - s.effective);
        const reasons = [];
        if (s.local_only > 0) reasons.push(`旧版受限记录 ${_whFmtCount(s.local_only)}`);
        if (s.expired > 0) reasons.push(`已过期 ${_whFmtCount(s.expired)}`);
        if (s.filtered_short > 0) reasons.push(`短噪音 ${_whFmtCount(s.filtered_short)}`);
        const idxFlt = _whArcMeta.length;
        _whArcMeta.push({
          k: `${lbl} · 已过滤`,
          v: `${_whFmtCount(filtered)} 条`,
          s: reasons.length ? reasons.join(" · ") : "未进入 AI 有效召回池",
          isFiltered: true,
        });
        petalsHtml += `<path class="wh-petal" data-sid="${esc(s.source)}" data-idx="${idxFlt}" d="${_whRingArc(cx, cy, 110, 122, a0 + effSpan, a1)}" fill="${col}" fill-opacity="0.20" stroke="${seam}" stroke-width="2" stroke-linejoin="round" />`;
      }
      ang = a1;
    });
  } else {
    petalsHtml = `<circle cx="${cx}" cy="${cy}" r="106" fill="none" stroke="${guide}" stroke-width="20" />`;
  }

  const warnSources = sources.filter(s => s.health_state === "warn");
  const warnBannerHtml = warnSources.length ? `
    <div class="wh-warn-bar" role="status">
      <span class="wh-warn-txt"><strong>${esc(_whSourceLabel(warnSources[0]))}</strong> · ${esc(_whHumanizeAlert(warnSources[0]))}</span>
      <button type="button" data-wh-action="open-config" data-source="${esc(warnSources[0].source)}">查看处理 →</button>
    </div>
  ` : "";

  const activeWin = (STATE.warehouseWindow === "24h" || STATE.warehouseWindow === "7d" || STATE.warehouseWindow === "30d")
    ? STATE.warehouseWindow
    : (wh.recommended_window === "24h" || wh.recommended_window === "7d" || wh.recommended_window === "30d"
        ? wh.recommended_window
        : "30d");
  const winLabelMap = { "24h": "近 24 小时脉搏", "7d": "近 7 天脉搏", "30d": "近 30 天脉搏" };
  const winLabel = winLabelMap[activeWin] || "活跃脉搏";

  const unifiedRowsHtml = sources.map((s, idx) => {
    const col = cols[idx % cols.length];
    const rate = s.total > 0 ? Math.round(Number(s.effective_rate || 0) * 100) : 0;
    const sLabel = _whSourceLabel(s);
    const slots = (s.heartbeats && Array.isArray(s.heartbeats[activeWin]) && s.heartbeats[activeWin].length)
      ? s.heartbeats[activeWin]
      : (s.days_30 || []).map(d => ({ key: d.date, label: String(d.date || "").slice(5), count: d.count, level: d.level }));
    const maxSlotCnt = Math.max(1, ...slots.map(d => Number(d.count || 0)));
    const barsHtml = slots.map(d => {
      const cnt = Number(d.count || 0);
      const lvl = Number(d.level || 0);
      let hPx = 3;
      let bg = "";
      let op = "";
      let pillCls = "wh-bar-pill is-idle";
      if (lvl === 3) {
        hPx = 10;
        bg = warnCol;
        op = "0.95";
        pillCls = "wh-bar-pill is-warn";
      } else if (cnt > 0) {
        const norm = maxSlotCnt <= 1 ? 0.68 : (Math.log1p(cnt) / Math.log1p(maxSlotCnt));
        hPx = Math.round(6 + norm * 16);
        bg = col;
        op = (0.52 + norm * 0.46).toFixed(2);
        pillCls = "wh-bar-pill is-active";
      }
      const st = `height:${hPx}px;${bg ? `background:${bg};opacity:${op};` : ""}`;
      const sLbl = d.label || d.key || "";
      return `<span class="wh-bar" data-sname="${esc(sLabel)}" data-label="${esc(sLbl)}" data-cnt="${cnt}" data-lvl="${lvl}"><span class="${pillCls}" style="${st}"></span></span>`;
    }).join("");
    const isLive = s.health_state === "live";
    const stCls = s.health_state === "warn"
      ? "wh-row-st warn"
      : (s.health_state === "paused" ? "wh-row-st paused" : (isLive ? "wh-row-st live" : "wh-row-st"));
    const rateCls = rate < 30 ? "wh-row-rate low" : "wh-row-rate";
    const metaExtra = s.im_summary && Number(s.im_summary.total_sessions || 0) > 0
      ? ` · ${fmtNum(s.im_summary.total_sessions)} 个会话`
      : "";
    return `
      <div class="wh-row" data-sid="${esc(s.source)}" role="button" tabindex="0" aria-label="配置 ${esc(sLabel)}">
        <div class="wh-row-id">
          <span class="wh-sw-dot" style="background:${col};"></span>
          <div class="wh-row-id-txt">
            <div class="wh-row-name">${esc(sLabel)}</div>
            <div class="${stCls}">${isLive ? `<span class="wh-live-dot" aria-hidden="true"></span>` : ""}<span>${esc(s.health_label || "就绪")}${esc(metaExtra)}</span></div>
          </div>
        </div>
        <div class="wh-bars" aria-label="${esc(sLabel)} ${esc(winLabel)}">${barsHtml}</div>
        <div class="wh-row-nums">
          <span class="wh-rn-eff">${esc(_whFmtCount(s.effective))}</span>
          <span class="wh-rn-sep">/</span>
          <span class="wh-rn-tot">${esc(_whFmtCount(s.total))}</span>
        </div>
        <div class="${rateCls}">${s.total > 0 ? `${rate}%` : "—"}</div>
        <span class="wh-row-chev" aria-hidden="true">›</span>
      </div>`;
  }).join("");

  // Decluttered single-line editorial subtitle (integer books, calm cadence)
  const subParts = [];
  subParts.push(`本机沉淀 ${esc(_whFmtChars(totalChars))}${booksText ? `（${esc(booksText)}）` : ""}`);
  if (streakDays > 0) subParts.push(`连续 ${esc(String(streakDays))} 天`);

  const revalBadgeHtml = STATE.warehouseRevalidating
    ? `<span class="wh-revalidating-badge" aria-live="polite"><span class="wh-revalidating-dot" aria-hidden="true"></span>同步中</span>`
    : "";

  const html = `
    <div class="wh-page">
      <div class="wh-head">
        <div class="wh-head-l">
          <div class="wh-title-row">
            <h1 class="wh-h1">数据源</h1>
            ${revalBadgeHtml}
          </div>
          <div class="wh-sub">${subParts.join(" · ")}</div>
        </div>
        <div class="wh-acts">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-wh-action="capture-health" aria-controls="tab-capture-health">采集健康</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-action="open-chat-import">导入聊天记录</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-action="open-plugins">连接数据源</button>
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-wh-action="sync-all">全部同步</button>
        </div>
      </div>
      <aside class="ch-agent-strip" aria-label="采集与使用">
        ${_channelAgentNotice()}
        <button type="button" class="md-btn md-btn--text md-btn--compact" data-wh-action="open-local-agents">管理本机 Agent</button>
      </aside>
      <div class="md-surface-card wh-hero-card ${_whHydratedFromSkeleton ? "is-hydrated" : ""}">
        <div class="wh-sun-grid">
          <div class="wh-viz-col">
            <div class="wh-viz-box">
              <svg viewBox="0 0 288 288" id="whSunburstSvg" aria-label="数据源双环旭日图">${guidesHtml}${petalsHtml}</svg>
              <div class="wh-orb">
                <div class="wh-orb-k" id="whOrbK">有效 Context</div>
                <div class="wh-orb-v" id="whOrbV">${esc(_whFmtCount(effEvents))} 条</div>
                <div class="wh-orb-s ${totalEvents > 0 ? "is-ok" : ""}" id="whOrbS">${totalEvents > 0 ? `有效率 ${overallRate}%` : "等待采集"}</div>
              </div>
            </div>

            <div class="wh-viz-controls">
              <div class="wh-ring-key">
                <span class="wh-rk-item"><span class="wh-rk-bar" style="background:${cols[0]};"></span>内环 总入仓</span>
                <span class="wh-rk-item"><span class="wh-rk-bar eff" style="background:${cols[0]};"></span>外环 有效</span>
                <span class="wh-rk-item"><span class="wh-rk-bar flt" style="background:${cols[0]};"></span>浅色 已过滤</span>
              </div>
              <div class="md-seg wh-scale-seg" role="tablist" aria-label="旭日图比例视角">
                <button type="button" class="md-seg-btn ${scaleMode === "balanced" ? "on" : ""}" data-wh-action="set-scale" data-scale="balanced">均衡视角</button>
                <button type="button" class="md-seg-btn ${scaleMode === "linear" ? "on" : ""}" data-wh-action="set-scale" data-scale="linear">严格占比</button>
              </div>
            </div>

            <div class="wh-viz-metrics" aria-label="核心沉淀指标">
              <div class="wh-vm-cell">
                <span class="wh-vm-k">近 7 天新增</span>
                <span class="wh-vm-v ${weekNew > 0 ? "is-ok" : ""}">${weekNew > 0 ? `+${esc(_whFmtCount(weekNew))} 条` : "0 条"}</span>
              </div>
              <div class="wh-vm-cell">
                <span class="wh-vm-k">已提炼记忆</span>
                <span class="wh-vm-v">${esc(distilledMemories.toLocaleString())} 条</span>
              </div>
              <div class="wh-vm-cell">
                <span class="wh-vm-k">总入仓条目</span>
                <span class="wh-vm-v">${esc(_whFmtCount(totalEvents))} 条</span>
              </div>
              <div class="wh-vm-cell">
                <span class="wh-vm-k">活跃数据源</span>
                <span class="wh-vm-v">${activeRingSources.length} / ${sources.length}</span>
              </div>
            </div>
          </div>

          <div class="wh-sun-right">
            <div class="wh-list-hd">
              <span>数据源</span>
              <div class="wh-hb-hd">
                <span class="wh-hb-tip" id="whHbTip" data-default-label="${esc(winLabel)}">${esc(winLabel)}</span>
                <div class="wh-win-tabs" role="tablist" aria-label="心跳时段">
                  <button type="button" class="wh-win-btn ${activeWin === "24h" ? "on" : ""}" data-wh-action="set-win" data-win="24h">24h</button>
                  <button type="button" class="wh-win-btn ${activeWin === "7d" ? "on" : ""}" data-wh-action="set-win" data-win="7d">7天</button>
                  <button type="button" class="wh-win-btn ${activeWin === "30d" ? "on" : ""}" data-wh-action="set-win" data-win="30d">30天</button>
                </div>
              </div>
              <span class="wh-list-hd-num">有效 / 总计</span>
              <span class="wh-list-hd-rate">有效率</span>
              <span aria-hidden="true"></span>
            </div>
            <div class="wh-rows">${unifiedRowsHtml}</div>
            ${warnBannerHtml}
            <div class="wh-foot-hint">悬停圆环或脉搏查看明细 · 点击任一数据源管理采集开关与排除规则</div>
          </div>
        </div>
      </div>
    </div>`;

  patchInnerHtmlPreservingState(el, html);
}

// ---- Lightweight Connector Config Modal (Normal Mode — Zero Raw Content / Zero Raw Text) ----
function _bindWarehouseConfigEvents() {
  const modal = document.getElementById("whConfigModal");
  if (!modal || modal.dataset.whCfgBound === "1") return;
  modal.dataset.whCfgBound = "1";
  document.addEventListener("keydown", ev => {
    if (ev.key !== "Tab" || ev.defaultPrevented || ev.altKey || ev.metaKey || ev.ctrlKey ||
        modal.classList.contains("hidden")) return;
    // Saving can replace the focused field. Re-enter the dialog on the next
    // Tab, without taking keyboard control from a permission dialog above it.
    if (!modal.contains(document.activeElement) && (document.activeElement !== document.body ||
        document.querySelector(".modal-bg:not(.hidden):not(#whConfigModal)"))) return;
    const controls = Array.from(modal.querySelectorAll('button, input, textarea, select, summary, a[href], [tabindex]'))
      .filter(node => node.tabIndex >= 0 && !node.matches(':disabled, [hidden], [hidden] *, .hidden, .hidden *, input[type="hidden"]')
        && (!node.closest("details:not([open])") || node.matches("details:not([open]) > summary")));
    const first = controls[0], last = controls.at(-1);
    if (document.activeElement === document.body || (ev.shiftKey ? document.activeElement === first : document.activeElement === last)) {
      ev.preventDefault();
      (ev.shiftKey ? last : first)?.focus();
    }
  });
  let whImComposing = false;
  modal.addEventListener("compositionstart", (ev) => {
    if (ev.target instanceof Element && ev.target.id === "whImSearchInput") whImComposing = true;
  });
  modal.addEventListener("compositionend", (ev) => {
    if (ev.target instanceof Element && ev.target.id === "whImSearchInput") {
      whImComposing = false;
      STATE.warehouseImSearch = ev.target.value || "";
      _renderWarehouseConfigModal();
    }
  });
  modal.addEventListener("click", async (ev) => {
    if (ev.target === modal) {
      closeWarehouseConfig();
      return;
    }
    const btn = ev.target instanceof Element ? ev.target.closest("[data-wh-cfg-action]") : null;
    if (!btn || !modal.contains(btn)) return;
    const act = btn.dataset.whCfgAction;
    const src = STATE.warehouseConfigSource || btn.dataset.source || "";
    if (act === "close") {
      closeWarehouseConfig();
    } else if (act === "toggle-builtin") {
      const nextEnabled = btn.dataset.next === "1";
      try {
        await _chFetchJson("/api/channels/builtin-modules", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ source: src, enabled: nextEnabled }),
        });
      } catch (err) {
        showToast(`切换失败：${_chErrMsg(err, "切换失败")}`);
        return;
      }
      showToast(nextEnabled ? "模块已开放，请核对采集范围与权限。" : "模块已关闭，已有记录保留。");
      await loadWarehouse(true);
    } else if (act === "toggle-plugin") {
      const pid = btn.dataset.pluginId || "";
      const nextEnabled = btn.dataset.next === "1";
      if (!pid) return;
      try {
        await _chFetchJson(`/api/plugins/${encodeURIComponent(pid)}/enable`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(nextEnabled && btn.dataset.resumeCapture === "1" ? { enabled: true, resume_capture: true } : { enabled: nextEnabled }),
        });
      } catch (err) {
        showToast(`切换失败：${_chErrMsg(err, "切换失败")}`);
        return;
      }
      showToast(nextEnabled ? "已启用该连接器" : "已暂停该连接器");
      await loadWarehouse(true);
    } else if (act === "sync-one") {
      const ch = _warehouseResolveChannel(src);
      const res = await _warehouseSyncOne(ch);
      await loadWarehouse(true);
      showToast(res.ok ? "同步完成" : `同步失败：${res.detail || "请检查连接器配置或权限"}`);
    } else if (act === "toggle-im-session" || act === "exclude-im-name") {
      const input = modal.querySelector("#whImExcludeName");
      const sid = act === "exclude-im-name" ? (input?.value || "").trim() : btn.dataset.sessionId;
      const excluded = btn.dataset.next !== "1";
      if (!sid) { input?.focus(); showToast("请填写会话完整名称或编号"); return; }
      btn.disabled = true;
      try {
        await _chFetchJson("/api/channels/chat/exclusion", {
          maxRetries: 0, method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ session_id: sid, excluded, source: src }),
        });
        if (act === "exclude-im-name" && input) input.value = "";
        showToast(excluded ? "已添加排除规则，后续不再采集" : "已移除排除规则，旧版受限记录仍受保护");
        await loadChannels();
        await loadWarehouse(true);
        if (STATE.warehouseConfigSource === src) _renderWarehouseConfigModal();
      } catch (error) {
        showToast("更新采集范围失败，" + String(error.message || error));
      } finally {
        if (btn.isConnected) btn.disabled = false;
      }
    } else if (act.startsWith("asr-")) {
      btn.disabled = true;
      await _voiceModelRequest(act.slice(4));
    } else if (act === "voice-import") {
      const inp = modal.querySelector("#whVoiceUploadInput");
      if (inp) inp.click();
    } else if (act === "reveal-path") {
      const target = btn.dataset.target || "audio_icloud";
      if (typeof revealChannelPath === "function") await revealChannelPath(target);
    } else if (act.startsWith("browser-")) {
      await _browserPanelAction(btn, act);
    } else if (act === "voice-toggle-auto-download") {
      await _saveVoiceICloudPolicy({ auto_download_recent: btn.dataset.next === "1" });
    } else if (act === "voice-toggle-auto-evict") {
      await _saveVoiceICloudPolicy({ auto_evict_after_ingest: btn.dataset.next === "1" });
    } else if (act === "voice-backfill-recent") {
      await _controlVoiceICloudBackfill("start_recent");
    } else if (act === "voice-backfill-historical") {
      await _controlVoiceICloudBackfill("start_historical_batch");
    } else if (act === "voice-backfill-pause") {
      await _controlVoiceICloudBackfill("pause");
    } else if (act === "voice-backfill-cancel") {
      await _controlVoiceICloudBackfill("cancel");
    } else if (act === "open-perm") {
      const permKey = btn.dataset.perm || "calendar";
      if (src !== "browser") closeWarehouseConfig();
      if (typeof openPermissionPrimer === "function") openPermissionPrimer(permKey);
    } else if (act === "save-plugin-cfg") {
      const pid = btn.dataset.pluginId || "";
      if (await _saveConnectorFields(modal, pid)) {
        showToast("已保存同步配置");
        await loadWarehouse(true);
      }
    }
  });
  modal.addEventListener("input", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "whImSearchInput") {
      if (ev.isComposing || whImComposing) return;
      STATE.warehouseImSearch = t.value || "";
      _renderWarehouseConfigModal();
    }
  });
  modal.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (t.id === "whVoiceUploadInput" && typeof uploadVoiceFile === "function") {
      uploadVoiceFile(t).then(() => loadWarehouse(true));
    } else if (t.dataset && t.dataset.whVoicePolicy === "recent_window_days") {
      const days = Number(t.value);
      if (Number.isFinite(days) && days >= 1 && days <= 30) {
        _saveVoiceICloudPolicy({ recent_window_days: Math.round(days) });
      }
    } else if (t.dataset && t.dataset.whVoicePolicy === "keep_local_days") {
      const days = Number(t.value);
      if (Number.isFinite(days) && days >= 0 && days <= 365) {
        _saveVoiceICloudPolicy({ keep_local_days: Math.round(days) });
      }
    }
  });
}

const _WH_VOICE_BACKFILL_POLL_MAX_MS = 10 * 60 * 1000;
let _whVoiceBackfillTimer = null;
let _whVoiceBackfillPollGen = 0;
let _whVoiceBackfillPollStartedAt = 0;
let _whVoiceBackfillPollInFlight = false;
let _whVoiceBackfillPollVisHandler = null;

function _stopVoiceBackfillPoll() {
  ++_whVoiceBackfillPollGen;
  if (_whVoiceBackfillTimer) {
    clearTimeout(_whVoiceBackfillTimer);
    _whVoiceBackfillTimer = null;
  }
  if (_whVoiceBackfillPollVisHandler && typeof document !== "undefined" && typeof document.removeEventListener === "function") {
    document.removeEventListener("visibilitychange", _whVoiceBackfillPollVisHandler);
    _whVoiceBackfillPollVisHandler = null;
  }
  _whVoiceBackfillPollStartedAt = 0;
  _whVoiceBackfillPollInFlight = false;
}

function _scheduleVoiceBackfillPoll(continueGen) {
  let gen = continueGen;
  if (gen === undefined) {
    _stopVoiceBackfillPoll();
    if (STATE.warehouseConfigSource !== "voice") return;
    const bf = STATE.voiceBackfill;
    if (!bf || !bf.running) return;
    gen = ++_whVoiceBackfillPollGen;
    _whVoiceBackfillPollStartedAt = Date.now();
  } else {
    if (gen !== _whVoiceBackfillPollGen) return;
    if (STATE.warehouseConfigSource !== "voice") {
      _stopVoiceBackfillPoll();
      return;
    }
    const bf = STATE.voiceBackfill;
    if (!bf || !bf.running) {
      _stopVoiceBackfillPoll();
      return;
    }
  }
  if (_whVoiceBackfillPollStartedAt && (Date.now() - _whVoiceBackfillPollStartedAt) >= _WH_VOICE_BACKFILL_POLL_MAX_MS) {
    _stopVoiceBackfillPoll();
    return;
  }
  if (!_whVoiceBackfillPollVisHandler && typeof document !== "undefined" && typeof document.addEventListener === "function") {
    const activeGen = gen;
    _whVoiceBackfillPollVisHandler = () => {
      if (activeGen !== _whVoiceBackfillPollGen) return;
      if (!document.hidden && !_whVoiceBackfillTimer && !_whVoiceBackfillPollInFlight) {
        _scheduleVoiceBackfillPoll(activeGen);
      }
    };
    document.addEventListener("visibilitychange", _whVoiceBackfillPollVisHandler);
  }
  if (typeof document !== "undefined" && document.hidden) {
    return;
  }
  if (_whVoiceBackfillTimer) {
    clearTimeout(_whVoiceBackfillTimer);
    _whVoiceBackfillTimer = null;
  }
  _whVoiceBackfillTimer = setTimeout(async () => {
    _whVoiceBackfillTimer = null;
    if (gen !== _whVoiceBackfillPollGen || STATE.warehouseConfigSource !== "voice") return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (_whVoiceBackfillPollStartedAt && (Date.now() - _whVoiceBackfillPollStartedAt) >= _WH_VOICE_BACKFILL_POLL_MAX_MS) {
      _stopVoiceBackfillPoll();
      return;
    }
    if (_whVoiceBackfillPollInFlight) return;
    _whVoiceBackfillPollInFlight = true;
    try {
      const data = await _chFetchJson("/api/channels/voice/icloud-backfill");
      if (gen !== _whVoiceBackfillPollGen || STATE.warehouseConfigSource !== "voice") return;
      if (data && typeof data === "object") {
        STATE.voiceBackfill = data;
        if (STATE.warehouseConfigSource === "voice") _renderWarehouseConfigModal();
        if (data.running) {
          _scheduleVoiceBackfillPoll(gen);
        } else {
          _stopVoiceBackfillPoll();
          await _refreshVoiceICloudModalData();
          await loadWarehouse(true);
        }
      }
    } catch (_err) {
      // Ignore transient poll errors; next manual action or modal reopen will refresh.
    } finally {
      if (gen === _whVoiceBackfillPollGen) {
        _whVoiceBackfillPollInFlight = false;
      }
    }
  }, 1800);
}

let _voicePolicyReadSeq = 0;

async function _refreshVoiceICloudModalData() {
  const seq = ++_voicePolicyReadSeq;
  try {
    const data = await _chFetchJson("/api/channels/voice/icloud-policy");
    if (seq !== _voicePolicyReadSeq || !data || typeof data !== "object") return;
    if (data.voice_icloud && typeof data.voice_icloud === "object") {
      STATE.voiceICloud = { ...(data.policy || {}), ...data.voice_icloud };
    } else if (data.policy && typeof data.policy === "object") {
      STATE.voiceICloud = { ...(STATE.voiceICloud || {}), ...data.policy };
    }
    if (data.backfill && typeof data.backfill === "object") {
      STATE.voiceBackfill = data.backfill;
    }
    if (STATE.warehouseConfigSource === "voice") {
      _renderWarehouseConfigModal();
      if (STATE.voiceBackfill && STATE.voiceBackfill.running) {
        _scheduleVoiceBackfillPoll();
      }
    }
  } catch (_err) {
    // Fallback gracefully to embedded warehouse / doctor summary.
  }
}

async function _saveVoiceICloudPolicy(patch) {
  try {
    const data = await _chFetchJson("/api/channels/voice/icloud-policy", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(patch || {}),
    });
    ++_voicePolicyReadSeq;
    if (data.voice_icloud && typeof data.voice_icloud === "object") {
      STATE.voiceICloud = { ...(data.policy || {}), ...data.voice_icloud };
    } else if (data.policy && typeof data.policy === "object") {
      STATE.voiceICloud = { ...(STATE.voiceICloud || {}), ...data.policy };
    }
    if (data.backfill && typeof data.backfill === "object") {
      STATE.voiceBackfill = data.backfill;
    }
    showToast("已保存 iCloud 录音同步策略");
    if (STATE.warehouseConfigSource === "voice") _renderWarehouseConfigModal();
    await loadWarehouse(true);
  } catch (err) {
    showToast(`保存失败：${_chErrMsg(err, "保存失败")}`);
  }
}

async function _controlVoiceICloudBackfill(action, extra) {
  try {
    const data = await _chFetchJson("/api/channels/voice/icloud-backfill", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ action, ...(extra || {}) }),
    });
    STATE.voiceBackfill = data;
    if (action === "start_recent") {
      const days = Number(((STATE.voiceICloud || {}).recent_window_days) || 7);
      showToast(data.already_running ? "同步任务正在后台运行" : `已开始同步最近 ${days} 天录音`);
    } else if (action === "start_historical_batch") {
      showToast(data.already_running ? "回填任务正在后台运行" : "已启动历史录音分批回填");
    } else if (action === "pause") {
      _stopVoiceBackfillPoll();
      showToast("已暂停历史录音回填");
    } else if (action === "cancel") {
      _stopVoiceBackfillPoll();
      showToast("已取消回填任务");
    }
    if (STATE.warehouseConfigSource === "voice") _renderWarehouseConfigModal();
    if (data.running) {
      _scheduleVoiceBackfillPoll();
    } else {
      await loadWarehouse(true);
    }
  } catch (err) {
    showToast(`操作失败：${String((err && err.message) || err)}`);
  }
}

function _resolveVoiceICloudState(ws) {
  const embedded = (ws && ws.voice_icloud)
    || (STATE.warehouse && STATE.warehouse.voice_icloud)
    || null;
  const live = STATE.voiceICloud || null;
  const docs = (STATE.channels && STATE.channels.doctors) || {};
  const clouds = ((docs.audio && docs.audio.icloud_recordings) || []).filter(Boolean);
  const docMetaLocal = clouds.reduce((n, c) => n + Number(c.metadata_local || 0), 0);
  const docMetaPending = clouds.reduce((n, c) => n + Number(c.metadata_pending_download || 0), 0);
  const docAudioLocal = clouds.reduce((n, c) => n + Number(c.audio_local || 0), 0);
  const docAudioPending = clouds.reduce((n, c) => n + Number(c.audio_pending_download || 0), 0);
  const docRecentPending = clouds.reduce((n, c) => n + Number(c.recent_pending_download || 0), 0);
  const docHistPending = clouds.reduce((n, c) => n + Number(c.historical_pending_download || 0), 0);
  const hasDocBreakdown = clouds.some(c => ("recent_pending_download" in c) || ("historical_pending_download" in c));

  const base = live || embedded || {
    has_icloud_dir: clouds.length > 0,
    metadata_local: docMetaLocal,
    metadata_pending_download: docMetaPending,
    audio_local: docAudioLocal,
    audio_pending_download: docAudioPending,
    recent_pending_download: hasDocBreakdown ? docRecentPending : Math.max(docMetaPending, docAudioPending),
    historical_pending_download: hasDocBreakdown ? docHistPending : 0,
    pending_count: hasDocBreakdown
      ? Math.max(docRecentPending + docHistPending, docMetaPending, docAudioPending)
      : Math.max(docMetaPending, docAudioPending),
    recent_window_days: 7,
    auto_download_recent: true,
    auto_evict_after_ingest: false,
    keep_local_days: 3,
  };
  const backfill = STATE.voiceBackfill || (base && base.backfill) || {
    running: false,
    paused: false,
    mode: "idle",
    processed: 0,
    requested: 0,
    remaining_historical: Number(base.historical_pending_download || 0),
    remaining_recent: Number(base.recent_pending_download || 0),
    last_error: "",
  };
  return {
    has_icloud_dir: Boolean(base.has_icloud_dir),
    metadata_local: Number(base.metadata_local || 0),
    metadata_pending_download: Number(base.metadata_pending_download || 0),
    audio_local: Number(base.audio_local || 0),
    audio_pending_download: Number(base.audio_pending_download || 0),
    recent_pending_download: Number(base.recent_pending_download || 0),
    historical_pending_download: Number(base.historical_pending_download || 0),
    pending_count: Number(base.pending_count || Math.max(Number(base.metadata_pending_download || 0), Number(base.audio_pending_download || 0))),
    recent_window_days: Math.max(1, Math.min(30, Number(base.recent_window_days || 7))),
    auto_download_recent: base.auto_download_recent !== false,
    auto_evict_after_ingest: Boolean(base.auto_evict_after_ingest),
    keep_local_days: Math.max(0, Math.min(365, Number(base.keep_local_days ?? 3))),
    backfill,
  };
}

function _browserWarehousePanel(prefix = "whBr") {
  const doc = STATE.channels?.doctors?.browser || {};
  const profiles = Array.isArray(doc.profiles) ? doc.profiles : [];
  const readable = profiles.filter(p => p.readable).length;
  const permission = doc.pending_permission || profiles.some(p =>
    !p.readable && /permission|not permitted|access denied|权限|拒绝/i.test(p.error || ""));
  const warehouse = prefix === "whBr";
  const action = warehouse ? "data-wh-cfg-action" : "data-ch-action";
  return `<div class="wh-browser" id="${warehouse ? "whBrowser" : "brBrowser"}" data-prefix="${prefix}">
    <section class="wh-cfg-sec">
      <div class="wh-cfg-sec-hd">
        <span>Read for Agent 扩展</span>
        <button type="button" class="wh-br-check md-btn md-btn--outlined md-btn--compact" ${action}="browser-check">重新检测</button>
      </div>
      <div id="${prefix}Status" role="status">正在检测扩展…</div>
      <div class="settings-row-s">桌面配套版按设置采集。手动连接的本机助手可检索符合条件的新记录，包括阅读进度、信息流互动和 Note。使用云模型时，服务商可能收到检索片段。</div>
      <details id="${prefix}Setup"><summary>安装与连接步骤</summary>
        <div class="setup-steps">
          <div class="setup-step">
            <span class="setup-step-num">1</span>
            <div class="setup-step-body">准备桌面配套版<div id="${prefix}Dist"></div></div>
          </div>
          <div class="setup-step">
            <span class="setup-step-num">2</span>
            <div class="setup-step-body">打开 <code>chrome://extensions</code>，开启开发者模式。
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" ${action}="browser-copy-page">复制地址</button>
            </div>
          </div>
          <div class="setup-step">
            <span class="setup-step-num">3</span>
            <div class="setup-step-body">点「加载已解压的扩展程序」，选中含 <code>manifest.json</code> 的目录（脚本安装的 <code>dist</code> 或 ZIP 解压目录），再回到这里重新检测。无痕窗口不采集。</div>
          </div>
        </div>
        <p>默认设置下，符合条件的文章在前台满 10 秒尝试保存片段，满 30 秒尝试补全正文。详细页面活动需单独开启。</p>
        <p>新剪藏或 Note 可在原扩展的提示中撤销，无需配对。旧记录或重装前的记录请回到「浏览器」列表删除。</p>
        <p>桌面配套版的关联侧边栏默认关闭。如需使用，在扩展「设置 → Vault 自动填表」绑定，再到「更多采集选项」打开「显示关联侧边栏」。连接本机助手无需开启侧边栏。</p>
      </details>
    </section>
    <section id="${prefix}Policy" class="wh-cfg-sec">
      ${warehouse ? "" : _browserPolicyFields(prefix, null)}
    </section>
    <section class="wh-cfg-sec">
      <div class="wh-cfg-sec-hd">
        ${profiles.length ? `<details class="wh-br-profiles">
          <summary>本机历史档案 · ${readable} / ${profiles.length} 可读</summary>
          ${profiles.map(p => `<div class="wh-br-row">
            <span>${esc(p.browser)} · ${esc(p.profile)}${p.bookmarks_available ? " · 含书签" : ""}</span>
            <span class="chip ${p.readable ? "ok" : "amber"}">${p.readable ? "可读" : "不可读"}</span>
          </div>`).join("")}
        </details>` : (doc.pending_permission ? "正在等待系统授权。" : "暂未发现本机历史档案。")}
        ${permission ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact"
          ${warehouse ? 'data-wh-cfg-action="open-perm" data-perm="fullDiskAccess"' : 'data-ch-action="open-perm-primer" data-pane="fullDiskAccess"'}>检查磁盘权限</button>` : ""}
      </div>
    </section>
  </div>`;
}

function _browserPolicyFields(prefix, config) {
  const action = prefix === "whBr" ? "data-wh-cfg-action" : "data-ch-action";
  return `<fieldset ${config ? "" : "disabled"}>
    <legend>采集范围与历史同步</legend>
    <div class="wh-br-domains">
      <label>排除域名
        <input type="text" id="${prefix}Blocked" spellcheck="false" autocomplete="off" value="${esc([...new Set([...(config?.blocked_domains || []), ...(config?.local_only_domains || [])])].join(", "))}">
      </label>
    </div>
    <div class="settings-row-s">用逗号分隔。排除后不再采集这些域名及子域名，已采集的记录可以单独撤回。</div>
    <div class="wh-br-options">
      <label><input type="checkbox" id="${prefix}SyncBm" ${config?.sync_bookmarks ? "checked" : ""}>同步书签</label>
      <label><input type="checkbox" id="${prefix}SyncSearch" ${config?.sync_search_queries ? "checked" : ""}>同步搜索词</label>
      <label>历史访问最短时长 <input type="number" id="${prefix}MinDwell" min="0" max="600000" step="1" required value="${esc(String(config?.min_dwell_ms ?? ""))}"> 毫秒</label>
    </div>
    <div class="settings-row-s">填 0 保留短访问。时长未知或累计访问至少 3 次不受限。扩展计时单独设置。</div>
    <div class="wh-br-row">
      <span class="wh-br-result" id="${prefix}Result" role="status"></span>
      <button type="button" class="md-btn md-btn--filled md-btn--compact" ${action}="browser-save">保存规则</button>
    </div>
  </fieldset>
  <button hidden type="button" class="wh-br-reload md-btn md-btn--outlined md-btn--compact" ${action}="browser-reload">放弃草稿并重载</button>`;
}

function _applyBrowserPolicy(panel, data) {
  const prefix = panel.dataset.prefix;
  const policy = panel.querySelector("#" + prefix + "Policy");
  panel.dataset.revision = data.revision;
  delete panel.dataset.blocked;
  delete panel.dataset.dirty;
  if (STATE.channels) STATE.channels.browser_config = data.config;
  policy.innerHTML = _browserPolicyFields(prefix, data.config);
  policy.querySelector("fieldset").addEventListener("input", () => {
    const dirty = Array.from(policy.querySelectorAll("input")).some(input =>
      input.type === "checkbox" ? input.checked !== input.defaultChecked : input.value !== input.defaultValue);
    if (dirty) panel.dataset.dirty = "1";
    else delete panel.dataset.dirty;
    _updateBrowserSync(panel);
    policy.querySelector(".wh-br-result").textContent = dirty ? "尚未保存" : "";
  });
}

function _browserDesktopDownload(version) {
  const releases = "https://github.com/rawmemory/raw-memory/releases";
  // Derive the matching desktop companion only. A local store review ZIP is not a store listing.
  const build = /^(\d+\.\d+\.\d+)(?:b(\d+))?$/.exec(String(version || ""));
  const link = (url, label) => `<a target="_blank" rel="noopener noreferrer" href="${url}">${label} ↗</a>`;
  const fallback = link(releases, "查看发布记录");
  if (!build) return `未找到本机扩展目录。请从发布记录下载配套的 Read for Agent ZIP 并解压。 ${fallback}`;
  const tag = "v" + build[1] + (build[2] ? "-beta." + build[2] : "");
  const url = `${releases}/download/${tag}/read-for-agent-mv3-v${build[1]}.zip`;
  return `<p>${link(url, "下载桌面配套版 " + tag)}，解压后将文件夹放在固定位置。</p>
    <div class="settings-row-s">如果下载失败，请核对版本。 ${fallback}</div>`;
}

async function _checkBrowserConnection(panel = document.getElementById("whBrowser"), reload = false) {
  if (!panel || panel.getAttribute("aria-busy") === "true") return;
  const prefix = panel.dataset.prefix;
  const status = panel.querySelector("#" + prefix + "Status");
  const policy = panel.querySelector("#" + prefix + "Policy");
  const action = prefix === "whBr" ? "data-wh-cfg-action" : "data-ch-action";
  _browserBusy(panel, true);
  status.textContent = "正在检测扩展…";
  try {
    const data = await _chFetchJson("/api/channels/browser/config", { cache: "no-store" });
    if (!panel.isConnected) return;
    const last = browserObjectTime(data?.last_contact_ms);
    status.textContent = data?.recent_contact ? "最近已连入" + (last ? " · " + last : "") :
      (last || data?.breakdown?.mv3_seen ? "近 3 分钟未联络，曾检测到扩展。请确认扩展已启用。" : "暂未检测到扩展。启用后请等一分钟再检测。");
    const path = data?.ext_dist_path;
    panel.querySelector("#" + prefix + "Dist").innerHTML = path ? `
      <p class="mono">${esc(path)}</p>
      <button type="button" class="md-btn md-btn--tonal md-btn--compact" ${action}="reveal-path" data-target="browser_ext">在访达中打开</button>
      <button type="button" class="md-btn md-btn--outlined md-btn--compact" ${action}="browser-copy-path" data-value="${esc(path)}">复制路径</button>` :
      _browserDesktopDownload(data?.desktop_version);
    if (!_validBrowserPolicy(data)) {
      const message = data?.config?.config_error ? "隐私配置不可读，采集已暂停。请修复后重新检测。" : "未能读取完整隐私配置，请重新检测。";
      panel.dataset.blocked = "invalid";
      if (panel.dataset.dirty) policy.querySelector(".wh-br-result").textContent = message + "草稿已保留。";
      else policy.textContent = message;
    } else if (!reload && panel.dataset.dirty) {
      if (data.revision !== panel.dataset.revision) _browserConflict(panel);
      else {
        delete panel.dataset.blocked;
        policy.querySelector(".wh-br-reload").hidden = true;
        policy.querySelector(".wh-br-result").textContent = "尚未保存";
      }
    } else {
      _applyBrowserPolicy(panel, data);
    }
  } catch {
    panel.dataset.blocked = "invalid";
    status.textContent = "检测失败，请检查本机服务后重新检测。" + (panel.dataset.dirty ? "草稿已保留。" : "");
  } finally {
    _browserBusy(panel, false);
  }
}

let _asrSeq = 0, _asrTimer = null, _asrStatus = null;

function _stopAsrPoll() {
  ++_asrSeq;
  clearTimeout(_asrTimer);
  _asrTimer = null;
  _asrStatus = null;
}

function _voiceModelContent() {
  const status = _asrStatus;
  const button = (action, label, disabled = false) =>
    `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="asr-${action}" ${disabled ? "disabled" : ""}>${label}</button>`;
  const size = bytes => `${Math.ceil(bytes / 1000000)} MB`;
  if (!status) return "正在检查离线转写…";
  if (status.unavailable) return `暂时无法检查下载状态。 ${button("check", "重新检查")}`;
  const speaker = status.model === "speaker";
  const title = status.ready ? "离线转写已就绪 · SenseVoice + Silero-VAD" :
    (status.estimated_bytes ? "尚未下载离线转写模型" : "已下载模型，缺少转写组件");
  if (status.running) {
    const stage = ({
      starting: "准备下载", sensevoice: "下载 SenseVoice", silero: "下载 Silero-VAD",
      speaker: "下载 3D-Speaker", extract: "解压模型", install: "安装模型", cancelling: "正在取消",
    })[status.stage] || "下载模型";
    const pct = Math.max(0, Math.min(100, Number(status.percent) || 0));
    const busy = ["install", "cancelling"].includes(status.stage);
    return `<div class="wh-cfg-sec-hd"><span>${stage} · ${pct}%</span>${button("cancel", "取消", busy)}</div>
      <progress aria-label="模型下载" style="width:100%;accent-color:var(--accent)" value="${pct}" max="100"></progress>
      <div class="settings-row-s">${size(status.bytes_downloaded)} / ${size(status.total_bytes)} · 关闭此面板后仍会继续。</div>`;
  }
  const failed = status.stage === "failed", cancelled = status.stage === "cancelled";
  const retry = failed || cancelled;
  const msg = failed ? esc(status.error) : cancelled ? "已取消下载。" : "";
  return `<div class="wh-cfg-sec-hd"><span>${title}</span>
      ${status.estimated_bytes ? button("download", retry ? "重新下载" : "一键下载离线模型") : ""}</div>
    ${msg ? `<div role="status">${msg}</div>` : ""}
    <div class="settings-row-s">${status.estimated_bytes ? `从 GitHub 下载约 ${size(status.estimated_bytes)}，请预留 ${size(status.temporary_bytes || status.estimated_bytes)} 空间。` : ""}录音在本机转写，不会随下载上传。</div>
    ${status.sherpa_onnx_installed ? "" : '<div class="settings-row-s">当前版本缺少离线转写组件，请安装含语音组件的桌面版。已有转写稿仍可导入。</div>'}
    ${status.ready ? `<details ${speaker && retry ? "open" : ""}>
      <summary>区分说话人（可选）${status.speaker_model_present ? " · 已下载" : ""}</summary>
      <div class="settings-row-s">只在同一段录音内区分说话人，不识别身份。</div>
      ${status.speaker_model_present ? "" : button("speaker", speaker && retry ? "重新下载 3D-Speaker" : `下载 3D-Speaker · ${size(status.speaker_bytes)}`)}
    </details>` : ""}`;
}

async function _voiceModelRequest(action = "check") {
  if (STATE.warehouseConfigSource !== "voice") return;
  const seq = ++_asrSeq;
  clearTimeout(_asrTimer);
  const post = action !== "check";
  const suffix = !post ? "" : action === "cancel" ? "/cancel" : "/download";
  try {
    const data = await _chFetchJson("/api/channels/voice/asr-models" + suffix, post ? {
      method: "POST", maxRetries: 0, headers: { "content-type": "application/json" },
      body: JSON.stringify(action === "speaker" ? { model: "speaker" } : {}),
    } : {cache: "no-store"});
    if (seq !== _asrSeq || STATE.warehouseConfigSource !== "voice") return;
    if (typeof data?.running !== "boolean" || typeof data.ready !== "boolean") throw new Error();
    _asrStatus = data;
    if (data.running) _asrTimer = setTimeout(() => _voiceModelRequest(), 700);
  } catch {
    if (seq !== _asrSeq || STATE.warehouseConfigSource !== "voice") return;
    _asrStatus = {unavailable: true};
  }
  const panel = document.getElementById("whVoiceModels");
  if (panel) patchInnerHtmlPreservingState(panel, _voiceModelContent());
}

let _warehouseConfigOpener = null;

function openWarehouseConfig(source) {
  const modal = document.getElementById("whConfigModal");
  if (!modal) return;
  if (STATE.warehouseConfigSource !== source && !_canLeaveBrowserPolicy(modal.querySelector("#whBrowser"))) return;
  if (modal.classList.contains("hidden")) _warehouseConfigOpener = document.activeElement;
  _bindWarehouseConfigEvents();
  _stopVoiceBackfillPoll();
  _stopAsrPoll();
  STATE.warehouseConfigSource = source;
  STATE.warehouseImSearch = "";
  _renderWarehouseConfigModal();
  modal.classList.remove("hidden");
  if (!modal.contains(document.activeElement)) modal.querySelector('[data-wh-cfg-action="close"]')?.focus();
  if (source === "voice") {
    _voiceModelRequest();
    _refreshVoiceICloudModalData();
  }
}

function closeWarehouseConfig() {
  const panel = document.getElementById("whChatImport");
  if (panel) {
    if (panel.getAttribute("aria-busy") === "true") { showToast("操作进行中，请稍候"); return false; }
    if ((panel.querySelector("textarea")?.value || panel.querySelector('input[type="file"]')?.files?.length)
        && !confirm("还有未导入的内容。确定放弃吗？")) return false;
    panel.remove();
  }
  const browser = document.getElementById("whBrowser");
  if (!_canLeaveBrowserPolicy(browser)) return false;
  const source = STATE.warehouseConfigSource;
  _stopVoiceBackfillPoll();
  _stopAsrPoll();
  STATE.warehouseConfigSource = null;
  browser?.remove();
  const modal = document.getElementById("whConfigModal");
  if (modal) modal.classList.add("hidden");
  // A periodic refresh may have replaced the row that opened this dialog.
  const opener = _warehouseConfigOpener;
  _warehouseConfigOpener = null;
  if (opener?.isConnected && opener !== document.body) opener.focus();
  else if (source === "manual-chat") document.querySelector('[data-wh-action="open-chat-import"]')?.focus();
  else Array.from(document.querySelectorAll('#tab-warehouse [data-sid][role="button"]'))
    .find(row => row.dataset.sid === source)?.focus();
  return true;
}

function _renderWarehouseConfigModal() {
  const modal = document.getElementById("whConfigModal");
  const body = document.getElementById("whConfigModalBody");
  const titleEl = document.getElementById("whConfigModalTitle");
  const src = STATE.warehouseConfigSource;
  if (!modal || !body || !src) return;
  if (src === "manual-chat") {
    titleEl.textContent = "导入聊天记录";
    if (!body.querySelector("#whChatImport")) {
      body.innerHTML = _chatImportPanel();
      _bindChatImport(body.querySelector("#whChatImport"));
    }
    return;
  }
  const whSources = (STATE.warehouse && STATE.warehouse.sources) || [];
  const ws = whSources.find(x => x.source === src);
  const ch = _warehouseResolveChannel(src);
  const label = ws ? _whSourceLabel(ws) : (ch ? channelSidebarName(ch) : src);
  if (titleEl) titleEl.textContent = label;

  const enabled = ws ? ws.enabled : (ch ? ch.enabled !== false : true);
  const isOfficial = ws ? (!ws.is_plugin || ws.builtin_official || ws.bundled) : (!ch?.is_plugin || ch?.bundled || ch?.builtin_official);
  const rate = ws && ws.total > 0 ? Math.round(Number(ws.effective_rate || 0) * 100) : 0;
  const isIm = Boolean((ws && (ws.ui_views || []).includes("im_threads")) || (ch && (ch.ui_views || []).includes("im_threads")));
  const canToggleBuiltin = Boolean(ch && ch.toggleable);
  const canTogglePlugin = Boolean(!canToggleBuiltin && ch && ch.is_plugin && ch.plugin_id && !ch.builtin_official);
  // Window samples describe the last collection, not the current macOS setting.
  const windowSource = src === "window";
  const windowPermissionWarning = windowSource && enabled && ws?.health_kind === "permission_denied"
    && ws.window_accessibility?.needs_accessibility === true;
  const statusLabel = windowPermissionWarning ? "最近采集未获辅助功能权限"
    : ws ? ws.health_label : windowSource ? "等待采集状态" : src === "browser" ? "本机历史" : "就绪";
  const schema = _channelSettingsSchema(ch);
  const cfgObj = (ch && ch.config) || {};

  let bodySection = "";
  if (ch?.config_migration_pending) {
    bodySection = _chatMigrationNotice();
  } else if (isIm) {
    const alCfg = (STATE.channels && STATE.channels.chat_allowlist) || {};
    const exclusions = new Set([...(alCfg.exclude_sessions || []),
      ...Object.keys(alCfg.session_tiers || {}).filter(k => alCfg.session_tiers[k] === "local_only")]);
    const isExcluded = s => exclusions.has(s.session_id) || exclusions.has(s.session_name);
    const pmap = alCfg.project_map || {};
    const q = (STATE.warehouseImSearch || "").trim().toLowerCase();
    const sessions = ((STATE.channels && STATE.channels.im_sessions) || [])
      .filter(s => s.source === src)
      .filter(s => {
        if (!q) return true;
        const disp = _cleanInlineDisplayText(s.session_name) || s.display_name || s.title || s.session_id || "";
        return String(disp).toLowerCase().includes(q) || String(pmap[s.session_id] || s.project || "").toLowerCase().includes(q);
      });
    const allowedCnt = sessions.filter(s => !isExcluded(s)).length;
    bodySection = `
      <div class="wh-cfg-sec">
        <div class="wh-cfg-sec-hd">
          <span>后续采集的会话</span>
          <span class="muted">已开启 ${allowedCnt} / ${sessions.length}</span>
        </div>
        <p class="settings-row-s">关闭后不再采集这个会话，已有记录不变。如需撤回，请在渠道中删除原记录。</p>
        <div class="wh-im-exclude">
          <input id="whImExcludeName" type="text" maxlength="256" aria-label="排除会话名称或编号" placeholder="会话完整名称或编号" autocomplete="off" />
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="exclude-im-name">添加排除</button>
        </div>
        <p class="settings-row-s">同名会话会一并排除。要只排除一个会话，请用下方的开关。</p>
        ${exclusions.size ? `<details class="wh-im-rules">
          <summary>已排除 ${fmtNum(exclusions.size)} 项</summary>
          ${[...exclusions].map(key => `<div class="wh-im-row">
            <span>${esc(key)}</span><button type="button" class="md-btn md-btn--text md-btn--compact"
              data-wh-cfg-action="toggle-im-session" data-session-id="${esc(key)}" data-next="1"
              aria-label="移除排除规则 ${esc(key)}">移除</button></div>`).join("")}
        </details>` : ""}
        <input id="whImSearchInput" type="search" class="wh-cfg-search" aria-label="搜索联系人或群聊" value="${esc(STATE.warehouseImSearch || "")}" placeholder="搜索联系人或群聊名称…" />
        <div class="wh-im-allow-list">
          ${sessions.length ? sessions.slice(0, 60).map(s => {
            const on = !isExcluded(s);
            const sName = _cleanInlineDisplayText(s.session_name) || s.display_name || s.title || s.session_id;
            const proj = pmap[s.session_id] || s.project || "";
            const kindLbl = s.is_group ? "群聊" : "私聊";
            return `
              <div class="wh-im-row">
                <div class="wh-im-row-l">
                  <div class="wh-im-name">${esc(sName)}</div>
                  <div class="wh-im-meta">${kindLbl} · ${Number(s.message_count || 0)} 条${proj ? ` · ${esc(proj)}` : ""}</div>
                </div>
                ${exclusions.has(s.session_name) ? `<span class="muted">已按名称排除</span>` : `<button type="button" class="md-switch ${on ? "on" : ""}" role="switch" aria-checked="${on ? "true" : "false"}" data-wh-cfg-action="toggle-im-session" data-session-id="${esc(s.session_id)}" data-next="${on ? "0" : "1"}" aria-label="采集 ${esc(sName)} 的后续消息"></button>`}
              </div>`;
          }).join("") : `<div class="muted" style="padding:12px 0;text-align:center;">暂无匹配的会话</div>`}
          ${sessions.length > 60 ? `<div class="muted" style="padding:8px 2px 2px;font-size:11.5px;text-align:center;">已展示前 60 个会话（共 ${sessions.length} 个），可输入关键词筛选</div>` : ""}
        </div>
      </div>`;
  } else if (src === "voice") {
    const ic = _resolveVoiceICloudState(ws);
    const bf = ic.backfill || {};
    const winDays = ic.recent_window_days || 7;
    const autoDlOn = Boolean(ic.auto_download_recent);
    const autoEvictOn = Boolean(ic.auto_evict_after_ingest);
    const keepDays = ic.keep_local_days;
    const bfRunning = Boolean(bf.running);
    const bfPaused = Boolean(bf.paused);
    const showBfProgress = bfRunning || bfPaused || Number(bf.requested || 0) > 0 || Number(bf.processed || 0) > 0 || Boolean(bf.last_error);
    const histPending = ic.historical_pending_download;
    const recentPending = ic.recent_pending_download;
    const winOptions = [3, 7, 14, 30].map(d => `<option value="${d}" ${winDays === d ? "selected" : ""}>最近 ${d} 天</option>`).join("");
    const keepOptions = [
      { v: 0, l: "转写后立即释放" },
      { v: 3, l: "保留最近 3 天" },
      { v: 7, l: "保留最近 7 天" },
      { v: 14, l: "保留最近 14 天" },
      { v: 30, l: "保留最近 30 天" },
    ].map(o => `<option value="${o.v}" ${keepDays === o.v ? "selected" : ""}>${o.l}</option>`).join("");
    const modeLabel = bf.mode === "historical_batch" ? "历史分批回填" : (bf.mode === "recent" ? `近期 ${winDays} 天同步` : "回填任务");
    bodySection = `
      <section class="wh-cfg-sec" id="whVoiceModels" aria-label="离线转写">${_voiceModelContent()}</section>
      <div class="wh-cfg-sec">
        <div class="wh-cfg-sec-hd">
          <span>iCloud Drive 录音同步</span>
          <span class="chip ${autoDlOn ? "ok" : ""}">${autoDlOn ? "近期录音自动同步中" : "近期自动同步已关闭"}</span>
        </div>
        ${ws && (ws.health_display_message || ws.health_message) ? `<div class="wh-warn-bar"><span>${esc(_whHumanizeAlert(ws))}</span></div>` : ""}
        <div class="settings-row" style="flex-direction:column;align-items:stretch;gap:8px;">
          <div>
            <div class="settings-row-t">本机已落盘 ${fmtNum(ic.audio_local)} 段音频（${fmtNum(ic.metadata_local)} 份清单） · iCloud 待下载 ${fmtNum(ic.pending_count)} 段</div>
            <div class="settings-row-s">
              近期 ${winDays} 天待同步 ${fmtNum(recentPending)} 段${histPending > 0 ? ` · 另有 <strong>${fmtNum(histPending)}</strong> 段历史录音仅保存在 iCloud 云端（不会静默全量下载）` : " · 无历史云端积压"}
            </div>
          </div>
          ${showBfProgress ? `
            <div class="wh-warn-bar" role="status" style="justify-content:space-between;flex-wrap:wrap;gap:6px;">
              <span class="wh-warn-txt">
                <strong>${esc(modeLabel)}${bfRunning ? "进行中" : (bfPaused ? "已暂停" : "已更新")}</strong>
                · 已触发 ${fmtNum(bf.requested || 0)} 段 / 已入仓 ${fmtNum(bf.processed || 0)} 段 · 剩余历史 ${fmtNum(bf.remaining_historical ?? histPending)} 段
                ${bf.last_error ? ` · ${esc(bf.last_error)}` : ""}
              </span>
            </div>` : ""}
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-wh-cfg-action="voice-backfill-recent" ${bfRunning ? "disabled" : ""}>同步最近 ${winDays} 天</button>
            ${bfRunning
              ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="voice-backfill-pause">暂停</button>`
              : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="voice-backfill-historical">分批回填历史</button>`}
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="reveal-path" data-target="audio_icloud">在访达中打开录音目录</button>
          </div>
          <div class="settings-row-s">
            提示：如需让整库常驻本机，可在访达中右键 <code>Recordings</code> 文件夹选择<strong>「保持下载」</strong>（或对单个日期文件夹点「立即下载」），完成后将自动同步入仓。
          </div>
        </div>
        <div class="settings-row">
          <div>
            <div class="settings-row-t">自动按需同步近期 iCloud 录音</div>
            <div class="settings-row-s">仅对滚动窗口内的新录音异步拉取并转写，绝不静默全量拉取历史积压</div>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <select data-wh-voice-policy="recent_window_days" aria-label="近期自动同步窗口">${winOptions}</select>
            <button type="button" class="md-switch ${autoDlOn ? "on" : ""}" role="switch" aria-checked="${autoDlOn ? "true" : "false"}" data-wh-cfg-action="voice-toggle-auto-download" data-next="${autoDlOn ? "0" : "1"}" aria-label="切换近期 iCloud 录音自动同步"></button>
          </div>
        </div>
        <div class="settings-row">
          <div>
            <div class="settings-row-t">转写入仓后可选释放本机音频空间</div>
            <div class="settings-row-s">仅在音频校验、L0 原始库提交且 checkpoint 落盘后释放本机副本，云端原件与本地转写完整保留</div>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            ${autoEvictOn ? `<select data-wh-voice-policy="keep_local_days" aria-label="本机音频保留天数">${keepOptions}</select>` : ""}
            <button type="button" class="md-switch ${autoEvictOn ? "on" : ""}" role="switch" aria-checked="${autoEvictOn ? "true" : "false"}" data-wh-cfg-action="voice-toggle-auto-evict" data-next="${autoEvictOn ? "0" : "1"}" aria-label="切换转写后释放本机音频空间"></button>
          </div>
        </div>
      </div>
      <div class="wh-cfg-sec">
        <div class="wh-cfg-sec-hd"><span>手动导入本地音频</span></div>
        <div class="settings-row">
          <div>
            <div class="settings-row-t">导入本地音频或转写稿</div>
            <div class="settings-row-s">支持 m4a / mp3 / wav，导入后在本地离线转写并入仓</div>
          </div>
          <div>
            <input id="whVoiceUploadInput" type="file" accept="audio/*" class="hidden" />
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="voice-import">+ 导入音频</button>
          </div>
        </div>
      </div>`;
  } else if (src === "browser") {
    bodySection = _browserWarehousePanel();
  } else if (src === "calendar.local") {
    bodySection = `
      <div class="wh-cfg-sec">
        <div class="wh-cfg-sec-hd"><span>系统日历与提醒权限</span></div>
        <div class="settings-row">
          <div>
            <div class="settings-row-t">macOS 日历与提醒授权</div>
            <div class="settings-row-s">仅只读同步有效日程与提醒事项，绝不修改系统日历</div>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="open-perm" data-perm="calendar">检查权限</button>
        </div>
      </div>`;
  } else if (schema.length > 0 && ch && ch.plugin_id) {
    bodySection = `
      <div class="wh-cfg-sec">
        <div class="wh-cfg-sec-hd">
          <span>同步配置</span>
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-wh-cfg-action="save-plugin-cfg" data-plugin-id="${esc(ch.plugin_id)}">保存配置</button>
        </div>
        ${schema.map(f => {
          const key = f.key || "";
          const ftype = f.type || "text";
          if (_pluginSettingIsSecret(f)) return _secretSettingField(f, `whcfg_${safeDomId(key)}`, true);
          const val = cfgObj[key] !== undefined ? cfgObj[key] : f.default;
          if (ftype === "boolean") {
            return `
              <div class="settings-row">
                <div>
                  <div class="settings-row-t">${esc(f.label || key)}</div>
                  ${f.description ? `<div class="settings-row-s">${esc(f.description)}</div>` : ""}
                </div>
                <input type="checkbox" data-wh-cfg-field="${esc(key)}" data-wh-cfg-type="boolean" ${val ? "checked" : ""} />
              </div>`;
          }
          if (ftype === "select" && Array.isArray(f.options)) {
            const optsHtml = f.options.map(o => {
              const ov = typeof o === "object" && o !== null ? String(o.value ?? "") : String(o ?? "");
              const ol = typeof o === "object" && o !== null ? String(o.label ?? ov) : ov;
              return `<option value="${esc(ov)}" ${String(val ?? "") === ov ? "selected" : ""}>${esc(ol)}</option>`;
            }).join("");
            return `
              <div class="settings-row" style="flex-direction:column;align-items:stretch;gap:6px;">
                <div class="settings-row-t">${esc(f.label || key)}</div>
                ${f.description ? `<div class="settings-row-s">${esc(f.description)}</div>` : ""}
                <select data-wh-cfg-field="${esc(key)}" data-wh-cfg-type="select">${optsHtml}</select>
              </div>`;
          }
          if (ftype === "string_list") {
            const strVal = Array.isArray(val) ? val.join(", ") : String(val ?? "");
            return `
              <div class="settings-row" style="flex-direction:column;align-items:stretch;gap:6px;">
                <div class="settings-row-t">${esc(f.label || key)}</div>
                ${f.description ? `<div class="settings-row-s">${esc(f.description)}</div>` : ""}
                <input type="text" data-wh-cfg-field="${esc(key)}" data-wh-cfg-type="string_list" value="${esc(strVal)}" placeholder="多个值用逗号分隔" />
              </div>`;
          }
          if (ftype === "text" && (Array.isArray(val) || Array.isArray(f.default))) {
            const linesVal = Array.isArray(val) ? val.join("\n") : String(val ?? "");
            return `
              <div class="settings-row" style="flex-direction:column;align-items:stretch;gap:6px;">
                <div class="settings-row-t">${esc(f.label || key)}</div>
                ${f.description ? `<div class="settings-row-s">${esc(f.description)}</div>` : ""}
                <textarea aria-label="${esc(f.label || key)}" rows="3" data-wh-cfg-field="${esc(key)}" data-wh-cfg-type="text" data-wh-cfg-array="1" placeholder="每行一项">${esc(linesVal)}</textarea>
              </div>`;
          }
          const inputType = (ftype === "number" || ftype === "integer") ? "number" : "text";
          const strVal = val == null ? "" : (Array.isArray(val) ? val.join(", ") : String(val));
          return `
            <div class="settings-row" style="flex-direction:column;align-items:stretch;gap:6px;">
              <div class="settings-row-t">${esc(f.label || key)}</div>
              ${f.description ? `<div class="settings-row-s">${esc(f.description)}</div>` : ""}
              <input type="${inputType}" data-wh-cfg-field="${esc(key)}" data-wh-cfg-type="${esc(ftype)}" value="${esc(strVal)}" />
            </div>`;
        }).join("")}
      </div>`;
  } else {
    bodySection = `
      <div class="wh-cfg-sec">
        <div class="settings-row">
          <div>
            <div class="settings-row-t">采集与同步</div>
            <div class="settings-row-s">请核对系统权限与所选来源。关闭模块后保留已采集记录。</div>
          </div>
        </div>
      </div>`;
  }

  const html = `
    <div class="wh-cfg-top">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span class="origin-badge ${isOfficial ? "first-party" : "community"}">${ch?.separate_extension ? "独立扩展" : isOfficial ? "官方" : "社区"}</span>
        <span class="muted">${esc(statusLabel)}</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        ${canToggleBuiltin ? `
          ${windowSource ? `<span class="muted">${enabled ? "采集已开启" : "采集已关闭"}</span>` : ""}
          <button type="button" class="md-switch ${enabled ? "on" : ""}" role="switch" aria-checked="${enabled ? "true" : "false"}" data-wh-cfg-action="toggle-builtin" data-source="${esc(src)}" data-next="${enabled ? "0" : "1"}" aria-label="${windowSource ? "启用窗口焦点采集" : "设置模块是否可用"}"></button>
        ` : (canTogglePlugin ? `
          ${ch.capture_paused ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-wh-cfg-action="toggle-plugin" data-plugin-id="${esc(ch.plugin_id)}" data-next="1" data-resume-capture="1">恢复采集</button>` : `<button type="button" class="md-switch ${enabled ? "on" : ""}" role="switch" aria-checked="${enabled ? "true" : "false"}" data-wh-cfg-action="toggle-plugin" data-plugin-id="${esc(ch.plugin_id)}" data-source="${esc(src)}" data-next="${enabled ? "0" : "1"}" aria-label="启用或暂停连接器"></button>`}
        ` : "")}
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-wh-cfg-action="sync-one" data-source="${esc(src)}"${enabled ? "" : " disabled"}>立即同步</button>
      </div>
    </div>
    ${windowPermissionWarning ? `<div class="wh-warn-bar" role="status">
      <span>开启采集后可记录前台应用和停留时长。读取窗口标题和文档路径还需在「系统设置 → 隐私与安全性 → 辅助功能」中授权。若已授权，请切换窗口，等新记录采集后再查看。</span>
    </div>` : ""}
    ${_channelAgentNotice()}
    ${src === "browser" ? "" : `<div class="wh-cfg-kpis">
      <div class="wh-cfg-kv"><div class="wh-cfg-k">有效 Context</div><div class="wh-cfg-v">${esc(_whFmtCount(ws ? ws.effective : 0))} 条</div></div>
      <div class="wh-cfg-kv"><div class="wh-cfg-k">原始入仓</div><div class="wh-cfg-v">${esc(_whFmtCount(ws ? ws.total : 0))} 条</div></div>
      <div class="wh-cfg-kv"><div class="wh-cfg-k">有效率</div><div class="wh-cfg-v">${ws && ws.total > 0 ? `${rate}%` : "—"}</div></div>
    </div>`}
    ${bodySection}
  `;
  // Periodic warehouse refresh must not discard a privacy draft, selection or focus.
  const draft = src === "browser" && body.querySelector("#whBrowser");
  if (draft) {
    const top = document.createElement("template");
    top.innerHTML = html;
    const current = body.querySelector(".wh-cfg-top");
    const next = top.content.querySelector(".wh-cfg-top");
    _updateBrowserSync(draft, next);
    if (!current.isEqualNode(next)) {
      const active = document.activeElement;
      const action = current.contains(active) && active.dataset.whCfgAction;
      current.replaceWith(next);
      if (action) next.querySelector(`[data-wh-cfg-action="${action}"]:not(:disabled)`)?.focus({preventScroll:true});
    }
    return;
  }
  patchInnerHtmlPreservingState(body, html);
  if (src === "browser") _checkBrowserConnection();
}

// ==================== Debug Mode Only: L0 Raw Ingestion Inspector ====================
function _selectDebugRawSource(source) {
  if (!source) return;
  if (!_canLeaveBrowserPolicy(document.getElementById("brBrowser"))) return;
  STATE.debugRawSource = source;
  STATE.selectedChannel = source;
  STATE.showChatConfig = false;
  renderDebugRawInspector();
  const selCh = ((STATE.channels || {}).channels || []).find(c => c.source === source);
  const isIm = Boolean(selCh && selCh.is_plugin && (selCh.ui_views || []).includes("im_threads"));
  if (isIm) {
    autoSelectFirstPluginSession(source);
    loadConnectorFeeds(source);
  } else if (source === "ai_chat" && typeof loadAIChatSessions === "function") {
    loadAIChatSessions();
  } else {
    loadSourceRawStream(source);
  }
}

function renderDebugRawInspector() {
  const host = document.getElementById("tab-debug-raw");
  if (!host) return;
  if (host.dataset.dbgRawBound !== "1") {
    host.dataset.dbgRawBound = "1";
    host.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-dbg-raw-src]") : null;
      if (!btn || !host.contains(btn)) return;
      _selectDebugRawSource(btn.dataset.dbgRawSrc || "");
    });
  }

  const allCh = ((STATE.channels && STATE.channels.channels) || []).filter(c => (
    c.source && c.source !== "vault" && c.category !== "reserved" && c.category !== "planned"
  ));
  if (!allCh.length) {
    host.innerHTML = `
      <div class="rm-sk-chips" aria-busy="true">
        <span class="rm-sk rm-sk--pill" style="width:82px;height:28px;"></span>
        <span class="rm-sk rm-sk--pill" style="width:94px;height:28px;"></span>
        <span class="rm-sk rm-sk--pill" style="width:76px;height:28px;"></span>
      </div>
      <div class="md-surface-card">${_rmSkeletonListHtml(5)}</div>`;
    return;
  }
  const activeSrc = (STATE.debugRawSource && allCh.some(c => c.source === STATE.debugRawSource))
    ? STATE.debugRawSource
    : ((STATE.selectedChannel && allCh.some(c => c.source === STATE.selectedChannel))
        ? STATE.selectedChannel
        : allCh[0].source);

  const selCh = allCh.find(c => c.source === activeSrc);
  const isIm = Boolean(selCh && selCh.is_plugin && (selCh.ui_views || []).includes("im_threads"));
  const streamStale = isIm
    ? (sessionsForSource(activeSrc).length > 0 && !STATE.previewLoading && (!STATE.previewSessionId || !sessionsForSource(activeSrc).some(s => s.session_id === STATE.previewSessionId)))
    : (activeSrc === "ai_chat"
        ? (!STATE.aiSessionsData && !STATE.aiSessionLoading)
        : (STATE.rawStreamSource !== activeSrc && !STATE.rawStreamLoading));
  const needsInitialLoad = STATE.debugRawSource !== activeSrc || streamStale;
  STATE.debugRawSource = activeSrc;
  STATE.selectedChannel = activeSrc;

  const chipsHtml = allCh.map(c => {
    const lbl = typeof channelSidebarName === "function" ? channelSidebarName(c) : (c.product_name || c.source);
    const cnt = Number((c.counts || {}).total || 0);
    return `<button type="button" class="md-chip ${c.source === activeSrc ? "on" : ""}" data-dbg-raw-src="${esc(c.source)}">${esc(lbl)} ${fmtCompact(cnt)}</button>`;
  }).join("");

  if (!host.querySelector("#tab-debug-raw-stage")) {
    host.innerHTML = `
      <div class="dbg-raw-bar" id="dbgRawBar">${chipsHtml}</div>
      <div class="dbg-raw-stage" id="tab-debug-raw-stage"></div>`;
  } else {
    const bar = host.querySelector("#dbgRawBar");
    if (bar) bar.innerHTML = chipsHtml;
  }

  renderChannels();
  if (needsInitialLoad) {
    if (isIm) {
      autoSelectFirstPluginSession(activeSrc);
      loadConnectorFeeds(activeSrc);
    } else if (activeSrc === "ai_chat" && typeof loadAIChatSessions === "function") {
      loadAIChatSessions();
    } else {
      loadSourceRawStream(activeSrc);
    }
  }
}
