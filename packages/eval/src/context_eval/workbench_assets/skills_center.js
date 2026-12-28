// ==================== Open Skills Library (Markdown Preview + 1-Click Copy + Bring-Your-Own-Skill) ====================
const SKILLS_CENTER_STATE = {
  loaded: false,
  loading: false,
  skillsDir: "",
  items: [],
  connectedClients: [],
  selectedId: "context-curator",
  query: "",
  mode: "preview", // "preview" | "edit" | "create"
  draftMarkdown: "",
  editingItem: null,
  loadError: false,
  editError: "",
  saving: false,
  syncing: false,
  createSlug: "",
  createSlugDirty: false,
  createMarkdown: "",
  codeBlocks: [],
};

const _SKC_FM_KEY_LABELS = {
  name: "标识",
  title: "名称",
  description: "用途说明",
  summary: "简介",
  version: "版本",
  default_goal: "默认整理目标",
  model_policy: "模型策略",
  triggers: "适用场景",
  tags: "标签",
  author: "作者",
  license: "协议",
  scope: "作用范围",
  globs: "匹配路径",
  alwaysApply: "始终生效",
  always_apply: "始终生效",
};

function _skcFrontmatterKeyLabel(key) {
  const k = String(key || "").trim();
  if (!k) return "";
  return _SKC_FM_KEY_LABELS[k] || _SKC_FM_KEY_LABELS[k.toLowerCase()] || k;
}

const _NEW_SKILL_STARTER = `---
name: my-custom-skill
description: 用一句话说明这个 Skill 帮 AI 做什么、什么时候触发。
---

# 我的自定义 Skill

当用户提到相关场景时，按以下步骤执行：

1. 先按需调用 \`raw-memory recall "<关键词>" --budget 800\` 获取个人背景。
2. 输出保持简洁直接，优先给出可执行的结论与下一步。
`;

function _skcFmtApiErr(detail, fallback) {
  if (!detail) return fallback;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((d) => (d && typeof d === "object" ? d.msg || JSON.stringify(d) : String(d)))
      .filter(Boolean);
    return msgs.length ? msgs.join("；") : fallback;
  }
  return String(detail);
}

async function _skcCopyText(text, successMsg) {
  const val = String(text || "");
  if (!val) {
    showToast("没有可复制的内容");
    return false;
  }
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(val);
      showToast(successMsg || "已复制到剪贴板");
      return true;
    }
  } catch (_) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = val;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    showToast(successMsg || "已复制到剪贴板");
    return true;
  } catch (_) {
    showToast("复制失败，请手动选中复制");
    return false;
  }
}

let _skcLoadSeq = 0;
let _skcImportSeq = 0;
let _skcLoadAbortCtrl = null;

async function _skcFetchJson(url, opts) {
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
      ? body.detail || body.error || body.message
      : "";
    const err = new Error(detail ? `HTTP ${res ? res.status : 0}: ${_skcFmtApiErr(detail, "")}` : `HTTP ${res ? res.status : 0}`);
    err.status = res ? Number(res.status || 0) : 0;
    err.detail = typeof detail === "string" ? detail : _skcFmtApiErr(detail, "");
    err.body = body;
    throw err;
  }
  return res.json();
}

function _skcErrDetail(err, fallback) {
  if (err && err.body && err.body.detail !== undefined) {
    return _skcFmtApiErr(err.body.detail, fallback);
  }
  if (err && err.detail) return _skcFmtApiErr(err.detail, fallback);
  if (err && err.message) return String(err.message);
  return fallback;
}

