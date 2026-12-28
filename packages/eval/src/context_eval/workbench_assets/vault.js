// ==================== View 2: Vault (Simple Per-Item Direct-Use vs Confirm-Required Controls) ====================
let _VAULT_OWNER_TOKEN = "";
let _VAULT_POLL_TIMER = null;
let _VAULT_POLL_IN_FLIGHT = false;
let _VAULT_POLL_VIS_HANDLER = null;
let _vaultLoadLocalSeq = 0;
let _VAULT_AUDIT_ROWS = null;
let _VAULT_AUDIT_SHOW_PREVIEW = false;
let _VAULT_EDITING_REC = null;
let _VAULT_EDITING_ATT_ID = null;
let _VAULT_FORM_ACTIVE_SLOT = "custom";
let _VAULT_DISCOVERY_STATE = null;
let _vaultDiscoverySeq = 0;
let _vaultPendingUploads = [];
let _vaultPendingSeq = 0;
let _vaultModalBlobUrl = "";
let _vaultUrlEpoch = 0;
let _VAULT_SAVE_CONFIRM_BOUND = false;
let _VAULT_SAVING_FORM = false;
let _VAULT_SAVING_ATT_META = false;
const _vaultObjectUrls = new Set();
const _vaultThumbCache = new Map();
const _VAULT_THUMB_MAX_CONCURRENT = 4;
const _VAULT_THUMB_CACHE_MAX = 80;
let _vaultThumbInFlight = 0;
const _vaultThumbQueue = [];
const _vaultThumbQueuedOrActive = new Set();
let _vaultAutofillAbortCtrl = null;
const _VAULT_BUSY_REQ = {};
const _VAULT_BUSY_API_KEY_PROP = {};
let _VAULT_NATIVE_CAPS = { checked: false, hasKeychainPassphrase: false, needsKeychainConfirmation: false };
let _vaultUnlockBusy = false;

const _VAULT_DEFAULT_SLOTS = {
  id_front: { slot: "id_front", label_zh: "身份证人像面", label_en: "ID Front" },
  id_back: { slot: "id_back", label_zh: "身份证国徽面", label_en: "ID Back" },
  id_handheld: { slot: "id_handheld", label_zh: "手持身份证", label_en: "Handheld ID" },
  license_original: { slot: "license_original", label_zh: "营业执照正本", label_en: "Business License Original" },
  license_copy: { slot: "license_copy", label_zh: "营业执照副本", label_en: "Business License Copy" },
  license_stamped: { slot: "license_stamped", label_zh: "盖章复印件", label_en: "Stamped Copy" },
  passport_bio: { slot: "passport_bio", label_zh: "护照资料页", label_en: "Passport Bio Page" },
  custom: { slot: "custom", label_zh: "证件/图片原件", label_en: "Custom Document" },
};

const _VAULT_DEFAULT_PRESETS_BY_TYPE = {
  identity_doc: ["id_front", "id_back", "id_handheld", "passport_bio", "custom"],
  cn_id_card: ["id_front", "id_back", "id_handheld"],
  passport: ["passport_bio", "custom"],
  business_license: ["license_original", "license_copy", "license_stamped", "custom"],
  company_entity: ["license_original", "license_copy", "license_stamped", "custom"],
  person_profile: ["id_front", "id_back", "passport_bio", "custom"],
  default: ["custom"],
};

const _VAULT_ACCEPT_FILES = "image/jpeg,image/png,image/webp,image/heic,image/heif,application/pdf";

function _clearVaultOwnerToken() {
  _VAULT_OWNER_TOKEN = "";
}

async function _vaultFetchJson(url, opts) {
  if (typeof fetchJsonChecked === "function") {
    return fetchJsonChecked(url, opts);
  }
  if (typeof fetch !== "function") {
    const err = new Error("fetch unavailable");
    err.status = 0;
    throw err;
  }
  const res = await fetch(url, opts);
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

function _vaultThumbCacheGet(attId) {
  if (!attId || !_vaultThumbCache.has(attId)) return "";
  const url = _vaultThumbCache.get(attId);
  _vaultThumbCache.delete(attId);
  _vaultThumbCache.set(attId, url);
  return url;
}

function _vaultThumbCacheSet(attId, objUrl) {
  if (!attId || !objUrl) return;
  if (_vaultThumbCache.has(attId)) {
    const prev = _vaultThumbCache.get(attId);
    if (prev && prev !== objUrl) _revokeTrackedObjectUrl(prev);
    _vaultThumbCache.delete(attId);
  }
  _vaultThumbCache.set(attId, objUrl);
  while (_vaultThumbCache.size > _VAULT_THUMB_CACHE_MAX) {
    const oldestKey = _vaultThumbCache.keys().next().value;
    if (oldestKey === undefined || oldestKey === attId) break;
    const oldestUrl = _vaultThumbCache.get(oldestKey);
    _vaultThumbCache.delete(oldestKey);
    if (oldestUrl) _revokeTrackedObjectUrl(oldestUrl);
  }
}

function _vaultOwnerHeaders() {
  const h = { "Content-Type": "application/json" };
  if (_VAULT_OWNER_TOKEN) h["X-Vault-Owner-Token"] = _VAULT_OWNER_TOKEN;
  return h;
}

function _vaultOwnerAuthHeaders() {
  const h = {};
  if (_VAULT_OWNER_TOKEN) h["X-Vault-Owner-Token"] = _VAULT_OWNER_TOKEN;
  return h;
}

function _vaultSlotsMap() {
  const remote = STATE.vault && STATE.vault.attachment_presets && STATE.vault.attachment_presets.slots;
  return (remote && typeof remote === "object") ? remote : _VAULT_DEFAULT_SLOTS;
}

function _vaultSlotLabel(slot) {
  const key = String(slot || "custom").trim().toLowerCase() || "custom";
  const slots = _vaultSlotsMap();
  const item = slots[key] || _VAULT_DEFAULT_SLOTS[key] || _VAULT_DEFAULT_SLOTS.custom;
  return item.label_zh || key;
}

function _vaultPresetsForForm(kind, docType) {
  const remote = STATE.vault && STATE.vault.attachment_presets && STATE.vault.attachment_presets.presets_by_type;
  const slots = _vaultSlotsMap();
  const lookupKey = (kind === "identity_doc" && (docType === "cn_id_card" || docType === "passport"))
    ? docType
    : (kind || "default");
  if (remote && Array.isArray(remote[lookupKey]) && remote[lookupKey].length) {
    return remote[lookupKey];
  }
  const keys = _VAULT_DEFAULT_PRESETS_BY_TYPE[lookupKey] || _VAULT_DEFAULT_PRESETS_BY_TYPE.default;
  return keys.map(k => slots[k] || _VAULT_DEFAULT_SLOTS[k]).filter(Boolean);
}

function _createTrackedObjectUrl(blob) {
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return "";
  try {
    const url = URL.createObjectURL(blob);
    if (url) _vaultObjectUrls.add(url);
    return url;
  } catch (_) {
    return "";
  }
}

function _revokeTrackedObjectUrl(url) {
  if (!url) return;
  _vaultObjectUrls.delete(url);
  if (typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
    try { URL.revokeObjectURL(url); } catch (_) { /* ignore */ }
  }
}

function _revokeAllVaultObjectUrls() {
  _vaultUrlEpoch += 1;
  for (const url of Array.from(_vaultObjectUrls)) {
    if (typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
      try { URL.revokeObjectURL(url); } catch (_) { /* ignore */ }
    }
  }
  _vaultObjectUrls.clear();
  _vaultThumbCache.clear();
  _vaultThumbQueue.length = 0;
  _vaultThumbQueuedOrActive.clear();
  _vaultThumbInFlight = 0;
  if (_vaultAutofillAbortCtrl) {
    try { _vaultAutofillAbortCtrl.abort(); } catch (_) {}
    _vaultAutofillAbortCtrl = null;
  }
  _vaultModalBlobUrl = "";
  _vaultPendingUploads = [];
  _VAULT_EDITING_ATT_ID = null;
  _VAULT_DISCOVERY_STATE = null;
  _vaultDiscoverySeq += 1;
  if (typeof document !== "undefined") {
    for (const img of document.querySelectorAll(".vault-att-thumb-img, .vault-pending-thumb")) {
      img.removeAttribute("src");
    }
    for (const grid of document.querySelectorAll(".vault-att-grid")) {
      grid.innerHTML = "";
    }
    const pendingBox = document.getElementById("vaultFormPendingList");
    if (pendingBox) pendingBox.innerHTML = "";
    const discCard = document.getElementById("vaultDiscoveryCard");
    if (discCard) discCard.remove();
  }
  closePreviewModal();
  closeVaultSaveConfirmModal();
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("pagehide", _revokeAllVaultObjectUrls);
}

async function _refreshVaultNativeCaps() {
  // Older native builds couple shortcut storage to background consent.
  // Missing or incomplete capabilities must leave only password unlock.
  _VAULT_NATIVE_CAPS = { checked: false, hasKeychainPassphrase: false, needsKeychainConfirmation: false };
  if (typeof hasNativeActionBridge !== "function" || !hasNativeActionBridge()) return;
  try {
    const res = await callNativeAction("vaultNativeStatus", {}, 3000);
    if (res?.ok === true && typeof res.hasKeychainPassphrase === "boolean"
        && typeof res.needsKeychainConfirmation === "boolean") {
      _VAULT_NATIVE_CAPS = {
        checked: true,
        hasKeychainPassphrase: res.hasKeychainPassphrase && !res.needsKeychainConfirmation,
        needsKeychainConfirmation: res.hasKeychainPassphrase && res.needsKeychainConfirmation,
      };
    }
  } catch (_) {
    // Keep manual unlock available when the bridge cannot confirm support.
  }
}

function _canSaveVaultShortcut() {
  return _VAULT_NATIVE_CAPS.checked && !_VAULT_NATIVE_CAPS.hasKeychainPassphrase
    && !_VAULT_NATIVE_CAPS.needsKeychainConfirmation;
}

function _stopVaultPoll() {
  if (_VAULT_POLL_TIMER) {
    clearInterval(_VAULT_POLL_TIMER);
    _VAULT_POLL_TIMER = null;
  }
  _VAULT_POLL_IN_FLIGHT = false;
  if (_VAULT_POLL_VIS_HANDLER && typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", _VAULT_POLL_VIS_HANDLER);
    _VAULT_POLL_VIS_HANDLER = null;
  }
}

function _ensureVaultPoll() {
  if (_VAULT_POLL_TIMER) return;
  const tick = async () => {
    if (STATE.tab !== "vault") {
      _stopVaultPoll();
      return;
    }
    if (typeof document !== "undefined" && document.hidden) return;
    if (_VAULT_POLL_IN_FLIGHT) return;
    _VAULT_POLL_IN_FLIGHT = true;
    try {
      const reqOpts = { headers: _vaultOwnerAuthHeaders(), credentials: "same-origin" };
      const [r, pairSt, apiKeyRes] = await Promise.all([
        _vaultFetchJson("/api/vault/requests?status=pending&limit=20", reqOpts),
        _vaultFetchJson("/api/vault/extension/pair/status", reqOpts).catch(() => null),
        _vaultFetchJson("/api/vault/api-key/proposals", reqOpts).catch(() => null),
      ]);
      if (!STATE.vault || STATE.tab !== "vault") return;
      if (!r || !Array.isArray(r.requests)) return;
      const prevIds = (STATE.vault.pending_requests || []).map(x => x.id).join(",");
      const nextList = r.requests;
      const nextIds = nextList.map(x => x.id).join(",");
      const curPairList = (STATE.vault.extension_pairing && Array.isArray(STATE.vault.extension_pairing.pending))
        ? STATE.vault.extension_pairing.pending
        : [];
      const nextPairList = (pairSt && Array.isArray(pairSt.pending)) ? pairSt.pending : curPairList;
      const prevPairs = curPairList.map(x => x.pair_id).join(",");
      const nextPairs = nextPairList.map(x => x.pair_id).join(",");
      const curPropList = Array.isArray(STATE.vault.api_key_proposals) ? STATE.vault.api_key_proposals : [];
      const nextPropList = (apiKeyRes && Array.isArray(apiKeyRes.proposals)) ? apiKeyRes.proposals : curPropList;
      const prevProps = curPropList.map(x => `${x.proposal_id}:${x.dedup_status}`).join(",");
      const nextProps = nextPropList.map(x => `${x.proposal_id}:${x.dedup_status}`).join(",");
      if (prevIds !== nextIds || prevPairs !== nextPairs || prevProps !== nextProps) {
        STATE.vault.pending_requests = nextList;
        STATE.vault.pending_requests_count = nextList.length;
        if (pairSt && Array.isArray(pairSt.pending)) STATE.vault.extension_pairing = pairSt;
        if (apiKeyRes && Array.isArray(apiKeyRes.proposals)) {
          STATE.vault.api_key_proposals = nextPropList;
        }
        renderVault();
        if (STATE.vault.unlocked && !_needsVaultOwnerReauth(STATE.vault)) await loadAutofillPreview();
      }
    } catch (_) {
      // Quiet poll failure: preserve last-good STATE.vault and pending_requests.
    } finally {
      _VAULT_POLL_IN_FLIGHT = false;
    }
  };
  _VAULT_POLL_TIMER = setInterval(() => { tick(); }, 4500);
  if (typeof document !== "undefined") {
    _VAULT_POLL_VIS_HANDLER = () => {
      if (!document.hidden && STATE.tab === "vault") tick();
    };
    document.addEventListener("visibilitychange", _VAULT_POLL_VIS_HANDLER);
  }
}

async function loadVault() {
  const seq = typeof _nextReqSeq === "function" ? _nextReqSeq("vault") : ++_vaultLoadLocalSeq;
  try {
    const [statusData] = await Promise.all([
      _vaultFetchJson("/api/vault/status", { headers: _vaultOwnerAuthHeaders(), credentials: "same-origin" }),
      _refreshVaultNativeCaps(),
    ]);
    const isLatest = typeof _isLatestReqSeq === "function" ? _isLatestReqSeq("vault", seq) : (seq === _vaultLoadLocalSeq);
    if (!isLatest) return;
    if (!statusData || typeof statusData !== "object") return;
    if (statusData.owner_session_valid === false) {
      _VAULT_OWNER_TOKEN = "";
    }
    STATE.vault = statusData;
    if (!STATE.vault || !STATE.vault.unlocked || _needsVaultOwnerReauth(STATE.vault)) {
      _VAULT_DISCOVERY_STATE = null;
      _vaultDiscoverySeq += 1;
    }
    if (typeof renderNav === "function") renderNav();
    renderVault();
    if (STATE.vault.unlocked && !_needsVaultOwnerReauth(STATE.vault)) await loadAutofillPreview();
    if (STATE.tab === "vault") _ensureVaultPoll();
  } catch (err) {
    console.error(err);
    if (STATE.tab === "vault") {
      if (typeof showToast === "function") {
        showToast("资料库状态暂时繁忙，已保留当前视图，请稍后重试");
      }
      _ensureVaultPoll();
    }
  }
}

function _vaultLockIconSvg(directUse, size = 14) {
  if (directUse) {
    return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 9.9-1"></path></svg>`;
  }
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>`;
}

function _vaultEyeSlashIconSvg(size = 13) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`;
}

function _vaultTouchIdIconSvg(size = 15) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 10a2 2 0 0 0-2 2c0 1.02-.1 2.51-.26 4"/><path d="M14 13.12c0 2.38 0 6.38-1 8.88"/><path d="M17.29 21.02c.12-.6.43-2.3.5-3.02"/><path d="M2 12a10 10 0 0 1 18-6"/><path d="M21.8 16c.2-2 .131-5.354 0-6"/><path d="M5 19.5C5.5 18 6 15 6 12a6 6 0 0 1 .34-2"/><path d="M9 6.8a6 6 0 0 1 9 5.2v2"/></svg>`;
}

function _formatVaultOriginHost(rawOrigin) {
  const s = String(rawOrigin || "").trim();
  if (!s) return "";
  try {
    const u = new URL(s);
    if (!u.host) return s;
    return u.protocol === "http:" ? `http://${u.host}` : u.host;
  } catch (_) {
    return s.replace(/^https:\/\//i, "").replace(/\/+$/, "");
  }
}

function _vaultToggleBtnHtml({ directUse, isSecret = false, title, action, attrs = "" }) {
  const toneCls = directUse ? "is-direct" : (isSecret ? "is-secret" : "is-confirm");
  return `<button type="button" class="v-tier-btn ${toneCls}" data-v-action="${esc(action)}" ${attrs} title="${esc(title)}" aria-label="${esc(title)}">${_vaultLockIconSvg(directUse, 14)}</button>`;
}

function _bindVaultEvents(host) {
  if (!host || host.dataset.vaultBound === "1") return;
  host.dataset.vaultBound = "1";
  host.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-v-action]") : null;
    if (!btn || !host.contains(btn)) return;
    const act = btn.dataset.vAction;
    if (act === "touch-id-unlock") {
      vaultTouchIDUnlock();
    } else if (act === "confirm-keychain") {
      vaultTouchIDUnlock(true);
    } else if (act === "vault-auth") {
      vaultAuth(btn.dataset.mode || "unlock");
    } else if (act === "toggle-form") {
      toggleVaultForm();
    } else if (act === "discover-docs") {
      openOrRefreshVaultDocDiscovery();
    } else if (act === "run-discover-docs") {
      runVaultDocDiscovery();
    } else if (act === "close-discover-docs") {
      _VAULT_DISCOVERY_STATE = null;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    } else if (act === "import-discovered-doc") {
      importDiscoveredVaultDoc(btn.dataset.candidateToken || "");
    } else if (act === "load-audit") {
      loadVaultAudit();
    } else if (act === "close-audit") {
      _VAULT_AUDIT_ROWS = null;
      _VAULT_AUDIT_SHOW_PREVIEW = false;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    } else if (act === "toggle-audit-preview") {
      _VAULT_AUDIT_SHOW_PREVIEW = !_VAULT_AUDIT_SHOW_PREVIEW;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    } else if (act === "vault-lock") {
      vaultLock(false);
    } else if (act === "save-form") {
      saveVaultForm();
    } else if (act === "edit-rec") {
      editVaultRec(btn.dataset.recordId || "");
    } else if (act === "toggle-masked") {
      STATE.vaultMasked = !STATE.vaultMasked;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    } else if (act === "set-blind-mode") {
      setVaultBlindApprovalMode(btn.dataset.mode || "natural_language");
    } else if (act === "remove-trusted-host") {
      removeVaultTrustedHost(btn.dataset.host || "");
    } else if (act === "revoke-pairing") {
      revokeExtensionPairing();
    } else if (act === "approve-pairing") {
      approveExtensionPairing(btn.dataset.pairId || "", btn.dataset.approve === "1");
    } else if (act === "decide-request") {
      decideVaultRequest(btn.dataset.reqId || "", btn.dataset.approve === "1");
    } else if (act === "confirm-api-key-proposal") {
      confirmVaultApiKeyProposal(
        btn.dataset.proposalId || "",
        btn.dataset.confirmAction || "create_new",
        btn.dataset.targetRecordId || "",
      );
    } else if (act === "dismiss-api-key-proposal") {
      dismissVaultApiKeyProposal(btn.dataset.proposalId || "");
    } else if (act === "set-record-field-tier") {
      setVaultRecordFieldTier(
        btn.dataset.recordId || "",
        btn.dataset.fieldKey || "",
        btn.dataset.tier || "approval_required",
        btn.dataset.label || "",
      );
    } else if (act === "toggle-subject-field") {
      toggleSubjectFieldAccess(
        btn.dataset.fieldKey || "",
        btn.dataset.allowDirect === "1",
        btn.dataset.label || "",
      );
    } else if (act === "toggle-auto-blind") {
      toggleVaultRecordAutoBlind(
        btn.dataset.recordId || "",
        btn.dataset.enabled === "1",
        btn.dataset.label || "",
      );
    } else if (act === "copy-field") {
      copyFieldIdx(Number(btn.dataset.copyIdx || 0), btn);
    } else if (act === "preview-att") {
      openPreviewModal(
        btn.dataset.previewUrl || "",
        btn.dataset.filename || "",
        btn.dataset.mime || "",
        btn.dataset.dlUrl || "",
        {
          attId: btn.dataset.attId || "",
          slotLabel: btn.dataset.slotLabel || "",
          label: btn.dataset.attLabel || "",
          dims: btn.dataset.dims || "",
        },
      );
    } else if (act === "pick-slot") {
      _VAULT_FORM_ACTIVE_SLOT = btn.dataset.slot || "custom";
      _highlightActiveSlotPill();
      const inp = document.getElementById("vaultFormFileInput");
      if (inp) inp.click();
    } else if (act === "pick-form-files") {
      const inp = document.getElementById("vaultFormFileInput");
      if (inp) inp.click();
    } else if (act === "remove-pending-att") {
      _removeVaultPendingUpload(btn.dataset.pendingId || "");
    } else if (act === "edit-att") {
      _VAULT_EDITING_ATT_ID = btn.dataset.attId || null;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    } else if (act === "cancel-edit-att") {
      _VAULT_EDITING_ATT_ID = null;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    } else if (act === "save-att-meta") {
      saveVaultAttachmentMeta(btn.dataset.attId || "");
    } else if (act === "download-att") {
      downloadVaultAttachment(btn.dataset.dlUrl || "", btn.dataset.filename || "attachment");
    } else if (act === "delete-att") {
      deleteVaultAttachment(btn.dataset.attId || "", btn.dataset.attLabel || btn.dataset.filename || "");
    } else if (act === "delete-rec") {
      deleteVaultRec(btn.dataset.recordId || "");
    }
  });
  host.addEventListener("change", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element) || !host.contains(t)) return;
    if (t.id === "vFormKind") {
      _VAULT_FORM_ACTIVE_SLOT = "custom";
      renderVaultFormFields();
    } else if (t.id === "vf_doc_type") {
      _renderVaultFormSlotPills();
    } else if (t.id === "vaultFormFileInput") {
      _enqueueVaultFormFiles(t.files, _VAULT_FORM_ACTIVE_SLOT);
      t.value = "";
    } else if (t.matches("[data-v-pending-slot]")) {
      const pid = t.dataset.vPendingSlot || "";
      const item = _vaultPendingUploads.find(x => x.id === pid);
      if (item) {
        const prevDefault = _vaultSlotLabel(item.slot);
        item.slot = t.value || "custom";
        if (!item.label || item.label === prevDefault) {
          item.label = _vaultSlotLabel(item.slot);
          const lblInp = host.querySelector(`[data-v-pending-label="${CSS.escape ? CSS.escape(pid) : pid}"]`);
          if (lblInp) lblInp.value = item.label;
        }
      }
    } else if (t.matches("[data-v-pending-tier]")) {
      const pid = t.dataset.vPendingTier || "";
      const item = _vaultPendingUploads.find(x => x.id === pid);
      if (item) item.access_tier = t.value || "approval_required";
    } else if (t.id === "vaultDiscCommonDirs") {
      if (_VAULT_DISCOVERY_STATE) {
        _VAULT_DISCOVERY_STATE.includeCommonDirs = Boolean(t.checked);
      }
    } else if (t.matches("[data-v-disc-slot]")) {
      const tok = t.dataset.vDiscSlot || "";
      if (_VAULT_DISCOVERY_STATE && tok) {
        _VAULT_DISCOVERY_STATE.slotOverrides[tok] = t.value || "custom";
      }
    } else if (t.matches('input[type="file"][data-v-upload-rec]')) {
      uploadVaultAtt(t.dataset.vUploadRec || "", t);
    } else if (t.matches('input[type="file"][data-v-replace-att]')) {
      replaceVaultAttachment(
        t.dataset.vReplaceRec || "",
        t.dataset.vReplaceAtt || "",
        t.dataset.vReplaceSlot || "custom",
        t.dataset.vReplaceLabel || "",
        t,
        t.dataset.vReplaceTier || "approval_required",
        t.dataset.vReplaceNote || "",
      );
    }
  });
  host.addEventListener("input", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element) || !host.contains(t)) return;
    if (t.matches("[data-v-pending-label]")) {
      const pid = t.dataset.vPendingLabel || "";
      const item = _vaultPendingUploads.find(x => x.id === pid);
      if (item) item.label = t.value;
    } else if (t.id === "vaultDiscQuery") {
      if (_VAULT_DISCOVERY_STATE) _VAULT_DISCOVERY_STATE.query = t.value;
    }
  });
  host.addEventListener("dragover", (ev) => {
    const dz = ev.target instanceof Element ? ev.target.closest("#vaultFormDropzone") : null;
    if (!dz) return;
    ev.preventDefault();
    dz.classList.add("is-dragover");
  });
  host.addEventListener("dragleave", (ev) => {
    const dz = ev.target instanceof Element ? ev.target.closest("#vaultFormDropzone") : null;
    if (!dz) return;
    dz.classList.remove("is-dragover");
  });
  host.addEventListener("drop", (ev) => {
    const dz = ev.target instanceof Element ? ev.target.closest("#vaultFormDropzone") : null;
    if (!dz) return;
    ev.preventDefault();
    dz.classList.remove("is-dragover");
    const files = ev.dataTransfer && ev.dataTransfer.files;
    if (files && files.length) _enqueueVaultFormFiles(files, _VAULT_FORM_ACTIVE_SLOT);
  });
  host.addEventListener("keydown", (ev) => {
    const t = ev.target;
    if (!(t instanceof Element) || !host.contains(t)) return;
    if (t.id === "vaultPw" && ev.key === "Enter") {
      ev.preventDefault();
      vaultAuth(t.dataset.authMode || "unlock");
    } else if (t.id === "vaultDiscQuery" && ev.key === "Enter") {
      ev.preventDefault();
      runVaultDocDiscovery();
    } else if ((ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") && t.closest(".vault-dropzone")) {
      ev.preventDefault();
      const inp = document.getElementById("vaultFormFileInput");
      if (inp && typeof inp.click === "function") inp.click();
    }
  });
  if (typeof document !== "undefined" && !document.documentElement.dataset.vaultPasteBound) {
    document.documentElement.dataset.vaultPasteBound = "1";
    document.addEventListener("paste", (ev) => {
      if (STATE.tab !== "vault" || !STATE.vault?.unlocked || !document.getElementById("vaultFormCard")) return;
      const cd = ev.clipboardData;
      if (!cd) return;
      const pastedFiles = [];
      if (cd.items && cd.items.length) {
        for (const it of Array.from(cd.items)) {
          if (it.kind === "file") {
            const f = it.getAsFile();
            if (f) pastedFiles.push(f);
          }
        }
      } else if (cd.files && cd.files.length) {
        for (const f of Array.from(cd.files)) pastedFiles.push(f);
      }
      if (pastedFiles.length) {
        ev.preventDefault();
        _enqueueVaultFormFiles(pastedFiles, _VAULT_FORM_ACTIVE_SLOT);
        showToast(`已从剪贴板添加 ${pastedFiles.length} 个证件文件`);
      }
    });
  }
}

