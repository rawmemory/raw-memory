// ==================== Complete 4-Step First-Run Onboarding (Zero-Input Cold Start) ====================
const ONBOARDING_STATE = {
  loaded: false,
  open: false,
  step: 1, // 1..4
  completed: false,
  dismissed: false,
  shouldAutoShow: false,
  summary: {},
  nativePerms: null,
  nativeHost: false,
  nativeLaunchAtLogin: null,
  nativeLaunchAtLoginStatus: "",
  nativeLaunchAtLoginBusy: false,
  nativeLaunchAtLoginNote: "",
  syncingAiChat: false,
  installingClientId: "",
  showAllClients: false,
  returnStep: null, // 1..4 when temporarily jumped out to a subpage
  extractRunning: false,
  extractStatusText: "",
  extractPollTimer: null,
  extractPollInFlight: false,
  onboardingSessionSeq: 0,
  _prevFocusEl: null,
  agentImport: {
    loading: false,
    loaded: false,
    importing: false,
    data: null,
    selected: {},
    result: null,
    error: "",
  },
  previewMemories: [],
  telemetryChoice: null, // null | true | false
  telemetryPreviewJson: "",
  telemetryErrorPreviewJson: "",
  telemetryErrorPreviewIsSample: true,
  telemetryPreviewTab: "usage",
  telemetryShowPreview: false,
  telemetryEnvDisabled: false,
};

const _OB_TEST_PROMPT = "请先查一下 Raw Memory：你记得我目前的偏好和正在推进的项目吗？";

const _OB_STEPS_META = [
  { n: 1, label: "认识 Raw Memory" },
  { n: 2, label: "选数据来源" },
  { n: 3, label: "连上你的 AI" },
  { n: 4, label: "首批记忆就绪" },
];

const _OB_FALLBACK_PERMS = [
  { key: "calendars", permField: "calendar", shortTitle: "日历" },
  { key: "reminders", permField: "reminders", shortTitle: "提醒事项" },
  { key: "accessibility", permField: "accessibility", shortTitle: "辅助功能" },
  { key: "fullDiskAccess", permField: "fullDiskAccess", shortTitle: "完全磁盘访问" },
  { key: "screenRecording", permField: "screenRecording", shortTitle: "屏幕录制" },
];

function _obGetPermCatalogList() {
  if (
    typeof PERM_PRIMER_ORDER !== "undefined"
    && Array.isArray(PERM_PRIMER_ORDER)
    && typeof PERM_PRIMER_CATALOG !== "undefined"
    && PERM_PRIMER_CATALOG
  ) {
    return PERM_PRIMER_ORDER
      .map((k) => PERM_PRIMER_CATALOG[k])
      .filter(Boolean);
  }
  return _OB_FALLBACK_PERMS;
}

function _obGetEffectiveNativePerms() {
  if (ONBOARDING_STATE.nativePerms) return ONBOARDING_STATE.nativePerms;
  if (typeof STATE !== "undefined" && STATE && STATE.nativeStatus && STATE.nativeStatus.permissions) {
    return STATE.nativeStatus.permissions;
  }
  return null;
}

function _obRenderReturnBar() {
  const bar = document.getElementById("obReturnBar");
  if (!bar) return;
  if (bar.dataset.obRetBound !== "1") {
    bar.dataset.obRetBound = "1";
    bar.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-ob-return-action]") : null;
      if (!btn || !bar.contains(btn)) return;
      const act = btn.dataset.obReturnAction;
      if (act === "resume") {
        const step = Number(ONBOARDING_STATE.returnStep || 1);
        ONBOARDING_STATE.returnStep = null;
        _obRenderReturnBar();
        openOnboardingOverlay(step);
      } else if (act === "dismiss") {
        ONBOARDING_STATE.returnStep = null;
        _obRenderReturnBar();
      }
    });
  }
  const step = Number(ONBOARDING_STATE.returnStep || 0);
  if (!step || ONBOARDING_STATE.open) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }
  const meta = _OB_STEPS_META.find((s) => s.n === step);
  const stepLabel = meta ? meta.label : `第 ${step} 步`;
  bar.classList.remove("hidden");
  bar.innerHTML = `
    <div class="ob-return-inner">
      <div class="ob-return-copy">
        <span class="ob-return-dot" aria-hidden="true"></span>
        <span>配置完成后，随时可继续新手引导（当前停在第 ${step} 步 · ${esc(stepLabel)}）</span>
      </div>
      <div class="ob-return-acts">
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ob-return-action="resume">← 返回新手引导（第 ${step} 步）</button>
        <button type="button" class="ob-return-close" data-ob-return-action="dismiss" title="关闭提示条" aria-label="关闭返回提示">×</button>
      </div>
    </div>
  `;
}

function _obLeaveForSubpage(stepNum) {
  const clamped = Math.max(1, Math.min(4, Number(stepNum || ONBOARDING_STATE.step || 1)));
  ONBOARDING_STATE.returnStep = clamped;
  closeOnboardingOverlay(false);
  _obRenderReturnBar();
}

let _obStateReqSeq = 0;
let _obDiscoverSeq = 0;
let _obTelemetrySeq = 0;
let _obPreviewSeq = 0;
let _obExtractAbortCtrl = null;

async function _obFetchJson(url, opts) {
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

async function loadOnboardingState(force = false) {
  if (ONBOARDING_STATE.loaded && !force) return ONBOARDING_STATE;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return ONBOARDING_STATE;
  const seq = ++_obStateReqSeq;
  try {
    const data = await _obFetchJson("/api/v1/onboarding/state");
    if (seq !== _obStateReqSeq || !data || typeof data !== "object") return ONBOARDING_STATE;
    ONBOARDING_STATE.loaded = true;
    ONBOARDING_STATE.completed = Boolean(data.completed);
    ONBOARDING_STATE.dismissed = Boolean(data.dismissed);
    ONBOARDING_STATE.shouldAutoShow = Boolean(data.should_auto_show);
    ONBOARDING_STATE.summary = data.summary || {};
    if (!ONBOARDING_STATE.open && Number(data.current_step) >= 1 && Number(data.current_step) <= 4) {
      ONBOARDING_STATE.step = Number(data.current_step);
    }
  } catch (_) {}
  return ONBOARDING_STATE;
}

async function _persistOnboardingState(patch) {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  try {
    await _obFetchJson("/api/v1/onboarding/state", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
  } catch (_) {}
}

async function _refreshOnboardingNativePerms() {
  if (typeof hasNativeActionBridge !== "function" || !hasNativeActionBridge()) return;
  const prevLogin = ONBOARDING_STATE.nativeLaunchAtLogin;
  const prevStatus = ONBOARDING_STATE.nativeLaunchAtLoginStatus;
  try {
    const res = typeof refreshNativeHostStatus === "function"
      ? await refreshNativeHostStatus()
      : await callNativeAction("getStatus", {}, 3000);
    if (res && res.ok) {
      ONBOARDING_STATE.nativeHost = Boolean(res.nativeHost);
      if (typeof res.launchAtLogin === "boolean") {
        ONBOARDING_STATE.nativeLaunchAtLogin = res.launchAtLogin;
      }
      if (typeof res.launchAtLoginStatus === "string") {
        ONBOARDING_STATE.nativeLaunchAtLoginStatus = res.launchAtLoginStatus;
      }
      if (
        (typeof prevLogin === "boolean" && prevLogin !== ONBOARDING_STATE.nativeLaunchAtLogin)
        || (prevStatus && prevStatus !== ONBOARDING_STATE.nativeLaunchAtLoginStatus)
      ) {
        ONBOARDING_STATE.nativeLaunchAtLoginNote = "";
      }
      if (res.permissions) {
        ONBOARDING_STATE.nativePerms = res.permissions;
      }
      if (typeof STATE !== "undefined" && STATE) {
        STATE.nativeStatus = res;
      }
      if (ONBOARDING_STATE.open && (ONBOARDING_STATE.step === 2 || ONBOARDING_STATE.step === 4)) {
        renderOnboardingOverlay();
      }
    }
  } catch (_) {}
}

async function _obToggleLaunchAtLogin(enabled) {
  if (ONBOARDING_STATE.nativeLaunchAtLoginBusy) return;
  if (typeof setNativeLaunchAtLogin !== "function") return;
  ONBOARDING_STATE.nativeLaunchAtLoginBusy = true;
  renderOnboardingOverlay();
  try {
    const res = await setNativeLaunchAtLogin(Boolean(enabled));
    if (res && res.status === "busy") return;
    if (res && res.statusNote) {
      ONBOARDING_STATE.nativeLaunchAtLoginNote = String(res.statusNote);
      if (typeof showToast === "function") showToast(res.statusNote);
    } else if (res && res.ok) {
      const msg = res.launchAtLogin ? "已开启开机自动启动，重启后自动后台守护" : "已关闭开机自动启动";
      ONBOARDING_STATE.nativeLaunchAtLoginNote = msg;
      if (typeof showToast === "function") showToast(msg);
    } else if (res && !res.ok) {
      const msg = String(res.note || "切换开机自启失败，请稍后重试");
      ONBOARDING_STATE.nativeLaunchAtLoginNote = msg;
      if (typeof showToast === "function") showToast(msg);
    }
  } finally {
    ONBOARDING_STATE.nativeLaunchAtLoginBusy = false;
    if (ONBOARDING_STATE.open) renderOnboardingOverlay();
  }
}

async function _obDiscoverAgentMemories(force = false) {
  const ai = ONBOARDING_STATE.agentImport;
  if (ai.loading) return ai.data;
  if (ai.loaded && !force) return ai.data;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return ai.data;
  const seq = ++_obDiscoverSeq;
  ai.loading = true;
  ai.error = "";
  if (force) ai.result = null;
  if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) {
    renderOnboardingOverlay();
  }
  try {
    const data = await _obFetchJson("/api/v1/connect/agent-memories/discover");
    if (seq !== _obDiscoverSeq) return ai.data;
    if (!data || data.ok === false) {
      throw new Error((data && (data.detail || data.error)) || "扫描本机已有记忆失败");
    }
    const sources = Array.isArray(data.sources) ? data.sources : [];
    const sel = {};
    for (const s of sources) {
      if (s && s.source_key && Number(s.new_entry_count || 0) > 0) {
        sel[s.source_key] = true;
      }
    }
    ai.data = data;
    ai.selected = sel;
    ai.loaded = true;
  } catch (err) {
    if (seq !== _obDiscoverSeq) return ai.data;
    ai.error = String((err && (err.detail || err.message)) || err || "扫描失败");
    ai.loaded = true;
  } finally {
    if (seq === _obDiscoverSeq) {
      ai.loading = false;
      if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) {
        renderOnboardingOverlay();
      }
    }
  }
  return ai.data;
}