async function loadSkillsLibrary(force = false) {
  if (SKILLS_CENTER_STATE.loading && !force) return SKILLS_CENTER_STATE.items;
  if (typeof fetchJsonChecked !== "function" && typeof fetch !== "function") return SKILLS_CENTER_STATE.items;
  const seq = ++_skcLoadSeq;
  if (_skcLoadAbortCtrl) {
    try { _skcLoadAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _skcLoadAbortCtrl = ctrl;
  SKILLS_CENTER_STATE.loading = true;
  try {
    const data = await _skcFetchJson("/api/v1/skills", ctrl ? { signal: ctrl.signal } : {});
    if (seq !== _skcLoadSeq) return SKILLS_CENTER_STATE.items;
    if (data?.ok === false || !Array.isArray(data?.items)) throw new Error("无法读取技能列表");
    SKILLS_CENTER_STATE.loadError = false;
    SKILLS_CENTER_STATE.items = data.items;
    SKILLS_CENTER_STATE.skillsDir = String(data.skills_dir || "");
    SKILLS_CENTER_STATE.connectedClients = Array.isArray(data.connected_clients) ? data.connected_clients : [];
    SKILLS_CENTER_STATE.loaded = true;
    if (
      SKILLS_CENTER_STATE.mode !== "edit" && SKILLS_CENTER_STATE.items.length
      && !SKILLS_CENTER_STATE.items.some((x) => x && x.id === SKILLS_CENTER_STATE.selectedId)
    ) {
      SKILLS_CENTER_STATE.selectedId = SKILLS_CENTER_STATE.items[0].id;
    }
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _skcLoadSeq) return SKILLS_CENTER_STATE.items;
    SKILLS_CENTER_STATE.loadError = true;
    if (force) showToast("加载 Skills 列表失败：" + _skcErrDetail(err, "加载失败"));
  } finally {
    if (seq === _skcLoadSeq) {
      SKILLS_CENTER_STATE.loading = false;
      if (_skcLoadAbortCtrl === ctrl) _skcLoadAbortCtrl = null;
      if (STATE.tab === "agents" && typeof renderAgents === "function") {
        renderAgents();
      }
      if (typeof ONBOARDING_STATE !== "undefined" && ONBOARDING_STATE && ONBOARDING_STATE.open && typeof renderOnboardingOverlay === "function") {
        renderOnboardingOverlay();
      }
    }
  }
  return SKILLS_CENTER_STATE.items;
}

function openSkillsCenter(skillId) {
  const chub = typeof _getChubState === "function" ? _getChubState() : null;
  if (chub) chub.tab = "skills";
  if (skillId && SKILLS_CENTER_STATE.mode === "preview") {
    SKILLS_CENTER_STATE.selectedId = String(skillId);
    SKILLS_CENTER_STATE.mode = "preview";
  }
  if (!SKILLS_CENTER_STATE.loaded) {
    loadSkillsLibrary(false);
  }
  if (typeof switchTab === "function") {
    switchTab("agents");
  }
  if (typeof renderAgents === "function") {
    renderAgents();
  }
}

function _getSelectedSkillItem() {
  if (SKILLS_CENTER_STATE.mode === "edit") return SKILLS_CENTER_STATE.editingItem;
  const list = SKILLS_CENTER_STATE.items || [];
  return list.find((x) => x && x.id === SKILLS_CENTER_STATE.selectedId) || list[0] || null;
}

function _renderInlineMarkdownSafe(rawText) {
  // Strip NUL bytes up front so untrusted text can never collide with internal placeholders
  let s = String(rawText || "").replace(/\u0000/g, "");
  const placeholders = [];
  const stash = (html) => {
    const idx = placeholders.length;
    placeholders.push(html);
    return `\u0000PH${idx}\u0000`;
  };
  const restore = (str) => str.replace(/\u0000PH(\d+)\u0000/g, (_m, idx) => placeholders[Number(idx)] || "");
  const formatPlainInline = (txt) => {
    let out = esc(txt);
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[\s(（])\*([^*\n]+)\*(?=[\s)）.,，。;:!?]|$)/g, "$1<em>$2</em>");
    return restore(out);
  };
  // 1. Stash inline code spans first (escaped strictly once) so formatting/links never inspect inside code
  s = s.replace(/`([^`]+)`/g, (_m, inner) => stash(`<code class="skc-inline-code">${esc(inner)}</code>`));
  // 2. Stash safe external links from raw text BEFORE escaping so '&' in URLs is escaped strictly once
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)<>'"\u0000`]+)\)/g, (_m, label, url) => {
    const safeUrl = typeof safeExternalUrl === "function" ? safeExternalUrl(url) : url;
    if (!safeUrl || !/^https?:\/\//i.test(safeUrl) || /["'<>`\u0000]/.test(safeUrl)) return label;
    const renderedLabel = formatPlainInline(label);
    return stash(`<a class="skc-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${renderedLabel}</a>`);
  });
  // 3. Escape remaining plain text, apply bold/italic, and restore all stashed inline elements
  return formatPlainInline(s);
}

