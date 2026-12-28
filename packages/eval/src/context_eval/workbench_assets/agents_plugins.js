// ==================== Connect Agents Studio & Unified Connect Hub (REC-213) ====================
function _getChubState() {
  if (typeof CONNECT_HUB_STATE !== "undefined" && CONNECT_HUB_STATE) {
    return CONNECT_HUB_STATE;
  }
  if (!window.__RM_CONNECT_HUB_STATE) {
    window.__RM_CONNECT_HUB_STATE = {
      loaded: false,
      loading: false,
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
      hygieneBusy: false,
      layerBusyKey: "",
      injectionPreview: null,
      memoryImport: null,
    };
  }
  return window.__RM_CONNECT_HUB_STATE;
}

const _CHUB_CLOUD_PRESET_DEFAULTS = [
  {
    id: "grok",
    name: "Grok / Grok Bot",
    vendor: "xAI",
    protocol: "Remote MCP · OAuth 2.1 / Bearer",
    setup_url: "https://grok.com/connectors",
    default_scopes: ["memories:read", "knowledge:read"],
    steps: [
      "打开 grok.com/connectors 添加 Custom Remote MCP 连接器。",
      "粘贴上方 HTTPS /mcp 入口地址，并填入右侧一键生成的专属访问密钥。",
    ],
  },
  {
    id: "meta_muse",
    name: "Meta Muse",
    vendor: "Meta",
    protocol: "Remote MCP · OAuth 2.1 / Bearer",
    setup_url: "",
    default_scopes: ["memories:read", "knowledge:read"],
    steps: [
      "在 Meta Muse 连接器或 MCP 扩展设置中新增远程 MCP 服务器。",
      "填写上方 HTTPS /mcp 入口地址，使用 OAuth 2.1 授权或专属访问密钥。",
    ],
  },
  {
    id: "claude_ai",
    name: "Claude.ai (Web / iOS)",
    vendor: "Anthropic",
    protocol: "Remote MCP · OAuth 2.1",
    setup_url: "https://claude.ai/settings/connectors",
    default_scopes: ["memories:read", "knowledge:read", "memories:write"],
    steps: [
      "在 claude.ai/settings/connectors 点击 Add custom connector。",
      "填入上方 HTTPS /mcp 地址，按引导完成本机 OAuth 2.1 一键同意或填入专属访问密钥。",
    ],
  },
  {
    id: "chatgpt",
    name: "ChatGPT Connectors",
    vendor: "OpenAI",
    protocol: "Remote MCP · OAuth 2.1",
    setup_url: "https://chatgpt.com/#settings/Connectors",
    default_scopes: ["memories:read", "knowledge:read"],
    steps: [
      "进入 ChatGPT Settings → Connectors 添加自定义 MCP 连接器。",
      "粘贴上方 HTTPS /mcp 地址并完成 OAuth 2.1 授权或配置专属访问密钥。",
    ],
  },
];

const _CHUB_SCOPE_LABELS = {
  "memories:read": "记忆读取",
  "knowledge:read": "知识库读取",
  "memories:write": "记忆写入",
};

const _CHUB_REMOTE_TOOL_LABELS = {
  recall_memory: "召回记忆",
  expand_evidence: "查看原始出处",
  remember: "写入记忆",
  search_knowledge_vault: "检索知识库",
};

const _CHUB_REMOTE_STATUS_LABELS = {
  ok: "成功",
  success: "成功",
  scope_denied: "权限不足",
  blocked_tool: "已拦截",
  unauthorized: "未授权",
  error: "调用失败",
  rate_limited: "频率受限",
};

const _AG_MEM_KIND_LABELS = {
  fact: "事实",
  preference: "偏好",
  decision: "决策",
  procedure: "常驻原则",
  workflow: "工作流",
  commitment: "承诺",
  episode_note: "情景笔记",
  project_context: "项目背景",
  person: "人物",
  memory: "记忆",
};

const _CHUB_PRESET_LABELS = {
  grok: "Grok",
  meta_muse: "Meta Muse",
  claude_ai: "Claude.ai",
  chatgpt: "ChatGPT",
  instinct: "Instinct",
  custom: "自定义",
};

function _formatCloudProtocolLabel(rawProtocol, fallback) {
  const s = String(rawProtocol || "").trim();
  if (!s) return fallback || "Remote MCP · OAuth 2.1";
  const lower = s.toLowerCase();
  if (lower === "remote_mcp" || lower === "remote-mcp" || lower === "mcp") {
    return fallback || "Remote MCP · OAuth 2.1";
  }
  if (lower === "portable_brief" || lower === "portable-brief") {
    return "便携上下文包";
  }
  return s;
}

function _formatGrantPresetBadge(presetSlug, grantLabel) {
  const raw = String(presetSlug || "").trim();
  if (!raw) return "";
  const friendly = _CHUB_PRESET_LABELS[raw.toLowerCase()] || raw;
  const lblNorm = String(grantLabel || "").toLowerCase();
  if (lblNorm && (lblNorm.includes(friendly.toLowerCase()) || lblNorm.includes(raw.toLowerCase()))) {
    return "";
  }
  return friendly;
}

function _formatInstallError(errItem) {
  if (typeof errItem === "string") return errItem;
  if (errItem && typeof errItem === "object") {
    const cid = errItem.client_id ? String(errItem.client_id) : "";
    const msg = errItem.error || errItem.message || "";
    if (cid && msg) return `${cid}: ${msg}`;
    if (msg) return String(msg);
    if (cid) return cid;
  }
  return "未知错误";
}

function _formatScopeSummary(raw) {
  const s = String(raw || "").trim();
  if (!s) return "记忆 · 知识库 · Vault T1";
  return s.replace(/\s*\+\s*/g, " · ");
}

async function _chubCopyText(text, successMsg) {
  const val = String(text || "");
  if (!val) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(val);
      showToast(successMsg || "已复制到剪贴板");
      return true;
    }
  } catch (_) {}
  showToast("浏览器限制剪贴板权限，请手动复制");
  return false;
}

const _AP_LOCAL_SEQ = {};
let _agentsAbortCtrl = null;
let _pluginsAbortCtrl = null;
let _connectorFeedsAbortCtrl = null;
let _cmdkAbortCtrl = null;
let _injectionPreviewSeq = 0;
let _injectionPreviewAbortCtrl = null;
let _registryPrefetchSeq = 0;

function _apNextSeq(key) {
  if (typeof _nextReqSeq === "function") return _nextReqSeq(key);
  _AP_LOCAL_SEQ[key] = (_AP_LOCAL_SEQ[key] || 0) + 1;
  return _AP_LOCAL_SEQ[key];
}

function _apIsLatestSeq(key, seq) {
  if (typeof _isLatestReqSeq === "function") return _isLatestReqSeq(key, seq);
  return _AP_LOCAL_SEQ[key] === seq;
}

function _apFormatErrorDetail(rawDetail) {
  if (typeof rawDetail === "string" && rawDetail.trim()) return rawDetail.trim();
  if (Array.isArray(rawDetail)) {
    const msgs = rawDetail
      .map((item) => (item && typeof item === "object" ? (item.msg || item.message || "") : String(item || "")))
      .map((s) => String(s || "").trim())
      .filter(Boolean);
    if (msgs.length) return msgs.join("；");
  }
  return "";
}

function _apErrMsg(err, fallback) {
  const status = err && Number(err.status || 0);
  const body = err && err.body && typeof err.body === "object" ? err.body : null;
  const bodyDetail = body ? _apFormatErrorDetail(body.detail ?? body.error ?? body.message) : "";
  if (bodyDetail) {
    if (status && Array.isArray(body && body.detail)) return `${bodyDetail} (${status})`;
    return bodyDetail;
  }
  if (err && typeof err.detail === "string" && err.detail.trim() && !err.detail.includes("[object Object]")) {
    return err.detail.trim();
  }
  if (err && typeof err.message === "string" && err.message.trim() && !err.message.includes("[object Object]")) {
    return err.message.trim();
  }
  if (status) return `${fallback || "请求失败"} (${status})`;
  return fallback || "请求失败";
}

async function _apFetchJson(url, opts) {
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
  const res = fetchOpts ? await fetch(url, fetchOpts) : await fetch(url);
  if (!res || !res.ok) {
    let body = null;
    try { if (res && typeof res.json === "function") body = await res.json(); } catch (_) {}
    const detail = (body && typeof body === "object")
      ? _apFormatErrorDetail(body.detail ?? body.error ?? body.message)
      : "";
    const status = res ? Number(res.status || 0) : 0;
    const err = new Error(detail ? `HTTP ${status}: ${detail}` : `HTTP ${status}`);
    err.status = status;
    err.detail = detail;
    err.body = body;
    throw err;
  }
  return res.json();
}

async function loadAgents(forceRefresh) {
  const seq = _apNextSeq("agents");
  if (_agentsAbortCtrl) {
    try { _agentsAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _agentsAbortCtrl = ctrl;
  try {
    const url = forceRefresh ? "/api/agents/status?refresh=true" : "/api/agents/status";
    const data = await _apFetchJson(url, ctrl ? { signal: ctrl.signal } : {});
    if (!_apIsLatestSeq("agents", seq)) return;
    if (!data || !Array.isArray(data.clients)) throw new Error("Missing client list");
    for (const old of _localAgentClients()) {
      _agentClientChecks.get(old)?.ctrl.abort();
      _agentClientChecks.delete(old);
    }
    _getChubState().localLoadError = false;
    STATE.agents = data;
    if (typeof loadConnectOverview === "function") {
      await loadConnectOverview(true);
    }
    if (!_apIsLatestSeq("agents", seq)) return;
    renderAgents();
    if (STATE.tab === "today" && typeof renderToday === "function") renderToday();
    renderSidebar();
  } catch (err) {
    if (err && err.name === "AbortError") return;
    if (!_apIsLatestSeq("agents", seq)) return;
    _getChubState().localLoadError = true;
    renderAgents();
  }
}

async function installAllDetectedAgents() {
  const chub = _getChubState();
  if (chub.installingAll) return;
  chub.installingAll = true;
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/local/install-all", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const cnt = Number(data.installed_count || 0);
    const errs = Array.isArray(data.errors) ? data.errors : [];
    await loadAgents(true);
    if (cnt > 0) {
      showToast(`已轻量接入 ${cnt} 个本机 Agent（请在客户端新会话中验证）`);
    } else if (errs.length > 0) {
      showToast("部分 Agent 接入异常：" + _formatInstallError(errs[0]));
    } else {
      showToast("已检测到的本机 Agent 均已处于最新接入状态");
    }
  } catch (err) {
    showToast("批量接入失败，请重新检测并逐个检查客户端设置。");
  } finally {
    chub.installingAll = false;
    renderAgents();
  }
}

async function toggleCleanRoomPause() {
  const chub = _getChubState();
  if (chub.hygieneBusy) return;
  const ovLocal = (chub.overview && chub.overview.local) || null;
  const isPaused = Boolean((ovLocal && ovLocal.paused) || (STATE.agents && STATE.agents.paused));
  _clearAgentTest();
  chub.hygieneBusy = true;
  renderAgents();
  try {
    const ep = isPaused ? "/api/v1/connect/local/resume" : "/api/v1/connect/local/pause";
    const data = await _apFetchJson(ep, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    await loadAgents(true);
    if (isPaused) {
      const cnt = (data.restored_clients || []).length;
      showToast(cnt > 0 ? `已恢复 ${cnt} 个客户端的记忆接入` : "已恢复记忆接入");
    } else {
      const freed = Number(data.freed_tokens || 0);
      showToast(`已暂停向 Agent 提供记忆${freed ? `（释放 ~${fmtNum(freed)} tokens）` : ""}。采集设置不变`);
    }
  } catch (err) {
    showToast("切换暂停状态失败：" + String(err.message || err));
  } finally {
    chub.hygieneBusy = false;
    renderAgents();
  }
}

async function slimDownAgents(clientId, clientName) {
  const chub = _getChubState();
  if (chub.hygieneBusy) return;
  chub.hygieneBusy = true;
  renderAgents();
  try {
    const payload = clientId ? { client_id: clientId, all: false } : { all: true };
    const data = await _apFetchJson("/api/v1/connect/local/slim-down", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    await loadAgents(true);
    const saved = Number(data.saved_tokens || 0);
    if (clientId) {
      showToast(`已将 ${clientName || clientId} 切换为轻量模式（节省 ~${fmtNum(saved)} tokens，已保留原配置备份）`);
    } else {
      const cnt = Number(data.slimmed_count || (data.slimmed_ids || []).length || 0);
      showToast(cnt > 0 ? `已为 ${cnt} 个客户端切换轻量模式（共节省 ~${fmtNum(saved)} tokens）` : "全部客户端已处于轻量状态");
    }
  } catch (err) {
    showToast("切换轻量模式失败：" + String(err.message || err));
  } finally {
    chub.hygieneBusy = false;
    renderAgents();
  }
}

async function toggleAgentClientLayer(clientId, layer, nextVal) {
  const chub = _getChubState();
  const busyKey = `${clientId}:${layer}`;
  if (!clientId || chub.layerBusyKey) return;
  chub.layerBusyKey = busyKey;
  _clearAgentTest();
  renderAgents();
  try {
    const body = { client_id: clientId };
    if (layer === "skills") {
      body.skills_mode = nextVal || "none";
    } else if (layer === "mcp") {
      body.mcp_profile = nextVal || null;
    } else if (layer === "hook") {
      body.hook = nextVal === "1";
    } else if (layer === "rule") {
      body.rule = nextVal === "1";
    }
    const data = await _apFetchJson("/api/v1/connect/local/layers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    await loadAgents(true);
    if (layer === "mcp") chub.testProfile = nextVal === "brief" ? "brief" : "";
    const peers = Array.isArray(data.shared_rule_affected_peers) ? data.shared_rule_affected_peers : [];
    const peerHint = peers.length ? `（共享规则文件同时作用于 ${peers.join(", ")}）` : "";
    showToast(layer === "mcp" && nextVal === "brief"
      ? "已设为只读简报。请重新启动客户端以应用配置。"
      : `已更新接入分层${peerHint}`);
  } catch (err) {
    showToast("更新分层失败：" + String(err.message || err));
  } finally {
    chub.layerBusyKey = "";
    renderAgents();
  }
}

async function openClientInjectionPreview(clientId) {
  const chub = _getChubState();
  if (!clientId) return;
  const seq = ++_injectionPreviewSeq;
  if (_injectionPreviewAbortCtrl) {
    try { _injectionPreviewAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _injectionPreviewAbortCtrl = ctrl;
  chub.injectionPreview = { loading: true, clientId, data: null, error: "" };
  renderAgents();
  try {
    const data = await _apFetchJson(
      `/api/v1/connect/local/${encodeURIComponent(clientId)}/injection-preview`,
      ctrl ? { signal: ctrl.signal } : {},
    );
    if (seq !== _injectionPreviewSeq || !chub.injectionPreview || chub.injectionPreview.clientId !== clientId) return;
    chub.injectionPreview = { loading: false, clientId, data, error: "" };
  } catch (err) {
    if (
      (err && err.name === "AbortError")
      || seq !== _injectionPreviewSeq
      || !chub.injectionPreview
      || chub.injectionPreview.clientId !== clientId
    ) return;
    chub.injectionPreview = { loading: false, clientId, data: null, error: _apErrMsg(err, "读取注入原文失败") };
  } finally {
    if (_injectionPreviewAbortCtrl === ctrl) _injectionPreviewAbortCtrl = null;
  }
  if (seq !== _injectionPreviewSeq || !chub.injectionPreview || chub.injectionPreview.clientId !== clientId) return;
  renderAgents();
}

function closeClientInjectionPreview() {
  const chub = _getChubState();
  ++_injectionPreviewSeq;
  if (_injectionPreviewAbortCtrl) {
    try { _injectionPreviewAbortCtrl.abort(); } catch (_) {}
    _injectionPreviewAbortCtrl = null;
  }
  if (!chub.injectionPreview) return;
  chub.injectionPreview = null;
  renderAgents();
}

async function openAgentMemoryImportModal() {
  const chub = _getChubState();
  chub.memoryImport = {
    loading: true,
    importing: false,
    data: null,
    selected: {},
    authorized: false,
    result: null,
    error: "",
  };
  renderAgents();
  await discoverAgentMemories();
}

function closeAgentMemoryImportModal() {
  const chub = _getChubState();
  if (!chub.memoryImport) return;
  chub.memoryImport = null;
  renderAgents();
}

async function discoverAgentMemories() {
  const chub = _getChubState();
  const mi = chub.memoryImport || {
    loading: true,
    importing: false,
    data: null,
    selected: {},
    authorized: false,
    result: null,
    error: "",
  };
  mi.loading = true;
  mi.error = "";
  mi.result = null;
  mi.authorized = false;
  chub.memoryImport = mi;
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/agent-memories/discover");
    if (data && data.ok === false) {
      throw new Error(data.detail || data.error || "扫描其他 Agent 记忆失败");
    }
    const sel = {};
    const sources = Array.isArray(data.sources) ? data.sources : [];
    for (const s of sources) {
      if (s && s.source_key && Number(s.new_entry_count || 0) > 0) {
        sel[s.source_key] = true;
      }
    }
    mi.data = data;
    mi.selected = sel;
    mi.loading = false;
  } catch (err) {
    mi.loading = false;
    mi.error = String((err && err.message) || err || "扫描失败");
  }
  renderAgents();
}

async function runAuthorizedAgentMemoryImport() {
  const chub = _getChubState();
  const mi = chub.memoryImport;
  if (!mi || mi.importing) return;
  const keys = Object.entries(mi.selected || {})
    .filter(([, checked]) => Boolean(checked))
    .map(([k]) => k);
  if (!keys.length) {
    showToast("请先勾选至少一个记忆来源");
    return;
  }
  if (!mi.authorized) {
    showToast("请先勾选授权确认后再导入");
    return;
  }
  mi.importing = true;
  mi.error = "";
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/agent-memories/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ authorized: true, source_keys: keys }),
    });
    if (data && data.ok === false) {
      throw new Error(data.detail || data.error || "导入失败");
    }
    mi.result = data;
    mi.importing = false;
    const sum = data.summary || {};
    showToast(`导入完成：新增 ${Number(sum.added || 0)}，跳过 ${Number(sum.skipped || 0)}，冲突待核 ${Number(sum.conflict || 0)}，失败 ${Number(sum.failed || 0)}`);
    if (typeof loadMemoryLibrary === "function") loadMemoryLibrary({ silent: true });
    if (typeof loadTodayPulse === "function") loadTodayPulse(true);
    if (typeof loadTimeline === "function") loadTimeline();
  } catch (err) {
    mi.importing = false;
    mi.error = String((err && err.message) || err || "导入失败");
    showToast("导入失败：" + mi.error);
  }
  renderAgents();
}

function _renderAgentMemoryImportModalHtml(chub) {
  const mi = chub && chub.memoryImport;
  if (!mi) return "";
  const data = mi.data || null;
  const sources = (data && Array.isArray(data.sources)) ? data.sources : [];
  const agents = (data && Array.isArray(data.agents)) ? data.agents : [];
  const totals = (data && data.totals) || {};
  const selectedKeys = Object.entries(mi.selected || {})
    .filter(([, checked]) => Boolean(checked))
    .map(([k]) => k);

  let bodyHtml = "";
  if (mi.loading) {
    bodyHtml = `<div class="chub-empty-note">正在只读扫描本机已接入 Agent 的长期记忆与项目记忆（不含原始聊天记录）…</div>`;
  } else if (mi.result) {
    const sum = mi.result.summary || {};
    const rows = Array.isArray(mi.result.results) ? mi.result.results : [];
    const statusMap = {
      added: { label: "新增", cls: "ok" },
      skipped: { label: "跳过", cls: "" },
      conflict: { label: "冲突待核", cls: "amber" },
      failed: { label: "失败", cls: "bad" },
    };
    bodyHtml = `
      <div class="ag-imp-kpis tnum">
        <div class="ag-imp-kpi is-ok"><strong>${fmtNum(sum.added || 0)}</strong><span>新增</span></div>
        <div class="ag-imp-kpi"><strong>${fmtNum(sum.skipped || 0)}</strong><span>跳过</span></div>
        <div class="ag-imp-kpi is-amber"><strong>${fmtNum(sum.conflict || 0)}</strong><span>冲突待核</span></div>
        <div class="ag-imp-kpi is-bad"><strong>${fmtNum(sum.failed || 0)}</strong><span>失败</span></div>
      </div>
      <div class="ag-imp-note">
        原始 Agent 记忆文件未被改动；外部 Agent 的推断保留来源标记且未自动视为本人确认。存在冲突的条目已标为「待核对」，未覆盖你已确认的记忆。
      </div>
      <div class="ag-imp-list">
        ${rows.map((r) => {
          const st = statusMap[r.status] || { label: r.status || "未知", cls: "" };
          return `
            <div class="ag-imp-res-row">
              <div class="ag-imp-res-head">
                <span class="chip ${st.cls}">${esc(st.label)}</span>
                <strong>${esc(r.title || "未命名记忆")}</strong>
                ${r.agent_name ? `<span class="chip">${esc(r.agent_name)}</span>` : ""}
                ${r.project ? `<span class="chip accent">${esc(r.project)}</span>` : ""}
              </div>
              <div class="ag-imp-res-sub">${esc(r.detail || r.reason || "")}${r.display_path ? ` · <span class="mono">${esc(r.display_path)}</span>` : ""}</div>
            </div>
          `;
        }).join("") || `<div class="chub-empty-note">本次未产生可展示的条目。</div>`}
      </div>
      <div class="ag-imp-foot">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="rescan-memory-import">重新扫描</button>
        <div style="display:flex;gap:8px;margin-left:auto;">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ag-action="jump-imported-memories">前往记忆全景查看</button>
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ag-action="close-memory-import">完成</button>
        </div>
      </div>
    `;
  } else {
    const agentPills = agents
      .filter((a) => Number(a.source_count || 0) > 0)
      .map((a) => `<span class="chub-scope-pill">${esc(a.agent_name)} · ${fmtNum(a.source_count)} 份 / ${fmtNum(a.entry_count)} 条</span>`)
      .join("");
    bodyHtml = `
      ${mi.error ? `<div class="chub-err-note">${esc(mi.error)}</div>` : ""}
      <div class="ag-imp-note">
        优先发现各 Agent 已保存的<strong>长期记忆</strong>与<strong>项目记忆</strong>（严格区分原始聊天记录），只读读取且绝不修改原文件。重复导入会自动跳过，冲突条目将标为待核且不覆盖已确认内容。
      </div>
      ${agentPills ? `<div class="chub-preview-summary tnum">${agentPills}</div>` : ""}
      ${sources.length ? `
        <div class="ag-imp-toolbar">
          <span class="tnum" style="font-size:12px;color:var(--muted);">已发现 ${fmtNum(totals.sources || sources.length)} 份记忆来源（共 ${fmtNum(totals.entries || 0)} 条，待新增 ${fmtNum(totals.new_entries || 0)} 条）</span>
          <div style="display:flex;gap:6px;">
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ag-action="imp-select-all">全选</button>
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-ag-action="imp-select-none">清空</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="rescan-memory-import">重新扫描</button>
          </div>
        </div>
        <div class="ag-imp-list">
          ${sources.map((s) => {
            const checked = Boolean((mi.selected || {})[s.source_key]);
            const samples = Array.isArray(s.sample_titles) ? s.sample_titles : [];
            const tsTxt = s.updated_at_ms && typeof fmtTimeShort === "function" ? fmtTimeShort(s.updated_at_ms) : "";
            return `
              <label class="ag-imp-src-row ${checked ? "is-checked" : ""}">
                <input type="checkbox" data-ag-imp-source="${esc(s.source_key)}" ${checked ? "checked" : ""} />
                <div class="ag-imp-src-main">
                  <div class="ag-imp-src-head">
                    <strong>${esc(s.title || s.display_path)}</strong>
                    <span class="chip">${esc(s.agent_name)}</span>
                    <span class="chip ${s.memory_tier === "long_term" ? "ok" : (s.memory_tier === "project" ? "accent" : "")}">${esc(s.tier_label || s.memory_tier)}</span>
                    ${s.project ? `<span class="chip">${esc(s.project)}</span>` : ""}
                    <span class="ag-imp-src-cnt tnum">${Number(s.new_entry_count || 0) > 0 ? `新增 ${fmtNum(s.new_entry_count)} / 共 ${fmtNum(s.entry_count)} 条` : `已导入 (${fmtNum(s.entry_count)} 条)`}</span>
                  </div>
                  <div class="ag-imp-src-path mono">${esc(s.display_path)}${tsTxt ? ` · 更新于 ${esc(tsTxt)}` : ""}</div>
                  ${samples.length ? `<div class="ag-imp-src-samples">${samples.map((t) => `<span class="ag-imp-sample">${esc(t)}</span>`).join("")}</div>` : ""}
                </div>
              </label>
            `;
          }).join("")}
        </div>
        <div class="ag-imp-auth-bar">
          <label class="ag-imp-auth-cb">
            <input type="checkbox" id="agImpAuthorizeCb" data-ag-imp-auth="1" ${mi.authorized ? "checked" : ""} />
            <span>我已确认上述导入范围，授权 Raw Memory 只读导入所选记忆（不修改原文件）</span>
          </label>
        </div>
        <div class="ag-imp-foot">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="close-memory-import">取消</button>
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ag-action="run-memory-import" ${(!mi.authorized || !selectedKeys.length || mi.importing) ? "disabled" : ""}>
            ${mi.importing ? "正在导入…" : `授权并导入所选记忆 (${fmtNum(selectedKeys.length)} 份)`}
          </button>
        </div>
      ` : (mi.error ? `
        <div class="ag-imp-foot">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="rescan-memory-import">重新扫描</button>
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ag-action="close-memory-import">关闭</button>
        </div>
      ` : `
        <div class="chub-empty-note">当前本机未发现其他 Agent 已保存的长期记忆或项目记忆文件。可在使用其他 Agent 积累记忆后点击「重新扫描」。</div>
        <div class="ag-imp-foot">
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="rescan-memory-import">重新扫描</button>
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-ag-action="close-memory-import">关闭</button>
        </div>
      `)}
    `;
  }

  return `
    <div id="agentMemoryImportModal" class="chub-preview-backdrop" role="dialog" aria-modal="true" aria-label="从其他 Agent 导入已有记忆" data-ag-action="close-memory-import">
      <div class="chub-preview-modal ag-imp-modal" data-ag-stop="1">
        <div class="chub-preview-head">
          <div>
            <strong class="chub-card-title">从其他 Agent 导入已有记忆</strong>
            <div class="chub-preview-sub">自动识别本机 Agent 积累的个人偏好、项目决策与工作习惯，迁移到 Raw Memory 统一管理</div>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="close-memory-import">关闭</button>
        </div>
        <div class="chub-preview-body">
          ${bodyHtml}
        </div>
      </div>
    </div>
  `;
}

async function startRemoteMcpServer() {
  const chub = _getChubState();
  if (chub.remoteBusy) return;
  const tunnelMode = chub.tunnelMode || "cloudflared";
  const customUrl = String(chub.customPublicUrl || "").trim();
  if (tunnelMode === "custom" && !/^https:\/\//i.test(customUrl)) {
    showToast("请输入以 https:// 开头的自定义公网域名");
    return;
  }
  chub.remoteBusy = true;
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/remote/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        tunnel_mode: tunnelMode,
        custom_public_url: tunnelMode === "custom" ? customUrl : "",
      }),
    });
    if (data && data.ok === false) {
      throw new Error(data.detail || data.error || (data.status && data.status.last_error) || "启动云端入口失败");
    }
    if (data.status && chub.overview) {
      chub.overview.remote = { ...(chub.overview.remote || {}), ...data.status };
    }
    if (typeof loadConnectOverview === "function") {
      await loadConnectOverview(true);
    }
    showToast("云端 MCP 入口已启动（仅开放允许共享的记忆与知识库）");
  } catch (err) {
    showToast("启动失败：" + String(err.message || err));
  } finally {
    chub.remoteBusy = false;
    renderAgents();
  }
}

