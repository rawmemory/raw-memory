"""Owner Workbench connection flows with synthetic sources. No active agent or installed app."""

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.bundled_connectors import list_bundled
from context_eval.bundled_scope import ScopeError
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app

ROOT = Path(__file__).resolve().parents[1]


def test_bundled_mount_and_owner_workbench_refresh(tmp_path):
    selected = tmp_path / "selected"
    selected.mkdir()
    app = create_workbench_app(tmp_path / "test-hub", enable_plugin_scheduler=False, allow_collector_probes=False)
    endpoint = "/api/plugins/bundled"
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        def source():
            return next(
                item for item in client.get(endpoint).json()["items"] if item["source_namespace"] == "files.local"
            )

        connector = source()
        assert connector["available"] and not connector["installed"]
        connect = f"{endpoint}/{connector['id']}/connect"
        payload = {"confirm": True, "config": {"watch_paths": [str(selected)]}}
        for origin in ["https://example.invalid", "chrome-extension://" + "a" * 32]:
            headers = {"Origin": origin}
            assert client.get(endpoint, headers=headers).status_code == 403
            assert client.post(connect, headers=headers, json=payload).status_code == 403

        assert client.post(connect, json={"config": payload["config"]}).status_code == 400
        assert client.post(connect, json={"confirm": True, "config": {}}).status_code == 422
        assert source() == connector
        inventory = client.get("/api/plugins").json()
        assert not inventory["plugins"]
        assert inventory["bundled_sources"] == {
            item["id"]: item["source_namespace"] for item in client.get(endpoint).json()["items"]
        }
        result = client.post(connect, json=payload)
        assert result.status_code == 200 and result.json()["enabled"]
        assert source()["installed"] and source()["enabled"]
        [installed] = client.get("/api/plugins").json()["plugins"]
        assert installed["id"] == connector["id"] and installed["enabled"]
        assert not installed.get("last_run")
        assert client.post(connect, json=payload).status_code == 409


def test_builtin_toggle_never_activates_an_independent_extension(tmp_path, monkeypatch):
    app = create_workbench_app(tmp_path / "test-hub", enable_plugin_scheduler=False, allow_collector_probes=False)
    extension = {"id": "independent", "source_namespace": "dev.github", "enabled": False, "separate_extension": True}
    calls = []
    monkeypatch.setattr(app.state.plugin_mgr, "list_plugins", lambda **kwargs: [extension])
    monkeypatch.setattr(app.state.plugin_mgr, "set_enabled", lambda *args, **kw: calls.append(args))
    with TestClient(app) as client:
        resp = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": True})
        assert resp.status_code == 200
        assert not calls


def test_settings_invalid_scope_response_is_actionable_and_does_not_echo_inputs(tmp_path, monkeypatch):
    app = create_workbench_app(tmp_path / "test-hub", enable_plugin_scheduler=False, allow_collector_probes=False)

    def reject(*args):
        raise ScopeError("watch_paths")

    monkeypatch.setattr(app.state.plugin_mgr, "save_config", reject)
    with TestClient(app) as client:
        result = client.post("/api/plugins/fake/config", json={"config": {"watch_paths": ["/sensitive"]}})
        assert result.status_code == 422
        assert result.json() == {"detail": {"code": "invalid_scope", "field": "watch_paths"}}


def test_bundled_scope_dialog_and_independent_catalog_offline(tmp_path):
    assets = ROOT / "packages/eval/src/context_eval/workbench_assets"
    catalog = list_bundled(PluginManager(tmp_path / "empty"))
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const {JSDOM} = require("jsdom");
const items = JSON.parse(fs.readFileSync(0,"utf8"));
const dom = new JSDOM("<main id='tab-plugins'></main>",{url:"http://127.0.0.1:8765/"});
const {document,Element} = dom.window;
const registry = {url:"fixture",name:"Fixture"};
const separate = {id:"extra", name:"Independent", source_namespace:"im.extra", separate_extension:true,
  version:"2.0",download_url:"https://example.invalid/plugin.zip"};