async function _obRefreshDiscoverDataSilently() {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const ai = ONBOARDING_STATE.agentImport;
  const seq = ++_obDiscoverSeq;
  try {
    const data = await _obFetchJson("/api/v1/connect/agent-memories/discover");
    if (seq !== _obDiscoverSeq || !data || data.ok === false) return;
    ai.data = data;
    ai.loaded = true;
    const sources = Array.isArray(data.sources) ? data.sources : [];
    const nextSel = {};
    for (const s of sources) {
      if (s && s.source_key && Number(s.new_entry_count || 0) > 0 && ai.selected && ai.selected[s.source_key]) {
        nextSel[s.source_key] = true;
      }
    }
    ai.selected = nextSel;
  } catch (_) {}
}

async function _obImportSelectedAgentMemories() {
  const ai = ONBOARDING_STATE.agentImport;
  if (!ai || ai.importing) return;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const keys = Object.entries(ai.selected || {})
    .filter(([, checked]) => Boolean(checked))
    .map(([k]) => k);
  if (!keys.length) {
    showToast("请先勾选至少一个要导入的记忆来源");
    return;
  }
  ai.importing = true;
  ai.error = "";
  renderOnboardingOverlay();
  try {
    const data = await _obFetchJson("/api/v1/connect/agent-memories/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ authorized: true, source_keys: keys }),
    });
    if (!data || data.ok === false) {
      throw new Error((data && (data.detail || data.error)) || "导入失败");
    }
    ai.result = data;
    const sum = data.summary || {};
    const added = Number(sum.added || 0);
    const skipped = Number(sum.skipped || 0);
    const conflict = Number(sum.conflict || 0);
    const failed = Number(sum.failed || 0);
    if (added > 0 || skipped > 0) {
      ai.selected = {};
    }
    const parts = [`新增 ${added} 条`];
    if (skipped > 0) parts.push(`跳过 ${skipped} 条`);
    if (conflict > 0) parts.push(`${conflict} 条待核对`);
    if (failed > 0) parts.push(`失败 ${failed} 条`);
    ONBOARDING_STATE.extractStatusText = `已导入其他 AI 记忆：${parts.join(" · ")}（原文件未被修改）`;
    await Promise.all([
      _obFetchLatestPreviewMemories(),
      loadOnboardingState(true),
      _obRefreshDiscoverDataSilently(),
    ]);
    if (typeof loadMemoryLibrary === "function") loadMemoryLibrary({ silent: true });
    if (typeof loadTodayPulse === "function") loadTodayPulse(true);
    if (typeof loadTimeline === "function") loadTimeline();
    const toastMsg = failed > 0
      ? `导入完成：新增 ${added} 条 · 失败 ${failed} 条`
      : (added > 0 ? `已导入 ${added} 条长期记忆` : "所选记忆已同步完成");
    showToast(toastMsg);
  } catch (err) {
    ai.error = String((err && (err.detail || err.message)) || err || "导入失败");
    showToast("导入失败：" + ai.error);
  } finally {
    ai.importing = false;
    renderOnboardingOverlay();
  }
}

async function initOnboardingOnBoot() {
  const st = await loadOnboardingState(true);
  if (st.shouldAutoShow) {
    openOnboardingOverlay(st.step || 1);
  }
}

async function openOnboardingOverlay(startStep) {
  if (!ONBOARDING_STATE.open && typeof document !== "undefined" && document.activeElement instanceof Element) {
    ONBOARDING_STATE._prevFocusEl = document.activeElement;
  }
  await loadOnboardingState(true);
  if (typeof loadSkillsLibrary === "function" && (!SKILLS_CENTER_STATE || !SKILLS_CENTER_STATE.loaded)) {
    loadSkillsLibrary(false);
  }
  if (typeof loadAgents === "function") {
    Promise.resolve(loadAgents()).then(() => {
      if (ONBOARDING_STATE.open) renderOnboardingOverlay();
    });
  }
  if (typeof startStep === "number" && startStep >= 1 && startStep <= 4) {
    ONBOARDING_STATE.step = startStep;
  } else if (ONBOARDING_STATE.completed) {
    ONBOARDING_STATE.step = 1;
  }
  if (typeof STATE !== "undefined" && STATE && STATE.cmdkOpen && typeof closeCmdK === "function") {
    closeCmdK();
  }
  ONBOARDING_STATE.onboardingSessionSeq += 1;
  ONBOARDING_STATE.returnStep = null;
  ONBOARDING_STATE.open = true;
  document.body.classList.toggle("has-ob-open", true);
  _obRenderReturnBar();
  _refreshOnboardingNativePerms();
  if (ONBOARDING_STATE.step >= 3 && !ONBOARDING_STATE.agentImport.loaded && !ONBOARDING_STATE.agentImport.loading) {
    _obDiscoverAgentMemories(false);
  }
  if (ONBOARDING_STATE.step === 4) {
    if (!ONBOARDING_STATE.telemetryPreviewJson) _obLoadTelemetryPreview();
    if (!ONBOARDING_STATE.previewMemories.length && Number((ONBOARDING_STATE.summary || {}).active_memories || 0) > 0) {
      _obFetchLatestPreviewMemories().then(() => {
        if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
      });
    }
  }
  renderOnboardingOverlay();
  const host = typeof document !== "undefined" ? document.getElementById("onboardingOverlay") : null;
  if (host && (!document.activeElement || !host.contains(document.activeElement))) {
    const firstFocusable = host.querySelector(
      'button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    );
    if (firstFocusable && typeof firstFocusable.focus === "function") {
      try { firstFocusable.focus(); } catch (_) {}
    }
  }
}

function closeOnboardingOverlay(markDismissed = false) {
  ONBOARDING_STATE.onboardingSessionSeq += 1;
  if (_obExtractAbortCtrl) {
    try { _obExtractAbortCtrl.abort(); } catch (_) {}
    _obExtractAbortCtrl = null;
  }
  if (ONBOARDING_STATE.extractPollTimer) {
    clearInterval(ONBOARDING_STATE.extractPollTimer);
    ONBOARDING_STATE.extractPollTimer = null;
  }
  ONBOARDING_STATE.extractPollInFlight = false;
  ONBOARDING_STATE.extractRunning = false;
  ONBOARDING_STATE.open = false;
  document.body.classList.toggle("has-ob-open", false);
  if (markDismissed) {
    ONBOARDING_STATE.returnStep = null;
    if (!ONBOARDING_STATE.completed) {
      ONBOARDING_STATE.dismissed = true;
      _persistOnboardingState({ dismissed: true, current_step: ONBOARDING_STATE.step });
    }
  }
  const host = document.getElementById("onboardingOverlay");
  if (host) host.classList.add("hidden");
  _obRenderReturnBar();
  const prevEl = ONBOARDING_STATE._prevFocusEl;
  ONBOARDING_STATE._prevFocusEl = null;
  if (prevEl && prevEl.isConnected && typeof prevEl.focus === "function") {
    try { prevEl.focus(); } catch (_) {}
  }
}

async function _obLoadTelemetryPreview() {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const seq = ++_obTelemetrySeq;
  try {
    const data = await _obFetchJson("/api/v1/telemetry/status?preview=1");
    if (seq !== _obTelemetrySeq) return;
    if (data && data.ok) {
      ONBOARDING_STATE.telemetryPreviewJson = String(data.preview_json || "");
      ONBOARDING_STATE.telemetryErrorPreviewJson = String(data.error_preview_json || "");
      ONBOARDING_STATE.telemetryErrorPreviewIsSample = data.error_preview_is_sample !== false;
      ONBOARDING_STATE.telemetryEnvDisabled = Boolean(data.env_disabled);
      if (data.decided && ONBOARDING_STATE.telemetryChoice === null) {
        ONBOARDING_STATE.telemetryChoice = Boolean(data.configured_enabled);
      }
      if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
    }
  } catch (_) {}
}

async function finishOnboardingFlow() {
  if (typeof ONBOARDING_STATE.telemetryChoice === "boolean" && (typeof fetchJsonChecked === "function" || typeof fetch === "function")) {
    const chosen = ONBOARDING_STATE.telemetryChoice;
    try {
      const d = await _obFetchJson("/api/v1/telemetry/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: chosen,
          usage_stats: chosen,
          auto_error_reports: chosen,
        }),
      });
      if (typeof STATE !== "undefined" && STATE && d && d.ok) {
        STATE.telemetry = d;
      }
    } catch (_) {}
  }
  ONBOARDING_STATE.completed = true;
  ONBOARDING_STATE.dismissed = false;
  ONBOARDING_STATE.returnStep = null;
  await _persistOnboardingState({ completed: true, dismissed: false, current_step: 4 });
  if (typeof dismissQuickStart === "function") {
    try { localStorage.setItem("rawmemory_quickstart_dismissed_v1", "1"); } catch (_) {}
  }
  closeOnboardingOverlay(false);
  if (typeof switchTab === "function") switchTab("today");
  if (typeof reloadAll === "function") reloadAll(false);
  showToast("欢迎使用 Raw Memory · 所有数据保存在本机，随时可在设置中重开引导");
}