async function stopRemoteMcpServer() {
  const chub = _getChubState();
  if (chub.remoteBusy) return;
  chub.remoteBusy = true;
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/remote/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (data.status && chub.overview) {
      chub.overview.remote = { ...(chub.overview.remote || {}), ...data.status };
    }
    if (typeof loadConnectOverview === "function") {
      await loadConnectOverview(true);
    }
    showToast("已停止云端 MCP 入口");
  } catch (err) {
    showToast("停止失败：" + String(err.message || err));
  } finally {
    chub.remoteBusy = false;
    renderAgents();
  }
}

async function mintRemoteMcpToken(presetId, presetName, scopesOverride) {
  const chub = _getChubState();
  if (chub.mintingPresetId) return;
  const pid = String(presetId || "custom").trim() || "custom";
  const label = String(presetName || "").trim() || (pid === "custom" ? "自定义云端 Agent" : pid);
  let scopes = Array.isArray(scopesOverride) && scopesOverride.length ? scopesOverride.slice() : null;
  if (!scopes) {
    const resolvedPresets = _resolveCloudPresets(chub.overview);
    const matched = resolvedPresets.find((p) => p && String(p.id || "").toLowerCase() === pid.toLowerCase());
    if (matched && Array.isArray(matched.default_scopes) && matched.default_scopes.length) {
      scopes = matched.default_scopes.slice();
    }
  }
  if (!scopes || !scopes.length) {
    scopes = ["memories:read", "knowledge:read"];
  }

  chub.mintingPresetId = pid;
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/remote/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        label,
        client_preset: pid,
        scopes,
      }),
    });
    if (!data || !data.token) {
      throw new Error((data && data.detail) || "生成访问密钥失败");
    }
    const rem = (chub.overview && chub.overview.remote) || {};
    chub.lastMintedToken = {
      id: (data.grant && data.grant.id) || "",
      token: String(data.token),
      label: (data.grant && data.grant.label) || label,
      client_preset: (data.grant && data.grant.client_preset) || pid,
      mcp_endpoint_url: data.mcp_endpoint_url || rem.mcp_endpoint_url || (rem.public_url ? `${rem.public_url.replace(/\/$/, "")}/mcp` : ""),
    };
    if (pid === "custom") {
      chub.customTokenLabel = "";
    }
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(String(data.token));
      }
    } catch (_) {}
    if (typeof loadConnectOverview === "function") {
      await loadConnectOverview(true);
    }
    showToast(`已为 ${chub.lastMintedToken.label} 生成专属访问密钥并复制（仅展示一次）`);
  } catch (err) {
    showToast("生成访问密钥失败：" + String(err.message || err));
  } finally {
    chub.mintingPresetId = "";
    renderAgents();
  }
}

async function revokeRemoteMcpGrant(grantId, label) {
  const chub = _getChubState();
  if (!grantId || chub.revokingGrantId) return;
  chub.revokingGrantId = grantId;
  renderAgents();
  try {
    await _apFetchJson(`/api/v1/connect/remote/grants/${encodeURIComponent(grantId)}`, {
      method: "DELETE",
    });
    if (chub.lastMintedToken && chub.lastMintedToken.id === grantId) {
      chub.lastMintedToken = null;
    }
    if (typeof loadConnectOverview === "function") {
      await loadConnectOverview(true);
    }
    showToast(`已立即吊销「${label || grantId}」的云端访问授权`);
  } catch (err) {
    showToast("吊销失败：" + String(err.message || err));
  } finally {
    chub.revokingGrantId = "";
    renderAgents();
  }
}

function _resetBriefPreview(chub) {
  chub.briefRequest = null;
  chub.briefManualCopy = false;
  chub.briefLoading = false;
  chub.briefResult = null;
}

