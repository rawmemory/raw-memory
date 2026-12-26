"""Local Workbench trial. Does not install an app or start collectors."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import tempfile
import threading
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import TypeAdapter, ValidationError

from context_collectors.ai_chat.parsers import parse_codex_file
from context_eval import workbench_todos
from context_eval.codex_resume import CodexResume
from context_eval.security import LocalhostSecurityMiddleware
from context_hub.context_snapshot import ReadSource
from context_hub.models import now_ms
from context_hub.session_host import Anchor, Receipt, Target, Unavailable
from context_hub.store import HubStore
from context_hub.todo_board import TodoBoard
from context_hub.todo_dispatch import Handoffs
from context_hub.todo_model import BoardFile, Lead
from context_hub.todo_routing import indexed_anchor


class ScratchBoard(TodoBoard):
    def __init__(self, hub: ReadSource, scratch: Path):
        super().__init__(hub)
        self.file = BoardFile(scratch)
        self.scratch = scratch.resolve()

    def _writable(self):
        if self.file.folder.resolve().parent != self.scratch or not self.hub.read_only:
            raise Unavailable("restricted")

    def scan(self, *, pages=4, limit=250, restart=False):
        return super().scan(pages=pages, limit=limit, restart=restart or not self.file.read().more)

    def detail(self, task_id, *, task=None):
        with self.hub.read_snapshot() as conn:
            view = super().detail(task_id, task=task)
            if view["status"] == "agent" and view["can_dispatch"]:
                # No credentials, session files, messages or host calls in personal replay.
                try:
                    indexed_anchor(
                        conn, view["project"], view["anchor_id"],
                        provider=CodexResume.provider, connector=CodexResume.connector,
                    )
                    view["original_check"] = "indexed"
                except Unavailable as exc:
                    view["original_check"] = str(exc)
            return dict(view, can_dispatch=False)

    def listing(self, *, history=False):
        result = super().listing(history=history)
        for item in result["items"]:
            item["can_dispatch"] = False
        return result


class Example:
    provider = "fixture"
    connector = "chat-history/fixture"

    def new_anchor(self, project):
        return Anchor(
            self.provider, self.connector, "", "/sample/new", "local", project, "isolated"
        )

    def prepare(self, anchor, *, fresh=False):
        return Target(anchor, fresh, "example-1", "本机模拟")

    def deliver(self, target, dispatch, prompt, progress):
        thread = target.thread or "sample-new"
        if not (progress("accepted", thread) and progress("running", thread)):
            return Receipt(dispatch, thread, "blocked", True, "evidence_changed")
        if all(word in prompt for word in ("POND-87", "第二条", "问句")) and (
            thread == "paper-A" or "Herons Follow the Moon" in prompt
        ):
            return Receipt(
                dispatch, thread, "returned", True, artifact="Do Herons Follow the Moon?"
            )
        return Receipt(dispatch, thread, "blocked", True, "needs_input")

    def reconcile(self, anchor, dispatch, prompt_hash):
        raise Unavailable("host_unavailable")


def demonstration(root: Path) -> TodoBoard:
    hub = HubStore(root)
    sample = [
        ("proof-A", "user", "OAK-25 我来周五提交校样。"),
        ("proof-B", "user", "OAK-25 改为等新版样书。"),
        ("layout-A", "user", "排版为什么还会溢出？"),
        ("layout-B", "user", "排版为什么还会溢出？"),
        ("print-A", "user", "MAP-26 我负责准备地图。"),
        ("print-B", "user", "MAP-26 取消这个任务。"),
        ("paper-C", "user", "另一套海报仍在讨论中。"),
        ("paper-C", "user", "纸张颜色为什么还偏暗？"),
        ("paper-C", "assistant", "可以先比对打样记录。"),
        ("paper-A", "user", "POND-87 请你写三条湿地展览的英文标题。"),
        (
            "paper-A",
            "assistant",
            "Morning over the Marsh\nHerons Follow the Moon\nLight on Silver Reeds",
        ),
        ("paper-B", "user", "POND-87 只保留第二条，把它改成英文疑问句。"),
        ("paper-stock", "user", "REED-36 请你核对展板的纸张报价。"),
        ("paper-stock", "assistant", "两款纸的差价是 60 元。需要你确认用哑光纸还是棉纸。"),
        ("map-review", "user", "FIR-75 请你准备折页地图的插图。"),
        ("map-review", "assistant", "当前阻塞，缺少第三幅插图的使用许可。"),
        ("paper-proof", "user", "REED-41 请你列出现场打样要核对的细节。"),
        ("paper-proof", "assistant", "我已完成打样清单。请逐项核对出血位、字号和装订顺序。"),
    ]
    for i, (session, role, text) in enumerate(sample):
        paper = session.startswith("paper")
        hub.ingest_event(
            {
                "id": f"ev_sample_{i}",
                "source": "ai_chat",
                "kind": "chat_turn",
                "actor": "self" if role == "user" else "writer",
                "device_id": "local",
                "project": "湿地展板" if paper else "松林画册",
                "t_start": now_ms() - (len(sample) - i) * 1800000,
                "context": {
                    "session_id": session,
                    "provider": Example.provider,
                    "role": role,
                    "cwd": "/sample/poster" if paper else "/sample/books",
                    "origin": "user",
                    "turn_index": i,
                },
                "content": {"title": "纸城" if paper else "松林", "text": text},
                "privacy": {"tier": "shareable"},
                "provenance": {"connector": Example.connector, "source_id": f"{session}:{i}"},
            }
        )
    board = TodoBoard(hub)
    while board.scan()["more"]:
        pass
    return board


_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Raw Memory · 事项试用</title><link rel="stylesheet" href="/style.css"></head>
<body><header class="trial"><strong>Raw Memory</strong><span>NOTICE</span></header>
<main id="tab-todos" class="view flush" data-trial="MODE"></main>
<script src="/trial.js"></script></body></html>"""