function _maskVaultText(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  if (s.includes("*")) return s;
  if (s.includes("@")) {
    const [local, domain] = s.split("@", 2);
    const lMask = local.length <= 2 ? `${local.slice(0, 1)}***` : `${local.slice(0, 2)}***`;
    return `${lMask}@${domain}`;
  }
  const core = s
    .replace(/[)\]}）］】》」』。,，;；:：!！?？、\-—·\s]+$/g, "")
    .replace(/^[(\[{（［【《「『\s]+/g, "");
  if (!core) return "***";
  const chars = Array.from(core);
  if (chars.length <= 1) return "***";
  if (chars.length === 2) return `${chars[0]}***`;
  const tail = chars[chars.length - 1];
  if (chars.length <= 4) return `${chars[0]}***${tail}`;
  const head = chars.slice(0, 2).join("").replace(/[(\[{（［【《「『]+$/g, "") || chars[0];
  return `${head}***${tail}`;
}

function _maskVaultBirthDate(raw) {
  const s = String(raw || "").trim();
  if (!s || s.includes("*")) return s;
  const m = s.match(/^(\d{4})([-/.年])\d{1,2}([-/.月])\d{1,2}(日?)$/);
  if (m) return `${m[1]}${m[2]}**${m[3]}**${m[4] || ""}`;
  return _maskVaultText(s);
}

function _localizeVaultError(rawMsg, fallback = "操作失败，请重试") {
  const s = String(rawMsg || "").trim();
  if (!s) return fallback;
  if (/invalid vault passphrase|tampered ciphertext|wrong passphrase|authentication tag/i.test(s)) {
    return "主口令不正确，请重试";
  }
  if (/dns resolution failed|fail-closed|failed to resolve|name or service not known|getaddrinfo|connection refused|timed out|timeout|network/i.test(s)) {
    return "连接目标接口失败，已按安全策略拦截";
  }
  if (/vault is locked|must unlock|not unlocked/i.test(s)) {
    return "资料库已锁定，请先解锁后再操作";
  }
  if (/owner session|invalid owner token|unauthorized/i.test(s)) {
    return "当前窗口未授权，请先输入主口令解锁";
  }
  if (/not found/i.test(s)) {
    return "未找到对应记录或请求，可能已过期";
  }
  if (/passphrase.*(?:required|empty)/i.test(s)) {
    return "请输入主口令";
  }
  return s;
}

const _VAULT_AUDIT_ACTION_LABELS = {
  init: "初始化资料库",
  set: "保存资料",
  put: "保存资料",
  create: "新增资料",
  update: "更新资料",
  save: "保存资料",
  get: "读取资料",
  read: "读取资料",
  vault_read: "读取资料",
  delete: "删除资料",
  attach: "上传加密原件",
  update_att: "更新原件信息",
  delete_att: "擦除加密原件",
  download_att: "查看加密原件",
  attachment_read: "查看加密原件",
  sync_tiers: "同步脱敏索引",
  autofill_read: "自动填表读取",
  agent_read_t1: "AI 读取基础档案",
  approved_extract_t2: "放行敏感字段",
  approved_extract_blind: "放行自动代填",
  request_scoped_fields: "申请敏感字段",
  request_scoped_file: "申请证件原件",
  request_blind_grant: "申请自动代填",
  request_blind_exec: "申请命令注入",
  request_blind_copy: "申请安全复制",
  request_blind_http: "申请代理请求",
  request_created: "发起授权请求",
  request_approved: "已批准授权请求",
  request_approved_scoped_fields: "已放行敏感字段",
  request_approved_scoped_file: "已放行证件原件",
  request_approved_blind_grant: "已放行自动代填",
  request_approved_blind_exec: "已放行命令注入",
  request_approved_blind_copy: "已放行安全复制",
  request_approved_blind_http: "已放行代理请求",
  request_denied: "已拒绝授权请求",
  request_expired: "授权请求已过期",
  blind_settings: "更新代填方式",
  tier_policy: "调整字段权限",
  record_tier: "调整字段权限",
  record_auto_blind: "切换免问直用",
  record_always_confirm: "切换每次确认",
  record_allowed_hosts: "更新绑定网站",
  nl_pref_strict_touch_id: "切为严格确认",
  nl_pref_require_confirm: "改为使用前确认",
  nl_pref_direct_on_bound: "开启绑定站免问",
  blind_http: "API 代理调用",
  http_proxy: "API 代理调用",
  http_proxy_attachment_upload: "证件代理上传",
  blind_http_blocked: "拦截代理请求",
  blind_copy: "安全剪贴板复制",
  vault_copy: "安全剪贴板复制",
  vault_copy_att: "证件图安全复制",
  copy_concealed: "安全剪贴板复制",
  run_inject: "注入环境变量",
  run_denied: "拦截命令执行",
  blind_grant_redeem: "完成自动填表",
  blind_grant_redeemed: "完成自动填表",
  blind_grant_pulled: "插件领取填表票据",
  blind_grant_filled: "页面自动填表完成",
  blind_grant_origin_mismatch: "拦截跨站填表",
  autofill_grant_enqueued: "下发自动填表",
  grant_redeemed: "完成自动填表",
  extension_pair: "浏览器插件配对",
  api_key_captured: "安全存入 API Key",
  api_key_rotated: "轮换更新 API Key",
  api_key_intake_config: "调整 API Key 关联窗口",
};

const _VAULT_AUDIT_KIND_LABELS = {
  person_profile: "个人资料",
  company_profile: "企业资料",
  identity_doc: "证件档案",
  payment_card: "银行卡 / 支付卡",
  login: "网站登录",
  api_key: "API 密钥",
  bank_account: "银行账户",
  address: "常用地址",
  note: "加密备忘",
};

const _VAULT_AUDIT_MODE_LABELS = {
  scoped_fields: "敏感字段读取",
  scoped_file: "证件图片临时授权",
  blind_grant: "浏览器自动代填",
  blind_exec: "命令环境变量注入",
  blind_copy: "安全剪贴板复制",
  blind_http: "受限 API 代理请求",
};

function _formatAuditFieldList(rawList) {
  const keys = String(rawList || "")
    .replace(/^\[|\]$/g, "")
    .split(",")
    .map(x => x.replace(/['"\s]/g, "").trim())
    .filter(Boolean);
  if (!keys.length) return "";
  return keys.map(k => _VAULT_FIELD_LABELS[k] || k).join("、");
}

function _formatAuditBytes(n) {
  const bytes = Number(n || 0);
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function _localizeVaultAuditAction(action) {
  const key = String(action || "").trim().toLowerCase();
  return _VAULT_AUDIT_ACTION_LABELS[key] || action || "操作记录";
}

function _localizeVaultAuditActor(actor) {
  const key = String(actor || "").trim().toLowerCase();
  if (!key || key === "owner" || key === "workbench_owner") return "本机主人";
  if (key === "workbench_preview") return "工作台预览";
  if (key === "agent") return "AI 助手";
  if (key === "browser_extension" || key === "extension") return "浏览器扩展";
  if (key === "system") return "系统";
  return actor;
}

function _localizeVaultAuditDetail(detail) {
  const s = String(detail || "").trim();
  if (!s) return "";
  let m = s.match(/^Built autofill bundle for (\S+) \(masked=(True|False).*?\)$/i);
  if (m) {
    const subj = _formatVaultSubjectLabel(m[1]);
    const modeTxt = m[2].toLowerCase() === "true" ? "脱敏" : "明文";
    return `读取「${subj}」填表视图（${modeTxt}）`;
  }
  if (/^Initialized AES-256-GCM vault$/i.test(s)) {
    return "已初始化本地加密资料库";
  }
  m = s.match(/^Decrypted attachment (.+)$/i);
  if (m) return `查看加密原件「${m[1]}」`;
  m = s.match(/^Decrypted (.+)$/i);
  if (m) return `读取加密记录「${m[1]}」`;
  m = s.match(/^Saved (\S+) \[([^\]]+)\] \(([^)]+)\)(?: v(\d+))?$/i);
  if (m) {
    const kLbl = _VAULT_AUDIT_KIND_LABELS[m[1].toLowerCase()] || "资料";
    const subj = _formatVaultSubjectLabel(m[2]);
    const verTxt = m[4] ? ` · 第 ${m[4]} 版` : "";
    return `保存${kLbl}「${m[3]}」（${subj}${verTxt}）`;
  }
  m = s.match(/^Synced tier projections \((\d+) records?,\s*T1=(\d+),\s*T2=(\d+),\s*T3=(\d+)\)$/i);
  if (m) {
    return `已同步 ${m[1]} 条资料的脱敏索引（直接用 ${m[2]} · 需确认 ${m[3]} · 隐私加密 ${m[4]}）`;
  }
  m = s.match(/^Attached encrypted file (.+?) \((\d+) bytes?\)$/i);
  if (m) {
    const sz = _formatAuditBytes(m[2]);
    return `上传加密原件「${m[1]}」${sz ? `（${sz}）` : ""}`;
  }
  m = s.match(/^Requested (\S+) status=(\S+) fields=(\[[^\]]*\]) target=(\S+) purpose=(.*)$/i);
  if (m) {
    const modeLbl = _VAULT_AUDIT_MODE_LABELS[m[1].toLowerCase()] || m[1];
    const fieldsLbl = _formatAuditFieldList(m[3]);
    const target = m[4] && m[4] !== "-" ? ` · 目标 ${m[4]}` : "";
    const purpose = (m[5] || "").trim();
    const statusMap = {
      pending: "待确认",
      awaiting_chat_confirmation: "待对话确认",
      approved: "已放行",
      denied: "已拒绝",
    };
    const stLbl = statusMap[m[2].toLowerCase()] || m[2];
    return `申请${modeLbl}${fieldsLbl ? `（${fieldsLbl}）` : ""} · ${stLbl}${target}${purpose ? ` · ${purpose}` : ""}`;
  }
  m = s.match(/^Approved \S+ \((\S+)\) fields=(\[[^\]]*\]) origin=(\S+)$/i);
  if (m) {
    const modeLbl = _VAULT_AUDIT_MODE_LABELS[m[1].toLowerCase()] || m[1];
    const fieldsLbl = _formatAuditFieldList(m[2]);
    const orig = m[3] && m[3] !== "-" ? ` · 网站 ${m[3]}` : "";
    return `已放行${modeLbl}${fieldsLbl ? `（${fieldsLbl}）` : ""}${orig}`;
  }
  m = s.match(/^Denied \S+ \((\S+)\) from (.+)$/i);
  if (m) {
    const modeLbl = _VAULT_AUDIT_MODE_LABELS[m[1].toLowerCase()] || m[1];
    return `已拒绝 ${m[2]} 的${modeLbl}申请`;
  }
  m = s.match(/^Deleted (.+)$/i);
  if (m) return `已删除记录「${m[1]}」`;
  m = s.match(/^Set global field `([^`]+)` -> (\S+)$/i);
  if (m) {
    const fLbl = _VAULT_FIELD_LABELS[m[1]] || m[1];
    const tLbl = m[2] === "agent_readable" ? "可直接用" : "需确认";
    return `调整字段「${fLbl}」权限为${tLbl}`;
  }
  if (/^Updated blind_settings\b/i.test(s)) return "已更新自动代填策略设置";
  if (/^Switched to touch_id\b/i.test(s)) return "切换为 Touch ID 严格锁";
  if (/^Disabled auto_blind\b/i.test(s)) return "关闭了免问直用";
  return s
    .replace(/^Denied\b/i, "已拒绝")
    .replace(/^Approved\b/i, "已批准")
    .replace(/^Created\b/i, "已创建")
    .replace(/^Updated\b/i, "已更新");
}

function _isVaultNoisyPreviewAudit(a) {
  if (!a || typeof a !== "object") return false;
  const act = String(a.action || "").trim().toLowerCase();
  const actor = String(a.actor || "").trim().toLowerCase();
  const detail = String(a.detail || "").trim();
  if (actor === "workbench_preview") return true;
  if (act === "autofill_read" && (actor === "workbench_owner" || actor === "owner" || /^Built autofill bundle/i.test(detail))) {
    return true;
  }
  if (act === "agent_read_t1" && (actor === "workbench_owner" || actor === "workbench_preview")) {
    return true;
  }
  return false;
}

function _parseVaultSubjectInput(rawInput) {
  const s = String(rawInput || "").trim();
  if (!s || s === "本人" || s.toLowerCase() === "self") return "self";
  let m = s.match(/^公司\s*[·:：]\s*(.+)$/);
  if (m && m[1].trim()) return `company:${m[1].trim()}`;
  m = s.match(/^合伙人\s*[·:：]\s*(.+)$/);
  if (m && m[1].trim()) return `partner:${m[1].trim()}`;
  m = s.match(/^家人\s*[·:：]\s*(.+)$/);
  if (m && m[1].trim()) return `family:${m[1].trim()}`;
  return s;
}

function _maskDirectPreviewVal(val) {
  if (val === null || val === undefined) return "";
  if (typeof val === "string") return _maskVaultText(val);
  if (Array.isArray(val)) {
    return val.map(item => {
      if (typeof item === "string") return _maskVaultText(item);
      if (item && typeof item === "object") {
        const lbl = item.label ? `[${item.label}] ` : "";
        const main = item.full_address || item.address || item.number || item.account_number || item.email || item.phone || "";
        return main ? `${lbl}${_maskVaultText(main)}` : `${lbl}***`;
      }
      return _maskVaultText(String(item));
    }).join(" · ");
  }
  if (typeof val === "object") {
    return Object.entries(val).map(([k, v]) => `${k}: ${_maskVaultText(v)}`).join(" · ");
  }
  return _maskVaultText(String(val));
}

function _formatDirectPreviewVal(val) {
  if (val === null || val === undefined) return "";
  if (typeof val === "string") return val;
  if (Array.isArray(val)) {
    return val.map(item => {
      if (typeof item === "string") return item;
      if (item && typeof item === "object") {
        const lbl = item.label ? `[${item.label}] ` : "";
        const main = item.full_address || item.address || item.number || item.account_number || JSON.stringify(item);
        const post = item.postal_code ? ` (${item.postal_code})` : "";
        return `${lbl}${main}${post}`;
      }
      return String(item);
    }).join(" · ");
  }
  if (typeof val === "object") {
    return Object.entries(val).map(([k, v]) => `${k}: ${v}`).join(" · ");
  }
  return String(val);
}

const _VAULT_FIELD_LABELS = {
  full_name: "姓名",
  legal_name_en: "英文名",
  nickname: "常用称呼",
  role_relation: "身份关系",
  birth_date: "出生日期",
  gender: "性别",
  nationality: "国籍",
  phones: "电话",
  emails: "邮箱",
  addresses: "地址",
  full_address: "详细地址",
  country: "国家",
  province: "省 / 州",
  city: "城市",
  postal_code: "邮编",
  address: "证件地址",
  doc_type: "证件类型",
  holder_name: "持证人姓名",
  holder_name_en: "持证人英文名",
  doc_number: "证件号",
  issue_date: "签发日期",
  expiry_date: "有效期至",
  issuing_authority: "签发机关",
  bank_accounts: "银行账户",
  company_name: "企业全称",
  company_name_en: "英文企业名",
  unified_social_credit_code: "信用代码",
  company_type: "企业类型",
  legal_representative: "法定代表人",
  registered_capital: "注册资本",
  established_date: "成立日期",
  valid_until: "营业期限",
  registered_address: "注册地址",
  operating_address: "办公地址",
  registration_authority: "登记机关",
  tax_id: "税号",
  business_scope: "经营范围",
  custom_fields: "扩展信息",
  notes: "备注",
  cardholder_name: "持卡人",
  card_number: "卡号",
  expiry_month: "有效期（月）",
  expiry_year: "有效期（年）",
  cvv: "安全码",
  brand: "卡组织",
  billing_address: "账单地址",
  service_name: "服务名",
  login_url: "登录网址",
  username: "登录账号",
  password: "登录密码",
  totp_secret: "双重验证密钥",
  value: "凭据值",
};

const _VAULT_KIND_LABELS = {
  person_profile: "个人资料",
  identity_doc: "证件",
  company_entity: "企业档案",
  business_license: "营业执照",
  payment_card: "银行卡",
  credential: "网站账号",
  api_key: "API Key",
  address: "地址",
  note: "备注",
};

function _formatVaultSubjectLabel(subjId) {
  const s = String(subjId || "").trim();
  if (!s || s === "self") return "本人";
  if (s.startsWith("company:")) return `公司 · ${s.slice("company:".length).trim()}`;
  if (s.startsWith("partner:")) return `合伙人 · ${s.slice("partner:".length).trim()}`;
  if (s.startsWith("family:")) return `家人 · ${s.slice("family:".length).trim()}`;
  return s;
}

function _hasVaultOwnerSession(v) {
  return Boolean(v && v.unlocked && (v.owner_session_valid || _VAULT_OWNER_TOKEN));
}

function _needsVaultOwnerReauth(v) {
  return Boolean(v && v.initialized && v.unlocked && v.owner_session_valid === false && !_VAULT_OWNER_TOKEN);
}

function _renderPendingRequestsCard(v) {
  const reqs = v.pending_requests || [];
  if (!reqs.length) return "";
  const isNative = typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
  const hasOwnerSession = _hasVaultOwnerSession(v);
  const cards = reqs.map(req => {
    const isBlind = req.mode === "blind_grant" || req.mode === "blind_exec" || req.mode === "blind_copy" || req.mode === "blind_http";
    const attSummaries = Array.isArray(req.attachment_summaries) ? req.attachment_summaries : [];
    const isScopedFile = req.mode === "scoped_file";
    const hasAtts = attSummaries.length > 0;
    const modeLabel = isScopedFile
      ? "证件受控交付"
      : (req.mode === "blind_http"
        ? (hasAtts ? "证件上传代理" : "API 代理")
        : (req.mode === "blind_exec"
          ? "命令注入"
          : (req.mode === "blind_copy"
            ? (hasAtts ? "证件安全剪贴板" : "安全剪贴板")
            : (isBlind ? "自动填表" : "敏感信息确认"))));
    const modeCls = isBlind ? "accent" : "amber";
    const blindEyeBadge = isBlind
      ? `<span class="chip vault-blind-chip" title="盲填保护：明文永不给 AI" aria-label="盲填模式">${_vaultEyeSlashIconSvg(12)}</span>`
      : "";
    const labelsMap = req.requested_field_labels || {};
    const fieldsHtml = (req.requested_fields || []).length
      ? `<div class="vault-req-fields">${(req.requested_fields || []).map(fk => {
          const disp = labelsMap[fk] || _VAULT_FIELD_LABELS[fk] || fk;
          return `<label class="vault-req-field-pill">
            <input type="checkbox" class="vreq-field-cb" data-req-id="${esc(req.id)}" value="${esc(fk)}" checked />
            <span>${esc(disp)}</span>
            ${isBlind ? `<span class="vault-req-eye-hint" title="盲填 · 明文不给 AI">${_vaultEyeSlashIconSvg(11)}</span>` : ""}
          </label>`;
        }).join("")}</div>`
      : "";
    const attTtlSec = Math.round(Number(req.file_ttl_seconds || req.ttl_seconds || 90));
    const attsHtml = hasAtts
      ? `<div class="vault-req-att-list">${attSummaries.map(att => {
          const slotTxt = att.slot_label || _vaultSlotLabel(att.slot);
          const szTxt = _formatAuditBytes(att.byte_size);
          const recTxt = att.record_title ? ` · ${att.record_title}` : "";
          const cbHtml = isScopedFile
            ? `<input type="checkbox" class="vreq-att-cb" data-req-id="${esc(req.id)}" value="${esc(att.attachment_id)}" checked />`
            : "";
          return `<label class="vault-req-att-row">
            ${cbHtml}
            <span class="chip accent">${esc(slotTxt)}</span>
            <span class="vault-req-att-name">${esc(att.label || att.filename)}</span>
            <span class="vault-req-att-meta mono">${esc(att.filename)}${szTxt ? ` · ${esc(szTxt)}` : ""}${esc(recTxt)}</span>
          </label>`;
        }).join("")}
        <div class="vault-req-att-policy">
          ${isScopedFile ? `<span class="chip amber">${esc(String(attTtlSec))} 秒后自动擦除</span>` : ""}
          ${req.watermark ? `<span class="chip ok">含动态水印${req.watermark_text ? `：${esc(req.watermark_text)}` : ""}</span>` : ""}
        </div></div>`
      : "";
    const cmdHtml = req.mode === "blind_exec" && (req.command || []).length
      ? `<div class="vault-req-code mono">${esc((req.command || []).join(" "))}</div>`
      : (req.mode === "blind_http" && req.http_url
        ? `<div class="vault-req-code mono">${esc((req.http_method || "GET") + " " + req.http_url)}</div>`
        : (req.mode === "blind_copy"
          ? `<div class="vault-req-note">写入防采集剪贴板（${esc(String(req.copy_ttl_seconds || 30))} 秒自动清空）</div>`
          : ""));
    const originHost = _formatVaultOriginHost(req.target_origin || (req.mode === "blind_http" ? req.http_url : ""));
    const originHtml = originHost
      ? `<span class="chip mono vault-origin-chip" title="${esc(req.target_origin || req.http_url || originHost)}">${esc(originHost)}</span>`
      : "";
    const canTrustOrigin = Boolean(req.target_origin && (req.mode === "blind_grant" || (req.mode === "blind_http" && !hasAtts)));
    const trustOriginHtml = canTrustOrigin
      ? `<label class="vault-req-trust">
          <input id="vreqTrust_${esc(req.id)}" type="checkbox" />
          <span>以后永远信任该网站</span>
          ${originHost ? `<span class="vault-req-trust-host mono" title="${esc(req.target_origin)}">${esc(originHost)}</span>` : ""}
        </label>`
      : "";
    const busyMode = _VAULT_BUSY_REQ[req.id] || "";
    const isBusy = Boolean(busyMode);
    const unlockInline = !v.unlocked
      ? `<span style="font-size:11.5px;color:var(--muted);">请先在上方解锁后确认</span>`
      : (!hasOwnerSession
        ? `${isNative && _VAULT_NATIVE_CAPS.hasKeychainPassphrase
            ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="touch-id-unlock" ${isBusy ? "disabled" : ""}>Touch ID 解锁</button>`
            : ""
          }<input id="vreqPw_${esc(req.id)}" type="password" style="height:28px;width:168px;font-size:12px;" placeholder="输入主口令以确认" ${isBusy ? "disabled" : ""} />`
        : "");
    return `<div class="vault-card-item">
      <div class="vault-req-head">
        <strong class="vault-req-agent">${esc(req.agent_name || "agent")}</strong>
        <span class="chip ${modeCls}">${esc(modeLabel)}</span>
        ${blindEyeBadge}
        ${originHtml}
      </div>
      <div class="vault-req-purpose">${esc(req.purpose)}</div>
      ${fieldsHtml}
      ${attsHtml}
      ${cmdHtml}
      <div class="vault-req-foot">
        ${trustOriginHtml}
        <div class="vault-req-acts">
          ${unlockInline}
          <button type="button" class="md-btn md-btn--danger md-btn--compact" data-v-action="decide-request" data-req-id="${esc(req.id)}" data-approve="0" ${isBusy ? "disabled" : ""}>${busyMode === "deny" ? "处理中…" : "拒绝"}</button>
          <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-v-action="decide-request" data-req-id="${esc(req.id)}" data-approve="1" ${isBusy ? "disabled" : ""}>${busyMode === "approve" ? "处理中…" : "确认放行"}</button>
        </div>
      </div>
    </div>`;
  }).join("");

  return `
    <div class="sec-head">
      <span class="sec-title">待确认请求（${reqs.length}）</span>
    </div>
    <div class="vault-card vault-card--warn">${cards}</div>
  `;
}

function _renderApiKeyProposalsBanner(v) {
  const props = Array.isArray(v.api_key_proposals) ? v.api_key_proposals : [];
  if (!props.length) return "";
  const hasOwnerSession = _hasVaultOwnerSession(v);
  const corrLabels = {
    chromium_source_url: "浏览器源网址",
    active_tab: "当前标签页关联",
    prefix_window_fallback: "前缀与窗口推断",
    prefix_fallback: "前缀推断",
  };
  const nowVal = Date.now();
  const rows = props.map(p => {
    const pid = String(p.proposal_id || "");
    const busyMode = _VAULT_BUSY_API_KEY_PROP[pid] || "";
    const isBusy = Boolean(busyMode);
    const isRotation = p.conflict_mode === "rotation_available" && Boolean(p.existing_record_id);
    const badgeHtml = isRotation
      ? `<span class="chip amber">可轮换更新</span>`
      : `<span class="chip accent">新 API Key · T3 仅盲用</span>`;
    const corrTxt = corrLabels[p.correlation_source] || p.correlation_source || "来源推断";
    const remSec = Math.max(1, Math.round((Number(p.expires_at_ms || 0) - nowVal) / 1000));
    const hostsArr = Array.isArray(p.allowed_hosts) ? p.allowed_hosts : [];
    const hostsStr = hostsArr.join(", ");
    const defaultLbl = isRotation
      ? (p.existing_record_label || p.suggested_label || `${p.service_name || "API"} Key`)
      : (p.suggested_label || `${p.service_name || "API"} Key`);
    const editFieldsHtml = hasOwnerSession
      ? `<div class="v-form-grid" style="margin-top:8px;">
          <div class="v-field">
            <label class="v-field-lbl" for="vapLbl_${esc(pid)}">密钥名称</label>
            <input id="vapLbl_${esc(pid)}" type="text" value="${esc(defaultLbl)}" placeholder="例如：OpenAI API Key" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="v-field">
            <label class="v-field-lbl" for="vapHosts_${esc(pid)}">允许盲用域名（逗号分隔）</label>
            <input id="vapHosts_${esc(pid)}" type="text" value="${esc(hostsStr)}" placeholder="https://api.example.com" ${isBusy ? "disabled" : ""} />
          </div>
        </div>`
      : `<div style="margin-top:6px;font-size:12px;color:var(--muted);">
          ${hostsStr ? `允许域名：<code>${esc(hostsStr)}</code> · ` : ""}请先在上方解锁资料库，即可一键按 T3 仅盲用加密保存。
        </div>`;
    const rotateHint = isRotation
      ? `<div style="margin-top:5px;font-size:12px;color:var(--amber, #d97706);">
          检测到同服务已有密钥「${esc(p.existing_record_label || p.existing_record_id)}」，可直接原地覆盖轮换，或另存为新密钥。
        </div>`
      : "";
    const actionBtnsHtml = hasOwnerSession
      ? (isRotation
        ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="confirm-api-key-proposal" data-proposal-id="${esc(pid)}" data-confirm-action="create_new" ${isBusy ? "disabled" : ""}>${busyMode === "create_new" ? "保存中…" : "另存为新密钥"}</button>
           <button type="button" class="md-btn md-btn--filled md-btn--compact" data-v-action="confirm-api-key-proposal" data-proposal-id="${esc(pid)}" data-confirm-action="rotate" data-target-record-id="${esc(p.existing_record_id || "")}" ${isBusy ? "disabled" : ""}>${busyMode === "rotate" ? "轮换中…" : `覆盖更新「${esc(p.existing_record_label || "已有密钥")}」`}</button>`
        : `<button type="button" class="md-btn md-btn--filled md-btn--compact" data-v-action="confirm-api-key-proposal" data-proposal-id="${esc(pid)}" data-confirm-action="create_new" ${isBusy ? "disabled" : ""}>${busyMode === "create_new" ? "加密存入中…" : "加密存入 Vault"}</button>`)
      : "";
    return `<div class="vault-card-item" data-api-key-proposal-id="${esc(pid)}">
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
        ${badgeHtml}
        <strong style="font-size:13px;">${esc(p.service_name || p.suggested_label || "API Key")}</strong>
        <code class="chip mono">${esc(p.masked_preview || "••••")}</code>
        ${p.source_origin ? `<span class="chip mono">${esc(p.source_origin)}</span>` : ""}
        <span style="margin-left:auto;font-size:11px;color:var(--muted);">${esc(corrTxt)} · 约 ${esc(String(remSec))} 秒后自动清除</span>
      </div>
      ${rotateHint}
      ${editFieldsHtml}
      <div style="margin-top:10px;display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap;">
        <button type="button" class="md-btn md-btn--danger md-btn--compact" data-v-action="dismiss-api-key-proposal" data-proposal-id="${esc(pid)}" ${isBusy ? "disabled" : ""}>${busyMode === "dismiss" ? "清除中…" : "忽略"}</button>
        ${actionBtnsHtml}
      </div>
    </div>`;
  }).join("");
  return `
    <div class="sec-head" id="vaultApiKeyProposalsHead">
      <span class="sec-title">待存入的 API Key（${props.length}）</span>
      <span style="font-size:11.5px;color:var(--muted);">仅暂存内存，不落盘不进记忆库，超时或忽略立即擦除</span>
    </div>
    <div class="vault-card vault-card--accent" id="vaultApiKeyProposalsCard">${rows}</div>
  `;
}

function _renderExtensionPairingBanner(v) {
  const ep = v.extension_pairing || {};
  const pending = ep.pending || [];
  if (!pending.length) return "";
  const isNative = typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
  const hasOwnerSession = _hasVaultOwnerSession(v);
  const needPw = Boolean(v.initialized && !hasOwnerSession);
  const crossWindowHint = Boolean(v.initialized && v.unlocked && !hasOwnerSession)
    ? `<div style="margin-top:4px;font-size:11.5px;color:var(--muted);">如已在 Raw Memory 桌面端解锁，可切回桌面端直接点确认，或在此输入主口令确认。</div>`
    : "";
  const rows = pending.map(p => {
    const unlockInline = (v.initialized && !v.unlocked)
      ? `<span style="font-size:11.5px;color:var(--muted);">请先在上方解锁后确认</span>`
      : (needPw
        ? `${isNative && _VAULT_NATIVE_CAPS.hasKeychainPassphrase
            ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="touch-id-unlock">Touch ID 解锁</button>`
            : ""
          }<input id="vpairPw_${esc(p.pair_id)}" type="password" style="height:28px;width:168px;font-size:12px;" placeholder="输入主口令以绑定" />`
        : "");
    return `<div class="vault-card-item">
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
        <span class="chip accent">浏览器自动填表</span>
        <strong style="font-size:13px;">${esc(p.label || "Read for Agent")}</strong>
      </div>
      <div style="margin-top:5px;font-size:12.5px;color:var(--muted);">
        确认后仅允许此插件自动填表，其他浏览器插件将被拦截。
      </div>
      ${crossWindowHint}
      <div style="margin-top:10px;display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap;">
        ${unlockInline}
        <button type="button" class="md-btn md-btn--danger md-btn--compact" data-v-action="approve-pairing" data-pair-id="${esc(p.pair_id)}" data-approve="0">拒绝</button>
        <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-v-action="approve-pairing" data-pair-id="${esc(p.pair_id)}" data-approve="1">确认授权自动填表</button>
      </div>
    </div>`;
  }).join("");
  return `
    <div class="sec-head">
      <span class="sec-title">浏览器插件配对请求（${pending.length}）</span>
    </div>
    <div class="vault-card vault-card--accent">${rows}</div>
  `;
}

function _renderVaultModeAndPairingCard(v) {
  const bs = v.blind_settings || {};
  const mode = bs.blind_approval_mode || "natural_language";
  const isStrict = mode === "touch_id";
  const ep = v.extension_pairing || {};
  const extStatusHtml = ep.paired
    ? `<span class="chip ok">✓ 已绑定</span>
       <button type="button" class="md-btn md-btn--danger md-btn--compact" data-v-action="revoke-pairing">解除</button>`
    : `<span class="chip">未绑定</span>`;
  const trustedHosts = Array.isArray(bs.trusted_hosts) ? bs.trusted_hosts.filter(Boolean) : [];
  const trustedHostsRowHtml = trustedHosts.length
    ? `<div class="row" style="align-items:flex-start;padding-top:11px;padding-bottom:11px;gap:12px;">
        <div class="row-who">
          <div class="row-title" style="font-size:13px;">已信任网站（${trustedHosts.length}）</div>
          <div class="row-sub wrap" style="margin-top:2px;">已永久信任的盲用网站，点击 × 可随时撤销</div>
          <div class="vault-trusted-hosts-list">
            ${trustedHosts.map(h => {
              const hostDisp = _formatVaultOriginHost(h);
              return `<span class="chip mono vault-trusted-host-chip" title="${esc(h)}">
                <span class="vault-trusted-host-txt">${esc(hostDisp)}</span>
                <button type="button" class="vault-trusted-host-rm" data-v-action="remove-trusted-host" data-host="${esc(h)}" title="撤销信任 ${esc(hostDisp)}" aria-label="撤销信任 ${esc(hostDisp)}">×</button>
              </span>`;
            }).join("")}
          </div>
        </div>
      </div>`
    : "";
  return `
    <div class="vault-card">
      <div class="row" style="align-items:center;padding-top:11px;padding-bottom:11px;gap:12px;">
        <div class="row-who">
          <div class="row-title" style="font-size:13px;">Agent 使用方式</div>
          <div class="row-sub wrap" style="margin-top:2px;">
            ${isStrict
              ? "每次使用密码、卡号或 API Key 都需桌面确认"
              : "对话提到且已绑定官网时自动代填（明文不暴露给 AI），陌生新网站才确认"}
          </div>
        </div>
        <div class="row-right" style="gap:6px;flex:none;">
          <div class="md-seg" role="tablist" aria-label="Agent 使用方式">
            <button type="button" class="md-seg-btn ${!isStrict ? "on" : ""}" data-v-action="set-blind-mode" data-mode="natural_language">自然语言优先</button>
            <button type="button" class="md-seg-btn ${isStrict ? "on" : ""}" data-v-action="set-blind-mode" data-mode="touch_id">Touch ID 严格锁</button>
          </div>
        </div>
      </div>
      <div class="row" style="align-items:center;padding-top:11px;padding-bottom:11px;gap:12px;">
        <div class="row-who">
          <div class="row-title" style="font-size:13px;">浏览器自动填表</div>
          <div class="row-sub wrap" style="margin-top:2px;">
            ${ep.paired ? "已绑定 Read for Agent。关联侧边栏需在扩展设置中另行开启。" : "在桌面配套版 Read for Agent 的「设置 → Vault 自动填表」中选择「绑定自动填表」。"}
          </div>
        </div>
        <div class="row-right" style="gap:6px;flex:none;">${extStatusHtml}</div>
      </div>
      ${trustedHostsRowHtml}
    </div>
  `;
}

function _renderVaultTierLegendHtml() {
  return `
    <div class="vault-tier-legend" role="note" aria-label="资料安全分级说明">
      <span style="display:inline-flex;align-items:center;gap:6px;">
        <span class="v-tier-btn is-direct" style="width:20px;height:20px;pointer-events:none;" aria-hidden="true">${_vaultLockIconSvg(true, 11)}</span>
        <span><strong>T1 基础资料</strong>：AI 可直接读取</span>
      </span>
      <span style="display:inline-flex;align-items:center;gap:6px;">
        <span class="v-tier-btn is-confirm" style="width:20px;height:20px;pointer-events:none;" aria-hidden="true">${_vaultLockIconSvg(false, 11)}</span>
        <span><strong>T2 敏感信息</strong>：需本机确认</span>
      </span>
      <span style="display:inline-flex;align-items:center;gap:6px;">
        <span class="v-tier-btn is-secret" style="width:20px;height:20px;pointer-events:none;" aria-hidden="true">${_vaultLockIconSvg(false, 11)}</span>
        <span><strong>T3 高密凭据</strong>：仅盲填不外泄</span>
      </span>
    </div>
  `;
}

function _renderLockedDirectPreview(v) {
  const byRec = (v.agent_readable && v.agent_readable.by_record) || [];
  if (!byRec.length) return "";
  const masked = STATE.vaultMasked !== false;
  const groupsMap = new Map();
  let totalCount = 0;
  for (const rec of byRec) {
    const rawSubj = String(rec.subject_id || "self").trim() || "self";
    const subjLabel = _formatVaultSubjectLabel(rawSubj);
    const entries = Object.entries(rec.fields || {});
    if (!entries.length) continue;
    if (!groupsMap.has(rawSubj)) {
      groupsMap.set(rawSubj, { subjectId: rawSubj, label: subjLabel, rows: [], seenKeys: new Set() });
    }
    const grp = groupsMap.get(rawSubj);
    for (const [fk, val] of entries) {
      const lbl = _VAULT_FIELD_LABELS[fk] || fk;
      const rawFmt = _formatDirectPreviewVal(val).trim();
      const dedupeVal = fk === "birth_date"
        ? (_maskVaultBirthDate(rawFmt) || rawFmt)
        : rawFmt;
      const dedupeKey = `${fk}::${dedupeVal}`;
      if (dedupeVal && grp.seenKeys.has(dedupeKey)) continue;
      if (dedupeVal) grp.seenKeys.add(dedupeKey);
      const displayVal = masked
        ? (fk === "birth_date" ? _maskVaultBirthDate(val) : _maskDirectPreviewVal(val))
        : _formatDirectPreviewVal(val);
      const btn = _vaultToggleBtnHtml({
        directUse: true,
        isSecret: false,
        title: "T1 基础资料（AI 可直接读取）· 点击改为 T2 需本机确认",
        action: "set-record-field-tier",
        attrs: `data-record-id="${esc(rec.record_id)}" data-field-key="${esc(fk)}" data-tier="approval_required" data-label="${esc(lbl)}"`,
      });
      grp.rows.push(`<div class="row" style="min-height:42px;">
        <div style="width:110px;flex:none;"><span class="chip">${esc(lbl)}</span></div>
        <div class="row-who" style="font-size:12.5px;">
          <div style="color:var(--fg);overflow-wrap:anywhere;word-break:normal;">${esc(displayVal)}</div>
        </div>
        <div class="row-right">${btn}</div>
      </div>`);
      totalCount += 1;
    }
  }
  if (!totalCount) return "";
  const groups = Array.from(groupsMap.values()).sort((a, b) => {
    if (a.subjectId === "self" && b.subjectId !== "self") return -1;
    if (b.subjectId === "self" && a.subjectId !== "self") return 1;
    return 0;
  });
  return `
    <div class="sec-head">
      <span class="sec-title">Agent 可直接读取（${totalCount}）</span>
      <span style="font-size:11.5px;color:var(--muted);">按主体分组 · 已脱敏，解锁后可查看明文</span>
    </div>
    ${_renderVaultTierLegendHtml()}
    ${groups.map(g => `
      <section class="vault-card vault-locked-group">
        <div class="vault-locked-group-head">
          <span>${esc(g.label)}</span>
          <span class="chip">${fmtNum(g.rows.length)} 项</span>
        </div>
        ${g.rows.join("")}
      </section>
    `).join("")}
  `;
}

function _renderVaultDiscoveryCard() {
  if (!_VAULT_DISCOVERY_STATE || !STATE.vault?.unlocked) return "";
  const ds = _VAULT_DISCOVERY_STATE;
  const allSlots = Object.values(_vaultSlotsMap());
  const sourceLabels = {
    ai_chat: "AI 对话",
    clipboard: "剪贴板",
    dir_scan: "本地目录",
    browser: "浏览器",
    voice: "语音",
    "notes.obsidian": "笔记",
    "notes.manual": "笔记",
  };
  const confLabels = { high: ["高置信", "ok"], medium: ["中置信", "amber"], low: ["低置信", ""] };

  let bodyHtml = "";
  if (ds.loading) {
    bodyHtml = `<div class="empty">正在从本地历史中检索并校验候选证件照…</div>`;
  } else if (ds.error) {
    bodyHtml = `<div class="empty" style="color:var(--md-sys-color-error);">${esc(ds.error)}</div>`;
  } else if (!ds.candidates || !ds.candidates.length) {
    bodyHtml = `<div class="empty">未在本地历史中发现匹配的证件照或营业执照，可勾选「同时扫描下载/桌面/文稿目录」或换个关键词重试。</div>`;
  } else {
    bodyHtml = ds.candidates.map(c => {
      const tok = String(c.candidate_token || "");
      const chosenSlot = (tok && ds.slotOverrides[tok]) || c.suggested_slot || "custom";
      const slotLbl = _vaultSlotLabel(chosenSlot);
      const kb = Math.max(1, Math.round(Number(c.byte_size || 0) / 1024));
      const dims = (c.width && c.height) ? `${c.width}×${c.height}` : (c.mime_type === "application/pdf" ? "PDF" : "");
      const [confTxt, confCls] = Object.prototype.hasOwnProperty.call(confLabels, c.confidence)
        ? confLabels[c.confidence]
        : ["候选", ""];
      const srcHtml = (c.sources || []).map(s => {
        const sLbl = Object.prototype.hasOwnProperty.call(sourceLabels, s) ? sourceLabels[s] : s;
        return `<span class="chip">${esc(sLbl)}</span>`;
      }).join("");
      const isImported = Boolean(c.already_in_vault || (tok && ds.importedTokens[tok]));
      const isBusy = Boolean(tok && ds.importingTokens[tok]);

      const rightControls = isImported
        ? `<span class="chip ok">已在 Vault</span>`
        : `<div class="vault-disc-controls">
            <select class="vault-disc-slot-sel" data-v-disc-slot="${esc(tok)}" aria-label="图片类型" ${isBusy ? "disabled" : ""}>
              ${allSlots.map(s => `<option value="${esc(s.slot)}" ${s.slot === chosenSlot ? "selected" : ""}>${esc(s.label_zh)}</option>`).join("")}
            </select>
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-v-action="import-discovered-doc" data-candidate-token="${esc(tok)}" ${isBusy ? "disabled" : ""}>${isBusy ? "导入中…" : "一键加密导入"}</button>
          </div>`;

      return `<div class="row vault-disc-row" data-disc-cand-id="${esc(c.candidate_id || "")}">
        <div class="row-who" style="min-width:0;">
          <div class="vault-disc-title-line">
            <span class="chip accent">${esc(slotLbl)}</span>
            <span class="chip ${confCls}">${esc(confTxt)}</span>
            <strong class="vault-disc-fname" title="${esc(c.path || c.filename || "")}">${esc(c.filename || "")}</strong>
          </div>
          <div class="vault-disc-meta">
            <span>${esc(dims ? `${dims} · ${kb}KB` : `${kb}KB`)}</span>
            ${srcHtml}
          </div>
        </div>
        <div class="row-right" style="flex:none;">${rightControls}</div>
      </div>`;
    }).join("");
  }

  return `
    <section class="vault-card vault-disc-card" id="vaultDiscoveryCard">
      <div class="vault-disc-head">
        <div>
          <strong style="font-size:13.5px;">从本地历史发现证件照</strong>
          <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">仅返回经格式与尺寸校验的候选文件，需由你确认后才加密导入资料库</div>
        </div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="close-discover-docs">关闭</button>
      </div>
      <div class="vault-disc-toolbar">
        <input id="vaultDiscQuery" type="text" value="${esc(ds.query || "")}" placeholder="可选过滤词（如：身份证 / 营业执照 / 护照）" />
        <label class="vault-disc-cb">
          <input id="vaultDiscCommonDirs" type="checkbox" ${ds.includeCommonDirs ? "checked" : ""} />
          <span>同时扫描下载/桌面/文稿</span>
        </label>
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-v-action="run-discover-docs" ${ds.loading ? "disabled" : ""}>${ds.loading ? "扫描中…" : "重新扫描"}</button>
      </div>
      <div class="vault-disc-list">${bodyHtml}</div>
    </section>
  `;
}

function renderVault() {
  const el = document.getElementById("tab-vault");
  if (!el) return;
  _bindVaultEvents(el);
  const v = STATE.vault;
  if (!v) { el.innerHTML = `<div class="empty md-surface-card">加载资料库中…</div>`; return; }

  const pendingHtml = _renderPendingRequestsCard(v);
  const apiKeyProposalsHtml = _renderApiKeyProposalsBanner(v);
  const pairingBannerHtml = _renderExtensionPairingBanner(v);

  const needsReauth = _needsVaultOwnerReauth(v);
  if (!v.initialized || !v.unlocked || needsReauth) {
    _revokeAllVaultObjectUrls();
    const mode = v.initialized ? "unlock" : "init";
    const isNative = typeof hasNativeActionBridge === "function" && hasNativeActionBridge();
    const canTouchID = v.initialized && isNative && _VAULT_NATIVE_CAPS.hasKeychainPassphrase;
    const confirmKeychain = v.initialized && isNative && _VAULT_NATIVE_CAPS.needsKeychainConfirmation;
    const authTitle = !v.initialized
      ? "初始化加密资料库"
      : (needsReauth ? "重新验证本窗口主人身份" : "解锁资料库");
    const authSub = !v.initialized
      ? "设置本地主口令，用于加密存储账号、证件与支付信息"
      : (needsReauth
        ? (canTouchID
          ? "资料库已在其他窗口解锁；请在本窗口输入主口令或使用 Touch ID 验证后再查看附件与资料"
          : "资料库已在其他窗口解锁；请在本窗口输入主口令验证后再查看附件与资料")
        : (canTouchID ? "输入主口令或使用 Touch ID 查看与管理全部敏感资料" : "输入主口令查看与管理全部敏感资料"));
    const authBtnLabel = !v.initialized ? "初始化" : (needsReauth ? "验证" : "解锁");

    el.innerHTML = `
      <div class="tl-head">
        <div>
          <h1 class="tl-title">加密资料库</h1>
          <div class="tl-sub">本地加密存储，密码与卡号永不发给 AI</div>
        </div>
      </div>
      <section class="vault-card vault-auth-card">
        <div class="vault-auth-head">
          <div class="vault-auth-ic" aria-hidden="true">${channelIconSvg("vault")}</div>
          <div class="vault-auth-copy">
            <div class="row-title vault-auth-title">${authTitle}</div>
            <div class="row-sub vault-auth-sub">${authSub}</div>
          </div>
        </div>
        ${canTouchID ? `
          <button type="button" class="md-btn md-btn--filled vault-auth-touchid" data-v-action="touch-id-unlock">
            ${_vaultTouchIdIconSvg(15)}
            <span>${needsReauth ? "使用 Touch ID 验证" : "使用 Touch ID 解锁"}</span>
          </button>
          <div class="vault-auth-or" aria-hidden="true">或输入主口令</div>
        ` : ""}
        <div class="vault-auth-row">
          <input id="vaultPw" type="password" data-auth-mode="${esc(mode)}" style="flex:1;" placeholder="${canTouchID ? "输入 Vault 主口令" : (v.initialized ? "输入主口令" : "设置主口令")}" />
          <button type="button" class="md-btn ${canTouchID ? "md-btn--outlined" : "md-btn--filled"}" data-v-action="vault-auth" data-mode="${esc(mode)}">${authBtnLabel}</button>
        </div>
        <div class="vault-auth-foot">
          ${isNative && _canSaveVaultShortcut() ? `
            <label class="vault-auth-kc">
              <input id="vaultSaveKeychainCb" type="checkbox" />
              <span>为 Touch ID 保存口令（可能需系统授权）</span>
            </label>
          ` : `<span></span>`}
          <span class="vault-auth-enc-badge mono">AES-256-GCM · 仅存本机</span>
        </div>
        ${confirmKeychain ? `
          <details class="vault-auth-reconnect">
            <summary>使用钥匙串里已保存的口令</summary>
            <p class="row-sub">macOS 可能会询问登录密码。你可以取消，改用上方的资料库主口令解锁。</p>
            <label class="vault-auth-kc">
              <input id="vaultRememberShortcut" type="checkbox" />
              <span>以后在此版本中显示 Touch ID 快捷解锁</span>
            </label>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="confirm-keychain">验证并解锁</button>
          </details>
        ` : ""}
        <div id="vaultAuthErr" class="vault-auth-err" role="alert"></div>
      </section>
      ${apiKeyProposalsHtml}
      ${pairingBannerHtml}
      ${pendingHtml}
      ${_renderLockedDirectPreview(v)}
    `;
    return;
  }

  const subjects = v.subjects || [];
  const subjOpts = Array.from(new Set(["self", ...subjects.map(s => s.subject_id)]));
  if (!subjOpts.includes(STATE.vaultSubject)) STATE.vaultSubject = subjOpts[0];
  const recs = v.records || [];
  const showForm = Boolean(STATE.showVaultForm || (recs.length === 0 && !_VAULT_AUDIT_ROWS));

  const SAFE_PREVIEW_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/heif", "application/pdf"]);
  const IMAGE_THUMB_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/heif"]);
  const SECRET_KINDS = new Set(["payment_card", "credential", "api_key"]);
  const ATTACHMENT_KINDS = new Set(["identity_doc", "business_license", "company_entity", "person_profile"]);
  const allSlotEntries = Object.values(_vaultSlotsMap());

  const recRows = recs.map(r => {
    const attsList = Array.isArray(r.attachments) ? r.attachments : [];
    const atts = attsList.length
      ? `<div class="vault-att-grid">${attsList.map(a => {
          const attId = a.attachment_id || a.id;
          const dlUrl = `/api/vault/attachment/${encodeURIComponent(attId)}`;
          const previewUrl = `${dlUrl}?preview=1`;
          const mime = String(a.mime_type || "").split(";")[0].trim().toLowerCase();
          const kb = Math.max(1, Math.round(Number(a.byte_size || 0) / 1024));
          const dims = (a.width && a.height) ? `${a.width}×${a.height}` : "";
          const slotKey = String(a.slot || "custom");
          const slotLbl = a.slot_label || _vaultSlotLabel(slotKey);
          const attLbl = a.label || slotLbl || a.filename;
          const isImg = IMAGE_THUMB_MIMES.has(mime);
          const canPrev = SAFE_PREVIEW_MIMES.has(mime);
          const isBlindAtt = a.access_tier === "blind_only";
          const cachedObjUrl = _vaultThumbCache.get(attId) || "";

          const thumbInner = isImg
            ? `<img class="vault-att-thumb-img" data-v-thumb-id="${esc(attId)}" data-v-thumb-url="${esc(previewUrl)}" ${cachedObjUrl ? `src="${esc(cachedObjUrl)}"` : ""} alt="${esc(attLbl)}" />`
            : `<div class="vault-att-pdf-badge">${mime === "application/pdf" ? "PDF" : "原件"}</div>`;

          const thumbWrap = canPrev
            ? `<button type="button" class="vault-att-thumb" data-v-action="preview-att" data-att-id="${esc(attId)}" data-preview-url="${esc(previewUrl)}" data-filename="${esc(a.filename)}" data-mime="${esc(mime)}" data-dl-url="${esc(dlUrl)}" data-slot-label="${esc(slotLbl)}" data-att-label="${esc(attLbl)}" data-dims="${esc(dims)}" title="点击放大查看 ${esc(attLbl)}">${thumbInner}</button>`
            : `<button type="button" class="vault-att-thumb" data-v-action="download-att" data-dl-url="${esc(dlUrl)}" data-filename="${esc(a.filename)}" title="点击下载 ${esc(attLbl)}">${thumbInner}</button>`;

          const isEditingThis = _VAULT_EDITING_ATT_ID === attId;
          const editFormHtml = isEditingThis
            ? `<div class="vault-att-edit-form">
                <select id="vAttSlot_${esc(attId)}" aria-label="图片类型">
                  ${allSlotEntries.map(s => `<option value="${esc(s.slot)}" ${s.slot === slotKey ? "selected" : ""}>${esc(s.label_zh)}</option>`).join("")}
                </select>
                <input id="vAttLabel_${esc(attId)}" type="text" value="${esc(attLbl)}" placeholder="自定义名称" />
                <select id="vAttTier_${esc(attId)}" aria-label="访问分级">
                  <option value="approval_required" ${!isBlindAtt ? "selected" : ""}>T2 需确认放行</option>
                  <option value="blind_only" ${isBlindAtt ? "selected" : ""}>T3 仅盲用代理</option>
                </select>
                <div class="vault-att-edit-btns">
                  <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="cancel-edit-att">取消</button>
                  <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-v-action="save-att-meta" data-att-id="${esc(attId)}">保存标注</button>
                </div>
              </div>`
            : "";

          return `<div class="vault-att-card" data-att-card-id="${esc(attId)}">
            ${thumbWrap}
            <div class="vault-att-meta">
              <div class="vault-att-badges">
                <span class="chip accent">${esc(slotLbl)}</span>
                <span class="chip ${isBlindAtt ? "bad" : "amber"}">${isBlindAtt ? "仅盲用" : "需确认"}</span>
              </div>
              <div class="vault-att-title" title="${esc(a.filename)}">${esc(attLbl)}</div>
              <div class="vault-att-sub">${esc(dims ? `${dims} · ${kb}KB` : `${kb}KB`)} · ${esc(a.filename)}</div>
              <div class="vault-att-actions">
                <button type="button" class="md-btn md-btn--text md-btn--compact" data-v-action="download-att" data-dl-url="${esc(dlUrl)}" data-filename="${esc(a.filename)}">下载</button>
                <button type="button" class="md-btn md-btn--text md-btn--compact" data-v-action="edit-att" data-att-id="${esc(attId)}">标注</button>
                <label class="md-btn md-btn--text md-btn--compact vault-file-btn">替换<input type="file" accept="${esc(_VAULT_ACCEPT_FILES)}" style="display:none;" data-v-replace-att="${esc(attId)}" data-v-replace-rec="${esc(r.id)}" data-v-replace-slot="${esc(slotKey)}" data-v-replace-label="${esc(attLbl)}" data-v-replace-tier="${esc(a.access_tier || "approval_required")}" data-v-replace-note="${esc(a.note || "")}" /></label>
                <button type="button" class="md-btn md-btn--text md-btn--compact vault-att-del-btn" data-v-action="delete-att" data-att-id="${esc(attId)}" data-att-label="${esc(attLbl)}" data-filename="${esc(a.filename)}">移除</button>
              </div>
              ${editFormHtml}
            </div>
          </div>`;
        }).join("")}</div>`
      : "";

    const isSecretRec = SECRET_KINDS.has(r.kind);
    const showAttControls = Boolean(attsList.length > 0 || ATTACHMENT_KINDS.has(r.kind));
    const kindLabel = _VAULT_KIND_LABELS[r.kind] || r.kind;
    const subjChip = r.subject_id && r.subject_id !== "self"
      ? `<span class="chip">${esc(_formatVaultSubjectLabel(r.subject_id))}</span>`
      : "";
    const hostBadges = (r.allowed_hosts || []).map(h => {
      const shortHost = String(h).replace(/^https?:\/\//, "");
      return `<span class="chip mono accent" style="margin-top:4px;">${esc(shortHost)}</span>`;
    }).join("");
    const statusChip = isSecretRec
      ? (r.auto_blind
          ? `<span class="chip ok" style="margin-top:4px;">免问直用</span>`
          : (r.always_confirm ? `<span class="chip amber" style="margin-top:4px;">每次先问</span>` : ""))
      : "";
    const catalogChips = isSecretRec
      ? `${statusChip}${hostBadges}`
      : (r.field_catalog || []).map(fc => {
          const direct = fc.tier === "agent_readable";
          const nextTier = direct ? "approval_required" : "agent_readable";
          const color = direct ? "var(--green, #16a34a)" : "var(--amber, #d97706)";
          const tip = direct ? `${fc.field_label}：可直接用 · 点击改为需确认` : `${fc.field_label}：需确认 · 点击允许直接用`;
          return `<button type="button" class="chip ${direct ? "ok" : "amber"}" title="${esc(tip)}" style="cursor:pointer;display:inline-flex;align-items:center;gap:4px;margin:2px 4px 2px 0;" data-v-action="set-record-field-tier" data-record-id="${esc(r.id)}" data-field-key="${esc(fc.field_key)}" data-tier="${esc(nextTier)}" data-label="${esc(fc.field_label)}"><span style="display:inline-flex;color:${color};">${_vaultLockIconSvg(direct, 11)}</span><span>${esc(fc.field_label)}</span></button>`;
        }).join("");

    const secretRecToggle = isSecretRec
      ? _vaultToggleBtnHtml({
          directUse: Boolean(r.auto_blind),
          isSecret: true,
          title: r.auto_blind ? "免问直用 · 点击恢复默认" : "点击设为已绑定官网免问直用",
          action: "toggle-auto-blind",
          attrs: `data-record-id="${esc(r.id)}" data-enabled="${!r.auto_blind ? "1" : "0"}" data-label="${esc(r.label)}"`,
        })
      : "";

    return `<div class="row" style="align-items:flex-start;padding-top:11px;padding-bottom:11px;">
      <div class="row-ic accent">${channelIconSvg("vault")}</div>
      <div class="row-who">
        <div class="row-title">${esc(r.label)} <span class="chip">${esc(kindLabel)}</span> ${subjChip}</div>
        ${catalogChips ? `<div style="margin-top:5px;display:flex;flex-wrap:wrap;align-items:center;gap:4px;">${catalogChips}</div>` : ""}
        ${atts ? `<div class="row-sub wrap" style="margin-top:5px;">${atts}</div>` : ""}
      </div>
      <div class="row-right" style="gap:6px;">
        ${secretRecToggle}
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="edit-rec" data-record-id="${esc(r.id)}">编辑</button>
        ${showAttControls ? `<label class="md-btn md-btn--outlined md-btn--compact vault-file-btn">+ 原件<input type="file" multiple accept="${esc(_VAULT_ACCEPT_FILES)}" style="display:none;" data-v-upload-rec="${esc(r.id)}" /></label>` : ""}
        <button type="button" class="md-btn md-btn--danger md-btn--compact vault-act-sep" data-v-action="delete-rec" data-record-id="${esc(r.id)}">删除</button>
      </div>
    </div>`;
  }).join("");

  let auditHtml = "";
  if (_VAULT_AUDIT_ROWS) {
    const allAudit = _VAULT_AUDIT_ROWS;
    const noisyCount = allAudit.filter(_isVaultNoisyPreviewAudit).length;
    const visibleAudit = _VAULT_AUDIT_SHOW_PREVIEW
      ? allAudit
      : allAudit.filter(a => !_isVaultNoisyPreviewAudit(a));
    const shownCount = visibleAudit.length;
    auditHtml = `<div class="sec-head" style="margin-top:14px;">
         <span class="sec-title">使用记录（${shownCount}）</span>
         <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
           ${noisyCount > 0 ? `<button type="button" class="md-btn md-btn--text md-btn--compact" data-v-action="toggle-audit-preview">${_VAULT_AUDIT_SHOW_PREVIEW ? "隐藏界面预览记录" : `含界面预览记录 (+${noisyCount})`}</button>` : ""}
           <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="close-audit">收起</button>
         </div>
       </div>
       <div class="vault-card">${visibleAudit.map(a => {
         const actLbl = _localizeVaultAuditAction(a.action);
         const detailLbl = _localizeVaultAuditDetail(a.detail);
         const actorLbl = _localizeVaultAuditActor(a.actor);
         const tsShort = typeof fmtTimeShort === "function" ? fmtTimeShort(a.created_at) : new Date(a.created_at).toLocaleString();
         const tsFull = a.created_at ? new Date(a.created_at).toLocaleString() : "";
         return `<div class="row" style="min-height:38px;">
         <div style="width:136px;flex:none;"><span class="chip" title="${esc(a.action || "")}">${esc(actLbl)}</span></div>
         <div class="row-who" style="font-size:12px;">${esc(detailLbl)} <span style="color:var(--muted);">· ${esc(actorLbl)}</span></div>
         <div class="row-right tnum" style="font-size:11px;color:var(--muted);" title="${esc(tsFull)}">${esc(tsShort)}</div>
       </div>`;
       }).join("") || `<div class="empty">${noisyCount > 0 ? "暂无关键使用记录（可点击上方查看界面预览记录）" : "暂无记录"}</div>`}</div>`;
  }

  const legendHtml = `<span style="display:inline-flex;align-items:center;gap:10px;font-size:11.5px;color:var(--muted);margin-right:6px;">
    <span style="display:inline-flex;align-items:center;gap:4px;"><span style="display:inline-flex;color:var(--green, #16a34a);">${_vaultLockIconSvg(true, 12)}</span>直接用</span>
    <span style="display:inline-flex;align-items:center;gap:4px;"><span style="display:inline-flex;color:var(--amber, #d97706);">${_vaultLockIconSvg(false, 12)}</span>需确认</span>
    <span style="display:inline-flex;align-items:center;gap:4px;"><span style="display:inline-flex;color:var(--md-sys-color-error, var(--red));">${_vaultLockIconSvg(false, 12)}</span>隐私加密</span>
  </span>`;

  const editingRec = _VAULT_EDITING_REC;
  const formKindVal = editingRec ? editingRec.kind : "person_profile";
  const formLabelVal = editingRec ? (editingRec.label || "") : "";
  const formSubjRaw = editingRec ? (editingRec.subject_id || "self") : (STATE.vaultSubject || "self");
  const formSubjDisplay = _formatVaultSubjectLabel(formSubjRaw);

  const formHtml = showForm ? `
    <section class="vault-card vault-form-card" id="vaultFormCard">
      <div class="v-form-head">
        <strong style="font-size:13.5px;">${editingRec ? `编辑资料 · ${esc(editingRec.label || "")}` : "添加资料"}</strong>
        <select id="vFormKind" class="pill-sel" aria-label="资料类型" ${editingRec ? "disabled" : ""}>
          <option value="person_profile" ${formKindVal === "person_profile" ? "selected" : ""}>个人资料</option>
          <option value="credential" ${formKindVal === "credential" ? "selected" : ""}>网站账号密码</option>
          <option value="payment_card" ${formKindVal === "payment_card" ? "selected" : ""}>银行卡 / 信用卡</option>
          <option value="api_key" ${formKindVal === "api_key" ? "selected" : ""}>API Key</option>
          <option value="identity_doc" ${formKindVal === "identity_doc" ? "selected" : ""}>身份证 / 护照</option>
          <option value="company_entity" ${formKindVal === "company_entity" ? "selected" : ""}>企业档案</option>
          <option value="business_license" ${formKindVal === "business_license" ? "selected" : ""}>营业执照</option>
        </select>
      </div>
      <div class="v-form-grid">
        <div class="v-field">
          <label class="v-field-lbl" for="vLabel">资料名称</label>
          <input id="vLabel" type="text" value="${esc(formLabelVal)}" placeholder="例如：本人档案 / GitHub 账号 / 招商卡" />
        </div>
        <div class="v-field">
          <label class="v-field-lbl" for="vSubj">归属主体</label>
          <input id="vSubj" type="text" value="${esc(formSubjDisplay)}" placeholder="默认本人，也可填「公司 · 名称」或「合伙人 · 名称」" />
        </div>
      </div>
      <div id="vFormFields" class="v-form-fields"></div>
      <div class="v-form-foot">
        ${recs.length > 0 ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="toggle-form">取消</button>` : ""}
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-v-action="save-form">保存</button>
      </div>
    </section>` : "";

  el.innerHTML = `
    <div class="tl-head">
      <div>
        <h1 class="tl-title">加密资料库</h1>
        <div class="tl-sub">本地加密存储，密码与卡号永不发给 AI</div>
      </div>
      <div class="tl-head-actions">
        <button type="button" class="md-btn ${showForm ? "md-btn--tonal" : "md-btn--filled"} md-btn--compact" data-v-action="toggle-form">${showForm ? "收起" : "+ 添加"}</button>
        <button type="button" class="md-btn ${_VAULT_DISCOVERY_STATE ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-v-action="discover-docs">从历史发现证件照</button>
        <button type="button" class="md-btn ${_VAULT_AUDIT_ROWS ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-v-action="load-audit">使用记录</button>
        <button type="button" class="md-btn md-btn--danger md-btn--compact vault-act-sep" data-v-action="vault-lock">锁定</button>
      </div>
    </div>

    ${_renderVaultDiscoveryCard()}
    ${apiKeyProposalsHtml}
    ${formHtml}
    ${pairingBannerHtml}
    ${pendingHtml}
    ${_renderVaultModeAndPairingCard(v)}

    ${recs.length > 0 ? `
    <div class="sec-head">
      <div class="md-seg" role="tablist" aria-label="资料归属主体">
        ${subjOpts.map(s => `<button type="button" class="md-seg-btn ${s === STATE.vaultSubject ? "on" : ""}" data-action="select-vault-subject" data-subject="${esc(s)}">${esc(_formatVaultSubjectLabel(s))}</button>`).join("")}
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        ${legendHtml}
        <label class="md-switch-wrap">
          <span>显示明文</span>
          <button type="button" class="md-switch ${!STATE.vaultMasked ? "on" : ""}" role="switch" aria-checked="${!STATE.vaultMasked}" data-v-action="toggle-masked"></button>
        </label>
      </div>
    </div>

    <div class="vault-card" id="autofillView">
      <div class="empty">加载中…</div>
    </div>

    <div class="sec-head">
      <span class="sec-title">已保存记录（${recs.length}）</span>
    </div>
    <div class="vault-card">
      ${recRows}
    </div>` : ""}
    ${auditHtml}
  `;
  if (showForm) renderVaultFormFields(editingRec);
  _hydrateVaultThumbnails();
}

function _applyVaultThumbToDom(attId, objUrl) {
  if (typeof document === "undefined" || !attId || !objUrl) return;
  for (const img of document.querySelectorAll(".vault-att-thumb-img[data-v-thumb-id]")) {
    if (img.dataset.vThumbId === attId && img.isConnected) {
      if (img.getAttribute("src") !== objUrl) img.setAttribute("src", objUrl);
      delete img.dataset.vThumbLoading;
    }
  }
}

function _pumpVaultThumbQueue() {
  if (typeof fetch !== "function") {
    _vaultThumbQueue.length = 0;
    _vaultThumbQueuedOrActive.clear();
    return;
  }
  while (_vaultThumbInFlight < _VAULT_THUMB_MAX_CONCURRENT && _vaultThumbQueue.length > 0) {
    const job = _vaultThumbQueue.shift();
    if (!job) continue;
    if (job.epoch !== _vaultUrlEpoch || !STATE.vault?.unlocked || _needsVaultOwnerReauth(STATE.vault)) {
      _vaultThumbQueuedOrActive.delete(job.attId);
      continue;
    }
    const existing = _vaultThumbCacheGet(job.attId);
    if (existing) {
      _vaultThumbQueuedOrActive.delete(job.attId);
      _applyVaultThumbToDom(job.attId, existing);
      continue;
    }
    _vaultThumbInFlight += 1;
    fetch(job.url, { headers: _vaultOwnerAuthHeaders(), credentials: "same-origin" })
      .then(r => {
        if (!r || !r.ok || typeof r.blob !== "function") return null;
        return r.blob();
      })
      .then(blob => {
        if (!blob || job.epoch !== _vaultUrlEpoch || !STATE.vault?.unlocked || _needsVaultOwnerReauth(STATE.vault)) return;
        const objUrl = _createTrackedObjectUrl(blob);
        if (!objUrl) return;
        _vaultThumbCacheSet(job.attId, objUrl);
        _applyVaultThumbToDom(job.attId, objUrl);
      })
      .catch(() => {
        // Ignore preview fetch failures gracefully
      })
      .finally(() => {
        if (job.epoch === _vaultUrlEpoch) {
          _vaultThumbInFlight = Math.max(0, _vaultThumbInFlight - 1);
          _vaultThumbQueuedOrActive.delete(job.attId);
          _pumpVaultThumbQueue();
        }
      });
  }
}

function _hydrateVaultThumbnails() {
  if (!STATE.vault?.unlocked || _needsVaultOwnerReauth(STATE.vault) || typeof document === "undefined") return;
  const imgs = Array.from(document.querySelectorAll(".vault-att-thumb-img[data-v-thumb-id]"));
  for (const img of imgs) {
    const attId = img.dataset.vThumbId || "";
    const url = img.dataset.vThumbUrl || "";
    if (!attId || !url) continue;
    const cached = _vaultThumbCacheGet(attId);
    if (cached) {
      if (img.getAttribute("src") !== cached) img.setAttribute("src", cached);
      continue;
    }
    if (typeof fetch !== "function") continue;
    if (img.dataset.vThumbLoading === "1" || _vaultThumbQueuedOrActive.has(attId)) continue;
    img.dataset.vThumbLoading = "1";
    _vaultThumbQueuedOrActive.add(attId);
    _vaultThumbQueue.push({ attId, url, epoch: _vaultUrlEpoch });
  }
  _pumpVaultThumbQueue();
}

function toggleVaultForm() {
  const next = !STATE.showVaultForm;
  STATE.showVaultForm = next;
  _VAULT_EDITING_REC = null;
  _VAULT_FORM_ACTIVE_SLOT = "custom";
  if (!next) _clearVaultPendingUploads();
  if (next) _VAULT_AUDIT_ROWS = null;
  renderVault();
  if (next) {
    const fc = document.getElementById("vaultFormCard");
    if (fc && typeof fc.scrollIntoView === "function") {
      fc.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }
  if (STATE.vault?.unlocked) loadAutofillPreview();
}

function _clearVaultPendingUploads() {
  for (const item of _vaultPendingUploads) {
    if (item && item.previewUrl) _revokeTrackedObjectUrl(item.previewUrl);
  }
  _vaultPendingUploads = [];
}

function _renderVaultFormSlotPills() {
  const host = document.getElementById("vaultFormSlotPills");
  if (!host) return;
  const kind = document.getElementById("vFormKind")?.value || (_VAULT_EDITING_REC && _VAULT_EDITING_REC.kind) || "person_profile";
  const docType = document.getElementById("vf_doc_type")?.value || "";
  const presets = _vaultPresetsForForm(kind, docType);
  if (!presets.some(p => p.slot === _VAULT_FORM_ACTIVE_SLOT)) {
    _VAULT_FORM_ACTIVE_SLOT = presets[0]?.slot || "custom";
  }
  host.innerHTML = presets.map(p => {
    const active = p.slot === _VAULT_FORM_ACTIVE_SLOT;
    return `<button type="button" class="chip vault-slot-pill ${active ? "accent is-active" : ""}" data-v-action="pick-slot" data-slot="${esc(p.slot)}" data-slot-label="${esc(p.label_zh)}">+ ${esc(p.label_zh)}</button>`;
  }).join("");
}

function _highlightActiveSlotPill() {
  const host = document.getElementById("vaultFormSlotPills");
  if (!host) return;
  for (const btn of host.querySelectorAll(".vault-slot-pill")) {
    const isOn = btn.dataset.slot === _VAULT_FORM_ACTIVE_SLOT;
    btn.classList.toggle("accent", isOn);
    btn.classList.toggle("is-active", isOn);
  }
}

function _enqueueVaultFormFiles(fileList, defaultSlot = "custom") {
  if (!fileList || !fileList.length) return;
  const slot = defaultSlot || _VAULT_FORM_ACTIVE_SLOT || "custom";
  for (const file of Array.from(fileList)) {
    if (!file) continue;
    const pid = `vp_${++_vaultPendingSeq}`;
    const mime = String(file.type || "").toLowerCase();
    const previewUrl = mime.startsWith("image/") ? _createTrackedObjectUrl(file) : "";
    _vaultPendingUploads.push({
      id: pid,
      file,
      slot,
      label: _vaultSlotLabel(slot),
      access_tier: "approval_required",
      previewUrl,
    });
  }
  _renderVaultPendingUploads();
}

function _removeVaultPendingUpload(pendingId) {
  const idx = _vaultPendingUploads.findIndex(x => x.id === pendingId);
  if (idx === -1) return;
  const [removed] = _vaultPendingUploads.splice(idx, 1);
  if (removed && removed.previewUrl) _revokeTrackedObjectUrl(removed.previewUrl);
  _renderVaultPendingUploads();
}

function _renderVaultPendingUploads() {
  const box = document.getElementById("vaultFormPendingList");
  if (!box) return;
  if (!_vaultPendingUploads.length) {
    box.innerHTML = "";
    return;
  }
  const allSlots = Object.values(_vaultSlotsMap());
  box.innerHTML = _vaultPendingUploads.map(item => {
    const kb = Math.max(1, Math.round(Number(item.file?.size || 0) / 1024));
    const thumbHtml = item.previewUrl
      ? `<img class="vault-pending-thumb" src="${esc(item.previewUrl)}" alt="${esc(item.label || item.file.name)}" />`
      : `<div class="vault-pending-thumb vault-att-pdf-badge">${String(item.file?.type || "").includes("pdf") ? "PDF" : "图"}</div>`;
    return `<div class="vault-pending-item" data-pending-id="${esc(item.id)}">
      ${thumbHtml}
      <div class="vault-pending-fields">
        <div class="vault-pending-fname">${esc(item.file?.name || "未命名文件")} <span style="color:var(--muted);">· ${kb}KB</span></div>
        <div class="vault-pending-controls">
          <select data-v-pending-slot="${esc(item.id)}" aria-label="图片类型">
            ${allSlots.map(s => `<option value="${esc(s.slot)}" ${s.slot === item.slot ? "selected" : ""}>${esc(s.label_zh)}</option>`).join("")}
          </select>
          <input type="text" data-v-pending-label="${esc(item.id)}" value="${esc(item.label || "")}" placeholder="标注名称" />
          <select data-v-pending-tier="${esc(item.id)}" aria-label="分级">
            <option value="approval_required" ${item.access_tier !== "blind_only" ? "selected" : ""}>T2 需确认</option>
            <option value="blind_only" ${item.access_tier === "blind_only" ? "selected" : ""}>T3 仅盲用</option>
          </select>
        </div>
      </div>
      <button type="button" class="md-btn md-btn--text md-btn--compact" data-v-action="remove-pending-att" data-pending-id="${esc(item.id)}">移除</button>
    </div>`;
  }).join("");
}

async function editVaultRec(recordId) {
  if (!recordId) return;
  try {
    const j = await _vaultFetchJson(`/api/vault/record/${encodeURIComponent(recordId)}`, {
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
    });
    if (!j || !j.record) {
      showToast("读取记录失败：" + _localizeVaultError(j && j.detail, "未返回有效记录"));
      return;
    }
    _VAULT_EDITING_REC = j.record;
    _VAULT_AUDIT_ROWS = null;
    STATE.showVaultForm = true;
    renderVault();
    const fc = document.getElementById("vaultFormCard");
    if (fc && typeof fc.scrollIntoView === "function") {
      fc.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    if (STATE.vault?.unlocked) loadAutofillPreview();
  } catch (err) {
    showToast("读取记录失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
  }
}

function selectVaultSubject(s) {
  STATE.vaultSubject = s;
  renderVault();
  loadAutofillPreview();
}

function _formatVaultLines(arr, keys) {
  if (!Array.isArray(arr)) return "";
  return arr.map((item) => {
    if (typeof item === "string") return item;
    if (!item || typeof item !== "object") return "";
    const parts = keys.map((k) => String(item[k] ?? "").trim());
    while (parts.length && !parts[parts.length - 1]) parts.pop();
    return parts.join("|");
  }).filter(Boolean).join("\n");
}

function renderVaultFormFields(editingRec) {
  const rec = editingRec || _VAULT_EDITING_REC || null;
  const s = (rec && rec.secret && typeof rec.secret === "object") ? rec.secret : {};
  const kind = document.getElementById("vFormKind")?.value || (rec && rec.kind) || "person_profile";
  const box = document.getElementById("vFormFields");
  if (!box) return;
  const hostsStr = Array.isArray(rec && rec.allowed_hosts) ? rec.allowed_hosts.join(", ") : "";
  if (kind === "person_profile") {
    box.innerHTML = `
      <div class="v-form-grid">
        <div class="v-field"><label class="v-field-lbl" for="vf_full_name">姓名（中文）</label><input id="vf_full_name" type="text" placeholder="例如：张三" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_legal_name_en">英文法定名 / 拼音</label><input id="vf_legal_name_en" type="text" placeholder="例如：SAN ZHANG" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_birth_date">出生日期</label><input id="vf_birth_date" type="text" placeholder="YYYY-MM-DD" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_role_relation">身份关系</label><input id="vf_role_relation" type="text" placeholder="本人 / 合伙人 / 家人" /></div>
      </div>
      <div class="v-form-stack">
        <div class="v-field">
          <label class="v-field-lbl" for="vf_phones">电话（每行一条：标签|号码）</label>
          <textarea id="vf_phones" class="v-textarea" rows="2" placeholder="常用|138-0000-0000"></textarea>
        </div>
        <div class="v-field">
          <label class="v-field-lbl" for="vf_emails">邮箱（每行一条：标签|邮箱）</label>
          <textarea id="vf_emails" class="v-textarea" rows="2" placeholder="工作|name@example.com"></textarea>
        </div>
        <div class="v-field">
          <label class="v-field-lbl" for="vf_addresses">住址（每行一条：标签|完整地址|邮编）</label>
          <textarea id="vf_addresses" class="v-textarea" rows="2" placeholder="常用|完整收件地址|邮编"></textarea>
        </div>
      </div>
    `;
  } else if (kind === "identity_doc") {
    box.innerHTML = `
      <div class="v-form-grid">
        <div class="v-field"><label class="v-field-lbl" for="vf_doc_type">证件类型</label><select id="vf_doc_type"><option value="cn_id_card">中国居民身份证</option><option value="passport">护照</option><option value="hk_macau_pass">港澳通行证</option><option value="driver_license">驾照</option><option value="other">其他证件</option></select></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_holder_name">持证人姓名</label><input id="vf_holder_name" type="text" placeholder="证件上的姓名" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_doc_number">证件号码</label><input id="vf_doc_number" type="text" placeholder="默认需确认 · 18 位自动解析生日性别" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_birth_date">出生日期</label><input id="vf_birth_date" type="text" placeholder="身份证可留空自动解析" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_issue_date">签发日期</label><input id="vf_issue_date" type="text" placeholder="YYYY-MM-DD" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_expiry_date">有效期至</label><input id="vf_expiry_date" type="text" placeholder="YYYY-MM-DD 或 长期" /></div>
      </div>
      <div class="v-form-stack">
        <div class="v-field"><label class="v-field-lbl" for="vf_address">证件住址</label><input id="vf_address" type="text" placeholder="如户籍地址（选填）" /></div>
      </div>
    `;
  } else if (kind === "company_entity" || kind === "business_license") {
    box.innerHTML = `
      <div class="v-form-grid">
        <div class="v-field"><label class="v-field-lbl" for="vf_company_name">企业全称</label><input id="vf_company_name" type="text" placeholder="营业执照登记全称" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_credit_code">统一社会信用代码</label><input id="vf_credit_code" type="text" placeholder="默认需确认" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_legal_rep">法定代表人</label><input id="vf_legal_rep" type="text" placeholder="姓名" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_capital">注册资本</label><input id="vf_capital" type="text" placeholder="例如：100 万元" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_established">成立日期</label><input id="vf_established" type="text" placeholder="YYYY-MM-DD" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_valid_until">营业期限</label><input id="vf_valid_until" type="text" placeholder="YYYY-MM-DD 或 长期" /></div>
      </div>
      <div class="v-form-stack">
        <div class="v-field"><label class="v-field-lbl" for="vf_reg_addr">注册地址</label><input id="vf_reg_addr" type="text" placeholder="企业注册地址" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_scope">经营范围（选填）</label><input id="vf_scope" type="text" placeholder="简要填写或留空" /></div>
      </div>
    `;
  } else if (kind === "payment_card") {
    box.innerHTML = `
      <div class="v-form-grid">
        <div class="v-field"><label class="v-field-lbl" for="vf_card_brand">卡组织</label><input id="vf_card_brand" type="text" placeholder="Visa / Mastercard" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_card_holder">持卡人英文名</label><input id="vf_card_holder" type="text" placeholder="例如：SAN ZHANG" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_card_number">卡号</label><input id="vf_card_number" type="password" placeholder="加密保存，明文永不给 AI" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_card_cvv">安全码 CVV</label><input id="vf_card_cvv" type="password" placeholder="3-4 位安全码" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_card_exp_m">有效期（月）</label><input id="vf_card_exp_m" type="text" placeholder="MM，如 08" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_card_exp_y">有效期（年）</label><input id="vf_card_exp_y" type="text" placeholder="YYYY，如 2029" /></div>
      </div>
      <div class="v-form-stack">
        <div class="v-field"><label class="v-field-lbl" for="vf_card_billing">账单地址（选填）</label><input id="vf_card_billing" type="text" placeholder="账单邮寄地址" /></div>
      </div>
    `;
  } else if (kind === "credential") {
    box.innerHTML = `
      <div style="margin-bottom:10px;font-size:11.5px;color:var(--muted);">填写登录网址后将自动绑定该官网，对话提到即可自动代填（明文不暴露给 AI）。</div>
      <div class="v-form-grid">
        <div class="v-field"><label class="v-field-lbl" for="vf_cred_service">网站名称</label><input id="vf_cred_service" type="text" placeholder="例如：GitHub / Vercel" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_cred_url">登录网址</label><input id="vf_cred_url" type="text" placeholder="https://github.com" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_cred_user">账号 / 邮箱</label><input id="vf_cred_user" type="text" placeholder="登录用户名或邮箱" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_cred_pass">密码</label><input id="vf_cred_pass" type="password" placeholder="加密保存" /></div>
      </div>
      <div class="v-form-stack">
        <div class="v-field"><label class="v-field-lbl" for="vf_cred_totp">双重验证密钥 TOTP（选填）</label><input id="vf_cred_totp" type="password" placeholder="选填" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_allowed_hosts">绑定官网域名（选填，逗号分隔）</label><input id="vf_allowed_hosts" type="text" placeholder="例如：https://github.com" /></div>
      </div>
    `;
  } else {
    box.innerHTML = `
      <div class="v-form-stack" style="margin-top:0;">
        <div class="v-field"><label class="v-field-lbl" for="vf_secret_val">API Key / 密钥值</label><input id="vf_secret_val" type="password" placeholder="加密保存，明文永不给 AI" /></div>
        <div class="v-field"><label class="v-field-lbl" for="vf_allowed_hosts">允许访问的 API 域名（选填）</label><input id="vf_allowed_hosts" type="text" placeholder="例如：https://api.example.com" /></div>
      </div>
    `;
  }
  if (rec && rec.kind === kind) {
    const setVal = (id, val) => {
      const inp = document.getElementById(id);
      if (inp && val !== undefined && val !== null) inp.value = String(val);
    };
    if (kind === "person_profile") {
      setVal("vf_full_name", s.full_name || "");
      setVal("vf_legal_name_en", s.legal_name_en || "");
      setVal("vf_birth_date", s.birth_date || "");
      setVal("vf_role_relation", s.role_relation || "");
      setVal("vf_phones", _formatVaultLines(s.phones, ["label", "number"]));
      setVal("vf_emails", _formatVaultLines(s.emails, ["label", "address"]));
      setVal("vf_addresses", _formatVaultLines(s.addresses, ["label", "full_address", "postal_code"]));
    } else if (kind === "identity_doc") {
      setVal("vf_doc_type", s.doc_type || "cn_id_card");
      setVal("vf_holder_name", s.holder_name || "");
      setVal("vf_doc_number", s.doc_number || "");
      setVal("vf_birth_date", s.birth_date || "");
      setVal("vf_issue_date", s.issue_date || "");
      setVal("vf_expiry_date", s.expiry_date || "");
      setVal("vf_address", s.address || "");
    } else if (kind === "company_entity" || kind === "business_license") {
      setVal("vf_company_name", s.company_name || "");
      setVal("vf_credit_code", s.unified_social_credit_code || "");
      setVal("vf_legal_rep", s.legal_representative || "");
      setVal("vf_capital", s.registered_capital || "");
      setVal("vf_established", s.established_date || "");
      setVal("vf_valid_until", s.valid_until || "");
      setVal("vf_reg_addr", s.registered_address || "");
      setVal("vf_scope", s.business_scope || "");
    } else if (kind === "payment_card") {
      setVal("vf_card_brand", s.brand || "");
      setVal("vf_card_holder", s.cardholder_name || "");
      setVal("vf_card_number", s.card_number || "");
      setVal("vf_card_cvv", s.cvv || "");
      setVal("vf_card_exp_m", s.expiry_month || "");
      setVal("vf_card_exp_y", s.expiry_year || "");
      setVal("vf_card_billing", s.billing_address || "");
    } else if (kind === "credential") {
      setVal("vf_cred_service", s.service_name || "");
      setVal("vf_cred_url", s.login_url || "");
      setVal("vf_cred_user", s.username || "");
      setVal("vf_cred_pass", s.password || "");
      setVal("vf_cred_totp", s.totp_secret || "");
      setVal("vf_allowed_hosts", hostsStr);
    } else {
      setVal("vf_secret_val", s.value || "");
      setVal("vf_allowed_hosts", hostsStr);
    }
  }
  const attKinds = new Set(["identity_doc", "business_license", "company_entity", "person_profile"]);
  if (attKinds.has(kind) || (rec && Array.isArray(rec.attachments) && rec.attachments.length > 0)) {
    const uploadWrap = document.createElement("div");
    uploadWrap.className = "vault-upload-section";
    uploadWrap.innerHTML = `
      <div class="vault-upload-head">
        <span class="v-field-lbl" style="margin:0;">证件照片 / 加密原件（可只存照片，文字字段选填）</span>
      </div>
      <div class="vault-slot-pills" id="vaultFormSlotPills"></div>
      <input id="vaultFormFileInput" type="file" multiple accept="${esc(_VAULT_ACCEPT_FILES)}" style="display:none;" />
      <div class="vault-dropzone" id="vaultFormDropzone" data-v-action="pick-form-files" role="button" tabindex="0">
        <div class="vault-dropzone-title">点击选择多张图片、拖拽到此处，或按 ⌘V 粘贴截图</div>
        <div class="vault-dropzone-sub">支持 JPG / PNG / WebP / HEIC / PDF（单张上限 20MB · 本地 AES-256 加密保存）</div>
      </div>
      <div class="vault-pending-list" id="vaultFormPendingList"></div>
    `;
    box.appendChild(uploadWrap);
    _renderVaultFormSlotPills();
    _renderVaultPendingUploads();
  }
}

function parseLines(raw, keys) {
  return String(raw || "").split("\n").map(l => l.trim()).filter(Boolean).map((line, idx) => {
    const parts = line.split("|").map(x => x.trim());
    const obj = { primary: idx === 0 };
    if (parts.length === 1) { obj[keys[0]] = "默认"; obj[keys[1]] = parts[0]; }
    else { keys.forEach((k, i) => { if (parts[i] !== undefined) obj[k] = parts[i]; }); }
    return obj;
  });
}

async function saveVaultForm() {
  const editing = _VAULT_EDITING_REC;
  const kind = editing ? editing.kind : (document.getElementById("vFormKind")?.value || "person_profile");
  const subject_id = _parseVaultSubjectInput(document.getElementById("vSubj")?.value);
  const kindLabel = _VAULT_KIND_LABELS[kind] || kind;
  const label = (document.getElementById("vLabel")?.value || "").trim() || `${_formatVaultSubjectLabel(subject_id)} · ${kindLabel}`;
  let payload = {};
  const g = id => document.getElementById(id)?.value?.trim() || "";
  if (kind === "person_profile") {
    payload = {
      full_name: g("vf_full_name"), legal_name_en: g("vf_legal_name_en"),
      birth_date: g("vf_birth_date"), role_relation: g("vf_role_relation"),
      phones: parseLines(g("vf_phones"), ["label", "number"]),
      emails: parseLines(g("vf_emails"), ["label", "address"]),
      addresses: parseLines(g("vf_addresses"), ["label", "full_address", "postal_code"]),
    };
  } else if (kind === "identity_doc") {
    payload = {
      doc_type: g("vf_doc_type"), holder_name: g("vf_holder_name"), doc_number: g("vf_doc_number"),
      birth_date: g("vf_birth_date"), issue_date: g("vf_issue_date"), expiry_date: g("vf_expiry_date"),
      address: g("vf_address"),
    };
  } else if (kind === "company_entity" || kind === "business_license") {
    payload = {
      company_name: g("vf_company_name"), unified_social_credit_code: g("vf_credit_code"),
      legal_representative: g("vf_legal_rep"), registered_capital: g("vf_capital"),
      established_date: g("vf_established"), valid_until: g("vf_valid_until"),
      registered_address: g("vf_reg_addr"), business_scope: g("vf_scope"),
    };
  } else if (kind === "payment_card") {
    payload = {
      brand: g("vf_card_brand"), cardholder_name: g("vf_card_holder"),
      card_number: g("vf_card_number"), cvv: g("vf_card_cvv"),
      expiry_month: g("vf_card_exp_m"), expiry_year: g("vf_card_exp_y"),
      billing_address: g("vf_card_billing"),
    };
  } else if (kind === "credential") {
    payload = {
      service_name: g("vf_cred_service"), login_url: g("vf_cred_url"),
      username: g("vf_cred_user"), password: g("vf_cred_pass"),
      totp_secret: g("vf_cred_totp"),
    };
  } else {
    payload = { value: g("vf_secret_val") };
  }
  if (editing && editing.secret && typeof editing.secret === "object") {
    payload = { ...editing.secret, ...payload };
  }
  const hostsInputEl = document.getElementById("vf_allowed_hosts");
  const rawAllowedHosts = hostsInputEl ? hostsInputEl.value.trim() : "";
  const allowed_hosts = hostsInputEl
    ? (rawAllowedHosts ? rawAllowedHosts.split(/[\s,，]+/).map(x => x.trim()).filter(Boolean) : [])
    : (Array.isArray(editing?.allowed_hosts) ? editing.allowed_hosts : []);
  const reqBody = {
    kind,
    subject_id,
    label,
    payload,
    ...(editing && editing.id ? { record_id: editing.id } : {}),
    ...(allowed_hosts.length ? { allowed_hosts } : {}),
  };
  if (_VAULT_SAVING_FORM) return;
  _VAULT_SAVING_FORM = true;
  try {
    const savedJson = await _vaultFetchJson("/api/vault/record", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify(reqBody),
    });
    const savedRecId = (savedJson && savedJson.record && savedJson.record.id) || (editing && editing.id) || "";
    if (!savedRecId) {
      showToast("保存失败：服务端未返回有效记录");
      return;
    }
    let uploadedCount = 0;
    let uploadFailed = 0;
    if (savedRecId && _vaultPendingUploads.length > 0) {
      for (const item of _vaultPendingUploads) {
        const ok = await _uploadSingleFileToRecord(savedRecId, item.file, {
          slot: item.slot,
          label: item.label,
          access_tier: item.access_tier,
        });
        if (ok) uploadedCount += 1;
        else uploadFailed += 1;
      }
    }
    _clearVaultPendingUploads();
    const wasEditing = Boolean(editing && editing.id);
    STATE.vaultSubject = subject_id;
    STATE.showVaultForm = false;
    _VAULT_EDITING_REC = null;
    await loadVault();
    if (uploadedCount > 0 && uploadFailed === 0) {
      const desc = wasEditing
        ? `已加密更新本地记录并保存 ${uploadedCount} 份原件。`
        : `内容与 ${uploadedCount} 份原件已加密保存到本地 Vault。`;
      openVaultSaveConfirmModal(desc);
    } else if (uploadFailed > 0) {
      showToast(`资料已保存，${uploadedCount} 张原件成功，${uploadFailed} 张失败`);
    } else {
      openVaultSaveConfirmModal(wasEditing ? "更新后的内容已加密保存到本地 Vault。" : "内容已加密保存到本地 Vault。");
    }
  } catch (err) {
    showToast("保存失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : "网络异常"));
  } finally {
    _VAULT_SAVING_FORM = false;
  }
}

let _COPY_BUF = [];
let _vaultAutofillSeq = 0;

function copyFieldIdx(idx, btn) {
  const val = _COPY_BUF[idx] ?? "";
  if (typeof hasNativeActionBridge === "function" && hasNativeActionBridge()) {
    callNativeAction("vaultCopyConcealed", { value: String(val), ttlSeconds: 30 }, 4000)
      .then(res => {
        if (res && res.ok) {
          const prev = btn.textContent;
          btn.textContent = "已安全复制";
          setTimeout(() => { btn.textContent = prev; }, 1200);
          showToast(STATE.vaultMasked ? "已安全复制脱敏值（防采集 · 30s 清空）" : "已安全复制明文（防采集 · 30s 自动清空）");
          return;
        }
        throw new Error(res?.error || "native copy failed");
      })
      .catch(() => showToast("安全剪贴板写入失败"));
    return;
  }
  navigator.clipboard.writeText(val).then(() => {
    const prev = btn.textContent;
    btn.textContent = "已复制";
    setTimeout(() => { btn.textContent = prev; }, 1200);
    showToast(STATE.vaultMasked ? "已复制脱敏值（开启「显示明文」可复制原值）" : "已复制明文到剪贴板");
  }).catch(() => showToast("浏览器阻止了剪贴板写入"));
}

let _vaultPreviewSeq = 0;

function openPreviewModal(url, filename, mimeType, downloadUrl, meta = {}) {
  const modal = document.getElementById("previewModal");
  const title = document.getElementById("previewTitle");
  const slotBadge = document.getElementById("previewSlotBadge");
  const link = document.getElementById("previewOpenLink");
  const body = document.getElementById("previewBody");
  if (!modal || !body) return;
  if (_needsVaultOwnerReauth(STATE.vault)) {
    showToast("请先在本窗口验证主人身份后再预览附件");
    return;
  }
  const previewSeq = ++_vaultPreviewSeq;
  if (_vaultModalBlobUrl) {
    _revokeTrackedObjectUrl(_vaultModalBlobUrl);
    _vaultModalBlobUrl = "";
  }
  if (slotBadge) {
    if (meta.slotLabel) {
      slotBadge.textContent = meta.slotLabel;
      slotBadge.classList.remove("hidden");
    } else {
      slotBadge.textContent = "";
      slotBadge.classList.add("hidden");
    }
  }
  const cleanTitle = [
    meta.label && meta.label !== meta.slotLabel && meta.label !== filename ? meta.label : "",
    filename,
  ].filter(Boolean).join(" · ") || meta.slotLabel || "加密附件预览";
  if (title) {
    title.textContent = cleanTitle;
    title.title = filename || cleanTitle;
  }
  if (link) {
    link.href = url || downloadUrl || "#";
    link.removeAttribute("download");
    link.setAttribute("rel", "noopener noreferrer");
    link.textContent = "新标签打开";
    let dlLink = document.getElementById("previewDownloadLink");
    if (downloadUrl) {
      if (!dlLink && link.parentElement) {
        dlLink = document.createElement("a");
        dlLink.id = "previewDownloadLink";
        dlLink.className = "md-btn md-btn--outlined md-btn--compact";
        dlLink.style.textDecoration = "none";
        link.parentElement.insertBefore(dlLink, link.nextSibling);
      }
      if (dlLink) {
        dlLink.href = downloadUrl;
        dlLink.setAttribute("download", filename || "attachment");
        dlLink.dataset.dlUrl = downloadUrl;
        dlLink.dataset.filename = filename || "attachment";
        dlLink.textContent = "下载原件";
        dlLink.classList.remove("hidden");
        if (!dlLink.dataset.vaultDlBound) {
          dlLink.dataset.vaultDlBound = "1";
          dlLink.addEventListener("click", (ev) => {
            if (_VAULT_OWNER_TOKEN) {
              ev.preventDefault();
              downloadVaultAttachment(dlLink.dataset.dlUrl || "", dlLink.dataset.filename || "attachment");
            }
          });
        }
      }
    } else if (dlLink) {
      dlLink.classList.add("hidden");
    }
  }
  const isImage = String(mimeType || "").startsWith("image/");
  if (isImage) {
    const cached = meta.attId ? _vaultThumbCacheGet(meta.attId) : "";
    const metaText = [meta.dims, filename].filter(Boolean).join(" · ");
    const metaLine = metaText ? `<div class="vault-preview-meta mono">${esc(metaText)}</div>` : "";
    if (cached) {
      body.innerHTML = `<img id="previewModalImg" class="vault-preview-img" src="${esc(cached)}" alt="${esc(filename)}" />${metaLine}`;
    } else {
      body.innerHTML = `<div id="previewModalStatus" class="empty" style="padding:36px 20px;">正在解密加载预览…</div>${metaLine}`;
    }
    if (!cached && url && typeof fetch === "function") {
      const epoch = _vaultUrlEpoch;
      fetch(url, { headers: _vaultOwnerAuthHeaders(), credentials: "same-origin" })
        .then(r => {
          if (!r || !r.ok || typeof r.blob !== "function") {
            const st = r ? r.status : 0;
            throw new Error(st === 403 ? "当前窗口未通过主人身份验证，请重新解锁后查看。" : `无法加载预览（HTTP ${st || "网络错误"}）`);
          }
          return r.blob();
        })
        .then(blob => {
          if (!blob || previewSeq !== _vaultPreviewSeq || epoch !== _vaultUrlEpoch || !STATE.vault?.unlocked || _needsVaultOwnerReauth(STATE.vault) || modal.classList.contains("hidden")) return;
          const objUrl = _createTrackedObjectUrl(blob);
          if (!objUrl) return;
          if (meta.attId) {
            _vaultThumbCacheSet(meta.attId, objUrl);
          } else {
            if (_vaultModalBlobUrl && _vaultModalBlobUrl !== objUrl) _revokeTrackedObjectUrl(_vaultModalBlobUrl);
            _vaultModalBlobUrl = objUrl;
          }
          body.innerHTML = `<img id="previewModalImg" class="vault-preview-img" src="${esc(objUrl)}" alt="${esc(filename)}" />${metaLine}`;
        })
        .catch((err) => {
          if (previewSeq !== _vaultPreviewSeq || epoch !== _vaultUrlEpoch || modal.classList.contains("hidden")) return;
          body.innerHTML = `<div class="empty" style="padding:36px 20px;">${esc(String((err && err.message) || "附件预览加载失败"))}</div>${metaLine}`;
        });
    }
  } else {
    body.innerHTML = `<div id="previewModalStatus" class="empty" style="padding:36px 20px;">正在解密加载文档预览…</div>`;
    if (url && typeof fetch === "function") {
      const epoch = _vaultUrlEpoch;
      fetch(url, { headers: _vaultOwnerAuthHeaders(), credentials: "same-origin" })
        .then(r => {
          if (!r || !r.ok || typeof r.blob !== "function") {
            const st = r ? r.status : 0;
            throw new Error(st === 403 ? "当前窗口未通过主人身份验证，请重新解锁后查看。" : `无法加载预览（HTTP ${st || "网络错误"}）`);
          }
          const respCt = (typeof _getResponseHeader === "function" ? _getResponseHeader(r, "Content-Type") : (r.headers && typeof r.headers.get === "function" ? String(r.headers.get("content-type") || "") : ""))
            .split(";")[0]
            .trim()
            .toLowerCase();
          if (respCt && respCt !== "application/pdf") {
            throw new Error(`该附件类型为 ${respCt}（非 PDF），为保障安全已禁止内嵌预览，请点击上方「下载原件」在本地查看。`);
          }
          return r.blob();
        })
        .then(async blob => {
          if (!blob || previewSeq !== _vaultPreviewSeq || epoch !== _vaultUrlEpoch || !STATE.vault?.unlocked || _needsVaultOwnerReauth(STATE.vault) || modal.classList.contains("hidden")) return;
          const blobType = String(blob.type || "").split(";")[0].trim().toLowerCase();
          if (blobType !== "application/pdf") {
            throw new Error(`该附件类型为 ${blobType || "未知类型"}（非 PDF），为保障安全已禁止内嵌预览，请点击上方「下载原件」在本地查看。`);
          }
          if (typeof blob.size === "number") {
            if (blob.size < 5) {
              throw new Error("附件内容不是有效的 PDF 文档，已禁止内嵌预览，请下载原件查看。");
            }
            if (typeof blob.slice === "function") {
              const head = blob.slice(0, 5);
              if (head && typeof head.arrayBuffer === "function") {
                const bytes = new Uint8Array(await head.arrayBuffer());
                if (
                  bytes.length < 5
                  || bytes[0] !== 0x25
                  || bytes[1] !== 0x50
                  || bytes[2] !== 0x44
                  || bytes[3] !== 0x46
                  || bytes[4] !== 0x2d
                ) {
                  throw new Error("附件文件头校验未通过 PDF 格式，已禁止内嵌预览，请下载原件查看。");
                }
              }
            }
          }
          if (previewSeq !== _vaultPreviewSeq || epoch !== _vaultUrlEpoch || !STATE.vault?.unlocked || _needsVaultOwnerReauth(STATE.vault) || modal.classList.contains("hidden")) return;
          const safeBlob = (typeof Blob === "function" && blob instanceof Blob)
            ? new Blob([blob], { type: "application/pdf" })
            : blob;
          const objUrl = _createTrackedObjectUrl(safeBlob);
          if (!objUrl || !/^blob:/i.test(objUrl)) return;
          if (_vaultModalBlobUrl && _vaultModalBlobUrl !== objUrl) _revokeTrackedObjectUrl(_vaultModalBlobUrl);
          _vaultModalBlobUrl = objUrl;
          // Note: `sandbox` is intentionally omitted here because Chromium/WebKit disable built-in PDF
          // viewers inside sandboxed iframes; safety is enforced above via strict `application/pdf`
          // Content-Type + `%PDF-` magic-byte verification and explicit typed Blob re-wrapping.
          body.innerHTML = `<iframe id="previewModalFrame" src="${esc(objUrl)}" title="${esc(filename)}" referrerpolicy="no-referrer"></iframe>`;
        })
        .catch((err) => {
          if (previewSeq !== _vaultPreviewSeq || epoch !== _vaultUrlEpoch || modal.classList.contains("hidden")) return;
          body.innerHTML = `<div class="empty" style="padding:36px 20px;">${esc(String((err && err.message) || "附件预览加载失败"))}</div>`;
        });
    }
  }
  modal.classList.remove("hidden");
}

function closePreviewModal() {
  _vaultPreviewSeq += 1;
  const modal = document.getElementById("previewModal");
  const body = document.getElementById("previewBody");
  const slotBadge = document.getElementById("previewSlotBadge");
  const title = document.getElementById("previewTitle");
  const openLink = document.getElementById("previewOpenLink");
  const dlLink = document.getElementById("previewDownloadLink");
  if (modal) modal.classList.add("hidden");
  if (body) body.innerHTML = "";
  if (slotBadge) {
    slotBadge.textContent = "";
    slotBadge.classList.add("hidden");
  }
  if (title) {
    title.textContent = "加密附件预览";
    title.removeAttribute("title");
  }
  if (openLink) openLink.href = "#";
  if (dlLink) {
    dlLink.href = "#";
    dlLink.removeAttribute("download");
    delete dlLink.dataset.dlUrl;
    delete dlLink.dataset.filename;
    dlLink.classList.add("hidden");
  }
  if (_vaultModalBlobUrl) {
    _revokeTrackedObjectUrl(_vaultModalBlobUrl);
    _vaultModalBlobUrl = "";
  }
}

function _ensureVaultSaveConfirmModalBound() {
  if (_VAULT_SAVE_CONFIRM_BOUND || typeof document === "undefined") return;
  const modal = document.getElementById("vaultSaveConfirmModal");
  if (!modal) return;
  _VAULT_SAVE_CONFIRM_BOUND = true;
  modal.addEventListener("click", (ev) => {
    if (ev.target === modal) {
      closeVaultSaveConfirmModal();
      return;
    }
    const closeBtn = ev.target instanceof Element ? ev.target.closest("[data-vault-confirm-close]") : null;
    if (closeBtn && modal.contains(closeBtn)) {
      closeVaultSaveConfirmModal();
    }
  });
}

function openVaultSaveConfirmModal(detailText = "内容已加密保存到本地 Vault。") {
  if (typeof document === "undefined") return;
  if (typeof STATE !== "undefined" && (!STATE.vault || !STATE.vault.unlocked || STATE.tab !== "vault")) return;
  const modal = document.getElementById("vaultSaveConfirmModal");
  if (!modal) return;
  _ensureVaultSaveConfirmModalBound();
  const titleEl = document.getElementById("vaultSaveConfirmTitle");
  const descEl = document.getElementById("vaultSaveConfirmDesc");
  if (titleEl) titleEl.textContent = "已成功保存到 Vault";
  if (descEl) descEl.textContent = String(detailText || "内容已加密保存到本地 Vault。");
  modal.classList.remove("hidden");
  const okBtn = document.getElementById("vaultSaveConfirmOkBtn");
  if (okBtn && typeof okBtn.focus === "function") {
    try { okBtn.focus(); } catch (_) { /* ignore */ }
  }
}

function closeVaultSaveConfirmModal() {
  if (typeof document === "undefined") return;
  const modal = document.getElementById("vaultSaveConfirmModal");
  if (modal) modal.classList.add("hidden");
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    closePreviewModal();
    closeVaultSaveConfirmModal();
  }
});

async function setVaultGlobalFieldTier(fieldKey, tier, label = "") {
  try {
    await _vaultFetchJson("/api/vault/policy/field", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ field_key: fieldKey, tier }),
    });
  } catch (err) {
    showToast("切换失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    await loadVault();
    return;
  }
  await loadVault();
  const disp = label || fieldKey;
  showToast(tier === "agent_readable"
    ? `「${disp}」已设为：Agent 可直接使用`
    : `「${disp}」已设为：使用时需你确认`);
}

async function setVaultRecordFieldTier(recordId, fieldKey, tier, label = "") {
  try {
    await _vaultFetchJson(`/api/vault/record/${encodeURIComponent(recordId)}/tier`, {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ field_key: fieldKey, tier }),
    });
  } catch (err) {
    showToast("切换失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    await loadVault();
    return;
  }
  await loadVault();
  const disp = label || fieldKey;
  showToast(tier === "agent_readable"
    ? `「${disp}」已设为：Agent 可直接使用`
    : `「${disp}」已设为：使用时需你确认`);
}

async function toggleVaultRecordAutoBlind(recordId, enabled, label = "") {
  try {
    await _vaultFetchJson(`/api/vault/record/${encodeURIComponent(recordId)}/auto-blind`, {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ enabled: Boolean(enabled) }),
    });
  } catch (err) {
    showToast("切换失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    await loadVault();
    return;
  }
  await loadVault();
  const disp = label || recordId;
  showToast(enabled
    ? `「${disp}」已设为：已绑定官网免问直用（明文永不给 AI）`
    : `「${disp}」已恢复为默认自然语言确认规则`);
}

async function removeVaultTrustedHost(originToRemove) {
  const target = String(originToRemove || "").trim();
  if (!target) return;
  if (!_hasVaultOwnerSession(STATE.vault)) {
    showToast("请先在本窗口解锁资料库后再管理信任网站");
    return;
  }
  const curHosts = Array.isArray(STATE.vault?.blind_settings?.trusted_hosts)
    ? STATE.vault.blind_settings.trusted_hosts
    : [];
  const nextHosts = curHosts.filter(h => String(h || "").trim() !== target);
  try {
    await _vaultFetchJson("/api/vault/blind-settings", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ trusted_hosts: nextHosts }),
    });
  } catch (err) {
    showToast("撤销失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    await loadVault();
    return;
  }
  await loadVault();
  showToast(`已撤销永久信任 ${_formatVaultOriginHost(target)}`);
}

async function setVaultBlindApprovalMode(mode) {
  if (!_hasVaultOwnerSession(STATE.vault)) {
    showToast("请先在本窗口解锁，或直接在 Raw Memory 桌面端切换");
    return;
  }
  try {
    await _vaultFetchJson("/api/vault/blind-settings", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ blind_approval_mode: mode }),
    });
  } catch (err) {
    showToast("切换失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    await loadVault();
    return;
  }
  if (typeof hasNativeActionBridge === "function" && hasNativeActionBridge()) {
    if (mode === "touch_id") {
      await callNativeAction("vaultSetBlindDelegate", { enabled: false }, 5000).catch(() => null);
    } else if (_VAULT_NATIVE_CAPS.hasKeychainPassphrase) {
      await callNativeAction("vaultSetBlindDelegate", { enabled: true }, 15000).catch(() => null);
    }
  }
  await loadVault();
  showToast(mode === "touch_id"
    ? "已切为 Touch ID 严格锁"
    : "已切为自然语言优先");
}

async function approveExtensionPairing(pairId, approve) {
  const pwInput = document.getElementById(`vpairPw_${pairId}`);
  const passphrase = pwInput ? pwInput.value : null;
  if (
    STATE.vault
    && STATE.vault.initialized
    && (!STATE.vault.unlocked || _needsVaultOwnerReauth(STATE.vault))
    && !passphrase
  ) {
    showToast("请先在上方输入主口令解锁资料库");
    const mainPw = document.getElementById("vaultPw");
    if (mainPw) {
      if (typeof mainPw.scrollIntoView === "function") mainPw.scrollIntoView({ behavior: "smooth", block: "center" });
      if (typeof mainPw.focus === "function") mainPw.focus();
    }
    return;
  }
  const body = { pair_id: pairId, approve: Boolean(approve) };
  if (passphrase) body.passphrase = passphrase;
  try {
    await _vaultFetchJson("/api/vault/extension/pair/approve", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
  } catch (err) {
    showToast((approve ? "授权失败：" : "拒绝失败：") + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    return;
  }
  await loadVault();
  showToast(approve ? "已绑定 Read for Agent 自动填表" : "已拒绝配对请求");
}

async function revokeExtensionPairing() {
  if (!confirm("确定解除浏览器自动填表绑定？")) return;
  try {
    await _vaultFetchJson("/api/vault/extension/pair", {
      method: "DELETE",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
    });
  } catch (j) {
    showToast("解除失败：" + _localizeVaultError(j.detail || j.message, j && j.status ? `HTTP ${j.status}` : undefined));
    return;
  }
  await loadVault();
  showToast("已解除浏览器自动填表绑定");
}

async function decideVaultRequest(reqId, approve) {
  if (!reqId || _VAULT_BUSY_REQ[reqId]) return;
  const pwInput = document.getElementById(`vreqPw_${reqId}`);
  const passphrase = pwInput ? pwInput.value : null;
  if (STATE.vault && (!STATE.vault.unlocked || _needsVaultOwnerReauth(STATE.vault)) && !passphrase) {
    showToast("请先在上方输入主口令解锁资料库");
    const mainPw = document.getElementById("vaultPw");
    if (mainPw) {
      if (typeof mainPw.scrollIntoView === "function") mainPw.scrollIntoView({ behavior: "smooth", block: "center" });
      if (typeof mainPw.focus === "function") mainPw.focus();
    }
    return;
  }
  const cbs = Array.from(document.querySelectorAll(".vreq-field-cb")).filter(c => c.dataset.reqId === reqId);
  const approved_fields = cbs.length ? cbs.filter(c => c.checked).map(c => c.value) : null;
  const attCbs = Array.from(document.querySelectorAll(".vreq-att-cb")).filter(c => c.dataset.reqId === reqId);
  const approved_attachment_ids = attCbs.length ? attCbs.filter(c => c.checked).map(c => c.value) : null;
  const trustCb = document.getElementById(`vreqTrust_${reqId}`);
  const trust_origin = Boolean(approve && trustCb && trustCb.checked);
  const body = {
    approve,
    approved_fields,
    approved_attachment_ids,
    keep_unlocked: Boolean(passphrase),
    trust_origin,
    decider: "workbench_owner",
  };
  if (passphrase) body.passphrase = passphrase;

  _VAULT_BUSY_REQ[reqId] = approve ? "approve" : "deny";
  renderVault();
  try {
    await _vaultFetchJson(`/api/vault/requests/${encodeURIComponent(reqId)}/decide`, {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
    delete _VAULT_BUSY_REQ[reqId];
    await loadVault();
    showToast(approve ? (trust_origin ? "已放行并永久信任该网站" : "已确认放行") : "已拒绝请求");
  } catch (err) {
    showToast((approve ? "批准失败：" : "拒绝失败：") + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
  } finally {
    if (_VAULT_BUSY_REQ[reqId]) {
      delete _VAULT_BUSY_REQ[reqId];
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    }
  }
}

async function loadVaultAudit() {
  if (_VAULT_AUDIT_ROWS) {
    _VAULT_AUDIT_ROWS = null;
    renderVault();
    if (STATE.vault?.unlocked) await loadAutofillPreview();
    return;
  }
  STATE.showVaultForm = false;
  _VAULT_EDITING_REC = null;
  _VAULT_AUDIT_SHOW_PREVIEW = false;
  try {
    const r = await _vaultFetchJson("/api/vault/audit?limit=40", {
      headers: _vaultOwnerAuthHeaders(),
      credentials: "same-origin",
    });
    _VAULT_AUDIT_ROWS = Array.isArray(r && r.audit) ? r.audit : [];
    renderVault();
    if (STATE.vault?.unlocked) await loadAutofillPreview();
  } catch (err) {
    console.error(err);
    showToast("加载审计日志失败：" + _localizeVaultError(err && (err.detail || err.message)));
  }
}

function _lookupSubjectFieldEntries(subjectId, fieldKey) {
  const SECRET_KINDS = new Set(["payment_card", "credential", "api_key"]);
  const recs = (STATE.vault?.records || []).filter(r => r.subject_id === subjectId && !SECRET_KINDS.has(r.kind));
  const matched = [];
  for (const r of recs) {
    const fc = (r.field_catalog || []).find(c => c.field_key === fieldKey);
    if (fc) matched.push({ record_id: r.id, tier: fc.tier });
  }
  return matched;
}

async function toggleSubjectFieldAccess(fieldKey, allowDirect, label = "") {
  const tier = allowDirect ? "agent_readable" : "approval_required";
  const matched = _lookupSubjectFieldEntries(STATE.vaultSubject, fieldKey);
  if (matched.length > 0) {
    for (const m of matched) {
      try {
        await _vaultFetchJson(`/api/vault/record/${encodeURIComponent(m.record_id)}/tier`, {
          method: "POST",
          headers: _vaultOwnerHeaders(),
          credentials: "same-origin",
          body: JSON.stringify({ field_key: fieldKey, tier }),
        });
      } catch (err) {
        showToast("切换失败: " + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
        await loadVault();
        return;
      }
    }
    await loadVault();
    const disp = label || fieldKey;
    showToast(allowDirect
      ? `「${disp}」已设为：Agent 可直接使用`
      : `「${disp}」已设为：使用时需你确认`);
    return;
  }
  await setVaultGlobalFieldTier(fieldKey, tier, label);
}

function _lookupRecordFieldTier(recordId, fieldKey, fallbackTier) {
  const recs = STATE.vault?.records || [];
  const rec = recs.find(x => x.id === recordId);
  if (rec && Array.isArray(rec.field_catalog)) {
    const fc = rec.field_catalog.find(c => c.field_key === fieldKey);
    if (fc && fc.tier) return fc.tier;
  }
  return fallbackTier;
}

async function loadAutofillPreview() {
  const box = document.getElementById("autofillView");
  if (!box || !STATE.vault?.unlocked) return;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return;
  const reqSeq = ++_vaultAutofillSeq;
  if (_vaultAutofillAbortCtrl) {
    try { _vaultAutofillAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _vaultAutofillAbortCtrl = ctrl;
  const subj = STATE.vaultSubject;
  const masked = Boolean(STATE.vaultMasked);
  let res;
  try {
    res = await _vaultFetchJson(`/api/vault/autofill/${encodeURIComponent(subj)}?masked=${masked}`, {
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      ...(ctrl ? { signal: ctrl.signal } : {}),
    });
  } catch (err) {
    if (err && err.name === "AbortError") return;
    return;
  } finally {
    if (_vaultAutofillAbortCtrl === ctrl) _vaultAutofillAbortCtrl = null;
  }
  if (!res || reqSeq !== _vaultAutofillSeq || !STATE.vault?.unlocked || STATE.vaultSubject !== subj || Boolean(STATE.vaultMasked) !== masked) {
    return;
  }
  const policy = res.tier_policy || {};
  const autoBlindSet = new Set(res.auto_blind_records || STATE.vault?.auto_blind_records || []);
  const fieldLabels = {
    full_name: "姓名",
    legal_name_en: "英文法定名",
    nickname: "常用称呼",
    role_relation: "身份 / 关系",
    birth_date: "出生日期",
    gender: "性别",
    nationality: "国籍 / 民族",
    company_name: "企业全称",
    company_name_en: "英文企业名",
    unified_social_credit_code: "统一社会信用代码",
    company_type: "企业类型",
    legal_representative: "法定代表人",
    registered_capital: "注册资本",
    established_date: "成立日期",
    tax_id: "纳税人识别号",
    business_scope: "经营范围",
  };
  const docLabels = {
    cn_id_card: "居民身份证",
    passport: "护照",
    hk_macau_pass: "港澳通行证",
    driver_license: "驾驶证",
    business_license: "营业执照",
  };
  _COPY_BUF = [];

  const row = (tag, tagCls, val, copyVal, sub, toggleBtnHtml = "") => {
    const idx = _COPY_BUF.push(String(copyVal ?? val)) - 1;
    return `<div class="row" style="min-height:46px;">
      <div style="width:168px;flex:none;"><span class="chip ${tagCls}">${esc(tag)}</span></div>
      <div class="row-who" style="font-size:13px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;word-break:normal;">
        <div>${esc(val)}</div>
        ${sub ? `<div style="font-size:11.5px;color:var(--muted);margin-top:1px;">${esc(sub)}</div>` : ""}
      </div>
      <div class="row-right" style="gap:6px;">
        ${toggleBtnHtml}
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-v-action="copy-field" data-copy-idx="${idx}">复制</button>
      </div>
    </div>`;
  };

  const fieldToggle = (policyKey, label) => {
    const matched = _lookupSubjectFieldEntries(STATE.vaultSubject, policyKey);
    const direct = matched.length > 0
      ? matched.some(m => m.tier === "agent_readable")
      : (policy[policyKey] || "approval_required") === "agent_readable";
    return _vaultToggleBtnHtml({
      directUse: direct,
      isSecret: false,
      title: direct
        ? `${label}：Agent 可直接使用 · 点击切换为使用时需确认`
        : `${label}：使用时需你确认 · 点击允许 Agent 直接使用`,
      action: "toggle-subject-field",
      attrs: `data-field-key="${esc(policyKey)}" data-allow-direct="${!direct ? "1" : "0"}" data-label="${esc(label)}"`,
    });
  };

  const recordFieldToggle = (recordId, fieldKey, label) => {
    const cur = _lookupRecordFieldTier(recordId, fieldKey, policy[fieldKey] || "approval_required");
    const direct = cur === "agent_readable";
    const nextTier = direct ? "approval_required" : "agent_readable";
    return _vaultToggleBtnHtml({
      directUse: direct,
      isSecret: false,
      title: direct
        ? `${label}：Agent 可直接使用 · 点击切换为使用时需确认`
        : `${label}：使用时需你确认 · 点击允许 Agent 直接使用`,
      action: "set-record-field-tier",
      attrs: `data-record-id="${esc(recordId)}" data-field-key="${esc(fieldKey)}" data-tier="${esc(nextTier)}" data-label="${esc(label)}"`,
    });
  };

  const secretRecordToggle = (recordId, label, isAutoBlind) => {
    const direct = Boolean(isAutoBlind || autoBlindSet.has(recordId));
    return _vaultToggleBtnHtml({
      directUse: direct,
      isSecret: true,
      title: direct
        ? `${label}：Agent 可直接非明文使用（明文永不给 AI）· 点击改为使用时需确认`
        : `${label}：隐私加密 · 使用时需你确认（点击切换为直接非明文使用）`,
      action: "toggle-auto-blind",
      attrs: `data-record-id="${esc(recordId)}" data-enabled="${!direct ? "1" : "0"}" data-label="${esc(label)}"`,
    });
  };

  const rows = [];
  const seenBasicFieldKeys = new Set();
  for (const [k, v] of Object.entries(res.basic_fields || {})) {
    const lbl = fieldLabels[k] || k;
    let dispVal = v;
    if (masked) {
      if (k === "birth_date") dispVal = _maskVaultBirthDate(v);
      else if (k === "nickname") dispVal = _maskVaultText(v);
    }
    seenBasicFieldKeys.add(`${lbl}::${String(dispVal || "").trim()}`);
    if (k === "birth_date") seenBasicFieldKeys.add(`birth_date::${_maskVaultBirthDate(v) || String(v || "").trim()}`);
    rows.push(row(lbl, "", dispVal, dispVal, "", fieldToggle(k, lbl)));
  }
  for (const p of (res.phones || [])) {
    const val = `${p.country_code ? p.country_code + " " : ""}${p.number}`.trim();
    rows.push(row(`电话 · ${p.label}`, "accent", val, p.number, p.note || "", fieldToggle("phones", "电话")));
  }
  for (const e of (res.emails || [])) {
    rows.push(row(`邮箱 · ${e.label}`, "accent", e.address, e.address, e.note || "", fieldToggle("emails", "邮箱")));
  }
  for (const a of (res.addresses || [])) {
    rows.push(row(`地址 · ${a.label}`, "", `${a.full_address} ${a.postal_code || ""}`.trim(), a.full_address, "", fieldToggle("addresses", "地址")));
  }
  for (const d of (res.documents || [])) {
    const lbl = docLabels[d.doc_type] || d.doc_type;
    const sub = [d.issuing_authority, d.issue_date && d.expiry_date ? `有效期 ${d.issue_date} ~ ${d.expiry_date}` : (d.expiry_date ? `有效至 ${d.expiry_date}` : "")].filter(Boolean).join(" · ");
    const fk = d.doc_type === "business_license" ? "unified_social_credit_code" : "doc_number";
    const btn = d.record_id ? recordFieldToggle(d.record_id, fk, lbl) : fieldToggle(fk, lbl);
    rows.push(row(lbl, "amber", d.doc_number, d.doc_number, sub, btn));
  }
  for (const b of (res.bank_accounts || [])) {
    const sub = [b.bank_name, b.swift_code ? `SWIFT/ACH: ${b.swift_code}` : "", b.account_name ? `户名: ${b.account_name}` : ""].filter(Boolean).join(" · ");
    rows.push(row(`银行 · ${b.label}`, "ok", b.account_number, b.account_number, sub, fieldToggle("bank_accounts", "银行账户")));
  }
  for (const c of (res.payment_cards || [])) {
    const sub = [c.brand, c.cardholder_name, c.expiry ? `有效期 ${c.expiry}` : "", c.cvv ? `CVV ${c.cvv}` : ""].filter(Boolean).join(" · ");
    rows.push(row(`支付卡 · ${c.label}`, "bad", c.card_number, c.card_number, sub, secretRecordToggle(c.record_id, c.label, c.auto_blind)));
  }
  for (const cr of (res.credentials || [])) {
    const sub = [cr.login_url, cr.username ? `账号 ${cr.username}` : "", cr.has_totp ? "含 TOTP" : ""].filter(Boolean).join(" · ");
    rows.push(row(`登录 · ${cr.service_name}`, "bad", cr.password || "••••••••", cr.password || "", sub, secretRecordToggle(cr.record_id, cr.service_name || cr.label, cr.auto_blind)));
  }
  for (const ak of (res.api_keys || [])) {
    const sub = (ak.allowed_commands || []).length ? `允许命令：${ak.allowed_commands.join(", ")}` : "加密密钥（明文永不给 AI）";
    rows.push(row(`密钥 · ${ak.label}`, "bad", ak.value || "••••••••", ak.value || "", sub, secretRecordToggle(ak.record_id, ak.label, ak.auto_blind)));
  }
  for (const [k, v] of Object.entries(res.custom_fields || {})) {
    const normVal = String(v || "").trim();
    const isDupBirth = (k === "birth_date" || k === "出生日期")
      && seenBasicFieldKeys.has(`birth_date::${_maskVaultBirthDate(normVal) || normVal}`);
    if (isDupBirth || seenBasicFieldKeys.has(`${k}::${normVal}`)) continue;
    rows.push(row(k, "mono", v, v, "", fieldToggle("custom_fields", k)));
  }
  box.innerHTML = rows.join("") || `<div class="empty">主体 <strong>${esc(_formatVaultSubjectLabel(STATE.vaultSubject))}</strong> 暂无可填表字段，点击右上角「+ 添加」录入。</div>`;
}

async function vaultTouchIDUnlock(allowPreviousKeychain = false) {
  if (_vaultUnlockBusy) return;
  if (!(allowPreviousKeychain ? _VAULT_NATIVE_CAPS.needsKeychainConfirmation : _VAULT_NATIVE_CAPS.hasKeychainPassphrase)) return;
  const input = document.getElementById("vaultPw");
  const err = document.getElementById("vaultAuthErr");
  if (err) err.textContent = "";
  _vaultUnlockBusy = true;
  let res;
  try {
    const shortcut = document.getElementById("vaultRememberShortcut");
    const rememberShortcut = allowPreviousKeychain && Boolean(shortcut?.checked);
    if (shortcut) shortcut.checked = false;
    res = await callNativeAction("vaultTouchIDUnlock", { allowPreviousKeychain, rememberShortcut }, 45000);
    if (!res?.ok) {
      // A denied shortcut read can invalidate the native receipt. Refresh only
      // metadata and preserve the existing password field without copying it.
      if (!allowPreviousKeychain) await _refreshVaultNativeCaps();
      if (input && !input.isConnected) return;
      if (input && !allowPreviousKeychain && !_VAULT_NATIVE_CAPS.hasKeychainPassphrase) {
        renderVault();
        const replacement = document.getElementById("vaultPw");
        if (replacement?.dataset.authMode === input.dataset.authMode) {
          input.placeholder = replacement.placeholder;
          replacement.replaceWith(input);
        }
      }
      const msg = res?.error || res?.note || "Touch ID 解锁未完成";
      const activeError = document.getElementById("vaultAuthErr");
      if (activeError) activeError.textContent = msg;
      else showToast(msg);
      document.getElementById("vaultPw")?.focus();
      return;
    }
  } finally {
    _vaultUnlockBusy = false;
  }
  _VAULT_OWNER_TOKEN = res.ownerToken || "";
  _VAULT_DISCOVERY_STATE = null;
  _vaultDiscoverySeq += 1;
  await loadVault();
  showToast("资料库已解锁");
}

async function vaultAuth(mode) {
  if (_vaultUnlockBusy) return;
  _vaultUnlockBusy = true;
  try {
    await _vaultPassphraseAuth(mode);
  } finally {
    _vaultUnlockBusy = false;
  }
}

async function _vaultPassphraseAuth(mode) {
  const pwInput = document.getElementById("vaultPw");
  const pw = pwInput?.value || "";
  const saveKeychain = _canSaveVaultShortcut() && Boolean(document.getElementById("vaultSaveKeychainCb")?.checked);
  const err = document.getElementById("vaultAuthErr");
  let j;
  try {
    j = await _vaultFetchJson(`/api/vault/${mode}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ passphrase: pw }),
    });
  } catch (e) {
    if (err) err.textContent = _localizeVaultError(e && (e.detail || e.message), "主口令不正确，请重试");
    return;
  }
  _VAULT_OWNER_TOKEN = (j && j.owner_token) || "";
  _VAULT_DISCOVERY_STATE = null;
  _vaultDiscoverySeq += 1;
  if (pwInput) pwInput.value = "";
  let message = mode === "init" ? "加密资料库已初始化并解锁" : "资料库已解锁";
  if (saveKeychain && pw && typeof hasNativeActionBridge === "function" && hasNativeActionBridge()) {
    if (!_VAULT_OWNER_TOKEN || j?.unlocked !== true) {
      if (err) err.textContent = "未能确认本次解锁，未保存口令。请重试。";
      return;
    }
    const saved = await callNativeAction("vaultSaveKeychain", {
      passphrase: pw, saveForTouchID: true,
    }, 45000).catch(() => null);
    if (!saved?.ok) message = "资料库已解锁。未能确认钥匙串保存结果，下次可使用主口令。";
  }
  await loadVault();
  showToast(message);
}

