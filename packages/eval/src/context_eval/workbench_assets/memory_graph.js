// ==================== Pure-SVG Interactive Provenance Graph Engine (REC-150) ====================
// Zero-dependency deterministic layered DAG (Flow) & Focused Ego-Graph renderer.
// Exposes `window.RawMemoryGraph` for Memory Atlas (`memory_atlas.js`) and Node layout unit tests.

(function (globalScope) {
  "use strict";

  const FLOW_COL_TITLES = ["情景与来源", "原文证据", "记忆与决策"];
  const EGO_COL_TITLES = ["上游情景", "支撑原文", "聚焦中心", "衍生与关联"];
  const EGO_EPISODE_COL_TITLES = ["聚焦情景", "情景原文", "衍生记忆与决策"];
  const EGO_RAW_COL_TITLES = ["上游情景", "相邻原文", "聚焦原文", "衍生记忆与决策"];

  const NODE_DIMS = {
    episode: { w: 206, h: 52 },
    source: { w: 206, h: 52 },
    raw: { w: 220, h: 54 },
    memory: { w: 236, h: 58 },
    decision: { w: 236, h: 58 },
    default: { w: 220, h: 54 },
  };

  const COMPACT_EGO_DIMS = {
    episode: { w: 162, h: 54 },
    source: { w: 162, h: 54 },
    raw: { w: 168, h: 56 },
    memory: { w: 178, h: 58 },
    decision: { w: 178, h: 58 },
    default: { w: 170, h: 56 },
  };

  const COL_GAP = 108;
  const ROW_GAP = 16;
  const PAD_X = 36;
  const PAD_TOP = 54;
  const PAD_BOTTOM = 44;
  const ARC_MARGIN = 96;

  const COMPACT_EGO_MAX_NODES = 18;
  const COMPACT_EGO_COL_GAP = 24;
  const COMPACT_EGO_ROW_GAP = 14;
  const COMPACT_EGO_PAD_X = 12;
  const COMPACT_EGO_PAD_TOP = 46;
  const COMPACT_EGO_PAD_BOTTOM = 32;
  const COMPACT_EGO_ARC_MARGIN = 34;
  const MAX_RENDER_NODES = 180;
  const MAX_RENDER_EDGES = 450;

  function _esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[c]));
  }

  function _truncateLabel(text, maxUnits) {
    const str = String(text || "").replace(/\s+/g, " ").trim();
    if (!str) return "";
    let units = 0;
    let out = "";
    for (let i = 0; i < str.length; i++) {
      const code = str.charCodeAt(i);
      const w = code > 0x2e7f ? 1.85 : 1.0;
      if (units + w > maxUnits) {
        return out.trimEnd() + "…";
      }
      units += w;
      out += str[i];
    }
    return out;
  }

  function _fallbackColumn(nodeKind, mode, isFocus) {
    if (mode === "ego") {
      if (isFocus) return 2;
      if (nodeKind === "episode" || nodeKind === "source") return 0;
      if (nodeKind === "raw") return 1;
      return 3;
    }
    if (nodeKind === "episode" || nodeKind === "source") return 0;
    if (nodeKind === "raw") return 1;
    return 2;
  }

  function _edgePriority(kind) {
    const order = {
      grounded_by: 1,
      in_episode: 2,
      supersedes: 3,
      shared_evidence: 4,
      shared_entity: 5,
      l1_link: 6,
    };
    return order[kind] || 9;
  }

  function _normalizeGraph(graphData) {
    const raw = graphData && typeof graphData === "object" ? graphData : {};
    const mode = raw.mode === "ego" ? "ego" : "flow";
    const focusId = raw.focus_id ? String(raw.focus_id) : null;
    const rawNodes = Array.isArray(raw.nodes) ? raw.nodes : [];
    const rawEdges = Array.isArray(raw.edges) ? raw.edges : [];

    const isCompactEgo = mode === "ego" && rawNodes.length > 0 && rawNodes.length <= COMPACT_EGO_MAX_NODES;
    const dimsTable = isCompactEgo ? COMPACT_EGO_DIMS : NODE_DIMS;

    let nodes = [];
    const nodeMap = new Map();
    rawNodes.forEach((n) => {
      if (!n || !n.id) return;
      const id = String(n.id);
      if (nodeMap.has(id)) return;
      const nodeKind = String(n.node_kind || "memory");
      const isFocus = Boolean(n.is_focus || (focusId && id === focusId));
      const col = Number.isInteger(n.column) ? Number(n.column) : _fallbackColumn(nodeKind, mode, isFocus);
      const dims = dimsTable[nodeKind] || dimsTable.default;
      const item = {
        id,
        node_kind: nodeKind,
        column: col,
        label: String(n.label || id),
        sublabel: String(n.sublabel || ""),
        project: String(n.project || ""),
        project_display: String(n.project_display || ""),
        kind: String(n.kind || nodeKind),
        privacy_tier: String(n.privacy_tier || "shareable"),
        status: String(n.status || "active"),
        degree: Number(n.degree || 0),
        is_focus: isFocus,
        meta: n.meta && typeof n.meta === "object" ? n.meta : {},
        w: dims.w,
        h: dims.h,
      };
      nodes.push(item);
      nodeMap.set(id, item);
    });

    let edges = [];
    const seenEdges = new Set();
    rawEdges.forEach((e, idx) => {
      if (!e || !e.src || !e.dst) return;
      const src = String(e.src);
      const dst = String(e.dst);
      if (src === dst || !nodeMap.has(src) || !nodeMap.has(dst)) return;
      const edgeKind = String(e.edge_kind || "grounded_by");
      const dedupeKey = `${src}|${dst}|${edgeKind}`;
      if (seenEdges.has(dedupeKey)) return;
      seenEdges.add(dedupeKey);
      edges.push({
        id: String(e.id || `edge_${idx}_${src}_${dst}`),
        src,
        dst,
        edge_kind: edgeKind,
        weight: Number(e.weight || 1),
        label: String(e.label || ""),
      });
    });

    // Ensure degree reflects visible edges if backend omitted or zeroed it
    const degCounter = new Map();
    const weightCounter = new Map();
    const groundedCounter = new Map();
    const focusNeighbors = new Set();
    edges.forEach((e) => {
      const w = Number.isFinite(e.weight) ? e.weight : 1;
      degCounter.set(e.src, (degCounter.get(e.src) || 0) + 1);
      degCounter.set(e.dst, (degCounter.get(e.dst) || 0) + 1);
      weightCounter.set(e.src, (weightCounter.get(e.src) || 0) + w);
      weightCounter.set(e.dst, (weightCounter.get(e.dst) || 0) + w);
      if (focusId) {
        if (e.src === focusId) focusNeighbors.add(e.dst);
        else if (e.dst === focusId) focusNeighbors.add(e.src);
      }
      if (e.edge_kind === "grounded_by") {
        const sNode = nodeMap.get(e.src);
        const dNode = nodeMap.get(e.dst);
        if (sNode && sNode.node_kind === "raw") {
          groundedCounter.set(e.src, (groundedCounter.get(e.src) || 0) + 1);
        }
        if (dNode && dNode.node_kind === "raw") {
          groundedCounter.set(e.dst, (groundedCounter.get(e.dst) || 0) + 1);
        }
      }
    });
    nodes.forEach((n) => {
      const calcDeg = degCounter.get(n.id) || 0;
      if (n.degree < calcDeg) n.degree = calcDeg;
      const metaRefCount = Number(
        (n.meta && (n.meta.artifact_count || n.meta.owner_count || n.meta.derived_count || n.meta.shared_count)) || 0,
      );
      const visibleGrounded = groundedCounter.get(n.id) || 0;
      n.hub_count = Math.max(metaRefCount, visibleGrounded);
      n.is_hub = n.node_kind === "raw" && (n.hub_count >= 2 || Boolean(n.meta && n.meta.is_shared_hub));
    });

    // Deterministic client-side node/edge cap to keep SVG DOM bounded on large vaults
    const rawNodeCount = nodes.length;
    const rawEdgeCount = edges.length;
    let clientCapped = false;

    if (nodes.length > MAX_RENDER_NODES) {
      clientCapped = true;
      const ranked = nodes.slice().sort((a, b) => {
        if (a.is_focus !== b.is_focus) return a.is_focus ? -1 : 1;
        const aNear = focusNeighbors.has(a.id);
        const bNear = focusNeighbors.has(b.id);
        if (aNear !== bNear) return aNear ? -1 : 1;
        if (a.is_hub !== b.is_hub) return a.is_hub ? -1 : 1;
        const aw = weightCounter.get(a.id) || 0;
        const bw = weightCounter.get(b.id) || 0;
        if (aw !== bw) return bw - aw;
        if (a.degree !== b.degree) return b.degree - a.degree;
        if ((a.status === "active") !== (b.status === "active")) return a.status === "active" ? -1 : 1;
        return a.id.localeCompare(b.id);
      });
      const keptIds = new Set(ranked.slice(0, MAX_RENDER_NODES).map((n) => n.id));
      nodes = nodes.filter((n) => keptIds.has(n.id));
      edges = edges.filter((e) => keptIds.has(e.src) && keptIds.has(e.dst));
    }

    if (edges.length > MAX_RENDER_EDGES) {
      clientCapped = true;
      edges = edges
        .slice()
        .sort((a, b) => {
          const aFocus = Boolean(focusId && (a.src === focusId || a.dst === focusId));
          const bFocus = Boolean(focusId && (b.src === focusId || b.dst === focusId));
          if (aFocus !== bFocus) return aFocus ? -1 : 1;
          const aw = Number.isFinite(a.weight) ? a.weight : 1;
          const bw = Number.isFinite(b.weight) ? b.weight : 1;
          if (aw !== bw) return bw - aw;
          const ap = _edgePriority(a.edge_kind);
          const bp = _edgePriority(b.edge_kind);
          if (ap !== bp) return ap - bp;
          return a.src.localeCompare(b.src) || a.dst.localeCompare(b.dst) || a.id.localeCompare(b.id);
        })
        .slice(0, MAX_RENDER_EDGES);
    }

    const baseStats = raw.stats && typeof raw.stats === "object" ? { ...raw.stats } : {};
    if (clientCapped) {
      baseStats.client_capped = true;
      baseStats.raw_node_count = rawNodeCount;
      baseStats.raw_edge_count = rawEdgeCount;
      baseStats.rendered_node_count = nodes.length;
      baseStats.rendered_edge_count = edges.length;
    }

    return {
      mode,
      focus_id: focusId,
      isCompactEgo,
      truncated: Boolean(raw.truncated || clientCapped),
      nodes,
      edges,
      stats: baseStats,
    };
  }

  function _countCrossings(leftIds, rightIds, adj) {
    const leftPos = new Map(leftIds.map((id, i) => [id, i]));
    const rightPos = new Map(rightIds.map((id, i) => [id, i]));
    const pairs = [];
    leftIds.forEach((lid) => {
      const lp = leftPos.get(lid);
      const nbs = adj.get(lid) || [];
      nbs.forEach((rid) => {
        if (rightPos.has(rid)) pairs.push([lp, rightPos.get(rid)]);
      });
    });
    let crossings = 0;
    for (let i = 0; i < pairs.length; i++) {
      for (let j = i + 1; j < pairs.length; j++) {
        const [a1, b1] = pairs[i];
        const [a2, b2] = pairs[j];
        if ((a1 < a2 && b1 > b2) || (a1 > a2 && b1 < b2)) crossings += 1;
      }
    }
    return crossings;
  }

  /**
   * Pure deterministic Sugiyama-lite layered DAG layout with barycenter ordering.
   * Safe to run in Node without DOM.
   */
  function computeLayout(graphData) {
    const g = _normalizeGraph(graphData);
    if (!g.nodes.length) {
      return {
        mode: g.mode,
        focus_id: g.focus_id,
        truncated: g.truncated,
        stats: g.stats,
        width: 640,
        height: 320,
        columns: [],
        nodes: [],
        nodeMap: new Map(),
        edges: [],
      };
    }

    // Group active non-empty columns in ascending order
    const colBuckets = new Map();
    g.nodes.forEach((n) => {
      if (!colBuckets.has(n.column)) colBuckets.set(n.column, []);
      colBuckets.get(n.column).push(n);
    });
    const sortedColKeys = Array.from(colBuckets.keys()).sort((a, b) => a - b);

    // Deterministic initial ordering inside each column
    sortedColKeys.forEach((ck) => {
      colBuckets.get(ck).sort((a, b) => {
        if (a.is_focus !== b.is_focus) return a.is_focus ? -1 : 1;
        if (a.is_hub !== b.is_hub) return a.is_hub ? -1 : 1;
        if (a.degree !== b.degree) return b.degree - a.degree;
        if ((a.status === "active") !== (b.status === "active")) return a.status === "active" ? -1 : 1;
        return a.id.localeCompare(b.id);
      });
    });

    // Undirected adjacency for cross-column barycenter sweep
    const adj = new Map();
    g.nodes.forEach((n) => adj.set(n.id, []));
    g.edges.forEach((e) => {
      if (adj.has(e.src)) adj.get(e.src).push(e.dst);
      if (adj.has(e.dst)) adj.get(e.dst).push(e.src);
    });

    const reorderColByNeighbor = (colIdx, refColIdx) => {
      const ck = sortedColKeys[colIdx];
      const rck = sortedColKeys[refColIdx];
      const curList = colBuckets.get(ck);
      const refList = colBuckets.get(rck);
      if (!curList || curList.length <= 1 || !refList || !refList.length) return;
      const refIndex = new Map(refList.map((n, i) => [n.id, i]));
      const origIndex = new Map(curList.map((n, i) => [n.id, i]));
      const scored = curList.map((n) => {
        const nbs = (adj.get(n.id) || []).filter((id) => refIndex.has(id));
        const bary = nbs.length
          ? nbs.reduce((acc, id) => acc + refIndex.get(id), 0) / nbs.length
          : (origIndex.get(n.id) + 0.5) * (refList.length / curList.length);
        return { node: n, bary, orig: origIndex.get(n.id) };
      });
      scored.sort((a, b) => (a.bary - b.bary) || (a.orig - b.orig) || a.node.id.localeCompare(b.node.id));
      colBuckets.set(ck, scored.map((s) => s.node));
    };

    // 4 alternating barycenter passes (left->right, right->left)
    for (let pass = 0; pass < 4; pass++) {
      for (let c = 1; c < sortedColKeys.length; c++) reorderColByNeighbor(c, c - 1);
      for (let c = sortedColKeys.length - 2; c >= 0; c--) reorderColByNeighbor(c, c + 1);
    }

    const isCompactEgo = Boolean(g.isCompactEgo);
    const colGap = isCompactEgo ? COMPACT_EGO_COL_GAP : COL_GAP;
    const rowGap = isCompactEgo ? COMPACT_EGO_ROW_GAP : ROW_GAP;
    const padX = isCompactEgo ? COMPACT_EGO_PAD_X : PAD_X;
    const padTop = isCompactEgo ? COMPACT_EGO_PAD_TOP : PAD_TOP;
    const padBottom = isCompactEgo ? COMPACT_EGO_PAD_BOTTOM : PAD_BOTTOM;
    const arcMargin = isCompactEgo ? COMPACT_EGO_ARC_MARGIN : ARC_MARGIN;

    // Compute per-column heights & max width
    const colWidths = sortedColKeys.map((ck) => {
      const list = colBuckets.get(ck);
      return Math.max(...list.map((n) => n.w));
    });
    const colHeights = sortedColKeys.map((ck) => {
      const list = colBuckets.get(ck);
      return list.reduce((sum, n, idx) => sum + n.h + (idx > 0 ? rowGap : 0), 0);
    });
    const maxColHeight = Math.max(isCompactEgo ? 180 : 220, ...colHeights);

    // Check if any same-column arcs exist on left-most or right-most columns
    const nodeMap = new Map(g.nodes.map((n) => [n.id, n]));
    let hasRightArc = false;
    let hasLeftArc = false;
    const minColKey = sortedColKeys[0];
    g.edges.forEach((e) => {
      const s = nodeMap.get(e.src);
      const d = nodeMap.get(e.dst);
      if (s && d && s.column === d.column) {
        if (s.column === minColKey && sortedColKeys.length > 1) hasLeftArc = true;
        else hasRightArc = true;
      }
    });

    const leftPad = padX + (hasLeftArc ? arcMargin * 0.75 : 0);
    const focusNode = g.nodes.find((n) => n.is_focus) || (g.focus_id ? nodeMap.get(g.focus_id) : null);
    let colTitles = FLOW_COL_TITLES;
    if (g.mode === "ego") {
      if (focusNode && focusNode.node_kind === "episode") colTitles = EGO_EPISODE_COL_TITLES;
      else if (focusNode && focusNode.node_kind === "raw") colTitles = EGO_RAW_COL_TITLES;
      else colTitles = EGO_COL_TITLES;
    }
    const columns = [];
    let curX = leftPad;
    sortedColKeys.forEach((ck, idx) => {
      const list = colBuckets.get(ck);
      const cw = colWidths[idx];
      const ch = colHeights[idx];
      const startY = padTop + Math.round((maxColHeight - ch) / 2);
      let y = startY;
      list.forEach((n, rowIdx) => {
        n.colIndex = idx;
        n.rowIndex = rowIdx;
        n.x = curX;
        n.y = y;
        n.cx = curX + n.w / 2;
        n.cy = y + n.h / 2;
        y += n.h + rowGap;
      });
      columns.push({
        key: ck,
        index: idx,
        title: colTitles[ck] || `层级 ${ck + 1}`,
        x: curX,
        width: cw,
        count: list.length,
        nodeIds: list.map((n) => n.id),
      });
      curX += cw + colGap;
    });

    const totalHeight = Math.max(isCompactEgo ? 240 : 320, padTop + maxColHeight + padBottom);

    // Compute smooth SVG path strings for all edges (sorted so strong edges render cleanly above weak edges)
    const sortedEdges = [...g.edges].sort((a, b) => _edgePriority(b.edge_kind) - _edgePriority(a.edge_kind));
    const sameColLaneCounter = new Map();
    let maxRightBulge = 0;
    let maxLeftBulge = 0;
    const layoutEdges = sortedEdges.map((e) => {
      const s = nodeMap.get(e.src);
      const d = nodeMap.get(e.dst);
      const sameCol = s.column === d.column;
      let path = "";
      let directed = e.edge_kind === "supersedes";

      if (sameCol) {
        const laneKey = String(s.column);
        const lane = sameColLaneCounter.get(laneKey) || 0;
        sameColLaneCounter.set(laneKey, lane + 1);
        const goLeft = s.column === minColKey && sortedColKeys.length > 1;
        const anchorX = goLeft ? s.x : (s.x + s.w);
        const spanY = Math.abs(d.cy - s.cy);
        const bulge = isCompactEgo
          ? Math.min(arcMargin - 4, 15 + Math.min(18, spanY * 0.1) + (lane % 3) * 5)
          : (26 + Math.min(68, spanY * 0.16) + (lane % 4) * 14);
        // Cubic Bezier horizontal excursion at t=0.5 is 0.75 * bulge; add stroke/arrow headroom.
        const excursion = Math.ceil(bulge * 0.75) + 12;
        if (goLeft) maxLeftBulge = Math.max(maxLeftBulge, excursion);
        else maxRightBulge = Math.max(maxRightBulge, excursion);
        const ctrlX = goLeft ? (anchorX - bulge) : (anchorX + bulge);
        // Slight vertical offset when multiple arcs share endpoints
        const y1 = s.cy;
        const y2 = d.cy;
        path = `M ${anchorX.toFixed(1)} ${y1.toFixed(1)} C ${ctrlX.toFixed(1)} ${y1.toFixed(1)}, ${ctrlX.toFixed(1)} ${y2.toFixed(1)}, ${anchorX.toFixed(1)} ${y2.toFixed(1)}`;
      } else {
        const leftNode = s.x < d.x ? s : d;
        const rightNode = s.x < d.x ? d : s;
        const x1 = leftNode.x + leftNode.w;
        const y1 = leftNode.cy;
        const x2 = rightNode.x;
        const y2 = rightNode.cy;
        const minDx = isCompactEgo ? 18 : 38;
        const dx = Math.max(minDx, Math.abs(x2 - x1) * 0.46);
        if (directed && s.x > d.x) {
          path = `M ${x2.toFixed(1)} ${y2.toFixed(1)} C ${(x2 - dx).toFixed(1)} ${y2.toFixed(1)}, ${(x1 + dx).toFixed(1)} ${y1.toFixed(1)}, ${x1.toFixed(1)} ${y1.toFixed(1)}`;
        } else {
          path = `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${(x1 + dx).toFixed(1)} ${y1.toFixed(1)}, ${(x2 - dx).toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`;
        }
      }

      return {
        ...e,
        sameCol,
        directed,
        path,
      };
    });

    const rightArcPad = hasRightArc ? Math.max(arcMargin, maxRightBulge) : 0;
    const leftArcPad = hasLeftArc ? Math.max(Math.ceil(arcMargin * 0.75), maxLeftBulge) : 0;
    const totalWidth = Math.max(isCompactEgo ? 380 : 640, curX - colGap + padX + rightArcPad);

    // Compute aggregate crossing metric (diagnostic / unit-testable)
    let totalCrossings = 0;
    for (let i = 0; i < columns.length - 1; i++) {
      totalCrossings += _countCrossings(columns[i].nodeIds, columns[i + 1].nodeIds, adj);
    }

    return {
      mode: g.mode,
      focus_id: g.focus_id,
      isCompactEgo,
      truncated: g.truncated,
      stats: g.stats,
      width: totalWidth,
      height: totalHeight,
      rightArcPad,
      leftArcPad,
      columns,
      nodes: g.nodes,
      nodeMap,
      edges: layoutEdges,
      crossings: totalCrossings,
    };
  }

  /**
   * Compute full connected provenance path (upstream + downstream + direct siblings) from a hovered node.
   */
  function computeHighlightSet(layout, startNodeId) {
    const activeNodes = new Set();
    const activeEdges = new Set();
    if (!layout || !startNodeId || !layout.nodeMap.has(startNodeId)) {
      return { nodes: activeNodes, edges: activeEdges };
    }
    const startNode = layout.nodeMap.get(startNodeId);
    activeNodes.add(startNodeId);

    const inc = new Map();
    layout.edges.forEach((e) => {
      if (!inc.has(e.src)) inc.set(e.src, []);
      if (!inc.has(e.dst)) inc.set(e.dst, []);
      inc.get(e.src).push({ edge: e, peer: e.dst });
      inc.get(e.dst).push({ edge: e, peer: e.src });
    });

    // 1. Direct neighbors of startNode (always highlighted, including siblings/supersedes/l1_links)
    const directRaws = [];
    (inc.get(startNodeId) || []).forEach(({ edge, peer }) => {
      activeNodes.add(peer);
      activeEdges.add(edge.id);
      const pn = layout.nodeMap.get(peer);
      if (pn && pn.node_kind === "raw") directRaws.push(peer);
    });

    // 2. Extend multi-hop provenance chain cleanly:
    //    - memory/decision -> raw -> episode/source
    //    - episode/source -> raw -> memory/decision
    if (startNode.node_kind === "memory" || startNode.node_kind === "decision") {
      directRaws.forEach((rawId) => {
        (inc.get(rawId) || []).forEach(({ edge, peer }) => {
          const pn = layout.nodeMap.get(peer);
          if (edge.edge_kind === "in_episode" && pn && (pn.node_kind === "episode" || pn.node_kind === "source")) {
            activeNodes.add(peer);
            activeEdges.add(edge.id);
          }
        });
      });
    } else if (startNode.node_kind === "episode" || startNode.node_kind === "source") {
      directRaws.forEach((rawId) => {
        (inc.get(rawId) || []).forEach(({ edge, peer }) => {
          const pn = layout.nodeMap.get(peer);
          if (edge.edge_kind === "grounded_by" && pn && (pn.node_kind === "memory" || pn.node_kind === "decision")) {
            activeNodes.add(peer);
            activeEdges.add(edge.id);
          }
        });
      });
    }

    return { nodes: activeNodes, edges: activeEdges };
  }

  function _privacyDotClass(tier) {
    if (tier === "local_only") return "amber";
    if (tier === "redacted") return "accent";
    return "ok";
  }

  function _nodeKindBadge(node) {
    const map = {
      episode: "情景",
      source: "来源",
      raw: "原文",
      decision: "决策",
      preference: "偏好",
      fact: "事实",
      workflow: "工作流",
      procedure: "常驻原则",
      commitment: "承诺",
      person: "人物",
      episode_note: "要点",
      manual: "手动",
      memory: "记忆",
    };
    if (node.node_kind === "episode") return (node.meta && node.meta.synthetic) ? "来源" : "情景";
    if (node.node_kind === "source") return "来源";
    if (node.node_kind === "raw") return String((node.meta && node.meta.source_label) || "原文");
    return map[node.kind] || map[node.node_kind] || "记忆";
  }

  function _edgeTitle(edge, nodeMap) {
    const kindLabels = {
      in_episode: "归属情景",
      grounded_by: "原文支撑",
      supersedes: "决策取代",
      shared_evidence: "共享原文",
      shared_entity: "共享实体",
      l1_link: "原文锚点关联",
    };
    const s = nodeMap.get(edge.src);
    const d = nodeMap.get(edge.dst);
    const base = kindLabels[edge.edge_kind] || edge.edge_kind;
    const extra = edge.label ? ` · ${edge.label}` : "";
    if (s && d) return `${base}${extra}: ${s.label} → ${d.label}`;
    return `${base}${extra}`;
  }

  function _stickyColOffsetY(tf) {
    const k = Number((tf && tf.k) || 1);
    const y = Number((tf && tf.y) || 0);
    if (!Number.isFinite(k) || k <= 0) return 0;
    const screenTop = y + 18 * k;
    return screenTop < 8 ? ((8 - y) / k - 18) : 0;
  }

  function _stickyBackdropGeometry(tf, dy) {
    const k = Number((tf && tf.k) || 1);
    const y = Number((tf && tf.y) || 0);
    const isSticky = dy > 0.1 && Number.isFinite(k) && k > 0;
    const localTop = isSticky ? ((-y / k) - dy) : 8;
    const rectY = isSticky ? Math.min(8, localTop - 6) : 8;
    const rectH = Math.max(34, 42 - rectY);
    return { isSticky, rectY, rectH };
  }

  /**
   * Build crisp pure inline SVG markup (zero external libraries, zero inline event handlers).
   */
  function buildSvgMarkup(layout, opts) {
    const selectedId = opts && opts.selectedId ? String(opts.selectedId) : "";
    const transform = (opts && opts.transform) || { x: 0, y: 0, k: 1 };
    const colStickyDy = _stickyColOffsetY(transform);
    const backdropGeom = _stickyBackdropGeometry(transform, colStickyDy);
    const backdropSpanW = Math.max(Number(layout.width || 0), 1600) + 8000;

    const colBackdrop = `
      <rect
        class="mg-col-backdrop"
        x="-4000"
        y="${backdropGeom.rectY.toFixed(1)}"
        width="${backdropSpanW}"
        height="${backdropGeom.rectH.toFixed(1)}"
        fill="var(--md-sys-color-surface-container)"
        fill-opacity="1"
      />
      <line
        class="mg-col-backdrop-rule mg-col-rule"
        x1="-4000"
        y1="42"
        x2="${backdropSpanW - 4000}"
        y2="42"
        stroke-opacity="${backdropGeom.isSticky ? "0.85" : "0"}"
      />
    `;

    const colHeaders = layout.columns.map((c) => `
      <g class="mg-col-head" transform="translate(${c.x}, 18)">
        <rect x="-6" y="-8" width="${c.width + 12}" height="31" rx="6" fill="var(--md-sys-color-surface-container)" fill-opacity="1" />
        <text class="mg-col-title" x="2" y="12">${_esc(c.title)}</text>
        <text class="mg-col-cnt" x="${c.width - 2}" y="12" text-anchor="end">${c.count}</text>
        <line class="mg-col-rule" x1="0" y1="21" x2="${c.width}" y2="21" />
      </g>
    `).join("");

    const edgesHtml = layout.edges.map((e) => {
      const markerAttr = e.directed ? ' marker-end="url(#mg-arrow-supersedes)"' : "";
      const tip = _edgeTitle(e, layout.nodeMap);
      return `
        <path
          class="mg-edge mg-edge-${_esc(e.edge_kind)}"
          data-edge-id="${_esc(e.id)}"
          data-edge-kind="${_esc(e.edge_kind)}"
          data-src="${_esc(e.src)}"
          data-dst="${_esc(e.dst)}"
          d="${e.path}"${markerAttr}
        ><title>${_esc(tip)}</title></path>
      `;
    }).join("");

    const nodesHtml = layout.nodes.map((n) => {
      const isSelected = Boolean(selectedId && n.id === selectedId);
      const badgeMaxUnits = n.is_hub
        ? Math.max(5, Math.floor((n.w - 74) / 7.4))
        : Math.max(7, Math.min(10, Math.floor((n.w - 34) / 7.4)));
      const titleMaxUnits = Math.max(12, Math.min(23, Math.floor((n.w - 26) / 8.2)));
      const subMaxUnits = Math.max(14, Math.min(27, Math.floor((n.w - 24) / 6.8)));
      const badgeText = _truncateLabel(_nodeKindBadge(n), badgeMaxUnits);
      const titleText = _truncateLabel(n.label, titleMaxUnits);
      const projLabel = n.project_display || n.project || "";
      const subRaw = n.sublabel || projLabel;
      const subText = _truncateLabel(subRaw, subMaxUnits);
      const dotCls = _privacyDotClass(n.privacy_tier);
      const isDimStatus = n.status === "superseded" || n.status === "retracted" || n.status === "decayed" || n.status === "expired";
      const clsList = [
        "mg-node",
        `mg-node-${_esc(n.node_kind)}`,
        n.is_focus ? "is-focus" : "",
        n.is_hub ? "is-hub" : "",
        isSelected ? "is-selected" : "",
        isDimStatus ? "is-inactive" : "",
      ].filter(Boolean).join(" ");

      const hubBadge = n.is_hub
        ? `<g class="mg-hub-pill" transform="translate(${n.w - 46}, 6.5)">
             <rect x="0" y="0" width="39" height="14.5" rx="7.25" />
             <text x="19.5" y="10.4" text-anchor="middle">共享×${Math.max(2, Number(n.hub_count || 2))}</text>
           </g>`
        : "";

      const titleY = n.h <= 50 ? 31.5 : (n.h <= 54 ? 33.0 : 34.5);
      const subY = n.h <= 50 ? 44.0 : (n.h <= 54 ? 45.8 : 48.0);
      const fullTip = [n.label, n.sublabel, projLabel ? `项目: ${projLabel}` : ""].filter(Boolean).join(" · ");

      return `
        <g
          class="${clsList}"
          role="button"
          tabindex="0"
          aria-label="${_esc(n.label)}"
          data-node-id="${_esc(n.id)}"
          data-node-kind="${_esc(n.node_kind)}"
          transform="translate(${n.x.toFixed(1)}, ${n.y.toFixed(1)})"
        >
          <title>${_esc(fullTip)}</title>
          <rect class="mg-node-bg" x="0" y="0" width="${n.w}" height="${n.h}" rx="12" />
          <rect class="mg-node-accent" x="0" y="10" width="3" height="${n.h - 20}" rx="1.5" />
          <circle class="mg-priv-dot mg-dot-${dotCls}" cx="14" cy="14.5" r="3.1" />
          <text class="mg-node-badge" x="22" y="17.6">${_esc(badgeText)}</text>
          ${hubBadge}
          <text class="mg-node-title" x="12" y="${titleY}">${_esc(titleText)}</text>
          ${subText ? `<text class="mg-node-sub" x="12" y="${subY}">${_esc(subText)}</text>` : ""}
        </g>
      `;
    }).join("");

    return `
      <svg
        class="mg-svg"
        xmlns="http://www.w3.org/2000/svg"
        role="img"
        aria-label="记忆与原文溯源关系图"
        data-layout-w="${layout.width}"
        data-layout-h="${layout.height}"
      >
        <defs>
          <marker id="mg-arrow-supersedes" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" class="mg-marker-fill" />
          </marker>
        </defs>
        <g class="mg-viewport" transform="translate(${transform.x.toFixed(1)}, ${transform.y.toFixed(1)}) scale(${transform.k.toFixed(3)})">
          <g class="mg-edge-layer">${edgesHtml}</g>
          <g class="mg-node-layer">${nodesHtml}</g>
          <g class="mg-col-layer" transform="translate(0, ${colStickyDy.toFixed(1)})">${colBackdrop}${colHeaders}</g>
        </g>
      </svg>
    `;
  }

  /**
   * Compute crisp viewport-fit transform with readable minimum zoom floor (exposed for deterministic unit tests).
   */
  function computeFitTransform(layout, vw, vh, opts) {
    const cw = Math.max(240, Number(vw || 820));
    const ch = Math.max(200, Number(vh || 520));
    const isCompact = Boolean(layout && layout.isCompactEgo);
    const margin = isCompact ? 16 : 24;
    const lw = Math.max(1, Number((layout && layout.width) || 1));
    const lh = Math.max(1, Number((layout && layout.height) || 1));
    const sx = (cw - margin) / lw;
    const sy = (ch - margin) / lh;
    const rawFit = Math.min(sx, sy);
    const allowNarrowCompact = isCompact && Boolean(opts && opts.responsiveCompact) && cw < 620;
    const minK = isCompact ? (allowNarrowCompact ? 0.62 : 0.80) : 0.72;
    const maxK = 1.05;
    const k = Math.max(minK, Math.min(maxK, rawFit));

    const scaledW = lw * k;
    const scaledH = lh * k;
    const nodeMap = layout && layout.nodeMap instanceof Map ? layout.nodeMap : null;
    const cols = Array.isArray(layout && layout.columns) ? layout.columns : [];
    const selId = opts && opts.selectedId ? String(opts.selectedId) : "";
    const focusId = layout && layout.focus_id ? String(layout.focus_id) : "";
    const anchorNode = nodeMap
      ? (nodeMap.get(focusId) || nodeMap.get(selId) || null)
      : null;

    const leftArcExtra = Number((layout && layout.leftArcPad) || 0);
    const rightArcExtra = Number((layout && layout.rightArcPad) || 0);
    const firstColX = cols.length ? Math.max(0, Number(cols[0].x || 0) - leftArcExtra) : 0;
    const lastCol = cols.length ? cols[cols.length - 1] : null;
    const contentRight = lastCol ? (Number(lastCol.x || 0) + Number(lastCol.width || 0) + rightArcExtra) : lw;
    const contentSpanScaled = Math.max(0, (contentRight - firstColX) * k);
    const minLeftPad = isCompact ? 10 : 14;
    const minUnclippedX = Math.ceil(minLeftPad - firstColX * k);

    let x;
    if (scaledW <= cw) {
      x = Math.round((cw - scaledW) / 2);
    } else if (contentSpanScaled > 0 && contentSpanScaled <= cw - minLeftPad * 2) {
      // Total layout width only exceeded `cw` due to outer padding; center the actual columns + arcs cleanly.
      x = Math.round((cw - (firstColX + contentRight) * k) / 2);
    } else {
      x = minUnclippedX;
    }

    let y;
    if (scaledH <= ch) {
      y = Math.round(Math.max(isCompact ? 8 : 12, (ch - scaledH) / 2));
    } else if (anchorNode && layout && layout.mode === "flow") {
      const targetY = Math.round(ch / 2 - anchorNode.cy * k);
      y = Math.max(Math.round(ch - scaledH - 18), Math.min(18, targetY));
    } else {
      y = 18;
    }
    return { x, y, k };
  }

  /**
   * Mount interactive pan/zoom/hover-path/select/dblclick-focus SVG graph into `containerEl`.
   * Returns a lightweight controller `{ layout, fitToView, zoomBy, setSelected, destroy }`.
   */
  function mount(containerEl, graphData, callbacks) {
    if (!containerEl) return null;
    const cb = callbacks && typeof callbacks === "object" ? callbacks : {};
    const layout = computeLayout(graphData);

    const rect = typeof containerEl.getBoundingClientRect === "function"
      ? containerEl.getBoundingClientRect()
      : { width: 820, height: 520 };
    const vw = rect.width > 120 ? rect.width : 820;
    const vh = rect.height > 120 ? rect.height : 520;

    const getFitTransform = () => {
      const box = typeof containerEl.getBoundingClientRect === "function"
        ? containerEl.getBoundingClientRect()
        : { width: vw, height: vh };
      const cw = box.width > 120 ? box.width : vw;
      const ch = box.height > 120 ? box.height : vh;
      return computeFitTransform(layout, cw, ch, {
        selectedId: cb.selectedId || layout.focus_id || "",
        responsiveCompact: true,
      });
    };

    const initTf = cb.initialTransform && typeof cb.initialTransform === "object"
      && Number.isFinite(cb.initialTransform.x)
      && Number.isFinite(cb.initialTransform.y)
      && Number.isFinite(cb.initialTransform.k)
      ? { x: cb.initialTransform.x, y: cb.initialTransform.y, k: cb.initialTransform.k }
      : getFitTransform();
    const tf = initTf;
    containerEl.innerHTML = buildSvgMarkup(layout, {
      selectedId: cb.selectedId || layout.focus_id || "",
      transform: tf,
    });

    const svgEl = containerEl.querySelector(".mg-svg");
    const viewportEl = containerEl.querySelector(".mg-viewport");
    const colLayerEl = containerEl.querySelector(".mg-col-layer");
    const colBackdropEl = containerEl.querySelector(".mg-col-backdrop");
    const colBackdropRuleEl = containerEl.querySelector(".mg-col-backdrop-rule");
    if (!svgEl || !viewportEl) {
      return { layout, fitToView() {}, zoomBy() {}, setSelected() {}, destroy() {} };
    }

    const applyTransform = () => {
      viewportEl.setAttribute(
        "transform",
        `translate(${tf.x.toFixed(1)}, ${tf.y.toFixed(1)}) scale(${tf.k.toFixed(3)})`,
      );
      if (colLayerEl) {
        const dy = _stickyColOffsetY(tf);
        colLayerEl.setAttribute("transform", `translate(0, ${dy.toFixed(1)})`);
        const geom = _stickyBackdropGeometry(tf, dy);
        if (colBackdropEl) {
          colBackdropEl.setAttribute("y", geom.rectY.toFixed(1));
          colBackdropEl.setAttribute("height", geom.rectH.toFixed(1));
        }
        if (colBackdropRuleEl) {
          colBackdropRuleEl.setAttribute("stroke-opacity", geom.isSticky ? "0.85" : "0");
        }
      }
      if (typeof cb.onZoomChange === "function") cb.onZoomChange(Math.round(tf.k * 100));
    };

    let activeHoverId = null;
    const applyHoverHighlight = (nodeId) => {
      if (activeHoverId === nodeId) return;
      activeHoverId = nodeId;
      const allNodes = svgEl.querySelectorAll(".mg-node");
      const allEdges = svgEl.querySelectorAll(".mg-edge");
      if (!nodeId) {
        allNodes.forEach((el) => {
          el.classList.remove("is-dimmed", "is-lit");
        });
        allEdges.forEach((el) => {
          el.classList.remove("is-dimmed", "is-lit");
        });
        return;
      }
      const lit = computeHighlightSet(layout, nodeId);
      allNodes.forEach((el) => {
        const nid = el.getAttribute("data-node-id") || "";
        const on = lit.nodes.has(nid);
        el.classList.toggle("is-lit", on);
        el.classList.toggle("is-dimmed", !on);
      });
      allEdges.forEach((el) => {
        const eid = el.getAttribute("data-edge-id") || "";
        const on = lit.edges.has(eid);
        el.classList.toggle("is-lit", on);
        el.classList.toggle("is-dimmed", !on);
      });
    };

    // Drag-to-pan state
    let dragging = false;
    let draggedMoved = false;
    let dragStartX = 0;
    let dragStartY = 0;
    let dragOriginX = 0;
    let dragOriginY = 0;

    const handlePointerDown = (ev) => {
      if (ev.button !== 0) return;
      if (ev.target && ev.target.closest && ev.target.closest(".mg-node")) return;
      dragging = true;
      draggedMoved = false;
      dragStartX = ev.clientX;
      dragStartY = ev.clientY;
      dragOriginX = tf.x;
      dragOriginY = tf.y;
      svgEl.classList.add("is-dragging");
      if (typeof svgEl.setPointerCapture === "function" && ev.pointerId != null) {
        try { svgEl.setPointerCapture(ev.pointerId); } catch (_) {}
      }
    };

    const handlePointerMove = (ev) => {
      if (!dragging) return;
      const dx = ev.clientX - dragStartX;
      const dy = ev.clientY - dragStartY;
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) draggedMoved = true;
      tf.x = dragOriginX + dx;
      tf.y = dragOriginY + dy;
      applyTransform();
    };

    const handlePointerUp = (ev) => {
      if (!dragging) return;
      dragging = false;
      svgEl.classList.remove("is-dragging");
      if (typeof svgEl.releasePointerCapture === "function" && ev.pointerId != null) {
        try { svgEl.releasePointerCapture(ev.pointerId); } catch (_) {}
      }
    };

    const handleWheel = (ev) => {
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.12 : 0.89;
      const nextK = Math.max(0.35, Math.min(2.2, tf.k * factor));
      const box = typeof svgEl.getBoundingClientRect === "function"
        ? svgEl.getBoundingClientRect()
        : { left: 0, top: 0 };
      const mx = ev.clientX - box.left;
      const my = ev.clientY - box.top;
      const ratio = nextK / tf.k;
      tf.x = mx - (mx - tf.x) * ratio;
      tf.y = my - (my - tf.y) * ratio;
      tf.k = nextK;
      applyTransform();
    };

    const handleMouseOver = (ev) => {
      const nodeEl = ev.target && ev.target.closest ? ev.target.closest(".mg-node") : null;
      if (nodeEl) {
        applyHoverHighlight(nodeEl.getAttribute("data-node-id") || null);
      }
    };

    const handleMouseOut = (ev) => {
      const nodeEl = ev.target && ev.target.closest ? ev.target.closest(".mg-node") : null;
      if (!nodeEl) return;
      const rel = ev.relatedTarget;
      if (rel && nodeEl.contains && nodeEl.contains(rel)) return;
      applyHoverHighlight(null);
    };

    const handleClick = (ev) => {
      if (draggedMoved) return;
      const nodeEl = ev.target && ev.target.closest ? ev.target.closest(".mg-node") : null;
      if (!nodeEl) return;
      const nid = nodeEl.getAttribute("data-node-id") || "";
      const node = layout.nodeMap.get(nid);
      if (node && typeof cb.onSelectNode === "function") {
        cb.onSelectNode(node);
      }
    };

    const handleDblClick = (ev) => {
      const nodeEl = ev.target && ev.target.closest ? ev.target.closest(".mg-node") : null;
      if (!nodeEl) return;
      const nid = nodeEl.getAttribute("data-node-id") || "";
      const node = layout.nodeMap.get(nid);
      if (node && typeof cb.onFocusNode === "function") {
        cb.onFocusNode(node);
      }
    };

    const handleKeyDown = (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const nodeEl = ev.target && ev.target.closest ? ev.target.closest(".mg-node") : null;
      if (!nodeEl) return;
      ev.preventDefault();
      const nid = nodeEl.getAttribute("data-node-id") || "";
      const node = layout.nodeMap.get(nid);
      if (node && typeof cb.onSelectNode === "function") {
        cb.onSelectNode(node);
      }
    };

    svgEl.addEventListener("pointerdown", handlePointerDown);
    svgEl.addEventListener("pointermove", handlePointerMove);
    svgEl.addEventListener("pointerup", handlePointerUp);
    svgEl.addEventListener("pointercancel", handlePointerUp);
    svgEl.addEventListener("wheel", handleWheel, { passive: false });
    svgEl.addEventListener("mouseover", handleMouseOver);
    svgEl.addEventListener("mouseout", handleMouseOut);
    svgEl.addEventListener("click", handleClick);
    svgEl.addEventListener("dblclick", handleDblClick);
    svgEl.addEventListener("keydown", handleKeyDown);

    applyTransform();

    const fitToView = () => {
      const next = getFitTransform();
      tf.x = next.x;
      tf.y = next.y;
      tf.k = next.k;
      applyTransform();
    };

    let lastMeasuredW = Math.round(vw);
    let resizeTimer = null;
    let resizeObserver = null;
    if (typeof ResizeObserver === "function") {
      resizeObserver = new ResizeObserver((entries) => {
        const entry = entries && entries[0];
        const nextW = entry && entry.contentRect ? Math.round(entry.contentRect.width) : 0;
        if (nextW <= 120 || Math.abs(nextW - lastMeasuredW) < 12) return;
        lastMeasuredW = nextW;
        if (resizeTimer) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          resizeTimer = null;
          fitToView();
        }, 80);
      });
      resizeObserver.observe(containerEl);
    }

    return {
      layout,
      getTransform() {
        return { x: tf.x, y: tf.y, k: tf.k };
      },
      fitToView,
      zoomBy(factor) {
        const box = typeof svgEl.getBoundingClientRect === "function"
          ? svgEl.getBoundingClientRect()
          : { width: vw, height: vh };
        const cx = (box.width || vw) / 2;
        const cy = (box.height || vh) / 2;
        const nextK = Math.max(0.35, Math.min(2.2, tf.k * factor));
        const ratio = nextK / tf.k;
        tf.x = cx - (cx - tf.x) * ratio;
        tf.y = cy - (cy - tf.y) * ratio;
        tf.k = nextK;
        applyTransform();
      },
      setSelected(nodeId) {
        svgEl.querySelectorAll(".mg-node").forEach((el) => {
          el.classList.toggle("is-selected", Boolean(nodeId && el.getAttribute("data-node-id") === nodeId));
        });
      },
      highlightNode(nodeId) {
        applyHoverHighlight(nodeId || null);
      },
      destroy() {
        if (resizeTimer) {
          clearTimeout(resizeTimer);
          resizeTimer = null;
        }
        if (resizeObserver) {
          resizeObserver.disconnect();
          resizeObserver = null;
        }
        svgEl.removeEventListener("pointerdown", handlePointerDown);
        svgEl.removeEventListener("pointermove", handlePointerMove);
        svgEl.removeEventListener("pointerup", handlePointerUp);
        svgEl.removeEventListener("pointercancel", handlePointerUp);
        svgEl.removeEventListener("wheel", handleWheel);
        svgEl.removeEventListener("mouseover", handleMouseOver);
        svgEl.removeEventListener("mouseout", handleMouseOut);
        svgEl.removeEventListener("click", handleClick);
        svgEl.removeEventListener("dblclick", handleDblClick);
        svgEl.removeEventListener("keydown", handleKeyDown);
      },
    };
  }

  const api = {
    computeLayout,
    computeFitTransform,
    computeHighlightSet,
    buildSvgMarkup,
    mount,
    _truncateLabel,
  };

  if (typeof globalScope !== "undefined") {
    globalScope.RawMemoryGraph = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
