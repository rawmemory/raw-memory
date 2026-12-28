"""Local Agent checks are opt-in and describe one client configuration snapshot."""

from pathlib import Path

from test_m3_atlas_channels_agents_ui import _run_jsdom_script


def _check(tmp_path: Path, scenario: str) -> None:
    script = (
        r"""
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { html } = JSON.parse(require('node:fs').readFileSync(process.argv[1], 'utf8'));
const errors = [], probes = [], handshakes = [];
let paused = false, connected = true;
function snapshot() {
  return { paused, clients: [
    { id:'codex', name:'Codex', connected, channel_mode:'cli' },
    { id:'desktop', name:'Desktop', connected:true, channel_mode:'brief_mcp',
      layers:{mcp:{connected:true, profile:'brief'}} },
    { id:'other', name:'Other', connected:false },
    { id:'disabled', name:'Disabled', connected:true, layers:{mcp:{disabled:true}} },
  ] };
}
const ok = data => ({ok:true, status:200, json:async () => data});
const ready = (client_id='codex', mode='cli') => ({client_id, mode, status:'ready', ok:true, host_verified:false});
const dom = new JSDOM(html, {
  url:'http://127.0.0.1:8765/#agents', runScripts:'dangerously', pretendToBeVisual:true,
  beforeParse(win) {
    win.matchMedia = () => ({matches:false, addEventListener() {}, removeEventListener() {}});
    win.addEventListener('error', event => errors.push(event.message));
    win.fetch = async (url, opts={}) => {
      if (url.startsWith('/api/agents/status')) return ok(snapshot());
      if (url.startsWith('/api/v1/connect/overview')) return ok({local:snapshot()});
      if (url.endsWith('/verify')) {
        return new Promise(resolve => probes.push({url, opts, resolve}));
      }
      if (url === '/api/agents/test') {
        handshakes.push(JSON.parse(opts.body));
        return ok({ok:true, handshake:{ok:true, tool_count:2, latency_ms:1}, pack_preview:win.preview});
      }
      if (url === '/api/agents/uninstall') connected = false;
      if (url === '/api/agents/install') connected = true;
      if (url === '/api/v1/connect/local/pause') paused = true;
      if (url === '/api/v1/connect/local/resume') paused = false;
      return ok({});
    };
  },
});
const tick = () => new Promise(resolve => setImmediate(resolve));
const tab = dom.window.document.querySelector('#tab-agents');
const card = id => tab.querySelector('.agent-card[data-client-id="' + id + '"]');
const button = (id, act='verify-client') => card(id).querySelector('[data-ag-action="' + act + '"]');
const result = id => card(id).querySelector('[data-ag-verify-result][role=status]')?.textContent || '';
function start(id='codex') {
  const count = probes.length;
  button(id).click();
  assert.equal(probes.length, count + 1);
  const {url, opts, resolve} = probes[count];
  assert.equal(url, '/api/v1/connect/local/' + id + '/verify');
  assert.equal(opts.method, 'POST');
  assert.equal(opts.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(opts.body), {});
  assert(button(id).disabled);
  button(id).click();
  assert.equal(probes.length, count + 1);
  return async data => { resolve(ok(data)); await tick(); };
}
async function run() {
  await tick();
  assert.equal(probes.length, 0);
  assert.equal(button('other'), null);
  assert.equal(button('disabled'), null);
"""
        + scenario
        + r"""
  dom.window.close();
  console.log(JSON.stringify({errors}));
}
run().catch(error => {console.error(error); process.exit(1);});
"""
    )
    assert _run_jsdom_script(tmp_path, "client_verify", script)["errors"] == []