async function openOrRefreshVaultDocDiscovery() {
  if (!STATE.vault?.unlocked) return;
  if (!_VAULT_DISCOVERY_STATE) {
    _VAULT_DISCOVERY_STATE = {
      loading: false,
      error: "",
      query: "",
      includeCommonDirs: false,
      candidates: [],
      totalCandidates: 0,
      slotOverrides: {},
      importingTokens: {},
      importedTokens: {},
    };
  }
  await runVaultDocDiscovery();
}

async function runVaultDocDiscovery() {
  if (!STATE.vault?.unlocked) return;
  if (!_VAULT_DISCOVERY_STATE) {
    _VAULT_DISCOVERY_STATE = {
      loading: false,
      error: "",
      query: "",
      includeCommonDirs: false,
      candidates: [],
      totalCandidates: 0,
      slotOverrides: {},
      importingTokens: {},
      importedTokens: {},
    };
  }
  const qEl = document.getElementById("vaultDiscQuery");
  const cbEl = document.getElementById("vaultDiscCommonDirs");
  if (qEl) _VAULT_DISCOVERY_STATE.query = qEl.value || "";
  if (cbEl) _VAULT_DISCOVERY_STATE.includeCommonDirs = Boolean(cbEl.checked);
  const reqSeq = ++_vaultDiscoverySeq;
  _VAULT_DISCOVERY_STATE.loading = true;
  _VAULT_DISCOVERY_STATE.error = "";
  renderVault();
  if (STATE.vault?.unlocked) loadAutofillPreview();
  try {
    const j = await _vaultFetchJson("/api/vault/discover-docs", {
      method: "POST",
      headers: { "Content-Type": "application/json", ..._vaultOwnerAuthHeaders() },
      credentials: "same-origin",
      body: JSON.stringify({
        query: (_VAULT_DISCOVERY_STATE.query || "").trim() || null,
        include_common_dirs: Boolean(_VAULT_DISCOVERY_STATE.includeCommonDirs),
        limit: 20,
      }),
    });
    if (reqSeq !== _vaultDiscoverySeq || !_VAULT_DISCOVERY_STATE || !STATE.vault?.unlocked) return;
    _VAULT_DISCOVERY_STATE.candidates = Array.isArray(j && j.candidates) ? j.candidates : [];
    _VAULT_DISCOVERY_STATE.totalCandidates = Number((j && j.total_candidates) || _VAULT_DISCOVERY_STATE.candidates.length);
    _VAULT_DISCOVERY_STATE.slotOverrides = {};
    _VAULT_DISCOVERY_STATE.importingTokens = {};
    _VAULT_DISCOVERY_STATE.importedTokens = {};
  } catch (err) {
    if (reqSeq === _vaultDiscoverySeq && _VAULT_DISCOVERY_STATE) {
      _VAULT_DISCOVERY_STATE.error = _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : "扫描失败，请重试");
      _VAULT_DISCOVERY_STATE.candidates = [];
    }
  } finally {
    if (reqSeq === _vaultDiscoverySeq && _VAULT_DISCOVERY_STATE) {
      _VAULT_DISCOVERY_STATE.loading = false;
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    }
  }
}

