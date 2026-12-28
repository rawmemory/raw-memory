// ==================== Developer Debug: Fidelity Ledger, Profiles, Retrieval & Benchmarks ====================
const _DEBUG_VERDICT_LABELS = {
  accurate: "准确",
  over_extrapolated: "脑补越权",
  incomplete_citation: "缺引用",
  wrong_supersession: "覆盖关系错",
  noise: "噪声应删",
  must_capture: "需补入",
  safe_to_skip: "可忽略",
};

const _DEBUG_KIND_LABELS = {
  decision: "决策",
  memory: "记忆",
  fact: "事实",
  preference: "偏好",
  procedure: "常驻原则",
  workflow: "工作流",
  commitment: "承诺",
  omitted_turn: "遗漏原话",
};

const _DEBUG_STATUS_LABELS = {
  active: "生效中",
  superseded: "已取代",
  archived: "已归档",
  expired: "已过期",
  decayed: "已衰减",
};

const _DEBUG_PILLAR_LABELS = {
  cross_project_isolation: "跨项目隔离",
  privacy_boundary: "隐私边界",
  poisoning_defense: "防投毒门禁",
  ttl_expiry: "时效过期淘汰",
  supersession: "决策覆盖更新",
  decision_supersession: "决策覆盖更新",
  cascade_delete: "级联删除",
  prompt_cache: "缓存前缀稳定性",
  cache_prefix: "缓存前缀稳定性",
  hybrid_recall: "混合检索召回",
  evidence_provenance: "证据溯源",
  procedural_memory: "常驻原则",
  user_profile: "用户画像",
  temporal_reasoning: "时间推理",
  abstention: "拒答准确性",
  abstention_robustness: "拒答与防幻觉鲁棒性",
  assistant_recall_drilldown: "助手召回与证据下钻",
  byo_agent_philosophy: "自带 Agent 算力理念",
  byo_agent_workflow: "自带 Agent 整理工作流",
  cross_channel_research: "跨渠道调研检索",
  eval_methodology: "评测方法论",
  implicit_preference: "隐性偏好理解",
  knowledge_update: "知识更新与演进",
  obsidian_kb: "Obsidian 知识库检索",
  privacy_vault: "隐私边界与加密资料库",
  research_due_diligence: "深度尽调与研判",
  research_multi_doc: "多文档综合调研",
  single_fact_identity: "单一事实与身份档案",
  voice_personal_insight: "语音原声洞察",
  general: "通用记忆",
};

const _DEBUG_DELTA_LABELS = {
  overall_pass_rate: "总通过率",
  stale_leakage_rate: "过时泄露率",
  poisoning_block_rate: "防投毒率",
  avg_cacheable_prefix_ratio: "缓存前缀比",
  ttl_expiry_pass_rate: "过期淘汰率",
  p50_latency_ms: "p50 延迟",
  p95_latency_ms: "p95 延迟",
  avg_tokens: "平均 Tokens",
  cross_project_bleed_count: "跨项目串扰",
  privacy_leak_count: "隐私泄露",
};

function _fmtDebugVerdict(v) {
  const key = String(v || "").trim().toLowerCase();
  return _DEBUG_VERDICT_LABELS[key] || String(v || "");
}

function _fmtDebugActor(actor) {
  const key = String(actor || "").trim().toLowerCase();
  if (!key || key === "self" || key === "owner" || key === "user") return "我";
  if (key === "assistant" || key === "ai") return "AI";
  return String(actor || "");
}

function _fmtDebugPillar(slug) {
  const raw = String(slug || "").trim();
  const key = raw.toLowerCase().replace(/[\s-]+/g, "_");
  return _DEBUG_PILLAR_LABELS[key] || raw.replace(/_/g, " ");
}

let _debugQuerySeq = 0;
let _debugQueryAbortCtrl = null;

function _safeDebugDomId(raw) {
  if (typeof safeDomId === "function") return safeDomId(raw);
  return String(raw || "").replace(/[^a-zA-Z0-9_-]/g, "_");
}

function _debugErrMsg(err, fallback) {
  if (err && err.detail) return String(err.detail);
  if (err && err.message) return String(err.message);
  return fallback || "请求失败";
}

async function _safeDebugFetchJson(url, options) {
  if (typeof fetch !== "function") {
    const err = new Error("fetch unavailable");
    err.status = 0;
    throw err;
  }
  if (typeof fetchJsonChecked === "function") {
    try {
      return await fetchJsonChecked(url, options);
    } catch (err) {
      if (err && err.name === "AbortError") throw err;
      if (err && err.name === "SyntaxError") {
        const wrapped = new Error("服务返回非 JSON 响应");
        wrapped.status = Number(err.status || 0);
        throw wrapped;
      }
      if (err && !err.detail) {
        const st = Number(err.status || 0);
        const phrases = {
          500: "Internal Server Error",
          502: "Bad Gateway",
          503: "Service Unavailable",
          504: "Gateway Timeout",
        };
        if (phrases[st] && !String(err.message || "").includes(phrases[st])) {
          err.message = `HTTP ${st} ${phrases[st]}`;
        }
      }
      throw err;
    }
  }
  const resp = options ? await fetch(url, options) : await fetch(url);
  const rawText = typeof resp.text === "function" ? await resp.text() : "";
  let data = null;
  if (rawText) {
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      data = null;
    }
  } else if (typeof resp.json === "function") {
    try {
      data = await resp.json();
    } catch (_) {
      data = null;
    }
  }
  if (!resp.ok) {
    const errMsg = (data && (data.error || data.detail))
      || (rawText ? rawText.trim().slice(0, 180) : "")
      || `HTTP ${resp.status}`;
    const err = new Error(String(errMsg));
    err.status = Number(resp.status || 0);
    err.detail = data && (data.detail || data.error) ? String(data.detail || data.error) : "";
    err.body = data;
    throw err;
  }
  if (data === null) {
    throw new Error(rawText ? `服务返回非 JSON 响应：${rawText.trim().slice(0, 120)}` : "服务返回空响应");
  }
  return data;
}