async function exportPortableContextBrief(copy = false) {
  const chub = _getChubState();
  if (chub.tab !== "portable" || chub.briefLoading || chub.briefProject == null) return;
  const preview = chub.briefResult;
  if (copy && !preview) return;
  const target = chub.briefTarget || "generic_cloud";
  const preset = chub.briefPreset || "compact";
  const project = chub.briefProject || null;
  if (project && !_collectBriefProjects().includes(project)) {
    _resetBriefPreview(chub);
    renderAgents();
    showToast("请重新选择项目");
    return;
  }
  // A different choice, including changing away and back, invalidates late responses.
  const request = {
    preset, max_tokens: preset === "full" ? 4000 : 1500, project,
    target_agent: target, format: target === "agents_md" ? "agents_md" : "markdown",
  };
  chub.briefManualCopy = false;
  chub.briefRequest = request;
  chub.briefLoading = true;
  chub.briefResult = null;
  renderAgents();
  try {
    const data = await _apFetchJson("/api/v1/connect/brief/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    });
    if (chub.briefRequest !== request || chub.tab !== "portable") return;
    if (!data?.ok || data.scrubbed !== true || typeof data.markdown !== "string" || !data.markdown.trim()
        || (project && !data.project)) {
      throw new Error("未能核实导出范围，请重新生成。");
    }
    chub.briefResult = data;
    if (copy) {
      if (preview.markdown !== data.markdown || preview.project !== data.project) {
        showToast("内容有变化，请核对新预览后再复制");
      } else {
        chub.briefManualCopy = !(await _chubCopyText(data.markdown, "已复制简报"));
      }
    }
  } catch (err) {
    if (chub.briefRequest === request) showToast("未生成简报：" + String(err.message || err));
  } finally {
    if (chub.briefRequest === request) {
      chub.briefLoading = false;
      chub.briefRequest = null;
      renderAgents();
      const pre = document.querySelector("#tab-agents .chub-brief-pre");
      if (pre && chub.briefManualCopy) {
        pre.focus();
        window.getSelection()?.selectAllChildren(pre);
      } else {
        document.querySelector('#tab-agents [data-chub-action="copy-brief"]')?.focus();
      }
    }
  }
}

function _resolveCloudPresets(overview) {
  const serverList = (overview && Array.isArray(overview.cloud_presets)) ? overview.cloud_presets : [];
  const normKey = (raw) => String(raw || "").toLowerCase().replace(/[^a-z0-9]/g, "");
  const aliasMap = {
    grok: ["grok", "grokbot", "xai"],
    meta_muse: ["metamuse", "muse"],
    claude_ai: ["claudeai", "claude", "claudeweb"],
    chatgpt: ["chatgpt", "chatgptconnectors", "openai"],
  };
  return _CHUB_CLOUD_PRESET_DEFAULTS.map((def) => {
    const keys = aliasMap[def.id] || [normKey(def.id)];
    const hit = serverList.find((p) => p && keys.includes(normKey(p.id || p.name)));
    if (!hit) return def;
    const rawSteps = Array.isArray(hit.steps) && hit.steps.length ? hit.steps.slice(0, 3) : def.steps;
    const steps = rawSteps
      .map((st) => String(st || "")
        .replace(/`/g, "")
        .replace(/\s*\bshareable\b\s*的?/gi, "「允许共享」的")
        .replace(/仅开放\s*「允许共享」的\s*/g, "仅开放「允许共享」的")
        .trim())
      .filter(Boolean);
    const defaultScopes = Array.isArray(hit.default_scopes) && hit.default_scopes.length
      ? hit.default_scopes.map((s) => String(s || "").trim()).filter(Boolean)
      : (Array.isArray(def.default_scopes) ? def.default_scopes.slice() : ["memories:read", "knowledge:read"]);
    return {
      id: String(hit.id || def.id),
      name: String(hit.name || def.name),
      vendor: String(hit.vendor || def.vendor),
      protocol: _formatCloudProtocolLabel(hit.protocol, def.protocol),
      setup_url: String(hit.setup_url || def.setup_url || ""),
      default_scopes: defaultScopes,
      steps: steps.length ? steps : def.steps,
    };
  });
}

function _collectBriefProjects() {
  const names = new Set();
  if (typeof STATE !== "undefined" && STATE.project) names.add(String(STATE.project));
  const ovProjs = (typeof STATE !== "undefined" && STATE.overview && Array.isArray(STATE.overview.projects))
    ? STATE.overview.projects
    : [];
  ovProjs.forEach((p) => {
    const name = typeof p === "string" ? p : (p && p.project);
    if (name && name !== "unassigned") names.add(String(name));
  });
  const profs = (typeof STATE !== "undefined" && STATE.memAtlas && STATE.memAtlas.project_profiles)
    ? STATE.memAtlas.project_profiles
    : {};
  Object.keys(profs || {}).forEach((k) => {
    if (k && k !== "unassigned") names.add(String(k));
  });
  return Array.from(names).slice(0, 40);
}

// A refreshed client snapshot must never inherit a previous check, even for the same ID.
const _agentClientChecks = new WeakMap();
const _changingAgentClients = new Set();

function _localAgentClients() {
  const clients = STATE.agents?.clients;
  const fallback = _getChubState().overview?.local?.clients;
  return Array.isArray(clients) ? clients : (Array.isArray(fallback) ? fallback : []);
}

function _clientCheckMessage(client, result, check) {
  const failed = "未能验证连接。请刷新状态后重试。";
  if (result?.client_id !== client.id || result.host_verified !== false) return failed;
  if (result.status === "ready" && result.ok === true) {
    const mode = result.mode;
    if (!["cli", "brief", "lite", "compact", "full", "curator"].includes(mode)) return failed;
    const channel = client.channel_mode || "";
    const expected = channel === "cli" || channel.endsWith("_mcp")
      ? channel.replace(/_mcp$/, "") : client.layers?.mcp?.profile;
    if (expected && expected !== mode) return "配置已变化，请刷新状态后重新验证。";
    check.passed = true;
    const label = mode === "cli" ? "CLI" : `MCP · ${mode}`;
    return `${label} 配置与当前资料库匹配，已读到隔离样例。请在 ${client.name} 新会话中问「${_agentTrialQuestion}」，确认实际调用。`;
  }
  switch (result.status) {
    case "disconnected": return "连接已断开。请刷新状态，按需手动接入。";
    case "disabled": return "客户端已停用此连接，请检查客户端设置。";
    case "paused": return "本机接入已暂停，恢复后可重新验证。";
    case "configuration_error": return "无法确认配置，请检查客户端设置和资料库路径。";
    case "configuration_changed": return "配置已变化，请刷新状态后重新验证。";
    case "runtime_unavailable": return "本机运行环境不可用，请检查 Raw Memory 安装。";
    case "probe_failed": return "未能读取隔离样例，请检查本机服务后重试。";
    case "unsupported": return "暂不支持验证此配置，请在客户端新会话中手动核对。";
    default: return failed;
  }
}

async function verifyAgentClient(btn) {
  const client = _localAgentClients().find(c => c.id === btn.dataset.clientId);
  if (btn.disabled || !client?.connected || _agentClientChecks.get(client)?.pending) return;
  _getChubState().justInstalled = "";
  const ctrl = new AbortController();
  const check = { pending: true, ctrl };
  _agentClientChecks.set(client, check);
  renderAgents();
  const timer = setTimeout(() => ctrl.abort(), 30000);
  let result;
  try {
    result = await _apFetchJson(`/api/v1/connect/local/${encodeURIComponent(client.id)}/verify`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      signal: ctrl.signal, maxRetries: 0,
    });
  } catch (_) {
    // Transport errors can contain local paths. Only show the fixed, scoped messages.
  } finally {
    clearTimeout(timer);
  }
  if (_agentClientChecks.get(client) !== check || !_localAgentClients().includes(client)) return;
  check.pending = false;
  check.message = ctrl.signal.aborted ? "验证超时，请重试。" : _clientCheckMessage(client, result, check);
  renderAgents();
}

async function installAgentClient(clientId, name) {
  if (_changingAgentClients.has(clientId)) return;
  _changingAgentClients.add(clientId);
  renderAgents();
  try {
    await _apFetchJson("/api/agents/install", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        client_id: clientId,
        profile: "auto",
        install_rule: false,
        install_skills: true,
        install_hook: false,
      }),
    });
    await loadAgents(true);
    const current = _localAgentClients().find(c => c.id === clientId);
    if (_getChubState().localLoadError || !current?.connected) {
      showToast("配置已提交，请重新检测以确认接入状态。");
      return;
    }
    _getChubState().justInstalled = clientId;
    if (STATE.tab !== "agents") showToast(`已为 ${name} 写入配置。请在接入页验证连接。`);
  } catch (err) {
    showToast("未能写入接入配置，请检查客户端设置后重试。");
  } finally {
    _changingAgentClients.delete(clientId);
    renderAgents();
    if (STATE.tab === "agents" && _getChubState().justInstalled === clientId) {
      const row = Array.from(document.querySelectorAll("#tab-agents .ag-row")).find(r => r.dataset.clientId === clientId);
      row?.scrollIntoView?.({ block: "nearest" });
    }
  }
}

async function uninstallAgentClient(clientId, name) {
  if (_changingAgentClients.has(clientId)) return;
  _changingAgentClients.add(clientId);
  renderAgents();
  try {
    const data = await _apFetchJson("/api/agents/uninstall", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client_id: clientId }),
    });
    await loadAgents(true);
    if (_getChubState().justInstalled === clientId) _getChubState().justInstalled = "";
    if (STATE.agentsClientDetailOpen) delete STATE.agentsClientDetailOpen[clientId];
    showToast(Array.isArray(data.removed_layers) && data.removed_layers.includes("paused_connection")
      ? `已断开 ${name}。恢复其他助手时不会重新连接它。`
      : `已断开 ${name}。已发送的内容仍在原对话中。`);
  } catch (err) {
    showToast("断开失败：" + _apErrMsg(err, "断开失败"));
  } finally {
    _changingAgentClients.delete(clientId);
    renderAgents();
  }
}

async function runAgentDreamReindex() {
  try {
    const data = await _apFetchJson("/api/agents/dream/reindex", { method: "POST" });
    await loadAgents(true);
    const lines = (data.dream_status && data.dream_status.memory_index_lines) || 0;
    showToast(`已重建快速记忆目录（当前 ${lines} / 200 行）`);
  } catch (err) {
    showToast("重建失败：" + _apErrMsg(err, "重建失败"));
  }
}

function _agentTestProfile(clients) {
  const choice = _getChubState().testProfile;
  if (choice === "brief" || choice === "lite") return choice;
  return clients.some(c => c.layers?.mcp?.connected && c.layers.mcp.profile === "brief") ? "brief" : "lite";
}

function _clearAgentTest() {
  _getChubState().testRequest = null;
  STATE.agentsTest = null;
  STATE.agentsTesting = false;
}

async function runAgentHandshakeTest(scrollToPreview) {
  const select = document.getElementById("agentTestProfile");
  if (STATE.agentsTesting || !select || select.disabled) return;
  const chub = _getChubState();
  const request = Symbol();
  chub.testRequest = request;
  const profile = select.value;
  const includePack = profile === "lite" && !scrollToPreview;
  const inp = document.getElementById("agentPreviewQuery");
  if (inp) STATE.agentsPreviewQuery = inp.value;
  if (scrollToPreview) document.querySelector('[data-ag-fold="diagnostics"]')?.setAttribute("open", "");
  STATE.agentsTesting = true;
  renderAgents();
  if (scrollToPreview) {
    const qEl = document.getElementById("agentTestProfile");
    if (qEl && typeof qEl.scrollIntoView === "function") {
      qEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }
  try {
    const result = await _apFetchJson("/api/agents/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ...(includePack ? { query: STATE.agentsPreviewQuery || "", project: STATE.project || null } : {}),
        include_pack: includePack,
        profile,
      }),
    });
    if (request !== chub.testRequest) return;
    STATE.agentsTest = { ...result, pack_preview: includePack ? result.pack_preview : null };
    if (STATE.agentsTest && STATE.agentsTest.ok) {
      const hs = STATE.agentsTest.handshake || {};
      const tokHint = hs.total_schema_tokens ? ` · ~${fmtNum(hs.total_schema_tokens)} tokens` : "";
      showToast(`MCP 握手成功 · ${hs.tool_count || 0} 个工具就绪${tokHint}`);
    } else {
      showToast("MCP 握手异常，请查看下方错误详情");
    }
  } catch (err) {
    if (request === chub.testRequest) showToast("测试失败：" + String(err.message || err));
  } finally {
    if (request !== chub.testRequest) return;
    STATE.agentsTesting = false;
    renderAgents();
    if (scrollToPreview) {
      const qElAfter = document.getElementById("agentTestProfile");
      if (qElAfter && typeof qElAfter.scrollIntoView === "function") {
        qElAfter.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
    if (STATE.tab === "today" && typeof renderToday === "function") renderToday();
  }
}

function _agentSnippets(ag, brief) {
  return {
    skill: ag.cli_skill_snippet || "",
    json: (brief ? ag.brief_json : ag.universal_json) || "",
    toml: (brief ? ag.brief_toml : ag.codex_toml) || "",
    rule: ag.always_on_rule || "",
    dream: ag.dream_prompt || "",
    prompt: ag.curator_prompt || "",
  };
}

async function copyAgentSnippet(kind) {
  const ag = STATE.agents || {};
  const map = _agentSnippets(ag, document.getElementById("agentTestProfile")?.value === "brief");
  const labelMap = {
    skill: "已复制轻量 CLI Skill 内容",
    json: "已复制 MCP JSON 配置",
    toml: "已复制 Codex TOML 配置",
    rule: "已复制静态常驻规则（Always-On Rule）",
    dream: "已复制记忆整理指令，可直接粘贴给 AI 执行",
    prompt: "已复制记忆策展 Prompt",
  };
  const text = map[kind] || "";
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast(labelMap[kind] || "已复制到剪贴板");
  } catch (_) {
    showToast("浏览器限制剪贴板权限，请手动选中上方内容复制");
  }
}

function _humanizeDreamReasons(reasons, newPending) {
  const out = [];
  for (const raw of Array.isArray(reasons) ? reasons : []) {
    let txt = String(raw || "").trim();
    if (!txt) continue;
    if (/巩固阈值|待整理情景/.test(txt)) {
      txt = newPending > 0 ? `有 ${fmtNum(newPending)} 段新对话待整理` : "有新对话待整理";
    } else {
      txt = txt
        .replace(/MEMORY\.md/gi, "快速记忆目录")
        .replace(new RegExp("auto" + "dream", "gi"), "自动整理");
    }
    if (txt && !out.includes(txt)) out.push(txt);
  }
  return out;
}

function _fmtTokShort(n) {
  const num = Number(n || 0);
  if (!Number.isFinite(num) || num <= 0) return "0";
  if (num >= 1000) return `${(num / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  return String(Math.round(num));
}

function _formatChannelModeBadge(c, isGlobalPaused) {
  const tb = (c && c.token_bill && typeof c.token_bill === "object") ? c.token_bill : null;
  const mode = String((c && c.channel_mode) || "");
  if (isGlobalPaused && (c.paused || mode === "paused")) {
    return { label: "0 tokens · 已暂停", cls: "is-paused" };
  }
  if (!tb || !c.connected) return null;
  const tok = Number(tb.startup_tokens || 0);
  const tokStr = _fmtTokShort(tok);
  if (mode === "cli") {
    return { label: `~${tokStr} tokens · CLI 单 Skill`, cls: "is-light" };
  }
  if (mode === "brief_mcp") {
    return { label: `~${tokStr} tokens · 只读简报`, cls: "is-light" };
  }
  if (mode === "lite_mcp") {
    return { label: `~${tokStr} tokens · 极简 MCP`, cls: "is-light" };
  }
  if (mode === "legacy_4layer" || tb.is_legacy_4layer) {
    return { label: `~${tokStr} tokens · 旧版多文件配置`, cls: "is-heavy" };
  }
  if (mode === "compact_mcp") {
    return { label: `~${tokStr} tokens · 精简 MCP`, cls: "is-heavy" };
  }
  if (mode === "full_mcp") {
    return { label: `~${tokStr} tokens · 完整 MCP`, cls: "is-heavy" };
  }
  return tok > 0 ? { label: `~${tokStr} tokens`, cls: tok <= 600 ? "is-light" : "is-heavy" } : null;
}

function _renderClientDetailBlock(c, isPaused, chub) {
  const layers = c.layers || {};
  const tb = (c.token_bill && typeof c.token_bill === "object") ? c.token_bill : null;
  const layerTok = (tb && tb.layers) || {};
  const busyKey = (chub && chub.layerBusyKey) || "";
  const cid = String(c.id || "");
  const controls = [];

  if (layers.skills && layers.skills.supported) {
    const skInstalled = Boolean(layers.skills.cli_skill_installed || (Array.isArray(layers.skills.installed_names) && layers.skills.installed_names.length > 0));
    const skNext = skInstalled ? "none" : "single";
    const skTok = Number(layerTok.skills || 0);
    const skLabel = layers.skills.mode === "all"
      ? `旧版技能 (${(layers.skills.installed_names || []).length})`
      : "CLI 单 Skill";
    controls.push(`
      <div class="chub-layer-row">
        <div class="chub-layer-meta">
          <span class="chub-layer-name">${esc(skLabel)}</span>
          <span class="chub-layer-tok tnum">${skInstalled ? `~${fmtNum(skTok)} tokens` : "未启用"}</span>
        </div>
        <button
          type="button"
          class="md-switch ${skInstalled ? "on" : ""}"
          role="switch"
          aria-checked="${skInstalled ? "true" : "false"}"
          aria-label="切换 CLI 单 Skill"
          data-ag-action="toggle-layer"
          data-client-id="${esc(cid)}"
          data-layer="skills"
          data-next-val="${esc(skNext)}"
          ${isPaused || busyKey ? "disabled" : ""}
        ></button>
      </div>
    `);
  }

  const mcpL = layers.mcp || {};
  const mcpOn = Boolean(mcpL.connected);
  const mcpProf = String(mcpL.profile || "");
  const mcpNext = mcpOn ? "" : "lite";
  const mcpTok = Number(layerTok.mcp || 0);
  const briefOn = mcpOn && mcpProf === "brief";
  const mcpLabel = briefOn ? "只读简报 MCP（2 工具）"
    : mcpOn && mcpProf && mcpProf !== "lite"
      ? (mcpProf === "compact" ? "精简 MCP（7 工具）" : (mcpProf === "full" ? "完整 MCP" : "MCP 服务"))
      : "极简 MCP（3 工具，含写入）";
  if (mcpL.supported === false) {
    controls.push(`
      <div class="chub-layer-row">
        <div class="chub-layer-meta">
          <span class="chub-layer-name">手动接入极简 MCP</span>
          <span class="chub-layer-tok">按需选用，需在对应客户端管理和停用</span>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact"
          data-chub-action="copy-text" data-copy-value="${esc(mcpL.manual_snippet || "")}"
          data-copy-label="已复制极简 MCP 配置">复制模板</button>
      </div>
    `);
  } else controls.push(`
    <div class="chub-layer-row">
      <div class="chub-layer-meta">
        <span class="chub-layer-name">${esc(mcpLabel)}</span>
        <span class="chub-layer-tok tnum">${mcpOn ? `~${fmtNum(mcpTok)} tokens` : "未启用"}</span>
      </div>
      <button
        type="button"
        class="md-switch ${mcpOn ? "on" : ""}"
        role="switch"
        aria-checked="${mcpOn ? "true" : "false"}"
        aria-label="切换${esc(mcpLabel)}"
        data-ag-action="toggle-layer"
        data-client-id="${esc(cid)}"
        data-layer="mcp"
        data-next-val="${esc(mcpNext)}"
        ${isPaused || busyKey ? "disabled" : ""}
      ></button>
    </div>
  `);
  if (mcpL.supported !== false && (briefOn || !mcpOn || mcpProf === "lite")) {
    controls.push(`
      <div class="chub-layer-row chub-brief-choice">
        <div class="chub-layer-meta">
          <span class="chub-layer-name">${briefOn ? "此 MCP 只读" : "只需要今日简报？"}</span>
          <span class="chub-layer-tok">仅查看简报和展开依据。其他接入方式不变。</span>
        </div>
        ${briefOn ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact"
          data-ag-action="toggle-layer" data-client-id="${esc(cid)}" data-layer="mcp"
          data-next-val="brief" ${isPaused || busyKey ? "disabled" : ""}>${mcpOn ? "切换到只读简报" : "启用只读简报"}</button>`}
      </div>
    `);
  }

  if (layers.hook && layers.hook.supported) {
    const hookOn = Boolean(layers.hook.installed);
    const hookTok = Number(layerTok.hook || 0);
    controls.push(`
      <div class="chub-layer-row">
        <div class="chub-layer-meta">
          <span class="chub-layer-name">单项目开场摘要</span>
          <span class="chub-layer-tok tnum">${hookOn ? `~${fmtNum(hookTok)} tokens` : "未启用"}</span>
        </div>
        <button
          type="button"
          class="md-switch ${hookOn ? "on" : ""}"
          role="switch"
          aria-checked="${hookOn ? "true" : "false"}"
          aria-label="切换单项目开场摘要"
          data-ag-action="toggle-layer"
          data-client-id="${esc(cid)}"
          data-layer="hook"
          data-next-val="${hookOn ? "0" : "1"}"
          ${isPaused || busyKey ? "disabled" : ""}
        ></button>
      </div>
    `);
  }

  if (layers.rule && layers.rule.supported) {
    const ruleOn = Boolean(layers.rule.installed);
    const ruleTok = Number(layerTok.rule || 0);
    controls.push(`
      <div class="chub-layer-row">
        <div class="chub-layer-meta">
          <span class="chub-layer-name">全局常驻规则</span>
          <span class="chub-layer-tok tnum">${ruleOn ? `~${fmtNum(ruleTok)} tokens` : "未启用"}</span>
        </div>
        <button
          type="button"
          class="md-switch ${ruleOn ? "on" : ""}"
          role="switch"
          aria-checked="${ruleOn ? "true" : "false"}"
          aria-label="切换全局常驻规则"
          data-ag-action="toggle-layer"
          data-client-id="${esc(cid)}"
          data-layer="rule"
          data-next-val="${ruleOn ? "0" : "1"}"
          ${isPaused || busyKey ? "disabled" : ""}
        ></button>
      </div>
    `);
  }

  const pathHtml = c.config_path
    ? `<div class="ag-client-path mono" title="${esc(c.config_path)}">${esc(c.config_display_path || c.config_path)}</div>`
    : "";
  return `
    <div class="ag-client-detail">
      ${isPaused ? `<div class="chub-detail-paused-note">当前已暂停提供记忆，恢复记忆接入后可调整单个分层。</div>` : ""}
      ${controls.length ? `<div class="chub-layer-grid">${controls.join("")}</div>` : ""}
      <div class="chub-detail-foot">
        ${pathHtml}
        <button
          type="button"
          class="md-btn md-btn--outlined md-btn--compact"
          data-ag-action="preview-injection"
          data-client-id="${esc(cid)}"
        >查看注入原文</button>
      </div>
    </div>
  `;
}

function _renderInjectionPreviewModalHtml(chub) {
  const prev = chub && chub.injectionPreview;
  if (!prev) return "";
  const data = prev.data || null;
  const tb = (data && data.token_bill) || {};
  const ltok = tb.layers || {};
  const files = (data && Array.isArray(data.files)) ? data.files : [];
  const bodyHtml = prev.loading
    ? `<div class="chub-empty-note">正在读取该客户端的实际写入文件与 Token 账单…</div>`
    : (prev.error
      ? `<div class="chub-err-note">${esc(prev.error)}</div>`
      : `
        <div class="chub-preview-summary tnum">
          <span class="chub-tok-pill ${Number(tb.startup_tokens || 0) <= 600 ? "is-light" : "is-heavy"}">总常驻：~${fmtNum(tb.startup_tokens || 0)} tokens</span>
          <span class="chub-scope-pill">Skill ~${fmtNum(ltok.skills || 0)}</span>
          <span class="chub-scope-pill">MCP ~${fmtNum(ltok.mcp || 0)}</span>
          <span class="chub-scope-pill">规则 ~${fmtNum(ltok.rule || 0)}</span>
          <span class="chub-scope-pill">开场摘要 ~${fmtNum(ltok.hook || 0)}</span>
        </div>
        ${files.length
          ? `<div class="chub-preview-files">
              ${files.map((f) => `
                <section class="chub-preview-file">
                  <div class="chub-preview-file-head">
                    <strong>${esc(f.label || f.layer || "注入文件")}</strong>
                    <span class="chub-scope-pill tnum">启动常驻 ~${fmtNum(f.startup_tokens || 0)} tokens</span>
                  </div>
                  <div class="chub-preview-file-path mono">${esc(f.path || "")}</div>
                  ${f.note ? `<div class="chub-preview-file-note">${esc(f.note)}</div>` : ""}
                  <pre class="code-pre chub-preview-pre">${esc(f.content || "")}</pre>
                </section>
              `).join("")}
            </div>`
          : `<div class="chub-empty-note">当前该客户端没有任何 Raw Memory 注入文件，新会话启动开销为 0 tokens。</div>`}
      `);

  return `
    <div class="chub-preview-backdrop" role="dialog" aria-modal="true" aria-label="客户端注入原文预览" data-ag-action="close-injection-preview">
      <div class="chub-preview-modal" data-ag-stop="1">
        <div class="chub-preview-head">
          <div>
            <strong class="chub-card-title">${esc((data && data.client_name) || prev.clientId || "客户端")} · 实际注入原文与 Token 账单</strong>
            <div class="chub-preview-sub">以下展示 Raw Memory 在本机实际写入该客户端的每一个路径与精确原文</div>
          </div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="close-injection-preview">关闭</button>
        </div>
        <div class="chub-preview-body">
          ${bodyHtml}
        </div>
      </div>
    </div>
  `;
}

function _needsClientUpgrade(c) {
  if (!c.connected) return false;
  if (!c.up_to_date) return true;
  const l = c.layers || {};
  if (l.rule && l.rule.supported && !l.rule.up_to_date) return true;
  if (l.skills && l.skills.supported && (!l.skills.installed || l.skills.up_to_date === false)) return true;
  if (l.hook && l.hook.supported && !l.hook.up_to_date) return true;
  return false;
}

const _AG_HOW_STORAGE_KEY = "rm_agents_how_collapsed";

function _isAgentsHowCollapsed(connectedCount) {
  if (typeof STATE.agentsHowCollapsed === "boolean") return STATE.agentsHowCollapsed;
  try {
    const stored = localStorage.getItem(_AG_HOW_STORAGE_KEY);
    if (stored === "1") {
      STATE.agentsHowCollapsed = true;
      return true;
    }
    if (stored === "0") {
      STATE.agentsHowCollapsed = false;
      return false;
    }
  } catch (_) {}
  return true;
}

function _setAgentsHowCollapsed(collapsed) {
  STATE.agentsHowCollapsed = Boolean(collapsed);
  try {
    localStorage.setItem(_AG_HOW_STORAGE_KEY, STATE.agentsHowCollapsed ? "1" : "0");
  } catch (_) {}
}

function _bindAgentsEvents(host) {
  if (!host || host.dataset.agBound === "1") return;
  host.dataset.agBound = "1";
  host.addEventListener("click", (ev) => {
    const chubBtn = ev.target instanceof Element ? ev.target.closest("[data-chub-action]") : null;
    if (chubBtn && host.contains(chubBtn)) {
      const cAct = chubBtn.dataset.chubAction;
      const chub = _getChubState();
      if (cAct === "set-tab") {
        const nextTab = chubBtn.dataset.chubTab || "local";
        if (["local", "remote", "portable", "skills"].includes(nextTab)) {
          if (chub.tab === "portable" || nextTab === "portable") {
            _resetBriefPreview(chub);
            chub.briefProject = STATE.project || null;
          }
          chub.tab = nextTab;
          if (!chub.loaded && typeof loadConnectOverview === "function") {
            loadConnectOverview(false);
          }
          if (nextTab === "skills" && typeof loadSkillsLibrary === "function" && !SKILLS_CENTER_STATE.loaded) {
            loadSkillsLibrary(false);
          }
          renderAgents();
          if (nextTab === "portable") host.querySelector("#chubBriefProject")?.focus();
        }
      } else if (cAct === "jump-sources") {
        _openRegularSourceDirectory();
      } else if (cAct === "refresh-overview") {
        if (chub.tab === "skills" && typeof loadSkillsLibrary === "function") loadSkillsLibrary(true);
        if (chubBtn.getAttribute("aria-busy") === "true") return;
        const label = chubBtn.textContent;
        chubBtn.setAttribute("aria-busy", "true");
        chubBtn.textContent = "检测中…";
        loadAgents(true).finally(() => {
          chubBtn.removeAttribute("aria-busy");
          chubBtn.textContent = label;
        });
      } else if (cAct === "install-all-local") {
        installAllDetectedAgents();
      } else if (cAct === "remote-start") {
        startRemoteMcpServer();
      } else if (cAct === "remote-stop") {
        stopRemoteMcpServer();
      } else if (cAct === "mint-token") {
        const presetScopes = String(chubBtn.dataset.presetScopes || "")
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        mintRemoteMcpToken(
          chubBtn.dataset.presetId || "custom",
          chubBtn.dataset.presetName || "",
          presetScopes.length ? presetScopes : null,
        );
      } else if (cAct === "mint-custom-token") {
        const scopes = Object.entries(chub.customTokenScopes || {})
          .filter(([, enabled]) => Boolean(enabled))
          .map(([k]) => k);
        mintRemoteMcpToken("custom", chub.customTokenLabel || "自定义云端 Agent", scopes.length ? scopes : ["memories:read"]);
      } else if (cAct === "dismiss-minted-token") {
        chub.lastMintedToken = null;
        renderAgents();
      } else if (cAct === "revoke-grant") {
        revokeRemoteMcpGrant(chubBtn.dataset.grantId || "", chubBtn.dataset.grantLabel || "");
      } else if (cAct === "copy-text") {
        _chubCopyText(chubBtn.dataset.copyValue || "", chubBtn.dataset.copyLabel || "已复制");
      } else if (cAct === "export-brief") {
        exportPortableContextBrief();
      } else if (cAct === "copy-brief") {
        exportPortableContextBrief(true);
      }
      return;
    }

    const skcBtn = ev.target instanceof Element ? ev.target.closest("[data-skc-action]") : null;
    if (skcBtn && host.contains(skcBtn)) {
      if (typeof handleSkillsCenterClick === "function") handleSkillsCenterClick(skcBtn);
      return;
    }

    const btn = ev.target instanceof Element ? ev.target.closest("[data-ag-action]") : null;
    if (!btn || !host.contains(btn)) return;
    const act = btn.dataset.agAction;
    if (act === "more-local") {
      _getChubState().moreLocal = btn.getAttribute("aria-expanded") !== "true";
      btn.setAttribute("aria-expanded", String(_getChubState().moreLocal));
      host.querySelector("#agLocalActions").hidden = !_getChubState().moreLocal;
      return;
    }
    if (act === "close-injection-preview") {
      if (btn.classList.contains("chub-preview-backdrop") && ev.target !== btn) return;
      closeClientInjectionPreview();
      return;
    }
    if (act === "open-memory-import") {
      openAgentMemoryImportModal();
      return;
    }
    if (act === "close-memory-import") {
      if (btn.classList.contains("chub-preview-backdrop") && ev.target !== btn) return;
      closeAgentMemoryImportModal();
      return;
    }
    if (act === "rescan-memory-import") {
      discoverAgentMemories();
      return;
    }
    if (act === "imp-select-all" || act === "imp-select-none") {
      const chub = _getChubState();
      if (chub.memoryImport && chub.memoryImport.data) {
        const nextSel = {};
        if (act === "imp-select-all") {
          for (const s of (chub.memoryImport.data.sources || [])) {
            if (s && s.source_key) nextSel[s.source_key] = true;
          }
        }
        chub.memoryImport.selected = nextSel;
        renderAgents();
      }
      return;
    }
    if (act === "run-memory-import") {
      runAuthorizedAgentMemoryImport();
      return;
    }
    if (act === "jump-imported-memories") {
      closeAgentMemoryImportModal();
      if (typeof switchTab === "function") switchTab("memory");
      return;
    }
    if (act === "toggle-how") {
      const connCnt = Number((STATE.agents && STATE.agents.connected_count) || 0);
      _setAgentsHowCollapsed(!_isAgentsHowCollapsed(connCnt));
      renderAgents();
    } else if (act === "dismiss-slim-tip") {
      STATE.agentsSlimTipDismissed = true;
      renderAgents();
    } else if (act === "toggle-clean-room") {
      toggleCleanRoomPause();
    } else if (act === "slim-down-all") {
      slimDownAgents("", "");
    } else if (act === "slim-down-client") {
      slimDownAgents(btn.dataset.clientId || "", btn.dataset.clientName || "");
    } else if (act === "toggle-layer") {
      toggleAgentClientLayer(
        btn.dataset.clientId || "",
        btn.dataset.layer || "",
        btn.dataset.nextVal ?? "",
      );
    } else if (act === "preview-injection") {
      openClientInjectionPreview(btn.dataset.clientId || "");
    } else if (act === "toggle-client-detail") {
      const cid = btn.dataset.clientId || "";
      if (!cid) return;
      if (!STATE.agentsClientDetailOpen) STATE.agentsClientDetailOpen = {};
      STATE.agentsClientDetailOpen[cid] = !STATE.agentsClientDetailOpen[cid];
      renderAgents();
    } else if (act === "run-handshake") {
      runAgentHandshakeTest(btn.dataset.scrollPreview === "1");
    } else if (act === "report-handshake") {
      const errMsg = (STATE.agentsTest && STATE.agentsTest.handshake && STATE.agentsTest.handshake.error) || "未知错误";
      openFeedbackModal({ category: "bug", prefill: "MCP 握手测试失败：" + errMsg });
    } else if (act === "dream-reindex") {
      runAgentDreamReindex();
    } else if (act === "copy-snippet") {
      copyAgentSnippet(btn.dataset.kind || "json");
    } else if (act === "set-snippet-tab") {
      STATE.agentsSnippetTab = btn.dataset.tab || "json";
      renderAgents();
    } else if (act === "verify-client") {
      verifyAgentClient(btn);
    } else if (act === "install-client") {
      installAgentClient(btn.dataset.clientId || "", btn.dataset.clientName || "");
    } else if (act === "uninstall-client") {
      uninstallAgentClient(btn.dataset.clientId || "", btn.dataset.clientName || "");
    }
  });
  host.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (t.getAttribute("data-skc-file") === "import") {
      if (typeof handleSkillsCenterFileChange === "function") handleSkillsCenterFileChange(t);
      return;
    }
    const chub = _getChubState();
    const impKey = t.getAttribute("data-ag-imp-source");
    if (impKey && chub.memoryImport) {
      const prevBody = document.querySelector("#agentMemoryImportModal .chub-preview-body");
      const prevScroll = prevBody ? prevBody.scrollTop : 0;
      chub.memoryImport.selected = { ...(chub.memoryImport.selected || {}), [impKey]: Boolean(t.checked) };
      renderAgents();
      const nextBody = document.querySelector("#agentMemoryImportModal .chub-preview-body");
      if (nextBody) nextBody.scrollTop = prevScroll;
      return;
    }
    if (t.getAttribute("data-ag-imp-auth") === "1" && chub.memoryImport) {
      const prevBody = document.querySelector("#agentMemoryImportModal .chub-preview-body");
      const prevScroll = prevBody ? prevBody.scrollTop : 0;
      chub.memoryImport.authorized = Boolean(t.checked);
      renderAgents();
      const nextBody = document.querySelector("#agentMemoryImportModal .chub-preview-body");
      if (nextBody) nextBody.scrollTop = prevScroll;
      return;
    }
    const kind = t.getAttribute("data-chub-change");
    if (kind === "agent-test-profile") {
      chub.testProfile = t.value === "brief" ? "brief" : "lite";
      _clearAgentTest();
      renderAgents();
      document.getElementById("agentTestProfile")?.focus();
    } else if (kind === "tunnel-mode") {
      chub.tunnelMode = t.value || "cloudflared";
      chub.tunnelModeDirty = true;
      renderAgents();
    } else if (["brief-project", "brief-preset", "brief-target"].includes(kind)) {
      _resetBriefPreview(chub);
      if (kind === "brief-project") chub.briefProject = t.value;
      if (kind === "brief-preset") chub.briefPreset = t.value;
      if (kind === "brief-target") chub.briefTarget = t.value;
      renderAgents();
      host.querySelector(`[data-chub-change="${kind}"]`)?.focus();
    } else if (kind === "custom-scope") {
      const sc = t.getAttribute("data-scope") || "";
      if (sc) {
        chub.customTokenScopes = { ...(chub.customTokenScopes || {}), [sc]: Boolean(t.checked) };
      }
    }
  });
  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    if (t.hasAttribute("data-skc-input")) {
      if (typeof handleSkillsCenterInput === "function") handleSkillsCenterInput(t);
      return;
    }
    const chub = _getChubState();
    const kind = t.getAttribute("data-chub-input");
    if (kind === "custom-url") {
      chub.customPublicUrl = t.value || "";
    } else if (kind === "custom-token-label") {
      chub.customTokenLabel = t.value || "";
    }
  });
  host.addEventListener("keydown", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "agentPreviewQuery" && ev.key === "Enter") {
      ev.preventDefault();
      runAgentHandshakeTest();
    } else if (t instanceof Element && t.getAttribute("data-chub-input") === "custom-token-label" && ev.key === "Enter") {
      ev.preventDefault();
      const chub = _getChubState();
      const scopes = Object.entries(chub.customTokenScopes || {})
        .filter(([, enabled]) => Boolean(enabled))
        .map(([k]) => k);
      mintRemoteMcpToken("custom", chub.customTokenLabel || "自定义云端 Agent", scopes.length ? scopes : ["memories:read"]);
    }
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      const chub = _getChubState();
      if (chub && chub.memoryImport) {
        closeAgentMemoryImportModal();
      } else if (chub && chub.injectionPreview) {
        closeClientInjectionPreview();
      }
    }
  });
}

function _renderRemoteAgentsTabHtml(chub) {
  const ov = chub.overview || {};
  const remote = (ov && ov.remote && typeof ov.remote === "object") ? ov.remote : {};
  const running = Boolean(remote.running);
  const port = Number(remote.port || 8766);
  const tunnelMode = chub.tunnelMode || remote.tunnel_mode || "cloudflared";
  const endpointUrl = String(
    remote.mcp_endpoint_url
    || (remote.public_url ? `${String(remote.public_url).replace(/\/$/, "")}/mcp` : "")
    || (running ? `http://127.0.0.1:${port}/mcp` : ""),
  );
  const grants = (Array.isArray(remote.grants) ? remote.grants : []).filter((g) => g && !g.revoked);
  const auditRows = Array.isArray(remote.recent_audit) ? remote.recent_audit : [];
  const cloudPresets = _resolveCloudPresets(ov);
  const minted = chub.lastMintedToken;
  const scopesMap = chub.customTokenScopes || {};

  const mintedBannerHtml = minted ? `
    <section class="chub-token-banner" aria-label="新生成的专属访问密钥">
      <div class="chub-token-banner-head">
        <div>
          <strong class="chub-token-title">✓ 已生成「${esc(minted.label)}」专属访问密钥</strong>
          <div class="chub-token-warn">此访问密钥仅展示一次，本机仅保存不可逆校验指纹；如遗失请直接吊销后重新生成。</div>
        </div>
        <button type="button" class="md-btn md-btn--text md-btn--compact" data-chub-action="dismiss-minted-token">收起</button>
      </div>
      <div class="chub-token-code-row">
        <code class="mono chub-token-val">${esc(minted.token)}</code>
        <button
          type="button"
          class="md-btn md-btn--tonal md-btn--compact"
          data-chub-action="copy-text"
          data-copy-value="${esc(minted.token)}"
          data-copy-label="已复制专属访问密钥"
        >复制访问密钥</button>
      </div>
      ${minted.mcp_endpoint_url ? `
        <div class="chub-token-ep">
          <span>入口地址：</span>
          <code class="mono">${esc(minted.mcp_endpoint_url)}</code>
          <button
            type="button"
            class="md-btn md-btn--outlined md-btn--compact"
            data-chub-action="copy-text"
            data-copy-value="${esc(minted.mcp_endpoint_url)}"
            data-copy-label="已复制云端 MCP 入口地址"
          >复制地址</button>
        </div>
      ` : ""}
    </section>
  ` : "";

  const grantsHtml = grants.length
    ? `<div class="chub-grant-list">
        ${grants.map((g) => {
          const gid = String(g.id || "");
          const glbl = String(g.label || _CHUB_PRESET_LABELS[String(g.client_preset || "").toLowerCase()] || g.client_preset || gid);
          const presetBadge = _formatGrantPresetBadge(g.client_preset, glbl);
          const scList = Array.isArray(g.scopes) ? g.scopes : [];
          const lastUsedTxt = g.last_used_ms ? `最近使用 ${fmtTimeShort(g.last_used_ms)}` : "尚未调用";
          const createdTxt = g.created_at_ms ? `签发于 ${fmtTimeShort(g.created_at_ms)}` : "";
          const metaParts = [createdTxt, lastUsedTxt].filter(Boolean).join(" · ");
          const revoking = chub.revokingGrantId === gid;
          return `
            <div class="chub-grant-row" data-grant-id="${esc(gid)}">
              <div class="chub-grant-main">
                <div class="chub-grant-top">
                  <strong class="chub-grant-label">${esc(glbl)}</strong>
                  ${presetBadge ? `<span class="chip">${esc(presetBadge)}</span>` : ""}
                  ${scList.map((sc) => `<span class="chub-scope-pill">${esc(_CHUB_SCOPE_LABELS[sc] || sc)}</span>`).join("")}
                </div>
                ${metaParts ? `<div class="chub-grant-meta tnum">${esc(metaParts)}</div>` : ""}
              </div>
              <button
                type="button"
                class="md-btn md-btn--danger md-btn--compact"
                data-chub-action="revoke-grant"
                data-grant-id="${esc(gid)}"
                data-grant-label="${esc(glbl)}"
                ${revoking ? "disabled" : ""}
              >${revoking ? "吊销中…" : "立即吊销"}</button>
            </div>
          `;
        }).join("")}
      </div>`
    : `<div class="chub-empty-note">尚未签发云端连接授权。点击上方任一云端 Agent 卡片即可生成专属访问密钥。</div>`;

  const auditHtml = auditRows.length
    ? `<div class="chub-audit-list">
        ${auditRows.slice(0, 12).map((a) => {
          const stKey = String(a.status || "ok").toLowerCase();
          const isOk = stKey === "ok" || stKey === "success";
          const stLabel = _CHUB_REMOTE_STATUS_LABELS[stKey] || a.status || "成功";
          const rawTool = String(a.tool || "");
          const toolLabel = _CHUB_REMOTE_TOOL_LABELS[rawTool] || rawTool || "未知调用";
          return `
            <div class="chub-audit-row">
              <span class="chub-audit-ts mono tnum">${esc(fmtTimeShort(a.ts_ms) || "刚刚")}</span>
              <span class="chub-audit-agent">${esc(a.agent_label || "云端 Agent")}</span>
              <span class="chub-audit-tool" title="${esc(rawTool)}">${esc(toolLabel)}</span>
              <span class="chip ${isOk ? "ok" : "amber"}">${esc(stLabel)}</span>
              <span class="chub-audit-lat mono tnum">${fmtNum(Math.round(Number(a.latency_ms || 0)))} ms</span>
            </div>
          `;
        }).join("")}
      </div>`
    : `<div class="chub-empty-note">暂无云端 Agent 召回审计记录。</div>`;

  return `
    <div class="chub-privacy-banner" role="note" aria-label="云端安全隔离声明">
      <svg class="chub-privacy-ic" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path>
      </svg>
      <span>云端安全隔离：仅开放允许共享的记忆与知识库，严禁读取排除列表内容与加密资料库密码/密钥，每个云端助手独立访问密钥可随时吊销</span>
    </div>

    <section class="md-surface-card ap-card chub-remote-card">
      <div class="chub-remote-head">
        <div class="chub-remote-title-wrap">
          <strong class="chub-card-title">Remote MCP 独立服务与隧道</strong>
          <span class="chip ${running ? "ok" : ""}">${running ? `运行中 · :${port}` : "未启动"}</span>
          <span class="chub-scope-pill">OAuth 2.1 · 4 个安全工具</span>
        </div>
        <div class="chub-remote-head-acts">
          ${running
            ? `<button type="button" class="md-btn md-btn--danger md-btn--compact" data-chub-action="remote-stop" ${chub.remoteBusy ? "disabled" : ""}>${chub.remoteBusy ? "停止中…" : "停止"}</button>`
            : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-chub-action="remote-start" ${chub.remoteBusy ? "disabled" : ""}>${chub.remoteBusy ? "启动中…" : "启动云端入口"}</button>`}
        </div>
      </div>

      <div class="chub-remote-controls">
        <div class="chub-field">
          <label class="chub-field-lbl" for="chubTunnelMode">公网隧道模式</label>
          <select id="chubTunnelMode" class="chub-select" data-chub-change="tunnel-mode" ${running || chub.remoteBusy ? "disabled" : ""}>
            <option value="cloudflared" ${tunnelMode === "cloudflared" ? "selected" : ""}>Cloudflare Tunnel${remote.cloudflared_available === false ? "（未安装）" : ""}</option>
            <option value="tailscale" ${tunnelMode === "tailscale" ? "selected" : ""}>Tailscale Funnel${remote.tailscale_available === false ? "（未安装）" : ""}</option>
            <option value="custom" ${tunnelMode === "custom" ? "selected" : ""}>自定义 HTTPS 域名</option>
            <option value="none" ${tunnelMode === "none" ? "selected" : ""}>在这台 Mac 调试 :${port}</option>
          </select>
        </div>
        ${tunnelMode === "custom" ? `
          <div class="chub-field">
            <label class="chub-field-lbl" for="chubCustomPublicUrl">自定义 HTTPS 公网地址</label>
            <input
              id="chubCustomPublicUrl"
              class="chub-input"
              type="url"
              data-chub-input="custom-url"
              value="${esc(chub.customPublicUrl || "")}"
              placeholder="https://mcp.example.com"
              ${running || chub.remoteBusy ? "disabled" : ""}
            />
          </div>
        ` : ""}
      </div>

      <div class="chub-env-hints">
        <span>Cloudflare Tunnel：${remote.cloudflared_available ? "✓ 已就绪" : "未检测到（可通过 brew install cloudflared 安装）"}</span>
        <span>Tailscale：${remote.tailscale_available ? "✓ 已就绪" : "未检测到"}</span>
      </div>

      ${remote.last_error ? `<div class="chub-err-note">${esc(remote.last_error)}</div>` : ""}

      ${running && endpointUrl ? `
        <div class="chub-endpoint-bar">
          <div class="chub-endpoint-main">
            <span class="chub-endpoint-lbl">${((remote.tunnel_mode || tunnelMode) === "none") ? "本机 /mcp 入口地址（仅调试）" : "HTTPS /mcp 入口地址"}</span>
            <code class="chub-endpoint-url mono">${esc(endpointUrl)}</code>
          </div>
          <button
            type="button"
            class="md-btn md-btn--tonal md-btn--compact"
            data-chub-action="copy-text"
            data-copy-value="${esc(endpointUrl)}"
            data-copy-label="已复制云端 MCP 入口地址"
          >复制地址</button>
        </div>
      ` : ""}
    </section>

    ${mintedBannerHtml}

    <div class="tl-group-lbl">主流云端 Agent 引导接入</div>
    <div class="chub-cloud-grid">
      ${cloudPresets.map((p) => {
        const safeUrl = typeof safeExternalUrl === "function" ? safeExternalUrl(p.setup_url) : "";
        const busy = chub.mintingPresetId === p.id;
        return `
          <article class="chub-cloud-card" data-cloud-preset="${esc(p.id)}">
            <div class="chub-cloud-head">
              <div class="chub-cloud-title-row">
                <strong class="chub-cloud-name">${esc(p.name)}</strong>
                <span class="chub-cloud-vendor">${esc(p.vendor)}</span>
              </div>
              <span class="chub-scope-pill">${esc(p.protocol || "Remote MCP")}</span>
            </div>
            <ol class="chub-step-list">
              ${(p.steps || []).slice(0, 2).map((step) => `<li>${esc(step)}</li>`).join("")}
            </ol>
            <div class="chub-cloud-foot">
              ${safeUrl
                ? `<a class="chub-ext-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">打开连接器设置 ↗</a>`
                : `<span class="chub-cloud-hint">支持 OAuth 2.1 / Bearer</span>`}
              <button
                type="button"
                class="md-btn md-btn--tonal md-btn--compact"
                data-chub-action="mint-token"
                data-preset-id="${esc(p.id)}"
                data-preset-name="${esc(p.name)}"
                data-preset-scopes="${esc((p.default_scopes || []).join(","))}"
                ${busy ? "disabled" : ""}
              >${busy ? "生成中…" : "生成并复制专属访问密钥"}</button>
            </div>
          </article>
        `;
      }).join("")}
    </div>

    <section class="md-surface-card ap-card chub-custom-token-card">
      <div class="chub-custom-token-row">
        <input
          id="chubCustomTokenLabel"
          class="chub-input"
          type="text"
          data-chub-input="custom-token-label"
          value="${esc(chub.customTokenLabel || "")}"
          placeholder="自定义云端 Agent 名称（如：手机助手 / 私有工作流）…"
        />
        <div class="chub-scope-checks">
          ${Object.entries(_CHUB_SCOPE_LABELS).map(([k, lbl]) => `
            <label class="chub-chk-pill">
              <input type="checkbox" data-chub-change="custom-scope" data-scope="${esc(k)}" ${scopesMap[k] ? "checked" : ""} />
              <span>${esc(lbl)}</span>
            </label>
          `).join("")}
        </div>
        <button
          type="button"
          class="md-btn md-btn--outlined"
          data-chub-action="mint-custom-token"
          ${chub.mintingPresetId === "custom" ? "disabled" : ""}
        >${chub.mintingPresetId === "custom" ? "生成中…" : "生成自定义访问密钥"}</button>
      </div>
    </section>

    <div class="tl-group-lbl">已授权云端连接（${fmtNum(grants.length)}）</div>
    <section class="md-surface-card ap-card">
      ${grantsHtml}
    </section>

    <div class="tl-group-lbl">云端召回审计日志</div>
    <section class="md-surface-card ap-card">
      ${auditHtml}
    </section>
  `;
}

function _renderPortableBriefTabHtml(chub) {
  const projects = _collectBriefProjects();
  const scope = chub.briefProject;
  const selected = scope === "" || projects.includes(scope);
  const target = chub.briefTarget;
  const res = selected && chub.briefResult;
  const stats = res?.stats || {};
  const counts = [
    [stats.memories ?? stats.memories_count, "条记忆"],
    [stats.decisions ?? stats.decisions_count, "条决策"],
    [stats.knowledge ?? stats.knowledge_count, "篇知识"],
  ].filter(([n]) => Number.isFinite(n)).map(([n, label]) => fmtNum(n) + " " + label);
  return `
    <section class="md-surface-card ap-card chub-brief-card">
      <strong>一次性简报</strong>
      <div class="chub-field-lbl">临时在未连接的对话中使用。可能包含个人偏好，复制前请核对全文。</div>
      <div class="chub-brief-controls">
        <label class="chub-brief-ctrl-group chub-brief-proj-group">
          <span class="chub-field-lbl">范围</span>
          <select id="chubBriefProject" class="chub-select" data-chub-change="brief-project">
            <option disabled ${!selected ? "selected" : ""}>选择项目</option>
            ${projects.map(p => `<option value="${esc(p)}" ${scope === p ? "selected" : ""}>${esc(p)}</option>`).join("")}
            <option value="" ${scope === "" ? "selected" : ""}>全部项目与个人画像</option>
          </select>
        </label>
        <label class="chub-brief-ctrl-group">
          <span class="chub-field-lbl">格式</span>
          <select class="chub-select" data-chub-change="brief-target">
            <option value="generic_cloud" ${target === "generic_cloud" ? "selected" : ""}>通用文本</option>
            <option value="agents_md" ${target === "agents_md" ? "selected" : ""}>AGENTS.md</option>
            <option value="instinct" ${target === "instinct" ? "selected" : ""}>Instinct</option>
          </select>
        </label>
        <label class="chub-brief-ctrl-group">
          <span class="chub-field-lbl">篇幅</span>
          <select class="chub-select" data-chub-change="brief-preset">
            <option value="compact" ${chub.briefPreset === "compact" ? "selected" : ""}>精简</option>
            <option value="full" ${chub.briefPreset === "full" ? "selected" : ""}>详细</option>
          </select>
        </label>
        <button type="button" class="md-btn ${res ? "md-btn--outlined" : "md-btn--filled"} chub-brief-export-btn"
          data-chub-action="export-brief" ${chub.briefLoading || !selected ? "disabled" : ""}>
          ${chub.briefLoading ? "正在核对…" : res ? "刷新预览" : "生成预览"}
        </button>
      </div>
    </section>
    ${res ? `
      <section class="md-surface-card ap-card chub-brief-preview">
        <div class="chub-brief-stats-bar">
          <div class="chub-brief-stats tnum">
            <span>${esc(counts.join(" · "))}</span><span class="chip ok">已脱敏</span>
          </div>
          <button type="button" class="md-btn md-btn--filled md-btn--compact" data-chub-action="copy-brief">复制全文</button>
        </div>
        ${chub.briefManualCopy ? '<p role="status">未能自动复制。请选中下方文字，按 ⌘C 或用系统菜单复制。</p>' : ""}
        <pre class="code-pre chub-brief-pre" tabindex="0">${esc(res.markdown)}</pre>
      </section>` : ""}
  `;
}

// Keep setup, local verification and use inside a client distinct.
const _agentTrialQuestion = "用 Raw Memory 回顾近期工作并列出依据";

function _localClientRow(c, chub, paused, recovery) {
  const id = esc(c.id);
  const name = esc(c.name);
  const detected = Boolean(c.installed || c.detected);
  const saved = Boolean(c.connected || c.paused);
  const suspended = Boolean(c.paused || (paused && saved));
  const disabled = Boolean(c.layers?.mcp?.disabled);
  const invalid = Boolean(c.parse_error);
  const changing = chub.hygieneBusy || chub.layerBusyKey || chub.installingAll || _changingAgentClients.has(c.id);
  const canVerify = c.connected && !suspended && !disabled && !invalid;
  if (!canVerify || changing) {
    _agentClientChecks.get(c)?.ctrl.abort();
    _agentClientChecks.delete(c);
  }
  const check = _agentClientChecks.get(c);
  const verified = check?.passed;
  const review = invalid || disabled || (check && !verified);
  const upgrade = c.needs_upgrade ?? _needsClientUpgrade(c);
  const legacy = Boolean(c.token_bill?.is_legacy_4layer);
  const mode = _formatChannelModeBadge(c, paused);
  const scope = _formatScopeSummary(c.scope_summary);
  const customScope = c.connected && !suspended && scope && scope !== "记忆 · 知识库 · Vault T1";
  const detail = STATE.agentsClientDetailOpen?.[c.id] === true;
  const status = suspended ? "已暂停" : check?.pending ? "验证中" : review ? "待核对"
    : verified ? "本机验证通过" : c.connected ? (upgrade ? "有新版" : "已配置")
    : detected ? "已安装" : "未检测到";
  const tone = suspended || review ? "amber" : verified ? "ok" : "";
  const busy = changing ? "disabled" : "";
  const client = `data-client-id="${id}" data-client-name="${name}"`;
  const connect = !saved && !invalid && !disabled;
  const manage = saved && !recovery;
  const expandedId = `agent-settings-${id}`;
  const showNext = canVerify && !check && chub.justInstalled === c.id;
  const method = c.default_channel_mode === "cli" ? "本地技能" : c.default_channel_mode === "lite" ? "MCP" : "";
  const nextStep = canVerify && !check && !showNext
    ? "已写入客户端配置。请验证连接，再在新会话中试用。" : "";
  const hint = invalid ? "配置无法读取，请检查配置文件后重新检测。"
    : disabled ? "客户端已停用连接，请先检查客户端设置。" : nextStep;
  return `
    <article class="agent-card ag-row ${c.connected && !review && !suspended ? "connected" : ""}" data-client-id="${id}">
      <div class="ag-row-line">
        <div class="ag-client-head">
          <div class="ag-client-title">
            <strong>${name}</strong>
            ${c.vendor ? `<span>${esc(c.vendor)}</span>` : ""}
          </div>
          <div class="chub-client-badges">
            <span class="chip ${tone}">${status}</span>
            ${connect && detected && method ? `<span class="ag-method">· ${method}</span>` : ""}
          </div>
        </div>
        <div class="ag-client-foot">
          <div class="ag-client-foot-acts">
            ${canVerify ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="verify-client"
              data-client-id="${id}" aria-label="验证 ${name} 的连接" ${check?.pending || changing ? "disabled" : ""}>${check?.pending ? "验证中…" : verified ? "重新验证" : "验证连接"}</button>` : ""}
            ${connect ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ag-action="install-client" ${client}
              aria-label="接入 ${name}" ${paused || changing ? "disabled" : ""}>${_changingAgentClients.has(c.id) ? "接入中…" : detected ? "接入" : "手动接入"}</button>` : ""}
            <button type="button" class="ag-detail-toggle" data-ag-action="toggle-client-detail" data-client-id="${id}"
              aria-controls="${expandedId}" aria-label="${detail ? "收起" : "查看"} ${name} 详情" aria-expanded="${detail}">详情</button>
          </div>
        </div>
      </div>
      ${customScope ? `<span class="chub-scope-pill">${esc(scope)}</span>` : ""}
      ${hint ? `<p class="ag-row-hint">${hint}</p>` : ""}
      ${check ? `<div class="ag-row-result" role="status" data-ag-verify-result>
        ${check.pending ? "正在核对配置并读取隔离样例…" : esc(check.message)}
        ${verified ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-chub-action="copy-text"
          data-copy-value="${esc(_agentTrialQuestion)}" data-copy-label="已复制示例问题">复制示例问题</button>` : ""}
      </div>` : ""}
      ${showNext ? `<div class="ag-row-result" role="status">已写入 ${name} 配置。请先验证连接，再到客户端新会话中试用。</div>` : ""}
      <div class="ag-settings" id="${expandedId}" ${detail ? "" : "hidden"}>
        ${mode ? `<span class="chub-tok-pill ${mode.cls} tnum">${esc(mode.label)}</span>` : ""}
        ${detail ? `
          ${c.connected && c.restart_hint && !suspended ? `<p class="ag-row-hint">${esc(c.restart_hint)}</p>` : ""}
          ${_renderClientDetailBlock(c, paused || suspended || invalid || disabled || changing, chub)}` : ""}
        ${manage ? `
          <div class="ag-client-foot ag-manage">
            <div class="ag-client-foot-meta">${suspended ? "点击「断开」后，恢复接入时不会重新连接。已发送的内容仍会保留在原对话中。" : "断开后，已发送的内容仍会保留在原对话中。"}</div>
            <div class="ag-admin-acts">
              ${!suspended && !disabled && !invalid && (legacy || upgrade) ? `
                <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ag-action="${legacy ? "slim-down-client" : "install-client"}" ${client} ${busy}>${legacy ? "切换轻量" : "升级配置"}</button>` : ""}
              <button type="button" class="md-btn md-btn--danger md-btn--compact" data-ag-action="uninstall-client" ${client}
                aria-label="断开 ${name}${suspended ? "，恢复接入时保持断开" : ""}" ${busy}>断开</button>
            </div>
          </div>` : ""}
      </div>
    </article>`;
}

function _localClientGroups(clients, chub, paused, recovery, folds) {
  const configured = [], attention = [], available = [], others = [];
  for (const c of clients) {
    if (c.parse_error || c.layers?.mcp?.disabled) attention.push(c);
    else if (c.connected || c.paused) configured.push(c);
    else if (c.installed || c.detected) available.push(c);
    else others.push(c);
  }
  const rows = list => `<div class="ag-list">${list.map(c => _localClientRow(c, chub, paused, recovery)).join("")}</div>`;
  const group = (key, label, list) => !list.length ? "" : `
    <section class="ag-group" aria-labelledby="ag-group-${key}" data-ag-group="${key}">
      <h2 id="ag-group-${key}">${label} <span class="tnum">${list.length}</span></h2>
      ${rows(list)}
    </section>`;
  return `
    ${group("attention", "需要检查", attention)}
    ${group("configured", paused ? "已暂停的接入" : "已配置", configured)}
    ${group("available", "可接入", available)}
    ${others.length ? `
      <details class="ag-fold" data-ag-fold="others" ${folds.has("others") ? "open" : ""}>
        <summary>未检测到的客户端 <span class="tnum">${others.length}</span></summary>
        <p class="ag-row-hint">如果已在其他位置安装客户端，可以手动写入接入配置。</p>
        ${rows(others)}
      </details>` : ""}`;
}

function renderAgents() {
  const el = document.getElementById("tab-agents");
  if (!el) return;
  _bindAgentsEvents(el);
  const ag = STATE.agents || {};
  const chub = _getChubState();
  const activeSubTab = chub.tab || "local";
  if (!STATE.agents && !chub.localLoadError) {
    el.innerHTML = `<div class="empty md-surface-card" role="status">正在检测本机客户端…</div>`;
    return;
  }
  const folds = new Set(Array.from(el.querySelectorAll("details[data-ag-fold][open]"), n => n.dataset.agFold));
  const currentFocus = el.contains(document.activeElement) ? document.activeElement : null;
  const focus = currentFocus?.dataset;
  const focusedFold = currentFocus?.matches("summary") && currentFocus.parentElement.dataset.agFold;
  const ovLocal = (chub.overview && chub.overview.local) || null;
  const ovRemote = (chub.overview && chub.overview.remote) || null;
  const effectiveClients = _localAgentClients();
  const needsRecovery = Boolean((ovLocal && ovLocal.pause_recovery_required) || ag.pause_recovery_required);
  const isLocalPaused = needsRecovery || Boolean((ovLocal && ovLocal.paused) || ag.paused);
  if (isLocalPaused && (STATE.agentsTesting || STATE.agentsTest)) _clearAgentTest();
  const briefTest = _agentTestProfile(effectiveClients) === "brief";
  const testBlocked = STATE.agentsTesting || isLocalPaused || chub.hygieneBusy || chub.layerBusyKey;
  const tools = briefTest ? (ag.tools_brief || []) : (ag.tools_lite || ag.tools || []);
  const readTools = tools.filter(t => t.group === "read");
  const curateTools = tools.filter(t => t.group === "curate");
  const testRes = STATE.agentsTest;
  const hs = (testRes && testRes.handshake) || null;
  const packPrev = (testRes && testRes.pack_preview) || null;
  const pack = (packPrev && packPrev.pack) || null;
  const hotPreview = (packPrev && packPrev.hot_index_preview) || "";

  const snippetTab = STATE.agentsSnippetTab || "json";
  const snippetMap = _agentSnippets(ag, briefTest);
  const snippetText = snippetMap[snippetTab] || "";

  const testResultHtml = hs ? `
    <div style="margin-top:12px;display:flex;flex-direction:column;gap:10px;">
      <div class="mem-fb-note ${hs.ok ? "ok" : "bad"}" style="margin-top:0;">
        <strong>${hs.ok ? "✓ MCP 协议握手通过" : "✕ MCP 握手失败"}</strong>
        <span>· ${esc(hs.server_name || "Raw Memory")} (${esc(hs.profile || "compact")})</span>
        ${hs.ok
          ? `<span>· ${fmtNum(hs.tool_count || 0)} 个工具 · ${fmtNum(hs.resource_count || 0)} 个资源 · ${hs.latency_ms} ms</span>`
          : `<span>· ${esc(hs.error || "")}</span> <button type="button" class="md-btn md-btn--outlined md-btn--compact" style="margin-left:auto;" data-ag-action="report-handshake">一键上报此错误</button>`}
      </div>
      ${pack ? `
        <div class="ap-sub-block">
          <div style="font-size:12px;font-weight:650;margin-bottom:6px;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <span>本机模拟预览（≤1000 tokens · 仅含已开启来源）</span>
            <span class="mono" style="font-size:11px;color:var(--muted);">决策 ${(pack.active_decisions || []).length} · 记忆 ${(pack.memories || []).length} · 情景 ${(pack.episodes || []).length}</span>
          </div>
          ${(pack.active_decisions || []).slice(0, 3).map(d => {
            const rawTopic = String(d.topic || "");
            const stmt = String(d.statement || "");
            const dTitle = typeof formatReadableTitle === "function" ? formatReadableTitle(rawTopic, stmt) : rawTopic;
            const stmtTrim = stmt.trim();
            const showBody = stmtTrim && stmtTrim.replace(/[。！？!?；;，,、：:\s]+$/g, "") !== dTitle.replace(/[。！？!?；;，,、：:\s]+$/g, "");
            return `
            <div style="font-size:12px;padding:5px 0;border-top:1px solid var(--md-sys-color-outline-variant);">
              <span class="kind-pill indigo" style="margin-right:6px;">决策</span><strong>${esc(dTitle)}</strong>${showBody ? `：${esc(stmtTrim.slice(0, 140))}` : ""}
            </div>
          `;
          }).join("")}
          ${(pack.memories || []).slice(0, 4).map(m => {
            const kKey = String(m.kind || "").toLowerCase();
            const kLbl = _AG_MEM_KIND_LABELS[kKey] || m.kind || "记忆";
            const rawTitle = String(m.title || "");
            const bodyTxt = String(m.body || "");
            const mTitle = typeof formatReadableTitle === "function" ? formatReadableTitle(rawTitle, bodyTxt) : rawTitle;
            const bodyTrim = bodyTxt.trim();
            const showBody = bodyTrim && bodyTrim.replace(/[。！？!?；;，,、：:\s]+$/g, "") !== mTitle.replace(/[。！？!?；;，,、：:\s]+$/g, "");
            return `
            <div style="font-size:12px;padding:5px 0;border-top:1px solid var(--md-sys-color-outline-variant);">
              <span class="kind-pill amber" style="margin-right:6px;">${esc(kLbl)}</span><strong>${esc(mTitle)}</strong>${showBody ? `：${esc(bodyTrim.slice(0, 140))}` : ""}
            </div>
          `;
          }).join("")}
          ${!(pack.active_decisions || []).length && !(pack.memories || []).length ? `<div style="font-size:12px;color:var(--muted);">这个时段还没有可用的决策或记忆。可以切换时间范围，或到「今天」录入。</div>` : ""}
        </div>
      ` : ""}
      ${hotPreview ? `
        <div class="ap-sub-block">
          <div style="font-size:12px;font-weight:650;margin-bottom:6px;display:flex;justify-content:space-between;gap:8px;">
            <span>快速记忆目录预览</span>
            <span class="mono" style="font-size:11px;color:var(--muted);">${fmtNum(packPrev.hot_index_lines || 0)} / 200 行</span>
          </div>
          <pre class="code-pre" style="max-height:180px;overflow:auto;">${esc(hotPreview)}</pre>
        </div>
      ` : ""}
    </div>
  ` : "";

  const connectedCount = Number(ag.connected_count || 0);
  const howCollapsed = _isAgentsHowCollapsed(connectedCount);
  const detectedCount = Number(
    ag.installed_count
    ?? (ovLocal && ovLocal.detected_count)
    ?? effectiveClients.filter(c => c && (c.installed || c.detected)).length
    ?? 0,
  );
  const totalStartupTokens = Number(
    (ovLocal && typeof ovLocal.total_startup_tokens === "number")
      ? ovLocal.total_startup_tokens
      : (typeof ag.total_startup_tokens === "number"
        ? ag.total_startup_tokens
        : effectiveClients.reduce((acc, c) => acc + Number((c && c.token_bill && c.token_bill.startup_tokens) || 0), 0)),
  );
  const legacy4LayerCount = Number(
    (ovLocal && typeof ovLocal.legacy_4layer_count === "number")
      ? ovLocal.legacy_4layer_count
      : (typeof ag.legacy_4layer_count === "number"
        ? ag.legacy_4layer_count
        : effectiveClients.filter(c => Boolean(c && c.token_bill && c.token_bill.is_legacy_4layer)).length),
  );
  const legacyClients = effectiveClients.filter(c => Boolean(c && c.token_bill && c.token_bill.is_legacy_4layer));
  const legacyBeforeSum = legacyClients.reduce((acc, c) => acc + Number((c.token_bill && c.token_bill.startup_tokens) || 0), 0);
  const targetSlimSum = legacyClients.reduce((acc, c) => acc + Number((c.token_bill && c.token_bill.target_slim_tokens) || 50), 0);
  const afterSlimTotal = Math.max(0, totalStartupTokens - legacyBeforeSum + targetSlimSum);
  const remoteRunning = Boolean(ovRemote && ovRemote.running);
  const remoteGrantsCnt = Number((ovRemote && ovRemote.active_grants_count) || 0);
  const connectedClientsCount = effectiveClients.filter(c => c && c.connected).length;

  const skillsCount = (typeof SKILLS_CENTER_STATE !== "undefined" && SKILLS_CENTER_STATE && SKILLS_CENTER_STATE.loaded)
    ? (SKILLS_CENTER_STATE.items || []).length
    : 4;
  const activeChannelsCount = ((STATE.channels && Array.isArray(STATE.channels.channels)) ? STATE.channels.channels : [])
    .filter((c) => c && Number((c.counts && c.counts.total) || 0) > 0)
    .length;

  // On-demand help panel (closed by default; triggered from header `? 工作原理` · REC-258)
  const howDrawerHtml = howCollapsed ? "" : `
    <section class="md-surface-card ap-card ag-how-card" aria-label="AI 如何按需使用你的记忆">
      <div class="ag-how-head">
        <div class="ag-how-title-wrap">
          <span class="ag-how-title">AI 如何按需使用你的记忆</span>
          <span class="ag-how-sub">不塞爆上下文，仅按需读取并严守私密边界</span>
        </div>
        <button type="button" class="ag-how-toggle" data-ag-action="toggle-how" aria-expanded="true">收起 ▴</button>
      </div>
      <div class="ag-how-grid">
        <div class="ag-how-step">
          <div class="ag-how-step-head">
            <span class="ag-how-num" aria-hidden="true">1</span>
            <span class="ag-how-step-title">开场先带轻量目录</span>
          </div>
          <div class="ag-how-step-desc">默认仅装 1 个极简本地技能（约 50 tokens，不写常驻规则、不挂重型工具清单）；无终端桌面端仅开 3 个极简按需能力，也可按项目自选轻量开场摘要。</div>
        </div>
        <div class="ag-how-step">
          <div class="ag-how-step-head">
            <span class="ag-how-num" aria-hidden="true">2</span>
            <span class="ag-how-step-title">聊到相关再按需深查</span>
          </div>
          <div class="ag-how-step-desc">提到过去的项目、偏好或原话时，AI 会自动检索对应记忆，需要精确措辞时再调出原始出处。</div>
        </div>
        <div class="ag-how-step">
          <div class="ag-how-step-head">
            <span class="ag-how-num" aria-hidden="true">3</span>
            <span class="ag-how-step-title">边聊边记，严守私密边界</span>
          </div>
          <div class="ag-how-step-desc">对话里说一句「记住这个」即可即时沉淀；未开启或已排除的来源绝不入库，敏感凭据自动隔离至 Vault 仅盲用。</div>
        </div>
      </div>
      <div class="chub-arch-map chub-arch-map--compact" aria-label="系统结构与 Skill 位置">
        <button type="button" class="chub-arch-node" data-chub-action="jump-sources">
          <span class="chub-arch-step">01 · 数据来源</span>
          <strong class="chub-arch-title">你的本地上下文</strong>
          <span class="chub-arch-meta">${activeChannelsCount > 0 ? `${fmtNum(activeChannelsCount)} 个活跃来源` : "对话 / 网页 / 笔记 / 插件"}</span>
        </button>
        <span class="chub-arch-arrow" aria-hidden="true">→</span>
        <button type="button" class="chub-arch-node is-center ${activeSubTab === "skills" ? "is-active" : ""}" data-chub-action="set-tab" data-chub-tab="skills">
          <span class="chub-arch-step">02 · 开放规则层</span>
          <strong class="chub-arch-title">Raw Memory · Skills (${fmtNum(skillsCount)})</strong>
          <span class="chub-arch-meta">标准 SKILL.md · 可看可改</span>
        </button>
        <span class="chub-arch-arrow" aria-hidden="true">→</span>
        <button type="button" class="chub-arch-node ${activeSubTab !== "skills" ? "is-active" : ""}" data-chub-action="set-tab" data-chub-tab="local">
          <span class="chub-arch-step">03 · 消费端</span>
          <strong class="chub-arch-title">本机与云端 AI 助手</strong>
          <span class="chub-arch-meta">已接入 ${fmtNum(connectedClientsCount)} 本机${remoteGrantsCnt > 0 ? ` · ${fmtNum(remoteGrantsCnt)} 云端` : ""}</span>
        </button>
      </div>
    </section>
  `;

  const slimTipTitle = `有 ${fmtNum(legacy4LayerCount)} 款客户端使用旧版多文件配置（合计约 ~${_fmtTokShort(totalStartupTokens)} tokens${totalStartupTokens > afterSlimTotal && legacyBeforeSum > targetSlimSum ? `，可降至 ~${_fmtTokShort(afterSlimTotal)} tokens` : ""}），点击一键切换轻量模式`;
  const slimTipHtml = (!isLocalPaused && legacy4LayerCount > 0 && !STATE.agentsSlimTipDismissed) ? `
    <div class="chub-slim-tip chub-slim-tip--inline" role="note" aria-label="轻量模式优化建议" title="${esc(slimTipTitle)}">
      <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ag-action="slim-down-all" ${chub.hygieneBusy ? "disabled" : ""}>${chub.hygieneBusy ? "切换中…" : `一键切轻量 (${fmtNum(legacy4LayerCount)})`}</button>
      <button type="button" class="md-icon-btn chub-slim-tip-close" data-ag-action="dismiss-slim-tip" aria-label="关闭提示" title="暂不提醒">×</button>
    </div>
  ` : "";

  const pausedNoticeHtml = needsRecovery ? `
    <div class="chub-paused-banner" role="alert">
      <span>暂停配置无法读取。本机记忆读取已停止，原配置已保留。请先从已核对的备份恢复 agent_pause_snapshot.json，再刷新此页。</span>
    </div>
  ` : isLocalPaused ? `
    <div class="chub-paused-banner" role="status">
      <span>已暂停本机助手读取和整理。采集设置不变。现在断开的助手不会随其他助手一起恢复。云端授权需单独管理。</span>
      <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ag-action="toggle-clean-room" ${chub.hygieneBusy ? "disabled" : ""}>${chub.hygieneBusy ? "恢复中…" : "恢复记忆接入"}</button>
    </div>
  ` : "";

  const pauseSwitchHtml = activeSubTab === "local" && !chub.localLoadError ? `
    <label class="md-switch-wrap chub-head-pause" title="暂停本机记忆接入。云端授权请在云端 Agent 中单独管理。">
      <span class="chub-head-pause-lbl">${isLocalPaused ? "已暂停接入" : "暂停接入"}</span>
      <button
        type="button"
        class="md-switch ${isLocalPaused ? "on" : ""}"
        role="switch"
        aria-checked="${isLocalPaused ? "true" : "false"}"
        aria-label="暂停向 Agent 提供记忆"
        data-ag-action="toggle-clean-room"
        ${chub.hygieneBusy || needsRecovery ? "disabled" : ""}
      ></button>
    </label>
  ` : "";

  const headActionHtml = `
    <button
      type="button"
      class="md-btn md-btn--text md-btn--compact chub-how-trigger ${howCollapsed ? "" : "is-open"}"
      data-ag-action="toggle-how"
      aria-expanded="${howCollapsed ? "false" : "true"}"
      title="查看 AI 如何按需读取你的记忆"
    >? 工作原理</button>
    ${pauseSwitchHtml}
    ${activeSubTab !== "local"
      ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-chub-action="refresh-overview">刷新状态</button>` : ""}
  `;

  const pendingDetectedCount = effectiveClients.filter(
    (c) => c && (c.installed || c.detected) && !c.connected && !c.paused && !c.parse_error && !c.layers?.mcp?.disabled,
  ).length;
  const hasNoClients = !isLocalPaused && detectedCount === 0 && connectedClientsCount === 0 && connectedCount === 0
    && !effectiveClients.some(c => c.paused || c.parse_error || c.layers?.mcp?.disabled);
  const allDetectedConnected = !isLocalPaused && detectedCount > 0 && pendingDetectedCount === 0
    && Math.max(connectedClientsCount, connectedCount) >= detectedCount;
  const invalidDetected = effectiveClients.some(c => (c.installed || c.detected) && c.parse_error);
  const bulkBtnDisabled = Boolean(!pendingDetectedCount || invalidDetected || chub.installingAll
    || isLocalPaused || allDetectedConnected || chub.hygieneBusy || chub.layerBusyKey || _changingAgentClients.size);
  const bulkBtnLabel = chub.installingAll
    ? "批量接入中…"
    : (isLocalPaused
      ? "已暂停接入"
      : (invalidDetected ? "请先检查异常配置" : allDetectedConnected ? "全部已接入 ✓"
        : pendingDetectedCount ? "一键接入全部" : "没有可接入的客户端"));

  const tabPurpose = {
    remote: "单独授权云端助手，管理可读范围和撤销权限。",
    skills: "管理助手可用的技能和说明。安装技能不会自动授权访问资料。"
  };
  const tabBarHtml = `
    <div class="chub-tab-bar chub-tab-bar--unified">
      <div class="md-seg" role="tablist" aria-label="Agent 接入通道">
        <button type="button" class="md-seg-btn ${activeSubTab === "local" ? "on" : ""}" role="tab" aria-selected="${activeSubTab === "local" ? "true" : "false"}" data-chub-action="set-tab" data-chub-tab="local">
          本机 Agent
        </button>
        <button type="button" class="md-seg-btn ${activeSubTab === "remote" ? "on" : ""}" role="tab" aria-selected="${activeSubTab === "remote" ? "true" : "false"}" data-chub-action="set-tab" data-chub-tab="remote">
          云端 Agent${remoteRunning ? ` · ${fmtNum(remoteGrantsCnt)}` : ""}
        </button>
        <button type="button" class="md-seg-btn ${activeSubTab === "skills" ? "on" : ""}" role="tab" aria-selected="${activeSubTab === "skills" ? "true" : "false"}" data-chub-action="set-tab" data-chub-tab="skills">
          Skills (${fmtNum(skillsCount)})
        </button>
      </div>
      ${activeSubTab === "local" && !chub.localLoadError ? `
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="more-local"
          aria-expanded="${Boolean(chub.moreLocal)}" aria-controls="agLocalActions">更多操作</button>
        <div class="chub-local-acts" id="agLocalActions" ${chub.moreLocal ? "" : "hidden"}>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-chub-action="refresh-overview">重新检测</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="open-memory-import">导入已有记忆</button>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-chub-action="set-tab" data-chub-tab="portable">复制一次性简报</button>
          ${slimTipHtml}
          ${!hasNoClients ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-chub-action="install-all-local"
            ${bulkBtnDisabled ? "disabled" : ""}>${bulkBtnLabel}</button>` : ""}
        </div>
      ` : ""}
    </div>
  `;

  const localTabBodyHtml = chub.localLoadError ? `
    <div class="ag-empty" role="alert">无法更新客户端列表，请检查本地引擎后重试。
      <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-chub-action="refresh-overview">重新检测</button>
    </div>` : `
    <div class="agent-grid ag-local">
    ${pausedNoticeHtml}
    <div class="chub-local-scope-note">
      <div class="ag-scope-explainer" role="note">按本机客户端配置，同一配置下的新会话可按需使用。无需逐个项目或会话接入，项目的信任设置仍可能限制调用。</div>
      <strong>手动连接本机助手后，它可以按需读取授权内容，也可能将内容发送给模型服务。</strong>
      <details data-ag-fold="scope" ${folds.has("scope") ? "open" : ""}>
        <summary>访问范围与验证</summary>
        <p>先点「验证连接」，按客户端提示重启或新开会话，再问「${esc(_agentTrialQuestion)}」。在会话里查看工具调用和返回的依据。</p>
        <p>默认范围为记忆 · 知识库 · Vault T1。已接入的客户端可在「详情」中管理，云端需要单独授权。</p>
        <p>「测试连接」仅检查本机 MCP 服务。「验证连接」会核对单个客户端的配置并读取隔离样例。请在客户端新会话中确认实际调用。</p>
      </details>
    </div>
    ${hasNoClients ? `<div class="ag-empty" role="status">尚未检测到本机助手。请先安装并打开客户端，然后重新检测。
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-chub-action="refresh-overview">重新检测</button></div>` : ""}
    ${_localClientGroups(effectiveClients, chub, isLocalPaused, needsRecovery, folds)}
    <details class="ag-fold ag-diagnostics" data-ag-fold="diagnostics" ${folds.has("diagnostics") ? "open" : ""}>
      <summary>本机 MCP 测试与手动配置</summary>
      <div class="ag-test-heading">
        <span>检查 Raw Memory 本机服务，不会调用任何客户端。</span>
        <button type="button" class="md-btn md-btn--filled md-btn--compact" ${testBlocked ? "disabled" : ""}
          data-ag-action="run-handshake" data-scroll-preview="1" title="仅测试本机 MCP 服务，不调用客户端">${STATE.agentsTesting ? "测试中…" : "测试连接"}</button>
      </div>
    <div class="tl-group-lbl">连接测试与上下文预览</div>
    <section class="md-surface-card ap-card">
      <div class="chub-test-note">这里选择的模式用于测试、MCP 配置片段和工具清单。不会更改已接入的客户端。</div>
      <div class="chub-test-row">
        <select id="agentTestProfile" aria-label="测试 MCP 模式" data-chub-change="agent-test-profile" ${testBlocked ? "disabled" : ""}>
          <option value="brief" ${briefTest ? "selected" : ""}>只读简报 · 2 个工具</option>
          <option value="lite" ${briefTest ? "" : "selected"}>极简 MCP · 含写入</option>
        </select>
        ${briefTest ? "" : `<input id="agentPreviewQuery" type="text" aria-label="模拟提问" value="${esc(STATE.agentsPreviewQuery || "")}" placeholder="输入模拟提问，或留空预览近期上下文" ${testBlocked ? "disabled" : ""} />`}
        <button type="button" class="md-btn md-btn--tonal" ${testBlocked ? "disabled" : ""} data-ag-action="run-handshake">${STATE.agentsTesting ? "测试中…" : briefTest ? "检查只读工具" : "预览上下文"}</button>
      </div>
      <div class="chub-test-note">${briefTest ? "仅检查本机服务的工具与资源，不读取简报。更改配置后，请重启客户端。" : "预览仅在本机生成。测试成功后，还需在客户端验证实际调用。"}</div>
      ${testResultHtml}
    </section>

    <div class="tl-group-lbl">手动配置片段 · ${briefTest ? "只读简报 MCP" : "极简 MCP，含写入"}</div>
    <section class="md-surface-card ap-card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px;">
        <div class="md-seg" role="tablist" aria-label="配置格式">
          <button type="button" class="md-seg-btn ${snippetTab === "skill" ? "on" : ""}" data-ag-action="set-snippet-tab" data-tab="skill">CLI Skill</button>
          <button type="button" class="md-seg-btn ${snippetTab === "json" ? "on" : ""}" data-ag-action="set-snippet-tab" data-tab="json">MCP JSON</button>
          <button type="button" class="md-seg-btn ${snippetTab === "toml" ? "on" : ""}" data-ag-action="set-snippet-tab" data-tab="toml">Codex TOML</button>
          <button type="button" class="md-seg-btn ${snippetTab === "rule" ? "on" : ""}" data-ag-action="set-snippet-tab" data-tab="rule">常驻规则</button>
          <button type="button" class="md-seg-btn ${snippetTab === "dream" ? "on" : ""}" data-ag-action="set-snippet-tab" data-tab="dream">整理指令</button>
          <button type="button" class="md-seg-btn ${snippetTab === "prompt" ? "on" : ""}" data-ag-action="set-snippet-tab" data-tab="prompt">策展提示</button>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ag-action="copy-snippet" data-kind="${esc(snippetTab)}" ${!snippetText || isLocalPaused ? "disabled" : ""}>复制</button>
      </div>
      <pre class="code-pre">${esc(snippetText)}</pre>
    </section>

    <div class="tl-group-lbl">${briefTest ? "只读简报" : "极简 MCP"} 的工具（共 ${tools.length} 项）</div>
    <section class="md-surface-card ap-card">
      <div style="font-size:11px;font-weight:600;color:var(--muted);margin-bottom:6px;">按需读取（仅读取已开启来源，高敏凭据自动隔离至 Vault）</div>
      <div class="tool-grid" style="margin-bottom:14px;">
        ${readTools.map(t => `<div class="tool-card"><div class="mono" style="font-size:11.5px;font-weight:600;color:var(--fg);">${esc(t.name)}</div><div style="font-size:11.5px;color:var(--fg-2);margin-top:2px;">${esc(t.desc)}</div></div>`).join("")}
      </div>
      ${curateTools.length ? `<div style="font-size:11px;font-weight:600;color:var(--muted);margin-bottom:6px;">写入与整理</div>` : ""}
      <div class="tool-grid">
        ${curateTools.map(t => `<div class="tool-card"><div class="mono" style="font-size:11.5px;font-weight:600;color:var(--fg);">${esc(t.name)}</div><div style="font-size:11.5px;color:var(--fg-2);margin-top:2px;">${esc(t.desc)}</div></div>`).join("")}
      </div>
    </section>
    </details>
    </div>
  `;

  const tabBodyHtml = activeSubTab === "skills"
    ? (typeof renderSkillsCenterTabHtml === "function" ? renderSkillsCenterTabHtml() : "")
    : (activeSubTab === "remote"
      ? _renderRemoteAgentsTabHtml(chub)
      : (activeSubTab === "portable" ? _renderPortableBriefTabHtml(chub) : localTabBodyHtml));

  el.innerHTML = `
    <div class="tl-head">
      <div>
        <h1 class="tl-title">接入 Agent</h1>
        ${tabPurpose[activeSubTab] ? `<div class="tl-sub">${esc(tabPurpose[activeSubTab])}</div>` : ""}
      </div>
      <div class="tl-head-actions">
        ${headActionHtml}
      </div>
    </div>

    ${howDrawerHtml}

    ${activeSubTab === "portable"
      ? '<button type="button" class="md-btn md-btn--text" data-chub-action="set-tab" data-chub-tab="local">返回本机 Agent</button>'
      : tabBarHtml}

    ${tabBodyHtml}

    ${_renderInjectionPreviewModalHtml(chub)}
    ${_renderAgentMemoryImportModalHtml(chub)}
  `;
  if (focusedFold) {
    const fold = Array.from(el.querySelectorAll("details[data-ag-fold]")).find(n => n.dataset.agFold === focusedFold);
    fold?.querySelector("summary")?.focus({ preventScroll: true });
  } else if (focus?.clientId && focus.agAction) {
    const row = Array.from(el.querySelectorAll(".ag-row")).find(r => r.dataset.clientId === focus.clientId);
    const buttons = Array.from(row?.querySelectorAll("button[data-ag-action]") || []);
    const next = buttons.find(b => b.dataset.agAction === focus.agAction && !b.disabled && !b.closest("[hidden]"))
      || buttons.find(b => b.dataset.agAction === "toggle-client-detail");
    const collapsed = next?.closest("details:not([open])");
    (collapsed?.querySelector("summary") || next)?.focus({ preventScroll: true });
  } else if (focus?.agAction || focus?.chubAction) {
    const same = Array.from(el.querySelectorAll("button:not(:disabled)")).find(b =>
      !b.closest("[hidden],details:not([open])") && b.dataset.agAction === focus.agAction
      && b.dataset.chubAction === focus.chubAction && b.dataset.chubTab === focus.chubTab
      && b.dataset.scrollPreview === focus.scrollPreview && b.dataset.tab === focus.tab);
    (same || el.querySelector('[role=tab][aria-selected=true]'))?.focus({ preventScroll: true });
  }
}

// ==================== Connector Hub & Community Marketplace (Obsidian / Magpie Style) ====================
async function loadContextHealthForPlugins() {
  if (typeof fetch !== "function") return;
  try {
    const data = await _apFetchJson("/api/v2/context/health");
    if (data && (data.dimensions || data.by_source || Array.isArray(data.sources))) {
      STATE.contextHealth = data;
      if (typeof CONTEXT_HEALTH_STATE !== "undefined" && CONTEXT_HEALTH_STATE) {
        CONTEXT_HEALTH_STATE.data = data;
        CONTEXT_HEALTH_STATE.loaded = true;
      }
      if (STATE.tab === "plugins") renderPlugins();
      if (STATE.tab === "today" && typeof renderTodayRailSlot === "function") renderTodayRailSlot();
    }
  } catch (_) {}
}

function _openRegularSourceDirectory() {
  STATE.pluginsSub = "market";
  STATE.pluginOriginFilter = "all";
  STATE.pluginMarketSelected = null;
  STATE.pluginMarketQuery = "";
  STATE.pluginMarketCategory = "all";
  STATE.pluginShowManual = false;
  switchTab("plugins");
}

// A local catalog is independent from subscribed registries and never initiates a sync.
async function _loadBundledCatalog() {
  const seq = _apNextSeq("bundledCatalog");
  STATE.bundledCatalog = { loading: true, items: STATE.bundledCatalog?.items || [] };
  let items = null;
  let unsupported = false;
  try {
    const data = await _apFetchJson("/api/plugins/bundled", { maxRetries: 0 });
    if (Array.isArray(data?.items)) items = data.items.filter(x => x && x.id && x.source_namespace && !x.separate_extension);
  } catch (err) {
    // Only an older Hub without either capability should use the whole legacy catalog.
    unsupported = (err?.status === 404 || err?.status === 405) &&
      !STATE.plugins?.bundled_sources && !STATE.bundledCatalog?.items?.length;
  }
  if (!_apIsLatestSeq("bundledCatalog", seq)) return;
  STATE.bundledCatalog = { items: items || [], failed: items === null && !unsupported, unsupported };
  if (STATE.tab === "plugins") renderPlugins();
}

function _includeBundledSources(out, installedById, healthBySrc) {
  const all = STATE.bundledCatalog?.items || [];
  for (const b of all) {
    const ns = b.source_namespace;
    const installed = installedById[b.id];
    const existing = out.find(c => c.source_namespace === ns && c.origin === "official");
    if (installed && (installed.separate_extension || installed.source_namespace !== ns
      || !String(installed.origin || "").startsWith("bundled:"))) continue;
    if (b.conflict && out.some(c => c.source_namespace === ns && c.installed)) continue;
    const registered = out.find(c => c.origin === "community" && c.id === b.id);
    if (registered?.separate_extension) continue;
    // Registry versions cannot promote an independent extension or shadow a reviewed local driver.
    for (let i = out.length - 1; i >= 0; i--) {
      const other = out[i];
      if (other !== registered && other.origin === "community" && !other.installed
        && !other.separate_extension && other.source_namespace === ns) out.splice(i, 1);
    }
    // Keep a single home for pre-existing modules, including their native switches.
    if (existing) {
      if (registered && !registered.installed) out.splice(out.indexOf(registered), 1);
      existing.bundle = b;
      existing.bundleInstalled = Boolean(installed);
      existing.bundleEnabled = Boolean(installed?.enabled);
      existing.bundlePaused = Boolean(installed?.capture_paused);
      continue;
    }
    if (b.builtin && registered?.installed) continue;
    const entry = {
      ...(registered || {}),
      id: b.id, source_namespace: ns, name: b.name, description: b.description, icon: b.icon,
      version: installed?.version || b.version, author: "Raw Memory", origin: "official", tier: "bundled",
      bundle: b, bundleInstalled: Boolean(installed), installed: Boolean(installed),
      enabled: Boolean(installed?.enabled), capture_paused: Boolean(installed?.capture_paused),
      counts_total: installed?.counts?.total || 0, consumption_mode: installed?.consumption_mode || _defaultConsumptionModeFor(ns),
      health: healthBySrc[ns] || null, actions: installed?.actions || [], daemon_status: {},
      market_sha256: "", has_update: false, download_url: "", repository: "", disclaimer: "",
    };
    if (registered) Object.assign(registered, entry);
    else out.push(entry);
  }
}

function _bundleAction(item) {
  const b = item.bundle;
  if (!b) return "";
  if (item.bundleInstalled) {
    const resume = item.tier === "builtin" && !item.bundleEnabled && item.enabled
      ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="toggle-enabled"
           data-enabled="1" data-resume-capture="${item.bundlePaused ? "1" : "0"}" data-plugin-id="${esc(b.id)}">恢复采集</button>` : "";
    return `${resume}<button type="button" class="md-btn md-btn--outlined md-btn--compact"
      data-pl-action="bundle-setup" data-plugin-id="${esc(b.id)}" aria-label="设置 ${esc(item.name)} 的采集范围">采集范围</button>`;
  }
  const unavailable = b.conflict ? "已有其他同源连接器" : (b.module_disabled ? "请先开启上方模块" :
    b.installed ? "请刷新连接器状态" : (!b.available || b.default_device_bound !== true) ? "当前不可连接" : "");
  if (unavailable) return `<span class="settings-row-s">${esc(unavailable)}</span>`;
  return `<button type="button" class="md-btn md-btn--tonal md-btn--compact"
    data-pl-action="bundle-setup" data-plugin-id="${esc(b.id)}" aria-label="选择 ${esc(item.name)} 的采集范围并连接">选择范围并连接</button>`;
}

function _bundleScopeField(field, index, config) {
  const id = "bundleField" + index;
  const value = config[field.key] ?? field.default;
  const label = esc(field.label || field.key);
  const desc = field.description ? `<small id="${id}Hint">${esc(field.description)}</small>` : "";
  const attrs = `id="${id}" data-scope-key="${esc(field.key)}"${field.required ? " required" : ""}${desc ? ` aria-describedby="${id}Hint"` : ""}`;
  if (field.type === "boolean") {
    return `<label class="ch-scope-choice" for="${id}">
      <input type="checkbox" ${attrs}${value === true ? " checked" : ""}><span>${label}${desc}</span>
    </label>`;
  }
  const input = field.type === "select"
    ? `<select ${attrs}>${(field.options || []).map(o => `<option value="${esc(o.value)}"${value === o.value ? " selected" : ""}>${esc(o.label)}</option>`).join("")}</select>`
    : `<textarea ${attrs} rows="2" spellcheck="false" placeholder="${esc(field.placeholder || "")}">${esc(Array.isArray(value) ? value.join("\n") : String(value || ""))}</textarea>`;
  return `<div class="ch-scope-field"><label for="${id}">${label}${field.required ? "（必填）" : ""}</label>${input}${desc}</div>`;
}

function _scopeError(detail, field) {
  if (detail?.code === "invalid_scope") {
    if (field?.type === "string_list") return `请核对「${field.label}」。每行填写一项，目录须已存在且可读取。`;
    return "请至少选择一项要采集的内容，并核对必需的关联选项。";
  }
  return ({
    existing_config: "已保留之前的设置。请按原范围重新连接，以免覆盖已有配置。",
    module_disabled: "请先返回连接器列表，开启对应模块。",
    already_installed: "该连接器已安装。请刷新目录后选择「采集范围」。",
    namespace_conflict: "已有同源连接器。请返回目录查看当前连接。",
    connector_unavailable: "该连接器当前不可用，请检查应用版本和系统支持。",
  })[detail?.code] || "未能确认保存结果。请刷新目录，核对当前连接状态后再试。";
}

function _openBundleSetup(trigger) {
  if (document.getElementById("bundleSetup")) return;
  const id = trigger.dataset.pluginId;
  const item = _collectUnifiedConnectors().find(c => c.bundle?.id === id);
  const b = item?.bundle;
  const edit = Boolean(item?.bundleInstalled);
  const schema = b?.settings_schema;
  const installed = (STATE.plugins?.plugins || []).find(p => p.id === id);
  if (!b || b.default_device_bound !== true || b.conflict || b.separate_extension
      || (!edit && (!b.available || b.installed)) || edit !== Boolean(installed)
      || !Array.isArray(schema) || !schema.length || schema.some(f => !f || f.secret || !/^[a-z][a-z0-9_]*$/.test(f.key || "")
        || !["boolean", "select", "string_list"].includes(f.type))) {
    showToast("连接信息已变化，请先刷新目录。");
    return;
  }
  const dialog = document.createElement("dialog");
  dialog.id = "bundleSetup";
  dialog.className = "ch-scope";
  dialog.setAttribute("aria-labelledby", "bundleTitle");
  dialog.setAttribute("aria-describedby", "bundleDescription");
  dialog.innerHTML = `
    <form autocomplete="off">
      <header>
        <div class="row-ic" aria-hidden="true">${channelIconSvg(b.icon || "plug")}</div>
        <div>
          <h2 id="bundleTitle">${esc(b.name)} · 采集范围</h2>
          <p id="bundleDescription">${esc(b.permission_hint || "")}${esc(b.scope_hint || "")}</p>
        </div>
      </header>
      <fieldset aria-label="选择收录内容">
        ${schema.map((field, i) => _bundleScopeField(field, i, installed?.config || {})).join("")}
      </fieldset>
      <footer>
        <p>${edit ? "新范围从下次同步起生效，已有记录可单独撤回。" : "连接后按所选范围采集。"}手动连接的本机 Agent 可使用新记录。</p>
        <div class="ch-scope-status" role="alert" aria-live="assertive"></div>
        <div class="ch-scope-actions">
          <button type="button" class="md-btn md-btn--outlined" data-scope-close>取消</button>
          <button type="submit" class="md-btn md-btn--filled">${edit ? "保存范围" : "确认并连接"}</button>
        </div>
      </footer>
    </form>`;
  const form = dialog.querySelector("form");
  const inputs = Array.from(form.querySelectorAll("[data-scope-key]"));
  const cancel = form.querySelector("[data-scope-close]");
  const status = form.querySelector('[role="alert"]');
  const submit = form.querySelector('[type="submit"]');
  const idle = submit.textContent;
  const close = () => {
    if (dialog.open && typeof dialog.close === "function") dialog.close();
    dialog.remove();
    if (trigger.isConnected) trigger.focus();
    else document.getElementById("pluginMarketSearchInput")?.focus();
  };
  const busy = value => {
    form.setAttribute("aria-busy", String(value));
    cancel.disabled = submit.disabled = form.querySelector("fieldset").disabled = value;
    submit.textContent = value ? "正在保存…" : idle;
  };
  const fail = (detail) => {
    busy(false);
    const index = schema.findIndex(f => f.key === detail?.field);
    status.textContent = _scopeError(detail, schema[index]);
    if (index !== -1) {
      inputs[index].setAttribute("aria-invalid", "true");
      inputs[index].focus();
    } else submit.focus();
  };
  cancel.addEventListener("click", close);
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    if (!submit.disabled) close();
  });
  form.addEventListener("input", event => {
    event.target.removeAttribute("aria-invalid");
    status.textContent = "";
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const config = Object.create(null);
    for (const [index, field] of schema.entries()) {
      const input = inputs[index];
      const value = field.type === "boolean" ? input.checked
        : field.type === "select" ? input.value : input.value.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
      if (field.required && field.type !== "boolean" && !value.length) {
        fail({code: "invalid_scope", field: field.key});
        return;
      }
      config[field.key] = value;
    }
    busy(true);
    status.textContent = "";
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), 30000) : null;
    try {
      const url = edit ? `/api/plugins/${encodeURIComponent(id)}/config` : `/api/plugins/bundled/${encodeURIComponent(id)}/connect`;
      const data = await _apFetchJson(url, {
        maxRetries: 0, method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify(edit ? {config} : {confirm: true, config}),
        ...(controller ? {signal: controller.signal} : {}),
      });
      const confirmed = edit ? data.plugin_id === id :
        data.id === id && data.source_namespace === b.source_namespace && data.enabled === true && data.installed === true;
      if (data.ok !== true || !confirmed) {
        fail(data.detail);
        return;
      }
    } catch (error) {
      fail(error?.body?.detail || null);
      return;
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
    close();
    STATE.pluginMarketSelected = item.id;
    STATE.bundledCatalog = null;
    showToast(edit ? "已保存采集范围。" : "已连接。点「立即同步」可检查首次采集结果。");
    await Promise.allSettled([loadPlugins(), typeof loadChannels === "function" ? loadChannels() : null]);
  });
  document.body.appendChild(dialog);
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
  inputs[0]?.focus();
}

async function loadPlugins() {
  const seq = _apNextSeq("plugins");
  if (_pluginsAbortCtrl) {
    try { _pluginsAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _pluginsAbortCtrl = ctrl;
  try {
    const data = await _apFetchJson("/api/plugins", ctrl ? { signal: ctrl.signal } : {});
    if (!_apIsLatestSeq("plugins", seq)) return;
    STATE.plugins = data;
    if (STATE.tab === "plugins") _loadBundledCatalog();
    renderPlugins();
    renderSidebar();
    loadContextHealthForPlugins();
    await prefetchSubscribedRegistries(false);
  } catch (err) {
    if (err && err.name === "AbortError") return;
    console.error(err);
  }
}

function _humanizeRegistryError(rawErr) {
  const s = String(rawErr || "").trim();
  if (!s) return "暂时无法刷新社区目录，请稍后重试";
  if (/backend\.max_conn|max_conn\s+reached|too many connections|503\b|service unavailable/i.test(s)) {
    return "社区目录源（GitHub CDN）当前连接繁忙，请稍后点击「重试刷新」";
  }
  if (/timed?\s*out|timeout|ETIMEDOUT/i.test(s)) {
    return "连接社区目录超时，请检查网络或代理设置后重试";
  }
  if (/ENOTFOUND|getaddrinfo|nodename nor servname|name or service not known|DNS/i.test(s)) {
    return "无法解析目录源域名，请检查网络连接或代理配置";
  }
  if (/429\b|rate limit/i.test(s)) {
    return "请求过于频繁触发限流，请稍后再试";
  }
  if (/ECONNREFUSED|connection refused|failed to fetch|networkerror/i.test(s)) {
    return "暂时无法连接社区目录源，请检查网络后重试";
  }
  if (/404\b|not found/i.test(s)) {
    return "未找到社区目录文件（404），请检查订阅地址是否正确";
  }
  return s.replace(/\s*\(Backend\.[^)]*\)/gi, "");
}

async function prefetchSubscribedRegistries(forceRefresh) {
  if (typeof fetch !== "function") return;
  const regs = ((STATE.plugins || {}).registries || []);
  if (!regs.length) return;
  if (!STATE.pluginRegistryErrors) STATE.pluginRegistryErrors = {};
  const targets = regs.filter(r => forceRefresh || !STATE.pluginRegistryCatalogs[r.url]);
  if (!targets.length) return;
  const seq = ++_registryPrefetchSeq;
  STATE.pluginCatalogLoading = true;
  if (STATE.tab === "plugins") renderPlugins();
  await Promise.allSettled(
    targets.map(async r => {
      try {
        const qs = "url=" + encodeURIComponent(r.url) + (forceRefresh ? "&refresh=true" : "");
        const data = await _apFetchJson("/api/plugins/registries/catalog?" + qs, { maxRetries: 0 });
        if (seq !== _registryPrefetchSeq) return;
        if (data) {
          STATE.pluginRegistryCatalogs[r.url] = data;
          delete STATE.pluginRegistryErrors[r.url];
        }
      } catch (err) {
        if (seq !== _registryPrefetchSeq) return;
        STATE.pluginRegistryErrors[r.url] = _apErrMsg(err, "无法连接目录源");
      }
    })
  );
  if (seq !== _registryPrefetchSeq) return;
  STATE.pluginCatalogLoading = false;
  if (STATE.tab === "plugins") renderPlugins();
}

const _PEP440_STAGE_EXPAND = { dev: "dev", a: "alpha", alpha: "alpha", b: "beta", beta: "beta", rc: "rc" };

function _parseSemverParts(raw) {
  const cleaned = String(raw ?? "0").trim().replace(/^v/i, "").split("+")[0];
  let coreStr = cleaned;
  let preStr = "";
  let pepStage = "";
  const m = cleaned.match(
    /^(\d+(?:\.\d+)*)(?:-(.+)|\.?(dev|alpha|beta|rc|a|b)(?:\.?(\d.*))?|\.(?!\d)(.+)|([^\d.].*))?$/i
  );
  if (m) {
    coreStr = m[1];
    if (m[2]) {
      preStr = m[2];
    } else if (m[3]) {
      pepStage = _PEP440_STAGE_EXPAND[m[3].toLowerCase()] || m[3].toLowerCase();
      preStr = m[4] !== undefined ? `${pepStage}.${m[4]}` : pepStage;
    } else if (m[5] || m[6]) {
      preStr = (m[5] || m[6]).replace(/^[._-]+/, "");
    }
  }
  const core = coreStr.split(".").map(x => (/^\d+$/.test(x) ? parseInt(x, 10) : 0));
  const pre = [];
  if (preStr) {
    preStr.split(".").filter(Boolean).forEach((tok, idx) => {
      const low = tok.toLowerCase();
      if (/^\d+$/.test(low)) {
        pre.push({ num: true, val: parseInt(low, 10) });
        return;
      }
      if (idx === 0) {
        const splitNum = low.match(/^(dev|alpha|beta|rc|a|b)(\d+)$/);
        if (splitNum) {
          pre.push({ num: false, val: _PEP440_STAGE_EXPAND[splitNum[1]] || splitNum[1] });
          pre.push({ num: true, val: parseInt(splitNum[2], 10) });
          return;
        }
      }
      pre.push({ num: false, val: low });
    });
  }
  return { core, pre };
}

function _cmpSemver(a, b) {
  const pa = _parseSemverParts(a);
  const pb = _parseSemverParts(b);
  const coreLen = Math.max(pa.core.length, pb.core.length, 3);
  for (let i = 0; i < coreLen; i++) {
    const da = pa.core[i] || 0;
    const db = pb.core[i] || 0;
    if (da !== db) return da > db ? 1 : -1;
  }
  if (!pa.pre.length && !pb.pre.length) return 0;
  if (!pa.pre.length) return 1;
  if (!pb.pre.length) return -1;
  const preLen = Math.max(pa.pre.length, pb.pre.length);
  for (let i = 0; i < preLen; i++) {
    const xa = pa.pre[i];
    const xb = pb.pre[i];
    if (!xa) return -1;
    if (!xb) return 1;
    if (xa.num && xb.num) {
      if (xa.val !== xb.val) return xa.val > xb.val ? 1 : -1;
    } else if (xa.num !== xb.num) {
      return xa.num ? -1 : 1;
    } else if (xa.val !== xb.val) {
      if (i === 0 && (xa.val === "dev" || xb.val === "dev")) {
        return xa.val === "dev" ? -1 : 1;
      }
      return xa.val > xb.val ? 1 : -1;
    }
  }
  return 0;
}

async function _safePluginJson(resp) {
  const raw = await resp.json().catch(() => null);
  return (raw && typeof raw === "object" && !Array.isArray(raw)) ? raw : {};
}

function _pluginErrorDetail(obj, fallback) {
  if (obj && typeof obj.detail === "string" && obj.detail.trim()) return obj.detail.trim();
  return fallback;
}

function _marketCategoryFor(cp) {
  const ns = String(cp.source_namespace || "").toLowerCase();
  const ic = String(cp.icon || "").toLowerCase();
  if (["browser", "clipboard", "window", "voice", "ai_chat"].includes(ns)) return "system";
  if (ns.startsWith("notes.") || ic === "doc") return "notes";
  if (ns.startsWith("dev.") || ns.startsWith("tasks.") || ic === "code" || ic === "tasks") return "dev";
  if (ns.startsWith("calendar.") || ns.startsWith("email.") || ic === "calendar" || ic === "mail") return "schedule";
  if (ns.startsWith("im.") || ic === "chat" || (cp.ui_views || []).includes("im_threads")) return "im";
  return "other";
}

function _collectMarketplaceItems() {
  const regs = ((STATE.plugins || {}).registries || []);
  const byId = {};
  regs.forEach(r => {
    const cat = STATE.pluginRegistryCatalogs[r.url];
    if (!cat || !Array.isArray(cat.plugins)) return;
    cat.plugins.forEach(cp => {
      if (!cp || !cp.id) return;
      const existing = byId[cp.id];
      if (!existing || _cmpSemver(cp.version, existing.version) > 0) {
        byId[cp.id] = { ...cp, _registry_name: r.name || cat.name || r.url, _registry_url: r.url };
      }
      if (existing?.separate_extension || cp.separate_extension) byId[cp.id].separate_extension = true;
    });
  });
  return Object.values(byId);
}

const _OFFICIAL_DESC_ZH = {
  browser: "收录已选择的浏览器历史、书签和搜索词。浏览器扩展可另外保存页面正文与摘录。",
  ai_chat: "同步本机 AI 工具的会话，支持按项目浏览，也能手工导入导出文件。",
  clipboard: "记录剪贴板文本、链接和图片信息。自动跳过密码管理器与敏感内容。",
  window: "在获得系统授权后，记录前台应用、窗口标题和停留时长。",
  voice: "同步录音库或本地收件箱中的音频，支持离线转写和按时间回听。",
  "calendar.local": "读取已选择的日历、提醒事项或导出的日程文件。",
  "notes.obsidian": "选择本机笔记库，在「知识」里浏览目录和 Markdown 内容。",
  "dev.github": "使用已登录的 GitHub CLI，同步选定的提交、议题和合并请求。",
};

const _MARKET_CATEGORY_LABELS = {
  system: "系统与浏览",
  notes: "笔记文档",
  dev: "研发与任务",
  schedule: "日程与邮件",
  im: "即时通讯",
  other: "扩展连接器",
};

function _defaultConsumptionModeFor(sourceNs) {
  const ns = String(sourceNs || "").trim().toLowerCase();
  if (ns === "calendar.local") return "live_state";
  if (ns === "dev.github" || ns === "dev.git") return "hybrid";
  return "narrative";
}

function _consumptionModeLabel(mode) {
  const m = String(mode || "").trim().toLowerCase();
  if (m === "live_state") return "实时态势";
  if (m === "hybrid") return "实时 + 沉淀";
  return "长期沉淀";
}

function _renderPluginContextFunnelHtml(item) {
  if (!item || !item.installed) return "";
  const h = item.health && typeof item.health === "object" ? item.health : null;
  const rawTot = Number((h && h.raw_total) ?? item.counts_total ?? 0);
  if (!h && rawTot <= 0) return "";
  const mode = (h && h.consumption_mode) || item.consumption_mode || _defaultConsumptionModeFor(item.source_namespace);
  const derived = Number((h && h.memories_count) || 0) + Number((h && h.decisions_count) || 0);
  const recalled = Number((h && h.recalled_count) || 0);
  const liveActive = Number((h && h.live_active_count) || 0);
  const starving = Boolean(h && h.starving);
  let text = "";
  if (mode === "live_state") {
    if (liveActive > 0) {
      text = rawTot > 0
        ? `实时状态 · ${fmtNum(liveActive)} 条活跃 · 已同步 ${fmtNum(rawTot)} 条`
        : `实时状态 · ${fmtNum(liveActive)} 条活跃`;
    } else {
      text = rawTot > 0
        ? `当前暂无活跃状态 · 已同步 ${fmtNum(rawTot)} 条`
        : "当前暂无活跃状态";
    }
  } else {
    text = `已同步 ${fmtNum(rawTot)} 条 · 衍生 ${fmtNum(derived)} 条记忆 · 被 AI 召回 ${fmtNum(recalled)} 次`;
  }
  return `<div class="pl-funnel-line"><span>${esc(text)}</span>${starving ? `<span class="chip amber pl-starving-chip">有积压待整理</span>` : ""}</div>`;
}

function _collectUnifiedConnectors() {
  const allChannels = ((STATE.channels || {}).channels || []);
  const installedPlugins = ((STATE.plugins || {}).plugins || []);
  const serverBuiltins = Array.isArray((STATE.plugins || {}).builtin_modules)
    ? STATE.plugins.builtin_modules
    : (Array.isArray((STATE.channels || {}).builtin_modules) ? STATE.channels.builtin_modules : null);
  const healthBySrc = (STATE.contextHealth && STATE.contextHealth.by_source && typeof STATE.contextHealth.by_source === "object")
    ? STATE.contextHealth.by_source
    : {};
  const installedById = {};
  installedPlugins.forEach(p => { installedById[p.id] = p; });
  // Package details can arrive after subscriptions or be unavailable. Reserve
  // installed and shipped identities before offering any marketplace action.
  const catalog = STATE.bundledCatalog;
  const reserved = new Map(Object.entries(STATE.plugins?.bundled_sources || {}));
  for (const b of catalog?.items || []) reserved.set(b.id, b.source_namespace);
  const sources = new Set(reserved.values());
  const unresolved = !reserved.size && (catalog?.loading || catalog?.failed);
  const marketById = {};
  _collectMarketplaceItems().forEach(cp => {
    const id = String(cp.id).trim().toLowerCase();
    const ns = String(cp.source_namespace || "").trim().toLowerCase();
    const local = installedById[id];
    if (local) {
      // Keep existing independently installed extensions updatable.
      if (String(local.origin || "").startsWith("bundled:") || (ns && local.source_namespace !== ns)) return;
    } else if (reserved.has(id) || sources.has(ns) || (unresolved && !cp.separate_extension)) return;
    marketById[cp.id] = cp;
  });

  const out = [];
  const builtinOfficialSources = new Set();

  // 1. Official built-in core & promoted official modules
  if (Array.isArray(serverBuiltins)) {
    serverBuiltins
      .filter(m => m && m.source && m.source !== "vault")
      .sort((a, b) => {
        const ia = CHANNEL_ORDER.indexOf(a.source);
        const ib = CHANNEL_ORDER.indexOf(b.source);
        return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      })
      .forEach(mod => {
        const src = String(mod.source);
        if (mod.builtin_official || mod.category === "builtin_official") {
          builtinOfficialSources.add(src);
        }
        const mode = mod.consumption_mode || _defaultConsumptionModeFor(src);
        out.push({
          id: `official:${src}`,
          origin: "official",
          tier: "builtin",
          builtin_official: Boolean(mod.builtin_official || mod.category === "builtin_official"),
          toggleable: Boolean(mod.toggleable),
          unified_into: mod.unified_into || null,
          ui_views: Array.isArray(mod.ui_views) && mod.ui_views.length ? mod.ui_views : ["raw_stream"],
          reconciled_legacy_plugin: Boolean(mod.reconciled_legacy_plugin),
          legacy_plugin_id: mod.legacy_plugin_id || null,
          legacy_sync_action_id: mod.legacy_sync_action_id || null,
          legacy_sync_action_label: mod.legacy_sync_action_label || null,
          name: channelDisplayName({ ...mod, is_plugin: false }),
          version: "内置",
          author: "Raw Memory 官方",
          description: _OFFICIAL_DESC_ZH[src] || mod.description || "",
          disclaimer: "",
          source_namespace: src,
          icon: mod.icon || src,
          consumption_mode: mode,
          health: healthBySrc[src] || null,
          installed: true,
          enabled: mod.enabled !== false,
          counts_total: (mod.counts || {}).total || 0,
          collector_name: mod.collector_name || null,
          has_update: false,
          latest_version: null,
          download_url: "",
          repository: "",
          sha256: "",
          daemon_status: {},
          actions: [],
        });
      });
  } else {
    allChannels
      .filter(c => !c.is_plugin && c.source !== "vault" && c.category !== "reserved" && c.category !== "planned")
      .sort((a, b) => {
        const ia = CHANNEL_ORDER.indexOf(a.source);
        const ib = CHANNEL_ORDER.indexOf(b.source);
        return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      })
      .forEach(ch => {
        const mode = ch.consumption_mode || _defaultConsumptionModeFor(ch.source);
        out.push({
          id: `official:${ch.source}`,
          origin: "official",
          tier: "builtin",
          builtin_official: Boolean(ch.builtin_official || ch.category === "builtin_official"),
          toggleable: Boolean(ch.toggleable),
          unified_into: ch.unified_into || null,
          ui_views: Array.isArray(ch.ui_views) && ch.ui_views.length ? ch.ui_views : ["raw_stream"],
          name: channelDisplayName(ch),
          version: "内置",
          author: "Raw Memory 官方",
          description: _OFFICIAL_DESC_ZH[ch.source] || ch.description || "",
          disclaimer: "",
          source_namespace: ch.source,
          icon: ch.icon || ch.source,
          consumption_mode: mode,
          health: healthBySrc[ch.source] || null,
          installed: true,
          enabled: ch.enabled !== false,
          counts_total: (ch.counts || {}).total || 0,
          collector_name: ch.collector_name || null,
          has_update: false,
          latest_version: null,
          download_url: "",
          repository: "",
          sha256: "",
          daemon_status: {},
          actions: [],
        });
      });
  }

  // 2. Community connectors (external .rmplugin isolated ecosystem; deduplicate namespaces already promoted to active built-ins)
  const communityIds = Array.from(new Set([...Object.keys(installedById), ...Object.keys(marketById)]));
  communityIds.forEach(pid => {
    const inst = installedById[pid] || null;
    if (String(inst?.origin || "").startsWith("bundled:") && !catalog?.items?.some(b => b.id === pid)) return;
    const mkt = marketById[pid] || null;
    const base = inst || mkt;
    if (!base) return;
    const ns = (inst && inst.source_namespace) || (mkt && mkt.source_namespace) || "";
    const separate = Boolean(inst?.separate_extension || mkt?.separate_extension);
    if (ns && builtinOfficialSources.has(ns) && !separate) return;
    const hasUpdate = Boolean(inst && mkt && _cmpSemver(mkt.version, inst.version) > 0);
    const instSha = String((inst && inst.sha256) || "").trim().toLowerCase();
    const mktSha = String((mkt && mkt.sha256) || "").trim().toLowerCase();
    const shaVerified = Boolean(inst && instSha && (!mktSha || instSha === mktSha));
    const mode = (inst && inst.consumption_mode && !(inst.schema_version === 1 && inst.consumption_mode === "narrative" && _defaultConsumptionModeFor(ns) !== "narrative"))
      ? inst.consumption_mode
      : ((mkt && mkt.consumption_mode) || _defaultConsumptionModeFor(ns));
    out.push({
      id: pid,
      origin: "community",
      tier: "community",
      separate_extension: separate,
      name: (inst && inst.name) || (mkt && mkt.name) || pid,
      version: (inst && inst.version) || (mkt && mkt.version) || "0.1.0",
      latest_version: mkt ? mkt.version : null,
      author: (inst && inst.author) || (mkt && mkt.author) || "Community",
      description: (inst && inst.description) || (mkt && mkt.description) || "",
      disclaimer: (inst && inst.disclaimer) || (mkt && mkt.disclaimer) || "",
      source_namespace: ns,
      icon: (inst && inst.icon) || (mkt && mkt.icon) || "plug",
      consumption_mode: mode,
      health: ns ? (healthBySrc[ns] || null) : null,
      ui_views: (inst && inst.ui_views) || (mkt && mkt.ui_views) || ["raw_stream"],
      installed: Boolean(inst),
      enabled: Boolean(inst && inst.enabled),
      capture_paused: Boolean(inst && inst.capture_paused),
      counts_total: inst ? ((inst.counts || {}).total || 0) : 0,
      collector_name: null,
      has_update: hasUpdate,
      download_url: (mkt && mkt.download_url) || "",
      repository: (mkt && mkt.repository) || (inst && inst.repository) || "",
      sha256: mktSha || instSha,
      market_sha256: mktSha,
      installed_sha256: instSha,
      sha256_verified: shaVerified,
      last_run: (inst && inst.last_run && typeof inst.last_run === "object") ? inst.last_run : null,
      log_tail: (inst && inst.log_tail) || "",
      daemon_status: (inst && inst.daemon_status) || {},
      actions: (inst && inst.actions) || [],
    });
  });

  _includeBundledSources(out, installedById, healthBySrc);
  return out;
}

async function toggleBuiltinModule(source, enabled) {
  const src = String(source || "").trim();
  if (!src) return;
  try {
    const data = await _apFetchJson("/api/channels/builtin-modules", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: src, enabled: Boolean(enabled) }),
    });
    if (Array.isArray(data.builtin_modules)) {
      if (STATE.plugins) STATE.plugins.builtin_modules = data.builtin_modules;
      if (STATE.channels) STATE.channels.builtin_modules = data.builtin_modules;
    }
    if (typeof loadChannels === "function") await loadChannels();
    await loadPlugins();
    renderSidebar();
    showToast(enabled ? "模块已开放，请核对采集范围与权限。" : "模块已关闭，已有记录保留。");
  } catch (err) {
    showToast("切换失败：" + String((err && err.message) || err));
  }
}

async function verifyPluginDirUi() {
  const dir_path = (document.getElementById("plugAuthorDir")?.value || "").trim();
  if (!dir_path) { showToast("请输入本地插件目录路径"); return; }
  showToast("正在运行静态安全扫描与临时本地 Hub 双轮幂等检验…");
  try {
    const res = await _apFetchJson("/api/plugins/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dir_path }),
    });
    STATE.pluginVerifyResult = res;
    renderPlugins();
    showToast(res.ok ? "✓ 规范自检全部通过" : "规范自检未通过，请查看下方门禁详情");
  } catch (err) {
    showToast("检验失败：" + _apErrMsg(err, "检验请求失败"));
  }
}

async function uploadPluginPackage(input) {
  if (!input || !input.files || !input.files.length) return;
  const file = input.files[0];
  showToast(`正在校验并安装插件包 ${file.name}…`);
  try {
    const dataUrl = await new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = () => reject(fr.error || new Error("读取文件失败"));
      fr.readAsDataURL(file);
    });
    const content_b64 = dataUrl.includes(",") ? dataUrl.split(",", 2)[1] : "";
    const data = await _apFetchJson("/api/plugins/install/upload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: file.name, content_b64 }),
    });
    STATE.pluginsSub = "market";
    await reloadAll(false);
    showToast(`已安装连接器「${(data.plugin || {}).name || file.name}」`);
  } catch (err) {
    showToast("插件安装失败：" + String(err.message || err));
  } finally {
    input.value = "";
  }
}

async function installPluginFromUrl(urlOverride, expectedSha256) {
  const inp = document.getElementById("pluginInstallUrl");
  const url = (urlOverride !== undefined ? urlOverride : (inp ? inp.value : "")).trim();
  if (!url) { showToast("请输入 .rmplugin 链接、Git 仓库地址或本地插件目录"); return; }
  const digest = String(expectedSha256 || "").trim();
  const payload = digest ? { url, expected_sha256: digest } : { url };
  showToast("正在获取并校验社区连接器…");
  try {
    const data = await _apFetchJson("/api/plugins/install/url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (inp) inp.value = "";
    STATE.pluginsSub = "market";
    await reloadAll(false);
    showToast(`已安装连接器「${(data.plugin || {}).name || "插件"}」`);
  } catch (err) {
    showToast("安装失败：" + String(err.message || err));
  }
}

async function togglePluginEnabled(pluginId, enabled, paused = false) {
  try {
    await _apFetchJson(`/api/plugins/${encodeURIComponent(pluginId)}/enable`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(enabled && paused ? { enabled, resume_capture: true } : { enabled }),
    });
    await reloadAll(false);
    showToast(enabled ? "已启用该连接器" : "已停用该连接器");
  } catch (err) {
    showToast(_apErrMsg(err, "更新状态失败"));
  }
}

async function uninstallPlugin(pluginId, name) {
  try {
    await _apFetchJson(`/api/plugins/${encodeURIComponent(pluginId)}`, { method: "DELETE" });
    STATE.bundledCatalog = null;
    if (STATE.tab === "channels") STATE.selectedChannel = "browser";
    await reloadAll(false);
    showToast(`已卸载连接器「${name || pluginId}」（历史本地数据已保留）`);
  } catch (err) {
    showToast(_apErrMsg(err, "卸载失败"));
  }
}

async function togglePluginDaemon(pluginId, start) {
  try {
    const data = await _apFetchJson(`/api/plugins/${encodeURIComponent(pluginId)}/daemon/${start ? "start" : "stop"}`, { method: "POST" });
    await loadPlugins();
    await loadChannels();
    showToast(start ? `后台采集进程已启动（PID ${data.pid || "-"}）` : "后台采集进程已停止");
  } catch (err) {
    showToast("进程操作失败：" + _apErrMsg(err, "操作失败"));
  }
}

function _isPureICloudWaitHint(hint) {
  const txt = Array.isArray(hint) ? hint.join(" ") : String(hint || "");
  const low = txt.toLowerCase();
  if (!low) return false;
  const isWait = low.includes("icloud_wait_state=")
    || low.includes("waiting for icloud")
    || low.includes("icloud_pending_download=")
    || low.includes("icloud_audio_waiting=")
    || txt.includes("待下载");
  if (!isWait) return false;
  if (/\bskipped_errors\s*=\s*[1-9]\d*/i.test(low)) return false;
  if (/(icloud_unverified|audio_unverified|traceback|exception:|failed)/i.test(low)) return false;
  return true;
}

function _pluginRunStatusLabel(status, ok = true, hint = "") {
  const s = String(status || "").trim().toLowerCase();
  if (!s || s === "ok" || s === "success") return ok === false ? "同步异常" : "正常";
  if (s === "auth_required") return "需登录授权";
  if (s === "cli_missing") return "缺少本地工具";
  if (s === "not_configured") return "需完成连接器设置";
  if (s === "interrupted") return "同步已中断";
  if (s === "exec_error") return "无法启动连接器";
  if (s === "permission_denied") return "缺少系统权限";
  if (s === "timeout") return "同步超时";
  if (s === "busy") return "同步进行中";
  if (s === "waiting_download" || s === "icloud_waiting" || s === "pending_download") return "待下载";
  if (s === "syncing" || s === "downloading") return "同步中";
  if (s === "degraded") {
    if (_isPureICloudWaitHint(hint)) {
      const txt = Array.isArray(hint) ? hint.join(" ") : String(hint || "");
      return /icloud_wait_state=syncing|icloud_downloads_requested=[1-9]/i.test(txt) ? "同步中" : "待下载";
    }
    return "部分异常";
  }
  return "同步异常";
}

function _renderPluginLastRunHtml(lastRun, compact, sourceNamespace) {
  if (!lastRun || typeof lastRun !== "object") return "";
  const ok = lastRun.ok !== false;
  const ts = lastRun.at_ms ? fmtTimeShort(lastRun.at_ms) : "";
  const notes = Array.isArray(lastRun.notes)
    ? lastRun.notes.map(x => String(x || "").trim()).filter(Boolean)
    : [];
  const statusLbl = _pluginRunStatusLabel(lastRun.status, ok, notes);
  const note = notes[0] || "";
  const created = Number(lastRun.created || 0);
  const nsAttr = sourceNamespace ? ` data-source="${esc(sourceNamespace)}"` : "";
  if (compact) {
    if (ok) {
      return `<div class="pl-run-meta"><span>上次同步 ${esc(ts || "刚刚")} · ${esc(statusLbl)}${created > 0 ? `（+${fmtNum(created)}）` : ""}</span></div>`;
    }
    const permBtn = String(lastRun.status || "").toLowerCase() === "permission_denied"
      ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" style="margin-left:auto;" data-pl-action="open-perm-primer" data-hint="${esc(note)}"${nsAttr}>开启权限</button>`
      : "";
    return `<div class="pl-run-meta is-warn"><span class="chip amber">${esc(statusLbl)}</span>${note ? `<span class="pl-run-note" title="${esc(note)}">${esc(note)}</span>` : (ts ? `<span>${esc(ts)}</span>` : "")}${permBtn}</div>`;
  }
  if (ok) {
    return `<span class="scope-tag">上次同步 ${esc(ts || "刚刚")} · ${esc(statusLbl)}${created > 0 ? `（+${fmtNum(created)} 条）` : ""}</span>`;
  }
  const permActionHtml = String(lastRun.status || "").toLowerCase() === "permission_denied"
    ? `<div style="margin-top:7px;"><button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="open-perm-primer" data-hint="${esc(note)}"${nsAttr}>查看系统权限引导</button></div>`
    : "";
  return `<div class="pl-warn-strip" role="status"><strong>上次同步${ts ? `（${esc(ts)}）` : ""}：${esc(statusLbl)}</strong>${note ? `<div style="margin-top:3px;color:var(--fg-2);">${esc(note)}</div>` : ""}${permActionHtml}</div>`;
}

async function runPluginAction(pluginId, actionId, label) {
  if ((actionId === "sync" || actionId === "sync_now") && typeof hasNativeActionBridge === "function" && hasNativeActionBridge() && typeof syncCalendarViaNativeEventKit === "function") {
    const matchedPl = ((STATE.plugins || {}).plugins || []).find(p => p.id === pluginId);
    if (matchedPl && matchedPl.source_namespace === "calendar.local") {
      await syncCalendarViaNativeEventKit(pluginId, true);
      return;
    }
  }
  const actLabel = label || actionId || "同步";
  showToast(`正在执行：${actLabel}…`);
  try {
    let data = null;
    let reqFailed = false;
    try {
      data = await _apFetchJson(`/api/plugins/${encodeURIComponent(pluginId)}/action/${encodeURIComponent(actionId)}`, { method: "POST" });
    } catch (err) {
      if (err && err.body && typeof err.body === "object") {
        data = err.body;
        reqFailed = true;
      } else {
        throw err;
      }
    }
    if (reqFailed || !data || data.ok === false) {
      const notes = Array.isArray(data.notes)
        ? data.notes.map(x => String(x || "").trim()).filter(Boolean)
        : [];
      const detailStr = typeof data.detail === "string" ? data.detail : "";
      const detailTxt = notes[0] || String(detailStr || data.stderr || "").trim();
      const statusLbl = data.status
        ? _pluginRunStatusLabel(data.status, false, detailTxt)
        : (detailTxt ? "" : "同步异常");
      const reason = statusLbl && detailTxt
        ? `${statusLbl}：${detailTxt.slice(0, 120)}`
        : (detailTxt ? detailTxt.slice(0, 140) : (statusLbl || "请检查连接器设置或权限"));
      await reloadAll(false);
      showToast(`${actLabel}未完成：${reason}`);
      if (String(data.status || "").toLowerCase() === "permission_denied" && typeof openPermissionPrimer === "function") {
        const matchedPl = ((STATE.plugins || {}).plugins || []).find(p => p.id === pluginId);
        const inferred = typeof inferPermissionKeyFromHint === "function"
          ? inferPermissionKeyFromHint(detailTxt, matchedPl && matchedPl.source_namespace)
          : "";
        openPermissionPrimer(inferred || "all", {
          contextReason: detailTxt || `「${(matchedPl && matchedPl.name) || pluginId}」需要对应的 macOS 系统权限才能完成同步。`,
          continueLabel: `重新执行「${actLabel}」`,
          onGranted: () => runPluginAction(pluginId, actionId, label),
        });
      }
      return;
    }
    await reloadAll(false);
    if (data.skipped && data.reason === "busy") {
      showToast(`${actLabel}正在后台进行中`);
      return;
    }
    const created = Number((data.ingest && data.ingest.created) ?? data.created ?? 0);
    showToast(created > 0 ? `${actLabel}完成 · 新增 ${fmtNum(created)} 条` : `${actLabel}完成 · 暂无新记录`);
  } catch (err) {
    showToast(`${actLabel}失败：` + String(err.message || err));
  }
}

async function addPluginRegistry(overrideUrl = "", overrideName = "") {
  const url = String(overrideUrl || (document.getElementById("pluginRegUrl")?.value || "")).trim();
  const name = String(overrideName || (document.getElementById("pluginRegName")?.value || "")).trim();
  if (!url) { showToast("请输入社区插件源 registry.json 地址"); return; }
  try {
    const data = await _apFetchJson("/api/plugins/registries", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, name }),
    });
    if (data.catalog) STATE.pluginRegistryCatalogs[url] = data.catalog;
    await loadPlugins();
    showToast(`已订阅社区目录「${(data.registry || {}).name || url}」`);
  } catch (err) {
    showToast("订阅失败：" + _apErrMsg(err, "添加失败"));
  }
}

async function fetchPluginRegistryCatalog(url) {
  if (!STATE.pluginRegistryErrors) STATE.pluginRegistryErrors = {};
  try {
    const data = await _apFetchJson("/api/plugins/registries/catalog?url=" + encodeURIComponent(url) + "&refresh=true", { maxRetries: 0 });
    STATE.pluginRegistryCatalogs[url] = data;
    delete STATE.pluginRegistryErrors[url];
    renderPlugins();
  } catch (err) {
    STATE.pluginRegistryErrors[url] = _humanizeRegistryError(_apErrMsg(err, "拉取失败"));
    renderPlugins();
    showToast("拉取目录失败：" + _humanizeRegistryError(_apErrMsg(err, "拉取失败")));
  }
}

async function removePluginRegistry(url) {
  try {
    await _apFetchJson("/api/plugins/registries?url=" + encodeURIComponent(url), { method: "DELETE" });
    if (STATE.pluginRegistryCatalogs) delete STATE.pluginRegistryCatalogs[url];
    if (STATE.pluginRegistryErrors) delete STATE.pluginRegistryErrors[url];
    await loadPlugins();
    showToast("已移除该社区目录源");
  } catch (err) {
    showToast("移除目录源失败：" + _apErrMsg(err, "移除失败"));
  }
}

async function validatePluginDirUi() {
  const dir_path = (document.getElementById("plugAuthorDir")?.value || "").trim();
  if (!dir_path) { showToast("请输入本地插件目录路径"); return; }
  try {
    const res = await _apFetchJson("/api/plugins/validate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dir_path }),
    });
    STATE.pluginValResult = res;
    renderPlugins();
    showToast(res.ok ? "manifest.json 校验通过" : "校验发现问题，请查看下方详情");
  } catch (err) {
    showToast("校验失败：" + _apErrMsg(err, "校验请求失败"));
  }
}

async function packPluginDirUi() {
  const dir_path = (document.getElementById("plugAuthorDir")?.value || "").trim();
  if (!dir_path) { showToast("请输入本地插件目录路径"); return; }
  try {
    const data = await _apFetchJson("/api/plugins/pack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dir_path }),
    });
    STATE.pluginPackResult = data;
    renderPlugins();
    showToast(`打包成功：${data.package_name}`);
  } catch (err) {
    showToast("打包失败：" + _apErrMsg(err, "打包失败"));
  }
}