async function importDiscoveredVaultDoc(candidateToken) {
  if (!candidateToken || !_VAULT_DISCOVERY_STATE || !STATE.vault?.unlocked) return;
  if (_VAULT_DISCOVERY_STATE.importingTokens[candidateToken]) return;
  const reqSeq = _vaultDiscoverySeq;
  const chosenSlot = _VAULT_DISCOVERY_STATE.slotOverrides[candidateToken] || null;
  _VAULT_DISCOVERY_STATE.importingTokens[candidateToken] = true;
  renderVault();
  if (STATE.vault?.unlocked) loadAutofillPreview();
  try {
    const j = await _vaultFetchJson("/api/vault/discover-docs/import", {
      method: "POST",
      headers: { "Content-Type": "application/json", ..._vaultOwnerAuthHeaders() },
      credentials: "same-origin",
      body: JSON.stringify({
        candidate_token: candidateToken,
        create_record: true,
        subject_id: STATE.vaultSubject || "self",
        ...(chosenSlot ? { slot: chosenSlot } : {}),
        access_tier: "approval_required",
      }),
    });
    if (reqSeq !== _vaultDiscoverySeq || !_VAULT_DISCOVERY_STATE || !STATE.vault?.unlocked) return;
    delete _VAULT_DISCOVERY_STATE.importingTokens[candidateToken];
    _VAULT_DISCOVERY_STATE.importedTokens[candidateToken] = true;
    const cand = (_VAULT_DISCOVERY_STATE.candidates || []).find(x => x.candidate_token === candidateToken);
    if (cand) cand.already_in_vault = true;
    await loadVault();
    if (j && j.status === "skipped_duplicate") {
      showToast("该证件照已在资料库中");
    } else {
      openVaultSaveConfirmModal("所选证件或图片已加密保存到本地 Vault。");
    }
  } catch (err) {
    if (reqSeq === _vaultDiscoverySeq && _VAULT_DISCOVERY_STATE) {
      delete _VAULT_DISCOVERY_STATE.importingTokens[candidateToken];
      renderVault();
      if (STATE.vault?.unlocked) loadAutofillPreview();
    }
    showToast("导入失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
  }
}

async function vaultLock(fullLock = false) {
  _vaultAutofillSeq += 1;
  _vaultDiscoverySeq += 1;
  _COPY_BUF = [];
  _VAULT_OWNER_TOKEN = "";
  _VAULT_AUDIT_ROWS = null;
  _VAULT_AUDIT_SHOW_PREVIEW = false;
  _VAULT_EDITING_REC = null;
  _VAULT_DISCOVERY_STATE = null;
  STATE.showVaultForm = false;
  STATE.vaultMasked = true;
  if (STATE.vault) STATE.vault.unlocked = false;
  _revokeAllVaultObjectUrls();
  const box = document.getElementById("autofillView");
  if (box) box.innerHTML = "";
  try {
    await _vaultFetchJson("/api/vault/lock", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ full_lock: Boolean(fullLock) }),
    });
  } catch (_) {
    showToast("锁定请求失败，请重试");
    return;
  }
  await loadVault();
  showToast("资料库已锁定");
}

