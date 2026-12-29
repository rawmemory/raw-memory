"""The owner CLI does not write without a fresh, same-scope preview."""
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from context_hub.store import HubStore


def test_fts_cli_preview_repair_repeat_and_remote_refusal(tmp_path):
    root = tmp_path.resolve()
    at = 1700000000000
    with closing(HubStore(root)) as hub:
        hub.ingest_event({
            "id": "ev_trial", "source": "notes.manual", "kind": "note", "t_start": at,
            "actor": "owner", "content": {"text": "WillowNeedle"},
            "provenance": {"connector": "fixture", "source_id": "sample"},
            "privacy": {"tier": "shareable"},
        })
        with hub._tx(True) as db:
            db.execute("UPDATE raw_fts SET tokens='oldversion'")

    def run(*options, remote=False, code=0):
        base = [str(Path(sys.executable).parent / "raw-collectors"), "--data-dir", str(root)]
        if remote:
            base.extend(["--hub-url", "http://127.0.0.1:1"])
        cmd = base + ["repair-fts", "--source", "notes.manual", "--connector", "fixture",
                      "--since-ms", str(at), "--through-ms", str(at + 1), *options]
        output = subprocess.run(cmd, timeout=30, capture_output=True, text=True)
        assert output.returncode == code, (output.stdout, output.stderr)
        assert not output.stderr and "WillowNeedle" not in output.stdout and "ev_trial" not in output.stdout
        return json.loads(output.stdout)

    preview = run()
    assert preview["status"] == "preview" and preview["eligible"] == 1
    digest = preview["confirmation"]
    assert run("--confirm", digest, remote=True, code=2)["status"] == "local_only"
    assert run("--confirm", "0" * 64, code=2)["status"] == "stale_plan"
    assert run() == preview
    assert run("--confirm", digest) == {"status": "repaired", "repaired": 1}
    assert run()["status"] == "clean"
    assert run("--confirm", digest, code=2)["status"] == "stale_plan"
    with closing(HubStore(root, read_only=True)) as hub:
        assert hub.list_raw(q="WillowNeedle", agent=True)[0]["id"] == "ev_trial"