function setOnboardingStep(nextStep) {
  const clamped = Math.max(1, Math.min(4, Number(nextStep || 1)));
  ONBOARDING_STATE.step = clamped;
  // Do not clobber implicit `completed: true` for existing users revisiting onboarding
  if (!ONBOARDING_STATE.completed) {
    _persistOnboardingState({ current_step: clamped });
  }
  if (clamped === 2 || clamped === 4) _refreshOnboardingNativePerms();
  if (clamped === 3 && typeof loadAgents === "function") {
    Promise.resolve(loadAgents()).then(() => {
      if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 3) renderOnboardingOverlay();
    });
  }
  if (clamped >= 3 && !ONBOARDING_STATE.agentImport.loaded && !ONBOARDING_STATE.agentImport.loading) {
    _obDiscoverAgentMemories(false);
  }
  if (clamped === 4 && typeof loadSkillsLibrary === "function" && (!SKILLS_CENTER_STATE || !SKILLS_CENTER_STATE.loaded)) {
    loadSkillsLibrary(false);
  }
  if (clamped === 4 && !ONBOARDING_STATE.telemetryPreviewJson) {
    _obLoadTelemetryPreview();
  }
  if (clamped === 4 && !ONBOARDING_STATE.previewMemories.length && Number((ONBOARDING_STATE.summary || {}).active_memories || 0) > 0) {
    _obFetchLatestPreviewMemories().then(() => {
      if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
    });
  }
  renderOnboardingOverlay();
}

async function _obSyncAiChatNow() {
  if (ONBOARDING_STATE.syncingAiChat) return;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  ONBOARDING_STATE.syncingAiChat = true;
  renderOnboardingOverlay();
  try {
    const data = await _obFetchJson("/api/channels/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ collector: "ai_chat", since_days: 14.0 }),
    });
    const created = Number((data && data.report && data.report.created) || 0);
    await loadOnboardingState(true);
    if (typeof loadChannels === "function") loadChannels();
    showToast(created > 0 ? `已扫描到 ${created} 条新增 AI 对话记录` : "本机 AI 对话记录已是最新");
  } catch (err) {
    showToast("同步失败：" + String((err && (err.detail || err.message)) || err));
  } finally {
    ONBOARDING_STATE.syncingAiChat = false;
    if (ONBOARDING_STATE.open) renderOnboardingOverlay();
  }
}

async function _obInstallAgent(clientId, clientName) {
  if (!clientId || ONBOARDING_STATE.installingClientId) return;
  ONBOARDING_STATE.installingClientId = clientId;
  renderOnboardingOverlay();
  try {
    if (typeof installAgentClient === "function") {
      await installAgentClient(clientId, clientName);
    }
    await loadOnboardingState(true);
    if (typeof loadSkillsLibrary === "function") loadSkillsLibrary(true);
  } finally {
    ONBOARDING_STATE.installingClientId = "";
    renderOnboardingOverlay();
  }
}

async function _obCopySkillById(skillId) {
  let list = (typeof SKILLS_CENTER_STATE !== "undefined" && SKILLS_CENTER_STATE.items) || [];
  if (!list.length && typeof loadSkillsLibrary === "function") {
    list = await loadSkillsLibrary(true);
  }
  const hit = list.find((x) => x && x.id === skillId) || list[0];
  if (!hit || !hit.raw_markdown) {
    showToast("规范内容尚未加载完成，请稍后再试");
    return;
  }
  if (typeof _skcCopyText === "function") {
    await _skcCopyText(hit.raw_markdown, `已复制 ${hit.id}/SKILL.md，可直接粘贴到任意 AI 工具`);
  }
}