async function scaffoldPluginDirUi() {
  const target_dir = (document.getElementById("scafDir")?.value || "").trim();
  const plugin_id = (document.getElementById("scafId")?.value || "").trim();
  const name = (document.getElementById("scafName")?.value || "").trim();
  const source_namespace = (document.getElementById("scafNs")?.value || "").trim();
  const author = (document.getElementById("scafAuthor")?.value || "Community Author").trim();
  if (!target_dir || !plugin_id || !name || !source_namespace) {
    showToast("请填全目标目录、插件 ID、名称和命名空间");
    return;
  }
  try {
    const data = await _apFetchJson("/api/plugins/scaffold", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_dir, plugin_id, name, source_namespace, author }),
    });
    STATE.pluginScaffoldResult = data;
    const authorInp = document.getElementById("plugAuthorDir");
    if (authorInp) authorInp.value = data.plugin_dir;
    renderPlugins();
    showToast(`脚手架已生成到 ${data.plugin_dir}`);
  } catch (err) {
    showToast("生成失败：" + String(err.message || err));
  }
}

function _bindPluginsEvents(host) {
  if (!host || host.dataset.plBound === "1") return;
  host.dataset.plBound = "1";
  host.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-pl-action]") : null;
    if (!btn || !host.contains(btn)) return;
    const act = btn.dataset.plAction;
    if (act === "set-sub") {
      STATE.pluginsSub = btn.dataset.sub === "author" ? "author" : "market";
      if (STATE.pluginsSub === "market") {
        STATE.pluginMarketSelected = null;
        prefetchSubscribedRegistries(false);
      }
      renderPlugins();
    } else if (act === "set-origin") {
      const nextOrigin = btn.dataset.origin || "all";
      const prevOrigin = STATE.pluginOriginFilter || "all";
      STATE.pluginOriginFilter = nextOrigin;
      if (nextOrigin !== prevOrigin && (nextOrigin === "separate" || prevOrigin === "separate")) {
        STATE.pluginMarketCategory = "all";
        STATE.pluginMarketSelected = null;
        STATE.pluginMarketQuery = "";
      }
      if (nextOrigin === "all" && prevOrigin === "all" && ((STATE.pluginMarketCategory && STATE.pluginMarketCategory !== "all") || (STATE.pluginMarketQuery || "").trim())) {
        STATE.pluginMarketCategory = "all";
        STATE.pluginMarketQuery = "";
      } else if (nextOrigin !== prevOrigin && STATE.pluginMarketCategory && STATE.pluginMarketCategory !== "all" && !STATE.pluginCatalogLoading) {
        const matched = _collectUnifiedConnectors().filter((item) => {
          if (item.separate_extension) return false;
          if (nextOrigin === "official" && item.origin !== "official") return false;
          if (nextOrigin === "community" && item.origin !== "community") return false;
          if (nextOrigin === "enabled" && !item.enabled) return false;
          return _marketCategoryFor(item) === STATE.pluginMarketCategory;
        });
        if (matched.length === 0) STATE.pluginMarketCategory = "all";
      }
      renderPlugins();
    } else if (act === "set-category") {
      const nextCat = btn.dataset.category || "all";
      const curCat = STATE.pluginMarketCategory || "all";
      STATE.pluginMarketCategory = (nextCat !== "all" && curCat === nextCat) ? "all" : nextCat;
      renderPlugins();
    } else if (act === "clear-market-filters") {
      STATE.pluginMarketCategory = "all";
      STATE.pluginMarketQuery = "";
      renderPlugins();
    } else if (act === "refresh-registries") {
      _loadBundledCatalog();
      prefetchSubscribedRegistries(true);
    } else if (act === "bundle-setup") {
      _openBundleSetup(btn);
    } else if (act === "retry-bundled") {
      _loadBundledCatalog();
      renderPlugins();
    } else if (act === "toggle-manual") {
      STATE.pluginShowManual = !STATE.pluginShowManual;
      renderPlugins();
    } else if (act === "close-manual") {
      STATE.pluginShowManual = false;
      renderPlugins();
    } else if (act === "add-registry") {
      addPluginRegistry();
    } else if (act === "add-suggested-registry") {
      addPluginRegistry(btn.dataset.url || "", btn.dataset.name || "");
    } else if (act === "pick-zip") {
      document.getElementById("pluginZipUpload")?.click();
    } else if (act === "install-url-input") {
      installPluginFromUrl();
    } else if (act === "install-plugin-url") {
      installPluginFromUrl(btn.dataset.url || "", btn.dataset.sha256 || "");
    } else if (act === "select-detail") {
      STATE.pluginMarketSelected = btn.dataset.pluginId || null;
      renderPlugins();
    } else if (act === "close-detail") {
      STATE.pluginMarketSelected = null;
      renderPlugins();
    } else if (act === "open-channel") {
      const ns = btn.dataset.namespace || "";
      switchTab("channels", ns);
      if (btn.dataset.openConfig === "1") {
        STATE.showChatConfig = true;
        if (typeof renderChannels === "function") renderChannels();
      }
    } else if (act === "open-knowledge") {
      switchTab("knowledge");
    } else if (act === "back-warehouse") {
      switchTab("warehouse");
    } else if (act === "toggle-builtin") {
      ev.stopPropagation();
      toggleBuiltinModule(btn.dataset.source || "", btn.dataset.enabled === "1");
    } else if (act === "sync-cal-native") {
      if (typeof syncCalendarViaNativeEventKit === "function") {
        syncCalendarViaNativeEventKit(btn.dataset.pluginId || "", true, false);
      }
    } else if (act === "sync-first-party") {
      triggerFirstPartyChannelSync(btn.dataset.collector || "", btn.dataset.namespace || "", btn);
    } else if (act === "toggle-enabled") {
      ev.stopPropagation();
      togglePluginEnabled(btn.dataset.pluginId || "", btn.dataset.enabled === "1", btn.dataset.resumeCapture === "1");
    } else if (act === "toggle-daemon") {
      const plugin = (STATE.plugins?.plugins || []).find(p => p.id === btn.dataset.pluginId);
      if (btn.dataset.start === "1" && plugin?.separate_extension && !plugin.enabled) {
        showToast("请先手动启用独立扩展。");
        return;
      }
      togglePluginDaemon(btn.dataset.pluginId || "", btn.dataset.start === "1");
    } else if (act === "validate-dir") {
      validatePluginDirUi();
    } else if (act === "verify-dir") {
      verifyPluginDirUi();
    } else if (act === "pack-dir") {
      packPluginDirUi();
    } else if (act === "scaffold-dir") {
      scaffoldPluginDirUi();
    } else if (act === "copy-pack-entry") {
      if (STATE.pluginPackResult && STATE.pluginPackResult.registry_entry) {
        copyTextVal(JSON.stringify(STATE.pluginPackResult.registry_entry, null, 2), "已复制社区目录条目 JSON");
      }
    } else if (act === "copy-sample-bus") {
      copyTextVal(document.getElementById("sampleBusPre")?.textContent || "", "已复制事件协议示例");
    } else if (act === "open-perm-primer") {
      ev.stopPropagation();
      const hint = btn.dataset.hint || "";
      const src = btn.dataset.source || "";
      const inferred = typeof inferPermissionKeyFromHint === "function" ? inferPermissionKeyFromHint(hint, src) : "";
      if (typeof openPermissionPrimer === "function") {
        openPermissionPrimer(inferred || "all", { contextReason: hint });
      }
    }
  });
  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "pluginMarketSearchInput") {
      STATE.pluginMarketQuery = t.value || "";
      renderPlugins();
    }
  });
  host.addEventListener("change", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "pluginZipUpload") {
      uploadPluginPackage(t);
    }
  });
}