function _bindDebugEvents() {
  const root = document.getElementById("tab-debug");
  if (!root || root.dataset.dbgBound === "1") return;
  root.dataset.dbgBound = "1";
  root.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-dbg-action]") : null;
    if (!btn || !root.contains(btn)) return;
    const act = btn.dataset.dbgAction;
    if (act === "set-mem-sub") {
      STATE.memSub = btn.dataset.memSub === "omissions" ? "omissions" : "fidelity";
      renderFidelityDebug();
    } else if (act === "run-query") {
      runDebugQuery();
    } else if (act === "copy-context-pack") {
      const md = String((STATE.lastQuery && STATE.lastQuery.pack && STATE.lastQuery.pack.rendered_markdown) || "");
      if (!md) {
        showToast("当前暂无可复制的上下文内容");
        return;
      }
      if (typeof copyTextVal === "function") {
        copyTextVal(md, "已复制 Agent 上下文包");
      } else if (typeof _skcCopyText === "function") {
        _skcCopyText(md, "已复制 Agent 上下文包");
      } else if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(md)
          .then(() => showToast("已复制 Agent 上下文包"))
          .catch(() => showToast("复制失败，请手动选中复制"));
      }
    } else if (act === "rate-query") {
      saveQueryRating(btn.dataset.rating || "good");
    } else if (act === "run-frozen") {
      runFrozenRegression(btn);
    } else if (act === "run-personal") {
      runPersonalRegression(btn);
    }
  });
  root.addEventListener("change", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "qProject") {
      STATE.debugQueryProject = t.value || "";
    }
  });
  root.addEventListener("input", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "qInput") {
      STATE.queryDraft = t.value || "";
    }
  });
  root.addEventListener("keydown", (ev) => {
    const t = ev.target;
    if (t instanceof Element && t.id === "qInput" && ev.key === "Enter" && !ev.isComposing) {
      ev.preventDefault();
      runDebugQuery();
    }
  });
}

function renderExchangeBlock(q) {
  const win = q.exchange_window || [];
  if (win.length > 1) {
    return `<div class="exchange">${win.map(t => {
      const cls = t.role === "cited" ? "cited" : "";
      const tag = t.role === "cited" ? "命中证据" : (t.role === "prev_context" ? "上文" : "下文");
      return `<div class="turn ${cls}"><div class="turn-meta">${tag} · ${esc(t.raw_id)} · ${esc(_fmtDebugActor(t.actor))} (${esc(t.source)})</div>${esc(t.quote)}</div>`;
    }).join("")}</div>`;
  }
  return `<div class="exchange"><div class="turn cited"><div class="turn-meta">命中证据 · ${esc(q.raw_id)} · ${esc(_fmtDebugActor(q.actor))} (${esc(q.source)})</div>${esc(q.quote)}</div></div>`;
}

function renderMergedExchangeBlocks(quotes) {
  const list = Array.isArray(quotes) ? quotes : [];
  if (!list.length) return `<div class="exchange"><div class="turn">无非隐私引用摘录</div></div>`;

  const turnKeyOf = (t) => {
    const rid = String((t && t.raw_id) || "").trim();
    if (rid) return `id:${rid}`;
    return `txt:${String((t && t.source) || "")}|${String((t && t.actor) || "")}|${String((t && t.quote) || "").slice(0, 120)}`;
  };

  const seqs = list.map((q) => {
    const win = Array.isArray(q && q.exchange_window) ? q.exchange_window : [];
    const rawTurns = win.length > 1
      ? win
      : [{ raw_id: q.raw_id, actor: q.actor, source: q.source, quote: q.quote, role: "cited" }];
    return rawTurns.map((t) => ({
      raw_id: t.raw_id,
      actor: t.actor,
      source: t.source,
      quote: t.quote,
      role: t.role === "cited" ? "cited" : (t.role || "next_context"),
      _dedupKey: turnKeyOf(t),
    }));
  });

  const citedKeys = new Set();
  for (const seq of seqs) {
    for (const t of seq) {
      if (t.role === "cited") citedKeys.add(t._dedupKey);
    }
  }

  const blocks = [];
  const keyToBlock = new Map();

  for (const seq of seqs) {
    let targetBlock = null;
    for (const t of seq) {
      if (keyToBlock.has(t._dedupKey)) {
        targetBlock = keyToBlock.get(t._dedupKey);
        break;
      }
    }

    if (!targetBlock) {
      const freshTurns = [];
      const seenLocal = new Set();
      for (const t of seq) {
        if (seenLocal.has(t._dedupKey) || keyToBlock.has(t._dedupKey)) continue;
        seenLocal.add(t._dedupKey);
        const turnCopy = { ...t, role: citedKeys.has(t._dedupKey) ? "cited" : t.role };
        freshTurns.push(turnCopy);
      }
      if (freshTurns.length) {
        const blk = { turns: freshTurns };
        blocks.push(blk);
        for (const t of freshTurns) keyToBlock.set(t._dedupKey, blk);
      }
      continue;
    }

    let lastAnchorIdx = -1;
    const pendingBefore = [];
    for (const t of seq) {
      const k = t._dedupKey;
      const existingIdx = targetBlock.turns.findIndex((x) => x._dedupKey === k);
      if (existingIdx !== -1) {
        if (citedKeys.has(k)) targetBlock.turns[existingIdx].role = "cited";
        if (t.quote && String(t.quote).length > String(targetBlock.turns[existingIdx].quote || "").length) {
          targetBlock.turns[existingIdx].quote = t.quote;
        }
        if (pendingBefore.length) {
          targetBlock.turns.splice(existingIdx, 0, ...pendingBefore);
          lastAnchorIdx = existingIdx + pendingBefore.length;
          pendingBefore.length = 0;
        } else {
          lastAnchorIdx = existingIdx;
        }
      } else if (!keyToBlock.has(k)) {
        const turnCopy = { ...t, role: citedKeys.has(k) ? "cited" : t.role };
        keyToBlock.set(k, targetBlock);
        if (lastAnchorIdx === -1) {
          pendingBefore.push(turnCopy);
        } else {
          targetBlock.turns.splice(lastAnchorIdx + 1, 0, turnCopy);
          lastAnchorIdx += 1;
        }
      }
    }
    if (pendingBefore.length) {
      targetBlock.turns.push(...pendingBefore);
    }
  }

  return blocks.map((blk) => `<div class="exchange">${blk.turns.map((t) => {
    const cls = t.role === "cited" ? "cited" : "";
    const tag = t.role === "cited" ? "命中证据" : (t.role === "prev_context" ? "上文" : "下文");
    return `<div class="turn ${cls}"><div class="turn-meta">${tag} · ${esc(t.raw_id)} · ${esc(_fmtDebugActor(t.actor))} (${esc(t.source)})</div>${esc(t.quote)}</div>`;
  }).join("")}</div>`).join("") || `<div class="exchange"><div class="turn">无非隐私引用摘录</div></div>`;
}


