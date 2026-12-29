"""Exercise the installed scripts in normal sync mode, with synthetic local inputs only."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

import pytest

from context_eval.bundled_connectors import connect_bundled
from context_eval.bundled_scope import PREFIX
from context_eval.plugin_conformance import _SandboxIngestServer
from context_eval.plugin_manager import PluginManager, build_sanitized_plugin_env
from context_hub.store import HubStoreError

pytestmark = pytest.mark.skipif(
    sys.platform not in {"linux", "darwin"}, reason="Unix only synthetic CLIs"
)
VISIBLE = "ProjectCitrine"
PRIVATE = "IgnoredLobelia"


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    for key in ("HOME", "CFFIXED_USER_HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(root))
    monkeypatch.setenv("CODEX_HOME", str(root / "codex"))
    monkeypatch.setenv("RAW_MEMORY_DATA_DIR", str(root / "hub"))
    (root / "bin").mkdir()
    monkeypatch.setenv("PATH", str(root / "bin"))
    server = _SandboxIngestServer(root / "hub")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _command(name, responses):
    cli = Path.home() / "bin" / name
    # No fallthrough to system applications, launch services, or authenticated tools.
    lines = [
        "#!/bin/sh",
        'printf \'%s %s\\n\' "$1" "$2" >> "$HOME/calls.txt"',
        'case "$1 $2" in',
    ]
    for args, reply in responses.items():
        lines.append(shlex.quote(args) + " ) printf '%s' " + shlex.quote(json.dumps(reply)) + " ;;")
    lines.extend(["*) exit 4 ;;", "esac"])
    cli.write_text("\n".join(lines) + "\n")
    cli.chmod(0o700)


def _exercise(server, slug, config, *, warning=None):
    def check(receipt):
        if warning:
            assert not receipt["ok"] and receipt["status"] == "degraded"
            assert warning in receipt["notes"]
        else:
            assert receipt["ok"], receipt.get("notes")

    pid = PREFIX + slug
    hub = server.store.data_dir
    manager = PluginManager(hub)
    result = connect_bundled(manager, pid, config)
    assert not (Path.home() / "calls.txt").exists()
    first = manager.run_action(pid, "sync", workbench_url=server.base_url)
    check(first)
    received = manager.read_capture_receipt(pid, source=result["source_namespace"])
    assert received.get("delivery_verification") == "matched", received
    assert first["created"] >= 1, first.get("notes")
    assert PRIVATE not in str(first)
    rows = server.store.list_raw(sources=[result["source_namespace"]], agent=True)
    assert rows and VISIBLE in str(rows)
    assert PRIVATE not in str(server.ingested_events)
    assert all(ev["privacy"]["device_bound"] is True for ev in server.ingested_events)
    again = PluginManager(hub).run_action(pid, "sync", workbench_url=server.base_url)
    check(again)
    assert again["created"] == 0
    after = server.store.list_raw(sources=[result["source_namespace"]], agent=True)
    assert sorted(r["id"] for r in rows) == sorted(r["id"] for r in after)
    if slug == "releases":
        # A deployed release is history. Keep it for the owner without exposing
        # it as an active release through either agent listing or direct lookup.
        history = server.store.list_raw(sources=[result["source_namespace"]])
        assert len(history) == 2 and len(after) == 1
        assert "1.1" in after[0]["title"]
        terminal, = [row for row in history if "1.0" in row["title"]]
        assert VISIBLE in terminal["title"]
        assert server.store.get_raw(terminal["id"])["id"] == terminal["id"]
        with pytest.raises(HubStoreError) as refused:
            server.store.get_raw(terminal["id"], agent=True)
        assert refused.value.status == 404
    assert PRIVATE not in str(server.ingested_events)
    assert not server.validation_errors


def test_meeting_details_cannot_supply_unrequested_content(sandbox):
    now = int(datetime.now(UTC).timestamp())
    extra = {
        "meeting_id": "session",
        "topic": VISIBLE,
        "start_time": str(now - 600),
        "end_time": str(now - 60),
        "summary": PRIVATE,
        "note_markdown": PRIVATE,
        "participants": [{"name": PRIVATE, "open_id": "ou_fake"}],
        "transcript": PRIVATE,
    }
    _command(
        "lark-cli",
        {
            "auth status": {"identities": {"user": {"available": True}}},
            "vc +search": {"items": [{"meeting_id": "session"}]},
            "vc +detail": {"items": [extra]},
        },
    )
    _exercise(sandbox, "lark-meetings", {})
    assert set((Path.home() / "calls.txt").read_text().splitlines()) == {
        "auth status",
        "vc +search",
        "vc +detail",
    }


def test_doc_metadata_never_expands_inline_body_or_excerpt(sandbox):
    _command(
        "lark-cli",
        {
            "auth status": {"identities": {"user": {"available": True}}},
            "drive +search": {
                "items": [
                    {
                        "obj_token": "docA",
                        "title": VISIBLE,
                        "body": PRIVATE,
                        "snippet": PRIVATE,
                        "obj_edit_time": datetime.now(UTC).isoformat(),
                    }
                ]
            },
        },
    )
    _exercise(sandbox, "lark-docs", {})
    assert set((Path.home() / "calls.txt").read_text().splitlines()) == {
        "auth status",
        "drive +search",
    }


def test_doc_continuation_obeys_same_metadata_selection(sandbox):
    cli = Path.home() / "bin" / "lark-cli"
    cli.write_text("""#!/bin/sh
