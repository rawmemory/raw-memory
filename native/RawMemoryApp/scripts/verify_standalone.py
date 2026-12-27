"""Mount a local preview read-only and exercise its own engine in a disposable home."""

import hashlib
import http.client
import json
import plistlib
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REQUIRED_ENTITLEMENTS = (
    "com.apple.security.personal-information.calendars",
    "com.apple.security.automation.apple-events",
)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_empty_hub(data):
    db = sqlite3.connect((data / "hub.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        count = db.execute("select count(*) from raw_events").fetchone()[0]
        check(count == 0, "Empty Workbench should have zero events")
    finally:
        db.close()


def check_native(app):
    """Never pass an unknown flag to an older build that might open its normal UI."""
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    check(
        info.get("RawMemoryEmbeddedEngine") is True
        and info.get("RawMemoryInstallationCheck") == 1
        and info.get("CFBundleIdentifier") in {
            "app.rawmemory.desktop.preview", "app.rawmemory.desktop.standalone"
        },
        "No isolated native installation check in this build",
    )
    with tempfile.TemporaryDirectory(prefix="raw-memory-check-", dir=app.parent.parent) as tmp:
        home = Path(tmp).resolve()
        result = subprocess.run(
            [app / "Contents/MacOS/RawMemoryApp", "--verify-standalone"],
            env={
                "HOME": str(home), "CFFIXED_USER_HOME": str(home),
                "TMPDIR": str(home), "PATH": "/nonexistent",
            },
            cwd=home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=75, check=True,
        )
        marker = re.fullmatch(rb"RAW_MEMORY_NATIVE_CHECK_OK (\d+)", result.stdout.strip())
        check(marker and 1024 < int(marker[1]) < 65536 and int(marker[1]) != 8765,
              "Native installation check did not return an isolated port")
        data = home / ".local/share/context-hub-v2"
        check_empty_hub(data)
        check(not list(data.glob("logs/collector*")), "Unexpected collector")
        check(not (home / ".codex").exists(), "Unexpected Codex change")
        check(not (home / "Library/LaunchAgents").exists(), "Unexpected launch agent")
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", int(marker[1])))
    print("Native bootstrap, occupied port, manual mode, pulse, channel status and shutdown passed")


def check_workbench_views(port):
    def read(path):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read()
            check(response.status == 200 and body, f"Missing Workbench resource {path}")
            return body
        finally:
            connection.close()

    native = read("/?native=1")
    modular = read("/?native=1&modular=true")
    assets = set(re.findall(rb'(?:href|src)="(/assets/[a-zA-Z0-9_.-]+)"', modular))
    check({b"/assets/workbench.css", b"/assets/core.js", b"/assets/onboarding.js"} <= assets,
          "Missing first-run assets")
    for asset in sorted(assets):
        content = read(asset.decode())
        check(content in native, "Native Workbench did not inline a bundled asset")
    doctors = json.loads(read("/api/channels/status?refresh=true"))["doctors"]
    check(doctors.get("window") and all(d.get("collection_disabled") for d in doctors.values()),
          "Passive first launch should skip all collector probes")
    print(f"Native shell, {len(assets)} local assets and passive diagnostics verified")


def check_workbench(bin_dir, home, env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    data = home / ".local/share/context-hub-v2"
    command = [
        bin_dir / "python3.12",
        "-IBu",
        "-m",
        "context_eval.desktop_setup",
        "workbench",
        "--port",
        str(port),
    ]
    proc = subprocess.Popen(command, cwd=home, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            check(proc.poll() is None, "Workbench exited on startup")
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                connection.request("GET", "/api/v2/health")
                result = json.loads(connection.getresponse().read())
                check(
                    result["status"] == "ok" and result["pid"] == proc.pid
                    and result["engine_host_mode"] == "app-owned"
                    and result["service"] == "raw-memory-workbench",
                    "Unexpected service",
                )
                check(Path(result["data_dir"]).resolve() == data, "Unexpected Hub")
                break
            except ConnectionRefusedError:
                time.sleep(0.15)
            finally:
                connection.close()
        else:
            raise TimeoutError("Workbench not ready")
        check_workbench_views(port)
        check_empty_hub(data)
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    check(not (home / "Library/LaunchAgents").exists(), "Unexpected launch agent")
    print("Manual Workbench started with no raw events or LaunchAgents")


def check_engine(app, home):
    check_native(app)
    bin_dir = app / "Contents/Resources/runtime/bin"
    env = {
        "HOME": str(home),
        "PATH": "/nonexistent",
        "TMPDIR": str(home),
        "RAWMEMORY_UPDATE_CHECK_DISABLED": "1",
        "RAWMEMORY_TELEMETRY_DISABLED": "1",
        "RAW_MEMORY_NATIVE_HOST": "1",
    }

    def invoke(*args, status=0):
        result = subprocess.run(args, env=env, cwd=home, stdout=subprocess.PIPE, timeout=30)
        check(result.returncode == status, f"Unexpected exit {result.returncode} from {args[0]}")
        return result.stdout

    setup = (bin_dir / "python3.12", "-IB", "-m", "context_eval.desktop_setup")
    # Finder supplies no Homebrew commands. Read a real, compressed, synthetic
    # rollout with the same parser the released collector will use.
    invoke(bin_dir / "python3.12", "-IB", "-c", r"""
import tempfile
from pathlib import Path
from backports import zstd
from context_collectors.ai_chat.parsers import parse_codex_file
with tempfile.TemporaryDirectory(dir=".") as folder:
    path = Path(folder) / "rollout-preview.jsonl.zst"
    path.write_bytes(zstd.compress(
        b'{"type":"session_meta","payload":{"id":"preview"}}\n'
        b'{"type":"event_msg","timestamp":1791000000000,"payload":{"type":"user_message","message":"Unit example"}}\n'
    ))
    events = parse_codex_file(path)
    assert len(events) == 1 and events[0].content["text"] == "Unit example"
""")
    print("Bundled Codex archive decoder passed without shell tools")
    # A previously installed CLI may still be present in a real Hub. Verify
    # new opt-in bindings, including a real stdio handshake, inside a disposable
    # library. The old executable must never be selected or overwritten.
    invoke(bin_dir / "python3.12", "-IB", "-c", r"""
import shlex, sys, tempfile
from pathlib import Path
from context_eval import agent_connect
with tempfile.TemporaryDirectory(dir=".") as folder:
    root = Path(folder).absolute()
    app_cli = Path(sys.prefix) / "bin/raw-memory"
    stale = root / "runtime/bin/raw-memory"
    stale.parent.mkdir(parents=True)
    stale.write_text("#!/bin/sh\nexit 75\n")
    stale.chmod(0o700)
    assert agent_connect.build_mcp_server_entry(root)["command"] == str(app_cli)
    hook = shlex.split(agent_connect.build_hook_command(root, "claude"))
    assert hook[:4] == [str(app_cli), "--data-dir", str(root), "hook-context"]
    assert agent_connect.test_mcp_stdio_handshake(root, timeout_s=15)["ok"]
    assert stale.read_text() == "#!/bin/sh\nexit 75\n"
""")
    print("Bundled MCP handshake and hook selected the app over a previous installation")
    invoke(*setup, "sample")
    check(not any(home.iterdir()), "Sample modified the user's home")
    invoke(*setup, "connect-codex")
    target = home / ".codex/skills/raw-memory/SKILL.md"
    body = target.read_text()
    invoke(*setup, "connect-codex", status=10)
    check(target.read_text() == body, "Reconnect changed the Skill")
    check(not (home / ".codex/config.toml").exists(), "Unexpected config write")
    cli = bin_dir / "raw-memory"
    audit = json.loads(invoke(cli, "agent", "audit", "--json"))
    codex = next(c for c in audit["clients"] if c["id"] == "codex")
    check(codex["connected"] and codex["active_layers"] == ["skills:single"], "Skill audit failed")
    check_workbench(bin_dir, home, env)
    invoke(cli, "seed-demo")
    line = next(line for line in body.splitlines() if ' recall "<query>"' in line)
    # Only exercise the newly generated example from our own build against synthetic data.
    argv = shlex.split(line)
    check(argv == [str(cli), "recall", "<query>", "--budget", "600"], "Unexpected Skill command")
    argv[2] = "Defuddle"
    result = json.loads(invoke(*argv, "--json"))
    check(any(row["id"] == "ev_demo_browser_01" for row in result["raw_evidence"]), "No evidence")
    invoke(bin_dir / "raw-memory-eval", "--help")
    invoke(bin_dir / "raw-collectors", "sync", "--help")
    invoke(bin_dir / "raw-vault", "--help")
    print("Sample, Codex Skill, repeat connection, four CLIs and generated recall passed")


def main():
    dmg = Path(sys.argv[1]).resolve(strict=True)
    with dmg.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    check(actual == Path(str(dmg) + ".sha256").read_text().split()[0], "Mismatched DMG")
    subprocess.run(["hdiutil", "verify", dmg], stdout=subprocess.DEVNULL, check=True)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        home = base / "home"
        home.mkdir()
        mount = base / "mount"
        app = base / "本地 Mac's Applications" / "Raw Memory Preview.app"
        mount.mkdir()
        subprocess.run(
            [
                "hdiutil",
                "attach",
                "-readonly",
                "-noautoopen",
                "-nobrowse",
                "-mountpoint",
                mount,
                dmg,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        try:
            check(
                (mount / "Applications").readlink() == Path("/Applications"), "No Applications link"
            )
            subprocess.run(["ditto", mount / app.name, app], check=True)
        finally:
            subprocess.run(["hdiutil", "detach", mount], check=True)
        verify = ["codesign", "--verify", "--deep", "--strict", app]
        subprocess.run(verify, check=True)
        info = subprocess.run(["codesign", "-dvv", app], capture_output=True, check=True)
        check(
            b"TeamIdentifier=not set" in info.stderr and b"Signature=adhoc" in info.stderr,
            "Preview must be ad-hoc signed",
        )
        ent = subprocess.run(
            ["codesign", "-d", "--entitlements", "-", "--xml", app],
            capture_output=True,
            check=True,
        )
        plist = plistlib.loads(ent.stdout)
        missing = [key for key in REQUIRED_ENTITLEMENTS if plist.get(key) is not True]
        check(not missing, f"Preview missing required entitlements: {', '.join(missing)}")
        check_engine(app, home)
        subprocess.run(verify, check=True)
    print("Relocation and signature verified. SHA-256", actual)


if __name__ == "__main__":
    main()
