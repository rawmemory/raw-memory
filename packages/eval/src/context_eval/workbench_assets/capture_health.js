// On-demand only. The owner can compare one source without opening the task board.
function captureHealthContent(data, checks, labels, providers, actions=false) {
  const fmt = n => Number(n).toLocaleString("zh-CN");
  const time = ms => new Date(ms).toLocaleString("zh-CN", {
    month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false
  });
  const kinds = {
    page_visit:"访问", page_read:"网页正文", reading_progress:"阅读进度", feed_view:"信息流",
    search_query:"搜索", bookmark:"书签", visible_message:"可见消息", notification_message:"通知",
    transcript_segment:"转写", window_focus:"前台记录", calendar_event:"日程", reminder:"提醒",
    task:"任务", note:"笔记", commit:"提交", issue:"工单", pull_request:"合并请求",
    workflow_run:"工作流", release:"发布", chat_turn:"对话", copy:"复制", email:"邮件",
    document:"文档", message:"消息", meeting_record:"会议", cloud_doc:"云文档", wiki_node:"知识库",
    star:"收藏", agent_memory_quote:"记忆引用", link_follow:"链接跳转", excerpt:"摘录",
    feed_reaction:"互动", moment_post:"动态", article_read:"文章", other:"其他"
  };
  const name = row => [labels.get(row.source) || (row.source==="other"?"未识别来源":row.source), providers[row.provider] || (row.provider ? webLabel(row.provider) : kinds[row.kind])]
    .filter(Boolean).map(esc).join(" · ");
  const sum = key => fmt(data.channels.reduce((n,r)=>n+r[key],0));
  const actionable = row => {
    if (["quiet","observed"].includes(row.status)) return false;
    if (!data.recovery) return true;
    if (row.title) return data.recovery.window==="enabled";
    if (row.kind!=="notification_message") return true;
    const state = data.recovery.notifications?.find(s=>s.source===row.source)?.state;
    return !["paused","disabled","no_scope"].includes(state);
  };
  const alerts = data.channels.filter(actionable);
  function warning(row) {
    const t = row.title;
    if (t) {
      const evidence = t.last_good_ms
        ? `最后有标题的记录在 ${time(t.last_good_ms)}。从 ${time(t.first_empty_ms)} 起，连续 ${fmt(t.empty_run)} 条缺少标题。`
        : `样本内 ${fmt(t.empty_run)} 条均未读到标题，无法确定从何时开始。`;
      const next = t.last_trusted === false
        ? `其中 ${fmt(t.denied_in_run)} 条明确报告辅助功能未授权。请检查采集应用的辅助功能权限，切换窗口后再刷新。`
        : "部分应用会隐藏标题。请切换到有标题的窗口，检查辅助功能权限后再刷新。";
      return `<p><strong>窗口标题缺失</strong>${evidence}${next}</p>`;
    }
    if (row.kind==="notification_message" && data.recovery?.notifications?.some(s=>s.source===row.source)) {
      return `<p><strong>${name(row)}</strong>近 48 小时仍有可见消息，未观察到新通知。两路分别统计。</p>`;
    }
    const peer = row.kind==="page_read" ? "网页访问" : row.kind==="visible_message" ? "通知" : "可见消息";
    const next = row.kind==="page_read" ? "检查扩展和站点权限。" : "检查对应采集开关及系统权限。";
    return `<p><strong>${name(row)} 待核对</strong>最后一条在 ${time(row.last_event_ms)}。近 48 小时仍有${peer}，这一路没有新事件。${next}</p>`;
  }
  function channel(row) {
    const peak = Math.max(...row.days,1);
    const bars = row.days.map((n,i)=>{
      const tip = time(data.as_of_ms-(30-i)*86400000)+" 起 24 小时 · "+fmt(n)+" 条";
      return `<i title="${esc(tip)}" style="height:${n?Math.max(13,Math.sqrt(n/peak)*100):7}%"></i>`;
    }).join("");
    const title = row.title;
    const fields = title ? `<span>可读标题 ${fmt(title.present)} / ${fmt(row.count_30d)}${title.invalid_json?` · 格式异常 ${fmt(title.invalid_json)}`:""}</span>` : "";
    const flag = row.status==="observed" ? "" : row.status==="quiet" ? "近 48 小时无事件" : actionable(row) ? "需检查" : "";
    return `<details class="ch-stream">
      <summary><span><b>${name(row)}</b>${flag?`<small class="${row.status==="quiet"?"":"ch-caution"}">${flag}</small>`:""}</span>
        <span class="ch-bars" aria-hidden="true">${bars}</span>
        <span>${fmt(row.count_48h)}</span><span>${fmt(row.count_7d)}</span><span>${fmt(row.count_30d)}</span>
        <span class="ch-last">${time(row.last_event_ms)}</span>
      </summary>
      <div class="ch-detail"><span>最近事件 ${time(row.last_event_ms)}</span><span>这批记录最近写入 ${time(row.last_write_ms)}</span>
        <span>30 天内有记录的时段 ${row.days.filter(Boolean).length} / 30</span>${fields}
      </div>
    </details>`;
  }
  const web = data.web || [];
  const webLabel = id => typeof _providerDisplayName === "function" ? _providerDisplayName(id) : id;
  const bySite = new Map(data.channels.filter(r=>r.kind==="chat_turn" && r.provider).map(r=>[r.provider,r]));
  const webSummary = web.map(w=>{
    const chat = bySite.get(w.provider);
    const last = chat?.last_live_ms ? " · 最近观察到 "+time(chat.last_live_ms) : "";
    return `<p><strong>${esc(webLabel(w.provider))}</strong> · ${fmt(w.visits)} 条访问 · ${fmt(w.turns)} 条结构化消息，其中 ${fmt(chat?.live_turns||0)} 条有实时采集标记${last}</p>`;
  }).join("");
  const webGaps = web.filter(w=>w.visits && !bySite.get(w.provider)?.live_turns).length;
  function intervals() {
    if (!Array.isArray(data.intervals)) return "";
    const rows = data.intervals.map(item=>{
      const peer = item.reason==="peer_only";
      const stream = item.kind==="page_read" ? "网页正文" : "通知";
      const other = item.kind==="page_read" ? "访问" : "可见消息";
      const title = peer ? esc(labels.get(item.source)||item.source)+" · "+stream : "窗口标题";
      const count = peer ? fmt(item.count)+" 条"+other+"，同期未见"+stream : fmt(item.count)+" 条前台记录缺少标题";
      const detail = peer ? "" : [
        item.prior_good_ms ? "前一次有标题 "+time(item.prior_good_ms) : "此前缺少可读样本，起点未知",
        item.first_denied_ms ? "首次报告未授权 "+time(item.first_denied_ms) : ""
      ].filter(Boolean).join(" · ");
      const next = item.resumed_ms ? "再次观察到"+(peer?stream:"标题")+" "+time(item.resumed_ms) : "此后尚未观察到"+(peer?stream:"标题");
      return `<li class="ch-gap"><div><b>${title}</b><span>${count}</span></div>
        <div class="ch-range">${time(item.start_ms)} 至 ${time(item.last_ms)}</div>
        ${detail?`<div class="ch-info">${detail}</div>`:""}
        <div class="ch-next ${item.resumed_ms?"seen":""}">${next}</div></li>`;
    });
    const hint = data.intervals_truncated ? "最近 "+rows.length+" 段" : rows.length ? rows.length+" 段" : "未发现符合条件的时段";
    return `<details class="ch-verify ch-history" ${rows.length && rows.length<=3?"open":""}>
      <summary>近 30 天的异常时段 · ${hint}</summary>
      <p class="ch-note">只看未删除且未过期的记录。时间标出首末样本，不能确定故障起止。连续 10 条空标题，或过去至少 3 天有记录、随后连续至少两个 24 小时仅有同来源对照活动时列出。对照数量不能用来估算漏采条数。</p>
      ${rows.length?`<ol>${rows.join("")}</ol>`:""}
    </details>`;
  }
  function bookmarkDevices(check) {
    if (!check) return "";
    if (check.limit_exceeded) return '<p class="ch-note">有效书签超过 2 万条，本次未完成设备字段核对。</p>';
    const note = check.different ? " · "+fmt(check.different)+" 条设备字段不一致" : "";
    return `<details class="ch-verify" ${check.different || check.unverified ? "open" : ""}>
      <summary>已入库书签 · ${fmt(check.checked)} 条${note}</summary>
      <div class="ch-syncs">两处设备标识相同 ${fmt(check.agree)} 条，存在差异 ${fmt(check.different)} 条，无法核对 ${fmt(check.unverified)} 条。</div>
      <p class="ch-note">这里比较每条有效书签的索引列和事件记录，包含 30 天以前的书签。仅凭字段差异无法判断是否漏采。未读取浏览器的当前书签列表，也未合并设备。</p>
    </details>`;
  }
  const syncs = data.syncs || [];
  function syncDetail(row) {
    const label = esc(labels.get(row.source) || row.source);
    const scan = row.scan || {};
    const facts = [
      row.at_ms && "最近尝试 "+time(row.at_ms),
      row.last_success_at_ms && "最近成功 "+time(row.last_success_at_ms),
      row.first_failure_at_ms && "本轮首次观察到异常 "+time(row.first_failure_at_ms),
      scan.fetched != null && "插件报告已取回 "+fmt(scan.fetched)+(scan.eligible!=null?" / "+fmt(scan.eligible):""),
      scan.limited != null && "内容受限 "+fmt(scan.limited),
      scan.last_complete_ms && "最近完成所选范围 "+time(scan.last_complete_ms),
      scan.first_incomplete_ms && "首次观察到未完成 "+time(scan.first_incomplete_ms)
    ].filter(Boolean).join(" · ");
    const partial = scan.first_incomplete_ms && scan.first_incomplete_ms>(scan.last_complete_ms||0);
    const status = !row.enabled ? "未启用" : partial ? "部分完成" : row.ok==null ? "暂无同步回执" : row.ok ? "上次成功" : "未完成";
    return `<p><strong>${label}</strong> · ${status}${facts?`<br><span class="ch-info">${facts}</span>`:""}</p>`;
  }
  const failures = syncs.filter(r=>r.enabled && (r.ok===false || r.scan?.first_incomplete_ms>(r.scan?.last_complete_ms||0)));
  const seen = new Set(data.channels.map(r=>r.source));
  const missing = Array.from(labels).filter(([source])=>!seen.has(source) && source!=="vault").map(([,label])=>esc(label));
  return `<div class="ch-info">截至 ${time(data.as_of_ms)} · 按事件发生时间统计 · 仅本机可见</div>
    <div class="ch-stats">
      <div>近 48 小时事件<b>${sum("count_48h")}</b></div>
      <div>近 7 天事件<b>${sum("count_7d")}</b></div>
      <div>近 30 天事件<b>${sum("count_30d")}</b></div>
    </div>
    <p class="ch-note">近 48 小时写入 ${fmt(data.writes_48h)} 条，其中 ${fmt(data.older_than_30d)} 条发生在 30 天前，${fmt(data.future)} 条尚未发生。写入可能包含补采。</p>
    ${alerts.length ? `<section class="ch-warnings" aria-label="需要检查">${alerts.map(warning).join("")}</section>` : ""}
    ${captureRecoveryRows(data, labels, time, fmt, actions)}
    ${web.length?`<details class="ch-verify"><summary>网页版 AI 对话${webGaps?" · "+webGaps+" 个站点有访问记录，未见实时采集标记":""}</summary><div class="ch-syncs">${webSummary}</div><p class="ch-note">按近 30 天支持的域名与对话来源分别计数。访问可能只是打开首页。历史导入不代表扩展正在采集，合并记录可能不再保留实时标记。</p></details>`:""}
    ${intervals()}
    ${bookmarkDevices(data.bookmark_devices)}
    ${syncs.length?`<details class="ch-verify" ${failures.length?"open":""}><summary>插件同步记录${failures.length?" · "+failures.length+" 项未完成":""}</summary>
       <div class="ch-syncs">${syncs.map(syncDetail).join("")}</div>
       <p class="ch-note">回执只覆盖已配置的同步范围。后台常驻采集可能没有同步回执。首次异常时间按本机开始记录后观察到的结果计算。</p></details>`:""}
    ${checks ? `<details class="ch-verify"><summary>与原始来源核对</summary>${checks}<div class="ch-result" aria-live="polite"></div></details>` : ""}
    <h3>各渠道采集记录</h3>
    <div class="ch-columns"><span>来源与内容</span><span>近 30 天走势</span><span>48 小时</span><span>7 天</span><span>30 天</span><span>最近事件</span></div>
    ${data.channels.map(channel).join("")||'<p class="ch-note">近 30 天没有找到已发生的记录。</p>'}
    ${missing.length?`<p class="ch-note">近 30 天未观察到事件 · ${missing.join("、")}。请查看是否已启用或有符合条件的活动。</p>`:""}
    <p class="ch-note">每格为连续 24 小时，右端最近。展开可看写入时间。仅统计未删除的索引记录，含权限受限和已过期的记录。不同类型不能互作分母。没有新事件可能是没有活动，判断漏采需要核对原始来源。</p>`;
}