case "$1 $2" in
  "auth status") printf '%s' '{"identities":{"user":{"available":true}}}' ;;
  "drive +search")
    case "$*" in
      *"--page-token nextPage"*)
        printf '%s' '{"results":[{"docs_token":"docTwo","title":"Second","snippet":"IgnoredLobelia"}],"has_more":false}' ;;
      *) printf '%s' '{"results":[{"docs_token":"docOne","title":"ProjectCitrine","body":"IgnoredLobelia"}],"has_more":true,"page_token":"nextPage"}' ;;
    esac ;;
  *) exit 4 ;;
esac
""")
    cli.chmod(0o700)
    _exercise(sandbox, "lark-docs", {})
    assert {event["content"]["title"] for event in sandbox.ingested_events} == {VISIBLE, "Second"}


def test_github_partial_rows_keep_verified_issues_but_report_degraded(sandbox):
    _command(
        "gh",
        {
            "search issues": [
                {},
                {
                    "title": VISIBLE,
                    "number": 1,
                    "repository": {"nameWithOwner": "example/project"},
                    "updatedAt": datetime.now(UTC).isoformat(),
                },
            ]
        },
    )
    _exercise(sandbox, "github", {"sync_prs": False}, warning="issues_incomplete_rows")


def test_mail_missing_details_are_incomplete_and_not_silently_dropped(sandbox):
    _command(
        "lark-cli",
        {
            "mail +triage": {"data": {"messages": [{"message_id": "one"}, {"message_id": "two"}]}},
            "mail +messages": {
                "data": {
                    "messages": [
                        {"message_id": "one", "subject": VISIBLE, "body_plain_text": "Sample"}
                    ],
                    "unavailable_message_ids": ["two"],
                }
            },
        },
    )
    _exercise(sandbox, "mail", {"enable_lark_mail_cli": True}, warning="lark_mail_incomplete_batch")


def test_gmail_activation_never_launches_login_or_reuses_legacy_cli(sandbox):
    manager = PluginManager(sandbox.store.data_dir)
    _command("gcloud", {})
    _command("gmail", {})
    pid = PREFIX + "mail"
    connect_bundled(manager, pid, {"enable_gmail_api": True})
    result = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
    assert not result["ok"] and "gmail_api_auth_required" in result["notes"]
    assert not (Path.home() / "calls.txt").exists()
    assert not sandbox.ingested_events


def test_gmail_device_bound_local_only_delivery_through_installed_bundle(sandbox):
    manager = PluginManager(sandbox.store.data_dir)
    pid = PREFIX + "mail"
    connect_bundled(manager, pid, {"enable_gmail_api": True})
    directory = manager.plugins_dir / pid
    manifest = manager._load_manifest(directory)
    env = build_sanitized_plugin_env(
        data_dir=manager.root,
        workbench_url=sandbox.base_url,
        plugin_dir=directory,
        config_path=manager.resolve_config_path(manifest),
        state_dir=manager.resolve_state_dir(pid),
        plugin_device_bound=True,
    )
    adc = Path.home() / ".config/rawmemory-gmail/application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text("{}")
    script = Path.home() / "bin/gcloud"
    script.write_text("""#!/bin/sh
[ "$1 $2 $3" = "auth application-default print-access-token" ] || exit 1
[ "$4" = "--scopes=https://www.googleapis.com/auth/gmail.readonly" ] || exit 1
[ "$CLOUDSDK_CORE_DISABLE_PROMPTS" = "true" ] || exit 1
printf 'synthetic-only'
""")
    script.chmod(0o700)
    # Run the installed script, keeping the Hub transport real and substituting
    # only the remote GET endpoint, with no possibility of live Gmail requests.
    harness = """
import base64, http.client, io, json, runpy, sys
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
class Response(io.BytesIO):
    status = 200