def test_agent_cards_separate_handshake_and_out_of_order_samples(tmp_path: Path) -> None:
    _check(
        tmp_path,
        r"""
  const global = tab.querySelector('[data-ag-action="run-handshake"][data-scroll-preview]');
  assert.match(global.title, /仅测试本机 MCP 服务/);
  const guidance = tab.querySelector('.chub-local-scope-note').textContent;
  assert.match(guidance, /手动连接.*按提问选取授权片段/);
  assert.match(guidance, /仅检查本机 MCP 服务.*验证连接/);
  global.click();
  await tick();
  assert.equal(handshakes.length, 1);
  assert.equal(handshakes[0].include_pack, false);
  assert.equal(probes.length, 0);
  assert.equal(result('codex'), '');

  const cli = start(), desktop = start('desktop');
  await desktop(ready('desktop', 'brief'));
  assert.match(tab.querySelector('.ag-scope-explainer').textContent, /按本机客户端配置.*无需逐个项目或会话接入.*信任/);
  assert.match(result('desktop'), /MCP · brief.*当前资料库.*隔离样例.*Desktop 新会话/);
  assert(button('codex').disabled);
  assert.doesNotMatch(result('codex'), /已读到|Desktop/);
  await cli(ready());
  assert.match(card('codex').textContent, /本机验证通过/);
  assert(card('codex').classList.contains('connected'));
  assert.match(result('codex'), /CLI.*当前资料库.*隔离样例.*Codex 新会话.*实际调用/);
  assert.doesNotMatch(result('desktop'), /Codex/);
  assert.equal(handshakes.length, 1);

  for (const data of [ready('desktop'), ready('codex', 'brief'), {...ready(), host_verified:true},
                      {...ready(), ok:false}, {...ready(), status:'<script>invalid</script>'}]) {
    await start()(data);
    assert.doesNotMatch(result('codex'), /已读到|<script>/);
    assert.match(result('codex'), /刷新/);
  }
  for (const [status, text] of Object.entries({
    disconnected:'手动接入', disabled:'停用', paused:'暂停', configuration_error:'资料库路径',
    configuration_changed:'配置已变化', runtime_unavailable:'运行环境不可用',
    probe_failed:'未能读取隔离样例', unsupported:'暂不支持',
  })) {
    await start()({...ready(), ok:false, status, mode:'', message:'PRIVATE_DETAIL'});
    assert(result('codex').includes(text));
    assert.match(card('codex').textContent, /待核对/);
    assert(!card('codex').classList.contains('connected'));
    assert(!card('codex').querySelector('.chub-client-badges .ok'));
    assert(!tab.textContent.includes('PRIVATE_DETAIL'));
  }
  start();
  probes.at(-1).resolve({ok:false, status:503, json:async () => ({detail:'PRIVATE_DETAIL'})});
  await tick();
  assert.match(result('codex'), /重试/);
  assert(!tab.textContent.includes('PRIVATE_DETAIL'));
""",
    )


def test_agent_cards_discard_old_results_on_reconnect_pause_and_refresh(tmp_path: Path) -> None:
    _check(
        tmp_path,
        r"""
  const disconnected = start();
  button('codex','uninstall-client').click();
  assert(probes.at(-1).opts.signal.aborted);
  assert.equal(result('codex'), '');
  await tick();
  assert.equal(button('codex'), null);
  button('codex','install-client').click();
  await tick();
  assert.equal(result('codex'), '');
  const resumed = start();
  await disconnected(ready());
  assert(button('codex').disabled);
  await resumed(ready());
  assert.match(result('codex'), /已读到/);

  const old = start('desktop');
  const pause = () => tab.querySelector('[data-ag-action="toggle-clean-room"]').click();
  pause();
  assert(probes.at(-1).opts.signal.aborted);
  assert.equal(result('codex'), '');
  await tick();
  assert.equal(button('desktop'), null);
  pause();
  await tick();
  await old(ready('desktop', 'brief'));
  assert.equal(result('desktop'), '');
  assert.equal(result('codex'), '');

  const stale = start();
  await dom.window.loadAgents(true);
  await start()({...ready(), ok:false, status:'probe_failed'});
  await stale(ready());
  assert.match(result('codex'), /未能读取/);

  const win = dom.window, original = win.setTimeout;
  let expire;
  win.setTimeout = (callback, ms) => {
    if (ms !== 30000) return original(callback, ms);
    expire = callback;
    return 0;
  };
  const late = start();
  win.setTimeout = original;
  expire();
  await late(ready());
  assert.match(result('codex'), /超时/);
""",
    )


def test_local_client_groups_advanced_actions_and_explicit_trial(tmp_path: Path) -> None:
    _check(
        tmp_path,
        r"""
  const win = dom.window;
  const group = id => card(id).closest('[data-ag-group]')?.dataset.agGroup;
  assert.equal(group('codex'), 'configured');
  assert.equal(group('disabled'), 'attention');
  assert.equal(button('disabled', 'install-client'), null);
  assert.equal(card('other').closest('details').open, false);
  const more = () => tab.querySelector('[data-ag-action=more-local]');
  assert.equal(more().getAttribute('aria-expanded'), 'false');
  assert(tab.querySelector('#agLocalActions').hidden);
  more().click();
  assert(!tab.querySelector('#agLocalActions').hidden);
  more().click();
  assert(tab.querySelector('[data-ag-fold=diagnostics]').open === false);
  assert(button('codex','uninstall-client').closest('[hidden]'));
  const details = () => button('codex','toggle-client-detail');
  details().focus();
  details().click();
  assert.equal(win.document.activeElement, details());
  assert.equal(details().getAttribute('aria-expanded'), 'true');
  assert(!button('codex','uninstall-client').closest('[hidden]'));
  assert.equal(probes.length, 0);
  assert.equal(handshakes.length, 0);
  const written = [];
  Object.defineProperty(win.navigator, 'clipboard', {value:{writeText:async text=>written.push(text)}});
  assert.equal(card('codex').querySelector('[data-chub-action=copy-text]'), null);
  await start()(ready());
  assert.deepEqual(written, []);
  card('codex').querySelector('[data-chub-action=copy-text]').click();
  await tick();
  assert.deepEqual(written, ['请调用 Raw Memory，找出我最近在做的一件事，列出时间、来源和可核对的原文出处。没调用、查不到或无法核实时，请直接说明。']);
  assert.equal(handshakes.length, 0);
  assert.equal(details().getAttribute('aria-expanded'), 'true');
  button('codex','uninstall-client').focus();
  button('codex','uninstall-client').click();
  await tick();
  assert.equal(win.document.activeElement, tab.querySelector('[data-ag-fold=others] summary'));
  assert.equal(result('codex'), '');
  assert.equal(card('codex').closest('details').open, false);
  assert.equal(details().getAttribute('aria-expanded'), 'false');
  card('codex').closest('details').open = true;
  button('codex','install-client').click();
  await tick();
  assert.equal(group('codex'), 'configured');
  assert.match(card('codex').textContent, /请先验证连接/);
  assert.equal(probes.length, 1);
""",
    )