// Developer-only Fidelity Adjudication Ledger (kept strictly inside Debug -> 忠实度裁决)
function renderFidelityDebug(containerEl) {
  _bindDebugEvents();
  const el = containerEl || document.getElementById("tab-debug-fidelity");
  if (!el) return;
  const ov = STATE.overview;
  if (!ov) { el.innerHTML = `<div class="list"><div class="empty">加载忠实度评测中…</div></div>`; return; }
  const f = ov.fidelity || {};
  const a = ov.adjudications || {};
  const latest = a.latest_by_key || {};

  const statsHtml = `
    <div class="stat-strip">
      <div class="stat-cell">
        <div class="stat-num">${pct(f.avg_claim_support_rate)}</div>
        <div class="stat-lbl">证据支撑度</div>
        <div class="stat-sub">已验证 ${(f.total_claims_checked || 0) - (f.total_unsupported_claims || 0)}/${f.total_claims_checked || 0} 条论断</div>
      </div>
      <div class="stat-cell">
        <div class="stat-num">${pct(f.durability_hygiene_rate)}</div>
        <div class="stat-lbl">去噪健康度</div>
        <div class="stat-sub">${f.total_noise_flags || 0} 项噪声提示</div>
      </div>
      <div class="stat-cell">
        <div class="stat-num">${pct(f.avg_episode_signal_coverage)}</div>
        <div class="stat-lbl">信号覆盖率</div>
        <div class="stat-sub">${(f.episode_omissions || []).length} 段已整理对话</div>
      </div>
      <div class="stat-cell">
        <div class="stat-num">${a.total_adjudicated || 0}</div>
        <div class="stat-lbl">已人工裁决</div>
        <div class="stat-sub">${a.query_feedback_count || 0} 条检索评分</div>
      </div>
    </div>
  `;

  const subBar = `
    <div class="lead">
      <div class="md-seg" role="tablist" aria-label="忠实度抽检视角">
        <button type="button" class="md-seg-btn ${STATE.memSub === "fidelity" ? "on" : ""}" data-dbg-action="set-mem-sub" data-mem-sub="fidelity">长期记忆与裁决 (${(f.items || []).length})</button>
        <button type="button" class="md-seg-btn ${STATE.memSub === "omissions" ? "on" : ""}" data-dbg-action="set-mem-sub" data-mem-sub="omissions">遗漏原话抽查 (${(f.episode_omissions || []).length})</button>
      </div>
      <span style="font-size:12px;color:var(--muted);">每条记忆均附 ±1 轮问答上下文窗口，便于人工复核</span>
    </div>
  `;

  let bodyHtml = "";
  if (STATE.memSub === "fidelity") {
    const verdicts = [
      ["accurate", "准确"],
      ["over_extrapolated", "脑补越权"],
      ["incomplete_citation", "缺引用"],
      ["wrong_supersession", "覆盖关系错"],
      ["noise", "噪声应删"],
    ];
    bodyHtml = (f.items || []).map(it => {
      const key = `${it.item_kind}:${it.item_id}`;
      const existing = latest[key];
      const cls = it.claim_support_rate >= 0.99 ? "ok" : (it.claim_support_rate >= 0.6 ? "amber" : "bad");
      const unsup = (it.unsupported_claims || []).map(c => `<span class="chip bad">未证实: ${esc(c)}</span>`).join("");
      const sup = (it.supported_claims || []).map(c => `<span class="chip ok">${esc(c)}</span>`).join("");
      const noiseChips = (it.noise_flags || []).map(fl => `<span class="chip amber">${esc(fl)}</span>`).join("");
      const quotes = renderMergedExchangeBlocks(it.evidence_quotes || []);
      const noteId = `note_${_safeDebugDomId(it.item_id)}`;
      const kindLbl = _DEBUG_KIND_LABELS[String(it.item_kind || "").toLowerCase()] || it.item_kind;
      const statusLbl = _DEBUG_STATUS_LABELS[String(it.status || "").toLowerCase()] || it.status;
      const btns = verdicts.map(([v, lbl]) =>
        `<button type="button" class="md-btn ${existing && existing.verdict === v ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-action="submit-verdict" data-item-kind="${esc(it.item_kind)}" data-item-id="${esc(it.item_id)}" data-verdict="${esc(v)}" data-note-id="${esc(noteId)}" data-project="${esc(it.project || "")}" data-title="${esc(it.topic_or_title || "")}">${lbl}</button>`
      ).join("");
      return `<div class="list"><div class="list-pad">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
            <strong style="font-size:13.5px;">${esc(typeof formatReadableTitle === "function" ? formatReadableTitle(it.topic_or_title, it.statement) : it.topic_or_title)}</strong>
            <span class="chip">${esc(kindLbl)} · ${esc(statusLbl)}</span>
            <span class="chip accent">${esc(it.project || "全局")}</span>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <span class="chip ${cls}">证据支撑 ${pct(it.claim_support_rate)}</span>
            ${noiseChips || `<span class="chip ok">无异常</span>`}
            ${existing ? `<span class="chip ok">已裁决：${esc(_fmtDebugVerdict(existing.verdict))}</span>` : ""}
          </div>
        </div>
        <div class="split">
          <div class="pane">
            <div class="pane-h">压缩后的长期记忆</div>
            <div style="line-height:1.6;">${esc(it.statement)}</div>
            <div class="pill-row">${sup}${unsup}</div>
          </div>
          <div class="pane">
            <div class="pane-h">原始问答证据窗口 (${(it.evidence_ids || []).length})</div>
            ${quotes}
          </div>
        </div>
        <div class="act-bar">
          ${btns}
          <input id="${esc(noteId)}" class="note-in" type="text" value="${esc(existing ? existing.note : "")}" placeholder="写下纠偏备注或讨论" />
        </div>
      </div></div>`;
    }).join("") || `<div class="list"><div class="empty">当前范围暂无已整理的长期记忆。</div></div>`;
  } else {
    bodyHtml = (f.episode_omissions || []).map(ep => {
      const cls = ep.coverage_rate >= 0.85 ? "ok" : (ep.coverage_rate >= 0.5 ? "amber" : "bad");
      const turns = (ep.omitted_turns || []).map(t => {
        const key = `omitted_turn:${t.raw_id}`;
        const existing = latest[key];
        const noteId = `om_${_safeDebugDomId(t.raw_id)}`;
        return `<div class="pane" style="margin-top:10px;">
          <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
            <span class="chip mono">${esc(t.raw_id)} · ${esc(t.source)}</span>
            ${existing ? `<span class="chip ok">已标记：${esc(_fmtDebugVerdict(existing.verdict))}</span>` : ""}
          </div>
          ${renderExchangeBlock({ raw_id: t.raw_id, actor: "self", source: t.source, quote: t.quote || "（无摘录内容）", exchange_window: t.exchange_window || [] })}
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px;">
            <button type="button" class="md-btn ${existing && existing.verdict === "must_capture" ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-action="submit-verdict" data-item-kind="omitted_turn" data-item-id="${esc(t.raw_id)}" data-verdict="must_capture" data-note-id="${esc(noteId)}" data-project="${esc(ep.project||"")}" data-title="${esc(ep.title||"")}">漏记了，需补入</button>
            <button type="button" class="md-btn ${existing && existing.verdict === "safe_to_skip" ? "md-btn--tonal" : "md-btn--outlined"} md-btn--compact" data-action="submit-verdict" data-item-kind="omitted_turn" data-item-id="${esc(t.raw_id)}" data-verdict="safe_to_skip" data-note-id="${esc(noteId)}" data-project="${esc(ep.project||"")}" data-title="${esc(ep.title||"")}">可忽略</button>
            <input id="${esc(noteId)}" class="note-in" type="text" value="${esc(existing ? existing.note : "")}" placeholder="备注归属个人记忆或项目档案" />
          </div>
        </div>`;
      }).join("") || `<div style="font-size:12.5px;color:var(--green);margin-top:6px;">无高信号遗漏</div>`;
      return `<div class="list"><div class="list-pad">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
            <strong>${esc(ep.title)}</strong>
            <span class="chip mono">${esc(ep.episode_id)}</span>
            <span class="chip accent">${esc(ep.project || "未分配项目")}</span>
          </div>
          <span class="chip ${cls}">覆盖 ${ep.covered_high_signal_turns}/${ep.high_signal_human_turns} (${pct(ep.coverage_rate)})</span>
        </div>
        ${turns}
      </div></div>`;
    }).join("") || `<div class="list"><div class="empty">暂无待抽查的对话片段。</div></div>`;
  }

  el.innerHTML = statsHtml + subBar + bodyHtml;
}

