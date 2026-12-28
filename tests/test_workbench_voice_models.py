"""Offline model installation contracts. No model weights, recordings or network in tests."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors.audio import asr
from context_eval.workbench import create_workbench_app

URL = "/api/channels/voice/asr-models"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    monkeypatch.setenv("RAWMEMORY_UPDATE_CHECK_DISABLED", "1")
    monkeypatch.delenv("CONTEXT_HUB_MODELS_DIR", raising=False)
    app = create_workbench_app(
        tmp_path / "data", enable_plugin_scheduler=False, allow_collector_probes=False
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        yield c


def _finished(client):
    for _ in range(300):
        status = client.get(URL).json()
        if not status["running"]:
            return status
        time.sleep(0.01)
    pytest.fail("download thread did not stop")


def _archive():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tar:
        for name in ["model.int8.onnx", "tokens.txt", "../outside", "unneeded.py"]:
            entry = tarfile.TarInfo(f"{asr.SENSEVOICE_DIR_NAME}/{name}")
            entry.size = 3
            tar.addfile(entry, io.BytesIO(b"abc"))
    return buf.getvalue()


def test_no_implicit_install_and_reject_custom_locations(client, tmp_path, monkeypatch):
    monkeypatch.setattr(asr.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("network"))
    status = client.get(URL).json()
    assert not status["running"] and not status["ready"]
    assert Path(status["models_dir"]) == tmp_path / "data" / "models"
    assert status["estimated_bytes"] == asr.SENSEVOICE_BYTES + asr.VAD_BYTES
    for body in [{"url": "https://example.test"}, {"path": "unsafe"}, {"model": "other"}]:
        assert client.post(URL + "/download", json=body).status_code == 422
    for origin in ("https://example.test", "null", "chrome-extension://" + "a" * 32):
        assert client.post(URL + "/download", json={}, headers={"Origin": origin}).status_code == 403
    assert client.post(URL + "/download", json={"model": "speaker"}).json()["stage"] == "failed"
    assert not Path(status["models_dir"]).exists()


def test_cancel_single_flight_and_retry_with_verified_archive(client, tmp_path, monkeypatch):
    calls = []
    entered = threading.Event()
    release = threading.Event()
    archive = _archive()
    monkeypatch.setattr(asr, "SENSEVOICE_SHA256", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(asr, "VAD_SHA256", hashlib.sha256(b"vad").hexdigest())
    monkeypatch.setattr(asr.speaker_turns, "MODEL_SHA256", hashlib.sha256(b"opt").hexdigest())
    data = {asr.SENSEVOICE_ARCHIVE_URL: archive, asr.SILERO_VAD_URL: b"vad", asr.speaker_turns.MODEL_URL: b"opt"}

    def fetch(req, timeout):
        calls.append(req.full_url)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return io.BytesIO(data[req.full_url])

    monkeypatch.setattr(asr.urllib.request, "urlopen", fetch)
    root = tmp_path / "data" / "models"
    try:
        first = client.post(URL + "/download", json={}).json()
        assert first["running"] and entered.wait(2)
        assert client.post(URL + "/download", json={}).json()["running"]
        assert client.get(URL).json()["stage"] == "sensevoice"
        assert client.get("/api/channels/voice/icloud-policy").status_code == 200
        assert client.post(URL + "/cancel", json={}).json()["stage"] == "cancelling"
    finally:
        release.set()
    assert _finished(client)["stage"] == "cancelled"
    assert not list(root.iterdir()) and len(calls) == 1
    client.post(URL + "/download", json={})
    status = _finished(client)
    assert status["stage"] == "complete" and status["percent"] == 100
    assert status["sensevoice_ready"] and status["silero_vad_ready"]
    assert status["ready"] == status["sherpa_onnx_installed"]
    assert not status["speaker_model_present"] and len(calls) == 3
    assert {f.name for f in root.rglob("*") if f.is_file()} == {"silero_vad.onnx", "tokens.txt", "model.int8.onnx"}
    client.post(URL + "/download", json={"model": "speaker"})
    assert _finished(client)["speaker_model_present"]
    assert calls[-1] == asr.speaker_turns.MODEL_URL
    client.post(URL + "/download", json={})
    assert len(calls) == 4


def test_digest_error_preserves_existing_model_and_redacts(client, tmp_path, monkeypatch):
    root = tmp_path / "data" / "models"
    model = root / asr.SENSEVOICE_DIR_NAME
    model.mkdir(parents=True)
    for name in ("model.int8.onnx", "tokens.txt"):
        (model / name).write_bytes(b"local")
    monkeypatch.setattr(asr.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"broken"))
    client.post(URL + "/download", json={})
    state = _finished(client)
    assert state["stage"] == "failed" and "校验" in state["error"]
    assert not state["ready"] and state["sensevoice_ready"]
    assert list(root.iterdir()) == [model] and (model / "model.int8.onnx").read_bytes() == b"local"

    def fail(*args, **kwargs):
        raise OSError("do-not-echo")

    monkeypatch.setattr(asr.urllib.request, "urlopen", fail)
    client.post(URL + "/download", json={})
    failed = _finished(client)
    assert failed["stage"] == "failed" and "do-not-echo" not in failed["error"]
    assert list(root.iterdir()) == [model]


def test_failed_pair_is_not_published_and_retry_preserves_partial_files(client, tmp_path, monkeypatch):
    root = tmp_path / "data" / "models"
    model = root / asr.SENSEVOICE_DIR_NAME
    model.mkdir(parents=True)
    (model / "tokens.txt").write_bytes(b"previous")
    (model / "model.int8.onnx").touch()
    (root / "silero_vad.onnx").touch()
    assert not client.get(URL).json()["sensevoice_ready"]
    archive = _archive()
    monkeypatch.setattr(asr, "SENSEVOICE_SHA256", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(asr.urllib.request, "urlopen", lambda req, **_: io.BytesIO(
        archive if req.full_url == asr.SENSEVOICE_ARCHIVE_URL else b"vad"
    ))
    client.post(URL + "/download", json={})
    assert _finished(client)["stage"] == "failed"
    assert not (model / "model.int8.onnx").read_bytes()
    assert (model / "tokens.txt").read_bytes() == b"previous"
    monkeypatch.setattr(asr, "VAD_SHA256", hashlib.sha256(b"vad").hexdigest())
    client.post(URL + "/download", json={})
    status = _finished(client)
    assert status["sensevoice_ready"] and status["silero_vad_ready"]
    assert (next(root.glob(".asr-*-previous")) / "tokens.txt").read_bytes() == b"previous"


def test_voice_install_modal_jsdom(tmp_path, client):
    html = tmp_path / "workbench.html"
    html.write_text(client.get("/").text)
    script = tmp_path / "models.cjs"
    script.write_text(r"""
