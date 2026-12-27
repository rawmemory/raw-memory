// Visible, local Workbench only. Never persist badges or make OS notification requests.
(function watchCaptureSignals() {
  const button = document.getElementById("captureAlert");
  if (!button || !["127.0.0.1","[::1]","localhost"].includes(location.hostname)) return;

  // Background tabs and inactive native views must not compete with the
  // menu's existing background checks. A focus event resumes immediately.
  const viewing = ()=>!document.hidden && document.hasFocus();
  let timer, active;
  function display(text, tone) {
    if (button.textContent !== text) button.textContent = text;
    button.hidden = !text;
    button.dataset.tone = tone;
  }

  function present(data) {
    const {blocked,review,setup,paused,as_of_ms:at} = data;
    if (![blocked,review,setup].every(n=>Number.isInteger(n) && n>=0 && n<=4096)
        || setup>1 || typeof paused!=="boolean" || !Number.isSafeInteger(at)
        || Date.now()-at>120000 || at>Date.now()+2000) throw new Error("Invalid capture check");
    const parts = [];
    if (blocked) parts.push(blocked+" 项受阻");
    if (review) parts.push(review+" 项待核对");
    if (!parts.length && setup) parts.push("网页 AI 可配对");
    display(paused || !parts.length ? "" : "采集 · "+parts.join("，"), blocked || review ? "warn" : "info");
  }

  function stop() {
    clearTimeout(timer);
    active?.abort();
    active = null;
  }

  async function check() {
    if (!viewing() || active) return;
    clearTimeout(timer);
    const job = active = new AbortController();
    const timeout = setTimeout(()=>job.abort(),4000);
    try {
      const data = await fetchJsonChecked("/api/todos/sources/alerts", {
        cache:"no-store", signal:job.signal, maxRetries:0, headers:{"X-Raw-Memory-Workbench":"todos"}
      });
      if (active===job && viewing()) present(data);
    } catch (_) {
      if (active===job && viewing()) display("采集 · 暂时无法检查","unknown");
    } finally {
      clearTimeout(timeout);
      if (active===job) {
        active = null;
        if (viewing()) timer = setTimeout(check,60000);
      }
    }
  }
  button.addEventListener("click",()=>window.openCaptureHealth());
  document.addEventListener("visibilitychange",()=>{
    if (document.hidden) { stop(); display("","info"); }
    else check();
  });
  window.addEventListener("blur",stop);
  window.addEventListener("focus",check);
  window.addEventListener("pagehide",stop);
  window.addEventListener("pageshow",event=>{ if (event.persisted) check(); });
  document.addEventListener("capture-health-refreshed",()=>{ stop(); check(); });
  if (viewing()) timer = setTimeout(check,1500);
})();