function renderSkillMarkdownSafe(markdownBody) {
  const lines = String(markdownBody || "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  SKILLS_CENTER_STATE.codeBlocks = [];

  let i = 0;
  let inList = ""; // "ul" | "ol" | ""
  const closeList = () => {
    if (inList) {
      out.push(`</${inList}>`);
      inList = "";
    }
  };
  const isHrLine = (t) => /^(-{3,}|\*{3,}|_{3,})$/.test(t);
  const isTableStartAt = (idx) => (
    idx + 1 < lines.length
    && lines[idx].trim().includes("|")
    && lines[idx + 1].includes("-")
    && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[idx + 1])
  );

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      closeList();
      i += 1;
      continue;
    }

    // Fenced code block (dedent common leading whitespace on indented blocks under lists)
    if (trimmed.startsWith("```")) {
      closeList();
      const fenceIndent = (line.match(/^[ \t]*/) || [""])[0].length;
      const lang = trimmed.slice(3).trim().slice(0, 24);
      const buf = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      const nonEmptyIndents = buf
        .filter((ln) => ln.trim().length > 0)
        .map((ln) => (ln.match(/^[ \t]*/) || [""])[0].length);
      const stripLen = fenceIndent > 0 && nonEmptyIndents.length ? Math.min(...nonEmptyIndents) : 0;
      const codeStr = stripLen > 0
        ? buf.map((ln) => {
            if (!ln.trim()) return "";
            const lead = (ln.match(/^[ \t]*/) || [""])[0].length;
            return ln.slice(Math.min(stripLen, lead));
          }).join("\n")
        : buf.join("\n");
      const blockIdx = SKILLS_CENTER_STATE.codeBlocks.length;
      SKILLS_CENTER_STATE.codeBlocks.push(codeStr);
      out.push(`
        <div class="skc-code-wrap">
          <div class="skc-code-head">
            <span class="mono">${esc(lang || "text")}</span>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact skc-mini-copy" data-skc-action="copy-code-block" data-code-idx="${blockIdx}">复制代码</button>
          </div>
          <pre class="skc-code-pre"><code>${esc(codeStr)}</code></pre>
        </div>
      `);
      continue;
    }

    // Horizontal rule
    if (isHrLine(trimmed)) {
      closeList();
      out.push(`<hr class="skc-hr" />`);
      i += 1;
      continue;
    }

    // Headings (H1-H6)
    const hMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (hMatch) {
      closeList();
      const lvl = hMatch[1].length;
      const tag = lvl === 1 ? "h2" : (lvl === 2 ? "h3" : (lvl === 3 ? "h4" : (lvl === 4 ? "h5" : "h6")));
      out.push(`<${tag} class="skc-md-h${lvl}">${_renderInlineMarkdownSafe(hMatch[2])}</${tag}>`);
      i += 1;
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      closeList();
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      out.push(`<blockquote class="skc-md-quote">${qLines.map(_renderInlineMarkdownSafe).join("<br />")}</blockquote>`);
      continue;
    }

    // Ordered list (preserve explicit numbering via start="N" across code blocks / sub-bullets)
    const olMatch = trimmed.match(/^(\d+)[.)]\s+(.+)$/);
    if (olMatch) {
      const startNum = parseInt(olMatch[1], 10);
      if (inList !== "ol") {
        closeList();
        inList = "ol";
        const startAttr = Number.isFinite(startNum) && startNum > 1 ? ` start="${startNum}"` : "";
        out.push(`<ol class="skc-md-ol"${startAttr}>`);
      }
      out.push(`<li>${_renderInlineMarkdownSafe(olMatch[2])}</li>`);
      i += 1;
      continue;
    }

    // Unordered list
    const ulMatch = trimmed.match(/^[-*+]\s+(.+)$/);
    if (ulMatch) {
      if (inList !== "ul") {
        closeList();
        inList = "ul";
        out.push(`<ul class="skc-md-ul">`);
      }
      out.push(`<li>${_renderInlineMarkdownSafe(ulMatch[1])}</li>`);
      i += 1;
      continue;
    }

    // Markdown table (simple GFM pipe rows)
    if (isTableStartAt(i)) {
      closeList();
      const parseCells = (row) => row.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
      const headers = parseCells(lines[i]);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        bodyRows.push(parseCells(lines[i]));
        i += 1;
      }
      out.push(`
        <div class="skc-table-wrap">
          <table class="skc-md-table">
            <thead><tr>${headers.map((h) => `<th>${_renderInlineMarkdownSafe(h)}</th>`).join("")}</tr></thead>
            <tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${_renderInlineMarkdownSafe(c)}</td>`).join("")}</tr>`).join("")}</tbody>
          </table>
        </div>
      `);
      continue;
    }

    // Regular paragraph (coalesce consecutive plain lines, breaking at any block boundary)
    closeList();
    const pLines = [trimmed];
    i += 1;
    while (i < lines.length) {
      const nextTrim = lines[i].trim();
      if (
        !nextTrim
        || /^#{1,6}\s+/.test(nextTrim)
        || nextTrim.startsWith(">")
        || nextTrim.startsWith("```")
        || isHrLine(nextTrim)
        || /^[-*+]\s+/.test(nextTrim)
        || /^\d+[.)]\s+/.test(nextTrim)
        || isTableStartAt(i)
      ) {
        break;
      }
      pLines.push(nextTrim);
      i += 1;
    }
    out.push(`<p class="skc-md-p">${pLines.map(_renderInlineMarkdownSafe).join("<br />")}</p>`);
  }
  closeList();
  return out.join("\n");
}

