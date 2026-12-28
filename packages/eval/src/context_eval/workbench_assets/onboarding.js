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
  agentImport: {
    loading: false,
    loaded: false,
    importing: false,
    needsRescan: false,
    data: null,
    selected: {},
    result: null,
    status: "",
    error: "",
  },
  runnerNotice: "",
  previewMemories: [],
  telemetryChoice: null, // null | true | false
  telemetryChanged: false,
  telemetryCurrent: "",
  telemetrySaving: false,
  telemetryError: "",
  telemetryPreviewJson: "",
  telemetryErrorPreviewJson: "",
  telemetryErrorPreviewIsSample: true,
  telemetryPreviewTab: "usage",
  telemetryShowPreview: false,
  telemetryEnvDisabled: false,
};

const FIRST_LOOKUP = {
  zh: {
    question: "请只读查询 Raw Memory。我最近明确做了什么决定？请核对原文，只举一例，附上日期、来源和一句原话。没有可核对的记录就直说，提醒我检查数据源和同步状态。无法连接时，请提示我检查助手接入。不要写入或修改记忆。",
    title: "在手动接入的助手里试问一句",
    copy: "复制只读问题",
    copied: "已复制。请在助手的新对话里粘贴，确认后再发送。",
    failed: "未能自动复制。请选中问题，按 ⌘C 或 Ctrl+C 复制。",
    paused: "助手访问已暂停。恢复连接后再试。",
    add: "去「记忆」手动添加",
  },
  en: {
    question: "Search Raw Memory in read-only mode. What decision did I explicitly make recently? Verify one example against the original and include its date, source and a short quote. If nothing can be verified, say so and suggest checking my sources and sync status. If you cannot connect, ask me to check the agent connection. Do not write or change any memories.",
    title: "Try this with an agent you connected",
    copy: "Copy read-only question",
    copied: "Copied. Paste into a new chat and review before sending.",
    failed: "Copy failed. Select the question and press ⌘C or Ctrl+C.",
    paused: "Agent access is paused. Resume the connection to try this.",
    add: "Add manually in Memory",
  },
};
let firstLookupLanguage = "";

function firstLookupPaused() {
  const local = typeof CONNECT_HUB_STATE !== "undefined" && CONNECT_HUB_STATE?.overview?.local;
  return [STATE.agents, local, STATE.connectOverview?.local].some(s => s?.paused || s?.pause_recovery_required);
}

// Both entry points only copy a visible question. Saving uses the existing Memory editor.
function renderFirstLookup(surface) {
  const guide = surface === "onboarding";
  const lang = firstLookupLanguage || (/^en(?:-|$)/i.test(STATE.lang || document.documentElement.lang) ? "en" : "zh");
  const text = FIRST_LOOKUP[lang];
  const paused = firstLookupPaused();
  return `<div class="first-lookup" data-first-lookup="${surface}" lang="${lang}">
    <div class="first-lookup-row">
      <strong>${text.title}</strong>
      <button type="button" class="md-btn md-btn--text md-btn--compact" data-${guide ? "ob" : "tl"}-action="lookup-language"
        lang="${lang === "zh" ? "en" : "zh"}">${lang === "zh" ? "English" : "中文"}</button>
    </div>
    <div class="first-lookup-question" tabindex="-1">${esc(text.question)}</div>
    <div class="first-lookup-row">
      <button type="button" class="md-btn md-btn--tonal md-btn--compact" ${guide ? 'data-ob-action="copy-test-prompt"' : 'data-tl-action="qs-copy-prompt"'} ${paused ? "disabled" : ""}>${text.copy}</button>
      <button type="button" class="md-btn md-btn--text md-btn--compact" ${guide ? 'data-ob-action="jump-tab" data-tab="memory"' : 'data-home-action="open-all-memories"'}>${text.add} →</button>
    </div>
    <div role="status" aria-live="polite">${paused ? text.paused : ""}</div>
  </div>`;
}

function switchFirstLookupLanguage(btn) {
  const box = btn.closest("[data-first-lookup]");
  firstLookupLanguage = box.lang === "zh" ? "en" : "zh";
  const surface = box.dataset.firstLookup;
  box.outerHTML = renderFirstLookup(surface);
  document.querySelector(`[data-first-lookup="${surface}"] button`)?.focus();
}

async function copyFirstLookup(btn) {
  if (btn.getAttribute("aria-busy") === "true") return;
  const box = btn.closest("[data-first-lookup]");
  const text = FIRST_LOOKUP[box.lang];
  const status = box.querySelector('[role="status"]');
  if (firstLookupPaused()) {
    status.textContent = text.paused;
    return;
  }
  btn.setAttribute("aria-busy", "true");
  status.textContent = "";
  try {
    await navigator.clipboard.writeText(text.question);
    status.textContent = text.copied;
  } catch (_) {
    status.textContent = text.failed;
    if (box.isConnected && (box.contains(document.activeElement) || document.activeElement === document.body)) {
      const question = box.querySelector(".first-lookup-question");
      question.focus();
      window.getSelection()?.selectAllChildren(question);
    }
  } finally {
    btn.removeAttribute("aria-busy");
  }
}