async function _obRunFirstExtraction() {
  if (ONBOARDING_STATE.extractRunning) return;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const totalEvCnt = Number((ONBOARDING_STATE.summary || {}).total_events || 0);
  if (totalEvCnt <= 0) {
    showToast("当前本机还没有历史素材，直接进入工作台即可边聊边记");
    return;
  }
  const sessionSeq = ONBOARDING_STATE.onboardingSessionSeq;
  if (_obExtractAbortCtrl) {
    try { _obExtractAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _obExtractAbortCtrl = ctrl;
  ONBOARDING_STATE.extractRunning = true;
  ONBOARDING_STATE.extractStatusText = "正在从本机历史对话中自动提炼首批记忆…";
  renderOnboardingOverlay();
  try {
    await _obFetchJson("/api/v1/dream/run-now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: true, dry_run: false, goal: null }),
      ...(ctrl ? { signal: ctrl.signal } : {}),
    });
    if (_obExtractAbortCtrl === ctrl) _obExtractAbortCtrl = null;
    if (!ONBOARDING_STATE.open || ONBOARDING_STATE.onboardingSessionSeq !== sessionSeq) {
      ONBOARDING_STATE.extractRunning = false;
      return;
    }
    if (ONBOARDING_STATE.extractPollTimer) {
      clearInterval(ONBOARDING_STATE.extractPollTimer);
      ONBOARDING_STATE.extractPollTimer = null;
    }
    ONBOARDING_STATE.extractPollInFlight = false;
    let ticks = 0;
    ONBOARDING_STATE.extractPollTimer = setInterval(async () => {
      if (!ONBOARDING_STATE.open || ONBOARDING_STATE.onboardingSessionSeq !== sessionSeq) {
        if (ONBOARDING_STATE.extractPollTimer) {
          clearInterval(ONBOARDING_STATE.extractPollTimer);
          ONBOARDING_STATE.extractPollTimer = null;
        }
        ONBOARDING_STATE.extractPollInFlight = false;
        ONBOARDING_STATE.extractRunning = false;
        return;
      }
      if (typeof document !== "undefined" && document.hidden) return;
      if (ONBOARDING_STATE.extractPollInFlight) return;
      ONBOARDING_STATE.extractPollInFlight = true;
      ticks += 1;
      try {
        const stData = await _obFetchJson("/api/v1/dream/config");
        if (!ONBOARDING_STATE.open || ONBOARDING_STATE.onboardingSessionSeq !== sessionSeq) {
          if (ONBOARDING_STATE.extractPollTimer) {
            clearInterval(ONBOARDING_STATE.extractPollTimer);
            ONBOARDING_STATE.extractPollTimer = null;
          }
          ONBOARDING_STATE.extractRunning = false;
          return;
        }
        if (!stData.running_now || ticks >= 45) {
          if (ONBOARDING_STATE.extractPollTimer) {
            clearInterval(ONBOARDING_STATE.extractPollTimer);
            ONBOARDING_STATE.extractPollTimer = null;
          }
          ONBOARDING_STATE.extractRunning = false;
          const lr = stData.latest_run || {};
          if (lr.status === "succeeded") {
            const mAdd = Number(lr.memories_added || 0);
            const dAdd = Number(lr.decisions_added || 0);
            ONBOARDING_STATE.extractStatusText = (mAdd > 0 || dAdd > 0)
              ? `已完成首轮提炼 · 新增 ${mAdd} 条记忆 / ${dAdd} 条决策`
              : "本轮扫描完成，后续日常对话会自动为你持续沉淀记忆";
            await _obFetchLatestPreviewMemories();
            await loadOnboardingState(true);
          } else {
            ONBOARDING_STATE.extractStatusText = lr.error_message
              ? `暂未完成自动提炼：${lr.error_message}（你可以直接进入工作台，日常对话仍会自动沉淀记忆）`
              : "首轮扫描已结束，直接进入工作台即可开始使用";
          }
          if (ONBOARDING_STATE.open && ONBOARDING_STATE.onboardingSessionSeq === sessionSeq) {
            renderOnboardingOverlay();
          }
        }
      } catch (_) {
      } finally {
        ONBOARDING_STATE.extractPollInFlight = false;
      }
    }, 2500);
  } catch (err) {
    if (_obExtractAbortCtrl === ctrl) _obExtractAbortCtrl = null;
    ONBOARDING_STATE.extractRunning = false;
    if ((err && err.name === "AbortError") || !ONBOARDING_STATE.open || ONBOARDING_STATE.onboardingSessionSeq !== sessionSeq) {
      return;
    }
    ONBOARDING_STATE.extractStatusText = `暂未能启动提炼：${String((err && (err.detail || err.message)) || err)}（可直接进入工作台，之后随时重试）`;
    renderOnboardingOverlay();
  }
}

async function _obFetchLatestPreviewMemories() {
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const seq = ++_obPreviewSeq;
  try {
    const data = await _obFetchJson("/api/memory/atlas?limit=5");
    if (seq !== _obPreviewSeq) return;
    const mems = Array.isArray(data && data.memories) ? data.memories : [];
    ONBOARDING_STATE.previewMemories = mems.slice(0, 3);
  } catch (_) {}
}

function _bindOnboardingEvents(host) {
  const el = host || document.getElementById("onboardingOverlay");
  if (el && el.dataset.obBound !== "1") {
    el.dataset.obBound = "1";

    el.addEventListener("change", (ev) => {
      const t = ev.target;
      if (!(t instanceof HTMLInputElement)) return;
      const srcKey = t.dataset.obImpSource;
      if (srcKey) {
        ONBOARDING_STATE.agentImport.selected[srcKey] = Boolean(t.checked);
        renderOnboardingOverlay();
      }
    });

    el.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-ob-action]") : null;
      if (!btn || !el.contains(btn)) return;
      const act = btn.dataset.obAction;
      if (act === "skip") {
        closeOnboardingOverlay(true);
      } else if (act === "go-step") {
        setOnboardingStep(Number(btn.dataset.step || 1));
      } else if (act === "finish") {
        finishOnboardingFlow();
      } else if (act === "sync-ai-chat") {
        _obSyncAiChatNow();
      } else if (act === "jump-tab") {
        const tab = btn.dataset.tab || "today";
        const sub = btn.dataset.sub || "";
        const ch = btn.dataset.channel || undefined;
        _obLeaveForSubpage(ONBOARDING_STATE.step);
        if (tab === "agents" && sub && typeof _getChubState === "function") {
          _getChubState().tab = sub;
        }
        if (typeof switchTab === "function") switchTab(tab, ch);
        if (tab === "agents" && typeof renderAgents === "function") renderAgents();
      } else if (act === "open-permissions") {
        const permKey = btn.dataset.permKey || "";
        if (permKey && typeof openPermissionPrimer === "function") {
          openPermissionPrimer(permKey);
        } else if (typeof openPermissionCenterModal === "function") {
          openPermissionCenterModal();
        } else if (typeof openNativePermissionsWindow === "function") {
          openNativePermissionsWindow();
        }
      } else if (act === "install-agent") {
        _obInstallAgent(btn.dataset.clientId || "", btn.dataset.clientName || "");
      } else if (act === "toggle-all-clients") {
        ONBOARDING_STATE.showAllClients = !ONBOARDING_STATE.showAllClients;
        renderOnboardingOverlay();
      } else if (act === "copy-skill") {
        _obCopySkillById(btn.dataset.skillId || "raw-memory");
      } else if (act === "open-skills") {
        _obLeaveForSubpage(ONBOARDING_STATE.step);
        if (typeof openSkillsCenter === "function") openSkillsCenter(btn.dataset.skillId || "context-curator");
      } else if (act === "imp-select-all") {
        const sources = (ONBOARDING_STATE.agentImport.data && ONBOARDING_STATE.agentImport.data.sources) || [];
        const sel = {};
        for (const s of sources) {
          if (s && s.source_key) sel[s.source_key] = true;
        }
        ONBOARDING_STATE.agentImport.selected = sel;
        renderOnboardingOverlay();
      } else if (act === "imp-select-none") {
        ONBOARDING_STATE.agentImport.selected = {};
        renderOnboardingOverlay();
      } else if (act === "rescan-agent-memories") {
        _obDiscoverAgentMemories(true);
      } else if (act === "import-agent-memories") {
        _obImportSelectedAgentMemories();
      } else if (act === "rescan-step4") {
        Promise.all([loadOnboardingState(true), _obDiscoverAgentMemories(true)]).then(() => {
          if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
        });
      } else if (act === "run-first-extract") {
        _obRunFirstExtraction();
      } else if (act === "copy-test-prompt") {
        if (typeof _skcCopyText === "function") {
          _skcCopyText(_OB_TEST_PROMPT, "已复制测试句 · 直接粘贴到你连接的 AI 里试试看");
        }
      } else if (act === "set-telemetry-choice") {
        if (!ONBOARDING_STATE.telemetryEnvDisabled) {
          ONBOARDING_STATE.telemetryChoice = btn.dataset.choice === "yes";
          renderOnboardingOverlay();
        }
      } else if (act === "toggle-telemetry-preview") {
        ONBOARDING_STATE.telemetryShowPreview = !ONBOARDING_STATE.telemetryShowPreview;
        if (!ONBOARDING_STATE.telemetryPreviewJson) _obLoadTelemetryPreview();
        renderOnboardingOverlay();
      } else if (act === "set-telemetry-preview-tab") {
        ONBOARDING_STATE.telemetryPreviewTab = btn.dataset.tab === "error" ? "error" : "usage";
        renderOnboardingOverlay();
      } else if (act === "set-launch-at-login") {
        _obToggleLaunchAtLogin(btn.dataset.enabled === "1");
      }
    });
  }

  if (!document.__obKeyBound) {
    document.__obKeyBound = true;
    document.addEventListener("keydown", (ev) => {
      if (!ONBOARDING_STATE.open) return;
      if (ev.isComposing || ev.keyCode === 229) return;
      if (
        (typeof STATE !== "undefined" && (STATE.cmdkOpen || STATE.updateModalOpen))
        || (typeof FEEDBACK_UI !== "undefined" && FEEDBACK_UI && FEEDBACK_UI.open)
        || (typeof PERM_PRIMER_STATE !== "undefined" && PERM_PRIMER_STATE && PERM_PRIMER_STATE.open)
      ) {
        return;
      }
      const activeEl = document.activeElement;
      const tag = (activeEl && activeEl.tagName || "").toUpperCase();
      const inField = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(activeEl && activeEl.isContentEditable);
      if (ev.key === "Tab") {
        const modalEl = document.getElementById("onboardingOverlay");
        if (!modalEl || modalEl.classList.contains("hidden")) return;
        const focusables = Array.from(
          modalEl.querySelectorAll(
            'button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
          ),
        ).filter((node) => (
          node instanceof Element
          && !node.hasAttribute("hidden")
          && node.getAttribute("aria-hidden") !== "true"
          && !node.closest(".hidden")
        ));
        if (!focusables.length) {
          ev.preventDefault();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const inside = Boolean(activeEl && modalEl.contains(activeEl));
        if (ev.shiftKey) {
          if (!inside || activeEl === first) {
            ev.preventDefault();
            if (typeof last.focus === "function") last.focus();
          }
        } else if (!inside || activeEl === last) {
          ev.preventDefault();
          if (typeof first.focus === "function") first.focus();
        }
        return;
      }
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        closeOnboardingOverlay(true);
      } else if (ev.key === "Enter" && !ev.metaKey && !ev.ctrlKey && !ev.altKey && !ev.shiftKey && !inField && tag !== "BUTTON" && tag !== "A") {
        if (ONBOARDING_STATE.step < 4) {
          ev.preventDefault();
          ev.stopPropagation();
          setOnboardingStep(ONBOARDING_STATE.step + 1);
        }
      }
    });
    window.addEventListener("focus", () => {
      if (ONBOARDING_STATE.open && (ONBOARDING_STATE.step === 2 || ONBOARDING_STATE.step === 4)) {
        _refreshOnboardingNativePerms();
      }
    });
  }
}

