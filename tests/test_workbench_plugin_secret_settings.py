"""Synthetic plugin credentials are write-only for every Workbench settings surface."""

import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "demo-secure"
ENDPOINT = f"/api/plugins/{PLUGIN}"
SENTINEL = "SYNTHETIC-CREDENTIAL-"
OLD = SENTINEL + "old"
NEW = SENTINEL + "new"


def _fixture_plugin(tmp_path: Path) -> Path:
    source = tmp_path / "synthetic"
    source.mkdir()
    manifest = {
        "id": PLUGIN, "source_namespace": "notes.synthetic", "name": "Test connector",
        "default_device_bound": True, "default_privacy": "shareable",
        "settings_schema": [
            {"key": "entry", "type": "password", "label": "Entry", "default": OLD, "description": OLD},
            {"key": "opaque", "type": "string", "label": "Opaque", "secret": True},
            {"key": "legacyApiToken", "type": "string", "label": "Login"},
            {"key": "legacy", "type": "string", "label": "服务口令"},
            {"key": "mode", "type": "string", "label": "Mode", "default": "default"},
        ],
        "actions": [{
            "id": "demo", "label": "Demo",
            "command": [sys.executable, "-c", "print('" + OLD + "')"], "args": [OLD],
        }],
    }
    (source / "manifest.json").write_text(json.dumps(manifest))
    return source


def _public(response, expected=200):
    assert response.status_code == expected
    assert SENTINEL not in response.text
    return response.json()


def test_plugin_credentials_never_roundtrip_to_owner_workbench(tmp_path):
    source = _fixture_plugin(tmp_path)
    root = tmp_path / "hub"
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    mgr = app.state.plugin_mgr
    with TestClient(app) as client:
        validation = _public(client.post("/api/plugins/validate", json={"dir_path": str(source)}))
        assert validation["ok"] and validation["manifest"]
        plugin = _public(client.post("/api/plugins/install/url", json={"url": str(source)}))["plugin"]
        assert plugin["config"] == {"mode": "default"}
        assert plugin["settings_schema"][0]["configured"] is True
        assert "args" not in plugin["actions"][0]

        cfg_path = root / "plugin_configs" / f"{PLUGIN}.json"
        old_store = {"opaque": OLD, "legacyApiToken": OLD, "legacy": OLD, "removed": OLD, "mode": "a"}
        cfg_path.parent.mkdir(exist_ok=True)
        cfg_path.write_text(json.dumps(old_store))
        mgr._append_plugin_log(PLUGIN, OLD)
        mgr._record_last_run(PLUGIN, {"ok": False, "notes": [OLD], "status": OLD, "at_ms": 1})
        _public(client.post(ENDPOINT + "/enable", json={"enabled": True}))
        [entry] = _public(client.get("/api/plugins"))["plugins"]
        assert entry["config"] == {"mode": "a"}
        assert not entry["log_tail"]
        credentials = entry["settings_schema"][:4]
        assert all(f["type"] == "password" and f["configured"] and f["default"] is None for f in credentials)
        channels = _public(client.get("/api/channels/status"))["channels"]
        assert any(c.get("plugin_id") == PLUGIN for c in channels)
        assert _public(client.get(ENDPOINT + "/config"))["config"] == {"mode": "a"}
        assert SENTINEL not in json.dumps(mgr.list_plugins_health_summary())
        save = ENDPOINT + "/config"
        body = {"config": {"entry": "", "opaque": None, "legacyApiToken": "  ", "mode": "b"}}
        assert _public(client.post(save, json=body))["config"] == {"mode": "b"}
        assert json.loads(cfg_path.read_text()) == {**old_store, "mode": "b"}
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        saved = _public(client.post(save, json={"config": {"opaque": NEW, "legacyApiToken": NEW}}))
        assert "opaque" not in saved["config"] and mgr.get_config(PLUGIN)["opaque"] == NEW
        previous = cfg_path.read_bytes()
        for bad in [
            {"config": {"opaque": NEW}, "clear_secrets": ["opaque"]},
            {"config": {"mode": "no"}, "clear_secrets": ["mode"]},
            {"config": {"opaque": [OLD]}},
            {"clear_secrets": [OLD]},
        ]:
            _public(client.post(save, json=bad), 400)
            assert cfg_path.read_bytes() == previous
        _public(client.post(save, json={"clear_secrets": ["entry", "opaque"]}))
        assert mgr.get_config(PLUGIN) == {
            **old_store, "entry": "", "opaque": "", "mode": "b", "legacyApiToken": NEW,
        }
        [entry] = _public(client.get("/api/plugins"))["plugins"]
        assert [f["configured"] for f in entry["settings_schema"][:4]] == [False, False, True, True]
        _public(client.get("/api/channels/status"))