function _formatPluginDisplayName(item) {
  const raw = String((item && item.name) || (item && item.id) || "").trim();
  if (!item || item.origin === "official") return raw;
  return raw.replace(/\s*[（(]\s*社区插件\s*[）)]\s*$/g, "").trim() || raw;
}

function _cleanPluginDesc(raw) {
  return String(raw || "")
    .replace(/安全超时\s*JXA\s*自动化接口/gi, "本地安全读取日历与提醒")
    .replace(/`?\bcalendar\.local\b`?(?:\s*数据源)?/gi, "本机日历数据")
    .replace(/`?\bdev\.github\b`?(?:\s*数据源)?/gi, "GitHub 开发记录")
    .replace(/`?\bnotes\.obsidian\b`?(?:\s*数据源)?/gi, "Obsidian 笔记数据")
    .replace(/零硬编码\s*Token/gi, "本地授权，不存储明文密钥")
    .replace(/(?:并|，)?默认\s*`?local_only`?(?:\s*(?:保存于本机|保护隐私))?/gi, "")
    .replace(/`?\blocal_only\b`?/gi, "旧版受限记录")
    .replace(/`?\bshareable\b`?/gi, "本机 Agent 可用")
    .replace(/`?\bredacted\b`?/gi, "脱敏共享")
    .replace(/\s{2,}/g, " ")
    .trim();
}

