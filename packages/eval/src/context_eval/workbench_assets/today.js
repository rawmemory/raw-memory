// ==================== First-Run 2-Step Quick Start Card ====================
const QUICKSTART_DISMISS_KEY = "rawmemory_quickstart_dismissed_v1";

function isQuickStartDismissed() {
  try {
    return localStorage.getItem(QUICKSTART_DISMISS_KEY) === "1";
  } catch (_) {
    return false;
  }
}

function dismissQuickStart() {
  try {
    localStorage.setItem(QUICKSTART_DISMISS_KEY, "1");
  } catch (_) {}
  STATE.quickStartJustConnected = false;
  renderToday();
}

async function quickStartInstallAgent(clientId, name) {
  if (STATE.quickStartBusyId) return;
  STATE.quickStartBusyId = clientId;
  renderToday();
  try {
    await installAgentClient(clientId, name);
    const clients = STATE.agents?.clients;
    STATE.quickStartJustConnected = Array.isArray(clients) && clients.some(c => c.id === clientId && c.connected);
  } finally {
    STATE.quickStartBusyId = null;
    renderToday();
  }
}

function _isQuickStartVisible() {
  if (isQuickStartDismissed() || firstLookupPaused()) return false;
  const ag = STATE.agents;
  const connectedCount = (ag && ag.connected_count) || 0;
  const justConnected = Boolean(STATE.quickStartJustConnected && connectedCount > 0);
  if (!ag || (connectedCount > 0 && !justConnected)) return false;
  const pulseActive = Number(
    (typeof TODAY_PULSE_STATE !== "undefined" && TODAY_PULSE_STATE && TODAY_PULSE_STATE.data && TODAY_PULSE_STATE.data.recall && TODAY_PULSE_STATE.data.recall.active_memories) || 0,
  );
  const tlActive = Number((STATE.timeline && STATE.timeline.summary && STATE.timeline.summary.memories_active) || 0);
  if ((pulseActive > 0 || tlActive > 0) && !justConnected) return false;
  return true;
}

function renderQuickStartCard() {
  if (!_isQuickStartVisible()) return "";
  const ag = STATE.agents;
  const connectedCount = (ag && ag.connected_count) || 0;

  const allClients = (ag && Array.isArray(ag.clients)) ? ag.clients : [];
  const installedClients = allClients.filter(c => c.installed || c.connected);
  const displayClients = (installedClients.length ? installedClients : allClients.slice(0, 4)).slice(0, 6);
  const hs = (STATE.agentsTest && STATE.agentsTest.handshake) || null;

  const clientsHtml = !ag
    ? `<div style="font-size:12px;color:var(--muted);">正在扫描本机已安装的 AI 客户端…</div>`
    : (displayClients.length
      ? `<div class="qs-clients">
          ${displayClients.map(c => {
            const busy = STATE.quickStartBusyId === c.id;
            const metaText = c.connected
              ? "请在新对话中验证"
              : (c.installed ? "本机已检测到" : "支持一键写入配置");
            const actionBtn = c.connected
              ? `<span class="chip ok">✓ 已配置</span>`
              : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" ${busy ? "disabled" : ""} data-tl-action="qs-install" data-client-id="${esc(c.id)}" data-client-name="${esc(c.name)}">${busy ? "接入中…" : "一键接入"}</button>`;
            return `
              <div class="qs-client-row ${c.connected ? "connected" : ""}">
                <div>
                  <div class="qs-client-name">${esc(c.name || c.id)}</div>
                  <div class="qs-client-meta">${metaText}</div>
                </div>
                ${actionBtn}
              </div>
            `;
          }).join("")}
        </div>`
      : `<div style="font-size:12px;color:var(--muted);">未自动扫描到常用客户端，可点击下方查看通用 MCP JSON 配置。</div>`);

  const handshakeBanner = hs
    ? `<div class="mem-fb-note ${hs.ok ? "ok" : "bad"}" style="margin-top:0;">
         <strong>${hs.ok ? "✓ 上次本机 MCP 握手通过" : "✕ 上次本机 MCP 握手异常"}</strong>
         ${hs.ok
           ? `<span>· ${fmtNum(hs.tool_count || 0)} 个工具就绪 · ${hs.latency_ms} ms</span>`
           : `<span>· ${esc(hs.error || "")}</span> <button type="button" class="md-btn md-btn--outlined md-btn--compact" style="margin-left:auto;" data-tl-action="qs-report">一键上报</button>`}
       </div>`
    : "";

  return `
    <section class="qs-card ${connectedCount > 0 ? "qs-done" : ""}" id="quickStartCard">
      <div class="qs-head">
        <div>
          <div class="qs-eyebrow">
            <span class="dot ok"></span>
            <span>本地引擎运行中 · 云端助手可能将检索片段发给模型服务商</span>
          </div>
          <div class="qs-title">${connectedCount > 0 ? "本机助手已配置" : "选择要连接的本机助手"}</div>
          <div class="qs-sub">${connectedCount > 0
            ? "按提示重启助手，在新对话里粘贴下方问题。复制不会自动发送。"
            : "开启采集不会自动接入助手。手动连接后，助手可检索符合条件的新记录。"}</div>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-tl-action="qs-dismiss">${connectedCount > 0 ? "完成，进入工作台" : "稍后再说"}</button>
      </div>

      <div class="qs-step qs-step-primary">
        <div class="qs-step-head">
          <span class="qs-num ${connectedCount > 0 ? "ok" : ""}">${connectedCount > 0 ? "✓" : "1"}</span>
          <span class="qs-step-title">连上你常用的 AI 客户端</span>
          <span class="qs-badge-req">${connectedCount > 0 ? `已配置 ${connectedCount} 个` : "可选"}</span>
          <button type="button" class="md-btn md-btn--text md-btn--compact" style="margin-left:auto;" data-home-action="chub-open-agents" data-chub-tab="local">${connectedCount > 0 ? "查看连接与测试" : "手动配置 / 查看详情"} →</button>
        </div>
        ${clientsHtml}
        ${connectedCount > 0 ? renderFirstLookup("today") : ""}
        ${handshakeBanner}
      </div>

      <div class="qs-step qs-step-opt">
        <div class="qs-step-head">
          <span class="qs-num muted">2</span>
          <span class="qs-step-title">按需开启更多本地上下文来源</span>
          <span class="qs-badge-opt">全部选配 · 现在可跳过</span>
        </div>
        <div class="qs-opt-grid">
          <button type="button" class="qs-opt-item" data-tl-action="qs-open-channel" data-channel="browser">
            <div>
              <div class="qs-opt-title">浏览器阅读插件</div>
              <div class="qs-opt-desc">按设置保存网页片段和互动</div>
            </div>
            <span style="color:var(--muted);font-size:12px;">→</span>
          </button>
          <button type="button" class="qs-opt-item" data-tl-action="qs-open-channel" data-channel="clipboard">
            <div>
              <div class="qs-opt-title">剪贴板伴侣 (⌘⇧C)</div>
              <div class="qs-opt-desc">Clip for Agent 本地归档</div>
            </div>
            <span style="color:var(--muted);font-size:12px;">→</span>
          </button>
          <button type="button" class="qs-opt-item" data-tl-action="qs-open-market">
            <div>
              <div class="qs-opt-title">连接器市场</div>
              <div class="qs-opt-desc">笔记 / 日历 / 代码 / 社区连接器</div>
            </div>
            <span style="color:var(--muted);font-size:12px;">→</span>
          </button>
        </div>
      </div>
    </section>
  `;
}

// ==================== Main Feed Periodic Memory Diff Card (Opt-out · REC-117) ====================
const FEED_DIFF_STATE = {
  loaded: false,
  loading: false,
  batches: [],
  acknowledgedThroughMs: 0,
  acknowledgedIds: [],
  unreadCount: 0,
  hasReviewMeta: false,
  expandedEvidence: {},
  editingNote: {},
  collapsedBatches: {},
  busyIds: {},
};

function _todayErrMsg(err, fallback) {
  if (err && err.detail) return String(err.detail);
  if (err && err.message) return String(err.message);
  return fallback || "请求失败";
}

async function _todayFetchJson(url, opts) {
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

async function loadFeedMemoryDiffs(force) {
  if (typeof fetch !== "function") return;
  if (FEED_DIFF_STATE.loading) {
    if (force) FEED_DIFF_STATE.pendingForce = true;
    return;
  }
  if (FEED_DIFF_STATE.loaded && !force) return;
  FEED_DIFF_STATE.loading = true;
  FEED_DIFF_STATE.pendingForce = false;
  try {
    const data = await _todayFetchJson("/api/v1/feed/memory-diffs?limit_batches=5&include_reverted=false");
    FEED_DIFF_STATE.batches = Array.isArray(data.batches) ? data.batches : [];
    FEED_DIFF_STATE.acknowledgedThroughMs = Number(data.acknowledged_through_ms || 0);
    FEED_DIFF_STATE.acknowledgedIds = Array.isArray(data.acknowledged_ids) ? data.acknowledged_ids.map(String) : [];
    FEED_DIFF_STATE.hasReviewMeta = (
      typeof data.unread_count === "number"
      || typeof data.acknowledged_through_ms === "number"
      || Array.isArray(data.acknowledged_ids)
    );
    FEED_DIFF_STATE.unreadCount = typeof data.unread_count === "number" ? Number(data.unread_count) : -1;
    FEED_DIFF_STATE.loaded = true;
    renderFeedDiffSlot();
  } catch (_) {
    // Non-blocking: main feed stays usable even if periodic diff list is unavailable.
  } finally {
    FEED_DIFF_STATE.loading = false;
    if (FEED_DIFF_STATE.pendingForce) {
      FEED_DIFF_STATE.pendingForce = false;
      loadFeedMemoryDiffs(true);
    }
  }
}

async function submitFeedDiffAnnotation(diffId) {
  if (!diffId || FEED_DIFF_STATE.busyIds[diffId]) return;
  const domKey = safeDomId(diffId);
  const input = document.getElementById("fd_note_" + domKey);
  const note = input ? input.value.trim() : "";
  if (!note) {
    showToast("请输入一句自然语言批注");
    return;
  }
  FEED_DIFF_STATE.busyIds[diffId] = "annotate";
  renderFeedDiffSlot();
  try {
    await _todayFetchJson(`/api/v1/feed/memory-diffs/${encodeURIComponent(diffId)}/annotate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ annotation: note }),
    });
    FEED_DIFF_STATE.editingNote[diffId] = false;
    showToast("已保存批注");
    await loadFeedMemoryDiffs(true);
  } catch (err) {
    showToast("批注失败：" + _todayErrMsg(err, "批注保存失败"));
  } finally {
    delete FEED_DIFF_STATE.busyIds[diffId];
    renderFeedDiffSlot();
  }
}