async function _saveEditedSkill() {
  if (SKILLS_CENTER_STATE.saving || SKILLS_CENTER_STATE.mode !== "edit") return;
  const item = _getSelectedSkillItem();
  if (!item) return;
  const ta = document.getElementById("skc_edit_ta");
  const md = ta ? String(ta.value || "").trim() : String(SKILLS_CENTER_STATE.draftMarkdown || "").trim();
  if (md.length < 10) {
    showToast("Skill 内容过短（至少 10 个字符）");
    return;
  }
  SKILLS_CENTER_STATE.editError = "";
  SKILLS_CENTER_STATE.saving = true;
  if (typeof renderAgents === "function") renderAgents();
  try {
    const data = await _skcFetchJson(`/api/v1/skills/${encodeURIComponent(item.id)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ markdown: md, expected_markdown: item.raw_markdown }),
    });
    SKILLS_CENTER_STATE.mode = "preview";
    SKILLS_CENTER_STATE.editingItem = null;
    SKILLS_CENTER_STATE.draftMarkdown = "";
    showToast(`已保存到本机 · ${item.id}/SKILL.md`);
    if (item.id === "context-curator") {
      const freshMd = String((data && data.skill && data.skill.raw_markdown) || md);
      if (typeof DREAM_CTRL_STATE !== "undefined" && DREAM_CTRL_STATE) {
        DREAM_CTRL_STATE.skillMarkdown = freshMd;
      }
      const dcTa = document.getElementById("dc_skill_editor_ta");
      if (dcTa) dcTa.value = freshMd;
    }
    await Promise.all([
      loadSkillsLibrary(true),
      typeof loadDreamControlStatus === "function" ? loadDreamControlStatus(true) : Promise.resolve(),
      item.id === "context-curator" && typeof loadDreamCuratorSkill === "function"
        ? loadDreamCuratorSkill(true)
        : Promise.resolve(),
    ]);
  } catch (err) {
    SKILLS_CENTER_STATE.editError = _skcErrDetail(err, "保存失败");
  } finally {
    SKILLS_CENTER_STATE.saving = false;
    if (typeof renderAgents === "function") renderAgents();
  }
}

async function _createImportedSkill() {
  if (SKILLS_CENTER_STATE.saving) return;
  const slugEl = document.getElementById("skc_create_slug");
  const ta = document.getElementById("skc_create_ta");
  const slug = slugEl ? String(slugEl.value || "").trim() : String(SKILLS_CENTER_STATE.createSlug || "").trim();
  const md = ta ? String(ta.value || "").trim() : String(SKILLS_CENTER_STATE.createMarkdown || "").trim();
  if (md.length < 10) {
    showToast("请输入或导入完整的 Markdown 内容（至少 10 个字符）");
    return;
  }
  SKILLS_CENTER_STATE.createSlug = slug;
  SKILLS_CENTER_STATE.createMarkdown = md;
  SKILLS_CENTER_STATE.saving = true;
  if (typeof renderAgents === "function") renderAgents();
  try {
    const data = await _skcFetchJson("/api/v1/skills", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ slug: slug || null, markdown: md }),
    });
    const createdId = (data && data.skill && data.skill.id) || slug;
    SKILLS_CENTER_STATE.selectedId = createdId;
    SKILLS_CENTER_STATE.mode = "preview";
    SKILLS_CENTER_STATE.createSlug = "";
    SKILLS_CENTER_STATE.createSlugDirty = false;
    SKILLS_CENTER_STATE.createMarkdown = "";
    showToast(`已添加自定义 Skill：${createdId}`);
    await loadSkillsLibrary(true);
  } catch (err) {
    showToast("创建失败：" + _skcErrDetail(err, "创建失败"));
  } finally {
    SKILLS_CENTER_STATE.saving = false;
    if (typeof renderAgents === "function") renderAgents();
  }
}

async function _resetSelectedSkill() {
  if (SKILLS_CENTER_STATE.saving) return;
  const item = _getSelectedSkillItem();
  if (!item || !item.can_reset) return;
  SKILLS_CENTER_STATE.saving = true;
  if (typeof renderAgents === "function") renderAgents();
  try {
    const data = await _skcFetchJson(`/api/v1/skills/${encodeURIComponent(item.id)}/reset`, { method: "POST" });
    SKILLS_CENTER_STATE.mode = "preview";
    showToast(`已将 ${item.id} 恢复为系统默认`);
    if (item.id === "context-curator") {
      const freshMd = String((data && data.skill && data.skill.raw_markdown) || "");
      if (typeof DREAM_CTRL_STATE !== "undefined" && DREAM_CTRL_STATE) {
        DREAM_CTRL_STATE.skillMarkdown = freshMd;
      }
      const dcTa = document.getElementById("dc_skill_editor_ta");
      if (dcTa) dcTa.value = freshMd;
    }
    await Promise.all([
      loadSkillsLibrary(true),
      typeof loadDreamControlStatus === "function" ? loadDreamControlStatus(true) : Promise.resolve(),
      item.id === "context-curator" && typeof loadDreamCuratorSkill === "function"
        ? loadDreamCuratorSkill(true)
        : Promise.resolve(),
    ]);
  } catch (err) {
    showToast("恢复默认失败：" + _skcErrDetail(err, "恢复默认失败"));
  } finally {
    SKILLS_CENTER_STATE.saving = false;
    if (typeof renderAgents === "function") renderAgents();
  }
}

async function _deleteSelectedCustomSkill() {
  if (SKILLS_CENTER_STATE.saving) return;
  const item = _getSelectedSkillItem();
  if (!item || !item.can_delete) return;
  SKILLS_CENTER_STATE.saving = true;
  if (typeof renderAgents === "function") renderAgents();
  try {
    await _skcFetchJson(`/api/v1/skills/${encodeURIComponent(item.id)}`, { method: "DELETE" });
    SKILLS_CENTER_STATE.mode = "preview";
    SKILLS_CENTER_STATE.selectedId = "context-curator";
    showToast(`已删除自定义 Skill：${item.id}`);
    await loadSkillsLibrary(true);
  } catch (err) {
    showToast("删除失败：" + _skcErrDetail(err, "删除失败"));
  } finally {
    SKILLS_CENTER_STATE.saving = false;
    if (typeof renderAgents === "function") renderAgents();
  }
}

async function _syncAllSkillsToAgents() {
  if (SKILLS_CENTER_STATE.syncing) return;
  const currentItem = _getSelectedSkillItem();
  const currentSlug = currentItem ? String(currentItem.id || "") : "";
  SKILLS_CENTER_STATE.syncing = true;
  if (typeof renderAgents === "function") renderAgents();
  try {
    const data = await _skcFetchJson("/api/v1/skills/sync-agents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(currentSlug ? { slug: currentSlug } : {}),
    });
    const syncedArr = Array.isArray(data.synced) ? data.synced : [];
    const singleCnt = typeof data.single_mode_agents === "number"
      ? data.single_mode_agents
      : syncedArr.filter((x) => x && x.mode === "single").length;
    const allCnt = typeof data.all_mode_agents === "number"
      ? data.all_mode_agents
      : syncedArr.filter((x) => x && x.mode === "all").length;
    const reqSynced = typeof data.requested_slug_synced === "boolean"
      ? data.requested_slug_synced
      : (currentSlug
        ? (currentSlug === "raw-memory" ? syncedArr.length > 0 : allCnt > 0)
        : null);
    let toastMsg = data.message || "已同步到已连接 AI";
    if (currentSlug && reqSynced === false && singleCnt > 0) {
      toastMsg = `已同步 raw-memory 到 ${singleCnt} 个单 Skill 模式 AI 客户端（${currentSlug} 仅在本机生效）`;
    } else if (currentSlug && reqSynced === true && singleCnt > 0 && allCnt > 0 && currentSlug !== "raw-memory") {
      toastMsg = `已将 ${currentSlug} 同步到 ${allCnt} 个全量模式 AI 客户端（另 ${singleCnt} 个单 Skill 模式仅同步 raw-memory）`;
    }
    showToast(toastMsg);
    await loadSkillsLibrary(true);
    if (typeof loadAgents === "function") loadAgents();
  } catch (err) {
    showToast("同步失败：" + _skcErrDetail(err, "同步失败"));
  } finally {
    SKILLS_CENTER_STATE.syncing = false;
    if (typeof renderAgents === "function") renderAgents();
  }
}

function handleSkillsCenterClick(actBtn) {
  const act = actBtn.dataset.skcAction || "";
  if (["select-skill", "start-create"].includes(act) && SKILLS_CENTER_STATE.mode !== "preview") return;
  if (act === "select-skill") {
    const sid = actBtn.dataset.skillId || "";
    if (sid) {
      SKILLS_CENTER_STATE.selectedId = sid;
      SKILLS_CENTER_STATE.mode = "preview";
      if (typeof renderAgents === "function") renderAgents();
      document.querySelector(".skc-rail-row.on")?.focus({preventScroll: true});
      if (window.matchMedia?.("(max-width: 900px)").matches) {
        document.querySelector(".skc-doc-pane")?.scrollIntoView?.({block:"start"});
      }
    }
  } else if (act === "set-mode") {
    const nextMode = actBtn.dataset.mode || "preview";
    const item = _getSelectedSkillItem();
    if (SKILLS_CENTER_STATE.saving) return;
    SKILLS_CENTER_STATE.editError = "";
    SKILLS_CENTER_STATE.editingItem = nextMode === "edit" ? item : null;
    SKILLS_CENTER_STATE.draftMarkdown = String(SKILLS_CENTER_STATE.editingItem?.raw_markdown || "");
    SKILLS_CENTER_STATE.mode = nextMode;
    if (typeof renderAgents === "function") renderAgents();
    document.querySelector(nextMode === "edit" ? "#skc_edit_ta" : '.skc-doc-bar [data-mode="edit"]')?.focus();
  } else if (act === "start-create") {
    SKILLS_CENTER_STATE.mode = "create";
    if (!SKILLS_CENTER_STATE.createMarkdown) {
      SKILLS_CENTER_STATE.createMarkdown = _NEW_SKILL_STARTER;
    }
    if (typeof renderAgents === "function") renderAgents();
    document.getElementById("skc_create_slug")?.focus();
  } else if (act === "cancel-create") {
    _skcImportSeq++;
    SKILLS_CENTER_STATE.mode = "preview";
    SKILLS_CENTER_STATE.createSlug = "";
    SKILLS_CENTER_STATE.createSlugDirty = false;
    SKILLS_CENTER_STATE.createMarkdown = "";
    if (typeof renderAgents === "function") renderAgents();
  } else if (act === "pick-import-file") {
    const inp = document.getElementById("skc_import_file");
    if (inp) inp.click();
  } else if (act === "copy-markdown") {
    const item = _getSelectedSkillItem();
    if (item) _skcCopyText(item.raw_markdown || "", `已复制 ${item.id}/SKILL.md，可直接粘贴到任意 AI 工具`);
  } else if (act === "copy-path") {
    const item = _getSelectedSkillItem();
    if (item && item.source_path) _skcCopyText(item.source_path, "已复制本地 SKILL.md 文件路径");
  } else if (act === "copy-skills-dir") {
    if (SKILLS_CENTER_STATE.skillsDir) _skcCopyText(SKILLS_CENTER_STATE.skillsDir, "已复制本地 Skills 目录路径");
  } else if (act === "copy-code-block") {
    const idx = Number(actBtn.dataset.codeIdx || -1);
    if (idx >= 0 && SKILLS_CENTER_STATE.codeBlocks[idx] !== undefined) {
      _skcCopyText(SKILLS_CENTER_STATE.codeBlocks[idx], "已复制代码块");
    }
  } else if (act === "download-md") {
    const item = _getSelectedSkillItem();
    if (item) {
      // Use anchor download click so native macOS WKWebView invokes WKDownload save panel instead of bouncing to Safari
      const a = document.createElement("a");
      a.href = `/api/v1/skills/${encodeURIComponent(item.id)}/download`;
      a.download = `${item.id}-SKILL.md`;
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    }
  } else if (act === "save-edit") {
    _saveEditedSkill();
  } else if (act === "create-save") {
    _createImportedSkill();
  } else if (act === "reset-skill") {
    _resetSelectedSkill();
  } else if (act === "delete-skill") {
    _deleteSelectedCustomSkill();
  } else if (act === "sync-agents") {
    _syncAllSkillsToAgents();
  }
}

function handleSkillsCenterInput(el) {
  const kind = el.getAttribute("data-skc-input") || "";
  if (kind === "search") {
    SKILLS_CENTER_STATE.query = String(el.value || "");
    if (typeof renderAgents === "function") renderAgents();
    const nextInp = document.querySelector('[data-skc-input="search"]');
    if (nextInp && typeof nextInp.focus === "function") {
      nextInp.focus();
      const len = nextInp.value.length;
      if (typeof nextInp.setSelectionRange === "function") nextInp.setSelectionRange(len, len);
    }
  } else if (kind === "edit-md") {
    SKILLS_CENTER_STATE.draftMarkdown = String(el.value || "");
  } else if (kind === "create-slug") {
    SKILLS_CENTER_STATE.createSlug = String(el.value || "");
    SKILLS_CENTER_STATE.createSlugDirty = Boolean(SKILLS_CENTER_STATE.createSlug.trim());
  } else if (kind === "create-md") {
    SKILLS_CENTER_STATE.createMarkdown = String(el.value || "");
  }
}

function handleSkillsCenterFileChange(inputEl) {
  const file = inputEl && inputEl.files && inputEl.files[0];
  if (!file) return;
  const seq = ++_skcImportSeq;
  const draft = SKILLS_CENTER_STATE.createMarkdown;
  const reader = new FileReader();
  reader.onload = () => {
    if (seq !== _skcImportSeq || SKILLS_CENTER_STATE.mode !== "create"
        || SKILLS_CENTER_STATE.saving || draft !== SKILLS_CENTER_STATE.createMarkdown) return;
    const text = String(reader.result || "");
    SKILLS_CENTER_STATE.createMarkdown = text;
    if (!SKILLS_CENTER_STATE.createSlugDirty || !SKILLS_CENTER_STATE.createSlug) {
      const base = String(file.name || "")
        .replace(/\.md$/i, "")
        .replace(/\.markdown$/i, "")
        .replace(/\.txt$/i, "")
        .replace(/[-_]?skill$/i, "")
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "-")
        .replace(/^[-_]+|[-_]+$/g, "")
        .slice(0, 48);
      if (base && /^[a-z0-9]/.test(base)) {
        SKILLS_CENTER_STATE.createSlug = base;
      } else {
        SKILLS_CENTER_STATE.createSlug = "";
      }
      SKILLS_CENTER_STATE.createSlugDirty = false;
    }
    showToast(`已载入 ${file.name}，确认后点击「保存并添加」即可`);
    if (typeof renderAgents === "function") renderAgents();
  };
  reader.onerror = () => {
    if (seq === _skcImportSeq && SKILLS_CENTER_STATE.mode === "create") showToast("文件读取失败，原草稿已保留");
  };
  reader.readAsText(file, "utf-8");
  try { inputEl.value = ""; } catch (_) {}
}

function renderSkillsCenterTabHtml() {
  if (!SKILLS_CENTER_STATE.loaded && !SKILLS_CENTER_STATE.loading && !SKILLS_CENTER_STATE.loadError) {
    loadSkillsLibrary(false);
  }
  const allItems = SKILLS_CENTER_STATE.items || [];
  const stale = SKILLS_CENTER_STATE.loadError;
  const retry = '<div class="ag-empty" role="alert">无法更新技能列表，请刷新重试。</div>';
  if (!SKILLS_CENTER_STATE.loaded && !allItems.length) {
    return stale ? retry : '<div class="empty md-surface-card" role="status">正在加载技能…</div>';
  }

  const q = String(SKILLS_CENTER_STATE.query || "").trim().toLowerCase();
  const filtered = q
    ? allItems.filter((sk) => {
        const hay = `${sk.id || ""} ${sk.name || ""} ${sk.title || ""} ${sk.summary || ""} ${sk.description || ""}`.toLowerCase();
        return hay.includes(q);
      })
    : allItems;
  const builtins = filtered.filter((x) => x.kind === "builtin");
  const customs = filtered.filter((x) => x.kind === "custom");
  const selected = _getSelectedSkillItem();
  const mode = SKILLS_CENTER_STATE.mode || "preview";

  const renderRailRow = (sk) => {
    const isSel = mode !== "create" && selected && selected.id === sk.id;
    const title = sk.title || sk.name || sk.id;
    return `
      <button type="button" class="skc-rail-row ${isSel ? "on" : ""}" data-skc-action="select-skill"
        data-skill-id="${esc(sk.id)}" aria-pressed="${Boolean(isSel)}" ${mode !== "preview" || SKILLS_CENTER_STATE.saving ? "disabled" : ""}>
        <span class="skc-rr-name">${esc(title)}</span>
        <span class="skc-rr-sub" title="${esc(sk.summary || "")}">${esc(title !== sk.id ? sk.id : sk.summary || sk.description || "")}</span>
      </button>`;
  };

  let rightPaneHtml = "";
  if (mode === "create") {
    rightPaneHtml = `
      <div class="skc-doc-bar">
        <div class="skc-doc-crumb">
          <strong class="skc-doc-filename is-create-title">新建 / 导入自定义 Skill</strong>
        </div>
        <div class="skc-doc-actions">
          <input id="skc_import_file" type="file" accept=".md,.markdown,.txt" class="hidden" data-skc-file="import" />
          <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="pick-import-file" ${SKILLS_CENTER_STATE.saving ? "disabled" : ""}>导入本地 .md 文件</button>
        </div>
      </div>
      <div class="skc-create-body">
        <div class="skc-create-slug-row">
          <label for="skc_create_slug">英文标识（留空使用 <code>name</code>）</label>
          <input id="skc_create_slug" type="text" ${SKILLS_CENTER_STATE.saving ? "readonly" : ""} data-skc-input="create-slug" value="${esc(SKILLS_CENTER_STATE.createSlug || "")}" placeholder="例如：weekly-product-digest" />
        </div>
        <div class="skc-editor-box">
          <div class="skc-ed-bar">
            <span>Markdown 原文</span>
            <span class="mono">skills/&lt;name&gt;/SKILL.md</span>
          </div>
          <textarea id="skc_create_ta" aria-label="技能内容" ${SKILLS_CENTER_STATE.saving ? "readonly" : ""} class="skc-editor-ta" data-skc-input="create-md" spellcheck="false">${esc(SKILLS_CENTER_STATE.createMarkdown ?? _NEW_SKILL_STARTER)}</textarea>
        </div>
        <div class="skc-edit-foot">
          <div class="skc-muted-lbl">仅保存到本机</div>
          <div style="display:flex;gap:8px;">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="cancel-create" ${SKILLS_CENTER_STATE.saving ? "disabled" : ""}>取消</button>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-skc-action="create-save" ${SKILLS_CENTER_STATE.saving ? "disabled" : ""}>${SKILLS_CENTER_STATE.saving ? "保存中…" : "保存并添加"}</button>
          </div>
        </div>
      </div>
    `;
  } else if (selected) {
    const syncedList = Array.isArray(selected.synced_clients) ? selected.synced_clients : [];
    const syncedNames = syncedList.filter(c => c?.name)
      .map(c => c.up_to_date === false ? `${c.name}（待更新）` : c.name).join("、");
    const props = Array.isArray(selected.frontmatter_props) ? selected.frontmatter_props : [];
    const mdHtml = mode === "preview" ? renderSkillMarkdownSafe(selected.body_markdown || selected.raw_markdown || "") : "";

    rightPaneHtml = `
      <div class="skc-doc-bar">
        <div class="skc-doc-crumb">
          <span class="skc-doc-filename" title="${esc(selected.id)}/SKILL.md">${esc(selected.id)}/SKILL.md</span>
        </div>
        <div class="skc-doc-actions">
          ${mode === "edit" ? `
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-skc-action="set-mode" data-mode="preview" ${SKILLS_CENTER_STATE.saving ? "disabled" : ""}>取消</button>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-skc-action="save-edit" ${SKILLS_CENTER_STATE.saving ? "disabled" : ""}>${SKILLS_CENTER_STATE.saving ? "保存中…" : "保存修改"}</button>
          ` : `
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="set-mode" data-mode="edit" ${stale || SKILLS_CENTER_STATE.saving ? "disabled" : ""}>编辑</button>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-skc-action="copy-markdown">复制 Markdown</button>
          `}
        </div>
      </div>
      ${mode === "edit" ? `
        <div class="skc-create-body">
          ${SKILLS_CENTER_STATE.editError ? `<div class="chub-err-note" role="alert">${esc(SKILLS_CENTER_STATE.editError)}</div>` : ""}
          <div class="skc-editor-box">
            <textarea id="skc_edit_ta" aria-label="编辑技能原文" class="skc-editor-ta" data-skc-input="edit-md"
              ${SKILLS_CENTER_STATE.saving ? "readonly" : ""} spellcheck="false">${esc(SKILLS_CENTER_STATE.draftMarkdown)}</textarea>
          </div>
        </div>
      ` : `
        <div class="skc-md-scroll">
          <div class="skc-md-inner">
            <details class="skc-file-details">
              <summary>文件与操作${syncedNames ? ` · 已安装于 ${esc(syncedNames)}` : ""}</summary>
              <div class="skc-file-ops">
                <code>${esc(selected.rel_path || `skills/${selected.id}/SKILL.md`)}</code>
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="copy-path">复制文件路径</button>
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="copy-skills-dir">复制目录</button>
                <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="download-md">下载 .md</button>
                ${selected.kind !== "custom" ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-skc-action="sync-agents" ${stale || SKILLS_CENTER_STATE.syncing ? "disabled" : ""}>${SKILLS_CENTER_STATE.syncing ? "同步中…" : "同步内置技能到已接入助手"}</button>` : ""}
                ${selected.can_reset ? `<button type="button" class="md-btn md-btn--danger md-btn--compact" data-skc-action="reset-skill" ${stale || SKILLS_CENTER_STATE.saving ? "disabled" : ""}>恢复系统默认</button>` : ""}
                ${selected.can_delete ? `<button type="button" class="md-btn md-btn--danger md-btn--compact" data-skc-action="delete-skill" ${stale || SKILLS_CENTER_STATE.saving ? "disabled" : ""}>删除此技能</button>` : ""}
              </div>
              ${props.length ? `
                <div class="skc-fm-table" aria-label="Skill 元信息">
                  ${props.map((p) => {
                    const isLightDefault = (
                      (!selected.model_policy || selected.model_policy.default_route !== "strong")
                      && !String(p.value || "").includes("主力档优先")
                      && !(
                        typeof DREAM_CTRL_STATE !== "undefined"
                        && DREAM_CTRL_STATE
                        && DREAM_CTRL_STATE.data
                        && DREAM_CTRL_STATE.data.config
                        && DREAM_CTRL_STATE.data.config.model_tier === "standard"
                      )
                    );
                    const showLightSuffix = p.key === "model_policy" && Boolean(selected.resolved_lightweight_model) && isLightDefault;
                    return `
                    <span class="skc-fm-k">${esc(_skcFrontmatterKeyLabel(p.key))}</span>
                    <span class="skc-fm-v">${_renderInlineMarkdownSafe(p.value)}${showLightSuffix ? `（当前自动匹配 <code class="skc-inline-code">${esc(selected.resolved_lightweight_model)}</code>）` : ""}</span>
                  `;
                  }).join("")}
                </div>
              ` : ""}
            </details>
            <article class="skc-md-prose">${mdHtml}</article>
          </div>
        </div>
      `}
    `;
  } else {
    rightPaneHtml = `<div class="empty">请从左侧选择一份 Skill，或点击「+ 新建 / 导入」添加你自己的 SKILL.md。</div>`;
  }

  return `
    ${stale ? retry : ""}
    <section class="skc-shell" aria-label="技能库">
      <aside class="skc-rail">
        <div class="skc-rail-top">
          <div class="skc-rail-head">
            <input type="search" ${mode === "preview" ? "" : "disabled"} aria-label="搜索技能" class="skc-rail-search" data-skc-input="search" value="${esc(SKILLS_CENTER_STATE.query || "")}" placeholder="搜索技能" />
            <button type="button" class="md-btn md-btn--text md-btn--compact" data-skc-action="start-create" ${mode !== "preview" || stale || SKILLS_CENTER_STATE.saving ? "disabled" : ""}>+ 新建 / 导入</button>
          </div>
        </div>
        <div class="skc-rail-list">
          ${builtins.length ? `<div class="skc-rail-sec">内置</div>${builtins.map(renderRailRow).join("")}` : ""}
          ${customs.length ? `<div class="skc-rail-sec">我的技能</div>${customs.map(renderRailRow).join("")}` : ""}
          ${!filtered.length ? `<div class="skc-rail-empty">${q ? "没有匹配的技能" : "暂无技能"}</div>` : ""}
        </div>
      </aside>
      <div class="skc-doc-pane">${rightPaneHtml}</div>
    </section>
  `;
}