function _obRenderStep2PermissionsHtml() {
  const perms = _obGetEffectiveNativePerms();
  const isNative = typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
  const list = _obGetPermCatalogList();
  const grantedCount = perms
    ? list.filter((m) => Boolean(perms[m.permField])).length
    : 0;

  const pillsHtml = list.map((m) => {
    const granted = Boolean(perms && perms[m.permField]);
    const label = m.shortTitle || m.title || m.key;
    const statusTxt = perms ? (granted ? "✓ 已开" : "未开") : "选配";
    return `
      <button type="button" class="ob-perm-pill ${granted ? "is-ok" : ""}" data-ob-action="open-permissions" data-perm-key="${esc(m.key)}">
        <span>${esc(label)}</span>
        <span class="ob-perm-st">${esc(statusTxt)}</span>
      </button>
    `;
  }).join("");

  return `
    <div class="ob-perm-bar" data-testid="onboarding-perm-bar">
      <div class="ob-perm-head">
        <div class="ob-perm-title">
          <strong>macOS 系统权限体检（共 ${list.length} 项 · 全部按需选配）</strong>
          ${perms
            ? `<span class="chip ${grantedCount === list.length ? "ok" : ""}">已开启 ${grantedCount} / ${list.length}</span>`
            : `<span class="ob-perm-hint">不开也能正常使用 AI 对话记忆</span>`}
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="open-permissions">${isNative ? "管理全部权限" : "查看权限说明"}</button>
      </div>
      <div class="ob-perm-pills">${pillsHtml}</div>
    </div>
  `;
}