async function revertFeedDiff(diffId) {
  if (!diffId || FEED_DIFF_STATE.busyIds[diffId]) return;
  FEED_DIFF_STATE.busyIds[diffId] = "revert";
  renderFeedDiffSlot();
  try {
    const data = await _todayFetchJson(`/api/v1/feed/memory-diffs/${encodeURIComponent(diffId)}/revert`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const toastMap = {
      restored_decayed_memory: "已恢复该记忆",
      restored_expired_memory: "已恢复该到期记忆",
      demoted_procedural_memory: "已取消常驻，恢复为普通记忆",
    };
    showToast(toastMap[data.action_taken] || "已撤销该变更");
    await Promise.all([
      loadFeedMemoryDiffs(true),
      typeof loadTodayPulse === "function" ? loadTodayPulse(true) : Promise.resolve(),
      refreshTimelineAndOverview(),
    ]);
  } catch (err) {
    showToast("撤销失败：" + String(err.message || err));
  } finally {
    delete FEED_DIFF_STATE.busyIds[diffId];
    renderFeedDiffSlot();
  }
}

function renderFeedMemoryDiffsHtml() {
  const batches = FEED_DIFF_STATE.batches || [];
  if (!batches.length) return "";

  const typeMeta = {
    added: { label: "新增", cls: "fd-tag-add" },
    updated: { label: "更新", cls: "fd-tag-upd" },
    decayed: { label: "久未用已收纳", cls: "fd-tag-dec" },
    expired: { label: "到期已归档", cls: "fd-tag-dec" },
    procedural_promoted: { label: "设为常驻", cls: "fd-tag-add" },
    retracted: { label: "已撤回", cls: "fd-tag-ret" },
  };

  return batches.slice(0, 3).map((batch) => {
    const rk = String(batch.dream_run_key || "");
    const collapsed = !!FEED_DIFF_STATE.collapsedBatches[rk];
    const tsLabel = batch.created_at ? new Date(batch.created_at).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";
    const rowsHtml = (batch.items || []).map((it) => {
      const domKey = safeDomId(it.id);
      const tm = typeMeta[it.change_type] || { label: it.change_type || "变更", cls: "fd-tag-upd" };
      const showEv = !!FEED_DIFF_STATE.expandedEvidence[it.id];
      const isEditing = !!FEED_DIFF_STATE.editingNote[it.id];
      const previews = Array.isArray(it.evidence_previews) ? it.evidence_previews : [];
      const revertLabel =
        it.change_type === "decayed" || it.change_type === "expired"
          ? "恢复"
          : (it.change_type === "procedural_promoted" ? "取消常驻" : "撤销");
      const busyMode = FEED_DIFF_STATE.busyIds[it.id] || "";
      const annotatedBanner = it.user_annotation && !isEditing
        ? `<div class="fd-annotated">批注：${typeof _mdInline === "function" ? _mdInline(esc(it.user_annotation)) : esc(it.user_annotation)}</div>`
        : "";
      const evHtml = showEv && previews.length
        ? `<div class="fd-ev-box">${previews.map((p) => {
          const cleanSnip = typeof stripMarkdownForPreview === "function"
            ? stripMarkdownForPreview(p.snippet || "", 180)
            : (p.snippet || "");
          return `<div class="fd-ev-row"><span class="fd-ev-src">${esc(p.source || "")}</span><span>${esc(cleanSnip)}</span></div>`;
        }).join("")}</div>`
        : "";
      const noteRowHtml = isEditing
        ? `<div class="fd-act-row">
            <input id="fd_note_${domKey}" class="fd-note-input" type="text" data-fd-input="${esc(it.id)}" value="${esc(it.user_annotation || "")}" ${busyMode ? "disabled" : ""} placeholder="输入批注（如：仅限某个项目 / 改一下口径…）" />
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-fd-action="annotate" data-diff-id="${esc(it.id)}" ${busyMode ? "disabled" : ""}>${busyMode === "annotate" ? "保存中…" : "保存"}</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-fd-action="toggle-note" data-diff-id="${esc(it.id)}" ${busyMode ? "disabled" : ""}>取消</button>
          </div>`
        : "";
      const isRestore = revertLabel === "恢复";
      const revertBtnCls = isRestore
        ? "md-btn md-btn--tonal md-btn--compact fd-act-sep"
        : "md-btn md-btn--danger md-btn--compact fd-act-danger";
      return `
        <div class="fd-item" data-diff-id="${esc(it.id)}">
          <div class="fd-item-top">
            <span class="fd-tag ${tm.cls}">${tm.label}</span>
            <strong class="fd-item-title">${esc(_homeHumanTitle(it.title || "", it.summary || it.body || ""))}</strong>
            <div class="fd-item-acts">
              ${previews.length ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-fd-action="toggle-ev" data-diff-id="${esc(it.id)}">${showEv ? "收起证据" : `证据 (${previews.length})`}</button>` : ""}
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-fd-action="toggle-note" data-diff-id="${esc(it.id)}" ${busyMode ? "disabled" : ""}>${isEditing ? "收起" : (it.user_annotation ? "改批注" : "批注")}</button>
              <button type="button" class="${revertBtnCls}" data-fd-action="revert" data-diff-id="${esc(it.id)}" ${busyMode ? "disabled" : ""}>${busyMode === "revert" ? "处理中…" : revertLabel}</button>
            </div>
          </div>
          ${it.summary ? `<div class="fd-item-sum md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(it.summary, { compact: true, enableWikiLinks: true }) : esc(it.summary)}</div>` : ""}
          ${annotatedBanner}
          ${evHtml}
          ${noteRowHtml}
        </div>
      `;
    }).join("");

    return `
      <section class="feed-diff-card">
        <div class="fd-head">
          <div>
            <div class="fd-title">周期记忆更新 · ${(batch.items || []).length} 条变化${tsLabel ? ` <span class="fd-ts">${esc(tsLabel)}</span>` : ""}</div>
            <div class="fd-sub">已自动生效，有误可批注或撤销</div>
          </div>
          <button type="button" class="md-btn md-btn--text md-btn--compact" data-fd-action="toggle-batch" data-batch-key="${esc(rk)}">${collapsed ? "展开" : "收起"}</button>
        </div>
        ${collapsed ? "" : `<div class="fd-list">${rowsHtml}</div>`}
      </section>
    `;
  }).join("");
}

function bindFeedDiffEvents(host) {
  if (!host || host.dataset.fdBound === "1") return;
  host.dataset.fdBound = "1";
  host.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-fd-action]");
    if (!btn) return;
    const action = btn.getAttribute("data-fd-action");
    const diffId = btn.getAttribute("data-diff-id") || "";
    if (action === "annotate" && diffId) {
      submitFeedDiffAnnotation(diffId);
    } else if (action === "revert" && diffId) {
      revertFeedDiff(diffId);
    } else if (action === "toggle-ev" && diffId) {
      FEED_DIFF_STATE.expandedEvidence[diffId] = !FEED_DIFF_STATE.expandedEvidence[diffId];
      renderFeedDiffSlot();
    } else if (action === "toggle-note" && diffId) {
      FEED_DIFF_STATE.editingNote[diffId] = !FEED_DIFF_STATE.editingNote[diffId];
      renderFeedDiffSlot();
      if (FEED_DIFF_STATE.editingNote[diffId]) {
        const inp = document.getElementById("fd_note_" + safeDomId(diffId));
        if (inp) inp.focus();
      }
    } else if (action === "toggle-batch") {
      const rk = btn.getAttribute("data-batch-key") || "";
      FEED_DIFF_STATE.collapsedBatches[rk] = !FEED_DIFF_STATE.collapsedBatches[rk];
      renderFeedDiffSlot();
    }
  });
  host.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target && e.target.hasAttribute("data-fd-input")) {
      e.preventDefault();
      submitFeedDiffAnnotation(e.target.getAttribute("data-fd-input") || "");
    } else if (e.key === "Escape" && e.target && e.target.hasAttribute("data-fd-input")) {
      e.preventDefault();
      const id = e.target.getAttribute("data-fd-input") || "";
      if (id) {
        FEED_DIFF_STATE.editingNote[id] = false;
        renderFeedDiffSlot();
      }
    }
  });
}

function renderFeedDiffSlot() {
  if (typeof renderTodayTopbarSlots === "function") {
    renderTodayTopbarSlots();
  }
  if (typeof renderTodayFeedSlot === "function") {
    renderTodayFeedSlot();
    return;
  }
  const host = document.getElementById("feed-diff-host");
  if (!host) return;
  host.innerHTML = renderFeedMemoryDiffsHtml();
  bindFeedDiffEvents(host);
}

// ==================== Scheduled Daily Consolidation Status Bar & Drawer (REC-122 / REC-123 / REC-179) ====================
const _DREAM_DISMISSED_CONFLICTS_KEY = "rawmemory_dream_dismissed_conflicts_v1";

function _loadDismissedDreamConflicts() {
  try {
    const raw = localStorage.getItem(_DREAM_DISMISSED_CONFLICTS_KEY);
    const arr = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(arr) ? arr.map(String) : []);
  } catch (_) {
    return new Set();
  }
}

function _saveDismissedDreamConflicts(setObj) {
  try {
    const arr = Array.from(setObj || []).slice(-100);
    localStorage.setItem(_DREAM_DISMISSED_CONFLICTS_KEY, JSON.stringify(arr));
  } catch (_) {}
}

function _dreamConflictKey(c) {
  const a = String((c && c.item_a && c.item_a.id) || "");
  const b = String((c && c.item_b && c.item_b.id) || "");
  return a && b ? [a, b].sort().join("|") : `${a}|${b}|${String((c && c.reason) || "")}`;
}

function _dreamProjectLabel(proj) {
  const p = String(proj || "").trim();
  if (!p || p.toLowerCase() === "global" || p === "unassigned") return "全局";
  return p;
}

function _readDreamSwitch(el, fallback) {
  if (!el) return fallback;
  if (el.tagName === "INPUT" && el.type === "checkbox") return Boolean(el.checked);
  return el.classList.contains("on") || el.getAttribute("aria-checked") === "true";
}

function _humanizeDreamModelLabel(rawModel) {
  const s = String(rawModel || "").trim();
  if (!s || s === "default" || s === "auto-low") return "";
  const isStage1 = /\(stage1-only\)/i.test(s);
  const base = s.replace(/\(stage1-only\)/gi, "").trim();
  const low = base.toLowerCase();
  let label = base;
  if (low === "default(low)") label = "轻度思考";
  else if (/^gemini[-_0-9.]*carbon[-_]?low$/i.test(low)) label = "Gemini 轻量档";
  else if (/^gemini[-_0-9.]*flash[-_]?lite/i.test(low)) label = "Gemini Flash Lite";
  else if (/^gemini[-_0-9.]*flash/i.test(low)) label = "Gemini Flash";
  else if (/^gpt[-_]?4o[-_]?mini/i.test(low)) label = "GPT-4o Mini";
  else if (/^claude.*haiku/i.test(low)) label = "Claude Haiku";
  else if (/^deepseek[-_]?chat/i.test(low)) label = "DeepSeek";
  return isStage1 ? `${label}（仅初筛）` : label;
}

function _buildDreamTimeOptions(selectedVal) {
  const norm = /^\d{2}:\d{2}$/.test(String(selectedVal || "")) ? String(selectedVal) : "23:30";
  const opts = [];
  for (let h = 0; h < 24; h++) {
    const hh = String(h).padStart(2, "0");
    opts.push(`${hh}:00`, `${hh}:30`);
  }
  if (!opts.includes(norm)) {
    opts.push(norm);
    opts.sort();
  }
  return opts.map((t) => `<option value="${esc(t)}" ${t === norm ? "selected" : ""}>${esc(t)}</option>`).join("");
}

const DREAM_CTRL_STATE = {
  loaded: false,
  loading: false,
  pendingForce: false,
  reqSeq: 0,
  data: null,
  runs: [],
  configError: false,
  saving: false,
  triggering: false,
  pollTimer: null,
  pollStartedAt: 0,
  pollTicks: 0,
  pollInFlight: false,
  pollVisHandler: null,
  lifecycle: null,
  lifecycleLoading: false,
  lifecyclePendingForce: false,
  lifecycleReqSeq: 0,
  lifecycleError: false,
  showLifecycle: false,
  lifecycleBusyId: "",
  // Unsaved preferences live only in this window, never in the route or local storage.
  draftFields: {},
  draftSchedule: null,
  draftEnabled: null,
  draftAutoTriage: null,
  dismissedConflictKeys: _loadDismissedDreamConflicts(),
};

function currentDreamLifecycle() {
  const snapshot = DREAM_CTRL_STATE.lifecycle;
  return STATE.maMdOnly && snapshot?.storage !== "markdown" ? null : snapshot;
}

async function loadDreamLifecycle(force) {
  if (typeof fetch !== "function") return;
  if (DREAM_CTRL_STATE.lifecycleLoading) {
    if (force) DREAM_CTRL_STATE.lifecyclePendingForce = true;
    return;
  }
  if (currentDreamLifecycle() && !force) return;
  DREAM_CTRL_STATE.lifecycleLoading = true;
  DREAM_CTRL_STATE.lifecyclePendingForce = false;
  DREAM_CTRL_STATE.lifecycleError = false;
  const seq = ++DREAM_CTRL_STATE.lifecycleReqSeq;
  try {
    const data = await _todayFetchJson("/api/v1/dream/lifecycle", { cache: "no-store" });
    if (seq !== DREAM_CTRL_STATE.lifecycleReqSeq) return;
    if (!data || (STATE.maMdOnly && data.storage !== "markdown")) throw new Error();
    DREAM_CTRL_STATE.lifecycle = data;
  } catch (_) {
    if (seq !== DREAM_CTRL_STATE.lifecycleReqSeq) return;
    DREAM_CTRL_STATE.lifecycle = null;
    DREAM_CTRL_STATE.lifecycleError = true;
  } finally {
    if (seq === DREAM_CTRL_STATE.lifecycleReqSeq) {
      DREAM_CTRL_STATE.lifecycleLoading = false;
      renderDreamStatusSlot();
      if (DREAM_CTRL_STATE.lifecyclePendingForce) {
        DREAM_CTRL_STATE.lifecyclePendingForce = false;
        loadDreamLifecycle(true);
      }
    }
  }
}

async function openDreamLifecycleFile(btn) {
  const { memId, fileHash, filePath } = btn.dataset;
  const snapshot = DREAM_CTRL_STATE.lifecycle;
  const fromTab = STATE.tab;
  if (!memId || !snapshot || snapshot.storage !== "markdown" || btn.disabled) return;
  btn.disabled = true;
  try {
    const index = await _todayFetchJson("/api/v2/md-memory/index?include_archived=true", { cache: "no-store" });
    if (STATE.tab !== fromTab || snapshot !== DREAM_CTRL_STATE.lifecycle) return;
    const hit = index.enabled && _maFlattenMdCards(index).find(c => c.id === memId);
    if (!hit || !hit.agent_visible || hit.status !== "active" || hit.rel_path.startsWith("archive/")
        || hit.sha256 !== fileHash || hit.rel_path !== filePath) {
      showToast(!hit || !hit.agent_visible || hit.status !== "active"
        ? "这份记忆已失效或不可用，请重新核对维护建议。"
        : "文件已移动或更新，请重新核对维护建议。");
      DREAM_CTRL_STATE.lifecycle = null;
      await loadDreamLifecycle(true);
      return;
    }
    if (_maMdDirty()) {
      showToast("请先在记忆库保存或取消正在编辑的草稿。");
      return;
    }
    STATE.maMdOnly = true;
    STATE.maMdIndex = index;
    STATE.maMdCardDetail = null;
    STATE.maMdBrowsing = false;
    navigateToMemoryItem(memId, hit.kind === "decision" ? "decision" : "memory");
  } catch (_) {
    if (STATE.tab === fromTab) showToast("暂时无法核对文件，请稍后重试。");
  } finally {
    btn.disabled = false;
  }
}

async function extendDreamLifecycleMemory(memoryId, opts) {
  if (!memoryId || DREAM_CTRL_STATE.lifecycleBusyId) return;
  DREAM_CTRL_STATE.lifecycleBusyId = memoryId;
  renderDreamStatusSlot();
  try {
    const data = await _todayFetchJson("/api/v1/dream/lifecycle/extend", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        memory_id: memoryId,
        extend_days: opts.extend_days || null,
        clear_ttl: Boolean(opts.clear_ttl),
        restore: opts.restore !== false,
      }),
    });
    if (data.lifecycle) DREAM_CTRL_STATE.lifecycle = data.lifecycle;
    showToast(opts.clear_ttl ? "已转为长期记忆" : (opts.extend_days ? `已顺延 ${opts.extend_days} 天` : "已恢复该记忆"));
    await Promise.all([
      loadFeedMemoryDiffs(true),
      typeof loadTodayPulse === "function" ? loadTodayPulse(true) : Promise.resolve(),
      refreshTimelineAndOverview(),
    ]);
  } catch (err) {
    showToast("操作失败：" + String(err.message || err));
  } finally {
    DREAM_CTRL_STATE.lifecycleBusyId = "";
    renderDreamStatusSlot();
  }
}

async function promoteDreamLifecycleMemory(memoryId, promote) {
  if (!memoryId || DREAM_CTRL_STATE.lifecycleBusyId) return;
  DREAM_CTRL_STATE.lifecycleBusyId = memoryId;
  renderDreamStatusSlot();
  try {
    const data = await _todayFetchJson("/api/v1/dream/lifecycle/promote", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ memory_id: memoryId, promote: Boolean(promote), dry_run: false }),
    });
    if (data.lifecycle) DREAM_CTRL_STATE.lifecycle = data.lifecycle;
    showToast(promote ? "已设为常驻记忆，新对话将自动优先带给 AI" : "已取消常驻，保留为普通记忆按需检索");
    await Promise.all([
      loadFeedMemoryDiffs(true),
      typeof loadTodayPulse === "function" ? loadTodayPulse(true) : Promise.resolve(),
      refreshTimelineAndOverview(),
    ]);
  } catch (err) {
    showToast("操作失败：" + String(err.message || err));
  } finally {
    DREAM_CTRL_STATE.lifecycleBusyId = "";
    renderDreamStatusSlot();
  }
}

const _DREAM_POLL_INTERVAL_MS = 3000;
const _DREAM_POLL_MAX_TICKS = 60;
const _DREAM_POLL_MAX_MS = 10 * 60 * 1000;

function _stopDreamPoll() {
  if (DREAM_CTRL_STATE.pollTimer) {
    clearInterval(DREAM_CTRL_STATE.pollTimer);
    DREAM_CTRL_STATE.pollTimer = null;
  }
  DREAM_CTRL_STATE.pollInFlight = false;
  DREAM_CTRL_STATE.pollTicks = 0;
  DREAM_CTRL_STATE.pollStartedAt = 0;
  if (DREAM_CTRL_STATE.pollVisHandler && typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", DREAM_CTRL_STATE.pollVisHandler);
    DREAM_CTRL_STATE.pollVisHandler = null;
  }
}

function _startDreamPoll(opts) {
  if (DREAM_CTRL_STATE.pollTimer) return;
  const o = (opts && typeof opts === "object") ? opts : {};
  const intervalMs = Number.isFinite(o.intervalMs) && o.intervalMs > 0 ? o.intervalMs : _DREAM_POLL_INTERVAL_MS;
  const maxTicks = Number.isFinite(o.maxTicks) && o.maxTicks > 0 ? Math.floor(o.maxTicks) : _DREAM_POLL_MAX_TICKS;
  const maxMs = Number.isFinite(o.maxMs) && o.maxMs > 0 ? o.maxMs : _DREAM_POLL_MAX_MS;

  DREAM_CTRL_STATE.pollStartedAt = Date.now();
  DREAM_CTRL_STATE.pollTicks = 0;
  DREAM_CTRL_STATE.pollInFlight = false;

  const tick = async () => {
    if (!DREAM_CTRL_STATE.pollTimer) return;
    const elapsed = Date.now() - DREAM_CTRL_STATE.pollStartedAt;
    if (elapsed >= maxMs || DREAM_CTRL_STATE.pollTicks >= maxTicks) {
      _stopDreamPoll();
      DREAM_CTRL_STATE.triggering = false;
      renderDreamStatusSlot();
      return;
    }
    if (typeof document !== "undefined" && document.hidden) return;
    if (DREAM_CTRL_STATE.pollInFlight) return;
    DREAM_CTRL_STATE.pollInFlight = true;
    DREAM_CTRL_STATE.pollTicks += 1;
    try {
      const d = await _todayFetchJson("/api/v1/dream/config", { maxRetries: 1 });
      if (!DREAM_CTRL_STATE.pollTimer) return;
      DREAM_CTRL_STATE.data = d;
      if (!d.running_now) {
        _stopDreamPoll();
        DREAM_CTRL_STATE.triggering = false;
        const last = d.last_manual_result || d.latest_run || {};
        if (last.status === "succeeded") {
          showToast("记忆整理完成，已同步最新变化");
        } else if (last.status === "skipped_empty") {
          showToast("没有需要整理的新记录。");
        } else if (last.status === "skipped_unconnected") {
          showToast("请先在「接入 AI」中连接助手，再整理记忆。");
        } else if (last.message || last.error_message) {
          showToast("整理结束：" + String(last.message || last.error_message));
        }
        await Promise.all([
          loadDreamControlStatus(true),
          loadDreamLifecycle(true),
          loadFeedMemoryDiffs(true),
          typeof loadTodayPulse === "function" ? loadTodayPulse(true) : Promise.resolve(),
          refreshTimelineAndOverview(),
        ]);
      } else if (
        DREAM_CTRL_STATE.pollTicks >= maxTicks
        || (Date.now() - DREAM_CTRL_STATE.pollStartedAt) >= maxMs
      ) {
        _stopDreamPoll();
        DREAM_CTRL_STATE.triggering = false;
        renderDreamStatusSlot();
      } else {
        renderDreamStatusSlot();
      }
    } catch (_) {
      if (
        DREAM_CTRL_STATE.pollTicks >= maxTicks
        || (Date.now() - DREAM_CTRL_STATE.pollStartedAt) >= maxMs
      ) {
        _stopDreamPoll();
        DREAM_CTRL_STATE.triggering = false;
        renderDreamStatusSlot();
      }
    } finally {
      DREAM_CTRL_STATE.pollInFlight = false;
    }
  };

  DREAM_CTRL_STATE.pollTimer = setInterval(() => { tick(); }, intervalMs);
  if (typeof document !== "undefined") {
    DREAM_CTRL_STATE.pollVisHandler = () => {
      if (!document.hidden && DREAM_CTRL_STATE.pollTimer) tick();
    };
    document.addEventListener("visibilitychange", DREAM_CTRL_STATE.pollVisHandler);
  }
}

async function loadDreamControlStatus(force) {
  if (force && typeof loadTodayPulse === "function") {
    loadTodayPulse(true);
  }
  if (force && typeof loadDreamLifecycle === "function") {
    loadDreamLifecycle(true);
  }
  if (typeof fetch !== "function") return;
  if (DREAM_CTRL_STATE.loading) {
    if (force) DREAM_CTRL_STATE.pendingForce = true;
    return;
  }
  if (DREAM_CTRL_STATE.loaded && !force) return;
  DREAM_CTRL_STATE.loading = true;
  DREAM_CTRL_STATE.pendingForce = false;
  const seq = ++DREAM_CTRL_STATE.reqSeq;
  try {
    const [cfgRes, runsRes] = await Promise.allSettled([
      _todayFetchJson("/api/v1/dream/config"),
      _todayFetchJson("/api/v1/dream/runs?limit=6"),
    ]);
    if (seq !== DREAM_CTRL_STATE.reqSeq) return;
    DREAM_CTRL_STATE.configError = cfgRes.status !== "fulfilled" || !cfgRes.value?.config;
    DREAM_CTRL_STATE.loaded = !DREAM_CTRL_STATE.configError;
    if (cfgRes.status === "fulfilled" && cfgRes.value) {
      DREAM_CTRL_STATE.data = cfgRes.value;
      if (DREAM_CTRL_STATE.data && DREAM_CTRL_STATE.data.running_now) {
        _startDreamPoll();
      }
    }
    if (runsRes.status === "fulfilled" && runsRes.value) {
      DREAM_CTRL_STATE.runs = Array.isArray(runsRes.value.runs) ? runsRes.value.runs : [];
    }
    renderDreamStatusSlot();
  } catch (_) {
    // Non-blocking: feed stays responsive even if dream control endpoint is unavailable.
  } finally {
    if (seq === DREAM_CTRL_STATE.reqSeq) {
      DREAM_CTRL_STATE.loading = false;
      if (DREAM_CTRL_STATE.pendingForce) {
        DREAM_CTRL_STATE.pendingForce = false;
        loadDreamControlStatus(true);
      }
    }
  }
}

async function loadDreamCuratorSkill(force) {
  if (typeof fetch !== "function") return;
  if (DREAM_CTRL_STATE.skillLoading) return;
  if (DREAM_CTRL_STATE.skillMarkdown && !force) return;
  DREAM_CTRL_STATE.skillLoading = true;
  renderDreamStatusSlot();
  try {
    const data = await _todayFetchJson("/api/v1/dream/skill");
    if (data && data.skill) {
      DREAM_CTRL_STATE.skillMarkdown = String(data.skill.raw_markdown || "");
      if (DREAM_CTRL_STATE.data) {
        DREAM_CTRL_STATE.data.curator_skill = {
          name: data.skill.name,
          version: data.skill.version,
          source_path: data.skill.source_path,
          is_user_override: data.skill.is_user_override,
          default_goal: data.skill.default_goal,
          model_policy: data.skill.model_policy,
        };
      }
    }
  } catch (err) {
    showToast("加载整理 Skill 失败：" + String(err.message || err));
  } finally {
    DREAM_CTRL_STATE.skillLoading = false;
    renderDreamStatusSlot();
  }
}

function _fmtDreamApiErr(detail, fallback) {
  if (!detail) return fallback;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d === "object" ? d.msg || JSON.stringify(d) : String(d))).filter(Boolean);
    return msgs.length ? msgs.join("；") : fallback;
  }
  return String(detail);
}

async function saveDreamCuratorSkill() {
  if (DREAM_CTRL_STATE.skillSaving) return;
  const ta = document.getElementById("dc_skill_editor_ta");
  const md = ta ? String(ta.value || "").trim() : "";
  if (md.length < 10) {
    showToast("Skill 内容过短（至少 10 个字符）");
    return;
  }
  // Preserve draft in state BEFORE re-render so a failed save never wipes user edits
  DREAM_CTRL_STATE.skillMarkdown = md;
  DREAM_CTRL_STATE.skillSaving = true;
  renderDreamStatusSlot();
  try {
    const data = await _todayFetchJson("/api/v1/dream/skill", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ markdown: md }),
    });
    DREAM_CTRL_STATE.skillMarkdown = String((data.skill && data.skill.raw_markdown) || md);
    showToast("已保存整理 Skill，新模型与提取约束立即生效");
    await loadDreamControlStatus(true);
    if (typeof loadSkillsLibrary === "function") loadSkillsLibrary(true);
  } catch (err) {
    const detail = (err && err.body && err.body.detail !== undefined) ? err.body.detail : (err && err.detail);
    showToast("保存 Skill 失败：" + _fmtDreamApiErr(detail, String((err && err.message) || err || "保存 Skill 失败")));
  } finally {
    DREAM_CTRL_STATE.skillSaving = false;
    renderDreamStatusSlot();
  }
}

async function resetDreamCuratorSkill() {
  if (DREAM_CTRL_STATE.skillSaving) return;
  DREAM_CTRL_STATE.skillSaving = true;
  renderDreamStatusSlot();
  try {
    const data = await _todayFetchJson("/api/v1/dream/skill/reset", { method: "POST" });
    DREAM_CTRL_STATE.skillMarkdown = String((data.skill && data.skill.raw_markdown) || "");
    showToast("已恢复默认整理 Skill");
    await loadDreamControlStatus(true);
    if (typeof loadSkillsLibrary === "function") loadSkillsLibrary(true);
  } catch (err) {
    showToast("恢复默认失败：" + _todayErrMsg(err, "恢复默认失败"));
  } finally {
    DREAM_CTRL_STATE.skillSaving = false;
    renderDreamStatusSlot();
  }
}

async function triggerDreamRunNow() {
  if (DREAM_CTRL_STATE.triggering) return;
  const goalEl = document.getElementById("dc_extraction_goal");
  const goalVal = goalEl ? String(goalEl.value || "").trim() : "";
  DREAM_CTRL_STATE.triggering = true;
  renderDreamStatusSlot();
  try {
    const body = { force: true, dry_run: false };
    if (goalVal) body.goal = goalVal;
    const data = await _todayFetchJson("/api/v1/dream/run-now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    showToast(data.message || "已启动后台记忆整理…");
    if (DREAM_CTRL_STATE.data) DREAM_CTRL_STATE.data.running_now = true;
    _startDreamPoll();
    renderDreamStatusSlot();
  } catch (err) {
    DREAM_CTRL_STATE.triggering = false;
    showToast("触发失败：" + String(err.message || err));
    renderDreamStatusSlot();
  }
}

async function saveDreamSettingsForm() {
  if (DREAM_CTRL_STATE.saving) return;
  const enabledEl = document.getElementById("dc_enabled");
  const modeEl = document.getElementById("dc_runner_mode");
  const goalEl = document.getElementById("dc_extraction_goal");
  const timeEl = document.getElementById("dc_time");
  const triageEl = document.getElementById("dc_auto_triage");
  const baseUrlEl = document.getElementById("dc_oai_url");
  const modelEl = document.getElementById("dc_oai_model");
  const keyEnvEl = document.getElementById("dc_oai_env");

  const timeVal = (timeEl && timeEl.value ? timeEl.value : "23:30").split(":");
  const hour = Math.max(0, Math.min(23, Number(timeVal[0] || 23)));
  const minute = Math.max(0, Math.min(59, Number(timeVal[1] || 30)));
  const curTier = String(((DREAM_CTRL_STATE.data || {}).config || {}).model_tier || "skill_auto");
  const nextTier = (curTier === "standard" || curTier === "tiered") ? curTier : "skill_auto";
  const payload = {
    enabled: _readDreamSwitch(enabledEl, true),
    runner_mode: modeEl ? modeEl.value : "auto",
    model_tier: nextTier,
    extraction_goal: goalEl ? goalEl.value.trim() : "",
    schedule_hour: hour,
    schedule_minute: minute,
    auto_triage_noise: _readDreamSwitch(triageEl, true),
  };
  const scheduler = DREAM_CTRL_STATE.data?.scheduler;
  if (scheduler?.app_schedule) {
    // Bind the action to the form that was rendered, even if another window
    // saved settings while this form was open.
    const previous = DREAM_CTRL_STATE.draftSchedule || enabledEl?.dataset;
    payload.schedule_revision = previous?.scheduleRevision;
    const wasOn = previous?.scheduleEnabled === "true";
    if (DREAM_CTRL_STATE.draftEnabled !== null && wasOn !== payload.enabled) {
      payload.schedule_action = payload.enabled ? "enable" : "pause";
    } else if (wasOn && timeEl && !timeEl.disabled && previous.scheduleTime !== timeEl.value) {
      payload.schedule_action = "reschedule";
    } else {
      delete payload.enabled;
      delete payload.schedule_hour;
      delete payload.schedule_minute;
    }
  }
  if (baseUrlEl || modelEl || keyEnvEl) {
    payload.openai_compat = {
      base_url: baseUrlEl ? baseUrlEl.value.trim() : "",
      model: modelEl ? modelEl.value.trim() : "",
      api_key_env: keyEnvEl ? keyEnvEl.value.trim() : "",
    };
  }

  DREAM_CTRL_STATE.saving = true;
  renderDreamStatusSlot();
  try {
    const data = await _todayFetchJson("/api/v1/dream/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    DREAM_CTRL_STATE.data = { ...(DREAM_CTRL_STATE.data || {}), ...data };
    clearDreamSettingsDraft();
    showToast(scheduler?.app_schedule && !payload.schedule_action ? "已保存整理偏好，定时任务未变" : "已保存每日自动整理设置");
    await loadDreamControlStatus(true);
  } catch (err) {
    if (scheduler?.app_schedule && err?.status === 409) {
      DREAM_CTRL_STATE.draftEnabled = null;
      DREAM_CTRL_STATE.draftSchedule = null;
      delete DREAM_CTRL_STATE.draftFields.dc_time;
      await loadDreamControlStatus(true);
    }
    showToast("保存失败：" + String(err.message || err));
  } finally {
    DREAM_CTRL_STATE.saving = false;
    renderDreamStatusSlot();
  }
}

function _fmtDreamTs(ms) {
  if (!ms) return "";
  try {
    return new Date(ms).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  } catch (_) {
    return "";
  }
}

function renderDreamLifecycleSectionHtml() {
  const lc = currentDreamLifecycle();
  const files = lc && lc.storage === "markdown";
  const counts = (lc && lc.counts) || {};
  const expSoon = (lc && lc.expiring_soon) || [];
  const expRecent = (lc && lc.expired_recent) || [];
  const allConflicts = (lc && lc.conflict_candidates) || [];
  const dismissedSet = DREAM_CTRL_STATE.dismissedConflictKeys instanceof Set
    ? DREAM_CTRL_STATE.dismissedConflictKeys
    : new Set();
  const conflicts = allConflicts.filter((c) => !dismissedSet.has(_dreamConflictKey(c)));
  const visibleConflictCount = allConflicts.length ? conflicts.length : Number(counts.conflict_candidates || 0);
  const procCands = (lc && lc.procedural_candidates) || [];
  const procActive = (lc && lc.procedural_active) || [];

  const summaryParts = [];
  if (counts.expiring_soon) summaryParts.push(`即将到期 ${counts.expiring_soon}`);
  if (counts.expired_recent) summaryParts.push(`已归档 ${counts.expired_recent}`);
  if (visibleConflictCount) summaryParts.push(`冲突 ${visibleConflictCount}`);
  if (counts.procedural_candidates) summaryParts.push(`${files ? "反复提及" : "建议常驻"} ${counts.procedural_candidates}`);
  if (counts.procedural_active) summaryParts.push(`${files ? "工作流" : "常驻记忆"} ${counts.procedural_active}`);
  const summaryTxt = DREAM_CTRL_STATE.lifecycleError ? "暂时无法加载"
    : !lc ? "加载中…" : (summaryParts.length ? summaryParts.join(" · ") : "状态良好");

  let bodyHtml = "";
  if (DREAM_CTRL_STATE.showLifecycle) {
    const sections = [];
    const busyId = DREAM_CTRL_STATE.lifecycleBusyId;
    const fileButton = (m, label = "打开文件") => `<button type="button"
      class="md-btn md-btn--outlined md-btn--compact" data-dc-action="lc-open-file"
      aria-label="${esc(label + " · " + (m.title || "Markdown 记忆"))}"
      data-mem-id="${esc(m.id || m.memory_id)}" data-file-hash="${esc(m.sha256)}"
      data-file-path="${esc(m.rel_path)}">${esc(label)}</button>`;

    if (expSoon.length) {
      sections.push(`
        <div class="dc-lc-group">
          <div class="dc-lc-group-title">即将到期（7 天内）</div>
          ${expSoon.slice(0, 6).map((m) => `
            <div class="dc-lc-row">
              <div class="dc-lc-main">
                <span class="dc-lc-name">${esc(_homeHumanTitle(m.title || "", m.snippet || m.body || ""))}</span>
                <span class="dc-lc-meta">剩余 ${Number(m.days_remaining || 0)} 天 · ${esc(_dreamProjectLabel(m.project))}</span>
              </div>
              <div class="dc-lc-acts">
                ${files ? fileButton(m) : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="lc-extend" data-mem-id="${esc(m.id)}" ${busyId === m.id ? "disabled" : ""}>延 7 天</button>
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="lc-clear-ttl" data-mem-id="${esc(m.id)}" ${busyId === m.id ? "disabled" : ""}>转长期</button>`}
              </div>
            </div>`).join("")}
        </div>`);
    }

    if (expRecent.length) {
      sections.push(`
        <div class="dc-lc-group">
          <div class="dc-lc-group-title">已过期 / 久未用到</div>
          ${expRecent.slice(0, 6).map((m) => `
            <div class="dc-lc-row">
              <div class="dc-lc-main">
                <span class="dc-lc-name">${esc(_homeHumanTitle(m.title || "", m.snippet || m.body || ""))}</span>
                <span class="dc-lc-meta">${m.decay_reason === "ttl_expired" ? "已到期" : "久未用"} · ${esc(_dreamProjectLabel(m.project))}</span>
              </div>
              <div class="dc-lc-acts">
                <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-dc-action="lc-restore" data-mem-id="${esc(m.id)}" ${busyId === m.id ? "disabled" : ""}>恢复生效</button>
              </div>
            </div>`).join("")}
        </div>`);
    }

    if (conflicts.length) {
      sections.push(`
        <div class="dc-lc-group">
          <div class="dc-lc-group-title">待确认冲突</div>
          ${conflicts.slice(0, 5).map((c) => {
            const itemA = c.item_a || {};
            const itemB = c.item_b || {};
            const titleA = _homeHumanTitle(itemA.title || "", itemA.snippet || "");
            const titleB = _homeHumanTitle(itemB.title || "", itemB.snippet || "");
            const matchingTitle = files && titleA === titleB && itemA.snippet && itemB.snippet;
            const excerpt = item => String(item.snippet).replace(/\s+/g, " ").trim().slice(0, 28);
            const projLbl = _dreamProjectLabel(c.project);
            const cKey = _dreamConflictKey(c);
            const targetId = String(itemA.id || itemB.id || "");
            const targetKind = String(itemA.id ? (itemA.kind || "memory") : (itemB.kind || "memory"));
            return `
            <div class="dc-lc-row" data-conflict-key="${esc(cKey)}">
              <div class="dc-lc-main">
                <span class="dc-lc-name">${matchingTitle ? esc(titleA) : esc(titleA) + " ↔ " + esc(titleB)}</span>
                ${matchingTitle ? `<span class="dc-lc-meta">① ${esc(excerpt(itemA))}　② ${esc(excerpt(itemB))}</span>` : ""}
                <span class="dc-lc-meta">${esc(c.reason || "存在潜在冲突")} · ${esc(projLbl)}</span>
              </div>
              <div class="dc-lc-acts">
                ${files ? fileButton(itemA, "第一条") + fileButton(itemB, "第二条") : targetId ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="lc-inspect-conflict" data-mem-id="${esc(targetId)}" data-kind="${esc(targetKind)}" data-peer-title="${esc(titleB)}">查看</button>` : ""}
                <button type="button" class="md-btn md-btn--text md-btn--compact" data-dc-action="lc-dismiss-conflict" data-conflict-key="${esc(cKey)}">忽略</button>
              </div>
            </div>`;
          }).join("")}
        </div>`);
    }

    if (procCands.length) {
      sections.push(`
        <div class="dc-lc-group">
          <div class="dc-lc-group-title">${files ? "反复提及的偏好" : "建议设为常驻记忆"}</div>
          <div class="dc-lc-hint">${files ? "打开对应文件，核对内容和原文后可修改类型。" : "多天被反复提及，可核对后设为常驻。"}</div>
          ${procCands.slice(0, 5).map((c) => `
            <div class="dc-lc-row">
              <div class="dc-lc-main">
                <span class="dc-lc-name">${esc(_homeHumanTitle(c.title || "", c.snippet || c.body || ""))}</span>
                <span class="dc-lc-meta">跨 ${Number(c.distinct_days || 0)} 天出现 · 关联 ${Number(c.distinct_evidence_count || 0)} 条原文</span>
              </div>
              <div class="dc-lc-acts">
                ${files ? fileButton(c) : `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-dc-action="lc-promote" data-mem-id="${esc(c.memory_id)}" ${busyId === c.memory_id ? "disabled" : ""}>设为常驻</button>`}
              </div>
            </div>`).join("")}
        </div>`);
    }

    if (procActive.length) {
      sections.push(`
        <div class="dc-lc-group">
          <div class="dc-lc-group-title">${files ? "工作流" : "已常驻的记忆"}</div>
          ${procActive.slice(0, 6).map((p) => `
            <div class="dc-lc-row">
              <div class="dc-lc-main">
                <span class="dc-lc-name">${esc(_homeHumanTitle(p.title || "", p.snippet || p.body || ""))}</span>
                <span class="dc-lc-meta">${esc(_dreamProjectLabel(p.project))}</span>
              </div>
              <div class="dc-lc-acts">
                ${files ? fileButton(p) : `<button type="button" class="md-btn md-btn--danger md-btn--compact" data-dc-action="lc-demote" data-mem-id="${esc(p.memory_id || p.id)}" ${busyId === (p.memory_id || p.id) ? "disabled" : ""}>取消常驻</button>`}
              </div>
            </div>`).join("")}
        </div>`);
    }

    const empty = DREAM_CTRL_STATE.lifecycleError
      ? '<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="lc-retry">重新加载维护建议</button>'
      : `<div class="dc-lc-empty">${lc ? "暂无待处理建议。" : "正在核对记忆…"}</div>`;
    bodyHtml = `<div class="dc-lc-body">${sections.length ? sections.join("") : empty}</div>`;
  }

  const lcChevSvg = DREAM_CTRL_STATE.showLifecycle
    ? `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-1.5px;margin-left:2px;"><polyline points="6 9 12 15 18 9"/></svg>`
    : `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-1.5px;margin-left:2px;"><polyline points="9 18 15 12 9 6"/></svg>`;
  return `
    <div class="dc-lifecycle">
      <button type="button" class="dc-lc-toggle" data-dc-action="toggle-lifecycle">
        <span>记忆维护建议</span>
        <span class="dc-lc-summary">${esc(summaryTxt)} ${lcChevSvg}</span>
      </button>
      ${bodyHtml}
    </div>`;
}

function _appScheduleWarning(sched) {
  if (sched.app_schedule === "conflict") return "检测到其他版本或已修改的定时任务，请在原安装版本中管理。";
  if (sched.app_schedule === "unavailable") return "无法验证当前应用或定时任务，请检查安装位置和文件权限。";
  return "";
}

function renderDreamHeaderPillHtml() {
  const d = DREAM_CTRL_STATE.data;
  const cfg = d?.config || {};
  const sched = (d && d.scheduler) || {};
  const runnersInfo = (d && d.runners) || {};
  const latest = (d && d.latest_run) || null;
  const isRunning = Boolean((d && d.running_now) || DREAM_CTRL_STATE.triggering);
  const hasAuto = d ? Boolean(runnersInfo.has_automated_runner) : true;
  const timeVal = sched.schedule_label || `${String(cfg.schedule_hour ?? 23).padStart(2, "0")}:${String(cfg.schedule_minute ?? 30).padStart(2, "0")}`;
  const hasErr = Boolean(!isRunning && latest && ["failed", "timeout", "auth_required", "rate_limited", "runner_missing"].includes(latest.status));

  let dotCls = cfg.enabled && hasAuto && !sched.privacy_paused && !hasErr ? "ok" : "amber";
  let label = `${timeVal} 自动整理`;
  if (!d?.config || DREAM_CTRL_STATE.configError) {
    label = "自动整理";
    dotCls = "";
  } else if (isRunning) {
    dotCls = "accent";
    label = "整理中…";
  } else if (_appScheduleWarning(sched)) {
    label = "定时任务待确认";
  } else if (sched.app_schedule === "off") {
    label = "未开启定时整理";
  } else if (sched.privacy_paused) {
    label = "自动整理已顺延";
  } else if (!cfg.enabled) {
    label = "自动整理已暂停";
  }

  return `
    <button
      type="button"
      class="hb-sched-pill"
      data-dc-action="open-settings"
      title="前往设置 · 自动整理"
    >
      <span class="hb-dot ${dotCls}"></span>
      <span class="tnum">${esc(label)}</span>
    </button>
  `;
}

function _humanizeDreamRunnerLabel(raw) {
  const s = String(raw || "").trim();
  if (!s) return "本地 AI 工具";
  const lower = s.toLowerCase();
  if (lower === "manual") return "手动触发";
  if (lower === "openai_compat") return "自定义模型";
  if (lower === "claude" || lower === "claude_cli" || lower === "claude-cli") return "Claude";
  if (lower === "claude_code" || lower === "claude-code") return "Claude Code";
  if (lower === "codex" || lower === "codex_cli" || lower === "codex-cli") return "Codex";
  if (lower === "gemini" || lower === "gemini_cli" || lower === "gemini-cli") return "Gemini";
  if (lower === "cursor") return "Cursor";
  if (lower === "opencode") return "OpenCode";
  if (lower === "ollama") return "Ollama";
  if (lower === "antigravity-cli") return "Antigravity CLI";
  if (lower === "agy" || lower === "antigravity") return "Antigravity";
  if (lower === "local-runner" || lower === "local_runner" || lower === "local-ai") {
    return "本地 AI 工具";
  }
  if (/runner/i.test(s)) {
    const cleaned = s.replace(/\bcli\s*runner\b|\brunner\b/gi, "").replace(/[-_\s]+$/g, "").trim();
    if (!cleaned) return "本地 AI 工具";
    if (!/\s/.test(cleaned)) return _humanizeDreamRunnerLabel(cleaned);
    return cleaned.replace(/\bagy\b/gi, "Antigravity");
  }
  return s;
}

function _sanitizeDreamRunText(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  if (!/\s/.test(s)) {
    const direct = _humanizeDreamRunnerLabel(s);
    if (direct !== s) return direct;
  }
  return s
    .replace(/\bCLI\s*Runner\b/gi, "本地 AI 工具")
    .replace(/\bRunner\b/gi, "本地 AI 工具")
    .replace(/\bagy\b/gi, "Antigravity")
    .replace(/\bclaude_code\b/gi, "Claude Code")
    .replace(/\bclaude\b/g, "Claude")
    .replace(/\bcodex\b/g, "Codex")
    .replace(/Antigravity\s+本地 AI 工具/g, "Antigravity")
    .replace(/本地 AI\s+本地 AI 工具/g, "本地 AI 工具");
}

function renderDreamStatusHtml() {
  if (DREAM_CTRL_STATE.configError && !DREAM_CTRL_STATE.loaded) {
    return '<div class="empty" role="status">未能读取自动整理设置。<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="retry-config">重新加载</button></div>';
  }
  const d = DREAM_CTRL_STATE.data;
  if (!d || !d.config) {
    return `<section class="dream-strip hb-settings-card"><div class="dc-drawer"><div style="font-size:12.5px;color:var(--muted);">正在加载整理设置…</div></div></section>`;
  }
  const cfg = d.config;
  const sched = d.scheduler || {};
  const scheduleWarning = _appScheduleWarning(sched);
  const runnersInfo = d.runners || {};
  const runners = Array.isArray(runnersInfo.runners) ? runnersInfo.runners : [];
  const latest = d.latest_run || null;
  const latestOk = d.latest_succeeded_run || null;
  const isRunning = Boolean(d.running_now || DREAM_CTRL_STATE.triggering);
  const activeRunnerLabel = _humanizeDreamRunnerLabel(runnersInfo.active_runner || "manual");
  const recommendedRunnerLabel = _humanizeDreamRunnerLabel(runnersInfo.recommended_runner || "manual");
  const hasAuto = Boolean(runnersInfo.has_automated_runner);

  let dotCls = cfg.enabled && hasAuto ? "ok" : "amber";
  let statusLine = "";
  if (isRunning) {
    dotCls = "accent";
    statusLine = `正在整理记忆（${esc(activeRunnerLabel)}）…`;
  } else if (scheduleWarning) {
    statusLine = "定时任务待确认";
  } else if (sched.app_schedule === "off") {
    statusLine = "未开启定时整理";
  } else if (sched.privacy_paused) {
    dotCls = "amber";
    statusLine = "采集处于隐私暂停态，自动整理已顺延";
  } else if (!cfg.enabled) {
    dotCls = "amber";
    statusLine = "每日自动整理已暂停";
  } else if (!hasAuto) {
    dotCls = "amber";
    statusLine = "未检测到可用的本机 AI 工具";
  } else {
    const lastPart = latestOk
      ? `上次整理 ${_fmtDreamTs(latestOk.finished_at || latestOk.started_at)}`
      : "尚未运行自动整理";
    const nextPart = `每日 ${esc(sched.schedule_label || "23:30")} 自动整理`;
    statusLine = `${lastPart} · ${nextPart}`;
  }

  const errHint =
    !isRunning && latest && ["failed", "timeout", "auth_required", "rate_limited", "runner_missing"].includes(latest.status)
      ? `<div class="dc-err-banner">最近一次整理异常：${esc(_sanitizeDreamRunText(latest.error_message) || "请检查 AI 工具登录状态")}</div>`
      : "";

  const timeVal = `${String(cfg.schedule_hour ?? 23).padStart(2, "0")}:${String(cfg.schedule_minute ?? 30).padStart(2, "0")}`;
  const modelTier = String(cfg.model_tier || "skill_auto");
  const tierShortMap = {
    skill_auto: "自主规划",
    lightweight: "轻量档",
    tiered: "双层协同",
    standard: "主力档",
  };
  const tierPillSuffix = tierShortMap[modelTier] ? ` · ${tierShortMap[modelTier]}` : "";
  const skillMeta = d.curator_skill || {};
  const skillPolicy = skillMeta.model_policy || runnersInfo.skill_policy || {};
  const defaultGoalTxt = String(skillMeta.default_goal || "均衡覆盖各活跃数据源，低成本提炼长期偏好、决策与工作流。");
  const activeRunnerObj = runners.find((r) => r && r.kind === runnersInfo.active_runner) || null;
  const activeLightModel = activeRunnerObj && activeRunnerObj.lightweight_model && activeRunnerObj.lightweight_model !== "auto-low"
    ? activeRunnerObj.lightweight_model
    : "";
  const activeLightModelLabel = _humanizeDreamModelLabel(activeLightModel);
  const routeTxt = skillPolicy.default_route === "strong"
    ? "优先主力档"
    : (activeLightModelLabel ? `优先云端轻量档（${activeLightModelLabel}）` : "优先云端轻量档");
  const escAllow = !(skillPolicy.escalation_policy && skillPolicy.escalation_policy.allow_strong_escalation === false);
  const policySummary = modelTier === "standard"
    ? "当前已通过配置锁定主力档（未受 Skill 轻量约束）"
    : `${routeTxt} · ${escAllow ? "仅高冲突时允许按需升级" : "严格锁定轻量档不升级"}`;
  const oai = cfg.openai_compat || {};
  const showOai = (DREAM_CTRL_STATE.draftFields.dc_runner_mode || cfg.runner_mode) === "openai_compat";

  const runsHtml = (DREAM_CTRL_STATE.runs || []).length
    ? `<div class="dc-runs">
         <div class="dc-runs-title">近期运行记录</div>
         ${DREAM_CTRL_STATE.runs.slice(0, 5).map((r) => {
           const stMap = {
             succeeded: "完成",
             skipped_empty: "无新增",
             running: "运行中",
             failed: "失败",
             timeout: "超时",
             auth_required: "需登录",
             runner_missing: "助手不可用",
             skipped_unconnected: "未连接助手",
             rate_limited: "限流",
           };
           const stLbl = stMap[r.status] || r.status;
           const delta =
             r.status === "succeeded"
               ? `+${r.memories_added || 0} 记忆 / +${r.decisions_added || 0} 决策`
               : _sanitizeDreamRunText(r.error_message || r.summary || "");
           const runnerLbl = _humanizeDreamRunnerLabel(r.runner_kind || "");
           const runTierLbl = r.model_tier && tierShortMap[r.model_tier] ? tierShortMap[r.model_tier] : "";
           const rawModelUsed = String(r.model_used || "").trim();
           const runModelTxt = _humanizeDreamModelLabel(rawModelUsed);
           const totalTok = Number(r.input_tokens || 0) + Number(r.output_tokens || 0);
           const tokTxt = totalTok > 0
             ? (totalTok >= 10000
                 ? `约 ${(totalTok / 10000).toFixed(1)} 万字`
                 : (totalTok >= 1000 ? `约 ${(totalTok / 1000).toFixed(1)} 千字` : `约 ${totalTok} 字`))
             : "";
           const dedupTier = (runTierLbl && runModelTxt && runModelTxt.includes(runTierLbl)) ? "" : runTierLbl;
           const modelBadge = [dedupTier, runModelTxt, tokTxt].filter(Boolean).join(" · ");
           const planSum = String(r.plan_summary || "").trim();
           return `<div class="dc-run-row" title="${esc(planSum || delta)}">
             <span class="mono">${esc(_fmtDreamTs(r.started_at))}</span>
             <span class="dc-run-tag ${r.status === "succeeded" ? "ok" : (r.status === "skipped_empty" ? "" : "warn")}">${esc(stLbl)}</span>
             <span class="dc-run-runner">${esc(runnerLbl)}</span>
             ${modelBadge ? `<span class="dc-run-tag">${esc(modelBadge)}</span>` : ""}
             <span class="dc-run-desc">${esc(delta)}</span>
           </div>`;
         }).join("")}
       </div>`
    : "";

  const skillEditorHtml = DREAM_CTRL_STATE.showSkillEditor
    ? `<div class="dc-skill-editor">
         <textarea id="dc_skill_editor_ta" class="dc-skill-ta" rows="12" ${DREAM_CTRL_STATE.skillLoading ? "disabled" : ""}>${esc(DREAM_CTRL_STATE.skillLoading ? "正在读取 Skill…" : (DREAM_CTRL_STATE.skillMarkdown || ""))}</textarea>
         <div class="dc-skill-editor-foot">
           <span class="dc-field-hint">修改顶部「模型策略」区块可调整各工具的模型约束，修改正文可自定义提取原则，保存后立即生效。</span>
           <div style="display:flex;gap:6px;">
             ${skillMeta.is_user_override ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="reset-skill" ${DREAM_CTRL_STATE.skillSaving ? "disabled" : ""}>恢复默认</button>` : ""}
             <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="save-skill" ${DREAM_CTRL_STATE.skillSaving ? "disabled" : ""}>${DREAM_CTRL_STATE.skillSaving ? "保存中…" : "保存 Skill"}</button>
           </div>
         </div>
       </div>`
    : "";

  const isEnabledOn = DREAM_CTRL_STATE.draftEnabled !== null ? Boolean(DREAM_CTRL_STATE.draftEnabled) : Boolean(cfg.enabled);
  const isTriageOn = DREAM_CTRL_STATE.draftAutoTriage !== null ? Boolean(DREAM_CTRL_STATE.draftAutoTriage) : Boolean(cfg.auto_triage_noise);

  const hasDraft = Object.keys(DREAM_CTRL_STATE.draftFields).length > 0 ||
    DREAM_CTRL_STATE.draftEnabled !== null || DREAM_CTRL_STATE.draftAutoTriage !== null;
  const drawerHtml = `<div class="dc-drawer">
       <div class="dc-form-grid" ${DREAM_CTRL_STATE.saving ? "inert" : ""}>
         <label class="dc-chk-row">
           <button
             id="dc_enabled"
             ${sched.app_schedule ? `data-schedule-revision="${esc(sched.schedule_revision)}" data-schedule-enabled="${Boolean(cfg.enabled)}" data-schedule-time="${esc(timeVal)}"` : ""}
             ${scheduleWarning ? "disabled" : ""}
             type="button"
             class="md-switch ${isEnabledOn ? "on" : ""}"
             role="switch"
             aria-checked="${isEnabledOn ? "true" : "false"}"
             aria-label="开启每日定时整理"
             data-dc-action="toggle-switch"
           ></button>
           <span>${sched.app_schedule ? "开启每日定时整理（退出应用后也会调用所选助手或模型）" : "开启每日定时整理（电脑休眠错过时，唤醒后自动补跑）"}</span>
         </label>
         <label class="dc-chk-row">
           <button
             id="dc_auto_triage"
             type="button"
             class="md-switch ${isTriageOn ? "on" : ""}"
             role="switch"
             aria-checked="${isTriageOn ? "true" : "false"}"
             aria-label="自动忽略无意义切屏与随手浏览"
             data-dc-action="toggle-switch"
           ></button>
           <span>自动忽略无意义切屏与随手浏览（原始记录仍保留可搜）</span>
         </label>
         <div class="dc-field">
           <label for="dc_time">每日运行时间</label>
           <select id="dc_time" aria-label="每日运行时间" ${sched.app_schedule && (!isEnabledOn || scheduleWarning) ? "disabled" : ""}>
             ${_buildDreamTimeOptions(timeVal)}
           </select>
         </div>
         <div class="dc-field">
           <label for="dc_runner_mode">整理使用的 AI 工具</label>
           <select id="dc_runner_mode" data-dc-select="runner">
             <option value="auto" ${cfg.runner_mode === "auto" ? "selected" : ""}>自动选择已连接的本机助手（当前：${esc(recommendedRunnerLabel)}）</option>
             ${runners.map((r) => `<option value="${esc(r.kind)}" ${cfg.runner_mode === r.kind ? "selected" : ""}>${esc(_sanitizeDreamRunText(r.label || _humanizeDreamRunnerLabel(r.kind)))}${r.ready ? " ✓" : "（未就绪）"}</option>`).join("")}
           </select>
         </div>
         <div class="dc-field dc-field--wide">
           <label for="dc_extraction_goal">记忆提取目标（Agent 将据此自主构造每轮提取方案）</label>
           <input id="dc_extraction_goal" type="text" value="${esc(cfg.extraction_goal || "")}" placeholder="${esc(defaultGoalTxt)}" />
           <span class="dc-field-hint">留空则按整理 Skill 的默认目标运行；也可随时写一句自然语言重点（如“优先沉淀本周产品决策与 Obsidian 积压”）。</span>
         </div>
         <div class="dc-field dc-field--wide">
           <div class="dc-skill-bar">
             <div class="dc-skill-bar-info">
               <span class="dc-skill-bar-title">模型与提取约束由整理 Skill 管理${skillMeta.is_user_override ? " · 已自定义" : ""}</span>
               <span class="dc-field-hint">${esc(policySummary)}</span>
             </div>
             <div style="display:flex;gap:6px;flex:none;">
               <button type="button" class="md-btn md-btn--text md-btn--compact" data-dc-action="open-skills-center">全部 Skills →</button>
               <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-action="toggle-skill-editor">${DREAM_CTRL_STATE.showSkillEditor ? "收起 Skill" : "查看 / 编辑 Skill"}</button>
             </div>
           </div>
           ${skillEditorHtml}
         </div>
         <div class="dc-field dc-field--wide dc-oai-row" style="${showOai ? "" : "display:none;"}">
           <label>云端轻量模型一键填充（密钥仅读取环境变量，绝不落盘）</label>
           <div class="dc-oai-presets">
             <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-preset="gemini-flash">Gemini Flash</button>
             <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-preset="openai-mini">OpenAI Mini</button>
             <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dc-preset="deepseek">DeepSeek</button>
           </div>
         </div>
         <div class="dc-field dc-oai-row" style="${showOai ? "" : "display:none;"}">
           <label for="dc_oai_url">自定义模型接口地址（兼容 OpenAI）</label>
           <input id="dc_oai_url" type="text" value="${esc(oai.base_url || "")}" placeholder="如 https://generativelanguage.googleapis.com/v1beta/openai" />
         </div>
         <div class="dc-field dc-oai-row" style="${showOai ? "" : "display:none;"}">
           <label for="dc_oai_model">模型名称与环境变量 Key（不保存明文密钥）</label>
           <div class="dc-model-inputs">
             <input id="dc_oai_model" type="text" value="${esc(oai.model || "")}" placeholder="如 gemini-2.5-flash" />
             <input id="dc_oai_env" type="text" value="${esc(oai.api_key_env || "")}" placeholder="环境变量名，如 GEMINI_API_KEY" />
           </div>
         </div>
       </div>
       <div class="dc-drawer-foot">
         <span class="dc-sched-note">${sched.app_schedule
           ? (scheduleWarning || (cfg.enabled ? "已保存定时时间，运行权限可在 macOS 后台项目中查看。" : "打开定时开关并保存后，才会添加后台任务。"))
           : sched.launchagent_installed && cfg.enabled
           ? "✓ 每日后台定时已生效"
           : (!cfg.enabled
             ? "每日定时整理已暂停（开启上方开关并保存即可启用）"
             : (sched.engine_host_mode === "app-owned"
               ? "点击「保存设置」立即启用后台每日定时"
               : "点击「保存设置」启用 macOS 后台每日定时"))}</span>
         <div style="display:flex;gap:6px;">
           <button type="button" class="md-btn md-btn--text md-btn--compact" data-dc-action="discard-settings" ${hasDraft && !DREAM_CTRL_STATE.saving ? "" : "hidden"}>放弃修改</button>
           <button type="button" class="md-btn md-btn--filled md-btn--compact" data-dc-action="save-settings" ${DREAM_CTRL_STATE.saving ? "disabled" : ""}>${DREAM_CTRL_STATE.saving ? "保存中…" : "保存设置"}</button>
         </div>
       </div>
       ${renderDreamLifecycleSectionHtml()}
       ${runsHtml}
     </div>`;

  return `
    <section class="dream-strip hb-settings-card">
      <div class="dc-top">
        <div class="dc-status">
          <span class="dot ${dotCls}"></span>
          <span class="dc-status-txt">${statusLine}</span>
          ${hasAuto ? `<span class="dc-runner-pill">${esc(activeRunnerLabel + tierPillSuffix)}</span>` : ""}
        </div>
        <div class="dc-actions">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-dc-action="run-now" ${isRunning || !hasAuto ? "disabled" : ""}>${isRunning ? "整理中…" : "立即整理"}</button>
        </div>
      </div>
      ${errHint}
      ${drawerHtml}
    </section>
  `;
}

function clearDreamSettingsDraft() {
  DREAM_CTRL_STATE.draftFields = {};
  DREAM_CTRL_STATE.draftSchedule = null;
  DREAM_CTRL_STATE.draftEnabled = null;
  DREAM_CTRL_STATE.draftAutoTriage = null;
}

function markDreamField(field) {
  if (!field?.id || !field.closest(".dc-form-grid")) return;
  if (field.id === "dc_skill_editor_ta") {
    DREAM_CTRL_STATE.skillMarkdown = field.value;
    return;
  }
  if (field.id === "dc_time" || field.id === "dc_enabled") {
    // Polls may see another window's revision. Keep the one the user edited.
    DREAM_CTRL_STATE.draftSchedule ??= { ...document.getElementById("dc_enabled").dataset };
  }
  if (field.matches("input, select")) DREAM_CTRL_STATE.draftFields[field.id] = field.value;
  const reset = document.querySelector('[data-dc-action="discard-settings"]');
  if (reset) reset.hidden = false;
}

function bindDreamStatusEvents(host) {
  if (!host || host.dataset.dcBound === "1") return;
  host.dataset.dcBound = "1";
  host.addEventListener("input", (event) => markDreamField(event.target));
  host.addEventListener("click", (e) => {
    const presetBtn = e.target.closest("[data-dc-preset]");
    if (presetBtn) {
      const presetKey = presetBtn.getAttribute("data-dc-preset") || "";
      const presets = {
        "gemini-flash": {
          url: "https://generativelanguage.googleapis.com/v1beta/openai",
          model: "gemini-2.5-flash",
          env: "GEMINI_API_KEY",
        },
        "openai-mini": {
          url: "https://api.openai.com/v1",
          model: "gpt-4o-mini",
          env: "OPENAI_API_KEY",
        },
        deepseek: {
          url: "https://api.deepseek.com/v1",
          model: "deepseek-chat",
          env: "DEEPSEEK_API_KEY",
        },
      };
      const p = presets[presetKey];
      if (p) {
        const uEl = document.getElementById("dc_oai_url");
        const mEl = document.getElementById("dc_oai_model");
        const kEl = document.getElementById("dc_oai_env");
        if (uEl) uEl.value = p.url;
        if (mEl) mEl.value = p.model;
        if (kEl) kEl.value = p.env;
        [uEl, mEl, kEl].forEach(markDreamField);
        showToast(`已填入 ${p.model} 预设，确认环境变量后保存生效`);
      }
      return;
    }
    const btn = e.target.closest("[data-dc-action]");
    if (!btn) return;
    const act = btn.getAttribute("data-dc-action");
    if (act === "run-now") {
      triggerDreamRunNow();
    } else if (act === "open-settings") {
      openDreamSettings(false, ".hb-sched-pill");
    } else if (act === "back") {
      returnFromDreamSettings();
    } else if (act === "discard-settings") {
      clearDreamSettingsDraft();
      renderDreamStatusSlot();
      document.getElementById("dc_time")?.focus();
    } else if (act === "retry-config") {
      loadDreamControlStatus(true);
    } else if (act === "save-settings") {
      saveDreamSettingsForm();
    } else if (act === "open-skills-center") {
      if (typeof openSkillsCenter === "function") openSkillsCenter("context-curator");
    } else if (act === "toggle-skill-editor") {
      DREAM_CTRL_STATE.showSkillEditor = !DREAM_CTRL_STATE.showSkillEditor;
      if (DREAM_CTRL_STATE.showSkillEditor) loadDreamCuratorSkill(true);
      renderDreamStatusSlot();
    } else if (act === "save-skill") {
      saveDreamCuratorSkill();
    } else if (act === "reset-skill") {
      resetDreamCuratorSkill();
    } else if (act === "toggle-lifecycle") {
      DREAM_CTRL_STATE.showLifecycle = !DREAM_CTRL_STATE.showLifecycle;
      if (DREAM_CTRL_STATE.showLifecycle) loadDreamLifecycle(true);
      renderDreamStatusSlot();
    } else if (act === "lc-open-file") {
      openDreamLifecycleFile(btn);
    } else if (act === "lc-retry") {
      loadDreamLifecycle(true);
    } else if (act === "lc-extend") {
      extendDreamLifecycleMemory(btn.getAttribute("data-mem-id") || "", { extend_days: 7, restore: true });
    } else if (act === "lc-clear-ttl") {
      extendDreamLifecycleMemory(btn.getAttribute("data-mem-id") || "", { clear_ttl: true, restore: true });
    } else if (act === "lc-restore") {
      extendDreamLifecycleMemory(btn.getAttribute("data-mem-id") || "", { restore: true });
    } else if (act === "lc-promote") {
      promoteDreamLifecycleMemory(btn.getAttribute("data-mem-id") || "", true);
    } else if (act === "toggle-switch") {
      markDreamField(btn);
      const nextOn = !btn.classList.contains("on");
      btn.classList.toggle("on", nextOn);
      btn.setAttribute("aria-checked", nextOn ? "true" : "false");
      if (btn.id === "dc_enabled") {
        DREAM_CTRL_STATE.draftEnabled = nextOn;
        const time = document.getElementById("dc_time");
        if (time && btn.dataset.scheduleRevision) time.disabled = !nextOn;
      }
      else if (btn.id === "dc_auto_triage") DREAM_CTRL_STATE.draftAutoTriage = nextOn;
    } else if (act === "lc-inspect-conflict") {
      const mid = btn.getAttribute("data-mem-id") || "";
      const kind = btn.getAttribute("data-kind") || "memory";
      const peerTitle = btn.getAttribute("data-peer-title") || "";
      if (mid && typeof navigateToMemoryItem === "function") {
        navigateToMemoryItem(mid, kind);
        if (peerTitle && typeof showToast === "function") {
          showToast(`已定位到冲突条目，可对照「${peerTitle.slice(0, 24)}」进行编辑或归档`);
        }
      } else {
        switchTab("memory");
      }
    } else if (act === "lc-dismiss-conflict") {
      const cKey = btn.getAttribute("data-conflict-key") || "";
      if (cKey) {
        if (!(DREAM_CTRL_STATE.dismissedConflictKeys instanceof Set)) {
          DREAM_CTRL_STATE.dismissedConflictKeys = new Set();
        }
        DREAM_CTRL_STATE.dismissedConflictKeys.add(cKey);
        _saveDismissedDreamConflicts(DREAM_CTRL_STATE.dismissedConflictKeys);
        renderDreamStatusSlot();
        if (typeof showToast === "function") showToast("已忽略该条冲突提示");
      }
    } else if (act === "lc-demote") {
      promoteDreamLifecycleMemory(btn.getAttribute("data-mem-id") || "", false);
    }
  });
  host.addEventListener("change", (e) => {
    markDreamField(e.target);
    const selKind = e.target ? e.target.getAttribute("data-dc-select") : "";
    if (selKind === "runner") {
      const show = e.target.value === "openai_compat";
      host.querySelectorAll(".dc-oai-row").forEach((n) => {
        n.style.display = show ? "" : "none";
      });
    }
  });
}

// Today and Settings both route to this one editor. Opening it never saves or runs a job.
function openDreamSettings(fromSettings, focusSelector) {
  if (STATE.tab !== "organize") {
    switchTab("organize", undefined, { ...workbenchOrigin(), fromSettings, focusSelector });
    if (STATE.tab !== "organize") return;
  }
  document.getElementById("dream-title").focus({ preventScroll: true });
}

function showDreamSettings() {
  document.getElementById("dream-back").textContent = STATE.returnRoute?.fromSettings ? "返回设置" : "返回今天";
  document.getElementById("tab-organize").scrollTop = 0;
  renderDreamStatusSlot();
  loadDreamControlStatus(false);
  loadDreamLifecycle(false);
}

function returnFromDreamSettings() {
  const origin = STATE.returnRoute;
  const tab = origin?.tab || "today";
  switchTab(tab, undefined, origin?.parent ?? null);
  const source = document.getElementById("tab-" + tab);
  if (source && origin) source.scrollTop = origin.scrollTop;
  if (origin?.fromSettings) {
    openSettingsModal();
    document.querySelector('[data-settings-action="open-organize"]')?.focus();
  } else {
    const target = origin?.focusSelector && source?.querySelector(origin.focusSelector);
    (target || source?.querySelector(".hb-sched-pill"))?.focus({ preventScroll: true });
  }
}

function renderDreamStatusSlot() {
  const pillHost = document.getElementById("hb-header-sched-host");
  if (pillHost) {
    const focused = pillHost.contains(document.activeElement);
    pillHost.innerHTML = renderDreamHeaderPillHtml();
    if (focused) pillHost.querySelector("button")?.focus({ preventScroll: true });
  }
  if (STATE.tab !== "organize") return;
  const page = document.getElementById("tab-organize");
  const host = document.getElementById("dream-status-host");
  if (!page || !host) return;
  bindDreamStatusEvents(page);
  const focused = host.contains(document.activeElement) ? document.activeElement : null;
  host.innerHTML = renderDreamStatusHtml();
  for (const [id, value] of Object.entries(DREAM_CTRL_STATE.draftFields)) {
    const field = document.getElementById(id);
    if (field && host.contains(field)) field.value = value;
  }
  if (focused?.id) {
    const field = document.getElementById(focused.id);
    field?.focus({ preventScroll: true });
    if (field && focused.selectionStart != null) {
      field.setSelectionRange(focused.selectionStart, focused.selectionEnd);
    }
  }
}

function formatCalendarDayHeading(dayKey, todayKey) {
  if (!dayKey) return "更早";
  const parts = dayKey.split("-");
  const md = parts.length === 3 ? `${Number(parts[1])}月${Number(parts[2])}日` : dayKey;
  if (todayKey && dayKey === todayKey) return `今天 · ${md}`;
  if (todayKey) {
    try {
      const dToday = new Date(todayKey + "T00:00:00");
      const dItem = new Date(dayKey + "T00:00:00");
      const diffDays = Math.round((dToday.getTime() - dItem.getTime()) / 86400000);
      if (diffDays === 1) return `昨天 · ${md}`;
      if (diffDays === 2) return `前天 · ${md}`;
    } catch (_) {}
  }
  return md;
}

// ==================== Default View: Today Memory Artifact Timeline ====================
const MEMORY_TYPE_CATALOG = [
  { key: "decision", label: "决策", tone: "indigo", color: "var(--accent)", desc: "带取代链与明确结论的拍板" },
  { key: "preference", label: "偏好", tone: "amber", color: "var(--amber)", desc: "个人习惯、审美与长期约束" },
  { key: "fact", label: "事实", tone: "sky", color: "var(--sky)", desc: "项目、环境与稳定背景知识" },
  { key: "commitment", label: "承诺", tone: "rose", color: "var(--rose)", desc: "约定、待办与带期限的事项" },
  { key: "workflow", label: "工作流", tone: "violet", color: "var(--violet)", desc: "常用步骤、SOP 与操作惯例" },
  { key: "person", label: "人物", tone: "teal", color: "var(--teal)", desc: "联系人、角色与协作关系" },
  { key: "episode_note", label: "情景要点", tone: "emerald", color: "var(--green)", desc: "单次讨论或调研的浓缩要点" },
  { key: "manual", label: "手动备忘", tone: "slate", color: "var(--ctl-fg)", desc: "手工写下的硬规则或备忘" },
];

function safeDomId(id) {
  return String(id || "").replace(/[^a-zA-Z0-9_-]/g, "_");
}

function findTimelineItem(id) {
  const list = (STATE.timeline && STATE.timeline.items) || [];
  return list.find(x => x.id === id) || null;
}

function timelineVersion(id) {
  const item = findTimelineItem(id);
  return item && item.sha256 ? { expected_sha256: item.sha256 } : {};
}

function setTimelineRange(r) {
  STATE.timelineRange = r;
  loadTimeline();
}

function setTimelineKind(k) {
  STATE.timelineKind = k;
  loadTimeline();
}

function toggleTimelineIncludeDismissed() {
  STATE.timelineIncludeDismissed = !STATE.timelineIncludeDismissed;
  loadTimeline();
}

function toggleTimelineCard(id) {
  STATE.expandedTimelineIds[id] = !STATE.expandedTimelineIds[id];
  renderToday();
}

function toggleCardPanel(id, panel) {
  if (STATE.timelineCardPanel[id] === panel) {
    delete STATE.timelineCardPanel[id];
  } else {
    STATE.timelineCardPanel[id] = panel;
    if (panel === "feedback" && !STATE.timelineFeedbackChoice[id]) {
      const it = findTimelineItem(id);
      STATE.timelineFeedbackChoice[id] = (it && it.artifact_type === "episode") ? "annotated" : "over_extrapolated";
    }
  }
  renderToday();
}

function selectFeedbackChoice(id, verdict) {
  STATE.timelineFeedbackChoice[id] = verdict;
  renderToday();
}

async function submitTimelineFeedback(id, artifactType, verdict, noteOverride, openEditAfter) {
  const domKey = safeDomId(id);
  const noteEl = document.getElementById("tl_fb_note_" + domKey);
  const note = noteOverride !== undefined ? noteOverride : (noteEl ? noteEl.value.trim() : "");
  try {
    const data = await _todayFetchJson("/api/timeline/memory/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        artifact_type: artifactType,
        target_id: id,
        ...timelineVersion(id),
        verdict,
        note,
        apply_action: true,
      }),
    });
    if (openEditAfter && (artifactType === "memory" || artifactType === "decision")) {
      STATE.timelineCardPanel[id] = "edit";
    } else {
      delete STATE.timelineCardPanel[id];
    }
    const toastMap = {
      accurate: "已确认准确 · 已升级为本人核验",
      over_extrapolated: openEditAfter ? "已记录反馈 · 请直接修订内容" : "已标为不准确 · 暂停向 Agent 注入",
      stale: "已标为过时 · 已退出 Agent 生效范围",
      noise: "已标为噪点并从时间流隐藏（可在隐藏项恢复）",
      wrong_scope: openEditAfter ? "已记录反馈 · 请调整类型或生效范围" : "已记录范围/归类反馈",
      must_capture: "已标记为重点必留",
      safe_to_skip: "已跳过该片段（可在隐藏项恢复）",
      annotated: "已保存人工批注",
    };
    showToast(toastMap[verdict] || "已保存反馈");
    await refreshTimelineAndOverview();
  } catch (err) {
    showToast("提交失败：" + String(err.message || err));
  }
}

async function saveCardAnnotation(id, artifactType) {
  const k = safeDomId(id);
  const val = (prefix) => {
    const node = document.getElementById(prefix + k);
    return node ? node.value : undefined;
  };
  const title = (val("tl_ed_title_") || "").trim();
  const body = (val("tl_ed_body_") || "").trim();
  const scope = val("tl_ed_scope_");
  const project = (val("tl_ed_proj_") || "").trim();
  const note = (val("tl_ed_note_") || "").trim();

  const payload = {
    artifact_type: artifactType,
    target_id: id,
    ...timelineVersion(id),
    title: title || undefined,
    body: body || undefined,
    scope: scope || undefined,
    project: scope === "global" ? "" : project,
    trust_level: "user_direct",
    needs_review: false,
    note: note || undefined,
  };
  if (artifactType === "memory") {
    payload.kind = val("tl_ed_kind_") || undefined;
    const expRaw = val("tl_ed_exp_");
    if (expRaw !== undefined && expRaw !== "") {
      payload.expires_in_days = Number(expRaw);
    }
    const tagsRaw = val("tl_ed_tags_") || "";
    payload.tags = tagsRaw.split(/[,，\s]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
  }

  try {
    const data = await _todayFetchJson("/api/timeline/memory/annotate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    delete STATE.timelineCardPanel[id];
    showToast(data.superseded_from ? "已保存新版决策并保留取代链" : "已保存标注并同步至 Agent 记忆");
    await refreshTimelineAndOverview();
  } catch (err) {
    showToast("保存失败：" + _todayErrMsg(err, "保存失败"));
  }
}

async function promoteEpisodeSubmit(epId) {
  const k = safeDomId(epId);
  const val = (prefix) => {
    const node = document.getElementById(prefix + k);
    return node ? node.value : "";
  };
  const title = val("tl_pr_title_").trim();
  const body = val("tl_pr_body_").trim();
  const target_type = val("tl_pr_kind_") || "fact";
  const scope = val("tl_pr_scope_") || "global";
  const project = val("tl_pr_proj_").trim();
  const expRaw = val("tl_pr_exp_");
  const tags = val("tl_pr_tags_").split(/[,，\s]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
  if (!title || !body) {
    showToast("请填写记忆标题与内容");
    return;
  }
  try {
    await _todayFetchJson("/api/timeline/memory/create", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        target_type,
        title,
        body,
        scope,
        project: scope === "global" ? null : (project || null),
        expires_in_days: expRaw ? Number(expRaw) : null,
        tags,
        source_episode_id: epId,
      }),
    });
    delete STATE.timelineCardPanel[epId];
    showToast("已沉淀为长期记忆并自动关联原始证据");
    await refreshTimelineAndOverview();
  } catch (err) {
    showToast("沉淀失败：" + _todayErrMsg(err, "沉淀失败"));
  }
}

async function createQuickMemory() {
  const val = (id) => {
    const n = document.getElementById(id);
    return n ? n.value : "";
  };
  const title = val("qm_title").trim();
  const body = val("qm_body").trim();
  const target_type = STATE.quickMemoryType || "preference";
  const scope = val("qm_scope") || "global";
  const project = val("qm_proj").trim();
  const expRaw = val("qm_exp");
  const tags = val("qm_tags").split(/[,，\s]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
  if (!title || !body) {
    showToast("请填写记忆标题与内容");
    return;
  }
  try {
    await _todayFetchJson("/api/timeline/memory/create", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        target_type,
        title,
        body,
        scope,
        project: scope === "global" ? null : (project || null),
        expires_in_days: expRaw ? Number(expRaw) : null,
        tags,
      }),
    });
    STATE.showQuickMemoryForm = false;
    showToast("已写入时间流并同步至本地记忆库");
    await refreshTimelineAndOverview();
  } catch (err) {
    showToast("写入失败：" + _todayErrMsg(err, "保存失败"));
  }
}

async function restoreTimelineItem(id, artifactType) {
  try {
    await _todayFetchJson("/api/timeline/memory/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ artifact_type: artifactType, target_id: id, ...timelineVersion(id) }),
    });
    showToast("已恢复生效");
    await refreshTimelineAndOverview();
  } catch (err) {
    showToast("恢复失败：" + _todayErrMsg(err, "恢复失败"));
  }
}

// ==================== Homepage Plan A+: Unified Topbar, Independent Feed & Sticky Control Rail ====================
const TODAY_PULSE_STATE = {
  loaded: false,
  loading: false,
  data: null,
  filter: "pending",
  filterUserChosen: false,
  feedLimit: 15,
  editingRowKey: "",
  editingSha256: "",
  editDraft: "",
  editPreviewMode: "edit",
  expandedBodyKeys: {},
  openMenuKey: "",
  openMenuDropup: false,
  busyRowKey: "",
  showReviewedPeek: false,
  lastAckUndo: null,
  ackingAll: false,
  justRememberedIds: new Set(),
  expandedProvenance: {},
  provenanceCache: {},
  provenanceLoading: {},
  provenanceError: {},
};

const _HOME_KIND_LABELS = {
  preference: "偏好",
  decision: "决策",
  fact: "事实",
  commitment: "承诺",
  workflow: "工作流",
  procedure: "常驻原则",
  procedural: "常驻原则",
  person: "人物",
  episode_note: "要点",
  manual: "备忘",
};

const _HOME_SOURCE_LABELS = {
  ai_chat: "AI 对话",
  chat: "AI 对话",
  browser: "浏览器",
  clipboard: "剪贴板",
  voice: "语音记录",
  window: "窗口焦点",
  calendar: "日历日程",
  "calendar.local": "日历日程",
  knowledge: "本地知识库",
  knowledge_vault: "本地知识库",
  notes: "本地笔记",
  "notes.obsidian": "Obsidian",
  "notes.manual": "手动记录",
  "agent.memory": "外部 Agent 记忆",
  "dev.github": "GitHub",
  "dev.git": "Git",
  "email.local": "邮件",
  "tasks.local": "待办事项",
  manual: "手动记录",
};

const _HB_MORE_DOTS_SVG = `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>`;
const _HB_CHECK_SVG = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;
const _HB_CHEVRON_DOWN_SVG = `<svg class="hb-prov-chev" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`;
const _HB_CHEVRON_UP_SVG = `<svg class="hb-prov-chev" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="18 15 12 9 6 15"/></svg>`;

function _homeShortDate() {
  const d = new Date();
  const weekdays = ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"];
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日 · ${weekdays[d.getDay()]}`;
}

function _homeCardRelTime(tsMs) {
  const n = Number(tsMs || 0);
  if (!n) return "";
  const diff = Math.max(0, Date.now() - n);
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return "刚刚";
  if (mins < 60) return `${mins} 分钟前`;
  const dt = new Date(n);
  const now = new Date();
  const pad = (x) => String(x).padStart(2, "0");
  const hhmm = `${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const itemDayStart = new Date(dt.getFullYear(), dt.getMonth(), dt.getDate()).getTime();
  const dayDiff = Math.round((todayStart - itemDayStart) / 86400000);
  if (dayDiff === 0) {
    const hrs = Math.max(1, Math.floor(mins / 60));
    return `${hrs} 小时前`;
  }
  if (dayDiff === 1) return `昨天 ${hhmm}`;
  if (dayDiff < 7) return `${dayDiff} 天前`;
  return `${dt.getMonth() + 1} 月 ${dt.getDate()} 日`;
}

function _homeCompactRelTime(tsMs) {
  const n = Number(tsMs || 0);
  if (!n) return "";
  const diff = Math.max(0, Date.now() - n);
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return "刚刚";
  if (mins < 60) return `${mins} 分钟前`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs} 小时前`;
  const days = Math.floor(hrs / 24);
  if (days < 30) return `${days} 天前`;
  const dt = new Date(n);
  return `${dt.getMonth() + 1}/${dt.getDate()}`;
}

function _homeKindLabel(kind, changeType) {
  const k = String(kind || "").toLowerCase();
  if (_HOME_KIND_LABELS[k]) return _HOME_KIND_LABELS[k];
  if (changeType === "procedural_promoted" || changeType === "promoted") return "常驻原则";
  if (changeType === "decayed") return "降权";
  return "记忆";
}

function _homeKindMeta(kind, procedural, changeType) {
  const k = String(kind || "").toLowerCase();
  if (procedural || k === "procedure" || k === "procedural" || changeType === "procedural_promoted" || changeType === "promoted") {
    return { label: "常驻原则", cls: "is-proc" };
  }
  if (k === "decision") return { label: "决策", cls: "is-dec" };
  if (k === "preference") return { label: "偏好", cls: "is-pref" };
  if (k === "fact" || k === "episode_note") return { label: _homeKindLabel(k, changeType), cls: "is-fact" };
  if (k === "commitment") return { label: "承诺", cls: "is-comm" };
  if (k === "workflow") return { label: "工作流", cls: "is-work" };
  return { label: _homeKindLabel(k, changeType), cls: "is-pref" };
}

function _homeSourceLabel(rawSource, isManualOnly) {
  const s = String(rawSource || "").trim();
  if (s && _HOME_SOURCE_LABELS[s]) return _HOME_SOURCE_LABELS[s];
  if (s) {
    const chList = (typeof STATE !== "undefined" && STATE.channels && Array.isArray(STATE.channels.channels))
      ? STATE.channels.channels
      : [];
    const found = chList.find((c) => c && c.source === s);
    if (found) {
      return typeof channelDisplayName === "function" ? channelDisplayName(found) : (found.product_name || found.label || "数据源");
    }
    const base = s.split(".")[0];
    if (_HOME_SOURCE_LABELS[base]) return _HOME_SOURCE_LABELS[base];
    if (s.startsWith("dev.")) return `开发 · ${s.slice(4)}`;
    if (s.startsWith("notes.")) return `笔记 · ${s.slice(6)}`;
    if (s.startsWith("im.")) return `连接器 · ${s.slice(3)}`;
  }
  return isManualOnly ? "手动记录" : "AI 对话";
}

function _homeProvSourceLabel(rawSource, serverLabel) {
  const src = String(rawSource || "").trim();
  const lbl = String(serverLabel || "").trim();
  if (lbl && lbl !== src && !_HOME_SOURCE_LABELS[lbl]) return lbl;
  if (src) return _homeSourceLabel(src, src === "notes.manual" || src === "manual");
  return lbl || "原始记录";
}

const _HOME_PROVIDER_LABELS = {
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

function _homeActorMeta(actor, turnRole) {
  const roleHint = String(turnRole || "").trim().toLowerCase();
  const candidates = [actor, turnRole];
  for (const cand of candidates) {
    const raw = String(cand || "").trim();
    if (!raw) continue;
    const low = raw.toLowerCase();
    if (low === "unknown") continue;
    if (low === "self" || low === "owner" || low === "user" || low === "me") {
      return { label: "我", role: "self" };
    }
    if (low === "assistant" || low === "ai" || low === "model" || low === "agent" || low === "bot") {
      return { label: "AI", role: "ai" };
    }
    if (low === "system") {
      return { label: "系统", role: "system" };
    }
    if (_HOME_PROVIDER_LABELS[low]) {
      return { label: _HOME_PROVIDER_LABELS[low], role: "ai" };
    }
    if (/^[a-z][a-z0-9_-]*$/.test(raw)) {
      const formatted = raw
        .split(/[_-]+/)
        .filter(Boolean)
        .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
        .join(" ");
      return {
        label: formatted || raw,
        role: roleHint === "user" ? "self" : (roleHint === "assistant" ? "ai" : "other"),
      };
    }
    return { label: raw, role: roleHint === "user" ? "self" : (roleHint === "assistant" ? "ai" : "other") };
  }
  return { label: "", role: "other" };
}

function _homeActorLabel(actor, turnRole) {
  return _homeActorMeta(actor, turnRole).label;
}

function _homeProvCacheKey(artifactKind, memoryId) {
  const kind = artifactKind === "decision" || String(memoryId || "").startsWith("dec_") ? "decision" : "memory";
  return `${kind}:${String(memoryId || "").trim()}`;
}

function _homeNormalizeProvEvents(provData) {
  if (!provData || typeof provData !== "object") return [];
  const rawGroups = Array.isArray(provData.evidence_groups)
    ? provData.evidence_groups
    : (Array.isArray(provData.episodes)
        ? provData.episodes
        : (Array.isArray(provData.episode_groups) ? provData.episode_groups : []));
  const out = [];
  for (const ep of rawGroups) {
    if (!ep || typeof ep !== "object") continue;
    const epTitle = String(ep.title || "").trim();
    const epSrc = String(ep.primary_source || "").trim();
    const epSrcLbl = String(ep.primary_source_label || "").trim();
    const evs = Array.isArray(ep.events)
      ? ep.events
      : (Array.isArray(ep.evidence) ? ep.evidence : (Array.isArray(ep.items) ? ep.items : []));
    for (const ev of evs) {
      if (!ev || typeof ev !== "object") continue;
      const evId = String(ev.raw_id || ev.id || "").trim();
      const src = String(ev.source || epSrc || "").trim();
      const srcLbl = _homeProvSourceLabel(src, ev.source_label || epSrcLbl);
      const actorMeta = _homeActorMeta(ev.actor, ev.turn_role);
      const rawText = String(ev.body_preview || ev.snippet || ev.quote || ev.body_text || ev.text || "").trim();
      const cleanText = _homeCleanBody(rawText);
      out.push({
        id: evId,
        source: src,
        sourceLabel: srcLbl,
        sessionId: String(ev.session_id || "").trim(),
        episodeTitle: epTitle,
        actorLabel: actorMeta.label,
        actorRole: actorMeta.role,
        tStart: Number(ev.t_start || ep.t_start || 0),
        privacyTier: String(ev.privacy_tier || "shareable"),
        text: cleanText || "（无正文摘录）",
      });
    }
  }
  return out;
}

async function toggleHomeCardProvenance(rowKey, memoryId, artifactKind) {
  if (!rowKey) return;
  TODAY_PULSE_STATE.openMenuKey = "";
  const expanded = TODAY_PULSE_STATE.expandedProvenance || (TODAY_PULSE_STATE.expandedProvenance = {});
  const nextOpen = !expanded[rowKey];
  expanded[rowKey] = nextOpen;
  if (!nextOpen) {
    renderTodayFeedSlot();
    return;
  }

  const mid = String(memoryId || "").trim();
  if (!mid) {
    renderTodayFeedSlot();
    return;
  }

  const kind = artifactKind === "decision" || mid.startsWith("dec_") ? "decision" : "memory";
  const cacheKey = _homeProvCacheKey(kind, mid);
  if (TODAY_PULSE_STATE.provenanceCache[cacheKey]) {
    renderTodayFeedSlot();
    return;
  }
  if (TODAY_PULSE_STATE.provenanceLoading[cacheKey]) {
    renderTodayFeedSlot();
    return;
  }

  TODAY_PULSE_STATE.provenanceLoading[cacheKey] = true;
  delete TODAY_PULSE_STATE.provenanceError[cacheKey];
  renderTodayFeedSlot();
  try {
    const params = new URLSearchParams({
      target_kind: kind,
      context_window: "1",
      evidence_limit: "10",
    });
    const data = await _todayFetchJson(`/api/memory/provenance/${encodeURIComponent(mid)}?${params.toString()}`);
    TODAY_PULSE_STATE.provenanceCache[cacheKey] = data;
    delete TODAY_PULSE_STATE.provenanceError[cacheKey];
  } catch (err) {
    TODAY_PULSE_STATE.provenanceError[cacheKey] = String((err && err.message) || err || "加载失败");
  } finally {
    delete TODAY_PULSE_STATE.provenanceLoading[cacheKey];
    renderTodayFeedSlot();
  }
}

function _renderHomeProvenanceDrawer(row) {
  const mid = String(row.memoryId || "").trim();
  const kind = row.artifactType === "decision" || mid.startsWith("dec_") ? "decision" : "memory";
  const cacheKey = _homeProvCacheKey(kind, mid);
  const isLoading = Boolean(mid && TODAY_PULSE_STATE.provenanceLoading && TODAY_PULSE_STATE.provenanceLoading[cacheKey]);
  const provData = mid && TODAY_PULSE_STATE.provenanceCache ? TODAY_PULSE_STATE.provenanceCache[cacheKey] : null;
  const provErr = mid && TODAY_PULSE_STATE.provenanceError ? TODAY_PULSE_STATE.provenanceError[cacheKey] : "";
  const isKnowledgeSrc = row.primarySource === "knowledge" || row.primarySource === "knowledge_vault";

  let innerHtml = "";
  let jumpBtnHtml = "";

  if (isLoading && !provData) {
    innerHtml = `<div class="hb-prov-status">正在加载来源原话…</div>`;
  } else {
    const events = (!provErr && provData) ? _homeNormalizeProvEvents(provData) : [];
    const totalEv = Math.max(events.length, Number((provData && provData.evidence_total) || 0));
    if (events.length > 0) {
      const showAllMap = TODAY_PULSE_STATE.expandedProvAll || {};
      const quoteExpMap = TODAY_PULSE_STATE.expandedProvQuotes || {};
      const showAll = Boolean(showAllMap[row.rowKey]);
      const visibleQuotes = showAll ? events : events.slice(0, 3);
      const distinctSources = Array.from(new Set(visibleQuotes.map((q) => q.sourceLabel).filter(Boolean)));
      const sharedSourceLabel = distinctSources.length === 1 ? distinctSources[0] : "";
      const firstEpTitleRaw = String(visibleQuotes[0].episodeTitle || "").trim();
      const firstEpTitle = typeof stripMarkdownForPreview === "function"
        ? stripMarkdownForPreview(firstEpTitleRaw, 100)
        : firstEpTitleRaw;
      const hasDistinctEpTitle = Boolean(firstEpTitle && firstEpTitle !== "未归属情景的原文" && firstEpTitle !== row.title);
      const canToggleMore = events.length > 3;
      const showEpHead = Boolean(hasDistinctEpTitle || sharedSourceLabel || totalEv > 3 || canToggleMore);
      const headRightHtml = canToggleMore
        ? `<button
             type="button"
             class="hb-prov-more-btn tnum"
             data-home-action="toggle-prov-all"
             data-row-key="${esc(row.rowKey)}"
             aria-expanded="${showAll ? "true" : "false"}"
           >${showAll ? "收起至 3 条" : `展开全部 ${fmtNum(events.length)} 条${totalEv > events.length ? `（共 ${fmtNum(totalEv)} 条）` : ""}`}</button>`
        : (totalEv > visibleQuotes.length
          ? `<span class="hb-prov-ep-count tnum">共 ${fmtNum(totalEv)} 条原话</span>`
          : "");
      const epHeadHtml = showEpHead
        ? `<div class="hb-prov-ep-head">
             <div class="hb-prov-ep-head-l">
               <span class="hb-prov-ep-title">${esc(hasDistinctEpTitle ? firstEpTitle : "原始对话摘录")}</span>
               ${sharedSourceLabel ? `<span class="hb-prov-ep-src">${esc(sharedSourceLabel)}</span>` : ""}
             </div>
             ${headRightHtml}
           </div>`
        : "";

      const quotesHtml = visibleQuotes.map((q, idx) => {
        const timeTxt = _homeCardRelTime(q.tStart);
        const metaChunks = [];
        if (q.actorLabel) {
          const roleCls = q.actorRole === "self" ? "is-self" : (q.actorRole === "ai" ? "is-ai" : "");
          metaChunks.push(`<span class="hb-prov-quote-speaker ${roleCls}">${esc(q.actorLabel)}</span>`);
        }
        if (q.sourceLabel && !sharedSourceLabel) {
          metaChunks.push(`<span>${esc(q.sourceLabel)}</span>`);
        }
        if (timeTxt) metaChunks.push(`<span class="tnum">${esc(timeTxt)}</span>`);
        const metaSepHtml = metaChunks.join(`<span aria-hidden="true">·</span>`);
        const localTag = q.privacyTier === "local_only" ? `<span class="hb-prov-priv-local">旧版受限记录</span>` : "";
        const qKey = `${row.rowKey}::${q.id || idx}`;
        const collapsedQuoteText = typeof stripMarkdownForPreview === "function"
          ? stripMarkdownForPreview(q.text, 220)
          : q.text;
        const isLong = q.text.length > 150 || q.text.split("\n").length > 3;
        const isQuoteOpen = Boolean(quoteExpMap[qKey]);
        const quoteRoleCls = q.actorRole === "self" ? "is-self" : (q.actorRole === "ai" ? "is-ai" : "");
        const quoteContentHtml = isQuoteOpen && typeof renderSafeMarkdown === "function"
          ? renderSafeMarkdown(q.text, { compact: true, enableWikiLinks: true })
          : esc(collapsedQuoteText);
        return `
          <div class="hb-prov-quote ${quoteRoleCls}">
            <div class="hb-prov-quote-meta">${metaSepHtml}${localTag}</div>
            <div class="hb-prov-quote-text ${isQuoteOpen ? "is-expanded md-prose md-prose--compact" : ""}">${quoteContentHtml}</div>
            ${isLong ? `
              <button
                type="button"
                class="hb-prov-quote-more"
                data-home-action="toggle-prov-quote"
                data-quote-key="${esc(qKey)}"
                aria-expanded="${isQuoteOpen ? "true" : "false"}"
              >${isQuoteOpen ? "收起全文" : "展开全文"}</button>
            ` : ""}
          </div>
        `;
      }).join("");

      innerHtml = `${epHeadHtml}<div class="hb-prov-quotes">${quotesHtml}</div>`;

      const jumpEv = events.find((e) => e.source && e.source !== "notes.manual" && e.source !== "manual" && (e.sessionId || e.id))
        || events.find((e) => e.source && (e.sessionId || e.id))
        || null;
      if (jumpEv) {
        if (jumpEv.source === "knowledge" || jumpEv.source === "knowledge_vault") {
          jumpBtnHtml = `<button type="button" class="hb-prov-act is-primary" data-home-action="open-tab" data-tab="knowledge">打开来源知识页 →</button>`;
        } else {
          jumpBtnHtml = `<button type="button" class="hb-prov-act is-primary" data-action="jump-source" data-source="${esc(jumpEv.source)}" data-event-id="${esc(jumpEv.id)}" data-session-id="${esc(jumpEv.sessionId)}">打开原始对话 →</button>`;
        }
      }
    } else {
      innerHtml = `<div class="hb-prov-empty">这条记忆来自手动记录或知识整理，暂无绑定的原始对话摘录。</div>`;
      if (isKnowledgeSrc) {
        jumpBtnHtml = `<button type="button" class="hb-prov-act is-primary" data-home-action="open-tab" data-tab="knowledge">打开知识库 →</button>`;
      }
    }
  }

  const atlasBtnHtml = mid
    ? `<button type="button" class="hb-prov-act" data-home-action="open-memory" data-id="${esc(mid)}" data-kind="${esc(kind)}" data-title="${esc(row.title)}" data-expand-evidence="1">在记忆全景查看 →</button>`
    : "";

  const footHtml = (!isLoading && (jumpBtnHtml || atlasBtnHtml))
    ? `<div class="hb-prov-foot"><div class="hb-prov-acts">${jumpBtnHtml}${atlasBtnHtml}</div></div>`
    : "";

  return `
    <div class="hb-prov-drawer" data-prov-row="${esc(row.rowKey)}">
      ${innerHtml}
      ${footHtml}
    </div>
  `;
}

function _compactUrlForDisplay(rawUrl) {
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

const _HOME_CJK_STOP = "\\u3000-\\u303F\\uFF00-\\uFFEF";
const _HOME_FILE_TARGET =
  "file:\\/\\/[^()\\r\\n]{1,512}(?:\\([^()\\r\\n]{0,120}\\)[^()\\r\\n]{0,512}){0,4}";
const _HOME_HTTP_TARGET =
  "https?:\\/\\/[^\\s()\\r\\n]{1,512}(?:\\([^\\s()\\r\\n]{0,120}\\)[^\\s()\\r\\n]{0,512}){0,4}";
const _HOME_REL_TARGET =
  "(?:mailto:|obsidian:|vscode:|\\.{1,2}\\/|\\/(?!\\/)|[A-Za-z0-9_.-]+\\/)[^\\s()\\r\\n]{1,512}(?:\\([^\\s()\\r\\n]{0,120}\\)[^\\s()\\r\\n]{0,512}){0,2}";
const _HOME_MD_IMG_RE = new RegExp(
  `!\\[([^\\]\\n]{0,240})\\]\\((?:${_HOME_FILE_TARGET}|${_HOME_HTTP_TARGET}|${_HOME_REL_TARGET})\\)`,
  "gi",
);
const _HOME_MD_LINK_RE = new RegExp(
  `(^|[^A-Za-z0-9_$])\\[([^\\]\\n]{1,240})\\]\\((?:${_HOME_FILE_TARGET}|${_HOME_HTTP_TARGET}|${_HOME_REL_TARGET})\\)`,
  "gi",
);
const _HOME_BARE_FILE_RE = new RegExp(`file:\\/\\/[^\\s<>'"\\)\\]${_HOME_CJK_STOP}]+`, "gi");
const _HOME_BARE_HTTP_RE = new RegExp(`https?:\\/\\/[^\\s<>'"\\)\\]${_HOME_CJK_STOP}]+`, "gi");
const _HOME_BARE_LOCAL_PATH_RE = new RegExp(
  `(^|[\\s（(「【:：])\\/(?:Users|home|private\\/var|Volumes)\\/[^\\s<>'"\\)\\]${_HOME_CJK_STOP}]{24,}`,
  "g",
);

function _homeCleanBody(rawBody) {
  if (typeof stripMarkdownForPreview === "function") {
    return stripMarkdownForPreview(rawBody, 0, { preserveNewlines: true });
  }
  return String(rawBody || "")
    .replace(/\r\n?/g, "\n")
    .replace(/```[\s\S]*?```/g, " ")
    // Markdown images ![alt](url) -> alt (handles spaces & bounded balanced parens, O(N) linear)
    .replace(_HOME_MD_IMG_RE, (_, alt) => String(alt || "").trim())
    // Markdown links [label](url) -> label (preserves code `handlers[k](x)` and bracketed prose `[tag](注)`)
    .replace(_HOME_MD_LINK_RE, (_, pre, label) => `${pre}${String(label || "").trim()}`)
    // Angle-bracket autolinks <file://...> / <https://...>
    .replace(/<((?:file|https?):\/\/[^>\s]+)>/gi, (_, url) => _compactUrlForDisplay(url))
    // Bare file:// URLs -> basename only (stops cleanly before CJK punctuation)
    .replace(_HOME_BARE_FILE_RE, (m) => _compactUrlForDisplay(m))
    // Bare long https?:// URLs -> compact host/… (stops cleanly before CJK punctuation)
    .replace(_HOME_BARE_HTTP_RE, (m) => _compactUrlForDisplay(m))
    // Long bare absolute local paths (/Users/.../file.ext) -> basename only
    .replace(_HOME_BARE_LOCAL_PATH_RE, (m, pre) => {
      const rawPath = m.slice(pre.length);
      const segs = rawPath.split("/").filter(Boolean);
      const leaf = segs.length ? segs[segs.length - 1] : rawPath;
      return `${pre}${leaf}`;
    })
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/^\s*(?:[-*•>]|(?:\d+\.))\s+/gm, "")
    .replace(/\*\*(.+?)\*\*/g, "$1")
    .replace(/__(.+?)__/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/[ \t]{2,}/g, " ")
    .replace(/\n{2,}/g, "\n")
    .trim();
}

function _defaultSevenDays() {
  const wk = ["日", "一", "二", "三", "四", "五", "六"];
  const now = new Date();
  const out = [];
  for (let offset = 6; offset >= 0; offset--) {
    const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - offset);
    const pad = (x) => String(x).padStart(2, "0");
    out.push({
      day_key: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`,
      label: offset === 0 ? "今" : wk[d.getDay()],
      count: 0,
      level: 0,
      is_today: offset === 0,
    });
  }
  return out;
}

async function loadTodayPulse(force) {
  if (typeof fetch !== "function") return;
  if (TODAY_PULSE_STATE.loading) {
    if (force) TODAY_PULSE_STATE.pendingForce = true;
    return;
  }
  if (TODAY_PULSE_STATE.loaded && !force) return;
  TODAY_PULSE_STATE.loading = true;
  TODAY_PULSE_STATE.pendingForce = false;
  try {
    const data = await _todayFetchJson("/api/v1/today/pulse");
    if (data) {
      TODAY_PULSE_STATE.data = data;
      TODAY_PULSE_STATE.loaded = true;
      renderTodayTopbarSlots();
      renderTodayFeedSlot();
      renderTodayRailSlot();
    }
  } catch (_) {
    // Non-blocking: homepage stays graceful if pulse is unavailable.
  } finally {
    TODAY_PULSE_STATE.loading = false;
    if (TODAY_PULSE_STATE.pendingForce) {
      TODAY_PULSE_STATE.pendingForce = false;
      loadTodayPulse(true);
    }
  }
}

function _homeHumanTitle(rawTitle, body) {
  const s = String(rawTitle || "").trim();
  if (typeof formatReadableTitle === "function") {
    return formatReadableTitle(s, body) || "未命名记忆";
  }
  return s || "未命名记忆";
}

function _homeVisibilityText(privacy, topoModel, project) {
  if (privacy === "local_only") return "旧版受限记录";
  if (topoModel && topoModel.localPaused) return "已暂停对 Agent 生效";
  if (privacy === "redacted") return "仅脱敏内容可用";
  const names = (topoModel && Array.isArray(topoModel.connectedNames)) ? topoModel.connectedNames : [];
  if (names.length > 0) {
    const shown = names.slice(0, 2).join(" · ");
    return `对 ${shown}${names.length > 2 ? " 等" : ""} 生效`;
  }
  return "连接本机 Agent 后可用";
}

function _collectHomeFeedState() {
  const unreadRows = [];
  const reviewedRows = [];
  const unreadByMemId = new Map();
  const seenDiffMem = new Set();
  const seenDiffTitles = new Set();

  const ackThrough = Number(FEED_DIFF_STATE.acknowledgedThroughMs || 0);
  const ackIds = new Set(Array.isArray(FEED_DIFF_STATE.acknowledgedIds) ? FEED_DIFF_STATE.acknowledgedIds.map(String) : []);
  const batches = Array.isArray(FEED_DIFF_STATE.batches) ? FEED_DIFF_STATE.batches : [];

  for (const batch of batches) {
    const items = Array.isArray(batch && batch.items) ? batch.items : [];
    for (const it of items) {
      if (!it || it.reverted || it.status === "reverted") continue;
      if (it.change_type === "decayed") continue;
      const diffId = String(it.id || "");
      const memId = String(it.memory_id || it.target_id || "");
      const rawBody = String(it.body || it.summary || "").trim();
      const cleanBody = _homeCleanBody(rawBody);
      const title = _homeHumanTitle(it.title, cleanBody || rawBody);
      if (memId && seenDiffMem.has(memId)) continue;
      if (!memId && seenDiffTitles.has(title)) continue;
      if (memId) seenDiffMem.add(memId);
      seenDiffTitles.add(title);

      const tsMs = Number(it.created_at || (batch && batch.created_at) || 0);
      const isReviewed = Boolean(
        it.reviewed === true
        || (diffId && ackIds.has(diffId))
        || (ackThrough > 0 && tsMs > 0 && tsMs <= ackThrough),
      );
      const artifactType = (it.target_kind === "decision" || it.target_type === "decision" || it.artifact_type === "decision")
        ? "decision"
        : "memory";
      const rawKind = String(it.memory_kind || it.kind || (artifactType === "decision" ? "decision" : "fact")).toLowerCase();
      const procedural = Boolean(it.procedural || rawKind === "procedure" || rawKind === "procedural" || it.change_type === "procedural_promoted");
      const previewSrc = (Array.isArray(it.evidence_previews) && it.evidence_previews.length && it.evidence_previews[0].source)
        ? String(it.evidence_previews[0].source)
        : "";
      const primarySource = String(it.primary_source || previewSrc || "").trim();
      const privacy = it.privacy_tier || it.privacy || "shareable";
      const row = {
        rowKey: `diff:${diffId}`,
        source: "diff",
        sha256: it.sha256,
        diffId,
        memoryId: memId,
        artifactType,
        rawKind,
        procedural,
        changeType: String(it.change_type || ""),
        kindMeta: _homeKindMeta(rawKind, procedural, it.change_type),
        title,
        titleDerivedFromBody: typeof isSnakeCaseTitle === "function" && isSnakeCaseTitle(it.title),
        body: cleanBody,
        rawBody,
        privacy,
        project: String(it.project || "").trim(),
        primarySource,
        isManualOnly: primarySource === "notes.manual",
        note: String(it.user_annotation || "").trim(),
        tsMs,
        evidenceCount: Number(
          it.evidence_count
          || (Array.isArray(it.evidence_ids) ? it.evidence_ids.length : 0)
          || (Array.isArray(it.evidence_previews) ? it.evidence_previews.length : 0)
          || 0,
        ),
        usageCount: Number(it.usage_count || 0),
        reviewed: isReviewed,
        hasUnreadDiff: !isReviewed,
      };
      if (isReviewed) {
        if (reviewedRows.length < 6) reviewedRows.push(row);
      } else {
        unreadRows.push(row);
        if (memId) unreadByMemId.set(memId, row);
      }
    }
  }

  const pulseData = TODAY_PULSE_STATE.data || {};
  const feedSource = Array.isArray(pulseData.recent_feed) && pulseData.recent_feed.length
    ? pulseData.recent_feed
    : (Array.isArray(pulseData.recent_memories) ? pulseData.recent_memories : []);
  const justRemSet = TODAY_PULSE_STATE.justRememberedIds instanceof Set
    ? TODAY_PULSE_STATE.justRememberedIds
    : new Set();
  const nowEpochMs = Date.now();

  const allRows = [];
  const seenAllMem = new Set();
  const seenAllTitles = new Set();

  // Include unread diffs first so recent updates stay visible across all tabs
  for (const r of unreadRows) {
    if (r.memoryId) seenAllMem.add(r.memoryId);
    seenAllTitles.add(r.title);
    allRows.push(r);
  }

  for (const m of feedSource) {
    if (!m || !m.id) continue;
    const memId = String(m.id);
    const rawBody = String(m.body || "").trim();
    const cleanBody = _homeCleanBody(rawBody);
    const title = _homeHumanTitle(m.title, cleanBody || rawBody);
    const tsMs = Number(m.updated_at || m.created_at || 0);
    const isManualOnly = Boolean(m.is_manual_only || m.primary_source === "notes.manual");
    const artifactType = m.target_type === "decision" || m.kind === "decision" ? "decision" : "memory";
    const rawKind = String(m.kind || (artifactType === "decision" ? "decision" : "fact")).toLowerCase();
    const procedural = Boolean(m.procedural || rawKind === "procedure" || rawKind === "procedural");
    const privacy = m.privacy_tier || m.privacy || "shareable";

    const existingUnread = unreadByMemId.get(memId);
    if (existingUnread) {
      // Hydrate missing fields or newer edits on the unread diff card from the live memory/decision record
      if (cleanBody && (!existingUnread.body || tsMs > Number(existingUnread.tsMs || 0))) {
        existingUnread.body = cleanBody;
        existingUnread.rawBody = rawBody;
        if (title) existingUnread.title = title;
      }
      if (!existingUnread.project && m.project) existingUnread.project = String(m.project);
      if (!existingUnread.primarySource && m.primary_source) existingUnread.primarySource = String(m.primary_source);
      if (m.privacy || m.privacy_tier) existingUnread.privacy = privacy;
      if (m.revision != null) existingUnread.revision = Number(m.revision) || null;
      if (m.sha256) existingUnread.sha256 = m.sha256;
      continue;
    }

    const isRecentManualUnread = (
      (justRemSet.has(memId) || (isManualOnly && tsMs > 0 && (nowEpochMs - tsMs) < 24 * 3600 * 1000))
      && !ackIds.has(memId)
      && !(ackThrough > 0 && tsMs > 0 && tsMs <= ackThrough)
    );
    const row = {
      rowKey: `mem:${memId}`,
      source: "memory",
      diffId: "",
      memoryId: memId,
      artifactType,
      rawKind,
      procedural,
      changeType: "",
      kindMeta: _homeKindMeta(rawKind, procedural, ""),
      title,
      titleDerivedFromBody: typeof isSnakeCaseTitle === "function" && isSnakeCaseTitle(m.title),
      body: cleanBody,
      rawBody,
      revision: m.revision != null ? (Number(m.revision) || null) : null,
      sha256: m.sha256,
      privacy,
      project: String(m.project || "").trim(),
      primarySource: String(m.primary_source || (isManualOnly ? "notes.manual" : "")).trim(),
      isManualOnly,
      note: "",
      tsMs,
      evidenceCount: Number(m.evidence_count || 0),
      usageCount: Number(m.usage_count || 0),
      reviewed: !isRecentManualUnread,
      hasUnreadDiff: isRecentManualUnread,
    };
    if (isRecentManualUnread && !seenDiffMem.has(memId)) {
      seenDiffMem.add(memId);
      unreadRows.push(row);
    } else if (reviewedRows.length < 4 && !seenDiffMem.has(memId)) {
      reviewedRows.push(row);
    }
    if (!seenAllMem.has(memId) && !seenAllTitles.has(title)) {
      seenAllMem.add(memId);
      seenAllTitles.add(title);
      allRows.push(row);
    }
  }

  const hasPulseFeed = Boolean(
    TODAY_PULSE_STATE.loaded
    && (Array.isArray(pulseData.recent_feed) || Array.isArray(pulseData.recent_memories)),
  );
  // Fallback to timeline items only when pulse payload has no recent_feed yet
  if (!hasPulseFeed && !feedSource.length) {
    const tlItems = Array.isArray(STATE.timeline && STATE.timeline.items) ? STATE.timeline.items : [];
    for (const it of tlItems) {
      if (allRows.length >= 30) break;
      if (!it || it.dismissed) continue;
      if (it.artifact_type !== "memory" && it.artifact_type !== "decision") continue;
      const memId = String(it.id || "");
      const rawBody = String(it.body || "").trim();
      const cleanBody = _homeCleanBody(rawBody);
      const title = _homeHumanTitle(it.title, cleanBody || rawBody);
      if (!memId || seenAllMem.has(memId) || seenAllTitles.has(title)) continue;
      seenAllMem.add(memId);
      seenAllTitles.add(title);
      const rawKind = String(it.memory_kind || (it.artifact_type === "decision" ? "decision" : "fact")).toLowerCase();
      const procedural = Boolean(it.procedural || rawKind === "procedure" || rawKind === "procedural");
      const row = {
        rowKey: `mem:${memId}`,
        source: "memory",
        diffId: "",
        memoryId: memId,
        artifactType: it.artifact_type,
        rawKind,
        procedural,
        changeType: "",
        kindMeta: _homeKindMeta(rawKind, procedural, ""),
        title,
        titleDerivedFromBody: typeof isSnakeCaseTitle === "function" && isSnakeCaseTitle(it.title),
        body: cleanBody,
        rawBody,
        revision: it.revision != null ? (Number(it.revision) || null) : null,
        sha256: it.sha256,
        privacy: it.privacy_tier || "shareable",
        project: String(it.project || "").trim(),
        primarySource: String(it.primary_source || "").trim(),
        isManualOnly: false,
        note: String((it.feedback && it.feedback.note) || "").trim(),
        tsMs: Number(it.t_end_ms || it.t_ms || 0),
        evidenceCount: Number(it.evidence_count || 0),
        usageCount: Number(it.usage_count || 0),
        reviewed: true,
        hasUnreadDiff: false,
      };
      allRows.push(row);
      if (reviewedRows.length < 4) reviewedRows.push(row);
    }
  }

  allRows.sort((a, b) => Number(b.tsMs || 0) - Number(a.tsMs || 0));
  const preferenceRows = allRows.filter((r) => r.rawKind === "preference");
  const decisionRows = allRows.filter((r) => r.artifactType === "decision" || r.rawKind === "decision");

  return { unreadRows, reviewedRows, allRows, preferenceRows, decisionRows };
}

function _collectHomeRecentRows() {
  const { unreadRows, reviewedRows, allRows } = _collectHomeFeedState();
  const byKey = new Map();
  for (const r of [...unreadRows, ...allRows, ...reviewedRows]) {
    if (r && r.rowKey && !byKey.has(r.rowKey)) byKey.set(r.rowKey, r);
  }
  return Array.from(byKey.values());
}

function _resolveActiveHomeFilter(unreadCount) {
  if (TODAY_PULSE_STATE.filterUserChosen) {
    return TODAY_PULSE_STATE.filter || "pending";
  }
  if (unreadCount > 0) return "pending";
  if (FEED_DIFF_STATE.loaded || TODAY_PULSE_STATE.loaded) return "all";
  return "pending";
}

function renderTodayTopbarFiltersHtml(feedState) {
  const st = feedState || _collectHomeFeedState();
  const unreadCnt = st.unreadRows.length;
  const activeFilter = _resolveActiveHomeFilter(unreadCnt);
  const tabs = [
    { key: "pending", label: "待确认", count: unreadCnt },
    { key: "all", label: "近期全部", count: 0 },
    { key: "preference", label: "偏好", count: 0 },
    { key: "decision", label: "决策", count: 0 },
  ];
  return `
    <div class="md-seg hb-filter-seg" role="tablist" aria-label="今日记忆筛选">
      ${tabs.map((t) => `
        <button
          type="button"
          class="md-seg-btn ${activeFilter === t.key ? "on" : ""}"
          role="tab"
          aria-selected="${activeFilter === t.key ? "true" : "false"}"
          data-home-action="set-filter"
          data-filter="${esc(t.key)}"
        >
          <span>${esc(t.label)}</span>
          ${t.count > 0 ? `<span class="hb-seg-cnt tnum">${fmtNum(t.count)}</span>` : ""}
        </button>
      `).join("")}
    </div>
  `;
}

function renderTodayTopbarAckHtml(feedState) {
  const st = feedState || _collectHomeFeedState();
  if (st.unreadRows.length <= 0) return "";
  return `
    <button
      type="button"
      class="md-btn md-btn--tonal md-btn--compact hb-ack-all-btn"
      data-home-action="ack-all-diffs"
      ${TODAY_PULSE_STATE.ackingAll ? "disabled" : ""}
    >${TODAY_PULSE_STATE.ackingAll ? "处理中…" : "全部没问题 ✓"}</button>
  `;
}

function renderTodayTopbarSlots() {
  const st = _collectHomeFeedState();
  const segHost = document.getElementById("hb-topbar-seg-host");
  if (segHost) segHost.innerHTML = renderTodayTopbarFiltersHtml(st);
  const ackHost = document.getElementById("hb-header-ack-host");
  if (ackHost) ackHost.innerHTML = renderTodayTopbarAckHtml(st);
}

function _renderHomeFeedCard(row, topoModel) {
  const isEditing = TODAY_PULSE_STATE.editingRowKey === row.rowKey;
  const menuOpen = TODAY_PULSE_STATE.openMenuKey === row.rowKey;
  const isBusy = TODAY_PULSE_STATE.busyRowKey === row.rowKey;
  const provOpen = Boolean(TODAY_PULSE_STATE.expandedProvenance && TODAY_PULSE_STATE.expandedProvenance[row.rowKey]);
  const kindMeta = row.kindMeta || _homeKindMeta(row.rawKind, row.procedural, row.changeType);

  const srcLabel = _homeSourceLabel(row.primarySource, row.isManualOnly);
  const timeText = _homeCardRelTime(row.tsMs);
  const provParts = [srcLabel];
  if (row.project) provParts.push(row.project);
  if (timeText) provParts.push(timeText);
  const provenanceLine = provParts.join(" · ");

  const scopeText = _homeVisibilityText(row.privacy, topoModel, row.project);
  let displayBody = row.body || "";
  let renderBodySrc = String(row.rawBody || displayBody || "").trim();
  if (row.titleDerivedFromBody && displayBody && row.title) {
    if (displayBody === row.title) {
      displayBody = "";
      renderBodySrc = "";
    } else if (displayBody.startsWith(row.title)) {
      const rest = displayBody.slice(row.title.length).replace(/^[：:，,。！？!?；;—–\-\s]+/, "").trim();
      if (rest.length >= 10) {
        displayBody = rest;
        if (renderBodySrc.startsWith(row.title)) {
          const rawRest = renderBodySrc.slice(row.title.length).replace(/^[：:，,。！？!?；;—–\-\s]+/, "").trim();
          if (rawRest.length >= 10) renderBodySrc = rawRest;
        }
      } else if (!rest) {
        displayBody = "";
        renderBodySrc = "";
      }
    }
  }
  const showBody = Boolean((displayBody && displayBody !== row.title) || (renderBodySrc && renderBodySrc !== row.title));
  const isLongBody = Boolean(showBody && (displayBody.length > 340 || renderBodySrc.split("\n").length > 8));
  const isBodyExpanded = Boolean(TODAY_PULSE_STATE.expandedBodyKeys && TODAY_PULSE_STATE.expandedBodyKeys[row.rowKey]);
  const bodyHtml = showBody
    ? (typeof renderSafeMarkdown === "function"
        ? renderSafeMarkdown(renderBodySrc, { compact: true, enableWikiLinks: true })
        : esc(displayBody))
    : "";
  const collapsedSummaryPreview = showBody && typeof stripMarkdownForPreview === "function"
    ? stripMarkdownForPreview(renderBodySrc, 160)
    : displayBody;
  const editPreviewMode = TODAY_PULSE_STATE.editPreviewMode === "preview" ? "preview" : "edit";
  const closedProvLabel = (row.primarySource === "knowledge" || row.primarySource === "knowledge_vault")
    ? "来源知识页"
    : ((row.evidenceCount === 0 && row.isManualOnly) ? "查看详情" : "查看来源原话");
  const provToggleLabel = provOpen ? "收起原话" : closedProvLabel;
  const showConfirmBtn = Boolean(row.hasUnreadDiff && !row.reviewed);
  const dangerLabel = row.source === "diff" ? "忘掉" : "归档";

  return `
    <article class="hb-fcard ${isEditing ? "is-editing" : ""} ${menuOpen ? "has-menu-open" : ""} ${provOpen && !isEditing ? "has-prov-open" : ""}" data-row-key="${esc(row.rowKey)}" data-kind="${esc(row.rawKind)}">
      <div class="hb-fcard-meta">
        <div class="hb-fcard-meta-l">
          <span class="hb-kind-pill ${kindMeta.cls}">${esc(kindMeta.label)}</span>
          <span class="hb-fcard-provenance">${esc(provenanceLine)}</span>
        </div>
        <span class="hb-fcard-scope ${row.privacy === "local_only" ? "is-local" : ""}">${esc(scopeText)}</span>
      </div>

      <div class="hb-fcard-title">${esc(row.title)}</div>

      ${showBody ? `
        <div class="hb-fcard-body md-prose md-prose--compact${isLongBody && !isBodyExpanded ? " is-clamped" : ""}" data-preview-excerpt="${esc(collapsedSummaryPreview)}">${bodyHtml}</div>
        ${isLongBody ? `
          <button
            type="button"
            class="hb-fcard-expand"
            data-home-action="toggle-card-body"
            data-row-key="${esc(row.rowKey)}"
            aria-expanded="${isBodyExpanded ? "true" : "false"}"
          >${isBodyExpanded ? "收起全文" : "展开完整内容"}</button>
        ` : ""}
      ` : ""}

      ${row.note ? `<div class="hb-fcard-note">批注 · ${typeof _mdInline === "function" ? _mdInline(esc(row.note)) : esc(row.note)}</div>` : ""}

      ${isEditing ? `
        <div class="hb-fcard-editor">
          <div class="md-editor-bar">
            <span class="md-editor-hint">支持 Markdown 批注（回车保存，Esc 取消）</span>
            <div class="md-seg md-editor-seg" role="tablist" aria-label="批注编辑与预览">
              <button type="button" class="md-seg-btn ${editPreviewMode !== "preview" ? "on" : ""}" role="tab" aria-selected="${editPreviewMode !== "preview" ? "true" : "false"}" data-home-action="set-edit-mode" data-mode="edit">编辑</button>
              <button type="button" class="md-seg-btn ${editPreviewMode === "preview" ? "on" : ""}" role="tab" aria-selected="${editPreviewMode === "preview" ? "true" : "false"}" data-home-action="set-edit-mode" data-mode="preview">预览</button>
            </div>
          </div>
          <textarea
            class="hb-edit-textarea ${editPreviewMode === "preview" ? "hidden" : ""}"
            rows="2"
            data-home-edit-key="${esc(row.rowKey)}"
            placeholder="写一句补充或纠正（回车保存，Esc 取消）…"
            aria-label="批注内容"
          >${esc(TODAY_PULSE_STATE.editDraft)}</textarea>
          ${editPreviewMode === "preview" ? `
            <div class="md-editor-preview md-prose md-prose--compact">${typeof renderSafeMarkdown === "function" ? renderSafeMarkdown(TODAY_PULSE_STATE.editDraft, { compact: true, emptyText: "（暂无批注预览内容）" }) : esc(TODAY_PULSE_STATE.editDraft)}</div>
          ` : ""}
          <div class="hb-editor-acts">
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-home-action="cancel-edit">取消</button>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-home-action="save-edit" data-row-key="${esc(row.rowKey)}" ${isBusy ? "disabled" : ""}>${isBusy ? "保存中…" : "保存"}</button>
          </div>
        </div>
      ` : `
        <div class="hb-fcard-foot">
          <button
            type="button"
            class="hb-fcard-link hb-prov-toggle ${provOpen ? "is-open" : ""}"
            data-home-action="toggle-card-provenance"
            data-row-key="${esc(row.rowKey)}"
            data-id="${esc(row.memoryId)}"
            data-kind="${esc(row.artifactType)}"
            aria-expanded="${provOpen ? "true" : "false"}"
          ><span>${esc(provToggleLabel)}</span>${provOpen ? _HB_CHEVRON_UP_SVG : _HB_CHEVRON_DOWN_SVG}</button>

          <div class="hb-fcard-acts">
            <button
              type="button"
              class="md-btn md-btn--text md-btn--compact hb-act-forget"
              data-home-action="forget-row"
              data-row-key="${esc(row.rowKey)}"
              ${isBusy ? "disabled" : ""}
              title="${row.source === "diff" ? "忘掉这条记忆" : "归档这条记忆"}"
            >${esc(dangerLabel)}</button>
            <button
              type="button"
              class="md-btn md-btn--text md-btn--compact hb-act-edit"
              data-home-action="start-edit"
              data-row-key="${esc(row.rowKey)}"
              ${isBusy ? "disabled" : ""}
            >改一句</button>
            ${showConfirmBtn ? `
              <button
                type="button"
                class="hb-act-confirm"
                data-home-action="confirm-row"
                data-row-key="${esc(row.rowKey)}"
                ${isBusy ? "disabled" : ""}
              >没问题 ✓</button>
            ` : ""}
            ${row.memoryId ? `
              <div class="pop-wrap">
                <button
                  type="button"
                  class="md-icon-btn hb-act-more"
                  data-home-action="toggle-card-menu"
                  data-row-key="${esc(row.rowKey)}"
                  aria-haspopup="menu"
                  aria-expanded="${menuOpen ? "true" : "false"}"
                  aria-label="更多操作"
                  title="更多操作"
                >${_HB_MORE_DOTS_SVG}</button>
                ${menuOpen ? `
                  <div class="pop-menu hb-card-pop${TODAY_PULSE_STATE.openMenuDropup ? " is-dropup" : ""}" role="menu">
                    <button type="button" class="pop-item" role="menuitem" data-home-action="open-memory" data-id="${esc(row.memoryId)}" data-kind="${esc(row.artifactType)}" data-title="${esc(row.title)}">在记忆全景查看</button>
                  </div>
                ` : ""}
              </div>
            ` : ""}
          </div>
        </div>
        ${provOpen ? _renderHomeProvenanceDrawer(row) : ""}
      `}
    </article>
  `;
}

function renderTodayFeedHtml() {
  const st = _collectHomeFeedState();
  const topo = _resolveConnectTopologyModel();
  const activeFilter = _resolveActiveHomeFilter(st.unreadRows.length);

  if (activeFilter === "pending") {
    if (st.unreadRows.length > 0) {
      const visible = st.unreadRows.slice(0, TODAY_PULSE_STATE.feedLimit);
      const remaining = Math.max(0, st.unreadRows.length - visible.length);
      return `
        <div class="hb-feed-list" data-feed-filter="pending">
          ${visible.map((row) => _renderHomeFeedCard(row, topo)).join("")}
          ${remaining > 0 ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact hb-load-more" data-home-action="show-more-feed">显示更多（还有 ${fmtNum(remaining)} 条）</button>` : ""}
        </div>
      `;
    }

    const hasHistory = st.reviewedRows.length > 0 || Boolean(TODAY_PULSE_STATE.lastAckUndo);
    return `
      <div class="hb-feed-list" data-feed-filter="pending">
        <div class="hb-zero-card" data-inbox-state="zero">
          <div class="hb-zero-l">
            <span class="hb-zero-check">${_HB_CHECK_SVG}</span>
            <div class="hb-zero-copy">
              <div class="hb-zero-title">${hasHistory ? "近期新记忆都看过啦" : "暂无待确认的新记忆"}</div>
              <div class="hb-zero-sub">${hasHistory ? "已确认的记忆会自动供已连接 Agent 按需召回。" : "正常使用已连接的 AI 助手后，高信号偏好与决策会自动沉淀到这里。"}</div>
            </div>
          </div>
          <div class="hb-zero-acts">
            ${TODAY_PULSE_STATE.lastAckUndo ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-home-action="undo-ack-diffs" ${TODAY_PULSE_STATE.ackingAll ? "disabled" : ""}>撤销</button>` : ""}
            ${st.reviewedRows.length > 0 ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-home-action="toggle-reviewed-peek" aria-expanded="${TODAY_PULSE_STATE.showReviewedPeek ? "true" : "false"}">${TODAY_PULSE_STATE.showReviewedPeek ? "收起已看" : "查看最近已看"}</button>` : ""}
            ${st.allRows.length > 0 ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-home-action="set-filter" data-filter="all">看近期全部</button>` : ""}
          </div>
        </div>
        ${TODAY_PULSE_STATE.showReviewedPeek && st.reviewedRows.length > 0 ? `
          <div class="hb-reviewed-stack">
            ${st.reviewedRows.map((row) => _renderHomeFeedCard(row, topo)).join("")}
          </div>
        ` : ""}
      </div>
    `;
  }

  const list = activeFilter === "preference"
    ? st.preferenceRows
    : (activeFilter === "decision" ? st.decisionRows : st.allRows);

  if (!list.length) {
    const emptyMsg = activeFilter === "preference"
      ? "暂无近期偏好记忆，正常与 AI 协作后会自动提炼。"
      : (activeFilter === "decision"
        ? "暂无近期工程或产品决策记录。"
        : "还没有沉淀任何记忆，接入 AI 助手并开始对话后会自动生成。");
    return `
      <div class="hb-feed-list" data-feed-filter="${esc(activeFilter)}">
        <div class="hb-empty-card">
          <div class="hb-zero-title">${esc(emptyMsg)}</div>
          <div class="hb-zero-acts">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-home-action="open-all-memories">前往记忆全景 →</button>
          </div>
        </div>
      </div>
    `;
  }

  const visible = list.slice(0, TODAY_PULSE_STATE.feedLimit);
  const remaining = Math.max(0, list.length - visible.length);
  return `
    <div class="hb-feed-list" data-feed-filter="${esc(activeFilter)}">
      ${visible.map((row) => _renderHomeFeedCard(row, topo)).join("")}
      ${remaining > 0 ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact hb-load-more" data-home-action="show-more-feed">显示更多（还有 ${fmtNum(remaining)} 条）</button>` : ""}
    </div>
  `;
}

function renderTodayFeedSlot() {
  const host = document.getElementById("hb-feed-host");
  if (!host) return;
  host.innerHTML = renderTodayFeedHtml();
}

const CONTEXT_HEALTH_STATE = {
  loaded: false,
  loading: false,
  pendingForce: false,
  reqSeq: 0,
  data: null,
};

async function loadContextHealth(force) {
  if (typeof fetch !== "function") return CONTEXT_HEALTH_STATE.data;
  if (CONTEXT_HEALTH_STATE.loading) {
    if (force) CONTEXT_HEALTH_STATE.pendingForce = true;
    return CONTEXT_HEALTH_STATE.data;
  }
  if (CONTEXT_HEALTH_STATE.loaded && !force) return CONTEXT_HEALTH_STATE.data;
  CONTEXT_HEALTH_STATE.loading = true;
  CONTEXT_HEALTH_STATE.pendingForce = false;
  const seq = ++CONTEXT_HEALTH_STATE.reqSeq;
  try {
    const data = await _todayFetchJson("/api/v2/context/health");
    if (seq !== CONTEXT_HEALTH_STATE.reqSeq) return CONTEXT_HEALTH_STATE.data;
    if (data && (data.dimensions || data.by_source || Array.isArray(data.alerts))) {
      CONTEXT_HEALTH_STATE.data = data;
      CONTEXT_HEALTH_STATE.loaded = true;
      if (typeof STATE !== "undefined" && STATE) {
        STATE.contextHealth = data;
      }
      renderTodayRailSlot();
      if (typeof STATE !== "undefined" && STATE && STATE.tab === "plugins" && typeof renderPlugins === "function") {
        renderPlugins();
      }
    }
  } catch (_) {
    // Non-blocking: degrades quietly when health endpoint is unavailable.
  } finally {
    if (seq === CONTEXT_HEALTH_STATE.reqSeq) {
      CONTEXT_HEALTH_STATE.loading = false;
      if (CONTEXT_HEALTH_STATE.pendingForce) {
        CONTEXT_HEALTH_STATE.pendingForce = false;
        loadContextHealth(true);
      }
    }
  }
  return CONTEXT_HEALTH_STATE.data;
}

function _isTodaySyncAlert(alert) {
  return alert && (alert.dimension === "ingestion"
    || String(alert.id || "").startsWith("stale")
    || String(alert.id || "").startsWith("failing"));
}

function _computeTodaySourceHealthSummary(topoModel) {
  const chList = (STATE.channels && Array.isArray(STATE.channels.channels)) ? STATE.channels.channels : [];
  const realChannels = chList.filter((c) => c && c.category !== "reserved" && c.category !== "planned" && c.source !== "vault");
  const doctors = (STATE.channels && STATE.channels.doctors && typeof STATE.channels.doctors === "object")
    ? STATE.channels.doctors
    : {};
  const failingSourceSet = new Set();
  const permMissingSourceSet = new Set();
  const badRunStatuses = new Set(["failed", "error", "auth_required", "cli_missing", "not_configured", "timeout", "degraded", "exec_error"]);
  const nonOkActionStatuses = new Set([...badRunStatuses, "permission_denied"]);
  const badDaemonStatuses = new Set(["failed", "error", "degraded"]);
  const diagnosticProbeActions = new Set(["check_permissions", "request_permissions"]);
  const syncActionIds = new Set(["sync", "sync_now", "sync_once"]);
  const isLocalPaused = Boolean(topoModel && topoModel.localPaused);
  let latestSyncMs = 0;
  let activeChCount = 0;

  const isDaemonOnlyPlugin = (daemonStatus, meta) => {
    if (!daemonStatus || typeof daemonStatus !== "object" || daemonStatus.configured !== true) {
      return false;
    }
    const syncIv = meta ? meta.syncIntervalSeconds : null;
    const hasSync = Boolean(meta && meta.hasSyncAction);
    return (syncIv === null || syncIv === undefined) && !hasSync;
  };

  const isSupersededPluginLastRun = (lastRun, daemonStatus, meta) => {
    if (!lastRun || typeof lastRun !== "object") return false;
    const installedAtMs = Number((meta && meta.installedAtMs) || 0) || 0;
    const runAtMs = Number(lastRun.at_ms || 0) || 0;
    if (installedAtMs > 0 && runAtMs > 0 && runAtMs < installedAtMs) {
      return true;
    }
    if (isDaemonOnlyPlugin(daemonStatus, meta) && daemonStatus.running === true) {
      const action = String(lastRun.action || "").trim().toLowerCase();
      const trigger = String(lastRun.trigger || "").trim().toLowerCase();
      const status = String(lastRun.status || "").trim().toLowerCase();
      const isNonOk = lastRun.ok === false || nonOkActionStatuses.has(status);
      if (isNonOk && diagnosticProbeActions.has(action) && trigger !== "scheduled") {
        return true;
      }
    }
    return false;
  };

  const classifyRunAndDaemon = (sourceKey, lastRun, daemonStatus, meta) => {
    if (!sourceKey) return;
    const effRun = isSupersededPluginLastRun(lastRun, daemonStatus, meta) ? null : lastRun;
    const runStatus = String((effRun && effRun.status) || "").trim().toLowerCase();
    const runNotes = (effRun && effRun.notes) || "";
    const isPureIcloudWait = sourceKey === "voice"
      && typeof _isPureICloudWaitHint === "function"
      && _isPureICloudWaitHint(runNotes);
    if (runStatus === "permission_denied") {
      permMissingSourceSet.add(sourceKey);
      return;
    }
    const runBad = Boolean(
      effRun
      && !isPureIcloudWait
      && (effRun.ok === false || badRunStatuses.has(runStatus)),
    );
    const daemonStopped = Boolean(
      isDaemonOnlyPlugin(daemonStatus, meta)
      && daemonStatus.running === false
      && !isLocalPaused,
    );
    const daemonBad = Boolean(
      daemonStatus && (
        badDaemonStatuses.has(String(daemonStatus.status || "").trim().toLowerCase())
        || daemonStopped
      ),
    );
    if (runBad || daemonBad) {
      failingSourceSet.add(sourceKey);
    }
  };

  for (const ch of realChannels) {
    const srcKey = String(ch.source || "").trim();
    const cnt = Number((ch.counts && ch.counts.total) || 0);
    const lastT = Number((ch.counts && ch.counts.last_t_start) || (ch.last_run && ch.last_run.finished_at) || 0);
    if (cnt > 0) activeChCount += 1;
    if (lastT > latestSyncMs) latestSyncMs = lastT;
    if (ch.enabled !== false) {
      const chActions = Array.isArray(ch.actions) ? ch.actions : [];
      classifyRunAndDaemon(srcKey, ch.last_run, ch.daemon_status, {
        installedAtMs: Number(ch.installed_at_ms || 0) || 0,
        syncIntervalSeconds: ch.sync_interval_seconds ?? null,
        hasSyncAction: chActions.some((a) => a && syncActionIds.has(String(a.id || ""))),
      });
    }
    if (srcKey === "clipboard") {
      const cDoc = doctors.clipcontext || {};
      const hasArchive = Boolean(
        cDoc.available
        || (cDoc.snapshot && cDoc.snapshot.available)
        || (cDoc.raw_manifest && cDoc.raw_manifest.available),
      );
      if (hasArchive && cDoc.producer && cDoc.producer.checked && cDoc.producer.running === false) {
        failingSourceSet.add("clipboard");
      }
    }
  }

  const wDoc = doctors.window || {};
  if (wDoc.accessibility_trusted === false || wDoc.accessibility_needs_permission === true) {
    permMissingSourceSet.add("window");
  }

  const pluginLists = [
    (STATE.plugins && Array.isArray(STATE.plugins.plugins)) ? STATE.plugins.plugins : [],
    (STATE.channels && Array.isArray(STATE.channels.plugins)) ? STATE.channels.plugins : [],
  ];
  for (const list of pluginLists) {
    for (const pl of list) {
      if (!pl || pl.enabled === false) continue;
      const srcKey = String(pl.source_namespace || pl.source || pl.id || "").trim();
      const plActions = Array.isArray(pl.actions) ? pl.actions : [];
      classifyRunAndDaemon(srcKey, pl.last_run, pl.daemon_status, {
        installedAtMs: Number(pl.installed_at_ms || 0) || 0,
        syncIntervalSeconds: pl.sync_interval_seconds ?? null,
        hasSyncAction: plActions.some((a) => a && syncActionIds.has(String(a.id || ""))),
      });
    }
  }

  const whSources = (STATE.warehouse && Array.isArray(STATE.warehouse.sources)) ? STATE.warehouse.sources : [];
  for (const ws of whSources) {
    if (!ws || ws.health_state !== "warn" || ws.health_kind === "icloud_waiting") continue;
    const srcKey = String(ws.source || "").trim();
    if (!srcKey) continue;
    if (ws.health_kind === "permission_denied") {
      permMissingSourceSet.add(srcKey);
    } else {
      failingSourceSet.add(srcKey);
    }
  }

  for (const id of failingSourceSet) {
    permMissingSourceSet.delete(id);
  }

  const healthData = (CONTEXT_HEALTH_STATE && CONTEXT_HEALTH_STATE.data) || {};
  const ingDim = (healthData.dimensions && healthData.dimensions.ingestion) || {};
  const healthFailing = Number(ingDim.failing_plugins ?? healthData.failing_plugins ?? 0) || 0;
  const staleSources = Array.isArray(ingDim.stale_sources)
    ? ingDim.stale_sources
    : (Array.isArray(healthData.stale_sources) ? healthData.stale_sources : []);
  const healthAlerts = Array.isArray(healthData.alerts) ? healthData.alerts : [];
  const ingestionAlerts = healthAlerts.filter(_isTodaySyncAlert);
  const hasErrorAlert = ingestionAlerts.some((al) => al.severity === "error");
  const failingCount = Math.max(failingSourceSet.size, healthFailing);
  const permMissingCount = permMissingSourceSet.size;
  const staleCount = staleSources.length;
  const hasDegraded = failingCount > 0 || permMissingCount > 0 || staleCount > 0 || ingestionAlerts.length > 0;

  let statusTagCls = "is-ok";
  let statusDotCls = "ok";
  // A separate privacy error remains actionable in the rail. Only claim
  // success for sync in that case, not the whole application.
  let statusLabel = healthAlerts.some((al) => al?.severity === "error") ? "同步正常" : "正常运转";
  if (topoModel && topoModel.localPaused) {
    statusTagCls = "is-paused";
    statusDotCls = "amber";
    statusLabel = "已暂停注入";
  } else if (failingCount > 0 || hasErrorAlert) {
    statusTagCls = "is-error";
    statusDotCls = "error";
    statusLabel = failingCount > 0 ? `${fmtNum(failingCount)} 个源同步异常` : "数据源同步异常";
  } else if (permMissingCount > 0) {
    statusTagCls = "is-warn";
    statusDotCls = "amber";
    statusLabel = `${fmtNum(permMissingCount)} 个源缺少权限`;
  } else if (staleCount > 0 || ingestionAlerts.length > 0) {
    statusTagCls = "is-warn";
    statusDotCls = "amber";
    statusLabel = staleCount > 0 ? `${fmtNum(staleCount)} 个源待同步` : "同步需关注";
  }

  const totalActive = Math.max(Number((topoModel && topoModel.activeSourceCount) || 0), activeChCount);
  const degradedCount = Math.min(totalActive, failingCount + permMissingCount + staleCount);
  const healthyCount = Math.max(0, totalActive - degradedCount);

  return {
    failingCount,
    permMissingCount,
    staleCount,
    staleSources,
    healthAlerts,
    latestSyncMs,
    activeChCount,
    totalActive,
    healthyCount,
    hasDegraded,
    statusTagCls,
    statusDotCls,
    statusLabel,
  };
}

function _buildRailActionItems(srcHealth) {
  const items = [];

  // 1. Pending Knowledge Vault materials
  const knSt = (typeof KN_STATE !== "undefined" && KN_STATE && KN_STATE.status) ? KN_STATE.status : null;
  const knVault = knSt && knSt.vault;
  const knOv = (typeof KN_STATE !== "undefined" && KN_STATE && KN_STATE.vaultOverview) ? KN_STATE.vaultOverview : null;
  const knPending = typeof _knTotalPendingCount === "function"
    ? _knTotalPendingCount(knOv, knVault)
    : Number((knVault && knVault.configured && knVault.pending_vault_total) || 0);
  if (knPending > 0) {
    const pageCnt = Number((knOv && knOv.counts && knOv.counts.total) || (knVault && knVault.page_count) || 0);
    items.push({
      dotCls: "amber",
      title: `${fmtNum(knPending)} 篇新素材待收录知识库`,
      sub: pageCnt > 0 ? `已有 ${fmtNum(pageCnt)} 篇结构化知识页` : "来自近期对话与网页摘录",
      tab: "knowledge",
      key: "knowledge-pending",
    });
  } else if (knVault && knVault.configured === false) {
    items.push({
      dotCls: "muted",
      title: "绑定本地知识库目录",
      sub: "开启双链笔记与素材按需整理",
      tab: "knowledge",
      key: "knowledge-setup",
    });
  }

  // 2. Pending Encrypted Vault authorization requests
  const vaultPending = Number(
    (STATE.vault && (
      typeof STATE.vault.pending_requests_count === "number"
        ? STATE.vault.pending_requests_count
        : (Array.isArray(STATE.vault.pending_requests) ? STATE.vault.pending_requests.length : 0)
    )) || 0,
  );
  if (vaultPending > 0) {
    items.push({
      dotCls: "amber",
      title: `${fmtNum(vaultPending)} 条资料库授权待确认`,
      sub: "前往加密资料库审批高敏请求",
      tab: "vault",
      key: "vault-pending",
    });
  }

  // 3. Failing connectors, missing-permission sources, stale sources & truthful healthy sources summary
  if (srcHealth.failingCount > 0) {
    items.push({
      dotCls: "error",
      title: `${fmtNum(srcHealth.failingCount)} 个数据源同步异常`,
      sub: "查看连接器状态与授权设置",
      tab: "plugins",
      key: "sources-error",
    });
  }
  if (srcHealth.permMissingCount > 0) {
    items.push({
      dotCls: "amber",
      title: `${fmtNum(srcHealth.permMissingCount)} 个数据源缺少系统权限`,
      sub: "前往数据源面板开启权限以恢复完整采集",
      tab: "warehouse",
      key: "sources-permission",
    });
  }
  if (srcHealth.failingCount === 0 && srcHealth.staleCount > 0 && !srcHealth.healthAlerts.some((al) => al && al.dimension === "ingestion")) {
    items.push({
      dotCls: "amber",
      title: `${fmtNum(srcHealth.staleCount)} 个数据源长时间未更新`,
      sub: "点击检查采集状态或手动触发同步",
      tab: "plugins",
      key: "sources-stale",
    });
  }

  // 3b. Actionable Context Health alerts (only surfaced when a real issue/backlog exists)
  const visibleHealthAlerts = srcHealth.healthAlerts
    .filter((al) => al && !(al.dimension === "ingestion" && srcHealth.failingCount > 0))
    .slice(0, 2);
  for (const al of visibleHealthAlerts) {
    const isDream = al.action === "open_dream";
    items.push({
      dotCls: al.severity === "error" ? "error" : "amber",
      title: String(al.title || "数据源待处理"),
      sub: String(al.detail || "点击查看详情"),
      tab: isDream ? "today" : "plugins",
      homeAction: isDream ? "open-dream-settings" : "open-tab",
      key: `health-${String(al.id || "alert")}`,
      sourceDetail: _isTodaySyncAlert(al),
    });
  }

  if (srcHealth.hasDegraded) {
    if (srcHealth.healthyCount > 0) {
      items.push({
        dotCls: "ok",
        title: `其余 ${fmtNum(srcHealth.healthyCount)} 个数据源正常`,
        sub: srcHealth.latestSyncMs > 0 ? `最近同步 · ${_homeCardRelTime(srcHealth.latestSyncMs)}` : "点击查看各数据源状态",
        tab: "plugins",
        key: "sources-healthy",
      });
    }
  } else {
    items.push({
      dotCls: srcHealth.healthyCount > 0 ? "ok" : "muted",
      title: srcHealth.healthyCount > 0 ? `${fmtNum(srcHealth.healthyCount)} 个数据源采集正常` : "开启本地上下文采集",
      sub: srcHealth.latestSyncMs > 0 ? `最近同步 · ${_homeCardRelTime(srcHealth.latestSyncMs)}` : "按需开启浏览器、剪贴板与对话来源",
      tab: "plugins",
      key: "sources-healthy",
    });
  }

  return items;
}

function renderTodayRailHtml() {
  const topo = _resolveConnectTopologyModel();
  const pulse = TODAY_PULSE_STATE.data || {};
  const rec = pulse.recall || {};
  const rhy = pulse.rhythm || {};

  // ---- Card 1: Connection & Status + Actionable Shortcuts ----
  const visibleSources = topo.sourcePills.slice(0, 3);
  const extraSources = Math.max(0, topo.activeSourceCount - visibleSources.length);
  const srcChipsHtml = visibleSources.length
    ? visibleSources.map((src) => `
        <button
          type="button"
          class="hb-pill-neutral"
          data-home-action="open-plugins"
          data-source-id="${esc(src.id)}"
          title="查看数据源与连接器"
        >${esc(src.label)}</button>
      `).join("") + (extraSources > 0
        ? `<button type="button" class="hb-pill-neutral tnum" data-home-action="open-plugins" title="查看全部数据源">+${fmtNum(extraSources)}</button>`
        : "")
    : `<button type="button" class="hb-pill-neutral" data-home-action="open-plugins">配置来源</button>`;

  const agentChips = [];
  if (topo.connectedNames.length) {
    topo.connectedNames.slice(0, 3).forEach((name) => {
      agentChips.push(
        `<button type="button" class="hb-pill-ok" data-home-action="chub-open-agents" data-chub-tab="local">${esc(name)}</button>`,
      );
    });
    const extraLocal = Math.max(0, Math.max(topo.localConnectedCount, topo.connectedNames.length) - 3);
    if (extraLocal > 0) {
      agentChips.push(
        `<button type="button" class="hb-pill-neutral tnum" data-home-action="chub-open-agents" data-chub-tab="local">+${fmtNum(extraLocal)}</button>`,
      );
    }
  } else if (topo.localConnectedCount > 0) {
    agentChips.push(
      `<button type="button" class="hb-pill-ok tnum" data-home-action="chub-open-agents" data-chub-tab="local">本机 ${fmtNum(topo.localConnectedCount)} 个</button>`,
    );
  }
  if (topo.remoteRunning || topo.remoteActiveGrants > 0) {
    const cloudTxt = topo.remoteActiveGrants > 0 ? `云端: ${fmtNum(topo.remoteActiveGrants)}` : "云端在线";
    agentChips.push(
      `<button type="button" class="hb-pill-cloud" data-home-action="chub-open-agents" data-chub-tab="remote">${esc(cloudTxt)}</button>`,
    );
  }
  if (!agentChips.length) {
    agentChips.push(
      `<button type="button" class="hb-pill-neutral" data-home-action="chub-open-agents" data-chub-tab="local">尚未接入</button>`,
    );
  }

  const srcHealth = _computeTodaySourceHealthSummary(topo);
  const actionRows = _buildRailActionItems(srcHealth);
  const renderRow = (a) => `
    <button type="button" class="hb-action-row" data-home-action="${esc(a.homeAction || "open-tab")}" data-tab="${esc(a.tab)}" data-rail-item="${esc(a.key)}">
      ${a.key === "sources-healthy" && a.dotCls === "ok" ? '<span class="hb-source-link">查看数据源与连接器</span>' : ""}
      <span class="hb-action-row-l">
        <span class="hb-dot ${esc(a.dotCls)}"></span>
        <span class="hb-action-row-copy">
          <span class="hb-action-row-title">${esc(a.title)}</span>
          <span class="hb-action-row-sub">${esc(a.sub)}</span>
        </span>
      </span>
      <span class="hb-action-row-go" aria-hidden="true">→</span>
    </button>
  `;
  // The sidebar polls a separate bounded sample. Keep source-specific actions
  // available on demand without counting those signals twice or moving private
  // details into the global badge. Other requests (e.g. Vault) stay visible.
  const isDetail = (a) => a.sourceDetail || (srcHealth.hasDegraded && a.key.startsWith("sources-"));
  const details = actionRows.filter(isDetail);
  const expanded = document.querySelector("#hb-rail-host .hb-sync-details[open]");
  const actionRowsHtml = actionRows.filter((a) => !isDetail(a)).map(renderRow).join("")
    + (details.length ? `
      <details class="hb-sync-details" ${expanded ? "open" : ""}>
        <summary>同步与权限详情</summary>
        <div class="hb-action-list">${details.map(renderRow).join("")}</div>
      </details>` : "");

  // ---- Card 2: AI Recall Dashboard + Recent Agent Recalls ----
  const totalRecalls = Number(rec.total_recalls || 0);
  const usageAvailable = rec.total_recalls !== null;
  const activeMemories = Number(rec.active_memories || 0);
  const newThisWeek = Number(rec.new_this_week_memories || 0);
  const usedWeek = Number(rec.used_this_week_memories ?? rec.used_this_week ?? 0);
  const streakDays = Number(rhy.streak_days || 0);
  const days = Array.isArray(rhy.days) && rhy.days.length === 7 ? rhy.days : _defaultSevenDays();

  const weekBadgeHtml = newThisWeek > 0
    ? `<span class="hb-pill-ok tnum">本周 +${fmtNum(newThisWeek)} 条</span>`
    : (usedWeek > 0 ? `<span class="hb-pill-ok tnum">本周 ${fmtNum(usedWeek)} 次</span>` : "");

  const rhythmColsHtml = days.map((d) => {
    const lv = Math.max(0, Math.min(5, Number(d.level || 0)));
    const isToday = Boolean(d.is_today);
    const tip = `${d.day_key || ""} · ${fmtNum(d.count || 0)} 条`;
    let dots = "";
    for (let i = 5; i >= 1; i--) {
      const cls = i <= lv ? (isToday ? "hb-rdot is-today" : "hb-rdot is-on") : "hb-rdot";
      dots += `<span class="${cls}"></span>`;
    }
    return `
      <div class="hb-rhythm-col" title="${esc(tip)}" aria-label="${esc(tip)}">
        <div class="hb-rhythm-dots">${dots}</div>
        <span class="hb-rhythm-lbl ${isToday ? "is-today" : ""}">${esc(d.label || "")}</span>
      </div>
    `;
  }).join("");

  const recentRecalls = Array.isArray(pulse.recent_recalls) ? pulse.recent_recalls.slice(0, 3) : [];
  const hasConnectedAgents = Boolean(
    topo.localConnectedCount > 0
    || topo.connectedNames.length > 0
    || topo.remoteRunning
    || topo.remoteActiveGrants > 0,
  );
  const emptyRecallsCopy = hasConnectedAgents
    ? (topo.localPaused
      ? "Agent 记忆注入已暂停，恢复后新的召回记录会显示在这里。"
      : (totalRecalls > 0
        ? "已连接 AI 助手，近期暂无新的调用记录；下次对话触发召回后会显示在这里。"
        : "已连接 AI 助手，待发起对话后每次自动召回会记录在这里。"))
    : "接入 AI 助手后，每次自动召回会记录在这里。";
  const recallsHtml = recentRecalls.length
    ? recentRecalls.map((item) => {
        const timeTxt = _homeCompactRelTime(item.ts_ms);
        if (item.source === "remote_mcp") {
          const toolSummary = item.tool === "search_knowledge_vault"
            ? "检索知识库"
            : (item.count > 0 ? `召回 ${fmtNum(item.count)} 条记忆` : "召回记忆");
          return `
            <button type="button" class="hb-log-row" data-home-action="chub-open-agents" data-chub-tab="remote">
              <span class="hb-log-text"><strong>${esc(item.agent || "云端 Agent")}</strong> ${esc(toolSummary)}</span>
              <span class="hb-log-time tnum">${esc(timeTxt)}</span>
            </button>
          `;
        }
        const hTitle = _homeHumanTitle(item.title, item.body);
        const kLbl = _homeKindLabel(item.kind, "");
        const lead = item.agent
          ? `<strong>${esc(item.agent)}</strong> ${esc(hTitle)}`
          : `<strong>召回${esc(kLbl)}</strong> ${esc(hTitle)}`;
        return `
          <button
            type="button"
            class="hb-log-row"
            data-home-action="open-memory"
            data-id="${esc(item.memory_id || "")}"
            data-kind="${esc(item.target_type || "memory")}"
            data-title="${esc(hTitle)}"
            title="${esc(hTitle)}"
          >
            <span class="hb-log-text">${lead}</span>
            <span class="hb-log-time tnum">${esc(timeTxt)}</span>
          </button>
        `;
      }).join("")
    : `<div class="hb-rail-empty">${esc(emptyRecallsCopy)}</div>`;

  return `
    <div class="hb-rail-card" data-rail-card="status">
      <div class="hb-rail-sec">
        <div class="hb-rail-head">
          <span class="hb-rail-title">连接与状态</span>
          <span class="hb-status-tag ${esc(srcHealth.statusTagCls)}">
            <span class="hb-dot ${esc(srcHealth.statusDotCls)}"></span>
            ${esc(srcHealth.statusLabel)}
          </span>
        </div>

        <div class="hb-kv-row">
          <span class="hb-kv-lbl tnum">活跃来源 (${fmtNum(topo.activeSourceCount)})</span>
          <div class="hb-kv-chips">${srcChipsHtml}</div>
        </div>

        <div class="hb-kv-row">
          <span class="hb-kv-lbl">已连接 Agent</span>
          <div class="hb-kv-chips">${agentChips.join("")}</div>
        </div>

        <div class="hb-rail-foot-row ${topo.localPaused ? "" : "is-clean"}">
          ${topo.localPaused ? `<span class="hb-rail-meta is-paused">Agent 注入已暂停</span>` : ""}
          <button type="button" class="md-btn md-btn--outlined md-btn--compact hb-connect-cta" data-home-action="chub-open-agents" data-chub-tab="local">+ 连接 Agent</button>
        </div>
      </div>

      <div class="hb-rail-sec hb-rail-sec--actions">
        <div class="hb-rail-head">
          <span class="hb-rail-title">待处理与快捷入口</span>
        </div>
        <div class="hb-action-list">${actionRowsHtml}</div>
      </div>
    </div>

    <div class="hb-rail-card" data-rail-card="recall">
      <div class="hb-rail-sec">
        <div class="hb-rail-head">
          <span class="hb-rail-title">${usageAvailable ? "AI 召回看板" : "生效中的记忆"}</span>
          ${weekBadgeHtml}
        </div>
        <div class="hb-kpi-row">
          <div class="hb-kpi-main">
            <div class="hb-kpi-val">
              <span class="hb-kpi-num tnum">${fmtNum(usageAvailable ? totalRecalls : activeMemories)}</span>
              <span class="hb-kpi-unit">${usageAvailable ? "次" : "条"}</span>
            </div>
            <div class="hb-kpi-sub tnum">${usageAvailable ? fmtNum(activeMemories) + " 条生效 · " : ""}连续 ${fmtNum(streakDays)} 天</div>
          </div>
          <div class="hb-rhythm-grid" role="img" aria-label="近 7 日活跃节律">${rhythmColsHtml}</div>
        </div>
      </div>

      <div class="hb-rail-sec hb-rail-sec--recalls">
        <div class="hb-rail-head">
          <span class="hb-rail-title">最近 Agent 调用</span>
          <button type="button" class="hb-rail-link" data-home-action="open-all-memories">全景 →</button>
        </div>
        <div class="hb-log-list">${recallsHtml}</div>
      </div>
    </div>
  `;
}

function renderTodayRailSlot() {
  const host = document.getElementById("hb-rail-host");
  if (!host) return;
  host.innerHTML = renderTodayRailHtml();
}

async function confirmHomeRow(rowKey) {
  const rows = _collectHomeRecentRows();
  const row = rows.find((r) => r.rowKey === rowKey);
  if (!row || TODAY_PULSE_STATE.busyRowKey) return;
  const ackId = row.diffId || row.memoryId;
  if (!ackId) return;

  const prevThrough = Number(FEED_DIFF_STATE.acknowledgedThroughMs || 0);
  const prevIds = Array.isArray(FEED_DIFF_STATE.acknowledgedIds) ? FEED_DIFF_STATE.acknowledgedIds.slice() : [];

  TODAY_PULSE_STATE.busyRowKey = rowKey;
  TODAY_PULSE_STATE.openMenuKey = "";
  renderTodayFeedSlot();
  try {
    const data = await _todayFetchJson("/api/v1/feed/memory-diffs/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: [ackId] }),
    });
    TODAY_PULSE_STATE.lastAckUndo = {
      previous_through_ms: typeof data.previous_through_ms === "number" ? data.previous_through_ms : prevThrough,
      previous_ids: Array.isArray(data.previous_ids) ? data.previous_ids : prevIds,
    };
    if (Array.isArray(data.acknowledged_ids)) {
      FEED_DIFF_STATE.acknowledgedIds = data.acknowledged_ids.map(String);
    } else if (!FEED_DIFF_STATE.acknowledgedIds.includes(ackId)) {
      FEED_DIFF_STATE.acknowledgedIds = [...FEED_DIFF_STATE.acknowledgedIds, ackId];
    }
    if (TODAY_PULSE_STATE.justRememberedIds instanceof Set) {
      TODAY_PULSE_STATE.justRememberedIds.delete(row.memoryId);
    }
    if (!TODAY_PULSE_STATE.filterUserChosen) {
      TODAY_PULSE_STATE.filterUserChosen = true;
      TODAY_PULSE_STATE.filter = "pending";
    }
    showToast("已确认", { actionLabel: "撤销", onAction: () => undoAckHomeDiffs() });
    await loadFeedMemoryDiffs(true);
  } catch (err) {
    showToast("操作失败：" + String((err && err.message) || err));
  } finally {
    TODAY_PULSE_STATE.busyRowKey = "";
    renderTodayTopbarSlots();
    renderTodayFeedSlot();
  }
}

async function ackAllHomeDiffs() {
  if (TODAY_PULSE_STATE.ackingAll) return;
  const { unreadRows } = _collectHomeFeedState();
  const maxTs = Math.max(unreadRows.reduce((m, r) => Math.max(m, Number(r.tsMs || 0)), 0), Date.now());
  const prevThrough = Number(FEED_DIFF_STATE.acknowledgedThroughMs || 0);
  const prevIds = Array.isArray(FEED_DIFF_STATE.acknowledgedIds) ? FEED_DIFF_STATE.acknowledgedIds.slice() : [];

  TODAY_PULSE_STATE.ackingAll = true;
  TODAY_PULSE_STATE.openMenuKey = "";
  renderTodayTopbarSlots();
  renderTodayFeedSlot();
  try {
    const data = await _todayFetchJson("/api/v1/feed/memory-diffs/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ through_ms: maxTs }),
    });
    TODAY_PULSE_STATE.lastAckUndo = {
      previous_through_ms: typeof data.previous_through_ms === "number" ? data.previous_through_ms : prevThrough,
      previous_ids: Array.isArray(data.previous_ids) ? data.previous_ids : prevIds,
    };
    FEED_DIFF_STATE.acknowledgedThroughMs = typeof data.acknowledged_through_ms === "number" ? data.acknowledged_through_ms : maxTs;
    if (Array.isArray(data.acknowledged_ids)) {
      FEED_DIFF_STATE.acknowledgedIds = data.acknowledged_ids.map(String);
    }
    if (TODAY_PULSE_STATE.justRememberedIds instanceof Set) {
      TODAY_PULSE_STATE.justRememberedIds.clear();
    }
    TODAY_PULSE_STATE.filterUserChosen = true;
    TODAY_PULSE_STATE.filter = "pending";
    TODAY_PULSE_STATE.editingRowKey = "";
    TODAY_PULSE_STATE.editDraft = "";
    showToast("近期新记忆都已确认", { actionLabel: "撤销", onAction: () => undoAckHomeDiffs() });
    await loadFeedMemoryDiffs(true);
  } catch (err) {
    showToast("操作失败：" + String((err && err.message) || err));
  } finally {
    TODAY_PULSE_STATE.ackingAll = false;
    renderTodayTopbarSlots();
    renderTodayFeedSlot();
  }
}

async function undoAckHomeDiffs() {
  const undo = TODAY_PULSE_STATE.lastAckUndo;
  if (!undo || TODAY_PULSE_STATE.ackingAll) return;
  TODAY_PULSE_STATE.ackingAll = true;
  renderTodayTopbarSlots();
  renderTodayFeedSlot();
  try {
    const data = await _todayFetchJson("/api/v1/feed/memory-diffs/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        reset: true,
        previous_through_ms: Number(undo.previous_through_ms || 0),
        previous_ids: Array.isArray(undo.previous_ids) ? undo.previous_ids : [],
      }),
    });
    FEED_DIFF_STATE.acknowledgedThroughMs = typeof data.acknowledged_through_ms === "number"
      ? data.acknowledged_through_ms
      : Number(undo.previous_through_ms || 0);
    FEED_DIFF_STATE.acknowledgedIds = Array.isArray(data.acknowledged_ids)
      ? data.acknowledged_ids.map(String)
      : (Array.isArray(undo.previous_ids) ? undo.previous_ids.slice() : []);
    TODAY_PULSE_STATE.lastAckUndo = null;
    showToast("已撤销，恢复待确认列表");
    await loadFeedMemoryDiffs(true);
  } catch (err) {
    showToast("撤销失败：" + String((err && err.message) || err));
  } finally {
    TODAY_PULSE_STATE.ackingAll = false;
    renderTodayTopbarSlots();
    renderTodayFeedSlot();
  }
}

async function submitHomeRowAnnotation(rowKey) {
  const rows = _collectHomeRecentRows();
  const row = rows.find((r) => r.rowKey === rowKey);
  if (!row || TODAY_PULSE_STATE.busyRowKey) return;
  const tabEl = document.getElementById("tab-memory-review");
  const editInputs = tabEl ? Array.from(tabEl.querySelectorAll("[data-home-edit-key]")) : [];
  const inputEl = editInputs.find((n) => n.getAttribute("data-home-edit-key") === rowKey) || null;
  const note = String(inputEl ? inputEl.value : TODAY_PULSE_STATE.editDraft).trim();
  if (!note) {
    showToast("请输入补充或纠正内容");
    if (inputEl) inputEl.focus();
    return;
  }
  TODAY_PULSE_STATE.busyRowKey = rowKey;
  renderTodayFeedSlot();
  try {
    if (row.source === "diff") {
      await _todayFetchJson(`/api/v1/feed/memory-diffs/${encodeURIComponent(row.diffId)}/annotate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ annotation: note }),
      });
    } else {
      const payload = {
        artifact_type: row.artifactType || "memory",
        target_id: row.memoryId,
        expected_sha256: TODAY_PULSE_STATE.editingRowKey === rowKey
          ? (TODAY_PULSE_STATE.editingSha256 || row.sha256) : row.sha256,
        append_note: true,
        note,
        trust_level: "user_direct",
        needs_review: false,
      };
      if (row.revision != null && Number.isFinite(Number(row.revision)) && Number(row.revision) >= 1) {
        payload.expected_revision = Number(row.revision);
      }
      try {
        await _todayFetchJson("/api/timeline/memory/annotate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      } catch (err) {
        if (err && err.status === 409) {
          TODAY_PULSE_STATE.editingRowKey = rowKey;
          TODAY_PULSE_STATE.editDraft = note;
          await Promise.all([loadFeedMemoryDiffs(true), loadTodayPulse(true)]);
          const refreshedRows = _collectHomeRecentRows();
          const stillPresent = refreshedRows.find((r) => r.rowKey === rowKey);
          TODAY_PULSE_STATE.editingSha256 = (stillPresent && stillPresent.sha256) || "";
          if (!stillPresent) {
            TODAY_PULSE_STATE.editingRowKey = "";
            showToast("原条目已被新版取代或移除，请在新版本上重新补充批注");
          } else {
            showToast(String(err.detail || "这条记忆刚被更新，已为你刷新最新正文并保留批注草稿，请确认后再保存"));
          }
          return;
        }
        throw err;
      }
    }
    TODAY_PULSE_STATE.editingRowKey = "";
    TODAY_PULSE_STATE.editDraft = "";
    showToast("已保存批注");
    await Promise.all([loadFeedMemoryDiffs(true), loadTodayPulse(true)]);
  } catch (err) {
    showToast("保存失败：" + String(err.message || err));
  } finally {
    TODAY_PULSE_STATE.busyRowKey = "";
    renderTodayTopbarSlots();
    renderTodayFeedSlot();
  }
}