// Sensor reports describe the host. Only the index can show delivery evidence.
function captureRecoveryRows(data, labels, time, fmt, actions) {
  const report = data.recovery;
  if (!report) return "";
  const rows = [];
  const add = (name, state, detail, action, label) => {
    const button = actions && action ? `<button type="button" class="md-btn md-btn--outlined md-btn--compact" data-recovery="${action}">${label}</button>` : "";
    rows.push(`<div class="ch-repair-row"><div><b>${esc(name)}</b> · ${esc(state)}
      <div>${esc(detail)}</div></div>${button}</div>`);
  };
  const off = {
    paused:"隐私暂停中", disabled:"采集已关闭", unavailable:"设置不可读"
  };
  const focus = data.channels.find(r=>r.source==="window" && r.kind==="window_focus");
  const t = focus?.title;
  const last = t?.last_good_ms ? "最近有标题 "+time(t.last_good_ms)+"。" : "近 30 天未观察到有效标题。";
  if (report.window!=="enabled") {
    add("窗口标题", off[report.window] || "状态未知",last);
  } else if (t?.empty_run && t.latest_permission===false && t.last_trust_ms>=(t.last_good_ms||0)) {
    const denial = t.denied_since_ms && t.denied_since_ms!==t.last_trust_ms
      ? "本轮首次明确报告未授权 "+time(t.denied_since_ms)+"，最近一次 "+time(t.last_trust_ms)+"。"
      : time(t.last_trust_ms)+" 报告辅助功能未授权。";
    add("窗口标题","最近一次权限检查未通过",
      `${denial}${last}授权后切换两个有标题的窗口，再刷新。`,
      "accessibility","检查辅助功能");
  } else {
    const failed = t?.last_failure;
    const reason = {window_unavailable:"未找到当前窗口", title_unavailable:"标题读取失败",
      pending:"窗口信息仍在读取",empty:"应用没有提供标题",access_revoked:"辅助功能权限已撤销"};
    const state = t?.empty_run ? reason[failed] || "最近记录缺少标题" : t?.last_good_ms ? "已有标题记录" : "等待样本";
    add("窗口标题",state,last+(t?.empty_run?"部分应用会隐藏标题，请切换窗口后复查。":""));
  }

  const states = {...off, starting:"启动中", no_scope:"未选择接收范围", stale:"助手状态过期",
    detached:"监听未连接", unverified:"订阅状态待验证", accessibility_denied:"助手未获得辅助功能权限",
    registration_failed:"系统订阅失败", center_unavailable:"通知中心不可用", attached:"系统订阅已连接"};
  for (const sensor of report.notifications || []) {
    const event = data.channels.find(r=>r.source===sensor.source && r.kind==="notification_message");
    const label = labels.get(sensor.source)||sensor.source;
    const when = sensor.since_ms ? "从 "+time(sensor.since_ms)+" 起报告异常。" :
      sensor.heartbeat_ms ? "助手上次报告 "+time(sensor.heartbeat_ms)+"。" : "";
    const stamp = event ? "最近入库通知的事件时间 "+time(event.last_event_ms)+"。" : "近 30 天无通知事件。";
    const hints = {
      accessibility_denied:"请按系统列出的应用或独立助手核对权限。",
      no_scope:"检查插件的会话选择，维持原有隐私范围。",
      attached:"请等下一条符合范围的通知到达，再核对入库时间。",
      registration_failed:"助手会自动重试，请稍后刷新。",
      center_unavailable:"等待系统通知中心恢复后复查。",
      unverified:"当前助手没有提供可核验的成功订阅数。",
      stale:"请检查对应采集助手是否运行。"
    };
    const needs = sensor.state==="accessibility_denied";
    add(label+" · 通知",states[sensor.state]||"待核对",when+stamp+(hints[sensor.state]||""),
        needs?"accessibility":null,"检查辅助功能");
  }

  const web = data.web || [];
  const live = data.channels.reduce((n,r)=>n+(r.live_turns||0),0);
  const summary = `近 30 天有 ${fmt(web.reduce((n,w)=>n+w.visits,0))} 条站点访问，${fmt(live)} 条消息带有扩展实时采集标记。`;
  if (report.web==="approved") {
    add("网页 AI","工作台已授权",summary+"请在扩展中核对站点和接收地址，用新对话验证。","pair","查看配对");
  } else if (report.web==="unpaired") {
    add("网页 AI","尚未批准扩展",summary+"请在扩展中复制 ID，配对后选择允许采集的站点。","pair","配对扩展");
  } else {
    add("网页 AI",off[report.web]||"待核对",summary+"请检查隐私暂停、AI 对话开关和本机配置。");
  }
  return `<section class="ch-repair" aria-label="采集状态与恢复">${rows.join("")}</section>`;
}


