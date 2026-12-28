(() => {
  "use strict";

  const API_ENDPOINT = "/api/v1/ui/nudges/github-star";
  const DEFAULT_REPO_URL = "https://github.com/rawmemory/raw-memory";
  const SESSION_STORAGE_KEY = "rm_star_nudge_sid";
  const CARD_ID = "starNudgeCard";
  const BODY_ACTIVE_CLASS = "has-star-nudge";
  const BOOT_DELAY_MS = 1400;

  const BLOCKING_SELECTORS = [
    "#onboardingOverlay",
    ".ob-overlay",
    ".modal-bg",
    ".modal",
    ".chub-preview-backdrop",
    "[role='dialog']",
    "dialog[open]",
    "#rmSilentErrorPrompt",
    ".rm-bug-prompt",
    ".toast.show.is-error",
    ".dc-err-banner",
    "[role='alert']",
  ].join(", ");

  const OBSERVED_OVERLAY_SELECTOR = [
    "#onboardingOverlay",
    ".ob-overlay",
    ".modal-bg",
    ".modal",
    ".chub-preview-backdrop",
    "dialog",
    "#toast",
  ].join(", ");

  let eligible = false;
  let resolved = false;
  let busy = false;
  let inFlight = null;
  let repoUrl = DEFAULT_REPO_URL;
  let cardEl = null;
  let observer = null;
  let syncTimer = null;
  let bootTimer = null;
  let lastResponse = null;

  function _safeRepoUrl(candidate) {
    const raw = String(candidate || "").trim();
    if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+(?:\/.*)?$/.test(raw)) {
      return raw;
    }
    return DEFAULT_REPO_URL;
  }

  function _getSessionId() {
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage) {
        const existing = sessionStorage.getItem(SESSION_STORAGE_KEY);
        if (existing && /^[A-Za-z0-9._-]{1,64}$/.test(existing)) {
          return existing;
        }
        const created = `s_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
        sessionStorage.setItem(SESSION_STORAGE_KEY, created);
        return created;
      }
    } catch (_) {
      // Ignore storage access errors in restricted contexts.
    }
    return "";
  }

  function _isElementVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.id === CARD_ID) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur.classList && cur.classList.contains("hidden")) return false;
      if (cur.hasAttribute && cur.hasAttribute("hidden")) return false;
      if (cur.getAttribute && cur.getAttribute("aria-hidden") === "true") return false;
      if (cur.style && (cur.style.display === "none" || cur.style.visibility === "hidden")) return false;
      cur = cur.parentElement;
    }
    try {
      if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
        const cs = window.getComputedStyle(el);
        if (cs && (cs.display === "none" || cs.visibility === "hidden")) return false;
      }
    } catch (_) {
      // Ignore JSDOM/style edge cases.
    }
    return true;
  }

  function _isUiBlocked() {
    if (typeof document === "undefined" || !document.body) return true;
    if (document.body.classList.contains("has-ob-open")) return true;
    if (typeof ONBOARDING_STATE !== "undefined" && ONBOARDING_STATE && ONBOARDING_STATE.open) return true;
    if (typeof PERM_PRIMER_STATE !== "undefined" && PERM_PRIMER_STATE && PERM_PRIMER_STATE.open) return true;
    if (typeof FEEDBACK_UI !== "undefined" && FEEDBACK_UI && FEEDBACK_UI.open) return true;
    if (typeof TELEMETRY_UI !== "undefined" && TELEMETRY_UI && TELEMETRY_UI.open) return true;
    if (
      typeof STATE !== "undefined"
      && STATE
      && (STATE.settingsModalOpen || STATE.updateModalOpen)
    ) {
      return true;
    }
    const candidates = document.querySelectorAll(BLOCKING_SELECTORS);
    for (let i = 0; i < candidates.length; i += 1) {
      if (_isElementVisible(candidates[i])) return true;
    }
    return false;
  }

  let domHooksBound = false;

  function _onDocumentActivity() {
    if (!eligible || resolved) return;
    _scheduleSync();
  }

  function _stopObserver() {
    if (syncTimer) {
      clearTimeout(syncTimer);
      syncTimer = null;
    }
    if (observer) {
      try {
        observer.disconnect();
      } catch (_) {}
      observer = null;
    }
    if (domHooksBound && typeof document !== "undefined") {
      document.removeEventListener("click", _onDocumentActivity, true);
      document.removeEventListener("keydown", _onDocumentActivity, true);
      domHooksBound = false;
    }
  }

  function _scheduleSync() {
    if (syncTimer) clearTimeout(syncTimer);
    syncTimer = setTimeout(() => {
      syncTimer = null;
      _syncVisibility();
    }, 50);
  }

  function _observeOverlays() {
    if (!observer || typeof document === "undefined" || !document.body) return;
    observer.observe(document.body, {
      attributes: true,
      attributeFilter: ["class"],
      childList: true,
    });
    const overlays = document.querySelectorAll(OBSERVED_OVERLAY_SELECTOR);
    for (let i = 0; i < overlays.length; i += 1) {
      observer.observe(overlays[i], {
        attributes: true,
        attributeFilter: ["class", "style", "hidden", "aria-hidden", "open"],
      });
    }
  }

  function _startObserver() {
    if (typeof document === "undefined" || !document.body) return;
    if (!domHooksBound) {
      document.addEventListener("click", _onDocumentActivity, true);
      document.addEventListener("keydown", _onDocumentActivity, true);
      domHooksBound = true;
    }
    if (observer || typeof MutationObserver !== "function") {
      return;
    }
    observer = new MutationObserver(() => {
      _scheduleSync();
    });
    _observeOverlays();
  }

  function _unmountCard() {
    if (typeof document !== "undefined" && document.body) {
      document.body.classList.remove(BODY_ACTIVE_CLASS);
    }
    if (cardEl && cardEl.parentNode) {
      cardEl.parentNode.removeChild(cardEl);
    }
    cardEl = null;
  }

  function _openExternalRepo(url) {
    const safeUrl = _safeRepoUrl(url);
    if (
      typeof hasNativeActionBridge === "function"
      && hasNativeActionBridge()
      && typeof callNativeAction === "function"
    ) {
      Promise.resolve(callNativeAction("openExternalUrl", { url: safeUrl }, 4000))
        .then((res) => {
          if (!res || !res.ok) {
            try {
              window.open(safeUrl, "_blank", "noopener,noreferrer");
            } catch (_) {}
          }
        })
        .catch(() => {
          try {
            window.open(safeUrl, "_blank", "noopener,noreferrer");
          } catch (_) {}
        });
      return;
    }
    try {
      window.open(safeUrl, "_blank", "noopener,noreferrer");
    } catch (_) {}
  }

  async function _handleAction(action) {
    if (busy || resolved) return;
    if (action !== "star" && action !== "later" && action !== "dismiss") return;

    busy = true;
    resolved = true;
    eligible = false;

    if (action === "star") {
      _openExternalRepo(repoUrl);
    }

    _unmountCard();
    _stopObserver();

    if (action === "star" && typeof showToast === "function") {
      showToast("感谢支持 Raw Memory 开源项目！");
    }

    try {
      const res = await fetch(API_ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      if (res && res.ok) {
        lastResponse = await res.json().catch(() => lastResponse);
      }
    } catch (_) {
      // Fail silently; card is already dismissed locally.
    } finally {
      busy = false;
    }
  }

  function _buildCard() {
    const existing = document.getElementById(CARD_ID);
    if (existing && existing.parentNode) {
      existing.parentNode.removeChild(existing);
    }
    const card = document.createElement("aside");
    card.id = CARD_ID;
    card.className = "star-nudge";
    card.setAttribute("role", "complementary");
    card.setAttribute("aria-label", "GitHub Star 引导");
    card.setAttribute("data-star-nudge", "1");
    card.innerHTML = [
      '<button type="button" class="star-nudge-close" data-star-nudge-action="dismiss" aria-label="关闭" title="不再提醒">',
      '  <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true">',
      '    <line x1="18" y1="6" x2="6" y2="18"></line>',
      '    <line x1="6" y1="6" x2="18" y2="18"></line>',
      "  </svg>",
      "</button>",
      '<div class="star-nudge-head">',
      '  <span class="star-nudge-star-ic" aria-hidden="true">',
      '    <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round">',
      '      <polygon points="12 2.6 14.95 8.58 21.55 9.54 16.77 14.19 17.9 20.76 12 17.66 6.1 20.76 7.23 14.19 2.45 9.54 9.05 8.58 12 2.6"></polygon>',
      "    </svg>",
      "  </span>",
      '  <h2 class="star-nudge-title">喜欢 Raw Memory 吗？</h2>',
      "</div>",
      '<p class="star-nudge-desc">Raw Memory 是开源项目，如果它今天帮到了你，GitHub 星标会帮助更多开发者找到它</p>',
      '<div class="star-nudge-actions">',
      '  <button type="button" class="star-nudge-btn star-nudge-btn--primary" data-star-nudge-action="star">',
      '    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true">',
      '      <polygon points="12 2.6 14.95 8.58 21.55 9.54 16.77 14.19 17.9 20.76 12 17.66 6.1 20.76 7.23 14.19 2.45 9.54 9.05 8.58 12 2.6"></polygon>',
      "    </svg>",
      "    <span>在 GitHub 上点击 Star</span>",
      "  </button>",
      '  <button type="button" class="star-nudge-btn star-nudge-btn--secondary" data-star-nudge-action="later">稍后</button>',
      "</div>",
    ].join("\n");

    card.addEventListener("click", (ev) => {
      const target = ev.target && ev.target.closest ? ev.target.closest("[data-star-nudge-action]") : null;
      if (!target || !card.contains(target)) return;
      ev.preventDefault();
      const action = target.getAttribute("data-star-nudge-action");
      if (action) {
        _handleAction(action);
      }
    });

    return card;
  }

  function _syncVisibility() {
    if (!eligible || resolved) {
      _unmountCard();
      return false;
    }
    if (_isUiBlocked()) {
      if (typeof document !== "undefined" && document.body) {
        document.body.classList.remove(BODY_ACTIVE_CLASS);
      }
      if (cardEl) {
        cardEl.classList.add("hidden");
        cardEl.classList.remove("is-visible");
      }
      return false;
    }
    if (!cardEl || !cardEl.isConnected) {
      cardEl = _buildCard();
      document.body.appendChild(cardEl);
    }
    cardEl.classList.remove("hidden");
    cardEl.classList.add("is-visible");
    document.body.classList.add(BODY_ACTIVE_CLASS);
    return true;
  }

  async function checkNow() {
    if (resolved) return lastResponse;
    if (inFlight) return inFlight;
    if (typeof fetch !== "function") return null;

    const sid = _getSessionId();
    const url = sid ? `${API_ENDPOINT}?session_id=${encodeURIComponent(sid)}` : API_ENDPOINT;

    inFlight = (async () => {
      try {
        const res = await fetch(url, { method: "GET" });
        if (!res || !res.ok) return null;
        const data = await res.json().catch(() => null);
        if (!data || typeof data !== "object") return null;
        lastResponse = data;
        repoUrl = _safeRepoUrl(data.repo_url);
        eligible = data.show === true;
        if (eligible) {
          _startObserver();
          _syncVisibility();
        } else {
          _unmountCard();
          _stopObserver();
        }
        return data;
      } catch (_) {
        return null;
      } finally {
        inFlight = null;
      }
    })();

    return inFlight;
  }

  function _scheduleBootCheck() {
    if (bootTimer) clearTimeout(bootTimer);
    bootTimer = setTimeout(() => {
      bootTimer = null;
      checkNow();
    }, BOOT_DELAY_MS);
  }

  if (typeof window !== "undefined") {
    window.__rmStarNudge = {
      checkNow,
      syncVisibility: _syncVisibility,
      isBlocked: _isUiBlocked,
      getState() {
        return {
          eligible,
          resolved,
          repoUrl,
          mounted: Boolean(cardEl && cardEl.isConnected),
          visible: Boolean(cardEl && cardEl.isConnected && !cardEl.classList.contains("hidden")),
          lastResponse,
        };
      },
    };
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", _scheduleBootCheck, { once: true });
    } else {
      _scheduleBootCheck();
    }
  }
})();