const sample = items.find(x=>x.source_namespace==="files.local");
const plugins = {plugins:[],registries:[registry],builtin_modules:items.filter(x=>x.builtin).map(x=>({
  source:x.source_namespace,product_name:x.name,toggleable:true,builtin_official:true,enabled:true
}))};
plugins.bundled_sources = Object.fromEntries(items.map(x=>[x.id,x.source_namespace]));
const duplicate = {...sample,description:"obsolete text",download_url:"https://example.invalid/do-not-install",version:"99.0"};
const market = [separate,duplicate,{...duplicate,id:"different-name"}];
const STATE = {tab:"plugins",plugins,pluginRegistryCatalogs:{fixture:{plugins:market}}};
const requests = [], notices = [];
const response = (data,ok=true)=>({ok,json:async()=>data});
let mode = "reject", catalogStatus = 200;
const env = {console, document, Element,window:dom.window, STATE,CHANNEL_ORDER:[], setTimeout,clearTimeout,
  patchInnerHtmlPreservingState:(el,h)=>{el.innerHTML=h;},
  fmtNum:String,esc:s=>String(s).replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll('"',"&quot;"),
  safeExternalUrl:()=>"",channelIconSvg:()=>"",channelDisplayName:m=>m.product_name,
  renderSidebar:()=>{},showToast:text=>notices.push(text),loadChannels:async()=>{},
  fetch:async(url,opts={})=>{
    const body=opts.body && JSON.parse(opts.body);
    requests.push([url,body]);
    if(url==="/api/plugins/bundled") return catalogStatus===200 ? response({items}) : {ok:false,status:catalogStatus};
    if(url==="/api/plugins") return response(plugins);
    if(url==="/api/plugins/bundled/"+sample.id+"/connect"){
      if(mode==="reject")return response({detail:{code:"invalid_scope",field:"watch_paths",extra:"SENSITIVE"}},false);
      if(mode==="malformed")return response({ok:true});
      const result={ok:true,id:sample.id,source_namespace:sample.source_namespace,installed:true,enabled:true};
      Object.assign(sample,result);
      plugins.plugins.push({...sample,config:body.config,origin:"bundled:1.0"});
      return response(result);
    }
    if(url==="/api/plugins/"+sample.id+"/config"){
      if(mode==="bad-path")return response({detail:{code:"invalid_scope",field:"watch_paths",extra:"SENSITIVE"}},false);
      return response({ok:true,plugin_id:sample.id});
    }
    return response({},false);
  }};