function renderPlugins() {
  const el = document.getElementById("tab-plugins");
  if (!el) return;
  _bindPluginsEvents(el);
  const data = STATE.plugins;
  if (!data) {
    el.innerHTML = `<div class="empty md-surface-card">正在加载连接器目录…</div>`;
    return;
  }
  const regs = data.registries || [];
  const sub = STATE.pluginsSub === "author" ? "author" : "market";
  const ingestEp = data.ingest_endpoint || "http://127.0.0.1:8765/api/v2/events/batch";
  if (!STATE.bundledCatalog && sub === "market" && STATE.tab === "plugins") _loadBundledCatalog();
  const connectors = _collectUnifiedConnectors();
  const regular = connectors.filter(x => !x.separate_extension);
  const separateOnly = STATE.pluginOriginFilter === "separate";
  const unified = separateOnly ? connectors.filter(x => x.separate_extension) : regular;
  const cntAll = regular.length;
  const cntOfficial = regular.filter(x => x.origin === "official").length;
  const cntCommunity = regular.filter(x => x.origin === "community").length;
  const cntEnabled = regular.filter(x => x.enabled).length;

  let bodyHtml = "";
  if (sub === "market") {
    const originFlt = STATE.pluginOriginFilter || "all";
    const mqRaw = (STATE.pluginMarketQuery || "").trim();
    const mq = mqRaw.toLowerCase();
    const originMatched = unified.filter(item => {
      if (originFlt === "official" && item.origin !== "official") return false;
      if (originFlt === "community" && item.origin !== "community") return false;
      if (originFlt === "enabled" && !item.enabled) return false;
      return true;
    });
    const catCounts = { all: originMatched.length };
    for (const item of originMatched) {
      const ck = _marketCategoryFor(item);
      catCounts[ck] = (catCounts[ck] || 0) + 1;
    }
    const mcat = STATE.pluginMarketCategory || "all";
    const originTabs = [
      { key: "all", label: `全部 (${cntAll})` },
      { key: "official", label: `官方 (${cntOfficial})` },
      { key: "community", label: `社区 (${cntCommunity})` },
      { key: "enabled", label: `可用 (${cntEnabled})` },
      { key: "separate", label: "独立扩展" },
    ];
    const cats = [
      { key: "all", label: "全部分类" },
      { key: "system", label: "系统与浏览" },
      { key: "notes", label: "笔记文档" },
      { key: "dev", label: "研发与任务" },
      { key: "schedule", label: "日程与邮件" },
      { key: "im", label: "即时通讯" },
    ];
    const activeCatObj = cats.find(c => c.key === mcat) || cats[0];
    const filtered = originMatched.filter(item => {
      if (mcat !== "all" && _marketCategoryFor(item) !== mcat) return false;
      if (!mq) return true;
      return `${item.name || ""} ${item.id || ""} ${item.description || ""} ${item.source_namespace || ""} ${item.author || ""}`.toLowerCase().includes(mq);
    });
    const hasSecondaryFilter = mcat !== "all" || Boolean(mqRaw);
    const activeFilterDescParts = [];
    if (mcat !== "all") activeFilterDescParts.push(activeCatObj.label);
    if (mqRaw) activeFilterDescParts.push(`关键词「${mqRaw}」`);
    const activeFilterBarHtml = hasSecondaryFilter ? `
      <div class="pl-active-filter-bar" role="status">
        <span>已筛选：<strong>${esc(activeFilterDescParts.join(" · "))}</strong> · 显示 <strong class="tnum">${fmtNum(filtered.length)}</strong> / <span class="tnum">${fmtNum(originMatched.length)}</span> 个连接器</span>
        <button type="button" class="md-btn md-btn--text md-btn--compact pl-clear-filter-btn" data-pl-action="clear-market-filters">清空筛选</button>
      </div>
    ` : "";

    const detailItem = STATE.pluginMarketSelected ? unified.find(x => x.id === STATE.pluginMarketSelected) : null;
    const brokenPlugins = Array.isArray(data.broken_plugins) ? data.broken_plugins : [];
    const regErrors = Object.entries(STATE.pluginRegistryErrors || {}).filter(([, msg]) => Boolean(msg));
    const alertsHtml = (brokenPlugins.length || regErrors.length) ? `
      <section class="md-surface-card ap-card pl-alert-card" role="status">
        ${brokenPlugins.length ? `
          <div class="pl-alert-head">
            <strong style="font-size:13px;">发现 ${brokenPlugins.length} 个损坏或配置无效的本地连接器</strong>
            <span class="chip amber">已跳过加载</span>
          </div>
          ${brokenPlugins.map(bp => `
            <div class="pl-alert-row">
              <span class="mono" style="font-weight:600;color:var(--fg);">${esc(bp.id || "未知插件")}</span>
              <span style="color:var(--fg-2);flex:1;min-width:180px;">${esc(bp.error || "manifest.json 解析失败")}</span>
            </div>
          `).join("")}
        ` : ""}
        ${regErrors.length ? `
          <div class="pl-alert-head" ${brokenPlugins.length ? 'style="padding-top:8px;border-top:1px solid var(--md-sys-color-outline-variant);"' : ""}>
            <strong style="font-size:13px;">社区目录刷新异常（${regErrors.length}）</strong>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="refresh-registries">重试刷新</button>
          </div>
          ${regErrors.map(([rUrl, rErr]) => `
            <div class="pl-alert-row">
              <span class="mono" style="font-size:11.5px;color:var(--fg);overflow-wrap:anywhere;word-break:normal;">${esc(rUrl)}</span>
              <span style="color:var(--fg-2);">${esc(_humanizeRegistryError(rErr))}</span>
            </div>
          `).join("")}
        ` : ""}
      </section>
    ` : "";

    const suggestedRegs = Array.isArray(data.suggested_registries) ? data.suggested_registries : [];
    const suggestedBtnsHtml = (!regs.length && suggestedRegs.length)
      ? `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:8px;">
           ${suggestedRegs.map(sr => `
             <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="add-suggested-registry" data-url="${esc(sr.url)}" data-name="${esc(sr.name || "")}">+ 订阅${esc(sr.name || "官方社区目录")}</button>
             <span class="mono" style="font-size:11px;color:var(--muted);">${esc(sr.url)}</span>
           `).join("")}
         </div>`
      : "";
    const manualDrawerHtml = STATE.pluginShowManual ? `
      <section class="md-surface-card ap-card pl-manual-drawer">
        <div class="pl-manual-head">
          <strong style="font-size:13.5px;">管理社区目录源与手动安装</strong>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="close-manual">收起</button>
        </div>
        <div class="pl-manual-sec">
          <div class="pl-manual-lbl">已订阅的社区目录源</div>
          <div class="pl-manual-form-row">
            <input id="pluginRegUrl" type="text" style="flex:2;min-width:220px;height:32px;" placeholder="粘贴社区目录订阅地址（HTTPS 或本地路径）" />
            <input id="pluginRegName" type="text" style="flex:1;min-width:130px;height:32px;" placeholder="目录名称（选填）" />
            <button type="button" class="md-btn md-btn--tonal" data-pl-action="add-registry">订阅目录</button>
          </div>
          ${regs.length ? `<div class="pl-reg-list">${regs.map(r => `
            <div class="pl-reg-row">
              <div class="pl-reg-info">
                <strong style="font-size:12.5px;">${esc(r.name || "社区目录")}</strong>
                <div class="pl-reg-url mono">${esc(r.url)}</div>
              </div>
              <div class="pl-reg-acts">
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="fetch-registry" data-url="${esc(r.url)}">刷新</button>
                <button type="button" class="md-btn md-btn--danger md-btn--compact" data-action="remove-registry" data-url="${esc(r.url)}">移除</button>
              </div>
            </div>
          `).join("")}</div>` : `<div style="font-size:12px;color:var(--muted);">当前还没有订阅社区源。添加后社区连接器会自动合并进上方目录。${suggestedBtnsHtml}</div>`}
        </div>
        <div class="pl-manual-sec grid-2">
          <div>
            <div class="pl-manual-lbl">安装离线 <code>.rmplugin</code> / <code>.zip</code> 包</div>
            <input id="pluginZipUpload" type="file" accept=".rmplugin,.zip" style="display:none;" />
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="pick-zip">选择本地插件包…</button>
          </div>
          <div>
            <div class="pl-manual-lbl">从 URL / Git 仓库 / 本地目录直接安装</div>
            <div style="display:flex;gap:8px;align-items:center;">
              <input id="pluginInstallUrl" type="text" style="flex:1;height:32px;" placeholder="https://.../xxx.rmplugin 或本地路径" />
              <button type="button" class="md-btn md-btn--tonal" data-pl-action="install-url-input">安装</button>
            </div>
          </div>
        </div>
      </section>
    ` : "";

    if (detailItem) {
      const isOff = detailItem.origin === "official" && detailItem.tier !== "bundled";
      const ds = detailItem.daemon_status || {};
      const syncAct = (detailItem.actions || []).find(a => a.id === "sync" || a.id === "sync_now") || (detailItem.actions || [])[0] || null;
      const detailDisplayName = _formatPluginDisplayName(detailItem);
      const detailFunnelHtml = _renderPluginContextFunnelHtml(detailItem);
      bodyHtml = `
        ${manualDrawerHtml}
        <section class="md-surface-card ap-card" style="display:flex;flex-direction:column;gap:14px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="close-detail">← 返回连接器列表</button>
            <div style="display:flex;gap:7px;flex-wrap:wrap;align-items:center;">
              ${_bundleAction(detailItem)}
              ${isOff ? `
                ${detailItem.toggleable ? `
                  <label class="md-switch-wrap" title="设置模块是否可用">
                    <span>${detailItem.enabled ? "模块可用" : "模块已关闭"}</span>
                    <button type="button" class="md-switch ${detailItem.enabled ? "on" : ""}" role="switch" aria-checked="${detailItem.enabled ? "true" : "false"}" data-pl-action="toggle-builtin" data-source="${esc(detailItem.source_namespace)}" data-enabled="${detailItem.enabled ? "0" : "1"}"></button>
                  </label>
                ` : ""}
                ${detailItem.enabled ? (detailItem.unified_into === "knowledge" ? `
                  <button type="button" class="md-btn md-btn--filled md-btn--compact" data-pl-action="open-knowledge">前往知识库 →</button>
                ` : (detailItem.unified_into === "connectors" || (Array.isArray(detailItem.ui_views) && detailItem.ui_views.length > 0 && detailItem.ui_views.every(v => v === "status_only")) ? `
                  <button type="button" class="md-btn md-btn--filled md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(detailItem.source_namespace)}">连接状态与配置 →</button>
                ` : `
                  <button type="button" class="md-btn md-btn--filled md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(detailItem.source_namespace)}">打开视图 →</button>
                  ${detailItem.bundle ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(detailItem.source_namespace)}" data-open-config="1">设置</button>`}
                `)) : `<span class="chip">模块已关闭</span>`}
                ${detailItem.enabled && detailItem.unified_into !== "knowledge" ? (() => {
                    const useNativeCal = detailItem.source_namespace === "calendar.local" && typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
                    if (useNativeCal) {
                      return `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="sync-cal-native" data-plugin-id="${esc(detailItem.legacy_plugin_id || "")}">原生同步</button>`;
                    }
                    if ((!detailItem.bundle || detailItem.bundleEnabled) && detailItem.reconciled_legacy_plugin && detailItem.legacy_plugin_id && detailItem.legacy_sync_action_id) {
                      return `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="plugin-action" data-plugin-id="${esc(detailItem.legacy_plugin_id)}" data-action-id="${esc(detailItem.legacy_sync_action_id)}" data-label="${esc(detailItem.legacy_sync_action_label || "立即同步")}">立即同步</button>`;
                    }
                    if (detailItem.collector_name) {
                      return `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="sync-first-party" data-collector="${esc(detailItem.collector_name)}" data-namespace="${esc(detailItem.source_namespace)}">立即同步</button>`;
                    }
                    return "";
                  })() : ""}
              ` : (detailItem.installed ? `
                <label class="md-switch-wrap" title="启用或停用该连接器">
                  <span>${detailItem.capture_paused ? "已暂停，手动恢复后本机 Agent 可使用新记录" : (detailItem.enabled ? "已启用" : "已停用")}</span>
                  <button type="button" class="md-switch ${detailItem.enabled ? "on" : ""}" role="switch" aria-checked="${detailItem.enabled ? "true" : "false"}" data-pl-action="toggle-enabled" data-resume-capture="${detailItem.capture_paused ? "1" : "0"}" aria-label="${detailItem.capture_paused ? "恢复采集" : "启用或停用连接器"}" data-plugin-id="${esc(detailItem.id)}" data-enabled="${detailItem.enabled ? "0" : "1"}"></button>
                </label>
                ${detailItem.has_update ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="install-plugin-url" data-url="${esc(detailItem.download_url || detailItem.repository || "")}" data-sha256="${esc(detailItem.market_sha256 || "")}">升级至 v${esc(detailItem.latest_version)} ↑</button>` : ""}
                ${detailItem.enabled ? ((Array.isArray(detailItem.ui_views) && detailItem.ui_views.length > 0 && detailItem.ui_views.every(v => v === "status_only"))
                  ? `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(detailItem.source_namespace)}">连接状态与配置 →</button>`
                  : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(detailItem.source_namespace)}">打开视图 →</button>${detailItem.bundle ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(detailItem.source_namespace)}" data-open-config="1">设置</button>`}`) : ""}
                ${detailItem.enabled && syncAct ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-action="plugin-action" data-plugin-id="${esc(detailItem.id)}" data-action-id="${esc(syncAct.id)}" data-label="${esc(syncAct.label)}">立即同步</button>` : ""}
                ${ds.configured && (!detailItem.separate_extension || detailItem.enabled || ds.running) ? (ds.running
                  ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="toggle-daemon" data-plugin-id="${esc(detailItem.id)}" data-start="0">停止进程</button>`
                  : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="toggle-daemon" data-plugin-id="${esc(detailItem.id)}" data-start="1">启动进程</button>`) : ""}
                <span style="width:1px;height:18px;background:var(--md-sys-color-outline-variant);margin:0 4px;" aria-hidden="true"></span>
                <button type="button" class="md-btn md-btn--danger md-btn--compact" data-action="uninstall-plugin" data-plugin-id="${esc(detailItem.id)}" data-plugin-name="${esc(detailDisplayName)}">卸载</button>
              ` : detailItem.bundle ? "" : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-pl-action="install-plugin-url" data-url="${esc(detailItem.download_url || detailItem.repository || "")}" data-sha256="${esc(detailItem.market_sha256 || "")}">${detailItem.separate_extension ? "单独安装" : "一键安装"} v${esc(detailItem.version)}</button>`)}
            </div>
          </div>
          <div style="display:flex;align-items:flex-start;gap:12px;">
            <div class="row-ic" style="width:42px;height:42px;border-radius:11px;flex:none;">${channelIconSvg(detailItem.icon || "plug")}</div>
            <div>
              <div style="font-size:17px;font-weight:680;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <span>${esc(detailDisplayName)}</span>
                <span class="origin-badge ${detailItem.origin === "official" ? "first-party" : "community"}">${detailItem.separate_extension ? "独立扩展" : detailItem.origin === "official" ? "官方" : "社区"}</span>
                <span class="chip pl-mode-chip">${esc(_consumptionModeLabel(detailItem.consumption_mode))}</span>
                <span class="chip mono">${isOff ? "内置" : `v${esc(detailItem.version)}`}</span>
                <span class="chip">${esc(detailItem.author)}</span>
              </div>
              <div style="font-size:13px;color:var(--fg-2);margin-top:6px;line-height:1.6;">${esc(_cleanPluginDesc(detailItem.description || ""))}</div>
                ${detailItem.bundle ? `<p class="pl-section-sub">${esc(detailItem.bundle.permission_hint || "")}${esc(detailItem.bundle.scope_hint || "")}</p>` : ""}
                ${detailItem.separate_extension ? `<p class="pl-section-sub">请核对扩展来源、权限和使用条件。安装后需单独启用，不参与「全部同步」。</p>` : ""}
                ${detailFunnelHtml}
            </div>
          </div>
          <div style="display:flex;gap:7px;flex-wrap:wrap;">
            <span class="scope-tag">分类: ${esc(_MARKET_CATEGORY_LABELS[_marketCategoryFor(detailItem)] || "扩展连接器")}</span>
            ${detailItem.installed && !detailFunnelHtml ? `<span class="scope-tag">已收录 ${fmtNum(detailItem.counts_total)} 条</span>` : ""}
            ${detailItem.installed && detailItem.last_run && detailItem.last_run.ok !== false ? _renderPluginLastRunHtml(detailItem.last_run, false, detailItem.source_namespace) : ""}
            ${detailItem.sha256_verified
              ? `<span class="scope-tag mono is-verified">✓ SHA-256 已校验</span>`
              : (detailItem.market_sha256 ? `<span class="scope-tag mono">含 SHA-256 摘要</span>` : "")}
            ${safeExternalUrl(detailItem.repository) ? `<a href="${esc(safeExternalUrl(detailItem.repository))}" target="_blank" rel="noopener noreferrer" class="scope-tag" style="text-decoration:none;color:var(--accent);">查看开源仓库 ↗</a>` : ""}
          </div>
          ${detailItem.source_namespace ? `<details style="font-size:11.5px;color:var(--muted);"><summary style="cursor:pointer;user-select:none;">技术标识</summary><div class="mono" style="margin-top:4px;">source_namespace: ${esc(detailItem.source_namespace)}</div></details>` : ""}
          ${detailItem.installed && detailItem.last_run && detailItem.last_run.ok === false ? _renderPluginLastRunHtml(detailItem.last_run, false, detailItem.source_namespace) : ""}
          ${detailItem.disclaimer ? `<div class="hint-banner"><div><strong>社区免责与权限说明：</strong>${esc(_cleanPluginDesc(detailItem.disclaimer))}</div></div>` : ""}
        </section>
      `;
    } else {
      bodyHtml = `
        <div class="market-toolbar">
          <div class="md-seg" role="group" aria-label="连接器来源">
            ${originTabs.map(t => `
              <button type="button" class="md-seg-btn ${originFlt === t.key ? "on" : ""}" data-pl-action="set-origin" aria-pressed="${originFlt === t.key}" data-origin="${esc(t.key)}">${t.label}</button>
            `).join("")}
          </div>
          <input id="pluginMarketSearchInput" aria-label="搜索当前目录中的连接器" type="text" style="flex:1;min-width:200px;height:32px;" value="${esc(STATE.pluginMarketQuery || "")}" placeholder="搜索连接器名称或说明…" />
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="md-btn md-btn--outlined" data-pl-action="refresh-registries">${STATE.pluginCatalogLoading ? "同步中…" : "刷新"}</button>
            <button type="button" class="md-btn ${STATE.pluginShowManual ? "md-btn--tonal" : "md-btn--outlined"}" data-pl-action="toggle-manual">管理源 / 手动安装</button>
          </div>
        </div>

        <div class="kind-ribbon" style="margin-bottom:${hasSecondaryFilter ? "8px" : "14px"};" role="group" aria-label="连接器分类筛选">
          ${cats.map(c => {
            const cnt = Number(catCounts[c.key] || 0);
            const isOn = mcat === c.key;
            const isDisabled = c.key !== "all" && !isOn && cnt === 0 && !STATE.pluginCatalogLoading;
            return `
              <button type="button" class="md-chip kind-flt ${isOn ? "on" : ""}" aria-pressed="${isOn ? "true" : "false"}" data-pl-action="set-category" data-category="${esc(c.key)}"${isDisabled ? " disabled" : ""}>
                <span>${c.label}</span>
                <span class="kcnt tnum">${fmtNum(cnt)}</span>
              </button>
            `;
          }).join("")}
        </div>
        ${activeFilterBarHtml}

        ${manualDrawerHtml}
        ${alertsHtml}
        ${!separateOnly && STATE.bundledCatalog?.failed ? `<div class="pl-catalog-warning" role="status">
          <span>随应用提供的连接器暂时无法读取。请检查应用版本或重试。</span>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="retry-bundled">重新读取</button>
        </div>` : ""}
        ${!separateOnly && STATE.bundledCatalog?.loading ? `<p class="pl-section-sub" role="status">正在读取随应用提供的连接器…</p>` : ""}
        ${separateOnly ? `<p class="pl-section-sub">独立扩展需要自行安装和启用，不会随常规数据源同步。安装前请核对来源、权限与使用条件。</p>` : ""}

        ${(() => {
          const officialItems = filtered.filter(x => x.origin === "official" && x.tier !== "bundled");
          const bundledItems = filtered.filter(x => x.tier === "bundled");
          const communityItems = filtered.filter(x => x.origin === "community");
          const renderCard = (item) => {
            const isOff = item.origin === "official" && item.tier !== "bundled";
            const ds = item.daemon_status || {};
            const hasLastRunErr = Boolean(item.installed && item.last_run && item.last_run.ok === false);
            const cardStateCls = hasLastRunErr ? "is-warn" : (item.enabled && (!isOff || item.bundleEnabled) ? "connected" : "");
            const cardBorderStyle = hasLastRunErr ? ' style="border-color:color-mix(in srgb, var(--md-sys-color-warn) 38%, var(--md-sys-color-card-border));"' : "";
            const catLbl = _MARKET_CATEGORY_LABELS[_marketCategoryFor(item)] || "扩展连接器";
            const modeLbl = _consumptionModeLabel(item.consumption_mode);
            const displayName = _formatPluginDisplayName(item);
            return `
              <article class="agent-card market-card ${cardStateCls}" data-connector-origin="${item.separate_extension ? "separate" : item.origin}" data-connector-source="${esc(item.source_namespace || "")}"${cardBorderStyle}>
                <div style="cursor:pointer;" data-pl-action="select-detail" data-plugin-id="${esc(item.id)}">
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
                    <div style="display:flex;align-items:center;gap:7px;min-width:0;">
                      <span class="sb-ic">${channelIconSvg(item.icon || "plug")}</span>
                      <strong style="font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(displayName)}">${esc(displayName)}</strong>
                      <span class="origin-badge ${item.origin === "official" ? "first-party" : "community"}">${item.separate_extension ? "独立扩展" : item.origin === "official" ? "官方" : "社区"}</span>
                      ${item.origin === "official" ? `<span class="chip">内置</span>` : `<span class="chip pl-mode-chip">${esc(modeLbl)}</span>`}
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;flex:none;">
                      ${isOff
                        ? (item.toggleable
                            ? `<button type="button" class="md-switch ${item.enabled ? "on" : ""}" role="switch" aria-checked="${item.enabled ? "true" : "false"}" data-pl-action="toggle-builtin" data-source="${esc(item.source_namespace)}" data-enabled="${item.enabled ? "0" : "1"}" aria-label="开启或关闭 ${esc(item.name)}"></button>`
                            : `<span class="chip mono">内置</span>`)
                        : (item.installed
                            ? item.capture_paused ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="toggle-enabled" data-enabled="1" data-resume-capture="1" data-plugin-id="${esc(item.id)}" aria-label="恢复 ${esc(item.name || item.id)} 的采集，已连接的本机 Agent 可使用新记录">恢复采集</button>` : `<button type="button" class="md-switch ${item.enabled ? "on" : ""}" role="switch" aria-checked="${item.enabled}" data-pl-action="toggle-enabled" data-plugin-id="${esc(item.id)}" data-enabled="${item.enabled ? "0" : "1"}" aria-label="启用或停用 ${esc(item.name)}"></button>`
                            : item.bundle ? "" : `<span class="chip mono">v${esc(item.version)}</span>`)}
                    </div>
                  </div>
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:11px;color:var(--muted);margin-top:4px;" title="${esc(item.source_namespace || "")}">
                    <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(item.author)} · ${esc(catLbl)}${item.installed && item.counts_total ? ` · ${fmtNum(item.counts_total)} 条` : ""}${!isOff && ds.configured ? (ds.running ? ` · 运行中` : ` · 进程已停`) : ""}${isOff && item.unified_into === "knowledge" ? " · 统一至「知识」" : ""}${(item.unified_into === "connectors" || (Array.isArray(item.ui_views) && item.ui_views.length > 0 && item.ui_views.every(v => v === "status_only"))) ? " · 工具连接器" : ""}</span>
                    <button type="button" class="md-btn md-btn--text md-btn--compact pl-detail-cue" data-pl-action="select-detail" data-plugin-id="${esc(item.id)}" aria-label="查看 ${esc(item.name)} 详情">详情 →</button>
                  </div>
                  <div class="pl-card-desc">${esc(_cleanPluginDesc(item.description || ""))}</div>
                  ${_renderPluginContextFunnelHtml(item)}
                  ${!isOff && item.installed && item.last_run ? _renderPluginLastRunHtml(item.last_run, true, item.source_namespace) : ""}
                </div>
                <div style="display:flex;align-items:center;justify-content:flex-end;gap:8px;padding-top:9px;border-top:1px solid var(--md-sys-color-outline-variant);flex-wrap:wrap;">
                  <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end;">
                    ${_bundleAction(item)}
                    ${isOff ? (item.enabled ? (item.unified_into === "knowledge" ? `
                      <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="open-knowledge">前往知识库 →</button>
                    ` : (item.unified_into === "connectors" || (Array.isArray(item.ui_views) && item.ui_views.length > 0 && item.ui_views.every(v => v === "status_only")) ? `
                      <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(item.source_namespace)}">状态与配置 →</button>
                    ` : `
                      ${item.bundle ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(item.source_namespace)}" data-open-config="1">设置</button>`}
                      <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(item.source_namespace)}">打开 →</button>
                    `)) : `<span class="chip">模块已关闭</span>`) : (item.installed ? `
                      ${item.has_update ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="install-plugin-url" data-url="${esc(item.download_url || item.repository || "")}" data-sha256="${esc(item.market_sha256 || "")}">升级 ↑</button>` : ""}
                      ${item.enabled ? ((Array.isArray(item.ui_views) && item.ui_views.length > 0 && item.ui_views.every(v => v === "status_only"))
                        ? `<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(item.source_namespace)}">状态与配置 →</button>`
                        : `${item.bundle ? "" : `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(item.source_namespace)}" data-open-config="1">设置</button>`}<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="open-channel" data-namespace="${esc(item.source_namespace)}">打开 →</button>`) : `<span class="chip">已停用</span>`}
                    ` : item.bundle ? "" : `
                      <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="install-plugin-url" data-url="${esc(item.download_url || item.repository || "")}" data-sha256="${esc(item.market_sha256 || "")}">${item.separate_extension ? "单独安装" : "一键安装"}</button>
                    `)}
                  </div>
                </div>
              </article>
            `;
          };

          if (!filtered.length) {
            if (separateOnly && !hasSecondaryFilter) return `<div class="empty md-surface-card">尚未添加独立扩展。请通过「管理源 / 手动安装」选择可信来源。</div>`;
            if (originFlt === "community" && regs.length && !hasSecondaryFilter && !regErrors.length) {
              if (STATE.bundledCatalog?.loading || STATE.bundledCatalog?.failed) return "";
              if (connectors.some(item => item.separate_extension)) {
                return `<div class="empty md-surface-card">常规连接器请在「全部」中查看。单独安装的扩展请切换到「独立扩展」。</div>`;
              }
            }
            return `<div class="empty md-surface-card"><div>${originFlt === "community" && !regs.length ? "当前尚未订阅社区连接器目录源。" : "没有找到匹配的连接器，试试切换「全部 / 官方 / 社区」筛选或清空关键词。"}</div>${originFlt === "community" && !regs.length && suggestedBtnsHtml ? `<div style="display:flex;justify-content:center;margin-top:8px;">${suggestedBtnsHtml}</div>` : ""}</div>`;
          }
          const sections = [];
          if (officialItems.length) {
            sections.push(`
              <section class="pl-tier-section" data-pl-section="builtin" aria-label="内置官方模块">
                <div class="pl-section-head">
                  <div class="pl-section-title-row">
                    <h2 class="pl-section-title">内置模块</h2>
                    <span class="origin-badge first-party">官方</span>
                    <span class="chip tnum">${fmtNum(officialItems.length)}</span>
                  </div>
                <div class="pl-section-sub">${STATE.nativeStatus?.privacyPaused === true ? "采集已暂停。" : ""}开关表示模块是否可用。实际采集取决于系统授权和所选范围，手动连接的本机 Agent 可使用新记录。</div>
                </div>
                <div class="agent-grid">${officialItems.map(renderCard).join("")}</div>
              </section>
            `);
          }
          if (bundledItems.length) {
            sections.push(`
              <section class="pl-tier-section" data-pl-section="bundled" aria-label="随应用提供的连接器">
                <div class="pl-section-head">
                  <h2 class="pl-section-title">随应用提供的连接器</h2>
                  <div class="pl-section-sub">选择要采集的目录、仓库或账号后再连接。手动连接的本机 Agent 可使用新记录。</div>
                </div>
                <div class="agent-grid">${bundledItems.map(renderCard).join("")}</div>
              </section>
            `);
          }
          if (communityItems.length) {
            sections.push(`
              <section class="pl-tier-section" data-pl-section="${separateOnly ? "separate" : "community"}" aria-label="${separateOnly ? "独立扩展" : "社区连接器外置隔离生态"}">
                <div class="pl-section-head">
                  <div class="pl-section-title-row">
                    <h2 class="pl-section-title">${separateOnly ? "独立扩展" : "社区连接器（外置 .rmplugin 隔离生态）"}</h2>
                    <span class="origin-badge community">${separateOnly ? "单独安装" : "社区"}</span>
                    <span class="chip tnum">${fmtNum(communityItems.length)}</span>
                  </div>
                  <div class="pl-section-sub">${separateOnly ? "独立扩展由社区维护。请核对当前版本的采集范围和助手访问权限。" : "社区独立维护的连接器。启用前请核对来源和采集范围，手动连接的本机 Agent 可使用新记录。"}</div>
                </div>
                <div class="agent-grid">${communityItems.map(renderCard).join("")}</div>
              </section>
            `);
          }
          return sections.join("");
        })()}
      `;
    }
  } else {
    const valRes = STATE.pluginValResult;
    const verRes = STATE.pluginVerifyResult;
    const packRes = STATE.pluginPackResult;
    const scafRes = STATE.pluginScaffoldResult;
    const sampleBus = JSON.stringify({
      events: [{
        source: "notes.my_connector",
        kind: "note",
        t_start: Date.now(),
        actor: "owner",
        content: { title: "标题", text: "正文内容", tags: ["demo"] },
        context: { path: "demo.md" },
        provenance: { connector: "my-connector-id", source_id: "note:demo.md" },
        privacy: { tier: "shareable", device_bound: true }
      }]
    }, null, 2);

    bodyHtml = `
      <div class="tl-group-lbl">工具一：规范自检 &amp; 打包 .rmplugin</div>
      <section class="md-surface-card ap-card">
        <div style="font-size:12px;color:var(--muted);margin-bottom:8px;">静态安全扫描（manifest 规范、密钥/路径泄漏、语法检查，任一项失败立即终止）+ 临时本地 Hub 双轮幂等校验（二次同步零重复写入，非 OS 级进程隔离）。</div>
        <div style="display:flex;gap:7px;flex-wrap:wrap;align-items:center;">
          <input id="plugAuthorDir" type="text" style="flex:1;min-width:240px;height:32px;" placeholder="/path/to/rawmemory-connector-xxx" value="${esc(scafRes ? scafRes.plugin_dir : "")}" />
          <button type="button" class="md-btn md-btn--outlined" data-pl-action="validate-dir">快速 Schema 校验</button>
          <button type="button" class="md-btn md-btn--tonal" data-pl-action="verify-dir">运行规范自检</button>
          <button type="button" class="md-btn md-btn--filled" data-pl-action="pack-dir">打包 .rmplugin</button>
        </div>
        ${verRes ? `
          <div style="margin-top:10px;display:flex;flex-direction:column;gap:6px;">
            <div class="mem-fb-note ${verRes.ok ? "ok" : "bad"}" style="margin-top:0;">
              <strong>${verRes.ok ? "✓ 规范自检全部通过" : "✕ 规范自检未通过"}</strong>
              ${verRes.metrics ? `<span>· pass1=${verRes.metrics.pass1_created ?? "-"} · pass2=${verRes.metrics.pass2_created ?? "-"}</span>` : ""}
            </div>
            ${(verRes.checks || []).map(ck => `
              <div style="font-size:12px;display:flex;align-items:center;gap:8px;padding:4px 8px;border-radius:7px;background:var(--md-sys-color-surface-container);">
                <span class="chip ${ck.ok ? "ok" : "bad"}">${ck.ok ? "PASS" : "FAIL"}</span>
                <strong class="mono" style="font-size:11.5px;">${esc(ck.name)}</strong>
                <span style="color:var(--fg-2);">${esc(ck.detail)}</span>
              </div>
            `).join("")}
          </div>
        ` : ""}
        ${valRes ? `
          <div class="mem-fb-note ${valRes.ok ? "ok" : "bad"}" style="margin-top:10px;">
            <strong>${valRes.ok ? "✓ 协议校验通过" : "✕ 协议校验失败"}</strong>
            ${(valRes.errors || []).length ? `<span>· ${esc(valRes.errors.join("；"))}</span>` : ""}
          </div>
        ` : ""}
        ${packRes ? `
          <div style="margin-top:12px;display:flex;flex-direction:column;gap:8px;">
            <div class="mem-fb-note ok" style="margin-top:0;">
              <strong>✓ 已生成发布包：${esc(packRes.package_name)}</strong>
              <span>· ${fmtNum(packRes.bytes)} B · SHA-256: <code class="mono">${esc((packRes.sha256 || "").slice(0, 16))}…</code></span>
            </div>
            <div class="mono" style="font-size:11px;color:var(--muted);">产物路径：${esc(packRes.package_path)}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:4px;">
              <span style="font-size:12px;font-weight:600;">社区目录条目（registry-entry.json）</span>
              <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="copy-pack-entry">复制条目</button>
            </div>
            <pre class="code-pre">${esc(JSON.stringify(packRes.registry_entry, null, 2))}</pre>
          </div>
        ` : ""}
      </section>

      <div class="tl-group-lbl">工具二：一键生成新连接器脚手架</div>
      <section class="md-surface-card ap-card">
        <div class="edit-grid" style="margin-bottom:10px;">
          <div class="edit-field full"><label>生成目录路径</label><input id="scafDir" type="text" placeholder="~/Downloads/rawmemory-connector-demo" /></div>
          <div class="edit-field"><label>插件 ID（小写字母/数字/连字符）</label><input id="scafId" type="text" placeholder="rawmemory-connector-demo" /></div>
          <div class="edit-field"><label>显示名称</label><input id="scafName" type="text" placeholder="Demo 数据连接器" /></div>
          <div class="edit-field"><label>数据命名空间 (source_namespace)</label><input id="scafNs" type="text" placeholder="docs.demo" /></div>
          <div class="edit-field"><label>作者</label><input id="scafAuthor" type="text" value="Community Author" /></div>
        </div>
        <div style="display:flex;justify-content:flex-end;">
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-pl-action="scaffold-dir">生成脚手架项目</button>
        </div>
        ${scafRes ? `<div class="mem-fb-note ok" style="margin-top:10px;"><strong>✓ 已生成脚手架</strong><span>· ${esc(scafRes.plugin_dir)}</span></div>` : ""}
      </section>

      <div class="tl-group-lbl">开放本地事件总线协议（Connector Protocol v1）</div>
      <section class="md-surface-card ap-card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:8px;flex-wrap:wrap;">
          <div style="font-size:11.5px;color:var(--muted);">任意语言（Swift / Python / Rust / Node / Go）均可直接 POST 到 <code>${esc(ingestEp)}</code></div>
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="copy-sample-bus">复制示例</button>
        </div>
        <pre id="sampleBusPre" class="code-pre">${esc(sampleBus)}</pre>
      </section>
    `;
  }

  patchInnerHtmlPreservingState(el, `
    <div class="tl-head">
      <div>
        <h1 class="tl-title">连接器市场</h1>
        <div class="tl-sub">常规连接器随应用提供，选择采集范围后即可连接。独立扩展需自行安装和启用。</div>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-pl-action="back-warehouse">← 返回数据源</button>
        <div class="md-seg" role="tablist" aria-label="连接器市场视图">
          <button type="button" class="md-seg-btn ${sub === "market" ? "on" : ""}" data-pl-action="set-sub" data-sub="market">连接器目录 (${cntAll})</button>
          <button type="button" class="md-seg-btn ${sub === "author" ? "on" : ""}" data-pl-action="set-sub" data-sub="author">开发者工具</button>
        </div>
      </div>
    </div>
    ${bodyHtml}
  `);
}

// ==================== Generic Connector Multi-Surface Feeds (Social Feed / Stitched Articles / Favorites) ====================
async function loadConnectorFeeds(sourceFilter) {
  const seq = _apNextSeq("connectorFeeds");
  if (_connectorFeedsAbortCtrl) {
    try { _connectorFeedsAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _connectorFeedsAbortCtrl = ctrl;
  try {
    const qs = sourceFilter ? `&source=${encodeURIComponent(sourceFilter)}` : "";
    const data = await _apFetchJson("/api/channels/chat/feeds?surface=all&limit=100" + qs, ctrl ? { signal: ctrl.signal } : {});
    if (!_apIsLatestSeq("connectorFeeds", seq)) return;
    STATE.connectorFeeds = data;
    if (STATE.tab === "channels" || (STATE.tab === "debug" && STATE.debugSub === "raw")) {
      renderChannels();
    }
  } catch (err) {
    if (err && err.name === "AbortError") return;
    console.error(err);
  }
}

function setConnectorSurface(surf) {
  STATE.connectorSurface = surf;
  STATE.showChatConfig = false;
  STATE.showChatPaste = false;
  STATE.connectorSelectedFeedId = null;
  if (surf !== "chat") {
    loadConnectorFeeds(STATE.selectedChannel);
  }
  renderChannels();
}

async function deleteConnectorFeed(targetId) {
  try {
    await _apFetchJson("/api/channels/chat/feed/" + encodeURIComponent(targetId), { method: "DELETE" });
    STATE.connectorSelectedFeedId = null;
    showToast("已删除该条内容记录");
    await loadConnectorFeeds(STATE.selectedChannel);
  } catch (err) {
    showToast(_apErrMsg(err, "删除失败"));
  }
}

async function promoteConnectorFeedToMemory(title, body, targetType, evidenceIds) {
  if (!evidenceIds.length || evidenceIds.some(id => !id)) {
    showToast("原文引用不完整，请刷新后再试");
    return;
  }
  if (evidenceIds.length > 32) {
    showToast("文章超过 32 个片段，暂不能整篇存为记忆");
    return;
  }
  if (body.length > 32000) {
    showToast("文章超出 32,000 字，暂不能整篇存为记忆");
    return;
  }
  try {
    const data = await _apFetchJson("/api/channels/chat/distill", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [{
          target_type: targetType,
          title: (title || "阅读笔记").slice(0, 180),
          body,
          scope: "global",
          evidence_ids: evidenceIds,
          tags: ["连接器沉淀"],
        }],
        mark_episodes_curated: false,
      }),
    });
    if (data.created_count !== 1) {
      throw new Error(typeof data.detail === "string" ? data.detail : "请核对原文与引用");
    }
    showToast("已存为记忆，可回看原文");
    await loadTimeline();
  } catch (err) {
    showToast("未能保存记忆，" + String(err.message || err));
  }
}

function promoteSelectedConnectorFeed(targetId, surface) {
  const feeds = STATE.connectorFeeds || {};
  const list = surface === "articles" ? (feeds.articles || []) : (feeds.items || []);
  const obj = list.find(x => x.id === targetId);
  if (!obj) { showToast("未找到该条记录"); return; }
  const title = obj.title || obj.author || "内容笔记";
  const body = obj.text || "";
  const kind = surface === "articles" ? "episode_note" : "fact";
  if (obj.privacy_tier === "local_only") { showToast("原文包含旧版受限记录，请改选其他内容"); return; }
  const refs = surface === "articles" ? (obj.event_ids || []) : [obj.id];
  return promoteConnectorFeedToMemory(title, body, kind, refs);
}

// ==================== Global ⌘K Floating Command & Memory Palette ====================
let _cmdkTimer = null;
let _cmdkReqSeq = 0;
function openCmdK() {
  if (typeof ONBOARDING_STATE !== "undefined" && ONBOARDING_STATE && ONBOARDING_STATE.open) return;
  STATE.cmdkOpen = true;
  const modal = document.getElementById("cmdkModal");
  if (modal) modal.classList.remove("hidden");
  const inp = document.getElementById("cmdkInput");
  if (inp) { inp.value = STATE.cmdkQuery; setTimeout(() => inp.focus(), 10); }
  fetchCmdK(STATE.cmdkQuery);
}

function closeCmdK() {
  STATE.cmdkOpen = false;
  const modal = document.getElementById("cmdkModal");
  if (modal) modal.classList.add("hidden");
}

function onCmdKInput(val) {
  STATE.cmdkQuery = val;
  clearTimeout(_cmdkTimer);
  _cmdkTimer = setTimeout(() => fetchCmdK(val), 120);
}

async function fetchCmdK(q) {
  const seq = ++_cmdkReqSeq;
  if (_cmdkAbortCtrl) {
    try { _cmdkAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _cmdkAbortCtrl = ctrl;
  try {
    const res = await _apFetchJson("/api/command/search?limit=24&q=" + encodeURIComponent(q || ""), ctrl ? { signal: ctrl.signal } : {});
    if (seq !== _cmdkReqSeq) return;
    STATE.cmdkItems = Array.isArray(res && res.items) ? res.items : [];
    STATE.cmdkSelectedIdx = 0;
    renderCmdK();
  } catch (err) {
    if (err && err.name === "AbortError") return;
    console.error(err);
  }
}

function selectCmdK(idx, scrollRow) {
  const items = STATE.cmdkItems || [];
  if (!items.length) return;
  const clamped = Math.max(0, Math.min(idx, items.length - 1));
  STATE.cmdkSelectedIdx = clamped;
  renderCmdK();
  if (scrollRow) {
    const active = document.querySelector("#cmdkBody .cmdk-row.on");
    if (active && typeof active.scrollIntoView === "function") {
      active.scrollIntoView({ block: "nearest" });
    }
  }
}

function jumpCmdK(idx) {
  const it = STATE.cmdkItems[idx];
  if (!it) return;
  closeCmdK();
  const topTabs = new Set(["today", "memory", "vault", "profiles", "agents", "plugins", "debug"]);
  if (it.nav === "memory" && it.id && typeof navigateToMemoryItem === "function") {
    const artKind = it.artifact_type
      || (it.kind === "决策" || String(it.id).startsWith("dec_") ? "decision" : "memory");
    navigateToMemoryItem(it.id, artKind);
    return;
  }
  if (it.nav && topTabs.has(it.nav)) {
    switchTab(it.nav);
  } else if (it.nav === "ai_chat") {
    switchTab("channels", "ai_chat");
    if (it.session_id && typeof openAIChatSession === "function") {
      openAIChatSession(it.session_id);
    }
  } else if (it.nav) {
    switchTab("channels", it.nav);
    if (it.session_id && typeof openPluginSession === "function") {
      openPluginSession(it.session_id);
    }
  } else {
    switchTab("today");
  }
}

function copyCmdKForAgent(idx) {
  const it = STATE.cmdkItems[idx];
  if (!it) return;
  if (it.privacy_tier !== "shareable") { showToast("受保护的原文不能作为 Agent 上下文复制"); return; }
  const text = `[${it.kind}] ${it.title}\n(${it.subtitle})\n\n${it.body}`;
  copyTextVal(text, "已复制为 Agent 可用上下文");
}

function _bindCmdKEvents(box) {
  if (!box || box.dataset.cmdkBound === "1") return;
  box.dataset.cmdkBound = "1";
  box.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target.closest("[data-cmdk-action]") : null;
    if (!el || !box.contains(el)) return;
    const act = el.dataset.cmdkAction;
    const idx = Number(el.dataset.idx || 0);
    if (act === "select") selectCmdK(idx);
    else if (act === "jump") jumpCmdK(idx);
    else if (act === "copy") copyCmdKForAgent(idx);
  });
  box.addEventListener("dblclick", (ev) => {
    const el = ev.target instanceof Element ? ev.target.closest('[data-cmdk-action="select"]') : null;
    if (!el || !box.contains(el)) return;
    jumpCmdK(Number(el.dataset.idx || 0));
  });
}

function _cmdkDisplayTitle(it) {
  const raw = String((it && it.title) || "");
  const body = String((it && (it.snippet || it.body)) || "");
  if (typeof formatReadableTitle === "function") {
    return formatReadableTitle(raw, body);
  }
  return raw;
}

function renderCmdK() {
  const box = document.getElementById("cmdkBody");
  if (!box) return;
  _bindCmdKEvents(box);
  const items = STATE.cmdkItems || [];
  if (!items.length) {
    box.innerHTML = `<div style="grid-column:1/-1;padding:42px 20px;text-align:center;color:var(--muted);font-size:12.5px;">没有匹配到记忆或记录，换个关键词试试</div>`;
    return;
  }
  const sel = items[STATE.cmdkSelectedIdx] || items[0];
  const selTitle = _cmdkDisplayTitle(sel);
  const _normDup = (s) => String(s || "").trim().replace(/[。！？!?；;，,、：:\s]+$/g, "");
  const selBodyStr = String(sel.body || "").trim();
  const hideDupBody = !selBodyStr || _normDup(selBodyStr) === _normDup(selTitle);
  box.innerHTML = `
    <div class="cmdk-list">
      ${items.map((it, i) => `
        <button type="button" class="cmdk-row ${i === STATE.cmdkSelectedIdx ? "on" : ""}" data-cmdk-action="select" data-idx="${i}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="font-size:12.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(_cmdkDisplayTitle(it))}</span>
            <span class="chip" style="height:19px;font-size:10.5px;">${esc(it.kind)}</span>
          </div>
          <div style="font-size:11.5px;color:var(--muted);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(it.subtitle)}</div>
        </button>
      `).join("")}
    </div>
    <div class="cmdk-preview">
      <div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">
          <span class="chip">${esc(sel.group)}</span>${sel.privacy_tier === "local_only" ? `<span class="chip amber">旧版受限记录</span>` : ""}
          <span class="mono" style="font-size:11px;color:var(--muted);">${esc(fmtTimeShort(sel.t_ms))}</span>
        </div>
        <div style="font-size:14px;font-weight:650;margin-bottom:8px;">${esc(selTitle)}</div>
        ${hideDupBody
          ? (sel.subtitle ? `<div style="font-size:12px;color:var(--muted);">${esc(sel.subtitle)}</div>` : "")
          : `<div style="font-size:12.5px;color:var(--fg-2);line-height:1.6;white-space:pre-wrap;word-break:break-word;">${esc(selBodyStr)}</div>`}
      </div>
      <div style="display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-top:16px;padding-top:10px;border-top:1px solid var(--md-sys-color-outline-variant);">
        ${sel.privacy_tier === "shareable" ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-cmdk-action="copy" data-idx="${STATE.cmdkSelectedIdx}">复制给 Agent ⌘↵</button>` : ""}
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-cmdk-action="jump" data-idx="${STATE.cmdkSelectedIdx}">前往查看 ↵</button>
      </div>
    </div>
  `;
}