_STYLE = """
body { display:flex; flex-direction:column; height:100dvh; overflow:hidden; padding:0 12px; }
.trial { display:flex; align-items:baseline; column-gap:16px; flex-wrap:wrap;
  border-bottom:1px solid var(--border); padding:10px 12px; font-size:13px; }
.trial span { font-size:12px; color:var(--muted); }
#tab-todos.view { display:flex; flex:1; flex-direction:column; overflow:hidden; padding-right:0; }
@media(max-width:640px){body{padding:0 6px;} .trial{padding:6px 8px;} .trial strong{display:none;}}
"""

_BOOT = """
const STATE={tab:"todos"};
const esc = value => {
  const el = document.createElement("div");
  el.textContent=String(value ?? "");
  return el.innerHTML.replaceAll('"',"&quot;").replaceAll("'","&#39;");
};
const stripMarkdownForPreview = (text,n) => text.length>n ? text.slice(0,n)+"…" : text;
"""


POSTER = (
    (
        "POND-87 请你写三条湿地展览的英文标题。请分行列出 Morning over the Marsh / "
        "Herons Follow the Moon / Light on Silver Reeds。只输出这些标题并按分隔符换行，无需调用工具。",
        "Morning over the Marsh\nHerons Follow the Moon\nLight on Silver Reeds",
    ),
    ("POND-87 只保留第二条，把它改成英文疑问句。本轮先确认收到，回答 OK 即可，禁止调用工具。", "OK"),
)


def poster_example(folder: Path) -> Handoffs:
    """Accept only the two exact fictional threads, with a dedicated workspace.

    Never start a session at launch. Retain the test board across restarts so a
    late or interrupted result cannot be mistaken for a fresh task.
    """
    folder = folder.resolve()
    workspace = folder / "workspace"
    manifest = folder / "sample.txt"
    data = folder / "local-board"
    if (
        not workspace.is_dir()
        or any(workspace.iterdir())
        or not manifest.is_file()
        or any(p.is_symlink() for p in (data, manifest, workspace, data / "hub.sqlite3"))
    ):
        raise ValueError("Expected an isolated poster fixture")
    paths = manifest.read_text().splitlines()
    sessions = CodexResume().home / "sessions"
    if len(paths) != 2 or paths[0] == paths[1] or sessions.is_symlink():
        raise ValueError("Expected two different poster threads")
    records = []
    for name, texts in zip(paths, POSTER, strict=True):
        path = sessions / name
        if not path.is_relative_to(sessions) or path.resolve() != path or path.suffix != ".jsonl":
            raise ValueError("Invalid poster thread path")
        rows = parse_codex_file(path, project="湿地展板")
        if len(rows) != 2:
            raise ValueError("The example has changed")
        # A signed-in tester can start these two scripted examples with
        # 'codex exec --thread-source user'. The production collector rightly
        # treats every exec prompt as automation, never a personal commitment.
        # Only the exact fictional turns in this disposable fixture can stand
        # in for an owner, and only after verifying the native main thread.
        sid = rows[0].context.get("session_id")
        with path.open("rb") as fp:
            record = json.loads(fp.readline(1024 * 1024))
        meta = record.get("payload") if isinstance(record, dict) else None
        if (
            not isinstance(meta, dict)
            or record.get("type") != "session_meta"
            or not sid
            or meta.get("id") != sid
            or meta.get("cwd") != str(workspace)
            or meta.get("parent_thread_id")
            or meta.get("agent_path")
            or meta.get("source") not in ("cli", "desktop", "vscode", "exec")
            or meta.get("thread_source") not in (None, "user")
            or not path.name.endswith(f"-{sid}.jsonl")
        ):
            raise ValueError("Invalid poster thread identity")
        scripted = meta.get("source") == "exec" and meta.get("thread_source") == "user"
        for row, role, text in zip(rows, ("user", "assistant"), texts, strict=True):
            if (
                row.context.get("role") != role
                or row.content.get("text") != text
                or row.context.get("cwd") != str(workspace)
                or row.context.get("session_id") != sid
                or row.context.get("origin") != ("automation" if scripted else "user")
                or row.context.get("parent_session_id")
                or row.context.get("is_subagent")
            ):
                raise ValueError("Cannot use a non-example thread")
            if scripted:
                row.context["origin"] = "user"
                if role == "user":
                    row.actor = "self"
            row.privacy.tier = "shareable"
            records.append(row)
    if (
        records[0].context["session_id"] == records[2].context["session_id"]
        or not records[0].t_start < records[2].t_start
    ):
        raise ValueError("Invalid sample sequence")
    hub = HubStore(data)
    with hub.batch_write():
        for row in records:
            hub.ingest_event(row)
    service = workbench_todos.service(hub)
    while service.todos.scan()["more"]:
        pass
    return service