class Gmail(http.client.HTTPSConnection):
    def connect(self):
        raise AssertionError("No network")
    def __init__(self, host, timeout):
        assert host == 'gmail.googleapis.com'
    def request(self, method, url, headers):
        assert method == 'GET'
        assert headers['Authorization'] == 'Bearer synthetic-only'
        parsed = urlsplit(url)
        if parsed.path.endswith('/profile'):
            self.data = {'emailAddress':'account@example.invalid'}
        elif parsed.path.endswith('/messages'):
            assert parse_qs(parsed.query)['q'] == ['newer_than:14d -in:trash -in:spam']
            self.data = {'messages':[{'id':'msg1'}]}
        else:
            assert parsed.path.endswith('/messages/msg1')
            self.data = {'id':'msg1','threadId':'thread1','internalDate':'1781600000000',
                'payload':{'mimeType':'text/plain','headers':[{'name':'Subject','value':'ProjectCitrine'}],
                           'body':{'data':base64.urlsafe_b64encode(b'Example message').decode()}}}
    def getresponse(self):
        return Response(json.dumps(self.data).encode())
    def close(self):
        pass
with patch.object(http.client, 'HTTPSConnection', Gmail):
    runpy.run_path(sys.argv[1], run_name='__main__')
"""
    for created in (1, 0):
        proc = subprocess.run(
            [sys.executable, "-IB", "-c", harness, str(directory / "scripts/bundled_sync.py")],
            env=env,
            cwd=directory,
            timeout=15,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "synthetic-only" not in proc.stdout + proc.stderr
        report = json.loads(proc.stdout)
        assert report["status"] == "ok" and report["ingest"]["created"] == created
        assert report["capture_health"]["fetched"] == report["capture_health"]["eligible"] == 1
        assert report["capture_receipt"] == {
            "schema": "capture-receipt-v1", "scope": "incremental",
            "submitted": 1, "created": created, "updated": 0, "existing": 1 - created, "deleted_skipped": 0,
        }
    assert all(
        event["privacy"]["tier"] == "local_only" and event["privacy"]["device_bound"]
        for event in sandbox.ingested_events
    )
    assert VISIBLE in str(sandbox.store.list_raw(sources=["email.local"]))
    assert not sandbox.store.list_raw(sources=["email.local"], agent=True)


def test_personal_query_at_the_limit_is_a_sample_with_no_denominator(sandbox):
    rows = [
        {
            "sha": f"{n:012x}" + "c" * 28,
            "repository": {"nameWithOwner": "sample/docs"},
            "commit": {"message": VISIBLE, "committer": {"date": datetime.now(UTC).isoformat()}},
        }
        for n in range(30)
    ]
    _command("gh", {"search commits": rows})
    manager = PluginManager(sandbox.store.data_dir)
    pid = PREFIX + "github"
    connect_bundled(manager, pid, {"sync_prs": False, "sync_issues": False, "sync_commits": True})
    folder = manager.plugins_dir / pid
    env = build_sanitized_plugin_env(
        data_dir=manager.root,
        workbench_url=sandbox.base_url,
        plugin_dir=folder,
        config_path=manager.resolve_config_path(manager._load_manifest(folder)),
        state_dir=manager.resolve_state_dir(pid),
        plugin_device_bound=True,
    )
    proc = subprocess.run(
        [sys.executable, "-IB", str(folder / "scripts/bundled_sync.py")],
        env=env,
        cwd=folder,
        timeout=15,
        capture_output=True,
        text=True,
        check=True,
    )
    assert VISIBLE not in proc.stdout and "sample/docs" not in proc.stdout
    report = json.loads(proc.stdout)
    assert report["status"] == "degraded" and "personal_commits_recent_limit" in report["notes"]
    assert report["capture_receipt"] == {
        "schema": "capture-receipt-v1", "scope": "sample",
        "limits": ["source_cap", "partial"], "parsed": 30,
        "submitted": 30, "created": 30, "updated": 0, "existing": 0, "deleted_skipped": 0,
    }
    assert len(sandbox.ingested_events) == 30


def test_github_only_requests_selected_activity(sandbox):
    _command(
        "gh",
        {
            "search issues": [
                {
                    "title": VISIBLE,
                    "number": 3,
                    "state": "open",
                    "repository": {"nameWithOwner": "sample/docs"},
                    "updatedAt": datetime.now(UTC).isoformat(),
                }
            ]
        },
    )
    _exercise(sandbox, "github", {"sync_prs": False})
    assert set((Path.home() / "calls.txt").read_text().splitlines()) == {"search issues"}


def test_authorization_failure_never_echoes_cli_output(sandbox):
    cli = Path.home() / "bin" / "gh"
    cli.write_text("#!/bin/sh\nprintf 'authentication required " + PRIVATE + "' >&2\nexit 1\n")
    cli.chmod(0o700)
    manager = PluginManager(sandbox.store.data_dir)
    pid = PREFIX + "github"
    connect_bundled(manager, pid, {"sync_prs": False})
    result = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
    assert result["status"] != "ok"
    assert PRIVATE not in str(result) and PRIVATE not in str(manager._load_state())
    assert not sandbox.ingested_events


@pytest.mark.parametrize("mismatch", [False, True])
def test_selected_calendar_ignores_unselected_tasks(sandbox, mismatch):
    now = datetime.now(UTC)
    _command(
        "lark-cli",
        {
            "calendar +agenda": {
                "items": [
                    {
                        "event_id": "visible",
                        "summary": VISIBLE,
                        "start_time": {"timestamp": str(int(now.timestamp()))},
                        "end_time": {"timestamp": str(int((now + timedelta(hours=1)).timestamp()))},
                    },
                    {
                        "event_id": "unselected",
                        "calendar_id": "unselected",
                        "summary": PRIVATE,
                        "start_time": {"timestamp": str(int(now.timestamp()))},
                        "end_time": {"timestamp": str(int((now + timedelta(hours=1)).timestamp()))},
                    },
                ][: 2 if mismatch else 1]
            }
        },
    )
    _exercise(
        sandbox,
        "lark-calendar",
        {"calendar_ids": ["selected"]},
        warning="calendar_incomplete(scope_mismatch)" if mismatch else None,
    )
    assert set((Path.home() / "calls.txt").read_text().splitlines()) == {"calendar +agenda"}


def test_chat_without_threads_excludes_inline_replies(sandbox):
    message = {
        "message_id": "main",
        "reactions": {"counts": {PRIVATE: 1}},
        "content": {"text": VISIBLE},
        "create_time": datetime.now(UTC).isoformat(),
        "sender": {"open_id": "ou_test"},
    }
    reply = {**message, "message_id": "reply", "content": {"text": PRIVATE}}
    _command(
        "lark-cli",
        {
            "auth status": {"identities": {"user": {"available": True, "openId": "ou_fake"}}},
            "im +chat-list": {"items": [{"chat_id": "oc_selected"}]},
            "im +chat-messages-list": {"messages": [{**message, "thread_replies": [reply]}]},
        },
    )
    _exercise(sandbox, "lark-im", {"allow_chat_ids": ["oc_selected"]})
    assert set((Path.home() / "calls.txt").read_text().splitlines()) == {
        "auth status",
        "im +chat-list",
        "im +chat-messages-list",
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS connector")
def test_things_without_automation_tool_reports_missing_instead_of_empty_success(sandbox):
    pid = PREFIX + "things"
    manager = PluginManager(sandbox.store.data_dir)
    connect_bundled(manager, pid, {})
    assert not shutil.which("osascript")
    receipt = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
    assert not receipt["ok"] and receipt["status"] == "cli_missing"
    assert "osascript" in str(receipt["notes"])
    assert not sandbox.ingested_events


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS connector")
def test_things_closed_tasks_require_opt_in(sandbox):
    _command(
        "osascript",
        {
            "-l JavaScript": {
                "running": True,
                "items": [
                    {"id": "one", "title": VISIBLE, "status": "open"},
                    {"id": "two", "title": PRIVATE, "status": "completed"},
                    {"id": "three", "title": PRIVATE, "status": "canceled"},
                ],
            }
        },
    )
    _exercise(sandbox, "things", {})


def _write_exports(folder, marker):
    now = datetime.now(UTC)
    (folder / f"{marker}.md").write_text("# " + marker + "\nA synthetic document.")
    (folder / "linear.json").write_text(
        json.dumps(
            {
                "issues": [
                    {
                        "id": "one",
                        "title": marker,
                        "identifier": "DOC-1",
                        "updatedAt": now.isoformat(),
                    },
                    {
                        "id": "two",
                        "title": PRIVATE,
                        "identifier": "OPS-1",
                        "updatedAt": now.isoformat(),
                    },
                ],
                "projects": [{"name": PRIVATE, "teams": {"nodes": [{"key": "DOC"}]}}],
            }
        )
    )
    (folder / "release.json").write_text(
        json.dumps(
            [
                {
                    "version": version,
                    "project": marker,
                    "status": state,
                    "published_at": now.isoformat(),
                }
                for version, state in (("1.0", "deployed"), ("1.1", "in_review"))
            ]
        )
    )
    mail = EmailMessage()
    mail["From"] = "author@example.invalid"
    mail["To"] = "recipient@example.invalid"
    mail["Subject"] = marker
    mail["Date"] = format_datetime(now)
    mail["Message-ID"] = f"<{marker}@example.invalid>"
    mail.set_content("Synthetic text about " + marker)
    (folder / "sample.eml").write_bytes(mail.as_bytes())
    for calendar, label in (("Work", marker), ("Private", PRIVATE)):
        (folder / f"{calendar}.ics").write_text(
            "BEGIN:VCALENDAR\nVERSION:2.0\n"
            f"X-WR-CALNAME:{calendar}\nBEGIN:VEVENT\nUID:{label}\n"
            f"DTSTART:{now:%Y%m%dT%H%M%SZ}\n"
            f"DTEND:{now + timedelta(hours=1):%Y%m%dT%H%M%SZ}\nSUMMARY:{label}\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )


@pytest.mark.parametrize("slug", ["apple-calendar", "linear", "mail", "releases", "obsidian"])
def test_local_exports_cannot_include_unselected_sources(sandbox, slug):
    selected = Path.home() / "成果 甲"
    other = sandbox.store.data_dir / "inbox" / {"apple-calendar": "calendar"}.get(slug, slug)
    for folder, marker in ((selected, VISIBLE), (other, PRIVATE)):
        folder.mkdir(parents=True, exist_ok=True)
        _write_exports(folder, marker)
    # A link inside the allowed directory must not widen the selection.
    (selected / "extra").symlink_to(other, target_is_directory=True)
    paths = [str(selected)]
    config = {
        "apple-calendar": {
            "use_apple_calendar_jxa": False,
            "ics_dirs": paths,
            "exclude_calendars": ["Private"],
        },
        "linear": {"auth_mode": "export_only", "export_dirs": paths, "team_keys": ["DOC"]},
        "mail": {"mail_dirs": paths},
        "releases": {"manifest_dirs": paths},
        "obsidian": {"vault_paths": paths},
    }[slug]
    _exercise(sandbox, slug, config)


def test_git_local_only_uses_explicit_repo(sandbox):
    git = shutil.which("git", path="/usr/bin:/usr/local/bin")
    if not git:
        pytest.skip("Git binary unavailable")
    root = Path.home()
    wrapper = root / "bin" / "git"
    wrapper.write_text(
        "#!/bin/sh\nexport GIT_CONFIG_NOSYSTEM=1\nexec " + shlex.quote(git) + ' "$@"\n'
    )
    wrapper.chmod(0o700)
    for name, title in [("picked", VISIBLE), ("other", PRIVATE)]:
        repo = root / name
        repo.mkdir()
        for args in [
            ["init", "--quiet"],
            [
                "-c",
                "user.name=Synthetic",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                title,
            ],
        ]:
            subprocess.run(
                [str(wrapper), *args],
                cwd=repo,
                check=True,
                env={"HOME": str(root), "PATH": str(root / "bin")},
            )
    _exercise(sandbox, "git-local", {"repo_paths": [str(root / "picked")]})


@pytest.mark.parametrize(
    "zone, day, utc_hour, duration",
    [
        ("Asia/Shanghai", "2026-12-27", -8, 24),
        ("UTC", "2026-12-27", 0, 24),
        ("America/Los_Angeles", "2026-12-27", 8, 24),
        ("America/Los_Angeles", "2026-03-08", 8, 23),
        ("America/Los_Angeles", "2026-11-01", 7, 25),
    ],
)
def test_bundled_calendar_floating_dates_keep_local_midnight(sandbox, monkeypatch, zone, day, utc_hour, duration):
    # Exercise the installed archive in a fresh process with an explicit host zone.
    monkeypatch.setattr(
        "context_eval.plugin_manager.build_sanitized_plugin_env",
        lambda **kwargs: {**build_sanitized_plugin_env(**kwargs), "TZ": zone},
    )
    midnight = int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000)
    hour = 3_600_000
    instant = midnight + 12 * hour
    dates = {
        "floating": {"start_time": {"date": day, "timestamp": "0"}},
        "same-day": {"start_time": day, "end_time": day},
        "explicit": {"start_time": {"date": day, "timezone": "Asia/Shanghai"}},
        "timed": {"start_time": {"timestamp": str(instant // 1000), "date": day}},
    }
    items = [{"event_id": key, "summary": key, **fields} for key, fields in dates.items()]
    _command("lark-cli", {"calendar +agenda": {"items": items}})
    manager = PluginManager(sandbox.store.data_dir)
    pid = PREFIX + "lark-calendar"
    connect_bundled(manager, pid, {"calendar_ids": ["selected"]})
    receipt = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
    assert receipt["ok"], receipt["notes"]
    rows = {e["context"]["calendar_event_id"]: e for e in sandbox.ingested_events}
    for key in ("floating", "same-day"):
        row = rows[key]
        assert row["context"]["all_day"] and "timezone" not in row["context"]
        assert row["t_start"] == midnight + utc_hour * hour
        assert row["t_end"] == row["t_start"] + duration * hour
        assert row["valid_until"] == row["t_end"] + 2 * hour
    assert rows["explicit"]["t_start"] == midnight - 8 * hour
    assert rows["explicit"]["t_end"] == midnight + 16 * hour
    assert rows["timed"]["t_start"] == instant


def _history_cli():
    """Serve cursor-sensitive REST responses without invoking gh or the network."""
    script = Path.home() / "provider.py"
    script.write_text(
        """
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

