// ==================== Pure-SVG Deterministic Knowledge Diagram Engine (REC-207 / REC-209) ====================
// Zero external dependencies, zero hardcoded hex colors (100% semantic CSS tokens), O(1) bounded layout (<5ms).
// Exposes `window.RawKnowledgeDiagram` for `knowledge.js` and Node/JSDOM unit tests.

(function (globalScope) {
  "use strict";

  const DEFAULT_BRANCHES = [
    { id: "why", label: "现象与原因", sub: "发生了什么与根因" },
    { id: "core", label: "核心内容", sub: "关键想法与事实" },
    { id: "method", label: "解法与做法", sub: "具体做法与边界" },
    { id: "reflect", label: "延伸思考", sub: "待定想法" },
  ];
  const LEGACY_BRANCHES = [
    { id: "pain", label: "问题与触发", sub: "背景与痛点" },
    { id: "open", label: "待定延伸", sub: "后续思考" },
    { id: "extra", label: "过程发散", sub: "默认不入库" },
  ];

  function _esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[c]));
  }

  function _tokenizeForWrap(str) {
    const tokens = [];
    const re = /[（(\[]?[A-Za-z0-9]+(?:[./%:-][A-Za-z0-9]+)*%?[）)\]]?|./gu;
    let m;
    while ((m = re.exec(str)) !== null) {
      tokens.push(m[0]);
    }
    return tokens;
  }

  function _measureUnits(str) {
    let u = 0;
    for (let i = 0; i < str.length; i++) {
      u += str.charCodeAt(i) > 0x2e7f ? 1.85 : 1.0;
    }
    return u;
  }

  function _wrapText(text, maxUnits, maxLines) {
    const str = String(text || "").replace(/\s+/g, " ").trim();
    if (!str) return [""];
    const limit = Math.max(1, Number(maxLines || 3));
    const tokens = _tokenizeForWrap(str);
    const lines = [];
    let cur = "";
    let units = 0;

    function pushLine(nextChunk) {
      lines.push(cur.trimEnd());
      if (lines.length >= limit) {
        let last = lines[limit - 1];
        while (last.length > 1 && _measureUnits(last + "…") > maxUnits) {
          last = last.slice(0, -1).trimEnd();
        }
        lines[limit - 1] = (last.replace(/[.,;:\-_/\\(（\s]+$/, "") || last) + "…";
        return false;
      }
      cur = nextChunk.replace(/^\s+/, "");
      units = _measureUnits(cur);
      return true;
    }

    for (let i = 0; i < tokens.length; i++) {
      const tok = tokens[i];
      if (!cur && tok === " ") continue;
      const w = _measureUnits(tok);
      if (w > maxUnits) {
        if (cur.trim() && !pushLine("")) return lines;
        for (let j = 0; j < tok.length; j++) {
          const ch = tok[j];
          const cw = _measureUnits(ch);
          if (units + cw > maxUnits && cur.length > 0) {
            if (!pushLine(ch)) return lines;
          } else {
            cur += ch;
            units += cw;
          }
        }
        continue;
      }
      if (units + w > maxUnits && cur.length > 0) {
        if (!pushLine(tok)) return lines;
      } else {
        cur += tok;
        units += w;
      }
    }
    if (cur.trim()) lines.push(cur.trimEnd());
    return lines.length ? lines : [""];
  }

  function _renderLines(lines, x, yStart, lineH, attrs) {
    return lines
      .map((ln, idx) => `<text x="${x}" y="${yStart + idx * lineH}" ${attrs}>${_esc(ln)}</text>`)
      .join("");
  }

  function _matchesQuery(text, query) {
    const q = String(query || "").trim().toLowerCase();
    if (!q) return false;
    return String(text || "").toLowerCase().includes(q);
  }

  function _visibleItems(card, isDraft) {
    const items = Array.isArray(card && card.items) ? card.items : [];
    return isDraft ? items : items.filter((it) => it && it.state === "accepted");
  }

  function _branchDefs(card) {
    const raw = Array.isArray(card && card.branches) && card.branches.length
      ? card.branches
      : DEFAULT_BRANCHES;
    const map = new Map();
    raw.forEach((b) => {
      if (b && b.id) map.set(String(b.id), { id: String(b.id), label: String(b.label || b.id), sub: String(b.sub || "") });
    });
    DEFAULT_BRANCHES.forEach((b) => {
      if (!map.has(b.id)) map.set(b.id, b);
    });
    LEGACY_BRANCHES.forEach((b) => {
      if (!map.has(b.id)) map.set(b.id, b);
    });
    return Array.from(map.values());
  }

  /**
   * View 1: Smooth Cubic Bézier Mind Tree (NotebookLM-style collapsible & in-SVG checkbox curation).
   */
  function renderMindTree(card, opts) {
    const options = opts || {};
    const isDraft = options.mode ? options.mode === "draft" : (card && card.status === "draft");
    const collapsed = options.collapsedBranches || {};
    const query = options.query || "";
    const selectedItemId = options.selectedItemId || "";
    const items = _visibleItems(card, isDraft);
    const branchDefs = _branchDefs(card);

    const activeBranches = branchDefs
      .map((b) => ({
        ...b,
        leaves: items.filter((it) => String(it.branch_id || "core") === b.id),
      }))
      .filter((b) => b.leaves.length > 0);

    if (!activeBranches.length) {
      return {
        svg: `<svg class="kn-svg" data-kn-svg="mindtree" width="680" height="220" viewBox="0 0 680 220" xmlns="http://www.w3.org/2000/svg">
          <text x="340" y="114" text-anchor="middle" font-size="13" fill="var(--muted)">暂无可展示的已勾选要点，请先勾选至少 1 条洞察。</text>
        </svg>`,
        width: 680,
        height: 220,
        nodeCount: 0,
      };
    }

    const rootX = 16;
    const rootW = 206;
    const branchX = 258;
    const branchW = 114;
    const branchH = 56;
    const leafX = 408;
    const leafW = 382;
    const leafGap = 12;
    const branchGap = 22;
    const padY = 20;

    const rootText = (card && (card.conclusion || card.title)) || "阶段性知识总结";
    const rootLines = _wrapText(rootText, 19, 5);
    const rootH = Math.max(132, 74 + rootLines.length * 21);

    let curY = padY;
    const laidBranches = activeBranches.map((b) => {
      const isCol = Boolean(collapsed[b.id]);
      const laidLeaves = isCol
        ? []
        : b.leaves.map((it) => {
            const lines = _wrapText(it.title || "", 33, 3);
            const h = 40 + lines.length * 20;
            return { ...it, lines, h };
          });
      const leavesBlockH = laidLeaves.length
        ? laidLeaves.reduce((sum, lf) => sum + lf.h, 0) + (laidLeaves.length - 1) * leafGap
        : branchH;
      const blockH = Math.max(branchH, leavesBlockH);
      const startY = curY;
      const by = startY + (blockH - branchH) / 2;
      let ly = startY + (blockH - leavesBlockH) / 2;
      laidLeaves.forEach((lf) => {
        lf.y = ly;
        ly += lf.h + leafGap;
      });
      curY += blockH + branchGap;
      return {
        ...b,
        isCollapsed: isCol,
        y: by,
        leaves: laidLeaves,
        totalCount: b.leaves.length,
        acceptedCount: b.leaves.filter((x) => x.state === "accepted").length,
      };
    });

    const totalH = Math.max(250, Math.ceil(curY - branchGap + padY));
    const totalW = leafX + leafW + 16;
    const rootY = (totalH - rootH) / 2;
    const rootOutX = rootX + rootW;
    const rootOutY = rootY + rootH / 2;

    let paths = "";
    let nodes = "";
    let nodeCount = 1;

    // Root conclusion node
    const dateLabel = (card && card.date) || "";
    const srcCnt = Array.isArray(card && card.sources) ? card.sources.length : 0;
    nodes += `
      <g class="kn-svg-root">
        <rect x="${rootX}" y="${rootY}" width="${rootW}" height="${rootH}" rx="14" fill="var(--card)" stroke="var(--accent)" stroke-width="2" />
        <rect x="${rootX}" y="${rootY + 14}" width="4" height="${rootH - 28}" rx="2" fill="var(--accent)" />
        <text x="${rootX + 15}" y="${rootY + 26}" font-size="12" font-weight="600" fill="var(--accent)">核心认知${dateLabel ? " · " + _esc(dateLabel) : ""}</text>
        ${_renderLines(rootLines, rootX + 15, rootY + 51, 21, 'font-size="13.5" font-weight="600" fill="var(--fg)"')}
        <text x="${rootX + 15}" y="${rootY + rootH - 14}" font-size="11.5" fill="var(--muted)">${srcCnt > 1 ? `${srcCnt} 类来源提炼` : "知识脉络"}</text>
      </g>
    `;

    laidBranches.forEach((b) => {
      nodeCount += 1;
      const bInX = branchX;
      const bInY = b.y + branchH / 2;
      const bOutX = branchX + branchW;
      const c1x = rootOutX + (bInX - rootOutX) * 0.52;
      const isExtra = b.id === "extra" || b.id === "reflect";
      const shortBranchLbl = String(b.label || b.id).slice(0, 6);

      paths += `<path d="M ${rootOutX} ${rootOutY} C ${c1x} ${rootOutY}, ${c1x} ${bInY}, ${bInX} ${bInY}" fill="none" stroke="${isExtra ? "var(--muted)" : "var(--accent)"}" stroke-width="${isExtra ? "1.4" : "1.9"}" ${isExtra ? 'stroke-dasharray="5 5" opacity="0.55"' : 'opacity="0.82"'} />`;

      nodes += `
        <g class="kn-svg-btn" data-kn-action="toggle-branch" data-branch-id="${_esc(b.id)}">
          <rect class="kn-svg-box" x="${branchX}" y="${b.y}" width="${branchW}" height="${branchH}" rx="12" fill="var(--card)" stroke="var(--md-sys-color-outline)" stroke-width="1.2" ${isExtra ? 'stroke-dasharray="4 3"' : ""} />
          <text x="${branchX + 12}" y="${b.y + 24}" font-size="12.5" font-weight="600" fill="var(--fg)">${_esc(shortBranchLbl)}</text>
          <text x="${branchX + 12}" y="${b.y + 43}" font-size="11.5" fill="var(--muted)">${b.acceptedCount}/${b.totalCount} 已选</text>
          <circle cx="${branchX + branchW - 15}" cy="${b.y + branchH / 2}" r="9" fill="var(--md-sys-color-secondary-container)" />
          <text x="${branchX + branchW - 15}" y="${b.y + branchH / 2 + 4}" text-anchor="middle" font-size="12.5" font-weight="600" fill="var(--fg)">${b.isCollapsed ? "+" : "−"}</text>
        </g>
      `;

      b.leaves.forEach((lf) => {
        nodeCount += 1;
        const lInX = leafX;
        const lInY = lf.y + lf.h / 2;
        const c2x = bOutX + (lInX - bOutX) * 0.52;
        const accepted = lf.state === "accepted";
        const isSel = selectedItemId && String(selectedItemId) === String(lf.id);
        const hit = _matchesQuery(`${lf.title || ""} ${lf.detail || ""} ${lf.source_label || ""}`, query);
        const strokeCol = (hit || isSel) ? "var(--accent)" : "var(--md-sys-color-outline)";

        paths += `<path d="M ${bOutX} ${bInY} C ${c2x} ${bInY}, ${c2x} ${lInY}, ${lInX} ${lInY}" fill="none" stroke="${(hit || isSel) ? "var(--accent)" : "var(--muted)"}" stroke-width="${(hit || isSel) ? "2" : "1.4"}" ${!accepted ? 'stroke-dasharray="4 4" opacity="0.32"' : 'opacity="0.65"'} />`;

        const cbX = leafX + 13;
        const cbY = lf.y + 14;
        const tx = isDraft ? leafX + 40 : leafX + 18;
        const srcTxt = String(lf.source_label || lf.source_type || "").slice(0, 18);
        const badgeW = Math.min(138, Math.max(56, srcTxt.length * 8 + 14));

        nodes += `
          <g class="kn-svg-node ${!accepted ? "is-excluded" : ""} ${isSel ? "is-selected" : ""}" data-kn-action="click-node" data-item-id="${_esc(lf.id)}" opacity="${accepted ? "1" : "0.46"}">
            <rect class="kn-svg-box" x="${leafX}" y="${lf.y}" width="${leafW}" height="${lf.h}" rx="12" fill="var(--card)" stroke="${strokeCol}" stroke-width="${(hit || isSel) ? "2" : "1.2"}" ${!accepted ? 'stroke-dasharray="4 4"' : ""} />
            ${isDraft ? `
              <g class="kn-svg-check" data-kn-action="toggle-item" data-item-id="${_esc(lf.id)}">
                <rect x="${cbX}" y="${cbY}" width="18" height="18" rx="5" fill="${accepted ? "var(--md-sys-color-primary)" : "transparent"}" stroke="${accepted ? "var(--md-sys-color-primary)" : "var(--muted)"}" stroke-width="1.5" />
                ${accepted ? `<path d="M ${cbX + 4.5} ${cbY + 9} L ${cbX + 7.8} ${cbY + 12.2} L ${cbX + 13.5} ${cbY + 5.8}" fill="none" stroke="var(--md-sys-color-on-primary)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />` : ""}
              </g>
            ` : `
              <rect x="${leafX}" y="${lf.y + 10}" width="3.5" height="${lf.h - 20}" rx="2" fill="var(--accent)" />
            `}
            ${_renderLines(lf.lines, tx, lf.y + 25, 20, `font-size="13" font-weight="500" fill="var(--fg)" ${!accepted ? 'text-decoration="line-through"' : ""}`)}
            <text x="${tx}" y="${lf.y + lf.h - 11}" font-size="11.5" fill="var(--muted)">${_esc(lf.role || "洞察")}${lf.user_note ? " · 有批注" : ""}</text>
            ${srcTxt ? `
              <rect x="${leafX + leafW - badgeW - 10}" y="${lf.y + lf.h - 24}" width="${badgeW}" height="18" rx="5" fill="var(--md-sys-color-secondary-container)" />
              <text x="${leafX + leafW - badgeW / 2 - 10}" y="${lf.y + lf.h - 11}" text-anchor="middle" font-size="11.5" fill="var(--fg-2)">${_esc(srcTxt)}</text>
            ` : ""}
          </g>
        `;
      });
    });

    const svg = `<svg class="kn-svg" data-kn-svg="mindtree" width="${totalW}" height="${totalH}" viewBox="0 0 ${totalW} ${totalH}" xmlns="http://www.w3.org/2000/svg">${paths}${nodes}</svg>`;
    return { svg, width: totalW, height: totalH, nodeCount };
  }

  /**
   * View 2: Napkin-Style Causal Infographic (Conclusion-first Editorial Pipeline SVG, zero horizontal scroll).
   */
  function renderInfographic(card, opts) {
    const options = opts || {};
    const isDraft = options.mode ? options.mode === "draft" : (card && card.status === "draft");
    const query = options.query || "";
    const selectedItemId = options.selectedItemId || "";
    const items = _visibleItems(card, isDraft);

    const whys = items.filter((it) => it.branch_id === "why" || it.branch_id === "pain");
    const cores = items.filter((it) => it.branch_id === "core");
    const methods = items.filter((it) => it.branch_id === "method");
    const tail = items.filter((it) => it.branch_id === "reflect" || it.branch_id === "open" || it.branch_id === "extra");

    const colsRaw = [];
    if (whys.length) colsRaw.push({ id: "why", num: "01", title: "底层原因与机理", sub: "为什么会这样", list: whys, accent: false });
    if (cores.length || (!colsRaw.length && !methods.length)) {
      colsRaw.push({ id: "core", num: String(colsRaw.length + 1).padStart(2, "0"), title: "核心认知与洞见", sub: "本质与新理解", list: cores.length ? cores : items, accent: true });
    }
    const rightItems = methods.length ? [...methods, ...tail] : tail;
    if (rightItems.length && (methods.length || cores.length || whys.length)) {
      colsRaw.push({
        id: "method",
        num: String(colsRaw.length + 1).padStart(2, "0"),
        title: methods.length ? "方法原则与延伸" : (isDraft ? "延伸与感受" : "延伸思考"),
        sub: methods.length ? "可复用经验与思考" : (isDraft ? "按需保留" : "个人感悟"),
        list: rightItems,
        accent: !cores.length,
      });
    }
    if (!colsRaw.length && items.length) {
      colsRaw.push({ id: "core", num: "01", title: "核心认知与洞见", sub: "本质与新理解", list: items, accent: true });
    }

    const W = 820;
    const heroY = 16;
    const heroText = (card && (card.conclusion || card.title)) || "核心结论";
    const heroLines = _wrapText(heroText, 60, 3);
    const heroH = 54 + heroLines.length * 22;
    const stageTopY = heroY + heroH + 30;

    const colGap = 16;
    const colCount = Math.max(1, colsRaw.length);
    const colW = Math.floor((W - 36 - colGap * (colCount - 1)) / colCount);
    const maxUnits = colCount === 3 ? 19 : (colCount === 2 ? 31 : 58);

    let maxColH = 160;
    const laidCols = colsRaw.map((col, ci) => {
      const x = 18 + ci * (colW + colGap);
      let cy = stageTopY + 54;
      const cards = col.list.map((it) => {
        const lines = _wrapText(it.title || "", maxUnits, 3);
        const h = 40 + lines.length * 19;
        const c = { ...it, lines, x: x + 10, y: cy, w: colW - 20, h };
        cy += h + 10;
        return c;
      });
      const colH = Math.max(160, cy - stageTopY + 8);
      if (colH > maxColH) maxColH = colH;
      return { ...col, x, w: colW, h: colH, cards };
    });

    const impactY = stageTopY + maxColH + 26;
    const impactH = 66;
    const totalH = impactY + impactH + 20;
    let nodeCount = 1;

    let body = `
      <defs>
        <marker id="kn-inf-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 8 5 L 0 9 z" fill="var(--accent)" />
        </marker>
      </defs>
    `;

    // Hero banner
    body += `
      <g>
        <rect x="20" y="${heroY}" width="${W - 40}" height="${heroH}" rx="14" fill="var(--card)" stroke="var(--accent)" stroke-width="2" />
        <rect x="20" y="${heroY + 14}" width="4.5" height="${heroH - 28}" rx="2" fill="var(--accent)" />
        <text x="38" y="${heroY + 26}" font-size="12" font-weight="600" fill="var(--accent)">核心认知 · ${_esc((card && card.date) || "")}</text>
        ${_renderLines(heroLines, 38, heroY + 52, 22, 'font-size="14" font-weight="600" fill="var(--fg)"')}
      </g>
    `;

    laidCols.forEach((col, ci) => {
      const cx = col.x + col.w / 2;
      body += `<path d="M ${cx} ${heroY + heroH} L ${cx} ${stageTopY - 4}" fill="none" stroke="${col.accent ? "var(--accent)" : "var(--md-sys-color-outline)"}" stroke-width="${col.accent ? "2" : "1.4"}" ${col.accent ? 'marker-end="url(#kn-inf-arrow)"' : ""} />`;
      if (ci < laidCols.length - 1) {
        const ax1 = col.x + col.w;
        const ax2 = laidCols[ci + 1].x - 4;
        const ay = stageTopY + 26;
        body += `<path d="M ${ax1} ${ay} L ${ax2} ${ay}" fill="none" stroke="var(--accent)" stroke-width="1.8" marker-end="url(#kn-inf-arrow)" />`;
      }

      body += `
        <g>
          <rect x="${col.x}" y="${stageTopY}" width="${col.w}" height="${maxColH}" rx="14" fill="var(--card-2)" stroke="${col.accent ? "var(--accent)" : "var(--md-sys-color-outline-variant)"}" stroke-width="${col.accent ? "1.6" : "1.2"}" />
          <circle cx="${col.x + 26}" cy="${stageTopY + 26}" r="13" fill="${col.accent ? "var(--accent)" : "var(--md-sys-color-secondary-container)"}" />
          <text x="${col.x + 26}" y="${stageTopY + 30}" text-anchor="middle" font-size="12" font-weight="700" fill="${col.accent ? "var(--accent-fg)" : "var(--fg)"}">${_esc(col.num)}</text>
          <text x="${col.x + 48}" y="${stageTopY + 24}" font-size="13" font-weight="600" fill="var(--fg)">${_esc(col.title)}</text>
          <text x="${col.x + 48}" y="${stageTopY + 40}" font-size="12" fill="var(--muted)">${_esc(col.sub)}</text>
        </g>
      `;

      col.cards.forEach((it) => {
        nodeCount += 1;
        const accepted = it.state === "accepted";
        const isSel = selectedItemId && String(selectedItemId) === String(it.id);
        const hit = _matchesQuery(`${it.title || ""} ${it.source_label || ""}`, query);
        const tx = isDraft ? it.x + 34 : it.x + 12;

        body += `
          <g class="kn-svg-node ${!accepted ? "is-excluded" : ""}" data-kn-action="click-node" data-item-id="${_esc(it.id)}" opacity="${accepted ? "1" : "0.44"}">
            <rect class="kn-svg-box" x="${it.x}" y="${it.y}" width="${it.w}" height="${it.h}" rx="10" fill="var(--card)" stroke="${(hit || isSel) ? "var(--accent)" : "var(--md-sys-color-card-border)"}" stroke-width="${(hit || isSel) ? "2" : "1.1"}" ${!accepted ? 'stroke-dasharray="4 4"' : ""} />
            ${isDraft ? `
              <g class="kn-svg-check" data-kn-action="toggle-item" data-item-id="${_esc(it.id)}">
                <rect x="${it.x + 10}" y="${it.y + 12}" width="16" height="16" rx="4" fill="${accepted ? "var(--md-sys-color-primary)" : "transparent"}" stroke="${accepted ? "var(--md-sys-color-primary)" : "var(--muted)"}" stroke-width="1.5" />
                ${accepted ? `<path d="M ${it.x + 13.5} ${it.y + 20} L ${it.x + 16.5} ${it.y + 23} L ${it.x + 22.2} ${it.y + 17}" fill="none" stroke="var(--md-sys-color-on-primary)" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" />` : ""}
              </g>
            ` : ""}
            ${_renderLines(it.lines, tx, it.y + 23, 18, `font-size="12" font-weight="500" fill="var(--fg)" ${!accepted ? 'text-decoration="line-through"' : ""}`)}
            <text x="${tx}" y="${it.y + it.h - 10}" font-size="12" fill="var(--muted)">${_esc(it.source_label || it.role || "")}</text>
          </g>
        `;
      });
    });

    const headline = (card && card.kb_impact && card.kb_impact.headline)
      ? String(card.kb_impact.headline)
      : (isDraft ? "收纳归档后将自动计算与历史知识的强/弱关联演进" : "已作为独立课题沉淀进个人知识库");
    const headlineLines = _wrapText(headline, 76, 1);

    body += `
      <path d="M ${W / 2} ${stageTopY + maxColH} L ${W / 2} ${impactY - 4}" fill="none" stroke="var(--accent)" stroke-width="1.6" marker-end="url(#kn-inf-arrow)" />
      <g class="kn-svg-btn" data-kn-action="set-diagram" data-diagram="ego">
        <rect class="kn-svg-box" x="20" y="${impactY}" width="${W - 40}" height="${impactH}" rx="12" fill="var(--card)" stroke="var(--md-sys-color-outline-variant)" stroke-width="1.2" />
        <text x="38" y="${impactY + 25}" font-size="12" font-weight="600" fill="var(--accent)">知识库动态影响（查看直接关联的知识演化 →）</text>
        ${_renderLines(headlineLines, 38, impactY + 47, 18, 'font-size="12.5" fill="var(--fg)"')}
      </g>
    `;
    nodeCount += 1;

    const svg = `<svg class="kn-svg" data-kn-svg="infographic" width="${W}" height="${totalH}" viewBox="0 0 ${W} ${totalH}" xmlns="http://www.w3.org/2000/svg">${body}</svg>`;
    return { svg, width: W, height: totalH, nodeCount };
  }

  /**
   * View 3: Bounded O(1) 1-Hop Ego Evolution SVG (replaces heavy infinite whiteboards; always <= 11 nodes).
   */
  function renderEgoGraph(egoData, opts) {
    const options = opts || {};
    const query = options.query || "";
    const selectedPeerId = options.selectedPeerId || "";
    const center = (egoData && egoData.center) || {};
    const strongList = Array.isArray(egoData && egoData.strong) ? egoData.strong.slice(0, 4) : [];
    const weakList = Array.isArray(egoData && egoData.weak) ? egoData.weak.slice(0, 4) : [];

    const sideCount = Math.max(strongList.length, weakList.length, 1);
    const sideW = 228;
    const sideH = 92;
    const sGap = 20;
    const W = 860;
    const H = Math.max(340, 104 + sideCount * sideH + Math.max(0, sideCount - 1) * sGap);
    const cx = W / 2;
    const cy = H / 2 + 10;
    const centerW = 236;
    const centerH = 158;

    let paths = `
      <defs>
        <marker id="kn-ego-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M 0 1 L 8 5 L 0 9 z" fill="var(--accent)" />
        </marker>
      </defs>
      <ellipse cx="${cx}" cy="${cy}" rx="350" ry="${Math.min(H / 2 - 36, 165)}" fill="none" stroke="var(--md-sys-color-outline-variant)" stroke-width="1" stroke-dasharray="3 6" opacity="0.7" />
      <text x="20" y="26" font-size="12" font-weight="600" fill="var(--accent)">━━ 强关联（延续 / 补充 / 修订旧观点）</text>
      <text x="${W - 20}" y="26" text-anchor="end" font-size="12" font-weight="600" fill="var(--muted)">┄┄ 弱关联（跨话题 / 跨来源灵感呼应）</text>
    `;
    let nodes = "";
    let nodeCount = 1;

    if (!strongList.length) {
      nodes += `
        <rect x="20" y="${cy - 40}" width="${sideW}" height="80" rx="12" fill="var(--card-2)" stroke="var(--md-sys-color-outline-variant)" stroke-dasharray="4 4" />
        <text x="${20 + sideW / 2}" y="${cy - 4}" text-anchor="middle" font-size="12.5" fill="var(--muted)">暂无强关联历史知识</text>
        <text x="${20 + sideW / 2}" y="${cy + 18}" text-anchor="middle" font-size="12" fill="var(--faint)">继续沉淀同课题后自动连线</text>
      `;
    } else {
      const blockH = strongList.length * sideH + (strongList.length - 1) * sGap;
      let sy = cy - blockH / 2;
      strongList.forEach((lk) => {
        nodeCount += 1;
        const x = 20;
        const y = sy;
        sy += sideH + sGap;
        const x1 = x + sideW;
        const y1 = y + sideH / 2;
        const x2 = cx - centerW / 2 - 4;
        const y2 = cy;
        const mx = (x1 + x2) / 2;
        const isSel = selectedPeerId && String(selectedPeerId) === String(lk.peer_card_id);
        const hit = _matchesQuery(`${lk.peer_title || ""} ${lk.explanation || ""}`, query);
        const relLbl = String(lk.relation_label || "强关联");
        const pillW = Math.min(104, Math.max(70, relLbl.length * 13 + 16));

        paths += `<path d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" fill="none" stroke="var(--accent)" stroke-width="${(isSel || hit) ? "2.6" : "1.9"}" marker-end="url(#kn-ego-arrow)" />`;
        paths += `<rect x="${mx - pillW / 2}" y="${(y1 + y2) / 2 - 11}" width="${pillW}" height="22" rx="11" fill="var(--card)" stroke="var(--accent)" stroke-width="1" />`;
        paths += `<text x="${mx}" y="${(y1 + y2) / 2 + 4}" text-anchor="middle" font-size="12" font-weight="500" fill="var(--accent)">${_esc(relLbl)}</text>`;

        const tLines = _wrapText(lk.peer_title || "", 21, 2);
        nodes += `
          <g class="kn-svg-node ${isSel ? "is-selected" : ""}" data-kn-action="click-link" data-peer-id="${_esc(lk.peer_card_id)}">
            <rect class="kn-svg-box" x="${x}" y="${y}" width="${sideW}" height="${sideH}" rx="12" fill="var(--card)" stroke="var(--accent)" stroke-width="${(isSel || hit) ? "2.2" : "1.4"}" />
            <text x="${x + 14}" y="${y + 22}" font-size="12" fill="var(--muted)">${_esc(lk.peer_date || "")} · 强关联</text>
            ${_renderLines(tLines, x + 14, y + 43, 19, 'font-size="12.5" font-weight="600" fill="var(--fg)"')}
            <text x="${x + 14}" y="${y + sideH - 11}" font-size="12" fill="var(--accent)">点击对比演变 →</text>
          </g>
        `;
      });
    }

    if (!weakList.length) {
      nodes += `
        <rect x="${W - sideW - 20}" y="${cy - 40}" width="${sideW}" height="80" rx="12" fill="var(--card-2)" stroke="var(--md-sys-color-outline-variant)" stroke-dasharray="4 4" />
        <text x="${W - sideW / 2 - 20}" y="${cy - 4}" text-anchor="middle" font-size="12.5" fill="var(--muted)">暂无跨话题弱关联</text>
        <text x="${W - sideW / 2 - 20}" y="${cy + 18}" text-anchor="middle" font-size="12" fill="var(--faint)">共享概念/方法论时自动呼应</text>
      `;
    } else {
      const blockH = weakList.length * sideH + (weakList.length - 1) * sGap;
      let wy = cy - blockH / 2;
      weakList.forEach((lk) => {
        nodeCount += 1;
        const x = W - sideW - 20;
        const y = wy;
        wy += sideH + sGap;
        const x1 = cx + centerW / 2;
        const y1 = cy;
        const x2 = x;
        const y2 = y + sideH / 2;
        const mx = (x1 + x2) / 2;
        const isSel = selectedPeerId && String(selectedPeerId) === String(lk.peer_card_id);
        const hit = _matchesQuery(`${lk.peer_title || ""} ${lk.explanation || ""}`, query);
        const relLbl = String(lk.relation_label || "弱关联");
        const pillW = Math.min(104, Math.max(70, relLbl.length * 13 + 16));

        paths += `<path d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" fill="none" stroke="${(isSel || hit) ? "var(--accent)" : "var(--muted)"}" stroke-width="${(isSel || hit) ? "2.1" : "1.4"}" stroke-dasharray="5 5" opacity="0.82" />`;
        paths += `<rect x="${mx - pillW / 2}" y="${(y1 + y2) / 2 - 11}" width="${pillW}" height="22" rx="11" fill="var(--card)" stroke="var(--md-sys-color-outline)" stroke-width="1" />`;
        paths += `<text x="${mx}" y="${(y1 + y2) / 2 + 4}" text-anchor="middle" font-size="12" fill="var(--muted)">${_esc(relLbl)}</text>`;

        const tLines = _wrapText(lk.peer_title || "", 21, 2);
        nodes += `
          <g class="kn-svg-node ${isSel ? "is-selected" : ""}" data-kn-action="click-link" data-peer-id="${_esc(lk.peer_card_id)}">
            <rect class="kn-svg-box" x="${x}" y="${y}" width="${sideW}" height="${sideH}" rx="12" fill="var(--card)" stroke="${(isSel || hit) ? "var(--accent)" : "var(--md-sys-color-outline)"}" stroke-width="1.3" stroke-dasharray="5 4" />
            <text x="${x + 14}" y="${y + 22}" font-size="12" fill="var(--muted)">${_esc(lk.peer_date || "")} · 弱关联</text>
            ${_renderLines(tLines, x + 14, y + 43, 19, 'font-size="12.5" font-weight="500" fill="var(--fg)"')}
            <text x="${x + 14}" y="${y + sideH - 11}" font-size="12" fill="var(--muted)">点击查看呼应 →</text>
          </g>
        `;
      });
    }

    const cTitleLines = _wrapText(center.title || "当前知识卡", 20, 2);
    const cConcLines = _wrapText(center.conclusion || "", 24, 3);
    nodes += `
      <g>
        <rect x="${cx - centerW / 2 - 6}" y="${cy - centerH / 2 - 6}" width="${centerW + 12}" height="${centerH + 12}" rx="20" fill="none" stroke="var(--accent)" stroke-width="1" opacity="0.25" />
        <rect x="${cx - centerW / 2}" y="${cy - centerH / 2}" width="${centerW}" height="${centerH}" rx="16" fill="var(--card)" stroke="var(--accent)" stroke-width="2.2" />
        <text x="${cx - centerW / 2 + 16}" y="${cy - centerH / 2 + 24}" font-size="12" font-weight="600" fill="var(--accent)">当前焦点 · ${_esc(center.date || "")}</text>
        ${_renderLines(cTitleLines, cx - centerW / 2 + 16, cy - centerH / 2 + 47, 20, 'font-size="13.5" font-weight="700" fill="var(--fg)"')}
        ${_renderLines(cConcLines, cx - centerW / 2 + 16, cy - centerH / 2 + 92, 18, 'font-size="12" fill="var(--fg-2)"')}
      </g>
    `;

    const svg = `<svg class="kn-svg" data-kn-svg="ego" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">${paths}${nodes}</svg>`;
    return { svg, width: W, height: H, nodeCount };
  }

  function _sanitizeSvgColor(raw, fallback) {
    const fb = fallback || "Canvas";
    const v = String(raw ?? "").trim();
    if (!v || v.length > 120) return fb;
    if (/[<>"'&;\\`\r\n]/.test(v) || /\b(?:url|expression|javascript)\s*\(/i.test(v)) return fb;
    if (/^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/.test(v)) return v;
    if (/^[a-zA-Z]{3,32}$/.test(v)) return v;
    if (/^(?:rgb|rgba|hsl|hsla|hwb|lab|lch|oklab|oklch|color|color-mix)\([0-9a-zA-Z\s.,%\/+-]+\)$/.test(v)) {
      return v;
    }
    return fb;
  }

  /**
   * Resolve CSS custom properties into standalone SVG XML for clean SVG & 2x PNG export.
   */
  function serializeResolvedSvg(svgEl) {
    if (!svgEl || typeof XMLSerializer === "undefined") return null;
    const cs = typeof getComputedStyle === "function" ? getComputedStyle(document.documentElement) : null;
    const tokenNames = [
      "--bg", "--card", "--card-2", "--fg", "--fg-2", "--muted", "--faint",
      "--accent", "--accent-soft", "--accent-fg",
      "--md-sys-color-primary", "--md-sys-color-on-primary",
      "--md-sys-color-secondary-container", "--md-sys-color-outline",
      "--md-sys-color-outline-variant", "--md-sys-color-card-border",
    ];
    let xml = new XMLSerializer().serializeToString(svgEl);
    if (cs) {
      tokenNames.forEach((tok) => {
        const val = (cs.getPropertyValue(tok) || "").trim();
        if (val) xml = xml.split(`var(${tok})`).join(_esc(val));
      });
    }
    const rawBg = cs ? (cs.getPropertyValue("--card") || "").trim() : "";
    const safeBg = _esc(_sanitizeSvgColor(rawBg, "Canvas"));
    const fontVal = (cs && (cs.getPropertyValue("--font") || "").trim()) ||
      "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Hiragino Sans GB', sans-serif";
    const safeFont = _esc(fontVal.replace(/"/g, "'"));
    const rawW = Number(svgEl.getAttribute("width"));
    const rawH = Number(svgEl.getAttribute("height"));
    const w = Number.isFinite(rawW) && rawW > 0 ? rawW : 940;
    const h = Number.isFinite(rawH) && rawH > 0 ? rawH : 420;
    xml = xml.replace(/(<svg[^>]*)>/, `$1 font-family="${safeFont}"><rect width="${w}" height="${h}" fill="${safeBg}" />`);
    return { xml, width: w, height: h };
  }

  function exportDiagram(svgEl, format, baseName, opts) {
    const resolved = serializeResolvedSvg(svgEl);
    if (!resolved) return false;
    const options = opts && typeof opts === "object" ? opts : {};
    const safeName = String(baseName || "knowledge-map").replace(/[^\w\u4e00-\u9fff-]+/g, "-").slice(0, 60) || "knowledge-map";
    if (format === "svg") {
      const blob = new Blob([resolved.xml], { type: "image/svg+xml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${safeName}.svg`;
      a.click();
      setTimeout(() => {
        try { URL.revokeObjectURL(url); } catch (_) {}
      }, 1000);
      return true;
    }
    const img = new Image();
    const svgBlob = new Blob([resolved.xml], { type: "image/svg+xml;charset=utf-8" });
    const svgUrl = URL.createObjectURL(svgBlob);
    let svgRevoked = false;
    const revokeSvgUrl = () => {
      if (svgRevoked) return;
      svgRevoked = true;
      try { URL.revokeObjectURL(svgUrl); } catch (_) {}
    };
    const reportPngFailure = (reason) => {
      revokeSvgUrl();
      if (typeof options.onError === "function") {
        try { options.onError(reason); } catch (_) {}
      }
      if (typeof globalScope.showToast === "function") {
        globalScope.showToast("PNG 导出失败，请重试或改用 SVG 导出");
      }
    };
    img.onload = function () {
      try {
        const scale = 2;
        const canvas = document.createElement("canvas");
        canvas.width = resolved.width * scale;
        canvas.height = resolved.height * scale;
        const ctx = canvas.getContext("2d");
        if (ctx) {
          ctx.scale(scale, scale);
          ctx.drawImage(img, 0, 0);
        }
        revokeSvgUrl();
        canvas.toBlob((pngBlob) => {
          if (!pngBlob) {
            reportPngFailure(new Error("canvas.toBlob returned empty"));
            return;
          }
          const pUrl = URL.createObjectURL(pngBlob);
          const a = document.createElement("a");
          a.href = pUrl;
          a.download = `${safeName}.png`;
          a.click();
          setTimeout(() => {
            try { URL.revokeObjectURL(pUrl); } catch (_) {}
          }, 1000);
        }, "image/png");
      } catch (err) {
        reportPngFailure(err);
      }
    };
    img.onerror = function (ev) {
      reportPngFailure(ev || new Error("svg image decode failed"));
    };
    img.src = svgUrl;
    return true;
  }

  globalScope.RawKnowledgeDiagram = {
    renderMindTree,
    renderInfographic,
    renderEgoGraph,
    serializeResolvedSvg,
    exportDiagram,
    _wrapText,
  };
})(typeof window !== "undefined" ? window : globalThis);