let captureOrigin;
let cancelHealthCheck;

function rememberCaptureOrigin() {
  const source = document.getElementById("tab-" + STATE.tab);
  captureOrigin = { tab: STATE.tab, scroll: source?.scrollTop || 0, focus: document.activeElement };
}

function unmountCaptureHealth() {
  cancelHealthCheck?.();
  cancelHealthCheck = null;
  captureOrigin = null;
  document.getElementById("tab-capture-health")?.replaceChildren();
}

function showCaptureHealth(tools) {
  const host = document.getElementById("tab-capture-health");
  if (!host || host.firstElementChild) return;
  const page = document.createElement("div");
  page.className = "ch-health";
  const backLabel = captureOrigin && captureOrigin.tab !== "warehouse" ? "返回" : "返回数据源";
  page.innerHTML = `<header><h2 id="ch-heading" tabindex="-1">采集健康</h2>
    <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch="refresh">刷新</button>
    <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch="close">${backLabel}</button></header>
    <div class="ch-body"></div>`;
  const body = page.querySelector(".ch-body");
  const refresh = page.querySelector('[data-ch="refresh"]');
  let job;
  cancelHealthCheck = () => job?.abort();
  const dismiss = () => {
    const origin = captureOrigin;
    switchTab(origin?.tab || "warehouse");
    const source = document.getElementById("tab-" + STATE.tab);
    if (source) source.scrollTop = origin?.scroll || 0;
    const focus = origin?.focus?.isConnected && origin.focus !== document.body ? origin.focus
      : source?.querySelector('[data-wh-action="capture-health"]');
    focus?.focus({preventScroll:true});
  };
  page.querySelector('[data-ch="close"]').onclick = dismiss;
  page.addEventListener("keydown",event=>{
    if (event.key!=="Escape" || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    dismiss();
  });
  async function load() {
    if (refresh.disabled) return;
    job = new AbortController();
    refresh.disabled = true;
    body.innerHTML = '<p class="ch-note" role="status">正在本机核对近 30 天的记录…</p>';
    try {
      const data = await fetchJsonChecked("/api/todos/sources/health", {
        cache:"no-store", signal:job.signal, maxRetries:0, headers:{"X-Raw-Memory-Workbench":"todos"}
      });
      if (job.signal.aborted) return;
      const labels = new Map((STATE.warehouse?.sources||[]).map(s=>[s.source,_whSourceLabel(s)]));
      body.innerHTML = captureHealthContent(data, tools.checks(data.capture_windows), labels, tools.providers, true);
      body.scrollTop = 0;
      document.dispatchEvent(new Event("capture-health-refreshed"));
    } catch (err) {
      if (!job.signal.aborted) body.innerHTML = '<p role="alert">暂时无法核对，请稍后刷新。当前采集状况未知。</p>';
    } finally {
      refresh.disabled = false;
    }
  }
  body.addEventListener("click", async event=>{
    const repair = event.target.closest("[data-recovery]")?.dataset.recovery;
    if (repair==="pair" || repair==="accessibility") {
      if (repair==="pair") {
        switchTab("channels","ai_chat");
        if (STATE.tab==="channels" && STATE.selectedChannel==="ai_chat") openAiPairingPanel();
      } else if (hasNativeActionBridge()) {
        try {
          const opened = await openNativeSystemSettings("accessibility");
          if (!opened?.ok) throw new Error();
        } catch (_) {
          openPermissionPrimer("accessibility");
        }
      } else {
        showToast("在系统设置 → 隐私与安全性 → 辅助功能中，检查实际运行的应用或助手。");
      }
      return;
    }
    const button = event.target.closest('[data-td="compare"]');
    if (!button || refresh.disabled) return;
    const request = {collector:button.dataset.collector};
    if (request.collector==="ai_chat") request.provider = body.querySelector("#ch-provider").value;
    const result = body.querySelector(".ch-result");
    const controls = body.querySelectorAll("button,select");
    controls.forEach(el=>el.disabled=true);
    refresh.disabled = true;
    job = new AbortController();
    result.textContent = "正在核对，离开此页可停止。";
    const label = request.provider ? tools.providers[request.provider] : button.textContent;
    try {
      const data = await tools.compare(request,job.signal);
      result.innerHTML = `<h3>${esc(label)}</h3>`+tools.result(request.collector,Number(button.dataset.days),data);
    } catch (err) {
      if (!job.signal.aborted) result.textContent = "未完成核对，匹配情况未知。请稍后重试。";
    } finally {
      controls.forEach(el=>el.disabled=false);
      refresh.disabled = false;
    }
  });
  refresh.onclick = load;
  host.append(page);
  page.querySelector("#ch-heading").focus({preventScroll:true});
  load();
}