vm.createContext(env);
for(const src of process.argv.slice(1)) vm.runInContext(fs.readFileSync(src,"utf8"),env);
env.loadContextHealthForPlugins=()=>{};
env.loadChannels=async()=>{};
env.loadWarehouse=async()=>{};
const turn=async()=>new Promise(resolve=>setTimeout(resolve,15));
const one=s=>document.querySelector(s);
const all=s=>[...document.querySelectorAll(s)];
const action=(a,id)=>one('[data-pl-action="'+a+'"]'+(id?'[data-plugin-id="'+id+'"]':''));
const field=k=>one('[data-scope-key="'+k+'"]');
(async()=>{
  env.renderPlugins();
  assert.equal(action("install-plugin-url"),null);
  assert.ok(!document.body.textContent.includes("obsolete text"));
  await turn();
  assert.ok(!document.body.textContent.includes("Independent"));
  assert.equal(all("[data-pl-action=bundle-setup]").length,items.filter(i=>i.available).length);
  assert.equal(all("[data-connector-source]").length,items.length);
  assert.equal(action("install-plugin-url"),null);
  for(const b of items.filter(i=>i.available)) {
    const open=action("bundle-setup",b.id);
    open.click();
    assert.ok(one("#bundleSetup[open]"));
    assert.equal(all("[data-scope-key]").length,b.settings_schema.length);
    assert.equal(document.activeElement,one("[data-scope-key]"));
    one("#bundleSetup").dispatchEvent(new dom.window.Event("cancel",{cancelable:true}));
    assert.equal(one("#bundleSetup"),null);
    assert.equal(document.activeElement,open);
  }
  assert.deepEqual(requests.map(r=>r[0]),["/api/plugins/bundled"]);
  one('[data-origin="separate"]').click();
  assert.ok(document.body.textContent.includes("Independent"));
  assert.ok(document.body.textContent.includes("当前版本的采集范围和助手访问权限"));
  assert.ok(!document.body.textContent.includes("手动连接的本机 Agent 可使用新记录"));
  assert.equal(one("[data-pl-section=bundled]"),null);
  assert.ok(action("install-plugin-url"));
  one('[data-origin="all"]').click();
  assert.ok(!document.body.textContent.includes("Independent"));
  action("bundle-setup",sample.id).click();
  const form=one("#bundleSetup form");
  field("watch_paths").value="   ";
  form.requestSubmit();
  assert.equal(requests.length,1);
  field("watch_paths").value="/Project, example\n/Other";
  form.requestSubmit();
  form.requestSubmit();
  await turn();
  assert.equal(requests.length,2);
  assert.equal(document.activeElement,field("watch_paths"));
  assert.equal(field("watch_paths").getAttribute("aria-invalid"),"true");
  assert.ok(!document.body.textContent.includes("SENSITIVE"));
  assert.deepEqual(requests.at(-1)[1],{confirm:true,config:{
    watch_paths:["/Project, example","/Other"],exclude_folders:[],extract_text_preview:false
  }});
  mode="malformed";
  form.requestSubmit();
  await turn();
  assert.ok(one("#bundleSetup") && !notices.length);
  mode="ok";
  form.requestSubmit();
  await turn();
  assert.equal(one("#bundleSetup"),null);
  assert.ok(notices.length);
  action("bundle-setup",sample.id).click();
  assert.equal(field("watch_paths").value,"/Project, example\n/Other");
  field("extract_text_preview").checked=true;
  one("#bundleSetup form").requestSubmit();
  await turn();
  const updated=requests.find(r=>r[0].endsWith("/config"));
  assert.equal(updated[1].config.extract_text_preview,true);
  assert.ok(!("confirm" in updated[1]));
  const installed=plugins.plugins[0];
  const remapped=env._channelSettingsSchema({...installed,bundled:true});
  assert.equal(remapped.find(f=>f.key==="watch_paths").type,"text");
  assert.equal(env._channelSettingsSchema(sample).find(f=>f.key==="watch_paths").type,"string_list");
  const formHost=document.createElement("div");
  document.body.append(formHost);
  for(const attrs of [
      'data-plkey="watch_paths" data-pltype="text" data-pl-array="1"',
      'data-wh-cfg-field="watch_paths" data-wh-cfg-type="text" data-wh-cfg-array="1"']){
    formHost.innerHTML="<textarea "+attrs+"></textarea>";
    const box=formHost.querySelector("textarea");
    box.value="/Project, example\n/Other";
    mode="bad-path";
    assert.equal(await env._saveConnectorFields(formHost,sample.id),false);
    assert.equal(box.getAttribute("aria-invalid"),"true");
    assert.equal(document.activeElement,box);
    assert.ok(!notices.at(-1).includes("SENSITIVE"));
    mode="ok";
    const save=env._saveConnectorFields(formHost,sample.id);
    assert.equal(await env._saveConnectorFields(formHost,sample.id),false);
    assert.equal(await save,true);
    assert.deepEqual(requests.at(-1)[1].config,{watch_paths:["/Project, example","/Other"]});
  }
  one('[data-pl-action=close-detail]')?.click();
  one('[data-origin="separate"]').click();
  env.switchTab=tab=>{STATE.tab=tab;};
  env._openRegularSourceDirectory();
  env.renderPlugins();
  assert.ok(!document.body.textContent.includes("Independent"));
  assert.equal(STATE.pluginOriginFilter,"all");
  one('[data-origin="community"]').click();
  assert.ok(one(".empty").textContent.includes("独立扩展"));
  one('[data-origin="all"]').click();

  // Reload with a live subscription and the local driver already connected.
  // Unrelated plugins stay available even if the detailed package catalog fails.
  const other={...duplicate,id:"unrelated",name:"Extra",description:"Extra",source_namespace:"other.sample",
    download_url:"https://example.invalid/extra.zip"};
  market.push(other,{...duplicate,id:items.find(i=>i.source_namespace==="tasks.things").id,
    source_namespace:"unexpected.change"});
  function checkChoices(){
    assert.deepEqual(all('[data-pl-action="install-plugin-url"]').map(b=>b.dataset.url),[other.download_url]);
    assert.ok(!document.body.textContent.includes("obsolete text"));
  }
  for(const status of [503,404]){
    catalogStatus=status;
    STATE.bundledCatalog=null;
    env.renderPlugins();
    checkChoices();
    await turn();
    checkChoices();
    one('[data-origin="separate"]').click();
    assert.equal(action("install-plugin-url").dataset.url,separate.download_url);
    one('[data-origin="all"]').click();
    catalogStatus=200;
    action("retry-bundled").click();
    checkChoices();
    await turn();
    checkChoices();
    assert.equal(one(".pl-catalog-warning"),null);
  }
  // A community installation predating the built-ins retains its own update path.
  plugins.plugins[0]={...plugins.plugins[0], origin:"upload:test",version:"1.0"};
  env.renderPlugins();
  assert.ok(all('[data-pl-action="install-plugin-url"]').some(b=>b.dataset.url===duplicate.download_url));
  // A legacy server has neither an ownership index nor a bundled endpoint.
  delete plugins.bundled_sources;
  plugins.plugins=[];
  catalogStatus=404;
  STATE.bundledCatalog=null;
  env.renderPlugins();
  await turn();
  assert.equal(one(".pl-catalog-warning"),null);
  assert.ok(all('[data-pl-action="install-plugin-url"]').some(b=>b.dataset.url===duplicate.download_url));
  assert.ok(requests.every(r=>r[0].startsWith("/api/plugins") && !/install|sync|action|daemon|enable/.test(r[0])));
  STATE.channels={channels:[{source:"im.extra",is_plugin:true,separate_extension:true},
    {source:"fake",collector_name:"manual"}]};
  STATE.warehouse={sources:[{source:"im.extra",enabled:true},{source:"fake",enabled:true}]};
  const synced=[];
  env._warehouseSyncOne=async ch=>{synced.push(ch.source);return {ok:true};};
  await env.syncAllWarehouseConnectors();
  assert.deepEqual(synced,["fake"]);
  const host=document.createElement("main");
  host.id="tab-agents";
  document.body.append(host);
  STATE.agents={clients:[],connected_count:0,installed_count:0};
  env.renderAgents();
  const summary=host.querySelector(".chub-local-scope-note").textContent;
  assert.ok(summary.includes("手动连接本机助手") && summary.includes("发送给模型服务"));
  assert.ok(host.querySelector("[data-chub-action=refresh-overview]"));
  assert.equal(host.querySelector("[data-chub-action=install-all-local]"),null);
  assert.ok(!host.textContent.includes("已接入 0 / 0"));
  dom.window.close();
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script, str(assets / "channels.js"), str(assets / "agents_plugins.js")],
        input=json.dumps(catalog), text=True, cwd=ROOT / "extensions/browser", check=True, timeout=30,
    )