document.addEventListener("keydown", (ev) => {
  const obOpen = typeof ONBOARDING_STATE !== "undefined" && Boolean(ONBOARDING_STATE && ONBOARDING_STATE.open);
  if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
    ev.preventDefault();
    if (obOpen) return;
    if (STATE.cmdkOpen) closeCmdK(); else openCmdK();
  } else if (!STATE.cmdkOpen) {
    return;
  } else if (ev.key === "Escape") {
    ev.preventDefault();
    ev.stopImmediatePropagation();
    closeCmdK();
  } else if (ev.key === "ArrowDown") {
    ev.preventDefault();
    selectCmdK((STATE.cmdkSelectedIdx || 0) + 1, true);
  } else if (ev.key === "ArrowUp") {
    ev.preventDefault();
    selectCmdK((STATE.cmdkSelectedIdx || 0) - 1, true);
  } else if (ev.key === "Enter" && !ev.isComposing) {
    ev.preventDefault();
    if (ev.metaKey || ev.ctrlKey || ev.shiftKey) {
      copyCmdKForAgent(STATE.cmdkSelectedIdx || 0);
    } else {
      jumpCmdK(STATE.cmdkSelectedIdx || 0);
    }
  } else if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "c") {
    const selText = typeof window !== "undefined" && window.getSelection ? String(window.getSelection() || "") : "";
    const activeEl = document.activeElement;
    const isInputSelection = activeEl && (activeEl.tagName === "INPUT" || activeEl.tagName === "TEXTAREA")
      && activeEl.selectionStart !== activeEl.selectionEnd;
    if (!selText && !isInputSelection) {
      ev.preventDefault();
      copyCmdKForAgent(STATE.cmdkSelectedIdx || 0);
    }
  }
});

