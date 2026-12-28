// Pending work lives in the owner's Workbench, never in browser storage.
(() => {
  "use strict";
  const root = document.getElementById("tab-todos");
  if (!root) return;
  const $ = selector => root.querySelector(selector);
  const e = esc;
  const status = {
    self:"我来做", agent:"Agent 候选", waiting:"等待", verify:"待核实", review:"待验收",
    reported:"报告已交付", elapsed:"时间已过",
    sent:"已派发", accepted:"已接收", running:"执行中", blocked:"受阻", unknown:"结果未知",
    done:"已完成", ignored:"已忽略", cancelled:"已取消", merged:"已合并", approved:"已验收", rejected:"已退回"
  };
  const owners = { self:"我", agent:"Agent", other:"他人", unknown:"待确认" };
  const roles = { ...owners, automation:"自动记录", transcript:"转录", observation:"活动" };
  const kinds = {commitment:"承诺与日程", project:"项目与等待", recurring:"反复未解", change:"新进展"};
  const verbs = {promise:"承诺", request:"提出要求", schedule:"约定", question:"追问", wait:"等待",
    proposal:"提议", amend:"改了要求", cancel:"取消", confirmed:"确认完成", delivery:"报告交付",
    acknowledged:"接收", decision:"需要决定", reported_delivery:"报告交付", response:"已有回复",
    blocked:"遇到阻碍", evidence_changed:"证据失效"};
  const sources = {ai_chat:"AI 对话",voice:"语音","calendar.local":"日历",browser:"浏览记录",window:"窗口",
    clipboard:"剪贴板","notes.manual":"笔记","actions.local":"执行记录"};
  const reasons = {
    agent_paused:"已暂停 Agent 访问。恢复访问后，请重新预览。",
    dispatch_revoked:"跟踪已终止。先到原会话核对执行结果，避免重复发送。",
    preview_limit:"打开的预览太多，请关闭不用的预览，稍后再试。",
    audit_busy:"上一次核对仍在进行，请稍后再试。",
    host_unavailable:"本机宿主暂不可用，请确认已安装并登录。", other_device:"原会话在其他设备上。",
    thread_busy:"原会话仍在执行。请稍后重新预览。",thread_missing:"本机没有找到可恢复的原会话。",
    thread_changing:"会话有了新内容。请重新预览。", unverified_thread:"无法核实会话记录。",
    target_unavailable:"目标会话不可读。", identity_mismatch:"原生会话标识不一致。", missing_native_id:"缺少原生会话标识。",
    wrong_workspace:"无法核实工作区。",wrong_project:"目标与事项不属于同一项目。",wrong_host:"该宿主暂不支持续做。",
    thread_restricted:"线程含有受限记录或归属冲突，不能续做。",not_main_thread:"只能选择本机主会话。",
    ambiguous_thread:"找到多个相同标识的记录，无法确认目标。",not_assignable:"当前状态不能派发，请先核实事项。",
    preview_changed:"预览内容已变化，请重新选择。",preview_expired:"预览已失效，请重新预览。",
    new_context:"项目有了新记录，请先更新清单。",inventory_incomplete:"请先完成本地整理。",
    evidence_changed:"材料已被修改、撤回或无权读取。", timeout:"等待宿主超时。请先核对原会话。",
    no_receipt:"没有可核实的终态回执。",unverified_receipt:"无法核对回执，未自动重发。",
    no_artifact:"没有收到可验收的产物。",format_mismatch:"产物不符合约定的格式。",
    unexpected_tool:"检测到非文本操作。已停止接收结果，请核对原会话。",
    task_changed:"事项有变，已停止派发。",host_failed:"宿主未能完成本轮请求。",
    interrupted:"执行中断，请先核对原会话。", unsafe_artifact:"产物过长或包含敏感信息，已停止保存。",
    result_unavailable:"未能保存产物，请核对原会话。", needs_input:"需要你补充信息。",owner_stopped:"本人已结束跟踪。",
    material_too_large_or_sensitive:"材料过长或含敏感内容，请先拆分或修订事项。",
    "Task state invalid. Recovery required.":"本机事项文件损坏，已停止写入。请检查备份。",
    "Result unavailable. Review again.":"产物已不可用。请核实后退回或接手。",
    "An unambiguous authored quote is required":"请从原文选择一段只出现过一次的文字，至少 3 个字。",
    "Review changed":"这条线索已经更新，返回清单查看最新状态。",
    "Task changed. Refresh before continuing.":"另一处已修改此事项，请重新打开。",
    "Merge targets must be visible, open and in the same project":"只能合并同一项目内仍可用的未关闭事项。"
  };
  const priority = ["unknown","blocked","review","running","accepted","sent","self","agent","waiting"];
  const active = ["sent","accepted","running"];
  const closed = ["done","ignored","cancelled","merged"];
  let data=null, selected=null, current=null, mode="open", project="", kind="", query="", filter="";
  let epoch=0, focus=0, dialogRun=0, pageSize=60, poll=null, preview=null, scanning=false, busy=false;
  let lifecycle=0, previewClock=null, pauseScan=false;
  const paused = c => c?.dispatch_paused ?? data?.dispatch_paused ?? false;
  const canHandoff = c => c.can_dispatch && !paused(c) &&
    (c.targets.more || c.targets.items.some(t=>!t.reason && t.handle));
  const nice = (s,len=140) => stripMarkdownForPreview(String(s||""),len);
  const date = (ms,full=false) => {
    if (!ms) return "未知";
    const d=new Date(ms);
    if (!Number.isFinite(+d)) return "未知";
    return d.toLocaleString("zh-CN",{month:"numeric",day:"numeric",...(full?
      {hour:"2-digit",minute:"2-digit",hour12:false}:{} )});
  };
  const icon = path => `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" aria-hidden="true"><path d="${path}"/></svg>`;
  const button = (act,text,style="tonal",attrs="") => `<button type="button" class="md-btn md-btn--${style}" data-td="${act}" ${attrs}>${text}</button>`;
  const options = (choices,key) => Object.entries(choices).map(([k,v])=>`<option value="${e(k)}" ${key===k?"selected":""}>${e(v)}</option>`).join("");
  const revised = c => c.show_revision && !c.unavailable && !c.needs_review && c.next_step;
  const title = c => revised(c) || nice(c.title,150) || "未命名事项";
  const triage = x => priority.includes(x.status) ? "open" : ["reported","verify"].includes(x.status) ? "verify" : "history";
  const due = c => c.trigger || (c.due_ms ? date(c.due_ms,true) : c.due) || (c.proposed_ms?"待定 "+date(c.proposed_ms,true):"");
  const source = x => sources[x] || x || "未知来源";
  const loading = text => `<div class="td-empty" role="status">${e(text)}</div>`;
  const reason = key => reasons[key] || "当前无法操作，请重新核对。";
  const taskPath = id => "/"+encodeURIComponent(id);
  const fmt = v => Number(v || 0).toLocaleString("zh-CN");
  async function api(path="",body,signal) {
    if (typeof fetch !== "function") {
      throw new Error("无法连接本机服务。恢复连接后请先核对状态。");
    }
    const opts={method:body?"POST":"GET",cache:"no-store",headers:{"X-Raw-Memory-Workbench":"todos"}};
    if (signal) opts.signal=signal;
    if (root.dataset.trial) opts.headers["X-Local-Trial"]=location.hash.slice(1);
    if (body) { opts.headers["Content-Type"]="application/json"; opts.body=JSON.stringify(body); }
    const mapHttpError = (statusCode, detail) => {
      const message=reasons[detail] || ({403:"无权访问。请从本机工作台打开。",404:"该事项或原文已不可用。",
        409:"事项或依据有变动，请刷新后再试。",422:"请检查填写的内容和长度。",400:"请检查日期、条件和选择的事项。",
        503:"本机服务正忙，请稍后重试。"}[statusCode]);
      const err=new Error(message || "本机读取失败。请检查数据目录并重试。");
      err.status=statusCode;
      return err;
    };
    if (typeof fetchJsonChecked === "function") {
      try {
        return await fetchJsonChecked("/api/todos"+path, opts);
      } catch (err) {
        if (err && err.name === "AbortError") throw err;
        if (signal && signal.aborted) {
          const ab = new Error("Aborted");
          ab.name = "AbortError";
          throw ab;
        }
        if (err && typeof err.status === "number" && err.status > 0) {
          const detail = (err.body && typeof err.body === "object" ? err.body.detail : "") || err.detail || "";
          throw mapHttpError(err.status, detail);
        }
        throw new Error("无法连接本机服务。恢复连接后请先核对状态。");
      }
    }
    const maxRetries = body ? 1 : 2;
    for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
      if (signal && signal.aborted) {
        const ab = new Error("Aborted");
        ab.name = "AbortError";
        throw ab;
      }
      let response;
      try { response=await fetch("/api/todos"+path,opts); }
      catch (err) {
        if (err && err.name === "AbortError") throw err;
        if (signal && signal.aborted) {
          const ab = new Error("Aborted");
          ab.name = "AbortError";
          throw ab;
        }
        throw new Error("无法连接本机服务。恢复连接后请先核对状态。");
      }
      if (response.status === 503 && attempt < maxRetries) {
        const rawRa = response.headers && typeof response.headers.get === "function"
          ? response.headers.get("Retry-After")
          : "";
        const parsedSec = Number(rawRa);
        const waitMs = Number.isFinite(parsedSec) && parsedSec >= 0
          ? Math.min(2500, Math.round(parsedSec * 1000))
          : Math.min(2500, 150 * (attempt + 1));
        await new Promise((resolve, reject) => {
          const onAbort = () => {
            clearTimeout(tid);
            const ab = new Error("Aborted");
            ab.name = "AbortError";
            reject(ab);
          };
          const tid = setTimeout(() => {
            if (signal && typeof signal.removeEventListener === "function") {
              signal.removeEventListener("abort", onAbort);
            }
            resolve();
          }, waitMs);
          if (signal && typeof signal.addEventListener === "function") {
            signal.addEventListener("abort", onAbort, { once: true });
          }
        });
        continue;
      }
      const value=await response.json().catch(()=>null);
      if (!response.ok || !value) {
        throw mapHttpError(response.status, value?.detail);
      }
      return value;
    }
    throw mapHttpError(503, "");
  }
  function notice(message,err=false) {
    const n=$("#td-notice");
    if (!n) return;
    n.hidden=!message;
    n.classList.toggle("td-error",err);
    n.textContent=message;
  }
  function layout() {
    root.innerHTML=`<header class="td-bar">
      <h1>事项</h1><span id="td-fresh"></span>
      <div class="td-tools" role="group" aria-label="事项工具">
        ${button("brief","今日简报","text")}${button("reviews","先看答复","text")}
        ${button("sync","更新清单","text")}
        ${button("tools","更多"+icon("m6 9 6 6 6-6"),"text",'aria-expanded="false" aria-controls="td-tools-panel"')}
      </div>
      </header>
      <div id="td-tools-panel" role="group" aria-label="更多工具" hidden>
        ${button("leads","查漏","outlined")}${button("coverage","来源覆盖","outlined")}
      </div>
      <div id="td-scan" hidden>
        <span role="status"></span>${button("pause-scan","暂停整理","text md-btn--compact")}
      </div>
      <div id="td-notice" role="status" hidden></div>
      <div class="td-panes md-surface-card">
        <section class="td-rail" aria-label="事项清单">
          <div id="td-modes"></div><div id="td-filters"></div>
          <div id="td-list" aria-live="polite">${loading("正在核对清单…")}</div>
        </section>
        <article class="td-work" id="td-work" aria-label="事项详情" tabindex="-1">${loading("正在读取本机记录…")}</article>
      </div><dialog class="td-dialog" aria-labelledby="td-dialog-title"></dialog>`;
    $("dialog").addEventListener("cancel",ev=>{ev.preventDefault(); if (!busy) dismiss();});
  }
  function toggleTools(open) {
    const toggle=$('[data-td="tools"]');
    toggle.setAttribute("aria-expanded",String(open));
    if (!open && $("#td-tools-panel").contains(document.activeElement)) toggle.focus();
    $("#td-tools-panel").hidden=!open;
  }

  const matchesQuery = c => !query ||
    [c.title,c.project,c.latest,c.next_step,c.deliverable].join(" ").toLowerCase().includes(query.toLowerCase());
  function shown() {
    return (data?.items||[]).filter(c=>(!project || c.project===project) &&
      (!kind || c.kinds.includes(kind)) && (!filter || c.status===filter) && matchesQuery(c));
  }
  // An incoming receipt can change a card's filters while its detail is open.
  // Keep the same card selected without discarding filters that still match.
  function followUpdate(c) {
    if (mode!=="all" && triage(c)!==mode) mode=triage(c)==="history"?"all":triage(c);
    let reset=false;
    if (filter && filter!==c.status) { filter=""; reset=true; }
    if (kind && !c.kinds.includes(kind)) { kind=""; reset=true; }
    if (project && project!==c.project) { project=""; reset=true; }
    if (!matchesQuery(c)) { query=""; reset=true; }
    if (reset) notice("事项已更新，已清除不再匹配的筛选条件。");
    return reset;
  }
  function filters() {
    const projects=Array.from(new Set(data.items.map(c=>c.project).filter(Boolean))).sort();
    if (!projects.includes(project)) project="";
    const expanded=$("#td-selects") ? !$("#td-selects").hidden : !!(project||kind||filter);
    $("#td-filters").innerHTML=`<div class="td-query"><div class="td-find">${icon("M18 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M16 15l5 6")}
      <input id="td-search" type="search" maxlength="120" autocomplete="off" aria-label="搜索事项" placeholder="搜索事项" value="${e(query)}">
      ${data.more?"":button("lookup","查原文","text md-btn--compact")}</div>
      ${button("filters",icon("M3 7h4m4 0h10M3 17h10m4 0h4M7 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0M13 17a2 2 0 1 0 4 0 2 2 0 1 0-4 0")+"筛选",
        "text md-btn--compact",`aria-expanded="${expanded}" aria-controls="td-selects"`)}</div>
      <div id="td-selects" class="td-selects" ${expanded?"":"hidden"}>
        <select aria-label="筛选项目" data-filter="project">${options({"":"全部项目",...Object.fromEntries(projects.map(p=>[p,p]))},project)}</select>
        <select aria-label="筛选状态" data-filter="status">${options({"":"状态",...Object.fromEntries([...priority,"verify","reported","elapsed","done","cancelled","ignored","merged"].map(k=>[k,status[k]]))},filter)}</select>
        <select aria-label="筛选信号" data-filter="kind">${options({"":"类型",...kinds},kind)}</select>
      </div><button type="button" class="td-scope md-btn md-btn--text md-btn--compact" data-td="scope" hidden></button>`;
  }
  function showScope() {
    const scope=$(".td-scope");
    const labels=[project,status[filter],kinds[kind]].filter(Boolean);
    scope.hidden=!labels.length || !$("#td-selects").hidden;
    scope.textContent=labels.join(" · ");
    scope.title="调整筛选";
  }
  function visibleCards(all=shown()) {
    const items=mode==="all"?all:all.filter(c=>triage(c)===mode);
    if (mode==="open") items.sort((a,b)=>priority.indexOf(a.status)-priority.indexOf(b.status) ||
      (a.due_ms||Infinity)-(b.due_ms||Infinity) || b.last_ms-a.last_ms);
    return items;
  }
  // Only ordinary, verified owner tasks get a completion shortcut. All
  // other rows open the inspector for evidence, review or handoff.
  const canFinish = c => c?.status==="self" && c.owner==="self" && !c.busy &&
    !c.needs_review && !c.unavailable && !c.conflicts?.length &&
    Number.isInteger(c.version) && c.evidence_count>0;
  function taskRow(c) {
    const label=title(c);
    const quick=canFinish(c);
    const mark=quick
      ? `<button type="button" class="md-icon-btn td-check" data-td="finish" data-id="${e(c.id)}"
          aria-haspopup="dialog" aria-label="标记完成，${e(label)}" title="标记完成">
          ${icon("M7 12l3 3 7-7")}</button>`
      : `<span class="td-mark">${icon(c.status==="done"?"M5 12l5 5L20 7":
        c.status==="waiting"?"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2":
        c.status==="agent"?"M12 3Q12 12 21 12Q12 12 12 21Q12 12 3 12Q12 12 12 3Z":
        "M5 4h14v16H5zM9 9h6M9 14h4")}</span>`;
    const when=due(c);
    const rowStatus=mode!=="open"?status[c.status]:"";
    const dateIcon=c.trigger?"M4 5h16l-5 7 5 6H4M4 3v18":"M3 6h18v15H3zM3 11h18M8 3v5M16 3v5";
    return `<div class="td-item">${quick?mark:""}
      <button type="button" data-td="pick" class="td-row" data-id="${e(c.id)}" aria-current="${c.id===selected}">
        ${quick?"":mark}<strong>${e(label)}</strong>
        <span class="td-row-meta">
          ${rowStatus?`<span class="td-state">${e(rowStatus)}</span>`:""}
          ${when?`<span class="td-when">${icon(dateIcon)}${e(nice(when,86))}</span>`:""}
          <span>${e(c.project||"未归项目")}</span>
        </span>
      </button></div>`;
  }
  function paintList({pick=true,reset=false,preserveDetail=false}={}) {
    if (!data || !$("#td-list")) return;
    showScope();
    const all=shown(), items=visibleCards(all);
    const tabs=[["open","待处理"],["verify","待核实"],["all","全部"]];
    $("#td-modes").innerHTML=`<div class="md-seg" aria-label="查看范围">${tabs.map(([key,label])=>{
      const count=key==="all"?all.length:all.filter(c=>triage(c)===key).length;
      return `<button type="button" class="md-seg-btn ${key===mode?"is-active":""}" data-td="mode"
        aria-pressed="${key===mode}" data-mode="${key}">${label} <span>${count}</span></button>`;
    }).join("")}</div>`;
    const list=$("#td-list");
    const pos=reset?0:list.scrollTop;
    if (reset) pageSize=60;
    if (!items.some(c=>c.id===selected)) selected=items[0]?.id||null;
    if (!selected) root.classList.remove("td-picked");
    pageSize=Math.max(pageSize,items.findIndex(c=>c.id===selected)+1);
    list.innerHTML=items.slice(0,pageSize).map((c,i)=>{
      const head=(mode==="open" && c.status!==items[i-1]?.status)?
        `<h2 class="td-group">${e(status[c.status])} <span>${items.filter(v=>v.status===c.status).length}</span></h2>`:"";
      return head+taskRow(c);
    }).join("")+(items.length>pageSize?button("next","更多事项","text"):"");
    if (!items.length) {
      const empty=data.more && data.processed?"还没有整理完，未处理的材料可能包含新事项。":!data.as_of_ms?"先从已授权记录整理近 30 天的事项。":
        !data.processed?"范围内没有可读取的记录，请检查来源覆盖。":all.length?"这个分组暂时为空，还可以查看全部事项。":
        (query||filter||kind||project)?"没有匹配的事项。":"没有提取到明确事项。请检查来源和未核实材料。";
      const filtered=!!(query||filter||kind||project);
      const action=filtered?button("reset","清除筛选","tonal"):all.length
        ?button("mode","查看全部","tonal",'data-mode="all"'):data.more
        ?button("sync",data.processed?"继续整理":"整理近 30 天","filled")
        :button("coverage","检查来源覆盖","tonal");
      list.innerHTML=`<div class="td-empty td-empty-list"><p>${e(empty)}</p>${action}</div>`;
    }
    list.scrollTop=pos;
    if (pick && !(preserveDetail && current && current.id===selected)) showDetail(selected);
  }
  function stamp() {
    const d=data;
    if (!d) return;
    const text=d.more?(d.processed?"整理未完成":"尚未整理"):"更新于 "+date(d.as_of_ms,true);
    $("#td-fresh").textContent=text+(d.gaps?" · "+d.gaps+" 条原文不可读":"");
    const btn=$('.td-tools [data-td="sync"]');
    btn.disabled=scanning;
    $("#td-scan").hidden=!scanning;
    $("#td-filters").toggleAttribute("inert",scanning);
    $(".td-panes").setAttribute("aria-busy",String(scanning));
    if (!scanning) btn.innerHTML=icon("M20 6v5h-5M4 18v-5h5M5 8a8 8 0 0 1 14-1l1 4M4 13l1 4a8 8 0 0 0 14-1")+(d.more?d.processed?"继续整理":"整理近 30 天":"更新清单");
  }
  async function reload({keep=false,adjacent=null}={}) {
    const run=++epoch;
    clearTimeout(poll);
    let response;
    try { response=await api("?history=true"); }
    catch(err) {
      if (run!==epoch || STATE.tab!=="todos") return;
      ++focus;
      data=null; current=null; selected=null;
      root.classList.remove("td-picked");
      dismiss();
      layout();
      $("#td-list").innerHTML=loading("没能读取清单。")+button("reload","重试","tonal");
      $("#td-work").innerHTML=loading(err.message);
      notice(err.message,true);
      throw err;
    }
    if (run!==epoch || STATE.tab!=="todos") return;
    if ($("#td-notice")?.classList.contains("td-error")) notice("");
    data=response;
    if (!keep && selected && !response.items.some(c=>c.id===selected && canFinish(c))) {
      selected=null;
      root.classList.remove("td-picked");
      notice("刚才的事项有变化，请重新核对清单。",true);
    }
    if (!keep && !response.items.some(c=>triage(c)==="open")) mode=response.items.some(c=>triage(c)==="verify")?"verify":"all";
    if (adjacent && selected===adjacent.id) {
      // Use the current filters and fresh permissions. A neighbouring card
      // that no longer belongs here must never change the selected project.
      const visible=visibleCards();
      const ids=new Set(visible.map(c=>c.id));
      if (!ids.has(selected)) selected=adjacent.ids.find(id=>ids.has(id))||null;
    } else if (keep && selected) {
      const chosen=response.items.find(c=>c.id===selected);
      if (chosen) followUpdate(chosen);
    }
    stamp(); filters(); paintList();
    if (adjacent) $('.td-row[aria-current="true"]')?.scrollIntoView?.({block:"nearest"});
  }
  async function scan(restart=false) {
    if (scanning) return;
    const run=++epoch;
    scanning=true; pauseScan=false; ++focus; clearTimeout(poll);
    const progress=$("#td-scan span"), stop=$('[data-td="pause-scan"]');
    stop.disabled=false;
    progress.textContent="正在本机逐批核对可用记录…";
    notice(""); stamp();
    try {
      let first=restart;
      while(run===epoch) {
        const result=await api("/scan",{restart:first});
        first=false;
        if (run!==epoch) return;
        progress.textContent="已核对 "+fmt(result.processed)+" 条可用记录。";
        if (!result.more || pauseScan) break;
      }
      if (run!==epoch) return;
      scanning=false; stamp();
      if (pauseScan) notice("已保留整理进度。");
      await reload({keep:!!selected});
    } finally {
      if (run===epoch) { scanning=false; stamp(); }
    }
  }
  function noSelection() {
    if (query||filter||kind||project) return `<div class="td-start">${icon("M18 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M16 15l5 6")}
      <h2>没有符合当前筛选的事项</h2><p>清除筛选后重新选择，也可以在已授权记录中查原文。</p>
      <div class="td-actions">${button("reset","清除筛选","tonal")}${data.more?"":button("lookup","查原文","text")}</div></div>`;
    return `<div class="td-start">${icon("M4 5h16M4 12h9M4 19h6M14 17l3 3 5-7")}
      <h2>${data.more?(data.processed?"继续整理事项":"找出需要跟进的事"):data.processed?"查看事项和依据":"暂无可读取的记录"}</h2>
      <p>${data.more?"在本机核对已授权的对话、记录和日程。可以随时暂停，整理不会自动派发任务。":
        data.processed?"选一条事项，核对来源、接手或指定会话。尚未同步的来源可能还有遗漏。":"检查已连接的数据源和允许 Agent 读取的范围。"}</p>
      ${data.more?button("sync",data.processed?"继续整理":"整理近 30 天","filled"):button("coverage","检查来源覆盖")}
      </div>`;
  }
  async function showDetail(id,quiet=false) {
    const n=++focus;
    clearTimeout(poll);
    const page=$("#td-work");
    if (!page) return;
    if (!quiet) { current=null; page.scrollTop=0; }
    if (!id) { page.innerHTML=noSelection(); return; }
    if (!quiet) page.innerHTML=loading("正在核对最新证据…");
    try {
      const c=await api(taskPath(id));
      if (n!==focus || STATE.tab!=="todos" || selected!==id) return;
      // Keep keyboard focus, text selection and expanded evidence when a
      // background poll returns the same task. Always render actual changes.
      const changed=!quiet || JSON.stringify(current)!==JSON.stringify(c);
      current=c;
      if (c.dispatch_paused!==undefined) data.dispatch_paused=c.dispatch_paused;
      const old=data.items.find(i=>i.id===id);
      if (old && (old.version!==c.version || old.unavailable!==c.unavailable || old.status!==c.status)) {
        for (const key of Object.keys(old)) old[key]=c[key];
        if (followUpdate(c)) filters();
        paintList({pick:false});
      }
      if (changed) page.innerHTML=detail(c);
      if (active.includes(c.status) || c.attempts.some(a=>active.includes(a.status))) {
        poll=setTimeout(()=>showDetail(id,true),1200);
      }
    } catch(err) {
      if(n===focus) {
        current=null;
        page.innerHTML=`<div class="td-detail"><div class="td-back">${button("back","‹  返回清单","text")}</div>
          ${loading(err.message)}${button("reload","刷新清单","tonal")}</div>`;
      }
    }
  }

  function taskActions(c) {
    const latest=c.attempts.filter(a=>!a.superseded).at(-1);
    const original=c.targets.items.find(t=>t.mode==="original"&&!t.reason);
    const more=[["edit","纠正事项","修改负责人、时间或要求"]];
    let main="";
    if (latest?.status==="review") {
      main=(latest.artifact?button("done","验收通过","filled"):"")+button("reject","退回修改","outlined");
      if (c.manual!=="taken") more.push(["take","我来做"]);
    } else if (canHandoff(c)) {
      if (original) {
        main=button("resume","预览交接","filled",`data-handle="${e(original.handle)}" aria-label="预览交接给原会话"`);
        more.unshift(["choose","指定其他会话","先预览，再确认发送"]);
      } else main=button("choose","选择会话","filled");
      if (c.manual!=="taken") main+=button("take","我来做","outlined");
      more.push(["done","标记完成"]);
    } else if (["verify","reported"].includes(c.status)) {
      main=button("confirm-fields","核实事项","filled")+button("ignore","忽略","text");
      if (c.manual!=="taken") more.push(["take","我来做"]);
      more.push(["done",c.status==="reported"?"我已核实完成":"标记完成"]);
    } else {
      if (root.dataset.trial==="local" && c.status==="agent") main='<span class="td-meta">试用中已关闭派发</span>';
      if (c.manual!=="taken") main+=button("take",c.status==="self"?"确认接手":"我来做","filled");
      main+=button("done","标记完成",c.manual==="taken"?"filled":"outlined");
    }
    return {main,more};
  }
  function controls(c) {
    if (c.unavailable) return (c.evidence.length?button("repair","用剩余依据核对"):"")+button("sync","更新清单","outlined")+button("ignore","忽略","text");
    if (closed.includes(c.status)) return button("reopen","重新打开","filled");
    if (c.busy) return button("take","我来接手","tonal")+button("cancel","撤销本项","danger");
    return taskActions(c).main+button("manage","更多操作","text",'aria-haspopup="dialog"');
  }
  function attempts(c) {
    if (!c.attempts.length) return "";
    return `<section class="td-section"><h3>执行记录</h3>${[...c.attempts].reverse().map(a=>{
      const unknown=a.status==="unknown", id=`data-run="${e(a.dispatch)}"`;
      const recheck=a.status==="blocked" && a.reason==="unexpected_tool" && a.accepted && a.thread && !paused(c);
      return `<div class="td-attempt">
        <div class="td-between"><strong>${a.superseded?"历史回执 · ":""}${e(status[a.status]||"未知")}</strong><time>${date(a.updated,true)}</time></div>
        <p class="td-meta">${e(a.host)} · ${a.fresh?"新会话":"已有会话"} · ${a.accepted?"宿主已接收":"未证实接收"} · 第 ${a.version} 版</p>
        ${a.reason?`<p class="td-warning">${e(reason(a.reason))}</p>`:""}
        ${a.unavailable?'<p class="td-warning">关联依据或产物已失效。</p>':a.artifact?`<pre class="td-result">${e(a.artifact)}</pre>`:""}
        ${unknown?`<div class="td-actions">${a.thread&&!paused(c)?button("reconcile","核对回执","tonal",id):""}${button("settle","已自行核对","text",id)}</div>`:""}
        ${recheck?button("reconcile","重新读取原会话结果","tonal",id):""}
        <details><summary>关联信息</summary><p>派发编号 ${e(a.dispatch)}<br>会话 ${e(a.thread||"尚未确认")}${a.artifact_id?`<br>产物 ${e(a.artifact_id)}`:""}</p></details>
      </div>`;
    }).join("")}</section>`;
  }
  function evidence(c) {
    const displayed=new Set();
    function reply(q) {
      const id=q.related[0]?.id;
      if (!q.response || displayed.has(id)) return "";
      displayed.add(id);
      return `<div class="td-reply"><strong>Agent · ${e(verbs[q.response.outcome])}${q.response.partial?" · 节选":""}</strong><p>${e(q.response.quote)}</p></div>`;
    }
    return `<section class="td-section"><h3>依据 <span>${fmt(c.evidence_count)} 条</span></h3>
      <ol class="td-trail">${c.evidence.map((q,i)=>`<li class="${i===c.evidence.length-1?"td-latest":""}">
        <span class="td-dot" aria-hidden="true"></span>
        <div class="td-between"><strong>${e(roles[q.role]||"记录")} · ${e(verbs[q.event]||"记录")}</strong><time>${date(q.at,true)}</time></div>
        <p class="td-quote">${e(q.quote)}</p>
        ${reply(q)}
        <div class="td-links"><span>${e(q.provider||source(q.source))}${q.session_id?" · "+e(q.session_id.slice(-8)):""}${q.mode==="proposal"?" · Agent 建议":""}${q.inferred?" · 项目待核":""}</span>
          <details class="td-originals"><summary>原文与上下文</summary>
          <div class="td-actions">${button("evidence","查看原文","tonal",`data-i="${i}"`)}
          ${q.session_ref&&q.source==="ai_chat"?button("exchange","前后文","text md-btn--compact",`data-i="${i}"`):""}
          ${root.dataset.trial?"":`<button class="md-btn md-btn--text md-btn--compact" data-action="jump-source" data-source="${e(q.source)}" data-event-id="${e(q.id)}" data-session-id="${e(q.session_id)}" type="button">${q.session_id?"原会话":"来源"}</button>`}
          ${q.related.map((r,j)=>button("related",(r.contradicts?"反驳证据":q.response&&j===0?"答复全文":"相关原文")+(q.related.length>1?" "+(j+1):""),"text md-btn--compact",`data-i="${i}" data-j="${j}"`)).join("")}
        </div></details></div></li>`).join("")}</ol></section>`;
  }
  function originalCheck(c,incomplete) {
    if (c.unavailable || incomplete || closed.includes(c.status)) return "";
    if (paused(c) && (c.status==="agent" || c.busy || c.status==="unknown")) {
      return `<div class="td-route td-paused">${icon("M8 5v14M16 5v14")}<div>
        <strong>已暂停 Agent 访问</strong><p>你仍可自行处理和核对结果。已发出的请求可能继续执行。</p>
        </div></div>`;
    }
    if (c.status!=="agent" || root.dataset.trial==="local") return "";
    const original=c.targets.items.find(t=>t.mode==="original");
    const check=c.original_check || (original ? (original.reason||"indexed") : "");
    const available=canHandoff(c), matched=available && original && !original.reason;
    const note=!c.project ? "请先在「纠正事项」里核实项目。"
      : matched ? "预览时会核对会话和工作区。只有你确认后才会发送。"
      : check && check!=="indexed" ? reason(check)
      : available ? "没有可核实的原会话。你可以另选目标，先预览要发送的内容。"
      : reason(c.targets.reason||c.targets.items.find(t=>t.reason)?.reason||"target_unavailable");
    const label=matched?"原会话 · "+(original.host||"已找到")+(original.session_id?" · "+original.session_id.slice(-8):"")
      : available?"选择交接目标":"暂时无法交接";
    const missing=[!c.deliverable && "交付物",!c.acceptance && "验收要求"].filter(Boolean);
    return `<div class="td-route">${icon(matched?"M5 6h14v10H9l-4 4zM9 10h6M9 13h3":"M12 8v5m0 3v.1M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0")}
      <div><strong>${e(label)}</strong><p>${e(note)}${available && missing.length?`可在「更多操作」补充${missing.join("和")}。`:""}</p></div></div>`;
  }
  function detail(c) {
    const changed=c.latest && c.latest!==c.next_step && c.latest!==c.title;
    const incomplete=data?.more && !c.unavailable;
    return `<div class="td-detail">
      <div class="td-back">${button("back","‹  返回清单","text")}</div>
      <div class="td-overline"><span>${icon("M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z")}${e(c.project||"未归项目")}</span>
        <strong class="${["unknown","blocked","verify"].includes(c.status)?"td-warning":c.status==="done"?"td-ok":""}">${e(status[c.status])}</strong></div>
      <h2>${e(title(c))}</h2>
      ${revised(c)?`<p class="td-original"><span>原任务</span> ${e(c.title)}</p>`:""}
      ${c.conflicts?.length?`<p class="td-warning">另一条变更可能影响这件事。请核对后再继续。</p>
        <div class="td-actions">${c.conflicts.filter(id=>data.items.some(i=>i.id===id)).map((id,i)=>button("conflict","查看可能的变更"+(i?" "+(i+1):""),"tonal",`data-id="${e(id)}"`)).join("")}</div>`:""}
      ${incomplete && c.owner==="agent" && !closed.includes(c.status)?'<p class="td-warning">完成整理后才能交接。</p>':""}
      ${c.unavailable?'<p class="td-warning">有依据已失效。为避免恢复过时判断，已隐藏原来的安排。</p>':`
        <dl class="td-summary">
          <div><dt>负责人</dt><dd>${e(owners[c.owner]||"待确认")}</dd></div>
          <div><dt>${c.trigger?"等待条件":c.proposed_ms?"拟定时间":c.due_ms?"约定时间":"时间"}</dt>
          <dd>${e(due(c)||"未约定")}${c.due && c.due_origin?` <span>据 ${date(c.due_origin)} 原文</span>`:""}</dd></div>
        </dl>
        <dl class="td-facts">${c.deliverable&&c.deliverable!==c.title?`<dt>交付物</dt><dd>${e(c.deliverable)}</dd>`:""}
        ${c.acceptance?`<dt>验收要求</dt><dd>${e(c.acceptance)}</dd>`:""}</dl>
        ${!revised(c)&&!closed.includes(c.status) && c.next_step&&c.next_step!==c.title?`<div class="td-next"><h3>下一步</h3><p>${e(c.next_step)}</p></div>`:""}
        ${changed?`<p class="td-change"><strong>${e(verbs[c.reason]||"最新变化")}</strong> ${e(nice(c.latest,240))}</p>`:""}
        ${c.status==="reported"?'<p class="td-warning">原文提到交付，尚未核对产物。请先查看依据。</p>':c.needs_review?'<p class="td-warning">责任人、状态或来源还有疑点。核实后才能交给会话。</p>':""}
        ${c.status==="elapsed"?'<p class="td-meta">这段日程的时间已过，未核实是否参加。</p>':""}
        ${originalCheck(c,incomplete)}
        ${c.busy?'<p>接手或撤销会阻止回执继续推进，已经送到宿主的请求仍可能执行。</p>':""}`}
      ${attempts(c)}
      <div class="td-actions td-task-actions" role="group" aria-label="事项操作">${controls(c)}</div>
      ${c.evidence.length?evidence(c):""}
      <details class="td-section"><summary>事项历史 · 第 ${c.version} 版
        ${c.last_ms?`<time>最近记录 ${date(c.last_ms,true)}</time>`:""}</summary>
        ${[...c.history].reverse().map(h=>`<div class="td-history"><time>${date(h.at,true)}</time><span>${e(historyName(h.op))}</span><span>v${h.version}</span></div>`).join("")}
      </details></div>`;
  }
  function historyName(op) {
    return status[op] || ({observed:"提取到依据",reclassified:"重新核对后不构成事项",revised:"依据有修订",proposal:"收到建议",withdrawn:"依据撤回",
      owner_stopped:"本人结束跟踪",historical_receipt:"收到旧版回执",cancel:"本人取消",take:"本人接手",edit:"纠正",
      merge:"合并",split:"拆分",split_from:"拆出",reopen:"重新打开",confirm:"本人核实",repair:"重新核对",
      wait:"改为等待",ignore:"忽略",reject:"退回",flagged:"从查漏中选入",unresolved_change:"有待核实的变更"})[op] || "更新";
  }

  let modalTask=null, comparison=null;
  function stopComparison() {
    comparison?.abort();
    comparison=null;
  }
  function clearPreview() {
    clearTimeout(previewClock); previewClock=null;
    const pr=preview;
    preview=null;
    if (pr) api(taskPath(pr.id)+"/discard",{token:pr.token}).catch(()=>{});
  }
  window.addEventListener("pagehide",()=>{ if (comparison||preview) dismiss(); });
  function modal(label,body,footer="") {
    const box=$("dialog");
    if (!box) return;
    stopComparison();
    ++dialogRun;
    // Keep the version the user actually saw, even while a running task polls.
    if (!box.open) modalTask=current;
    box.innerHTML=`<div class="td-between td-dhead"><h2 id="td-dialog-title">${e(label)}</h2>
      ${button("close","关闭","text")}</div><div class="td-dbody">${body}</div>
      <div role="alert" id="td-problem" hidden></div>
      <div class="td-dfoot">${footer||button("close","返回","outlined")}</div>`;
    if (!box.open) {
      if (typeof box.showModal==="function") box.showModal();
      else box.setAttribute("open","");
    }
    // Replacing a dialog's contents also replaces its focused control.
    box.querySelector(".td-dhead button").focus({preventScroll:true});
    $(".td-dbody").scrollTop=0;
    return dialogRun;
  }
  function dismiss() {
    stopComparison();
    ++dialogRun;
    const box=$("dialog");
    reviewRows=[];
    clearPreview(); modalTask=null; leads=null; lookup=null; briefItems=[]; briefProject="";
    if (box?.open) {
      if (box.close) box.close(); else box.removeAttribute("open");
      box.replaceChildren();
    }
  }
  function alertError(err) {
    if ($("dialog")?.open && $("#td-problem")) {
      const issue=$("#td-problem");
      issue.hidden=false; issue.textContent=err.message;
      if (err.status===409 && $("dialog [data-td=decide]")) {
        $(".td-dfoot").innerHTML=button("reload","刷新清单","tonal");
        $("dialog [data-td=reload]").focus();
      }
      if (preview) $("dialog [data-td=send]")?.setAttribute("disabled","");
    } else notice(err.message,true);
  }
  async function inspect(q,paired=false) {
    const path=q.pin?"/sources/read":q.lead?"/leads/"+encodeURIComponent(q.lead)+"?answer="+!!q.answer:
      taskPath(current.id)+"/evidence?handle="+encodeURIComponent(q.id)+"&stamp="+encodeURIComponent(q.stamp);
    const key=modal(paired?"对话前后文":"查看原文",loading("正在核对版本和权限…"),
      q.pin?button("lookup-back","返回搜索"):q.lead?button("leads","返回查漏","tonal",`data-group="${e(q.group)}" data-offset="${e(q.offset)}"`):"");
    let offset=0,full="";
    async function readMore() {
      const reply=q.pin?await api(path,{pin:q.pin,offset,nearby:paired}):
        await api(path+"&offset="+offset+(q.lead?"":"&nearby="+paired));
      if (key!==dialogRun) return;
      const body=$(".td-dbody");
      if (paired) {
        const edges={end:"已到可读范围的尽头",more:"另有记录，可从原会话继续查看",boundary:"已在访问或会话边界停下",
          budget:"中间记录超过读取范围",unordered:"无法核实先后顺序",missing_body:"原文缺失"};
        body.innerHTML=`<p class="td-meta">之前 · ${e(edges[reply.before])}</p>`+reply.items.map(row=>`
          <div class="td-source"><strong>${row.id===(q.pin?.id||q.id)?"当前依据 · ":""}${e(roles[row.role])} · ${date(row.t_start,true)}</strong>
          <pre>${e(row.text)}</pre>${row.next_offset?'<p class="td-meta">此处为节选，可在原会话查看其余内容。</p>':""}</div>`).join("");
        body.insertAdjacentHTML("beforeend",`<p class="td-meta">之后 · ${e(edges[reply.after])}</p>`);
      } else {
        if (reply.gap) { body.innerHTML=loading("原文文件暂时不可用，请检查本机归档。"); return; }
        full+=reply.text;
        const top=body.scrollTop;
        body.innerHTML=`<div class="td-source"><strong>${e(source(reply.source))} · ${date(reply.t_start,true)}</strong>
          <p class="td-meta">${e(reply.id)} · 修订 ${reply.revision}</p>
          <pre>${e(full)}</pre>${reply.next_offset?button("more-raw","继续读取"):""}</div>`;
        body.scrollTop=top;
        offset=reply.next_offset;
        $("[data-td=more-raw]")?.addEventListener("click",async ev=>{
          ev.currentTarget.disabled=true;
          try {
            await readMore();
            if (key===dialogRun) ($("[data-td=more-raw]")||$("dialog .td-dfoot button"))?.focus({preventScroll:true});
          } catch (err) { if (key===dialogRun) { body.replaceChildren(); full=""; alertError(err); } }
        });
      }
    }
    await readMore();
  }
  const footer = (act,label,attrs="",style="filled")=>button("close","取消","text")+button(act,label,style,attrs);
  const matchNames={project:"项目标签",workspace:"工作区名称",text:"正文",title:"标题"};
  let lookup=null;
  async function findOriginal(term,mine=true,history=[""]) {
    const key=modal("查原文",loading("正在从最近的记录向前查找…"));
    term=term.trim();
    let cursor=history.at(-1), scanned=0, unreadable=0;
    const items=[];
    if (term) {
      do {
        const response=await api("/sources/search",{query:term,mine,cursor,limit:10-items.length});
        if (key!==dialogRun) return;
        items.push(...response.items);
        scanned+=response.scanned; unreadable+=response.unreadable;
        cursor=response.cursor;
        $(".td-dbody").innerHTML=loading("已检查 "+fmt(scanned)+" 条记录，正在继续…");
      } while (cursor && items.length<10);
    }
    lookup={term,mine,history,items,cursor};
    $(".td-dbody").innerHTML=`<p>从 ${date(data.since_ms,true)} 开始查所有项目，包含未提取为事项的记录。命中表示与关键词有关，项目归属需要另行核对。</p>
      <label class="td-find">${icon("M18 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M16 15l5 6")}
        <input id="td-source-query" autocomplete="off" type="search" aria-label="原文关键词" maxlength="120"
          placeholder="项目名、工作区名或一句原话" value="${e(term)}"></label>
      <div class="td-source-options td-between">
        <label><input id="td-source-mine" type="checkbox" ${mine?"checked":""}>只看标为我本人的记录</label>
        ${button("lookup-run","搜索原文","filled md-btn--compact")}
      </div>
      <p class="td-meta">英文按完整单词匹配。${term?"本页检查了 "+fmt(scanned)+" 条，命中 "+items.length+" 条。":""}</p>
      ${unreadable?`<p class="td-warning">有 ${fmt(unreadable)} 条材料不可读或已经变化。</p>`:""}
      ${term&&!items.length?loading(history.length>1?"后续没有更多匹配。":"当前可读范围内没有找到。可尝试其他关键词或扩大到所有角色。"):""}
      ${items.map((x,i)=>`<div class="td-source td-lead">
        <div class="td-between"><strong>${e(x.project||"未归项目")}${x.inferred?" · 推断":""}</strong><time>${date(x.at,true)}</time></div>
        <p class="td-meta">${e(source(x.source))} · ${e(roles[x.role]||"未知")} · 命中${e(x.matches.map(k=>matchNames[k]).join("、"))}</p>
        ${x.title?`<p class="td-meta">${e(x.title)}</p>`:""}<p>${x.offset?"…":""}${e(x.excerpt)}</p>
        <div class="td-actions">${button("lookup-read","原文","text",`data-i="${i}"`)}
        ${x.nearby?button("lookup-around","前后文","text",`data-i="${i}"`):""}
        ${x.tasks.map((id,n)=>button("lookup-task","查看事项"+(x.tasks.length>1?" "+(n+1):""),"tonal",`data-id="${e(id)}"`)).join("")}
        ${x.quote?button("lookup-pick","加入待核实","tonal",`data-i="${i}"`):""}</div>
      </div>`).join("")}`;
    $(".td-dfoot").innerHTML=(history.length>1?button("lookup-prev","上一页"):"")+
      (term?`<span class="td-meta">第 ${history.length} 页</span>`:"")+
      (cursor?button("lookup-next","继续向前查"):button("close","返回"));
    if (!term) $("#td-source-query").focus();
  }
  function pickSource(i) {
    const x=lookup.items[i];
    modal("加入待核实",`<p>${x.reuse?"将沿用已有的单条线索和它的依据。":"只保留能在原文中唯一定位的摘录。"}加入后仍需核对项目和负责人。</p>
      <label class="td-form">原文摘录<textarea id="td-quote" rows="5" maxlength="1200">${e(x.quote)}</textarea></label>`,
      button("lookup-back","返回搜索","text")+button("lookup-flag","确认加入","filled",`data-i="${i}"`));
  }
  async function showSourceTask(id,modeName) {
    dismiss(); selected=id; mode=modeName; project=filter=kind=query="";
    root.classList.add("td-picked");
    const request=reload({keep:true}), run=epoch;
    await request;
    if (run!==epoch || STATE.tab!=="todos") return;
    if (selected!==id) notice("原事项已有变化，请更新清单后重新核对。",true);
  }
  const leadTypes = {independent:"模型线索",long:"较长记录",question:"单次追问",report:"单独的交付说法",hold:"尚未匹配事项的暂停要求"};
  let leads=null;
  async function reviewLeads(group="",offset=0,scope=leads?.scope||{query,project,kind}) {
    if (!data) {
      modal("查漏",loading("请先读取事项清单。"),button("reload","重试","tonal"));
      return;
    }
    const key=modal("查漏",loading("正在核对记录版本和可见范围…"));
    const filtered=scope.query||scope.project||scope.kind;
    const result=filtered?await api("/leads/search",{group,offset,...scope})
      :await api("/leads?group="+encodeURIComponent(group)+"&offset="+offset);
    if (key!==dialogRun) return;
    leads={...result,group,scope};
    const projects=Array.from(new Set([...data.items.map(c=>c.project),scope.project].filter(Boolean))).sort();
    const steps=(g,n)=>`data-group="${e(g)}" data-offset="${n}"`;
    const page=(label,n)=>button("leads",label,"tonal",steps(group,n));
    const filter=(k,v,n)=>button("leads",v+" "+fmt(n),group===k?"filled":"tonal",steps(k,0));
    const groups=Object.entries(leadTypes).filter(([k])=>result.counts[k]);
    const summary=groups.reduce((n,[k])=>n+result.counts[k],0);
    $(".td-dbody").innerHTML=`<p>在未列入清单的线索里查找。搜索会核对原文和答复，每条最多读前 32,000 字。</p>
      <label class="td-find">${icon("M18 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M16 15l5 6")}
        <input id="td-lead-query" autocomplete="off" type="search" aria-label="搜索线索" maxlength="120" placeholder="项目、原文或答复中的关键词" value="${e(scope.query)}"></label>
      <div class="td-selects td-lead-filters">
        <select id="td-lead-project" aria-label="线索项目">${options({"":"全部项目",...Object.fromEntries(projects.map(p=>[p,p]))},scope.project)}</select>
        <select id="td-lead-kind" aria-label="线索类型">${options({"":"全部类型",...kinds},scope.kind)}</select>
        ${filtered?button("lead-clear","重置","text md-btn--compact"):""}${button("lead-search","查线索","filled md-btn--compact")}
        ${data.more?"":button("lookup-leads","查原文","tonal md-btn--compact")}
      </div>
      ${groups.length?`<div class="td-actions">${filter("","全部",summary)}${groups.map(([k,v])=>filter(k,v,result.counts[k])).join("")}</div>`:""}
      ${result.counts.independent?'<p class="td-meta">模型独立标记的类别可能有误，需要你核实。这里只统计索引里的线索。</p>':""}
      ${result.unavailable?`<p class="td-warning">本页有 ${fmt(result.unavailable)} 条已变化或不可用，已隐藏。</p>`:""}
      ${result.excluded||result.clipped?`<p class="td-warning">搜索范围内有 ${fmt(result.excluded)} 条依据不可用，${fmt(result.clipped)} 条长记录仅读取了部分内容。</p>`:""}
      ${!result.total?loading(data.more?"请先整理近 30 天，再查看查漏记录。":"这个范围没有待核对的额外线索。"):""}
      ${result.items.map((x,i)=>`<div class="td-source td-lead">
        <div class="td-between"><strong>${e(x.project||source(x.source))} · ${e(roles[x.role])}</strong><time>${date(x.at,true)}</time></div>
        <p class="td-meta">${e(leadTypes[x.reason])}${x.kind?" · "+e(kinds[x.kind]):""}</p>
        <p>${e(x.text)}${x.partial?"…":""}</p>
        ${x.answer?`<p class="td-reply">答复节选 · ${e(x.answer)}</p>`:""}
        <div class="td-actions">${button("lead-raw","原文","text",`data-i="${i}"`)}
        ${x.answer?button("lead-reply","答复全文","text",`data-i="${i}"`):""}
        ${button("lead-pick","加入待核实","tonal",`data-i="${i}"`)}</div>
      </div>`).join("")}`;
    $(".td-dfoot").innerHTML=(offset?page("上一页",Math.max(0,offset-10)):"")+
      `<span class="td-meta">${result.total?Math.floor(offset/10)+1:0} / ${Math.ceil(result.total/10)} 页</span>`+
      (offset+10<result.total?page("下一页",offset+10):button("close","返回","tonal"));
  }
  function chooseLead(i) {
    const x=leads.items[i];
    modal("加入待核实",`<p>核对后可以改标题、选负责人或合并到已有事项。此操作不会派发。</p>
      <label class="td-form">原文摘录<textarea id="td-quote" rows="5" maxlength="1200">${e(x.text)}</textarea></label>
      <p class="td-meta">只选原文中确切出现的文字。已有单次追问或交付记录会沿用原来的依据。</p>`,
      button("leads","返回查漏","text",`data-group="${e(leads.group)}" data-offset="${e(leads.offset)}"`)+button("lead-add","确认加入","filled",`data-i="${i}"`));
  }
  async function flagLead(i) {
    const quote=$("#td-quote").value.trim();
    const run=epoch;
    const result=await api("/leads/"+encodeURIComponent(leads.items[i].key)+"/flag",{quote});
    if (run!==epoch || STATE.tab!=="todos") return;
    dismiss(); selected=result.id; mode="verify"; project=filter=kind=query="";
    root.classList.add("td-picked");
    await reload({keep:true});
  }
  function editor(c,verify=false) {
    const field=(key,label,max,area=false,required=false)=>`<label>${label}
      ${area?`<textarea name="${key}" rows="2" maxlength="${max}" ${required?"required":""}>${e(c[key])}</textarea>`:
        `<input name="${key}" maxlength="${max}" value="${e(c[key])}" ${required?"required":""}>`}</label>`;
    modal(verify?"核实事项":"纠正事项",`<form id="td-fields" class="td-form">
      ${field("title","事项",180,false,true)}
      <div class="td-pair">${field("project","所属项目",120)}
        <label>负责人<select name="owner">${options(owners,c.owner)}</select></label></div>
      ${field("next_step","下一步",600,true,true)}
      <div class="td-pair">${field("due","确定时间",100)}${field("trigger","等待条件",180)}</div>
      <small>确定时间和等待条件选填一项。未约定的时间请留空。</small>
      ${field("deliverable","交付物",240)}${field("acceptance","验收要求",500,true)}
    </form>`,footer("save",verify?"确认并保存":"保存",`data-op="${verify?"confirm":"edit"}"`));
    $("#td-fields").onsubmit=ev=>ev.preventDefault();
  }
  function manage(c) {
    const controls=taskActions(c).more;
    controls.push(["wait","改为等待","填写继续工作的条件"],
      ["merge","合并到本项","保留同项目两项的依据"],
      ["split","拆出一项",c.evidence.length<2?"需要至少两条依据":"选择单独跟进的依据"]);
    if (!["verify","reported"].includes(c.status)) controls.push(["ignore","忽略","可从全部事项重开"]);
    controls.push(["cancel","取消事项","保留历史和依据"]);
    modal("更多操作",`<p class="td-meta">${e(title(c))}</p>`+controls.map(([act,label,hint])=>
      `<button type="button" class="td-option" data-td="${act}" ${act==="split"&&c.evidence.length<2?"disabled":""}>
        <span>${label}</span>${hint?`<small>${hint}</small>`:""}${icon("m9 5 7 7-7 7")}</button>`).join(""));
  }
  function selectParts(c,split) {
    const choices=split?c.evidence.map(q=>[q.slot,q.quote,roles[q.role]+" · "+date(q.at)]):
      data.items.filter(x=>x.id!==c.id && x.project===c.project && !x.unavailable && !closed.includes(x.status) && !x.busy)
        .map(x=>[x.id,x.title,status[x.status]]);
    modal(split?"选择拆出的依据":"选择要合并的事项",choices.length?choices.map(([key,text,label])=>`
      <label class="td-choice"><input type="${split?"checkbox":"radio"}" name="part" value="${e(key)}">
        <span><strong>${e(label)}</strong><br>${e(nice(text,150))}</span></label>`).join(""):
      loading("同一项目内没有可合并的其他事项。"),choices.length?footer(split?"save-split":"save-merge",split?"拆出一项":"合并"):"");
  }
  async function change(op,params={},card=modalTask||current) {
    let adjacent=null;
    if (["done","cancel","ignore"].includes(op)) {
      const ids=visibleCards().map(c=>c.id);
      const i=ids.indexOf(card.id);
      if (i>=0) adjacent={id:card.id,ids:[...ids.slice(i+1),...ids.slice(0,i).reverse()]};
    }
    const run=epoch;
    const result=await api(taskPath(card.id)+"/action",{version:card.version,op,...params});
    if (run!==epoch || STATE.tab!=="todos") return;
    dismiss();
    if (result.other) selected=result.other;
    notice(historyName(op)+"已记录");
    await reload({keep:true,adjacent});
  }

  function targetRow(t) {
    const label={original:"原会话",linked:"关联会话",other:"同项目会话",new:"新建独立会话"}[t.mode];
    return `<div class="td-decision"><div><strong>${e(label)} · ${e(t.host)}</strong>
      ${t.reason?`<p class="td-warning">${e(reason(t.reason))}</p>`:
        `<p>${e(t.workspace)}<br>${e(t.session_id||"将在确认后新建，不继承会话历史。")}</p>`}</div>
      ${button("resume","预览","outlined",t.reason?"disabled":`data-handle="${e(t.handle)}"`)}</div>`;
  }
  function choose(c) {
    const t=c.targets;
    modal("指定会话",`<p>${e(c.project)} · 请选择具体会话。预览时会核对本机线程。</p>
      <div id="td-targets">${t.items.map(targetRow).join("")}</div>
      ${!t.items.length?loading(reason(t.reason)):""}
      ${t.more?button("more-targets","更多同项目会话","text",`data-offset="${t.next_offset}"`):""}`);
  }
  async function moreTargets(btn) {
    const key=dialogRun;
    const next=await api(taskPath(modalTask.id)+"/targets?offset="+Number(btn.dataset.offset));
    if (key!==dialogRun) return;
    if (next.dispatch_paused) {
      modal("已暂停 Agent 访问",`<p>${e(reason("agent_paused"))}</p>`,button("reload","返回清单","tonal"));
      return;
    }
    $("#td-targets").insertAdjacentHTML("beforeend",next.items.filter(t=>t.mode==="other").map(targetRow).join(""));
    if (next.more) btn.dataset.offset=String(next.next_offset);
    else btn.remove();
  }
  function countDown(pr,key) {
    clearTimeout(previewClock);
    if (key!==dialogRun || preview!==pr) return;
    const seconds=Math.max(0,Math.ceil((pr.expires-Date.now())/1000));
    const clock=$("#td-clock");
    if (!clock) return;
    if (seconds>0) {
      clock.textContent=`${Math.floor(seconds/60)}:${String(seconds%60).padStart(2,"0")} 后失效`;
      previewClock=setTimeout(()=>countDown(pr,key),Math.min(1000,pr.expires-Date.now()));
      return;
    }
    const sendButton=$("dialog [data-td=send]");
    const focused=sendButton===document.activeElement;
    clearPreview();
    clock.textContent="预览已过期";
    sendButton?.remove();
    $(".td-dfoot").insertAdjacentHTML("beforeend",button("resume","重新预览","filled",`data-handle="${e(pr.handle)}"`));
    const message=$("#td-problem");
    message.hidden=false;
    message.textContent="尚未发送。重新预览时会再次核对会话和最新依据。";
    if (focused) $("dialog [data-td=resume]")?.focus();
  }
  async function resume(c,handle) {
    if (!c || paused(c) || !handle) throw new Error(reason(paused(c)?"agent_paused":"target_unavailable"));
    const key=modal("核对目标",loading("正在核对本机线程、最新依据和工作区…"));
    let result;
    try { result=await api(taskPath(c.id)+"/preview",{version:c.version,handle}); }
    catch(err) {
      if (key===dialogRun) modal("未发送",`<p class="td-warning">${e(err.message)}</p><p>可以返回清单更新资料、自己接手，或重新选择可用的目标。</p>`);
      return;
    }
    if (key!==dialogRun || c.id!==selected) {
      await api(taskPath(c.id)+"/discard",{token:result.token}).catch(()=>{});
      return;
    }
    let packet;
    try {
      if (result.id!==c.id || result.version!==c.version || !result.token || !result.dispatch ||
          !Number.isFinite(result.expires) || !result.target) throw new Error();
      packet=JSON.parse(result.material.slice(result.material.indexOf("\n{")+1));
      if (!Array.isArray(packet.evidence) || !packet.next_step) throw new Error();
    } catch (_) {
      if (result.token) api(taskPath(c.id)+"/discard",{token:result.token}).catch(()=>{});
      modal("无法核实交接内容","<p>这次预览不完整，尚未发送。请刷新清单后重新选择。</p>",button("reload","刷新清单","tonal"));
      return;
    }
    const t=result.target;
    const previewRun=modal(t.new?"确认新建会话":"确认交给会话",`<dl class="td-facts">
        <dt>宿主</dt><dd>${e(t.host)} · ${e(t.project)}</dd>
        <dt>工作区</dt><dd>${e(t.workspace)}</dd>
        <dt>目标会话</dt><dd>${e(t.new?"确认后新建":t.session_id)}</dd>
      </dl>
      <div class="td-next"><h3>本轮要求</h3><p>${e(packet.next_step)}</p>
        ${packet.deliverable?`<p>交付物 · ${e(packet.deliverable)}</p>`:""}
        ${packet.acceptance?`<p>验收要求 · ${e(packet.acceptance)}</p>`:'<p class="td-meta">未单列验收要求，收到结果后需要你核对。</p>'}</div>
      <section class="td-section"><h3>随任务发送的依据</h3>
      ${packet.evidence.map(q=>`<div class="td-source"><strong>${q.source_session==="target"?"原会话":"其他来源"} · ${e(roles[q.role])} · ${date(q.at,true)}</strong>
        <p>${e(q.quote)}</p>${q.reported_response?`<p class="td-reply">答复${q.response_partial?"节选":""} · ${e(q.reported_response)}</p>`:""}
        ${(q.related||[]).map(r=>`<p class="td-reply"><strong>${r.contradicts?"反驳证据":"支持证据"}${r.partial?"节选":""} · ${date(r.at,true)}</strong><br>${e(r.quote)}</p>`).join("")}</div>`).join("")}</section>
      <p class="td-warning">${root.dataset.trial==="demo"?"这是本机模拟，不会调用模型或发送到真实会话。":`只请求一次文本结果。宿主可能把这些材料${t.new?"":"和原会话历史"}发给云端模型。`}</p>
      <details class="td-source"><summary>查看完整发送内容 · 第 ${result.version} 版</summary>
        <pre>${e(result.material)}</pre></details>`,
      `<span class="td-meta" id="td-clock" role="timer" aria-live="off"></span>`+footer("send",t.new?"确认新建并发送":"确认发送"));
    preview={...result,handle};
    countDown(preview,previewRun);
  }
  async function send(ev) {
    const p=preview;
    if (!p || !ev.isTrusted || window.top!==window) throw new Error("请从本机工作台亲自确认。");
    if (p.expires<=Date.now()) { countDown(p,dialogRun); return; }
    if (selected!==p.id || modalTask?.version!==p.version || paused(current)) {
      clearPreview();
      modal("需要重新核对","<p>事项或访问权限已变化，本次没有发送。</p>",button("reload","刷新清单","tonal"));
      return;
    }
    const owner=lifecycle;
    clearTimeout(previewClock); previewClock=null; preview=null;
    const key=modal("正在确认",loading("正在核对材料是否变化，请勿重复提交…"));
    try {
      await api(taskPath(p.id)+"/confirm",{token:p.token,dispatch:p.dispatch,approved:true});
    } catch(err) {
      if (owner!==lifecycle) return;
      if (key===dialogRun) modal("请核对派发状态",`<p class="td-warning">${e(err.message)}</p>
        <p>请先查看执行记录。系统不会重发或切换会话。</p>`,button("reload","刷新清单","tonal"));
      else if (STATE.tab==="todos") notice("派发状态未确认。请先核对执行记录，避免重复发送。",true);
      return;
    }
    if (owner!==lifecycle) return;
    if (key===dialogRun) dismiss();
    if (STATE.tab==="todos") await reload({keep:true});
  }
  async function reconcile(c,dispatch,checked_by_owner) {
    const run=epoch;
    await api(taskPath(c.id)+"/reconcile",{version:c.version,dispatch,checked_by_owner});
    if (run!==epoch || STATE.tab!=="todos") return;
    dismiss(); await reload({keep:true});
  }
  const briefLabels={
    reading:"阅读",meeting:"日程",tentative:"待答复",all_day:"全天",tentative_day:"全天 · 待答复",due:"到期",
    blocked:"受阻",review:"待评审",decision:"已确认",check_with_owner:"待核实"
  };
  let briefItems=[], briefProject="";
  const briefTime=item=>{
    if (/^\d{4}-\d{2}-\d{2}$/.test(item.at)) return item.at.slice(5).replace("-","/");
    const start=date(Date.parse(item.at),true);
    if (!item.until) return start;
    const end=new Date(item.until), begin=new Date(item.at), sameDay=end.toDateString()===begin.toDateString();
    if (begin<end && end-begin<60000) return start+" · 不足 1 分钟";
    return start+" – "+(sameDay?end.toLocaleTimeString("zh-CN",{hour:"2-digit",minute:"2-digit",hour12:false}):date(+end,true));
  };
  const meeting=item=>item?.type==="meeting" || item?.type==="tentative";
  function overlapLabel(item,items) {
    if (!meeting(item) || !item.overlaps?.length) return "";
    const peers=items.filter(p=>meeting(p) && p.id!==item.id && item.overlaps.includes(p.id) && p.overlaps?.includes(item.id));
    if (!peers.length) return "";
    if (peers.length>1) return `与 ${peers.length} 项时间重叠`;
    const from=new Date(Math.max(Date.parse(item.at),Date.parse(peers[0].at)));
    const to=new Date(Math.min(Date.parse(item.until),Date.parse(peers[0].until)));
    if (!(from<to) || from.toDateString()!==to.toDateString() || from.getTimezoneOffset()!==to.getTimezoneOffset())
      return "时间重叠";
    if (to-from<60000) return "重叠不足 1 分钟";
    const clock=t=>t.toLocaleTimeString("zh-CN",{hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
    return `重叠 ${clock(from)}–${clock(to)}`;
  }
  let reviewRows=[];
  const reviewLabels={decision:"等你确认",blocked:"遇到阻塞",reported_delivery:"交付待核实"};
  function reviewStatus(text) {
    modal("先看近期答复",loading(text),button("reviews","重新核对"));
  }
  async function showReviews() {
    reviewRows=[];
    const scope=project;
    const key=modal("先看近期答复",loading("正在核对双方原文和后续变化…"));
    let page;
    try { page=await api("/reviews",scope?{project:scope}:{}); }
    catch(err) { if (key===dialogRun) reviewStatus(err.message); return; }
    if (key!==dialogRun) return;
    if (scope!==project) return reviewStatus("当前项目已变化，请重新核对。");
    if (page.state==="paused") return reviewStatus("已暂停读取，恢复后请重新核对。");
    if (page.state==="needs_scan")
      return reviewStatus("清单尚未整理完或有新记录。请返回事项，整理或更新清单后再看。");
    if (page.state!=="ready") return reviewStatus("暂时无法核对答复。");
    const quote=part=>e(part.quote)+(part.partial?"…":"");
    const items=page.items.map((r,i)=>`<li class="td-review-entry">
      <div class="td-review-head"><span class="td-review-kind" data-reason="${e(r.reason)}">${e(reviewLabels[r.reason]||"待核实")}</span>
        <h3>${e(r.project)}</h3><time>${e(date(r.at_ms,true))}</time></div>
      <div class="td-review-pair"><span>我</span><p>${quote(r.request)}</p>
        <span>助手</span><p>${quote(r.reply)}</p></div>
      ${button("review-pick","查看事项","text md-btn--compact",`data-i="${i}" aria-label="查看第 ${i+1} 项的事项和依据"`)}
      </li>`).join("");
    reviewRows=page.items;
    const body=items?`<ol class="td-review-list">${items}</ol>`:loading("这个范围内暂时没有符合条件的答复。其他事项可在「待核实」中查看。");
    modal("先看近期答复",`<p class="td-meta">${e(scope||"全部项目")} · 近 72 小时，最多 5 项。仅按项目筛选，交付需核实。</p>${body}
      ${page.truncated?'<p class="td-meta">仅列出部分记录。请更新清单或选定项目后再看。</p>':""}`,
      button("close","返回清单","text")+button("reviews","刷新答复","tonal"));
  }
  async function openReview(i) {
    const row=reviewRows[i], scope=project;
    if (!row) return;
    reviewRows=[];
    const key=modal("核对近期答复",loading("正在检查是否有更新…"));
    let page;
    try { page=await api("/reviews",scope?{project:scope}:{}); }
    catch(err) { if (key===dialogRun) reviewStatus(err.message); return; }
    if (key!==dialogRun) return;
    if (scope!==project) return reviewStatus("当前项目已变化，请重新核对。");
    const matches=page.state==="ready" && page.items.some(x=>
      x.task_id===row.task_id && x.version===row.version && x.project===row.project &&
      ["request","reply"].every(k=>x[k].id===row[k].id && x[k].stamp===row[k].stamp));
    if (!matches) return reviewStatus("事项或依据已有变化。请更新清单后重新核对。");
    dismiss();
    selected=row.task_id; mode="verify";
    root.classList.add("td-picked");
    const request=reload({keep:true}), run=epoch;
    await request;
    if (run!==epoch || STATE.tab!=="todos") return;
    if (selected!==row.task_id) notice("这条答复已更新，请重新核对。",true);
    else $('.td-row[aria-current="true"]')?.scrollIntoView?.({block:"nearest"});
  }
  async function showBrief(scope=project,returnTo=null) {
    briefItems=[];
    briefProject=scope;
    const key=modal("今日简报",loading("正在核对日程、进展和决定…"));
    let summary;
    try {
      summary=await api("/brief",scope?{project:scope}:undefined);
      if (!summary.paused && !Array.isArray(summary.items)) throw new Error("简报读取不完整，请重试。");
    } catch(err) {
      if (key===dialogRun) modal("今日简报",`<p class="td-warning">${e(err.message)}</p>`,
        button("close","返回","outlined")+button("brief","重试","tonal",'data-from="brief"'));
      return;
    }
    if (key!==dialogRun) return;
    if (summary.paused) {
      modal("今日简报",loading("已暂停向 Agent 提供上下文。"));
      return;
    }
    briefItems=summary.items;
    const groups=[
      ["接下来 24 小时",["meeting","tentative","all_day","tentative_day","due"]],
      ["项目进展",["blocked","review"]],
      ["需要你确认",["check_with_owner"]],
      ["已确认的决定",["decision"]]
    ];
    const section=([label,types])=>{
      const rows=briefItems.map((item,i)=>{
        if (!types.includes(item.type)) return "";
        const meta=[briefTime(item),item.project!==scope && item.project].filter(Boolean).join(" · ");
        const overlap=overlapLabel(item,briefItems);
        return `<button type="button" class="td-brief-item" data-td="brief-read" data-i="${i}">
          <span><span class="td-brief-meta"><time>${e(meta)}</time>
            <span class="td-brief-kind" data-kind="${e(item.type)}">${e(briefLabels[item.type])}</span>
            ${overlap?`<span class="td-overlap">${e(overlap)}</span>`:""}</span>
            <strong>${e(item.title)}</strong></span>
          <span class="td-read-link">看依据 ${icon("m9 5 7 7-7 7")}</span></button>`;
      }).join("");
      return rows?`<section class="td-brief-group"><h3>${label}</h3>${rows}</section>`:"";
    };
    const body=groups.map(section).join("") || loading("当前可读记录中没有符合条件的事项。可在来源覆盖里查看同步情况。");
    const stamp=date(summary.as_of_ms,true);
    const schedule=briefItems.some(meeting)?"仅比较所列日程，约时间前请核对原日历。":"未列出定时日程，请核对原日历。";
    modal("今日简报",`<div class="td-brief-intro"><span>${e(scope||"全部项目")} · 更新于 ${e(stamp)}</span>
      <details><summary>简报范围</summary><p>仅显示 Agent 可读记录，不会自动派发。${scope?"跨项目请切回「全部项目」。":""}</p></details></div>
      <p class="td-meta">${schedule}</p>${body}
      ${summary.truncated?'<p class="td-meta">已选取部分记录。可在事项清单中查看其他线索。</p>':""}`,
      button("coverage","来源覆盖","text",'data-from="brief"')+button("brief","刷新简报","tonal",'data-from="brief"'));
    if (returnTo) {
      const i=briefItems.findIndex(item=>item.id===returnTo.id && item.stamp===returnTo.stamp);
      $(`.td-brief-item[data-i="${i}"]`)?.focus();
    }
  }
  async function briefRead(i,offset=0) {
    const item=briefItems[i], scope=briefProject;
    if (!item) return;
    const restore=`data-from="brief" data-return="${i}"`;
    const back=button("brief","返回简报","tonal",restore);
    const key=modal("核对依据",loading("正在核对记录版本…"),back);
    let raw;
    try { raw=await api("/brief/read",{id:item.id,stamp:item.stamp,offset,project:scope||undefined}); }
    catch(err) {
      if (key===dialogRun) modal("核对依据",`<p class="td-warning">${e(err.message)}</p>`,
        button("brief","返回简报","outlined",restore)+button("brief-read","重试","tonal",`data-i="${i}" data-offset="${offset}"`));
      return;
    }
    if (key!==dialogRun) return;
    const paging=raw.next_offset!=null?
      button("brief-read","下一段","outlined",`data-i="${i}" data-offset="${Number(raw.next_offset)}"`):"";
    const prev=offset?button("brief-read","上一段","text",`data-i="${i}" data-offset="${Math.max(0,offset-4000)}"`):"";
    modal("核对依据",`<p class="td-meta">${e(source(raw.source))} · ${e(briefLabels[item.type])} · ${e(briefTime(item))}</p>
      <h3>${e(item.title)}</h3><p class="td-brief-quote">${e(raw.text||"只有标题，没有正文。")}</p>`,
      prev+paging+back);
  }
  const captureNames={browser:"浏览器",ai_chat:"本机对话",voice:"录音",clipboard:"剪贴板"};
  const chatProviders={codex:"Codex",antigravity:"Antigravity",antigravity_cli:"Antigravity CLI",claude:"Claude Code",cursor:"Cursor",
    opencode:"OpenCode",gemini_cli:"Gemini CLI",workbuddy:"WorkBuddy",qclaw:"QClaw",deepseek:"DeepSeek Harness"};
  let selectedChat="codex";
  function sourceChecks(windows={},selectId="td-compare-provider") {
    const action=(id,label)=>button("compare",label+" · "+windows[id]+" 天","outlined",
      `data-collector="${id}" data-days="${windows[id]}"`);
    const actions=Object.entries(captureNames)
      .filter(([id])=>id!=="ai_chat"&&Number.isInteger(windows[id]))
      .map(([id,name])=>action(id,name)).join("");
    const chat=Number.isInteger(windows.ai_chat)?`
      <div class="td-compare-chat">
        <label for="${selectId}">本机对话</label>
        <select id="${selectId}">${Object.entries(chatProviders).map(([k,v])=>
          `<option value="${k}"${k===selectedChat?" selected":""}>${v}</option>`).join("")}</select>
        ${action("ai_chat","核对")}
      </div>`:"";
    if (!actions&&!chat) return "";
    return `<section class="td-section"><h3>采集核对</h3>
      <p>每次核对一个已开启且有采集进度的来源，跳过最近 10 分钟。录音另列本机保存的全部云盘同步回执。</p>
      <div class="td-compare-actions">${actions}</div>${chat}
      <p class="td-meta">只返回汇总数，不会上传、补采或恢复记录。较大的来源可能需要几分钟。</p></section>`;
  }
  function captureResult(id,days,a) {
    const sample=captureSample(id,days,a), r=a.cloud_receipts;
    if (id==="ai_chat" && a.status==="no_comparable_source" && a.sources?.indexed_only_turns) {
      return sample+loading("索引中有 "+fmt(a.sources.indexed_only_turns)+" 条消息暂时无法核对。");
    }
    if (id!=="voice"||!r||!["compared","partial","no_comparable_source"].includes(a.status)) return sample;
    const result=r.eligible?`${fmt(r.matched)} / ${fmt(r.eligible)}`:"无可比样本";
    const names={unmatched:"未匹配",deleted:"已撤回",no_transcript:"标记无转写",silence:"静音跳过",
      superseded:"已由另一段替代",unknown:"状态未知",conflicts:"同编号状态冲突",duplicate:"重复编号",invalid:"格式异常"};
    const details=Object.entries(names).filter(([key])=>r[key]>0)
      .map(([key,label])=>label+" "+fmt(r[key])).join(" · ");
    return sample+`<section class="td-section"><h3>云盘同步 · 本机历史回执</h3>
      <dl class="td-facts"><dt>已核对回执</dt><dd>${fmt(r.checked)}</dd>
      <dt>有转写的录音中已匹配</dt><dd>${e(result)}</dd></dl>
      ${details?`<p class="td-meta">${e(details)}</p>`:""}
      ${r.truncated?'<p class="td-warning">达到核对上限，只显示已检查的部分。</p>':""}
      <p class="td-meta">按录音编号去重，涵盖本机保留的所有日期。可能与收件箱重复，两组数字不能相加。未访问云盘，无法据此判断同步是否完整。</p></section>`;
  }
  function captureSample(id,days,a) {
    const s=a.sources||{}, c=a.counts;
    const warning={archive_unavailable:"无法读取本机索引。",disabled_or_paused:"采集已关闭、暂停或配置不可读。",
      comparison_failed:"本次核对未完成，结果未知。",no_comparable_source:"当前没有可核对的来源。"};
    if (id==="voice" && a.status==="no_comparable_source") {
      if (s.missing_inbox) return loading("未找到本机录音收件箱，无法核对这段时间的收件记录。");
      if (s.read_errors||s.incomplete_read||s.changed_during_read) {
        return loading("本次无法读完收件箱。请检查访问权限或稍后重试。");
      }
      if (!s.pending_or_changed) return loading("本机录音收件箱暂无可核对的记录。");
    }
    if (a.status==="no_comparable_source" && (s.read_errors||s.incomplete_read||s.changed_during_read)) {
      return loading("这次未能读完来源，无法核对。请检查访问权限或稍后重试。");
    }
    if (a.status==="no_comparable_source" && s.pending_or_changed) {
      return loading("来源正在变动，或还没有处理完。请在同步完成后重试。");
    }
    if (a.status==="no_comparable_source" && s.untracked) {
      return loading("当前没有可核对的来源。请先检查本机是否已完成首次同步。");
    }
    if (Object.hasOwn(warning,a.status)) return loading(warning[a.status]);
    if (!["compared","partial"].includes(a.status)||!c) return loading(warning.comparison_failed);
    const row=(name,value)=>`<dt>${e(name)}</dt><dd>${e(value)}</dd>`;
    const labels={browser:"访问和搜索证据",ai_chat:"消息编号",voice:"已明确产出文本的收件记录",clipboard:"归档保留的条目"};
    const status=c.eligible?`${fmt(c.matched)} / ${fmt(c.eligible)}`:"没有符合条件的样本";
    const weak=["browser","ai_chat"].includes(id)?[["仅时间相近",c.time_only]]:[];
    const facts=[["未匹配",c.unmatched],...weak,["已撤回",c.deleted]]
      .map(([k,n])=>`<div><dt>${k}</dt><dd>${fmt(n)}</dd></div>`).join("");
    let detail="",hint="";
    if (id==="browser") {
      detail=row("已核对档案",fmt(s.compared)+" / "+fmt(s.profiles));
      for (const [key,label] of [["page_visit","页面匹配"],["search_query","搜索证据匹配"]]) {
        const b=a.by_kind[key];
        detail+=row(label,b.eligible?fmt(b.matched)+" / "+fmt(b.eligible):"无样本");
      }
      hint=`${fmt(s.distinct_visits)} 次访问中，${fmt(s.any_matched_visits)} 次有记录，${fmt(s.fully_matched_visits)} 次证据齐全。一次访问可能同时产生页面和搜索证据。`;
      if (a.gap_hints && (c.unmatched || c.time_only)) {
        const reasons = {
          page_visit:{possible_short_revisit:"短停留，可能因复访才达到门槛",changed_route:"页面路径变化",unverified:"页面证据不足"},
          search_query:{legacy_day_with_page:"有当次页面和同日同词记录",changed_search_source:"搜索词来源变化",
            changed_term_or_route:"搜索词或路径变化",unverified:"搜索证据不足"}
        };
        for (const [kind,labels] of Object.entries(reasons)) {
          for (const [key,label] of Object.entries(labels)) {
            const n = a.gap_hints[kind]?.[key];
            if (Number.isSafeInteger(n) && n>0) detail+=row(label,fmt(n)+" 条");
          }
        }
        hint+=" 以上线索只细分未匹配和仅时间相近的记录。同日同词按 UTC 日计算，无法证明当次搜索已采集。核对不会自动补录。";
      }
      const origins=a.by_search_source;
      if (origins && a.by_kind.search_query.eligible) {
        for (const [key,label] of [["url","网址中的搜索词"],["content_annotations","访问标注词"],["keyword_search_terms","网址关联词"]]) {
          const part=origins[key];
          if (part?.eligible) detail+=row(label,fmt(part.matched)+" / "+fmt(part.eligible));
        }
        if (origins.keyword_search_terms?.eligible) hint+=" 同一网址的多次访问可能共用关联词，条数不代表主动搜索次数。";
      }
    } else if (id==="ai_chat") {
      detail=row("已核对文件",fmt(s.compared));
      if (c.eligible) detail+=row("本人未匹配",fmt(s.owner_unmatched))+row("子助手未匹配",fmt(s.subagent_unmatched));
      if (c.matched&&Number.isInteger(s.fully_matched)) {
        const ratio=(n,total=c.matched)=>fmt(n)+" / "+fmt(total);
        detail+=row("正文、时间和角色均一致",ratio(s.fully_matched));
        if (s.fully_matched<c.matched) {
          detail+=row("正文一致",ratio(s.body_matched))+row("时间一致",ratio(s.time_matched))+row("角色一致",ratio(s.role_matched));
        }
        detail+=row("原始顺序一致",s.order_compared?ratio(s.order_matched,s.order_compared):"无可比序号");
      }
      hint=c.eligible?"先按来源编号匹配，再比较索引中的正文指纹、时间和角色。仅在双方都有序号时比较顺序。":
        "所选助手在这段时间内没有可比对话。日志、空记录和没有可用正文的条目不计入样本。";
      if (s.pending_bodies) hint+=" 正文待确认的数量不能用来判断漏采。";
      if (s.indexed_only_turns) {
        detail+=row("仅在索引中找到",fmt(s.indexed_only_turns)+" 条");
        if (s.indexed_only_pending_session) detail+=row("其中会话待稳定",fmt(s.indexed_only_pending_session)+" 条");
        if (s.indexed_only_unseen_session) detail+=row("其中未找到会话文件",fmt(s.indexed_only_unseen_session)+" 条");
        hint+=" 仅在索引中找到的消息未计入可比样本，不能据此判断原文丢失。";
      }
    } else if (id==="voice") {
      detail=row("明确无转写",fmt(s.no_transcript))+row("旧版结果未知",fmt(s.legacy))+
        row("其中缺少文本记录",fmt(s.legacy_without_text))+row("缺少文件指纹",fmt(s.missing_asset_signature));
      hint="本组核对收件箱元数据，不播放或转写。缺少文件指纹与旧版结果未知可能重叠。";
    } else if (id==="clipboard") {
      const age=s.manifest_age_minutes;
      detail=row("已核对分片",fmt(s.compared)+" / "+fmt(s.chunks))+row("已过滤",fmt(s.filtered))+
        row("清单距今",Number.isInteger(age)?Math.floor(age/60)+" 小时 "+(age%60)+" 分钟":"未知");
      hint=age>=1440?"清单已超过一天未更新。若近期有复制操作，请检查采集进程。":"仅核对归档中的标识，不读取当前剪贴板。";
    }
    const flags={untracked:"没有进度",pending_or_changed:"待处理或已变动",changed_during_read:"读取时有变化",
      incomplete_read:"读取不完整",read_errors:"读取异常",truncated:"达到上限",malformed_lines:"格式异常行",
      invalid_times:"无效时间",backlog:"积压",duplicate:"重复输入",identity_conflicts:"同编号记录有差异",
      pending_bodies:"正文待确认",reused_steps:"重复步骤号已区分"};
    const cautions=Object.entries(flags).filter(([key])=>s[key]>0)
      .map(([key,k])=>k+" "+fmt(s[key])).join(" · ");
    return `<div role="status"><p class="td-meta">${id==="voice"?"收件箱 · ":""}近 ${fmt(days)} 天 · 截至 ${e(date(a.through_ms,true))}${a.status==="partial"?" · 部分可核对":""}</p>
      <p class="td-compare-summary"><strong>${status}</strong>${c.eligible?`<span>${labels[id]} · 已匹配</span>`:""}</p>
      ${c.eligible?`<meter class="td-compare-meter" aria-label="样本匹配" value="${Number(c.matched)}" max="${Number(c.eligible)}"></meter>`:""}</div>
      ${c.eligible?`<dl class="td-compare-reasons">${facts}</dl>`:""}<div class="td-section">
      <dl class="td-facts">${detail}</dl><p>${e(hint)}</p>
      ${cautions?`<p class="td-meta">留意 · ${e(cautions)}</p>`:""}
      ${c.eligible?"<p class='td-meta'>编号匹配只说明索引中有对应记录。未匹配可能来自同步延迟、格式差异或旧版标识。是否可供 Agent 读取还要看权限。</p>":""}</div>`;
  }
  async function compareSource(id,days) {
    if (!Object.hasOwn(captureNames,id)) return;
    const body={collector:id};
    if (id==="ai_chat") {
      const provider=$("#td-compare-provider")?.value;
      if (!Object.hasOwn(chatProviders,provider)) return;
      selectedChat=provider;
      if (provider!=="codex") body.provider=provider;
    }
    const label=id==="ai_chat"?chatProviders[selectedChat]:captureNames[id];
    const key=modal("采集核对 · "+label,loading("正在本机核对，较大的来源可能需要几分钟。离开后会在下一个检查点停止。"),
      button("coverage","停止核对并返回","outlined",'data-from="all"'));
    const controller=new AbortController();
    comparison=controller;
    try {
      const result=await api("/sources/compare",body,controller.signal);
      if (key===dialogRun) $(".td-dbody").innerHTML=captureResult(id,days,result);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (key===dialogRun) $(".td-dbody").innerHTML=loading(err.message);
    } finally {
      if (comparison===controller) {
        comparison=null;
        $('dialog .td-dfoot [data-td="coverage"]').textContent="返回来源覆盖";
      }
    }
  }
  const coverageTitle = ch => ch.source_label
    ? `${e(ch.source_label)} · ${e(ch.source)}`
    : `${e(source(ch.source))} · ${e(ch.connector)}`;
  const coverageConnector = ch => ch.source_label ? `<p>连接器 ${e(ch.connector)}</p>` : "";
  async function coverage(scope) {
    if (!scope && !data) {
      modal("来源覆盖",loading("请先读取事项清单。"),button("reload","重试","tonal"));
      return;
    }
    const key=modal("来源覆盖",loading(scope?"正在核对该项目的可读来源…":"正在核对连接、记录和整理进度…"));
    let cov,batches;
    try {
      if (scope) cov=await api("/coverage",{project:scope});
      else [cov,batches]=await Promise.all([api("/coverage"),api("/batches?limit=6")]);
    } catch(err) {
      if (key===dialogRun) modal("来源覆盖",`<p class="td-warning">${e(err.message)}</p>`);
      return;
    }
    if (key!==dialogRun) return;
    const stat=(name,value)=>`<div><strong>${fmt(value)}</strong><span>${name}</span></div>`;
    const channels=cov.channels;
    const hasCalendar=channels.some(ch=>ch.source?.startsWith("calendar.") && ch.available>0);
    if (scope) {
      const readable=channels.reduce((n,ch)=>n+(ch.available||0),0);
      const sourceCount=new Set(channels.filter(ch=>ch.available>0).map(ch=>ch.source).filter(Boolean)).size;
      const days=new Set(channels.flatMap(ch=>ch.days_utc||[])).size;
      modal("来源覆盖",`<p>${e(scope)} · ${date(cov.since_ms)} 至 ${date(cov.as_of_ms)} · 仅统计明确归入此项目的可读记录。天数按 UTC 日期去重。</p>
        <p class="td-meta">${hasCalendar?"":"过去 30 天未读到该项目已开始的日历记录，可检查权限、同步状态或项目归属。"}这里不统计未来的安排，接下来 24 小时的记录请看简报。</p>
        <div class="td-stats">${stat("可读记录",readable)}
          ${stat("来源",sourceCount)}${stat("有记录日",days)}</div>
        <section class="td-section"><h3>近 30 天的项目记录</h3>
        ${channels.map(ch=>`<details class="td-coverage"><summary>${coverageTitle(ch)}
          <span>${fmt(ch.available)} 可读${ch.days_utc?.length?` · ${fmt(ch.days_utc.length)} 天有记录`:""}</span></summary>
          ${coverageConnector(ch)}
          <p>最早可读 ${date(ch.first_ms,true)} · 最近可读 ${date(ch.latest_ms,true)}</p>
          </details>`).join("")||"<p>该项目在这段时间内没有可读记录，可查看全库来源或检查项目归属。</p>"}</section>`,
        button("coverage-all","查看全库来源","outlined")+button("close","返回","tonal"));
      return;
    }
    const withheld=cov.channels.reduce((n,ch)=>n+ch.withheld,0);
    const held=Object.values(data.excluded).reduce((a,b)=>a+b,0);
    modal("来源覆盖 · 全库",`<p>${date(cov.since_ms)} 至 ${date(cov.as_of_ms)} · 记录数不代表事项数。没有观测记录的日期可能未同步，也可能没有活动。</p>
      <p class="td-meta">${hasCalendar?"":"过去 30 天未读到已开始的日历记录，可检查权限和同步状态。"}这里不统计未来的安排，接下来 24 小时的记录请看简报。</p>
      <div class="td-stats">${stat("可读记录",cov.channels.reduce((n,ch)=>n+ch.available,0))}
        ${stat("权限受限",withheld)}${stat("正文不可读",data.gaps)}</div>
      ${sourceChecks(cov.capture_windows)}
      <div class="td-section"><h3>原始归档与索引</h3>
        <p>核对近 30 天的归档、索引和实际读取结果，查找已归档但未入库或已变更的记录。</p>
        <p class="td-meta">只在本机读取，可能需要几十秒。不会改写或恢复数据。</p>
        ${button("audit","核对原始记录","outlined")}</div>
      <div class="td-section"><h3>整理进度</h3><p>从 ${date(data.since_ms,true)} 起，已处理 ${fmt(data.processed)} 条次，
      ${data.more?"尚未读完":"已读到上次更新位置"}。有 ${fmt(data.triage.needs_long_review)} 条长记录需要进一步阅读，
      ${fmt(held)} 组孤立信号未列为事项。</p>
      <p class="td-meta">首轮为本机规则提取。可以在已授权的 Agent 中用 raw_context 查看遗漏和后续变化，用 propose_todos 逐条提交有原文依据的建议，待你核实。</p>
      <details><summary>最近整理批次 · 共 ${batches.total} 批</summary>
        ${batches.items.map(b=>`<p>${date(b.at,true)} · ${fmt(b.count)} 条 · 撤回 ${fmt(b.withdrawn)}
          <br>${e(Object.entries(b.channels).map(([k,v])=>source(k)+" "+fmt(v)).join(" · "))}</p>`).join("")}</details></div>
      <section class="td-section"><h3>近 30 天的记录</h3>
      ${cov.channels.map(ch=>`<details class="td-coverage"><summary>${coverageTitle(ch)}
        <span>${fmt(ch.available)} 可读 · ${fmt(ch.withheld)} 受限</span></summary>
        ${coverageConnector(ch)}
        <p>最早可读 ${date(ch.first_ms,true)} · 最近可读 ${date(ch.latest_ms,true)} · 最近观测 ${date(ch.latest_observed_ms,true)}</p>
        <p>未观测到记录的日期（UTC） ${ch.unobserved_days_utc.map(day=>new Date(day*86400000).toISOString().slice(5,10)).join("、")||"无"}</p>
        </details>`).join("")||"<p>范围内没有观测到记录，覆盖情况未知。</p>"}</section>
      <section class="td-section"><h3>采集器</h3>${cov.collectors.map(c=>`<div class="td-coverage">
        <strong>${e(c.collector)} · ${e(c.status)}</strong><p>状态更新 ${date(c.updated_at,true)} · 检查点 ${date(c.checkpoint_ms,true)}</p></div>`).join("")||
        "<p>没有可用的采集器状态。</p>"}</section>`,button("restart","从头核对，保留纠正","outlined")+button("close","返回","tonal"));
  }

  function save(c,op) {
    const form=$("#td-fields");
    if (!form.reportValidity()) return;
    const edits={};
    for (const [key,val] of new FormData(form)) {
      if ((c[key]||"")!==val.trim()) edits[key]=val.trim();
    }
    if (op==="edit"&&!Object.keys(edits).length) { dismiss(); return; }
    return change(op,{edits},c);
  }
  async function auditSources() {
    const back=button("coverage","返回来源覆盖","outlined",'data-from="all"');
    const key=modal("核对原始记录",loading("正在对照近 30 天归档、索引和原文…"));
    const a=await api("/sources/audit",{});
    if (key!==dialogRun) return;
    $(".td-dfoot").innerHTML=back;
    if (a.status==="unavailable" || a.status==="retry") {
      $(".td-dbody").innerHTML=loading(a.status==="retry"?
        "核对时归档或可见范围发生变化，结果已作废。请稍后重试。":
        "无法完成核对。请检查本机归档、权限和索引状态。");
      return;
    }
    const captions={archive_without_index_row:"归档有记录，索引缺失",readable_without_archive:"可读记录没有对应归档",
      unlogged_deletions:"本机标记删除，归档缺少删除记录",
      readable_tombstones:"撤回后仍可读",readable_after_restriction:"收紧权限后仍可读",
      body_disagreement:"正文不同",time_disagreement:"记录时间不同",missing_from_stream:"索引可读但读取结果缺少",
      unexpected_in_stream:"读取结果多出",duplicate_refs:"重复引用",unavailable_bodies:"无法读取正文"};
    const gaps=Object.entries(a.issues).filter(([,v])=>v);
    const split=Object.entries(a.archive_gaps_by_source||{}).map(([k,v])=>e(k==="other"?"其他":source(k))+" "+fmt(v)).join(" · ");
    const status=a.status==="consistent"?"本次对账一致":"发现需要核对的记录";
    $(".td-dbody").innerHTML=`<p class="td-meta">${date(a.since_ms,true)} 至 ${date(a.until_ms,true)} · 按当前权限</p>
      <h3>${status}</h3>
      ${gaps.map(([k,v])=>`<p class="td-warning">${e(captions[k]||"其他差异")} · ${fmt(v)}
        ${k==="archive_without_index_row"&&split?`<br>${split}`:""}</p>`).join("")}
      ${a.issues.unlogged_deletions?'<p class="td-warning">请保留原数据库。单独从这份归档重建可能让已删除的内容重新可读。本次核对未修复数据。</p>':""}
      <p>索引中有 ${fmt(a.eligible_index_rows)} 条可读记录，实际读取 ${fmt(a.stream_refs)} 个不同的引用。未入索引的记录不会进入事项清单。</p>
      <p>项目归属尚未确认 ${fmt(a.unconfirmed_project)} 条。缺少会话标识的对话记录 ${fmt(a.chat_without_session)} 条。</p>
      <div class="td-section"><h3>如何理解这些数字</h3>
      <p>归档有 ${fmt(a.archived_ids)} 个记录编号，包含权限受限的来源。旧编号中，同一来源正文相同的有 ${fmt(a.other_id_same_body)} 个，正文不同的有 ${fmt(a.other_id_different_body)} 个。</p>
      <p>缺失数量不代表遗漏的事项数。对账仅覆盖本机已有资料，无法发现从未采集的对话。原始记录和事项均未改动。</p></div>`;
  }
  const decisions={
    done:["标记完成","移出待处理清单。可从「全部」重新打开。","确认完成"],
    approve:["验收这份结果","确认已经核对产物，并将这件事标记为完成。","确认验收"],
    take:["接手这件事","接手后停止跟踪回执。已发送的请求可能继续执行。","确认接手"],
    cancel:["取消这件事","保留历史和依据。已发出的请求可能继续执行，迟到的回执不会重新开启事项。","确认取消"],
    ignore:["忽略这件事","更新记录时不再提示，可以从全部事项重新打开。","确认忽略"],
    reject:["退回这份结果","保留本次产物，你可以修改要求后再决定是否派发。","退回修改"],
    repair:["重新核实","将移除原来的纠正，只保留还能核实的依据。请重新核实安排。","继续核对"]
  };
  function confirmDecision(op,c) {
    const approval=op==="done" && c.attempts?.filter(a=>!a.superseded).at(-1)?.status==="review";
    const [label,hint,ok]=decisions[approval?"approve":op];
    const context=[c.project,op==="done" && due(c)].filter(Boolean);
    modal(label,`${context.length?`<p class="td-meta">${e(context.join(" · "))}</p>`:""}<h3>${e(title(c))}</h3><p>${hint}</p>`,
      footer("decide",ok,`data-op="${op}"`,op==="cancel"?"danger":"filled"));
    // A background detail refresh may update a list entry in place.
    modalTask={...c};
  }
  async function act(btn,ev) {
    const d=btn.dataset, c=modalTask||current;
    const op=d.td;
    switch(op) {
      case "tools": toggleTools($("#td-tools-panel").hidden); break;
      case "scope": case "filters": {
        const panel=$("#td-selects"), toggle=$('.td-query [data-td="filters"]');
        panel.hidden=!panel.hidden;
        toggle.setAttribute("aria-expanded",String(!panel.hidden));
        showScope();
        if (btn!==toggle) toggle.focus();
        break;
      }
      case "finish": {
        const item=data.items.find(row=>row.id===d.id);
        if (canFinish(item)) confirmDecision("done",item);
        break;
      }
      case "mode":
        mode=d.mode; filter=""; filters(); paintList({reset:true});
        if (ev.detail===0) $('#td-modes [aria-pressed="true"]')?.focus();
        break;
      case "pick":
        selected=d.id;
        root.classList.add("td-picked");
        paintList();
        if (ev.detail===0) $("#td-work").focus({preventScroll:true});
        break;
      case "reset":
        mode="all"; project=kind=filter=query="";
        filters(); paintList({reset:true}); $("#td-search")?.focus(); break;
      case "conflict":
        mode="all"; project=kind=filter=query=""; selected=d.id;
        filters(); paintList(); $("#td-work")?.focus({preventScroll:true}); break;
      case "back":
        root.classList.remove("td-picked");
        $('.td-row[aria-current="true"]')?.focus();
        break;
      case "next": {
        const index=pageSize;
        pageSize+=60; paintList({pick:false});
        root.querySelectorAll(".td-row")[index]?.focus();
        break;
      }
      case "close": dismiss(); break;
      case "reload": dismiss(); await reload({keep:true}); break;
      case "sync": await scan(); break;
      case "restart":
        modal("重新核对清单","<p>将从头整理近 30 天的记录，保留手动纠正。核对可能需要几分钟。</p>",
          footer("confirm-restart","开始核对"));
        break;
      case "confirm-restart": dismiss(); await scan(true); break;
      case "brief": void showBrief(d.from==="brief"?briefProject:project,briefItems[d.return]).catch(alertError); break;
      case "reviews": await showReviews(); break;
      case "review-pick": await openReview(Number(d.i)); break;
      case "brief-read": void briefRead(Number(d.i),Number(d.offset||0)).catch(alertError); break;
      case "coverage":
        briefItems=[];
        await coverage(d.from==="brief"?briefProject:d.from==="all"?"":project);
        break;
      case "coverage-all": await coverage(""); break;
      case "compare": void compareSource(d.collector,Number(d.days)); break;
      case "audit": await auditSources(); break;
      case "lookup": await findOriginal(query); break;
      case "lookup-leads": await findOriginal($("#td-lead-query").value); break;
      case "lookup-run": await findOriginal($("#td-source-query").value,$("#td-source-mine").checked); break;
      case "lookup-back": await findOriginal(lookup.term,lookup.mine,lookup.history); break;
      case "lookup-next": await findOriginal(lookup.term,lookup.mine,[...lookup.history,lookup.cursor]); break;
      case "lookup-prev": await findOriginal(lookup.term,lookup.mine,lookup.history.slice(0,-1)); break;
      case "lookup-read": case "lookup-around":
        await inspect(lookup.items[Number(d.i)],op==="lookup-around"); break;
      case "lookup-task": await showSourceTask(d.id,"all"); break;
      case "lookup-pick": pickSource(Number(d.i)); break;
      case "lookup-flag": {
        const pin=lookup.items[Number(d.i)].pin, quote=$("#td-quote").value.trim();
        const run=epoch;
        const result=await api("/sources/flag",{pin,quote});
        if (run!==epoch || STATE.tab!=="todos") return;
        await showSourceTask(result.id,"verify"); break;
      }
      case "leads": await reviewLeads(d.group||"",Number(d.offset||0)); break;
      case "lead-clear": await reviewLeads("",0,{query:"",kind:"",project:""}); break;
      case "lead-search": await reviewLeads("",0,{query:$("#td-lead-query").value.trim(),
        project:$("#td-lead-project").value,kind:$("#td-lead-kind").value}); break;
      case "lead-raw": case "lead-reply":
        await inspect({lead:leads.items[Number(d.i)].key,answer:op==="lead-reply",offset:leads.offset,group:leads.group}); break;
      case "lead-pick": chooseLead(Number(d.i)); break;
      case "lead-add": await flagLead(Number(d.i)); break;
      case "evidence": case "exchange": await inspect(c.evidence[Number(d.i)],op==="exchange"); break;
      case "related": await inspect(c.evidence[Number(d.i)].related[Number(d.j)]); break;
      case "edit": case "confirm-fields": editor(c,op==="confirm-fields"); break;
      case "save": await save(c,d.op); break;
      case "manage": manage(c); break;
      case "merge": case "split": selectParts(c,op==="split"); break;
      case "save-merge": {
        const other=data.items.find(x=>x.id===$("[name=part]:checked")?.value);
        if (!other) throw new Error("请先选择另一项。");
        await change("merge",{other:other.id,other_version:other.version}); break;
      }
      case "save-split": {
        const slots=Array.from(root.querySelectorAll("[name=part]:checked"),x=>x.value);
        if (!slots.length || slots.length>=c.evidence.length) throw new Error("请至少选择一条，并保留一条在原事项里。");
        await change("split",{slots}); break;
      }
      case "wait":
        modal("改为等待",`<label class="td-form">发生什么之后再继续？
          <input name="trigger" maxlength="180" required value="${e(c.trigger)}"></label>`,footer("save-wait","改为等待")); break;
      case "save-wait": {
        const trigger=$("dialog [name=trigger]").value.trim();
        if (!trigger) throw new Error("请填写等待条件。");
        await change("wait",{edits:{trigger}}); break;
      }
      case "reopen": await change(op); break;
      case "take": case "done": case "reject": case "cancel": case "ignore": case "repair": {
        if (op==="take" && !c.busy) { await change(op); break; }
        confirmDecision(op,c);
        break;
      }
      case "decide": await change(d.op); break;
      case "choose": choose(c); break;
      case "more-targets": await moreTargets(btn); break;
      case "resume": await resume(c,d.handle); break;
      case "send": await send(ev); break;
      case "reconcile": await reconcile(c,d.run,false); break;
      case "settle":
        modal("停止跟踪这次派发","<p>请在宿主中核实原会话已停止。结束跟踪后需要重新核实事项，此操作不会取消仍在运行的请求。</p>",
          footer("checked","我已核实，会话已停止",`data-run="${e(d.run)}"`)); break;
      case "checked": await reconcile(c,d.run,true); break;
    }
  }
  // These reads open a dialog before their first await and check its generation
  // before rendering. A dismissed read must never lock the next interaction.
  const dialogReads=new Set([
    "coverage","coverage-all","leads","lead-clear","lead-search","audit","lookup",
    "lookup-run","lookup-back","lookup-next","lookup-prev","lookup-leads","lookup-read",
    "lookup-around","lead-raw","lead-reply","evidence","exchange","related","reviews",
    "resume","more-targets"
  ]);
  root.addEventListener("click",async ev=>{
    const btn=ev.target.closest("[data-td]");
    if (btn?.dataset.td!=="tools" && $("#td-tools-panel")?.hidden===false) toggleTools(false);
    if (!btn || btn.disabled || btn.dataset.td==="more-raw") return;
    if (scanning && btn.dataset.td==="pause-scan") {
      pauseScan=true; btn.disabled=true;
      $("#td-scan span").textContent="完成当前这一批后暂停…";
      return;
    }
    if (busy || scanning) return;
    if (btn.dataset.td==="close") { dismiss(); return; }
    if (dialogReads.has(btn.dataset.td)) {
      const more=btn.dataset.td==="more-targets";
      if (more) btn.disabled=true;
      const form=$("dialog .td-dbody");
      const canRetry=["lookup-run","lookup-next","lookup-prev","lead-search","lead-clear"].includes(btn.dataset.td);
      const retry=canRetry && form ? {body:form, footer:$("dialog .td-dfoot"), title:$("#td-dialog-title").textContent, leads,lookup}:null;
      const request=act(btn,ev), key=dialogRun;
      try { await request; }
      catch(err) {
        if (key===dialogRun && STATE.tab==="todos") {
          if (retry) {
            lookup=retry.lookup; leads=retry.leads;
            $("#td-dialog-title").textContent=retry.title;
            $(".td-dbody")?.replaceWith(retry.body);
            $(".td-dfoot")?.replaceWith(retry.footer);
            btn.focus();
          } else if (!more) $(".td-dbody")?.replaceChildren();
          alertError(err);
        }
      } finally { if (more) btn.disabled=false; }
      return;
    }
    const owner=lifecycle;
    busy=true;
    try { await act(btn,ev); }
    catch(err) { if (owner===lifecycle && STATE.tab==="todos") alertError(err); }
    finally { if (owner===lifecycle) busy=false; }
  });
  root.addEventListener("keydown",ev=>{
    if (ev.key==="Escape" && $("#td-tools-panel")?.hidden===false) {
      ev.preventDefault();
      toggleTools(false);
      return;
    }
    if (ev.key==="Escape" && ev.target.closest("#td-selects")) {
      ev.preventDefault();
      const toggle=$('.td-query [data-td="filters"]');
      toggle.click(); toggle.focus();
      return;
    }
    if (ev.target.id==="td-source-query" && ev.key==="Enter" && !ev.isComposing) {
      ev.preventDefault(); $("[data-td=lookup-run]")?.click();
    }
    if (ev.target.id==="td-lead-query" && ev.key==="Enter" && !ev.isComposing) {
      ev.preventDefault(); $("[data-td=lead-search]")?.click();
    }
  });
  root.addEventListener("input",ev=>{
    if (ev.target.id!=="td-search") return;
    if (busy || scanning) { ev.target.value=query; return; }
    query=ev.target.value.trim(); paintList({reset:true,preserveDetail:true});
  });
  root.addEventListener("change",ev=>{
    const key=ev.target.dataset.filter, value=ev.target.value;
    if ((busy||scanning) && key) { ev.target.value=({project,kind,status:filter})[key]||""; return; }
    if (key==="project") project=value;
    else if (key==="kind") kind=value;
    else if (key==="status") { filter=value; if (value) mode="all"; }
    else return;
    paintList({reset:true});
  });
  window.openCaptureHealth=()=>switchTab("capture-health");
  window.mountCaptureHealth=()=>showCaptureHealth({
    checks: windows=>sourceChecks(windows,"ch-provider"),
    result: captureResult,
    providers: chatProviders,
    compare: (body,signal)=>api("/sources/compare",body,signal)
  });
  window.readDayPlan=async (scope,signal)=>{
    const [summary, inventory]=await Promise.allSettled([
      api("/brief",scope?{project:scope}:undefined,signal), api("/day",scope?{project:scope}:undefined,signal)
    ]);
    const brief=summary.value, tasks=inventory.value;
    const rows=[];
    if (Array.isArray(brief?.items) && !brief.paused) {
      for (const item of brief.items) {
        if (!item?.id || !item.stamp || !item.title) continue;
        if (!["meeting","tentative","tentative_day","all_day","due"].includes(item.type)) continue;
        const overlap=overlapLabel(item,brief.items);
        rows.push({group:"agenda",item,title:item.title,
          label:[briefLabels[item.type],briefTime(item),overlap].filter(Boolean).join(" · ")});
      }
      const midnight=new Date();
      midnight.setHours(0,0,0,0);
      const yesterday=new Date(midnight);
      yesterday.setDate(yesterday.getDate()-1);
      const sources=Array.isArray(brief.browser_context)?brief.browser_context:[];
      for (const page of sources) {
        if (!page?.evidence_id || !page.stamp || !page.title || !Number.isFinite(page.last_seen_ms) ||
            page.last_seen_ms<=0 || page.last_seen_ms>Date.now()) continue;
        const earlier=page.last_seen_ms<midnight.getTime();
        const when=page.last_seen_ms<yesterday.getTime()?date(page.last_seen_ms):earlier?"昨天":"今天";
        rows.push({group:earlier?"review":"reading",label:when+" · "+(page.visit_count>1?"多次访问":"网页"),
          title:page.title,item:{id:page.evidence_id,stamp:page.stamp,type:"reading",
            title:page.title,at:new Date(page.last_seen_ms).toISOString()}});
      }
    }
    if (Array.isArray(tasks?.items) && !tasks.paused && tasks.as_of_ms) {
      const open=tasks.items.filter(c=>canFinish(c) && (!scope || c.project===scope));
      open.sort((a,b)=>(a.due_ms||Infinity)-(b.due_ms||Infinity) || b.last_ms-a.last_ms);
      for (const c of open.slice(0,5)) rows.push({
        group:"task", id:c.id, title:title(c), label:[due(c) || "待办",c.project].filter(Boolean).join(" · ")
      });
    }
    return {rows,brief:{available:Array.isArray(brief?.items),
      paused:brief?.paused,truncated:brief?.truncated},
      tasks:{available:Array.isArray(tasks?.items),paused:tasks?.paused,as_of_ms:tasks?.as_of_ms,more:tasks?.more,gaps:tasks?.gaps}};
  };
  window.openDayEntry=(row,scope)=>{
    if (scope!==(STATE.project||"")) return;
    switchTab("todos");
    if (STATE.tab!=="todos") return;
    project=scope;
    if (row?.group==="task") {
      selected=row.id;
      root.classList.add("td-picked");
    } else if (row?.item) {
      briefItems=[row.item]; briefProject=scope;
      void briefRead(0).catch(alertError);
    } else if (row?.group==="brief") void showBrief(scope).catch(alertError);
  };
  window.openWorkInventory=()=>{
    if (!$(".td-bar")) layout();
    if (!scanning && (!busy || !data) && !$("dialog")?.open) reload({keep:!!data}).catch(alertError);
  };
  window.closeWorkInventory=()=>{
    ++epoch; ++focus; ++lifecycle;
    clearTimeout(poll); dismiss();
    busy=false; scanning=false; pauseScan=false;
    data=null; current=null; selected=null; leads=null;
    query=project=kind=filter=""; mode="open";
    root.classList.remove("td-picked");
    root.replaceChildren();
  };
})();