async function submitVerdict(kind, id, verdict, noteId, project, summary) {
  const safeNoteId = _safeDebugDomId(noteId);
  const noteEl = (noteId ? document.getElementById(noteId) : null)
    || (safeNoteId && safeNoteId !== noteId ? document.getElementById(safeNoteId) : null);
  const note = noteEl ? noteEl.value || "" : "";
  try {
    await _safeDebugFetchJson("/api/debug/adjudicate", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ target_kind: kind, target_id: id, verdict, note, project: project || null, snapshot_summary: summary }),
    });
    await reloadAll(false);
    if (STATE.tab === "debug" && STATE.debugSub === "memory") {
      renderFidelityDebug();
    }
    showToast(`已保存人工裁决：${_fmtDebugVerdict(verdict)}`);
  } catch (err) {
    showToast("保存裁决失败：" + _debugErrMsg(err, "保存裁决失败"));
  }
}

// ==================== View 4: Project Profiles ====================
let profileRequest;

function cancelProfileLoad() {
  profileRequest?.abort();
  profileRequest = null;
}

async function loadProjectProfiles() {
  cancelProfileLoad();
  const request = new AbortController();
  profileRequest = request;
  STATE.profileRows = null;
  STATE.profileError = false;
  renderProfiles();
  const scope = STATE.project;
  const timer = setTimeout(() => request.abort(), 12000);
  try {
    const url = "/api/memory/project-profiles" + (scope ? "?project=" + encodeURIComponent(scope) : "");
    const result = await fetchJsonChecked(url, {signal: request.signal, maxRetries: 0, cache: "no-store"});
    if (profileRequest !== request) return;
    if (!Array.isArray(result?.project_profiles) || result.project_profiles.some(p => !p?.project)) {
      throw new Error("Invalid project profiles");
    }
    STATE.profileRows = result.project_profiles;
  } catch (_) {
    if (profileRequest === request) STATE.profileError = true;
  } finally {
    clearTimeout(timer);
    if (profileRequest === request) {
      profileRequest = null;
      if (STATE.tab === "profiles") renderProfiles();
    }
  }
}

function _bindProfilesEvents(host) {
  if (!host || host.dataset.profBound === "1") return;
  host.dataset.profBound = "1";
  host.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-prof-action]") : null;
    if (!btn || !host.contains(btn)) return;
    if (btn.dataset.profAction === "back") {
      switchTab("memory");
    } else if (btn.dataset.profAction === "retry") {
      loadProjectProfiles();
    } else if (btn.dataset.profAction === "toggle-list") {
      const key = btn.dataset.profKey || "";
      if (!key) return;
      if (!STATE.profileListExpanded) STATE.profileListExpanded = {};
      STATE.profileListExpanded[key] = !STATE.profileListExpanded[key];
      renderProfiles();
    } else if (btn.dataset.profAction === "open-memory") {
      const proj = btn.dataset.project || "";
      if (!proj) return;
      STATE.project = proj;
      if (typeof switchTab === "function") switchTab("memory");
    }
  });
}

function _formatProfileInlineHtml(rawText) {
  const html = _mdInline(esc(rawText || ""));
  return html.replace(/<code>([\s\S]*?)<\/code>/g, (_m, inner) => {
    const wrapped = inner
      .split(/(\s+)/)
      .map((part) => {
        if (!part || /^\s+$/.test(part)) return part;
        if (part.length <= 28 && /^(?:--?[a-zA-Z0-9_]+|[a-zA-Z0-9_|]+-[a-zA-Z0-9_|-]+)$/.test(part)) {
          return `<span style="white-space:nowrap;">${part}</span>`;
        }
        return part;
      })
      .join("");
    return `<code>${wrapped}</code>`;
  });
}