const _OB_STEPS_META = [
  { n: 1, label: "认识 Raw Memory" },
  { n: 2, label: "选数据来源" },
  { n: 3, label: "连上你的 AI" },
  { n: 4, label: "准备记忆" },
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

// A write can have completed even if its response was lost. Never replay it
// after a busy response. Polling has its own bounded, receipt-specific loop.
async function _obFetchJson(url, opts = {}) {
  if (typeof fetchJsonChecked === "function") {
    const read = !opts.method || opts.method === "GET";
    return fetchJsonChecked(url, read ? opts : { ...opts, maxRetries: 0 });
  }
  if (typeof fetch !== "function") throw new Error("暂时无法连接工作台");
  const response = await fetch(url, opts);
  const data = await response.json().catch(() => null);
  if (!response.ok || !data || typeof data !== "object") {
    throw new Error(data?.detail || data?.error || "请求未得到有效回执");
  }
  return data;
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
  if (ai.loading || ai.importing) return ai.data;
  if (ai.loaded && !force) return ai.data;
  const seq = ++_obDiscoverSeq;
  ai.loading = true;
  ai.error = "";
  if (force) { ai.result = null; ai.status = ""; ai.selected = {}; }
  if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) {
    renderOnboardingOverlay();
  }
  try {
    const data = await _obFetchJson("/api/v1/connect/agent-memories/discover");
    if (seq !== _obDiscoverSeq) return ai.data;
    if (data.ok === false) {
      throw new Error(data.detail || data.error || "扫描本机已有记忆失败");
    }
    ai.data = data;
    ai.needsRescan = false;
    // A scan only offers sources. Re-scanning cannot carry approval across file changes.
    ai.selected = {};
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
  if (ai.loading) return;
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
  if (!ai || ai.importing || ai.loading || ai.needsRescan || !ONBOARDING_STATE.open) return;
  const dialog = _obDialogId;
  const keys = Object.entries(ai.selected || {})
    .filter(([, checked]) => Boolean(checked))
    .map(([k]) => k);
  if (!keys.length) {
    showToast("请先勾选至少一个要导入的记忆来源");
    return;
  }
  let acknowledged = false;
  ai.importing = true;
  ai.result = null;
  ai.status = "";
  ai.error = "";
  renderOnboardingOverlay();
  try {
    const data = await _obFetchJson("/api/v1/connect/agent-memories/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ authorized: true, source_keys: keys }),
    });
    acknowledged = data.ok !== false && Boolean(data.summary);
    if (dialog !== _obDialogId) return;
    if (data.ok === false) {
      throw new Error(data.detail || data.error || "导入失败");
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
    ai.status = `已导入其他 AI 记忆：${parts.join(" · ")}（原文件未被修改）`;
    await Promise.all([
      _obFetchLatestPreviewMemories(),
      loadOnboardingState(true),
      _obRefreshDiscoverDataSilently(),
    ]);
    if (dialog !== _obDialogId) return;
    if (typeof loadMemoryLibrary === "function") loadMemoryLibrary({ silent: true });
    if (typeof loadTodayPulse === "function") loadTodayPulse(true);
    if (typeof loadTimeline === "function") loadTimeline();
    const toastMsg = failed > 0
      ? `导入完成：新增 ${added} 条 · 失败 ${failed} 条`
      : (added > 0 ? `已导入 ${added} 条长期记忆` : "所选记忆已同步完成");
    showToast(toastMsg);
  } catch (err) {
    if (dialog !== _obDialogId) return;
    ai.error = String((err && (err.detail || err.message)) || err || "导入失败");
    showToast("导入失败：" + ai.error);
  } finally {
    ai.importing = false;
    if (dialog !== _obDialogId) {
      // The write can complete after close. Discard old details and require
      // a fresh, explicit scan before offering another import.
      ai.result = null;
      ai.selected = {};
      ai.needsRescan = true;
      ai.status = (acknowledged ? "上次导入完成。" : "未能确认上次导入结果。") + "请重新扫描，核对来源后再导入。";
    }
    if (ONBOARDING_STATE.open) renderOnboardingOverlay();
  }
}

async function initOnboardingOnBoot() {
  const st = await loadOnboardingState(true);
  if (st.shouldAutoShow && !st.dismissed && !st.completed && !st.open) {
    openOnboardingOverlay(st.step || 1, { automatic: true });
  }
}

let onboardingReturnFocus=null;
let _obDialogId = 0;
async function openOnboardingOverlay(startStep, { automatic = false } = {}) {
  if (!ONBOARDING_STATE.open) {
    onboardingReturnFocus=document.activeElement;
    ++_obDialogId;
    // Reopening the guide must not reapply a discarded choice, or reset a
    // previously saved combination of usage statistics and error reporting.
    Object.assign(ONBOARDING_STATE, {
      telemetryChoice: null, telemetryChanged: false, telemetryCurrent: "",
      telemetrySaving: false, telemetryError: "", telemetryShowPreview: false,
      telemetryPreviewJson: "", telemetryErrorPreviewJson: "", telemetryPreviewTab: "usage",
    });
  }
  const dialog = _obDialogId;
  const latest = await loadOnboardingState(true);
  if (dialog !== _obDialogId) return;
  // Another window may have dismissed or completed setup since the boot check.
  if (automatic && (!latest.shouldAutoShow || latest.dismissed || latest.completed)) return;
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
  ONBOARDING_STATE.returnStep = null;
  ONBOARDING_STATE.open = true;
  document.body.classList.toggle("has-ob-open", true);
  _obRenderReturnBar();
  _refreshOnboardingNativePerms();
  if (ONBOARDING_STATE.step === 4) {
    _obLoadRunnerNotice();
    if (!ONBOARDING_STATE.telemetryPreviewJson) _obLoadTelemetryPreview();
    if (!ONBOARDING_STATE.previewMemories.length && Number((ONBOARDING_STATE.summary || {}).active_memories || 0) > 0) {
      _obFetchLatestPreviewMemories().then(() => {
        if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
      });
    }
  }
  renderOnboardingOverlay();
}

function closeOnboardingOverlay(markDismissed = false) {
  if (ONBOARDING_STATE.extractPollTimer) {
    clearTimeout(ONBOARDING_STATE.extractPollTimer);
    ONBOARDING_STATE.extractPollTimer = null;
  }
  if (ONBOARDING_STATE.extractRunning) {
    ONBOARDING_STATE.extractStatusText = "请先到「今天」核对上次提取的进度和结果，再决定是否重试。";
  }
  ONBOARDING_STATE.extractRunning = false;
  ++_obExtractGeneration;
  ++_obDialogId;
  ++_obStateReqSeq;
  ++_obPreviewSeq;
  ++_obDiscoverSeq;
  ONBOARDING_STATE.agentImport.loading = false;
  ONBOARDING_STATE.agentImport.selected = {};
  _obProgressRequest?.abort();
  _obProgressRequest = null;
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
  if (host) {
    host.classList.add("hidden");
    host.replaceChildren();
    delete host.dataset.activeStep;
  }
  _obRenderReturnBar();
  if (onboardingReturnFocus?.isConnected) onboardingReturnFocus.focus({preventScroll:true});
  onboardingReturnFocus=null;
}

let _obRunnerRequest = 0;
async function _obLoadRunnerNotice() {
  const request = ++_obRunnerRequest;
  const id = _obDialogId;
  ONBOARDING_STATE.runnerNotice = "";
  if (!(Number(ONBOARDING_STATE.summary?.total_events || 0) > 0)) return;
  let message = "提取前可在设置中确认整理模型。";
  try {
    const info = await _obFetchJson("/api/v1/dream/runners");
    const active = info?.active_runner;
    const runner = Array.isArray(info?.runners) && info.runners.find((item)=>item?.kind===active);
    if (active === "manual" || info?.has_automated_runner === false) {
      message = "还没有可用的整理模型。请先在上一步接入助手，或在设置中选择模型。";
    } else if (runner?.ready && runner.label) {
      const canSwitch = info.runner_mode === "auto" && info.candidate_order?.length > 1;
      message = canSwitch ? `优先使用 ${runner.label}，失败时可能改用其他已配置的模型。`
        : `当前使用 ${runner.label}。`;
    }
  } catch (_) {}
  if (request !== _obRunnerRequest || id !== _obDialogId || !ONBOARDING_STATE.open) return;
  ONBOARDING_STATE.runnerNotice = message;
  if (ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
}

async function _obLoadTelemetryPreview() {
  const id = _obDialogId;
  try {
    const seq = ++_obTelemetrySeq;
    const data = await _obFetchJson("/api/v1/telemetry/status?preview=1");
    if (id === _obDialogId && seq === _obTelemetrySeq && data?.ok) {
      ONBOARDING_STATE.telemetryPreviewJson = String(data.preview_json || "");
      ONBOARDING_STATE.telemetryErrorPreviewJson = String(data.error_preview_json || "");
      ONBOARDING_STATE.telemetryErrorPreviewIsSample = data.error_preview_is_sample !== false;
      ONBOARDING_STATE.telemetryEnvDisabled = Boolean(data.env_disabled);
      if (data.decided && !ONBOARDING_STATE.telemetryChanged) {
        const enabled = !!data.configured_enabled;
        const usage = enabled && !!data.usage_stats;
        const errors = enabled && !!data.auto_error_reports;
        ONBOARDING_STATE.telemetryChoice = enabled && !(usage && errors) ? null : enabled;
        ONBOARDING_STATE.telemetryCurrent = !enabled ? "当前未参与" : usage && errors ? "已开启统计和错误报告"
          : usage ? "目前仅发送使用统计" : errors ? "目前仅发送错误报告" : "目前两项均已关闭";
      }
      if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) renderOnboardingOverlay();
    }
  } catch (_) {}
}

async function finishOnboardingFlow() {
  if (ONBOARDING_STATE.telemetrySaving) return;
  const id = _obDialogId;
  if (ONBOARDING_STATE.telemetryChanged && !ONBOARDING_STATE.telemetryEnvDisabled
      && typeof ONBOARDING_STATE.telemetryChoice === "boolean") {
    ONBOARDING_STATE.telemetrySaving = true;
    ONBOARDING_STATE.telemetryError = "";
    renderOnboardingOverlay();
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
      if (!d?.ok) throw new Error("telemetry_not_saved");
      if (id !== _obDialogId) return;
      if (typeof STATE !== "undefined" && STATE) STATE.telemetry = d;
      ONBOARDING_STATE.telemetryChanged = false;
    } catch (_) {
      if (id === _obDialogId) {
        ONBOARDING_STATE.telemetrySaving = false;
        ONBOARDING_STATE.telemetryError = "未能保存体验改进设置。请重试，或跳过引导后到设置中确认。";
        renderOnboardingOverlay();
        document.querySelector("#onboardingOverlay .ob-telemetry-box [role=alert]")?.scrollIntoView?.({block:"nearest"});
      }
      return;
    }
  }
  ONBOARDING_STATE.completed = true;
  ONBOARDING_STATE.dismissed = false;
  ONBOARDING_STATE.returnStep = null;
  await _persistOnboardingState({ completed: true, dismissed: false, current_step: 4 });
  if (id !== _obDialogId) return;
  if (typeof dismissQuickStart === "function") {
    try { localStorage.setItem("rawmemory_quickstart_dismissed_v1", "1"); } catch (_) {}
  }
  closeOnboardingOverlay(false);
  if (typeof switchTab === "function") switchTab("today");
  if (typeof reloadAll === "function") reloadAll(false);
  showToast("已进入工作台。可从设置重新打开引导。");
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
  if (clamped === 4 && typeof loadSkillsLibrary === "function" && (!SKILLS_CENTER_STATE || !SKILLS_CENTER_STATE.loaded)) {
    loadSkillsLibrary(false);
  }
  if (clamped === 4) _obLoadRunnerNotice();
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
  ONBOARDING_STATE.syncingAiChat = true;
  renderOnboardingOverlay();
  try {
    const data = await _obFetchJson("/api/channels/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ collector: "ai_chat", since_days: 14.0 }),
    });
    if (data?.ok === false) throw new Error(data.detail || "同步失败");
    const created = Number((data.report && data.report.created) || 0);
    await loadOnboardingState(true);
    if (typeof loadChannels === "function") loadChannels();
    showToast(created > 0 ? `已导入 ${created} 条 AI 对话记录` : "本次同步未发现新增记录");
  } catch (err) {
    showToast("同步失败：" + String(err.message || err));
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

let _obExtractGeneration=0;
let _obProgressRequest = null;
async function _obRunFirstExtraction() {
  if (!ONBOARDING_STATE.open || ONBOARDING_STATE.extractRunning) return;
  if (typeof fetch !== "function") {
    ONBOARDING_STATE.extractStatusText = "暂时无法连接工作台，未开始提取。";
    renderOnboardingOverlay();
    return;
  }
  if (Number(ONBOARDING_STATE.summary?.total_events||0)<=0) {
    showToast("还没有可整理的记录。请先检查数据源。");
    return;
  }
  const generation=++_obExtractGeneration;
  const live=()=>generation===_obExtractGeneration && ONBOARDING_STATE.open;
  const finish=(message)=>{
    if (!live()) return;
    clearTimeout(ONBOARDING_STATE.extractPollTimer);
    ONBOARDING_STATE.extractPollTimer=null;
    ONBOARDING_STATE.extractRunning=false;
    ONBOARDING_STATE.extractStatusText=message;
    renderOnboardingOverlay();
  };
  ONBOARDING_STATE.extractRunning=true;
  ONBOARDING_STATE.extractStatusText="正在请求整理，请勿重复提交…";
  renderOnboardingOverlay();
  let accepted;
  try {
    accepted=await _obFetchJson("/api/v1/dream/run-now", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({force:true,dry_run:false,goal:null}),
    });
  } catch (_) {
    finish("无法确认是否启动。请先到「今天」核对整理状态。");
    return;
  }
  if (!live()) return;
  if (!accepted?.accepted || !accepted.manual_request_id) {
    finish(accepted?.status==="already_running"?"已有整理任务在运行。可到「今天」查看进度。"
      :"未取得本次整理的回执。请到「今天」核对状态。");
    return;
  }
  ONBOARDING_STATE.extractStatusText="正在整理已授权记录。离开引导后仍会继续。";
  renderOnboardingOverlay();
  const start=Date.now();
  let failures=0;
  async function poll() {
    if (!live()) return;
    if (Date.now()-start>=120000) {
      finish("整理仍在后台进行。请到「今天」查看本次结果。");
      return;
    }
    if (document.hidden) {
      ONBOARDING_STATE.extractPollTimer=setTimeout(poll,2500);
      return;
    }
    const request = typeof AbortController === "function" ? new AbortController() : null;
    _obProgressRequest = request;
    try {
      const data=await _obFetchJson("/api/v1/dream/manual-progress", {
        cache:"no-store", maxRetries:0, signal:request?.signal,
      });
      if (!live()) return;
      failures=0;
      if (data.manual_request_id!==accepted.manual_request_id) {
        finish("整理任务已变化。请到「今天」查看最近结果。");
        return;
      }
      if (!data.running_now) {
        if (data.status==="succeeded") {
          const m=Number(data.memories_added||0), d=Number(data.decisions_added||0);
          await _obFetchLatestPreviewMemories();
          if (!live()) return;
          await loadOnboardingState(true);
          finish(m||d?`本次新增 ${fmtNum(m)} 条记忆、${fmtNum(d)} 条决定。`:"整理完成，本次没有新增记忆或决定。");
        } else if (data.status==="skipped_unconnected" || data.status==="runner_missing") {
          finish("尚未连接整理助手。返回上一步连接本机助手，或在工作台配置模型后再试。");
        } else if (data.status==="skipped_empty") {
          finish("本轮没有适合提取的新记录。");
        } else {
          finish("本次整理未完成。请到「今天」检查模型设置和授权范围。");
        }
        return;
      }
    } catch (_) {
      if (++failures>=3) {
        finish("暂时无法获取进度。请到「今天」核对结果，再决定是否重试。");
        return;
      }
    } finally {
      if (_obProgressRequest === request) _obProgressRequest = null;
    }
    if (live()) ONBOARDING_STATE.extractPollTimer=setTimeout(poll,2500);
  }
  ONBOARDING_STATE.extractPollTimer=setTimeout(poll,1500);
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
      } else if (act === "sample-view") {
        const markdown = btn.getAttribute("aria-expanded") !== "true";
        el.querySelector("#ob-sample-memory").hidden = !markdown;
        el.querySelector("#ob-sample-answer").hidden = markdown;
        btn.setAttribute("aria-expanded", String(markdown));
        btn.textContent = markdown ? "返回回答" : "查看 Markdown 原文";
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
          if (ONBOARDING_STATE.open && ONBOARDING_STATE.step === 4) { _obLoadRunnerNotice(); renderOnboardingOverlay(); }
        });
      } else if (act === "run-first-extract") {
        _obRunFirstExtraction();
      } else if (act === "copy-test-prompt") {
        copyFirstLookup(btn);
      } else if (act === "lookup-language") {
        switchFirstLookupLanguage(btn);
      } else if (act === "set-telemetry-choice") {
        if (!ONBOARDING_STATE.telemetryEnvDisabled && !ONBOARDING_STATE.telemetrySaving) {
          ONBOARDING_STATE.telemetryChanged = true;
          ONBOARDING_STATE.telemetryError = "";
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
        const group=document.getElementById("onboardingOverlay");
        if (!group || group.classList.contains("hidden")) return;
        const all=Array.from(group.querySelectorAll("button:enabled, input:enabled, a[href], select:enabled, summary, textarea:enabled, [tabindex]"))
          .filter(item => {
            if (item.tabIndex < 0 || item.disabled || item.closest("[hidden], [inert], .hidden, [aria-hidden='true']")) return false;
            if (typeof item.checkVisibility === "function") return item.checkVisibility({ checkVisibilityCSS: true });
            for (let node = item; node && node !== group; node = node.parentElement) {
              const style = getComputedStyle(node);
              if (style.display === "none" || style.visibility === "hidden") return false;
              if (node.tagName === "DETAILS" && !node.open && !node.querySelector(":scope > summary")?.contains(item)) return false;
            }
            return true;
          });
        if (!all.length) {
          ev.preventDefault();
          return;
        }
        if (!group.contains(activeEl) || (ev.shiftKey && (activeEl===all[0] || activeEl?.classList?.contains("ob-h1")))
            || (!ev.shiftKey && activeEl===all.at(-1))) {
          ev.preventDefault();
          (ev.shiftKey?all.at(-1):all[0]).focus();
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
  const selectionLocked = ai.importing || ai.needsRescan || ai.loading;
  const hasImportError = Boolean(ai.error && !hasExternalSources);
  const hasUnimportedExternal = Number(impTotals.new_entries || 0) > 0;
  const hasEvents = totalEvCnt > 0;
  const runnerNote = ONBOARDING_STATE.runnerNotice || "使用设置中的整理模型。";
  const destination = sum.markdown_active ? "整理为可编辑的 Markdown 记忆" : "生成带出处的记忆";
  const extractDisclosure = `${runnerNote}系统会从可用记录中筛选片段，${destination}。如使用云端模型，服务商会收到这些片段。`;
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
              <strong>导入其他助手的记忆</strong>
              <span class="chip ok">已发现 ${fmtNum(impTotals.sources || impSources.length)} 份 · ${fmtNum(impTotals.entries || 0)} 条</span>
            </div>
            <p class="ob-cold-desc">只读取你勾选的来源，保留原文件。重复内容自动跳过，冲突项留待核对。</p>
          </div>
          <div class="ob-cold-head-acts">
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="imp-select-all" ${selectionLocked ? "disabled" : ""}>全选</button>
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="imp-select-none" ${selectionLocked ? "disabled" : ""}>清空</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="rescan-agent-memories" ${ai.loading || ai.importing ? "disabled" : ""}>${ai.loading ? "扫描中…" : "重新扫描"}</button>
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
                <input type="checkbox" data-ob-imp-source="${esc(s.source_key)}" ${selectionLocked ? "disabled" : ""} ${checked ? "checked" : ""} />
                <div class="ob-imp-row-main">
                  <div class="ob-imp-row-top">
                    <span class="ob-imp-row-title">${esc(s.title || s.display_path)}</span>
                    <span class="chip">${esc(s.agent_name)}</span>
                    ${s.tier_label ? `<span class="chip">${esc(s.tier_label)}</span>` : ""}
                  </div>
                  <div class="ob-imp-row-sub">${newCnt > 0 ? `可导入 ${fmtNum(newCnt)} 条（共 ${fmtNum(totalCnt)} 条）` : `已导入（共 ${fmtNum(totalCnt)} 条）· 可重新核对`}</div>
                </div>
              </label>
            `;
          }).join("")}
        </div>
        <div class="ob-cold-foot">
          <span role="status" class="ob-status-txt">${esc(ai.status || (hasUnimportedExternal ? "请选择要导入的来源。" : "暂无新增记忆。可以勾选来源重新核对。"))}</span>
          <button type="button" class="md-btn ${hasMemories ? "md-btn--tonal" : "md-btn--filled"} md-btn--compact" data-ob-action="import-agent-memories" ${(!selectedKeys.length || selectionLocked) ? "disabled" : ""}>
            ${ai.importing ? "正在导入…" : (selectedNewCount > 0 ? `导入所选记忆（${fmtNum(selectedNewCount)} 条）` : (selectedKeys.length ? `重新核对所选来源（${fmtNum(selectedKeys.length)} 份）` : "导入所选来源"))}
          </button>
        </div>
      </div>
    `;

    const pathBStripHtml = hasEvents ? `
      <div class="ob-extract-strip" data-testid="onboarding-step4-extract">
        <div class="ob-es-copy">
          <strong>也可从 ${fmtNum(totalEvCnt)} 条本机记录中提取记忆</strong>
          <span>${esc(extractDisclosure)}</span><span role="status">${esc(ONBOARDING_STATE.extractStatusText||"")}</span>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="run-first-extract" ${ONBOARDING_STATE.extractRunning ? "disabled" : ""}>
          ${ONBOARDING_STATE.extractRunning ? "提炼中…" : "开始提取"}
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
              <strong>从已有记录提取记忆</strong>
              <span class="chip ok">已发现 ${fmtNum(totalEvCnt)} 条本机素材</span>
            </div>
            <p class="ob-cold-desc">${esc(extractDisclosure)}</p>
          </div>
          <button type="button" class="skc-text-link" data-ob-action="open-skills" data-skill-id="context-curator">自定义整理规则 →</button>
        </div>
        ${hasImportError ? `<div class="ob-err-inline" data-testid="onboarding-discover-error">暂未能扫描其他 AI 已有记忆：${esc(ai.error)}</div>` : ""}
        <div class="ob-cold-foot">
          <span role="status" class="ob-status-txt">${esc(ONBOARDING_STATE.extractStatusText || `提取结束后，可在「记忆全景」查看结果。`)}</span>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            ${ai.loading ? `<span class="chip">正在查找助手记忆…</span>` : !ai.loaded ? "" : `<button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="rescan-agent-memories">${hasImportError ? "重试扫描其他 AI 记忆" : "重新查找助手记忆"}</button>`}
            <button type="button" class="md-btn ${extractBtnCls} md-btn--compact" data-ob-action="run-first-extract" ${ONBOARDING_STATE.extractRunning ? "disabled" : ""}>
              ${ONBOARDING_STATE.extractRunning ? "提炼中…" : "开始提取"}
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
            <strong class="ob-ready-title">还没有可提取的记录</strong>
            <p class="ob-ready-desc">选择有权使用的数据源，确认记录已同步后再试。也可以先跳过。</p>
          </div>
        </div>
        ${ai.loaded ? `<div class="ob-ready-foot">
          <span class="ob-status-txt">没有找到可导入的助手记忆。</span>
          <button type="button" class="md-btn md-btn--text md-btn--compact" data-ob-action="rescan-step4">重新查找</button>
        </div>` : ""}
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
            <p class="ob-ready-desc">本机已有 ${fmtNum(Number(sum.active_memories || 0) + Number(sum.active_decisions || 0))} 条活跃记忆与决策。手动连接的本机助手可检索允许的记录。</p>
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
          <span class="ob-tel-inline-sub">默认关闭。加入后会发送匿名使用统计和脱敏错误报告，包括崩溃时的调用栈。你可以先查看示例，稍后也能在设置里更改。</span>
        </div>
        <button type="button" class="skc-text-link" data-ob-action="toggle-telemetry-preview"
          aria-expanded="${ONBOARDING_STATE.telemetryShowPreview}"
          ${ONBOARDING_STATE.telemetryShowPreview ? 'aria-controls="ob-telemetry-preview"' : ""}>${ONBOARDING_STATE.telemetryShowPreview ? "收起示例" : "查看将发送的数据示例"}</button>
      </div>
      ${ONBOARDING_STATE.telemetryCurrent && !ONBOARDING_STATE.telemetryChanged && !ONBOARDING_STATE.telemetryEnvDisabled
        ? `<span class="ob-status-txt">${esc(ONBOARDING_STATE.telemetryCurrent)}。直接完成将保留原设置。</span>` : ""}
      ${ONBOARDING_STATE.telemetryError ? `<div role="alert" class="ob-err-inline">${esc(ONBOARDING_STATE.telemetryError)}</div>` : ""}
      <div class="ob-tel-choices" role="group" aria-label="是否参与体验改进计划">
        ${ONBOARDING_STATE.telemetryEnvDisabled ? `
          <span class="chip">已通过环境变量强制关闭体验改进计划</span>
        ` : `
          <button type="button" class="md-btn ${ONBOARDING_STATE.telemetryChoice === true ? "md-btn--filled" : "md-btn--outlined"} md-btn--compact" data-ob-action="set-telemetry-choice" data-choice="yes" aria-pressed="${ONBOARDING_STATE.telemetryChoice === true}" ${ONBOARDING_STATE.telemetrySaving ? "disabled" : ""}>${ONBOARDING_STATE.telemetryChoice === true ? "✓ " : ""}加入体验改进计划</button>
          <button type="button" class="md-btn ${ONBOARDING_STATE.telemetryChoice === false ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-ob-action="set-telemetry-choice" data-choice="no" aria-pressed="${ONBOARDING_STATE.telemetryChoice === false}" ${ONBOARDING_STATE.telemetrySaving ? "disabled" : ""}>${ONBOARDING_STATE.telemetryChoice === false ? "✓ " : ""}暂不参与</button>
        `}
      </div>
      ${ONBOARDING_STATE.telemetryShowPreview ? `
        <div id="ob-telemetry-preview" class="tel-preview-panel" style="margin-top:8px;">
          <div class="md-seg tel-preview-seg" role="group" aria-label="查看上报示例">
            <button type="button" class="md-seg-btn ${obTelTab === "usage" ? "on" : ""}" data-ob-action="set-telemetry-preview-tab" data-tab="usage" aria-pressed="${obTelTab === 'usage'}">使用统计示例</button>
            <button type="button" class="md-seg-btn ${obTelTab === "error" ? "on" : ""}" data-ob-action="set-telemetry-preview-tab" data-tab="error" aria-pressed="${obTelTab === 'error'}">脱敏报错堆栈示例</button>
          </div>
          <pre class="fb-diag-pre">${esc(obTelTab === "error" ? (ONBOARDING_STATE.telemetryErrorPreviewJson || "正在生成脱敏报错示例…") : (ONBOARDING_STATE.telemetryPreviewJson || "正在生成本机示例…"))}</pre>
        </div>
      ` : ""}
    </div>
  `;

  const finishPrimary = isBlankEnvironment || hasImportError || hasMemories;
  const finishBtnClass = finishPrimary ? "md-btn--filled" : "md-btn--tonal";
  const finishBtnLabel = "进入工作台 →";

  return {
    bodyHtml: `
      <h1 class="ob-h1">${isBlankEnvironment ? "从下一段对话开始" : "选择怎样准备记忆"}</h1>
      <p class="ob-lead">${isBlankEnvironment ? "开启数据源后，就能在工作台查看原文。接入助手是可选的。" : "可以从已有助手导入记忆，也可以先查看本机的记录，再决定是否提取。"}</p>
      ${mainFlowHtml}
      ${!ai.loaded && !ai.loading ? `<div class="ob-ready-foot" data-testid="onboarding-import-choice">
        <span class="ob-status-txt">已有助手记忆？点击后只读查找本机助手的记忆文件，导入前可逐项选择。</span>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="rescan-agent-memories">查找可导入的记忆</button>
      </div>` : ""}
      ${previewHtml}
      ${renderFirstLookup("onboarding")}
      ${autostartHtml}
      ${telemetryHtml}
    `,
    footHtml: `
      <div style="display:flex;gap:8px;align-items:center;">
        <button type="button" class="md-btn md-btn--outlined" data-ob-action="go-step" data-step="3">← 上一步</button>
      </div>
      <button type="button" class="md-btn ${finishBtnClass}" data-ob-action="finish" ${ONBOARDING_STATE.telemetrySaving ? "disabled" : ""}>${ONBOARDING_STATE.telemetrySaving ? "正在保存…" : finishBtnLabel}</button>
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
      <button type="button" class="ob-st ${cls}" data-ob-action="go-step" data-step="${s.n}" ${s.n===step?'aria-current="step"':""}>
        <span class="ob-st-n">${s.n < step ? "✓" : s.n}</span>
        <span>${esc(s.label)}</span>
      </button>
    `;
  }).join("");

  let bodyHtml = "";
  let footHtml = "";

  if (step === 1) {
    bodyHtml = `
      <h1 class="ob-h1">换个助手，也能接着上次的决定做</h1>
      <p class="ob-lead">选好想保留的对话、网页或录音。Raw Memory 在本机整理原文，把重要决定写成你能直接编辑的 Markdown 文件。</p>
      <section class="ob-example" aria-label="示例，使用虚构记录">
        <div class="ob-sources">
          <h2>湿地展览 <span>示例 · 两条原始记录</span></h2>
          <ol>
            <li>
              <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4 19V6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H8l-4 3ZM8 9h8m-8 4h5"/></svg>
              <div><small>6 月 3 日 · AI 对话</small><p>展板先定在 6 月 8 日交稿。</p></div>
            </li>
            <li>
              <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4 10v4m4-8v12m4-16v20m4-15v10m4-7v4"/></svg>
              <div><small>6 月 5 日 · 会议录音</small><p>印厂改了排期，确认改到 6 月 11 日。</p></div>
            </li>
          </ol>
        </div>
        <div class="ob-sample">
          <div aria-live="polite">
            <div id="ob-sample-answer">
              <small>在新会话里问</small>
              <h2>展板最后定在哪天交稿？</h2>
              <p><strong>6 月 11 日。</strong> 印厂调整了排期，会上确认交稿日期推迟了三天。</p>
            </div>
            <div id="ob-sample-memory" hidden>
              <small>示例文件 · 交稿安排.md</small>
              <pre># 湿地展览 · 展板交稿
- 定稿日期为 6 月 11 日
- 6 月 5 日确认，原定 6 月 8 日
- 原因是印厂调整排期</pre>
            </div>
          </div>
          <button type="button" class="ob-proof" data-ob-action="sample-view" aria-controls="ob-sample-memory" aria-expanded="false">查看 Markdown 原文</button>
        </div>
      </section>
      <div class="ob-access-note">
        <svg aria-hidden="true" viewBox="0 0 24 24"><rect x="5" y="10" width="14" height="11" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/></svg>
        <p>你来选择数据源和接入的助手。可用 <code>SKILL.md</code> 查看调用规则。使用云端模型时，获准读取的片段可能发送给模型服务商。</p>
      </div>
    `;
    footHtml = `
      <span class="ob-foot-hint">可以先跳过，稍后在设置中重新打开引导。</span>
      <button type="button" class="md-btn md-btn--filled" data-ob-action="go-step" data-step="2">选择数据源 →</button>
    `;
  } else if (step === 2) {
    bodyHtml = `
      <h1 class="ob-h1">选择要保留的原始记录</h1>
      <p class="ob-lead">选择要采集的来源。开启后，手动连接的本机 Agent 可以使用新记录。你可以随时暂停采集或断开连接。</p>

      <div class="ob-src-grid">
        <div class="ob-src-card ${aiChatCnt > 0 ? "is-ready" : ""}">
          <div class="ob-src-top">
            <strong class="ob-src-title">本机 AI 历史对话</strong>
            <span class="chip ${aiChatCnt > 0 ? "ok" : ""}">${aiChatCnt > 0 ? `✓ 已发现 ${fmtNum(aiChatCnt)} 条` : "尚无记录"}</span>
          </div>
          <p class="ob-src-desc">同步会导入近 14 天的 Codex、Claude Code 和 Antigravity 等会话，保留原话和时间。</p>
          <div class="ob-src-foot">
            <button class="skc-text-link" type="button" data-ob-action="jump-tab" data-tab="channels" data-channel="ai_chat">查看范围</button>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ob-action="sync-ai-chat" ${ONBOARDING_STATE.syncingAiChat ? "disabled" : ""}>${ONBOARDING_STATE.syncingAiChat ? "同步中…" : "同步近 14 天"}</button>
          </div>
        </div>

        <div class="ob-src-card">
          <div class="ob-src-top">
            <strong class="ob-src-title">浏览器阅读插件</strong>
            <span class="chip">选配 · 1 分钟</span>
          </div>
          <p class="ob-src-desc">安装扩展后，按你的设置保留读过的页面、摘录和笔记。可以排除指定网站。</p>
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
          <p class="ob-src-desc">选择一个 Markdown 目录，让接入的助手能在权限范围内引用笔记。</p>
          <div class="ob-src-foot">
            <span class="ob-src-note">原文件完全归你所有</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="knowledge">${sum.vault_bound ? "去知识库看看" : "去绑定目录"}</button>
          </div>
        </div>

        <div class="ob-src-card">
          <div class="ob-src-top">
            <strong class="ob-src-title">更多来源</strong>
            <span class="chip">选配</span>
          </div>
          <p class="ob-src-desc">连接日历、GitHub 或本地文件，按需选择账号、目录和同步范围。</p>
          <div class="ob-src-foot">
            <span class="ob-src-note">随时可按需开启</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="plugins">选择来源</button>
          </div>
        </div>
      </div>

      ${_obRenderStep2PermissionsHtml()}
    `;
    footHtml = `
      <button type="button" class="md-btn md-btn--outlined" data-ob-action="go-step" data-step="1">← 上一步</button>
      <button type="button" class="md-btn md-btn--filled" data-ob-action="go-step" data-step="3">接入助手 →</button>
    `;
  } else if (step === 3) {
    bodyHtml = `
      <h1 class="ob-h1">选择要接入的助手</h1>
      <p class="ob-lead">接入后，助手可以按需读取原文和 Markdown 记忆，也可能按自身设置将片段发送给模型服务。你可以随时断开连接。</p>

      <div class="ob-ag-grid" data-testid="onboarding-clients-grid">
        ${showClients.length ? showClients.map((c) => {
          const busy = ONBOARDING_STATE.installingClientId === c.id;
          return `
            <div class="ob-ag-card ${c.connected ? "is-connected" : ""}" data-client-id="${esc(c.id)}">
              <div style="min-width:0;">
                <div class="ob-ag-name">${esc(c.name || c.id)}</div>
                <div class="ob-ag-sub">${c.connected ? "已接入 · 可按需查询原文和记忆" : (c.installed || c.detected ? "已检测到 · 接入会写入配置" : "支持一键写入配置")}</div>
              </div>
              ${c.connected
                ? `<span class="chip ok">✓ 已接入</span>`
                : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-ob-action="install-agent" aria-label="一键接入 ${esc(c.name || c.id)}" data-client-id="${esc(c.id)}" data-client-name="${esc(c.name || c.id)}" ${busy ? "disabled" : ""}>${busy ? "接入中…" : "一键接入"}</button>`}
            </div>
          `;
        }).join("") : `<div class="ob-empty-note">正在扫描本机已安装的 AI 客户端…也可以直接复制下方开放规范给任意 AI 使用。</div>`}
      </div>

      ${detectedClients.length > 0 && otherClients.length > 0 ? `
        <div class="ob-clients-more">
          <button type="button" class="skc-text-link" data-ob-action="toggle-all-clients" aria-expanded="${ONBOARDING_STATE.showAllClients}">
            ${ONBOARDING_STATE.showAllClients ? "收起未安装的客户端" : `查看其余 ${fmtNum(otherClients.length)} 个支持一键接入的 AI 客户端`}
          </button>
        </div>
      ` : ""}

      <div class="ob-skill-expose">
        <div>
          <strong class="ob-se-title">给其他助手的调用规则（SKILL.md）</strong>
          <div class="ob-se-sub">先查看助手会如何查询和整理记忆，再决定是否复制给它。复制规则不会复制你的个人记录。</div>
        </div>
        <div class="ob-se-acts">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="open-skills" data-skill-id="raw-memory">浏览规范</button>
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ob-action="copy-skill" data-skill-id="raw-memory">一键复制 SKILL.md</button>
        </div>
      </div>

      <div class="ob-cloud-strip">
        <span>网页版和云端助手需单独授权。</span>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="jump-tab" data-tab="agents" data-sub="remote">前往云端 AI 接入 →</button>
      </div>
    `;
    footHtml = `
      <button type="button" class="md-btn md-btn--outlined" data-ob-action="go-step" data-step="2">← 上一步</button>
      <button type="button" class="md-btn md-btn--filled" data-ob-action="go-step" data-step="4">${connectedCnt > 0 ? "准备记忆 →" : "暂不接入 →"}</button>
    `;
  } else {
    const s4 = _obRenderStep4Html(sum, totalEvCnt);
    bodyHtml = s4.bodyHtml;
    footHtml = s4.footHtml;
  }

  const same=host.dataset.activeStep===String(step);
  const previous=same && host.contains(document.activeElement)?document.activeElement:null;
  const previousFocus=previous?.dataset.obAction;
  const position=same?(host.querySelector(".ob-body")?.scrollTop||0):0;
  const showingFile=same && host.querySelector('[data-ob-action="sample-view"]')?.getAttribute("aria-expanded")==="true";
  host.dataset.activeStep=step;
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
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ob-action="skip">${ONBOARDING_STATE.completed ? "关闭引导" : "跳过引导"}</button>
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
  if (showingFile) host.querySelector('[data-ob-action="sample-view"]')?.click();
  const heading=host.querySelector(".ob-h1");
  if (heading) heading.tabIndex=-1;
  const restored=(previousFocus || previous?.dataset.obImpSource) &&
    Array.from(host.querySelectorAll("[data-ob-action], [data-ob-imp-source]")).find(node=>
    node.dataset.choice===previous.dataset.choice && node.dataset.obImpSource===previous.dataset.obImpSource &&
    node.dataset.skillId===previous.dataset.skillId && node.dataset.channel===previous.dataset.channel &&
    node.dataset.obAction===previousFocus && node.dataset.step===previous.dataset.step &&
    node.dataset.clientId===previous.dataset.clientId && node.dataset.tab===previous.dataset.tab &&
    node.dataset.permKey===previous.dataset.permKey && !node.disabled);
  const body=host.querySelector(".ob-body");
  if (body) body.scrollTop=position;
  if (!same || previous) (restored||heading)?.focus({preventScroll:true});
}