const assert = require("node:assert/strict");
const {JSDOM} = require("jsdom");
const html = require("node:fs").readFileSync(process.argv[2], "utf8");
const base = "/api/channels/voice/asr-models";
let posts = [], reads = 0, hold, blocked = false;
const state = {running:false, ready:false, stage:"idle", estimated_bytes:163646737, sherpa_onnx_installed:true};
const channels = {channels:[{source:"voice", enabled:true, collector_name:"audio"}], doctors:{}};
const dom = new JSDOM(html,{
  url:"http://127.0.0.1:8765/#warehouse",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w) {
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.fetch=async (url,opts={})=>{
      let data = url.includes("/api/channels") ? channels : {};
      if(url.includes("/api/channels/warehouse")) data={sources:[]};
      if(url.startsWith(base)) {
        if(opts.method==="POST"){
          posts.push([url,JSON.parse(opts.body)]);
          if(url.endsWith("/cancel")) Object.assign(state,{running:false,stage:"cancelled"});
          else Object.assign(state,{running:true,stage:"sensevoice",percent:42,bytes_downloaded:68000000,total_bytes:163646737});
        } else reads++;
        data = {...state};
        if(blocked) await new Promise(resolve=>{hold=resolve});
      }
      return {ok:true,json:async()=>data,text:async()=>""};
    };
  }
});
const w=dom.window, doc=w.document;
const wait=(ms=60)=>new Promise(r=>setTimeout(r,ms));
const panel=()=>doc.getElementById("whVoiceModels");
const button=act=>panel().querySelector('[data-wh-cfg-action="asr-'+act+'"]');
(async()=>{
  await wait();
  w.openWarehouseConfig("voice"); await wait();
  assert.match(panel().textContent,/一键下载离线模型/);
  assert.equal(posts.length,0);
  button("download").click(); await wait();
  assert.equal(panel().querySelector("progress").value,42);
  button("cancel").click(); await wait();
  assert.match(panel().textContent,/已取消下载/);
  button("download").click(); await wait();
  Object.assign(state,{stage:"failed",running:false,error:"校验失败 <img src=x>"});
  await wait(800);
  assert.match(panel().textContent,/校验失败/);
  assert.equal(panel().querySelector("img"), null);
  button("download").click(); await wait();
  Object.assign(state,{ready:true,running:false,estimated_bytes:0,stage:"complete",speaker_bytes:39593762});
  await wait(800);
  assert.match(panel().textContent,/离线转写已就绪/);
  assert.equal(button("download"),null);
  assert.equal(posts.length,4);
  assert(posts.every(([url,body])=>!body.model));
  button("speaker").click(); await wait();
  assert.equal(posts[4][1].model,"speaker");
  w.closeWarehouseConfig();
  const before=reads;
  await wait(800);
  assert.equal(reads,before);
  blocked=true;
  w.openWarehouseConfig("voice"); await wait();
  w.closeWarehouseConfig();
  blocked=false;
  Object.assign(state,{ready:false,running:false,stage:"idle",estimated_bytes:163646737});
  w.openWarehouseConfig("voice"); await wait();
  hold(); await wait();
  assert(button("download"));
  w.close();
  process.exit(0);
})().catch(e=>{console.error(e);process.exit(1)});
""")
    repo = Path(__file__).resolve().parents[1]
    modules = repo / "extensions/browser/node_modules"
    if not (modules / "jsdom").exists():
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], text=True, cwd=repo
        ).strip()
        modules = (repo / common).resolve().parent / "extensions/browser/node_modules"
    run = subprocess.run(
        ["node", str(script), str(html)], env={**os.environ, "NODE_PATH": str(modules)},
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert run.returncode == 0, run.stderr