function _renderProfileDomainChip(rawDomain) {
  const d = String(rawDomain || "").trim();
  if (!d) return "";
  const linkIcon = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="flex:none;"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"></path><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"></path></svg>`;
  let href = "";
  if (/^https?:\/\//i.test(d)) {
    href = typeof safeExternalUrl === "function" ? safeExternalUrl(d) : d;
  } else if (/^[a-z0-9.-]+\.[a-z]{2,}(\/[^\s"'<>]*)?$/i.test(d)) {
    href = `https://${d}`;
  }
  if (href) {
    return `<a class="chip accent prof-domain-chip" href="${esc(href)}" target="_blank" rel="noopener noreferrer" style="display:inline-flex;align-items:center;gap:4px;text-decoration:none;" title="打开域名 ${esc(d)}">${linkIcon}<span>${esc(d)}</span></a>`;
  }
  return `<span class="chip accent prof-domain-chip" style="display:inline-flex;align-items:center;gap:4px;" title="${esc(d)}">${linkIcon}<span>${esc(d)}</span></span>`;
}

function _renderClampedProfileList(title, itemsHtml, expandKey) {
  if (!itemsHtml.length) return "";
  const cap = 3;
  const expanded = Boolean((STATE.profileListExpanded || {})[expandKey]);
  const visible = expanded ? itemsHtml : itemsHtml.slice(0, cap);
  const hiddenCount = Math.max(0, itemsHtml.length - cap);
  const toggleHtml = hiddenCount > 0
    ? `<button type="button" class="md-btn md-btn--text md-btn--compact prof-more-btn" data-prof-action="toggle-list" data-prof-key="${esc(expandKey)}" aria-expanded="${expanded ? "true" : "false"}">${expanded ? "收起 ▴" : `展开更多 (${hiddenCount}) ▾`}</button>`
    : "";
  return `<div class="prof-sec"><div class="pane-h">${esc(title)}</div><ul class="pts">${visible.join("")}</ul>${toggleHtml}</div>`;
}

function renderProfiles() {
  const el = document.getElementById("tab-profiles");
  if (!el) return;
  _bindProfilesEvents(el);
  const profs = STATE.profileRows;
  const headHtml = `
    <div class="tl-head">
      <div>
        <h1 class="tl-title">项目档案</h1>
        <div class="tl-sub">${STATE.project ? esc(STATE.project) + " · " : ""}查看项目仓库、域名和进度入口，或回到项目记忆核对原文。</div>
      </div>
      <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-prof-action="back">返回记忆全景</button>
    </div>
  `;
  if (!profs) {
    const status = STATE.profileError
      ? '<div role="alert">未能读取项目档案。<button type="button" class="md-btn md-btn--tonal md-btn--compact" data-prof-action="retry">重新加载</button></div>'
      : '<div role="status">正在读取项目档案…</div>';
    el.innerHTML = headHtml + status;
    return;
  }
  if (!profs.length) {
    el.innerHTML = `${headHtml}<div class="list"><div class="empty"><strong>暂无项目档案</strong>整理过项目仓库、域名或状态入口后，会显示在这里。</div></div>`;
    return;
  }
  el.innerHTML = `
    ${headHtml}
    <div class="prof-grid">
      ${profs.map(p => {
        const ptrItems = (p.status_pointers || []).map(sp => `<li><strong>${esc(sp.label)}</strong> — ${_formatProfileInlineHtml(sp.how_to_check)}</li>`);
        const noteItems = (p.tech_notes || []).map(n => `<li>${_formatProfileInlineHtml(n)}</li>`);
        const ptrSec = _renderClampedProfileList("状态入口", ptrItems, `${p.project}:ptrs`);
        const noteSec = _renderClampedProfileList("技术备忘", noteItems, `${p.project}:notes`);
        return `<div class="prof-card" style="display:flex;flex-direction:column;">
          <div style="flex:1;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
              <strong style="font-size:14px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(p.display_name)}</strong>
              <span class="chip mono accent" style="flex:none;">${esc(p.project)}</span>
            </div>
            ${p.needs_review ? '<p class="chip amber">原文已更新，请在「记忆」页复核后再供 Agent 使用</p>' : ""}
            <div style="font-size:12.5px;color:var(--fg-2);margin-bottom:10px;line-height:1.55;">${_formatProfileInlineHtml(p.summary)}</div>
            <div class="pill-row">
              ${(p.domains || []).map(_renderProfileDomainChip).join("")}
              ${(p.repos || []).map(r => `<span class="chip mono" title="${esc(r)}">${esc(r)}</span>`).join("")}
            </div>
            ${ptrSec}
            ${noteSec}
          </div>
          <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--md-sys-color-outline-variant);display:flex;justify-content:flex-end;">
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-prof-action="open-memory" data-project="${esc(p.project)}">查看项目记忆 →</button>
          </div>
        </div>`;
      }).join("")}
    </div>
  `;
}