def test_config_error_never_echoes_or_destroys_existing_credentials(tmp_path, monkeypatch):
    app = create_workbench_app(tmp_path / "hub", enable_plugin_scheduler=False, allow_collector_probes=False)
    mgr = app.state.plugin_mgr
    mgr.install_from_local_dir(_fixture_plugin(tmp_path))
    mgr.save_config(PLUGIN, {"opaque": OLD})
    path = mgr.resolve_config_path(mgr._load_manifest(mgr._plugin_dir(PLUGIN)))
    corrupt = '{"opaque":"' + OLD
    path.write_text(corrupt)
    with TestClient(app) as client:
        route = ENDPOINT + "/config"
        _public(client.post(route, json={"config": {"mode": "repair"}}), 400)
        assert path.read_text() == corrupt

        def fail(*args, **kwargs):
            raise ValueError(OLD)

        monkeypatch.setattr(mgr, "save_config", fail)
        monkeypatch.setattr(mgr, "public_config", fail)
        monkeypatch.setattr(mgr, "start_daemon", fail)
        monkeypatch.setattr(mgr, "run_action", fail)
        _public(client.get(route), 400)
        _public(client.post(route, json={"config": {"opaque": NEW}}), 400)
        _public(client.post(route, json={"clear_secrets": [dict(sentinel=OLD)]}), 422)
        _public(client.post(ENDPOINT + "/daemon/start"), 400)
        _public(client.post(ENDPOINT + "/action/demo"), 400)
        assert path.read_text() == corrupt


def test_catalog_does_not_disclose_credential_defaults_or_runtime_fields(tmp_path):
    mgr = PluginManager(tmp_path / "hub")
    manifest = json.loads((_fixture_plugin(tmp_path) / "manifest.json").read_text())
    catalog = tmp_path / "catalog.json"
    item = {**manifest, "config": {"opaque": OLD}, "log_tail": OLD, "last_run": {"notes": [OLD]}}
    catalog.write_text(json.dumps({"plugins": [item]}))
    public = mgr.fetch_registry_catalog(str(catalog))
    assert SENTINEL not in json.dumps(public)
    assert public["plugins"][0]["settings_schema"][0]["configured"] is False
    assert json.loads(catalog.read_text())["plugins"][0] == item


@pytest.mark.parametrize("outcome", ["success", "not_configured", "error", "timeout", "invalid_command", "interrupted"])
def test_credential_plugin_action_output_keeps_only_safe_counters(tmp_path, monkeypatch, outcome):
    mgr = PluginManager(tmp_path / "hub")
    mgr.install_from_local_dir(_fixture_plugin(tmp_path))
    mgr.set_enabled(PLUGIN, True)
    mgr._record_last_run(PLUGIN, {"ok": False, "notes": [OLD], "status": "error", "at_ms": 5})

    def action_stub(command, **kw):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 1, output=OLD, stderr=OLD)
        if outcome == "invalid_command":
            raise OSError(OLD)
        if outcome == "interrupted":
            return subprocess.CompletedProcess(command, -15, OLD, OLD)
        report = {
            "status": "ok" if outcome == "success" else outcome, "notes": [OLD],
            "ingest": {"created": 2, "details": OLD}, "message": OLD,
        }
        return subprocess.CompletedProcess(command, int(outcome == "error"), json.dumps(report), OLD)

    monkeypatch.setattr(subprocess, "run", action_stub)
    result = mgr.run_action(PLUGIN, "demo")
    assert SENTINEL not in json.dumps(result)
    assert SENTINEL not in mgr._log_file(PLUGIN).read_text()
    assert result["ok"] is (outcome == "success")
    if outcome == "success":
        assert result["created"] == 2
    if outcome == "not_configured":
        assert result["status"] == result["last_run"]["status"] == outcome
        assert not result["notes"] and not result["stdout"] and not result["stderr"]
    if outcome == "interrupted":
        assert result["interrupted"] and result["last_run"]["at_ms"] == 5