home = Path.home()
mode = (home / "mode").read_text()
with (home / "calls.txt").open("a") as log:
    print(" ".join(sys.argv[1:]), file=log)
if sys.argv[1:3] == ["search", "commits"]:
    print(json.dumps([{"sha": "c"*40, "repository": {"nameWithOwner": "sample/one"},
                       "author": {"id": 42}, "commit": {"message": "Own work",
                       "committer": {"date": "2023-11-14T22:13:20Z"}}}]))
    exit()
assert sys.argv[1] == "api"
if sys.argv[2] == "user":
    print("91" if mode == "switched" else "42")
    exit()
route = urlsplit(sys.argv[2])
assert route.path in {"repos/sample/one/commits", "repos/sample/two/commits"}
query = parse_qs(route.query)
if query["per_page"] == ["1"]:
    print(("a" if mode == "start" else "b") * 40)
    exit()
assert query["per_page"] == ["100"] and "since" in query
page = int(query["page"][0])
if mode in ("403", "429"):
    print("HTTP " + mode + " IgnoredLobelia", file=sys.stderr)
    exit(1)
if mode == "invalid":
    print("[{}]")
    exit()
if mode == "wrong":
    base = "repos/other/private/commits"
else:
    base = route.path
rows = []
if page == 2 or mode == "repeat":
    assert query["sha"] == ["a" * 40]