async function restoreForgottenHomeRow(memoryId, artifactType, diffId, archivedSha256) {
  if (!memoryId && !diffId) return;
  try {
    const payload = {
      artifact_type: artifactType || "memory",
      target_id: memoryId || "",
      expected_sha256: archivedSha256,
    };
    if (diffId) payload.diff_id = String(diffId);
    await _todayFetchJson("/api/timeline/memory/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    showToast("已撤销，恢复生效");
    await Promise.all([
      loadFeedMemoryDiffs(true),
      loadTodayPulse(true),
      typeof loadMemoryLibrary === "function" ? loadMemoryLibrary({ silent: true }) : Promise.resolve(),
    ]);
    if (typeof renderTodayTopbarSlots === "function") renderTodayTopbarSlots();
    if (typeof renderTodayFeedSlot === "function") renderTodayFeedSlot();
    if (typeof renderTodayRailSlot === "function") renderTodayRailSlot();
    if (typeof renderSidebar === "function") renderSidebar();
  } catch (err) {
    showToast("恢复失败：" + String((err && err.message) || err));
  }
}

async function forgetHomeRow(rowKey) {
  const rows = _collectHomeRecentRows();
  const row = rows.find((r) => r.rowKey === rowKey);
  if (!row || TODAY_PULSE_STATE.busyRowKey) return;
  TODAY_PULSE_STATE.busyRowKey = rowKey;
  TODAY_PULSE_STATE.openMenuKey = "";
  renderTodayFeedSlot();
  try {
    let archivedSha256;
    let canUndo = true;
    if (row.source === "diff") {
      const data = await _todayFetchJson(`/api/v1/feed/memory-diffs/${encodeURIComponent(row.diffId)}/revert`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      archivedSha256 = data.sha256;
      canUndo = data.action_taken !== "already_reverted";
    } else {
      const data = await _todayFetchJson("/api/timeline/memory/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          artifact_type: row.artifactType || "memory",
          target_id: row.memoryId,
          expected_sha256: row.sha256,
          verdict: "noise",
          note: "",
          apply_action: true,
        }),
      });
      archivedSha256 = data.sha256;
    }
    if (TODAY_PULSE_STATE.editingRowKey === rowKey) {
      TODAY_PULSE_STATE.editingRowKey = "";
      TODAY_PULSE_STATE.editDraft = "";
    }
    if (row.memoryId && STATE.timeline && Array.isArray(STATE.timeline.items)) {
      STATE.timeline.items = STATE.timeline.items.filter((it) => !it || String(it.id || "") !== row.memoryId);
    }
    if (row.memoryId && TODAY_PULSE_STATE.justRememberedIds instanceof Set) {
      TODAY_PULSE_STATE.justRememberedIds.delete(row.memoryId);
    }
    const toastMsg = row.source === "diff" ? "已忘掉" : "已归档";
    const diffIdForRestore = row.source === "diff" ? (row.diffId || "") : "";
    if (row.memoryId && canUndo) {
      showToast(toastMsg, {
        actionLabel: "撤销",
        onAction: () => restoreForgottenHomeRow(row.memoryId, row.artifactType, diffIdForRestore, archivedSha256),
      });
    } else {
      showToast(toastMsg);
    }
    await Promise.all([
      loadFeedMemoryDiffs(true),
      loadTodayPulse(true),
      typeof loadMemoryLibrary === "function" ? loadMemoryLibrary({ silent: true }) : Promise.resolve(),
    ]);
    if (typeof renderSidebar === "function") renderSidebar();
  } catch (err) {
    showToast("操作失败：" + String(err.message || err));
  } finally {
    TODAY_PULSE_STATE.busyRowKey = "";
    renderTodayTopbarSlots();
    renderTodayFeedSlot();
    renderTodayRailSlot();
  }
}