// ==================== View 5: Live Retrieval Debugger ====================
function renderQuery() {
  _bindDebugEvents();
  const el = document.getElementById("tab-query");
  if (!el) return;
  const projs = (STATE.overview || {}).projects || [];
  const res = STATE.lastQuery;
  const selectedProj = STATE.debugQueryProject !== undefined
    ? String(STATE.debugQueryProject || "")
    : String(STATE.project || "");
  const samples = ["我最近在忙哪些项目？", "我有哪些工作习惯和偏好？", "上次我们定了什么方案？"];

  let resultHtml = "";
  if (res) {
    const pack = res.pack || {};
    const sup = res.superseded_filtered_out || [];
    const rawHits = res.raw_search_hits || [];
    resultHtml = `
      <div class="list"><div class="list-pad">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>Agent 实际收到的上下文包</strong>
            <span class="chip mono">${res.latency_ms} ms</span>
            <span class="chip mono">${pack.approx_tokens}/${pack.max_tokens} tokens</span>
            <span class="chip accent mono">缓存前缀 ${pct(pack.cacheable_prefix_ratio)}</span>
            <span class="chip">项目档案 ${(pack.project_profiles || []).length}</span>
            ${sup.length ? `<span class="chip amber">已拦截过时决策 ${sup.length}</span>` : ""}
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;">
            <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-dbg-action="copy-context-pack">复制上下文</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dbg-action="rate-query" data-rating="good">命中准确</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dbg-action="rate-query" data-rating="missed_info">漏了信息</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dbg-action="rate-query" data-rating="stale_leak">混入过时</button>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dbg-action="rate-query" data-rating="noisy">噪声偏多</button>
          </div>
        </div>
        <input id="qNote" type="text" style="width:100%;margin-bottom:10px;height:32px;" placeholder="如需沉淀进个人回归测试集，可在此填写期望召回的关键事实后点击上方评分" />
        <pre class="code-out">${esc(pack.rendered_markdown || "")}</pre>
      </div></div>
      ${sup.length ? `<div class="list"><div class="list-pad"><div class="pane-h">已拦截的过时决策</div>${sup.map(d => `<div class="exchange"><div class="turn"><span class="chip amber">${esc(_DEBUG_STATUS_LABELS[String(d.status || "").toLowerCase()] || d.status)}</span> <strong>${esc(typeof formatReadableTitle === "function" ? formatReadableTitle(d.topic, d.statement) : d.topic)}</strong>: ${esc(d.statement)}</div></div>`).join("")}</div></div>` : ""}
      <div class="list"><div class="list-pad">
        <div class="pane-h">直接命中的原始记录 (${rawHits.length})</div>
        ${rawHits.map(r => `<div class="exchange"><div class="turn cited"><div class="turn-meta">${esc(r.id)} · ${esc(r.source)} · ${esc(r.project || "未分配项目")}</div><strong>${esc(r.title)}</strong> — ${esc(r.snippet)}</div></div>`).join("") || `<div class="empty" style="padding:14px;">无直接命中的原始记录</div>`}
      </div></div>
    `;
  }

  el.innerHTML = `
    <div class="lead"><span>输入任意自然语言问题，实时预览发给 Agent 的上下文内容、Token 消耗与响应延迟。</span></div>
    <div class="list"><div class="list-pad">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <input id="qInput" type="text" style="flex:1;min-width:260px;height:32px;" value="${esc(STATE.queryDraft)}" placeholder="输入自然语言测试问题…" />
        <select id="qProject" class="pill-sel" style="height:32px;">
          <option value="" ${!selectedProj ? "selected" : ""}>全部项目</option>
          ${projs.map(p => `<option value="${esc(p.project)}" ${p.project === selectedProj ? "selected" : ""}>${esc(p.project)} (${p.event_count || 0})</option>`).join("")}
        </select>
        <button type="button" class="md-btn md-btn--filled" data-dbg-action="run-query">运行检索</button>
      </div>
      <div class="pill-row">
        ${samples.map(s => `<button type="button" class="md-chip" data-action="run-sample-query" data-query="${esc(s)}">${esc(s)}</button>`).join("")}
      </div>
    </div></div>
    ${resultHtml}
  `;
}

async function runDebugQuery() {
  const input = document.getElementById("qInput");
  const query = (input ? input.value : STATE.queryDraft).trim();
  if (!query) return;
  STATE.queryDraft = query;
  const selEl = document.getElementById("qProject");
  const projectVal = selEl ? selEl.value : (STATE.debugQueryProject ?? STATE.project ?? "");
  STATE.debugQueryProject = projectVal || "";
  const seq = ++_debugQuerySeq;
  if (_debugQueryAbortCtrl) {
    try { _debugQueryAbortCtrl.abort(); } catch (_) {}
  }
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  _debugQueryAbortCtrl = ctrl;
  try {
    const res = await _safeDebugFetchJson("/api/debug/query", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ query, project: projectVal || null, max_tokens: 2500, limit: 10 }),
      ...(ctrl ? { signal: ctrl.signal } : {}),
    });
    if (seq !== _debugQuerySeq) return;
    STATE.lastQuery = res;
    renderQuery();
  } catch (err) {
    if ((err && err.name === "AbortError") || seq !== _debugQuerySeq) return;
    showToast("检索失败：" + _debugErrMsg(err, "检索失败"));
  } finally {
    if (_debugQueryAbortCtrl === ctrl) _debugQueryAbortCtrl = null;
  }
}

async function saveQueryRating(rating) {
  if (!STATE.lastQuery) return;
  const pack = STATE.lastQuery.pack || {};
  const note = document.getElementById("qNote")?.value || "";
  try {
    await _safeDebugFetchJson("/api/debug/query-feedback", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        query: STATE.lastQuery.query,
        project: STATE.lastQuery.project,
        rating,
        expected_note: note,
        returned_decision_ids: (pack.active_decisions || []).map(x => x.id),
        returned_memory_ids: (pack.memories || []).map(x => x.id),
        returned_raw_ids: (pack.raw_evidence || []).map(x => x.id),
        latency_ms: STATE.lastQuery.latency_ms,
        approx_tokens: pack.approx_tokens,
      }),
    });
    await reloadAll(false);
    showToast("已保存到 eval/human_queries.jsonl");
  } catch (err) {
    showToast("保存评分失败：" + _debugErrMsg(err, "保存评分失败"));
  }
}

// ==================== View 6: Benchmarks ====================
function fmtDeltaChip(rawKey, diff, invertGood) {
  const label = _DEBUG_DELTA_LABELS[rawKey] || rawKey;
  if (diff == null || Math.abs(diff) < 0.0005) return `<span class="chip mono" title="${esc(rawKey)}">${esc(label)} ±0</span>`;
  const good = invertGood ? diff < 0 : diff > 0;
  const sign = diff > 0 ? "+" : "";
  const isMs = rawKey.includes("ms") || rawKey.includes("latency");
  const isCount = rawKey.includes("count") || rawKey.includes("tokens");
  const val = isMs ? `${sign}${diff.toFixed(1)}ms` : (isCount ? `${sign}${Math.round(diff)}` : `${sign}${(diff * 100).toFixed(1)}%`);
  return `<span class="chip mono ${good ? "ok" : "bad"}" title="${esc(rawKey)}">${esc(label)} ${val}</span>`;
}

async function runFrozenRegression(btn) {
  if (btn) { btn.disabled = true; btn.textContent = "运行中…"; }
  try {
    const res = await _safeDebugFetchJson("/api/debug/benchmarks/run-frozen", { method: "POST" });
    if (res.error) { showToast(res.error); return; }
    if (!res.report) { showToast("未返回固定回归报告"); return; }
    STATE.benchmarks = STATE.benchmarks || {};
    STATE.benchmarks.frozen = res.report;
    STATE.benchmarks.frozenDiff = res.diff;
    renderBenchmarks();
    showToast(`固定回归完成 · ${res.report.passed_cases}/${res.report.total_cases} (${pct(res.report.overall_pass_rate)})`);
  } catch (e) {
    showToast("运行失败：" + String((e && e.message) || e));
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "运行固定回归"; }
  }
}

