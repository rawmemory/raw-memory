"""Run the installed Codex CLI against an isolated, scripted loopback provider.

Exercises native thread selection, Workbench approval, receipt verification and
replay suppression. No login, existing sessions or model inference are needed.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from try_work_inventory import POSTER, create_trial

from context_collectors.ai_chat.parsers import parse_codex_file
from context_eval import codex_resume
from context_hub.session_host import marker

ANSWER = "Do Herons Follow the Moon?"
ORIGIN = "http://127.0.0.1:8741"


def _events(index: int) -> bytes:
    text = (POSTER[0][1], POSTER[1][1], ANSWER)[index]
    item = {
        "type": "message",
        "id": f"msg_{index}",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
        "phase": "final_answer",
        "status": "completed",
    }
    result = {
        "id": f"resp_{index}",
        "object": "response",
        "created_at": 1760000000,
        "model": "gpt-5",
        "status": "completed",
        "output": [item],
    }
    frames = [
        ("response.created", {"response": {**result, "status": "in_progress", "output": []}}),
        ("response.output_item.added", {"item": {**item, "status": "in_progress", "content": []}}),
        ("response.output_text.delta", {"item_id": item["id"], "delta": text, "content_index": 0}),
        ("response.output_item.done", {"item": item}),
        ("response.completed", {"response": result}),
    ]
    stream = ""
    for i, (name, data) in enumerate(frames):
        event = {"type": name, "sequence_number": i, "output_index": 0, **data}
        stream += f"event: {name}\ndata: {json.dumps(event)}\n\n"
    return stream.encode()


def _handler(inputs: list[str]):
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if (
                self.path != "/v1/responses"
                or self.headers.get("Authorization")
                or len(inputs) >= 3
                or not 0 < length < 2_000_000
            ):
                return self.send_error(400)
            request = json.loads(self.rfile.read(length))
            # Some CLI versions include a built-in user clarification action.
            # Our fixture emits only a text reply, never a tool request.
            tools = {t.get("name", t.get("type")) for t in request.get("tools", [])}
            if tools - {"message_user"}:
                return self.send_error(400)
            data = _events(len(inputs))
            inputs.append(json.dumps(request["input"], ensure_ascii=False))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Fixture


def _seed(root: Path, executable: str) -> list[Path]:
    workspace = root / "workspace"
    workspace.mkdir(mode=0o700)
    sessions = root / "codex" / "sessions"
    paths = []
    for prompt, _ in POSTER:
        result = subprocess.run(
            [executable, *codex_resume._TEXT_ARGS, "--thread-source", "user", "-"],
            cwd=workspace,
            input=prompt,
            text=True,
            timeout=20,
            capture_output=True,
        )
        if result.returncode:
            raise RuntimeError("Codex failed to create a local fixture thread")
        sid = json.loads(result.stdout.splitlines()[0])["thread_id"]
        (path,) = sessions.glob(f"*/*/*/rollout-*-{sid}.jsonl")
        paths.append(path)
    (root / "sample.txt").write_text("".join(f"{p.relative_to(sessions)}\n" for p in paths))
    return paths


def _exercise(root: Path, paths: list[Path], inputs: list[str]):
    key = secrets.token_urlsafe(32)
    headers = {"Origin": ORIGIN, "X-Raw-Memory-Workbench": "todos", "X-Local-Trial": key}
    app = create_trial(root, key, poster=root)
    try:
        with TestClient(app, base_url=ORIGIN, headers=headers) as client:
            (task,) = client.get("/api/todos").raise_for_status().json()["items"]
            url = f"/api/todos/{task['id']}"
            view = client.get(url).raise_for_status().json()
            (target,) = [t for t in view["targets"]["items"] if t["mode"] == "original"]
            select = {"handle": target["handle"], "version": task["version"]}
            preview = client.post(url + "/preview", json=select).raise_for_status().json()
            assert len(inputs) == 2 and preview["target"]["session_id"] == paths[0].stem[-36:]
            ticket = {k: preview[k] for k in ("token", "dispatch")}
            assert (
                client.post(url + "/confirm", json={**ticket, "approved": False}).status_code == 422
            )
            for _ in range(2):
                client.post(url + "/confirm", json={**ticket, "approved": True}).raise_for_status()
            deadline = time.monotonic() + 20
            while True:
                view = client.get(url).raise_for_status().json()
                (attempt,) = view["attempts"]
                if attempt["status"] not in ("sent", "accepted", "running"):
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("No final receipt for the synthetic continuation")
                time.sleep(0.05)
            assert (
                view["status"] == "review" and attempt["accepted"] and attempt["artifact"] == ANSWER
            )
            assert (
                attempt["thread"] == paths[0].stem[-36:]
                and attempt["dispatch"] == ticket["dispatch"]
            )
            assert len(inputs) == 3 and marker(ticket["dispatch"]) in inputs[2]
            assert "Herons Follow the Moon" in inputs[2] and "只保留第二条" in inputs[2]
            assert "回答 OK" not in inputs[2]
            client.post(
                url + "/action", json={"op": "done", "version": view["version"]}
            ).raise_for_status()
            client.post("/api/todos/scan", json={"restart": True}).raise_for_status()
    finally:
        app.state.board.hub.close()

    # Reopening the original sample must recover one approved task. A
    # reimport of the new native turn must never create more owner messages.
    for path in paths:
        assert len(parse_codex_file(path, project="湿地展板")) == 2
    app = create_trial(root, key, poster=root)
    try:
        with TestClient(app, base_url=ORIGIN, headers=headers) as client:
            (history,) = client.get("/api/todos?history=true").raise_for_status().json()["items"]
            assert history["id"] == task["id"] and history["status"] == "done"
            (attempt,) = client.get(url).raise_for_status().json()["attempts"]
            assert attempt["status"] == "approved" and attempt["artifact"] == ANSWER
            assert len(inputs) == 3
    finally:
        app.state.board.hub.close()


def main():
    binary = shutil.which("codex")
    if not binary or os.name != "posix" or not __debug__:
        raise SystemExit("Requires a POSIX Codex CLI and enabled Python assertions")
    inputs: list[str] = []
    with (
        tempfile.TemporaryDirectory(prefix="rm-codex-smoke-") as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), _handler(inputs)) as server,
    ):
        root = Path(tmp).resolve()
        (root / "codex").mkdir(mode=0o700)
        env = {
            "HOME": str(root),
            "TMPDIR": str(root),
            "CODEX_HOME": str(root / "codex"),
            "PATH": f"{Path(binary).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
            "NO_PROXY": "127.0.0.1,localhost",
            **{k: "http://127.0.0.1:1" for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")},
        }
        provider = (
            'model_providers.fixture={name="Offline", '
            f'base_url="http://127.0.0.1:{server.server_port}/v1", '
            'wire_api="responses", request_max_retries=0, stream_max_retries=0}'
        )
        args = (
            *codex_resume._TEXT_ARGS,
            "--model",
            "gpt-5",
            "-c",
            'model_provider="fixture"',
            "-c",
            provider,
            "-c",
            'cli_auth_credentials_store="file"',
            "-c",
            "analytics.enabled=false",
            "-c",
            "feedback.enabled=false",
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(codex_resume, "_TEXT_ARGS", args),
            ):
                paths = _seed(root, binary)
                _exercise(root, paths, inputs)
        finally:
            server.shutdown()
            thread.join()
    print(
        "PASS · loopback fixture · 2 native threads · 1 approved original-thread result · 0 replays"
    )


if __name__ == "__main__":
    main()