// ==================== Context ↔ Agent Connect Hub Shared State & Today Topology Strip (REC-213) ====================
const CONNECT_HUB_STATE = {
  loaded: false,
  loading: false,
  pendingForce: false,
  reqSeq: 0,
  overview: null,
  tab: "local",
  installingAll: false,
  remoteBusy: false,
  tunnelMode: "cloudflared",
  tunnelModeDirty: false,
  customPublicUrl: "",
  customTokenLabel: "",
  customTokenScopes: {
    "memories:read": true,
    "knowledge:read": true,
    "memories:write": false,
  },
  mintingPresetId: "",
  revokingGrantId: "",
  lastMintedToken: null,
  testProfile: "",
  testRequest: null,
  briefTarget: "generic_cloud",
  briefPreset: "compact",
  briefProject: null,
  briefLoading: false,
  briefResult: null,
};

async function loadConnectOverview(force) {
  if (typeof fetch !== "function") return CONNECT_HUB_STATE.overview;
  if (CONNECT_HUB_STATE.loading) {
    if (force) CONNECT_HUB_STATE.pendingForce = true;
    return CONNECT_HUB_STATE.overview;
  }
  if (CONNECT_HUB_STATE.loaded && !force) return CONNECT_HUB_STATE.overview;
  CONNECT_HUB_STATE.loading = true;
  CONNECT_HUB_STATE.pendingForce = false;
  const seq = ++CONNECT_HUB_STATE.reqSeq;
  try {
    const data = await _todayFetchJson("/api/v1/connect/overview");
    if (seq !== CONNECT_HUB_STATE.reqSeq) return CONNECT_HUB_STATE.overview;
    if (data && data.ok !== false && (data.ok === true || data.sources || data.local || data.remote)) {
      CONNECT_HUB_STATE.overviewError = false;
      CONNECT_HUB_STATE.overview = data;
      CONNECT_HUB_STATE.loaded = true;
      const rem = data.remote || null;
      if (rem && !CONNECT_HUB_STATE.tunnelModeDirty) {
        if (rem.tunnel_mode && ["cloudflared", "tailscale", "custom", "none"].includes(rem.tunnel_mode)) {
          CONNECT_HUB_STATE.tunnelMode = rem.tunnel_mode;
        } else if (rem.cloudflared_available) {
          CONNECT_HUB_STATE.tunnelMode = "cloudflared";
        } else if (rem.tailscale_available) {
          CONNECT_HUB_STATE.tunnelMode = "tailscale";
        } else {
          CONNECT_HUB_STATE.tunnelMode = "none";
        }
        if (rem.tunnel_mode === "custom" && rem.public_url && !CONNECT_HUB_STATE.customPublicUrl) {
          CONNECT_HUB_STATE.customPublicUrl = String(rem.public_url);
        }
      }
      renderTodayRailSlot();
      renderTodayFeedSlot();
      if (data.local && data.local.paused && typeof STATE !== "undefined" && STATE.tab === "today" && document.getElementById("quickStartCard")) {
        renderToday();
      }
      if (typeof STATE !== "undefined" && STATE.tab === "agents" && typeof renderAgents === "function") {
        renderAgents();
      }
    } else {
      CONNECT_HUB_STATE.overviewError = true;
    }
  } catch (_) {
    if (seq === CONNECT_HUB_STATE.reqSeq) CONNECT_HUB_STATE.overviewError = true;
  } finally {
    if (seq === CONNECT_HUB_STATE.reqSeq) {
      CONNECT_HUB_STATE.loading = false;
      if ((CONNECT_HUB_STATE.overviewError || typeof CONNECT_HUB_STATE.overview?.remote?.running !== "boolean") &&
          typeof STATE !== "undefined" && STATE.tab === "agents" && typeof renderAgents === "function") renderAgents();
      if (CONNECT_HUB_STATE.pendingForce) {
        CONNECT_HUB_STATE.pendingForce = false;
        loadConnectOverview(true);
      }
    }
  }
  return CONNECT_HUB_STATE.overview;
}