async function _uploadSingleFileToRecord(recordId, file, opts = {}) {
  try {
    if (typeof FormData !== "undefined") {
      const fd = new FormData();
      fd.append("file", file, file.name || "attachment.bin");
      if (opts.slot) fd.append("slot", opts.slot);
      if (opts.label) fd.append("label", opts.label);
      if (opts.note) fd.append("note", opts.note);
      if (opts.access_tier) fd.append("access_tier", opts.access_tier);
      const r = await fetch(`/api/vault/record/${encodeURIComponent(recordId)}/attach`, {
        method: "POST",
        headers: _vaultOwnerAuthHeaders(),
        credentials: "same-origin",
        body: fd,
      });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        showToast("加密上传失败：" + _localizeVaultError(j.detail, `HTTP ${r.status}`));
        return false;
      }
      return true;
    }
    const dataUrl = await new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = () => reject(fr.error || new Error("读取文件失败"));
      fr.readAsDataURL(file);
    });
    const content_b64 = dataUrl.includes(",") ? dataUrl.split(",", 2)[1] : "";
    await _vaultFetchJson(`/api/vault/record/${encodeURIComponent(recordId)}/attach`, {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({
        filename: file.name,
        mime_type: file.type || "application/octet-stream",
        content_b64,
        slot: opts.slot || "custom",
        label: opts.label || "",
        note: opts.note || "",
        access_tier: opts.access_tier || "approval_required",
      }),
    });
    return true;
  } catch (err) {
    showToast("加密上传失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    return false;
  }
}