def test_agent_status_unavailable_empty_and_invalid_do_not_offer_stale_actions(tmp_path: Path) -> None:
    _check(
        tmp_path,
        r"""
  const win = dom.window;
  const initial = win.fetch;
  const setStatus = data => {
    win.fetch = async (url, opts) => url.startsWith('/api/agents/status') ? ok(data) : initial(url, opts);
    return win.loadAgents(true);
  };
  const late = start();
  const risky = {id:'one',name:'<b>Agent</b>',parse_error:'LOCAL_CONFIG_PATH',detected:true};
  await setStatus({clients:[risky,{id:'two',name:'Second',detected:true,default_channel_mode:'cli'}]});
  assert(probes[0].opts.signal.aborted);
  await late(ready());
  assert.equal(card('one').closest('[data-ag-group]').dataset.agGroup, 'attention');
  assert.equal(card('two').closest('[data-ag-group]').dataset.agGroup, 'available');
  assert.equal(button('one','install-client'), null);
  assert(tab.querySelector('[data-chub-action=install-all-local]').disabled);
  assert.equal(card('one').querySelector('b'), null);
  assert(!tab.textContent.includes('LOCAL_CONFIG_PATH'));
  assert.equal(card('codex'), null);
  await setStatus({clients:[],installed_count:0});
  assert.equal(tab.querySelectorAll('.ag-row').length, 0);
  assert(tab.querySelector('.ag-empty'));
  await setStatus({detail:'PRIVATE_DETAIL'});
  assert(tab.querySelector('[role=alert]'));
  assert.equal(tab.querySelectorAll('[data-ag-action=install-client],[data-ag-action=toggle-clean-room]').length, 0);
  assert(!tab.textContent.includes('PRIVATE_DETAIL'));
  assert.equal(tab.querySelectorAll('[role=tab]').length, 3);
  win.fetch=initial;
  tab.querySelector('[data-chub-action=refresh-overview]').click();
  await tick();
  assert(button('codex'));
  assert.equal(result('codex'), '');
""",
    )


def test_agent_preview_shows_raw_only_result_without_claiming_client_access(tmp_path: Path) -> None:
    _check(
        tmp_path,
        r"""
  const win = dom.window;
  const select = tab.querySelector('#agentTestProfile');
  select.value = 'lite';
  select.dispatchEvent(new win.Event('change', {bubbles:true}));
  win.preview = {pack: {
    active_decisions:[], memories:[], episodes:[], raw_evidence:[{id:'example'}],
    approx_tokens:315, rendered_markdown:'<i>Example reference</i>',
  }};
  const preview = () => tab.querySelector('[data-ag-action="run-handshake"]:not([data-scroll-preview])');
  preview().click();
  await tick();
  assert.equal(handshakes[0].include_pack, true);
  assert.match(tab.textContent, /本机模拟结果/);
  assert.match(tab.textContent, /原文 1/);
  assert.match(tab.textContent, /315 tokens/);
  assert.equal(tab.querySelector('[data-ag-fold="preview"] pre').textContent, '<i>Example reference</i>');
  assert.equal(tab.querySelector('[data-ag-fold="preview"] i'), null);
  assert.doesNotMatch(tab.textContent, /这次没找到相关记录/);
  assert.equal(result('codex'), '');
  assert.equal(probes.length, 0);
  win.preview = {pack: {active_decisions:[], memories:[], episodes:[], raw_evidence:[]}};
  preview().click();
  await tick();
  assert.match(tab.textContent, /这次没找到相关记录/);
  assert.doesNotMatch(tab.textContent, /Example reference/);
""",
    )