function _resolveConnectTopologyModel() {
  const ov = CONNECT_HUB_STATE.overview;
  const ovSources = (ov && ov.sources && typeof ov.sources === "object") ? ov.sources : null;
  const ovLocal = (ov && ov.local && typeof ov.local === "object") ? ov.local : null;
  const ovRemote = (ov && ov.remote && typeof ov.remote === "object") ? ov.remote : null;

  let sourceItems = [];
  if (ovSources && Array.isArray(ovSources.items) && ovSources.items.length) {
    sourceItems = ovSources.items.map((it) => {
      const id = String(it.id || "");
      const rawLbl = String(it.label || "").trim();
      const rawFallback = id.replace(/_/g, " ").replace(/\./g, " · ");
      const needsHumanize = !rawLbl || rawLbl === id || rawLbl === rawFallback;
      const lbl = needsHumanize && id ? _homeSourceLabel(id, id === "notes.manual") : (rawLbl || id);
      return {
        id,
        label: String(lbl || id),
        active: Boolean(it.active),
        count: Number(it.count || 0),
      };
    }).filter((it) => it.id && it.label);
  } else {
    const chList = ((typeof STATE !== "undefined" && STATE.channels && Array.isArray(STATE.channels.channels))
      ? STATE.channels.channels
      : []);
    chList
      .filter((c) => c && c.category !== "reserved" && c.category !== "planned" && c.source !== "vault")
      .forEach((c) => {
        const cnt = Number((c.counts && c.counts.total) || 0);
        const srcId = String(c.source || "");
        const disp = typeof channelDisplayName === "function" ? channelDisplayName(c) : (c.label || srcId);
        const lbl = (!disp || disp === srcId) && srcId ? _homeSourceLabel(srcId, false) : disp;
        sourceItems.push({
          id: srcId,
          label: String(lbl || srcId),
          active: cnt > 0,
          count: cnt,
        });
      });
    const knSt = (typeof KN_STATE !== "undefined" && KN_STATE && KN_STATE.status) ? KN_STATE.status : null;
    const knVault = knSt && knSt.vault;
    if (knVault && knVault.configured) {
      sourceItems.push({
        id: "knowledge",
        label: "知识库",
        active: true,
        count: Number(knVault.page_count || 0),
      });
    }
  }

  const activeItems = sourceItems.filter((it) => it.active);
  const pulseSourcesCnt = Number(
    (TODAY_PULSE_STATE.data && TODAY_PULSE_STATE.data.rhythm && TODAY_PULSE_STATE.data.rhythm.active_sources_count) || 0,
  );
  const activeSourceCount = (ovSources && typeof ovSources.active_count === "number")
    ? Number(ovSources.active_count)
    : (activeItems.length || pulseSourcesCnt);

  const orderedPills = (activeItems.length ? activeItems : sourceItems).slice(0, 4);

  let connectedNames = [];
  if (ovLocal && Array.isArray(ovLocal.connected_names) && ovLocal.connected_names.length) {
    connectedNames = ovLocal.connected_names.map((n) => String(n || "").trim()).filter(Boolean);
  } else {
    const agClients = (ovLocal && Array.isArray(ovLocal.clients))
      ? ovLocal.clients
      : ((typeof STATE !== "undefined" && STATE.agents && Array.isArray(STATE.agents.clients)) ? STATE.agents.clients : []);
    connectedNames = agClients
      .filter((c) => c && c.connected)
      .map((c) => String(c.name || c.id || "").trim())
      .filter(Boolean);
  }

  const localConnectedCount = (ovLocal && typeof ovLocal.connected_count === "number")
    ? Number(ovLocal.connected_count)
    : Number((typeof STATE !== "undefined" && STATE.agents && STATE.agents.connected_count) || connectedNames.length || 0);
  const localPaused = Boolean(
    (ovLocal && ovLocal.paused)
    || (typeof STATE !== "undefined" && STATE.agents && STATE.agents.paused),
  );

  const remoteRunning = Boolean(ovRemote && ovRemote.running);
  const remoteActiveGrants = Number((ovRemote && ovRemote.active_grants_count) || 0);

  return {
    activeSourceCount,
    sourcePills: orderedPills,
    localConnectedCount,
    localPaused,
    connectedNames,
    remoteRunning,
    remoteActiveGrants,
  };
}

