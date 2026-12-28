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
    assert all(
        event["privacy"]["tier"] == "local_only" and event["privacy"]["device_bound"]
        for event in sandbox.ingested_events
    )
    assert VISIBLE in str(sandbox.store.list_raw(sources=["email.local"]))
    assert not sandbox.store.list_raw(sources=["email.local"], agent=True)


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