start = 100 if page == 2 and mode != "repeat" else 0
n = 100 if (mode in ("start", "repeat") and not start) else 1
date = datetime.now(timezone.utc) - timedelta(days=4)
for index in range(start, start+n):
    if mode == "late":
        index = 120
    sha = f"{index:012x}" + "f" * 28
    rows.append({"sha": sha, "url": "https://api.github.com/" + base + "/" + sha,
                 "commit": {"message": "Example work item", "committer": {"date": date.isoformat()}}})
print(json.dumps(rows))
"""
    )
    cli = Path.home() / "bin" / "gh"
    cli.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$HOME/provider.py\" \"$@\"\n")
    cli.chmod(0o700)


def _history_run(sandbox, repos, *, personal=False):
    _history_cli()
    manager = PluginManager(sandbox.store.data_dir)
    pid = PREFIX + "github"
    connect_bundled(manager, pid, {"sync_prs": False, "sync_issues": False,
                                    "sync_commits": personal, "commit_repos": repos})
    checkpoint = manager.plugin_state_root / pid / "checkpoint.json"

    def run(mode):
        (Path.home() / "mode").write_text(mode)
        result = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
        assert PRIVATE not in str(result)
        assert PRIVATE not in str(manager._load_state())
        state = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
        for secret in [PRIVATE, "Example work item", "sample/one", "sample/two"]:
            assert secret not in str(state)
        return result, state

    return run


def test_github_resumes_fixed_snapshot_and_rechecks_late_pushes(sandbox, monkeypatch):
    run = _history_run(sandbox, ["Sample/One"])
    first, state = run("start")
    assert first["status"] == "degraded" and "repo_commits_pending" in first["notes"]
    assert first["created"] == 100
    pages = state["commit_pages"]
    assert next(iter(pages.values()))["page"] == 2
    assert "repo_commits" not in state["feed_sync_ms"]
    for mode in ("403", "429", "repeat", "invalid", "wrong", "switched"):
        result, state = run(mode)
        assert not result["ok"]
        assert state["commit_pages"] == pages
        assert len(sandbox.ingested_events) == 100
    with monkeypatch.context() as scope:
        scope.setattr(sandbox.store, "ingest_batch", lambda batch: {"created": 0})
        receipt, state = run("resume")
        assert not receipt["ok"]
        assert state["commit_pages"] == pages
    done, state = run("resume")
    assert done["ok"] and done["created"] == 1
    assert "repo_commits" in state["feed_sync_ms"]
    late, state = run("late")
    assert late["ok"] and late["created"] == 1
    assert len({r["provenance"]["source_id"] for r in sandbox.ingested_events}) == 102
    again, _ = run("late")
    assert again["ok"] and again["created"] == 0
    calls = (Path.home() / "calls.txt").read_text()
    assert "search" not in calls and "releases" not in calls and "actions" not in calls


def test_github_same_sha_in_two_repositories_is_two_events(sandbox):
    run = _history_run(sandbox, ["sample/one", "sample/two"])
    assert run("small")[0]["status"] == "degraded"
    assert run("small")[0]["ok"]
    assert len({r["provenance"]["source_id"] for r in sandbox.ingested_events}) == 2


def test_obsidian_recheck_honors_exclusions_and_tombstones(sandbox):
    vault = Path.home() / "Vault"
    secret = vault / "Group" / "Private"
    secret.mkdir(parents=True)
    (secret / "Hidden.md").write_text(PRIVATE)
    (vault / "Link.md").symlink_to(secret / "Hidden.md")
    (vault / "Keep.md").write_text("# Example\n\nResident note for verification.")
    pid = PREFIX + "obsidian"
    manager = PluginManager(sandbox.store.data_dir)
    connect_bundled(manager, pid, {"vault_paths": [str(vault)], "exclude_folders": ["group/private"]})
    first = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
    assert first["created"] == 1 and PRIVATE not in str(sandbox.ingested_events)
    stored, = sandbox.store.list_raw()
    sandbox.store.delete_raw(stored["id"])
    result = manager.run_action(pid, "sync", workbench_url=sandbox.base_url)
    assert result["ok"] and result["created"] == 0
    assert len(sandbox.ingested_events) == 2 and not sandbox.store.list_raw()
    assert sandbox.batch_results[-1]["deleted_skipped"] == 1


def test_obsidian_opt_in_batches_and_resume_without_reading_placeholder_bodies(sandbox, monkeypatch, capsys):
    """Exercise the installed entry point with synthetic FileProvider flags."""
    import runpy
    from types import SimpleNamespace
    from unittest.mock import patch

    pid = PREFIX + "obsidian"
    manager = PluginManager(sandbox.store.data_dir)
    vault, other = Path.home() / "Owned", Path.home() / "Other"
    private = vault / "Secret"
    private.mkdir(parents=True)
    other.mkdir()
    connect_bundled(manager, pid, {"vault_paths": [str(vault), str(other)], "exclude_folders": ["secret"]})
    folder = manager.plugins_dir / pid
    state = manager.plugin_state_root / pid
    monkeypatch.setenv("RAW_MEMORY_PLUGIN_DIR", str(folder))
    monkeypatch.setenv("RAW_MEMORY_PLUGIN_STATE_DIR", str(state))
    monkeypatch.setenv("RAW_MEMORY_PLUGIN_CONFIG", str(manager.resolve_config_path(manager._load_manifest(folder))))
    monkeypatch.setenv("RAW_MEMORY_WORKBENCH_URL", sandbox.base_url)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["sync"])
    with patch.dict(sys.modules):
        sys.modules.pop("rm_plugin_sdk", None)
        sys.modules.pop("bundled_scope", None)
        main = runpy.run_path(str(folder / "scripts" / "bundled_sync.py"))["main"]
    module = main.__globals__
    assert not module["is_cloud_dataless"](SimpleNamespace(st_blocks=0, st_size=42, st_flags=0))
    assert module["is_cloud_dataless"](SimpleNamespace(st_flags=0x40000000))
    cloud = [vault / f"Cloud-{i}.md" for i in range(4)]
    for item in [*cloud, other / "Ignored.md", private / "Excluded.md"]:
        item.write_text("# Cloud\n\nPending download sample.")
    (vault / "Alias.md").symlink_to(private / "Excluded.md")
    (vault / "Local.md").write_text("# Test\n\nA local note.")
    pending = {p.stat().st_ino for p in Path.home().rglob("*.md") if p.name != "Local.md"}
    module["is_cloud_dataless"] = lambda st: st.st_ino in pending
    module["sys"] = SimpleNamespace(platform="darwin")
    calls = []

    def stub(cmd, timeout_s):
        assert cmd[:2] == ["/usr/bin/brctl", "download"] and timeout_s <= 2
        assert Path(cmd[-1]) in cloud
        calls.append(Path(cmd[-1]))
        return (1 if len(calls) == 1 else 0, PRIVATE, PRIVATE)

    def scan(root, exclude, **kwargs):
        data = module["scan_vault_inventory_direct"](root, exclude)
        return data["files"], data, None

    module["run_cmd_safe"] = stub
    module["scan_vault_inventory_isolated"] = scan

    def tick():
        assert main() == 0
        raw = capsys.readouterr().out.strip().splitlines()[-1]
        assert PRIVATE not in raw and str(vault) not in raw
        return json.loads(raw)

    initial = tick()
    assert initial["status"] == "degraded" and initial["ingest"]["created"] == 1
    assert initial["dataless_skipped"] == 5 and not calls
    assert initial["capture_receipt"] == {
        "schema": "capture-receipt-v1", "scope": "incremental",
        "limits": ["cloud_placeholder", "partial"], "discovered": 6,
        "read": 1, "parsed": 1, "unavailable": 5, "filtered": 0, "failed": 0, "pending": 0,
        "submitted": 1, "created": 1, "updated": 0, "existing": 0, "deleted_skipped": 0,
    }
    manager.save_config(pid, {"download_vault_paths": [str(vault)]})
    fresh = tick()
    assert fresh["download_requested"] == 2 and fresh["download_failed"] == 1
    assert fresh["capture_receipt"]["unavailable"] == 5
    assert len(calls) == 3
    now = module["now_ms"]()
    module["now_ms"] = lambda: now + 1800001
    # Even after cooldown, a slow request cannot starve the remaining note.
    checkpoint = json.loads((state / "checkpoint.json").read_text())
    assert len(checkpoint["download_attempts"]) == 3
    assert tick()["download_requested"] == 3
    assert calls[3] not in calls[:3]
    assert tick()["download_requested"] == 1
    assert set(calls) == set(cloud)
    assert tick()["download_requested"] == 0
    pending.remove(cloud[0].stat().st_ino)
    recovered = tick()
    assert recovered["ingest"]["created"] == 1 and recovered["dataless_skipped"] == 4
    assert recovered["capture_receipt"]["unavailable"] == 4
    before = json.loads((state / "checkpoint.json").read_text())
    assert len(before["seen_hashes"]) == 2
    assert "Cloud-" not in str(before) and str(vault) not in str(before)
    pending.add(cloud[0].stat().st_ino)
    assert tick()["dataless_skipped"] == 5
    after = json.loads((state / "checkpoint.json").read_text())
    assert after["seen_hashes"] == before["seen_hashes"]
    assert len(sandbox.store.list_raw()) == 2
    local = vault / "Local.md"
    mtime, size = local.stat().st_mtime_ns, local.stat().st_size
    local.write_text("# Corrected\n\nChanged since scan, recheck later.")
    with pytest.raises(OSError, match="note_not_stable"):
        module["build_note_event"](None, 0, "sample", vault, "Local.md", expected=(mtime, size))


def test_resident_note_upgrade_restores_only_clipped_content_and_keeps_tombstones(sandbox):
    """Exercise the previous manifest cap, then the reviewed package on the same Hub."""
    vault = Path.home() / "Vault"
    vault.mkdir()
    body = "# Oak\n\n" + "small forest " * 21000 + "CeruleanTundra"
    (vault / "Oak.md").write_text(body)
    (vault / "Elm.md").write_text(body + "Withdrawn")
    (vault / "Pine.md").write_text("# Pine\n\nA brief local decision")
    pid = PREFIX + "obsidian"
    manager = PluginManager(sandbox.store.data_dir)
    connect_bundled(manager, pid, {"vault_paths": [str(vault)]})
    path = manager._plugin_dir(pid) / "manifest.json"
    current = path.read_bytes()
    assert json.loads(current)["max_body_chars"] == 2 * 1024 * 1024
    path.write_text(json.dumps(dict(json.loads(current), max_body_chars=120000)))

    def sync():
        action = manager.run_action(pid, "sync", workbench_url=sandbox.base_url, timeout_s=40)
        assert action["ok"], action.get("notes")
        receipt = manager.read_capture_receipt(pid, source="notes.obsidian")
        assert receipt["delivery_verification"] == "matched", receipt
        return receipt["capture_receipt"]

    assert sync()["truncated"] == 2
    rows = {r["content"]["path"]: r["provenance"]["source_id"] for r in sandbox.ingested_events}
    ids = {r["provenance"]["source_id"]: r["id"] for r in sandbox.store.list_raw()}
    rid = ids[rows["Oak.md"]]
    assert sandbox.store.get_raw_content(rid, offset=119980)["text"].endswith("...[truncated]")
    sandbox.store.delete_raw(ids[rows["Elm.md"]])
    checkpoint = manager.resolve_state_dir(pid) / "checkpoint.json"
    prior = json.loads(checkpoint.read_bytes())
    prior.pop("full_body_checked", None)
    checkpoint.write_text(json.dumps(prior))
    path.write_bytes(current)
    report = sync()
    assert report["submitted"] == 2 and report["updated"] == 1 and report["deleted_skipped"] == 1
    assert "truncated" not in report
    assert len(sandbox.store.list_raw()) == 2
    for agent in (False, True):
        page = sandbox.store.get_raw_content(rid, offset=270000, agent=agent)
        assert page["storage"] == "blob" and page["text"] == body[270000:]
        assert page["total_chars"] == len(body)
    assert sync()["updated"] == 0
    assert len(sandbox.store.list_raw()) == 2


def test_github_personal_and_repository_checkpoints_are_independent(sandbox):
    run = _history_run(sandbox, ["sample/one"], personal=True)
    result, first = run("start")
    assert result["created"] == 101
    assert next(iter(first["commit_pages"].values()))["page"] == 2
    personal = first["personal_search"]
    assert personal["head"] == personal["floor"] and not personal["fresh"]
    error, held = run("429")
    assert not error["ok"] and held["commit_pages"] == first["commit_pages"]
    assert held["personal_search"] == personal
    done, last = run("resume")
    assert done["created"] == 1
    assert last["personal_search"] == personal
    assert "complete" in next(iter(last["commit_pages"].values()))