// The home page projects two existing, permission-checked reads. No scan,
// handoff or memory mutation runs when the owner views or refreshes it.
let dayRead = null;
let dayPlan = null;
let dayRefresh = null;

function stopDayPlan() {
  clearTimeout(dayRefresh);
  dayRefresh = null;
  dayRead?.abort();
  dayRead = dayPlan = null;
  document.getElementById("hb-day-plan")?.replaceChildren();
}

function renderDayPlan() {
  const plan = dayPlan;
  const scope = STATE.project || "";
  if (!plan || plan.scope !== scope) return '<p role="status">正在核对日程和事项…</p>';
  const { brief, tasks } = plan;
  const parts = [];
  const nav = (act, label) => `<button type="button" class="md-btn md-btn--text md-btn--compact" data-home-action="${act}">${label}</button>`;
  const section = (title, rows, note, link = "") => {
    const body = rows.map(row => `<button type="button" class="day-row" data-home-action="day-open" data-index="${plan.rows.indexOf(row)}">
        <span>${esc(row.label)}</span><strong>${esc(row.title)}</strong>
      </button>`).join("");
    parts.push(`<section class="day-section"><header><h2>${title}</h2>${link}</header>${body}
      ${note ? `<p>${esc(note)}</p>` : ""}</section>`);
  };
  const agenda = plan.rows.filter(r => r.group === "agenda");
  const todo = plan.rows.filter(r => r.group === "task");
  const readings = plan.rows.filter(r => r.group === "reading");
  const earlier = plan.rows.filter(r => r.group === "review");
  const unavailable = !brief?.available;
  const first = agenda[0];
  const lead = first ? "接下来" : todo.length ? "可以接着做" : "今天的安排";
  parts.push(`<div class="day-head"><strong>${lead}</strong>
    <span>${esc(scope || "全部项目")} · ${esc(new Date(plan.at).toLocaleTimeString("zh-CN",{hour:"2-digit", minute:"2-digit",hour12:false}))} 更新</span>
    ${nav("day-refresh", "刷新")}</div>`);
  const agendaNote = unavailable ? "暂时无法读取日程，请重试。" :
    brief.paused ? "上下文已暂停，日程暂不可见。" :
    brief.truncated ? "仅展示部分记录，约时间前请核对日历。" :
    !agenda.length ? "简报中未找到日程，请以原日历为准。" : "";
  section("未来 24 小时", agenda, agendaNote, nav("day-brief", "简报"));
  const taskNote = !tasks?.available ? "暂时无法读取事项，请重试。" :
    tasks.paused ? "已暂停，清单暂不可见。" :
    !tasks.as_of_ms ? "还没有整理过事项，可到清单开始。" :
    tasks.more || tasks.gaps ? "清单还不完整，请到事项页核对。" :
    !todo.length ? "清单中未找到归属明确的本人待办。" : "";
  section("我来做", todo, taskNote, nav("day-tasks", "事项"));
  if (readings.length) section("继续阅读", readings, "", nav("day-knowledge", "知识"));
  if (earlier.length) section("值得回顾", earlier, "");
  return parts.join("");
}