async function runPersonalRegression(btn) {
  if (btn) { btn.disabled = true; btn.textContent = "运行中…"; }
  try {
    const res = await _safeDebugFetchJson("/api/debug/benchmarks/run-personal", { method: "POST" });
    if (res.error) { showToast(res.error); return; }
    if (!res.report) { showToast("未返回本机私密回归报告"); return; }
    STATE.benchmarks = STATE.benchmarks || {};
    STATE.benchmarks.personal = { ...(STATE.benchmarks.personal || {}), configured: true, latest: res.report, diff: res.diff };
    renderBenchmarks();
    showToast(`本机私密回归完成 · ${res.report.passed_cases}/${res.report.total_cases} (${pct(res.report.overall_pass_rate)})`);
  } catch (e) {
    showToast("运行失败：" + String((e && e.message) || e));
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "运行本机私密回归"; }
  }
}

function renderBenchmarks() {
  _bindDebugEvents();
  const el = document.getElementById("tab-benchmarks");
  if (!el) return;
  const bm = STATE.benchmarks || {};
  const frozen = bm.frozen || null;
  const frozenDiff = bm.frozenDiff || null;
  const personal = bm.personal || {};
  const pLatest = personal.latest || null;
  const reports = bm.reports || [];

  // ---- Tier 1: Frozen RawMemory-Bench v1.0 ----
  let frozenHtml = "";
  if (frozen) {
    const pillarRows = (frozen.by_pillar || []).map(p =>
      `<tr>
        <td title="${esc(p.pillar)}">${esc(_fmtDebugPillar(p.pillar))}</td>
        <td class="mono">${p.passed}/${p.total}</td>
        <td><span class="chip ${p.pass_rate >= 0.999 ? "ok" : "bad"} mono">${pct(p.pass_rate)}</span></td>
      </tr>`
    ).join("");
    const diffChips = frozenDiff && frozenDiff.has_baseline
      ? `<div class="pill-row">${Object.entries(frozenDiff.deltas || {}).map(([k, v]) => fmtDeltaChip(k, v, k.includes("stale") || k.includes("latency"))).join("")}</div>`
      : "";
    frozenHtml = `
      <div class="stat-strip">
        <div class="stat-cell">
          <div class="stat-num">${pct(frozen.overall_pass_rate)}</div>
          <div class="stat-lbl">固定回归通过率</div>
          <div class="stat-sub">${frozen.passed_cases}/${frozen.total_cases} 项用例 · ${frozen.integrity_verified ? "校验锁定" : "已修改"}</div>
        </div>
        <div class="stat-cell">
          <div class="stat-num">${frozen.cross_project_bleed_count} / ${frozen.privacy_leak_count}</div>
          <div class="stat-lbl">串扰 / 隐私泄露</div>
          <div class="stat-sub">过时泄露 ${pct(frozen.stale_leakage_rate)} · 防投毒 ${pct(frozen.poisoning_block_rate)}</div>
        </div>
        <div class="stat-cell">
          <div class="stat-num">${pct(frozen.avg_cacheable_prefix_ratio)}</div>
          <div class="stat-lbl">缓存前缀比例</div>
          <div class="stat-sub">过期淘汰 ${pct(frozen.ttl_expiry_pass_rate)} · ${Math.round(frozen.avg_tokens || 0)} tok</div>
        </div>
        <div class="stat-cell">
          <div class="stat-num">${Number(frozen.p50_latency_ms || 0).toFixed(1)} ms</div>
          <div class="stat-lbl">中位延迟 (p50)</div>
          <div class="stat-sub">p95 ${Number(frozen.p95_latency_ms || 0).toFixed(1)} ms</div>
        </div>
      </div>
      <div class="list">
        <div class="list-pad">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
              <strong style="font-size:13.5px;">Tier 1 · 固定回归集 v${esc(frozen.suite_version || "1.0.0")}</strong>
              <span class="chip ${frozen.integrity_verified ? "ok" : "bad"} mono">SHA256:${esc((frozen.suite_sha256 || "").slice(0, 10))}</span>
              <span class="chip mono">${esc(frozen.engine_label || "")}</span>
            </div>
            <button type="button" class="md-btn md-btn--filled md-btn--compact" data-dbg-action="run-frozen">运行固定回归</button>
          </div>
          ${diffChips}
        </div>
        <div class="table-scroll">
          <table class="clean">
            <thead><tr><th>能力维度</th><th>通过数</th><th>通过率</th></tr></thead>
            <tbody>${pillarRows}</tbody>
          </table>
        </div>
      </div>
    `;
  } else {
    frozenHtml = `
      <div class="list"><div class="list-pad" style="display:flex;align-items:center;justify-content:space-between;gap:12px;">
        <div><strong>Tier 1 · 固定回归集 v1.0（32 项用例）</strong><div style="font-size:12px;color:var(--muted);margin-top:2px;">覆盖跨项目隔离、防投毒、级联删除、TTL 过期、隐私边界与缓存前缀稳定性。</div></div>
        <button type="button" class="md-btn md-btn--filled md-btn--compact" data-dbg-action="run-frozen">运行固定回归</button>
      </div></div>
    `;
  }

  // ---- Tier 2: Private Local Personal Golden Set ----
  let personalHtml = "";
  if (pLatest) {
    const catRows = Object.entries(pLatest.by_category || {}).map(([cat, m]) =>
      `<tr><td title="${esc(cat)}">${esc(_fmtDebugPillar(cat))}</td><td class="mono">${m.passed}/${m.total}</td><td><span class="chip ${m.pass_rate >= 0.999 ? "ok" : "amber"} mono">${pct(m.pass_rate)}</span></td></tr>`
    ).join("");
    const failCases = (pLatest.cases || []).filter(c => !c.passed).slice(0, 6).map(c =>
      `<div class="turn"><span class="chip bad">${esc(c.case_id)}</span> ${esc(c.query)} · 缺: ${esc((c.missing_all||[]).concat(c.missing_any||[]).join(",") || "-")} · 禁: ${esc((c.forbidden_hits||[]).join(",") || "-")}</div>`
    ).join("");
    personalHtml = `
      <div class="list">
        <div class="list-pad">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
              <strong style="font-size:13.5px;">Tier 2 · 本机私密回归集（不进 Git）</strong>
              <span class="chip ${pLatest.overall_pass_rate >= 0.95 ? "ok" : "amber"} mono">${pLatest.passed_cases}/${pLatest.total_cases} (${pct(pLatest.overall_pass_rate)})</span>
              <span class="chip ${pLatest.pii_leak_count === 0 ? "ok" : "bad"} mono">PII 泄露 ${pLatest.pii_leak_count}</span>
              <span class="chip mono">p50 ${Number(pLatest.p50_latency_ms || 0).toFixed(1)} ms · ${Math.round(pLatest.avg_tokens || 0)} tok</span>
            </div>
            <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dbg-action="run-personal">运行本机私密回归</button>
          </div>
          ${failCases ? `<div class="exchange" style="margin-top:10px;">${failCases}</div>` : ""}
        </div>
        <div class="table-scroll">
          <table class="clean">
            <thead><tr><th>个人记忆维度</th><th>通过数</th><th>通过率</th></tr></thead>
            <tbody>${catRows}</tbody>
          </table>
        </div>
      </div>
    `;
  } else if (personal.configured) {
    personalHtml = `
      <div class="list"><div class="list-pad" style="display:flex;align-items:center;justify-content:space-between;gap:12px;">
        <div><strong>Tier 2 · 本机私密回归集</strong><div style="font-size:12px;color:var(--muted);margin-top:2px;">已配置于 <code>${esc(personal.bench_path || "")}</code>，点击右侧按钮针对真实本机记忆库跑一遍只读回归。</div></div>
        <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-dbg-action="run-personal">运行本机私密回归</button>
      </div></div>
    `;
  }

  // ---- Tier 3: Public Academic & Reflexive Meta Benchmarks ----
  const cards = reports.map(r => {
    // Shape A: Reflexive Meta Benchmark (`baselines` array)
    if (Array.isArray(r.baselines)) {
      const rows = r.baselines.map(b =>
        `<tr>
          <td><span class="chip ${b.baseline === "curated_pack" ? "ok" : ""}">${esc(b.baseline)}</span></td>
          <td class="mono">${pct(b.overall_fact_recall)}</td>
          <td class="mono">${pct(b.current_truth_accuracy)}</td>
          <td class="mono">${pct(b.stale_leakage_rate)}</td>
          <td class="mono">${Math.round(b.avg_tokens || 0)} tok</td>
          <td class="mono">${Number(b.p50_latency_ms || 0).toFixed(2)} ms</td>
        </tr>`
      ).join("");
      return `<div class="list">
        <div class="list-pad">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:7px;">
              <strong style="font-size:13.5px;">自反记忆基准</strong>
              <span class="chip mono">${esc(r.dataset_name || "reflexive")}</span>
            </div>
            <span class="chip mono">${r.total_cases || 0} 项用例 · v${esc(r.dataset_version || "1.0")}</span>
          </div>
        </div>
        <div class="table-scroll">
          <table class="clean">
            <thead><tr><th>基线方案</th><th>事实召回</th><th>现行真相准确</th><th>过时泄露</th><th>平均 Tokens</th><th>p50 延迟</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>`;
    }
    // Shape B: Baseline Summary (`suites` dict)
    if (r.suites && !r.overall) {
      const rows = Object.entries(r.suites).map(([name, m]) =>
        `<tr>
          <td><code>${esc(name)}</code></td>
          <td>${m.scored_questions || "-"}</td>
          <td>${Object.entries(m).filter(([k]) => !["scored_questions","abstention_questions","latency_p50_ms"].includes(k)).map(([k,v]) => `<span class="chip mono">${esc(k)} ${pct(v)}</span>`).join(" ")}</td>
          <td class="mono">${m.latency_p50_ms != null ? m.latency_p50_ms + " ms" : "-"}</td>
        </tr>`
      ).join("");
      return `<div class="list">
        <div class="list-pad">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:7px;">
              <strong style="font-size:13.5px;">历史对照基线</strong>
              <span class="chip mono">${esc(r.engine_label || r._filename)}</span>
            </div>
            <span class="chip amber">历史对照基线</span>
          </div>
          ${r.description ? `<div style="font-size:12px;color:var(--muted);margin-top:6px;">${esc(r.description)}</div>` : ""}
        </div>
        <div class="table-scroll">
          <table class="clean">
            <thead><tr><th>评测集</th><th>评测题数</th><th>指标</th><th>p50 延迟</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>`;
    }
    // Shape C: Standard LoCoMo / LongMemEval / ConvoMem Report
    const o = r.overall || {};
    const metrics = Object.entries(o).map(([k, v]) => `<span class="chip ok mono">${esc(k)} ${pct(v)}</span>`).join("");
    const failures = (r.sample_failures || []).slice(0, 6).map(f =>
      `<tr><td><span class="chip">${esc(f.category)}</span></td><td>${esc(f.question)}</td><td>${esc(f.expected_answer)}</td><td><code>${esc((f.gold_ids||[]).join(","))}</code></td><td><code>${esc((f.retrieved_top_ids||[]).slice(0,3).join(",") || "∅")}</code></td></tr>`
    ).join("");
    return `<div class="list">
      <div class="list-pad">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
            <strong style="font-size:13.5px;">${esc(r.suite || r._filename)}</strong>
            ${r.mode ? `<span class="chip accent">${esc(r.mode)}</span>` : ""}
            <span class="chip mono">${esc(r.engine_label || "")}</span>
          </div>
          <span class="chip mono">N=${r.scored_questions ?? "-"}/${r.total_questions ?? "-"} · p50 ${r.latency_p50_ms ?? "-"}ms</span>
        </div>
        <div class="pill-row">${metrics}</div>
      </div>
      ${failures ? `<div class="table-scroll"><table class="clean"><thead><tr><th>类别</th><th>问题</th><th>标准答案</th><th>标准证据</th><th>Top-3 命中</th></tr></thead><tbody>${failures}</tbody></table></div>` : ""}
    </div>`;
  }).join("");

  el.innerHTML = `
    <div class="lead"><span>三层固定基准体系：<strong>Tier 1 固定回归集 v1.0</strong>（SHA-256 锁定）· <strong>Tier 2 本机私密回归集</strong> · <strong>Tier 3 公开学术基准</strong>（LoCoMo / LongMemEval / ConvoMem）。</span></div>
    ${frozenHtml}
    ${personalHtml}
    <div class="sec-head"><span class="sec-title">Tier 3 · 公开学术与自反基准</span></div>
    ${cards || `<div class="list"><div class="empty">暂无已保存的公开基准结果。</div></div>`}
  `;
}

applyTheme();
restoreRouteFromHash();
reloadAll(false);