def create_trial(
    scratch: Path,
    key: str,
    source: Path | None = None,
    *,
    hints: tuple[Lead, ...] = (),
    poster: Path | None = None,
) -> FastAPI:
    if poster and (source or hints):
        raise ValueError("Real dispatch and personal replay are mutually exclusive")
    if poster:
        service = poster_example(poster)
        mode = "poster"
        notice = "真实 Codex 会话 · 虚构海报任务。确认发送后会调用模型并保留结果。"
    else:
        board = ScratchBoard(ReadSource(source), scratch) if source else demonstration(scratch)
        service = Handoffs(board, Example())
        mode = "local" if source else "demo"
        notice = (
            "本机回放 · 来源只读，已关闭派发。退出服务后清除试用修改。"
            if source
            else "本机演练 · 虚构资料，模拟派发。打开 POND-87 后点「预览交接」。"
        )
    if not key:
        raise ValueError("Missing local trial key")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.board = service.todos
    app.include_router(
        workbench_todos.build_todo_router(service, hints=hints, source_checks=source is not None)
    )
    assets = Path(workbench_todos.__file__).with_name("workbench_assets")

    @app.middleware("http")
    async def private(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/"):
            header = request.headers.get("X-Local-Trial", "")
            if not secrets.compare_digest(header.encode(), key.encode()):
                return Response(status_code=403)
            if source and path.rstrip("/").split("/")[-1] in {
                "targets",
                "preview",
                "confirm",
                "discard",
                "reconcile",
            }:
                return Response(status_code=403)
        out = await call_next(request)
        out.headers["Cache-Control"] = "no-store"
        out.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'none'; "
            "object-src 'none'; base-uri 'none'; img-src 'self' data:;"
        )
        out.headers["Referrer-Policy"] = "no-referrer"
        out.headers["X-Content-Type-Options"] = "nosniff"
        return out

    app.add_middleware(LocalhostSecurityMiddleware)

    @app.get("/")
    def index():
        return HTMLResponse(_HTML.replace("NOTICE", notice).replace("MODE", mode))

    @app.get("/style.css")
    def style():
        return Response((assets / "workbench.css").read_text() + _STYLE, media_type="text/css")

    @app.get("/trial.js")
    def script():
        code = _BOOT + (assets / "todos.js").read_text() + "\nwindow.openWorkInventory();"
        return Response(code, media_type="text/javascript")

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--source-dir", type=Path, help="Local hub data directory (read-only)")
    group.add_argument(
        "--poster-dir", type=Path, help="Real Codex demo with two pre-existing fictional sessions"
    )
    parser.add_argument(
        "--review-pins", type=Path, help="Optional independent evidence pins for local review"
    )
    parser.add_argument(
        "--open", action="store_true", help="Open this trial in the default browser"
    )
    args = parser.parse_args()
    os.umask(0o077)
    hints = ()
    if args.review_pins:
        try:
            if not args.source_dir or args.review_pins.stat().st_size > 16 * 1024 * 1024:
                raise ValueError
            hints = TypeAdapter(tuple[Lead, ...]).validate_json(args.review_pins.read_bytes())
            if any(x.reason != "independent" for x in hints):
                raise ValueError
        except (OSError, ValueError, ValidationError):
            parser.error("Cannot read independent pins for this local replay")
    with tempfile.TemporaryDirectory(prefix="rm-trial-") as tmp, socket.socket() as sock:
        key = secrets.token_urlsafe(32)
        # macOS commonly spells the OS temp root through a /var symlink.
        # Canonicalize only our newly created scratch directory. Keep the
        # archive checks strict for all owner-supplied paths.
        scratch = Path(tmp).resolve(strict=True)
        app = create_trial(scratch, key, args.source_dir, hints=hints, poster=args.poster_dir)
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/#{key}"
        print("仅本机可用。按 Ctrl+C 结束试用。", flush=True)
        # A per-launch fragment is never sent in URLs or access logs.
        config = uvicorn.Config(app, log_level="warning", access_log=False)
        if args.open:

            def launch():
                if not webbrowser.open(url):
                    print(url, flush=True)

            threading.Timer(0.6, launch).start()
        else:
            print(url, flush=True)
        try:
            uvicorn.Server(config).run(sockets=[sock])
        except KeyboardInterrupt:
            pass
        finally:
            app.state.board.hub.close()


if __name__ == "__main__":
    main()