async function loadDayPlan() {
  if (STATE.tab !== "today" || typeof window.readDayPlan !== "function") return;
  clearTimeout(dayRefresh);
  dayRefresh = null;
  dayRead?.abort();
  const ctrl = dayRead = new AbortController();
  const scope = STATE.project || "";
  const timeout = setTimeout(() => ctrl.abort(), 12000);
  // A timeout invalidates only the outstanding slots. A navigation or
  // newer request invalidates the entire response, including partial data.
  const result = await window.readDayPlan(scope, ctrl.signal).catch(() => ({ rows: [] }));
  clearTimeout(timeout);
  if (dayRead !== ctrl || STATE.tab !== "today" || scope !== (STATE.project || "")) return;
  dayPlan = { ...result, scope, at: Date.now() };
  const slot = document.getElementById("hb-day-plan");
  if (slot) {
    const html = renderDayPlan();
    if (typeof patchInnerHtmlPreservingState === "function") patchInnerHtmlPreservingState(slot, html);
    else slot.innerHTML = html;
  }
  const date = document.querySelector("#tab-today .hb-page-date");
  if (date) date.textContent = _homeShortDate();
  if (!document.hidden && document.hasFocus()) {
    dayRefresh = setTimeout(loadDayPlan, 120000);
  }
}