function _obRenderStep4Html(sum, totalEvCnt) {
  const ai = ONBOARDING_STATE.agentImport;
  const impData = ai.data || null;
  const impSources = (impData && Array.isArray(impData.sources)) ? impData.sources : [];
  const impAgents = (impData && Array.isArray(impData.agents)) ? impData.agents : [];
  const impTotals = (impData && impData.totals) || {};
  const selectedKeys = Object.entries(ai.selected || {})
    .filter(([, checked]) => Boolean(checked))
    .map(([k]) => k);
  const selectedNewCount = impSources
    .filter((s) => s && ai.selected && ai.selected[s.source_key])
    .reduce((acc, s) => acc + Number(s.new_entry_count || 0), 0);
  const hasExternalSources = impSources.length > 0;
  const hasImportError = Boolean(ai.error && !hasExternalSources);
  const hasUnimportedExternal = Number(impTotals.new_entries || 0) > 0;
  const hasEvents = totalEvCnt > 0;
  const previews = ONBOARDING_STATE.previewMemories || [];
  const hasMemories = (Number(sum.active_memories || 0) > 0)
    || (Number(sum.active_decisions || 0) > 0)
    || (previews.length > 0)
    || Boolean(ai.result && Number((ai.result.summary || {}).added || 0) > 0);
  const isBlankEnvironment = !ai.loading && !hasImportError && !hasExternalSources && !hasEvents && !hasMemories;

  let mainFlowHtml = "";

  // Priority Path A: Existing Agent long-term memories discovered (REC-265)
  if (ai.loading && !hasEvents && !hasMemories) {
    mainFlowHtml = `
      <div class="ob-cold-card" data-testid="onboarding-step4-scanning">
        <div class="ob-cold-head">
          <strong>正在扫描本机已有 AI 长期记忆…</strong>
          <span class="chip">只读扫描</span>
        </div>
        <p class="ob-cold-desc">正在检查你电脑上其他 AI 助手已保存的偏好与项目记忆，不会修改原文件，也不会扫描原始私密聊天。</p>
      </div>
    `;
  } else if (hasExternalSources) {
    const agentPills = impAgents
      .filter((a) => Number(a.source_count || 0) > 0)
      .map((a) => `<span class="chip">${esc(a.agent_name)} · ${fmtNum(a.entry_count)} 条</span>`)
      .join("");
    const impSum = (ai.result && ai.result.summary) || null;

    const pathAHtml = `
      <div class="ob-cold-card is-primary" data-testid="onboarding-step4-import">
        <div class="ob-cold-head">
          <div>
            <div class="ob-cold-title-row">
              <strong>一键导入其他 AI 已有记忆</strong>
              <span class="chip ok">已发现 ${fmtNum(impTotals.sources || impSources.length)} 份 · ${fmtNum(impTotals.entries || 0)} 条</span>
            </div>
            <p class="ob-cold-desc">无需重新输入，勾选即可只读迁入 Raw Memory（绝不修改原文件，重复项自动跳过，冲突项标为待核）。</p>
          </div>
          <div class="ob-cold-head-acts">
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="imp-select-all">全选</button>
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="imp-select-none">清空</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="rescan-agent-memories" ${ai.loading ? "disabled" : ""}>${ai.loading ? "扫描中…" : "重新扫描"}</button>
          </div>
        </div>
        ${agentPills ? `<div class="ob-imp-agents">${agentPills}</div>` : ""}
        ${ai.error ? `<div class="ob-err-inline">${esc(ai.error)}</div>` : ""}
        ${impSum ? `
          <div class="ob-imp-done-strip">
            <span>✓ 本轮导入完成：新增 <strong>${fmtNum(impSum.added || 0)}</strong> 条${Number(impSum.skipped || 0) > 0 ? ` · 跳过 ${fmtNum(impSum.skipped)} 条` : ""}${Number(impSum.conflict || 0) > 0 ? ` · 待核对 ${fmtNum(impSum.conflict)} 条` : ""}${Number(impSum.failed || 0) > 0 ? ` · 失败 ${fmtNum(impSum.failed)} 条` : ""}</span>
          </div>
        ` : ""}
        <div class="ob-imp-list">
          ${impSources.map((s) => {
            const checked = Boolean(ai.selected && ai.selected[s.source_key]);
            const newCnt = Number(s.new_entry_count || 0);
            const totalCnt = Number(s.entry_count || 0);
            return `
              <label class="ob-imp-row ${checked ? "is-checked" : ""}">
                <input type="checkbox" data-ob-imp-source="${esc(s.source_key)}" ${checked ? "checked" : ""} />
                <div class="ob-imp-row-main">
                  <div class="ob-imp-row-top">
                    <span class="ob-imp-row-title">${esc(s.title || s.display_path)}</span>
                    <span class="chip">${esc(s.agent_name)}</span>
                    ${s.tier_label ? `<span class="chip">${esc(s.tier_label)}</span>` : ""}
                  </div>
                  <div class="ob-imp-row-sub">${newCnt > 0 ? `可导入 ${fmtNum(newCnt)} 条（共 ${fmtNum(totalCnt)} 条）` : `已导入（共 ${fmtNum(totalCnt)} 条）`}</div>
                </div>
              </label>
            `;
          }).join("")}
        </div>
        <div class="ob-cold-foot">
          <span class="ob-status-txt">${esc(ONBOARDING_STATE.extractStatusText || (hasUnimportedExternal ? "点击右侧按钮即可在几秒内导入首批真实记忆" : "发现的外部记忆已全部同步到 Raw Memory"))}</span>
          <button type="button" class="md-btn ${hasMemories ? "md-btn--tonal" : "md-btn--filled"} md-btn--compact" data-ob-action="import-agent-memories" ${(!selectedKeys.length || ai.importing) ? "disabled" : ""}>
            ${ai.importing ? "正在导入…" : (selectedNewCount > 0 ? `一键导入所选记忆（${fmtNum(selectedNewCount)} 条）` : `导入所选来源（${fmtNum(selectedKeys.length)} 份）`)}
          </button>
        </div>
      </div>
    `;

    const pathBStripHtml = hasEvents ? `
      <div class="ob-extract-strip" data-testid="onboarding-step4-extract">
        <div class="ob-es-copy">
          <strong>也可从本机已扫的 ${fmtNum(totalEvCnt)} 条历史记录自动提炼</strong>
          <span>无需填写配置，系统按默认整理规范自动提炼并保留原文出处。</span>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="run-first-extract" ${ONBOARDING_STATE.extractRunning ? "disabled" : ""}>
          ${ONBOARDING_STATE.extractRunning ? "提炼中…" : "从历史记录一键提炼"}
        </button>
      </div>
    ` : "";

    mainFlowHtml = pathAHtml + pathBStripHtml;
  } else if (hasEvents) {
    // Priority Path B: One-click zero-input extraction from local scanned sources
    const extractBtnCls = hasMemories ? "md-btn--tonal" : "md-btn--filled";
    mainFlowHtml = `
      <div class="ob-cold-card is-primary" data-testid="onboarding-step4-extract">
        <div class="ob-cold-head">
          <div>
            <div class="ob-cold-title-row">
              <strong>从本机已扫记录一键提炼首批记忆</strong>
              <span class="chip ok">已发现 ${fmtNum(totalEvCnt)} 条本机素材</span>
            </div>
            <p class="ob-cold-desc">无需填写任何表单或配置。系统会自动从已扫描的本机记录中提炼你的偏好与进行中的项目，忽略日常寒暄，并保留每条记忆的原文出处。</p>
          </div>
          <button type="button" class="skc-text-link" data-ob-action="open-skills" data-skill-id="context-curator">自定义整理规则 →</button>
        </div>
        ${hasImportError ? `<div class="ob-err-inline" data-testid="onboarding-discover-error">暂未能扫描其他 AI 已有记忆：${esc(ai.error)}</div>` : ""}
        <div class="ob-cold-foot">
          <span class="ob-status-txt">${esc(ONBOARDING_STATE.extractStatusText || `已准备好 ${fmtNum(totalEvCnt)} 条本机记录，点击即可零配置启动首轮提炼`)}</span>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            ${ai.loading ? `<span class="chip">正在检查其他 AI 旧记忆…</span>` : `<button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="rescan-agent-memories">${hasImportError ? "重试扫描其他 AI 记忆" : "再扫其他 AI 记忆"}</button>`}
            <button type="button" class="md-btn ${extractBtnCls} md-btn--compact" data-ob-action="run-first-extract" ${ONBOARDING_STATE.extractRunning ? "disabled" : ""}>
              ${ONBOARDING_STATE.extractRunning ? "提炼中…" : "一键提炼首批记忆"}
            </button>
          </div>
        </div>
      </div>
    `;
  } else if (hasImportError && !hasMemories) {
    // Discovery failed on a machine with no local events: surface error & retry cleanly (never claim machine is blank)
    mainFlowHtml = `
      <div class="ob-cold-card" data-testid="onboarding-step4-discover-error">
        <div class="ob-cold-head">
          <div>
            <div class="ob-cold-title-row">
              <strong>暂未能扫描其他 AI 的已有记忆</strong>
              <span class="chip">可稍后重试</span>
            </div>
            <p class="ob-cold-desc">这不影响正常使用 Raw Memory。你可以点击重试扫描，或直接进入工作台，之后随时可在「接入 AI → 导入已有记忆」中再次扫描。</p>
          </div>
        </div>
        <div class="ob-err-inline" data-testid="onboarding-discover-error">${esc(ai.error)}</div>
        <div class="ob-cold-foot">
          <span class="ob-status-txt">所有扫描均为本机只读操作，不会修改你的原始文件</span>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="rescan-step4">重试扫描</button>
        </div>
      </div>
    `;
  } else if (isBlankEnvironment) {
    // Blank New-Machine Fallback: Zero forms! Calm Ready state + test prompt + enter workbench
    mainFlowHtml = `
      <div class="ob-ready-card" data-testid="onboarding-step4-ready">
        <div class="ob-ready-top">
          <span class="ob-ready-badge" aria-hidden="true">✓</span>
          <div>
            <strong class="ob-ready-title">已就绪 · 正常和 AI 聊天就会自动记住你</strong>
            <p class="ob-ready-desc">当前这台电脑还没有旧记忆或历史记录，无需手动填表。只要在已连接的 AI 助手中正常沟通，Raw Memory 会自动在后台沉淀你的偏好与项目进展。</p>
          </div>
        </div>
        <div class="ob-prompt-box">
          <div class="ob-prompt-meta">现在就可以复制这句，去你的 AI 助手里试一下：</div>
          <div class="ob-prompt-row">
            <span class="ob-prompt-text">${esc(_OB_TEST_PROMPT)}</span>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ob-action="copy-test-prompt">一键复制测试句</button>
          </div>
        </div>
        <div class="ob-ready-foot">
          <span class="ob-status-txt">刚在其他工具里生成了记录？随时可再扫描一次</span>
          <button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="rescan-step4">重新扫描本机</button>
        </div>
      </div>
    `;
  } else {
    // Already has active memories (e.g. returning user with no pending external sources/events)
    mainFlowHtml = `
      <div class="ob-ready-card" data-testid="onboarding-step4-ready">
        <div class="ob-ready-top">
          <span class="ob-ready-badge" aria-hidden="true">✓</span>
          <div>
            <strong class="ob-ready-title">你的个人记忆库已就绪</strong>
            <p class="ob-ready-desc">本机已有 ${fmtNum(Number(sum.active_memories || 0) + Number(sum.active_decisions || 0))} 条活跃记忆与决策，已接入的 AI 助手可随时按需读取。</p>
          </div>
        </div>
      </div>
    `;
  }

  const previewHtml = previews.length ? `
    <div class="ob-preview-list" data-testid="onboarding-memory-preview">
      ${previews.slice(0, 3).map((m) => `
        <div class="ob-preview-item">
          <div style="min-width:0;">
            <span class="chip">${esc(m.kind === "preference" ? "偏好" : (m.kind === "workflow" ? "工作流" : "事实"))}</span>
            <div class="ob-pi-title">${esc(m.title || "")}</div>
            ${m.body && String(m.body).trim() !== String(m.title || "").trim() ? `<div class="ob-pi-body">${esc(String(m.body || "").slice(0, 120))}</div>` : ""}
          </div>
          <span class="chip ok">✓ 已保留出处</span>
        </div>
      `).join("")}
    </div>
  ` : "";

  const isNativeHost = Boolean(
    ONBOARDING_STATE.nativeHost
    || (typeof STATE !== "undefined" && STATE && STATE.nativeStatus && STATE.nativeStatus.nativeHost)
    || (typeof hasNativeActionBridge === "function" && hasNativeActionBridge())
  );
  const loginEnabled = typeof ONBOARDING_STATE.nativeLaunchAtLogin === "boolean"
    ? ONBOARDING_STATE.nativeLaunchAtLogin
    : Boolean(typeof STATE !== "undefined" && STATE && STATE.nativeStatus && STATE.nativeStatus.launchAtLogin);
  const loginStatus = String(
    ONBOARDING_STATE.nativeLaunchAtLoginStatus
    || (typeof STATE !== "undefined" && STATE && STATE.nativeStatus && STATE.nativeStatus.launchAtLoginStatus)
    || ""
  );
  const autostartHtml = isNativeHost ? `
    <div class="ob-telemetry-box is-compact" data-testid="onboarding-autostart-card">
      <div class="ob-tel-compact-row">
        <div class="ob-tel-copy">
          <strong>开机自动启动 Raw Memory（推荐）</strong>
          <span class="ob-tel-inline-sub">电脑重启后自动在后台静默守护工作台与采集服务，无需再打开终端手动运行命令。</span>
        </div>
        ${loginEnabled ? `<span class="chip ok">✓ 已开启</span>` : ""}
      </div>
      <div class="ob-tel-choices">
        ${loginEnabled ? `
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ob-action="set-launch-at-login" data-enabled="0" ${ONBOARDING_STATE.nativeLaunchAtLoginBusy ? "disabled" : ""}>✓ 已开启开机自启（点击关闭）</button>
        ` : `
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ob-action="set-launch-at-login" data-enabled="1" ${ONBOARDING_STATE.nativeLaunchAtLoginBusy ? "disabled" : ""}>${ONBOARDING_STATE.nativeLaunchAtLoginBusy ? "开启中…" : "一键开启开机自启"}</button>
        `}
        ${loginStatus === "requiresApproval" ? `<span class="ob-status-txt">请在「系统设置 → 通用 → 登录项」中允许 Raw Memory</span>` : ""}
        ${ONBOARDING_STATE.nativeLaunchAtLoginNote && loginStatus !== "requiresApproval" ? `<span class="ob-status-txt">${esc(ONBOARDING_STATE.nativeLaunchAtLoginNote)}</span>` : ""}
      </div>
    </div>
  ` : "";

  const obTelTab = ONBOARDING_STATE.telemetryPreviewTab === "error" ? "error" : "usage";
  const telemetryHtml = `
    <div class="ob-telemetry-box is-compact" data-testid="onboarding-telemetry-card">
      <div class="ob-tel-compact-row">
        <div class="ob-tel-copy">
          <strong>可选 · 用户体验改进计划</strong>
          <span class="ob-tel-inline-sub">默认关闭；加入后自动上报匿名使用统计与脱敏 Bug/崩溃堆栈，帮我们第一时间定位修复问题，绝不含记忆、对话、路径或加密资料。</span>
        </div>
        <button type="button" class="skc-text-link" data-ob-action="toggle-telemetry-preview">${ONBOARDING_STATE.telemetryShowPreview ? "收起示例" : "查看将发送的数据示例"}</button>
      </div>
      <div class="ob-tel-choices">
        ${ONBOARDING_STATE.telemetryEnvDisabled ? `
          <span class="chip">已通过环境变量强制关闭体验改进计划</span>
        ` : `
          <button type="button" class="md-btn ${ONBOARDING_STATE.telemetryChoice === true ? "md-btn--filled" : "md-btn--outlined"} md-btn--compact" data-ob-action="set-telemetry-choice" data-choice="yes">${ONBOARDING_STATE.telemetryChoice === true ? "✓ " : ""}加入体验改进计划（推荐）</button>
          <button type="button" class="md-btn ${ONBOARDING_STATE.telemetryChoice === false ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-ob-action="set-telemetry-choice" data-choice="no">${ONBOARDING_STATE.telemetryChoice === false ? "✓ " : ""}暂不参与（保持纯离线）</button>
        `}
      </div>
      ${ONBOARDING_STATE.telemetryShowPreview ? `
        <div class="tel-preview-panel" style="margin-top:8px;">
          <div class="md-seg tel-preview-seg" role="tablist" aria-label="引导上报示例切换">
            <button type="button" class="md-seg-btn ${obTelTab === "usage" ? "on" : ""}" data-ob-action="set-telemetry-preview-tab" data-tab="usage">使用统计示例</button>
            <button type="button" class="md-seg-btn ${obTelTab === "error" ? "on" : ""}" data-ob-action="set-telemetry-preview-tab" data-tab="error">脱敏报错堆栈示例</button>
          </div>
          <pre class="fb-diag-pre">${esc(obTelTab === "error" ? (ONBOARDING_STATE.telemetryErrorPreviewJson || "正在生成脱敏报错示例…") : (ONBOARDING_STATE.telemetryPreviewJson || "正在生成本机示例…"))}</pre>
        </div>
      ` : ""}
    </div>
  `;

  const finishPrimary = isBlankEnvironment || hasImportError || hasMemories;
  const finishBtnClass = finishPrimary ? "md-btn--filled" : "md-btn--tonal";
  const finishBtnLabel = (isBlankEnvironment || hasImportError) ? "进入工作台 →" : "完成引导，进入工作台 →";

  return {
    bodyHtml: `
      <h1 class="ob-h1">${isBlankEnvironment ? "一切就绪，马上开始使用" : "最后一步：零输入获得你的首批记忆"}</h1>
      <p class="ob-lead">${isBlankEnvironment ? "不用填写任何自我介绍表单。连上 AI 后正常对话，记忆会在后台自然积累。" : "无需手动填写自我介绍——直接导入其他 AI 已有记忆，或一键从本机历史记录自动提炼。"}</p>
      ${mainFlowHtml}
      ${previewHtml}
      ${autostartHtml}
      ${telemetryHtml}
    `,
    footHtml: `
      <div style="display:flex;gap:8px;align-items:center;">
        <button type="button" class="md-btn md-btn--outlined" data-ob-action="go-step" data-step="3">← 上一步</button>
        ${!isBlankEnvironment ? `<button type="button" class="md-btn md-btn--outlined" data-ob-action="copy-test-prompt">复制测试句去问 AI</button>` : ""}
      </div>
      <button type="button" class="md-btn ${finishBtnClass}" data-ob-action="finish">${finishBtnLabel}</button>
    `,
  };
}