async function uploadVaultAtt(recordId, input) {
  if (!input.files || !input.files.length) return;
  const files = Array.from(input.files);
  let okCount = 0;
  try {
    for (const file of files) {
      const ok = await _uploadSingleFileToRecord(recordId, file, { slot: "custom" });
      if (ok) okCount += 1;
    }
    if (okCount > 0) {
      await loadVault();
      if (okCount === files.length) {
        openVaultSaveConfirmModal(okCount === 1 ? "原件已加密保存到本地 Vault。" : `已将 ${okCount} 份原件加密保存到本地 Vault。`);
      } else {
        showToast(`已加密保存 ${okCount} 个原件，${files.length - okCount} 个失败`);
      }
    }
  } finally {
    input.value = "";
  }
}

async function saveVaultAttachmentMeta(attId) {
  if (!attId || _VAULT_SAVING_ATT_META) return;
  const slot = document.getElementById(`vAttSlot_${attId}`)?.value || "custom";
  const label = (document.getElementById(`vAttLabel_${attId}`)?.value || "").trim();
  const access_tier = document.getElementById(`vAttTier_${attId}`)?.value || "approval_required";
  _VAULT_SAVING_ATT_META = true;
  try {
    await _vaultFetchJson(`/api/vault/attachment/${encodeURIComponent(attId)}`, {
      method: "PATCH",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify({ slot, label, access_tier }),
    });
    _VAULT_EDITING_ATT_ID = null;
    await loadVault();
    openVaultSaveConfirmModal("原件标注已加密保存到本地 Vault。");
  } catch (err) {
    showToast("更新标注失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : "网络异常"));
  } finally {
    _VAULT_SAVING_ATT_META = false;
  }
}

async function downloadVaultAttachment(url, filename = "attachment") {
  if (!url) return;
  try {
    const r = await fetch(url, { headers: _vaultOwnerAuthHeaders(), credentials: "same-origin" });
    if (!r.ok || typeof r.blob !== "function") {
      const j = await r.json().catch(() => ({}));
      showToast("下载原件失败：" + _localizeVaultError(j.detail, `HTTP ${r.status}`));
      return;
    }
    const blob = await r.blob();
    const objUrl = _createTrackedObjectUrl(blob);
    if (!objUrl) return;
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename || "attachment";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => _revokeTrackedObjectUrl(objUrl), 5000);
  } catch (err) {
    showToast("下载原件失败：" + _localizeVaultError(err && err.message));
  }
}