window.addEventListener("focus", () => {
  if (STATE.tab === "today" && !document.hidden && (!dayPlan || !dayRefresh || Date.now()-dayPlan.at > 15000)) loadDayPlan();
});
document.addEventListener("visibilitychange", () => {
  if (STATE.tab !== "today") return;
  if (document.hidden) stopDayPlan();
  else loadDayPlan();
});

function renderMemoryReview() {
  if (STATE.tab !== "memory-review") return;
  const el = document.getElementById("tab-memory-review");
  if (!el) return;
  const feed = _collectHomeFeedState();
  el.innerHTML = `<div class="hb-shell">
    <header class="hb-topbar">
      <div class="hb-topbar-l">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-home-action="open-all-memories">返回记忆</button>
        <h1 class="hb-page-title">记忆动态</h1>
        <div id="hb-topbar-seg-host">${renderTodayTopbarFiltersHtml(feed)}</div>
      </div>
      <div id="hb-header-ack-host">${renderTodayTopbarAckHtml(feed)}</div>
    </header>
    <section id="hb-feed-host" class="hb-feed-col" aria-label="近期记忆动态">${renderTodayFeedHtml()}</section>
  </div>`;
  _bindTodayActions(el);
}

function renderToday() {
  const restorePillFocus = document.activeElement?.matches(".hb-sched-pill");
  const el = document.getElementById("tab-today");
  if (!el) return;

  const html = `
    <div class="hb-shell">
      <header class="hb-topbar">
        <div class="hb-topbar-l">
          <h1 class="hb-page-title">今天</h1>
          <span class="hb-page-date">${esc(_homeShortDate())}</span>
        </div>
        <div class="hb-topbar-r">
          <div id="hb-header-sched-host">${renderDreamHeaderPillHtml()}</div>
        </div>
      </header>

      <div class="hb-grid">
        <section class="hb-feed-col" aria-label="今天的安排">
          ${renderQuickStartCard()}
          <div id="hb-day-plan">${renderDayPlan()}</div>
        </section>
        <aside id="hb-rail-host" class="hb-rail-col" aria-label="状态与召回看板">${renderTodayRailHtml()}</aside>
      </div>
    </div>
  `;

  if (typeof patchInnerHtmlPreservingState === "function") {
    patchInnerHtmlPreservingState(el, html);
  } else {
    el.innerHTML = html;
  }

  _bindTodayActions(el);
  bindDreamStatusEvents(el);
  if (restorePillFocus) el.querySelector(".hb-sched-pill")?.focus({ preventScroll: true });
  if (!TODAY_PULSE_STATE.loaded) {
    loadTodayPulse(false);
  }
  if (!DREAM_CTRL_STATE.loaded) {
    loadDreamControlStatus(false);
  }
  if (!currentDreamLifecycle()) {
    loadDreamLifecycle(false);
  }
  if (!FEED_DIFF_STATE.loaded) {
    loadFeedMemoryDiffs(false);
  }
  if (!CONNECT_HUB_STATE.loaded) {
    loadConnectOverview(false);
  }
  if (!CONTEXT_HEALTH_STATE.loaded) {
    loadContextHealth(false);
  }
  if (typeof loadKnowledgeStatusBadge === "function" && (!KN_STATE || !KN_STATE.status)) {
    loadKnowledgeStatusBadge();
  }
}

function _bindTodayActions(host) {
  if (!host || host.dataset.tlBound === "1") return;
  host.dataset.tlBound = "1";

  if (typeof document !== "undefined" && !document.__hbPopCloseBound) {
    document.__hbPopCloseBound = true;
    document.addEventListener("click", (ev) => {
      if (!TODAY_PULSE_STATE.openMenuKey) return;
      const t = ev.target;
      if (t instanceof Element && (t.closest("#tab-memory-review .pop-wrap") || !document.contains(t))) return;
      TODAY_PULSE_STATE.openMenuKey = "";
      renderTodayFeedSlot();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && TODAY_PULSE_STATE.openMenuKey) {
        TODAY_PULSE_STATE.openMenuKey = "";
        renderTodayFeedSlot();
      }
    });
  }

  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (t.hasAttribute("data-home-edit-key")) {
      TODAY_PULSE_STATE.editDraft = t.value;
    }
  });

  host.addEventListener("keydown", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (ev.isComposing || ev.keyCode === 229) return;
    if (t.hasAttribute("data-home-edit-key")) {
      const rk = t.getAttribute("data-home-edit-key") || "";
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        submitHomeRowAnnotation(rk);
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        TODAY_PULSE_STATE.editingRowKey = "";
        TODAY_PULSE_STATE.editDraft = "";
        renderTodayFeedSlot();
      }
    }
  });

  host.addEventListener("click", (ev) => {
    const homeBtn = ev.target instanceof Element ? ev.target.closest("[data-home-action]") : null;
    if (homeBtn && host.contains(homeBtn)) {
      const hAct = homeBtn.dataset.homeAction;
      if (hAct === "day-refresh") {
        loadDayPlan();
      } else if (hAct === "day-knowledge") {
        switchTab("knowledge");
      } else if (hAct === "day-open" || hAct === "day-tasks" || hAct === "day-brief") {
        const target = hAct === "day-open" ? dayPlan?.rows[Number(homeBtn.dataset.index)] :
          {group:hAct === "day-brief" ? "brief" : "tasks"};
        if (target && dayPlan) window.openDayEntry(target, dayPlan.scope);
      } else if (hAct === "set-filter") {
        const nextF = homeBtn.dataset.filter || "all";
        TODAY_PULSE_STATE.filter = nextF;
        TODAY_PULSE_STATE.filterUserChosen = true;
        TODAY_PULSE_STATE.feedLimit = 15;
        TODAY_PULSE_STATE.openMenuKey = "";
        renderTodayTopbarSlots();
        renderTodayFeedSlot();
      } else if (hAct === "show-more-feed") {
        TODAY_PULSE_STATE.feedLimit += 15;
        renderTodayFeedSlot();
      } else if (hAct === "open-all-memories") {
        switchTab("memory");
      } else if (hAct === "open-plugins") {
        switchTab("plugins");
      } else if (hAct === "open-tab") {
        const targetTab = homeBtn.dataset.tab || "plugins";
        switchTab(targetTab);
      } else if (hAct === "open-dream-settings") {
        openDreamSettings(false, '[data-home-action="open-dream-settings"]');
      } else if (hAct === "toggle-card-provenance") {
        toggleHomeCardProvenance(
          homeBtn.dataset.rowKey || "",
          homeBtn.dataset.id || "",
          homeBtn.dataset.kind || "memory",
        );
      } else if (hAct === "toggle-prov-all") {
        const rk = homeBtn.dataset.rowKey || "";
        if (rk) {
          const map = TODAY_PULSE_STATE.expandedProvAll || (TODAY_PULSE_STATE.expandedProvAll = {});
          map[rk] = !map[rk];
          renderTodayFeedSlot();
        }
      } else if (hAct === "toggle-prov-quote") {
        const qk = homeBtn.dataset.quoteKey || "";
        if (qk) {
          const map = TODAY_PULSE_STATE.expandedProvQuotes || (TODAY_PULSE_STATE.expandedProvQuotes = {});
          map[qk] = !map[qk];
          renderTodayFeedSlot();
        }
      } else if (hAct === "open-memory") {
        TODAY_PULSE_STATE.openMenuKey = "";
        const mid = homeBtn.dataset.id || "";
        const mkind = homeBtn.dataset.kind || "memory";
        const mtitle = homeBtn.dataset.title || "";
        const expandEvidence = homeBtn.dataset.expandEvidence === "1";
        if (mid && typeof navigateToMemoryItem === "function") {
          navigateToMemoryItem(mid, mkind, { expandEvidence });
        } else if (mid && typeof navigateToMemoryFocus === "function") {
          navigateToMemoryFocus(mid, mkind, mtitle);
        } else {
          switchTab("memory");
        }
      } else if (hAct === "confirm-row") {
        confirmHomeRow(homeBtn.dataset.rowKey || "");
      } else if (hAct === "ack-all-diffs") {
        ackAllHomeDiffs();
      } else if (hAct === "undo-ack-diffs") {
        undoAckHomeDiffs();
      } else if (hAct === "toggle-reviewed-peek") {
        TODAY_PULSE_STATE.showReviewedPeek = !TODAY_PULSE_STATE.showReviewedPeek;
        renderTodayFeedSlot();
      } else if (hAct === "toggle-card-menu") {
        ev.stopPropagation();
        const rk = homeBtn.dataset.rowKey || "";
        const willOpen = TODAY_PULSE_STATE.openMenuKey !== rk;
        TODAY_PULSE_STATE.openMenuKey = willOpen ? rk : "";
        let shouldDropup = false;
        if (willOpen && typeof homeBtn.getBoundingClientRect === "function" && typeof window !== "undefined") {
          const rect = homeBtn.getBoundingClientRect();
          const vh = window.innerHeight || document.documentElement.clientHeight || 900;
          shouldDropup = (rect.bottom + 185) > vh;
        }
        TODAY_PULSE_STATE.openMenuDropup = shouldDropup;
        renderTodayFeedSlot();
        if (willOpen && typeof requestAnimationFrame === "function") {
          requestAnimationFrame(() => {
            const pop = host.querySelector(".hb-fcard.has-menu-open .hb-card-pop");
            if (pop && typeof pop.getBoundingClientRect === "function") {
              const pRect = pop.getBoundingClientRect();
              const vh2 = window.innerHeight || document.documentElement.clientHeight || 900;
              if (!pop.classList.contains("is-dropup") && pRect.bottom > vh2 - 8) {
                pop.classList.add("is-dropup");
                TODAY_PULSE_STATE.openMenuDropup = true;
              }
            }
          });
        }
      } else if (hAct === "start-edit") {
        const rk = homeBtn.dataset.rowKey || "";
        const row = _collectHomeRecentRows().find((r) => r.rowKey === rk);
        TODAY_PULSE_STATE.openMenuKey = "";
        TODAY_PULSE_STATE.editingRowKey = rk;
        TODAY_PULSE_STATE.editingSha256 = (row && row.sha256) || "";
        TODAY_PULSE_STATE.editDraft = (row && row.note) || "";
        TODAY_PULSE_STATE.editPreviewMode = "edit";
        renderTodayFeedSlot();
        const inp = host.querySelector("[data-home-edit-key]");
        if (inp && typeof inp.focus === "function") inp.focus();
      } else if (hAct === "set-edit-mode") {
        TODAY_PULSE_STATE.editPreviewMode = homeBtn.dataset.mode === "preview" ? "preview" : "edit";
        renderTodayFeedSlot();
      } else if (hAct === "toggle-card-body") {
        const rk = homeBtn.dataset.rowKey || "";
        if (rk) {
          const map = TODAY_PULSE_STATE.expandedBodyKeys || (TODAY_PULSE_STATE.expandedBodyKeys = {});
          map[rk] = !map[rk];
          renderTodayFeedSlot();
        }
      } else if (hAct === "cancel-edit") {
        TODAY_PULSE_STATE.editingRowKey = "";
        TODAY_PULSE_STATE.editDraft = "";
        TODAY_PULSE_STATE.editPreviewMode = "edit";
        renderTodayFeedSlot();
      } else if (hAct === "save-edit") {
        TODAY_PULSE_STATE.editPreviewMode = "edit";
        submitHomeRowAnnotation(homeBtn.dataset.rowKey || "");
      } else if (hAct === "forget-row") {
        forgetHomeRow(homeBtn.dataset.rowKey || "");
      } else if (hAct === "chub-jump-source") {
        const srcId = homeBtn.dataset.sourceId || "";
        if (srcId === "knowledge" || srcId === "knowledge_vault") {
          switchTab("knowledge");
        } else if (srcId === "vault" || srcId === "vault_t1") {
          switchTab("vault");
        } else if (srcId === "__channels__" || !srcId) {
          switchTab("warehouse");
        } else {
          switchTab("warehouse");
          if (typeof openWarehouseConfig === "function") {
            setTimeout(() => { if (STATE.tab === "warehouse") openWarehouseConfig(srcId); }, 80);
          }
        }
      } else if (hAct === "chub-open-agents") {
        const targetTab = homeBtn.dataset.chubTab || "";
        if (targetTab && ["local", "remote", "portable", "skills"].includes(targetTab)) {
          CONNECT_HUB_STATE.tab = targetTab;
        }
        switchTab("agents");
      }
      return;
    }

    const btn = ev.target instanceof Element ? ev.target.closest("[data-tl-action]") : null;
    if (!btn || !host.contains(btn)) return;
    const act = btn.dataset.tlAction;
    if (act === "qs-install") {
      quickStartInstallAgent(btn.dataset.clientId || "", btn.dataset.clientName || "");
    } else if (act === "qs-report") {
      const errMsg = (STATE.agentsTest && STATE.agentsTest.handshake && STATE.agentsTest.handshake.error) || "未知错误";
      openFeedbackModal({ category: "bug", prefill: "新手引导 MCP 握手异常：" + errMsg });
    } else if (act === "qs-copy-prompt") {
      copyFirstLookup(btn);
    } else if (act === "lookup-language") {
      switchFirstLookupLanguage(btn);
    } else if (act === "qs-dismiss") {
      dismissQuickStart();
    } else if (act === "qs-open-channel") {
      switchTab("channels", btn.dataset.channel || "");
    } else if (act === "qs-open-market") {
      STATE.pluginsSub = "market";
      switchTab("plugins");
      if (typeof renderPlugins === "function") renderPlugins();
    } else if (act === "toggle-quick-form") {
      STATE.showQuickMemoryForm = !STATE.showQuickMemoryForm;
      renderToday();
    } else if (act === "close-quick-form") {
      STATE.showQuickMemoryForm = false;
      renderToday();
    } else if (act === "set-qm-type") {
      STATE.quickMemoryType = btn.dataset.type || "preference";
      renderToday();
    } else if (act === "create-quick-memory") {
      createQuickMemory();
    } else if (act === "set-range") {
      setTimelineRange(btn.dataset.range || "today");
    } else if (act === "set-kind") {
      setTimelineKind(btn.dataset.kind || "all");
    } else if (act === "toggle-dismissed") {
      toggleTimelineIncludeDismissed();
    } else if (act === "toggle-evergreen") {
      STATE.showEvergreenInToday = !STATE.showEvergreenInToday;
      renderToday();
    } else if (act === "toggle-card") {
      toggleTimelineCard(btn.dataset.id || "");
    } else if (act === "toggle-panel") {
      toggleCardPanel(btn.dataset.id || "", btn.dataset.panel || "");
    } else if (act === "select-fb") {
      selectFeedbackChoice(btn.dataset.id || "", btn.dataset.choice || "");
    } else if (act === "submit-fb") {
      const hasNote = Object.prototype.hasOwnProperty.call(btn.dataset, "note");
      submitTimelineFeedback(
        btn.dataset.id || "",
        btn.dataset.artifactType || "",
        btn.dataset.choice || "",
        hasNote ? btn.dataset.note : undefined,
        btn.dataset.jumpEdit === "1",
      );
    } else if (act === "save-edit") {
      saveCardAnnotation(btn.dataset.id || "", btn.dataset.artifactType || "");
    } else if (act === "promote-submit") {
      promoteEpisodeSubmit(btn.dataset.id || "");
    } else if (act === "restore-item") {
      restoreTimelineItem(btn.dataset.id || "", btn.dataset.artifactType || "");
    } else if (act === "open-channel") {
      switchTab("channels", btn.dataset.channel || "");
    }
  });
}