function renderOnboardingOverlay() {
  const host = document.getElementById("onboardingOverlay");
  if (!host) return;
  _bindOnboardingEvents(host);
  if (!ONBOARDING_STATE.open) {
    host.classList.add("hidden");
    document.body.classList.toggle("has-ob-open", false);
    _obRenderReturnBar();
    return;
  }
  host.classList.remove("hidden");
  document.body.classList.toggle("has-ob-open", true);
  _obRenderReturnBar();

  const step = ONBOARDING_STATE.step || 1;
  const sum = ONBOARDING_STATE.summary || {};
  const aiChatCnt = Number(sum.ai_chat_events || 0);
  const totalEvCnt = Number(sum.total_events || 0);
  const skillsCnt = Number(sum.skills_count || 4);
  const ag = (typeof STATE !== "undefined" && STATE && STATE.agents) || {};
  const allClients = Array.isArray(ag.clients) ? ag.clients : [];
  const connectedCnt = Number(ag.connected_count ?? sum.connected_agents ?? 0);
  const detectedClients = allClients.filter((c) => c && (c.installed || c.detected || c.connected));
  const otherClients = allClients.filter((c) => c && !(c.installed || c.detected || c.connected));
  const showClients = detectedClients.length
    ? (ONBOARDING_STATE.showAllClients ? [...detectedClients, ...otherClients] : detectedClients)
    : allClients;

  const stepperHtml = _OB_STEPS_META.map((s, idx) => {
    const cls = s.n < step ? "done" : (s.n === step ? "active" : "");
    return `
      ${idx > 0 ? `<span class="ob-st-line" aria-hidden="true"></span>` : ""}
      <button type="button" class="ob-st ${cls}" data-ob-action="go-step" data-step="${s.n}">
        <span class="ob-st-n">${s.n < step ? "✓" : s.n}</span>
        <span>${esc(s.label)}</span>
      </button>
    `;
  }).join("");

  let bodyHtml = "";
  let footHtml = "";

  if (step === 1) {
    bodyHtml = `
      <h1 class="ob-h1">让所有 AI 助手，真正记住你</h1>
      <p class="ob-lead">不用再向每个 AI 反复自我介绍。Raw Memory 会在本机整理你同意的上下文，并以公开透明、随时可复制带走的 <code>SKILL.md</code> 规范供你的本地与云端 AI 按需调用。</p>

      <div class="ob-flow-3">
        <div class="ob-flow-node">
          <div>
            <div class="ob-fn-tag">01 · 你的上下文</div>
            <div class="ob-fn-title">只采你同意的来源</div>
            <div class="ob-fn-desc">AI 对话历史、读过的网页、本地笔记或剪贴板，全部随时可开关。</div>
          </div>
          <div class="ob-fn-pills">
            <span class="chip">AI 对话</span><span class="chip">浏览器</span><span class="chip">Obsidian</span>
          </div>
        </div>
        <div class="ob-flow-arrow" aria-hidden="true">→</div>
        <div class="ob-flow-node is-center">
          <div>
            <div class="ob-fn-tag">02 · Raw Memory 本机记忆库</div>
            <div class="ob-fn-title">透明规则自动整理与沉淀</div>
            <div class="ob-fn-desc">内置 ${fmtNum(skillsCnt)} 份公开透明的整理与召回规范，不锁定任何单一工具，支持一键复制带走或自由调整。</div>
          </div>
          <div class="ob-fn-pills">
            <span class="ob-center-pill">100% 本地存储</span>
            <span class="ob-center-pill">开放 SKILL.md</span>
          </div>
        </div>
        <div class="ob-flow-arrow" aria-hidden="true">→</div>
        <div class="ob-flow-node">
          <div>
            <div class="ob-fn-tag">03 · 任意 AI 助手</div>
            <div class="ob-fn-title">跨工具无缝接上进度</div>
            <div class="ob-fn-desc">无论切到哪个编程助手或云端 AI，都能马上了解你的偏好与正在推进的项目。</div>
          </div>
          <div class="ob-fn-pills">
            <span class="chip">Antigravity</span><span class="chip">Claude</span><span class="chip">Codex</span><span class="chip">云端 AI</span>
          </div>
        </div>
      </div>

      <div class="ob-privacy-strip">
        <span><strong>隐私承诺：</strong>所有原始记录与记忆库默认只留在你的电脑硬盘，绝不擅自上传；标为私密的内容与加密资料库默认隔离。</span>
        <span class="ob-eta">预计 2 分钟</span>
      </div>
    `;
    footHtml = `
      <span class="ob-foot-hint">之后随时可在设置中重新打开引导 · 按 <code>Enter</code> 继续</span>
      <button type="button" class="md-btn md-btn--filled" data-ob-action="go-step" data-step="2">开始配置（第 1 / 4 步）→</button>
    `;
  } else if (step === 2) {
    bodyHtml = `
      <h1 class="ob-h1">选择你想让 Raw Memory 记住哪些内容</h1>
      <p class="ob-lead">不需要一次全开。本机已有的 AI 历史对话开箱即用，其余来源都是选配；点开外部页面配置后，顶部会保留一键返回引导的入口。</p>

      <div class="ob-src-grid">
        <div class="ob-src-card ${aiChatCnt > 0 ? "is-ready" : ""}">
          <div class="ob-src-top">
            <strong class="ob-src-title">本机 AI 历史对话</strong>
            <span class="chip ${aiChatCnt > 0 ? "ok" : ""}">${aiChatCnt > 0 ? `✓ 已发现 ${fmtNum(aiChatCnt)} 条` : "开箱即用"}</span>
          </div>
          <p class="ob-src-desc">自动读取本机 Antigravity / Claude Code / Codex 的历史会话，零配置即可提炼你的工作偏好。</p>
          <div class="ob-src-foot">
            <span class="ob-src-note">默认已开启</span>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ob-action="sync-ai-chat" ${ONBOARDING_STATE.syncingAiChat ? "disabled" : ""}>${ONBOARDING_STATE.syncingAiChat ? "扫描中…" : "立即扫描一次"}</button>
          </div>
        </div>

        <div class="ob-src-card">
          <div class="ob-src-top">
            <strong class="ob-src-title">浏览器阅读插件</strong>
            <span class="chip">选配 · 1 分钟</span>
          </div>
          <p class="ob-src-desc">自动沉淀你认真读过的文章与文档，隐身窗口和银行/支付网站永不采集。</p>
          <div class="ob-src-foot">
            <span class="ob-src-note">Chrome / Arc / Edge</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="channels" data-channel="browser">查看安装步骤</button>
          </div>
        </div>

        <div class="ob-src-card ${sum.vault_bound ? "is-ready" : ""}">
          <div class="ob-src-top">
            <strong class="ob-src-title">本地笔记 / Obsidian 目录</strong>
            <span class="chip ${sum.vault_bound ? "ok" : ""}">${sum.vault_bound ? "✓ 已绑定" : "选配"}</span>
          </div>
          <p class="ob-src-desc">绑定你的 Markdown 笔记目录后，AI 可以直接引用你的个人知识库并帮你沉淀卡片。</p>
          <div class="ob-src-foot">
            <span class="ob-src-note">原文件完全归你所有</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="knowledge">${sum.vault_bound ? "去知识库看看" : "去绑定目录"}</button>
          </div>
        </div>

        <div class="ob-src-card">
          <div class="ob-src-top">
            <strong class="ob-src-title">连接器市场（GitHub / 剪贴板 / 日历）</strong>
            <span class="chip">选配</span>
          </div>
          <p class="ob-src-desc">按需启用社区与官方连接器插件，每个来源的上下文都会自动进入统一记忆管理。</p>
          <div class="ob-src-foot">
            <span class="ob-src-note">随时可按需开启</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="plugins">逛逛连接器市场</button>
          </div>
        </div>
      </div>

      ${_obRenderStep2PermissionsHtml()}
    `;
    footHtml = `
      <button type="button" class="md-btn md-btn--outlined" data-ob-action="go-step" data-step="1">← 上一步</button>
      <button type="button" class="md-btn md-btn--filled" data-ob-action="go-step" data-step="3">下一步：连上你的 AI 助手 →</button>
    `;
  } else if (step === 3) {
    bodyHtml = `
      <h1 class="ob-h1">一键连上你正在用的 AI 助手</h1>
      <p class="ob-lead">已为你列出本机检测到的全部 AI 客户端，点「一键接入」自动完成配置；使用其他 AI 工具，也可直接复制开放规范带走。</p>

      <div class="ob-ag-grid" data-testid="onboarding-clients-grid">
        ${showClients.length ? showClients.map((c) => {
          const busy = ONBOARDING_STATE.installingClientId === c.id;
          return `
            <div class="ob-ag-card ${c.connected ? "is-connected" : ""}" data-client-id="${esc(c.id)}">
              <div style="min-width:0;">
                <div class="ob-ag-name">${esc(c.name || c.id)}</div>
                <div class="ob-ag-sub">${c.connected ? "已接入 · 对话时可自动调用个人记忆" : (c.installed || c.detected ? "本机已检测到 · 点击一键接入" : "支持一键写入配置")}</div>
              </div>
              ${c.connected
                ? `<span class="chip ok">✓ 已接入</span>`
                : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-ob-action="install-agent" data-client-id="${esc(c.id)}" data-client-name="${esc(c.name || c.id)}" ${busy ? "disabled" : ""}>${busy ? "接入中…" : "一键接入"}</button>`}
            </div>
          `;
        }).join("") : `<div class="ob-empty-note">正在扫描本机已安装的 AI 客户端…也可以直接复制下方开放规范给任意 AI 使用。</div>`}
      </div>

      ${detectedClients.length > 0 && otherClients.length > 0 ? `
        <div class="ob-clients-more">
          <button type="button" class="skc-text-link" data-ob-action="toggle-all-clients">
            ${ONBOARDING_STATE.showAllClients ? "收起未安装的客户端" : `查看其余 ${fmtNum(otherClients.length)} 个支持一键接入的 AI 客户端`}
          </button>
        </div>
      ` : ""}

      <div class="ob-skill-expose">
        <div>
          <strong class="ob-se-title">开放透明的使用规范（SKILL.md）· 不限工具随时带走</strong>
          <div class="ob-se-sub">所有记忆调用与整理方式都保存在可读可改的标准 Markdown 文档中，随时可以复制给任意 AI，或按你的习惯微调。</div>
        </div>
        <div class="ob-se-acts">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="open-skills" data-skill-id="raw-memory">浏览规范</button>
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ob-action="copy-skill" data-skill-id="raw-memory">一键复制 SKILL.md</button>
        </div>
      </div>

      <div class="ob-cloud-strip">
        <span>主要使用网页版 / 云端 AI（ChatGPT、Claude.ai、Grok、Meta Muse）？</span>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="agents" data-sub="remote">前往云端 AI 接入 →</button>
      </div>
    `;
    footHtml = `
      <button type="button" class="md-btn md-btn--outlined" data-ob-action="go-step" data-step="2">← 上一步</button>
      <button type="button" class="md-btn md-btn--filled" data-ob-action="go-step" data-step="4">${connectedCnt > 0 ? "下一步：准备首批记忆 →" : "先跳过接入，进入最后一步 →"}</button>
    `;
  } else {
    const s4 = _obRenderStep4Html(sum, totalEvCnt);
    bodyHtml = s4.bodyHtml;
    footHtml = s4.footHtml;
  }

  host.innerHTML = `
    <div class="ob-backdrop">
      <div class="ob-top-bar">
        <div class="ob-brand-pill">
          <span class="brand-mark" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
              <rect x="2.5" y="2.5" width="10.5" height="10.5" rx="2.6" fill="currentColor" fill-opacity="0.22" stroke="currentColor" stroke-opacity="0.35" stroke-width="1.1"/>
              <rect x="5.5" y="5.5" width="10.5" height="10.5" rx="2.6" fill="currentColor" fill-opacity="0.42" stroke="currentColor" stroke-opacity="0.52" stroke-width="1.1"/>
              <rect x="8.5" y="8.5" width="10.5" height="10.5" rx="2.6" fill="currentColor" fill-opacity="0.68" stroke="currentColor" stroke-opacity="0.72" stroke-width="1.1"/>
              <rect x="11.5" y="11.5" width="10" height="10" rx="2.6" fill="currentColor"/>
            </svg>
          </span>
          <strong>raw memory</strong>
          <span class="chip ok">本地引擎已就绪</span>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="skip">${ONBOARDING_STATE.completed ? "关闭引导" : "跳过引导，直接进入工作台"}</button>
      </div>
      <div class="ob-card">
        <div class="ob-stepper">
          <div class="ob-steps">${stepperHtml}</div>
          <span class="chip">第 ${step} / 4 步</span>
        </div>
        <div class="ob-body">${bodyHtml}</div>
        <div class="ob-foot">${footHtml}</div>
      </div>
    </div>
  `;
}