async function deleteVaultAttachment(attId, displayName = "") {
  if (!attId) return;
  if (!confirm(`确定删除加密原件「${displayName || attId}」并物理擦除密文？`)) return;
  const cached = _vaultThumbCache.get(attId);
  if (cached) {
    _revokeTrackedObjectUrl(cached);
    _vaultThumbCache.delete(attId);
  }
  try {
    await _vaultFetchJson(`/api/vault/attachment/${encodeURIComponent(attId)}`, {
      method: "DELETE",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
    });
  } catch (err) {
    showToast("删除原件失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    return;
  }
  if (_VAULT_EDITING_ATT_ID === attId) _VAULT_EDITING_ATT_ID = null;
  await loadVault();
  showToast("已删除并擦除加密原件");
}

async function replaceVaultAttachment(recordId, oldAttId, slot, label, input, accessTier = "approval_required", note = "") {
  if (!recordId || !oldAttId || !input.files || !input.files.length) return;
  const file = input.files[0];
  try {
    const ok = await _uploadSingleFileToRecord(recordId, file, {
      slot: slot || "custom",
      label: label || "",
      access_tier: accessTier || "approval_required",
      note: note || "",
    });
    if (!ok) return;
    const cached = _vaultThumbCache.get(oldAttId);
    if (cached) {
      _revokeTrackedObjectUrl(cached);
      _vaultThumbCache.delete(oldAttId);
    }
    let delOk = true;
    try {
      await _vaultFetchJson(`/api/vault/attachment/${encodeURIComponent(oldAttId)}`, {
        method: "DELETE",
        headers: _vaultOwnerHeaders(),
        credentials: "same-origin",
      });
    } catch (_) {
      delOk = false;
    }
    await loadVault();
    if (!delOk) {
      showToast(`已上传新原件 ${file.name}，但旧原件删除失败，请手动移除`);
      return;
    }
    openVaultSaveConfirmModal("新原件已加密保存到本地 Vault。");
  } finally {
    input.value = "";
  }
}

async function deleteVaultRec(recordId) {
  if (!confirm("确定删除该加密记录并擦除密文附件？")) return;
  try {
    await _vaultFetchJson(`/api/vault/record/${encodeURIComponent(recordId)}`, {
      method: "DELETE",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
    });
  } catch (err) {
    showToast("删除失败：" + _localizeVaultError(err && (err.detail || err.message), err && err.status ? `HTTP ${err.status}` : undefined));
    return;
  }
  await loadVault();
  showToast("已删除加密记录");
}

async function confirmVaultApiKeyProposal(proposalId, action = "create_new", targetRecordId = "") {
  if (!proposalId || _VAULT_BUSY_API_KEY_PROP[proposalId]) return;
  const lblEl = document.getElementById(`vapLbl_${proposalId}`);
  const hostsEl = document.getElementById(`vapHosts_${proposalId}`);
  const label = lblEl ? String(lblEl.value || "").trim() : "";
  const hasHostsInput = Boolean(hostsEl);
  const hostsRaw = hostsEl ? String(hostsEl.value || "").trim() : "";
  const allowedHosts = hostsRaw
    ? hostsRaw.split(/[,\n]+/).map(x => x.trim()).filter(Boolean)
    : [];
  _VAULT_BUSY_API_KEY_PROP[proposalId] = action || "create_new";
  renderVault();
  try {
    const body = { action: action === "rotate" ? "rotate" : "create_new" };
    if (targetRecordId) body.target_record_id = targetRecordId;
    if (label) body.label = label;
    if (hasHostsInput) body.allowed_hosts = allowedHosts;
    const j = await _vaultFetchJson(`/api/vault/api-key/proposals/${encodeURIComponent(proposalId)}/confirm`, {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
    delete _VAULT_BUSY_API_KEY_PROP[proposalId];
    await loadVault().catch(() => renderVault());
    if (j && j.status === "duplicate") {
      showToast(`该 API Key 已存在于「${j.existing_record_label || "Vault"}」，已跳过重复写入`);
      return;
    }
    const recLabel = (j && j.record && j.record.label) || label || "API Key";
    const preview = (j && j.masked_preview) ? `（${j.masked_preview}）` : "";
    const detail = (j && j.status === "rotated")
      ? `已原地轮换更新「${recLabel}」${preview}，按 T3 仅盲用加密保存，原内存候选已擦除。`
      : `已将「${recLabel}」${preview}按 T3 仅盲用加密存入 Vault，明文永不向 AI 暴露。`;
    openVaultSaveConfirmModal(detail);
  } catch (err) {
    delete _VAULT_BUSY_API_KEY_PROP[proposalId];
    if (err && err.status) {
      showToast("存入失败：" + _localizeVaultError(err.detail || err.message, `HTTP ${err.status}`));
      await loadVault().catch(() => renderVault());
    } else {
      renderVault();
      showToast("存入失败：无法连接本地 Raw Memory 服务");
    }
  } finally {
    if (_VAULT_BUSY_API_KEY_PROP[proposalId]) {
      delete _VAULT_BUSY_API_KEY_PROP[proposalId];
      renderVault();
    }
  }
}

async function dismissVaultApiKeyProposal(proposalId) {
  if (!proposalId || _VAULT_BUSY_API_KEY_PROP[proposalId]) return;
  _VAULT_BUSY_API_KEY_PROP[proposalId] = "dismiss";
  renderVault();
  try {
    await _vaultFetchJson(`/api/vault/api-key/proposals/${encodeURIComponent(proposalId)}/dismiss`, {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
    });
    delete _VAULT_BUSY_API_KEY_PROP[proposalId];
    await loadVault().catch(() => renderVault());
    showToast("已忽略并从内存擦除候选 API Key");
  } catch (r) {
    delete _VAULT_BUSY_API_KEY_PROP[proposalId];
    if (r && (r.status === 401 || r.status === 403)) {
      showToast("请先解锁资料库后再忽略候选 API Key：" + _localizeVaultError(r.detail || r.message, `HTTP ${r.status}`));
      await loadVault().catch(() => renderVault());
    } else if (r && r.status) {
      showToast("候选 API Key 已过期并清除");
      await loadVault().catch(() => renderVault());
    } else {
      renderVault();
      showToast("操作失败：无法连接本地 Raw Memory 服务");
    }
  } finally {
    if (_VAULT_BUSY_API_KEY_PROP[proposalId]) {
      delete _VAULT_BUSY_API_KEY_PROP[proposalId];
      renderVault();
    }
  }
}

async function syncVaultReceipts() {
  try {
    const res = await _vaultFetchJson("/api/vault/sync-receipts", {
      method: "POST",
      headers: _vaultOwnerHeaders(),
      credentials: "same-origin",
      maxRetries: 1,
    });
    showToast(`已同步脱敏索引 · 新增 ${res.created || 0} 条，已有 ${res.existing || 0} 条`);
  } catch (err) {
    console.error(err);
    showToast("同步脱敏索引失败：" + _localizeVaultError(err && (err.detail || err.message)));
  }
}
