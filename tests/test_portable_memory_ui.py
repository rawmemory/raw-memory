"""Exercise the owner’s actual Memory tab after transferring a Markdown file alone."""

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app

API = "/api/v2/md-memory"


def _client(root):
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _snapshot(client, path):
    return {
        "index": client.get(f"{API}/index?include_archived=true").json(),
        "detail": client.get(f"{API}/card", params={"path": path}).json(),
    }


def test_portable_card_is_readable_and_rechecked_before_editing(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "destination"
    with _client(src) as original:
        rel = original.post("/api/timeline/memory/create", json={
            "title": "松塔样品", "body": "按松针长度分组。", "scope": "global",
            "target_type": "fact", "privacy_tier": "shareable",
        }).json()["md_rel_path"]
        complete = _snapshot(original, rel)
    path = dst / "memory" / rel
    path.parent.mkdir(parents=True)
    path.write_bytes((src / "memory" / rel).read_bytes())
    with _client(dst) as imported:
        portable = _snapshot(imported, rel)
        assert portable["detail"]["card"]["binding_missing"]
        # Simulate restoring the complete backup at the same destination.
        complete["index"]["root"] = portable["index"]["root"]
        result = subprocess.run(
            ["node", "-e", _SCRIPT], cwd=Path(__file__).resolve().parents[1] / "extensions/browser",
            input=json.dumps({"html": _render_workbench_html(), "portable": portable, "complete": complete}),
            text=True, capture_output=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        # Send only the confirmed deletion emitted by the UI to the synthetic owner API.
        payload = json.loads(result.stdout)
        assert payload["card_id_or_path"] == rel
        assert payload["expected_sha256"] == portable["detail"]["card"]["sha256"]
        assert imported.request("DELETE", f"{API}/card", json=payload).json()["deleted"]
        assert not path.exists() and (src / "memory" / rel).is_file()


_SCRIPT = r"""
const assert=require("node:assert/strict"), {JSDOM}=require("jsdom");
const {html,portable,complete}=JSON.parse(require("node:fs").readFileSync(0,"utf8"));
const {rel_path:path}=portable.detail.card, writes=[], errors=[];
let data=portable;
const reply=value=>({ok:true,status:200,json:async()=>value,text:async()=>JSON.stringify(value)});
const dom=new JSDOM(html,{
  url:"http://127.0.0.1:8765/#memory",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w){
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.addEventListener("error",e=>errors.push(e.message));
    w.fetch=async(url,options={})=>{
      const endpoint=String(url).split("?")[0], method=options.method||"GET";
      if(endpoint.includes("/md-memory/") && method!=="GET"){
        writes.push([method,endpoint,JSON.parse(options.body)]);
        return reply({deleted:true});
      }
      if(endpoint.endsWith("/md-memory/index")||endpoint.endsWith("/md-memory/status"))return reply(data.index);
      if(endpoint.endsWith("/md-memory/card"))return reply(data.detail);
      if(endpoint.endsWith("/channels/status"))return reply({channels:[]});
      return reply({items:[],total:0});
    };
  },
});
const w=dom.window, tab=w.document.querySelector("#tab-memory");
const find=sel=>tab.querySelector(sel), act=name=>find('[data-ma-action="md-'+name+'"]');
const tick=(ms=25)=>new Promise(resolve=>setTimeout(resolve,ms));
const swap=async snapshot=>{data=snapshot;await w.eval("_maLoadMdIndex()")};
const variant=patch=>{
  const s=structuredClone(complete);
  Object.assign(s.detail.card,patch);
  Object.assign(s.index.groups.user[0],patch);
  s.detail.evidence=[];
  return s;
};
function locked(){
  for(const name of ["start-edit","save-edit","archive-card","approve-card","restore-card","expand-evidence"])
    assert.equal(act(name),null,name);
  assert.ok(!find('[data-mode="editor"],.mdm-ev-box,.mdm-form'));
  assert.ok(act("copy-raw")&&act("reload-index")&&act("delete-card"));
  assert.doesNotMatch(tab.textContent,/已撤回|依据受限|没有关联的原始依据/);
}
(async()=>{
  await tick(250);
  assert.match(find(".mdm-file-flag").textContent,/依据未关联/);
  assert.doesNotMatch(tab.textContent,/写下第一条记忆/);
  find(".mdm-checkline[data-path]").click();
  await tick();
  locked();
  assert.match(find(".mdm-prose").textContent,/按松针长度分组/);
  assert.match(find(".mdm-action-note").textContent,/依据清单.*仍可阅读.*Agent.*完整备份/);
  find('[data-ma-action="md-set-read-mode"][data-value="source"]').click();
  assert.match(find(".mdm-pre").textContent,/requires_evidence: true/);
  w.eval('STATE.lang="en";renderMemory()');
  locked();
  assert.equal(find(".mdm-file-flag").textContent,"Unlinked");
  assert.match(find(".mdm-action-note").textContent,/evidence manifest.*complete backup/);
  assert.equal(act("reload-index").textContent,"Check again");
  await w._maArchiveMdCard(path);
  await w._maSetMdCardStatus(path,"active");
  await w._maSaveMdCardEdit();
  w.eval('STATE.lang="zh";renderMemory()');
  data=complete;
  act("reload-index").click();
  await tick();
  assert.ok(act("start-edit")&&act("archive-card")&&find(".mdm-ev-box"));
  assert.ok(!find(".mdm-file-flag"));
  act("start-edit").click();
  assert.ok(act("save-edit"));
  // New index arrives first, old detail has identical SHA and a previously visible source.
  await swap({index:portable.index,detail:complete.detail});
  locked();
  await swap({index:complete.index,detail:portable.detail});
  locked();
  assert.equal(find(".mdm-file-flag").textContent,"依据未关联");
  await swap(variant({binding_missing:true,status:"needs_review"}));
  locked();
  assert.doesNotMatch(tab.textContent,/待核对|等你确认/);
  const restricted=variant({evidence_withheld:true,agent_visible:false});
  await swap(restricted);
  assert.match(find(".mdm-action-note").textContent,/已撤回或受限/);
  assert.ok(act("archive-card"));
  // SHA, visibility and evidence_withheld do not change here. Only the binding does.
  act("start-edit").click();
  find("#ma_md_ed_body").value="未保存的草稿";
  find("#ma_md_ed_body").dispatchEvent(new w.Event("input",{bubbles:true}));
  await swap(portable);
  assert.ok(act("discard-held")&&!act("save-edit"));
  act("retry-library").click();
  await tick();
  assert.ok(act("discard-held")&&!act("save-edit"));
  data=restricted;
  act("retry-library").click();
  await tick();
  assert.equal(find("#ma_md_ed_body").value,"未保存的草稿");
  w.confirm=()=>true;
  act("cancel-edit").click();
  await swap(variant({expired:true,can_activate:false}));
  assert.match(find(".mdm-file-flag").textContent,/已过期/);
  await swap(variant({evidence_ids:[],evidence_count:0}));
  assert.match(tab.textContent,/没有关联的原始依据/);
  assert.ok(act("start-edit")&&act("archive-card"));
  await swap(variant({status:"needs_review"}));
  assert.ok(act("approve-card")&&act("archive-card"));
  const archived=variant({rel_path:"archive/example.md",status:"archived",agent_visible:false});
  archived.index.groups.archive.push(archived.index.groups.user.pop());
  w.eval('STATE.maMdSelectedPath="archive/example.md"');
  await swap(archived);
  assert.ok(act("restore-card")&&act("start-edit"));
  archived.detail.card.binding_missing=true;
  archived.index.groups.archive[0].binding_missing=true;
  await swap(archived);
  locked();
  w.eval("STATE.maMdSelectedPath="+JSON.stringify(path));
  await swap(portable);
  locked();
  act("delete-card").click();
  assert.ok(act("cancel-delete"));
  act("cancel-delete").click();
  assert.deepEqual(writes,[]);
  act("delete-card").click();
  find('.mdm-action-note--danger [data-ma-action="md-delete-card"]').click();
  await tick();
  assert.equal(writes.length,1);
  assert.deepEqual(writes[0].slice(0,2),["DELETE","/api/v2/md-memory/card"]);
  assert.deepEqual(errors,[]);
  process.stdout.write(JSON.stringify(writes[0][2]));
  w.close();
})().catch(e=>{console.error(e);w.close();process.exitCode=1});
"""
