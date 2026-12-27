// On-demand only. The owner can compare one source without opening the task board.
function captureHealthContent(data, checks, labels, providers) {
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
  const alerts = data.channels.filter(r=>!["quiet","observed"].includes(r.status));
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
    const flag = row.status==="observed" ? "" : row.status==="quiet" ? "近 48 小时无事件" : "需检查";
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
  const webSummary = web.map(w=>`<p><strong>${esc(webLabel(w.provider))}</strong> · ${fmt(w.visits)} 条访问 · ${fmt(w.turns)} 条结构化对话消息</p>`).join("");
  const webGaps = web.filter(w=>w.visits && !w.turns).length;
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
    const status = !row.enabled ? "未启用" : row.ok==null ? "暂无同步回执" : row.ok ? "上次成功" : "未完成";
    return `<p><strong>${label}</strong> · ${status}${facts?`<br><span class="ch-info">${facts}</span>`:""}</p>`;
  }
  const failures = syncs.filter(r=>r.enabled && r.ok===false);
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
    ${web.length?`<details class="ch-verify"><summary>网页版 AI 对话${webGaps?" · "+webGaps+" 个站点有访问记录，未见结构化消息":""}</summary><div class="ch-syncs">${webSummary}</div><p class="ch-note">按近 30 天支持的域名与对话来源分别计数。访问可能只是打开首页。若确实聊过，请检查浏览器扩展、站点授权和对话采集设置。</p></details>`:""}
    ${syncs.length?`<details class="ch-verify" ${failures.length?"open":""}><summary>插件同步记录${failures.length?" · "+failures.length+" 项未完成":""}</summary>
       <div class="ch-syncs">${syncs.map(syncDetail).join("")}</div>
       <p class="ch-note">回执只覆盖已配置的同步范围。后台常驻采集可能没有同步回执。首次异常时间按本机开始记录后观察到的结果计算。</p></details>`:""}
    ${checks ? `<details class="ch-verify"><summary>与原始来源核对</summary>${checks}<div class="ch-result" aria-live="polite"></div></details>` : ""}
    <div class="ch-columns"><span>来源与内容</span><span>近 30 天走势</span><span>48 小时</span><span>7 天</span><span>30 天</span><span>最近事件</span></div>
    ${data.channels.map(channel).join("")||'<p class="ch-note">近 30 天没有找到已发生的记录。</p>'}
    ${missing.length?`<p class="ch-note">近 30 天未观察到事件 · ${missing.join("、")}。请查看是否已启用或有符合条件的活动。</p>`:""}
    <p class="ch-note">每格为连续 24 小时，右端最近。展开可看写入时间。仅统计未删除的索引记录，含权限受限和已过期的记录。不同类型不能互作分母。没有新事件可能是没有活动，判断漏采需要核对原始来源。</p>`;
}

function showCaptureHealth(tools) {
  if (document.querySelector("dialog.ch-health")) return;
  const dialog = document.createElement("dialog");
  dialog.className = "ch-health";
  dialog.setAttribute("aria-labelledby","ch-heading");
  dialog.innerHTML = `<header><h2 id="ch-heading">采集健康</h2>
    <button type="button" class="md-btn md-btn--outlined md-btn--compact" data-ch="refresh">刷新</button>
    <button type="button" class="md-btn md-btn--tonal md-btn--compact" data-ch="close">关闭</button></header>
    <div class="ch-body"></div>`;
  const body = dialog.querySelector(".ch-body");
  const refresh = dialog.querySelector('[data-ch="refresh"]');
  let job;
  const close = ()=>{
    job?.abort();
    dialog.remove();
  };
  dialog.addEventListener("close",close,{once:true});
  const dismiss = ()=>dialog.close ? dialog.close() : close();
  dialog.querySelector('[data-ch="close"]').onclick = dismiss;
  dialog.addEventListener("keydown",event=>{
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
      const labels = new Map((STATE.warehouse?.sources||[]).map(s=>[s.source,_whSourceLabel(s)]));
      body.innerHTML = captureHealthContent(data, tools.checks(data.capture_windows), labels, tools.providers);
      body.scrollTop = 0;
    } catch (err) {
      if (!job.signal.aborted) body.innerHTML = '<p role="alert">暂时无法核对，请稍后刷新。当前采集状况未知。</p>';
    } finally {
      refresh.disabled = false;
    }
  }
  body.addEventListener("click", async event=>{
    const button = event.target.closest('[data-td="compare"]');
    if (!button || refresh.disabled) return;
    const request = {collector:button.dataset.collector};
    if (request.collector==="ai_chat") request.provider = body.querySelector("#ch-provider").value;
    const result = body.querySelector(".ch-result");
    const controls = body.querySelectorAll("button,select");
    controls.forEach(el=>el.disabled=true);
    refresh.disabled = true;
    job = new AbortController();
    result.textContent = "正在核对，关闭窗口可停止。";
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
  document.body.append(dialog);
  if (typeof dialog.showModal==="function") dialog.showModal();
  else dialog.setAttribute("open","");
  load();
}