def test_plugin_write_only_inputs_on_all_three_settings_surfaces():
    asset = ROOT / "packages/eval/src/context_eval/workbench_assets/channels.js"
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const {JSDOM} = require("jsdom");
const dom = new JSDOM("<main></main><div id='whConfigModal'><div id='whConfigModalBody'></div></div>");
const {document} = dom.window;
const old = "SYNTHETIC-OLD";
const channel = {is_plugin:true, plugin_id:"demo-secure", source:"notes.demo", enabled:false,
  config:{legacyApiKey:old,opaque:old,entry:old,mode:"normal"},
  settings_schema:[
    {key:"legacyApiKey",type:"string",configured:true,label:"Legacy",default:old},
    {key:"opaque",type:"text",secret:true,label:"Opaque",default:[old],description:old},
    {key:"entry",type:"password",configured:true,label:"Entry",default:old},
    {key:"mode",type:"string",label:"Mode"}
  ]};
const STATE = {channels:{channels:[channel]},warehouseConfigSource:channel.source};
const notices = [], requests = [];
let error = false;
const env = {document,window:dom.window,STATE,console,fmtNum:String,safeDomId:String,channelIconSvg:()=>"",
  esc:s=>String(s).replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll('"',"&quot;"),
  showToast:t=>notices.push(t),patchInnerHtmlPreservingState:(el,h)=>{el.innerHTML=h;},
  fetch:async(url,opts)=>{
    assert.equal(url,"/api/plugins/demo-secure/config");
    requests.push(JSON.parse(opts.body));
    return {ok:!error,json:async()=>error?{detail:old}:{ok:true,plugin_id:"demo-secure"}};
  }};
vm.createContext(env);
vm.runInContext(fs.readFileSync(process.argv[1],"utf8"),env);
(async()=>{
  const host = document.querySelector("main");
  for (const page of ["drawer","status","warehouse"]) {
    host.innerHTML = page==="drawer" ? env.renderPluginSettingsDrawer(channel)
      : page==="status" ? env.renderToolConnectorStatusPage(channel) : "";
    if(page==="warehouse") env._renderWarehouseConfigModal();
    const form = document.getElementById(page==="warehouse" ? "whConfigModalBody" : "pluginDynCfgForm");
    assert.ok(!form.innerHTML.includes(old));
    const inputs = [...form.querySelectorAll("input[type=password]")];
    assert.equal(inputs.length,3);
    const [entry,opaque] = inputs;
    for(const i of inputs){
      assert.ok(i.value==="" && !i.hasAttribute("value"));
      assert.ok(i.labels.length && document.getElementById(i.getAttribute("aria-describedby")));
    }
    const clearBox = input=>input.parentNode.querySelector("[data-secret-clear]");
    assert.ok(clearBox(opaque).parentNode.hidden);
    assert.ok(!clearBox(entry).parentNode.hidden);
    const save=()=>env._saveConnectorFields(form,channel.plugin_id);
    entry.value="   ";
    assert.ok(await save());
    assert.deepEqual(requests.at(-1),{config:{mode:"normal"}});
    const previous=requests.length;
    clearBox(entry).checked=true;
    entry.value="conflict";
    assert.equal(await save(),false);
    assert.equal(requests.length,previous);
    assert.equal(document.activeElement,entry);
    assert.equal(entry.getAttribute("aria-invalid"),"true");
    entry.value="";
    opaque.value=" new value ";
    error=true;
    assert.equal(await save(),false);
    assert.ok(!notices.join("").includes(old));
    assert.equal(opaque.value," new value ");
    error=false;
    assert.ok(await save());
    assert.deepEqual(requests.at(-1),{config:{mode:"normal",opaque:" new value "},clear_secrets:["legacyApiKey"]});
    assert.ok(!opaque.value && !clearBox(opaque).parentNode.hidden);
    assert.ok(!clearBox(entry).checked && clearBox(entry).parentNode.hidden);
    assert.ok(await save());
    assert.deepEqual(requests.at(-1),{config:{mode:"normal"}});
  }
  dom.window.close();
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script, str(asset)], cwd=ROOT / "extensions/browser", check=True, timeout=30,
    )
